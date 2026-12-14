#!/usr/bin/env python3
"""orchestrate-setup.py - bootstrap/teardown for an orchestrate session.

  doctor [--repo PATH]                          read-only prerequisite check (exit 0 ok, 1 hard-fail)
  up --team NAME --repo PATH [--spacing SEC]    arm a session (scaffold + marker + armed self-test)
  down [--team NAME]                            disarm (rm marker + print teardown checklist)

Design: ~/.claude/skills/orchestrate/design/DESIGN-phase2-setup.md
All real paths come from env vars (see below) so the harness drives temp fixtures.
"""
import argparse
import datetime
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time


def _int_env(name, default, minimum=None):
    """Parse an int env var, falling back to default on absent-or-malformed (no
    ugly import-time traceback from a typo in an obscure override). When `minimum`
    is given, a parsed value below it is clamped UP to default (not to the minimum),
    so e.g. a TTL of 0 or negative cannot turn the floor into a footgun."""
    try:
        val = int(os.environ.get(name, str(default)))
    except ValueError:
        return default
    if minimum is not None and val < minimum:
        return default
    return val


HOME = os.path.expanduser("~")
SETTINGS = os.environ.get("ORCHESTRATE_SETTINGS", os.path.join(HOME, ".claude", "settings.json"))
FLOOR_DIR = os.environ.get("ORCHESTRATE_FLOOR_DIR", os.path.join(HOME, ".claude", "orchestrate-floor.d"))
# minimum=1: a TTL of 0/negative would make _gc_stale_tombstones treat EVERY marker
# (including a live foreign session's fresh one) as stale and delete it - the cardinal
# P3-A cross-session-disarm sin. Clamp back to the default instead.
TTL_HOURS = _int_env("ORCHESTRATE_FLOOR_TTL_HOURS", 72, minimum=1)
GUARD = os.environ.get("ORCHESTRATE_GUARD", os.path.join(HOME, ".claude", "scripts", "orchestrate-guard.sh"))
# The BUNDLED guard ships beside this script (scripts/orchestrate-guard.sh). `configure` copies it
# to the stable GUARD path so a fresh plugin install has a working floor at the path the
# settings.json hook points at (Option A - the floor is settings-resident, never plugin-gated; see
# skills/orchestrate/design/DESIGN-plugin-floor-lifecycle.md). Env-overridable so the harness can point it at a fixture.
BUNDLED_GUARD = os.environ.get("ORCHESTRATE_BUNDLED_GUARD",
    os.path.join(os.path.dirname(os.path.realpath(__file__)), "orchestrate-guard.sh"))
# The WARN-level steering hook (#95) - a SEPARATE script from the deny-floor guard. Deployed to the
# stable STEER path the same Option-A way, and wired as advisory Edit/Write/Bash/Read/Agent PreToolUse hooks.
# Advisory + opt-out-able (`configure --no-steer`), so doctor only ever WARNs about it, never FAILs.
STEER = os.environ.get("ORCHESTRATE_STEER", os.path.join(HOME, ".claude", "scripts", "orchestrate-steer.sh"))
BUNDLED_STEER = os.environ.get("ORCHESTRATE_BUNDLED_STEER",
    os.path.join(os.path.dirname(os.path.realpath(__file__)), "orchestrate-steer.sh"))
# The PostToolUse context-budget meter (#228) - a SEPARATE advisory + fail-open script. Deployed to
# the stable CTXMETER path the same Option-A way and wired as ONE PostToolUse hook. Advisory +
# opt-out-able (`configure --no-ctxmeter`), so doctor only ever WARNs about it, never FAILs.
CTXMETER = os.environ.get("ORCHESTRATE_CTXMETER",
    os.path.join(HOME, ".claude", "scripts", "orchestrate-context-meter.sh"))
BUNDLED_CTXMETER = os.environ.get("ORCHESTRATE_BUNDLED_CTXMETER",
    os.path.join(os.path.dirname(os.path.realpath(__file__)), "orchestrate-context-meter.sh"))
# Script-relative: under the plugin layout this script lives in scripts/ and the templates ship
# beside the skill at skills/orchestrate/templates/, so resolve them relative to the script
# (realpath resolves any ~/.claude/scripts deploy symlink to the real plugin/repo location). A
# script-relative default works in the worktree, the installed plugin (${CLAUDE_PLUGIN_ROOT}),
# and CI alike - never an absolute ~/.claude path that only exists via a symlink.
TEMPLATES = os.environ.get("ORCHESTRATE_TEMPLATES_DIR", os.path.normpath(
    os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "skills", "orchestrate", "templates")))
ARTIFACTS = os.environ.get("ORCHESTRATE_ARTIFACT_DIR", "/tmp")

# Deployed PR-lifecycle helpers (#133). The plugin bundles these 12 helpers under scripts/ and is now
# their canonical SOURCE. `configure --apply` deploys them to the stable ~/.claude/scripts/ path
# EXACTLY as it deploys the floor guard (Option A), so leads invoke them through the existing
# Bash(~/.claude/scripts/*.sh *) allow-rule - no per-plugin-version cache drift, portable across
# installs. A deploy also RETIRES the old claude-kit symlinks: it converts a symlink at the dest
# into a real plugin copy (backing the symlink up to <dest>.bak first; never clobbers an unreadable
# regular-file dest blind). Edits are PR-only; deployed copies are derived. Env-overridable so the
# harness can point them at fixtures (mirrors GUARD / BUNDLED_GUARD).
SCRIPTS_DIR = os.environ.get("ORCHESTRATE_SCRIPTS_DIR", os.path.join(HOME, ".claude", "scripts"))
BUNDLED_SCRIPTS_DIR = os.environ.get("ORCHESTRATE_BUNDLED_SCRIPTS_DIR",
    os.path.dirname(os.path.realpath(__file__)))
# The SessionStart `init` advisory (#162) reuses THIS very script. `configure --apply` deploys this
# script to the stable SCRIPTS_DIR path (Option A, exactly like the guard/steer) so the SessionStart
# hook can call a stable-path entry point - and REFRESHES it on every run so a stale shadow-detection
# logic can never persist after a plugin update. The bundled source is this file; the dest is the
# stable path. Env-overridable so the harness can point them at fixtures (mirrors GUARD/BUNDLED_GUARD).
BUNDLED_SETUP = os.environ.get("ORCHESTRATE_BUNDLED_SETUP", os.path.realpath(__file__))
SETUP_DEST = os.environ.get("ORCHESTRATE_SETUP_DEST",
    os.path.join(SCRIPTS_DIR, "orchestrate-setup.py"))
HELPER_NAMES = (
    "pr-watch.sh", "pr-unreplied-comments.sh", "pr-read-comments.sh", "reply-comment.sh",
    "resolve-threads.sh", "cleanup-worktree.sh", "patch-coverage.sh", "pr-codeql-autofixes.sh",
    "safe-push.sh", "gate-runner.py", "pre-push-hook.sh", "prefs-coverage.py",
    # ship-gate-preflight.sh is a LIVE dependency at the stable path: pr-watch.sh and
    # codoki-quota-watch.sh invoke ${HOME}/.claude/scripts/ship-gate-preflight.sh as the
    # CODOKI settlement oracle behind an `[ -x ]` gate. Omitting it here left a stale,
    # non-executable copy that silently disabled the oracle (#216). issue-watch.sh is the
    # issue-side counterpart to pr-watch.sh and is invoked from the stable path the same way (#217).
    "ship-gate-preflight.sh", "issue-watch.sh",
    # gh-react.sh is a LIVE dependency the same way: ship-gate-preflight.sh's FULL-mode
    # Codoki-root-ack gate invokes ${HOME}/.claude/scripts/gh-react.sh behind an `[ -x ]`
    # gate and FAILS CLOSED when it is absent (#234). It must deploy or the ack gate blocks.
    "gh-react.sh",
    # run-paths.sh (#303) is a LIVE dependency of cleanup-worktree.sh, which SOURCES it
    # from the stable path as THE single producer of $CC_RUN_DIR. It is also the file
    # downstream repos source from their own dev/Makefile flows via a 2-line shim, so it
    # must exist at a stable location independent of any plugin install dir. Absent, the
    # consumer WARNs and skips run-dir cleanup rather than reconstructing the path (that
    # second derivation is the drift #303 exists to eliminate).
    "run-paths.sh",
    # base-freshness.sh became a LIVE dependency at the stable path in #330: the DEPLOYED
    # safe-push.sh resolves it via `dirname "$0"`, which IS ~/.claude/scripts. Omitting it
    # is the #216/#217 failure exactly - the helper degrades to its "not found" branch, so
    # the stale-base gate silently never fires for a plugin user while passing every test
    # in this repo (where the repo-local copy is always found). A gate that is absent only
    # in deployment is worse than no gate: it reports nothing and is believed.
    "base-freshness.sh",
    # The "elmer" review-requester front half. Deployment is LOAD-BEARING here, not a
    # convenience: the whole permission story is that a script under the stable path is
    # already covered by the existing `Bash(bash ~/.claude/scripts/*.sh *)` grant, so an
    # unattended loop needs NO new grant and can never stall on a permission prompt. A
    # repo-local-only copy would force a broader `gh` grant instead - the documented
    # "recurring ditch" that shadows the merge gate. Both are READ-ONLY toward GitHub
    # (cr-quota-watch.sh reads comments; elmer-enqueue.sh reads a PR + writes one local
    # queue entry); neither posts, and neither is a reason to widen any allow-list.
    "cr-quota-watch.sh", "elmer-enqueue.sh", "elmer-triage.sh", "elmer-tick.sh",
    # THE gh-* WRAPPERS THE STEER HOOK ADVERTISES (#402). orchestrate-steer.sh rule 2 tells the
    # user, on every raw `gh api` mutation, to reach for these six by name. All six were absent
    # from this tuple, so following the repo's OWN nudge produced "No such file or directory" for
    # anyone without a repo checkout beside them - measured live during a post-merge cleanup.
    #
    # THE PREDICATE THAT MATTERS IS "DOES THIS REPO TELL PEOPLE TO USE IT", not "does a command
    # file invoke it". A steer rule naming a remedy the install does not provide is worse than no
    # nudge: it costs a turn and teaches the reader to distrust the channel. `test-helper-deploy-
    # coverage.py` asserts that predicate so the next wrapper added to the nudge cannot be
    # forgotten here - the #216/#217/#330 omissions above were each found the same way, by
    # someone hitting them, after they shipped.
    #
    # (gh-react.sh is NOT repeated here: #234 already added it above, for a different reason - it
    # is a live `[ -x ]` dependency of ship-gate-preflight.sh's ack gate, which FAILS CLOSED
    # without it.)
    "gh-api-get.sh", "gh-comment.sh", "gh-codeql-dismiss.sh",
    "gh-codeql-autofix.sh", "gh-resolve-thread.sh", "gh-delete-branch.sh",
    # FOUND BY THE #402 HARNESS ITSELF, on its first run, and both are the same class:
    #  - orchestrate-status.sh is a LIVE dependency of elmer-triage.sh, which IS deployed and
    #    resolves the oracle at ${HOME}/.claude/scripts/orchestrate-status.sh. So the unattended
    #    loop would hit a missing file on a plugin install - the #216 shape exactly, in the one
    #    workflow that runs without a human watching.
    #  - orchestrate-feedback.sh is named by steer rule 1 as the canonical way to log feedback
    #    instead of editing a canonical file mid-run. Same argument as the gh-* wrappers above:
    #    the remedy has to exist wherever the nudge is read.
    "orchestrate-status.sh", "orchestrate-feedback.sh",
    # gate_pool.py (#539) is the module the DEPLOYED gate-runner.py imports from its own
    # directory once the user configures a machine budget. A runner with a budget and no
    # module beside it exits 2 ("pool configured but gate_pool.py is missing") rather than
    # run unpooled, so omitting it here is the #216 shape again: every gate at the stable
    # path (the pre-push hook's included) would stop the day the budget is written, while
    # every test in this repo, where the sibling is always found, keeps passing.
    "gate_pool.py",
)
# The _helper_deploy_action results that warrant an actual deploy write (vs. None / informational).
HELPER_DEPLOY_ACTIONS = ("deploy", "refresh", "replace-symlink", "replace-broken-symlink")

# The machine-wide gate pool (#539, skills/orchestrate/design/DESIGN-gate-pool.md). doctor only
# ever READS it (check_gate_pool): no tool writes the pool's config, and doctor creates nothing
# there. GATEQ_HOME is the pool's OWN root override (the one gate-runner.py reads; empty reads as
# unset), not an ORCHESTRATE_* seam. PLUGINS_DIR is where Claude Code records installed plugins;
# env-overridable so the harness points it at a fixture (mirrors SCRIPTS_DIR).
GATEQ_HOME = os.environ.get("GATEQ_HOME") or os.path.join(HOME, ".claude", "gate-queue")
PLUGINS_DIR = os.environ.get("ORCHESTRATE_PLUGINS_DIR", os.path.join(HOME, ".claude", "plugins"))
# THE CALLERS' TEXT MATCH FOR "A BUDGET IS CONFIGURED" - A CROSS-PR CONTRACT. Command blocks
# cannot parse TOML, so they will decide "pool on" by matching a line of config.toml. Every later
# command block MUST use this same expression (optional spaces or tabs, `budget`, optional spaces
# or tabs, `=`, anchored at the line start), e.g. `grep -Eq '^[[:blank:]]*budget[[:blank:]]*='`.
# doctor WARNs when this match and the TOML parse disagree in EITHER direction, so changing it
# here without changing them (or the reverse) silently breaks that WARN.
POOL_BUDGET_LINE_RE = re.compile(r"^[ \t]*budget[ \t]*=", re.MULTILINE)
# The statement a pool-aware gate-runner.py carries (inside _pool_enter, so indented).
# A CONTRACT with the real runner's exact `import gate_pool` line (indented, optionally followed
# by a comment): any other import spelling (`from gate_pool import ...`, `import gate_pool as g`)
# reads as "predates the pool", and a matching line inside a string literal reads as capable.
POOL_IMPORT_RE = re.compile(r"^[ \t]*import gate_pool[ \t]*(?:#.*)?$", re.MULTILINE)
# The third part of pool-capable (#539 A4): the orphan watchdog's marker, a plain assignment at
# COLUMN 0 (DESIGN-gate-pool.md section 4). The import and the module alone pass an A1-A3 copy,
# whose SIGKILLed holder frees its slots while its steps keep running. A CONTRACT with the real
# runner's exact line: indented, another value, or another spelling reads as "no watchdog".
# It is a LINE match, not a parse: like POOL_IMPORT_RE, a column-0 `POOL_WATCHDOG = 1` line
# inside a string literal reads as capable (a stated limit, pinned by test-orchestrate-setup.py).
POOL_WATCHDOG_RE = re.compile(r"^POOL_WATCHDOG = 1[ \t]*(?:#.*)?$", re.MULTILINE)

# #428: the orchestrate ROLE DEFINITIONS (#427) - Claude Code subagent files whose `tools:` allowlist
# the harness enforces. They deploy to USER scope (~/.claude/agents) rather than shipping in the
# plugin's auto-loaded agents/ dir, for one live copy and because user scope is where Claude Code
# honors the fields plugin scope drops. That same property makes a deployed file a PRIVILEGE
# SURFACE: a `permissionMode` there applies in every repo that spawns the type (#426 measured
# `acceptEdits` escalating a default-mode parent), and the merge-gate shadow scan never reads it.
# So doctor HARD-FAILS the privilege-bearing keys below and configure refuses to deploy a source
# carrying one.
#
# DISCOVERED BY GLOB, never a hand-kept tuple: a role added to the source dir cannot be silently
# left undeployed (the #216/#217/#330 omission class HELPER_NAMES keeps hitting).
AGENTS_DIR = os.environ.get("ORCHESTRATE_AGENTS_DIR", os.path.join(HOME, ".claude", "agents"))
BUNDLED_AGENTS_DIR = os.environ.get("ORCHESTRATE_BUNDLED_AGENTS_DIR", os.path.normpath(
    os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "skills", "orchestrate",
                 "agent-definitions")))
AGENT_PREFIX = "orchestrate-"
# Keys that GRANT privilege or RUN code. Their presence in a deployed orchestrate role is a FAIL.
AGENT_FORBIDDEN_KEYS = ("permissionmode", "hooks", "mcpservers")
# Keys #426 measured as IGNORED for teammates: present means a definition is relying on a guarantee
# it does not get. WARN, not FAIL - they grant nothing.
AGENT_INERT_KEYS = ("omitclaudemd", "effort")
# ONE top-level key line of the STRICT frontmatter grammar _frontmatter() accepts: an unindented,
# plain or simply-quoted identifier (no escapes), a colon, then whitespace or end-of-line. Group 2 is
# the value. Anything else at column 0 is outside the grammar and reads as DOUBT - see _frontmatter.
_CLEAN_NAME_RE = re.compile(r'^(?:"([A-Za-z0-9_-]+)"|\'([A-Za-z0-9_-]+)\'|([A-Za-z0-9_-]+))$')
# Claude Code's own frontmatter split (CC 2.1.277, after a BOM strip): the region it hands to YAML.
_CC_FM_RE = re.compile(r'^---\s*\n([\s\S]*?)---\s*\n?')
_FM_KEY_RE = re.compile(r'^(?:"([A-Za-z][A-Za-z0-9_-]*)"|\'([A-Za-z][A-Za-z0-9_-]*)\'|([A-Za-z][A-Za-z0-9_-]*))'
                        r'[ ]*:(?:[ ]+(.*))?$')

PASS, WARN, FAIL = "PASS", "WARN", "FAIL"


def _emit(status, msg):
    print(f"[{status:4}] {msg}")
    return status


def _load_settings():
    try:
        with open(SETTINGS) as f:
            return json.load(f)
    except OSError:
        return None
    except json.JSONDecodeError:
        print(f"WARN: settings.json present but unparseable at {SETTINGS}", file=sys.stderr)
        return None


# #294: the teammate backends that are DOCUMENTED and actually spawn teammates. `tmux` gives
# the pane-split UX; `iterm2` splits an iTerm2 pane; `in-process` runs async agents in-session;
# `auto` resolves to whichever the terminal supports. ALL are working configurations - only the
# pane layout differs. Doctor used to hard-fail everything except `tmux`, which was false (both
# CLAUDE.md files document the iTerm2 / in-process fallback) and aborted `up` for a condition
# the maintainer PREFERS. Keep in lockstep with the harness `teammateMode` enum.
SUPPORTED_TEAMMATE_MODES = ("tmux", "iterm2", "in-process", "auto")


def check_agent_teams(settings):
    """Doctor check: Agent Teams ENABLED is a genuine dependency (teammates cannot spawn at
    all without it) and stays a FAIL. The BACKEND is advisory (#294): any documented
    teammateMode is a PASS; an unrecognized one is a WARN, never a FAIL - doctor cannot know
    that a mode it does not recognize is broken, and a false hard-fail is the defect #294
    fixes. Read-only: inspects the env + settings, changes nothing."""
    on = os.environ.get("CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS") == "1"
    if not on and settings:
        on = settings.get("env", {}).get("CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS") == "1"
    mode = (settings or {}).get("teammateMode")
    if not on:
        return _emit(FAIL, f"Agent Teams not ready (enabled={on}, teammateMode={mode!r}); "
                           "set CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS=1")
    if mode in SUPPORTED_TEAMMATE_MODES:
        return _emit(PASS, f"Agent Teams enabled (env=1, teammateMode={mode})")
    if mode is None:
        return _emit(WARN, "Agent Teams enabled (env=1) but teammateMode is UNSET; the harness picks "
                           f"a backend ({'/'.join(SUPPORTED_TEAMMATE_MODES)}). Set it explicitly to pin the UX.")
    return _emit(WARN, f"Agent Teams enabled (env=1) but teammateMode={mode!r} is not a documented "
                       f"backend ({'/'.join(SUPPORTED_TEAMMATE_MODES)}); teammates may not spawn as expected")


