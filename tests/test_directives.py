"""Tests for @pkm directives: finding them, their regions, and the runner."""

import logging

import pytest

from pkm_bridge import ntfy
from pkm_bridge.directives.parse import (
    context_for,
    find_directives,
    mark_failed,
    region_for,
    splice,
)
from pkm_bridge.directives.runner import DirectiveRunner, directives_enabled, parse_answer
from pkm_bridge.file_editor import FileEditor

LOG = logging.getLogger("test")

SONGS = """\
---
title: Songs
---

# Setlist

- moon river @pkm clean this up
  - sub item
- hey jude

## Notes
@pkm sort these
zebra
apple

<!-- query: Music -->
### copied
<!-- /query abcd1234 -->

# Other
Unrelated text.
"""


def only(text: str):
    (d,) = find_directives(text)
    return d


# -- finding ------------------------------------------------------------------------------


def test_finds_inline_and_own_line_directives():
    inline, own = find_directives(SONGS)
    assert (inline.line, inline.instruction, inline.own_line) == (6, "clean this up", False)
    assert (own.line, own.instruction, own.own_line) == (11, "sort these", True)
    assert inline.pending and own.pending


@pytest.mark.parametrize(
    "text",
    [
        "Mail me at me@pkm.com\n",
        "Use `@pkm clean` to ask\n",
        "```\n@pkm in a fence\n```\n",
        "<!-- query: x -->\n@pkm in results\n<!-- /query -->\n",
        "# Heartbeat (14:05)\n@pkm in a machine section\n",
        "# PKM Directives\n- “clean” @pkm done\n",
        "---\ntitle: @pkm in frontmatter\n---\n",
        "@pkmfoo isn't one\n",
        "@pkm.com isn't one\n",
    ],
)
def test_ignores_directives_where_they_dont_count(text):
    assert find_directives(text) == []


@pytest.mark.parametrize("sep", [",", ":", ";", ""])
def test_punctuation_after_the_trigger(sep):
    d = only(f"# A\n- dentist Tue @pkm{sep} add the actual time & date for this appt\n")
    assert d.instruction == "add the actual time & date for this appt"
    marked = mark_failed(f"# A\n- x @pkm{sep} do it\n", only(f"# A\n- x @pkm{sep} do it\n"), "why")
    assert f"- x @pkm?{sep} do it — why" in marked


def test_list_marker_and_checkbox_still_count_as_own_line():
    assert only("# A\n- [ ] @pkm tidy\n").own_line
    assert only("# A\n1. @pkm tidy\n").own_line
    assert not only("# A\n- task @pkm tidy\n").own_line


def test_failed_and_recurring_directives_are_not_pending():
    failed = only("# A\n@pkm? tidy — too vague\n")
    assert failed.failed and not failed.pending
    for when in ("nightly", "Weekly", "Sun 2am", "sunday 14:30", "hourly"):
        d = only(f"# A\n@pkm {when} update this\n")
        assert d.schedule and not d.pending
    assert only("# A\n@pkm summarize daily notes\n").pending


# -- regions ------------------------------------------------------------------------------


def test_inline_directive_on_list_item_covers_its_sub_items():
    r = region_for(SONGS, find_directives(SONGS)[0])
    assert (r.scope, r.heading, r.slug) == ("item", "Setlist", "setlist")
    assert r.text == "- moon river\n  - sub item"


def test_own_line_directive_covers_its_section_and_keeps_machine_blocks():
    r = region_for(SONGS, find_directives(SONGS)[1])
    assert (r.scope, r.heading) == ("section", "Setlist › Notes")
    assert r.text == "zebra\napple\n\n⟦kept 1⟧"
    assert r.kept == ("<!-- query: Music -->\n### copied\n<!-- /query abcd1234 -->",)
    assert "<!-- query: Music -->" in r.before


def test_own_line_directive_takes_sub_sections():
    text = "# Top\n@pkm tidy\nintro\n## Sub\nmore\n# Next\nnot this\n"
    assert region_for(text, only(text)).text == "intro\n## Sub\nmore"


def test_machine_sub_sections_are_kept():
    text = "# Misc\n@pkm tidy\nstuff\n## Heartbeat (14:05)\n- checked mail\n\n# Next\n"
    r = region_for(text, only(text))
    assert r.text == "stuff\n⟦kept 1⟧"
    assert r.kept == ("## Heartbeat (14:05)\n- checked mail",)


