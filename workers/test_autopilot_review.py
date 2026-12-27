"""Exercise the review step: the reviewer command, its diff, verdict parsing and the invalid-review budget."""
import json
import re
import subprocess
import sys
import tomllib
import tracemalloc
from pathlib import Path
from types import SimpleNamespace

import pytest

import autopilot as ap
import autopilot_review
import review_grade
import review_lens
import run_workers
import setup_claude_home
import setup_codex_home
import test_review_lens
from autopilot_review import parse_review
from review_lens import parse_lens
from test_review_lens import LENS, blocking
from test_autopilot import (COMMIT, HEAD, TLS, claude_world, fail_reads, inline_job, labels, ready_claude_home,
                            ready_worker_home, reasons, runner_hubs, world)
from test_setup_claude_home import (held_slots, local_claude_runs, undenied_store_outside_the_root,
                                    watch_temp_folders)
from test_setup_codex_home import NESTED_ARRAYS, SANDBOX_MODE, TOML_1_1, codex_config_in, selected_profile, trust

REAL_RUN = subprocess.run


@pytest.fixture(autouse=True)
def local_claude_reviews(monkeypatch, tmp_path_factory):
    """Claude reviews also run in the world whose stack builds with Codex. Every test home, including
    ready_worker_home's, which autouse fixtures precede, gets fixed git settings."""
    local_claude_runs(monkeypatch, tmp_path_factory.mktemp("runs"))


def test_home_lost_preparing_review_stops_before_reviewer(world, ready_worker_home, monkeypatch):
    def run(cmd, **kw):
        result = world.run(cmd, **kw)
        if cmd[:2] == ["git", "diff"]:
            (ready_worker_home.parent / "claude worker home/settings.json").unlink()
        return result
    monkeypatch.setattr(subprocess, "run", run)
    assert world.execute("--reviewer", "claude") == 1
    assert not world.prompts and not ap.tags(world.prs[0])


@pytest.mark.parametrize("reviewer", ["codex", "claude"])
def test_review_runs_the_reviewer_through_the_function_that_review_eval_shares(world, monkeypatch, reviewer):
    """review_eval.py measures this reviewer, so both call run_review. Autopilot adds its checks of the live PR."""
    calls = []

    def run_review(wt, scratch, *args, ready=None, invalid=None, out=None):
        calls.append((*args[:3], args[3]["number"], ready is not None, invalid is not None))
        return real(wt, scratch, *args, ready=ready, invalid=invalid, out=out)
    real = autopilot_review.run_review
    monkeypatch.setattr(autopilot_review, "run_review", run_review)
    assert world.execute("--reviewer", reviewer) == 0 and world.has("gh", "pr", "merge")
    assert calls == [(reviewer, str(world.repo), HEAD, 1, True, True)]


@pytest.mark.parametrize("reviewer", ["codex", "claude"])
def test_review_to_merge_on_reviewed_head(world, reviewer):
    rc = world.execute("--reviewer", reviewer)
    assert rc == 0 and world.has("gh", "pr", "merge")
    assert not ap.tags(world.prs[0])
    assert len(world.prompts) == 1 and "Must work 1" in world.prompts[0]
    assert world.has(reviewer) and not any("--admin" in cmd for cmd in world.calls)
    assert all(len(r) == 5 and r[4] for r in world.rows())
    assert any(r[2] == "merge" and HEAD in " ".join(r) for r in world.rows())
    if reviewer == "claude":
        cmd = next(c for c in world.calls if c[0] == "claude")
        assert cmd[cmd.index("--output-format") + 1] == "json"
        assert cmd[cmd.index("--setting-sources") + 1] == "user"  # the PR cannot supply hooks or settings
        schema = json.loads(cmd[cmd.index("--json-schema") + 1])
        assert set(schema["required"]) == {"verdict", "findings"}
        assert set(schema["properties"]["verdict"]["enum"]) == {"approve", "changes"}
        assert schema["properties"]["findings"]["type"] == "array"


def test_claude_review_names_binary_and_oversized_files_without_their_bodies(world, monkeypatch, tmp_path):
    repo = tmp_path / "pr"
    repo.mkdir()

    def git(*args):
        REAL_RUN(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=repo, check=True,
                 capture_output=True)

    def write(path, content):
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_bytes(content)

    skipped = {
        "public/assets/tracks/case1.json": (json.dumps([[f / 24] * 16 for f in range(17_000)]).encode(), "1",
                                            False),
        "wide.txt": (b"w" * 12_000 + b"\n", "1", False),
        "tall.txt": ((b"t" * 99 + b"\n") * 3_000, "3,000", False),
        "latin1.txt": ("café\n".encode("latin-1") * 50_000, "50,000", False),
        "piece.glb": (b"glTF\x02\x00\x00\x00" + bytes(1_000), "N/A (binary)", False),
        "manual.pdf": (b"%PDF-1.7\n" + bytes(500), "N/A (binary)", False),
        "retired.json": (b"[" + b"0," * 150_000 + b"0]", "1", True),
        "retired.glb": (b"glTF\x02\x00\x00\x00" + bytes(range(256)) * 8, "N/A (binary)", True),
    }
    git("init", "-q", "-b", "main")
    git("config", "color.diff", "always")
    git("config", "diff.astext.textconv", "head -c 8")
    git("config", "diff.submodule", "log")
    git("config", "diff.ignoreSubmodules", "all")
    write(".gitattributes", b"*.pdf diff=astext\n")
    write("src/app.py", b"print('old')\n")
    for path, (content, _, deleted) in skipped.items():
        if deleted:
            write(path, content)
    git("add", "-A")
    git("update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},vendor/lib")
    git("commit", "-qm", "base")
    git("switch", "-qc", "topic")
    for path, (content, _, deleted) in skipped.items():
        if deleted:
            (repo / path).unlink()
        else:
            write(path, content)
    write("src/app.py", b"print('reviewed')\n")
    write("notes.txt", "café\n".encode("latin-1"))
    git("add", "-A")
    git("update-index", "--add", "--cacheinfo", f"160000,{'2' * 40},vendor/lib")
    git("commit", "-qm", "topic")

    copies, git_output = {}, []

    def run(cmd, **kw):
        if cmd[:2] in (["git", "diff"], ["git", "cat-file"]):
            result = REAL_RUN(cmd, **{**kw, "cwd": repo})
            git_output.append(result.stdout)
            return result
        if cmd[0] == "claude":
            copies.update((p, Path(p).read_bytes()) for p in re.findall(r" at (/.+?) if you need it", kw["input"]))
        return world.run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    assert world.execute("--reviewer", "claude") == 0 and world.has("gh", "pr", "merge")

    prompt = world.prompts[0]
    assert "+print('reviewed')" in prompt and "+caf\ufffd" in prompt and "\x1b[" not in prompt
    sections = prompt.split("diff --git ")
    for path, (content, lines, deleted) in skipped.items():
        section = next(s for s in sections if s.startswith(f"a/{path} b/{path}"))
        assert f"File size {len(content):,} bytes, line count {lines}." in section
        assert len(section) < 1_000
        assert not deleted or copies[re.search(r" at (/.+?) if you need it", section)[1]] == content
    assert "vendor/lib" in prompt and "2222222" in prompt
    kept_binaries = [content for content, lines, deleted in skipped.values()
                     if lines == "N/A (binary)" and not deleted]
    assert not any(content in out for content in kept_binaries for out in git_output if isinstance(out, bytes))


# Only "\n" ends a line, as in git diff and the REVIEW_DIFF_MAX_LINE check. Counts match the old
# len(data.splitlines()) for "\n" and "\r\n" files; a lone "\r" no longer ends a line.
ROWS = 1_000_000
@pytest.mark.parametrize("content, lines, as_before", [
    (b"0,0\n" * ROWS, ROWS, True),
    (b"0,0\n" * (ROWS - 1) + b"0,0", ROWS, True),
    (b"0,0\r\n" * ROWS, ROWS, True),
    (b"0,0\r\n" * (ROWS - 1) + b"0,0", ROWS, True),
    (b"0\v0\f0\x1c0\n" * ROWS, ROWS, True),
    (b"0,0\r" * ROWS, 1, False),
], ids=["lf", "lf-unterminated", "crlf", "crlf-unterminated", "other-separators", "lone-cr"])
def test_skipped_text_line_count_counts_newlines_without_splitting(monkeypatch, tmp_path, content, lines,
                                                                   as_before):
    diff = (b"diff --git a/rows.csv b/rows.csv\nnew file mode 100644\nindex 0000000..1234567\n"
            b"--- /dev/null\n+++ b/rows.csv\n@@ -0,0 +1 @@\n+" + b"x" * 10_001 + b"\n")

    def run(cmd, **kw):
        out = diff if cmd[:2] == ["git", "diff"] else content
        assert cmd[:2] == ["git", "diff"] or cmd == ["git", "cat-file", "blob", "1234567"]
        return subprocess.CompletedProcess(cmd, 0, out, b"")
    monkeypatch.setattr(autopilot_review, "run", run)

    # Measure only what review_diff adds, and leave tracing on if -X tracemalloc started it.
    tracing = tracemalloc.is_tracing()
    if not tracing:
        tracemalloc.start()
    tracemalloc.reset_peak()
    before = tracemalloc.get_traced_memory()[0]
    try:
        prompt = autopilot_review.review_diff(tmp_path)
        peak = tracemalloc.get_traced_memory()[1] - before
    finally:
        if not tracing:
            tracemalloc.stop()

    assert f"File size {len(content):,} bytes, line count {lines:,}." in prompt
    assert as_before == (lines == len(content.splitlines()))
    assert peak < len(content) // 10


APPROVAL = '{"verdict":"approve","findings":[{"severity":"info","message":"Check CI."}]}'
FENCED_APPROVAL = "```json\n" + APPROVAL + "\n```\n\n"