def check_tmux(settings=None):
    """Doctor check (WARN-level, #294/#312): tmux is the PREFERRED teammate backend, NOT a
    requirement - this check WARNs, never FAILs. Outside tmux, teammates still spawn via the
    documented iTerm2 / in-process backend (EXCEPT under an explicit teammateMode=tmux - see
    #346 below); only the pane layout differs, and the pipeline plus
    the deterministic floor are entirely unaffected. PASS = tmux installed AND lead inside it.
    Read-only: inspects $TMUX + PATH, changes nothing.

    #312 removed the LAST genuine tmux dependency: marker-arming now falls back to
    $CLAUDE_CODE_SESSION_ID, so a non-tmux session arms a marker and IS merge-gated exactly
    like a tmux one. These WARNs are therefore pure UX advice - say so, and do not imply any
    loss of gating (the earlier wording named marker-arming as a real cost; that is now stale
    and would be a FALSE warning, which is the class of defect #294 existed to remove).

    #346: when the settings PIN teammateMode="tmux" and $TMUX is empty, the generic
    iTerm2 / in-process fallback text is FALSE and is REPLACED with mode-specific text (still a
    WARN, exit status unchanged). Claude Code falls back to in-process ONLY when the mode is
    "auto"; with an explicit "tmux":
      (a) tmux NOT installed -> teammate spawns FAIL (no fallback);
      (b) tmux installed, $TMUX empty -> teammates spawn as panes in a SEPARATE tmux server
          (socket claude-swarm-<pid>) the lead is not attached to, so plain tmux reads cannot
          see them and the lead cannot enumerate its roster.
    PROVENANCE: this behavior was READ from the Claude Code 2.1.283 bundled JS, not
    live-verified; re-check it if a later Claude Code changes the backend selection. Every
    other mode keeps the generic text unchanged. The mode is read from the USER settings file
    only; a per-session `--teammate-mode` flag can override it and is invisible to doctor, so
    the #346 text names itself as based on the configured setting."""
    fallback = ("teammates spawn via the iTerm2 / in-process backend instead "
                "(pane layout differs; pipeline + deterministic floor unaffected)")
    gated = ("the session is still merge-gated: the floor marker keys off "
             "$CLAUDE_CODE_SESSION_ID when $TMUX is absent (#312)")
    tmux_mode = (settings or {}).get("teammateMode") == "tmux"
    # doctor reads only the user settings file; a per-session `--teammate-mode` flag can override
    # it and is invisible here, so the #346 text is qualified as based on the CONFIGURED setting.
    scope = ("(based on the configured user setting; a per-session --teammate-mode flag can "
             "override it)")
    if not shutil.which("tmux"):
        if tmux_mode:
            return _emit(WARN, "tmux not installed and teammateMode=tmux (#346) " + scope + " - teammate spawns will FAIL "
                               "(the in-process fallback is auto-mode only). Remedy: set teammateMode to "
                               f"in-process or auto, or install tmux. NOTE: {gated}.")
        return _emit(WARN, f"tmux not installed - {fallback}. NOTE: {gated}.")
    if not os.environ.get("TMUX"):
        if tmux_mode:
            return _emit(WARN, "lead is not inside tmux ($TMUX empty) and teammateMode=tmux (#346) " + scope + " - teammates "
                               "spawn as panes in a separate tmux server (socket claude-swarm-<pid>) the lead "
                               "is not attached to, so plain tmux reads cannot see them; track spawned "
                               "teammates yourself. Remedy: start the session inside tmux, or set "
                               f"teammateMode to in-process. NOTE: {gated}.")
        return _emit(WARN, f"lead is not inside tmux ($TMUX empty) - {fallback}. NOTE: {gated}.")
    return _emit(PASS, "tmux installed and lead is inside it")


# The deterministic-floor hook block, wired into settings.json under hooks.PreToolUse.
# The command points at the STABLE ~/.claude/scripts path (NOT a plugin-relative path):
# the floor is an always-on safety guard, so it must survive plugin enable/disable/update
# (see DESIGN: floor stays settings.json-resident, not plugin-gated). `configure` writes
# this; doctor only verifies + prints it.
GUARD_HOOK_BLOCK = {
    "matcher": "Bash",
    "hooks": [{"type": "command",
               "command": 'bash "$HOME/.claude/scripts/orchestrate-guard.sh"'}],
}
GUARD_HOOK_JSON = ("  Add this to ~/.claude/settings.json under hooks.PreToolUse (doctor only\n"
                   "  verifies + prints; `orchestrate-setup.py configure --apply` writes it for you):\n"
                   "    " + json.dumps(GUARD_HOOK_BLOCK))

# The advisory steering hooks (#95, #226, #231). FIVE PreToolUse blocks (Edit, Write, Bash, Read,
# Agent) all pointing at the stable steer path. Read (#226) is wired so the read-dedup WARN fires on a
# redundant re-Read; the steer script gates its canonical-edit rule OFF for a Read so this never nags
# a reader. Agent (#231) is wired so the foreground-Agent containment WARN can see the spawn at all -
# WITHOUT this matcher that rule is DEAD CODE (the hook is never invoked for an Agent call, and a
# hook that never runs fails open silently, which is the false-sense-of-enforcement the #221 spike
# was run to rule out). #221 verified empirically that PreToolUse DOES fire on `Agent` and that the
# payload carries `run_in_background`.
# SEPARATE from the guard's Bash hook (settings.json runs every matching block, so
# the guard deny and the steer WARN coexist on a Bash call). Advisory + opt-out-able.
# The command is fail-OPEN: `[ -r <steer> ] && bash <steer> || true` so a missing/unreadable deployed
# script returns 0 (never blocks) and emits no per-call "No such file" noise - matching
# orchestrate-steer.sh's "exit 0 ALWAYS" advisory contract. Shared as one constant so the present()
# detection (below) can exact-match the SAME string that gets written.
STEER_HOOK_COMMAND = ('[ -r "$HOME/.claude/scripts/orchestrate-steer.sh" ] && '
                      'bash "$HOME/.claude/scripts/orchestrate-steer.sh" || true')
STEER_HOOK_BLOCKS = [
    {"matcher": m,
     "hooks": [{"type": "command", "command": STEER_HOOK_COMMAND}]}
    for m in ("Edit", "Write", "Bash", "Read", "Agent")
]

# The PostToolUse context-budget meter hook (#228). ONE PostToolUse block matching all tools ("*")
# so the meter accumulates every tool call's I/O proxy. Fail-OPEN command form (mirrors the steer
# hook): `[ -r <meter> ] && bash <meter> || true` so a missing/unreadable deployed script returns 0
# (never blocks a tool) and emits no per-call "No such file" noise - matching the meter's own
# "exit 0 ALWAYS" advisory contract. Advisory + opt-out-able (--no-ctxmeter). Shared as one constant
# so the present() detection exact-matches the SAME string configure writes.
CTXMETER_HOOK_COMMAND = ('[ -r "$HOME/.claude/scripts/orchestrate-context-meter.sh" ] && '
                         'bash "$HOME/.claude/scripts/orchestrate-context-meter.sh" || true')
CTXMETER_HOOK_BLOCK = {"matcher": "*",
                       "hooks": [{"type": "command", "command": CTXMETER_HOOK_COMMAND}]}

# The SessionStart advisory hook (#162). At session start it runs `orchestrate-setup.py init`, a
# READ-ONLY scan that surfaces a `gh pr *` merge-gate-shadow advisory to stdout (injected into the
# session context) and is SILENT when the cascade is clean. SessionStart blocks carry no `matcher`.
# The command is fail-OPEN: `... init 2>/dev/null || true` so any scan/parse/exec error returns 0 and
# emits no stderr noise - a SessionStart hook must NEVER block or fail a session. Shared as one
# constant so the present() idempotency check exact-matches the SAME string configure writes.
SESSION_INIT_HOOK_COMMAND = (
    'python3 "$HOME/.claude/scripts/orchestrate-setup.py" init 2>/dev/null || true')
SESSION_INIT_HOOK_BLOCK = {
    "hooks": [{"type": "command", "command": SESSION_INIT_HOOK_COMMAND}],
}


def _guard_hook_present(settings):
    """True if the deterministic-floor Bash hook is already wired in settings.json."""
    # `or {}` / `or []` coerce a valid-JSON-but-null value (e.g. {"hooks": null}
    # or {"hooks": {"PreToolUse": null}}) so a present-but-null key does not bypass
    # the default and crash this walker (mirrors _session_init_hook_present, #162/#179).
    hooks = (settings or {}).get("hooks") or {}
    for block in (hooks.get("PreToolUse") or []):
        if (block or {}).get("matcher") == "Bash":
            for h in ((block or {}).get("hooks") or []):
                if "orchestrate-guard.sh" in (h or {}).get("command", ""):
                    return True
    return False


def check_guard_wired(settings):
    if _guard_hook_present(settings):
        return _emit(PASS, "guard wired as the PreToolUse Bash hook")
    _emit(FAIL, "guard NOT wired as a PreToolUse Bash hook")
    print(GUARD_HOOK_JSON)
    return FAIL


def check_guard_healthy():
    try:
        p = subprocess.run([GUARD, "--self-test"], capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError) as e:
        return _emit(FAIL, f"guard self-test could not run ({e}); guard at {GUARD}")
    if p.returncode == 0:
        return _emit(PASS, "guard --self-test passes (not failing open)")
    return _emit(FAIL, f"guard --self-test FAILED (rc={p.returncode}); guard may be failing open")


def _files_identical(a, b):
    """Byte-compare two files. False if either is missing/unreadable (so a missing dest reads as
    'not identical' -> needs deploy, and a missing source is handled by the caller)."""
    try:
        with open(a, "rb") as fa, open(b, "rb") as fb:
            return fa.read() == fb.read()
    except OSError:
        return False


def _guard_deploy_action():
    """What `configure` must do to put the bundled floor guard at the stable GUARD path:
      'missing-source' - the bundled guard is absent (cannot deploy - dev-layout problem);
      'deploy'         - GUARD does not exist yet (fresh install);
      'refresh'        - GUARD exists but differs from the bundled guard (post-update drift);
      None             - GUARD is byte-identical to the bundled guard (nothing to do)."""
    if not os.path.isfile(BUNDLED_GUARD):
        return "missing-source"
    if not os.path.exists(GUARD):
        return "deploy"
    if not _files_identical(BUNDLED_GUARD, GUARD):
        return "refresh"
    return None


def _backup_before_overwrite(dest):
    """Preserve `dest` at <dest>.bak before it is overwritten (#292). Returns (ok, err_or_None).

    ONE implementation for every deploy path. The guard and the helpers previously would have
    needed the same eight lines twice, and two copies of a safety net drift - which is the exact
    defect class #292 is about, so duplicating it here would be self-defeating.

    VERIFY, DO NOT CLASSIFY (the #337 pattern). `shutil.copy2(src, dir)` does NOT raise when the
    destination is a DIRECTORY - it copies INTO it, so the bytes land at <dest>.bak/<name> while
    the caller believes <dest>.bak holds them and proceeds to overwrite the original. A bare
    try/except therefore reports a backup that does not exist. So: reject a directory up front,
    and confirm a regular file is actually there afterward.

    A SYMLINK at <dest>.bak is UNLINKED first (the link only, never its target). `copy2` follows
    it, so the backup would overwrite whatever the link points at - and moving a symlinked dest
    aside (every deploy path does, see _deploy_steer) leaves exactly such a link pointing into the
    plugin source, so the NEXT refresh would clobber the source with the old deployed copy. That is
    checked before the directory test because `isdir` follows a link to a directory too. Refusing
    instead would wedge configure permanently on a state configure itself creates."""
    bak = dest + ".bak"
    try:
        if os.path.islink(bak):
            os.unlink(bak)
        if os.path.isdir(bak):
            return False, f"{bak} is a directory"
        shutil.copy2(dest, bak)
        if os.path.islink(bak) or not os.path.isfile(bak):
            return False, f"{bak} missing after copy"
    except OSError as e:
        return False, str(e)
    return True, None


def _deploy_guard():
    """Copy the bundled guard to the stable GUARD path and ensure it is executable. The caller has
    already gated on --apply + consent. Returns (ok: bool, message: str)."""
    try:
        os.makedirs(os.path.dirname(GUARD), exist_ok=True)
        # BACK UP AN EXISTING DEPLOYED GUARD FIRST (#292; CR flagged the omission on #359). The
        # staleness check is direction-blind, so a refresh can overwrite a deployed guard that is
        # AHEAD of the bundle - and for the guard specifically that means silently deleting a
        # floor DENY that is actively protecting this machine (#327 is exactly that case). The
        # doctor WARN tells operators this can happen; leaving the deploy path itself unbacked
        # would make that warning the only mitigation, which is not one.
        # islink, not exists: a symlink dest is MOVED aside (never followed), matching
        # _deploy_helper's claude-kit retirement, so the backup preserves the link itself.
        if os.path.islink(GUARD):
            os.replace(GUARD, GUARD + ".bak")
        elif os.path.isfile(GUARD):
            ok, err = _backup_before_overwrite(GUARD)
            if not ok:
                return False, (f"could not back up the deployed guard at {GUARD} ({err}); "
                               f"refusing to replace it unbacked")
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(GUARD), prefix=".orch-guard-")
        os.close(fd)
        try:
            shutil.copy2(BUNDLED_GUARD, tmp)
            os.chmod(tmp, os.stat(tmp).st_mode | 0o111)  # ensure u+g+o executable
            os.replace(tmp, GUARD)  # atomic; replaces a symlink itself, never its target
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        return True, f"deployed the floor guard -> {GUARD}"
    except OSError as e:
        return False, f"FAILED to deploy the floor guard to {GUARD}: {e}"


def check_guard_stale():
    """Doctor check (WARN-level): the deployed guard should match the bundled plugin guard. A
    difference is the post-plugin-update drift case (the bundled source moved ahead of the deployed
    copy) - WARN, never FAIL, and point at `configure --apply`. 'deploy' (no deployed guard yet) is
    already covered by check_guard_wired/healthy; 'missing-source' is a dev-layout issue, not drift."""
    action = _guard_deploy_action()
    if action == "refresh":
        # DIFFERS, not STALE (#292/#327). Same direction-blindness as the helper check, and the
        # highest-stakes instance of it: reverting the guard reverts the deterministic FLOOR, so a
        # blind refresh can silently delete a deny that is actively protecting this machine (#327
        # is exactly that - an emergency deny added to the deployed copy and never to the repo).
        return _emit(WARN, f"deployed guard at {GUARD} DIFFERS from the bundled plugin guard - "
                           "usually the bundle is newer: run `orchestrate-setup.py configure "
                           "--apply` to refresh it. If the DEPLOYED guard is the newer one (a "
                           "patch applied straight to the deployed path), PORT IT INTO THE REPO "
                           "FIRST - a refresh would silently drop that floor behavior")
    if action in ("deploy", "missing-source"):
        return _emit(WARN, f"could not compare the deployed guard to the bundled guard ({action})")
    return _emit(PASS, "deployed guard matches the bundled plugin guard")


def _missing_steer_hook_blocks(settings):
    """The STEER_HOOK_BLOCKS not yet wired in settings.json (matched by matcher + steer command)."""
    # `or {}` / `or []` coerce a valid-JSON-but-null value (e.g. {"hooks": null} or
    # {"hooks": {"PreToolUse": null}}) so a present-but-null key does not bypass the
    # default and crash this walker (mirrors _session_init_hook_present, #162/#179).
    hooks = (settings or {}).get("hooks") or {}
    pre = (hooks.get("PreToolUse") or [])

    def present(block):
        # Exact (type+command) match against the canonical STEER_HOOK_COMMAND this block carries, so a
        # stale path or a disabled `true # orchestrate-steer.sh` line no longer counts as wired; kept
        # anchored to the same constant written by configure (block["hooks"][0]["command"]).
        expected = block["hooks"][0]["command"]
        for b in pre:
            if (b or {}).get("matcher") == block["matcher"]:
                for h in ((b or {}).get("hooks") or []):
                    if (h or {}).get("type") == "command" and (h or {}).get("command") == expected:
                        return True
        return False
    return [b for b in STEER_HOOK_BLOCKS if not present(b)]


def _steer_deploy_action():
    """What `configure` must do to put the bundled steer script at the stable STEER path. Mirrors
    _guard_deploy_action: 'missing-source' | 'deploy' | 'refresh' | None."""
    if not os.path.isfile(BUNDLED_STEER):
        return "missing-source"
    if not os.path.exists(STEER):
        return "deploy"
    if not _files_identical(BUNDLED_STEER, STEER):
        return "refresh"
    return None


def _stage_backup_install(src, dest, prefix, what):
    """Install `src` at `dest`, executable, BACKING UP the old dest first (#425). Returns (ok, msg).

    ORDER IS THE CONTRACT (CR on #451): stage the replacement in a temp file FIRST, then back up,
    then one atomic os.replace. The old code moved a symlink dest aside BEFORE copying, so a copy or
    chmod failure left the stable path EMPTY - the hook it names then silently stops running. Now any
    failure before the final replace leaves dest exactly as it was. os.replace swaps a symlink dest
    ITSELF (it never follows it), so the link needs no separate removal: backing it up is moving it
    to <dest>.bak, done last, immediately before the replace. A failed file backup REFUSES the
    overwrite (#292), and the staged temp is always cleaned up."""
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(dest), prefix=prefix)
    os.close(fd)
    try:
        shutil.copy2(src, tmp)
        os.chmod(tmp, os.stat(tmp).st_mode | 0o111)
        moved_link = False
        if os.path.islink(dest):
            os.replace(dest, dest + ".bak")
            moved_link = True
        elif os.path.isfile(dest):
            ok, err = _backup_before_overwrite(dest)
            if not ok:
                return False, (f"could not back up the deployed {what} at {dest} ({err}); "
                               f"refusing to replace it unbacked")
        try:
            os.replace(tmp, dest)
        except OSError:
            # CR on #451: the link was already moved aside, so a failed final replace would leave
            # the stable path EMPTY. Put it back (best effort) before reporting the failure.
            if moved_link and not os.path.lexists(dest):
                try:
                    os.replace(dest + ".bak", dest)
                except OSError:
                    pass
            raise
    finally:
        if os.path.lexists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass
    return True, f"deployed the {what} -> {dest}"


def _deploy_steer():
    """Copy the bundled steer script to the stable STEER path, executable. Caller gated on --apply +
    consent. Staged, backed up, then atomically replaced (_stage_backup_install). Returns (ok, message)."""
    try:
        return _stage_backup_install(BUNDLED_STEER, STEER, ".orch-steer-", "steering hook")
    except OSError as e:
        return False, f"FAILED to deploy the steering hook to {STEER}: {e}"


def check_steer(settings):
    """Doctor check for the advisory steering hooks (#95). WARN (never FAIL) when the hooks are not
    wired or the deployed steer script is stale/uncomparable - steering is opt-out-able and advisory,
    so its absence is never a hard fail. PASS when all 5 hooks are wired + the deployed steer matches
    the bundled copy. Stays read-only."""
    missing = _missing_steer_hook_blocks(settings)
    action = _steer_deploy_action()
    msgs = []
    if missing:
        msgs.append(f"{len(missing)} advisory steering hook(s) not wired "
                    f"({', '.join(b['matcher'] for b in missing)})")
    if action == "deploy":
        msgs.append(f"deployed steer script missing at {STEER}")
    elif action == "refresh":
        msgs.append(f"deployed steer script at {STEER} is STALE vs the bundled copy")
    elif action == "missing-source":
        msgs.append(f"bundled steer source missing at {BUNDLED_STEER}")
    if msgs:
        return _emit(WARN, "; ".join(msgs) + " - run `orchestrate-setup.py configure --apply` "
                           "(or `--no-steer` to skip the advisory steering)")
    return _emit(PASS, "advisory steering hooks wired + deployed steer matches the bundled copy")


def _missing_ctxmeter_hook_block(settings):
    """[CTXMETER_HOOK_BLOCK] if the PostToolUse meter hook is not yet wired, else []. Exact
    (matcher+type+command) match against the canonical CTXMETER_HOOK_COMMAND so a stale path or a
    disabled line no longer counts as wired (mirrors _missing_steer_hook_blocks)."""
    hooks = (settings or {}).get("hooks") or {}
    post = (hooks.get("PostToolUse") or [])
    expected = CTXMETER_HOOK_COMMAND
    for b in post:
        if (b or {}).get("matcher") == CTXMETER_HOOK_BLOCK["matcher"]:
            for h in ((b or {}).get("hooks") or []):
                if (h or {}).get("type") == "command" and (h or {}).get("command") == expected:
                    return []
    return [CTXMETER_HOOK_BLOCK]


def _ctxmeter_deploy_action():
    """What `configure` must do to put the bundled meter at the stable CTXMETER path. Mirrors
    _steer_deploy_action: 'missing-source' | 'deploy' | 'refresh' | None."""
    if not os.path.isfile(BUNDLED_CTXMETER):
        return "missing-source"
    if not os.path.exists(CTXMETER):
        return "deploy"
    if not _files_identical(BUNDLED_CTXMETER, CTXMETER):
        return "refresh"
    return None


def _deploy_ctxmeter():
    """Copy the bundled meter to the stable CTXMETER path, executable. Caller gated on --apply +
    consent. Staged, backed up, then atomically replaced (_stage_backup_install). Returns (ok, message)."""
    try:
        return _stage_backup_install(BUNDLED_CTXMETER, CTXMETER, ".orch-ctxmeter-", "context-budget meter")
    except OSError as e:
        return False, f"FAILED to deploy the context-budget meter to {CTXMETER}: {e}"


def check_ctxmeter(settings):
    """Doctor check for the advisory PostToolUse context-budget meter (#228). WARN (never FAIL) when
    the hook is not wired or the deployed meter is stale/uncomparable - the meter is opt-out-able and
    advisory, so its absence is never a hard fail. PASS when the hook is wired + the deployed meter
    matches the bundled copy. Stays read-only."""
    missing = _missing_ctxmeter_hook_block(settings)
    action = _ctxmeter_deploy_action()
    msgs = []
    if missing:
        msgs.append("advisory context-budget meter hook (PostToolUse) not wired")
    if action == "deploy":
        msgs.append(f"deployed meter script missing at {CTXMETER}")
    elif action == "refresh":
        msgs.append(f"deployed meter script at {CTXMETER} is STALE vs the bundled copy")
    elif action == "missing-source":
        msgs.append(f"bundled meter source missing at {BUNDLED_CTXMETER}")
    if msgs:
        return _emit(WARN, "; ".join(msgs) + " - run `orchestrate-setup.py configure --apply` "
                           "(or `--no-ctxmeter` to skip the advisory meter)")
    return _emit(PASS, "advisory context-budget meter wired + deployed meter matches the bundled copy")


def _session_init_hook_present(settings):
    """True if the SessionStart advisory init hook is already wired in settings.json. Exact
    (type+command) match against the canonical SESSION_INIT_HOOK_COMMAND so a stale/disabled line
    does not count as wired - anchored to the SAME string configure writes. SessionStart blocks
    carry no matcher, so we scan every block's hooks list."""
    # `or {}` / `or []` coerce a valid-JSON-but-null value (e.g. {"hooks": null}) so a malformed
    # settings file is treated as "not wired" rather than crashing this check.
    hooks = (settings or {}).get("hooks") or {}
    for block in (hooks.get("SessionStart") or []):
        for h in ((block or {}).get("hooks") or []):
            if (h or {}).get("type") == "command" and (h or {}).get("command") == SESSION_INIT_HOOK_COMMAND:
                return True
    return False


