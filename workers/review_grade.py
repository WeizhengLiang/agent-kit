"""Measure the autopilot reviewer from the files beside a run's audit log, without any network or GitHub call.

Each review stores its verdict in reviews/pr<N>-<head>.json. A later review of the same head gets its own file,
pr<N>-<head>-2.json and so on. The coordinator grades the findings and notes in review-grades.tsv, and the owner
records in review-escapes.tsv each problem that a merged PR's review missed. No file is read or written through a
symlink.

  list                                  the findings and notes without a grade, each with its id
  grade ID useful|noise|wrong [--why]   grade a finding (<file>#f<n>) or a note (<file>#n<n>); a later grade replaces
                                        an earlier one
  escape --pr N --text TEXT [--check L<n>]
  summary [--days 7]                    one line that counts what the last days recorded
"""
import argparse
import json
import os
import re
import stat
import sys
from collections import Counter
from contextlib import contextmanager, suppress
from datetime import datetime, timedelta, timezone
from itertools import count
from pathlib import Path

REVIEWS = "reviews"
GRADES = "review-grades.tsv"
ESCAPES = "review-escapes.tsv"
KINDS = ("useful", "noise", "wrong")
NAME = re.compile(r"pr[1-9]\d*-[0-9a-f]{12}(?:-[1-9]\d*)?\.json")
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


def entry(path, at=None):
    """The status of a folder entry itself, never of a symlink's target, or None if there is no entry."""
    try:
        return os.stat(path, dir_fd=at, follow_symlinks=False)
    except FileNotFoundError:
        return None


def opened(path, flags, at=None):
    """Open a file or a folder of the logs folder. A symlink there could point anywhere, so it is refused."""
    try:
        return os.open(path, flags | os.O_NOFOLLOW, 0o644, dir_fd=at)
    except OSError:
        if (found := entry(path, at)) and stat.S_ISLNK(found.st_mode):
            raise ValueError(f"refusing to follow the symlink {path}") from None
        raise


def read(path):
    with os.fdopen(opened(path, os.O_RDONLY), encoding="utf-8") as file:
        return file.read()


@contextmanager
def folder(path, create=False):
    """The open reviews folder, or None if it is missing. Each write goes through it, so no symlink redirects one."""
    if create:
        with suppress(FileExistsError):
            path.mkdir()
    try:
        fd = opened(path, os.O_RDONLY | os.O_DIRECTORY)
    except FileNotFoundError:
        if create:
            raise
        yield None
        return
    try:
        yield fd
    finally:
        os.close(fd)


def reserve(logs, pr, head):
    """Create the empty file for a review of a PR head, and return its path. The review row names it.

    The first review of a head gets pr<N>-<head>.json, and each later one the next free name, pr<N>-<head>-2.json and
    so on. So a review never replaces an earlier one, and a grade of an earlier finding never moves to a later one. A
    review without a valid verdict leaves its file empty.
    """
    with folder(Path(logs) / REVIEWS, create=True) as fd:
        for n in count(1):
            name = f"pr{pr}-{head[:12]}{f'-{n}' if n > 1 else ''}.json"
            try:
                # O_EXCL takes the name of any entry, a symlink included, and follows none.
                os.close(os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644, dir_fd=fd))
            except FileExistsError:
                continue
            return Path(logs) / REVIEWS / name


def store(path, review):
    """Store a review's parsed verdict in the file that reserve() created, and return its path. A reader never sees
    half a review, and a stored verdict is never replaced."""
    path = Path(path)
    data = (json.dumps({**review, "reviewed_at": stamp()}, ensure_ascii=False, indent=2) + "\n").encode()
    with folder(path.parent, create=True) as fd:
        if (found := entry(path.name, fd)) and not (stat.S_ISREG(found.st_mode) and found.st_size == 0):
            raise ValueError(f"refusing to replace {path}: it holds a verdict or is not a file that reserve() created")
        part = f".{path.name}.{os.urandom(8).hex()}.part"
        out = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644, dir_fd=fd)
        try:
            with os.fdopen(out, "wb") as file:
                file.write(data)
            os.replace(part, path.name, src_dir_fd=fd, dst_dir_fd=fd)
        except BaseException:
            with suppress(FileNotFoundError):
                os.unlink(part, dir_fd=fd)
            raise
    return path


def stored(logs):
    """The files that hold a verdict. An empty file is a review without a valid verdict. A symlink is no review."""
    with folder(Path(logs) / REVIEWS) as fd:
        names = [] if fd is None else os.listdir(fd)
        return sorted(Path(logs) / REVIEWS / name for name in names if NAME.fullmatch(name) and (
            found := entry(name, fd)) and stat.S_ISREG(found.st_mode) and found.st_size)


def load(path):
    try:
        review = json.loads(read(path))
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
        lines = read(path).splitlines()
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
    with os.fdopen(opened(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT), "a", encoding="utf-8") as out:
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
    if not path or path not in stored(logs) or int(match[3]) > len(load(path)[FIELDS[match[2]]]):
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
