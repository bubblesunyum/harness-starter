#!/bin/bash
# Close out work: ledger writes, export, verify, commit, push. The pre-commit
# hook regenerates .beads/issues.jsonl with memories and stages it on every
# commit, so the committed export is fresh whatever moved the ledger since
# the manual export — the order below is belt and braces. The gate writes
# nothing except its ledger-export check refreshing a stale tracked export in
# place before comparing (so a bead filed mid-session no longer fails the
# gate on a stale file); every probe writes only its own throwaway repo
# (`bd list` never imports). The push goes last: it needs the network and the
# Dolt remote, and a failed push must never block the commit. Every stage
# announces itself as it starts, so a long run never looks hung.
#
#   scripts/harness wrap-up -m "lowercase terse message" --bead fol-xxx
#     [--close fol-yyy --reason "..."] [--note fol-yyy "stands at ..."]
#     [--remember "..."] [--quick|--full] [--no-push] [--note-file harness/handoffs/<ts>.md]
#     [--no-reflect] [--reflect-now] [--nominate "one line"]... [--keep-lesson N]... [--candidates-file <path>]
#
# Reflect defers by default (stage 0 below): the packet is built with
# --packet-only and copied under .tmp/ as reflect-<ts>-<pid>.md; the
# reflect-deferred row lands in harness/learning.jsonl after the gate passes
# (stage 3b), so a failed gate leaves no row and a clean tree — the next
# session runs scripts/harness reflect --packet <packet> at session start
# (flagged by the brief) and logs journal.sh reflect-handled when done.
# Pass --reflect-now for the explicit full run (packet plus the reflector on
# the pinned model, zero candidates normal). --candidates-file reuses a
# reviewed list so --keep-lesson keeps what the session saw instead of a
# fresh rerun. Preview with `scripts/harness reflect`, then close with
# --candidates-file plus --keep-lesson. Note-only closes skip reflect
# entirely: any learning or ledger write would dirty the bead-less artifact
# commit. --no-reflect skips it; a close with a clean tree and an empty
# journal skips itself out loud (unless --keep-lesson names candidates); a
# failed reflector or packet build warns and never blocks the close. Name
# candidates to keep with --keep-lesson (memory-tier keeps land in the ledger
# via `bd remember --key`); every applied candidate is logged to
# harness/learning.jsonl with its outcome — kept, dropped (reviewed via
# --candidates-file but not kept), unreviewed (fresh candidates never
# reviewed), or failed (bd remember --key failed) — and why.
#
# Lane default is the full gate (default verify lane); --quick while
# iterating, --full for the browser suite. A close that ends the round (no
# beads in progress afterwards) without --note-file is refused before any
# ledger write — pass a handoff note, or keep a bead in progress for a
# mid-round close. Every ledger-shaped thing happens first (closes, notes, memories),
# because every one of them moves the ledger the export carries. After the
# export only reads run (verify), then `git add -A` stages the fresh export
# with the work and the handoff note and the commit carries all three at once
# (a note-only close stages just its note) — the deferred row lands between
# verify and commit, then the journal close, the push and the proof follow,
# best-effort then strict.
#
# Failures: a failed push warns and continues (best-effort — the local ledger
# plus the committed export preserve everything but machine-loss redundancy,
# and --check keeps nagging). A failed gate aborts before any commit, so fix,
# reopen if needed, and rerun. Rerunning on a settled tree is a no-op success.
set -euo pipefail

ROOT="${HARNESS_PROJECT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
# Where this script was loaded from: the shared checkout, whose scripts/ holds
# the copy a project file shadows. Same as ROOT when run as an installed copy.
HARNESS="${HARNESS_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
cd "$ROOT"

. "$HARNESS/scripts/lib/paths.sh"
. "$HARNESS/scripts/lib/journal.sh"

SEP=$'\x1f' # unit separator: joins action + args into one array element, so a
            # single loop applies every ledger write (split fields never nest)