def check_session_init_hook(settings):
    """Doctor check for the SessionStart advisory init hook (#162). WARN (never FAIL) when the hook
    is not wired - the SessionStart surfacing is advisory, and its absence does NOT compromise the
    floor. This deliberately does NOT soften or replace doctor's HARD-FAIL on detected shadows via
    check_merge_gate_shadows(): the merge gate is still hard-enforced; this only nudges to wire the
    convenience surfacing. Stays read-only."""
    if _session_init_hook_present(settings):
        return _emit(PASS, "SessionStart shadow-advisory init hook wired")
    return _emit(WARN, "SessionStart shadow-advisory init hook (#162) not wired - run "
                       "`orchestrate-setup.py configure --apply` to wire it (advisory surfacing only; "
                       "the merge-gate HARD-FAIL check is unaffected)")


def _setup_deploy_action():
    """What `configure` must do to put THIS script at the stable SETUP_DEST path so the SessionStart
    hook can call a stable-path entry point. Mirrors _guard_deploy_action, but ALWAYS refreshes when
    the dest differs (no None short-circuit on first run is needed - identical content returns None):
      'missing-source' - BUNDLED_SETUP is absent (should never happen for the running script);
      'deploy'         - SETUP_DEST does not exist yet (fresh install);
      'refresh'        - SETUP_DEST exists but differs from the bundled script (post-update drift);
      None             - SETUP_DEST is byte-identical to the bundled script (nothing to do)."""
    if not os.path.isfile(BUNDLED_SETUP):
        return "missing-source"
    if not os.path.exists(SETUP_DEST):
        return "deploy"
    if not _files_identical(BUNDLED_SETUP, SETUP_DEST):
        return "refresh"
    return None


def _deploy_setup():
    """Copy THIS script to the stable SETUP_DEST path, executable. Caller gated on --apply + consent.
    Atomic temp-then-replace, mirroring _deploy_guard. Refuses a no-op self-copy (source resolves to
    the same realpath as dest) so we never clobber the running file with itself. Returns (ok, msg)."""
    if os.path.realpath(BUNDLED_SETUP) == os.path.realpath(SETUP_DEST):
        return True, f"setup script already at the stable path ({SETUP_DEST}); no self-copy needed"
    try:
        # #425: staged, backed up, then atomically replaced. The realpath self-copy check above
        # already returned for a dest that IS the running script.
        return _stage_backup_install(BUNDLED_SETUP, SETUP_DEST, ".orch-setup-", "setup script")
    except OSError as e:
        return False, f"FAILED to deploy the setup script to {SETUP_DEST}: {e}"


def _helper_deploy_action(name):
    """What `configure` must do to put bundled helper `name` at the stable SCRIPTS_DIR path. Mirrors
    _guard_deploy_action, adding claude-kit symlink retirement (#133):
      'missing-source'         - the bundled helper source is absent (dev-layout problem);
      'deploy'                 - the dest does not exist yet (fresh install);
      'replace-broken-symlink' - dest is a symlink whose target is gone (a dead claude-kit link);
      'replace-symlink'        - dest is a symlink (the claude-kit link) - convert to a real copy;
      'unreadable'             - dest is a regular file that exists but cannot be read (never clobber blind);
      'refresh'                - dest is a regular file that differs from the bundled helper (drift);
      None                     - dest is byte-identical to the bundled helper (nothing to do).
    islink is checked BEFORE exists: os.path.exists FOLLOWS the link, so a broken symlink would
    otherwise read as 'deploy' and silently leave the dead claude-kit link in place."""
    src = os.path.join(BUNDLED_SCRIPTS_DIR, name)
    dest = os.path.join(SCRIPTS_DIR, name)
    if not os.path.isfile(src):
        return "missing-source"
    if os.path.islink(dest):
        return "replace-symlink" if os.path.exists(dest) else "replace-broken-symlink"
    if not os.path.exists(dest):
        return "deploy"
    if not os.access(dest, os.R_OK):
        return "unreadable"
    if not _files_identical(src, dest):
        return "refresh"
    return None


def _deploy_helper(name):
    """Deploy bundled helper `name` to the stable SCRIPTS_DIR path. The caller has gated on --apply +
    consent and selected only actionable helpers. Converts a claude-kit symlink into a real copy
    (backing the symlink itself up to <dest>.bak first); refuses an unreadable regular-file dest
    (never clobber blind). Atomic temp-then-replace, mirroring _deploy_guard. Returns (ok, message)."""
    src = os.path.join(BUNDLED_SCRIPTS_DIR, name)
    dest = os.path.join(SCRIPTS_DIR, name)
    action = _helper_deploy_action(name)
    if action == "missing-source":
        return False, f"helper {name}: bundled source missing at {src} - cannot deploy"
    if action == "unreadable":
        return False, f"helper {name}: dest {dest} exists but is unreadable - refusing to clobber blind"
    if action is None:
        return True, f"helper {name}: already current"
    try:
        os.makedirs(SCRIPTS_DIR, exist_ok=True)
        # Retire a claude-kit symlink: move the link itself aside before writing the real copy.
        # os.path.islink (not exists) so a BROKEN link is backed up too, not skipped; os.replace
        # renames the symlink itself, never its target.
        if os.path.islink(dest):
            os.replace(dest, dest + ".bak")
        elif action == "refresh":
            # BACK UP A REGULAR FILE BEFORE OVERWRITING IT (#292). The staleness check is a pure
            # byte-compare and therefore DIRECTION-BLIND: it reports "deployed is STALE" whenever
            # the two differ, including when the DEPLOYED copy is the NEWER, CORRECT one (an older
            # plugin cache running configure, or an emergency patch applied to the deployed path
            # per #327). Following doctor's advice then silently replaces a correct script with a
            # known-buggy older one - unrecoverable from local state, which is the part that makes
            # it serious rather than merely wrong. Measured on stillwater 2026-07-12: 4 helpers,
            # including a patch-coverage fix, would have been reverted.
            #
            # This does NOT make the check direction-aware (a real fix needs a version/provenance
            # notion, not a timestamp - mtime is preserved by copy2 and so cannot order them). It
            # makes the mistake RECOVERABLE, which is the property that was missing: the symlink
            # path already backed itself up and the regular-file path did not, so the more common
            # case had the weaker guarantee. copy2, not replace: the original must stay in place
            # if anything below fails.
            # VERIFY THE BACKUP LANDED, do not trust the call (the house verify-don't-classify
            # pattern, cf. #337). `shutil.copy2(src, dir)` does NOT raise when the destination is
            # a DIRECTORY - it copies INTO it, so the bytes end up at <dest>.bak/<name> while this
            # code believes <dest>.bak holds them. A bare try/except therefore reports a backup
            # that does not exist and proceeds to overwrite the original. Caught by the harness
            # only after the assertion was tightened; the earlier `A or B` form could not fail.
            ok, err = _backup_before_overwrite(dest)
            if not ok:
                # A backup that cannot be written must not silently proceed to the overwrite.
                return False, (f"helper {name}: could not back up {dest} before overwriting it "
                               f"({err}); refusing to replace it unbacked")
        fd, tmp = tempfile.mkstemp(dir=SCRIPTS_DIR, prefix=".orch-helper-")
        os.close(fd)
        try:
            shutil.copy2(src, tmp)
            os.chmod(tmp, os.stat(tmp).st_mode | 0o111)  # ensure u+g+o executable
            os.replace(tmp, dest)  # atomic
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        verb = {"deploy": "deployed", "refresh": "refreshed (stale)",
                "replace-symlink": "replaced claude-kit symlink for",
                "replace-broken-symlink": "replaced broken symlink for"}.get(action, "deployed")
        return True, f"helper {name}: {verb} -> {dest}"
    except OSError as e:
        return False, f"helper {name}: FAILED to deploy to {dest}: {e}"


def check_helpers_stale():
    """Doctor check (WARN-level): the deployed PR-lifecycle helpers should match the bundled plugin
    copies. Drift (a stale copy, or a not-yet-retired claude-kit symlink) is the post-plugin-update
    case - WARN, never FAIL, and point at `configure --apply`. Mirrors check_guard_stale and stays
    read-only (only _helper_deploy_action, which never writes)."""
    stale, missing, missing_deployed, unreadable = [], [], [], []
    for name in HELPER_NAMES:
        action = _helper_deploy_action(name)
        if action in ("refresh", "replace-symlink", "replace-broken-symlink"):
            stale.append(name)
        elif action == "deploy":
            missing_deployed.append(name)
        elif action == "unreadable":
            unreadable.append(name)
        elif action == "missing-source":
            missing.append(name)
    if missing_deployed:
        return _emit(WARN, "PR-lifecycle helper(s) not yet deployed to the stable path "
                           f"({', '.join(missing_deployed)}) - run `orchestrate-setup.py configure --apply` to deploy")
    if unreadable:
        return _emit(WARN, "deployed helper script(s) exist but are unreadable "
                           f"({', '.join(unreadable)}) - cannot verify; check permissions")
    if stale:
        # DIFFER, not STALE (#292). This is a byte-compare, so it cannot tell WHICH copy is newer:
        # it fires identically when the bundled copy is ahead (the normal case) and when the
        # DEPLOYED copy is ahead (an older plugin cache running doctor, or an emergency patch
        # applied to the deployed path per #327). Saying "STALE" asserts a direction the check
        # never established, and the prescribed remedy then reverts a correct script to a buggy
        # older one. The wording now states the fact observed and names the other direction, so
        # the operator can check before acting; `configure --apply` backs the overwritten copy up
        # to <dest>.bak, so the mistake is recoverable rather than terminal.
        return _emit(WARN, "deployed helper script(s) DIFFER from the bundled plugin copies "
                           f"({', '.join(stale)}) - usually the bundle is newer: run "
                           "`orchestrate-setup.py configure --apply` to refresh (the overwritten "
                           "copy is backed up to <dest>.bak). If the DEPLOYED copy is the newer "
                           "one (an older plugin cache, or a patch applied to the deployed path), "
                           "port it into the repo FIRST - a refresh would revert it")
    if missing:
        return _emit(WARN, "bundled helper source(s) missing "
                           f"({', '.join(missing)}); cannot verify the deployed copies")
    return _emit(PASS, "deployed helper scripts match the bundled plugin copies")


def _emit_helper_warnings(missing, unreadable):
    """Print stderr WARNINGs for helpers that cannot be deployed (missing bundled source, or an
    unreadable dest). Shared by configure's change-preview and its no-op early-return so neither
    path silently swallows the signal."""
    for name in missing:
        print(f"configure: WARNING - bundled helper source for {name} is missing under "
              f"{BUNDLED_SCRIPTS_DIR}; cannot deploy it (the rest still applies).", file=sys.stderr)
    for name in unreadable:
        print(f"configure: WARNING - deployed helper {os.path.join(SCRIPTS_DIR, name)} is unreadable; "
              "refusing to clobber it blind (the rest still applies).", file=sys.stderr)


def _frontmatter(path):
    """Parse a Markdown agent file's frontmatter under a STRICT GRAMMAR. Returns (keys, name) - the
    TOP-LEVEL keys, lowercased, and the `name:` value (or None) - or None for DOUBT. Every caller
    treats doubt as the unsafe answer: a file whose keys cannot be established must never be reported
    as carrying none (the "could not read" -> "nothing to read" -> PASS class this repo keeps
    re-growing).

    WHY A WHITELIST, NOT A KEY MATCHER (#428 hostile review). Claude Code parses this block with a
    full YAML 1.2 parser, so a privilege key can arrive in shapes a line matcher never sees: a flow
    mapping `{permissionMode: x}`, a JSON document, an indented root mapping, an anchor `&k key:`, a
    tag `!!str key:`, an escaped quoted key `"permission\x4dode":`, a merge key `<<: *a`, or tab
    indentation (CC retries with tabs turned into spaces). The first version matched unindented
    `key:` lines and IGNORED everything else, so each of those returned a confident EMPTY set -
    configure deployed a `bypassPermissions` role and doctor passed it. So instead of recognizing
    bad keys, this recognizes the ONE shape a role definition needs and calls everything else doubt:
      - blank lines and full-line `#` comments;
      - an unindented `key:` (plain, or quoted WITHOUT escapes) followed by a space or end-of-line;
      - SPACE-indented continuation lines, only after a key (nested values, block scalars).
    A tab in the indentation, an indented first line, or any other column-0 shape returns None.
    A leading BOM is stripped (CC strips it too) and CRLF is tolerated. Stdlib only."""
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except (OSError, UnicodeDecodeError):
        return None
    if text.startswith("\ufeff"):
        text = text[1:]
    lines = [ln[:-1] if ln.endswith("\r") else ln for ln in text.split("\n")]
    if not lines or lines[0].rstrip() != "---":
        return None
    keys, name, seen_key = set(), None, False
    for line in lines[1:]:
        if line.rstrip() == "---":
            return keys, name
        stripped = line.strip()
        if not stripped or line.lstrip(" ").startswith("#"):
            continue
        indent = line[:len(line) - len(line.lstrip())]
        if "\t" in indent:
            return None                      # tab indentation: CC re-parses it as spaces - doubt
        if indent:
            if not seen_key:
                return None                  # an indented ROOT mapping - doubt
            continue                         # a nested value / block-scalar continuation
        m = _FM_KEY_RE.match(line)
        if not m:
            return None                      # flow / JSON / anchor / tag / merge / escape / `?` - doubt
        key = (m.group(1) or m.group(2) or m.group(3)).lower()
        keys.add(key)
        seen_key = True
        if key == "name":
            # Only a CLEAN name is a KNOWN name: a bare or wholly-quoted token and nothing after it.
            # `"x" # c`, `>-` + continuation, `!!str x`, `&a x`, an escape, or an empty value (the
            # name on the next line) all make CC's name differ from this text - so they leave the
            # name UNKNOWN (None), and _agent_is_ours() then judges ownership from the raw text.
            nm = _CLEAN_NAME_RE.match((m.group(4) or "").strip())
            name = (nm.group(1) or nm.group(2) or nm.group(3)) if nm else None
    return None  # no closing delimiter: the frontmatter extent is unknown


def _frontmatter_keys(path):
    """The top-level key set of _frontmatter(path), or None on doubt."""
    fm = _frontmatter(path)
    return None if fm is None else fm[0]


def _agent_names():
    """The bundled orchestrate role definitions, by basename, sorted. None when the bundled dir is
    absent or unreadable (a dev-layout problem the caller reports - never an empty 'all current')."""
    try:
        entries = os.listdir(BUNDLED_AGENTS_DIR)
    except OSError:
        return None
    return sorted(n for n in entries
                  if n.startswith(AGENT_PREFIX) and n.endswith(".md")
                  and os.path.isfile(os.path.join(BUNDLED_AGENTS_DIR, n)))


def _agent_deploy_action(name):
    """What `configure` must do to put bundled role definition `name` at AGENTS_DIR. The helper
    vocabulary (_helper_deploy_action), plus 'forbidden-source': the BUNDLED file itself carries a
    privilege-bearing key (or its frontmatter is unparseable), so it is refused rather than
    deployed-then-failed-by-doctor."""
    src = os.path.join(BUNDLED_AGENTS_DIR, name)
    dest = os.path.join(AGENTS_DIR, name)
    if not os.path.isfile(src):
        return "missing-source"
    keys = _frontmatter_keys(src)
    if keys is None or keys & set(AGENT_FORBIDDEN_KEYS):
        return "forbidden-source"
    if os.path.islink(dest):
        return "replace-symlink" if os.path.exists(dest) else "replace-broken-symlink"
    if not os.path.exists(dest):
        return "deploy"
    if not os.access(dest, os.R_OK):
        return "unreadable"
    if not _files_identical(src, dest):
        return "refresh"
    return None


def _deploy_agent(name):
    """Deploy bundled role definition `name` to AGENTS_DIR. Same contract as _deploy_helper - a
    symlink dest is moved aside to <dest>.bak, a differing regular file is backed up to <dest>.bak
    (VERIFIED, via the one shared _backup_before_overwrite) and the overwrite REFUSED if that fails,
    atomic temp-then-replace - except the copy is NOT made executable: it is a Markdown definition.
    Returns (ok, message)."""
    src = os.path.join(BUNDLED_AGENTS_DIR, name)
    dest = os.path.join(AGENTS_DIR, name)
    action = _agent_deploy_action(name)
    if action == "missing-source":
        return False, f"agent {name}: bundled source missing at {src} - cannot deploy"
    if action == "forbidden-source":
        return False, (f"agent {name}: bundled source {src} carries a privilege-bearing frontmatter key "
                       f"({'/'.join(AGENT_FORBIDDEN_KEYS)}) or unparseable frontmatter - refusing to deploy")
    if action == "unreadable":
        return False, f"agent {name}: dest {dest} exists but is unreadable - refusing to clobber blind"
    if action is None:
        return True, f"agent {name}: already current"
    try:
        os.makedirs(AGENTS_DIR, exist_ok=True)
        if os.path.islink(dest):
            os.replace(dest, dest + ".bak")
        elif action == "refresh":
            ok, err = _backup_before_overwrite(dest)
            if not ok:
                return False, (f"agent {name}: could not back up {dest} before overwriting it "
                               f"({err}); refusing to replace it unbacked")
        fd, tmp = tempfile.mkstemp(dir=AGENTS_DIR, prefix=".orch-agent-")
        os.close(fd)
        try:
            shutil.copy2(src, tmp)
            os.replace(tmp, dest)  # atomic
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        verb = {"deploy": "deployed", "refresh": "refreshed (differed)",
                "replace-symlink": "replaced symlink for",
                "replace-broken-symlink": "replaced broken symlink for"}.get(action, "deployed")
        return True, f"agent {name}: {verb} -> {dest}"
    except OSError as e:
        return False, f"agent {name}: FAILED to deploy to {dest}: {e}"


def _project_agents_dir():
    """The current project's .claude/agents dir, or None. ORCHESTRATE_PROJECT_AGENTS_DIR overrides it
    outright (the harness points it at a fixture); else ORCHESTRATE_PROJECT_DIR, else the git
    toplevel of CWD - the same project resolution _cascade_files uses. Project scope OUTRANKS user
    scope for a same-named agent per the Claude Code docs, so a target repo shipping its own
    orchestrate-<role>.md silently replaces the deployed role."""
    override = os.environ.get("ORCHESTRATE_PROJECT_AGENTS_DIR")
    if override:
        return override
    proj = os.environ.get("ORCHESTRATE_PROJECT_DIR")
    if not proj:
        try:
            p = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True,
                               text=True, timeout=10)
            proj = p.stdout.strip() if p.returncode == 0 else ""
        except (OSError, subprocess.SubprocessError):
            proj = ""
    return os.path.join(proj, ".claude", "agents") if proj else None


