#!/bin/bash
# push the ledger to git, so the beads outlive this machine
#
#   scripts/harness ledger-push          # push now
#   scripts/harness ledger-push --check  # one line when a push is needed, silence otherwise
#
# --check is what the brief and the gate run: a session cannot end with an
# unpushed ledger without being told, and pushing on its behalf stays opt-in.
# It never fails and never touches the network — it compares against the
# last-known remote tracking, which always shows an unpushed local ledger (the
# failure this exists for). A remote that moved elsewhere is caught on fetch.
# The issue graph lives in .beads/embeddeddolt/, which is gitignored — a normal
# `git push` carries no part of it. bd keeps it on its own ref on the same
# remote (refs/dolt/data), and that ref moves only when something runs
# `bd dolt push`. Nothing does automatically. That is why this script exists and
# why the handoff procedure calls it: an unpushed ledger is one dead laptop away
# from every close reason, every dependency and every memory being gone, and it
# looks perfectly healthy right up until it isn't.
set -euo pipefail

# The Dolt data directory holding this repo's ledger, or nothing when there is
# no ledger here to push.
ledger_datadir() {
  for d in "$PWD/.beads/embeddeddolt/"*/.dolt; do
    [ -d "$d" ] && { printf '%s\n' "$(dirname "$d")"; return 0; }
  done
  return 1
}

# The last two lines of a failing command's own output, shown as detail under
# ours so the real cause is named rather than guessed at. Last, not first:
# real bd 1.4.0 warns first (permission/config lines) and errors last, so
# showing the head would print the warning and truncate the error.
err_lines() {
  if [ -n "${1:-}" ]; then
    printf '%s\n' "$1" | tail -n 2
  else
    printf '%s\n' "(no output)"
  fi
}

ledger_check() {
  local remote_out="" remote_rc=0 status_out="" status_rc=0
  local branch_out="" branch_rc=0 remote_branches_out="" remote_branches_rc=0
  local log_out="" log_rc=0 dir="" branch="" ahead=""
  # The dispatched project first, so --check reports on the ledger a push would
  # act on rather than whatever checkout the caller's cwd happens to be in.
  cd "${HARNESS_PROJECT:-$(git rev-parse --show-toplevel 2>/dev/null || true)}" 2>/dev/null || return 0
  command -v bd >/dev/null 2>&1 || return 0
  [ -d .beads/embeddeddolt ] || return 0
  # A failed `bd dolt remote list` is not a missing remote: an unmigrated
  # ledger or a broken bd says so itself, and naming that beats claiming the
  # beads never left this machine. Only a successful list with no origin
  # line earns the never-left lines below.
  remote_out="$(bd dolt remote list 2>&1)" || remote_rc=$?
  if [ "$remote_rc" -ne 0 ]; then
    echo "push the ledger: cannot read the Dolt remote — 'bd dolt remote list' failed:"
    err_lines "$remote_out" | sed 's/^/  /' || true
    echo "  Run it yourself and fix that first."
    return 0
  fi
  if ! printf '%s\n' "$remote_out" | grep -q '^origin'; then
    if [ -z "$(git remote get-url origin 2>/dev/null)" ]; then
      echo "push the ledger: no git origin, so no Dolt remote — the beads have never left this machine. Once the repo has an origin, wire it (bd dolt remote add origin git+<the origin URL>), then run scripts/harness ledger-push."
    else
      echo "push the ledger: no Dolt remote — the beads have never left this machine. Wire it to the repo's origin (bd dolt remote add origin git+<the origin URL>), then run scripts/harness ledger-push."
    fi
    return 0
  fi
  # Ahead needs the dolt CLI; bd alone cannot say it. Quiet without it rather
  # than wrong — the no-remote line above is the one that must always fire.
  command -v dolt >/dev/null 2>&1 || return 0
  dir="$(ledger_datadir)" || return 0
  status_out="$(dolt --data-dir "$dir" status 2>&1)" || status_rc=$?
  if [ "$status_rc" -ne 0 ]; then
    echo "push the ledger: cannot read the ledger status — 'dolt status' failed:"
    err_lines "$status_out" | sed 's/^/  /' || true
    return 0
  fi
  if ! printf '%s\n' "$status_out" | grep -q "nothing to commit, working tree clean"; then
    echo "push the ledger: uncommitted bead changes — run bd dolt commit, then scripts/harness ledger-push."
  fi
  branch_out="$(dolt --data-dir "$dir" branch 2>&1)" || branch_rc=$?
  if [ "$branch_rc" -ne 0 ]; then
    echo "push the ledger: cannot read the ledger branch — 'dolt branch' failed:"
    err_lines "$branch_out" | sed 's/^/  /' || true
    return 0
  fi
  branch="$(printf '%s\n' "$branch_out" | awk '/^\*/ { print $2 }')"
  [ -n "${branch:-}" ] || return 0
  remote_branches_out="$(dolt --data-dir "$dir" branch -a 2>&1)" || remote_branches_rc=$?
  if [ "$remote_branches_rc" -ne 0 ]; then
    echo "push the ledger: cannot read the ledger's remote branches — 'dolt branch -a' failed:"
    err_lines "$remote_branches_out" | sed 's/^/  /' || true
    return 0
  fi
  # Exact match on the last field: a substring test calls origin/main present
  # when only origin/main2 exists, and the ledger that was never pushed reads
  # as silent — the one outcome this check exists to prevent.
  if ! printf '%s\n' "$remote_branches_out" | awk '{ print $NF }' | grep -q -x -F "remotes/origin/$branch"; then
    echo "push the ledger: never pushed to origin — the beads are still only on this machine. Run scripts/harness ledger-push."
    return 0
  fi
  log_out="$(dolt --data-dir "$dir" log "origin/$branch..$branch" --oneline 2>&1)" || log_rc=$?
  if [ "$log_rc" -ne 0 ]; then
    echo "push the ledger: cannot read how far the ledger is ahead — 'dolt log' failed:"
    err_lines "$log_out" | sed 's/^/  /' || true
    return 0
  fi
  if [ -z "$log_out" ]; then
    ahead=0
  else
    ahead="$(printf '%s\n' "$log_out" | wc -l | tr -d ' ')"
  fi
  if [ -n "$ahead" ] && [ "$ahead" -gt 0 ] 2>/dev/null; then
    echo "push the ledger: $ahead commit(s) ahead of origin — run scripts/harness ledger-push."
  fi
}

