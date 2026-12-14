#!/usr/bin/env python3
"""Gortex MCP grants and guidance stay wired into roles, charters and commands (issue #585).

WHAT IS PINNED
  - agent definitions: the seven code-inspecting roles carry exactly the read-only Gortex set
    (explore, search, read, relations, trace, analyze, recall, capabilities, workspace, change)
    by exact name; the implementer alone also carries edit, refactor and remember; pr-shipper
    carries no Gortex tool; no definition uses a wildcard or a bare server grant.
  - commands: handle-review, review-stack, prep-pr and merge-pr carry the read set in
    allowed-tools plus Gortex-first guidance with a fallback; autofix-pr and post-merge-cleanup
    carry none.
  - charters: each of the seven carries the shared Gortex-first block (identical wording, so a
    drift is a failure), the implementer charter carries the impact -> edit -> detect loop, the
    adversarial-review charter carries blast-radius checks, the implementer charter keeps its
    single heading and the #528 log rule.
  - no charter, skill, command, agent definition or the repo CLAUDE.md brings back the old
    "Read / Grep / Glob for ALL file inspection" mandate.
  - required-permissions.md documents the names as a NOTE: line and no longer cites the
    removed Slack entry.

Usage: python3 test-gortex-grants.py [repo-root]
Stdlib only, no network, read-only on the repo. The self-test mutates a COPY in a temp dir to
prove each check can fail. Exit 0 clean / 1 violation or self-test failure / 2 cannot check.
"""
import json
import os
import re
import shutil
import sys
import tempfile

READ = ["explore", "search", "read", "relations", "trace", "analyze", "recall",
        "capabilities", "workspace", "change"]
WRITE = ["remember"]
WITHHELD = ["edit", "refactor"]  # #595: hooks do not read Gortex edit paths, so no role gets them
PREFIX = "mcp__gortex__"
ROLES = ["adversarial-review", "planner", "plan-steward", "pr-triage", "pr-prep",
         "adversarial-prep", "implementer"]
CMDS_WITH = ["handle-review", "review-stack", "prep-pr", "merge-pr"]
CMDS_WITHOUT = ["autofix-pr", "post-merge-cleanup"]
CHARTERS = ROLES

SHARED_BLOCK = [
    "- For indexed source (what and who-calls questions, symbol lookup, call paths, blast radius) "
    "use the Gortex graph tools (`mcp__gortex__explore`, `search`, `read`, `relations`, `trace`, "
    "`analyze`, `recall`) before `Read`, `Grep`, `Glob`, or ad-hoc Bash exploration. Use `Read` for "
    "logs, non-indexed files, and anything Gortex returns empty for.",
    "- Graceful absence: if Gortex is missing, untracked, down, or erroring, use your native tools on the assigned "
    "checkout, say so in your report (name the step that needed the graph), and never stop to ask. Never "
    "start, track, or reconfigure the Gortex daemon.",
    "- Pin the checkout: your Gortex session follows the directory you were spawned in, not the "
    "worktree you were assigned. When your task names a worktree, pass "
    "`view:{kind:\"worktree\",path:\"<absolute worktree path>\"}` and, beside it (not inside it), "
    "`require_exact:true` on every Gortex call that accepts `view`; without them you may read a "
    "different checkout. If a call is refused, treat Gortex as unavailable for that call and use "
    "native tools on the assigned worktree (absolute paths or `git -C <absolute worktree path>`), "
    "and say so in your report.",
    "- Fresh relationships: for claims about callers, implementers, impact, or tests in a worktree, "
    "also pass `require_fresh:true` (top level, beside `view`). If it is refused or the result is "
    "not marked fresh, confirm the claim with native reads and searches of the assigned checkout "
    "and say so.",
]
CMD_LINE = (
    "CODE INSPECTION (#585): for indexed source prefer the read-only Gortex graph tools "
    "(`mcp__gortex__explore`/`search`/`read`/`relations`/`trace`/`change`) over Read/Grep/Glob; fall "
    "back to native tools if Gortex is unavailable and say so. When working in a worktree, pass "
    "`view:{kind:\"worktree\",path:\"<absolute worktree path>\"}` and, beside it (not inside it), "
    "`require_exact:true` on every Gortex call that accepts `view` (the session follows the "
    "directory it was spawned in); for claims about callers, implementers, impact, or tests also "
    "pass `require_fresh:true` (top level), and if it is refused or the result is not marked fresh, "
    "confirm the claim with native reads and searches. If a call is refused, use native tools on "
    "that worktree (absolute paths or `git -C <absolute worktree path>`). Never start, track, or "
    "reconfigure the Gortex daemon.")
