# `.gates.toml` schema

`.gates.toml` is a declarative, language-agnostic gate definition that lives at a
repo's root. A single runner (`scripts/gate-runner.py`) reads it and runs the
gates, and the PR-lifecycle commands (`/prep-pr`, `/handle-review`,
`/review-stack`) and the optional `pre-push-hook.sh` all delegate to that one
runner instead of re-implementing gate detection in prose. One config, one
runner, one source of truth for "what the gates are" in any repo that consumes
this plugin.

`.gates.toml` is TRUSTED repo configuration, on the same footing as a `Makefile`
or a CI workflow file: its commands are run by the same person who can already
run arbitrary shell in the repo. The runner introduces no `eval` of dynamic
strings, no privilege escalation, and does NOT weaken the deterministic floor or
the advisory `# prep-pr-ok` gate (see DESIGN-deterministic-floor.md). It is not a
sandbox; it is a declarative front-end over commands the repo author wrote.

When `.gates.toml` is ABSENT, the runner falls back through a fail-open detection
chain (umbrella script, then the `## Gates` block in `CLAUDE.md`, then
language-agnostic basics, then warn-and-proceed) so a config-less repo is never
hard-blocked. That fallback is the runner's job, NOT this file's; this file
documents only the config when it is present.

---

## `[prep_pr]` section

The gates run before a push / PR-open. Exactly ONE of two mutually exclusive
forms describes them:

### Form A -- delegate (`gate`)

A single umbrella command. Use this when the repo already has one canonical gate
target (a `make gate`, a `scripts/pre-push-gate.sh`, a CI-parity wrapper) and you
want `.gates.toml` to just point at it.

- `gate` (string, required for Form A): the umbrella command. Run as one
  subprocess via the shell (trusted-repo-config semantics, like a `Makefile`
  recipe). Non-zero exit fails the gate.

`gate` and `steps` are MUTUALLY EXCLUSIVE -- a `[prep_pr]` table sets one or the
other, never both. Setting both is a config error and the runner refuses it.

### Form B -- enumerate (`steps`)

An ordered array of step tables, each its own command, run in listing order.
Use this when the repo's gates are a list of independent commands (the
cc-orchestrator shape: shellcheck, ruff, self-tests, per-harness `python3
test-*.py`) and you want per-step PASS/SKIP/FAIL reporting and per-step skip
predicates.

- `steps` (array of tables, required for Form B): the ordered step list.

Per-step keys:

| Key              | Type    | Default | Meaning |
|------------------|---------|---------|---------|
| `name`           | string  | (req.)  | Human label printed in the per-step `[PASS]` / `[SKIP]` / `[FAIL]` line. |
| `run`            | string  | (req.)  | The command, run as one subprocess via the shell (trusted-config semantics). |
| `required`       | bool    | `true`  | `true` (or omitted): a non-zero exit is a HARD failure -- the runner stops and exits non-zero. `false`: a non-zero exit is a SOFT failure -- the runner prints `[FAIL]` (warn), keeps going, and does NOT fail the overall run on this step alone. |
| `skip_if_absent` | string  | (none)  | A binary / tool name. If it is NOT found on `PATH` (`shutil.which`), the step is SKIPPED (`[SKIP] <name>: <tool> not on PATH`), not failed. For an optional linter/tool whose absence should not block. |
| `skip_if`        | string  | (none)  | A glob (evaluated recursively from the repo root). If the glob matches ZERO files, the step is SKIPPED (`[SKIP] <name>: no files match <glob>`). Absence-based: skip when there is nothing to check (e.g. skip a UI lint when `web/**` matches nothing). |
| `only_if_changed` | array of strings | (none) | Globs from the repo root. A local run skips the step (`[SKIP] <name>: no changes in <globs>`) when the branch changed none of the files they match; any doubt runs it. See "Skipping steps the branch did not touch" below. A malformed value exits 2. |
| `exclusive`      | bool    | `false` | Parallel runs only (see `jobs` below): the step starts only when no other step is in flight, and nothing else starts until it finishes. For a timing-sensitive or contention-sensitive step. A non-bool value exits 2. |
| `pure`           | bool    | `false` | Opt into pure-oracle memoization (see below). Mark `true` ONLY for a step whose result is a pure function of the COMMITTED TREE -- a static analysis / self-contained test suite over tracked files that reads nothing else. It is an explicit allowlist: a step is memoizable ONLY if it declares `pure = true`. Default (`false`/omitted) = never memoized. |