@pytest.mark.parametrize("output", [APPROVAL, FENCED_APPROVAL], ids=["bare", "pr-27-fence"])
def test_text_review_verdict(output):
    assert parse_review(output, "codex") == json.loads(APPROVAL)


# Codex output on 3d_experiment_w_sculta PR #76, recorded as invalid with "Extra data".
SCULTA_76_REVIEW = """\
{"verdict":"changes","findings":["Continue opens the wrong case after a caravan reload.","Caravan entry decodes and validates the collapse recording twice.","The proof predates the final clue objects."]}

Full review comments:

- [P1] Make Continue reopen the saved caravan case — …/tests/e2e/case2/caravan-stop.spec.ts:21-25
"""


SCULTA_76_FINDINGS = [
    "Continue opens the wrong case after a caravan reload.",
    "Caravan entry decodes and validates the collapse recording twice.",
    "The proof predates the final clue objects.",
]


def test_codex_full_review_comments_heading():
    assert parse_review(SCULTA_76_REVIEW, "codex") == {"verdict": "changes", "findings": [
        *SCULTA_76_FINDINGS,
        "- [P1] Make Continue reopen the saved caravan case — …/tests/e2e/case2/caravan-stop.spec.ts:21-25",
    ]}


def test_codex_verdict_without_comments_section():
    verdict = SCULTA_76_REVIEW.split("\n\n")[0]
    assert parse_review(verdict, "codex") == {"verdict": "changes", "findings": SCULTA_76_FINDINGS}


@pytest.mark.parametrize("heading", ["Review comment:", "Review comments:", "Full review comments:"])
@pytest.mark.parametrize("verdict", [APPROVAL + "\n\n", FENCED_APPROVAL], ids=["bare", "fenced"])
def test_codex_comments_heading(verdict, heading):
    review = parse_review(f"{verdict}{heading}\n\n- Fix empty input\n", "codex")
    assert review == {"verdict": "changes", "findings": [*json.loads(APPROVAL)["findings"], "- Fix empty input"]}


@pytest.mark.parametrize("output", [
    FENCED_APPROVAL + FENCED_APPROVAL, "Review:\n" + FENCED_APPROVAL,
    APPROVAL + "\nLooks good.", APPROVAL.replace("approve", "maybe"),
    '{"verdict":"approve","findings":[NaN]}',
], ids=["two-blocks", "leading-prose", "trailing-prose", "wrong-verdict", "invalid-number"])
def test_invalid_text_verdict(output):
    with pytest.raises(ValueError):
        parse_review(output, "codex")


@pytest.mark.parametrize("fields", [
    {}, {"structured_output": {"verdict": "maybe", "findings": []}},
    {"structured_output": {"verdict": "approve", "findings": "none"}},
    {"is_error": True, "structured_output": json.loads(APPROVAL)},
])
def test_claude_requires_a_valid_structured_field(fields):
    output = json.dumps({"type": "result", "subtype": "success", "result": APPROVAL, **fields})
    with pytest.raises(ValueError):
        parse_review(output, "claude")


@pytest.mark.parametrize("reviewer", ["claude", "codex"])
def test_two_invalid_reviews_pause_the_pr_across_restarts(world, reviewer):
    world.verdict = {"verdict": "approve"}  # missing required findings
    world.after_review = lambda: world.advance_head(COMMIT)
    world.execute("--reviewer", reviewer, "--hours", "0.0002")
    assert len(world.prompts) == 1 and ap.tags(world.prs[0]) == {"autopilot-invalid-review-1"}
    assert world.execute("--reviewer", reviewer) == 0
    assert len(world.prompts) == 2 and "needs-owner" in ap.tags(world.prs[0])
    assert "autopilot-invalid-review-2" in ap.tags(world.prs[0])
    assert "needs-owner" not in ap.tags(world.issues[0])
    assert not world.has("gh", "pr", "merge") and not world.has("git", "push")


def test_valid_second_review_can_merge(world):
    world.verdict = {"verdict": "maybe", "findings": []}
    world.after_review = lambda: setattr(world, "verdict", json.loads(APPROVAL))
    assert world.execute("--reviewer", "claude") == 0
    assert len(world.prompts) == 2 and world.has("gh", "pr", "merge")
    assert ap.tags(world.prs[0]) == {"autopilot-invalid-review-1"}


@pytest.mark.parametrize("failure", ["nonzero-exit", "missing-output"])
def test_reviewer_without_output_uses_invalid_verdict_budget(world, monkeypatch, failure):
    def run(cmd, **kw):
        result = world.run(cmd, **kw)
        if "review" in cmd:
            Path(cmd[cmd.index("-o") + 1]).unlink()
            if failure == "nonzero-exit":
                raise subprocess.CalledProcessError(1, cmd)
        return result
    monkeypatch.setattr(subprocess, "run", run)
    assert world.execute() == 0
    assert len(world.prompts) == 2
    assert ap.tags(world.prs[0]) == {"autopilot-invalid-review-1", "autopilot-invalid-review-2", "needs-owner"}


def test_reviewer_native_comments_always_start_a_fix(world, monkeypatch, ready_worker_home):
    monkeypatch.setenv("CODEX_HOME", str(world.repo.parent / "owner"))
    codex_runs = []
    def rendered(cmd, **kw):
        if cmd[0] == "codex":
            assert Path(kw["env"]["CODEX_HOME"]) == ready_worker_home
            assert "--ignore-user-config" not in cmd
            codex_runs.append("review" if "review" in cmd else "fix")
        result = world.run(cmd, **kw)
        if "review" in cmd:
            file = Path(cmd[cmd.index("-o") + 1])
            file.write_text(file.read_text() + "\n\nReview comment:\n\n- Fix empty input")
        if cmd[:2] == ["git", "push"]:
            world.issues[0]["state"] = "CLOSED"
        return result
    monkeypatch.setattr(subprocess, "run", rendered)
    assert world.execute() == 0
    assert codex_runs == ["review", "fix"]
    assert world.has("git", "push") and not world.has("gh", "pr", "merge")
    assert "Fix empty input" in world.prompts[-1]


def test_codex_review_reads_the_checkout_under_the_review_profile(tmp_path, ready_worker_home):
    """A review reads PR content that a worker wrote. If it could read a credential, it could quote it in the review
    that autopilot posts on the PR. -s read-only would make Codex ignore the profile and read every file."""
    instruction, result = tmp_path / "instructions.txt", tmp_path / "verdict.json"
    cmd = autopilot_review.codex_review_cmd(instruction, result)
    assert cmd[:3] == ["codex", "exec", "review"] and cmd[cmd.index("--base") + 1] == "main"
    assert selected_profile(cmd) == setup_codex_home.REVIEW_PROFILE == "agent-kit-reviewer"
    assert cmd[cmd.index("-o") + 1] == str(result) and str(instruction) in " ".join(cmd)
    # The ready home holds the profile: it reads the checkout, writes nothing and has no network.
    profile = tomllib.loads((ready_worker_home / "config.toml").read_text())["permissions"]["agent-kit-reviewer"]
    assert profile["extends"] == ":read-only" and profile["network"] == {"enabled": False}
    assert {"~/.ssh", "~/.config/gh", "~/Library/Keychains", str(ready_worker_home / "auth.json")} <= {
        path for path, access in profile["filesystem"].items() if access == "deny"}
    assert "write" not in profile["filesystem"].values()


def test_codex_review_loads_no_agent_guide_from_the_pr(tmp_path):
    """Codex adds the checkout's AGENTS.md to its instructions, so a PR could instruct its own reviewer."""
    cmd = autopilot_review.codex_review_cmd(tmp_path / "instructions.txt", tmp_path / "verdict.json")
    settings = [value for flag, value in zip(cmd, cmd[1:]) if flag == "-c"]
    assert [value for value in settings if value.startswith("project_doc")] == ["project_doc_max_bytes=0"]


def test_codex_review_step_runs_the_review_command(world, monkeypatch, ready_worker_home):
    reviews = []

    def run(cmd, **kw):
        if cmd[:3] != ["codex", "exec", "review"]:
            return world.run(cmd, **kw)
        reviews.append(cmd)
        assert Path(kw["env"]["CODEX_HOME"]) == ready_worker_home and "GH_TOKEN" not in kw["env"]
        Path(cmd[cmd.index("-o") + 1]).write_text(APPROVAL)
        return subprocess.CompletedProcess(cmd, 0, "", "")
    monkeypatch.setattr(subprocess, "run", run)
    assert world.execute("--reviewer", "codex") == 0 and world.has("gh", "pr", "merge")
    [cmd] = reviews
    option = next(value for value in cmd if value.startswith("developer_instructions="))
    instruction = Path(json.loads(option.split("=", 1)[1]).split("instructions in ", 1)[1])
    assert cmd == autopilot_review.codex_review_cmd(instruction, Path(cmd[cmd.index("-o") + 1]))


