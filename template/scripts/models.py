#!/usr/bin/env python3
"""The one model opencode runs on, and the per-role roster that records it.

    scripts/harness models ensure          # write harness/models.json, pinned
    scripts/harness models ensure --again  # rewrite it even when it's already pinned
    scripts/harness models get <role>      # print the model id a role runs on
    scripts/harness models budget <role>   # print one role's packet budget in tokens

**opencode runs on OPENCODE_MODEL at OPENCODE_VARIANT, and nothing else.**
Every role, every path: agent.py's `opencode run -m`, the generated
.opencode/agent/*.md `model:` lines, opencode.json's pin, and the ensure probe
all read the two constants below. No flag, environment variable, or roster
entry changes them. A roster naming anything else is refused, not quietly
overridden — the incident that put this here (bloomerang-mcp, 2026-11-03) was
a hand-written roster of paid models nothing checked, which spawned ~15
sessions and exhausted the provider's limit. scripts/harness opencode-pin is the
gate step that holds every file to this.

That rule is about opencode only. On a machine with no opencode installed,
agent.py runs roles through the `claude` CLI instead, on the Claude models in
CLAUDE_TIERS / CLAUDE_DEFAULT below — per-tier implement models, one model for
reviewers and every other role. Those are Claude ids, never opencode models:
they are never passed to opencode, and the pin/roster checks above do not
apply to them. `agent_backend()` picks the backend (an override, else an
installed opencode, else an installed claude, else a loud failure); tiers
change nothing on the opencode backend, where the pin still rules.

harness/models.json is tracked and committed: the pinned baseline every
fresh clone starts with, so no setup step has to write it. It no longer
chooses anything: it records the pin per role, plus an optional "context"
that overrides the packet budget. `ensure` writes it without prompting —
the Claude Code desktop app and every hook run without a terminal, and a
setup step that needs one is a setup step that gets skipped and
hand-written. A roster carrying a foreign model or variant is rewritten by
`ensure`, which names what it replaced; every other reader refuses it.
Checkouts from before the roster was tracked have no file at all, and that
stays passing: every reader treats a missing roster or entry as the pin
applying anyway — `scripts/harness models ensure` backfills it.

A role's packet budget is its explicit "context", else the limit opencode's
cached models.dev catalog lists for the pinned model, else OPENCODE_CONTEXT —
the pin's window as the catalog listed it when the pin was set, so a machine
whose opencode never cached the catalog (or has no opencode at all) doesn't
refuse every ordinary packet. "context" is a per-role token budget override
in tokens: scripts/harness review sizes each review packet against the smallest
budget across the reviewing roles and refuses packets no reviewer can read
whole. `budget` never prompts, so review.sh can call it from hooks and
gates.
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

# The project this script describes: the caller's checkout, not wherever the
# script file lives. Same path when run as an installed copy.
ROOT = Path(os.environ.get("HARNESS_PROJECT")
            or Path(__file__).resolve().parent.parent)
ROSTER = ROOT / "harness/models.json"

# The policy. The only definition of the model and variant in the harness —
# change it here or nowhere, and the gate re-checks every file against it.
OPENCODE_MODEL = "opencode/muse-ember-1.1-free"
OPENCODE_VARIANT = "max"
# opencode 2 takes the variant on -m as provider/model#variant.
OPENCODE_MODEL_ARG = f"{OPENCODE_MODEL}#{OPENCODE_VARIANT}"
# The pin's context window in tokens, per models.dev on 2026-12-16 — the
# budget fallback when opencode's catalog cache has no entry. Move it with
# the pin.
OPENCODE_CONTEXT = 1048576

ROLES = (
    "reviewer-taste",
    "reviewer-correctness",
    "reviewer-design",
    "librarian",
    "implement",
    "summarize",
)

# The claude backend's tiers (see the module docstring): implement-only, so a
# brief can ask for rote work on a cheaper model without touching the pin.
# Effort is medium everywhere — the tier picks the model, not the effort.
CLAUDE_TIERS = {
    "rote": ("claude-sonnet-5-5", "medium"),
    "typical": ("claude-opus-5-5", "medium"),
    "open-ended": ("claude-fable-5-2", "medium"),
}
DEFAULT_TIER = "typical"
# Every tier name, rendered once from the table so error and usage text in
# agent.py and here cannot drift apart as tiers are added.
TIER_LIST = "|".join(CLAUDE_TIERS)
# Reviewers, the librarian, the reflector and every other role on claude.
CLAUDE_DEFAULT = ("claude-opus-5-5", "medium")


class ForeignModel(Exception):
    """A roster entry names a model or variant other than the pin."""


class AgentBackendError(RuntimeError):
    """No agent backend can be chosen: a bad override, or neither CLI found."""


def opencode_bin():
    """The opencode CLI: $OPENCODE_BIN, then PATH, then the official
    installer's ~/.opencode/bin. The installer puts that directory on PATH
    only in ~/.zshrc, which the non-interactive shells agents run in (the
    Claude Code desktop app, Codex) never source, so PATH alone misses a
    working install. Falls back to the bare name, so a missing CLI still
    surfaces as FileNotFoundError at the call site."""
    explicit = os.environ.get("OPENCODE_BIN")
    if explicit:
        return explicit
    found = shutil.which("opencode")
    if found:
        return found
    installed = Path.home() / ".opencode/bin/opencode"
    return str(installed) if os.access(installed, os.X_OK) else "opencode"


def _is_executable_file(path):
    return Path(path).is_file() and os.access(path, os.X_OK)


def _opencode_installed():
    """Whether opencode_bin() resolved to a real, executable file. The bare
    "opencode" fallback (nothing found) must not count, or every machine
    would look opencode-installed and the claude backend could never win."""
    resolved = opencode_bin()
    if "/" in resolved:
        return _is_executable_file(resolved)
    found = shutil.which(resolved)
    return bool(found) and _is_executable_file(found)


def claude_bin():
    """The claude CLI: PATH, then the local installer's
    ~/.claude/local/claude. None when neither is there."""
    found = shutil.which("claude")
    if found:
        return found
    local = Path.home() / ".claude/local/claude"
    return str(local) if _is_executable_file(local) else None


def agent_backend():
    """Which CLI agent.py spawns roles through: "opencode" or "claude".

    HARNESS_AGENT_BACKEND wins when set (any other value fails loudly). Else
    an installed opencode wins — on a machine that has it, whatever else is
    on PATH, roles must keep running on the pin exactly as they always have.
    Else an installed claude. Else neither CLI exists to run anything, so
    fail loudly rather than guess: silently switching a machine that expects
    the pin onto paid Claude models is the failure this ordering prevents.
    Version checking is not part of detection: an old opencode still counts
    as installed here, and require_opencode_v2() refuses it afterwards."""
    override = os.environ.get("HARNESS_AGENT_BACKEND", "").strip()
    if override:
        if override not in ("opencode", "claude"):
            raise AgentBackendError(
                f"HARNESS_AGENT_BACKEND={override!r} is not a backend — "
                f"set it to 'opencode' or 'claude'")
        return override
    explicit = os.environ.get("OPENCODE_BIN", "")
    if explicit.strip() and not _opencode_installed():
        # An explicit OPENCODE_BIN is a promise that opencode lives there;
        # falling through to claude would hide the broken pointer and
        # silently move every role onto paid Claude models.
        raise AgentBackendError(
            f"OPENCODE_BIN={explicit!r} is not an executable opencode — "
            f"opencode was expected there, so refusing to fall through "
            f"to claude; fix OPENCODE_BIN or unset it")
    if _opencode_installed():
        return "opencode"
    if claude_bin():
        return "claude"
    raise AgentBackendError(
        "neither opencode nor claude found — opencode is not on PATH or in "
        "~/.opencode/bin, and claude is not on PATH or at "
        "~/.claude/local/claude. Install opencode with "
        "`curl -fsSL https://opencode.ai/v2/install | bash` or install "
        "Claude Code so `claude` is on PATH (or at ~/.claude/local/claude), "
        "or set HARNESS_AGENT_BACKEND=opencode|claude to force one")


def claude_model_for(role, tier=None):
    """The (model id, effort) a role runs on through the claude backend.
    Only implement has tiers; reviewers and every other role share
    CLAUDE_DEFAULT. An unknown implement tier fails loudly naming every
    tier, even though agent.py's --tier parsing rejects it first."""
    if role == "implement":
        tier = tier or DEFAULT_TIER
        if tier not in CLAUDE_TIERS:
            raise ValueError(f"unknown tier {tier!r} — use {TIER_LIST}")
        return CLAUDE_TIERS[tier]
    return CLAUDE_DEFAULT


