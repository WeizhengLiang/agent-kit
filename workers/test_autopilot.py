"""Exercise the queue, item workers and stop conditions without a GitHub login."""
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from test_new_hub import runner_hubs, write_inventory

import autopilot as ap
import setup_claude_home
import setup_codex_home
from test_run_workers import hold_every_slot
from test_setup_claude_home import held_slots, ready_claude_home
from test_setup_codex_home import break_worker_home, ready_worker_home, write_test_stack

REAL_CLAUDE_CLI, REAL_CODEX_PLUGIN = setup_claude_home.claude_cli, setup_codex_home.codex_plugin
REAL_RUN = subprocess.run

HEAD = "a" * 40
BASE = "b" * 40
COMMIT = "c" * 40
SECOND_COMMIT = "d" * 40
REPO = "octo/project"
URL = "https://github.com/" + REPO


def labels(*names):
    return [{"name": name} for name in names]


def issue(n=1, paths="src/**", blocked="none", tags=("autopilot",)):
    return dict(number=n, title=f"Task {n}", body=f"### Done check\nMust work {n}.\n"
                f"### Allowed paths\n{paths}\n### Blocked by\n{blocked}", state="OPEN",
                labels=labels(*tags), url=f"{URL}/issues/{n}")


def pr(n=20, closes=1, **fields):
    return dict(dict(number=n, state="OPEN", baseRefName="main", headRefName=f"topic-{n}",
                     headRefOid=HEAD, baseRefOid=BASE, labels=[], statusCheckRollup=[], isCrossRepository=False,
                     mergeStateStatus="CLEAN", mergeable="MERGEABLE", isDraft=False,
                     url=f"{URL}/pull/{n}", closingIssuesReferences=[
                         {"number": closes, "url": f"{URL}/issues/{closes}"}]), **fields)


def check(status="completed", conclusion="success", head=HEAD):
    return dict(head_sha=head, name="unit", id=456, status=status, conclusion=conclusion,
                details_url=f"{URL}/actions/runs/123/job/456")


def inline_job(job, scratch):
    code = ap.worker(job, scratch)
    return SimpleNamespace(poll=lambda: code)


class World:
    def __init__(self, tmp, monkeypatch):
        self.repo = tmp / "project"
        self.repo.mkdir(exist_ok=True)
        self.issues = [issue()]
        self.prs = [pr()]
        self.checks = [check()]
        self.worktrees = ""
        self.rules_revisions = set()
        self.calls = []
        self.prompts = []
        self.verdict = {"verdict": "approve", "findings": []}
        self.after_review = lambda: None
        self.after_fix = lambda: None
        self.staged = b"src/change\0"
        self.committed = self.staged
        self.local_commits = {}
        self.resolved = False
        self.conflicts = b"src/change\0"
        self.declared = set()
        self.clock = 0.
        self.claude_home = None
        self.slots = []
        self.label_slots = []
        self.worker_exit = 0
        self.worker_reply = {"type": "result", "is_error": False, "result": "fixed", "num_turns": 1}
        monkeypatch.setattr(subprocess, "run", self.run)

    def advance_head(self, head):
        self.prs[0]["headRefOid"] = head
        self.checks = [check(head=head)]

    def run(self, cmd, **kw):
        cmd = list(map(str, cmd))
        self.calls.append(cmd)
        out = ""
        rc = 0
        if cmd[0] == "gh":
            if cmd[1:3] == ["repo", "view"]:
                out = dict(nameWithOwner=REPO, url=URL)
            elif cmd[1:3] == ["issue", "list"]:
                out = [i for i in self.issues if i["state"] == "OPEN"]
            elif cmd[1:3] == ["pr", "list"]:
                out = [p for p in self.prs if p["state"] == "OPEN"]
            elif cmd[1:3] in (["issue", "view"], ["pr", "view"]):
                items = self.issues if cmd[1] == "issue" else self.prs
                out = next(i for i in items if str(i["number"]) == cmd[3])
            elif cmd[1:3] == ["label", "list"]:
                out = labels(*self.declared)
            elif cmd[1:3] == ["label", "create"]:
                self.declared.add(cmd[3])
            elif cmd[2:3] == ["edit"]:
                if self.claude_home:
                    self.label_slots.append(held_slots(self.claude_home))
                items = self.issues if cmd[1] == "issue" else self.prs
                item = next(i for i in items if str(i["number"]) == cmd[3])
                name = cmd[cmd.index("--add-label") + 1]
                assert name in self.declared
                item["labels"].extend(labels(name))
            elif cmd[1:3] == ["pr", "update-branch"]:
                rc = int(self.prs[0]["mergeable"] == "CONFLICTING")
                if not rc:
                    self.prs[0]["mergeStateStatus"] = "CLEAN"
                    self.advance_head(COMMIT)
            elif cmd[1:3] == ["pr", "merge"]:
                assert cmd[cmd.index("--match-head-commit") + 1] == self.prs[0]["headRefOid"]
                self.prs[0]["state"] = "MERGED"
                self.issues[0]["state"] = "CLOSED"
            elif cmd[1:3] == ["run", "view"]:
                assert "456" in cmd and "--log-failed" in cmd
                out = "unit: assertion failed in parser"
            elif cmd[1] == "api" and "check-runs" in " ".join(cmd):
                assert any(cmd[2].endswith(f"/commits/{p['headRefOid']}/check-runs") for p in self.prs)
                out = [{"check_runs": self.checks}]
            elif cmd[1:3] == ["pr", "create"]:
                self.prs.append(pr())
                out = self.prs[-1]["url"]
            else:
                pytest.fail(f"unexpected gh command {cmd}")
        elif cmd[0] == "git":
            if cmd[1:3] == ["worktree", "list"]:
                out = self.worktrees
            elif cmd[1:3] == ["worktree", "add"]:
                Path(cmd[-2]).mkdir(parents=True)
            elif "get-url" in cmd:
                out = URL + ".git"
            elif cmd[1] == "clone":
                (Path(cmd[-1]) / ".git").mkdir(parents=True, exist_ok=True)
            elif cmd[1] == "ls-tree":
                assert cmd[-1] == "rules.toml"
                out = "rules.toml\n" if self.rules_revisions.intersection(cmd) else ""
            elif cmd[1] == "rev-parse":
                refs = [v for v in cmd[2:] if not v.startswith("-")]
                def resolve(ref):
                    if ref.startswith(("main", "origin/main", "MERGE_HEAD")):
                        return self.prs[0]["baseRefOid"] if self.prs else BASE
                    head = self.prs[0]["headRefOid"] if self.prs else HEAD
                    return self.local_commits.get(kw["cwd"], head)
                out = "\n".join(map(resolve, refs)) + "\n"
            elif cmd[1] == "branch":
                out = self.prs[0]["headRefName"] if self.prs else "1-task-1"
            elif cmd[1] == "diff" and "-z" in cmd:
                if "--diff-filter=U" in cmd:
                    out = b"" if self.resolved else self.conflicts
                else:
                    out = self.staged if "--cached" in cmd else self.committed
            elif cmd[1] == "diff":
                out = "+ implementation in this PR"
            elif cmd[1] == "commit":
                self.local_commits[kw["cwd"]] = SECOND_COMMIT if self.local_commits else COMMIT
            elif cmd[1] == "push" and self.prs:
                self.advance_head(cmd[-1].split(":")[0])
            elif cmd[1] == "merge":
                self.resolved = False
                rc = 1
            elif cmd[1] not in {"add", "commit", "push", "fetch", "checkout", "switch"}:
                pytest.fail(f"unexpected git command {cmd}")
        elif cmd[0] in {"codex", "claude"}:
            env = kw["env"]
            assert "GH_TOKEN" not in env and "GITHUB_TOKEN" not in env
            assert Path(env["GH_CONFIG_DIR"]).is_dir()
            if cmd[0] == "codex" and "review" in cmd:
                option = next(v for v in cmd if v.startswith("developer_instructions="))
                instruction = json.loads(option.split("=", 1)[1])
                prompt = Path(instruction.split("instructions in ", 1)[1]).read_text()
            else:
                prompt = kw["input"]
            self.prompts.append(prompt)
            if cmd[0] == "claude" and self.claude_home:
                self.slots.append(held_slots(self.claude_home))
            if "review" in cmd or "--json-schema" in cmd:
                if cmd[0] == "codex":
                    assert cmd[cmd.index("--base") + 1] == "main" and "read-only" in cmd
                    out = json.dumps(self.verdict)
                else:
                    tools = cmd[cmd.index("--tools") + 1]
                    assert set(tools.split(",")) <= {"Read", "Grep", "Glob"}
                    out = json.dumps({"type": "result", "subtype": "success", "is_error": False,
                                      "structured_output": self.verdict, "result": ""})
                self.after_review()
            else:
                rc = self.worker_exit
                out = "fixed"
                if cmd[0] == "claude":
                    out = json.dumps(self.worker_reply)
                    if hasattr(kw.get("stdout"), "write"):
                        kw["stdout"].write(out)
                self.resolved = True
                self.after_fix()
            if "-o" in cmd:
                Path(cmd[cmd.index("-o") + 1]).write_text(out)
        elif cmd[:3] == ["uv", "cache", "dir"]:
            out = "/tmp/cache"
        else:
            pytest.fail(f"unexpected command {cmd}")
        if isinstance(out, (dict, list)):
            out = json.dumps(out)
        if not kw.get("text", False) and isinstance(out, str):
            out = out.encode()
        if rc and kw.get("check"):
            raise subprocess.CalledProcessError(rc, cmd, stderr="merge conflict")
        return subprocess.CompletedProcess(cmd, rc, out, "merge conflict" if rc else "")

    def has(self, *prefix):
        return any(cmd[:len(prefix)] == list(prefix) for cmd in self.calls)

    def dry(self, *more):
        return ap.main(["--repo", str(self.repo), "--dry-run", *more])

    def execute(self, *options):
        """Use the normal scheduler, running its item jobs inline for deterministic timing."""
        return ap.main(["--repo", str(self.repo), "--interval", "1", *options], start_job=inline_job)

    def rows(self):
        logs = self.repo.parent / "project-wt" / "logs"
        return [line.split("\t") for path in logs.glob("*.tsv") for line in path.read_text().splitlines()]


