"""Review a PR head with Codex or Claude, and parse the verdict. review_eval.py runs the same review on its cases."""
import json
import re
import subprocess
from contextlib import ExitStack
from pathlib import Path

from autopilot_github import Stale, run, tags
from new_hub import INVALID_REVIEW_LABELS
import review_grade
import review_lens
import run_workers as launcher
from setup_codex_home import REVIEW_PROFILE


VERDICT_SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["approve", "changes"]},
        "findings": {"type": "array"},
    },
    "required": ["verdict", "findings"],
}
# A review with a lens asks for text findings and for optional text notes.
LENS_VERDICT_SCHEMA = {**VERDICT_SCHEMA, "properties": {
    **VERDICT_SCHEMA["properties"],
    "findings": {"type": "array", "items": {"type": "string"}},
    "notes": {"type": "array", "items": {"type": "string"}},
}}
REVIEW_DIFF_MAX_BYTES = 200_000
REVIEW_DIFF_MAX_LINE = 10_000


def parse_review(raw, reviewer, lens=None):
    """The reviewer's verdict. With a lens, a repeated field is invalid, and apply_lens can only make it stricter."""
    def reject_constant(token):
        raise ValueError(f"{token} is not a JSON number")

    def unique_fields(pairs):
        # json.loads keeps the last copy of a repeated field. An earlier copy could hide a finding from apply_lens.
        seen = set()
        for key, _ in pairs:
            if key in seen:
                raise ValueError(f"invalid reviewer {key}: a lens review repeats it")
            seen.add(key)
        return dict(pairs)

    options = {"parse_constant": reject_constant, "object_pairs_hook": unique_fields if lens else None}
    comments = []
    if reviewer == "claude":
        result = json.loads(raw, **options)
        if not isinstance(result, dict) or result.get("is_error") or "structured_output" not in result:
            raise ValueError("Claude returned no successful structured output")
        review = result["structured_output"]
    else:
        # Codex renders overall_explanation and then appends its native findings under a heading
        # whose wording varies ("Review comment:", "Full review comments:"). No line of the JSON
        # verdict can end in "comments:", so the first such line starts the comments.
        body, *comments = re.split(r"(?im)^[^\n]*comments?:[ \t]*\r?\n", raw, maxsplit=1)
        block = re.fullmatch(r"```json[ \t]*\r?\n(.*?)\r?\n```", body.strip(), re.DOTALL)
        review = json.loads(block[1] if block else body, **options)

    if not isinstance(review, dict):
        raise ValueError("review must be an object")
    types = {"string": str, "array": list}
    for key in VERDICT_SCHEMA["required"]:
        field = VERDICT_SCHEMA["properties"][key]
        value = review.get(key)
        if not isinstance(value, types[field["type"]]) or ("enum" in field and value not in field["enum"]):
            raise ValueError(f"invalid reviewer {key}")
    if comments:
        review["verdict"] = "changes"
        review["findings"].append(comments[0].strip())
    return apply_lens(review) if lens else review