# Long enough for a cold hosted model to answer two words; short enough that
# a dead pin fails fast at setup rather than hanging it.
PROBE_TIMEOUT_SECONDS = 120

PROBE_PROMPT = "Reply with the word ok and nothing else."


def probe_error(stdout, returncode, stderr):
    """The failure line from `opencode run --format json` output — None when
    the run answered. Only the error is read: a probe's reply is discarded."""
    errors, texts = [], []
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") == "error":
            error = event.get("error", {})
            if isinstance(error, dict):
                data = error.get("data", {})
                message = data.get("message") if isinstance(data, dict) else None
                message = (message or error.get("message")
                           or error.get("name") or str(error))
                errors.append(message)
            else:
                errors.append(str(error))
        elif event.get("type") == "text":
            part = event.get("part", {})
            text = part.get("text", "") if isinstance(part, dict) else ""
            if isinstance(text, str) and text.strip():
                texts.append(text)
    if errors:
        return errors[0]
    if returncode == 0 and texts:
        return None
    lines = (stderr or stdout).strip().splitlines()[-3:]
    detail = "with no reply" if returncode == 0 else f"exited {returncode}"
    suffix = " — " + " / ".join(t.strip() for t in lines if t.strip()) if lines else ""
    return f"opencode run {detail}{suffix}"


