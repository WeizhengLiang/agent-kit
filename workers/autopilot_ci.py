"""Read the checks on a PR head, decide its CI state and collect the logs of its failed Actions jobs."""
import re
from urllib.parse import urlsplit

from autopilot_github import ERRORS, gh, run
from new_hub import detail

NOT_STARTED = "The job was not started because"


class CiDidNotRun(SystemExit):
    """GitHub never started a CI job, so its failure says nothing about the code.

    No retry helps until the owner acts. As a SystemExit it passes the queue's retry of
    ordinary errors and ends the run with its message at once.
    """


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
        if self.action:
            # A running job rereads checks only to guard its merge, which any failed check refuses.
            # The queue's next read then reports a job GitHub never started, once.
            return checks
        refused, unread = [], []
        for check in failed(checks):
            try:
                notes = self.never_started(check)
            except ERRORS as exc:
                # One failed read must not hide a refusal that another job confirms.
                unread.append((check, exc))
            else:
                if notes is not None:
                    refused.append((check, notes))
        if not refused:
            if unread:
                raise unread[0][1]
            return checks
        # GitHub's refusal says why. Another job's notes, or a job with no notes, must not hide it.
        check, notes = max(refused, key=lambda r: (any(n.startswith(NOT_STARTED) for n in r[1]), bool(r[1])))
        why = ("GitHub says: " + " ".join(f'"{note}".' for note in notes) if notes
               else "It completed with no steps and no runner.")
        errors = "".join(f' Could not check job {c["name"]} ({c["details_url"]}): "{detail(exc)}".'
                         for c, exc in unread)
        message = (f"CI did not run on {self.item}: GitHub did not start job {check['name']} "
                   f"({check['details_url']}). {why}{errors} "
                   "Rerun the job once GitHub can start it, then restart autopilot.")
        self.record("stop", message)
        raise CiDidNotRun(message)

    def never_started(self, check):
        """Return GitHub's notes on a failed Actions job it never started, or None if the job ran.

        The notes are empty when the job shows only that it completed with no steps and no runner.
        """
        if (check.get("app") or {}).get("slug") != "github-actions":
            return None
        # An Actions job's check run ID is also its job ID.
        pages = gh(self.repo, "api", f"repos/{self.remote}/check-runs/{check['id']}/annotations",
                   "--paginate", "--slurp")
        notes = [a["message"] for page in pages for a in page if a.get("message")]
        # A failed test can quote GitHub's refusal, but only GitHub's own annotation starts with it.
        if quoted := [note for note in notes if note.startswith(NOT_STARTED)]:
            return quoted
        job = gh(self.repo, "api", f"repos/{self.remote}/actions/jobs/{check['id']}")
        if job["steps"] or job["runner_name"]:
            return None
        return notes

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
