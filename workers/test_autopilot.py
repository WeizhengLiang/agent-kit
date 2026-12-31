"""Exercise the queue and stop conditions without a GitHub login.

The other test_autopilot_*.py files run their items through the World and fixtures defined here.
"""
import json
import re
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from test_new_hub import runner_hubs, write_inventory

import autopilot as ap
import autopilot_github
import autopilot_merge
import issue_check
import merge_pr
import review_grade
from test_setup_claude_home import held_slots, ready_claude_home
from test_setup_codex_home import break_worker_home, ready_worker_home, write_test_stack

HEAD = "a" * 40
BASE = "b" * 40
COMMIT = "c" * 40  # the first head GitHub's branch update makes
SECOND_COMMIT = "d" * 40
MAIN = "e" * 40  # main after another PR merged
UPDATED_AGAIN = "f" * 40  # the head a second branch update makes
REPO = "octo/project"
URL = "https://github.com/" + REPO
REQUIRED = "ci"  # the required check that the test hub's hub.toml names


def labels(*names):
    return [{"name": name} for name in names]


def issue(n=1, paths="src/**", blocked="none", tags=("autopilot",)):
    return dict(number=n, title=f"Task {n}", body=f"### Done check\nMust work {n}.\n"
                f"### Allowed paths\n{paths}\n### Blocked by\n{blocked}", state="OPEN",
                labels=labels(*tags), url=f"{URL}/issues/{n}")


def pr(n=20, closes=1, **fields):
    return dict(dict(number=n, state="OPEN", baseRefName="main", headRefName=f"topic-{n}",
                     headRefOid=HEAD, labels=[], statusCheckRollup=[], isCrossRepository=False,
                     mergeStateStatus="CLEAN", mergeable="MERGEABLE", isDraft=False,
                     url=f"{URL}/pull/{n}", closingIssuesReferences=[
                         {"number": closes, "url": f"{URL}/issues/{closes}"}]), **fields)


def check(status="completed", conclusion="success", head=HEAD, seconds=None, name="unit"):
    """A check run. Pass name=REQUIRED for the check that a review and a merge wait for."""
    run = dict(head_sha=head, name=name, id=456, status=status, conclusion=conclusion,
               details_url=f"{URL}/actions/runs/123/job/456")
    if seconds is not None:
        run.update(started_at="2026-12-07T10:00:00Z",
                   completed_at=f"2026-12-07T10:{seconds // 60:02d}:{seconds % 60:02d}Z")
    return run


def inline_job(job, scratch):
    code = ap.worker(job, scratch)
    return SimpleNamespace(poll=lambda: code)


def skip_after_review(world):
    """Rerun the first head's required check during its review. The rerun ends as skipped, so the merge step stops and
    the queue keeps the approval."""
    def skip():
        if world.prs[0]["headRefOid"] == HEAD:
            world.checks[-1]["conclusion"] = "skipped"
    world.after_review = skip


def keep_review(world, n=20, findings=(), notes=()):
    """Store a review of PR n as an earlier run did, and return the name of its file."""
    logs = world.repo.parent / "project-wt/logs"
    logs.mkdir(parents=True, exist_ok=True)
    return review_grade.store(review_grade.reserve(logs, n, HEAD), {
        "repository": REPO, "pr": n, "issue": 1, "head": HEAD, "reviewer": "codex", "verdict": "approve",
        "findings": list(findings), "notes": list(notes), "lens_mode": None, "lens_checks": []}).name


def topic_rows(world):
    """The comment id, the topic and the proposed line of each row that the runs stored."""
    path = world.repo.parent / "project-wt/logs/review-topics.tsv"
    return [tuple(line.split("\t")[1:]) for line in path.read_text().splitlines()] if path.exists() else []


def one_topic(data):
    """A reviewer's answer that sorts every comment into the same topic."""
    return {"topics": [{"topic": "The reviewer could not run the tests", "line": "Ignore: Tests that could not run.",
                        "comments": [int(n) for n in data["comments"]]}]}