def make_world(hub, monkeypatch):
    w = World(hub, monkeypatch)
    monkeypatch.setenv("GH_TOKEN", "owner")
    monkeypatch.setenv("GITHUB_TOKEN", "owner")
    monkeypatch.setattr(ap, "monotonic", lambda: w.clock)
    monkeypatch.setattr(ap, "sleep", lambda s: setattr(w, "clock", w.clock + s))
    return w


@pytest.fixture
def world(runner_hubs, monkeypatch, ready_worker_home):
    return make_world(runner_hubs[1], monkeypatch)


@pytest.fixture
def claude_world(runner_hubs, monkeypatch, ready_claude_home):
    """A world whose stack makes Claude Code the build engine."""
    w = make_world(runner_hubs[1], monkeypatch)
    w.claude_home = ready_claude_home
    return w


@pytest.mark.parametrize(("action", "fault"), [
    ("launch", "auth.json"), ("fix", "pstack"), ("review", "model"),
    ("needs-owner", "model_reasoning_effort"),
])
def test_unready_home_stops_before_labels_or_dispatch(world, ready_worker_home, monkeypatch, capsys, action, fault):
    if action == "launch":
        world.prs = []
    elif action == "fix":
        world.checks = [check(conclusion="failure")]
    elif action == "needs-owner":
        world.prs[0]["labels"] = labels("autopilot-fix-2")
    break_worker_home(ready_worker_home, fault, monkeypatch)
    assert world.execute() == 1
    output = capsys.readouterr()
    message = output.out + output.err
    assert fault in message and "workers/setup_codex_home.py" in message
    assert f"CODEX_HOME='{ready_worker_home}' codex login" in message
    assert not world.declared and not world.has("gh", "pr", "edit") and not world.has("gh", "issue", "edit")
    assert not world.prompts and world.clock == 0


def test_home_lost_during_review_stops_before_fix_round(world, ready_worker_home, capsys):
    world.verdict = {"verdict": "changes", "findings": ["fix parser"]}
    world.after_review = (ready_worker_home / "auth.json").unlink
    assert world.execute() == 1
    assert len(world.prompts) == 1 and not ap.tags(world.prs[0])
    output = capsys.readouterr()
    assert "codex login" in output.out + output.err


def test_home_lost_preparing_review_stops_before_reviewer(world, ready_worker_home, monkeypatch):
    def run(cmd, **kw):
        result = world.run(cmd, **kw)
        if cmd[:2] == ["git", "diff"]:
            (ready_worker_home.parent / "claude worker home/settings.json").unlink()
        return result
    monkeypatch.setattr(subprocess, "run", run)
    assert world.execute("--reviewer", "claude") == 1
    assert not world.prompts and not ap.tags(world.prs[0])


