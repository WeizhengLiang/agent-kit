"""Launch an issue worker, go on after one that stopped, and run fix rounds on its PR within the two-round budget."""
import os
import subprocess
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory

from autopilot_github import DEADLINE, Stale, blockers, gh, remaining, run, tags
from issue_check import running_issues
from new_hub import FIX_LABELS, LIST_LIMIT
import run_workers as launcher


@dataclass
class FixSteps:
    deadline: float = field(default_factory=DEADLINE.get, kw_only=True)  # an item's process gets it with its job
    folder: str = field(default="", kw_only=True)  # the launch worktree that a stopped worker left
    branch: str = field(default="", kw_only=True)
    finished: bool = field(default=False, kw_only=True)  # the launcher committed the worker's changes there

    @property
    def pstack(self):
        """Whether the owner chose pstack for the issue. Its worker and fix rounds then start in poteto-mode."""
        return "pstack" in tags(self.issue)

    def require_unblocked(self):
        for dep in blockers(self.issue["body"]):
            if gh(self.repo, "issue", "view", dep, "--repo", self.remote, "--json", "state")["state"] != "CLOSED":
                raise Stale(f"blocked by {dep}")

    def left(self, folder, branch):
        """What to do with the launch worktree that a stopped worker left on branch, and why. This only reads."""
        self.folder, self.branch, n = folder, branch, self.issue["number"]
        prs = gh(self.repo, "pr", "list", "--repo", self.remote, "--head", branch, "--state", "all", "--limit",
                 LIST_LIMIT, "--json", "state,url,isCrossRepository")
        if own := sorted((pr for pr in prs if not pr["isCrossRepository"]), key=lambda pr: pr["state"] != "OPEN"):
            reason = f"{folder} belongs to {own[0]['url']}, which is {own[0]['state'].lower()}"
            return ("skip", reason) if own[0]["state"] != "OPEN" else (  # GitHub can list a PR before its link
                "wait", f"{reason}. GitHub must link it to the issue first, by 'Closes #{n}' in its text")
        commits = run(["git", "rev-list", "--no-commit-header", "--format=%s",
                       f"refs/remotes/origin/main..refs/heads/{branch}"], cwd=self.repo).stdout.splitlines()
        self.finished = len(commits) == 1 and commits[0].endswith(f" (#{n})")
        if self.finished:
            return "launch", f"open the PR of the commit that a stopped launch left in {folder}, without a worker"
        if commits or any(Path(folder).parent.glob(f"logs/{n}.stopped-*.patch")):
            return "needs-owner", f"{folder} stays: {'it has unknown commits' if commits else 'a worker stopped again'}"
        return "launch", f"save the changes that a stopped worker left in {folder}, remove it and launch again"

    def resume(self, guarded):
        """Open the PR of the left commit and return the launcher's report, or save the left changes and remove them.
        Git runs no hook meanwhile: its settings can name one in the worktree, where the stopped worker wrote."""
        from review_eval import hook_names, hooks_off  # which imports this module
        n, wt = self.issue["number"], Path(self.folder)
        action, reason = self.left(self.folder, self.branch)  # again: until the claim, its launcher could go on
        if action != "launch" or n in running_issues(self.remote):  # an engine can outlive its launcher
            raise Stale("worker already running" if action == "launch" else reason)
        try:
            off = hooks_off(hook_names(wt) | hook_names(self.repo))[2::2]  # the settings of its -c options
            first = int(os.getenv("GIT_CONFIG_COUNT") or 0)  # after the owner's own
            env = os.environ | {"GIT_CONFIG_COUNT": str(first + len(off))}  # run() knows a push only without git -c
            for i, setting in enumerate(off, first):
                env[f"GIT_CONFIG_KEY_{i}"], _, env[f"GIT_CONFIG_VALUE_{i}"] = setting.partition("=")
            if self.finished:
                text = run(["git", "rev-list", "-1", "--no-commit-header", "--format=%b", self.branch], cwd=wt).stdout
                mode = text.removeprefix("Worker: ").partition(".")[0]  # as work() wrote it
                return launcher.publish(n, self.issue, wt, self.branch, mode, partial(guarded, env=env), self.deadline)
            part = wt.parent / f"logs/{n}.stopped-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}"
            with TemporaryDirectory() as tmp:  # an index of its own, so a failed save leaves the worker's as it was
                saving = {"cwd": wt, "env": env | {"GIT_INDEX_FILE": f"{tmp}/index"}, "timeout": 600}
                staged = run(["git", "write-tree"], cwd=wt, env=env).stdout.strip()  # fails for an unresolved merge
                run(["git", "read-tree", "HEAD"], **saving)
                run(["git", "add", "-A", "-f"], **saving)  # -f: also the new files that .gitignore names
                tree = run(["git", "write-tree"], **saving).stdout.strip()
                diff = ["git", "diff-tree", "--binary", "--no-ext-diff", "HEAD"]
                # The index can hold what the folder lacks. git apply reads those lines as a comment.
                only = run([*diff, "--line-prefix=# ", staged], text=False, **saving).stdout * (staged != tree)
                part.write_bytes(only + run([*diff, tree], text=False, **saving).stdout)
                patch = part.rename(f"{part}.patch")  # only a whole patch gets this name
                run(["git", "commit", "-q", "--no-verify", "--allow-empty", "-m", "Stopped worker's changes"], **saving)
            run(["git", "read-tree", "HEAD"], cwd=wt, env=env)
            # Git refuses if the folder holds more than the commit.
            run(["git", "worktree", "remove", self.folder], cwd=self.repo, env=env, timeout=600)
            run(["git", "branch", "-q", "-D", self.branch], cwd=self.repo, env=env)
        except (OSError, ValueError, subprocess.CalledProcessError) as exc:  # the next poll goes on after a timeout
            if not launcher.NETWORK_ERROR.search(str(getattr(exc, "stderr", ""))):  # and after a network failure
                self.label("issue", "needs-owner", homes_ready=True)
            raise
        self.record("saved", f"the changes in {wt}, which is removed with its branch", patch)

    def launch(self):
        def guarded(cmd, **kw):
            # The launcher adds the worktree after it gets a run slot. During that wait the owner can pause
            # or edit the issue, and a blocker can reopen.
            if cmd[:2] in (["git", "commit"], ["git", "push"]) or cmd[:3] in (
                    ["gh", "pr", "create"], ["git", "worktree", "add"]):
                self.live()
            if cmd[:3] == ["git", "worktree", "add"]:
                self.require_unblocked()
            if cmd[0] == "gh":
                cmd = [*cmd, "--repo", self.remote]
            return run(cmd, **kw)

        DEADLINE.set(self.deadline)
        try:
            with launcher.claim(self.issue["number"], Path(self.repo)):
                report = self.folder and self.resume(guarded) or launcher.work(
                    self.issue["number"], Path(self.repo), self.pstack, False, guarded, issue=self.issue,
                    start_point=self.start, engine=self.engine, deadline=self.deadline)
        except launcher.IssueChanged as exc:
            raise Stale(str(exc)) from exc
        if f": {self.engine} " in report:  # the engine failed or made no changes
            raise RuntimeError(report)
        self.record("opened", report, f"{self.repo}-wt/logs/{self.issue['number']}.log")

    @contextmanager
    def fix_round(self):
        """Reserve a fix round for the engine's run and the checks of its work, up to the push. Its commit can reach
        the PR only through the push, which fix() runs after the round."""
        # Revalidate the PR and reserve the fix right before the engine starts, even if it then crashes.
        label = self.record_attempt(FIX_LABELS)
        try:
            try:
                yield label
            except Exception as exc:
                if label == FIX_LABELS[-1] and not isinstance(exc, Stale):
                    self.escalate(FIX_LABELS)
                raise
        except Stale:
            # A change on GitHub, not the worker, kept the round from the PR, so the PR keeps its fix rounds. The
            # escalation of a failed last round can find such a change too, such as an author's push.
            self.unlabel(label)
            raise

    def fix(self, wt, scratch, details, conflict=False):
        if FIX_LABELS[-1] in tags(self.pr):
            self.escalate(FIX_LABELS)
            return
        allowed = launcher._allowed_paths(self.issue["body"])
        baseline = head = self.pr["headRefOid"]
        if conflict:  # merge the main that the clone holds. If main moved since, the next poll updates the branch.
            merged = run(["git", "merge", "--no-ff", "--no-commit", self.main], cwd=wt, check=False)
            if merged.returncode:
                conflicts = launcher._changed_paths(wt, run, "--diff-filter=U")
                if not conflicts:
                    raise RuntimeError(merged.stderr)
                launcher._check_changed_paths(conflicts, allowed)
                # ort's pre-resolution tree includes clean incoming changes outside scope.
                baseline = run(["git", "rev-parse", "AUTO_MERGE^{tree}"], cwd=wt).stdout.strip()
            else:
                baseline = run(["git", "write-tree"], cwd=wt).stdout.strip()

        engine = launcher.ENGINES[self.engine]
        prompt = launcher.brief(self.issue["number"], self.issue["title"], self.issue["body"], self.pstack,
                                self.engine)
        prompt += f"\nFix PR #{self.pr['number']} at {head}.\n{details}\n"
        cmd = engine.command(wt, scratch / "fix.md", run(["uv", "cache", "dir"]).stdout.strip())
        # A fix round resolves its own model, which can be newer than the first build's.
        model = f"Worker model: {launcher.passed_model(cmd)}"
        # Take the run slot first, so a run that ends while this fix waits costs no fix attempt.
        # Free it and then the run's temp folder when the engine exits: publication needs no engine, and other hubs
        # share the slots.
        with ExitStack() as slot:
            fds, env = slot.enter_context(launcher.run_slot(scratch / "gh", self.engine))
            # Before the round, so a refusal costs no fix attempt. The coordinator pushes from wt and fetches in repo.
            engine.folder_ready(wt, Path(self.repo))
            with self.fix_round() as label:
                output = scratch / "fix.jsonl"
                print(model, flush=True)  # to the item's log, before the engine starts
                try:
                    if engine.json:
                        # The stream holds every tool output, so it goes to a file that is read line by line.
                        with output.open("w", encoding="utf-8") as out:
                            subprocess.run(cmd, cwd=wt, env=env, input=prompt, stdout=out, stderr=subprocess.PIPE,
                                           text=True, check=True, timeout=min(launcher.TIMEOUT_S, remaining()),
                                           pass_fds=fds)
                    else:
                        run(cmd, cwd=wt, env=env, input=prompt, timeout=launcher.TIMEOUT_S, pass_fds=fds)
                finally:
                    slot.close()
                if engine.json:
                    launcher.claude_report(output)
                self.live()
                branch = self.pr["headRefName"]
                if run(["git", "branch", "--show-current"], cwd=wt).stdout.strip() != branch or (
                        run(["git", "rev-parse", "HEAD"], cwd=wt).stdout.strip() != head):
                    raise ValueError("worker changed branch or committed")
                if conflict:
                    if run(["git", "rev-parse", "MERGE_HEAD"], cwd=wt).stdout.strip() != self.main:
                        raise ValueError("merge parent changed")
                    if launcher._changed_paths(wt, run, "--diff-filter=U"):
                        raise ValueError("worker left unresolved conflicts in the index")
                run(["git", "add", "-A"], cwd=wt)
                staged = launcher._changed_paths(wt, run, "--cached", baseline)
                launcher._check_changed_paths(staged, allowed)
                if not staged and not conflict:
                    raise ValueError("fix worker made no changes")
                run(["git", "commit", "-q", "-m", f"Address {label} for PR #{self.pr['number']}\n\n{model}"], cwd=wt)
                commit = run(["git", "rev-parse", "HEAD"], cwd=wt).stdout.strip()
                launcher._check_changed_paths(launcher._changed_paths(wt, run, baseline, commit), allowed)
                self.live()
        # After the round, whose stop as stale gives the label back: Git can publish the commit and still fail.
        DEADLINE.set(self.deadline)  # not for the engine's run: the commands that it started would outlive it
        try:
            # The owner can pause the PR during a wait. A push whose answer was lost made the commit the PR's head.
            launcher.retry(lambda: run(["git", "push", "origin", f"{commit}:refs/heads/{branch}"], cwd=wt),
                           self.deadline, lambda: self.live(check_revisions=False)[1]["headRefOid"] == commit)
        except Exception:
            if label == FIX_LABELS[-1]:
                with suppress(Stale):  # the PR changed, so the next poll takes it from there
                    self.escalate(FIX_LABELS)
            raise
        self.pr["headRefOid"] = commit
        self.record("push", f"{label} {commit}, {model}")