@pytest.mark.parametrize("case", ["trusted", "untrusted", "nested arrays", "TOML 1.1", "harmless TOML 1.1"])
def test_codex_review_never_runs_in_a_trusted_checkout_whose_codex_config_sets_sandbox_mode(world, monkeypatch,
                                                                                           ready_worker_home, case):
    """The PR can add .codex/config.toml. Codex loads it when the worker home trusts the review's checkout, and its
    sandbox_mode makes Codex ignore the review profile and read every file: the review could quote a credential in
    the comment that autopilot posts. -c default_permissions does not outrank it. Codex review of PR #108.

    A config too deeply nested to parse stops autopilot in the same way. A config in TOML 1.1, which Codex reads, stops
    it by its sandbox_mode, and without one lets the review run. Codex review of PR #121."""
    trusted = case != "untrusted"
    text = {"nested arrays": NESTED_ARRAYS, "TOML 1.1": TOML_1_1 + SANDBOX_MODE,
            "harmless TOML 1.1": TOML_1_1}.get(case, SANDBOX_MODE)
    runs = case in ("untrusted", "harmless TOML 1.1")

    def run(cmd, **kw):
        result = world.run(cmd, **kw)
        if cmd[:2] == ["git", "clone"] and trusted:
            trust(ready_worker_home, Path(cmd[-1]))
        elif cmd[:2] == ["git", "checkout"]:  # the PR head
            codex_config_in(Path(kw["cwd"]), text)
        return result
    monkeypatch.setattr(subprocess, "run", run)
    assert world.execute("--reviewer", "codex") == int(not runs)
    reviews = [c for c in world.calls if c[:3] == ["codex", "exec", "review"]]
    if runs:
        assert len(reviews) == 1 and world.has("gh", "pr", "merge")
        return
    stops = [r[3] for r in world.rows() if r[2] == "stop"]
    found = "cannot read " if case == "nested arrays" else "sandbox_mode: "
    assert stops and all(".codex/config.toml" in stop and found in stop for stop in stops)
    assert not any("danger-full-access" in stop for stop in stops)
    assert not reviews and not world.has("gh", "pr", "merge")
    assert not any(label.startswith("autopilot-invalid-review") for label in ap.tags(world.prs[0]))


def test_claude_reviewer_holds_a_slot_and_engine_flag_picks_codex(claude_world):
    claude_world.prs = []
    assert claude_world.execute("--engine", "codex", "--reviewer", "claude") == 0
    workers = [c for c in claude_world.calls if c[:2] == ["codex", "exec"]]
    assert len(workers) == 1 and selected_profile(workers[0]) == setup_codex_home.PROFILE
    assert claude_world.has("gh", "pr", "merge")
    reviews = [c for c in claude_world.calls if c[0] == "claude"]
    assert len(reviews) == 1 and "--json-schema" in reviews[0] and claude_world.slots == [1]


@pytest.mark.parametrize("failure", ["invalid-verdict", "nonzero-exit"])
def test_claude_review_frees_its_slot_before_it_reads_or_records_the_verdict(claude_world, monkeypatch, failure):
    """Recording an invalid review makes GitHub requests and checks the homes again. Other hubs share the slots."""
    parsed = []

    def parse(*args):
        parsed.append(held_slots(claude_world.claude_home))
        return parse_review(*args)
    monkeypatch.setattr(autopilot_review, "parse_review", parse)
    if failure == "invalid-verdict":
        claude_world.verdict = {"verdict": "maybe", "findings": []}
    else:
        def run(cmd, **kw):
            result = claude_world.run(cmd, **kw)
            if "--json-schema" in cmd:
                raise subprocess.CalledProcessError(1, cmd, stderr="claude review failed")
            return result
        monkeypatch.setattr(subprocess, "run", run)
    assert claude_world.execute("--reviewer", "claude") == 0
    assert claude_world.slots == [1, 1]  # each review held a slot while it ran
    assert ap.tags(claude_world.prs[0]) == {"autopilot-invalid-review-1", "autopilot-invalid-review-2", "needs-owner"}
    assert claude_world.label_slots == [0, 0, 0]
    assert parsed == ([0, 0] if failure == "invalid-verdict" else [])


@pytest.mark.parametrize("where", ["review checkout", "source checkout"])
def test_claude_review_never_runs_where_git_names_a_store_that_the_home_does_not_deny(world, monkeypatch, tmp_path,
                                                                                     where):
    """The review's checkout can match a conditional include in git's global settings, such as includeIf "gitdir:…".
    The source checkout, in which the coordinator fetches, can match another, such as includeIf "onbranch:main"."""
    store = tmp_path / "product credentials"
    repo = world.repo.resolve()
    folders = undenied_store_outside_the_root(setup_claude_home.worker_home(), monkeypatch, store,
                                              where={repo} if where == "source checkout" else None)
    assert world.execute("--reviewer", "claude") == 1
    wt = folders[0]
    assert wt.name == "worktree" and wt.parent.name.startswith("item-")
    assert folders == ([wt, repo] if where == "source checkout" else [wt])
    named = repo if where == "source checkout" else wt
    stops = [r[3] for r in world.rows() if r[2] == "stop"]
    assert stops and all(f"git in {named} names credential stores that the worker Claude home does not deny: "
                         f"['{store}']" in stop for stop in stops)
    assert not any(c[0] == "claude" for c in world.calls) and not world.has("gh", "pr", "merge")
    assert not any(label.startswith("autopilot-invalid-review") for label in ap.tags(world.prs[0]))


def test_claude_review_runs_in_a_temp_folder_of_its_own(world, monkeypatch):
    folders = []

    def run(cmd, **kw):
        if "--json-schema" in cmd:
            env = kw["env"]
            folder = Path(env["CLAUDE_CODE_TMPDIR"])
            assert env["TMPDIR"] == str(folder) and folder.parent == Path(run_workers.RUN_TMP_ROOT).resolve()
            assert folder.is_dir()
            folders.append(folder)
        return world.run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    assert world.execute("--reviewer", "claude") == 0 and world.has("gh", "pr", "merge")
    assert len(folders) == 1 and not folders[0].exists()


@pytest.mark.parametrize("verdict", ["approve", "maybe"])
def test_claude_review_frees_its_slot_before_it_removes_its_temp_folder(claude_world, monkeypatch, verdict):
    """Other hubs share the run slots, so they need not wait while a large temp folder goes."""
    claude_world.verdict = {"verdict": verdict, "findings": []}
    seen = watch_temp_folders(claude_world.claude_home, monkeypatch)
    assert claude_world.execute("--reviewer", "claude") == 0
    assert seen == ([0] if verdict == "approve" else [0, 0])


# The schema and prompt of a review before review lenses. Without a lens on main, a review sends them unchanged.
SCHEMA_BEFORE_LENSES = ('{"type": "object", "properties": {"verdict": {"type": "string", "enum": ["approve", '
                        '"changes"]}, "findings": {"type": "array"}}, "required": ["verdict", "findings"]}')
SHADOW_LENS = LENS.replace("\nblock\n", "\nshadow\n")
CONTRACT_LENS = blocking("contract")
CONTRACT_SHADOW_LENS = blocking("contract", SHADOW_LENS)
# In both modes, an unmet Done item stays a finding without a lens id. Codex review of PR #128.
DONE_RULE = ("- An unmet Done check item is always a finding, as without the lens. Write it without a lens check id, "
             "also when it repeats a lens check. The rules below cover the other lens problems.")


def prompt_before_lenses(world, reviewer):
    issue = world.issues[0]
    prompt = (f"Review the diff from main to {HEAD} against the Done check in this issue. Return a verdict matching "
              f"this JSON schema: {SCHEMA_BEFORE_LENSES}. Request changes for unmet requirements.\n\n"
              f"Issue #{issue['number']}: {issue['title']}\n{issue['body']}")
    if reviewer == "claude":
        return prompt + "\n\nDiff:\n+ implementation in this PR"
    return prompt + "\nIn the native Codex review format, put the verdict JSON alone in overall_explanation."


def lens_on_main(world, monkeypatch, tmp_path, main_lens, pr_lens=None):
    """Give the review a real clone: main holds main_lens, and the checked-out PR branch can change the lens.

    A dict main_lens makes the lens path a folder that holds those files. Return the clone.
    """
    repo = tmp_path / "clone"
    repo.mkdir()

    def git(*args):
        REAL_RUN(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=repo, check=True,
                 capture_output=True)

    def write(text):
        (repo / ".github").mkdir(exist_ok=True)
        if isinstance(text, dict):
            (repo / ".github/review-lens.md").mkdir()
            for name, content in text.items():
                (repo / ".github/review-lens.md" / name).write_text(content, encoding="utf-8")
        else:
            (repo / ".github/review-lens.md").write_text(text, encoding="utf-8")

    git("init", "-q", "-b", "main")
    (repo / "README.md").write_text("product\n")
    if main_lens is not None:
        write(main_lens)
    git("add", "-A")
    git("commit", "-qm", "main")
    git("switch", "-qc", "topic-20")
    if pr_lens is not None:
        write(pr_lens)
        git("commit", "-qam", "the PR changes the lens")

    def run(cmd, **kw):
        if cmd[:2] == ["git", "cat-file"] or cmd[:2] == ["git", "ls-tree"] and cmd[-1] == ".github/review-lens.md":
            return REAL_RUN(cmd, **{**kw, "cwd": repo})
        return world.run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    return repo


def lens_rows(world, action):
    return [row for row in world.rows() if row[2] == action]


def json_schema(world):
    cmd = next(c for c in world.calls if c[0] == "claude")
    return cmd[cmd.index("--json-schema") + 1]


TEMPLATE_LENS = (Path(__file__).resolve().parents[1] / "templates/github/review-lens.md").read_text(encoding="utf-8")


NO_SECTIONS = "expected the sections ## Mode, ## Judge, ## Checks, ## Ignore, ## Sources in this order, got none"