def test_dry_tick_selects_only_ready_disjoint_issues(world, capsys, ready_worker_home):
    (ready_worker_home / "auth.json").unlink()
    world.issues = [issue(1), issue(2, "src/x"), issue(3, "docs/", "#90, #91"),
                    issue(4, "doc.md", "#90"), issue(5, "x", tags=()),
                    issue(6, "y", tags=("autopilot", "needs-owner")), issue(7, "z"),
                    issue(8, "a"), issue(9, "a/x"), issue(10, "b"), issue(90), issue(91, tags=())]
    world.issues[-2]["state"] = "CLOSED"
    world.worktrees = "worktree /tmp/elsewhere\nbranch refs/heads/8-task-8\n\n"
    world.prs = [pr(closes=7, labels=labels("needs-owner"))]
    assert world.dry() == 0
    rows = [line.split("\t") for line in capsys.readouterr().out.splitlines()]
    launched = [r[1] for r in rows if len(r) == 5 and r[2] == "launch"]
    assert launched == ["issue#1", "issue#4"]  # the existing worker occupies the third slot
    reads = {("repo", "view"), ("issue", "list"), ("pr", "list"), ("issue", "view"),
             ("pr", "view"), ("label", "list")}
    assert all((c[0] == "gh" and tuple(c[1:3]) in reads) or
               (c[0] == "git" and c[1:3] in (["worktree", "list"], ["remote", "get-url"]))
               for c in world.calls)
    assert {p.name for p in world.repo.parent.iterdir()} == {"project", "hub.toml", "notes"}


@pytest.mark.parametrize("reviewer", ["codex", "claude"])
def test_review_to_merge_on_reviewed_head(world, reviewer):
    rc = world.execute("--reviewer", reviewer)
    assert rc == 0 and world.has("gh", "pr", "merge")
    assert not ap.tags(world.prs[0])
    assert len(world.prompts) == 1 and "Must work 1" in world.prompts[0]
    assert world.has(reviewer) and not any("--admin" in cmd for cmd in world.calls)
    assert all(len(r) == 5 and r[4] for r in world.rows())
    assert any(r[2] == "merge" and HEAD in " ".join(r) for r in world.rows())
    if reviewer == "claude":
        cmd = next(c for c in world.calls if c[0] == "claude")
        assert cmd[cmd.index("--output-format") + 1] == "json"
        assert cmd[cmd.index("--setting-sources") + 1] == "user"  # the PR cannot supply hooks or settings
        schema = json.loads(cmd[cmd.index("--json-schema") + 1])
        assert set(schema["required"]) == {"verdict", "findings"}
        assert set(schema["properties"]["verdict"]["enum"]) == {"approve", "changes"}
        assert schema["properties"]["findings"]["type"] == "array"


def test_claude_review_names_binary_and_oversized_files_without_their_bodies(world, monkeypatch, tmp_path):
    repo = tmp_path / "pr"
    repo.mkdir()

    def git(*args):
        REAL_RUN(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=repo, check=True,
                 capture_output=True)

    def write(path, content):
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_bytes(content)

    skipped = {
        "public/assets/tracks/case1.json": (json.dumps([[f / 24] * 16 for f in range(17_000)]).encode(), "1",
                                            False),
        "wide.txt": (b"w" * 12_000 + b"\n", "1", False),
        "tall.txt": ((b"t" * 99 + b"\n") * 3_000, "3,000", False),
        "latin1.txt": ("café\n".encode("latin-1") * 50_000, "50,000", False),
        "piece.glb": (b"glTF\x02\x00\x00\x00" + bytes(1_000), "N/A (binary)", False),
        "manual.pdf": (b"%PDF-1.7\n" + bytes(500), "N/A (binary)", False),
        "retired.json": (b"[" + b"0," * 150_000 + b"0]", "1", True),
        "retired.glb": (b"glTF\x02\x00\x00\x00" + bytes(range(256)) * 8, "N/A (binary)", True),
    }
    git("init", "-q", "-b", "main")
    git("config", "color.diff", "always")
    git("config", "diff.astext.textconv", "head -c 8")
    git("config", "diff.submodule", "log")
    git("config", "diff.ignoreSubmodules", "all")
    write(".gitattributes", b"*.pdf diff=astext\n")
    write("src/app.py", b"print('old')\n")
    for path, (content, _, deleted) in skipped.items():
        if deleted:
            write(path, content)
    git("add", "-A")
    git("update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},vendor/lib")
    git("commit", "-qm", "base")
    git("switch", "-qc", "topic")
    for path, (content, _, deleted) in skipped.items():
        if deleted:
            (repo / path).unlink()
        else:
            write(path, content)
    write("src/app.py", b"print('reviewed')\n")
    write("notes.txt", "café\n".encode("latin-1"))
    git("add", "-A")
    git("update-index", "--add", "--cacheinfo", f"160000,{'2' * 40},vendor/lib")
    git("commit", "-qm", "topic")

    copies, git_output = {}, []

    def run(cmd, **kw):
        if cmd[:2] in (["git", "diff"], ["git", "cat-file"]):
            result = REAL_RUN(cmd, **{**kw, "cwd": repo})
            git_output.append(result.stdout)
            return result
        if cmd[0] == "claude":
            copies.update((p, Path(p).read_bytes()) for p in re.findall(r" at (/.+?) if you need it", kw["input"]))
        return world.run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    assert world.execute("--reviewer", "claude") == 0 and world.has("gh", "pr", "merge")

    prompt = world.prompts[0]
    assert "+print('reviewed')" in prompt and "+caf\ufffd" in prompt and "\x1b[" not in prompt
    sections = prompt.split("diff --git ")
    for path, (content, lines, deleted) in skipped.items():
        section = next(s for s in sections if s.startswith(f"a/{path} b/{path}"))
        assert f"File size {len(content):,} bytes, line count {lines}." in section
        assert len(section) < 1_000
        assert not deleted or copies[re.search(r" at (/.+?) if you need it", section)[1]] == content
    assert "vendor/lib" in prompt and "2222222" in prompt
    kept_binaries = [content for content, lines, deleted in skipped.values()
                     if lines == "N/A (binary)" and not deleted]
    assert not any(content in out for content in kept_binaries for out in git_output if isinstance(out, bytes))