def review_diff(wt):
    diff = run(["git", "diff", "--no-color", "--no-ext-diff", "--no-textconv", "--submodule=short",
                "--ignore-submodules=none", "main...HEAD", "--"], cwd=wt, text=False).stdout
    sections = []
    for raw in re.split(rb"(?m)^(?=diff --git )", diff):
        binary = re.search(rb"(?m)^Binary files .* differ$", raw)
        if not binary and len(raw) <= REVIEW_DIFF_MAX_BYTES:
            text = raw.decode(errors="replace")
            if max(map(len, text.split("\n"))) <= REVIEW_DIFF_MAX_LINE:
                sections.append(text)
                continue
        header = raw.partition(b"\n@@")[0].decode(errors="replace").rstrip("\n")
        old, new = re.search(r"(?m)^index ([0-9a-f]+)\.\.([0-9a-f]+)", header).groups()
        deleted = not new.strip("0")
        blob = old if deleted else new
        lines, where = "N/A (binary)", "the file"
        if binary and not deleted:
            size = int(run(["git", "cat-file", "-s", blob], cwd=wt).stdout)
        else:
            data = run(["git", "cat-file", "blob", blob], cwd=wt, text=False).stdout
            size = len(data)
            if not binary:
                # Count "\n" boundaries in place: splitting a large generated file allocates every line.
                count = data.count(b"\n") + (data[-1:] not in (b"", b"\n"))
                lines = f"{count:,}"
            if deleted:
                copy = wt / ".git" / "autopilot-review-deleted" / blob
                copy.parent.mkdir(exist_ok=True)
                copy.write_bytes(data)
                where = f"the deleted file at {copy}"
        sections.append(f"{header}\n(Diff body left out of this prompt. File size {size:,} bytes, "
                        f"line count {lines}. Read {where} if you need it.)\n")
    return "".join(sections)


def lens_prompt(lens):
    """The review instructions that a lens with checks adds before the issue.

    With the blocking bar "all", the default, they are the instructions of a lens before the bar, byte for byte.
    """
    first = {level: next((c.id for c in lens.checks if c.level == level), None) for level in review_lens.LEVELS}
    contract = lens.blocking == "contract"
    bar = ", and its blocking bar is contract" if contract else ""
    lines = [f"Apply this review lens from main. Its mode is {lens.mode}{bar}.", f"Judge: {lens.judge}", "Checks:",
             *(f"- {c.id} [{c.level}] {c.text}" for c in lens.checks)]
    if lens.ignore:
        lines += ["Ignore:", *(f"- {item}" for item in lens.ignore)]
    lines += ["Rules:", *(contract_rules if contract else all_rules)(lens, first),
              "- An item under Ignore is never a finding or a note.",
              "- Each finding and each note is a plain string. Any finding requests changes. "
              "Notes never change the verdict."]
    return "\n".join(lines) + "\n\n"


def contract_rules(lens, first):
    """The rules of the contract bar: only an unmet Done check item, or a failed [required] check in block mode, is a
    finding. They change only what the reviewer is asked: apply_lens still makes any finding request changes, and no
    code reads the "Done <n>:" that they ask for.

    A Done check item holds as its words and its named tests read. On PR #139, each finding stretched an item to a
    case that it did not name, such as a second origin URL where the item said "the URL".
    """
    required = lens.mode == "block" and first["required"]
    lines = ["- The blocking bar is contract. A finding is only an unmet Done check item" +
             (", or a [required] check that the change fails." if required else "."),
             "- Judge a Done check item by its own words and the tests it names.",
             "- An input, setup or format that the item does not name is an edge case, so it is a note.",
             '- A finding about a Done check item starts with "Done <n>:", where n is the item number, and quotes the '
             "words of the item that the change fails.",
             "- An unmet Done check item is a finding without a lens check id, also when it repeats a lens check."]
    if required:
        lines.append("- A [required] check that the change fails is a finding that starts with the check id and a "
                     f'colon, for example "{first["required"]}: ...".')
    kinds = ["other bugs", "style", "edge cases"]
    if lens.mode == "shadow":
        kinds.append("failed [required] or [advice] checks, as the mode is shadow")
    elif first["advice"]:
        kinds.append("failed [advice] checks")
    example = first["advice"] if lens.mode == "block" and first["advice"] else lens.checks[0].id
    lines.append(f"- Every other problem is a note, never a finding: {', '.join(kinds[:-1])}, and {kinds[-1]}. "
                 "Put each note only in the notes list, with a short reason. A note about a lens check starts with "
                 f'the check id and a colon, for example "{example}: ...".')
    return lines


