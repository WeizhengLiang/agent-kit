"""Measure what the autopilot reviewer catches: review changes with planted flaws and clean changes, and count.

A product repository keeps each case in .github/review-cases/<id>/, with synthetic data only:

  case.toml     title, issue (the issue body that the reviewer gets), expect ("changes" for a planted flaw, "approve"
                for a clean control), checks (the lens check ids that the flaw breaks, can be empty) and optional keywords
  change.patch  the change, which git apply applies to main

Usage: review_eval.py --repo CHECKOUT [--reviewer codex|claude] [--case ID]

The cases come from the checkout's files. Each case gets a clone of main like autopilot's review clone, with its patch
committed on a local branch. The clone's files leave out the cases, which name what the reviewer should find, but git
in the clone can still show them from main. The reviewer gets autopilot's review command and prompt, with the lens on
main, in a run slot. Every case reviews against the main that the first case's clone read. The eval makes no GitHub
write: no label, comment, push or PR. Its clones of main are its only reads from GitHub.

A flaw case is caught when the verdict requests changes or, in shadow mode, when a note cites one of its check ids. A
finding or a note must also show the flaw: cite one of its check ids or, for a case without check ids, contain one of
its keywords in any letter case. A control case is a false alarm when the verdict requests changes. A case without a
valid verdict is an error and counts in neither total.

It prints `caught X/Y, false alarms A/B` and a line for each lens check id, and stores the report in
<repo>-wt/logs/review-eval-<date>.json. review_grade.py summary and the daily report show the latest one.
"""
import argparse
import io
import json
import re
import sys
import tempfile
import tomllib
from pathlib import Path

from autopilot_github import ERRORS, run
from autopilot_job import clone_main
import autopilot_review
from new_hub import detail, owned_repo, worktree_root
import review_grade
import run_workers as launcher

CASES = ".github/review-cases"
FIELDS = ("title", "issue", "expect", "checks", "keywords")
CHECK_ID = re.compile(r"L[1-9]\d*")
# The reviewer has no GitHub access, so the issue number in its prompt and branch names no real issue.
NUMBER = 1
# The commit of a case's patch in its clone. The owner's settings can ask for a signing key or a hook that it needs not.
COMMIT = ["git", "-c", "user.name=agent-kit", "-c", "user.email=agent-kit@localhost", "-c", "commit.gpgsign=false",
          "commit", "--quiet", "--no-verify"]


def load_case(folder):
    """The case in folder, or raise ValueError with each error found."""
    path = folder / "case.toml"
    try:
        case = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:  # TOMLDecodeError and UnicodeDecodeError are ValueErrors
        raise ValueError(f"cannot read {path}: {exc}") from exc
    case.setdefault("keywords", [])
    errors = [f"unknown field {key}" for key in case if key not in FIELDS]
    errors += [f"{key} must be text that is not blank" for key in ("title", "issue")
               if not isinstance(case.get(key), str) or not case[key].strip()]
    if case.get("expect") not in ("changes", "approve"):
        errors.append('expect must be "changes" or "approve"')
    checks, keywords = case.get("checks"), case["keywords"]
    if not isinstance(checks, list) or not all(isinstance(c, str) and CHECK_ID.fullmatch(c) for c in checks):
        errors.append("checks must be a list of lens check ids such as L1")
    elif not isinstance(keywords, list) or not all(isinstance(word, str) and word.strip() for word in keywords):
        errors.append("keywords must be a list of texts that are not blank")
    elif case.get("expect") == "changes" and not (checks or keywords):
        errors.append("a flaw case needs checks or keywords that a finding or note must show")
    elif case.get("expect") == "approve" and (checks or keywords):
        errors.append("a control case has no flaw, so it takes no checks or keywords")
    patch = folder / "change.patch"
    if not patch.is_file() or not patch.stat().st_size:
        errors.append("change.patch is missing or empty")
    if errors:
        raise ValueError("; ".join(errors))
    return {"id": folder.name, **case, "patch": patch}


def load_cases(repo, only=None):
    """The checkout's cases by id, or only the case only. Raise ValueError with each error of each case, before any
    review spends a run."""
    folder = Path(repo) / CASES
    ids = sorted(p.name for p in folder.iterdir() if p.is_dir()) if folder.is_dir() else []
    if not ids:
        raise ValueError(f"{folder} holds no cases")
    if only is not None:
        if only not in ids:
            raise ValueError(f"no case {only!r} in {folder}")
        ids = [only]
    cases, errors = [], []
    for case_id in ids:
        try:
            cases.append(load_case(folder / case_id))
        except ValueError as exc:
            errors.append(f"{case_id}: {exc}")
    if errors:
        raise ValueError("; ".join(errors))
    return cases


def cites(text, check):
    return re.search(rf"\b{check}\b", text) is not None


def result(case, verdict, findings, notes, mode):
    """caught or missed for a flaw case, false alarm or clean for a control case."""
    if case["expect"] == "approve":
        return "false alarm" if verdict == "changes" else "clean"
    texts = [item if isinstance(item, str) else json.dumps(item, ensure_ascii=False) for item in findings + notes]
    if case["checks"]:
        shown = any(cites(text, check) for text in texts for check in case["checks"])
    else:
        shown = any(word.casefold() in text.casefold() for text in texts for word in case["keywords"])
    noted = mode == "shadow" and any(cites(note, check) for note in notes for check in case["checks"])
    return "caught" if shown and (verdict == "changes" or noted) else "missed"


