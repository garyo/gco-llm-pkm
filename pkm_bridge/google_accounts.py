"""The Google accounts the PKM reaches, each with its own OAuth grants.

The primary account uses the GOOGLE_CLIENT_ID/GOOGLE_CLIENT_SECRET client and
stores its tokens under the plain service keys ("google_gmail",
"google_calendar"). Extra accounts are listed by short key in
GOOGLE_EXTRA_ACCOUNTS (e.g. "dss"); each reads GOOGLE_<KEY>_EMAIL and its own
client from GOOGLE_<KEY>_CLIENT_ID/GOOGLE_<KEY>_CLIENT_SECRET (falling back to
the primary's), and stores its tokens as "<service>:<key>".
"""

import logging
import os
import re
from dataclasses import dataclass
from typing import Any, Callable, Optional, TypeVar

from pkm_bridge.database import OAuthToken, get_db
from pkm_bridge.db_repository import OAuthRepository
from pkm_bridge.google_oauth import CALENDAR_SCOPES, GMAIL_SCOPES, GoogleOAuth, missing_scopes

logger = logging.getLogger(__name__)

PRIMARY = "primary"
T = TypeVar("T")
_ACCOUNT_KEY = re.compile(r"[a-z0-9]+")


@dataclass(frozen=True)
class GoogleService:
    key: str  # token key of the primary account's grant
    label: str
    slug: str  # path segment of its /auth/<slug>/... routes
    scopes: list[str]
    redirect_uri_env: str


GMAIL = GoogleService(
    "google_gmail", "Gmail", "google-gmail", GMAIL_SCOPES, "GOOGLE_GMAIL_REDIRECT_URI"
)
CALENDAR = GoogleService(
    "google_calendar", "Google Calendar", "google-calendar", CALENDAR_SCOPES, "GOOGLE_REDIRECT_URI"
)


@dataclass(frozen=True)
class GoogleAccount:
    key: str
    email: Optional[str] = None
    client_id: Optional[str] = None
    client_secret: Optional[str] = None

    @property
    def is_primary(self) -> bool:
        return self.key == PRIMARY

    @property
    def label(self) -> str:
        return self.email or self.key

    def matches(self, name: str) -> bool:
        """Whether `name` identifies this account: its key, address or mail domain."""
        name = name.strip().lower()
        email = (self.email or "").lower()
        return name == self.key or (bool(email) and name in (email, email.partition("@")[2]))


def google_accounts() -> list[GoogleAccount]:
    """The configured accounts, primary first."""
    accounts = [GoogleAccount(PRIMARY, os.getenv("GOOGLE_ACCOUNT_EMAIL") or None)]
    for key in os.getenv("GOOGLE_EXTRA_ACCOUNTS", "").lower().split(","):
        key = key.strip()
        if not key:
            continue
        if not _ACCOUNT_KEY.fullmatch(key) or key == PRIMARY:
            logger.warning(f"GOOGLE_EXTRA_ACCOUNTS: ignoring invalid account key {key!r}")
            continue
        env = f"GOOGLE_{key.upper()}_"
        accounts.append(
            GoogleAccount(
                key,
                os.getenv(env + "EMAIL") or None,
                os.getenv(env + "CLIENT_ID") or None,
                os.getenv(env + "CLIENT_SECRET") or None,
            )
        )
    return accounts