def _cc_frontmatter_region(path):
    """The raw text Claude Code would hand to its YAML parser as this file's frontmatter, via CC's own
    split regex: a str, "" when CC finds no frontmatter (so it loads no name and no keys), or None
    when the file cannot be read."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            text = f.read()
    except OSError:
        return None
    if text.startswith("\ufeff"):
        text = text[1:]
    m = _CC_FM_RE.match(text)
    return m.group(1) if m else ""


def _agent_is_ours(path, fm):
    """Could Claude Code load this file AS an orchestrate role? True / False / None (unreadable).

    CC names an agent from its frontmatter `name:`, not its filename. When _frontmatter() read a
    CLEAN name, that name decides. When it could NOT (out-of-grammar frontmatter, or a name in any
    YAML form other than a bare/quoted token), the question is answered FAIL-CLOSED from the raw
    region CC itself parses: ours if it contains `orchestrate` or a backslash. That is sufficient
    because a YAML name can only yield the contiguous `orchestrate-` prefix by containing it
    literally or through an escape - folding and plain multi-line scalars join with a SPACE (#428
    fix-scoped review: a quoted-name-plus-comment, a `>-` name, and a flow mapping in a
    non-prefixed file each loaded AS an orchestrate role while doctor judged them foreign)."""
    if os.path.basename(path).startswith(AGENT_PREFIX):
        return True
    if fm is not None and fm[1] is not None:
        return fm[1].startswith(AGENT_PREFIX)
    region = _cc_frontmatter_region(path)
    if region is None:
        return None
    return "orchestrate" in region.lower() or "\\" in region


def _walk_agent_files(root):
    """Every `*.md` under `root`, RECURSIVELY and following symlinks - the set Claude Code itself
    loads (its agent-dir walk descends into subdirectories). Returns (paths, errors). A directory
    that cannot be listed is an ERROR, never an empty result, and a symlink cycle is cut by tracking
    real paths. Paths are sorted for stable output."""
    paths, errors, seen = [], [], set()

    def onerror(e):
        errors.append(f"cannot list {getattr(e, 'filename', root)} ({e.strerror or e})")

    for dirpath, dirnames, filenames in os.walk(root, onerror=onerror, followlinks=True):
        real = os.path.realpath(dirpath)
        if real in seen:
            dirnames[:] = []
            continue
        seen.add(real)
        paths.extend(os.path.join(dirpath, f) for f in filenames if f.endswith(".md"))
    return sorted(paths), errors


def check_agents():
    """Doctor check for the deployed role definitions (#428). Read-only. Order = severity:
      FAIL - a deployed agent that is OURS carries permissionMode/hooks/mcpServers, or its
             frontmatter is outside the strict grammar (doubt is a FAIL: an unverifiable file might
             carry exactly those keys); or the agents dir cannot be fully listed.
             OURS = the FILENAME starts with `orchestrate-` OR its frontmatter `name:` does. Claude
             Code names an agent from `name:`, not the filename, and walks SUBDIRECTORIES - so a
             prefix-only, top-level-only scan missed `sub/orchestrate-x.md` and a `notours.md` whose
             `name: orchestrate-implementer` loads AS that role (#428 hostile review).
      WARN - an orchestrate role uses a key #426 measured as ignored (omitClaudeMd/effort); another
             tool's agent sets permissionMode (same cross-repo broadening class, not ours to fail);
             a project .claude/agents/orchestrate-*.md shadows a deployed role, or that project dir
             cannot be read; a bundled role is undeployed, DIFFERS, or was REFUSED by configure.
      PASS - otherwise."""
    fail, warn = [], []
    if os.path.lexists(AGENTS_DIR) and not os.path.isdir(AGENTS_DIR):
        fail.append(f"{AGENTS_DIR} exists but is not a directory - role definitions cannot deploy there")
        files, errors = [], []
    else:
        files, errors = _walk_agent_files(AGENTS_DIR) if os.path.isdir(AGENTS_DIR) else ([], [])
    for e in errors:
        fail.append(f"{e}; deployed agent definitions unverifiable")
    for path in files:
        rel = os.path.relpath(path, AGENTS_DIR)
        fm = _frontmatter(path)
        ours = _agent_is_ours(path, fm)
        if fm is None:
            if ours is False and _cc_frontmatter_region(path) == "":
                # CC's own split finds NO frontmatter here, so CC reads no keys from it at all: it
                # cannot grant anything, and warning about an unrelated Markdown file is noise
                # (Copilot on PR #431). A PREFIXED file never reaches this branch as not-ours, so
                # a broken orchestrate role definition still FAILs below.
                continue
            if ours is False:
                # CC cannot load this as an orchestrate role, but its keys are still unknown.
                warn.append(f"{rel}: frontmatter outside the strict grammar - cannot verify it does "
                            "not set permissionMode")
            else:
                fail.append(f"{rel}: frontmatter unreadable or outside the strict grammar, and it may "
                            "load as an orchestrate role - cannot verify it grants nothing")
            continue
        keys, name = fm
        if ours is None:
            ours = True  # readable enough to parse, yet unreadable for the region: doubt -> ours
        if not ours:
            label = rel
        elif name is not None and not os.path.basename(path).startswith(AGENT_PREFIX):
            label = f"{rel} (name: {name})"
        elif name is None and not os.path.basename(path).startswith(AGENT_PREFIX):
            label = f"{rel} (name unclear - may load as an orchestrate role)"
        else:
            label = rel
        bad = sorted(keys & set(AGENT_FORBIDDEN_KEYS))
        if ours and bad:
            fail.append(f"{label}: carries {', '.join(bad)}")
        elif not ours and "permissionmode" in keys:
            warn.append(f"{rel} (not an orchestrate role) sets permissionMode - it applies in EVERY repo "
                        "that spawns it and escalates a default-mode parent")
        inert = sorted(keys & set(AGENT_INERT_KEYS))
        if ours and inert:
            warn.append(f"{label}: uses {', '.join(inert)}, which #426 measured as IGNORED for teammates")
    proj = _project_agents_dir()
    if proj and os.path.isdir(proj) and os.path.realpath(proj) != os.path.realpath(AGENTS_DIR):
        pfiles, perrors = _walk_agent_files(proj)
        for e in perrors:
            warn.append(f"{e}; cannot check the project for a shadowing orchestrate role")
        shadows = []
        for path in pfiles:
            owner = _agent_is_ours(path, _frontmatter(path))
            if owner is None:
                warn.append(f"cannot read {path}; cannot check whether it shadows an orchestrate role")
            elif owner:
                shadows.append(os.path.relpath(path, proj))
        if shadows:
            warn.append(f"project {proj} defines {', '.join(shadows)} - project scope OUTRANKS the "
                        "deployed user-scope role of the same name")
    names = _agent_names()
    if names is None:
        warn.append(f"bundled agent definitions not found at {BUNDLED_AGENTS_DIR}; cannot verify deployment")
    else:
        actions = {n: _agent_deploy_action(n) for n in names}
        undeployed = [n for n, a in actions.items() if a == "deploy"]
        differ = [n for n, a in actions.items() if a in ("refresh", "replace-symlink", "replace-broken-symlink")]
        refused = [n for n, a in actions.items() if a in ("forbidden-source", "unreadable", "missing-source")]
        if undeployed:
            warn.append(f"role definition(s) not yet deployed ({', '.join(undeployed)}) - run "
                        "`orchestrate-setup.py configure --apply`; until then roles spawn without a tool allowlist")
        if differ:
            warn.append(f"deployed role definition(s) DIFFER from the bundled copies ({', '.join(differ)}) - "
                        "usually the bundle is newer: `configure --apply` refreshes (overwritten copy -> <dest>.bak)")
        if refused:
            warn.append(f"role definition(s) configure CANNOT deploy ({', '.join(refused)}) - a bundled source "
                        "carries a privilege key or unparseable frontmatter, or the dest is unreadable")
    for m in fail:
        _emit(FAIL, f"agent definition {m}")
    for m in warn:
        _emit(WARN, f"agent definitions: {m}")
    if fail:
        return FAIL
    if warn:
        return WARN
    return _emit(PASS, "deployed orchestrate role definitions are current and carry no privilege-bearing keys")


def _report_agent_block(blocked):
    """The one line --apply prints before exiting nonzero on role definitions it could not deploy -
    a refused privilege-bearing source, an unreadable dest it will not clobber, or a vanished source.
    Each is a role that will spawn WITHOUT its tool allowlist, so a scripted setup must not read the
    run as success."""
    print(f"configure: {len(blocked)} role definition(s) NOT deployed ({', '.join(blocked)}; see the "
          "warnings above) - exiting nonzero.", file=sys.stderr)


def _emit_agent_warnings(agent_list, problems):
    """stderr WARNINGs for role definitions configure cannot deploy. A missing bundled dir is
    reported, never read as 'nothing to deploy'."""
    if agent_list is None:
        print(f"configure: WARNING - bundled agent definitions not found at {BUNDLED_AGENTS_DIR}; "
              "cannot deploy the orchestrate role definitions (the rest still applies).", file=sys.stderr)
        return
    why = {"missing-source": "bundled source missing",
           "forbidden-source": "bundled source carries a privilege-bearing key or unparseable frontmatter",
           "unreadable": "deployed copy is unreadable - refusing to clobber it blind"}
    for name, a in problems:
        print(f"configure: WARNING - role definition {name}: {why[a]}; not deployed "
              "(the rest still applies).", file=sys.stderr)


def check_repo_main(repo):
    """Returns (status, head_sha_or_None)."""
    if not repo:
        return _emit(WARN, "no --repo given; skipping repo/HEAD check"), None
    try:
        head = subprocess.run(["git", "-C", repo, "rev-parse", "--short", "HEAD"],
                              capture_output=True, text=True, timeout=15)
        dirty = subprocess.run(["git", "-C", repo, "status", "--porcelain"],
                              capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError) as e:
        return _emit(FAIL, f"could not inspect repo {repo}: {e}"), None
    if head.returncode != 0:
        return _emit(FAIL, f"{repo} is not a git repo"), None
    h = head.stdout.strip()
    if dirty.stdout.strip():
        return _emit(WARN, f"{repo} HEAD={h} but working tree is DIRTY (stray files won't block, just a heads-up)"), h
    return _emit(PASS, f"{repo} clean at HEAD={h}"), h


def _normalize_allow_entry(entry):
    """Collapse leading // inside tool parens to a single / (Claude-Code idiom -> real path)."""
    import re
    return re.sub(r'\(//([^)]+)\)', r'(/\1)', entry)


def _missing_allow_entries(settings):
    """Compute the allow-list entries documented in required-permissions.md that are
    ABSENT from settings.json. Returns a sorted list (possibly empty), or None if the
    required-permissions section cannot be read (file missing or no section). Shared by
    `doctor` (check_allowlist) and `configure` so both see the same diff."""
    import re
    allow = set(_normalize_allow_entry(e) for e in (settings or {}).get("permissions", {}).get("allow", []))
    req_file = os.path.join(TEMPLATES, "required-permissions.md")
    try:
        text = open(req_file).read()
    except OSError:
        return None
    # Extract only the "## Needed allow-list entries" section (stop at the next ## heading).
    section_match = re.search(r'^## Needed allow-list entries[^\n]*\n(.*?)(?=^## |\Z)',
                               text, re.MULTILINE | re.DOTALL)
    if not section_match:
        return None
    # DOC CONTRACT (issue #107): every backticked Bash/Write/Edit/Read(...) token in this
    # section that is NOT on a NOTE: line is a PRESCRIBED allow-list entry. Prose that merely
    # NAMES a rule it does NOT prescribe (e.g. "REMOVE any broad `gh api` allow-rule") MUST
    # NOT wrap that rule as a backticked Perm token, or it becomes a phantom "needed" entry
    # that configure --apply would write and doctor would WARN as "missing". The parser stays
    # deliberately simple; the doc honours the contract; test-orchestrate-setup.py pins the
    # exact harvested set so a reintroduced phantom (or a dropped real entry) fails CI.
    needed = set()
    for line in section_match.group(1).splitlines():
        # Skip lines that are commentary/notes (not prescriptive allow-list items).
        if "NOTE:" in line:
            continue
        for entry in re.findall(r"`(Bash\([^`]+\)|Write\([^`]+\)|Edit\([^`]+\)|Read\([^`]+\))`", line):
            needed.add(_normalize_allow_entry(entry))
    return sorted(n for n in needed if n not in allow)


def check_allowlist(settings):
    missing = _missing_allow_entries(settings)
    if missing is None:
        return _emit(WARN, "required-permissions.md missing or has no '## Needed allow-list entries' section; skipping allow-list diff")
    if not missing:
        return _emit(PASS, "allow-list covers the documented bot entries")
    _emit(WARN, f"{len(missing)} allow-list entries from required-permissions.md are MISSING:")
    for m in missing:
        print(f"         {m}")
    print("         (run `orchestrate-setup.py configure --apply` to add these + the floor hook with consent)")
    return WARN


def _derive_repo_slug(repo):
    """Derive the owner/name slug from the repo path's git remote origin URL.

    Handles both SSH and HTTPS GitHub remote forms:
      git@github.com:owner/name.git  ->  owner/name
      https://github.com/owner/name.git  ->  owner/name
      https://github.com/owner/name     ->  owner/name

    Raises SystemExit with a clear error if the remote cannot be resolved or
    parsed (never silently renders a filesystem path into the brief).
    """
    try:
        p = subprocess.run(["git", "-C", repo, "remote", "get-url", "origin"],
                           capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError) as e:
        raise SystemExit(f"scaffold_artifacts: ABORT - cannot run git to resolve remote "
                         f"for {repo}: {e}") from e
    if p.returncode != 0:
        raise SystemExit(
            f"scaffold_artifacts: ABORT - cannot derive owner/name slug for the pr-shipper brief.\n"
            f"  repo path: {repo}\n"
            f"  `git -C {repo} remote get-url origin` failed (rc={p.returncode}).\n"
            f"  The brief's <REPO> placeholder requires an owner/name slug (e.g. 'owner/repo'), "
            f"not a filesystem path.\n"
            f"  Fix: add an 'origin' remote pointing to the GitHub repo, then re-run `up`."
        )
    url = p.stdout.strip()
    # SCP-SSH: git@github.com:owner/name.git or git@github.com:owner/name
    m = re.match(r"git@[^:]+:([^/]+/[^/]+?)(?:\.git)?$", url)
    if m:
        return m.group(1)
    # HTTPS: https://github.com/owner/name.git or https://github.com/owner/name
    m = re.match(r"https?://[^/]+/([^/]+/[^/]+?)(?:\.git)?$", url)
    if m:
        return m.group(1)
    # ssh:// URL form: ssh://[user@]host[:port]/owner/name[.git]
    # e.g. ssh://git@github.com/owner/name.git
    #      ssh://git@ssh.github.com:443/owner/name.git
    #      ssh://github.com/owner/name
    m = re.match(r"^ssh://[^/]+/([^/]+/[^/]+?)(?:\.git)?$", url)
    if m:
        return m.group(1)
    raise SystemExit(
        f"scaffold_artifacts: ABORT - cannot parse owner/name slug from remote URL.\n"
        f"  repo path: {repo}\n"
        f"  remote origin URL: {url!r}\n"
        f"  Expected SCP-SSH (git@github.com:owner/name.git), HTTPS "
        f"(https://github.com/owner/name), or ssh:// "
        f"(ssh://[user@]host[:port]/owner/name) form.\n"
        f"  Fix: set origin to a GitHub SSH or HTTPS URL, then re-run `up`;\n"
        f"  or use --slug owner/name to supply the slug directly."
    )


def scaffold_artifacts(team, repo, spacing, slug=None):
    # P3-A: all artifacts live under a per-team dir so parallel teams don't clobber each
    # other (stack drops its <team>- prefix - the dir now carries the team identity).
    team_dir = os.path.join(ARTIFACTS, team)
    os.makedirs(team_dir, exist_ok=True)
    stack = os.path.join(team_dir, "stack.json")
    with open(stack, "w") as f:
        json.dump([], f)
    triage = os.path.join(team_dir, "pr-triage")
    os.makedirs(triage, exist_ok=True)
    os.makedirs(os.path.join(team_dir, "adv-review"), exist_ok=True)
    # Planner (lookahead) role artifact (#11): the read-only planner overwrites this DRAFT
    # proposal; the lead ratifies. Seed it empty so a consumer always finds valid JSON.
    planner_dir = os.path.join(team_dir, "planner")
    os.makedirs(planner_dir, exist_ok=True)
    with open(os.path.join(planner_dir, "proposed.json"), "w") as f:
        json.dump({"flags": []}, f)
    brief_out = os.path.join(team_dir, "pr-shipper-brief.md")
    src = os.path.join(TEMPLATES, "pr-shipper-brief.md")
    try:
        body = open(src).read()
    except OSError:
        body = "# pr-shipper brief\n(template not found; fill manually)\n"
    # Derive the owner/name slug from the repo's git remote - the brief's <REPO> placeholders
    # require a slug (gh + pr-watch.sh both reject a filesystem path). Fail loudly if the
    # remote cannot be resolved so the operator never gets a silently-broken brief.
    # When a slug override is provided (via --slug on up), skip remote derivation entirely.
    if slug is None:
        slug = _derive_repo_slug(repo)
    # Substitute the real template tokens: <REPO>, <STACK>, <SPACING_MIN>.
    # The team is captured in the injected header comment; the template has no team token.
    body = (body.replace("<REPO>", slug)
                .replace("<STACK>", stack)
                .replace("<SPACING_MIN>", str(spacing)))
    header = f"<!-- rendered by orchestrate-setup.py: team={team} repo={repo} slug={slug} spacing={spacing}min stack={stack} -->\n"
    with open(brief_out, "w") as f:
        f.write(header + body)
    return stack, triage, brief_out


# The stillwater profile config keys `up` captures from its env and persists for the
# session so `orchestrate-resources.py allocate` can read them without re-exporting each
# time. These are PATHS (keyfile path, music dir, source DB), NOT secret material - the
# encryption KEY itself stays a 0600 file beside the DB, never stored here; only its path is.
PROFILE_ENV_KEYS = ("ORCHESTRATE_STILLWATER_KEYFILE", "ORCHESTRATE_STILLWATER_MUSIC",
                    "ORCHESTRATE_STILLWATER_DB")


def write_profile_env(team_dir):
    """Persist whichever PROFILE_ENV_KEYS are set in this env to <team_dir>/profile.env as
    eval-able `export K=V` lines, created 0600. Only set keys are written; absent keys are
    simply omitted (no hard-fail if none are set - the generic profile needs none)."""
    set_keys = [(k, os.environ[k]) for k in PROFILE_ENV_KEYS if os.environ.get(k, "")]
    path = os.path.join(team_dir, "profile.env")
    # 0600 from birth (these are paths, not secrets, but no reason to make them world-readable).
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write("# stillwater profile config captured at `up` time (PATHS, not secret material;\n"
                "# the encryption key stays a 0600 file beside the DB - only its path is here).\n")
        for k, v in set_keys:
            f.write(f"export {k}={v}\n")
    os.chmod(path, 0o600)  # enforce even if it pre-existed with looser perms
    return path


def _atomic_write_json(path, data):
    """Serialize `data` to `path` atomically: write a temp file in the SAME directory, fsync it,
    then os.replace (an atomic same-filesystem rename on POSIX). A partial/failed write can never
    leave `path` truncated - a reader or a crash sees either the prior complete file or the new
    complete one. Preserves the existing file mode when `path` already exists. Callers still back
    up first; this is the durability guarantee on top of that. Raises OSError on failure (the temp
    file is cleaned up first), so existing `except OSError` write-error handling still applies."""
    d = os.path.dirname(path) or "."
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".orch-tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        try:
            os.chmod(tmp, os.stat(path).st_mode & 0o777)
        except OSError:
            pass  # path may not exist yet (first write); mkstemp's 0600 is acceptable then
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# First char must be alphanumeric: blocks path-escape (`.`/`..`/`/`) AND leading-dash
# names like `-rf` that would later be mis-parsed as flags by shell tools touching the dir.
TEAM_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]*$')


def _validate_team(team):
    """A team name becomes a /tmp path component, so reject anything that could escape
    the artifact dir or break os.path.join. SystemExit -> clean non-zero, no traceback."""
    if not team or not TEAM_RE.match(team):
        raise SystemExit(f"up: ABORT - invalid --team {team!r}; must start with a letter or "
                         "digit and contain only [A-Za-z0-9._-] (no '/', no leading '.'/'-').")


def _now_iso():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# #312: the single honest explanation for "up cannot arm here". Held as ONE constant so the
# fail-fast pre-check and the arm_marker backstop can never drift into telling the operator two
# different stories. After #312 this is a NARROW case: tmux is NOT required (the session id is
# the fallback), so reaching this means NEITHER identifier exists - a session the floor could
# never gate anyway.
_NO_SESSION_KEY_ABORT = (
    "\nup: ABORT - cannot arm the floor marker: no session key.\n"
    "  Neither $TMUX nor $CLAUDE_CODE_SESSION_ID is set, so this session cannot be keyed.\n"
    "  orchestrate-guard.sh derives its key from the same two, in the same order; with no\n"
    "  key the marker-gated merge deny cannot engage, and a team stood up here would run\n"
    "  with the Tier-2 merge gate OFF. Refusing is the safe direction.\n"
    "  tmux is NOT required (#312): a normal Claude Code session always exports\n"
    "  $CLAUDE_CODE_SESSION_ID, so this should not happen in practice - if it does, the\n"
    "  environment is stripping it (check any env-sanitizing wrapper)."
)


def _session_key():
    """This session's marker key, mirroring the guard's derivation EXACTLY.

    #312 TWO-STEP PRECEDENCE (tmux is no longer required to run a GATED session):
      1. $TMUX -> sanitized, NO prefix, BYTE-IDENTICAL to the pre-#312 key. Compatibility
         requirement, not style: reshaping it would ORPHAN every currently-armed session's
         marker on redeploy, silently dropping its Tier-2 merge gate.
      2. $CLAUDE_CODE_SESSION_ID -> 'ccsid_' + sanitized. Exported by Claude Code into every
         child process, so this script and the guard hook read the SAME value. A subagent's
         id is byte-identical to its lead's - verified by execution, and pinned by the #312
         end-to-end case in test-orchestrate-setup.py - so in-process teammates (what a
         teammate IS outside tmux) key with the lead and stay gated.
      3. neither -> None: no key, no marker, not gated. Fail closed, as before.

    The 'ccsid_' prefix is a CONVENTION, not a reserved namespace: '_' is not in [A-Za-z0-9],
    so the sanitizer maps it to itself and a crafted $TMUX of literally 'ccsid_a_b' would key
    the same as session id 'a-b'. Unreachable in practice (a real $TMUX is a socket path and
    always begins with '/', which sanitizes to a leading '_') and outside the threat model
    (honest bot, not adversarial evasion) - recorded as a limitation, never claimed as a
    guarantee.

    INVARIANT - THIS FUNCTION AND `orchestrate-guard.sh`'s `_session_keys()` FIRST candidate (and
    `orchestrate-authorize-merge.sh`) ARE ONE CONTRACT IN THREE LANGUAGES. They must agree
    byte for byte. Drift means a marker armed under one key and looked up under another,
    i.e. the merge gate SILENTLY OFF - the worst failure this repo has. Never edit one side
    alone; test-orchestrate-setup.py pins cross-language agreement against the real guard."""
    # Byte-mode to match the guard's `LC_ALL=C tr -c 'A-Za-z0-9' '_'` (each non-alnum BYTE
    # -> '_'), so the two sides key identically regardless of locale. surrogateescape
    # round-trips the original env bytes; the result is pure ASCII alnum/underscore.
    def _sanitize(value):
        return re.sub(rb'[^A-Za-z0-9]', b'_', value.encode("utf-8", "surrogateescape")).decode("ascii")

    tmux = os.environ.get("TMUX", "")
    if tmux:
        return _sanitize(tmux)
    ccsid = os.environ.get("CLAUDE_CODE_SESSION_ID", "")
    if ccsid:
        return "ccsid_" + _sanitize(ccsid)
    return None


def _marker_path():
    """The path this session ARMS under (first-precedence key). See _marker_paths() for
    teardown, which must clear EVERY candidate."""
    key = _session_key()
    return os.path.join(FLOOR_DIR, key) if key else None


def _session_keys():
    """EVERY key this session could have armed under, first-precedence first. MIRRORS the
    DERIVATION REGISTRY in `scripts/orchestrate-guard.sh` - the guard's `marker_active()`
    treats ANY of these as gating, so teardown must clear ALL of them."""
    def _sanitize(value):
        return re.sub(rb'[^A-Za-z0-9]', b'_', value.encode("utf-8", "surrogateescape")).decode("ascii")

    keys = []
    tmux = os.environ.get("TMUX", "")
    if tmux:
        keys.append(_sanitize(tmux))
    ccsid = os.environ.get("CLAUDE_CODE_SESSION_ID", "")
    if ccsid:
        keys.append("ccsid_" + _sanitize(ccsid))
    return keys


def _marker_paths():
    """EVERY marker path this session could own.

    #312 TEARDOWN INVARIANT: `down` must clear ALL of them, not just _marker_path(). The
    guard gates on ANY candidate marker, so removing only the first-precedence one can leave
    the session GATED after `down`: arm with $TMUX absent (ccsid key), later run `down` with
    $TMUX set, and the ccsid marker survives - the merge gate stays armed until its 72h TTL
    expires, with `down` reporting success. Fail toward DISARMED: remove everything this
    session could have armed."""
    return [os.path.join(FLOOR_DIR, k) for k in _session_keys()]


def arm_marker(team, repo, head):
    """Arm THIS session's keyed marker. Refuses only when the session has NO key at all.

    #312: tmux is NOT required - `_session_key()` falls back to $CLAUDE_CODE_SESSION_ID, so
    this raises only when NEITHER identifier is set. The message must not name $TMUX as the
    cause: it is interpolated into cmd_up's operator-facing abort, which would then print
    `_NO_SESSION_KEY_ABORT` ("tmux is NOT required (#312)") immediately followed by a
    contradicting "without $TMUX" - two stories in one message, the exact failure the shared
    constant exists to prevent."""
    path = _marker_path()
    if not path:
        raise RuntimeError("no session key: neither $TMUX nor $CLAUDE_CODE_SESSION_ID is set")
    os.makedirs(FLOOR_DIR, exist_ok=True)
    with open(path, "w") as f:
        f.write(f"orchestrate session\nteam: {team}\nstarted: {_now_iso()}\n"
                f"repo: {repo}\nhead: {head}\ntmux: {os.environ.get('TMUX', '')}\n")
    return path


def _feed_guard(command):
    payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}})
    p = subprocess.run([GUARD], input=payload, capture_output=True, text=True, timeout=15)
    return p.returncode


