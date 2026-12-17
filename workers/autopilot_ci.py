"""Read the checks on a PR head, decide its CI state and collect the logs of its failed Actions jobs."""
import re
from urllib.parse import urlsplit

from autopilot_github import gh, run

NOT_STARTED = "The job was not started because"


class CiDidNotRun(RuntimeError):
    """GitHub never started a CI job, so its failure says nothing about the code."""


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
        for check in failed(checks):
            if why := self.never_started(check):
                raise CiDidNotRun(f"CI did not run on {self.item}: GitHub did not start job {check['name']} "
                                  f"({check['details_url']}). {why} "
                                  "Rerun the job once GitHub can start it, then restart autopilot.")
        return checks

    def never_started(self, check):
        """Say why GitHub never started a failed Actions job, or return "" if the job ran."""
        if (check.get("app") or {}).get("slug") != "github-actions":
            return ""
        # An Actions job's check run ID is also its job ID.
        annotations = gh(self.repo, "api", f"repos/{self.remote}/check-runs/{check['id']}/annotations")
        notes = [a["message"] for a in annotations]
        if not any(NOT_STARTED in note for note in notes):
            job = gh(self.repo, "api", f"repos/{self.remote}/actions/jobs/{check['id']}")
            if job["steps"] or job["runner_name"]:
                return ""
        if not notes:
            return "It completed with no steps and no runner."
        return "GitHub says: " + " ".join(f'"{note}".' for note in notes)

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
