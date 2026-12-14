#!/usr/bin/env python3
"""Proof harness for scripts/gate-runner.py (#169).

The gate-runner reads a repo's `.gates.toml` (or falls back through a fail-open
detection chain) and runs the gates. This harness exercises it END-TO-END in
isolated temp dirs: it builds a throwaway repo per case, writes a `.gates.toml`
(or omits it to drive the fallback chain), invokes the REAL gate-runner.py as a
subprocess, and asserts on its exit code + the per-step PASS/SKIP/FAIL lines.

Isolation: every case runs in its own tempfile.TemporaryDirectory(). To make
`git rev-parse --show-toplevel` resolve the temp dir as the repo root (the
runner finds the root that way), each temp repo is `git init`-ed. PATH is
controlled per-case (a temp bin dir prepended, or a tool removed) to drive the
skip predicates and the umbrella/basics fallbacks deterministically -- the
harness NEVER depends on what is installed on the host.

Contract asserted: exit 0 = all gates passed / skipped / fell open; non-zero =
a required gate failed (1) or a config error (2). Form A, Form B, both skip
predicates, required=false soft-fail, every fallback layer, and the terminal
fail-open (no config + nothing detectable -> exit 0).

Run: python3 test-gate-runner.py
"""
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time

RUNNER = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                      "scripts", "gate-runner.py")

# GATE POOL ISOLATION (#539, DESIGN-gate-pool.md section 3 "OFF means off"). Every runner this
# harness spawns copies or inherits os.environ, and the in-process cases load the module here,
# so ONE pin covers them all: the pool root is a fresh EMPTY temp directory (no config.toml, so
# the pool is OFF and no fixture gate can take a ticket from the machine's live pool), and no
# holder is inherited from an outer gate. main() asserts the directory is STILL empty at the
# end: over this whole suite the runner created nothing under its pool root.
_GATEQ_HOME = tempfile.mkdtemp(prefix="gate-runner-test-gateq-")
os.environ["GATEQ_HOME"] = _GATEQ_HOME
for _var in ("GATEQ_HOLDER", "GATEQ_NEST"):
    os.environ.pop(_var, None)

# Import the shared schema validator the same way gate-runner does, to assert the
# receipt actually conforms (not just that we spelled the fields the same way).
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "scripts"))
import orchestrate_schemas  # noqa: E402

FAILS = []


def check(label, ok):
    status = "ok  " if ok else "FAIL"; print(f"  [{status}] {label}")
    if not ok:
        FAILS.append(label)


def git_env(root):
    """Env that isolates git from the host's global/system config."""
    env = dict(os.environ)
    env["GIT_CONFIG_GLOBAL"] = os.path.join(root, ".gitconfig-none")
    env["GIT_CONFIG_SYSTEM"] = os.path.join(root, ".gitconfig-none-sys")
    return env


def git_init(root):
    """Init a quiet temp git repo so --show-toplevel resolves to root."""
    subprocess.run(["git", "init", "-q"], cwd=root, env=git_env(root), check=True)


def git_commit(root, msg="init"):
    """Stage everything and commit, so `git rev-parse HEAD` resolves.

    Identity is passed via -c (the isolated env has no user.name/email)."""
    env = git_env(root)
    subprocess.run(["git", "add", "-A"], cwd=root, env=env, check=True)
    subprocess.run(
        ["git", "-c", "user.email=t@example.com", "-c", "user.name=t",
         "commit", "-q", "-m", msg],
        cwd=root, env=env, check=True,
    )


def git_head(root):
    out = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, env=git_env(root),
                         capture_output=True, text=True, check=True)
    return out.stdout.strip()


def write(root, relpath, content, *, executable=False):
    path = os.path.join(root, relpath)
    os.makedirs(os.path.dirname(path), exist_ok=True) if os.path.dirname(relpath) else None
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)
    if executable:
        os.chmod(path, 0o755)
    return path


def run_runner(root, *, extra_path=None, drop_tools=(), args=(), cwd=None, env_extra=None):
    """Invoke the real gate-runner.py inside `root`. Returns (rc, stdout+stderr).

    extra_path: a dir prepended to PATH (so a fake tool resolves).
    drop_tools: tool names to make absent -- we build a SANITIZED PATH of
    symlinks to the real binaries EXCEPT the dropped ones, so shutil.which()
    returns None for them regardless of the host.
    args: extra CLI args appended after the runner path (e.g. --receipt).
    cwd: run from here instead of `root` (#575: a subdirectory); env_extra: extra env vars."""
    env = dict(os.environ)
    env.update(env_extra or {})
    parts = []
    if extra_path:
        parts.append(extra_path)
    if drop_tools:
        sandbox_bin = os.path.join(root, ".sandbox-bin")
        os.makedirs(sandbox_bin, exist_ok=True)
        # Mirror every binary on the current PATH except the dropped ones.
        seen = set()
        for d in os.environ.get("PATH", "").split(os.pathsep):
            if not d or not os.path.isdir(d):
                continue
            for name in os.listdir(d):
                if name in drop_tools or name in seen:
                    continue
                src = os.path.join(d, name)
                if os.path.isfile(src) and os.access(src, os.X_OK):
                    link = os.path.join(sandbox_bin, name)
                    if not os.path.lexists(link):
                        try:
                            os.symlink(src, link)
                            seen.add(name)
                        except OSError:
                            pass
        parts.append(sandbox_bin)
        env["PATH"] = os.pathsep.join(parts)
    elif parts:
        env["PATH"] = os.pathsep.join(parts + [os.environ.get("PATH", "")])
    proc = subprocess.run(
        [sys.executable, RUNNER, *args], cwd=cwd or root, env=env,
        capture_output=True, text=True, check=False,
    )
    return proc.returncode, proc.stdout + proc.stderr


# --- Form A (delegate) ------------------------------------------------------

def test_form_a_pass():
    with tempfile.TemporaryDirectory() as root:
        git_init(root)
        write(root, "ok.sh", "#!/bin/sh\nexit 0\n", executable=True)
        write(root, ".gates.toml", '[prep_pr]\ngate = "sh ok.sh"\n')
        rc, out = run_runner(root)
        check("Form A: pass -> exit 0", rc == 0)
        check("Form A: announces delegate form", "Form A" in out)
        check("Form A: PASS line printed", "[PASS] gate" in out)


def test_form_a_fail():
    with tempfile.TemporaryDirectory() as root:
        git_init(root)
        write(root, ".gates.toml", '[prep_pr]\ngate = "sh -c \'exit 3\'"\n')
        rc, out = run_runner(root)
        check("Form A: fail -> exit 1", rc == 1)
        check("Form A: FAIL line printed", "[FAIL] gate" in out)


# --- Form B (enumerate) -----------------------------------------------------

def test_form_b_order_and_pass():
    with tempfile.TemporaryDirectory() as root:
        git_init(root)
        marker = os.path.join(root, "order.txt")
        cfg = f"""\
[prep_pr]
  [[prep_pr.steps]]
  name = "first"
  run = "echo 1 >> {marker}"
  [[prep_pr.steps]]
  name = "second"
  run = "echo 2 >> {marker}"
"""
        write(root, ".gates.toml", cfg)
        rc, out = run_runner(root)
        check("Form B: all pass -> exit 0", rc == 0)
        check("Form B: announces enumerate form", "Form B" in out)
        order = []
        if os.path.exists(marker):
            with open(marker, encoding="utf-8") as f:
                order = f.read().split()
        check("Form B: steps run IN ORDER", order == ["1", "2"])
        check("Form B: per-step PASS lines", "[PASS] first" in out and "[PASS] second" in out)


def test_form_b_hard_fail_stops():
    with tempfile.TemporaryDirectory() as root:
        git_init(root)
        marker = os.path.join(root, "ran.txt")
        cfg = f"""\
[prep_pr]
  [[prep_pr.steps]]
  name = "boom"
  run = "sh -c 'exit 1'"
  [[prep_pr.steps]]
  name = "after"
  run = "echo reached >> {marker}"
"""
        write(root, ".gates.toml", cfg)
        rc, out = run_runner(root)
        check("Form B: required fail -> exit 1", rc == 1)
        check("Form B: FAIL line for failing step", "[FAIL] boom" in out)
        check("Form B: stops at first hard fail (later step NOT run)",
              not os.path.exists(marker))


def test_step_lines_carry_duration():
    """#400: the PASS and FAIL lines report per-step wall time after the exit
    code, e.g. `[PASS] fast (exit 0, 0.0s)`. Reporting only; the verdict and
    exit code are unchanged."""
    with tempfile.TemporaryDirectory() as root:
        git_init(root)
        cfg = """\
[prep_pr]
  [[prep_pr.steps]]
  name = "fast"
  run = "true"
  [[prep_pr.steps]]
  name = "slow-soft"
  run = "sleep 0.3; exit 4"
  required = false
"""
        write(root, ".gates.toml", cfg)
        rc, out = run_runner(root)
        check("#400: soft fail still exits 0", rc == 0)
        check("#400: PASS line carries a duration",
              re.search(r"^\[PASS\] fast \(exit 0, \d+\.\ds\)$", out, re.M) is not None)
        m = re.search(r"^\[FAIL\] slow-soft \(exit 4, (\d+\.\d)s\)$", out, re.M)
        check("#400: FAIL line carries a duration", m is not None)
        check("#400: duration reflects real wall time (>= 0.3s)",
              m is not None and float(m.group(1)) >= 0.3)


def test_launch_failure_carries_duration():
    """#400 (Copilot on #451): a step that cannot LAUNCH (OSError, e.g. a vanished cwd)
    reports its wall time too, so every FAIL line has the same shape. Driven through
    _run_command directly: every caller passes the repo root, so no config reaches it."""
    import importlib.util, io, contextlib
    spec = importlib.util.spec_from_file_location("gate_runner_mod", RUNNER)
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
        ok = mod._run_command("ghost", "true", "/nonexistent/gate-runner-cwd")
    out = buf.getvalue()
    check("#400: a launch failure is a FAIL (returns False)", ok is False)
    check("#400: the launch-failure FAIL line carries a duration",
          re.search(r"^\[FAIL\] ghost: could not launch \(.*\), \d+\.\ds$", out, re.M) is not None)


def test_form_b_soft_fail_continues():
    with tempfile.TemporaryDirectory() as root:
        git_init(root)
        marker = os.path.join(root, "ran.txt")
        cfg = f"""\
[prep_pr]
  [[prep_pr.steps]]
  name = "soft"
  run = "sh -c 'exit 1'"
  required = false
  [[prep_pr.steps]]
  name = "after"
  run = "echo reached >> {marker}"
"""
        write(root, ".gates.toml", cfg)
        rc, out = run_runner(root)
        check("Form B: required=false soft fail -> exit 0", rc == 0)
        check("Form B: later step still runs after soft fail",
              os.path.exists(marker))
        check("Form B: soft failure announced", "soft failure" in out)


def test_form_b_skip_if_absent_skips():
    with tempfile.TemporaryDirectory() as root:
        git_init(root)
        cfg = """\
[prep_pr]
  [[prep_pr.steps]]
  name = "needs-tool"
  run = "sh -c 'exit 1'"
  skip_if_absent = "definitely-not-a-real-binary-xyz"
"""
        write(root, ".gates.toml", cfg)
        rc, out = run_runner(root)
        check("skip_if_absent (missing) -> SKIP, exit 0", rc == 0)
        check("skip_if_absent (missing): SKIP line", "[SKIP] needs-tool" in out)
        check("skip_if_absent (missing): run NOT executed (no FAIL)",
              "[FAIL] needs-tool" not in out)


def test_form_b_skip_if_absent_present_runs():
    with tempfile.TemporaryDirectory() as root:
        git_init(root)
        # `sh` is certainly present -> step must RUN (and pass here).
        cfg = """\
[prep_pr]
  [[prep_pr.steps]]
  name = "have-sh"
  run = "sh -c 'exit 0'"
  skip_if_absent = "sh"
"""
        write(root, ".gates.toml", cfg)
        rc, out = run_runner(root)
        check("skip_if_absent (present) -> step RUNS, exit 0", rc == 0)
        check("skip_if_absent (present): PASS not SKIP",
              "[PASS] have-sh" in out and "[SKIP] have-sh" not in out)


def test_form_b_skip_if_no_match_skips():
    with tempfile.TemporaryDirectory() as root:
        git_init(root)
        cfg = """\
[prep_pr]
  [[prep_pr.steps]]
  name = "ui-lint"
  run = "sh -c 'exit 1'"
  skip_if = "web/**/*.ts"
"""
        write(root, ".gates.toml", cfg)
        rc, out = run_runner(root)
        check("skip_if (no match) -> SKIP, exit 0", rc == 0)
        check("skip_if (no match): SKIP line w/ reason",
              "[SKIP] ui-lint" in out and "no files match" in out)


def test_form_b_skip_if_match_runs():
    with tempfile.TemporaryDirectory() as root:
        git_init(root)
        write(root, "web/app.ts", "// ui\n")
        cfg = """\
[prep_pr]
  [[prep_pr.steps]]
  name = "ui-lint"
  run = "sh -c 'exit 0'"
  skip_if = "web/**/*.ts"
"""
        write(root, ".gates.toml", cfg)
        rc, out = run_runner(root)
        check("skip_if (match) -> step RUNS, exit 0", rc == 0)
        check("skip_if (match): PASS not SKIP",
              "[PASS] ui-lint" in out and "[SKIP] ui-lint" not in out)


def test_mutually_exclusive():
    with tempfile.TemporaryDirectory() as root:
        git_init(root)
        cfg = """\
[prep_pr]
gate = "true"
  [[prep_pr.steps]]
  name = "x"
  run = "true"
"""
        write(root, ".gates.toml", cfg)
        rc, out = run_runner(root)
        check("gate + steps both set -> exit 2 (config error)", rc == 2)
        check("mutually exclusive: explained", "mutually exclusive" in out)


def test_broken_toml():
    with tempfile.TemporaryDirectory() as root:
        git_init(root)
        write(root, ".gates.toml", "this is = = not valid toml [[[\n")
        rc, out = run_runner(root)
        check("present-but-broken .gates.toml -> exit 2", rc == 2)
        check("broken toml: parse error surfaced", "could not parse" in out)


def test_malformed_prep_pr_fails_closed():
    # A present config whose [prep_pr] is missing or mis-typed must FAIL CLOSED
    # (exit 2), not silently skip every gate (a typo must never disable gating).
    with tempfile.TemporaryDirectory() as root:
        git_init(root)
        write(root, ".gates.toml", "prep_pr = \"oops\"\n")  # not a table
        rc, out = run_runner(root)
        check("prep_pr not a table -> exit 2 (fail closed)", rc == 2)
        check("prep_pr not a table: failing-closed message", "failing closed" in out)
    with tempfile.TemporaryDirectory() as root:
        git_init(root)
        write(root, ".gates.toml", "[merge_pr]\ncoverage_advisory = false\n")  # no [prep_pr]
        rc, _ = run_runner(root)
        check("config present but no [prep_pr] -> exit 2 (fail closed)", rc == 2)
    with tempfile.TemporaryDirectory() as root:
        git_init(root)
        write(root, ".gates.toml", "[prep_pr]\nsteps = [{ name = \"x\", run = 5 }]\n")
        rc, out = run_runner(root)
        check("step `run` not a string -> exit 2 (fail closed)", rc == 2)
        check("invalid run: explained", "invalid `run`" in out)
    with tempfile.TemporaryDirectory() as root:
        git_init(root)
        write(root, ".gates.toml",
              "[prep_pr]\nsteps = [{ name = \"x\", run = \"true\", required = \"yes\" }]\n")
        rc, out = run_runner(root)
        check("step `required` not a bool -> exit 2 (fail closed)", rc == 2)
        check("invalid required: explained", "invalid `required`" in out)


# --- Fallback chain ---------------------------------------------------------

