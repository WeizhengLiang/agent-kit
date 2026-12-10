"""Every CI job takes its runner from the CI_RUNS_ON repository variable."""

from pathlib import Path

import pytest
import yaml

KIT = Path(__file__).resolve().parents[1]
RUNS_ON = """${{ fromJSON(vars.CI_RUNS_ON || '"ubuntu-latest"') }}"""


@pytest.mark.parametrize(("path", "required_job"), [
    (".github/workflows/ci.yml", "check"),
    ("templates/github/workflows/ci.yml", "ci"),
])
def test_ci_jobs_run_on_ci_runs_on_variable(path, required_job):
    jobs = yaml.safe_load((KIT / path).read_text())["jobs"]
    runners = {name: job.get("runs-on") for name, job in jobs.items()}
    assert required_job in runners
    assert runners == dict.fromkeys(runners, RUNS_ON)
