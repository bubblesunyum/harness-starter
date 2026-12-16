#!/usr/bin/env python3
"""Exercise the dashboard pull contract against the server module.

    python3 scripts/test-dashboard-pull.py

Covers the bead's server half: a clean checkout behind its upstream
fast-forwards; a dirty tree is stashed, pulled, and put back (explicit
--rebase --autostash, so rebase.autoStash=false cannot turn it off); a
landed pull whose reapply clashes exits 0 yet reads as a failure via
the stash set, without git's own text; a commit conflict undoes itself
(abort reapplies the autostash, back where it was) instead of stranding
a rebase; a pre-existing rebase refuses and is kept; an undeterminable
rebase state refuses, and never aborts after the fact; a diverged checkout
without conflict rebases linear; untracked files refuse with git's reason
and the tree untouched, and never count as tracked edits; unmerged files
before the pull refuse clearly; a second concurrent pull is refused;
a real pull killed mid-rebase recovers the edits; a timeout kills the
process group (proved with a real spawned child) and names a kept or
dangling stash; a stash git cannot read refuses before the pull and never
reads as success after; request body values never reach the command.
Real throwaway git repos under .tmp/, no reliance on global git config.
"""

import importlib.util
import json
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent
REPO = SCRIPTS.parent
TEMPLATE = REPO / "template"
SCRATCH = REPO / ".tmp"
SCRATCH.mkdir(exist_ok=True)

spec = importlib.util.spec_from_file_location(
    "dashboard_server", TEMPLATE / "scripts" / "dashboard.py")
dashboard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dashboard)

GIT_ENV = {"GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1", "LC_ALL": "C"}


def git(cwd, *args, **kw):
    env = dict(os.environ, **GIT_ENV)
    home = kw.pop("home", None)
    if home is not None:
        env["HOME"] = str(home)
        env["GIT_CONFIG_GLOBAL"] = str(Path(home) / "gitconfig")
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True,
                          text=True, timeout=30, env=env, **kw)


def fresh_home(parent):
    home = parent / "home"
    home.mkdir(exist_ok=True)
    return home


def init_repo(path, home, branch="main"):
    (path).mkdir(parents=True, exist_ok=True)
    r = git(path, "init", home=home)
    assert r.returncode == 0, r.stderr
    git(path, "config", "user.name", "probe", home=home)
    git(path, "config", "user.email", "probe@example.com", home=home)
    git(path, "config", "commit.gpgsign", "false", home=home)
    git(path, "branch", "-M", branch, home=home)


def commit_file(repo, name, text, message, home):
    (repo / name).write_text(text)
    r = git(repo, "add", "--", name, home=home)
    assert r.returncode == 0, r.stderr
    r = git(repo, "-c", "user.name=probe", "-c", "user.email=probe@example.com",
            "-c", "commit.gpgsign=false", "commit", "-m", message, home=home)
    assert r.returncode == 0, r.stderr


def is_pull_argv(argv):
    return list(argv[:2]) == ["git", "pull"]


class PullFixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="pull-", dir=SCRATCH)
        self.addCleanup(self.temp.cleanup)
        self.work = Path(self.temp.name)
        self.home = fresh_home(self.work)
        self.saved_root = dashboard.ROOT
        self.addCleanup(self.restore_root)

    def restore_root(self):
        dashboard.ROOT = self.saved_root

    def make_remote_with_seed(self, text="v1\n"):
        remote = self.work / "remote.git"
        r = git(self.work, "init", "--bare", "remote.git", home=self.home)
        assert r.returncode == 0, r.stderr
        seed = self.work / "seed"
        init_repo(seed, self.home)
        commit_file(seed, "file.txt", text, "seed", self.home)
        r = git(seed, "remote", "add", "origin", str(remote), home=self.home)
        assert r.returncode == 0, r.stderr
        r = git(seed, "push", "-u", "origin", "main", home=self.home)
        assert r.returncode == 0, r.stderr
        git(self.work, "--git-dir", "remote.git", "symbolic-ref", "HEAD",
            "refs/heads/main", home=self.home)
        return remote, seed

    def clone(self, remote, name):
        dest = self.work / name
        r = git(self.work, "clone", "-b", "main", str(remote), name, home=self.home)
        assert r.returncode == 0, r.stderr
        git(dest, "config", "user.name", "probe", home=self.home)
        git(dest, "config", "user.email", "probe@example.com", home=self.home)
        git(dest, "config", "commit.gpgsign", "false", home=self.home)
        return dest

    def opposing(self, name="viewer"):
        remote, seed = self.make_remote_with_seed("base\n")
        viewer = self.clone(remote, name)
        commit_file(seed, "file.txt", "remote side\n", "remote change", self.home)
        self.assertEqual(git(seed, "push", "origin", "main", home=self.home).returncode, 0)
        commit_file(viewer, "file.txt", "local side\n", "local change", self.home)
        return viewer

    def use(self, repo):
        dashboard.ROOT = Path(repo)

    def stash_ids(self, repo):
        r = git(repo, "stash", "list", "--format=%H", home=self.home)
        assert r.returncode == 0, r.stderr
        return {l.strip() for l in r.stdout.splitlines() if l.strip()}