if [ "${1:-}" = "--check" ]; then
  # Never fails: the brief and the gate print whatever comes back, and neither
  # may change its own verdict over a ledger it couldn't read.
  ledger_check || true
  exit 0
fi

# The project this script pushes for: the caller's checkout, not wherever the
# script file lives. Falls back to the enclosing git toplevel, as before.
ROOT="${HARNESS_PROJECT:-$(git rev-parse --show-toplevel 2>/dev/null || true)}"
[ -n "$ROOT" ] || { echo "ledger-push.sh: cannot find the project root — set HARNESS_PROJECT or run from inside the checkout" >&2; exit 1; }
cd "$ROOT"

command -v bd >/dev/null 2>&1 || {
  echo "✗ bd is not installed — there is no ledger to push." >&2
  exit 1
}

# Checked before pushing rather than letting `bd dolt push` fail, because its
# own message for this case names a remote that isn't configured, which reads
# like a network problem and sends you looking in the wrong place. A failed
# list is not a missing remote — name bd's own error instead.
remote_out=""
remote_rc=0
remote_out="$(bd dolt remote list 2>&1)" || remote_rc=$?
if [ "$remote_rc" -ne 0 ]; then
  echo "✗ cannot read the Dolt remote — 'bd dolt remote list' failed:" >&2
  err_lines "$remote_out" | sed 's/^/  /' >&2 || true
  echo "  Run it yourself and fix that first." >&2
  exit 1
fi
if ! printf '%s\n' "$remote_out" | grep -q '^origin'; then
  echo "✗ no Dolt remote — the ledger has never left this machine." >&2
  echo "  Wire it to the repo's own origin, then re-run:" >&2
  echo "      bd dolt remote add origin git+\$(git remote get-url origin)" >&2
  echo "  'harness add' does this at install time; a ledger that predates that" >&2
  echo "  step, or a repo whose origin arrived later, needs it once by hand." >&2
  exit 1
fi

# Auto-commit is on for normal writes, so this is usually a no-op and says
# "Nothing to commit." Run anyway: the batch auto-commit policy defers commits,
# and under it an uncommitted working set pushes as an empty change silently.
bd dolt commit -m "ledger" >/dev/null 2>&1 || true

# The git-committed copy: .beads/issues.jsonl is what a fresh clone hydrates
# from, and a plain `bd export` omits memories — the store the harness tells
# every project to keep its knowledge in. Regenerate with them, so both
# transports carry the whole ledger. A regen failure warns and continues: the
# Dolt ref above is the primary transport, and a stale JSONL must never block
# it — the gate's export probe keeps the staleness visible instead.
if ! bd export --include-memories -o .beads/issues.jsonl >/dev/null 2>&1; then
  echo "  ! ledger export failed — .beads/issues.jsonl stays stale; continuing to the Dolt push, which still carries everything." >&2
fi

if push_out="$(bd dolt push 2>&1)"; then
  echo "✓ ledger pushed"
else
  echo "$push_out" >&2
  echo "✗ the ledger did not reach git — the beads are still only on this machine." >&2
  # The push has failed before as a host-side rejection (GitHub answering
  # HTTP 400 on the table-file upload while plain `git push` to the same
  # origin kept working) that cleared on a later retry with nothing changed
  # here — so retry this script first. A working `git push` proves nothing
  # about this path either way: the ledger travels on its own Dolt ref, not
  # on any branch git pushes.
  echo "  Retry scripts/harness ledger-push — a transient host rejection clears on its own." >&2
  echo "  If it persists, separate the read path from the write path:" >&2
  echo "      bd dolt pull                    # the read path; usually still works" >&2
  echo "      bd dolt remote list             # the ref this pushes to" >&2
  echo "      scripts/harness ledger-push --check  # how far behind the push is" >&2
  exit 1
fi