ACTIONS=()
NOMINATIONS=()
KEEP_LESSONS=()
PUSH=1 LANE="" MSG="" BEAD="" NOTE_FILE="" NOREFLECT=0 REFLECTNOW=0 CANDIDATES_FILE=""
# Pending deferred-reflect row fields, remembered by defer_reflect_packet at
# stage 0 and appended to harness/learning.jsonl at stage 3b (after the gate
# passes). Empty DEFER_REL means nothing pending.
DEFER_REL="" DEFER_TS="" DEFER_BEAD="" DEFER_HEAD="" DEFER_START=""
# Rev pair for round-boundary decisions, set by capture_revs: HEAD and the
# last commit touching harness/handoffs/ (empty boundary when none).
_CAP_HEAD="" _CAP_BOUNDARY=""

usage() {
  # NR==1 skips the shebang: it matches /^#/ like a comment, and without
  # this the --help output starts with `!/bin/bash`.
  awk 'NR==1 && /^#!/ {next} /^#/{sub(/^# ?/, ""); print; next} {exit}' "$0"
  exit "${1:-0}"
}

need() { # need COUNT REMAINING FLAG -- fail when fewer than COUNT args remain
  if [ "$1" -gt "$2" ]; then echo "wrap-up: $3 needs a value" >&2; exit 1; fi
}

# --keep-lesson names indices reflect never applied (skipped run, native
# run, no candidates): one shape for every site that reports it. Call only
# behind a non-empty KEEP_LESSONS guard — the expansion is unsafe on an
# empty array under `set -u` on old bash.
warn_keep_ignored() { # warn_keep_ignored REASON
  echo "wrap-up: warning: --keep-lesson ${KEEP_LESSONS[*]} ignored — $1" >&2
}

# One reflect candidate with the session's decision: memory-tier keeps land
# via `bd remember`, other tiers print for the session to apply by hand, and
# every outcome is logged to harness/learning.jsonl. Args: idx tier target
# text evidence. Keeps come from KEEP_LESSONS. Fresh candidates the session
# never reviewed (no --candidates-file) log unreviewed, never dropped;
# dropped is a reviewed list the session declined. A kept memory `bd` cannot
# store logs failed, loudly, with no keyless fallback.
annotate_reflect_lesson() {
  local _idx="$1" _tier="$2" _target="$3" _text="$4" _evidence="$5"
  local _outcome _why _k
  if [ -n "$CANDIDATES_FILE" ]; then
    _outcome="dropped"; _why="reviewed at close but no --keep-lesson named it"
  else
    _outcome="unreviewed"; _why="fresh candidates not reviewed at close (no --candidates-file)"
  fi
  for _k in ${KEEP_LESSONS[@]+"${KEEP_LESSONS[@]}"}; do
    if [ "$_k" = "$_idx" ]; then _outcome="kept"; break; fi
  done
  if [ "$_outcome" = "kept" ]; then
    if [ "$_tier" = "memory" ]; then
      if bd remember "$_text" --key "$_target" >/dev/null 2>&1; then
        _why="kept at close (--keep-lesson $_idx)"
      else
        echo "wrap-up: warning: lesson $_idx kept but bd remember --key $_target failed — recording as failed" >&2
        _outcome="failed"
        _why="bd remember --key $_target failed at close (--keep-lesson $_idx)"
      fi
    else
      echo "wrap-up: lesson $_idx kept — apply the delta to $_target by hand"
      _why="kept at close (--keep-lesson $_idx) — apply by hand"
    fi
  fi
  bash "$HARNESS/scripts/lib/journal.sh" lesson --tier "$_tier" --target "$_target" --text "$_text" --evidence "$_evidence" --outcome "$_outcome" --why "$_why" || echo "wrap-up: warning: cannot log lesson $_idx" >&2
  echo "wrap-up: lesson $_idx [$_tier] $_target — $_outcome"
}