class StashIdsTests(PullFixture):
    def test_no_stash_reads_empty(self):
        remote, seed = self.make_remote_with_seed()
        viewer = self.clone(remote, "viewer")
        self.assertEqual(dashboard._stash_ids(viewer), set())

    def test_git_failure_raises(self):
        # Anything else is a failure the caller must not read as empty.
        with mock.patch.object(dashboard.subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess(
                ["git", "stash", "list"], 128, stdout="", stderr="fatal: boom")
            with self.assertRaises(RuntimeError):
                dashboard._stash_ids(self.work)

    def test_before_check_failure_refuses(self):
        remote, seed = self.make_remote_with_seed()
        viewer = self.clone(remote, "viewer")
        self.use(viewer)
        with mock.patch.object(dashboard, "_stash_ids",
                               side_effect=RuntimeError("stoned")):
            res = dashboard.pull()
        self.assertFalse(res["ok"])
        self.assertIn("cannot check the stash", res["error"])
        self.assertEqual(git(viewer, "stash", "list", home=self.home).stdout.strip(), "")

    def test_after_check_failure_is_never_success(self):
        # The pull landed, but the stash could not be compared: report it,
        # never claim the edits are back.
        viewer = self.pull_viewer_behind(1)
        self.use(viewer)
        with mock.patch.object(dashboard, "_new_stash_entries",
                               side_effect=RuntimeError("stoned")):
            res = dashboard.pull()
        self.assertFalse(res["ok"])
        self.assertIn("landed", res["error"])
        self.assertIn("could not be checked", res["error"])
        self.assertIn("git stash list", res["error"])

    def pull_viewer_behind(self, n, name="viewer"):
        remote, seed = self.make_remote_with_seed("v1\n")
        viewer = self.clone(remote, name)
        for i in range(n):
            commit_file(seed, "file.txt", f"v{i + 2}\n", f"change {i + 2}", self.home)
        self.assertEqual(git(seed, "push", "origin", "main", home=self.home).returncode, 0)
        self.use(viewer)
        return viewer


class TrackedEditsTests(PullFixture):
    def test_untracked_only_is_not_dirty(self):
        # Untracked files never ride the autostash, so they never count.
        remote, seed = self.make_remote_with_seed()
        viewer = self.clone(remote, "viewer")
        (viewer / "other.txt").write_text("untracked\n")
        self.assertFalse(dashboard._tracked_edits(viewer))
        (viewer / "file.txt").write_text("tracked dirt\n")
        self.assertTrue(dashboard._tracked_edits(viewer))

    def test_untracked_only_success_has_no_suffix(self):
        remote, seed = self.make_remote_with_seed("v1\n")
        viewer = self.clone(remote, "viewer")
        commit_file(seed, "file.txt", "v2\n", "second", self.home)
        self.assertEqual(git(seed, "push", "origin", "main", home=self.home).returncode, 0)
        (viewer / "other.txt").write_text("untracked\n")
        head = git(viewer, "rev-parse", "HEAD", home=self.home).stdout.strip()
        self.use(viewer)
        res = dashboard.pull()
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["summary"], "pulled 1 commit")
        self.assertNotEqual(git(viewer, "rev-parse", "HEAD", home=self.home).stdout.strip(), head)
        self.assertEqual((viewer / "other.txt").read_text(), "untracked\n")

    def test_tracked_check_failure_refuses(self):
        remote, seed = self.make_remote_with_seed()
        viewer = self.clone(remote, "viewer")
        self.use(viewer)
        with mock.patch.object(dashboard, "_tracked_edits",
                               side_effect=RuntimeError("stoned")):
            res = dashboard.pull()
        self.assertFalse(res["ok"])
        self.assertIn("cannot check tracked edits", res["error"])


class FastForwardTests(PullFixture):
    def test_behind_checkout_fast_forwards_with_git_output(self):
        remote, seed = self.make_remote_with_seed("v1\n")
        viewer = self.clone(remote, "viewer")
        commit_file(seed, "file.txt", "v2\n", "second", self.home)
        r = git(seed, "push", "origin", "main", home=self.home)
        assert r.returncode == 0, r.stderr
        self.use(viewer)
        res = dashboard.pull()
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["project"], viewer.name)
        self.assertIn("output", res)
        self.assertTrue(res["output"].strip(), res)
        self.assertEqual((viewer / "file.txt").read_text(), "v2\n")


class NoUpstreamTests(PullFixture):
    def test_checkout_without_upstream_reports_git_error(self):
        repo = self.work / "solo"
        init_repo(repo, self.home)
        commit_file(repo, "file.txt", "x\n", "one", self.home)
        self.use(repo)
        res = dashboard.pull()
        self.assertFalse(res["ok"])
        self.assertIn("no tracking information", res["error"], res)


class DirtyBehindTests(PullFixture):
    def behind_viewer_with_remote_file(self, dirt="local dirt\n"):
        # Remote adds a file the viewer lacks, so the pull fast-forwards
        # without touching the dirty file — autostash has nothing to clash.
        remote, seed = self.make_remote_with_seed("v1\n")
        viewer = self.clone(remote, "viewer")
        commit_file(seed, "remote.txt", "remote\n", "remote adds", self.home)
        self.assertEqual(git(seed, "push", "origin", "main", home=self.home).returncode, 0)
        (viewer / "file.txt").write_text(dirt)
        return viewer

    def test_unstaged_edit_behind_pulls_and_restores(self):
        viewer = self.behind_viewer_with_remote_file()
        self.use(viewer)
        res = dashboard.pull()
        self.assertTrue(res["ok"], res)
        self.assertEqual((viewer / "file.txt").read_text(), "local dirt\n")
        self.assertEqual((viewer / "remote.txt").read_text(), "remote\n")
        self.assertEqual(git(viewer, "stash", "list", home=self.home).stdout.strip(), "")
        self.assertIn("your uncommitted changes are back", res["summary"])

    def test_staged_edit_behind_pulls_and_restores(self):
        viewer = self.behind_viewer_with_remote_file("staged dirt\n")
        self.assertEqual(git(viewer, "add", "--", "file.txt", home=self.home).returncode, 0)
        self.use(viewer)
        res = dashboard.pull()
        self.assertTrue(res["ok"], res)
        self.assertEqual((viewer / "file.txt").read_text(), "staged dirt\n")
        self.assertEqual((viewer / "remote.txt").read_text(), "remote\n")
        self.assertEqual(git(viewer, "stash", "list", home=self.home).stdout.strip(), "")
        self.assertIn("your uncommitted changes are back", res["summary"])

    def test_deleted_file_behind_pulls_and_restores(self):
        viewer = self.behind_viewer_with_remote_file()
        (viewer / "file.txt").unlink()
        self.use(viewer)
        res = dashboard.pull()
        self.assertTrue(res["ok"], res)
        self.assertFalse((viewer / "file.txt").exists())
        self.assertEqual((viewer / "remote.txt").read_text(), "remote\n")
        self.assertEqual(git(viewer, "stash", "list", home=self.home).stdout.strip(), "")
        self.assertIn("your uncommitted changes are back", res["summary"])

    def test_dirty_up_to_date_keeps_summary(self):
        remote, seed = self.make_remote_with_seed("v1\n")
        viewer = self.clone(remote, "viewer")
        (viewer / "file.txt").write_text("local dirt\n")
        self.use(viewer)
        res = dashboard.pull()
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["summary"], "already up to date")
        self.assertEqual((viewer / "file.txt").read_text(), "local dirt\n")
        self.assertEqual(git(viewer, "stash", "list", home=self.home).stdout.strip(), "")


class DirtyDivergedTests(PullFixture):
    def test_dirty_diverged_rebases_and_restores(self):
        # Local and remote touch different files, so the rebase is clean
        # and the autostash pop restores the dirt.
        remote, seed = self.make_remote_with_seed("base\n")
        viewer = self.clone(remote, "viewer")
        commit_file(seed, "remote.txt", "remote\n", "remote adds", self.home)
        self.assertEqual(git(seed, "push", "origin", "main", home=self.home).returncode, 0)
        commit_file(viewer, "local.txt", "local\n", "local adds", self.home)
        (viewer / "file.txt").write_text("dirty\n")
        self.use(viewer)
        res = dashboard.pull()
        self.assertTrue(res["ok"], res)
        self.assertEqual((viewer / "file.txt").read_text(), "dirty\n")
        self.assertEqual((viewer / "remote.txt").read_text(), "remote\n")
        self.assertEqual((viewer / "local.txt").read_text(), "local\n")
        self.assertEqual(git(viewer, "stash", "list", home=self.home).stdout.strip(), "")
        self.assertIn("your uncommitted changes are back", res["summary"])


