#!/bin/bash
# Check that the committed beads export matches the live ledger, refreshing a
# stale tracked export in place (one line) and passing. Hand-edits to a tracked
# export are overwritten by the refresh (accepted tradeoff — commit-time
# freshness is guaranteed by the pre-commit hook regenerating+staging on every
# commit); missing/untracked/gitignored/regen-failure still fail. This is
# callable on its own so ledger probes do not need to run the rest of the gate.
set -uo pipefail
ROOT="${HARNESS_PROJECT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
cd "$ROOT"

# Temp path for the in-place export refresh below. Global (not local): the
# EXIT/RETURN cleanup trap reads it after the function's locals are gone.
_LEDGER_EXPORT_REFRESH_TMP=""

fail_compare() {
  echo "  FAIL  ledger export"
  echo "        error: could not compare the live ledger to the committed export:"
  echo "        bd export --include-memories -o .beads/issues.jsonl"
}

fail_refresh() {
  echo "  FAIL  ledger export"
  echo "        error: could not refresh stale .beads/issues.jsonl ($1) — leaving the last good export in place:"
  echo "        bd export --include-memories -o .beads/issues.jsonl"
}

is_uint() {
  case "${1:-}" in
    ''|*[!0-9]*) return 1 ;;
  esac
  return 0
}

