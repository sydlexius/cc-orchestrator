# cc-orchestrator - Claude Code Project Instructions

A Claude Code team-agent orchestrator: a lead-orchestrated multi-agent pipeline for shipping
several PRs in parallel, plus the deterministic security floor and cross-session resource registry
it runs on. This file is hand-maintained (no `/init`); keep it accurate and lean.

## >> ON SESSION START / RESUME: read SESSION-STATE.md FIRST <<

`SESSION-STATE.md` (in this repo root; gitignored, machine-local) is the running checkpoint -
the top banner has current status + the next actions. It holds only NON-DERIVABLE intent +
pointers (#222); reboot-durable derivables (in-flight PRs via `gh pr list`, worktrees via
`git worktree list`) are RECONSTRUCTED on demand, not mirrored, and judgment findings keep a
durable home (the mirror-rule carve-out). Read it before doing anything when the
user says "pick up where we left off", "resume orchestrator work", "continue orchestrator", or
otherwise asks to continue. It supersedes any stale detail below it in that file.

## Style and conventions

(Style basics - no emoji, no em-dashes, Pacific-labeled times, TOML over YAML - are in the
user-global CLAUDE.md; not repeated here. Repo-specific deltas only:)

- Python: stdlib only, hand-rolled subprocess-driven test harnesses (no pytest). Lint gate is
  `ruff check --select F,E741` (E702 semicolons are the intentional harness style; do NOT "fix"
  them). Shell: `shellcheck` v0.11.0 clean (CI pins this exact version via the digest-pinned
  koalaman/shellcheck image, so a clean local v0.11.0 gate predicts CI - install v0.11.0 to match).

## Architecture

The repo is structured as a Claude Code plugin (and its own single-plugin marketplace):
`.claude-plugin/{plugin.json,marketplace.json}`, the skill under `skills/orchestrate/`, the runtime
under `scripts/`. The deterministic floor is intentionally NOT a plugin hook - it stays a
`settings.json` PreToolUse hook at the stable `~/.claude/scripts/orchestrate-guard.sh` path
(Option A; see `skills/orchestrate/design/DESIGN-plugin-floor-lifecycle.md`), so it survives plugin enable/disable/update.

Runtime (`scripts/`; canonical source is this repo):