@pytest.mark.parametrize("revision", [HEAD, BASE], ids=["added-at-head", "deleted-at-head"])
def test_rules_refusal_pauses_pr_for_owner(world, monkeypatch, revision):
    world.rules_revisions.add(revision)

    def refuse(rules, head, remaining):
        assert head == HEAD and rules.name == "rules.toml"
        assert (rules.parent / ".git").is_dir()
        raise ap.merge_pr.RulesRefused("missing enforcer")

    monkeypatch.setattr(ap.merge_pr, "check_rules", refuse)
    assert world.execute() == 0
    assert "needs-owner" in ap.tags(world.prs[0])
    assert len(world.prompts) == 1 and not world.has("gh", "pr", "merge")
    assert any("missing enforcer" in r[3] for r in world.rows())


@pytest.mark.parametrize("change", ["head", "owner"])
def test_review_becomes_stale(world, change):
    def change_queue():
        if change == "head":
            world.prs[0]["headRefOid"] = COMMIT
        else:
            world.issues[0]["labels"].extend(labels("needs-owner"))
    world.after_review = change_queue
    ap.main(["--repo", str(world.repo), "--interval", "1", "--hours", "0.0002"], start_job=inline_job)
    assert not world.has("gh", "pr", "merge")


@pytest.mark.parametrize("kind", ["changes", "ci", "conflict"])
def test_fix_round_gets_item_evidence_and_pushes_only_scoped_changes(world, kind):
    if kind == "changes":
        world.verdict = {"verdict": "changes", "findings": ["handle the empty list"]}
        evidence = "handle the empty list"
    elif kind == "ci":
        world.checks = [check(conclusion="failure")]
        evidence = "assertion failed in parser"
    else:
        world.prs[0].update(mergeStateStatus="DIRTY", mergeable="CONFLICTING")
        evidence = "conflict"
    # Stop the test queue after the first completed round.
    original = world.run
    def run(cmd, **kw):
        result = original(cmd, **kw)
        if cmd[:2] == ["git", "push"]:
            world.issues[0]["state"] = "CLOSED"
        return result
    with pytest.MonkeyPatch.context() as m:
        m.setattr(subprocess, "run", run)
        world.execute()
    assert world.has("git", "push") and not world.has("gh", "pr", "merge")
    assert "autopilot-fix-1" in [x["name"] for x in world.prs[0]["labels"]]
    assert "Must work 1" in world.prompts[-1] and evidence in world.prompts[-1]
    assert any("refs/heads/topic-20" in c[-1] for c in world.calls if c[:2] == ["git", "push"])
    assert not any("--admin" in c for c in world.calls)
    if kind == "conflict":
        assert world.has("gh", "pr", "update-branch") and world.has("git", "merge")


@pytest.mark.parametrize("fault", ["staged", "committed", "owner"])
def test_fix_cannot_publish_after_scope_or_owner_change(world, fault):
    world.checks = [check(conclusion="failure")]
    if fault == "owner":
        world.after_fix = lambda: world.prs[0]["labels"].extend(labels("needs-owner"))
    else:
        setattr(world, fault, b"private.txt\0")
    world.execute()
    assert not world.has("git", "push") and not world.has("gh", "pr", "merge")


@pytest.mark.parametrize(("last_attempt", "pause_issue"), [
    ("autopilot-fix-2", True), ("autopilot-invalid-review-2", False),
])
def test_exhausted_pr_is_paused_after_restart(world, last_attempt, pause_issue):
    world.prs[0]["labels"] = labels(last_attempt)
    world.checks = [check(conclusion="failure")]
    assert world.execute() == 0
    assert "needs-owner" in ap.tags(world.prs[0])
    assert ("needs-owner" in ap.tags(world.issues[0])) == pause_issue
    assert not world.prompts


def test_empty_ticks_and_distinct_run_logs(world):
    world.prs = world.issues = []
    for _ in range(2):
        assert world.execute() == 0
    assert sum(c[:3] == ["gh", "pr", "list"] for c in world.calls) == 4
    assert len(list((world.repo.parent / "project-wt/logs").glob("autopilot-*.tsv"))) == 2
    assert {"autopilot", "needs-owner"} <= world.declared


def test_three_consecutive_failures_stop(world, monkeypatch):
    def offline(cmd, **kw):
        if cmd[:3] == ["gh", "pr", "list"]:
            world.calls.append(cmd)
            raise subprocess.CalledProcessError(1, cmd, stderr="offline")
        return world.run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", offline)
    assert world.execute() == 1
    assert sum(c[:3] == ["gh", "pr", "list"] for c in world.calls) == 3


def test_deadline_while_waiting_for_ci(world):
    world.checks = [check(status="in_progress", conclusion=None)]
    assert ap.main(["--repo", str(world.repo), "--hours", "0.001", "--interval", "2"],
                   start_job=inline_job) == 0
    assert world.clock == pytest.approx(3.6) and not world.prompts
    assert any("time limit" in r[3] for r in world.rows())


def test_ready_launch_goes_through_existing_launcher(world):
    world.prs = []
    assert world.execute() == 0
    assert world.has("git", "worktree", "add") and world.has("gh", "pr", "create")
    assert "Issue #1: Task 1" in world.prompts[0]
    assert world.has("git", "push", "-q", "-u", "origin", "1-task-1")


def test_head_race_inside_merge_helper_refuses_publication(world, monkeypatch):
    def moved(cmd, **kw):
        if cmd[:3] == ["gh", "pr", "view"] and cmd[-1] == "headRefOid":
            world.prs[0]["headRefOid"] = COMMIT
        if cmd[1:2] == ["api"] and COMMIT in cmd[2]:
            return subprocess.CompletedProcess(cmd, 0, json.dumps([{"check_runs": [check(head=COMMIT)]}]))
        return world.run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", moved)
    ap.main(["--repo", str(world.repo), "--hours", "0.0002"], start_job=inline_job)
    assert world.prs[0]["headRefOid"] == COMMIT and not world.has("gh", "pr", "merge")
    assert any("different head" in r[3] for r in world.rows())


