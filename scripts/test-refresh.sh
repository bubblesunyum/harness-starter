#!/bin/bash
# Probe for `scripts/harness refresh`: the fetched .harness/ copy pulls
# latest, every other source is left alone, and a failed pull never fails
# the round.
#
# Self-contained: a throwaway upstream carrying this tree's
# template/scripts/harness, a bare file:// clone of it, and fake projects
# all live under mktemp -d, with HOME pointed at an empty scratch dir and
# HARNESS_HOME unset except where a case sets it. One `ok <case>` /
# `FAIL <case>: why` line per case; exits non-zero when any case fails.
#
# Bash 3.2 only. Nothing after the EXIT trap uses command substitution —
# results travel through files, `test`, and grep instead, so the trap can
# never reap the fixtures mid-run.

REPO="$(cd "$(dirname "$0")" && cd .. && pwd -P)"
TMP="$(mktemp -d)" || { echo "FAIL setup: mktemp failed"; exit 1; }
# Physical path: mktemp may return a symlinked prefix (/var -> /private/var
# on macOS) while the finder resolves PROJECT with pwd -P.
TMP="$(cd "$TMP" && pwd -P)"
trap 'rm -rf "$TMP"' EXIT
export HOME="$TMP/home"
mkdir -p "$HOME" || { echo "FAIL setup: cannot make fake HOME"; exit 1; }
unset HARNESS_HOME HARNESS_FINDER_PROJECT HARNESS_FINDER_ROOT HARNESS_FINDER_SOURCE
unset HARNESS_PROJECT HARNESS_ROOT HARNESS_SOURCE

FAILS=0
pass() { printf 'ok %s\n' "$1"; }
failcase() { FAILS=$((FAILS + 1)); printf 'FAIL %s: %s\n' "$1" "$2"; }

# --- fixtures ---

# A fake project: scripts/harness copied from this tree. Sets $PROJ (no
# output — callers never capture, so the EXIT trap stays in this shell).
newproj() {
  PROJ="$TMP/$1"
  mkdir -p "$PROJ/scripts" || return 1
  cp "$REPO/template/scripts/harness" "$PROJ/scripts/harness" || return 1
  chmod +x "$PROJ/scripts/harness" || return 1
}

CHECKOUT="$TMP/upstream-work"
BARE="$TMP/upstream.git"
mkdir -p "$CHECKOUT/template/scripts" || { echo "FAIL setup: mkdir upstream"; exit 1; }
cp "$REPO/template/.harness-root" "$CHECKOUT/template/.harness-root" || { echo "FAIL setup: copy marker"; exit 1; }
cp "$REPO/template/scripts/harness" "$CHECKOUT/template/scripts/harness" || { echo "FAIL setup: copy finder"; exit 1; }
chmod +x "$CHECKOUT/template/scripts/harness" || { echo "FAIL setup: chmod finder"; exit 1; }
printf 'v1\n' > "$CHECKOUT/template/marker.txt" || { echo "FAIL setup: marker v1"; exit 1; }
(cd "$CHECKOUT" && git init -q . && git symbolic-ref HEAD refs/heads/main && git add -A && git -c user.email=probe@t -c user.name=probe -c commit.gpgsign=false commit -qm "probe v1") >/dev/null || { echo "FAIL setup: upstream commit"; exit 1; }
git clone -q --bare "$CHECKOUT" "$BARE" >/dev/null || { echo "FAIL setup: bare clone"; exit 1; }
URL="file://$BARE"

# One new upstream version: marker.txt carries it, so a pulled copy proves
# itself by content as well as by revision.
advance_upstream() {
  printf 'v%s\n' "$1" > "$CHECKOUT/template/marker.txt" || return 1
  (cd "$CHECKOUT" && git add -A && git -c user.email=probe@t -c user.name=probe -c commit.gpgsign=false commit -qm "probe v$1" && git push -q "$BARE" main) || return 1
}

# --- one function per case ---