MANDATE = re.compile(r"`?Read`?\s*[/,]\s*`?Grep`?\s*(?:[/,]|,?\s*and)\s*`?Glob`?\s+(?:tools?\s+)?for\s+all\s+file\s+inspection", re.I)
MANDATE_FILES = ["CLAUDE.md", "engage-ralph-loop.md", "skills/orchestrate/SKILL.md"]


def read(root, rel):
    with open(os.path.join(root, rel), encoding="utf-8") as fh:
        return fh.read()


class ParseError(Exception):
    pass


def frontmatter_list(text, key, as_json):
    """Return the list under `key` in the front matter. Raises ParseError when the line is missing
    or unreadable. as_json: a one-line JSON array (commands); else comma-separated (agents)."""
    m = re.match(r"---\n(.*?)\n---", text, re.S)
    if not m:
        raise ParseError("no front matter")
    for line in m.group(1).splitlines():
        if line.startswith(key + ":"):
            raw = line[len(key) + 1:].strip()
            if as_json:
                try:
                    val = json.loads(raw)
                except ValueError as e:
                    raise ParseError("%s is not a one-line JSON array: %s" % (key, e))
                if not isinstance(val, list) or not all(isinstance(t, str) for t in val):
                    raise ParseError("%s is not a list of strings" % key)
                return val
            if raw.startswith("[") or "\"" in raw or "'" in raw:
                raise ParseError("%s must be a bare comma-separated list" % key)
            return [t.strip() for t in raw.split(",") if t.strip()]
    raise ParseError("no %s: line" % key)


def gortex_tools(tools):
    return [t for t in tools if "gortex" in t.lower()]


