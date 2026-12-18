---
name: beads
description: Use when working in a repository that uses bd or Beads for durable project task tracking, issue dependencies, blocker management, multi-session handoff, or shared work memory. Trigger when the user asks to find ready work, claim or close tasks, create follow-up work, inspect blockers, recover project context, or choose between local planning and persistent project tracking.
---

# Beads

Use Beads as the shared project task system. Local plans, scratch files, and personal memories are useful, but they are not the durable source of truth for project work.

## First Step

Run the project brief if its output has not arrived through the startup hook:

```bash
scripts/harness brief
```

In this harness `scripts/harness brief` is the session start — prefer it over `bd prime`, which is the generic fallback.

If the brief fails, check the workspace below and report the failure. Follow the repository workflow rather than loading generic Beads context:

```bash
bd where
```

## Preferred Route

Use the `bd` CLI when shell access is available. It is the most compact and direct Beads interface.

## Core CLI Workflow

1. Find work:

```bash
bd ready
bd list --status=open
bd list --status=in_progress
```

2. Inspect before editing:

```bash
bd show <id>
```

3. Claim work atomically:

```bash
bd update <id> --claim
```

4. Create durable follow-up work when implementation reveals new tasks:

```bash
bd create "Short title" --description="Why this exists and what needs to be done" --type=task --priority=2
```

5. Close completed work:

```bash
bd close <id> --reason="Completed"
```

## What Belongs In Beads

Use Beads for:

- shared project tasks
- blockers and dependencies
- discovered follow-up work
- work that must survive thread reset, compaction, or handoff
- status that another person or agent should be able to resume

Use agent-local planning tools only for the current turn's execution checklist. Do not treat them as shared project state.

## Rules

- Do not create markdown TODO files as the source of truth when Beads is available.
- Do not use `bd edit`; it opens an interactive editor. Use `bd update` flags instead.
- `bd delete` without `--force` only previews and still exits 0 — pass `--force` to actually delete.
- Prefer `--json` when parsing `bd` output programmatically.
- Close tasks only when the work is actually complete; update claims and progress as work proceeds.

## How the ledger reaches git

The ledger lives in a local Dolt database under `.beads/`, which git ignores — a normal `git push` carries none of it. It travels on its own ref (`refs/dolt/data`), moved only by `bd dolt push` and fetched back with `bd dolt pull`; `scripts/harness ledger-push` is the session-close step that runs the push. `.beads/issues.jsonl` is a passive export for human-readable diffs, not the source of truth.

The harness disables bd auto-export (`export.auto=false`): its plain export can omit memories. Regenerate manually with `bd export --include-memories`, as the gate and ledger-push procedure require.

Regen the export right after deleting a bead: some `bd` commands auto-import a stale `.beads/issues.jsonl`, resurrecting the bead.

## A bead queued for a local model carries its own spec

Small models execute well only when the bead says what done looks like: `--design` and `--acceptance` filled in, plus a `local-ok` label. `bd ready --label local-ok` is the local queue, and the gate fails a `local-ok` bead missing either — fill both in, or drop the label.

## Export freshness

The gate checks the committed ledger export matches the ledger: it refreshes a stale tracked `.beads/issues.jsonl` in place with a note line and passes, while a missing, untracked, or gitignored export — or a failed regen — still fails. The pre-commit hook keeps the committed file fresh at commit time; the committed file is what a fresh clone hydrates from.

## Memory that another session can find

`bd remember` / `bd recall` is the durable, cross-tool memory: every agent here has `bd`, and the brief already prints the keys. Your tool's own memory — Claude Code's memory directory, opencode's equivalent — stays native and useful, but it is invisible to every other tool, so keep pointers there and the fact itself in `bd remember`.
