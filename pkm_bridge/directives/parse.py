"""`@pkm` directives in a note: finding them, the region each one applies to, and splicing
an agent's answer back in. Text in, text out; the runner does the reading and writing.

See doc/pkm-directives-design.md.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from ..queries.notes import (
    LIST_ITEM_RE,
    indent,
    machine_block_ranges,
    nested_end,
    outside_fences,
    parse_note,
    split_blocks,
)

# "@pkm", "@pkm," or "@pkm:"; a "?" after it marks a failed one.
TRIGGER_RE = re.compile(r"(?<!\S)@pkm(?P<failed>\?)?[,:;]?(?=\s|$)")
_CODE_SPAN_RE = re.compile(r"(`+).+?\1")
# What may precede a directive that has its line to itself: a list marker and checkbox.
_MARKER_ONLY_RE = re.compile(r"^[ \t]*(?:(?:[-*+]|\d{1,9}[.)])[ \t]+(?:\[[ xX]\][ \t]+)?)?$")
_DAY = r"(?:mon|tues?|wed(?:nes)?|thu(?:rs)?|fri|sat(?:ur)?|sun)(?:day)?"
SCHEDULE_RE = re.compile(
    rf"^(?:hourly|daily|nightly|weekly|{_DAY}[ \t]+\d{{1,2}}(?::\d{{2}})?[ \t]*(?:am|pm)?)(?=\s|$)",
    re.I,
)
KEPT = "⟦kept {}⟧"  # stands in for a machine-maintained block inside a region


@dataclass(frozen=True)
class Directive:
    line: int  # 0-based
    col: int  # where "@pkm" starts in the line
    text: str  # the whole line, to find the directive again after other edits
    instruction: str
    own_line: bool  # nothing before it but a list marker
    failed: bool  # "@pkm?": tried, and couldn't be carried out
    schedule: str | None  # "nightly", "Sun 2am", …: a recurring directive

    @property
    def pending(self) -> bool:
        """A one-shot directive waiting to be carried out."""
        return not self.failed and self.schedule is None


@dataclass(frozen=True)
class Region:
    first: int  # 0-based line range [first, end) that the answer replaces
    end: int
    scope: str  # "note", "section", "item", "paragraph" or "line"
    heading: str  # path of the enclosing section, "" before the first heading
    slug: str  # its anchor
    text: str  # what the agent sees: the directive removed, KEPT lines for kept blocks
    kept: tuple[str, ...]  # the blocks behind KEPT 1, 2, …

    @property
    def before(self) -> str:
        """The region as it was, less the directive."""
        return "\n".join(_restore(self.text.split("\n"), self.kept))


def find_directives(text: str) -> list[Directive]:
    """Every `@pkm` in `text` that counts: outside frontmatter, fenced code, code spans,
    query blocks, backlinks lists and machine-written sections."""
    note = parse_note("", text)
    machine = {i for s in note.sections if s.machine for i in range(s.start, s.end)}
    found = []
    for i in outside_fences(note.lines, note.body_start):
        line = note.lines[i]
        if "@pkm" not in line or i in machine:
            continue
        masked = _CODE_SPAN_RE.sub(lambda m: " " * len(m.group()), line)
        if not (m := TRIGGER_RE.search(masked)):
            continue
        instruction = line[m.end() :].strip()
        schedule = SCHEDULE_RE.match(instruction)
        found.append(
            Directive(
                line=i,
                col=m.start(),
                text=line,
                instruction=instruction,
                own_line=bool(_MARKER_ONLY_RE.match(line[: m.start()])),
                failed=bool(m.group("failed")),
                schedule=schedule.group(0) if schedule else None,
            )
        )
    return found


def region_for(text: str, d: Directive) -> Region:
    """The region directive `d` in `text` applies to.

    On a line of its own, the section it's in, sub-sections included, or the whole note
    when it comes before the first heading. At the end of a line, that list item with
    its sub-items, or that paragraph.
    """
    note = parse_note("", text)
    lines = text.split("\n")
    section = max((s for s in note.sections if s.start <= d.line < s.end), key=lambda s: s.start)
    if d.own_line:
        if section.level == 0:
            first, end, scope = note.body_start, len(lines), "note"
        else:
            first, end, scope = section.start + 1, section.end, "section"
    elif LIST_ITEM_RE.match(lines[d.line]):
        depth = indent(lines[d.line])
        first, end, scope = d.line, nested_end(note.lines, d.line, section.end, depth), "item"
    else:
        blocks = split_blocks(note.lines, section.start + 1, section.body_end)
        first, end, scope = next(
            ((f, e, "paragraph") for f, e, kind in blocks if kind == "para" and f <= d.line < e),
            (d.line, d.line + 1, "line"),
        )
    while first < end and not lines[first].strip():
        first += 1
    while end > first and not lines[end - 1].strip():
        end -= 1

    # Query blocks, backlinks lists and machine-written sections are kept as they are.
    kept_spans = machine_block_ranges(lines) + [
        (s.start, _last_text_line(lines, s.start, s.end)) for s in note.sections if s.machine
    ]
    spans = {a: b for a, b in kept_spans if first <= a and b < end}
    shown: list[str] = []
    kept: list[str] = []
    i = first
    while i < end:
        if i in spans:
            kept.append("\n".join(lines[i : spans[i] + 1]))
            shown.append(KEPT.format(len(kept)))
            i = spans[i] + 1
            continue
        if i == d.line:
            if not d.own_line:
                shown.append(lines[i][: d.col].rstrip())
        else:
            shown.append(lines[i])
        i += 1
    heading = section.path_text if section.level else ""
    return Region(first, end, scope, heading, section.slug, "\n".join(shown), tuple(kept))


def splice(text: str, region: Region, new_text: str) -> str:
    """`text` with `region` replaced by `new_text`, its KEPT lines restored.

    Raises ValueError if `new_text` drops or repeats a KEPT line.
    """
    lines = text.split("\n")
    new_lines = new_text.strip("\n").split("\n") if new_text.strip() else []
    return "\n".join(lines[: region.first] + _restore(new_lines, region.kept) + lines[region.end :])


def mark_failed(text: str, d: Directive, reason: str) -> str | None:
    """`text` with directive `d` turned into `@pkm? … — reason`, or None if it's gone."""
    again = next((x for x in find_directives(text) if x.pending and x.text == d.text), None)
    if again is None:
        return None
    lines = text.split("\n")
    line = lines[again.line]
    reason = " ".join(reason.split())
    lines[again.line] = f"{line[: again.col]}@pkm?{line[again.col + 4 :]}" + (
        f" — {reason}" if reason else ""
    )
    return "\n".join(lines)


