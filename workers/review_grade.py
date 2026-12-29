"""Measure the autopilot reviewer from the files beside a run's audit log, without any network or GitHub call.

Each review stores its verdict in reviews/pr<N>-<head>.json. A later review of the same head gets its own file,
pr<N>-<head>-2.json and so on. The coordinator grades the findings and notes in review-grades.tsv, and the owner
records in review-escapes.tsv each problem that a merged PR's review missed. review_eval.py stores each run's counts of
planted flaws caught and false alarms in review-eval-<date>.json. No file is read or written through a symlink, neither
on the path to the logs folder nor inside it, only regular files are read or written, and no file with another hard
link is written. Autopilot's reviewer sorts the findings and notes into the topics of review-topics.tsv, and
review-answers.tsv holds the owner's answers to these topics and to the choices in the workers' reports.

  list                                  the findings and notes without a grade, each with its id
  grade ID useful|noise|wrong [--why]   grade a finding (<file>#f<n>) or a note (<file>#n<n>); a later grade replaces
                                        an earlier one
  escape --pr N --text TEXT [--check L<n>]
  summary [--days 7]                    one line that counts what the last days recorded, and the latest eval
  lessons                               the open choices of the last seven days, and the open topics, each with its id
  answer ID keep|change|always|skip [--issue N]    a topic takes only always or skip; change and always need the issue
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
TOPICS, ANSWERS = "review-topics.tsv", "review-answers.tsv"
KINDS = ("useful", "noise", "wrong")
NAME = re.compile(r"pr[1-9]\d*-[0-9a-f]{12}(?:-[1-9]\d*)?\.json")
EVAL = re.compile(r"review-eval-\d{4}-\d\d-\d\d(?:-([1-9]\d*))?\.json")
EVAL_COUNTS = ("caught", "flaws", "false_alarms", "controls", "errors")
ITEM = re.compile(rf"({NAME.pattern})#([fn])([1-9]\d*)")
FIELDS = {"f": "findings", "n": "notes"}
# A run's row for a PR that it opened: the time, the PR, and the issue, which names the log and the report beside it.
OPENED = re.compile(r"([^\t]+)\t[^\t]*\topened\t[^\t]*/pull/(\d+)\t(?:[^\t]*/)?(\d+)\.log")
CHOICES = re.compile(r"(?ms)^## Choices[ \t]*$(.*?)(?=^#{1,6}[ \t]|\Z)")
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


class Folder:
    """An open folder that no symlink led to, and its path for messages. Each entry is opened through the folder without
    following a symlink, which could point anywhere, so none redirects a read or a write."""

    def __init__(self, fd, path):
        self.fd, self.path = fd, Path(path)

    def entry(self, name):
        """The status of an entry itself, never of a symlink's target, or None if there is no entry."""
        try:
            return os.stat(name, dir_fd=self.fd, follow_symlinks=False)
        except FileNotFoundError:
            return None

    def open(self, name, flags):
        # O_NONBLOCK: an open of a FIFO would wait for its other end. It changes nothing for a folder or a regular file.
        try:
            return os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o644, dir_fd=self.fd)
        except OSError:
            if (found := self.entry(name)) and stat.S_ISLNK(found.st_mode):
                raise ValueError(f"refusing to follow the symlink {self.path / name}") from None
            raise

    def file(self, name, flags):
        """Open a regular file. A read or a write of a FIFO or a device could block or never end, so it is refused. A
        write to a file with another hard link, which O_NOFOLLOW does not stop, would also change it under that other
        name, wherever it is, so it is refused too."""
        fd = self.open(name, flags)
        found = os.fstat(fd)
        if not stat.S_ISREG(found.st_mode):
            os.close(fd)
            raise ValueError(f"{self.path / name} is not a regular file")
        if flags & (os.O_WRONLY | os.O_RDWR) and found.st_nlink > 1:
            os.close(fd)
            raise ValueError(f"refusing to write to {self.path / name}: it has {found.st_nlink} hard links, and a "
                             "write would also change it under its other names")
        return fd

    def read(self, name):
        with os.fdopen(self.file(name, os.O_RDONLY), encoding="utf-8") as file:
            return file.read()

    @contextmanager
    def folder(self, name):
        """The open folder of that name, or None if it is missing."""
        try:
            fd = self.open(name, os.O_RDONLY | os.O_DIRECTORY)
        except FileNotFoundError:
            yield None
            return
        try:
            yield Folder(fd, self.path / name)
        finally:
            os.close(fd)