def test_directive_before_first_heading_covers_the_note():
    text = "---\ntitle: x\n---\n@pkm tidy\n\n# A\nbody\n"
    r = region_for(text, only(text))
    assert (r.scope, r.text) == ("note", "\n# A\nbody")


def test_inline_directive_in_paragraph_covers_the_paragraph():
    text = "# A\n\nfirst line\nsecond line @pkm fix\n\nnext para\n"
    r = region_for(text, only(text))
    assert (r.scope, r.text) == ("paragraph", "first line\nsecond line")


def test_splice_replaces_the_region_and_restores_kept_blocks():
    d = find_directives(SONGS)[1]
    r = region_for(SONGS, d)
    out = splice(SONGS, r, "apple\nzebra\n\n⟦kept 1⟧\n")
    assert "## Notes\napple\nzebra\n\n<!-- query: Music -->\n### copied\n" in out
    assert "@pkm sort these" not in out
    assert out.endswith("# Other\nUnrelated text.\n")


def test_splice_refuses_an_answer_that_drops_a_kept_block():
    r = region_for(SONGS, find_directives(SONGS)[1])
    with pytest.raises(ValueError, match="dropped"):
        splice(SONGS, r, "apple\nzebra")


def test_unchanged_answer_just_removes_the_directive():
    d = find_directives(SONGS)[0]
    r = region_for(SONGS, d)
    assert "- moon river\n  - sub item\n- hey jude" in splice(SONGS, r, r.text)


def test_mark_failed_adds_question_mark_and_reason():
    out = mark_failed(SONGS, find_directives(SONGS)[0], "which\nsongs?")
    assert "- moon river @pkm? clean this up — which songs?" in out
    assert mark_failed("# A\nnothing\n", find_directives(SONGS)[0], "x") is None


def test_context_marks_the_region_and_is_cut_to_size():
    d = find_directives(SONGS)[0]
    ctx = context_for(SONGS, region_for(SONGS, d))
    assert "⟪region⟫\n- moon river\n  - sub item\n⟪/region⟫\n- hey jude" in ctx
    long = "# A\n" + "words\n" * 5000 + "- x @pkm tidy\n" + "more\n" * 5000
    ctx = context_for(long, region_for(long, only(long)), limit=1000)
    assert len(ctx) < 1200 and ctx.startswith("[…]") and ctx.endswith("[…]")


# -- answers ------------------------------------------------------------------------------


def test_parse_answer():
    a = parse_answer("<summary>Fixed 2 typos</summary>\n<region>\nnew\ntext\n</region>")
    assert (a.summary, a.region, a.unclear) == ("Fixed 2 typos", "new\ntext\n", None)
    assert parse_answer("<summary>Made a task</summary>").region is None
    assert parse_answer("<unclear>Which list?</unclear>").unclear == "Which list?"
    assert parse_answer("I did it!").unclear


def test_directives_enabled(monkeypatch):
    monkeypatch.delenv("PKM_DIRECTIVES", raising=False)
    assert directives_enabled(debug=False) and not directives_enabled(debug=True)
    monkeypatch.setenv("PKM_DIRECTIVES", "on")
    assert directives_enabled(debug=True)
    monkeypatch.setenv("PKM_DIRECTIVES", "off")
    assert not directives_enabled(debug=False)


# -- the runner ---------------------------------------------------------------------------


class FakeExecutor:
    """Answers each prompt with the next reply; records the prompts."""

    def __init__(self, *replies: str, error: str | None = None):
        self.replies = list(replies)
        self.prompts: list[str] = []
        self.error = error

    def execute(self, prompt, **kwargs):
        self.prompts.append(prompt)
        usage = dict.fromkeys(
            ("input_tokens", "output_tokens", "cache_write_tokens", "cache_read_tokens"), 0
        )
        reply = self.replies.pop(0) if self.replies else ""
        return {**usage, "cost_usd": 0.0, "text": reply, "error": self.error}


@pytest.fixture
def org(tmp_path):
    org = tmp_path / "org"
    (org / "journals").mkdir(parents=True)
    (org / "pages").mkdir()
    (org / "pages" / "songs.md").write_text(SONGS)
    return org


@pytest.fixture(autouse=True)
def pushes(monkeypatch):
    sent = []
    monkeypatch.setattr(ntfy, "send", lambda message, **kwargs: sent.append(message))
    return sent


@pytest.fixture(autouse=True)
def no_db(monkeypatch):
    monkeypatch.setattr(DirectiveRunner, "_within_budget", lambda self: True)
    monkeypatch.setattr(DirectiveRunner, "_record_usage", lambda self, result: None)


