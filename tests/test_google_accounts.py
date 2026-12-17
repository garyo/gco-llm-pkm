"""Tests for several Google accounts: configuration, selection, and the tools' fan-out."""

import logging
from types import SimpleNamespace
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlparse

import pytest

from pkm_bridge.google_accounts import (
    CALENDAR,
    GMAIL,
    PRIMARY,
    GoogleAccount,
    GoogleConnection,
    by_account,
    google_accounts,
    google_connections,
    select_connections,
)
from pkm_bridge.google_calendar_client import EventList
from pkm_bridge.google_oauth import GMAIL_SCOPES
from pkm_bridge.tools import google_gmail
from pkm_bridge.tools.google_calendar import GoogleCalendarTool
from pkm_bridge.tools.google_gmail import GoogleGmailTool
from pkm_bridge.tools.google_groups import GoogleGroupsTool
from pkm_bridge.watchdog import service_label

LOGGER = logging.getLogger("test")
HOME = GoogleAccount(PRIMARY, "me@home.com")
WORK = GoogleAccount("work", "me@work.com", "work-id", "work-secret")


def _grants(service=GMAIL) -> list[GoogleConnection]:
    return [
        GoogleConnection(HOME, service, MagicMock()),
        GoogleConnection(WORK, service, MagicMock()),
    ]


@pytest.fixture
def google_env(monkeypatch):
    for name, value in {
        "GOOGLE_CLIENT_ID": "home-id",
        "GOOGLE_CLIENT_SECRET": "home-secret",
        "GOOGLE_REDIRECT_URI": "https://pkm/auth/google-calendar/callback",
        "GOOGLE_GMAIL_REDIRECT_URI": "https://pkm/auth/google-gmail/callback",
        "GOOGLE_ACCOUNT_EMAIL": "me@home.com",
        "GOOGLE_EXTRA_ACCOUNTS": "Work, not-a-key",
        "GOOGLE_WORK_EMAIL": "me@work.com",
        "GOOGLE_WORK_CLIENT_ID": "work-id",
        "GOOGLE_WORK_CLIENT_SECRET": "work-secret",
    }.items():
        monkeypatch.setenv(name, value)


class TestConfiguration:
    def test_extra_accounts_come_from_env(self, google_env):
        assert google_accounts() == [HOME, WORK]

    def test_no_extra_accounts_means_just_the_primary(self, google_env, monkeypatch):
        monkeypatch.delenv("GOOGLE_EXTRA_ACCOUNTS")
        assert google_accounts() == [HOME]

    def test_each_account_authorizes_through_its_own_client(self, google_env):
        home, work = google_connections(GMAIL)
        assert (home.oauth.client_id, work.oauth.client_id) == ("home-id", "work-id")
        assert work.oauth.credentials("a", "r").client_secret == "work-secret"
        query = parse_qs(urlparse(work.oauth.get_authorization_url()["url"]).query)
        assert query["login_hint"] == ["me@work.com"]
        assert query["redirect_uri"] == ["https://pkm/auth/google-gmail/callback"]
        assert query["scope"] == [" ".join(GMAIL_SCOPES)]

    def test_an_extra_account_without_a_client_uses_the_primary_one(self, google_env, monkeypatch):
        monkeypatch.delenv("GOOGLE_WORK_CLIENT_ID")
        monkeypatch.delenv("GOOGLE_WORK_CLIENT_SECRET")
        assert google_connections(CALENDAR)[1].oauth.client_id == "home-id"


class TestConnection:
    def test_primary_keeps_the_original_token_key_and_routes(self):
        home, work = _grants()
        assert (home.token_key, home.label) == ("google_gmail", "Gmail")
        assert home.route("authorize") == "/auth/google-gmail/authorize"
        assert (work.token_key, work.label) == ("google_gmail:work", "Gmail (me@work.com)")
        assert work.route("status") == "/auth/google-gmail/status?account=work"

    @pytest.mark.parametrize("name", ["work", "ME@work.com", "work.com", " work.com "])
    def test_an_account_is_matched_by_key_address_or_domain(self, name):
        assert WORK.matches(name)

    @pytest.mark.parametrize("name", ["home.com", "me@home", "wor", ""])
    def test_other_names_do_not_match(self, name):
        assert not WORK.matches(name)

    def test_selection(self):
        grants = _grants()
        assert select_connections(grants, None) == grants
        assert select_connections(grants, "work.com") == grants[1:]
        with pytest.raises(ValueError, match="me@home.com, me@work.com"):
            select_connections(grants, "elsewhere.com")

    def test_results_get_account_headers_only_when_there_are_several(self):
        home, work = _grants()
        assert by_account([(home, "a")]) == "a"
        assert (
            by_account([(home, "a"), (work, "b")])
            == "=== me@home.com ===\na\n\n=== me@work.com ===\nb"
        )

    def test_watchdog_labels_extra_account_tokens(self):
        assert service_label("google_gmail") == "Gmail"
        assert service_label("google_gmail:work") == "Gmail (work)"