@contextmanager
def walk(path, create=False):
    """The open folder at a path. Each folder on the path is opened in turn from the root without following a symlink,
    as one anywhere on it could lead to another repository's logs. create makes the last folder if it is missing."""
    path = Path(path).absolute()
    at = Folder(os.open(path.anchor, os.O_RDONLY | os.O_DIRECTORY), path.anchor)
    try:
        for n, name in enumerate(path.parts[1:], 2):
            if create and n == len(path.parts):
                with suppress(FileExistsError):
                    os.mkdir(name, dir_fd=at.fd)
            fd = at.open(name, os.O_RDONLY | os.O_DIRECTORY)
            os.close(at.fd)
            at = Folder(fd, at.path / name)
        yield at
    finally:
        os.close(at.fd)


def take(folder, stem):
    """Create the empty file <stem>.json in the open folder, or the next free name, <stem>-2.json and so on, and return
    its name."""
    for n in count(1):
        name = f"{stem}{f'-{n}' if n > 1 else ''}.json"
        try:
            # O_EXCL takes the name of any entry, a symlink included, and follows none.
            os.close(os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644, dir_fd=folder.fd))
        except FileExistsError:
            continue
        return name


def reserve(logs, pr, head):
    """Create the empty file for a review of a PR head, and return its path. The review row names it.

    The first review of a head gets pr<N>-<head>.json, and each later one the next free name, pr<N>-<head>-2.json and
    so on. So a review never replaces an earlier one, and a grade of an earlier finding never moves to a later one. A
    review without a valid verdict leaves its file empty.
    """
    with walk(Path(logs) / REVIEWS, create=True) as reviews:
        return Path(logs) / REVIEWS / take(reviews, f"pr{pr}-{head[:12]}")


def store(path, review):
    """Store a review's parsed verdict in the file that reserve() created, and return its path. A reader never sees
    half a review, and a stored verdict is never replaced."""
    return fill(path, {**review, "reviewed_at": stamp()}, "a verdict")


def store_eval(logs, report):
    """Store review_eval.py's report in the logs folder, and return its path. The first eval of a UTC day gets
    review-eval-<date>.json, and each later one the next free name, review-eval-<date>-2.json and so on."""
    with walk(logs, create=True) as at:
        name = take(at, f"review-eval-{now().date().isoformat()}")
    return fill(Path(logs) / name, {**report, "ran_at": stamp()}, "an eval")


def fill(path, record, what):
    """Write record in the empty file that take() created, and return its path. A reader never sees half a record,
    and a filled file is never replaced."""
    path = Path(path)
    data = (json.dumps(record, ensure_ascii=False, indent=2) + "\n").encode()
    with walk(path.parent, create=True) as reviews:
        fd = reviews.fd
        if (found := reviews.entry(path.name)) and not (stat.S_ISREG(found.st_mode) and found.st_size == 0):
            raise ValueError(f"refusing to replace {path}: it holds {what} or is not a file that take() created")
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


def kept(reviews):
    """The names of the files in the open reviews folder that hold a verdict. An empty file is a review without a valid
    verdict. A symlink, a FIFO or any other entry that is not a regular file is no review."""
    if reviews is None:
        return []
    return sorted(name for name in os.listdir(reviews.fd) if NAME.fullmatch(name) and (
        found := reviews.entry(name)) and stat.S_ISREG(found.st_mode) and found.st_size)


def stored(logs):
    """The files that hold a verdict. A missing logs folder holds none."""
    try:
        with walk(logs) as at, at.folder(REVIEWS) as reviews:
            return [Path(logs) / REVIEWS / name for name in kept(reviews)]
    except FileNotFoundError:
        return []