class World:
    def __init__(self, tmp, monkeypatch):
        self.repo = tmp / "project"
        self.repo.mkdir(exist_ok=True)
        self.kit_repo = "team/agent-kit"  # the origin of the kit's own checkout
        self.issues = [issue()]
        self.prs = [pr()]
        self.checks = [check(name=REQUIRED)]
        self.worktrees = ""
        self.left_commits = []  # the messages of the commits on a launch worktree's branch that main lacks
        self.processes = ""  # what ps lists
        self.rules_revisions = set()
        self.calls = []
        self.prompts = []
        self.verdict = {"verdict": "approve", "findings": []}
        self.sorts = []  # what each call that sorts comments into topics got
        self.sort = one_topic
        self.sort_result = {}  # more fields of Claude's result for that call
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
        self.update_heads = [COMMIT, UPDATED_AGAIN]
        self.ci_seconds = 0  # how long checks run on a head that GitHub's branch update makes
        self.ci_done = 0.
        self.unreviewed = []  # merge_pr's answer for files beyond the review and main
        self.compared = []
        self.mains = [BASE]  # main's tips on GitHub, oldest first
        self.merged = {}  # the tip of main in each head that a branch update made
        self.clones = {}  # main's tip in each clone
        self.merge_head = ""  # the commit that a conflict fix merges
        monkeypatch.setattr(subprocess, "run", self.run)

    def advance_head(self, head):
        self.prs[0]["headRefOid"] = head
        self.checks = [check(head=head, name=REQUIRED)]

    def move_main(self, tip=MAIN, state="BEHIND"):
        """Merge another PR into main, after which GitHub shows this merge state for the first PR."""
        self.mains.append(tip)
        self.prs[0].update(mergeStateStatus=state, mergeable="CONFLICTING" if state == "DIRTY" else "MERGEABLE")

    def shown(self, pull):
        # Required checks still running keep a PR from a clean merge state.
        if pull["mergeStateStatus"] == "CLEAN" and self.clock < self.ci_done:
            return dict(pull, mergeStateStatus="BLOCKED")
        return pull

    def unreviewed_files(self, checkout, reviewed, head, tip, remaining):
        assert checkout != self.repo and (checkout / ".git").is_dir()  # the job's own clone
        self.compared.append((reviewed, head, tip))
        if self.mains.index(tip) < self.mains.index(self.merged.get(head, BASE)):
            return [b"from-main"]  # against an older tip, main's changes in the head look unreviewed
        return self.unreviewed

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
                head = cmd[cmd.index("--head") + 1] if "--head" in cmd else None
                out = [self.shown(p) for p in self.prs if (p["state"] == "OPEN" or "all" in cmd)
                       and head in (None, p["headRefName"])]
            elif cmd[1:3] == ["issue", "view"]:
                out = next((i for i in self.issues if str(i["number"]) == cmd[3]), None)
                rc = int(out is None)
            elif cmd[1:3] == ["pr", "view"]:
                out = self.shown(next(p for p in self.prs if str(p["number"]) == cmd[3]))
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
                if not rc and self.prs[0]["mergeStateStatus"] == "BEHIND":
                    self.prs[0]["mergeStateStatus"] = "CLEAN"
                    head = self.update_heads.pop(0)
                    self.advance_head(head)
                    self.merged[head] = self.mains[-1]
                    self.ci_done = self.clock + self.ci_seconds
                elif not rc:
                    out = "✓ PR branch already up-to-date"  # like gh, which compares the branches itself
            elif cmd[1:3] == ["pr", "merge"]:
                assert cmd[cmd.index("--match-head-commit") + 1] == self.prs[0]["headRefOid"]
                rc = int(self.prs[0]["mergeStateStatus"] == "BEHIND")  # strict branch protection
                if not rc:
                    self.prs[0]["state"] = "MERGED"
                    self.issues[0]["state"] = "CLOSED"
            elif cmd[1:3] == ["run", "view"]:
                assert "456" in cmd and "--log-failed" in cmd
                out = "unit: assertion failed in parser"
            elif cmd[1] == "api" and "check-runs" in " ".join(cmd):
                assert any(cmd[2].endswith(f"/commits/{p['headRefOid']}/check-runs") for p in self.prs)
                pending = self.clock < self.ci_done
                out = [{"check_runs": [dict(c, status="in_progress", conclusion=None) if pending else c
                                       for c in self.checks]}]
            elif cmd[1] == "api" and "/compare/" in cmd[2]:  # GitHub's comparison of main with a head
                base, head = cmd[2].removeprefix(f"repos/{REPO}/compare/").split("...")
                assert base == "main" and cmd[3:] == ["--jq", ".behind_by"]
                out = str(len(self.mains) - 1 - self.mains.index(self.merged.get(head, BASE)))
            elif cmd[1:3] == ["pr", "create"]:
                self.prs.append(pr())
                out = self.prs[-1]["url"]
            else:
                pytest.fail(f"unexpected gh command {cmd}")
        elif cmd[0] == "git":
            if cmd[1] == "--no-replace-objects":  # merge_pr's reads of the PR head
                cmd = [cmd[0], *cmd[2:]]
            if cmd[1:3] == ["worktree", "list"]:
                out = self.worktrees
            elif "config" in cmd:
                rc = 1  # Git's settings name no hook
            elif cmd[1] == "log":
                out = "".join(f"{message}\n\0" for message in self.left_commits)
            elif cmd[1:3] == ["worktree", "add"]:
                Path(cmd[-2]).mkdir(parents=True)
            elif "get-url" in cmd:
                out = f"https://github.com/{self.kit_repo if kw['cwd'] == issue_check.KIT else REPO}.git"
            elif cmd[1] == "ls-remote":
                assert cmd[-2:] == ["origin", "refs/heads/main"]
                out = f"{self.mains[-1]}\trefs/heads/main\n"
            elif cmd[1] == "clone":
                (Path(cmd[-1]) / ".git").mkdir(parents=True, exist_ok=True)
                self.clones[cmd[-1]] = self.mains[-1]
            elif cmd[1] == "init":
                (Path(cmd[-1]) / ".git").mkdir(parents=True)
            elif cmd[1:] == ["ls-tree", "main", "--", ".github/review-lens.md"]:
                out = ""  # main has no review lens
            elif cmd[1] == "ls-tree":
                assert cmd[-1] == "rules.toml"
                out = "rules.toml\n" if self.rules_revisions.intersection(cmd) else ""
            elif cmd[1:] == ["rev-parse", "--is-shallow-repository"]:
                out = str(Path(kw["cwd"]) == self.repo).lower()  # the owner's checkout can be shallow
            elif cmd[1] == "rev-parse":
                refs = [v for v in cmd[2:] if not v.startswith("-")]
                def resolve(ref):
                    if ref == "MERGE_HEAD":
                        return self.merge_head
                    if ref == "main":
                        return self.clones[str(kw["cwd"])]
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
                self.merge_head = cmd[-1]
                self.resolved = False
                rc = 1
            elif cmd[1] not in {"add", "commit", "push", "fetch", "checkout", "switch", "cat-file"}:
                pytest.fail(f"unexpected git command {cmd}")
        elif cmd[0] in {"codex", "claude"} and "into topics" in (kw.get("input") or ""):
            # The call at the end of a run. It is no item's, so it is not among the prompts and slots.
            self.sorts.append(json.loads(kw["input"].splitlines()[-1]))
            answer = self.sort(self.sorts[-1])
            if cmd[0] == "claude":
                out = {"structured_output": answer, **self.sort_result}
            else:
                Path(cmd[cmd.index("-o") + 1]).write_text(json.dumps(answer))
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
                    assert cmd[cmd.index("--base") + 1] == "main" and 'default_permissions="agent-kit-reviewer"' in cmd and "-s" not in cmd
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
        elif cmd[0] == "ps":
            out = self.processes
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
        """The rows of every run, in the order of the runs: <date>.tsv, <date>-1.tsv and so on."""
        logs = (self.repo.parent / "project-wt/logs").glob("autopilot-*.tsv")
        logs = sorted(logs, key=lambda path: [int(number) for number in re.findall(r"\d+", path.name)])
        return [line.split("\t") for path in logs for line in path.read_text().splitlines()]


def make_world(hub, monkeypatch):
    w = World(hub, monkeypatch)
    monkeypatch.setenv("GH_TOKEN", "owner")
    monkeypatch.setenv("GITHUB_TOKEN", "owner")
    for module in (ap, autopilot_github, autopilot_merge, merge_pr):
        monkeypatch.setattr(module, "monotonic", lambda: w.clock)
    for module in (ap, autopilot_merge, merge_pr):
        monkeypatch.setattr(module, "sleep", lambda s: setattr(w, "clock", w.clock + s))
    # test_merge_pr.py compares real histories. Here the world decides what a moved head adds.
    monkeypatch.setattr(merge_pr, "unreviewed_files", w.unreviewed_files)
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


@pytest.fixture
def finder(monkeypatch):
    """The macOS Finder in the four runs that ended on 2026-12-29 and 2026-12-30: it writes .DS_Store into an item
    folder after the folder's other files are gone, so the deletion fails. Return the folders that it wrote into."""
    import os
    rmdir, folders = os.rmdir, set()

    def write_first(path, **kw):
        if Path(path).name.startswith("item-"):
            (Path(path) / ".DS_Store").touch()
            folders.add(Path(path))
        rmdir(path, **kw)
    monkeypatch.setattr(os, "rmdir", write_first)
    return folders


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


