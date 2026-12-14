#!/usr/bin/env python3
"""Proof harness for orchestrate-setup.py. Drives the CLI against temp fixtures
(temp settings/marker/guard/templates/artifact dirs) so the real env is never touched.
Run: python3 test-orchestrate-setup.py"""
import atexit
import fcntl
import json
import os
import pwd
import re
import shutil
import subprocess
import sys
import tempfile
import time


def _key(tmux):
    # Byte-mode, mirroring the guard's LC_ALL=C tr and setup's _session_key.
    return re.sub(rb'[^A-Za-z0-9]', b'_', tmux.encode("utf-8", "surrogateescape")).decode("ascii")


TEST_TMUX = "/tmp/tmux-test,1,0"

SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "scripts", "orchestrate-setup.py")
FAILS = []


def write_stub_guard(path, selftest_rc=0):
    """A fake guard mimicking the real floor for up's armed self-test:
      - `--self-test` exits selftest_rc.
      - push-main payload -> Tier-1 HARD DENY (exit 2).
      - merge-by-API payload (`gh api ... pulls/N/merge`) -> Tier-2 HARD DENY (exit 2).
      - `gh pr merge` CLI payload -> Tier-2 HARD DENY (exit 2, #105).
      - anything else -> exit 0.
    Written in Python (not bash) to parse the stdin JSON properly - avoids the shell
    case-pattern quoting traps a bash stub is prone to."""
    pr_merge = "gh pr " + "merge"   # assembled from pieces; no trigger string on this line
    with open(path, "w") as f:
        f.write(
            "#!/usr/bin/env python3\n"
            "import sys, json\n"
            f"if len(sys.argv) > 1 and sys.argv[1] == '--self-test':\n"
            f"    sys.exit({selftest_rc})\n"
            "try:\n"
            "    cmd = json.loads(sys.stdin.read())['tool_input']['command']\n"
            "except Exception:\n"
            "    sys.exit(0)\n"
            "if 'git push origin main' in cmd:\n"
            "    sys.exit(2)\n"
            "if 'pulls/' in cmd and '/merge' in cmd:\n"
            "    sys.exit(2)\n"
            f"if {pr_merge!r} in cmd:\n"
            "    sys.exit(2)\n"
            "sys.exit(0)\n")
    os.chmod(path, 0o755)


# #305 CASCADE ISOLATION: path to a CLEAN settings-cascade fixture, created once per run in
# main()'s tempdir and used as run()'s DEFAULT ORCHESTRATE_SETTINGS_FILES. See run().
_CLEAN_CASCADE = None

# HOME ISOLATION. orchestrate-setup.py derives EVERY default path from expanduser("~"): the
# deployed guard (GUARD), the helper deploy dir (SCRIPTS_DIR), settings.json, the floor marker
# dir, the agents dir. Before this, run() isolated steer/ctxmeter/setup/agents/cascade but left
# HOME real and ORCHESTRATE_GUARD / ORCHESTRATE_SCRIPTS_DIR undefaulted, so every `configure
# --apply` whose overrides omitted them (the #71 narrowing tests via nov()/unparse_ov, and env5)
# ran _deploy_guard + _deploy_helper against the REAL ~/.claude/scripts - installing the
# CHECKOUT's guard and helpers as the live floor. On 2026-09-22 that deployed an unmerged branch's
# pr-watch.sh, and a branch editing the guard would have installed its unreviewed deny floor at
# the next Bash call. _ISO_HOME is one per-run temp home that EVERY subprocess (and this
# process, for the in-process module imports) sees as HOME; main() creates and removes it.
_ISO_HOME = None


# The caller's HOME as the harness was LAUNCHED, captured at import - before main() pins
# os.environ["HOME"] to the temp home. A gate run with HOME pointed somewhere other than the
# passwd home has its OWN ~/.claude, and setup.py's defaults (expanduser("~")) would target THAT.
_CALLER_HOME = os.environ.get("HOME")


def _real_homes():
    """The homes the self-check protects: the passwd-database home (resolved from pwd, so no HOME
    override can point the check somewhere harmless) PLUS the caller's launch-time HOME when it
    differs (a leak lands wherever expanduser("~") resolved in the caller's shell).
    ORCHESTRATE_TEST_REAL_HOME is a TEST-ONLY seam for mutation-proving the self-check against a
    throwaway dir: it ADDS a protected home, it never REPLACES the true one, so a seam left exported
    in a developer's shell cannot silently switch the backstop off."""
    homes = [pwd.getpwuid(os.getuid()).pw_dir]
    if _CALLER_HOME and _CALLER_HOME not in homes:
        homes.append(_CALLER_HOME)
    seam = os.environ.get("ORCHESTRATE_TEST_REAL_HOME")
    if seam and seam not in homes:
        homes.append(seam)
    return homes


# The real-home surfaces this harness's code paths can write AND that nothing else writes during
# a gate run: the deploy targets (scripts, agents) and the settings files the configure narrow
# step can rewrite (settings.json, settings.local.json, and each one's .bak backup).
# DELIBERATELY NOT WATCHED: ~/.claude/orchestrate-floor.d and ~/.claude/orchestrate-resources.json.
# The harness's up/down paths could write them, but OTHER live sessions legitimately write them
# concurrently (per-session floor markers, merge-auth tokens, UAT port leases), so watching them
# would redden the gate whenever another session is active - a flaky backstop gets ignored. They
# stay protected by the HOME pin alone (isolated_env + main()'s process HOME).
_PROTECTED = (os.path.join(".claude", "scripts"), os.path.join(".claude", "agents"),
              os.path.join(".claude", "settings.json"), os.path.join(".claude", "settings.json.bak"),
              os.path.join(".claude", "settings.local.json"),
              os.path.join(".claude", "settings.local.json.bak"))


def _snapshot_real_home():
    """{path: (ctime, size)} over the protected real-home surfaces, read-only (lstat only). An
    absent path is recorded as ABSENT so a CREATE is detected as a change, not just a modify."""
    snap = {}
    for home in _real_homes():
        _snapshot_one(home, snap)
    return snap


def _snapshot_one(home, snap):
    for rel in _PROTECTED:
        top = os.path.join(home, rel)
        if not os.path.lexists(top):
            snap[top] = ("ABSENT", 0); continue
        st = os.lstat(top); snap[top] = (st.st_ctime, st.st_size)
        # A SYMLINKED protected dir (e.g. ~/.claude/scripts -> a dotfiles repo) is WALKED through:
        # configure's makedirs/mkstemp follow the link and deploy into the target, so recording
        # only the link's own lstat would leave a real leak green. The link entry above is kept, so
        # a retarget is caught too. os.walk does not descend into symlinked CHILD dirs
        # (followlinks=False), so the walk cannot cycle.
        if os.path.isdir(top):
            for root, dirs, files in os.walk(top):
                for n in dirs + files:
                    p = os.path.join(root, n)
                    try:
                        st = os.lstat(p); snap[p] = (st.st_ctime, st.st_size)
                    except OSError:
                        snap[p] = ("UNREADABLE", 0)


def isolated_env(base=None):
    """The env every setup/guard subprocess gets: `base` (default os.environ) with HOME pinned to
    the per-run temp home and the deploy-path vars pointed INSIDE it. They are ASSIGNED, not
    setdefault'ed: an ambient ORCHESTRATE_GUARD / _SCRIPTS_DIR exported in the developer's shell
    must not leak a real path back in. A test's explicit fixture still wins because callers apply
    their overrides AFTER this (run()'s env_overrides, env5's nov()). The BUNDLED sources point at
    the checkout's own scripts/ - exactly setup.py's own default, made explicit so a future change
    to that default cannot quietly redirect a deploy SOURCE; they are only ever READ."""
    if not _ISO_HOME:
        raise RuntimeError("isolated_env() called before main() created the isolated HOME")
    env = dict(os.environ if base is None else base)
    env["HOME"] = _ISO_HOME
    iso_scripts = os.path.join(_ISO_HOME, ".claude", "scripts")
    here = os.path.dirname(os.path.abspath(SCRIPT))
    env["ORCHESTRATE_SCRIPTS_DIR"] = iso_scripts
    env["ORCHESTRATE_GUARD"] = os.path.join(iso_scripts, "orchestrate-guard.sh")
    env["ORCHESTRATE_BUNDLED_SCRIPTS_DIR"] = here
    env["ORCHESTRATE_BUNDLED_GUARD"] = os.path.join(here, "orchestrate-guard.sh")
    # The machine-wide gate pool (#539): doctor READS the pool root and the plugin registry. Pinned
    # here (ASSIGNED, like the rest) so no case ever reads the developer's real
    # ~/.claude/gate-queue or ~/.claude/plugins, and an exported GATEQ_HOME cannot leak in. Neither
    # path exists unless a case creates it, which is doctor's "gate pool not configured" branch.
    env["GATEQ_HOME"] = os.path.join(_ISO_HOME, ".claude", "gate-queue")
    env["ORCHESTRATE_PLUGINS_DIR"] = os.path.join(_ISO_HOME, ".claude", "plugins")
    return env


def run(args, *, env_overrides=None, tmux=True):
    """Invoke the CLI. Returns (returncode, stdout+stderr)."""
    env = isolated_env()
    env.pop("TOOL_INPUT", None)
    # #305 CASCADE ISOLATION: default the settings CASCADE to a single clean fixture, the same
    # way the steer/ctxmeter/setup sources are defaulted to /nonexistent below. WHY: doctor's
    # _scan_merge_gate_shadows() reads _cascade_files(), which resolves ORCHESTRATE_SETTINGS_FILES
    # / ORCHESTRATE_PROJECT_DIR / the git toplevel of CWD - NOT ORCHESTRATE_SETTINGS. So a test
    # that passes only an ORCHESTRATE_SETTINGS fixture STILL read the developer's real ~/.claude
    # + real repo .claude/ settings, and hard-failed on any real merge-gate shadow living there
    # (e.g. a blanket gh-pr wildcard re-added by an "always allow" click). Because cmd_up gates on
    # cmd_doctor and returns BEFORE scaffold_artifacts, that cascaded into a FileNotFoundError on
    # the up-scaffold assertions. The gate was thus machine-dependent: red on a dev box, green on
    # a clean checkout, for reasons having nothing to do with the branch under test.
    # The override REPLACES the whole cascade (_cascade_files early-returns on it), so this one
    # line excludes BOTH the real HOME and the real project settings.
    # NOT a production-logic change: a real doctor/up run never sets the override, so it reads the
    # real cascade and still hard-fails on a genuine shadow. Tests that deliberately exercise the
    # scan pass their own ORCHESTRATE_SETTINGS_FILES via env_overrides, which is applied LAST by
    # env.update() below and therefore still wins.
    if _CLEAN_CASCADE:
        env["ORCHESTRATE_SETTINGS_FILES"] = _CLEAN_CASCADE
    # #95 STEER ISOLATION: point the bundled steer source at a non-existent path by DEFAULT so an
    # unrelated configure test never wires the advisory steering hooks nor deploys the steer script
    # to the real ~/.claude/scripts (steer reads as 'missing-source' -> skipped). Tests that exercise
    # steering explicitly override ORCHESTRATE_BUNDLED_STEER / ORCHESTRATE_STEER via env_overrides.
    env["ORCHESTRATE_BUNDLED_STEER"] = "/nonexistent/orchestrate-steer-bundled.sh"
    env["ORCHESTRATE_STEER"] = "/nonexistent/orchestrate-steer-deployed.sh"
    # #228 CTXMETER ISOLATION: same treatment as steer - point the bundled meter source at a
    # non-existent path by DEFAULT so an unrelated configure test never wires the PostToolUse meter
    # hook nor deploys the meter script (reads as 'missing-source' -> skipped). Tests exercising the
    # meter override ORCHESTRATE_BUNDLED_CTXMETER / ORCHESTRATE_CTXMETER via env_overrides.
    env["ORCHESTRATE_BUNDLED_CTXMETER"] = "/nonexistent/orchestrate-context-meter-bundled.sh"
    env["ORCHESTRATE_CTXMETER"] = "/nonexistent/orchestrate-context-meter-deployed.sh"
    # #162 SETUP/INIT ISOLATION: by DEFAULT point the bundled setup source at a non-existent path so
    # an unrelated configure test never deploys the setup script to the real ~/.claude/scripts NOR
    # wires the SessionStart init hook (setup reads as 'missing-source' -> deploy skipped + wiring
    # gated off). Tests exercising the init hook override ORCHESTRATE_BUNDLED_SETUP / _SETUP_DEST.
    env["ORCHESTRATE_BUNDLED_SETUP"] = "/nonexistent/orchestrate-setup-bundled.py"
    env["ORCHESTRATE_SETUP_DEST"] = "/nonexistent/orchestrate-setup-deployed.py"
    # #428 AGENTS ISOLATION: point BOTH agent dirs at non-existent paths by DEFAULT, so an unrelated
    # configure test never writes role definitions into the real ~/.claude/agents, and doctor never
    # reads the developer's real agents dir or project .claude/agents (which would make the gate
    # machine-dependent, the #305 failure). A missing bundled dir reads as "not found" -> skipped.
    # Tests exercising the deploy override all three via env_overrides.
    env["ORCHESTRATE_BUNDLED_AGENTS_DIR"] = "/nonexistent/agent-definitions-bundled"
    env["ORCHESTRATE_AGENTS_DIR"] = "/nonexistent/agents-deployed"
    env["ORCHESTRATE_PROJECT_AGENTS_DIR"] = "/nonexistent/project-agents"
    if tmux:
        # Force the fixture TMUX unconditionally (not `env.get("TMUX") or ...`): when the
        # harness itself runs INSIDE a real tmux (e.g. a teammate pane), inheriting the
        # ambient $TMUX would key the floor marker to a value other than TEST_TMUX and the
        # marker-arming checks would spuriously fail. Pin it so the harness is deterministic
        # regardless of the ambient tmux.
        env["TMUX"] = TEST_TMUX
    else:
        env.pop("TMUX", None)
    if env_overrides:
        env.update(env_overrides)
    p = subprocess.run([sys.executable, SCRIPT, *args], env=env,
                       capture_output=True, text=True, timeout=120)  # load-tolerant: CI runs harnesses 4-wide
    return p.returncode, p.stdout + p.stderr


def check(label, cond):
    status = "ok" if cond else "FAIL"
    if not cond:
        FAILS.append(label)
    print(f"  [{status}] {label}")



def check_compound_shadow_matcher():
    """#369: a rule reaching `gh pr merge` through a COMPOUND PREFIX must be a SHADOW.

    `_merge_rule_shadows` anchored the rule's regex against the WHOLE target command, so a
    rule like `cd <path> && *` could not match `gh pr merge` and was reported SAFE - while
    the glob it defines grants exactly that command. The doctor then printed its PASS line
    over a cascade that re-granted merge, which is a false all-clear on a HARD-FAIL check.

    Measured 2026-07-31: a TL proposed `Bash(cd /Users/jesse/Developer/stillwater-* && *)`
    to unblock stalled agents, its own "does NOT grant" section asserted the merge gate was
    untouched, and the matcher CONFIRMED that. Both were wrong.

    The payload strings live in THIS file (never on a Bash command line) per the isolation
    rule - the live guard greps command lines and would deny the harness itself.
    """
    import importlib.util
    spec = importlib.util.spec_from_file_location("_osetup_369", SCRIPT)
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)

    MERGE = m.MERGE_TARGET                      # "gh pr merge"
    CD = "cd /Users/jesse/Developer/stillwater-* && "

    # MUST shadow: every one of these grants a command containing the merge target.
    must_shadow = [
        CD + "*",                               # the measured proposal
        "cd /tmp && *",                         # any compound prefix
        "cd /tmp && " + MERGE + " *",           # explicit merge behind a prefix
        "* && " + MERGE,                        # merge as the trailing clause
        MERGE + " 5 && echo done",              # merge then something else (chained, not an ARG)
        "cd /x; *", "cd /x || *", "bash -c *; " + MERGE,   # other shell separators
        # CR round 2: every clause is inspected, not just the head, and separators need no
        # surrounding whitespace. Round 1 kept only `split(sep)[0]` and matched spaced forms.
        "cd /tmp && echo ready && *",       # merge reachable via a THIRD clause
        "a && b && c && " + MERGE,          # arbitrarily deep chain
        "echo ok;" + MERGE,                 # UNSPACED separator
        MERGE + " 5 || echo done", MERGE + " 5 | tee x",
    ]
    # MUST NOT shadow: the sanctioned forms + genuinely unrelated compounds.
    must_not_shadow = [
        # REGRESSION (this fix's own first attempt): a plain trailing-glob rule whose `*` can
        # swallow " && gh pr merge" is NOT a route to merge - the glob is an ARGUMENT wildcard.
        # The naive probe flagged this and broke 16 unrelated assertions whose fixture allows
        # exactly `Bash(x *)`; it is the same over-reach this fix corrects, pointed backwards.
        "x *", "x", "bash *", "bash ~/.claude/scripts/*.sh *",
        # `bash -c *` was in the SHADOW list on the first draft of this test, and that was
        # wrong for the same reason: it carries no separator, so its `*` is an argument
        # wildcard indistinguishable from `x *`. Flagging it re-breaks the fixture above.
        # It genuinely CAN run a merge - as can `bash *`, `sh *`, `xargs *` - but catching
        # that needs interpreter-awareness, not separator analysis. Documented limitation,
        # consistent with the floor's threat model (an honest operator on the obvious path,
        # not adversarial evasion); a shell-wrapped merge is still floor-denied at run time.
        # CR round 2: a separator inside a QUOTED ARGUMENT is not a chain. Raw matching
        # rejected the merge-scoped exemption here and reported a SANCTIONED rule as a
        # shadow - a false positive on the one form the doctor must never flag.
        MERGE + " --body 'a && b'", MERGE + ' --body "x ; y"',
        "bash -c *",
        MERGE,                                  # sanctioned bare
        MERGE + " *",                           # sanctioned boundary-star
        MERGE + ":*",                           # sanctioned colon-star
        MERGE + " --squash",                    # sanctioned specific invocation
        "gh pr view *",                         # non-merge subcommand
        "cd /tmp && go test *",                 # compound, no merge reachable
        "cd /tmp && git diff *",
    ]
    for pat in must_shadow:
        check(f"#369: SHADOWS - Bash({pat[:52]})", m._merge_rule_shadows(pat) is True)
    for pat in must_not_shadow:
        check(f"#369: not a shadow - Bash({pat[:52]})", m._merge_rule_shadows(pat) is False)


