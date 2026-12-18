#!/usr/bin/env python3
"""The harness dashboard: what the development system is doing, as a live picture.

    scripts/harness dashboard            # start it in the background if nothing is serving
    scripts/harness dashboard up          # the same thing, spelled the way the hooks call it
    scripts/harness dashboard serve      # stay in the foreground instead (ctrl-c to stop)
    scripts/harness dashboard snapshot   # just write dashboard/state.json
    scripts/harness dashboard shot [png] [state ...]  # photograph it, for the design review pass
    scripts/harness dashboard --port N   # serve somewhere else

Backgrounding is the default because of who runs this: a hook at the end of a
turn, or an agent that has other work to get to. A foreground server there is a
terminal nobody gets back. `serve` is the one that blocks, and it is also what
the background form re-runs as its own detached child.

State is rebuilt from bd and git by a thread of its own, and a request is only
ever handed the snapshot that thread last finished — so the page is live (claim a
bead in one terminal and the diagram moves) and every poll after the first is
answered at once, however long bd takes. Only the first waits, for the first
build. Building state on the request instead is what made the server fall behind
its own polling. The snapshot form exists for the Stop hook, which leaves
a readable file behind even when nothing is serving.
"""

import datetime
import hashlib
import http.server
import json
import os
import re
import shutil
import signal
import struct
import zlib
from collections import Counter
import socket
import subprocess
import sys
import threading
import time
import tomllib
from pathlib import Path
import urllib.request
from urllib.parse import parse_qs, unquote, urlparse


def _project_root():
    """The checkout this server describes: $HARNESS_PROJECT when dispatched
    through the shared checkout, else the enclosing git toplevel, else the
    working directory, which is where the hooks and the background child
    start from. The git probe runs from this file's own directory, which only
    equals the checkout when installed where it was developed."""
    project = os.environ.get("HARNESS_PROJECT")
    if project:
        return Path(project)
    try:
        r = subprocess.run(["git", "rev-parse", "--show-toplevel"],
                           capture_output=True, text=True, timeout=10,
                           cwd=Path(__file__).resolve().parent)
        top = (r.stdout or "").strip()
        if r.returncode == 0 and top:
            return Path(top)
    except Exception:
        pass
    return Path.cwd()


ROOT = _project_root()
# The shared checkout and sibling resolution live in harness_paths.py, loaded
# off this file's own dir so this module also imports by path. Fallbacks are
# this script's own: the git-probed project root above, and its own dir for
# the harness side.
sys.path.insert(0, str(Path(__file__).resolve().parent))
# Module-qualified: this file defines its own resolve(pattern) further down.
import harness_paths
ROOT, HARNESS, harness_script = harness_paths.resolve(
    ROOT, Path(__file__).resolve().parent.parent)

# The checkout this board was started in, frozen before any switch re-points
# ROOT. Runtime state the board writes (state.json, the launch entry, shot
# fixtures) lives here — never in HARNESS (which is template/ when dispatched)
# and never in a viewed project, which must gain no files.
BOARD_ROOT = ROOT


# The source this process loaded, stamped at import: content digests of this
# file and the harness_paths beside it. The page is read from disk on every
# load, so it can show buttons the running code cannot serve — state() reports
# stale when the files on disk now differ. Re-digested only when mtime/size
# changed; an unreadable file mid-save is not stale, ask again next build.
# Never restarts on its own.
_SOURCE_FILES = [Path(__file__).resolve(),
                 Path(__file__).resolve().parent / "harness_paths.py"]
_source_cache = {"stamps": None, "digest": None}


def _source_stamps():
    try:
        return tuple((str(p), p.stat().st_mtime, p.stat().st_size)
                     for p in _SOURCE_FILES)
    except OSError:
        return None


def _digest_sources():
    stamps = _source_stamps()
    if stamps is None:
        return None
    if stamps == _source_cache["stamps"] and _source_cache["digest"] is not None:
        return _source_cache["digest"]
    try:
        h = hashlib.sha256()
        for p in _SOURCE_FILES:
            h.update(Path(p).read_bytes())
            h.update(b"\0")
    except OSError:
        return None
    _source_cache["stamps"] = stamps
    _source_cache["digest"] = h.hexdigest()
    return _source_cache["digest"]


_SOURCE_DIGEST = _digest_sources()


def server_stale():
    """Whether the source on disk differs from what this process loaded."""
    current = _digest_sources()
    if current is None or _SOURCE_DIGEST is None:
        return False
    return current != _SOURCE_DIGEST


def _bd_prefix():
    """The ledger's bead prefix, asked of the ledger itself at runtime — the
    installer used to bake it into this file, which made every copy differ and
    un-updatable. The ledger is the one source of truth for it.

    Read off `bd list`, never `bd config get` or `bd info`: both auto-import a
    stale .beads/issues.jsonl when the ledger looks stale to them, resurrecting
    deleted beads (har-67c). `bd list` never imports."""
    try:
        r = subprocess.run(["bd", "list", "--json", "--all"],
                           capture_output=True, text=True, timeout=10, cwd=ROOT)
        ids = json.loads(r.stdout or "[]")
        got = str((ids[0].get("id", "") if ids else "").split("-", 1)[0]) if ids else ""
        if r.returncode == 0 and re.fullmatch(r"[a-z0-9]{1,10}", got):
            return got
    except Exception:
        pass
    # No ledger to ask, or an answer with nothing usable in it: derive from the
    # directory name the same way `harness add` does, so the worst case still
    # validates this project's own beads.
    short = re.sub(r"[^a-z0-9]", "", ROOT.name.lower()).lstrip("0123456789")[:3]
    return short or "bd"


_prefix = None


def prefix():
    global _prefix
    if _prefix is None:
        _prefix = _bd_prefix()
    return _prefix


def bead_re():
    return re.compile(rf"^{re.escape(prefix())}-[a-z0-9]+(?:\.\d+)?$")
# The first checkout to start gets 7391; a second one running this same harness
# steps to the next free port rather than colliding. See free_port().
PORT = 7391

# Rough but honest: ~4 characters per token is close enough to compare a 200-line
# always-loaded file against a 6000-character session hook, which is the only
# question this number is asked to answer.
def tokens(text):
    return round(len(text) / 4)


def run(*args, **kw):
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=25, cwd=ROOT, **kw)
        return r.stdout.strip()
    except Exception:
        return ""


def run_unstripped(*args, **kw):
    """Like `run`, but for output whose first character is meaningful — porcelain
    status uses a leading space to mean "empty column", and `.strip()` eats it,
    shifting every field after it by one."""
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=25, cwd=ROOT, **kw)
        return r.stdout
    except Exception:
        return ""


def bd_json(*args):
    out = run("bd", *args, "--json")
    try:
        return json.loads(out) if out else []
    except json.JSONDecodeError:
        return []


def git_state():
    dirty = [l for l in run("git", "status", "--porcelain").splitlines() if l.strip()]
    # One `git log` for both the last commit and today's count: the newest entry
    # is the first line, and the rest are what "today" means. Two invocations
    # here cost as much as the whole rest of the build, and the refresher pays
    # them on every cycle.
    since = time.strftime("%Y-%m-%dT00:00:00")
    today = run("git", "log", "--since", since, "--format=%h\x1f%s\x1f%cr")
    lines = [l for l in today.splitlines() if l.strip()]
    if lines:
        sha, subject, when = (lines[0].split("\x1f") + ["", "", ""])[:3]
    else:
        # Nothing today, so the last commit is older than the window and needs
        # its own read.
        log = run("git", "log", "-1", "--format=%h\x1f%s\x1f%cr")
        sha, subject, when = (log.split("\x1f") + ["", "", ""])[:3]

    # Landed locally but not shared yet. A bead named in one of these commits is
    # done in the working copy and invisible to anywhere else, which is its own
    # state worth seeing.
    upstream = run("git", "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}")
    branch = run("git", "rev-parse", "--abbrev-ref", "HEAD")
    unpushed, mentioned = [], {}
    if upstream:
        raw = run("git", "log", f"{upstream}..HEAD", "--format=%h\x1f%s\x1f%b\x1f%ct\x1e")
        for entry in [e for e in raw.split("\x1e") if e.strip()]:
            parts = entry.strip().split("\x1f")
            unpushed.append({"sha": parts[0], "subject": parts[1] if len(parts) > 1 else "",
                             "at": float(parts[3]) if len(parts) > 3 and parts[3] else 0})
            # A bead can be spread over several commits; the lane shows the
            # bead once and says how many carry it.
            for bead in set(re.findall(rf"\b{re.escape(prefix())}-[a-z0-9]+(?:\.\d+)?\b", entry)):
                seen = mentioned.setdefault(bead, {"commits": 0, "at": 0, "list": []})
                seen["commits"] += 1
                seen["at"] = max(seen["at"], unpushed[-1]["at"])
                seen["list"].append({"sha": unpushed[-1]["sha"],
                                     "subject": unpushed[-1]["subject"]})

    return {
        "branch": branch,
        "upstream": upstream,
        "dirty": len(dirty),
        "commits_today": len(lines),
        "last": {"sha": sha, "subject": subject, "when": when},
        "unpushed": unpushed,
        "unpushed_beads": sorted(mentioned),
        # Per bead: how many unpushed commits carry it, and when the most
        # recent one landed, so the board can say whether the gate has run since.
        "bead_commits": mentioned,
    }


def worktree_state():
    """Every path git status has an opinion about, one row each — a file with
    both a staged and an unstaged edit is still one row, staged winning, since
    that's the version a commit right now would actually take. `-z` sides steps
    quoting: paths never need unescaping, and a rename's line carries its old
    path as a second NUL-terminated field, kept here since undoing a rename
    means restoring THAT path, not the new one."""
    out = run_unstripped("git", "status", "--porcelain=v1", "-z")
    if not out:
        return []
    parts = out.split("\x00")
    entries = []
    i = 0
    while i < len(parts):
        entry = parts[i]
        i += 1
        if not entry:
            continue
        xy, path = entry[:2], entry[3:]
        old_path = None
        if xy[0] in ("R", "C"):
            old_path = parts[i]
            i += 1
        untracked = xy == "??"
        staged = xy[0] not in (" ", "?")
        entries.append({
            "path": path,
            "staged": staged,
            "untracked": untracked,
            "status": xy[0] if staged else xy[1],
            "old_path": old_path,
        })
    # Staged first, then unstaged — within each, alphabetical.
    entries.sort(key=lambda e: (0 if e["staged"] else 1, e["path"]))
    return entries


def worktree_paths():
    return {e["path"] for e in worktree_state()}


def is_probably_text(path):
    try:
        with open(ROOT / path, "rb") as f:
            return b"\x00" not in f.read(8000)
    except OSError:
        return False


def diff_new_file(path):
    # -a, but only for files that pass their own NUL-byte sniff: git's binary
    # check on a /dev/null comparison has nothing on the "old" side to sniff
    # and misfires, calling every untracked file binary. A file that's
    # actually binary keeps getting reported as one.
    args = ["git", "diff", "--no-color", "--no-index"]
    if is_probably_text(path):
        args.append("-a")
    return run(*args, "--", "/dev/null", path)


def untracked_diff(path):
    """The diff for a path git status calls untracked. Usually one file, diffed
    whole against nothing — but git collapses an entirely-new directory that
    has no tracked sibling into a single `?? dir/` row, and diffing a directory
    against /dev/null just errors, so that case is unrolled into one diff per
    file inside instead (skipping anything .gitignore already excludes)."""
    if not (ROOT / path).is_dir():
        return diff_new_file(path)
    listed = run("git", "ls-files", "--others", "--exclude-standard", "-z", "--", path)
    return "\n".join(diff_new_file(p) for p in listed.split("\x00") if p)


def diff_for(path):
    """The unified diff for one row, exactly as its checkbox would commit it:
    the staged version if it has one, otherwise the working-tree edit, otherwise
    (untracked) the whole file diffed against nothing."""
    entries = {e["path"]: e for e in worktree_state()}
    e = entries.get(path)
    if not e:
        return None
    if e["untracked"]:
        text = untracked_diff(path)
    elif e["staged"]:
        text = run("git", "diff", "--cached", "--no-color", "--", path)
    else:
        text = run("git", "diff", "--no-color", "--", path)
    return {"path": path, "staged": e["staged"], "diff": text}


def revert_file(path):
    """Put one row back to HEAD, in the index and the working tree both — the
    row doesn't distinguish staged from unstaged damage, so undoing it doesn't
    either. A file that only exists because it's new has no HEAD to restore to,
    so it's unstaged and then removed rather than "restored". A rename is the
    same case twice over: the new name has no HEAD to restore to either, and
    HEAD's content lives under the old name this row's own path doesn't name."""
    entries = {e["path"]: e for e in worktree_state()}
    e = entries.get(path)
    if not e:
        return False
    if e["untracked"]:
        run("git", "clean", "-f", "--", path)
    elif e["old_path"]:
        run("git", "restore", "--staged", "--worktree", "--source=HEAD", "--", e["old_path"])
        run("git", "restore", "--staged", "--", path)
        run("git", "clean", "-f", "--", path)
    elif e["status"] == "A":
        run("git", "restore", "--staged", "--", path)
        run("git", "clean", "-f", "--", path)
    else:
        run("git", "restore", "--staged", "--worktree", "--source=HEAD", "--", path)
    return True


def ledger_state():
    # Neither is claimable: backlog is work deliberately not being done next,
    # and a needs-human bead is one a session already declined to guess at.
    # Both stay out of ready for the same reason they stay out of the brief.
    #
    # `available` is the absence half of this state: no `bd` on PATH means no
    # ledger lanes, not empty ones. The bd reads below already degrade to
    # empty output on their own (run/bd_json swallow failures), so this flag
    # is what tells the page the difference between "nothing to do" and
    # "nothing to ask" — the panels vanish on the former, never on a traceback.
    available = shutil.which("bd") is not None
    #
    # One engine spin, not three: `bd list --all` already carries the labels,
    # dependencies, parents and sparse flags ready-ness and staleness judge
    # on, so both derive from its payload. Each derivation declines exotic
    # graphs by returning None, and the old spawn answers those instead —
    # a second Dolt engine is cheaper than a confident wrong board.
    all_issues = bd_json("list", "--all", "--limit", "0")
    ready_ids = derive_ready_ids(all_issues)
    if ready_ids is None:
        ready = bd_json("ready", "--exclude-label", "backlog",
                        "--exclude-label", "needs-human")
        ready_ids = {i["id"] for i in ready}
    # The board's backlog strip reads the same inheritance the ready
    # derivation does (see _grow_down): a child of shelved work renders
    # under backlog, not as a card of its own.
    # Seeds stay open-only: a closed bead is finished work, not shelved work,
    # and the strip is no place for history — and closed beads never render
    # as backlog, seed or inherited child alike.
    parents = {i["id"]: _parent_ids(i) for i in all_issues}
    by_status = {i["id"]: i.get("status", "open") for i in all_issues}
    backlog_ids = {bid for bid in _grow_down(
        parents,
        {i["id"] for i in all_issues
         if i.get("status") == "open" and
         ("backlog" in (i.get("labels") or []) or
          "needs-human" in (i.get("labels") or []))})
        if by_status.get(bid) != "closed"}
    # The bd-ready fallback above answers own labels only; without this one
    # id could be both ready and backlog and the count would drift from the
    # board. Harmless on the derived path, where shelved never made ready.
    # Kept on the full inheritance brief.sh uses (seeds of every status, as
    # `bd ready` itself only ever checked own labels), not the open-only
    # strip above — an open child of a closed shelf is still not next work.
    ready_ids -= _grow_down(
        parents,
        {i["id"] for i in all_issues
         if "backlog" in (i.get("labels") or []) or
         "needs-human" in (i.get("labels") or [])})
    issues = []
    counts = {"open": 0, "ready": len(ready_ids), "in_progress": 0, "closed": 0, "blocked": 0}

    def blockers(issue):
        """The ids this issue waits on. Belonging to an epic is not being blocked
        by it — the parent arrives in `dependencies` alongside real blockers, and
        drawn as one kind of edge it turns the graph into a hairball where every
        child looks stuck."""
        out = []
        for d in issue.get("dependencies") or []:
            got = _dep_target(d)
            if got and got not in _parent_ids(issue):
                out.append(got)
        return out

    # One call, not four. `bd list --all` returns closed alongside everything
    # else and carries labels, description, design and notes inline — which is
    # also what retired the separate `--label review` query, and now the
    # `bd ready` and `bd stale` ones too. Each bd invocation
    # spins up an embedded Dolt engine, and that cost is what once made the
    # server fall behind its own polling.
    # --limit 0, because bd's default is 50 and the board silently losing beads
    # past that would look like work disappearing rather than a truncated query.
    for i in all_issues:
        status = i.get("status", "open")
        counts[status] = counts.get(status, 0) + 1
        parents = sorted(_parent_ids(i))
        parent = i.get("parent") or next(iter(parents), "")
        labels = i.get("labels") or []
        issues.append({
            "id": i["id"],
            "title": i["title"],
            "status": status,
            "ready": i["id"] in ready_ids,
            # Being under review is a stage work passes through, and beads carry
            # it as a label — `bd label add <id> review` puts a card in that
            # lane, removing it takes it out. Nothing else in bd models a
            # review, and inventing a status would mean teaching every other
            # command about it.
            "in_review": "review" in labels,
            "backlog": i["id"] in backlog_ids,
            "labels": labels,
            "priority": i.get("priority", 2),
            "type": i.get("issue_type", "task"),
            "parent": parent,
            "parents": parents,
            "updated_at": i.get("updated_at", ""),
            "created_at": i.get("created_at", ""),
            "deps": blockers(i),
            # The detail pane reads these; capped because the page re-fetches
            # the whole state every few seconds and a long design note would be
            # paid for on every poll.
            "description": (i.get("description") or "")[:1200],
            "design": (i.get("design") or "")[:1200],
            "notes": (i.get("notes") or "")[:1200],
            "close_reason": (i.get("close_reason") or "")[:600],
            "owner": i.get("owner") or "",
        })
    # A bead with children stands for them on the board: six cards that are all
    # one piece of work read as six pieces of work. The children travel with the
    # parent instead, and the detail pane is where they're legible.
    by_id = {i["id"]: i for i in issues}
    for i in issues:
        i["children"] = []
    for i in issues:
        for parent_id in i["parents"]:
            parent = by_id.get(parent_id)
            if parent:
                parent["children"].append(i["id"])

    # Yegge's Beadle watches for work that's simply stuck or dropped. With one
    # person there's no agent to nudge, so the number just has to be visible.
    # It is a count over a fortnight and cannot change between two builds a few
    # seconds apart, so it does not deserve a `bd` spawn on every one.
    #
    # The quick-add row suggests labels while typing. The page could derive them
    # from the issues it already has, but a ledger whose labels all sit on
    # closed beads would then suggest nothing — so the full set rides along.
    # Computed before the closed-bead trim below, which is what would hide them.
    all_labels = sorted({l for i in issues for l in (i.get("labels") or [])})
    return {"counts": counts, "issues": issues, "stale": cached_stale(all_issues),
            "all_labels": all_labels, "available": available}


