"""Exercise the queue and stop conditions without a GitHub login.

The other test_autopilot_*.py files run their items through the World and fixtures defined here.
"""
import fcntl
import json
import shutil
import signal
import subprocess
import threading
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace

import pytest

from test_new_hub import runner_hubs, write_inventory

import autopilot as ap
import autopilot_github
import autopilot_merge
from autopilot_github import OUTAGE_LIMIT_S
import merge_pr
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
REAL_RUN = subprocess.run  # before a world replaces it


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


def check(status="completed", conclusion="success", head=HEAD, seconds=None, name="unit"):
    """A check run. Pass name=REQUIRED for the check that the merge waits for."""
    run = dict(head_sha=head, name=name, id=456, status=status, conclusion=conclusion,
               details_url=f"{URL}/actions/runs/123/job/456")
    if seconds is not None:
        run.update(started_at="2026-12-07T10:00:00Z",
                   completed_at=f"2026-12-07T10:{seconds // 60:02d}:{seconds % 60:02d}Z")
    return run


def inline_job(job, scratch):
    code = ap.worker(job, scratch)
    return SimpleNamespace(poll=lambda: code)


class World:
    def __init__(self, tmp, monkeypatch):
        self.repo = tmp / "project"
        self.repo.mkdir(exist_ok=True)
        self.issues = [issue()]
        self.prs = [pr()]
        self.checks = [check(name=REQUIRED)]
        self.worktrees = ""
        self.processes = ""  # what ps lists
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
        self.update_heads = [COMMIT, UPDATED_AGAIN]
        self.ci_seconds = 0  # how long checks run on a head that GitHub's branch update makes
        self.ci_done = 0.
        self.unreviewed = []  # merge_pr's answer for files beyond the review and main
        self.compared = []
        self.mains = [BASE]  # main's tips on GitHub, oldest first
        self.merged = {}  # the tip of main in each head that a branch update made
        self.base_lag = 0.  # seconds before the PR data shows the base that a branch update merged
        self.base_due = None
        monkeypatch.setattr(subprocess, "run", self.run)

    def advance_head(self, head):
        self.prs[0]["headRefOid"] = head
        self.checks = [check(head=head, name=REQUIRED)]

    def main_tip(self):
        """Main's tip on GitHub. The PR data can show an older base. A newer one means main moved."""
        if self.prs and self.prs[0]["baseRefOid"] not in self.mains:
            self.mains.append(self.prs[0]["baseRefOid"])
        return self.mains[-1]

    def shown(self, pull):
        # Required checks still running keep a PR from a clean merge state.
        if pull["mergeStateStatus"] == "CLEAN" and self.clock < self.ci_done:
            return dict(pull, mergeStateStatus="BLOCKED")
        return pull

    def unreviewed_files(self, checkout, reviewed, head, tip, remaining):
        self.compared.append((reviewed, head, tip))
        self.main_tip()
        if self.mains.index(tip) < self.mains.index(self.merged.get(head, BASE)):
            return [b"from-main"]  # against an older tip, main's changes in the head look unreviewed
        return self.unreviewed

    def run(self, cmd, **kw):
        cmd = list(map(str, cmd))
        self.calls.append(cmd)
        if self.base_due and self.clock >= self.base_due[0]:
            self.prs[0]["baseRefOid"], self.base_due = self.base_due[1], None
        out = ""
        rc = 0
        if cmd[0] == "gh":
            if cmd[1:3] == ["repo", "view"]:
                out = dict(nameWithOwner=REPO, url=URL)
            elif cmd[1:3] == ["issue", "list"]:
                out = [i for i in self.issues if i["state"] == "OPEN"]
            elif cmd[1:3] == ["pr", "list"]:
                head = cmd[cmd.index("--head") + 1] if "--head" in cmd else None
                state = cmd[cmd.index("--state") + 1]
                out = [self.shown(p) for p in self.prs if (state == "all" or p["state"] == state.upper()) and
                       head in {None, p["headRefName"]}]
            elif cmd[1:3] == ["issue", "view"]:
                out = next(i for i in self.issues if str(i["number"]) == cmd[3])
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
                    self.merged[head] = self.main_tip()
                    self.base_due = (self.clock + self.base_lag, self.merged[head])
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
                self.main_tip()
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
            elif cmd[1:3] == ["config", "--get-regexp"] or cmd[1] == "reflog":  # the checkout's own branches
                return REAL_RUN(cmd, **kw)
            elif cmd[1:3] == ["worktree", "add"]:
                Path(cmd[-2]).mkdir(parents=True)
            elif "get-url" in cmd:
                out = URL + ".git"
            elif cmd[1] == "ls-remote":
                assert cmd[-2:] == ["origin", "refs/heads/main"]
                out = f"{self.main_tip()}\trefs/heads/main\n"
            elif cmd[1:3] == ["merge-base", "--is-ancestor"]:
                tip, head = cmd[3:5]
                self.main_tip()
                rc = int(self.mains.index(tip) > self.mains.index(self.merged.get(head, BASE)))
            elif cmd[1] == "clone":
                (Path(cmd[-1]) / ".git").mkdir(parents=True, exist_ok=True)
            elif cmd[1:] == ["ls-tree", "main", "--", ".github/review-lens.md"]:
                out = ""  # main has no review lens
            elif cmd[1] == "ls-tree":
                assert cmd[-1] == "rules.toml"
                out = "rules.toml\n" if self.rules_revisions.intersection(cmd) else ""
            elif cmd[1] == "rev-parse":
                refs = [v for v in cmd[2:] if not v.startswith("-")]
                def resolve(ref):
                    if ref.startswith(("main", "origin/main", "MERGE_HEAD")):
                        return self.main_tip()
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
            elif cmd[1] not in {"add", "commit", "push", "fetch", "checkout", "switch", "cat-file"}:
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
        logs = self.repo.parent / "project-wt" / "logs"
        return [line.split("\t") for path in logs.glob("*.tsv") for line in path.read_text().splitlines()]