def check(root):
    bad = []
    names = set(PREFIX + n for n in READ)
    wnames = set(PREFIX + n for n in WRITE)
    # agent definitions
    for role in ROLES + ["pr-shipper"]:
        rel = "skills/orchestrate/agent-definitions/orchestrate-%s.md" % role
        try:
            tools = frontmatter_list(read(root, rel), "tools", False)
        except ParseError as e:
            bad.append("%s: %s" % (rel, e))
            continue
        if any(t.endswith(("__edit", "__refactor")) and "gortex" in t for t in tools):
            bad.append("%s: grants a withheld Gortex edit tool (#595)" % rel)
        g = gortex_tools(tools)
        if any("*" in t for t in tools):
            bad.append("%s: wildcard grant in tools" % rel)
        if "mcp__gortex" in tools:
            bad.append("%s: bare server grant" % rel)
        if role == "pr-shipper":
            if g:
                bad.append("%s: pr-shipper must carry no Gortex tool, has %s" % (rel, g))
            continue
        want = names | (wnames if role == "implementer" else set())
        if set(g) != want or len(g) != len(want):
            bad.append("%s: Gortex grants %s != required %s" % (rel, sorted(g), sorted(want)))
    ddir = os.path.join(root, "skills/orchestrate/agent-definitions")
    known = set("orchestrate-%s.md" % r for r in ROLES + ["pr-shipper"])
    for n in sorted(os.listdir(ddir)):
        if n.startswith("orchestrate-") and n.endswith(".md") and n not in known:
            bad.append("agent-definitions/%s: not in ROLES + pr-shipper, so its grants are unchecked" % n)
    # commands
    for c in CMDS_WITH + CMDS_WITHOUT:
        rel = "commands/%s.md" % c
        text = read(root, rel)
        try:
            tools = frontmatter_list(text, "allowed-tools", True)
        except ParseError as e:
            bad.append("%s: %s" % (rel, e))
            continue
        if any(t.endswith(("__edit", "__refactor")) and "gortex" in t for t in tools):
            bad.append("%s: grants a withheld Gortex edit tool (#595)" % rel)
        g = set(gortex_tools(tools))
        if any("*" in t for t in tools):
            bad.append("%s: wildcard grant in allowed-tools" % rel)
        if "mcp__gortex" in tools:
            bad.append("%s: bare server grant" % rel)
        if c in CMDS_WITH:
            if g != names:
                bad.append("%s: allowed-tools Gortex set %s != read set" % (rel, sorted(g)))
            if CMD_LINE not in text.splitlines():
                bad.append("%s: exact CODE INSPECTION line missing or reworded" % rel)
        elif g or "mcp__gortex" in text:
            bad.append("%s: must not carry Gortex grants or guidance" % rel)
    # charters
    for role in CHARTERS:
        rel = "skills/orchestrate/templates/%s-charter.md" % role
        text = read(root, rel)
        heads = re.findall(r"^## Code inspection.*$", text, re.M)
        if len(heads) != 1 or "Gortex first" not in heads[0]:
            bad.append("%s: want exactly one 'Code inspection ... Gortex first' heading, got %s"
                       % (rel, heads))
        for blk in SHARED_BLOCK:
            if blk not in text.splitlines():
                bad.append("%s: shared Gortex block line missing or reworded: %.50s" % (rel, blk))
    imp = read(root, "skills/orchestrate/templates/implementer-charter.md")
    for tok in ['operation:"impact"', "native `Edit`/`Write`", "`detect`",
                "`tests`", "`guards`", "`contract`", "mcp__gortex__remember"]:
        if tok not in imp:
            bad.append("implementer-charter.md: loop token missing: %s" % tok)
    if "READ LOGS WITH THE Read TOOL ONLY (#528)" not in imp:
        bad.append("implementer-charter.md: #528 log rule missing")
    adv = read(root, "skills/orchestrate/templates/adversarial-review-charter.md")
    if "Blast-radius checks" not in adv or "mcp__gortex__change" not in adv:
        bad.append("adversarial-review-charter.md: blast-radius guidance missing")
    # old mandate
    scan = list(MANDATE_FILES)
    for d in ("skills/orchestrate/templates", "skills/orchestrate/agent-definitions", "commands"):
        scan += [d + "/" + n for n in sorted(os.listdir(os.path.join(root, d))) if n.endswith(".md")]
    for rel in scan:
        if os.path.exists(os.path.join(root, rel)) and MANDATE.search(read(root, rel)):
            bad.append("%s: brings back the Read/Grep/Glob mandate" % rel)
    # permissions note
    perm = read(root, "skills/orchestrate/templates/required-permissions.md")
    notes = [ln for ln in perm.splitlines() if ln.startswith("- NOTE: GORTEX MCP")]
    if len(notes) != 1:
        bad.append("required-permissions.md: want one '- NOTE: GORTEX MCP' line, got %d" % len(notes))
    else:
        for n in sorted(names | wnames):
            if "`%s`" % n not in notes[0]:
                bad.append("required-permissions.md: NOTE lacks %s" % n)
        if "allow-listed by hand" not in notes[0]:
            bad.append("required-permissions.md: NOTE lacks the by-hand wording")
        if "withheld" not in notes[0] or "#595" not in notes[0] or "Allow `mcp__gortex__edit`" in notes[0]:
            bad.append("required-permissions.md: NOTE must say edit/refactor are withheld until #595")
        if "Slack" in notes[0]:
            bad.append("required-permissions.md: NOTE cites the removed Slack entry")
    return bad


def mutate(root, rel, fn):
    p = os.path.join(root, rel)
    with open(p, encoding="utf-8") as fh:
        t = fh.read()
    n = fn(t)
    assert n != t, "mutation was a no-op: " + rel
    with open(p, "w", encoding="utf-8") as fh:
        fh.write(n)