# Dependency types that never block. Proved inert against bd 1.1.2 on scratch
# ledgers, and excluded from the blocking predicate bd itself promises not
# to widen (issueops/blockedstate.go: only blocks/conditional-blocks edges,
# parent-child inheritance and waits-for gates block). Anything unlisted
# here makes the derivation decline rather than guess.
INERT_DEP_TYPES = frozenset({
    "parent-child", "related", "tracks", "supersedes", "validates",
    "caused-by", "discovered-from", "relates-to", "until",
})

# Issue types `bd ready` never returns: workflow machinery (gate, molecule),
# its review/rig plumbing (merge-request, rig), and the infra beads
# `bd list --include-infra` names (agent, role, message). Read off the
# ready-work WHERE clause (internal/storage/sqlbuild/ready.go).
READY_EXCLUDE_TYPES = frozenset({
    "merge-request", "gate", "molecule", "rig", "agent", "role", "message",
})

# The labels ledger_state keeps out of ready, the same pair the `bd ready`
# fallback is spawned with.
READY_EXCLUDE_LABELS = frozenset({"backlog", "needs-human"})

# Stored statuses bd 1.x uses. Anything else is a custom status, which `bd
# ready` may treat as ready-eligible — derivation cannot judge it, so it
# does not try.
READY_KNOWN_STATUSES = frozenset({"open", "in_progress", "closed", "blocked", "deferred"})

# `bd ready` answers at most 100 rows and `bd stale` 50 unless told
# otherwise; past that a derived set and a spawned one stop agreeing, so
# the derivation declines and the spawn answers.
READY_LIMIT = 100
STALE_LIMIT = 50

# Days of silence before the board calls a bead stale. Kept beside the
# derivation so it cannot drift from the `bd stale --days` fallback.
STALE_DAYS = 14


def _bd_time(value):
    """Epoch seconds for a bd timestamp, or None when it cannot be read. bd
    writes RFC 3339 (`...Z`) through the CLI and bare SQL
    (`YYYY-MM-DD HH:MM:SS`, always UTC) through the back door."""
    if not value:
        return None
    try:
        dt = datetime.datetime.fromisoformat(str(value).strip())
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.timestamp()


def _dep_target(dep):
    if isinstance(dep, dict):
        return dep.get("depends_on_id") or dep.get("id") or ""
    return dep or ""


def _parent_ids(issue):
    """Who this bead hangs under. The parent column and the parent-child
    edges agree in practice; either alone would miss a half-written row."""
    out = set()
    if issue.get("parent"):
        out.add(issue["parent"])
    for d in issue.get("dependencies") or []:
        if isinstance(d, dict) and d.get("type") == "parent-child":
            target = _dep_target(d)
            if target:
                out.add(target)
    return out


def _grow_down(parents, seeds):
    """Everything hung under a seed, seeds included. Backlog and needs-human
    travel down the parent chain — a child of shelved work is shelved work,
    whatever its own labels say. Both the blocked and the shelved sets in
    derive_ready_ids propagate through this helper."""
    got = set(seeds)
    grown = True
    while grown:
        grown = False
        for bead, bead_parents in parents.items():
            if bead not in got and bead_parents & got:
                got.add(bead)
                grown = True
    return got


def derive_ready_ids(all_issues):
    """Ready ids from one `bd list --all` payload, or None when it holds
    something only `bd ready` can judge. Mirrors the ready-work WHERE clause
    and the blocking predicate behind it: bd derives is_blocked per mutation
    and never ships it in list JSON, so it is recomputed here from the edges
    — a blocks-edge onto a live target, inherited down the hierarchy.
    Verified against bd 1.1.2 on scratch ledgers, exotic corners included
    (related/until/deferred/pinned/ephemeral/parent-child)."""
    by_id = {i["id"]: i for i in all_issues}
    now = time.time()
    deferred = set()
    for i in all_issues:
        if i.get("status") not in READY_KNOWN_STATUSES:
            return None
        due = i.get("defer_until")
        if due:
            at = _bd_time(due)
            if at is None:
                return None
            if at > now:
                deferred.add(i["id"])
    blocked = set()
    for i in all_issues:
        for d in i.get("dependencies") or []:
            dtype = d.get("type") if isinstance(d, dict) else "blocks"
            if dtype in INERT_DEP_TYPES:
                continue
            if dtype != "blocks":
                # conditional-blocks, waits-for and whatever comes next block
                # on terms this payload cannot see.
                return None
            target = _dep_target(d)
            if not target or target not in by_id:
                # external: refs and dangling edges resolve inside bd.
                return None
            seen = by_id[target]
            if seen.get("status") not in READY_KNOWN_STATUSES:
                return None
            if seen.get("status") == "closed" or seen.get("pinned"):
                continue
            blocked.add(i["id"])
            break
    parents = {i["id"]: _parent_ids(i) for i in all_issues}
    blocked = _grow_down(parents, blocked)
    # Backlog and needs-human travel down the parent chain: har-whx.5 read
    # ready under backlog har-whx because only own labels were checked.
    shelved = _grow_down(parents, {i["id"] for i in all_issues
                                   if READY_EXCLUDE_LABELS & set(i.get("labels") or [])})
    ready = set()
    for i in all_issues:
        if i.get("status") != "open":
            continue
        if i.get("pinned") or i.get("ephemeral"):
            continue
        if i["id"] in deferred or parents[i["id"]] & deferred:
            continue
        if i.get("issue_type") in READY_EXCLUDE_TYPES:
            continue
        if i["id"] in shelved:
            continue
        if i["id"] in blocked:
            continue
        ready.add(i["id"])
    if len(ready) > READY_LIMIT:
        return None
    return ready


def derive_stale_count(all_issues):
    """What `bd stale --days STALE_DAYS` would count, or None when the payload cannot
    say. bd's stale scope is open plus in_progress older than the cutoff,
    minus ephemeral rows. bd 1.1.2 has no leases table, so there is no
    heartbeat clause to mirror — if a later bd stales around heartbeats,
    this is where that divergence would show."""
    cutoff = time.time() - STALE_DAYS * 86400
    n = 0
    for i in all_issues:
        if i.get("status") not in ("open", "in_progress"):
            continue
        if i.get("ephemeral"):
            continue
        at = _bd_time(i.get("updated_at"))
        if at is None:
            return None
        if at < cutoff:
            n += 1
    if n >= STALE_LIMIT:
        return None
    return n


# How long a stale count is reused before another `bd stale` is spawned.
STALE_TTL = 300.0
_stale = {"n": 0, "at": 0.0}


def cached_stale(all_issues):
    if time.time() - _stale["at"] > STALE_TTL:
        # Counted off the listing already in hand; the spawn survives only
        # for graphs the derivation declines to judge.
        n = derive_stale_count(all_issues)
        _stale["n"] = n if n is not None else len(bd_json("stale", "--days", str(STALE_DAYS)))
        _stale["at"] = time.time()
    return _stale["n"]


# Your build tool's success/failure line lives in dashboard.toml, beside the run
# table — [verdict] pattern, e.g. '\*\* (?:BUILD|TEST) (SUCCEED|FAIL)[A-Z]* \*\*'
# for xcodebuild. Missing means r"(?!)", a pattern that matches nothing, and the
# error-line fallback in log_ok is what runs then. It lives in the toml rather
# than here so this file stays byte-identical everywhere: per-project answers
# belong in project-owned files, never in shipped ones.
DEFAULT_VERDICT = r"(?!)"

# The dashboard.toml [theme] table maps a CSS variable name to its value, and
# the page applies each pair as an inline custom property. Empty until a
# project sets one — no theme section means no overrides.
DEFAULT_THEME = {}
_THEME_NAME = re.compile(r"^--[a-z0-9-]+$")

# The [board] table hides and reorders the page's own sections. The valid keys
# are enumerated once, here, from what dashboard/index.html actually renders:
# the board lanes (ready/blocked/in_progress/review/staging/worktree/done),
# the backlog strip, the harness diagram, the context-budget block, the gate
# strip, and the peer tabs. Anything off this list is a ValueError.
BOARD_SECTIONS = frozenset({
    "ready", "blocked", "in_progress", "review", "staging", "worktree",
    "done", "backlog", "harness", "budget", "gate", "peers",
})

# The [assets] table names project-owned CSS/JS served beside the page. Every
# entry is a project-relative path that must sit under dashboard-assets/, a
# top-level directory the dashboard updater never scans, so custom files
# survive updates. Served as static bytes with fixed content-types, never
# executed server-side. The state carries them stripped to their path inside
# that directory, which is also the /assets/ URL that serves them.
ASSETS_PREFIX = "dashboard-assets/"
# What one served asset may weigh. Past it the request 404s rather than
# handing a multi-megabyte bundle to every poll.
ASSET_MAX_BYTES = 200 * 1024


def ago_for(at):
    """How long ago, in the board's words. Empty for something that never ran."""
    if not at:
        return ""
    mins = int((time.time() - at) / 60)
    return "just now" if mins < 1 else (f"{mins}m ago" if mins < 90 else f"{mins // 60}h ago")


# Reading the gate's logs is the expensive half of `verify_state` — tens of
# thousands of lines — and they change only when the gate runs, which is not
# every few seconds. Keyed on what every log's mtime and size add up to, so a
# finished run invalidates it and a quiet minute costs no reads at all.
#
# Only what is *derived from the logs* may live here. `unverified` is a live
# `git log` against the working copy and goes out of date the moment a commit
# lands, with the logs untouched — caching it alongside these froze the one
# number on the board whose whole job is to notice work the gate hasn't seen.
_verify = {"key": None, "read": None}


def log_ok(text):
    """The text fallback for a step with no status file beside its log. A build
    tool's own verdict wins where it prints one. Counting "error:" lines does
    not work on its own: a passing test run logs dozens from the app's output,
    and reading those as failures marks a green suite red. Set your toolchain's
    verdict line as [verdict] pattern in dashboard.toml. Empty still fails: a
    step that never ran must not read green."""
    verdict = re.findall(verdict_pattern(), text)
    if verdict:
        return verdict[-1].upper() in ("SUCCEEDED", "PASSED", "OK")
    return bool(text.strip()) and not re.search(r"\berror:", text)


def read_logs(logs):
    """What the gate's own logs say: its steps, when they were written, the test
    line, and the verdict over all of them."""
    steps, newest = [], 0
    # A "*.log.status" sibling never matches "*.log", so no filtering needed.
    for log in sorted(logs.glob("*.log")):
        text = log.read_text(errors="ignore")
        # The gate records each step's exit status beside its log, which is
        # ground truth — a passing step usually logs nothing, and no text
        # pattern can tell that apart from a step that never ran.
        status_file = log.with_name(log.name + ".status")
        if status_file.is_file():
            try:
                ok = int(status_file.read_text(errors="ignore").strip()) == 0
            except ValueError:
                ok = log_ok(text)
        else:
            ok = log_ok(text)
        steps.append({"name": log.stem.replace("-", " "), "ok": ok})
        newest = max(newest, log.stat().st_mtime)

    tests = ""
    unit = logs / "unit-tests.log"
    if unit.exists():
        m = re.findall(r"Executed (\d+) tests?, with (\d+) failures?", unit.read_text(errors="ignore"))
        if m:
            tests = f"{m[-1][0]} tests, {m[-1][1]} failing"

    status = "passed" if steps and all(s["ok"] for s in steps) else ("failed" if steps else "never run")
    return steps, newest, tests, status


def verify_state():
    """Read the last gate run off its logs rather than running it — the dashboard
    reports on the system, it doesn't drive it."""
    logs = Path(f"/tmp/{prefix()}-verify")
    if not logs.is_dir():
        return {"status": "never run", "when": "", "tests": "", "steps": [],
                "unverified": 0, "took": "", "at": 0}

    key = tuple(sorted((f.name, f.stat().st_mtime, f.stat().st_size)
                       for f in list(logs.glob("*.log")) + list(logs.glob("*.log.status"))))
    if _verify["key"] == key:
        steps, newest, tests, status = _verify["read"]
    else:
        steps, newest, tests, status = read_logs(logs)
        _verify["key"], _verify["read"] = key, (steps, newest, tests, status)

    # What's landed since the gate last ran. Yegge watches commit rate against
    # build time because that gap is where unproven code accumulates; the same
    # gap on one machine is just "how much of this has nobody checked".
    # Named, not just counted: a commit can land after the gate without naming
    # any bead, so the number here and the cards in the commit lane measure
    # different things. Listing them is what stops that reading as a bug.
    unverified = []
    if newest:
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(newest))
        log = run("git", "log", "--since", stamp, "--format=%h\x1f%s")
        for line in log.splitlines():
            if line.strip():
                sha, _, subject = line.partition("\x1f")
                unverified.append({"sha": sha, "subject": subject})

    took = ""
    marker = logs / "elapsed"
    if marker.exists() and abs(marker.stat().st_mtime - newest) < 120:
        secs = marker.read_text(errors="ignore").strip()
        if secs.isdigit():
            took = f"{int(secs)}s" if int(secs) < 90 else f"{int(secs) // 60}m {int(secs) % 60}s"

    return {"status": status, "when": ago_for(newest), "tests": tests, "steps": steps,
            "unverified": unverified, "took": took, "at": newest}


def frontmatter(text):
    m = re.match(r"^---\n(.*?)\n---\n(.*)$", text, re.S)
    if not m:
        return {}, text
    meta = {}
    for line in m.group(1).splitlines():
        if ":" in line and not line.startswith(" "):
            k, v = line.split(":", 1)
            meta[k.strip()] = v.strip()
    return meta, m.group(2)


# Parsed skill and agent files, keyed by path and invalidated on mtime. These
# change when someone edits a skill, which is not something that happens between
# two builds seconds apart — and re-reading and re-tokenising every one of them
# on every cycle was pure disk traffic.
_catalog = {}


def parsed(f):
    """`frontmatter` for a file, re-reading only when it has actually changed."""
    try:
        stamp = f.stat().st_mtime
    except OSError:
        return {}, ""
    hit = _catalog.get(f)
    if hit and hit[0] == stamp:
        return hit[1]
    got = frontmatter(f.read_text(errors="ignore"))
    _catalog[f] = (stamp, got)
    return got


def catalog():
    """Skills and agents, with what each costs when idle versus when used. This
    is the whole argument for progressive disclosure, made visible."""
    skills, agents = [], []
    for f in sorted((ROOT / ".claude/skills").glob("*/SKILL.md")):
        meta, body = parsed(f)
        skills.append({
            "name": meta.get("name", f.parent.name),
            "description": meta.get("description", ""),
            "idle": tokens(meta.get("description", "")),
            "loaded": tokens(body),
        })
    for f in sorted((ROOT / ".claude/agents").glob("*.md")):
        meta, body = parsed(f)
        agents.append({
            "name": meta.get("name", f.stem),
            "model": meta.get("model", "inherit"),
            "description": meta.get("description", ""),
            "loaded": tokens(body),
        })
    return skills, agents


# Claude Code keeps auto-memory outside the repo, under a directory named for
# the project path with the separators flattened. Derived rather than written
# down so it follows the checkout instead of pinning one machine's home.
MEMORY_DIR = Path.home() / ".claude/projects" / str(ROOT).replace("/", "-") / "memory"

# The harness as it actually runs, in the order a session meets it: what wakes
# an agent, where its work lives, what it can reach for, what has to pass before
# anything lands, and what keeps the whole thing honest afterwards.
#
# `origin` is the load-bearing column. Claude Code supplies the slots — hooks,
# skills, subagents, auto-memory — and everything marked "harness" is what got
# built into them. Reading down that column is how you tell which half of the
# system is yours to change.
#
# Paths are globbed against disk, so a piece that's deleted stops being drawn
# rather than lingering in a diagram that lies, and a skill added tomorrow
# appears without anyone editing this table.
SYSTEM = [
    ("wake", "what an agent knows before its first tool call", [
        (".claude/settings.json", "claude", "SessionStart and Stop hooks"),
        ("scripts/brief.sh", "harness", "the session brief, in place of bd prime"),
        ("harness/seat.md", "harness", "the role a session occupies"),
        ("harness/laurels.jsonl", "harness", "praise, replayed one at a time"),
        # Only the newest: the brief reads one, and a lane of every note this
        # project ever wrote would bury the pieces that actually run.
        ("harness/handoffs/*.md", "harness", "the last session's closing note", 1),
        ("CLAUDE.md", "claude", "project instructions, always loaded"),
        (str(MEMORY_DIR / "MEMORY.md"), "claude", "auto-memory index, loaded every session"),
    ]),
    # Split from wake on purpose, and not only because twenty cards would swamp
    # that stage: the index is what loads at wake, and these are what the index
    # lets a session go and find later. Drawing them together would say the whole
    # store is paid for every session, which is the cost this design avoids.
    ("remember", "one fact per file, fetched when it turns out to matter", [
        (str(MEMORY_DIR / "*.md"), "claude", "a memory: what was true when it was written"),
    ]),
    ("ledger", "where work is found and left", [
        # issues.jsonl only exists when the ledger's JSONL export is enabled
        # (bd ships it disabled); it is a readable copy for diffs, never the
        # transport — git carries the ledger as the Dolt ref, pushed by
        # scripts/harness ledger-push. A row for a file that isn't there is simply
        # not drawn (see resolve), so this never sends anyone looking for one.
        (".beads/issues.jsonl", "harness", "the issue graph, as a readable export"),
        (".claude/skills/beads/SKILL.md", "harness", "the bd surface, on demand"),
        (".claude/skills/workflow/SKILL.md", "harness", "how work moves through the system"),
    ]),
    ("reach", "capabilities that cost nothing until invoked", [
        (".claude/skills/*/SKILL.md", "claude", "a skill: description idle, body loaded"),
    ]),
    ("prove", "the gate a change passes before it counts", [
        ("scripts/verify.sh", "harness", "build, tests, and a smoke check, one exit code"),
        # Add your own here: the script that drives the app, the one that
        # packages it. Paths are globbed, so a row for a file that doesn't
        # exist simply isn't drawn.
    ]),
    ("review", "agents that didn't write the code reading it", [
        ("scripts/review.sh", "harness", "bundles the diff into one packet"),
        (".claude/agents/*.md", "claude", "a subagent: own context, its own model"),
    ]),
    ("tend", "keeping the knowledge layer true and small", [
        ("scripts/context.py", "harness", "stale-doc and context-budget guard"),
        (".claude/context.lock", "harness", "hashes of what each doc describes"),
    ]),
]