class CommitConflictWithDirtyTests(PullFixture):
    def test_commit_conflict_with_dirty_tree_restores_both(self):
        # Same-file dirt on top of the conflicting local commit: the abort
        # reapplies the autostash, so HEAD and the dirt survive, stash empty.
        viewer = self.opposing()
        (viewer / "file.txt").write_text("local side\nplus dirt\n")
        head = git(viewer, "rev-parse", "HEAD", home=self.home).stdout.strip()
        self.use(viewer)
        res = dashboard.pull()
        self.assertFalse(res["ok"], res)
        err = res["error"] or ""
        self.assertIn("stopped on a conflict", err)
        self.assertIn("back where it was", err)
        self.assertIn("CONFLICT", err)
        self.assertFalse(dashboard._rebase_active(viewer))
        self.assertEqual(git(viewer, "rev-parse", "HEAD", home=self.home).stdout.strip(), head)
        self.assertEqual((viewer / "file.txt").read_text(), "local side\nplus dirt\n")
        self.assertEqual(git(viewer, "stash", "list", home=self.home).stdout.strip(), "")


class ReapplyConflictTests(PullFixture):
    def test_fast_forward_reapply_conflict_names_file_and_keeps_stash(self):
        # Behind plus a dirt edit to the same line the upstream moved:
        # the pull lands (exit 0) yet the edits clash on reapply. Our
        # sentence says everything, so git's own text stays out.
        remote, seed = self.make_remote_with_seed("v1\n")
        viewer = self.clone(remote, "viewer")
        commit_file(seed, "file.txt", "v2\n", "second", self.home)
        self.assertEqual(git(seed, "push", "origin", "main", home=self.home).returncode, 0)
        (viewer / "file.txt").write_text("local dirt\n")
        before = self.stash_ids(viewer)
        head_before = git(viewer, "rev-parse", "HEAD", home=self.home).stdout.strip()
        self.use(viewer)
        res = dashboard.pull()
        self.assertFalse(res["ok"], res)
        err = res["error"] or ""
        lines = err.splitlines()
        self.assertTrue(lines[0].startswith("pulled 1 commit"), err)
        self.assertIn("clashed in file.txt", err)
        self.assertIn("safe in git's stash", err)
        self.assertIn("git stash drop", err)
        self.assertIn("git stash pop", err)
        self.assertIn("git reset --hard", err)
        self.assertNotIn("back where it was", err)
        self.assertNotIn("Fast-forward", err)
        self.assertNotIn("Updating", err)
        self.assertNotIn("Your local changes are stashed", err)
        after = self.stash_ids(viewer)
        self.assertTrue(after - before, "the autostash must be a new entry")
        self.assertIn("autostash", git(viewer, "stash", "list", home=self.home).stdout)
        self.assertIn("file.txt",
                      git(viewer, "diff", "--name-only", "--diff-filter=U",
                          home=self.home).stdout)
        self.assertNotEqual(git(viewer, "rev-parse", "HEAD", home=self.home).stdout.strip(),
                            head_before)

    def test_rebase_reapply_conflict_names_file_and_keeps_stash(self):
        # Diverged with a clean rebase, then the dirt clashes with the
        # rebased upstream: same exit-0 stash-kept state, different path.
        remote, seed = self.make_remote_with_seed("base\n")
        viewer = self.clone(remote, "viewer")
        commit_file(seed, "file.txt", "remote\n", "remote changes file", self.home)
        self.assertEqual(git(seed, "push", "origin", "main", home=self.home).returncode, 0)
        commit_file(viewer, "local.txt", "l\n", "local adds", self.home)
        (viewer / "file.txt").write_text("dirty\n")
        before = self.stash_ids(viewer)
        self.use(viewer)
        res = dashboard.pull()
        self.assertFalse(res["ok"], res)
        err = res["error"] or ""
        self.assertIn("pulled", err)
        self.assertIn("clashed in file.txt", err)
        self.assertIn("safe in git's stash", err)
        self.assertNotIn("Updating", err)
        self.assertNotIn("Your local changes are stashed", err)
        after = self.stash_ids(viewer)
        self.assertTrue(after - before, "the autostash must be a new entry")
        self.assertIn("autostash", git(viewer, "stash", "list", home=self.home).stdout)
        self.assertIn("file.txt",
                      git(viewer, "diff", "--name-only", "--diff-filter=U",
                          home=self.home).stdout)
        subjects = git(viewer, "log", "--format=%s", home=self.home).stdout
        self.assertIn("remote changes file", subjects)
        self.assertIn("local adds", subjects)


class PreexistingStashTests(PullFixture):
    def stash_user_change(self, viewer, text="user\n"):
        (viewer / "file.txt").write_text(text)
        self.assertEqual(git(viewer, "stash", "push", "-m", "user",
                             home=self.home).returncode, 0)

    def test_preexisting_stash_survives_success(self):
        remote, seed = self.make_remote_with_seed("v1\n")
        viewer = self.clone(remote, "viewer")
        self.stash_user_change(viewer)
        before = self.stash_ids(viewer)
        commit_file(seed, "remote.txt", "r\n", "remote adds", self.home)
        self.assertEqual(git(seed, "push", "origin", "main", home=self.home).returncode, 0)
        (viewer / "file.txt").write_text("new dirt\n")
        self.use(viewer)
        res = dashboard.pull()
        self.assertTrue(res["ok"], res)
        self.assertEqual(self.stash_ids(viewer), before)
        self.assertIn("user", git(viewer, "stash", "list", home=self.home).stdout)
        self.assertEqual((viewer / "file.txt").read_text(), "new dirt\n")

    def test_preexisting_stash_survives_reapply_conflict(self):
        remote, seed = self.make_remote_with_seed("v1\n")
        viewer = self.clone(remote, "viewer")
        self.stash_user_change(viewer)
        before = self.stash_ids(viewer)
        commit_file(seed, "file.txt", "v2\n", "second", self.home)
        self.assertEqual(git(seed, "push", "origin", "main", home=self.home).returncode, 0)
        (viewer / "file.txt").write_text("local dirt\n")
        self.use(viewer)
        res = dashboard.pull()
        self.assertFalse(res["ok"], res)
        self.assertIn("file.txt", res["error"] or "")
        out = git(viewer, "stash", "list", home=self.home).stdout
        self.assertIn("autostash", out)
        self.assertIn("user", out)
        self.assertTrue(self.stash_ids(viewer) - before,
                        "the autostash must be a new entry")

    def test_preexisting_stash_survives_commit_conflict(self):
        viewer = self.opposing()
        self.stash_user_change(viewer, "stashed\n")
        before = self.stash_ids(viewer)
        head = git(viewer, "rev-parse", "HEAD", home=self.home).stdout.strip()
        self.use(viewer)
        res = dashboard.pull()
        self.assertFalse(res["ok"], res)
        self.assertIn("back where it was", res["error"] or "")
        self.assertEqual(self.stash_ids(viewer), before)
        self.assertIn("user", git(viewer, "stash", "list", home=self.home).stdout)
        self.assertEqual(git(viewer, "rev-parse", "HEAD", home=self.home).stdout.strip(), head)

    def test_pop_elsewhere_mid_pull_is_still_success(self):
        # Another session popping its own stash only shrinks the set, so
        # the after-minus-before diff stays empty and the pull succeeds.
        remote, seed = self.make_remote_with_seed("v1\n")
        viewer = self.clone(remote, "viewer")
        commit_file(seed, "remote.txt", "r\n", "remote adds", self.home)
        self.assertEqual(git(seed, "push", "origin", "main", home=self.home).returncode, 0)
        (viewer / "file.txt").write_text("new dirt\n")
        self.use(viewer)
        real_ids = dashboard._stash_ids
        calls = []
        before = {"keep", "gone"}

        def ids(root):
            calls.append(root)
            if len(calls) == 1:
                return set(before)
            return {"keep"}

        with mock.patch.object(dashboard, "_stash_ids", side_effect=ids):
            self.assertEqual(real_ids(viewer), set())
            res = dashboard.pull()
        self.assertTrue(res["ok"], res)
        self.assertIn("your uncommitted changes are back", res["summary"])