def all_rules(lens, first):
    """The rules of the bar "all", the rules of a lens before the bar: any problem can be a finding."""
    lines = ["- An unmet Done check item is always a finding, as without the lens. Write it without a lens "
             "check id, also when it repeats a lens check. The rules below cover the other lens problems."]
    if lens.mode == "shadow":
        lines.append("- The mode is shadow, so a lens problem is a note that starts with the check id and a colon, "
                     f'for example "{lens.checks[0].id}: ...".')
    else:
        if first["required"]:
            lines.append("- A [required] check that the change fails is a finding that starts with the check id and "
                         f'a colon, for example "{first["required"]}: ...".')
        if first["advice"]:
            lines.append("- A problem with an [advice] check is a note that starts with the check id and a colon, "
                         f'for example "{first["advice"]}: ...".')
    return lines


def apply_lens(review):
    """Check a lens review's strings, and make its verdict stricter, never looser.

    Each finding stays a finding, and the fix round reads only the findings. Any finding requests changes, even if the
    reviewer approved. The rule reads no check id, so neither the mode nor the format of a finding can get around it.
    Notes never change the verdict.
    """
    notes = review.get("notes", [])
    for key, value in (("findings", review["findings"]), ("notes", notes)):
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise ValueError(f"invalid reviewer {key}: a lens review needs a list of strings")
    return {**review, "verdict": "changes" if review["findings"] else review["verdict"], "notes": notes}


def codex_review_cmd(instruction, result):
    """The Codex reviewer, under the worker home's read-only review profile.

    A review reads PR content that workers wrote. Under -s read-only it could read the credential stores and quote
    them in the review that autopilot posts on the PR, so no -s: it would make Codex ignore the profile.
    The pinned Codex CLI makes --base and a positional prompt mutually exclusive, so the prompt is in a file.
    With project_doc_max_bytes=0, Codex loads no AGENTS.md, so the PR's copy cannot instruct its own reviewer.
    """
    return ["codex", "exec", "review", "--base", "main", "--ephemeral",
            "-c", f"default_permissions={json.dumps(REVIEW_PROFILE)}", "-c", "project_doc_max_bytes=0",
            "-c", "developer_instructions=" + json.dumps(f"Follow the review instructions in {instruction}"),
            "-o", str(result)]


def main_lens(wt, invalid):
    """The lens with checks on the review clone's main, or None to review as without a lens.

    The reviewed head cannot change the lens that reviews it: the clone's main is main's tip, which autopilot's checkout
    verified. An invalid lens does not stop the review, which runs without it: invalid(why) reports it. A Git failure
    does stop it: git cat-file fails alike for a missing path and an unreadable object, so only an empty ls-tree means
    that main has no lens.
    """
    listed = run(["git", "ls-tree", "main", "--", review_lens.PATH], cwd=wt).stdout
    if not listed:  # main has no lens. An empty one is invalid: the parser reports its missing sections.
        return None
    _, kind, oid = listed.partition("\t")[0].split()
    try:
        if kind != "blob":
            raise ValueError(f"it is a {kind}, not a file")
        lens = review_lens.parse_lens(run(["git", "cat-file", "blob", oid], cwd=wt, text=False).stdout.decode())
    except ValueError as exc:
        invalid(f"reviewing without the invalid {review_lens.PATH} on main: {exc}")
        return None
    return lens if lens.checks else None