Predicate evaluation order: `skip_if_absent`, `skip_if` and `only_if_changed` are
all evaluated BEFORE the command runs. If any triggers a skip, `run` is not
executed.

### Skipping steps the branch did not touch (`only_if_changed`, #593)

```toml
[[prep_pr.steps]]
name = "test-parser"
run = "python3 test-parser.py"
only_if_changed = ["test-parser.py", "src/parser/**", ".gates.toml"]
```

List everything the step reads: the test itself, what it imports, its fixtures. A
file missing from the list is a step that wrongly skips. For a symlink, list its
target too: an edit to the target does not change the link. So use the key only
where CI runs the step anyway, by passing `--run-unchanged`.

- **What counts as changed:** commits since the merge base with the remote default
  branch (`refs/remotes/origin/HEAD`), plus staged, unstaged and untracked files. A
  deletion counts, and a rename counts under both names. Gitignored files are not
  seen. The question is asked once per run, before any step starts.
- **Any doubt runs the step**, and one `gate-runner: only_if_changed: <why>` line says
  so: no remote default branch, no single merge base, a shallow clone, a git command
  that fails, warns or takes more than 30 seconds, a git environment that points at
  another repository or index, a changed submodule, an untracked nested repository,
  nothing changed at all, or a `.gates.toml` that changed or is not tracked. A glob that
  matches no tracked file is stale, so its step runs too.