class OtherSessionStashTests(PullFixture):
    def test_hand_made_stash_mid_pull_is_not_ours(self):
        remote, seed = self.make_remote_with_seed("v1\n")
        viewer = self.clone(remote, "viewer")
        before = dashboard._stash_ids(viewer)
        (viewer / "file.txt").write_text("theirs\n")
        self.assertEqual(git(viewer, "stash", "push", "-m", "wip",
                             home=self.home).returncode, 0)
        self.assertEqual(dashboard._new_stash_entries(viewer, before), set())


class AutoStashConfigTests(PullFixture):
    def test_autostash_false_still_stashes(self):
        # Explicit --autostash beats the user's false: the dirt still rides.
        remote, seed = self.make_remote_with_seed("v1\n")
        viewer = self.clone(remote, "viewer")
        commit_file(seed, "remote.txt", "r\n", "remote adds", self.home)
        self.assertEqual(git(seed, "push", "origin", "main", home=self.home).returncode, 0)
        git(viewer, "config", "rebase.autoStash", "false", home=self.home)
        (viewer / "file.txt").write_text("local dirt\n")
        self.use(viewer)
        res = dashboard.pull()
        self.assertTrue(res["ok"], res)
        self.assertEqual((viewer / "file.txt").read_text(), "local dirt\n")
        self.assertEqual((viewer / "remote.txt").read_text(), "r\n")
        self.assertEqual(git(viewer, "stash", "list", home=self.home).stdout.strip(), "")


class UntrackedTests(PullFixture):
    def test_untracked_file_in_way_refused_untouched(self):
        # Untracked files are never stashed: git refuses and the tree stays.
        remote, seed = self.make_remote_with_seed("v1\n")
        viewer = self.clone(remote, "viewer")
        commit_file(seed, "newfile.txt", "from remote\n", "remote newfile", self.home)
        self.assertEqual(git(seed, "push", "origin", "main", home=self.home).returncode, 0)
        (viewer / "newfile.txt").write_text("untracked local\n")
        head = git(viewer, "rev-parse", "HEAD", home=self.home).stdout.strip()
        self.use(viewer)
        res = dashboard.pull()
        self.assertFalse(res["ok"], res)
        self.assertIn("untracked", (res["error"] or "").lower())
        self.assertEqual((viewer / "newfile.txt").read_text(), "untracked local\n")
        self.assertEqual(git(viewer, "rev-parse", "HEAD", home=self.home).stdout.strip(), head)
        self.assertEqual(git(viewer, "stash", "list", home=self.home).stdout.strip(), "")


class UnmergedBeforeTests(PullFixture):
    def test_unmerged_tree_refuses_clearly(self):
        # A merge left UU files with no rebase active: the pull refuses
        # with git's unmerged reason instead of starting anything.
        remote, seed = self.make_remote_with_seed("base\n")
        viewer = self.clone(remote, "viewer")
        commit_file(seed, "file.txt", "remote\n", "remote", self.home)
        self.assertEqual(git(seed, "push", "origin", "main", home=self.home).returncode, 0)
        commit_file(viewer, "file.txt", "local\n", "local", self.home)
        self.assertEqual(git(viewer, "fetch", "origin", home=self.home).returncode, 0)
        self.assertNotEqual(git(viewer, "merge", "origin/main", home=self.home).returncode, 0)
        self.assertFalse(dashboard._rebase_active(viewer))
        before = git(viewer, "status", "--porcelain", home=self.home).stdout
        self.use(viewer)
        res = dashboard.pull()
        self.assertFalse(res["ok"], res)
        self.assertIn("unmerged", (res["error"] or "").lower())
        self.assertEqual(git(viewer, "status", "--porcelain", home=self.home).stdout, before)
        self.assertIn("<<<<<<<", (viewer / "file.txt").read_text())


