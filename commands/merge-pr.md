---
description: "Merge a PR with CodeRabbit status check, squash, and post-merge cleanup"
argument-hint: "<PR-number> (e.g. 738)"
allowed-tools: ["Bash", "Glob", "Grep", "Read", "Edit", "Write", "Agent", "Skill", "mcp__gortex__explore", "mcp__gortex__search", "mcp__gortex__read", "mcp__gortex__relations", "mcp__gortex__trace", "mcp__gortex__analyze", "mcp__gortex__recall", "mcp__gortex__capabilities", "mcp__gortex__workspace", "mcp__gortex__change"]
---

# Merge PR

CODE INSPECTION (#585): for indexed source prefer the read-only Gortex graph tools (`mcp__gortex__explore`/`search`/`read`/`relations`/`trace`/`change`) over Read/Grep/Glob; fall back to native tools if Gortex is unavailable and say so. When working in a worktree, pass `view:{kind:"worktree",path:"<absolute worktree path>"}` and, beside it (not inside it), `require_exact:true` on every Gortex call that accepts `view` (the session follows the directory it was spawned in); for claims about callers, implementers, impact, or tests also pass `require_fresh:true` (top level), and if it is refused or the result is not marked fresh, confirm the claim with native reads and searches. If a call is refused, use native tools on that worktree (absolute paths or `git -C <absolute worktree path>`). Never start, track, or reconfigure the Gortex daemon.

Safe merge workflow: verify CodeRabbit status, check CI, squash-merge, and clean up.

**PR number:** $ARGUMENTS

If `$ARGUMENTS` is a number, use it directly. Otherwise detect from the current branch:

```bash
pr_number="$ARGUMENTS"

if [ -z "$pr_number" ]; then
  pr_number=$(gh pr view --json number --jq .number 2>/dev/null)
fi
```

If still no PR found, stop and ask: "Which PR number should I merge?"

---

## Step 1 -- Pre-flight checks

The deterministic merge-readiness gate is `ship-gate-preflight.sh` (the #110
oracle). It reads GitHub's `statusCheckRollup` (every check terminal + acceptable,
no required/non-required split, fail-closed) AND calls `pr-unreplied-comments.sh`
internally to require 0 actionable review-body findings (including CodeRabbit's
outside-diff findings, corrected in #132) AND couples GitHub's `reviewDecision`.
So it SUPERSEDES the old `mergeStateStatus`/`mergeable` read, the hand-rolled
CHANGES_REQUESTED enumeration, and the direct `pr-unreplied-comments.sh` call --
those are removed here (the oracle covers all three). It exits 0 = ready, 2 =
block (any red/incomplete check, unaddressed finding, or lookup error), 1 = usage.

Run these in parallel:

Each block names its helper by a LITERAL path in every leg, never a variable (the "Helper exec
paths" rule in `prep-pr.md`: repo-local `scripts/` only inside cc-orchestrator itself, then the
plugin copy, then the deployed `~/.claude/scripts/` copy). A hook DENYING the oracle block is `NOT RUN`, a STOP - never a pass
(the **Hook-denied gate command** rule in `prep-pr.md`).

```bash
# Deterministic merge-readiness oracle (CI rollup + unreplied review-body findings
# + reviewDecision). Exit 0 = ready; exit 2 = block (stderr names the failing gate).
repo=$(gh repo view --json nameWithOwner --jq .nameWithOwner)
if [ -f scripts/ship-gate-preflight.sh ] && jq -e '.name == "orchestrate"' .claude-plugin/plugin.json >/dev/null 2>&1; then leg=repo
elif [ -f '${CLAUDE_PLUGIN_ROOT}/scripts/ship-gate-preflight.sh' ]; then leg=plugin
elif [ -f ~/.claude/scripts/ship-gate-preflight.sh ]; then leg=stable
else leg=none; fi
sg_rc=2
[ "$leg" = repo ]   && { bash scripts/ship-gate-preflight.sh "$pr_number" "$repo"; sg_rc=$?; }
[ "$leg" = plugin ] && { bash '${CLAUDE_PLUGIN_ROOT}/scripts/ship-gate-preflight.sh' "$pr_number" "$repo"; sg_rc=$?; }
[ "$leg" = stable ] && { bash ~/.claude/scripts/ship-gate-preflight.sh "$pr_number" "$repo"; sg_rc=$?; }
[ "$leg" = none ]   && echo "ship-gate-preflight.sh not found; readiness NOT verified -- STOP" >&2
echo "ship-gate rc=$sg_rc leg=$leg"
(exit "$sg_rc")
```

Each GATE block here (readiness, code-scanning) ENDS by propagating the helper's own exit
code (`(exit "$sg_rc")`), never a trailing `echo` / `|| true` / `true`: a block whose last
command is an `echo` returns 0 even when the helper returned 2, so a caller reading the
block's status would see "ready" on an unready PR. `leg=none` keeps the pre-set nonzero
value, so a missing helper is never 0. The ADVISORY coverage block instead carries its
status in the printed `coverage rc=` value, which the text below reads.

```bash
# Coverage advisory (informational; outside the oracle's scope). This is only
# meaningful on repos that run a coverage service (e.g. codecov). When the repo
# has no coverage integration, the script returns {"status":"none"} -- treat that
# as SKIP / "N/A", not a failure and not a merge block (there is simply no
# coverage comment yet). Only a returned threshold-fail is worth surfacing, and
# even then it is advisory. A helper that is MISSING or exits non-zero is a
# different thing again: the read did NOT RUN, which is reported as such, never
# folded into the status:none skip.
if [ -f scripts/pr-unreplied-comments.sh ] && jq -e '.name == "orchestrate"' .claude-plugin/plugin.json >/dev/null 2>&1; then leg=repo
elif [ -f '${CLAUDE_PLUGIN_ROOT}/scripts/pr-unreplied-comments.sh' ]; then leg=plugin
elif [ -f ~/.claude/scripts/pr-unreplied-comments.sh ]; then leg=stable
else leg=none; fi
cov_rc=2
[ "$leg" = repo ]   && { bash scripts/pr-unreplied-comments.sh --coverage-only "$pr_number"; cov_rc=$?; }
[ "$leg" = plugin ] && { bash '${CLAUDE_PLUGIN_ROOT}/scripts/pr-unreplied-comments.sh' --coverage-only "$pr_number"; cov_rc=$?; }
[ "$leg" = stable ] && { bash ~/.claude/scripts/pr-unreplied-comments.sh --coverage-only "$pr_number"; cov_rc=$?; }
[ "$leg" = none ]   && echo "Coverage: NOT RUN (pr-unreplied-comments.sh not found)" >&2
[ "$leg" != none ] && [ "$cov_rc" -ne 0 ] && echo "Coverage: NOT RUN (coverage read failed, rc=$cov_rc)" >&2
# ADVISORY: the status is carried in the PRINTED cov_rc (read below), not the block's own
# exit, so an advisory read failure can never fail - or cancel - a parallel gate call.
echo "coverage rc=$cov_rc leg=$leg"
```

```bash
# Code-scanning (GHAS / CodeQL) alerts -- a SEPARATE API surface the oracle and the
# comment scripts can't see. Do not merge with open, untriaged code-scanning alerts.
if [ -f scripts/pr-codeql-autofixes.sh ] && jq -e '.name == "orchestrate"' .claude-plugin/plugin.json >/dev/null 2>&1; then leg=repo
elif [ -f '${CLAUDE_PLUGIN_ROOT}/scripts/pr-codeql-autofixes.sh' ]; then leg=plugin
elif [ -f ~/.claude/scripts/pr-codeql-autofixes.sh ]; then leg=stable
else leg=none; fi
cq_rc=2
[ "$leg" = repo ]   && { bash scripts/pr-codeql-autofixes.sh "$pr_number"; cq_rc=$?; }
[ "$leg" = plugin ] && { bash '${CLAUDE_PLUGIN_ROOT}/scripts/pr-codeql-autofixes.sh' "$pr_number"; cq_rc=$?; }
[ "$leg" = stable ] && { bash ~/.claude/scripts/pr-codeql-autofixes.sh "$pr_number"; cq_rc=$?; }
[ "$leg" = none ]   && echo "pr-codeql-autofixes.sh not found; code-scanning alerts NOT checked" >&2
echo "codeql rc=$cq_rc leg=$leg"
(exit "$cq_rc")
```

If `ship-gate-preflight.sh` was not found (`leg=none`) or its block was denied, the readiness
check did NOT run: STOP. If `ship-gate-preflight.sh` exits non-zero, STOP and report its stderr message
(which names the failing gate -- a red/incomplete check, an unaddressed
review-body finding, or an unrecognized reviewDecision). For unaddressed review
findings, suggest running `/handle-review $pr_number` first. Only proceed to
Step 2 when the oracle exits 0.

A non-zero `codeql rc`, `leg=none`, a hook-denied block, OR output saying `could not read
code-scanning alerts` means code-scanning was NOT checked: STOP. It is never "no alerts" -
the helper exits 0 on that read failure, so `codeql rc=0` alone does not prove a check ran.

If the code-scanning surfacer reports open alerts, stop: triage them first (apply
the autofix / fix, or dismiss genuine false positives via the documented
`gh api -X PATCH` route) before merging. Do not merge over untriaged alerts.

### Coverage status check (advisory, not blocking)

This step is OPTIONAL and only applies when the target repo uses a coverage
service (codecov being the common one). It is not assumed present: a repo with
no coverage integration posts no codecov signal, and this step self-skips cleanly
with nothing to report.

**NOT RUN is not a skip.** If the Step 1 coverage block printed `Coverage: NOT RUN` (the
helper was not found, exited non-zero, or the block was hook-denied), the coverage read did
not happen. Report `Coverage: NOT RUN (<reason>)` in the Step 5 summary. It stays ADVISORY -
it never blocks the merge - but it is never reported as `N/A` or silently dropped: only the
helper's own `{"status":"none"}` output (rc 0) is the non-blocking advisory skip.

The `--coverage-only` readout from Step 1 already carries the one gating signal:
`threshold_state`, derived from the **`codecov/patch` check-run** conclusion on the
head SHA (NOT the codecov comment glyph, NOT the legacy `commits/<sha>/status`
endpoint -- see #239). Do NOT do a separate coverage read here; use that JSON.

`threshold_state` values and how to treat them:

- `fail` -- the `codecov/patch` check-run itself FAILED (a real patch-coverage gate
  failure). **Warn, do not block** (coverage is a policy signal, not a correctness
  gate). Print:

  ```text
  Coverage advisory: the codecov/patch gate failed on this PR (patch coverage <pct>%).
  Report: <url>

  Merging anyway is fine if the coverage regression is intentional or the
  missing lines are in generated code. Cancel and add tests if not. Proceed?
  (yes / cancel / show-report)
  ```

  **When `patch_pct` is null, use this template instead** -- a null is reachable
  under `fail`, not only under `none` (see THE NULL RULE below). Never interpolate
  a null: it renders the literal `null%`, and a fabricated `0%` reads as a
  catastrophic coverage failure that did not happen.

  ```text
  Coverage advisory: the codecov/patch gate failed on this PR (patch coverage not
  measured -- <patch_pct_reason>).
  Report: <url>

  Merging anyway is fine if the coverage regression is intentional or the
  missing lines are in generated code. Cancel and add tests if not. Proceed?
  (yes / cancel / show-report)
  ```

  Default to waiting for explicit confirmation. If the user chose to proceed in a
  prior conversation turn, do not re-prompt.

- `pass` / `none` (i.e. any state other than `fail`), or `status: none` -- **SKIP
  this prompt entirely.** Only `fail` ever pauses; `build_coverage_advisory` emits
  exactly `pass | fail | none`.
  Do NOT pause or prompt the maintainer. `none` means there is no gating codecov
  check-run (advisory-only); `pass` means the patch gate passed. A codecov comment
  that shows uncovered lines (its `comment_glyph` is `uncovered`) is NOT a gate
  failure and MUST NOT trigger a prompt -- that mixed signal was the #239 spurious
  pause. The absent-signal case is a SKIP, never a block.

Merge safety is unaffected: a genuine coverage regression that the repo treats as
required (e.g. a `Coverage Floor Check` CI check) is still enforced by the CI-green
gate inside `ship-gate-preflight.sh` (statusCheckRollup), which STOPPED the merge in
Step 1 above before this advisory ever runs. This advisory only decides whether to
prompt on a non-required coverage signal; it never widens what can merge.

---

## Step 2 -- CodeRabbit status check

First, check if CR has already approved HEAD:

```bash
head_sha=$(gh pr view $pr_number --json headRefOid --jq .headRefOid)
cr_latest=$(gh api "repos/$repo/pulls/$pr_number/reviews" --paginate \
  --jq '[.[] | select(.user.login == "coderabbitai[bot]")] | sort_by(.submitted_at) | last | {state, commit_id}')
cr_state=$(echo "$cr_latest" | jq -r .state)
cr_commit=$(echo "$cr_latest" | jq -r .commit_id)
```

**If CR's latest review is APPROVED on HEAD** (`cr_state == "APPROVED"` and
`cr_commit == head_sha`): skip the status poll entirely. Print:
"CR already approved on HEAD ($head_sha) -- skipping status check."

**Otherwise**, post a status check and poll:

```bash
baseline=$(date -u +%Y-%m-%dT%H:%M:%SZ)
gh pr comment $pr_number --body "@coderabbitai status"
```

Poll for CR's response by checking for a new issue-level comment from `coderabbitai`
that appeared AFTER the baseline timestamp.

```bash
# Poll at 10s intervals, max 6 attempts (60s total)
for i in 1 2 3 4 5 6; do
  sleep 10
  response=$(gh pr view $pr_number --comments --json comments \
    --jq "[.comments[] | select(.author.login == \"coderabbitai\" and .createdAt > \"$baseline\")] | length")
  if [ "$response" -gt 0 ]; then
    echo "CR responded"
    break
  fi
  echo "Poll $i: waiting for CR response..."
done
```

Once CR responds, fetch and parse the response:

```bash
gh pr view $pr_number --comments --json comments \
  --jq '[.comments[]
         | select(.author.login == "coderabbitai" and .createdAt > "'"$baseline"'")
        ] | sort_by(.createdAt) | last | .body'
```

### Parse the response

Look for these indicators in CR's status response:

**Safe to merge:**
- "all major/critical findings have been addressed"
- "ready to merge"
- All items show checkmarks or "Fixed"/"Resolved" status
- No items marked as "Open" with Major/Critical severity

**Not safe to merge:**
- "review in progress" or "pending review"
- Items marked "Open" with Major or Critical severity
- "rate limited" (CR hasn't reviewed yet)

If CR indicates a review is in progress, wait and re-poll (up to 60 seconds total).

If CR flags open Major/Critical items, stop and report them. Suggest running
`/handle-review $pr_number` first.

If CR doesn't respond within 60 seconds, fall back to the commit-based check:

```bash
if [ "$cr_commit" != "$head_sha" ]; then
  echo "WARNING: CR has not reviewed HEAD ($head_sha). Last reviewed: $cr_commit"
  # Ask user whether to proceed
fi
```

---

## Step 3 -- Merge (marker-aware; without local branch delete)

The pre-flight (Steps 1-2) is identical in every session. Only the irreversible
merge step itself branches on whether an **orchestrate floor marker** is active.

First detect the marker. This MUST mirror the deterministic floor's
`marker_active()` (in `orchestrate-guard.sh`) exactly, so `/merge-pr` and the guard
never disagree: keyed by the SESSION KEY (sanitized, `LC_ALL=C` so the byte length
matches the guard), under `$FLOOR_DIR`, fresh within `$TTL_HOURS`.

#312: the session key is the sanitized `$TMUX` when set, else `ccsid_` + the sanitized
`$CLAUDE_CODE_SESSION_ID` - **tmux is NOT required for a gated session**, so a non-tmux
session is NOT automatically solo. Only a session with NEITHER identifier is unkeyed and
therefore never gated. Match ANY candidate key, like the guard does. (This is one of the
SIX live copies of the derivation listed in `orchestrate-guard.sh`'s DERIVATION REGISTRY;
they must move together.)

```bash
FLOOR_DIR="${ORCHESTRATE_FLOOR_DIR:-$HOME/.claude/orchestrate-floor.d}"
TTL_HOURS="${ORCHESTRATE_FLOOR_TTL_HOURS:-72}"
case "$TTL_HOURS" in ''|*[!0-9]*) TTL_HOURS=72 ;; esac          # bad TTL must not disarm
[ "$TTL_HOURS" -ge 1 ] 2>/dev/null || TTL_HOURS=72
marker_active=0
# #312: candidate keys, first-precedence first - the sanitized $TMUX when set, AND/OR
# `ccsid_` + the sanitized $CLAUDE_CODE_SESSION_ID. Check EVERY candidate, exactly like the
# guard: checking only $TMUX reported marker_active=0 for a gated NON-tmux session, routing
# this command to the "solo -> merge directly" path while the floor then hard-denied the very
# command that path emits.
keys=""
if [ -n "${TMUX:-}" ]; then
  keys="$(printf '%s' "$TMUX" | LC_ALL=C tr -c 'A-Za-z0-9' '_')"
fi
if [ -n "${CLAUDE_CODE_SESSION_ID:-}" ]; then
  keys="$keys
ccsid_$(printf '%s' "$CLAUDE_CODE_SESSION_ID" | LC_ALL=C tr -c 'A-Za-z0-9' '_')"
fi
for key in $keys; do
  [ -n "$key" ] || continue
  marker="$FLOOR_DIR/$key"
  [ -f "$marker" ] || continue
  mtime=$(stat -c %Y "$marker" 2>/dev/null || stat -f %m "$marker" 2>/dev/null) || mtime=0  # GNU stat -c || BSD stat -f (mirrors the guard)
  now=$(date +%s)
  age_h=$(( (now - mtime) / 3600 ))
  if [ "$mtime" -gt 0 ] && [ "$age_h" -lt "$TTL_HOURS" ]; then
    marker_active=1
    break
  fi
done
echo "marker_active=$marker_active"
```

Note (both paths): do NOT pass `--delete-branch`. When a worktree holds the branch,
`gh pr merge` fails the local-delete step (the remote delete still succeeds
server-side), leaving the workflow half-done and non-idempotent. Branch cleanup is
handled explicitly in Step 4 so the sequence is safe to re-run.

### Step 3a -- marker_active=1 (active orchestrate session): merge in-session on the human's go

THE AUTHORIZATION IS ALWAYS THE HUMAN'S. What #263 Piece B changed is WHERE the merge
runs, not who decides it. The merge is still the one irreversible step and still requires
an explicit "merge" go; it no longer requires a second terminal to execute.

The floor denies merge-by-API (`gh api ... pulls/N/merge`) OUTRIGHT while the marker is
fresh, and denies the `gh pr merge` CLI UNLESS a fresh session-scoped merge-auth token
authorizes it. So there are two paths, in this order:

**PRIMARY -- in-session, token-authorized.** Only after the human has explicitly said to
merge. `orchestrate-authorize-merge.sh` runs the readiness oracle itself and arms a token
ONLY on PASS, so a not-ready PR cannot be merged this way:

```bash
# Literal helper path in every leg (the "Helper exec paths" rule in prep-pr.md).
# orchestrate-authorize-merge.sh is NOT deployed to ~/.claude/scripts/, so there is no
# stable leg: loaded via a ~/.claude/commands symlink outside this repo, leg=none -> use
# /orchestrate:merge-pr, or the FALLBACK below.
if [ -f scripts/orchestrate-authorize-merge.sh ] && jq -e '.name == "orchestrate"' .claude-plugin/plugin.json >/dev/null 2>&1; then leg=repo
elif [ -f '${CLAUDE_PLUGIN_ROOT}/scripts/orchestrate-authorize-merge.sh' ]; then leg=plugin
else leg=none; fi
auth_rc=2
[ "$leg" = repo ]   && { bash scripts/orchestrate-authorize-merge.sh "$pr_number"; auth_rc=$?; }
[ "$leg" = plugin ] && { bash '${CLAUDE_PLUGIN_ROOT}/scripts/orchestrate-authorize-merge.sh' "$pr_number"; auth_rc=$?; }
[ "$leg" = none ]   && echo "orchestrate-authorize-merge.sh not found (load via /orchestrate:merge-pr); NO token armed" >&2
echo "authorize rc=$auth_rc leg=$leg"
(exit "$auth_rc")
```

On PASS (`authorize rc=0`) it prints the head SHA it pinned the token to. Merge with that
EXACT sha, as a separate command. Type BOTH values LITERALLY - the PR number as bare digits
and the full 40-hex SHA the helper printed (never `head_sha` from an earlier read, which a
later push can have moved). The floor reads the command TEXT: it demands
`gh pr merge <digits> --squash --match-head-commit <40-hex>` in exactly that order, so a
`"$pr_number"` or `"$sha"` variable there is DENIED (deny-on-doubt), not expanded:

```text
gh pr merge <pr_number> --squash --match-head-commit <sha>
```

NO token was armed unless `authorize rc=0`. The two no-token cases are handled DIFFERENTLY,
and never by a variable-path or `sh -c` retry:

- **`leg=none` (the helper is not installed on any leg).** The FALLBACK below is available,
  but ONLY because the Step 1 readiness oracle (`ship-gate-preflight.sh`) already exited 0
  in THIS run. If Step 1 did not PASS in this run, re-run it first; never take the fallback
  on a stale or absent oracle result.
- **The authorize block was HOOK-DENIED.** STOP. Do NOT take the fallback: the helper did
  not run, so the readiness check it performs did not run either, and a plain
  `gh pr merge` from another terminal would merge without it. Report
  `authorize: NOT RUN (denied by hook: <reason>)` and fix the command path (the
  **Hook-denied gate command** rule in `prep-pr.md`).

The `--match-head-commit` pin is load-bearing, not ceremony: the token binds to one head
SHA, so a push landing between the arm and the merge invalidates it rather than merging
un-vetted code. If the helper does not PASS, STOP and report why -- do not fall back to
the second terminal to route around a failed readiness gate. That is the one move this
design forbids.

**FALLBACK -- separate plain terminal or the GitHub UI.** Still valid, and what the
guard's own deny message offers, for when a token cannot be armed because the helper is
unavailable (`leg=none`, with the Step 1 oracle already PASSED this run), or when the
maintainer simply prefers to run it. NEVER after a hook-denied or non-zero authorize - see
above. PRINT the command and STOP;
do NOT run it as an in-session `!` bang, which fails outright in IDE-hosted sessions:

```text
All pre-merge checks passed for #<pr_number>.
Run it in a SEPARATE PLAIN TERMINAL outside the IDE, or use the GitHub UI
"Squash and merge" button:

    gh pr merge <pr_number> --squash --match-head-commit <headRefOid>

(<headRefOid> is the 40-hex SHA from Step 1's `RESULT: PASS ... headRefOid=<sha>` line: the
pin makes GitHub refuse the merge if anything was pushed after the oracle vetted that head.)

Do NOT run it as an in-session `! ...` bang: in an IDE-hosted session the bang
shell can fail outright and the merge silently will not happen. Then tell me it
landed (or I can verify) and I'll finish post-merge cleanup.
```

Do not proceed to Step 4 until the merge is confirmed. After the human says it
landed, VERIFY before cleaning up (cleanup on an unmerged PR is wrong):

```bash
state=$(gh pr view $pr_number --json state --jq .state)
echo "PR #$pr_number state: $state"   # expect MERGED
```

If `state` is `MERGED`, continue to Step 4. If not, report the actual state and wait
(the human may still be running it, or branch protection blocked it).

### Step 3b -- marker_active=0 (solo / non-tmux session): merge directly

PIN THE MERGE TO THE HEAD STEP 1 VALIDATED. Between the oracle's PASS and this command a push
can land, and an unpinned merge would squash THAT head - code no gate ever saw. `--match-head-commit`
makes GitHub refuse the merge instead. Take the 40-hex SHA from Step 1's
`RESULT: PASS ... headRefOid=<sha>` line and type BOTH arguments LITERALLY (the floor guard's
`merge_authorized` parser requires bare digits after `gh pr merge` and 40 hex after the flag; it
DENIES `"$pr_number"` / `"$sha"`):

```text
gh pr merge <pr_number> --squash --match-head-commit <headRefOid>
```

A `Head branch was modified` / mismatch error is the pin WORKING: re-run Step 1 against the new
head and only merge if it PASSes again. Never drop the flag to get past it.

If merge fails, stop and explain. Common causes:
- Branch protection rules not met
- Merge conflicts (need rebase)
- Required checks not passing

---

## Step 4 -- Hand off to /post-merge-cleanup

Invoke `/post-merge-cleanup` with the same PR number via the `Skill`
tool (`skill=post-merge-cleanup`, `args=$pr_number`). That skill owns
the full ordered cleanup sequence:

- Worktree removal (its Step 3, `git worktree remove` inline; `cleanup-worktree.sh` is a
  scripted SUPERSET - it also reclaims the `run-paths.sh` run dir and the lint cache - and, when run by hand, is invoked at a resolved LITERAL path per the
  "Helper exec paths" rule in `prep-pr.md`)
- Local + remote branch deletion
- Stale ref pruning
- **Local main update** (the gap this chain closes; the original
  /merge-pr stopped at branch cleanup and left main stale)
- Linked-issue verification (each `Closes #N` reference resolved to
  CLOSED, or flagged OPEN with guidance)

This handoff is mandatory -- not a "do this if you remember." It applies
REGARDLESS OF MERGE METHOD: whether the merge landed via the GitHub UI
"Squash and merge" button, a `gh pr merge` run in a separate terminal,
or any out-of-band / human-merged-without-telling-the-lead path, the
verification and cleanup handoff proceed identically. It is the
sole reason cleanup logic lives in /post-merge-cleanup and not inline
here: a single source of truth that can evolve (e.g. for leased-main
edge cases, idempotent re-runs, or new GitHub API behaviours) without
needing to be kept in sync with a duplicate in this file.

### Re-run safety

`gh pr merge` on an already-merged PR is a no-op ("pull request already
merged") and /post-merge-cleanup is fully idempotent. If a prior
/merge-pr run crashed mid-flight (for instance, between Step 3's merge
and Step 4's cleanup), re-invoking `/merge-pr $pr_number` will finish
the workflow without duplicate effort or errors.

---

## Step 5 -- Summary

The /post-merge-cleanup invocation prints its own detailed cleanup
summary. This step's job is just to confirm the merge itself, and to
acknowledge that cleanup ran:

```text
## Merged

- PR: #$pr_number
- CR status: <verified clean / fallback check / skipped>
- Coverage: <patch_pct>% <threshold_state> | not measured | N/A | NOT RUN (<reason>)
- Commit: <squash merge SHA>
- Post-merge cleanup: see /post-merge-cleanup output above
```

Display "N/A" for Coverage when `--coverage-only` returned `{"status":"none"}`
(no coverage service on the repo) -- a missing coverage signal is not a failure.
Display `NOT RUN (<reason>)` when the Step 1 coverage block reported NOT RUN (helper
missing, non-zero `coverage rc`, or hook-denied) -- advisory, not a merge block, but never
shown as N/A.
When `threshold_state` is `none` (codecov commented but posts no gating
`codecov/patch` check-run), show `<patch_pct>% (advisory-only)` -- also not a failure.
`patch_pct` may be **`null`** even when `status` is `present` -- codecov reports no
percentage at all on a diff with no coverable lines ("Coverage not affected"). Show
"not measured" and print the accompanying `patch_pct_reason`; NEVER render a null as
`0%`, and never interpolate it, which renders the literal `null%`.

THE NULL RULE IS STATE-INDEPENDENT: it binds to `patch_pct` being null, NOT to any
particular `threshold_state`. A null is reachable under `fail` too -- the
`codecov/patch` check-run can conclude `failure` while neither the comment nor the
check-run title states a percentage -- so the `fail` prompt has TWO templates above and
the null one is not optional: print `patch coverage not measured` plus
`patch_pct_reason` rather than `patch coverage <pct>%`. Scoping the rule to `none` alone
lets the display defect back in through the one state the rule does not cover. A fabricated zero reads as a catastrophic coverage failure that did not happen,
which is the defect #316 fixed at the source -- do not reintroduce it at the display
layer. `patch_pct_source` names which authority supplied the number (`comment`, the more
precise reading, or `check_run`, the fallback when codecov's 100%-coverage wording
omits the percentage line). Only ONE source is ever reported -- the comment wins
whenever it carries the number -- so the field is diagnostic context for a surprising
reading, not something to surface routinely.
