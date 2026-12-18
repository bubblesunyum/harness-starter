#!/usr/bin/env python3
"""Exercise models.py — the pin, the roster that records it, the ensure probe
and the packet budget — against a fake opencode on PATH.

    python3 scripts/test-models-probe.py

What's under test: the probe sends only the pinned model, `ensure` writes
the pinned roster with or without a terminal and never offers another model,
and a roster naming anything else is refused by every reader.
"""

import contextlib
import json
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))
import models

# Replays $FAKE_EVENTS on stdout for `run`, records argv; anything else exits 2.
FAKE_OPENCODE = """#!/usr/bin/env python3
import json, os, sys, time
log = os.environ["FAKE_LOG"]
with open(log, "a") as f:
    f.write(json.dumps({"argv": sys.argv[1:]}) + "\\n")
if sys.argv[1] == "run":
    time.sleep(float(os.environ.get("FAKE_SLEEP", "0")))
    sys.stdout.write(os.environ.get("FAKE_EVENTS", ""))
    sys.stderr.write(os.environ.get("FAKE_STDERR", ""))
    sys.exit(int(os.environ.get("FAKE_EXIT", "0")))
sys.exit(2)
"""


def text_event(text, session="ses_fake"):
    return json.dumps({"type": "text", "sessionID": session,
                       "part": {"type": "text", "text": text}}) + "\n"


def error_event(message):
    return json.dumps({"type": "error", "sessionID": "ses_fake",
                       "error": {"name": "APIError", "data": {"message": message}}}) + "\n"


class ProbeErrorTests(unittest.TestCase):
    def test_error_event_reads_the_message(self):
        err = models.probe_error(error_event("region not enabled for this model"), 1, "")
        self.assertEqual(err, "region not enabled for this model")

    def test_error_without_a_message_falls_back_to_the_name(self):
        out = json.dumps({"type": "error", "error": {"name": "APIError"}}) + "\n"
        self.assertEqual(models.probe_error(out, 1, ""), "APIError")

    def test_junk_lines_and_foreign_shapes_are_skipped(self):
        out = "not json\n[1, 2]\n" + text_event("ok")
        self.assertIsNone(models.probe_error(out, 0, ""))

    def test_answered_run_is_no_error(self):
        self.assertIsNone(models.probe_error(text_event("ok"), 0, ""))

    def test_failed_run_with_no_reply_names_the_exit_and_stderr(self):
        err = models.probe_error("", 1, "boom\nwent wrong\n")
        self.assertIn("exited 1", err)
        self.assertIn("went wrong", err)

    def test_clean_exit_with_no_reply_says_so(self):
        self.assertIn("no reply", models.probe_error("", 0, ""))


class ProbePinnedTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="models probe ")
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        bin_dir = root / "bin"
        bin_dir.mkdir()
        fake = bin_dir / "opencode"
        fake.write_text(FAKE_OPENCODE)
        fake.chmod(0o755)
        self.log = root / "calls.jsonl"
        self.env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}",
                        FAKE_LOG=str(self.log),
                        FAKE_EVENTS=text_event("ok"))
        self.env.pop("OPENCODE_BIN", None)

    def calls(self):
        if not self.log.exists():
            return []
        return [json.loads(l)["argv"] for l in self.log.read_text().splitlines()]

    def test_the_probe_sends_the_pin_and_only_the_pin(self):
        with mock.patch.dict(os.environ, self.env):
            err = models.probe_pinned()
        self.assertIsNone(err)
        argv = self.calls()[0]
        self.assertEqual(argv[argv.index("-m") + 1], models.OPENCODE_MODEL_ARG)
        self.assertIn("--standalone", argv)
        self.assertNotIn("--variant", argv)
        self.assertEqual(argv[-1], models.PROBE_PROMPT)

    def test_provider_error_is_the_failure_line(self):
        env = dict(self.env, FAKE_EVENTS=error_event("region not enabled"),
                   FAKE_EXIT="1")
        with mock.patch.dict(os.environ, env):
            err = models.probe_pinned()
        self.assertEqual(err, "region not enabled")

    def test_live_error_shape_reads_the_message(self):
        out = json.dumps({"type": "error",
                          "error": {"type": "provider.no-route",
                                    "message": "Model unavailable: x/y"}}) + "\n"
        self.assertEqual(models.probe_error(out, 1, ""), "Model unavailable: x/y")

    def test_missing_opencode_is_named(self):
        # An empty HOME so the ~/.opencode/bin fallback misses too: without
        # it the test reads this machine's real install instead of nothing.
        home = Path(self.temp.name) / "home"
        home.mkdir()
        with mock.patch.dict(os.environ, {"PATH": self.temp.name,
                                           "HOME": str(home)}):
            err = models.probe_pinned()
        self.assertIn("cannot probe", err)

    def test_hung_model_reports_the_timeout(self):
        env = dict(self.env, FAKE_SLEEP="5")
        with mock.patch.dict(os.environ, env):
            with mock.patch.object(models, "PROBE_TIMEOUT_SECONDS", 1):
                err = models.probe_pinned()
        self.assertIn("no reply in 1s", err)