- `scripts/orchestrate-guard.sh` - the single PreToolUse Bash deny authority (deterministic floor).
  Tier-1 = general bash-safety, MARKER-INDEPENDENT (every session): push-to-main/master (the bare
  name AND, since #480, the full-ref `refs/heads/main|master` spelling - safe-push's #466 shape -
  as a whole ref, so `refs/heads/feature/main`/`refs/heads/maintenance` still pass), bare
  `--force`/`-f` (not `--force-with-lease`), `git ... --no-verify` (any accepting subcommand),
  `gh ... --admin` (admin-bypass on `pr merge`), and (#333) the COMMIT-SIGNING BYPASS -
  `--no-gpg-sign` or `-c commit.gpgsign=<false|no|off|0|empty>` on any signing-bearing
  subcommand. Same argument as `--no-verify` (silence a gate to keep moving) and the same
  subcommand anchoring; the config leg matches ONLY the disabling values, so `gpgsign=true`
  and `tag.gpgsign=false` correctly ALLOW. Cost asymmetry is what earns it: caught at commit
  time the fix is `git commit --amend -S`, caught at a `required_signatures` merge gate it is
  a history rewrite + force-push that orphans every cited fix SHA. Tier-2 = orchestrate-MARKER-GATED merge: BOTH
  the `gh pr merge` CLI (`is_pr_merge`, #105) AND merge-by-API (`gh api ... pulls/N/merge`);
  a SOLO/non-marker session is never Tier-2-gated. #263 PIECE B: the `gh pr merge` CLI leg is
  RELAXED to ALLOW in a marker session iff a fresh session-scoped merge-auth token
  (`merge-auth/<session-key>`, armed by `orchestrate-authorize-merge.sh` only after the
  readiness oracle PASSed) has a `head_sha` matching the command's pinned `--match-head-commit`
  (deny on any doubt; local read, NO network I/O in the floor; merge-by-API stays hard-denied).
  #324: the per-clause deny loop's perf short-circuit is DERIVED from a PREFILTER FRAGMENT
  REGISTRY (`_PF_*` -> `_PREFILTER_PARTS`) instead of a hand-maintained parallel token list, and
  `--assert-coverage` proves no deny is unreachable behind it (see the floor rules below).
  `_session_keys()` is the guard's SINGLE key derivation, so the marker gate and the token check never drift; #312 keys off `$TMUX` when set, else `$CLAUDE_CODE_SESSION_ID` (tmux is NOT required for a gated session), and both gates match ANY candidate key. Fails OPEN on any
  internal error. Threat model = honest bot on the obvious path, NOT adversarial evasion (it is a
  guardrail, not a sandbox).
- `scripts/orchestrate-authorize-merge.sh` - the #263 Piece B lead helper (NOT the floor). On the
  human's "merge" go it runs the hardened `ship-gate-preflight` (the network readiness check, out
  of the floor) and ONLY on PASS captures the emitted `headRefOid` and writes a short-TTL, 0600,
  session-scoped merge-auth token the guard checks; the merge then pins `--match-head-commit <sha>`.
  Enables in-session merge (no separate terminal) without teaching the floor network I/O. Its only
  write is the local token; no gh/git remote mutation, no allow-list/floor change.
- `scripts/orchestrate-steer.sh` - the advisory WARN-level steering hook (#95), SEPARATE from the
  deny-floor guard. Exit 0 ALWAYS (never blocks); emits a `STEER:` nudge to stderr on seven rules:
  (1) a marker-gated mid-run edit of a canonical file -> log feedback instead (gated OFF for a `Read`
  so wiring the hook for Read never nags a reader). CANONICAL = SKILL.md/templates/guard/steer PLUS
  (#284) the Option-A-DEPLOYED helpers (`safe-push.sh`, `pr-*.sh`, `gh-*.sh`, `gate-runner.py`,
  `reply-comment.sh`, ...) and `commands/*.md` - they are canonical-source by the same argument as the
  guard, and their omission made a mid-run `safe-push.sh` edit SILENT (the #283 miss). Matched under a
  `scripts/`/`commands/` PARENT so a same-named file elsewhere is not swallowed;
  (2) a raw `gh api` mutation not via a `gh-*` wrapper -> use the wrapper (per shell clause, split by
  ONE linear-time, quote-aware awk scan in which every code frame - top level, `$(...)`, backticks, a
  `bash -c`/`eval` script, a heredoc fed to a shell - owns its own clauses, so a separator inside
  quotes never splits a call and a `|` inside `$(...)` never cuts the outer one; REST keeps the base
  -X/-f/-F/--field/--input test but is silent when every explicit method is a literal
  GET/HEAD/OPTIONS (#413; `-X POST` beside it, `-XPOST` or `-X "$M"` still warn); a `gh api graphql` call warns when its query DOCUMENT on the line is
  a `mutation` operation, or on an explicit `-X`/`--method PATCH|PUT|DELETE` (which GraphQL never
  takes, so that is a mis-aimed REST mutation); a `--jq` filter never counts, so GraphQL READS are
  silent, and with no document on the line and no such verb - `-F query=@file`, `--input`,
  `-f query="$Q"` - it is silent-on-doubt);
  (3) a raw `gh pr comment`/`gh pr create` (or its alias `gh pr new`) -> canonical path
  (reply-comment.sh/gh-comment.sh; /prep-pr) (#159; canonical-steering only - `merge` and the
  allow-listed lifecycle subcommands are NOT flagged; matched as a `gh [flags] pr [flags]
  create|comment|new` word sequence within one clause of any code frame, so `sudo`/`env`/`timeout`/
  `xargs`/`$(...)`/`bash -c`/`bash <<EOF` shapes warn, while a gh pr READ with a stray
  `create`/`comment` word, quoted prose (including a quote nested inside a `-c` script), comments, and
  heredoc bodies not fed to a shell are silent; unquoted echo prose is an accepted false positive). A
  fork-free prefilter keeps commands with no gh api/pr shape at base cost (a command with a
  backslash-newline bypasses it, since a continuation can split any word);
  (4) a redundant re-`Read` of a path already read this session with unchanged mtime+size -> skip the
  Read (#226; stateful per-session state keyed on the stdin `session_id`, marker-independent, advisory
  so the post-compaction re-read exception stays valid);
  (5) a marker-gated FOREGROUND `Agent` spawn (#231) -> give it a `name` AND omit the flag (BOTH halves:
  a name alone does not make it async; dropping the flag alone leaves it unnamed+backgrounded; in a mode that can
  prompt, allow its every call first, since even a named one stalls on a prompt), because a foreground agent BLOCKS the lead console for its whole run. Keyed on the EXACT shape: only an
  explicit `run_in_background: false` warns. The field is ABSENT (not false) when omitted and an Agent
  DEFAULTS TO BACKGROUND, so a naive falsy check would have fired on 28 of the 45 live spawns the #221
  spike captured and been WRONG on 13 - absent/true/malformed/non-Agent are all SILENT;
  (6) a PIPED `safe-push.sh` (#432) -> run it bare: a safe-push call at command position in a clause
  ended by a lone `|` (never `||`), judged by the same frame-scoped clause split as (2)/(3), so it
  fires inside `bash -c`/`$(...)`, through a QUOTED script path (a prose quote ending in
  `/safe-push.sh` re-exposes the name) and common wrappers (`timeout 60`, `nice`, `sudo -E`,
  `bash -x`, `/bin/bash`), while comments and quoted prose stay silent. Without `pipefail` a
  pipeline returns the LAST command's exit, so `safe-push.sh b 2>&1 | tail` reads a refused push as 0;
  (7) an EXPENSIVE GATE PROFILE (#343, OPT-IN) -> run the fast compile/vet step first: a repo declares
  its profile var(s) in `.gates.toml` `[steer] expensive_profile_env`, and a clause setting one to a
  value other than empty/`0` - bare, or as the WHOLE quoted word (`VAR="0"`, `VAR=''` are off; a mixed
  `VAR=0""` or `VAR="$V"` counts as set) - via `VAR=1 cmd`, `env VAR=1 cmd`, an earlier `export VAR=1`, on a gate
  (`gate-runner.py`, `pre-push-hook.sh`) or upload (`safe-push.sh`, `git push`) at command position
  warns; an upload at a HEAD with a passing `/prep-pr` receipt is named a DOUBLE SPEND. Same clause
  split as (2)/(3)/(6). Undeclared -> silent; the declaration is read (one `python3` tomllib fork, so
  rule 7 needs python3 >= 3.11 like gate-runner; without tomllib it is silent and `--self-test` SKIPS it)
  only after a fork-free `=`-plus-gate-word prefilter AND a fork-free check that `.gates.toml` names
  the key at all (a non-opted-in repo never forks). Accepted false positives: `export -n VAR=1; <gate>`
  and `export VAR=1 | <gate>` (the var never reaches the gate). An export/unset inside `bash -c`,
  `$(...)`, backticks or a shell-fed heredoc is SCOPED to that frame (it cannot reach the outer
  shell); `eval` shares the shell, so its export does. Concurrent-gate lock detection was SKIPPED
  and is no longer wanted: with a machine budget configured gate-runner takes machine-wide slot locks
  itself and waits (`scripts/gate_pool.py`), and a consumer's own lock has no declared path.
  Wired for Edit/Write/Bash/Read/Agent PreToolUse by `configure` (deployed Option-A like the guard).
  The `Agent` matcher is LOAD-BEARING, not cosmetic: without it the hook is never invoked on a spawn
  and rule (5) is DEAD CODE that fails open silently. Never duplicates
  or weakens a guard deny; opt out with `configure --no-steer`. Fails SILENT-OPEN.
- `orchestrate-resources.py` - cross-session port + data-dir lease allocator (flock-atomic JSON
  state). `stillwater` profile emits SW_* env (lease JSON on STDOUT, eval-able exports on STDERR);
  the encryption key is a 0600 file beside the DB, NEVER in env/.env.
- `scripts/orchestrate-setup.py` - doctor / up / down / configure, marker lifecycle, and a
  settings-cascade scan that FAILS LOUDLY if any allow-rule shadows the merge gate. `configure
  [--apply]` is the consent-based path that wires the floor hook + missing allow-list entries into
  settings.json, DEPLOYS the bundled guard to the stable `~/.claude/scripts/` path (so a fresh
  plugin install has a working floor; idempotent, refreshes a stale copy, warns on a missing source),
  DEPLOYS the bundled helpers (HELPER_NAMES) the same Option-A way (#133; #234 added
  `gh-react.sh`, #303 added `run-paths.sh`, and the elmer front half added `cr-quota-watch.sh`,
  `elmer-enqueue.sh`, `elmer-triage.sh` + `elmer-tick.sh` - for those the stable path is LOAD-BEARING, since it is what keeps the
  unattended loop inside the existing wrapper grant instead of needing a broad `gh` one; retiring
  any claude-kit symlink, backed up to `<dest>.bak`), DEPLOYS the orchestrate ROLE DEFINITIONS
  (#428: every `skills/orchestrate/agent-definitions/orchestrate-*.md`, discovered by GLOB so a new
  role cannot be silently left out) to USER scope `~/.claude/agents/` - not executable, a differing
  regular file backed up to `<dest>.bak` (VERIFIED) before replacement, a symlink dest moved aside the
  same way `_deploy_helper` does - and REFUSES (nonzero exit) a bundled source carrying
  `permissionMode`/`hooks`/`mcpServers` or frontmatter outside the STRICT GRAMMAR `_frontmatter` accepts.
  WHITELIST, NOT A KEY MATCHER: CC parses frontmatter with full YAML, so a flow mapping, an indented
  root, an anchor/tag, an escaped key or tab indentation can each carry a privilege key a line matcher
  never sees; anything outside the one shape a role needs is DOUBT, and doubt FAILS.
  A user-scope agent file is a PRIVILEGE SURFACE the merge-gate shadow scan never reads (a deployed
  `permissionMode` measurably escalated a default-mode parent in every repo, #426), so doctor HARD-FAILS
  those keys - and UNREADABLE/out-of-grammar frontmatter, because doubt must never read as "carries
  none" - on any deployed agent that is OURS by filename OR by frontmatter `name:`, found by a RECURSIVE
  walk (CC names an agent from `name:` and descends into subdirectories, so a prefix-only top-level
  scan missed both), WARNs on another tool's agent setting `permissionMode`, on the
  teammate-ignored `omitClaudeMd`/`effort`, and on a project `.claude/agents/orchestrate-*.md`
  (project scope outranks user scope). And (unless `--no-steer`) DEPLOYS + wires the advisory
  steering hook `orchestrate-steer.sh` for Edit/Write/Bash/Read/Agent (#95/#226/#231; doctor only ever WARNs about it),
  DEPLOYS this script to the stable path + wires a read-only SessionStart `init` advisory hook (#162;
  the `init` subcommand reuses the single `_scan_merge_gate_shadows` matcher to surface a `gh pr *`
  merge-gate shadow at session start - READ-ONLY, SILENT on a clean cascade, exit 0 on every path
  (fail-open); doctor stays the authoritative HARD-FAIL and only WARNs that the init hook is wired),
  AND (via two SEPARATE paths) (a) narrows any blanket `gh pr` allow-rule
  (`Bash(gh pr *)`/`Bash(gh pr:*)`) that shadows the merge gate down to the enumerated
  non-merge subcommands only (broader `gh *`/`*` shadows are surfaced for human resolution,
  never auto-rewritten), and (b) adds the explicit merge-scoped entry `Bash(gh pr merge *)`
  via the missing-allow path (parsed from required-permissions.md); doctor's `_is_merge_scoped`
  helper accepts an explicit merge-scoped rule as NOT a shadow (the floor backstops it); it
  shows the diff, writes only with --apply + a y/N, backs up, never clobbers an unparseable
  file, and reuses doctor's single shadow matcher.
  doctor stays read-only (it WARNs on a DIFFERING deployed guard) so "permissions are the user's to grant" holds.
  #327 defect 2: `check_toolinput_only_hooks` WARNs (never edits settings.json, never hard-fails)
  on a settings-cascade PreToolUse hook that reads `$TOOL_INPUT` - never delivered; Claude Code
  puts the payload on stdin - with no evidence of reading stdin, naming the file, the matcher,
  and the hook command, and pointing at the corrected stdin-first template in
  `skills/orchestrate/templates/required-permissions.md`.
  #346: with `teammateMode` pinned to `tmux` and `$TMUX` empty, doctor's not-in-tmux WARN drops the
  generic iTerm2/in-process fallback text (Claude Code falls back to in-process only in `auto` mode;
  read from the 2.1.283 binary, not live-verified) for mode-specific text: tmux absent -> teammate
  spawns FAIL; tmux present -> teammates land in a separate `claude-swarm-<pid>` tmux server the
  lead cannot see. Still a WARN, never a FAIL. The mode comes from the USER settings file only, so
  the text says it is based on the configured setting: a per-session `--teammate-mode` flag can
  override it and doctor cannot see that.
  #292/#327: the deployed-vs-bundled comparison is a BYTE-COMPARE and therefore DIRECTION-BLIND -
  it cannot tell which copy is newer, so it now reports DIFFER (not "STALE", which asserts a
  direction it never established) and names the deployed-is-newer case explicitly, where a blind
  refresh REVERTS a correct script. That case is real, not theoretical: an older plugin cache
  running configure, or an emergency deny applied straight to the deployed guard (#327) which a
  refresh would silently drop from the floor. The check is still not direction-AWARE (mtime is
  preserved by copy2 and so cannot order them; a real fix needs version/provenance), so the
  mitigation is RECOVERABILITY - EVERY deploy path (guard, helpers, agents, and since #425 steer,
  context-meter and the setup.py self-deploy) routes through the one `_backup_before_overwrite`,
  backing the overwritten regular file up to `<dest>.bak` (a symlink dest is moved aside) before
  replacing it, and REFUSES the overwrite (configure exits 1, loudly) if that backup cannot be made.
  A SYMLINK already at `<dest>.bak` is unlinked first, never followed: moving a symlinked dest aside
  leaves exactly such a link into the plugin source, and `copy2` through it would clobber the source.
  Steer/context-meter/setup deploy through one `_stage_backup_install`: stage the temp copy FIRST,
  back up, then one atomic `os.replace`, so a failed copy never leaves the stable path empty.
  The backup is VERIFIED to exist rather than inferred from the call succeeding: `shutil.copy2`
  onto a DIRECTORY does not raise, it copies INTO it, so a bare try/except reports a backup that
  is not there and then clobbers the original.
  GATE POOL (#539): `check_gate_pool` is WARN-ONLY (never a FAIL) and READ-ONLY: it creates and
  writes nothing in the pool home. Its locks are trial try-locks on tickets, taken under
  `admit.lock` when that file already exists as a regular file; `admit.lock` itself is taken with
  a non-blocking try retried for about 2 seconds, and if it stays held the ticket check is
  SKIPPED with one WARN (so a stuck evaluator can never hang doctor). No pool directory is one quiet PASS line. Else it
  path-loads the BUNDLED `gate-runner.py` to reuse its `_pool_config()` (one definition of what a
  config means; no `main()`, no bytecode written, nothing left in `sys.modules`; a load failure,
  `SystemExit` included, is one WARN) and WARNs on: a root that is not the user's own 0700
  directory, a config error, a `[pool]` table with no `budget`, a budget the TOML parse and the
  callers' text match disagree on (`POOL_BUDGET_LINE_RE`, a CROSS-PR CONTRACT: every command
  block that asks "is a budget configured" must use that same expression), each dead ticket of
  another protocol (`gate_pool.dead_foreign_tickets`; no evaluator ever clears one, so the user
  deletes it by hand), and, with a budget, each runner copy that is not pool-capable (the deployed
  leg, the bundled copy, each `orchestrate@*` `installPath` in `installed_plugins.json`), saying
  which part failed; pool-capable has THREE parts, all a text check of the copy: the `import
  gate_pool` statement, `gate_pool.py` beside it, and (A4) the line `POOL_WATCHDOG = 1` at
  COLUMN 0 (`POOL_WATCHDOG_RE`; indented, another value or another spelling reads as absent),
  without which an A1-A3 copy would pass while its SIGKILLed holder frees its slots beside
  running steps. Only then does the PASS line say the copies are "pool-capable". A configured
  `protocol` differing from the bundled `POOL_PROTOCOL` is a WARN
  (every gate exits 2); other cached plugin versions are ONE line. KNOWN LIMIT: doctor does not
  check that `slots/` and `waiters/` are usable directories, so a pool with a broken
  subdirectory can PASS doctor while a gate exits 2.
- `uat-autobuild.sh` - repo-agnostic UAT auto-rebuild watcher: polls a branch HEAD, runs a
  parameterized `--build-cmd` on a new commit, and swaps only that port's LISTEN-pid (lease-safe)
  to the fresh binary. Keeps the leased UAT binary current (the SKILL.md "UAT EVERGREEN" mandate).
- `scripts/orchestrate-status.sh` - READ-ONLY status oracle (#223, part of the #220 TL
  context-minimization epic): one compact line per in-flight PR (`#N state checks/review/merge
  unreplied`), COMPOSED from a single `gh pr view` plus `pr-unreplied-comments.sh --count-only`,
  so the lead reads ~one line per PR instead of raw `gh pr list` JSON. Charter invariant (asserted
  in its header): issues only `gh pr list`/`view`/`repo view` reads + the read-only helper, NEVER
  mutates, and is NEVER a reason to widen the `gh pr` allow-list. Fails soft per-PR, loud (exit 2)
  when it cannot determine the in-flight set.
- `scripts/gate_pool.py` - the MACHINE-WIDE GATE POOL (#539; design of record
  `skills/orchestrate/design/DESIGN-gate-pool.md`), so several worktrees gating at once cannot
  oversubscribe the machine. OFF unless the USER wrote a `budget` into
  `~/.claude/gate-queue/config.toml` (root override `GATEQ_HOME`); off, `gate-runner.py` never
  imports it and its output and exit codes equal goldens recorded before the pool existed. On,
  every gate-runner run takes its COST in budget units first (`[prep_pr] weight`, else Form B's
  effective `jobs`, else the WHOLE budget, so an undeclared gate runs alone) and waits: one kernel
  `flock` per unit under `slots/`, one flocked ticket per waiting or running process under
  `waiters/`, and ONE short lock (`admit.lock`) around every scheduling pass. No lock can go
  stale: the kernel drops each when its process dies. The POLICY is the pure `schedule()` (three
  classes, backfill bounded by a bypass count, one thing per worktree); a run started BY a holder
  in the same worktree goes under that holder's slots on three exact conditions (`GATEQ_HOLDER`,
  the `.nest` chain) instead of waiting on itself. THE CONFIG READER LIVES IN `gate-runner.py`
  (`_pool_config`), not here, because it must refuse a typo with the pool off: an unknown key
  inside `[pool]`, a value that is no positive integer, or a `budget` with no `protocol` exits 2
  for every gate, never "no budget". EXIT 75 IS "NOT RUN" (no slot within `wait_timeout_s`, or a
  nested run heavier than its holder): neither a pass nor a failed gate, and any older receipt is
  removed. The receipt snapshot and the `.gates.toml` read happen AFTER the grant. The module has
  no default home (its caller passes the root), starts no child but `git` (for the worktree key,
  resolved BEFORE `admit.lock`), and opens every lock descriptor non-inheritable. `POOL_PROTOCOL`
  is bumped when ordering or on-disk meaning changes; a process never schedules, rewrites or
  unlinks a record of another protocol. Deployed via `HELPER_NAMES`: a deployed runner with a
  budget and no module beside it exits 2. POOLED STEP PATH (A2, in
  `gate-runner.py`, reached ONLY with the pool on): a serial step runs in its OWN PROCESS GROUP
  (not a session, so its output still streams) with `/dev/null` as stdin; the runner FORWARDS
  SIGINT, SIGTERM, SIGHUP and SIGQUIT to that group, waits, sweeps the group (TERM, then KILL) on
  every exit path of the STEP, gives its slots back and then ends as the pool-off path ends for
  that signal (a KeyboardInterrupt, or death by the same signal). That holds for a signal DURING
  a step. A signal BETWEEN steps takes its default action, as with the pool off: the kernel frees
  the slot locks and the next evaluator clears the ticket file. SIGTSTP is NOT forwarded, and a step that
  reads or controls the terminal is unsupported with the pool on (stated differences). The whole
  run, serial or parallel, is killed at `job_timeout_s` (default 5400, counted from the grant):
  exit 1, `gate-runner: KILLED - exceeded job_timeout_s`, a fail receipt. That is a FAILED gate,
  unlike 75. The command and charter prose reads 75 as NOT RUN and runs a pooled gate in the
  background (`commands/prep-pr.md` "Machine gate pool"). The harness never lets a process die
  of SIGQUIT (macOS reports it as a crash): that case stubs the final die-of-signal step.
  NAMED HEAVY COMMANDS (A3): `gate-runner.py --pool-run <name>` runs a heavy NON-gate command
  (a race, mutation or fuzz run) that the repo declared in `.gates.toml` as a `[[pool.command]]`
  (`name`, `run`, a REQUIRED `weight`, an optional `timeout_s`). The name is the ONLY input: it
  must match `[A-Za-z0-9][A-Za-z0-9_.-]{0,63}` and exactly one declaration, any other argument
  exits 2 and none is forwarded, and `--receipt`, `--skip`, `--jobs`, `--memoize-dir` and
  `--shard` beside it are refused. With the pool on it takes a ticket of kind `named` at
  `min(weight, budget)` with the worktree claim, and its class is read from THAT clamped cost
  against the machine's `small_check_cap`, from nothing a caller can pass (0 at or below the
  cap, else 2); so on a machine whose `budget` is at or below the cap EVERY named command is
  class 0, whatever weight it declares. It nests under `GATEQ_HOLDER` exactly as a gate does. With the pool off
  it runs the command directly: no ticket, no wait, no module imported. Either way the command
  runs in the repo root in its OWN SESSION with `/dev/null` as stdin, forwarded signals and the
  same sweep, bounded by `timeout_s`, else (pool on) `job_timeout_s`, else nothing. The exit
  code is the command's own (124 killed at its bound, 128 + the signal when the run was
  signalled), so the run ENDS WITH ONE STDERR LINE: `POOL-RUN: <name> ran exit=<n>` or
  `POOL-RUN: <name> NOT RUN reason=<slug>`. NO SUCH LINE IS NEVER A RESULT, whatever the
  exit code: a runner that predates the flag warns, ignores it and runs the FULL GATE (NOT RUN),
  and a runner killed before the line leaves an UNKNOWN outcome whose command may still be
  running (for about a second, until the orphan watchdog below kills its group, or longer for a
  process the kernel will not kill), so a caller checks for it before any retry. That is
  why a caller first checks its leg with `grep -q -- '--pool-run' <leg>`, and why the dispatch
  in `main()` sits BEFORE `_parse_args`. A bad `[[pool.command]]` exits 2 for that invocation
  only and never affects a gate. The declared-name rule and its stated limit (a heavy command
  typed raw is neither budgeted nor excluded, and nothing detects it) are in the implementer,
  adversarial-review and adversarial-prep charters and in SKILL.md. `test-gate-pool-run.py`
  covers it, loading `test-gate-pool.py` as a module for its isolation pins and fixtures. It is
  split into `--part` steps the same way as `test-gate-pool.py` (below; its `MUTATION_PARTS` is 4,
  steps `test-gate-pool-run.<kind>`, the mutation ones `.mutation-K` singular because the plural
  names put 4 of its 6 parts on one macOS shard), and the lockstep checks both split harnesses.
  THE ORPHAN WATCHDOG (A4, `gate-runner.py`, NOT `gate_pool.py`: it works pool-off, where the
  module is never imported). A runner that starts step groups (the parallel path pool on or
  off, the pooled serial path, `--pool-run`; never the pool-off serial path, which stays
  byte-identical and starts nothing) starts ONE `python3 -I -c` child in its own session with
  `close_fds=True`, fed `+<pgid>` / `-<pgid>` / `S<path>` over its stdin pipe; on EOF (the
  runner died, SIGKILL included) it SIGKILLs every listed group, re-sends each second until all
  are gone (NO time limit), then exits. A step starts HELD (`_HOLD`: its shell reads one start
  byte from its stdin pipe, then takes `/dev/null` and execs `/bin/sh -c <run>` in the same
  pid), and the byte is sent only after `+<pgid>`, so a runner killed between `Popen` and the
  byte leaves nothing running. PRUNE ORDER: `-<pgid>` the instant the group is seen empty. The
  prune comes BEFORE the reap (`os.waitid` with `WNOWAIT` leaves the leader an unreaped zombie
  that keeps its number) ONLY for a leader that was ALONE in its group, on the pooled serial
  step sweep and the parallel leader poll, where the platform reports a zombie-only group as
  gone (macOS with Python 3.13 or later, where `os.waitid` exists; measured). Older macOS
  Pythons take the reap-first order below, and CI pins Python 3.12, so macOS CI exercises
  reap-first. Everywhere else the reap comes first and the narrow residual stands
  (milliseconds, needing exact pid reuse): the serial sweep's background-job branch,
  `_terminate_groups` (the cancel, overdue and give-up paths), parallel lingering groups, and
  Linux as coded (it counts the zombie as a member). LINUX ZOMBIES: `killpg(g, 0)` counts a
  zombie as a group member on Linux, so the WATCHDOG's "gone" test also reads `/proc`: a group
  whose members `/proc` shows are ALL zombies is gone (a zombie runs nothing), so a sweep ends
  even while the dead runner's step leaders wait to be reaped, or under a PID 1 that never
  reaps. No `/proc`, or a group `/proc` does not show, keeps the `killpg` answer (alive, on
  doubt). MEASURED in a Linux container (non-root): without it the `protocol` and `claim-fast`
  cases hang, exactly as the first PR #581 CI run failed. THE SWEEP CLAIM: with the pool on the grant writes `waiters/<ticket>.sweep`
  (`{pool_protocol, worktree, pid}`; a nested run its own
  `<holder ticket>.<its pid>.<random hex>.sweep`, whose record adds `nest`, the child lock it
  holds) under `admit.lock`, staged and HARD-LINKED into place so an existing path is REFUSED,
  never written over (PR #581 review: a reused pid must not hide a claim an orphan watchdog
  still holds), hands it to the watchdog, and keeps `admit.lock` until a try-lock on it
  FAILS (the WATCHDOG holds the lock, from its own open); `busy` counts every held `.sweep`
  (`held by sweep pid <n>`), a free one of this protocol is unlinked by any evaluator. A NESTED
  run also waits (never fails) while a held nested claim under its holder that is not one of
  its ancestors' exists, i.e. an earlier nested run is done but its watchdog still sweeps
  (`waiting for a nested sweep under this holder to finish`). So a
  SIGKILLed holder frees its SLOTS at once and its WORKTREE once its orphans are gone. With the
  pool on a watchdog that cannot start or take the claim is NOT RUN (exit 2, reason
  `pool-watchdog`); pool off it is one warning. An `S<path>` the watchdog cannot open or lock
  ends it at once (it kills what it lists, exits 3), so the claim fails fast instead of waiting
  `CLAIM_WAIT_S` under `admit.lock`, and the pool root is made ABSOLUTE where it is resolved (the
  watchdog runs with cwd `/`, so a relative `GATEQ_HOME` once made every pooled gate NOT RUN). `POOL_WATCHDOG = 1` is the marker doctor reads; `test-gate-watchdog.py` ties it to a
  working watchdog and mutation-proves the A4 row. STILL OPEN: the release is not cut, so DO
  NOT WRITE A BUDGET until it is; SLOTS are not held through the sweep (about a second of
  orphan load on top of a full budget); a watchdog killed together with its runner claims
  nothing; an interrupted pooled run leaves an older pass receipt in place, as pool-off does (it
  still binds its own tree).
  `test-gate-pool.py` mutation-proves
  both files against COPIES and pins `GATEQ_HOME` to a temp directory, as `test-gate-runner.py` does.
  Issue #570: run whole it took ~400 s and set the floor of every gate run and one macOS shard, so
  `.gates.toml` runs it as `--part` steps: `--part cases`, `--part baseline` (every case on a clean
  copy) and `--part mutations K/N`, the round-robin slice `rows[K-1::N]` of the mutation rows with a
  prerequisite scoped to the cases that slice uses. N is the harness's `MUTATION_PARTS`; no
  argument still runs the full harness. `test-ci-gates-lockstep.py` checks the steps cover every
  part exactly once and that no macOS shard owns more than ceil(parts/3) of them. The step names
  use a DOT (`test-gate-pool.mutations-K`) only because sha256 of the hyphen names piled 4 of 7
  parts on one shard; if N changes, re-check the cap (the lockstep fails loudly if it is broken).
- `scripts/orchestrate_schemas.py` - versioned schema registry + stdlib validator (#225, part of
  the #220 epic): one source-of-truth schema per structured artifact one agent writes and another
  reads (`gate-receipt/v1`, `finding-fix-list/v1`, `finding-reply-slice/v1`), so producers/consumers
  never drift. Python callers `import` it (`validate(name, obj) -> [errors]`); shell callers use the
  `--validate <schema> <file.json>` CLI (exit 0 valid / 1 invalid / 2 usage). Extra keys allowed
  (forward-compat). Human doc: `skills/orchestrate/templates/schemas.md`. Prerequisite for #229/#230.
- `scripts/finding_channel.py` - the finding-channel guard (#230, part of the #220 epic): the
  deterministic helper over the adv-review<->implementer loop's two-slice channel (the #225
  `finding-fix-list/v1` + `finding-reply-slice/v1` schemas). `validate` (schema + channel
  invariants), `liveness` (mtime signal fresh|slow|stalled|dead|missing), `guard-reply` /
  `guard-slice` (THE pre-reply guardrail: a `fix` reply's `fix_sha` must be PUSHED to
  `origin/<branch>` AND bound to its finding by a `Finding-Id:` commit trailer - ancestry alone is
  insufficient; a reachable-but-branch-absent remote is `not pushed` (exit 1), an UNREACHABLE remote
  is exit 2 (safe-block), never a stale false-pass). Reads git + JSON ONLY - no REMOTE mutation and no
  working-tree/index/history change (its one network op is `git fetch`, read-only to the remote: it may
  update the local object DB + remote-tracking refs, nothing else; git calls are non-interactive via
  GIT_TERMINAL_PROMPT=0 so an auth-required origin fails fast instead of hanging), no `gh`, no
  allow-list broadening. Exit 0/1/2.
- `scripts/planner_classify.py`, `scripts/uat-autobuild.sh`, `scripts/gh-*.sh` - the planner helper,
  the UAT auto-rebuild watcher, and the least-privilege gh wrappers. `gh-react.sh codoki-ack`
  (#234) is the canonical reader/actuator of the Codoki ROOT-SUMMARY ack (the 👍/👎 reaction on
  Codoki's issue-level review-summary comment - a surface with no `isResolved` that never appears
  in `reviewThreads`); `ship-gate-preflight.sh` FULL mode BLOCKs when a Codoki summary exists
  with no NON-BOT ack, PASSES on no-summary, and
  `pr-unreplied-comments.sh --audit` surfaces the summary's ACKED/UNACKED state (informational).
  #338: `gh-react.sh ack <pr> [--bot coderabbit|copilot|codoki|auto] [--react +1|-1]` is the
  BOT-AGNOSTIC actuator (default +1, `auto`): it reacts on each bot's ROOT object, resolved by
  AUTHOR + body marker (CR = its `summarize by coderabbit.ai` walkthrough), skipping any the
  current gh user already reacted to. Copilot posts a REVIEW, which has no reactions endpoint,
  so it is reported no-target, never guessed onto an inline comment. Exit 0 acked / 3 nothing
  to ack / 2 usage or ack FAILED. `codoki-ack` is kept as an unchanged alias; `ack` changes
  nothing ship-gate-preflight reads or blocks on.
  #334: the FULL-mode gating path now reads `mergeStateStatus` from the SAME snapshot as the
  checks and BLOCKS unless it is CLEAN/UNSTABLE/HAS_HOOKS/BEHIND. It previously fetched that
  field ONLY in DIAGNOSE mode, so the oracle could return PASS on a PR GitHub was actively
  BLOCKING (measured: an unsigned commit tripping a `required_signatures` rule the oracle does
  not evaluate rule-by-rule). The fix deliberately does NOT enumerate more rule types - that is
  the defect class, since a hand-picked subset silently treats the remainder as absent - it asks
  GitHub for its AGGREGATE verdict instead. BEHIND still PASSES by design (base-freshness is
  `base-freshness.sh`'s scope) but is REPORTED; UNKNOWN BLOCKS, because "still computing" must
  never read as "fine" in a fail-closed gate. #315: a null `reviewDecision` is now QUALIFIED in
  the PASS line (approved-on-head / nobody-reviewed / unreadable) instead of a bare `<none>`
  that read as "review state is fine" - REPORTING only, fail-soft, never changes the verdict.
  #375: FULL mode now also RECONCILES the rollup against an EXPECTED CONTEXT SET and BLOCKS
  naming any required check ABSENT from it. The prior guards were a COUNT plus a purely
  NEGATIVE scan, so a check that NEVER RAN was invisible: off a non-default base the ruleset
  targets `~DEFAULT_BRANCH`, nothing is violated, and #334's aggregate reads CLEAN correctly -
  which is why #334 does not cover this. The set is the UNION of the rulesets API
  (`rules/branches/<ref>`, needs no admin scope, fail-CLOSED) and legacy branch protection
  (best-effort: it 404s wherever it is simply unconfigured); they DISAGREE on this repo, 4
  contexts vs 1, so either alone under-reports. When the BASE requires no checks the DEFAULT
  branch's set is used, and the fallback is REPORTED, never applied silently. THE PREDICATE IS
  `has required_status_checks`, NEVER `has rules`: a ref can carry an auto-review-only ruleset
  with ZERO required checks, and a presence-keyed predicate would call that base governed,
  reconcile against an empty set, and pass the identical false green through a longer path.
  Every unreadable RULES-leg input BLOCKS, per the #334 UNKNOWN precedent; the best-effort
  legacy leg instead degrades with a loud NOTE, which is the asymmetry two sentences up.
  FULL mode only - `--diagnose`
  keeps its own narrower legacy-protection read.
  THE DEFECT CLASS IT KEEPS RE-GROWING is worth more than the feature: a status or a type
  that goes UNCHECKED turns "I could not read this" into "there was nothing to read", which
  routes to PASS, which arms the merge-auth token. It shipped SIX times across two rounds -
  `|| echo ""` on a lookup whose failure writes its BODY TO STDOUT (twice, the second time in
  the round that documented the first three comment blocks above the call site it missed);
  `jq -e .` proving a body is JSON but not that it is the ARRAY OF RULES contracted; an
  extraction jq whose status was discarded by plain assignment (pipefail never sees one); a
  `--jq` exit of 1 conflating "endpoint 404'd" with "filter failed on the body"; and a
  `select(. != null)` DROPPING a malformed context, which under-reports the required set.
  The structural lesson, now encoded: the type/newline invariant is asserted ONCE ON THE
  UNION rather than per-leg, because a rule applied at one call site and not its sibling
  reads as enforced while the other half sails through - which is exactly how the newline
  guard passed its own harness while the legacy leg still produced a live false PASS.
  Design of record: `skills/orchestrate/design/DESIGN-expected-check-set.md`.
  #301 PART 1 is the one change here that RELAXES the gate: CheckRuns are reduced LATEST-PER-NAME
  before evaluation, because GitHub CANCELS in-flight duplicates on every push and the flat
  evaluation blocked on the superseded corpse beside the later same-name SUCCESS. The sort contract
  is part of the recorded invariant, since both halves defend a distinct false-green: `startedAt` is
  the PRIMARY key (sorting on `completedAt` lets a stale SUCCESS outrank a newer IN_PROGRESS run,
  whose `completedAt` is null), and NULL TIMESTAMPS SORT NEWEST (so a QUEUED re-run beats an old
  SUCCESS and the gate blocks on the pending run). Only CheckRuns are grouped - StatusContexts and
  unknown-`__typename` entries keep their fail-closed path untouched. #301 PART 2: the PASS line may
  now carry a review-coverage `WARN` (no review covers the current head) or `NOTE` (coverage
  unreadable). ADVISORY and fail-OPEN by construction - it never changes the verdict, so anyone
  parsing the PASS line or reasoning about the fail-closed posture should read it as commentary.
  CODOKI IS NOT IN SERVICE (subscription lapsed 2026-07-12; no free tier). No trigger is ever posted
  and no check ever appears, so every Codoki gate ON A LIVE PR PATH is INERT BY DESIGN and PASSes on
  absence: `--codoki-gate` (what `pr-watch.sh` calls) and the FULL-mode root-ack gate. The STRICT
  `--codoki-only` mode is the EXCEPTION - it BLOCKs (exit 2) on a missing check by contract, so it and
  its only caller `codoki-quota-watch.sh` are now DEAD TOOLING: do not run them (a post-lapse PR gets a
  permanently wrong "keep waiting"). All of it stays in the tree deliberately; do NOT revive a trigger
  to make it "meaningful".
  The retired agent-judgment rules are archived in
  `skills/orchestrate/design/ARCHIVE-codoki-mechanisms.md`.
- `pr-unreplied-comments.sh --cr-unconfirmed <pr> [repo]` (and its advisory use in `ship-gate-preflight.sh`):
  the mechanical form of "post `@coderabbitai resolve` only once CR is satisfied". A CR ROOT is satisfied
  iff EITHER (a) its body has a whole line `✅ Confirmed as addressed by @<login>` (CR EDITS its own root
  after verifying a FIX), OR (b) CR's LATEST reply in that thread (in_reply_to_id == root, coderabbitai[bot],
  greatest created_at, then id) has a whole line `✅ Review thread resolved.` AND does not say `remains open`
  (CR's explicit acceptance of a REBUTTAL). Both lines must start at column 0 and sit OUTSIDE any fenced
  code block, case-sensitive: CR quotes code verbatim, so a substring match counted a quoted phrase. GraphQL `resolvedBy` confers NOTHING, and WHY: CR-resolved was DROPPED as a
  satisfaction signal because `@coderabbitai resolve` makes CR resolve EVERY thread, including ones it just
  said are still open (live: PR #521, last CR reply "This finding remains open."), which made the mode report
  all-satisfied on exactly the case it exists for. `resolvedBy` now only feeds tags. The mode lists every
  unsatisfied root, one line `<id> | <path>:<line> | <title> | replied:<yes|no> | resolved:<yes|no>`, plus
  ` FORCE-RESOLVED?(by <login>)` (resolved by someone other than CR) or ` RESOLVED-BY-CR-BUT-UNCONFIRMED`
  (resolved by CR, the #521 shape). EXIT 0 all satisfied (or zero CR roots), 1 some unsatisfied, 2
  undetermined (any gh/jq failure, malformed body, an unsatisfied root with no matching thread) or a USAGE
  error (never 1, which means "unsatisfied"). THE PREDICATE WAS CORRECTED TWICE BY LIVE DATA: a sweep of 36
  real PRs killed the marker-only rule and its wording canary (accepted rebuttals #509, #522, canticle#1233
  carry no marker), then #521 killed the resolvedBy-confers-satisfaction rule. A stub harness alone could not
  have found either; run a read-only mode against real PRs
  before trusting its predicate. A read failure never exits 0 (the "could not read" == "nothing to read" class). In
  `ship-gate-preflight.sh` FULL mode it only appends a WARN (exit 1, naming force-resolved threads, "not yet satisfied") or NOTE
  (anything else) to the PASS line, like the #301 coverage advisory: verdict and exit code are fixed first.
  `/handle-review` Step 8 gates the resolve post on it.
- `scripts/prose-lint.sh` - the outward-draft prose-lint adapter (#219). A THIN wrapper over
  `~/Developer/prose-tooling`'s `bin/prose_check.py` (reuses, does NOT reimplement, the Markdown-aware
  LanguageTool client + house-style config), so the prose cc-orchestrator EMITS (issue/PR bodies,
  comments) gets the same grammar/style checking as committed Markdown. Takes a draft file or stdin,
  rewrites the output path column to a `--label`, passes the client's exit contract through (0 clean/
  advisory, 1 blocking, 2 cannot-check = server-unreachable OR prose-tooling-not-installed - always a
  loud stderr, never a silent skip). Reads a draft + runs one fixed LOCAL command; no `gh`, no git/
  network mutation, no allow-list/floor change; stdin temp is 0600, cleaned on EXIT. Wired ADVISORY
  (never blocks) into the `/prep-pr` PR-body + `new-issue` issue-body draft flows; the advisory
  call-site soft-skips on exit 2, so a user without the machine-local tooling is never gated. Reached
  via the repo-local / `${CLAUDE_PLUGIN_ROOT}/scripts/` path (no stable-path deployment needed).
- `scripts/cache-reclaim.sh` - the `/reclaim-cache` helper: report-first build-cache disk reclaim.
  Default REPORTS `df` + the reclaimable caches (npm global cache; per-project Rust `target/` dirs
  found by scanning for a `target/` with a sibling `Cargo.toml` - the real Rust hog, regenerable;
  cargo registry, report-only behind the `cargo-cache` plugin) with the exact toolchain command for
  each. `--nudge` is `df`-ONLY (one advisory line at >=90% full, else silent) and is what
  post-merge-cleanup calls (a merge NEVER cleans - a global cache wiped mid-build in a sibling
  worktree corrupts it). `--yes <name|rust-project-path>` reclaims ONLY named targets via the
  toolchain's own clean (`npm cache verify`/`clean --force`, `cargo clean --manifest-path`) - NEVER a
  hand-rolled `rm` (registry/modcache files are read-only; only
  the toolchain deletes them). GO is intentionally omitted: no surgical reclaim (build cache
  self-trims; `go clean -modcache` is a full wipe). Reads-only in report/nudge; the operational modes
  fail OPEN (report/nudge/reclaim each exit 0, so the post-merge `--nudge` can never abort cleanup) -
  only a malformed invocation (unknown flag / bare trailing `--yes`/`--root`) exits 2; no gh/git/
  network mutation, no floor/allow-list change. Design + 2 hostile-review passes:
  `scratchpad`/design notes (concurrency-wipe hazard, wrong-signal, go-misdiagnosis all caught).
- `scripts/base-freshness.sh` - the git-only base-freshness check (#282). Answers ONE question: is
  <head> current with origin/<base>? The base is ALWAYS caller-supplied - it NEVER infers or
  hard-codes `main`, which is what makes a backport / release-base branch correct by construction.
  Non-interactive by construction (GIT_TERMINAL_PROMPT=0 + SSH_ASKPASS_REQUIRE=force with SSH_ASKPASS=<the first existing of /usr/bin/false, /bin/false>, set together only when the caller left SSH_ASKPASS_REQUIRE unset or empty - an explicit caller value keeps both untouched; `never` does NOT stop an ssh passphrase/host-key prompt on a controlling tty, `force`+false does and also fails git's HTTPS credential prompt fast; the
  script NEVER sets GIT_SSH_COMMAND, since CC Safety Net rule git.ssh-env denies any GIT_SSH*/core.sshCommand
  override and that denial blocked every command block running the helper, #568; a caller's own
  GIT_SSH_COMMAND passes through; `test-no-ssh-override.py` bans
  the override repo-wide), so an unreachable/auth-required origin fails FAST instead of hanging a
  push path. Best-effort `git fetch origin <base>` then `git rev-list --count`; exactly one labeled
  `freshness:` line every time: fresh / behind N (with the count + a refresh pointer) / unknown
  (unresolvable ref, fetch failure, shallow clone). EXIT CONTRACT: 0 for fresh AND unknown
  (best-effort degradation NEVER blocks a caller), 1 ONLY for a definitively-resolved BEHIND, 2 for a
  malformed invocation. Read-only: no `gh`, no remote mutation, no working-tree/index change. Used by
  the pr-shipper fix-round advisory and by open-pr-staleness-sweep.sh (which does NOT reimplement the
  fetch + rev-list idiom).
  #329/#330 WIRED IT INTO THE TWO PUSH-SIDE PATHS, where it existed but was never consulted - a
  check that is correct and unwired is indistinguishable from no check (the #324 shape). The two
  callers get DIFFERENT policies on purpose, because they hold different information:
  `safe-push.sh` stays GIT-ONLY and BLOCKS on a definitive BEHIND. It resolves the base from
  `--base <name>` or `origin/HEAD` and never calls `gh`: a `gh` lookup would put a network
  dependency (and a rate-limit/auth failure mode) on the most-used script in the repo. So it
  cannot know whether a PR was reviewed, and the caller DECLARES intent with `--stale-ok`
  (mirroring `--rewrite`). #492: `--stale-ok` no longer SKIPS the measurement, it downgrades a
  definitive BEHIND to a labeled `WARN` (count + "`gh pr update-branch <n>` AFTER this round's
  replies + resolves, before merge") and the push proceeds; the callers pass it where they know the
  PR is reviewed (`/prep-pr` Step 7 carries Step 1c's reviewed-WARN verdict, `/handle-review`'s
  gated push always does) and pass `--base` only for a non-default base. `--base` EXISTS SO THE OVERRIDE IS NOT THE ONLY EXIT: a backport off
  `release/1.2` measured against `origin/HEAD` yields a FALSE behind-count, and if the only escape
  were `--stale-ok`, backport authors would learn to reach for it reflexively - training an
  override to mean "dismiss the guard" rather than "the gate genuinely passed" (#345's corrosion).
  `/prep-pr` Step 1c already speaks `gh`, so it is STATE-DEPENDENT: it STOPS when refreshing is
  free (no PR, or a PR with no review activity) and only WARNS once the PR has been reviewed,
  because a HEAD-moving refresh there dismisses a bot's prior approval and disturbs the
  incremental-review delta. Its reviewed predicate is review ACTIVITY, never `reviewDecision`
  (null on exactly the PR carrying bot findings and cited fix SHAs), and an UNREADABLE count takes
  the WARN branch - fail toward surfacing, never toward acting. Both paths block ONLY on the
  helper's exit 1; unknown stays non-blocking on every path, and NEITHER ever suggests `--rebase`.
  ONE DELIBERATE ASYMMETRY: a helper MISSING on every leg is not "unknown" to `/prep-pr` Step 1c,
  which prints `freshness: NOT RUN` and STOPS (`fresh_rc=3`, the gate did not run - #438 review),
  while `safe-push.sh` still treats a missing helper as unknown and proceeds. That is safe because
  Step 1c runs BEFORE the Step 7 push, so the gate that STOPS has already fired; safe-push stays
  best-effort so a stripped-down install can still push. An unresolvable BASE stays unknown on
  both paths.
  GATE RECEIPT LEG (#318, `DESIGN-fixround-push-gate.md`): BEFORE freshness and any network step,
  `safe-push.sh` REFUSES unless a passing gate-runner `gate-receipt/v1` binds the pushed TREE
  (`tree_sha == refs/heads/<b>^{tree}`, so a post-gate squash still passes). The receipt is read
  from the git-dir of the worktree that has the branch CHECKED OUT (else the caller's), and that
  worktree must be clean. Fail CLOSED on doubt: the full `orchestrate_schemas.py` validator runs
  when found (repo/plugin legs; it is not deployed), and an inline check of the load-bearing
  fields always runs. `--ungated` is the declared escape for a push with no gate. It pushes the FULL refspec `refs/heads/<b>:refs/heads/<b>` (#466: a same-named tag made
  the bare name ambiguous) and ONE branch per call: a forwarded non-flag word (a second refspec) or
  `--all`/`--tags`/`--mirror` exits 2. A branch held by two worktrees, or mid-rebase in one, refuses.
  `/handle-review` pushes through it via one gated-push block.
  VERDICT LINE: every run (except `-h`) prints exactly ONE stdout line, from an EXIT trap so no path
  can skip it (`SAFE-PUSH: OK|REFUSED|ERROR|FAILED|USAGE|UNVERIFIED reason=<slug> branch=<b> ...`;
  all diagnostics stay on stderr). An exit no site recorded is ERROR (exit 1) before the push and
  UNVERIFIED (exit 3) after it, never a guessed FAILED; a signal is given its conventional nonzero
  code; the branch is sanitized so a newline cannot forge a second line; and a closed stdout never
  turns a verified push into a failure. A RECORDED verdict owns the exit code (a signal after OK
  still exits 0). Origin is read after EVERY push, whatever `git push` exited: the remote updates
  the ref before reporting status, so a lost response returns nonzero for a push that landed, and
  that case is OK labeled `push-exit=<n>`, never FAILED. It exists because agents kept following a verified push with their own `ls-remote`:
  the success line was one stderr note among many. OK is printed only after the post-push
  `ls-remote` matched the pushed SHA, so it IS the verification. An UNREADABLE origin is never
  guessed: before the push it REFUSES (it used to classify as a first push), after the push it
  retries 3x then exits 3 UNVERIFIED (it used to report a definite "ref absent", inviting a re-push).
- `scripts/open-pr-staleness-sweep.sh` - the merge-side open-PR staleness sweep (#282), called from
  `/post-merge-cleanup` with the just-merged PR (which it EXCLUDES). A merge advances the base and
  silently leaves every OTHER open PR behind it; this notices them. THE SAFETY HINGE is the reviewed
  predicate: reviewed = (reviews[] non-empty) OR (review-thread/comment count > 0) - deliberately NOT
  `reviewDecision`, which is NULL on a PR that has review COMMENTS but no submitted decision, i.e.
  exactly a PR carrying bot findings and cited fix SHAs. Routing: behind + NOT reviewed -> refresh
  with a PLAIN `gh pr update-branch <n>` (DEFAULT merge-commit mode, ADDITIVE); behind + REVIEWED ->
  SURFACE only, never mutated (a HEAD-moving commit dismisses a bot's prior approval and disturbs the
  incremental-review delta); predicate INDETERMINATE (unreadable/absent/malformed field, read failed)
  -> treated as REVIEWED -> SURFACE (fail toward surface, NEVER toward acting); update-branch
  unpermitted/failing -> degrade to REPORT-ONLY and continue. `--rebase` is NEVER passed on ANY path
  (it rewrites every commit SHA and orphans cited fix SHAs). FAIL-OPEN by contract, a DELIBERATE
  divergence from `stale-branch-sweep.sh` (which fails CLOSED because it DELETES): exit 0 on EVERY
  operational path including a read failure, so it can never block cleanup; exit 2 ONLY on a malformed
  invocation. Needs the maintainer-granted `Bash(gh pr update-branch *)` allow-list entry; without it
  the report-only degradation is the normal path. No floor/guard change.
- `scripts/stack-preflight.sh` - READ-ONLY pre-link checker for `/orchestrate:stack-prs`. `gh stack
  link` pushes by itself and skips safe-push's checks, so this re-asks them per slice (bottom to top; a
  slice is a PR number if all digits, else a worktree dir - write a numeric path as `./42`): no slice,
  at ANY position, may BE the trunk, the default branch (BOTH the LIVE one from `git ls-remote --symref
  origin HEAD` and the cached origin/HEAD, which goes stale after a remote rename; resolved even when
  `--base` names another trunk, since the floor protects the default branch by NAME), `main`, `master`
  or `HEAD` (link would push it past the floor; exit 2). No gh-derived NAME reaches git: a PR slice's
  head is fetched as `refs/pull/<n>/head` (n is the validated PR number, so fork PRs work and a
  `--upload-pack=` headRefName never reaches git) and used only as a validated 40-hex SHA (validated by
  explicit checks, never `assert`, which `python3 -O` strips) - the command-line `--base` is the one
  name that does, a validated PLAIN branch name (dash-led, `HEAD` and `refs/*` refused) that reaches
  base-freshness's fetch unqualified - clean worktree, passing receipt bound to the branch tree, bottom
  slice fresh vs the trunk (`--base`, else the live default, else origin/HEAD), each upper slice
  contains the lower tip, PR slices OPEN and chained, and every PR head RE-READ just before PASS (moved
  or unreadable -> 2). Exit 0/1/2; any read failure or unknown freshness is 2, never a pass. Calls
  `base-freshness.sh` from its OWN directory, never the cwd. Not in HELPER_NAMES (plugin/repo legs only).
- `scripts/cr-quota-watch.sh` - READ-ONLY surfacer for CodeRabbit's own quota announcements. It
  POSTS NOTHING, so it can never spend a review slot and needs no trigger authority (triggering a
  CR review stays the maintainer's exclusive purview). It exists because CR already reports its
  remaining quota and a human never sees it: the better of the two signals rides the ack of a
  review CR just performed, wrapped in a `<details>` block GitHub renders COLLAPSED, so the
  visible summary is only "Action performed". TWO NOUN PHRASES carry it and a matcher tuned to one
  silently misses the other ("your next review will be available in N" vs "your next INCLUDED
  review will be available in N"); durations are always RELATIVE and real messages include a
  SINGULAR "1 minute." and a different unit "4 seconds.", so a naive `(\d+) minutes` breaks. The
  match is case-insensitive with "will be" optional (#454: CR's summary banner reads "Next included
  review available in N"). Each deadline is computed from that comment's OWN timestamp, because
  CR's limits are adaptive and the countdown is NON-MONOTONIC (53 minutes, then 51 minutes an hour
  LATER) - counting down locally from an old reading is wrong by construction. A LIMIT is dated by
  `updated_at` (CR edits its summary in place), an "available now" only by `created_at`, and among
  limits newer than the newest "available" the LARGEST deadline wins: an unrelated edit can move
  `updated_at`, so "newest signal wins" let an edited old comment outrank a live longer limit
  (#454 review). Every tie-break fails toward "limited" (fewer posts). A gh read OR jq failure
  exits 2, NEVER 0: reporting "no limit" because the read failed is a false all-clear.
  ACCOUNT-WIDE (#456): CR's limit is per ACCOUNT (a review on one PR moved ANOTHER PR's
  countdown, measured), so it reads the queried PR PLUS the 10 most recently updated PRs
  (`state=all`, one bounded `gh api` list read, no new grant) and applies the rule above across
  all of them; a failure reading the list or ANY scanned PR (an EMPTY body included) exits 2,
  and so does a recognized notice with no parseable timestamp (it cannot anchor a ceiling). COMPOUND durations (#467,
  "1 hour and 5 minutes.") are summed; a recognized limit phrase whose duration still does not
  parse is LIMITED ("deadline UNKNOWN", exit 1) with an assumed 1h ceiling, then EXPIRED: never
  "no limit" (the old false all-clear), never infinite (one such notice would wedge the loop),
  and 1h because a longer CR throttle has not been seen in a long time (a short guess is
  recovered by elmer-tick's #455 re-admission).
  Only `coderabbitai[bot]` counts, and the matcher demands CR's exact relative-duration shape -
  the retired Codoki used an ABSOLUTE UTC timestamp and transcripts are full of them. CR DOES
  publish a REMAINING-SLOT COUNT (survey 2026-09-26, 488 PRs / 12 repos, the MAJORITY form): the
  summary banner "Included review availability: N reviews are currently available ... allowance
  at A per hour" (older form "... up to A included review per hour; N remain"). A ZERO count has
  NO countdown and takes the UNKNOWN path (LIMITED, 1h ceiling, dated by `updated_at`); N>0 is an
  "available" signal dated by `created_at` ONLY, like "available now", since an unrelated edit
  can move `updated_at` without refreshing the count. The count is only as fresh as CR's last summary edit, and with no banner
  or countdown in the scan "no announced limit" still means EITHER plenty of budget OR one review
  from the wall.
- `scripts/elmer-enqueue.sh` - the RECEIPT-GATED queue writer for the unattended review requester
  ("elmer"). A TL files a request; a separate single writer is the only thing that ever posts.
  THE POINT: a TL must not be able to queue a review for code that never passed `/prep-pr`, and
  that is enforced MECHANICALLY - `/prep-pr` now runs `gate-runner.py --receipt` (a byproduct that
  never changes the gate's verdict), and enqueue REFUSES unless the `gate-receipt/v1` exists,
  validates, says `result=pass`, names `gate-runner` as producer, AND carries a `commit_sha` equal
  to the PR's CURRENT head. That last check is load-bearing: a TL who gated then pushed twice
  holds a receipt whose commit no longer matches HEAD, so the request is refused with a pointer
  back to `/prep-pr`. Same VERIFY-DO-NOT-CLASSIFY shape as #337 - check the fact, never the claim.
  Threat model matches the floor (an honest TL on the obvious path, NOT an adversary): the
  producer/schema checks reject a wrong-tool or hand-rolled artifact, not a determined forger.
  The receipt path is `$(git rev-parse --git-dir)`, NEVER a literal `.git/` - in a worktree `.git`
  is a FILE pointing into `.git/worktrees/<name>`, so a literal path is unwritable exactly where
  this workflow normally runs, and `--git-dir` is also naturally per-worktree. IDEMPOTENCY is
  structural: an entry sits in `inbox/` until triggered then moves to `drained/`, and a PR+SHA in
  EITHER is never queued again (except a record elmer-tick renamed `*.readmitted-<id>.json`, #455) - asking GitHub "has a review happened" would be RACY, since CR
  takes minutes to post and a tick 30s later would fire twice. `full` review is refused outright
  regardless of what a caller asks (it re-surfaces resolved threads and owes a human decision); a
  gh read failure exits 2 rather than enqueuing. Reads a PR + writes one LOCAL queue entry: no
  posting, no gh mutation, no allow-list or floor change.
- `scripts/elmer-triage.sh` - the MECHANICAL triage drop: one maildir entry per PR, composed from
  EXISTING read-only helpers (`orchestrate-status.sh` for state/checks/review/merge/unreplied,
  `pr-read-comments.sh` for the finding bodies), so a TL wakes to a digest instead of a raw comment
  dump. NO MODEL IS INVOLVED - that is deliberate, and is what keeps the loop a DUMB PIPE: the
  deterministic parts of triage cost nothing, never go stale, and cannot stall on a permission
  prompt. THE ONE NON-OBVIOUS FIELD is `triaged_sha`, written on its OWN LINE so a consumer greps
  it rather than parsing prose: a report is only valid for the code it was computed against, so a
  reader compares it to HEAD (equal -> live, different -> re-derive). That check is what would make
  an OPTIONAL model-driven triage safe to layer on later - it makes staleness DETECTABLE rather
  than assumed. FAIL-SOFT BY CONTRACT: every composed read may fail and a failure is RECORDED IN
  THE ENTRY, never omitted - an entry quietly missing its findings section reads as "no findings",
  the dangerous direction. A per-PR failure is reported and skipped (one 404 must not cost the
  other four reports), and a re-run REPLACES an entry rather than leaving two rival reports for one
  PR. Read-only: composes read-only helpers + one `gh pr view`; never posts, never mutates.
- `scripts/elmer-tick.sh` - THE ONE WRITER of the elmer loop, and the ONLY thing in the repo that
  posts a CodeRabbit review trigger. It exists under a NARROW user-global CLAUDE.md carve-out
  (approved 2026-07-30) which does NOT grant an agent trigger authority: it records that the
  maintainer MECHANIZED HIS OWN trigger, delegating the TIMING to a script whose behavior is fixed
  in reviewable code instead of per-invocation judgment. Every bound is enforced HERE, so widening
  any of them means amending CLAUDE.md FIRST: one writer, queue-derived only, `@coderabbitai review`
  (incremental) ONLY with `full` REFUSED at the posting site (not merely at enqueue - a hand-edited
  entry is exactly the smuggling path), a hard posts-per-hour cap, and silence on any unrecognized
  state. THE LOCK is a `mkdir` not an `flock` (absent from stock macOS): atomic everywhere that
  matters and correct without a liveness probe, with a stale-age break so a tick killed before its
  EXIT trap cannot wedge the loop forever; contention exits 0 and SILENT, because a second
  `/elmer-loop` window is a normal thing for a human to open, not a fault. THE CAP counts
  `drained/` records rather than a counter file (which could drift while looking authoritative) and
  fails toward FEWER posts - an unreadable record COUNTS as a recent post, never discounted.
  ONE entry per tick is CORRECTNESS, not throttling: CR's countdown appears only once its limit is
  already reached, and its remaining-slot banner is only as fresh as the last summary edit (the
  account may have spent those slots since), so an all-clear reading can still be one review from
  the wall, and batching on it would blow past that wall unseen.
  Quota is queried BEFORE posting (whether a trigger during a limit burns the slot is UNMEASURED,
  so the conservative order is the one that cannot be wrong) and a quota READ FAILURE never falls
  through to a post. THE DRAIN RECORD is the idempotency mechanism, written the instant the post
  succeeds: asking GitHub "has a review happened" would be RACY the dangerous way, since CR takes
  minutes to post and a tick 30s later would fire again. RE-ADMISSION (#455) keeps that: a later
  tick re-queues a drained entry ONLY on positive evidence - the FIRST `coderabbitai[bot]` issue
  comment created after its `triggered_at` contains the exact "Review rate limited." (the post
  reviewed nothing), the record is the NEWEST for its PR within the hour, and the head is unmoved.
  The commit point is one rename to `<stem>.readmitted-<comment id>.json`, kept in `drained/` so the
  cap STILL counts the post, freeing the name so enqueue (exact-name check) no longer reads it as
  ALREADY TRIGGERED. AT MOST ONCE PER PR+SHA: a countdown-less rate-limit reads as a CLEAR quota,
  so re-admitting on each new reply looped the whole hourly budget into an active limit; and the
  re-admitting tick posts nothing. A failed re-queue renames the record back so the next tick
  retries (that tick still posts nothing). No reply, other text, an unparseable bot timestamp, or a gh read
  failure leaves it drained. The trigger is a FIXED literal, never
  composed from entry data. Exit 0 for every no-op (empty queue, throttled, cap spent, lock held -
  a timer-driven loop must not read those as failure), 1 for a refused entry (left queued), 2 for
  any setup error including a gh/quota read failure or a drain that failed AFTER a successful post.
- `scripts/run-paths.sh` - THE single producer of a worktree's run-artifact directory (#303),
  SOURCED (never executed). Exports `CC_RUN_ROOT`, `CC_RUN_DIR`
  (`<XDG_CACHE_HOME>/<repo-prefix>-run/<basename>-<sha12>`), and `GOLANGCI_LINT_CACHE`
  (`$CC_RUN_DIR/golangci`). It exists because a SHARED consumer (`cleanup-worktree.sh`, which runs
  in every worktree) previously depended on a PER-REPO producer with the contract living only in a
  comment: the producer wrote `<basename>-<sha12>`, the consumer removed `<basename>`, so removal
  never matched and 170+ stale dirs (922M) accumulated. One producer makes that drift
  UNREPRESENTABLE rather than merely detectable. TWO MODES: `CC_RUN_WORKTREE` SET (consumer) hashes
  the handed-over path string VERBATIM - no `git worktree list` lookup, no realpath, no existence
  check, which is LOAD-BEARING because cleanup must compute the same path for an already-removed or
  pruned worktree, exactly when a lookup returns nothing; UNSET (dev) resolves the current worktree
  by matching `$PWD` against the porcelain list and returns the RECORDED string - deliberately NOT
  `git rev-parse --show-toplevel`, which realpath-resolves and hits the macOS /tmp vs /private/tmp
  divergence (resolution may PICK the record; only the recorded string is ever hashed). SOURCING
  CONTRACT: never leaks `set -e`/`-u`/`pipefail`, never aborts the sourcing shell, degrades every
  failure to an EMPTY `CC_RUN_DIR` that consumers' `[ -d ]` guard skips (loud on stderr, never
  silent). That contract is NOT free: every file-scope command substitution is `|| <empty>`-guarded
  and the internal `git | awk` carries `|| true`, because a caller running `pipefail` surfaces a
  git that exits 128 as the PIPELINE's status and the caller's errexit then kills the sourcing
  shell (`_ccrp_current_worktree` is only accidentally immune - `local` masks a command's status).
  The harness sources under full `set -euo pipefail` with a git stub that CAN fail; a `set -eu`
  harness with an always-succeeding stub cannot construct the abort at all.
  Creates the dir 0700 by default; `CC_RUN_NO_MKDIR=1` computes the path only (what
  cleanup uses, so it never resurrects the dir it is deleting). The per-worktree
  `GOLANGCI_LINT_CACHE` makes cross-worktree stale-path lint phantoms IMPOSSIBLE rather than
  cleaned-up-after; GOCACHE is untouched. Downstream repos keep a 2-line shim
  (`SW_RUN_DIR="$CC_RUN_DIR"`). Pure path/env producer: reads `git worktree list`, hashes, exports -
  no `gh`, no network mutation, no floor/allow-list touch. Deployed via `HELPER_NAMES`.
- `scripts/cleanup-worktree.sh` - post-merge worktree + branch removal. Two structural properties
  earned the hard way. (1) ORDERING (#302): ALL local cleanup (run-dir rm, lint-cache clean) runs
  BEFORE any network call, and every command that could abort above it - `git worktree remove`
  (which refuses on a dirty worktree), `git worktree prune`, `git fetch --prune` - is
  failure-TOLERANT and reports rather than exiting. It used to sit at the end, downstream of the
  remote DELETE and the prune, so under `set -euo pipefail` the MOST COMMON path - a squash-merge
  with auto-delete-branch, whose DELETE returns 422 - aborted above it and neither step ever ran.
  A failed worktree removal is the one case that deliberately KEEPS the run dir: the worktree is
  still live and its run dir may hold an in-flight gate's lock, so reclaiming it there would be a
  concurrency wipe (a worse bug than the leak). It also KEEPS the branch, local AND remote (#421):
  the surviving worktree still has it checked out, so `git branch -d/-D` refused and `set -e`
  aborted above the prune; the branch deletes are now gated on removal success, the prune still
  runs, and the script exits 1 ON PURPOSE (an incomplete cleanup must not read as done).
  It REFUSES (exit 1, nothing touched) to remove the worktree holding the caller's cwd (#448): a
  vanished cwd locks the session out. `pwd -P` on both sides, trailing-slash match so a sibling
  sharing a name prefix is not caught; if EITHER path cannot be resolved it also refuses (fail
  closed: containment unknown is not containment ruled out).
  (2) VERIFY, DO NOT CLASSIFY (#337): the remote-branch delete decides
  success with `git ls-remote --exit-code`, not by grepping the HTTP status. Ref absent = success
  whatever the API said; ref present = a real failure that surfaces the captured stderr and exits 1.
  This is immune to every status-code variation (a widened `404|422` grep would swallow genuine
  422s, and matching the message text pins on error PROSE, not a contract) and matches the house
  pattern - `safe-push.sh` verifies the remote ref MOVED rather than trusting an exit code. The run
  dir comes SOLELY from the sourced `run-paths.sh` (captured BEFORE `git worktree remove`); no path
  is reassembled and no hash computed here. The blunt global `golangci-lint cache clean` stays as a
  MID-TRANSITION fallback for worktrees predating per-worktree-cache adoption, opt out with
  `CC_SKIP_GLOBAL_LINT_CACHE_CLEAN=1`; it runs under `env -u GOLANGCI_LINT_CACHE` because sourcing
  the producer EXPORTED that variable into this shell, and golangci-lint honors it over the default
  location - without the `env -u` the fallback would clean the per-worktree cache just deleted with
  the run dir and NEVER the shared one, leaving it inert while still logging a clean (the harness
  therefore asserts the ENVIRONMENT of the call, not just its argv).
- `scripts/prefs-coverage.py` - opt-in UI-preference-coverage HARD-GATE (a repo enables it by adding a
  `.prefs.toml` + a `.gates.toml` step; schema `skills/orchestrate/templates/prefs.toml.md`). For each
  `[[pref]]` it greps the directly-changed governed surfaces for the pref's `verify` regex; a governed,
  changed surface that misses the mechanism is a hard failure unless an `[[exempt]]` block covers it.
  Executes `git` ONLY - a repo-declared `list_cmd` drift-check was dropped for RCE safety (#201).
- `scripts/settings-scrub.py` - REPORT-ONLY, ON-DEMAND scan of the settings cascade for credentials
  stored inside permission rules (#393; design `skills/orchestrate/design/DESIGN-settings-credential-scrub.md`).
  "Always allow" stores the approved command line VERBATIM, so a secret passed on argv becomes a
  plaintext secret on disk. Discovery REPLICATES `orchestrate-setup.py` `_cascade_files()` (harness
  asserts parity; `ORCHESTRATE_SETTINGS_FILES` replaces it), then dedups by resolved path. Carriers:
  credential-named `KEY=VALUE` prefixes (quoted, and every one on the line), Authorization/key
  headers, tool-scoped short flags, long credential flags, `://user:pw@`, known token prefixes, and a
  MALFORMED `op://` reference (`op run` fails OPEN on one). Flags only non-placeholder (word-like
  values excluded except on password carriers) AND high-entropy; the report names what it MISSES.
  EXIT: 0 no findings FROM THE CONFIGURED DETECTORS (never "no credential exists") / 1 findings /
  2 could not determine (a present file unreadable/unstat-able/malformed, any internal error, or
  bad invocation), and 2 OUTRANKS 1.
  NO output path prints a value (shape + SHA-256 prefix only); unredacted detail only via
  `--detail-file`, CREATE-ONLY (O_EXCL; any existing or settings path refused), 0600 via fchmod. It
  NEVER writes a settings file: the consented redact is a follow-up on #326; no `--yes` path exists.
- `test-ci-gates-lockstep.py` - the CI/`.gates.toml` lint LOCKSTEP guard (#364). The two lint
  enumerations are HAND-MAINTAINED and nothing compared them, so they drifted until CI
  shellchecked 28 of the 37 scripts the local gate covered - `orchestrate-authorize-merge.sh`
  (which arms the merge-auth token the FLOOR reads) among the nine CI never linted, plus 19
  ruff targets. A re-sync alone would have fixed today's drift and guaranteed tomorrow's, so
  this asserts the invariant instead, same shape as `test-version-lockstep.py` and the #284
  exact-count check. THREE checks, because two of them pass while the invariant is broken:
  set equality in BOTH directions (a CI-only entry is a stale path that lints nothing yet
  reads as coverage); a PARSE-SANITY FLOOR before any verdict (an empty parse compares {} to
  {} and passes - exactly how a drift guard becomes decorative, and the #330 lesson about a
  wrong pattern reading as a real defect); and a FILESYSTEM CROSS-CHECK, since the two lists
  can AGREE and both omit a script that exists. Stdlib only, no network.
  #379 extended the same checks to the `python3 test-*.py` HARNESS STEP lists (16 of 42 gated
  harnesses never ran in CI). That half is now DERIVED, a deliberate REVERSAL of the original
  "do not derive CI's list from `.gates.toml`" decision: CI ran all 46 harnesses as SERIAL
  Actions steps (375s macOS / 230s ubuntu, nearly all subprocess-spawn cost), so each OS leg
  now runs `python3 scripts/gate-runner.py --jobs 4 --skip ...` (same `exclusive`
  barriers as local), so there is no second harness list to drift. #544: the macOS leg is
  SHARDED, 3 runners each running `--shard K/3` (`gate-runner --shard K/N`, a sha256-of-name
  partition, computed from the full list so `--skip` never moves a step), and the required
  context `gates (macos-latest)` is minted by a separate AGGREGATE job (`if: always()`, passes
  only on an exact `success` shard result); Linux stays one unsharded step. That rests on unique,
  explicit step names (CI deselects by name via `--skip`, and a reused name would deselect two),
  which gate-runner refuses under `--skip` and this harness asserts. The trade-off
  accepted: CI depends on parsing `.gates.toml`. The harness now asserts CI CANNOT SILENTLY
  STOP running that list: one unsharded Linux gate-runner `run:`; on macOS the same `--shard N`
  everywhere, K values exactly 1..N, the shards' union (via gate-runner's own hash) equal to the
  leg's steps minus `CI_SKIP`, none in zero or two shards; an aggregate job named
  `gates (macos-latest)` that `needs` the shard job, runs `if: always()` and fails unless the
  result is exactly `success`; the ubuntu matrix exactly `[ubuntu-latest]` (the required check
  names); no `continue-on-error` anywhere; `--jobs N>=2`; each leg's `--skip`
  set EQUAL to its `CI_SKIP` table (every entry a WRITTEN REASON naming a real step: lint on
  both legs, `test-orchestrate-setup` on macOS), and no CI-run step `required = false` or
  carrying `skip_if_absent`/`skip_if`. The FS leg still requires every `test-*.py` to be a
  `.gates.toml` step. shellcheck/ruff keep their dedicated Linux CI steps (digest-pinned image,
  Linux-only ruff), so their lists stay hand-maintained and keep all three checks. A 57-case
  MUTATION SELF-TEST proves each check fails when its invariant breaks. gate-runner's
  `--skip <name>` (repeatable, default off) exits 2 on a name matching no step, on Form A /
  the fallback chain, and beside `--receipt` (a receipt never attests a caller-chosen subset); `--shard K/N`
  is refused the same three ways and on a malformed value or a duplicated step name.
- `test-orchestrate-{guard,resources,setup}.py`, `test-planner-classify.py`, `test-gh-wrappers.py` -
  the proof harnesses (kept at repo root; dev tooling, not shipped in the skill).

Skill definition (`skills/orchestrate/`): `SKILL.md` (lead playbook) + `templates/` (per-role
charters + schemas) + `DESIGN-*`/`PLAN-*`/`ROADMAP-*` (under `skills/orchestrate/design/`). The
reusable `engage-ralph-loop.md` adversarial-critic-loop brief lives at the REPO ROOT (named to
disambiguate from the `/ralph-loop` skill), not inside `skills/orchestrate/`.

## Gates (run locally; CI enforces them)

The AUTHORITATIVE gate definition is now `.gates.toml` at the repo root (read by
`scripts/gate-runner.py`; `/orchestrate:prep-pr`, `/orchestrate:handle-review`, `/orchestrate:review-stack`, and the
optional `scripts/pre-push-hook.sh` all delegate to that one runner). Run the
whole set with `python3 scripts/gate-runner.py`. The command listing below is
kept for human reference and is DERIVED from `.gates.toml` (keep the two in
sync); it is also the fallback gate-runner would run if `.gates.toml` were
removed.

Two optional gate-runner flags (both OFF by default, ZERO behavior change when
absent; #229): `--receipt <path>` writes a schema-validated `gate-receipt/v1`
receipt (from `scripts/orchestrate_schemas.py`) as a BYPRODUCT of the real gate
run - `{commit_sha, tree_sha, worktree, result, steps[], producer}`, atomic
`os.replace`, FAIL-OPEN (a receipt failure never changes the gate exit code; a
non-git dir or a missing git writes none and, since #497, attempts to unlink any
older receipt at the path, WARNing if that fails). `result=pass` requires ALL of (#481): exit code 0, a
clean worktree BEFORE and AFTER the run, and an unchanged `HEAD^{tree}` across it
(the receipt file and its `.tmp.<pid>` leftover are ignored; a `git status` error
counts as dirty). Anything else is `result=fail`, carrying a `reason` when an
invariant tripped, and any older receipt at the path is unlinked first on every
non-pass, because the gate tested the working tree while the receipt binds
`HEAD^{tree}`. `commit_sha`/`tree_sha` are the PRE-run values. ACCEPTED WINDOW
(#497): the checks are point-in-time, pre and post, so content that existed only
MID-run (edited and reverted while the gate ran) is tested but never bound, and
still passes; an isolated export of `HEAD^{tree}` would close it and was declined
(needs a concurrent editor, outside the honest-actor model). The floor
is NEVER taught to read the receipt. `--memoize-dir <dir>` opts into conservative
PURE-oracle memoization: a `.gates.toml` step marked `pure = true` (explicit
allowlist; default false) whose PASS is memoized keyed on `HEAD^{tree}` + a live
clean-worktree check, so an unchanged committed tree skips re-running it
(`[MEMO] <name>: cached pass`). PASS-only, fail-open (a dirty tree / non-pure step
/ any git error just re-runs); git-diff / `ship-gate-preflight` /
`pr-unreplied-comments` steps are excluded (they flip at constant HEAD). See
`skills/orchestrate/templates/gates.toml.md`.

Parallel steps (#501): `[prep_pr] jobs = N` / `--jobs N` (CLI wins; absent or 1
= the serial path, byte-identical) runs Form B steps concurrently, with output
captured per step and printed in declaration order, and the first required
failure killing every in-flight process group. A step marked `exclusive = true`
runs with nothing else in flight. This repo sets `jobs = 4` (several worktrees
often gate at once) with `test-orchestrate-steer` and `test-elmer-tick`
exclusive; a consumer repo must audit its steps for shared state first. CI runs
the same steps the same way (`--run-unchanged --jobs 4`, minus a lockstep-checked `--skip` set).

Steps a branch did not touch (#593): `only_if_changed = [globs]` on a step lets a
local run skip it (`[SKIP] <name>: no changes in <globs>`) when the branch changed
none of those files since the merge base with `origin/HEAD`, uncommitted and
untracked files included. Any doubt runs the step, a malformed value exits 2, and
the receipt records the skip with its reason. `--run-unchanged` runs everything: CI
passes it on both legs (lockstep-checked), and it is the flag for a full local run.
The gate-queue steps (`test-gate-watchdog`, `test-gate-pool-run.*`,
`test-gate-pool.*`) use the key, and each of those harnesses fails if it reads a
repo file its step does not declare. `test-gate-pool-run.prose` always runs.

Machine-wide gate pool (#539; OFF unless the user configured a budget, and then
nothing above changes): `[prep_pr] weight = N` declares the machine cost units a
gate occupies (a positive integer, validated whenever present, like `jobs`). With
a budget in `~/.claude/gate-queue/config.toml` the runner first waits for its
cost (`weight`, else Form B's effective `jobs`, else the whole budget) and exits
75, NOT RUN, if none comes within `wait_timeout_s`. Once running it is killed at
`job_timeout_s` (exit 1, `KILLED`, a fail receipt), and its serial steps run in
their own process group with interrupts forwarded. See `scripts/gate_pool.py`
above and `skills/orchestrate/templates/gates.toml.md`.

```sh
shellcheck scripts/orchestrate-guard.sh scripts/orchestrate-steer.sh scripts/orchestrate-context-meter.sh scripts/orchestrate-feedback.sh scripts/orchestrate-status.sh scripts/orchestrate-authorize-merge.sh scripts/uat-autobuild.sh scripts/ship-gate-preflight.sh scripts/gh-api-get.sh scripts/gh-codeql-dismiss.sh scripts/gh-resolve-thread.sh scripts/gh-comment.sh scripts/gh-codeql-autofix.sh scripts/gh-delete-branch.sh scripts/gh-react.sh scripts/stale-branch-sweep.sh scripts/codoki-quota-watch.sh scripts/pr-watch.sh scripts/issue-watch.sh scripts/pr-unreplied-comments.sh scripts/pr-read-comments.sh scripts/reply-comment.sh scripts/resolve-threads.sh scripts/cleanup-worktree.sh scripts/patch-coverage.sh scripts/pr-codeql-autofixes.sh scripts/safe-push.sh scripts/pre-push-hook.sh scripts/prose-lint.sh scripts/cache-reclaim.sh scripts/base-freshness.sh scripts/open-pr-staleness-sweep.sh scripts/run-paths.sh scripts/cr-quota-watch.sh scripts/elmer-enqueue.sh scripts/elmer-triage.sh scripts/elmer-tick.sh scripts/stack-preflight.sh  # v0.11.0 (CI-pinned; install shellcheck v0.11.0 locally to match)
ruff check --select F,E741 scripts/orchestrate-*.py scripts/orchestrate_schemas.py scripts/finding_channel.py scripts/planner_classify.py scripts/gate-runner.py scripts/gate_pool.py scripts/prefs-coverage.py scripts/settings-scrub.py test-orchestrate-*.py test-finding-channel.py test-planner-classify.py test-gh-wrappers.py test-gh-react.py test-ship-gate-preflight.py test-pr-unreplied-comments.py test-pr-read-comments.py test-safe-push.py test-pr-watch.py test-issue-watch.py test-version-lockstep.py test-ci-gates-lockstep.py test-steer-nudge-length.py test-helper-deploy-coverage.py test-jq-quoting.py test-stale-branch-sweep.py test-codoki-quota-watch.py test-gate-runner.py test-gate-pool.py test-gate-pool-run.py test-gate-watchdog.py test-prefs-coverage.py test-prose-lint.py test-resolve-threads.py test-cache-reclaim.py test-patch-coverage.py test-base-freshness.py test-safe-push-freshness.py test-prep-pr-freshness.py test-open-pr-staleness-sweep.py test-run-paths.py test-cleanup-worktree.py test-cr-quota-watch.py test-elmer-enqueue.py test-elmer-triage.py test-elmer-tick.py test-bash32-constructs.py test-settings-scrub.py test-stack-preflight.py test-command-positional-args.py test-no-ssh-override.py test-gortex-grants.py
./scripts/orchestrate-guard.sh --self-test    # MUST use ./ - the self-test re-invokes "$0";
                                              # `bash scripts/orchestrate-guard.sh` makes $0 a bare name -> 127
./scripts/orchestrate-guard.sh --assert-coverage  # #324: no deny is unreachable behind the perf
                                              # short-circuit (also re-invokes "$0", so ./ likewise)
./scripts/orchestrate-steer.sh --self-test    # advisory WARN-level steering hook (#95)
./scripts/orchestrate-context-meter.sh --self-test  # advisory PostToolUse context-budget meter (#228)
python3 test-orchestrate-guard.py
python3 test-orchestrate-authorize-merge.py
python3 test-orchestrate-steer.py
python3 test-pr-unreplied-comments.py   # #570: the heaviest steps lead each region between exclusive steps
python3 test-ship-gate-preflight.py
python3 test-safe-push.py
python3 test-steer-nudge-length.py
python3 test-helper-deploy-coverage.py
python3 test-orchestrate-context-meter.py
python3 test-orchestrate-resources.py
python3 test-orchestrate-setup.py
python3 test-orchestrate-feedback.py
python3 test-orchestrate-status.py
python3 test-orchestrate-schemas.py
python3 test-finding-channel.py
python3 test-planner-classify.py
python3 test-gh-wrappers.py
python3 test-gh-react.py
python3 test-patch-coverage.py
python3 test-pr-read-comments.py
python3 test-pr-watch.py
python3 test-issue-watch.py
python3 test-version-lockstep.py
python3 test-ci-gates-lockstep.py
python3 test-bash32-constructs.py   # #463: bash-4-only syntax (macOS /bin/bash is 3.2)
python3 test-command-positional-args.py   # #507: no $<digit> token in commands/*.md
python3 test-no-ssh-override.py   # #568: no GIT_SSH*/core.sshCommand override (CC Safety Net git.ssh-env)
python3 test-gortex-grants.py   # #585: Gortex MCP grants + charter guidance per role and command
python3 test-jq-quoting.py
python3 test-stale-branch-sweep.py
python3 test-codoki-quota-watch.py
python3 test-gate-runner.py
python3 test-prefs-coverage.py
python3 test-prose-lint.py
python3 test-resolve-threads.py
python3 test-cache-reclaim.py
python3 test-settings-scrub.py
python3 test-base-freshness.py
python3 test-safe-push-freshness.py
python3 test-prep-pr-freshness.py
python3 test-open-pr-staleness-sweep.py
python3 test-run-paths.py
python3 test-cleanup-worktree.py
python3 test-cr-quota-watch.py
python3 test-elmer-enqueue.py
python3 test-elmer-triage.py
python3 test-elmer-tick.py
python3 test-gate-watchdog.py   # #539 A4: the orphan watchdog (death pipe, held launch, .sweep claim)
python3 test-gate-pool-run.py --part mutations 2/4   # #539: named heavy commands (`gate-runner.py --pool-run <name>`), run as parts like test-gate-pool.py
python3 test-gate-pool-run.py --part mutations 1/4
python3 test-gate-pool-run.py --part mutations 4/4
python3 test-gate-pool-run.py --part mutations 3/4
python3 test-gate-pool-run.py --part baseline
python3 test-gate-pool-run.py --part cases
python3 test-gate-pool-run.py --part prose
python3 test-gate-pool.py --part mutations 1/5   # #539 gate pool harness, run as #570 parts (no args = the whole harness)
python3 test-gate-pool.py --part mutations 2/5
python3 test-gate-pool.py --part mutations 3/5
python3 test-gate-pool.py --part mutations 4/5
python3 test-gate-pool.py --part mutations 5/5
python3 test-gate-pool.py --part baseline
python3 test-gate-pool.py --part cases
python3 test-stack-preflight.py
```

## Versioning

cc-orchestrator uses Semantic Versioning. The authoritative current version is the
`**Version X.Y.Z**` line near the top of `SKILL.md` (the single visible source of truth, so
`/reload-skills` surfaces it and repo-vs-loaded drift is detectable). Bump it on any material
change to the skill, templates, or runtime: PATCH for a fix, MINOR for a new rule/feature/charter
addition, MAJOR for a breaking charter or deterministic-floor change. Tag releases `vX.Y.Z`
(annotated) at the merge that ships them - the `/orchestrate:push-release` skill cuts the tag + a GitHub
Release whose notes are auto-generated from the merged PRs (no maintained changelog file - git
history + the per-tag Release notes are the record, matching the GitHub-auto-gen preference).
Keep the SKILL.md version line and the git tag in lockstep.

LOCKSTEP RULE: `.claude-plugin/plugin.json` "version" MUST move in lockstep with the
SKILL.md `**Version**` line on every bump. SKILL.md is the human source of truth; plugin.json
drives `/plugin marketplace` update-detection, so they must never diverge. The CI
`test-version-lockstep.py` harness enforces this: a drift fails the gate.

## Working ON the security floor (critical rules)

- ADDING A DENY TO THE GUARD: declare its cheap trigger token as a `_PF_*` fragment in the
  PREFILTER FRAGMENT REGISTRY (top of `orchestrate-guard.sh`), add it to `_PREFILTER_PARTS`, and
  add a BLOCK vector to `--assert-coverage`. The per-clause deny loop is gated by ONE perf
  short-circuit; a deny whose token is missing from it is UNREACHABLE and denies NOTHING while
  reading as correct and passing `bash -n` + `--self-test` (#324 - it shipped twice, the second
  time in the very commit that fixed the first, which omitted 3 of its own 11 tokens). The
  short-circuit is now DERIVED from the fragments, never a hand-maintained parallel list.
  `./scripts/orchestrate-guard.sh --assert-coverage` (a `.gates.toml` step) proves three things
  the 139-case block/allow harness cannot: every BLOCK vector clears the short-circuit, every
  fragment is independently load-bearing (a vector shielded by incidental token overlap proves
  nothing - `git commit --no-verify` also carries `git`), and the live use site interpolates the
  derived union instead of a hand-written literal. A fragment may be WEAKER than its matcher
  (over-admitting only wastes a clause split) but NEVER stronger. `test-orchestrate-guard.py`
  mutation-proves the mode has teeth, so a silently-passing check cannot masquerade as a correct
  one. Two fragments (`_PF_NO_VERIFY`, `_PF_ADMIN`) are documented as SUBSUMED by `_PF_GH_GIT`
  and skipped in the isolation check; loosening either matcher to fire without a gh/git word
  means removing it from that skip list and giving it an isolating vector.
- The live guard greps Bash COMMAND LINES. When editing the guard, NEVER put a trigger substring
  (`git push`, a push destination `main`/`master`, `gh pr merge`, `gh ... --admin`,
  `git ... --no-verify`, `pulls/N/merge`) on a Bash command line. Keep all such payloads INSIDE the
  harness/fixtures (fed to the guard via its normal stdin/env channel). The harness is the only way
  to exercise the guard safely (ISOLATION: the artifact inspects its own invocation environment).
- Editing the REPO guard does not change the live hook (no self-lockout): the hook runs the
  DEPLOYED copy, which bash re-reads on every call, so only a deploy or a direct edit of that
  copy goes live; the harness + `--self-test` validate the new behavior directly.
- EMERGENCY patch applied straight to the DEPLOYED guard, or authoring ANY PreToolUse hook: follow
  `DESIGN-deterministic-floor.md` "Emergency hot-patch" (stage + validate a copy, then `mv` it over:
  an in-place parse error BLOCKS every Bash call; port to source before any `configure --apply`;
  the `.bak` is one slot) and its "Hook-authoring note" (read STDIN; a `$TOOL_INPUT`-only hook fails open) (#327).
- Accepted false-positive limitations (documented, do not chase without shell-quote parsing): a
  flag token quoted inside an accepting (sub)command's argument, e.g. `git commit -m "...--no-verify..."`
  or a `gh pr comment` body quoting the literal merge command. Rare, recoverable by rewording or the
  human `!` shell escape. See skills/orchestrate/design/DESIGN-deterministic-floor.md (F30).
- Security-floor changes get rigor SCALED BY BLAST RADIUS (#287), not by which file was touched:
  TDD harness cases always, plus an independent adversarial critic pass (`engage-ralph-loop.md`)
  at the tier `/prep-pr` Step 4a prints.
  - The TIER sets the DEPTH and LENSES of each round; the VERDICT sets the round count. Every round
    ends with SHIP, SHIP WITH FIXES, or DO NOT SHIP. SHIP / SHIP WITH FIXES END review (apply the
    fixes, gates green, no further round owed); DO NOT SHIP earns another round over the fix diff
    (`<pre-fix HEAD>..HEAD`), widened where the fix reaches a shared helper or contract. The
    reviewer proposes the verdict; the lead may upgrade it to DO NOT SHIP, never downgrade it, and
    an unfixed merge-unsafe finding is always DO NOT SHIP.
  - BOT-REVIEW FIX ROUNDS GET NO AGENT HOSTILE PASS BY DEFAULT. Once Copilot/CodeRabbit review a
    PR, their next pass IS the review: fix -> gates -> push -> reply. The ONLY exceptions are
    `commands/handle-review.md` Step 5.6's closed list (a deny-authority fix diff per Step 4a's
    classifier, a round answering DO NOT SHIP, a maintainer ask, or a round answering only
    Greptile/legacy Codoki, which never re-review). "Not mechanical" / "changes script logic" is NOT
    one. The same holds pre-open: SHIP WITH FIXES ends review, so never add a pass over its fixes.
  - DENY-AUTHORITY (`orchestrate-guard.sh`, `orchestrate-authorize-merge.sh` - a defect can PERMIT a
    bad push/merge): the FULL multi-lens pass per round through the ISOLATION harness, including an
    old-vs-new permit/deny differential.
  - ADVISORY (`orchestrate-steer.sh`, `orchestrate-context-meter.sh` - provably `exit 0` on every
    path, cannot block any tool call, so a defect is a wrong or missing NUDGE): verify the advisory
    property on the post-diff file, then ONE multi-lens pass per round. The advisory tier is EARNED by a verified property of the
    POST-diff file (no nonzero exit outside `--self-test`, no stdout write), never by the filename -
    a diff that ADDS an `exit 2` is exactly the diff that must not get the cheap tier. Any doubt ->
    deny-authority.
  - ANY tier: a Critical/Important finding is DO NOT SHIP, except that below the deny-authority tier a trivially mechanical fix may ride SHIP WITH FIXES (the lead may upgrade), and every
    SHIP WITH FIXES item must be safe to apply without another review, so the fast path is
    taken only where every listed fix is safe to apply without another review. MAX_ROUNDS ~6 is a BUDGET ALARM, never "ship anyway" - on the cap,
    STOP and surface what is still unreviewed (and consider that the diff is too big).
  History: the retired untiered K=2 dry-round rule cost a ~50-minute, 10-round loop on an advisory
  hook that could not block anything.

## Operating model (lead-driven; distilled from prior orchestration sessions)

- AUTONOMY TIERS (maintainer directive 2026-06-14). Outward steps are gated BY TIER, not blanket-gated.
  This INTENTIONALLY OVERRIDES the user-global CLAUDE.md blanket ("never `git push` / open a PR / merge
  without explicit permission") for the SOLO/non-CR tier below - there the standing grant IS that
  permission; the human-gated tiers (CR-required, and the floor/operating-model carve-out) keep the
  global gate:
  - NON-CR, well-shaped issue (no script-FUNCTION change - prose/doc/charter/SKILL.md/CLAUDE.md edits):
    the lead carries it the ENTIRE cycle AUTONOMOUSLY (implement -> PR -> CI -> merge -> cleanup) with NO
    per-step maintainer approval; the standing grant IS the "go".
  - CR-REQUIRED PR (changes a script's FUNCTION: `.sh`/`.py`/`.mjs` logic): needs maintainer PERMISSION
    TO OPEN the PR, and its MERGE stays human.
  - GATES + hostile pre-push review are NEVER waived - autonomy waives the maintainer's APPROVAL, not the
    rigor (build + prep + hostile review green before ANY PR; a CR-required PR still requires a CR pass
    before merge, and the MAINTAINER triggers that pass themselves - the lead/agent NEVER posts
    `@coderabbitai review` (it is the maintainer's EXCLUSIVE purview); the lead only SURFACES a
    warranted pass as a `▶ NEEDS YOU` gate, like merge, and stops - never lead-initiated, not even
    on per-instance authorization).
  - SELF-IMPOSED CARVE-OUT: a change that edits the deterministic floor / merge-policy / operating-model
    ITSELF routes for MAINTAINER MERGE even when it is "doc" (this file's operating-model + SKILL.md floor
    invariants qualify).
  - MECHANICAL: AUTONOMOUS (no per-PR go) merge works only in a SOLO / non-marker session. A marker-active
    TEAM session denies merge-by-API outright and denies the `gh pr merge` CLI (is_pr_merge, #105) UNLESS
    #263 Piece B's readiness-gated token authorizes it - so there the lead SURFACES the merge and, on the
    human's explicit go, may execute it IN-SESSION via `orchestrate-authorize-merge.sh <pr>` (oracle-gated;
    arms a token only on PASS) + `gh pr merge --match-head-commit <sha>`. A SEPARATE plain terminal / the
    GitHub UI stays a valid FALLBACK, not the primary path (#319 retired the contradictory prose). What
    Piece B changed is WHERE the merge runs, never WHO authorizes it. "Looks good"/"LGTM" is NEVER a merge
    authorization for the human-gated tiers; commit locally freely regardless of tier.
- The LEAD owns all privileged/outward steps and is the SOLE human-facing channel (the shared
  push/`gh pr create`/CR-replies/merge rule lives in the user-global CLAUDE.md; not restated here).
  Repo-specific delta: teammates implement + test + commit in their OWN worktree and message the lead
  rather than prompting the human (AskUserQuestion/permission prompts from teammates clobber the
  human's input box).
- The merge (the one irreversible step) is HUMAN-AUTHORIZED in a MARKER-ACTIVE (TEAM) session - in a
  SOLO/non-marker session the NON-CR tier merges autonomously per AUTONOMY TIERS above. Authorized,
  not necessarily human-EXECUTED: #263 Piece B lets the lead run the merge in-session once the human
  has said so, via the oracle-gated `orchestrate-authorize-merge.sh` + a `--match-head-commit` pin.
  The floor denies merge-by-API outright and denies the `gh pr merge` CLI absent that fresh token; a
  SEPARATE plain terminal (no marker there) or the GitHub UI remains a valid FALLBACK. NEVER route
  around a FAILED readiness gate by using the fallback - that is the one move the design forbids.
  The allow-list now carries an EXPLICIT merge-scoped entry (`Bash(gh pr merge *)`) - safe because
  the floor deny outranks it in a marker session, and it enables prompt-free solo merge.
- Default to PARALLEL subagents for independent work, but only when DISJOINT (different files / git
  index): split by the resource being mutated, not just by logical task. Backgrounding follows the
  PERMISSION MODE: in auto mode background is the default, writes and commits in the agent's own
  worktree included; in a mode that can prompt, background only work whose every call is already
  allowed. Match rigor to blast radius (full rigor on the floor; light cadence on prose).
- The lead delegates context-heavy work (UAT, RCA, log greps, hostile review) to short-lived subagents
  that return CONCLUSIONS, keeping its own window for decisions + the checkpoint; respawn fresh at task
  boundaries.
- FEEDBACK-LOG DRAIN GATE (maintainer directive 2026-06-15; BINDING). This rule lives HERE in CLAUDE.md,
  not only in SKILL.md, on purpose: the SKILL.md copy kept getting SKIPPED and does not reliably survive
  context exhaustion / compaction, whereas CLAUDE.md is injected at every session start. A
  `~/.claude/orchestrate-feedback/inbox/<entry>` entry is DRAINED (moved to `drained/` cold storage via
  `orchestrate-feedback.sh drain`, #149) ONLY after this EXACT three-step ordering - never out of order,
  never collapsed into one pass, never skipped because an entry "looks obviously right":
  1. TASK A HOSTILE REVIEWER on the entry FIRST. Dispatch an ACTUAL adversarial reviewer (a subagent, or
     the `engage-ralph-loop.md` brief) - the lead's own glance does NOT count. It REPRODUCES every empirical
     claim (run it, never static-grep), pushes back on holes / over-reach / mis-scoping, and runs a
     least-privilege check that the proposed change never weakens the deterministic floor or broadens an
     allow-list. No tasked hostile review -> no issue, no drain.
  2. THEN FILE THE ISSUE (only after step 1). A verified entry becomes a normal issue (template + agent
     hints, per the SKILL.md DRAIN PROCEDURE - supersedes closed #19's atomic-CR-steering mandate; never post
     an `@coderabbitai` steer on the resulting Coding Plan, per the SKILL.md CR ISSUE PLANS ARE
     INPUT bullet, with no exception); an unreproducible claim is still filed,
     framed as a KNOWLEDGE-GAP issue (never lose the signal); an entry the hostile review KILLS is drained
     via `drain <entry> --killed --verdict "KILLED: <reason>"` (the `--killed` flag makes `--issue`
     OPTIONAL - without it `drain` requires a numeric `--issue N` and rejects the killed form), so the
     killed-entry record lives in `drained/`.
  3. THEN DRAIN THE ENTRY (only after step 2). The entry stays in `inbox/` until its issue number (or the
     KILLED drop reason) is recorded against it via `drain`. NEVER drain before the issue exists; NEVER file before the
     hostile review. This GATES the SKILL.md "TRIAGE RIGOR / DRAIN PROCEDURE"; if the two ever disagree, this
     ordering wins.
- SHOW-YOUR-WORK EVIDENCE GATE (BINDING; #314). A measurement used to justify a BINDING rule change
  (global or repo CLAUDE.md, SKILL.md, a charter, or a memory rule) MUST persist, alongside its
  conclusion: the exact queries run, the operational definition of every metric, and the raw or
  re-derivable data. Absent those, the claim is a PRIOR, not evidence, and must be labeled as such
  everywhere it is cited. NAME THE FAILURE MODE: dispatching a report-writing/measurement task to an
  agent with NO WRITE TOOLS, then treating its prose as a result - the data dies with the subagent's
  context and only the conclusion survives. Give a measurement agent a SCOPED WRITE PATH, or run the
  measurement yourself. This covers a LEAD-PRODUCED measurement, not only a feedback-log entry: an
  entry already passes through the DRAIN GATE's hostile-review reproduction step above, but a lead's
  own measurement does not, and that asymmetry is exactly how an unreproducible statistic (the "0/30
  CR review bodies cite the Coding Plan" claim once offered for the global NEVER-STEER rule, reported in #314 and now marked UNREPRODUCIBLE - do not cite it
  as evidence) became a binding rule with no surviving query or data. Prose/process rule only - no
  floor/guard/allow-list impact.

## Deployment

Canonical source is this repo, packaged as a Claude Code plugin: install via
`/plugin marketplace add sydlexius/cc-orchestrator` + `/plugin install orchestrate@cc-orchestrator`,
or `claude --plugin-dir <repo>` for development (`/reload-plugins` to pick up edits). The skill +
commands + scripts are auto-discovered from the plugin layout; no symlinks needed. The deterministic
floor stays a `settings.json` PreToolUse hook at the stable `~/.claude/scripts/orchestrate-guard.sh`
path (Option A; never plugin-gated), and `orchestrate-setup.py configure --apply` deploys that guard
+ wires the hook with consent. The repo's `main` is the canonical history; the old claude-kit gist no
longer carries these files. (CUTOVER from the old claude-kit symlink install: install the plugin,
run `configure --apply`, then retire the old `~/.claude/skills/orchestrate` +
`~/.claude/scripts/orchestrate-*` symlinks; the settings.json floor hook + stable-path guard stay.
That retirement is about those two claude-kit paths ONLY.)

UNNAMESPACED LOAD PATHS (#434). RECOMMENDED shape: an alias WRAPPER `~/.claude/commands/<name>.md`
whose body invokes `orchestrate:<name>` via the Skill tool. It loads the command namespaced, so
`${CLAUDE_PLUGIN_ROOT}` IS substituted (verified 2026-09-19, #434). A symlink into the plugin's
`commands/` still works but is second-best: Claude Code substitutes only the exact token, only for
`/orchestrate:*` loads, so under a symlink it stays literal and blocks fall back to the deployed
`~/.claude/scripts` copy - helpers not in HELPER_NAMES (prose-lint, cache-reclaim,
open-pr-staleness-sweep, orchestrate-authorize-merge) then do not run. Never advise retiring either
shape; no doctor warning. The rule for every command body: HELPER EXEC PATHS ARE ALWAYS LITERAL
(never `bash "$VAR"`, `bash "$HOME/..."`, `sh -c`, or `eval` - a PreToolUse safety hook denies an
interpreter script path it cannot read statically). A block tests `[ -f ]` legs: repo-local
`scripts/<x>` ONLY when `.claude-plugin/plugin.json` names `orchestrate` (`jq -e '.name == "orchestrate"'`
- STRUCTURAL, never a line match: a text grep also fires on a NESTED `name` field in a consumer's
manifest, and any unreadable/invalid/jq-less case correctly selects a non-repo leg; i.e. inside
this repo; in a consumer repo a same-named `scripts/<x>` is THEIR script and must never substitute
for a gate - a consumer's older safe-push pushed a BEHIND branch, #433 review) -> plugin
`'${CLAUDE_PLUGIN_ROOT}/scripts/<x>'` -> deployed `~/.claude/scripts/<x>` (HELPER_NAMES only) ->
the step's not-found message, then runs the one matching `[ "$leg" = ... ] && { ...; }` line.
SINGLE-QUOTE the token and never put the exec on the same line as `then`/`elif`: the hook denies
the double-quoted token or a same-line exec, not a single-quoted exec on its own line in an `if`
body (measured, cc-safety-net 2.3.4-2.4.3). Known limit: a plugin path containing a single quote
breaks the single-quoted tests. The elmer commands check the deployed leg before the plugin leg on
purpose (the wrapper grant). Full rule: `commands/prep-pr.md` "Helper exec paths" (#433).

Deploying a merged floor/guard change to OTHER sessions: a merged guard change does NOT
auto-propagate to other machines, nor to any session until it is DEPLOYED. Three steps: (1) update the plugin
(`/plugin marketplace update` + reinstall, or `git pull` + `/reload-plugins` for a `--plugin-dir`
dev install) to get the new bundled guard + doctor; (2) `orchestrate-setup.py configure --apply` to
RE-DEPLOY the updated guard to the stable `~/.claude/scripts/` path (the PreToolUse hook runs the
DEPLOYED copy, not the repo) and wire any sanctioned allow-list entry - this stays CONSENT-GATED and
never silently edits settings.json; (3) RESTART open Claude Code sessions ONLY if step 2 changed
settings.json hook WIRING (that config is loaded at SESSION START; a session restart, NOT an OS
reboot). The redeployed guard SCRIPT needs no restart: the hook runs `bash` on the deployed path,
which re-reads it, so it is live on each session's next Bash call.

## CI / security settings

GitHub Actions follow the user-global CI/security rules (SHA-pinned with a `# vX.Y.Z` comment,
`permissions: contents: read`, `persist-credentials: false` on checkout; not restated here). Repo
specifics: `concurrency` with cancel-in-progress, and branch protection on `main` requiring the CI
check (mirrors sydlexius/stillwater), applied at the finish-line.
