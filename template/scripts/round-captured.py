#!/usr/bin/env python3
"""Fail a round whose work has no later handoff capture.

A work commit with no later handoff capture leaves the round unrecorded,
and nothing else reddens for it -- so skipping wrap-up stays free. The gate
fails that shape here and stays silent mid-round: in-progress beads mean the
round is still open, and a pending handoff note means wrap-up already holds
it (its own pre-commit gate must pass with the note staged).

Interface: round-captured.py check
Exit 0 on pass or skip, 1 on failure. Failure lines start with "error:" so
the gate report echoes them beside the FAIL line.
"""

import json
import os
import subprocess
import sys

HANDOFFS = "harness/handoffs/"


def capture(args):
    return subprocess.run(args, capture_output=True, text=True)


def is_nonwork(path):
    if path == ".beads/issues.jsonl":
        return True
    if path.startswith(".beads/.harness-"):
        return True
    if path == "harness/laurels.jsonl":
        return True
    if path == "harness/learning.jsonl":
        return True
    if path.startswith("harness/handoffs/"):
        return True
    return False


def unquote(path):
    path = path.strip()
    if len(path) >= 2 and path.startswith('"') and path.endswith('"'):
        return path[1:-1]
    return path


def is_note(path):
    if not path.startswith(HANDOFFS):
        return False
    rest = path[len(HANDOFFS):]
    if "/" in rest or not rest.endswith(".md"):
        return False
    return not rest.startswith(".live-")


def note_candidate(line):
    """Pending-capture note path for one porcelain line, else "".

    Only the worktree side counts: staged or unstaged deletions (D) and
    typechanges (T) never read as pending, and a rename counts only its new
    side -- a rename away from the handoffs dir is a removal, not a capture.
    """
    if " -> " in line:
        return unquote(line.split(" -> ")[-1]) if is_note(unquote(line.split(" -> ")[-1])) else ""
    if len(line) < 4:
        return ""
    if line[0] in ("D", "T") or line[1] in ("D", "T"):
        return ""
    cand = unquote(line[3:])
    return cand if is_note(cand) else ""


def check():
    if capture(["git", "rev-parse", "--is-inside-work-tree"]).returncode != 0:
        print("  skip  round captured: not a git work tree")
        return 0
    if capture(["git", "rev-parse", "HEAD"]).returncode != 0:
        print("  skip  round captured: no commits yet")
        return 0
    if not os.path.isdir("harness/handoffs"):
        print("  skip  round captured: no handoffs directory")
        return 0
    try:
        out = subprocess.run(
            ["bd", "list", "--status", "in_progress", "--json"],
            capture_output=True, text=True)
    except FileNotFoundError:
        print("  skip  round captured: no bd here, skipping")
        return 0
    if out.returncode != 0:
        if not os.path.isdir(".beads/embeddeddolt"):
            print("  skip  round captured: no live ledger, skipping")
            return 0
        print("  skip  round captured: cannot list in progress beads, never fails blind")
        return 0
    try:
        found = json.loads(out.stdout or "[]")
    except ValueError:
        print("  skip  round captured: cannot read the bead list, never fails blind")
        return 0
    if isinstance(found, list) and len(found) > 0:
        print("  ok    round captured: round in progress with %d in progress bead(s)" % len(found))
        return 0
    if isinstance(found, dict) and len(found) > 0:
        print("  ok    round captured: round in progress")
        return 0
    r = capture(["git", "status", "--porcelain", "--", "harness/handoffs"])
    if r.returncode == 0:
        for line in r.stdout.splitlines():
            if note_candidate(line):
                print("  ok    round captured: handoff note pending capture")
                return 0
    r = capture(["git", "log", "-1", "--format=%H", "--", "harness/handoffs/"])
    boundary = r.stdout.strip() if r.returncode == 0 else ""
    commits = []
    if boundary:
        r = capture(["git", "log", "--format=%H", boundary + "..HEAD"])
        if r.returncode == 0:
            commits = [c.strip() for c in r.stdout.splitlines() if c.strip()]
    else:
        r = capture(["git", "log", "--format=%H"])
        if r.returncode == 0:
            commits = [c.strip() for c in r.stdout.splitlines() if c.strip()]
    # Newest first, and stop at the first work commit found. Git log order
    # already runs newest to oldest, so that commit is the latest uncaptured
    # one, which is all the failure message needs. Scanning stops there
    # instead of diff-treeing every commit since the boundary on each run.
    # -m keeps merge commits honest: without it a merge diff-trees empty and
    # its work files would never read as uncaptured. Tradeoff, stated
    # plainly: a stale branch merge whose files already landed elsewhere
    # still fails loud here -- fail-loud beats fail-silent, and one handoff
    # note close recovers the round.
    latest = ""
    for c in commits:
        d = capture(["git", "diff-tree", "--no-commit-id", "--name-only", "-r", "-m", "--root", c])
        if d.returncode != 0:
            continue
        for p in (p.strip() for p in d.stdout.splitlines() if p.strip()):
            if not is_nonwork(p):
                latest = c
                break
        if latest:
            break
    if not latest:
        print("  ok    round captured: every work commit has a later handoff capture")
        return 0
    s = capture(["git", "log", "-1", "--format=%s", latest])
    subject = s.stdout.strip() if s.returncode == 0 else latest
    print("error: round captured: uncaptured work commit(s) with no later handoff capture")
    print("error: latest uncaptured commit: " + subject)
    print("error: remedy: close the round with scripts/harness wrap-up --note-file harness/handoffs/<ts>.md so work, export and note land in one commit")
    return 1


def main(argv):
    if len(argv) != 2 or argv[1] != "check":
        print("usage: round-captured.py check", file=sys.stderr)
        return 2
    root = os.environ.get("HARNESS_PROJECT") or os.path.dirname(
        os.path.dirname(os.path.abspath(__file__)))
    os.chdir(root)
    return check()


if __name__ == "__main__":
    sys.exit(main(sys.argv))