@pytest.mark.parametrize("reviewer", ["codex", "claude"])
@pytest.mark.parametrize(("main_lens", "error"), [
    (None, None), (TEMPLATE_LENS, None), (test_review_lens.lens(checks=""), None),
    (test_review_lens.lens(mode="warn"), "unknown mode 'warn'; use shadow or block"),
    # A truncated lens is invalid, not absent: it would silently drop its checks. Codex review of PR #128.
    ("", NO_SECTIONS), (" \n\n", NO_SECTIONS),
    ({"checks.md": LENS}, "it is a tree, not a file"),
], ids=["none", "template", "no-checks", "invalid", "empty", "blank", "folder"])
def test_review_without_lens_checks_sends_the_prompt_of_today(world, monkeypatch, tmp_path, reviewer, main_lens,
                                                              error):
    lens_on_main(world, monkeypatch, tmp_path, main_lens)
    assert world.execute("--reviewer", reviewer) == 0 and world.has("gh", "pr", "merge")
    assert world.prompts == [prompt_before_lenses(world, reviewer)]
    if reviewer == "claude":
        assert json_schema(world) == SCHEMA_BEFORE_LENSES
    assert not lens_rows(world, "notes")
    invalid = lens_rows(world, "lens")
    if error:  # the review runs without the lens and logs why
        [row] = invalid
        assert row[1] == "pr#20" and row[3] == f"reviewing without the invalid .github/review-lens.md on main: {error}"
    else:
        assert not invalid


