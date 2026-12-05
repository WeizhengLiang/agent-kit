#!/usr/bin/env python3
"""Check the rule table, its enforcer paths and its judgment review dates."""

import argparse
import re
import tomllib
from datetime import date
from pathlib import Path

REQUIRED = {"id", "source"}
FIELDS = REQUIRED | {"rule", "enforced_by", "judgment", "review_by"}
DATE = re.compile(r"\b[0-9]{4}-[0-9]{2}-[0-9]{2}\b")
MAX_JUDGMENTS = 5


def parse_date(value: object) -> date | None:
    if type(value) is date:  # TOML also supports timestamps, which include a time.
        return value
    if isinstance(value, str) and DATE.fullmatch(value):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    return None


def has_incident(source: object) -> bool:
    if not isinstance(source, str):
        return False
    match = DATE.search(source)
    if not match or parse_date(match.group()) is None:
        return False
    incident = source[:match.start()] + source[match.end():]
    return any(char.isalnum() for char in incident)


def repo_path_exists(root: Path, value: object) -> bool:
    if not isinstance(value, str) or not value.strip() or Path(value).is_absolute():
        return False
    try:
        return (root / value).resolve(strict=True).is_relative_to(root)
    except (OSError, ValueError, RuntimeError):
        return False


def check_rule(row: dict, root: Path, today: date, schema: int = 1) -> None:
    unknown = row.keys() - FIELDS
    if unknown:
        raise ValueError(f"unknown fields: {', '.join(sorted(unknown))}")
    missing = REQUIRED - row.keys()
    if missing:
        raise ValueError(f"missing fields: {', '.join(sorted(missing))}")

    if not isinstance(row["id"], str) or not row["id"].strip():
        raise ValueError("id must be a non-empty string")
    if schema == 1 or "enforced_by" not in row:
        text = row.get("rule")
        if not isinstance(text, str) or not text.strip() or text.splitlines() != [text] or len(text) > 160:
            raise ValueError("rule must be one non-empty line of at most 160 characters")
    elif "rule" in row:
        raise ValueError("use enforced_by alone for an executable rule")
    if not has_incident(row["source"]):
        raise ValueError("source must include a YYYY-MM-DD date and an incident")

    if "enforced_by" in row:
        if "judgment" in row or "review_by" in row:
            raise ValueError("use either enforced_by or judgment with review_by")
        paths = row["enforced_by"]
        if not isinstance(paths, list) or not paths:
            raise ValueError("enforced_by must be a non-empty list of repo paths")
        for path in paths:
            if not repo_path_exists(root, path):
                raise ValueError(f"enforced_by entry {path!r} must name an existing repo path")
        return

    if row.get("judgment") is not True:
        raise ValueError("set enforced_by or judgment = true with review_by")
    review = parse_date(row.get("review_by"))
    if review is None:
        raise ValueError("review_by must be a YYYY-MM-DD date")
    if review < today:
        raise ValueError(f"review_by {review} has passed")


def check_table(data: dict, root: Path, today: date) -> None:
    if type(data.get("schema")) is not int or data["schema"] not in (1, 2):
        raise ValueError("schema must be the integer 1 or 2")
    unknown = data.keys() - {"schema", "rule"}
    if unknown:
        raise ValueError(f"unknown top-level fields: {', '.join(sorted(unknown))}")
    rows = data.get("rule")
    if not isinstance(rows, list) or not rows:
        raise ValueError("expected at least one [[rule]] table")

    seen = set()
    judgments = 0
    for number, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            raise ValueError(f"entry {number} must be a [[rule]] table")
        try:
            check_rule(row, root, today, data["schema"])
            if row["id"] in seen:
                raise ValueError("duplicate id")
        except ValueError as exc:
            raise ValueError(f"rule {number} ({row.get('id', '?')}): {exc}") from exc
        seen.add(row["id"])
        if "judgment" in row:
            judgments += 1
    if judgments > MAX_JUDGMENTS:
        raise ValueError(f"found {judgments} judgment rules, maximum is {MAX_JUDGMENTS}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", nargs="?", default="rules.toml", type=Path)
    parser.add_argument("--root", type=Path, metavar="DIR",
                        help="resolve enforcer paths in DIR (default: the table's directory)")
    args = parser.parse_args(argv)
    path = args.path
    try:
        with path.open("rb") as handle:
            data = tomllib.load(handle)
        root = args.root.resolve() if args.root is not None else path.resolve().parent
        check_table(data, root, date.today())
    except (OSError, ValueError) as exc:
        print(f"rules_check: {path}: {exc}")
        return 1
    print(f"rules_check: ok ({len(data['rule'])} rules)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