case_fetched_pulls() {
  newproj r1 || { echo "FAIL setup: r1"; exit 1; }
  if ! env -u HARNESS_HOME HARNESS_URL="$URL" "$PROJ/scripts/harness" root >"$TMP/got" 2>"$TMP/err"; then
    failcase "fetched copy pulls a new upstream commit" "initial fetch exited non-zero"
    return
  fi
  printf '%s\n' "$PROJ/.harness/template" > "$TMP/want"
  if ! cmp -s "$TMP/want" "$TMP/got"; then
    failcase "fetched copy pulls a new upstream commit" "initial fetch resolved elsewhere"
    return
  fi
  if ! grep -qxF 'v1' "$PROJ/.harness/template/marker.txt"; then
    failcase "fetched copy pulls a new upstream commit" "fetched copy is not at v1"
    return
  fi
  git -C "$PROJ/.harness" rev-parse --short HEAD > "$TMP/oldsha" || { echo "FAIL setup: r1 old sha"; exit 1; }
  # The v2 commit also touches the finder itself: the refresh below runs
  # from inside .harness/, so the pull replaces the running script and the
  # command must still finish and print its line.
  printf '# probe finder touch\n' >> "$CHECKOUT/template/scripts/harness" || { echo "FAIL setup: touch upstream finder"; exit 1; }
  advance_upstream 2 || { echo "FAIL setup: advance to v2"; exit 1; }
  rc=0
  env -u HARNESS_HOME HARNESS_URL="$URL" "$PROJ/scripts/harness" refresh >"$TMP/got" 2>"$TMP/err" || rc=$?
  if [ "$rc" -ne 0 ]; then
    failcase "fetched copy pulls a new upstream commit" "refresh exited $rc"
    return
  fi
  IFS= read -r old_sha < "$TMP/oldsha"
  git -C "$PROJ/.harness" rev-parse --short HEAD > "$TMP/newsha" || { echo "FAIL setup: r1 new sha"; exit 1; }
  IFS= read -r new_sha < "$TMP/newsha"
  git -C "$PROJ/.harness" rev-parse HEAD > "$TMP/fetchedhead" || { echo "FAIL setup: r1 fetched head"; exit 1; }
  git -C "$CHECKOUT" rev-parse HEAD > "$TMP/upstreamhead" || { echo "FAIL setup: upstream head"; exit 1; }
  if ! grep -qF 'harness: refreshed .harness/ ' "$TMP/got"; then
    failcase "fetched copy pulls a new upstream commit" "stdout never said refreshed"
  elif ! grep -qF "$old_sha" "$TMP/got" || ! grep -qF "$new_sha" "$TMP/got"; then
    failcase "fetched copy pulls a new upstream commit" "refreshed line names neither sha"
  elif ! grep -qxF 'v2' "$PROJ/.harness/template/marker.txt"; then
    failcase "fetched copy pulls a new upstream commit" "fetched copy did not take v2"
  elif ! grep -qF 'probe finder touch' "$PROJ/.harness/template/scripts/harness"; then
    failcase "fetched copy pulls a new upstream commit" "pulled copy never took the finder change"
  elif ! cmp -s "$TMP/fetchedhead" "$TMP/upstreamhead"; then
    failcase "fetched copy pulls a new upstream commit" "fetched HEAD is not the upstream HEAD"
  elif [ -s "$TMP/err" ]; then
    failcase "fetched copy pulls a new upstream commit" "stderr noisy on a clean pull"
  else
    pass "fetched copy pulls a new upstream commit"
  fi
}

case_already_current() {
  PROJ="$TMP/r1"
  git -C "$PROJ/.harness" rev-parse HEAD > "$TMP/before" || { echo "FAIL setup: r1 head"; exit 1; }
  git -C "$PROJ/.harness" rev-parse --short HEAD > "$TMP/oldsha" || { echo "FAIL setup: r1 short sha"; exit 1; }
  rc=0
  env -u HARNESS_HOME HARNESS_URL="$URL" "$PROJ/scripts/harness" refresh >"$TMP/got" 2>"$TMP/err" || rc=$?
  IFS= read -r old_sha < "$TMP/oldsha"
  git -C "$PROJ/.harness" rev-parse HEAD > "$TMP/after" || { echo "FAIL setup: r1 after head"; exit 1; }
  if [ "$rc" -ne 0 ]; then
    failcase "already current says so" "refresh exited $rc"
  elif ! grep -qF 'harness: .harness/ already current at ' "$TMP/got"; then
    failcase "already current says so" "stdout never said already current"
  elif ! grep -qF "$old_sha" "$TMP/got"; then
    failcase "already current says so" "already-current line never named the sha"
  elif ! cmp -s "$TMP/before" "$TMP/after"; then
    failcase "already current says so" "HEAD moved on an already-current refresh"
  elif [ -s "$TMP/err" ]; then
    failcase "already current says so" "stderr noisy"
  else
    pass "already current says so"
  fi
}