def resolve(pattern, newest=0):
    """The files one system-table pattern stands for, oldest first. `newest` keeps
    only the last few — a lane of every handoff note ever written would bury
    the pieces that actually run."""
    parts = Path(pattern).parts
    wild = next((n for n, p in enumerate(parts) if "*" in p), None)
    if wild is None:
        path = Path(pattern) if Path(pattern).is_absolute() else ROOT / pattern
        return [path] if path.is_file() else []
    anchor = Path(*parts[:wild]) if Path(pattern).is_absolute() else ROOT / Path(*parts[:wild])
    found = sorted(p for p in anchor.glob(str(Path(*parts[wild:]))) if p.is_file())
    return found[-newest:] if newest else found


def harness():
    """The system diagram's nodes, read off disk.

    Bodies are deliberately absent: this rides the 2.5s poll, and the files
    behind it run to tens of thousands of characters. The page asks for one
    body when a node is opened, which is the only time anyone reads it."""
    stages, index = [], {}
    for name, blurb, members in SYSTEM:
        nodes = []
        for pattern, origin, role, *cap in members:
            for path in resolve(pattern, cap[0] if cap else 0):
                # Live session journals (.live-<id>.md) are scratch, never a
                # closing note: pathlib's glob matches dotfiles, so without
                # this the wake lane's handoffs/*.md would render an unclosed
                # session as the last one.
                if pattern == "harness/handoffs/*.md" and path.name.startswith(".live-"):
                    continue
                rel = str(path.relative_to(ROOT)) if path.is_relative_to(ROOT) else str(path)
                # A broad glob is written after the entries that call specific
                # files out by name, so the stage that names a piece keeps it and
                # the catch-all picks up whatever is left.
                if rel in index:
                    continue
                meta, body = frontmatter(path.read_text(errors="ignore"))
                nodes.append({
                    "id": rel,
                    # A skill's directory names it; SKILL.md three times over doesn't.
                    "name": meta.get("name") or (path.parent.name if path.name == "SKILL.md"
                                                 else path.name),
                    "path": rel,
                    "origin": origin,
                    # A file that describes itself wins over the table's guess.
                    # Not split on the first period: half these descriptions
                    # open with "CLAUDE.md" or "scripts/x.sh" and would be cut
                    # to one word.
                    "role": meta.get("description", "").strip('"').strip() or role,
                    "tokens": tokens(body),
                })
                index[rel] = path
        stages.append({"name": name, "blurb": blurb, "nodes": nodes})
    return stages, index


# The budget runs brief.sh, which runs bd, and that is 1.7s of a 3s state build
# — over half of it — for a number that moves when a doc is edited, not between
# two polls a few seconds apart. On its own slower clock it stops dominating the
# refresh it rides on. Only the refresher thread builds state, so no lock.
_budget = {"at": 0.0, "data": None}
BUDGET_TTL = 60.0


def cached_budget(skills, agents):
    if _budget["data"] is None or time.time() - _budget["at"] > BUDGET_TTL:
        _budget["data"] = budget(skills, agents)
        _budget["at"] = time.time()
    return _budget["data"]


# Vercel deploy status: is production at origin/main yet? Polled from the
# deployments API on its own slower clock — every poll would burn rate limit
# for a number that moves when Vercel finishes something, not between polls.
# The token lives in VERCEL_API_TOKEN (env) or .env.local (gitignored) and
# never leaves the server: the state carries only states, shas, and API
# status text with any credential material scrubbed out. Unlinked checkouts
# carry no `.vercel/project.json` and serve no key at all — no chip, no noise.
_vercel = {"at": 0.0, "head": "", "data": None}
VERCEL_TTL = 60.0
# After a push lands, Vercel needs a minute or three to pick it up and build
# it — asleep on the 60s clock the chip would miss deploying entirely and jump
# from behind to deployed. So origin/main moving arms a hot poll: 10s cadence
# until the deploy for the new head lands or ten minutes pass. This watches
# the ref, not the button, so pushes from a terminal count too.
_vercel_boost = {"until": 0.0}
VERCEL_BOOST_TTL = 10.0
VERCEL_BOOST_WINDOW = 600.0


def vercel_ttl():
    """This poll's refetch cadence: hot while a fresh push is still building."""
    return VERCEL_BOOST_TTL if time.time() < _vercel_boost["until"] else VERCEL_TTL


def vercel_ids():
    """The project and org the link names, or blanks — a missing or torn
    `.vercel/project.json` reads as unlinked, never as an error."""
    try:
        proj = json.loads((ROOT / ".vercel" / "project.json").read_text())
        return proj.get("projectId", ""), proj.get("orgId", "")
    except (OSError, ValueError):
        return "", ""


def vercel_token():
    """The API token from the environment or the gitignored `.env.local`.
    Quoted and `export`-prefixed shapes both read; anything unreadable reads
    as absent. Never logged — only states and scrubbed status cross into state."""
    tok = os.environ.get("VERCEL_API_TOKEN", "").strip()
    if tok:
        return tok
    try:
        with open(ROOT / ".env.local") as f:
            for line in f:
                line = line.strip()
                if line.startswith("export "):
                    line = line[len("export "):].strip()
                key, eq, val = line.partition("=")
                if eq and key.strip() == "VERCEL_API_TOKEN":
                    return val.strip().strip("\"'")
    except (OSError, ValueError):
        pass
    return ""


def vercel_fetch(project_id, org_id, token):
    """The newest deployments for this project, most recent first."""
    # Limit headroom: this sha may sit pages deep among other-branch deploys.
    url = ("https://api.vercel.com/v6/deployments"
           f"?projectId={project_id}&limit=10")
    if org_id:
        url += f"&teamId={org_id}"  # the API calls the org the team
    req = urllib.request.Request(url, headers={"Authorization": "Bearer " + token})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.load(r).get("deployments", [])


def vercel_summarize(deps, head):
    """Match a deployment to origin/main by full sha. Only states and shas
    come back — no secret ever touches this dict."""
    match = next((d for d in deps
                  if (d.get("meta") or {}).get("githubCommitSha") == head), None)
    if match is None:
        return {"status": "behind", "sha": None, "state": None,
                "url": None, "when": None}
    meta, state = match.get("meta") or {}, match.get("state")
    status = ("deployed" if state == "READY"
              else "deploying" if state in ("QUEUED", "INITIALIZING", "BUILDING")
              else "failed")
    created = meta.get("githubCommitCreatedAt") or match.get("createdAt", 0)
    try:
        when = time.strftime("%m-%d %H:%M", time.localtime(int(created) / 1000))
    except (TypeError, ValueError):
        when = None
    return {"status": status, "sha": head[:7], "state": state,
            "url": "https://" + match["url"] if match.get("url") else None,
            "when": when}


def vercel_scrub_error(e):
    """One short line for the chip, with any credential material blanked."""
    text = str(e).splitlines()[0][:120] if str(e) else "fetch failed"
    return re.sub(r"(Bearer\s+)\S+", r"\1…", text)


def vercel_head():
    """origin/main's sha, or "". `--verify`, because a bare rev-parse echoes
    an unresolvable ref onto stdout even while failing — which would read
    here as a sha and burn a fetch for it."""
    try:
        r = subprocess.run(["git", "rev-parse", "--verify", "origin/main"],
                           capture_output=True, text=True, timeout=25, cwd=ROOT)
        return r.stdout.strip() if r.returncode == 0 else ""
    except Exception:
        return ""


def vercel_state(fast=False):
    """This checkout's deploy status, or None when it links nowhere. Token,
    link, upstream, and API failures all read as reasons, never exceptions —
    the state build must not break over a chip."""
    project_id, org_id = vercel_ids()
    if not project_id:
        # A torn link reads as re-link, not silence: the file exists but
        # names no project, so the page can say so. Missing stays None.
        if (ROOT / ".vercel" / "project.json").is_file():
            return {"configured": False, "why": "link"}
        return None
    # The ref is read ahead of the cache so a push arms the hot poll even on
    # a poll that reuses the last fetch.
    head = vercel_head()
    prev = _vercel.get("head")
    _vercel["head"] = head
    if head and prev and head != prev:
        _vercel_boost["until"] = time.time() + VERCEL_BOOST_WINDOW
        _vercel["at"] = 0.0
    # The snapshot form runs cold on the hook path: reuse the last fetch
    # rather than stalling session-end on a live round trip. The serving
    # refresher always fetches, so the board still converges within a minute.
    if fast or time.time() - _vercel["at"] < vercel_ttl():
        return _vercel["data"]
    token = vercel_token()
    if not token:
        data = {"configured": False, "why": "token"}
    elif not head:
        data = {"configured": False, "why": "upstream"}
    else:
        data = {"configured": True, "head": head[:7]}
        try:
            deps = vercel_fetch(project_id, org_id, token)
            # A ragged payload reads as unreachable, never as an exception —
            # a null entry or explicit-null list must not freeze the build.
            data.update(vercel_summarize(deps, head))
        except Exception as e:
            data.update({"status": "unreachable", "error": vercel_scrub_error(e)})
        else:
            if data.get("status") in ("deployed", "failed"):
                _vercel_boost["until"] = 0.0
    _vercel["data"] = data
    _vercel["at"] = time.time()
    return data


def budget(skills, agents):
    claude_md = (ROOT / "CLAUDE.md")
    brief = run("bash", str(harness_script("brief.sh")))
    always = [
        {"name": "CLAUDE.md", "tokens": tokens(claude_md.read_text(errors="ignore")) if claude_md.exists() else 0},
        {"name": "session brief", "tokens": tokens(brief)},
        {"name": "skill descriptions", "tokens": sum(s["idle"] for s in skills)},
    ]
    on_demand = ([{"name": s["name"], "tokens": s["loaded"]} for s in skills]
                 + [{"name": a["name"], "tokens": a["loaded"]} for a in agents])
    return {
        "always": always,
        "always_total": sum(a["tokens"] for a in always),
        "on_demand": sorted(on_demand, key=lambda x: -x["tokens"]),
        # What the stock beads SessionStart hook printed, every session, before
        # it was replaced. The saving is per session and compounds.
        "brief_tokens": tokens(brief),
        "prime_tokens": 1569,
    }


# Which file each node id stands for. Kept beside the state rather than in it,
# because the page never sends a path — it sends an id this table already knows,
# so nothing in a request can name a file the diagram doesn't draw.
_harness_files = {}


def state(fast=False):
    skills, agents = catalog()
    git, verify, ledger = git_state(), verify_state(), ledger_state()
    # Swapped whole, not cleared and refilled: a sheet opening mid-rebuild would
    # otherwise look up an id against an empty table and get a 404.
    global _harness_files
    stages, _harness_files = harness()

    # A bead waiting to be pushed carries the commits that hold it, so the board
    # can say how many and the sheet can list them.
    for issue in ledger["issues"]:
        carried = git["bead_commits"].get(issue["id"])
        if carried:
            issue["commit_count"] = carried["commits"]
            issue["commits"] = carried["list"]

    # Closed work is history, not the board, so it's sent oldest-hidden: the
    # frontend's load-more only reveals a page at a time, but the full list
    # rides along so paging back reaches the beginning rather than hitting a
    # wall the server never sent past. Sorted by when they were last touched,
    # because bd returns closed issues in no particular order: taking a slice
    # off the end kept the six oldest and dropped whatever had just been
    # finished, so a bead would leave staging on a push and never arrive in
    # done.
    by_id = {i["id"]: i for i in ledger["issues"]}
    live = [i for i in ledger["issues"] if i["status"] != "closed"]
    closed = sorted((i for i in ledger["issues"] if i["status"] == "closed"),
                    key=lambda i: i["updated_at"], reverse=True)

    # Only a bead with no parent gets a card, so those are what `done` shows.
    # Children are rolled into a parent that isn't on the board, and staged
    # beads are already showing in staging — surfacing them again in done
    # before a push moves them across would double them up.
    staged = [i for i in closed if "commit_count" in i]
    staged_ids = {i["id"] for i in staged}
    roots = [i for i in closed
             if not any(p in by_id for p in i["parents"]) and i["id"] not in staged_ids]
    keep = {i["id"] for i in live + staged + roots}

    # Then close the family over what survived, in both directions. A kept child
    # without its parent turns back into a top-level card — the board hides a
    # child precisely by finding its parent in the payload — and a kept parent
    # needs its children for the detail pane to name them.
    while True:
        grow = {p for i in ledger["issues"] if i["id"] in keep
                for p in i["parents"] if p in by_id and p not in keep}
        grow |= {i["id"] for i in closed
                 if any(p in keep for p in i["parents"]) and i["id"] not in keep}
        if not grow:
            break
        keep |= grow

    ledger["issues"] = live + [i for i in closed if i["id"] in keep]

    out = {
        "generated": time.strftime("%H:%M:%S"),
        # The checkout this snapshot describes. The page matches it after a
        # peer switch and repaints only once the rebuild has landed there.
        "root": str(ROOT),
        "project": project_name(),
        # The running code's own freshness: stale when the source on disk now
        # differs from what this process loaded. Absent on old servers, which
        # is itself the signal the page reads as outdated.
        "server": {"stale": server_stale()},
        "git": git,
        "ledger": ledger,
        "worktree": worktree_state(),
        "verify": verify,
        "runs": runs_state(),
        "skills": skills,
        "agents": agents,
        "harness": stages,
        "budget": cached_budget(skills, agents),
        "theme": theme(),
        "board": board(),
        "assets": assets(),
    }
    # Linked-only: an unlinked checkout carries no `.vercel/project.json`,
    # so the key stays absent and the page renders no chip — the board reads
    # exactly as before this reader existed.
    vercel = vercel_state(fast=fast)
    if vercel is not None:
        out["vercel"] = vercel
    return out


# The work-tree row actions. Each takes the path straight off a request body,
# but only after the handler has checked it against `worktree_paths()` — a
# path this request invented, rather than one git status already named, never
# reaches any of these.
def read_json(handler):
    length = int(handler.headers.get("Content-Length", 0) or 0)
    raw = handler.rfile.read(length) if length else b""
    try:
        return json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        return {}


def stage_file(path):
    run("git", "add", "--", path)


def unstage_file(path):
    run("git", "restore", "--staged", "--", path)


def reveal_file(path):
    subprocess.Popen(["open", "-R", str(ROOT / path)])


def open_in_vscode(path):
    # The `code` CLI shim is an opt-in VS Code install step nobody here has
    # taken, but the .app is always there — `open -a` launches it the same way
    # Spotlight would, no shim required.
    try:
        subprocess.Popen(["code", "-g", str(ROOT / path)])
    except FileNotFoundError:
        subprocess.Popen(["open", "-a", "Visual Studio Code", str(ROOT / path)])


def commit(message, amend):
    args = ["git", "commit"]
    if amend:
        args.append("--amend")
    if message.strip():
        args += ["-m", message]
    elif amend:
        args.append("--no-edit")
    else:
        return {"ok": False, "error": "commit message is empty"}
    r = subprocess.run(args, capture_output=True, text=True, cwd=ROOT, timeout=25)
    return {"ok": r.returncode == 0, "error": "" if r.returncode == 0 else (r.stderr or r.stdout).strip()[:300]}


# The fixed pull this board runs. Nothing in a request reaches the command:
# no argv slot, no cwd, no env value comes from the body. ROOT is read once,
# so a board switch mid-pull changes neither the checkout pulled nor the
# project named.
#
# Explicit --autostash so a user's rebase.autoStash=false cannot turn it off:
# git tucks tracked edits away, rebases, then puts them back. No stash of our
# own is written or popped — rebase --abort reapplies the autostash itself.
# A pull that stops on a commit conflict undoes itself: agents share the tree
# and the board offers no way to continue a rebase, so one left mid-flight
# would strand every other session. Only a rebase this pull started is ever
# aborted — a pre-existing one refuses the pull instead.
#
# A landed pull can still leave the edits behind: git exits 0 while the
# autostash reapply clashes, so the stash set is compared before and after —
# state, not wording — and a new entry never reads as success. A pop elsewhere
# only shrinks the set, so it never counts as new.
PULL_TIMEOUT = 120
PULL_OUTPUT_CAP = 2000
ABORT_TIMEOUT = 30
# Git's refusal when someone else's rebase began during the fetch, after the
# check on entry: that one is theirs, and aborting it would lose their work.
FOREIGN_REBASE = re.compile(r"already a rebase-(?:merge|apply) directory")
_pull_lock = threading.Lock()


def _git_dir_path(root, name):
    """The on-disk path for a git dir entry, resolved for linked worktrees.
    Raises when git cannot say — answering False there could abort a rebase
    this pull did not start."""
    r = subprocess.run(["git", "rev-parse", "--git-path", name],
                       capture_output=True, text=True, cwd=root, timeout=10)
    got = (r.stdout or "").strip()
    if r.returncode != 0 or not got:
        raise RuntimeError(f"git rev-parse --git-path {name} failed: "
                           f"{(r.stderr or r.stdout).strip()[:200]}")
    path = Path(got)
    return path if path.is_absolute() else root / path


def _rebase_active(root):
    """Whether a rebase is mid-flight in this checkout. Raises when the
    state cannot be determined, so callers refuse or hold off instead of
    guessing."""
    for entry in ("rebase-merge", "rebase-apply"):
        if _git_dir_path(root, entry).exists():
            return True
    return False


def _stash_ids(root):
    """The stash commits git's own autostash left. Anything another session
    stashes by hand mid-pull is theirs, and telling this reader to pop it
    would be wrong. Raises when git fails, so a torn read is never mistaken
    for an empty stash."""
    r = subprocess.run(["git", "stash", "list", "--format=%H %gs"],
                       capture_output=True, text=True, cwd=root, timeout=10)
    if r.returncode != 0:
        raise RuntimeError(f"git stash list failed: "
                           f"{(r.stderr or r.stdout or '').strip()[:200]}")
    entries = (line.split(" ", 1) for line in (r.stdout or "").splitlines() if line.strip())
    return {entry[0] for entry in entries if entry[1:] == ["autostash"]}


def _new_stash_entries(root, stash_before):
    """Stash commits present now that were absent before. A pop by
    another session only removes entries, so it never counts as new."""
    return _stash_ids(root) - (stash_before or set())


def _stash_note():
    """The one sentence naming where the edits went, shared by every
    branch that leaves them in the stash."""
    return " Your uncommitted changes are in the stash; `git stash pop` brings them back."


def _unmerged_files(root):
    """Files with unresolved conflicts, named in the reapply message."""
    try:
        r = subprocess.run(["git", "diff", "--name-only", "--diff-filter=U"],
                           capture_output=True, text=True, cwd=root, timeout=10)
        return [l for l in (r.stdout or "").splitlines() if l.strip()] \
            if r.returncode == 0 else []
    except Exception:
        return []