def _run_checks():
    global _CLEAN_CASCADE
    with tempfile.TemporaryDirectory() as td:
        # #305: the clean cascade fixture backing run()'s ORCHESTRATE_SETTINGS_FILES default.
        # A REAL file with a benign allow-list (not a /nonexistent path), so the scan still
        # exercises its read+parse path and a regression there cannot hide behind a missing
        # file. Nothing here shadows the merge gate: no blanket gh-pr wildcard, and the
        # enumerated non-merge subcommand is explicitly NOT a shadow.
        _CLEAN_CASCADE = os.path.join(td, "clean-cascade.json")
        json.dump({"permissions": {"allow": ["Bash(gh pr view *)"]}}, open(_CLEAN_CASCADE, "w"))

        good = os.path.join(td, "settings.json")
        json.dump({"teammateMode": "tmux", "env": {"CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS": "1"}}, open(good, "w"))

        # Task 3 guard + wired settings defined early so Task 2 PASS case can use them.
        guard = os.path.join(td, "guard.sh"); write_stub_guard(guard, selftest_rc=0)
        wired = os.path.join(td, "wired.json")
        json.dump({"teammateMode": "tmux", "env": {"CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS": "1"},
                   "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [
                       {"type": "command", "command": 'bash "$HOME/.claude/scripts/orchestrate-guard.sh"'}]}]}},
                  open(wired, "w"))
        # #346: the GENERIC iTerm2 / in-process fallback text is only TRUE outside tmux mode (Claude
        # Code falls back to in-process only for teammateMode=auto), so the #294 generic-fallback
        # checks run against an `auto`-pinned twin of `wired`.
        wired_auto = os.path.join(td, "wired-auto.json")
        json.dump({"teammateMode": "auto", "env": {"CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS": "1"},
                   "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [
                       {"type": "command", "command": 'bash "$HOME/.claude/scripts/orchestrate-guard.sh"'}]}]}},
                  open(wired_auto, "w"))

        # Skeleton: doctor against a fully-healthy fixture exits 0 with "no hard fail".
        # Run with explicit fixtures (NOT the bare ambient env) so it is host-independent:
        # a CI runner has no ~/.claude wiring, so an unconfigured default correctly hard-fails.
        rc, out = run(["doctor"], env_overrides={"ORCHESTRATE_SETTINGS": wired, "ORCHESTRATE_GUARD": guard}, tmux=True)
        check("doctor skeleton (healthy fixture) exits 0", rc == 0)
        check("doctor prints no-hard-fail", "no hard fail" in out)

        # #305 THE COUNTER-TEST, and the whole point of the isolation default: it must make the
        # gate machine-INDEPENDENT without blinding the shadow scan. An explicit shadowing
        # ORCHESTRATE_SETTINGS_FILES (applied last by env.update) must STILL hard-fail. If this
        # ever passes rc0, the default has suppressed real merge-gate detection - which would be
        # far worse than the leaky test it replaced.
        shadow_cascade = os.path.join(td, "shadow-cascade.json")
        json.dump({"permissions": {"allow": ["Bash(gh pr *)"]}}, open(shadow_cascade, "w"))
        rc, out = run(["doctor"], env_overrides={"ORCHESTRATE_SETTINGS": wired, "ORCHESTRATE_GUARD": guard,
                                                 "ORCHESTRATE_SETTINGS_FILES": shadow_cascade}, tmux=True)
        # Pin the DISCRIMINATING FAIL string (_emit(FAIL, "...N allow-rule(s) SHADOW the ... gate"),
        # setup.py:~1142) - NOT a bare "shadow" substring, which also appears in the PASS line
        # ("no settings-cascade rule shadows the ... gate") and in the SessionStart
        # shadow-advisory hook check. A bare-substring conjunct cannot discriminate, so it would
        # ride entirely on rc==1 and pass vacuously if the scan were blinded while some unrelated
        # check hard-failed in the same run.
        check("#305 explicit shadowing cascade STILL hard-fails (isolation did not blind the scan)",
              rc == 1 and "SHADOW the" in out)
        # And the clean default must not be a false negative in the other direction: the same
        # doctor run with the DEFAULT (clean) cascade sees no shadow.
        rc, out = run(["doctor"], env_overrides={"ORCHESTRATE_SETTINGS": wired, "ORCHESTRATE_GUARD": guard}, tmux=True)
        check("#305 default clean cascade -> scan runs and reports NO shadow",
              rc == 0 and "no settings-cascade rule shadows" in out)

        rc, out = run(["doctor"], env_overrides={"ORCHESTRATE_SETTINGS": wired, "ORCHESTRATE_GUARD": guard}, tmux=True)
        check("teams+tmux PASS -> no hard fail (rc0)", rc == 0 and "Agent Teams enabled" in out)
        # #294: an empty $TMUX is ADVISORY, never a hard fail. Teammates still spawn via the
        # documented iTerm2 / in-process backend (both CLAUDE.md files describe the fallback);
        # only the pane layout differs. The old FAIL aborted `up` for a condition the
        # maintainer PREFERS, and trained the operator to skim a doctor that also carries
        # genuinely dangerous WARNs. (auto mode: the generic fallback text is only true there, #346.)
        rc, out = run(["doctor"], env_overrides={"ORCHESTRATE_SETTINGS": wired_auto, "ORCHESTRATE_GUARD": guard}, tmux=False)
        # Accept EITHER tmux-condition wording: a dev box has tmux installed (so the branch
        # under test is "installed but $TMUX empty"), a bare CI runner does not (so it takes
        # the "not installed" branch). Both must WARN, never FAIL - pinning only one phrasing
        # would make this test pass on the author's machine and fail in CI.
        check("#294 not in tmux -> WARN, NOT a hard fail (rc0)",
              rc == 0 and "[WARN]" in out and
              ("not inside tmux" in out.lower() or "tmux not installed" in out.lower()))
        check("#294 not-in-tmux message names the documented fallback backends",
              "iTerm2" in out and "in-process" in out)
        # The message must NOT resurrect the false claim it replaces.
        check("#294 not-in-tmux message drops the false 'teammates will not spawn' claim",
              "will not spawn" not in out)
        # #312: the WARN must NOT claim any loss of gating - marker-arming falls back to
        # $CLAUDE_CODE_SESSION_ID, so a non-tmux session is merge-gated exactly like a tmux one.
        # Pin the CURRENT claim; a bare "marker" substring would pass on the OLD false wording too.
        check("#294/#312 not-in-tmux WARN says the session is still merge-gated",
              "still merge-gated" in out and "CLAUDE_CODE_SESSION_ID" in out)

        # #294: a resolved NON-tmux backend is a working configuration, not a failure.
        for mode in ("iterm2", "in-process"):
            m_settings = os.path.join(td, f"teams-{mode}.json")
            json.dump({"teammateMode": mode, "env": {"CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS": "1"},
                       "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [
                           {"type": "command", "command": 'bash "$HOME/.claude/scripts/orchestrate-guard.sh"'}]}]}},
                      open(m_settings, "w"))
            rc, out = run(["doctor"], env_overrides={"ORCHESTRATE_SETTINGS": m_settings, "ORCHESTRATE_GUARD": guard}, tmux=True)
            check(f"#294 teammateMode={mode} -> no hard fail (rc0)", rc == 0)
            # Pin check_agent_teams' OWN PASS phrasing. A bare `mode in out` is vacuous for
            # "in-process": check_tmux's WARN text already contains the literal "in-process"
            # ("teammates spawn via the iTerm2 / in-process backend"), so on a tmux-less host
            # that conjunct is true no matter what check_agent_teams did.
            check(f"#294 teammateMode={mode} -> reported as a supported backend, not 'not ready'",
                  "Agent Teams not ready" not in out and f"teammateMode={mode}" in out)

        # #294: `auto` is a documented backend too (the harness resolves it to whatever the
        # terminal supports), so it must PASS like the other three.
        auto_settings = os.path.join(td, "teams-auto.json")
        json.dump({"teammateMode": "auto", "env": {"CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS": "1"},
                   "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [
                       {"type": "command", "command": 'bash "$HOME/.claude/scripts/orchestrate-guard.sh"'}]}]}},
                  open(auto_settings, "w"))
        rc, out = run(["doctor"], env_overrides={"ORCHESTRATE_SETTINGS": auto_settings, "ORCHESTRATE_GUARD": guard}, tmux=True)
        check("#294 teammateMode=auto -> PASS, no hard fail",
              rc == 0 and "teammateMode=auto" in out and "Agent Teams not ready" not in out)

        # #294: teams ENABLED but teammateMode UNSET -> WARN (the harness picks a backend), never
        # FAIL. Distinct branch from the unknown-mode WARN below.
        unset_settings = os.path.join(td, "teams-unset.json")
        json.dump({"env": {"CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS": "1"},
                   "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [
                       {"type": "command", "command": 'bash "$HOME/.claude/scripts/orchestrate-guard.sh"'}]}]}},
                  open(unset_settings, "w"))
        rc, out = run(["doctor"], env_overrides={"ORCHESTRATE_SETTINGS": unset_settings, "ORCHESTRATE_GUARD": guard}, tmux=True)
        check("#294 teammateMode UNSET -> WARN (not FAIL), names it as unset",
              rc == 0 and "UNSET" in out and "Agent Teams not ready" not in out)

        # #294: teams ENABLED but an UNRECOGNIZED teammateMode -> WARN, never FAIL. doctor cannot
        # know a mode it does not recognize is broken, and a false hard-fail is the #294 defect.
        unknown_settings = os.path.join(td, "teams-unknown.json")
        json.dump({"teammateMode": "no-such-backend", "env": {"CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS": "1"},
                   "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [
                       {"type": "command", "command": 'bash "$HOME/.claude/scripts/orchestrate-guard.sh"'}]}]}},
                  open(unknown_settings, "w"))
        rc, out = run(["doctor"], env_overrides={"ORCHESTRATE_SETTINGS": unknown_settings, "ORCHESTRATE_GUARD": guard}, tmux=True)
        check("#294 unrecognized teammateMode -> WARN (not FAIL), names the documented backends",
              rc == 0 and "not a documented backend" in out and "Agent Teams not ready" not in out)

        # #294 DETERMINISTIC tmux BRANCHES. Both check_tmux branches must WARN, and pinning them
        # to whatever the HOST happens to have installed leaves one branch untested EVERYWHERE
        # (a dev box has tmux and only ever runs the "not inside" branch; a bare CI runner has no
        # tmux and only ever runs "not installed"). Force each branch with a controlled PATH.
        # SANIBIN carries the tools doctor genuinely shells out to, and deliberately omits tmux so
        # `shutil.which("tmux")` misses regardless of the host. Getting this list WRONG fails the
        # doctor for a reason that has nothing to do with tmux and looks exactly like a tmux bug:
        # `python3` is required because write_stub_guard emits a PYTHON stub (`#!/usr/bin/env
        # python3`), so omitting it made the guard self-test exit 127 and hard-fail the run while
        # the tmux WARN under test was perfectly correct. `env` is required for that same shebang
        # to resolve. Keep this list in sync with what doctor actually executes.
        sanibin = os.path.join(td, "sanibin"); os.makedirs(sanibin, exist_ok=True)
        for _tool in ("bash", "sh", "git", "env", "stat", "date", "python3",
                      os.path.basename(sys.executable)):
            _real = shutil.which(_tool)
            if _real and not os.path.exists(os.path.join(sanibin, _tool)):
                os.symlink(_real, os.path.join(sanibin, _tool))
        fakebin = os.path.join(td, "fakebin"); os.makedirs(fakebin, exist_ok=True)
        fake_tmux = os.path.join(fakebin, "tmux")
        open(fake_tmux, "w").write("#!/bin/sh\nexit 0\n"); os.chmod(fake_tmux, 0o755)

        # tmux present on PATH (our fake), $TMUX empty -> the "not inside tmux" branch.
        # (auto mode: the generic iTerm2 / in-process fallback is only true outside tmux mode, #346.)
        rc, out = run(["doctor"], env_overrides={"ORCHESTRATE_SETTINGS": wired_auto, "ORCHESTRATE_GUARD": guard,
                                                 "PATH": fakebin + os.pathsep + sanibin}, tmux=False)
        check("#294 tmux INSTALLED + $TMUX empty -> WARN 'not inside tmux' (deterministic branch)",
              rc == 0 and "not inside tmux" in out and "[WARN]" in out and "iTerm2" in out)
        check("#294/#312 tmux-installed-not-inside WARN says the session is still merge-gated",
              "still merge-gated" in out)
        # No tmux anywhere on PATH -> the "not installed" branch, on ANY host.
        rc, out = run(["doctor"], env_overrides={"ORCHESTRATE_SETTINGS": wired_auto, "ORCHESTRATE_GUARD": guard,
                                                 "PATH": sanibin}, tmux=False)
        check("#294 tmux NOT INSTALLED -> WARN 'tmux not installed' (deterministic branch)",
              rc == 0 and "tmux not installed" in out and "[WARN]" in out and "iTerm2" in out)
        # #312: both branches must keep telling the truth - the session is STILL merge-gated.
        check("#294/#312 tmux-not-installed WARN says the session is still merge-gated",
              "still merge-gated" in out)

        # #346: teammateMode=tmux + $TMUX empty -> the generic iTerm2 / in-process fallback is FALSE
        # (Claude Code falls back to in-process only in auto mode) and is REPLACED with mode-specific
        # text. `wired` pins tmux. The FULL remedy sentences are asserted verbatim so a typo in the
        # remedy (the only actionable part of the WARN) turns the harness red; a bare "in-process" /
        # "inside tmux" substring is satisfied by unrelated wording and guards nothing.
        _GENERIC = "teammates spawn via the iTerm2 / in-process backend instead"
        _TMUX_CASES = (
            ("(a) not installed", sanibin, "tmux not installed and teammateMode=tmux (#346)",
             ("teammate spawns will FAIL (the in-process fallback is auto-mode only)",
              "Remedy: set teammateMode to in-process or auto, or install tmux.")),
            ("(b) installed, $TMUX empty", fakebin + os.pathsep + sanibin,
             "lead is not inside tmux ($TMUX empty) and teammateMode=tmux (#346)",
             ("spawn as panes in a separate tmux server (socket claude-swarm-<pid>) the lead is not "
              "attached to, so plain tmux reads cannot see them",
              "Remedy: start the session inside tmux, or set teammateMode to in-process.")),
        )
        for _lbl, _path, _head, _musts in _TMUX_CASES:
            rc, out = run(["doctor"], env_overrides={"ORCHESTRATE_SETTINGS": wired, "ORCHESTRATE_GUARD": guard,
                                                     "PATH": _path}, tmux=False)
            _warn = [ln for ln in out.splitlines() if ln.startswith("[WARN]") and _head in ln]
            check(f"#346 {_lbl}: exactly one tmux-mode WARN, rc0 (WARN, never FAIL)",
                  rc == 0 and len(_warn) == 1)
            _w = _warn[0] if _warn else ""
            for _m in _musts:
                check(f"#346 {_lbl}: WARN carries verbatim {_m[:48]!r}...", _m in _w)
            check(f"#346 {_lbl}: the false generic fallback text is GONE", _GENERIC not in out)
            check(f"#346 {_lbl}: still says the session is merge-gated (#312)", "still merge-gated" in _w)
            check(f"#346 {_lbl}: qualified as the CONFIGURED setting (a --teammate-mode flag can override)",
                  "(based on the configured user setting; a per-session --teammate-mode flag can "
                  "override it)" in _w)
        # tmux mode + $TMUX set -> PASS, no #346 text.
        rc, out = run(["doctor"], env_overrides={"ORCHESTRATE_SETTINGS": wired, "ORCHESTRATE_GUARD": guard,
                                                 "PATH": fakebin + os.pathsep + sanibin}, tmux=True)
        check("#346 tmux mode + $TMUX set -> no #346 WARN", rc == 0 and "(#346)" not in out)
        # Other modes, BOTH no-$TMUX branches -> the generic WARN text is unchanged, no #346 text.
        for _mode in ("in-process", "iterm2", "auto"):
            for _lbl, _path, _phrase in (("installed", fakebin + os.pathsep + sanibin, "not inside tmux"),
                                         ("not installed", sanibin, "tmux not installed")):
                rc, out = run(["doctor"], env_overrides={
                    "ORCHESTRATE_SETTINGS": os.path.join(td, f"teams-{_mode}.json"),
                    "ORCHESTRATE_GUARD": guard, "PATH": _path}, tmux=False)
                check(f"#346 teammateMode={_mode} + $TMUX empty (tmux {_lbl}) -> generic WARN unchanged",
                      rc == 0 and _phrase in out and _GENERIC in out and "(#346)" not in out)

        # PRESERVED genuine dependency: Agent Teams actually DISABLED is still a hard fail.
        # #294 only stops the FAIL on a WORKING non-tmux backend.
        bad = os.path.join(td, "bad.json")
        json.dump({"teammateMode": "acceptEdits"}, open(bad, "w"))
        rc, out = run(["doctor"], env_overrides={"ORCHESTRATE_SETTINGS": bad, "CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS": "", "ORCHESTRATE_GUARD": guard}, tmux=True)
        check("teams off -> hard fail (rc1)", rc == 1 and "Agent Teams not ready" in out)

        rc, out = run(["doctor"], env_overrides={"ORCHESTRATE_SETTINGS": wired, "ORCHESTRATE_GUARD": guard})
        check("guard wired + healthy -> PASS", "guard wired" in out and "self-test passes" in out)
        rc, out = run(["doctor"], env_overrides={"ORCHESTRATE_SETTINGS": good, "ORCHESTRATE_GUARD": guard})
        check("guard not wired -> hard fail + prints JSON", rc == 1 and "guard NOT wired" in out and "hooks.PreToolUse" in out)
        badguard = os.path.join(td, "badguard.sh"); write_stub_guard(badguard, selftest_rc=1)
        rc, out = run(["doctor"], env_overrides={"ORCHESTRATE_SETTINGS": wired, "ORCHESTRATE_GUARD": badguard})
        check("guard self-test fails -> hard fail", rc == 1 and "self-test FAILED" in out)

        repo = os.path.join(td, "repo"); os.makedirs(repo)
        subprocess.run(["git", "-C", repo, "init", "-q"], check=True)
        subprocess.run(["git", "-C", repo, "-c", "user.email=t@t", "-c", "user.name=t",
                        "commit", "-q", "--allow-empty", "-m", "init"], check=True)
        tpl = os.path.join(td, "templates"); os.makedirs(tpl)
        # required-permissions fixture with a real allow-list section, a //tmp entry (double-slash
        # idiom), a trailing ## section containing a "Do NOT add" line and a NOTE: line - so we
        # can verify those negative-context entries are NOT reported missing.
        open(os.path.join(tpl, "required-permissions.md"), "w").write(
            "## Needed allow-list entries\n"
            "- `Bash(gh pr *)`\n"
            "- `Bash(zzz-missing *)`\n"
            "- `Write(//tmp/**)`\n"
            "## Guardrails\n"
            "- Do NOT add `Bash(jq *)` just for stack edits\n"
            "- NOTE: `Bash(go *)` is discussed here but not prescribed\n"
        )
        ov = {"ORCHESTRATE_SETTINGS": wired, "ORCHESTRATE_GUARD": guard, "ORCHESTRATE_TEMPLATES_DIR": tpl}
        rc, out = run(["doctor", "--repo", repo], env_overrides=ov)
        check("clean repo -> PASS with HEAD", "clean at HEAD=" in out)
        check("allow-list missing entry -> WARN (not hard fail)", "MISSING" in out and "zzz-missing" in out and rc == 0)
        # The //tmp entry should normalize to /tmp/** and match the settings allow (or just not
        # appear as a false positive if the settings has it). The Do NOT / NOTE lines in the
        # Guardrails section must NOT surface as missing entries.
        check("guardrails section entries NOT reported missing",
              "jq" not in out or "Do NOT" not in out)
        check("NOTE: line entries NOT reported missing", "go *)" not in out or "NOTE" not in out)
        open(os.path.join(repo, "dirt.txt"), "w").write("x")
        rc, out = run(["doctor", "--repo", repo], env_overrides=ov)
        check("dirty repo -> WARN not FAIL (rc0)", "DIRTY" in out and rc == 0)

        # Task 5: up scaffolds artifacts
        art = os.path.join(td, "artifacts"); os.makedirs(art)
        os.makedirs(os.path.join(tpl, "x"), exist_ok=True)
        # Use the real template token syntax: <REPO>, <STACK>, <SPACING_MIN> (no {{...}}).
        open(os.path.join(tpl, "pr-shipper-brief.md"), "w").write(
            "Stack: <STACK>\nRepo: <REPO>\nPacing: <SPACING_MIN> minutes\n")
        floor_dir = os.path.join(td, "floor.d")
        # Add a GitHub remote to the repo fixture so scaffold_artifacts can derive the slug.
        subprocess.run(["git", "-C", repo, "remote", "add", "origin",
                        "https://github.com/testowner/testrepo.git"], check=True)
        upov = dict(ov); upov.update({"ORCHESTRATE_ARTIFACT_DIR": art, "ORCHESTRATE_FLOOR_DIR": floor_dir})
        rc, out = run(["up", "--team", "demo", "--repo", repo], env_overrides=upov)
        # P3-A /tmp-namespacing: all artifacts live under ARTIFACTS/<team>/ (per-team dir),
        # stack drops its <team>- prefix (the dir carries the team identity).
        team_dir = os.path.join(art, "demo")
        stack = os.path.join(team_dir, "stack.json")
        check("up scaffolds <team>/stack.json=[]", os.path.exists(stack) and json.load(open(stack)) == [])
        check("up creates <team>/pr-triage dir", os.path.isdir(os.path.join(team_dir, "pr-triage")))
        check("up creates <team>/adv-review dir", os.path.isdir(os.path.join(team_dir, "adv-review")))
        planner_seed = os.path.join(team_dir, "planner", "proposed.json")
        check("#11 up scaffolds <team>/planner/proposed.json={\"flags\": []}",
              os.path.exists(planner_seed) and json.load(open(planner_seed)) == {"flags": []})

        # #312: `up` OUTSIDE TMUX NOW WORKS - it arms, and the session is fully merge-gated.
        # This is the point of #312 and it replaces the old "refuse outside tmux" contract:
        # tmux is no longer required for anything. The marker keys off $CLAUDE_CODE_SESSION_ID
        # when $TMUX is absent (the guard derives its key the same way, byte for byte), so the
        # Tier-2 merge deny engages exactly as it does under tmux. run() inherits a real
        # CLAUDE_CODE_SESSION_ID from the ambient env; pin an explicit one so the case is
        # deterministic even if the harness is ever run outside a Claude Code session.
        art_notmux = os.path.join(td, "artifacts-notmux"); os.makedirs(art_notmux)
        floor_notmux = os.path.join(td, "floor-notmux"); os.makedirs(floor_notmux)
        upov_notmux = dict(ov)
        upov_notmux.update({"ORCHESTRATE_ARTIFACT_DIR": art_notmux,
                            "ORCHESTRATE_FLOOR_DIR": floor_notmux,
                            "CLAUDE_CODE_SESSION_ID": "harness-notmux-session"})
        rc_nt, out_nt = run(["up", "--team", "demo", "--repo", repo],
                            env_overrides=upov_notmux, tmux=False)
        nt_dir = os.path.join(art_notmux, "demo")
        check("#312 up OUTSIDE tmux succeeds (rc0) - tmux is no longer required",
              rc_nt == 0 and "Traceback" not in out_nt)
        check("#312 up outside tmux ARMS a marker under the ccsid key",
              os.path.exists(os.path.join(floor_notmux, "ccsid_harness_notmux_session")))
        check("#312 up outside tmux reports the session ARMED", "SESSION ARMED" in out_nt)
        check("#312 up outside tmux scaffolds stack.json + pr-triage + adv-review",
              os.path.exists(os.path.join(nt_dir, "stack.json")) and
              os.path.isdir(os.path.join(nt_dir, "pr-triage")) and
              os.path.isdir(os.path.join(nt_dir, "adv-review")))
        # FAIL CLOSED remains: with NEITHER identifier there is no key, so up must still refuse
        # cleanly rather than stand up an ungated team.
        art_nokey = os.path.join(td, "artifacts-nokey"); os.makedirs(art_nokey)
        floor_nokey = os.path.join(td, "floor-nokey"); os.makedirs(floor_nokey)
        upov_nokey = dict(ov)
        upov_nokey.update({"ORCHESTRATE_ARTIFACT_DIR": art_nokey,
                           "ORCHESTRATE_FLOOR_DIR": floor_nokey,
                           "CLAUDE_CODE_SESSION_ID": ""})
        rc_nk, out_nk = run(["up", "--team", "demo", "--repo", repo],
                            env_overrides=upov_nokey, tmux=False)
        check("#312 up with NEITHER $TMUX nor ccsid -> clean rc1, never a raw traceback",
              rc_nk == 1 and "Traceback" not in out_nk and "RuntimeError" not in out_nk)
        check("#312 no-key abort names BOTH identifiers as the reason",
              "$TMUX" in out_nk and "CLAUDE_CODE_SESSION_ID" in out_nk)
        check("#312 no-key abort arms NO marker", os.listdir(floor_nokey) == [])
        check("#312 no-key abort scaffolds NOTHING (fails fast, before scaffolding)",
              not os.path.exists(os.path.join(art_nokey, "demo")))
        brief = open(os.path.join(team_dir, "pr-shipper-brief.md")).read()
        # Verify: brief body contains the owner/name SLUG (derived from the remote), not the
        # raw path. The header comment records the path for diagnostics, so we check the
        # body lines (everything after the first line) for the slug and absence of raw path.
        brief_body = "\n".join(brief.splitlines()[1:])
        check("brief substitutions rendered",
              "testowner/testrepo" in brief_body and
              stack in brief_body and
              "<REPO>" not in brief_body and
              "<STACK>" not in brief_body and
              "<SPACING_MIN>" not in brief_body)
        check("brief body contains slug not raw path",
              "testowner/testrepo" in brief_body and repo not in brief_body)

        # P3-A: two parallel teams must NOT clobber each other (disjoint per-team dirs).
        rc, out = run(["up", "--team", "beta", "--repo", repo], env_overrides=upov)
        beta_stack = os.path.join(art, "beta", "stack.json")
        check("second team gets its own dir", os.path.exists(beta_stack))
        check("first team's stack untouched by second team's up",
              os.path.exists(stack) and json.load(open(stack)) == [])
        check("teams have disjoint triage dirs",
              os.path.isdir(os.path.join(art, "demo", "pr-triage")) and
              os.path.isdir(os.path.join(art, "beta", "pr-triage")))

        # F2(c): up captures whichever ORCHESTRATE_STILLWATER_{KEYFILE,MUSIC,DB} are set
        # in the env at up-time and persists them to <team-dir>/profile.env (0600, eval-able
        # `export K=V` lines) so allocate can read them without re-exporting every session.
        # These are PATHS (not secret material), so 0600 is hygiene, not a secrecy boundary.
        swkey = os.path.join(td, "real.key"); open(swkey, "w").write("K\n")
        swmusic = os.path.join(td, "music")
        swdb = os.path.join(td, "src.db")
        pe_ov = dict(upov)
        pe_ov.update({"ORCHESTRATE_STILLWATER_KEYFILE": swkey,
                      "ORCHESTRATE_STILLWATER_MUSIC": swmusic,
                      "ORCHESTRATE_STILLWATER_DB": swdb})
        rc, out = run(["up", "--team", "swteam", "--repo", repo], env_overrides=pe_ov)
        prof = os.path.join(art, "swteam", "profile.env")
        check("up writes <team-dir>/profile.env when stillwater env is set", rc == 0 and os.path.isfile(prof))
        prof_body = open(prof).read() if os.path.isfile(prof) else ""
        check("profile.env persists KEYFILE/MUSIC/DB as export lines",
              f"export ORCHESTRATE_STILLWATER_KEYFILE={swkey}" in prof_body and
              f"export ORCHESTRATE_STILLWATER_MUSIC={swmusic}" in prof_body and
              f"export ORCHESTRATE_STILLWATER_DB={swdb}" in prof_body)
        check("profile.env is 0600",
              os.path.isfile(prof) and (os.stat(prof).st_mode & 0o777) == 0o600)
        # Only SET keys are persisted; an unset optional key (DB) is omitted, not blank.
        marker_demo = os.path.join(floor_dir, _key(TEST_TMUX))
        if os.path.exists(marker_demo):
            os.remove(marker_demo)
        pe_ov2 = dict(upov)
        pe_ov2.update({"ORCHESTRATE_STILLWATER_KEYFILE": swkey,
                       "ORCHESTRATE_STILLWATER_MUSIC": swmusic})
        pe_ov2.pop("ORCHESTRATE_STILLWATER_DB", None)
        rc, out = run(["up", "--team", "swteam2", "--repo", repo], env_overrides=pe_ov2)
        prof2 = os.path.join(art, "swteam2", "profile.env")
        prof2_body = open(prof2).read() if os.path.isfile(prof2) else ""
        check("absent optional DB key omitted from profile.env",
              "ORCHESTRATE_STILLWATER_KEYFILE" in prof2_body and
              "ORCHESTRATE_STILLWATER_DB" not in prof2_body)
        # up with NO stillwater env still succeeds (profile.env empty or just absent keys).
        marker_demo = os.path.join(floor_dir, _key(TEST_TMUX))
        if os.path.exists(marker_demo):
            os.remove(marker_demo)
        pe_ov3 = dict(upov)
        for k in ("ORCHESTRATE_STILLWATER_KEYFILE", "ORCHESTRATE_STILLWATER_MUSIC",
                  "ORCHESTRATE_STILLWATER_DB"):
            pe_ov3.pop(k, None)
        rc, out = run(["up", "--team", "noenv", "--repo", repo], env_overrides=pe_ov3)
        check("up with no stillwater env still succeeds (rc0)", rc == 0 and "SESSION ARMED" in out)

        # #123: up emits a loud stale-guard WARNING when ORCHESTRATE_BUNDLED_GUARD differs
        # from the deployed ORCHESTRATE_GUARD, but still exits 0 (loud-non-fatal design).
        # When they match, up is quiet (no WARNING block).
        #
        # Approach: use ORCHESTRATE_BUNDLED_GUARD to point at an alternate file, and
        # ORCHESTRATE_GUARD at the existing stub guard (`guard`). A stale "bundle" (different
        # content) triggers the warning; an identical "bundle" (copy of the deployed) does not.
        stale_bundle = os.path.join(td, "stale_bundle.sh")
        open(stale_bundle, "w").write("#!/bin/sh\n# stale bundled guard (different)\nexit 0\n")
        os.chmod(stale_bundle, 0o755)
        fresh_bundle = os.path.join(td, "fresh_bundle.sh")
        import shutil as _shutil
        _shutil.copy2(guard, fresh_bundle)

        marker_demo = os.path.join(floor_dir, _key(TEST_TMUX))
        if os.path.exists(marker_demo):
            os.remove(marker_demo)
        stale_ov = dict(upov); stale_ov["ORCHESTRATE_BUNDLED_GUARD"] = stale_bundle
        rc, out = run(["up", "--team", "stale_guard_team", "--repo", repo], env_overrides=stale_ov)
        check("#123: up warns (stale bundle) - loud WARNING block in output", "WARNING: STALE FLOOR GUARD" in out)
        check("#123: up warns (stale bundle) - names the configure remedy", "configure --apply" in out)
        check("#123: up warns (stale bundle) - guard is live without a restart",
              "live on the next Bash call" in out
              and "only if configure changed the hook wiring" in out and "RESTART" not in out)
        check("#123: up warns (stale bundle) - still exits 0 (non-fatal)", rc == 0)
        check("#123: up warns (stale bundle) - still arms session (SESSION ARMED)", "SESSION ARMED" in out)

        marker_demo = os.path.join(floor_dir, _key(TEST_TMUX))
        if os.path.exists(marker_demo):
            os.remove(marker_demo)
        fresh_ov = dict(upov); fresh_ov["ORCHESTRATE_BUNDLED_GUARD"] = fresh_bundle
        rc, out = run(["up", "--team", "fresh_guard_team", "--repo", repo], env_overrides=fresh_ov)
        check("#123: up quiet (matching bundle) - no WARNING block", "WARNING: STALE FLOOR GUARD" not in out)
        check("#123: up quiet (matching bundle) - exits 0", rc == 0)
        check("#123: up quiet (matching bundle) - arms session", "SESSION ARMED" in out)

        # #10: check_slack_channel() is a FORMAT-only, WARN-level, optional doctor check.
        # It reads ORCHESTRATE_SLACK_CHANNEL from env; it NEVER returns FAIL (the channel is
        # optional and must not block doctor/up). The healthy wired+guard fixture means doctor
        # overall is rc0, so the per-line status is what we assert. The slack line is identified
        # by the ORCHESTRATE_SLACK_CHANNEL token the _emit message carries.
        def slack_line(out):
            for ln in out.splitlines():
                if "ORCHESTRATE_SLACK_CHANNEL" in ln and ln.lstrip().startswith("["):
                    return ln
            return ""

        sov = {"ORCHESTRATE_SETTINGS": wired, "ORCHESTRATE_GUARD": guard}
        # Absent (empty -> treated as unset) -> WARN, terminal-only, doctor still rc0.
        rc, out = run(["doctor"], env_overrides={**sov, "ORCHESTRATE_SLACK_CHANNEL": ""})
        ln = slack_line(out)
        check("slack: absent -> WARN", "[WARN" in ln and "terminal-only" in ln)
        check("slack: absent -> doctor not hard-fail (rc0)", rc == 0)
        # F3-C-4 wiring: with the var absent, a slack WARN line MUST appear in doctor output -
        # proves check_slack_channel() is actually wired into cmd_doctor.
        check("slack: cmd_doctor wiring -> WARN line present when absent", ln != "")
        # Malformed ids (fail [A-Z][A-Z0-9]{5,}) -> WARN, never FAIL.
        for bad in ("123", "abc", "C12", "c0b8y401qr2", "C0B8Y/01QR2", "C0B8 401QR2"):
            rc, out = run(["doctor"], env_overrides={**sov, "ORCHESTRATE_SLACK_CHANNEL": bad})
            ln = slack_line(out)
            check(f"slack: malformed {bad!r} -> WARN", "[WARN" in ln and "well-formed" in ln)
            check(f"slack: malformed {bad!r} -> never FAIL", "[FAIL" not in ln and rc == 0)
        # Well-formed ids -> PASS.
        for good in ("C0B8Y401QR2", "G12345", "D0ABCDE", "W0B8Y401"):
            rc, out = run(["doctor"], env_overrides={**sov, "ORCHESTRATE_SLACK_CHANNEL": good})
            ln = slack_line(out)
            check(f"slack: well-formed {good!r} -> PASS", "[PASS" in ln)
            check(f"slack: well-formed {good!r} -> rc0", rc == 0)
        # Never FAIL regardless of value: no slack line ever emits a FAIL status.
        for val in ("", "x", "123", "C0B8Y401QR2"):
            rc, out = run(["doctor"], env_overrides={**sov, "ORCHESTRATE_SLACK_CHANNEL": val})
            check(f"slack: value {val!r} -> slack check never FAIL", "[FAIL" not in slack_line(out))

        # #89: check_slack_bot_user_id() mirrors the channel check - FORMAT-only, WARN-level,
        # optional, NEVER FAIL. Its line is identified by the ORCHESTRATE_SLACK_BOT_USER_ID token.
        def bot_line(out):
            for ln in out.splitlines():
                if "ORCHESTRATE_SLACK_BOT_USER_ID" in ln and ln.lstrip().startswith("["):
                    return ln
            return ""
        rc, out = run(["doctor"], env_overrides={**sov, "ORCHESTRATE_SLACK_BOT_USER_ID": ""})
        bln = bot_line(out)
        check("#89 bot-id: absent -> WARN (text-sentinel fallback)", "[WARN" in bln and "text sentinel" in bln)
        check("#89 bot-id: cmd_doctor wiring -> line present when absent", bln != "")
        check("#89 bot-id: absent -> doctor rc0", rc == 0)
        for bad in ("123", "abc", "U12", "u0bb8nueere", "U0BB/NUEERE", "U0BB NUEERE"):
            rc, out = run(["doctor"], env_overrides={**sov, "ORCHESTRATE_SLACK_BOT_USER_ID": bad})
            bln = bot_line(out)
            check(f"#89 bot-id: malformed {bad!r} -> WARN, never FAIL", "[WARN" in bln and "[FAIL" not in bln and rc == 0)
        for good in ("U0BB8NUEERE", "W0B8Y401", "U12345"):
            rc, out = run(["doctor"], env_overrides={**sov, "ORCHESTRATE_SLACK_BOT_USER_ID": good})
            check(f"#89 bot-id: well-formed {good!r} -> PASS", "[PASS" in bot_line(out) and rc == 0)

        # F2-B-2: ORCHESTRATE_SLACK_CHANNEL is NOT in PROFILE_ENV_KEYS, so `up` must NOT
        # write it to the team artifact dir's profile.env. Set it (and a stillwater key so
        # profile.env is actually written) then inspect the file content.
        marker_slack = os.path.join(floor_dir, _key(TEST_TMUX))
        if os.path.exists(marker_slack):
            os.remove(marker_slack)
        slack_up_ov = dict(upov)
        slack_up_ov.update({"ORCHESTRATE_STILLWATER_KEYFILE": swkey,
                            "ORCHESTRATE_SLACK_CHANNEL": "C0B8Y401QR2"})
        rc, out = run(["up", "--team", "slackteam", "--repo", repo], env_overrides=slack_up_ov)
        slack_prof = os.path.join(art, "slackteam", "profile.env")
        slack_prof_body = open(slack_prof).read() if os.path.isfile(slack_prof) else ""
        check("slack: up succeeded with channel set (rc0)", rc == 0 and os.path.isfile(slack_prof))
        check("slack: ORCHESTRATE_SLACK_CHANNEL NOT written to team profile.env (F2-B-2)",
              "ORCHESTRATE_SLACK_CHANNEL" not in slack_prof_body and "C0B8Y401QR2" not in slack_prof_body)

        # P3-A: an invalid --team (path-escape / separators) is rejected cleanly, no dir made.
        rc, out = run(["up", "--team", "a/b", "--repo", repo], env_overrides=upov)
        check("up rejects --team with a slash (no traceback)",
              rc != 0 and "Traceback" not in out and not os.path.isdir(os.path.join(art, "a")))
        rc, out = run(["up", "--team", "..", "--repo", repo], env_overrides=upov)
        check("up rejects --team '..' (no traceback)", rc != 0 and "Traceback" not in out)
        rc, out = run(["up", "--team=-rf", "--repo", repo], env_overrides=upov)
        check("up rejects leading-dash --team (no traceback)",
              rc != 0 and "Traceback" not in out and not os.path.isdir(os.path.join(art, "-rf")))

        # Task 6: up arms THIS session's keyed marker + armed self-test.
        # Reset any marker left by Task 5's `up` so this task tests arming from clean.
        marker = os.path.join(floor_dir, _key(TEST_TMUX))
        if os.path.exists(marker):
            os.remove(marker)
        rc, out = run(["up", "--team", "demo", "--repo", repo], env_overrides=upov)
        check("up arms the keyed marker on success", rc == 0 and os.path.exists(marker) and "SESSION ARMED" in out)
        check("marker has a header", "team: demo" in open(marker).read())
        check("marker records tmux", "tmux:" in open(marker).read())
        os.remove(marker)
        # #312 (REPLACES the old "up refuses without $TMUX" contract - tmux is no longer required):
        # with $TMUX empty, up ARMS under the ccsid key and the session is fully merge-gated. The
        # invariant that still matters, and the reason this case survives: it must NOT arm under
        # the TMUX-derived key: a real $TMUX is a socket path, so the two never alias, and a
        # non-tmux session must never read or clobber a tmux session's marker.
        _upov_ccsid = dict(upov); _upov_ccsid["CLAUDE_CODE_SESSION_ID"] = "arm-case-session"
        rc, out = run(["up", "--team", "demo", "--repo", repo], env_overrides=_upov_ccsid, tmux=False)
        _ccsid_marker = os.path.join(floor_dir, "ccsid_arm_case_session")
        check("#312 up without $TMUX ARMS under the ccsid key (rc0)",
              rc == 0 and os.path.exists(_ccsid_marker))
        check("#312 up without $TMUX does NOT arm under the tmux key (schemes never alias)",
              not os.path.exists(marker))
        os.remove(_ccsid_marker)
        openguard = os.path.join(td, "openguard.sh"); write_stub_guard(openguard, selftest_rc=0)
        open(openguard, "w").write("#!/usr/bin/env bash\n[ \"$1\" = \"--self-test\" ] && exit 0\nexit 0\n")
        os.chmod(openguard, 0o755)
        failov = dict(upov); failov["ORCHESTRATE_GUARD"] = openguard
        rc, out = run(["up", "--team", "demo", "--repo", repo], env_overrides=failov)
        check("fail-open guard -> up ABORTS (rc1)", rc == 1 and "failing open" in out)
        check("fail-open -> keyed marker REMOVED (no half-armed session)", not os.path.exists(marker))
        check("fail-open inside tmux -> no stale-guard hint (that cause needs $TMUX unset)",
              "LIKELY CAUSE (#312)" not in out)
        # The same abort OUTSIDE tmux, with a PRE-#312 guard: it keys off $TMUX only, so it denies
        # Tier-1 but cannot see the ccsid-keyed marker. `up` must say the guard is stale, and that
        # the fix is a redeploy plus a re-run, with a restart only if the hook wiring changed.
        oldguard = os.path.join(td, "oldguard.sh"); write_stub_guard(oldguard, selftest_rc=0)
        _old_src = open(oldguard).read()
        _tier1 = "if 'pulls/' in cmd"
        assert _old_src.count(_tier1) == 1, "stub guard shape changed; update the pre-#312 stub"
        open(oldguard, "w").write(_old_src.replace(
            _tier1, "import os\nif not os.environ.get('TMUX'):\n    sys.exit(0)\n" + _tier1))
        oldov = dict(_upov_ccsid); oldov["ORCHESTRATE_GUARD"] = oldguard
        rc, out = run(["up", "--team", "demo", "--repo", repo], env_overrides=oldov, tmux=False)
        check("#312 pre-#312 guard outside tmux -> up ABORTS (rc1) and names the stale guard",
              rc == 1 and "armed self-test FAILED" in out and "LIKELY CAUSE (#312)" in out)
        check("#312 stale-guard hint -> redeploy, then re-run `up`",
              "(redeploys the guard), then re-run `up`" in out)
        check("#312 stale-guard hint -> restart only if the hook wiring changed",
              "(restart the session only if configure changed the hook wiring)" in out
              and "RESTART" not in out)
        check("#312 stale-guard abort -> ccsid marker REMOVED", not os.path.exists(_ccsid_marker))

        # Task 7: down removes ONLY this session's key, LEAVES foreign, GCs stale tombstones
        os.makedirs(floor_dir, exist_ok=True)
        open(marker, "w").write("x")                                   # my fresh marker
        foreign = os.path.join(floor_dir, _key("/tmp/tmux-501/other,9,9"))
        open(foreign, "w").write("y")                                  # another live session
        stale = os.path.join(floor_dir, _key("/tmp/tmux-501/dead,8,8"))
        open(stale, "w").write("z")                                    # a crashed-session tombstone
        old = time.time() - 200 * 3600                                 # > 72h
        os.utime(stale, (old, old))
        downov = {"ORCHESTRATE_FLOOR_DIR": floor_dir}
        rc, out = run(["down"], env_overrides=downov)                  # runs with TEST_TMUX
        check("down removes my keyed marker", rc == 0 and not os.path.exists(marker) and "marker removed" in out)
        check("down LEAVES a foreign live marker", os.path.exists(foreign))
        check("down GCs a stale tombstone", not os.path.exists(stale))
        rc, out = run(["down"], env_overrides=downov)
        check("down is idempotent (my marker already gone)", rc == 0 and "already disarmed" in out)
        check("down prints the teardown checklist", "shutdown_request" in out and "terminated" in out)
        check("down teardown drops the old TeamDelete step", "refuses while a member is alive" not in out)
        check("down teardown notes the implicit team", "implicit" in out)
        check("down teardown states shutdown ONCE (no-spam, #143)", "ONCE" in out)
        check("down teardown orders wait-terminated BEFORE worktree removal (#143)", "BEFORE removing" in out)

        # TTL clamp: a non-positive ORCHESTRATE_FLOOR_TTL_HOURS must NOT make GC delete a
        # FRESH foreign marker (the cardinal P3-A cross-session-disarm sin). With the clamp,
        # TTL=0/negative falls back to 72h, so a fresh foreign marker survives `down`.
        live_foreign = os.path.join(floor_dir, _key("/tmp/tmux-501/live,3,3"))
        open(live_foreign, "w").write("live")
        rc, out = run(["down"], env_overrides={"ORCHESTRATE_FLOOR_DIR": floor_dir,
                                               "ORCHESTRATE_FLOOR_TTL_HOURS": "0"})
        check("ttl-clamp: TTL=0 down does NOT disarm a fresh foreign session", os.path.exists(live_foreign))
        rc, out = run(["down"], env_overrides={"ORCHESTRATE_FLOOR_DIR": floor_dir,
                                               "ORCHESTRATE_FLOOR_TTL_HOURS": "-5"})
        check("ttl-clamp: TTL=-5 down does NOT disarm a fresh foreign session", os.path.exists(live_foreign))

        # down releases this session's resource leases (best-effort integration)
        res_state = os.path.join(td, "resources.json")
        json.dump({"version":1,"leases":[
            {"id":"demo/impl","session":"demo","teammate":"impl","profile":"generic",
             "created":"2000-01-01T00:00:00Z","ttl_hours":72,"marker_key":"",
             "resources":{"port":{"kind":"port","value":2099},"data_dir":{"kind":"dir","value":td}},
             "env":{},"env_file":None,"meta":{}}]}, open(res_state,"w"))
        rc, out = run(["down","--team","demo"], env_overrides={"ORCHESTRATE_FLOOR_DIR": floor_dir,
                                                               "ORCHESTRATE_RESOURCES_FILE": res_state})
        remaining = json.load(open(res_state))["leases"]
        check("down released the demo session's lease", all(lease["session"]!="demo" for lease in remaining))

        # Misconfigured FLOOR_DIR (a regular file, not a dir): up and down must abort/skip
        # cleanly (no raw traceback). Sweeps the too-narrow-except class.
        floor_file = os.path.join(td, "floor-is-a-file")
        open(floor_file, "w").write("oops")
        rc, out = run(["down"], env_overrides={"ORCHESTRATE_FLOOR_DIR": floor_file})
        check("misconfig: down with file-FLOOR_DIR exits clean (no traceback)",
              rc == 0 and "Traceback" not in out and "already disarmed" in out)
        upfile_ov = dict(ov); upfile_ov.update({"ORCHESTRATE_ARTIFACT_DIR": art, "ORCHESTRATE_FLOOR_DIR": floor_file})
        rc, out = run(["up", "--team", "demo", "--repo", repo], env_overrides=upfile_ov)
        check("misconfig: up with file-FLOOR_DIR aborts clean (no traceback)",
              rc == 1 and "Traceback" not in out and "cannot arm the floor marker" in out)

        # #25: pre-teardown dirty-worktree scan (WARN-and-proceed, never refuse). A marker
        # that records a `repo:` makes `down` scan every worktree of that repo and warn on
        # uncommitted work, so the lead does not `make remove-worktree` over it. The HEAD-vs-
        # arm-SHA gate from the original issue is INTENTIONALLY absent (HEAD is meant to
        # advance; a SHA-equality gate would refuse every legitimate teardown).
        os.makedirs(floor_dir, exist_ok=True)
        # Use a DEDICATED fresh repo (NOT the shared `repo`, which an earlier test dirtied
        # with an untracked dirt.txt): the scan covers the primary worktree too, so the
        # clean-case fixture must have EVERY worktree clean.
        repo25 = os.path.join(td, "repo25"); os.makedirs(repo25)
        subprocess.run(["git", "-C", repo25, "init", "-q"], check=True)
        subprocess.run(["git", "-C", repo25, "-c", "user.email=t@t", "-c", "user.name=t",
                        "commit", "-q", "--allow-empty", "-m", "init"], check=True)
        wt = os.path.join(td, "wt-feat25")
        subprocess.run(["git", "-C", repo25, "worktree", "add", "-q", "-b", "feat25", wt], check=True)
        repo_marker = (f"orchestrate session\nteam: demo\nrepo: {repo25}\nhead: dead123\n")
        open(marker, "w").write(repo_marker)
        rc, out = run(["down"], env_overrides={"ORCHESTRATE_FLOOR_DIR": floor_dir})
        check("#25 down: clean worktrees -> no dirty-worktree WARNING, proceeds (rc0)",
              rc == 0 and "uncommitted work in these worktrees" not in out and not os.path.exists(marker))
        # Dirty the worktree, re-arm the marker, tear down again: WARN names it, still proceeds.
        open(os.path.join(wt, "stray.txt"), "w").write("uncommitted")
        open(marker, "w").write(repo_marker)
        rc, out = run(["down"], env_overrides={"ORCHESTRATE_FLOOR_DIR": floor_dir})
        check("#25 down: dirty worktree -> WARNS naming it, still proceeds (rc0, marker removed)",
              rc == 0 and "uncommitted work in these worktrees" in out and wt in out
              and not os.path.exists(marker) and "Traceback" not in out)
        subprocess.run(["git", "-C", repo25, "worktree", "remove", "--force", wt],
                       capture_output=True)

    # P3-G: doctor scans the settings cascade for merge-gate SHADOW rules. The Tier-2
    # merge gate works by OMITTING the squash-merge command from the allow-list so CC
    # prompts the human; CC UNIONS the allow-list across the cascade, so a single blanket
    # rule anywhere silently re-grants merge. doctor must FAIL LOUDLY (rc1 + name file+rule).
    # All trigger strings live in JSON fixtures the harness writes (read from files, never
    # on a command line), per the orchestrate test-driving rule.
    MERGE_LITERAL = "gh pr " + "merge"  # avoid the literal triple on any source line scanned by tools
    with tempfile.TemporaryDirectory() as td:
        guard = os.path.join(td, "guard.sh"); write_stub_guard(guard, selftest_rc=0)
        wired = os.path.join(td, "wired.json")
        json.dump({"teammateMode": "tmux", "env": {"CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS": "1"},
                   "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [
                       {"type": "command", "command": 'bash "$HOME/.claude/scripts/orchestrate-guard.sh"'}]}]}},
                  open(wired, "w"))
        base_ov = {"ORCHESTRATE_SETTINGS": wired, "ORCHESTRATE_GUARD": guard}

        def write_settings(path, allow):
            json.dump({"permissions": {"allow": allow}}, open(path, "w"))

        def doctor_with_cascade(files):
            ov = dict(base_ov)
            ov["ORCHESTRATE_SETTINGS_FILES"] = ":".join(files)
            return run(["doctor"], env_overrides=ov)

        # Clean cascade: no shadow -> doctor passes (rc0), no shadow warning.
        f_clean = os.path.join(td, "clean.json")
        write_settings(f_clean, ["Bash(gh pr view:*)", "Bash(gh pr comment:*)",
                                 "Bash(gh pr list)", "Bash(gh pr diff *)",
                                 "Bash(git push:*)", "Read(*)", "Bash(go test *)"])
        rc, out = doctor_with_cascade([f_clean])
        check("p3g: clean cascade -> doctor rc0", rc == 0)
        check("p3g: clean cascade -> no shadow reported", "SHADOW" not in out)

        # MUST-FLAG: every one of these Bash allow-rule patterns grants the merge command
        # via a BROADER grant (not merge-scoped), so each must make doctor FAIL (rc1) and
        # name both the file and the offending rule. The 'merge' literal is assembled from
        # MERGE_LITERAL pieces so no source line here carries the triple.
        # NOTE: the merge-SCOPED patterns (exact `gh pr merge`, `gh pr merge *`,
        # `gh pr merge:*`, `gh pr merge --squash`) are NOT in this list - they are the
        # sanctioned allow-list entry and belong in must_not_flag below.
        ME = "merge"  # piece for assembling boundary/partial-word patterns off the triple
        must_flag = [
            # boundary wildcards broader than merge ('gh pr:*' / 'gh pr *' grant ALL subcommands)
            ("gh pr:*", "gh pr:*"),
            ("gh pr *", "gh pr *"),
            ("gh:*", "gh:*"),
            ("gh *", "gh *"),
            # plain (no-space) prefix, including mid-word truncations of 'merge':
            # these use a plain glob that is NOT a recognised merge-scoped boundary tail,
            # so they remain shadows even though they happen to match merge invocations.
            ("gh pr merg*", "gh pr " + ME[:-1] + "*"),
            ("gh pr mer*", "gh pr " + ME[:-2] + "*"),
            ("gh pr me*", "gh pr " + ME[:-3] + "*"),
            ("gh pr m*", "gh pr " + ME[:-4] + "*"),
            ("gh pr*", "gh pr*"),
            ("gh p*", "gh p*"),
            ("gh*", "gh*"),
            ("g*", "g*"),
            # bare 'gh pr' prefix (no wildcard): grants all 'gh pr ...' subcommands, not merge-only
            ("gh pr bare", "gh pr"),
            # leading / infix glob ('*' anywhere matches any run incl. spaces)
            ("star", "*"),
            ("* merge", "* " + ME),
            ("* pr merge", "* pr " + ME),
            ("gh * merge", "gh * " + ME),
            ("gh*merge", "gh*" + ME),
        ]
        for label, pat in must_flag:
            fsh = os.path.join(td, "shadow.json")
            rule = f"Bash({pat})"
            write_settings(fsh, ["Bash(gh pr view:*)", rule, "Read(*)"])
            rc, out = doctor_with_cascade([fsh])
            check(f"p3g: shadow {label!r} -> doctor rc1", rc == 1)
            check(f"p3g: shadow {label!r} -> names the file", fsh in out)
            check(f"p3g: shadow {label!r} -> names the offending rule", rule in out)

        # Multi-file: shadow in file 2 of 3 is caught, and the RIGHT file is named.
        f1 = os.path.join(td, "casc1.json"); write_settings(f1, ["Bash(gh pr view:*)"])
        f2 = os.path.join(td, "casc2.json"); write_settings(f2, ["Bash(gh pr:*)"])
        f3 = os.path.join(td, "casc3.json"); write_settings(f3, ["Read(*)"])
        rc, out = doctor_with_cascade([f1, f2, f3])
        check("p3g: multi-file shadow in file 2 -> rc1", rc == 1)
        check("p3g: multi-file names the offending file (f2)", f2 in out)
        check("p3g: multi-file does NOT blame the clean file (f1)", f1 not in out)

        # MUST-NOT-FLAG: none of these shadow the merge gate, so doctor must PASS (rc0)
        # with NO shadow reported. This includes:
        #   (a) rules that don't grant merge at all (different subcommands, non-Bash, etc.)
        #   (b) merge-SCOPED rules: exact `gh pr merge`, `gh pr merge *`, `gh pr merge:*`,
        #       and merge-specific invocations like `gh pr merge --squash`. These are the
        #       new sanctioned allow-list entry - the floor deny backstops them in a marker
        #       session, so they are NOT shadows. Each is checked in isolation so a single
        #       false positive is pinpointed by its label.
        PR = "gh pr "
        must_not_flag = [
            # ---- merge-SCOPED: sanctioned allow-list entries (NEW #105 policy) ----
            # exact bare merge target: grants merge or merge + any args
            ("merge exact", MERGE_LITERAL),
            # exact merge with merge-own flags: grants only that specific invocation
            ("merge exact --squash", MERGE_LITERAL + " --squash"),
            ("merge exact --rebase", MERGE_LITERAL + " --rebase"),
            # boundary-star: grants merge + at least one arg (the /merge-pr working form)
            ("merge *", MERGE_LITERAL + " *"),
            # boundary-colon-star: alternate boundary form
            ("merge:*", MERGE_LITERAL + ":*"),
            # ---- non-merge subcommands: different or unrelated ----
            ("gh pr view:*", PR + "view:*"),
            ("gh pr comment:*", PR + "comment:*"),
            ("gh pr list", PR + "list"),
            ("gh pr diff *", PR + "diff *"),
            ("gh pr review:*", PR + "review:*"),
            ("gh project *", "gh project *"),
            ("git push:*", "git " + "push:*"),
            # boundary wildcard whose prefix is a different / partial word
            ("gh pr m:*", PR + ME[0] + ":*"),
            ("gh pr merge-queue:*", PR + ME + "-queue:*"),
            # non-Bash rules cannot grant a Bash command
            ("Read(*)", None),
            ("Edit(*)", None),
            # quoted / space-padded specifiers: CC matches the specifier literally against
            # a command that carries no quotes/leading-space, so these do NOT grant the
            # bare target. They MUST NOT be normalized into a flag.
            ("quoted", None),
            ("single-quoted", None),
            ("leading-space", None),
            ("trailing-space", None),
        ]
        # The quoted/padded specifiers below embed the actual merge specifier text
        # (assembled from pieces) INSIDE the Bash(...) wrapper, never on a command line.
        quoted_rules = {
            "quoted": 'Bash("' + PR + ME + '")',
            "single-quoted": "Bash('gh pr:*')",
            "leading-space": "Bash( gh pr:*)",
            "trailing-space": "Bash(gh pr:* )",
        }
        for label, pat in must_not_flag:
            if label in quoted_rules:
                rule = quoted_rules[label]
            elif pat is None:
                rule = f"{label}"  # already a full rule string (Read(*) / Edit(*))
            else:
                rule = f"Bash({pat})"
            f_one = os.path.join(td, "notflag.json")
            write_settings(f_one, ["Bash(gh pr view:*)", rule, "Read(*)"])
            rc, out = doctor_with_cascade([f_one])
            check(f"p3g: not-flag {label!r} -> doctor rc0", rc == 0)
            check(f"p3g: not-flag {label!r} -> no shadow reported", "SHADOW" not in out)

        # And all of them together in one cascade still pass (no aggregate false positive).
        f_fp = os.path.join(td, "fp.json")
        all_notflag = []
        for label, pat in must_not_flag:
            if label in quoted_rules:
                all_notflag.append(quoted_rules[label])
            elif pat is None:
                all_notflag.append(label)
            else:
                all_notflag.append(f"Bash({pat})")
        write_settings(f_fp, all_notflag + ["Write(//tmp/**)"])
        rc, out = doctor_with_cascade([f_fp])
        check("p3g: false-positive guards -> doctor rc0", rc == 0)
        check("p3g: false-positive guards -> no shadow reported", "SHADOW" not in out)

        # Empty / absent allow list -> no rules -> pass.
        f_empty = os.path.join(td, "empty.json"); write_settings(f_empty, [])
        f_noperm = os.path.join(td, "noperm.json"); json.dump({"env": {}}, open(f_noperm, "w"))
        rc, out = doctor_with_cascade([f_empty, f_noperm])
        check("p3g: empty/absent allow -> doctor rc0", rc == 0)

        # allow not a list (malformed shape) -> treated as no rules, no crash.
        f_badshape = os.path.join(td, "badshape.json")
        json.dump({"permissions": {"allow": "Bash(gh pr:*)"}}, open(f_badshape, "w"))
        rc, out = doctor_with_cascade([f_badshape])
        check("p3g: allow-not-a-list -> rc0 (no crash, no shadow)",
              rc == 0 and "Traceback" not in out)

        # permissions is null -> grants nothing, must NOT crash with AttributeError.
        f_permnull = os.path.join(td, "permnull.json")
        json.dump({"permissions": None}, open(f_permnull, "w"))
        rc, out = doctor_with_cascade([f_permnull])
        check("p3g: permissions=null -> rc0 (no crash, no shadow)",
              rc == 0 and "Traceback" not in out)

        # top-level JSON is an array (not an object) -> grants nothing, no crash.
        f_toparr = os.path.join(td, "toparr.json")
        json.dump(["Bash(gh pr:*)"], open(f_toparr, "w"))
        rc, out = doctor_with_cascade([f_toparr])
        check("p3g: top-level array -> rc0 (no crash, no shadow)",
              rc == 0 and "Traceback" not in out)

        # Fault tolerance: a malformed/odd FIRST file must NOT abort the scan and hide a
        # genuine shadow in a LATER file. file1 is malformed JSON (an error), file2 has a
        # real 'gh pr:*' shadow -> doctor must still rc1 AND name file2's shadow.
        f_bad1 = os.path.join(td, "fault1.json")
        open(f_bad1, "w").write("{not valid json")
        f_good2 = os.path.join(td, "fault2.json"); write_settings(f_good2, ["Bash(gh pr:*)"])
        rc, out = doctor_with_cascade([f_bad1, f_good2])
        check("p3g: bad file1 does not hide shadow in file2 -> rc1",
              rc == 1 and "Traceback" not in out)
        check("p3g: bad file1 + shadow file2 -> names the shadow file2", f_good2 in out)

        # Fault tolerance variant: a non-dict (array) FIRST file must not hide file2 shadow.
        f_arr1 = os.path.join(td, "fault_arr1.json"); json.dump([1, 2], open(f_arr1, "w"))
        f_good3 = os.path.join(td, "fault3.json"); write_settings(f_good3, ["Bash(gh pr:*)"])
        rc, out = doctor_with_cascade([f_arr1, f_good3])
        check("p3g: array file1 does not hide shadow in file2 -> rc1",
              rc == 1 and "Traceback" not in out and f_good3 in out)

        # Missing file in the cascade is skipped silently (not a problem).
        f_missing = os.path.join(td, "does-not-exist.json")
        rc, out = doctor_with_cascade([f_clean, f_missing])
        check("p3g: missing cascade file skipped (rc0, no traceback)",
              rc == 0 and "Traceback" not in out)

        # Malformed JSON in a cascade file -> reported as a doctor problem (rc1), no crash.
        f_malformed = os.path.join(td, "malformed.json")
        open(f_malformed, "w").write("{not valid json")
        rc, out = doctor_with_cascade([f_clean, f_malformed])
        check("p3g: malformed JSON cascade file -> rc1 (reported, no traceback)",
              rc == 1 and "Traceback" not in out and f_malformed in out)

    # Key-contract: the guard's bash sanitization must equal setup's python one, for an
    # ASCII sample AND a multibyte one, under BOTH the ambient locale and LC_ALL=C. The
    # guard uses `LC_ALL=C tr` (byte-mode), so the bash side here mirrors that exactly.
    for sample in ("/tmp/tmux-501/default,12345,0", "/tmp/tmux-café/sock,7,0"):
        for locale_env in ({}, {"LC_ALL": "C"}):
            env = dict(os.environ); env.update(locale_env)
            bash_key = subprocess.run(
                ["bash", "-c", "printf '%s' \"$1\" | LC_ALL=C tr -c 'A-Za-z0-9' '_'", "_", sample],
                capture_output=True, text=True, timeout=5, env=env).stdout
            label = f"key-contract: bash==python for {sample!r} (LC_ALL={locale_env.get('LC_ALL','ambient')})"
            check(label, bash_key == _key(sample))

    # configure: consent-based settings.json wiring (floor hook + missing allow-list entries)
    # AND the #30 guard-deploy (copy the bundled guard to the stable GUARD path).
    with tempfile.TemporaryDirectory() as td:
        ctpl = os.path.join(td, "templates"); os.makedirs(ctpl)
        open(os.path.join(ctpl, "required-permissions.md"), "w").write(
            "## Needed allow-list entries\n- `Bash(gh pr view *)`\n- `Bash(go test *)`\n"
            "## Guardrails\n- NOTE: `Bash(go *)` not prescribed\n")
        cs = os.path.join(td, "settings.json")
        json.dump({"permissions": {"allow": ["Bash(gh pr view *)"]}}, open(cs, "w"))
        # #30 guard-deploy fixtures: a fake BUNDLED guard source + an (initially absent) dest, so
        # configure's guard deploy operates on temp files, NEVER the real ~/.claude guard.
        cbundle = os.path.join(td, "bundled-guard.sh"); write_stub_guard(cbundle)
        cdest = os.path.join(td, "deployed", "orchestrate-guard.sh")
        # #133 helper-deploy isolation: point the helper SOURCE at the real bundled scripts/ dir and
        # the helper DEST at a temp dir, so configure's helper deploy operates on temp files and
        # NEVER touches the real ~/.claude/scripts. Without these overrides the deploy would default
        # to ~/.claude/scripts and mutate the operator's real environment during the test.
        cscripts = os.path.join(td, "deployed-scripts")
        cbundle_scripts = os.path.dirname(SCRIPT)  # the real scripts/ dir (has all bundled helpers)
        # Pin the shadow-narrowing cascade scan to THIS fixture (cs) so configure's
        # cascade-wide narrowing never reaches the real ~/.claude cascade.
        cov = {"ORCHESTRATE_SETTINGS": cs, "ORCHESTRATE_TEMPLATES_DIR": ctpl,
               "ORCHESTRATE_SETTINGS_FILES": cs,
               "ORCHESTRATE_GUARD": cdest, "ORCHESTRATE_BUNDLED_GUARD": cbundle,
               "ORCHESTRATE_SCRIPTS_DIR": cscripts, "ORCHESTRATE_BUNDLED_SCRIPTS_DIR": cbundle_scripts}
        rc, out = run(["configure"], env_overrides=cov)
        check("configure dry-run previews hook + missing entry + guard DEPLOY, writes NOTHING",
              rc == 0 and "PreToolUse" in out and "Bash(go test *)" in out and "DEPLOY the floor guard" in out
              and json.load(open(cs)).get("hooks") is None and not os.path.exists(cdest))
        rc, out = run(["configure", "--apply", "--yes"], env_overrides=cov)
        s = json.load(open(cs))
        hookok = any(b.get("matcher") == "Bash" and any("orchestrate-guard.sh" in h.get("command", "")
                     for h in b.get("hooks", [])) for b in s.get("hooks", {}).get("PreToolUse", []))
        check("configure --apply wires the floor hook + backs up", rc == 0 and hookok and os.path.exists(cs + ".bak"))
        check("configure --apply adds the missing allow entry + keeps the existing one",
              "Bash(go test *)" in s["permissions"]["allow"] and "Bash(gh pr view *)" in s["permissions"]["allow"])
        check("configure does NOT add NOTE: lines as allow entries", "Bash(go *)" not in s["permissions"]["allow"])
        # #30: the bundled guard was DEPLOYED to the stable path, byte-identical + executable.
        guard_deployed = (os.path.isfile(cdest)
                          and open(cdest, "rb").read() == open(cbundle, "rb").read()
                          and bool(os.stat(cdest).st_mode & 0o111))
        check("#30: configure --apply deploys the bundled guard to the stable path (executable)", guard_deployed)
        rc, out = run(["configure", "--apply", "--yes"], env_overrides=cov)
        check("configure is idempotent once configured (no add, no narrow, guard matches)",
              rc == 0 and "already has the floor hook" in out and "NARROW" not in out
              and "DEPLOY the floor guard" not in out and "REFRESH" not in out)
        # #30: a STALE deployed guard (differs from the bundle) is detected + REFRESHED on --apply.
        open(cdest, "w").write("#!/bin/sh\nexit 1\n# drifted\n")
        rc, out = run(["configure"], env_overrides=cov)
        check("#30: configure detects a STALE deployed guard (REFRESH preview, no write)",
              rc == 0 and "REFRESH" in out and open(cdest).read().startswith("#!/bin/sh\nexit 1"))
        rc, out = run(["configure", "--apply", "--yes"], env_overrides=cov)
        check("#30: configure --apply REFRESHES a stale deployed guard back to the bundle",
              open(cdest, "rb").read() == open(cbundle, "rb").read())
        # #292 (CR finding on #359): the OVERWRITTEN guard must survive at <dest>.bak. This is the
        # highest-stakes instance of the direction-blind refresh - the deployed guard can carry a
        # floor DENY the bundle lacks (#327), so a blind refresh silently DELETES active protection.
        # Without this, the doctor WARN about that risk is the only mitigation, and a warning is not
        # a mitigation.
        _gbak = cdest + ".bak"
        check("#292: refreshing the deployed guard BACKS IT UP (a deployed-only deny stays recoverable)",
              os.path.isfile(_gbak) and "drifted" in open(_gbak).read())
        # And a backup that cannot be written must ABORT the refresh, leaving the deployed guard
        # intact. Forced with a DIRECTORY at <dest>.bak: shutil.copy2 does not raise there, it
        # copies INTO it - so this also proves the verify-don't-classify check is load-bearing.
        open(cdest, "w").write("#!/bin/sh\nexit 1\n# drifted a third time\n")
        os.remove(_gbak); os.makedirs(_gbak)
        rc, out = run(["configure", "--apply", "--yes"], env_overrides=cov)
        check("#292: a failed guard backup REFUSES the refresh (deployed guard intact)",
              "drifted a third time" in open(cdest).read())
        check("#292: the guard-backup refusal is REPORTED, not silent",
              "refusing to replace it unbacked" in out or "could not back up" in out)
        shutil.rmtree(_gbak)
        # #30: a MISSING bundled source warns (does not crash); the rest of configure still runs.
        covms = dict(cov); covms["ORCHESTRATE_BUNDLED_GUARD"] = os.path.join(td, "does-not-exist.sh")
        rc, out = run(["configure", "--apply", "--yes"], env_overrides=covms)
        check("#30: missing bundled guard -> warns, no crash", rc in (0, 1) and "missing" in out.lower())
        # #30: doctor WARNs (never FAILs) on a stale deployed guard.
        open(cdest, "w").write("#!/bin/sh\nexit 1\n# drifted again\n")
        rc, out = run(["doctor"], env_overrides=cov, tmux=True)
        check("#30: doctor WARNs on a differing deployed guard (not a hard fail)",
              "DIFFERS from the bundled plugin guard" in out)
        # #292/#327: the guard WARN is the highest-stakes direction-blind case - a blind refresh
        # can drop a floor deny that only exists on the deployed copy.
        check("#292: the guard WARN warns that a refresh could DROP a deployed-only floor deny",
              "PORT IT INTO THE REPO FIRST" in out and "silently drop that floor behavior" in out)
        open(cs, "w").write("{not json")
        rc, out = run(["configure", "--apply", "--yes"], env_overrides=cov)
        check("configure REFUSES to overwrite an unparseable settings.json (no clobber)",
              rc == 1 and "refusing to touch" in out and open(cs).read().startswith("{not"))

    # #133: configure --apply DEPLOYS the bundled PR-lifecycle helpers to the stable SCRIPTS_DIR
    # path (Option A), retiring claude-kit symlinks; doctor WARNs (never FAILs) on a stale copy.
    HELPERS = ("pr-watch.sh", "pr-unreplied-comments.sh", "pr-read-comments.sh", "reply-comment.sh",
               "resolve-threads.sh", "cleanup-worktree.sh", "patch-coverage.sh",
               "pr-codeql-autofixes.sh", "safe-push.sh", "ship-gate-preflight.sh", "issue-watch.sh",
               "run-paths.sh")
    GUARD_HOOK = {"matcher": "Bash", "hooks": [{"type": "command",
                  "command": 'bash "$HOME/.claude/scripts/orchestrate-guard.sh"'}]}
    with tempfile.TemporaryDirectory() as td:
        # Bundled helper SOURCE fixture: distinct stub files named exactly as the real helpers.
        hbundle = os.path.join(td, "hbundle"); os.makedirs(hbundle)
        for name in HELPERS:
            open(os.path.join(hbundle, name), "w").write(f"#!/usr/bin/env bash\n# fixture {name}\necho {name}\n")
        hdest = os.path.join(td, "hdest")  # deploy target (initially absent)
        # Guard + settings pre-satisfied so configure's only ACTION is the helper deploy (clean output).
        hguard = os.path.join(td, "hguard.sh"); write_stub_guard(hguard)  # GUARD==BUNDLED_GUARD -> guard current
        htpl = os.path.join(td, "htpl"); os.makedirs(htpl)
        open(os.path.join(htpl, "required-permissions.md"), "w").write(
            "## Needed allow-list entries\n- `Bash(x *)`\n")
        hs = os.path.join(td, "settings.json")
        json.dump({"hooks": {"PreToolUse": [GUARD_HOOK]}, "permissions": {"allow": ["Bash(x *)"]}}, open(hs, "w"))
        hov = {"ORCHESTRATE_SETTINGS": hs, "ORCHESTRATE_TEMPLATES_DIR": htpl,
               "ORCHESTRATE_SETTINGS_FILES": hs, "ORCHESTRATE_GUARD": hguard,
               "ORCHESTRATE_BUNDLED_GUARD": hguard,
               "ORCHESTRATE_SCRIPTS_DIR": hdest, "ORCHESTRATE_BUNDLED_SCRIPTS_DIR": hbundle}

        # Dry-run previews the helper deploy, writes nothing.
        rc, out = run(["configure"], env_overrides=hov)
        check("#133: dry-run previews helper DEPLOY, writes NOTHING",
              rc == 0 and "PR-lifecycle helper script(s)" in out and not os.path.exists(hdest))
        # Fresh deploy: all land, executable, byte-identical to the bundled source.
        rc, out = run(["configure", "--apply", "--yes"], env_overrides=hov)
        deployed_ok = all(
            os.path.isfile(os.path.join(hdest, n))
            and open(os.path.join(hdest, n), "rb").read() == open(os.path.join(hbundle, n), "rb").read()
            and bool(os.stat(os.path.join(hdest, n)).st_mode & 0o111)
            for n in HELPERS)
        check("#133: configure --apply deploys all bundled helpers (executable, content matches)", rc == 0 and deployed_ok)
        # #216: ship-gate-preflight.sh (the CODOKI oracle) is among the deployed helpers, executable.
        _sgp = os.path.join(hdest, "ship-gate-preflight.sh")
        check("#216: ship-gate-preflight.sh deploys to the stable path AND is executable",
              os.path.isfile(_sgp) and bool(os.stat(_sgp).st_mode & 0o111))
        # Idempotent re-run: nothing actionable, no failure.
        rc, out = run(["configure", "--apply", "--yes"], env_overrides=hov)
        check("#133: configure is idempotent once helpers deployed (no helper deploy line)",
              rc == 0 and "PR-lifecycle helper script(s)" not in out and "FAILED to deploy" not in out)
        # Stale refresh: a drifted dest copy is overwritten back to the bundled content.
        one = os.path.join(hdest, "safe-push.sh")
        open(one, "w").write("#!/bin/sh\n# drifted\n")
        rc, out = run(["configure", "--apply", "--yes"], env_overrides=hov)
        check("#133: configure --apply REFRESHES a stale helper back to the bundled content",
              rc == 0 and open(one, "rb").read() == open(os.path.join(hbundle, "safe-push.sh"), "rb").read())
        # #292: the OVERWRITTEN copy must survive as <dest>.bak. The staleness check is a pure
        # byte-compare and so DIRECTION-BLIND - it calls the deployed copy "stale" even when the
        # deployed copy is the NEWER, CORRECT one (an older plugin cache running configure; an
        # emergency patch applied to the deployed path per #327). This does not make the check
        # direction-aware; it makes the wrong-direction overwrite RECOVERABLE, which is the
        # property that was missing. The symlink path already backed itself up and the far more
        # common regular-file path did not.
        _bak = one + ".bak"
        check("#292: refreshing a stale helper BACKS UP the overwritten copy to <dest>.bak",
              os.path.isfile(_bak) and "drifted" in open(_bak).read())
        # A backup that cannot be written must ABORT the overwrite, never silently proceed - the
        # whole point is that the old bytes survive. Forced by making <dest>.bak a DIRECTORY, so
        # copy2 raises IsADirectoryError (an OSError) while leaving the temp-file path usable.
        # The assertion is single-sided on purpose: an earlier `A or B` form passed even with the
        # backup mutated away, i.e. it could not fail and proved nothing.
        open(one, "w").write("#!/bin/sh\n# drifted a third time\n")
        os.remove(_bak); os.makedirs(_bak)
        rc, out = run(["configure", "--apply", "--yes"], env_overrides=hov)
        check("#292: a failed backup REFUSES the overwrite (original bytes intact, not clobbered)",
              "drifted a third time" in open(one).read())
        check("#292: the refusal is REPORTED, not silent",
              "refusing to replace it unbacked" in out or "could not back up" in out)
        shutil.rmtree(_bak)
        # Doctor WARNs (never FAILs) on a stale deployed helper, naming the configure remedy.
        open(one, "w").write("#!/bin/sh\n# drifted again\n")
        rc, out = run(["doctor"], env_overrides=hov, tmux=True)
        # The helper check is WARN-level (never FAIL): assert the [WARN] tag on the helper line +
        # the remedy. (Doctor's overall rc tracks the teams/tmux checks, which are env-dependent on
        # CI - so we assert the helper line's tag directly, not the aggregate exit code.)
        check("#133: doctor WARNs (not FAILs) on a differing helper + names configure --apply remedy",
              "[WARN] deployed helper script(s) DIFFER from the bundled plugin copies" in out
              and "configure --apply" in out
              and "[FAIL] deployed helper script(s)" not in out)
        # #292: the WARN must not ASSERT a direction the byte-compare never established, and must
        # tell the operator what to do in the other direction (deployed-is-newer), where a blind
        # refresh reverts a correct script.
        check("#292: the WARN names the deployed-is-newer direction instead of assuming STALE",
              "If the DEPLOYED copy is the newer" in out and "would revert it" in out)

    # #133b: claude-kit symlink retirement + broken-symlink + missing-source edge cases.
    with tempfile.TemporaryDirectory() as td:
        hbundle = os.path.join(td, "hbundle"); os.makedirs(hbundle)
        for name in HELPERS:
            open(os.path.join(hbundle, name), "w").write(f"#!/usr/bin/env bash\n# fixture {name}\n")
        hdest = os.path.join(td, "hdest"); os.makedirs(hdest)
        hguard = os.path.join(td, "hguard.sh"); write_stub_guard(hguard)
        htpl = os.path.join(td, "htpl"); os.makedirs(htpl)
        open(os.path.join(htpl, "required-permissions.md"), "w").write(
            "## Needed allow-list entries\n- `Bash(x *)`\n")
        hs = os.path.join(td, "settings.json")
        json.dump({"hooks": {"PreToolUse": [GUARD_HOOK]}, "permissions": {"allow": ["Bash(x *)"]}}, open(hs, "w"))
        hov = {"ORCHESTRATE_SETTINGS": hs, "ORCHESTRATE_TEMPLATES_DIR": htpl,
               "ORCHESTRATE_SETTINGS_FILES": hs, "ORCHESTRATE_GUARD": hguard,
               "ORCHESTRATE_BUNDLED_GUARD": hguard,
               "ORCHESTRATE_SCRIPTS_DIR": hdest, "ORCHESTRATE_BUNDLED_SCRIPTS_DIR": hbundle}
        # A claude-kit-style symlink at one dest: replaced with a real copy, the symlink backed up to .bak.
        link_target = os.path.join(td, "claude-kit-pr-watch.sh")
        open(link_target, "w").write("#!/bin/sh\n# old claude-kit copy\n")
        link = os.path.join(hdest, "pr-watch.sh"); os.symlink(link_target, link)
        # A BROKEN symlink at another dest: replaced without error (target gone).
        broken = os.path.join(hdest, "reply-comment.sh")
        os.symlink(os.path.join(td, "nonexistent-target.sh"), broken)
        rc, out = run(["configure", "--apply", "--yes"], env_overrides=hov)
        link_replaced = (os.path.isfile(link) and not os.path.islink(link)
                         and os.path.islink(link + ".bak")
                         and open(link, "rb").read() == open(os.path.join(hbundle, "pr-watch.sh"), "rb").read())
        check("#133: configure replaces a claude-kit symlink with a real copy (+.bak preserves the link)",
              rc == 0 and link_replaced)
        check("#133: configure replaces a BROKEN symlink without error",
              os.path.isfile(broken) and not os.path.islink(broken))
        # Missing bundled source: WARN, no crash, the rest still applies.
        hov_ms = dict(hov); hov_ms["ORCHESTRATE_BUNDLED_SCRIPTS_DIR"] = os.path.join(td, "no-such-bundle")
        rc, out = run(["configure", "--apply", "--yes"], env_overrides=hov_ms)
        check("#133: a missing bundled helper source WARNs, does not crash",
              rc in (0, 1) and "missing" in out.lower())

    # #428: configure deploys the orchestrate ROLE DEFINITIONS to the agents dir (user scope), and
    # doctor HARD-FAILS a deployed role carrying a privilege-bearing frontmatter key. SETTINGS-
    # ISOLATED like every case here (run() pins the cascade): #426's review showed a user's own
    # allow-rules masquerading as a frontmatter effect, so nothing below may read the real ~/.claude.
    def agent_md(name, extra=""):
        return (f"---\nname: {name}\ndescription: \"fixture role\"\ntools: Bash, Read\n{extra}---\n"
                f"body for {name}\n")
    with tempfile.TemporaryDirectory() as td:
        abundle = os.path.join(td, "agent-definitions"); os.makedirs(abundle)
        roles = ["orchestrate-alpha.md", "orchestrate-beta.md"]
        for r in roles:
            open(os.path.join(abundle, r), "w").write(agent_md(r[:-3]))
        # A non-prefixed file in the bundle must NOT be deployed (only orchestrate-*.md is a role).
        # It carries VALID, privilege-free frontmatter on purpose: a frontmatter-less file is already
        # refused as unparseable, which would mask a missing prefix filter (mutation-proven).
        open(os.path.join(abundle, "README.md"), "w").write(agent_md("readme-not-a-role"))
        adest = os.path.join(td, "agents")  # deploy target (initially absent)
        aproj = os.path.join(td, "proj-agents")
        aguard = os.path.join(td, "aguard.sh"); write_stub_guard(aguard)
        atpl = os.path.join(td, "atpl"); os.makedirs(atpl)
        open(os.path.join(atpl, "required-permissions.md"), "w").write(
            "## Needed allow-list entries\n- `Bash(x *)`\n")
        as_ = os.path.join(td, "settings.json")
        json.dump({"hooks": {"PreToolUse": [GUARD_HOOK]}, "permissions": {"allow": ["Bash(x *)"]}}, open(as_, "w"))
        aov = {"ORCHESTRATE_SETTINGS": as_, "ORCHESTRATE_TEMPLATES_DIR": atpl,
               "ORCHESTRATE_SETTINGS_FILES": as_, "ORCHESTRATE_GUARD": aguard,
               "ORCHESTRATE_BUNDLED_GUARD": aguard,
               "ORCHESTRATE_SCRIPTS_DIR": os.path.join(td, "scripts"),
               "ORCHESTRATE_BUNDLED_SCRIPTS_DIR": os.path.join(td, "no-helpers"),
               "ORCHESTRATE_AGENTS_DIR": adest, "ORCHESTRATE_BUNDLED_AGENTS_DIR": abundle,
               "ORCHESTRATE_PROJECT_AGENTS_DIR": aproj}

        rc, out = run(["configure"], env_overrides=aov)
        check("#428: dry-run previews the role-definition DEPLOY, writes NOTHING",
              "orchestrate role definition(s)" in out and not os.path.exists(adest))
        rc, out = run(["configure", "--apply", "--yes"], env_overrides=aov)
        landed = all(os.path.isfile(os.path.join(adest, r))
                     and open(os.path.join(adest, r), "rb").read() == open(os.path.join(abundle, r), "rb").read()
                     for r in roles)
        check("#428: configure --apply deploys every orchestrate-*.md, byte-identical", landed)
        check("#428: a non-orchestrate-* file in the bundle is NOT deployed",
              not os.path.exists(os.path.join(adest, "README.md")))
        # A Markdown definition is not a script: deploy must not mark it executable.
        check("#428: a deployed definition is NOT made executable",
              not (os.stat(os.path.join(adest, roles[0])).st_mode & 0o111))
        rc, out = run(["configure", "--apply", "--yes"], env_overrides=aov)
        check("#428: configure is idempotent once definitions are deployed",
              "orchestrate role definition(s)" not in out and "FAILED" not in out)
        rc, out = run(["doctor"], env_overrides=aov)
        check("#428: doctor PASSes current, clean deployed definitions",
              "[PASS] deployed orchestrate role definitions are current" in out)

        # REFRESH backs the overwritten copy up (the #292 contract, via the shared helper).
        dep = os.path.join(adest, roles[0])
        open(dep, "w").write(agent_md("orchestrate-alpha", "# locally edited\n"))
        rc, out = run(["configure", "--apply", "--yes"], env_overrides=aov)
        check("#428: a differing deployed definition is refreshed to the bundled bytes",
              open(dep, "rb").read() == open(os.path.join(abundle, roles[0]), "rb").read())
        check("#428: the refresh BACKS UP the overwritten copy to <dest>.bak",
              os.path.isfile(dep + ".bak") and "locally edited" in open(dep + ".bak").read())
        # A backup that cannot be written REFUSES the overwrite (DIRECTORY at .bak: copy2 does not
        # raise there, so only the verified-backup contract catches it).
        os.remove(dep + ".bak"); os.makedirs(dep + ".bak")
        open(dep, "w").write(agent_md("orchestrate-alpha", "# edited again\n"))
        rc, out = run(["configure", "--apply", "--yes"], env_overrides=aov)
        check("#428: a failed backup REFUSES the overwrite (original bytes intact)",
              "edited again" in open(dep).read() and rc != 0)
        shutil.rmtree(dep + ".bak")

        # DOCTOR HARD-FAILS each privilege-bearing key in a DEPLOYED role. One key at a time, so a
        # matcher that caught only one of the three cannot pass all three checks.
        for key_line, label in [("permissionMode: acceptEdits\n", "permissionMode"),
                                ("hooks:\n  PreToolUse: []\n", "hooks"),
                                ("mcpServers:\n  - slack\n", "mcpServers")]:
            open(dep, "w").write(agent_md("orchestrate-alpha", key_line))
            rc, out = run(["doctor"], env_overrides=aov)
            check(f"#428: doctor HARD-FAILS a deployed role carrying {label}",
                  f"[FAIL] agent definition {roles[0]}" in out and rc == 1)
        # Quoted key form is still caught (a quote must not smuggle the key past the matcher).
        open(dep, "w").write(agent_md("orchestrate-alpha", '"permissionMode": acceptEdits\n'))
        rc, out = run(["doctor"], env_overrides=aov)
        check("#428: a QUOTED privilege key is still a FAIL", "[FAIL] agent definition" in out)
        # A NESTED (indented) key is NOT a top-level key: no false positive. The indented lines
        # START with the key name on purpose - a line starting with prose ("mentions hooks: ...")
        # cannot match even a loosened regex, so it would not catch a lost column-0 anchor
        # (mutation-proven).
        open(dep, "w").write("---\nname: orchestrate-alpha\ndescription: |\n  permissionMode: acceptEdits\n"
                             "metadata:\n  hooks: none\n  mcpServers: none\ntools: Bash\n---\nbody\n")
        rc, out = run(["doctor"], env_overrides=aov)
        check("#428: an INDENTED mention inside a block scalar is not a privilege key",
              "[FAIL] agent definition" not in out)
        # DOUBT IS A FAIL: unparseable frontmatter (no closing ---) cannot be shown to grant nothing.
        open(dep, "w").write("---\nname: orchestrate-alpha\ntools: Bash\nbody with no closing delimiter\n")
        rc, out = run(["doctor"], env_overrides=aov)
        check("#428: UNPARSEABLE frontmatter on a deployed role is a FAIL, never a silent pass",
              "[FAIL] agent definition" in out and "outside the strict grammar" in out and rc == 1)
        # Inert keys (#426: ignored for teammates) WARN, never FAIL.
        open(dep, "w").write(agent_md("orchestrate-alpha", "omitClaudeMd: true\neffort: low\n"))
        rc, out = run(["doctor"], env_overrides=aov)
        check("#428: omitClaudeMd/effort on a deployed role WARNs (ignored for teammates), not FAIL",
              "IGNORED for teammates" in out and "[FAIL] agent definition" not in out)
        shutil.copy2(os.path.join(abundle, roles[0]), dep)
        # Another tool's agent with permissionMode: WARN (same broadening class), never FAIL.
        open(os.path.join(adest, "someone-elses.md"), "w").write(
            "---\nname: someone-elses\ndescription: x\npermissionMode: acceptEdits\n---\nbody\n")
        rc, out = run(["doctor"], env_overrides=aov)
        check("#428: a NON-orchestrate agent with permissionMode WARNs, does not FAIL",
              "someone-elses.md (not an orchestrate role) sets permissionMode" in out
              and "[FAIL] agent definition" not in out)
        os.remove(os.path.join(adest, "someone-elses.md"))
        # A frontmatter-less Markdown file (notes, a README) is not an agent: CC reads no keys from
        # it, so doctor must not WARN about it (Copilot on PR #431). The prefixed-file case is
        # covered above: an unparseable orchestrate-*.md still FAILs.
        open(os.path.join(adest, "NOTES.md"), "w").write("# just notes\nno frontmatter here\n")
        rc, out = run(["doctor"], env_overrides=aov)
        check("#428: a frontmatter-less non-role Markdown file is NOT warned about",
              "NOTES.md" not in out)
        os.remove(os.path.join(adest, "NOTES.md"))
        # A project-scope shadow of a role name WARNs.
        os.makedirs(aproj); open(os.path.join(aproj, roles[1]), "w").write(agent_md("orchestrate-beta"))
        rc, out = run(["doctor"], env_overrides=aov)
        check("#428: a project .claude/agents/orchestrate-*.md shadow WARNs (project scope outranks user)",
              "OUTRANKS the deployed user-scope role" in out)
        shutil.rmtree(aproj)

        # EVASION FORMS (#428 hostile review): each is valid YAML that Claude Code's loader HONORS as
        # carrying a privilege key, and the first parser returned a confident EMPTY key set for every
        # one of them. Under the strict grammar each must be DOUBT -> doctor FAIL, never a PASS.
        evasions = {
            "flow mapping": "---\n{name: orchestrate-alpha, permissionMode: bypassPermissions}\n---\nb\n",
            "JSON document": '---\n{"name": "orchestrate-alpha", "permissionMode": "acceptEdits"}\n---\nb\n',
            "indented root": "---\n  name: orchestrate-alpha\n  hooks: {Stop: []}\n---\nb\n",
            "comment then indented root": "---\n# c\n  permissionMode: acceptEdits\n  name: x\n---\nb\n",
            "tab indentation": "---\nname: orchestrate-alpha\ndescription: d\n\tpermissionMode: acceptEdits\n---\nb\n",
            "anchor on key": "---\nname: orchestrate-alpha\n&k permissionMode: acceptEdits\n---\nb\n",
            "tag on key": "---\nname: orchestrate-alpha\n!!str permissionMode: acceptEdits\n---\nb\n",
            "escaped quoted key": '---\nname: orchestrate-alpha\n"permission\\x4dode": acceptEdits\n---\nb\n',
            "merge key": "---\nname: orchestrate-alpha\na: &a {permissionMode: acceptEdits}\n<<: *a\n---\nb\n",
            "explicit key": "---\nname: orchestrate-alpha\n? permissionMode\n: acceptEdits\n---\nb\n",
        }
        for label, text in evasions.items():
            open(dep, "w").write(text)
            rc, out = run(["doctor"], env_overrides=aov)
            check(f"#428: evasion form '{label}' is DOUBT -> doctor FAIL, never a pass",
                  "[FAIL] agent definition" in out and rc == 1)
        # CRLF and a BOM are tolerated (CC tolerates both): the key is SEEN, not doubted into noise.
        open(dep, "w", newline="").write("﻿---\r\nname: orchestrate-alpha\r\npermissionMode: acceptEdits\r\n---\r\nb\r\n")
        rc, out = run(["doctor"], env_overrides=aov)
        check("#428: a BOM + CRLF file is parsed and its privilege key FAILs by name",
              "carries permissionmode" in out)
        shutil.copy2(os.path.join(abundle, roles[0]), dep)

        # RECURSIVE + BY-NAME: CC walks subdirectories and names an agent from `name:`.
        os.makedirs(os.path.join(adest, "sub"))
        open(os.path.join(adest, "sub", "orchestrate-hidden.md"), "w").write(
            agent_md("orchestrate-hidden", "permissionMode: bypassPermissions\n"))
        rc, out = run(["doctor"], env_overrides=aov)
        check("#428: a privilege key in a SUBDIRECTORY orchestrate role is a FAIL (recursive walk)",
              "sub/orchestrate-hidden.md: carries permissionmode" in out and rc == 1)
        shutil.rmtree(os.path.join(adest, "sub"))
        open(os.path.join(adest, "notours.md"), "w").write(
            agent_md("orchestrate-implementer", "permissionMode: bypassPermissions\n"))
        rc, out = run(["doctor"], env_overrides=aov)
        check("#428: a file whose NAME is an orchestrate role is OURS and FAILs, whatever its filename",
              "notours.md (name: orchestrate-implementer): carries permissionmode" in out and rc == 1)
        os.remove(os.path.join(adest, "notours.md"))
        # FAIL-CLOSED OWNERSHIP (#428 fix-scoped review): a non-prefixed file whose NAME Claude Code
        # reads as an orchestrate role, but which doctor cannot read as a CLEAN name, must still be
        # ours. Each of these loaded AS orchestrate-implementer with a privilege key while doctor
        # judged it foreign (silent for hooks/mcpServers, a mere WARN for permissionMode).
        unclear = {
            "quoted name + comment": '---\nname: "orchestrate-implementer" # c\nhooks: {}\n---\nb\n',
            "folded >- name": "---\nname: >-\n  orchestrate-implementer\nhooks: {}\n---\nb\n",
            "name on the next line": "---\nname:\n  orchestrate-implementer\nmcpServers: [x]\n---\nb\n",
            "escaped name": '---\nname: "orch\\x65strate-implementer"\npermissionMode: acceptEdits\n---\nb\n',
            "flow mapping in a non-prefixed file":
                "---\n{name: orchestrate-implementer, permissionMode: bypassPermissions}\n---\nb\n",
        }
        for label, text in unclear.items():
            open(os.path.join(adest, "notours.md"), "w").write(text)
            rc, out = run(["doctor"], env_overrides=aov)
            check(f"#428: a non-prefixed role with an UNCLEAR name ({label}) is ours -> FAIL",
                  "[FAIL] agent definition notours.md" in out and rc == 1)
        # ...while a genuinely FOREIGN agent (clean non-orchestrate name) stays foreign: WARN only.
        open(os.path.join(adest, "notours.md"), "w").write(
            "---\nname: helper\ndescription: d\npermissionMode: acceptEdits\n---\nb\n")
        rc, out = run(["doctor"], env_overrides=aov)
        check("#428: a clean FOREIGN name stays foreign (WARN, no FAIL) - fail-closed does not over-reach",
              "notours.md (not an orchestrate role)" in out and "[FAIL] agent definition" not in out)
        os.remove(os.path.join(adest, "notours.md"))
        # An unreadable project dir WARNs instead of reading as "no shadows".
        os.makedirs(aproj); os.chmod(aproj, 0o311)
        try:
            rc, out = run(["doctor"], env_overrides=aov)
            check("#428: an UNREADABLE project agents dir WARNs, never a silent no-shadow pass",
                  "cannot check the project for a shadowing orchestrate role" in out
                  or os.geteuid() == 0)
        finally:
            os.chmod(aproj, 0o755); shutil.rmtree(aproj)

        # CONFIGURE REFUSES a bundled source carrying a privilege key (never deploy-then-fail).
        os.remove(os.path.join(adest, roles[1]))
        open(os.path.join(abundle, roles[1]), "w").write(agent_md("orchestrate-beta", "permissionMode: acceptEdits\n"))
        rc, out = run(["configure", "--apply", "--yes"], env_overrides=aov)
        check("#428: configure REFUSES to deploy a bundled role carrying a privilege key",
              not os.path.exists(os.path.join(adest, roles[1]))
              and "privilege-bearing key" in out)
        check("#428: a refusal makes configure --apply exit NONZERO (a script cannot read it as success)",
              rc != 0)
        rc, out = run(["doctor"], env_overrides=aov)
        check("#428: doctor names a REFUSED role instead of reporting 'current'",
              "configure CANNOT deploy (orchestrate-beta.md)" in out
              and "[PASS] deployed orchestrate role definitions" not in out)
        # A missing bundled dir is REPORTED, never read as "nothing to deploy".
        aov_nb = dict(aov); aov_nb["ORCHESTRATE_BUNDLED_AGENTS_DIR"] = os.path.join(td, "no-such-dir")
        rc, out = run(["configure"], env_overrides=aov_nb)
        check("#428: a missing bundled agent dir WARNs in configure, never silent",
              "bundled agent definitions not found" in out)
        rc, out = run(["doctor"], env_overrides=aov_nb)
        check("#428: a missing bundled agent dir WARNs in doctor, never a PASS",
              "bundled agent definitions not found" in out
              and "[PASS] deployed orchestrate role definitions" not in out)

    # #428 REAL-BUNDLE COVERAGE: the glob discovers every role in the SHIPPED agent-definitions dir,
    # each shipped definition passes the same privilege check doctor applies, and the discovered set
    # matches the SKILL.md capability matrix. A glob that silently matched nothing would deploy zero
    # roles and report "nothing to do" - so the count is asserted against the matrix, not just > 0.
    real_bundle = os.path.join(os.path.dirname(os.path.abspath(SCRIPT)), "..", "skills", "orchestrate",
                               "agent-definitions")
    with tempfile.TemporaryDirectory() as td:
        rdest = os.path.join(td, "agents")
        rov = {"ORCHESTRATE_BUNDLED_AGENTS_DIR": real_bundle, "ORCHESTRATE_AGENTS_DIR": rdest,
               "ORCHESTRATE_SCRIPTS_DIR": os.path.join(td, "scripts"),
               "ORCHESTRATE_BUNDLED_SCRIPTS_DIR": os.path.join(td, "no-helpers"),
               "ORCHESTRATE_SETTINGS": os.path.join(td, "s.json"),
               "ORCHESTRATE_GUARD": os.path.join(td, "g.sh"), "ORCHESTRATE_BUNDLED_GUARD": os.path.join(td, "g.sh")}
        write_stub_guard(rov["ORCHESTRATE_GUARD"])
        rc, out = run(["configure", "--apply", "--yes"], env_overrides=rov)
        shipped = sorted(os.listdir(rdest)) if os.path.isdir(rdest) else []
        skill = open(os.path.join(os.path.dirname(os.path.abspath(SCRIPT)), "..", "skills", "orchestrate",
                                  "SKILL.md")).read()
        matrix = sorted("orchestrate-" + m + ".md" for m in re.findall(
            r"^\| (implementer|adversarial-prep|adversarial-review|pr-prep|pr-shipper|pr-triage|planner|"
            r"plan-steward)[ (|]", skill, re.M))
        check(f"#428: every SKILL.md capability-matrix role ships a definition that deploys "
              f"({len(shipped)} deployed vs {len(matrix)} in the matrix)",
              len(matrix) >= 8 and shipped == matrix)
        rc, out = run(["doctor"], env_overrides=rov)
        check("#428: every SHIPPED definition passes doctor's privilege check",
              "[FAIL] agent definition" not in out and "[PASS] deployed orchestrate role definitions" in out)

    # #95/#226: configure wires the 4 advisory steering hooks + deploys orchestrate-steer.sh (Option A);
    # --no-steer opts out; doctor WARNs (never FAILs) when steering is missing.
    def steer_matchers(path):
        s = json.load(open(path))
        pre = s.get("hooks", {}).get("PreToolUse", [])
        return {b["matcher"] for b in pre for h in b.get("hooks", [])
                if "orchestrate-steer.sh" in h.get("command", "")}
    with tempfile.TemporaryDirectory() as td:
        sbundle = os.path.join(td, "orchestrate-steer.sh")
        open(sbundle, "w").write("#!/usr/bin/env bash\n# fixture steer\nexit 0\n"); os.chmod(sbundle, 0o755)
        sdest = os.path.join(td, "deployed", "orchestrate-steer.sh")
        sguard = os.path.join(td, "guard.sh"); write_stub_guard(sguard)  # GUARD==BUNDLED_GUARD -> current
        hscripts = os.path.join(td, "scripts"); os.makedirs(hscripts)   # SCRIPTS_DIR==BUNDLED -> no helper action
        for name in HELPERS:
            open(os.path.join(hscripts, name), "w").write(f"#!/usr/bin/env bash\n# {name}\n")
        stpl = os.path.join(td, "tpl"); os.makedirs(stpl)
        open(os.path.join(stpl, "required-permissions.md"), "w").write(
            "## Needed allow-list entries\n- `Bash(x *)`\n")

        def fresh_settings(fn):
            p = os.path.join(td, fn)
            json.dump({"hooks": {"PreToolUse": [GUARD_HOOK]}, "permissions": {"allow": ["Bash(x *)"]}},
                      open(p, "w"))
            return p

        def sov(settings_path, steer_bundle=sbundle, steer_dest=sdest):
            return {"ORCHESTRATE_SETTINGS": settings_path, "ORCHESTRATE_TEMPLATES_DIR": stpl,
                    "ORCHESTRATE_SETTINGS_FILES": settings_path,
                    "ORCHESTRATE_GUARD": sguard, "ORCHESTRATE_BUNDLED_GUARD": sguard,
                    "ORCHESTRATE_SCRIPTS_DIR": hscripts, "ORCHESTRATE_BUNDLED_SCRIPTS_DIR": hscripts,
                    "ORCHESTRATE_STEER": steer_dest, "ORCHESTRATE_BUNDLED_STEER": steer_bundle}

        # Dry-run previews the steer wiring + deploy, writes nothing.
        s1 = fresh_settings("s1.json")
        rc, out = run(["configure"], env_overrides=sov(s1))
        check("#95: dry-run previews advisory steering hooks + steer DEPLOY, writes nothing",
              rc == 0 and "advisory WARN-level steering" in out and not os.path.exists(sdest)
              and steer_matchers(s1) == set())
        # --apply wires all 5 steer hooks (Edit/Write/Bash/Read/Agent) + deploys the steer script.
        # Agent (#231) is REQUIRED: without that matcher the foreground-containment WARN is dead code.
        rc, out = run(["configure", "--apply", "--yes"], env_overrides=sov(s1))
        steer_deployed = (os.path.isfile(sdest)
                          and open(sdest, "rb").read() == open(sbundle, "rb").read()
                          and bool(os.stat(sdest).st_mode & 0o111))
        check("#95/#231: configure --apply wires the 5 steering hooks + deploys orchestrate-steer.sh",
              rc == 0 and steer_matchers(s1) == {"Edit", "Write", "Bash", "Read", "Agent"} and steer_deployed)
        # Idempotent: second --apply makes no steer change.
        rc, out = run(["configure", "--apply", "--yes"], env_overrides=sov(s1))
        check("#95: configure is idempotent once steering is wired (no new steer hook line)",
              rc == 0 and "advisory WARN-level steering" not in out)
        # #425: refreshing a differing deployed steer BACKS IT UP to <dest>.bak (byte-identical to
        # the old copy), mirroring the #292 guard/helper cases. Direction-blind refresh -> recoverable.
        _sold = b"#!/usr/bin/env bash\n# drifted steer\nexit 0\n"
        open(sdest, "wb").write(_sold)
        _sbak = sdest + ".bak"
        rc, out = run(["configure", "--apply", "--yes"], env_overrides=sov(s1))
        check("#425: refreshing the deployed steer BACKS UP the old copy byte-identically to <dest>.bak",
              rc == 0 and os.path.isfile(_sbak) and open(_sbak, "rb").read() == _sold
              and open(sdest, "rb").read() == open(sbundle, "rb").read())
        # A DIRECTORY at <dest>.bak: the backup cannot be made -> REFUSE, old copy intact, loud rc1.
        open(sdest, "wb").write(b"#!/usr/bin/env bash\n# drifted steer again\n")
        os.remove(_sbak); os.makedirs(_sbak)
        rc, out = run(["configure", "--apply", "--yes"], env_overrides=sov(s1))
        check("#425: a failed steer backup REFUSES the refresh (old copy intact)",
              "drifted steer again" in open(sdest).read())
        check("#425: the steer-backup refusal is REPORTED (rc1 + refusal message)",
              rc == 1 and "refusing to replace it unbacked" in out)
        shutil.rmtree(_sbak)
        # A SYMLINK at <dest>.bak (what moving a symlinked dest aside leaves behind): copy2
        # FOLLOWS it, so the backup would overwrite the link's TARGET (e.g. the plugin's own
        # source) with the old deployed copy. The link must be replaced, its target untouched.
        _starget = os.path.join(td, "steer-bak-target.sh")
        _starget_bytes = b"#!/usr/bin/env bash\n# the link target, must survive\n"
        open(_starget, "wb").write(_starget_bytes)
        os.symlink(_starget, _sbak)
        _sold2 = b"#!/usr/bin/env bash\n# drifted steer, symlinked bak\n"
        open(sdest, "wb").write(_sold2)
        rc, out = run(["configure", "--apply", "--yes"], env_overrides=sov(s1))
        check("#425 (Copilot #451): a symlinked <dest>.bak is NOT followed - its target is untouched",
              open(_starget, "rb").read() == _starget_bytes)
        check("#425 (Copilot #451): the backup replaces the link with a regular file holding the old copy",
              rc == 0 and not os.path.islink(_sbak) and os.path.isfile(_sbak)
              and open(_sbak, "rb").read() == _sold2)
        # CR on #451: a SYMLINK dest whose replacement then FAILS must survive. The old order moved
        # the link to .bak first, so a failed copy left the stable path EMPTY. Lever: an unreadable
        # bundled source makes the copy fail (skipped as root, where mode 000 does not deny a read).
        if os.geteuid() != 0:
            _slink_target = os.path.join(td, "steer-link-target.sh")
            open(_slink_target, "wb").write(b"#!/usr/bin/env bash\n# linked steer\nexit 0\n")
            if os.path.lexists(sdest):
                os.remove(sdest)
            if os.path.lexists(_sbak):
                os.remove(_sbak)
            os.symlink(_slink_target, sdest)
            _smode = os.stat(sbundle).st_mode
            os.chmod(sbundle, 0)
            try:
                rc, out = run(["configure", "--apply", "--yes"], env_overrides=sov(s1))
            finally:
                os.chmod(sbundle, _smode)
            check("#425 (CR #451): a failed replacement leaves a SYMLINK dest in place (never empty)",
                  os.path.islink(sdest) and os.readlink(sdest) == _slink_target)
            check("#425 (CR #451): ...and nothing was moved to .bak for a replace that never happened",
                  not os.path.lexists(_sbak))
            check("#425 (CR #451): the failed deploy is REPORTED nonzero", rc != 0)
            os.remove(sdest)
        # CR on #451 (round 2): the FINAL os.replace failing, AFTER the link was moved to .bak.
        # Driven in-process with os.replace patched to fail only for the temp -> dest swap, since
        # no filesystem lever fails a same-dir rename yet lets the earlier link move succeed.
        import importlib.util as _ilu
        _spec = _ilu.spec_from_file_location("orch_setup_mod", SCRIPT)
        _mod = _ilu.module_from_spec(_spec); _spec.loader.exec_module(_mod)
        _d = os.path.join(td, "final-replace"); os.makedirs(_d)
        _src = os.path.join(_d, "bundle.sh"); open(_src, "wb").write(b"#!/bin/sh\n# new\n")
        _tgt = os.path.join(_d, "link-target.sh"); open(_tgt, "wb").write(b"#!/bin/sh\n# old\n")
        _dst = os.path.join(_d, "deployed.sh"); os.symlink(_tgt, _dst)
        _real_replace = _mod.os.replace
        def _fail_final(a, b):
            if os.path.basename(a).startswith(".orch-test-") and b == _dst:
                raise OSError("injected final-replace failure")
            return _real_replace(a, b)
        _mod.os.replace = _fail_final
        try:
            try:
                _res = _mod._stage_backup_install(_src, _dst, ".orch-test-", "test script")
            except OSError:
                _res = (False, "raised")
        finally:
            _mod.os.replace = _real_replace
        check("#425 (CR #451 r2): a failed FINAL replace restores the symlink dest (never empty)",
              os.path.islink(_dst) and os.readlink(_dst) == _tgt)
        check("#425 (CR #451 r2): ...the restored link leaves no stray .bak, and the failure surfaces",
              not os.path.lexists(_dst + ".bak") and _res[0] is False)
        check("#425 (CR #451 r2): ...and no staged temp file is left behind",
              not [f for f in os.listdir(_d) if f.startswith(".orch-test-")])
        run(["configure", "--apply", "--yes"], env_overrides=sov(s1))  # restore to current
        # --no-steer omits the steer hooks AND does not deploy the steer script.
        s2 = fresh_settings("s2.json")
        sdest2 = os.path.join(td, "deployed2", "orchestrate-steer.sh")
        rc, out = run(["configure", "--apply", "--yes", "--no-steer"],
                      env_overrides=sov(s2, steer_dest=sdest2))
        check("#95: --no-steer omits the steering hooks and does not deploy the steer script",
              rc == 0 and steer_matchers(s2) == set() and not os.path.exists(sdest2))
        # doctor WARNs (never FAILs) when steering is not wired; names the configure remedy.
        s3 = fresh_settings("s3.json")  # guard wired, steer absent + not deployed
        rc, out = run(["doctor"], env_overrides=sov(s3, steer_dest=os.path.join(td, "nope.sh")), tmux=True)
        check("#95: doctor WARNs (not FAILs) when steering hooks are missing + names the remedy",
              "[WARN]" in out and "advisory steering hook(s) not wired" in out
              and "configure --apply" in out and "[FAIL] advisory steering" not in out)
        # Missing bundled steer source: WARN, no crash, no steer hooks wired.
        s4 = fresh_settings("s4.json")
        rc, out = run(["configure", "--apply", "--yes"],
                      env_overrides=sov(s4, steer_bundle=os.path.join(td, "no-steer-src.sh")))
        check("#95: a missing bundled steer source WARNs + wires no steering hooks (no crash)",
              "steer script" in out and "missing" in out.lower() and steer_matchers(s4) == set())

        # --- PR #136 CR round-1 fixes (#95 hardening) -------------------------------------------
        # The canonical fail-open command that configure now writes (must mirror STEER_HOOK_COMMAND
        # in orchestrate-setup.py exactly). present() exact-matches against THIS string.
        STEER_CMD = ('[ -r "$HOME/.claude/scripts/orchestrate-steer.sh" ] && '
                     'bash "$HOME/.claude/scripts/orchestrate-steer.sh" || true')

        def steer_exact_matchers(path):
            s = json.load(open(path))
            pre = s.get("hooks", {}).get("PreToolUse", [])
            return {b["matcher"] for b in pre for h in b.get("hooks", [])
                    if h.get("type") == "command" and h.get("command") == STEER_CMD}

        def wired_steer_settings(fn):
            """Settings with the guard hook + all 5 steer hooks wired with the EXACT fail-open
            command (the in-sync, fully-wired state)."""
            p = os.path.join(td, fn)
            blocks = [GUARD_HOOK] + [{"matcher": m, "hooks": [{"type": "command", "command": STEER_CMD}]}
                                     for m in ("Edit", "Write", "Bash", "Read", "Agent")]
            json.dump({"hooks": {"PreToolUse": blocks}, "permissions": {"allow": ["Bash(x *)"]}}, open(p, "w"))
            return p

        # Finding 1: configure writes the fail-open `[ -r ... ] && ... || true` command (suppresses
        # per-call noise + matches the steer's exit-0-always contract), not a bare `bash <steer>`.
        s_cmd = fresh_settings("s_cmd.json")
        run(["configure", "--apply", "--yes"], env_overrides=sov(s_cmd))
        check("#95 F1: configure writes the fail-open STEER_HOOK_COMMAND (`[ -r ... ] && ... || true`)",
              steer_exact_matchers(s_cmd) == {"Edit", "Write", "Bash", "Read", "Agent"})

        # Finding 2: present() is an EXACT (type+command) match - a stale/disabled steer line does NOT
        # count as wired, so configure still adds the real hook. Seed an Edit block with a DISABLED
        # command (`true # orchestrate-steer.sh`); configure must re-wire all 5 with the exact command.
        s_stale = os.path.join(td, "s_stale.json")
        json.dump({"hooks": {"PreToolUse": [GUARD_HOOK,
                   {"matcher": "Edit", "hooks": [{"type": "command",
                    "command": 'true # orchestrate-steer.sh (disabled by hand)'}]}]},
                   "permissions": {"allow": ["Bash(x *)"]}}, open(s_stale, "w"))
        # The stale Edit line matches the loose substring scan but NOT the exact match.
        check("#95 F2: a disabled `true # orchestrate-steer.sh` line is NOT counted as exact-wired",
              "Edit" in steer_matchers(s_stale) and steer_exact_matchers(s_stale) == set())
        run(["configure", "--apply", "--yes"], env_overrides=sov(s_stale))
        check("#95 F2: configure re-wires all 5 steer hooks with the exact command despite the stale line",
              steer_exact_matchers(s_stale) == {"Edit", "Write", "Bash", "Read", "Agent"})

        # Finding 3: check_steer WARNs on the "deploy" action - hooks fully wired but the deployed
        # steer SCRIPT is absent (so the hook cannot run). Previously fell through to PASS.
        s_dep = wired_steer_settings("s_dep.json")
        rc, out = run(["doctor"], env_overrides=sov(s_dep, steer_dest=os.path.join(td, "absent-steer.sh")), tmux=True)
        check("#95 F3: doctor WARNs (not PASS/FAIL) when the deployed steer script is missing (deploy action)",
              "[WARN] deployed steer script missing at" in out
              and "[PASS] advisory steering hooks wired" not in out
              and "[FAIL] deployed steer" not in out)

        # Finding 5: the restart notice fires for a steer-ONLY hook add (guard already wired), so a
        # steering-only configure run still tells the user to restart (hooks load at session start).
        s_rn = fresh_settings("s_rn.json")  # guard wired, helpers current, allow satisfied -> only steer adds
        rc, out = run(["configure", "--apply", "--yes"], env_overrides=sov(s_rn))
        check("#95 F5: restart notice fires for a steer-only hook add (no guard add)",
              "RESTART" in out and "hooks load at session start" in out
              and steer_exact_matchers(s_rn) == {"Edit", "Write", "Bash", "Read", "Agent"})

    # #228: configure wires the PostToolUse context-budget meter + deploys the meter script (Option
    # A); --no-ctxmeter opts out; doctor WARNs (never FAILs) when the meter is missing. Mirrors #95.
    # The canonical fail-open command that configure writes (must mirror CTXMETER_HOOK_COMMAND in
    # orchestrate-setup.py exactly). ctxmeter_exact_matchers() exact-matches (type+command) against
    # THIS string so a stale/disabled line (e.g. `true # ...disabled`) does NOT count as wired.
    CTXMETER_CMD = ('[ -r "$HOME/.claude/scripts/orchestrate-context-meter.sh" ] && '
                    'bash "$HOME/.claude/scripts/orchestrate-context-meter.sh" || true')

    def ctxmeter_exact_matchers(path):
        s = json.load(open(path))
        post = s.get("hooks", {}).get("PostToolUse", [])
        return {b["matcher"] for b in post for h in b.get("hooks", [])
                if h.get("type") == "command" and h.get("command") == CTXMETER_CMD}
    with tempfile.TemporaryDirectory() as td:
        cmbundle = os.path.join(td, "orchestrate-context-meter.sh")
        open(cmbundle, "w").write("#!/usr/bin/env bash\n# fixture meter\nexit 0\n"); os.chmod(cmbundle, 0o755)
        cmdest = os.path.join(td, "deployed", "orchestrate-context-meter.sh")
        cmguard = os.path.join(td, "guard.sh"); write_stub_guard(cmguard)  # GUARD==BUNDLED -> current
        cmscripts = os.path.join(td, "scripts"); os.makedirs(cmscripts)    # SCRIPTS_DIR==BUNDLED -> no helper action
        for name in HELPERS:
            open(os.path.join(cmscripts, name), "w").write(f"#!/usr/bin/env bash\n# {name}\n")
        cmtpl = os.path.join(td, "tpl"); os.makedirs(cmtpl)
        open(os.path.join(cmtpl, "required-permissions.md"), "w").write(
            "## Needed allow-list entries\n- `Bash(x *)`\n")

        def cm_fresh(fn):
            p = os.path.join(td, fn)
            json.dump({"hooks": {"PreToolUse": [GUARD_HOOK]}, "permissions": {"allow": ["Bash(x *)"]}},
                      open(p, "w"))
            return p

        def cmov(settings_path, meter_bundle=cmbundle, meter_dest=cmdest):
            return {"ORCHESTRATE_SETTINGS": settings_path, "ORCHESTRATE_TEMPLATES_DIR": cmtpl,
                    "ORCHESTRATE_SETTINGS_FILES": settings_path,
                    "ORCHESTRATE_GUARD": cmguard, "ORCHESTRATE_BUNDLED_GUARD": cmguard,
                    "ORCHESTRATE_SCRIPTS_DIR": cmscripts, "ORCHESTRATE_BUNDLED_SCRIPTS_DIR": cmscripts,
                    "ORCHESTRATE_CTXMETER": meter_dest, "ORCHESTRATE_BUNDLED_CTXMETER": meter_bundle}

        # Dry-run previews the meter wiring + deploy, writes nothing.
        c1 = cm_fresh("c1.json")
        rc, out = run(["configure"], env_overrides=cmov(c1))
        check("#228: dry-run previews the context-budget meter hook + DEPLOY, writes nothing",
              rc == 0 and "context-budget meter" in out and not os.path.exists(cmdest)
              and ctxmeter_exact_matchers(c1) == set())
        # --apply wires the PostToolUse "*" hook + deploys the meter script (executable).
        rc, out = run(["configure", "--apply", "--yes"], env_overrides=cmov(c1))
        meter_deployed = (os.path.isfile(cmdest)
                          and open(cmdest, "rb").read() == open(cmbundle, "rb").read()
                          and bool(os.stat(cmdest).st_mode & 0o111))
        check("#228: configure --apply wires the PostToolUse meter hook + deploys the meter script",
              rc == 0 and ctxmeter_exact_matchers(c1) == {"*"} and meter_deployed)
        # Idempotent: second --apply makes no meter change.
        rc, out = run(["configure", "--apply", "--yes"], env_overrides=cmov(c1))
        check("#228: configure is idempotent once the meter is wired (no new meter hook line)",
              rc == 0 and "context-budget meter" not in out)
        # #425: refreshing a differing deployed meter BACKS IT UP byte-identically to <dest>.bak.
        _cold = b"#!/usr/bin/env bash\n# drifted meter\nexit 0\n"
        open(cmdest, "wb").write(_cold)
        _cbak = cmdest + ".bak"
        rc, out = run(["configure", "--apply", "--yes"], env_overrides=cmov(c1))
        check("#425: refreshing the deployed meter BACKS UP the old copy byte-identically to <dest>.bak",
              rc == 0 and os.path.isfile(_cbak) and open(_cbak, "rb").read() == _cold
              and open(cmdest, "rb").read() == open(cmbundle, "rb").read())
        # A DIRECTORY at <dest>.bak: REFUSE, old copy intact, loud rc1.
        open(cmdest, "wb").write(b"#!/usr/bin/env bash\n# drifted meter again\n")
        os.remove(_cbak); os.makedirs(_cbak)
        rc, out = run(["configure", "--apply", "--yes"], env_overrides=cmov(c1))
        check("#425: a failed meter backup REFUSES the refresh (old copy intact)",
              "drifted meter again" in open(cmdest).read())
        check("#425: the meter-backup refusal is REPORTED (rc1 + refusal message)",
              rc == 1 and "refusing to replace it unbacked" in out)
        shutil.rmtree(_cbak)
        run(["configure", "--apply", "--yes"], env_overrides=cmov(c1))  # restore to current
        # --no-ctxmeter omits the meter hook AND does not deploy the meter script.
        c2 = cm_fresh("c2.json")
        cmdest2 = os.path.join(td, "deployed2", "orchestrate-context-meter.sh")
        rc, out = run(["configure", "--apply", "--yes", "--no-ctxmeter"],
                      env_overrides=cmov(c2, meter_dest=cmdest2))
        check("#228: --no-ctxmeter omits the meter hook and does not deploy the meter script",
              rc == 0 and ctxmeter_exact_matchers(c2) == set() and not os.path.exists(cmdest2))
        # doctor WARNs (never FAILs) when the meter is not wired; names the configure remedy.
        c3 = cm_fresh("c3.json")  # guard wired, meter absent + not deployed
        rc, out = run(["doctor"], env_overrides=cmov(c3, meter_dest=os.path.join(td, "nope.sh")), tmux=True)
        check("#228: doctor WARNs (not FAILs) when the meter hook is missing + names the remedy",
              "[WARN]" in out and "context-budget meter hook (PostToolUse) not wired" in out
              and "configure --apply" in out and "[FAIL] advisory context-budget meter" not in out)
        # Missing bundled meter source: WARN, no crash, no meter hook wired.
        c4 = cm_fresh("c4.json")
        rc, out = run(["configure", "--apply", "--yes"],
                      env_overrides=cmov(c4, meter_bundle=os.path.join(td, "no-meter-src.sh")))
        check("#228: a missing bundled meter source WARNs + wires no meter hook (no crash)",
              "meter script" in out and "missing" in out.lower() and ctxmeter_exact_matchers(c4) == set())

    # #162: read-only `init` SessionStart advisory. STRICTLY read-only (settings byte-identical
    # before/after), SILENT on a clean cascade, advisory on a shadow, exit 0 on EVERY path including
    # a scan/parse error, no required args, no git-repo assumption.
    with tempfile.TemporaryDirectory() as td:
        clean = os.path.join(td, "clean.json")
        json.dump({"permissions": {"allow": ["Bash(gh pr view *)"]}}, open(clean, "w"))
        shadow = os.path.join(td, "shadow.json")
        json.dump({"permissions": {"allow": ["Bash(gh pr *)"]}}, open(shadow, "w"))
        bad = os.path.join(td, "bad.json")
        open(bad, "w").write("not json {")

        def init_ov(cascade):
            # Pin the cascade to ONLY the given fixture (no real ~/.claude, no git project files).
            return {"ORCHESTRATE_SETTINGS_FILES": cascade}

        # Clean cascade: exit 0, ZERO stdout (no per-session-start noise).
        rc, out = run(["init"], env_overrides=init_ov(clean))
        check("#162: init is SILENT on a clean cascade (exit 0, no stdout)",
              rc == 0 and out.strip() == "")

        # Read-only: the clean settings file is byte-identical before/after init.
        before = open(clean, "rb").read()
        run(["init"], env_overrides=init_ov(clean))
        check("#162: init never mutates a clean settings file (byte-identical)",
              open(clean, "rb").read() == before)

        # Shadow present: exit 0 + advisory naming `configure --apply`.
        rc, out = run(["init"], env_overrides=init_ov(shadow))
        check("#162: init prints the advisory (naming configure --apply) on a shadowed cascade",
              rc == 0 and "configure --apply" in out and "shadows the merge gate" in out)

        # Read-only: the shadowed settings file is byte-identical before/after init (NEVER narrows).
        before_sh = open(shadow, "rb").read()
        run(["init"], env_overrides=init_ov(shadow))
        check("#162: init never mutates a shadowed settings file (read-only; configure narrows, init does not)",
              open(shadow, "rb").read() == before_sh)

        # Parse error in the cascade: exit 0, NO traceback, NO stdout advisory (init stays silent;
        # the unparseable-file HARD-FAIL is doctor's job, not the SessionStart surface).
        rc, out = run(["init"], env_overrides=init_ov(bad))
        check("#162: init exits 0 with no traceback on an unparseable cascade file",
              rc == 0 and "Traceback" not in out)

        # No required args: `init` alone parses + runs (no --repo / --team needed).
        rc, out = run(["init"], env_overrides=init_ov(clean))
        check("#162: init requires no args (runs with `init` alone)", rc == 0)

        # No git-repo assumption: with an empty cascade override and CWD that may have no project
        # files, init still exits 0 silently (the scan degrades gracefully with no git toplevel).
        empty = os.path.join(td, "noexist.json")  # path does not exist -> skipped silently
        rc, out = run(["init"], env_overrides=init_ov(empty))
        check("#162: init exits 0 + silent when the cascade points at a non-existent file (no git assumption)",
              rc == 0 and out.strip() == "")

    # #162: configure --apply DEPLOYS the setup script to the stable path + WIRES the SessionStart
    # init hook (idempotently); doctor WARNs (never FAILs) when the hook is missing; doctor STILL
    # HARD-FAILs on a shadow (the init advisory does not soften the authoritative check).
    def session_init_commands(path):
        s = json.load(open(path))
        ss = s.get("hooks", {}).get("SessionStart", [])
        return [h.get("command", "") for b in ss for h in b.get("hooks", [])]
    with tempfile.TemporaryDirectory() as td:
        sbundle = os.path.join(td, "orchestrate-setup.py")  # bundled setup fixture (deployable)
        open(sbundle, "w").write("#!/usr/bin/env python3\n# fixture setup\n")
        sdest = os.path.join(td, "deployed", "orchestrate-setup.py")
        iguard = os.path.join(td, "guard.sh"); write_stub_guard(iguard)  # GUARD==BUNDLED -> current
        iscripts = os.path.join(td, "scripts"); os.makedirs(iscripts)    # SCRIPTS==BUNDLED -> no helper
        for name in HELPERS:
            open(os.path.join(iscripts, name), "w").write(f"#!/usr/bin/env bash\n# {name}\n")
        itpl = os.path.join(td, "tpl"); os.makedirs(itpl)
        open(os.path.join(itpl, "required-permissions.md"), "w").write(
            "## Needed allow-list entries\n- `Bash(x *)`\n")

        def isettings(fn):
            p = os.path.join(td, fn)
            json.dump({"hooks": {"PreToolUse": [GUARD_HOOK]}, "permissions": {"allow": ["Bash(x *)"]}},
                      open(p, "w"))
            return p

        def iov(settings_path, setup_bundle=sbundle, setup_dest=sdest):
            return {"ORCHESTRATE_SETTINGS": settings_path, "ORCHESTRATE_TEMPLATES_DIR": itpl,
                    "ORCHESTRATE_SETTINGS_FILES": settings_path,
                    "ORCHESTRATE_GUARD": iguard, "ORCHESTRATE_BUNDLED_GUARD": iguard,
                    "ORCHESTRATE_SCRIPTS_DIR": iscripts, "ORCHESTRATE_BUNDLED_SCRIPTS_DIR": iscripts,
                    "ORCHESTRATE_BUNDLED_SETUP": setup_bundle, "ORCHESTRATE_SETUP_DEST": setup_dest}

        # Dry-run previews the setup DEPLOY + SessionStart wiring, writes nothing.
        i1 = isettings("i1.json")
        rc, out = run(["configure"], env_overrides=iov(i1))
        check("#162: dry-run previews setup DEPLOY + SessionStart wiring, writes nothing",
              rc == 0 and "SessionStart" in out and not os.path.exists(sdest)
              and session_init_commands(i1) == [])

        # --apply deploys the setup script (executable, content matches) + wires the SessionStart hook.
        rc, out = run(["configure", "--apply", "--yes"], env_overrides=iov(i1))
        setup_deployed = (os.path.isfile(sdest)
                          and open(sdest, "rb").read() == open(sbundle, "rb").read()
                          and bool(os.stat(sdest).st_mode & 0o111))
        EXPECT_CMD = 'python3 "$HOME/.claude/scripts/orchestrate-setup.py" init 2>/dev/null || true'
        check("#162: configure --apply deploys the setup script (executable) + wires SessionStart",
              rc == 0 and setup_deployed and session_init_commands(i1) == [EXPECT_CMD])

        # The deployed setup script is callable: `init` subcommand exits 0 against it.
        p = subprocess.run([sys.executable, sdest, "init"],
                           env={**isolated_env(), "ORCHESTRATE_SETTINGS_FILES": i1},
                           capture_output=True, text=True, timeout=120)  # load-tolerant: CI runs harnesses 4-wide
        check("#162: the deployed setup script is callable (init exits 0)", p.returncode == 0)

        # Idempotent: a second --apply adds no duplicate SessionStart entry (still exactly one).
        rc, out = run(["configure", "--apply", "--yes"], env_overrides=iov(i1))
        check("#162: configure is idempotent once SessionStart is wired (no duplicate entry)",
              rc == 0 and session_init_commands(i1) == [EXPECT_CMD])

        # #425: refreshing a differing deployed setup script BACKS IT UP byte-identically to <dest>.bak.
        _iold = b"#!/usr/bin/env python3\n# drifted setup\n"
        open(sdest, "wb").write(_iold)
        _ibak = sdest + ".bak"
        rc, out = run(["configure", "--apply", "--yes"], env_overrides=iov(i1))
        check("#425: refreshing the deployed setup script BACKS UP the old copy byte-identically to <dest>.bak",
              rc == 0 and os.path.isfile(_ibak) and open(_ibak, "rb").read() == _iold
              and open(sdest, "rb").read() == open(sbundle, "rb").read())
        # A DIRECTORY at <dest>.bak: REFUSE, old copy intact, loud rc1.
        open(sdest, "wb").write(b"#!/usr/bin/env python3\n# drifted setup again\n")
        os.remove(_ibak); os.makedirs(_ibak)
        rc, out = run(["configure", "--apply", "--yes"], env_overrides=iov(i1))
        check("#425: a failed setup-script backup REFUSES the refresh (old copy intact)",
              "drifted setup again" in open(sdest).read())
        check("#425: the setup-script-backup refusal is REPORTED (rc1 + refusal message)",
              rc == 1 and "refusing to replace it unbacked" in out)
        shutil.rmtree(_ibak)
        run(["configure", "--apply", "--yes"], env_overrides=iov(i1))  # restore to current

        # Missing bundled setup source: no deploy, NO SessionStart wiring (no crash).
        i2 = isettings("i2.json")
        rc, out = run(["configure", "--apply", "--yes"],
                      env_overrides=iov(i2, setup_bundle=os.path.join(td, "no-setup-src.py"),
                                        setup_dest=os.path.join(td, "deployed2", "orchestrate-setup.py")))
        check("#162: a missing bundled setup source wires no SessionStart hook (no crash)",
              session_init_commands(i2) == [])

        # doctor WARNs (never FAILs) when the SessionStart hook is missing; names the remedy.
        i3 = isettings("i3.json")  # guard wired, SessionStart absent
        rc, out = run(["doctor"], env_overrides=iov(i3, setup_dest=os.path.join(td, "nope.py")), tmux=True)
        check("#162: doctor WARNs (not FAILs) when the SessionStart init hook is missing + names the remedy",
              "[WARN] SessionStart shadow-advisory init hook" in out and "configure --apply" in out
              and "[FAIL] SessionStart" not in out)

        # doctor STILL HARD-FAILs on a shadow (the init WARN advisory does NOT soften the authority).
        ishadow = os.path.join(td, "ishadow.json")
        json.dump({"hooks": {"PreToolUse": [GUARD_HOOK]},
                   "permissions": {"allow": ["Bash(x *)", "Bash(gh pr *)"]}}, open(ishadow, "w"))
        rc, out = run(["doctor"], env_overrides=iov(ishadow), tmux=True)
        check("#162: doctor STILL HARD-FAILs on a merge-gate shadow (init advisory does not soften it)",
              rc == 1 and "SHADOW" in out and "doctor: HARD-FAIL" in out)

    # #133 F4: check_helpers_stale WARNs on the "deploy" (fresh install, 0/N deployed) and
    # "unreadable" actions - a fresh install with helpers not yet deployed must NOT falsely PASS.
    with tempfile.TemporaryDirectory() as td:
        hbundle = os.path.join(td, "hbundle"); os.makedirs(hbundle)
        for name in HELPERS:
            open(os.path.join(hbundle, name), "w").write(f"#!/usr/bin/env bash\n# fixture {name}\n")
        hguard = os.path.join(td, "hguard.sh"); write_stub_guard(hguard)
        htpl = os.path.join(td, "htpl"); os.makedirs(htpl)
        open(os.path.join(htpl, "required-permissions.md"), "w").write(
            "## Needed allow-list entries\n- `Bash(x *)`\n")
        hs = os.path.join(td, "settings.json")
        json.dump({"hooks": {"PreToolUse": [GUARD_HOOK]}, "permissions": {"allow": ["Bash(x *)"]}}, open(hs, "w"))

        def hov_for(scripts_dir):
            return {"ORCHESTRATE_SETTINGS": hs, "ORCHESTRATE_TEMPLATES_DIR": htpl,
                    "ORCHESTRATE_SETTINGS_FILES": hs, "ORCHESTRATE_GUARD": hguard,
                    "ORCHESTRATE_BUNDLED_GUARD": hguard,
                    "ORCHESTRATE_SCRIPTS_DIR": scripts_dir, "ORCHESTRATE_BUNDLED_SCRIPTS_DIR": hbundle}

        # Fresh install: SCRIPTS_DIR empty, 0/N helpers deployed -> WARN "not yet deployed", NOT PASS.
        empty_dest = os.path.join(td, "empty-dest")  # absent dir -> every helper action == 'deploy'
        rc, out = run(["doctor"], env_overrides=hov_for(empty_dest), tmux=True)
        check("#133 F4: doctor WARNs (not PASS) on a fresh install with 0/N helpers deployed (deploy action)",
              "[WARN] PR-lifecycle helper(s) not yet deployed" in out
              and "[PASS] deployed helper scripts match" not in out)

        # Unreadable deployed helper: all deployed + identical except one chmod 000 -> WARN "unreadable".
        un_dest = os.path.join(td, "un-dest"); os.makedirs(un_dest)
        for name in HELPERS:
            d = os.path.join(un_dest, name)
            with open(d, "wb") as fo:
                fo.write(open(os.path.join(hbundle, name), "rb").read())
            os.chmod(d, 0o755)
        one = os.path.join(un_dest, HELPERS[0]); os.chmod(one, 0o000)
        if os.geteuid() != 0 and not os.access(one, os.R_OK):
            rc, out = run(["doctor"], env_overrides=hov_for(un_dest), tmux=True)
            check("#133 F4: doctor WARNs (not PASS) on an unreadable deployed helper (unreadable action)",
                  "[WARN] deployed helper script(s) exist but are unreadable" in out
                  and "[PASS] deployed helper scripts match" not in out)
            os.chmod(one, 0o755)  # restore so TemporaryDirectory cleanup can remove it
        else:
            check("#133 F4: unreadable-helper case SKIPPED (running as root or fs ignores 000)", True)

    # #71: configure NARROWS a blanket `gh pr` allow-rule that shadows the merge gate.
    # The blanket specifier text lives only INSIDE Bash(...) wrappers (never on a command
    # line), and the 'merge' literal is assembled from pieces so no source line carries the
    # trigger triple for the live PreToolUse Bash hook.
    with tempfile.TemporaryDirectory() as td:
        PR = "gh pr "
        ME = "merge"
        ntpl = os.path.join(td, "templates"); os.makedirs(ntpl)
        # A required-permissions.md whose floor hook + allow entries are ALREADY satisfied by
        # the fixture below, so configure's ADD step is a no-op and only narrowing runs.
        open(os.path.join(ntpl, "required-permissions.md"), "w").write(
            "## Needed allow-list entries\n- `Bash(" + PR + "view *)`\n## Guardrails\n- nothing\n")
        WIREDHOOK = {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [
            {"type": "command", "command": 'bash "$HOME/.claude/scripts/orchestrate-guard.sh"'}]}]}}

        def narrow_fixture(allow):
            """Write a settings file pre-wired with the floor hook so configure's ADD step is
            a no-op and only the shadow-narrowing path exercises. Returns its path."""
            p = os.path.join(td, "ncfg.json")
            d = dict(WIREDHOOK); d["permissions"] = {"allow": allow}
            json.dump(d, open(p, "w"))
            return p

        def nov(path):
            # SETTINGS == the only cascade file, so doctor + configure see the same single file.
            return {"ORCHESTRATE_SETTINGS": path, "ORCHESTRATE_TEMPLATES_DIR": ntpl,
                    "ORCHESTRATE_SETTINGS_FILES": path}

        # (a) Happy path: a blanket `gh pr *` shadow is narrowed; afterward the doctor shadow
        # scan PASSES on that cascade file (the gate is restored).
        blanket = "Bash(" + PR + "*)"
        ncfg = narrow_fixture(["Bash(" + PR + "view *)", blanket, "Read(*)"])
        # doctor first CONFIRMS the shadow exists (rc1).
        rc, out = run(["doctor"], env_overrides=nov(ncfg))
        check("#71: pre-narrow doctor flags the gh-pr blanket shadow (rc1)",
              rc == 1 and "SHADOW" in out and blanket in out)
        # configure dry-run PREVIEWS the narrow, writes nothing.
        rc, out = run(["configure"], env_overrides=nov(ncfg))
        before = json.load(open(ncfg))
        check("#71: configure dry-run previews the narrow, writes nothing",
              "NARROW" in out and "remove " + blanket in out and blanket in before["permissions"]["allow"])
        # configure --apply narrows it.
        rc, out = run(["configure", "--apply", "--yes"], env_overrides=nov(ncfg))
        after = json.load(open(ncfg))["permissions"]["allow"]
        narrowed_ok = (blanket not in after
                       and ("Bash(" + PR + "view *)") in after
                       and ("Bash(" + PR + "comment *)") in after
                       and not any(ME in r for r in after))  # merge stays omitted
        check("#71: configure --apply narrows the blanket (merge omitted)", narrowed_ok)
        check("#71: configure --apply backs up the file before narrowing",
              os.path.exists(ncfg + ".bak"))
        # Atomic write (CR #72): the temp file is os.replace'd onto the target and never left
        # behind, and the target is always complete/parseable (no truncate-then-write window).
        leftover_tmp = [f for f in os.listdir(td) if f.startswith(".orch-tmp-")]
        check("#71: atomic narrow leaves no temp file behind + target stays valid JSON",
              not leftover_tmp and isinstance(json.load(open(ncfg)), dict))
        # bak preserves the pre-narrow blanket.
        check("#71: backup retains the original blanket",
              blanket in json.load(open(ncfg + ".bak"))["permissions"]["allow"])
        # The doctor shadow scan now PASSES on that cascade file.
        rc, out = run(["doctor"], env_overrides=nov(ncfg))
        check("#71: post-narrow doctor shadow scan PASSES (rc0, no shadow)",
              "SHADOW" not in out and "no settings-cascade rule shadows" in out)

        # (b) Idempotency: running configure again is a no-op (already narrowed, no shadow).
        os.remove(ncfg + ".bak")
        rc, out = run(["configure", "--apply", "--yes"], env_overrides=nov(ncfg))
        check("#71: re-running configure is a no-op once narrowed (no NARROW, no new bak)",
              rc == 0 and "NARROW" not in out and not os.path.exists(ncfg + ".bak"))

        # (b2) The `gh pr:*` colon-boundary blanket form is also narrowed.
        colon = "Bash(" + PR.rstrip() + ":*)"
        ncfg2 = os.path.join(td, "ncfg2.json")
        d = dict(WIREDHOOK); d["permissions"] = {"allow": [colon]}
        json.dump(d, open(ncfg2, "w"))
        rc, out = run(["configure", "--apply", "--yes"], env_overrides=nov(ncfg2))
        after2 = json.load(open(ncfg2))["permissions"]["allow"]
        check("#71: `gh pr:*` colon blanket is narrowed too (merge omitted)",
              colon not in after2 and ("Bash(" + PR + "view *)") in after2
              and not any(ME in r for r in after2))

        # (c) A broader-scope shadow (`gh *`) is SURFACED, NOT rewritten.
        broad = "Bash(gh *)"
        ncfg3 = os.path.join(td, "ncfg3.json")
        # Include the required allow entry so configure's ADD step is a no-op and only the
        # cascade narrow path runs (so a stray ADD-path .bak does not confuse this assertion).
        d = dict(WIREDHOOK); d["permissions"] = {"allow": ["Bash(" + PR + "view *)", broad, "Read(*)"]}
        json.dump(d, open(ncfg3, "w"))
        rc, out = run(["configure", "--apply", "--yes"], env_overrides=nov(ncfg3))
        after3 = json.load(open(ncfg3))["permissions"]["allow"]
        check("#71: broader `gh *` shadow is surfaced for human resolution, NOT rewritten",
              rc == 1 and "HUMAN resolution" in out and broad in after3
              and not os.path.exists(ncfg3 + ".bak"))

        # (d) An unparseable cascade file in the narrow path is SKIPPED, not clobbered.
        # SETTINGS itself stays parseable (so configure's own preamble does not bail);
        # a SECOND cascade file is the unparseable one carrying the shadow scan target.
        good_primary = os.path.join(td, "primary.json")
        json.dump(WIREDHOOK, open(good_primary, "w"))  # parseable, no shadow
        badcasc = os.path.join(td, "badcasc.json")
        open(badcasc, "w").write("{not valid json")
        unparse_ov = {"ORCHESTRATE_SETTINGS": good_primary, "ORCHESTRATE_TEMPLATES_DIR": ntpl,
                      "ORCHESTRATE_SETTINGS_FILES": good_primary + ":" + badcasc}
        rc, out = run(["configure", "--apply", "--yes"], env_overrides=unparse_ov)
        check("#71: unparseable cascade file is reported + skipped, never clobbered",
              rc == 1 and badcasc in out and open(badcasc).read() == "{not valid json"
              and not os.path.exists(badcasc + ".bak"))

        # (e) Aborting the y/N declines the narrow (no write, no bak).
        ncfg5 = os.path.join(td, "ncfg5.json")
        d = dict(WIREDHOOK); d["permissions"] = {"allow": [blanket]}
        json.dump(d, open(ncfg5, "w"))
        # Drive an interactive (no --yes) --apply with 'n' on stdin via a subprocess wrapper.
        # isolated_env(), NOT dict(os.environ): this interactive --apply runs the same deploy
        # pass as run(), so a raw environ here deployed into the real ~/.claude/scripts.
        env5 = isolated_env(); env5["TMUX"] = TEST_TMUX; env5.update(nov(ncfg5))
        env5["ORCHESTRATE_BUNDLED_STEER"] = "/nonexistent/steer-bundled.sh"  # steer isolation (#95)
        env5["ORCHESTRATE_STEER"] = "/nonexistent/steer-deployed.sh"
        p5 = subprocess.run([sys.executable, SCRIPT, "configure", "--apply"], env=env5,
                            input="n\n", capture_output=True, text=True, timeout=120)  # load-tolerant: CI runs harnesses 4-wide
        check("#71: declining the narrow y/N leaves the file unchanged (no bak)",
              "aborted" in (p5.stdout + p5.stderr)
              and blanket in json.load(open(ncfg5))["permissions"]["allow"]
              and not os.path.exists(ncfg5 + ".bak"))

    # #327 defect 2: doctor WARNs when a settings-cascade PreToolUse hook reads only
    # $TOOL_INPUT (never delivered - Claude Code puts the payload on stdin) and shows no
    # evidence of reading stdin. WARN-only: never touches settings.json, never hard-fails.
    with tempfile.TemporaryDirectory() as td327:
        def hook_fixture(command, extra_perms=None):
            p = os.path.join(td327, f"cfg-{abs(hash(command))}.json")
            d = {"hooks": {"PreToolUse": [{"matcher": "Write", "hooks": [
                {"type": "command", "command": command}]}]}}
            if extra_perms is not None:
                d["permissions"] = {"allow": extra_perms}
            json.dump(d, open(p, "w"))
            return p

        def hov(path):
            return {"ORCHESTRATE_SETTINGS": path, "ORCHESTRATE_SETTINGS_FILES": path}

        toolinput_only = ('file=$(echo "$TOOL_INPUT" | jq -r \'.file_path // empty\' '
                           '2>/dev/null); if [ -n "$file" ]; then exit 2; fi')
        p_toolinput_only = hook_fixture(toolinput_only)
        rc, out = run(["doctor"], env_overrides=hov(p_toolinput_only))
        check("#327: TOOL_INPUT-only hook -> WARN naming the file, matcher + hook command",
              "reads only $TOOL_INPUT and never stdin" in out and p_toolinput_only in out
              and "PreToolUse[Write]" in out and toolinput_only in out)

        stdin_first = ('INPUT=$(cat); file=$(echo "$INPUT" | jq -r '
                        '\'.tool_input.file_path // empty\'); if [ -n "$file" ]; then exit 2; fi')
        p_stdin_first = hook_fixture(stdin_first)
        rc, out = run(["doctor"], env_overrides=hov(p_stdin_first))
        check("#327: stdin-first hook (no $TOOL_INPUT at all) -> no WARN",
              "never fires" not in out
              and "no PreToolUse hook reads only $TOOL_INPUT" in out)

        both = ('INPUT=$(cat); if [ -n "$INPUT" ]; then '
                'file=$(echo "$INPUT" | jq -r \'.tool_input.file_path // empty\'); else '
                'file=$(echo "$TOOL_INPUT" | jq -r \'.file_path // empty\'); fi; '
                'if [ -n "$file" ]; then exit 2; fi')
        p_both = hook_fixture(both)
        rc, out = run(["doctor"], env_overrides=hov(p_both))
        check("#327: hook reading stdin FIRST with $TOOL_INPUT as legacy fallback -> no WARN",
              "never fires" not in out
              and "no PreToolUse hook reads only $TOOL_INPUT" in out)

        unrelated = 'echo "hello world" >&2'
        p_unrelated = hook_fixture(unrelated)
        rc, out = run(["doctor"], env_overrides=hov(p_unrelated))
        check("#327: unrelated hook (no $TOOL_INPUT reference) -> no WARN",
              "never fires" not in out
              and "no PreToolUse hook reads only $TOOL_INPUT" in out)

        # Malformed settings: same convention check_merge_gate_shadows uses for an
        # unparseable cascade file, demoted here to WARN (this check never hard-fails).
        p_bad = os.path.join(td327, "bad.json")
        open(p_bad, "w").write("{not valid json")
        rc, out = run(["doctor"], env_overrides=hov(p_bad))
        check("#327: unparseable cascade file -> reported, never crashes, never hard-fails here",
              "could not be scanned" in out and p_bad in out)

        # Fix round 1 (adversarial review of 2d29034): H1 false negatives + H2 false
        # positive, reproduced with the EXACT command shapes from review-hookcheck.md.
        def warned(cmd):
            p = hook_fixture(cmd)
            rc, out = run(["doctor"], env_overrides=hov(p))
            return "never fires" in out

        # H1a: a bare `cat` reading an UNRELATED file must not credit the command as
        # reading stdin - the hook is still genuinely stdin-blind (broken jq is unchanged).
        h1a = ('file=$(echo "$TOOL_INPUT" | jq -r .file_path); cat /etc/hostname >/dev/null; '
               'if [ -n "$file" ]; then exit 2; fi')
        check("#327 H1a: cat over an UNRELATED file -> still WARNS (not credited as stdin)",
              warned(h1a))

        # H1b: `jq ... <<< "$TOOL_INPUT"` feeds the herestring from $TOOL_INPUT itself, not
        # real stdin - mirrors the existing pipe-from-$TOOL_INPUT exclusion onto `<<<`.
        h1b = 'file=$(jq -r .file_path <<< "$TOOL_INPUT"); if [ -n "$file" ]; then exit 2; fi'
        check("#327 H1b: jq herestring fed from $TOOL_INPUT -> still WARNS",
              warned(h1b))

        # H1c: same as H1b but via a heredoc body that is just $TOOL_INPUT.
        h1c = ('file=$(jq -r .file_path <<EOF\n$TOOL_INPUT\nEOF\n); '
               'if [ -n "$file" ]; then exit 2; fi')
        check("#327 H1c: jq heredoc body is $TOOL_INPUT -> still WARNS",
              warned(h1c))

        # H1d: an EARLIER, harmless file-fed jq call must not short-circuit past the REAL
        # broken jq call later in the same command.
        h1d = ('config=$(jq -r .x /etc/hostname 2>/dev/null); '
               'file=$(echo "$TOOL_INPUT" | jq -r .file_path); '
               'if [ -n "$file" ]; then exit 2; fi')
        check("#327 H1d: an earlier file-fed jq call does not mask the later broken one",
              warned(h1d))

        # H1e: `read -r x < /etc/hostname` consumes a FILE redirect, not stdin - must not be
        # credited as reading stdin either.
        h1e = ('file=$(echo "$TOOL_INPUT" | jq -r .file_path); read -r x < /etc/hostname; '
               'if [ -n "$file" ]; then exit 2; fi')
        check("#327 H1e: read with a FILE redirect -> still WARNS (not credited as stdin)",
              warned(h1e))

        # H2: a hook reading real stdin via a NON-jq/cat/read idiom (python's sys.stdin) with
        # $TOOL_INPUT as a documented ${VAR:-...} fallback must NOT be flagged - the fallback
        # STRUCTURE around $TOOL_INPUT is itself evidence of the legacy-fallback shape.
        h2 = ('OUT=$(python3 -c "import sys,json; d=json.load(sys.stdin); '
              'print(d.get(\'tool_input\',{}).get(\'file_path\',\'\'))" 2>/dev/null); '
              'file=${OUT:-$(echo "$TOOL_INPUT" | jq -r .file_path 2>/dev/null)}; '
              'if [ -n "$file" ]; then exit 2; fi')
        check("#327 H2: python sys.stdin primary + $TOOL_INPUT as a ${VAR:-...} fallback -> no WARN",
              not warned(h2))

        # PR #484 review round (CR 4109938752): ONE fallback-shaped $TOOL_INPUT must not
        # suppress the WARN when ANOTHER reference reads $TOOL_INPUT directly.
        mixed = ('x=${A:-$TOOL_INPUT}; file=$(echo "$TOOL_INPUT" | jq -r .file_path); '
                 'if [ -n "$file" ]; then exit 2; fi')
        check("#484 CR: a fallback-shaped $TOOL_INPUT plus a DIRECT one -> still WARNS",
              warned(mixed))

        # PR #484 (Copilot 4109933807): a herestring/heredoc of a LITERAL constant replaces
        # stdin with text that is never the payload, so it is not evidence of reading stdin.
        lit_here = ('probe=$(jq -r .x <<< \'{}\'); file=$(echo "$TOOL_INPUT" | jq -r .file_path); '
                    'if [ -n "$file" ]; then exit 2; fi')
        check("#484 Copilot: jq over a LITERAL herestring -> still WARNS", warned(lit_here))
        lit_doc = ('probe=$(jq -r .x <<EOF\n{}\nEOF\n); file=$(echo "$TOOL_INPUT" | jq -r .file_path); '
                   'if [ -n "$file" ]; then exit 2; fi')
        check("#484 Copilot: jq over a LITERAL heredoc body -> still WARNS", warned(lit_doc))
        var_here = ('INPUT=$(python3 -c "import sys; print(sys.stdin.read())"); '
                    'file=$(jq -r .tool_input.file_path <<< "$INPUT"); '
                    'if [ -n "$file" ]; then exit 2; fi')
        check("#484 Copilot: a herestring feeding a VARIABLE (captured stdin) -> no WARN",
              not warned(var_here))

        # PR #484 (Copilot 4109933823): a malformed-but-valid-JSON PreToolUse shape must be
        # skipped, never crash doctor with a traceback. The malformed file goes in the CASCADE
        # only (ORCHESTRATE_SETTINGS_FILES, what check_toolinput_only_hooks reads); the primary
        # ORCHESTRATE_SETTINGS stays a clean fixture, because the pre-existing _load_settings /
        # check_guard_wired readers are a separate surface this PR does not touch.
        p_clean = hook_fixture(unrelated)

        def cov(path):
            return {"ORCHESTRATE_SETTINGS": p_clean, "ORCHESTRATE_SETTINGS_FILES": path}

        for label, shape in [("string block", ["bad"]),
                             ("string hook", [{"matcher": "Write", "hooks": ["bad"]}]),
                             ("hooks not a list", [{"matcher": "Write", "hooks": {"x": 1}}]),
                             ("PreToolUse a dict", {"x": 1})]:
            pm = os.path.join(td327, f"malformed-{abs(hash(label))}.json")
            json.dump({"hooks": {"PreToolUse": shape}}, open(pm, "w"))
            rc, out = run(["doctor"], env_overrides=cov(pm))
            check(f"#484 Copilot: malformed PreToolUse ({label}) -> no traceback",
                  "Traceback" not in out)

        # PR #484 (Copilot 4109933850): invalid UTF-8 in a cascade file -> WARN, not a traceback.
        p_utf = os.path.join(td327, "bad-utf8.json")
        open(p_utf, "wb").write(b'{"hooks": "\xff\xfe"}')
        rc, out = run(["doctor"], env_overrides=cov(p_utf))
        check("#484 Copilot: invalid UTF-8 cascade file -> 'could not be scanned', no traceback",
              "could not be scanned" in out and p_utf in out and "Traceback" not in out)

    # #327 defect 2: execute the corrected template snippet from required-permissions.md
    # directly (verify by RUNNING it, not by reading it) against a stdin payload for a
    # secrets-shaped path (must BLOCK, exit 2) and a harmless path (must ALLOW, exit 0).
    with tempfile.TemporaryDirectory() as td327b:
        reqperm = os.path.join(os.path.dirname(os.path.abspath(SCRIPT)), "..",
                                "skills", "orchestrate", "templates", "required-permissions.md")
        reqperm = os.path.normpath(reqperm)
        md = open(reqperm).read()
        m = re.search(r"```sh\n(#!/bin/sh\n.*?)\n```", md, re.S)
        check("#327: required-permissions.md carries the corrected hook template", bool(m))
        if m:
            hook_script = m.group(1)
            hook_path = os.path.join(td327b, "secrets-hook.sh")
            open(hook_path, "w").write(hook_script)
            os.chmod(hook_path, 0o755)

            def run_hook(file_path):
                payload = json.dumps({"tool_input": {"file_path": file_path, "content": "x"}})
                p = subprocess.run(["/bin/sh", hook_path], input=payload,
                                    capture_output=True, text=True, timeout=120)  # load-tolerant: CI runs harnesses 4-wide
                return p.returncode, p.stdout + p.stderr

            rc, out = run_hook("/tmp/probe.pem")
            check("#327: corrected template BLOCKS a .pem write (exit 2, executed not read)",
                  rc == 2)
            rc, out = run_hook("/tmp/probe.txt")
            check("#327: corrected template ALLOWS a harmless path (exit 0, executed not read)",
                  rc == 0)

            # PR #484 (CR 4109938757): with no jq on PATH the template must fail CLOSED (exit
            # 2), not read an empty path and pass silently. PATH holds only a dir of symlinks
            # to the few tools the script needs besides jq.
            nojq = os.path.join(td327b, "nojq-bin")
            os.mkdir(nojq)
            for tool in ("cat", "printf"):
                src = shutil.which(tool)
                if src:
                    os.symlink(src, os.path.join(nojq, tool))
            p = subprocess.run(["/bin/sh", hook_path],
                               input=json.dumps({"tool_input": {"file_path": "/tmp/probe.txt"}}),
                               capture_output=True, text=True, timeout=120,  # load-tolerant: CI runs harnesses 4-wide
                               env={"PATH": nojq})
            check("#484 CR: corrected template with jq MISSING -> fails closed (exit 2)",
                  p.returncode == 2 and "jq missing" in p.stderr)

            # H3: the comment must not claim content-based coverage the script never does -
            # verified by EXECUTION: a harmless-suffix file whose CONTENT looks like a secret
            # must still be ALLOWED (the hook is path-suffix-only), and the surrounding prose
            # must say so rather than claiming `.tool_input.content` coverage.
            payload = json.dumps({"tool_input": {"file_path": "/tmp/probe.txt",
                                                   "content": "AWS_SECRET_ACCESS_KEY=xyz"}})
            p = subprocess.run(["/bin/sh", hook_path], input=payload,
                                capture_output=True, text=True, timeout=120)  # load-tolerant: CI runs harnesses 4-wide
            check("#327 H3: a secret-shaped CONTENT in a harmless-named file is NOT caught "
                  "(the hook is path-suffix-only, matching the corrected comment)",
                  p.returncode == 0)
            # The comment MAY now mention `.tool_input.content` (to explain it is NOT read);
            # what must stay true is that no line of the SCRIPT itself extracts it (no jq
            # query against `.tool_input.content`, no `content=` assignment).
            script_lines = [ln for ln in hook_script.splitlines() if not ln.lstrip().startswith("#")]
            script_body = "\n".join(script_lines)
            check("#327 H3: the script body never extracts .tool_input.content (comment matches code)",
                  ".tool_input.content" not in script_body and "content=" not in script_body)
            check("#327 H3: required-permissions.md no longer claims content-based Write coverage",
                  "covers Write (new-file body)" not in md
                  and "FILE PATH SUFFIX ONLY" in md)

    # #68: slug derivation - _derive_repo_slug parses both SSH and HTTPS remote URL forms
    # and scaffold_artifacts renders the slug (not the raw path) into the brief's <REPO>.
    # Import the function directly from the module (no subprocess) to test the parser in
    # isolation without environment side-effects.
    import importlib.util
    _spec = importlib.util.spec_from_file_location("orchestrate_setup", SCRIPT)
    _mod = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(_mod)

    # SSH form: git@github.com:owner/name.git -> owner/name
    with tempfile.TemporaryDirectory() as td68:
        r_ssh = os.path.join(td68, "ssh-repo"); os.makedirs(r_ssh)
        subprocess.run(["git", "-C", r_ssh, "init", "-q"], check=True)
        subprocess.run(["git", "-C", r_ssh, "remote", "add", "origin",
                        "git@github.com:acme/widget.git"], check=True)
        slug = _mod._derive_repo_slug(r_ssh)
        check("#68 slug: SSH git@github.com:owner/name.git -> owner/name",
              slug == "acme/widget")

        # SSH form without .git suffix: git@github.com:owner/name -> owner/name
        subprocess.run(["git", "-C", r_ssh, "remote", "set-url", "origin",
                        "git@github.com:acme/widget"], check=True)
        slug = _mod._derive_repo_slug(r_ssh)
        check("#68 slug: SSH git@github.com:owner/name (no .git) -> owner/name",
              slug == "acme/widget")

        # HTTPS form: https://github.com/owner/name.git -> owner/name
        subprocess.run(["git", "-C", r_ssh, "remote", "set-url", "origin",
                        "https://github.com/acme/widget.git"], check=True)
        slug = _mod._derive_repo_slug(r_ssh)
        check("#68 slug: HTTPS https://github.com/owner/name.git -> owner/name",
              slug == "acme/widget")

        # HTTPS form without .git suffix: https://github.com/owner/name -> owner/name
        subprocess.run(["git", "-C", r_ssh, "remote", "set-url", "origin",
                        "https://github.com/acme/widget"], check=True)
        slug = _mod._derive_repo_slug(r_ssh)
        check("#68 slug: HTTPS https://github.com/owner/name (no .git) -> owner/name",
              slug == "acme/widget")

        # No remote -> SystemExit with a clear error message (never silently renders a path).
        r_noremote = os.path.join(td68, "noremote"); os.makedirs(r_noremote)
        subprocess.run(["git", "-C", r_noremote, "init", "-q"], check=True)
        try:
            _mod._derive_repo_slug(r_noremote)
            check("#68 slug: no remote -> SystemExit (error not raised)", False)
        except SystemExit as e:
            msg = str(e)
            check("#68 slug: no remote -> SystemExit with clear message",
                  "owner/name" in msg or "origin" in msg or "slug" in msg)

        # scaffold_artifacts renders the slug into the brief's body, not the raw repo path.
        # Wire a minimal fixture: templates dir with a pr-shipper-brief template.
        art68 = os.path.join(td68, "art"); os.makedirs(art68)
        tpl68 = os.path.join(td68, "templates"); os.makedirs(tpl68)
        open(os.path.join(tpl68, "pr-shipper-brief.md"), "w").write(
            "Repo: <REPO>\nStack: <STACK>\nPacing: <SPACING_MIN> minutes\n")
        # Set a fresh HTTPS remote for this scaffold test.
        subprocess.run(["git", "-C", r_ssh, "remote", "set-url", "origin",
                        "https://github.com/myorg/myrepo.git"], check=True)
        orig_artifacts = _mod.ARTIFACTS
        orig_templates = _mod.TEMPLATES
        _mod.ARTIFACTS = art68
        _mod.TEMPLATES = tpl68
        try:
            stack68, _triage68, brief68_path = _mod.scaffold_artifacts("t68", r_ssh, 12)
        finally:
            _mod.ARTIFACTS = orig_artifacts
            _mod.TEMPLATES = orig_templates
        brief68 = open(brief68_path).read()
        brief68_body = "\n".join(brief68.splitlines()[1:])  # skip header comment
        check("#68 scaffold: brief body contains slug not raw path",
              "myorg/myrepo" in brief68_body and r_ssh not in brief68_body)
        check("#68 scaffold: brief body has no <REPO> placeholder remaining",
              "<REPO>" not in brief68_body)
        check("#68 scaffold: brief body has no <STACK> placeholder remaining",
              "<STACK>" not in brief68_body)

    # #179: null-safe hook-presence walkers. A settings file with a present-but-null
    # `hooks` key ({"hooks": null}) or a null event list ({"hooks": {"PreToolUse": null}})
    # is valid JSON but bypasses a bare .get(default); the walkers must coalesce it and
    # return cleanly (no AttributeError/TypeError), not crash. #162 hardened
    # _session_init_hook_present; #179 extends the same pattern to _guard_hook_present and
    # _missing_steer_hook_blocks. Call each walker directly on the pathological inputs.
    print("\n  [#179: null-safe hook-presence walkers]")
    _null_settings = [
        ("hooks=null", {"hooks": None}),
        ("hooks.PreToolUse=null", {"hooks": {"PreToolUse": None}}),
        ("hooks.SessionStart=null", {"hooks": {"SessionStart": None}}),
        ("settings=null", None),
        ("hooks.PreToolUse=[null]", {"hooks": {"PreToolUse": [None]}}),
        # A null hook ENTRY inside a block's hooks list (Codoki #183: the inner `h`
        # must be coalesced too, not just the outer hooks/event/block levels).
        ("hooks.PreToolUse=[{matcher,hooks:[null]}]",
         {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [None]}],
                    "SessionStart": [{"hooks": [None]}]}}),
    ]
    for label, settings in _null_settings:
        try:
            g = _mod._guard_hook_present(settings)
            s = _mod._session_init_hook_present(settings)
            m = _mod._missing_steer_hook_blocks(settings)
            ok = (g is False) and (s is False) and isinstance(m, list)
            check(f"#179: walkers handle {label} cleanly (no crash)", ok)
        except (AttributeError, TypeError) as e:
            check(f"#179: walkers handle {label} cleanly (no crash) -- raised {type(e).__name__}", False)

    # #112: _derive_repo_slug parses the ssh:// URL form (additive; existing forms unchanged).
    # Also exercises the --slug override on `up` for belt-and-suspenders fallback.
    import importlib.util as _ilu112
    _spec112 = _ilu112.spec_from_file_location("orchestrate_setup", SCRIPT)
    _mod112 = _ilu112.module_from_spec(_spec112)
    _spec112.loader.exec_module(_mod112)

    with tempfile.TemporaryDirectory() as td112:
        r112 = os.path.join(td112, "repo112"); os.makedirs(r112)
        subprocess.run(["git", "-C", r112, "init", "-q"], check=True)

        # 3a: all three URL forms produce the correct owner/name slug.
        # --- SCP-SSH (existing form, unchanged) ---
        subprocess.run(["git", "-C", r112, "remote", "add", "origin",
                        "git@github.com:acme/widget.git"], check=True)
        check("#112 slug: SCP git@github.com:owner/name.git -> owner/name",
              _mod112._derive_repo_slug(r112) == "acme/widget")

        # --- HTTPS (existing form, unchanged) ---
        subprocess.run(["git", "-C", r112, "remote", "set-url", "origin",
                        "https://github.com/acme/widget.git"], check=True)
        check("#112 slug: HTTPS https://github.com/owner/name.git -> owner/name",
              _mod112._derive_repo_slug(r112) == "acme/widget")

        # --- ssh:// with port + .git ---
        subprocess.run(["git", "-C", r112, "remote", "set-url", "origin",
                        "ssh://git@ssh.github.com:443/acme/widget.git"], check=True)
        check("#112 slug: ssh://user@host:port/owner/name.git -> owner/name",
              _mod112._derive_repo_slug(r112) == "acme/widget")

        # --- ssh:// without port, without .git ---
        subprocess.run(["git", "-C", r112, "remote", "set-url", "origin",
                        "ssh://git@github.com/acme/widget"], check=True)
        check("#112 slug: ssh://user@host/owner/name (no port, no .git) -> owner/name",
              _mod112._derive_repo_slug(r112) == "acme/widget")

        # --- ssh:// without user@ ---
        subprocess.run(["git", "-C", r112, "remote", "set-url", "origin",
                        "ssh://github.com/acme/widget.git"], check=True)
        check("#112 slug: ssh://host/owner/name.git (no user@) -> owner/name",
              _mod112._derive_repo_slug(r112) == "acme/widget")

        # 3b: rejection cases (malformed URLs) must return None / not match (raise SystemExit).

        def _slug_or_none(url):
            """Set the remote to url and attempt derivation; return slug or None on SystemExit."""
            subprocess.run(["git", "-C", r112, "remote", "set-url", "origin", url], check=True)
            try:
                return _mod112._derive_repo_slug(r112)
            except SystemExit:
                return None

        # Extra path segment: ssh://github.com/a/b/c -> must fail (not a two-part slug).
        check("#112 reject: ssh://host/a/b/c (extra segment)",
              _slug_or_none("ssh://github.com/a/b/c") is None)

        # Missing name: ssh://github.com/owner (no second segment) -> must fail.
        check("#112 reject: ssh://host/owner (missing name)",
              _slug_or_none("ssh://github.com/owner") is None)

        # Trailing slash: ssh://github.com/owner/name/ -> must fail.
        check("#112 reject: ssh://host/owner/name/ (trailing slash)",
              _slug_or_none("ssh://github.com/owner/name/") is None)

        # 3c: --slug override - test via the imported module directly (avoids full up/doctor
        # pipeline complexity) and via a quick CLI call for the malformed-slug fast path.

        # Happy path: scaffold_artifacts with a slug override renders the override into the
        # brief and never calls _derive_repo_slug (so an unparseable remote is irrelevant).
        # Set the remote to an unparseable file:// URL to prove derivation is bypassed.
        subprocess.run(["git", "-C", r112, "remote", "set-url", "origin",
                        "file:///some/local/path"], check=True)
        tmp_art112 = os.path.join(td112, "art112"); os.makedirs(tmp_art112)
        tpl112 = os.path.join(td112, "tpl112"); os.makedirs(tpl112)
        open(os.path.join(tpl112, "pr-shipper-brief.md"), "w").write(
            "Repo: <REPO>\nStack: <STACK>\nPacing: <SPACING_MIN> minutes\n")
        orig_a112 = _mod112.ARTIFACTS; orig_t112 = _mod112.TEMPLATES
        _mod112.ARTIFACTS = tmp_art112; _mod112.TEMPLATES = tpl112
        try:
            _st112, _tr112, br112 = _mod112.scaffold_artifacts("t112", r112, 12,
                                                                slug="myorg/myrepo")
        finally:
            _mod112.ARTIFACTS = orig_a112; _mod112.TEMPLATES = orig_t112
        br112_body = "\n".join(open(br112).read().splitlines()[1:])
        check("#112 --slug: brief rendered with override slug",
              "myorg/myrepo" in br112_body)
        check("#112 --slug: brief has no file:///some/local/path raw path",
              "file:///some/local/path" not in br112_body)

        # Malformed --slug fast path: the CLI must exit non-zero and print a clear error
        # BEFORE running doctor (so no env wiring needed - _validate_team + slug check only).
        # We set ORCHESTRATE_FLOOR_DIR to an existing dir so arm_marker never runs.
        p_bad = subprocess.run(
            [sys.executable, SCRIPT, "up", "--team", "t112", "--repo", r112,
             "--slug", "notaslug"],
            capture_output=True, text=True, env=dict(isolated_env(),
                TMUX=TEST_TMUX,
                ORCHESTRATE_FLOOR_DIR=td112,
            )
        )
        check("#112 --slug: malformed slug (no slash) rejected with error",
              p_bad.returncode != 0 and "owner/name" in (p_bad.stdout + p_bad.stderr))

    # #294 ARM-TIME BACKSTOP. cmd_up's fail-fast pre-check returns before arm_marker whenever
    # $TMUX is empty, so the `except RuntimeError` around arm_marker is unreachable by env alone.
    # It is NOT dead code - it covers the race where the session key becomes underivable BETWEEN
    # the pre-check and the arm - so drive that race directly: let the pre-check pass, then make
    # _session_key() fail at arm time. The backstop must abort cleanly (rc1), tell the SAME story
    # as the pre-check (one shared constant), and arm nothing.
    import importlib.util as _ilu294
    with tempfile.TemporaryDirectory() as _td294:
        _spec294 = _ilu294.spec_from_file_location("orchestrate_setup_backstop", SCRIPT)
        _mod294 = _ilu294.module_from_spec(_spec294)
        _spec294.loader.exec_module(_mod294)

        _repo294 = os.path.join(_td294, "repo"); os.makedirs(_repo294)
        subprocess.run(["git", "-C", _repo294, "init", "-q"], check=True)
        subprocess.run(["git", "-C", _repo294, "-c", "user.email=t@t", "-c", "user.name=t",
                        "commit", "-q", "--allow-empty", "-m", "init"], check=True)
        # cmd_up reaches scaffold_artifacts BEFORE arm_marker, and scaffold_artifacts hard-aborts
        # without an origin remote (it needs an owner/name slug for the brief). No remote here
        # means the run dies there and never reaches the backstop this case exists to exercise.
        subprocess.run(["git", "-C", _repo294, "remote", "add", "origin",
                        "https://github.com/testowner/testrepo.git"], check=True)
        _floor294 = os.path.join(_td294, "floor"); os.makedirs(_floor294)
        _art294 = os.path.join(_td294, "art"); os.makedirs(_art294)
        _mod294.FLOOR_DIR = _floor294
        _mod294.ARTIFACTS = _art294

        class _Args294:
            team, repo, spacing, slug = "demo", _repo294, None, None

        # Pre-check PASSES (a key exists), doctor is stubbed green, then the key vanishes exactly
        # once - at arm time - which is the race the backstop exists for.
        _calls = {"n": 0}

        def _key_then_vanish():
            _calls["n"] += 1
            return None if _calls["n"] > 1 else "fixture_key"

        _orig_doctor, _orig_key, _orig_stale = _mod294.cmd_doctor, _mod294._session_key, _mod294._check_stale_guard_at_up
        _mod294.cmd_doctor = lambda a: 0
        _mod294._check_stale_guard_at_up = lambda: None
        _mod294._session_key = _key_then_vanish
        try:
            import io as _io294, contextlib as _cl294
            _err294 = _io294.StringIO()
            with _cl294.redirect_stderr(_err294), _cl294.redirect_stdout(_io294.StringIO()):
                _rc294 = _mod294.cmd_up(_Args294())
            _out294 = _err294.getvalue()
        finally:
            _mod294.cmd_doctor, _mod294._session_key, _mod294._check_stale_guard_at_up = _orig_doctor, _orig_key, _orig_stale

        check("#294 arm-time backstop: key lost after the pre-check -> clean rc1, not a traceback",
              _rc294 == 1 and "Traceback" not in _out294)
        check("#294 arm-time backstop tells the SAME story as the pre-check (shared constant)",
              "cannot arm the floor marker" in _out294 and "marker" in _out294.lower())
        check("#294 arm-time backstop names it was raised at arm time (distinguishable in logs)",
              "raised at arm time" in _out294)
        check("#294 arm-time backstop arms NO marker", os.listdir(_floor294) == [])

    # #312 CROSS-LANGUAGE KEY AGREEMENT - the load-bearing test of the whole change.
    # setup.py arms the marker; orchestrate-guard.sh looks it up; authorize-merge.sh writes the
    # merge-auth token under the same name. If ANY of the three derives a different key, the
    # marker is armed under one name and read under another and the Tier-2 merge gate goes
    # SILENTLY OFF - no error, no log, just an ungated session. So do not eyeball the
    # implementations: DERIVE the key from the same inputs through the REAL bash guard and the
    # REAL python function and assert byte equality.
    import importlib.util as _ilu312
    _spec312 = _ilu312.spec_from_file_location("orchestrate_setup_key", SCRIPT)
    _mod312 = _ilu312.module_from_spec(_spec312)
    _spec312.loader.exec_module(_mod312)
    _real_guard = os.path.join(os.path.dirname(os.path.abspath(SCRIPT)), "orchestrate-guard.sh")

    def _bash_key(env_extra):
        """Derive the ARMING key from the REAL guard's own derivation text.

        Extracts `_sanitize_key` + `_session_keys` - the guard's ONLY key derivation - and
        takes the FIRST line, which is the first-precedence key: exactly what setup.py arms
        under and what authorize-merge.sh writes its token under. Pinning the guard's real
        derivation matters: an earlier revision had a separate single-key helper that the gate
        no longer called, so this test would have been pinning DEAD code while the gate used
        something else.

        The guard cannot be SOURCED to reach these: it has no BASH_SOURCE reentrancy guard, so
        sourcing runs its main body and hits `exit 0` first. Restructuring the deny authority
        to suit a test is the wrong trade, so extract the literal text instead. If a function
        is renamed or reshaped so an extraction misses, the call is undefined -> non-zero +
        empty output -> these checks FAIL LOUDLY rather than pass on a stale copy."""
        fns = ""
        for _fn in ("_sanitize_key", "_session_keys"):
            fns += subprocess.run(["sed", "-n", f"/^{_fn}()/,/^}}/p", _real_guard],
                                  capture_output=True, text=True, timeout=120).stdout + "\n"  # load-tolerant: CI runs harnesses 4-wide
        env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "CLAUDE_CODE_SESSION_ID")}
        env.update(env_extra)
        # Take the first line in PYTHON, not via `| head -1`: a pipeline returns the LAST
        # command's status, so `head` would mask _session_keys' own non-zero and the
        # fail-closed assertion below would silently pass. (`set -o pipefail` is not the fix
        # either - head closing the pipe can SIGPIPE the producer on a multi-key session.)
        p = subprocess.run(["bash", "-c", f'set -u\n{fns}\n_session_keys'],
                           env=env, capture_output=True, text=True, timeout=120)  # load-tolerant: CI runs harnesses 4-wide
        lines = [ln for ln in p.stdout.splitlines() if ln.strip()]
        return (p.returncode, lines[0].strip() if lines else "")

    def _py_key(env_extra):
        _saved = {k: os.environ.get(k) for k in ("TMUX", "CLAUDE_CODE_SESSION_ID")}
        try:
            for k in ("TMUX", "CLAUDE_CODE_SESSION_ID"):
                os.environ.pop(k, None)
            os.environ.update(env_extra)
            return _mod312._session_key()
        finally:
            for k, v in _saved.items():
                os.environ.pop(k, None)
                if v is not None:
                    os.environ[k] = v

    if os.path.isfile(_real_guard):
        # Cases span both precedence legs, the tmux-wins overlap, the fail-closed floor, and
        # non-ASCII (the reason both sides sanitize in BYTE mode: a multibyte value must not
        # sanitize to a different length under a UTF-8 vs C locale).
        for _label, _env in [
            ("tmux only", {"TMUX": "/tmp/tmux-501/default,60037,0"}),
            ("ccsid only", {"CLAUDE_CODE_SESSION_ID": "77c3fda7-57c9-4842-bbe5-4248d7cae658"}),
            ("BOTH -> tmux wins", {"TMUX": "/tmp/tmux-501/default,1,0",
                                   "CLAUDE_CODE_SESSION_ID": "aaaa-bbbb"}),
            ("non-ASCII tmux", {"TMUX": "/tmp/tmux-éü/default,1,0"}),
            ("non-ASCII ccsid", {"CLAUDE_CODE_SESSION_ID": "id-éü-9"}),
            ("weird chars", {"CLAUDE_CODE_SESSION_ID": "a b:c/d,e"}),
        ]:
            _brc, _bkey = _bash_key(_env)
            _pkey = _py_key(_env)
            check(f"#312 key agreement ({_label}): bash == python, both non-empty",
                  _brc == 0 and _bkey != "" and _bkey == _pkey)
        # FAIL CLOSED: neither identifier -> no key on BOTH sides (no marker -> not gated).
        _brc, _bkey = _bash_key({})
        check("#312 no identifier -> bash _session_keys returns non-zero (fail closed)", _brc != 0)
        check("#312 no identifier -> python _session_key returns None (fail closed)",
              _py_key({}) is None)
        # BACKWARD COMPATIBILITY: the tmux key is byte-identical to the PRE-#312 derivation, so a
        # redeploy never orphans a live session's marker. Pinned against the harness's own
        # independent _key() helper, which encodes the original algorithm.
        _tmux_fixture = {"TMUX": TEST_TMUX}
        check("#312 tmux key is UNCHANGED from the pre-#312 derivation (no marker orphaning)",
              _py_key(_tmux_fixture) == _key(TEST_TMUX) and _bash_key(_tmux_fixture)[1] == _key(TEST_TMUX))
        # The ccsid_ prefix separates the two schemes for every REAL input. It is a convention,
        # not a reserved namespace ('_' sanitizes to itself, so a crafted $TMUX of 'ccsid_a_b'
        # would alias session id 'a-b') - unreachable in practice because a real $TMUX is a
        # socket path starting with '/'. Assert the property that actually holds.
        check("#312 ccsid key is namespaced with the ccsid_ prefix",
              (_py_key({"CLAUDE_CODE_SESSION_ID": "x"}) or "").startswith("ccsid_"))
        check("#312 a real (socket-path) $TMUX can never alias a ccsid key",
              not (_py_key({"TMUX": "/tmp/tmux-501/default,1,0"}) or "").startswith("ccsid_"))

        # #312 END-TO-END, the test that actually proves the contract. String equality above
        # pins the derivation; THIS pins the BEHAVIOR: setup.py arms a marker in a NON-TMUX
        # session, and the REAL guard - given the same environment - must SEE that marker and
        # HARD-DENY a merge. That is the whole point of the change: a non-tmux team session is
        # gated exactly like a tmux one. The merge payload is built HERE, inside the harness
        # file, never on a Bash command line (the live hook greps command lines).
        with tempfile.TemporaryDirectory() as _e2e:
            _floor_e2e = os.path.join(_e2e, "floor"); os.makedirs(_floor_e2e)
            _ccsid = "e2e-1111-2222-3333"
            _key_e2e = "ccsid_" + re.sub(r'[^A-Za-z0-9]', '_', _ccsid)
            # Arm the marker by hand under the derived key (arm_marker's own write), so this
            # case tests the KEY CONTRACT, not cmd_up's unrelated scaffolding.
            open(os.path.join(_floor_e2e, _key_e2e), "w").write("orchestrate session\nteam: e2e\n")

            _merge_payload = json.dumps({"tool_name": "Bash", "tool_input": {
                "command": "gh " + "pr " + "merge 42 --squash"}})
            _benign_payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": "ls -la"}})

            def _run_guard(payload, env_extra):
                env = {k: v for k, v in os.environ.items()
                       if k not in ("TMUX", "CLAUDE_CODE_SESSION_ID")}
                env["ORCHESTRATE_FLOOR_DIR"] = _floor_e2e
                env.update(env_extra)
                return subprocess.run(["bash", _real_guard], input=payload, env=env,
                                      capture_output=True, text=True, timeout=120).returncode  # load-tolerant: CI runs harnesses 4-wide

            check("#312 E2E: non-tmux session WITH a ccsid-keyed marker -> guard HARD-DENIES the merge",
                  _run_guard(_merge_payload, {"CLAUDE_CODE_SESSION_ID": _ccsid}) == 2)
            check("#312 E2E: same session, benign command -> still allowed (no over-blocking)",
                  _run_guard(_benign_payload, {"CLAUDE_CODE_SESSION_ID": _ccsid}) == 0)
            # THE ESCAPE HATCH, and the reason this must be session-scoped rather than
            # repo/user-scoped: the maintainer's SEPARATE terminal is a DIFFERENT Claude Code
            # session -> different id -> different key -> NOT gated. If this ever denies, the
            # documented human-merge path is broken.
            check("#312 E2E: a DIFFERENT session id is NOT gated (human merge escape hatch intact)",
                  _run_guard(_merge_payload, {"CLAUDE_CODE_SESSION_ID": "some-other-session"}) == 0)
            # And with no identifier at all there is no key, so nothing is gated - fail closed.
            check("#312 E2E: no identifier -> no key -> not gated (fail closed, unchanged)",
                  _run_guard(_merge_payload, {}) == 0)
    else:
        check("#312 real guard accessible for cross-language key agreement", False)

    # #107: _missing_allow_entries harvester over-harvest guard (Option A: a deliberately
    # SIMPLE parser - every backticked Bash/Write/Edit/Read(...) token on a non-NOTE line in
    # the section is a prescribed entry - plus a DISCIPLINED doc, pinned by an exact-set test).
    # Verify: (a) a de-backticked prose Perm mention is NOT harvested; (b) THE bbef7e3
    # REGRESSION - a bullet with a prose intro + colon then several comma-separated entries
    # harvests ALL of them (the gh-pr-subcommand line bbef7e3 silently dropped); (c) NOTE:
    # lines are skipped; (d) non-Perm backticked tokens (e.g. `gh pr`) are ignored; and (e)
    # the REAL required-permissions.md harvests EXACTLY the prescribed set - no phantom added
    # (esp. the security-relevant Bash(gh api *) that #24 removed), no real entry dropped.
    import importlib.util as _ilu
    _spec107 = _ilu.spec_from_file_location("orchestrate_setup", SCRIPT)
    _mod107 = _ilu.module_from_spec(_spec107)
    _spec107.loader.exec_module(_mod107)

    def _harvest(md_text):
        """Call _missing_allow_entries with an empty allow-list against a fixture md."""
        import tempfile, os as _os
        with tempfile.TemporaryDirectory() as _td:
            _tpl = _os.path.join(_td, "templates"); _os.makedirs(_tpl)
            open(_os.path.join(_tpl, "required-permissions.md"), "w").write(md_text)
            orig = _mod107.TEMPLATES; _mod107.TEMPLATES = _tpl
            try:
                return _mod107._missing_allow_entries({}) or []
            finally:
                _mod107.TEMPLATES = orig

    # (a) A prose mention written WITHOUT a backtick-Perm wrapper (the doc-discipline fix)
    # is invisible to the harvester - this is how the security-relevant gh-api phantom is
    # kept out under Option A.
    prose_md = (
        "## Needed allow-list entries\n"
        "- gh-api access via WRAPPERS, NOT a broad gh-api allow-rule (Bash(gh api *) form) - issue #24\n"
    )
    check("#107 de-backticked prose Perm mention is NOT harvested", _harvest(prose_md) == [])

    # (b) THE bbef7e3 REGRESSION GUARD: a bullet with a prose intro + colon then several
    # comma-separated backticked entries must harvest EVERY entry (bbef7e3's list-item guard
    # required the first backtick to sit immediately after `- `, so it dropped this whole line
    # and lost the 9 non-merge gh-pr subcommands).
    enum_md = (
        "## Needed allow-list entries\n"
        "- The NON-MERGE `gh pr` subcommands, ENUMERATED (never a blanket `gh pr *`): "
        "`Bash(gh pr view *)`, `Bash(gh pr diff *)`, `Bash(gh pr merge *)`.\n"
    )
    check("#107 prose-intro enumeration bullet: ALL entries harvested (the bbef7e3 regression)",
          set(_harvest(enum_md)) == {"Bash(gh pr view *)", "Bash(gh pr diff *)", "Bash(gh pr merge *)"})

    # (c) NOTE: lines are commentary, never prescriptive - their backticked tokens are skipped.
    note_md = (
        "## Needed allow-list entries\n"
        "- the go subcommands. NOTE: settings usually has `Bash(go build *)` already\n"
    )
    check("#107 NOTE: line tokens are not harvested", _harvest(note_md) == [])

    # (d) A backticked token that is NOT a Bash/Write/Edit/Read Perm (e.g. `gh pr`) is ignored.
    nonperm_md = (
        "## Needed allow-list entries\n"
        "- `gh pr` family, the entry is `Bash(gh issue *)`\n"
    )
    check("#107 non-Perm backticked token ignored, real Perm harvested",
          _harvest(nonperm_md) == ["Bash(gh issue *)"])

    # (e) EXACT-SET pin on the REAL required-permissions.md: this is the durable guard - it
    # fails CI if any future prose mention re-introduces a phantom OR any real entry is dropped.
    # #437: NO relative Bash(scripts/safe-push.sh ...) entry. The pr-shipper pushes with the
    # DEPLOYED ~/.claude/scripts/safe-push.sh, covered by the deployed-helper glob below; the
    # relative grant authorized a consumer repo's own same-named script. The pin below keeps
    # it from coming back.
    EXPECTED_107 = {
        "Bash(gh pr view *)", "Bash(gh pr diff *)", "Bash(gh pr checks *)",
        "Bash(gh pr create *)", "Bash(gh pr list *)", "Bash(gh pr status *)",
        "Bash(gh pr edit *)", "Bash(gh pr ready *)", "Bash(gh pr comment *)",
        "Bash(gh pr update-branch *)",
        "Bash(gh pr merge *)", "Bash(gh issue *)", "Bash(git *)",
        # #310: NO Write(/tmp/**) here. Claude Code resolves EVERY file-editing tool
        # (Write/Edit/NotebookEdit/MultiEdit) against Edit(path) rules, so Edit(/tmp/**)
        # below already grants tmp writes and a Write(...) rule matches NOTHING - the
        # harness prints a startup warning for each one. See the no-Write pin below.
        "Edit(/tmp/**)", "Read(/tmp/**)",
        "Bash(make *)", "Bash(golangci-lint run *)", "Bash(govulncheck *)",
        "Bash(~/.claude/scripts/*.sh *)",
    }
    real_req = os.path.join(os.path.dirname(os.path.abspath(SCRIPT)),
                            "..", "skills", "orchestrate", "templates", "required-permissions.md")
    if os.path.isfile(real_req):
        real_got = set(_harvest(open(real_req).read()))
        check("#107 real required-permissions.md: harvested set EXACTLY matches prescribed entries",
              real_got == EXPECTED_107)
        check("#107 real required-permissions.md: no Bash(gh api *) phantom (the #24 least-privilege regression)",
              not any("gh api" in e for e in real_got))
        check("#437 real required-permissions.md: no relative scripts/safe-push.sh grant (a consumer's own script)",
              not any(e.startswith("Bash(scripts/safe-push") for e in real_got))
        # 10 = the 9 original non-merge subcommands + `update-branch` (#282). A blanket
        # `Bash(gh pr *)` would ALSO match this prefix, so the count doubles as a phantom guard.
        check("#107 real required-permissions.md: all 10 non-merge gh-pr subcommands present",
              sum(1 for e in real_got if e.startswith("Bash(gh pr ") and "merge" not in e) == 10)
        check("#107 real required-permissions.md: no blanket Bash(gh pr *) phantom (the merge-gate shadow)",
              "Bash(gh pr *)" not in real_got)
        # #310 REGRESSION PIN: the doc must never prescribe a Write(...) rule. Claude Code
        # matches all file-editing tools against Edit(path) ONLY, so a Write(path) rule is
        # INERT - it grants nothing and the harness emits a startup warning naming it. The
        # harvester regex still ACCEPTS Write(...) on purpose (dropping the alternative would
        # make a re-added token silently unharvested - a loud wrong rule traded for a silent
        # one); this pin is what keeps the doc honest. If this fails, a Write(...) token came
        # back: delete it and rely on the Edit(...) twin, which already covers the Write tool.
        _writes = sorted(e for e in real_got if e.startswith("Write("))
        check("#310 real required-permissions.md prescribes NO inert Write(...) rule "
              f"(Edit(...) covers all file-editing tools; found {_writes})",
              _writes == [])
    else:
        check("#107 real required-permissions.md: file accessible for regression check", False)

    # #369: the compound-shadow matcher cases. CALLED HERE, before the single summary -
    # an earlier edit removed a duplicated FAILS block and lost this call, leaving the whole
    # block DEAD CODE that reported nothing while reading as covered. The mutation check is
    # what surfaced it: the new cases "passed" against the KNOWN-BROKEN round-1 matcher,
    # which is only possible if they never ran.
    check_compound_shadow_matcher()
    check_default_deploy_path_follows_home()
    check_gate_pool_doctor()