- **Globs:** `*` and `?` stay inside one path segment; a whole segment `**` is any
  number of directories (`docs/**` is every file below `docs`). Nothing else is
  special. A value that is not a non-empty array, or a glob that is empty, absolute,
  holds `[`, `]`, `\` or a control character, or has an empty, `.` or `..` segment,
  exits 2 before anything runs.
- **`--run-unchanged`** runs every such step. It combines with every other gate flag.
  CI must pass it: a CI checkout is usually shallow, which also runs everything, but
  that is luck, not a guarantee.
- **The receipt** records the step as `"result": "skip"` with a `"reason"`, and can
  still be a pass.
- A runner that predates the key ignores it and runs the step (it also ignores
  `--run-unchanged`, with a warning).

### Parallel steps (`jobs`, #501)

`[prep_pr] jobs = <int>` (default 1) or `gate-runner.py --jobs N` (the CLI wins;
`--jobs 1` forces serial) runs up to N Form B steps at once. Absent or 1 keeps
the serial path, byte-identical to a runner without this feature. Anything but a
positive integer exits 2. Form A and the fallback chain ignore it and stay
serial.

**Before enabling `jobs`, AUDIT EVERY STEP FOR SHARED STATE.** Steps that were
written to run alone can collide when run together: a shared `HOME` or config
dir, fixed temp paths, a fixed port, a lock file, or anything that writes to the
real repo or the real `~/.claude`. Fix the collision or mark the step
`exclusive = true`. That is why `jobs` is opt-in.

With `jobs` > 1:

- All steps are validated before anything launches.
- Steps launch in declaration order. A step blocked on capacity or on an
  `exclusive` barrier holds back every later step (no reordering).
- Skip predicates and memo lookups run in the runner before launch, once per
  step (a step held back at the head is not re-checked); a memo
  entry is written on PASS only.
- Each step gets `stdin` from `/dev/null`, and its stdout and stderr go, merged,
  to a per-step temp file. A finished step prints as one block (its output, then
  its usual `[PASS]`/`[FAIL]` line), strictly in declaration order: step k
  prints only after steps 0..k-1.
- The first REQUIRED failure stops new launches, sends SIGTERM to every in-flight
  step's process group, then SIGKILL after a 3s grace. Cancelled steps print a
  `[FAIL] <name> (cancelled, ...)` line, their partial output is discarded, and
  they are recorded as failures (`"cancelled": true`). Then the runner logs
  `HARD failure at <name> -- stopping.` and exits 1. A `required = false` failure
  still warns and continues. Ctrl-C (or SIGTERM or SIGHUP to the runner) kills
  every group; further INT/TERM/HUP are ignored while that cleanup runs, so a
  second Ctrl-C cannot cut it short. Steps run in their own sessions, so SIGKILL
  to the runner (which cannot be handled) would orphan every in-flight group:
  the ORPHAN WATCHDOG (below) kills them instead.
- The runner sweeps (SIGTERM, then SIGKILL) the process group of every step it
  launched on every exit path, all-pass included, so a step's stray background
  job (`sleep 30 &`) never outlives the run.
- The receipt is written only after every child has exited. `steps[]` stays in
  declaration order; a fail receipt may include steps declared after the
  failing one.

### Skipping named steps (`--skip <name>`)

`gate-runner.py --skip <name>` (repeatable; OFF by default, absent = ZERO behavior
change) skips the named Form B steps on both the serial and parallel paths, each
printing `[SKIP] <name>: --skip`. It exists so a CI workflow can run the gate's
steps through the runner while leaving a step to a dedicated CI step (this repo's
CI skips `shellcheck` and `ruff`, which it runs from a digest-pinned image). It
fails closed on doubt, exiting 2 before running anything when a name matches no
step (a stale caller after a rename), when a name is empty, when two steps share
a name (including a derived `step-<i>` that collides with an explicit name, since
one `--skip` would then match both), under Form A or the
fallback chain (nothing to skip by name), and beside `--receipt` (a receipt never
attests a subset the CALLER chose; a skip declared in `.gates.toml` is recorded in it).

### Sharding the step list (`--shard K/N`)

`gate-runner.py --shard K/N` (OFF by default; absent = ZERO behavior change) runs
only the Form B steps in shard K of N, so a CI workflow can spread one step list
over N runners (this repo's macOS leg runs `--shard 1/3`, `2/3`, `3/3`). A step
belongs to shard `1 + sha256(name) mod N`: a stable digest of the step NAME, not
Python's per-process `hash()`, so the N shards partition the list and the
assignment is identical across runs and machines. It combines with `--jobs`
(each shard runs its steps in parallel) and with `--skip`: shard membership is
computed from the FULL declared list by name alone, so adding a `--skip` never
moves another step between shards, and `--skip` is still validated against the
full list (a skipped step prints `[SKIP] <name>: --skip` in its own shard only).
It exits 2 before running anything on a malformed value (anything but `K/N`
with `1 <= K <= N`), when two steps share a name, under Form A or the fallback
chain, and beside `--receipt`. The assignment is by name, not by cost, so
shards can differ in step count and wall time.

### Pure-oracle memoization (`pure = true` + `--memoize-dir`)

`gate-runner.py --memoize-dir <dir>` (OFF by default; absent = ZERO behavior
change) memoizes the PASS of `pure = true` steps, keyed on the committed tree, so
a repeated gate run over an unchanged tree can SKIP re-running an expensive pure
oracle instead of paying for it again.

Rules (deliberately conservative -- a memo bug can only cause a re-run, never a
false pass):

- A step is memoized ONLY when `--memoize-dir` is set AND the step declares
  `pure = true` AND the committed tree resolves (`git rev-parse HEAD^{tree}`) AND
  a LIVE clean-worktree check passes (`git status --porcelain` is EMPTY -- no
  staged, unstaged, OR untracked changes).
- **Untracked files count as DIRTY** (they defeat memoization). This is a
  safety property: a `pure` step that discovers files by glob (a linter or test
  over a directory) reads untracked files as INPUTS, and untracked files are the
  normal state of in-progress work; a diff-only clean check would memo-pass while
  an untracked input that fails the step sits on disk. Because untracked files
  block memoization, **the `--memoize-dir` MUST live OUTSIDE the worktree or be
  gitignored** (`--porcelain` hides gitignored files) -- an in-repo cache dir
  would itself show as untracked and nothing would ever be memoizable.
- Cache key = `sha256(tree \0 name \0 run)`; the cache file holds the literal
  `pass`. A hit logs `[MEMO] <name>: cached pass (tree <sha7>)` and counts the
  step as passed WITHOUT running it.
- PASS ONLY is memoized. A FAILING step is never cached and always re-runs, so
  the user always sees a real failure's output.
- FAIL-OPEN everywhere: any git error, a dirty/untracked tree, a non-pure step,
  or `--memoize-dir` absent => the step runs normally with no cache read/write.

**EXCLUSIONS -- never mark these `pure = true`:** git-diff-based steps (they read
the index/worktree), `ship-gate-preflight`, and `pr-unreplied-comments` (they read
LIVE GitHub). All of these can flip at a constant HEAD, so a tree-keyed cache
would be unsound; leave them non-pure so they always re-run.

**Caveat:** memoization keys on the committed TREE only and assumes a fixed
toolchain within the memo window. A `shellcheck` / `ruff` / `python` version bump
at a constant tree is NOT detected -- clear `<dir>` (or leave the toolchain fixed)
across a memo window.

### Gate receipt (`--receipt <path>`)

`gate-runner.py --receipt <path>` (OFF by default) writes a `gate-receipt/v1`
(shape in `schemas.md`) as a BYPRODUCT of the run; a receipt problem never
changes the gate exit code.

- `result = "pass"` needs ALL of: exit code 0, a clean worktree BEFORE the first
  step and AFTER the last, and an unchanged `HEAD^{tree}` across the run (the
  receipt file and its `.tmp.<pid>` leftover are not dirt; a git error is doubt,
  so no pass). Anything else is `result = "fail"` with a `reason`, and an older
  receipt at the path is unlinked first (#481).
- When HEAD/tree cannot resolve (git missing, not a repo, no commit) no receipt
  is written AND the runner attempts to unlink any older receipt at the path, so
  a stale pass does not read as this run's verdict (#497). The unlink is
  best-effort: if it fails (for example a read-only directory) the runner WARNs
  and says so, the older receipt remains, and the gate exit code is unchanged.
- **What a pass does NOT guarantee (accepted window, #497):** the clean/unchanged
  checks are point-in-time reads at the two ends of the run. Content that existed
  only MID-run (a file edited and then reverted while the gate ran) is tested by
  the steps but never bound by the receipt, and the run still passes. Closing
  this means running the gate in an isolated export of `HEAD^{tree}`; that was
  declined because it needs a concurrent editor (outside the honest-actor threat
  model), costs a full extra checkout per run, and breaks gates that read
  untracked config or caches from the live worktree.

### Machine-wide gate pool (`weight`, #539)

OFF by default, and OFF means off: with no budget configured the runner's output
and exit codes are exactly what they were before the pool existed. Design of
record: `../design/DESIGN-gate-pool.md`.

The pool keeps several worktrees gating at once from oversubscribing the machine.
It is turned on by the USER, per machine, never by a repo and never by a tool:

```toml
# ~/.claude/gate-queue/config.toml   (root override: GATEQ_HOME)
[pool]
protocol = 1                 # REQUIRED with a budget: the pool protocol this directory speaks
budget = 10                  # cost units. Absent (or no file, or no [pool] table) = OFF
backfill_bypass_limit = 2    # optional: how often a waiting gate may be passed (default 2)
small_check_cap = 2          # optional: named commands at or below this weight go first (default 2)
wait_timeout_s = 3600        # optional: a gate gives up WAITING after this (default 3600)
job_timeout_s = 5400         # optional: one RUN is killed after this (default 5400)
```

Each of the six keys must be a positive integer when present. Any other key
inside `[pool]`, a bad value, a `budget` with no `protocol`, or a file that does
not parse exits 2 for EVERY gate: a typo must never silently disable the bound
it configures. Tables other than `[pool]` are ignored.

`orchestrate-setup.py doctor` reports the pool's problems as WARNs (it never
writes there): a root that is not your own 0700 directory, a config error, a
`[pool]` table with no `budget`, a `budget` not written as a plain `budget = N`
line, a dead ticket left by another pool protocol (delete it by hand), and, once
a budget is set, any `gate-runner.py` copy that predates the pool. Run it before
writing the budget and again after.

With a budget configured, every `gate-runner.py` run (a hand-run gate, the
pre-push hook) first takes its COST in budget units and waits until they are
free. A repo declares the cost in `.gates.toml`:

| Key      | Type | Default | Meaning |
|----------|------|---------|---------|
| `weight` | int  | (none)  | `[prep_pr] weight = N`: the machine cost units this gate occupies. A positive integer; anything else exits 2 (with the pool on or off), like `jobs`. It changes how many gates run at once, never how this one runs. |

The cost is `weight`; else, for Form B, the `jobs` the run will actually use
(`--jobs` wins); else the WHOLE budget, so a Form A gate, the fallback chain and
a Form B table that declares neither RUN ALONE. An undeclared cost is assumed
heavy; a repo opts into running beside others by declaring one number. A cost
above the budget is clamped to it. One thing runs per worktree at a time.

While it waits the runner prints `gate-runner: waiting for 4 of 10 gate slots
(2 free, 3 ahead)` (or `... waiting for this worktree (held by <kind> pid
<n>)`) once, then every 30 seconds. The receipt snapshot and the `.gates.toml`
read happen AFTER the wait, so a wait never widens what a receipt attests. The
definition is costed again at that read: if it now costs more than the run holds
(a `jobs` or `weight` raised during the wait, a branch switch), the run exits 75
with `NOT RUN - .gates.toml changed during the wait (cost 2 -> 8); run it again`
instead of running wider than its slots.

**Exit 75 means NOT RUN.** A wait that outlasts `wait_timeout_s` prints
`gate-runner: NOT RUN - no gate slot within <N>s` and exits 75: no step ran. It
is neither a pass (0) nor a failed gate (1) nor a config error (2), and with
`--receipt` any older receipt at the path is removed so nothing reads as this
run's verdict. A SIGINT while waiting exits 130 the same way; other signals take
their default action and may leave an older receipt in place. A usage error in
`--skip` or `--shard` is reported only after the slot is granted, so it can wait
and can exit 75.

**Once it runs, with the pool on.** The whole run is bounded by `job_timeout_s`,
counted from the grant: past it the runner kills every step group, prints
`gate-runner: KILLED - exceeded job_timeout_s (<N>s)`, exits 1 and (with
`--receipt`) writes a fail receipt. That is a FAILED gate (a hung step), not a
NOT RUN. A serial step (Form A, serial Form B, the fallback chain) runs in its
own process group: SIGINT, SIGTERM, SIGHUP and SIGQUIT sent to the runner are
forwarded to it, the group is swept when the step ends (a background job left in the
step's process group does not outlive it; a child that starts a session of
its own leaves the group and is not swept), and the runner then ends exactly as it does
with the pool off. Stated differences from pool-off: SIGTSTP (Ctrl-Z) stops
the runner and NOT the step, which keeps running and keeps its slots; and a
serial step gets `/dev/null` as stdin, so a step that reads its stdin reads EOF
at once instead of the terminal (a `cat` exits 0; a prompt gets an empty
answer), while one that opens `/dev/tty` or changes terminal settings is stopped
by the kernel and ended only by `job_timeout_s`. A third, measured: with the
pool on a step is a background process group, so under `stty tostop` a step that
writes to the terminal is stopped by the kernel (SIGTTOU) and holds its slots
until `job_timeout_s`. With the pool off none of this applies: no group, no
forwarding, no timeout. The commands' pool check (`pool=on` / `pool=off`) reads
`~/.claude/gate-queue/config.toml` only and does not follow `GATEQ_HOME`.

**The orphan watchdog (#539 A4).** A runner that starts step groups (the
parallel path with the pool on or off, the pooled serial path, `--pool-run`;
never the pool-off serial path) also starts one small `python3` child, the
watchdog, in a session of its own. Each step starts HELD: its shell waits for a
start byte, which the runner sends only after it has registered the step's
process group with the watchdog, so a runner that dies in between leaves no step
running. When the runner dies, SIGKILL included, the watchdog SIGKILLs every
group still registered, again each second, until all are gone, and only then
exits. With the pool on, the grant also takes a worktree claim,
`waiters/<ticket>.sweep` (a nested run takes its own,
`waiters/<holder ticket>.<pid>.<random hex>.sweep`; a claim is created
exclusively and never written over an existing file), whose lock the WATCHDOG
holds: a
SIGKILLed holder's slots free at once, but its worktree stays claimed until its
orphans are gone, and a waiter there prints `waiting for this worktree (held by
sweep pid <n>)`. A nested run likewise waits while an earlier nested run under
the same holder is done but its watchdog is still sweeping. There is no time limit: a process the kernel will not kill keeps
that one worktree claimed while it lives, and killing that pid by hand releases
it. STATED LIMITS: slots are not held through the sweep (for about a second an
orphan's load can run on top of a full budget), and a watchdog killed together
with its runner (a `kill -9` aimed at it too) claims nothing. With the pool on,
a watchdog that cannot be started or cannot take the claim makes the run NOT
RUN (exit 2, reason `pool-watchdog`), never unpooled, and a claim it cannot take
fails at once; with the pool off it is one warning and the steps run as before.
PRUNE ORDER, exactly: the runner tells the watchdog a group is gone BEFORE it
reaps the leader only on macOS with Python 3.13 or later (where `os.waitid`
exists), for a leader that was alone in its group (the pooled serial step and
the parallel leader poll). Everywhere else (older macOS Pythons, a group the
leader left a background job in, a cancelled or timed-out run, the parallel
path's lingering groups, and Linux) it reaps first, and a window of
milliseconds remains in which a SIGKILLed runner leaves a listed number that the
kernel could hand to a new group. On Linux a zombie counts as a group member,
so the watchdog also reads `/proc` and treats a group whose members are all
zombies as gone; a sweep therefore ends even under a PID 1 that never reaps (a
container with no init).

A gate started BY a pooled gate in the same worktree (the pre-push hook under a
gate step that uploads, a gate run from a step) runs under its holder's slots
instead of waiting on them, one such nested run at a time; one that would cost
more than its holder exits 75 at once. The runner sets `GATEQ_HOLDER` (and
`GATEQ_NEST`) for its steps for that purpose; a step never sets them itself.

### Named heavy commands (`[[pool.command]]`, `--pool-run`, #539)

A heavy command that is NOT the gate (a race or sanitizer run, a mutation run, a
fuzz suite, a container build) loads the machine exactly like a gate, so a repo
DECLARES each one and it is started by its name:

```toml
[[pool.command]]
name = "mutate-guard"      # [A-Za-z0-9][A-Za-z0-9_.-]{0,63}, unique in the file
run = "python3 test-orchestrate-guard.py"   # trusted config, like a step's `run`
weight = 2                 # REQUIRED positive integer: machine cost units. No default
timeout_s = 1800           # optional positive integer: kill the run after this
```

```sh
python3 <leg>/gate-runner.py --pool-run mutate-guard
```

| Key         | Type   | Default  | Meaning |
|-------------|--------|----------|---------|
| `name`      | string | required | The only thing a caller passes. It must match the pattern above and exactly ONE declaration; an unknown or duplicated name exits 2 and runs nothing. |
| `run`       | string | required | The command, run with the shell in the repo root. Trusted config, like a step's `run`. |
| `weight`    | int    | required | The cost in budget units. There is no default: a missing or invalid `weight` exits 2. At or below the machine's `small_check_cap` the command waits in the highest class (served ahead of waiting gates, within the starvation bound); above it, in the same class as a hand-run gate. The class is read from the CLAMPED cost `min(weight, budget)`, so on a machine whose `budget` is at or below `small_check_cap` every named command is in the highest class, whatever weight it declares. Nothing a caller passes changes that. |
| `timeout_s` | int    | (none)   | The run is killed after this many seconds and reported as `ran exit=124`. Absent: with the pool on the bound is the machine's `job_timeout_s`; with the pool off there is none. |

Any other key in the table exits 2 (a misspelled `timeout_s` must not silently
drop the bound). A bad declaration exits 2 for THAT invocation only: it never
affects the gate, and a bad declaration under another name does not stop this
one.

- **By name, never as argv.** `--pool-run <name>` (or `--pool-run=<name>`)
  accepts NO other argument and forwards none; a variant (another target,
  another profile) is another declared name. `--receipt`, `--skip`, `--jobs`,
  `--memoize-dir`, `--shard` and `--run-unchanged` beside it exit 2: a named command attests
  nothing about a tree and never writes or touches a receipt.
- **Pool on.** It takes a ticket like a gate: cost `min(weight, budget)`, the
  worktree claim (one thing per worktree: a check waits for that worktree's
  gate and a gate for its check), the same wait lines, the same exit 75 when no
  slot or worktree comes within `wait_timeout_s`. The declaration is read again
  after the wait and THAT one runs; one that now costs more than the run holds
  is NOT RUN (75). Started from a gate step it runs under that gate's slots
  when its weight is at or below the gate's cost, and exits 75 at once when it
  is heavier (raise the gate's `weight`).
- **Pool off.** The name is resolved and the command runs directly: no ticket,
  no wait. So "always use the name" holds on every machine, and turning the
  budget on later changes nothing a caller types.
- **How it runs.** In its own session, with `/dev/null` as stdin; SIGINT,
  SIGTERM, SIGHUP and SIGQUIT sent to the runner are forwarded to it and its
  process group is swept when it ends, so a background job left in that
  group does not outlive it. A child that starts a session of its own
  (`setsid`, a daemonizing tool) leaves the group and is NOT swept.
- **Exit code and the closing line.** The exit code is the command's own (124
  when it was killed at its bound; 128 + the signal when the run was signalled
  or the command died of one). The pool's own outcomes are 75 and 2, and a
  command may itself exit 75 or 2, so the run ENDS with one stderr line that
  says which: `POOL-RUN: <name> ran exit=<n>` or `POOL-RUN: <name> NOT RUN
  reason=<slug>` (`usage`, `bad-name`, `unknown-name`, `duplicate-name`,
  `bad-command`, `config`, `pool-config`, `wait-timeout`,
  `nested-over-holder`, `changed-during-wait`, `interrupted`,
  `launch-failed`, and the pool's own `pool-*` errors). An invalid name is
  printed as `<invalid>`.
- **No `POOL-RUN:` line is never a result**, whatever the exit code: never a
  pass and never "ran". It has two causes. A `gate-runner.py` that predates the
  flag warns `unrecognized argument '--pool-run'`, ignores it and the name, and
  runs the repo's FULL GATE: that warning is the one case a caller reports as
  NOT RUN. Otherwise the runner was killed before it could print the line, and
  the command may STILL BE RUNNING (the orphan watchdog kills its group about a
  second after the runner dies, later only for a process the kernel will not kill):
  report the outcome as UNKNOWN, and check for the command's live processes
  before any retry, since a blind retry can run it twice in one worktree. A
  caller checks its leg first (`grep -q -- '--pool-run' <the literal leg
  path>`, beside the usual `[ -f ]` test), skips a leg that fails like a
  missing file, and reports NOT RUN with no capable leg.

LIMIT: this bounds what is started by name. A heavy command typed raw is
neither budgeted nor excluded from its worktree, and nothing detects it; the
charters carry the rule.

Repo root discovery (#575): the runner finds the root with `git rev-parse
--show-toplevel`, ignoring git's repository-local variables (the names `git
rev-parse --local-env-vars` prints; every `GIT_*` if that fails), so an exported
`GIT_DIR` (a git hook, a wrapper) cannot make a subdirectory the root. An
exported `GIT_WORK_TREE` means the caller named the tree, so the inherited
environment is tried first. The working directory is the last fallback. The
runner's own git queries (receipt, memo, clean-tree checks) use the caller's
environment, the same as the gate steps. Before a receipt is written as a pass,
or a memo entry is read or written, the runner compares the caller's git view of
the root (work tree, git dir, index path) with its view after removing those
repository-local variables: if they differ, or the caller's view cannot be read,
the receipt is `result=fail` with a `reason` starting `git-env-mismatch:` (an
older receipt is removed), and no memo is used for that run. When the view
without the variables finds no repository at all (a bare repo plus
`GIT_WORK_TREE`), there is nothing to compare and the check passes. The gate's
exit code is not changed by this check. Limits: config passed through the
environment (`GIT_CONFIG_PARAMETERS`, `GIT_CONFIG_COUNT`, which `git -c` exports
into hooks) is removed for root discovery and for the comparison view, but it does
not change the work tree, git dir or index path, so the comparison cannot see it.
The clean check and the steps both keep it, so an exclude rule set that way hides
a file from the clean check the same way a `.gitignore` entry does. A bare repo
whose `GIT_WORK_TREE` lies inside another repository fails with
`git-env-mismatch` (fail closed, no false pass). A relative `GIT_DIR` exported
from a subdirectory does not resolve at the root, so steps that use git fail
there.

---

## `[merge_pr]` section

Optional. Tunes merge-time behavior for the lifecycle commands.

- `coverage_advisory` (bool, default `true`): when `false`, the consuming
  command treats patch coverage as ADVISORY / N/A rather than a blocking gate
  -- the explicit config equivalent of "this repo has no coverage service"
  (the coverage `status:none` self-skip). When `true` or omitted, normal
  patch-coverage gating applies if a coverage service is detected.

---

## `[steer]` section

Optional. Read ONLY by the advisory steering hook (`orchestrate-steer.sh`),
never by `gate-runner.py`; it cannot change a gate's verdict.

- `expensive_profile_env` (array of strings, or one string; default none): the
  env var name(s) that select this repo's EXPENSIVE gate profile (a race / full
  / integration run). When declared, steer rule 7 (#343) nudges on a command
  that sets one of them to a value other than empty or `0` (bare, or as the
  whole quoted word: `VAR="0"` and `VAR=''` are off) (`VAR=1 cmd`,
  `env VAR=1 cmd`, or an earlier `export VAR=1`) together with a recognized
  gate or upload at command position: `gate-runner.py`, `pre-push-hook.sh`,
  `safe-push.sh`, `git push`. The nudge points at the repo's fast compile/vet
  step first; an upload at a HEAD whose `/prep-pr` receipt already passed is
  named as a double spend (the pre-push hook would re-run the same gate).
  Undeclared (the default) means the rule is silent. Names that are not shell
  identifiers are ignored. Read from the `.gates.toml` at the nearest ancestor
  holding `.git`, on each matching command (nothing is cached). Reading it
  needs python3 >= 3.11 (`tomllib`, the same floor as `gate-runner.py`);
  without it the rule is silent.

```toml
[steer]
expensive_profile_env = ["SW_GATE_FULL"]
```

---

## Example -- Form A (delegate; stillwater-style)

```toml
# A repo with one canonical umbrella gate target.
[prep_pr]
# Single command; non-zero exit fails the gate. Mutually exclusive with `steps`.
gate = "make gate"

