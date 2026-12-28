"""Launch an issue worker, and run fix rounds on its PR within the two-round budget."""
import subprocess
from contextlib import ExitStack, contextmanager
from pathlib import Path

from autopilot_github import Stale, blockers, gh, remaining, run, tags
from new_hub import FIX_LABELS, detail
import run_workers as launcher


class FixSteps:
    @property
    def pstack(self):
        """Whether the owner chose pstack for the issue. Its worker and fix rounds then start in poteto-mode."""
        return "pstack" in tags(self.issue)

    def require_unblocked(self):
        for dep in blockers(self.issue["body"]):
            if gh(self.repo, "issue", "view", dep, "--repo", self.remote, "--json", "state")["state"] != "CLOSED":
                raise Stale(f"blocked by {dep}")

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

        try:
            report = launcher.work(self.issue["number"], Path(self.repo), self.pstack, False, guarded,
                                   start_point=self.start, engine=self.engine, issue=self.issue)
        except launcher.IssueChanged as exc:
            raise Stale(str(exc)) from exc
        evidence = Path(self.repo).parent / (Path(self.repo).name + "-wt") / "logs"
        if f": {self.engine} " in report:  # the engine failed or made no changes
            raise RuntimeError(report)
        self.record("opened", report, evidence / f"{self.issue['number']}.log")

    @contextmanager
    def fix_round(self, conflict):
        """Reserve a fix round for the engine's run and the checks of its work, up to the push. Its commit can reach
        the PR only through the push, which fix() runs after the round."""
        # Revalidate the PR and reserve the fix right before the engine starts, even if it then crashes.
        label = self.record_attempt(FIX_LABELS)
        try:
            try:
                yield label
            except Exception as exc:
                if label == FIX_LABELS[-1] and not isinstance(exc, Stale):
                    # Only a conflict fix depends on main's tip, so only its failure can be due to a move of main.
                    self.escalate(FIX_LABELS, check_main=conflict)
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
        # Only a conflict fix merges main, so only its round stops if main moves before the push. Another round pushes
        # onto the head it read, and the next poll updates the branch.
        if conflict:  # merge the main that the checkout verified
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
            with self.fix_round(conflict) as label:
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
                self.live(check_main=conflict)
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
                self.live(check_main=conflict)
        # Git can publish the commit and still fail, as when it runs out of time before it reads origin's reply. So
        # after a failed push the round keeps its label unless origin's branch shows that the commit is not there.
        try:
            run(["git", "push", "origin", f"{commit}:refs/heads/{branch}"], cwd=wt)
            note = ""
        except (OSError, subprocess.SubprocessError) as exc:
            tip = self.branch_tip(branch)  # if origin does not answer either, the next poll finds out
            if tip == head:  # Git did not publish the commit
                if label == FIX_LABELS[-1]:  # a stop as stale keeps the label: Git can still publish a late push
                    self.escalate(FIX_LABELS, check_main=conflict)
                raise
            if tip != commit:  # another push came first, and Git refused the round's, so the PR keeps its fix rounds
                self.unlabel(label)
                raise Stale(f"PR head moved from {head} to {tip} before the round's push") from exc
            note = f"; origin has it although Git failed: {detail(exc)}"
        self.pr["headRefOid"] = commit
        self.record("push", f"{label} {commit}, {model}{note}")