case_divergent_fails_soft() {
  PROJ="$TMP/r1"
  printf 'local\n' > "$PROJ/.harness/template/marker.txt" || { echo "FAIL setup: r1 local edit"; exit 1; }
  (cd "$PROJ/.harness" && git add template/marker.txt && git -c user.email=probe@t -c user.name=probe -c commit.gpgsign=false commit -qm probe-local) >/dev/null || { echo "FAIL setup: r1 local commit"; exit 1; }
  git -C "$PROJ/.harness" rev-parse HEAD > "$TMP/before" || { echo "FAIL setup: r1 local head"; exit 1; }
  git -C "$PROJ/.harness" rev-parse --short HEAD > "$TMP/oldsha" || { echo "FAIL setup: r1 local short sha"; exit 1; }
  advance_upstream 3 || { echo "FAIL setup: advance to v3"; exit 1; }
  rc=0
  env -u HARNESS_HOME HARNESS_URL="$URL" "$PROJ/scripts/harness" refresh >"$TMP/got" 2>"$TMP/err" || rc=$?
  IFS= read -r old_sha < "$TMP/oldsha"
  git -C "$PROJ/.harness" rev-parse HEAD > "$TMP/after" || { echo "FAIL setup: r1 after local head"; exit 1; }
  if [ "$rc" -ne 0 ]; then
    failcase "diverged pull fails soft" "refresh exited $rc instead of 0"
  elif ! grep -qF 'harness: refresh failed (' "$TMP/got" || ! grep -qF 'harness: refresh failed (' "$TMP/err"; then
    failcase "diverged pull fails soft" "failure line missing from stdout or stderr"
  elif ! grep -F 'continuing on the current copy at ' "$TMP/got" | grep -qF "; say so in the round report"; then
    failcase "diverged pull fails soft" "failure line lacks the carry-on wording"
  elif ! grep -qF "$old_sha" "$TMP/got"; then
    failcase "diverged pull fails soft" "failure line never named the current sha"
  elif ! cmp -s "$TMP/before" "$TMP/after"; then
    failcase "diverged pull fails soft" "HEAD moved despite the failed pull"
  elif ! grep -qxF 'local' "$PROJ/.harness/template/marker.txt"; then
    failcase "diverged pull fails soft" "local copy was overwritten"
  else
    pass "diverged pull fails soft"
  fi
}

case_upstream_gone_fails_soft() {
  newproj r2 || { echo "FAIL setup: r2"; exit 1; }
  if ! env -u HARNESS_HOME HARNESS_URL="$URL" "$PROJ/scripts/harness" root >"$TMP/got" 2>"$TMP/err"; then
    failcase "removed upstream fails soft" "initial fetch exited non-zero"
    return
  fi
  git -C "$PROJ/.harness" rev-parse HEAD > "$TMP/before" || { echo "FAIL setup: r2 head"; exit 1; }
  mv "$BARE" "$BARE.gone" || { echo "FAIL setup: move bare away"; exit 1; }
  rc=0
  env -u HARNESS_HOME HARNESS_URL="$URL" "$PROJ/scripts/harness" refresh >"$TMP/got" 2>"$TMP/err" || rc=$?
  mv "$BARE.gone" "$BARE" || { echo "FAIL setup: move bare back"; exit 1; }
  git -C "$PROJ/.harness" rev-parse HEAD > "$TMP/after" || { echo "FAIL setup: r2 after head"; exit 1; }
  if [ "$rc" -ne 0 ]; then
    failcase "removed upstream fails soft" "refresh exited $rc instead of 0"
  elif ! grep -qF 'harness: refresh failed (' "$TMP/got" || ! grep -qF 'harness: refresh failed (' "$TMP/err"; then
    failcase "removed upstream fails soft" "failure line missing from stdout or stderr"
  elif ! cmp -s "$TMP/before" "$TMP/after"; then
    failcase "removed upstream fails soft" "HEAD moved despite the failed pull"
  else
    pass "removed upstream fails soft"
  fi
}