ledger_export_check() {
  if ! command -v bd >/dev/null 2>&1 || [ ! -d .beads/embeddeddolt ]; then
    # No live ledger: bd missing, or a fresh clone carrying the committed
    # export without the gitignored Dolt working set behind it — the
    # directory-without-a-database shape add.sh warns about. Nothing to carry,
    # so nothing to prove, but said out loud.
    echo "  ok    ledger export: no live ledger, skipping"
    return 0
  fi
  local tmp bd_out
  tmp="$(mktemp)" || { echo "  FAIL  ledger export"; echo "        error: mktemp failed"; return 1; }
  if ! bd_out="$(bd export --include-memories -o "$tmp" 2>&1)"; then
    echo "  FAIL  ledger export"
    if [ -n "$bd_out" ]; then
      printf '%s\n' "$bd_out" | head -5 | sed -e 's/^/        /'
    fi
    echo "        run it yourself for the whole error:"
    echo "        bd export --include-memories -o .beads/issues.jsonl"
    rm -f "$tmp"
    return 1
  fi
  if [ ! -f .beads/issues.jsonl ]; then
    if [ -s "$tmp" ]; then
      echo "  FAIL  ledger export"
      echo "        error: the ledger has beads but no committed export — nothing reaches a fresh clone:"
      echo "        bd export --include-memories -o .beads/issues.jsonl"
      rm -f "$tmp"
      return 1
    fi
    rm -f "$tmp"
    echo "  ok    ledger export: ledger empty, nothing to carry"
    return 0
  fi
  # Present is not enough — the export only reaches a fresh clone when it is
  # tracked. An untracked file matches content yet carries nothing, and every
  # session then rediscovers the `??` in git status (har-l5a).
  if command -v git >/dev/null 2>&1 && git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    if git check-ignore -q .beads/issues.jsonl 2>/dev/null; then
      echo "  FAIL  ledger export"
      echo "        error: .beads/issues.jsonl is gitignored — nothing reaches a fresh clone:"
      echo "        un-ignore it, then git add .beads/issues.jsonl"
      rm -f "$tmp"
      return 1
    fi
    if ! git ls-files --error-unmatch .beads/issues.jsonl >/dev/null 2>&1; then
      echo "  FAIL  ledger export"
      echo "        error: .beads/issues.jsonl exists but is untracked — nothing reaches a fresh clone:"
      echo "        git add .beads/issues.jsonl"
      rm -f "$tmp"
      return 1
    fi
  fi
  local cmp_out
  # No apostrophes inside this heredoc: bash 3.2 scans single quotes even
  # through the quoted delimiter once the heredoc sits inside "$(...)", and an
  # unbalanced one breaks the whole parse.
  cmp_out="$(python3 - "$tmp" .beads/issues.jsonl <<'PYEOF'
import re, sys
export_path, committed_path = sys.argv[1], sys.argv[2]
def lines(path):
    with open(path, errors="replace") as f:
        return {l.rstrip("\n") for l in f if l.rstrip("\n")}
fresh, committed = lines(export_path), lines(committed_path)
missing = fresh - committed
gone = committed - fresh
# har-dp5: the bd pre-commit hook rewrites the file as a plain issues-only
# export when export.auto=true and .beads paths are staged, dropping every
# memory from the working copy. A stale file is usually missing a bead or
# two; a file holding zero memories while the ledger has them is that hook.
fresh_mem = sum(1 for l in fresh if re.search(r'"_type"\s*:\s*"memory"', l))
committed_mem = sum(1 for l in committed if re.search(r'"_type"\s*:\s*"memory"', l))
if not (missing or gone):
    print("MATCH")
else:
    print("DIFFER %d %d %d" % (len(missing) + len(gone), fresh_mem, committed_mem))
PYEOF
)"
  if [ $? -ne 0 ]; then
    fail_compare
    rm -f "$tmp"
    return 1
  fi
  if [ "$cmp_out" = "MATCH" ]; then
    rm -f "$tmp"
    echo "  ok    ledger export matches the committed file"
    return 0
  fi
  case "$cmp_out" in
    DIFFER\ *) ;;
    *)
      fail_compare
      rm -f "$tmp"
      return 1
      ;;
  esac
  # Tracked but stale: refresh in place instead of failing. Hand-edits to the
  # tracked export are overwritten here (accepted tradeoff — the pre-commit
  # hook regenerates+stages on every commit, so commit-time freshness holds).
  # deliberate: word-split the DIFFER line into positional fields; quoting here would break the parse.
  set -- $cmp_out
  local changed fresh_mem committed_mem
  changed="${2:-0}"
  fresh_mem="${3:-0}"
  committed_mem="${4:-0}"
  if ! is_uint "$changed" || ! is_uint "$fresh_mem" || ! is_uint "$committed_mem"; then
    fail_compare
    rm -f "$tmp"
    return 1
  fi
  # Through a temp file in .beads/ and rename only (the pre-commit hook's
  # pattern): a failed refresh must never truncate the last good export.
  # The trap is the backstop for death between mktemp and mv — a kill there
  # must never leave a temp file for a later `git add -A` to sweep into a
  # commit. A SIGKILL-stranded temp cannot be trapped; that residue is
  # accepted (the capture gate recognizes the prefix as ledger litter).
  local refresh_tmp
  if ! refresh_tmp="$(mktemp .beads/.harness-export-XXXXXX)"; then
    fail_refresh "mktemp failed"
    rm -f "$tmp"
    return 1
  fi
  _LEDGER_EXPORT_REFRESH_TMP="$refresh_tmp"
  trap 'rm -f "$_LEDGER_EXPORT_REFRESH_TMP"' EXIT RETURN
  if ! cat "$tmp" > "$refresh_tmp"; then
    fail_refresh "write failed"
    rm -f "$tmp" "$refresh_tmp"
    trap - EXIT RETURN
    _LEDGER_EXPORT_REFRESH_TMP=""
    return 1
  fi
  if ! mv "$refresh_tmp" .beads/issues.jsonl; then
    fail_refresh "rename failed"
    rm -f "$tmp" "$refresh_tmp"
    trap - EXIT RETURN
    _LEDGER_EXPORT_REFRESH_TMP=""
    return 1
  fi
  trap - EXIT RETURN
  _LEDGER_EXPORT_REFRESH_TMP=""
  rm -f "$tmp"
  if [ "$fresh_mem" -gt 0 ] && [ "$committed_mem" -eq 0 ]; then
    echo "  ok    ledger export: refreshed stale .beads/issues.jsonl from the live ledger ($changed line(s) changed, $fresh_mem memories restored)"
    echo "        note: the committed file held no memories — that is the shape of bd's pre-commit plain rewrite, not ordinary drift."
    return 0
  fi
  echo "  ok    ledger export: refreshed stale .beads/issues.jsonl from the live ledger ($changed line(s) changed)"
  return 0
}


ledger_export_check