[merge_pr]
# Patch coverage IS enforced for this repo (a coverage service is active).
coverage_advisory = true
```

## Example -- Form B (enumerate; cc-orchestrator-style)

```toml
# A repo whose gates are an ordered list of independent commands.
[prep_pr]
# `steps` is mutually exclusive with `gate`. Run in listing order; the runner
# stops at the first HARD failure (a `required` step that exits non-zero).

  [[prep_pr.steps]]
  name = "shellcheck"
  run = "shellcheck scripts/foo.sh scripts/bar.sh"
  # `skip_if_absent`: if shellcheck is not installed locally, SKIP (do not fail)
  # rather than block a contributor who has not installed the optional linter.
  skip_if_absent = "shellcheck"

  [[prep_pr.steps]]
  name = "ruff"
  run = "ruff check --select F,E741 scripts/*.py test-*.py"
  skip_if_absent = "ruff"

  [[prep_pr.steps]]
  name = "guard-self-test"
  run = "./scripts/orchestrate-guard.sh --self-test"

  [[prep_pr.steps]]
  name = "harness-foo"
  run = "python3 test-foo.py"

  [[prep_pr.steps]]
  name = "ui-lint"
  run = "npm run lint:ui"
  # `skip_if`: only run when the UI surface exists; SKIP when web/** is empty.
  skip_if = "web/**"
  # `required = false`: a soft, advisory check -- a non-zero exit warns but does
  # not fail the overall gate.
  required = false

  [[prep_pr.steps]]
  name = "base-freshness"
  # OPT-IN (#282), ADVISORY: is this branch still current with its base? The base is
  # ALWAYS explicit -- base-freshness.sh never infers or hard-codes `main`, so each
  # repo (and each backport lane) names its OWN base here. The `<BASE>` below is a
  # PLACEHOLDER: you MUST substitute it with this repo/lane's own base branch before
  # use -- copying it verbatim checks a ref named "<BASE>" and reports unknown. Copy
  # this step only if you want the pre-push warning; it is deliberately NOT a default step.
  run = "bash scripts/base-freshness.sh <BASE>"
  # `required = false` is LOAD-BEARING: base-freshness exits 1 on a definitively-BEHIND
  # branch, and being behind base must WARN, never hard-fail the gate (the routing is the
  # lead's -- see SKILL.md BEHIND-BASE ROUTING). fresh AND unknown both exit 0.
  required = false
  # `skip_if`: nothing to check when the script is not installed in this repo.
  skip_if = "scripts/base-freshness.sh"

[merge_pr]
# This repo has no coverage service; patch coverage is advisory / N/A.
coverage_advisory = false
```