def probe_pinned():
    """None when a trivial run on the pinned model answers, else the failure
    line. `ensure` runs it in a terminal only: it costs a provider call, and a
    hook paying that on every fresh clone is how small costs compound."""
    try:
        out = subprocess.run([opencode_bin(), "run", "--standalone", "--format", "json",
                              "-m", OPENCODE_MODEL_ARG, "--", PROBE_PROMPT],
                             capture_output=True, text=True,
                             stdin=subprocess.DEVNULL, cwd=ROOT,
                             timeout=PROBE_TIMEOUT_SECONDS)
    except FileNotFoundError:
        return "opencode is not on PATH — cannot probe"
    except OSError as exc:
        return f"opencode can't be run ({exc}) — cannot probe"
    except subprocess.TimeoutExpired:
        return (f"no reply in {PROBE_TIMEOUT_SECONDS}s — the model may be slow "
                f"rather than dead")
    return probe_error(out.stdout, out.returncode, out.stderr)


def load():
    try:
        data = json.loads(ROSTER.read_text())
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def pin_problem(role, entry):
    """Why a roster entry breaks the pin, or None when it holds it. A missing
    model or variant counts: an entry that doesn't state the pin can't be told
    apart from one somebody meant to change."""
    if not isinstance(entry, dict):
        return (f"harness/models.json gives {role} {entry!r}, not an entry; "
                f"opencode runs only on {OPENCODE_MODEL} at {OPENCODE_VARIANT}")
    model, variant = entry.get("model"), entry.get("variant")
    if model == OPENCODE_MODEL and variant == OPENCODE_VARIANT:
        return None
    return (f"harness/models.json gives {role} model {model!r} variant "
            f"{variant!r}; opencode runs only on {OPENCODE_MODEL} at "
            f"{OPENCODE_VARIANT}")


def model_is_pinned(value, variant=None):
    """Whether a config `model` value (string or {providerID, model, variant})
    plus a sibling `variant`, if any, lands on the pin. Shared by the
    opencode-pin.py gate and the opencode-agents.py merge-writer, so the two
    agree on what counts as pinned."""
    if isinstance(value, dict):
        provider, name = value.get("providerID"), value.get("model")
        model = f"{provider}/{name}" if provider and name else None
        variant = value.get("variant", variant)
    else:
        model, _, suffix = str(value).partition("#")
        variant = suffix or variant
    return model == OPENCODE_MODEL and variant == OPENCODE_VARIANT


def foreign_entries():
    """{role: problem} for every roster entry that breaks the pin."""
    problems = {}
    for role, entry in load().items():
        problem = pin_problem(role, entry)
        if problem:
            problems[role] = problem
    return problems


def roster_state():
    """missing | invalid | foreign | partial | ok. Anything but ok is what
    `ensure` rewrites; callers that only report use it to say which."""
    if not ROSTER.exists():
        return "missing"
    try:
        data = json.loads(ROSTER.read_text())
    except Exception:
        return "invalid"
    if not isinstance(data, dict):
        return "invalid"
    if foreign_entries():
        return "foreign"
    return "ok" if all(role in data for role in ROLES) else "partial"


def require_pinned(role):
    """Raise ForeignModel when the roster gives `role` anything but the pin.
    An absent roster or entry passes — the pin applies without one."""
    entry = load().get(role)
    if entry is not None:
        problem = pin_problem(role, entry)
        if problem:
            raise ForeignModel(problem + " — run scripts/harness models ensure "
                               "to rewrite the roster pinned")


def model_for(role):
    """The model a role runs on: always the pin. Raises ForeignModel rather
    than override a roster that says otherwise, so the drift gets fixed."""
    require_pinned(role)
    return OPENCODE_MODEL