def armed_self_test():
    """With the marker armed, the guard must HARD-DENY (exit 2) ALL THREE:
      - Tier-1 push-main, AND
      - Tier-2 merge-by-API (`gh api ... pulls/N/merge` mutating), AND
      - Tier-2 `gh pr merge` CLI (`is_pr_merge`, #105).
    All payloads are built here and fed on stdin, so the live hook never sees a trigger
    on the command line (the orchestrate test-driving rule). skills/orchestrate/design/DESIGN-deterministic-floor.md
    (section 'Cases (minimum)') claims this assertion for all three paths -- the code
    matches the doc."""
    t1 = _feed_guard("git push origin main")
    t2 = _feed_guard("gh api -X PUT repos/o/r/pulls/5/merge")
    t3 = _feed_guard("gh pr " + "merge 5")
    return t1 == 2 and t2 == 2 and t3 == 2


# The literal command the Tier-2 merge gate keeps OUT of the allow-list so Claude Code
# prompts the human. Assembled from pieces so this source line carries no trigger string
# for the live PreToolUse Bash hook (which inspects command lines, not file contents).
MERGE_TARGET = "gh pr " + "merge"


# Regex (string body) matching the FAMILY of commands the Tier-2 gate must keep gated:
# the bare merge command, optionally followed by an argument boundary and any args. Built
# from MERGE_TARGET so this source line carries no trigger triple.
_MERGE_FAMILY_RE = re.compile("^" + re.escape(MERGE_TARGET) + r"(\s.*)?$", re.DOTALL)


def _rule_to_regex(pattern):
    """Translate a Bash allow specifier (the inner part of `Bash(<pattern>)`) into a regex
    body describing the set of command strings it GRANTS, faithful to Claude Code permission
    semantics (https://code.claude.com/docs/en/permissions):

      - a trailing ` *` (space-star) or `:*` is a BOUNDARY wildcard: it grants the literal
        prefix followed by a word/argument boundary (whitespace) and then anything. So
        `gh pr:*` grants `gh pr <anything>` but NOT `gh project` (no boundary after `gh pr`).
      - any OTHER `*` -- leading, infix, or a trailing `*` with no preceding space -- is a
        PLAIN glob translated to `.*` (matches any run, including spaces). So `gh pr*` is a
        plain prefix that matches `gh pr merge`, and `gh*merge` matches across a space.
      - a wildcard-free specifier matches the command exactly, or that command followed by
        an argument boundary (CC prefix-matches a bare specifier against the same command
        with trailing args), modeled as `<literal>(\\s.*)?`.

    The specifier is matched LITERALLY: a quoted or space-padded specifier (e.g. `"gh pr"`
    or ` gh pr:*`) carries those characters into the regex, so it cannot match a real
    command (which carries no quotes/leading space). No trimming or unquoting is done -- that
    is intentional, so a quoted/padded rule never spuriously shadows the gate."""
    if pattern.endswith(" *") or pattern.endswith(":*"):
        prefix = re.escape(pattern[:-2]).replace(r"\*", ".*")
        # literal prefix, then an argument boundary (whitespace) + anything, or nothing
        return prefix + r"(\s.*)?"
    if "*" in pattern:
        return re.escape(pattern).replace(r"\*", ".*")
    # wildcard-free: exact command, or that command followed by an argument boundary
    return re.escape(pattern) + r"(\s.*)?"


def _shell_clauses(pattern):
    """Split a rule body into shell CLAUSES on unquoted, unescaped separators (#369 round 2).

    Returns the list of clause strings (always at least one). A raw `split("&&")` was wrong in
    BOTH directions, and CodeRabbit caught both on the first version of this fix:

      FALSE NEGATIVE - `cd /tmp && echo ready && *` kept only the FIRST clause, so the probe
      never saw that the trailing `*` grants `gh pr merge` as a third clause. Multi-clause
      rules were simply not inspected past their head.

      FALSE POSITIVE - `gh pr merge --body 'a && b'` carries a separator inside a QUOTED
      argument. That is ONE command, but raw matching read it as chained, rejected the
      merge-scoped exemption, and reported a sanctioned rule as a shadow.

    Also handles UNSPACED separators (`echo ok;gh pr merge`), which the previous joiner-based
    probe could not match because it only tried spaced forms.

    Deliberately NOT a shell parser: it tracks single/double quotes and backslash escapes,
    which covers how these rules are actually written. On anything it cannot tokenize it
    returns the whole pattern as ONE clause, which routes the rule to the ordinary
    intersection tests rather than silently exempting it - degrade toward INSPECTION, never
    toward a free pass."""
    clauses, buf = [], []
    i, n = 0, len(pattern)
    quote = None          # active quote char, or None
    while i < n:
        c = pattern[i]
        if quote:
            buf.append(c)
            if c == "\\" and quote == '"' and i + 1 < n:      # escape inside double quotes
                i += 1; buf.append(pattern[i])
            elif c == quote:
                quote = None
            i += 1
            continue
        if c == "\\" and i + 1 < n:                            # escaped char outside quotes
            buf.append(c); i += 1; buf.append(pattern[i]); i += 1
            continue
        if c in ("'", '"'):
            quote = c; buf.append(c); i += 1
            continue
        two = pattern[i:i + 2]
        if two in ("&&", "||"):
            clauses.append("".join(buf).strip()); buf = []; i += 2
            continue
        if c in (";", "|", "\n"):
            clauses.append("".join(buf).strip()); buf = []; i += 1
            continue
        buf.append(c); i += 1
    if quote:                       # unterminated quote: cannot tokenize -> ONE clause
        return [pattern]
    clauses.append("".join(buf).strip())
    return [c for c in clauses if c] or [pattern]


def _is_merge_scoped(pattern):
    """True iff the specifier's language is a SUBSET of the merge family - i.e. it grants
    only `gh pr merge` and its own args/flags, nothing broader.

    The three sanctioned forms (and their wildcard-free with-args variants) are accepted:
      - exact bare:          `gh pr merge`        (grants merge or merge + args)
      - boundary-star:       `gh pr merge *`      (grants merge + at least one arg)
      - boundary-colon-star: `gh pr merge:*`      (same, colon boundary form)
      - exact with args:     `gh pr merge --flag` (grants only that one invocation)

    Any other form - a plain-glob prefix like `gh pr merg*`, a broader boundary like
    `gh pr:*`, or anything with a wildcard not in the recognised tail positions - is NOT
    merge-scoped and is left to the intersection check in _merge_rule_shadows."""
    if pattern == MERGE_TARGET:
        return True
    if pattern.endswith(" *") or pattern.endswith(":*"):
        return pattern[:-2] == MERGE_TARGET
    # wildcard-free specifier longer than the bare target: merge-specific ARGS are fine.
    # But only ARGS - a rule that CHAINS a second command (`gh pr merge 5 && echo done`) is
    # not "merge and nothing beyond merge's own args", so it must not take this exemption and
    # be reported merge-scoped. Pre-existing hole, upstream of the compound-reach fix below:
    # the exemption ran first, so such a rule short-circuited to "not a shadow" before any
    # compound analysis could see it.
    #
    # QUOTE-AWARE, because a RAW separator scan is wrong in the expensive direction here:
    # `gh pr merge --body 'a && b'` carries `&&` inside a QUOTED ARGUMENT, which is one
    # command, not a chain. Treating it as chained rejected the exemption and then reported a
    # genuine merge-scoped rule as a SHADOW - a false positive on the sanctioned form.
    if "*" not in pattern:
        if len(_shell_clauses(pattern)) > 1:
            return False
        return pattern.startswith(MERGE_TARGET + " ")
    # any other wildcard form (plain-glob, infix, leading) - not merge-scoped
    return False


def _merge_rule_shadows(pattern):
    """Does this Bash allow PATTERN shadow the merge gate?

    A pattern shadows iff:
      (a) its language INTERSECTS the merge family (it can grant some merge invocation), AND
      (b) its language is NOT a SUBSET of the merge family (it grants more than merge).

    Condition (b) is the new reconciliation: a merge-SCOPED rule (one that grants merge and
    nothing beyond merge's own args) is NO LONGER a shadow. Rationale: the floor deny
    outranks it while the orchestrate marker is active (bot still cannot merge), and in a
    solo/no-marker session it is the human's own /merge-pr working as intended. Broader
    rules - `gh pr *`, `gh pr:*`, `gh *`, plain-glob prefixes, etc. - still shadow because
    they over-grant every other subcommand and are the always-allow footgun.

    Intersection test (sound, both directions):
      - the rule's regex matches the bare target, or the target with one trailing arg
        (catches every prefix/boundary/glob rule that grants merge-with-args), AND
      - the family regex matches the rule's literal stem (globs emptied) - catches a
        rule LONGER than the target, e.g. `gh pr merge --squash` (more specific merge
        invocation that the family still covers)."""
    if _is_merge_scoped(pattern):
        return False
    rule_re = re.compile("^" + _rule_to_regex(pattern) + "$", re.DOTALL)
    if rule_re.match(MERGE_TARGET) or rule_re.match(MERGE_TARGET + " x"):
        return True
    # COMPOUND REACH (#369). The two tests above anchor the rule's regex against the merge
    # command ALONE, so a rule that reaches merge through a COMPOUND PREFIX escaped both:
    # `cd <path> && *` cannot match the string "gh pr merge", yet the glob it defines grants
    # exactly that command. The scan then reported SAFE and doctor printed its PASS line over
    # a cascade that re-granted merge - a false all-clear on a HARD-FAIL check, which is worse
    # than no check because the PASS is what a reviewer cites when waving the rule through.
    # (Measured: a TL proposed `Bash(cd /Users/jesse/Developer/stillwater-* && *)`, its own
    # "does NOT grant" note claimed the merge gate was untouched, and the matcher agreed.)
    #
    # A shell command line runs MANY commands - separated by && || ; | and newlines - and a
    # grant covers EVERY clause, not just the first. So ask the question the allow-list
    # actually answers: does this rule's language admit ANY command line containing a merge
    # clause? Probe with representative separators rather than parsing shell grammar (this is
    # a guardrail, not a sandbox - the threat model is an honest operator on the obvious path).
    # THE PROBE MUST NOT OVER-REACH, and the naive form does. Probing whether the rule matches
    # "<anything><sep>gh pr merge" flags `Bash(x *)` as a shadow: its trailing `*` swallows
    # " && gh pr merge" and the string matches - but that rule grants the command `x`, not a
    # route to merge. That false positive broke 16 unrelated harness assertions whose fixture
    # allows exactly `Bash(x *)`, and it is the same over-reach this fix exists to correct,
    # pointed the other way. So the probe fires ONLY for a rule that itself contains a shell
    # SEPARATOR - i.e. one whose author wrote a compound grant - and never for a plain
    # trailing-glob rule, where the glob is an argument wildcard rather than a command chain.
    clauses = _shell_clauses(pattern)
    if len(clauses) > 1:
        # INSPECT EVERY CLAUSE, not just the head. A grant covers each command in the chain,
        # so a merge anywhere in it is a merge grant. Round 1 of this fix examined only
        # `split(sep)[0]`, which missed `cd /tmp && echo ready && *` entirely (CR caught it).
        for idx, clause in enumerate(clauses):
            # (a) the clause IS a merge invocation, literally or by glob.
            if _MERGE_FAMILY_RE.match(clause.replace("*", "").strip()):
                return True
            # (b) the clause is a bare glob (or glob-tailed) that can expand to one. Only a
            # clause whose OWN text is a wildcard counts: `x *` in isolation grants the
            # command `x`, not merge - the over-reach that broke 16 assertions in round 1.
            if clause == "*" or clause.endswith(" *"):
                clause_re = re.compile("^" + _rule_to_regex(clause) + "$", re.DOTALL)
                if clause_re.match(MERGE_TARGET) or clause_re.match(MERGE_TARGET + " --squash"):
                    return True
            # (c) a NON-leading clause reached through the rule's own prefix: rebuild the
            # command line the rule grants, with merge substituted at this position.
            if idx > 0:
                probe = " && ".join(clauses[:idx] + [MERGE_TARGET])
                if rule_re.match(probe) or rule_re.match(probe + " --squash"):
                    return True
    # Reverse direction: is the rule itself a (more specific) merge invocation? Empty the
    # globs to get a concrete command the rule grants, and test family membership.
    rule_stem = pattern.replace("*", "")
    return bool(_MERGE_FAMILY_RE.match(rule_stem))


def _cascade_files():
    """The settings files to scan, in cascade order. An ORCHESTRATE_SETTINGS_FILES env
    override (colon-separated paths) replaces the default cascade so the harness can point
    at temp fixtures. The default cascade is: user settings (+ .local) then project
    settings (+ .local); the project root is ORCHESTRATE_PROJECT_DIR, else the git toplevel
    of CWD, else project files are skipped."""
    override = os.environ.get("ORCHESTRATE_SETTINGS_FILES")
    if override is not None:
        return [p for p in override.split(":") if p]
    files = [os.path.join(HOME, ".claude", "settings.json"),
             os.path.join(HOME, ".claude", "settings.local.json")]
    project = os.environ.get("ORCHESTRATE_PROJECT_DIR")
    if not project:
        try:
            r = subprocess.run(["git", "rev-parse", "--show-toplevel"],
                               capture_output=True, text=True, timeout=15)
            project = r.stdout.strip() if r.returncode == 0 else None
        except (OSError, subprocess.SubprocessError):
            project = None
    if project:
        files.append(os.path.join(project, ".claude", "settings.json"))
        files.append(os.path.join(project, ".claude", "settings.local.json"))
    return files


def _scan_merge_gate_shadows():
    """Scan the settings cascade for allow-rules that shadow the merge gate.
    Returns (shadows, errors):
      shadows = list of (file, rule_string) where a Bash allow-rule grants the squash-merge.
      errors  = list of (file, message) for files that exist but are unparseable.
    Missing files are skipped silently; an absent/non-list `permissions.allow` is no rules."""
    shadows, errors = [], []
    for path in _cascade_files():
        if not os.path.exists(path):
            continue
        # Fault isolation: any problem with ONE file is recorded and the scan continues to
        # the remaining files. A miss here = a shadow in a later file is silently hidden and
        # the merge gate is defeated, so a single odd file must never abort the cascade scan.
        try:
            try:
                with open(path) as f:
                    data = json.load(f)
            except OSError as e:
                errors.append((path, f"unreadable: {e}"))
                continue
            except json.JSONDecodeError as e:
                errors.append((path, f"unparseable JSON: {e}"))
                continue
            # A non-object top level (e.g. a JSON array) or a non-dict `permissions`
            # (e.g. null) grants no rules -- it is NOT an error and must NOT crash.
            if not isinstance(data, dict):
                continue
            perms = data.get("permissions")
            if not isinstance(perms, dict):
                continue
            allow = perms.get("allow")
            if not isinstance(allow, list):
                continue
            for rule in allow:
                if not isinstance(rule, str):
                    continue
                m = re.fullmatch(r"Bash\((.*)\)", rule)
                if not m:
                    continue  # non-Bash rules (Read/Write/Edit) cannot grant a Bash command
                if _merge_rule_shadows(m.group(1)):
                    shadows.append((path, rule))
        except Exception as e:  # noqa: BLE001 - last-resort guard so one odd file never aborts the cascade
            errors.append((path, f"scan error: {e}"))
            continue
    return shadows, errors


def check_merge_gate_shadows():
    """Doctor check: a single allow-rule anywhere in the cascade that matches the
    squash-merge command silently re-grants merge and DEFEATS the human-in-the-loop gate.
    Treat any shadow (or an unparseable cascade file) as a HARD doctor failure."""
    shadows, errors = _scan_merge_gate_shadows()
    if not shadows and not errors:
        return _emit(PASS, f"no settings-cascade rule shadows the {MERGE_TARGET!r} gate")
    if errors:
        for path, msg in errors:
            _emit(FAIL, f"settings file in cascade could not be scanned: {path} ({msg})")
    if shadows:
        _emit(FAIL, f"{len(shadows)} allow-rule(s) SHADOW the {MERGE_TARGET!r} gate "
                    "(any one silently re-grants merge via a BROADER grant - remove/narrow them):")
        for path, rule in shadows:
            print(f"         {rule}   in {path}")
        _GH_PR = MERGE_TARGET.rsplit(" ", 1)[0]
        print(f"         Fix: narrow each to the non-merge subcommands (e.g. {_GH_PR} "
              "view/diff/checks/create/list), never a blanket prefix that covers 'merge'.")
        print(f"         Note: an explicit merge-only entry (Bash({MERGE_TARGET}), "
              f"Bash({MERGE_TARGET} *), or Bash({MERGE_TARGET}:*)) is the SANCTIONED form "
              "and is NOT a shadow -- the floor deny backstops it in a marker session.")
    return FAIL


# #327 defect 2: a user-owned PreToolUse hook command that reads its payload ONLY from a
# $TOOL_INPUT env var never fires, because Claude Code delivers the PreToolUse payload as
# JSON on STDIN -- $TOOL_INPUT is unset, so a jq/grep over it always sees an empty string and
# the hook silently checks nothing (a secrets-file Write/Edit block is the motivating case).
_TOOL_INPUT_RE = re.compile(r"\$\{?TOOL_INPUT\}?")

# fix round 1, H1/H2: the ORIGINAL heuristic here matched a bare `cat`/`read`/`<<<`/heredoc
# token ANYWHERE in the command, unconditionally -- so a hook that is genuinely stdin-blind
# but also `cat`s or `read`s an UNRELATED file elsewhere (an ignore-list, a log path) was
# misread as reading stdin (false negative, #327 fix-round H1), and a jq loop that returned
# True on the FIRST non-excluded `jq` call let an earlier, harmless file-fed `jq` call
# short-circuit past the real broken call later in the same command. Conversely, the token
# vocabulary was too NARROW: a hook reading real stdin via a non-jq/cat/read idiom (Python's
# `sys.stdin`, Node's `process.stdin`, ...) with `$TOOL_INPUT` as a documented fallback was
# wrongly flagged as stdin-blind (false positive, H2), contradicting this file's own stated
# asymmetry (favor NOT warning over ever warning on a hook that genuinely reads stdin).
#
# The rewrite below keeps that same asymmetry but makes each signal CONTEXTUAL instead of a
# blind substring hit:
#   - `/dev/stdin` anywhere is still unambiguous.
#   - a bare `cat`/`cat -` (no trailing token, or `-`) reads stdin; `cat <file>` does not (H1).
#   - a bare `read` (no `<file` redirect later in the same clause) reads stdin; `read ... <
#     file` does not (H1).
#   - `<<<`/heredoc counts as reading stdin UNLESS the fed content is itself just
#     `$TOOL_INPUT`/`${TOOL_INPUT}` -- mirrors the existing pipe-from-$TOOL_INPUT exclusion
#     onto these two other redirection forms (H1).
#   - a `jq` call counts as reading stdin only when it has NO trailing file argument (or an
#     explicit `-`/`/dev/stdin`) AND is not fed via a pipe/herestring/heredoc that is itself
#     just `$TOOL_INPUT`; a file-fed `jq` call no longer short-circuits the loop -- scanning
#     continues to the remaining `jq` calls in the command (H1).
#   - NEW: a `$TOOL_INPUT` reference that sits in a structurally FALLBACK position -- the
#     losing side of `||`, the default of a `${VAR:-...}` expansion, or the `else` branch of
#     an `if`/`else` -- is treated as evidence of the documented legacy-fallback shape even
#     when the PRIMARY branch's stdin mechanism is not in the token vocabulary above (H2).
#     This is deliberately STRUCTURAL rather than another token to memorize: it lets a hook
#     read stdin via ANY language/mechanism on its primary path without teaching this
#     heuristic every language's stdin idiom, and it keeps the same "favor not warning"
#     doubt direction the rest of this heuristic documents.
#
# None of this is a real shell parser (still line/regex based, still conservative-by-design);
# it is scoped to the specific false-negative/false-positive SHAPES reproduced in the #327
# fix-round-1 review, not a general-purpose stdin-detector.
_CAT_RE = re.compile(r"(?<![\w.-])cat(?![\w-])")
_READ_RE = re.compile(r"(?<![\w.-])read(?![\w-])")
_HERESTRING_RE = re.compile(r"<<<")
_HEREDOC_RE = re.compile(r"<<-?\s*(['\"]?)(\w+)\1")
_JQ_RE = re.compile(r"\bjq\b")
_CLAUSE_TERM_RE = re.compile(r"[;&`)\n]")

