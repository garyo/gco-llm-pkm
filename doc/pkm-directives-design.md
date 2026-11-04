# @pkm directives: instructions typed into a note

Status: one-shot directives implemented 2026-11-04; recurring ones designed, not built.

## Goal

Type `@pkm clean this up` in a note, in any editor, and the server does it: an agent reads
the note, rewrites the text the directive points at, and removes the directive. Nothing to
open, no chat. A directive the agent can't make sense of stays in the note, marked, with
its reason.

## The format

A directive is `@pkm` (or `@pkm,` / `@pkm:`) followed by an instruction that runs to
the end of the line:

```markdown
# Setlist
@pkm sort these alphabetically and fix capitalization
- moon river
- fly me to the moon @pkm clean this up
```

- `@pkm` counts only after whitespace or at the start of a line (so `me@pkm.com`
  doesn't), and never in frontmatter, fenced code, code spans, query blocks, backlinks
  lists, or machine-written sections (`Heartbeat`, `TickTick Review`, `PKM Directives`),
  nor anywhere in the Logseq archive or a dot-directory such as `.pkm/`.
- `@pkm?` is a directive that couldn't be carried out, followed by ` — reason`. Deleting
  the `?` makes it pending again; the reason then reads as part of the instruction.
- An instruction starting `hourly`, `daily`, `nightly`, `weekly` or a day and time
  (`Sun 2am`, `friday 14:30`) is recurring. Those are recognized but not yet run.

## The region

Which text a directive may change is decided by fixed rules, never by the model:

| Where the directive is | Region |
|---|---|
| On a line of its own (a list marker or checkbox before it is fine) | Its section, sub-sections included, up to the next heading of the same or a higher level |
| On a line of its own, before the first heading | The whole note after the frontmatter |
| At the end of a list item | That item and its sub-items |
| At the end of a paragraph line | That paragraph |
| At the end of a heading | That heading line |

Leading and trailing blank lines are left out. Query blocks, backlinks lists and
machine-written sub-sections inside a region are shown to the agent as `⟦kept N⟧` lines
and put back verbatim; an answer that drops or repeats one is refused.

The agent sees the whole note, with the region between `⟪region⟫` and `⟪/region⟫` and
the directive removed from it; text on either side is cut to keep the total near 40k
characters. Machine-maintained blocks outside the region are blanked.

## When it runs

`DirectiveRunner` listens to the file watcher's `file_changed` events. A note runs once it
has gone two minutes without changing, so a half-typed directive isn't acted on while
you pause mid-sentence. On startup every note containing `@pkm` is queued too, for
directives written while the server was down.

One worker thread handles notes one at a time, and the directives in a note one at a
time, reading the note again before each. The server's own writes queue the note again;
the next pass finds nothing pending and does nothing.

## The agent

A `TaskExecutor` tool loop with the directive system prompt (`runner.SYSTEM_PROMPT`) and
every registered tool, so an instruction can also act elsewhere ("make a TickTick task for
this", "move this to my Travel page"). Model role `directives` (`MODEL_DIRECTIVES`,
default Sonnet); at most 12 turns and 40k output tokens per directive. Runs count against
the scheduler's daily budget, and none start once it's used up.

The final reply is `<summary>…</summary>` plus `<region>…</region>` with the region's new
text, or `<region>` left out when the region should stay as it is (the directive is still
removed). `<unclear>…</unclear>`, a reply with neither part, or a tool-loop error marks the
directive failed.

## Writing back

The new note text is the snapshot the agent worked from with the region spliced in,
written through `FileEditor` with that snapshot's hash. Edits made meanwhile elsewhere in
the note are three-way merged; an edit to the same lines is a conflict, and the directive
is marked failed rather than overwriting it. An answer that introduces a new pending
directive is refused, so a directive can't trigger another.

## Failure, record and undo

- **Failed:** the directive becomes `@pkm? … — reason` and an ntfy push goes out.
- **Done:** a line under `## PKM Directives` in the day's journal links to the section
  and gives the instruction and the agent's summary. When the region changed, the line is
  followed by the region's previous text in a fenced block, for undo by copy and paste.
  The fence keeps any `@pkm` or query markers in it inert.

## Settings

- `PKM_DIRECTIVES=on|off`: default on, except in debug mode, so a dev server doesn't act
  on notes the production server also sees. The MCP server never runs directives.
- `MODEL_DIRECTIVES`: the model, as for the other roles.

## Next: recurring directives

`@pkm nightly update this section with …` keeps running, so it can't rewrite the user's
own text each time. After the first parse the server would turn it into a block it owns,
like a query block:

```markdown
<!-- @pkm nightly: update with … -->
…generated text…
<!-- /@pkm -->
```

- The block in the note is the only record of the job: editing the instruction re-parses
  it, deleting the block cancels it. A startup scan rebuilds the schedule from the notes.
- Schedules are parsed by code (`SCHEDULE_RE`); unusual ones might fall back to the
  model, translated to a cron rule.
- Runs go through the scheduler dispatcher and its budget. An hourly job could skip runs
  whose inputs haven't changed.