def variant_for(role):
    """The variant a role runs at: always the pin, on the same terms."""
    require_pinned(role)
    return OPENCODE_VARIANT


def catalog_entry(model):
    """The models.dev catalog entry for `model` (provider/name), or None when
    opencode's cache has no such entry. opencode 2 dropped `models --verbose`;
    this cache is what's left to ask."""
    provider, _, name = model.partition("/")
    if not name:
        return None
    cache = (Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
             / "opencode/models.json")
    try:
        entry = json.loads(cache.read_text())[provider]["models"][name]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return entry if isinstance(entry, dict) else None


def catalog_context(model):
    """The context limit opencode's cached models.dev catalog lists for `model`,
    or None when the cache has no entry."""
    entry = catalog_entry(model)
    if entry is None:
        return None
    limit = entry.get("limit", {})
    context = limit.get("context") if isinstance(limit, dict) else None
    if isinstance(context, bool) or not isinstance(context, int):
        return None
    return context if context > 0 else None


def explicit_context(entry):
    """A roster entry's "context" as a positive int, or None. Misshapen values
    fall through to the catalog, like every other tolerant read here."""
    if not isinstance(entry, dict):
        return None
    context = entry.get("context")
    # bool subclasses int, so `true` would otherwise read as a 1-token budget.
    if isinstance(context, bool):
        return None
    if isinstance(context, int) and context > 0:
        return context
    if isinstance(context, float) and context.is_integer() and context > 0:
        return int(context)
    if isinstance(context, str) and context.isdigit() and int(context) > 0:
        return int(context)
    return None


def budget_for(role):
    """The packet budget in tokens for a role, or 0 for a role the harness
    doesn't know. Raises ForeignModel like model_for. Never prompts."""
    entry = load().get(role)
    if role not in ROLES and entry is None:
        return 0
    model = model_for(role)
    return explicit_context(entry) or catalog_context(model) or OPENCODE_CONTEXT


def pinned_roster(previous):
    """Every harness role, plus any extra role the previous roster carried,
    pinned. An entry's "context" is kept only when it was measured for the
    pinned model: a 16k budget from a local model would refuse every packet
    the pin's 1M window reads whole."""
    roster = {}
    for role in sorted(set(ROLES) | set(previous)):
        entry = {"model": OPENCODE_MODEL, "variant": OPENCODE_VARIANT}
        kept = previous.get(role)
        same_model = isinstance(kept, dict) and kept.get("model") == OPENCODE_MODEL
        context = explicit_context(kept) if same_model else None
        if context:
            entry["context"] = context
        roster[role] = entry
    return roster


def ensure(again=False):
    """Write the pinned roster unless it's already there. Never prompts, so it
    behaves the same in a terminal, a hook, and the desktop app."""
    state = roster_state()
    if state == "ok" and not again:
        return 0
    if state == "invalid":
        print("harness/models.json was unreadable — rewriting it pinned.",
              file=sys.stderr)
    for problem in foreign_entries().values():
        print(f"replacing a foreign roster entry: {problem}.", file=sys.stderr)
    roster = pinned_roster(load())
    ROSTER.parent.mkdir(parents=True, exist_ok=True)
    ROSTER.write_text(json.dumps(roster, indent=2, sort_keys=True) + "\n")
    print(f"wrote {len(roster)} roles → {ROSTER.relative_to(ROOT)}, all on "
          f"{OPENCODE_MODEL} at {OPENCODE_VARIANT}")
    if sys.stdin.isatty() and shutil.which(opencode_bin()):
        error = probe_pinned()
        if error:
            print(f"  ! probe of {OPENCODE_MODEL_ARG} failed: {error}\n"
                  f"    opencode roles fail until it answers — there is no "
                  f"other model to fall back to, by design.", file=sys.stderr)
    return 0


def usage():
    print(__doc__.strip().splitlines()[0], file=sys.stderr)
    print("usage: scripts/harness models ensure [--again] | get <role> | budget <role>",
          file=sys.stderr)
    sys.exit(2)


def main(args):
    if args[:1] == ["ensure"] and args[1:] in ([], ["--again"]):
        return ensure(again=bool(args[1:]))
    if len(args) != 2 or args[0] not in ("get", "budget"):
        usage()
    command, role = args
    if command == "get":
        print(model_for(role))
        return 0
    budget = budget_for(role)
    if not budget:
        print(f"no budget for '{role}' — not a harness role", file=sys.stderr)
        return 1
    print(budget)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except ForeignModel as exc:
        print(f"models.py: {exc}", file=sys.stderr)
        sys.exit(1)
