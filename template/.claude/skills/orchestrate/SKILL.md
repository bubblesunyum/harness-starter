---
name: orchestrate
description: The baseline for all requests, no exceptions — run the implementation round as PM: select and partition beads, spawn implementers, gate once, review, land follow-ups; for a small fix the orchestrator may instead choose a single worker under this same contract, and a one-line fix may be done by hand.
---

# Orchestrating an implementation round

One orchestrator, many implementers, one tree. The orchestrator owns the
ledger, the gate, the review pass, and every commit. Implementers own only
file edits inside their partition. That split is the whole design — it is
what lets N workers share a tree without merge conflicts, double commits,
or a gate run per worker.

Proven shape: N beads, N background implementers, one gate run, one
review packet round, per-bead commits. Provenance for a specific round
lives in its beads and commits, not here.

## When to use — the baseline, no exceptions

`orchestrate` is how every request is worked — treat it as explicitly
requested, without waiting to be asked. The trigger is the request, not
the ready count: N beads sitting in `bd ready` does not start a round.
Orchestrate stays the baseline for every request, but the orchestrator may
choose a **single worker** for a small fix instead of the full process: one
bead, one implementer brief (still self-contained, with the same-tree
contract and only the named checks), no partitioning/overlap check, no
budget accounting; the orchestrator re-reads the diff and verifies the
result itself; the review pass and the one gate in wrap-up still run,
because the contract makes both standing. A one-line fix may be done by hand.

Requests that name two or more bead ids, or say rollout, migration,
fan-out, "these beads", "across …", "in parallel", or hand over a list of
bead briefs are multi-worker rounds under this same contract — bead count
and rollout language decide the shape, never whether to orchestrate.
Do not implement beads yourself one by one outside a round; brief and
spawn.

## Inputs

Every round starts with three answers, from the user or your judgment:

- **Bead count.** How many beads this round carries. More than ~9
  and the collect/adjudicate steps stop fitting in one window —
  split into two rounds.
- **Focus / exclude areas.** Which epics or paths are in scope, which are
  explicitly out. Excluded work is not reconsidered mid-round; it is the
  next round's input.
- **Token budget (real, not decorative).** A per-worker spend cap and a
  round cap, plus the stop/continue rule before spawning anything. See
  "Budget" below.

## Phase 1 — Select and claim

1. `scripts/harness refresh` first — pull the fetched harness copy before
   anything else routes through it; if it prints `refresh failed`, carry on
   on the current copy and put that line in the round report. If it answers
   `no such command 'refresh'` (an older committed finder) and `.harness/` is
   a real directory, not a symlink, run `git -C .harness pull --ff-only`
   instead — if that fails, carry on and report it like a refresh failure;
   never pull `HARNESS_HOME`, `~/.harness` or a symlinked `.harness/`.
2. `scripts/harness brief` — the `scripts/brief.sh` preflight. It is the state: ready work, memory keys,
   last session's note. Do not re-derive it by hand.
3. Select from `bd ready` inside the focus areas, minus the excludes.
   Prefer beads whose acceptance is already written; the next step specs
   the rest before anything is briefed.
4. Auto-spec each selected bead before briefing. For every candidate
   missing design or acceptance, write them back with `bd update <id>
   --design "<...>" --acceptance "<...>"`, then re-read with `bd show
   <id>` and brief only from what the re-read confirms. A bead you
   cannot spec is a bead you cannot brief — it waits for the next round,
   it does not ride along unspecced.
5. Check overlap with `grep` across the candidate beads' files: two
   workers on overlapping paths is a merge conflict you scheduled. If
   two beads overlap, they go sequential (same worker, ordered briefs)
   or one of them waits for the next round.
6. **Claim all selected beads upfront** (`bd update <id> --claim`).
   The ledger then shows the round as live, and no other session picks
   up the same work mid-round.

## Phase 2 — Partition and brief

Each implementer gets a self-contained brief. The brief is the whole
spec — the worker starts cold, with AGENTS.md and CLAUDE.md and nothing
else. One message per worker:

- the bead id and `bd show <id>` text;
- the tier (`rote` / `typical` / `open-ended`) to pass as `--tier`;
- OWNED paths vs FORBIDDEN paths (its partition, and everything outside it);
- known traps (from memory keys and the bead);
- acceptance criteria and only the scoped checks that prove them —
  never `scripts/harness verify` (the gate runs once, on the frozen tree,
  by the orchestrator);
- a probe brief names its exact probe_step name, proved with
  `scripts/harness verify --probe "<name>"` — never a pasted copy of the
  probe body, which drifts from how the gate actually runs it;
- bless check — if the brief touches a file named in a `tracks` comment
  or a tracked doc itself, report it and leave the bless to the orchestrator,
  which blesses once on the frozen tree before gating;
- the fix-as-you-go rule (below).

## Phase 3 — Spawn implementers

Spawn one implementer per partition, in parallel. Inside opencode, spawn
native background subagents. From Claude Code or Codex, run them through
`scripts/harness agent implement` (never the host-native Task/agent
mechanism for a round) — the backend is auto-detected, so that command
reaches opencode where it is installed and the claude CLI where it is not.
Choose a tier per bead and pass `--tier`: `rote` for mechanical edits and
renames, `typical` for ordinary work (the default), `open-ended` for design
calls and ambiguous problems. On opencode the one pinned model
(`scripts/harness models`) runs regardless — tiers change nothing there —
and on either backend never pick a model by hand. Never reach for a cheaper
tier to afford a wider round — narrow the round instead; the tier follows
the job, not the budget. The parallel same-tree contract below travels in
every brief regardless of tool; pass it through in the brief as-is — do not
duplicate the contract here — this skill *is* it.