# The rev pair every round-boundary decision reads: HEAD and the last commit
# touching harness/handoffs/ (empty boundary when none). One helper so the
# pre-write round-end refusal and the stage-5 journal close read the same
# pair; stage 5 recomputes after the commit through this same helper.
capture_revs() { # capture_revs — sets _CAP_HEAD and _CAP_BOUNDARY
  _CAP_HEAD="$(git rev-parse HEAD 2>/dev/null || true)"
  _CAP_BOUNDARY="$(git log -1 --format=%H -- harness/handoffs/ 2>/dev/null || true)"
}

# The deferred half of stage 0: build the packet only, stash a copy under
# .tmp/, and remember the row fields in the DEFER_* globals for stage 3b —
# the learning.jsonl append, the deferred line and the journal event all
# wait there until the gate passes, so a failed gate leaves no row and no
# user-facing deferred claim. Stage 0 keeps the packet copy plus the globals
# only. Anything failing warns and leaves DEFER_REL empty, which stage 3b
# reads as nothing pending — the close never blocks on reflect. Args: the
# pending ledger actions for the packet (HARNESS_REFLECT_PENDING).
defer_reflect_packet() { # defer_reflect_packet PENDING
  local _pending="$1"
  local _args _out _packet _ts _rel _nom
  if [ "${#KEEP_LESSONS[@]}" -gt 0 ]; then
    warn_keep_ignored "reflect deferred"
  fi
  _args=()
  [ -n "$NOTE_FILE" ] && _args+=(--note-file "$NOTE_FILE")
  for _nom in ${NOMINATIONS[@]+"${NOMINATIONS[@]}"}; do
    _args+=(--nominate "$_nom")
  done
  _out="$(mktemp)" || {
    echo "wrap-up: warning: cannot stage reflect output — continuing without a deferred packet" >&2
    return 0
  }
  if HARNESS_REFLECT_PENDING="$_pending" "$(harness_script reflect.sh)" --packet-only ${_args[@]+"${_args[@]}"} >"$_out" 2>&1; then
    _packet="$(grep -m1 '^PACKET ' "$_out" | sed 's/^PACKET //' | awk '{print $1}')" || _packet=""
    if [ -z "$_packet" ] || [ ! -f "$_packet" ]; then
      echo "wrap-up: warning: reflect packet missing — continuing without a deferred packet" >&2
      rm -f "$_out"
      return 0
    fi
    if ! mkdir -p "$ROOT/.tmp"; then
      echo "wrap-up: warning: cannot make .tmp for the deferred packet — continuing" >&2
      rm -f "$_out"
      return 0
    fi
    _ts="$(date +%Y%m%d-%H%M%S 2>/dev/null)" || _ts="unknown"
    _rel=".tmp/reflect-${_ts}-$$.md"
    if ! cp "$_packet" "$ROOT/$_rel"; then
      echo "wrap-up: warning: cannot copy the deferred packet — continuing" >&2
      rm -f "$_out"
      return 0
    fi
    DEFER_REL="$_rel"
    DEFER_TS="$(date -u +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || date -u)" || DEFER_TS=""
    DEFER_BEAD="$BEAD"
    DEFER_HEAD="$(git rev-parse HEAD 2>/dev/null || true)"
    DEFER_START="$(journal_start_rev 2>/dev/null || echo none)"
  else
    cat "$_out"
    echo "wrap-up: warning: reflect packet build failed — continuing without a deferred packet" >&2
  fi
  rm -f "$_out"
}