def context_for(text: str, region: Region, limit: int = 40_000) -> str:
    """The note with the region between ⟪region⟫ and ⟪/region⟫, machine-maintained blocks
    outside it blanked, and the text on either side cut to about `limit` in all."""
    lines = parse_note("", text).lines
    before = "\n".join(lines[: region.first])
    after = "\n".join(lines[region.end :])
    half = max(limit - len(region.text), 0) // 2
    if len(before) > half:
        before = "[…]\n" + before[len(before) - half :]
    if len(after) > half:
        after = after[:half] + "\n[…]"
    return f"{before}\n⟪region⟫\n{region.text}\n⟪/region⟫\n{after}"


def _last_text_line(lines: list[str], start: int, end: int) -> int:
    """The last non-blank line in [start, end), or `start` if there is none."""
    return next((i for i in range(end - 1, start, -1) if lines[i].strip()), start)


def _restore(lines: list[str], kept: tuple[str, ...]) -> list[str]:
    lines = list(lines)
    for n, block in enumerate(kept, 1):
        marker = KEPT.format(n)
        hits = [i for i, line in enumerate(lines) if line.strip() == marker]
        if len(hits) != 1:
            raise ValueError(f"the answer {'dropped' if not hits else 'repeated'} {marker}")
        lines[hits[0]] = block
    return lines
