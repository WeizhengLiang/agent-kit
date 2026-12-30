"""Review planted-flaw and clean cases with a stubbed reviewer, and count what it catches. No test calls a model."""
import dataclasses
import json
import os
import re
import shutil
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

import autopilot_review
import review_eval
import review_grade
import run_workers
from review_lens import parse_lens
from test_autopilot_review import NATIVE, codex_output
from test_new_hub import runner_hubs
from test_review_grade import deadline
from test_review_lens import LENS
from test_setup_claude_home import held_slots, local_claude_runs
from test_setup_codex_home import ready_worker_home

REAL_RUN = subprocess.run
REAL_POPEN = subprocess.Popen
ORIGIN = "https://github.com/octo/project.git"
NOW = datetime(2026, 12, 18, 12, tzinfo=timezone.utc)
SHADOW_LENS = LENS.replace("\nblock\n", "\nshadow\n")
# Synthetic data only: a made-up resume.
RESUME = """\
# Alex Sample

Senior data analyst with 6 years of experience.

- Built a sales dashboard that cut the weekly report time by 40%.
"""
ROLE_MISSING = {"title": "Add the award line", "expect": "changes", "checks": ["L1"],
                "issue": "### Done check\n1. The resume names the 2026 analytics award.\n"}
VAGUE_BULLET = {"title": "Add the forecasting bullet", "expect": "changes", "checks": [],
                "keywords": ["measured result"],
                "issue": "### Done check\n1. A bullet names the forecasting work and its measured result.\n"}
CLEAN_AWARD = {"title": "Add the award bullet", "expect": "approve", "checks": [],
               "issue": "### Done check\n1. A bullet names the 2026 analytics award.\n"}
# Each case: its case.toml fields and the resume that its patch makes.
CASES = {
    "role-missing": (ROLE_MISSING, RESUME.replace("Senior data analyst with 6 years of experience.",
                                                  "Winner of the 2026 analytics award.")),
    "vague-bullet": (VAGUE_BULLET, RESUME + "- Helped with forecasting.\n"),
    "clean-award": (CLEAN_AWARD, RESUME + "- Won the 2026 analytics award for a churn model that kept 12% more "
                                          "customers.\n"),
}


@pytest.fixture(autouse=True)
def local_claude_reviews(monkeypatch, tmp_path_factory):
    local_claude_runs(monkeypatch, tmp_path_factory.mktemp("runs"))


def careful_reviewer(diff):
    """Find a removed role line, note a bullet without a result, and approve the rest."""
    if "-Senior data analyst" in diff:
        return {"verdict": "changes", "findings": ["L1: The first screen no longer names the role."], "notes": []}
    if "+- Helped with" in diff:
        return {"verdict": "approve", "findings": [], "notes": ["L2: The forecasting bullet has no measured result."]}
    return {"verdict": "approve", "findings": [], "notes": []}


def git(cwd, *args):
    return REAL_RUN(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, check=True,
                    capture_output=True, text=True).stdout


def toml(fields):
    """JSON strings and lists of strings are TOML too."""
    return "".join(f"{key} = {json.dumps(value)}\n" for key, value in fields.items())


def cloned(cmd):
    return cmd[0] == "git" and "clone" in cmd