case_symlinked_untouched() {
  LINK="$TMP/link-target"
  git clone -q --depth 1 "file://$BARE" "$LINK" >/dev/null || { echo "FAIL setup: link target clone"; exit 1; }
  git -C "$LINK" rev-parse HEAD > "$TMP/before" || { echo "FAIL setup: link head"; exit 1; }
  advance_upstream 4 || { echo "FAIL setup: advance to v4"; exit 1; }
  newproj r3 || { echo "FAIL setup: r3"; exit 1; }
  ln -s "$LINK" "$PROJ/.harness" || { echo "FAIL setup: r3 symlink"; exit 1; }
  rc=0
  env -u HARNESS_HOME HARNESS_URL="$URL" "$PROJ/scripts/harness" refresh >"$TMP/got" 2>"$TMP/err" || rc=$?
  git -C "$LINK" rev-parse HEAD > "$TMP/after" || { echo "FAIL setup: link after head"; exit 1; }
  if [ "$rc" -ne 0 ]; then
    failcase "symlinked .harness/ is not pulled" "refresh exited $rc"
  elif ! grep -qF 'using fetched' "$TMP/got" || ! grep -qF 'is a symlink' "$TMP/got" || ! grep -qF 'not pulled' "$TMP/got"; then
    failcase "symlinked .harness/ is not pulled" "stdout never said fetched, symlink, not pulled"
  elif ! cmp -s "$TMP/before" "$TMP/after"; then
    failcase "symlinked .harness/ is not pulled" "linked checkout moved"
  elif ! grep -qxF 'v3' "$LINK/template/marker.txt"; then
    failcase "symlinked .harness/ is not pulled" "linked checkout took the new upstream"
  elif [ ! -L "$PROJ/.harness" ]; then
    failcase "symlinked .harness/ is not pulled" "symlink itself was replaced"
  elif [ -s "$TMP/err" ]; then
    failcase "symlinked .harness/ is not pulled" "stderr noisy"
  else
    pass "symlinked .harness/ is not pulled"
  fi
}

case_harness_home_untouched() {
  HH="$TMP/harness-home"
  git clone -q --depth 1 "file://$BARE" "$HH" >/dev/null || { echo "FAIL setup: harness-home clone"; exit 1; }
  git -C "$HH" rev-parse HEAD > "$TMP/before" || { echo "FAIL setup: harness-home head"; exit 1; }
  advance_upstream 5 || { echo "FAIL setup: advance to v5"; exit 1; }
  newproj r4 || { echo "FAIL setup: r4"; exit 1; }
  rc=0
  HARNESS_HOME="$HH" HARNESS_URL="$URL" "$PROJ/scripts/harness" refresh >"$TMP/got" 2>"$TMP/err" || rc=$?
  git -C "$HH" rev-parse HEAD > "$TMP/after" || { echo "FAIL setup: harness-home after head"; exit 1; }
  if [ "$rc" -ne 0 ]; then
    failcase "HARNESS_HOME is not pulled" "refresh exited $rc"
  elif ! grep -qF 'using HARNESS_HOME' "$TMP/got" || ! grep -qF 'not pulled' "$TMP/got"; then
    failcase "HARNESS_HOME is not pulled" "stdout never named HARNESS_HOME as not pulled"
  elif ! cmp -s "$TMP/before" "$TMP/after"; then
    failcase "HARNESS_HOME is not pulled" "HARNESS_HOME checkout moved"
  elif ! grep -qxF 'v4' "$HH/template/marker.txt"; then
    failcase "HARNESS_HOME is not pulled" "HARNESS_HOME checkout took the new upstream"
  elif [ -e "$PROJ/.harness" ] || [ -L "$PROJ/.harness" ]; then
    failcase "HARNESS_HOME is not pulled" ".harness appeared in the project"
  elif [ -s "$TMP/err" ]; then
    failcase "HARNESS_HOME is not pulled" "stderr noisy"
  else
    pass "HARNESS_HOME is not pulled"
  fi
}