def _tracked_edits(root):
    """Whether tracked files hold uncommitted changes. Untracked files
    never ride the autostash, so they are excluded with
    --untracked-files=no. Raises when git fails, like the stash reads."""
    r = subprocess.run(["git", "status", "--porcelain", "--untracked-files=no"],
                       capture_output=True, text=True, cwd=root, timeout=10)
    if r.returncode != 0:
        raise RuntimeError(f"git status failed: "
                           f"{(r.stderr or r.stdout or '').strip()[:200]}")
    return bool((r.stdout or "").strip())


def _reapply_conflict_error(root, head_before):
    """A landed pull whose edits clashed on reapply. Short lines: what
    landed, which files clash, the copy in the stash, the two commands.
    Git's own paragraph repeats the same advice, so it stays out."""
    n = _pulled_count(root, head_before) if head_before else None
    landed = f"pulled {n} commit{'s' if n != 1 else ''}" if n else "the pull landed"
    files = _unmerged_files(root)
    if files:
        listed = ", ".join(files)
        return {"ok": False, "output": "",
                "error": (f"{landed}, but your uncommitted changes clashed in {listed}.\n"
                          f"A copy is safe in git's stash.\n"
                          f"Resolve the marked files then `git stash drop`,\n"
                          f"or `git reset --hard` then `git stash pop` to retry.")}
    return {"ok": False, "output": "",
            "error": (f"{landed}, but your uncommitted changes are in the stash.\n"
                      f"`git stash pop` brings them back.")}


def _trim_pull_text(text):
    """Git's own text, capped. The end is what names the failure."""
    text = (text or "").strip()
    return text[-PULL_OUTPUT_CAP:] if len(text) > PULL_OUTPUT_CAP else text


def _filter_pull_failure(text):
    """Git's failure text minus the stale advice. `hint:` lines and
    carriage-return progress (Rebasing (1/1)) tell the reader to --continue
    a rebase the undo already removed, so they go; error, fatal and
    CONFLICT lines stay. Falls back to the raw text when nothing remains."""
    raw = (text or "").strip()
    if not raw:
        return ""
    kept = []
    for part in re.split(r"[\r\n]+", raw):
        stripped = part.strip()
        if not stripped:
            continue
        if stripped.startswith("hint:"):
            continue
        if re.match(r"Rebasing \(\d+/\d+\)", stripped):
            continue
        kept.append(stripped)
    return "\n".join(kept) if kept else raw


def _loud_mid_rebase(verb, detail, tail):
    """The undo failed or was impossible: say the checkout is mid-rebase and
    name both ways out, then git's own text."""
    return {"ok": False, "output": "",
            "error": (f"git pull {verb} and the undo failed ({detail}) — the checkout is "
                      f"mid-rebase: resolve it with git rebase --continue or git rebase --abort.{tail}")}


def _abort_rebase(root):
    """Abort the rebase this pull left behind. Returns "" when it worked,
    else the one-line detail for the loud message."""
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    try:
        r = subprocess.run(["git", "rebase", "--abort"], cwd=root,
                           capture_output=True, text=True, stdin=subprocess.DEVNULL,
                           env=env, timeout=ABORT_TIMEOUT)
    except subprocess.TimeoutExpired:
        return "git rebase --abort timed out"
    except OSError as e:
        return f"git rebase --abort could not run: {e}"
    if r.returncode != 0:
        return (r.stderr or r.stdout).strip()[:300] or "git rebase --abort failed"
    return ""


def _stash_check_error(verb, e):
    """Git failed while comparing the stash: never a success, only the
    reason and where to look by hand."""
    return {"ok": False, "output": "",
            "error": (f"git pull {verb}, but the stash could not be checked ({e}); "
                      f"see git stash list.")}


def _abort_failed_error(verb, detail, tail, root, stash_before=None):
    """An abort that fails after the rebase is already gone is good news
    with a noisy detail, not a checkout still mid-flight. A kept autostash
    is named either way, so the edits are never silently left in the stash."""
    try:
        new = _new_stash_entries(root, stash_before)
    except Exception as e:
        return _stash_check_error(f"{verb} and the undo failed ({detail})", e)
    note = _stash_note() if new else ""
    try:
        still = _rebase_active(root)
    except Exception:
        still = None
    if still is False:
        return {"ok": False, "output": "",
                "error": (f"git pull {verb} and the undo failed ({detail}) — the checkout is "
                          f"no longer mid-rebase.{note}{tail}")}
    if still is None:
        return {"ok": False, "output": "",
                "error": (f"git pull {verb} and the undo failed ({detail}) — the rebase state "
                          f"cannot be determined, so the checkout may still be mid-rebase: "
                          f"resolve it with git rebase --continue or git rebase --abort.{note}{tail}")}
    return _loud_mid_rebase(verb, detail, tail + note if note else tail)


def _settle_unknown(verb, tail, root, stash_before, e):
    """The rebase state cannot be read: not aborting, but still naming a
    kept autostash."""
    try:
        new = _new_stash_entries(root, stash_before)
    except Exception as e2:
        return _stash_check_error(verb, e2)
    note = _stash_note() if new else ""
    return {"ok": False, "output": "",
            "error": (f"git pull {verb} and the rebase state cannot be determined "
                      f"({e}) — not aborting; check the checkout with git status.{note}{tail}")}


def _settle_idle(root, combined, outcome, verb, tail, cleaned, stash_before,
                 dirty_before, head_before):
    """No rebase mid-flight: a conflict is either a kept autostash or
    git's own refusal, and a timeout either kept the stash, dangled it,
    or just died."""
    try:
        after = _stash_ids(root)
    except Exception as e:
        return _stash_check_error(verb, e)
    new = after - (stash_before or set())
    if outcome == "conflict":
        if new:
            return _reapply_conflict_error(root, head_before)
        return {"ok": False, "output": "", "error": cleaned or "git pull failed"}
    if new:
        return {"ok": False, "output": "",
                "error": (f"git pull timed out after {PULL_TIMEOUT}s; its process group was "
                          f"killed.{_stash_note()}{tail}")}
    # A kill can land after the autostash was created but before rebase
    # state records it: tracked edits before, clean now, no stash and no
    # rebase means the edits may sit in a dangling commit.
    if dirty_before:
        try:
            now_dirty = _tracked_edits(root)
        except Exception as e:
            return _stash_check_error(verb, e)
        if not now_dirty:
            m = re.search(r"Created autostash:\s*([0-9a-f]{7,40})", combined or "")
            hint = (f" If git's output shows 'Created autostash: {m.group(1)}', "
                    f"`git stash apply {m.group(1)}` restores them.") if m else ""
            return {"ok": False, "output": "",
                    "error": (f"git pull timed out after {PULL_TIMEOUT}s; its process group was killed. "
                              f"The tree was dirty before and is clean now with no autostash entry and no "
                              f"rebase active — your changes may be in a dangling stash. Run "
                              f"`git fsck --no-reflogs --lost-found` to find them.{hint}{tail}")}
    return {"ok": False, "output": "",
            "error": f"git pull timed out after {PULL_TIMEOUT}s and its process group was killed.{tail}"}


def _settle_live(root, combined, outcome, verb, tail, stash_before):
    """A rebase is mid-flight: someone else's is left alone, ours is
    aborted (which reapplies the autostash itself)."""
    if FOREIGN_REBASE.search(combined):
        try:
            new = _new_stash_entries(root, stash_before)
        except Exception as e:
            return _stash_check_error(verb, e)
        note = _stash_note() if new else ""
        return {"ok": False, "output": "",
                "error": ("another rebase started in this checkout while the pull was fetching "
                          f"— left alone, nothing was pulled.{note}{tail}")}
    # Clean rebase state on entry means this one is ours to undo.
    detail = _abort_rebase(root)
    if detail:
        return _abort_failed_error(verb, detail, tail, root, stash_before)
    try:
        still = _rebase_active(root)
    except Exception as e:
        try:
            new = _new_stash_entries(root, stash_before)
        except Exception as e2:
            return _stash_check_error(verb, e2)
        note = _stash_note() if new else ""
        return _loud_mid_rebase(verb, f"cannot confirm the abort worked: {e}", tail + note if note else tail)
    if still:
        try:
            new = _new_stash_entries(root, stash_before)
        except Exception as e:
            return _stash_check_error(verb, e)
        note = _stash_note() if new else ""
        return _loud_mid_rebase(verb, "git rebase --abort reported success", tail + note if note else tail)
    try:
        new = _new_stash_entries(root, stash_before)
    except Exception as e:
        return _stash_check_error(verb, e)
    if new:
        return {"ok": False, "output": "",
                "error": (f"git pull {verb}; the rebase was aborted.{_stash_note()}{tail}")}
    killed = "its process group was killed; " if outcome == "timeout" else ""
    return {"ok": False, "output": "",
            "error": f"git pull {verb}; {killed}the pull was undone and the checkout is back where it was.{tail}"}


def _settle_pull_stop(root, combined, outcome, stash_before=None, dirty_before=False,
                      head_before=""):
    """One path for a pull that failed or timed out after running, split
    by rebase state: unknown, idle, or live. A kept autostash is named
    and never called back-where-it-was. A stale index.lock from the kill
    surfaces as abort output — reported, never deleted."""
    verb = "stopped on a conflict" if outcome == "conflict" else f"timed out after {PULL_TIMEOUT}s"
    cleaned = _filter_pull_failure(combined)
    tail = f"\n{cleaned}" if cleaned else ""
    try:
        active = _rebase_active(root)
    except Exception as e:
        return _settle_unknown(verb, tail, root, stash_before, e)
    if not active:
        return _settle_idle(root, combined, outcome, verb, tail, cleaned, stash_before,
                            dirty_before, head_before)
    return _settle_live(root, combined, outcome, verb, tail, stash_before)


def _git_head(root):
    """HEAD's sha, or "" when git cannot say."""
    try:
        r = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True,
                           text=True, cwd=root, timeout=10)
        head = (r.stdout or "").strip()
        return head if r.returncode == 0 and head else ""
    except Exception:
        return ""


def _pulled_count(root, before):
    """Commits the pull brought in: upstream past `before`. None when git
    cannot say, so the caller falls back to git's own last line."""
    try:
        r = subprocess.run(["git", "rev-list", "--count", before + "..@{upstream}"],
                           capture_output=True, text=True, cwd=root, timeout=10)
        return int((r.stdout or "").strip()) if r.returncode == 0 else None
    except (Exception, ValueError):
        return None


def _last_pull_line(output):
    """Git's last non-empty line, the fallback summary."""
    lines = [line for line in (output or "").splitlines() if line.strip()]
    return lines[-1].strip() if lines else ""


def _pull_summary(root, before, output):
    """The one line the page shows: up to date, or how many commits came
    from upstream. Falls back to git's last line when the count fails."""
    after = _git_head(root)
    if before and after and before == after:
        return "already up to date"
    if before:
        n = _pulled_count(root, before)
        if n is not None:
            return "pulled 1 commit" if n == 1 else f"pulled {n} commits"
    return _last_pull_line(output) or "already up to date"


def _with_identity(root, result):
    """Tag a pull result with the checkout pulled, on every path."""
    try:
        name = sibling_name(str(root))
    except (OSError, ValueError):
        name = Path(root).name
    return {**result, "project": name, "root": str(root)}


def _pull_locked(root):
    """The pull itself, without identity or the single-flight guard."""
    try:
        was_active = _rebase_active(root)
    except Exception as e:
        return {"ok": False, "output": "",
                "error": (f"cannot tell whether a rebase is in progress: {e} "
                          f"— refusing to pull rather than risk aborting one")}
    if was_active:
        return {"ok": False, "output": "",
                "error": ("a rebase is already in progress — resolve it with "
                          "git rebase --continue or git rebase --abort before pulling")}
    before = _git_head(root)
    try:
        stash_before = _stash_ids(root)
    except Exception as e:
        return {"ok": False, "output": "",
                "error": (f"cannot check the stash before pulling: {e} — refusing to pull; "
                          f"see git stash list")}
    try:
        dirty_before = _tracked_edits(root)
    except Exception as e:
        return {"ok": False, "output": "",
                "error": (f"cannot check tracked edits before pulling: {e} — refusing to pull")}
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    proc = subprocess.Popen(
        ["git", "pull", "--rebase", "--autostash"],
        cwd=root, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL, text=True, env=env,
        start_new_session=True)
    try:
        out, err = proc.communicate(timeout=PULL_TIMEOUT)
        timed_out = False
    except subprocess.TimeoutExpired:
        # git pull outlives a plain kill through its children, so the
        # whole process group goes instead.
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        out, err = proc.communicate()
        # A pull that finished in the moment before the kill did land.
        timed_out = proc.returncode != 0
    combined = _trim_pull_text(((out or "") + ("\n" if out and err else "") + (err or "")))
    if proc.returncode == 0:
        try:
            new = _new_stash_entries(root, stash_before)
        except Exception as e:
            return _stash_check_error("landed", e)
        if new:
            return _reapply_conflict_error(root, before)
        summary = _pull_summary(root, before, combined)
        if dirty_before and summary.startswith("pulled"):
            summary += ", your uncommitted changes are back"
        return {"ok": True, "output": combined, "error": "",
                "summary": summary}
    return _settle_pull_stop(root, combined, "timeout" if timed_out else "conflict",
                             stash_before, dirty_before, before)


def pull():
    root = ROOT
    if not _pull_lock.acquire(blocking=False):
        return _with_identity(root, {"ok": False, "output": "",
                                     "error": "a pull is already running"})
    try:
        try:
            return _with_identity(root, _pull_locked(root))
        except Exception as e:
            return _with_identity(root, {"ok": False, "output": "",
                                         "error": f"pull failed: {e}"[:300]})
    finally:
        _pull_lock.release()


# The board's own writes: filing a bead, editing one, closing one, and
# dragging one between lanes. Like the run table and the work-tree actions,
# these run fixed `bd` invocations — nothing in a request reaches a shell, and
# the id, lane and labels are validated before they get near one. Bead ids are
# checked against bead_re(), the ledger's own prefix resolved at runtime — and
# then against the ids in the current snapshot, so a request can never name a
# bead the board isn't showing.
# The lanes a card can be dropped on. Kept in step with DROP_LANES and the
# backlog strip's data-drop in dashboard/index.html by hand — the page can't
# read this table, so a lane added here needs adding there too.
MOVE_LANES = ("ready", "blocked", "in_progress", "review", "done", "backlog")
LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


def snapshot_bead_ids():
    """The ids a bead write may name: the ones in the current snapshot.

    Falls back to a live ledger read before the first build finishes, rather
    than refusing every write until then — those are the same rows the board
    is about to show, so nothing unnamed gets through either way."""
    data = _snapshot["data"]
    if data:
        try:
            return {i["id"] for i in data["ledger"]["issues"]}
        except (KeyError, TypeError):
            pass
    try:
        return {i["id"] for i in ledger_state()["issues"]}
    except Exception:
        return set()


def bead_id_error(bead):
    """Why this id may not be written to, or "" when it may. Format first
    (cheap, no snapshot needed), then membership in what the board shows."""
    if not isinstance(bead, str) or not bead_re().match(bead):
        return "not a bead id"
    if bead not in snapshot_bead_ids():
        return "the board isn't showing that bead"
    return ""


def bd_run(*args):
    """A `bd` write, with its verdict kept. Reads use bd_json and run(), which
    swallow failures into empty output; a write has to say whether it landed."""
    try:
        r = subprocess.run(["bd", *args], capture_output=True, text=True,
                           timeout=25, cwd=ROOT)
        return r.returncode, (r.stdout or "").strip(), (r.stderr or "").strip()
    except Exception as e:
        return 1, "", str(e)[:200]


def create_bead(payload):
    # read_json returns whatever the body parsed as — a list or a number is a
    # 400-shaped problem, not an AttributeError that drops the connection.
    if not isinstance(payload, dict):
        return {"ok": False, "error": "bad request"}
    title = payload.get("title")
    title = title.strip() if isinstance(title, str) else ""
    if not title:
        return {"ok": False, "error": "title is empty"}
    if len(title) > 300:
        return {"ok": False, "error": "title is too long (300 characters)"}
    description = payload.get("description")
    description = description.strip() if isinstance(description, str) else ""
    # Rejected rather than sliced: a silent trim files something the reader
    # didn't write, and the composer can't tell it happened.
    if len(description) > 5000:
        return {"ok": False, "error": "description is too long (5000 characters)"}
    try:
        priority = int(payload.get("priority", 2))
    except (TypeError, ValueError):
        return {"ok": False, "error": "priority must be 0–4"}
    if priority not in (0, 1, 2, 3, 4):
        return {"ok": False, "error": "priority must be 0–4"}
    labels = payload.get("labels") or []
    if isinstance(labels, str):
        labels = [s.strip() for s in labels.split(",")]
    if not isinstance(labels, (list, tuple)):
        return {"ok": False, "error": "labels must be an array"}
    if len([l for l in labels if str(l).strip()]) > 10:
        return {"ok": False, "error": "at most 10 labels"}
    clean = []
    for label in labels[:10]:
        label = str(label).strip()
        if not label:
            continue
        if not LABEL_RE.match(label) or len(label) > 40:
            return {"ok": False, "error": f"bad label: {label}"}
        if label not in clean:
            clean.append(label)
    args = ["create", "--title", title, "--priority", str(priority), "--json"]
    if description:
        args += ["--description", description]
    if clean:
        args += ["--labels", ",".join(clean)]
    code, out, err = bd_run(*args)
    if code != 0:
        return {"ok": False, "error": (err or out or "bd create failed")[:300]}
    try:
        created = json.loads(out) if out else {}
    except json.JSONDecodeError:
        created = {}
    return {"ok": True, "id": created.get("id", "")}


def move_bead(payload):
    if not isinstance(payload, dict):
        return {"ok": False, "error": "bad request"}
    bead = payload.get("id")
    bead = bead.strip() if isinstance(bead, str) else ""
    lane = payload.get("lane")
    lane = lane.strip() if isinstance(lane, str) else ""
    bad = bead_id_error(bead)
    if bad:
        return {"ok": False, "error": bad}
    if lane not in MOVE_LANES:
        return {"ok": False, "error": "not a bead lane"}
    # A drag lands a bead in a lane, whatever it was before. Reopening
    # something already open says so and exits 0, so there is no need to ask
    # what it is first — every target but done starts from open.
    if lane == "done":
        code, out, err = bd_run("close", bead)
        if code != 0:
            return {"ok": False, "error": f"close failed: {(err or out or 'bd close failed')}"[:300]}
        return {"ok": True}
    if lane == "review":
        action, cleanup = ("label", "add", bead, "review"), ("backlog",)
    elif lane == "backlog":
        action, cleanup = ("label", "add", bead, "backlog"), ()
    else:
        status = {"ready": "open", "blocked": "blocked",
                  "in_progress": "in_progress"}[lane]
        action = ("update", bead, "--status", status)
        # Review outranks every open lane on the board: a bead that keeps the
        # label lands in review, not where it was dropped. Backlog keeps it
        # off the board altogether, for the same reason.
        cleanup = ("review", "backlog")
    bd_run("reopen", bead)
    code, out, err = bd_run(*action)
    if code != 0:
        return {"ok": False, "error": (err or out or "bd failed")[:300]}
    stuck = [label for label in cleanup if bd_run("label", "remove", bead, label)[0] != 0]
    if stuck:
        return {"ok": False,
                "error": f"moved, but {', '.join(stuck)} still attached — drop it again"}
    return {"ok": True}