class RosterTests(unittest.TestCase):
    """ensure, the readers, and the states between them, in a throwaway root."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="models roster ")
        self.addCleanup(self.temp.cleanup)
        self.fake_root = Path(self.temp.name)
        self.roster = self.fake_root / "harness" / "models.json"
        for patch in (mock.patch.object(models, "ROOT", self.fake_root),
                      mock.patch.object(models, "ROSTER", self.roster)):
            patch.start()
            self.addCleanup(patch.stop)

    def write(self, data):
        self.roster.parent.mkdir(parents=True, exist_ok=True)
        self.roster.write_text(data if isinstance(data, str) else json.dumps(data))

    def ensure(self, tty, again=False, probe=None):
        stdin = mock.Mock()
        stdin.isatty.return_value = tty
        probes = []

        def fake_probe():
            probes.append(True)
            return probe

        err = io.StringIO()
        with mock.patch.object(models.sys, "stdin", stdin), \
             mock.patch.object(models, "probe_pinned", side_effect=fake_probe), \
             mock.patch.object(models.shutil, "which", return_value="/fake/opencode"), \
             mock.patch("builtins.input", side_effect=AssertionError("ensure prompted")), \
             mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", err):
            self.assertEqual(models.ensure(again=again), 0)
        return json.loads(self.roster.read_text()), probes, err.getvalue()

    def assert_pinned(self, roster):
        self.assertEqual(set(roster), set(models.ROLES) | set(roster))
        for role, entry in roster.items():
            self.assertEqual((entry["model"], entry["variant"]),
                             (models.OPENCODE_MODEL, models.OPENCODE_VARIANT), role)

    def test_no_terminal_writes_the_pinned_roster_without_probing(self):
        roster, probes, _ = self.ensure(tty=False)
        self.assert_pinned(roster)
        self.assertEqual(set(roster), set(models.ROLES))
        self.assertEqual(probes, [])
        self.assertEqual(models.roster_state(), "ok")

    def test_a_terminal_probes_the_pin_once_and_offers_nothing_else(self):
        roster, probes, _ = self.ensure(tty=True)
        self.assert_pinned(roster)
        self.assertEqual(probes, [True])

    def test_a_failed_probe_still_writes_the_pin_and_says_so(self):
        roster, _, err = self.ensure(tty=True, probe="region not enabled")
        self.assert_pinned(roster)
        self.assertIn("region not enabled", err)

    def test_a_foreign_roster_is_rewritten_and_named(self):
        self.write({"implement": {"model": "opencode-go/cheap", "variant": "low",
                                  "context": 99},
                    "custom": "ollama/qwen3:4b"})
        self.assertEqual(models.roster_state(), "foreign")
        roster, _, err = self.ensure(tty=False)
        self.assert_pinned(roster)
        self.assertIn("custom", roster)
        self.assertIn("opencode-go/cheap", err)
        # Measured for another model, so it says nothing about the pin's window.
        self.assertNotIn("context", roster["implement"])

    def test_a_context_measured_for_the_pin_survives_a_rewrite(self):
        self.write({"implement": {"model": models.OPENCODE_MODEL, "variant": "low",
                                  "context": 99}})
        roster, _, _ = self.ensure(tty=False)
        self.assertEqual(roster["implement"]["context"], 99)

    def test_a_corrupt_roster_is_rewritten(self):
        self.write("{not json")
        self.assertEqual(models.roster_state(), "invalid")
        roster, _, err = self.ensure(tty=False)
        self.assert_pinned(roster)
        self.assertIn("unreadable", err)

    def test_a_pinned_roster_is_left_alone(self):
        self.ensure(tty=False)
        before = self.roster.read_text()
        self.ensure(tty=True)
        self.assertEqual(self.roster.read_text(), before)

    def test_readers_return_the_pin_with_or_without_a_roster(self):
        self.assertEqual(models.model_for("implement"), models.OPENCODE_MODEL)
        self.assertEqual(models.variant_for("implement"), models.OPENCODE_VARIANT)
        self.ensure(tty=False)
        self.assertEqual(models.model_for("reviewer-taste"), models.OPENCODE_MODEL)

    def test_readers_refuse_a_foreign_model_or_variant(self):
        for entry in ({"model": "opencode-go/cheap", "variant": "xhigh"},
                      {"model": models.OPENCODE_MODEL, "variant": "low"},
                      {"model": models.OPENCODE_MODEL},
                      "opencode-go/cheap"):
            with self.subTest(entry=entry):
                self.write({"implement": entry})
                for reader in (models.model_for, models.variant_for, models.budget_for):
                    with self.assertRaises(models.ForeignModel):
                        reader("implement")


class BudgetTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="models budget ")
        self.addCleanup(self.temp.cleanup)
        self.fake_root = Path(self.temp.name)
        self.roster = self.fake_root / "harness" / "models.json"
        self.xdg = self.fake_root / "cache"

    def budget(self, role, context=None, catalog="absent"):
        entry = {"model": models.OPENCODE_MODEL, "variant": models.OPENCODE_VARIANT}
        if context is not None:
            entry["context"] = context
        self.roster.parent.mkdir(parents=True, exist_ok=True)
        self.roster.write_text(json.dumps({"reviewer-taste": entry}))
        if catalog != "absent":
            cache_file = self.xdg / "opencode" / "models.json"
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            cache_file.write_text(json.dumps(catalog) if not isinstance(catalog, str)
                                  else catalog)
        with mock.patch.object(models, "ROOT", self.fake_root), \
             mock.patch.object(models, "ROSTER", self.roster), \
             mock.patch.dict(os.environ, {"XDG_CACHE_HOME": str(self.xdg)}):
            return models.budget_for(role)

    def catalog(self, context):
        provider, _, name = models.OPENCODE_MODEL.partition("/")
        return {provider: {"models": {name: {"limit": {"context": context}}}}}

    def test_explicit_context_wins_over_the_catalog(self):
        self.assertEqual(self.budget("reviewer-taste", 99, self.catalog(1048576)), 99)

    def test_catalog_limit_wins_over_the_pins_fallback(self):
        self.assertEqual(self.budget("reviewer-taste", catalog=self.catalog(2000)), 2000)

    def test_missing_cache_falls_back_to_the_pins_window(self):
        # A machine whose opencode never cached the catalog must not refuse
        # every ordinary packet at 8192.
        self.assertEqual(self.budget("reviewer-taste"), models.OPENCODE_CONTEXT)

    def test_misshapen_values_fall_back(self):
        for context in (True, 0, -5, "x", 1.5):
            with self.subTest(context=context):
                self.assertEqual(self.budget("reviewer-taste", context),
                                 models.OPENCODE_CONTEXT)
        for catalog in ("not json", {}, self.catalog(0), self.catalog(True),
                        self.catalog("1048576")):
            with self.subTest(catalog=catalog):
                self.assertEqual(self.budget("reviewer-taste", catalog=catalog),
                                 models.OPENCODE_CONTEXT)

    def test_a_role_with_no_roster_entry_still_has_the_pins_budget(self):
        self.assertEqual(self.budget("reviewer-design"), models.OPENCODE_CONTEXT)

    def test_an_unknown_role_has_no_budget(self):
        self.assertEqual(self.budget("nonsense"), 0)


class BackendDetectionTests(unittest.TestCase):
    """agent_backend(): override, then an installed opencode, then an
    installed claude, else a loud failure. OPENCODE_BIN and
    HARNESS_AGENT_BACKEND are popped in every case — this Mac really has an
    opencode in ~/.opencode/bin, and a test that inherits that (or an
    exported override) would prove nothing."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="models backend ")
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.home = root / "home"
        self.home.mkdir()
        self.empty = root / "empty"
        self.empty.mkdir()
        self.both = root / "both"
        self.only_opencode = root / "only-opencode"
        self.only_claude = root / "only-claude"
        for directory, names in ((self.both, ("opencode", "claude")),
                                 (self.only_opencode, ("opencode",)),
                                 (self.only_claude, ("claude",))):
            directory.mkdir()
            for name in names:
                self._fake(directory / name)
        self.installer_home = root / "installer-home"
        self._fake(self.installer_home / ".opencode/bin/opencode")
        self.local_home = root / "local-home"
        self._fake(self.local_home / ".claude/local/claude")

    def _fake(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/bin/sh\nexit 0\n")
        path.chmod(0o755)
        return path

    @contextlib.contextmanager
    def _patched(self, path=None, home=None, override=None):
        env = {"PATH": str(path or self.empty), "HOME": str(home or self.home)}
        if override is not None:
            env["HARNESS_AGENT_BACKEND"] = override
        with mock.patch.dict(os.environ):
            os.environ.pop("OPENCODE_BIN", None)
            os.environ.pop("HARNESS_AGENT_BACKEND", None)
            os.environ.update(env)
            yield

    def test_the_override_wins_over_everything_installed(self):
        with self._patched(path=self.both, override="claude"):
            self.assertEqual(models.agent_backend(), "claude")
        with self._patched(path=self.empty, override="opencode"):
            self.assertEqual(models.agent_backend(), "opencode")

    def test_an_installed_opencode_wins_even_with_claude_present(self):
        # The bubbles'-Mac path: tiers must change nothing there.
        with self._patched(path=self.both):
            self.assertEqual(models.agent_backend(), "opencode")

    def test_the_installer_bin_counts_as_installed_off_path(self):
        with self._patched(path=self.only_claude, home=self.installer_home):
            self.assertEqual(models.agent_backend(), "opencode")

    def test_claude_wins_when_there_is_no_opencode(self):
        with self._patched(path=self.only_claude):
            self.assertEqual(models.agent_backend(), "claude")

    def test_the_local_claude_install_counts_off_path(self):
        with self._patched(path=self.empty, home=self.local_home):
            self.assertEqual(models.agent_backend(), "claude")

    def test_the_bare_opencode_fallback_is_not_an_install(self):
        # opencode_bin() falls back to the bare name when nothing is found;
        # counting that as present would make the claude backend unreachable.
        with self._patched(path=self.only_claude):
            self.assertEqual(models.opencode_bin(), "opencode")
            self.assertEqual(models.agent_backend(), "claude")

    def test_neither_cli_fails_loudly_naming_both_installs(self):
        with self._patched(path=self.empty):
            with self.assertRaises(models.AgentBackendError) as caught:
                models.agent_backend()
        message = str(caught.exception)
        self.assertIn("neither opencode nor claude", message)
        self.assertIn("opencode.ai/v2/install", message)
        self.assertIn("Claude Code", message)
        self.assertIn("HARNESS_AGENT_BACKEND=opencode|claude", message)

    def test_a_bad_override_value_names_the_two_choices(self):
        with self._patched(path=self.both, override="codex"):
            with self.assertRaises(models.AgentBackendError) as caught:
                models.agent_backend()
        message = str(caught.exception)
        self.assertIn("HARNESS_AGENT_BACKEND='codex'", message)
        self.assertIn("'opencode'", message)
        self.assertIn("'claude'", message)

    def test_a_broken_explicit_opencode_bin_fails_loudly_instead_of_claude(self):
        # OPENCODE_BIN promised opencode at that path; a missing or
        # non-executable file there must not silently select claude.
        not_executable = self.empty / "opencode"
        not_executable.write_text("#!/bin/sh\nexit 0\n")
        not_executable.chmod(0o644)
        for broken in (str(self.empty / "no-such-opencode"),
                       str(not_executable)):
            with self.subTest(broken=broken):
                with self._patched(path=self.only_claude):
                    os.environ["OPENCODE_BIN"] = broken
                    with self.assertRaises(models.AgentBackendError) as caught:
                        models.agent_backend()
                message = str(caught.exception)
                self.assertIn(broken, message)
                self.assertIn("OPENCODE_BIN", message)
                self.assertIn("opencode was expected", message)

    def test_a_working_explicit_opencode_bin_selects_opencode(self):
        with self._patched(path=self.only_claude):
            os.environ["OPENCODE_BIN"] = str(self.only_opencode / "opencode")
            self.assertEqual(models.agent_backend(), "opencode")


class ClaudeTierTests(unittest.TestCase):
    """The tier table models.py owns for the claude backend, and only it."""

    def test_the_tier_table_is_exactly_the_three_named_tiers(self):
        self.assertEqual(models.CLAUDE_TIERS, {
            "rote": ("claude-sonnet-5-5", "medium"),
            "typical": ("claude-opus-5-5", "medium"),
            "open-ended": ("claude-fable-5-2", "medium"),
        })
        self.assertEqual(list(models.CLAUDE_TIERS),
                         ["rote", "typical", "open-ended"])
        self.assertEqual(models.DEFAULT_TIER, "typical")
        self.assertEqual(models.CLAUDE_DEFAULT, ("claude-opus-5-5", "medium"))

    def test_implement_tiers_and_the_default(self):
        self.assertEqual(models.claude_model_for("implement", "rote"),
                         ("claude-sonnet-5-5", "medium"))
        self.assertEqual(models.claude_model_for("implement", "typical"),
                         ("claude-opus-5-5", "medium"))
        self.assertEqual(models.claude_model_for("implement", "open-ended"),
                         ("claude-fable-5-2", "medium"))
        self.assertEqual(models.claude_model_for("implement"),
                         ("claude-opus-5-5", "medium"))
        self.assertEqual(models.claude_model_for("implement", None),
                         ("claude-opus-5-5", "medium"))

    def test_reviewers_and_every_other_role_share_the_default_model(self):
        for role in ("reviewer-taste", "reviewer-correctness",
                     "reviewer-design", "librarian", "summarize",
                     "reflector", "anything-else"):
            with self.subTest(role=role):
                self.assertEqual(models.claude_model_for(role),
                                 models.CLAUDE_DEFAULT)

    def test_an_unknown_tier_fails_naming_the_three(self):
        with self.assertRaises(ValueError) as caught:
            models.claude_model_for("implement", "bulk")
        for tier in ("rote", "typical", "open-ended"):
            self.assertIn(tier, str(caught.exception))

    def test_claude_ids_are_never_opencode_models(self):
        # The pin rule is about opencode; Claude ids must not look like
        # another opencode model the pin gate would (or should) refuse.
        ids = {model for model, _ in models.CLAUDE_TIERS.values()}
        ids.add(models.CLAUDE_DEFAULT[0])
        self.assertNotIn(models.OPENCODE_MODEL, ids)
        for model in ids:
            self.assertTrue(model.startswith("claude-"), model)
            self.assertNotIn("/", model)


if __name__ == "__main__":
    unittest.main()