def test_dry_prs_plan_fix_review_update_and_owner_without_writes(world, capsys):
    world.issues = [issue(n, f"file-{n}") for n in range(1, 6)]
    world.prs = [pr(20), pr(21, 2, mergeStateStatus="BEHIND"),
                 pr(22, 3, labels=labels("autopilot-invalid-review-2")), pr(23, 4, headRefName="main"),
                 pr(24, 5, labels=labels("needs-owner"))]
    assert world.dry() == 0
    rows = capsys.readouterr().out
    assert all(v in rows for v in ["pr#20\treview", "pr#21\tupdate", "pr#22\tneeds-owner",
                                   "pr#23\tskip", "pr#24\tskip"])
    world.checks = [check(conclusion="failure")]
    assert world.dry() == 0
    assert "pr#20\tfix" in capsys.readouterr().out
    assert not world.prompts and not world.declared
    assert all(c[0] == "gh" and c[1] == "api" or
               c[0] == "gh" and c[2] in {"list", "view"} or
               c[:3] in (["git", "worktree", "list"], ["git", "remote", "get-url"])
               for c in world.calls)
    assert {p.name for p in world.repo.parent.iterdir()} == {"project", "hub.toml", "notes"}


def test_partial_escalation_retries_only_the_missing_label(world):
    world.prs[0]["labels"] = labels("autopilot-fix-2", "needs-owner")
    assert world.execute() == 0
    assert world.has("gh", "issue", "edit") and not world.has("gh", "pr", "edit")
    assert not world.prompts


def test_cleared_review_limit_allows_review_after_last_fix(world):
    pull = world.prs[0]
    pull["labels"] = labels("autopilot-fix-2", "autopilot-invalid-review-2")
    def start(job, scratch):
        if job.action == "needs-owner":
            pull["labels"] = labels("autopilot-fix-2")
        return inline_job(job, scratch)
    assert ap.main(["--repo", str(world.repo), "--interval", "1"], start_job=start) == 0
    assert pull["state"] == "MERGED" and ap.tags(pull) == {"autopilot-fix-2"}


def test_conflict_outside_allowed_paths_never_reaches_worker(world):
    world.prs[0].update(mergeStateStatus="DIRTY", mergeable="CONFLICTING")
    world.conflicts = b"other/file\0"
    assert world.execute() == 1
    assert not world.prompts and not world.has("git", "push")


@pytest.mark.parametrize("legacy", [("autopilot-review-1",), ("autopilot-review-1", "autopilot-review-2")])
def test_approved_pr_that_falls_behind_updates_and_merges(world, legacy):
    pull = world.prs[0]
    pull["labels"] = labels(*legacy)
    def advance_main():
        if pull["headRefOid"] == HEAD:
            pull.update(baseRefOid="e" * 40, mergeStateStatus="BEHIND")
    world.after_review = advance_main
    assert world.execute() == 0
    assert [r[2] for r in world.rows() if r[2] in {"review", "updated", "merge"}] == [
        "review", "updated", "review", "merge"]
    assert len(world.prompts) == 2 and COMMIT in world.prompts[1]
    assert pull["state"] == "MERGED" and ap.tags(pull) == set(legacy)
    assert not world.has("git", "push")


@pytest.mark.parametrize("last_verdict", ["approve", "changes"])
def test_review_after_two_successful_fixes(world, last_verdict):
    pull = world.prs[0]
    world.verdict = {"verdict": "changes", "findings": ["fix parser"]}
    def finish_fix():
        if "autopilot-fix-2" in ap.tags(pull):
            world.verdict = {"verdict": last_verdict, "findings": []}
    world.after_fix = finish_fix
    assert world.execute() == 0
    assert [r[2] for r in world.rows() if r[2] in {"review", "push"}] == [
        "review", "push", "review", "push", "review"]
    assert len(world.prompts) == 5 and SECOND_COMMIT in world.prompts[-1]
    if last_verdict == "approve":
        assert pull["state"] == "MERGED" and ap.tags(pull) == set(ap.FIX_LABELS)
    else:
        assert pull["state"] == "OPEN" and "needs-owner" in ap.tags(pull)
        assert "needs-owner" in ap.tags(world.issues[0])


APPROVAL = '{"verdict":"approve","findings":[{"severity":"info","message":"Check CI."}]}'
FENCED_APPROVAL = "```json\n" + APPROVAL + "\n```\n\n"


@pytest.mark.parametrize("output", [APPROVAL, FENCED_APPROVAL], ids=["bare", "pr-27-fence"])
def test_text_review_verdict(output):
    assert ap.parse_review(output, "codex") == json.loads(APPROVAL)


# Codex output on 3d_experiment_w_sculta PR #76, recorded as invalid with "Extra data".
SCULTA_76_REVIEW = """\
{"verdict":"changes","findings":["Continue opens the wrong case after a caravan reload.","Caravan entry decodes and validates the collapse recording twice.","The proof predates the final clue objects."]}

Full review comments:

- [P1] Make Continue reopen the saved caravan case — …/tests/e2e/case2/caravan-stop.spec.ts:21-25
"""
SCULTA_76_FINDINGS = [
    "Continue opens the wrong case after a caravan reload.",
    "Caravan entry decodes and validates the collapse recording twice.",
    "The proof predates the final clue objects.",
]


def test_codex_full_review_comments_heading():
    assert ap.parse_review(SCULTA_76_REVIEW, "codex") == {"verdict": "changes", "findings": [
        *SCULTA_76_FINDINGS,
        "- [P1] Make Continue reopen the saved caravan case — …/tests/e2e/case2/caravan-stop.spec.ts:21-25",
    ]}


def test_codex_verdict_without_comments_section():
    verdict = SCULTA_76_REVIEW.split("\n\n")[0]
    assert ap.parse_review(verdict, "codex") == {"verdict": "changes", "findings": SCULTA_76_FINDINGS}


@pytest.mark.parametrize("heading", ["Review comment:", "Review comments:", "Full review comments:"])
@pytest.mark.parametrize("verdict", [APPROVAL + "\n\n", FENCED_APPROVAL], ids=["bare", "fenced"])
def test_codex_comments_heading(verdict, heading):
    review = ap.parse_review(f"{verdict}{heading}\n\n- Fix empty input\n", "codex")
    assert review == {"verdict": "changes", "findings": [*json.loads(APPROVAL)["findings"], "- Fix empty input"]}


@pytest.mark.parametrize("output", [
    FENCED_APPROVAL + FENCED_APPROVAL, "Review:\n" + FENCED_APPROVAL,
    APPROVAL + "\nLooks good.", APPROVAL.replace("approve", "maybe"),
    '{"verdict":"approve","findings":[NaN]}',
], ids=["two-blocks", "leading-prose", "trailing-prose", "wrong-verdict", "invalid-number"])
def test_invalid_text_verdict(output):
    with pytest.raises(ValueError):
        ap.parse_review(output, "codex")


