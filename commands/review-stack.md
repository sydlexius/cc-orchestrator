---
description: "Check all PRs in a stack for pending bot reviews, then triage/fix/reply in dependency order"
argument-hint: "[PR numbers (e.g. 32-36 or 32,33,35) -- defaults to auto-detect from current branch]"
allowed-tools: ["Bash", "Glob", "Grep", "Read", "Edit", "Write", "Agent", "Task", "mcp__gortex__explore", "mcp__gortex__search", "mcp__gortex__read", "mcp__gortex__relations", "mcp__gortex__trace", "mcp__gortex__analyze", "mcp__gortex__recall", "mcp__gortex__capabilities", "mcp__gortex__workspace", "mcp__gortex__change"]
---

# Review Stack

CODE INSPECTION (#585): for indexed source prefer the read-only Gortex graph tools (`mcp__gortex__explore`/`search`/`read`/`relations`/`trace`/`change`) over Read/Grep/Glob; fall back to native tools if Gortex is unavailable and say so. When working in a worktree, pass `view:{kind:"worktree",path:"<absolute worktree path>"}` and, beside it (not inside it), `require_exact:true` on every Gortex call that accepts `view` (the session follows the directory it was spawned in); for claims about callers, implementers, impact, or tests also pass `require_fresh:true` (top level), and if it is refused or the result is not marked fresh, confirm the claim with native reads and searches. If a call is refused, use native tools on that worktree (absolute paths or `git -C <absolute worktree path>`). Never start, track, or reconfigure the Gortex daemon.

Find all PRs in a stack that have pending bot reviews, then process them in
dependency order using `/handle-review` discipline. Fixes cascade: after fixing a
base PR, restack before handling the next PR up the chain.

**Arguments (optional):** "$ARGUMENTS"

**Special arguments:**
- `--clear`: Clear the session breadcrumb file and exit. Use at the start of a new
  working session to reset state from previous sessions.
- `--list`: Show the contents of the session breadcrumb file (unique, still-open PRs)
  without processing any reviews. Useful to see what would be reviewed.

```bash
# Derive a per-repo breadcrumb path so the command is not tied to any one repo.
REPO_NAME="$(basename "$(git remote get-url origin 2>/dev/null)" .git)"
REPO_NAME="${REPO_NAME:-$(basename "$PWD")}"
SESSION_PRS_FILE="/tmp/${REPO_NAME}-session-prs.txt"

if [ "$ARGUMENTS" = "--clear" ]; then
  rm -f "$SESSION_PRS_FILE"
  echo "Session PR breadcrumbs cleared."
  exit
fi

if [ "$ARGUMENTS" = "--list" ]; then
  if [ -f "$SESSION_PRS_FILE" ]; then
    echo "Session PRs:"
    sort -un "$SESSION_PRS_FILE"
  else
    echo "No session PRs recorded."
  fi
  exit
fi
```

**Parallelism strategy:** Data gathering (poll, fetch, pre-triage) is parallelized
across PRs using one agent per PR. (In a marker-active ORCHESTRATE session with LIVE teammates, name these agents and let them run async instead - a foreground Agent blocks the lead console, and the steer hook WARNs on it (#231); in a mode that can prompt, get every call allowed before you dispatch. Solo, the permission mode decides: background in auto mode; in a mode that can prompt, foreground unless every call is already allowed. Wait for every agent before the next step.) Fixing is serial because base PR fixes cascade into
dependent PRs via rebase.

---

## Step 0 -- Resolve helper paths (once, before any other step)

This command calls several bundled helpers many times, so instead of a per-call detection chain
it resolves them ONCE here. The block only TESTS and PRINTS - it executes nothing:

```bash
for h in patch-coverage.sh pr-read-comments.sh pr-unreplied-comments.sh reply-comment.sh; do
  if [ -f "scripts/$h" ] && jq -e '.name == "orchestrate"' .claude-plugin/plugin.json >/dev/null 2>&1; then echo "$h -> scripts/$h"
  elif [ -f '${CLAUDE_PLUGIN_ROOT}/scripts/'"$h" ]; then echo "$h -> "'${CLAUDE_PLUGIN_ROOT}/scripts/'"$h"
  elif [ -f ~/.claude/scripts/"$h" ]; then echo "$h -> ~/.claude/scripts/$h"
  else echo "$h -> NOT FOUND"; fi
done
```

`patch-coverage.sh` is resolved here because a fix round that touches a failing `codecov/patch`
status estimates coverage the `/handle-review` way ("Estimating patch coverage (do not hand-roll)"),
which runs `HELPER_DIR/patch-coverage.sh`; a `NOT FOUND` there is a coverage NOT RUN, never a pass.

Every later block writes a helper as `HELPER_DIR/<name>`. **Before running any such block, replace
`HELPER_DIR/<name>` with the LITERAL path printed above for that name** (e.g.
`bash ~/.claude/scripts/reply-comment.sh ...`). Never store the path in a variable and execute the
variable, and never wrap the call in `sh -c`/`eval`: a PreToolUse safety hook denies an
interpreter whose script path it cannot read statically (the "Helper exec paths" rule in
`prep-pr.md`). The same literal paths go into any subagent prompt this command spawns - a prompt
is never substituted. A helper printed as `NOT FOUND` means that step cannot run: say so, and do
not improvise a replacement. A hook DENYING a helper call is `NOT RUN (denied by hook: <reason>)`,
never an empty result (the **Hook-denied gate command** rule in `prep-pr.md`); a gate step
(the merge-readiness or unreplied-count checks) STOPS on it.

**Shell variables.** Command ARGUMENTS in the fenced blocks below are quoted variables, never
bare `<placeholder>` tokens (an unquoted `<x>` is a shell REDIRECTION, so the block fails to
parse or the helper gets missing arguments). Set the ones a block uses in the same Bash call
first: `pr_number` (the PR being worked), `repo` (Step 1), `comment_id` (one inline comment
id), `comment_ids` (a bash array, e.g. `comment_ids=(123 456)`), `file_path` + `line_number`
(the anchor for a 4-arg reply), `changed_files` (a bash array of the files this round changed, Step 4e), `branch_name` / `next_branch` / `fixed_branch` (Step 4b /
restack). The same names go into each per-PR agent prompt. `<...>` inside a QUOTED reply text is
prose to fill in, not an argument.

Why not `${CLAUDE_PLUGIN_ROOT}` directly: Claude Code substitutes that token only when this
command loads as `/orchestrate:*`. Loaded through a `~/.claude/commands/<name>.md` symlink (a
supported install) it stays literal, and the safety hook denies it unquoted or double-quoted.
The `scripts/<name>` leg is printed only inside cc-orchestrator itself (the `plugin.json` name
check); in any other repo a same-named `scripts/<name>` is that repo's own script and is never used.

---

## Step 1 -- Identify the stack

This step runs first because all subsequent parallel work depends on knowing the PR list.

Resolve `repo` and `me`:

```bash
repo=$(gh repo view --json nameWithOwner --jq .nameWithOwner)
me=$(gh api user --jq .login)
```

### Option A: Explicit PR numbers

If `$ARGUMENTS` contains numbers (e.g. `32-36`, `32,33,35`, or `32 33 35`):
- Parse into a list of PR numbers
- `32-36` means PRs 32, 33, 34, 35, 36
- `32,33,35` or `32 33 35` means those specific PRs

### Option B: Graphite auto-detect

If `$ARGUMENTS` is empty and `gt` is available:

```bash
command -v gt >/dev/null 2>&1 && gt log short 2>/dev/null
```

If Graphite outputs a stack, extract PR numbers from its output.

### Option C: Session breadcrumb file (default)

If `$ARGUMENTS` is empty and Graphite is unavailable, read PR numbers from the
session breadcrumb file. Other skills (`/prep-pr`, `/handle-review`) append PR
numbers to this file as they push PRs, so it tracks exactly what was worked on.

```bash
REPO_NAME="$(basename "$(git remote get-url origin 2>/dev/null)" .git)"
REPO_NAME="${REPO_NAME:-$(basename "$PWD")}"
SESSION_PRS_FILE="/tmp/${REPO_NAME}-session-prs.txt"

if [ -f "$SESSION_PRS_FILE" ]; then
  # Read unique PR numbers, filter to still-open PRs
  session_numbers="$(sort -u "$SESSION_PRS_FILE")"
  open_prs="$(gh pr list --state open --json number,baseRefName,headRefName)"
  # Intersect: keep only PRs that are both in the file and still open
fi
```

Filter `open_prs` to those whose `number` appears in `session_numbers`.
Sort in dependency order (base PRs first, using the base->head chain).

If the breadcrumb file is missing or empty, or the intersection yields nothing,
fall back to the current branch's PR and its chain:

```bash
current_pr=$(gh pr view --json number,baseRefName,headRefName \
  --jq '{number, base: .baseRefName, head: .headRefName}')
```

Walk UP: check if the base branch also has an open PR, repeat until `main`/`master`.
Walk DOWN: check if any other open PR uses the current branch as its base.

If still no PRs found, stop: "No session PRs detected. Pass PR numbers explicitly: `/review-stack 32-36`"

Save the original branch name so you can return to it at the end.

---

## Step 2 -- Parallel: poll readiness, fetch comments

After identifying the stack, launch **one Agent per PR** in a single message
(all agents in parallel). Each agent performs the full data-gathering pipeline for its PR. (In a marker-active ORCHESTRATE session with LIVE teammates, name these agents and let them run async instead - a foreground Agent blocks the lead console, and the steer hook WARNs on it (#231); in a mode that can prompt, get every call allowed before you dispatch. Solo, the permission mode decides: background in auto mode; in a mode that can prompt, foreground unless every call is already allowed. Wait for every agent before the next step.)

### Agent prompt template (one per PR)

Each agent receives this task:

> You are gathering bot review data for PR #<number> in repo <repo>.
>
> **Step A -- NEVER trigger a CodeRabbit review.**
>
> Triggering a CR review is the maintainer's exclusive purview; this command
> must never post `@coderabbitai review` (or invoke any CR-trigger). CR
> auto-review is OFF org-wide, so CR is opt-in/maintainer-allocated -- a stacked
> PR with no CR review is a normal state, not something to fix. **Codoki**
> (`codoki-pr-intelligence[bot]`) is NOT IN SERVICE (subscription lapsed
> 2026-07-12): it auto-reviews nothing, and this command must never post
> `@codoki`. Poll for and triage whatever reviews already exist, and say
> nothing about CR availability.
>
> **Step B -- Poll for review readiness (geometric cooldown):**
> Poll at 15s, 30s, 60s, 120s intervals. At each interval, with `pr_number` set to
> this PR's number, check:
>
> ```bash
> # Full per-leg block (not HELPER_DIR/): this is a GATE. A missing/unsubstituted helper exits
> # 127 with an EMPTY capture, and an empty capture must never read as 0 / "stable".
> if [ -f scripts/pr-unreplied-comments.sh ] && jq -e '.name == "orchestrate"' .claude-plugin/plugin.json >/dev/null 2>&1; then leg=repo
> elif [ -f '${CLAUDE_PLUGIN_ROOT}/scripts/pr-unreplied-comments.sh' ]; then leg=plugin
> elif [ -f ~/.claude/scripts/pr-unreplied-comments.sh ]; then leg=stable
> else leg=none; fi
> pending=""; unreplied=""; p_rc=127; u_rc=127
> [ "$leg" = repo ]   && { pending=$(bash scripts/pr-unreplied-comments.sh --pending-only "$pr_number"); p_rc=$?; }
> [ "$leg" = repo ]   && { unreplied=$(bash scripts/pr-unreplied-comments.sh --count-only "$pr_number"); u_rc=$?; }
> [ "$leg" = plugin ] && { pending=$(bash '${CLAUDE_PLUGIN_ROOT}/scripts/pr-unreplied-comments.sh' --pending-only "$pr_number"); p_rc=$?; }
> [ "$leg" = plugin ] && { unreplied=$(bash '${CLAUDE_PLUGIN_ROOT}/scripts/pr-unreplied-comments.sh' --count-only "$pr_number"); u_rc=$?; }
> [ "$leg" = stable ] && { pending=$(bash ~/.claude/scripts/pr-unreplied-comments.sh --pending-only "$pr_number"); p_rc=$?; }
> [ "$leg" = stable ] && { unreplied=$(bash ~/.claude/scripts/pr-unreplied-comments.sh --count-only "$pr_number"); u_rc=$?; }
> if [ "$p_rc" -ne 0 ] || [ "$u_rc" -ne 0 ] || [ -z "$pending" ] || [ -z "$unreplied" ]; then
>   echo "readiness: NOT RUN (leg=$leg p_rc=$p_rc u_rc=$u_rc pending='$pending' unreplied='$unreplied') -> NOT ready"
> else
>   echo "readiness: pending=$pending unreplied=$unreplied"
> fi
> ```
>
> An empty count means NOT RUN, never 0: a `readiness: NOT RUN` line (helper missing, non-zero
> exit, hook-denied, or an empty capture) is NOT ready - fail toward not-ready, never toward
> "stable". It does not count as one of the consecutive polls. If it says `leg=none`, the
> helper is MISSING and will not appear between polls: STOP now and report NOT RUN.
>
> Ready when `pending == 0` AND `unreplied` count matches the previous check.
> If not stable after 4 polls, report the PR as WAITING with details.
>
> **Step C -- Fetch all unreplied bot comments (overview then full bodies):**
>
> ```bash
> bash HELPER_DIR/pr-unreplied-comments.sh "$pr_number"
> bash HELPER_DIR/pr-read-comments.sh "$pr_number"
> bash HELPER_DIR/pr-read-comments.sh --reviews "$pr_number"
> ```
>
> For specific comment IDs only:
>
> ```bash
> bash HELPER_DIR/pr-read-comments.sh "$pr_number" "${comment_ids[@]}"
> ```
>
> **Return format:**
>
> ```text
> PR: #<number>
> Branch: <head_branch>
> Status: NEEDS WORK / WAITING / CLEAN / NO REVIEWS
> Unreplied comments: <count>
> CHANGES_REQUESTED reviews: <count>
> Coverage: <patch_pct>% (<threshold_state>) | none
> Comments:
> - id: <id>, user: <login>, path: <path>, line: <line>, commit: <sha>, stale: <true/false>, body: <full body>
> - ...
> ```

**Bot identity notes (important -- include in each agent prompt):**
- CodeRabbit reviews: `coderabbitai[bot]`
- Codoki reviews: `codoki-pr-intelligence[bot]` -- NOT IN SERVICE; only a LEGACY
  review on an older PR can exist. If one does: COMMENTED reviews with an EMPTY
  review body; all findings are inline comments + a `### Codoki PR Review`
  issue-comment summary, so never infer "no findings" from its review state.
- Codecov (`codecov[bot]`) is NOT a reviewer -- skip it in the unreplied flow.
  Instead, capture the coverage advisory separately:

  ```bash
  bash HELPER_DIR/pr-unreplied-comments.sh --coverage-only "$pr_number" "$repo"
  ```

  Returns a JSON object with `status`, `patch_pct`, `patch_pct_source`,
  `patch_pct_reason`, `threshold_state` (`pass`/`fail`/`none`), `report_url`.
  Include `patch_pct` and `threshold_state` in the agent's return payload under a
  `Coverage:` field, rendered as `<patch_pct>% (<threshold_state>)`,
  `not measured (<threshold_state>)`, or `N/A`.

  **A `null` `patch_pct` is not a zero.** Codecov states no percentage on a diff
  with no coverable lines, so `status: "present"` can carry `patch_pct: null` plus
  a `patch_pct_reason`. Report that as `not measured`, never as `0%` -- rendering it
  as a number invents a catastrophic coverage failure (#316).

  **Self-skip when no coverage service is active.** If `--coverage-only`
  returns `{"status":"none"}` (no codecov comment on the PR, e.g. a repo with
  no codecov integration), report the Coverage field as `N/A` and treat it as
  a SKIP -- not a failure and not a NEEDS WORK trigger.

**Skip the cooldown** if the user explicitly says reviews are done or asks to proceed
immediately. In that case, skip Step B in the agent prompt and go straight to Step C.

### After all agents return

Collect results from all agents into a unified status table:

```text
| PR   | Branch              | Status     | Unreplied | CR blocked? | Coverage   |
|------|---------------------|------------|-----------|-------------|------------|
| #32  | feat/32-foo         | NEEDS WORK | 3         | Yes         | 92% pass   |
| #33  | feat/33-bar         | CLEAN      | 0         | No          | 78% fail   |
| #34  | feat/34-baz         | WAITING    | ?         | --          | none       |
```

The Coverage column surfaces codecov's patch % plus threshold state, or `N/A`
when `--coverage-only` returned `{"status":"none"}` (no coverage service on the
repo). A `fail` state does NOT automatically move the PR into NEEDS WORK --
coverage regressions are policy signals, not review comments. An `N/A` is a
self-skip, never a blocker. Flag fails to the user in the triage confirmation
(Step 3) so they can decide whether to add tests or accept the patch coverage.

If any PRs are WAITING, report which bots are still pending and ask:
"N PRs still waiting for reviews. Proceed with available reviews, or keep waiting?"

If no PRs need work, say: "All PRs in the stack are clean. Nothing to do." and stop.

---

## Step 3 -- Parallel: pre-triage analysis

For each PR with status `NEEDS WORK`, launch **one Agent per PR** in a single
message to pre-compute the triage. These agents run in parallel. (In a marker-active ORCHESTRATE session with LIVE teammates, name these agents and let them run async instead - a foreground Agent blocks the lead console, and the steer hook WARNs on it (#231); in a mode that can prompt, get every call allowed before you dispatch. Solo, the permission mode decides: background in auto mode; in a mode that can prompt, foreground unless every call is already allowed. Wait for every agent before the next step.)

### Agent prompt template (one per PR)

Each agent receives:

> You are pre-triaging bot review comments for PR #<number> in repo <repo>.
> The PR is on branch <branch>. Here are the unreplied bot comments:
>
> <paste all comments from Step 2 agent output for this PR>
>
> The full PR stack is: <list all PR numbers in dependency order>
> This PR is at position <N> in the stack.
>
> For each comment, read the relevant source code and assign a category:
>
> | Category | Description | Default action |
> |----------|-------------|----------------|
> | **spec-drift** | Generated/spec artifact out of sync with implementation (e.g. an OpenAPI spec, a generated client, a checked-in schema) | Fix now |
> | **error-handling** | Missing error check, raw error in response, swallowed error | Fix now |
> | **test-gap** | Missing test, untested edge case, data race in test | Fix now |
> | **rename-incomplete** | Old name still referenced somewhere | Fix now (batch) |
> | **style** | Formatting, naming, comment wording | Fix now |
> | **false-positive** | Incorrect or inapplicable suggestion | Rebut |
> | **stacked-pr-repeat** | Flags "dead/unused" code wired in a later PR in the stack | Dismiss |
> | **architectural** | Requires design change beyond this PR's scope | Defer (must justify) |
>
> **Stacked PR repeats:** Comments flagging code as "dead" or "unused" when it is
> wired in by a later PR (#<later_pr_numbers>) should be categorized as
> `stacked-pr-repeat`. Note which PR wires it in.
>
> **Stale-diff check:** If ALL comments have `stale: true`, note that this PR is a
> candidate for the stale-diff fast path (batch reply "already fixed in HEAD").
>
> **Grouping:** If multiple comments share the same root cause (e.g., "rename X" at
> lines 50, 120, and 200), group them as a single fix item.
>
> **Return format:**
>
> ```text
> PR: #<number>
> Stale-diff fast path: yes/no
>
> | # | Category | File:Line | Commit | Stale? | Summary | Action | Group |
> |---|----------|-----------|--------|--------|---------|--------|-------|
> | 1 | spec-drift | schema.json:45 | abc1234 | no | Missing "aliases" field in spec | Fix now | -- |
> | 2 | error-handling | worker.py:92 | abc1234 | no | Raw error string in response | Fix now | -- |
> | 3 | false-positive | image.sh:300 | def5678 | yes | Suggests unnecessary nil check | Rebut | -- |
>
> Fix items: <count>
> Rebut items: <count>
> Dismiss items: <count>
> Defer items: <count>
> ```
>
> Do NOT make any code changes. This is analysis only.

### After all triage agents return

Merge the triage results into a combined view. Present to the user:

```text
## Pre-triage results

### PR #32 (3 comments)
| # | Category | File:Line | Summary | Action |
|---|----------|-----------|---------|--------|
| 1 | ... | ... | ... | Fix now |
...

### PR #33 (1 comment)
...

Process N PRs that need work? (yes / pick specific PRs / skip)
```

Ask the user to confirm or adjust using selectable choices:
- "Looks good, proceed with fixes"
- "Adjust category for comment N on PR #X"
- "Show me more context for comment N on PR #X"

Wait for confirmation before proceeding to fixes.

---

## Step 4 -- Serial: fix PRs in dependency order

For each PR that `NEEDS WORK`, in dependency order (base PR first):

### 4a. Stale-diff fast path

If the pre-triage flagged this PR as stale-diff-fast-path eligible (all comments are
stale), offer the fast path:

"All N comments on PR #X target commit XXXX (HEAD is YYYY). Batch-reply all as
'already fixed in HEAD'?"

If confirmed, skip to Step 4f (reply) with `<mention>Already addressed in HEAD.` for each comment (4f says how to fill in `<mention>`).

### 4b. Switch to the PR's branch

```bash
git checkout "$branch_name"
git pull --rebase origin "$branch_name"
```

### 4c. Execute fixes

Using the pre-computed triage (no need to re-analyze), for each "Fix now" item:
1. Read the relevant file and understand the surrounding context
2. Make the fix
3. Track what was changed for the reply

For each "Fix now (batch)" group:
1. Find ALL instances across the codebase (not just the lines flagged)
2. Fix all instances in one pass

For each "Defer" item:
1. Create a tracking issue using the `task` template
2. Note the issue number for the reply

**Do not commit between fixes.** Make all changes first, then commit once.

### 4d. Run verification (delegate to gate-runner)

Run the target repo's own gates by delegating to the bundled `gate-runner.py`
(it reads the repo's `.gates.toml`, or falls back through the umbrella ->
CLAUDE.md `## Gates` -> language-basics -> warn-and-proceed chain), the same
runner `/prep-pr` Step 2 uses -- one source of truth, no per-stack detection
re-implemented here:

```bash
# Literal helper path in every leg (the "Helper exec paths" rule in prep-pr.md): repo-local ONLY
# inside cc-orchestrator itself, else the plugin copy, else the deployed copy. No runner on any
# leg = `gate: NOT RUN`, gate_rc=2, treated as a FAILED gate (fail closed, never a pass).
if [ -f scripts/gate-runner.py ] && jq -e '.name == "orchestrate"' .claude-plugin/plugin.json >/dev/null 2>&1; then leg=repo
elif [ -f '${CLAUDE_PLUGIN_ROOT}/scripts/gate-runner.py' ]; then leg=plugin
elif [ -f ~/.claude/scripts/gate-runner.py ]; then leg=stable
else leg=none; fi
gate_rc=2
[ "$leg" = repo ]   && { python3 scripts/gate-runner.py; gate_rc=$?; }
[ "$leg" = plugin ] && { python3 '${CLAUDE_PLUGIN_ROOT}/scripts/gate-runner.py'; gate_rc=$?; }
[ "$leg" = stable ] && { python3 ~/.claude/scripts/gate-runner.py; gate_rc=$?; }
[ "$leg" = none ]   && echo "gate: NOT RUN (gate-runner.py not found on any leg: repo/plugin/deployed)" >&2
[ "$gate_rc" = 75 ] && echo "gate: NOT RUN (gate_rc=75; the runner's own line above says why) - re-run this block ONCE, then stop and report; never \"fix\" it" >&2
echo "gate_rc=$gate_rc leg=$leg"
(exit "$gate_rc")
```

**Machine gate pool (the rule is in `prep-pr.md`, "Machine gate pool").** First run
`grep -Eq '^[[:blank:]]*budget[[:blank:]]*=' ~/.claude/gate-queue/config.toml 2>/dev/null && echo pool=on || echo pool=off`.
On `pool=on` run the block above in the background and read `gate_rc=` from its output.

*Illustrative -- this repo's gates (from its `.gates.toml`):* `shellcheck` on
the shell scripts, `ruff check --select F,E741` on the `.py` files, the
guard/steer self-tests, and the `python3 test-*.py` harnesses. Another target
repo declares a different set (or relies on the fallback chain).

If `gate_rc` is 75 the gate did NOT RUN (the runner's own line above says why): fix
nothing, re-run the block ONCE, then stop and report a second 75 to the maintainer, never
loop. Exit 130 is NOT RUN only when the output carries
`gate-runner: NOT RUN - interrupted while waiting for a gate slot`; without that line the gate
may have started and been interrupted, so never infer NOT RUN from a missing step line. If `gate_rc` is any
other non-zero value, fix the failures before proceeding. A `gate: NOT RUN` line (no
runner found on any leg) is a FAILED gate, not a skip: stop and report it.

If the repo uses templ and any `.templ` files were changed (self-skip when no
`.templ` files exist), regenerate:

```bash
if compgen -G '*.templ' >/dev/null 2>&1 || git ls-files '*.templ' | grep -q .; then
  templ generate
fi
```

### 4e. Commit

```bash
git add -- "${changed_files[@]}"   # the specific files this round changed
git commit -m "address PR review feedback

- <one-line summary per fix>

Co-Authored-By: Claude Opus 4.8 (1M context) <noreply@anthropic.com>"
```

### 4f. Reply to all comments in batch

**CodeRabbit findings: start the reply with `@coderabbitai`.** Every template below starts with
`<mention>`: replace it with `@coderabbitai ` (with the space) for a CodeRabbit finding, for example
`@coderabbitai Fixed in <sha>. <what changed>.`, and delete it for anyone else, because a reply to
any other reviewer never mentions CodeRabbit. Without the mention CodeRabbit can confirm the fix and
still leave the thread open. Follow it directly with the template text, never with a command word
such as `review`, which could start a review. One form has no `<mention>`: `reply-comment.sh
--review` adds the mention itself and refuses a body that has one.

**CRITICAL -- two reply forms, never mix them up:**

- `reply_type: "inline"` comments (inline diff annotations) -- use the **3-arg form**:

  ```bash
  bash HELPER_DIR/reply-comment.sh "$pr_number" "$comment_id" '<mention><text>'
  ```

  This posts a threaded reply under the code annotation.

- `reply_type: "top-level"` comments (review body summaries, issue-level) -- these are
  review object IDs, NOT inline comment IDs. The `pulls/comments/{id}/replies` endpoint
  will 404 for them. **Do NOT pass them to the 3-arg form.**

**For inline comments only -- use 3-arg form:**

Fix now:

```bash
bash HELPER_DIR/reply-comment.sh "$pr_number" "$comment_id" '<mention>Fixed in <short-sha>.'
```

Rebut:

```bash
bash HELPER_DIR/reply-comment.sh "$pr_number" "$comment_id" '<mention><evidence-based rebuttal>'
```

Stacked-PR repeat:

```bash
bash HELPER_DIR/reply-comment.sh "$pr_number" "$comment_id" '<mention>This is wired in PR #<later_pr>. Per-PR review limitation on stacked PRs.'
```

Defer:

```bash
bash HELPER_DIR/reply-comment.sh "$pr_number" "$comment_id" '<mention>Tracked in #<issue-number>. Requires <brief justification for deferral>.'
```

**For review body IDs (reply_type: "top-level") -- use the 4-arg form:**

Review body IDs are review objects (from the reviews API), not inline comment
IDs. The 3-arg form of `reply-comment.sh` will 404 for them. The old
workaround -- a consolidated top-level PR comment -- is blocked by the
no-toplevel-summaries hook and produces Conversation-tab noise anyway.

**Preferred path:** post an inline review comment anchored to the line your
fix touched (or a nearby in-diff line for rebuttals) using the 4-arg form:

```bash
bash HELPER_DIR/reply-comment.sh "$pr_number" \
  --file "$file_path" --line "$line_number" \
  '<mention><reply text>'
```

The helper auto-resolves PR HEAD SHA, defaults `--side RIGHT`, and errors
cleanly if `--file` / `--line` aren't paired.

Per-category pattern (anchor each to the relevant file:line in the diff):

- **spec-drift / error-handling / test-gap (fixed)**:
  `'<mention>Fixed in <short-sha>.'`
- **rename-incomplete (batch)**: anchor to one representative fix line:
  `'<mention>Fixed in <short-sha> across <N> call sites.'`
- **false-positive**: anchor to the referenced line (or nearest in-diff
  line in the same file) with the rebuttal.
- **stacked-pr-repeat**:
  `'<mention>Wired in PR #<later_pr>. Per-PR review limitation on stacked PRs.'`
- **defer**:
  `'<mention>Tracking in #<issue>. <one-line justification>.'`

**Skip the inline reply entirely** when ALL review body findings in this PR
are bug/spec-drift/test-gap addressed by the commit. The commit message
carries the record, `@coderabbitai resolve` sweeps CR's internal tracking,
and an extra inline comment adds no signal.

**Never post a top-level PR comment for dispositions.** The
no-toplevel-summaries hook blocks it. If a review body finding references a
file that is not in the PR's diff at all (rare), the inline API will reject
the `--line`; do not fall back to top-level -- rely on the commit message
plus `@coderabbitai resolve` and note the unthreaded finding in the Step 6
summary.

### 4g. Push

```bash
git push
```

After a successful push, record the PR number in the session breadcrumb file:

```bash
REPO_NAME="$(basename "$(git remote get-url origin 2>/dev/null)" .git)"
REPO_NAME="${REPO_NAME:-$(basename "$PWD")}"
SESSION_PRS_FILE="/tmp/${REPO_NAME}-session-prs.txt"
echo "$pr_number" >> "$SESSION_PRS_FILE"
```

### 4h. Cascade check

After pushing fixes to a base PR, ask:

```text
Fixes pushed to #32. This may affect PRs higher in the stack.
Restack now? (yes / no / check first)
```

If yes:

```bash
# Without Graphite (manual rebase chain):
git checkout "$next_branch"
git rebase "$fixed_branch"
# ... repeat up the chain
```

If rebase conflicts occur, stop and report them. Do not force-resolve conflicts.

**Important:** If a restack changes code that was pre-triaged in Step 3, the triage
for affected PRs may be stale. After restacking, re-check whether pre-triaged comments
still apply to the rebased code. If a comment's target file/line shifted significantly,
note this during the fix phase and adjust.

### 4i. Move to next PR

After restacking (or skipping it), continue to the next PR that needs work.

---

## Step 5 -- Summary

```text
## Stack review complete

| PR   | Fixed | Dismissed | Rebut | Deferred | Pushed |
|------|-------|-----------|-------|----------|--------|
| #32  | 2     | 1         | 0     | 0        | abc123 |
| #33  | 1     | 0         | 0     | 0        | def456 |

Parallelism: Steps 2-3 ran N agents concurrently (data gathering + pre-triage).
Step 4 ran serially in dependency order (cascade constraint).

This is the Way.
```

---

## Important rules

- **Dependency order is mandatory for fixes.** Always fix base PRs before their dependents.
- **Data gathering and triage are parallelized.** Launch all agents in a single message.
- **One commit per PR.** All fixes for a single PR go in one commit.
- **Commit first, reply with SHA, then push.** Same as `/handle-review`.
- **Never force-push** unless the user explicitly asks.
- **Never skip the triage confirmation** for genuinely new comments.
- **Auto-dismiss obvious cross-stack repeats** without asking (e.g. "dead code" that's wired in a later PR).
- **If a restack fails with conflicts,** stop and report. Don't auto-resolve.
- **If a restack invalidates pre-triage,** note it during the fix phase and adjust.
- **After the push, expect no re-review from Codoki (not in service) or CodeRabbit (auto-review OFF); Greptile, where installed, still may.** Say nothing about CR availability in the summary.
- **Save the original branch** so you can return to it at the end.