Every nested tool run goes through `scripts/harness agent` (which carries the wall
cap, the idle watchdog, heartbeats and `ps`/`stop`) or carries an explicit
timeout — never a bare backend run with no bound. A worker silent past
the idle limit is killed with exit 5; check a quiet round with
`scripts/harness agent ps` (live runs and their age) rather than waiting blind,
and end a stuck one with `scripts/harness agent stop <run-id>`.

**Parallel same-tree contract** (in every brief, no exceptions):

- edit only OWNED paths; read anything, touch nothing else;
- no `bd` commands, no commits, no `scripts/harness verify`,
  no `scripts/harness review`, no reviewers;
- **fix things as you go** rather than filing beads — a broken import
  on the path to done gets fixed, not filed. File a bead only for
  something significant enough to be its own bead: out of scope,
  undecided, or bigger than the fix it rode in with.

## Phase 4 — Collect and freeze for review

1. Collect reports. **A report is a claim, not evidence**: re-read
   every diff yourself before believing any of it.
2. Freeze the tree for review — no edits until reviewers report — and run
   no standalone gate here: the gate runs once inside the closing wrap-up
   (Phase 7). Editing mid-review manufactures phantom failures (a probe
   split across an edit reads as drift that isn't there), so a revision
   still goes back out as a scoped brief and the tree stays frozen until
   the review pass lands.
3. Fix failures directly only when super small (a lint line, an
   import); anything larger goes back out as a revision brief.

Leeway: the orchestrator may run subagents without the full gate+verify
as long as it verifies the result itself afterwards.

## Phase 5 — Review

1. `scripts/harness review` builds the packet; run `reviewer-taste` and
   `reviewer-correctness` against it in parallel, plus
   `reviewer-design` whenever anything on screen moved.
2. **Packets are static — rebuild before each round.** A packet built
   before a revision is evidence about a tree that no longer exists.
3. Captures are cheap when the app has an e2e scene spec: include
   capture-on-demand in reviewer briefs (which scenes, which states)
   rather than treating screenshots as a separate expedition.

## Phase 6 — Adjudicate and follow up

Batch all findings first, then apply in one revision: fix what's real,
file the rest as beads, and say plainly what you left and why.

- **Review follow-ups are planned and re-spawned as implementers** —
  same contract as Phase 3, scoped briefs, one finding cluster per
  worker. The round structure exists for revisions too, not just the
  first pass.
- The orchestrator fixes directly **only when super small**: the test
  is whether describing it costs more than doing it. Anything that
  needs a decision goes back out rather than in by hand.

## Phase 7 — Commit and close

- Commit policy: intermediate per-bead commits are fine mid-round with beads
  still `in_progress` — one commit per bead, each naming its bead. Batch into
  a single round commit only when the beads are super tightly coupled (one
  story that reads as nonsense split apart). Either way every commit names its
  bead — the commit-msg hook enforces it.
- Attribute multi-author work in the commit body (which beads, which
  workers) so a later session can ask why a line looks the way it does
  and get an answer.
- Close each bead with the reason (`bd close <id> --reason "<what
  actually happened>"`), and note ledger identity for subagent work
  on the bead (`bd note <id> "round: <rounds> rounds,
  <accepted | revised | finished by hand>"`) — over a few dozen
  rounds that is the only record of what parallel implementation
  actually costs and carries.
- Round accounting: per-worker spend vs cap, round total vs budget,
  filed in the same note or a memory so the next round's budget is a
  measurement, not a guess.
- Close atomically with `scripts/harness wrap-up` — pass `--note-file` with
  all `--close` flags: it gates once on the frozen final tree and lands last
  work+export+note in one commit, then leaves the handoff note for the next
  session. No standalone gate runs in Phase 4 — the gate runs once here. The
  close ends on that commit, period: all closes, notes, and remembers go
  through wrap-up's flags, the note rides `--note-file`, and zero `bd` writes
  and zero file edits happen after the commit — push is the sole exception
  (Dolt ref, not the tree) — prove it with `git status` before signing
  off. Anything that moves afterwards is a new round, with its own bead and
  its own gate.

## Budget

No cost accounting means no budget, so the budget is enforced, not
aspirational. Before spawning: record each worker's cap (from the
brief size and the bead's scope — a rename costs less than a design
call) and the round cap (sum of workers plus gate plus reviewers;
reviewers are the cheapest line — ~15k tokens total across a full
pass is normal). Default when the user names no budget: 30k tokens per
worker, 100k for the round. Only do something different when explicitly
asked. During the round: track spend per worker; a worker
past its cap stops and reports, and the orchestrator decides —
continue (raise the cap deliberately), re-scope (split the bead), or
take back (finish by hand). A cap raised without the note is a cap
that never existed.

## Decisions this skill already makes

| Question | Answer |
|---|---|
| Who owns ledger, commits, gate, reviews? | Orchestrator, always. |
| One-line fix by hand or round? | By hand only when describing it costs more than doing it; a small fix may instead run as a single-worker round (one bead, one brief, no partitioning or budget accounting, review and gate still standing); everything else runs the full round. |
| Fix or file mid-task? | Fix, unless significant enough for its own bead. |
| Who fixes review findings? | Re-spawned implementers; orchestrator only when super small. |
| Batched or per-bead commits? | Per-bead by default; batched only when super tightly coupled. |
| Who is the ledger identity for subagent work? | The orchestrator's note on each bead, per Phase 7. |

<!-- tracks: scripts/brief.sh scripts/verify.sh scripts/review.sh scripts/agent.py scripts/wrap-up.sh -->