class Eval:
    def __init__(self, repo, logs, reviewer):
        self.repo, self.logs, self.reviewer = repo, logs, reviewer
        self.main = ""  # the commit of main that every case reviews against: the first case's clone reads it
        self.lens, self.lens_error = None, ""

    def invalid_lens(self, why):
        self.lens_error = why

    def clone(self, scratch, case):
        """Clone main as autopilot's review does, commit the case's patch on a local branch, and return the clone, its
        head and the lens on main."""
        wt = scratch / "worktree"
        clone_main(self.repo, wt, [self.reviewer])
        main = run(["git", "rev-parse", "--verify", "main^{commit}"], cwd=wt).stdout.strip()
        if not self.main:
            self.main = main
        elif main != self.main:
            run(["git", "update-ref", "refs/heads/main", self.main], cwd=wt)
        self.lens = autopilot_review.main_lens(wt, self.invalid_lens)
        # Git's diffs of the branch still show only the patch, and git status shows nothing.
        run(["git", "sparse-checkout", "set", "--no-cone", "/*", f"!/{CASES}/"], cwd=wt)
        run(["git", "checkout", "--quiet", "-b", f"{NUMBER}-{launcher.slug(case['title']) or 'change'}", "main"],
            cwd=wt)
        run(["git", "apply", "--index", str(case["patch"])], cwd=wt)
        run([*COMMIT, "-m", case["title"]], cwd=wt)
        return wt, run(["git", "rev-parse", "HEAD"], cwd=wt).stdout.strip(), self.lens

    def review(self, case):
        """The case's record: the verdict and its result, or the error that kept the case from a valid verdict."""
        record = {key: case[key] for key in ("id", "title", "expect", "checks", "keywords")}
        out = io.StringIO()
        try:
            # A folder of its own in the logs folder, as autopilot gives each review.
            with tempfile.TemporaryDirectory(prefix="item-", dir=self.logs) as folder:
                scratch = Path(folder)
                wt, head, lens = self.clone(scratch, case)
                (scratch / "gh").mkdir()
                issue = {"number": NUMBER, "title": case["title"], "body": case["issue"]}
                verdict = autopilot_review.run_review(wt, scratch, self.reviewer, self.repo, head, issue, lens,
                                                      out=out)
        except launcher.HomeNotReady:  # every later case would fail alike
            raise
        except ERRORS as exc:
            return {**record, "result": "error", "error": detail(exc), "output": out.getvalue()}
        # Without a lens, the reviewer was asked for no notes, and autopilot keeps none.
        notes = verdict["notes"] if lens else []
        return {**record, "head": head, "verdict": verdict["verdict"], "findings": verdict["findings"],
                "notes": notes, "result": result(case, verdict["verdict"], verdict["findings"], notes,
                                                 lens and lens.mode),
                "output": out.getvalue()}


def summarize(remote, reviewer, ran, records):
    """The eval's report: its counts, each check's counts, and each case's record. A case without a valid verdict
    counts in neither total."""
    valid = [record for record in records if record["result"] != "error"]
    levels = {check.id: check.level for check in ran.lens.checks} if ran.lens else {}
    named = {check for record in records for check in record["checks"]} - set(levels)
    checks = []
    for check in [*levels, *sorted(named, key=lambda check: int(check[1:]))]:
        cases = [record for record in records if check in record["checks"]]
        reviewed = [record for record in cases if record["result"] != "error"]
        checks.append({"id": check, "level": levels.get(check), "cases": len(cases), "reviewed": len(reviewed),
                       "caught": sum(record["result"] == "caught" for record in reviewed)})
    return {
        "repository": remote, "reviewer": reviewer, "main": ran.main, "lens_mode": ran.lens and ran.lens.mode,
        "lens_error": ran.lens_error or None,
        "caught": sum(record["result"] == "caught" for record in valid),
        "flaws": sum(record["expect"] == "changes" for record in valid),
        "false_alarms": sum(record["result"] == "false alarm" for record in valid),
        "controls": sum(record["expect"] == "approve" for record in valid),
        "errors": len(records) - len(valid), "checks": checks, "cases": records}


def lines(report):
    yield review_grade.eval_line(report)
    for check in report["checks"]:
        level = f"[{check['level']}]" if check["level"] else "[not in the lens on main]"
        yield f"{check['id']} {level}: " + (
            f"caught {check['caught']}/{check['reviewed']}" if check["cases"] else "no case")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo", type=Path, required=True, help="the product repository's checkout in this hub")
    parser.add_argument("--reviewer", choices=("codex", "claude"), default="codex")
    parser.add_argument("--case", metavar="ID", help=f"review only the case in {CASES}/ID")
    args = parser.parse_args(argv)
    try:
        remote, repo = owned_repo(args.repo)
        logs = worktree_root(repo) / "logs"
        cases = load_cases(repo, args.case)
        logs.mkdir(parents=True, exist_ok=True)
        ran, records = Eval(repo, logs, args.reviewer), []
        for case in cases:
            records.append(ran.review(case))
            print(f"{case['id']}: {records[-1]['result']}"
                  + (f": {records[-1]['error']}" if "error" in records[-1] else ""), file=sys.stderr, flush=True)
        report = summarize(remote, args.reviewer, ran, records)
        path = review_grade.store_eval(logs, report)
    except ERRORS as exc:
        print(f"review_eval: {detail(exc)}", file=sys.stderr)
        return 1
    if report["lens_error"]:
        print(f"review_eval: {report['lens_error']}", file=sys.stderr)
    print("\n".join(lines(report)))
    print(f"review_eval: stored {path}", file=sys.stderr)
    return int(bool(report["errors"]))


if __name__ == "__main__":
    sys.exit(main())