class TimeoutDirtyTests(PullFixture):
    def test_timeout_with_dirty_tree_keeps_edits(self):
        # A hanging pull with dirt in the tree: the kill leaves the dirt
        # and no stash behind, so the edits stay recoverable in place.
        remote, seed = self.make_remote_with_seed()
        viewer = self.clone(remote, "viewer")
        (viewer / "file.txt").write_text("local dirt\n")
        self.use(viewer)
        real_popen = subprocess.Popen

        class HangingPopen:
            def __init__(self, argv, **kwargs):
                self.args = list(argv)
                if list(argv[:2]) != ["git", "pull"]:
                    self._inner = real_popen(argv, **kwargs)
                    self.fake = False
                    return
                self.fake = True
                self.pid = 424242
                self.returncode = None

            def communicate(self, input=None, timeout=None):
                if not self.fake:
                    return self._inner.communicate(input, timeout=timeout)
                if timeout is not None:
                    raise subprocess.TimeoutExpired("git", timeout)
                return "", ""

            def poll(self):
                return None if self.fake else self._inner.poll()

            def wait(self, timeout=None):
                if self.fake:
                    raise subprocess.TimeoutExpired("git", timeout)
                return self._inner.wait(timeout=timeout)

            def kill(self):
                if not self.fake:
                    return self._inner.kill()

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        with mock.patch.object(dashboard.subprocess, "Popen", HangingPopen), \
             mock.patch.object(dashboard, "PULL_TIMEOUT", 9), \
             mock.patch("os.killpg", return_value=None):
            res = dashboard.pull()
        self.assertFalse(res["ok"])
        self.assertIn("timed out", res["error"])
        self.assertEqual((viewer / "file.txt").read_text(), "local dirt\n")
        self.assertEqual(git(viewer, "stash", "list", home=self.home).stdout.strip(), "")

    def test_real_kill_mid_rebase_recovers_edits(self):
        # A REAL pull killed mid-rebase with a dirty tree: the post-checkout
        # hook stalls the rebase's first checkout, the timeout kills the
        # group, and the abort reapplies the autostash.
        remote, seed = self.make_remote_with_seed("base\n")
        viewer = self.clone(remote, "viewer")
        commit_file(seed, "remote.txt", "remote\n", "remote adds", self.home)
        self.assertEqual(git(seed, "push", "origin", "main", home=self.home).returncode, 0)
        commit_file(viewer, "local.txt", "local\n", "local adds", self.home)
        (viewer / "file.txt").write_text("dirty\n")
        head = git(viewer, "rev-parse", "HEAD", home=self.home).stdout.strip()
        hook = viewer / ".git" / "hooks" / "post-checkout"
        hook.write_text('#!/bin/sh\nrm -f "$0"\nsleep 30\n')
        hook.chmod(0o755)
        self.use(viewer)
        with mock.patch.object(dashboard, "PULL_TIMEOUT", 3):
            res = dashboard.pull()
        self.assertFalse(res["ok"])
        self.assertIn("timed out", res["error"])
        self.assertFalse(dashboard._rebase_active(viewer))
        self.assertEqual(git(viewer, "rev-parse", "HEAD", home=self.home).stdout.strip(), head)
        dirt_back = (viewer / "file.txt").read_text() == "dirty\n"
        stash = git(viewer, "stash", "list", home=self.home).stdout.strip()
        self.assertTrue(dirt_back or stash,
                        "the edits must be back in the tree or in the stash")
        if not dirt_back:
            self.assertIn("autostash", stash)

    def test_timeout_dangling_stash_message(self):
        # Dirty before, clean now, no stash and no rebase: the kill may
        # have landed between autostash creation and rebase state, so the
        # note names the dangling search and the Created-autostash sha.
        remote, seed = self.make_remote_with_seed()
        viewer = self.clone(remote, "viewer")
        self.use(viewer)
        combined = ("Updating 1..2\nCreated autostash: abc1234\n"
                    "From remote\n 1..2  main -> origin/main")
        res = dashboard._settle_pull_stop(viewer, combined, "timeout",
                                          stash_before=set(), dirty_before=True,
                                          head_before="")
        self.assertFalse(res["ok"])
        self.assertIn("dangling", res["error"])
        self.assertIn("fsck", res["error"])
        self.assertIn("abc1234", res["error"])

    def test_dangling_stash_is_named_beside_an_old_entry(self):
        # An older stash entry must not hide that this pull's edits dangle.
        remote, seed = self.make_remote_with_seed()
        viewer = self.clone(remote, "viewer")
        (viewer / "file.txt").write_text("older\n")
        sha = git(viewer, "stash", "create", home=self.home).stdout.strip()
        git(viewer, "stash", "store", "-m", "autostash", sha, home=self.home)
        git(viewer, "checkout", "--", "file.txt", home=self.home)
        self.use(viewer)
        res = dashboard._settle_pull_stop(viewer, "Created autostash: abc1234", "timeout",
                                          stash_before={sha}, dirty_before=True,
                                          head_before="")
        self.assertIn("dangling", res["error"])
        self.assertIn("abc1234", res["error"])

    def test_pull_that_lands_as_the_timer_fires_is_a_success(self):
        remote, seed = self.make_remote_with_seed("v1\n")
        viewer = self.clone(remote, "viewer")
        commit_file(seed, "remote.txt", "r\n", "remote adds", self.home)
        self.assertEqual(git(seed, "push", "origin", "main", home=self.home).returncode, 0)
        self.use(viewer)
        real_popen = subprocess.Popen

        class LatePopen(real_popen):
            def communicate(self, input=None, timeout=None):
                if is_pull_argv(self.args) and timeout == dashboard.PULL_TIMEOUT:
                    self.wait()
                    raise subprocess.TimeoutExpired("git", timeout)
                return super().communicate(input, timeout=timeout)

        with mock.patch.object(dashboard.subprocess, "Popen", LatePopen):
            res = dashboard.pull()
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["summary"], "pulled 1 commit")

    def test_timeout_stash_kept_says_so(self):
        # A stash entry left by the timed-out pull is named, never called
        # back-where-it-was.
        remote, seed = self.make_remote_with_seed()
        viewer = self.clone(remote, "viewer")
        (viewer / "file.txt").write_text("user\n")
        sha = git(viewer, "stash", "create", home=self.home).stdout.strip()
        self.assertEqual(git(viewer, "stash", "store", "-m", "autostash", sha,
                             home=self.home).returncode, 0)
        self.use(viewer)
        res = dashboard._settle_pull_stop(viewer, "killed", "timeout",
                                          stash_before=set(), dirty_before=True,
                                          head_before="")
        self.assertFalse(res["ok"])
        self.assertIn("stash", res["error"])
        self.assertIn("stash pop", res["error"])
        self.assertNotIn("back where it was", res["error"])


class ConflictTests(PullFixture):
    def test_conflict_undoes_itself_and_reports(self):
        viewer = self.opposing()
        head = git(viewer, "rev-parse", "HEAD", home=self.home).stdout.strip()
        status_before = git(viewer, "status", "--porcelain", home=self.home).stdout
        self.use(viewer)
        res = dashboard.pull()
        self.assertFalse(res["ok"], res)
        err = res["error"] or ""
        self.assertIn("stopped on a conflict", err)
        self.assertIn("undone", err)
        self.assertIn("back where it was", err)
        self.assertIn("CONFLICT", err)
        self.assertFalse(dashboard._rebase_active(viewer),
                        "the rebase this pull started must be aborted")
        self.assertEqual(git(viewer, "rev-parse", "HEAD", home=self.home).stdout.strip(), head)
        self.assertEqual((viewer / "file.txt").read_text(), "local side\n")
        self.assertEqual(git(viewer, "status", "--porcelain", home=self.home).stdout,
                         status_before)
        r = git(viewer, "stash", "list", home=self.home)
        self.assertEqual(r.stdout.strip(), "")

    def test_failed_abort_reports_mid_rebase_loudly(self):
        viewer = self.opposing()
        self.use(viewer)
        real_run = subprocess.run

        def fake_run(argv, **kwargs):
            if "--abort" in list(argv):
                return subprocess.CompletedProcess(
                    argv, 1, stdout="", stderr="error: could not detach HEAD: index.lock exists")
            return real_run(argv, **kwargs)

        with mock.patch.object(dashboard.subprocess, "run", fake_run):
            res = dashboard.pull()
        err = res["error"] or ""
        self.assertFalse(res["ok"], res)
        self.assertIn("mid-rebase", err)
        self.assertIn("--continue", err)
        self.assertIn("--abort", err)
        self.assertTrue(dashboard._rebase_active(viewer),
                        "a failed abort must leave the rebase in place")

    def test_pre_existing_rebase_is_refused_and_kept(self):
        viewer = self.opposing()
        # Started with git directly, never through pull().
        self.assertEqual(git(viewer, "fetch", "origin", home=self.home).returncode, 0)
        r = git(viewer, "rebase", "origin/main", home=self.home)
        self.assertNotEqual(r.returncode, 0)
        self.assertTrue(dashboard._rebase_active(viewer))
        self.use(viewer)
        before = git(viewer, "status", "--porcelain", home=self.home).stdout
        res = dashboard.pull()
        self.assertFalse(res["ok"])
        self.assertIn("already in progress", res["error"])
        self.assertIn("rebase", res["error"])
        self.assertTrue(dashboard._rebase_active(viewer))
        self.assertEqual(git(viewer, "status", "--porcelain", home=self.home).stdout, before)
        self.assertIn("<<<<<<<", (viewer / "file.txt").read_text())


