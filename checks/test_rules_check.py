"""Exercise the rules checker through the same CLI that CI runs."""

import json
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

CHECK = Path(__file__).resolve().with_name("rules_check.py")
BASE = {"id": "green-head", "rule": "Merge only a checked head.", "source": "2026-12-05 #9 stale CI"}
ENFORCED = BASE | {"enforced_by": ["guard.py"]}
JUDGMENT = BASE | {"judgment": True, "review_by": "9999-12-31"}


def table(*rows, schema=1):
    lines = [f"schema = {schema}"]
    for row in rows:
        lines.append("[[rule]]")
        lines.extend(f"{key} = {json.dumps(value)}" for key, value in row.items())
    return "\n".join(lines) + "\n"


@pytest.fixture
def check(tmp_path):
    repo = tmp_path / "kit"
    repo.mkdir()
    (repo / "guard.py").touch()

    def run(contents, *args):
        path = repo / "rules.toml"
        path.write_text(contents, encoding="utf-8")
        return subprocess.run([sys.executable, str(CHECK), str(path), *args], cwd=tmp_path,
                              capture_output=True, text=True)

    return run


def rejected(result, message):
    assert result.returncode == 1, (result.stdout, result.stderr)
    assert message in result.stdout + result.stderr


def test_explicit_root_resolves_enforcers_in_the_product(check, tmp_path):
    product = tmp_path / "product"
    product.mkdir()
    (product / "product.py").touch()
    result = check(table(BASE | {"enforced_by": ["product.py"]}), "--root", "product")
    assert result.returncode == 0, (result.stdout, result.stderr)
    rejected(check(table(ENFORCED), "--root", "product"), "guard.py")


@pytest.mark.parametrize(("contents", "message"), [
    (table(ENFORCED).removeprefix("schema = 1\n"), "schema"),
    (table(ENFORCED).replace("schema = 1", "schema = 3"), "schema"),
    (table(ENFORCED).replace("schema = 1", "schema = true"), "schema"),
    ("unknown = 4\n" + table(ENFORCED), "unknown"),
    ("schema = 1", "[[rule]]"),
    ('schema = 1\nrule = ["typo"]', "[[rule]]"),
])
def test_invalid_table(check, contents, message):
    rejected(check(contents), message)


def test_duplicate_id(check):
    rejected(check(table(ENFORCED, JUDGMENT)), "duplicate id")


@pytest.mark.parametrize("field", ["id", "rule", "source", "enforced_by"])
def test_missing_field(check, field):
    row = ENFORCED.copy()
    del row[field]
    rejected(check(table(row)), field)


@pytest.mark.parametrize(("changes", "message"), [
    ({"enforce_by": ["guard.py"]}, "enforce_by"),
    ({"id": " "}, "id"),
    ({"rule": ""}, "rule"),
    ({"rule": "two\nlines"}, "rule"),
    ({"rule": "trailing newline\n"}, "rule"),
    ({"rule": "x" * 161}, "160"),
    ({"source": "stale CI"}, "source"),
    ({"source": "2026-12-05"}, "source"),
    ({"source": "2026-02-30 stale CI"}, "source"),
    ({"enforced_by": []}, "enforced_by"),
    ({"enforced_by": "guard.py"}, "enforced_by"),
    ({"enforced_by": [""]}, "enforced_by"),
    ({"enforced_by": [17]}, "enforced_by"),
    ({"enforced_by": ["guard.py", "gone.py"]}, "gone.py"),
    ({"judgment": True, "review_by": "9999-12-31"}, "judgment"),
    ({"review_by": "9999-12-31"}, "review_by"),
])
def test_invalid_enforced_rule(check, changes, message):
    rejected(check(table(ENFORCED | changes)), message)


@pytest.mark.parametrize("reference", ["absolute", "parent", "symlink"])
def test_enforcer_must_be_a_repo_path(check, tmp_path, reference):
    outside = tmp_path / "outside.py"
    outside.touch()
    (tmp_path / "kit" / "link.py").symlink_to(outside)
    path = {"absolute": str(outside), "parent": "../outside.py", "symlink": "link.py"}[reference]
    rejected(check(table(BASE | {"enforced_by": [path]})), path)


@pytest.mark.parametrize(("fields", "message"), [
    ({"judgment": True}, "review_by"),
    ({"review_by": "9999-12-31"}, "judgment"),
    ({"judgment": 1, "review_by": "9999-12-31"}, "judgment"),
    ({"judgment": False, "review_by": "9999-12-31"}, "judgment"),
    ({"judgment": True, "review_by": "2026-02-30"}, "review_by"),
])
def test_invalid_judgment(check, fields, message):
    rejected(check(table(BASE | fields)), message)


def test_overdue_judgment(check):
    yesterday = (date.today() - timedelta(days=1)).isoformat()
    rejected(check(table(JUDGMENT | {"review_by": yesterday})), yesterday)


@pytest.mark.parametrize("quoted", [True, False])
def test_review_date_is_inclusive(check, quoted):
    today = date.today().isoformat()
    contents = table(JUDGMENT).replace('"9999-12-31"', json.dumps(today) if quoted else today)
    result = check(contents)
    assert result.returncode == 0, (result.stdout, result.stderr)


def test_five_judgments_pass_but_six_fail(check):
    rows = [JUDGMENT | {"id": f"judgment-{i}"} for i in range(6)]
    enforced = ENFORCED | {"rule": "x" * 160}
    result = check(table(enforced, *rows[:5]))
    assert result.returncode == 0, (result.stdout, result.stderr)
    rejected(check(table(enforced, *rows)), "maximum is 5")


def test_v2_uses_enforcer_paths_or_a_written_judgment(check):
    enforced = {k: v for k, v in ENFORCED.items() if k != "rule"}
    judgment = JUDGMENT | {"id": "coordinator"}
    result = check(table(enforced, judgment, schema=2))
    assert result.returncode == 0, result.stdout
    rejected(check(table(ENFORCED, schema=2)), "enforced_by")
    rejected(check(table({k: v for k, v in judgment.items() if k != "rule"}, schema=2)), "rule")
    rejected(check(table(enforced | {"enforced_by": ["missing.py"]}, schema=2)), "missing.py")