@pytest.mark.parametrize("fields", [
    {}, {"structured_output": {"verdict": "maybe", "findings": []}},
    {"structured_output": {"verdict": "approve", "findings": "none"}},
    {"is_error": True, "structured_output": json.loads(APPROVAL)},
])
def test_claude_requires_a_valid_structured_field(fields):
    output = json.dumps({"type": "result", "subtype": "success", "result": APPROVAL, **fields})
    with pytest.raises(ValueError):
        ap.parse_review(output, "claude")


@pytest.mark.parametrize("reviewer", ["claude", "codex"])
def test_two_invalid_reviews_pause_the_pr_across_restarts(world, reviewer):
    world.verdict = {"verdict": "approve"}  # missing required findings
    world.after_review = lambda: world.advance_head(COMMIT)
    world.execute("--reviewer", reviewer, "--hours", "0.0002")
    assert len(world.prompts) == 1 and ap.tags(world.prs[0]) == {"autopilot-invalid-review-1"}
    assert world.execute("--reviewer", reviewer) == 0
    assert len(world.prompts) == 2 and "needs-owner" in ap.tags(world.prs[0])
    assert "autopilot-invalid-review-2" in ap.tags(world.prs[0])
    assert "needs-owner" not in ap.tags(world.issues[0])
    assert not world.has("gh", "pr", "merge") and not world.has("git", "push")


def test_valid_second_review_can_merge(world):
    world.verdict = {"verdict": "maybe", "findings": []}
    world.after_review = lambda: setattr(world, "verdict", json.loads(APPROVAL))
    assert world.execute("--reviewer", "claude") == 0
    assert len(world.prompts) == 2 and world.has("gh", "pr", "merge")
    assert ap.tags(world.prs[0]) == {"autopilot-invalid-review-1"}


@pytest.mark.parametrize("failure", ["nonzero-exit", "missing-output"])
def test_reviewer_without_output_uses_invalid_verdict_budget(world, monkeypatch, failure):
    def run(cmd, **kw):
        result = world.run(cmd, **kw)
        if "review" in cmd:
            Path(cmd[cmd.index("-o") + 1]).unlink()
            if failure == "nonzero-exit":
                raise subprocess.CalledProcessError(1, cmd)
        return result
    monkeypatch.setattr(subprocess, "run", run)
    assert world.execute() == 0
    assert len(world.prompts) == 2
    assert ap.tags(world.prs[0]) == {"autopilot-invalid-review-1", "autopilot-invalid-review-2", "needs-owner"}


def test_stale_ci_alone_cannot_start_review(world, capsys):
    world.checks = [check(head=BASE)]
    assert world.dry() == 0
    assert "pr#20\twait" in capsys.readouterr().out
    assert not world.prompts


def test_reviewer_native_comments_always_start_a_fix(world, monkeypatch, ready_worker_home):
    monkeypatch.setenv("CODEX_HOME", str(world.repo.parent / "owner"))
    codex_runs = []
    def rendered(cmd, **kw):
        if cmd[0] == "codex":
            assert Path(kw["env"]["CODEX_HOME"]) == ready_worker_home
            assert "--ignore-user-config" not in cmd
            codex_runs.append("review" if "review" in cmd else "fix")
        result = world.run(cmd, **kw)
        if "review" in cmd:
            file = Path(cmd[cmd.index("-o") + 1])
            file.write_text(file.read_text() + "\n\nReview comment:\n\n- Fix empty input")
        if cmd[:2] == ["git", "push"]:
            world.issues[0]["state"] = "CLOSED"
        return result
    monkeypatch.setattr(subprocess, "run", rendered)
    assert world.execute() == 0
    assert codex_runs == ["review", "fix"]
    assert world.has("git", "push") and not world.has("gh", "pr", "merge")
    assert "Fix empty input" in world.prompts[-1]


def test_real_poll_loop_keeps_one_slow_review_in_flight(tmp_path):
    """Run both coordinator and item interpreter with only fake executables on PATH."""
    import os
    import sys

    repo = tmp_path / "project"
    repo.mkdir()
    write_test_stack(tmp_path)
    (repo / ".git").mkdir()
    kit = tmp_path / "production/agent-kit"
    kit.parent.mkdir()
    write_inventory(tmp_path, kit, REPO)
    (kit.parent / "hubs.toml").write_text("hubs = " + json.dumps([str(tmp_path)]))
    workers = kit / "workers"
    workers.mkdir(parents=True)
    shutil.copyfile(tmp_path / "stack.toml", kit / "stack.toml")
    for name in ("autopilot.py", "run_workers.py", "setup_codex_home.py", "setup_claude_home.py", "merge_pr.py",
                 "new_hub.py", "cleanup_worktrees.py"):
        shutil.copyfile(Path(ap.__file__).with_name(name), workers / name)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, value in {"issue": issue(), "pr": pr(), "checks": [{"check_runs": [check()]}]}.items():
        (tmp_path / name).write_text(json.dumps(value))
    fake = bin_dir / "command"
    fake.write_text(f"#!{sys.executable}\n" + '''
import json, os, sys, time
from pathlib import Path
root = Path(os.environ["FIXTURE"])
tool = Path(sys.argv[0]).name
args = sys.argv[1:]
with (root / "commands").open("a") as log:
    log.write(json.dumps([tool, *args]) + "\\n")
def data(name):
    return json.loads((root / name).read_text())
if tool == "git":
    if "get-url" in args:
        print("https://github.com/octo/project.git")
    elif args[0] == "clone":
        (Path(args[-1]) / ".git").mkdir(parents=True)
    elif args[0] == "rev-parse":
        print("a" * 40 + "\\n" + "b" * 40)
    else:
        assert args[0] in {"worktree", "fetch", "checkout", "ls-tree"}
elif tool == "gh":
    if args[0] == "api":
        print(json.dumps(data("checks")))
    elif args[:2] == ["pr", "merge"]:
        assert args[args.index("--match-head-commit") + 1] == "a" * 40
        (root / "merged").touch()
    elif args[:2] == ["repo", "view"]:
        print('{"url":"https://github.com/octo/project","nameWithOwner":"octo/project"}')
    elif args[:2] == ["label", "create"]:
        pass
    elif args[:2] == ["pr", "edit"]:
        pr = data("pr")
        pr["labels"].append({"name": args[args.index("--add-label") + 1]})
        updated = root / "pr.tmp"
        updated.write_text(json.dumps(pr))
        updated.replace(root / "pr")
    elif args[1] == "list":
        if args[0] == "pr" and (root / "reviewing").exists():
            (root / "polled-during-review").touch()
        items = [] if args[0] == "label" or (root / "merged").exists() else [data(args[0])]
        print(json.dumps(items))
    elif args[1] == "view":
        print(json.dumps(data(args[0])))
    else:
        raise AssertionError(args)
elif tool == "codex" and args[:2] == ["plugin", "list"]:
    assert Path(os.environ["CODEX_HOME"]) == root / "worker home"
    print('{"installed":[{"pluginId":"pstack@cursor-plugins","version":"1.2.3","enabled":true}]}')
elif tool == "codex":
    assert "read-only" in args and "review" in args and "GH_TOKEN" not in os.environ
    (root / "reviewing").touch()
    deadline = time.monotonic() + 5
    while not (root / "polled-during-review").exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert (root / "polled-during-review").exists()
    Path(args[args.index("-o") + 1]).write_text('{"verdict":"approve","findings":[]}')
else:
    raise AssertionError(tool)
''')
    fake.chmod(0o755)
    for name in ("git", "gh", "codex", "claude"):
        (bin_dir / name).symlink_to(fake)
    env = dict(os.environ, PATH=str(bin_dir), FIXTURE=str(tmp_path), GH_TOKEN="test")
    result = subprocess.run([sys.executable, workers / "autopilot.py", "--repo", str(repo), "--interval", "0.02",
                             "--hours", "0.01"], env=env, cwd=repo, text=True, capture_output=True, timeout=15)
    logs = repo.parent / "project-wt/logs"
    rows = next(logs.glob("*.tsv")).read_text()
    assert result.returncode == 0, (result.stderr, rows)
    calls = [json.loads(line) for line in (tmp_path / "commands").read_text().splitlines()]
    assert sum(c[:2] == ["codex", "exec"] for c in calls) == 1
    assert (tmp_path / "merged").exists() and "two empty ticks" in rows
    assert not list(logs.glob("item-*"))