# Stage 0: reflect on this close, before anything moves the ledger: the
# packet carries the session diff, the live journal, the actions below
# (still pending), recent findings, the note draft and the session's
# nominations. Deferred by default: the packet is built with --packet-only,
# copied under .tmp/, and the reflect-deferred row lands after the gate
# passes (stage 3b) for the next session to run the reflector on and keep
# with --candidates-file/--keep-lesson. --reflect-now runs the full
# reflector pass on the pinned model instead; --candidates-file reuses a
# reviewed list so --keep-lesson indexes what the session saw, not a fresh
# rerun. Note-only closes skip reflect entirely: any learning or ledger write
# would dirty the bead-less artifact commit. --no-reflect skips; a close with
# a clean tree and an empty journal skips itself out loud unless --keep-lesson
# names candidates. Nothing here blocks the close: a failed reflector or
# packet build warns and the close continues without candidates. Kept lessons
# land memory-tier in the ledger via `bd remember`, and every applied
# candidate is logged to harness/learning.jsonl with its outcome — anything
# else kept is a small delta the session applies by hand.
run_reflect_stage() {
  if [ "$NOREFLECT" -eq 1 ]; then
    echo "wrap-up: reflect skipped (--no-reflect)"
    if [ "${#KEEP_LESSONS[@]}" -gt 0 ]; then
      warn_keep_ignored "reflect did not run, so there is nothing to keep"
    fi
    return 0
  fi
  # Note-only closes carry nothing but the capture note: any learning or
  # ledger write here would dirty the bead-less artifact commit, so reflect
  # is skipped for every path below — deferred, --reflect-now and
  # --candidates-file alike.
  if [ "$NOTE_ONLY" -eq 1 ]; then
    echo "wrap-up: reflect skipped — note-only close"
    if [ "${#KEEP_LESSONS[@]}" -gt 0 ]; then
      warn_keep_ignored "a note-only close keeps no lessons"
    fi
    return 0
  fi
  local _reflect_sid _reflect_live _reflect_empty _reflect_pending
  local _reflect_args _reflect_out _reflect_cands _reflect_n _reflect_tab
  local kind rest a b e _nom
  local _idx _tier _target _text _evidence _k
  _reflect_sid="$(journal_session_id 2>/dev/null)" || _reflect_sid=""
  _reflect_live=""
  if [ -n "$_reflect_sid" ]; then
    _reflect_live="$(journal_live_file "$ROOT" "$_reflect_sid" 2>/dev/null)" || _reflect_live=""
  fi
  _reflect_empty=0
  if [ -z "$(git status --porcelain)" ] && [ "${#ACTIONS[@]}" -eq 0 ] && [ -z "$NOTE_FILE" ] && [ "${#NOMINATIONS[@]}" -eq 0 ] && [ "${#KEEP_LESSONS[@]}" -eq 0 ]; then
    if [ -z "$_reflect_live" ] || [ ! -s "$_reflect_live" ]; then
      _reflect_empty=1
    fi
  fi
  if [ "$_reflect_empty" -eq 1 ]; then
    echo "wrap-up: reflect skipped — clean tree and empty journal (nothing to reflect on)"
    return 0
  fi
  echo "wrap-up: reflecting on this close..."
  _reflect_pending=""
  for e in ${ACTIONS[@]+"${ACTIONS[@]}"}; do
    kind="${e%%"$SEP"*}"; rest="${e#*"$SEP"}"
    a="${rest%%"$SEP"*}"; b="${rest#*"$SEP"}"
    case "$kind" in
      close) _reflect_pending="${_reflect_pending}close $a -- $b
";;
      note) _reflect_pending="${_reflect_pending}note $a -- $b
";;
      remember) _reflect_pending="${_reflect_pending}remember -- $a