class TestGmail:
    @pytest.fixture
    def mail(self, monkeypatch):
        """A client per account (home, work); only the stored tokens are usable."""
        clients = {"a-home": MagicMock(name="home"), "a-work": MagicMock(name="work")}
        for client in clients.values():
            client.format_message_summary.side_effect = lambda m, **kw: f"summary of {m['id']}"
        monkeypatch.setattr(google_gmail, "GoogleGmailClient", lambda creds: clients[creds])
        tokens = {}
        monkeypatch.setattr(
            GoogleConnection, "load_token", lambda self, log: tokens.get(self.token_key)
        )
        grants = _grants()
        for grant in grants:
            grant.oauth.credentials.side_effect = lambda access, refresh: access
        return SimpleNamespace(tool=GoogleGmailTool(LOGGER, grants), clients=clients, tokens=tokens)

    @staticmethod
    def _token(access: str) -> SimpleNamespace:
        return SimpleNamespace(access_token=access, refresh_token="r", scope=" ".join(GMAIL_SCOPES))

    def test_search_covers_every_account(self, mail):
        mail.tokens.update(
            {"google_gmail": self._token("a-home"), "google_gmail:work": self._token("a-work")}
        )
        for name, client in mail.clients.items():
            client.list_messages.return_value = {"messages": [{"id": name}]}
            client.get_message.side_effect = lambda message_id: {"id": message_id}

        result = mail.tool.execute({"action": "search", "query": "invoice"})

        assert "=== me@home.com ===" in result and "summary of a-home" in result
        assert "=== me@work.com ===" in result and "summary of a-work" in result

    def test_an_unconnected_account_is_reported_after_the_others(self, mail):
        mail.tokens["google_gmail"] = self._token("a-home")
        mail.clients["a-home"].list_labels.return_value = [{"name": "INBOX", "id": "INBOX"}]

        result = mail.tool.execute({"action": "list_labels"})

        assert result.startswith("Gmail labels (1)")
        assert "Gmail (me@work.com) not connected" in result
        assert "/auth/google-gmail/authorize?account=work" in result

    def test_a_message_is_found_in_whichever_account_has_it(self, mail):
        mail.tokens.update(
            {"google_gmail": self._token("a-home"), "google_gmail:work": self._token("a-work")}
        )
        mail.clients["a-home"].get_message.side_effect = Exception("404 not found")
        mail.clients["a-work"].get_message.return_value = {"id": "m9"}

        assert mail.tool.execute({"action": "get_message", "message_id": "m9"}) == "summary of m9"

    def test_a_draft_goes_to_the_named_account(self, mail):
        mail.tokens.update(
            {"google_gmail": self._token("a-home"), "google_gmail:work": self._token("a-work")}
        )
        mail.clients["a-work"].create_draft.return_value = {"id": "d1", "message": {"id": "m1"}}

        result = mail.tool.execute(
            {"action": "create_draft", "to": ["x@y.com"], "text_body": "hi", "account": "work.com"}
        )

        mail.clients["a-home"].create_draft.assert_not_called()
        assert "mail/u/me@work.com/#drafts?compose=m1" in result

    def test_an_unknown_account_is_an_error(self, mail):
        result = mail.tool.execute({"action": "search", "query": "x", "account": "nope.com"})
        assert result.startswith("Error: Unknown Google account")

    def test_the_description_lists_the_accounts(self, mail):
        assert "me@home.com, me@work.com (key: work)" in mail.tool.description


class TestGroups:
    @pytest.mark.parametrize(
        "group, account, expected",
        [
            ("beta@work.com", None, "work"),
            ("beta@home.com", None, PRIMARY),
            ("beta@elsewhere.com", None, PRIMARY),
            ("beta@home.com", "me@work.com", "work"),
        ],
    )
    def test_the_account_on_the_groups_domain_manages_it(self, group, account, expected):
        tool = GoogleGroupsTool(LOGGER, _grants())
        assert tool.choose_connection(group, account).account.key == expected


class TestCalendar:
    @pytest.fixture
    def calendar(self, monkeypatch):
        """The tool, and the accounts each call reached."""
        tool = GoogleCalendarTool(LOGGER, _grants(CALENDAR))
        reached: list[str] = []

        def clients(targets):
            reached.extend(t.account.key for t in targets)
            client = MagicMock()
            client.list_calendars.return_value = []
            client.get_today_events.return_value = EventList()
            return [(t, client) for t in targets], []

        monkeypatch.setattr(tool, "clients", clients)
        return SimpleNamespace(tool=tool, reached=reached)

    def test_reads_of_the_primary_calendar_cover_every_account(self, calendar):
        result = calendar.tool.execute({"action": "list_today"})
        assert calendar.reached == [PRIMARY, "work"]
        assert result.count("No events scheduled for today.") == 2

    def test_writes_go_to_the_default_account(self, calendar):
        calendar.tool.execute({"action": "delete", "event_id": "e1"})
        assert calendar.reached == [PRIMARY]

    def test_writes_go_to_the_named_account(self, calendar):
        calendar.tool.execute({"action": "delete", "event_id": "e1", "account": "work"})
        assert calendar.reached == ["work"]

    def test_a_calendar_id_is_read_from_one_account(self, calendar):
        calendar.tool.execute({"action": "list_today", "calendar_id": "team@group.calendar"})
        assert calendar.reached == [PRIMARY]