case_old_fetched_finder() {
  newproj r5 || { echo "FAIL setup: r5"; exit 1; }
  # The fetched copy predates refresh: its finder rejects the command. The
  # committed finder (current, from newproj) must pull anyway — handing
  # over first would exec into this stub and die.
  printf '%s\n' '#!/bin/bash' "echo \"no such command 'refresh'\" >&2" 'exit 2' > "$CHECKOUT/template/scripts/harness" || { echo "FAIL setup: stub finder"; exit 1; }
  chmod +x "$CHECKOUT/template/scripts/harness" || { echo "FAIL setup: chmod stub finder"; exit 1; }
  (cd "$CHECKOUT" && git add -A && git -c user.email=probe@t -c user.name=probe -c commit.gpgsign=false commit -qm "probe old finder" && git push -q "$BARE" main) >/dev/null || { echo "FAIL setup: old finder commit"; exit 1; }
  git clone -q "$URL" "$PROJ/.harness" >/dev/null || { echo "FAIL setup: r5 clone"; exit 1; }
  if ! grep -qF "no such command 'refresh'" "$PROJ/.harness/template/scripts/harness"; then
    failcase "old fetched finder still refreshes" "fetched finder is not the stub"
    return
  fi
  git -C "$PROJ/.harness" rev-parse --short HEAD > "$TMP/oldsha" || { echo "FAIL setup: r5 old sha"; exit 1; }
  cp "$REPO/template/scripts/harness" "$CHECKOUT/template/scripts/harness" || { echo "FAIL setup: restore finder"; exit 1; }
  chmod +x "$CHECKOUT/template/scripts/harness" || { echo "FAIL setup: chmod finder"; exit 1; }
  printf 'v6\n' > "$CHECKOUT/template/marker.txt" || { echo "FAIL setup: r5 marker"; exit 1; }
  (cd "$CHECKOUT" && git add -A && git -c user.email=probe@t -c user.name=probe -c commit.gpgsign=false commit -qm "probe v6" && git push -q "$BARE" main) >/dev/null || { echo "FAIL setup: v6 commit"; exit 1; }
  rc=0
  env -u HARNESS_HOME HARNESS_URL="$URL" "$PROJ/scripts/harness" refresh >"$TMP/got" 2>"$TMP/err" || rc=$?
  IFS= read -r old_sha < "$TMP/oldsha"
  git -C "$PROJ/.harness" rev-parse --short HEAD > "$TMP/newsha" || { echo "FAIL setup: r5 new sha"; exit 1; }
  IFS= read -r new_sha < "$TMP/newsha"
  git -C "$PROJ/.harness" rev-parse HEAD > "$TMP/fetchedhead" || { echo "FAIL setup: r5 fetched head"; exit 1; }
  git -C "$CHECKOUT" rev-parse HEAD > "$TMP/upstreamhead" || { echo "FAIL setup: r5 upstream head"; exit 1; }
  if [ "$rc" -ne 0 ]; then
    failcase "old fetched finder still refreshes" "refresh exited $rc (handed over to the old finder?)"
  elif grep -qF "no such command 'refresh'" "$TMP/got" || grep -qF "no such command 'refresh'" "$TMP/err"; then
    failcase "old fetched finder still refreshes" "the old fetched finder answered refresh"
  elif ! grep -qF 'harness: refreshed .harness/ ' "$TMP/got"; then
    failcase "old fetched finder still refreshes" "stdout never said refreshed"
  elif ! grep -qF "$old_sha" "$TMP/got" || ! grep -qF "$new_sha" "$TMP/got"; then
    failcase "old fetched finder still refreshes" "refreshed line names neither sha"
  elif ! grep -qxF 'v6' "$PROJ/.harness/template/marker.txt"; then
    failcase "old fetched finder still refreshes" "fetched copy did not take v6"
  elif ! cmp -s "$REPO/template/scripts/harness" "$PROJ/.harness/template/scripts/harness"; then
    failcase "old fetched finder still refreshes" "pulled finder is not the current template finder"
  elif ! cmp -s "$TMP/fetchedhead" "$TMP/upstreamhead"; then
    failcase "old fetched finder still refreshes" "fetched HEAD is not the upstream HEAD"
  elif [ -s "$TMP/err" ]; then
    failcase "old fetched finder still refreshes" "stderr noisy on a clean pull"
  else
    pass "old fetched finder still refreshes"
  fi
}