def update_bead(payload):
    """Retitle and/or reprioritise a bead from its sheet. Status moves travel
    through move_bead (the lane buttons and the drop handler share it); this
    is the two fields no lane stands for. One fixed `bd update` invocation —
    the title and priority ride the argv list, never a shell."""
    if not isinstance(payload, dict):
        return {"ok": False, "error": "bad request"}
    bead = payload.get("id")
    bead = bead.strip() if isinstance(bead, str) else ""
    bad = bead_id_error(bead)
    if bad:
        return {"ok": False, "error": bad}
    title = payload.get("title", None)
    if title is not None:
        title = title.strip() if isinstance(title, str) else ""
        if not title:
            return {"ok": False, "error": "title is empty"}
        if len(title) > 300:
            return {"ok": False, "error": "title is too long (300 characters)"}
    priority = payload.get("priority", None)
    if priority is not None:
        try:
            priority = int(priority)
        except (TypeError, ValueError):
            return {"ok": False, "error": "priority must be 0–4"}
        if priority not in (0, 1, 2, 3, 4):
            return {"ok": False, "error": "priority must be 0–4"}
    if title is None and priority is None:
        return {"ok": False, "error": "nothing to update"}
    args = ["update", bead]
    if title is not None:
        args += ["--title", title]
    if priority is not None:
        args += ["--priority", str(priority)]
    code, out, err = bd_run(*args)
    if code != 0:
        return {"ok": False, "error": (err or out or "bd update failed")[:300]}
    return {"ok": True}


def close_bead(payload):
    """Close a bead from its sheet, with the reason the ledger keeps. Unlike
    the drop-on-done path (a lane move with no words), this carries the close
    reason — argv, never a shell."""
    if not isinstance(payload, dict):
        return {"ok": False, "error": "bad request"}
    bead = payload.get("id")
    bead = bead.strip() if isinstance(bead, str) else ""
    bad = bead_id_error(bead)
    if bad:
        return {"ok": False, "error": bad}
    reason = payload.get("reason", None)
    reason = reason.strip() if isinstance(reason, str) else ""
    if len(reason) > 600:
        return {"ok": False, "error": "reason is too long (600 characters)"}
    args = ["close", bead]
    if reason:
        args += ["--reason", reason]
    code, out, err = bd_run(*args)
    if code != 0:
        return {"ok": False, "error": (err or out or "bd close failed")[:300]}
    return {"ok": True}


# The loops a human still triggers by hand. They live in dashboard.toml beside
# the project — the one dashboard piece a project keeps, read by the starter's
# board when it views that project — so adding a button is a TOML edit, not a
# code edit.
#
# The build tool's verdict pattern lives in the same file, under [verdict].
#
# The table is still a fixed list, never anything a fixed list, never anything
# the page names: the only commands this server will ever run are the ones
# written there. It is also the only place a run button is described: label,
# the label while it's going, and where on the page it belongs. The page draws
# slots from the state and names no task of its own.
#
#   where = "header"       the strip at the top right
#           "gate"         inside the gate popover, next to the word it proves
#           "lane:<key>"   in a board lane's header, e.g. lane:staging
#
# A missing dashboard.toml serves these defaults; a broken one keeps serving
# the last good table and says so on stderr. Either way the page never waits.
DEFAULT_TASKS = {
    "verify": {
        "command": ["scripts/harness", "verify"],
        "label": "run",
        "busy": "running…",
        "where": "gate",
    },
    # The only one that leaves this machine. It stays a plain `git push` with no
    # arguments so it can only ever do what the branch is already tracking.
    "push": {
        "command": ["git", "push"],
        "label": "push",
        "busy": "pushing…",
        "where": "lane:staging",
    },
}

_TASK_NAME = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
_TASK_WHERE = {"header", "gate"} | {
    f"lane:{k}" for k in
    ("ready", "blocked", "in_progress", "review", "done", "backlog", "staging", "worktree")}

# First-read defaults: a missing file returns early on the ("", 0.0, 0)
# stamp below, so the table starts as the documented defaults rather than
# Nones that tasks() would hand to an iterator.
_toml = {"mtime": ("", 0.0, 0), "reported": ("", 0.0, 0), "tasks": dict(DEFAULT_TASKS), "name": None,
        "verdict": DEFAULT_VERDICT, "verdict_reported": ("", 0.0, 0),
        "theme": dict(DEFAULT_THEME), "theme_reported": ("", 0.0, 0),
        "board": {"hidden": [], "order": []}, "board_reported": ("", 0.0, 0),
        "assets": {"css": [], "js": []}, "assets_reported": ("", 0.0, 0)}
_toml_lock = threading.Lock()


def _check_tasks(doc):
    """dashboard.toml, validated. Returns (tasks, name); raises ValueError with
    the reason when the file parses but doesn't say something runnable."""
    if not isinstance(doc, dict):
        raise ValueError("dashboard.toml holds no table")
    project = doc.get("project", {})
    if not isinstance(project, dict):
        raise ValueError("[project] is not a table")
    name = project.get("name")
    if name is not None:
        if not isinstance(name, str) or not name.strip() or len(name) > 80:
            raise ValueError("[project].name must be 1–80 characters")
        name = name.strip()
    entries = doc.get("task", [])
    if not isinstance(entries, list):
        raise ValueError("[[task]] must be a list")
    tasks = {}
    for e in entries:
        if not isinstance(e, dict):
            raise ValueError("a [[task]] entry is not a table")
        tname = e.get("name")
        if not isinstance(tname, str) or not _TASK_NAME.match(tname):
            raise ValueError(f"bad task name: {tname!r}")
        if tname in tasks:
            raise ValueError(f"duplicate task: {tname}")
        cmd = e.get("command")
        if (not isinstance(cmd, list) or not cmd
                or any(not isinstance(c, str) or not c or len(c) > 200 for c in cmd)):
            raise ValueError(f"task {tname} needs a non-empty command list")
        for key in ("label", "busy"):
            if not isinstance(e.get(key), str) or not e[key] or len(e[key]) > 40:
                raise ValueError(f"task {tname} needs a short {key}")
        if e.get("where") not in _TASK_WHERE:
            raise ValueError(f"task {tname} has an unknown where: {e.get('where')!r}")
        tasks[tname] = {"command": list(cmd), "label": e["label"],
                        "busy": e["busy"], "where": e["where"]}
    return tasks, name


def _check_verdict(doc):
    """dashboard.toml's [verdict] pattern, validated. Returns the default when
    the file says nothing; raises ValueError when it says something unrunnable."""
    section = doc.get("verdict", {})
    if section is None:
        return DEFAULT_VERDICT
    if not isinstance(section, dict):
        raise ValueError("[verdict] is not a table")
    # No verdict section at all: the match-nothing default, silently — it is
    # the fresh-install case and said nothing wrong. A table that sets keys
    # but no pattern stays loud below: a typo'd key would otherwise read as
    # no verdict forever, with no signal.
    if not section:
        return DEFAULT_VERDICT
    if "pattern" not in section:
        raise ValueError("[verdict] sets no pattern — delete the table or set pattern")
    pattern = section["pattern"]
    if not isinstance(pattern, str) or not pattern or len(pattern) > 500:
        raise ValueError("[verdict].pattern must be a 1–500 character string")
    try:
        groups = re.compile(pattern).groups
    except re.error as e:
        raise ValueError(f"[verdict].pattern does not compile: {e}")
    # log_ok reads the verdict word out of findall's last match: with no group
    # the whole match is compared (never a bare SUCCEEDED), and with two or
    # more findall hands back tuples, which have no .upper. Either shape would
    # serve a permanent wrong answer instead of failing, so the shape is
    # checked here, once, where the complaint names the fix.
    if groups != 1:
        raise ValueError("[verdict].pattern must hold exactly one (...) group — "
                         "the verdict word; group the rest with (?:...)")
    return pattern


def _check_theme(doc):
    """dashboard.toml's [theme] overrides, validated. Returns {} when the file
    says nothing; raises ValueError naming the fix when it says something the
    page must not render."""
    section = doc.get("theme", {})
    if section is None:
        return {}
    if not isinstance(section, dict):
        raise ValueError("[theme] is not a table — map '--var' = 'value' or delete it")
    if not section:
        return {}
    theme = {}
    for name, value in section.items():
        # A non-string key arrives from a quoted TOML key holding a number or
        # the like; name it rather than crashing on the match below.
        if (not isinstance(name, str) or not _THEME_NAME.match(name)
                or len(name) > 40):
            raise ValueError(f"[theme] has a bad variable name {name!r} — "
                             "use --lowercase-letters-and-dashes (max 40 chars)")
        if not isinstance(value, str) or not value or len(value) > 200:
            raise ValueError(f"[theme] {name} must be a 1–200 character string")
        # An override lands verbatim in a stylesheet, so markup and remote
        # references never render: the first closes the style element, the
        # second pulls a URL into it.
        if "</" in value or "url(" in value.lower():
            raise ValueError(f"[theme] {name} must not hold markup or url(...)")
        theme[name] = value
    return theme


def _check_board(doc):
    """dashboard.toml's [board] hide/reorder lists, validated. Missing keys
    default to []; raises ValueError when a key is off BOARD_SECTIONS."""
    section = doc.get("board", {})
    if section is None:
        return {"hidden": [], "order": []}
    if not isinstance(section, dict):
        raise ValueError("[board] is not a table — set hidden/order lists or delete it")
    if not section:
        return {"hidden": [], "order": []}
    unknown = set(section) - {"hidden", "order"}
    if unknown:
        raise ValueError(f"[board] sets unknown key(s) {sorted(unknown)} — "
                         "only hidden and order exist")
    out = {}
    for key in ("hidden", "order"):
        entries = section.get(key, [])
        if not isinstance(entries, list):
            raise ValueError(f"[board].{key} must be a list of section keys or be deleted")
        for entry in entries:
            if not isinstance(entry, str) or entry not in BOARD_SECTIONS:
                raise ValueError(f"[board].{key} names an unknown section {entry!r} — "
                                 f"valid sections are: {', '.join(sorted(BOARD_SECTIONS))}")
        if len(set(entries)) != len(entries):
            duplicates = sorted({e for e in entries if entries.count(e) > 1})
            raise ValueError(f"[board].{key} lists {duplicates[0]!r} twice — delete the duplicate")
        out[key] = list(entries)
    return out


def _check_asset_path(entry, kind):
    """One [assets] entry, validated. Project-relative, under dashboard-assets/,
    with the extension the list demands, and no absolute path or parent escape
    — a request can only name what this lets through."""
    ext = ".css" if kind == "css" else ".js"
    if not isinstance(entry, str) or not entry or len(entry) > 200:
        raise ValueError(f"[assets].{kind} entries must be 1–200 character paths")
    if entry.startswith("/") or "\\" in entry:
        raise ValueError(f"[assets] must not hold absolute paths: {entry!r}")
    if not entry.startswith(ASSETS_PREFIX):
        raise ValueError(f"[assets].{kind} entries must sit under {ASSETS_PREFIX}: {entry!r}")
    rel = entry[len(ASSETS_PREFIX):]
    if not rel or rel.startswith("/") or not rel.endswith(ext):
        raise ValueError(f"[assets].{kind} entries must name a {ext} file "
                         f"under {ASSETS_PREFIX}: {entry!r}")
    # Dot-segments, not substrings: "a..b.css" is a filename, "../" is a jailbreak.
    if any(part in (".", "..") for part in rel.split("/")):
        raise ValueError(f"[assets] must not escape {ASSETS_PREFIX}: {entry!r}")
    return rel


def _check_assets(doc):
    """dashboard.toml's [assets] file lists, validated. Returns the paths
    stripped to their location inside dashboard-assets/, which is also the
    /assets/ URL that serves them."""
    section = doc.get("assets", {})
    if section is None:
        return {"css": [], "js": []}
    if not isinstance(section, dict):
        raise ValueError("[assets] is not a table — set css/js lists or delete it")
    if not section:
        return {"css": [], "js": []}
    unknown = set(section) - {"css", "js"}
    if unknown:
        raise ValueError(f"[assets] sets unknown key(s) {sorted(unknown)} — "
                         "only css and js exist")
    out = {}
    for kind in ("css", "js"):
        entries = section.get(kind, [])
        if not isinstance(entries, list):
            raise ValueError(f"[assets].{kind} must be a list of paths or be deleted")
        out[kind] = [_check_asset_path(e, kind) for e in entries]
    return out


def _refresh_toml():
    """Re-read dashboard.toml when it changed. Missing file: the defaults,
    silently. Broken file: keep serving the last good values and complain once
    per change, not once per snapshot build — the stamp only advances past a
    file that fully parsed, so a torn read retries instead of sticking. Every
    section is read independently: one bad table must not take the others down
    with it."""
    global _toml
    try:
        st = (ROOT / "dashboard.toml").stat()
        # The path rides in the stamp: two checkouts' tomls can share a
        # mtime and size, and the server re-points between checkouts.
        stamp = (str(ROOT / "dashboard.toml"), st.st_mtime, st.st_size)
    except OSError:
        stamp = ("", 0.0, 0)
    with _toml_lock:
        if stamp == _toml["mtime"]:
            return
        if stamp == ("", 0.0, 0):
            _toml = {"mtime": stamp, "reported": stamp, "tasks": dict(DEFAULT_TASKS), "name": None,
                     "verdict": DEFAULT_VERDICT, "verdict_reported": stamp,
                     "theme": dict(DEFAULT_THEME), "theme_reported": stamp,
                     "board": {"hidden": [], "order": []}, "board_reported": stamp,
                     "assets": {"css": [], "js": []}, "assets_reported": stamp}
            return
        try:
            with open(ROOT / "dashboard.toml", "rb") as f:
                doc = tomllib.load(f)
        except (OSError, tomllib.TOMLDecodeError) as e:
            _complain_once(_toml, stamp, f"dashboard: {e} — keeping last good table",
                           "reported")
            if _toml["tasks"] is None:
                _toml["tasks"] = dict(DEFAULT_TASKS)
            return
        fresh = dict(_toml)
        try:
            fresh["tasks"], fresh["name"] = _check_tasks(doc)
        except ValueError as e:
            _complain_once(fresh, stamp, f"dashboard: {e} — keeping last good table",
                           "reported")
            if fresh["tasks"] is None:
                fresh["tasks"] = dict(DEFAULT_TASKS)
        else:
            fresh["reported"] = stamp
        try:
            fresh["verdict"] = _check_verdict(doc)
        except ValueError as e:
            _complain_once(fresh, stamp, f"dashboard: {e} — keeping last good verdict",
                           "verdict_reported")
        else:
            fresh["verdict_reported"] = stamp
        try:
            fresh["theme"] = _check_theme(doc)
        except ValueError as e:
            _complain_once(fresh, stamp, f"dashboard: {e} — keeping last good theme",
                           "theme_reported")
        else:
            fresh["theme_reported"] = stamp
        try:
            fresh["board"] = _check_board(doc)
        except ValueError as e:
            _complain_once(fresh, stamp, f"dashboard: {e} — keeping last good board",
                           "board_reported")
        else:
            fresh["board_reported"] = stamp
        try:
            fresh["assets"] = _check_assets(doc)
        except ValueError as e:
            _complain_once(fresh, stamp, f"dashboard: {e} — keeping last good assets",
                           "assets_reported")
        else:
            fresh["assets_reported"] = stamp
        # The stamp advances only past a file that fully parsed; anything less
        # retries on the next cycle instead of sticking.
        if (fresh["reported"] == stamp and fresh["verdict_reported"] == stamp
                and fresh["theme_reported"] == stamp
                and fresh["board_reported"] == stamp
                and fresh["assets_reported"] == stamp):
            fresh["mtime"] = stamp
        _toml = fresh


def _complain_once(scope, stamp, message, key):
    """One section's once-per-change complaint: said out loud the first time a
    stamp is seen broken, silent while it stays broken. Scope is _toml or the
    in-progress fresh dict; key is which stamp it tracks."""
    if stamp != scope[key]:
        _complain_guarded(message)
        scope[key] = stamp


def _complain_guarded(message):
    # A detached server can outlive its stderr, and a logging print that
    # raises would take the refresher thread — and every future snapshot —
    # down with it.
    try:
        print(message, file=sys.stderr)
    except OSError:
        pass


def verdict_pattern():
    """The [verdict] pattern from dashboard.toml, or the match-nothing default."""
    _refresh_toml()
    return _toml["verdict"]


def tasks():
    _refresh_toml()
    return _toml["tasks"]


def project_name():
    """Display name for the title. The TOML's, or the directory's."""
    _refresh_toml()
    return _toml["name"] or ROOT.name


def theme():
    """The [theme] overrides from dashboard.toml, or {} — copied, so a caller
    can never mutate the last-good table the refresher keeps."""
    _refresh_toml()
    return dict(_toml["theme"])


def board():
    """The [board] hide/reorder lists from dashboard.toml, or empty lists."""
    _refresh_toml()
    return {"hidden": list(_toml["board"]["hidden"]),
            "order": list(_toml["board"]["order"])}


def assets():
    """The [assets] file lists from dashboard.toml, as paths inside
    dashboard-assets/ — the same strings /assets/ serves them at."""
    _refresh_toml()
    return {"css": list(_toml["assets"]["css"]),
            "js": list(_toml["assets"]["js"])}


def asset_body(rel):
    """The bytes for one /assets/ path, with its fixed content-type — or None,
    which the handler answers as a 404. Only a validated [assets] entry
    resolves: the allowlist is the toml the refresher last accepted, so a path
    the project never listed, a traversal, an overweight file, or a file that
    isn't there all read as missing. Static bytes only; nothing here ever runs
    server-side."""
    if not isinstance(rel, str) or not rel or rel.startswith("/") or "\\" in rel:
        return None
    if any(part in (".", "..") for part in rel.split("/")):
        return None
    allowed = assets()
    if rel not in allowed["css"] and rel not in allowed["js"]:
        return None
    base = ROOT / ASSETS_PREFIX.rstrip("/")
    try:
        # Resolved before the containment check, so a symlink pointing out of
        # the directory reads as missing rather than as an escape.
        path = (base / rel).resolve()
        if not path.is_relative_to(base.resolve()):
            return None
        if not path.is_file() or path.stat().st_size > ASSET_MAX_BYTES:
            return None
        data = path.read_bytes()
    except OSError:
        return None
    content_type = "text/css" if rel.endswith(".css") else "text/javascript"
    return content_type, data