@dataclass(frozen=True)
class GoogleConnection:
    """One account's grant for one service."""

    account: GoogleAccount
    service: GoogleService
    oauth: Any  # GoogleOAuth, built from the account's client

    @property
    def token_key(self) -> str:
        if self.account.is_primary:
            return self.service.key
        return f"{self.service.key}:{self.account.key}"

    @property
    def label(self) -> str:
        if self.account.is_primary:
            return self.service.label
        return f"{self.service.label} ({self.account.label})"

    def route(self, action: str) -> str:
        """Path of this grant's /auth route for `action` (authorize, status, disconnect)."""
        path = f"/auth/{self.service.slug}/{action}"
        return path if self.account.is_primary else f"{path}?account={self.account.key}"

    def load_token(self, log: logging.Logger) -> Optional[OAuthToken]:
        """The stored token, refreshed if expired; None if unconnected or unusable."""
        try:
            db = get_db()
            try:
                return OAuthRepository.refresh_if_expired(db, self.token_key, self.oauth, log)
            finally:
                db.close()
        except Exception as e:
            log.error(f"Error loading {self.token_key} token: {e}")
            return None

    def credentials(self, token: OAuthToken):
        return self.oauth.credentials(token.access_token, token.refresh_token)


def google_connections(service: GoogleService) -> list[GoogleConnection]:
    """A connection per configured account whose OAuth client is complete."""
    connections = []
    for account in google_accounts():
        try:
            oauth = GoogleOAuth(
                scopes=service.scopes,
                redirect_uri_env=service.redirect_uri_env,
                client_id=account.client_id,
                client_secret=account.client_secret,
                login_hint=account.email,
            )
        except ValueError as e:
            logger.info(f"{service.label} not configured for {account.label}: {e}")
            continue
        connections.append(GoogleConnection(account, service, oauth))
    return connections


def select_connections(
    connections: list[GoogleConnection], account: Optional[str]
) -> list[GoogleConnection]:
    """The connections `account` identifies; all of them when it's empty.

    Raises:
        ValueError: if `account` matches none of them.
    """
    if not account:
        return connections
    chosen = [c for c in connections if c.account.matches(account)]
    if not chosen:
        known = ", ".join(c.account.label for c in connections)
        raise ValueError(f"Unknown Google account {account!r}; accounts: {known}")
    return chosen


def authorized(
    connections: list[GoogleConnection], scopes: list[str], log: logging.Logger
) -> tuple[list[tuple[GoogleConnection, OAuthToken]], list[str]]:
    """Usable tokens for `connections`, plus a note for each one that isn't usable."""
    usable, problems = [], []
    for conn in connections:
        token = conn.load_token(log)
        if not token:
            problems.append(f"{conn.label} not connected. Connect via {conn.route('authorize')}")
        elif missing := missing_scopes(token.scope, scopes):
            problems.append(
                f"The {conn.label} connection lacks scope {', '.join(missing)}. "
                f"Reconnect via {conn.route('authorize')} to grant it."
            )
        else:
            usable.append((conn, token))
    return usable, problems


def authorized_clients(
    connections: list[GoogleConnection],
    scopes: list[str],
    make_client: Callable[[Any], T],
    log: logging.Logger,
) -> tuple[list[tuple[GoogleConnection, T]], list[str]]:
    """An API client (made from credentials) per usable connection, plus problem notes."""
    tokens, problems = authorized(connections, scopes, log)
    clients = []
    for conn, token in tokens:
        try:
            clients.append((conn, make_client(conn.credentials(token))))
        except Exception as e:
            log.error(f"Error building {conn.label} client: {e}")
            problems.append(f"{conn.label} client error: {e}")
    return clients, problems


def accounts_help(connections: list[GoogleConnection]) -> str:
    """Tool-description text listing the accounts, when there's a choice."""
    if len(connections) < 2:
        return ""
    names = ", ".join(
        c.account.label if c.account.is_primary else f"{c.account.label} (key: {c.account.key})"
        for c in connections
    )
    return (
        f"\n\nGoogle accounts: {names}. The first is the default for anything that "
        "writes. `account` (an address, its domain or key) picks one."
    )


def by_account(results: list[tuple[GoogleConnection, str]]) -> str:
    """Per-account results, under a header for each when there's more than one."""
    if len(results) == 1:
        return results[0][1]
    return "\n\n".join(f"=== {conn.account.label} ===\n{text}" for conn, text in results)