class RebaseStateTests(PullFixture):
    def test_undeterminable_state_before_refuses(self):
        remote, seed = self.make_remote_with_seed()
        viewer = self.clone(remote, "viewer")
        self.use(viewer)
        with mock.patch.object(dashboard, "_git_dir_path", side_effect=OSError("nope")):
            res = dashboard.pull()
        self.assertFalse(res["ok"])
        self.assertIn("cannot tell", res["error"])
        self.assertIn("refusing", res["error"])

    def test_undeterminable_state_after_failure_does_not_abort(self):
        # A commit conflict leaves a rebase behind; when the recheck cannot
        # say so, the pull must not abort after the fact.
        viewer = self.opposing()
        self.use(viewer)
        with mock.patch.object(dashboard, "_rebase_active",
                               side_effect=[False, OSError("boom")]):
            res = dashboard.pull()
        self.assertFalse(res["ok"])
        self.assertIn("cannot be determined", res["error"])
        self.assertIn("not abort", res["error"])
        self.assertTrue(dashboard._rebase_active(viewer),
                        "an undetermined state must not have been aborted")


class DivergedTests(PullFixture):
    def test_diverged_without_conflict_rebases_linear(self):
        remote, seed = self.make_remote_with_seed("base\n")
        viewer = self.clone(remote, "viewer")
        commit_file(seed, "remote.txt", "remote\n", "remote adds a file", self.home)
        self.assertEqual(git(seed, "push", "origin", "main", home=self.home).returncode, 0)
        commit_file(viewer, "local.txt", "local\n", "local adds a file", self.home)
        self.use(viewer)
        res = dashboard.pull()
        self.assertTrue(res["ok"], res)
        self.assertEqual((viewer / "remote.txt").read_text(), "remote\n")
        self.assertEqual((viewer / "local.txt").read_text(), "local\n")
        merges = git(viewer, "log", "--merges", "--oneline", home=self.home).stdout.strip()
        self.assertEqual(merges, "")
        subjects = git(viewer, "log", "--format=%s", home=self.home).stdout
        self.assertIn("remote adds a file", subjects)
        self.assertIn("local adds a file", subjects)


class ForeignRebaseTests(PullFixture):
    def test_rebase_started_during_the_fetch_is_left_alone(self):
        viewer = self.opposing()
        self.use(viewer)
        self.assertEqual(git(viewer, "fetch", home=self.home).returncode, 0)
        real, calls = dashboard._rebase_active, []

        def clean_then_foreign(root):
            # The entry check sees a clean checkout; the other session's
            # rebase stops on its conflict before the pull reaches its own.
            calls.append(root)
            if len(calls) == 1:
                return False
            return real(root)

        fake = self.work / "bin"
        fake.mkdir()
        real_git = shutil.which("git")
        (fake / "git").write_text(
            "#!/bin/sh\n"
            f'if [ "$1" = pull ]; then "{real_git}" rebase origin/main >/dev/null 2>&1; '
            f'exec "{real_git}" rebase origin/main; fi\n'
            f'exec "{real_git}" "$@"\n')
        (fake / "git").chmod(0o755)
        path = f"{fake}{os.pathsep}{os.environ['PATH']}"
        with mock.patch.object(dashboard, "_rebase_active", clean_then_foreign), \
             mock.patch.dict(os.environ, {"PATH": path}):
            res = dashboard.pull()
        self.assertFalse(res["ok"], res)
        self.assertIn("left alone", res["error"])
        self.assertTrue(real(viewer), "the other session's rebase must survive")


class OutputCapTests(PullFixture):
    def test_long_output_keeps_the_end(self):
        text = "\n".join(f"line {n}" for n in range(5000))
        self.assertLessEqual(len(dashboard._trim_pull_text(text)), dashboard.PULL_OUTPUT_CAP)
        self.assertTrue(dashboard._trim_pull_text(text).endswith("line 4999"))
        self.assertEqual(dashboard.PULL_OUTPUT_CAP, 2000)


class SingleFlightTests(PullFixture):
    def test_second_pull_while_running_is_refused(self):
        remote, seed = self.make_remote_with_seed()
        viewer = self.clone(remote, "viewer")
        self.use(viewer)
        entered = threading.Event()
        release = threading.Event()
        real_popen = subprocess.Popen

        class SlowPopen:
            def __init__(self, argv, **kwargs):
                self.args = list(argv)
                if not is_pull_argv(argv):
                    self._inner = real_popen(argv, **kwargs)
                    self.fake = False
                    self.pid = self._inner.pid
                    self.returncode = None
                    return
                self.fake = True
                self._inner = None
                self.pid = 999999
                self.returncode = 0
                entered.set()
                release.wait(10)

            def communicate(self, input=None, timeout=None):
                if not self.fake:
                    out, err = self._inner.communicate(input, timeout=timeout)
                    self.returncode = self._inner.returncode
                    return out, err
                release.wait(10)
                return "ok", ""

            def poll(self):
                return 0 if self.fake else self._inner.poll()

            def wait(self, timeout=None):
                return 0 if self.fake else self._inner.wait(timeout=timeout)

            def kill(self):
                if not self.fake:
                    return self._inner.kill()

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        with mock.patch.object(dashboard.subprocess, "Popen", SlowPopen):
            worker = threading.Thread(target=dashboard.pull, daemon=True)
            worker.start()
            self.assertTrue(entered.wait(10))
            res = dashboard.pull()
            self.assertFalse(res["ok"])
            self.assertIn("already running", res["error"])
            release.set()
            worker.join(10)

    def test_held_lock_refuses(self):
        remote, seed = self.make_remote_with_seed()
        viewer = self.clone(remote, "viewer")
        self.use(viewer)
        dashboard._pull_lock.acquire()
        try:
            res = dashboard.pull()
        finally:
            dashboard._pull_lock.release()
        self.assertFalse(res["ok"])
        self.assertIn("already running", res["error"])