def run_review(wt, scratch, reviewer, repo, head, issue, lens, *, ready=None, invalid=None, out=None):
    """Review the diff from main to head in the clone wt against the issue and the lens, and return the parsed verdict.

    The reviewer runs under its worker home in a run slot, with the empty GitHub settings folder scratch/gh. repo is the
    source checkout. ready() runs once the reviewer has its slot and both folders passed their checks. invalid() runs
    once the slot is free, when the reviewer fails or returns an invalid verdict, and then the error goes on. The
    reviewer's raw output goes to out, by default stdout.
    """
    schema = json.dumps(LENS_VERDICT_SCHEMA if lens else VERDICT_SCHEMA)
    prompt = (f"Review the diff from main to {head} against the Done check in this issue. "
              f"Return a verdict matching this JSON schema: {schema}. "
              "Request changes for unmet requirements.\n\n"
              f"{lens_prompt(lens) if lens else ''}"
              f"Issue #{issue['number']}: {issue['title']}\n{issue['body']}")
    if reviewer == "claude":
        diff = review_diff(wt)
        # The PR's checkout must not supply settings or hooks, so load only the worker home's.
        cmd = ["claude", "-p", "--safe-mode", "--strict-mcp-config", "--no-session-persistence",
               "--setting-sources", "user", "--tools", "Read,Grep,Glob", "--output-format", "json",
               "--json-schema", schema]
        input_args = {"input": f"{prompt}\n\nDiff:\n{diff}"}
    else:
        instruction = wt / ".git" / "autopilot-review-instructions.txt"
        instruction.write_text(prompt + "\nIn the native Codex review format, put the verdict JSON "
                               "alone in overall_explanation.", encoding="utf-8")
        result = scratch / "verdict.json"
        cmd = codex_review_cmd(instruction, result)
        input_args = {"stdin": subprocess.DEVNULL}
    with ExitStack() as slot:
        # The home can change while the review waits for a slot.
        fds, env = slot.enter_context(launcher.run_slot(scratch / "gh", reviewer))
        # The coordinator fetches in the review's checkout and in the source checkout.
        launcher.ENGINES[reviewer].folder_ready(wt, Path(repo))
        if ready:
            ready()
        try:
            try:
                completed = run(cmd, cwd=wt, env=env, timeout=launcher.TIMEOUT_S, pass_fds=fds, **input_args)
            finally:
                # Free the slot and then the run's temp folder when the reviewer exits. Recording an invalid
                # verdict makes GitHub requests, and other hubs share the slots.
                slot.close()
            raw = completed.stdout if reviewer == "claude" else result.read_text(encoding="utf-8")
            print(raw, file=out, flush=True)
            return parse_review(raw, reviewer, lens)
        except (OSError, subprocess.SubprocessError, ValueError):
            if invalid:
                invalid()
            raise


class ReviewStep:
    def review(self, wt, scratch):
        lens = main_lens(wt, lambda why: self.record("lens", why))

        def ready():
            # The PR can change while the review waits for a slot.
            _, current = self.live()
            if INVALID_REVIEW_LABELS[-1] in tags(current):
                raise Stale("two invalid reviews already recorded")

        def invalid():
            if self.record_attempt(INVALID_REVIEW_LABELS) == INVALID_REVIEW_LABELS[-1]:
                self.escalate(INVALID_REVIEW_LABELS)

        verdict = run_review(wt, scratch, self.reviewer, self.repo, self.pr["headRefOid"], self.issue, lens,
                             ready=ready, invalid=invalid)
        self.keep(verdict, lens)
        if lens and verdict["notes"]:
            self.record("notes", " | ".join(verdict["notes"]))
        return verdict

    def keep(self, verdict, lens):
        """Store the parsed verdict, for review_grade.py, in the file that the review row named. Without a lens, the
        reviewer was asked for no notes, so none are kept. A failure to store it changes nothing that the verdict
        does: a failure row reports it, and the review row's record() reported a file it could not reserve."""
        if not self.kept:
            return
        try:
            review_grade.store(self.kept, {
                "repository": self.remote, "pr": self.pr["number"], "issue": self.issue["number"],
                "head": self.pr["headRefOid"], "reviewer": self.reviewer, "verdict": verdict["verdict"],
                "findings": verdict["findings"], "notes": verdict["notes"] if lens else [],
                "lens_mode": lens.mode if lens else None,
                "lens_checks": [check.id for check in lens.checks] if lens else []})
        except (OSError, ValueError) as exc:
            self.unkept("storing the verdict", exc, self.kept)