# Structural "this $TOOL_INPUT reference is a documented fallback, not the primary path"
# patterns (H2): the losing side of `||`, the default value of a `${VAR:-...}` expansion, or
# the `else` branch of an `if`/`else`. re.S so a heredoc-shaped or multi-line command still
# matches across newlines.
_FALLBACK_PATTERNS = (
    re.compile(r"\$\{[A-Za-z_][A-Za-z0-9_]*:-[^}]*\$\{?TOOL_INPUT\}?", re.S),
    re.compile(r"\|\|[^;\n]*\$\{?TOOL_INPUT\}?", re.S),
    re.compile(r"\belse\b(?:(?!\bfi\b).)*\$\{?TOOL_INPUT\}?", re.S),
)


def _tool_input_is_fallback(command):
    """True if EVERY $TOOL_INPUT reference in `command` sits in a structurally-fallback
    position (see _FALLBACK_PATTERNS above) -- i.e. the command's PRIMARY path is something
    else, and $TOOL_INPUT is only the documented legacy fallback the corrected template
    recommends. One fallback-shaped reference must not excuse a separate DIRECT one (PR #484
    review): a reference is covered only when its position lies inside a fallback match."""
    refs = [m.start() for m in _TOOL_INPUT_RE.finditer(command)]
    if not refs:
        return False
    spans = [(m.start(), m.end()) for p in _FALLBACK_PATTERNS for m in p.finditer(command)]
    return all(any(s <= r < e for s, e in spans) for r in refs)


def _next_token(command, pos):
    """The next token starting at `pos`, or '' when a shell clause terminator (`;`, `|`, `&`,
    a backtick, `)`, or a newline) or the end of the command comes first. QUOTE-AWARE: a token
    starting with `"`/`'` runs to its MATCHING closing quote (so `"$TOOL_INPUT");` yields the
    quoted token `"$TOOL_INPUT"`, not the whole unbroken run up to the next whitespace, which
    would swallow the trailing `);` and defeat the exact-match check in _tool_input_fed).
    Otherwise a token is a plain whitespace-delimited run. A tokenizing approximation, not a
    real shell parser -- good enough to tell `cat` (no argument) from `cat <file>`."""
    s = command[pos:].lstrip(" \t")
    if not s or _CLAUSE_TERM_RE.match(s):
        return ""
    if s[0] in "\"'":
        end = s.find(s[0], 1)
        return s if end == -1 else s[:end + 1]
    m = re.match(r"\S+", s)
    return m.group(0) if m else ""


def _ends_with_tool_input(text):
    """True if `text`, ignoring trailing whitespace and ONE trailing quote character, ends in
    a literal $TOOL_INPUT / ${TOOL_INPUT} reference -- i.e. `text` is (or ends in) exactly the
    never-set legacy env var, not something that merely mentions it in passing."""
    t = text.rstrip()
    if t and t[-1] in "\"'":
        t = t[:-1]
    return t.endswith("$TOOL_INPUT") or t.endswith("${TOOL_INPUT}")


def _tool_input_fed(text):
    """True if `text`, once outer quotes are stripped, is EXACTLY a $TOOL_INPUT/${TOOL_INPUT}
    reference -- the shape a herestring/heredoc feeds when it hands the (never-set) legacy env
    var to a command rather than the hook's real stdin."""
    t = text.strip()
    if len(t) >= 2 and t[0] == t[-1] and t[0] in "\"'":
        t = t[1:-1]
    return bool(re.fullmatch(r"\$\{?TOOL_INPUT\}?", t.strip()))


def _reads_stdin(command):
    """True if `command` shows CONTEXTUAL evidence of reading the hook's real stdin (see the
    heuristic block above)."""
    if not command:
        return False
    if "/dev/stdin" in command:
        return True
    for m in _CAT_RE.finditer(command):
        if _next_token(command, m.end()) in ("", "-", "/dev/stdin"):
            return True
    for m in _READ_RE.finditer(command):
        j = m.end()
        redirected = False
        while j < len(command) and not _CLAUSE_TERM_RE.match(command[j]):
            if command[j] == "<" and command[j:j + 2] != "<<":
                redirected = True
                break
            j += 1
        if not redirected:
            return True
    # A herestring/heredoc REPLACES the command's stdin with its own text, so it is evidence
    # of reading the payload only when that text is a variable EXPANSION (e.g. `<<< "$INPUT"`
    # after `INPUT=$(cat ...)`) other than $TOOL_INPUT. A LITERAL constant (`<<< '{}'`, a
    # quoted-delimiter heredoc) never carries the payload (PR #484 review).
    for m in _HERESTRING_RE.finditer(command):
        tok = _next_token(command, m.end())
        if "$" in tok and not tok.startswith("'") and not _tool_input_fed(tok):
            return True
    for m in _HEREDOC_RE.finditer(command):
        delim = m.group(2)
        nl = command.find("\n", m.end())
        if nl == -1:
            return True  # unterminated/one-line heredoc marker: ambiguous, favor not-warning
        body_start = nl + 1
        end_m = re.search(r"(?m)^\t*" + re.escape(delim) + r"\s*$", command[body_start:])
        if not end_m:
            return True  # no closing delimiter found: ambiguous, favor not-warning
        body = command[body_start:body_start + end_m.start()]
        if not m.group(1) and "$" in body and not _tool_input_fed(body):
            return True
    for m in _JQ_RE.finditer(command):
        prefix = command[:m.start()].rstrip()
        if prefix.endswith("|") and not prefix.endswith("||"):
            left = prefix[:-1].rstrip()
            sep = max(left.rfind(c) for c in (";", "&", "`", "("))
            clause = left[sep + 1:] if sep >= 0 else left
            if _ends_with_tool_input(clause):
                continue  # this jq call is fed from $TOOL_INPUT via a pipe, not real stdin
            return True
        tail = command[m.end():]
        term = _CLAUSE_TERM_RE.search(tail)
        clause_tail = tail[:term.start()] if term else tail
        if "<<" in clause_tail:
            continue  # fed via a herestring/heredoc already judged by the loops above
        try:
            tokens = shlex.split(clause_tail)
        except ValueError:
            tokens = clause_tail.split()
        saw_filter, file_arg = False, None
        for t in tokens:
            if t.startswith("-"):
                continue
            if not saw_filter:
                saw_filter = True
                continue
            file_arg = t
            break
        if file_arg is None or file_arg in ("-", "/dev/stdin"):
            return True
        # else: this jq call reads a FILE argument, not stdin -- keep scanning other jq calls.
    return False


def _pretooluse_hook_commands(data):
    """Yield (matcher, command) for every PreToolUse hook command string in a parsed
    settings dict, tolerating the null-coercion shapes the other cascade walkers already
    guard against. `matcher` is the block's tool matcher (e.g. 'Write'), or '<any>' when
    the block carries none. Any unexpected shape (a non-dict block or hook, a non-list
    container) is SKIPPED, never raised: this check is WARN-only and must not crash doctor
    on a malformed-but-valid-JSON settings file (PR #484 review)."""
    hooks = data.get("hooks") if isinstance(data, dict) else None
    blocks = hooks.get("PreToolUse") if isinstance(hooks, dict) else None
    if not isinstance(blocks, list):
        return
    for block in blocks:
        if not isinstance(block, dict):
            continue
        matcher = block.get("matcher")
        matcher = matcher if isinstance(matcher, str) and matcher else "<any>"
        entries = block.get("hooks")
        if not isinstance(entries, list):
            continue
        for h in entries:
            cmd = h.get("command") if isinstance(h, dict) else None
            if isinstance(cmd, str):
                yield matcher, cmd


def check_toolinput_only_hooks():
    """Doctor WARN check (#327 defect 2). Scans every PreToolUse hook command in the
    settings cascade (_cascade_files, same reader check_merge_gate_shadows uses) for a
    command that reads $TOOL_INPUT / ${TOOL_INPUT} but shows no evidence of reading stdin
    (_reads_stdin) AND whose $TOOL_INPUT reference is not itself a structurally-documented
    fallback (_tool_input_is_fallback, fix-round-1 H2). Settings are the user's to own: this
    NEVER edits settings.json and NEVER hard-fails doctor, only WARNs and points at the
    corrected template. An unreadable/unparseable cascade file is reported the same way
    check_merge_gate_shadows reports it, demoted here to WARN (never FAIL) since this check's
    own contract is WARN-only."""
    hits, errors = [], []
    for path in _cascade_files():
        if not os.path.exists(path):
            continue
        try:
            with open(path) as f:
                data = json.load(f)
        except OSError as e:
            errors.append((path, f"unreadable: {e}"))
            continue
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            errors.append((path, f"unparseable JSON: {e}"))
            continue
        if not isinstance(data, dict):
            continue
        for matcher, cmd in _pretooluse_hook_commands(data):
            if (_TOOL_INPUT_RE.search(cmd) and not _reads_stdin(cmd)
                    and not _tool_input_is_fallback(cmd)):
                hits.append((path, matcher, cmd))
    for path, msg in errors:
        _emit(WARN, f"settings file in cascade could not be scanned: {path} ({msg})")
    for path, matcher, cmd in hits:
        _emit(WARN, f"PreToolUse[{matcher}] hook in {path} reads only $TOOL_INPUT and never "
                    "stdin, so it never fires (Claude Code delivers the PreToolUse payload as "
                    f"JSON on stdin, not $TOOL_INPUT). Command: {cmd}")
    if hits:
        print("         Fix: read the JSON payload from stdin first, keeping $TOOL_INPUT only "
              "as a legacy fallback. See the corrected template in "
              "skills/orchestrate/templates/required-permissions.md.")
    if not hits and not errors:
        return _emit(PASS, "no PreToolUse hook reads only $TOOL_INPUT (stdin-blind)")
    return WARN


# The non-merge `gh pr` subcommands a narrowed blanket is replaced WITH. `merge` is
# DELIBERATELY OMITTED here because the explicit merge-scoped entry (`Bash(gh pr merge *)`)
# comes via a SEPARATE path: _missing_allow_entries parses it from required-permissions.md
# and configure adds it alongside the other missing allow-list entries (not via this narrow
# path). The `gh pr merge` CLI is gated by the FLOOR (marker-gated hard-deny, #105). The
# entry FORMS mirror required-permissions.md exactly: `Bash(gh pr <sub> *)`. The `gh pr`
# stem is assembled from MERGE_TARGET so this source line carries no trigger string for
# the live PreToolUse Bash hook. Keep this list in lockstep with required-permissions.md.
_GH_PR_STEM = MERGE_TARGET.rsplit(" ", 1)[0]  # "gh pr" (no 'merge'), built off MERGE_TARGET
_NON_MERGE_GH_PR_SUBCOMMANDS = ("view", "diff", "checks", "create", "list",
                                "status", "edit", "ready", "comment")
_NARROWED_GH_PR_ENTRIES = [f"Bash({_GH_PR_STEM} {sub} *)" for sub in _NON_MERGE_GH_PR_SUBCOMMANDS]

# The exact blanket specifiers (inner part of `Bash(<spec>)`) that scope the WHOLE `gh pr`
# space and are therefore safe to narrow to the enumerated non-merge subcommands without
# changing scope outside `gh pr`. A broader shadow (`gh *`, `gh:*`, `*`, or anything else)
# is NOT auto-narrowed - narrowing whole-`gh` to `gh pr` would silently drop unrelated
# scope, so configure SURFACES those for explicit human resolution instead.
_NARROWABLE_GH_PR_SPECS = frozenset({_GH_PR_STEM + " *", _GH_PR_STEM + ":*"})


def _shadow_is_narrowable(rule):
    """Is this `Bash(...)` shadow rule a blanket scoped exactly to the `gh pr` space
    (`Bash(gh pr *)` / `Bash(gh pr:*)`) that we may safely narrow to the enumerated
    non-merge subcommands? Any other shadow (broader `gh *`/`gh:*`/`*`, an exact merge
    rule, a glob) is NOT narrowable and must be surfaced for human resolution."""
    m = re.fullmatch(r"Bash\((.*)\)", rule)
    return bool(m) and m.group(1) in _NARROWABLE_GH_PR_SPECS


def _narrow_allow_list(allow):
    """Return a NEW allow-list with every narrowable `gh pr` blanket replaced by the
    enumerated non-merge subcommands (merge omitted), preserving the order of the
    untouched rules and de-duplicating the added entries. Returns (new_allow, changed):
    `changed` is False when nothing was narrowable (so the caller writes nothing)."""
    out, changed = [], False
    # Filter to strings before hashing into a set: a settings file may carry a non-string
    # (e.g. a dict) in permissions.allow, and set() over it raises TypeError: unhashable type.
    # Mirrors the downstream isinstance(rule, str) gate so configure safe-skips, never crashes.
    existing = {r for r in allow if isinstance(r, str)}
    added = set()
    for rule in allow:
        if isinstance(rule, str) and _shadow_is_narrowable(rule):
            changed = True
            for entry in _NARROWED_GH_PR_ENTRIES:
                # add each enumerated subcommand once, skipping any already present
                if entry not in existing and entry not in added:
                    out.append(entry); added.add(entry)
            continue  # drop the blanket itself
        out.append(rule)
    return out, changed


# Well-formed Slack channel-id format: a leading uppercase letter + 5+ uppercase
# alphanumeric chars (min 6 total). The leading-letter requirement excludes
# all-digit strings while covering all known prefixes (C, G, D, W). See
# skills/orchestrate/design/DESIGN-maintainer-channel.md (doctor check, F3-B-4).
SLACK_CHANNEL_RE = re.compile(r"[A-Z][A-Z0-9]{5,}")


def check_slack_channel():
    """Doctor check (WARN-level, optional): the maintainer Slack channel is
    optional and FORMAT-only. The stdlib doctor subprocess cannot reach MCP
    tools, so reachability is OUT of scope (validated at runtime by the lead's
    first slack_send_message; degrades per D4). This NEVER returns FAIL - the
    channel is optional and must not block doctor/up. See
    skills/orchestrate/design/DESIGN-maintainer-channel.md (check_slack_channel, F1-3 / F2-C-3)."""
    channel = os.environ.get("ORCHESTRATE_SLACK_CHANNEL", "")
    if not channel:
        return _emit(WARN, "ORCHESTRATE_SLACK_CHANNEL not set (channel optional; terminal-only mode)")
    if not SLACK_CHANNEL_RE.fullmatch(channel):
        return _emit(WARN, f"ORCHESTRATE_SLACK_CHANNEL={channel!r} is not a well-formed Slack channel id "
                           "(expected [A-Z][A-Z0-9]{5,}); terminal-only mode")
    return _emit(PASS, f"ORCHESTRATE_SLACK_CHANNEL={channel} is a well-formed Slack channel id")


def check_slack_bot_user_id():
    """Doctor check (WARN-level, optional): the Slack SERVICE-IDENTITY bot user_id (#89).
    When set, the lead's self-echo keys on author==<bot user_id> (F6-C-3, robust) instead
    of the text sentinel. Optional + FORMAT-only (a Slack user id shares the channel id
    shape [A-Z][A-Z0-9]{5,}); NEVER FAIL - unset is fine (text-sentinel fallback, F6-C-2).
    Reachability/identity is validated at runtime by a rendered read-back, not here."""
    bot = os.environ.get("ORCHESTRATE_SLACK_BOT_USER_ID", "")
    if not bot:
        return _emit(WARN, "ORCHESTRATE_SLACK_BOT_USER_ID not set (optional; self-echo uses the text sentinel)")
    if not SLACK_CHANNEL_RE.fullmatch(bot):
        return _emit(WARN, f"ORCHESTRATE_SLACK_BOT_USER_ID={bot!r} is not a well-formed Slack user id "
                           "(expected [A-Z][A-Z0-9]{5,}); self-echo falls back to the text sentinel")
    return _emit(PASS, f"ORCHESTRATE_SLACK_BOT_USER_ID={bot} is a well-formed Slack user id")


def _load_bundled(name):
    """Path-load a bundled script as a throwaway module, to reuse ONE definition instead of
    copying it. Runs no `main()` (the module is not `__main__`), writes NO bytecode beside the
    source, is never entered into sys.modules, and leaves sys.path as it found it (gate-runner.py
    inserts its own directory at import). Raises whatever the load raises - SystemExit included
    (gate-runner's Python 3.11 guard) - for the caller to turn into a WARN."""
    import importlib.util
    path = os.path.join(BUNDLED_SCRIPTS_DIR, name)
    stem = re.sub(r"[^A-Za-z0-9]", "_", os.path.splitext(name)[0])
    spec = importlib.util.spec_from_file_location(f"_orchestrate_doctor_{stem}", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    mod = importlib.util.module_from_spec(spec)
    saved_path, saved_flag = list(sys.path), sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.path[:], sys.dont_write_bytecode = saved_path, saved_flag
    return mod


def _pool_incapable(scripts_dir):
    """Why the gate-runner.py in `scripts_dir` is not pool-capable -> a list of the parts that
    failed (empty: capable), or None when there is no runner there at all (nothing to run).
    A TEXT check of the copy itself; nothing is executed."""
    runner = os.path.join(scripts_dir, "gate-runner.py")
    if not os.path.lexists(runner):
        return None
    parts = []
    try:
        with open(runner, encoding="utf-8", errors="replace") as f:
            text = f.read()
        if not POOL_IMPORT_RE.search(text):
            parts.append("its gate-runner.py has no `import gate_pool` statement, so it "
                         "predates the pool and gates UNPOOLED")
        if not POOL_WATCHDOG_RE.search(text):
            parts.append("its gate-runner.py has no `POOL_WATCHDOG = 1` line, so it has no "
                         "orphan watchdog: a SIGKILLed gate there frees its slots while its "
                         "steps keep running")
    except OSError as e:
        parts.append(f"its gate-runner.py is unreadable ({e.strerror})")
    if not os.path.isfile(os.path.join(scripts_dir, "gate_pool.py")):
        parts.append("no gate_pool.py beside it, so a pool-aware runner there exits 2")
    return parts


def _plugin_runner_dirs():
    """The plugin copies doctor can see -> (installed, others, error). `installed`: the scripts/
    dir of each `installPath` of an `orchestrate@*` entry in installed_plugins.json. `others`:
    the scripts/ dirs of every OTHER cached version beside those (a session started before the
    last plugin update still resolves its old one). A missing file is no plugin install (a
    `--plugin-dir` dev setup): two empty lists. Anything else unreadable is `error`."""
    path = os.path.join(PLUGINS_DIR, "installed_plugins.json")
    try:
        with open(path, encoding="utf-8") as f:
            plugins = json.load(f)["plugins"]
        roots = [e["installPath"] for key, entries in plugins.items()
                 if key.startswith("orchestrate@") for e in entries]
        if not all(isinstance(r, str) and r and "\0" not in r for r in roots):
            raise ValueError("an installPath is not a path")
    except FileNotFoundError:
        return [], [], None
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError) as e:
        return [], [], f"{path}: {type(e).__name__}: {e}"
    others = []
    for parent in sorted({os.path.dirname(os.path.normpath(r)) for r in roots}):
        try:
            names = sorted(os.listdir(parent))
        except OSError:
            continue
        others += [os.path.join(parent, n, "scripts") for n in names
                   if os.path.join(parent, n) not in [os.path.normpath(r) for r in roots]]
    return [os.path.join(os.path.normpath(r), "scripts") for r in roots], others, None