def test_second_failed_fix_escalates_instead_of_running_a_third_worker(world):
    world.checks = [check(conclusion="failure")]
    world.staged = b"outside\0"
    assert world.execute() == 0
    assert len(world.prompts) == 2 and not world.has("git", "push")
    assert all("needs-owner" in ap.tags(item) for item in (world.prs[0], world.issues[0]))


def test_fork_fix_stays_in_the_fork_owners_hub(world):
    world.prs[0]["isCrossRepository"] = True
    world.checks = [check(conclusion="failure")]
    assert world.execute() == 0
    assert not world.has("git", "push") and not world.has("gh", "pr", "update-branch")
    assert any("fork" in row[3] for row in world.rows())


def test_deadline_reaps_an_active_item_process(world):
    import sys
    children = []
    def start(job, scratch):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                                 start_new_session=True)
        children.append(child)
        return child
    try:
        assert ap.main(["--repo", str(world.repo), "--hours", "0.001", "--interval", "1"],
                       start_job=start) == 0
        assert len(children) == 1 and children[0].returncode is not None
        assert world.clock == pytest.approx(3.6)
    finally:
        for child in children:
            child.kill()
            child.wait()


def test_owner_can_pause_an_issue_worker_before_publication(world):
    world.prs = []
    world.after_fix = lambda: world.issues[0]["labels"].extend(labels("needs-owner"))
    assert world.execute() == 0
    assert world.has("codex", "exec")
    assert not any(world.has("git", action) for action in ["commit", "push"])
    assert not world.has("gh", "pr", "create")


def test_unapproved_items_stay_idle_with_spare_capacity(world):
    world.issues = [issue(1, tags=()), issue(2, tags=("needs-owner", "autopilot")), issue(3)]
    world.prs = [pr(20, 1), pr(21, 2), pr(22, 3, labels=labels("needs-owner"))]
    assert world.execute() == 0
    assert not world.prompts and not world.has("git", "fetch")
    assert not world.has("gh", "pr", "edit") and not world.has("gh", "issue", "edit")


@pytest.mark.parametrize(("state", "action"), [("PENDING", "wait"), ("FAILURE", "fix")])
def test_commit_status_can_veto_green_check_runs(world, capsys, state, action):
    world.prs[0]["statusCheckRollup"] = [{"__typename": "StatusContext", "context": "integration",
                                         "state": state, "targetUrl": "https://ci.example/job/1"}]
    assert world.dry() == 0
    assert f"pr#20\t{action}" in capsys.readouterr().out


def test_busy_paths_and_configured_capacity_span_ticks(world, capsys):
    world.prs = []
    world.issues = [issue(1, "src/changed.py"), issue(2, "docs/**"), issue(3, "other"),
                    issue(9, "src/**")]
    world.worktrees = "worktree /tmp/existing\nbranch refs/heads/9-task-9\n\n"
    assert world.dry("--max-workers", "2") == 0
    lines = capsys.readouterr().out.splitlines()
    assert [line.split("\t")[1] for line in lines if "\tlaunch\t" in line] == ["issue#2"]
    assert any("overlaps #9" in line for line in lines)


def test_autopilot_refuses_foreign_checkout_before_log_or_gh(runner_hubs, monkeypatch, capsys):
    owner, _ = runner_hubs
    monkeypatch.setattr(ap, "gh", lambda *args: pytest.fail("foreign queue read"))
    assert ap.main(["--repo", str(owner / "agent-kit"), "--dry-run"]) == 1
    assert str(owner) in capsys.readouterr().err and not (owner / "agent-kit-wt").exists()


def test_approved_fork_can_merge_into_owned_repo(world):
    world.prs[0]["isCrossRepository"] = True
    assert world.execute() == 0
    assert world.has("gh", "pr", "merge") and not world.has("git", "push")


def test_remote_identity_mismatch_never_reaches_queue_on_retry(world, monkeypatch):
    def redirected(cmd, **kw):
        if cmd[:3] == ["gh", "repo", "view"]:
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"nameWithOwner": "other/project", "url": URL}))
        return world.run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", redirected)
    assert world.execute() == 1
    assert not world.has("gh", "label") and not world.has("gh", "issue", "list")