def load(reviews, name):
    try:
        review = json.loads(reviews.read(name))
        if not isinstance(review, dict) or not all(isinstance(review.get(key), list) for key in FIELDS.values()):
            raise ValueError("it needs a list of findings and a list of notes")
        review["reviewed_at"] = moment(review["reviewed_at"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"{reviews.path / name}: invalid stored review: {exc}") from exc
    return review


def verdicts(at):
    """Each stored review in the open logs folder by its file name, oldest first."""
    with at.folder(REVIEWS) as reviews:
        found = {name: load(reviews, name) for name in kept(reviews)}
    return dict(sorted(found.items(), key=lambda item: (item[1]["reviewed_at"], item[0])))


def rows(at, name):
    """The rows of a file of the open logs folder that append() wrote, each with its time parsed. A missing file has
    none."""
    try:
        lines = at.read(name).splitlines()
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
            raise ValueError(f"{at.path / name}:{number}: {exc}") from exc
    return found


def append(at, name, *fields):
    with os.fdopen(at.file(name, os.O_WRONLY | os.O_APPEND | os.O_CREAT), "a", encoding="utf-8") as out:
        out.write("\t".join([stamp(), *map(one_line, fields)]) + "\n")


def grades(at):
    """The latest grade of each id, with its time."""
    return {item: (when, kind) for when, item, kind, _ in rows(at, GRADES)}


def ungraded(logs, file=GRADES, days=None):
    """Each finding and note without a row in the file, such as a grade, with its id. days leaves out older reviews."""
    with walk(logs) as at:
        graded, found = {row[1] for row in rows(at, file)}, verdicts(at)
    return [(item, one_line(text)) for name, review in found.items() for letter, field in FIELDS.items()
            for n, text in enumerate(review[field], 1) if (item := f"{name}#{letter}{n}") not in graded
            and (not days or review["reviewed_at"] >= now() - timedelta(days=days))]


def topics(at):
    """Each topic by its name, in the order they came up: its id, its proposed line, and two times for each PR: when the
    topic first got a comment on it, and when a review made the newest one."""
    found, reviews = {}, verdicts(at)
    for when, item, name, line in rows(at, TOPICS):
        pr, made = int(item[2:].split("-")[0]), reviews.get(item.split("#")[0], {}).get("reviewed_at", when)
        times = found.setdefault(name, (f"t{len(found) + 1}", line, {}))[2].setdefault(pr, [when, made])
        times[1] = max(times[1], made)
    return found


def choices(at):
    """Each numbered item under ## Choices in the report of a PR that a run opened: the PR's time, the item's id and its
    text, newest PR first. A later launch of an issue replaces its report, so only the issue's last PR counts."""
    opened, found = {}, []
    for name in filter(re.compile(r"autopilot-.*\.tsv").fullmatch, os.listdir(at.fd)):
        for row in filter(None, map(OPENED.fullmatch, at.read(name).splitlines())):
            opened[row[3]] = max(opened.get(row[3], ()), (moment(row[1]), int(row[2])))
    for issue, (when, pr) in sorted(opened.items(), key=lambda item: item[1], reverse=True):
        with suppress(FileNotFoundError):
            section = "".join(CHOICES.findall(at.read(f"{issue}.result.md")))
            found += [(when, f"pr{pr}#c{n}", " ".join(text.split()))
                      for n, text in enumerate(re.split(r"(?m)^\d+[.)][ \t]", section)[1:], 1)]
    return found


def lessons(at):
    """A line for each choice of the last seven days, and one for each topic with comments on two PRs, but none for an
    answered one. A topic that the owner skipped comes back after a newer comment on a PR that it did not have then."""
    answers = {item: (when, kind) for when, item, kind, _ in rows(at, ANSWERS)}
    made = [f"{item}\t{text}" for when, item, text in choices(at)
            if item not in answers and when >= now() - timedelta(days=7)]
    return made, [f"{item}\t{name} | {', '.join(f'#{pr}' for pr in sorted(prs))} | {line}"
                  for name, (item, line, prs) in topics(at).items() if len(prs) > 1 and (item not in answers or (
                      answers[item][1] == "skip" and any(min(times) > answers[item][0] for times in prs.values())))]


def answer(logs, item, kind, issue):
    with walk(logs) as at:
        topic = item in {found[0] for found in topics(at).values()}
        if not topic and item not in {choice[1] for choice in choices(at)}:
            raise ValueError(f"no choice or topic {item} in {logs}")
        if topic and kind not in ("always", "skip"):
            raise ValueError(f"{item} is a topic, which takes only always or skip")
        if kind in ("change", "always") and not issue:
            raise ValueError(f"{kind} needs --issue, the issue that makes the change or adds the rule")
        append(at, ANSWERS, item, kind, issue or "")


def grade(logs, item, kind, why):
    match = ITEM.fullmatch(item)
    with walk(logs) as at, at.folder(REVIEWS) as reviews:
        if not match or match[1] not in kept(reviews) or int(match[3]) > len(
                load(reviews, match[1])[FIELDS[match[2]]]):
            raise ValueError(f"no finding or note {item} in {Path(logs) / REVIEWS}")
        append(at, GRADES, item, kind, why)


def escape(logs, pr, text, check):
    if not text.strip():
        raise ValueError("--text is empty")
    with walk(logs) as at:
        append(at, ESCAPES, pr, check or "", text)


def eval_line(report):
    """The counts of an eval's report. Its cases without a valid verdict count in neither total."""
    line = (f"caught {report['caught']}/{report['flaws']}, "
            f"false alarms {report['false_alarms']}/{report['controls']}")
    return line + (f", errors {report['errors']}" if report["errors"] else "")


def latest(at):
    """The newest eval report in the open logs folder, or None. Of two with the same time, the later run of the day is
    newer. An empty file is an eval that stored no report, and an entry that is not a regular file is no eval."""
    found = []
    for name in os.listdir(at.fd):
        match = EVAL.fullmatch(name)
        if match and (entry := at.entry(name)) and stat.S_ISREG(entry.st_mode) and entry.st_size:
            try:
                report = json.loads(at.read(name))
                if not isinstance(report, dict) or not all(
                        type(report.get(key)) is int and report[key] >= 0 for key in EVAL_COUNTS):
                    raise ValueError("it needs a whole number for each of " + ", ".join(EVAL_COUNTS))
                report["ran_at"] = moment(report["ran_at"])
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError(f"{at.path / name}: invalid eval report: {exc}") from exc
            found.append((report["ran_at"], int(match[1] or 1), report))
    return max(found, key=lambda item: item[:2])[2] if found else None


def latest_eval(logs):
    """The newest eval report in the logs folder, or None. A missing logs folder holds none."""
    try:
        with walk(logs) as at:
            return latest(at)
    except FileNotFoundError:
        return None


def summary(logs, days=7):
    """One line that counts the reviews, their findings and notes, the latest grades and the escapes that the last
    days recorded, what lessons() finds, if anything, and the counts of the latest eval, whatever its age."""
    since = now() - timedelta(days=days)
    with walk(logs) as at:
        found, graded, escaped, evaluated = verdicts(at), grades(at), rows(at, ESCAPES), latest(at)
        made, repeated = lessons(at)
    recent = [review for review in found.values() if review["reviewed_at"] >= since]
    kinds = Counter(kind for when, kind in graded.values() if when >= since)
    escapes = sum(when >= since for when, *_ in escaped)
    findings, notes = (sum(len(review[field]) for review in recent) for field in FIELDS.values())
    line = (f"Last {days} days: reviews {len(recent)}, findings {findings}, notes {notes}, grades "
            + " / ".join(f"{kind} {kinds[kind]}" for kind in KINDS) + f", escapes {escapes}")
    if made or repeated:
        line += f", open choices {len(made)}, open topics {len(repeated)}"
    if evaluated:
        line += f"; latest eval {evaluated['ran_at'].date()}: {eval_line(evaluated)}"
    return line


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
    commands.add_parser("lessons", help="the choices and the repeated topics without an answer")
    answered = commands.add_parser("answer", help="store the owner's answer to a choice or a topic")
    answered.add_argument("id", help="pr<N>#c<n> for a choice or t<n> for a topic")
    answered.add_argument("kind", choices=("keep", "change", "always", "skip"))
    answered.add_argument("--issue", type=positive, help="the issue that makes the change or adds the rule")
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
        elif args.command == "answer":
            answer(logs, args.id, args.kind, args.issue)
        elif args.command == "lessons":
            with walk(logs) as at:
                made, repeated = lessons(at)
            for line in made[:10] + [f"{len(made) - 10} more choices"] * (len(made) > 10) + repeated:
                print(line)
        else:
            print(summary(logs, args.days))
    except (OSError, OverflowError, ValueError) as exc:  # OverflowError: --days beyond the calendar
        print(f"review_grade: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