def test_dry_tick_selects_only_ready_disjoint_issues(world, capsys, ready_worker_home):
    (ready_worker_home / "auth.json").unlink()
    world.issues = [issue(1), issue(2, "src/x"), issue(3, "docs/", "#90, #91"),
                    issue(4, "doc.md", "#90"), issue(5, "x", tags=()),
                    issue(6, "y", tags=("autopilot", "needs-owner")), issue(7, "z"),
                    issue(8, "a"), issue(9, "a/x"), issue(10, "b"), issue(90), issue(91, tags=())]
    world.issues[-2]["state"] = "CLOSED"
    world.worktrees = f"worktree {world.repo.parent}/project-wt/8-task-8\nbranch refs/heads/8-task-8\n\n"
    world.prs = [pr(closes=7, labels=labels("needs-owner"))]
    assert world.dry() == 0
    rows = [line.split("\t") for line in capsys.readouterr().out.splitlines()]
    launched = [r[1] for r in rows if len(r) == 5 and r[2] == "launch"]
    assert launched == ["issue#1", "issue#4", "issue#8"]  # #8's stopped worker left its launch worktree
    reads = {("repo", "view"), ("issue", "list"), ("pr", "list"), ("issue", "view"),
             ("pr", "view"), ("label", "list")}
    assert all((c[0] == "gh" and tuple(c[1:3]) in reads) or
               (c[0] == "git" and (c[1:3] in (["worktree", "list"], ["remote", "get-url"]) or c[1] == "log"
                                     or "--get-regexp" in c))
               or c[0] == "ps"
               for c in world.calls)
    assert {p.name for p in world.repo.parent.iterdir()} == {"project", "hub.toml", "notes"}


def test_reviewer_defaults_to_the_shared_constant(world, monkeypatch):
    """kit_map.py shows DEFAULT_REVIEWER, so the parser must use it too."""
    assert ap.DEFAULT_REVIEWER == "codex"
    reviewers, queue = [], ap.Queue
    monkeypatch.setattr(ap, "Queue", lambda args, *rest: reviewers.append(args.reviewer) or queue(args, *rest))
    assert world.execute("--dry-run") == 0
    monkeypatch.setattr(ap, "DEFAULT_REVIEWER", "claude")
    assert world.execute("--dry-run") == 0
    assert reviewers == ["codex", "claude"]


def user_machine(owner, answers):
    """Leave no kit-owner hub, and save the answers of /agent-kit:setup beside the kit, if any. Return their file."""
    (owner / "hub.toml").unlink()
    saved = owner / "setup.json"
    if answers is not None:
        saved.write_text(answers)
    return saved


@pytest.mark.parametrize(("answers", "options", "reviewer"), [
    ('{"engines": "claude"}', (), "claude"), ('{"engines": "claude,codex"}', (), "codex"), (None, (), "codex"),
    ('{"engines": "claude"}', ("--reviewer", "codex"), "codex")])
def test_default_reviewer_follows_the_engines_saved_by_setup(world, runner_hubs, ready_worker_home, monkeypatch,
                                                             answers, options, reviewer):
    """Without setup.json, Codex stays the reviewer, also on a machine without a worker Codex home."""
    shutil.rmtree(ready_worker_home)
    user_machine(runner_hubs[0], answers)
    monkeypatch.setattr(ap, "KIT", runner_hubs[0] / "agent-kit")
    reviewers, queue = [], ap.Queue
    monkeypatch.setattr(ap, "Queue", lambda args, *rest: reviewers.append(args.reviewer) or queue(args, *rest))
    assert world.execute("--dry-run", *options) == 0
    assert reviewers == [reviewer]


def test_unreadable_setup_answers_stop_the_run_with_the_name_of_their_file(world, runner_hubs, monkeypatch, capsys):
    saved = user_machine(runner_hubs[0], "{")
    monkeypatch.setattr(ap, "KIT", runner_hubs[0] / "agent-kit")
    assert world.execute() == 1
    assert capsys.readouterr().err.startswith(f"cannot read {saved}: ")
    assert not world.has("gh") and world.execute("--dry-run", "--reviewer", "claude") == 0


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
               c[:3] in (["git", "worktree", "list"], ["git", "remote", "get-url"]) or c[0] == "ps"
               for c in world.calls)
    assert {p.name for p in world.repo.parent.iterdir()} == {"project", "hub.toml", "notes"}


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
    for name in ("autopilot.py", "autopilot_ci.py", "autopilot_fix.py", "autopilot_github.py", "autopilot_job.py",
                 "autopilot_merge.py", "autopilot_review.py", "run_workers.py", "setup_codex_home.py",
                 "setup_claude_home.py", "merge_pr.py", "new_hub.py", "cleanup_worktrees.py", "issue_check.py",
                 "review_lens.py", "review_grade.py"):
        shutil.copyfile(Path(ap.__file__).with_name(name), workers / name)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, value in {"issue": issue(), "pr": pr(), "checks": [{"check_runs": [check(name=REQUIRED)]}]}.items():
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
    if args[0] == "--no-replace-objects":
        args = args[1:]
    if "get-url" in args:
        print("https://github.com/octo/project.git")
    elif args[0] == "clone":
        (Path(args[-1]) / ".git").mkdir(parents=True)
    elif args[0] == "rev-parse":
        print("a" * 40 + "\\n" + "b" * 40)
    elif args[0] == "ls-remote":
        print("b" * 40 + "\\trefs/heads/main")
    else:  # ls-tree prints nothing: main has no review lens
        assert args[0] in {"worktree", "fetch", "checkout", "ls-tree", "cat-file"}
elif tool == "gh":
    if args[0] == "api":
        print(json.dumps(data("checks")))
    elif args[:2] == ["pr", "update-branch"]:
        print("PR branch already up-to-date")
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
    assert 'default_permissions="agent-kit-reviewer"' in args and "-s" not in args and "review" in args and "GH_TOKEN" not in os.environ
    (root / "reviewing").touch()
    deadline = time.monotonic() + 5
    while not (root / "polled-during-review").exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert (root / "polled-during-review").exists()
    Path(args[args.index("-o") + 1]).write_text('{"verdict":"approve","findings":[]}')
else:
    assert tool == "ps"  # which shows no worker