def self_test(root):
    A = "skills/orchestrate/agent-definitions/orchestrate-%s.md"
    T = "skills/orchestrate/templates/%s-charter.md"
    cases = [
        ("role loses a read grant", A % "planner", lambda t: t.replace(", mcp__gortex__trace", "", 1)),
        ("role gains a wildcard", A % "planner", lambda t: t.replace("SendMessage,", "SendMessage, mcp__gortex__*,", 1)),
        ("pr-shipper gains a grant", A % "pr-shipper", lambda t: t.replace("SendMessage", "SendMessage, mcp__gortex__read", 1)),
        ("read-only role gains edit", A % "pr-triage", lambda t: t.replace("mcp__gortex__change", "mcp__gortex__change, mcp__gortex__edit", 1)),
        ("read-only role gains remember", A % "adversarial-review", lambda t: re.sub(r"(mcp__gortex__change)", r"\1, mcp__gortex__remember", t, count=1)),
        ("implementer loses remember", A % "implementer", lambda t: t.replace(", mcp__gortex__remember", "", 1)),
        ("implementer gains edit", A % "implementer", lambda t: t.replace("mcp__gortex__remember", "mcp__gortex__remember, mcp__gortex__edit", 1)),
        ("implementer gains refactor", A % "implementer", lambda t: t.replace("mcp__gortex__remember", "mcp__gortex__remember, mcp__gortex__refactor", 1)),
        ("command gains edit", "commands/prep-pr.md", lambda t: t.replace('"mcp__gortex__change"', '"mcp__gortex__change", "mcp__gortex__edit"', 1)),
        ("command gains refactor", "commands/merge-pr.md", lambda t: t.replace('"mcp__gortex__change"', '"mcp__gortex__change", "mcp__gortex__refactor"', 1)),
        ("command single-quoted grant", "commands/handle-review.md", lambda t: t.replace('"Bash",', "'mcp__gortex__edit', \"Bash\",", 1)),
        ("command unquoted grant", "commands/handle-review.md", lambda t: t.replace('"Bash",', 'mcp__gortex__edit, "Bash",', 1)),
        ("command list spread over lines", "commands/review-stack.md", lambda t: t.replace('"Bash", ', '"Bash",\n  ', 1)),
        ("command list unclosed", "commands/autofix-pr.md", lambda t: t.replace('"Grep"]', '"Grep"', 1)),
        ("command loses allowed-tools line", "commands/post-merge-cleanup.md", lambda t: t.replace("allowed-tools:", "x-tools:", 1)),
        ("command loses require_fresh", "commands/handle-review.md", lambda t: t.replace("`require_fresh:true`", "`x`")),
        ("charter loses the assigned-worktree binding", T % "pr-triage", lambda t: t.replace("`git -C <absolute worktree path>`", "git")),
        ("command loses the worktree binding", "commands/review-stack.md", lambda t: t.replace("`git -C <absolute worktree path>`", "git")),
        ("charter loses assigned checkout in absence", T % "planner", lambda t: t.replace("native tools on the assigned checkout", "native tools")),
        ("charter loses require_exact", T % "pr-triage", lambda t: t.replace("`require_exact:true`", "`x`")),
        ("charter loses require_fresh", T % "plan-steward", lambda t: t.replace("`require_fresh:true`", "`x`")),
        ("command loses require_exact", "commands/merge-pr.md", lambda t: t.replace("`require_exact:true`", "`x`")),
        ("permissions note allows edit", "skills/orchestrate/templates/required-permissions.md", lambda t: t.replace("Do not allow them.", "Allow `mcp__gortex__edit`.")),
        ("command loses a grant", "commands/merge-pr.md", lambda t: t.replace(', "mcp__gortex__trace"', "", 1)),
        ("command loses guidance", "commands/prep-pr.md", lambda t: t.replace("Gortex", "Graph")),
        ("autofix-pr gains a grant", "commands/autofix-pr.md", lambda t: t.replace('"Bash"', '"Bash", "mcp__gortex__read"', 1)),
        ("charter loses Gortex-first", T % "pr-prep", lambda t: t.replace("use the Gortex graph tools", "use search tools")),
        ("charter loses fallback", T % "planner", lambda t: t.replace("never stop to ask", "ask first")),
        ("charter wording drifts", T % "plan-steward", lambda t: t.replace("Use `Read` for logs", "Use `Read` for text")),
        ("charter gets a duplicate heading", T % "implementer", lambda t: t.replace("## Code inspection and editing: Gortex first (#585)", "## Code inspection and editing: Gortex first (#585)\n## Code inspection: Gortex first (#585)", 1)),
        ("charter loses the edit loop", T % "implementer", lambda t: t.replace("`contract`", "`other`")),
        ("charter loses blast radius", T % "adversarial-review", lambda t: t.replace("Blast-radius checks", "Other checks")),
        ("charter loses the #528 rule", T % "implementer", lambda t: t.replace("READ LOGS WITH THE Read TOOL ONLY (#528)", "READ LOGS")),
        ("old mandate returns in a charter", T % "pr-triage", lambda t: t + "\nUse Read / Grep / Glob for ALL file inspection.\n"),
        ("old mandate returns in CLAUDE.md", "CLAUDE.md", lambda t: t + "\nRead / Grep / Glob for ALL file inspection\n"),
        ("charter loses the checkout pin", T % "planner", lambda t: t.replace("Pin the checkout", "Use the checkout")),
        ("historical mandate sentence returns", T % "implementer", lambda t: t + "\nUSE THE Read / Grep / Glob TOOLS FOR ALL FILE INSPECTION (they are prompt-free)\n"),
        ("mandate, 'Read, Grep and Glob tools' form", T % "planner", lambda t: t + "\nUse the Read, Grep and Glob tools for all file inspection.\n"),
        ("mandate, backticked form", T % "pr-prep", lambda t: t + "\nUse `Read` / `Grep` / `Glob` for all file inspection.\n"),
        ("pr-shipper gains a wildcard", A % "pr-shipper", lambda t: t.replace("SendMessage", "SendMessage, mcp__*", 1)),
        ("pr-shipper gains a bare server grant", A % "pr-shipper", lambda t: t.replace("SendMessage", "SendMessage, mcp__gortex", 1)),
        ("command gains mcp__*", "commands/handle-review.md", lambda t: t.replace('"Bash"', '"Bash", "mcp__*"', 1)),
        ("unknown agent definition appears", A % "newrole", lambda t: t, "skills/orchestrate/agent-definitions/orchestrate-planner.md"),
        ("command guidance: prefer -> avoid", "commands/review-stack.md", lambda t: t.replace("prefer the read-only", "avoid the read-only")),
        ("command guidance: daemon rule removed", "commands/merge-pr.md", lambda t: t.replace(" Never start, track, or reconfigure the Gortex daemon.", "")),
        ("command guidance: view pin removed", "commands/prep-pr.md", lambda t: t.replace("pass `view:", "pass `v:")),
        ("permissions note says allow-listed as fact", "skills/orchestrate/templates/required-permissions.md", lambda t: t.replace("should be allow-listed by hand", "are allow-listed")),
        ("permissions note loses the withheld wording", "skills/orchestrate/templates/required-permissions.md", lambda t: t.replace("are withheld from every role until #595", "are fine")),
        ("permissions note cites Slack", "skills/orchestrate/templates/required-permissions.md", lambda t: t.replace("since it can differ per install", "like the Slack MCP entry")),
        ("permissions note loses a name", "skills/orchestrate/templates/required-permissions.md", lambda t: t.replace("`mcp__gortex__remember`", "`x`", 1)),
    ]
    fails = []
    for case in cases:
        label, rel, fn = case[:3]
        tmp = tempfile.mkdtemp(prefix="gortex-grants-")
        try:
            for sub in ("skills", "commands"):
                shutil.copytree(os.path.join(root, sub), os.path.join(tmp, sub))
            for f in MANDATE_FILES[:2]:
                if os.path.exists(os.path.join(root, f)):
                    shutil.copy(os.path.join(root, f), os.path.join(tmp, f))
            if len(case) == 4:
                shutil.copy(os.path.join(tmp, case[3]), os.path.join(tmp, rel))
            mutate(tmp, rel, fn) if len(case) == 3 else None
            if not check(tmp):
                fails.append(label)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    return fails, len(cases)


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    root = sys.argv[1] if len(sys.argv) > 1 else here
    if not os.path.isdir(os.path.join(root, "skills", "orchestrate", "agent-definitions")):
        print("cannot check: no agent-definitions under %s" % root, file=sys.stderr)
        return 2
    bad = check(root)
    for b in bad:
        print("FAIL: " + b)
    st, n = self_test(root)
    for label in st:
        print("SELF-TEST FAIL: mutation not detected: " + label)
    if bad or st:
        return 1
    print("test-gortex-grants: ok (%d roles, %d commands, %d mutations detected)"
          % (len(ROLES) + 1, len(CMDS_WITH) + len(CMDS_WITHOUT), n))
    return 0


if __name__ == "__main__":
    sys.exit(main())