@pytest.mark.parametrize("reviewer", ["codex", "claude"])
@pytest.mark.parametrize("lost", ["main:.github/review-lens.md", "main:.github"], ids=["lens-blob", "folder-tree"])
def test_git_failure_reading_the_lens_on_main_stops_the_review(world, monkeypatch, tmp_path, reviewer, lost):
    """Git fails both for a missing path and for an object that it cannot read. Taken as no lens, a read failure
    reviewed without a blocking lens and logged nothing. Codex review of PR #128."""
    repo = lens_on_main(world, monkeypatch, tmp_path, LENS)
    oid = REAL_RUN(["git", "rev-parse", lost], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()
    (repo / ".git/objects" / oid[:2] / oid[2:]).unlink()
    assert world.execute("--reviewer", reviewer) == 1
    rows = world.rows()
    failures = [row[3] for row in rows if row[2] == "failure"]
    assert len(failures) == 3 and all(oid in failure for failure in failures)
    assert rows[-1][2:4] == ["stop", "three consecutive failures"]
    assert not world.prompts and not world.has("gh", "pr", "merge")
    assert not lens_rows(world, "lens") and not ap.tags(world.prs[0])


@pytest.mark.parametrize("reviewer", ["codex", "claude"])
@pytest.mark.parametrize("main_lens", [LENS, blocking("all")], ids=["no-bar", "bar-all"])
def test_review_reads_the_lens_on_main_and_never_the_prs(world, monkeypatch, tmp_path, reviewer, main_lens):
    """A PR that changes the lens is reviewed against the lens on main, also when the PR sets the bar to contract."""
    pr_lens = blocking("contract", SHADOW_LENS.replace("The first screen", "The PR's own check")
                       .replace("Font choice.", "Every test."))
    lens_on_main(world, monkeypatch, tmp_path, main_lens, pr_lens)
    assert world.execute("--reviewer", reviewer) == 0 and world.has("gh", "pr", "merge")
    [prompt] = world.prompts
    assert "PR's own check" not in prompt and "Every test." not in prompt and "mode is shadow" not in prompt
    assert "contract" not in prompt
    lines = prompt.splitlines()
    head = lines.index("Apply this review lens from main. Its mode is block.")
    assert lines[head:lines.index("Issue #1: Task 1")] == [
        "Apply this review lens from main. Its mode is block.",
        "Judge: A hiring manager who reads the resume for 30 seconds.",
        "Checks:",
        "- L1 [required] The first screen names the role and the years of experience.",
        "- L2 [advice] Each bullet starts with a verb and ends with a measured result.",
        "Ignore:",
        "- Font choice.",
        "- Colour scheme.",
        "Rules:",
        DONE_RULE,
        '- A [required] check that the change fails is a finding that starts with the check id and a colon, '
        'for example "L1: ...".',
        '- A problem with an [advice] check is a note that starts with the check id and a colon, '
        'for example "L2: ...".',
        "- An item under Ignore is never a finding or a note.",
        "- Each finding and each note is a plain string. Any finding requests changes. Notes never change the verdict.",
        "",
    ]
    schema = json.loads(re.search(r"JSON schema: (\{.*\})\. Request", prompt)[1])
    assert schema["required"] == ["verdict", "findings"] and schema["properties"]["notes"]["type"] == "array"
    if reviewer == "claude":
        assert json.loads(json_schema(world)) == schema


def test_shadow_lens_makes_each_other_lens_problem_a_note(world, monkeypatch, tmp_path):
    """An unmet Done item that repeats a lens check stays a finding. Codex review of PR #128."""
    lens_on_main(world, monkeypatch, tmp_path, SHADOW_LENS)
    assert world.execute() == 0
    lines = world.prompts[0].splitlines()
    assert "Apply this review lens from main. Its mode is shadow." in lines
    rules = lines.index("Rules:")
    assert lines[rules + 1:rules + 3] == [
        DONE_RULE,
        '- The mode is shadow, so a lens problem is a note that starts with the check id and a colon, '
        'for example "L1: ...".',
    ]
    assert not any("is a finding that starts with the check id" in line for line in lines)


ONE_REQUIRED = test_review_lens.lens(checks="- L1 [required] One. (source: R1)")
ONE_ADVICE = test_review_lens.lens(checks="- L1 [advice] One. (source: R1)")
BOTH_CHECKS = ("Checks:\n"
               "- L1 [required] The first screen names the role and the years of experience.\n"
               "- L2 [advice] Each bullet starts with a verb and ends with a measured result.\n")


def lens_head(mode, checks, bar=""):
    return (f"Apply this review lens from main. Its mode is {mode}{bar}.\n"
            "Judge: A hiring manager who reads the resume for 30 seconds.\n"
            f"{checks}"
            "Ignore:\n"
            "- Font choice.\n"
            "- Colour scheme.\n"
            "Rules:\n")


LENS_TAIL = ("- An item under Ignore is never a finding or a note.\n"
             "- Each finding and each note is a plain string. Any finding requests changes. "
             "Notes never change the verdict.\n\n")
# The lens prompt on main before the blocking bar, byte for byte.
PROMPT_ON_MAIN = [
    (LENS, lens_head("block", BOTH_CHECKS) + DONE_RULE + "\n"
     '- A [required] check that the change fails is a finding that starts with the check id and a colon, '
     'for example "L1: ...".\n'
     '- A problem with an [advice] check is a note that starts with the check id and a colon, '
     'for example "L2: ...".\n' + LENS_TAIL),
    (SHADOW_LENS, lens_head("shadow", BOTH_CHECKS) + DONE_RULE + "\n"
     '- The mode is shadow, so a lens problem is a note that starts with the check id and a colon, '
     'for example "L1: ...".\n' + LENS_TAIL),
    (ONE_REQUIRED, lens_head("block", "Checks:\n- L1 [required] One.\n") + DONE_RULE + "\n"
     '- A [required] check that the change fails is a finding that starts with the check id and a colon, '
     'for example "L1: ...".\n' + LENS_TAIL),
    (ONE_ADVICE, lens_head("block", "Checks:\n- L1 [advice] One.\n") + DONE_RULE + "\n"
     '- A problem with an [advice] check is a note that starts with the check id and a colon, '
     'for example "L1: ...".\n' + LENS_TAIL),
]
LENS_IDS = ["block", "shadow", "block-required-only", "block-advice-only"]


@pytest.mark.parametrize("bar", [None, "all"], ids=["no-bar", "bar-all"])
@pytest.mark.parametrize(("lens", "prompt"), PROMPT_ON_MAIN, ids=LENS_IDS)
def test_lens_prompt_with_bar_all_or_no_bar_is_the_lens_prompt_on_main(lens, prompt, bar):
    assert autopilot_review.lens_prompt(parse_lens(lens if bar is None else blocking(bar, lens))) == prompt


# The schema of a lens review on main, byte for byte.
LENS_SCHEMA_ON_MAIN = ('{"type": "object", "properties": {"verdict": {"type": "string", "enum": ["approve", '
                       '"changes"]}, "findings": {"type": "array", "items": {"type": "string"}}, "notes": {"type": '
                       '"array", "items": {"type": "string"}}}, "required": ["verdict", "findings"]}')


@pytest.mark.parametrize("reviewer", ["codex", "claude"])
@pytest.mark.parametrize("bar", [None, "all"], ids=["no-bar", "bar-all"])
@pytest.mark.parametrize(("lens", "prompt"), PROMPT_ON_MAIN[:2], ids=LENS_IDS[:2])
def test_review_with_bar_all_or_no_bar_sends_the_prompt_on_main(world, monkeypatch, tmp_path, reviewer, bar, lens,
                                                                prompt):
    """The whole prompt, and not only the lens part. Issue #143 changes the prompt of the bar contract only."""
    lens_on_main(world, monkeypatch, tmp_path, lens if bar is None else blocking(bar, lens))
    assert world.execute("--reviewer", reviewer) == 0 and world.has("gh", "pr", "merge")
    before = prompt_before_lenses(world, reviewer).replace(SCHEMA_BEFORE_LENSES, LENS_SCHEMA_ON_MAIN)
    assert world.prompts == [before.replace("\n\nIssue #1: ", f"\n\n{prompt}Issue #1: ", 1)]
    if reviewer == "claude":
        assert json_schema(world) == LENS_SCHEMA_ON_MAIN


CONTRACT_DONE = ("- An unmet Done check item is a finding without a lens check id, also when it repeats a lens "
                 "check.\n")
CONTRACT_REQUIRED = ('- A [required] check that the change fails is a finding that starts with the check id and a '
                     'colon, for example "L1: ...".\n')
# Issue #143: on PR #139, each finding stretched a Done item to a case that the item did not name: a second origin
# URL where the item said "the URL", a Setext underline before a fence, and CRLF line endings in a thematic break.
DONE_WORDS = [
    "- Judge a Done check item by its own words and the tests it names.",
    "- An input, setup or format that the item does not name is an edge case, so it is a note.",
    '- A finding about a Done check item starts with "Done <n>:", where n is the item number, and quotes the words '
    "of the item that the change fails.",
]


def contract_head(mode, checks, required):
    return (lens_head(mode, checks, ", and its blocking bar is contract") +
            "- The blocking bar is contract. A finding is only an unmet Done check item" +
            (", or a [required] check that the change fails.\n" if required else ".\n") +
            "".join(f"{rule}\n" for rule in DONE_WORDS) + CONTRACT_DONE + (CONTRACT_REQUIRED if required else ""))


def contract_notes(kinds, check_id):
    return (f"- Every other problem is a note, never a finding: {kinds}. Put each note only in the notes list, with a "
            f'short reason. A note about a lens check starts with the check id and a colon, for example "{check_id}: '
            '...".\n')


CONTRACT_PROMPTS = [
    (CONTRACT_LENS, contract_head("block", BOTH_CHECKS, True) +
     contract_notes("other bugs, style, edge cases, and failed [advice] checks", "L2") + LENS_TAIL),
    (CONTRACT_SHADOW_LENS, contract_head("shadow", BOTH_CHECKS, False) +
     contract_notes("other bugs, style, edge cases, and failed [required] or [advice] checks, as the mode is shadow",
                    "L1") + LENS_TAIL),
    (blocking("contract", ONE_REQUIRED), contract_head("block", "Checks:\n- L1 [required] One.\n", True) +
     contract_notes("other bugs, style, and edge cases", "L1") + LENS_TAIL),
    (blocking("contract", ONE_ADVICE), contract_head("block", "Checks:\n- L1 [advice] One.\n", False) +
     contract_notes("other bugs, style, edge cases, and failed [advice] checks", "L1") + LENS_TAIL),
]


@pytest.mark.parametrize(("lens", "prompt"), CONTRACT_PROMPTS, ids=LENS_IDS)
def test_contract_lens_prompt_blocks_only_on_the_contract(lens, prompt):
    assert autopilot_review.lens_prompt(parse_lens(lens)) == prompt


@pytest.mark.parametrize("lens", [CONTRACT_LENS, CONTRACT_SHADOW_LENS], ids=["block", "shadow"])
def test_contract_lens_prompt_judges_a_done_item_by_its_own_words(lens):
    """The rules come right after the line that says what a finding is. Issue #143."""
    lines = autopilot_review.lens_prompt(parse_lens(lens)).splitlines()
    finding = next(i for i, line in enumerate(lines) if line.startswith("- The blocking bar is contract."))
    assert lines[finding + 1:finding + 4] == DONE_WORDS
    assert sum(line in DONE_WORDS for line in lines) == len(DONE_WORDS)


def test_contract_lens_prompt_reads_in_full():
    """The rules as the reviewer reads them, for the proof in the issue."""
    assert autopilot_review.lens_prompt(parse_lens(CONTRACT_LENS)).split("Rules:\n")[1] == (
        "- The blocking bar is contract. A finding is only an unmet Done check item, or a [required] check that the "
        "change fails.\n"
        "- Judge a Done check item by its own words and the tests it names.\n"
        "- An input, setup or format that the item does not name is an edge case, so it is a note.\n"
        '- A finding about a Done check item starts with "Done <n>:", where n is the item number, and quotes the '
        "words of the item that the change fails.\n"
        "- An unmet Done check item is a finding without a lens check id, also when it repeats a lens check.\n"
        '- A [required] check that the change fails is a finding that starts with the check id and a colon, for '
        'example "L1: ...".\n'
        "- Every other problem is a note, never a finding: other bugs, style, edge cases, and failed [advice] checks. "
        'Put each note only in the notes list, with a short reason. A note about a lens check starts with the check '
        'id and a colon, for example "L2: ...".\n'
        "- An item under Ignore is never a finding or a note.\n"
        "- Each finding and each note is a plain string. Any finding requests changes. Notes never change the "
        "verdict.\n\n")
    assert autopilot_review.lens_prompt(parse_lens(CONTRACT_SHADOW_LENS)).split("Rules:\n")[1] == (
        "- The blocking bar is contract. A finding is only an unmet Done check item.\n"
        "- Judge a Done check item by its own words and the tests it names.\n"
        "- An input, setup or format that the item does not name is an edge case, so it is a note.\n"
        '- A finding about a Done check item starts with "Done <n>:", where n is the item number, and quotes the '
        "words of the item that the change fails.\n"
        "- An unmet Done check item is a finding without a lens check id, also when it repeats a lens check.\n"
        "- Every other problem is a note, never a finding: other bugs, style, edge cases, and failed [required] or "
        "[advice] checks, as the mode is shadow. Put each note only in the notes list, with a short reason. A note "
        'about a lens check starts with the check id and a colon, for example "L1: ...".\n'
        "- An item under Ignore is never a finding or a note.\n"
        "- Each finding and each note is a plain string. Any finding requests changes. Notes never change the "
        "verdict.\n\n")


@pytest.mark.parametrize("reviewer", ["codex", "claude"])
@pytest.mark.parametrize(("lens", "prompt"), CONTRACT_PROMPTS[:2], ids=LENS_IDS[:2])
def test_review_with_a_contract_lens_sends_its_rules_before_the_issue(world, monkeypatch, tmp_path, reviewer, lens,
                                                                      prompt):
    lens_on_main(world, monkeypatch, tmp_path, lens)
    assert world.execute("--reviewer", reviewer) == 0 and world.has("gh", "pr", "merge")
    [sent] = world.prompts
    schema = json.dumps(autopilot_review.LENS_VERDICT_SCHEMA)
    assert sent.startswith(f"Review the diff from main to {HEAD} against the Done check in this issue. Return a "
                           f"verdict matching this JSON schema: {schema}. Request changes for unmet requirements.\n\n"
                           f"{prompt}Issue #1: Task 1\n")


def fix_ends_the_run(world, monkeypatch):
    """The fix round pushes, and the issue closes, so the run stops after one fix."""
    def run(cmd, **kw):
        result = previous(cmd, **kw)
        if cmd[:2] == ["git", "push"]:
            world.issues[0]["state"] = "CLOSED"
        return result
    previous = subprocess.run
    monkeypatch.setattr(subprocess, "run", run)


@pytest.mark.parametrize(("lens", "verdict", "findings", "notes", "result"), [
    # Codex review of PR #128: the code only makes a verdict stricter, and each finding stays a finding.
    pytest.param(LENS, "approve", ["L1: The role is missing."], [], "changes",
                 id="block-required-finding-overrides-approval"),
    pytest.param(LENS, "approve", ["1. [P1] L1: The role is missing.", "L2: A bullet has no result."],
                 ["L2: Also page one."], "changes", id="block-required-after-list-markup-and-priority"),
    pytest.param(LENS, "approve", ["- [ ] [P1] L1: Missing the role."], [], "changes",
                 id="block-required-after-task-list-markup"),
    # Codex review of PR #128: an approval with any finding merged when no required check id led the finding.
    pytest.param(LENS, "approve", ["• [P1] L1: Missing."], [], "changes", id="block-bullet-overrides-approval"),
    pytest.param(LENS, "approve", ["Done check 1 is unmet."], [], "changes", id="block-plain-text-overrides-approval"),
    pytest.param(SHADOW_LENS, "approve", ["L1: Missing."], ["L2: Consider a verb."], "changes",
                 id="shadow-finding-overrides-approval"),
    pytest.param(SHADOW_LENS, "approve", ["Done check 1 is unmet."], [], "changes",
                 id="shadow-plain-text-overrides-approval"),
    pytest.param(LENS, "changes", ["L2-L4: The bullets repeat."], [], "changes", id="block-line-range-stays"),
    pytest.param(LENS, "changes", ["L2: A bullet has no result."], ["L1: Also page one."], "changes",
                 id="block-advice-finding-stays"),
    pytest.param(SHADOW_LENS, "changes", ["L1: The role is on page two.", "L2: A bullet has no result."], [],
                 "changes", id="shadow-lens-findings-stay"),
    pytest.param(LENS, "approve", [], ["L1: Consider a summary line."], "approve", id="notes-keep-approval"),
    pytest.param(LENS, "changes", ["Done check 1 is unmet."], ["L1: Also page one."], "changes",
                 id="notes-keep-changes"),
    # The contract bar changes only the prompt. A finding that the bar would make a note stays a finding.
    pytest.param(CONTRACT_LENS, "approve", ["An empty bullet list crashes the layout."], [], "changes",
                 id="contract-edge-case-finding-overrides-approval"),
    pytest.param(CONTRACT_LENS, "approve", ["L2: A bullet has no result."], [], "changes",
                 id="contract-advice-finding-overrides-approval"),
    pytest.param(CONTRACT_SHADOW_LENS, "approve", ["L1: The role is missing."], [], "changes",
                 id="contract-shadow-required-finding-overrides-approval"),
    pytest.param(CONTRACT_LENS, "changes", ["L1: The role is missing."], ["Edge case: an empty list."], "changes",
                 id="contract-notes-keep-changes"),
    pytest.param(CONTRACT_LENS, "approve", [], ["Edge case: an empty list.", "L2: A bullet has no result."],
                 "approve", id="contract-notes-keep-approval"),
    pytest.param(CONTRACT_SHADOW_LENS, "approve", [], ["L1: The role is missing."], "approve",
                 id="contract-shadow-notes-keep-approval"),
    # Issue #143: the bar asks for "Done <n>:", and no code reads it. It neither moves a finding nor makes a note block.
    pytest.param(CONTRACT_LENS, "approve", ['Done 1: "names the role" fails, as the role is gone.'], [], "changes",
                 id="contract-done-finding-overrides-approval"),
    pytest.param(CONTRACT_SHADOW_LENS, "approve", [], ["Done 1: a second origin URL is not named, so a note."],
                 "approve", id="contract-done-note-keeps-approval"),
])
def test_lens_only_makes_a_verdict_stricter_and_notes_never_reach_a_fix(world, monkeypatch, tmp_path, lens, verdict,
                                                                         findings, notes, result):
    lens_on_main(world, monkeypatch, tmp_path, lens)
    fix_ends_the_run(world, monkeypatch)
    world.verdict = {"verdict": verdict, "findings": findings, "notes": notes}
    assert world.execute() == 0
    assert world.has("gh", "pr", "merge") == (result == "approve")
    rows = lens_rows(world, "notes")
    assert [(row[1], row[3]) for row in rows] == ([("pr#20", " | ".join(notes))] if notes else [])
    fixes = lens_rows(world, "fix")
    if result == "changes":
        assert [row[3] for row in fixes] == ["Review requested changes: " + json.dumps(findings, ensure_ascii=False)]
        # The fix prompt holds the findings as a JSON list, so a quote in a finding shows as \".
        fix_prompt = world.prompts[-1]
        assert all(json.dumps(f, ensure_ascii=False)[1:-1] in fix_prompt for f in findings)
        assert not any(note in fix_prompt for note in notes)
    else:
        assert not fixes and len(world.prompts) == 1


@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"], ids=["lf", "crlf", "cr"])
def test_review_applies_each_lens_that_the_cli_accepts(world, monkeypatch, tmp_path, newline):
    """Codex review of PR #128: the CLI printed OK for a lens with lone "\\r" line endings, and autopilot reviewed
    without it."""
    text = LENS.replace("\n", newline)
    path = tmp_path / "lens.md"
    path.write_bytes(text.encode())
    cli = REAL_RUN([sys.executable, str(Path(review_lens.__file__)), str(path)], capture_output=True, text=True)
    assert (cli.returncode, cli.stdout) == (0, "OK\n")
    repo = lens_on_main(world, monkeypatch, tmp_path, text)
    on_main = REAL_RUN(["git", "show", "main:.github/review-lens.md"], cwd=repo, check=True, capture_output=True)
    assert on_main.stdout == text.encode()
    assert world.execute() == 0
    assert "Apply this review lens from main. Its mode is block." in world.prompts[0].splitlines()
    assert not lens_rows(world, "lens")


def test_notes_without_a_lens_are_ignored_as_today(world):
    world.verdict = {"verdict": "approve", "findings": [], "notes": "not a list"}
    assert world.execute() == 0 and world.has("gh", "pr", "merge")
    assert not lens_rows(world, "notes") and not ap.tags(world.prs[0])


@pytest.mark.parametrize("reviewer", ["codex", "claude"])
@pytest.mark.parametrize("review", [
    {"verdict": "approve", "findings": [], "notes": "L1: not a list"},
    # Codex review of PR #128: an object hid its check id, and an approval that held one could merge.
    {"verdict": "approve", "findings": [{"message": "L1: The role is missing."}]},
    {"verdict": "changes", "findings": ["L2: A bullet has no result.", None]},
    {"verdict": "approve", "findings": [["L1: The role is missing."]], "notes": []},
    {"verdict": "approve", "findings": [], "notes": [5]},
    {"verdict": "approve", "findings": [], "notes": ["L2: Consider a verb.", {"note": "L2"}]},
], ids=["notes-not-a-list", "object-finding", "null-finding", "list-finding", "number-note", "object-note"])
def test_lens_review_with_anything_but_strings_is_an_invalid_review(world, monkeypatch, tmp_path, reviewer, review):
    lens_on_main(world, monkeypatch, tmp_path, LENS)
    world.verdict = review
    world.after_review = lambda: setattr(world, "verdict", {"verdict": "approve", "findings": []})
    assert world.execute("--reviewer", reviewer) == 0 and world.has("gh", "pr", "merge")
    assert ap.tags(world.prs[0]) == {"autopilot-invalid-review-1"} and not lens_rows(world, "notes")
    assert not lens_rows(world, "fix")


# json.loads keeps the last copy of a repeated field, so an earlier copy could hide a finding or a note from apply_lens.
REPEATED_FIELDS = [
    '{"verdict": "approve", "findings": ["L1: The role is missing."], "findings": []}',
    '{"verdict": "changes", "findings": [], "verdict": "approve"}',
    '{"verdict": "approve", "findings": [], "notes": [{"note": "L2"}], "notes": []}',
]
REPEATED_IDS = ["findings", "verdict", "notes"]


def claude_output(review):
    return ('{"type": "result", "subtype": "success", "is_error": false, "structured_output": ' + review +
            ', "result": ""}')


@pytest.mark.parametrize("reviewer", ["codex", "claude"])
@pytest.mark.parametrize("review", REPEATED_FIELDS, ids=REPEATED_IDS)
def test_parse_review_with_a_lens_rejects_a_repeated_field(reviewer, review):
    """Codex review of PR #128: a second, empty "findings" field approved a review that listed a lens finding.
    Without a lens, the last copy wins, as today."""
    raw = review if reviewer == "codex" else claude_output(review)
    field = REPEATED_IDS[REPEATED_FIELDS.index(review)]
    for lens in (LENS, SHADOW_LENS):
        with pytest.raises(ValueError, match=f"^invalid reviewer {field}: a lens review repeats it$"):
            parse_review(raw, reviewer, parse_lens(lens))
    assert parse_review(raw, reviewer) == json.loads(review)


@pytest.mark.parametrize("reviewer", ["codex", "claude"])
def test_lens_review_that_repeats_a_field_is_an_invalid_review(world, monkeypatch, tmp_path, reviewer):
    lens_on_main(world, monkeypatch, tmp_path, LENS)
    replies = [REPEATED_FIELDS[0]]

    def run(cmd, **kw):
        result = previous(cmd, **kw)
        if replies and (cmd[:3] == ["codex", "exec", "review"] or cmd[0] == "claude" and "--json-schema" in cmd):
            if cmd[0] == "codex":
                Path(cmd[cmd.index("-o") + 1]).write_text(replies.pop())
            else:
                result.stdout = claude_output(replies.pop())
        return result
    previous = subprocess.run
    monkeypatch.setattr(subprocess, "run", run)
    assert world.execute("--reviewer", reviewer) == 0 and world.has("gh", "pr", "merge") and not replies
    assert ap.tags(world.prs[0]) == {"autopilot-invalid-review-1"}
    assert not lens_rows(world, "notes") and not lens_rows(world, "fix")


@pytest.mark.parametrize("reviewer", ["codex", "claude"])
def test_parse_review_without_a_lens_validates_as_today(reviewer):
    for review in ({"verdict": "approve", "findings": []},
                   {"verdict": "approve", "findings": [], "notes": ["L2: Consider a verb."]},
                   {"verdict": "approve", "findings": [{"message": "L1: an object"}], "notes": [5]}):
        raw = json.dumps(review if reviewer == "codex" else {"type": "result", "structured_output": review})
        assert parse_review(raw, reviewer) == review


@pytest.mark.parametrize("reviewer", ["codex", "claude"])
def test_parse_review_with_a_lens_accepts_a_verdict_with_or_without_notes(reviewer):
    for review in ({"verdict": "approve", "findings": []},
                   {"verdict": "approve", "findings": [], "notes": ["L2: Consider a verb."]}):
        raw = json.dumps(review if reviewer == "codex" else {"type": "result", "structured_output": review})
        assert parse_review(raw, reviewer, parse_lens(LENS)) == {"notes": [], **review}


@pytest.mark.parametrize("finding", [
    "L1: The role is missing.",
    "- L1: The role is missing.",
    "* [P1] L1: The role is missing.",
    "• [P1] L1: Missing.",
    "1. - [P1] L1: Missing.",
    "12) L1: The role is missing.",
    "[P0] L1: The role is missing.",
    "- [ ] [P1] L1: Missing the role.",
    "**L1**: The role is missing.",
    "L1 - The role is missing.",
    "L1-L4: The bullets repeat.",
    "L2-L4: The bullets repeat.",
    "L10: Not a check of this lens.",
    "L2: An advice check.",
    "Not L1: the id comes later.",
    "Done check 1 is unmet.",
    'Done 1: "the URL" holds, and a second origin URL is unchecked.',
    "",
])
@pytest.mark.parametrize("reviewer", ["codex", "claude"])
def test_lens_turns_an_approval_with_any_finding_into_changes(reviewer, finding):
    """The rule reads no check id, so no format of a finding lets an approval through, in either mode. Codex review
    of PR #128: an approval merged past a finding that no required check id led, and past any finding in shadow mode.
    The bar contract asks for "Done <n>:", and no code reads it (issue #143). Without a lens, the verdict stays the
    reviewer's, as today."""
    review = {"verdict": "approve", "findings": [finding]}
    raw = json.dumps(review if reviewer == "codex" else {"type": "result", "structured_output": review})
    for lens in (LENS, SHADOW_LENS, CONTRACT_LENS, CONTRACT_SHADOW_LENS):
        assert parse_review(raw, reviewer, parse_lens(lens)) == {
            "verdict": "changes", "findings": [finding], "notes": []}
    assert parse_review(raw, reviewer) == review


@pytest.mark.parametrize("lens", [LENS, SHADOW_LENS], ids=["block", "shadow"])
@pytest.mark.parametrize("findings", [[], ["L2: A bullet has no result."], ["L2-L4: The bullets repeat."]])
def test_lens_never_turns_changes_into_approve(lens, findings):
    raw = json.dumps({"verdict": "changes", "findings": findings, "notes": ["L1: Also page one."]})
    assert parse_review(raw, "codex", parse_lens(lens)) == {
        "verdict": "changes", "findings": findings, "notes": ["L1: Also page one."]}


# Codex appends its native comments after the verdict: a priority, a title and the place, then an indented body.
NATIVE_ADVICE = "- [P2] L2: Missing a result — src/resume.md:3-3\n  The second bullet has no measured result."
NATIVE_REQUIRED = "- [P1] L1: The role is on page two — src/resume.md:9-9\n  The first screen names no role."
NATIVE_DONE = "- [P1] Add the page title — src/resume.md:1-1\n  Done check 1 asks for a title."
NATIVE = (NATIVE_ADVICE, NATIVE_REQUIRED, NATIVE_DONE)


def codex_output(verdict, *comments, heading="Full review comments:"):
    return json.dumps(verdict) + f"\n\n{heading}\n\n" + "\n\n".join(comments) + "\n"


@pytest.mark.parametrize("lens", [None, LENS, SHADOW_LENS], ids=["no-lens", "block", "shadow"])
@pytest.mark.parametrize("heading", ["Full review comments:", "Review comment:"])
def test_native_codex_comments_stay_one_finding_that_requests_changes(lens, heading):
    """Codex review of PR #128: with a lens, lens comments moved to the notes, and an approval could merge past them."""
    verdict = {"verdict": "approve", "findings": [], **({"notes": ["L2: Consider a verb."]} if lens else {})}
    raw = codex_output(verdict, *NATIVE, heading=heading)
    assert parse_review(raw, "codex", lens and parse_lens(lens)) == {
        **verdict, "verdict": "changes", "findings": ["\n\n".join(NATIVE)]}


@pytest.mark.parametrize("lens", [LENS, SHADOW_LENS], ids=["block", "shadow"])
def test_native_codex_comments_reach_a_fix_and_notes_never_do(world, monkeypatch, tmp_path, lens):
    lens_on_main(world, monkeypatch, tmp_path, lens)

    def run(cmd, **kw):
        result = previous(cmd, **kw)
        if cmd[:3] == ["codex", "exec", "review"]:
            file = Path(cmd[cmd.index("-o") + 1])
            file.write_text(file.read_text() + "\n\nFull review comments:\n\n" + NATIVE_ADVICE + "\n\n" + NATIVE_DONE)
        return result
    previous = subprocess.run
    monkeypatch.setattr(subprocess, "run", run)
    fix_ends_the_run(world, monkeypatch)
    world.verdict = {"verdict": "approve", "findings": [], "notes": ["L1: Consider a summary line."]}
    assert world.execute() == 0 and not world.has("gh", "pr", "merge")
    [row] = lens_rows(world, "notes")
    assert row[3] == "L1: Consider a summary line."
    [fix] = lens_rows(world, "fix")
    findings = [NATIVE_ADVICE + "\n\n" + NATIVE_DONE]
    assert fix[3] == " ".join(("Review requested changes:\n" + json.dumps(findings, ensure_ascii=False)).split())
    fix_prompt = world.prompts[-1]
    assert "Missing a result" in fix_prompt and "Add the page title" in fix_prompt
    assert "Consider a summary line" not in fix_prompt


def stored_reviews(world):
    folder = world.repo.parent / "project-wt/logs/reviews"
    return {path.name: json.loads(path.read_text(encoding="utf-8")) for path in folder.glob("*")}


def stored_review(world):
    """The one stored review, without its time. The review row names it."""
    [(name, stored)] = stored_reviews(world).items()
    assert name == f"pr20-{HEAD[:12]}.json"
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00", stored.pop("reviewed_at"))
    [row] = lens_rows(world, "review")
    assert row[1] == "pr#20" and row[4] == str(world.repo.parent / "project-wt/logs/reviews" / name)
    return stored


@pytest.mark.parametrize("reviewer", ["codex", "claude"])
@pytest.mark.parametrize(("verdict", "stored_findings"), [
    ({"verdict": "approve", "findings": [], "notes": ["Without a lens, no one reads this."]}, []),
    ({"verdict": "changes", "findings": [{"message": "Done check 1 is unmet."}], "notes": "not a list"},
     [{"message": "Done check 1 is unmet."}]),
], ids=["approve", "changes"])
def test_each_review_stores_its_verdict_beside_the_audit_log(world, monkeypatch, reviewer, verdict, stored_findings):
    """Without a lens on main, the stored review has no lens mode, no check ids and no notes."""
    fix_ends_the_run(world, monkeypatch)
    world.verdict = verdict
    assert world.execute("--reviewer", reviewer) == 0
    assert world.has("gh", "pr", "merge") == (verdict["verdict"] == "approve")
    assert stored_review(world) == {
        "repository": "octo/project", "pr": 20, "issue": 1, "head": HEAD, "reviewer": reviewer,
        "verdict": verdict["verdict"], "findings": stored_findings, "notes": [], "lens_mode": None, "lens_checks": []}


@pytest.mark.parametrize("lens", [LENS, SHADOW_LENS, CONTRACT_LENS, CONTRACT_SHADOW_LENS],
                         ids=["block", "shadow", "contract-block", "contract-shadow"])
def test_a_lens_review_stores_the_lens_mode_its_check_ids_and_the_notes(world, monkeypatch, tmp_path, lens):
    """The stored verdict is the one that the lens made stricter: the approval with a finding requests changes."""
    lens_on_main(world, monkeypatch, tmp_path, lens)
    fix_ends_the_run(world, monkeypatch)
    world.verdict = {"verdict": "approve", "findings": ["L1: The role is missing."],
                     "notes": ["L2: Consider a verb.", "L2: Also page two."]}
    assert world.execute() == 0 and not world.has("gh", "pr", "merge")
    assert stored_review(world) == {
        "repository": "octo/project", "pr": 20, "issue": 1, "head": HEAD, "reviewer": "codex", "verdict": "changes",
        "findings": ["L1: The role is missing."], "notes": ["L2: Consider a verb.", "L2: Also page two."],
        "lens_mode": parse_lens(lens).mode, "lens_checks": ["L1", "L2"]}
    # The fix round and the notes row read the same verdict as before reviews were stored.
    [fix] = lens_rows(world, "fix")
    assert fix[3] == "Review requested changes: " + json.dumps(["L1: The role is missing."])
    [notes] = lens_rows(world, "notes")
    assert notes[3] == "L2: Consider a verb. | L2: Also page two."


@pytest.mark.parametrize("reviewer", ["claude", "codex"])
def test_an_invalid_review_leaves_its_own_file_empty(world, reviewer):
    """Each review row names a file of its own, which a valid verdict would have filled."""
    world.verdict = {"verdict": "approve"}  # missing required findings
    assert world.execute("--reviewer", reviewer) == 0
    assert "autopilot-invalid-review-2" in ap.tags(world.prs[0])
    folder = world.repo.parent / "project-wt/logs/reviews"
    names = [f"pr20-{HEAD[:12]}.json", f"pr20-{HEAD[:12]}-2.json"]
    assert [row[4] for row in lens_rows(world, "review")] == [str(folder / name) for name in names]
    assert {path.name: path.read_bytes() for path in folder.iterdir()} == dict.fromkeys(names, b"")
    assert not review_grade.stored(folder.parent)
    assert [row[3] for row in lens_rows(world, "failure")] == ["invalid reviewer findings"] * 2


def test_a_later_review_of_the_same_head_keeps_the_earlier_verdict_and_its_grades(world, monkeypatch):
    """Review of PR #131: a failed fix or a restarted run reviews the same head again. The later verdict gets a file of
    its own, so the earlier verdict stays, and the grade of its finding never covers the later finding."""
    fix_ends_the_run(world, monkeypatch)
    logs = world.repo.parent / "project-wt/logs"
    logs.mkdir(parents=True)
    earlier = review_grade.store(review_grade.reserve(logs, 20, HEAD), {
        "repository": "octo/project", "pr": 20, "issue": 1, "head": HEAD, "reviewer": "codex", "verdict": "changes",
        "findings": ["Done check 1 is unmet."], "notes": [], "lens_mode": None, "lens_checks": []})
    assert review_grade.main(["--logs", str(logs), "grade", f"{earlier.name}#f1", "useful"]) == 0
    kept = earlier.read_bytes()
    world.verdict = {"verdict": "changes", "findings": ["Done check 2 is unmet."]}
    assert world.execute() == 0
    later = logs / "reviews" / f"pr20-{HEAD[:12]}-2.json"
    [row] = lens_rows(world, "review")
    assert row[4] == str(later) and earlier.read_bytes() == kept
    assert json.loads(later.read_text(encoding="utf-8"))["findings"] == ["Done check 2 is unmet."]
    assert list(review_grade.ungraded(logs)) == [(f"{later.name}#f1", "Done check 2 is unmet.")]


@pytest.mark.parametrize("verdict", ["approve", "changes"])
@pytest.mark.parametrize("fault", ["file", "symlink", "permission", "store"])
def test_a_verdict_that_cannot_be_kept_still_applies(world, monkeypatch, tmp_path, verdict, fault):
    """Review of PR #131: a reviews/ folder that refused the verdict failed the item, so the approved merge or the
    requested fix never started, and each later poll paid for the review again. A failure row reports it instead.
    A read-only folder does not refuse a runner with root's privileges, so reserve() raises the refusal itself."""
    fix_ends_the_run(world, monkeypatch)
    logs = world.repo.parent / "project-wt/logs"
    logs.mkdir(parents=True)
    folder, outside = logs / "reviews", tmp_path / "outside"
    outside.mkdir()
    if fault == "file":
        folder.write_text("not a folder\n", encoding="utf-8")
    elif fault == "symlink":
        folder.symlink_to(outside, target_is_directory=True)
    elif fault == "permission":
        def reserve(logs, pr, head):
            raise PermissionError(13, "Permission denied", str(folder))
        monkeypatch.setattr(review_grade, "reserve", reserve)
    else:
        def store(path, review):
            raise OSError(28, "No space left on device")
        monkeypatch.setattr(review_grade, "store", store)
    world.verdict = {"verdict": verdict, "findings": [] if verdict == "approve" else ["Done check 1 is unmet."]}
    assert world.execute() == 0
    assert world.has("gh", "pr", "merge") == (verdict == "approve")
    assert [row[3] for row in lens_rows(world, "fix")] == (
        [] if verdict == "approve" else ["Review requested changes: " + json.dumps(["Done check 1 is unmet."])])
    [review] = lens_rows(world, "review")  # the next poll does not pay for it again
    [failure] = lens_rows(world, "failure")
    assert failure[1] == "pr#20" and "review_grade.py cannot grade this review" in failure[3]
    if fault == "store":
        reserved = folder / f"pr20-{HEAD[:12]}.json"
        assert review[4] == failure[4] == str(reserved) and reserved.read_bytes() == b""
    else:
        assert review[4] == world.prs[0]["url"] and failure[4] == str(folder)
    assert not list(outside.iterdir())


FINDINGS = ["Done check 1 is unmet.", "The café test is missing."]


def lose_the_network_after_the_review(world, monkeypatch, command, error, seconds=300):
    """Fail command for some time from the moment that the reviewer returned its verdict. Return the reviews' times."""
    reviews = []
    after = world.after_review
    world.after_review = lambda: (reviews.append(world.clock), after())
    fail_reads(world, monkeypatch, lambda cmd: (error(cmd) if callable(error) else error) if reviews and (
        world.clock < reviews[0] + seconds and cmd[:len(command)] == command) else None)
    return reviews


@pytest.mark.parametrize(("command", "error"), [
    (["gh", "issue", "view"], TLS), (["gh", "pr", "view"], lambda cmd: subprocess.TimeoutExpired(cmd, 60)),
    (["git", "ls-remote"], lambda cmd: subprocess.TimeoutExpired(cmd, 60)),
], ids=["handshake", "hung-read", "hung-origin"])
def test_network_failure_after_a_review_that_requests_changes_starts_its_fix_and_no_second_review(
        world, monkeypatch, command, error):
    """2026-12-27: gh issue view failed 11 s after the verdict on PR #86 was stored, and the next poll paid for a second
    review of the same head."""
    fix_ends_the_run(world, monkeypatch)
    world.verdict = {"verdict": "changes", "findings": FINDINGS}
    reviews = lose_the_network_after_the_review(world, monkeypatch, command, error)
    assert world.execute() == 0
    assert len(reviews) == 1 and list(stored_reviews(world)) == [f"pr20-{HEAD[:12]}.json"]
    assert len(reasons(world, "review")) == 1
    assert reasons(world, "fix")[0] == f"kept review of {HEAD} requests changes"
    assert len(world.prompts) == 2  # the review and its fix, which gets each finding
    assert "Review requested changes:\n" + json.dumps(FINDINGS, ensure_ascii=False) in world.prompts[1]
    assert not reasons(world, "failure") and not world.has("gh", "pr", "merge")


def test_network_failure_after_an_approval_merges_without_a_second_review(world, monkeypatch):
    reviews = lose_the_network_after_the_review(world, monkeypatch, ["gh", "issue", "view"], TLS)
    assert world.execute() == 0
    assert len(reviews) == 1 and world.prs[0]["state"] == "MERGED"
    assert any(r.startswith(f"kept approval of {HEAD}") for r in reasons(world, "merge"))
    assert reasons(world, "network") and not reasons(world, "failure")


@pytest.mark.parametrize(("change", "actions"), [
    ("push", ["review", "review"]), ("scope", ["review", "review"]), ("draft", ["review", "fix"]),
    ("paused", ["review", "fix", "fix"])])
def test_kept_review_covers_only_its_own_head_and_scope(world, change, actions):
    """The network stops the item of a review that requests changes. A push or an edit of the issue then gets a review
    of its own. A PR that is a draft for a while, or that its owner pauses while the fix starts, gets no second one."""
    pull, started = world.prs[0], []

    def start(job, scratch):
        started.append(job.action)
        if len(started) == 1:  # what the item reports
            (scratch / "network").write_text(json.dumps({"lost": True, "events": []}))
            (scratch / "verdict").write_text(json.dumps({"head": HEAD, "findings": FINDINGS}))
            (scratch / "rereview").write_text("0")
            if change == "push":
                world.advance_head(COMMIT)
            elif change == "scope":
                world.issues[0]["body"] += "\nAlso log each update."
            pull["isDraft"] = change == "draft"
            return SimpleNamespace(poll=lambda: 1)
        assert job.verdict == ({"head": HEAD, "findings": FINDINGS} if started[-1] == "fix" else {})
        if change == "paused" and len(started) == 2:
            pull["labels"] = labels("needs-owner")
            return inline_job(job, scratch)
        world.issues[0]["state"] = "CLOSED"  # the run ends
        return SimpleNamespace(poll=lambda: 0)

    def owner_acts(tick):
        def ticks(queue):
            active = tick(queue)
            waited = started and (pull["isDraft"] or pull["labels"])
            pull.update(isDraft=False, labels=[])
            return active or waited
        return ticks
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ap.Queue, "tick", owner_acts(ap.Queue.tick))
        assert ap.main(["--repo", str(world.repo), "--interval", "1"], start_job=start) == 0
    assert started == actions and not world.prompts
    assert not reasons(world, "failure")