''')
    fake.chmod(0o755)
    for name in ("git", "gh", "codex", "claude", "ps"):
        (bin_dir / name).symlink_to(fake)
    env = dict(os.environ, PATH=str(bin_dir), FIXTURE=str(tmp_path), GH_TOKEN="test")
    result = subprocess.run([sys.executable, workers / "autopilot.py", "--repo", str(repo), "--interval", "0.02",
                             "--hours", "0.01"], env=env, cwd=repo, text=True, capture_output=True, timeout=15)
    logs = repo.parent / "project-wt/logs"
    rows = next(logs.glob("*.tsv")).read_text()
    assert result.returncode == 0, (result.stderr, rows)
    calls = [json.loads(line) for line in (tmp_path / "commands").read_text().splitlines()]
    assert sum(c[:2] == ["codex", "exec"] for c in calls) == 1
    assert ["git", "ls-tree", "main", "--", ".github/review-lens.md"] in calls and "\tlens\t" not in rows
    assert (tmp_path / "merged").exists() and "two empty ticks" in rows
    assert not list(logs.glob("item-*"))
    # The item process stores the verdict where the queue's review row said it would.
    review = logs / "reviews" / f"pr20-{'a' * 12}.json"
    assert json.loads(review.read_text())["verdict"] == "approve"
    assert f"\treview\thead checks passed\t{review}\n" in rows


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


@pytest.mark.parametrize("open_items", [False, True], ids=["none", "open"])
def test_run_never_waits_for_an_answer_to_a_choice_or_a_topic(world, monkeypatch, open_items):
    """With an open choice and an open topic, a run reviews and merges PR #20 and exits just as it does without them."""
    logs = world.repo.parent / "project-wt/logs"
    keep_review(world, 18, notes=["The tests did not run."])
    keep_review(world, 19, notes=["No test ran."])
    ap.sort_comments(logs, world.repo, "codex")
    (logs / "7.result.md").write_text("## Choices\n1. Tabs.\n")
    (logs / "autopilot-2026-01-01.tsv").write_text(
        f"{review_grade.stamp()}\tissue#7\topened\t#7: {URL}/pull/18\t{logs / '7.log'}\n")
    if not open_items:
        assert review_grade.main(["--logs", str(logs), "answer", "pr18#c1", "keep"]) == 0
        assert review_grade.main(["--logs", str(logs), "answer", "t1", "always", "--issue", "9"]) == 0
    with review_grade.walk(logs) as at:
        assert [len(found) for found in review_grade.lessons(at)] == [open_items, open_items]
    monkeypatch.setattr("builtins.input", lambda *args: pytest.fail("autopilot asked for an answer"))
    assert world.execute() == 0 and world.prs[0]["state"] == "MERGED"
    assert [r[1:3] for r in world.rows() if r[2] not in {"create-label", "opened"}] == [
        ["pr#20", "review"], ["pr#20", "wait"], ["pr#20", "merge"], ["issue#1", "skip"], ["queue", "stop"]]
    assert world.clock == 2 and len(world.sorts) == 1  # the call before the run


def test_run_that_ends_sorts_the_comments_without_a_topic_once(world):
    keep_review(world, notes=["The tests did not run."])
    assert world.execute() == 0 and world.prs[0]["state"] == "MERGED"
    assert len(world.sorts) == 1 and len(topic_rows(world)) == 1
    assert [r[1:4] for r in world.rows()][-1] == ["queue", "stop", "two empty ticks"]
    assert world.execute() == 0 and len(world.sorts) == 1  # the comment has a topic, so the second run makes no call


def test_time_limit_stops_the_items_before_the_call_that_sorts_comments(world):
    """The run's deadline has passed, so the call has a limit of its own, and no item may go on during it."""
    import sys
    keep_review(world, notes=["The tests did not run."])
    children = []

    def start(job, scratch):
        children.append(subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                                         start_new_session=True))
        return children[-1]

    def sort(data):
        assert [child.returncode is not None for child in children] == [True] and world.clock >= 3.6
        return one_topic(data)
    world.sort = sort
    try:
        assert ap.main(["--repo", str(world.repo), "--hours", "0.001", "--interval", "1"], start_job=start) == 0
    finally:
        for child in children:
            child.kill()
            child.wait()
    assert len(topic_rows(world)) == 1 and world.rows()[-1][1:4] == ["queue", "stop", "time limit"]


def test_run_goes_on_with_the_items_result_when_its_folder_cannot_be_deleted(world, finder, monkeypatch):
    """The review step reports its approval in its folder. The queue keeps the approval, frees the item's slot and
    merges the PR in a second item, once the owner reruns the required check."""
    skip_after_review(world)

    def run(cmd, **kw):
        if world.clock >= 2:
            world.checks[0]["conclusion"] = "success"
        return world.run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    assert world.execute() == 0
    assert len(world.prompts) == 1 and world.prs[0]["state"] == "MERGED"
    assert world.rows()[-1][1:4] == ["queue", "stop", "two empty ticks"]
    assert len(finder) == 2 and all(folder.is_dir() for folder in finder)


def test_run_stops_every_item_when_their_folders_cannot_be_deleted(world, finder):
    overlapping_prs(world)
    two_ticks(world, lambda job, scratch: still_running())
    assert world.rows()[-1][1:4] == ["queue", "stop", "time limit"]
    assert len(finder) == 2 and all(folder.is_dir() for folder in finder)


def test_sorting_call_reports_no_failure_when_its_folder_cannot_be_deleted(world, finder):
    keep_review(world, notes=["The tests did not run."])
    world.prs = world.issues = []
    assert world.execute() == 0
    assert len(world.sorts) == 1 and len(topic_rows(world)) == 1
    assert [r[1:4] for r in world.rows() if r[1] == "queue" and r[2] != "create-label"] == [
        ["queue", "stop", "two empty ticks"]]
    assert len(finder) == 1 and all(folder.is_dir() for folder in finder)


@pytest.mark.parametrize("end", ["failures", "home", "dry-run"])
def test_run_that_ends_in_another_way_sorts_no_comments(world, ready_worker_home, monkeypatch, end):
    keep_review(world, notes=["The tests did not run."])
    if end == "failures":
        monkeypatch.setattr(ap.Queue, "tick", lambda self: (_ for _ in ()).throw(ValueError("offline")))
    elif end == "home":
        (ready_worker_home / "auth.json").unlink()
    assert world.execute(*["--dry-run"] * (end == "dry-run")) == (end != "dry-run")
    assert not world.sorts and not topic_rows(world)


def test_unapproved_items_stay_idle_with_spare_capacity(world):
    world.issues = [issue(1, tags=()), issue(2, tags=("needs-owner", "autopilot")), issue(3)]
    world.prs = [pr(20, 1), pr(21, 2), pr(22, 3, labels=labels("needs-owner"))]
    assert world.execute() == 0
    assert not world.prompts and not world.has("git", "fetch")
    assert not world.has("gh", "pr", "edit") and not world.has("gh", "issue", "edit")


FORK_PR = "open closing PR #20 from a fork"


@pytest.mark.parametrize(("state", "conclusion", "approval"), [
    ({}, "success", ("autopilot",)), ({}, "failure", ("autopilot",)),
    ({"mergeStateStatus": "BEHIND"}, "success", ("autopilot",)),
    ({"labels": labels("autopilot-fix-2")}, "failure", ("autopilot",)),
    ({"labels": labels("needs-owner")}, "success", ("autopilot",)), ({}, "success", ("autopilot", "needs-owner")),
    ({}, "success", ()),
], ids=["passed", "failed", "behind", "fixes-used", "paused", "issue-paused", "issue-not-approved"])
def test_pr_from_a_fork_gets_only_a_skip_row_each_poll(world, state, conclusion, approval):
    """#173: a stranger's PR that closed an approved issue got a review and a merge once its checks passed. The owner
    reviews and merges it. It stays an open PR of its issue, which gets no worker. The issue's row names the PR."""
    world.issues = [issue(1, tags=approval)]
    world.prs = [pr(isCrossRepository=True, **state)]
    world.checks = [check(name=REQUIRED, conclusion=conclusion)]
    assert ap.main(["--repo", str(world.repo), "--interval", "1"],
                   start_job=lambda job, scratch: pytest.fail(f"started {job.item} {job.action}")) == 0
    poll = [["pr#20", "skip", "PR comes from a fork; the owner reviews and merges it"]]
    if approval:
        poll += [["issue#1", "skip", f"issue has needs-owner; {FORK_PR}" if "needs-owner" in approval else FORK_PR]]
    assert [r[1:4] for r in world.rows() if r[1] != "queue"] == poll * 2  # the run stops after two empty ticks
    assert all(c[0] in {"git", "ps"} or c[2] in {"list", "view"} or c[1:3] == ["label", "create"] for c in world.calls)


@pytest.mark.parametrize("held_by", ["", "pr", "worktree", "worker"])
@pytest.mark.parametrize(("paths", "kept"), [("src/**", "src/**"), ("_No response_", "**")],
                         ids=["readable", "unreadable"])
def test_pr_from_a_fork_reserves_no_paths(world, capsys, paths, kept, held_by):
    """#188: a stranger's issue without readable Allowed paths and a PR for it from a fork stopped every launch. The
    kit's own work on the same issue still reserves its paths."""
    world.issues = [issue(1, paths, tags=()), issue(2, "src/file.py")]
    world.prs = [pr(isCrossRepository=True)]
    if held_by == "pr":
        world.prs.append(pr(21, headRefName="1-task-1"))
    elif held_by:
        running_worker(world, 1)
        world.processes *= held_by == "worker"
    rows = dry_rows(world, capsys)
    assert [r for r in rows if r[0] == "issue#2"] == [
        ["issue#2", "skip", f"allowed path src/file.py overlaps #1's {kept}"] if held_by else ["issue#2", *LAUNCH]]


def test_busy_paths_and_configured_capacity_span_ticks(world, capsys):
    """Review of PR #187: a row names the overlapping issue also when no slot is free. #3, which waits for a slot,
    keeps no paths from #4."""
    world.prs = []
    world.issues = [issue(1, "src/changed.py"), issue(2, "docs/**"), issue(3, "other"), issue(4, "other"),
                    issue(5, "docs/file.md"), issue(9, "src/**")]
    folder = world.repo.parent / "project-wt/9-task-9"
    world.worktrees = f"worktree {folder}\nbranch refs/heads/9-task-9\n\n"
    rows = dry_rows(world, capsys, "--max-workers", "1")
    assert [r for r in rows if r[0].startswith("issue#")] == [
        ["issue#1", "skip", "allowed path src/changed.py overlaps #9's src/**"], ["issue#2", *LAUNCH],
        ["issue#3", *AT_CAPACITY], ["issue#4", *AT_CAPACITY],
        ["issue#5", "skip", "allowed path docs/file.md overlaps #2's docs/**"],
        ["issue#9", *move(folder)], ["issue#9", *AT_CAPACITY]]
    rows = dry_rows(world, capsys)
    assert ["issue#9", *LAUNCH] in rows  # its own launch worktree does not keep its paths from it


@pytest.mark.parametrize("state", ["waiting", "paused", "issue-not-approved"])
def test_open_pr_keeps_its_issue_paths_from_launches(world, capsys, state):
    """Autopilot run of 2026-12-17: #75 and #80 launched over #61's paths while PR #97 waited for its checks."""
    world.issues = [issue(61, "workers/run_workers.py workers/autopilot_fix.py",
                          tags=() if state == "issue-not-approved" else ("autopilot",)),
                    issue(75, "workers/run_workers.py"), issue(80, "workers/autopilot_fix.py"), issue(81, "docs/**")]
    world.prs = [pr(97, 61, labels=labels("needs-owner") if state == "paused" else [])]
    world.checks = [check(status="in_progress", conclusion=None)]
    rows = dry_rows(world, capsys, "--max-workers", "1")
    assert [r[1] for r in rows if r[0] == "pr#97"] == {"waiting": ["wait"], "paused": ["skip"]}.get(state, [])
    assert ["issue#75", "skip", "allowed path workers/run_workers.py overlaps #61's workers/run_workers.py"] in rows
    assert ["issue#80", "skip", "allowed path workers/autopilot_fix.py overlaps #61's workers/autopilot_fix.py"] in rows
    assert ["issue#81", *LAUNCH] in rows  # the PR takes no worker slot


CHECKS_PENDING = f"waiting for all head checks to end and {REQUIRED} to succeed"
AT_CAPACITY = ["wait", "worker active or at capacity"]
LAUNCH = ["launch", "open, approved and unblocked"]
REVIEW = ["pr#108", "review", "head checks passed"]
LAUNCH_OVERLAP = ["issue#110", "skip",
                  "allowed path workers/test_run_workers.py overlaps #76's workers/test_run_workers.py"]


def same_time(text):
    """text, with TIME for the time in the name of each folder in stopped/."""
    return re.sub(r"(stopped/\d+-)\d{8}T\d{6}Z", r"\1TIME", text)


def move(folder):
    folder = Path(folder)
    return ["move", f"{folder}, where a worker stopped, to {folder.parent}/stopped/{folder.name.split('-')[0]}-TIME"]


def would_open(folder):
    return ["opened", f"would open the PR of the commit that a stopped launch left in {folder}"]


def stays(folder, why):
    return ["skip", f"{folder} stays and needs the owner: {why}"]


def must_link(pr, issue):
    return ["wait", f"GitHub must link its open PR #{pr} first: the PR's text needs the line Closes #{issue}"]


def overlapping_prs(world, **state):
    """PR #107 and PR #108 of 2026-12-17 close #76 and #89, which both name workers/run_workers.py.
    GitHub lists the newer PR first. Issue #110 asks for a launch on a file that only #76 also names."""
    world.issues = [issue(76, "workers/run_workers.py workers/test_run_workers.py"),
                    issue(89, "workers/run_workers.py"), issue(110, "workers/test_run_workers.py")]
    world.prs = [pr(108, 89, headRefName="89-task-89", **state), pr(107, 76, headRefName="76-task-76", **state)]


def dry_rows(world, capsys, *options):
    assert world.dry(*options) == 0
    return [line.split("\t")[1:4] for line in same_time(capsys.readouterr().out).splitlines()]


def two_ticks(world, start, *options):
    assert ap.main(["--repo", str(world.repo), "--interval", "1", "--hours", "0.0004", *options],
                   start_job=start) == 0


def still_running():
    """An item process that the second tick finds still running, and that has ended when the run stops."""
    polls = iter([None])
    return SimpleNamespace(poll=lambda: next(polls, 0))


@pytest.mark.parametrize("workers", ["1", "3"])
@pytest.mark.parametrize(("step", "reason"), [("update", "behind or conflicting with main"),
                                              ("fix", "failed checks on head"), ("review", "head checks passed")])
def test_overlapping_open_prs_take_their_steps_in_the_same_poll(world, capsys, step, reason, workers):
    """Dry run of 2026-12-17: pr#107 and pr#108 each skipped for the other's paths, so neither PR could move."""
    overlapping_prs(world, **{"mergeStateStatus": "BEHIND"} if step == "update" else {})
    if step == "fix":
        world.checks = [check(conclusion="failure")]
    rows = dry_rows(world, capsys, "--max-workers", workers)
    second = [step, reason] if workers == "3" else AT_CAPACITY
    assert [r for r in rows if r[0].startswith("pr#")] == [["pr#107", step, reason], ["pr#108", *second]]
    # An open PR still keeps its paths from launches (#99). The row names its issue also when no slot is free.
    assert LAUNCH_OVERLAP in rows


def test_running_step_keeps_no_overlapping_pr_from_its_step(world):
    """Two ticks. PR #107's review starts in the first one and still runs in the second, when the owner marks PR #108
    ready."""
    overlapping_prs(world)
    world.prs[0]["isDraft"] = True
    started = []

    def start(job, scratch):
        started.append(job.item)
        world.prs[0]["isDraft"] = False
        return still_running() if job.item == "pr#107" else SimpleNamespace(poll=lambda: 0)
    two_ticks(world, start)
    assert started == ["pr#107", "pr#108"]
    rows = [r[1:4] for r in world.rows() if r[2] != "started"]
    draft = ["pr#108", "wait", "head checks passed, merge state CLEAN"]
    assert [r for r in rows if r[0] == "pr#108"] == [draft, REVIEW]
    assert [r for r in rows if r[0] == "issue#110"] == [LAUNCH_OVERLAP] * 2


def test_two_prs_that_close_the_same_issue_take_one_step_at_a_time(world, capsys):
    overlapping_prs(world)
    world.prs.append(pr(111, 76))
    rows = dry_rows(world, capsys)
    assert [r for r in rows if r[0].startswith("pr#")] == [["pr#107", "review", "head checks passed"], REVIEW,
                                                           ["pr#111", *AT_CAPACITY]]


def test_pr_step_needs_usable_allowed_paths_and_a_handoff_to_the_owner_does_not(world, capsys):
    overlapping_prs(world)
    for item in world.issues[:2]:
        item["body"] = "### Goal\nNames no paths."
    world.prs[1]["labels"] = labels("autopilot-invalid-review-2")
    rows = dry_rows(world, capsys)
    assert [r for r in rows if r[0].startswith("pr#")] == [
        ["pr#108", "skip", "parallel runs require a non-empty Allowed paths: line"],
        ["pr#107", "needs-owner", "two invalid reviews"]]
    # An issue whose paths autopilot cannot read can change any path.
    assert ["issue#110", "skip", "allowed path workers/test_run_workers.py overlaps #76's **"] in rows


def test_approval_that_github_shows_behind_though_it_has_mains_tip_updates_only_once_main_moves(world):
    """Review of PR #182. Four ticks. The reviews of PR #107 and PR #108 approve them, then their required checks end as
    skipped, and GitHub shows both heads BEHIND although they have main's tip. An update would change nothing. Main
    moves after the second tick, and then both take an update, though their paths overlap."""
    overlapping_prs(world)
    world.prs[1]["headRefOid"] = SECOND_COMMIT
    world.checks = [check(head=head, name=REQUIRED) for head in (HEAD, SECOND_COMMIT)]
    started = []

    def start(job, scratch):
        started.append((job.item, job.action, world.clock))
        if job.action == "review":  # what the review step reports to the queue
            (scratch / "approval").write_text(job.pr["headRefOid"])
            next(c for c in world.checks if c["head_sha"] == job.pr["headRefOid"])["conclusion"] = "skipped"
            next(p for p in world.prs if p["number"] == job.pr["number"])["mergeStateStatus"] = "BEHIND"
        return SimpleNamespace(poll=lambda: 0)

    def main_moves(seconds):
        world.clock += seconds
        if world.clock == 2 and MAIN not in world.mains:
            world.mains.append(MAIN)
    with pytest.MonkeyPatch.context() as m:
        m.setattr(ap, "sleep", main_moves)
        two_ticks(world, start, "--hours", "0.0007")  # three ticks
    assert started == [("pr#107", "review", 0), ("pr#108", "review", 0), ("pr#107", "update", 2),
                       ("pr#108", "update", 2)]
    waits = f"{CHECKS_PENDING}; it finished with skipped, merge state BEHIND"
    assert [r[1:4] for r in world.rows() if r[2] == "wait" and r[1].startswith("pr#")] == [
        ["pr#107", "wait", waits], ["pr#108", "wait", waits]]


@pytest.mark.parametrize("workers", ["1", "3"])
def test_owner_handoff_takes_a_slot_only_after_the_pr_steps(world, capsys, workers):
    """Review of PR #114: with one worker, PR #107's handoff, which adds its issue's missing needs-owner label, took
    the slot that PR #108's review needed."""
    overlapping_prs(world)
    world.prs[1]["labels"] = labels("needs-owner", "autopilot-fix-2")
    rows = dry_rows(world, capsys, "--max-workers", workers)
    handoff = ["needs-owner", "two fix rounds used"] if workers == "3" else AT_CAPACITY
    assert [r for r in rows if r[0].startswith("pr#")] == [REVIEW, ["pr#107", *handoff]]


def test_running_launch_keeps_its_paths_from_other_launches(world):
    """Two ticks. #1's worker starts in the first one and still runs in the second."""
    world.prs = []
    world.issues = [issue(1), issue(2, "src/file.py")]
    started = []

    def start(job, scratch):
        started.append(job.item)
        return still_running()
    two_ticks(world, start)
    assert started == ["issue#1"]
    overlap = ["issue#2", "skip", "allowed path src/file.py overlaps #1's src/**"]
    assert [r[1:4] for r in world.rows() if r[1] != "queue" and r[2] != "started"] == [
        ["issue#1", *LAUNCH], overlap, ["issue#1", "wait", "worker already running"], overlap]


@pytest.mark.parametrize(("change", "launched"), [
    ({"state": "CLOSED"}, [("issue#1", 0), ("issue#3", 1), ("issue#2", 2), ("issue#3", 2)]),
    ({"body": issue(1, "docs/**")["body"]}, [("issue#1", 0), ("issue#1", 2), ("issue#2", 2)]),
], ids=["closed", "edited"])
def test_running_launch_keeps_the_paths_it_started_with_until_it_ends(world, change, launched):
    """Review of PR #187. Three ticks. The owner closes #1 or edits its paths while its worker runs, which ends before
    the third tick. An edited issue keeps its current paths too."""
    world.prs = []
    world.issues = [issue(1), issue(2, "src/file.py")]
    started = []

    def start(job, scratch):
        started.append((job.item, world.clock))
        if world.clock:
            return SimpleNamespace(poll=lambda: 0)
        world.issues[0].update(change)
        world.issues.append(issue(3, "docs/file.md"))
        return still_running()
    two_ticks(world, start, "--hours", "0.0007")  # three ticks
    assert started == launched
    rows = [r[1:4] for r in world.rows()]
    assert rows.count(["issue#2", "skip", "allowed path src/file.py overlaps #1's src/**"]) == 2
    assert rows.count(["issue#3", "skip", "allowed path docs/file.md overlaps #1's docs/**"]) == 2 * ("body" in change)


def launch_worktree(world, n):
    """Issue n's launch worktree, in which no worker runs."""
    folder = world.repo.parent / f"project-wt/{n}-task-{n}"
    world.worktrees += f"worktree {folder}\nHEAD {HEAD}\nbranch refs/heads/{folder.name}\n\n"
    return folder


@pytest.mark.parametrize("first", ["not-opened", "from-a-fork", "unlinked", "closed", "merged", "issue-not-approved"])
def test_launch_worktree_without_an_open_pr_keeps_its_paths_and_goes_on_unless_its_branch_had_a_pr(world, capsys,
                                                                                                   first):
    """#235: GitHub shows no PR from the branch of #76's launch, or only a stranger's PR from a branch with the same
    name, so autopilot goes on with the issue. It leaves the worktree alone while GitHub does not link PR #107 to #76
    yet, and when PR #107 is closed or merged. A launch outside autopilot leaves the same worktree, also for an issue
    without the autopilot label."""
    overlapping_prs(world)
    world.issues[0] = issue(76, "workers/test_run_workers.py")  # apart from the paths of PR #108
    folder = launch_worktree(world, 76)
    if first in ("unlinked", "from-a-fork"):
        world.prs[1].update(closingIssuesReferences=[], isCrossRepository=first == "from-a-fork")
    elif first in ("closed", "merged"):
        world.prs[1]["state"] = first.upper()
    else:
        del world.prs[1]
    if first == "issue-not-approved":
        world.issues[0]["labels"] = []
    world.issues.append(issue(111, "docs/**"))
    rows = [r for r in dry_rows(world, capsys, "--max-workers", "2") if r[0].startswith("issue#") or r == REVIEW]
    goes_on = first in ("not-opened", "from-a-fork")
    expected = {"issue-not-approved": [], "unlinked": [must_link(107, 76)]}.get(
        first, [move(folder), LAUNCH] if goes_on else [
            ["skip", f"{folder} belongs to {URL}/pull/107, which is {first}"]])
    assert rows == [REVIEW, *(["issue#76", *row] for row in expected), ["issue#89", "skip", "open closing PR"],
                    LAUNCH_OVERLAP, ["issue#111", *(AT_CAPACITY if goes_on else LAUNCH)]]


def message(n, title="Task"):
    return f"{title} {n} (#{n})\n\nWorker: codex exec."


@pytest.mark.parametrize(("commits", "stopped", "row"), [
    ([], False, None), ([message(76)], False, would_open), ([message(76, "Older title")], True, would_open),
    ([message(76) + "\n\nSigned-off-by: a hook"], False, would_open), ([], True, "again"),
    *((commits, False, "unknown commits") for commits in (
        ["Half of the work"], ["Task 76 (#76)"], [message(75)], [message(76), "More work"], [message(76)] * 2))],
    ids=["changes", "commit", "commit-after-a-stop", "commit-with-a-trailer", "second-stop", "workers-commit",
         "workers-commit-with-the-title", "other-issue", "two-commits", "launchers-commit-twice"])
def test_rows_of_a_left_launch_say_how_autopilot_goes_on(world, capsys, commits, stopped, row):
    """#235: the launcher's commit shows that the worker finished. Other work moves away only once. A folder of issue #7
    or #760 in stopped/ is none of #76. A dry run changes nothing."""
    world.prs = []
    world.issues = [issue(76, "workers/**")]
    folder = launch_worktree(world, 76)
    world.left_commits, world.committed = commits, b"workers/file.py\0"
    for n in (7, 760, *[76] * stopped):
        (folder.parent / f"stopped/{n}-20261230T101500Z").mkdir(parents=True)
    before = sorted(folder.parent.rglob("*"))
    why = f"a worker stopped again, after {folder.parent}/stopped/76-TIME" if row == "again" else row
    expected = [move(folder), LAUNCH] if not row else [row(folder) if callable(row) else stays(folder, why)]
    assert [r for r in dry_rows(world, capsys) if r[0] != "queue"] == [["issue#76", *r] for r in expected]
    assert {" ".join(c[:3]) for c in world.calls if c[0] == "gh"} == {
        "gh repo view", "gh label list", "gh issue list", "gh pr list"}
    assert {" ".join(c[1:3]) for c in world.calls if c[0] == "git" and "--get-regexp" not in c} == {
        "worktree list", "remote get-url", "log -z"} | ({"diff refs/heads/76-task-76~"} if row is would_open else set())
    assert sorted(folder.parent.rglob("*")) == before and not ap.tags(world.issues[0]) - {"autopilot"}


def test_commit_of_a_stopped_launch_waits_for_no_overlapping_issue(world, capsys):
    """#235: PR #107 also changes the file that #110's stopped launch committed. The work is done, so its PR opens, as
    the steps of open PRs do not wait for each other. Without the commit, a new worker must wait."""
    overlapping_prs(world)
    folder = launch_worktree(world, 110)
    world.left_commits, world.committed = [message(110)], b"workers/test_run_workers.py\0"
    rows = dry_rows(world, capsys)
    assert ["issue#110", *would_open(folder)] in rows and LAUNCH_OVERLAP not in rows
    world.left_commits = []
    assert LAUNCH_OVERLAP in dry_rows(world, capsys)


@pytest.mark.parametrize("folder", ["project", "other-wt/76-task-76", "project-wt/old/76-task-76", "76-task-76"])
def test_worktree_outside_the_worktree_folder_reserves_no_paths(world, capsys, folder):
    """#188: a branch such as 2026-december in the owner's checkout reserved every path, as #2026 does not exist."""
    world.prs = []
    world.issues = [issue(76, "workers/**"), issue(110, "docs/**")]
    kept = world.repo.parent / "project-wt/76-task-76"

    def listed(path, branch):
        return f"worktree {path}\nHEAD {HEAD}\nbranch refs/heads/{branch}\n\n"
    outside = "".join(listed(world.repo.parent / folder, branch) for branch in ("2026-december", "76-task-76"))
    world.worktrees = outside
    assert [r for r in dry_rows(world, capsys) if r[0] != "queue"] == [["issue#76", *LAUNCH], ["issue#110", *LAUNCH]]
    world.worktrees = listed(kept, "76-task-76") + outside  # the row names the launch worktree, not a later one
    assert [r for r in dry_rows(world, capsys) if r[0] != "queue"] == [
        ["issue#76", *move(kept)], ["issue#76", *LAUNCH], ["issue#110", *LAUNCH]]


@pytest.mark.parametrize("state", ["left", "running", "open-pr", "no-worktree"])
def test_paused_issue_with_a_launch_worktree_names_its_folder(world, capsys, state):
    """#188: the row said only that the issue has needs-owner, while its worktree kept its paths from other launches.
    Autopilot goes on with the worktree only after the owner takes the label off."""
    world.issues = [issue(76, "workers/**", tags=("autopilot", "needs-owner"))]
    world.prs = [pr(107, 76)] if state == "open-pr" else []
    if state != "no-worktree":
        running_worker(world, 76)
    if state != "running":
        world.processes = ""
    folder = world.repo.parent / "project-wt/76-task-76"
    left = {"left": f"; a launch worktree is left in {folder}",
            "running": f"; a launch worktree is left in {folder}: worker already running"}
    assert [r for r in dry_rows(world, capsys) if r[0] == "issue#76"] == [
        ["issue#76", "skip", "issue has needs-owner" + left.get(state, "")]]


def running_worker(world, n):
    """Issue n's launch worktree, in which ps shows a worker."""
    wt = world.repo.parent / f"project-wt/{n}-task-{n}"
    wt.mkdir(parents=True)
    world.worktrees += f"worktree {wt}\nHEAD {HEAD}\nbranch refs/heads/{wt.name}\n\n"
    world.processes += f"/opt/bin/codex exec --json -C {wt} -o {wt.parent}/logs/{n}.result.md -\n"


@pytest.mark.parametrize("shown", [True, False], ids=["readable", "unreadable"])
@pytest.mark.parametrize("held_by", ["worker", "worktree", "pr"])
def test_closed_issue_keeps_its_paths_while_its_work_is_active(world, capsys, held_by, shown):
    """Review of PR #187: the owner closes #76 while a worker that autopilot did not start runs, or while the issue's
    launch worktree or open PR is left. The open issues then omit #76."""
    overlapping_prs(world)
    if held_by != "pr":
        del world.prs[1]
        running_worker(world, 76)
    if held_by == "worktree":
        world.processes = ""
    world.issues.append(issue(111, "docs/**"))
    world.issues[0]["state"] = "CLOSED"
    if not shown:
        del world.issues[0]
    rows = dry_rows(world, capsys)
    assert [r for r in rows if r[0] in {"issue#76", "issue#110", "issue#111"}] == (
        [LAUNCH_OVERLAP, ["issue#111", *LAUNCH]] if shown else
        [["issue#110", "skip", "allowed path workers/test_run_workers.py overlaps #76's **"],
         ["issue#111", "skip", "allowed path docs/** overlaps #76's **"]])


@pytest.mark.parametrize("workers", ["2", "3"])
def test_worker_that_autopilot_did_not_start_takes_a_worker_slot(world, capsys, workers):
    world.issues = [issue(1), issue(76, "workers/**"), issue(81, "docs/**")]
    running_worker(world, 76)
    rows = dry_rows(world, capsys, "--max-workers", workers)
    assert [r for r in rows if r[0] != "queue"] == [
        ["pr#20", "review", "head checks passed"], ["issue#1", "skip", "open closing PR"],
        ["issue#76", "wait", "worker already running"], ["issue#81", *(LAUNCH if workers == "3" else AT_CAPACITY)]]


def test_run_goes_on_while_no_slot_is_free_for_an_overlapping_issue(world):
    """The worker of #76, which autopilot did not start, holds the only slot. #110 gets a skip row in each poll."""
    overlapping_prs(world)
    world.prs = []
    world.issues = [dict(world.issues[0], labels=[]), world.issues[2]]
    running_worker(world, 76)
    assert ap.main(["--repo", str(world.repo), "--interval", "1", "--hours", "0.001", "--max-workers", "1"],
                   start_job=lambda job, scratch: pytest.fail(f"started {job.item}")) == 0
    rows = [r[1:4] for r in world.rows() if r[2] != "create-label"]
    assert rows == [LAUNCH_OVERLAP] * 4 + [["queue", "stop", "time limit"]]


def test_kit_issue_without_a_used_by_section_gets_a_skip_row_and_no_worker(world):
    """Four polls, because #76's worker runs. The skip row of #1 counts as no failure, or the third would end the run."""
    world.prs = []
    world.kit_repo = REPO
    world.issues = [issue(1), issue(76, "workers/**")]
    running_worker(world, 76)
    assert ap.main(["--repo", str(world.repo), "--interval", "1", "--hours", "0.001"],
                   start_job=lambda job, scratch: pytest.fail(f"started {job.item}")) == 0
    rows = [r[1:4] for r in world.rows() if r[2] != "create-label"]
    assert rows == [["issue#1", "skip", issue_check.USED_BY], ["issue#76", "wait", "worker already running"]] * 4 + [
        ["queue", "stop", "time limit"]]
    assert not world.has("git", "fetch") and not world.has("git", "worktree", "add")


@pytest.mark.parametrize(("kit_repo", "used_by"), [
    (REPO, "Adds no feature"), (REPO, "- Started by: src/new.py\n- First use: project"), ("team/agent-kit", None)],
    ids=["no-feature", "feature", "other-repo"])
def test_issue_with_a_used_by_section_or_of_another_repo_launches(world, capsys, kit_repo, used_by):
    world.prs = []
    world.kit_repo = kit_repo
    if used_by:
        world.issues[0]["body"] += f"\n### Used by\n{used_by}"
    assert ["issue#1", *LAUNCH] in dry_rows(world, capsys)


def test_open_pr_of_a_kit_issue_without_a_used_by_section_gets_its_fix_round_review_and_merge(world):
    world.kit_repo = REPO
    world.checks = [check(conclusion="failure", name=REQUIRED)]
    assert world.execute() == 0
    assert [r[2] for r in world.rows() if r[1] == "pr#20" and r[2] in {"fix", "review", "skip"}] == ["fix", "review"]
    assert world.prs[0]["state"] == "MERGED"


def test_autopilots_own_worker_takes_one_slot_although_ps_shows_it_too(world):
    """Two ticks with two workers. #1's launch still runs in the second one, when the owner has approved #2."""
    world.prs = []
    started = []

    def start(job, scratch):
        started.append(job.item)
        if job.item == "issue#2":
            return SimpleNamespace(poll=lambda: 0)
        running_worker(world, 1)
        world.issues.append(issue(2, "docs/**"))
        return still_running()
    two_ticks(world, start, "--max-workers", "2")
    assert started == ["issue#1", "issue#2"]


def test_check_of_worker_processes_runs_no_command_past_the_run_deadline(world, capsys, monkeypatch):
    """Codex review of PR #119, round 2: the check of a worker process read its worktree's origin with a git command
    that the run's deadline did not bound, so a git that blocked kept the poll past --hours. The Used by check of #77
    reads the origin of the kit's checkout in the same way."""
    world.issues += [issue(76, "workers/**"), issue(77, "docs/**")]
    running_worker(world, 76)

    def run(cmd, **kw):
        assert "timeout" in kw or autopilot_github.DEADLINE.get() == float("inf"), f"{cmd} outlasts the deadline"
        return world.run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    rows = dry_rows(world, capsys)
    assert ["issue#76", "wait", "worker already running"] in rows and world.has("ps")
    assert ["issue#77", *LAUNCH] in rows


def test_autopilot_refuses_foreign_checkout_before_log_or_gh(runner_hubs, monkeypatch, capsys):
    owner, _ = runner_hubs
    monkeypatch.setattr(ap, "gh", lambda *args: pytest.fail("foreign queue read"))
    assert ap.main(["--repo", str(owner / "agent-kit"), "--dry-run"]) == 1
    assert str(owner) in capsys.readouterr().err and not (owner / "agent-kit-wt").exists()


def test_remote_identity_mismatch_never_reaches_queue_on_retry(world, monkeypatch):
    def redirected(cmd, **kw):
        if cmd[:3] == ["gh", "repo", "view"]:
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"nameWithOwner": "other/project", "url": URL}))
        return world.run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", redirected)
    assert world.execute() == 1
    assert not world.has("gh", "label") and not world.has("gh", "issue", "list")
