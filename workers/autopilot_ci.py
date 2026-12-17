"""Read the checks on a PR head, decide its CI state and collect the logs of its failed Actions jobs."""
import re
from urllib.parse import urlsplit

from autopilot_github import gh, run


def failed(checks):
    return [c for c in checks if c["status"] == "completed" and
            c["conclusion"] not in {"success", "neutral", "skipped"}]


def ci_state(checks):
    if failed(checks):
        return "fix", "failed checks on head"
    if (any(c["conclusion"] == "success" for c in checks)
            and all(c["status"] == "completed" for c in checks)):
        return "review", "head checks passed"
    return "wait", "waiting for completed head checks and a successful check run"


class CiSteps:
    def head_checks(self, pr):
        head = self.pr["headRefOid"]
        pages = gh(self.repo, "api", f"repos/{self.remote}/commits/{head}/check-runs",
                   "--paginate", "--slurp")
        checks = [c for page in pages for c in page["check_runs"] if c["head_sha"] == head]
        # A legacy commit status can still veto otherwise green Actions checks.
        for status in pr["statusCheckRollup"] or []:
            if status["__typename"] == "StatusContext" and status["state"] != "SUCCESS":
                done = status["state"] in {"FAILURE", "ERROR"}
                checks.append({"name": status["context"], "details_url": status["targetUrl"],
                               "status": "completed" if done else "in_progress",
                               "conclusion": "failure" if done else None})
        return checks

    def failure_logs(self):
        details = ""
        for check in failed(self.checks):
            path = urlsplit(check.get("details_url") or "").path
            job = re.search(r"/actions/runs/(\d+)/job/(\d+)/?$", path)
            if not job:
                raise ValueError(f"no Actions job log for {check['name']}: {check['details_url']}")
            cmd = ["gh", "run", "view", job[1], "--repo", self.remote, "--job", job[2]]
            log = run([*cmd, "--log-failed"], cwd=self.repo).stdout
            if not log.strip():
                log = run([*cmd, "--log"], cwd=self.repo).stdout
            if not log.strip():
                raise ValueError(f"empty log for {check['name']}")
            details += f"{check['name']} ({check['details_url']}):\n{log}\n"
        return details