def make_world(hub, monkeypatch):
    w = World(hub, monkeypatch)
    monkeypatch.setenv("GH_TOKEN", "owner")
    monkeypatch.setenv("GITHUB_TOKEN", "owner")
    for module in (ap, autopilot_github, autopilot_merge, merge_pr):
        monkeypatch.setattr(module, "monotonic", lambda: w.clock)
    for module in (ap, autopilot_github, autopilot_merge, merge_pr):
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
    world.worktrees = "worktree /tmp/elsewhere\nbranch refs/heads/8-task-8\n\n"
    world.prs = [pr(closes=7, labels=labels("needs-owner"))]
    assert world.dry() == 0
    rows = [line.split("\t") for line in capsys.readouterr().out.splitlines()]
    launched = [r[1] for r in rows if len(r) == 5 and r[2] == "launch"]
    assert launched == ["issue#1", "issue#4"]  # the existing worker occupies the third slot
    reads = {("repo", "view"), ("issue", "list"), ("pr", "list"), ("issue", "view"),
             ("pr", "view"), ("label", "list")}
    assert all((c[0] == "gh" and tuple(c[1:3]) in reads) or
               (c[0] == "git" and c[1:3] in (["worktree", "list"], ["remote", "get-url"], ["config", "--get-regexp"]))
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


TLS = 'Get "https://api.github.com/graphql": net/http: TLS handshake timeout'
NO_ROUTE = "ssh: connect to host github.com port 22: Operation timed out\nfatal: Could not read from remote repository."


def fail_reads(world, monkeypatch, fails):
    """Fail each command for which fails(cmd) returns an error: what the command prints, or the exception itself. Only a
    caller that captures what the command prints gets it."""
    def run(cmd, **kw):
        if error := fails(list(map(str, cmd))):
            world.calls.append(list(map(str, cmd)))
            captured = kw.get("capture_output") or kw.get("stderr") == subprocess.PIPE
            raise error if isinstance(error, Exception) else subprocess.CalledProcessError(
                1, cmd, "", error if captured else None)
        return previous(cmd, **kw)
    previous = subprocess.run
    monkeypatch.setattr(subprocess, "run", run)


def reasons(world, action):
    return [r[3] for r in world.rows() if r[2] == action]


def test_an_outage_of_a_few_minutes_does_not_stop_the_run(world, monkeypatch):
    """The run of 2026-12-18 stopped with work in its queue after three network failures within about three minutes, two
    of gh and one of git fetch."""
    def fails(cmd):
        if world.clock < 800 and cmd[:3] == ["gh", "issue", "list"]:
            return TLS
    fail_reads(world, monkeypatch, fails)
    assert world.execute("--interval", "180") == 0
    assert world.prs[0]["state"] == "MERGED" and world.clock > 800
    assert len([r for r in reasons(world, "network") if not r.startswith("trying")]) >= 3  # whole polls that failed
    assert all(TLS in r for r in reasons(world, "network"))
    assert not reasons(world, "failure") and reasons(world, "stop") == ["two empty ticks"]


def test_a_read_that_the_network_fails_once_does_not_cost_the_poll(world, monkeypatch):
    failed = []
    def fails(cmd):
        if cmd[:3] in (["gh", "issue", "list"], ["gh", "issue", "view"], ["git", "fetch", "--quiet"]) and (
                cmd[:3] not in failed):
            failed.append(cmd[:3])
            return TLS
    fail_reads(world, monkeypatch, fails)
    assert world.execute() == 0 and len(failed) == 3
    assert [r.split(":")[0] for r in reasons(world, "network")] == [
        f"trying {name} again in 5 s" for name in ("gh issue list", "gh issue view", "git fetch")]
    assert not reasons(world, "failure") and world.clock < 60
    assert len(world.prompts) == 1 and world.prs[0]["state"] == "MERGED"


@pytest.mark.parametrize("lost", ["GitHub", "a hung GitHub", "origin"])
def test_an_outage_past_its_limit_stops_the_run_and_names_the_network(world, monkeypatch, lost):
    """While only origin is lost, as with a blocked SSH port, each poll still reads the queue from GitHub."""
    def fails(cmd):
        if lost == "origin":
            return NO_ROUTE if cmd[:2] in (["git", "ls-remote"], ["git", "fetch"]) else None
        if cmd[:3] == ["gh", "pr", "list"]:
            return TLS if lost == "GitHub" else subprocess.TimeoutExpired(cmd, 60)
    fail_reads(world, monkeypatch, fails)
    assert world.execute("--interval", "180") == 1
    [stop] = reasons(world, "stop")
    assert stop.startswith("network outage of more than 60 minutes: ")
    assert {"GitHub": "TLS handshake timeout", "a hung GitHub": "timed out after 60 seconds",
            "origin": "port 22: Operation timed out"}[lost] in stop
    assert OUTAGE_LIMIT_S < world.clock < OUTAGE_LIMIT_S + 900
    assert not reasons(world, "failure") and not world.prompts
    assert f"up to {OUTAGE_LIMIT_S // 60} minutes" in ap.__doc__  # the usage text states the limit


def test_an_outage_that_ends_during_the_waits_past_its_limit_stops_the_run(world, monkeypatch):
    """Review of PR #154: the limit was checked only once every try of a read had failed. A read that failed after the
    limit, and got its answer on a later try of the same poll, let the run go on."""
    failures = []
    def fails(cmd):
        if world.clock < 3800 and cmd[:3] == ["gh", "issue", "list"]:
            failures.append(world.clock)
            return TLS
    fail_reads(world, monkeypatch, fails)
    assert world.execute() == 1 and not world.prompts
    assert reasons(world, "stop") == [f"network outage of more than 60 minutes: {TLS}"]
    assert failures[-2] - failures[0] <= OUTAGE_LIMIT_S < failures[-1] - failures[0]  # the first failure past the limit
    assert world.clock == failures[-1] < 3800


@pytest.mark.parametrize("lost", ["everything", "GitHub"])
def test_an_outage_whose_later_polls_fail_at_another_call_stops_the_run_past_its_limit(world, monkeypatch, lost):
    """Review of PR #154: the first poll failed at a read from GitHub, and each later one at its probe of origin, or at
    an earlier read while origin answered. The limit then ran from the second poll, and the outage ended before it."""
    failures = []

    def fails(cmd):
        if world.clock >= 3800 or lost == "GitHub" and cmd[0] == "git":
            return None
        if (failures and cmd[0] == "gh") or cmd[:3] == ["gh", "pr", "list"] or cmd[:2] == ["git", "fetch"]:
            failures.append((world.clock, cmd[:3]))
            return TLS
    fail_reads(world, monkeypatch, fails)
    assert world.execute("--interval", "180") == 1
    assert reasons(world, "stop") == [f"network outage of more than 60 minutes: {TLS}"]
    assert {call[0] for at, call in failures if at} >= {"git" if lost == "everything" else "gh"}
    second = next(at for at, call in failures if call != ["gh", "pr", "list"])
    assert failures[-1][0] - second < OUTAGE_LIMIT_S < failures[-1][0] == world.clock
    assert not world.prompts and not reasons(world, "failure")


def test_an_outage_that_ends_during_an_items_waits_past_its_limit_stops_the_run(world, monkeypatch):
    """Review of PR #154: an item whose read failed past the limit, and got its answer on a later try, reported no
    failure. The queue read GitHub all along, so the run went on."""
    failures = []

    def fails(cmd):
        if world.clock < 3800 and cmd[:3] == ["gh", "issue", "view"]:
            failures.append(world.clock)
            return TLS
    fail_reads(world, monkeypatch, fails)
    assert world.execute("--interval", "180") == 1
    assert reasons(world, "stop") == [f"network outage of more than 60 minutes: {TLS}"]
    assert failures[-1] - failures[0] > OUTAGE_LIMIT_S and world.clock > 3800 and not reasons(world, "failure")
    assert len(world.prompts) == 1  # the item that got its answer went on


def test_pushes_that_hang_with_origin_do_not_stop_the_run(world, monkeypatch):
    """Review of PR #154: three fix rounds at once met an outage. Each push ran out of time, and then the read of its
    branch from origin. Each counted as a failure, so the run stopped."""
    world.issues = [issue(n, f"src/{n}/**") for n in (1, 2, 3)]
    world.prs = [pr(20 + n, n) for n in (1, 2, 3)]
    world.checks = [check(conclusion="failure")]
    world.staged = world.committed = b""
    branches, pushes, inner = {}, [], subprocess.run

    def run(cmd, **kw):
        if cmd[:3] == ["git", "checkout", "--quiet"]:
            branches[kw["cwd"]] = cmd[4]
        if cmd[:3] == ["git", "branch", "--show-current"]:
            return subprocess.CompletedProcess(cmd, 0, branches[kw["cwd"]], "")
        if cmd[:2] == ["git", "diff"] and "-z" in cmd:
            return subprocess.CompletedProcess(cmd, 0, f"src/{branches[kw['cwd']][-1]}/x\0".encode(), b"")
        if cmd[:2] == ["git", "push"] or cmd[:2] == ["git", "ls-remote"] and "topic" in cmd[-1]:
            if cmd[1] == "push":
                pushes.append(cmd[-1])
                if len(pushes) == 3:  # the owner takes over, so the run ends
                    for item in world.prs:
                        item["labels"] += labels("needs-owner")
            raise subprocess.TimeoutExpired(cmd, 60)
        return inner(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    assert world.execute() == 0
    assert len(pushes) == 3 and reasons(world, "stop") == ["two empty ticks"]
    rows = reasons(world, "failure")  # which name the network, and count for nothing
    assert len(rows) == 3 and all(r.startswith("network: nothing tells whether origin has the push") for r in rows)
    assert all("autopilot-fix-1" in ap.tags(item) for item in world.prs)


ITEM_CALLS = {  # calls that the queue does not make itself, and how the network fails them
    "hung-read": (lambda cmd: cmd[:3] == ["gh", "issue", "view"], subprocess.TimeoutExpired),
    "read": (lambda cmd: cmd[:3] == ["gh", "pr", "view"], None),
    "merge-wait-read": (lambda cmd: cmd[-1] == "headRefOid,mergeStateStatus", None),
    "merge": (lambda cmd: cmd[:3] == ["gh", "pr", "merge"], None),
    "hung-origin-tip": (lambda cmd: cmd[:2] == ["git", "ls-remote"], subprocess.TimeoutExpired),
    "fetch": (lambda cmd: cmd[:3] == ["git", "fetch", "--quiet"], None),
    "hung-clone": (lambda cmd: cmd[:2] == ["git", "clone"], subprocess.TimeoutExpired),
}


@pytest.mark.parametrize(("matches", "error"), ITEM_CALLS.values(), ids=ITEM_CALLS)
def test_an_outage_that_only_the_items_meet_stops_the_run_past_its_limit(world, monkeypatch, matches, error):
    """Review of PR #154: each poll that read the queue cleared the outage, so a run whose every item met the same
    network failure went on until its time limit."""
    fail_reads(world, monkeypatch, lambda cmd: matches(cmd) and (error(cmd, 60) if error else TLS))
    assert world.execute("--interval", "180", "--hours", "3") == 1
    [stop] = reasons(world, "stop")
    assert stop.startswith("network outage of more than 60 minutes: ")
    assert ("timed out after 60 seconds" if error else TLS) in stop
    assert OUTAGE_LIMIT_S < world.clock < OUTAGE_LIMIT_S + 900
    assert not reasons(world, "failure") and len(world.prompts) <= 1 and world.prs[0]["state"] == "OPEN"


@pytest.mark.parametrize("between", ["the check runs", "the item works"])
def test_two_short_outages_of_the_items_are_no_long_one(world, monkeypatch, between):
    """The second outage starts more than an hour after the first. In between no item runs, or the next one gets its
    answers and then works for that long."""
    second = OUTAGE_LIMIT_S + 600
    fail_reads(world, monkeypatch, lambda cmd: TLS if cmd[:3] == ["gh", "issue", "view"] and (
        world.clock < 300 or second < world.clock < second + 300) else None)
    if between == "the check runs":
        failing = subprocess.run
        def run(cmd, **kw):
            pending = 200 < world.clock < second + 1  # from the poll after the item that the network ended
            world.checks = [check(name=REQUIRED, **(dict(status="in_progress", conclusion=None) if pending else {}))]
            return failing(cmd, **kw)
        monkeypatch.setattr(subprocess, "run", run)
    else:
        world.after_review = lambda: setattr(world, "clock", max(world.clock, second + 1))
    assert world.execute("--interval", "180", "--hours", "4") == 0
    assert world.clock > second and world.prs[0]["state"] == "MERGED" and len(world.prompts) == 1
    lost = [r for r in reasons(world, "network") if not r.startswith("trying")]
    assert len(lost) >= 2 and not reasons(world, "failure") and reasons(world, "stop") == ["two empty ticks"]


def test_an_outage_of_a_read_that_only_defers_its_pr_stops_the_run_past_its_limit(world, monkeypatch):
    """The queue takes a failed comparison of a kept approval's head with main as a wait, so the poll itself ends
    well. GitHub skipped the required check, so the approval waits, and shows the head behind main."""
    world.checks = [check(name="lint"), check(name=REQUIRED, conclusion="skipped")]
    world.after_review = lambda: world.prs[0].update(mergeStateStatus="BEHIND")
    updated = subprocess.run
    def run(cmd, **kw):
        if cmd[:3] == ["gh", "pr", "update-branch"]:
            return subprocess.CompletedProcess(cmd, 0, "PR branch already up-to-date", "")
        return updated(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    fail_reads(world, monkeypatch, lambda cmd: TLS if "/compare/" in " ".join(cmd[:3]) else None)
    assert world.execute("--interval", "180", "--hours", "3") == 1
    assert reasons(world, "stop") == [f"network outage of more than 60 minutes: {TLS}"]
    assert OUTAGE_LIMIT_S < world.clock < OUTAGE_LIMIT_S + 900 and not reasons(world, "failure")


def test_short_outages_never_add_up_to_the_limit(world, monkeypatch):
    """GitHub answers in between, while a slow check keeps the run waiting."""
    world.checks = [check(status="in_progress", conclusion=None)]
    fail_reads(world, monkeypatch, lambda cmd: TLS if world.clock % 1800 < 400 and cmd[:3] == ["gh", "pr", "list"]
               else None)
    assert world.execute("--interval", "180", "--hours", "3") == 0
    assert len([r for r in reasons(world, "network") if not r.startswith("trying")]) >= 6
    assert reasons(world, "stop") == ["time limit"] and not reasons(world, "failure")


def test_a_network_failure_neither_counts_as_a_failure_nor_clears_the_count(world, monkeypatch):
    polls = []
    def fails(cmd):
        if cmd[:3] == ["gh", "issue", "list"] and (not polls or polls[-1][0] != world.clock):
            polls.append((world.clock, TLS if len(polls) in range(2, 2 + 5) else "HTTP 500: Internal Server Error"))
            return polls[-1][1]
    fail_reads(world, monkeypatch, fails)
    assert world.execute() == 1
    assert reasons(world, "stop") == ["three consecutive failures"]
    rows = [r[2] for r in world.rows() if r[2] in {"failure", "network"} and not r[3].startswith("trying")]
    assert rows == ["failure", "failure", "network", "failure"]


@pytest.mark.parametrize("error", ["HTTP 401: Bad credentials (https://api.github.com/graphql)",
                                   "gh: Resource not accessible by personal access token (HTTP 403)",
                                   "gh: Not Found (HTTP 404)"])
def test_a_refusal_by_github_still_stops_after_three_polls(world, monkeypatch, error):
    fail_reads(world, monkeypatch, lambda cmd: error if cmd[:3] == ["gh", "issue", "list"] else None)
    assert world.execute() == 1
    assert sum(c[:3] == ["gh", "issue", "list"] for c in world.calls) == 3 and world.clock == 2  # no waits in between
    assert reasons(world, "stop") == ["three consecutive failures"]
    assert len(reasons(world, "failure")) == 3 and not reasons(world, "network")


def test_a_label_that_the_network_failed_to_create_is_not_created_blindly_again(world, monkeypatch):
    """GitHub created the label, and only its answer got lost. The next poll lists the labels first."""
    lost = []
    def run(cmd, **kw):
        result = world.run(cmd, **kw)
        if cmd[:3] == ["gh", "label", "create"] and not lost:
            lost.append(cmd[3])
            raise subprocess.CalledProcessError(1, cmd, "", TLS)
        return result
    monkeypatch.setattr(subprocess, "run", run)
    assert world.execute() == 0
    assert sum(c[:4] == ["gh", "label", "create", lost[0]] for c in world.calls) == 1
    assert len(reasons(world, "network")) == 1 and not reasons(world, "failure")


def test_a_preview_without_a_network_reports_it_and_fails(world, monkeypatch, capsys):
    fail_reads(world, monkeypatch, lambda cmd: TLS if cmd[0] == "gh" else None)
    assert world.dry() == 1
    rows = [line.split("\t")[2] for line in capsys.readouterr().out.splitlines()]
    assert rows == ["network"] * (1 + len(autopilot_github.RETRY_DELAYS_S))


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
               c[:3] in (["git", "worktree", "list"], ["git", "remote", "get-url"])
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


def test_unapproved_items_stay_idle_with_spare_capacity(world):
    world.issues = [issue(1, tags=()), issue(2, tags=("needs-owner", "autopilot")), issue(3)]
    world.prs = [pr(20, 1), pr(21, 2), pr(22, 3, labels=labels("needs-owner"))]
    assert world.execute() == 0
    assert not world.prompts and not world.has("git", "fetch")
    assert not world.has("gh", "pr", "edit") and not world.has("gh", "issue", "edit")


def test_busy_paths_and_configured_capacity_span_ticks(world, capsys):
    world.prs = []
    world.issues = [issue(1, "src/changed.py"), issue(2, "docs/**"), issue(3, "other"),
                    issue(9, "src/**")]
    world.worktrees = "worktree /tmp/existing\nbranch refs/heads/9-task-9\n\n"
    assert world.dry("--max-workers", "2") == 0
    lines = capsys.readouterr().out.splitlines()
    assert [line.split("\t")[1] for line in lines if "\tlaunch\t" in line] == ["issue#2"]
    assert any("overlaps #9" in line for line in lines)


def lagging_launch(world, monkeypatch, then, *options, worktree=False):
    """Run three one-second ticks. Issue #1's launch opens PR #20, and GitHub's next PR listing omits it.
    Before that listing, the PR stays open, or the owner closes it, or it merges and closes the issue.
    worktree=True: git lists the launch's worktree, which it keeps, once the PR opened. Return each issue's log rows."""
    world.prs = []
    world.checks = [check(status="in_progress", conclusion=None, name=REQUIRED)]  # CI starts on the new PR
    world.staged = world.committed = b"workers/autopilot_fix.py\0"
    omitted, started, added = [], [], []

    def run(cmd, **kw):
        if cmd[:3] == ["git", "worktree", "add"]:
            added.append(cmd)
        if worktree and cmd[:3] == ["gh", "pr", "create"]:
            branch, path = added[0][-3:-1]
            world.worktrees += f"worktree {path}\nHEAD {HEAD}\nbranch refs/heads/{branch}\n\n"
        if world.has("gh", "pr", "create") and not omitted:
            if cmd[:3] == ["gh", "issue", "list"] and then != "open":
                world.prs[0]["state"] = then.upper()
                if then == "merged":
                    world.issues[0]["state"] = "CLOSED"
            elif cmd[:3] == ["gh", "pr", "list"]:
                omitted.append(cmd)
                world.calls.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, "[]", "")
        return world.run(cmd, **kw)

    def start(job, scratch):  # run the first launch, and only plan the later items
        started.append(job.item)
        return inline_job(job, scratch) if len(started) == 1 else SimpleNamespace(poll=lambda: 0)
    monkeypatch.setattr(subprocess, "run", run)  # three one-second ticks in 2.52 s:
    assert ap.main(["--repo", str(world.repo), "--interval", "1", "--hours", "0.0007", *options],
                   start_job=start) == 0
    assert omitted and started[0] == "issue#1"
    return {i["number"]: [r[2:4] for r in world.rows() if r[1] == f"issue#{i['number']}"] for i in world.issues}


@pytest.mark.parametrize("then", ["open", "closed", "merged"])
def test_new_pr_keeps_its_paths_until_github_lists_it(world, monkeypatch, then):
    """Autopilot run of 2026-12-17: GitHub's first listing after a launch can omit the PR that the launch opened."""
    world.issues = [issue(1, "workers/autopilot_fix.py"), issue(2, "workers/autopilot_fix.py")]
    rows = lagging_launch(world, monkeypatch, then)
    first, second = rows[1], rows[2]
    assert [r[0] for r in first[:2]] == ["launch", "opened"] and first[1][1].endswith(f"{URL}/pull/20")
    launch = ["launch", "open, approved and unblocked"]
    overlap = ["skip", "allowed path workers/autopilot_fix.py overlaps #1's workers/autopilot_fix.py"]
    if then == "open":  # no second worker for the issue, and the listed PR keeps the paths while CI runs
        assert first[2:] == [["wait", "PR #20 is open; GitHub does not list it as closing this issue yet"],
                             ["skip", "open closing PR"]]
        assert second == [overlap] * 3
    elif then == "closed":  # the owner closed the PR without merging it: the issue can launch again
        assert first[2:] == [launch] * 2
        assert second == [overlap] * 3
    else:
        assert first[2:] == []
        assert second == [overlap, launch, launch]
    assert world.has("gh", "pr", "view", "20") == (then != "merged")  # a closed issue needs no PR lookup


def test_pr_that_github_has_not_listed_takes_no_worker_slot(world, monkeypatch):
    """Review of PR #102: with one worker, a launch's PR missing from the listing held back unrelated work. The launch
    keeps its worktree, which takes no worker slot either (Codex review of PR #102, round 3)."""
    world.issues = [issue(1, "workers/autopilot_fix.py"), issue(3, "docs/**")]
    rows = lagging_launch(world, monkeypatch, "open", "--max-workers", "1", worktree=True)
    assert "branch refs/heads/1-task-1\n" in world.worktrees
    assert rows[1][2][0] == "wait"
    assert rows[3][:2] == [["wait", "worker active or at capacity"], ["launch", "open, approved and unblocked"]]


@pytest.mark.parametrize("paused", [False, True])
def test_open_pr_keeps_its_issue_paths_from_launches(world, capsys, paused):
    """Autopilot run of 2026-12-17: #75 and #80 launched over #61's paths while PR #97 waited for its checks."""
    world.issues = [issue(61, "workers/run_workers.py workers/autopilot_fix.py"),
                    issue(75, "workers/run_workers.py"), issue(80, "workers/autopilot_fix.py"), issue(81, "docs/**")]
    world.prs = [pr(97, 61, labels=labels("needs-owner") if paused else [])]
    world.checks = [check(status="in_progress", conclusion=None)]
    assert world.dry("--max-workers", "1") == 0
    rows = [line.split("\t")[1:4] for line in capsys.readouterr().out.splitlines()]
    assert ["pr#97", "skip" if paused else "wait"] == [r[:2] for r in rows if r[0] == "pr#97"][0]
    assert ["issue#75", "skip", "allowed path workers/run_workers.py overlaps #61's workers/run_workers.py"] in rows
    assert ["issue#80", "skip", "allowed path workers/autopilot_fix.py overlaps #61's workers/autopilot_fix.py"] in rows
    assert ["issue#81", "launch", "open, approved and unblocked"] in rows  # the PR takes no worker slot


CHECKS_PENDING = "waiting for completed head checks and a successful check run"
SECOND = ["pr#108", "wait",
          "PR #107 goes first: allowed path workers/run_workers.py overlaps #76's workers/run_workers.py"]
SAME_ISSUE = ["pr#111", "wait",
              "PR #107 goes first: allowed path workers/run_workers.py overlaps #76's workers/run_workers.py"]
REVIEW = ["pr#108", "review", "head checks passed"]
LAUNCH_OVERLAP = ["issue#110", "skip",
                  "allowed path workers/test_run_workers.py overlaps #76's workers/test_run_workers.py"]


@pytest.mark.parametrize("waiting", [20, 22])
def test_pr_that_waits_for_its_checks_keeps_no_overlapping_pr_from_its_step(world, capsys, waiting):
    """Review of PR #102 kept an update from the paths of another PR that waited for its checks. Since #109 only a
    PR whose step runs or starts keeps an overlapping PR waiting, whatever the order of their numbers."""
    world.issues = [issue(1, "src/**"), issue(2, "src/file.py"), issue(3, "docs/**")]
    updating = 42 - waiting
    world.prs = [pr(waiting, 1), pr(updating, 2, mergeStateStatus="BEHIND"), pr(21, 3, mergeStateStatus="BEHIND")]
    world.checks = [check(status="in_progress", conclusion=None)]
    assert world.dry() == 0
    rows = [line.split("\t")[1:4] for line in capsys.readouterr().out.splitlines()]
    assert [f"pr#{waiting}", "wait", f"{CHECKS_PENDING}, merge state CLEAN"] in rows
    assert [f"pr#{updating}", "update", "behind or conflicting with main"] in rows
    assert ["pr#21", "update", "behind or conflicting with main"] in rows  # its own issue's paths never block it


def overlapping_prs(world, **state):
    """PR #107 and PR #108 of 2026-12-17 close #76 and #89, which both name workers/run_workers.py.
    GitHub lists the newer PR first. Issue #110 asks for a launch on a file that only #76 also names."""
    world.issues = [issue(76, "workers/run_workers.py workers/test_run_workers.py"),
                    issue(89, "workers/run_workers.py"), issue(110, "workers/test_run_workers.py")]
    world.prs = [pr(108, 89, headRefName="89-task-89", **state), pr(107, 76, headRefName="76-task-76", **state)]


def dry_rows(world, capsys, *options):
    assert world.dry(*options) == 0
    return [line.split("\t")[1:4] for line in capsys.readouterr().out.splitlines()]


@pytest.mark.parametrize("workers", ["1", "3"])
@pytest.mark.parametrize(("step", "reason"), [("update", "behind or conflicting with main"),
                                              ("fix", "failed checks on head"), ("review", "head checks passed")])
def test_overlapping_open_prs_take_steps_in_order_of_their_numbers(world, capsys, step, reason, workers):
    """Dry run of 2026-12-17: pr#107 and pr#108 each skipped for the other's paths, so neither PR could move."""
    overlapping_prs(world, **{"mergeStateStatus": "BEHIND"} if step == "update" else {})
    if step == "fix":
        world.checks = [check(conclusion="failure")]
    rows = dry_rows(world, capsys, "--max-workers", workers)
    assert [r for r in rows if r[0].startswith("pr#")] == [["pr#107", step, reason], SECOND]
    # An open PR still keeps its paths from launches (#99).
    assert LAUNCH_OVERLAP in rows or (workers == "1" and ["issue#110", "wait", "worker active or at capacity"] in rows)


@pytest.mark.parametrize("state", ["checks", "draft"])
def test_pr_that_cannot_take_a_step_keeps_no_pr_waiting(world, capsys, state):
    """Review of PR #114: draft PR #107 with green checks kept ready PR #108 waiting until the owner marked #107
    ready. PR #107 still keeps its paths from launches."""
    overlapping_prs(world)
    if state == "checks":  # its own head's checks still run
        world.prs[1]["headRefOid"] = SECOND_COMMIT
        world.checks = [check(), check(head=SECOND_COMMIT, status="in_progress", conclusion=None)]
        waits = f"{CHECKS_PENDING}, merge state CLEAN"
    else:
        world.prs[1]["isDraft"] = True
        waits = "head checks passed, merge state CLEAN"
    rows = dry_rows(world, capsys)
    assert [r for r in rows if r[0].startswith("pr#")] == [["pr#107", "wait", waits], REVIEW]
    assert LAUNCH_OVERLAP in rows


def two_ticks(world, start, *options):
    assert ap.main(["--repo", str(world.repo), "--interval", "1", "--hours", "0.0004", *options],
                   start_job=start) == 0


def still_running():
    """An item process that the second tick finds still running, and that has ended when the run stops."""
    polls = iter([None])
    return SimpleNamespace(poll=lambda: next(polls, 0))


def test_kept_approval_that_waits_for_a_skipped_check_keeps_no_pr_waiting(world):
    """Review of PR #114. Two ticks. PR #107's review approves it in the first one. GitHub skipped its required check,
    so it waits for the owner's rerun from the second tick on, and PR #108 takes its step."""
    overlapping_prs(world)
    world.checks = [check(), check(name=REQUIRED, conclusion="skipped")]
    started = []

    def start(job, scratch):
        started.append(job.item)
        if job.item == "pr#107":  # what the review step reports to the queue
            (scratch / "approval").write_text(HEAD)
            (scratch / "rereview").write_text("0")
        return SimpleNamespace(poll=lambda: 0)
    two_ticks(world, start)
    assert started == ["pr#107", "pr#108"]
    rows = [r[1:4] for r in world.rows() if r[1].startswith("pr#") and r[2] != "started"]
    assert rows == [["pr#107", "review", "head checks passed"], SECOND,
                    ["pr#107", "wait", f"kept approval of {HEAD}; {REQUIRED} finished with skipped, merge state CLEAN"],
                    REVIEW]


def test_rereview_marker_cut_short_during_a_branch_update_keeps_the_required_check_guard(world):
    """Codex review of PR #103, round 3. Three ticks. In the first one, the merge step finds that PR #20's approval
    does not cover the head, and drops it: the next review waits for the required check. Main moves. In the second
    tick the branch update's item ends while it writes its rereview marker, which it leaves empty. GitHub skipped the
    required check on the update."""
    pull = world.prs[0]
    started = []

    def start(job, scratch):
        started.append(job.action)
        if job.action == "review":  # what the merge step reports when it drops the approval
            (scratch / "rereview").write_text("1")
            pull["mergeStateStatus"] = "BEHIND"
            return SimpleNamespace(poll=lambda: 0)
        world.advance_head(COMMIT)  # GitHub's update of the branch
        pull["mergeStateStatus"] = "CLEAN"
        world.checks = [check(head=COMMIT), check(head=COMMIT, name=REQUIRED, conclusion="skipped")]
        (scratch / "rereview").write_text("")  # the write stops before its "1"
        return SimpleNamespace(poll=lambda: -signal.SIGKILL)
    assert ap.main(["--repo", str(world.repo), "--interval", "1", "--hours", "0.0007"], start_job=start) == 0
    assert started == ["review", "update"]
    assert [r[2:4] for r in world.rows() if r[1] == "pr#20"][-1] == [
        "wait", f"approval does not cover the head; {REQUIRED} finished with skipped, merge state CLEAN"]


def test_later_pr_names_the_pr_whose_step_still_runs(world):
    """Two ticks. PR #107's review starts in the first one and still runs in the second. Review of PR #114: PR #111,
    which also closes #76, waited without a log row in the second tick."""
    overlapping_prs(world)
    world.prs.append(pr(111, 76))
    started = []

    def start(job, scratch):
        started.append(job.item)
        return still_running()
    two_ticks(world, start)
    assert started == ["pr#107"]
    assert [r[1:4] for r in world.rows() if r[1] in {"pr#108", "pr#111"}] == [SECOND, SAME_ISSUE] * 2


def test_running_step_goes_first_whatever_its_pr_number(world):
    """Two ticks. Draft PR #107 waits in the first one, so PR #108's review starts. The owner marks #107 ready
    before the second tick, while that review still runs."""
    overlapping_prs(world)
    world.prs[1]["isDraft"] = True
    started = []

    def start(job, scratch):
        started.append(job.item)
        world.prs[1]["isDraft"] = False
        return still_running()
    two_ticks(world, start)
    assert started == ["pr#108"]
    assert [r[1:4] for r in world.rows() if r[1] == "pr#107"] == [
        ["pr#107", "wait", "head checks passed, merge state CLEAN"],
        ["pr#107", "wait",
         "PR #108 goes first: allowed path workers/run_workers.py overlaps #89's workers/run_workers.py"]]


@pytest.mark.parametrize(("scope", "closed", "reserved"), [
    ("src/** docs/**", False, "docs/**"), ("/src/**", False, "**"), ("src/** docs/**", True, "docs/**"),
    (None, True, "**")], ids=["widened", "unreadable", "closed", "closed-unseen"])
def test_pr_step_that_runs_keeps_its_issues_current_paths_from_launches_and_pr_steps(world, monkeypatch, scope, closed,
                                                                                    reserved):
    """Codex review of PR #102, round 3, and of PR #119. Two ticks. PR #20's review starts in the first one and still
    runs in the second. Meanwhile the owner edits #1's Allowed paths, approves #2 for a launch on a path that only the
    edit names, and #3's PR #21 opens on another such path. The open PR can change the paths of either scope, and a
    scope that cannot be read reserves every path. Codex review of PR #119, round 2: the owner also closes #1, which
    the listing of open issues then omits. GitHub shows its body on its own, and every path stays reserved while it
    cannot."""
    started = []

    def start(job, scratch):
        started.append(job.item)
        if job.item != "pr#20":
            return SimpleNamespace(poll=lambda: 0)
        if scope:
            world.issues[0]["body"] = issue(1, scope)["body"]
        if closed:
            world.issues[0]["state"] = "CLOSED"
        world.issues += [issue(2, "docs/guide.md"), issue(3, "docs/api.md")]
        world.prs.append(pr(21, 3))
        return still_running()

    def run(cmd, **kw):
        if scope is None and cmd[:4] == ["gh", "issue", "view", "1"]:
            world.calls.append(cmd)
            raise subprocess.CalledProcessError(1, cmd, "", "HTTP 502: Bad Gateway")
        return world.run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    two_ticks(world, start)
    assert started == ["pr#20"]
    assert [r[1:4] for r in world.rows() if r[1] in {"pr#21", "issue#2"}] == [
        ["pr#21", "wait", f"PR #20 goes first: allowed path docs/api.md overlaps #1's {reserved}"],
        ["issue#2", "skip", f"allowed path docs/guide.md overlaps #1's {reserved}"]]
    assert world.has("gh", "issue", "view", "1") == closed  # an issue that the listing shows needs no view


@pytest.mark.parametrize("workers", ["1", "3"])
def test_running_owner_handoff_keeps_no_pr_from_its_step(world, workers):
    """Review of PR #114. Two ticks. PR #107's handoff to the owner starts in the first one, while PR #108 is a draft,
    and still runs when the owner marks #108 ready. The handoff changes no paths, so #108's review starts in the
    second tick if a worker is free. The handoff keeps its worker slot, and its issue's paths from launches."""
    overlapping_prs(world)
    world.prs[1]["labels"] = labels("needs-owner", "autopilot-fix-2")
    world.prs[0]["isDraft"] = True
    started = []

    def start(job, scratch):
        started.append(job.item)
        world.prs[0]["isDraft"] = False
        return still_running() if job.item == "pr#107" else SimpleNamespace(poll=lambda: 0)
    two_ticks(world, start, "--max-workers", workers)
    rows = [r[1:4] for r in world.rows() if r[2] != "started"]
    draft = ["pr#108", "wait", "head checks passed, merge state CLEAN"]
    if workers == "3":
        assert started == ["pr#107", "pr#108"]
        assert [r for r in rows if r[0] == "pr#108"] == [draft, REVIEW]
        assert [r for r in rows if r[0] == "issue#110"] == [LAUNCH_OVERLAP] * 2
    else:
        assert started == ["pr#107"]
        assert [r for r in rows if r[0] == "pr#108"] == [draft, ["pr#108", "wait", "worker active or at capacity"]]


@pytest.mark.parametrize("workers", ["1", "3"])
def test_owner_handoff_takes_a_slot_only_after_the_pr_steps(world, capsys, workers):
    """Review of PR #114: with one worker, PR #107's handoff, which adds its issue's missing needs-owner label, took
    the slot that PR #108's review needed."""
    overlapping_prs(world)
    world.prs[1]["labels"] = labels("needs-owner", "autopilot-fix-2")
    rows = dry_rows(world, capsys, "--max-workers", workers)
    handoff = ["needs-owner", "two fix rounds used"] if workers == "3" else ["wait", "worker active or at capacity"]
    assert [r for r in rows if r[0].startswith("pr#")] == [REVIEW, ["pr#107", *handoff]]


def test_second_pr_that_closes_the_same_issue_names_the_first(world, capsys):
    """Review of PR #114: PR #111, which also closes #76, got a generic capacity wait."""
    overlapping_prs(world)
    world.prs.append(pr(111, 76))
    rows = dry_rows(world, capsys)
    assert [r for r in rows if r[0].startswith("pr#")] == [["pr#107", "review", "head checks passed"], SECOND,
                                                           SAME_ISSUE]


def git(world, *args):
    return REAL_RUN(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=world.repo, check=True,
                    capture_output=True, text=True).stdout


def launch_worktree(world, pushed, head=HEAD):
    """The worktree of #76's launch, which opened PR #107 from its branch, at the head that it published. pushed=True:
    the worker ended, and the launch pushed the branch with git push -u, which records the branch it pushed to.
    pushed=False: a worker that autopilot did not start runs in it."""
    world.worktrees = f"worktree /tmp/project-wt/76-task-76\nHEAD {head}\nbranch refs/heads/76-task-76\n\n"
    if pushed:
        git(world, "config", "branch.76-task-76.remote", "origin")
        git(world, "config", "branch.76-task-76.merge", "refs/heads/76-task-76")


def launch_branch(world, pushed, committed=False):
    """Add the worktree of #76's launch from main's tip with git worktree add -b, as run_workers.py does, and return its
    path. pushed=True: git config records a git push -u of the branch. committed=True: the worker ended, and the launch
    committed the changes it left. Else that record is left from an earlier launch's branch of the same name, from an
    older main, which cleanup deleted."""
    wt = world.repo.parent / "project-wt/76-task-76"
    git(world, "commit", "-q", "--allow-empty", "-m", "main")
    if pushed and not committed:
        git(world, "branch", "76-task-76")
        git(world, "update-ref", "-d", "refs/heads/76-task-76")  # as cleanup_worktrees.py deletes it
        git(world, "commit", "-q", "--allow-empty", "-m", "main moves")
    git(world, "worktree", "add", "-q", "-b", "76-task-76", str(wt))
    if committed:
        git(world, "-C", str(wt), "commit", "-q", "--allow-empty", "-m", "Task 76")
    launch_worktree(world, pushed)
    world.worktrees = git(world, "worktree", "list", "--porcelain")
    return wt


UNLINKED = ["issue#76", "wait", "PR #107 is open; GitHub does not list it as closing this issue yet"]
LEFT = ["issue#76", "skip", "finished launch left a worktree"]


@pytest.mark.parametrize("first", ["unlinked", "unlisted", "not-opened", "unlabeled"])
def test_pushed_launch_keeps_its_paths_until_github_shows_its_pr_closed(world, capsys, monkeypatch, first):
    """Review of PR #114: after a restart, autopilot launched #110 over the paths of #76, whose launch had pushed its
    branch and opened PR #107, which GitHub did not list as closing #76 yet. A launch outside autopilot leaves the
    same state, also for an issue without the autopilot label. The worktree of the launch takes no worker slot, so
    with two workers PR #108 reviews and #110 still finds a free one."""
    overlapping_prs(world)
    launch_worktree(world, pushed=True)
    world.prs[1]["closingIssuesReferences"] = []
    if first == "unlisted":  # GitHub's list of open PRs omits it, and the lookup of its branch finds it
        def run(cmd, **kw):
            result = world.run(cmd, **kw)
            if cmd[:3] == ["gh", "pr", "list"] and "--head" not in cmd:
                result.stdout = json.dumps([p for p in json.loads(result.stdout) if p["number"] != 107])
            return result
        monkeypatch.setattr(subprocess, "run", run)
    elif first == "not-opened":  # GitHub shows no PR from the pushed branch yet
        del world.prs[1]
    elif first == "unlabeled":
        world.issues[0]["labels"] = []
    rows = dry_rows(world, capsys, "--max-workers", "2")
    assert [r for r in rows if r[0].startswith("pr#")] == [REVIEW]
    assert LAUNCH_OVERLAP in rows
    issue_rows = {"unlinked": [UNLINKED], "unlisted": [UNLINKED], "not-opened": [LEFT], "unlabeled": []}
    assert [r for r in rows if r[0] == "issue#76"] == issue_rows[first]
    lookup = world.has("gh", "pr", "list", "--repo", REPO, "--head", "76-task-76", "--state", "all")
    assert lookup == (first in {"unlisted", "not-opened"})  # a listed PR needs no lookup


def test_branch_pushed_outside_the_fetch_refspec_holds_nothing_after_its_pr_closed(world, capsys, tmp_path):
    """Review of PR #114: in a clone that fetches only main, git reports no upstream for the branch that git push -u
    published. After PR #107 closed, the worktree of #76's launch kept a worker slot and its paths, so PR #108
    skipped for them."""
    overlapping_prs(world)
    world.prs[1]["state"] = "CLOSED"
    launch_worktree(world, pushed=False)
    remote = tmp_path / "remote.git"
    REAL_RUN(["git", "init", "-q", "--bare", str(remote)], check=True)
    git(world, "config", "remote.origin.fetch", "+refs/heads/main:refs/remotes/origin/main")
    git(world, "config", "remote.origin.pushurl", str(remote))
    git(world, "commit", "-q", "--allow-empty", "-m", "Task 76")
    git(world, "branch", "76-task-76")
    git(world, "push", "-q", "-u", "origin", "76-task-76")
    assert git(world, "for-each-ref", "--format=%(upstream)", "refs/heads/76-task-76") == "\n"
    rows = dry_rows(world, capsys)
    assert [r for r in rows if r[0].startswith("pr#")] == [REVIEW]
    assert ["issue#110", "launch", "open, approved and unblocked"] in rows and LEFT in rows


@pytest.mark.parametrize("first", ["merged", "closed", "pr-paused", "issue-paused", "escalated", "fork",
                                   "multiple-issues"])
def test_next_pr_moves_when_the_first_merges_closes_or_waits_for_the_owner(world, capsys, first):
    """A PR that cannot move until the owner acts keeps no other PR waiting. It still keeps its paths from launches.
    Review of PR #114: after PR #107 closed, the worktree of the launch that opened it kept PR #108 skipping."""
    overlapping_prs(world)
    launch_worktree(world, pushed=True)
    first_pr, first_issue = world.prs[1], world.issues[0]
    if first == "merged":
        first_pr["state"], first_issue["state"] = "MERGED", "CLOSED"
    elif first == "closed":
        first_pr["state"] = "CLOSED"
    elif first == "pr-paused":
        first_pr["labels"] = labels("needs-owner")
    elif first == "issue-paused":
        first_issue["labels"] = labels("autopilot", "needs-owner")
    elif first == "escalated":
        first_pr["labels"] = labels("autopilot-invalid-review-2")
    elif first == "fork":
        first_pr.update(isCrossRepository=True, mergeStateStatus="BEHIND")
    else:
        first_pr["closingIssuesReferences"].append({"number": 90, "url": f"{URL}/issues/90"})
    rows = dry_rows(world, capsys)
    assert REVIEW in rows
    if first in {"merged", "closed"}:  # #110 overlaps no open PR's paths
        assert ["issue#110", "launch", "open, approved and unblocked"] in rows
    else:
        assert LAUNCH_OVERLAP in rows
    if first == "closed":  # a new launch would fail on the branch that the worktree keeps
        assert ["issue#76", "skip", "finished launch left a worktree"] in rows


@pytest.mark.parametrize(("local", "ancestor", "compared", "released"), [
    (SECOND_COMMIT, 1, None, False),
    (COMMIT, 0, None, True),
    (COMMIT, 128, "ahead", True),
    (SECOND_COMMIT, 128, None, False),
], ids=["reused", "fixed", "fixed-elsewhere", "unpublished"])
def test_closed_pr_releases_a_pushed_launch_only_if_it_published_the_worktrees_head(world, capsys, monkeypatch,
                                                                                    local, ancestor, compared,
                                                                                    released):
    """Codex review of PR #114, round 3: a new launch of #76 reused the branch name of closed PR #107 and pushed its
    branch. GitHub showed no PR from the new launch yet, and the closed PR released #76's paths. As
    cleanup_worktrees.py checks, a closed PR from the branch releases them only if its head contains the worktree's
    HEAD: autopilot's fix rounds can advance it past the launch's commit, also outside this clone, where GitHub's
    comparison tells. GitHub cannot compare a commit that it lacks, such as one from a launch that failed to push."""
    overlapping_prs(world)
    world.prs[1]["state"] = "CLOSED"
    launch_worktree(world, pushed=True, head=local)

    def run(cmd, **kw):
        if cmd[:4] == ["git", "merge-base", "--is-ancestor", local]:
            assert cmd[4:] == [HEAD] and Path(kw["cwd"]) == world.repo.resolve()
            world.calls.append(cmd)
            return subprocess.CompletedProcess(cmd, ancestor, "", "" if ancestor < 2 else "fatal: bad object")
        if cmd[:3] == ["gh", "api", f"repos/{REPO}/compare/{local}...{HEAD}"]:
            assert cmd[3:] == ["--jq", ".status"]
            world.calls.append(cmd)
            if compared is None:
                raise subprocess.CalledProcessError(1, cmd, "", "HTTP 404: No commit found for SHA")
            return subprocess.CompletedProcess(cmd, 0, compared + "\n", "")
        return world.run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    rows = dry_rows(world, capsys)
    assert REVIEW in rows and LEFT in rows  # the worktree takes no worker slot
    assert (["issue#110", "launch", "open, approved and unblocked"] in rows) == released
    assert (LAUNCH_OVERLAP in rows) != released
    assert world.has("gh", "api", f"repos/{REPO}/compare/{local}...{HEAD}") == (ancestor == 128)


def launch_claim(stack, world, bodies, opened=None):
    """Claim issues, {issue: the body its worker starts from}, as a launch of run_workers.py does, which keeps its claim
    locked until its last worker ends. Hold the new PRs in opened, {PR: issue}, as the launch does once a worker's PR
    opens."""
    folder = world.repo.parent / "project-wt/logs/launches"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "lock").touch()
    claim = folder / "claim-running.json"
    claim.write_text(json.dumps({"pid": 4242, "issues": {str(n): body for n, body in bodies.items()}}))
    fcntl.flock(stack.enter_context(claim.open()), fcntl.LOCK_EX)
    for number, n in (opened or {}).items():
        (folder / f"opened-{number}.json").write_text(json.dumps({"issue": n, "body": bodies[n]}))


@pytest.mark.parametrize(("pushed", "evidence"), [(False, None), (False, "claim"), (True, "claim"), (True, "process")],
                         ids=["unpushed", "unpushed-claimed", "claimed", "running"])
def test_worktree_whose_worker_runs_keeps_its_slot_and_paths_after_the_pr_closed(world, capsys, pushed, evidence):
    """Codex review of PR #114, round 3: cleanup deleted the branch of #76's launch, whose PR #107 closed, and kept the
    record of its git push -u. A new launch of #76 that runs on a branch of the same name lost its worker slot and
    paths. A launch in progress claims #76, or ps shows its worker process. Codex review of PR #119: the owner then
    narrowed #76's Allowed paths, and #110 launched on a path that the claimed worker started from."""
    overlapping_prs(world)
    world.prs[1]["state"] = "CLOSED"
    wt = launch_branch(world, pushed)
    with ExitStack() as stack:
        if evidence == "claim":
            launch_claim(stack, world, {76: world.issues[0]["body"]})
            world.issues[0]["body"] = issue(76, "workers/run_workers.py")["body"]
        elif evidence == "process":
            world.processes = f"/opt/bin/codex exec --json -C {wt} -o {wt.parent}/logs/76.result.md -\n"
        rows = dry_rows(world, capsys)
    assert not world.has("gh", "pr", "list", "--repo", REPO, "--head", "76-task-76")
    assert ["pr#108", "skip", "allowed path workers/run_workers.py overlaps #76's workers/run_workers.py"] in rows
    assert ["issue#76", "wait", "worker already running"] in rows
    assert LAUNCH_OVERLAP in rows


def test_published_member_of_a_live_launch_keeps_its_paths_and_no_worker_slot(world, capsys):
    """Codex review of PR #119: run_workers.py keeps one claim for all its issues until its last worker ends. #76's
    worker published PR #107, which GitHub shows nowhere yet, while #90's worker still ran. With two workers, #76
    kept a worker slot, so unrelated #81 waited at capacity."""
    world.issues = [issue(76, "workers/run_workers.py"), issue(77, "workers/run_workers.py"), issue(81, "docs/**"),
                    issue(90, "workers/autopilot.py")]
    world.prs = []
    launch_worktree(world, pushed=True)
    world.worktrees += f"worktree /tmp/project-wt/90-task-90\nHEAD {HEAD}\nbranch refs/heads/90-task-90\n\n"
    with ExitStack() as stack:
        launch_claim(stack, world, {76: world.issues[0]["body"], 90: world.issues[3]["body"]}, opened={107: 76})
        rows = dry_rows(world, capsys, "--max-workers", "2")
    assert [r for r in rows if r[0].startswith("issue#")] == [
        LEFT, ["issue#77", "skip", "allowed path workers/run_workers.py overlaps #76's workers/run_workers.py"],
        ["issue#81", "launch", "open, approved and unblocked"], ["issue#90", "wait", "worker already running"]]


def test_finished_member_of_a_live_launch_keeps_no_worker_slot_after_its_pr_closed(world, capsys):
    """Codex review of PR #119, round 2: run_workers.py keeps one claim for all its issues until its last worker ends,
    and a check of another launch drops the hold of a new PR once GitHub shows it closed. #76's worker ended, and its
    launch committed and published the change as PR #107, which the owner closed, while #90's worker still ran. #76
    took a worker slot again, so with two workers PR #108's review waited at capacity. The launch's commit on #76's
    branch shows that its worker ended."""
    overlapping_prs(world)
    world.issues.append(issue(90, "workers/autopilot.py"))
    wt = launch_branch(world, pushed=True, committed=True)
    world.prs[1].update(state="CLOSED", headRefOid=git(world, "-C", str(wt), "rev-parse", "HEAD").strip())
    world.worktrees += f"worktree {wt.parent}/90-task-90\nHEAD {HEAD}\nbranch refs/heads/90-task-90\n\n"
    with ExitStack() as stack:
        launch_claim(stack, world, {76: world.issues[0]["body"], 90: world.issues[3]["body"]})
        rows = dry_rows(world, capsys, "--max-workers", "2")
    assert [r for r in rows if r[0].startswith("pr#")] == [REVIEW]
    assert LEFT in rows and ["issue#90", "wait", "worker already running"] in rows


def test_check_of_worker_processes_runs_no_command_past_the_run_deadline(world, capsys, monkeypatch):
    """Codex review of PR #119, round 2: the check of a worker process in #76's worktree read the worktree's origin with
    a git command that the run's deadline did not bound, so a git that blocked kept the poll past --hours. git lists
    this repository's worktrees already."""
    overlapping_prs(world)
    world.prs[1]["state"] = "CLOSED"
    wt = launch_branch(world, pushed=True)
    world.processes = f"/opt/bin/codex exec --json -C {wt} -o {wt.parent}/logs/76.result.md -\n"

    def run(cmd, **kw):
        assert "timeout" in kw or autopilot_github.DEADLINE.get() == float("inf"), f"{cmd} outlasts the deadline"
        return world.run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    rows = dry_rows(world, capsys)
    assert ["issue#76", "wait", "worker already running"] in rows and world.has("ps")


def test_poll_that_reads_the_launch_claims_never_waits_for_the_launch_lock(world, monkeypatch):
    """Codex review of PR #119: another launch holds the launch lock while it reads GitHub, and a poll that read the
    claims under it waited past the run's deadline. Two ticks. The launch holds the lock in the first one, which
    starts nothing. It releases the lock before the second."""
    overlapping_prs(world)
    world.prs[1]["state"] = "CLOSED"
    launch_worktree(world, pushed=True)
    folder = world.repo.parent / "project-wt/logs/launches"
    folder.mkdir(parents=True)
    started = []

    def start(job, scratch):
        started.append(job.item)
        return SimpleNamespace(poll=lambda: 0)
    with ExitStack() as stack:
        lock = stack.enter_context((folder / "lock").open("w"))
        fcntl.flock(lock, fcntl.LOCK_EX)
        release = threading.Timer(5, fcntl.flock, (lock, fcntl.LOCK_UN))  # a poll that waits ends, and fails
        release.start()
        stack.callback(release.cancel)
        sleep = ap.sleep
        monkeypatch.setattr(ap, "sleep", lambda s: (fcntl.flock(lock, fcntl.LOCK_UN), sleep(s)))
        two_ticks(world, start)
    assert started == ["pr#108", "issue#110"]
    rows = [r[1:4] for r in world.rows() if r[2] not in {"create-label", "stop"}]
    assert rows[0] == ["queue", "wait", "another launch in this repository holds the launch lock to check its issues; "
                                        "nothing starts until the next poll"]
    assert [r[0] for r in rows[1:]] == ["pr#108", "issue#76", "issue#89", "issue#110"]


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