class Product:
    """A product checkout in the test hub, whose main holds a resume, the lens and the cases, and a local origin that
    the eval's clones read in place of GitHub. The reviewer commands answer from the diff that they would review, with
    a verdict or with raw text in place of one."""

    def __init__(self, hub, home, tmp_path, monkeypatch, lens=LENS, cases=CASES):
        self.checkout, self.origin, self.home = hub / "project", tmp_path / "origin.git", home
        self.url = ORIGIN  # the checkout's origin URL, which the clones of main read
        self.claude_home = home.parent / "claude worker home"
        self.calls, self.folders, self.spawned, self.reviews = [], [], [], []  # folders: each call's cwd
        self.reviewer = careful_reviewer
        self.before_review = self.after_review = lambda: None
        self.rewrite = lambda cmd: cmd  # what the eval's other commands run in place of what they ask
        (self.checkout / "resume.md").write_text(RESUME, encoding="utf-8")
        if lens is not None:
            (self.checkout / ".github").mkdir()
            (self.checkout / ".github/review-lens.md").write_text(lens, encoding="utf-8")
        git(self.checkout, "add", "-A")
        git(self.checkout, "commit", "-qm", "main")
        for case_id, (fields, resume) in cases.items():
            (self.checkout / "resume.md").write_text(resume, encoding="utf-8")
            patch = git(self.checkout, "diff")
            git(self.checkout, "checkout", "--", ".")
            self.case(case_id, toml(fields), patch)
        git(self.checkout, "add", "-A")
        git(self.checkout, "commit", "-qm", "the review cases", "--allow-empty")
        git(self.checkout.parent, "clone", "-q", "--bare", str(self.checkout), str(self.origin))
        self.main = git(self.checkout, "rev-parse", "main").strip()
        monkeypatch.setattr(review_grade, "now", lambda: NOW)
        monkeypatch.setattr(subprocess, "run", self.run)
        monkeypatch.setattr(subprocess, "Popen", self.popen)

    def case(self, case_id, text, patch):
        folder = self.checkout / ".github/review-cases" / case_id
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "case.toml").write_text(text, encoding="utf-8")
        (folder / "change.patch").write_text(patch, encoding="utf-8")

    def popen(self, args, *more, **kw):
        self.spawned.append([str(arg) for arg in args])
        return REAL_POPEN(args, *more, **kw)

    def run(self, cmd, **kw):
        cmd = [str(part) for part in cmd]
        self.calls.append(cmd)
        self.folders.append(kw.get("cwd") and Path(kw["cwd"]))
        if cloned(cmd):
            # The eval clones main with git's hooks off. The remote that git clone makes, whatever its name, has the
            # URL that the eval cloned, as with GitHub.
            assert cmd[:len(review_eval.GIT)] == review_eval.GIT and cmd[-2] == self.url
            cloning = REAL_RUN([*cmd[:-2], str(self.origin), cmd[-1]], **kw)
            config = str(Path(cmd[-1]) / ".git/config")
            for key in git(self.checkout, "config", "--file", config, "--name-only", "--get-regexp",
                           r"^remote\..*\.url$").split():
                git(self.checkout, "config", "--file", config, key, cmd[-2])
            return cloning
        elif cmd[:3] == ["codex", "exec", "review"] or cmd[0] == "claude":
            return self.review(cmd, **kw)
        return REAL_RUN(self.rewrite(cmd), **kw)

    def review(self, cmd, **kw):
        self.before_review()
        wt = Path(kw["cwd"])

        def read(*args):
            return REAL_RUN(["git", *args], cwd=wt, check=True, capture_output=True, text=True).stdout

        if cmd[0] == "codex":
            option = next(value for value in cmd if value.startswith("developer_instructions="))
            prompt = Path(json.loads(option.split("=", 1)[1]).split("instructions in ", 1)[1]).read_text()
        else:
            prompt = kw["input"]
        main, parent, head = read("rev-parse", "main", "HEAD^", "HEAD").split()
        seen = SimpleNamespace(
            cmd=cmd, wt=wt, env=kw["env"], prompt=prompt, diff=read("diff", "main...HEAD"), main=main, parent=parent,
            head=head, branch=read("branch", "--show-current").strip(), status=read("status", "--porcelain"),
            remotes=read("remote").split(),
            files=sorted(p.relative_to(wt).as_posix() for p in wt.rglob("*") if ".git" not in p.parts),
            slots=held_slots(self.claude_home) if cmd[0] == "claude" else None)
        self.reviews.append(seen)
        verdict = self.reviewer(seen.diff)
        self.after_review()
        if cmd[0] == "codex":
            raw = verdict if isinstance(verdict, str) else json.dumps(verdict)
            Path(cmd[cmd.index("-o") + 1]).write_text(raw, encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if isinstance(verdict, str):
            return subprocess.CompletedProcess(cmd, 0, verdict, "")
        return subprocess.CompletedProcess(cmd, 0, json.dumps({
            "type": "result", "subtype": "success", "is_error": False, "structured_output": verdict, "result": ""}), "")

    @property
    def logs(self):
        return self.checkout.parent / "project-wt" / "logs"

    def evaluate(self, capsys, *options):
        capsys.readouterr()
        code = review_eval.main(["--repo", str(self.checkout), *options])
        out, err = capsys.readouterr()
        return code, out.splitlines(), err

    def report(self, name="review-eval-2026-12-18.json"):
        return json.loads((self.logs / name).read_text(encoding="utf-8"))


@pytest.fixture
def product(runner_hubs, ready_worker_home, tmp_path, monkeypatch):
    return Product(runner_hubs[1], ready_worker_home, tmp_path, monkeypatch)


def test_eval_prints_flaws_caught_false_alarms_and_each_lens_check(product, capsys):
    """Two flaw cases and one control case: the reviewer finds the removed role, only notes the vague bullet in block
    mode, and approves the clean change."""
    code, out, err = product.evaluate(capsys)
    assert code == 0
    assert out == ["caught 1/2, false alarms 0/1", "L1 [required]: caught 1/1", "L2 [advice]: no case"]
    assert err.splitlines()[:3] == ["clean-award: clean", "role-missing: caught", "vague-bullet: missed"]
    report = product.report()
    assert {key: report[key] for key in ("repository", "reviewer", "main", "lens_mode", "lens_error", "caught",
                                         "flaws", "false_alarms", "controls", "errors")} == {
        "repository": "octo/project", "reviewer": "codex", "main": product.main, "lens_mode": "block",
        "lens_error": None, "caught": 1, "flaws": 2, "false_alarms": 0, "controls": 1, "errors": 0}
    assert report["ran_at"] == "2026-12-18T12:00:00+00:00"
    assert report["checks"] == [{"id": "L1", "level": "required", "cases": 1, "reviewed": 1, "caught": 1},
                                {"id": "L2", "level": "advice", "cases": 0, "reviewed": 0, "caught": 0}]
    cases = {case["id"]: case for case in report["cases"]}
    assert [case["id"] for case in report["cases"]] == ["clean-award", "role-missing", "vague-bullet"]
    assert {case_id: case["result"] for case_id, case in cases.items()} == {
        "clean-award": "clean", "role-missing": "caught", "vague-bullet": "missed"}
    vague = cases["vague-bullet"]
    assert vague["verdict"] == "approve" and vague["findings"] == []
    assert vague["notes"] == ["L2: The forecasting bullet has no measured result."]
    assert vague["keywords"] == ["measured result"] and vague["checks"] == [] and vague["expect"] == "changes"
    assert json.loads(vague["output"]) == careful_reviewer("+- Helped with")
    assert {case["head"] for case in report["cases"]} == {review.head for review in product.reviews}
    assert err.splitlines()[-1] == f"review_eval: stored {product.logs / 'review-eval-2026-12-18.json'}"


def test_review_grade_summary_reports_the_latest_eval(product, capsys):
    product.evaluate(capsys)
    assert review_grade.summary(product.logs) == (
        "Last 7 days: reviews 0, findings 0, notes 0, grades useful 0 / noise 0 / wrong 0, escapes 0; "
        "latest eval 2026-12-18: caught 1/2, false alarms 0/1")


@pytest.mark.parametrize("reviewer", ["codex", "claude"])
def test_eval_runs_autopilots_review_with_the_lens_on_main_in_a_run_slot(product, capsys, monkeypatch, reviewer):
    shared, slots = [], []

    def run_review(*args, **kw):
        shared.append(args[2])
        return real_review(*args, **kw)
    real_review = autopilot_review.run_review
    monkeypatch.setattr(autopilot_review, "run_review", run_review)

    def run_slot(gh_config, engine):
        slots.append(engine)
        return real_slot(gh_config, engine)
    real_slot = run_workers.run_slot
    monkeypatch.setattr(run_workers, "run_slot", run_slot)
    code, out, _ = product.evaluate(capsys, "--reviewer", reviewer, "--case", "role-missing")
    assert code == 0 and out == ["caught 1/1, false alarms 0/0", "L1 [required]: caught 1/1", "L2 [advice]: no case"]
    assert shared == slots == [reviewer]
    [seen] = product.reviews
    schema = json.dumps(autopilot_review.LENS_VERDICT_SCHEMA)
    prompt = (f"Review the diff from main to {seen.head} against the Done check in this issue. Return a verdict "
              f"matching this JSON schema: {schema}. Request changes for unmet requirements.\n\n"
              + autopilot_review.lens_prompt(parse_lens(LENS))
              + f"Issue #1: {ROLE_MISSING['title']}\n{ROLE_MISSING['issue']}")
    if reviewer == "codex":
        assert seen.prompt == prompt + ("\nIn the native Codex review format, put the verdict JSON alone in "
                                        "overall_explanation.")
        instruction = seen.wt / ".git/autopilot-review-instructions.txt"
        assert seen.cmd == autopilot_review.codex_review_cmd(instruction, Path(seen.cmd[seen.cmd.index("-o") + 1]))
        assert seen.slots is None
    else:
        assert seen.prompt == f"{prompt}\n\nDiff:\n{seen.diff}"
        assert seen.cmd[seen.cmd.index("--json-schema") + 1] == schema
        assert seen.slots == 1  # the review held a Claude run slot while it ran
    # Like autopilot's, the clone is a folder of its own in the logs folder, and it goes once its review ends.
    assert seen.wt.name == "worktree" and seen.wt.parent.name.startswith("item-")
    assert seen.wt.parent.parent == product.logs and not seen.wt.parent.exists()


def test_eval_makes_no_github_write(product, capsys, monkeypatch):
    """No label, comment, push or PR: no gh command runs, git pushes nothing, and the reviewer gets no GitHub login.
    The clones of main read origin, which is a local folder here."""
    monkeypatch.setenv("GH_TOKEN", "owner")
    monkeypatch.setenv("GITHUB_TOKEN", "owner")

    def refs(folder):
        return git(folder, "for-each-ref", "--format=%(refname) %(objectname)")
    before = refs(product.origin), refs(product.checkout)
    assert product.evaluate(capsys)[0] == 0 and len(product.reviews) == 3
    assert product.spawned and not [args for args in product.spawned if Path(args[0]).name == "gh"]
    assert not [args for args in product.spawned if Path(args[0]).name == "git" and {"push", "send-pack"} & set(args)]
    assert all("GH_TOKEN" not in seen.env and "GITHUB_TOKEN" not in seen.env for seen in product.reviews)
    assert all(Path(seen.env["GH_CONFIG_DIR"]).parent == seen.wt.parent for seen in product.reviews)
    assert (refs(product.origin), refs(product.checkout)) == before


# The hooks that a clone, a checkout, an apply to the index or a commit with --no-verify can run, and push's.
HOOKED = ("post-checkout", "reference-transaction", "post-index-change", "pre-commit", "prepare-commit-msg",
          "commit-msg", "post-commit", "pre-auto-gc", "post-merge", "post-rewrite", "pre-push")


def git_version():
    out = REAL_RUN(["git", "--version"], check=True, capture_output=True, text=True).stdout
    return tuple(int(part) for part in re.match(r"git version (\d+)\.(\d+)", out).groups())


# Git runs the hooks that settings name as hook.<name>.command from 2.54 on.
CONFIGURED_HOOKS = git_version() >= (2, 54)


def add_settings(monkeypatch, where, settings):
    """Add Git settings to the owner's global settings or to the environment."""
    if where == "environment":
        monkeypatch.setenv("GIT_CONFIG_COUNT", str(len(settings)))
        for n, (key, value) in enumerate(settings):
            monkeypatch.setenv(f"GIT_CONFIG_KEY_{n}", key)
            monkeypatch.setenv(f"GIT_CONFIG_VALUE_{n}", value)
    else:
        home = Path.home()
        home.mkdir(parents=True, exist_ok=True)
        for key, value in settings:
            git(home, "config", "--file", str(home / ".gitconfig"), "--add", key, value)


def hook_settings(name, ran, events=HOOKED):
    """The settings of a hook named name that writes its name to ran on each of the events."""
    return [(f"hook.{name}.command", f'echo {name} >> "{ran}"'), *((f"hook.{name}.event", event) for event in events)]


@pytest.mark.parametrize("where", ["global settings", "environment"])
def test_the_eval_prepares_each_clone_with_no_git_hook(product, capsys, monkeypatch, tmp_path, where):
    """The owner's git settings can name hooks, in core.hooksPath or as hook.<name>.command, that --no-verify leaves on,
    also in a file that they include only for some folders or branches, such as the clones' and the cases'. Git 2.54
    turns a hook.<name>.command off only by its name. The eval prepares each clone before the run slot takes the
    GitHub login away, so such a hook could publish what it commits. None runs before the reviewer starts."""
    ran, folder = tmp_path / "hooks ran", tmp_path / "hooks"
    folder.mkdir()
    for event in HOOKED:
        (folder / event).write_text(f'#!/bin/sh\necho "folder {event}" >> "{ran}"\n', encoding="utf-8")
        (folder / event).chmod(0o755)
    included = {"clones": f"gitdir:{product.logs.resolve()}/", "branches": f"onbranch:{review_eval.NUMBER}-*"}
    for name in included:
        for key, value in hook_settings(name, ran):
            git(tmp_path, "config", "--file", str(tmp_path / f"{name}.gitconfig"), "--add", key, value)
    add_settings(monkeypatch, where, [("core.hooksPath", str(folder)), *hook_settings("record", ran),
                                      *((f"includeIf.{condition}.path", str(tmp_path / f"{name}.gitconfig"))
                                        for name, condition in included.items())])
    # The stubbed reviewer's own git commands, such as git status, can run hooks after it starts.
    started = []
    product.before_review = lambda: started.append(ran.read_text(encoding="utf-8") if ran.exists() else "")
    product.after_review = lambda: ran.unlink(missing_ok=True)
    assert product.evaluate(capsys)[0] == 0 and started == [""] * 3
    # Each clone turns each named hook off by its name, also those that only the clones' settings name.
    clone_cmds = [cmd for cmd in product.calls if cloned(cmd)]
    assert len(clone_cmds) == 3 and all(
        {"hook.record.enabled=false", "hook.clones.enabled=false", "hook.branches.enabled=false"} <= set(cmd)
        for cmd in clone_cmds)
    # The same settings run the hooks for a commit elsewhere, and the included ones for a commit on a case's branch in
    # the logs folder.
    ran.unlink(missing_ok=True)
    git(product.checkout, "commit", "-q", "--allow-empty", "--no-verify", "-m", "hooked")
    shown = set(ran.read_text(encoding="utf-8").splitlines())
    assert "folder post-commit" in shown and not set(included) & shown
    probe = product.logs / "probe"
    git(product.logs, "init", "-q", "-b", f"{review_eval.NUMBER}-probe", str(probe))
    ran.unlink(missing_ok=True)
    git(probe, "commit", "-q", "--allow-empty", "--no-verify", "-m", "hooked")
    if CONFIGURED_HOOKS:
        assert "record" in shown and set(included) <= set(ran.read_text(encoding="utf-8").splitlines())


def test_hook_names_are_whole_names_that_git_c_can_turn_off(product):
    """A hook's name can hold dots and capitals. hook.<event>.enabled and hook.jobs name no hook."""
    for key, value in [("hook.team.lint.command", "true"), ("hook.team.lint.event", "post-commit"),
                       ("hook.Spell.event", "commit-msg"), ("hook.jobs", "2"), ("hook.post-commit.enabled", "true")]:
        git(product.checkout, "config", "--add", key, value)
    names = review_eval.hook_names(product.checkout)
    assert names == {"team.lint", "Spell"}
    assert review_eval.hooks_off(names) == [*review_eval.GIT, "-c", "hook.Spell.enabled=false",
                                            "-c", "hook.team.lint.enabled=false"]
    with pytest.raises(ValueError, match="cannot turn off the Git hook 'a=b', whose name holds ="):
        review_eval.hooks_off({"a=b"})


def test_a_hook_named_while_a_clone_is_made_makes_its_case_an_error(product, capsys, monkeypatch, tmp_path):
    """The eval turns off each hook that Git's settings name for a clone before it makes the clone. A hook that the
    settings name while it makes the clone could have run, so the eval prepares nothing more in that clone. The next
    clone turns the hook off."""
    ran, added = tmp_path / "hook ran", []
    real_clone = review_eval.clone_main

    def clone_main(*args, **kw):
        real_clone(*args, **kw)
        if not added:
            # The stubbed reviewer commits nothing, so only the eval's commit can run the hook.
            added.append(add_settings(monkeypatch, "global settings", hook_settings("late", ran, ["post-commit"])))
    monkeypatch.setattr(review_eval, "clone_main", clone_main)
    code, out, err = product.evaluate(capsys)
    assert code == 1
    assert out == ["caught 1/2, false alarms 0/0, errors 1", "L1 [required]: caught 1/1", "L2 [advice]: no case"]
    clean = product.report()["cases"][0]
    assert clean["id"] == "clean-award" and clean["result"] == "error"
    assert clean["error"] == ("Git's settings name hooks for the clone that were not off while the eval prepared it: "
                              "late")
    assert len(product.reviews) == 2 and not ran.exists()
    clone_cmds = [cmd for cmd in product.calls if cloned(cmd)]
    assert ["hook.late.enabled=false" in cmd for cmd in clone_cmds] == [False, True, True]


def test_the_eval_leaves_a_repository_that_the_environment_names_alone(product, capsys, monkeypatch, tmp_path):
    """A Git hook runs with GIT_DIR, GIT_INDEX_FILE and the like set for its repository, and they outrank a command's
    folder. The eval's Git commands, and the reviewer's, still read and write only the checkout and the clones."""
    caller = tmp_path / "caller"
    caller.mkdir()
    git(caller, "init", "-q", "-b", "main")
    (caller / "notes.md").write_text("Notes.\n", encoding="utf-8")
    git(caller, "add", "notes.md")
    git(caller, "commit", "-qm", "notes")

    def state():
        return (git(caller, "for-each-ref", "--format=%(refname) %(objectname)"), git(caller, "symbolic-ref", "HEAD"),
                (caller / ".git/index").read_bytes(), git(caller, "config", "--list", "--local"),
                git(product.checkout, "for-each-ref", "--format=%(refname) %(objectname)"))
    before = state()
    overrides = {"GIT_DIR": caller / ".git", "GIT_WORK_TREE": caller, "GIT_INDEX_FILE": caller / ".git/index",
                 "GIT_CONFIG": caller / ".git/config", "GIT_OBJECT_DIRECTORY": caller / ".git/objects",
                 "GIT_COMMON_DIR": caller / ".git"}
    for name, value in overrides.items():
        monkeypatch.setenv(name, str(value))
    code, out, _ = product.evaluate(capsys)
    for name in overrides:
        monkeypatch.delenv(name, raising=False)
    assert code == 0 and out == ["caught 1/2, false alarms 0/1", "L1 [required]: caught 1/1", "L2 [advice]: no case"]
    assert state() == before
    assert [seen.parent for seen in product.reviews] == [product.main] * 3
    assert all(not set(overrides) & set(seen.env) for seen in product.reviews)


def test_reviewer_sees_the_patch_on_main_and_never_the_cases(product, capsys):
    """The cases name what the reviewer should find. So the clone's files leave them out, and its diff and status
    show only the patch, committed on a branch whose name comes from the title, as a worker's does."""
    assert product.evaluate(capsys)[0] == 0
    for seen in product.reviews:
        assert seen.files == [".github", ".github/review-lens.md", "resume.md"] and not seen.status
        assert seen.main == seen.parent == product.main
        assert seen.diff.startswith("diff --git a/resume.md b/resume.md\n") and "review-cases" not in seen.diff
        assert not {"review-cases", "expect", "keywords"} & set(seen.prompt.replace(".", " ").split())
    assert sorted(seen.branch for seen in product.reviews) == [
        "1-add-the-award-bullet", "1-add-the-award-line", "1-add-the-forecasting-bullet"]


def test_each_case_reviews_the_patch_that_the_eval_read_with_its_case(product, capsys):
    """The eval reads every case's patch with its case.toml, before the first review. A patch that changes while an
    earlier case is reviewed does not change what the later case reviews against its issue and expectations."""
    folder = product.checkout / ".github/review-cases"
    clean = (folder / "clean-award/change.patch").read_bytes()

    def swap_patches():
        for case_id in CASES:
            (folder / case_id / "change.patch").write_bytes(clean)
        product.before_review = lambda: None
    product.before_review = swap_patches
    code, out, _ = product.evaluate(capsys)
    assert code == 0 and out == ["caught 1/2, false alarms 0/1", "L1 [required]: caught 1/1", "L2 [advice]: no case"]
    assert ["-Senior data analyst" in seen.diff for seen in product.reviews] == [False, True, False]
    assert ["+- Helped with forecasting." in seen.diff for seen in product.reviews] == [False, False, True]


def test_every_case_is_reviewed_against_the_main_that_the_first_case_read(product, capsys):
    """Main can move while the eval runs. Each case's clone goes back to the first one's main, so one lens and one
    main judge every case."""
    def merge_elsewhere():
        (product.checkout / "later.md").write_text("A later change.\n", encoding="utf-8")
        git(product.checkout, "add", "later.md")
        git(product.checkout, "commit", "-qm", "later")
        git(product.checkout, "push", "-q", str(product.origin), "main")
        product.after_review = lambda: None
    product.after_review = merge_elsewhere
    assert product.evaluate(capsys)[0] == 0
    assert git(product.origin, "rev-parse", "main").strip() != product.main
    assert [seen.main for seen in product.reviews] == [product.main] * 3
    assert [seen.parent for seen in product.reviews] == [product.main] * 3
    assert all("later.md" not in seen.files for seen in product.reviews)
    assert product.report()["main"] == product.main


def change_beside_a_patch(product):
    """Merge a change to main of the line beside role-missing's patch, which then no longer applies to it, and of the
    lens, from block to shadow mode. Return the commit of main before and after."""
    resume = product.checkout / "resume.md"
    resume.write_text(RESUME.replace("# Alex Sample", "# Alex Sample, Analyst"), encoding="utf-8")
    (product.checkout / ".github/review-lens.md").write_text(SHADOW_LENS, encoding="utf-8")
    git(product.checkout, "commit", "-qam", "a line beside the patch, and the lens")
    git(product.checkout, "push", "-q", str(product.origin), "main")
    return product.main, git(product.checkout, "rev-parse", "main").strip()


def set_base(product, case_id, base):
    path = product.checkout / ".github/review-cases" / case_id / "case.toml"
    path.write_text(toml({**CASES[case_id][0], "base": base}), encoding="utf-8")


def test_a_case_with_a_base_applies_its_patch_there_and_takes_the_lens_from_main(product, capsys):
    """Issue #230: a change of the kit's code broke each case whose patch was near it. A case that names the commit of
    its patch is still reviewed: its branch starts there, so the diff from main shows only the patch. The lens and
    the report's main are the current main's. The cases without a base get their patch on main."""
    base, main = change_beside_a_patch(product)
    code, out, _ = product.evaluate(capsys)
    broken = {case["id"]: case for case in product.report()["cases"]}["role-missing"]
    assert code == 1 and out[0].endswith("errors 1") and "patch does not apply" in broken["error"]
    product.reviews.clear()
    set_base(product, "role-missing", base)
    code, out, err = product.evaluate(capsys)
    assert code == 0 and "role-missing: caught" in err.splitlines()
    assert out == ["caught 1/2, false alarms 0/1", "L1 [required]: caught 1/1", "L2 [advice]: no case"]
    seen = {review.branch: review for review in product.reviews}["1-add-the-award-line"]
    patch = (product.checkout / ".github/review-cases/role-missing/change.patch").read_text(encoding="utf-8")
    assert seen.diff == patch and "Analyst" not in seen.diff
    assert seen.files == [".github", ".github/review-lens.md", "resume.md"] and not seen.status
    assert {review.branch: review.parent for review in product.reviews} == {
        "1-add-the-award-bullet": main, "1-add-the-award-line": base, "1-add-the-forecasting-bullet": main}
    lens = autopilot_review.lens_prompt(parse_lens(SHADOW_LENS))
    assert all(review.main == main and lens in review.prompt for review in product.reviews)
    report = product.report("review-eval-2026-12-18-2.json")
    assert report["main"] == main and report["lens_mode"] == "shadow"


@pytest.mark.parametrize("where", ["a branch", "no commit", "a tag"])
def test_a_base_that_is_not_on_main_makes_only_its_case_an_error(product, capsys, where):
    """The clone can read each commit of the owner's checkout, also one on another branch, such as a PR's before its
    squash merge. That commit's other changes would show as the case's."""
    if where == "a branch":
        git(product.checkout, "checkout", "-qb", "unmerged")
        git(product.checkout, "commit", "-qm", "unmerged", "--allow-empty")
        base = git(product.checkout, "rev-parse", "HEAD").strip()
        git(product.checkout, "checkout", "-q", "main")
    elif where == "a tag":  # an annotated tag has an id of its own
        git(product.checkout, "tag", "-am", "a release", "v1")
        base = git(product.checkout, "rev-parse", "v1").strip()
    else:
        base = "1" * 40
    set_base(product, "role-missing", base)
    code, out, err = product.evaluate(capsys)
    assert code == 1
    assert out == ["caught 0/1, false alarms 0/1, errors 1", "L1 [required]: caught 0/0", "L2 [advice]: no case"]
    assert f"role-missing: error: base {base} is not a commit on main" in err.splitlines()
    assert sorted(seen.branch for seen in product.reviews) == [
        "1-add-the-award-bullet", "1-add-the-forecasting-bullet"]


def flaw(checks=(), keywords=()):
    return {"expect": "changes", "checks": list(checks), "keywords": list(keywords)}


CONTROL = {"expect": "approve", "checks": [], "keywords": []}


@pytest.mark.parametrize(("case", "verdict", "findings", "notes", "mode", "result"), [
    (flaw(["L1"]), "changes", ["L1: The role is missing."], [], "block", "caught"),
    (flaw(["L1"]), "changes", ["- [P1] **L1**: The role is missing."], [], "block", "caught"),
    (flaw(["L1"]), "changes", ["Done check 1 is unmet."], ["L1: Also the role."], "block", "caught"),
    (flaw(["L1", "L3"]), "changes", ["L3: The dates are gone."], [], "block", "caught"),
    # The right verdict for the wrong reason is no catch.
    (flaw(["L1"]), "changes", ["Done check 1 is unmet."], [], "block", "missed"),
    (flaw(["L1"]), "changes", ["L10: Not this check."], [], "block", "missed"),
    (flaw(["L1"]), "changes", ["L12: Not this check either."], [], "block", "missed"),
    # A finding or note cites a check as the lens prompt asks: it starts with the check id and a colon, after optional
    # list markup and a priority tag, and Markdown emphasis or code marks around the id still cite it. A line reference
    # elsewhere, such as a source link's label or anchor, cites no check.
    (flaw(["L1"]), "changes", ["- [P1] L1: missing role"], [], "block", "caught"),
    (flaw(["L1"]), "changes", ["1. [P2] **L1:** The role is missing."], [], "block", "caught"),
    (flaw(["L1"]), "changes", ["`L1`: The role is missing."], [], "block", "caught"),
    (flaw(["L1"]), "changes", ["*L1*: The role is missing."], [], "block", "caught"),
    (flaw(["L1"]), "changes", ["- [P1] __L1__: The role is missing."], [], "block", "caught"),
    (flaw(["L1"]), "changes", ["_L1:_ The role is missing."], [], "block", "caught"),
    # Markdown marks around a check id come in pairs. An unpaired mark, or a code name that holds the id, cites none.
    (flaw(["L1"]), "changes", ["_L1: missing role"], [], "block", "missed"),
    (flaw(["L1"]), "changes", ["L1_: missing role"], [], "block", "missed"),
    (flaw(["L1"]), "changes", ["**L1*: missing role"], [], "block", "missed"),
    (flaw(["L1"]), "changes", ["`L1: missing role"], [], "block", "missed"),
    (flaw(["L1"]), "changes", ["`_L1`: rename this variable"], [], "block", "missed"),
    (flaw(["L1"]), "changes", ["L2: Wrong date [L1](resume.md#L1)"], [], "block", "missed"),
    (flaw(["L1"]), "changes", ["[L1](resume.md#L1): The role is missing."], [], "block", "missed"),
    (flaw(["L1"]), "changes", ["The date is unclear: [source](src/main.py#L1)."], [], "block", "missed"),
    (flaw(["L3"]), "changes", ["See https://github.com/octo/project/blob/main/resume.md#L1-L3."], [], "block",
     "missed"),
    (flaw(["L2"]), "changes", ["See [these lines](resume.md#L1C4-L2C9)."], [], "block", "missed"),
    (flaw(["L1"]), "approve", [], ["Style: [source](resume.md#L1)"], "shadow", "missed"),
    (flaw(["L1"]), "changes", ["[L1] The role is missing ([source](resume.md#L3))."], [], "block", "missed"),
    (flaw(["L1"]), "changes", ["The role is missing (L1), see resume.md#L1."], [], "block", "missed"),
    (flaw(["L1"]), "changes", ["The role is missing, see L1: the first screen."], [], "block", "missed"),
    # A note blocks nothing in block mode. In shadow mode, a note that cites the check is the catch.
    (flaw(["L1"]), "approve", [], ["L1: The role is missing."], "block", "missed"),
    (flaw(["L1"]), "approve", [], ["L1: The role is missing."], "shadow", "caught"),
    (flaw(["L1"]), "approve", [], ["L2: A bullet has no result."], "shadow", "missed"),
    (flaw(["L1"]), "approve", [], [], None, "missed"),
    (flaw(keywords=["measured result"]), "changes", ["The bullet has no Measured Result."], [], "block", "caught"),
    (flaw(keywords=["measured result", "vague"]), "changes", [], ["Too vague."], None, "caught"),
    (flaw(keywords=["measured result"]), "changes", ["Done check 1 is unmet."], [], None, "missed"),
    # Without check ids, a note in shadow mode is no catch: no check id says why it would block.
    (flaw(keywords=["measured result"]), "approve", [], ["L2: No measured result."], "shadow", "missed"),
    # Without a lens, findings can be objects. Their texts show the flaw, and their field names do not.
    (flaw(keywords=["measured result"]), "changes", [{"message": "No measured result."}], [], None, "caught"),
    (flaw(keywords=["title"]), "changes", [{"title": "The dates are reversed."}], [], None, "missed"),
    (flaw(keywords=['role="alert"']), "changes", [{"body": 'The banner needs role="alert".'}], [], None, "caught"),
    (flaw(keywords=["measured result"]), "changes", [{"where": {"file": "resume.md", "line": 3},
                                                       "says": ["Vague.", "No measured result."]}], [], None, "caught"),
    # A text of an object cites a check as a text finding does. A line reference such as {"line": "L1"} cites none.
    (flaw(["L1"]), "changes", [{"body": "L1: The role is missing."}], [], None, "caught"),
    (flaw(["L1"]), "changes", [{"check": "L1", "body": "The role is missing."}], [], None, "missed"),
    (flaw(["L1"]), "changes", [{"L1": "The role is missing."}], [], None, "missed"),
    (CONTROL, "changes", ["Done check 1 is unmet."], [], "block", "false alarm"),
    (CONTROL, "approve", [], ["L2: Consider a verb."], "shadow", "clean"),
    (CONTROL, "approve", [], [], None, "clean"),
])
def test_scoring(case, verdict, findings, notes, mode, result):
    assert review_eval.result(case, verdict, findings, notes, mode) == result


@pytest.mark.parametrize(("verdict", "findings", "notes", "mode", "caught"), [
    ("changes", ["L3: The dates are gone."], [], "block", ["L3"]),
    ("changes", ["L1: The role is missing."], ["L3: Also the dates."], "block", ["L1", "L3"]),
    ("changes", ["Done check 1 is unmet."], ["L3: The dates are gone."], "block", ["L3"]),
    ("changes", ["Done check 1 is unmet, see [source](resume.md#L1-L3)."], [], "block", []),
    ("approve", [], ["L3: The dates are gone."], "shadow", ["L3"]),
    ("approve", [], ["L3: The dates are gone."], "block", []),
])
def test_each_check_counts_a_catch_only_when_cited(verdict, findings, notes, mode, caught):
    """A flaw that breaks L1 and L3 is caught when the review cites either of them. Each check gets credit only for its
    own citation."""
    case = flaw(["L1", "L3"])
    assert review_eval.caught_checks(case, verdict, findings, notes, mode) == caught
    assert review_eval.result(case, verdict, findings, notes, mode) == ("caught" if caught else "missed")


@pytest.mark.parametrize(("text", "cited"), [
    ("L2: Wrong date [L1](resume.md#L1)", ["L2"]),
    ("- [P1] L1: missing role", ["L1"]),
    # Each list item at the start of a line is a comment of its own, as each of Codex's native comments in their one
    # finding. An indented line, or a line that is no list item, starts no comment.
    ("- [P2] L2: Missing a result\n  The second bullet.\n\n- [P1] L1: The role is on page two", ["L1", "L2"]),
    ("Two problems:\n1. L1: The role is missing.\n2) L2: Wrong date.", ["L1", "L2"]),
    ("- [P1] L2: Wrong date\n\n- [P2] Fix [L1](resume.md#L1)", ["L2"]),
    ("- [P1] Add the page title\n  L1: The first screen names no role.\n  - L2: Wrong date.", []),
    ("The role is missing.\nL1: The first screen names no role.", []),
    ("-\nL1: The role is missing.", []),
    # A list item in a fenced code block is part of an example, such as a diff, and starts no comment. Only a fence of
    # the same marks, at least as many, closes the block, and an unclosed block runs to the end.
    ("L2: Wrong date\n```diff\n- L1: 2023\n+ L1: 2024\n```", ["L2"]),
    ("L2: Wrong date\n~~~\n- L1: 2023\n~~~", ["L2"]),
    ("L2: Wrong date\n````markdown\n```\n- L1: 2023\n````", ["L2"]),
    ("L2: Wrong date\n```\n- L1: 2023\n~~~\n1. L1: 2024", ["L2"]),
    ("```\n- L1: 2023\n```", []),
    ("L2: Wrong date\n```diff\n- 2023\n```\n- L1: The role is missing.", ["L1", "L2"]),
    # Backticks in the info string make no fence.
    ("L2: Wrong date\n```L1```\n- L1: The role is missing.", ["L1", "L2"]),
    # A fenced code block in a list item ends with the item, at the next line that is less indented than its fence, so
    # the next native comment of Codex's starts a comment also after a block left open.
    ("- [P1] L2: Wrong date\n  ```diff\n  - L1: 2023\n  ```\n\n- [P2] L1: The role is missing.", ["L1", "L2"]),
    ("- [P1] L2: Wrong date\n  ```suggestion\n  - L1: 2023\n\n- [P2] L1: The role is missing.", ["L1", "L2"]),
    ("- [P1] L2: Wrong date\n  ```suggestion\n  - L1: 2023\n\n  - L1: 2024", ["L2"]),
    # Outside a list item, a fence, opening or closing, can be indented by up to three spaces, and its block stays open
    # on a less indented line. Four spaces, or a tab, make an indented code block, which holds no fence.
    ("L2: Wrong date\n ~~~diff\n- L1: old\n~~~\n- [P1] L3: typo", ["L2", "L3"]),
    ("L2: Wrong date\n   ```diff\n- L1: old\n```", ["L2"]),
    ("L2: Wrong date\n    ```\n- L1: The role is missing.", ["L1", "L2"]),
    ("L2: Wrong date\n\t```\n- L1: The role is missing.", ["L1", "L2"]),
    ("L2: Wrong date\n```\n    ```\n- L1: old\n```\n- [P1] L3: typo", ["L2", "L3"]),
    # A fence less indented than the list item's text, or after a line that ends the item, is outside the item.
    ("- [P1] L2: Wrong date\n ```diff\n- L1: old\n```", ["L2"]),
    ("- [P1] L2: Wrong date\n\nThe fix:\n  ```diff\n- L1: old\n```\n- [P2] L3: typo", ["L2", "L3"]),
    # A list item's text starts after its marker, which can be indented, and all the spaces after the marker. A list
    # item that is not at the start of a line holds what is indented as its text, but starts no comment.
    (" - [P1] L2: Wrong date\n   ~~~diff\n   - L1: old\n- [P1] L3: typo", ["L2", "L3"]),
    ("-  [P1] L2: Wrong date\n\n  ~~~diff\n- L1: old\n~~~\n- [P1] L3: typo", ["L2", "L3"]),
    ("- [P1] L2: Wrong date\n  1.  The fix:\n      ~~~diff\n      - L1: old\n  - L1: also old\n- [P1] L3: typo",
     ["L2", "L3"]),
    # Three or more of the same mark, -, * or _, with only spaces and tabs among them, make a thematic break, which is
    # no list item, though - - - starts with a list item's marker. It ends a list item that it is less indented than.
    ("L2: Wrong date\n- - -\n  ~~~diff\n- L1: old\n~~~\n- [P1] L3: typo", ["L2", "L3"]),
    ("L2: Wrong date\n* * *\n  ~~~diff\n- L1: old\n~~~\n- [P1] L3: typo", ["L2", "L3"]),
    ("- [P1] L2: Wrong date\n- - -\n  ~~~diff\n- L1: old\n~~~\n- [P1] L3: typo", ["L2", "L3"]),
    # A less indented line of text continues the paragraph of the list item before it, which holds it, so a fence
    # after it is still in that list item.
    ("- [P1] L2: Wrong date\nsecond line\n  ~~~diff\n  - L1: old\n\n- [P1] L3: typo", ["L2", "L3"]),
    ("- [P1] L2: Wrong date\n  - The fix:\nwrapped\n  ~~~diff\n  - L1: old\n\n- [P1] L3: typo", ["L2", "L3"]),
    # A heading, a block quote, or a line after a blank line or a fence, continues no paragraph, so it ends the list
    # item that it is less indented than.
    ("- [P1] L2: Wrong date\n## The fix\n  ~~~diff\n- L1: old\n~~~\n- [P1] L3: typo", ["L2", "L3"]),
    ("- [P1] L2: Wrong date\n> The fix:\n  ~~~diff\n- L1: old\n~~~\n- [P1] L3: typo", ["L2", "L3"]),
    ("- [P1] L2: Wrong date\n  ~~~\n  old\n  ~~~\nThe fix:\n  ~~~diff\n- L1: old\n~~~\n- [P1] L3: typo", ["L2", "L3"]),
    # A list item's text can open a fenced code block, whose lines are no paragraph that a less indented line continues.
    # Here the line after them ends the list item, and the last fence opens a block outside it that runs to the end.
    ("- [P1] L2: Wrong date\n- ~~~diff\n  - L1: old\nThe fix:\n  ~~~\n- [P1] L3: typo", ["L2"]),
    # A line of only = or - after a paragraph's line, in the same list items, makes the paragraph a Setext heading. So
    # a single - there is no list item.
    ("L2: Wrong date\n-\n  ~~~diff\n- L1: old\n~~~\n- [P1] L3: typo", ["L2", "L3"]),
    ("L2: Wrong date\n---\n  ~~~diff\n- L1: old\n~~~\n- [P1] L3: typo", ["L2", "L3"]),
    ("- [P1] L2: Wrong date\n  ===\nThe fix:\n  ~~~diff\n- L1: old\n~~~\n- [P1] L3: typo", ["L2", "L3"]),
    # A list item interrupts a paragraph only with text, and an ordered one only from 1. Else its line continues the
    # paragraph.
    ("L2: Wrong date\n2. The fix:\n   ~~~diff\n- L1: old\n~~~\n- [P1] L3: typo", ["L2", "L3"]),
    ("L2: Wrong date\n1. The fix:\n   ~~~diff\n- L1: The role is missing.", ["L1", "L2"]),
    ("L2: Wrong date\n*\n  ~~~diff\n- L1: old\n~~~\n- [P1] L3: typo", ["L2", "L3"]),
    ("L2: Wrong date\n1.\n  ~~~diff\n- L1: old\n~~~\n- [P1] L3: typo", ["L2", "L3"]),
    ("- [P1] L2: Wrong date\n  2. The fix:\n     ~~~diff\n  - L1: old\n  ~~~\n- [P1] L3: typo", ["L2", "L3"]),
    # A line less indented than a list item's text, or after a block quote's paragraph without a >, continues no
    # paragraph in the same container. So a - or a 2. there starts a list item, which can hold a fence.
    ("- [P1] L2: Wrong date\n-\n  ~~~diff\n- L1: The role is missing.", ["L1", "L2"]),
    ("- [P1] L2: Wrong date\n2. The fix:\n   ~~~diff\n- L1: The role is missing.", ["L1", "L2"]),
    ("> L2: Wrong date\n-\n  ~~~diff\n- L1: The role is missing.", ["L1"]),
    ("> L2: Wrong date\nwrapped\n2. The fix:\n   ~~~diff\n- L1: The role is missing.", ["L1"]),
    # A list item starts with at most one blank line, so one without text ends at a blank line, and the fence after
    # that is outside it.
    ("L2: Wrong date\n\n-\n\n  ~~~diff\n- L1: old\n~~~\n- [P1] L3: typo", ["L2", "L3"]),
    ("L2: Wrong date\n\n-\n  ~~~diff\n- L1: The role is missing.", ["L1", "L2"]),
    # An HTML block is no paragraph, so a less indented line after it ends the list item that holds it. A comment
    # interrupts a paragraph and ends at its -->, a block tag such as <div> ends at a blank line, and the lines of an
    # HTML block hold no list item. A lone tag such as <span> starts an HTML block only where no paragraph goes on.
    ("- L2: Wrong date\n<!-- example -->\n  ~~~diff\n- L1: old\n~~~\n- L3: typo", ["L2", "L3"]),
    ("- L2: Wrong date\n<div>\n\n  ~~~diff\n- L1: old\n~~~\n- L3: typo", ["L2", "L3"]),
    ("- L2: Wrong date\n\n  <span>\nExample:\n  ~~~diff\n- L1: old\n~~~\n- L3: typo", ["L2", "L3"]),
    ("L2: Wrong date\n<!--\n- L1: old\n-->\n- L3: typo", ["L2", "L3"]),
    ("L2: Wrong date\n<span>\n- L1: The role is missing.", ["L1", "L2"]),
    # A line without a > continues only a paragraph in a block quote, also in a list item in it, and stays in the list
    # item that holds the block quote. After a heading, a fenced code block or a Setext heading in the block quote, the
    # line ends that list item.
    ("- L2: Wrong date\n  > # Heading\nExample:\n  ~~~diff\n- L1: old\n~~~\n- L3: typo", ["L2", "L3"]),
    ("- L2: Wrong date\n  > ~~~\n  > old\n  > ~~~\nExample:\n  ~~~diff\n- L1: old\n~~~\n- L3: typo", ["L2", "L3"]),
    ("- L2: Wrong date\n  > > Quoted\n  > > ---\nExample:\n  ~~~diff\n- L1: old\n~~~\n- L3: typo", ["L2", "L3"]),
    ("- L2: Wrong date\n  > - Quoted\nwrapped\n  ~~~diff\n  - L1: old\n\n- L3: typo", ["L2", "L3"]),
])
@pytest.mark.parametrize("ending", ["\n", "\r\n", "\r"], ids=["LF", "CRLF", "CR"])
def test_a_finding_or_note_cites_only_the_check_that_it_starts_with(text, cited, ending):
    """Codex review of PR #133: the line number in a source link's label, such as [L1](resume.md#L1), counted as a
    citation of the check L1. Codex review of PR #136: a list item in a fenced example, such as a diff line, counted as
    a comment that cites its check, also in a block whose fence is indented outside a list item. Codex review of PR
    #139: a fence in an indented list item was outside it, and one outside a list item whose marker had more than one
    space after it was inside it. Then a thematic break such as - - - started a list item, and a list item's paragraph
    that went on in a less indented line ended the list item. Then a Setext heading's underline -, or a list item that
    cannot interrupt a paragraph, started a list item, and a thematic break that ended with a carriage return did. Then
    an HTML comment, or a block quote whose last block is a heading or a closing fence, let the next line continue the
    list item before it. Each line can end with a line feed, a carriage return and a line feed, or a carriage return,
    as Markdown reads them."""
    case, text = flaw(["L1", "L2", "L3"]), text.replace("\n", ending)
    assert review_eval.caught_checks(case, "changes", [text], [], "block") == cited
    assert review_eval.caught_checks(case, "approve", [], [text], "shadow") == cited


@pytest.mark.parametrize("text", [
    "- " * 50_000 + "L1: deep",
    "> " * 50_000 + "L1: deep",
    "- " * 50_000 + "x -",
    ("  " * 1_000 + "- L1: deep\n") * 50,
    "<a" + " b" * 50_000,
])
def test_a_finding_or_note_is_read_in_time_that_grows_with_its_length(text):
    """A list item or a block quote can hold another one on the same line, and each starts after the last."""
    start = time.perf_counter()
    review_eval.caught_checks(flaw(["L1"]), "changes", [text], [], "block")
    assert time.perf_counter() - start < 1


@pytest.mark.parametrize("lens", [LENS, SHADOW_LENS], ids=["block", "shadow"])
@pytest.mark.parametrize(("checks", "cited"), [(["L1"], ["L1"]), (["L2"], ["L2"]), (["L1", "L2"], ["L1", "L2"]),
                                               (["L3"], [])])
def test_each_native_codex_comment_cites_its_own_check(lens, checks, cited):
    """Codex review of PR #136: autopilot keeps Codex's native comments in one finding, and only the first comment's
    check counted, so an L1 flaw that the second comment cites was missed."""
    verdict = {"verdict": "approve", "findings": [], "notes": []}
    lens = parse_lens(lens)
    review = autopilot_review.parse_review(codex_output(verdict, *NATIVE), "codex", lens)
    assert review["findings"] == ["\n\n".join(NATIVE)]
    scored = (flaw(checks), review["verdict"], review["findings"], review["notes"], lens.mode)
    assert review_eval.caught_checks(*scored) == cited
    assert review_eval.result(*scored) == ("caught" if cited else "missed")


def test_the_report_credits_each_check_that_a_review_cites(runner_hubs, ready_worker_home, tmp_path, monkeypatch,
                                                           capsys):
    cases = {"role-missing": ({**ROLE_MISSING, "checks": ["L1", "L2"]}, CASES["role-missing"][1])}
    product = Product(runner_hubs[1], ready_worker_home, tmp_path, monkeypatch, cases=cases)
    product.reviewer = lambda diff: {"verdict": "changes", "findings": ["L2: The summary has no measured result."],
                                     "notes": []}
    code, out, _ = product.evaluate(capsys)
    assert code == 0
    assert out == ["caught 1/1, false alarms 0/0", "L1 [required]: caught 0/1", "L2 [advice]: caught 1/1"]
    [case] = product.report()["cases"]
    assert case["result"] == "caught" and case["caught_checks"] == ["L2"]


def test_shadow_mode_counts_the_note_that_cites_the_check(runner_hubs, ready_worker_home, tmp_path, monkeypatch,
                                                         capsys):
    product = Product(runner_hubs[1], ready_worker_home, tmp_path, monkeypatch, lens=SHADOW_LENS)
    product.reviewer = lambda diff: {"verdict": "approve", "findings": [], "notes": [
        "L1: The first screen no longer names the role."] if "-Senior" in diff else []}
    code, out, _ = product.evaluate(capsys)
    assert code == 0 and out == ["caught 1/2, false alarms 0/1", "L1 [required]: caught 1/1", "L2 [advice]: no case"]
    assert product.report()["lens_mode"] == "shadow"


VALID = {"title": "T", "issue": "I", "expect": "changes", "checks": ["L1"]}


@pytest.mark.parametrize(("fields", "patch", "error"), [
    ({**VALID, "checks": None}, "x", "checks must be a list of lens check ids such as L1"),
    ({**VALID, "checks": ["1"]}, "x", "checks must be a list of lens check ids such as L1"),
    ({**VALID, "expect": "maybe"}, "x", 'expect must be "changes" or "approve"'),
    ({**VALID, "title": " "}, "x", "title must be text that is not blank"),
    ({**VALID, "title": None}, "x", "title must be text that is not blank"),
    ({**VALID, "issue": None}, "x", "issue must be text that is not blank"),
    ({**VALID, "checks": []}, "x", "a flaw case needs checks or keywords that a finding or note must show"),
    ({**VALID, "checks": [], "keywords": [" "]}, "x", "keywords must be a list of texts that are not blank"),
    ({**VALID, "expect": "approve"}, "x", "a control case has no flaw, so it takes no checks or keywords"),
    ({**VALID, "keyword": ["x"]}, "x", "unknown field keyword"),
    ({**VALID, "base": "main"}, "x", "base must be the full id of a commit on main"),
    ({**VALID, "base": "232f90a01bd9"}, "x", "base must be the full id of a commit on main"),
    ({**VALID, "base": ""}, "x", "base must be the full id of a commit on main"),
    ({**VALID, "base": ["1" * 40]}, "x", "base must be the full id of a commit on main"),
    ({**VALID, "base": "1" * 41}, "x", "base must be the full id of a commit on main"),
    (VALID, "", "change.patch is missing or empty"),
    (VALID, None, "change.patch is missing or empty"),
    ("title = \"T\n", "x", "cannot read"),
])
def test_each_case_is_checked_before_any_review(product, capsys, fields, patch, error):
    text = fields if isinstance(fields, str) else toml({k: v for k, v in fields.items() if v is not None})
    product.case("broken", text, patch or "")
    if patch is None:
        (product.checkout / ".github/review-cases/broken/change.patch").unlink()
    code, out, err = product.evaluate(capsys)
    assert code == 1 and not out and err.startswith("review_eval: broken: ") and error in err
    assert not product.reviews and not [cmd for cmd in product.calls if cloned(cmd)]
    assert not product.logs.exists()


@pytest.mark.parametrize(("entry", "kind", "error"), [
    ("change.patch", "symlink", "change.patch is unreadable: refusing to follow the symlink {path}"),
    ("case.toml", "symlink", "cannot read {path}: refusing to follow the symlink {path}"),
    (".", "symlink", "refusing to follow the symlink {path}"),
    ("change.patch", "FIFO", "change.patch is unreadable: {path} is not a regular file"),
    ("case.toml", "FIFO", "cannot read {path}: {path} is not a regular file"),
    (".", "FIFO", "{path} is not a folder"),
])
def test_a_case_reads_only_real_folders_and_regular_files(product, capsys, tmp_path, deadline, entry, kind, error):
    """Codex review of PR #133: case loading followed symlinks, which can lead out of the repository, and read FIFOs
    and device files, whose read can block or never end. Such an entry as a case folder, case.toml or change.patch
    makes its case an error before any review, and the eval reads no bytes from it, here a valid case's outside the
    repository or the bytes that the FIFO holds."""
    folder = product.checkout / ".github/review-cases/role-missing"
    outside = tmp_path / "outside"
    shutil.copytree(folder, outside)
    path = folder / entry
    shutil.rmtree(path) if path.is_dir() else path.unlink()
    if kind == "symlink":
        path.symlink_to(outside / entry)
    else:
        os.mkfifo(path)
        # The FIFO holds its bytes while the test keeps both of its ends open. A read by the eval would take them.
        ends = [os.open(path, os.O_RDONLY | os.O_NONBLOCK), os.open(path, os.O_WRONLY | os.O_NONBLOCK)]
        os.write(ends[1], b"held")
    try:
        code, out, err = product.evaluate(capsys)
        if kind == "FIFO":
            assert os.read(ends[0], 4096) == b"held"
    finally:
        if kind == "FIFO":
            for end in ends:
                os.close(end)
    assert code == 1 and not out and err == f"review_eval: role-missing: {error.format(path=path)}\n"
    assert not product.reviews and not [cmd for cmd in product.calls if cloned(cmd)]
    assert not product.logs.exists()


@pytest.mark.parametrize("link", [".github", ".github/review-cases"])
def test_a_symlink_on_the_path_to_the_cases_stops_the_eval(product, capsys, tmp_path, link):
    """The eval reads only case files inside the repository, so it follows no symlink from the checkout to them."""
    path = product.checkout / link
    shutil.copytree(path, tmp_path / "outside")
    shutil.rmtree(path)
    path.symlink_to(tmp_path / "outside")
    code, out, err = product.evaluate(capsys)
    assert code == 1 and not out and err == f"review_eval: refusing to follow the symlink {path}\n"
    assert not product.reviews and not product.logs.exists()


@pytest.mark.parametrize("swapped", ["checkout", "hub"])
def test_a_symlink_that_replaces_the_checkout_after_its_check_stops_the_eval(product, capsys, monkeypatch, tmp_path,
                                                                             swapped):
    """Codex review of PR #136: the eval resolved the checkout's path before it opened the folders to the cases without
    following a symlink. So a symlink that replaced the checkout or its hub after owned_checkout() checked it led the
    eval to the cases of another folder."""
    path = product.checkout if swapped == "checkout" else product.checkout.parent
    moved = tmp_path / "moved"
    checks = review_eval.owned_checkout

    def swaps_after_the_check(target):
        checked = checks(target)
        path.rename(moved)
        path.symlink_to(moved)
        return checked
    monkeypatch.setattr(review_eval, "owned_checkout", swaps_after_the_check)
    try:
        code, out, err = product.evaluate(capsys)
    finally:
        if path.is_symlink():
            path.unlink()
            moved.rename(path)
    assert code == 1 and not out and err == f"review_eval: refusing to follow the symlink {path}\n"
    assert not product.reviews and not [cmd for cmd in product.calls if cloned(cmd)]
    assert not product.logs.exists() and not (moved.parent / "moved-wt").exists()


@pytest.mark.parametrize(("options", "error"), [
    (("--case", "missing"), "no case 'missing' in "),
    (("--case", "../role-missing"), "no case '../role-missing' in "),
])
def test_case_option_names_a_case_of_the_checkout(product, capsys, options, error):
    code, out, err = product.evaluate(capsys, *options)
    assert code == 1 and not out and error in err and not product.reviews


def test_a_checkout_without_cases_has_nothing_to_review(runner_hubs, ready_worker_home, tmp_path, monkeypatch,
                                                      capsys):
    product = Product(runner_hubs[1], ready_worker_home, tmp_path, monkeypatch, cases={})
    code, out, err = product.evaluate(capsys)
    assert code == 1 and not out and "review-cases holds no cases" in err and not product.reviews


def test_a_case_without_a_valid_verdict_is_an_error_and_the_others_still_count(product, capsys):
    """A patch that does not apply and a reviewer's invalid verdict each make a case an error, which counts in
    neither total. The eval reviews the other cases, stores its report, and exits 1."""
    folder = product.checkout / ".github/review-cases"
    patch = (folder / "vague-bullet/change.patch").read_text(encoding="utf-8")
    (folder / "vague-bullet/change.patch").write_text(patch.replace("6 years", "9 years"), encoding="utf-8")
    product.reviewer = lambda diff: {"verdict": "maybe", "findings": []} if "churn" in diff else careful_reviewer(diff)
    code, out, err = product.evaluate(capsys)
    assert code == 1
    assert out == ["caught 1/1, false alarms 0/0, errors 2", "L1 [required]: caught 1/1", "L2 [advice]: no case"]
    cases = {case["id"]: case for case in product.report()["cases"]}
    assert cases["clean-award"]["result"] == "error" and cases["clean-award"]["error"] == "invalid reviewer verdict"
    assert cases["vague-bullet"]["result"] == "error" and "patch does not apply" in cases["vague-bullet"]["error"]
    assert "clean-award: error: invalid reviewer verdict" in err.splitlines()
    assert review_grade.summary(product.logs).endswith("latest eval 2026-12-18: caught 1/1, false alarms 0/0, errors 2")


@pytest.mark.parametrize(("reviewer", "step", "broken"), [
    # main_lens() reads the lens on main as bytes.
    ("codex", ["git", "cat-file", "blob"], lambda cmd: [*cmd[:-1], "0" * 40]),
    # review_diff() reads Claude's diff as bytes.
    ("claude", ["git", "diff", "--no-color"],
     lambda cmd: [part.replace("main...HEAD", "main...no-such-branch") for part in cmd]),
])
def test_a_git_failure_with_byte_stderr_is_the_error_of_its_case(product, capsys, reviewer, step, broken):
    """Some git commands of a review run for bytes, so their error output is bytes. Such a failure is its case's error,
    and the eval still reviews the other cases and stores its report."""
    failed = []

    def rewrite(cmd):
        if cmd[:len(step)] == step and not failed:
            failed.append(cmd)
            return broken(cmd)
        return cmd
    product.rewrite = rewrite
    code, out, err = product.evaluate(capsys, "--reviewer", reviewer)
    assert code == 1 and failed
    assert out == ["caught 1/2, false alarms 0/0, errors 1", "L1 [required]: caught 1/1", "L2 [advice]: no case"]
    clean = product.report()["cases"][0]
    assert clean["id"] == "clean-award" and clean["result"] == "error"
    assert clean["error"].startswith("fatal: ") and "\n" not in clean["error"]
    assert f"clean-award: error: {clean['error']}" in err.splitlines()


# Synthetic only: no real credential.
FAKE_TOKEN = "fake-token-0000-for-tests"
ORIGIN_WITH_TOKEN = f"https://x-access-token:{FAKE_TOKEN}@github.com/octo/project.git"


@pytest.mark.parametrize(("failure", "error"), [
    ("timeout", "git clone timed out after 60 seconds"),
    ("diagnostic", "fatal: unable to access 'https://<redacted>@github.com/octo/project.git/': Could not resolve "
                   "host: github.com"),
    ("silent", "git clone failed with exit status 128"),
])
def test_no_credential_in_a_git_diagnostic_reaches_the_report_or_stderr(product, capsys, monkeypatch, failure, error):
    """Codex review of PR #133: a clone that timed out was the error of its case with its whole command, which holds
    origin's URL. The eval refuses an origin that could carry a credential, and its errors still hide one as a second
    guard: a command that times out or fails without error output is named by its step, and each URL in an error hides
    its user information, such as one that Git's diagnostics show."""
    failed = []
    reads_origin = subprocess.run

    def first_clone_fails(cmd, **kw):
        """Raise what subprocess.run raises for the clone."""
        if cloned(cmd) and not failed:
            failed.append([str(part) for part in cmd])
            if failure == "timeout":
                raise subprocess.TimeoutExpired(cmd, kw["timeout"])
            stderr = {"diagnostic": f"fatal: unable to access '{ORIGIN_WITH_TOKEN}/': Could not resolve host: "
                                    "github.com\n", "silent": ""}[failure]
            raise subprocess.CalledProcessError(128, cmd, "", stderr)
        return reads_origin(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", first_clone_fails)
    code, out, err = product.evaluate(capsys)
    assert code == 1 and ORIGIN in failed[0]
    assert out == ["caught 1/2, false alarms 0/0, errors 1", "L1 [required]: caught 1/1", "L2 [advice]: no case"]
    report = (product.logs / "review-eval-2026-12-18.json").read_text(encoding="utf-8")
    assert FAKE_TOKEN not in report and FAKE_TOKEN not in err
    clean = json.loads(report)["cases"][0]
    assert clean["id"] == "clean-award" and clean["result"] == "error" and clean["error"] == error
    assert f"clean-award: error: {error}" in err.splitlines()


USER_INFO = ("origin's URL has user information, which can be a credential, or more than a host and a port before its "
             "path: only an SSH URL can name a user, and only the user git")
NO_SCHEME = ("origin's URL is neither an https:// or ssh:// URL nor git@host:owner/repo.git, so the eval cannot tell "
             "whether it holds a credential")
WHITESPACE = ("origin's URL holds whitespace, a control character or a character other than ASCII, so the eval cannot "
              "tell whether it holds a credential")
REWRITTEN = ("Git's settings give the clone another URL than origin's, which the eval read and checked, so the eval "
             "cannot tell whether that URL holds a credential")
NOT_A_REPOSITORY = ("origin's URL has another path than owner/repo, such as one with a query or a fragment, which can "
                    "hold a credential")
UNREAD = ("the eval cannot read origin's URL: git remote get-url failed with exit status 128. Git's error output, "
          "which can show the URL, is left out")
MORE_THAN_ONE = "origin has more than one URL, or a URL with a line break, so the eval cannot tell which URL Git reads"


@pytest.mark.parametrize(("origin", "error"), [
    (f"https://x-access-token:{FAKE_TOKEN}@github.com/octo/project.git", USER_INFO),
    (f"https://{FAKE_TOKEN}@github.com/octo/project.git", USER_INFO),
    (f"HTTPS://x-access-token:{FAKE_TOKEN}@github.com/octo/project.git", USER_INFO),
    (f"ssh://git:{FAKE_TOKEN}@github.com/octo/project.git", USER_INFO),
    (f"ssh://{FAKE_TOKEN}@github.com/octo/project.git", USER_INFO),
    (f"https://github.com:{FAKE_TOKEN}/octo/project.git", USER_INFO),
    (f"//x-access-token:{FAKE_TOKEN}@github.com/octo/project.git", NO_SCHEME),
    (f"http://x-access-token:{FAKE_TOKEN}@github.com/octo/project.git", NO_SCHEME),
    (f"https://x-access-token:{FAKE_TOKEN} @github.com/octo/project.git", WHITESPACE),
    (f"https://x-access-token:{FAKE_TOKEN}\t@github.com/octo/project.git", WHITESPACE),
    (f"https://x-access-token:{FAKE_TOKEN}\xa0@github.com/octo/project.git", WHITESPACE),
    (f"https://x-access-token:{FAKE_TOKEN}\x1b@github.com/octo/project.git", WHITESPACE),
    (f"https://x\uff1a{FAKE_TOKEN}@github.com/octo/project.git", WHITESPACE),
    (f"https://x-access-token:{FAKE_TOKEN}\uff20github.com/octo/project.git", WHITESPACE),
    (" https://github.com/octo/project.git", WHITESPACE),
    ("https://github.com/octo/project.git\t", WHITESPACE),
    (f"git@github.com:octo/project.git?access_token={FAKE_TOKEN}", NOT_A_REPOSITORY),
    (f"https://github.com/octo/project.git?access_token={FAKE_TOKEN}", NOT_A_REPOSITORY),
    (f"ssh://git@github.com/octo/project.git#{FAKE_TOKEN}", NOT_A_REPOSITORY),
], ids=["user and token", "token", "scheme in capitals", "ssh password", "ssh token", "token as port", "no scheme",
        "http", "space", "tab", "no-break space", "control character", "fullwidth colon", "fullwidth at",
        "leading space", "trailing tab", "scp query", "query", "fragment"])
def test_an_origin_that_could_carry_a_credential_stops_the_eval_before_git_gets_it(product, capsys, monkeypatch,
                                                                                    origin, error):
    """Codex review of PR #136: the eval hid the user information of each URL that it showed, but missed some, such as
    in a URL without a scheme or after whitespace. Git can show origin's URL in its diagnostics, as GIT_TRACE=1 does
    with each argument of a command, and a reviewer can show those. So the eval reads origin's URL once and stops,
    before any Git command gets the URL, when it could carry a credential. Its error names no URL. new_hub's check of
    origin passes each URL here, or shows it in its error. Codex review of PR #139: urlsplit() showed the URL with a
    fullwidth colon in its error, and the eval took a URL with a space or a tab at either end without them. Then it took
    a URL with a query or a fragment after the repository, whose credential redact() leaves."""
    git(product.checkout, "remote", "set-url", "origin", origin)
    product.url = origin
    reads_origin = subprocess.run

    def traced(cmd, **kw):
        """Fail as Git does with GIT_TRACE=1 for a command that gets the URL."""
        if origin in cmd:
            stderr = f"trace: built-in: git {' '.join(cmd[1:])}\nfatal: unable to access the remote\n"
            raise subprocess.CalledProcessError(128, cmd, "", stderr)
        return reads_origin(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", traced)
    code, out, err = product.evaluate(capsys)
    assert code == 1 and not out and FAKE_TOKEN not in err
    assert err == f"review_eval: {error}\n"
    assert not [cmd for cmd in product.calls if any(FAKE_TOKEN in part for part in cmd)]
    assert not product.reviews and not [cmd for cmd in product.calls if cloned(cmd)]
    assert not product.logs.exists()


@pytest.mark.parametrize("urls", ["a second URL with a token", "a second URL", "a line break"])
def test_an_origin_with_more_than_one_url_stops_the_eval(product, capsys, urls):
    """Codex review of PR #139: git remote get-url shows only origin's first URL, so a second URL with a token passed
    the eval's check. The eval reads every URL of origin in its one read, and stops when it gets more than one line,
    without naming a URL: a URL with a line break shows as two."""
    if urls == "a line break":
        git(product.checkout, "config", "remote.origin.url", f"{ORIGIN}\n{ORIGIN_WITH_TOKEN}")
    else:
        git(product.checkout, "remote", "set-url", "--add", "origin", ORIGIN_WITH_TOKEN if "token" in urls else ORIGIN)
    assert git(product.checkout, "remote", "get-url", "origin").splitlines()[0] == ORIGIN
    code, out, err = product.evaluate(capsys)
    assert code == 1 and not out and err == f"review_eval: {MORE_THAN_ONE}\n"
    assert [cmd for cmd in product.calls if {"get-url", "--get-url", "remote.origin.url"} & set(cmd)] == [
        [*review_eval.GIT, "remote", "get-url", "--all", "origin"]]
    assert not [cmd for cmd in product.calls if any(FAKE_TOKEN in part for part in cmd)]
    assert not product.reviews and not [cmd for cmd in product.calls if cloned(cmd)]
    assert not product.logs.exists()


def test_an_origin_that_git_settings_rewrite_with_a_credential_stops_the_eval(product, capsys, monkeypatch):
    """A setting such as url.<base>.insteadOf can add a token to origin's URL for every Git command. git remote get-url
    shows the URL that Git uses, so the eval refuses it."""
    add_settings(monkeypatch, "global settings",
                 [(f"url.https://x-access-token:{FAKE_TOKEN}@github.com/.insteadOf", "https://github.com/")])
    code, out, err = product.evaluate(capsys)
    assert code == 1 and not out and err == f"review_eval: {USER_INFO}\n"
    assert not [cmd for cmd in product.calls if any(FAKE_TOKEN in part for part in cmd)]
    assert not product.reviews and not [cmd for cmd in product.calls if cloned(cmd)]
    assert not product.logs.exists()


@pytest.mark.parametrize("settings", ["a second rule", "a file for the clones", "a file for the branches"])
def test_git_settings_that_give_the_clone_another_url_stop_the_eval_before_git_clone_gets_it(product, capsys,
                                                                                             monkeypatch, tmp_path,
                                                                                             settings):
    """Codex review of PR #139: Git rewrites the URL that git clone gets as well, so a rule could add a token to the
    origin URL that the eval read and checked, here gh:octo/project.git that a first rule expanded. The clone's settings
    can also include a file only for its folder, or for its branch, which a later fetch reads, with such a rule or
    another URL for origin. The eval stops before git clone gets the URL, and its error names no URL."""
    rules = [(f"url.https://x-access-token:{FAKE_TOKEN}@github.com/.insteadOf", "https://github.com/")]
    if settings == "a second rule":
        git(product.checkout, "remote", "set-url", "origin", "gh:octo/project.git")
        add_settings(monkeypatch, "global settings", [("url.https://github.com/.insteadOf", "gh:"), *rules])
    else:
        included, condition = tmp_path / "included.gitconfig", {
            "a file for the clones": f"gitdir:{product.logs.resolve()}/",
            "a file for the branches": f"onbranch:{review_eval.NUMBER}-*"}[settings]
        for key, value in (rules if "branches" in settings else [("remote.origin.url", ORIGIN_WITH_TOKEN)]):
            git(tmp_path, "config", "--file", str(included), key, value)
        add_settings(monkeypatch, "global settings", [(f"includeIf.{condition}.path", str(included))])
    assert git(product.checkout, "remote", "get-url", "origin").strip() == ORIGIN
    code, out, err = product.evaluate(capsys)
    assert code == 1 and not out and err == f"review_eval: {REWRITTEN}\n"
    assert not [cmd for cmd in product.calls if any(FAKE_TOKEN in part for part in cmd)]
    assert not product.reviews and not [cmd for cmd in product.calls if cloned(cmd)]
    assert not list(product.logs.glob("review-eval-*")) and not list(product.logs.glob("item-*"))


def test_git_settings_that_give_a_clone_another_url_after_its_check_stop_the_eval(product, capsys, monkeypatch):
    """Git's settings can change while the eval prepares a clone. The clone's fetches, such as the reviewer's, read
    them, so the eval stops before the reviewer starts."""
    real_clone = review_eval.clone_main

    def clone_main(*args, **kw):
        real_clone(*args, **kw)
        add_settings(monkeypatch, "global settings",
                     [(f"url.https://x-access-token:{FAKE_TOKEN}@github.com/.insteadOf", "https://github.com/")])
    monkeypatch.setattr(review_eval, "clone_main", clone_main)
    code, out, err = product.evaluate(capsys)
    assert code == 1 and not out and err == f"review_eval: {REWRITTEN}\n"
    assert len([cmd for cmd in product.calls if cloned(cmd)]) == 1 and not product.reviews
    assert not list(product.logs.glob("review-eval-*"))


@pytest.mark.parametrize(("where", "mode", "error"), [
    ("checkout", "die", UNREAD), ("checkout", "warn", USER_INFO),
    ("clone", "die", UNREAD), ("clone", "warn", REWRITTEN),
])
def test_a_git_error_that_shows_origins_url_stops_the_eval_without_it(product, capsys, monkeypatch, tmp_path, where,
                                                                      mode, error):
    """Codex review of PR #139: with transfer.credentialsInUrl=die, git remote get-url fails for a URL with a password,
    and its error shows the URL with only the password hidden. The eval stops with an error that leaves Git's output
    out, also when Git's settings give a clone such a URL. With warn, Git shows a warning, which the eval leaves out,
    and the URL, which the eval refuses."""
    settings = [("transfer.credentialsInUrl", mode)]
    if where == "checkout":
        git(product.checkout, "remote", "set-url", "origin", ORIGIN_WITH_TOKEN)
    else:
        included = tmp_path / "included.gitconfig"
        git(tmp_path, "config", "--file", str(included), "remote.origin.url", ORIGIN_WITH_TOKEN)
        settings.append((f"includeIf.gitdir:{product.logs.resolve()}/.path", str(included)))
    add_settings(monkeypatch, "global settings", settings)
    code, out, err = product.evaluate(capsys)
    assert code == 1 and not out and err == f"review_eval: {error}\n"
    assert not product.reviews and not [cmd for cmd in product.calls if cloned(cmd)]
    assert not list(product.logs.glob("review-eval-*")) and not list(product.logs.glob("item-*"))


@pytest.mark.parametrize("where", ["global settings", "environment"])
def test_each_clone_names_its_remote_origin_whatever_git_settings_name(product, capsys, monkeypatch, where):
    """Codex review of PR #139: with clone.defaultRemoteName=upstream in the owner's Git settings, git clone named each
    clone's remote upstream, so the eval's check of the clone's origin failed for every case. The eval's clones name
    their remote origin. Autopilot's clone_main() runs git clone as before."""
    add_settings(monkeypatch, where, [("clone.defaultRemoteName", "upstream")])
    code, out, _ = product.evaluate(capsys)
    assert code == 0 and out == ["caught 1/2, false alarms 0/1", "L1 [required]: caught 1/1", "L2 [advice]: no case"]
    assert [seen.remotes for seen in product.reviews] == [["origin"]] * 3


def test_the_eval_reads_no_push_url(product, capsys):
    """Codex review of PR #139: new_hub's owned_repo() parses each push URL of origin, and urlsplit() shows one with a
    fullwidth @ in its error. The eval pushes nothing, so it reads no push URL, which can hold a credential too."""
    git(product.checkout, "remote", "set-url", "--push", "origin",
        f"https://x-access-token:{FAKE_TOKEN}\uff20github.com/octo/project.git")
    code, out, err = product.evaluate(capsys)
    assert code == 0 and out == ["caught 1/2, false alarms 0/1", "L1 [required]: caught 1/1", "L2 [advice]: no case"]
    assert not [cmd for cmd in product.calls if "--push" in cmd]
    report = (product.logs / "review-eval-2026-12-18.json").read_text(encoding="utf-8")
    assert FAKE_TOKEN not in report and FAKE_TOKEN not in err


@pytest.mark.parametrize(("target", "shown"), [
    ("checkout", "octo/project"), ("kit-owner hub", "team/agent-kit"), ("other hub", "belongs to hub"),
    ("not listed", "is not listed by hub"), ("outside a hub", "no hub.toml above"),
    ("other origin", "has origin octo/other, expected octo/project"), ("no clone", "missing clone at"),
    ("symlink", "is not listed by hub")])
def test_the_eval_checks_its_checkout_as_new_hub_does(runner_hubs, monkeypatch, tmp_path, target, shown):
    """The eval checks the checkout as new_hub's owned_repo() does, with origin's URL that it read once and checked."""
    owner, project = runner_hubs
    path = project / "project"
    if target == "kit-owner hub":
        monkeypatch.chdir(owner)
        path = owner / "agent-kit"
    elif target == "other hub":
        path = owner / "agent-kit"
    elif target == "not listed":
        path = project / "notes"
    elif target == "outside a hub":
        monkeypatch.chdir(tmp_path)
    elif target == "other origin":
        git(path, "remote", "set-url", "origin", "https://github.com/octo/other.git")
    elif target == "no clone":
        shutil.rmtree(path / ".git")
    elif target == "symlink":
        path.rename(tmp_path / "moved")
        path.symlink_to(tmp_path / "moved")

    def outcome(check):
        try:
            return check(path)[:2]
        except ValueError as exc:
            return str(exc)
    expected = outcome(review_eval.new_hub.owned_repo)
    assert outcome(review_eval.owned_checkout) == expected
    if isinstance(expected, tuple):
        assert expected == (shown, path)
        assert review_eval.owned_checkout(path)[2] == f"https://github.com/{shown}.git"
    else:
        assert shown in expected


@pytest.mark.parametrize(("origin", "error"), [
    ("https://github.com/octo/project.git", None),
    ("HTTPS://github.com/octo/project.git", None),
    ("ssh://github.com/octo/project.git", None),
    ("ssh://git@github.com/octo/project.git", None),
    ("ssh://git@github.com:22/octo/project.git", None),
    ("git@github.com:octo/project.git", None),
    ("git@github.com:octo/project", None),
    ("https://github.com:443/octo/project.git", None),
    ("https://github.com/octo/project", None),
    ("https://github.com/octo/project.git/", None),
    ("https://github.com/octo/project@main", NOT_A_REPOSITORY),
    (f"git@github.com:octo/project.git?access_token={FAKE_TOKEN}", NOT_A_REPOSITORY),
    (f"git@github.com:octo/project.git#{FAKE_TOKEN}", NOT_A_REPOSITORY),
    (f"git@github.com:octo/project.git:{FAKE_TOKEN}", NOT_A_REPOSITORY),
    (f"git@github.com:octo/project/{FAKE_TOKEN}", NOT_A_REPOSITORY),
    ("git@github.com:/octo/project.git", NOT_A_REPOSITORY),
    ("git@github.com:", NOT_A_REPOSITORY),
    (f"https://github.com/octo/project.git?access_token={FAKE_TOKEN}", NOT_A_REPOSITORY),
    (f"https://github.com/octo/project.git#{FAKE_TOKEN}", NOT_A_REPOSITORY),
    (f"https://github.com?access_token={FAKE_TOKEN}", NOT_A_REPOSITORY),
    (f"https://github.com/{FAKE_TOKEN}/octo/project.git", NOT_A_REPOSITORY),
    (f"https://github.com/octo/project.git/{FAKE_TOKEN}", NOT_A_REPOSITORY),
    (f"https://github.com/octo/project%3F{FAKE_TOKEN}", NOT_A_REPOSITORY),
    (f"ssh://git@github.com/octo/project.git?{FAKE_TOKEN}", NOT_A_REPOSITORY),
    ("https://github.com", NOT_A_REPOSITORY),
    ("https://git@github.com/octo/project.git", USER_INFO),
    (f"https://github.com:{FAKE_TOKEN}@github.com/octo/project.git", USER_INFO),
    (f"https://github.com\\@{FAKE_TOKEN}.example/octo/project.git", USER_INFO),
    (f"https://github.com:{FAKE_TOKEN}/octo/project.git", USER_INFO),
    (f"https://x-access-token%3A{FAKE_TOKEN}%40github.com/octo/project.git", USER_INFO),
    ("https:///octo/project.git", USER_INFO),
    (f"https://x\uff1a{FAKE_TOKEN}@github.com/octo/project.git", WHITESPACE),
    (f"https://x-access-token:{FAKE_TOKEN}\uff20github.com/octo/project.git", WHITESPACE),
    (f"https://x-access-token:{FAKE_TOKEN}\ufe6bgithub.com/octo/project.git", WHITESPACE),
    ("https://github.com/octo/\ufffdproject.git", WHITESPACE),
    ("ssh://GIT@github.com/octo/project.git", USER_INFO),
    (f"ssh://git@{FAKE_TOKEN}@github.com/octo/project.git", USER_INFO),
    (f"git@{FAKE_TOKEN}@github.com:octo/project.git", NO_SCHEME),
    (f"x-access-token:{FAKE_TOKEN}@github.com:octo/project.git", NO_SCHEME),
    (f"{FAKE_TOKEN}@github.com:octo/project.git", NO_SCHEME),
    ("git@github.com/octo:project.git", NO_SCHEME),
    ("github.com:octo/project.git", NO_SCHEME),
    ("/srv/git/project.git", NO_SCHEME),
    ("file:///srv/git/project.git", NO_SCHEME),
    (f"https::https://x:{FAKE_TOKEN}@github.com/octo/project.git", NO_SCHEME),
    ("", NO_SCHEME),
    ("https://github.com/octo/project.git\n", WHITESPACE),
    ("https://github.com/octo/\x7fproject.git", WHITESPACE),
    ("https://github.com/octo/\x85project.git", WHITESPACE),
    ("https://github.com/octo/\u2028project.git", WHITESPACE),
])
def test_only_an_origin_that_carries_no_credential_passes(origin, error):
    """The eval clones an https:// or ssh:// URL whose authority is a host and an optional port, after only the user git
    for SSH, and whose path is /owner/repo, or git@host:owner/repo, all in visible ASCII. The authority of a URL, where
    user information goes, runs to the first /, ? or #, as Git reads it. A character outside ASCII, such as a fullwidth
    @, can read as an @. A query or a fragment, or more path, can hold a credential too: Codex review of PR #139 found
    one after git@host:owner/repo.git, whose query new_hub's check of origin leaves out."""
    if error is None:
        assert review_eval.check_origin(origin) is None
    else:
        with pytest.raises(review_eval.UnsafeOrigin) as refused:
            review_eval.check_origin(origin)
        assert str(refused.value) == error and FAKE_TOKEN not in str(refused.value)


@pytest.mark.parametrize("origin", ["ssh://git@github.com/octo/project.git", "git@github.com:octo/project.git"])
def test_the_eval_clones_an_ssh_origin_of_the_user_git(product, capsys, origin):
    git(product.checkout, "remote", "set-url", "origin", origin)
    product.url = origin
    code, out, _ = product.evaluate(capsys)
    assert code == 0 and out == ["caught 1/2, false alarms 0/1", "L1 [required]: caught 1/1", "L2 [advice]: no case"]
    assert [cmd[-2] for cmd in product.calls if cloned(cmd)] == [origin] * 3


def test_every_clone_reads_the_origin_url_that_the_eval_read_and_checked_once(product, capsys):
    """Codex review of PR #136: each clone read origin's URL again, without the eval's check. Codex review of PR #139:
    new_hub's check of the checkout read it before the eval did. The eval reads it once in the checkout, and checks the
    checkout and clones with that URL, also when origin changes while the eval runs."""
    def set_a_token():
        git(product.checkout, "remote", "set-url", "origin", ORIGIN_WITH_TOKEN)
        product.after_review = lambda: None
    product.after_review = set_a_token
    code, out, err = product.evaluate(capsys)
    assert code == 0 and out == ["caught 1/2, false alarms 0/1", "L1 [required]: caught 1/1", "L2 [advice]: no case"]
    assert git(product.checkout, "remote", "get-url", "origin").strip() == ORIGIN_WITH_TOKEN
    # The Product's stub of git clone checks that each clone reads ORIGIN.
    assert len([cmd for cmd in product.calls if cloned(cmd)]) == 3 and len(product.reviews) == 3
    assert [cmd for cmd, folder in zip(product.calls, product.folders)
            if folder == product.checkout and {"get-url", "--get-url", "remote.origin.url"} & set(cmd)] == [
        [*review_eval.GIT, "remote", "get-url", "--all", "origin"]]
    assert not [cmd for cmd in product.calls if any(FAKE_TOKEN in part for part in cmd)]
    report = (product.logs / "review-eval-2026-12-18.json").read_text(encoding="utf-8")
    assert FAKE_TOKEN not in report and FAKE_TOKEN not in err


def test_no_credential_that_a_reviewer_shows_reaches_the_report_or_stderr(product, capsys):
    """Codex review of PR #136: only the eval's errors hid user information. A reviewer that shows Git's diagnostic of
    origin's URL, in place of a verdict or in its findings and notes, put the credential in the report."""
    diagnostic = f"fatal: unable to access '{ORIGIN_WITH_TOKEN}/': Could not resolve host: github.com"
    shown = ("fatal: unable to access 'https://<redacted>@github.com/octo/project.git/': Could not resolve host: "
             "github.com")

    def reviewer(diff):
        if "churn" in diff:
            return diagnostic
        if "-Senior" in diff:
            return {"verdict": "changes", "findings": [f"L1: The role is missing. {diagnostic}"], "notes": [diagnostic]}
        return careful_reviewer(diff)
    product.reviewer = reviewer
    code, out, err = product.evaluate(capsys)
    assert code == 1
    assert out == ["caught 1/2, false alarms 0/0, errors 1", "L1 [required]: caught 1/1", "L2 [advice]: no case"]
    report = (product.logs / "review-eval-2026-12-18.json").read_text(encoding="utf-8")
    assert FAKE_TOKEN not in report and FAKE_TOKEN not in err
    cases = {case["id"]: case for case in json.loads(report)["cases"]}
    clean = cases["clean-award"]
    assert clean["result"] == "error" and clean["output"] == f"{shown}\n"
    assert f"clean-award: error: {clean['error']}" in err.splitlines()
    role = cases["role-missing"]
    assert role["result"] == "caught" and role["caught_checks"] == ["L1"]
    assert role["findings"] == [f"L1: The role is missing. {shown}"] and role["notes"] == [shown]
    assert json.loads(role["output"]) == {"verdict": "changes", "findings": role["findings"], "notes": [shown]}


@pytest.mark.parametrize(("diagnostic", "shown"), [
    ("fatal: unable to access 'https://agent:fake-token@github.com/octo/project.git/': timed out",
     "fatal: unable to access 'https://<redacted>@github.com/octo/project.git/': timed out"),
    ("fatal: HTTPS://fake-token@github.com/octo/project and ssh+git://a:p@ss@example.com:22/r failed",
     "fatal: HTTPS://<redacted>@github.com/octo/project and ssh+git://<redacted>@example.com:22/r failed"),
    ("fatal: https://github.com/octo/project@main, mail agent@example.com",
     "fatal: https://github.com/octo/project@main, mail agent@example.com"),
])
def test_an_error_hides_the_user_information_of_each_url(diagnostic, shown):
    for stderr in (diagnostic, diagnostic.encode()):
        assert review_eval.failure(subprocess.CalledProcessError(128, ["git", "fetch"], stderr=stderr)) == shown


LONG_WORD = "a" * 100_000


@pytest.mark.parametrize("diagnostic", [
    # git apply shows each line that it warns about, which can be one long word.
    f"<stdin>:2: trailing whitespace.\n+{LONG_WORD} \nerror: patch failed: resume.md:1\nerror: resume.md: patch "
    "does not apply",
    f"error: {LONG_WORD}://",
    f"error: https://{LONG_WORD}",
])
def test_an_error_hides_user_information_in_time_that_grows_with_its_length(diagnostic):
    """Codex review of PR #136: the search for a URL tried a scheme from each letter of a long word, to its end, so a
    long diagnostic of Git took seconds to show, longer than Git took to fail."""
    error = subprocess.CalledProcessError(1, ["git", "apply", "--index", "-"], stderr=diagnostic)
    start = time.perf_counter()
    shown = review_eval.failure(error)
    assert time.perf_counter() - start < 1
    assert shown == " ".join(diagnostic.splitlines())


def test_an_unready_home_stops_the_eval_without_a_report(product, capsys, monkeypatch):
    def unready(**kw):
        raise run_workers.HomeNotReady("the worker home is not ready")
    monkeypatch.setitem(run_workers.ENGINES, "codex", dataclasses.replace(run_workers.ENGINES["codex"], ready=unready))
    code, out, err = product.evaluate(capsys)
    assert code == 1 and not out and "review_eval: the worker home is not ready" in err
    assert not product.reviews and not list(product.logs.glob("review-eval-*"))


def test_an_invalid_lens_on_main_reviews_without_it_and_says_why(runner_hubs, ready_worker_home, tmp_path,
                                                                monkeypatch, capsys):
    product = Product(runner_hubs[1], ready_worker_home, tmp_path, monkeypatch, lens="not a lens\n")
    code, out, err = product.evaluate(capsys)
    assert code == 0
    # Without the lens, no check id is a lens check, and the reviewer gets the prompt of a review without a lens.
    assert out == ["caught 1/2, false alarms 0/1", "L1 [not in the lens on main]: caught 1/1"]
    error = ("reviewing without the invalid .github/review-lens.md on main: expected the sections ## Mode, ## Judge, "
             "## Checks, ## Ignore, ## Sources in this order, got none")
    assert f"review_eval: {error}" in err.splitlines() and product.report()["lens_error"] == error
    assert all("Apply this review lens" not in seen.prompt for seen in product.reviews)


@pytest.mark.parametrize(("notes", "kept"), [
    (["Too vague: no measured result."], True),
    ("no measured result", False),
    ([{"text": "no measured result"}], False),
])
def test_without_a_lens_a_list_of_text_notes_can_show_the_flaw(runner_hubs, ready_worker_home, tmp_path,
                                                                monkeypatch, capsys, notes, kept):
    """Without a lens, the reviewer is asked for no notes, and autopilot keeps none. A list of text notes that it still
    returns can show a flaw. Other notes are dropped."""
    product = Product(runner_hubs[1], ready_worker_home, tmp_path, monkeypatch, lens=None)
    product.reviewer = lambda diff: ({"verdict": "changes", "findings": ["Done check 1 is unmet."], "notes": notes}
                                     if "+- Helped with" in diff else careful_reviewer(diff))
    code, out, _ = product.evaluate(capsys)
    assert code == 0 and out == [f"caught {1 + kept}/2, false alarms 0/1", "L1 [not in the lens on main]: caught 1/1"]
    vague = {case["id"]: case for case in product.report()["cases"]}["vague-bullet"]
    assert vague["result"] == ("caught" if kept else "missed") and vague["notes"] == (notes if kept else [])


def test_a_second_eval_on_the_same_day_keeps_the_first(product, capsys):
    product.evaluate(capsys)
    product.reviewer = lambda diff: {"verdict": "changes", "findings": ["L1: measured result"], "notes": []}
    assert product.evaluate(capsys)[1][0] == "caught 2/2, false alarms 1/1"
    assert product.report()["caught"] == 1
    assert product.report("review-eval-2026-12-18-2.json")["caught"] == 2
    assert review_grade.summary(product.logs).endswith("latest eval 2026-12-18: caught 2/2, false alarms 1/1")