_runs = {}

# Which checkout a run result belongs to. Bumped on every root switch so a run
# pressed over there can't land its output on the board over here.
_run_gen = {"n": 0}


def task_command(task):
    """The argv to run for a dashboard task. A leading scripts/<file> resolves
    project-first, so the board's run button works when the scripts live in
    the harness checkout rather than the project."""
    command = task["command"]
    if command and command[0].startswith("scripts/"):
        return [str(harness_script(command[0][len("scripts/"):]))] + command[1:]
    return command


def start_task(name):
    """Run one of the dashboard.toml tasks in the background and keep its last result. A second
    press while it's still going is ignored rather than queued — these install
    and relaunch the app, and two at once fight over the same process."""
    if name not in tasks():
        return {"error": "unknown task"}
    if _runs.get(name, {}).get("state") == "running":
        return _runs[name]

    _runs[name] = {"state": "running", "output": "", "at": time.time()}
    gen = _run_gen["n"]

    def work():
        try:
            r = subprocess.run(task_command(tasks()[name]), capture_output=True, text=True,
                               cwd=ROOT, timeout=900)
            tail = (r.stdout + r.stderr).strip().splitlines()
            result = {
                "state": "ok" if r.returncode == 0 else "failed",
                # The page shows a line or two, not a build log.
                "output": " · ".join(tail[-2:])[:200] if tail else "",
                "at": time.time(),
            }
        except subprocess.TimeoutExpired:
            result = {"state": "failed", "output": "timed out", "at": time.time()}
        except Exception as e:
            result = {"state": "failed", "output": str(e)[:200], "at": time.time()}
        # A switch since the press moved the board on: this result belongs to
        # the old checkout and must not land on the new one's buttons.
        if _run_gen["n"] != gen:
            return
        _runs[name] = result
        # Finishing changes the world the page is describing — a push moves the
        # tracking ref, so the beads named in those commits stop being unpushed
        # and fall back to done. Drop the cache so the next poll sees it rather
        # than showing work that has already left the machine.
        touch()

    threading.Thread(target=work, daemon=True).start()
    return _runs[name]


def runs_state():
    """Every task's last result, plus the label and placement the page draws it
    with. Presentation travels with the state so that the TOML table above
    stays the one description of a run button."""
    out = {}
    for name, task in tasks().items():
        r = _runs.get(name, {"state": "idle", "output": "", "at": 0})
        ago = ""
        if r["at"]:
            mins = int((time.time() - r["at"]) / 60)
            ago = "just now" if mins < 1 else f"{mins}m ago"
        out[name] = {**r, "ago": ago, "label": task["label"],
                     "busy": task["busy"], "where": task["where"]}
    return out


# Building the state shells out to bd several times and takes two or three
# seconds — longer than the page's poll interval. Generating it on the request
# meant the cache expired between polls, so roughly every other request paid the
# whole build while holding the lock; responses arriving slower than the poll
# cadence backed up until the browser dropped the connection, and the page,
# seeing a failed fetch, stopped repainting. Retuning the TTL only moves that
# collision around. So a thread owns the build and requests only ever read the
# snapshot it last finished: a poll never waits on bd, however slow bd is.
# The state build and a root switch never interleave: ROOT is read in dozens
# of helpers, and a build straddling a switch would publish one checkout's
# rows under another's title for a cycle. The switch waits on the build, not
# the other way round — a switch is rare, a build is every few seconds.
_state_lock = threading.Lock()
_snapshot = {"data": None}
_built = threading.Event()
_wake = threading.Event()

# How long the refresher rests between builds while someone is watching, not how
# long a build takes — a build is a second or two here and will be longer on a
# big ledger, so the real cycle is that plus this. Nothing downstream depends on
# the number: the page shows when the snapshot it is drawing was generated, so a
# slow machine reads as an honest timestamp rather than a board that lies about
# being current. 5s rather than something tighter because the ledger does not
# change faster than that and every build is three `bd` spawns.
REFRESH = 5.0
# What it rests instead once nobody has polled in a while. A build is not free —
# three `bd` invocations, each opening the embedded Dolt engine cold, plus git —
# and paying it every few seconds for an empty room is what made `bd` the top
# entry in Activity Monitor's Energy tab with no session open.
IDLE_REFRESH = 60.0
# No poll in this long means no browser is attached. Comfortably longer than the
# page's own poll interval, so a viewer never trips it.
IDLE_AFTER = 30.0
# Long enough to cover a cold bd on a big ledger. Past it, something is wrong in
# a way that silence would hide.
FIRST_BUILD_TIMEOUT = 60.0
# No poll in this long means the session that started this server is gone.
# Serving a board nobody has looked at for an hour is what left three of these
# running across three projects. 0 disables the exit.
EXIT_AFTER = float(os.environ.get("DASHBOARD_EXIT_AFTER", 3600))

# When the page last asked for state. Seeded to launch so the first build still
# happens promptly for the browser `up` is about to open.
#
# `monotonic`, not `time()`: a laptop that sleeps for two hours with the board
# open wakes with a wall-clock gap longer than EXIT_AFTER, and the refresher —
# which resumes a moment before the page's own timer does — would read that as
# an abandoned dashboard and exit in the second before the user's next poll
# arrived. `monotonic` does not tick across system sleep, so a suspend reads as
# what it is: no time passed for anybody.
_last_poll = {"at": time.monotonic()}

# The port this process serves and the claim file it holds, once it has bound
# one. The file is captured at bind rather than recomputed: a switched server
# answers for another checkout, but its claim stays where it was started, so
# `down` there still reaches it. Every exit that isn't ctrl-c happens away
# from the `serve` block's `finally`, and a claim file left behind after the
# process is gone makes the next `up` report a dashboard that isn't there.
_bound_port = {"port": None, "claim": None, "identity": None, "persist": False}

# True once shutdown has started: the refresher must not put the claim back
# after the shutdown unlink, which would resurrect a board that just left.
_shutting = {"down": False}
# Held across the restore's check and write, and across the shutdown's flag:
# otherwise a restore already past its check writes the claim back after the
# unlink.
# Reentrant, because SIGTERM runs shutdown() on whatever the main thread holds.
_claim_lock = threading.RLock()


def claim_payload():
    """This board's claim body: the launch identity plus its persist flag."""
    identity = _bound_port.get("identity") or {}
    return {**identity, "persist": bool(_bound_port.get("persist"))}


def _write_claim_atomically(claim, payload):
    """Write the claim via a beside-temp plus os.replace, so a crash
    mid-write leaves a torn temp, never a torn claim."""
    tmp = f"{claim}.tmp-{os.getpid()}"
    Path(tmp).write_text(json.dumps(payload))
    os.replace(tmp, claim)


def publish_claim():
    """Serve's bind: overwrite the claim, loudly on failure."""
    port = _bound_port.get("port")
    claim = _bound_port.get("claim")
    if port is None or claim is None:
        return
    if _shutting["down"]:
        return
    try:
        _write_claim_atomically(claim, claim_payload())
    except OSError as e:
        print(f"dashboard: cannot publish claim {claim}: {e}", file=sys.stderr)


def restore_claim():
    """The refresher's repair: only when the file is missing, empty, or
    unparseable. A parseable file — anyone's — is left alone."""
    with _claim_lock:
        port = _bound_port.get("port")
        claim = _bound_port.get("claim")
        if port is None or claim is None:
            return
        if _shutting["down"]:
            return
        try:
            text = Path(claim).read_text()
        except OSError:
            text = ""
        if text.strip():
            try:
                json.loads(text)
                return
            except ValueError:
                pass
        try:
            _write_claim_atomically(claim, claim_payload())
        except OSError:
            pass


def shutdown(reason, code=0):
    """Leave, releasing the port claim on the way out."""
    with _claim_lock:
        _shutting["down"] = True
    claim = _bound_port["claim"]
    if claim is not None:
        Path(claim).unlink(missing_ok=True)
    print(f"! {reason}", flush=True)
    os._exit(code)


def watched():
    """Whether a browser has polled recently enough to be worth building for."""
    return time.monotonic() - _last_poll["at"] < IDLE_AFTER


def refresher():
    """Rebuild the state forever, resting longer once nobody is watching."""
    while True:
        try:
            with _state_lock:
                data = state()
            # One assignment, so a reader gets the previous dict or this one and
            # never a half-filled one. Nothing here mutates a published snapshot.
            _snapshot["data"] = data
            _built.set()
            # Warmed here, off-request, so /dashboards only ever reads the
            # cache — port probes and directory scans never run in a request.
            cached_peers()
            # macOS cleans /tmp under a long-lived board, taking the claim `down`
            # reads with it while the server is still serving. Put this board's
            # own file back when it is missing, empty, or torn — never
            # overwriting a parseable claim.
            restore_claim()
        except Exception as e:
            # A build that throws leaves the last good snapshot up rather than
            # blanking the board. Said out loud, because a dashboard quietly
            # serving a frozen picture is the failure this file is arranged
            # against.
            print(f"! state build failed: {e}", flush=True)
        idle = time.monotonic() - _last_poll["at"]
        # A persistent board doesn't count idle time: it was started to
        # outlive the session that opened it.
        limit = 0 if os.environ.get("DASHBOARD_PERSIST") == "1" else EXIT_AFTER
        if limit and idle > limit:
            since = f"{idle / 60:.0f}m" if idle >= 60 else f"{idle:.0f}s"
            shutdown(f"nobody polled in {since} — exiting")
        # An unwatched board costs a build a minute instead of one every few
        # seconds. The next poll wakes the thread through `touch()`, so the
        # first thing a returning viewer sees is at most one build old.
        _wake.wait(REFRESH if watched() else IDLE_REFRESH)
        _wake.clear()


def touch():
    """Something changed the world the page describes; rebuild without waiting."""
    _wake.set()


def cached_state():
    """The snapshot the refresher last finished. Waits only for the first one."""
    if not _built.wait(FIRST_BUILD_TIMEOUT):
        raise RuntimeError(
            f"no state built in {FIRST_BUILD_TIMEOUT:.0f}s — is `bd` answering in {ROOT}?")
    return _snapshot["data"]


class Handler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        # The page is always the board's own, whatever checkout is viewed: a
        # switch re-points ROOT at another project, and serving its page would
        # strand the tab bar with no way back. HARNESS never moves on switch.
        super().__init__(*a, directory=str(HARNESS / "dashboard"), **kw)

    def do_POST(self):
        # The page can only ask for a task by name; the command behind that name
        # lives in dashboard.toml and nothing in the request reaches a shell.
        if self.path.startswith("/run/"):
            body = json.dumps(start_task(self.path[len("/run/"):].split("?")[0])).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            # A run changes what the page should show, so don't make it wait out
            # the cache before it finds out.
            touch()
            return
        # The board's own writes. The id and lane are validated inside, the
        # same way a work-tree path is checked against git status below.
        if self.path.startswith("/beads/"):
            action = self.path[len("/beads/"):].split("?")[0]
            data = read_json(self)
            if action == "create":
                result = create_bead(data)
            elif action == "move":
                result = move_bead(data)
            elif action == "update":
                result = update_bead(data)
            elif action == "close":
                result = close_bead(data)
            else:
                return self.send_error(404)
            self.send_json(result)
            touch()
            return
        if self.path.startswith("/worktree/"):
            action = self.path[len("/worktree/"):].split("?")[0]
            data = read_json(self)
            if action == "pull":
                # The pull takes no arguments: its body is ignored, so a
                # non-object there stays a pull like /beads/ stays strict.
                result = pull()
            elif not isinstance(data, dict):
                result = {"ok": False, "error": "bad request"}
            elif action == "commit":
                result = commit(data.get("message", ""), bool(data.get("amend")))
            elif action not in ("stage", "unstage", "revert", "reveal", "vscode"):
                # The action is judged before the path: an unknown action is a
                # 404 whatever the path says, so an old page's new button reads
                # as unknown rather than as a vanished file.
                return self.send_error(404)
            else:
                path = data.get("path", "")
                if not isinstance(path, str):
                    path = ""
                if path not in worktree_paths():
                    # Plain words, not a code: the row is gone because the tree
                    # moved under the board, and the next refresh repaints it.
                    label = path or "that path"
                    result = {"ok": False, "error": (
                        f"{label} has no uncommitted changes any more — "
                        "the board will catch up on its next refresh")}
                elif action == "stage":
                    stage_file(path)
                    result = {"ok": True}
                elif action == "unstage":
                    unstage_file(path)
                    result = {"ok": True}
                elif action == "revert":
                    result = {"ok": revert_file(path)}
                elif action == "reveal":
                    reveal_file(path)
                    result = {"ok": True}
                elif action == "vscode":
                    open_in_vscode(path)
                    result = {"ok": True}
            self.send_json(result)
            touch()
            return
        if self.path.startswith("/dashboards/"):
            # One server, re-pointed: the request names a checkout off the
            # switch allowlist and the same page repaints as its board.
            action = self.path[len("/dashboards/"):].split("?")[0]
            if action == "switch":
                self.send_json(switch_root(read_json(self)))
                return
            return self.send_error(404)
        self.send_error(404)

    def do_GET(self):
        if urlparse(self.path).path == "/identity":
            return self.send_json(_bound_port["identity"])
        if self.path.startswith("/state.json"):
            # A poll is the only evidence anyone is watching. Recording it before
            # the wake means the refresher re-reads a fresh `_last_poll`, so the
            # build it starts is already on the watched cadence.
            was_idle = not watched()
            _last_poll["at"] = time.monotonic()
            if was_idle:
                touch()
            return self.send_json(cached_state())
        if urlparse(self.path).path in ("/dashboards", "/dashboards/"):
            # No request input reaches the filesystem: the answer is the
            # cached peer list, whatever the query string says.
            return self.send_json(cached_peers())
        if self.path.startswith("/diff"):
            wanted = unquote(parse_qs(urlparse(self.path).query).get("path", [""])[0])
            result = diff_for(wanted)
            if result is None:
                return self.send_error(404)
            return self.send_json(result)
        # One harness file, read when a node is opened rather than on every poll.
        # The id is looked up in the table the diagram was built from; a path in
        # the request is never joined to anything, so there is nothing to escape.
        if self.path.startswith("/harness/"):
            wanted = unquote(self.path[len("/harness/"):].split("?")[0])
            if not _harness_files:
                cached_state()
            path = _harness_files.get(wanted)
            try:
                body = path.read_text(errors="ignore") if path else None
            except OSError:
                # Deleted between the poll that drew the node and the click that
                # opened it. Missing, not broken.
                body = None
            if body is None:
                return self.send_error(404)
            return self.send_json({"id": wanted, "body": body})
        # Project-owned static files from dashboard-assets/, allowlisted by the
        # [assets] table. A path the toml never validated 404s, whatever it is.
        if urlparse(self.path).path.startswith("/assets/"):
            rel = unquote(urlparse(self.path).path[len("/assets/"):])
            got = asset_body(rel)
            if got is None:
                return self.send_error(404)
            content_type, data = got
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        super().do_GET()

    def send_json(self, payload):
        body = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass  # a polling dashboard would otherwise print a line every two seconds


def is_serving(port):
    with socket.socket() as probe:
        probe.settimeout(0.4)
        return probe.connect_ex(("127.0.0.1", port)) == 0


# Who holds a port, written by the server that binds it. Without this a second
# project running this harness sees 7391 occupied, reports "already serving",
# and hands the user a link to a different project's board — the failure looks
# exactly like success, which is the worst kind.
def claim_file(port):
    return Path(f"/tmp/{prefix()}-dashboard-{port}.json")


def holder(port):
    """The checkout serving this port, or None if it's free or unclaimed."""
    if not is_serving(port):
        return None
    try:
        return json.loads(claim_file(port).read_text()).get("root")
    except Exception:
        return "unknown"


# Every board knows about every other board. Two sources: the port claim files
# in /tmp (each serving dashboard writes one — see claim_file) and the sibling
# checkouts beside this one (a board nobody has opened yet has no claim).
# Rebuilt at most once a minute — port probes and directory scans on every
# poll is what once made the server fall behind its own polling.
_peers = {"at": 0.0, "data": None}
PEERS_TTL = 60.0


def cached_peers():
    if _peers["data"] is None or time.time() - _peers["at"] > PEERS_TTL:
        _peers["data"] = build_peers()
        _peers["at"] = time.time()
    return _peers["data"]


def sibling_name(root):
    """The display name for a checkout that isn't this one. Its dashboard.toml
    says, else its directory does — all guarded, since it is someone else's
    file and may be missing or torn mid-write."""
    try:
        with open(Path(root) / "dashboard.toml", "rb") as f:
            doc = tomllib.load(f)
        project = doc.get("project") if isinstance(doc, dict) else None
        name = project.get("name") if isinstance(project, dict) else None
        if isinstance(name, str) and name.strip():
            return name.strip()
    except Exception:
        pass
    return Path(root).name


def claim_port(path):
    """The port a claim filename names, or None. Claim files are
    `<prefix>-dashboard-<port>.json`; anything else is someone's scratch."""
    try:
        return int(Path(path).stem.rsplit("-", 1)[1])
    except ValueError:
        return None


def live_claims():
    """Every claim file in /tmp that still describes a running board: a root
    that exists and something answering on the claimed port. Anything else is
    a stale file from a board that died without cleaning up."""
    found = {}
    try:
        files = sorted(Path("/tmp").glob("*-dashboard-*.json"))
    except OSError:
        return found
    for f in files:
        port = claim_port(f)
        if port is None:
            continue
        try:
            claim = json.loads(f.read_text())
        except Exception:
            continue
        root = claim.get("root") if isinstance(claim, dict) else None
        if not root or not Path(root).is_dir():
            continue
        pid = claim.get("pid") if isinstance(claim, dict) else None
        if isinstance(pid, int):
            try:
                os.kill(pid, 0)
            except OSError:
                # Crashed without cleaning up (kill -9 leaves the claim
                # behind): the port may already serve someone else, so this
                # root must not be listed as live at their URL. A recycled pid
                # still slips through — identity, not just existence, would be
                # the full fix.
                continue
        if not is_serving(port):
            continue
        found[str(root)] = port
    return found


# The string this board's own page must contain before its peer tabs switch
# anywhere. The served page is always the board's own, whatever is viewed, so
# the marker is this board's capability — no target page is ever checked.
SWITCH_MARKER = "dashboards/switch"


def _is_checkout(d):
    """A directory that runs this harness, by copy or by reference: a copied
    install carries its own scripts/dashboard.py, a reference install the
    scripts/harness finder. The ledger is not required — a fresh `add --reference`
    project lists before its first bead exists."""
    if (d / "scripts" / "dashboard.py").is_file():
        return True
    # The current finder name, with the retired pre-rename one beside it:
    # scripts/h is recognised so an unmigrated tree still lists here,
    # until migrate converts its old finder or removes its shim.
    if (d / "scripts" / "harness").is_file():
        return True
    return (d / "scripts" / "h").is_file()