def test_fallback_umbrella_makefile():
    with tempfile.TemporaryDirectory() as root:
        git_init(root)
        # A real `make gate` target; requires `make` on PATH.
        if subprocess.run(["sh", "-c", "command -v make"],
                          capture_output=True).returncode != 0:
            check("fallback L1 make gate (make unavailable -- skipped)", True)
            return
        write(root, "Makefile", "gate:\n\t@echo made-gate\n")
        rc, out = run_runner(root)
        check("fallback L1: `make gate` target -> exit 0", rc == 0)
        check("fallback L1: announces layer 1 umbrella (make gate)",
              "layer 1" in out and "make gate" in out)


def test_fallback_umbrella_prepush_script():
    with tempfile.TemporaryDirectory() as root:
        git_init(root)
        # No make gate target; ensure `make` cannot find one either.
        write(root, "scripts/pre-push-gate.sh",
              "#!/bin/sh\necho umbrella-ran\nexit 0\n", executable=True)
        rc, out = run_runner(root, drop_tools=("make",))
        check("fallback L1: scripts/pre-push-gate.sh -> exit 0", rc == 0)
        check("fallback L1: announces pre-push-gate.sh",
              "pre-push-gate.sh" in out)


def test_fallback_claude_md():
    with tempfile.TemporaryDirectory() as root:
        git_init(root)
        marker = os.path.join(root, "claude-ran.txt")
        claude = f"""\
# Repo

## Gates (run locally; CI enforces them)

```sh
echo gate-a >> {marker}
echo gate-b >> {marker}
```

## Versioning
nothing
"""
        write(root, "CLAUDE.md", claude)
        # No umbrella: drop make, no pre-push-gate.sh.
        rc, out = run_runner(root, drop_tools=("make",))
        check("fallback L2: CLAUDE.md ## Gates -> exit 0", rc == 0)
        check("fallback L2: announces layer 2", "layer 2" in out)
        ran = []
        if os.path.exists(marker):
            with open(marker, encoding="utf-8") as f:
                ran = f.read().split()
        check("fallback L2: gate commands run in order",
              ran == ["gate-a", "gate-b"])


def test_fallback_claude_md_hard_fail():
    with tempfile.TemporaryDirectory() as root:
        git_init(root)
        claude = """\
## Gates

```sh
sh -c 'exit 5'
echo should-not-run
```
"""
        write(root, "CLAUDE.md", claude)
        rc, out = run_runner(root, drop_tools=("make",))
        check("fallback L2: a failing gate command -> exit 1", rc == 1)


def test_fallback_basics_python():
    with tempfile.TemporaryDirectory() as root:
        git_init(root)
        # No .gates.toml, no make gate, no pre-push-gate.sh, no CLAUDE.md
        # Gates block -> manifest inference from test-*.py harnesses.
        write(root, "test-thing.py", "import sys; sys.exit(0)\n")
        rc, out = run_runner(root, drop_tools=("make",))
        check("fallback L3: python3 test-*.py basics -> exit 0", rc == 0)
        check("fallback L3: announces layer 3 basics", "layer 3" in out)
        check("fallback L3: WARNs about inference", "inferring" in out)


def test_fallback_basics_python_fail():
    with tempfile.TemporaryDirectory() as root:
        git_init(root)
        write(root, "test-thing.py", "import sys; sys.exit(2)\n")
        rc, out = run_runner(root, drop_tools=("make",))
        check("fallback L3: a failing harness -> exit 1", rc == 1)


def test_fallback_terminal_fail_open():
    with tempfile.TemporaryDirectory() as root:
        git_init(root)
        # Nothing detectable at all -> warn and PROCEED (exit 0).
        rc, out = run_runner(root, drop_tools=("make",))
        check("fallback L4: nothing detectable -> exit 0 (fail-open)", rc == 0)
        check("fallback L4: warns 'proceeding without gates'",
              "proceeding without gates" in out)


def test_no_claude_gates_block_falls_through():
    with tempfile.TemporaryDirectory() as root:
        git_init(root)
        # CLAUDE.md WITHOUT a ## Gates block -> layer 2 must NOT match;
        # with no manifest, lands on the terminal fail-open.
        write(root, "CLAUDE.md", "# Repo\n\nNo gates here.\n")
        rc, out = run_runner(root, drop_tools=("make",))
        check("CLAUDE.md w/o ## Gates -> terminal fail-open exit 0", rc == 0)
        check("CLAUDE.md w/o ## Gates: not treated as layer 2",
              "layer 2" not in out)


# --- Part A: gate receipt (--receipt) --------------------------------------

