"""Parse a review lens: who judges the work in the real world, which checks they apply, and where the checks come from.

A product repository keeps its lens at .github/review-lens.md. The coordinator plans Done items from it, and the
autopilot reviewer applies it. `python3 workers/review_lens.py FILE` prints OK or each error.
"""
import re
import sys
from dataclasses import dataclass
from pathlib import Path

PATH = ".github/review-lens.md"
SECTIONS = ("Mode", "Judge", "Checks", "Ignore", "Sources")
# The optional section directly after ## Mode. With "contract", only the Done check and, in block mode, the [required]
# checks make findings. A lens without it works as "all", as before the section.
BLOCKING = "Blocking"
BARS = ("all", "contract")
MODES = ("shadow", "block")
LEVELS = ("required", "advice")
PRIVATE = "private copy in the hub"
JUDGE_PLACEHOLDER = "Replace this line with one sentence about who judges this work in the real world."
CHECK = re.compile(r"- (L[1-9]\d*) \[([^\]]*)\] ((?:(?!\(source:).)+) \(source: ([^()]+)\)")
NESTED = re.compile(r"\s+(?:[-*+]|\d+[.)])(?:\s|$)")
SOURCE = re.compile(rf"- (R[1-9]\d*) (.+): ({re.escape(PRIVATE)}|\S+); license: (.+?); used for: (.+)")


@dataclass(frozen=True)
class Check:
    id: str
    level: str
    text: str
    sources: tuple


@dataclass(frozen=True)
class Source:
    id: str
    title: str
    link: str
    license: str
    used_for: str


@dataclass(frozen=True)
class Lens:
    mode: str
    blocking: str
    judge: str
    checks: tuple
    ignore: tuple
    sources: tuple


class LensError(ValueError):
    def __init__(self, errors):
        super().__init__("; ".join(errors))
        self.errors = errors


def items(name, body, errors):
    """The section's list items. An indented line continues the item above it, unless it starts a list item."""
    found = []
    for line in body.splitlines():
        if line.startswith("- "):
            found.append(line.strip())
        elif NESTED.match(line):
            errors.append(f"## {name}: indented list item {line.strip()!r}; start each item at the start of its line")
        elif line.strip() and line[0].isspace() and found:
            found[-1] += " " + line.strip()
        elif line.strip():
            errors.append(f"## {name}: expected list items, got {line.strip()!r}")
    return found


def parse_lens(text):
    """Return the Lens in text, or raise LensError, a ValueError, with every error found.

    A comment is removed only if it fills its lines: it starts a line, and its first "-->" ends a line. So a check can
    quote "<!--" or "-->". A comment that shares a line with other text stays text.
    "\r\n" and a lone "\r" end a line, as in the CLI's file read, so the CLI and autopilot accept the same lenses.
    """
    text = re.sub(r"(?ms)^<!--(?:(?!-->).)*-->[ \t]*$", "", re.sub(r"\r\n?", "\n", text))
    parts = re.split(r"(?m)^## +(.*?)[ \t]*$", text)
    names, bodies = parts[1::2], parts[2::2]
    # A lens without ## Blocking gets the error of a lens before the section.
    expected = (SECTIONS[0], BLOCKING, *SECTIONS[1:]) if BLOCKING in names else SECTIONS
    if tuple(names) != expected:
        raise LensError(["expected the sections " + ", ".join(f"## {name}" for name in expected) +
                         " in this order, got " + (", ".join(names) or "none")])
    body = dict(zip(names, bodies))
    errors, ids = [], set()

    def new_id(item_id):
        if item_id in ids:
            errors.append(f"duplicate id {item_id}")
        ids.add(item_id)

    mode = body["Mode"].split()
    if len(mode) != 1:
        errors.append("## Mode needs one line: shadow or block")
    elif mode[0] not in MODES:
        errors.append(f"unknown mode {mode[0]!r}; use shadow or block")
    bar = body.get(BLOCKING, BARS[0]).split()
    if len(bar) != 1:
        errors.append("## Blocking needs one line: all or contract")
    elif bar[0] not in BARS:
        errors.append(f"unknown blocking bar {bar[0]!r}; use all or contract")
    judge = " ".join(body["Judge"].split())

    source_errors, sources = [], []
    for item in items("Sources", body["Sources"], source_errors):
        match = SOURCE.fullmatch(item)
        if not match:
            source_errors.append(f"## Sources: expected '- R<n> <title>: <link, or \"{PRIVATE}\">; license: <text>; "
                                 f"used for: <text>', got {item!r}")
            continue
        source = Source(*(field.strip() for field in match.groups()))
        # A scheme takes any letter case, in ASCII only: Unicode rules would fold the long s in "httpſ" to "s".
        if source.link != PRIVATE and not re.fullmatch(r"(?ai:https?)://\S+", source.link):
            source_errors.append(f"{source.id} link must be an http(s) URL or {PRIVATE!r}, got {source.link!r}")
        source_errors += [f"{source.id} has a blank {name}" for name in ("title", "license")
                          if not getattr(source, name)]
        sources.append(source)
    listed = {source.id for source in sources}

    checks = []
    for item in items("Checks", body["Checks"], errors):
        match = CHECK.fullmatch(item)
        if not match:
            errors.append(f"## Checks: expected '- L<n> [required] <check> (source: R<n>)' or [advice], got {item!r}")
            continue
        check_id, level, check, cited = match.groups()
        check = check.strip()
        new_id(check_id)
        if level not in LEVELS:
            errors.append(f"{check_id} has level {level!r}; use required or advice")
        if not check:
            errors.append(f"{check_id} has a blank check text")
        cited = tuple(source.strip() for source in cited.split(","))
        for source in cited:
            if not re.fullmatch(r"R[1-9]\d*", source):
                errors.append(f"{check_id} cites {source!r}; use source ids such as R1")
            elif source not in listed:
                errors.append(f"{check_id} cites {source}, which ## Sources does not list")
        checks.append(Check(check_id, level, check, cited))
    if checks and judge in ("", JUDGE_PLACEHOLDER):
        errors.append("## Judge still holds the template's placeholder" if judge else "## Judge is empty")

    ignore = [item[2:] for item in items("Ignore", body["Ignore"], errors)]
    for source in sources:
        new_id(source.id)
    errors += source_errors
    if errors:
        raise LensError(errors)
    return Lens(mode[0], bar[0], judge, tuple(checks), tuple(ignore), tuple(sources))


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print("usage: review_lens.py FILE", file=sys.stderr)
        return 2
    try:
        parse_lens(Path(args[0]).read_text(encoding="utf-8"))
    except LensError as exc:
        print("\n".join(exc.errors))
        return 1
    except (OSError, ValueError) as exc:
        print(exc)
        return 1
    print("OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