def test_a_failed_fix_of_a_kept_review_is_reviewed_again_as_before(world, monkeypatch):
    """Only the network keeps a review for a later item, here twice: the first fix item meets the same outage. A fix that
    failed for its own reasons still gets a new review."""
    world.verdict = {"verdict": "changes", "findings": FINDINGS}
    world.staged = b""  # the fix worker changes nothing
    reviews = lose_the_network_after_the_review(world, monkeypatch, ["gh", "issue", "view"], TLS)
    world.execute()
    steps = [r[2] for r in world.rows() if r[1] == "pr#20" and r[2] in {"review", "fix", "failure"}]
    assert steps[:5] == ["review", "fix", "fix", "failure", "review"] and len(reviews) == 2, steps


def test_an_outage_that_stops_the_run_after_a_review_starts_no_second_one(world, monkeypatch):
    world.verdict = {"verdict": "changes", "findings": FINDINGS}
    reviews = lose_the_network_after_the_review(world, monkeypatch, ["gh"], TLS, seconds=9000)
    assert world.execute("--interval", "180") == 1
    assert len(reviews) == 1 and reasons(world, "stop")[0].startswith("network outage of more than 60 minutes")


@pytest.mark.parametrize("push", ["reset", "hung"])
def test_a_fix_push_whose_result_origin_does_not_tell_starts_no_second_review(world, monkeypatch, push):
    """Review of PR #154: the network reset the push of the fix, and then the read of the branch from origin ran out of
    time. The item dropped the review, so the next poll paid for another one of the same head. If the push ran out of
    time too, the row is a failure that names the network, as Git can have published the fix."""
    fix_ends_the_run(world, monkeypatch)
    world.verdict = {"verdict": "changes", "findings": FINDINGS}
    pushes = []

    def fails(cmd):
        if cmd[:2] == ["git", "push"] and not pushes:
            pushes.append(cmd)
            return subprocess.TimeoutExpired(cmd, 60) if push == "hung" else "Connection reset by peer"
        if cmd[:2] == ["git", "ls-remote"] and cmd[-1] == f"refs/heads/{world.prs[0]['headRefName']}":
            return subprocess.TimeoutExpired(cmd, 60)
    fail_reads(world, monkeypatch, fails)
    assert world.execute() == 0
    steps = [r[2] for r in world.rows() if r[1] == "pr#20" and r[2] in {"review", "fix", "push", "network", "failure"}]
    assert steps == ["review", "fix", "network" if push == "reset" else "failure", "fix", "push"]
    assert all(r.startswith("network: nothing tells whether origin has the push") for r in reasons(world, "failure"))
    assert "autopilot-fix-1" in ap.tags(world.prs[0])  # origin can have the push, so its round stays used
    assert reasons(world, "fix")[1] == f"kept review of {HEAD} requests changes"
    assert len(world.prompts) == 3  # the review and two fix rounds, each with the findings
    assert all(json.dumps(FINDINGS, ensure_ascii=False) in prompt for prompt in world.prompts[1:])


