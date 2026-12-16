#!/usr/bin/env python3
"""Outdated dashboard: the server stamps its source and the claim survives /tmp cleaning.

    python3 scripts/test-dashboard-stale.py

Covers the stale half: server_stale() is false on a fresh copy then true after
the source changes; an unreadable file mid-save is not stale and retries next
build; an unknown /worktree/ action 404s whatever the path; a non-object
JSON body answers bad request while pull ignores its body; a vanished path
gets plain words instead of "not a pending change"; a missing, empty, or
torn claim file comes back with the same identity while a parseable foreign
one is untouched and nothing comes back after shutdown. Works on a COPY of
dashboard.py plus harness_paths.py in .tmp, never the real files. Throwaway
git repos and ephemeral ports only.
"""

import importlib.util
import inspect
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.request
import urllib.error
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent
REPO = SCRIPTS.parent
TEMPLATE = REPO / "template"
SCRATCH = REPO / ".tmp"
SCRATCH.mkdir(exist_ok=True)

GIT_ENV = {"GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1", "LC_ALL": "C"}


def git(cwd, *args, **kw):
    env = dict(os.environ, **GIT_ENV)
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True,
                          text=True, timeout=30, env=env, **kw)


def load_copy(work):
    src = work / "src"
    src.mkdir(parents=True, exist_ok=True)
    shutil.copy(TEMPLATE / "scripts" / "dashboard.py", src / "dashboard.py")
    shutil.copy(TEMPLATE / "scripts" / "harness_paths.py", src / "harness_paths.py")
    spec = importlib.util.spec_from_file_location(
        f"dashboard_stale_{work.name.replace('-', '_').replace(' ', '_')}",
        src / "dashboard.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod, src


class StaleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="stale-", dir=SCRATCH)
        self.addCleanup(self.temp.cleanup)
        self.work = Path(self.temp.name)
        self.mod, self.src = load_copy(self.work)

    def test_fresh_copy_is_not_stale_then_source_change_is(self):
        m = self.mod
        self.assertFalse(m.server_stale())
        # The snapshot carries the same verdict the helper reports.
        with mock.patch.object(m, "run", return_value=""), \
             mock.patch.object(m, "run_unstripped", return_value=""), \
             mock.patch.object(m, "bd_json", return_value=[]), \
             mock.patch.object(m, "prefix", lambda: "tst"):
            data = m.state()
        self.assertIn("server", data)
        self.assertFalse(data["server"]["stale"])
        # A change to the loaded source flips the verdict: append, bump the
        # mtime past the cached stamp, and ask again.
        time.sleep(0.02)
        with open(self.src / "dashboard.py", "a") as f:
            f.write("\n# stale-probe\n")
        self.assertTrue(m.server_stale())

    def test_unreadable_source_is_not_stale_and_retries(self):
        m = self.mod
        self.assertFalse(m.server_stale())
        time.sleep(0.02)
        with open(self.src / "dashboard.py", "a") as f:
            f.write("\n# stale-probe-unreadable\n")
        self.assertTrue(m.server_stale())
        # Mid-save the file changed but cannot be read: not stale, and the
        # next build asks again instead of sticking.
        time.sleep(0.02)
        with open(self.src / "dashboard.py", "a") as f:
            f.write("\n# stale-probe-torn\n")
        real_read_bytes = Path.read_bytes

        def torn(path, *a, **kw):
            if str(path).endswith("dashboard.py"):
                raise OSError("torn mid-save")
            return real_read_bytes(path, *a, **kw)

        with mock.patch.object(Path, "read_bytes", torn):
            self.assertFalse(m.server_stale())
        self.assertTrue(m.server_stale())


class WorktreeHandlerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="stale-handler-", dir=SCRATCH)
        self.addCleanup(self.temp.cleanup)
        self.work = Path(self.temp.name)
        self.mod, self.src = load_copy(self.work)
        # A throwaway checkout the handler describes: clean, so every probed
        # path is a vanished one.
        self.repo = self.work / "repo"
        self.repo.mkdir()
        home = self.work / "home"
        home.mkdir()
        env_home = dict(os.environ, HOME=str(home),
                        GIT_CONFIG_GLOBAL=str(home / "gitconfig"))
        with mock.patch.dict(os.environ, env_home):
            self.assertEqual(git(self.repo, "init").returncode, 0)
            git(self.repo, "config", "user.name", "probe")
            git(self.repo, "config", "user.email", "probe@example.com")
            git(self.repo, "config", "commit.gpgsign", "false")
            (self.repo / "file.txt").write_text("v1\n")
            git(self.repo, "add", "--", "file.txt")
            git(self.repo, "-c", "user.name=probe", "-c", "user.email=probe@example.com",
                "-c", "commit.gpgsign=false", "commit", "-m", "seed")
        self.saved_root = self.mod.ROOT
        self.mod.ROOT = self.repo
        self.addCleanup(lambda: setattr(self.mod, "ROOT", self.saved_root))
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self.mod.Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.close_server)

    def close_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)

    def post(self, path, payload):
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=json.dumps(payload).encode(), method="POST")
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            return e.code, None

    def test_unknown_action_is_404_whatever_the_path(self):
        code, _ = self.post("/worktree/bogus", {"path": "file.txt"})
        self.assertEqual(code, 404)
        code, _ = self.post("/worktree/bogus", {"path": "no-such-file.txt"})
        self.assertEqual(code, 404)

    def test_non_object_body_is_bad_request(self):
        # A JSON body that is not an object answers bad request like
        # /beads/ does, instead of dropping the connection.
        for action in ("stage", "commit", "revert"):
            code, body = self.post(f"/worktree/{action}", ["not", "an", "object"])
            self.assertEqual(code, 200, action)
            self.assertFalse(body["ok"])
            self.assertEqual(body["error"], "bad request")

    def test_pull_ignores_its_body(self):
        # The pull takes no arguments: a non-object body still pulls, and
        # the connection stays up with git's own answer.
        code, body = self.post("/worktree/pull", ["not", "an", "object"])
        self.assertEqual(code, 200)
        self.assertFalse(body["ok"])
        self.assertIn("no tracking information", body["error"])

    def test_vanished_path_gets_plain_words(self):
        code, body = self.post("/worktree/stage", {"path": "gone.txt"})
        self.assertEqual(code, 200)
        self.assertFalse(body["ok"])
        self.assertIn("gone.txt", body["error"])
        self.assertIn("has no uncommitted changes any more", body["error"])
        self.assertIn("board will catch up on its next refresh", body["error"])
        self.assertNotIn("not a pending change", body["error"])

    def test_empty_path_is_sensible(self):
        code, body = self.post("/worktree/stage", {"path": ""})
        self.assertEqual(code, 200)
        self.assertFalse(body["ok"])
        self.assertIn("has no uncommitted changes any more", body["error"])
        self.assertFalse(body["error"].startswith(" "))


class ClaimTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="stale-claim-", dir=SCRATCH)
        self.addCleanup(self.temp.cleanup)
        self.work = Path(self.temp.name)
        self.mod, self.src = load_copy(self.work)
        self.saved_bound = dict(self.mod._bound_port)
        self.saved_shutting = dict(self.mod._shutting)
        self.addCleanup(self.restore)
        self.claim = self.work / "claim.json"
        self.root = self.work / "board-root"
        self.root.mkdir()
        self.mod._bound_port.update({
            "port": 54321,
            "claim": str(self.claim),
            "identity": {"root": str(self.root), "pid": 12345, "token": "tok123"},
            "persist": True,
        })
        self.mod._shutting["down"] = False

    def restore(self):
        self.mod._bound_port.clear()
        self.mod._bound_port.update(self.saved_bound)
        self.mod._shutting.clear()
        self.mod._shutting.update(self.saved_shutting)

    def test_missing_claim_comes_back_with_the_same_identity(self):
        m = self.mod
        self.assertFalse(self.claim.exists())
        # What the refresher calls: only a missing file is written.
        m.restore_claim()
        got = json.loads(self.claim.read_text())
        self.assertEqual(got, {"root": str(self.root), "pid": 12345,
                               "token": "tok123", "persist": True})

    def test_empty_claim_is_restored(self):
        m = self.mod
        self.claim.write_text("")
        m.restore_claim()
        got = json.loads(self.claim.read_text())
        self.assertEqual(got["token"], "tok123")

    def test_torn_claim_is_restored(self):
        m = self.mod
        self.claim.write_text("{torn")
        m.restore_claim()
        got = json.loads(self.claim.read_text())
        self.assertEqual(got["token"], "tok123")

    def test_existing_foreign_claim_is_untouched(self):
        m = self.mod
        foreign = {"root": "other", "pid": 999, "token": "x"}
        self.claim.write_text(json.dumps(foreign))
        m.restore_claim()
        self.assertEqual(json.loads(self.claim.read_text()), foreign)

    def test_serve_publish_overwrites(self):
        m = self.mod
        self.claim.write_text(json.dumps({"root": "other"}))
        m.publish_claim()
        got = json.loads(self.claim.read_text())
        self.assertEqual(got["token"], "tok123")

    def test_publish_failure_is_loud(self):
        m = self.mod
        with mock.patch.object(m, "_write_claim_atomically",
                               side_effect=OSError("denied")):
            with mock.patch("sys.stderr") as err:
                m.publish_claim()
        self.assertTrue(err.write.called)

    def test_no_claim_after_shutdown(self):
        m = self.mod
        m.restore_claim()
        self.assertTrue(self.claim.exists())
        self.claim.unlink()
        m._shutting["down"] = True
        m.restore_claim()
        m.publish_claim()
        self.assertFalse(self.claim.exists())

    def test_write_is_atomic(self):
        # A crash mid-write leaves a torn temp beside the claim, never a
        # torn claim: the temp name carries the pid.
        m = self.mod
        self.assertFalse(self.claim.exists())
        with mock.patch.object(m.os, "replace",
                               side_effect=OSError("torn mid-save")):
            m.restore_claim()
        self.assertFalse(self.claim.exists(), "a torn write must not appear")
        temps = [p for p in self.work.glob("claim.json.tmp-*")]
        self.assertTrue(temps, "the torn temp must survive beside the claim")

    def test_refresher_restores_the_claim(self):
        m = self.mod
        self.assertIn("restore_claim", inspect.getsource(m.refresher))


if __name__ == "__main__":
    unittest.main()