def test_claude_engine_launches_from_the_stack_and_holds_a_slot(claude_world):
    claude_world.prs = []
    assert claude_world.execute() == 0
    workers = [c for c in claude_world.calls if c[:2] == ["claude", "-p"] and "--json-schema" not in c]
    assert len(workers) == 1 and claude_world.has("gh", "pr", "create") and claude_world.has("gh", "pr", "merge")
    assert "Issue #1: Task 1" in claude_world.prompts[0] and claude_world.slots == [1]
    assert not claude_world.has("codex", "exec", "-s", "workspace-write")


def test_claude_fix_round_uses_the_same_engine(claude_world):
    claude_world.checks = [check(conclusion="failure")]
    assert claude_world.execute() == 0
    assert claude_world.has("claude", "-p") and not claude_world.has("codex", "exec", "-s", "workspace-write")
    assert "Fix PR #20" in claude_world.prompts[0] and claude_world.slots == [1]
    assert claude_world.has("git", "push") and claude_world.has("gh", "pr", "merge")


def test_failed_claude_launch_is_a_failure(claude_world):
    claude_world.prs = []
    claude_world.worker_exit = 1
    claude_world.execute()
    assert not claude_world.has("gh", "pr", "create")
    rows = claude_world.rows()
    assert any(r[2] == "failure" and "claude exited 1" in r[3] for r in rows)
    assert not any(r[2] == "opened" for r in rows)


def test_claude_reviewer_holds_a_slot_and_engine_flag_picks_codex(claude_world):
    claude_world.prs = []
    assert claude_world.execute("--engine", "codex", "--reviewer", "claude") == 0
    assert claude_world.has("codex", "exec", "-s", "workspace-write") and claude_world.has("gh", "pr", "merge")
    reviews = [c for c in claude_world.calls if c[0] == "claude"]
    assert len(reviews) == 1 and "--json-schema" in reviews[0] and claude_world.slots == [1]


def test_failed_claude_fix_publishes_nothing(claude_world):
    claude_world.checks = [check(conclusion="failure")]
    claude_world.worker_reply = {"type": "result", "subtype": "error_max_turns", "is_error": True, "result": ""}
    claude_world.execute()
    assert claude_world.has("claude", "-p") and claude_world.staged == b"src/change\0"
    assert not claude_world.has("git", "commit") and not claude_world.has("git", "push")
    assert any(r[2] == "failure" and "no successful result" in r[3] for r in claude_world.rows())


def test_fix_round_is_reserved_only_while_it_holds_a_slot(claude_world):
    claude_world.checks = [check(conclusion="failure")]
    assert claude_world.execute() == 0
    assert claude_world.label_slots == [1] and claude_world.slots == [1]


def test_fix_round_that_never_gets_a_slot_keeps_its_attempt(claude_world, monkeypatch):
    claude_world.checks = [check(conclusion="failure")]
    held = hold_every_slot(claude_world.claude_home)

    def run_ends(seconds):
        raise TimeoutError("the run ended while this fix waited")
    monkeypatch.setattr(setup_claude_home, "sleep", run_ends)
    try:
        claude_world.execute()
    finally:
        for fd in held:
            os.close(fd)
    assert not claude_world.has("gh", "pr", "edit") and not claude_world.has("claude", "-p")
    assert not ap.tags(claude_world.prs[0])


@pytest.mark.parametrize(("deadline", "commands"), [(250.0, 3), (200.0, 2)])
def test_home_checks_share_one_deadline(ready_claude_home, monkeypatch, deadline, commands):
    """Each readiness command gets only the time left, so the checks end by the run's deadline."""
    clock, ends = [0.0], []
    monkeypatch.setattr(setup_codex_home, "monotonic", lambda: clock[0])
    monkeypatch.setattr(setup_claude_home, "claude_cli", REAL_CLAUDE_CLI)
    monkeypatch.setattr(setup_codex_home, "codex_plugin", REAL_CODEX_PLUGIN)
    replies = {"plugin": [{"id": setup_claude_home.PSTACK, "version": "1.2.3", "enabled": True}],
               "auth": {"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty"},
               "codex": {"installed": [{"pluginId": setup_codex_home.PSTACK, "enabled": True, "version": "1.2.3"}]}}

    def slow(cmd, **kw):
        ends.append(clock[0] + kw["timeout"])
        clock[0] += kw["timeout"]  # each command uses all the time it gets
        return subprocess.CompletedProcess(cmd, 0, json.dumps(replies["codex" if cmd[0] == "codex" else cmd[1]]), "")
    monkeypatch.setattr(subprocess, "run", slow)
    token = ap.DEADLINE.set(deadline)
    try:
        if commands == 3:
            ap.require_homes("claude", "codex")
        else:
            with pytest.raises(ap.launcher.HomeNotReady):  # no time is left for the Codex check
                ap.require_homes("claude", "codex")
    finally:
        ap.DEADLINE.reset(token)
    assert len(ends) == commands and max(ends) <= deadline


@pytest.mark.parametrize("change", ["paused", "edited"])
def test_queued_launch_rechecks_the_issue_before_it_creates_a_worktree(claude_world, monkeypatch, change):
    claude_world.prs = []
    held = hold_every_slot(claude_world.claude_home)
    issue = claude_world.issues[0]

    def owner_acts_while_the_launch_waits(seconds):
        if change == "paused":
            issue["labels"].extend(labels("needs-owner"))
        else:
            issue["body"] = issue["body"].replace("src/**", "docs/**")
        while held:
            os.close(held.pop())
    monkeypatch.setattr(setup_claude_home, "sleep", owner_acts_while_the_launch_waits)
    claude_world.execute()
    assert any(r[2] == "skip" and "paused or edited" in r[3] for r in claude_world.rows())
    if change == "paused":
        assert not claude_world.has("git", "worktree", "add") and not claude_world.prompts
    else:  # a later tick launches from the edited issue
        assert claude_world.prompts and all("docs/**" in p and "src/**" not in p for p in claude_world.prompts)


def test_fix_releases_its_slot_when_the_engine_exits(claude_world, monkeypatch):
    claude_world.checks = [check(conclusion="failure")]
    publishing = []

    def run(cmd, **kw):
        if cmd[:2] in (["git", "add"], ["git", "commit"], ["git", "push"]):
            publishing.append(held_slots(claude_world.claude_home))
        return claude_world.run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    assert claude_world.execute() == 0
    assert claude_world.slots == [1] and claude_world.has("git", "push") and publishing == [0, 0, 0]