@pytest.mark.parametrize("kept", [True, False], ids=["kept-review", "no-review"])
def test_the_fix_of_a_conflict_on_a_reviewed_head_gets_its_findings(world, monkeypatch, kept):
    """Review of PR #154: main moved into a conflict with the PR while the network was out after its review. The
    conflict fix pushed a new head, and its worker never saw the findings."""
    fix_ends_the_run(world, monkeypatch)
    pull = world.prs[0]
    if kept:
        world.verdict = {"verdict": "changes", "findings": FINDINGS}
        reviews = lose_the_network_after_the_review(world, monkeypatch, ["gh", "issue", "view"], TLS)
        started = world.after_review
        world.after_review = lambda: (started(), pull.update(mergeStateStatus="DIRTY", mergeable="CONFLICTING"))
    else:
        pull.update(mergeStateStatus="DIRTY", mergeable="CONFLICTING")
    assert world.execute() == 0
    assert len(world.prompts) == 1 + kept and world.has("git", "push")
    assert not kept or len(reviews) == 1
    task = ("Resolve the merge conflicts with origin/main. Stage each resolution with git add or git rm and leave the "
            "merge uncommitted.")
    findings = "\nReview requested changes:\n" + json.dumps(FINDINGS, ensure_ascii=False) if kept else ""
    assert world.prompts[-1].endswith(f"\nFix PR #20 at {HEAD}.\n{task}{findings}\n")
