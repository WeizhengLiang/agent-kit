"""Merge a reviewed PR head with merge_pr. Refuse the merge if the head or its checks change after review."""
import subprocess
from pathlib import Path

from autopilot_ci import ci_state
from autopilot_github import Stale, run
import merge_pr


class MergeStep:
    def merge(self, check, wt):
        head = self.pr["headRefOid"]

        # merge_pr discovers its own initial head. Guard its final command as well so a
        # push between review and that initial read can never inherit the approval.
        def checked_run(cmd, **kw):
            if cmd[:3] == ["gh", "pr", "merge"]:
                if cmd[cmd.index("--match-head-commit") + 1] != head:
                    raise Stale("merge helper selected a different head")
                _, current = self.live()
                if ci_state(self.head_checks(current))[0] != "review":
                    raise Stale("head checks changed after review")
            kw["cwd"] = self.repo
            return subprocess.run(cmd, **kw)

        # Check both revisions so adding a table enables the gate immediately
        # and deleting an existing table requires the owner's attention.
        has_rules = any(run(["git", "ls-tree", "--name-only", sha, "--", "rules.toml"],
                            cwd=wt).stdout.strip() for sha in (head, self.pr["baseRefOid"]))
        try:
            merge_pr.merge_pr(self.remote, self.pr["number"], check, 60,
                              rules=wt / "rules.toml" if has_rules else None, checkout=Path(self.repo), run_gh=checked_run)
        except merge_pr.RulesRefused as exc:
            self.live()
            self.label("pr", "needs-owner")
            self.record("needs-owner", str(exc))
            return
        self.record("merge", f"approved {head}")
