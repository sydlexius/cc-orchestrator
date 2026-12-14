---
description: "Run all pre-push checks then squash and push -- the full pre-PR gate"
argument-hint: "[optional: short description of what this PR does]"
allowed-tools: ["Bash", "Glob", "Grep", "Read", "Agent", "Task", "Skill", "mcp__gortex__explore", "mcp__gortex__search", "mcp__gortex__read", "mcp__gortex__relations", "mcp__gortex__trace", "mcp__gortex__analyze", "mcp__gortex__recall", "mcp__gortex__capabilities", "mcp__gortex__workspace", "mcp__gortex__change"]
---

# PR Preparation Gate

CODE INSPECTION (#585): for indexed source prefer the read-only Gortex graph tools (`mcp__gortex__explore`/`search`/`read`/`relations`/`trace`/`change`) over Read/Grep/Glob; fall back to native tools if Gortex is unavailable and say so. When working in a worktree, pass `view:{kind:"worktree",path:"<absolute worktree path>"}` and, beside it (not inside it), `require_exact:true` on every Gortex call that accepts `view` (the session follows the directory it was spawned in); for claims about callers, implementers, impact, or tests also pass `require_fresh:true` (top level), and if it is refused or the result is not marked fresh, confirm the claim with native reads and searches. If a call is refused, use native tools on that worktree (absolute paths or `git -C <absolute worktree path>`). Never start, track, or reconfigure the Gortex daemon.

Run every pre-push check in order. Gate on failures. Squash and push only when clean.

**Optional context:** "$ARGUMENTS"

**Helper exec paths (#433/#434).** Every block below that runs a bundled helper names it by a
LITERAL path, never through a variable (`bash "$X"`, `bash "$HOME/..."`): a PreToolUse safety
hook denies an interpreter whose script path it cannot read statically. The block first picks a
leg with `[ -f ]` tests only, in this order - repo-local `scripts/<helper>` (ONLY inside
cc-orchestrator itself, see below), then the plugin copy `'${CLAUDE_PLUGIN_ROOT}/scripts/<helper>'`,
then the deployed `~/.claude/scripts/<helper>` (only for helpers `orchestrate-setup.py configure`
deploys) - and then runs the ONE matching `[ "$leg" = ... ] && { ...; }` line.

The repo leg is `[ -f scripts/<helper> ] && jq -e '.name == "orchestrate"' .claude-plugin/plugin.json >/dev/null 2>&1`.
STRUCTURAL, never a line match: a `grep` for the `"name": "orchestrate"` TEXT also fires on a NESTED
`name` field anywhere in a consumer's manifest (reproduced on a manifest whose own name was
`victim-repo`), which hands that consumer's `scripts/<x>` the gate this predicate exists to protect.
`jq -e` tests the TOP-LEVEL key and exits non-zero on a missing key, a wrong value, an unreadable
file, invalid JSON, or a missing `jq` - every one of which correctly selects a NON-repo leg:
it is taken ONLY when the working repo IS cc-orchestrator (dogfooding the working-tree copy). In
any other repo a same-named `scripts/<helper>` is that CONSUMER's own script, and it must never
substitute for a gate: a consumer's older `scripts/safe-push.sh` with no freshness refusal pushed
a BEHIND branch that the plugin copy refuses (#433 review, reproduced).

Claude Code substitutes only the exact token `${CLAUDE_PLUGIN_ROOT}`, and only when the command
loads as `/orchestrate:*`; loaded through an unnamespaced `~/.claude/commands/<name>.md` symlink
the token stays literal. The plugin path is SINGLE-QUOTED so that unsubstituted it is a literal
string the `[ -f ]` test simply fails - and so the safety hook reads it as a static path. What the
hook denies is the DOUBLE-quoted token (`bash "${CLAUDE_PLUGIN_ROOT}/..."`, an expansion it cannot
verify) or an exec on the SAME line as `then`/`elif`; a single-quoted exec on its own line inside
an `if` body is allowed (measured on cc-safety-net 2.3.4/2.4.1/2.4.3). The one-line
`[ "$leg" = ... ] && { ...; }` shape is kept because it works and reads uniformly, not because the
`if`-body form is impossible. Rule: single-quote the token; never put the exec on the same line
as `then`/`elif`. Data arguments may stay variables.

Known limit: a plugin install path that itself contains a single quote breaks the single-quoted
`[ -f ]` test and exec (the substituted text closes the quote). Claude Code's plugin cache paths
do not contain one; if yours does, run the helper from the deployed `~/.claude/scripts/` copy.

**Hook-denied gate command.** A PreToolUse hook DENYING a step's own command is neither "unknown"
nor "passed": the gate DID NOT RUN. Never retry it through an evasion variant (`sh -c`, `eval`, a
bare `"$X"` as the command word) - the hook's own message says not to brute-force variants, and a
variant that slips past it runs a gate nobody can read. Report `<step>: NOT RUN (denied by hook:
<reason>)`. For a BLOCKING gate (Step 1c base freshness, Step 2b patch coverage, Step 7 push) STOP
until the command is fixed or the human runs it; for an ADVISORY step (Step 8b prose-lint) report
it skipped and continue. Other commands with gate steps point here.

A CC Safety Net (`cc-safety-net`) denial of a plugin helper's OWN command (for example rule
`git.ssh-env` on a `GIT_SSH_COMMAND` override a helper set) is a PLUGIN DEFECT, not a gap in the
user's configuration: report it (file an issue naming the rule and the helper line) rather than
asking the user to loosen their hook (#568). Helpers must not set `GIT_SSH_COMMAND`, `GIT_SSH`,
`GIT_SSH_VARIANT` or `core.sshCommand`; `test-no-ssh-override.py` enforces it.

**Machine gate pool (#539).** A machine may cap how many gates run at once: the user writes a
`budget` into `~/.claude/gate-queue/config.toml`. `gate-runner.py` then WAITS for its share
before it runs anything (up to `wait_timeout_s`, 3600 by default, far past the Bash tool's
10-minute ceiling), and a wait that gives up exits **75, which means NOT RUN**. With no such
file, or no `budget` line in it, nothing in this section applies and every block behaves as it
always has. Before ANY block that runs the gate, or that pushes in a repo with a pre-push hook
installed (the hook runs the same gate), run this read-only check:

```bash
grep -Eq '^[[:blank:]]*budget[[:blank:]]*=' ~/.claude/gate-queue/config.toml 2>/dev/null && echo pool=on || echo pool=off
```

(The same anchored `budget =` line match `orchestrate-setup.py doctor` compares with its TOML
parse; a false `pool=on` only costs a background run.) Then:

- `pool=off`: run the block as written.
- `pool=on`: run the SAME block with `run_in_background: true` and wait for its completion
  notice. Read `gate_rc=` (or `push_rc=`) from the block's OWN output; the notice's exit status
  is the wrapper's, not the gate's.
- `gate_rc=75` is `gate: NOT RUN`; the runner's own line above it says why (no slot or a busy
  worktree for the whole wait, a `.gates.toml` that changed during the wait, or a nested run
  heavier than its holder). It is NEVER "fix the failing gate" and NEVER a pass: nothing ran,
  so there is nothing to fix. Re-run the block ONCE; a second 75 is reported to the
  maintainer, and you stop. Never loop on it.
- `gate_rc=130` is NOT RUN only when the output carries the runner's line
  `gate-runner: NOT RUN - interrupted while waiting for a gate slot`. Without that line the gate may have
  started and been interrupted mid-step: never infer NOT RUN from a missing step line.
- A failed push whose output carries the hook's `gate-runner: NOT RUN` line means the hook's
  gate did not run: never fix, never bypass the hook. Re-run the block ONCE, and ONLY when that line is one of the three that exit 75 (`no gate slot within`, `.gates.toml changed during the wait`, or `reason=nested-over-holder`). Any other `gate-runner: NOT RUN` line (`interrupted while waiting`, exit 130; `pool error`, a config error or a missing `gate_pool.py`, exit 2) is reported as it is and NOT retried.
- `gate-runner: KILLED - exceeded job_timeout_s` (exit 1) is different: the gate RAN and was
  ended. Treat it as a failed gate (a hung step), not as NOT RUN.

Every other command and charter that runs the gate points here.

---

## Step 1 -- Orient

```bash
if git rev-parse --verify -q origin/main >/dev/null 2>&1; then base_ref=origin/main; else base_ref=main; fi
base=$(git merge-base "$base_ref" HEAD)
git branch --show-current
git log "$base_ref"..HEAD --oneline
git diff "$base"..HEAD --stat
```

Report:
- Current branch name
- Number of commits ahead of main
- Files changed (summary)

If on `main`, stop immediately: "You are on main. Create a feature branch first."

---

## Step 1b -- Hand-written PR size gate

Generated and lock files (`*.sum`, `*.lock`, `*.snap`, compiled caches)
inflate `git diff --stat` and disguise PR risk. The relevant signal is
**hand-written LOC** -- what reviewers actually have to read, and what
correlates with CR round count (see `feedback_pr_size_handwritten_loc.md`).

The exclude list below is generic; add the target repo's own generated-file
globs as detected (e.g. `*_templ.go` for a templ repo, `*.pb.go` for a
protobuf repo). All such examples are illustrative of what detection would
find -- do not assume any specific stack.

Compute hand-written diff size:

```bash
if git rev-parse --verify -q origin/main >/dev/null 2>&1; then base_ref=origin/main; else base_ref=main; fi
base=$(git merge-base "$base_ref" HEAD)
git diff --stat "$base"..HEAD -- ':!*.sum' ':!*.lock' ':!*.snap' \
  ':!*.pyc' ':!__pycache__/*'
```

Capture totals (additions + deletions) and file count from the
`N files changed, A insertions(+), D deletions(-)` summary line.

**Thresholds:**
- >800 hand-written LOC (additions + deletions), OR
- >10 hand-written files

If either is exceeded, **stop** and say:

> "This PR has `<N>` hand-written LOC across `<F>` files, exceeding the
> sustainable-PR-size threshold (800 LOC / 10 files). Large PRs
> correlate with multi-round CR churn (a single oversized PR routinely
> costs several extra review rounds).
>
> Options:
> 1. **Split into multiple PRs by issue/concern (preferred).** Open
>    follow-up issues for the unbundled work, scope this PR to one
>    concern, drop the rest from the branch.
> 2. **Dependent stack (fallback only).** Only if the split cannot be
>    clean (a later slice cannot compile or test without an earlier one):
>    run this gate on EACH branch, then the LEAD creates the stack with
>    `/orchestrate:stack-prs` (which runs `gh stack link`), and each PR
>    body says why a clean split was impossible. link bypasses safe-push
>    (no receipt, freshness or one-branch check), so the lead authorizes
>    that risk and the command re-checks the stack immediately before
>    link: the bottom slice's freshness against the trunk, ancestry for
>    each upper slice, and a receipt for each worktree slice (PR slices
>    get a WARN). Stacks are tolerated, not preferred; see the SKILL.md
>    "STACKED PRS ARE TOLERATED, NOT PREFERRED" bullet.
> 3. **Override and proceed** (only if the size is truly cohesive, e.g.
>    a single protocol implementation that can't be partitioned without
>    breaking atomicity). Provide a rationale; it will be captured in
>    the PR body's Summary section.
>
> How do you want to proceed? (split / stack / override <rationale>)"

Wait for the answer.
- If "split": stop. Do not run further gates. Help the user split if
  asked, but the default is to let them drive.
- If "stack": stop; the dependent slices are cut first, then `/prep-pr`
  runs on each branch (this gate re-runs per slice), and the lead agrees
  the stack and runs `/orchestrate:stack-prs` itself, which re-checks the
  bottom slice's freshness against the trunk, ancestry for each upper
  slice, and a receipt for each worktree slice (PR slices get a WARN)
  before `gh stack link` (never through this command's push).
- If "override <rationale>": record the rationale verbatim, include it
  as a line in the Step 8b Summary section ("Size override: <rationale>"),
  and continue to Step 2.

If both thresholds are within bounds: print the hand-written totals
("N LOC across F files — within threshold") and continue.

---

## Step 1c -- Base freshness

A branch behind its base passes every gate and opens `BEHIND` -- 36 green checks and a
stale branch are otherwise indistinguishable (#329). `scripts/base-freshness.sh` (#282)
already answers this; the gap was that nothing on the PR-open path asked it.

Checked HERE, before the gate run, because behind-ness is independent of the gates and of
the squash: catching it early avoids spending a full gate run on a branch that must
refresh first.

**Resolve the base -- never assume `main`.** A backport or release-base branch measured
against `main` yields a false BEHIND:

```bash
# 1. An existing PR's own base wins (also correct on a re-run against a non-main base).
base_name=$(gh pr view --json baseRefName --jq .baseRefName 2>/dev/null || true)
# 2. Else the recorded default branch (git-only, then gh).
if [ -z "$base_name" ]; then
  base_name=$(git symbolic-ref --quiet --short refs/remotes/origin/HEAD 2>/dev/null || true)
  base_name="${base_name#origin/}"
fi
if [ -z "$base_name" ]; then
  base_name=$(gh repo view --json defaultBranchRef --jq .defaultBranchRef.name 2>/dev/null || true)
fi

# Every path must END with a printed fresh_rc AND propagate it: each fenced block runs in its
# OWN shell, so a variable set here does not survive into the interpretation below - an
# unprinted value is invisible to the step that reads it. The two degraded paths DIFFER:
# - an UNRESOLVABLE BASE is a best-effort degradation of the check itself -> "unknown", 0
#   (non-blocking, the #329/#330 contract: never block on "cannot determine").
# - a MISSING HELPER on every leg means the gate DID NOT RUN -> "NOT RUN", fresh_rc=3, a STOP
#   (same disposition as a hook-denied block). It must never read as 0, and never as the
#   helper's own 1 (behind) or 2 (malformed invocation) either.
# Literal helper path in every leg - see "Helper exec paths" at the top of this file.
if [ -z "$base_name" ]; then leg=nobase
elif [ -f scripts/base-freshness.sh ] && jq -e '.name == "orchestrate"' .claude-plugin/plugin.json >/dev/null 2>&1; then leg=repo
elif [ -f '${CLAUDE_PLUGIN_ROOT}/scripts/base-freshness.sh' ]; then leg=plugin
elif [ -f ~/.claude/scripts/base-freshness.sh ]; then leg=stable
else leg=none; fi
fresh_rc=0
[ "$leg" = repo ]   && { bash scripts/base-freshness.sh "$base_name" HEAD; fresh_rc=$?; }
[ "$leg" = plugin ] && { bash '${CLAUDE_PLUGIN_ROOT}/scripts/base-freshness.sh' "$base_name" HEAD; fresh_rc=$?; }
[ "$leg" = stable ] && { bash ~/.claude/scripts/base-freshness.sh "$base_name" HEAD; fresh_rc=$?; }
[ "$leg" = nobase ] && echo "freshness: unknown -- no base could be resolved; skipping the check."
[ "$leg" = none ]   && { echo "freshness: NOT RUN -- base-freshness.sh not found on any leg (repo/plugin/deployed)"; fresh_rc=3; }
echo "fresh_rc=$fresh_rc leg=$leg"
(exit "$fresh_rc")
```

A PreToolUse hook DENYING this block is not `fresh_rc=0`: the check did not run. See
**Hook-denied gate command** at the top of this file.

**Interpret `fresh_rc`:**

- `0` -- fresh, or undeterminable (unreachable origin, shallow clone, unresolvable ref, or
  no base could be resolved at all: `leg=nobase`). Print the `freshness:` line and continue.
  **Never block on unknown** -- the helper returns 0 for both precisely so best-effort
  degradation cannot wedge a push.
- `2` -- malformed invocation. Warn and continue; a tooling fault is not the branch's fault.
- `3` -- **NOT RUN: the helper was not found on any leg** (`leg=none`). This is set by the
  block above, never by the helper (whose own contract is 0/1/2). The gate did not run, so
  **STOP** -- same disposition as a hook-denied block (see **Hook-denied gate command** at the
  top of this file). Tell the user to reinstall/update the plugin or re-run
  `orchestrate-setup.py configure --apply`; never treat a missing gate as "fresh".
- `1` -- **definitively BEHIND.** What happens next depends on whether the PR has been
  reviewed, because refreshing is not always the safe move:

```bash
# Has anyone reviewed it yet? Mirrors the safety hinge in open-pr-staleness-sweep.sh:
# review ACTIVITY, never `reviewDecision` (which is null on a PR carrying bot findings
# and cited fix SHAs -- exactly the PR that must not be disturbed).
gh pr view --json reviews,comments \
  --jq '[(.reviews|length), (.comments|length)] | @tsv' 2>/dev/null || true
```

- **No PR yet, or a PR with zero reviews and zero comments** -> **STOP.** Refreshing is
  free here, so say:
  > "This branch is `<N>` commits behind `<base>`. Refresh before pushing -- a PR opened
  > BEHIND has to be refreshed later anyway, when it is more expensive.
  > `git merge origin/<base>` here, or `gh pr update-branch <n>` on an open PR.
  > (refresh / override `<rationale>`)"

  On "override", record the rationale verbatim and carry it into the Step 8b PR-body
  Summary as `Base-freshness override: <rationale>`, the same way the Step 1b size
  override is threaded through.

- **The PR has review activity** (any review, thread, or comment), **or the counts are
  unreadable** -> **WARN and continue.** Do not stop, and do not refresh mid-review: a
  HEAD-moving commit dismisses a bot's prior approval and disturbs the incremental-review
  delta. Say which, and when to act:
  > "Behind `<base>` by `<N>`, but this PR has already been reviewed. NOT refreshing now
  > -- that would dismiss the existing review. Refresh after the fix round lands and its
  > replies are posted, immediately before merge."

  An unreadable count takes this same branch deliberately: fail toward surfacing rather
  than toward acting, matching the sweep's own indeterminate handling.

**Never `--rebase`, on any path.** It rewrites every commit SHA, orphaning the fix SHAs
cited in review replies and emptying the bot's incremental-review delta. The additive
`gh pr update-branch` (default merge-commit mode) is the only sanctioned refresh for an
open PR.

---

## Step 2 -- Tests and gates (delegate to gate-runner)

This command ships in a plugin installed into arbitrary repos, so it must run
the **target repo's own gates** rather than hardcode any one stack. Gate
detection is no longer re-implemented in this prose: it is owned by the bundled
`gate-runner.py`, which reads `.gates.toml` when present and otherwise falls
back through a fail-open detection chain (umbrella script -> the `## Gates`
block in `CLAUDE.md` -> language-agnostic basics -> warn-and-proceed). Delegate
to it:

```bash
# Literal helper path in every leg - see "Helper exec paths" at the top of this file:
# the repo-local copy ONLY inside cc-orchestrator itself (a consumer's own
# scripts/gate-runner.py must never substitute for the gate), else the plugin copy,
# else the deployed copy at the stable path. No runner on any leg = the gate DID NOT
# RUN: `gate: NOT RUN`, gate_rc=2, a FAILED gate (fail closed, never a pass).
# The runner finds the repo root itself and reads
# .gates.toml or falls back; it exits non-zero on the first required-gate
# failure, 0 when everything passed/skipped/fell open.
#
# --receipt writes a schema-validated `gate-receipt/v1` as a BYPRODUCT of the real
# gate run (it never changes the gate's verdict or exit code; a receipt failure
# only WARNs). The receipt records the commit and tree the run STARTED on, and
# a pass requires that same `HEAD^{tree}`, clean, at both ends of the run (a
# tree check, not a commit check; see the accepted mid-run window, #497), which
# is what lets a later consumer verify a gate-pass instead of trusting a
# claim -- see "What the receipt is for" below.
# NOTE: `$(git rev-parse --git-dir)`, never a literal `.git/`. In a WORKTREE `.git`
# is a FILE (it points at .git/worktrees/<name>), so a literal path is unwritable
# there -- and worktrees are the normal case for this workflow. --git-dir resolves
# correctly in both, and is per-worktree, so receipts never leak between them.
RECEIPT_PATH="$(git rev-parse --git-dir)/prep-pr-receipt.json"
if [ -f scripts/gate-runner.py ] && jq -e '.name == "orchestrate"' .claude-plugin/plugin.json >/dev/null 2>&1; then leg=repo
elif [ -f '${CLAUDE_PLUGIN_ROOT}/scripts/gate-runner.py' ]; then leg=plugin
elif [ -f ~/.claude/scripts/gate-runner.py ]; then leg=stable
else leg=none; fi
gate_rc=2
[ "$leg" = repo ]   && { python3 scripts/gate-runner.py --receipt "$RECEIPT_PATH"; gate_rc=$?; }
[ "$leg" = plugin ] && { python3 '${CLAUDE_PLUGIN_ROOT}/scripts/gate-runner.py' --receipt "$RECEIPT_PATH"; gate_rc=$?; }
[ "$leg" = stable ] && { python3 ~/.claude/scripts/gate-runner.py --receipt "$RECEIPT_PATH"; gate_rc=$?; }
[ "$leg" = none ]   && echo "gate: NOT RUN (gate-runner.py not found on any leg: repo/plugin/deployed)" >&2
[ "$gate_rc" = 75 ] && echo "gate: NOT RUN (gate_rc=75; the runner's own line above says why) - re-run this block ONCE, then stop and report; never \"fix\" it" >&2
echo "gate_rc=$gate_rc leg=$leg"
(exit "$gate_rc")
```

**Machine gate pool.** Run the pool check from "Machine gate pool" at the top of this file
first; on `pool=on` this block runs in the background and `gate_rc` is read from its output.

**What the receipt is for.** `.git/prep-pr-receipt.json` records
`{commit_sha, tree_sha, result, steps[], producer}` for this run. It lives under
`.git/` deliberately: never committed, never in the diff, and naturally per-worktree.
It costs one flag and changes nothing about the gate itself -- a consumer that
ignores it sees identical behavior.

Its point is that a gate-pass becomes **verifiable rather than assertable**. A
consumer checks `commit_sha` against the PR's current head, so a receipt from before
a later push is detectably stale rather than silently trusted. `elmer-enqueue.sh` is
the first such consumer (it refuses to queue an unattended review request without a
passing receipt matching HEAD); the mechanism is general, and this is the same
"verify, do not classify" shape as #337's branch delete.

`gate-runner.py` reads `.gates.toml` (`[prep_pr]` with either a `gate`
delegate or an ordered `steps` list; see
`skills/orchestrate/templates/gates.toml.md` for the schema). When there is no
`.gates.toml`, it falls back automatically -- so a repo with a `## Gates` block,
a `make gate` target, a `scripts/pre-push-gate.sh`, or just a manifest still
gets the right gates run, and a config-less repo is warned but never hard-
blocked. It prints a per-step `[PASS]` / `[SKIP]` / `[FAIL]` line.

*Illustrative -- what runs in cc-orchestrator (this repo):* its `.gates.toml`
enumerates `shellcheck` on the shell scripts, `ruff check --select F,E741` on
the `.py` files, the guard and steer `--self-test`s, and the `python3
test-*.py` harnesses. Another target repo declares a different set (or relies on
the fallback chain).

If `gate_rc` is 75: the gate did NOT RUN (machine gate pool; the runner's own line above
says why). Do not fix anything and do not continue. Re-run the block ONCE; on a second 75,
stop and report `gate: NOT RUN (gate_rc=75)` to the maintainer, never loop. Exit 130 is NOT RUN
only when the output carries `gate-runner: NOT RUN - interrupted while waiting for a gate slot`;
without that line the gate may have started and been interrupted, so never infer NOT RUN
from a missing step line.

If `gate_rc` is any other non-zero value: print the runner's failure output, stop, and say:
"Fix the failing gate before proceeding. Do not push broken code." A `gate: NOT RUN`
line with `leg=none` (NO RUNNER FOUND on any leg, `gate_rc=2`) is the same STOP - in that
case, and only that one, a gate that did not run is a failed gate - and the fix is to
reinstall/update the plugin or re-run `orchestrate-setup.py configure --apply`. That is not
the pool's 75 above, which is never a failed gate.

If `gate_rc` is 0: note it and continue to Step 2b.

**If a gate run produces a coverage profile** (e.g. a `go test
-coverprofile=<file>` step in the repo's `.gates.toml`), capture that profile
path so Step 2b can reuse it. Repos with no coverage tooling produce no
profile, and Step 2b self-skips accordingly.

---

## Step 2b -- Patch coverage gate (Codecov parity)

This step is a **gate** when a coverage service is active on the repo, and a
**self-skip no-op** when none is. Detect the coverage service first:

```bash
# A coverage service is present if EITHER signal exists:
#   - a codecov.yml (or .codecov.yml) at the repo root, OR
#   - a codecov/* commit-status context on the PR head
#     (e.g. `gh pr checks` lists a "codecov/patch" or "codecov/project" context)
if [ -f codecov.yml ] || [ -f .codecov.yml ]; then
  echo "codecov.yml present -- run the patch-coverage gate below."
else
  echo "No codecov.yml -- the patch-coverage gate self-skips (no coverage service)."
fi
```

When no coverage service is detected (no `codecov.yml` and no `codecov/*`
status context), SKIP this step entirely and continue to Step 3 -- treat patch
coverage as **N/A**, not a failure (the coverage `status:none` self-skip). The
repo's `.gates.toml` can make this explicit with `[merge_pr]`
`coverage_advisory = false`: when that is set (or the runner / `pr-unreplied-comments.sh
--coverage-only` reports `{"status":"none"}`), report Coverage as N/A and
continue rather than gating.

When a coverage service IS active: Codecov's patch-coverage check measures the
percentage of *changed lines* that are exercised by tests, and PRs that fall
below the project's threshold get flagged. The earlier "0%-function" check
silently passed PRs whose changed lines were partially covered (e.g. a function
that's 10% line-covered shows up as non-zero per-function and slips through).
Replicate Codecov's line-level patch projection locally so failures surface
before the first push, not after CI runs.

The implementation lives in `${CLAUDE_PLUGIN_ROOT}/scripts/patch-coverage.sh`. It mirrors
Codecov's projection of coverage blocks onto the diff's added lines, using the
all-hit rule (a line counts as covered only if every block touching it was hit;
mixed-hit lines count as missed, matching Codecov's partial accounting).

It is an **estimate with a two-sided error bar, NOT a bound** (#336). Measured
against real Codecov numbers across an 8-PR corpus (table on issue #336), the
divergence runs **-3.24 to +6.60 percentage points**: it read high on 4 of the 8
and low on 1. **A local pass can still fail `codecov/patch`, and a local fail can
still pass.** (An earlier version of this section promised the opposite -- "if the
local check passes, Codecov passes too" -- which the corpus measured as false.)

The two tools disagree about which lines are EXECUTABLE, not about which are hit:
Go's block profile marks every line inside a coverage block executable while
Codecov excludes some outright, so the denominators differ by 20-100% on the same
patch. The direction depends on whether the extra lines Go counts happen to be
covered, so the error is not a fixed offset and no constant margin corrects it.

Gate on the local number to catch a REAL gap, which it does well. Do not treat a
narrow pass or miss as predictive, and don't pile on tests to push it past the
threshold -- `codecov/patch` on the PR is the authority.

**Run the gate** against the profile produced in Step 2. `patch-coverage.sh`
resolves both the threshold and the file excludes from the repo's own
`codecov.yml` (the patch `target` and the `ignore:` list), so the local
benchmark matches exactly what Codecov enforces -- no threshold parsing or
hard-coded excludes needed here:

```bash
# Literal helper path in every leg - see "Helper exec paths" at the top of this file.
if [ -f scripts/patch-coverage.sh ] && jq -e '.name == "orchestrate"' .claude-plugin/plugin.json >/dev/null 2>&1; then leg=repo
elif [ -f '${CLAUDE_PLUGIN_ROOT}/scripts/patch-coverage.sh' ]; then leg=plugin
elif [ -f ~/.claude/scripts/patch-coverage.sh ]; then leg=stable
else leg=none; fi
export COVER_OUT="${COVER_PROFILE:-/tmp/patch-cover.out}"
gate_status=2
[ "$leg" = repo ]   && { bash scripts/patch-coverage.sh; gate_status=$?; }
[ "$leg" = plugin ] && { bash '${CLAUDE_PLUGIN_ROOT}/scripts/patch-coverage.sh'; gate_status=$?; }
[ "$leg" = stable ] && { bash ~/.claude/scripts/patch-coverage.sh; gate_status=$?; }
[ "$leg" = none ]   && echo "patch-coverage.sh not found (repo-local, plugin, or ~/.claude/scripts/)" >&2
rm -f "$COVER_OUT"
echo "gate_status=$gate_status leg=$leg"
(exit "$gate_status")
```

`leg=stable` runs the DEPLOYED `~/.claude/scripts/patch-coverage.sh`, which can lag the plugin's
copy until `orchestrate-setup.py configure --apply` is re-run after a plugin update; the
`leg=` value in the output says which copy ran.

Point `COVER_PROFILE` at whatever coverage profile the Step 2 gate run
produced (the detected gate block's `-coverprofile` output). If the detected
gates produced no profile -- the repo has no coverage tooling -- this gate
self-skips (see exit code `2` below).

To override for a one-off -- a repo with no `codecov.yml` patch target, or a
deliberately lower bar -- pass `PATCH_COVERAGE_THRESHOLD=<n>` (and/or
`PATCH_COVERAGE_EXCLUDE="<globs>"`), and explain the override in the PR
description. An explicit env var always wins over the `codecov.yml` value.

**Interpret the exit code:**

- `0` -- patch coverage meets the threshold, or there's nothing in scope (the
  script reports "no Go source changes in scope" when the diff has no covered
  source -- treat that as a SKIP, not a failure). Print the script's report and
  continue to Step 3.
- `1` -- patch coverage below threshold. Print the per-file breakdown the
  script emitted, then say:
  > "Patch coverage `<pct>%` is below the `<threshold>%` threshold. Codecov
  > will flag this. Add tests for the uncovered lines, then re-run prep-pr.
  > **STOP** -- do not push. (To override for a one-off, re-run with
  > `PATCH_COVERAGE_THRESHOLD=<lower>` and explain in the PR description.)"
  >
  > Do NOT proceed without the user explicitly overriding.
- `2` -- missing profile or other setup condition. The disposition depends on
  whether a coverage service was detected at the top of this step:
  - **Coverage service active** (codecov.yml or a `codecov/*` status context):
    treat exit 2 as a real configuration error -- surface the script's stderr
    and stop. Do not silently skip a gate the repo actually enforces.
  - **No coverage service detected**, or the Step 2 gates produced no coverage
    profile (the repo has no coverage tooling -- e.g. a stdlib-only shell/Python
    repo): treat exit 2 as a SKIP. Print "Patch-coverage gate skipped (no
    coverage profile / no coverage service)." and continue to Step 3.
- `3` -- **REFUSED (#335): never a skip, on any repo.** The validity precondition
  failed, so the diff scope (committed HEAD) and the profile (working tree) would
  describe different versions of the same file. It is a SEPARATE code from 2 for
  exactly this reason: 2 legitimately routes to "skip, this repo has no coverage
  tooling", and a refusal routed there would be swallowed. STOP -- and read the
  script's stderr, because there are **two causes with different remedies**:
  - **Dirty Go source** (stderr says "uncommitted Go changes are present"):
    > "patch-coverage REFUSED to measure -- uncommitted Go changes are present.
    > Commit them, then re-run prep-pr. (`PATCH_COVERAGE_ALLOW_DIRTY=1` measures
    > anyway and labels the figure UNRELIABLE; prefer committing.)"
  - **`git status` unreadable** (stderr says "could not read git status"): a
    REPO-ACCESS fault, not a dirty tree -- the tree is UNDETERMINED. Committing
    fixes nothing, and **`PATCH_COVERAGE_ALLOW_DIRTY=1` does not apply**: that
    branch exits before the override is consulted, and there is no established
    dirty tree for it to override. Say:
    > "patch-coverage REFUSED -- `git status` could not be read, so the tree
    > state is undetermined. Check this is a git repository, that `.git` is
    > readable, and that no other git process holds a lock. Repair git access,
    > then re-run prep-pr."

**If the script is missing** (`leg=none`: no repo-local, plugin, or deployed
`~/.claude/scripts/patch-coverage.sh`), treat as a `2` configuration error: stop and tell
the user to reinstall or update the plugin, or re-run `orchestrate-setup.py configure
--apply` to refresh the deployed copy. Do not source it from any other location -- an
out-of-band copy risks drifting from the running release. Do NOT fall back to the old
0%-function check -- that gate is what let this regress in the first place. A hook
DENYING the block is `Step 2b: NOT RUN`, a blocking stop (see **Hook-denied gate
command** at the top of this file), never a skip.

**Union contract (#288).** `patch-coverage.sh` UNIONS duplicate coverage blocks
internally before measuring, so an integrating repo's gate does **not** need to
pre-union its profile. This matters: a single `go test -coverpkg=./... ./...`
emits each block once PER TEST BINARY, so a binary that never executed a block
contributes a `0` count for it. Without the union, one such `0` marked a
genuinely-covered line as missed and the script reported a confidently wrong
**0.00%** and failed the gate. Pre-unioning (e.g. via `gocovmerge`) remains
harmless -- the union is idempotent -- but it is no longer required.

**Excluding files from patch coverage:** the script already reads the repo's
`codecov.yml` `ignore:` list, so generated files and pure-CLI entry points that
Codecov ignores are excluded locally too -- no action needed when they are
listed there. Add them to `codecov.yml` `ignore:` (the single source of truth),
or for a one-off pass `PATCH_COVERAGE_EXCLUDE` (space-separated git pathspecs)
and document it in the PR description.

**Recommended repo setup:** add a `codecov.yml` with an explicit patch target
and an `ignore:` list. The script reads both, so the local gate and Codecov use
the same number and the same scope deterministically:

```yaml
coverage:
  status:
    patch:
      default:
        target: 70%
        threshold: 0%
ignore:
  - "cmd/<app>/main.go"     # entrypoint wiring, not unit-testable
  - "**/*_templ.go"         # generated code
```

Without `codecov.yml`, Codecov uses `target: auto` (match project coverage),
which makes the effective threshold drift as project coverage moves -- the
local gate then falls back to its default and can't perfectly match.

---

## Step 3 -- Repo-specific pre-push checks (owned by `.gates.toml`)

Any check specific to the target repo's stack -- OpenAPI/spec consistency, a
raw-error-leak lint, a dependency/vulnerability audit (`govulncheck` / `pip-audit`
/ `npm audit` / `cargo audit`), a generated-file regeneration check (`templ
generate`, `*.pb.go`, an OpenAPI client), a localization/vocabulary sweep, and so
on -- is NOT hardcoded in this shared skill. It belongs in the repo's own
`.gates.toml` `[[prep_pr.steps]]`, which the Step 2 gate-runner already ran (a
step's `run` can be any diff-aware script, so even a "did the generated file
regenerate?" check fits there).

So there is nothing stack-specific to do here: if the repo declares such checks,
Step 2 already enforced them; if it does not, there is nothing to run. Continue to
Step 3b.

(This replaced a cluster of hardcoded stillwater-stack steps -- OpenAPI / Go
error-leak / `govulncheck` / templ / i18n -- that merely self-skipped in every
other repo. The one such check that cannot be expressed as a pass/fail gate step,
an interactive new-axis/vocabulary sweep, is a repo-local concern that lives in
that repo's own tooling, not the shared skill.)

---

## Step 3b -- Rename completeness check

If the diff contains any renamed functions, variables, types, or constants:

```bash
if git rev-parse --verify -q origin/main >/dev/null 2>&1; then base_ref=origin/main; else base_ref=main; fi
base=$(git merge-base "$base_ref" HEAD)
git diff "$base"..HEAD | grep -E '^-.*(func|def|class|type|var|const) ' | \
  sed 's/^-//' | grep -oE '[A-Za-z_][A-Za-z0-9_]*'
```

For each old name found, grep the full codebase for remaining references.
Scope the `--include` globs to the target repo's source file types as detected
(below uses this repo's `*.sh`/`*.py`; a Go repo would use `*.go`/`*.templ`,
etc.):

```bash
grep -rn "OldName" --include='*.sh' --include='*.py' .
```

**Flag as CRITICAL** if the old name still appears in code (excluding the diff's `-` lines
and comments). Incomplete renames cause build/compile failures (in compiled
languages) or silent behavior changes (in interpreted ones).

---

## Step 4a -- Local hostile review

**Floor / merge-policy diff detection (#274; advisory, rigor-to-stakes).** First
determine the RIGOR TIER for this diff. Rigor scales with BLAST RADIUS -- what a defect
here could actually DO -- not with which directory the file lives in. This is ADVISORY:
it sets the DEPTH of the review that always runs; it never blocks the push.

**Why this is tiered (#287).** The old detector keyed on a flat basename set
(`orchestrate-guard|orchestrate-steer|orchestrate-authorize-merge`) and demanded the FULL
K=2 dry-round loop (a rule since retired for verdict-driven rounds) for all three. But `orchestrate-guard.sh` is the DENY AUTHORITY (a defect there
permits a bad push or merge), while `orchestrate-steer.sh` is ADVISORY -- it exits 0 on
every path and cannot block a single tool call, so a defect there is a wrong or missing
NUDGE. Giving them identical ceremony cost a ~50-minute, 10-round loop on an advisory
hook. Tier by what the code can DO.

```bash
if git rev-parse --verify -q origin/main >/dev/null 2>&1; then base_ref=origin/main; else base_ref=main; fi
base=$(git merge-base "$base_ref" HEAD)
# --name-status -M so BOTH sides of a RENAME are inspected: a floor script renamed away from
# (or to) its canonical name still trips the nudge (a name-only diff shows only the new path).
hook_hits=$(git diff -M --name-status "$base"..HEAD | \
  grep -E '(^|[[:space:]/])(orchestrate-guard|orchestrate-steer|orchestrate-authorize-merge|orchestrate-context-meter)\.(sh|py)([[:space:]]|$)' || true)

# An UNKNOWN or NEW hook must never fall to the CHEAPEST tier. The enumeration above lists the KNOWN
# hooks; a diff that ADDS a new one is adding enforcement-layer code whose blast radius nothing has
# established. Unknown -> deny-authority, never "standard".
#
# Deliberately NOT keyed on "touches orchestrate-setup.py": that was tried and it is TOO BROAD --
# setup.py carries the hook WIRING but is edited by plenty of benign changes (PR #286 touched it only
# to add a matcher), so keying on it re-tiers an advisory diff to deny-authority depth, the over-strictness behind the
# 50-minute loop this tiering exists to prevent. Over-strictness that defeats the feature is still a bug.
new_hook=$(git diff -M --name-status "$base"..HEAD | \
  grep -E '^A.*scripts/orchestrate-.*\.(sh|py)$' || true)

tier="standard"
if [ -n "$new_hook" ]; then
  tier="deny-authority"
  echo ">> NEW hook script added -- no cheap tier is earned by code whose blast radius is unestablished."
fi
if [ -n "$hook_hits" ]; then
  # DENY-AUTHORITY by default. Assume the worst tier and let a file EARN the cheaper one.
  tier="deny-authority"

  # EVERY path in the name-status record, OLD AND NEW. `awk '{print $NF}'` prints only the LAST
  # field, which on a RENAME record (`R099<TAB>old<TAB>new`) is the NEW path -- so a diff that
  # RENAMED-and-edited the guard escaped the deny-authority classification entirely and was tiered
  # ADVISORY. That was found in review, and it is the worst possible direction to be wrong in.
  hook_paths=$(printf '%s\n' "$hook_hits" | cut -f2- | tr '\t' '\n' | sed '/^$/d')

  # A hook is ADVISORY only if it can neither DENY nor SPEAK: exit 0 and empty stdout on EVERY
  # probe. Claude Code blocks a tool call only on a nonzero exit or a stdout permissionDecision.
  #
  # PROBE, do NOT static-grep (a `printf ... | grep` writes to a PIPE, not stdout: a "no echo
  # without a redirect" heuristic flags every internal pipe and the advisory tier is never granted
  # -- the feature ships DEAD). And do NOT decide deny-authority BY NAME: that is the very sin this
  # tiering exists to end, and it fails on a rename. Instead include a probe the DENY AUTHORITY
  # ACTUALLY BLOCKS. A hook that blocks anything IS a deny authority, whatever it is called.
  #
  # ISOLATION: the deny probe is assembled from FRAGMENTS so the trigger substring never appears
  # contiguously on this command line -- the live guard hook greps Bash command lines, so spelling
  # it out here would get /prep-pr itself denied. (Same reason the guard's own harness builds its
  # payloads inside a Python driver.)
  # ISOLATION: the deny probe is assembled from FRAGMENTS so the trigger substring never appears
  # contiguously on this command line -- the live guard hook greps Bash command lines, so spelling it
  # out here would get /prep-pr itself denied. It is passed to the prober via the ENVIRONMENT, never
  # as an argument, for the same reason. (Same discipline as the guard's own harness.)
  export ORCH_DENY_PROBE="git pu""sh origin ma""in"
  export ORCH_HOOK_PATHS="$hook_paths"

  # The prober runs in PYTHON, not with `timeout`. `timeout(1)` is NOT present on a stock macOS (nor
  # some minimal Linux images), and without it every probe returns non-zero -> the advisory tier can
  # NEVER be earned -> the whole tiering silently becomes a NO-OP. That is the third "ships dead"
  # trap in this feature, and it is why the property is PROBED rather than assumed. python3 is
  # already a hard dependency of the gate suite, so it is the portable floor.
  if python3 - <<'PROBE'; then advisory=true; else advisory=false; fi
import json, os, subprocess, sys

paths = [p for p in os.environ.get("ORCH_HOOK_PATHS", "").split("\n") if p.strip()]
probes = [
    json.dumps({"tool_name": "Bash",  "tool_input": {"command": "ls"}}),
    json.dumps({"tool_name": "Edit",  "tool_input": {"file_path": "/tmp/x"}}),
    json.dumps({"tool_name": "Agent", "tool_input": {"run_in_background": False}}),
    json.dumps({"tool_name": "Bash",  "tool_input": {"command": os.environ["ORCH_DENY_PROBE"]}}),
    "not json at all",
    "",
]
for f in paths:
    if not os.path.isfile(f):
        sys.exit(1)                      # deleted / renamed away -> deny-on-doubt
    for payload in probes:
        try:
            r = subprocess.run(["bash", f], input=payload, capture_output=True,
                               text=True, timeout=5)
        except subprocess.TimeoutExpired:
            sys.exit(1)                  # a WIP hook that hangs -> doubt -> deny-authority
        # ADVISORY iff it can neither DENY (nonzero exit) nor SPEAK (stdout): Claude Code blocks a
        # tool call only on a nonzero exit or a stdout permissionDecision.
        if r.returncode != 0 or r.stdout != "":
            sys.exit(1)
sys.exit(0)
PROBE
  [ "$advisory" = true ] && tier="advisory"

  # NEVER downgrade a brand-new hook (CodeRabbit, PR #291). A diff that ADDS a hook which is ALSO on
  # the known-hooks list -- e.g. the first-ever add of orchestrate-context-meter.sh (#228) -- sets
  # BOTH new_hook and hook_hits, and the line above would overwrite the deny-authority tier the
  # new-hook rule just assigned. The probe only establishes what the file does TODAY; it says nothing
  # about code whose blast radius nobody has reviewed yet. Reproduced against the real #228 commit:
  # tier went deny-authority -> advisory. Deny-on-doubt has to WIN the last write.
  [ -n "$new_hook" ] && tier="deny-authority"
fi

echo ">> RIGOR TIER: $tier"
[ -n "$hook_hits" ] && printf '%s\n' "$hook_hits" | sed 's/^/   - /'
case "$tier" in
  deny-authority) echo "   -> FULL multi-lens engage-ralph-loop pass per round, with a permit/deny differential (a defect here can permit a bad push/merge)." ;;
  advisory)       echo "   -> Verify the advisory property on the post-diff file, then ONE multi-lens pass per round (it cannot block anything)." ;;
  standard)       echo "   -> ONE multi-lens pass per round." ;;
esac
echo "   -> Each round ends SHIP / SHIP WITH FIXES (review ends) or DO NOT SHIP (another round over the fix diff)."
```

Run Step 4a's review at the tier printed above, per `engage-ralph-loop.md`:

- **deny-authority** -> each round is the FULL multi-lens pass through the ISOLATION harness,
  including an old-vs-new permit/deny differential.
- **advisory** / **standard** -> each round is ONE pass with the lenses run IN PARALLEL
  (correctness-safety / test-vacuity / doc-truth / adversarial-input); for advisory, first verify
  the advisory property on the post-diff file.
- **ANY tier**: every round ends with SHIP, SHIP WITH FIXES, or DO NOT SHIP. SHIP / SHIP WITH
  FIXES END review (apply the fixes, re-run the gates green). DO NOT SHIP earns another HOSTILE,
  FIX-SCOPED round over `<pre-fix HEAD>..HEAD` (the fixes are new unreviewed code; that is where
  the longest-surviving defects come from), widened where the fix reaches a shared helper or
  contract. A Critical/Important finding is DO NOT SHIP, except that below the deny-authority tier a trivially mechanical fix may ride SHIP WITH FIXES (every such fix must be safe to apply without another review); the lead may upgrade a
  verdict to DO NOT SHIP, never downgrade it.

Cap every tier at MAX_ROUNDS (default 6): the cap is a BUDGET ALARM, never "ship anyway" -- on
hitting it, STOP and surface the rounds run, the findings fixed, the lens classes NOT yet probed,
and the option to SPLIT the diff. Either way the review below always runs -- the tier only sets
its depth. (When editing a SKILL.md/CLAUDE.md floor-invariant section rather than a
script, apply the same TIER judgment manually; that surface is deliberately not
auto-detected here to avoid nagging every doc edit.)

Run an adversarial pre-push review of the diff. Dispatch a hostile-reviewer
subagent following the `engage-ralph-loop.md` brief (the adversarial-critic
loop bundled with this plugin), pointed at the branch diff. The reviewer
reproduces every empirical claim (runs it, never static-greps), pushes back on
holes / over-reach / mis-scoping, and runs a least-privilege check that the
change never weakens a security floor or broadens an allow-list.

If the target repo also has a local review toolkit installed (e.g. a
`pr-review-toolkit:review-pr` skill), running it here is a useful complement;
treat its absence as a no-op, not a failure.

If any Critical findings: stop. Say "Fix all critical issues before pushing."

If Important findings: present them and ask:
"There are important (non-blocking) findings. Fix them now, or proceed anyway? (fix/proceed)"

Wait for the user's answer before continuing.

---

## Step 5 -- Generated-file / lockstep check (self-skipping)

Like the stack-specific checks in Step 3, a repo's generated-file invariant
("did the generated output regenerate after its source changed?") is best
declared as a `.gates.toml` step and enforced in Step 2. The one invariant kept
inline here is this plugin repo's own version lockstep, because it guards files
this skill ships:

**Version lockstep** (signal: `skills/orchestrate/SKILL.md` and
`.claude-plugin/plugin.json` both exist). The plugin manifest version must move in
lockstep with the SKILL.md `**Version**` line:

```bash
if [ -f skills/orchestrate/SKILL.md ] && [ -f .claude-plugin/plugin.json ]; then
  python3 test-version-lockstep.py
fi
```

If the lockstep harness fails (the two versions diverged), stop: bump both to
the same value before pushing.

**No signal.** If the SKILL.md/plugin.json pair is absent, this repo is not the
plugin repo -- print "No generated-file invariant detected -- step skipped." and
continue to Step 6. (Any other generated-file check -- `*.pb.go`, an OpenAPI
client, a templ regen -- belongs in the repo's `.gates.toml`, per Step 3.)

If the lockstep check exits with an error, stop and show the message.

---

## Step 6 -- Squash to a single commit

Squashing to one commit at first push makes reviewers (CodeRabbit and humans) read
the full changeset at once instead of discovering issues commit-by-commit, which
costs review rounds. Squashing is therefore the recommended default -- but it is
history-shaping, not a gate, and the maintainer may intentionally keep distinct
per-logical-unit commits on a multi-part PR. So it is the maintainer's call per PR:
**prompt rather than squash unconditionally.** (Final `main` history is one commit
regardless -- `/merge-pr` squash-merges -- so keeping commits here costs nothing at
merge time; it only changes how the first push reads in review.)

Count commits ahead of main:

```bash
if git rev-parse --verify -q origin/main >/dev/null 2>&1; then base_ref=origin/main; else base_ref=main; fi
git log "$base_ref"..HEAD --oneline
```

If there is already only one commit, say: "Already a single commit -- no squash needed."
and continue to Step 7.

If there is more than one commit, ASK before squashing -- do not squash
unconditionally. Prompt: "Branch has `<N>` commits ahead of main. Squash to one for
the first push (recommended -- reviewers read the full changeset at once)? (squash /
keep)". The recommendation defaults to squash; honor "keep" to push the commits
as-is and continue to Step 7. A standing instruction for this PR ("keep N commits" /
"don't squash") is honored without re-prompting (see User override below).

On "squash", do it non-interactively (no editor). Use a soft reset to the merge-base,
then a single new commit:

```bash
if git rev-parse --verify -q origin/main >/dev/null 2>&1; then base_ref=origin/main; else base_ref=main; fi
base=$(git merge-base "$base_ref" HEAD)
git reset --soft "$base"
git commit -m "<conventional-commit-title>" -m "<optional body>"
```

Choose the title:
- If `$ARGUMENTS` was provided, use it (prefixed with the right conventional-commit
  type: `fix:`, `feat:`, `chore:`, etc.) and keep it under 70 chars.
- Otherwise pick the strongest of the existing per-commit titles on the branch and
  reuse it. If multiple commits cover distinct concerns (e.g. a fix plus a
  feature), prefer the linked issue's title with the right type prefix.

For the body, summarize what changed in 1-3 sentences focused on the *why*. If the
linked GitHub issue's body already says it well, paraphrase from there.

After the commit, verify the branch is still ahead of main:

```bash
if git rev-parse --verify -q origin/main >/dev/null 2>&1; then base_ref=origin/main; else base_ref=main; fi
git log "$base_ref"..HEAD --oneline
```

There should be exactly one line. If the squash failed or the branch is no longer
ahead of main, stop and explain -- do not retry blindly.

**When this rule does NOT apply:** subsequent pushes to the same PR after the first
push (e.g. fix-up commits during `/handle-review`). Those should be additive
commits, not force-pushes, so reviewers can see exactly what changed in response to
their feedback. Squash-on-merge happens at `/merge-pr` time.

**Maintainer control:** the squash is opt-in per PR via the prompt above. A standing
"keep N commits" / "don't squash" instruction for this specific PR is honored without
re-prompting. The recommendation defaults to squash but is never forced; the default
recommendation still applies to the next PR.

---

## Step 7 -- Push

Then push via the safe-push wrapper bundled with this plugin. It pushes the
branch's gated tip to `origin`, verifies the remote ref actually moved (guarding
the pipe-swallow silent-failure mode), then records `origin/<branch>` as the
upstream, so the "no upstream yet" case needs no separate command:

```bash
# Literal helper path in every leg - see "Helper exec paths" at the top of this file.
if [ -f scripts/safe-push.sh ] && jq -e '.name == "orchestrate"' .claude-plugin/plugin.json >/dev/null 2>&1; then leg=repo
elif [ -f '${CLAUDE_PLUGIN_ROOT}/scripts/safe-push.sh' ]; then leg=plugin
elif [ -f ~/.claude/scripts/safe-push.sh ]; then leg=stable
else leg=none; fi
push_rc=2
# Re-derive Step 1c's REVIEWED predicate HERE (#492/#493): each fenced block is its OWN shell, so a
# value set in Step 1c (or by the lead in prose) never reaches this block. stale_flag=--stale-ok ONLY
# when a PR exists AND it has review activity (reviews + comments > 0) - the same predicate as Step
# 1c's WARN branch. No PR, zero activity, or an unreadable read leaves it EMPTY, so safe-push still
# refuses a definitive BEHIND there (fail closed: its refusal names --stale-ok, never a silent push).
stale_flag=""
pr_activity=$(gh pr view --json number,reviews,comments \
  --jq '(.reviews|length) + (.comments|length)' 2>/dev/null || true)
case "$pr_activity" in ''|*[!0-9]*) ;; 0) ;; *) stale_flag="--stale-ok" ;; esac
# base_flag: --base <name> ONLY when the PR's base differs from the repo default branch (a backport/release
# base); on a default-base PR safe-push resolves origin/HEAD itself and no flag is passed.
base_flag=""
pr_base=$(gh pr view --json baseRefName --jq .baseRefName 2>/dev/null || true)
def_base=$(git symbolic-ref --quiet --short refs/remotes/origin/HEAD 2>/dev/null || true)
def_base="${def_base#origin/}"
if [ -n "$pr_base" ] && [ -n "$def_base" ] && [ "$pr_base" != "$def_base" ]; then base_flag="--base $pr_base"
elif [ -n "$pr_base" ] && [ -z "$def_base" ]; then base_flag="--base $pr_base"; fi
[ "$leg" = repo ]   && { bash scripts/safe-push.sh "$(git branch --show-current)" $stale_flag $base_flag; push_rc=$?; }
[ "$leg" = plugin ] && { bash '${CLAUDE_PLUGIN_ROOT}/scripts/safe-push.sh' "$(git branch --show-current)" $stale_flag $base_flag; push_rc=$?; }
[ "$leg" = stable ] && { bash ~/.claude/scripts/safe-push.sh "$(git branch --show-current)" $stale_flag $base_flag; push_rc=$?; }
[ "$leg" = none ]   && echo "safe-push.sh not found (repo-local, plugin, or ~/.claude/scripts/); NOT pushing" >&2
echo "push_rc=$push_rc"
(exit "$push_rc")  # prep-pr-ok
```

**Machine gate pool, with a pre-push hook installed.** The upload starts the hook's gate, and
with a budget configured that gate waits on its own ticket (the Step 2 gate has exited, so
nothing holds slots for it). Run the pool check from the top of this file first; on `pool=on`
run this block in the background and read `push_rc=` from its output. A failed push whose
output carries `gate-runner: NOT RUN` is a gate that did not run: never fix. Re-run the block
ONCE, and ONLY when that line is one of the three that exit 75 (`no gate slot within`, `.gates.toml changed during the wait`, or `reason=nested-over-holder`). Any other `gate-runner: NOT RUN` line (`interrupted while waiting`, exit 130; `pool error`, a config error or a missing `gate_pool.py`, exit 2) is reported as it is and NOT retried; report a second one to the maintainer.

**Step 1c carry-over (#492).** safe-push is git-only and cannot see review state, so it refuses a
definitive BEHIND unless told otherwise. The block above re-derives Step 1c's **reviewed WARN
branch** itself (a PR with review activity) and sets `stale_flag="--stale-ok"` - nothing for the
caller to set, so it cannot be forgotten. The push then proceeds with a labeled `WARN` (count + "run `gh pr update-branch <n>` AFTER this round's replies + resolves,
before merge"), which is exactly the refresh timing Step 1c already prescribed. After that update-branch, resync the worktree before any further commit (`git fetch origin && git merge --ff-only origin/<branch>`): the remote merge commit is absent locally and the next push would otherwise refuse as diverged. On the STOP branch
(no PR / unreviewed) it stays empty. One deliberate difference from Step 1c: an UNREADABLE read here
leaves it empty (safe-push refuses, fail closed) where Step 1c WARNs, because this block pushes. Never
hand-edit the flag to get past an unreviewed behind PR: refresh first.

The trailing `# prep-pr-ok` is the floor guard's advisory override. The token itself is an
INSTRUCTION-LEVEL assertion; what backs part of it is safe-push's gate-receipt check (#318),
which REFUSES unless the Step 2 receipt passed and binds the tree being pushed (a post-gate
squash keeps the tree, so it still passes). Nothing mechanical checks Steps 3-6 (review,
size, squash), so run this block ONLY after Steps 1-6 passed in this run, and never add the
token to a push that skipped them. If a later step changed the tree, re-run the Step 2 block
(it rewrites the receipt) before pushing; never reach for `--ungated` here.

**Never pipe safe-push** (`| tail -N`, `| head`, `| tee` ...), foreground or backgrounded.
Without `pipefail` a pipeline returns the LAST command's exit code, so a refusal (exit 1 or
2) reads as 0 and the caller proceeds while the remote never moved - the exact pipe-swallow
failure safe-push exists to remove, rebuilt one layer out (#432). Its own exit code IS the
verdict (`push_rc` above: 0 pushed and verified, 1 refused/failed, 2 bad invocation, 3
UNVERIFIED), and its output is already short, so there is nothing to trim.

**Do not re-verify a verified push.** safe-push prints exactly one stdout verdict line,
`SAFE-PUSH: OK branch=<b> sha=<sha> verified=ls-remote` on success: it already re-read origin
with `git ls-remote` and matched the exact SHA it pushed. Report that line as the push result;
never follow it with your own `ls-remote`, `rev-parse origin/<b>`, `git status` or `git log
origin/..` - that re-derives a proven fact. `SAFE-PUSH: UNVERIFIED` (exit 3: the push exited 0
but origin could not be read back) is the ONE case to reconcile with the `git ls-remote` command
it prints, before any retry.

Report the push result (the `SAFE-PUSH:` line). If it fails (non-fast-forward, auth error, the remote
ref did not move, `push_rc` non-zero, etc.), stop and explain -- do not retry
automatically. A hook DENYING the block is `Step 7: NOT RUN`, a blocking stop (see
**Hook-denied gate command** at the top of this file).

---

## Step 8 -- PR creation offer

After a successful push, check if a PR already exists:

```bash
gh pr view 2>&1
```

If no PR exists, offer to create one:
"Push succeeded. Create the PR now? (yes/no)"

If yes, determine which issue(s) this branch closes:

1. Parse the branch name for an issue number (e.g. `fix/123-some-desc` or `feat/456-thing`).
2. Scan commit messages for `#N` references.
3. Check `$ARGUMENTS` for explicit issue numbers.

Collect all discovered issue numbers into a list.

### Step 8a -- Resolve PR labels (if the repo enforces them)

Some repos gate PRs on a required label (e.g. a "Require release label" CI
check). Detect whether the target repo has such a check before forcing labels:
inspect its label set and required checks rather than assuming a fixed
vocabulary. If the repo has no label gate, labels are optional polish.

Fetch labels from each linked issue and reuse the matching ones (set `issue_numbers` to a bash
array of the linked issue numbers first, e.g. `issue_numbers=(12 34)`):

```bash
for n in "${issue_numbers[@]}"; do
  gh issue view "$n" --json labels --jq '.labels[].name'
done
```

Cross-reference against the target repo's own label vocabulary (list it with
`gh label list`); do not assume any fixed set. If no linked issue carries a
relevant label, infer the best match from the change type (a bug fix -> a
`bug`-style label, a new feature -> an `enhancement`-style label, and so on,
using whatever names the repo actually defines).

Build a `--label` flag string from the matched names, e.g.
`--label "enhancement"`.

**Do NOT suggest the `norabbit` label.** It is a denylist filter nested under
CR's `reviews.auto_review` config, so it exempts a PR from the AUTOMATIC review
only -- and this repo's `.coderabbit.yaml` already sets
`reviews.auto_review.enabled: false`, with manual `@coderabbitai review`
triggers still running on demand. The
label therefore gates a feature that is already off: it suppresses nothing, and a
maintainer-triggered pass ignores it. Suggesting it is a no-op that costs a turn. (The label
is still honored as a deterministic CR-satisfied signal by `pr-watch.sh` (#34),
and would matter again if auto-review were ever re-enabled -- so it stays
supported, just never recommended.)

### Step 8b -- Create the PR

The PR body must match the project's PR template so reviewers (CR + humans)
see the expected shape. The template lives at
`.github/pull_request_template.md`. **Always pass `--body`** -- the
interactive prompt that loads the template automatically doesn't work from
a non-tty session, so the agent must generate a body that mirrors the
template's sections.

**Resolve issue numbers first.**
1. Parse the branch name (`fix/123-some-desc` -> `123`).
2. Scan the squashed commit message for `#N` references.
3. Check `$ARGUMENTS` for explicit issue numbers.

Collect into `issue_refs` (e.g. `Closes #123` or `Closes #12\nCloses #34`
if multiple). If none can be inferred, ask the user: "Which issue(s) does
this PR close? (e.g. #123)" -- do not guess.

**Template-aware body assembly.**

If `.github/pull_request_template.md` exists in the repo, read it and
construct `body` by mirroring the template's section structure. For each
section, fill in or pre-mark as follows:

The exact section names vary by repo; match whatever the detected template
declares. The mapping below reflects this repo's template
(`.github/pull_request_template.md`) as an illustrative example:

| Section | Action |
|---------|--------|
| `## Summary` | Bullet points from `$ARGUMENTS` if provided, else inferred from the squashed commit message. 1-3 bullets, why-focused. Note any behavior change to the guard, resource allocator, setup, or skill/charters. |
| `## Linked issue` | Replace the `Closes #` placeholder with the resolved `issue_refs`. Use `Part of #N` for an intermediate slice if explicitly told so; otherwise `Closes #N`. |
| `## Gates (run locally; CI enforces them ...)` | Pre-mark `[x]` for each gate command the detected Step 2 gate block actually ran and passed; leave `[ ]` for any the run did not cover. |
| `## Security-floor changes` | Delete this section if the diff does not touch the guard/floor. If it does, pre-mark the TDD / adversarial-critic / no-trigger-substring items per what this run validated. |
| `## Test plan` | Pre-mark `[x]` for the gate entries this run exercised; leave `[ ]` for "Reviewer follow-ups" and any manual UAT sub-bullets. |

**Gates checkbox `[x]` mapping** (this repo's template, illustrative):

| Item | Mark `[x]` if |
|------|---------------|
| Gate command (shellcheck / ruff / self-tests / `test-*.py`) | That command ran in the detected Step 2 gate block and passed |
| Security-floor TDD item | The diff touches the guard AND harness cases were added/updated before the change; else leave `[ ]` (or delete the whole section if the guard is untouched) |
| Adversarial-critic pass | Step 4a's hostile review ran and its final round's verdict was SHIP or SHIP WITH FIXES (fixes applied); else `[ ]` |
| No trigger substrings on Bash lines | Confirmed no `git push`/`main`/`gh pr merge`/etc. payloads on command lines (payloads stay in fixtures); else `[ ]` |

For a repo with a different template (UI screenshots, UAT, OpenAPI, `templ
generate` rows, etc.), map each row to the corresponding self-skipping step
above: mark `[x]` when that step passed or self-skipped as not-applicable, leave
`[ ]` when it needs user/reviewer attention (screenshots and manual UAT always
stay `[ ]` -- the agent cannot capture or perform them).

**Advisory prose-lint before create.** Once the body text is assembled (however
it will be passed -- `--body` or `--body-file`), run it through the shared
prose-lint helper so the PR body gets the same grammar/style checking as
committed Markdown. This is **advisory** -- it prints findings but never blocks
the PR:

```bash
# Literal helper path in every leg - see "Helper exec paths" at the top of this file.
# prose-lint.sh is NOT deployed to ~/.claude/scripts/, so there is no stable leg: loaded
# through a ~/.claude/commands symlink outside this repo it reports skipped. Capture the
# exit code with `|| pl_rc=$?` so a non-zero result can NEVER abort the caller under
# `set -e` -- this check is strictly advisory.
if [ -f scripts/prose-lint.sh ] && jq -e '.name == "orchestrate"' .claude-plugin/plugin.json >/dev/null 2>&1; then leg=repo
elif [ -f '${CLAUDE_PLUGIN_ROOT}/scripts/prose-lint.sh' ]; then leg=plugin
else leg=none; fi
pl_rc=0
[ "$leg" = repo ]   && { printf '%s' "$body" | bash scripts/prose-lint.sh --profile docs --label "(pr-body)" || pl_rc=$?; }
[ "$leg" = plugin ] && { printf '%s' "$body" | bash '${CLAUDE_PLUGIN_ROOT}/scripts/prose-lint.sh' --profile docs --label "(pr-body)" || pl_rc=$?; }
[ "$leg" = none ]   && { echo "prose-lint skipped (helper not found; load via /orchestrate:prep-pr)"; pl_rc=2; }
echo "pl_rc=$pl_rc"
```

(If the body was written to a file, pass that path instead of piping.) Interpret
`pl_rc`: `0` clean/advisory -> continue; `1` a blocking finding was printed ->
surface it and offer to revise the wording before creating, but do **not** gate;
`2` prose-tooling not installed / server down -> print "prose-lint skipped (not
configured / server unreachable)" and continue. Never block `gh pr create` on a
prose finding.

**Do NOT add** a "Generated with Claude Code" footer in the body unless the
target repo's template includes one. Humans use the same template, and an
unsolicited footer is repo-meta noise (per `feedback_use_pr_template`).

**Fallback (no template file).** If `.github/pull_request_template.md`
does not exist (older repos, other consumers of this skill), write the body to
a file and pass it with `--body-file` (a file, not a Bash heredoc -- the
security floor greps command lines, and a `--body-file` keeps any trigger words
off the command line). Fill the Gates list from the detected Step 2 gate block
rather than any hardcoded runner:

```bash
title="<conventional-commit-title>"
body_file="$(mktemp)"
{
  printf '## Summary\n'
  printf -- '- <bullets from $ARGUMENTS or inferred from the squashed commit>\n\n'
  printf '## Linked issue\n%s\n\n' "$issue_refs"
  printf '## Gates\n'
  printf -- '- [x] <each gate command the detected Step 2 block ran and passed>\n'
} > "$body_file"
gh pr create --title "$title" --label "$label" --body-file "$body_file"
rm -f "$body_file"
```

List the Gates as whatever detection found (e.g. for this repo: `shellcheck`,
`ruff check --select F,E741`, the guard/steer self-tests, the `test-*.py`
harnesses); for a Go repo it would be `go test ./...`, govulncheck, etc. The
examples are illustrative of a detected gate set, not a hardcoded assumption.

**If a PR already exists**, print its URL and say "PR already open -- bot
reviewers will review the push automatically." Do not attempt to re-create.

**Note:** The first push is the cleanest moment for review -- every issue
caught before the first push saves a review round. This is why Steps 2-5
gate so aggressively, and why the Gates checklist tells reviewers
explicitly which gates already passed.