def _load_receipt(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def test_receipt_schema_valid_on_pass():
    with tempfile.TemporaryDirectory() as root:
        git_init(root)
        write(root, "ok.sh", "#!/bin/sh\nexit 0\n", executable=True)
        write(root, ".gates.toml", '[prep_pr]\ngate = "sh ok.sh"\n')
        git_commit(root)
        head = git_head(root)
        rpath = os.path.join(root, "receipt.json")
        rc, out = run_runner(root, args=("--receipt", rpath))
        check("receipt(pass): gate exit unchanged (0)", rc == 0)
        check("receipt(pass): file written", os.path.isfile(rpath))
        r = _load_receipt(rpath)
        check("receipt(pass): schema field", r.get("schema") == "gate-receipt/v1")
        check("receipt(pass): commit_sha == HEAD (full 40)",
              r.get("commit_sha") == head and len(head) == 40)
        check("receipt(pass): tree_sha present 40-hex",
              isinstance(r.get("tree_sha"), str) and len(r["tree_sha"]) == 40)
        check("receipt(pass): worktree is repo root abs path",
              os.path.realpath(r.get("worktree", "")) == os.path.realpath(root))
        check("receipt(pass): result == pass", r.get("result") == "pass")
        check("receipt(pass): producer == gate-runner",
              r.get("producer") == "gate-runner")
        check("receipt(pass): validates against gate-receipt/v1 schema",
              orchestrate_schemas.validate("gate-receipt/v1", r) == [])


def test_receipt_result_fail_still_written():
    with tempfile.TemporaryDirectory() as root:
        git_init(root)
        cfg = """\
[prep_pr]
  [[prep_pr.steps]]
  name = "boom"
  run = "sh -c 'exit 1'"
"""
        write(root, ".gates.toml", cfg)
        git_commit(root)
        head = git_head(root)
        rpath = os.path.join(root, "receipt.json")
        rc, out = run_runner(root, args=("--receipt", rpath))
        check("receipt(fail): gate exit unchanged (1)", rc == 1)
        check("receipt(fail): file STILL written on failure", os.path.isfile(rpath))
        r = _load_receipt(rpath)
        check("receipt(fail): result == fail", r.get("result") == "fail")
        check("receipt(fail): real commit_sha (== HEAD)",
              r.get("commit_sha") == head)
        check("receipt(fail): validates against schema",
              orchestrate_schemas.validate("gate-receipt/v1", r) == [])


def test_receipt_dirty_tree_never_passes():
    # #481 R7: a gate that ran on a DIRTY worktree must not leave a pass receipt
    # (the receipt binds HEAD^{tree}, which the gate did not test).
    with tempfile.TemporaryDirectory() as root:
        git_init(root)
        write(root, "ok.sh", "#!/bin/sh\nexit 0\n", executable=True)
        write(root, ".gates.toml", '[prep_pr]\ngate = "sh ok.sh"\n')
        git_commit(root)
        rpath = os.path.join(root, "receipt.json")
        # Clean first: a real pass receipt exists (and is untracked: must not
        # count as dirt itself).
        rc, out = run_runner(root, args=("--receipt", rpath))
        check("receipt(dirty): clean run passes", rc == 0)
        check("receipt(dirty): clean run, untracked receipt ignored -> pass",
              _load_receipt(rpath).get("result") == "pass")
        # Re-run with the previous (untracked) receipt present: still a pass.
        rc, out = run_runner(root, args=("--receipt", rpath))
        check("receipt(dirty): re-run beside its own old receipt -> pass",
              _load_receipt(rpath).get("result") == "pass")
        # Now dirty the tree: untracked file.
        write(root, "stray.txt", "x\n")
        rc, out = run_runner(root, args=("--receipt", rpath))
        check("receipt(dirty): gate exit unchanged (0)", rc == 0)
        r = _load_receipt(rpath) if os.path.isfile(rpath) else {}
        check("receipt(dirty): stale pass receipt does not survive",
              r.get("result") != "pass")
        check("receipt(dirty): result == fail with a stated reason",
              r.get("result") == "fail" and bool(r.get("reason")))
        check("receipt(dirty): still schema-valid",
              orchestrate_schemas.validate("gate-receipt/v1", r) == [])
        os.unlink(os.path.join(root, "stray.txt"))
        # Tracked modification.
        write(root, "ok.sh", "#!/bin/sh\nexit 0\n# edit\n", executable=True)
        rc, out = run_runner(root, args=("--receipt", rpath))
        r = _load_receipt(rpath)
        check("receipt(dirty): tracked edit -> not pass", r.get("result") == "fail")


def test_receipt_path_in_untracked_dir_not_dirty():
    with tempfile.TemporaryDirectory() as root:
        git_init(root)
        write(root, "ok.sh", "#!/bin/sh\nexit 0\n", executable=True)
        write(root, ".gates.toml", '[prep_pr]\ngate = "sh ok.sh"\n')
        git_commit(root)
        rpath = os.path.join(root, "out", "receipt.json")
        os.makedirs(os.path.dirname(rpath))
        rc, out = run_runner(root, args=("--receipt", rpath))
        check("receipt(untracked dir): rc 0", rc == 0)
        check("receipt(untracked dir): receipt alone is not dirt -> pass",
              os.path.isfile(rpath) and _load_receipt(rpath).get("result") == "pass")
        rc, out = run_runner(root, args=("--receipt", rpath))
        check("receipt(untracked dir): re-run beside its old receipt -> pass",
              _load_receipt(rpath).get("result") == "pass")
        write(root, "out/other.txt", "x\n")
        rc, out = run_runner(root, args=("--receipt", rpath))
        check("receipt(untracked dir): sibling untracked file IS dirt",
              _load_receipt(rpath).get("result") == "fail")


def test_receipt_status_error_is_dirty():
    # Doubt = dirty: if `status` cannot run (corrupt index) there is no pass.
    with tempfile.TemporaryDirectory() as root:
        git_init(root)
        write(root, "ok.sh", "#!/bin/sh\nexit 0\n", executable=True)
        write(root, ".gates.toml", '[prep_pr]\ngate = "sh ok.sh"\n')
        git_commit(root)
        rpath = os.path.join(root, "receipt.json")
        with open(os.path.join(root, ".git", "index"), "wb") as f:
            f.write(b"garbage-not-an-index")
        rc, out = run_runner(root, args=("--receipt", rpath))
        check("receipt(status error): gate exit unchanged (0)", rc == 0)
        check("receipt(status error): receipt written (HEAD resolves)",
              os.path.isfile(rpath))
        r = _load_receipt(rpath) if os.path.isfile(rpath) else {}
        check("receipt(status error): never a pass", r.get("result") == "fail")


def _load_runner_module():
    import importlib.util
    spec = importlib.util.spec_from_file_location("gate_runner_mod", RUNNER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_receipt_review_round_498():
    # PR #498 review (CodeRabbit): a PLAIN gate failure on a clean tree (no
    # `reason`) must also unlink an older pass, so if writing the fail receipt
    # then fails, the stale pass cannot survive. Exercised directly: the write
    # is stubbed to a no-op, which models "schema/write error after unlink".
    mod = _load_runner_module()
    with tempfile.TemporaryDirectory() as root:
        git_init(root)
        write(root, "a.txt", "x\n")
        git_commit(root)
        rpath = os.path.join(root, ".git", "r.json")
        with open(rpath, "w") as f:
            json.dump({"result": "pass"}, f)
        pre = mod._snapshot(root, rpath)
        mod._atomic_write_json = lambda path, obj: None
        mod._write_receipt(rpath, root, 1, [], pre)
        check("receipt(498): clean-tree gate failure removes an older pass",
              not os.path.exists(rpath))
    # PR #498 review (Copilot): a leftover `<receipt>.tmp.<pid>` from an
    # interrupted atomic write inside the worktree is not dirt.
    with tempfile.TemporaryDirectory() as root:
        git_init(root)
        write(root, "ok.sh", "#!/bin/sh\nexit 0\n", executable=True)
        write(root, ".gates.toml", '[prep_pr]\ngate = "sh ok.sh"\n')
        write(root, ".gitignore", "")
        git_commit(root)
        rpath = os.path.join(root, "receipt.json")
        write(root, "receipt.json.tmp.12345", "{}")
        rc, out = run_runner(root, args=("--receipt", rpath))
        r = _load_receipt(rpath) if os.path.isfile(rpath) else {}
        check("receipt(498): leftover .tmp.<pid> is not dirt (pass)",
              r.get("result") == "pass")
        # ...but a look-alike that is NOT the tmp pattern still counts.
        write(root, "receipt.json.tmp.x", "{}")
        rc, out = run_runner(root, args=("--receipt", rpath))
        r = _load_receipt(rpath) if os.path.isfile(rpath) else {}
        check("receipt(498): a non-pid .tmp look-alike is still dirt (fail)",
              r.get("result") == "fail")
    # Round-2 review: a DIRECTORY named like the tmp file must not hide its
    # contents (git reports it as one `name/` entry; realpath strips the slash).
    with tempfile.TemporaryDirectory() as root:
        git_init(root)
        write(root, "ok.sh", "#!/bin/sh\nexit 0\n", executable=True)
        write(root, ".gates.toml", '[prep_pr]\ngate = "sh ok.sh"\n')
        git_commit(root)
        rpath = os.path.join(root, "receipt.json")
        write(root, "receipt.json.tmp.123/payload.sh", "echo evil\n")
        rc, out = run_runner(root, args=("--receipt", rpath))
        r = _load_receipt(rpath) if os.path.isfile(rpath) else {}
        check("receipt(498): a DIRECTORY named <receipt>.tmp.<n>/ is dirt (fail)",
              r.get("result") == "fail")
    # Round-2 review (M1): the untracked-DIR leg also ignores the tmp leftover.
    with tempfile.TemporaryDirectory() as root:
        git_init(root)
        write(root, "ok.sh", "#!/bin/sh\nexit 0\n", executable=True)
        write(root, ".gates.toml", '[prep_pr]\ngate = "sh ok.sh"\n')
        git_commit(root)
        rpath = os.path.join(root, "out", "receipt.json")
        write(root, "out/receipt.json.tmp.123", "{}")
        rc, out = run_runner(root, args=("--receipt", rpath))
        r = _load_receipt(rpath) if os.path.isfile(rpath) else {}
        check("receipt(498): tmp leftover beside a receipt in an untracked dir (pass)",
              r.get("result") == "pass")


def test_receipt_unresolvable_head_removes_stale():
    # #497: when the pre-run HEAD/tree cannot resolve (git missing, not a repo,
    # no commit), no receipt is written -- and an OLDER pass at the path must
    # not survive either, or a consumer reads it as this run's verdict.
    # (a) direct: the unresolvable-snapshot branch of _write_receipt.
    mod = _load_runner_module()
    with tempfile.TemporaryDirectory() as root:
        rpath = os.path.join(root, "r.json")
        with open(rpath, "w") as f:
            json.dump({"result": "pass"}, f)
        mod._write_receipt(rpath, root, 0, [], (None, None, "git status failed"))
        check("receipt(497 a): unresolvable HEAD removes an older pass",
              not os.path.exists(rpath))
    # (b) end-to-end: git absent from PATH, a pass receipt from an earlier run
    # sits at the path. The gate still runs and its exit code is unchanged.
    with tempfile.TemporaryDirectory() as root:
        git_init(root)
        write(root, "ok.sh", "#!/bin/sh\nexit 0\n", executable=True)
        write(root, ".gates.toml", '[prep_pr]\ngate = "sh ok.sh"\n')
        git_commit(root)
        rpath = os.path.join(root, ".git", "receipt.json")
        rc, out = run_runner(root, args=("--receipt", rpath))
        check("receipt(497 b): seeded a real pass receipt",
              os.path.isfile(rpath) and _load_receipt(rpath).get("result") == "pass")
        rc, out = run_runner(root, drop_tools=("git",), args=("--receipt", rpath))
        check("receipt(497 b): git missing -> gate exit unchanged (0)", rc == 0)
        check("receipt(497 b): git missing -> warns about skipping receipt",
              "skipping gate receipt" in out)
        check("receipt(497 b): git missing -> older pass receipt does not survive",
              not os.path.exists(rpath))
    # (c) the unlink itself FAILS (#510 review): it must warn, say so in the
    # skip message, and never claim the stale pass is gone. os.unlink is forced
    # to raise rather than chmod-ing a dir, which a root uid would ignore.
    import io, contextlib
    mod = _load_runner_module()
    with tempfile.TemporaryDirectory() as root:
        rpath = os.path.join(root, "r.json")
        with open(rpath, "w") as f:
            json.dump({"result": "pass"}, f)
        real_unlink = mod.os.unlink
        def _deny(p):
            raise PermissionError(13, "Permission denied", p)
        buf = io.StringIO()
        mod.os.unlink = _deny
        try:
            with contextlib.redirect_stderr(buf):
                mod._write_receipt(rpath, root, 0, [], (None, None, "git status failed"))
        finally:
            mod.os.unlink = real_unlink
        err = buf.getvalue()
        check("receipt(497 c): failed unlink warns with the path",
              "could not remove older gate receipt" in err and rpath in err)
        check("receipt(497 c): skip message admits the receipt could not be removed",
              "could NOT be removed" in err)
        check("receipt(497 c): failed unlink leaves the file (no false claim)",
              os.path.exists(rpath))
        mod.os.unlink = _deny
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                failed = mod._remove_stale(rpath)
        finally:
            mod.os.unlink = real_unlink
        check("receipt(497 c): _remove_stale returns False when the unlink fails",
              failed is False)
        check("receipt(497 c): _remove_stale returns True when nothing is there",
              mod._remove_stale(os.path.join(root, "nope.json")) is True)


def test_receipt_snapshot_before_run_toctou():
    # #481 review round 1: HEAD/tree/dirtiness are sampled BEFORE the run too.
    # (a) a dirty tracked edit the gate itself discards mid-run must not pass.
    with tempfile.TemporaryDirectory() as root:
        git_init(root)
        write(root, "a.txt", "clean\n")
        write(root, ".gates.toml",
              '[prep_pr]\ngate = "git checkout -- a.txt"\n')
        git_commit(root)
        write(root, "a.txt", "BAD\n")
        rpath = os.path.join(root, "receipt.json")
        rc, out = run_runner(root, args=("--receipt", rpath))
        r = _load_receipt(rpath) if os.path.isfile(rpath) else {}
        check("receipt(toctou a): gate exit unchanged (0)", rc == 0)
        check("receipt(toctou a): dirty-then-reverted is not a pass",
              r.get("result") == "fail")
        check("receipt(toctou a): reason names dirty-before-run",
              "dirty-before-run" in r.get("reason", ""))
    # (b) a commit made mid-run: the tree the gate started on is not the one
    # a post-run read would bind.
    with tempfile.TemporaryDirectory() as root:
        git_init(root)
        write(root, "a.txt", "clean\n")
        step = ("sh -c 'echo n > n.txt && git add n.txt && git -c "
                "user.email=t@example.com -c user.name=t commit -q -m mid'")
        write(root, ".gates.toml", f'[prep_pr]\ngate = "{step}"\n')
        git_commit(root)
        pre_head = git_head(root)
        rpath = os.path.join(root, "receipt.json")
        rc, out = run_runner(root, args=("--receipt", rpath))
        r = _load_receipt(rpath) if os.path.isfile(rpath) else {}
        check("receipt(toctou b): records the PRE-run commit",
              r.get("commit_sha") == pre_head)
        check("receipt(toctou b): gate exit unchanged (0)", rc == 0)
        check("receipt(toctou b): mid-run commit is not a pass",
              r.get("result") == "fail")
        check("receipt(toctou b): reason names tree-changed-during-run",
              "tree-changed-during-run" in r.get("reason", ""))
        check("receipt(toctou b): still schema-valid",
              orchestrate_schemas.validate("gate-receipt/v1", r) == [])
    # (c) clean and unchanged: pass, bound to the PRE-run tree.
    with tempfile.TemporaryDirectory() as root:
        git_init(root)
        write(root, "ok.sh", "#!/bin/sh\nexit 0\n", executable=True)
        write(root, ".gates.toml", '[prep_pr]\ngate = "sh ok.sh"\n')
        git_commit(root)
        pre_tree = subprocess.run(
            ["git", "rev-parse", "HEAD^{tree}"], cwd=root, env=git_env(root),
            capture_output=True, text=True, check=True).stdout.strip()
        rpath = os.path.join(root, "receipt.json")
        rc, out = run_runner(root, args=("--receipt", rpath))
        r = _load_receipt(rpath)
        check("receipt(toctou c): clean unchanged -> pass",
              r.get("result") == "pass")
        check("receipt(toctou c): tree_sha is the pre-run tree",
              r.get("tree_sha") == pre_tree)
        check("receipt(toctou c): commit_sha is the pre-run HEAD",
              r.get("commit_sha") == git_head(root))


    # (d) the gate itself dirties the tree: dirty-after-run, not a pass.
    with tempfile.TemporaryDirectory() as root:
        git_init(root)
        write(root, "a.txt", "clean\n")
        write(root, ".gates.toml", '[prep_pr]\ngate = "touch stray.txt"\n')
        git_commit(root)
        rpath = os.path.join(root, "receipt.json")
        rc, out = run_runner(root, args=("--receipt", rpath))
        r = _load_receipt(rpath) if os.path.isfile(rpath) else {}
        check("receipt(toctou d): dirtied-by-gate is not a pass",
              r.get("result") == "fail"
              and "dirty-after-run" in r.get("reason", ""))


def test_receipt_steps_records_match():
    with tempfile.TemporaryDirectory() as root:
        git_init(root)
        cfg = """\
[prep_pr]
  [[prep_pr.steps]]
  name = "alpha"
  run = "sh -c 'exit 0'"
  [[prep_pr.steps]]
  name = "beta"
  run = "sh -c 'exit 0'"
  skip_if = "web/**/*.ts"
"""
        write(root, ".gates.toml", cfg)
        git_commit(root)
        rpath = os.path.join(root, "receipt.json")
        rc, out = run_runner(root, args=("--receipt", rpath))
        check("receipt(steps): exit 0", rc == 0)
        r = _load_receipt(rpath)
        steps = r.get("steps", [])
        by_name = {s["name"]: s["result"] for s in steps}
        check("receipt(steps): alpha recorded pass", by_name.get("alpha") == "pass")
        check("receipt(steps): beta recorded skip (no glob match)",
              by_name.get("beta") == "skip")
        check("receipt(steps): granular records validate",
              orchestrate_schemas.validate("gate-receipt/v1", r) == [])


def test_receipt_malformed_form_b_config_error():
    # CR #251 nitpick: exercise --receipt on a MALFORMED Form B step (a config
    # error -> rc=2, distinct from a gate pass/fail). The receipt is STILL written
    # (result=fail, since rc != 0), steps[] holds whatever ran BEFORE the bad step,
    # the malformed step is not recorded, and the receipt stays schema-valid.
    with tempfile.TemporaryDirectory() as root:
        git_init(root)
        cfg = """\
[prep_pr]
  [[prep_pr.steps]]
  name = "ran-first"
  run = "sh -c 'exit 0'"
  [[prep_pr.steps]]
  name = "bad-required"
  run = "sh -c 'exit 0'"
  required = "not-a-bool"
"""
        write(root, ".gates.toml", cfg)
        git_commit(root)
        head = git_head(root)
        rpath = os.path.join(root, "receipt.json")
        rc, out = run_runner(root, args=("--receipt", rpath))
        check("receipt(config-error): gate exits 2 (config error)", rc == 2)
        check("receipt(config-error): receipt STILL written", os.path.isfile(rpath))
        r = _load_receipt(rpath)
        check("receipt(config-error): result == fail (rc != 0)", r.get("result") == "fail")
        check("receipt(config-error): real commit_sha (== HEAD)", r.get("commit_sha") == head)
        by_name = {s["name"]: s["result"] for s in r.get("steps", [])}
        check("receipt(config-error): steps[] holds the step run before the error",
              by_name.get("ran-first") == "pass")
        check("receipt(config-error): the malformed step is NOT recorded",
              "bad-required" not in by_name)
        check("receipt(config-error): still schema-valid",
              orchestrate_schemas.validate("gate-receipt/v1", r) == [])


def test_receipt_non_git_fail_open():
    # A dir that is NOT a git repo: git rev-parse HEAD fails -> no receipt, but
    # the gate's own exit code is UNCHANGED (receipt is a byproduct).
    with tempfile.TemporaryDirectory() as root:
        # deliberately NO git_init
        write(root, "ok.sh", "#!/bin/sh\nexit 0\n", executable=True)
        write(root, ".gates.toml", '[prep_pr]\ngate = "sh ok.sh"\n')
        rpath = os.path.join(root, "receipt.json")
        rc, out = run_runner(root, args=("--receipt", rpath))
        check("receipt(non-git): gate exit unchanged (0)", rc == 0)
        check("receipt(non-git): NO receipt written (fail-open)",
              not os.path.exists(rpath))
        check("receipt(non-git): warns about skipping receipt",
              "receipt" in out.lower())


# --- Part B: pure-oracle memoization (--memoize-dir) -----------------------
# The clean-worktree gate is `git status --porcelain` (untracked counts as
# dirty, #229), so the run-detection marker AND the memoize-dir MUST live OUTSIDE
# the worktree (`ext`) -- an in-repo marker/cache dir would itself show as
# untracked and defeat memoization (which is exactly the safety property).

def test_memoize_pure_step_skipped_second_run():
    with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as ext:
        git_init(root)
        marker = os.path.join(ext, "ran.marker")  # outside the worktree
        memo = os.path.join(ext, "memo")
        cfg = f"""\
[prep_pr]
  [[prep_pr.steps]]
  name = "pure-step"
  run = "touch {marker}"
  pure = true
"""
        write(root, ".gates.toml", cfg)
        git_commit(root)
        # Run 1: clean committed tree -> step runs, marker created, cache written.
        rc1, out1 = run_runner(root, args=("--memoize-dir", memo))
        check("memo: run1 exit 0", rc1 == 0)
        check("memo: run1 executed the step (marker created)",
              os.path.exists(marker))
        check("memo: run1 did NOT report a cache hit", "[MEMO]" not in out1)
        os.remove(marker)
        # Run 2: clean tree, same committed tree -> cache hit -> SKIP.
        rc2, out2 = run_runner(root, args=("--memoize-dir", memo))
        check("memo: run2 exit 0", rc2 == 0)
        check("memo: run2 reports [MEMO] cached pass", "[MEMO] pure-step" in out2)
        check("memo: run2 did NOT re-run the step (marker NOT recreated)",
              not os.path.exists(marker))


def test_memoize_dirty_worktree_reruns():
    with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as ext:
        git_init(root)
        write(root, "tracked.txt", "v1\n")
        marker = os.path.join(ext, "ran.marker")
        memo = os.path.join(ext, "memo")
        cfg = f"""\
[prep_pr]
  [[prep_pr.steps]]
  name = "pure-step"
  run = "touch {marker}"
  pure = true
"""
        write(root, ".gates.toml", cfg)
        git_commit(root)
        os.makedirs(memo, exist_ok=True)
        # Dirty the TRACKED file -> porcelain non-empty -> not memoizable.
        with open(os.path.join(root, "tracked.txt"), "a", encoding="utf-8") as f:
            f.write("dirty\n")
        rc, out = run_runner(root, args=("--memoize-dir", memo))
        check("memo(dirty): exit 0", rc == 0)
        check("memo(dirty): step RAN (marker created)", os.path.exists(marker))
        check("memo(dirty): no [MEMO] line", "[MEMO]" not in out)
        check("memo(dirty): nothing cached", os.listdir(memo) == [])


def test_memoize_untracked_input_reruns():
    # THE #229 false-pass guard: a `pure` step that FAILS when an untracked input
    # file is present must RE-RUN (not memo-skip) once that file appears, because
    # `git status --porcelain` flags the untracked file as dirty. Untracked inputs
    # (the normal state of in-progress work) can never produce a memo false-pass.
    with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as ext:
        git_init(root)
        memo = os.path.join(ext, "memo")
        cfg = """\
[prep_pr]
  [[prep_pr.steps]]
  name = "glob-lint"
  run = "sh -c '! test -e bad.attack'"
  pure = true
"""
        write(root, ".gates.toml", cfg)
        git_commit(root)
        # Run 1: no bad.attack -> passes, cached.
        rc1, out1 = run_runner(root, args=("--memoize-dir", memo))
        check("memo(attack): run1 passes + caches", rc1 == 0 and "[MEMO]" not in out1)
        # Introduce an UNTRACKED input that would fail the step.
        write(root, "bad.attack", "x\n")
        # Run 2: porcelain sees the untracked file -> NOT memoizable -> re-run -> FAIL.
        rc2, out2 = run_runner(root, args=("--memoize-dir", memo))
        check("memo(attack): untracked input -> step RE-RAN (not memo-skipped)",
              "[MEMO]" not in out2)
        check("memo(attack): the real failure surfaces -> exit 1 (no false-pass)",
              rc2 == 1)


def test_memoize_impure_step_never_cached():
    with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as ext:
        git_init(root)
        marker = os.path.join(ext, "ran.marker")
        memo = os.path.join(ext, "memo")
        # No `pure = true` -> NOT on the allowlist, never memoized.
        cfg = f"""\
[prep_pr]
  [[prep_pr.steps]]
  name = "impure-step"
  run = "touch {marker}"
"""
        write(root, ".gates.toml", cfg)
        git_commit(root)
        os.makedirs(memo, exist_ok=True)
        rc1, out1 = run_runner(root, args=("--memoize-dir", memo))
        check("memo(impure): run1 exit 0", rc1 == 0)
        check("memo(impure): nothing cached (pure absent)", os.listdir(memo) == [])
        os.remove(marker)
        rc2, out2 = run_runner(root, args=("--memoize-dir", memo))
        check("memo(impure): run2 re-runs the step (marker recreated)",
              os.path.exists(marker))
        check("memo(impure): no [MEMO] line", "[MEMO]" not in out2)


def test_memoize_failing_pure_not_cached():
    with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as ext:
        git_init(root)
        memo = os.path.join(ext, "memo")
        cfg = """\
[prep_pr]
  [[prep_pr.steps]]
  name = "pure-fail"
  run = "sh -c 'exit 1'"
  pure = true
"""
        write(root, ".gates.toml", cfg)
        git_commit(root)
        os.makedirs(memo, exist_ok=True)
        rc, out = run_runner(root, args=("--memoize-dir", memo))
        check("memo(fail): required pure fail -> exit 1", rc == 1)
        check("memo(fail): a FAILING step is NOT cached (memoize pass-only)",
              os.listdir(memo) == [])


def test_memoize_off_by_default():
    # No --memoize-dir -> zero behavior change (step always runs).
    with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as ext:
        git_init(root)
        marker = os.path.join(ext, "ran.marker")
        cfg = f"""\
[prep_pr]
  [[prep_pr.steps]]
  name = "pure-step"
  run = "touch {marker}"
  pure = true
"""
        write(root, ".gates.toml", cfg)
        git_commit(root)
        rc1, _ = run_runner(root)
        os.remove(marker)
        rc2, out2 = run_runner(root)
        check("memo(off): both runs execute the step", os.path.exists(marker))
        check("memo(off): no [MEMO] line without --memoize-dir",
              "[MEMO]" not in out2 and rc1 == 0 and rc2 == 0)


# --- Part C: opt-in parallel Form B (`jobs`, `exclusive`; #501) -------------
#
# Every instrumentation file (barriers, timestamps, pid files) lives in a
# SEPARATE temp dir, never the worktree, so a receipt can still pass.

_EMIT = """\
import os, sys, time
tag, me, other = sys.argv[1], sys.argv[2], sys.argv[3]
open(me, "w").close()
end = time.time() + 10
while not os.path.exists(other) and time.time() < end:
    time.sleep(0.005)
for i in range(1000):
    (sys.stdout if i % 2 else sys.stderr).write(f"{tag}-line {i}\\n")
    sys.stdout.flush(); sys.stderr.flush()
    if i % 50 == 0:
        time.sleep(0.002)
"""

_SPAN = """\
import sys, time
path, dur = sys.argv[1], float(sys.argv[2])
t0 = time.time(); time.sleep(dur); t1 = time.time()
open(path, "w").write(f"{t0} {t1}\\n")
"""


def _steps_cfg(steps, jobs=None):
    """Build a .gates.toml from (name, run, extra-toml) tuples."""
    head = "[prep_pr]\n" + (f"jobs = {jobs}\n" if jobs is not None else "")
    body = ""
    for name, run, extra in steps:
        body += (f"  [[prep_pr.steps]]\n  name = \"{name}\"\n"
                 f"  run = '''{run}'''\n" + (f"  {extra}\n" if extra else ""))
    return head + body


def _gone(pid, *, group):
    """True once the pid (or process group) no longer exists, waiting up to 3s
    for the kernel/launchd to finish reaping.

    EPERM counts as GONE, as in the runner's own `_group_alive` (#546). Every
    process a step starts runs under this harness's uid, so a signal-0 probe of
    a live one can never be refused. Measured on Darwin: a group holding only
    zombies (killed, leader not yet reaped) answers EPERM, while a zombie leader
    beside ONE live member answers success, so EPERM cannot hide a survivor. The
    other source is a pid/pgid recycled to another user: the original is gone."""
    end = time.time() + 3
    while time.time() < end:
        try:
            (os.killpg if group else os.kill)(pid, 0)
        except (ProcessLookupError, PermissionError):
            return True
        time.sleep(0.05)
    return False


def _wait_file(path, timeout=10):
    end = time.time() + timeout
    while not os.path.exists(path) and time.time() < end:
        time.sleep(0.01)
    return os.path.exists(path)


def _read_pid(path, timeout=5):
    """The pid a step wrote to `path`, or None after `timeout`. The shell's
    redirect creates (truncates) the file before `echo` writes it, so an empty
    or partial read is retried rather than parsed."""
    end = time.time() + timeout
    while time.time() < end:
        try:
            with open(path) as f:
                text = f.read().strip()
            if text:
                return int(text)
        except (OSError, ValueError):
            pass
        time.sleep(0.01)
    return None


def _norm(out):
    return re.sub(r"\d+\.\ds\)", "N.Ns)", out)


def test_parallel_serial_byte_identical():
    """jobs absent, jobs = 1, and --jobs 1 overriding jobs = 4 all take the
    serial path: identical output (durations normalized) and exit codes."""
    steps = [("a", "echo out-a; echo err-a >&2", ""),
             ("b", "exit 3", "required = false"),
             ("c", "echo out-c", "")]
    outs = []
    for jobs, args in ((None, ()), (1, ()), (4, ("--jobs", "1"))):
        with tempfile.TemporaryDirectory() as root:
            git_init(root)
            write(root, ".gates.toml", _steps_cfg(steps, jobs))
            rc, out = run_runner(root, args=args)
            outs.append((rc, _norm(out).replace(root, "<root>")))
    check("#501: jobs absent / jobs=1 / --jobs 1 give identical serial output",
          outs[0] == outs[1] == outs[2])
    check("#501: serial path never announces jobs=", "jobs=" not in outs[0][1])


def test_parallel_validation():
    """Bad `jobs` (toml or CLI) or a non-bool `exclusive` exits 2, and the
    parallel path launches NOTHING on a bad later step."""
    with tempfile.TemporaryDirectory() as aux:
        marker = os.path.join(aux, "ran")
        for bad in ("0", "-1", "true", '"4"', "1.5"):
            with tempfile.TemporaryDirectory() as root:
                git_init(root)
                write(root, ".gates.toml", _steps_cfg(
                    [("a", f"touch {marker}", "")], jobs=bad))
                rc, _ = run_runner(root)
                check(f"#501: [prep_pr] jobs = {bad} -> exit 2", rc == 2)
        for bad in (("--jobs", "0"), ("--jobs", "abc"), ("--jobs=-2",), ("--jobs",)):
            with tempfile.TemporaryDirectory() as root:
                git_init(root)
                write(root, ".gates.toml", _steps_cfg([("a", "true", "")]))
                rc, _ = run_runner(root, args=bad)
                check(f"#501: {' '.join(bad)} -> exit 2", rc == 2)
        for jobs in (4, None):   # parallel first: serial validates incrementally
            with tempfile.TemporaryDirectory() as root:
                git_init(root)
                write(root, ".gates.toml", _steps_cfg(
                    [("a", f"touch {marker}", ""),
                     ("b", "true", "exclusive = 1")], jobs=jobs))
                rc, out = run_runner(root)
                check(f"#501: non-bool exclusive -> exit 2 (jobs={jobs})", rc == 2)
                if jobs == 4:
                    check("#501: parallel path launched nothing before "
                          "rejecting the config", not os.path.exists(marker))


def test_parallel_output_contiguous():
    """Two steps run CONCURRENTLY (each waits for the other to start), each
    writing 1000 lines alternating stdout/stderr. Each block prints whole, in
    declaration order, followed by its own verdict line."""
    with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as aux:
        git_init(root)
        emit = write(aux, "emit.py", _EMIT)
        sa, sb = os.path.join(aux, "a.started"), os.path.join(aux, "b.started")
        write(root, ".gates.toml", _steps_cfg(
            [("A", f"python3 {emit} A {sa} {sb}", ""),
             ("B", f"python3 {emit} B {sb} {sa}", "")], jobs=2))
        rc, out = run_runner(root)
        lines = out.splitlines()
        tags = [ln[0] for ln in lines if re.match(r"^[AB]-line \d+$", ln)]
        check("#501: interleave: rc 0", rc == 0)
        check("#501: interleave: all 2000 lines captured", len(tags) == 2000)
        check("#501: interleave: each step's output is one contiguous block, "
              "in declaration order", tags == ["A"] * 1000 + ["B"] * 1000)
        ia = max(i for i, ln in enumerate(lines) if ln.startswith("A-line"))
        ib = max(i for i, ln in enumerate(lines) if ln.startswith("B-line"))
        check("#501: interleave: each block is followed by its own verdict",
              lines[ia + 1].startswith("[PASS] A ")
              and lines[ib + 1].startswith("[PASS] B "))


def test_parallel_declaration_order():
    """A later fast step that FINISHES first still prints after the earlier
    slow step (the slow step does not end until the fast one has ended)."""
    with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as aux:
        git_init(root)
        done = os.path.join(aux, "fast.done")
        write(root, ".gates.toml", _steps_cfg(
            [("slow", f"while [ ! -e {done} ]; do sleep 0.02; done; echo SLOW-OUT", ""),
             ("fast", f"echo FAST-OUT; touch {done}", "")], jobs=2))
        rc, out = run_runner(root)
        pos = [out.find(s) for s in ("SLOW-OUT", "[PASS] slow", "FAST-OUT", "[PASS] fast")]
        check("#501: order: rc 0 (fast finished first, else slow would hang)", rc == 0)
        check("#501: order: slow block + verdict print before the fast block",
              -1 not in pos and pos == sorted(pos))


def test_parallel_exclusive_overlaps_nothing():
    """jobs = 4 over A, B, X(exclusive), C, D: X's run interval overlaps no
    other step's, while the non-exclusive neighbours do overlap (control)."""
    with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as aux:
        git_init(root)
        span = write(aux, "span.py", _SPAN)
        names = ["A", "B", "X", "C", "D"]
        steps = [(n, f"python3 {span} {os.path.join(aux, n)} 0.4",
                  "exclusive = true" if n == "X" else "") for n in names]
        write(root, ".gates.toml", _steps_cfg(steps, jobs=4))
        rc, out = run_runner(root)
        iv = {}
        for n in names:
            p = os.path.join(aux, n)
            if os.path.exists(p):
                iv[n] = tuple(float(x) for x in open(p).read().split())

        def overlap(a, b):
            return iv[a][0] < iv[b][1] and iv[b][0] < iv[a][1]
        check("#501: exclusive: rc 0 and every step ran", rc == 0 and len(iv) == 5)
        check("#501: exclusive: X overlaps no other step",
              len(iv) == 5 and not any(overlap("X", n) for n in "ABCD"))
        check("#501: exclusive: control - A/B and C/D did run concurrently",
              len(iv) == 5 and overlap("A", "B") and overlap("C", "D"))


def test_parallel_fail_fast_kills_groups():
    """A required failure while a `sleep 30` sibling runs: exit 1 well inside
    the sleep, the sibling's whole process group (incl. a backgrounded
    descendant) is gone, the failing output prints in full, nothing later
    launches, and the receipt records the cancelled sibling as a failure."""
    with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as aux:
        git_init(root)
        pg, desc, later = (os.path.join(aux, n) for n in ("pgid", "desc", "later"))
        sib = f"echo $$ > {pg}; sleep 30 & echo $! > {desc}; sleep 30"
        boom = (f"while [ ! -s {desc} ]; do sleep 0.02; done; "
                "i=0; while [ $i -lt 300 ]; do echo BOOM-$i; i=$((i+1)); done; exit 7")
        write(root, ".gates.toml", _steps_cfg(
            [("sib", sib, ""), ("boom", boom, ""), ("later", f"touch {later}", "")],
            jobs=2))
        git_commit(root)
        rpath = os.path.join(root, ".git", "receipt.json")
        t0 = time.time()
        rc, out = run_runner(root, args=("--receipt", rpath))
        took = time.time() - t0
        pgid, dpid = _read_pid(pg), _read_pid(desc)
        check("#501: fail-fast: exit 1", rc == 1)
        check(f"#501: fail-fast: returns within the kill grace, not the 30s sleep "
              f"({took:.1f}s)", took < 10)
        check("#501: fail-fast: sibling process group is gone",
              pgid is not None and _gone(pgid, group=True))
        check("#501: fail-fast: backgrounded descendant is gone",
              dpid is not None and _gone(dpid, group=False))
        check("#501: fail-fast: failing step's output printed in full",
              all(f"BOOM-{i}\n" in out for i in range(300)))
        check("#501: fail-fast: HARD failure line names the failing step",
              "gate-runner: HARD failure at 'boom' -- stopping." in out)
        check("#501: fail-fast: nothing launched after the failure",
              not os.path.exists(later))
        r = _load_receipt(rpath) if os.path.isfile(rpath) else {}
        check("#501: fail-fast: receipt result=fail, schema-valid",
              r.get("result") == "fail"
              and orchestrate_schemas.validate("gate-receipt/v1", r) == [])
        check("#501: fail-fast: cancelled sibling recorded as a failure",
              {"name": "sib", "result": "fail", "cancelled": True} in r.get("steps", []))
        for pid in (pgid, dpid):   # never leak a sleeper if the kill was broken
            if pid:
                try:
                    os.killpg(pid, signal.SIGKILL)
                except OSError:
                    pass


def _leaker_run(name, follow_run, follow_extra=""):
    """Run `leaker` (leaves `sleep 30 &` in its group, then exits 0) beside a
    second step that waits for the leaker to be reaped first. Returns
    (rc, out, took, pgid, dpid)."""
    with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as aux:
        git_init(root)
        pg, desc = os.path.join(aux, "pgid"), os.path.join(aux, "desc")
        leak = f"echo $$ > {pg}; sleep 30 & echo $! > {desc}; exit 0"
        follow = f"while [ ! -s {desc} ]; do sleep 0.02; done; sleep 0.5; {follow_run}"
        write(root, ".gates.toml", _steps_cfg(
            [("leaker", leak, ""), (name, follow, follow_extra)], jobs=2))
        t0 = time.time()
        rc, out = run_runner(root)
        took = time.time() - t0
        return rc, out, took, _read_pid(pg), _read_pid(desc)


def _cleanup_pids(*pids):
    for pid in pids:
        if pid:
            try:
                os.killpg(pid, signal.SIGKILL)
            except OSError:
                pass


def test_parallel_sweeps_finished_groups():
    """A step that already FINISHED (its shell exited 0) but left `sleep 30 &`
    in its process group: that group is swept on a later required failure AND
    on the all-pass path, and the runner still returns within the grace."""
    rc, out, took, pgid, dpid = _leaker_run("boom", "exit 7")
    try:
        check("#501: finished-group sweep (fail-fast): leaker passed before the "
              "failure, exit 1", rc == 1 and "[PASS] leaker" in out
              and "HARD failure at 'boom'" in out)
        check(f"#501: finished-group sweep (fail-fast): within the grace ({took:.1f}s)",
              took < 10)
        check("#501: finished-group sweep (fail-fast): leaker's group is gone",
              pgid is not None and _gone(pgid, group=True))
        check("#501: finished-group sweep (fail-fast): background descendant gone",
              dpid is not None and _gone(dpid, group=False))
    finally:
        _cleanup_pids(pgid, dpid)
    rc, out, took, pgid, dpid = _leaker_run("ok", "true")
    try:
        check("#501: finished-group sweep (all-pass): rc 0 within the grace "
              f"({took:.1f}s)", rc == 0 and took < 10)
        check("#501: finished-group sweep (all-pass): leaker's group is gone",
              pgid is not None and _gone(pgid, group=True))
    finally:
        _cleanup_pids(pgid, dpid)


def test_parallel_child_signal_mask_clean():
    """The launch window blocks INT/TERM/HUP in the runner; a launched step must
    NOT inherit that mask, or it could never receive cleanup's SIGTERM."""
    probe = ("python3 -c 'import signal, sys; "
             "sys.exit(3 if signal.pthread_sigmask(signal.SIG_BLOCK, []) & "
             "{signal.SIGINT, signal.SIGTERM, signal.SIGHUP} else 0)'")
    with tempfile.TemporaryDirectory() as root:
        git_init(root)
        write(root, ".gates.toml", _steps_cfg(
            [("probe", probe, ""), ("other", "true", "")], jobs=2))
        rc, out = run_runner(root)
        check("#501: launched step does not inherit the launch-window signal mask",
              rc == 0 and "[PASS] probe" in out)


def test_parallel_interrupt_kills_groups():
    for sig in (signal.SIGINT, signal.SIGHUP):
        _interrupt_kills_groups(sig)


def _interrupt_kills_groups(sig):
    """SIGINT (or SIGHUP) to the runner while a step holds: every process group
    is killed and no pass receipt is written."""
    with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as aux:
        git_init(root)
        pg = os.path.join(aux, "pgid")
        write(root, ".gates.toml", _steps_cfg(
            [("hold", f"echo $$ > {pg}; sleep 30", ""), ("ok", "true", "")], jobs=2))
        git_commit(root)
        rpath = os.path.join(root, ".git", "receipt.json")
        proc = subprocess.Popen([sys.executable, RUNNER, "--receipt", rpath],
                                cwd=root, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)
        pgid = _read_pid(pg)
        proc.send_signal(sig)
        try:
            rc = proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill(); rc = None
        check(f"#501: {sig.name}: runner exits non-zero promptly", rc not in (None, 0))
        check(f"#501: {sig.name}: the held step's process group is gone",
              pgid is not None and _gone(pgid, group=True))
        r = _load_receipt(rpath) if os.path.isfile(rpath) else {}
        check(f"#501: {sig.name}: no pass receipt", r.get("result") != "pass")
        if pgid:
            try:
                os.killpg(pgid, signal.SIGKILL)
            except OSError:
                pass


def test_parallel_receipt():
    """jobs = 4, clean tree, all pass: result=pass with steps[] in declaration
    order; and NO receipt exists while a child is still running."""
    with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as aux:
        git_init(root)
        go, held, f3 = (os.path.join(aux, n) for n in ("go", "held", "f3"))
        write(root, ".gates.toml", _steps_cfg(
            [("slow", f"touch {held}; while [ ! -e {go} ]; do sleep 0.02; done", ""),
             ("f2", "true", ""), ("f3", f"touch {f3}", ""), ("f4", "true", "")],
            jobs=4))
        git_commit(root)
        rpath = os.path.join(root, ".git", "receipt.json")
        proc = subprocess.Popen([sys.executable, RUNNER, "--receipt", rpath],
                                cwd=root, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)
        ready = _wait_file(held) and _wait_file(f3)
        time.sleep(0.3)   # let the fast siblings be reaped
        early = os.path.exists(rpath)
        open(go, "w").close()
        try:
            rc = proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            proc.kill(); rc = None
        check("#501: receipt: no receipt while a child still runs",
              ready and not early)
        r = _load_receipt(rpath) if os.path.isfile(rpath) else {}
        check("#501: receipt: jobs=4 all-pass clean tree -> result=pass",
              rc == 0 and r.get("result") == "pass")
        check("#501: receipt: steps[] in declaration order",
              [s.get("name") for s in r.get("steps", [])] == ["slow", "f2", "f3", "f4"])


def test_parallel_double_interrupt_term_ignoring():
    """A step that IGNORES SIGTERM, then SIGINT and a second SIGINT inside the
    kill grace: cleanup is not cut short, the SIGKILL leg reaps the group, and
    no `gate-runner-*` capture dir leaks."""
    with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as aux:
        git_init(root)
        pg, tmp = os.path.join(aux, "pgid"), os.path.join(aux, "tmp")
        os.makedirs(tmp)
        write(root, ".gates.toml", _steps_cfg(
            [("deaf", f"trap '' TERM; echo $$ > {pg}; sleep 60", ""),
             ("ok", "true", "")], jobs=2))
        proc = subprocess.Popen([sys.executable, RUNNER], cwd=root,
                                env=dict(os.environ, TMPDIR=tmp),
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        pgid = _read_pid(pg)
        proc.send_signal(signal.SIGINT); time.sleep(1)
        proc.send_signal(signal.SIGINT)
        try:
            _, err = proc.communicate(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill(); err = b""; proc.wait()
        check("#501: double SIGINT: runner exits 130, no traceback",
              proc.returncode == 130 and b"Traceback" not in err)
        check("#501: double SIGINT: the TERM-ignoring group is gone (SIGKILL leg)",
              pgid is not None and _gone(pgid, group=True))
        check("#501: double SIGINT: no gate-runner-* temp dir leaked",
              not [n for n in os.listdir(tmp) if n.startswith("gate-runner-")])
        if pgid:
            try:
                os.killpg(pgid, signal.SIGKILL)
            except OSError:
                pass


def test_parallel_soft_skip_memo():
    """The parallel path honors `required = false`, both skip predicates, and
    pure-step memoization (lookup, and a write on PASS only)."""
    with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as aux:
        git_init(root)
        later, sk1, sk2, pure = (os.path.join(aux, n)
                                 for n in ("later", "sk1", "sk2", "pure"))
        memo = os.path.join(aux, "memo")
        write(root, ".gates.toml", _steps_cfg(
            [("soft", "exit 3", "required = false\n  pure = true"),
             ("absent", f"touch {sk1}", 'skip_if_absent = "no-such-tool-501"'),
             ("nomatch", f"touch {sk2}", 'skip_if = "no-such-dir-501/**"'),
             ("pure", f"touch {pure}", "pure = true"),
             ("later", f"touch {later}", "")], jobs=2))
        git_commit(root)
        rc, out = run_runner(root, args=("--memoize-dir", memo))
        check("#501: soft: rc 0 and later steps still run",
              rc == 0 and os.path.exists(later))
        check("#501: soft: [WARN] soft failure line",
              "[WARN] soft: soft failure (required=false)" in out)
        check("#501: skip: skip_if_absent and skip_if skip in parallel mode",
              "[SKIP] absent:" in out and "[SKIP] nomatch:" in out
              and not os.path.exists(sk1) and not os.path.exists(sk2))
        check("#501: memo: exactly one entry written (PASS only, not the soft fail)",
              os.path.isdir(memo) and len(os.listdir(memo)) == 1)
        os.remove(pure)
        rc2, out2 = run_runner(root, args=("--memoize-dir", memo))
        check("#501: memo: second run is a [MEMO] hit and does not re-run",
              rc2 == 0 and "[MEMO] pure:" in out2 and not os.path.exists(pure))


class _FakeProc:
    """Stands in for Popen: poll() returns None `holds` times, then `code`."""
    def __init__(self, code, holds=0):
        self.pid, self.code, self.holds = 999999, code, holds
        self.returncode = None

    def poll(self):
        if self.holds:
            self.holds -= 1; return None
        return self.code

    def wait(self):
        return self.code


def _cmd_of(argv):
    """The step command a parallel launch hands Popen. Since #539 A4 a step starts HELD:
    `["/bin/sh", "-c", <hold>, "sh", <command>]`, the command last."""
    return argv[-1] if isinstance(argv, list) else argv


def _inproc_parallel(steps, popen, jobs=2, patch=None):
    """Run run_form_b_parallel in-process with Popen replaced. Returns
    (rc, records, output)."""
    import importlib.util, io, contextlib, types
    spec = importlib.util.spec_from_file_location("gate_runner_par", RUNNER)
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
    mod.subprocess = types.SimpleNamespace(Popen=popen, DEVNULL=subprocess.DEVNULL,
                                           STDOUT=subprocess.STDOUT)
    # #539 A4: no REAL orphan watchdog here. A _FakeProc's pid (999999) is no group of ours,
    # and a real watchdog listing it would SIGKILL that number at this process's exit.
    def no_watchdog():
        return None
    mod._watchdog = no_watchdog
    for k, v in (patch or {}).items():
        setattr(mod, k, v(getattr(mod, k)))
    buf = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
    with tempfile.TemporaryDirectory() as root, contextlib.redirect_stdout(buf), \
            contextlib.redirect_stderr(buf):
        try:
            rc, records = mod.run_form_b_parallel(steps, root, "/nonexistent-memo", jobs)
        finally:
            buf.flush()
    assert not mod._WD, "an in-process parallel run started a real orphan watchdog"
    return rc, records, buf.buffer.getvalue().decode()


def test_parallel_launch_error_and_tiebreak():
    def boom(*a, **k):
        raise OSError("simulated launch failure")
    rc, recs, out = _inproc_parallel(
        [{"name": "ghost", "run": "x"}, {"name": "next", "run": "y"}], boom, jobs=1)
    check("#501: launch OSError on a required step is a HARD failure",
          rc == 1 and "HARD failure at 'ghost'" in out
          and recs == [{"name": "ghost", "result": "fail"}])
    rc, recs, out = _inproc_parallel(
        [{"name": "opt", "run": "x", "required": False},
         {"name": "opt2", "run": "y", "required": False}], boom, jobs=1)
    check("#501: launch OSError on an optional step warns and continues",
          rc == 0
          and "[WARN] opt: soft failure (required=false), continuing." in out
          and "[WARN] opt2: soft failure (required=false), continuing." in out
          and recs == [{"name": "opt", "result": "fail"},
                       {"name": "opt2", "result": "fail"}])
    rc, recs, out = _inproc_parallel(
        [{"name": "a", "run": "x"}, {"name": "b", "run": "y"}],
        lambda *a, **k: _FakeProc(1))
    check("#501: simultaneous required failures name the earlier-declared step",
          rc == 1 and "HARD failure at 'a'" in out)


def test_parallel_launch_signal_mask():
    """INT/TERM/HUP are blocked across Popen + registration, and the previous
    mask is restored after a launch AND after a launch OSError."""
    sigs = {signal.SIGINT, signal.SIGTERM, signal.SIGHUP}
    seen = []

    def spy(ok):
        def popen(*a, **k):
            seen.append(signal.pthread_sigmask(signal.SIG_BLOCK, []) >= sigs)
            if not ok:
                raise OSError("simulated launch failure")
            return _FakeProc(0)
        return popen
    before = signal.pthread_sigmask(signal.SIG_BLOCK, [])
    for ok in (True, False):
        seen.clear()
        _inproc_parallel([{"name": "s", "run": "x", "required": False}], spy(ok))
        after = signal.pthread_sigmask(signal.SIG_BLOCK, [])
        what = "launch" if ok else "launch OSError"
        check(f"#501: signals blocked during Popen ({what})", seen == [True])
        check(f"#501: signal mask restored after {what}", after == before)


def test_parallel_head_checked_once():
    """A head blocked on capacity for many polls runs its skip predicate and
    memo lookup exactly once."""
    calls = []

    def count(fn):
        def wrapped(step, *a):
            calls.append((fn.__name__, step if isinstance(step, str) else step["name"]))
            return fn(step, *a) if fn.__name__ == "_skip_reason" else None
        return wrapped
    steps = [{"name": n, "run": "x", "pure": True} for n in ("h1", "h2", "blocked")]
    rc, _, _ = _inproc_parallel(steps, lambda *a, **k: _FakeProc(0, holds=10),
                                patch={"_skip_reason": count, "_memoizable_tree": count})
    skips = [c for c in calls if c == ("_skip_reason", "blocked")]
    trees = [c for c in calls if c[0] == "_memoizable_tree"]
    check("#501: blocked head: skip predicate ran once",
          rc == 0 and len(skips) == 1)
    check("#501: blocked head: memo lookup ran once per step", len(trees) == 3)


# --- #546: an interrupt must never raise from inside Popen.poll() ------------

class _LockProc(_FakeProc):
    """A fake Popen whose poll() has the shape of Popen._internal_poll: a
    non-blocking acquire of a non-reentrant lock, then a `try` whose `finally`
    releases it. The FIRST poll signals this process between the two, which is
    exactly where an exception raised from a signal handler leaks the lock (the
    real hang: cleanup's wait() then blocks on it forever). First poll returns
    `first`, every later one `then`."""
    def __init__(self, sig, first=None, then=-15):
        super().__init__(then)
        self.sig, self.first, self.polls = sig, first, 0
        self.lock = threading.Lock()

    def _boundary(self):
        """A Python-level call: a pending handler runs here at the latest."""

    def poll(self):
        if not self.lock.acquire(False):
            return None
        self.polls += 1
        if self.polls == 1:
            signal.raise_signal(self.sig); self._boundary()
        try:
            return self.first if self.polls == 1 else self.code
        finally:
            self.lock.release()


def _with_outer_handlers(fn):
    """Run fn() from the state a real runner starts in, made safe for the
    harness: SIGINT on Python's own raising handler, TERM/HUP on a recording
    one (their default would kill the harness if the runner installed nothing).
    Returns (fn result, signals the OUTER handler saw, {sig: restored?})."""
    seen = []

    def outer(signum, frame):
        seen.append(signum)
    want = {signal.SIGINT: signal.default_int_handler,
            signal.SIGTERM: outer, signal.SIGHUP: outer}
    old = {s: signal.signal(s, h) for s, h in want.items()}
    try:
        res = fn()
        restored = {s: signal.getsignal(s) is h for s, h in want.items()}
    finally:
        for s, h in old.items():
            signal.signal(s, h)
    return res, seen, restored


def test_parallel_interrupt_never_raises_in_poll():
    """THE #546 regression: SIGINT, SIGTERM or SIGHUP landing inside poll(),
    after its lock is taken and before its `try`, still ends the run as an
    interrupt, and the lock is NOT left held."""
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        p = _LockProc(sig)
        (rc, recs, out), seen, restored = _with_outer_handlers(
            lambda: _inproc_parallel([{"name": "s", "run": "x"}], lambda *a, **k: p))
        check(f"#546: {sig.name} inside poll(): the signal fired there, once",
              p.polls >= 1 and seen == [])
        check(f"#546: {sig.name} inside poll(): poll's lock is not leaked",
              not p.lock.locked())
        check(f"#546: {sig.name} inside poll(): still an interrupt (rc 130, step "
              "cancelled)", rc == 130 and "gate-runner: interrupted" in out
              and recs == [{"name": "s", "result": "fail", "cancelled": True}])
        check(f"#546: {sig.name} inside poll(): previous handlers restored",
              all(restored.values()))


def test_parallel_interrupt_in_last_iteration():
    """A signal recorded during the iteration that finishes the run is still an
    interrupt: the loop's exit must not drop it and report success."""
    p = _LockProc(signal.SIGTERM, first=0)
    (rc, _, out), _, _ = _with_outer_handlers(
        lambda: _inproc_parallel([{"name": "s", "run": "x"}], lambda *a, **k: p))
    check("#546: signal in the final iteration -> rc 130, not a pass",
          rc == 130 and "gate-runner: interrupted" in out and "all steps passed" not in out)


def test_parallel_interrupt_in_launch_window():
    """A signal that arrives while the launch window has it blocked is acted on
    as soon as the step is registered: nothing further launches."""
    launched = []

    def popen(*a, **k):
        launched.append(_cmd_of(a[0]))
        signal.raise_signal(signal.SIGHUP)   # blocked here: pending until restore
        return _FakeProc(0, holds=50)
    (rc, recs, _), _, _ = _with_outer_handlers(
        lambda: _inproc_parallel([{"name": "a", "run": "x"}, {"name": "b", "run": "y"}],
                                 popen))
    check("#546: signal in the launch window: the launched step is cancelled",
          rc == 130 and recs == [{"name": "a", "result": "fail", "cancelled": True}])
    check("#546: signal in the launch window: no further step launches",
          launched == ["x"])


def test_parallel_interrupt_before_launch():
    """A signal recorded while the parent runs a step's skip predicate (or its
    memo lookup) stops that step from launching at all: a step with side
    effects must not start after the stop request."""
    launched = []

    def popen(*a, **k):
        launched.append(_cmd_of(a[0]))
        return _FakeProc(0, holds=50)

    def noisy(orig):
        def skip_reason(*a, **k):
            signal.raise_signal(signal.SIGTERM)   # recorded, not raised
            return orig(*a, **k)
        return skip_reason
    (rc, recs, _), _, _ = _with_outer_handlers(
        lambda: _inproc_parallel([{"name": "a", "run": "x"}], popen,
                                 patch={"_skip_reason": noisy}))
    check("#546: signal during a skip predicate: still an interrupt (rc 130)",
          rc == 130)
    check("#546: signal during a skip predicate: the step never launches",
          launched == [] and recs == [])


def test_parallel_interrupt_during_output():
    """Printing a finished block can block on a stalled stdout for as long as
    the reader likes, so a signal THERE raises at once instead of waiting for
    the write to return."""
    after = []

    def flush(fn):
        def wrapped(plan, printed):
            if not after:
                signal.raise_signal(signal.SIGTERM)
                after.append("returned")   # reached only if the signal did not raise
            return fn(plan, printed)
        return wrapped
    (rc, _, _), _, _ = _with_outer_handlers(
        lambda: _inproc_parallel([{"name": "s", "run": "x"}],
                                 lambda *a, **k: _FakeProc(0, holds=50),
                                 patch={"_flush_ready": flush}))
    check("#546: signal during output raises there (rc 130)",
          rc == 130 and after == [])


def test_parallel_inherited_ignored_sigint():
    """SIGINT inherited as SIG_IGN (a non-interactive shell's `&` job) stays
    ignored: the run completes, and it is still ignored afterwards."""
    old = signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        p = _LockProc(signal.SIGINT, then=0)
        rc, recs, _ = _inproc_parallel([{"name": "s", "run": "x"}], lambda *a, **k: p)
        still = signal.getsignal(signal.SIGINT) == signal.SIG_IGN
    finally:
        signal.signal(signal.SIGINT, old)
    check("#546: inherited-ignored SIGINT: the run completes (rc 0, step passes)",
          rc == 0 and recs == [{"name": "s", "result": "pass"}] and p.polls >= 2)
    check("#546: inherited-ignored SIGINT: still ignored after the run", still)


# Runs in its OWN process: if cleanup did depend on Popen's lock it would block
# forever, and only a parent with a timeout can turn that into a failed check.
# Each case starts a real `sleep 60` in its own group, breaks Popen's view of it,
# and calls _terminate_groups. `lock-held` gets a 30 s grace it must not need
# (the grace leg); `lock-held-deaf` ignores SIGTERM and gets a 0.3 s grace, so
# only the SIGKILL leg's final blocking reap can collect it.
_REAP_DRIVER = """\
import importlib.util, json, os, signal, subprocess, sys, time
spec = importlib.util.spec_from_file_location("gate_runner_reap", sys.argv[1])
mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
case = sys.argv[2]
run = "exec sleep 60" if case != "lock-held-deaf" else "trap '' TERM; echo; exec sleep 60"
p = subprocess.Popen(["/bin/sh", "-c", run], start_new_session=True,
                     stdout=subprocess.PIPE)
print(p.pid, flush=True)
if case == "lock-held-deaf":
    p.stdout.readline()              # the trap is installed before any signal
if case == "already-reaped":         # reaped behind Popen's back: status lost
    os.kill(p.pid, signal.SIGKILL); os.waitpid(p.pid, 0); seam = True
else:                                # the #546 leak: held by nobody, forever
    seam = p._waitpid_lock.acquire(False)
print("seam" if seam else "no-seam", flush=True)
t0 = time.monotonic()
mod._terminate_groups({0: {"proc": p}}, grace=0.3 if case == "lock-held-deaf" else 30)
took = time.monotonic() - t0
try:
    os.waitpid(p.pid, os.WNOHANG); reaped = False
except ChildProcessError:
    reaped = True
print(json.dumps({"took": took, "returncode": p.returncode, "reaped": reaped}),
      flush=True)
"""


def test_terminate_groups_ignores_popen_lock():
    """Cleanup reaps without Popen's `_waitpid_lock`: with that lock held (what
    an exception raised inside poll() leaves behind, from any source) it still
    kills and reaps the child at once and leaves Popen's returncode set, on the
    SIGTERM leg and on the SIGKILL leg; and a child already reaped behind
    Popen's back does not fail or hang it."""
    want = {"lock-held": -signal.SIGTERM, "lock-held-deaf": -signal.SIGKILL}
    for case in ("lock-held", "lock-held-deaf", "already-reaped"):
        proc = subprocess.Popen([sys.executable, "-c", _REAP_DRIVER, RUNNER, case],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            out, err = proc.communicate(timeout=20)
        except subprocess.TimeoutExpired:
            proc.kill(); out, err = proc.communicate()
        lines = out.splitlines()
        try:
            r = json.loads(lines[2]) if len(lines) > 2 else {}
        except ValueError:
            r = {}
        check(f"#546: cleanup, {case}: the case was set up (driver ran, seam taken)",
              lines[1:2] == ["seam"])
        check(f"#546: cleanup, {case}: returns well inside the grace, no hang "
              f"({r.get('took', -1):.2f}s)", proc.returncode == 0 and 0 <= r.get("took", -1) < 15)
        check(f"#546: cleanup, {case}: the child is reaped and Popen knows it",
              r.get("reaped") is True and r.get("returncode") is not None)
        if case in want:
            check(f"#546: cleanup, {case}: returncode is the real status "
                  f"({want[case]})", r.get("returncode") == want[case])
        if lines and lines[0].isdigit():   # never leak the sleeper if cleanup broke
            _cleanup_pids(int(lines[0]))


# --- Part D: opt-in `--skip <name>` (CI leaves lint to its own pinned steps) --

def test_skip_named_steps_serial_and_parallel():
    """`--skip` skips exactly the named steps on BOTH Form B paths, prints a
    `[SKIP] <name>: --skip` line, and still runs every other step."""
    with tempfile.TemporaryDirectory() as aux:
        for jobs in (None, 4):
            marks = {n: os.path.join(aux, f"{n}-{jobs}") for n in ("a", "b", "c")}
            with tempfile.TemporaryDirectory() as root:
                git_init(root)
                write(root, ".gates.toml", _steps_cfg(
                    [(n, f"touch {m}", "") for n, m in marks.items()], jobs))
                rc, out = run_runner(root, args=("--skip", "a", "--skip=c"))
                check(f"--skip: exit 0 (jobs={jobs})", rc == 0)
                check(f"--skip: named steps did not run (jobs={jobs})",
                      not os.path.exists(marks["a"]) and not os.path.exists(marks["c"]))
                check(f"--skip: unnamed step still ran (jobs={jobs})",
                      os.path.exists(marks["b"]))
                check(f"--skip: [SKIP] lines name the flag (jobs={jobs})",
                      "[SKIP] a: --skip" in out and "[SKIP] c: --skip" in out)


def test_skip_absent_is_byte_identical():
    """No `--skip` -> output identical to a runner that never heard of it: no
    step reports a `--skip` reason and every step runs."""
    with tempfile.TemporaryDirectory() as root:
        git_init(root)
        write(root, ".gates.toml", _steps_cfg([("a", "echo out-a", ""),
                                               ("b", "echo out-b", "")]))
        rc, out = run_runner(root)
        check("--skip absent: exit 0, both steps run",
              rc == 0 and "[PASS] a" in out and "[PASS] b" in out)
        check("--skip absent: no --skip reason anywhere", "--skip" not in out)


def test_skip_refuses_doubt():
    """Every --skip that cannot be honored exactly exits 2 and runs NOTHING: a
    name matching no step (a stale caller, or a renamed step), an empty name, a
    Form A gate, the fallback chain, and a --receipt (which must attest the
    whole gate)."""
    with tempfile.TemporaryDirectory() as aux:
        marker = os.path.join(aux, "ran")
        cases = [
            ("unknown name", _steps_cfg([("a", f"touch {marker}", "")]), ("--skip", "nope")),
            ("unknown name, parallel", _steps_cfg([("a", f"touch {marker}", "")], 4),
             ("--skip", "nope")),
            ("empty name", _steps_cfg([("a", f"touch {marker}", "")]), ("--skip=",)),
            ("trailing --skip", _steps_cfg([("a", f"touch {marker}", "")]), ("--skip",)),
            ("Form A", f'[prep_pr]\ngate = "touch {marker}"\n', ("--skip", "gate")),
            # Two steps sharing a name both match one --skip, so a copied block whose run was
            # changed but not its name would leave CI silently. Refused, nothing runs.
            ("duplicate step name", _steps_cfg([("a", "true", ""), ("a", f"touch {marker}", "")]),
             ("--skip", "a")),
            ("explicit name collides with a derived step-<i>",
             _steps_cfg([("step-1", "true", ""), ("", f"touch {marker}", "")]), ("--skip", "step-1")),
            ("fallback chain", None, ("--skip", "a")),
        ]
        for label, cfg, args in cases:
            with tempfile.TemporaryDirectory() as root:
                git_init(root)
                if cfg is None:
                    write(root, "Makefile", f"gate:\n\ttouch {marker}\n")
                else:
                    write(root, ".gates.toml", cfg)
                rc, _ = run_runner(root, args=args)
                check(f"--skip refused ({label}) -> exit 2", rc == 2)
                check(f"--skip refused ({label}) -> nothing ran",
                      not os.path.exists(marker))
        with tempfile.TemporaryDirectory() as root:
            git_init(root)
            write(root, ".gates.toml", _steps_cfg([("a", f"touch {marker}", "")]))
            git_commit(root)
            rpath = os.path.join(aux, "receipt.json")
            rc, _ = run_runner(root, args=("--skip", "a", "--receipt", rpath))
            check("--skip + --receipt -> exit 2", rc == 2)
            check("--skip + --receipt -> no receipt written", not os.path.exists(rpath))
            check("--skip + --receipt -> nothing ran", not os.path.exists(marker))
            # An explicit EMPTY receipt path is still a --receipt: a truthiness test let it through.
            rc, _ = run_runner(root, args=("--skip", "a", "--receipt="))
            check("--skip + --receipt= (empty) -> exit 2", rc == 2)
            check("--skip + --receipt= (empty) -> nothing ran", not os.path.exists(marker))


# --- Part E: opt-in `--shard K/N` (CI splits the macOS leg across runners, #544) --

def _load_runner():
    import importlib.util
    spec = importlib.util.spec_from_file_location("gate_runner_mod", RUNNER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _expected_shard(name, n):
    """Independent restatement of the contract: sha256 of the UTF-8 name, mod N, 1-based."""
    import hashlib
    return 1 + int(hashlib.sha256(name.encode("utf-8")).hexdigest(), 16) % n


def test_shard_function_partitions_and_is_stable():
    mod = _load_runner()
    import tomllib
    repo = os.path.dirname(os.path.abspath(RUNNER)) + "/.."
    with open(os.path.join(repo, ".gates.toml"), "rb") as fh:
        real = [s["name"] for s in tomllib.load(fh)["prep_pr"]["steps"]]
    synthetic = [f"step-{i}-é" for i in range(40)] + ["a", "b", "c"]
    for label, names in (("real .gates.toml", real), ("synthetic", synthetic)):
        for n in (1, 2, 3, 5):
            got = [mod._shard_of(x, n) for x in names]
            check(f"shard fn ({label}, N={n}): every name lands in one shard 1..N",
                  all(1 <= k <= n for k in got))
            check(f"shard fn ({label}, N={n}): matches the sha256 contract",
                  got == [_expected_shard(x, n) for x in names])
            check(f"shard fn ({label}, N={n}): stable across calls",
                  got == [mod._shard_of(x, n) for x in names])
    check("shard fn: N=1 puts everything in shard 1",
          {mod._shard_of(x, 1) for x in real} == {1})


def test_shard_runs_partition_end_to_end():
    """3 shards x (serial, parallel) run each step exactly once between them."""
    names = [f"s{i}" for i in range(9)]
    with tempfile.TemporaryDirectory() as aux:
        for jobs in (None, 4):
            seen = {}
            for k in (1, 2, 3):
                marks = {n: os.path.join(aux, f"{n}-{jobs}-{k}") for n in names}
                with tempfile.TemporaryDirectory() as root:
                    git_init(root)
                    write(root, ".gates.toml", _steps_cfg(
                        [(n, f"touch {m}", "") for n, m in marks.items()], jobs))
                    rc, out = run_runner(root, args=("--shard", f"{k}/3"))
                    check(f"--shard {k}/3: exit 0 (jobs={jobs})", rc == 0)
                    ran = {n for n, m in marks.items() if os.path.exists(m)}
                    check(f"--shard {k}/3: ran exactly its hashed steps (jobs={jobs})",
                          ran == {n for n in names if _expected_shard(n, 3) == k})
                    check(f"--shard {k}/3: announces the shard (jobs={jobs})",
                          f"shard {k}/3" in out)
                    for n in ran:
                        seen[n] = seen.get(n, 0) + 1
            check(f"--shard: every step ran in exactly one shard (jobs={jobs})",
                  sorted(seen) == sorted(names) and set(seen.values()) == {1})


def test_shard_malformed_and_refusals():
    with tempfile.TemporaryDirectory() as aux:
        marker = os.path.join(aux, "ran")
        cfg = _steps_cfg([("a", f"touch {marker}", "")])
        bad = ["", "0/3", "4/3", "1/0", "a/b", "1", "1/3/5", "-1/3", " 1/3", "1/ 3",
               "1.5/3", "/3", "1/"]
        for v in bad:
            with tempfile.TemporaryDirectory() as root:
                git_init(root)
                write(root, ".gates.toml", cfg)
                rc, _ = run_runner(root, args=(f"--shard={v}",))
                check(f"--shard={v!r} -> exit 2, nothing ran",
                      rc == 2 and not os.path.exists(marker))
        with tempfile.TemporaryDirectory() as root:
            git_init(root)
            write(root, ".gates.toml", cfg)
            rc, _ = run_runner(root, args=("--shard",))
            check("trailing --shard (no value) -> exit 2",
                  rc == 2 and not os.path.exists(marker))
        cases = [
            ("Form A", f'[prep_pr]\ngate = "touch {marker}"\n'),
            ("fallback chain", None),
            ("duplicate step name",
             _steps_cfg([("a", "true", ""), ("a", f"touch {marker}", "")])),
            # A non-string name cannot be hashed: a config error, never a traceback.
            ("non-string step name",
             f'[prep_pr]\n[[prep_pr.steps]]\nname = 123\nrun = "touch {marker}"\n'),
        ]
        for label, c in cases:
            with tempfile.TemporaryDirectory() as root:
                git_init(root)
                if c is None:
                    write(root, "Makefile", f"gate:\n\ttouch {marker}\n")
                else:
                    write(root, ".gates.toml", c)
                rc, _ = run_runner(root, args=("--shard", "1/1"))
                check(f"--shard refused ({label}) -> exit 2, nothing ran",
                      rc == 2 and not os.path.exists(marker))
        with tempfile.TemporaryDirectory() as root:
            git_init(root)
            write(root, ".gates.toml", cfg)
            git_commit(root)
            rpath = os.path.join(aux, "receipt.json")
            for rarg in (("--receipt", rpath), ("--receipt=",)):
                rc, _ = run_runner(root, args=("--shard", "1/1") + rarg)
                check(f"--shard + {rarg[0]} -> exit 2", rc == 2)
            check("--shard + --receipt -> no receipt, nothing ran",
                  not os.path.exists(rpath) and not os.path.exists(marker))


def test_shard_skip_interaction():
    """Membership is computed from the FULL list, so --skip never moves a step
    between shards; a skipped step reports [SKIP] in its own shard and runs nowhere."""
    names = [f"s{i}" for i in range(9)]
    victim = names[0]
    vshard = _expected_shard(victim, 3)
    with tempfile.TemporaryDirectory() as aux:
        ran_all = {}
        for k in (1, 2, 3):
            marks = {n: os.path.join(aux, f"{n}-{k}") for n in names}
            with tempfile.TemporaryDirectory() as root:
                git_init(root)
                write(root, ".gates.toml",
                      _steps_cfg([(n, f"touch {m}", "") for n, m in marks.items()]))
                rc, out = run_runner(root, args=("--shard", f"{k}/3", "--skip", victim))
                check(f"--shard {k}/3 + --skip: exit 0 (a skip naming any shard's step is valid)",
                      rc == 0)
                ran = {n for n, m in marks.items() if os.path.exists(m)}
                check(f"--shard {k}/3 + --skip: ran its hashed steps minus the skipped one",
                      ran == {n for n in names if _expected_shard(n, 3) == k and n != victim})
                check(f"--shard {k}/3 + --skip: [SKIP] line only in the skipped step's shard",
                      (f"[SKIP] {victim}: --skip" in out) == (k == vshard))
                for n in ran:
                    ran_all[n] = ran_all.get(n, 0) + 1
        check("--shard + --skip: union is every step but the skipped one, each once",
              sorted(ran_all) == sorted(n for n in names if n != victim)
              and set(ran_all.values()) == {1})
        with tempfile.TemporaryDirectory() as root:
            git_init(root)
            write(root, ".gates.toml", _steps_cfg([("a", "true", "")]))
            rc, _ = run_runner(root, args=("--shard", "1/1", "--skip", "nope"))
            check("--shard + --skip of an unknown name still exits 2", rc == 2)


def test_shard_absent_is_byte_identical():
    with tempfile.TemporaryDirectory() as root:
        git_init(root)
        write(root, ".gates.toml", _steps_cfg([("a", "echo out-a", ""), ("b", "echo out-b", "")]))
        rc, out = run_runner(root)
        check("--shard absent: both steps run, no shard text anywhere",
              rc == 0 and "[PASS] a" in out and "[PASS] b" in out and "shard" not in out)
        rc1, out1 = run_runner(root, args=("--shard", "1/1"))
        check("--shard 1/1 runs the same steps as no flag",
              rc1 == 0 and "[PASS] a" in out1 and "[PASS] b" in out1)


def test_gitdir_exported_subdirectory_575():
    # #575: GIT_DIR exported (a git hook) and GIT_WORK_TREE not -> git calls the CURRENT
    # DIRECTORY the work tree top. The runner must still find the real repo root.
    with tempfile.TemporaryDirectory() as root:
        root = os.path.realpath(root)
        git_init(root)
        write(root, ".gates.toml",
              '[prep_pr]\ngate = "echo caller-gitdir=${GIT_DIR-unset}"\n')
        write(root, "sub/keep", "x\n")
        git_commit(root)
        head = git_head(root)
        sub = os.path.join(root, "sub")
        gitdir = os.path.join(root, ".git")
        rc, out = run_runner(root, cwd=sub, env_extra={"GIT_DIR": gitdir})
        check("#575(a): from a subdirectory with GIT_DIR exported the runner reads the "
              "repo root's .gates.toml", rc == 0 and f"using {root}/.gates.toml" in out)
        check("#575(d): the gate step still sees the caller's GIT_DIR",
              f"caller-gitdir={gitdir}" in out)
        rc, out = run_runner(root, cwd=sub)
        check("#575(b): the same from a subdirectory with no GIT_DIR (unchanged)",
              rc == 0 and f"using {root}/.gates.toml" in out)
        check("#575(b): and a step then sees no GIT_DIR", "caller-gitdir=unset" in out)
        rpath = os.path.join(root, ".git", "receipt.json")
        rc, out = run_runner(root, cwd=sub, env_extra={"GIT_DIR": gitdir},
                             args=("--receipt", rpath))
        r = _load_receipt(rpath) if os.path.isfile(rpath) else {}
        want_tree = subprocess.run(["git", "rev-parse", "HEAD^{tree}"], cwd=root,
                                   env=git_env(root), capture_output=True, text=True,
                                   check=True).stdout.strip()
        check("#575(c): a receipt written with GIT_DIR exported binds the worktree's HEAD, "
              "tree and root",
              rc == 0 and r.get("result") == "pass" and r.get("commit_sha") == head
              and r.get("tree_sha") == want_tree
              and os.path.realpath(r.get("worktree", "")) == root)
    # (e) A bare repo plus GIT_WORK_TREE: the exported variables are the ONLY way git finds
    # the tree, so the root comes from the inherited environment, and the runner's own git
    # queries must use that same environment or the receipt is skipped ("not a git repo").
    with tempfile.TemporaryDirectory() as base:
        base = os.path.realpath(base)
        bare, wt = os.path.join(base, "repo.git"), os.path.join(base, "wt")
        os.mkdir(wt)
        subprocess.run(["git", "init", "-q", "--bare", bare], env=git_env(wt), check=True)
        env = dict(git_env(wt), GIT_DIR=bare, GIT_WORK_TREE=wt)
        write(wt, ".gates.toml", '[prep_pr]\ngate = "true"\n')
        for cmd in (["add", "-A"], ["-c", "user.email=t@example.com", "-c", "user.name=t",
                                    "commit", "-q", "-m", "init"]):
            subprocess.run(["git"] + cmd, cwd=wt, env=env, check=True, capture_output=True)
        rpath = os.path.join(base, "receipt.json")
        rc, out = run_runner(wt, env_extra={"GIT_DIR": bare, "GIT_WORK_TREE": wt},
                             args=("--receipt", rpath))
        r = _load_receipt(rpath) if os.path.isfile(rpath) else {}
        check("#575(e): a bare repo plus GIT_WORK_TREE still gets a pass receipt (the caller's "
              "environment is used for the runner's git queries; no competing view)",
              rc == 0 and r.get("result") == "pass"
              and os.path.realpath(r.get("worktree", "")) == wt)


def _gx(cwd, root, *args):
    subprocess.run(["git", "-c", "user.email=t@example.com", "-c", "user.name=t", *args],
                   cwd=cwd, env=git_env(root), check=True, capture_output=True)


def test_git_env_agreement_575():
    # The runner's own git queries use the CALLER's environment, like the steps. Where that
    # view and the variable-free view of the same root differ, a receipt must not be a pass.
    with tempfile.TemporaryDirectory() as base:
        base = os.path.realpath(base)
        m, w = os.path.join(base, "M"), os.path.join(base, "W")
        os.mkdir(m); git_init(m)
        write(m, "ok.sh", "exit 0\n")
        write(m, ".gates.toml",
              '[prep_pr]\njobs = 1\n[[prep_pr.steps]]\nname = "syn"\n'
              'run = "for f in $(git ls-files \'*.sh\'); do bash -n \\"$f\\" || exit 1; done"\n'
              'pure = true\n')
        git_commit(m)
        _gx(m, base, "worktree", "add", "-q", "-b", "wb", w)
        write(w, "bad.sh", "if then\n")
        git_commit(w)
        env = {"GIT_DIR": os.path.join(m, ".git")}
        rpath = os.path.join(base, "rA.json")
        rc, out = run_runner(w, env_extra=env, args=("--receipt", rpath))
        r = _load_receipt(rpath) if os.path.isfile(rpath) else {}
        check("#575(f): linked worktree + GIT_DIR=<main .git>: receipt is NOT a pass",
              r.get("result") != "pass" and r.get("reason", "").startswith("git-env-mismatch:"))
    # (g) an exported GIT_INDEX_FILE: the steps would read another index.
    with tempfile.TemporaryDirectory() as root:
        root = os.path.realpath(root)
        git_init(root)
        write(root, ".gates.toml", '[prep_pr]\ngate = "true"\n')
        git_commit(root)
        rpath = os.path.join(root, "..", os.path.basename(root) + "-g.json")
        rc, out = run_runner(root, env_extra={"GIT_INDEX_FILE": os.path.join(root, "nope-index")},
                             args=("--receipt", rpath))
        r = _load_receipt(rpath) if os.path.isfile(rpath) else {}
        check("#575(g): GIT_INDEX_FILE pointing elsewhere: receipt is NOT a pass, reason is "
              "git-env-mismatch (it is checked before the dirty-tree reasons)",
              r.get("result") != "pass" and r.get("reason", "").startswith("git-env-mismatch:"))
        if os.path.isfile(rpath):
            os.unlink(rpath)
    # (i) memo: a COPY of the real index at another path keeps the tree clean and the memo
    # otherwise eligible, so only the agreement check stops a pure step being cached.
    with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as aux:
        root, aux = os.path.realpath(root), os.path.realpath(aux)
        git_init(root)
        write(root, ".gates.toml",
              '[prep_pr]\njobs = 1\n[[prep_pr.steps]]\nname = "p"\nrun = "true"\npure = true\n')
        git_commit(root)
        shutil.copy(os.path.join(root, ".git", "index"), os.path.join(aux, "idx"))
        memo = os.path.join(aux, "memo")
        rc, out = run_runner(root, args=("--memoize-dir", memo))
        check("#575(i): control: without the variable the pure step is memoized on run 1",
              rc == 0 and os.path.isdir(memo) and len(os.listdir(memo)) == 1)
        shutil.rmtree(memo)
        env = {"GIT_INDEX_FILE": os.path.join(aux, "idx")}
        for n in (1, 2):
            rc, out = run_runner(root, env_extra=env, args=("--memoize-dir", memo))
            check(f"#575(i): run {n} under the index mismatch is not a cached pass",
                  rc == 0 and "[MEMO]" not in out)
        check("#575(i): and no memo entry was written",
              not os.path.isdir(memo) or not os.listdir(memo))
    # (h) from repo B with GIT_DIR/GIT_WORK_TREE naming M: M is the root (an exported
    # GIT_WORK_TREE names the tree); never a pass bound to B.
    with tempfile.TemporaryDirectory() as base:
        base = os.path.realpath(base)
        m, b = os.path.join(base, "M"), os.path.join(base, "B")
        for d, g in ((m, "echo gates-of-M"), (b, "echo gates-of-B")):
            os.mkdir(d); git_init(d)
            write(d, ".gates.toml", f'[prep_pr]\ngate = "{g}"\n')
            git_commit(d)
        rpath = os.path.join(base, "rH.json")
        rc, out = run_runner(b, env_extra={"GIT_DIR": os.path.join(m, ".git"),
                                           "GIT_WORK_TREE": m},
                             args=("--receipt", rpath))
        r = _load_receipt(rpath) if os.path.isfile(rpath) else {}
        check("#575(h): GIT_DIR+GIT_WORK_TREE naming M, run from B: M's .gates.toml is used",
              f"using {m}/.gates.toml" in out and "gates-of-M" in out)
        check("#575(h): and a receipt, if written, is not a pass bound to B",
              not r or (r.get("result") != "pass" or os.path.realpath(r["worktree"]) == m))


# --- Part F: `only_if_changed` (a local run skips what the branch left alone, #593) --
#
# The failure that matters is a step skipped when it should have run, so most rows below
# assert that the step ran.

def _oic(root, globs='["a.txt"]', jobs=None, extra=""):
    """A repo whose origin/HEAD resolves, on a branch that so far changed only docs.md. Step
    `plain` has no key, `gated` has it. Returns the marker `gated` touches (under .git)."""
    root = os.path.realpath(root)
    mark = os.path.join(root, ".git", "gated-ran")
    git_init(root)
    _gx(root, root, "symbolic-ref", "HEAD", "refs/heads/main")
    for name in ("a.txt", "b.txt", "docs.md", "d/e/f.txt", "sub/keep"):
        write(root, name, f"{name}\n" * 20)
    write(root, ".gates.toml", _steps_cfg(
        [("plain", "echo plain-out", ""),
         ("gated", f"touch {mark}", f"only_if_changed = {globs}\n  {extra}")], jobs))
    git_commit(root)
    _gx(root, root, "update-ref", "refs/remotes/origin/main", "HEAD")
    _gx(root, root, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    _gx(root, root, "switch", "-q", "-c", "feat")
    write(root, "docs.md", "changed\n")
    git_commit(root, "docs")
    return mark


def _ran(root, mark, **kw):
    """Run the gate: (did `gated` run?, exit code, output). The marker is removed first."""
    if os.path.exists(mark):
        os.unlink(mark)
    rc, out = run_runner(root, **kw)
    return os.path.exists(mark), rc, out


def _git_shim(aux, body):
    """A `git` first on PATH: `body` (sh, may `exit`) runs before the real git."""
    os.makedirs(aux, exist_ok=True)
    write(aux, "git", f"#!/bin/sh\n{body}\nexec {shutil.which('git')} \"$@\"\n", executable=True)
    return aux


_OIC_SKIP = "[SKIP] gated: no changes in a.txt"
_OIC_UNSURE = "gate-runner: only_if_changed: "


def test_only_if_changed_skips():
    """A branch that touched no declared file skips the step, the same way on every path."""
    for label, jobs, extra, kw in [
            ("serial", None, "", {}), ("parallel", 4, "", {}),
            ("parallel, exclusive step", 4, "exclusive = true", {}),
            ("from a subdirectory", None, "", {"sub": True}),
            ("from a subdirectory with GIT_DIR exported", None, "", {"sub": True, "gd": True}),
            ("beside --skip", 4, "", {"args": ("--skip", "plain")}),
            ("with the pool on", 4, "", {"pool": True}),
            ("with the pool on, serial", None, "", {"pool": True})]:
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as gq:
            root, gq = os.path.realpath(root), os.path.realpath(gq)
            mark = _oic(root, jobs=jobs, extra=extra)
            env = {"GIT_DIR": os.path.join(root, ".git")} if kw.get("gd") else {}
            if kw.get("pool"):
                write(gq, "config.toml", "[pool]\nprotocol = 1\nbudget = 4\n")
                env["GATEQ_HOME"] = gq
            ran, rc, out = _ran(root, mark, args=kw.get("args", ()), env_extra=env,
                                cwd=os.path.join(root, "sub") if kw.get("sub") else None)
            check(f"only_if_changed: undeclared change -> skipped, exit 0, reason shown ({label})",
                  not ran and rc == 0 and _OIC_SKIP in out and _OIC_UNSURE not in out)
    with tempfile.TemporaryDirectory() as root:
        mark = _oic(root)
        ran, rc, out = _ran(root, mark, args=("--run-unchanged",))
        check("only_if_changed: --run-unchanged runs the step",
              ran and rc == 0 and "[SKIP]" not in out and "unrecognized" not in out)
        k = _load_runner()._shard_of("gated", 2)
        outs = [_ran(root, mark, args=("--shard", f"{i}/2")) for i in (k, 3 - k)]
        check("only_if_changed: --shard: skipped in the shard that owns it, absent from the other",
              not outs[0][0] and _OIC_SKIP in outs[0][2] and "gated" not in outs[1][2])


def test_only_if_changed_runs_on_change():
    """Every way a declared file can differ from the merge base runs the step."""
    odd = 'we ird\n"q"\té.txt'

    def commit(root):
        git_commit(root, "c")

    def rm(root, *names):
        for n in names:
            os.unlink(os.path.join(root, n))

    def hide(flag):
        def go(root):
            _gx(root, root, "update-index", flag, "a.txt")
            write(root, "a.txt", "hidden edit\n")
        return go

    def same_stat(key, value):
        def go(root):
            path = os.path.join(root, "a.txt")
            _gx(root, root, "config", key, value)
            os.utime(path, (1e9, 1e9)); _gx(root, root, "update-index", "--refresh")
            time.sleep(1.1)        # git compares the ctime in whole seconds
            write(root, "a.txt", "b.txt\n" * 20); os.utime(path, (1e9, 1e9))
        return go

    def fsmonitor(root):           # a monitor that always answers "nothing changed"
        hook = os.path.join(root, ".git", "quiet-monitor")
        write(root, ".git/quiet-monitor", "#!/bin/sh\nprintf 'token\\0'\n"); os.chmod(hook, 0o755)
        _gx(root, root, "config", "core.fsmonitor", hook)
        _gx(root, root, "update-index", "--fsmonitor"); _gx(root, root, "status")
        write(root, "a.txt", "x\n")

    def replaced(root):            # a replace ref gives the merge base the tree of HEAD
        write(root, "a.txt", "x\n"); commit(root)
        _gx(root, root, "replace", "refs/remotes/origin/main^{tree}", "HEAD^{tree}")
        write(root, "docs.md", "more\n")
    rows = [
        ("committed edit", '["a.txt"]', lambda r: (write(r, "a.txt", "x\n"), commit(r))),
        ("staged edit", '["a.txt"]', lambda r: (write(r, "a.txt", "x\n"), _gx(r, r, "add", "a.txt"))),
        ("staged edit, undone in the worktree", '["a.txt"]',
         lambda r: (write(r, "a.txt", "x\n"), _gx(r, r, "add", "a.txt"),
                    write(r, "a.txt", "a.txt\n" * 20))),
        ("unstaged edit", '["a.txt"]', lambda r: write(r, "a.txt", "x\n")),
        ("untracked file", '["d/**"]', lambda r: write(r, "d/new/n.py", "x\n")),
        ("untracked file, status.showUntrackedFiles=no", '["d/**"]',
         lambda r: (_gx(r, r, "config", "status.showUntrackedFiles", "no"), write(r, "d/n", "x\n"))),
        ("committed deletion", '["a.txt", "b.txt"]', lambda r: (rm(r, "a.txt"), commit(r))),
        ("unstaged deletion", '["a.txt"]', lambda r: rm(r, "a.txt")),
        ("rename away (the old path counts)", '["a.txt", "b.txt"]',
         lambda r: _gx(r, r, "mv", "a.txt", "z.txt")),
        ("committed rename away, diff.renames=copies", '["a.txt", "b.txt"]',
         lambda r: (_gx(r, r, "config", "diff.renames", "copies"), _gx(r, r, "mv", "a.txt", "z.txt"),
                    commit(r))),
        ("rename in (the new path counts)", '["d/**"]', lambda r: _gx(r, r, "mv", "a.txt", "d/z.txt")),
        ("a name with a space, newline, quote, tab and non-ASCII letter", '["d/**"]',
         lambda r: (write(r, "d/" + odd, "x\n"), commit(r))),
        ("a `**` glob, several levels down", '["d/**"]', lambda r: write(r, "d/e/f.txt", "x\n")),
        ("a `**` glob matching zero directories", '["**/a.txt"]', lambda r: write(r, "a.txt", "x\n")),
        ("a mode change, core.fileMode=false", '["a.txt"]',
         lambda r: (_gx(r, r, "config", "core.fileMode", "false"),
                    os.chmod(os.path.join(r, "a.txt"), 0o755))),
        ("an edit that keeps size and mtime, core.trustctime=false", '["a.txt"]',
         same_stat("core.trustctime", "false")),
        ("an edit that keeps size and mtime, core.checkStat=minimal", '["a.txt"]',
         same_stat("core.checkStat", "minimal")),
        ("an edit a file monitor does not report", '["a.txt"]', fsmonitor),
        ("a committed edit hidden by a replace ref", '["a.txt"]', replaced),
        ("an assume-unchanged file", '["a.txt"]', hide("--assume-unchanged")),
        ("a skip-worktree file", '["a.txt"]', hide("--skip-worktree")),
    ]
    for n, (label, globs, change) in enumerate(rows):
        for jobs in (None, 4)[:1 if n else 2]:      # decided before either path: one row does both
            with tempfile.TemporaryDirectory() as root:
                mark = _oic(root, globs, jobs)
                before = _ran(root, mark)[0]
                change(root)
                ran, rc, out = _ran(root, mark)
                check(f"only_if_changed: {label} -> runs (jobs={jobs}; skipped before it)",
                      not before and ran and rc == 0 and _OIC_UNSURE not in out)
    with tempfile.TemporaryDirectory() as root:
        mark = _oic(root, '["d/*"]')
        write(root, "d/e/f.txt", "x\n")
        ran, _, out = _ran(root, mark)
        check("only_if_changed: `*` does not cross `/`, so `d/*` names no file: the step runs, "
              "and the output says the glob is stale",
              ran and _OIC_UNSURE + "gated: 'd/*' matches no tracked file" in out)


def test_only_if_changed_runs_on_doubt():
    """Every case where the change set cannot be trusted runs the step and says why."""
    def orphan(r, aux):
        _gx(r, r, "switch", "-q", "--orphan", "lone")
        _gx(r, r, "checkout", "-q", "feat", "--", ".")
        git_commit(r, "lone")

    def two_bases(r, aux):
        _gx(r, r, "switch", "-q", "main"); write(r, "b.txt", "m\n"); git_commit(r, "m1")
        _gx(r, r, "branch", "m1"); _gx(r, r, "merge", "-q", "-m", "x1", "feat")
        _gx(r, r, "update-ref", "refs/remotes/origin/main", "main")
        _gx(r, r, "switch", "-q", "feat"); _gx(r, r, "merge", "-q", "-m", "x2", "m1")

    def submodule(r, aux):
        n = os.path.join(r, "nested"); os.mkdir(n); git_init(n)
        write(n, "x", "x\n"); git_commit(n)
        _gx(r, r, "-c", "advice.addEmbeddedRepo=false", "add", "nested"); git_commit(r, "gitlink")

    def rebase_here(r):            # HEAD becomes the merge base, with one other file changed
        _gx(r, r, "update-ref", "refs/remotes/origin/main", "HEAD")
        write(r, "docs.md", "again\n")

    def dirty_submodule(r, aux):
        submodule(r, aux); rebase_here(r)
        _gx(r, r, "config", "diff.ignoreSubmodules", "all"); write(r, "nested/x", "edited\n")

    def ignored_config(r, aux):    # git reports no edit to a file it ignores
        _gx(r, r, "rm", "-q", "--cached", ".gates.toml")
        write(r, ".git/info/exclude", ".gates.toml\n"); git_commit(r, "untrack"); rebase_here(r)

    def nested(r, aux):
        n = os.path.join(r, "nested"); os.mkdir(n); git_init(n)
        write(n, "x", "x\n"); git_commit(n)

    def shim(body):
        return lambda r, aux: {"extra_path": _git_shim(os.path.join(aux, "bin"), body)}

    def other_index(r, aux):
        shutil.copy(os.path.join(r, ".git", "index"), os.path.join(aux, "idx"))
        return {"env_extra": {"GIT_INDEX_FILE": os.path.join(aux, "idx")}}
    ref = "refs/remotes/origin/HEAD"
    rows = [
        ("no remote default branch", "no remote default branch",
         lambda r, aux: _gx(r, r, "symbolic-ref", "-d", ref)),
        ("the remote default branch names a missing ref", "no single merge base",
         lambda r, aux: _gx(r, r, "symbolic-ref", ref, "refs/remotes/origin/gone")),
        ("no merge base", "no single merge base", orphan),
        ("two merge bases", "no single merge base", two_bases),
        ("a shallow clone", "a shallow clone",
         lambda r, aux: write(r, ".git/shallow", git_head(r) + "\n")),
        ("an empty change set", "nothing changed",
         lambda r, aux: _gx(r, r, "switch", "-q", "main")),
        ("a changed .gates.toml", ".gates.toml changed",
         lambda r, aux: open(os.path.join(r, ".gates.toml"), "a").write("\n# x\n")),
        ("an ignored .gates.toml", ".gates.toml is not tracked", ignored_config),
        ("a changed submodule", "a submodule changed", submodule),
        ("a dirty submodule, diff.ignoreSubmodules=all", "a submodule changed", dirty_submodule),
        ("an untracked nested repository", "an untracked nested repository", nested),
        ("the caller's git index is another file", "git-env-mismatch", other_index),
        ("git diff fails", "git diff failed", shim('case " $* " in *" diff "*) exit 3;; esac')),
        ("git ls-files fails", "git ls-files failed",
         shim('case " $* " in *" ls-files "*) exit 3;; esac')),
        ("git warns but exits 0", "git diff failed",
         shim('case " $* " in *" diff "*) echo "warning: x" >&2;; esac')),
        ("git diff prints something unexpected", "git diff failed",
         shim('case " $* " in *" diff "*) printf "junk\\0a.txt\\0"; exit 0;; esac')),
    ]
    for n, (label, why, setup) in enumerate(rows):
        for jobs in (None, 4)[:1 if n else 2]:      # as in runs_on_change
            with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as aux:
                root, aux = os.path.realpath(root), os.path.realpath(aux)
                mark = _oic(root, jobs=jobs)
                before = _ran(root, mark)[0]
                got = setup(root, aux)
                kw = got if isinstance(got, dict) else {}
                ran, rc, out = _ran(root, mark, **kw)
                check(f"only_if_changed: {label} -> runs, and says why (jobs={jobs})",
                      not before and ran and rc == 0 and _OIC_UNSURE + why in out)
    with tempfile.TemporaryDirectory() as root:
        mark = _oic(root)
        shutil.rmtree(os.path.join(root, ".git")); os.mkdir(os.path.join(root, ".git"))
        ran, rc, out = _ran(root, mark)
        check("only_if_changed: not a git repository -> runs", ran and rc == 0 and _OIC_UNSURE in out)
    with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as aux:
        mark = _oic(root)
        ran, rc, out = _ran(root, mark, drop_tools=("git",))
        check("only_if_changed: no git on PATH -> runs", ran and rc == 0 and _OIC_UNSURE in out)
        shutil.rmtree(os.path.join(root, ".sandbox-bin"))
        mod, path = _load_runner(), os.environ["PATH"]
        mod.GIT_TIMEOUT_S = 0.5
        os.environ["PATH"] = _git_shim(os.path.join(os.path.realpath(aux), "bin"),
                                       'case " $* " in *" diff "*) exec sleep 20;; esac') + ":" + path
        t0 = time.time()
        try:
            mod._changed_files(os.path.realpath(root))
            why = "no error"
        except mod._Unsure as e:
            why = str(e)
        finally:
            os.environ["PATH"] = path
        check("only_if_changed: a git command that hangs is doubt, not a wait",
              why == "git diff failed" and time.time() - t0 < 15)
        # Each probe behind _git_env_mismatch, which also guards receipts and memos.
        hang = 'case " $* " in *" %s "*) %s exec sleep 20;; esac'
        for label, flag, when, want in (
                ("the caller's view", "--absolute-git-dir", "", "git-env-mismatch: git timed out"),
                ("only the view without GIT_* variables", "--absolute-git-dir",
                 '[ -n "$GIT_DIR" ] ||', "git-env-mismatch: git timed out"),
                ("the list of git's variables", "--local-env-vars", "", "")):
            mod = _load_runner(); mod.GIT_TIMEOUT_S = 0.5
            with tempfile.TemporaryDirectory() as shim:
                os.environ["PATH"] = _git_shim(os.path.join(os.path.realpath(shim), "bin"),
                                               hang % (flag, when)) + ":" + path
                os.environ["GIT_DIR"] = os.path.join(os.path.realpath(root), ".git")
                t0 = time.time()
                try:
                    why = mod._git_env_mismatch(os.path.realpath(root))
                finally:
                    os.environ["PATH"] = path
                    del os.environ["GIT_DIR"]
            check(f"git environment check: {label} hangs -> bounded, and never read as a match "
                  "when a view is missing", time.time() - t0 < 10
                  and (why.startswith(want) if want else why == ""))


def test_only_if_changed_malformed():
    """A malformed value is a config error on every path, and nothing runs."""
    for value in ('"a.txt"', "[]", '[""]', '["  "]', "[1]", "true", '["a.txt", 2]', '["/a.txt"]',
                  '["./a.txt"]', '["d/../a.txt"]', '["d/"]', '["d//e"]'):
        for jobs, args in ((None, ()), (4, ()), (4, ("--run-unchanged",))):
            with tempfile.TemporaryDirectory() as root:
                mark = _oic(root, value, jobs)
                ran, rc, out = _ran(root, mark, args=args)
                check(f"only_if_changed = {value} -> exit 2, nothing ran (jobs={jobs}, {args})",
                      rc == 2 and not ran and "plain-out" not in out
                      and "invalid `only_if_changed`" in out)
    glob_re = _load_runner()._glob_re
    for bad in ("[ab].txt", "a]", "a\\b", "a\tb", "a**", "**b/c"):
        check(f"only_if_changed: the glob {bad!r} is malformed", glob_re(bad) is None)
    check("only_if_changed: `?` is exactly one character, never `/`",
          [bool(glob_re("a?b").fullmatch(p)) for p in ("axb", "ab", "axxb", "a/b")]
          == [True, False, False, False])


def test_only_if_changed_decided_once():
    """The change set is read once, before any step: a step that edits a declared file does
    not change a later step's answer, so the serial and parallel paths agree. A config
    without the key never asks git at all."""
    for jobs in (None, 2):
        with tempfile.TemporaryDirectory() as root:
            mark = _oic(root, jobs=jobs)
            write(root, ".gates.toml", _steps_cfg(
                [("edit", "echo x >> a.txt", "exclusive = true"),
                 ("gated", f"touch {mark}", 'only_if_changed = ["a.txt"]')], jobs))
            git_commit(root, "gates")
            _gx(root, root, "update-ref", "refs/remotes/origin/main", "HEAD")
            write(root, "docs.md", "again\n"); git_commit(root, "docs2")
            ran, rc, out = _ran(root, mark)
            check(f"only_if_changed: decided before the first step (jobs={jobs})",
                  not ran and rc == 0 and _OIC_SKIP in out)
    mod, calls = _load_runner(), []
    mod._changed_files = lambda root: calls.append(root)
    steps = [{"name": "a", "run": "true"}, "not a table"]
    check("only_if_changed: no step has the key -> git is never asked, the list is untouched",
          mod._mark_unchanged(steps, "/nonexistent") is steps and not calls)


def test_only_if_changed_receipt():
    """The receipt records the skip with its reason, and stays a valid passing receipt."""
    for jobs in (None, 4):
        with tempfile.TemporaryDirectory() as root:
            mark = _oic(root, jobs=jobs)
            rpath = os.path.join(root, ".git", "r.json")
            _, rc, _ = _ran(root, mark, args=("--receipt", rpath))
            r = _load_receipt(rpath)
            check(f"only_if_changed: receipt: pass, schema-valid, `gated` is a skip with its "
                  f"reason, `plain` a pass (jobs={jobs})",
                  rc == 0 and r["result"] == "pass"
                  and orchestrate_schemas.validate("gate-receipt/v1", r) == []
                  and r["steps"] == [{"name": "plain", "result": "pass"},
                                     {"name": "gated", "result": "skip",
                                      "reason": "no changes in a.txt"}])
            _, rc, _ = _ran(root, mark, args=("--receipt", rpath, "--run-unchanged"))
            check(f"only_if_changed: --run-unchanged with --receipt records a pass (jobs={jobs})",
                  _load_receipt(rpath)["steps"][1] == {"name": "gated", "result": "pass"})


def main():
    print("test-gate-runner.py")
    for fn in [
        test_form_a_pass, test_form_a_fail,
        test_form_b_order_and_pass, test_form_b_hard_fail_stops,
        test_step_lines_carry_duration,
        test_launch_failure_carries_duration,
        test_form_b_soft_fail_continues,
        test_form_b_skip_if_absent_skips, test_form_b_skip_if_absent_present_runs,
        test_form_b_skip_if_no_match_skips, test_form_b_skip_if_match_runs,
        test_mutually_exclusive, test_broken_toml,
        test_malformed_prep_pr_fails_closed,
        test_fallback_umbrella_makefile, test_fallback_umbrella_prepush_script,
        test_fallback_claude_md, test_fallback_claude_md_hard_fail,
        test_fallback_basics_python, test_fallback_basics_python_fail,
        test_fallback_terminal_fail_open, test_no_claude_gates_block_falls_through,
        test_receipt_schema_valid_on_pass, test_receipt_result_fail_still_written,
        test_receipt_steps_records_match, test_receipt_malformed_form_b_config_error,
        test_receipt_non_git_fail_open,
        test_receipt_dirty_tree_never_passes,
        test_receipt_path_in_untracked_dir_not_dirty,
        test_receipt_status_error_is_dirty,
        test_receipt_snapshot_before_run_toctou,
        test_receipt_review_round_498,
        test_receipt_unresolvable_head_removes_stale,
        test_memoize_pure_step_skipped_second_run, test_memoize_dirty_worktree_reruns,
        test_memoize_untracked_input_reruns,
        test_memoize_impure_step_never_cached, test_memoize_failing_pure_not_cached,
        test_memoize_off_by_default,
        test_parallel_serial_byte_identical, test_parallel_validation,
        test_parallel_output_contiguous, test_parallel_declaration_order,
        test_parallel_exclusive_overlaps_nothing,
        test_parallel_fail_fast_kills_groups, test_parallel_sweeps_finished_groups,
        test_parallel_child_signal_mask_clean, test_parallel_interrupt_kills_groups,
        test_parallel_receipt, test_parallel_double_interrupt_term_ignoring,
        test_parallel_soft_skip_memo, test_parallel_launch_error_and_tiebreak,
        test_parallel_launch_signal_mask, test_parallel_head_checked_once,
        test_parallel_interrupt_never_raises_in_poll,
        test_parallel_interrupt_in_last_iteration,
        test_parallel_interrupt_in_launch_window,
        test_parallel_interrupt_before_launch,
        test_parallel_interrupt_during_output,
        test_parallel_inherited_ignored_sigint,
        test_terminate_groups_ignores_popen_lock,
        test_skip_named_steps_serial_and_parallel, test_skip_absent_is_byte_identical,
        test_skip_refuses_doubt,
        test_shard_function_partitions_and_is_stable, test_shard_runs_partition_end_to_end,
        test_shard_malformed_and_refusals, test_shard_skip_interaction,
        test_shard_absent_is_byte_identical,
        test_gitdir_exported_subdirectory_575, test_git_env_agreement_575,
        test_only_if_changed_skips, test_only_if_changed_runs_on_change,
        test_only_if_changed_runs_on_doubt, test_only_if_changed_malformed,
        test_only_if_changed_decided_once, test_only_if_changed_receipt,
    ]:
        print(f"- {fn.__name__}")
        fn()
    print("- gate pool isolation")
    check("#539: the pinned GATEQ_HOME is still empty (pool off: nothing was created there)",
          os.listdir(_GATEQ_HOME) == [])
    if not os.listdir(_GATEQ_HOME):
        os.rmdir(_GATEQ_HOME)
    print()
    if FAILS:
        print(f"FAIL ({len(FAILS)} check(s) failed):")
        for f in FAILS:
            print(f"  - {f}")
        sys.exit(1)
    print("all gate-runner checks passed")


if __name__ == "__main__":
    main()
