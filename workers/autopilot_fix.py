"""Launch an issue worker, go on after one that stopped, and run fix rounds on its PR within the two-round budget."""
import os
import subprocess
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import partial
from pathlib import Path

from autopilot_github import DEADLINE, Stale, blockers, gh, remaining, run, tags
from issue_check import running_issues
from new_hub import FIX_LABELS, LIST_LIMIT, detail
import run_workers as launcher


@dataclass
class FixSteps:
    deadline: float = field(default_factory=DEADLINE.get, kw_only=True)  # an item's process gets it with its job

    @property
    def pstack(self):
        """Whether the owner chose pstack for the issue. Its worker and fix rounds then start in poteto-mode."""
        return "pstack" in tags(self.issue)

    def require_unblocked(self, states):  # the known states of blockers, which gets each new one
        for dep in blockers(self.issue["body"]):
            if dep not in states:
                states[dep] = gh(self.repo, "issue", "view", dep, "--repo", self.remote, "--json", "state")["state"]
            if states[dep] != "CLOSED":
                raise Stale(f"blocked by {dep}")

    def guarded(self, cmd, **kw):
        """Run the launcher's cmd. While it waits, the owner can pause or edit the issue, and a blocker can reopen."""
        if cmd[:2] in (["git", "commit"], ["git", "push"]) or cmd[:3] in (
                ["gh", "pr", "create"], ["git", "worktree", "add"]):
            self.live()
        if cmd[:3] == ["git", "worktree", "add"]:
            self.require_unblocked({})
        return run([*cmd, "--repo", self.remote] if cmd[0] == "gh" else cmd, **kw)

    def go_on(self, folder, branch):
        """Go on after a launch that stopped and left folder: open the PR of its commit, or move folder and branch away.
        Return whether the issue can start again. Else its work goes on, or Stale says why not. A dry run has no log."""
        from review_eval import hook_names, hooks_off  # which imports this module
        n, wt = self.issue["number"], Path(folder)
        with launcher.claim(n, Path(self.repo), dry=not self.log):
            if n in running_issues(self.remote):  # a worker can outlive the launch that held the claim
                return self.record("wait", "worker already running")
            for pr in gh(self.repo, "pr", "list", "--repo", self.remote, "--head", branch, "--state", "all",
                         "--limit", LIST_LIMIT, "--json", "state,url,isCrossRepository"):
                if not pr["isCrossRepository"]:
                    raise Stale(f"{folder} belongs to {pr['url']}, which is {pr['state'].lower()}")
            stopped = wt.parent / f"stopped/{n}-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}"
            try:
                # Git's settings can name a hook in folder, where the worker wrote. run() knows no push with git -c.
                env, off = dict(os.environ), hooks_off(hook_names(folder) | hook_names(self.repo))[2::2]
                for i, setting in enumerate(off, int(env.get("GIT_CONFIG_COUNT") or 0)):
                    env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"] = setting.split("=", 1)
                    env["GIT_CONFIG_COUNT"] = str(i + 1)
                git, ref = partial(self.guarded, env=env), f"refs/heads/{branch}"
                commits = git(["git", "log", "-z", "--format=%B", f"refs/remotes/origin/main..{ref}"],
                              cwd=self.repo).stdout
                if [f" (#{n})\n\nWorker: " in text for text in commits.split("\0") if text] == [True]:
                    paths = launcher._changed_paths(wt, git, f"{ref}~", ref)
                    launcher._check_changed_paths(paths, launcher._allowed_paths(self.issue["body"]))
                    return self.record("opened", launcher.publish(n, self.issue, wt, branch, git, self.deadline) if
                        self.log else f"would open the PR of the commit that a stopped launch left in {wt}")
                if (earlier := [*stopped.parent.glob(f"{n}-*")]) or commits:
                    raise ValueError(f"a worker stopped again, after {earlier[0]}" if earlier else "unknown commits")
                self.record("move", f"{folder}, where a worker stopped, to {stopped}")
                if self.log:  # the branch first, so that the next poll finds the folder after a stop between the two
                    stopped.parent.mkdir(exist_ok=True)
                    git(["git", "branch", "-m", branch, f"stopped/{stopped.name}"], cwd=self.repo)
                    git(["git", "worktree", "move", folder, str(stopped)], cwd=self.repo)
            except (OSError, ValueError, subprocess.CalledProcessError) as exc:
                if launcher.NETWORK_ERROR.search(str(getattr(exc, "stderr", ""))):  # the next poll tries again
                    return self.record("failure", f"{folder} stays for now: {detail(exc)}")
                why = f"{folder} stays and needs the owner: {detail(exc)}"
                if self.log:
                    try:
                        self.label("issue", "needs-owner", homes_ready=True)
                    except Exception:  # the queue records only this error, so exc needs a row of its own
                        self.record("failure", why)
                        raise
                raise Stale(why) from exc
        return True

    def launch(self):
        DEADLINE.set(self.deadline)
        n, repo = self.issue["number"], Path(self.repo)
        try:
            with launcher.claim(n, repo):
                report = launcher.work(n, repo, self.pstack, False, self.guarded, issue=self.issue,
                                       start_point=self.start, engine=self.engine, deadline=self.deadline)
        except launcher.IssueChanged as exc:
            raise Stale(str(exc)) from exc
        if f": {self.engine} " in report:  # the engine failed or made no changes
            raise RuntimeError(report)
        self.record("opened", report, f"{repo}-wt/logs/{n}.log")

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