";;
    esac
  done
  # Deferred by default: build the packet only via defer_reflect_packet
  # (the learning.jsonl row waits for stage 3b, after the gate passes).
  # --reflect-now falls through to the full pass below; --candidates-file
  # reuses the reviewed list there instead of a fresh rerun.
  if [ -z "$CANDIDATES_FILE" ] && [ "$REFLECTNOW" -eq 0 ]; then
    defer_reflect_packet "$_reflect_pending"
    return 0
  fi
  _reflect_args=()
  [ -n "$NOTE_FILE" ] && _reflect_args+=(--note-file "$NOTE_FILE")
  [ -n "$CANDIDATES_FILE" ] && _reflect_args+=(--candidates-file "$CANDIDATES_FILE")
  for _nom in ${NOMINATIONS[@]+"${NOMINATIONS[@]}"}; do
    _reflect_args+=(--nominate "$_nom")
  done
  _reflect_out="$(mktemp)" || {
    echo "wrap-up: warning: cannot stage reflect output — continuing without candidates" >&2
    _reflect_out=""
  }
  if [ -z "$_reflect_out" ]; then
    return 0
  fi
  if HARNESS_REFLECT_PENDING="$_reflect_pending" "$(harness_script reflect.sh)" ${_reflect_args[@]+"${_reflect_args[@]}"} >"$_reflect_out" 2>&1; then
    cat "$_reflect_out"
    _reflect_cands="$(grep -m1 '^CANDIDATES ' "$_reflect_out" | sed 's/^CANDIDATES //')" || _reflect_cands=""
    if grep -q '^REFLECTOR_NATIVE' "$_reflect_out"; then
      if [ "${#KEEP_LESSONS[@]}" -gt 0 ]; then
        warn_keep_ignored "the reflector runs natively, so keeps need --candidates-file or a real run"
      fi
      journal_event "reflect" "packet built, native run left to the session" || true
    elif [ -n "$_reflect_cands" ] && [ -f "$_reflect_cands" ] && [ -s "$_reflect_cands" ]; then
      _reflect_n="$(grep -c . "$_reflect_cands")"
      echo "wrap-up: reflector proposed $_reflect_n candidate(s)"
      _reflect_tab="$(python3 - "$_reflect_cands" <<'PYEOF'
import json, sys
for pos, line in enumerate(open(sys.argv[1]), 1):
    line = line.strip()
    if not line:
        continue
    cand = json.loads(line)
    print("%d\t%s\t%s\t%s\t%s" % (pos, cand["tier"], cand["target"], cand["text"], cand["evidence"]))
PYEOF
)" || _reflect_tab=""
      if [ -n "$_reflect_tab" ]; then
        printf '%s\n' "$_reflect_tab" | while IFS=$'\t' read -r _idx _tier _target _text _evidence; do
          [ -n "$_idx" ] || continue
          annotate_reflect_lesson "$_idx" "$_tier" "$_target" "$_text" "$_evidence"
        done
      fi
      for _k in ${KEEP_LESSONS[@]+"${KEEP_LESSONS[@]}"}; do
        case "$_k" in
          ''|*[!0-9]*) echo "wrap-up: warning: --keep-lesson $_k names no candidate" >&2;;
          *) if [ "$_k" -lt 1 ] || [ "$_k" -gt "$_reflect_n" ]; then echo "wrap-up: warning: --keep-lesson $_k names no candidate (1-$_reflect_n)" >&2; fi;;
        esac
      done
      journal_event "reflect" "$_reflect_n candidate(s), ${#KEEP_LESSONS[@]} kept" || true
    else
      if grep -q '^REFLECTOR_FAILED' "$_reflect_out"; then
        echo "wrap-up: warning: $(grep -m1 '^REFLECTOR_FAILED' "$_reflect_out" | sed 's/^REFLECTOR_FAILED //') — continuing without candidates" >&2
      else
        echo "wrap-up: reflect proposed nothing — continuing"
      fi
      if [ "${#KEEP_LESSONS[@]}" -gt 0 ]; then
        warn_keep_ignored "reflect produced no candidates, so there is nothing to keep"
      fi
      journal_event "reflect" "no candidates" || true
    fi
  else
    cat "$_reflect_out"
    echo "wrap-up: warning: reflect failed — continuing without candidates" >&2
    journal_event "reflect" "failed, continuing" || true
  fi
  rm -f "$_reflect_out"
}