class TimeoutTests(PullFixture):
    def test_timeout_kills_the_process_group(self):
        remote, seed = self.make_remote_with_seed()
        viewer = self.clone(remote, "viewer")
        self.use(viewer)
        killed = []
        real_popen = subprocess.Popen

        class HangingPopen:
            def __init__(self, argv, **kwargs):
                self.args = list(argv)
                if not is_pull_argv(argv):
                    self._inner = real_popen(argv, **kwargs)
                    self.fake = False
                    return
                self.fake = True
                self.pid = 424242
                self.returncode = None
                self.kwargs = kwargs

            def communicate(self, input=None, timeout=None):
                if not self.fake:
                    return self._inner.communicate(input, timeout=timeout)
                if timeout is not None:
                    raise subprocess.TimeoutExpired("git", timeout)
                return "", ""

            def poll(self):
                return None if self.fake else self._inner.poll()

            def wait(self, timeout=None):
                if self.fake:
                    raise subprocess.TimeoutExpired("git", timeout)
                return self._inner.wait(timeout=timeout)

            def kill(self):
                if not self.fake:
                    return self._inner.kill()

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        with mock.patch.object(dashboard.subprocess, "Popen", HangingPopen), \
             mock.patch.object(dashboard, "PULL_TIMEOUT", 9), \
             mock.patch("os.killpg", side_effect=lambda pid, sig: killed.append((pid, sig))):
            res = dashboard.pull()
        self.assertFalse(res["ok"])
        self.assertIn("timed out", res["error"])
        self.assertTrue(killed, "the process group must be killed")
        self.assertEqual(killed[0][0], 424242)
        self.assertEqual(killed[0][1], signal.SIGKILL)

    def test_timeout_constant_and_session(self):
        self.assertEqual(dashboard.PULL_TIMEOUT, 120)
        remote, seed = self.make_remote_with_seed()
        viewer = self.clone(remote, "viewer")
        self.use(viewer)
        seen = {}
        real_popen = subprocess.Popen

        class RecPopen:
            def __init__(self, argv, **kwargs):
                self.args = list(argv)
                if not is_pull_argv(argv):
                    self._inner = real_popen(argv, **kwargs)
                    self.fake = False
                    return
                self.fake = True
                seen.update(kwargs)
                self.pid = 1
                self.returncode = 0

            def communicate(self, input=None, timeout=None):
                if not self.fake:
                    return self._inner.communicate(input, timeout=timeout)
                return "ok", ""

            def poll(self):
                return 0 if self.fake else self._inner.poll()

            def wait(self, timeout=None):
                return 0 if self.fake else self._inner.wait(timeout=timeout)

            def kill(self):
                if not self.fake:
                    return self._inner.kill()

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        with mock.patch.object(dashboard.subprocess, "Popen", RecPopen):
            dashboard.pull()
        self.assertTrue(seen.get("start_new_session"), seen)
        env = seen.get("env", {})
        self.assertEqual(env.get("GIT_TERMINAL_PROMPT"), "0")

    def test_real_timeout_kills_a_spawned_child(self):
        remote, seed = self.make_remote_with_seed()
        viewer = self.clone(remote, "viewer")
        self.use(viewer)
        real_git = shutil.which("git")
        self.assertTrue(real_git)
        bindir = self.work / "fakebin"
        bindir.mkdir()
        pidfile = self.work / "child.pid"
        script = bindir / "git"
        script.write_text(
            "#!/bin/sh\n"
            "if [ \"$1\" = \"pull\" ]; then\n"
            "  sleep 60 &\n"
            "  echo $! > \"" + str(pidfile) + "\"\n"
            "  sleep 60\n"
            "fi\n"
            "exec \"" + real_git + "\" \"$@\"\n")
        script.chmod(0o755)
        path = os.pathsep.join([str(bindir), os.environ.get("PATH", "")])
        with mock.patch.dict(os.environ, {"PATH": path}), \
             mock.patch.object(dashboard, "PULL_TIMEOUT", 3):
            res = dashboard.pull()
        self.assertFalse(res["ok"], res)
        self.assertIn("timed out", res["error"])
        child = int(pidfile.read_text().strip())
        deadline = time.time() + 10
        while True:
            try:
                os.kill(child, 0)
            except OSError:
                break
            self.assertLess(time.time(), deadline, "the spawned child survived the timeout")
            time.sleep(0.1)


class RequestBodyTests(PullFixture):
    def test_malicious_body_never_reaches_the_command(self):
        remote, seed = self.make_remote_with_seed("v1\n")
        viewer = self.clone(remote, "viewer")
        commit_file(seed, "file.txt", "v2\n", "second", self.home)
        self.assertEqual(git(seed, "push", "origin", "main", home=self.home).returncode, 0)
        self.use(viewer)
        seen = {"calls": []}
        real_popen = subprocess.Popen

        class RecPopen:
            def __init__(self, argv, **kwargs):
                self.args = list(argv)
                seen["calls"].append((list(argv), kwargs.get("cwd")))
                if list(argv[:2]) == ["git", "pull"]:
                    seen["argv"] = argv
                    seen.update(kwargs)
                self._inner = real_popen(argv, **kwargs)
                self.pid = self._inner.pid

            @property
            def returncode(self):
                return self._inner.returncode

            def communicate(self, input=None, timeout=None):
                return self._inner.communicate(input, timeout=timeout)

            def poll(self):
                return self._inner.poll()

            def wait(self, timeout=None):
                return self._inner.wait(timeout=timeout)

            def kill(self):
                return self._inner.kill()

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        with mock.patch.object(dashboard.subprocess, "Popen", RecPopen):
            server = ThreadingHTTPServer(("127.0.0.1", 0), dashboard.Handler)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                evil = {"path": "; touch PWNED", "message": "evil",
                        "root": str(self.work), "cwd": "evil",
                        "amend": True, "command": "rm -rf"}
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/worktree/pull",
                    data=json.dumps(evil).encode(),
                    method="POST")
                with urllib.request.urlopen(req, timeout=60) as response:
                    res = json.load(response)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(5)
        self.assertTrue(res["ok"], res)
        self.assertEqual(seen.get("argv"), ["git", "pull", "--rebase", "--autostash"])
        self.assertEqual(Path(seen.get("cwd", "")), viewer)
        for argv, _cwd in seen["calls"]:
            for evil_bit in ("; touch PWNED", "evil", "rm -rf"):
                self.assertNotIn(evil_bit, list(argv))
        self.assertFalse((viewer / "PWNED").exists())
        self.assertEqual((viewer / "file.txt").read_text(), "v2\n")