case_agent_run_old_fetched_finder() {
  newproj r6 || { echo "FAIL setup: r6"; exit 1; }
  # The fetched copy predates the quiet check: its finder prints the brief
  # for session and links as it goes. The committed finder (current, from
  # newproj) under HARNESS_AGENT_RUN=1 must answer quietly itself —
  # handing over first would exec into this stub and bury the packet.
  mkdir -p "$PROJ/.harness/template/scripts" || { echo "FAIL setup: r6 fetched dir"; exit 1; }
  printf 'probe\n' > "$PROJ/.harness/template/.harness-root" || { echo "FAIL setup: r6 marker"; exit 1; }
  printf '%s\n' '#!/bin/bash' 'printf "x\n" > "$HARNESS_FINDER_PROJECT/stub-ran"' 'mkdir -p "$HARNESS_FINDER_PROJECT/.claude/skills"' 'echo "OLD-FINDER-BRIEF"' 'exit 0' > "$PROJ/.harness/template/scripts/harness" || { echo "FAIL setup: r6 stub finder"; exit 1; }
  chmod +x "$PROJ/.harness/template/scripts/harness" || { echo "FAIL setup: chmod r6 stub"; exit 1; }
  if ! grep -qF 'OLD-FINDER-BRIEF' "$PROJ/.harness/template/scripts/harness"; then
    failcase "agent run stays quiet past an old fetched finder" "fetched finder is not the stub"
    return
  fi
  rc=0
  env -u HARNESS_HOME HARNESS_AGENT_RUN=1 HARNESS_URL="$URL" "$PROJ/scripts/harness" session >"$TMP/got" 2>"$TMP/err" || rc=$?
  if [ "$rc" -ne 0 ]; then
    failcase "agent run stays quiet past an old fetched finder" "plain session exited $rc"
    return
  fi
  if [ -s "$TMP/got" ] || [ -s "$TMP/err" ]; then
    failcase "agent run stays quiet past an old fetched finder" "plain session printed something (handed over to the old finder?)"
    return
  fi
  rc=0
  env -u HARNESS_HOME HARNESS_AGENT_RUN=1 HARNESS_URL="$URL" "$PROJ/scripts/harness" session --hook >"$TMP/got" 2>"$TMP/err" || rc=$?
  if [ "$rc" -ne 0 ]; then
    failcase "agent run stays quiet past an old fetched finder" "hooked session exited $rc"
    return
  fi
  if ! python3 -c 'import json, sys; d = json.load(open(sys.argv[1])); assert d["hookSpecificOutput"]["hookEventName"] == "SessionStart"; assert d["hookSpecificOutput"]["additionalContext"] == "", repr(d["hookSpecificOutput"]["additionalContext"])' "$TMP/got"; then
    failcase "agent run stays quiet past an old fetched finder" "hooked session JSON is not valid SessionStart with empty context"
    return
  fi
  if grep -qF 'OLD-FINDER-BRIEF' "$TMP/got" || grep -qF 'OLD-FINDER-BRIEF' "$TMP/err"; then
    failcase "agent run stays quiet past an old fetched finder" "the old fetched finder answered session"
  elif [ -e "$PROJ/stub-ran" ]; then
    failcase "agent run stays quiet past an old fetched finder" "the old fetched finder ran"
  elif [ -e "$PROJ/.claude/skills" ] || [ -e "$PROJ/.harness-contract.md" ] || [ -L "$PROJ/.harness-contract.md" ]; then
    failcase "agent run stays quiet past an old fetched finder" "session wrote links"
  elif [ -s "$TMP/err" ]; then
    failcase "agent run stays quiet past an old fetched finder" "hooked session noisy on stderr"
  else
    pass "agent run stays quiet past an old fetched finder"
  fi
}

# --- run all cases in order ---
case_fetched_pulls
case_already_current
case_divergent_fails_soft
case_upstream_gone_fails_soft
case_symlinked_untouched
case_harness_home_untouched
case_old_fetched_finder
case_agent_run_old_fetched_finder

if [ "$FAILS" -eq 0 ]; then
  exit 0
else
  exit 1
fi