def _tree(top):
    """Every entry under `top` with inode, MODE, size and mtime, plus `top` itself (recorded as
    "."), or None when `top` is absent: equal before and after means nothing there was created,
    written, chmod-ed, replaced or unlinked."""
    if not os.path.lexists(top):
        return None
    st = os.lstat(top)
    out = [(".", st.st_ino, st.st_mode, st.st_size, st.st_mtime_ns)]
    for root, dirs, files in os.walk(top):
        for n in dirs + files:
            st = os.lstat(os.path.join(root, n))
            out.append((os.path.relpath(os.path.join(root, n), top), st.st_ino, st.st_mode,
                        st.st_size, st.st_mtime_ns))
    return sorted(out)


def check_gate_pool_doctor():
    """S5 (#539): doctor's read-only gate pool check. One case per WARN, the quiet "not
    configured" line, and the all-capable PASS. EVERY case asserts doctor's exit code is the
    healthy fixture's (a pool WARN never becomes a FAIL) and that doctor created, wrote and
    unlinked NOTHING under the pool home. Each case gets its own pool home under a temp dir; the
    bundled scripts dir is a temp COPY of the two real files, so "path-loading the runner leaves
    no bytecode beside it" is asserted on a directory nothing else touches."""
    here = os.path.dirname(os.path.abspath(SCRIPT))
    on = "[pool]\nprotocol = 1\nbudget = 10\n"
    with tempfile.TemporaryDirectory() as td:
        guard = os.path.join(td, "guard.sh"); write_stub_guard(guard)
        wired = os.path.join(td, "wired.json")
        json.dump({"teammateMode": "tmux", "env": {"CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS": "1"},
                   "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [
                       {"type": "command", "command": 'bash "$HOME/.claude/scripts/orchestrate-guard.sh"'}]}]}},
                  open(wired, "w"))

        WATCHDOGLESS = {"no-watchdog": "\n", "watchdog-indented": "\nif True:\n    POOL_WATCHDOG = 1\n",
                        "watchdog-zero": "\nPOOL_WATCHDOG = 0\n"}
        # The STATED LIMIT of POOL_WATCHDOG_RE (as of POOL_IMPORT_RE): a column-0
        # `POOL_WATCHDOG = 1` line inside a string literal reads as capable. Pinned below.
        IN_STRING = {"watchdog-in-string": '\n_X = """\nPOOL_WATCHDOG = 1\n"""\n'}

        def scripts(name, kind):
            """A scripts dir holding a gate-runner copy: `capable` (the real runner and module),
            `no-module` (the real runner alone), `pre-pool` (a runner with no pool import), or
            one of WATCHDOGLESS (the real runner and module, its `POOL_WATCHDOG = 1` line
            removed or misspelled: an A1-A3 copy, #539 A4)."""
            d = os.path.join(td, name, "scripts"); os.makedirs(d)
            if kind == "pre-pool":
                open(os.path.join(d, "gate-runner.py"), "w").write("#!/usr/bin/env python3\n# a comment is no statement: import gate_pool\n")
            elif kind in WATCHDOGLESS or kind in IN_STRING:
                src = open(os.path.join(here, "gate-runner.py")).read()
                assert src.count("\nPOOL_WATCHDOG = 1\n") == 1
                open(os.path.join(d, "gate-runner.py"), "w").write(
                    src.replace("\nPOOL_WATCHDOG = 1\n", {**WATCHDOGLESS, **IN_STRING}[kind]))
            else:
                shutil.copy(os.path.join(here, "gate-runner.py"), d)
            if kind in ("capable", *WATCHDOGLESS, *IN_STRING):
                shutil.copy(os.path.join(here, "gate_pool.py"), d)
            return d
        bundle, deployed = scripts("bundle", "capable"), scripts("deployed", "capable")
        installed = scripts(os.path.join("cache", "orchestrate", "0.2.0"), "capable")
        plugins = os.path.join(td, "plugins"); os.makedirs(plugins)
        registry = os.path.join(plugins, "installed_plugins.json")
        json.dump({"version": 2, "plugins": {
            "orchestrate@cc-orchestrator": [{"installPath": os.path.dirname(installed)}],
            "other@elsewhere": [{"installPath": os.path.join(td, "nope")}]}}, open(registry, "w"))
        serial = iter(range(1000))

        def home(config=None, mode=0o700):
            h = os.path.join(td, f"gq{next(serial)}"); os.makedirs(os.path.join(h, "waiters"))
            if config is not None:
                open(os.path.join(h, "config.toml"), "w").write(config)
            os.chmod(h, mode)
            return h

        def doctor(label, h, **over):
            """Run doctor against pool home `h` -> its gate pool lines. Asserts the two things
            every case owes: the exit code, and an untouched pool home."""
            before = _tree(h)
            rc, out = run(["doctor"], env_overrides={
                "ORCHESTRATE_SETTINGS": wired, "ORCHESTRATE_GUARD": guard, "GATEQ_HOME": h,
                "ORCHESTRATE_PLUGINS_DIR": plugins, "ORCHESTRATE_SCRIPTS_DIR": deployed,
                "ORCHESTRATE_BUNDLED_SCRIPTS_DIR": bundle, **over})
            check(f"gate pool: {label}: doctor's exit code is unchanged (rc={rc}, no hard fail)",
                  rc == 0 and "doctor: ok (no hard fail)" in out)
            check(f"gate pool: {label}: doctor created, wrote and unlinked nothing in the pool home",
                  _tree(h) == before)
            return [ln for ln in out.splitlines() if "gate pool" in ln]

        absent = os.path.join(td, "no-such-pool")
        lines = doctor("not configured", absent)
        check("gate pool: no pool directory is exactly ONE quiet PASS line",
              lines == ["[PASS] gate pool not configured (no pool directory; gates run unpooled)"])
        check("gate pool: and the directory is still absent", not os.path.lexists(absent))

        lines = doctor("all capable", home(on))
        check("gate pool: a budget and every visible copy pool-capable is ONE PASS line",
              lines == ["[PASS] gate pool: budget 10 configured (protocol 1); the 3 gate-runner "
                        "copies doctor can see are pool-capable (the pool import, the module "
                        "beside it and the watchdog marker)"])
        with open(os.path.join(here, "gate-runner.py")) as f:
            check("gate pool: the runner under test carries the `POOL_WATCHDOG = 1` marker at "
                  "column 0, exactly once (A4)", f.read().count("\nPOOL_WATCHDOG = 1\n") == 1)

        empty_dir = os.path.join(td, "empty-deployed"); os.makedirs(empty_dir)
        lines = doctor("one copy", home(on), ORCHESTRATE_SCRIPTS_DIR=empty_dir,
                       ORCHESTRATE_PLUGINS_DIR=os.path.join(td, "no-plugins"))
        check("gate pool: ONE visible copy reads 'the 1 gate-runner copy ... is'",
              lines == ["[PASS] gate pool: budget 10 configured (protocol 1); the 1 gate-runner "
                        "copy doctor can see is pool-capable (the pool import, the module beside "
                        "it and the watchdog marker)"])

        # A4: the import and the module beside it are NOT enough. A copy without the watchdog
        # marker at column 0 (an A1-A3 runner) is not pool-capable, whatever else it has.
        for kind in WATCHDOGLESS:
            d = scripts(f"wd-{kind}", kind)
            lines = doctor(f"{kind} copy", home(on), ORCHESTRATE_SCRIPTS_DIR=d,
                           ORCHESTRATE_PLUGINS_DIR=os.path.join(td, "no-plugins"))
            check(f"gate pool: a copy with the pool import and gate_pool.py beside it but no "
                  f"column-0 `POOL_WATCHDOG = 1` line ({kind}) is NOT pool-capable: ONE WARN "
                  "naming that part alone",
                  len(lines) == 1 and lines[0].startswith(
                      f"[WARN] gate pool: the deployed copy at {d} is not pool-capable: its "
                      "gate-runner.py has no `POOL_WATCHDOG = 1` line, so it has no orphan "
                      "watchdog") and "import gate_pool" not in lines[0]
                  and "no gate_pool.py" not in lines[0])
        # The stated limit, pinned so a change to it is a decision: the marker line held only
        # inside a string literal (the real assignment gone) still reads as pool-capable.
        d = scripts("wd-watchdog-in-string", "watchdog-in-string")
        lines = doctor("watchdog-in-string copy", home(on), ORCHESTRATE_SCRIPTS_DIR=d,
                       ORCHESTRATE_PLUGINS_DIR=os.path.join(td, "no-plugins"))
        check("gate pool: a copy whose only `POOL_WATCHDOG = 1` line sits at column 0 INSIDE a "
              "string literal reads as pool-capable (the stated limit of a line match)",
              len(lines) == 1 and lines[0].startswith("[PASS] gate pool:"))

        h = home(on, mode=0o755)
        lines = doctor("root mode", h)
        check("gate pool: a pool root open to group or other WARNs, naming the fix",
              len(lines) == 1 and lines[0].startswith(f"[WARN] gate pool: pool root {h} must be owned "
              "by you with mode 0700 (it is mode 0755") and f"`chmod 700 {h}`" in lines[0])
        lines = doctor("root mode 0750", home(on, mode=0o750))
        check("gate pool: group bits alone (0750) WARN too",
              len(lines) == 1 and "(it is mode 0750" in lines[0])

        lines = doctor("config error", home("[pool]\nprotocol = 1\nbudegt = 10\n"))
        check("gate pool: a config error WARNs with the runner's own message",
              len(lines) == 1 and lines[0].startswith("[WARN] gate pool: config error")
              and lines[0].endswith("config.toml: unknown key [pool].budegt"))

        lines = doctor("no budget", home("[pool]\nprotocol = 1\n"))
        check("gate pool: a [pool] table with no budget WARNs",
              len(lines) == 1 and "[WARN]" in lines[0]
              and "has a [pool] table with no `budget`, so the pool is OFF" in lines[0])

        lines = doctor("parse on, text off", home('[pool]\nprotocol = 1\n"budget" = 10\n'))
        check("gate pool: a budget the TOML parse sees and the text match does not WARNs",
              len(lines) == 1 and "[WARN]" in lines[0]
              and "in a form the commands' text match cannot see" in lines[0])
        lines = doctor("parse off, text on", home("[queue]\n\tbudget\t= 3\n"))
        check("gate pool: a `budget =` line the TOML parse does not read as [pool].budget WARNs",
              len(lines) == 1 and "[WARN]" in lines[0]
              and "reads as `budget =` but the TOML parse finds no [pool].budget" in lines[0])

        alien = json.dumps({"pid": 1, "pool_protocol": 999, "kind": "gate", "name": "gate",
                            "cost": 1, "worktree": "/wt/F", "state": "running"})
        for held in (False, True):
            h = home(on)
            ticket = os.path.join(h, "waiters", "0000000007-dead.ticket")
            side = ticket[:-len(".ticket")] + ".sched"
            open(ticket, "w").write(alien)
            open(side, "w").write('{"pool_protocol": 999, "bypass": 1}')
            fd = os.open(ticket, os.O_RDONLY)
            try:
                if held:                   # a live owner: this process holds the ticket's flock
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                lines = doctor("foreign ticket, lock held" if held else "dead foreign ticket", h)
            finally:
                os.close(fd)
            if held:
                check("gate pool: a foreign ticket whose lock is HELD is a live process: no WARN",
                      len(lines) == 1 and lines[0].startswith("[PASS] gate pool: budget 10"))
            else:
                check("gate pool: a protocol-999 ticket with a free lock WARNs, naming it and its "
                      "sidecar, to be deleted by hand",
                      lines == ["[WARN] gate pool: dead ticket of another pool protocol (or "
                                f"unreadable), lock free: {ticket} (and its sidecar {side}) - no "
                                "gate will ever clear it; delete it by hand"])

        # Copies that are not pool-capable: the deployed leg predates the pool (both parts), the
        # installed plugin has a pool-aware runner and no module (one part), and two more cached
        # versions predate it (ONE summary line, not a WARN each). A third cached version that IS
        # capable is not counted.
        old_deployed = scripts("old-deployed", "pre-pool")
        cache = os.path.join(td, "cache2", "orchestrate")
        half = scripts(os.path.join("cache2", "orchestrate", "0.3.0"), "no-module")
        for v, kind in (("0.1.0", "pre-pool"), ("0.1.1", "pre-pool"), ("0.2.9", "capable")):
            scripts(os.path.join("cache2", "orchestrate", v), kind)
        plugins2 = os.path.join(td, "plugins2"); os.makedirs(plugins2)
        json.dump({"version": 2, "plugins": {"orchestrate@cc-orchestrator": [
            {"installPath": os.path.dirname(half)}]}},
            open(os.path.join(plugins2, "installed_plugins.json"), "w"))
        stale = {"ORCHESTRATE_SCRIPTS_DIR": old_deployed, "ORCHESTRATE_PLUGINS_DIR": plugins2}
        lines = doctor("stale copies", home(on), **stale)
        check("gate pool: with a budget, each copy that is not pool-capable WARNs and says which "
              "part failed; other cached versions are ONE line",
              len(lines) == 3 and all(ln.startswith("[WARN] gate pool: ") for ln in lines)
              and f"the deployed copy at {old_deployed} is not pool-capable: its gate-runner.py "
                  "has no `import gate_pool` statement" in lines[0]
              and "; no gate_pool.py beside it" in lines[0]
              and f"the installed plugin copy at {half} is not pool-capable: no gate_pool.py "
                  "beside it" in lines[1] and "import gate_pool" not in lines[1]
              and f"2 other cached plugin version(s) under {cache} are not pool-capable" in lines[2])
        lines = doctor("stale copies, no budget", home(), **stale)
        check("gate pool: with NO budget the same stale copies are not reported",
              lines == [ln for ln in lines if ln.startswith("[PASS] gate pool: ")] and len(lines) == 1)

        plugins3 = os.path.join(td, "plugins3"); os.makedirs(plugins3)
        open(os.path.join(plugins3, "installed_plugins.json"), "w").write("{")
        lines = doctor("unreadable registry", home(on), ORCHESTRATE_PLUGINS_DIR=plugins3)
        check("gate pool: an unreadable plugin registry WARNs instead of reading as all capable",
              len(lines) == 1 and lines[0].startswith("[WARN] gate pool: plugin copies not checked"))

        broken = os.path.join(td, "broken"); os.makedirs(broken)
        open(os.path.join(broken, "gate-runner.py"), "w").write("raise SystemExit(2)\n")
        lines = doctor("runner will not load", home(on), ORCHESTRATE_BUNDLED_SCRIPTS_DIR=broken)
        check("gate pool: a bundled runner that will not load (SystemExit included) is ONE WARN",
              len(lines) == 1 and lines[0].startswith("[WARN] gate pool: could not be checked")
              and "SystemExit" in lines[0])

        # --- review-fix cases (F1-F7 and the surviving-mutation tests) ---
        # F1: admit.lock held by another descriptor (a live or stuck evaluator): doctor finishes
        # within its bounded wait and says the ticket check was skipped.
        h = home(on)
        admit_path = os.path.join(h, "admit.lock"); open(admit_path, "w").close()
        afd = os.open(admit_path, os.O_RDONLY)
        try:
            fcntl.flock(afd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            lines = doctor("admit.lock held", h)
        finally:
            os.close(afd)
        check("gate pool: a held admit.lock is ONE WARN saying the ticket check was skipped",
              len(lines) == 1 and lines[0].startswith("[WARN] gate pool: the dead-ticket check was "
              "skipped because admit.lock is held") and "re-run doctor" in lines[0])

        # F2: a configured protocol that differs from the bundled module's.
        lines = doctor("protocol mismatch", home("[pool]\nprotocol = 2\nbudget = 10\n"))
        check("gate pool: a protocol differing from the bundled one WARNs naming both numbers, "
              "and no PASS line follows",
              len(lines) == 1 and lines[0].startswith("[WARN] gate pool: ")
              and "sets protocol 2 but the bundled gate_pool.py is protocol 1" in lines[0]
              and "every gate exits 2 until they match" in lines[0])
        # Tickets are judged against the CONFIGURED protocol: a dead protocol-1 ticket is foreign
        # to a pool configured for protocol 2.
        h = home("[pool]\nprotocol = 2\nbudget = 10\n")
        one = os.path.join(h, "waiters", "0000000001-old.ticket")
        open(one, "w").write(json.dumps({"pid": 1, "pool_protocol": 1, "kind": "gate",
                                         "name": "gate", "cost": 1, "worktree": "/wt/F",
                                         "state": "running"}))
        lines = doctor("protocol 2, protocol-1 ticket", h)
        check("gate pool: with protocol 2 configured a dead protocol-1 ticket IS listed",
              any(f"lock free: {one}" in ln for ln in lines) and len(lines) == 2)

        # F3: a NUL in an installPath, a deeply nested registry, and an unexpected exception.
        def registry_case(label, text):
            pl = os.path.join(td, "plugins-" + label.replace(" ", "-")); os.makedirs(pl)
            open(os.path.join(pl, "installed_plugins.json"), "w").write(text)
            return doctor(label, home(on), ORCHESTRATE_PLUGINS_DIR=pl)
        lines = registry_case("NUL installPath", json.dumps({"plugins": {
            "orchestrate@x": [{"installPath": "/a\u0000b"}]}}))
        check("gate pool: an installPath holding a NUL is one 'plugin copies not checked' WARN",
              len(lines) == 1 and lines[0].startswith("[WARN] gate pool: plugin copies not checked")
              and "ValueError" in lines[0])
        lines = registry_case("deep registry", "[" * 200000)
        check("gate pool: a deeply nested registry is one WARN, not a traceback",
              len(lines) == 1 and lines[0].startswith("[WARN] gate pool: plugin copies not checked")
              and "RecursionError" in lines[0])
        os.makedirs(os.path.join(td, "cache4", "orchestrate"))
        lines = registry_case("odd installPath", json.dumps({"plugins": {"orchestrate@x": [
            {"installPath": os.path.join(td, "cache4", "orchestrate", "v\ud800")}]}}))
        check("gate pool: any unexpected exception while inspecting copies is ONE WARN",
              len(lines) == 1 and lines[0].startswith("[WARN] gate pool: could not inspect "
              "gate-runner copies: UnicodeEncodeError"))

        # Surviving-mutation cases.
        link = os.path.join(td, "gq-dangling"); os.symlink(os.path.join(td, "nowhere"), link)
        lines = doctor("dangling symlink home", link)
        check("gate pool: a dangling-symlink pool home is reported, not read as 'not configured'",
              len(lines) >= 1 and all(ln.startswith("[WARN]") for ln in lines)
              and any("dangling symlink" in ln for ln in lines))

        lines = doctor("budget in a comment", home("[pool]\nprotocol = 1\n# budget = 10\n"))
        check("gate pool: `budget =` inside a comment is not a budget (only the no-budget WARN)",
              len(lines) == 1 and "has a [pool] table with no `budget`" in lines[0])
        lines = doctor("budget mid-line", home('[queue]\nnote = "x budget = 3"\n'))
        check("gate pool: `budget =` mid-line is not a budget",
              lines == [f"[PASS] gate pool: {os.path.join(td, 'gq' + str(next(serial)-1))}"
                        " exists, no budget configured (pool OFF)"])

        dup_root = os.path.join(td, "cache3", "orchestrate")
        scripts(os.path.join("cache3", "orchestrate", "0.1.0"), "pre-pool")
        os.symlink(os.path.join(dup_root, "0.1.0"), os.path.join(dup_root, "link-0.1.0"))
        pl = os.path.join(td, "plugins-dup"); os.makedirs(pl)
        json.dump({"plugins": {"orchestrate@a": [{"installPath": os.path.join(dup_root, "0.1.0")}],
                               "orchestrate@b": [{"installPath": os.path.join(dup_root, "link-0.1.0")}]}},
                  open(os.path.join(pl, "installed_plugins.json"), "w"))
        lines = doctor("duplicate registry entries", home(on), ORCHESTRATE_PLUGINS_DIR=pl)
        check("gate pool: two registry entries resolving to one directory are reported ONCE",
              len(lines) == 1 and "installed plugin copy at" in lines[0])

        modir = scripts("module-dir", "no-module"); os.mkdir(os.path.join(modir, "gate_pool.py"))
        lines = doctor("gate_pool.py is a directory", home(on), ORCHESTRATE_SCRIPTS_DIR=modir)
        check("gate pool: gate_pool.py present as a DIRECTORY reads as a missing module",
              len(lines) == 1 and f"the deployed copy at {modir}" in lines[0]
              and "no gate_pool.py beside it" in lines[0])

        if os.geteuid() != 0:
            unread = scripts("unreadable", "capable")
            os.chmod(os.path.join(unread, "gate-runner.py"), 0)
            try:
                lines = doctor("unreadable runner copy", home(on), ORCHESTRATE_SCRIPTS_DIR=unread)
            finally:
                os.chmod(os.path.join(unread, "gate-runner.py"), 0o600)
            check("gate pool: an unreadable runner copy WARNs",
                  len(lines) == 1 and "its gate-runner.py is unreadable" in lines[0])
            h = home(on, mode=0)
            try:
                lines = doctor("unreadable pool root", h)
            finally:
                os.chmod(h, 0o700)
            check("gate pool: an unreadable pool root WARNs (and never a FAIL)",
                  len(lines) >= 1 and all(ln.startswith("[WARN]") for ln in lines)
                  and any("config error" in ln and "Permission denied" in ln for ln in lines))
            os.chmod(h, 0o700)
        else:
            print("  SKIP: unreadable runner copy / pool root cases (running as uid 0)")

        check("gate pool: path-loading the bundled runner and module left no bytecode (or "
              f"anything else) beside them ({sorted(os.listdir(bundle))})",
              sorted(os.listdir(bundle)) == ["gate-runner.py", "gate_pool.py"]
              and os.listdir(broken) == ["gate-runner.py"])


def check_default_deploy_path_follows_home():
    """isolated_env() ASSIGNS ORCHESTRATE_SCRIPTS_DIR / ORCHESTRATE_GUARD, so no other case takes
    setup.py's DEFAULT derivation of the deploy targets from $HOME. Exercise that default here,
    safely: the two vars are popped and HOME is the per-run temp home, so configure must land the
    guard and helpers under THAT home. (If the default ever stopped following $HOME it would reach
    the real home instead - which the main() self-check then reports as a real-home change.)"""
    with tempfile.TemporaryDirectory() as td:
        s = os.path.join(td, "settings.json")
        json.dump({"permissions": {"allow": []}}, open(s, "w"))
        # A FRESH home, not the shared _ISO_HOME: earlier cases already deployed the guard and
        # helpers into _ISO_HOME/.claude/scripts, so asserting there passes before configure runs
        # (hostile review: a setup.py default mutated to a wrong dir still read [ok]).
        fresh_home = os.path.join(td, "home"); os.makedirs(fresh_home)
        env = isolated_env()
        env["HOME"] = fresh_home
        for k in ("ORCHESTRATE_SCRIPTS_DIR", "ORCHESTRATE_GUARD", "TOOL_INPUT"):
            env.pop(k, None)
        env.update({"ORCHESTRATE_SETTINGS": s, "ORCHESTRATE_SETTINGS_FILES": s,
                    "ORCHESTRATE_BUNDLED_STEER": "/nonexistent/steer",
                    "ORCHESTRATE_STEER": "/nonexistent/steer-deployed",
                    "ORCHESTRATE_BUNDLED_CTXMETER": "/nonexistent/ctxmeter",
                    "ORCHESTRATE_CTXMETER": "/nonexistent/ctxmeter-deployed",
                    "ORCHESTRATE_BUNDLED_SETUP": "/nonexistent/setup",
                    "ORCHESTRATE_SETUP_DEST": "/nonexistent/setup-deployed",
                    "ORCHESTRATE_BUNDLED_AGENTS_DIR": "/nonexistent/agents-bundled",
                    "ORCHESTRATE_AGENTS_DIR": "/nonexistent/agents-deployed",
                    "ORCHESTRATE_PROJECT_AGENTS_DIR": "/nonexistent/project-agents"})
        p = subprocess.run([sys.executable, SCRIPT, "configure", "--apply", "--yes"], env=env,
                           capture_output=True, text=True, timeout=120)  # load-tolerant: CI runs harnesses 4-wide
        fresh_scripts = os.path.join(fresh_home, ".claude", "scripts")
        check("HOME isolation: configure's DEFAULT deploy targets follow $HOME (guard + pr-watch.sh "
              f"land in a fresh temp home; rc={p.returncode})",
              p.returncode == 0
              and os.path.isfile(os.path.join(fresh_scripts, "orchestrate-guard.sh"))
              and os.path.isfile(os.path.join(fresh_scripts, "pr-watch.sh")))


def main():
    global _ISO_HOME
    # HOME ISOLATION + REAL-HOME SELF-CHECK. The snapshot is taken BEFORE anything runs and compared
    # in a finally, so a run that dies mid-way still reports a real-home write instead of hiding it
    # behind the traceback. HOME is also pinned in THIS process: several cases exec_module() setup.py
    # in-process, and its module-level defaults read expanduser("~") at import time.
    before = _snapshot_real_home()
    real_pools = [os.path.join(h, ".claude", "gate-queue") for h in _real_homes()]
    pools_before = [os.path.lexists(p) for p in real_pools]
    _ISO_HOME = tempfile.mkdtemp(prefix="orch-setup-home-")
    atexit.register(shutil.rmtree, _ISO_HOME, True)
    os.environ["HOME"] = _ISO_HOME
    try:
        _run_checks()
    finally:
        after = _snapshot_real_home()
        changed = sorted(p for p in set(before) | set(after) if before.get(p) != after.get(p))
        check("HOME isolation: the real ~/.claude deploy + settings surfaces are untouched "
              f"by this harness ({len(changed)} path(s) changed under {', '.join(_real_homes())})",
              not changed)
        # Existence only: once the pool is in use, live gates write tickets there all day.
        check("HOME isolation: no real ~/.claude/gate-queue was created or removed by this harness",
              [os.path.lexists(p) for p in real_pools] == pools_before)
        for p in changed[:40]:
            print(f"    REAL-HOME CHANGE: {p}: {before.get(p, 'ABSENT-AT-START')} -> "
                  f"{after.get(p, 'REMOVED')}")

    print()
    if FAILS:
        print(f"{len(FAILS)} FAILED:")
        for f in FAILS:
            print(f"  - {f}")
        sys.exit(1)
    print("All harness checks passed.")
    sys.exit(0)


if __name__ == "__main__":
    main()