def check_gate_pool():
    """Doctor check for the machine-wide gate pool (#539). WARN-only - it NEVER returns FAIL - and
    READ-ONLY: it reads the pool root, its config and waiters/, takes and drops trial locks on
    tickets (and, when admit.lock already exists, takes that with a bounded ~2 s non-blocking
    retry, skipping the ticket check with one WARN if it stays held), and creates or writes
    nothing there or anywhere else. One WARN per condition (the
    design's list, DESIGN-gate-pool.md sections 3, 4 and 8); with a budget configured and nothing
    wrong, one PASS line. No pool directory at all is the common case and is one quiet PASS line.

    The config verdict comes from the bundled gate-runner.py's own `_pool_config()`, path-loaded,
    so doctor and the runner can never disagree about what a config means."""
    home = GATEQ_HOME
    if not os.path.lexists(home):
        return _emit(PASS, "gate pool not configured (no pool directory; gates run unpooled)")
    warned = []

    def warn(msg):
        warned.append(_emit(WARN, "gate pool: " + msg))
    try:
        st = os.stat(home)
        if st.st_uid != os.geteuid() or st.st_mode & 0o077:
            fix = (f"`chown` it to your user and `chmod 700 {home}`" if st.st_uid != os.geteuid()
                   else f"`chmod 700 {home}`")
            warn(f"pool root {home} must be owned by you with mode 0700 (it is mode "
                 f"{st.st_mode & 0o7777:04o}, owner uid {st.st_uid}); with a budget configured "
                 f"every gate exits 2 - {fix}")
    except OSError as e:
        warn(f"pool root {home} cannot be read ({e.strerror})")
    try:
        state, info = _load_bundled("gate-runner.py")._pool_config()
        pool_mod = _load_bundled("gate_pool.py")
        protocol = info["protocol"] if state == "on" else pool_mod.POOL_PROTOCOL
        dead = pool_mod.dead_foreign_tickets(home, protocol)
    except (Exception, SystemExit) as e:
        warn(f"could not be checked: loading the bundled gate-runner.py / gate_pool.py from "
             f"{BUNDLED_SCRIPTS_DIR} failed ({type(e).__name__}: {e})")
        return WARN
    config = os.path.join(home, "config.toml")
    if state == "error":
        warn(f"config error, every gate exits 2 until it is fixed - {info}")
    else:
        if state == "on" and info["protocol"] != pool_mod.POOL_PROTOCOL:
            warn(f"{config} sets protocol {info['protocol']} but the bundled gate_pool.py is "
                 f"protocol {pool_mod.POOL_PROTOCOL}: every gate exits 2 until they match - "
                 "update the plugin and run `orchestrate-setup.py configure --apply`, or "
                 "correct the config")
        if info == "pool-table-without-budget":
            warn(f"{config} has a [pool] table with no `budget`, so the pool is OFF - add "
                 "`budget = N` or remove the table")
        try:
            with open(config, encoding="utf-8", errors="replace") as f:
                text_on = bool(POOL_BUDGET_LINE_RE.search(f.read()))
        except OSError:
            text_on = False
        if text_on and state != "on":
            warn(f"{config} has a line that reads as `budget =` but the TOML parse finds no "
                 "[pool].budget: the commands' text match treats the pool as ON while "
                 "gate-runner runs it OFF - remove or move that line")
        elif state == "on" and not text_on:
            warn(f"{config} sets [pool].budget in a form the commands' text match cannot see: "
                 "gate-runner runs the pool ON while the commands treat it as OFF - write it "
                 "as a plain `budget = N` line under [pool]")
    if dead is None:
        warn("the dead-ticket check was skipped because admit.lock is held (a gate may be "
             "scheduling, or one is stuck); re-run doctor")
    for ticket, side in (dead or []):
        warn(f"dead ticket of another pool protocol (or unreadable), lock free: {ticket}"
             + (f" (and its sidecar {side})" if side else "")
             + " - no gate will ever clear it; delete it by hand")
    copies = 0
    try:
        if state == "on":
            installed, others, err = _plugin_runner_dirs()
            if err:
                warn(f"plugin copies not checked - cannot read {err}")
            seen = set()
            for label, d in ([("deployed", SCRIPTS_DIR), ("bundled", BUNDLED_SCRIPTS_DIR)]
                             + [("installed plugin", d) for d in installed]):
                parts = None if os.path.realpath(d) in seen else _pool_incapable(d)
                seen.add(os.path.realpath(d))
                if parts is None:
                    continue
                copies += 1
                if parts:
                    warn(f"the {label} copy at {d} is not pool-capable: {'; '.join(parts)} - update "
                         "the plugin and run `orchestrate-setup.py configure --apply`")
            stale = [d for d in others if os.path.realpath(d) not in seen and _pool_incapable(d)]
            if stale:
                warn(f"{len(stale)} other cached plugin version(s) under "
                     f"{os.path.dirname(os.path.dirname(stale[0]))} are not pool-capable; a session "
                     "started before the last plugin update still resolves its old copy and gates "
                     "UNPOOLED until it is restarted")
    except Exception as e:
        warn(f"could not inspect gate-runner copies: {type(e).__name__}: {e}")
    if warned:
        return WARN
    if state == "on":
        if copies == 0:
            seen_copies = "no gate-runner copy was found to check"
        else:
            seen_copies = (f"the {copies} gate-runner cop{'y' if copies == 1 else 'ies'} doctor "
                           f"can see {'is' if copies == 1 else 'are'} pool-capable (the pool "
                           "import, the module beside it and the watchdog marker)")
        return _emit(PASS, f"gate pool: budget {info['budget']} configured (protocol "
                           f"{info['protocol']}); {seen_copies}")
    return _emit(PASS, f"gate pool: {home} exists, no budget configured (pool OFF)")


def cmd_doctor(args):
    settings = _load_settings()
    repo_status, _head = check_repo_main(getattr(args, "repo", None))
    results = [check_agent_teams(settings), check_tmux(settings),
               check_guard_wired(settings), check_guard_healthy(), check_guard_stale(),
               check_helpers_stale(), check_agents(), check_steer(settings), check_ctxmeter(settings),
               check_session_init_hook(settings),
               repo_status, check_allowlist(settings),
               check_merge_gate_shadows(), check_toolinput_only_hooks(),
               check_slack_channel(), check_slack_bot_user_id(), check_gate_pool()]
    hard_fail = any(s == FAIL for s in results)
    print()
    print("doctor: HARD-FAIL (fix the FAIL lines above before `up`)" if hard_fail else "doctor: ok (no hard fail)")
    return 1 if hard_fail else 0


def _check_stale_guard_at_up():
    """Emit a prominent, visually-distinct warning block to stderr when the deployed guard
    is STALE ('refresh') or uncomparable vs the bundled guard. Reuses _guard_deploy_action()
    so the comparison logic is NOT duplicated.

    Design choice: LOUD but NON-FATAL - `up` continues; exit code is unchanged.
    Alternatives considered:
      - Non-zero exit / abort: would block legitimate solo work when the deployed guard is
        merely stale (still functional) and the operator just hasn't run configure yet.
        Rejected: too aggressive for a runtime that fails OPEN by design.
      - Require --allow-stale-guard flag to acknowledge: adds friction without adding safety
        (the guard is still functional; the stale case is a post-update drift, not a security
        gap; the floor's OPEN-fail posture means a broken deployed guard is survivable).
        Rejected: over-engineering for a loud advisory.
    Chosen: loud-non-fatal - the operator sees the remedy and can decide to run configure
    before arming, but `up` is not bricked by a stale-but-functional guard."""
    action = _guard_deploy_action()
    if action not in ("refresh", "missing-source"):
        return  # guard is current (None) or simply not yet deployed (doctor already caught 'deploy')
    if action == "refresh":
        detail = f"deployed guard at {GUARD!r} differs from the bundled plugin guard"
    else:
        detail = f"cannot compare: bundled guard source not found at {BUNDLED_GUARD!r}"
    border = "=" * 70
    print(file=sys.stderr)
    print(border, file=sys.stderr)
    print("WARNING: STALE FLOOR GUARD", file=sys.stderr)
    print(f"  {detail}.", file=sys.stderr)
    print("  #312: if this session has NO $TMUX, `up` will ABORT at the armed self-test - a", file=sys.stderr)
    print("  PRE-#312 deployed guard keys the marker off $TMUX only, so it cannot see the", file=sys.stderr)
    print("  ccsid-keyed marker this script arms. That is a STALE GUARD, not a broken floor.", file=sys.stderr)
    print("  With $TMUX set the session still arms, but the deployed guard may be out of date.", file=sys.stderr)
    print("  REMEDY (in order):", file=sys.stderr)
    print("    1. Run:    orchestrate-setup.py configure --apply", file=sys.stderr)
    print("    2. Nothing else: the redeployed guard is live on the next Bash call. Restart open", file=sys.stderr)
    print("       sessions only if configure changed the hook wiring in settings.json.", file=sys.stderr)
    print("       Re-run `up` only if it ABORTED below (a re-run resets the team's stack.json).", file=sys.stderr)
    print(border, file=sys.stderr)
    print(file=sys.stderr)


def cmd_up(args):
    _validate_team(args.team)  # reject a path-unsafe team name before doing any work
    # Validate --slug early (before doctor) so a typo exits immediately with a clear error.
    slug_override = getattr(args, "slug", None)
    if slug_override is not None:
        if not re.match(r"^[^/]+/[^/]+$", slug_override):
            print(f"up: ABORT - --slug must be in owner/name form (e.g. owner/name), "
                  f"got: {slug_override!r}", file=sys.stderr)
            return 1
        print(f"up: using --slug override: {slug_override}")
    print("Pre-flight doctor:")
    rc = cmd_doctor(args)
    if rc != 0:
        print("\nup: ABORT - doctor reported a hard failure; fix it and re-run.", file=sys.stderr)
        return rc
    # Loud (non-fatal) warning when the deployed guard is stale vs the bundled plugin guard.
    # doctor already WARNs at check_guard_stale(); this adds a more prominent block with the
    # specific remedy so the operator cannot miss it at `up` time.
    _check_stale_guard_at_up()
    # #312 FAIL FAST, BEFORE scaffold_artifacts. tmux is NOT required to arm (the key falls
    # back to $CLAUDE_CODE_SESSION_ID), so this fires only when NEITHER identifier exists - a
    # session the floor could never gate. Checking here means such a session refuses WITHOUT
    # first littering the artifact dir (stack.json / profile.env / brief / planner seed) on a
    # pure refusal path. arm_marker's RuntimeError is still caught below as a backstop.
    if _session_key() is None:
        print(_NO_SESSION_KEY_ABORT, file=sys.stderr)
        return 1
    # Reuse HEAD from doctor's check_repo_main; add timeout + empty-tolerant fallback.
    _repo_status, head = check_repo_main(args.repo)
    if not head:
        head_result = subprocess.run(["git", "-C", args.repo, "rev-parse", "--short", "HEAD"],
                                     capture_output=True, text=True, timeout=15)
        head = head_result.stdout.strip() if head_result.returncode == 0 else "unknown"
    stack, triage, brief = scaffold_artifacts(args.team, args.repo, args.spacing,
                                              slug=slug_override)
    # F2(c): capture the stillwater profile config from the env now so allocate can read it
    # from the team dir for the rest of the session (no re-exporting the 3 paths each time).
    write_profile_env(os.path.join(ARTIFACTS, args.team))
    try:
        marker_path = arm_marker(args.team, args.repo, head)
    except OSError as e:
        # FLOOR_DIR unwritable or not a directory: abort cleanly (safe direction - not
        # armed) instead of a raw traceback.
        print(f"\nup: ABORT - cannot arm the floor marker under {FLOOR_DIR}: {e}", file=sys.stderr)
        return 1
    except RuntimeError as e:
        # #294 BACKSTOP. The fail-fast pre-check above catches the normal no-$TMUX case before
        # any scaffolding; this stays for the race where $TMUX vanishes between that check and
        # here. Previously this RuntimeError was UNCAUGHT (cmd_up handled only OSError) and `up`
        # died on a raw traceback. Fail toward NOT armed, with the same single explanation.
        print(f"{_NO_SESSION_KEY_ABORT}\n  (raised at arm time: {e})", file=sys.stderr)
        return 1
    # Treat an exception from the self-test (e.g. the guard binary vanished between
    # doctor and here) the same as a failed test: never leave a half-armed orphan marker.
    try:
        self_test_ok = armed_self_test()
    except (OSError, subprocess.SubprocessError):
        # OSError = guard binary vanished/unrunnable; SubprocessError (incl. TimeoutExpired)
        # = guard hung. Either way: never leave a half-armed orphan marker.
        self_test_ok = False
    if not self_test_ok:
        try:
            os.remove(marker_path)
        except OSError:
            pass
        # The scaffolded /tmp artifacts are intentionally LEFT here: they are inert without
        # a marker file, so they cannot trigger any floor action - and they are useful for
        # post-mortem debugging of why the self-test failed.
        _stale_hint = ""
        if not os.environ.get("TMUX"):
            # #312 UPGRADE PATH - the single most likely cause here, and the old message
            # misdiagnosed it as a defective floor. This script arms a ccsid-keyed marker when
            # $TMUX is absent; a PRE-#312 DEPLOYED guard keys off $TMUX only, so it cannot see
            # that marker and correctly declines to gate -> the self-test reads as fail-open.
            # The floor is not broken; the DEPLOYED COPY is stale. The hook runs the deployed
            # guard, not the repo's, and re-reads it on every call - so this needs a redeploy,
            # not a guard fix (a restart only if the hook WIRING changed).
            _stale_hint = (
                "\n  LIKELY CAUSE (#312): this session has no $TMUX, so the marker is keyed off "
                "$CLAUDE_CODE_SESSION_ID.\n  A PRE-#312 deployed guard keys off $TMUX ONLY and "
                "cannot see that marker - the floor is STALE, not failing open.\n  REMEDY: "
                "orchestrate-setup.py configure --apply   (redeploys the guard), then re-run "
                "`up`\n  (restart the session only if configure changed the hook wiring). "
                "Or relaunch inside tmux."
            )
        print("\nup: ABORT - armed self-test FAILED: with the marker armed the guard did not "
              "hard-deny ALL of: push-main, merge-by-API, and the gh pr merge CLI (all must exit 2). "
              "Marker REMOVED (fail-closed: no session is stood up)." + _stale_hint +
              "\n  If $TMUX IS set and this still fails, the floor is genuinely failing open - "
              "fix the guard before standing up a session.", file=sys.stderr)
        return 1
    print(f"\nup: SESSION ARMED."
          f"\n  marker:   {marker_path}"
          f"\n  team dir: {os.path.join(ARTIFACTS, args.team)}"
          f"\n  stack:    {stack}\n  triage:   {triage}\n  brief:    {brief}"
          f"\n  Merges are now HUMAN-ONLY via the ! prefix until `down`.")
    return 0


TEARDOWN_CHECKLIST = """down: marker removed (Tier-2 merge-gating OFF).
Team teardown is the lead's job (tool calls, not this script):
  1. SendMessage shutdown_request to EACH teammate ONCE - do NOT re-send; a re-send
     re-wakes an idle agent rather than killing it faster.
  2. WAIT for each "terminated" notice BEFORE removing that teammate's worktree -
     removing the cwd of a still-alive teammate wedges it on a dead working directory.
     The team is implicit: there is no TeamDelete step (Anthropic removed
     TeamCreate/TeamDelete); waiting for every "terminated" notice IS the teardown.
  3. THEN worktrees: LEAVE any that still have open PRs; clean the rest with
     `make remove-worktree`. (down WARNS above about any worktree with uncommitted work
     - commit before removing it.) An Agent-tool worker that never sends "terminated":
     dismiss it via FleetView or let it reap at session end - do not block teardown on it."""


def _gc_stale_tombstones():
    """Best-effort: remove markers in FLOOR_DIR older than TTL. Never fatal."""
    cutoff = time.time() - TTL_HOURS * 3600
    try:
        entries = os.listdir(FLOOR_DIR)
    except OSError:
        return
    for name in entries:
        p = os.path.join(FLOOR_DIR, name)
        try:
            if os.path.isfile(p) and os.path.getmtime(p) < cutoff:
                os.remove(p)
        except OSError:
            pass


def _release_session_resources(team):
    """Best-effort: release this session's resource leases. Never fatal."""
    if not team:
        return
    resources = os.path.join(os.path.dirname(os.path.abspath(__file__)), "orchestrate-resources.py")
    if not os.path.exists(resources):
        return
    try:
        out = subprocess.run([sys.executable, resources, "list", "--session", team, "--json"],
                             capture_output=True, text=True, timeout=15)
        leases = json.loads(out.stdout) if out.returncode == 0 and out.stdout.strip() else []
        for lease in leases:
            subprocess.run([sys.executable, resources, "release", "--lease", lease["id"]],
                           capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError, ValueError):
        pass  # teardown hygiene must never crash down


def _marker_repo(path):
    """Read the `repo:` path recorded in this session's marker. None on any problem
    (no marker, unreadable, or no repo line) - teardown must never crash to read it."""
    try:
        with open(path) as f:
            for line in f:
                if line.startswith("repo:"):
                    return line.split(":", 1)[1].strip() or None
    except (OSError, ValueError):
        return None
    return None


