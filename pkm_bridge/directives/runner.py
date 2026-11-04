"""Carries out `@pkm` directives. Once a note has gone unchanged for a while, each pending
directive in it goes to an agent with the note around it for context, and the agent's
answer replaces the directive's region. The agent may also act elsewhere with its tools.

Writes go through FileEditor with the hash of the text the answer was computed from, so
edits made meanwhile elsewhere in the note are merged, never overwritten. Each directive
carried out is logged, with the region's previous text, in the day's journal; one that
can't be is marked `@pkm?` with the reason, and pushed via ntfy.
"""

import logging
import os
import posixpath
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, tzinfo
from typing import Any

from .. import ntfy
from ..database import get_db
from ..events import SSEEventManager
from ..file_editor import ConflictError, FileEditor
from ..models import get_role_model
from ..scheduler.dispatcher import daily_budget_fraction, prompt_with_date
from ..scheduler.executor import TaskExecutor
from ..scheduler.repository import DailyTokenUsageRepository
from ..tools.note_writing import append_to_journal, rewrite_note
from .parse import Directive, Region, context_for, find_directives, mark_failed, region_for, splice

logger = logging.getLogger(__name__)

QUIET = 120.0  # seconds a note must go unchanged before its directives run
JOURNAL_HEADING = "## PKM Directives"
MAX_REASON = 300

SYSTEM_PROMPT = """\
You carry out an @pkm directive: an instruction Gary typed into one of his Markdown notes
for you to act on. You run in the background; only the server reads your reply, and it
applies it to the note.

The directive applies to a region of the note, shown between ⟪region⟫ and ⟪/region⟫ with
the rest of the note around it for context. The directive itself has already been taken
out of the region. Your reply replaces the region.

Instructions are short, e.g. "clean this up" (fix typos, capitalization, punctuation and
formatting; don't otherwise reword), "sort these by date", "summarize this", "make a
TickTick task for this", "move this to my Travel page". Use your tools to look things up
or to act elsewhere (TickTick, calendar, other notes, notifications), but never edit this
note with them: change it only through your reply.

Rules for the region's new text:
- Change only what the instruction asks for. Keep everything else exactly, including list
  markers, indentation, links, #tags, `^anchor` heading suffixes and ✅ stamps.
- A line like ⟦kept 1⟧ stands for a machine-maintained block. Keep each one, once,
  unchanged, on a line of its own.
- Leave any other @pkm directives as they are, and write no new ones.
- Links are relative paths from this note, spaces as %20; never [[wiki]] links.

Reply with:
<summary>One line saying what you did</summary>
<region>
The complete new text of the region
</region>
Leave out <region> when the region should stay as it is (say, you only acted elsewhere).

If you can't tell what Gary wants, or can't do it, reply instead with:
<unclear>One line saying what's missing or what went wrong</unclear>
"""

_SUMMARY_RE = re.compile(r"<summary>\s*(.*?)\s*</summary>", re.S)
_REGION_RE = re.compile(r"<region>\n?(.*)</region>", re.S)
_UNCLEAR_RE = re.compile(r"<unclear>\s*(.*?)\s*</unclear>", re.S)


def directives_enabled(debug: bool) -> bool:
    """Whether directives run: PKM_DIRECTIVES=on|off, else on unless in debug mode."""
    setting = os.getenv("PKM_DIRECTIVES", "").strip().lower()
    return setting == "on" if setting in ("on", "off") else not debug


@dataclass(frozen=True)
class Answer:
    summary: str
    region: str | None  # new text of the region, None to keep it
    unclear: str | None  # why the directive couldn't be carried out


def parse_answer(reply: str) -> Answer:
    """The agent's final reply, read for its <summary>, <region> and <unclear> parts."""
    if m := _UNCLEAR_RE.search(reply):
        return Answer("", None, m.group(1) or "no reason given")
    summary = _SUMMARY_RE.search(reply)
    region = _REGION_RE.search(reply)
    if not summary and not region:
        return Answer("", None, "the agent's reply had no result in it")
    return Answer(summary.group(1) if summary else "", region.group(1) if region else None, None)