def sibling_roots():
    """The checkouts beside this one — children of the parent directory that
    run this same harness, copied or referenced. Sorted and capped: a home
    directory holds dozens of checkouts and the board only has room to name
    them."""
    try:
        children = sorted((d for d in ROOT.parent.iterdir()), key=lambda d: d.name)
    except OSError:
        return []
    return [d for d in children if d.is_dir() and _is_checkout(d)][:50]


def build_peers():
    """This board and every checkout beside it: live ones with ports, quiet
    ones without. Self is always in the list and always live — the board
    answering is proof enough it is serving."""
    claims = live_claims()
    siblings = sibling_roots()
    sibling_paths = {str(d) for d in siblings}
    switch_targets = sibling_paths | {str(ROOT)}
    # One read: the marker is this board's own capability, and every candidate
    # below is already a directory — siblings by construction, claims by
    # live_claims — so per peer only the allowlist is left to check.
    speaks = board_speaks_switch()
    own_port = _bound_port["port"]
    if own_port is None:
        own_port = claims.get(str(ROOT))
    by_root = {}
    for root, port in claims.items():
        by_root[root] = {
            "name": project_name() if root == str(ROOT) else sibling_name(root),
            "root": root,
            "port": port,
            "url": f"http://localhost:{port}/",
            "live": True,
            # Per-peer capability so the page greys out tabs the board cannot
            # land on instead of stranding them: anything off the switch
            # allowlist, or a board whose own page predates the marker.
            "switch_capable": speaks and root in switch_targets,
        }
    for d in siblings:
        if str(d) == str(ROOT) or str(d) in by_root:
            continue
        by_root[str(d)] = {
            "name": sibling_name(str(d)),
            "root": str(d),
            "port": None,
            "url": "",
            "live": False,
            "switch_capable": speaks and str(d) in switch_targets,
        }
    if str(ROOT) not in by_root:
        by_root[str(ROOT)] = {
            "name": project_name(),
            "root": str(ROOT),
            "port": own_port,
            "url": f"http://localhost:{own_port}/" if own_port else "",
            "live": True,
            "switch_capable": True,
        }
    peers = sorted(by_root.values(), key=lambda p: (p["name"].lower(), p["root"]))
    return {"self": str(ROOT), "peers": peers}


def board_speaks_switch():
    """Whether this board's own page offers peer tabs. Read once per peer
    build, not once per peer: the served page never depends on the target."""
    try:
        return SWITCH_MARKER in (HARNESS / "dashboard" / "index.html").read_text(errors="ignore")
    except OSError:
        return False


def switch_capable(root):
    """Whether `root` can be switched to: an existing checkout viewed through
    a board whose own page speaks switch. The target carries no page to check
    — the page is always this board's own."""
    try:
        if not Path(root).is_dir():
            return False
    except OSError:
        return False
    return board_speaks_switch()


def _repoint_memory(member, old_mem):
    """One system-diagram row with its memory path moved to the current checkout.
    Prefix-scoped rather than row-specific, so a memory row added tomorrow
    moves without anyone touching this."""
    pattern, origin, role, *cap = member
    if isinstance(pattern, str) and pattern.startswith(old_mem):
        pattern = str(MEMORY_DIR) + pattern[len(old_mem):]
    return (pattern, origin, role, *cap)


def _publish_project_env():
    """Hand children the viewed checkout. Unconditional: a board started
    directly carries no HARNESS_PROJECT until its first switch."""
    os.environ["HARNESS_PROJECT"] = str(ROOT)
    os.environ["HARNESS_ROOT"] = str(HARNESS)


def switch_root(payload):
    """Re-point this server at another checkout and rebuild there. Nothing
    spawns — the same page repaints as that project's board on the next poll.
    The claim stays as bound: the server still belongs to the checkout that
    started it, so `down` there reaches it however it is showing. Anything
    off the allowlist leaves all state untouched."""
    global ROOT, HARNESS, harness_script, _prefix, MEMORY_DIR, SYSTEM
    if not isinstance(payload, dict):
        return {"ok": False, "error": "bad request"}
    root = payload.get("root")
    root = root.strip() if isinstance(root, str) else ""
    if not root:
        return {"ok": False, "error": "root is empty"}
    if root == str(ROOT):
        _publish_project_env()
        return {"ok": True}
    if root not in {str(d) for d in sibling_roots()}:
        return {"ok": False, "error": "unknown checkout"}
    if not switch_capable(root):
        return {"ok": False, "error": "checkout does not support switching"}
    with _state_lock:
        old_mem = str(MEMORY_DIR)
        # Re-resolved, not just re-pointed: harness_script closes over the old
        # root, so the run button would keep running the old checkout's scripts.
        ROOT, HARNESS, harness_script = harness_paths.resolve(Path(root), HARNESS, env=False)
        # Children (brief, verify, task buttons) read the project from the
        # environment, so every switch hands them the viewed checkout — not
        # only a dispatched board that already carried one. A board started
        # directly (`dashboard.py up`, no env) describes the starter until
        # this runs.
        _publish_project_env()
        _prefix = None
        MEMORY_DIR = Path.home() / ".claude/projects" / str(ROOT).replace("/", "-") / "memory"
        SYSTEM = [(name, blurb, [_repoint_memory(m, old_mem) for m in members])
                  for name, blurb, members in SYSTEM]
        # Per-root caches, dropped so nothing leaks across projects: the bead
        # prefix, the peer list, the verify key, the budget and the stale count
        # all describe the old checkout. _catalog stays — keyed by path
        # already — with _built, which is not per-root.
        _peers["data"] = None
        _verify["key"] = None
        _budget["data"] = None
        _stale["at"] = 0.0
        # The deploy cache and its hot poll describe the old checkout's ref.
        _vercel["data"] = None
        _vercel["head"] = ""
        _vercel["at"] = 0.0
        _vercel_boost["until"] = 0.0
        # Run history belongs to the old checkout. The generation moves too, so
        # a run pressed over there that finishes over here lands nowhere.
        _runs.clear()
        _run_gen["n"] += 1
        # The table itself resets to defaults before the forced re-read: an
        # invalid toml over there keeps last-good values by design, and those
        # must not leak across as this checkout's buttons and verdict.
        with _toml_lock:
            _toml["mtime"] = None
            # Defaults, never None: a read landing between here and the
            # forced re-read must serve buttons, not crash on them.
            _toml["tasks"] = dict(DEFAULT_TASKS)
            _toml["name"] = None
            _toml["verdict"] = DEFAULT_VERDICT
            _toml["theme"] = dict(DEFAULT_THEME)
            _toml["board"] = {"hidden": [], "order": []}
            _toml["assets"] = {"css": [], "js": []}
    touch()
    return {"ok": True}


def stop_serving(force=False):
    """Stop this checkout's dashboards, all of them. Idempotent: a session that
    ends with no server running is the normal case, not an error. A persistent
    board (DASHBOARD_PERSIST=1 at serve time) survives this — it was started
    to outlive sessions — unless `force` says otherwise. Every board is
    visited before reporting, so a second board is never left running behind
    a success message about the first.

    Matched on the claim's root, not its filename prefix: a switched server
    answers for another checkout but still belongs to the one that started
    it, so `down` there reaches it however it is showing."""
    stopped, refused, persistent = [], [], False
    try:
        files = sorted(Path("/tmp").glob("*-dashboard-*.json"))
    except OSError:
        files = []
    for f in files:
        port = claim_port(f)
        if port is None:
            continue
        try:
            claim = json.loads(f.read_text())
        except Exception:
            continue
        if not isinstance(claim, dict) or claim.get("root") != str(ROOT):
            continue
        pid = claim.get("pid")
        if type(pid) is not int or pid <= 0 or not is_serving(port):
            continue
        if claim.get("persist") and not force:
            persistent = True
            continue
        # A stale claim can name a recycled pid while somebody else owns the
        # port. Prove this listener holds the same launch identity before kill.
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/identity", timeout=1) as r:
                identity = json.load(r)
            if not claim.get("token") or identity != {
                    "root": claim["root"], "pid": pid, "token": claim["token"]}:
                raise ValueError("identity mismatch")
        except Exception:
            refused.append(port)
            continue
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            # Already gone, and the claim file outlived it. Clear the stale
            # claim so the next `up` does not read the port as taken.
            f.unlink(missing_ok=True)
            continue
        stopped.append(port)
    if refused:
        prefix = f"stopped the dashboard on {', '.join(map(str, stopped))}; " if stopped else ""
        return (prefix + f"refused to stop dashboard on {', '.join(map(str, refused))}: "
                "process ownership could not be verified; stop older boards in "
                "the session that launched them, then restart" +
                ("; a persistent board is still running" if persistent else ""))
    if stopped and persistent:
        names = ", ".join(map(str, stopped))
        return (f"stopped the dashboard on {names} — a persistent board is "
                f"still running (`down --force` to stop it)")
    if stopped:
        return f"stopped the dashboard on {', '.join(map(str, stopped))}"
    if persistent:
        return "dashboard is persistent — `down --force` to stop it"
    return "no dashboard running"


def free_port(start):
    """This checkout's port: the one it already holds, else the first free one
    from `start`. Stable across restarts, so the link stays the same all day."""
    for port in range(start, start + 20):
        who = holder(port)
        if who in (None, str(ROOT)):
            return port
    raise SystemExit(f"no free port in {start}–{start + 19}")


