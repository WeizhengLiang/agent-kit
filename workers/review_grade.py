"""Measure the autopilot reviewer from the files beside a run's audit log, without any network or GitHub call.

Each review stores its verdict in reviews/pr<N>-<head>.json. The coordinator grades its findings and notes in
review-grades.tsv, and the owner records in review-escapes.tsv each problem that a merged PR's review missed.

  list                                  the findings and notes without a grade, each with its id
  grade ID useful|noise|wrong [--why]   grade a finding (<file>#f<n>) or a note (<file>#n<n>); a later grade replaces
                                        an earlier one
  escape --pr N --text TEXT [--check L<n>]
  summary [--days 7]                    one line that counts what the last days recorded
"""
import argparse
import json
import re
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

REVIEWS = "reviews"
GRADES = "review-grades.tsv"
ESCAPES = "review-escapes.tsv"
KINDS = ("useful", "noise", "wrong")
NAME = re.compile(r"pr[1-9]\d*-[0-9a-f]{12}\.json")
ITEM = re.compile(rf"({NAME.pattern})#([fn])([1-9]\d*)")
FIELDS = {"f": "findings", "n": "notes"}
# The tab between fields and each character that ends a line for str.splitlines().
BREAKS = re.compile(r"[\t\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029]")


def now():
    return datetime.now(timezone.utc)


def stamp():
    return now().isoformat(timespec="seconds")


def moment(text):
    """A recorded time. Each one has its UTC offset, so the windows compare them all."""
    at = datetime.fromisoformat(text)
    if at.tzinfo is None:
        raise ValueError(f"time {text!r} has no UTC offset")
    return at


def one_line(value):
    return BREAKS.sub(" ", value if isinstance(value, str) else json.dumps(value, ensure_ascii=False))


def review_path(logs, pr, head):
    return Path(logs) / REVIEWS / f"pr{pr}-{head[:12]}.json"


def store(logs, review):
    """Store a review's parsed verdict, and return its path. A later review of the same head replaces it."""
    path = review_path(logs, review["pr"], review["head"])
    path.parent.mkdir(exist_ok=True)
    part = path.with_name(path.name + ".part")  # a reader never sees half a review
    part.write_text(json.dumps({**review, "reviewed_at": stamp()}, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8")
    part.replace(path)
    return path


def stored(logs):
    return sorted(path for path in (Path(logs) / REVIEWS).glob("*.json") if NAME.fullmatch(path.name))


def load(path):
    try:
        review = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(review, dict) or not all(isinstance(review.get(key), list) for key in FIELDS.values()):
            raise ValueError("it needs a list of findings and a list of notes")
        review["reviewed_at"] = moment(review["reviewed_at"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"{path}: invalid stored review: {exc}") from exc
    return review


def reviews(logs):
    """Each stored review by its file name, oldest first."""
    found = {path.name: load(path) for path in stored(logs)}
    return dict(sorted(found.items(), key=lambda item: (item[1]["reviewed_at"], item[0])))


def rows(path):
    """The rows of a file that append() wrote, each with its time parsed. A missing file has none."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []
    found = []
    for number, line in enumerate(lines, 1):
        fields = line.split("\t")
        try:
            if len(fields) != 4:
                raise ValueError(f"expected 4 tab-separated fields, got {len(fields)}")
            found.append((moment(fields[0]), *fields[1:]))
        except ValueError as exc:
            raise ValueError(f"{path}:{number}: {exc}") from exc
    return found


def append(path, *fields):
    with path.open("a", encoding="utf-8") as out:
        out.write("\t".join([stamp(), *map(one_line, fields)]) + "\n")


def grades(logs):
    """The latest grade of each id, with its time."""
    return {item: (at, kind) for at, item, kind, _ in rows(Path(logs) / GRADES)}


def ungraded(logs):
    graded = grades(logs)
    for name, review in reviews(logs).items():
        for letter, field in FIELDS.items():
            for n, text in enumerate(review[field], 1):
                if (item := f"{name}#{letter}{n}") not in graded:
                    yield item, one_line(text)


def grade(logs, item, kind, why):
    match = ITEM.fullmatch(item)
    path = Path(logs) / REVIEWS / match[1] if match else None
    if not path or not path.is_file() or int(match[3]) > len(load(path)[FIELDS[match[2]]]):
        raise ValueError(f"no finding or note {item} in {Path(logs) / REVIEWS}")
    append(Path(logs) / GRADES, item, kind, why)


def escape(logs, pr, text, check):
    if not text.strip():
        raise ValueError("--text is empty")
    append(Path(logs) / ESCAPES, pr, check or "", text)


def summary(logs, days=7):
    """One line that counts the reviews, their findings and notes, the latest grades and the escapes that the last
    days recorded."""
    since = now() - timedelta(days=days)
    recent = [review for review in reviews(logs).values() if review["reviewed_at"] >= since]
    kinds = Counter(kind for at, kind in grades(logs).values() if at >= since)
    escapes = sum(at >= since for at, *_ in rows(Path(logs) / ESCAPES))
    findings, notes = (sum(len(review[field]) for review in recent) for field in FIELDS.values())
    return (f"Last {days} days: reviews {len(recent)}, findings {findings}, notes {notes}, grades "
            + " / ".join(f"{kind} {kinds[kind]}" for kind in KINDS) + f", escapes {escapes}")


def positive(text):
    if not re.fullmatch(r"[1-9]\d*", text):
        raise argparse.ArgumentTypeError(f"expected a positive whole number, got {text!r}")
    return int(text)


def check_id(text):
    if not re.fullmatch(r"L[1-9]\d*", text):
        raise argparse.ArgumentTypeError(f"expected a lens check id such as L1, got {text!r}")
    return text


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--logs", type=Path, required=True, help="the run's log folder, <repo>-wt/logs")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list", help="the findings and notes without a grade")
    graded = commands.add_parser("grade", help="grade a finding or a note")
    graded.add_argument("id", help="<review file>#f<n> for a finding or <review file>#n<n> for a note")
    graded.add_argument("kind", choices=KINDS)
    graded.add_argument("--why", default="")
    missed = commands.add_parser("escape", help="record a problem that a merged PR's review missed")
    missed.add_argument("--pr", type=positive, required=True)
    missed.add_argument("--text", required=True)
    missed.add_argument("--check", type=check_id, help="the lens check that covers the problem")
    counts = commands.add_parser("summary", help="count what the last days recorded")
    counts.add_argument("--days", type=positive, default=7)
    args = parser.parse_args(argv)
    logs = args.logs.expanduser()
    try:
        if not logs.is_dir():
            raise ValueError(f"{logs} is not a folder")
        if args.command == "list":
            for item, text in ungraded(logs):
                print(f"{item}\t{text}")
        elif args.command == "grade":
            grade(logs, args.id, args.kind, args.why)
        elif args.command == "escape":
            escape(logs, args.pr, args.text, args.check)
        else:
            print(summary(logs, args.days))
    except (OSError, OverflowError, ValueError) as exc:  # OverflowError: --days beyond the calendar
        print(f"review_grade: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