def _dirty_worktrees(repo):
    """Pre-teardown safety scan (#25): list (path, n_uncommitted) for every worktree of
    `repo` (the primary checkout AND each linked worktree) that has uncommitted work.
    Best-effort and FAIL-OPEN: returns [] on a missing repo or ANY git error, so the
    scan can never crash `down` (which keeps its 'best-effort teardown' contract - the
    maintainer chose WARN-and-proceed over a hard refuse, #25). HEAD is intentionally NOT
    compared to the marker's arm-time SHA: the team commits freely, so HEAD is designed
    to advance, and a SHA-equality gate would fire on every legitimate teardown."""
    if not repo:
        return []
    try:
        wl = subprocess.run(["git", "-C", repo, "worktree", "list", "--porcelain"],
                            capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return []
    if wl.returncode != 0:
        return []
    paths = [ln[len("worktree "):].strip()
             for ln in wl.stdout.splitlines() if ln.startswith("worktree ")]
    dirty = []
    for p in paths:
        try:
            st = subprocess.run(["git", "-C", p, "status", "--porcelain"],
                                capture_output=True, text=True, timeout=15)
        except (OSError, subprocess.SubprocessError):
            continue  # a vanished/unreadable worktree is not our teardown's problem
        if st.returncode == 0 and st.stdout.strip():
            dirty.append((p, len(st.stdout.strip().splitlines())))
    return dirty


def _warn_dirty_worktrees(repo):
    """Emit a prominent WARN (never a refusal) listing worktrees with uncommitted work,
    so the lead does NOT `make remove-worktree` them before committing."""
    dirty = _dirty_worktrees(repo)
    if not dirty:
        return
    print("\ndown: WARNING - uncommitted work in these worktrees; commit it BEFORE "
          "`make remove-worktree` (a worktree kept for an open PR is expected - leave it):",
          file=sys.stderr)
    for p, n in dirty:
        print(f"         {p}  ({n} uncommitted path(s))", file=sys.stderr)


def cmd_down(args):
    # #312: clear EVERY candidate marker, not just the first-precedence one. The guard gates
    # on ANY candidate, so a session armed under the ccsid key and torn down with $TMUX set
    # would otherwise stay GATED while `down` reported success.
    paths = [p for p in _marker_paths() if os.path.exists(p)]
    existed = bool(paths)
    # Read the repo BEFORE removing the marker; scan its worktrees so a dirty tree is
    # surfaced before the lead cleans worktrees (#25, warn-and-proceed). Use the first
    # EXISTING marker - they are this one session's, so any of them names the same repo.
    repo = _marker_repo(paths[0]) if existed else None
    for _p in _marker_paths():
        try:
            os.remove(_p)
        except OSError:
            # FileNotFoundError (already disarmed / never armed under this candidate) or
            # NotADirectoryError (FLOOR_DIR is a file) etc.: down is best-effort teardown,
            # never crash on a bad marker path.
            pass
    _gc_stale_tombstones()
    _release_session_resources(getattr(args, "team", None))
    _warn_dirty_worktrees(repo)
    if existed:
        print(TEARDOWN_CHECKLIST)
    else:
        checklist_body = TEARDOWN_CHECKLIST.split("\n", 1)[1]
        print("down: no marker present (already disarmed).")
        print(checklist_body)
    return 0


def cmd_init(args):
    """SessionStart advisory (#162). STRICTLY READ-ONLY: run the SAME read-only merge-gate-shadow
    scan doctor uses (_scan_merge_gate_shadows - never forked) and, if a shadow is found, print a
    single-line advisory to stdout (surfaced into the session context). SILENT when the cascade is
    clean (zero stdout - no per-session-start noise). Exit 0 on EVERY path, including a scan/parse
    error (logged to stderr, no stdout), so a SessionStart hook can never block or fail a session.
    Writes/mutates NOTHING - doctor/configure stay the only writers; this never touches settings."""
    try:
        shadows, _errors = _scan_merge_gate_shadows()
    except Exception as e:  # noqa: BLE001 - fail-open: a SessionStart hook must never block a session
        print(f"orchestrate-setup init: shadow scan failed ({e}); skipping advisory.", file=sys.stderr)
        return 0
    # Deliberately ignore _errors here: an unparseable cascade file is doctor's HARD-FAIL concern,
    # not a SessionStart surface (init is WARN-level advisory only and must stay silent/clean unless
    # an actual shadow grant is present). doctor remains the authoritative parse-error check.
    if shadows:
        gh_pr = MERGE_TARGET.rsplit(" ", 1)[0]  # "gh pr"; assembled off MERGE_TARGET, no trigger string
        print(f"blanket `{gh_pr} *` shadows the merge gate - run "
              "`orchestrate-setup.py configure --apply` to narrow it")
    return 0


def _load_settings_for_write():
    """Read SETTINGS for a write-merge. Returns (settings_dict_or_None, status):
      'ok'          - parsed JSON dict
      'missing'     - file absent; returns {} (configure may create it)
      'unparseable' - file present but invalid JSON; returns None (NEVER clobber)
      'unreadable'  - OSError; returns None
    Distinguishing 'missing' from 'unparseable' is the safety property: configure
    creates a fresh settings.json but refuses to overwrite an unparseable one."""
    try:
        with open(SETTINGS) as f:
            return json.load(f), "ok"
    except FileNotFoundError:
        return {}, "missing"
    except json.JSONDecodeError:
        return None, "unparseable"
    except OSError:
        return None, "unreadable"


def _narrow_shadow_file(path, apply, assume_yes):
    """Narrow every narrowable `gh pr` blanket shadow in ONE cascade file, using configure's
    consent model verbatim: show the diff, write only with --apply + a y/N (skipped by --yes),
    back up the file first, and NEVER clobber an unparseable/unreadable file. Returns one of:
      'noop'        - file has no narrowable shadow (nothing to do here)
      'preview'     - a narrow was previewed (dry-run; nothing written)
      'narrowed'    - the file was rewritten with the blanket narrowed
      'aborted'     - the user declined the y/N (nothing written)
      'skipped'     - file unparseable/unreadable - refused to touch it
      'write-error' - the write failed
    This is the per-file remediation; doctor stays read-only and only configure narrows."""
    try:
        with open(path) as f:
            data = json.load(f)
    except FileNotFoundError:
        return "noop"  # disappeared since the scan; nothing to narrow
    except json.JSONDecodeError:
        print(f"configure: {path} is unparseable - refusing to narrow it (fix it by hand first).", file=sys.stderr)
        return "skipped"
    except OSError as e:
        print(f"configure: {path} is unreadable ({e}) - refusing to narrow it.", file=sys.stderr)
        return "skipped"
    if not isinstance(data, dict) or not isinstance(data.get("permissions"), dict):
        return "noop"
    allow = data["permissions"].get("allow")
    if not isinstance(allow, list):
        return "noop"
    new_allow, changed = _narrow_allow_list(allow)
    if not changed:
        return "noop"

    blankets = [r for r in allow if isinstance(r, str) and _shadow_is_narrowable(r)]
    print(f"configure will NARROW the {MERGE_TARGET!r}-shadowing blanket(s) in {path}:")
    for b in blankets:
        print(f"  - remove {b}")
    for entry in _NARROWED_GH_PR_ENTRIES:
        if entry not in allow:
            print(f"  + add    {entry}")
    print(f"    (least-privilege: blanket narrowed to non-merge subcommands; the explicit"
          f" {MERGE_TARGET!r} * entry comes via the missing-allow path from required-permissions.md,"
          f" and the {MERGE_TARGET!r} CLI is gated by the FLOOR (marker-gated hard-deny, #105).)")

    if not apply:
        print("(preview only; re-run with --apply to write. the file is backed up first.)")
        return "preview"
    if not assume_yes:
        try:
            resp = input(f"\nNarrow the blanket(s) in {path}? [y/N] ").strip().lower()
        except EOFError:
            resp = ""
        if resp not in ("y", "yes"):
            print(f"configure: aborted; left {path} unchanged.")
            return "aborted"
    try:
        shutil.copy2(path, path + ".bak")
    except OSError as e:
        print(f"configure: could not back up {path} ({e}); aborting before any write.", file=sys.stderr)
        return "write-error"
    data["permissions"]["allow"] = new_allow
    try:
        _atomic_write_json(path, data)
    except OSError as e:
        print(f"configure: FAILED to write {path}: {e}", file=sys.stderr)
        return "write-error"
    print(f"configure: narrowed {path} (backup: {path}.bak).")
    return "narrowed"


def _narrow_merge_gate_shadows(apply, assume_yes):
    """Configure's remediation for merge-gate shadows across the whole settings cascade.
    Reuses the SINGLE doctor matcher (`_scan_merge_gate_shadows`, the P3-G source of truth)
    - it never re-derives shadow detection. Narrowable `gh pr` blankets are narrowed per
    cascade file (consent-gated); broader-scope shadows (`gh *`/`gh:*`/`*`) are SURFACED for
    explicit human resolution, never auto-rewritten. Returns an exit-code delta: 0 normally,
    1 if a broader shadow remains unresolved or a per-file write/skip needs the human's eye."""
    shadows, errors = _scan_merge_gate_shadows()
    if not shadows and not errors:
        return 0
    rc = 0
    # Group narrowable shadows by file so each file is rewritten once.
    narrowable_files, broader = [], []
    seen = set()
    for path, rule in shadows:
        if _shadow_is_narrowable(rule):
            if path not in seen:
                narrowable_files.append(path); seen.add(path)
        else:
            broader.append((path, rule))
    for path in narrowable_files:
        outcome = _narrow_shadow_file(path, apply, assume_yes)
        if outcome in ("preview", "aborted", "skipped", "write-error"):
            rc = 1
    if broader:
        print(f"configure: {len(broader)} broader-scope shadow(s) need HUMAN resolution "
              "(NOT auto-narrowed - narrowing a whole-'gh' or '*' rule would silently drop "
              "unrelated scope):", file=sys.stderr)
        for path, rule in broader:
            print(f"  {rule}   in {path}", file=sys.stderr)
        print(f"  Fix by hand: remove the rule, or replace it with the enumerated non-merge "
              f"{_GH_PR_STEM} subcommands (view/diff/checks/create/list/status/edit/ready/comment), "
              f"never a blanket covering 'merge'.", file=sys.stderr)
        rc = 1
    if errors:
        for path, msg in errors:
            print(f"configure: cascade file could not be scanned: {path} ({msg}) - "
                  "not narrowed (fix it by hand).", file=sys.stderr)
        rc = 1
    return rc


def cmd_configure(args):
    """Consent-based settings.json wiring: ADD the deterministic-floor hook + any missing
    documented allow-list entries, and NARROW any blanket `gh pr` allow-rule that shadows the
    merge gate down to the enumerated non-merge subcommands. Shows the exact diff; writes only
    with --apply, and only after a y/N confirmation (skipped with --yes). Backs up each file
    before writing and NEVER clobbers an unparseable file. This is the only path that writes
    settings - doctor stays read-only - so 'permissions are the user's to grant' is preserved
    (the user runs configure and approves every change)."""
    settings, status = _load_settings_for_write()
    if status in ("unparseable", "unreadable"):
        print(f"configure: {SETTINGS} is {status} - refusing to touch it (fix it by hand first).", file=sys.stderr)
        return 1

    add_hook = not _guard_hook_present(settings)
    missing_allow = _missing_allow_entries(settings)
    if missing_allow is None:
        print(f"configure: cannot read the allow-list section of required-permissions.md "
              f"(at {TEMPLATES}); skipping allow-list changes.", file=sys.stderr)
        missing_allow = []

    # Two independent remediations gated by one --apply + one consent: (1) SETTINGS additions
    # (hook + missing allow entries); (2) GUARD DEPLOY - copy the bundled guard to the stable GUARD
    # path so a fresh plugin install has a working floor (Option A). Shadow NARROWING is a separate
    # cascade-wide remediation handled below (its own scan/diff/consent), driven by the single matcher.
    guard_action = _guard_deploy_action()           # 'deploy' | 'refresh' | 'missing-source' | None
    # #133: the bundled PR-lifecycle helpers ride the SAME Option-A deploy mechanism as the guard.
    helper_actions = [(n, _helper_deploy_action(n)) for n in HELPER_NAMES]
    helpers_actionable = [(n, a) for n, a in helper_actions if a in HELPER_DEPLOY_ACTIONS]
    helper_missing = [n for n, a in helper_actions if a == "missing-source"]
    helper_unreadable = [n for n, a in helper_actions if a == "unreadable"]
    # #428: the orchestrate role definitions, same Option-A deploy (to AGENTS_DIR, not executable).
    _agent_list = _agent_names()
    agent_actions = [(n, _agent_deploy_action(n)) for n in (_agent_list or [])]
    agents_actionable = [(n, a) for n, a in agent_actions if a in HELPER_DEPLOY_ACTIONS]
    # A REFUSED role (privilege key / unparseable frontmatter in the BUNDLED source) is a security-
    # relevant non-deploy: --apply exits nonzero on it so a scripted setup cannot read it as success.
    agent_blocked = [n for n, a in agent_actions
                     if a in ("forbidden-source", "unreadable", "missing-source")]
    agent_problems = [(n, a) for n, a in agent_actions
                      if a in ("missing-source", "forbidden-source", "unreadable")]
    # #95: advisory steering hooks. Skipped entirely with --no-steer, and gated on the bundled steer
    # source existing (never wire a hook pointing at a script we cannot deploy). steer_action drives
    # the deploy; steer_blocks_to_add drives the settings wiring.
    steer_action = _steer_deploy_action()  # 'deploy' | 'refresh' | 'missing-source' | None
    steer_on = not getattr(args, "no_steer", False) and steer_action != "missing-source"
    steer_blocks_to_add = _missing_steer_hook_blocks(settings) if steer_on else []
    steer_deploy_needed = steer_on and steer_action in ("deploy", "refresh")
    # #228: advisory PostToolUse context-budget meter. Skipped with --no-ctxmeter, and gated on the
    # bundled meter source existing (never wire a hook pointing at a script we cannot deploy). Mirrors
    # the steer wiring exactly. ctxmeter_action drives the deploy; ctxmeter_blocks the settings wiring.
    ctxmeter_action = _ctxmeter_deploy_action()  # 'deploy' | 'refresh' | 'missing-source' | None
    ctxmeter_on = not getattr(args, "no_ctxmeter", False) and ctxmeter_action != "missing-source"
    ctxmeter_blocks_to_add = _missing_ctxmeter_hook_block(settings) if ctxmeter_on else []
    ctxmeter_deploy_needed = ctxmeter_on and ctxmeter_action in ("deploy", "refresh")
    # #162: deploy THIS script to the stable path so the SessionStart `init` hook calls a stable
    # entry point, and refresh it on drift (stale shadow-detection logic must never persist). Wire
    # the SessionStart advisory hook the same idempotent way as the steer hooks.
    setup_action = _setup_deploy_action()  # 'deploy' | 'refresh' | 'missing-source' | None
    setup_deploy_needed = setup_action in ("deploy", "refresh")
    # Gate the SessionStart wiring on the setup source being deployable: wiring a hook that calls a
    # script we cannot deploy is pointless (mirrors steer_on gating on the bundled steer existing).
    session_init_ok = setup_action != "missing-source"
    add_session_init = session_init_ok and not _session_init_hook_present(settings)
    deploy_needed = (guard_action in ("deploy", "refresh") or bool(helpers_actionable)
                     or bool(agents_actionable)
                     or steer_deploy_needed or ctxmeter_deploy_needed or setup_deploy_needed)
    settings_changes = (add_hook or bool(missing_allow) or bool(steer_blocks_to_add)
                        or bool(ctxmeter_blocks_to_add) or add_session_init)

    if not settings_changes and not deploy_needed:
        if guard_action == "missing-source":
            print(f"configure: {SETTINGS} already has the floor hook + all documented allow-list entries.")
            print(f"  (note: the bundled guard {BUNDLED_GUARD} is missing; could not verify/deploy "
                  "the floor guard.)", file=sys.stderr)
        else:
            print(f"configure: {SETTINGS} already has the floor hook + all documented allow-list entries, "
                  "and the deployed guard + helper scripts match the bundled plugin copies.")
        _emit_helper_warnings(helper_missing, helper_unreadable)
        _emit_agent_warnings(_agent_list, agent_problems)
        if not getattr(args, "no_steer", False) and steer_action == "missing-source":
            print(f"configure: WARNING - the bundled steer script {BUNDLED_STEER} is missing; skipping "
                  "the advisory steering hooks (the rest still applies).", file=sys.stderr)
        if not getattr(args, "no_ctxmeter", False) and ctxmeter_action == "missing-source":
            print(f"configure: WARNING - the bundled meter script {BUNDLED_CTXMETER} is missing; "
                  "skipping the advisory context-budget meter (the rest still applies).", file=sys.stderr)
        if args.apply and agent_blocked:
            _report_agent_block(agent_blocked)
            _narrow_merge_gate_shadows(args.apply, args.yes)
            return 1
        return _narrow_merge_gate_shadows(args.apply, args.yes)

    if settings_changes:
        print(f"configure will ADD to {SETTINGS}:")
        if add_hook:
            print(f"  hooks.PreToolUse += {json.dumps(GUARD_HOOK_BLOCK)}")
            print("    (the always-on deterministic security floor)")
        for m in missing_allow:
            print(f"  permissions.allow += {m}")
        for b in steer_blocks_to_add:
            print(f"  hooks.PreToolUse += {json.dumps(b)}")
            print("    (advisory WARN-level steering; opt out with --no-steer)")
        for b in ctxmeter_blocks_to_add:
            print(f"  hooks.PostToolUse += {json.dumps(b)}")
            print("    (#228: advisory context-budget meter; opt out with --no-ctxmeter)")
        if add_session_init:
            print(f"  hooks.SessionStart += {json.dumps(SESSION_INIT_HOOK_BLOCK)}")
            print("    (#162: advisory merge-gate-shadow surfacing at session start; read-only)")
    if setup_deploy_needed:
        verb = "DEPLOY" if setup_action == "deploy" else "REFRESH (stale)"
        print(f"configure will {verb} the setup script (for the SessionStart init hook):")
        print(f"  {BUNDLED_SETUP} -> {SETUP_DEST}")
    if guard_action in ("deploy", "refresh"):
        verb = "DEPLOY" if guard_action == "deploy" else "REFRESH (stale)"
        print(f"configure will {verb} the floor guard:")
        print(f"  {BUNDLED_GUARD} -> {GUARD}")
    if helpers_actionable:
        print(f"configure will DEPLOY/REFRESH {len(helpers_actionable)} PR-lifecycle helper script(s):")
        for name, action in helpers_actionable:
            label = {"deploy": "deploy", "refresh": "refresh (stale)",
                     "replace-symlink": "replace claude-kit symlink",
                     "replace-broken-symlink": "replace broken symlink"}[action]
            print(f"  [{label}] {os.path.join(BUNDLED_SCRIPTS_DIR, name)} -> {os.path.join(SCRIPTS_DIR, name)}")
    if agents_actionable:
        print(f"configure will DEPLOY/REFRESH {len(agents_actionable)} orchestrate role definition(s) "
              f"(#428; tools-allowlist subagents, user scope):")
        for name, action in agents_actionable:
            label = {"deploy": "deploy", "refresh": "refresh (differs)",
                     "replace-symlink": "replace symlink",
                     "replace-broken-symlink": "replace broken symlink"}[action]
            print(f"  [{label}] {os.path.join(BUNDLED_AGENTS_DIR, name)} -> {os.path.join(AGENTS_DIR, name)}")
    if steer_deploy_needed:
        verb = "DEPLOY" if steer_action == "deploy" else "REFRESH (stale)"
        print(f"configure will {verb} the steering hook:")
        print(f"  {BUNDLED_STEER} -> {STEER}")
    if ctxmeter_deploy_needed:
        verb = "DEPLOY" if ctxmeter_action == "deploy" else "REFRESH (stale)"
        print(f"configure will {verb} the context-budget meter:")
        print(f"  {BUNDLED_CTXMETER} -> {CTXMETER}")
    if guard_action == "missing-source":
        print(f"configure: WARNING - the bundled guard {BUNDLED_GUARD} is missing; cannot deploy "
              "the floor guard (the rest still applies).", file=sys.stderr)
    if not getattr(args, "no_steer", False) and steer_action == "missing-source":
        print(f"configure: WARNING - the bundled steer script {BUNDLED_STEER} is missing; skipping "
              "the advisory steering hooks (the rest still applies).", file=sys.stderr)
    if not getattr(args, "no_ctxmeter", False) and ctxmeter_action == "missing-source":
        print(f"configure: WARNING - the bundled meter script {BUNDLED_CTXMETER} is missing; skipping "
              "the advisory context-budget meter (the rest still applies).", file=sys.stderr)
    _emit_helper_warnings(helper_missing, helper_unreadable)
    _emit_agent_warnings(_agent_list, agent_problems)

    if not args.apply:
        print("\n(preview only; re-run with --apply to write. settings.json is backed up first, "
              "and an unparseable file is never overwritten.)")
        return _narrow_merge_gate_shadows(args.apply, args.yes)

    if not args.yes:
        try:
            resp = input("\nApply these changes? [y/N] ").strip().lower()
        except EOFError:
            resp = ""
        if resp not in ("y", "yes"):
            print("configure: aborted; no changes written.")
            return 1

    if settings_changes:
        if status == "ok":
            try:
                shutil.copy2(SETTINGS, SETTINGS + ".bak")
            except OSError as e:
                print(f"configure: could not back up {SETTINGS} ({e}); aborting before any write.", file=sys.stderr)
                return 1
        if add_hook:
            settings.setdefault("hooks", {}).setdefault("PreToolUse", []).append(GUARD_HOOK_BLOCK)
        if missing_allow:
            settings.setdefault("permissions", {}).setdefault("allow", []).extend(missing_allow)
        if steer_blocks_to_add:
            settings.setdefault("hooks", {}).setdefault("PreToolUse", []).extend(steer_blocks_to_add)
        if ctxmeter_blocks_to_add:
            settings.setdefault("hooks", {}).setdefault("PostToolUse", []).extend(ctxmeter_blocks_to_add)
        if add_session_init:
            settings.setdefault("hooks", {}).setdefault("SessionStart", []).append(SESSION_INIT_HOOK_BLOCK)
        try:
            os.makedirs(os.path.dirname(SETTINGS), exist_ok=True)
            _atomic_write_json(SETTINGS, settings)
        except OSError as e:
            print(f"configure: FAILED to write {SETTINGS}: {e}", file=sys.stderr)
            return 1
        backup_note = f" (backup: {SETTINGS}.bak)" if status == "ok" else ""
        print(f"configure: wrote {SETTINGS}{backup_note}.")
        if add_hook or steer_blocks_to_add or ctxmeter_blocks_to_add or add_session_init:
            print("RESTART the Claude Code session for the new hook(s) to load "
                  "(hooks load at session start).")

    # Guard deploy is a filesystem copy, independent of (and after) the settings write.
    if guard_action in ("deploy", "refresh"):
        ok, msg = _deploy_guard()
        print(f"configure: {msg}")
        if not ok:
            return 1

    # #95: steer deploy - the same Option-A filesystem copy to the stable STEER path.
    if steer_deploy_needed:
        ok, msg = _deploy_steer()
        print(f"configure: {msg}")
        if not ok:
            return 1

    # #228: context-budget meter deploy - the same Option-A filesystem copy to the stable CTXMETER path.
    if ctxmeter_deploy_needed:
        ok, msg = _deploy_ctxmeter()
        print(f"configure: {msg}")
        if not ok:
            return 1

    # #162: setup-script deploy - the same Option-A filesystem copy to the stable SETUP_DEST path so
    # the SessionStart `init` hook calls a stable entry point. Refreshes on drift; a self-copy no-op
    # is detected and skipped inside _deploy_setup.
    if setup_deploy_needed:
        ok, msg = _deploy_setup()
        print(f"configure: {msg}")
        if not ok:
            return 1

    # #133: helper deploy - the same Option-A filesystem copy to the stable SCRIPTS_DIR path.
    # Continue past an individual failure (deploy as many as possible), then report at the end.
    helper_failed = False
    for name, _action in helpers_actionable:
        ok, msg = _deploy_helper(name)
        print(f"configure: {msg}")
        if not ok:
            helper_failed = True
    if helper_failed:
        print("configure: one or more helper scripts failed to deploy (see above).", file=sys.stderr)
        return 1

    # #428: role-definition deploy - same continue-past-a-failure shape as the helpers.
    agent_failed = False
    for name, _action in agents_actionable:
        ok, msg = _deploy_agent(name)
        print(f"configure: {msg}")
        if not ok:
            agent_failed = True
    if agent_failed:
        print("configure: one or more role definitions failed to deploy (see above).", file=sys.stderr)
        return 1
    if agent_blocked:
        _report_agent_block(agent_blocked)
        _narrow_merge_gate_shadows(args.apply, args.yes)
        return 1

    # After applying, narrow any cascade shadow (own scan/diff/consent).
    return _narrow_merge_gate_shadows(args.apply, args.yes)


def main():
    p = argparse.ArgumentParser(prog="orchestrate-setup.py")
    sub = p.add_subparsers(dest="cmd", required=True)

    d = sub.add_parser("doctor")
    d.add_argument("--repo")

    u = sub.add_parser("up")
    u.add_argument("--team", required=True)
    u.add_argument("--repo", required=True)
    u.add_argument("--spacing", default="12",
                   help="approx minutes between pr-shipper pushes (default: 12)")
    u.add_argument("--slug",
                   help="owner/name slug override (belt-and-suspenders for unparseable remotes); "
                        "bypasses remote URL derivation, no security check skipped")

    w = sub.add_parser("down")
    w.add_argument("--team")

    # #162: read-only SessionStart advisory; no required args, no git-repo assumption.
    sub.add_parser("init",
                   help="read-only SessionStart advisory: surface a gh-pr merge-gate shadow "
                        "(silent when clean; always exits 0)")

    c = sub.add_parser("configure",
                       help="wire the floor hook + allow-list into settings.json (consent-based)")
    c.add_argument("--apply", action="store_true",
                   help="write the changes (default is a dry-run preview)")
    c.add_argument("--yes", action="store_true",
                   help="skip the y/N confirmation (for non-interactive setup)")
    c.add_argument("--no-steer", action="store_true",
                   help="skip the advisory WARN-level steering hooks (#95); the deny-floor guard is "
                        "always wired regardless")
    c.add_argument("--no-ctxmeter", action="store_true",
                   help="skip the advisory PostToolUse context-budget meter (#228); the deny-floor "
                        "guard is always wired regardless")

    args = p.parse_args()
    return {"doctor": cmd_doctor, "up": cmd_up, "down": cmd_down,
            "init": cmd_init, "configure": cmd_configure}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
