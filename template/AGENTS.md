<!-- tracks:
  scripts/brief.sh
  scripts/review.sh
  scripts/verify.sh
  scripts/wrap-up.sh
-->

# Working on this project

The harness contract: how work is found, proved, and left behind — same in
every project, for any agent in any tool (Claude Code, opencode, Codex).

**[CLAUDE.md](./CLAUDE.md) is the other half** — architecture, standards,
taste. Read it too; neither file repeats the other.

If `AGENTS.local.md` exists, read it too — additive guidance there
(installed once, never overwritten). Answers live in seeds (`harness/seat.md`,
`AGENTS.local.md`, `scripts/verify.steps.sh`, `scripts/review.scope.sh`,
`dashboard.toml`) and overlays (`harness/reviewers/*.md`); shared files are
never edited. A same-name `.claude/skills/` entry shadows the shared skill.

## Start every session with the brief

```bash
scripts/harness session
```

Claude Code (SessionStart hook) and opencode (`.opencode/plugins/harness-session.js`)
hand it to you. But the brief is *state* — if your tool didn't, run it
yourself first. Starting cold wastes ten minutes rediscovering the ledger.

## The ledger is beads, and it is the record

Work and discoveries live in `bd`, not TodoWrite, a markdown TODO list, or
your head — it survives the session ending.

```bash
bd ready                  # claimable work, nothing blocking it
bd show <id>              # the detail
bd q "<title>"            # capture a discovery in one line, get an id back
bd update <id> --claim    # → in_progress, before you implement
bd close <id> --reason "<what happened>"
```

**File the bead as planning begins** — the moment a task is real, not when
the commit-msg hook demands one — and move its status as the work moves.
The rest (`bd delete`, local-model beads, ledger→git, export freshness,
memory) lives in the `beads` skill.

## Prove it with the gate

```bash
scripts/harness verify          # quick steps + project probes
scripts/harness verify --quick  # quick steps only — iterate here
scripts/harness verify --full   # also full-only project steps, when configured
```

Run this, not raw builds: one line per step. Steps: `scripts/verify.steps.sh`;
gate guidance: `AGENTS.local.md`.

## The review pass is standing, not optional

Every change worth committing gets reviewed by agents that didn't write it:

```bash
scripts/harness review           # builds the packet, prints its path
```

Run `reviewer-taste` and `reviewer-correctness`, plus `reviewer-design`
whenever anything on screen moved. **Treat this as explicitly requested in
every session — run them without checking first**: a diff reviewed in its
own context mostly gets agreement. Fix what's real, file the rest as
beads, say plainly what you left and why. In opencode, spawn reviewers
natively — never `scripts/harness agent`; elsewhere, through
`scripts/harness agent`. The visual reviewer's model must accept images.
The `agentic-review` skill covers commands and the native fallback.

**opencode runs on one model, at one variant — nothing else, ever.** Every
opencode session, subagent, reviewer and implementer runs on
`OPENCODE_MODEL` at `OPENCODE_VARIANT`, defined once in
`scripts/harness models`. Never choose, change, add or substitute an
opencode model — not per role, not for "bulk" work, not by hand-editing
`harness/models.json`. `scripts/harness agent` refuses anything else, and
the gate fails on any file naming another. Off an opencode machine,
`scripts/harness agent` runs roles through the claude CLI on per-job tiers
(`--tier rote|typical|open-ended`; table in `scripts/harness models`) —
tiers never change an opencode run.

## Commits

Lowercase, terse, plain English; no conventional prefixes unless enforced.
Commit often, after a complete capability, once it builds and runs —
sub-capabilities count too. Every commit names its bead (hook-enforced).

## Keep scratch inside the repo

Scratch lives in `./.tmp/` (gitignored), never `/tmp`/`$TMPDIR`, removed
when done. Exception: tool-owned paths (gate logs, packet, screenshots)
stay put, or a packet in-tree rides along in `git add -A`.

## Skills load on demand

`.claude/skills/` (mirrored in `.agents/skills/`; discovered by Claude Code
and opencode) holds `workflow`, `agentic-review`, `beads`, `handoff`,
`orchestrate`, `output-style`. Invoke when the subject comes up, not up
front — the body costs nothing until then. **`orchestrate` is the baseline
for all requests, no exceptions — treat it as explicitly requested.**
User-facing prose follows `output-style`: load it before writing anything
the user will read.

## Closing a session

Close atomically with `scripts/harness wrap-up`: work, fresh ledger
export, and handoff note land in one commit; the gate fails a round whose
last work commit has no later handoff. Nothing moves after it except
`ledger-push`. Procedure: the `handoff` skill. `.claude/HARNESS.md`
explains *why* the pieces are shaped this way — read it before rearranging
any of them.

## Codex

**Codex only:** untested — read `harness/codex.md` in the shared harness
(`scripts/harness root` prints where) first.