class DirectiveRunner:
    """Watches the org notes and carries out the `@pkm` directives in them, one at a time."""

    def __init__(
        self,
        editor: FileEditor,
        executor: TaskExecutor,
        tz: tzinfo | None,
        quiet: float = QUIET,
    ):
        if editor.org_dir is None:
            raise ValueError("Directives need an org notes directory")
        self.editor = editor
        self.root = editor.org_dir.resolve()
        self.executor = executor
        self.tz = tz
        self.quiet = quiet
        self._changed = threading.Condition()
        self._pending: dict[str, float] = {}  # note → monotonic time of its last change

    # -- watching ------------------------------------------------------------------------

    def start(self, events: SSEEventManager) -> None:
        """Run directives in notes as they settle, starting with any already waiting."""
        events.add_listener(self.on_event)
        threading.Thread(target=self._work, name="pkm-directives", daemon=True).start()
        threading.Thread(target=self.scan, name="pkm-directives-scan", daemon=True).start()

    def scan(self) -> None:
        """Queue every org note that mentions @pkm: some may have been written while the
        server was down."""
        now = time.monotonic()
        for full in self.root.rglob("*.md"):
            path = f"org:{full.relative_to(self.root).as_posix()}"
            if not is_note(path):
                continue
            try:
                if "@pkm" in full.read_text(encoding="utf-8", errors="replace"):
                    self.note_change(path, now)
            except OSError as e:
                logger.warning(f"Directive scan could not read {path}: {e}")

    def on_event(self, event_type: str, data: dict) -> None:
        """Event listener: a changed note is queued."""
        file = data.get("file") or ""
        if event_type == "file_changed" and is_note(file):
            self.note_change(file, time.monotonic())

    def note_change(self, path: str, now: float) -> None:
        """Record that note `path` changed at monotonic time `now`."""
        with self._changed:
            self._pending[path] = now
            self._changed.notify()

    def due(self, now: float) -> tuple[list[str], float | None]:
        """Notes that have been quiet long enough at `now`, and the seconds until the next
        one will be (None if no other note is waiting)."""
        ready = [p for p, t in self._pending.items() if now - t >= self.quiet]
        waits = [t + self.quiet - now for p, t in self._pending.items() if p not in ready]
        return ready, min(waits, default=None)

    def _work(self) -> None:
        while True:
            with self._changed:
                ready, wait = self.due(time.monotonic())
                while not ready:
                    self._changed.wait(wait)
                    ready, wait = self.due(time.monotonic())
                for path in ready:
                    del self._pending[path]
            for path in ready:
                try:
                    self.run_note(path)
                except Exception:
                    logger.exception(f"Directives failed in {path}")

    # -- carrying out --------------------------------------------------------------------

    def run_note(self, path: str) -> list[dict[str, Any]]:
        """Carry out the pending directives in note `path` ("org:…"), one at a time.

        Returns one {"path", "instruction", "status": "done"|"failed", "detail"} per
        directive.
        """
        outcomes = []
        tried: set[str] = set()
        while True:
            try:
                current = self.editor.read_file(path, max_chars=None)
            except ValueError:  # deleted or renamed meanwhile
                return outcomes
            directives = find_directives(current["content"])
            pending = [d for d in directives if d.pending and d.text not in tried]
            if not pending:
                return outcomes
            d = pending[0]
            tried.add(d.text)
            outcomes.append(self._run(current, d))

    def _run(self, current: dict[str, Any], d: Directive) -> dict[str, Any]:
        path, text = current["path"], current["content"]
        logger.info(f"Directive in {path}: {d.instruction!r}")
        if not d.instruction:
            return self._fail(path, d, "no instruction after @pkm")
        if not self._within_budget():
            return self._fail(path, d, "the daily budget for background work is used up")

        region = region_for(text, d)
        result = self.executor.execute(
            self._prompt(path, text, region, d),
            max_turns=12,
            max_output_tokens=40_000,
            model=get_role_model("directives"),
        )
        self._record_usage(result)
        if result["error"]:
            return self._fail(path, d, f"error: {result['error']}")
        answer = parse_answer(result["text"])
        if answer.unclear:
            return self._fail(path, d, answer.unclear)

        new_region = region.text if answer.region is None else answer.region
        try:
            new_text = splice(text, region, new_region)
        except ValueError as e:
            return self._fail(path, d, str(e))
        if _introduced(text, new_text):
            return self._fail(path, d, "the answer contained a new @pkm directive")
        try:
            self.editor.write_file(path, new_text, base_hash=current["hash"])
        except ConflictError:
            return self._fail(path, d, "the region was changed while I worked on it")

        changed = new_region.strip("\n") != region.text.strip("\n")
        self._log(path, region, d, answer.summary, region.before if changed else None)
        return {
            "path": path,
            "instruction": d.instruction,
            "status": "done",
            "detail": answer.summary,
        }

    def _prompt(self, path: str, text: str, region: Region, d: Directive) -> str:
        where = f'section "{region.heading}"' if region.scope == "section" else region.scope
        prompt = (
            f"Note: {path}\n"
            f"Directive: {d.instruction}\n"
            f"Region: the {where} the directive was in\n\n"
            f"<note>\n{context_for(text, region)}\n</note>"
        )
        return prompt_with_date(prompt, self.tz)

    def _fail(self, path: str, d: Directive, reason: str) -> dict[str, Any]:
        reason = reason[:MAX_REASON]
        logger.warning(f"Directive in {path} not carried out ({d.instruction!r}): {reason}")
        try:
            current = self.editor.read_file(path, max_chars=None)["content"]
            if mark_failed(current, d, reason) is not None:
                rewrite_note(self.editor, path, lambda t: mark_failed(t, d, reason) or t)
        except (ValueError, ConflictError) as e:
            logger.error(f"Could not mark the directive in {path} as failed: {e}")
        try:
            ntfy.send(f"{path}: {d.instruction}\n{reason}", title="@pkm couldn't do it")
        except ntfy.NtfyError as e:
            logger.warning(f"Directive failure not pushed: {e}")
        return {"path": path, "instruction": d.instruction, "status": "failed", "detail": reason}

    def _log(
        self, path: str, region: Region, d: Directive, summary: str, before: str | None
    ) -> None:
        """Record the directive in today's journal, with the region's text before it ran."""
        now = datetime.now(self.tz)
        rel = path.removeprefix("org:")
        target = posixpath.relpath(rel, "journals").replace(" ", "%20")
        link = f"{target}#{region.slug}" if region.slug else target
        label = region.heading or posixpath.basename(rel).removesuffix(".md")
        lines = [f"- {now:%H:%M} [{label}]({link}): “{d.instruction}” — {summary or 'done'}"]
        if before is not None:
            fence = "`" * max([3, *(len(run) + 1 for run in re.findall(r"`+", before))])
            body = [f"  {line}" if line else "" for line in before.split("\n")]
            lines += [f"  {fence}text", *body, f"  {fence}"]
        try:
            append_to_journal(
                self.editor, now.date().isoformat(), "\n".join(lines), JOURNAL_HEADING
            )
        except (ValueError, ConflictError) as e:
            logger.error(f"Could not log the directive in {path} to the journal: {e}")

    # -- budget --------------------------------------------------------------------------

    def _within_budget(self) -> bool:
        db = get_db()
        try:
            return daily_budget_fraction(DailyTokenUsageRepository.get_today(db)) < 1.0
        finally:
            db.close()

    def _record_usage(self, result: dict[str, Any]) -> None:
        db = get_db()
        try:
            DailyTokenUsageRepository.record_usage(
                db,
                input_tokens=result["input_tokens"],
                output_tokens=result["output_tokens"],
                cache_write_tokens=result["cache_write_tokens"],
                cache_read_tokens=result["cache_read_tokens"],
                cost_usd=result["cost_usd"],
            )
        finally:
            db.close()


def is_note(path: str) -> bool:
    """Whether `path` ("org:…") is a Markdown note directives may be in: not in the
    read-only archive, nor in a dot-directory such as .pkm/ (skills, rules)."""
    rel = path.removeprefix("org:")
    return (
        path.startswith("org:")
        and rel.endswith(".md")
        and not any(part.startswith(".") for part in rel.split("/"))
    )


def _introduced(old: str, new: str) -> bool:
    """Whether `new` has a pending directive that `old` didn't."""
    before = {d.text for d in find_directives(old) if d.pending}
    return any(d.pending and d.text not in before for d in find_directives(new))