def make_runner(org, executor):
    return DirectiveRunner(FileEditor(LOG, str(org), ""), executor, None)


def journal(org) -> str:
    (path,) = (org / "journals").glob("*.md")
    return path.read_text()


def test_runner_rewrites_regions_and_logs_them(org):
    executor = FakeExecutor(
        "<summary>Capitalized it</summary><region>\n- Moon River\n  - sub item\n</region>",
        "<summary>Sorted</summary><region>\napple\nzebra\n\n⟦kept 1⟧\n</region>",
    )
    outcomes = make_runner(org, executor).run_note("org:pages/songs.md")

    assert [o["status"] for o in outcomes] == ["done", "done"]
    text = (org / "pages" / "songs.md").read_text()
    assert "# Setlist\n\n- Moon River\n  - sub item\n- hey jude\n\n## Notes\napple\nzebra\n" in text
    assert "<!-- query: Music -->\n### copied\n<!-- /query abcd1234 -->" in text
    assert "@pkm" not in text
    assert "Directive: clean this up" in executor.prompts[0]
    assert 'Region: the section "Setlist › Notes"' in executor.prompts[1]

    log = journal(org)
    assert "\n# PKM Directives\n" in log
    assert "[Setlist](../pages/songs.md#setlist): “clean this up” — Capitalized it" in log
    assert "  ```text\n  - moon river\n    - sub item\n  ```" in log
    assert find_directives(log) == []


def test_runner_marks_unclear_directives_and_pushes(org, pushes):
    executor = FakeExecutor("<unclear>Clean what, exactly?</unclear>", error=None)
    outcomes = make_runner(org, executor).run_note("org:pages/songs.md")

    assert [o["status"] for o in outcomes] == ["failed", "failed"]
    text = (org / "pages" / "songs.md").read_text()
    assert "- moon river @pkm? clean this up — Clean what, exactly?" in text
    assert "@pkm? sort these — the agent's reply had no result in it" in text
    assert len(pushes) == 2
    assert not list((org / "journals").glob("*.md"))


def test_runner_refuses_answers_with_new_directives(org):
    executor = FakeExecutor("<summary>x</summary><region>\n- moon @pkm again\n</region>")
    outcome = make_runner(org, executor).run_note("org:pages/songs.md")[0]
    assert outcome["status"] == "failed" and "new @pkm" in outcome["detail"]


def test_runner_keeps_edits_made_while_it_worked(org):
    page = org / "pages" / "songs.md"

    class EditingExecutor(FakeExecutor):
        def execute(self, prompt, **kwargs):
            page.write_text(page.read_text().replace("Unrelated text.", "Edited meanwhile."))
            return super().execute(prompt, **kwargs)

    executor = EditingExecutor("<summary>Made a TickTick task</summary>", "<unclear>no</unclear>")
    runner = make_runner(org, executor)
    runner.editor.read_file("org:pages/songs.md", max_chars=None)  # base known to the store
    runner.run_note("org:pages/songs.md")

    text = page.read_text()
    assert "Edited meanwhile." in text
    assert "- moon river\n  - sub item" in text  # directive removed, region kept
    assert "Made a TickTick task" in journal(org)
    assert "```text" not in journal(org)  # region unchanged, so nothing to undo


def test_runner_reports_executor_errors(org):
    outcome = make_runner(org, FakeExecutor(error="budget")).run_note("org:pages/songs.md")[0]
    assert outcome["status"] == "failed" and outcome["detail"] == "error: budget"


def test_queueing_waits_for_quiet(org):
    runner = make_runner(org, FakeExecutor())
    runner.on_event("file_changed", {"file": "org:pages/songs.md"})
    runner.on_event("file_changed", {"file": "logseq:Personal/pages/x.md"})
    runner.on_event("file_deleted", {"file": "org:pages/gone.md"})
    runner.on_event("file_changed", {"file": "org:.pkm/skills/x.md"})
    assert list(runner._pending) == ["org:pages/songs.md"]

    runner._pending["org:pages/songs.md"] = 100.0
    assert runner.due(150.0) == ([], 70.0)
    assert runner.due(220.0) == (["org:pages/songs.md"], None)


def test_scan_queues_notes_that_mention_pkm(org):
    (org / "pages" / "plain.md").write_text("# Plain\n")
    (org / ".pkm").mkdir()
    (org / ".pkm" / "skill.md").write_text("@pkm hidden\n")
    runner = make_runner(org, FakeExecutor())
    runner.scan()
    assert list(runner._pending) == ["org:pages/songs.md"]