def wait_until_serving(port, timeout=5.0):
    """True once something answers on `port`. A just-spawned child needs a
    moment to bind, and the alternative to waiting for it is handing over a
    link before anyone knows whether it resolves."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if is_serving(port):
            return True
        time.sleep(0.1)
    return False


def write_snapshot():
    # Path and build under one lock: ROOT must not move between them, or the
    # snapshot lands in a checkout whose board it doesn't describe.
    with _state_lock:
        data = state(fast=True)
        # The snapshot lives with the board that started (BOARD_ROOT), never
        # inside a viewed project: a switch re-points ROOT at another checkout,
        # and the Stop hook must not create a dashboard/ dir there — and never
        # in HARNESS, which is template/ when dispatched. Unswitched
        # (BOARD_ROOT == ROOT) this is the same path as before.
        out = BOARD_ROOT / "dashboard/state.json"
        out.parent.mkdir(exist_ok=True)
        out.write_text(json.dumps(data, indent=2))
    return out


# The dashboard opens in Claude Code's own browser pane and nowhere else. Two
# reasons it is worth enforcing rather than suggesting: the pane is the only
# browser the agent can see into — it can read the page, screenshot it, and
# check its own work — and a system browser puts the board behind whatever
# window the human was already in, where it goes unread. Nothing here shells out
# to `open`; instead the port is published two ways, and both point at the pane.
LAUNCH_NAME = "harness-dashboard"


def write_launch_config(port):
    """Publish the live port as a `.claude/launch.json` entry, so the agent's
    `preview_start` can find the board by name however the port landed.

    An entry with a url and no command attaches to the server already running
    rather than starting a second one. The port moves between checkouts and
    across restarts, so this is rewritten on every bind — a stale entry points
    the pane at someone else's dashboard, which is worse than no entry at all.
    Beside the board that started (BOARD_ROOT), never the viewed checkout,
    which must gain no files.
    """
    path = BOARD_ROOT / ".claude/launch.json"
    config = {"version": "0.0.1", "configurations": []}
    if path.exists():
        try:
            existing = json.loads(path.read_text())
        except (json.JSONDecodeError, OSError):
            # Hand-edited into something unreadable: say so and keep serving.
            # A dashboard with no launch entry still works, the agent just has
            # to navigate to the printed URL by hand. Bailing out rather than
            # overwriting, because whatever is in there is someone's, and this
            # runs from a hook at the end of every turn.
            print(f"! {path} is not readable JSON — leaving it alone")
            return
        # Valid JSON of the wrong shape is the same situation, and it has to be
        # checked before `.get`: a top-level list parses fine and then raises
        # AttributeError, out of a hook, on every invocation until a human
        # notices.
        if not isinstance(existing, dict) or not isinstance(
                existing.get("configurations"), list):
            print(f"! {path} is not a launch config — leaving it alone")
            return
        config = existing
    # `isinstance` first, because an entry that isn't an object is someone
    # else's problem to fix and `.get` on it is this hook crashing every turn.
    # Left in place rather than dropped: this function's business is one entry.
    config["configurations"] = [c for c in config["configurations"]
                                if not isinstance(c, dict)
                                or c.get("name") != LAUNCH_NAME]
    config["configurations"].append({
        "name": LAUNCH_NAME,
        "url": f"http://localhost:{port}",
        "port": port,
    })
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(config, indent=2) + "\n")


# Portside (the menubar app for this machine's servers) gives every listener a
# stable one-word name and answers it at <alias>.local, so the board has a name
# worth saying out loud instead of a port worth forgetting. Read-only, and best
# effort: the map is a cache the app republishes every few seconds, so a
# dashboard that just started has no entry yet, and that is not an error.
PORTSIDE_ALIASES = Path.home() / ".portside/aliases.json"


def portside_alias(port):
    """This dashboard's Portside name, or None.

    Matched on the launch directory as well as the port. The map is only as
    fresh as the last scan, and a port this checkout just took may still be
    recorded against whatever held it before — naming the board after someone
    else's server is worse than not naming it.
    """
    try:
        aliases = json.loads(PORTSIDE_ALIASES.read_text())
    except (OSError, ValueError):
        # ValueError rather than JSONDecodeError: this file belongs to another
        # program, and the read can land mid-write. Bad UTF-8 raises
        # UnicodeDecodeError — a ValueError, not an OSError — and a nicety that
        # takes the Stop hook down every turn is not a nicety.
        return None
    if not isinstance(aliases, dict):
        return None
    for alias, server in aliases.items():
        if not isinstance(server, dict):
            continue
        if str(server.get("port")) == str(port) and server.get("directory") == str(ROOT):
            return alias
    return None


def announce(url, note):
    """Hand the link over. Printed rather than opened, because the only thing
    that can open Claude Code's browser pane is the agent reading this line —
    hook output is context, so the instruction travels with the URL."""
    print(f"harness dashboard → {url}   ({note})")
    alias = portside_alias(urlparse(url).port)
    if alias:
        print(f"portside calls it {alias} → http://{alias}.local")
    print(f"open it in Claude Code's browser pane — preview_start "
          f"{LAUNCH_NAME}, or navigate to {url}. Not the system browser.")


CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"

# The states `shot` can photograph beyond the default view it always could.
# Hover and focus content — the gate popover, the pulse tip, the lane stage
# tips — can never be triggered by headless Chrome on its own, so the page
# honours `?shot=<name>` (see SHOT_ACTIONS in dashboard/index.html): after the
# first poll paints, the matching UI is opened the same way a hover or press
# would open it, and a .shot class holds the CSS-only tips open. Click-driven
# UI (the commit composer, the file menu) is opened with a real click instead.
# These names are the only ones the CLI accepts, and one png is written per
# state, so the review packet carries them all.
SHOT_STATES = ("gate", "pulse", "review", "staging", "commit", "filemenu", "peers",
               "peers-far", "peers-busy", "peers-lone", "peers-midscroll", "peers-focus")

# The peer-tab states need more than the page's own capture hook: a lone
# board, an overflowing row, and a switch in flight are server conditions,
# not hover content. `shot` stages each one on a throwaway fixture server —
# real server code serving a scratch checkout tree under .tmp, so the tabs
# photographed are the tabs the endpoints describe. The served page is the
# template's plus a scratch-only driver (never shipped) that performs the
# gesture headless Chrome cannot: opening the popover, scrolling the row,
# focusing a tab. The busy capture cannot be a genuine switchPeer flight:
# virtual time runs the fetch and the rebuild to completion before the
# capture lands, so the png would be a settled row mislabeled busy. The
# driver holds the identical in-flight DOM instead — the pressed tab keeps
# its root and name under aria-busy while the whole row reads inert, exactly
# what switchPeer and the starting branch of peerGroup render — re-applied
# every pass so a later tick cannot repaint the settled row first.
PEER_SHOT_STATES = ("peers-far", "peers-busy", "peers-lone", "peers-midscroll", "peers-focus")

# Twelve quiet siblings beside the serving board: enough to overflow the tab
# row at capture width, so the scroll states have somewhere to go. The
# serving board sorts last, so its pressed tab sits at the far end.
PEER_SHOT_SIBLINGS = ("alpha", "beacon", "cinder", "drift", "ember", "flint",
                       "grove", "harbor", "inlet", "jetty", "kelp", "lima")
PEER_SHOT_SERVING = "mothership"
PEER_SHOT_LONE = "lone board"

# Scratch-only capture driver, appended to the fixture page copy served for
# the peer states above. Headless Chrome can load the page but cannot press,
# scroll, or focus it, so this performs the one user gesture each state needs
# once the first poll has painted. The product page is untouched: this rides
# on the fixture copy alone, and dispatches on the same ?shot= name the
# capture URL carries. The busy hold mirrors switchPeer plus the starting
# branch of peerGroup attribute for attribute — the pressed tab keeps its
# root and name under aria-busy while every tab reads inert — with no fetch
# for virtual time to settle first. The guard below is built from
# PEER_SHOT_STATES, not a second literal to drift.
PEER_SHOT_DRIVER = """<script>
(function () {
  var want = new URLSearchParams(location.search).get('shot') || '';
  if (PEER_SHOT_NAMES.indexOf(want) < 0) return;
  var busyRoot = null;
  function holdBusy() {
    var seg = document.getElementById('peerSeg');
    if (!seg) return;
    var tabs = seg.querySelectorAll('button');
    if (!busyRoot) {
      for (var i = 0; i < tabs.length; i++) {
        if (tabs[i].hasAttribute('data-peer-root') &&
            tabs[i].getAttribute('aria-checked') !== 'true' &&
            tabs[i].getAttribute('aria-disabled') !== 'true') {
          busyRoot = tabs[i].getAttribute('data-peer-root');
          break;
        }
      }
      if (!busyRoot) return;
    }
    for (var j = 0; j < tabs.length; j++) {
      tabs[j].setAttribute('aria-disabled', 'true');
      tabs[j].tabIndex = -1;
    }
    for (var k = 0; k < tabs.length; k++) {
      if (tabs[k].getAttribute('data-peer-root') === busyRoot) {
        tabs[k].setAttribute('aria-busy', 'true');
        tabs[k].setAttribute('aria-checked', 'false');
        tabs[k].tabIndex = 0;
      }
    }
  }
  var done = false;
  var wait = setInterval(function () {
    if (done) return;
    if (document.documentElement.getAttribute('data-board-ready') !== 'true') return;
    var toggle = document.getElementById('metaToggle');
    if (!toggle) return;
    if (toggle.getAttribute('aria-expanded') !== 'true') { toggle.click(); return; }
    var seg = document.getElementById('peerSeg');
    if (!seg || !seg.querySelector('button')) return;
    // Held, not finished: a later tick repaints the settled row before the
    // capture lands, so the in-flight treatment is re-applied every pass.
    if (want === 'peers-busy') { holdBusy(); return; }
    done = true;
    clearInterval(wait);
    if (want === 'peers-far') seg.scrollLeft = seg.scrollWidth;
    else if (want === 'peers-midscroll') seg.scrollLeft = (seg.scrollWidth - seg.clientWidth) / 2;
    else if (want === 'peers-focus') {
      var buttons = seg.querySelectorAll('button');
      buttons[Math.min(5, buttons.length - 1)].focus();
    }
  }, 100);
})();
</script>""".replace(
    "PEER_SHOT_NAMES",
    "[" + ", ".join("'%s'" % s for s in PEER_SHOT_STATES) + "]",
)


def _peer_shot_source_page():
    """The template page the fixture servers serve. The template copy when
    this checkout has one (development), else the installed page beside this
    file — installed projects have no `template/` dir, and the fixture must
    stage alike from either copy."""
    here = Path(__file__).resolve()
    checkout = here.parent.parent
    if checkout.name == "template":
        return checkout / "dashboard" / "index.html"
    template_page = checkout / "template" / "dashboard" / "index.html"
    if template_page.is_file():
        return template_page
    return checkout / "dashboard" / "index.html"


def _write_peer_shot_checkout(parent, name, page):
    """One scratch checkout: a harness marker, a project name, and the served
    page. Quiet (no server) unless shot starts one on it."""
    root = parent / re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    (root / "scripts").mkdir(parents=True, exist_ok=True)
    (root / "scripts" / "dashboard.py").write_text("# peer-shot fixture checkout\n")
    (root / "dashboard").mkdir(exist_ok=True)
    (root / "dashboard" / "index.html").write_text(page)
    (root / "dashboard.toml").write_text(f'[project]\nname = "{name}"\n')
    return root


def _start_peer_shot_server(root, port):
    """Serve a fixture checkout on `port`. Patched the way the board probe's
    fixtures are: hermetic peer discovery, so no ambient live board leaks
    into the capture; a claim file outside the ambient glob, so the fixture
    leaks nothing back (live_claims only ever globs `*-dashboard-*.json`);
    no launch config or announcements; a short idle death if the capturer
    never comes back for it."""
    code = (
        "import importlib.util, sys\n"
        "from pathlib import Path\n"
        f"spec = importlib.util.spec_from_file_location('peer_shot_fixture', {str(Path(__file__).resolve())!r})\n"
        "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n"
        f"m.ROOT = Path({str(root)!r})\n"
        "m.prefix = lambda: 'peerfix'\n"
        "m.live_claims = lambda: {}\n"
        "m.claim_file = lambda port: Path(f'/tmp/peerfix-shot-{port}.json')\n"
        "m.write_launch_config = lambda port: None\n"
        "m.announce = lambda *args: None\n"
        f"sys.argv = ['dashboard.py', 'serve', '--port', '{port}']\n"
        "m.main()\n"
    )
    env = dict(os.environ, DASHBOARD_EXIT_AFTER="180")
    return subprocess.Popen([sys.executable, "-c", code], cwd=str(root),
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)


def _stop_peer_shot_server(proc, port):
    try:
        proc.terminate()
        proc.wait(timeout=5)
    except Exception:
        try:
            proc.kill()
            proc.wait(timeout=5)
        except Exception:
            pass
    # The server unlinks its own claim on the way down; this is the backstop
    # for a kill that skipped it. Named to miss the ambient glob, like the
    # fixture's own claim.
    Path(f"/tmp/peerfix-shot-{port}.json").unlink(missing_ok=True)


def _capture_one(url, out, width, height, name):
    """One headless capture under the dashboard's readiness contract: the
    board painted, the shot hook ran, and the pixels are not blank."""
    # A budget rather than a sleep: the page paints once its first poll lands,
    # and virtual time runs it forward without waiting in real seconds.
    # run-all-compositor-stages-before-draw so a popover opened by the
    # ?shot hook is painted, not just in the DOM, when the capture lands.
    Path(out).unlink(missing_ok=True)
    result = subprocess.run([CHROME, "--headless", "--disable-gpu", "--hide-scrollbars", "--dump-dom",
                    f"--window-size={width},{height}", f"--screenshot={out}",
                    "--virtual-time-budget=2500",
                    # At final state for the capture: the sheet slides up
                    # over 0.44s and virtual time can photograph it mid-way.
                    "--force-prefers-reduced-motion",
                    "--run-all-compositor-stages-before-draw", url],
                   capture_output=True, text=True)
    view = name or 'the default view'
    if result.returncode != 0:
        reject_screenshot(out, f"Chrome capture failed for {view} (exit {result.returncode})")
    if not Path(out).exists():
        reject_screenshot(out, f"Chrome wrote nothing for {view}")
    if 'data-board-ready="true"' not in result.stdout or (
            name and f'data-shot-ready="{name}"' not in result.stdout):
        reject_screenshot(out, f"invalid screenshot for {view}: the board did not finish painting; retry after it loads")
    problem = screenshot_problem(out)
    if problem:
        reject_screenshot(out, f"invalid screenshot for {view}: {problem}; retry after the board finishes loading")
    return out


def _shot_peer_state(state, out, width, height):
    """Stage one PEER_SHOT_STATES capture on a throwaway fixture server and
    photograph it. Lone is a single checkout; the rest share an overflowing
    crowd, each with its own gesture from the scratch driver."""
    # Staged beside the board that started (BOARD_ROOT) — not the viewed
    # checkout, which a switch re-points ROOT at, and not HARNESS, which is
    # template/ when dispatched — so the fixtures never land where viewed.
    scratch = BOARD_ROOT / ".tmp" / "peer-shot-fixtures" / state
    shutil.rmtree(scratch, ignore_errors=True)
    page = _peer_shot_source_page().read_text()
    head, sep, tail = page.rpartition("</body>")
    page = head + PEER_SHOT_DRIVER + "\n" + sep + tail
    parent = scratch / "parent"
    if state == "peers-lone":
        root = _write_peer_shot_checkout(parent, PEER_SHOT_LONE, page)
    else:
        root = _write_peer_shot_checkout(parent, PEER_SHOT_SERVING, page)
        for name in PEER_SHOT_SIBLINGS:
            _write_peer_shot_checkout(parent, name, page)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    proc = _start_peer_shot_server(root, port)
    try:
        if not wait_until_serving(port, timeout=10):
            raise ScreenshotError(f"the {state} fixture gave no server on {port} — "
                    "retry the shot; the fixture stages under .tmp/peer-shot-fixtures "
                    "on an ephemeral port")
        try:
            with urllib.request.urlopen(f"http://localhost:{port}/state.json",
                                        timeout=FIRST_BUILD_TIMEOUT + 5) as r:
                r.read()
        except Exception as e:
            raise ScreenshotError(f"the {state} fixture gave no state in "
                    f"{FIRST_BUILD_TIMEOUT + 5:.0f}s, so there is nothing to photograph: {e} — "
                    "retry the shot")
        return _capture_one(f"http://localhost:{port}/?shot={state}", out, width, height, state)
    finally:
        _stop_peer_shot_server(proc, port)
        shutil.rmtree(scratch, ignore_errors=True)


def screenshot_problem(path):
    """Check actual screenshot pixels; an all-background PNG can be large."""
    try:
        data = Path(path).read_bytes()
        if data[:8] != b"\x89PNG\r\n\x1a\n":
            return "capture is not a PNG"
        pos, compressed, header = 8, bytearray(), None
        while pos + 12 <= len(data):
            size, kind = struct.unpack(">I4s", data[pos:pos + 8])
            chunk = data[pos + 8:pos + 8 + size]
            if kind == b"IHDR":
                header = struct.unpack(">IIBBBBB", chunk)
            elif kind == b"IDAT":
                compressed.extend(chunk)
            pos += size + 12
        if not header:
            return "PNG has no image header"
        width, height, depth, color, compression, filtering, interlace = header
        if not width or not height or depth != 8 or color not in (2, 6) or any((compression, filtering, interlace)):
            return "PNG uses an unsupported pixel format"
        channels = 3 if color == 2 else 4
        stride = width * channels
        raw = zlib.decompress(compressed)
        if len(raw) != height * (stride + 1):
            return "PNG has incomplete image data"
        previous = bytearray(stride)
        colors = Counter()
        sample = max(1, width * height // 65536)
        for y in range(height):
            start = y * (stride + 1)
            mode = raw[start]
            row = bytearray(raw[start + 1:start + 1 + stride])
            if mode not in range(5):
                return "PNG has an invalid row filter"
            for x in range(stride):
                left = row[x - channels] if x >= channels else 0
                up = previous[x]
                corner = previous[x - channels] if x >= channels else 0
                if mode == 1:
                    predictor = left
                elif mode == 2:
                    predictor = up
                elif mode == 3:
                    predictor = (left + up) // 2
                elif mode == 4:
                    p = left + up - corner
                    distances = (abs(p - left), abs(p - up), abs(p - corner))
                    predictor = (left, up, corner)[distances.index(min(distances))]
                else:
                    predictor = 0
                row[x] = (row[x] + predictor) & 255
            for x in range((-y * width) % sample, width, sample):
                offset = x * channels
                rgb = tuple(v // 16 for v in row[offset:offset + 3])
                if channels == 4 and row[offset + 3] == 0:
                    rgb = (15, 15, 15)
                colors[rgb] += 1
            previous = row
        total = sum(colors.values())
        if not total or max(colors.values()) / total > 0.99:
            return "capture is blank or nearly blank (over 99% background pixels)"
    except (OSError, ValueError, struct.error, zlib.error) as e:
        return f"capture could not be read: {e}"
    return None


class ScreenshotError(RuntimeError):
    """A capture failed validation and must not enter the review packet."""


def reject_screenshot(path, message):
    Path(path).unlink(missing_ok=True)
    raise ScreenshotError(message)


def shot(path, port, width=900, height=1400, states=()):
    """Write a picture of the running dashboard, for the design review pass.

    The reviewing agent reads screenshots off disk, and a dashboard looked at in
    a browser pane leaves nothing behind — so the change nobody could photograph
    was the change nobody reviewed. Chrome headless renders the same page the
    server is already serving.

    With no states this photographs the page as it loads, exactly as before.
    With states — a subset of SHOT_STATES — it captures once per state, each
    with `?shot=<name>` in the URL, writing one png per state beside `path`
    (`board.png` + `gate` becomes `board-gate.png`). The peers-* states are
    staged first (see PEER_SHOT_STATES): each is photographed on its own
    throwaway fixture server, so no live board is needed for them.
    """
    if not Path(CHROME).exists():
        raise ScreenshotError(f"no Chrome at {CHROME} — install it or capture by hand")
    unknown = [s for s in states if s not in SHOT_STATES]
    if unknown:
        raise ScreenshotError(f"no such state: {', '.join(unknown)} "
                f"(try: {', '.join(SHOT_STATES)})")
    live_states = [s for s in states if s not in PEER_SHOT_STATES]
    if not states or live_states:
        if not is_serving(port):
            raise ScreenshotError(f"nothing serving on {port} — run `dashboard.py up` first")
        # Warmed on real time first. Chrome's virtual clock stops while a request is
        # outstanding, so against a server that hasn't built its first snapshot the
        # page's own poll spends the whole budget waiting — and the capture comes
        # back with a header, no board, and nothing to say it was photographed too
        # early. The design reviewer reads that as a blank page, which is worse than
        # no capture at all.
        try:
            with urllib.request.urlopen(f"http://localhost:{port}/state.json",
                                        timeout=FIRST_BUILD_TIMEOUT + 5) as r:
                r.read()
        except Exception as e:
            raise ScreenshotError(f"the dashboard on {port} gave no state in "
                    f"{FIRST_BUILD_TIMEOUT + 5:.0f}s, so there is nothing to photograph: {e}")
    base = Path(path)
    targets = [("", path)] if not states else [
        (s, str(base.with_name(f"{base.stem}-{s}{base.suffix or '.png'}")))
        for s in live_states]
    written = []
    for name, out in targets:
        url = f"http://localhost:{port}/" + (f"?shot={name}" if name else "")
        written.append(_capture_one(url, out, width, height, name))
    for state in states:
        if state in PEER_SHOT_STATES:
            out = str(base.with_name(f"{base.stem}-{state}{base.suffix or '.png'}"))
            written.append(_shot_peer_state(state, out, width, height))
    return written[0] if len(written) == 1 else "\n".join(written)


COMMANDS = ("up", "down", "serve", "snapshot", "shot")


def main():
    args = sys.argv[1:]
    # Bare flags are arguments to the default command, not a command. Anything
    # else that isn't in the table is a typo, and a typo that silently starts a
    # server is one nobody notices until they look for the thing they asked for.
    command = args[0] if args and not args[0].startswith("-") else "up"
    if command not in COMMANDS:
        raise SystemExit(f"{Path(__file__).name}: no such command: {command}\n"
                         f"  try: {', '.join(COMMANDS)}")

    if command == "snapshot":
        print(write_snapshot())
        return

    # What the SessionEnd hook calls. A dashboard exists to be looked at during
    # a session; one left running afterwards polls `bd` forever for an empty
    # room, and across a few projects that was the whole of this machine's
    # idle CPU. The server also times itself out (EXIT_AFTER) — this is the
    # tidy path, that is the backstop.
    if command == "down":
        # --force stops even a persistent board; without it one survives.
        print(stop_serving(force="--force" in args))
        return

    explicit_port = "--port" in args
    port = int(args[args.index("--port") + 1]) if explicit_port else free_port(PORT)

    # Named so `scripts/harness review` picks it up with the app's own captures.
    # Extra positionals name states (see SHOT_STATES): one png per state,
    # written beside the path. A first positional that names a state keeps
    # the default path, so `shot gate` captures just the gate popover.
    if command == "shot":
        pos = []
        i = 1
        while i < len(args):
            if args[i] == "--port":
                i += 2
                continue
            if args[i].startswith("-"):
                i += 1
                continue
            pos.append(args[i])
            i += 1
        if pos and pos[0] not in SHOT_STATES:
            target, states = pos[0], pos[1:]
        else:
            target, states = f"/tmp/{prefix()}-dashboard.png", pos
        try:
            print(shot(target, port, states=states))
        except ScreenshotError as e:
            raise SystemExit(str(e)) from None
        return

    # The default, and what both hooks call: leave a dashboard running at the
    # end of every turn, so the link handed to the user always resolves.
    # Detached and in a session of its own, or it dies with the hook that
    # started it.
    if command == "up":
        if holder(port) is not None:
            note = "already serving"
        else:
            log = open(f"/tmp/{prefix()}-dash.log", "a")
            # --port, or the child re-runs free_port() from scratch and can
            # pick a different one than the port just printed — two siblings
            # starting at once then both claim to have started on 7391, one
            # child dies binding it, and its parent has already handed over the
            # link. The process that binds must be told which port was chosen.
            # `serve`, explicitly: the child is the process that blocks, and
            # a child that inherited the backgrounding default would fork
            # again and again, each one handing off and exiting.
            subprocess.Popen([sys.executable, str(Path(__file__).resolve()),
                              "serve", "--port", str(port)],
                             cwd=ROOT, stdout=log, stderr=log,
                             stdin=subprocess.DEVNULL, start_new_session=True)
            # Watched rather than assumed. The child was pinned to this port
            # and has no second candidate, so a sibling that won the race
            # leaves it dead — and publishing the port would then persist a
            # link to nothing until some later `up` overwrites it.
            note = "started" if wait_until_serving(port) else ""
        if not note:
            print(f"! nothing came up on {port} — see " + f"/tmp/{prefix()}-dash.log")
        else:
            # Written here rather than left to the child: the hook output the
            # agent reads is this process's, and a launch entry that lands
            # after it is a `preview_start` that misses by a second.
            write_launch_config(port)
            announce(f"http://localhost:{port}/", note)
        write_snapshot()
        return

    os.chdir(ROOT)
    url = f"http://localhost:{port}/"

    # The bind is the only honest check: anything that asks first and binds
    # second loses the port in the gap between the two, and the hooks make that
    # gap easy to hit — `up` decides a port is free a moment before its own
    # child takes it. So try to take it, and read failure as "someone got here
    # first" rather than asking in advance.
    #
    # An explicitly named port is an instruction, not a starting point: wander
    # off it and the caller who asked for 9000 gets told about 9001. Only the
    # inferred port is allowed to keep looking.
    candidates = [port] if explicit_port else range(port, port + 20)
    srv = None
    for candidate in candidates:
        try:
            srv = http.server.ThreadingHTTPServer(("127.0.0.1", candidate), Handler)
            port = candidate
            break
        except OSError:
            # Ours, or unclaimed and therefore not ours to displace: either way
            # the dashboard the caller wanted is already there.
            if holder(candidate) in (str(ROOT), "unknown"):
                write_launch_config(candidate)
                announce(f"http://localhost:{candidate}/", "already running")
                return
            # Another checkout holds it. Keep looking.
    if srv is None:
        raise SystemExit(f"could not bind {port}" if explicit_port
                         else f"no free port in {port}–{port + 19}")

    url = f"http://localhost:{port}/"
    with srv:
        _bound_port["port"] = port
        _bound_port["claim"] = str(claim_file(port))
        # DASHBOARD_PERSIST=1 keeps this board past `down` and past an idle
        # hour: the claim says so, and the refresher stops counting idle.
        # For a board that watches several checkouts at once, not a session's.
        persist = os.environ.get("DASHBOARD_PERSIST") == "1"
        identity = {"root": str(ROOT), "pid": os.getpid(), "token": os.urandom(16).hex()}
        _bound_port["identity"] = identity
        _bound_port["persist"] = persist
        publish_claim()
        # `down` sends SIGTERM, whose default disposition kills the process
        # outright — past the `finally` below, leaving the claim file behind.
        signal.signal(signal.SIGTERM, lambda *_: shutdown("stopped"))
        write_launch_config(port)
        announce(url, "ctrl-c to stop")
        # Started before the first request, so the opening poll usually finds a
        # snapshot already waiting rather than paying for the build itself.
        threading.Thread(target=refresher, daemon=True).start()
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            print("\nstopped")
        finally:
            # Flagged first: the refresher must not put the claim back after
            # this unlink, which would resurrect a board that just stopped.
            with _claim_lock:
                _shutting["down"] = True
            claim = _bound_port["claim"]
            if claim is not None:
                Path(claim).unlink(missing_ok=True)


if __name__ == "__main__":
    main()