# Repeatable flags take their value as the next argv; --close consumes two,
# and the --reason keyword is validated so a typo can't silently become a
# close reason while eating the next flag.
while [ $# -gt 0 ]; do
  case "$1" in
    --close)
      need 4 "$#" "--close ID --reason TEXT"
      [ "$3" = "--reason" ] || { echo "wrap-up: expected --close ID --reason TEXT, got: $2 $3 $4" >&2; exit 1; }
      ACTIONS+=("close${SEP}$2${SEP}$4"); shift 4;;
    --note) need 3 "$#" "--note ID TEXT"; ACTIONS+=("note${SEP}$2${SEP}$3"); shift 3;;
    --remember) need 2 "$#" "--remember TEXT"; ACTIONS+=("remember${SEP}$2"); shift 2;;
    --nominate) need 2 "$#" "--nominate TEXT"; NOMINATIONS+=("$2"); shift 2;;
    --keep-lesson) need 2 "$#" "--keep-lesson N"; KEEP_LESSONS+=("$2"); shift 2;;
    --candidates-file) need 2 "$#" "--candidates-file PATH"; CANDIDATES_FILE="$2"; shift 2;;
    --no-reflect) NOREFLECT=1; shift;;
    --reflect-now) REFLECTNOW=1; shift;;
    --no-push) PUSH=0; shift;;
    --quick|--full) LANE="$1"; shift;;
    -m) need 2 "$#" "-m"; MSG="$2"; shift 2;;
    --bead) need 2 "$#" "--bead"; BEAD="$2"; shift 2;;
    --note-file) need 2 "$#" "--note-file"; NOTE_FILE="$2"; shift 2;;
    -h|--help) usage 0;;
    *) echo "wrap-up: unknown arg $1" >&2; usage 1;;
  esac
done

if [ "$NOREFLECT" -eq 1 ] && [ "$REFLECTNOW" -eq 1 ]; then
  echo "wrap-up: --no-reflect and --reflect-now cannot combine" >&2
  exit 1
fi

[ -n "$MSG" ] || { echo "wrap-up: -m \"message\" is required" >&2; exit 1; }
# The commit hook needs a resolvable bead id in the message; closed ones
# resolve, so appending --bead is always safe. Checked up front because the
# hook only fires after a minutes-long gate, which is exactly the waste this
# script exists to prevent.
if [ -n "$BEAD" ] && ! printf '%s' "$MSG" | grep -qF "$BEAD"; then
  MSG="$MSG

$BEAD"
fi
# Note-only wrap-ups (clean tree apart from the note file itself, no ledger
# actions) commit nothing but the capture note, which needs no bead — so the
# check below is skipped for them. Anything else names its bead up front.
NOTE_ONLY=0
if [ -n "$NOTE_FILE" ] && [ "${#ACTIONS[@]}" -eq 0 ] && [ -z "$(git status --porcelain -- . ":!$NOTE_FILE")" ]; then
  NOTE_ONLY=1
fi
if [ "$NOTE_ONLY" -eq 0 ] && ! printf '%s' "$MSG" | grep -qE '\b[a-z0-9]{1,10}-[a-z0-9]+(\.[0-9]+)?\b'; then
  echo "wrap-up: message names no bead id — pass --bead so the commit hook accepts it" >&2
  exit 1
fi
# The capture commit carries a fixed bead-less message, which the hook allows
# only for its two capture locations — so the path is validated here, before
# the gate runs, not after the main commit lands.
if [ -n "$NOTE_FILE" ]; then
  [ -f "$NOTE_FILE" ] || { echo "wrap-up: no such note file $NOTE_FILE" >&2; exit 1; }
  case "$NOTE_FILE" in
    harness/laurels.jsonl) ;;
    harness/handoffs/*.md)
      if [[ "$NOTE_FILE" == harness/handoffs/*/* ]]; then
        echo "wrap-up: note file must be directly under harness/handoffs/" >&2; exit 1
      fi;;
    *) echo "wrap-up: note file must be harness/handoffs/<name>.md or harness/laurels.jsonl" >&2; exit 1;;
  esac
fi

# ── 0. Reflect. One reflector pass over this close; the shape lives on
# run_reflect_stage above so this stage stays one call.
run_reflect_stage