class AbortRecheckTests(PullFixture):
    def settle_conflict(self, viewer, active_calls, abort_detail="boom"):
        with mock.patch.object(dashboard, "_rebase_active",
                               side_effect=active_calls), \
             mock.patch.object(dashboard, "_abort_rebase",
                               return_value=abort_detail):
            return dashboard._settle_pull_stop(
                viewer, "CONFLICT (content): boom", "conflict")

    def test_helpers_carry_no_identity(self):
        viewer = self.opposing()
        res = self.settle_conflict(viewer, [True, False])
        self.assertEqual(set(res.keys()), {"ok", "output", "error"})

    def test_failed_abort_with_gone_rebase_says_no_longer_mid_rebase(self):
        viewer = self.opposing()
        res = self.settle_conflict(viewer, [True, False])
        self.assertFalse(res["ok"], res)
        self.assertIn("no longer mid-rebase", res["error"])
        self.assertNotIn("--continue", res["error"])
        self.assertIn("CONFLICT", res["error"])
        self.assertFalse(dashboard._rebase_active(viewer),
                         "the mocked abort must not have started a real rebase")

    def test_failed_abort_with_active_rebase_stays_loud(self):
        viewer = self.opposing()
        res = self.settle_conflict(viewer, [True, True])
        self.assertFalse(res["ok"], res)
        self.assertIn("mid-rebase", res["error"])
        self.assertIn("--continue", res["error"])
        self.assertIn("--abort", res["error"])

    def test_failed_abort_with_unknown_state_stays_loud(self):
        viewer = self.opposing()
        res = self.settle_conflict(viewer, [True, OSError("boom")])
        self.assertFalse(res["ok"], res)
        self.assertIn("mid-rebase", res["error"])
        self.assertIn("--continue", res["error"])


class FailureFilterTests(unittest.TestCase):
    def test_hint_lines_dropped_conflict_kept(self):
        text = ("CONFLICT (content): merge conflict in file.txt\n"
                "hint: Fix them up in the work tree, and then use 'git add/rm <file>'\n"
                "hint: as appropriate to mark resolution and make a commit.\n"
                "fatal: Exiting because of an unresolved conflict.")
        got = dashboard._filter_pull_failure(text)
        self.assertIn("CONFLICT", got)
        self.assertIn("fatal:", got)
        self.assertNotIn("hint:", got)

    def test_carriage_return_progress_dropped(self):
        got = dashboard._filter_pull_failure(
            "Rebasing (1/1)\rCONFLICT (content): boom")
        self.assertNotIn("Rebasing (1/1)", got)
        self.assertIn("CONFLICT", got)

    def test_tracking_information_survives(self):
        text = ("There is no tracking information for the current branch.\n"
                "Please specify which branch you want to rebase against.")
        self.assertIn("There is no tracking information",
                      dashboard._filter_pull_failure(text))

    def test_empty_after_filter_shows_raw(self):
        text = "hint: just advice, nothing else"
        self.assertEqual(dashboard._filter_pull_failure(text), text)


class SummaryTests(PullFixture):
    def pull_viewer_behind(self, n, name="viewer"):
        remote, seed = self.make_remote_with_seed("v1\n")
        viewer = self.clone(remote, name)
        for i in range(n):
            commit_file(seed, "file.txt", f"v{i + 2}\n", f"change {i + 2}", self.home)
        self.assertEqual(git(seed, "push", "origin", "main", home=self.home).returncode, 0)
        self.use(viewer)
        return viewer

    def test_fast_forward_summary_counts_one(self):
        viewer = self.pull_viewer_behind(1)
        res = dashboard.pull()
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["summary"], "pulled 1 commit")
        self.assertIn("Fast-forward", res["output"])
        self.assertNotEqual(res["output"], res["summary"])
        self.assertEqual(res["root"], str(viewer))

    def test_two_commits_plural(self):
        self.pull_viewer_behind(2)
        res = dashboard.pull()
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["summary"], "pulled 2 commits")

    def test_up_to_date_summary(self):
        self.pull_viewer_behind(1)
        first = dashboard.pull()
        self.assertTrue(first["ok"], first)
        res = dashboard.pull()
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["summary"], "already up to date")

    def test_summary_falls_back_to_last_line(self):
        self.pull_viewer_behind(1)
        with mock.patch.object(dashboard, "_pulled_count", return_value=None):
            res = dashboard.pull()
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["summary"], dashboard._last_pull_line(res["output"]))
        self.assertTrue(res["summary"], res)

    def test_dirty_summary_names_edits_back(self):
        # Tracked dirt on a file the upstream never touched rides the
        # autostash: the pull counts and says the edits are back.
        remote, seed = self.make_remote_with_seed("v1\n")
        commit_file(seed, "other.txt", "other\n", "other", self.home)
        self.assertEqual(git(seed, "push", "origin", "main", home=self.home).returncode, 0)
        viewer = self.clone(remote, "viewer")
        commit_file(seed, "file.txt", "v2\n", "second", self.home)
        commit_file(seed, "file.txt", "v3\n", "third", self.home)
        self.assertEqual(git(seed, "push", "origin", "main", home=self.home).returncode, 0)
        (viewer / "other.txt").write_text("dirty other\n")
        self.use(viewer)
        res = dashboard.pull()
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["summary"],
                         "pulled 2 commits, your uncommitted changes are back")


class ReapplyMessageTests(PullFixture):
    def test_no_unmerged_files_says_stash_only(self):
        # A kept autostash with nothing unmerged: only the stash pop remains.
        remote, seed = self.make_remote_with_seed()
        viewer = self.clone(remote, "viewer")
        self.use(viewer)
        with mock.patch.object(dashboard, "_unmerged_files", return_value=[]), \
             mock.patch.object(dashboard, "_pulled_count", return_value=2):
            res = dashboard._reapply_conflict_error(viewer, "abc")
        self.assertFalse(res["ok"])
        self.assertIn("pulled 2 commits", res["error"])
        self.assertIn("stash pop", res["error"])
        self.assertNotIn("clashed in", res["error"])


class RefusalIdentityTests(PullFixture):
    def test_refusals_carry_project_and_root(self):
        remote, seed = self.make_remote_with_seed()
        viewer = self.clone(remote, "viewer")
        self.use(viewer)
        dashboard._pull_lock.acquire()
        try:
            res = dashboard.pull()
        finally:
            dashboard._pull_lock.release()
        self.assertFalse(res["ok"])
        self.assertIn("already running", res["error"])
        self.assertEqual(res["project"], viewer.name)
        self.assertEqual(res["root"], str(viewer))

    def test_pre_existing_rebase_refusal_carries_project_and_root(self):
        viewer = self.opposing()
        self.assertEqual(git(viewer, "fetch", "origin", home=self.home).returncode, 0)
        r = git(viewer, "rebase", "origin/main", home=self.home)
        self.assertNotEqual(r.returncode, 0)
        self.use(viewer)
        res = dashboard.pull()
        self.assertFalse(res["ok"])
        self.assertEqual(res["project"], viewer.name)
        self.assertEqual(res["root"], str(viewer))

    def test_undeterminable_state_refusal_carries_project_and_root(self):
        remote, seed = self.make_remote_with_seed()
        viewer = self.clone(remote, "viewer")
        self.use(viewer)
        with mock.patch.object(dashboard, "_git_dir_path", side_effect=OSError("nope")):
            res = dashboard.pull()
        self.assertFalse(res["ok"])
        self.assertEqual(res["project"], viewer.name)
        self.assertEqual(res["root"], str(viewer))


if __name__ == "__main__":
    unittest.main()
