---
description: "Triage open bot PR review comments, fix everything in one pass, reply in batch, push once"
argument-hint: "[PR number -- defaults to current branch's PR]"
allowed-tools: ["Bash", "Glob", "Grep", "Read", "Edit", "Write", "Agent", "Task", "mcp__gortex__explore", "mcp__gortex__search", "mcp__gortex__read", "mcp__gortex__relations", "mcp__gortex__trace", "mcp__gortex__analyze", "mcp__gortex__recall", "mcp__gortex__capabilities", "mcp__gortex__workspace", "mcp__gortex__change"]
---

# Handle PR Review

CODE INSPECTION (#585): for indexed source prefer the read-only Gortex graph tools (`mcp__gortex__explore`/`search`/`read`/`relations`/`trace`/`change`) over Read/Grep/Glob; fall back to native tools if Gortex is unavailable and say so. When working in a worktree, pass `view:{kind:"worktree",path:"<absolute worktree path>"}` and, beside it (not inside it), `require_exact:true` on every Gortex call that accepts `view` (the session follows the directory it was spawned in); for claims about callers, implementers, impact, or tests also pass `require_fresh:true` (top level), and if it is refused or the result is not marked fresh, confirm the claim with native reads and searches. If a call is refused, use native tools on that worktree (absolute paths or `git -C <absolute worktree path>`). Never start, track, or reconfigure the Gortex daemon.

Resolve all open bot review comments in a single pass. The invariant: **one push,
after all fixes are complete**. Never push per-comment.

This command targets bot reviewer comments (logins ending with `[bot]`). For human
reviewer comments, apply the same triage and fix discipline manually.

**Which reviewers to expect.** **Codoki**
(`codoki-pr-intelligence[bot]`) is **NOT IN SERVICE** (subscription lapsed
2026-07-12) -- it reviews nothing and is never triggered; never post `@codoki`.
With Codoki gone and CR auto-review OFF, the only bot that may still post
UNPROMPTED is **Greptile** (where installed) -- keep waiting for it (see below).
A Codoki thread on an older PR is a LEGACY finding: triage, reply and resolve it
like any other bot's. **CodeRabbit** is **opt-in / maintainer-allocated**:
org-wide CR auto-review is OFF, so a CR review exists only when the maintainer has
already triggered one. This command NEVER triggers a CR pass (see Step 1.25); a
missing CR review is a normal state, not a problem to fix.

**Codecov** (`codecov[bot]`) is **not** treated as a reviewer bot by this command.
This applies only when codecov is active on the target repo; a repo with no
coverage service posts no such comments and the whole coverage path is a no-op.
When present, codecov posts coverage summaries as issue-level comments that have
no threaded-reply surface and require no reply. The helper script surfaces them
as an informational "Coverage advisory" -- see Step 2.

**Greptile** (`greptile-apps[bot]`) IS treated as a reviewer bot here. It posts a
single COMMENTED review ~20 min AFTER CodeRabbit APPROVES (well after CR has
gone quiet) and its inline findings carry actionable P1/P2 badges that need the
same triage + reply discipline as CR findings. The wait loop in Step 1.5 polls
for Greptile via the same `pr-unreplied-comments.sh` script (its BOT_LOGIN_FILTER
includes greptile-apps[bot]); the `pr-watch.sh` quiet-period gate also covers
Greptile so /pr-watch never settles before Greptile's review lands.

**Codoki** (`codoki-pr-intelligence[bot]`) is NOT IN SERVICE, so it posts nothing
new; the handling below applies ONLY to a LEGACY Codoki review on an older PR. It
posts COMMENTED reviews whose review *body is empty* -- every finding lives in
inline comments plus a single `### Codoki PR Review` issue-comment summary
(severity-tagged Medium/High table). Because the review body is blank, an
APPROVED/COMMENTED state tells you nothing; you MUST read its inline + issue
comments. It is covered by the same `pr-unreplied-comments.sh` BOT_LOGIN_FILTER
and the `pr-watch.sh` quiet-period gate. Its inline threads resolve via GraphQL
(see the resolve section below), not a slash command.

**PR number (optional):** "$ARGUMENTS"

---

## Step 0 -- Resolve helper paths (once, before any other step)

This command calls several bundled helpers many times, so instead of a per-call detection chain
it resolves them ONCE here. The block only TESTS and PRINTS - it executes nothing:

```bash
for h in patch-coverage.sh pr-codeql-autofixes.sh pr-read-comments.sh pr-unreplied-comments.sh reply-comment.sh resolve-threads.sh; do
  if [ -f "scripts/$h" ] && jq -e '.name == "orchestrate"' .claude-plugin/plugin.json >/dev/null 2>&1; then echo "$h -> scripts/$h"
  elif [ -f '${CLAUDE_PLUGIN_ROOT}/scripts/'"$h" ]; then echo "$h -> "'${CLAUDE_PLUGIN_ROOT}/scripts/'"$h"
  elif [ -f ~/.claude/scripts/"$h" ]; then echo "$h -> ~/.claude/scripts/$h"
  else echo "$h -> NOT FOUND"; fi
done
```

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
first: `pr_number` (Step 1), `comment_id` (one inline comment id), `comment_ids` (a bash array
of comment ids, e.g. `comment_ids=(123 456)`), `review_id` (a review-body id). `<...>` inside a
QUOTED reply text is prose to fill in, not an argument.

Why not `${CLAUDE_PLUGIN_ROOT}` directly: Claude Code substitutes that token only when this
command loads as `/orchestrate:*`. Loaded through a `~/.claude/commands/<name>.md` symlink (a
supported install) it stays literal, and the safety hook denies it unquoted or double-quoted.
The `scripts/<name>` leg is printed only inside cc-orchestrator itself (the `plugin.json` name
check); in any other repo a same-named `scripts/<name>` is that repo's own script and is never used.

---

## Step 1 -- Identify the PR

Resolve `pr_number` and `repo`:

```bash
repo=$(gh repo view --json nameWithOwner --jq .nameWithOwner)
me=$(gh api user --jq .login)
```

If `$ARGUMENTS` is a number, use it directly:

```bash
pr_number="$ARGUMENTS"
```

Otherwise detect from the current branch:

```bash
pr_number=$(gh pr view --json number --jq .number)
```

Print the PR URL for confirmation:

```bash
gh pr view "$pr_number" --json url --jq .url
```

If no PR found, stop: "No open PR found for this branch."

---

## Step 1.25 -- Determine whether CodeRabbit is expected (NEVER trigger it)

**Triggering a CodeRabbit review is the maintainer's exclusive purview.** This
command MUST NOT post `@coderabbitai review` / `@coderabbitai full review` (or
any other bot-review trigger) under any circumstance -- not when a review is
missing, not "to be safe", never. CR auto-review is OFF org-wide, so CR is
**opt-in**: it reviews only when the maintainer has already allocated a pass.
A missing CR review is a normal state, not a problem to fix.

Detect whether a CR review is *expected* -- so Step 1.5 knows whether to wait
for one -- **without triggering anything**:

```bash
# CR is EXPECTED if ANY of: (a) it already reviewed this PR, (b) it is a
# requested reviewer, or (c) a maintainer-posted `@coderabbitai review` trigger
# comment already exists. This is read-only detection -- it posts nothing.
#
# All three use the REST API and match the `[bot]`-suffixed login, exactly like
# the canonical scripts/pr-watch.sh (#173). Do NOT use `gh pr view --json` here:
# its GraphQL logins drop the `[bot]` suffix (`coderabbitai`, not
# `coderabbitai[bot]`), so a `[bot]`-suffixed match would silently never fire.
cr_reviews=$(gh api "repos/$repo/pulls/$pr_number/reviews" \
  --jq '[.[] | select(.user.login == "coderabbitai[bot]")] | length')            # (a)
cr_requested=$(gh api "repos/$repo/pulls/$pr_number/requested_reviewers" \
  --jq '[.users[].login] | index("coderabbitai[bot]") // empty')                 # (b)
cr_triggered=$(gh api "repos/$repo/issues/$pr_number/comments" \
  --jq '[.[] | select(.body | test("@coderabbitai\\s+(full\\s+)?review\\b"; "i"))] | length')  # (c)
```

If none of those signals is present (`cr_reviews == 0` AND `cr_requested` empty
AND `cr_triggered == 0`), CR is **not expected**: do NOT wait for it
in Step 1.5 and do NOT trigger it. Triage whatever reviews already exist (CR only
if it already reviewed). Say nothing about CR either: no "a CR pass is
available", no request to trigger one, and never post the trigger yourself.

This mirrors `pr-watch.sh`'s opt-in CR logic (#173): waiting for -- or
manufacturing -- a review that will never land is exactly the idle-hang that fix
removed.

---

## Step 1.5 -- Wait for bot reviews to complete

Bot reviewers can post inline comments in waves -- the review status may show
"complete" before all comments have landed. Starting triage too early means
re-triaging when late comments arrive.

**Readiness check:** A PR is ready for triage when BOTH conditions hold across two
consecutive polls:
1. No pending review requests for bot users **that are expected** -- i.e. only
   wait on CodeRabbit when Step 1.25 found it *expected* (already reviewed /
   requested / maintainer-triggered). When CR is not expected, do not count it as
   pending; any already-present bot review is what you settle on.
2. Unreplied bot comment count is stable (same count on two consecutive checks)

**Geometric cooldown:** Reviews are never triggered by this command (Step 1.25);
this loop only *waits* for reviews already in flight. Poll with increasing
intervals: **15s → 30s → 60s → 120s**. At each interval:

```bash
# Full per-leg block (not HELPER_DIR/): this is a GATE. A missing/unsubstituted helper exits
# 127 with an EMPTY capture, and an empty capture must never read as 0 / "stable".
if [ -f scripts/pr-unreplied-comments.sh ] && jq -e '.name == "orchestrate"' .claude-plugin/plugin.json >/dev/null 2>&1; then leg=repo
elif [ -f '${CLAUDE_PLUGIN_ROOT}/scripts/pr-unreplied-comments.sh' ]; then leg=plugin
elif [ -f ~/.claude/scripts/pr-unreplied-comments.sh ]; then leg=stable
else leg=none; fi
pending=""; unreplied=""; p_rc=127; u_rc=127
[ "$leg" = repo ]   && { pending=$(bash scripts/pr-unreplied-comments.sh --pending-only "$pr_number"); p_rc=$?; }
[ "$leg" = repo ]   && { unreplied=$(bash scripts/pr-unreplied-comments.sh --count-only "$pr_number"); u_rc=$?; }
[ "$leg" = plugin ] && { pending=$(bash '${CLAUDE_PLUGIN_ROOT}/scripts/pr-unreplied-comments.sh' --pending-only "$pr_number"); p_rc=$?; }
[ "$leg" = plugin ] && { unreplied=$(bash '${CLAUDE_PLUGIN_ROOT}/scripts/pr-unreplied-comments.sh' --count-only "$pr_number"); u_rc=$?; }
[ "$leg" = stable ] && { pending=$(bash ~/.claude/scripts/pr-unreplied-comments.sh --pending-only "$pr_number"); p_rc=$?; }
[ "$leg" = stable ] && { unreplied=$(bash ~/.claude/scripts/pr-unreplied-comments.sh --count-only "$pr_number"); u_rc=$?; }
if [ "$p_rc" -ne 0 ] || [ "$u_rc" -ne 0 ] || [ -z "$pending" ] || [ -z "$unreplied" ]; then
  echo "readiness: NOT RUN (leg=$leg p_rc=$p_rc u_rc=$u_rc pending='$pending' unreplied='$unreplied') -> NOT ready"
else
  echo "readiness: pending=$pending unreplied=$unreplied"
fi
```

An empty count means NOT RUN, never 0: a `readiness: NOT RUN` line (helper missing, non-zero
exit, hook-denied, or an empty capture) is NOT ready - fail toward not-ready, never toward
"stable". It does not count as one of the consecutive polls. If it says `leg=none`, the
helper is MISSING and will not appear between polls: STOP now and report NOT RUN rather than
burning the remaining polls.

If `pending == 0` AND `unreplied` count matches the previous check → ready.
If not stable after 4 polls (~3.75 minutes), tell the user which bots are still
pending and ask whether to proceed or keep waiting.

**Skip the cooldown** if the user explicitly says reviews are done or asks to proceed
immediately.

---

## Step 2 -- Fetch all review comments

**Enumerate EVERY finding first (MANDATORY).** Before any per-class reading, run
the itemized checklist -- it prints ONE checkable line per UNADDRESSED finding
across ALL THREE classes (inline threads, review-BODY findings, issue-level
actionable comments), so no class can be dropped by an inline-only glance. Triage
against THIS complete list, never against a glance at inline comments alone:

```bash
bash HELPER_DIR/pr-unreplied-comments.sh --itemized "$pr_number"
```

Each line is `<class> | <user> | <loc> | <excerpt> | replied:<..> resolved:<..>`.
A **review-body** finding has NO inline thread to resolve: it clears when you ACK
THE REVIEW BY ID -- a comment of yours whose body REFERENCES the review id:

```bash
# HELPER_DIR/ -> the literal path Step 0 printed; set review_id first (see "Shell variables" in Step 0).
bash HELPER_DIR/reply-comment.sh "$pr_number" --review "$review_id" "<why it is addressed / the fix SHA>"
```

The review id is the ack token. A reply WITHOUT it does NOT clear the finding --
not a `--file/--line` inline reply, not an `@coderabbitai resolve`, not a bare
"fixed in <sha>". (An earlier version of this doc claimed such a finding "clears
only when the reviewer re-reviews a fresh SHA / a maintainer re-trigger". THAT WAS
FALSE -- the code never implemented it. Following that advice is what left a ready
PR blocked and forced a merge override on stillwater #2424: the lead fixed the
finding, replied without the id, and the gate correctly never cleared.) Work every line to closure before claiming the
review is triaged.

Then pull the full bodies per class for the actual fixes:

```bash
# Unreplied inline comments (truncated first line -- good for triage overview).
# The default output also includes a "Coverage advisory" section when
# codecov[bot] has posted a coverage summary on the PR. That advisory is
# informational only -- codecov comments are coverage reports, not review
# threads, and require no reply.
bash HELPER_DIR/pr-unreplied-comments.sh "$pr_number"

# Full bodies of all unreplied inline comments
bash HELPER_DIR/pr-read-comments.sh "$pr_number"

# Full bodies of review-body comments (actionable findings in review summaries)
bash HELPER_DIR/pr-read-comments.sh --reviews "$pr_number"

# Full bodies of issue-level bot comments (e.g. github-actions docs-drift
# advisories that workflows post on the PR conversation tab, not on the diff).
# These have no threaded-reply surface but often carry actionable signals.
bash HELPER_DIR/pr-read-comments.sh --issue "$pr_number"

# Full bodies of specific comment IDs only
bash HELPER_DIR/pr-read-comments.sh "$pr_number" 123456 789012
```

### Code-scanning (GHAS / CodeQL) alerts -- separate API surface

The comment scripts above read the review/issue-comments API and **cannot see
code-scanning alerts or their Copilot Autofix suggestions** -- those live in a
different API surface (`repos/.../code-scanning/alerts[/{n}/autofix]`). A CodeQL
alert, and a committable autofix, otherwise sails right past this flow. Always
surface them:

```bash
bash HELPER_DIR/pr-codeql-autofixes.sh "$pr_number"
```

For each open alert it prints the location, message, alert URL, and whether a
Copilot Autofix is available. Triage each like any finding: real -> fix (or
apply the autofix); false positive -> dismiss via
`gh api -X PATCH repos/<repo>/code-scanning/alerts/{n} -f state=dismissed
-f dismissed_reason='false positive' -f dismissed_comment='...'` (comment max
280 chars). Do NOT merge/approve while open code-scanning alerts remain
untriaged.

### Issue-level advisory handling

If `--issue` surfaces a `github-actions[bot]` **docs-drift advisory**
(workflow-posted, body begins with `<!-- docs-drift-bot -->`), it means the
PR changed code that may affect documentation but shipped no docs change.
On a high-risk surface the same comment is titled "merge blocked" and the
check FAILS CI (a hard gate); the handling below is identical. The workflow
also applies the `needs-docs-review` label. That label is a drift flag the
workflow owns (set for the soft advisory too), not a reviewer instruction: no
bot reviewer reads it. NEVER apply or remove `needs-docs-review` by hand; only
the docs-drift workflow (or a similar action) manages it.

- If the PR's user-visible behavior really did change, write the docs in this
  round, under the path the workflow counts as docs (read its paths filter:
  stillwater counts only `docs/site/src/**`, so a file elsewhere under
  `docs/` does not clear it). The workflow clears the advisory and the label
  itself on its next run.
- Only if the PR is test-only, refactor, or otherwise has no user-visible
  change, apply `docs: not-required` (the workflow's one sanctioned opt-out).
  It also clears a "merge blocked" hard gate, so on a high-risk surface
  confirm with the maintainer first. The workflow then clears the advisory and
  the label itself on its next run.

The advisory has no threaded-reply surface and no `@github-actions resolve`
command -- it resolves itself on the next workflow run that satisfies the
bot's rule (a push carrying the docs, or the `docs: not-required` label event,
which re-runs it with no new commit).
Do not categorise it under the bug/false-positive/etc. taxonomy.

For other `github-actions[bot]` issue comments (release recaps, label-gate
status, deploy markers), surface them to the user only if they look
actionable; otherwise note them silently and move on.

### Coverage advisory handling

This whole subsection is conditional on the repo having a coverage service. If
the coverage probe returns `{"status":"none"}` (no codecov integration, the case
on repos like cc-orchestrator itself), skip all coverage advisory handling
entirely -- there is no signal to act on, and that is not a failure.

If the script emits a "Coverage advisory" section with `threshold_state: fail`,
surface it to the user alongside (not as part of) the triage table. A failing
patch-coverage threshold is not a review comment and must not be categorised
with the `bug` / `false-positive` taxonomy -- it is a separate policy signal.

Default response:

- **Patch coverage below threshold**: note the % and the codecov report URL
  in the triage summary. Do not auto-add a "test-gap" item unless the user
  asks -- raising coverage is often out of scope for a review round.
- **Patch coverage above threshold or no advisory**: skip mentioning it.

Never post a reply to codecov comments. They have no threaded-reply surface
and codecov has no `@codecov resolve` command; the advisory resolves itself
when a follow-up push changes coverage.

---

## Step 3 -- Identify open (unreplied) comments

A comment is **open** if:
1. It is a top-level comment (`reply_to` is null) from a reviewer bot (login ends
   with `[bot]`, case-insensitive)
2. AND there is no subsequent comment in the same thread from `$me` (the current user)

Build the open list:
- Collect all comment IDs that have a reply from `$me` (where `reply_to` matches
  the reviewer comment's `id`)
- Subtract from the full list of top-level bot/reviewer comments

Print a numbered list of open comments, grouped by type:

```text
Open review comments (N total):

Inline (can receive threaded replies):
1. [id: 123456] [inline] path/to/file.go -- "First line of comment body..."
2. [id: 789012] [inline] internal/api/handlers.go -- "First line..."

Review body (outside-diff findings, no inline thread):
3. [id: 4093297841] [review-body] -- "Actionable comments posted: 1 ..."
...
```

**Important:** Review body comments are review objects (IDs from the reviews API), NOT
inline comment IDs. They cannot receive threaded replies via `pulls/comments/{id}/replies`.
Findings embedded in review bodies are "outside diff range" items that CodeRabbit could not
post inline. They are triaged and fixed normally in Steps 4-5, but handled differently in
Steps 7 and 8.5.

If there are no open comments, say: "No open review comments. Nothing to do." and stop.

---

## Step 4 -- Read and categorize each comment

For each open comment:
1. Read the full comment body
2. Read the referenced file and line range in the current codebase
3. Assign one of these categories:

| Category | Meaning |
|----------|---------|
| `bug` | Real code defect -- must fix |
| `spec-drift` | Docs, schema, or interface contract no longer matches the implementation (e.g. a help text, a config schema, an API spec) -- must fix |
| `test-gap` | Missing test coverage for a real gap -- should fix |
| `false-positive` | Established pattern, known behavior, or intentional design |
| `already-fixed` | Was corrected in a later commit; reply needed but no code change |
| `wont-fix` | Valid suggestion but out of scope for this PR |

### Propagation sweep

Before printing the triage table, check whether any comment is a symptom of a
broader pattern that could recur elsewhere in the codebase. This prevents the
whack-a-mole cycle of fixing one instance per review round.

For each comment about:
- A stale variable or parameter name (e.g. `resized` where `converted` is expected)
- A renamed or replaced function still referenced by the old name
- A stale comment or log message referencing the old behavior
- Any other pattern that is likely copy-pasted across multiple call sites

Run a targeted search before writing any fixes:

```bash
# Example: find all occurrences of the stale name. Scope --include to the target
# repo's source types -- e.g. --include="*.sh" --include="*.py" for this repo, or
# the relevant language extensions in another.
grep -rn "old_name\|oldNameErr" . --include="*.sh" --include="*.py" | grep -v "test-"
```

Add every additional occurrence found to the fix scope for that comment. Note them
in the triage table's Summary column so the scope is visible.

Print the full triage table before making any changes:

```text
## Triage

| # | ID     | Category       | File                 | Summary |
|---|--------|----------------|----------------------|---------|
| 1 | 123456 | bug            | reply-comment.sh     | error path returns empty result, swallows failure |
| 2 | 789012 | false-positive | orchestrate-guard.sh | intentional fail-open on internal error |
| 3 | 345678 | already-fixed  | SKILL.md             | stale description, fixed in abc1234 |
| 4 | 456789 | bug            | pr-watch.sh (+3)     | stale `old_name` -- also in safe-push.sh, ship-gate-preflight.sh (x2) |
...
```

Ask: "Does this triage look right? (yes / adjust N to <category>)"

Wait for confirmation before proceeding to fixes.

After confirmation, create a task for each comment that requires a code change (`bug`,
`spec-drift`, `test-gap`) using `TaskCreate` with a short subject describing the fix.
Record the task ID alongside the comment ID -- you will mark it complete in Step 5.

---

## Step 5 -- Implement all fixes

Before the first fix edit, record the pre-round HEAD (Step 5.6 scopes its tier and its pass to
`$pre_round_head..HEAD`):

```bash
pre_round_head=$(git rev-parse HEAD)
```

For every comment categorized as `bug`, `spec-drift`, or `test-gap`:

- Read the relevant code
- Make the minimal correct fix
- Do NOT push yet
- Mark the corresponding task as `completed` using `TaskUpdate`
- Note the fix briefly for use in the reply

Apply fixes for all comments before moving to the next step. Fix order matters --
address `bug` fixes before `spec-drift` since spec updates should reflect final behavior.

After all edits are complete, run the project's test suite. Determine the correct test
command from CLAUDE.md, Makefile, package.json, or project conventions. Common examples:
- Go: `go test ./...`
- Node/TS: `npm test` or `pnpm test`
- Python: `pytest`
- Rust: `cargo test`

If tests fail: stop. Fix the test failures before continuing. Do not reply to comments
or push with broken tests.

---

## Step 5.5 -- Local code review (conditional)

Before committing, decide whether to run the `pr-review-toolkit` agents. Deterministic
validation comes first; agents are only warranted when the diff is substantive enough
for their cost (~50-100K tokens, ~60s wall time) to yield real signal.

**Always run the deterministic gate first** -- this catches lint, type, test,
schema-drift, coverage, and generated-file regressions at zero agent cost.
Delegate gate detection + execution to the bundled `gate-runner.py` (it reads
the repo's `.gates.toml`, or falls back through the umbrella -> CLAUDE.md
`## Gates` -> language-basics -> warn-and-proceed chain), rather than
re-implementing per-stack test commands here:

```bash
git diff --name-only   # identify changed files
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
`gate_rc=75` is `gate: NOT RUN` (the runner's own line above says why), never a failed gate
and never a pass: re-run the block ONCE, then stop and report a second 75 to the maintainer
instead of fixing anything or looping. Exit 130 is NOT RUN only when the output carries
`gate-runner: NOT RUN - interrupted while waiting for a gate slot`; without that line the gate
may have started and been interrupted, so never infer NOT RUN from a missing step line.

The runner prints a per-step `[PASS]` / `[SKIP]` / `[FAIL]` line and exits
non-zero on the first required-gate failure. A `gate: NOT RUN` line (no runner found on any
leg) is a FAILED gate, not a skip: stop and report it. *Illustrative -- what runs in
cc-orchestrator:* its `.gates.toml` enumerates `shellcheck` on the shell
scripts, `ruff check --select F,E741` on the `.py` files, the
`orchestrate-guard.sh`/`orchestrate-steer.sh` `--self-test` runs, and the
`python3 test-*.py` harnesses. Another target repo declares a different set (or
relies on the runner's fallback chain).

Only escalate to agents if the deterministic gate passes AND the diff meets the
"agents merited" bar below. When the gate fails, fix the failures first -- agents
cannot tell you something the compiler or linter already told you.

### Estimating patch coverage (do not hand-roll)

This block applies only when the target repo runs a coverage service and a round
touches a failing `codecov/patch` status. On a repo with no coverage integration
it is a no-op -- skip it. When it does apply, **do not write an ad-hoc coverage
script.** Use the maintained estimator, which mirrors Codecov's projection
(all-hit rule + trailing-brace correction). The profile-generation step below is
illustrative (a Go example); substitute the target repo's coverage-profile
command. Set `coverage_target` to the repo's patch target first:

```bash
go test -count=1 -coverprofile=/tmp/cover.out ./...
COVER_OUT=/tmp/cover.out PATCH_COVERAGE_THRESHOLD="$coverage_target" \
  PATCH_COVERAGE_EXCLUDE="<codecov.yml ignore globs>" \
  bash HELPER_DIR/patch-coverage.sh   # the literal path Step 0 printed
```

Self-skip on the absent-signal cases: if `patch-coverage.sh` exits 0 reporting
"no Go source changes in scope" (the diff touches nothing the estimator
measures), or exits 2 (missing coverage profile -- no coverage tooling on the
repo), treat coverage as SKIP and move on. Neither is a failure. Likewise when
`pr-unreplied-comments.sh --coverage-only` returns `{"status":"none"}`, or the repo's
`.gates.toml` sets `[merge_pr]` `coverage_advisory = false`, report Coverage as
**N/A** (a self-skip, not a failure).

**Exit 3 is NOT a self-skip (#335).** It means the estimator REFUSED, because the diff
scope and the coverage profile would describe different versions of the same file. This
matters most HERE, because a fix round is exactly when the tree is dirty -- lumping 3 in
with the exit-2 skip would swallow the refusal as "nothing to measure" and reproduce the
silent skip the guard exists to end. Never report Coverage as N/A on a 3.

Read the stderr to tell the two causes apart; they need different actions:

- **Uncommitted Go changes** -- COMMIT the round's fixes, then re-run. Do not reach for
  `PATCH_COVERAGE_ALLOW_DIRTY=1` to make the message go away: a figure measured that way
  is labelled UNRELIABLE precisely because it describes neither version.
- **`git status` unreadable** -- a REPO-ACCESS fault, so the tree state is UNDETERMINED
  rather than dirty. Committing changes nothing here, and the `ALLOW_DIRTY` override does
  NOT apply (that branch exits before it is consulted). Repair git access -- confirm this
  is a git repository, `.git` is readable, and no other git process holds a lock -- then
  re-run.

Interpret the result as an **estimate with a two-sided error bar, NOT a bound**
(#336). Measured against real Codecov numbers across an 8-PR corpus (table on
issue #336), the divergence runs **-3.24 to +6.60 percentage points** -- high on 4
of 8, low on 1. So a local pass can still fail `codecov/patch`, and a local fail
can still pass. The two tools disagree about which lines are EXECUTABLE (Go's
block profile counts every line inside a block; Codecov excludes some), which is
why the error is not a fixed offset and no constant margin corrects it.

- **Local estimate >= threshold** -> a real gap is unlikely, but this does NOT
  guarantee Codecov passes. Stop adding tests; let `codecov/patch` on the PR be
  the authority.
- **Local estimate near the threshold, either side** -> genuinely uninformative
  at this error bar. Do not grind the local number: that over-tests defensive
  error paths Codecov may never have counted, the "nickel-and-diming" failure
  mode this guidance exists to prevent. Push and read the real check.
- **Local estimate well below threshold** -> there is a real gap; close it. This
  is what the estimator is actually good for.

Target the *local* metric to just clear the threshold, not to maximize it.

### When agents are merited

Run both `pr-review-toolkit:code-reviewer` and `pr-review-toolkit:silent-failure-hunter`
in parallel when **any** of the following applies:

- Concurrency primitives or shared state touched (goroutines, mutexes, channels,
  atomics, shared maps)
- Error-handling paths changed (new error branches, new fallbacks, retries,
  timeouts, or any `catch`/`recover`/error-swallowing construct)
- Security-sensitive code (auth, encryption, CSRF, input validation, redaction,
  permissions, file paths accepting external input)
- API contract changes (status codes, response shapes, OpenAPI spec edits)
- Diff introduces new abstractions, interfaces, or non-trivial logic not directly
  dictated by a CR diff (i.e. Claude had to design something)
- Diff spans >~100 lines of new logic (test files excluded from the line budget)

### When to skip agents

Skip with a one-line note like "Skipping review agents: N mechanical CR-directed
fixes, deterministic gate clean" when **all** of the following hold:

- Every fix is a mechanical implementation of a CR suggestion that
  supplied an explicit diff
- Total new logic is small (≲100 lines, not counting tests)
- No concurrency / error-handling / security / API-contract surface touched
- `pre-push-gate` (or project equivalent) passed clean

The user has explicitly flagged over-running agents as a cost problem. Default
toward skipping when the above criteria hold; default toward running when in
doubt about the substantive axes above.

### Acting on agent findings

If agents run and flag **critical** issues: fix them before committing. Do not push
code that will generate a new bot complaint on the next round.

If agents flag **important** (non-blocking) issues: present them briefly and ask
the user whether to fix them now or proceed. Do not block on suggestions.

Style-only nitpicks (e.g. hyphenation preferences in error strings, comment
wording): report and move on. Do not extend the fix scope for these.

---

## Step 5.6 -- Fix-scoped hostile pass (gates the push)

**DEFAULT: NOT OWED.** This command runs on a PR that a bot reviewer (Copilot and/or CodeRabbit)
is already reviewing, and that bot's next pass IS the review of this fix round. So a bot-review fix
round goes fix -> gates -> push -> reply -> resolve with NO agent hostile pass. "The fix is not
mechanical", "it changes script logic", "it touches error handling", and "the fixes were outside
the scope the last review saw" are NOT reasons to run one. Running one anyway costs an opus pass
the maintainer has explicitly declined (2026-09-22, and again 2026-09-30 on PRs #496 and #498).

Decide HERE, against exactly this closed list. A pass is OWED ONLY when ONE of these holds, and
nothing else makes it owed:

- **(a)** the fix diff is DENY-AUTHORITY tier, as COMPUTED by `/prep-pr` Step 4a's classifier run
  on the FIX-ROUND diff `$pre_round_head..HEAD` (not the whole-branch merge-base range Step 4a uses
  at PR time, so a doc-only round on a PR that once touched the guard is not inflated). Use the
  classifier's result, not a file list: it also rates a NEWLY ADDED `scripts/orchestrate-*` hook
  deny-authority. Typical cases are a change to `orchestrate-guard.sh` or
  `orchestrate-authorize-merge.sh` (a defect could PERMIT a bad push or merge). ADVISORY or
  STANDARD tier is NOT owed.
- **(b)** the round answers a hostile **DO NOT SHIP** verdict (not SHIP WITH FIXES, which ended
  review when it was issued).
- **(c)** the maintainer asked for one, in this session, for this round.
- **(d)** the round answers ONLY reviewers with no re-review after a fix: Greptile, or a legacy
  Codoki finding. The default rests on Copilot/CodeRabbit re-reviewing the next push; when no
  such reviewer covers this round, nothing independent would see the fix.

If none holds, record `not owed` in the Step 9 "Fix-scoped pass" field and go straight to the
Step 7 commit and push. Step 5.5's deterministic gate still runs; its optional review agents are
a separate, cheaper, non-hostile check and do not make this pass owed.

When one IS owed, the pass itself runs inside Step 7, after the round's commit and BEFORE any
outward step (push, reply, resolve).

**Depth follows the tier; the round count follows the verdict:** the FULL multi-lens
engage-ralph-loop pass (with a permit/deny differential) for deny-authority; ONE hostile,
fix-scoped pass otherwise. The pass reviews the fix diff, `<pre-round HEAD>..HEAD` (record the
pre-round HEAD before Step 5 starts), widened where a fix reaches a shared helper or contract.
SHIP / SHIP WITH FIXES end it (fixes applied, gates green); DO NOT SHIP (any unfixed finding that
would make the diff unsafe or wrong on merge, whatever its severity label) means fix, re-commit, and run another pass on the new fix diff before the push.

**Not owed** (the common case): every round not matched by (a), (b), (c) or (d) above. That
includes mechanical fixes, non-mechanical logic fixes in advisory or standard tier scripts,
doc and test fixes, and rounds of replies with no code change.

**Pushed before its owed pass?** Say so plainly in the next report. The late pass must still
clear before MERGE: record it as `LATE (pending)` in the Step 9 "Fix-scoped pass" field, which
the SKILL.md MERGE-READY precondition checks. Never present it as having gated the push.

---

## Step 6 -- Compose replies

For each open comment, draft a reply.

**CodeRabbit findings: start the reply with `@coderabbitai`.** Every template below starts with
`<mention>`: replace it with `@coderabbitai ` (with the space) for a CodeRabbit finding, for example
`@coderabbitai Fixed in <sha>. <what changed>.`, and delete it for anyone else, because a reply to
any other reviewer never mentions CodeRabbit. Without the mention CodeRabbit can confirm the fix and
still leave the thread open. Follow it directly with the template text, never with a command word
such as `review`, which could start a review. One form has no `<mention>`: `reply-comment.sh
--review` adds the mention itself and refuses a body that has one.

**bug / spec-drift / test-gap (fixed):**

```text
<mention>Fixed in <sha>. <one-sentence description of what changed>.
```

Get the sha after the fixes are committed (step 7 happens before replies are posted --
see below).

**false-positive:**

```text
<mention><Explanation of why this is correct. Reference the specific CLAUDE.md pattern or
architectural decision if applicable. Keep it brief -- one or two sentences.>
```

**already-fixed:**

```text
<mention>Fixed in <earlier-sha>.
```

**wont-fix:**

```text
<mention>Acknowledged. This is out of scope for this PR -- tracking separately as #<issue> or
leaving for a follow-up.
```

---

## Step 7 -- Commit, push, then post replies

Commit all fixes in a single commit:

```bash
git add -p  # or git add <specific files>
git commit -m "fix: address PR review findings

<bullet list of what was fixed>

Co-Authored-By: Claude Opus 4.8 (1M context) <noreply@anthropic.com>"
```

Run any owed Step 5.6 pass now, on this commit. If it produces fixes, commit them as a
follow-up commit (and re-run the pass on the new diff). Only then get the short SHA, so every
reply cites the FINAL commit:

```bash
git rev-parse --short HEAD
```

### Push first (default order)

The DEFAULT order is PUSH-FIRST: commit -> pass -> push -> reply-with-hash -> resolve,
where "pass" is the Step 5.6 fix-scoped hostile pass when the round owes one. CR
auto-review is OFF org-wide, so a push triggers no automatic re-review, and a
SHA-citing reply to a not-yet-pushed commit 404s (the #2038 failure). Pushing first
makes the cited commit reachable before any reply references it. Push-first decides
push-vs-reply ONLY; it never decides when the review runs, and an owed pass always
precedes the push. Once any owed Step 5.6 pass has cleared, run the GATED PUSH block
below. It runs the receipt-producing gate on the FINAL commit (after any Step 5.6 follow-up
commit; the Step 5.5 run predates the fix commit, so its tree can never match), then pushes
through safe-push, whose receipt leg (#318) REFUSES unless a passing receipt binds the exact
tree being pushed. Never a raw `git push`: that skips both the receipt check and safe-push's
remote-ref verification.

```bash
# Literal helper path in every leg (the "Helper exec paths" rule in prep-pr.md). gate-runner and
# safe-push ship together on every leg; a leg missing either fails closed (no push).
RECEIPT_PATH="$(git rev-parse --git-dir)/prep-pr-receipt.json"
if [ -f scripts/safe-push.sh ] && jq -e '.name == "orchestrate"' .claude-plugin/plugin.json >/dev/null 2>&1; then leg=repo
elif [ -f '${CLAUDE_PLUGIN_ROOT}/scripts/safe-push.sh' ]; then leg=plugin
elif [ -f ~/.claude/scripts/safe-push.sh ]; then leg=stable
else leg=none; fi
gate_rc=2; push_rc=2
# A fix round is by definition on a REVIEWED PR, so pass --stale-ok (#492): a refresh now would dismiss the
# bot's prior approval and disturb the incremental-review delta, so safe-push pushes behind with a WARN
# instead of refusing. --base <name> ONLY when the PR's base differs from the repo default branch.
base_flag=""
pr_base=$(gh pr view "$pr_number" --json baseRefName --jq .baseRefName 2>/dev/null || true)
def_base=$(git symbolic-ref --quiet --short refs/remotes/origin/HEAD 2>/dev/null || true)
def_base="${def_base#origin/}"
if [ -n "$pr_base" ] && [ -n "$def_base" ] && [ "$pr_base" != "$def_base" ]; then base_flag="--base $pr_base"
elif [ -n "$pr_base" ] && [ -z "$def_base" ]; then base_flag="--base $pr_base"; fi
[ "$leg" = repo ]   && { python3 scripts/gate-runner.py --receipt "$RECEIPT_PATH"; gate_rc=$?; }
[ "$leg" = plugin ] && { python3 '${CLAUDE_PLUGIN_ROOT}/scripts/gate-runner.py' --receipt "$RECEIPT_PATH"; gate_rc=$?; }
[ "$leg" = stable ] && { python3 ~/.claude/scripts/gate-runner.py --receipt "$RECEIPT_PATH"; gate_rc=$?; }
[ "$gate_rc" = 0 ] && [ "$leg" = repo ]   && { bash scripts/safe-push.sh "$(git branch --show-current)" --stale-ok $base_flag; push_rc=$?; }
[ "$gate_rc" = 0 ] && [ "$leg" = plugin ] && { bash '${CLAUDE_PLUGIN_ROOT}/scripts/safe-push.sh' "$(git branch --show-current)" --stale-ok $base_flag; push_rc=$?; }
[ "$gate_rc" = 0 ] && [ "$leg" = stable ] && { bash ~/.claude/scripts/safe-push.sh "$(git branch --show-current)" --stale-ok $base_flag; push_rc=$?; }
[ "$leg" = none ]   && echo "safe-push.sh not found (repo-local, plugin, or ~/.claude/scripts/); NOT pushing" >&2
[ "$leg" != none ] && [ "$gate_rc" = 75 ] && echo "gate: NOT RUN (gate_rc=75; the runner's own line above says why); NOT pushing - re-run this block ONCE, then stop and report; nothing to fix" >&2
[ "$leg" != none ] && [ "$gate_rc" != 0 ] && [ "$gate_rc" != 75 ] && echo "gate FAILED (gate_rc=$gate_rc); NOT pushing - fix, commit, re-run this block" >&2
echo "gate_rc=$gate_rc push_rc=$push_rc leg=$leg"
(exit "$push_rc")  # prep-pr-ok
```

**Machine gate pool.** Run the pool check first (as in Step 5.5); on `pool=on` this block runs
in the background and `gate_rc=` / `push_rc=` are read from its output. The push still runs
ONLY on `gate_rc=0`. `gate_rc=75` prints `gate: NOT RUN`, not `gate FAILED` (the runner's own
line above says why): re-run the block ONCE, then stop and report a second 75 to the
maintainer, never loop. `gate_rc=130` is NOT RUN only when the output carries
`gate-runner: NOT RUN - interrupted while waiting for a gate slot` (whatever the block's
`gate FAILED` line says); without that line the gate may have started and been interrupted. With a pre-push hook installed the push starts
the hook's gate as well; a failed push whose output carries `gate-runner: NOT RUN` is likewise
a gate that did not run (never fix). Re-run ONCE, and ONLY when that line is one of the three that exit 75 (`no gate slot within`, `.gates.toml changed during the wait`, or `reason=nested-over-holder`). Any other `gate-runner: NOT RUN` line (`interrupted while waiting`, exit 130; `pool error`, a config error or a missing `gate_pool.py`, exit 2) is reported as it is and NOT retried.

The push's `SAFE-PUSH: OK ... verified=ls-remote` line (with `push_rc=0`) IS the remote
verification: do not follow it with `ls-remote` / `rev-parse origin/<b>` / `git status`. Only
`SAFE-PUSH: UNVERIFIED` (`push_rc=3`) is reconciled, with the `git ls-remote` it prints, before
any retry.

If the push printed the `WARN` that it went out BEHIND the base, the refresh is still owed (#492),
and its ORDER matters: do it only AFTER this round's replies (Step 7) and resolves (Step 8) are
done, because a HEAD-moving commit dismisses the bot's prior approval. Then run
`gh pr update-branch "$pr_number"` (default merge-commit mode, NEVER `--rebase`: a rebase orphans
every cited fix SHA), and RE-ARM `/pr-watch` on the new head (a watch armed before the refresh is
stale). THEN bring the worktree current before ANY further commit: `git fetch origin && git merge --ff-only origin/<branch>`
(update-branch adds a merge commit on the remote that the local branch lacks, so without this resync
the next round's safe-push refuses the branch as diverged / not in local history). Under the CR
auto-review-ON (reply-first, Step 8.5) variant the post-resolve update-branch moves HEAD and
re-triggers a CR review, so prefer to defer the refresh to just before merge there. When the push
printed no such WARN, nothing is owed.

The trailing `# prep-pr-ok` satisfies the floor's push advisory; what backs it is the gate
run on the line above it and safe-push's receipt check. Never pipe this block (a pipeline
reports the LAST command's exit, so a refused push reads as success, #432). Report the
result. If the push fails or is refused, explain why -- do not retry automatically, and never
reach for `--ungated` to get past a refusal (it declares that no gate exists, which is false
here).

**EXCEPTION -- CR auto-review is ON for this repo** (CodeRabbit posts an unsolicited
review with no trigger, i.e. it auto-dismisses + re-triggers on every push): use the
REPLY-FIRST order instead -- commit -> pass -> reply -> push -> guard-slice -> resolve (Step 8.5). The org default is
auto-review OFF, so push-first is the standing case; see Step 8.5 for the full rule.

Now substitute the real SHA into all "Fixed in <sha>" reply drafts from step 6, and fill in or delete every `<mention>`.

### Inline comments -- threaded replies

Post threaded replies for **inline** comments only (do not wait between them):

```bash
bash HELPER_DIR/reply-comment.sh "$pr_number" "$comment_id" '<mention><reply text>'
```

Run one call per inline comment. Log each one as it completes.

### Review body comments -- inline reply on the fixed line

Review body IDs are review objects, NOT inline comment IDs. The
`pulls/comments/{id}/replies` endpoint returns 404 for them, so the 3-arg form
of `reply-comment.sh` does not work. The old workaround -- a consolidated
top-level PR comment -- is blocked by the no-toplevel-summaries hook and is
noise in the Conversation tab anyway.

**Preferred path:** post a new inline review comment anchored to the line your
fix touched (or a nearby in-diff line) using the 4th form of the helper:

```bash
bash HELPER_DIR/reply-comment.sh "$pr_number" \
  --file path/to/file.go --line 663 \
  "<mention>Fixed in <sha>. <one-line rationale>."
```

The helper auto-resolves PR HEAD, defaults `--side RIGHT`, and errors cleanly
if `--file` / `--line` aren't paired. GitHub's `pulls/{n}/comments` endpoint
requires the line to be in the PR's diff, so anchor to a line the fix
actually changed (bug/spec-drift/test-gap) or to the nearest in-diff line
in the same file (false-positive rebuttal, wont-fix tracking link,
already-fixed pointer to an earlier SHA).

**Per-category pattern for review body findings:**

- **bug / spec-drift / test-gap**: anchor to the line your fix changed.

  ```bash
  bash HELPER_DIR/reply-comment.sh "$pr_number" \
    --file internal/foo/bar.go --line 42 \
    "<mention>Fixed in <sha>. <one-line>."
  ```

- **false-positive**: anchor to the referenced line (or nearest in-diff line
  in the same file) with the rebuttal:

  ```bash
  bash HELPER_DIR/reply-comment.sh "$pr_number" \
    --file internal/foo/bar.go --line 42 \
    "<mention><evidence-based rebuttal, one or two sentences>."
  ```

- **already-fixed**: anchor to the line carrying the fix, citing the
  earlier SHA:

  ```bash
  bash HELPER_DIR/reply-comment.sh "$pr_number" \
    --file internal/foo/bar.go --line 42 \
    "<mention>Fixed in <earlier-sha>."
  ```

- **wont-fix**: anchor to the referenced line with the tracking issue:

  ```bash
  bash HELPER_DIR/reply-comment.sh "$pr_number" \
    --file internal/foo/bar.go --line 42 \
    "<mention>Tracking in #<issue>. <one-line justification>."
  ```

**Skip the inline reply entirely when all review body findings are
`bug`/`spec-drift`/`test-gap` addressed by the commit.** The commit message
carries the record, `@coderabbitai resolve` sweeps the threads, and an
extra inline comment adds no signal. Only post replies that carry information
the commit doesn't: rebuttals, wont-fix tracking, or already-fixed pointers
to earlier SHAs.

**Fallback:** if the review body finding references a file that is not in
the PR's diff at all (rare -- usually CR anchors to something nearby), the
API will reject the inline form. In that case, do not post a top-level
summary -- the no-toplevel-summaries hook blocks it. Rely on the commit
message + `@coderabbitai resolve` and note the unreplied finding in the
Step 9 summary so the reader knows it was handled but not threaded.

---

## Step 8 -- Resolve review threads

After the replies are posted (Step 7, against the already-pushed SHA), resolve the
threads that were replied to in this round. In the push-first default the commit is
already on origin, so every cited "Fixed in <sha>" is reachable before the thread is
resolved. (In the reply-first EXCEPTION -- Step 8.5, CR auto-review ON -- the replies go
out before the push, and this resolve runs after the push once guard-slice passes.)

### CodeRabbit threads -- `@coderabbitai resolve`

**Run this subsection only when this round's triage (Step 3) handled at least one CodeRabbit
finding.** A round with no CR findings posts no `@coderabbitai resolve` and reports nothing about CR.

Post `@coderabbitai resolve` ONLY once CodeRabbit itself is satisfied with every thread. A CR
root is satisfied when (a) CR EDITED it to append the line `✅ Confirmed as addressed by @<login>` (a
verified FIX), or (b) CR's LATEST reply in the thread has the line `✅ Review thread resolved.` and
does not say `remains open` (an accepted REBUTTAL). Each must be a whole line outside a code block. A thread merely RESOLVED by CR is NOT satisfied: `@coderabbitai resolve`
makes CR resolve every thread, including ones it just said are still open (#521). Check it
mechanically first (literal helper path from Step 0; the `pr_number` shell variable is set per
Step 0):

```bash
bash HELPER_DIR/pr-unreplied-comments.sh --cr-unconfirmed "$pr_number"
```

The check is PR-wide: it reads every CR root, including roots from earlier rounds, because
`@coderabbitai resolve` acts on every thread. Report its result as PR-wide state.

- **exit 0** (every CR root satisfied, or CR has no root comments): post the resolve:

  ```bash
  bash HELPER_DIR/reply-comment.sh "$pr_number" '@coderabbitai resolve'
  ```

  Exit 0 here only makes the resolve ELIGIBLE. It counts as posted only when this
  `reply-comment.sh` call itself exits 0; a non-zero exit (a failed GitHub post) is reported
  as not posted, never as posted.

- **exit 1** (the listed threads are not yet satisfied): do NOT post it yet. CR adds its marker or
  reply roughly 15-30s AFTER your reply, so exit 1 within about a minute of the replies is
  EXPECTED. Re-run the check with this ONE block, passed as a `run_in_background: true` command
  (never foreground). It is a bounded re-check of a single helper, not a watch, and it is the
  only loop this step sanctions; do not improvise another:

  ```bash
  rc=2
  for _try in 1 2 3 4 5; do
    sleep 30
    rc=0; bash HELPER_DIR/pr-unreplied-comments.sh --cr-unconfirmed "$pr_number" || rc=$?
    [ "$rc" -eq 1 ] || break
  done
  echo "cr-unconfirmed: rc=$rc"
  ```

  When it completes, READ ITS OUTPUT FILE for the `cr-unconfirmed: rc=<n>` line and act on that
  number, never on the notification's exit code (that is the wrapper's, not the helper's). If
  the line says `rc=1`, read
  each listed thread: a residual concern is a NEW finding, so disposition it FIX / DEFER / REBUT
  like any other and push; do NOT post the resolve. A line ending `FORCE-RESOLVED?(by <login>)`
  is a thread someone other than CR resolved, and one ending `RESOLVED-BY-CR-BUT-UNCONFIRMED`
  is one CR resolved without accepting it: raise either, never paper over it.
  Exit 1 with NO listed thread lines means a bad or stale helper (for example a deployed copy
  without the flag): treat it as exit 2.
- **exit 2** (could not determine: a gh/jq read failure, malformed data, or a usage error): stop
  and report. Never post the resolve on an unreadable state.

CR resolve also covers review body findings -- CodeRabbit tracks its
own outside-diff items and will mark them resolved when the underlying code
changes appear on the next push.

On a round with CR findings, report whether CR resolve was requested, or which threads are still
not satisfied.

### Copilot + Greptile + Codoki threads -- GraphQL resolve

Copilot (`copilot-pull-request-reviewer[bot]`), Greptile (`greptile-apps[bot]`),
and Codoki (`codoki-pr-intelligence[bot]`) threads must all be resolved via
GraphQL -- none of them has a `@<bot> resolve` slash command.

**NEVER `@`-mention Copilot** (#295). Unlike CodeRabbit -- whose mention is
load-bearing for acknowledgement/resolution -- Copilot NEVER responds to a mention:
`@copilot-pull-request-reviewer[bot]` is an inert login, not an invocation, so the
mention buys nothing (the reply still posts, cites the fix SHA, and resolves via the
GraphQL call below), and dropping it removes any premium-request doubt. And NEVER
write a bare `@copilot` in a PR comment -- that invokes the paid Copilot CODING AGENT
(agentic, spends premium requests), not the reviewer. The same holds for Greptile and
a legacy Codoki thread: resolve via GraphQL, do not `@`-mention.

The default
`--bot` regex on `resolve-threads.sh` is `copilot|greptile|codoki`, so a single
call covers all three bots when the IDs span them:

```bash
bash HELPER_DIR/resolve-threads.sh "$pr_number" "${comment_ids[@]}"
```

If you need to scope to a single bot (e.g. you triaged only Greptile in this
round), pass `--bot`:

```bash
bash HELPER_DIR/resolve-threads.sh --bot greptile "$pr_number" "${comment_ids[@]}"
bash HELPER_DIR/resolve-threads.sh --bot copilot  "$pr_number" "${comment_ids[@]}"
```

The script fetches all review threads, matches each ID to a thread whose first
comment's author.login matches the regex, and calls the `resolveReviewThread`
GraphQL mutation. It skips threads that are already resolved or whose author
doesn't match, and prints one line per thread.

**Only run this step when there were Copilot, Greptile, or Codoki inline comments in
the current round.** If none of those bots' comments were triaged, skip it silently.
A typical Greptile round is small (single COMMENTED review, often 1-3 inline
findings) -- don't skip just because the count is low.

Report the output (resolved / skipped lines) so the summary in Step 9 can
reflect thread resolution status across both bots.

---

## Step 8.5 -- Push order (default vs the one exception)

In the default flow the push already happened in Step 7. This section records WHY,
and the single case where you invert it. It mirrors the push-order rule in the
user-global CLAUDE.md; keep the two in agreement.

Both orders put the Step 5.6 fix-scoped hostile pass, when owed, right after the commit
and before ANY outward step. Push order decides push-vs-reply only, never when the review
runs: a review that starts after the push can no longer stop anything.

**DEFAULT = PUSH-FIRST** (commit -> pass -> push -> reply-with-hash -> resolve). This is the
standing order because CR auto-review is OFF org-wide (`.coderabbit.yaml`
`auto_review.enabled: false`): a push triggers no automatic re-review, and a
SHA-citing reply to a not-yet-pushed commit 404s (the #2038 failure). Push first so
the cited commit is reachable, then reply-with-hash and resolve.

**EXCEPTION = REPLY-FIRST** -- only when CR auto-review is ON for this repo (CodeRabbit
posts an unsolicited review with no trigger, i.e. it auto-dismisses + re-triggers on
every push). There a fix-round push races CR's automatic re-review and can auto-resolve
fresh threads before they are replied to. In that case invert (commit -> pass -> reply ->
push -> guard-slice -> resolve): post the Step 7 replies FIRST, then push here by running the
Step 7 GATED PUSH block unchanged (never a raw `git push`) -- annotating the replies "push
in-flight" so the re-triggered review never runs ahead of the thread handling. Then, now that the cited SHA is on origin, run the SKILL.md "Fix
round" `finding_channel.py guard-slice` check and resolve (Step 8) ONLY on a zero exit;
a non-zero exit means a reply cites an unpushed or unbound SHA, so correct those replies
before resolving anything (#458: guard-slice needs a pushed SHA, so under this exception it
gates the resolve rather than the replies).

Either way, "never ship with unhandled review" is enforced at the pre-MERGE ship-gate
(`ship-gate-preflight` + `pr-unreplied-comments`), NOT by push order. If a push fails,
explain why -- do not retry automatically. If a round was pushed before its owed pass,
report that plainly (Step 5.6): the late pass must clear before MERGE, recorded in the
Step 9 "Fix-scoped pass" field and checked at the SKILL.md MERGE-READY precondition; it
never counts as having gated the push.

---

## Step 9 -- Summary

**Build the summary deterministically from tracked variables.** Do not write it
freehand. Compute each field from the data already collected in earlier steps:

| Field | Source |
|-------|--------|
| PR link | `$repo` (Step 1) + `$pr_number` (Step 1) |
| Fixed count | `count(triage where category in {bug, spec-drift, test-gap})` |
| Dismissed count | `count(triage where category in {false-positive, wont-fix})` |
| Noted count | `count(triage where category == already-fixed)` |
| Replied count | total open comments from Step 3 |
| SHA | `git rev-parse --short HEAD` from Step 7 |
| Branch | `git branch --show-current` |
| Resolved | per bot that HAD findings this round. CR (CR rounds only, PR-wide state): `CR resolve posted` (check exit 0 AND the `reply-comment.sh` post exited 0) / `CR resolve post failed` (check exit 0, post non-zero) / `CR threads unsatisfied: <ids>` (check exit 1) / `CR resolve undetermined, stopped` (check exit 2). Copilot, Greptile, Codoki: GraphQL threads resolved / skipped |
| Fix-scoped pass | Step 5.6: `not owed` / `cleared before push` / `LATE (pending)` |

**Name only the reviewers whose findings this round handled.** A Copilot-only round's summary
never mentions CodeRabbit, and vice versa: no "CR resolve: n/a", no note that the push dismissed a
prior approval, no "needs a re-review", no "a CR pass is available". Triggering a review is the
maintainer's call, and restating that is noise. Where merge readiness is mentioned, derive it
from CI, threads and `mergeStateStatus`, never from any bot's approval state.

If the push printed the behind WARN: update-branch after Step 8, then resync the worktree (see Step 7 note).

Assemble and print:

```text
## Done -- PR [#$pr_number](https://github.com/$repo/pull/$pr_number)

- Fixed: $fixed_count comments (bug/spec/test)
- Dismissed: $dismissed_count comments (false-positive/wont-fix)
- Noted: $noted_count comments (already-fixed)
- Replied: $replied_count total
- Pushed: $sha to $branch
- Resolved: $resolve_status (only the bots that had findings this round; the CR part is PR-wide)
- Fix-scoped pass: $fix_pass_status (not owed / cleared before push / LATE (pending))
```