# Round-end check before anything moves the ledger: predict whether this
# close leaves a bead in progress — in-progress ids minus this close's
# --close targets (parsed read-only from the pending actions). A failed or
# unparseable read warns and skips the check (fail-open: never refuse blind).
# A round ends with its handoff note: no bead left in progress and no note
# on this close refuses, unless the tree is already a settled rerun (HEAD is
# the last handoff-touching commit and the tree is clean). Mid-round closes
# with beads remaining stay allowed.
_round_open=""
_round_read_ok=0
if _round_open="$(bd list --status in_progress --json 2>/dev/null | python3 -c 'import json,sys; print("\n".join(i.get("id","") for i in json.load(sys.stdin) if i.get("id")))' 2>/dev/null)"; then
  _round_read_ok=1
fi
if [ "$_round_read_ok" -eq 0 ]; then
  echo "wrap-up: warning: cannot list in-progress beads — proceeding without the round-end check" >&2
else
  _round_remaining="$_round_open"
  for e in ${ACTIONS[@]+"${ACTIONS[@]}"}; do
    kind="${e%%"$SEP"*}"; rest="${e#*"$SEP"}"
    a="${rest%%"$SEP"*}"
    if [ "$kind" = "close" ] && [ -n "$a" ] && [ -n "$_round_remaining" ]; then
      _round_remaining="$(printf '%s' "$_round_remaining" | grep -vxF "$a" || true)"
    fi
  done
  capture_revs
  _round_settled=0
  if [ -n "$_CAP_HEAD" ] && [ "$_CAP_HEAD" = "$_CAP_BOUNDARY" ] && [ -z "$(git status --porcelain)" ]; then
    _round_settled=1
  fi
  if [ -z "$_round_remaining" ] && [ -z "$NOTE_FILE" ] && [ "$_round_settled" -eq 0 ]; then
    echo "wrap-up: this close ends the round (no beads in progress afterwards) but carries no --note-file — pass --note-file harness/handoffs/<ts>.md so work, export and note land together, or keep a bead in progress for a mid-round close." >&2
    exit 1
  fi
fi

# ── 1. Ledger writes. Nothing after this point may move the ledger before
# the export — a stray `bd` write here still needs a fresh export, and the
# gate's export check says so.
# Empty-array-safe under `set -u` even on old bash: the ${arr[@]+...} form
# expands to nothing when unset-or-empty instead of erroring.
echo "wrap-up: settling the ledger (${#ACTIONS[@]} action(s))..."
for e in ${ACTIONS[@]+"${ACTIONS[@]}"}; do
  kind="${e%%"$SEP"*}"; rest="${e#*"$SEP"}"
  a="${rest%%"$SEP"*}"; b="${rest#*"$SEP"}"
  case "$kind" in
    close) bd close "$a" --reason "$b";;
    note) bd note "$a" "$b";;
    remember) bd remember "$a";;
  esac
done

in_progress_count="$(bd list --status in_progress --json 2>/dev/null | python3 -c 'import json,sys; print(len(json.load(sys.stdin)))' 2>/dev/null || echo 0)"
if [ "$in_progress_count" != "0" ]; then
  echo "wrap-up: warning: $in_progress_count bead(s) still in_progress — close them with --close or leave them deliberately" >&2
fi

# ── 2. Export. The last ledger read before the commit; only reads run
# between here and the commit.
echo "wrap-up: exporting the ledger..."
bd export --include-memories -o .beads/issues.jsonl

# ── 3. Verify. Aborts before any commit on failure.
echo "wrap-up: verifying${LANE:+ ($LANE lane)}..."
if [ -z "$LANE" ]; then
  "$(harness_script verify.sh)"
else
  "$(harness_script verify.sh)" "$LANE"
fi

# ── 3b. Deferred row. The stage-0 packet becomes a learning.jsonl row only
# now that the gate passed: the deferred line, the journal event and the row
# all land here, so a failed gate leaves no row and no user-facing deferred
# claim (the .tmp/ packet copy is gitignored). Nothing pending, no row.
if [ -n "$DEFER_REL" ]; then
  echo "wrap-up: recording the deferred reflect row..."
  if python3 - "$DEFER_REL" "$DEFER_TS" "$DEFER_BEAD" "$DEFER_HEAD" "$DEFER_START" "$ROOT/harness/learning.jsonl" <<'PYEOF'
