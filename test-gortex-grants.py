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
import os
import re
import shutil
import sys
import tempfile

READ = ["explore", "search", "read", "relations", "trace", "analyze", "recall",
        "capabilities", "workspace", "change"]
WRITE = ["edit", "refactor", "remember"]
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
    "- Graceful absence: if Gortex is missing, untracked, down, or erroring, use your native tools, "
    "say so in your report (name the step that needed the graph), and never stop to ask. Never "
    "start, track, or reconfigure the Gortex daemon.",
    "- Pin the checkout: your Gortex session follows the directory you were spawned in, not the "
    "worktree you were assigned. When your task names a worktree, pass "
    "`view:{kind:\"worktree\",path:\"<absolute worktree path>\"}` on every Gortex call that accepts "
    "`view`; without it you read (and `edit`/`refactor` would target) a different checkout. If that "
    "view is refused, treat Gortex as unavailable.",
]
CMD_LINE = (
    "CODE INSPECTION (#585): for indexed source prefer the read-only Gortex graph tools "
    "(`mcp__gortex__explore`/`search`/`read`/`relations`/`trace`/`change`) over Read/Grep/Glob; fall "
    "back to native tools if Gortex is unavailable and say so. When working in a worktree, pass "
    "`view:{kind:\"worktree\",path:\"<absolute worktree path>\"}` on every Gortex call that accepts "
    "`view` (the session follows the directory it was spawned in). Never start, track, or "
    "reconfigure the Gortex daemon.")
MANDATE = re.compile(r"`?Read`?\s*[/,]\s*`?Grep`?\s*(?:[/,]|,?\s*and)\s*`?Glob`?\s+(?:tools?\s+)?for\s+all\s+file\s+inspection", re.I)
MANDATE_FILES = ["CLAUDE.md", "engage-ralph-loop.md", "skills/orchestrate/SKILL.md"]


def read(root, rel):
    with open(os.path.join(root, rel), encoding="utf-8") as fh:
        return fh.read()


def frontmatter_list(text, key):
    m = re.match(r"---\n(.*?)\n---", text, re.S)
    if not m:
        return None
    for line in m.group(1).splitlines():
        if line.startswith(key + ":"):
            raw = line[len(key) + 1:].strip()
            if raw.startswith("["):
                return re.findall(r'"([^"]+)"', raw)
            return [t.strip() for t in raw.split(",") if t.strip()]
    return None


def gortex_tools(tools):
    return [t for t in tools if "gortex" in t.lower()]


def check(root):
    bad = []
    names = set(PREFIX + n for n in READ)
    wnames = set(PREFIX + n for n in WRITE)
    # agent definitions
    for role in ROLES + ["pr-shipper"]:
        rel = "skills/orchestrate/agent-definitions/orchestrate-%s.md" % role
        tools = frontmatter_list(read(root, rel), "tools")
        if tools is None:
            bad.append("%s: no tools: line" % rel)
            continue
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
        tools = frontmatter_list(text, "allowed-tools") or []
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
    for tok in ['operation:"impact"', "mcp__gortex__edit", "mcp__gortex__refactor", "`detect`",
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
        if "allow-listed by hand" not in notes[0] or "do not see `mcp__gortex__edit`" not in notes[0]:
            bad.append("required-permissions.md: NOTE lacks the by-hand wording or the hook-matcher warning")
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
        ("implementer loses refactor", A % "implementer", lambda t: t.replace(", mcp__gortex__refactor", "", 1)),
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
        ("permissions note loses hook warning", "skills/orchestrate/templates/required-permissions.md", lambda t: t.replace("do not see `mcp__gortex__edit`", "see `mcp__gortex__edit`")),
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