import json
import sys
rel, now, bead, head, start, path = sys.argv[1:7]
entry = {"bead": bead, "head": head, "kind": "reflect-deferred", "packet": rel, "start": start, "ts": now}
with open(path, "a") as handle:
    handle.write(json.dumps(entry, sort_keys=True) + "\n")
PYEOF
  then
    journal_event "reflect" "deferred packet $DEFER_REL" || true
    echo "wrap-up: reflect deferred — packet $DEFER_REL (next session: scripts/harness reflect --packet $DEFER_REL, then journal.sh reflect-handled --packet $DEFER_REL --bead $DEFER_BEAD)"
  else
    echo "wrap-up: warning: cannot log the deferred packet — continuing" >&2
  fi
fi

# ── 4. Commit the work with the fresh export and the handoff note inside
# it. The round-ending commit itself is the capture: `git add -A` stages
# everything (note file included) and the tree commits ONCE. Note-only
# closes (NOTE_ONLY above) stage just their note and carry the fixed
# bead-less capture message the hook allowlists instead of the bead message.
echo "wrap-up: committing..."
COMMITTED=0
if [ -n "$(git status --porcelain)" ]; then
  if [ "$NOTE_ONLY" -eq 1 ]; then
    git add -- "$NOTE_FILE"
  else
    git add -A
  fi
  if git diff --cached --quiet; then
    echo "wrap-up: nothing staged after add — tree already clean"
  else
    if [ "$NOTE_ONLY" -eq 1 ]; then
      git commit -m "record session handoff"
    else
      git commit -m "$MSG"
    fi
    COMMITTED=1
  fi
else
  echo "wrap-up: nothing to commit — tree already clean"
fi

# ── 5. Journal close. A close lands the journal entry when its commit
# carried the handoff note; a no-op close lands it when HEAD already is the
# handoff-touching commit (a manual fallback: work plus note committed by
# hand, then wrap-up with the same --note-file closes the journal without
# committing). Otherwise the journal stays — a work-only commit over an
# unchanged note must not close the round. The commit-msg hook deliberately
# never closes on mixed commits; wrap-up is the closer.
if [ -n "$NOTE_FILE" ]; then
  _close_journal=0
  if [ "$COMMITTED" -eq 1 ]; then
    if git diff-tree --no-commit-id --name-only -r HEAD 2>/dev/null | grep -qxF -- "$NOTE_FILE"; then
      _close_journal=1
    fi
  else
    capture_revs
    if [ -n "$_CAP_BOUNDARY" ] && [ "$_CAP_BOUNDARY" = "$_CAP_HEAD" ]; then
      _close_journal=1
    fi
  fi
  if [ "$_close_journal" -eq 1 ]; then
    echo "wrap-up: closing the live journal..."
    journal_close || true
  else
    echo "wrap-up: warning: journal kept — note $NOTE_FILE is not in this commit and HEAD is not the handoff commit" >&2
  fi
fi

# ── 6. Push. Best-effort by design (AGENTS.local.md): needs the network and
# the Dolt remote, and a failed push must never block the commit — which is
# why it goes after, not before. Its own export regen rewrites the working
# file with identical content, so the clean check below still passes.
if [ "$PUSH" = 1 ]; then
  echo "wrap-up: pushing the ledger (best-effort)..."
  if ! "$(harness_script ledger-push.sh)"; then
    echo "wrap-up: warning: ledger push failed — committed anyway; --check will keep nagging" >&2
  fi
fi

# ── 7. Prove the promise.
if [ -n "$(git status --porcelain)" ]; then
  echo "wrap-up: FAILED — tree still dirty:" >&2
  git status --porcelain >&2
  exit 1
fi
"$(harness_script ledger-push.sh)" --check
echo "wrap-up: clean"
