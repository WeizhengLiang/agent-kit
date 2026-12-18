"""Tests for workers/run_workers.py. No test starts Codex or Claude Code or touches GitHub."""

from __future__ import annotations

import dataclasses
import fcntl
import json
import os
import re
import signal
import stat
import subprocess
import sys
import time
import tomllib
import tracemalloc
from collections.abc import Collection
from contextlib import contextmanager, suppress
from fnmatch import fnmatchcase
from pathlib import Path
from threading import Barrier, Event, Lock, Thread

import pytest

from test_new_hub import runner_hubs, write_inventory

sys.path.insert(0, str(Path(__file__).parent))
import run_workers  # noqa: E402
import setup_claude_home  # noqa: E402
import setup_codex_home  # noqa: E402
from test_setup_claude_home import (AUTH_OVERRIDES, CREDENTIAL_VARS, break_claude_home, extra_headers, held_slots,
                                    local_claude_runs, ready_claude_home, synthetic_git_only,
                                    undenied_store_outside_the_root, watch_temp_folders)
from test_setup_codex_home import (NESTED_ARRAYS, NEXT_MODEL, SANDBOX_MODE, TEST_MODELS, TOML_1_1, UNKNOWN_USERS_FOLDER,
                                   break_worker_home, codex_config_in, ready_worker_home, refresh_command,
                                   selected_profile, trust, write_models_cache)

pytestmark = pytest.mark.usefixtures("ready_worker_home")


@pytest.fixture(autouse=True)
def fixed_git_settings(monkeypatch, tmp_path_factory):
    """Fixed git settings for every test home, including ready_worker_home's, which autouse fixtures precede."""
    local_claude_runs(monkeypatch, tmp_path_factory.mktemp("runs"))


@pytest.fixture(autouse=True)
def launcher_hub(tmp_path, monkeypatch):
    import new_hub
    kit = tmp_path / "production/agent-kit"
    monkeypatch.setattr(new_hub, "KIT", kit)
    kit.parent.mkdir()
    write_inventory(tmp_path, kit, "octo/repo")
    (kit.parent / "hubs.toml").write_text("hubs = " + json.dumps([str(tmp_path)]))
    checkout = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(checkout)], check=True)
    subprocess.run(["git", "-C", str(checkout), "remote", "add", "origin", "https://github.com/octo/repo"], check=True)
    monkeypatch.chdir(tmp_path)


SHA = "a" * 40


def fake(state: str = "OPEN", bodies: dict[int, str] | None = None, *, closed: Collection[int] = (),
         prs: Collection[dict] = (), processes: str = ""):
    """A command runner for the launcher. bodies holds every issue in the repo, in state unless closed names it.
    prs are the open PRs as `gh pr list` prints them, and processes is what `ps` prints."""
    calls: list[list[str]] = []

    def run(cmd, **kw):
        if cmd[0] == "git" and "get-url" in cmd:
            return subprocess.CompletedProcess(cmd, 0, "https://github.com/octo/repo", "")
        calls.append(cmd)
        if cmd[:3] == ["gh", "issue", "view"]:
            n = int(cmd[3].rsplit("/", 1)[-1])  # a number or an issue URL
            body = bodies[n] if bodies is not None else "### Goal\n\nx"
            out = json.dumps({"title": "Replay a hand: PokerKit!", "body": body,
                              "state": "CLOSED" if n in closed else state})
        elif cmd[:3] == ["gh", "issue", "list"]:
            out = json.dumps([{"number": n, "body": body} for n, body in (bodies or {}).items()
                              if state == "OPEN" and n not in closed])
        elif cmd[:3] == ["gh", "pr", "list"]:
            out = json.dumps(list(prs))
        elif cmd[0] == "ps":
            out = processes
        elif cmd[:3] == ["uv", "cache", "dir"]:
            out = "/tmp/uv-cache\n"
        elif cmd == ["git", "rev-parse", "--verify", "FETCH_HEAD^{commit}"]:
            out = SHA + "\n"
        elif cmd[:3] == ["git", "rev-parse", "HEAD"]:
            out = f"{SHA}\n{SHA}\n"
        elif cmd == ["git", "branch", "--show-current"]:
            out = kw["cwd"].name + "\n"
        elif cmd[:2] == ["git", "diff"]:
            out = b"workers/file.py\0" if kw["cwd"].name.startswith("1-") else b"hooks/file.py\0"
        else:
            out = ""
        if cmd[:3] == ["gh", "pr", "create"]:
            run.bodies.append(kw["input"] if "--body-file" in cmd else cmd[cmd.index("--body") + 1])
        return subprocess.CompletedProcess(cmd, 0, out, "")

    run.bodies = []  # each PR body, from --body or from stdin
    return run, calls


def test_slug_is_short_and_safe():
    assert run_workers.slug("Replay a hand: PokerKit!") == "replay-a-hand-pokerkit"
    assert len(run_workers.slug("x" * 99)) == 40


@pytest.mark.parametrize("engine", ["claude", "codex"])
def test_brief_carries_rules_and_issue(engine):
    text = run_workers.brief(4, "Title", "Body text", False, engine)
    assert "Issue #4: Title\n\nBody text" in text
    assert "Read any documents the issue names." in text
    assert "Do not seek GitHub access, commit, push, merge or open pull requests." in text
    assert text.startswith("Read any documents")


@pytest.mark.parametrize("term", ["poker", "plan.md"])
def test_brief_header_is_product_neutral(term):
    assert term not in run_workers.HEADER.lower()


def test_brief_header_is_at_most_12_lines():
    assert len(run_workers.HEADER.splitlines()) <= 12


CODEX_RESET_RULE = (
    "The owner explicitly requests and allows one Codex usage-limit reset per task, when Codex reports that 1% or less "
    "of the weekly limit is left. Use it only in that case, never more than once per task. Report its use in your "
    "report for the PR, with the remaining percentage that Codex reported."
)


@pytest.mark.parametrize("engine", ["claude", "codex"])
def test_brief_allows_one_codex_reset_at_one_percent_weekly_left(engine):
    """The Codex app uses a reset only when the conversation explicitly requests it."""
    paragraphs = [" ".join(p.split()) for p in run_workers.brief(4, "T", "B", False, engine).split("\n\n")]
    assert CODEX_RESET_RULE in paragraphs


@pytest.mark.parametrize(("engine", "start"), [("claude", "/pstack:poteto-mode\n"), ("codex", "$pstack:poteto-mode\n")])
def test_brief_with_pstack_starts_poteto_mode_for_its_engine(engine, start):
    assert run_workers.brief(4, "T", "B", True, engine).startswith(start)


def codex_config(cmd):
    config = {}
    for i, arg in enumerate(cmd):
        if arg == "-c":
            config |= tomllib.loads(cmd[i + 1])
    return config


def test_codex_cmd_uses_the_worker_profile_stdin_and_the_newest_model_on_the_normal_tier():
    cmd = run_workers.codex_cmd(Path("/w"), Path("/r.md"), "/c")
    assert cmd[:2] == ["codex", "exec"]
    # No -s: it would make Codex ignore the worker profile, which denies the credential stores.
    assert selected_profile(cmd) == setup_codex_home.PROFILE == "agent-kit-worker"
    # -c values outrank a trusted checkout's .codex/config.toml, so the checkout cannot select fast mode,
    # another model or another permission profile.
    assert codex_config(cmd) == {"default_permissions": "agent-kit-worker", "service_tier": "default",
                                 "model": "test-model"}
    # The profile writes the run's folder and each added folder: the worktree and the uv cache.
    assert cmd[cmd.index("--add-dir") + 1] == "/c"
    assert cmd[cmd.index("-C") + 1] == "/w" and cmd[cmd.index("-o") + 1] == "/r.md"
    assert cmd[-1] == "-"


def test_codex_dry_run_shows_the_worker_profile(tmp_path, capsys):
    run, _ = fake()
    assert run_workers.main(["--repo", str(tmp_path / "repo"), "--engine", "codex", "--dry-run", "1"], run=run) == 0
    line = capsys.readouterr().out
    assert """ codex exec -c 'default_permissions="agent-kit-worker"' """ in line
    assert " --add-dir /tmp/uv-cache " in line
    assert " -s " not in line and "workspace-write" not in line and "sandbox_" not in line


def test_codex_cmd_selects_fast_mode_only_on_request():
    normal = run_workers.codex_cmd(Path("/w"), Path("/r.md"), "/c")
    fast = run_workers.codex_cmd(Path("/w"), Path("/r.md"), "/c", fast=True)
    assert codex_config(fast)["service_tier"] == "fast"
    # Only the tier value differs, so --fast changes nothing else in the command.
    assert fast == [arg.replace('service_tier="default"', 'service_tier="fast"') for arg in normal]


def test_fast_flag_changes_only_the_codex_tier(tmp_path, capsys):
    run, _ = fake()
    args = ["--repo", str(tmp_path / "repo"), "--engine", "codex", "--dry-run", "1"]
    assert run_workers.main(args, run=run) == 0
    normal = capsys.readouterr().out
    assert run_workers.main([*args, "--fast"], run=run) == 0
    fast = capsys.readouterr().out
    assert """ -c 'service_tier="default"' """ in normal and 'service_tier="fast"' not in normal
    assert fast == normal.replace('service_tier="default"', 'service_tier="fast"')


@pytest.mark.parametrize("engine", [[], ["--engine", "claude"]], ids=["build-row", "flag"])
def test_fast_flag_is_refused_for_claude(tmp_path, monkeypatch, capsys, ready_claude_home, engine):
    run, calls = fake()
    monkeypatch.setattr(subprocess, "run", run)
    for dry in (["--dry-run"], []):
        assert run_workers.main(["--repo", str(tmp_path / "repo"), *engine, "--fast", *dry, "1"], run=run) == 1
        output = capsys.readouterr()
        assert "would run" not in output.out
        assert "--fast" in output.err and "--engine codex" in output.err and "extra usage" in output.err
    assert not calls
    with pytest.raises(ValueError, match="extra usage"):
        run_workers.claude_cmd(Path("/w"), Path("/r.md"), "/c", fast=True)


def test_fast_codex_run_says_so_in_its_log_and_pr(tmp_path, monkeypatch):
    run, calls = fake()

    def codex(cmd, **kw):
        if cmd[:2] == ["codex", "exec"]:
            os.write(kw["stdout"].fileno(), b"codex output\n")
        return run(cmd, **kw)

    clock = iter([100.0, 850.0])
    monkeypatch.setattr(run_workers, "monotonic", lambda: next(clock))
    monkeypatch.setattr(subprocess, "run", codex)
    assert run_workers.main(["--repo", str(tmp_path / "repo"), "--engine", "codex", "--fast", "1"]) == 0
    assert codex_config(next(c for c in calls if c[:2] == ["codex", "exec"]))["service_tier"] == "fast"
    log = (tmp_path / "repo-wt/logs/1.log").read_text()
    assert log == "Worker model: test-model, fast mode\ncodex output\n"
    assert [line for line in body_of(run).splitlines() if line.startswith("Worker usage:")] == [
        "Worker usage: 12.5 min, model test-model, fast mode."]


def test_codex_launch_passes_the_model_listed_at_launch(tmp_path, capsys, ready_worker_home):
    run, _ = fake()
    args = ["--repo", str(tmp_path / "repo"), "--engine", "codex", "--dry-run", "1"]
    assert run_workers.main(args, run=run) == 0
    assert """ -c 'model="test-model"' """ in capsys.readouterr().out
    write_models_cache(ready_worker_home, [*TEST_MODELS, NEXT_MODEL])  # a model ships after setup
    assert run_workers.main(args, run=run) == 0
    assert """ -c 'model="test-next"' """ in capsys.readouterr().out


@pytest.mark.parametrize("fault", ["missing", "stale"])
def test_codex_launch_refuses_without_a_current_model_cache(tmp_path, monkeypatch, capsys, ready_worker_home, fault):
    if fault == "missing":
        (ready_worker_home / "models_cache.json").unlink()
    else:
        write_models_cache(ready_worker_home, version="0.9.0")
    run, calls = fake()
    args = ["--repo", str(tmp_path / "repo"), "--engine", "codex", "1"]
    for dry in (["--dry-run"], []):
        assert run_workers.main([*args, *dry], run=run) == 1
        output = capsys.readouterr()
        message = output.out + output.err
        assert "models_cache.json" in message and refresh_command(ready_worker_home) in message.splitlines()
        assert "would run" not in message and "model=" not in message
    assert not any(c[0] in ("codex", "git") for c in calls)


def test_codex_log_and_pr_name_the_model_of_the_run(tmp_path, monkeypatch):
    run, calls = fake()

    def codex(cmd, **kw):
        if cmd[:2] == ["codex", "exec"]:
            os.write(kw["stdout"].fileno(), b"codex output\n")  # as the child process writes to the log
        return run(cmd, **kw)

    clock = iter([100.0, 850.0])
    monkeypatch.setattr(run_workers, "monotonic", lambda: next(clock))
    monkeypatch.setattr(subprocess, "run", codex)
    assert run_workers.main(["--repo", str(tmp_path / "repo"), "--engine", "codex", "1"]) == 0
    assert codex_config(next(c for c in calls if c[:2] == ["codex", "exec"]))["model"] == "test-model"
    log = (tmp_path / "repo-wt/logs/1.log").read_text()
    assert log == "Worker model: test-model\ncodex output\n"
    create = next(c for c in calls if c[:3] == ["gh", "pr", "create"])
    body = create[create.index("--body") + 1]
    assert [line for line in body.splitlines() if line.startswith("Worker usage:")] == [
        "Worker usage: 12.5 min, model test-model."]


def test_codex_report_reaches_the_pr_unchanged(tmp_path, monkeypatch):
    """Only Claude reports are shortened to fit, and only Claude bodies go to stdin."""
    report = "€" * 70_000  # more than GitHub takes, which gh then reports as for any long body
    run, calls = fake()

    def codex(cmd, **kw):
        if cmd[:2] == ["codex", "exec"]:
            Path(cmd[cmd.index("-o") + 1]).write_text(report, encoding="utf-8")
        return run(cmd, **kw)

    clock = iter([100.0, 850.0])
    monkeypatch.setattr(run_workers, "monotonic", lambda: next(clock))
    monkeypatch.setattr(subprocess, "run", codex)
    assert run_workers.main(["--repo", str(tmp_path / "repo"), "--engine", "codex", "1"]) == 0
    create = next(c for c in calls if c[:3] == ["gh", "pr", "create"])
    assert "--body-file" not in create
    assert create[create.index("--body") + 1] == f"""Closes #1.

Worker: codex exec.

Worker usage: 12.5 min, model test-model.

## Worker report

{report}"""


def test_dry_run_reads_issue_and_changes_nothing(tmp_path: Path):
    run, calls = fake()
    line = run_workers.work(2, tmp_path / "pokerlab", pstack=False, dry=True, run=run, start_point="main",
                            engine="codex")
    assert line.startswith("#2: would run in") and "2-replay-a-hand-pokerkit" in line
    assert not any(c[0] == "git" for c in calls)


def test_only_codex_runs_without_github_login(tmp_path: Path, monkeypatch, ready_worker_home):
    owner = {"CODEX_HOME": str(tmp_path / "owner-codex"), "GH_CONFIG_DIR": str(tmp_path / "owner"),
             "GH_TOKEN": "test-gh", "GITHUB_TOKEN": "test-github"}
    for key, value in owner.items():
        monkeypatch.setenv(key, value)
    worker_dirs = []
    run, calls = fake()

    def subprocess_run(cmd, **kw):
        if cmd[:2] == ["codex", "exec"]:
            assert {key: os.environ.get(key) for key in owner} == owner
            env = kw["env"]
            assert Path(env["CODEX_HOME"]) == ready_worker_home
            config = Path(env["GH_CONFIG_DIR"])
            assert config != Path(owner["GH_CONFIG_DIR"])
            assert list(config.iterdir()) == []
            assert "GH_TOKEN" not in env and "GITHUB_TOKEN" not in env
            assert env["PATH"] == os.environ["PATH"]
            temp = ("TMPDIR", "CLAUDE_CODE_TMPDIR")  # a Codex run keeps the launcher's
            assert {key: env.get(key) for key in temp} == {key: os.environ.get(key) for key in temp}
            worker_dirs.append(config)
        elif cmd[0] == "gh":
            env = kw.get("env", os.environ)
            assert {key: env.get(key) for key in owner} == owner
        return run(cmd, **kw)

    monkeypatch.setattr(subprocess, "run", subprocess_run)
    for n in (1, 2):
        run_workers.work(n, tmp_path / "repo", pstack=False, dry=False, start_point="a" * 40, engine="codex")

    assert [cmd[1] for cmd in calls if cmd[0] == "gh"] == ["issue", "pr"] * 2
    assert len(set(worker_dirs)) == 2
    assert all(not config.exists() for config in worker_dirs)


@pytest.mark.parametrize("fault", ["auth.json", "pstack", "model", "model_reasoning_effort", "models_cache.json"])
def test_launcher_refuses_unready_home(tmp_path, monkeypatch, capsys, ready_worker_home, fault):
    break_worker_home(ready_worker_home, fault, monkeypatch)
    run, calls = fake()
    monkeypatch.setattr(subprocess, "run", run)
    assert run_workers.main(["--repo", str(tmp_path / "repo"), "1"]) == 1
    output = capsys.readouterr()
    message = output.out + output.err
    assert fault in message and "workers/setup_codex_home.py" in message
    assert f"CODEX_HOME='{ready_worker_home}' codex login" in message
    assert not calls


def test_home_lost_during_fetch_refuses_worker(tmp_path, monkeypatch, capsys, ready_worker_home):
    run, calls = fake()

    def lose_login(cmd, **kw):
        if cmd[:2] == ["git", "fetch"]:
            (ready_worker_home / "auth.json").unlink()
        return run(cmd, **kw)

    monkeypatch.setattr(subprocess, "run", lose_login)
    assert run_workers.main(["--repo", str(tmp_path / "repo"), "1"]) == 1
    output = capsys.readouterr()
    assert "codex login" in output.out + output.err
    assert not any(cmd[:2] == ["codex", "exec"] for cmd in calls)


def switch_codex_home(home):
    """Point the test stack at a copy of home's config.toml that trusts no checkout, as an edit of stack.toml can while
    a run holds its slot. Return the new home."""
    other = home.parent / "other worker home"
    other.mkdir()
    config = tomllib.loads((home / "config.toml").read_text())
    config.pop("projects", None)
    (other / "config.toml").write_text("".join(setup_codex_home.toml_lines(config)))
    stack = home.parent / "stack.toml"
    stack.write_text(stack.read_text().replace(f'worker_codex_home = "{home}"', f'worker_codex_home = "{other}"'))
    return other


@pytest.mark.parametrize("case", ["untrusted", "unknown user's folder", "trusted", "TOML 1.1", "nested arrays",
                                  "stack names another home"])
def test_codex_launch_removes_a_worktree_whose_trusted_codex_config_sets_sandbox_mode(tmp_path, monkeypatch, capsys,
                                                                                      ready_worker_home, case):
    """sandbox_mode in a loaded config makes Codex ignore the worker profile and read every file, and the launch's
    -c default_permissions does not outrank it. Codex loads the worktree's .codex/config.toml when the worker home
    trusts the checkout, whose trust a linked worktree takes. Codex review of PR #108 (issue #89).

    A config too deeply nested to parse is refused too, and the check reads the home that the run's CODEX_HOME names,
    even when stack.toml names another by then. A trusted config in TOML 1.1, which Codex reads, is refused by its key,
    and a launch runs when the home also names a folder of an account that does not exist. Codex review of PR #121."""
    repo = (tmp_path / "repo").resolve()
    wt = tmp_path / "repo-wt/1-replay-a-hand-pokerkit"
    real_run = subprocess.run
    real_run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "base"],
             cwd=repo, check=True, capture_output=True)
    runs = case in ("untrusted", "unknown user's folder")
    if case == "unknown user's folder":
        trust(ready_worker_home, UNKNOWN_USERS_FOLDER)
    elif not runs:
        trust(ready_worker_home, repo)
    text = {"nested arrays": NESTED_ARRAYS, "TOML 1.1": TOML_1_1 + SANDBOX_MODE}.get(case, SANDBOX_MODE)
    run, calls = fake()
    homes = []

    def worktree(cmd, **kw):
        if cmd[:3] == ["git", "worktree", "add"]:  # a real linked worktree, as if main held the setting
            real_run(["git", "worktree", "add", "-q", "-b", cmd[5], cmd[6]], cwd=repo, check=True, capture_output=True)
            codex_config_in(Path(cmd[6]), text)
            if case == "stack names another home":
                homes.append(switch_codex_home(ready_worker_home))
        elif cmd[:2] == ["codex", "exec"]:
            homes.append(Path(kw["env"]["CODEX_HOME"]))
        return run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", worktree)
    assert run_workers.main(["--repo", str(tmp_path / "repo"), "--engine", "codex", "1"]) == int(not runs)
    out = capsys.readouterr().out
    added = calls.index(["git", "worktree", "add", "-q", "-b", "1-replay-a-hand-pokerkit", str(wt), SHA])
    if runs:
        assert "failed" not in out and homes == [ready_worker_home]
        return
    assert out.startswith("#1: failed: ") and str(ready_worker_home / "config.toml") in out
    assert (f"\ncannot read {wt}/" if case == "nested arrays" else f"\n{wt}/.codex/config.toml, trusted by ") in out
    assert ("\nsandbox_mode: " in out) is (case != "nested arrays") and "danger-full-access" not in out
    assert not any(str(home) in out for home in homes)
    assert calls[added + 1:] == [["git", "worktree", "remove", "--force", str(wt)],
                                 ["git", "branch", "-D", "1-replay-a-hand-pokerkit"]]


def test_a_codex_folder_check_in_a_run_slot_reads_the_slots_home(tmp_path, ready_worker_home):
    """A fix round and a review call the folder check after they take their run slot, whose CODEX_HOME is the home
    that the slot checked. stack.toml can name another home by then. Outside the slot the check reads the stack's.
    Codex review of PR #121."""
    checkout = tmp_path / "checkout"
    (checkout / ".git").mkdir(parents=True)
    codex_config_in(checkout, SANDBOX_MODE)
    trust(ready_worker_home, checkout)
    check = run_workers.ENGINES["codex"].folder_ready
    with run_workers.run_slot(tmp_path / "gh", "codex") as (_, env):
        switch_codex_home(ready_worker_home)
        assert env["CODEX_HOME"] == str(ready_worker_home)
        with pytest.raises(run_workers.HomeNotReady, match=re.escape(str(ready_worker_home / "config.toml"))):
            check(checkout)
    assert check(checkout) is None  # the stack's home trusts no checkout


@pytest.mark.parametrize("change", ["closed", "blocker added", "blocker reopened"])
def test_codex_launch_checks_its_issue_active_work_and_blockers_again_after_the_fetch(tmp_path, monkeypatch, capsys,
                                                                                       change):
    """A Codex launch waits for no run slot, but the fetch can be slow. Codex review of PR #107 reproduced an issue
    closed meanwhile that reached `git worktree add`."""
    bodies, closed = {1: TASK, 7: "x"}, {7}
    if change == "blocker reopened":
        bodies[1] = TASK.replace("none", "#7")
    run, calls = fake(bodies=bodies, closed=closed)

    def slow_fetch(cmd, **kw):
        if cmd[:2] == ["git", "fetch"]:
            if change == "closed":
                closed.add(1)
            elif change == "blocker added":
                bodies[1] = TASK.replace("none", "#7")
            else:
                closed.clear()
        return run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", slow_fetch)  # the engine too
    assert launch(tmp_path, slow_fetch, 1, dry=False) == 1
    during = "while this launch fetched origin/main"
    assert capsys.readouterr().out == {
        "closed": f"#1: failed: issue #1's state changed {during}. It created no worktree. "
                  "Launch it again to work from the current issue\n",
        "blocker added": f"#1: failed: issue #1's body changed {during}. It created no worktree. "
                         "Launch it again to work from the current issue\n",
        "blocker reopened": f"#1: failed: active work or blockers changed {during}: "
                            "blocked by #7, which is still open. It created no worktree\n"}[change]
    fetched = calls.index(["git", "fetch", "-q", "origin", "main"])
    assert ["gh", "issue", "view", "1", "--json", "title,body,state", "--repo", "octo/repo"] in calls[fetched:]
    assert not any(c[:3] == ["git", "worktree", "add"] or c[:2] == ["codex", "exec"] for c in calls)
    assert claims(tmp_path) == []


def test_closed_issue_is_skipped(tmp_path: Path):
    run, _ = fake(state="CLOSED")
    line = run_workers.work(3, tmp_path, pstack=False, dry=True, run=run, start_point="main", engine="codex")
    assert line == "#3: skipped, issue is CLOSED"


def test_disjoint_issues_run_together(tmp_path: Path, capsys, ready_worker_home):
    (ready_worker_home / "auth.json").unlink()
    run, calls = fake(bodies={1: "Allowed paths: workers/**", 2: "### Allowed paths\n\nhooks/**\n\n### Blocked by\n\nnone"})
    both_workers = Barrier(2)

    def synchronized_run(cmd, **kw):
        if cmd == ["uv", "cache", "dir"]:
            both_workers.wait(timeout=5)
        return run(cmd, **kw)

    assert run_workers.main(["--repo", str(tmp_path / "repo"), "--dry-run", "1", "2"], run=synchronized_run) == 0
    out = capsys.readouterr().out.splitlines()
    assert [line[:3] for line in out] == ["#1:", "#2:"]
    assert sorted(cmd[3] for cmd in calls if cmd[:3] == ["gh", "issue", "view"]) == ["1", "2"]
    assert not any(cmd[0] == "git" for cmd in calls)


def test_parallel_workers_start_from_one_fetched_commit(tmp_path: Path, monkeypatch):
    run, calls = fake(bodies={1: "Allowed paths: workers/**", 2: "Allowed paths: hooks/**"})
    sha = "a" * 40
    both_workers = Barrier(2)

    def fake_run(cmd, **kw):
        result = run(cmd, **kw)
        if cmd == ["git", "rev-parse", "--verify", "FETCH_HEAD^{commit}"]:
            result.stdout = sha + "\n"
        elif cmd == ["uv", "cache", "dir"]:
            both_workers.wait(timeout=5)
        return result

    monkeypatch.setattr(subprocess, "run", fake_run)
    args = ["--repo", str(tmp_path / "repo"), "--base", "release", "1", "2"]
    assert run_workers.main(args) == 0

    fetches = [cmd for cmd in calls if cmd[:2] == ["git", "fetch"]]
    assert fetches == [["git", "fetch", "-q", "origin", "release"]]
    resolutions = [cmd for cmd in calls if cmd[:2] == ["git", "rev-parse"] and "FETCH_HEAD^{commit}" in cmd]
    assert len(resolutions) == 1
    assert calls.index(fetches[0]) < calls.index(resolutions[0]) < calls.index(["uv", "cache", "dir"])
    starts = [cmd[-1] for cmd in calls if cmd[:3] == ["git", "worktree", "add"]]
    assert starts == [sha, sha]
    targets = [cmd[cmd.index("--base") + 1] for cmd in calls if cmd[:3] == ["gh", "pr", "create"]]
    assert targets == ["release", "release"]


def test_shared_path_refuses_whole_batch_but_each_issue_runs_alone(tmp_path, capsys):
    shared = "src/pokerlab/cli/**"
    bodies = {
        1: "Allowed paths: docs/**",
        2: f"### Limits and allowed paths\n\nAllowed paths: `tests/**`, `{shared}`",
        3: f"Allowed paths: {shared}",
    }
    run, calls = fake(bodies=bodies)
    args = ["--repo", str(tmp_path / "repo"), "--dry-run"]
    assert run_workers.main([*args, "1", "2", "3"], run=run) != 0
    out = capsys.readouterr().out
    assert "#2" in out and "#3" in out and shared in out
    assert only_reads(calls)
    for issue in ("2", "3"):
        assert run_workers.main([*args, issue], run=run) == 0
        assert "would run" in capsys.readouterr().out


@pytest.mark.parametrize(("left", "right", "overlap"), [
    ("src/**", "src/new/cli.py", True),
    ("./src/with spaces/", "src/with spaces/new.py", True),
    ("src/**/test_*.py", "src/test_?.py", True),
    ("src/*_test.py", "src/test_*.py", True),
    ("src/[a-f].py", "src/[d-h].py", True),
    ("src/*.py", "src/nested/*.py", False),
    ("src/**/test_*.py", "src/**/*.md", False),
    ("src/[!a-z].py", "src/[c-f].py", False),
    ("src/cli/**", "src/client/**", False),
])
def test_globs_can_match_the_same_file_even_in_an_empty_repo(tmp_path, capsys, left, right, overlap):
    run, _ = fake(bodies={1: f"Allowed paths: `{left}`", 2: f"Allowed paths: `{right}`"})
    code = run_workers.main(["--repo", str(tmp_path / "repo"), "--dry-run", "1", "2"], run=run)
    assert (code != 0) == overlap
    if overlap:
        out = capsys.readouterr().out
        assert left in out and right in out


@pytest.mark.parametrize("body", ["### Goal\n\nx", "Allowed paths:   \n\n### Blocked by\nnone"])
def test_missing_paths_refuse_parallel_run(tmp_path, capsys, body):
    run, calls = fake(bodies={1: "Allowed paths: workers/**", 2: body})
    assert run_workers.main(["--repo", str(tmp_path / "repo"), "--dry-run", "1", "2"], run=run) != 0
    out = capsys.readouterr().out
    assert "#2" in out and "Allowed paths:" in out
    assert only_reads(calls)


def test_allow_overlap_skips_the_check(tmp_path, capsys):
    run, _ = fake(bodies={1: "Allowed paths: workers/**", 2: "Allowed paths: workers/**", 3: ""})
    args = ["--repo", str(tmp_path / "repo"), "--dry-run", "--allow-overlap", "1", "2", "3"]
    assert run_workers.main(args, run=run) == 0
    assert capsys.readouterr().out.count("would run") == 3


# --- Active work: running workers, open PRs and blockers -------------------------------------------------

TASK = "### Allowed paths\n\nworkers/run_workers.py\n\n### Blocked by\n\nnone"
READS = (["gh", "issue", "view"], ["gh", "issue", "list"], ["gh", "pr", "list"])


def only_reads(calls) -> bool:
    """The launcher read issues, PRs and processes, and created no worktree, fetched nothing and ran no engine."""
    return all(cmd[:3] in READS or cmd[0] == "ps" for cmd in calls)


def open_pr(number: int, *issues: int, repo: str = "octo/repo") -> dict:
    """An open PR, as `gh pr list --json number,closingIssuesReferences` prints it."""
    return {"number": number, "closingIssuesReferences": [
        {"number": n, "url": f"https://github.com/{repo}/issues/{n}"} for n in issues]}


def running_worker(tmp_path: Path, n: int, engine: str) -> str:
    """`ps` output for a live worker that the launcher started for issue n in this repo's worktree folder."""
    wt = tmp_path / f"repo-wt/{n}-active-task"
    subprocess.run(["git", "init", "-q", str(wt)], check=True)
    subprocess.run(["git", "-C", str(wt), "remote", "add", "origin", "https://github.com/octo/repo"], check=True)
    cmd = run_workers.ENGINES[engine].command(wt, wt.parent / f"logs/{n}.result.md", "/tmp/uv-cache")
    return f"/usr/sbin/sshd -D\n/usr/local/bin/{' '.join(cmd)}\n"


def launch(tmp_path: Path, run, *issues: int, dry: bool = True, flags: tuple[str, ...] = ()) -> int:
    args = ["--repo", str(tmp_path / "repo"), "--engine", "codex", *flags, *(["--dry-run"] if dry else [])]
    return run_workers.main([*args, *map(str, issues)], run=run)


DRY_AND_REAL = pytest.mark.parametrize("dry", [True, False], ids=["dry-run", "launch"])


@DRY_AND_REAL
@pytest.mark.parametrize("engine", ["codex", "claude"])
def test_overlap_with_a_running_worker_is_refused(tmp_path, capsys, dry, engine):
    run, calls = fake(bodies={1: TASK, 8: "Allowed paths: workers/**"}, processes=running_worker(tmp_path, 8, engine))
    assert launch(tmp_path, run, 1, dry=dry) == 1
    assert capsys.readouterr().out == (
        "#1: failed: allowed path workers/run_workers.py overlaps #8's workers/** (#8 has a running worker)\n")
    assert only_reads(calls)


@DRY_AND_REAL
def test_overlap_with_an_open_pr_is_refused(tmp_path, capsys, dry):
    # Another repository's #10 has the same number as this repository's #10, which no PR closes.
    prs = [open_pr(15, 9), open_pr(16, 10, repo="other/repo")]
    run, calls = fake(bodies={1: TASK, 9: "Allowed paths: `workers/**`", 10: "Allowed paths: workers/**"}, prs=prs)
    assert launch(tmp_path, run, 1, dry=dry) == 1
    assert capsys.readouterr().out == (
        "#1: failed: allowed path workers/run_workers.py overlaps #9's workers/** (#9 has open PR #15)\n")
    assert only_reads(calls)
    for kind, fields in [("pr", "number,closingIssuesReferences"), ("issue", "number,body")]:
        [listed] = [cmd for cmd in calls if cmd[:3] == ["gh", kind, "list"]]
        assert listed.count("--repo") == 1 and listed[listed.index("--repo") + 1] == "octo/repo"
        assert listed[listed.index("--state") + 1] == "open" and listed[listed.index("--json") + 1] == fields


def test_disjoint_active_work_lets_an_issue_run(tmp_path, capsys):
    bodies = {1: TASK, 8: "Allowed paths: docs/**", 9: "Allowed paths: workers/test_*.py"}
    run, _ = fake(bodies=bodies, prs=[open_pr(15, 9)], processes=running_worker(tmp_path, 8, "codex"))
    assert launch(tmp_path, run, 1) == 0
    assert capsys.readouterr().out.startswith("#1: would run")


@pytest.mark.parametrize("body", ["### Goal\n\nx", "### Allowed paths\n\n_No response_", "Allowed paths: /src/**"])
def test_active_issue_without_readable_paths_blocks_every_launch(tmp_path, capsys, body):
    run, calls = fake(bodies={1: "Allowed paths: docs/**", 9: body}, prs=[open_pr(15, 9)])
    assert launch(tmp_path, run, 1) == 1
    assert capsys.readouterr().out == (
        "#1: failed: #9 names no readable Allowed paths, so it reserves every path (#9 has open PR #15)\n")
    assert only_reads(calls)
    assert launch(tmp_path, run, 1, flags=("--allow-overlap",)) == 0
    assert capsys.readouterr().out.startswith("#1: would run")


def test_allow_overlap_overrides_overlaps_with_active_work(tmp_path, capsys):
    bodies = {1: TASK, 8: "Allowed paths: workers/**", 9: "Allowed paths: workers/run_workers.py"}
    run, _ = fake(bodies=bodies, prs=[open_pr(15, 9)], processes=running_worker(tmp_path, 8, "codex"))
    assert launch(tmp_path, run, 1) == 1
    out = capsys.readouterr().out
    assert "#8 has a running worker" in out and "#9 has open PR #15" in out
    assert launch(tmp_path, run, 1, flags=("--allow-overlap",)) == 0
    assert capsys.readouterr().out.startswith("#1: would run")


@pytest.mark.parametrize("flags", [(), ("--allow-overlap",)])
def test_issue_with_its_own_running_worker_or_open_pr_is_refused(tmp_path, capsys, flags):
    run, calls = fake(bodies={8: TASK, 9: "Allowed paths: docs/**"}, prs=[open_pr(15, 9)],
                      processes=running_worker(tmp_path, 8, "codex"))
    assert launch(tmp_path, run, 8, 9, flags=flags) == 1
    assert capsys.readouterr().out == (
        "#8: failed: #8 already has a running worker\n#9: failed: #9 already has open PR #15\n")
    assert only_reads(calls)


@DRY_AND_REAL
@pytest.mark.parametrize("blocker", ["#7", "https://github.com/octo/repo/issues/7"])
@pytest.mark.parametrize("flags", [(), ("--allow-overlap",)])
def test_open_blocker_is_refused(tmp_path, capsys, dry, blocker, flags):
    body = TASK.replace("none", f"{blocker}, #6")
    run, calls = fake(bodies={1: body, 6: "x", 7: "x"}, closed={6})
    assert launch(tmp_path, run, 1, dry=dry, flags=flags) == 1
    assert capsys.readouterr().out == f"#1: failed: blocked by {blocker}, which is still open\n"
    assert only_reads(calls)


def test_closed_blocker_lets_the_issue_run(tmp_path, capsys):
    body = TASK.replace("none", "#6 https://github.com/octo/repo/issues/5")
    run, calls = fake(bodies={1: body, 5: "x", 6: "x"}, closed={5, 6})
    assert launch(tmp_path, run, 1) == 0
    assert capsys.readouterr().out.startswith("#1: would run")
    # Neither issue is in the open list, so the launcher asks GitHub for each state, as autopilot does.
    assert ["gh", "issue", "view", "6", "--json", "state", "--repo", "octo/repo"] in calls
    assert ["gh", "issue", "view", "https://github.com/octo/repo/issues/5", "--json", "state",
            "--repo", "octo/repo"] in calls


def test_a_failed_blocker_lookup_keeps_the_other_refusals_and_names_itself():
    """Codex review of PR #107: one failed lookup dropped the known open blockers and the path overlaps."""
    body = TASK.replace("none", "#5, https://github.com/octo/repo/issues/6, #7")
    active = {9: ("open PR #15", ["Allowed paths: workers/**"])}

    def state(ref):
        if ref.endswith("6"):
            raise subprocess.CalledProcessError(1, ["gh", "issue", "view", ref], stderr="HTTP 502")
        return "CLOSED"
    assert run_workers._refusals(1, body, {7}, active, state, [(2, "workers/*.py")], allow_overlap=False) == [
        "cannot read the state of blocker https://github.com/octo/repo/issues/6: Command '['gh', 'issue', 'view', "
        "'https://github.com/octo/repo/issues/6']' returned non-zero exit status 1. HTTP 502",
        "blocked by #7, which is still open",
        "allowed path workers/run_workers.py overlaps #9's workers/** (#9 has open PR #15)",
        "allowed path workers/run_workers.py overlaps #2's workers/*.py"]


@DRY_AND_REAL
def test_a_launch_with_a_failed_blocker_lookup_names_it_beside_every_other_refusal(tmp_path, capsys, dry):
    bodies = {1: TASK.replace("none", "#6 #7"), 2: "Allowed paths: workers/**", 6: "x", 7: "x",
              9: "Allowed paths: workers/run_workers.py"}
    run, calls = fake(bodies=bodies, closed={6}, prs=[open_pr(15, 9)])

    def broken(cmd, **kw):
        if cmd[:4] == ["gh", "issue", "view", "6"] and cmd[cmd.index("--json") + 1] == "state":
            calls.append(cmd)
            raise subprocess.CalledProcessError(1, cmd, stderr="HTTP 502")
        return run(cmd, **kw)

    assert launch(tmp_path, broken, 1, 2, dry=dry) == 1
    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith("#1: failed: cannot read the state of blocker #6: ") and out[0].endswith("HTTP 502")
    assert out[1:] == [
        "#1: failed: blocked by #7, which is still open",
        "#1: failed: allowed path workers/run_workers.py overlaps #9's workers/run_workers.py (#9 has open PR #15)",
        "#2: failed: allowed path workers/** overlaps #9's workers/run_workers.py (#9 has open PR #15)",
        "#2: failed: allowed path workers/** overlaps #1's workers/run_workers.py"]
    assert only_reads(calls)


def test_unrecognized_blocker_is_refused(tmp_path, capsys):
    run, calls = fake(bodies={1: TASK.replace("none", "after the release")})
    assert launch(tmp_path, run, 1) == 1
    assert "#1: failed: unrecognized Blocked by reference 'after'" in capsys.readouterr().out
    assert only_reads(calls)


def test_issue_without_paths_runs_alone_but_not_beside_active_work(tmp_path, capsys):
    run, _ = fake(bodies={1: "### Goal\n\nx"})
    assert launch(tmp_path, run, 1) == 0
    assert capsys.readouterr().out.startswith("#1: would run")
    run, _ = fake(bodies={1: "### Goal\n\nx", 9: "Allowed paths: docs/**"}, prs=[open_pr(15, 9)])
    assert launch(tmp_path, run, 1) == 1
    assert capsys.readouterr().out == (
        "#1: failed: parallel runs require a non-empty Allowed paths: line (#9 has open PR #15)\n")


@DRY_AND_REAL
def test_every_refused_issue_is_named_and_none_starts(tmp_path, capsys, dry):
    bodies = {1: TASK.replace("none", "#7"), 2: "Allowed paths: workers/**", 3: "Allowed paths: docs/**",
              7: "x", 9: "Allowed paths: workers/autopilot.py"}
    run, calls = fake(bodies=bodies, prs=[open_pr(15, 9)])
    assert launch(tmp_path, run, 1, 2, 3, dry=dry) == 1
    assert capsys.readouterr().out == (
        "#1: failed: blocked by #7, which is still open\n"
        "#2: failed: allowed path workers/** overlaps #9's workers/autopilot.py (#9 has open PR #15)\n"
        "#2: failed: allowed path workers/** overlaps #1's workers/run_workers.py\n")
    assert only_reads(calls)


@pytest.mark.parametrize("kind", ["pr", "issue"])
def test_unreadable_active_work_refuses_the_launch(tmp_path, capsys, kind):
    run, calls = fake(bodies={1: TASK, 2: "Allowed paths: docs/**"})

    def broken(cmd, **kw):
        if cmd[:3] == ["gh", kind, "list"]:
            raise subprocess.CalledProcessError(1, cmd, stderr="HTTP 502")
        return run(cmd, **kw)

    assert launch(tmp_path, broken, 1, 2, dry=False) == 1
    out = capsys.readouterr().out.splitlines()
    assert [line[:11] for line in out] == ["#1: failed:", "#2: failed:"] and all("HTTP 502" in line for line in out)
    assert only_reads(calls)


@DRY_AND_REAL
@pytest.mark.parametrize("why", ["a running worker", "open PR #15"])
def test_closed_issue_that_is_still_active_keeps_its_paths(tmp_path, capsys, dry, why):
    """The owner can close #8 while its worker runs or its PR is open. The open issues omit it, so the launcher
    reads its body on its own."""
    run, calls = fake(bodies={1: TASK, 8: "Allowed paths: workers/**"}, closed={8},
                      prs=[open_pr(15, 8)] if why.startswith("open PR") else [],
                      processes=running_worker(tmp_path, 8, "codex") if why == "a running worker" else "")
    assert launch(tmp_path, run, 1, dry=dry) == 1
    assert capsys.readouterr().out == (
        f"#1: failed: allowed path workers/run_workers.py overlaps #8's workers/** (#8 has {why})\n")
    assert ["gh", "issue", "view", "8", "--repo", "octo/repo", "--json", "body"] in calls
    assert only_reads(calls)


def test_active_issue_that_cannot_be_read_reserves_every_path(tmp_path, capsys):
    run, calls = fake(bodies={1: TASK}, prs=[open_pr(15, 8)])

    def deleted(cmd, **kw):
        if cmd[:4] == ["gh", "issue", "view", "8"]:
            raise subprocess.CalledProcessError(1, cmd, stderr="Could not resolve to an issue")
        return run(cmd, **kw)

    assert launch(tmp_path, deleted, 1) == 1
    assert capsys.readouterr().out == (
        "#1: failed: #8 cannot be read, so it reserves every path (#8 has open PR #15)\n")
    assert launch(tmp_path, deleted, 1, flags=("--allow-overlap",)) == 0
    assert capsys.readouterr().out.startswith("#1: would run")


# --- Launches of one repository that run at the same time -------------------------------------------------

def claims(tmp_path: Path) -> list[Path]:
    return sorted((tmp_path / "repo-wt/logs/launches").glob("claim-*.json"))


def test_a_launch_claims_its_issues_until_it_ends(tmp_path, monkeypatch, capsys):
    """A second launch sees the first one's issues before their workers show up in `ps` or open a PR."""
    run, calls = fake(bodies={1: "Allowed paths: workers/file.py", 2: "Allowed paths: workers/**"})
    seen = []

    def codex(cmd, **kw):
        if cmd[:2] == ["codex", "exec"]:
            [claim] = claims(tmp_path)
            seen.append(json.loads(claim.read_text()))
            seen.append(run_workers.main(["--repo", str(tmp_path / "repo"), "--dry-run", "2"], run=run))
            seen.append(run_workers.main(["--repo", str(tmp_path / "repo"), "--dry-run", "--allow-overlap", "2"],
                                         run=run))
        return run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", codex)
    assert launch(tmp_path, run_workers._run, 1, dry=False) == 0
    assert seen == [{"pid": os.getpid(), "issues": {"1": "Allowed paths: workers/file.py"}}, 1, 0]
    out = capsys.readouterr().out.splitlines()
    assert out[0] == (f"#2: failed: allowed path workers/** overlaps #1's workers/file.py "
                      f"(#1 has a launch in progress in process {os.getpid()})")
    assert out[1].startswith("#2: would run") and out[2:] == ["#1: "]  # the fake gh prints no PR URL
    assert claims(tmp_path) == []
    assert launch(tmp_path, run, 2) == 0  # a dry run claims nothing
    assert claims(tmp_path) == []


def test_simultaneous_launches_start_one_of_two_overlapping_workers(tmp_path, monkeypatch, capsys):
    """Both launches read the active work at the same moment, before either worker shows up in `ps`."""
    run, calls = fake(bodies={1: "Allowed paths: workers/**", 2: "Allowed paths: workers/file.py hooks/**"})
    refused = Event()

    def slow(cmd, **kw):
        if cmd[0] == "ps":
            time.sleep(0.2)
        elif cmd[:2] == ["codex", "exec"]:
            assert refused.wait(timeout=5), "the other launch was not refused"  # this worker runs until then
        return run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", slow)
    together, codes = Barrier(2), {}

    def start(n):
        together.wait(timeout=5)
        codes[n] = launch(tmp_path, run_workers._run, n, dry=False)
        if codes[n]:
            refused.set()
    threads = [Thread(target=start, args=(n,)) for n in (1, 2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)
    assert sorted(codes.values()) == [0, 1]
    assert sum(cmd[:2] == ["codex", "exec"] for cmd in calls) == 1
    [loser] = [n for n, code in codes.items() if code]
    assert f"#{loser}: failed: " in capsys.readouterr().out
    assert claims(tmp_path) == []


def test_a_claim_counts_only_while_its_launch_holds_it(tmp_path, monkeypatch, capsys):
    """A launch that ends without cleanup leaves its claim, and the next launch removes it."""
    folder = tmp_path / "repo-wt/logs/launches"
    folder.mkdir(parents=True)
    claim = folder / "claim-left.json"
    claim.write_text(json.dumps({"pid": 4242, "issues": {"9": "Allowed paths: workers/**"}}))
    run, _ = fake(bodies={1: "Allowed paths: workers/file.py", 9: "Allowed paths: workers/**"})
    monkeypatch.setattr(subprocess, "run", run)  # the engine too
    with claim.open() as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert launch(tmp_path, run, 1) == 1
        assert capsys.readouterr().out == ("#1: failed: allowed path workers/file.py overlaps #9's workers/** "
                                           "(#9 has a launch in progress in process 4242)\n")
    assert launch(tmp_path, run, 1) == 0  # a dry run leaves the claim in place
    assert capsys.readouterr().out.startswith("#1: would run")
    assert claims(tmp_path) == [claim]
    assert launch(tmp_path, run, 1, dry=False) == 0
    assert capsys.readouterr().out == "#1: \n"  # the fake gh prints no PR URL
    assert claims(tmp_path) == []


def held_claim(tmp_path: Path, issues: dict[str, str]) -> Path:
    """The claim file of a launch in progress, which the caller locks."""
    folder = tmp_path / "repo-wt/logs/launches"
    folder.mkdir(parents=True, exist_ok=True)
    claim = folder / "claim-running.json"
    claim.write_text(json.dumps({"pid": 4242, "issues": issues}))
    return claim


@pytest.mark.parametrize(("launched", "current"), [
    ("Allowed paths: docs/**", "Allowed paths: workers/**"),
    ("Allowed paths: docs/**", "### Goal\n\nx"),
    ("Allowed paths: workers/**", "Allowed paths: docs/**"),
], ids=["widened", "removed", "narrowed"])
def test_an_active_issue_reserves_its_current_paths_and_those_its_launch_started_from(tmp_path, capsys, launched,
                                                                                         current):
    """One worker of a launch opened #9's PR, and another worker of the launch runs on. The owner then changed #9's
    Allowed paths. Its PR can change the paths of either scope."""
    with held_claim(tmp_path, {"9": launched}).open() as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        run, calls = fake(bodies={1: TASK, 9: current}, prs=[open_pr(15, 9)])
        assert launch(tmp_path, run, 1) == 1
    reason = ("#9 names no readable Allowed paths, so it reserves every path" if "Goal" in current else
              "allowed path workers/run_workers.py overlaps #9's workers/**")
    assert capsys.readouterr().out == f"#1: failed: {reason} (#9 has open PR #15)\n"
    assert only_reads(calls)


def opened(tmp_path: Path) -> list[str]:
    return sorted(path.name for path in (tmp_path / "repo-wt/logs/launches").glob("opened-*.json"))


@pytest.mark.parametrize("then", ["unlisted", "linked", "closed", "merged"])
def test_a_new_pr_keeps_the_paths_its_worker_started_from_until_it_closes(tmp_path, monkeypatch, capsys, then):
    """GitHub's first listing after a launch can omit the PR that the launch opened, or the issue it closes (autopilot
    run of 2026-12-17). Listed or not, the PR can change the paths its worker started from, also after the owner
    edits the issue's Allowed paths (Codex review of PR #107). It holds them until it closes."""
    prs, state = [], ["OPEN"]
    bodies = {1: "Allowed paths: workers/file.py", 2: "Allowed paths: workers/** hooks/**"}
    run, calls = fake(bodies=bodies, prs=prs)

    def github(cmd, **kw):
        if cmd[:3] == ["gh", "pr", "create"]:  # PR #21 closes #1, and PR #22 closes #2
            run(cmd, **kw)
            created = 20 + int(cmd[cmd.index("--head") + 1].split("-")[0])
            return subprocess.CompletedProcess(cmd, 0, f"https://github.com/octo/repo/pull/{created}\n", "")
        if cmd[:3] == ["gh", "pr", "view"]:
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"state": state[0]}), "")
        return run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", github)  # the engine too

    assert launch(tmp_path, github, 1, dry=False) == 0
    assert capsys.readouterr().out == "#1: https://github.com/octo/repo/pull/21\n"
    assert claims(tmp_path) == [] and opened(tmp_path) == ["opened-21.json"]
    bodies[1] = "Allowed paths: docs/**"  # the owner moves #1 off every path of #2
    if then == "linked":
        prs.append(open_pr(21, 1))
    state[0] = {"closed": "CLOSED", "merged": "MERGED"}.get(then, "OPEN")
    held = {"unlisted": "new PR #21", "linked": "open PR #21"}
    for dry in (True, False):  # a dry run refuses the same, and removes nothing
        code = launch(tmp_path, github, 2, dry=dry)
        out = capsys.readouterr().out
        if then in held:
            assert (code, out) == (1, "#2: failed: allowed path workers/** overlaps #1's workers/file.py "
                                      f"(#1 has {held[then]})\n")
        else:
            assert (code, out[:3]) == (0, "#2:") and "failed" not in out
        assert ("opened-21.json" in opened(tmp_path)) == (dry or then in held)
    asked = ["gh", "pr", "view", "21", "--repo", "octo/repo", "--json", "state"]
    assert (asked in calls) == (then != "linked")  # a listed PR needs no view


@DRY_AND_REAL
def test_a_launch_reads_its_issues_after_waiting_for_the_launch_lock(tmp_path, monkeypatch, capsys, dry):
    """The owner can add an open blocker while another launch of the repository holds the lock."""
    bodies = {1: TASK, 7: "x"}
    run, _ = fake(bodies=bodies)
    monkeypatch.setattr(subprocess, "run", run)  # the engine too
    folder = tmp_path / "repo-wt/logs/launches"
    folder.mkdir(parents=True)
    codes = []
    with (folder / "lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        waiting = Thread(target=lambda: codes.append(launch(tmp_path, run, 1, dry=dry)))
        waiting.start()
        err, deadline = "", time.monotonic() + 10
        while "waiting for another launch" not in err and time.monotonic() < deadline:
            time.sleep(0.01)
            err += capsys.readouterr().err
        bodies[1] = TASK.replace("none", "#7")
    waiting.join(timeout=15)
    assert codes == [1]
    assert capsys.readouterr().out == "#1: failed: blocked by #7, which is still open\n"


@DRY_AND_REAL
@pytest.mark.parametrize("link", ["logs/launches", "logs/launches/lock"])
def test_a_symlink_in_the_launch_folder_is_refused_and_nothing_outside_changes(tmp_path, capsys, dry, link):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "claim-unrelated.json").write_text("{}")
    (outside / "lock").write_text("")
    root = tmp_path / "repo-wt"
    (root / link).parent.mkdir(parents=True)
    (root / link).symlink_to(outside / Path(link).name if link.endswith("lock") else outside)
    run, calls = fake(bodies={1: TASK})
    assert launch(tmp_path, run, 1, dry=dry) == 1
    captured = capsys.readouterr()
    assert ("points outside the worker directories" in captured.err if link == "logs/launches" else
            captured.out.startswith("#1: failed: ") and "lock" in captured.out)
    assert sorted(path.name for path in outside.iterdir()) == ["claim-unrelated.json", "lock"]
    assert (outside / "lock").read_text() == "" and calls == []


def test_a_dry_run_creates_and_removes_no_files(tmp_path, capsys):
    """A preview can run where the worker directories cannot be written. It counts the claims of launches in
    progress, and leaves those of launches that ended without cleanup for a real launch to remove."""
    run, _ = fake(bodies={1: TASK, 8: "Allowed paths: workers/*.py", 9: "Allowed paths: workers/**"})
    assert launch(tmp_path, run, 1) == 0
    assert capsys.readouterr().out.startswith("#1: would run")
    assert not (tmp_path / "repo-wt").exists()
    claim = held_claim(tmp_path, {"8": "Allowed paths: workers/*.py"})
    folder = claim.parent
    left = folder / "claim-left.json"
    left.write_text(json.dumps({"pid": 4343, "issues": {"9": "Allowed paths: workers/**"}}))
    (folder / "lock").touch()
    files = sorted(folder.iterdir())
    with claim.open() as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        for path in [*files, folder]:
            path.chmod(0o555 if path.is_dir() else 0o444)
        try:
            assert launch(tmp_path, run, 1) == 1
        finally:
            folder.chmod(0o755)
    assert capsys.readouterr().out == ("#1: failed: allowed path workers/run_workers.py overlaps #8's workers/*.py "
                                       "(#8 has a launch in progress in process 4242)\n")
    assert sorted(folder.iterdir()) == files


# Run the launcher in a fresh interpreter, as the script workers/run_workers.py or as the module
# workers.run_workers with the kit root on the import path.
FRESH_LAUNCH = """
import json, runpy, subprocess, sys
from pathlib import Path

how, repo, folder = sys.argv[1], Path(sys.argv[2]), sys.argv[3]
if how == "script":
    sys.path.insert(0, folder)  # as `python workers/run_workers.py` does
    import new_hub as hub
else:
    import workers.new_hub as hub
hub.owned_repo = lambda target: ("octo/repo", repo)
bodies = {1: "Allowed paths: workers/**\\n\\n### Blocked by\\n\\n#7", 7: "x", 9: "Allowed paths: workers/x.py"}


def github(cmd, **kw):
    if cmd[0] == "ps":
        return subprocess.CompletedProcess(cmd, 0, "", "")
    if cmd[:3] == ["gh", "issue", "view"]:
        out = {"title": "t", "body": bodies[int(cmd[3])], "state": "OPEN"}
    elif cmd[:3] == ["gh", "issue", "list"]:
        out = [{"number": n, "body": body} for n, body in bodies.items()]
    else:
        assert cmd[:3] == ["gh", "pr", "list"], cmd
        out = [{"number": 15, "closingIssuesReferences": [
            {"number": 9, "url": "https://github.com/octo/repo/issues/9"}]}]
    return subprocess.CompletedProcess(cmd, 0, json.dumps(out), "")


subprocess.run = github
sys.argv = ["run_workers", "--repo", str(repo), "--engine", "codex", "--dry-run", "1"]
if how == "script":
    runpy.run_path(folder + "/run_workers.py", run_name="__main__")
elif how == "-m":
    runpy.run_module("workers.run_workers", run_name="__main__")
else:
    import workers.run_workers
    sys.exit(workers.run_workers.main())
"""


@pytest.mark.parametrize("how", ["script", "-m", "import"])
def test_launcher_checks_active_work_however_it_runs(tmp_path, how):
    folder = Path(run_workers.__file__).resolve().parent
    env = {**os.environ, "PYTHONPATH": "" if how == "script" else str(folder.parent)}
    done = subprocess.run([sys.executable, "-c", FRESH_LAUNCH, how, str(tmp_path / "repo"), str(folder)],
                          cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60)
    assert (done.returncode, done.stderr) == (1, "")
    assert done.stdout == ("#1: failed: blocked by #7, which is still open\n"
                           "#1: failed: allowed path workers/** overlaps #9's workers/x.py (#9 has open PR #15)\n")


def test_main_reports_a_failed_worker(tmp_path: Path, capsys):
    run, _ = fake()

    def broken(cmd, **kw):
        if cmd[0] == "gh":
            raise subprocess.CalledProcessError(1, cmd, stderr="gh: not found")
        return run(cmd, **kw)

    assert run_workers.main(["--repo", str(tmp_path / "repo"), "1"], run=broken) == 1
    assert "#1: failed" in capsys.readouterr().out


def test_base_branch_is_used_for_start_and_pr(tmp_path: Path, capsys):
    run, _ = fake()
    assert run_workers.main(["--repo", str(tmp_path / "repo"), "--dry-run", "--base", "1-skeleton", "2"], run=run) == 0
    assert "from 1-skeleton:" in capsys.readouterr().out


def test_duplicate_issue_refused_even_with_allow_overlap(tmp_path, capsys):
    run, calls = fake()
    args = ["--repo", str(tmp_path / "repo"), "--allow-overlap", "--dry-run", "1", "1"]
    assert run_workers.main(args, run=run) == 1
    assert "#1" in capsys.readouterr().out
    assert not calls


@pytest.mark.parametrize("declaration", [
    "Allowed paths:", "Allowed paths: /src/**", "Allowed paths: ../src/**",
    "### Allowed paths\n\n### Blocked by\n\nnone", "### Allowed paths\n\n_No response_",
])
def test_invalid_scope_refused_even_for_one_issue(tmp_path, capsys, declaration):
    run, calls = fake(bodies={1: declaration})
    assert run_workers.main(["--repo", str(tmp_path / "repo"), "--dry-run", "1"], run=run) == 1
    assert "Allowed paths:" in capsys.readouterr().out
    assert not any(c[0] == "codex" for c in calls)


@pytest.mark.parametrize(("paths", "unexpected"), [
    (["src/x.py", "src/a/b/new.py", "notes/with spaces"], None),
    (["src/file.md"], "src/file.md"),
    (["private/old.py", "src/new.py"], "private/old.py"),  # rename across the boundary
    (["notes/with spaces", "notes/with\nspaces"], "notes/with\nspaces"),
    (["[abc].txt"], "[abc].txt"),  # metacharacters in an actual filename are literal
    (["src"], "src"),  # src/** denotes files below src
])
def test_only_declared_changes_reach_commit(tmp_path, monkeypatch, capsys, paths, unexpected):
    body = ("### What we know\n\nAn old issue used this example.\nAllowed paths: private/**\n\n"
            "### Allowed paths\n\nsrc/**/*.py, `notes/with spaces`, a.txt\n\n### Blocked by\n\nnone")
    run, calls = fake(bodies={1: body})

    def stage(cmd, **kw):
        reply = run(cmd, **kw)
        if cmd[:2] == ["git", "diff"]:
            assert "-z" in cmd and "--no-renames" in cmd
            reply.stdout = os.fsencode("\0".join(paths) + "\0")
        return reply

    monkeypatch.setattr(subprocess, "run", stage)
    code = run_workers.main(["--repo", str(tmp_path / "repo"), "--allow-overlap", "1"])
    if unexpected:
        assert code == 1 and repr(unexpected) in capsys.readouterr().out
        assert not any(c[:2] in (["git", "commit"], ["git", "push"]) or c[:3] == ["gh", "pr", "create"]
               for c in calls)
    else:
        assert code == 0 and any(c[:3] == ["gh", "pr", "create"] for c in calls)


@pytest.mark.parametrize(("head", "branch"), [(SHA, "another-branch"), ("b" * 40, None)])
def test_worker_must_leave_original_branch_and_head(tmp_path, monkeypatch, capsys, head, branch):
    run, calls = fake()

    def moved(cmd, **kw):
        reply = run(cmd, **kw)
        if cmd[:3] == ["git", "rev-parse", "HEAD"]:
            reply.stdout = f"{head}\n{SHA}\n"
        elif cmd == ["git", "branch", "--show-current"] and branch:
            reply.stdout = branch
        return reply

    monkeypatch.setattr(subprocess, "run", moved)
    assert run_workers.main(["--repo", str(tmp_path / "repo"), "1"]) == 1
    assert "branch" in capsys.readouterr().out
    assert not any(c[:2] in (["git", "add"], ["git", "commit"], ["git", "push"]) or c[:3] == ["gh", "pr", "create"]
               for c in calls)


def test_lone_worker_rejects_real_staged_file(tmp_path, monkeypatch):
    run, calls = fake()
    git = subprocess.run
    unexpected = "src/line\rbreak.py"

    def local(cmd, **kw):
        if cmd[:3] == ["git", "worktree", "add"]:
            wt = Path(cmd[-2])
            git(["git", "init", "-q", str(wt)], check=True)
            (wt / "src").mkdir()
            (wt / unexpected).touch()
            (wt / "src/ok.py").touch()
        elif cmd[:2] in (["git", "add"], ["git", "diff"]):
            return git(cmd, capture_output=True, **kw)
        return run(cmd, **kw)

    monkeypatch.setattr(subprocess, "run", run)
    issue = {"state": "OPEN", "title": "Task", "body": "Allowed paths: src/ok.py"}
    with pytest.raises(ValueError) as exc:
        run_workers.work(1, tmp_path / "repo", False, False, local, start_point=SHA, engine="codex", issue=issue)
    assert repr(unexpected) in str(exc.value)
    assert not any(c[:2] in (["git", "commit"], ["git", "push"]) or c[:3] == ["gh", "pr", "create"]
               for c in calls)


def test_commit_hook_cannot_publish_an_extra_file(tmp_path, monkeypatch, capsys):
    run, calls = fake(bodies={1: "Allowed paths: workers/**"})

    def with_hook(cmd, **kw):
        reply = run(cmd, **kw)
        if cmd[:2] == ["git", "diff"] and "--cached" not in cmd:
            assert cmd[2:4] == [SHA, "1-replay-a-hand-pokerkit"]
            reply.stdout = b"workers/file.py\0private.txt\0"
        return reply

    monkeypatch.setattr(subprocess, "run", with_hook)
    assert run_workers.main(["--repo", str(tmp_path / "repo"), "1"]) == 1
    assert "private.txt" in capsys.readouterr().out
    assert not any(c[:2] == ["git", "push"] or c[:3] == ["gh", "pr", "create"] for c in calls)


def test_launcher_refuses_foreign_checkout(runner_hubs, capsys):
    owner, _ = runner_hubs
    run, calls = fake()
    assert run_workers.main(["--repo", str(owner / "agent-kit"), "--dry-run", "7"], run=run) == 1
    assert str(owner) in capsys.readouterr().err and not calls


def test_launcher_refuses_foreign_push_destination(runner_hubs, capsys):
    owner, project = runner_hubs
    repo = project / "project"
    subprocess.run(["git", "remote", "set-url", "--push", "origin", "git@github.com:team/agent-kit.git"],
                   cwd=repo, check=True)
    run, calls = fake()
    assert run_workers.main(["--repo", str(repo), "--dry-run", "1"], run=run) == 1
    assert str(owner) in capsys.readouterr().err and not calls


def test_runner_uses_shared_kits_registry(runner_hubs, capsys):
    owner, hub = runner_hubs
    fake_kit = hub / "local/kit"
    fake_kit.parent.mkdir()
    write_inventory(hub, fake_kit, "octo/project")
    (fake_kit.parent / "hubs.toml").write_text("hubs = " + json.dumps([str(hub)]))
    run, calls = fake()
    assert run_workers.main(["--repo", str(hub / "project"), "--dry-run", "1"], run=run) == 1
    assert not calls and str(owner / "agent-kit") in capsys.readouterr().err


# --- Claude Code engine ----------------------------------------------------------

CLAUDE_INIT = {"type": "system", "subtype": "init", "session_id": "s1", "model": "claude-opus-5-5"}


def said(text: str) -> dict:
    """An assistant message, as `claude -p --output-format stream-json --verbose` prints it."""
    return {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": text}]},
            "parent_tool_use_id": None, "session_id": "s1"}


def model_usage(read: int, written: int, created: int, fresh: int) -> dict:
    return {"inputTokens": fresh, "outputTokens": written, "cacheReadInputTokens": read,
            "cacheCreationInputTokens": created}


CLAUDE_RESULT = {
    "type": "result", "subtype": "success", "is_error": False, "result": "Changed workers/file.py.",
    "duration_ms": 900, "num_turns": 42, "total_cost_usd": 3.456, "subagent_stats": {"spawned": 3},
    "modelUsage": {"claude-opus-5-5": model_usage(300_000, 2_000, 50_000, 1_000),
                   "claude-haiku-5-5": model_usage(0, 20, 0, 10)},
    "result_index": 0,
}
ONE_RESULT = [CLAUDE_INIT, said("Changed workers/file.py."), CLAUDE_RESULT]

# The last result of the #54 pilot (PR #65), as agent-kit-wt/logs/54.json recorded it. Only its session, uuid and
# credential fields are left out, and the name of the other hub that it mentions is replaced.
PILOT_RECORDED = json.loads(r"""{"duration_api_ms": 700765, "stop_reason": "end_turn", "total_cost_usd": 3.352826000000001,
"usage": {"input_tokens": 4, "cache_creation_input_tokens": 2599, "cache_read_input_tokens": 132864,
"output_tokens": 618, "output_tokens_details": {"thinking_tokens": 163},
"server_tool_use": {"web_search_requests": 0, "web_fetch_requests": 0}, "service_tier": "standard",
"cache_creation": {"ephemeral_1h_input_tokens": 2599, "ephemeral_5m_input_tokens": 0}, "inference_geo": "global",
"iterations": [{"input_tokens": 4, "output_tokens": 618, "cache_read_input_tokens": 132864,
"cache_creation_input_tokens": 2599, "cache_creation": {"ephemeral_5m_input_tokens": 0,
"ephemeral_1h_input_tokens": 2599}, "type": "message"}], "speed": "standard", "fallback_credit": null},
"modelUsage": {"claude-opus-5-5": {"inputTokens": 88, "outputTokens": 75585, "cacheReadInputTokens": 3247900,
"cacheCreationInputTokens": 165070, "webSearchRequests": 0, "costUSD": 3.352826000000001, "contextWindow": 1000000,
"maxOutputTokens": 128000, "thinkingTokens": 53353, "cacheCreationEphemeral5mInputTokens": 43122,
"cacheCreationEphemeral1hInputTokens": 121948, "canonicalModel": "claude-opus-5-5", "provider": "firstParty",
"costBasis": "list"}}, "permission_denials": [], "terminal_reason": "completed", "fast_mode_state": "off",
"fast_mode_disabled_reason": "sdk_opt_in_required", "subagent_stats": {"spawned": 1,
"requested": {"background": 0, "foreground": 0, "unset": 1}, "started_in_background": 1, "max_depth": 1,
"spawned_by_subagents": 0, "completed": 1, "failed": 0, "killed": {"parent": 0, "user": 0, "system": 0},
"refused": {"depth_limit": 0, "concurrency_limit": 0, "budget": 0}, "by_type": {"pstack:poteto-agent": 1}},
"safety_stops": 0, "is_error": false, "num_turns": 1, "subtype": "success", "api_error_status": null,
"ttft_ms": 2349, "type": "result", "duration_ms": 6099, "ttft_stream_ms": 909, "time_to_request_ms": 33,
"first_content_frame_ms": 909, "queued_turn_count": 0, "result_index": 2}""") | {"result": """\
This was the fallback reminder I'd scheduled, and everything it asks for was already done in my last reply. \
Nothing changed after that.

- **Subagent.** It finished, and I reviewed its diff to `workers/autopilot.py` (one new `review_diff` function \
and two limits). I also fixed a stray blank line in the test file, which my own earlier edit had left.
- **Tests.** The full suite passes (480 tests), and both CI checks (`stack_check` and `rules_check`) pass. \
The new test failed on main's code and passes with the fix.
- **Edge cases.** Deleted files, deleted and modified binaries, a file replaced by a symlink, and a non-ASCII \
filename each got the right note on a real repo.
- **Prompt size.** For the test's large-file PR, Claude's stdin went from 4,584,242 bytes before the fix to \
1,471 bytes after (measured on the same scenario).

One thing still needs you. A real Claude verdict on a 4 MB PR (done check 2) needs the worker home's own Claude \
login, which this task didn't have. Once this lands, remove `autopilot-invalid-review-1`, \
`autopilot-invalid-review-2` and `needs-owner` from PR #48 in `other-hub`. Then rerun autopilot with \
`--reviewer claude`.

Nothing is committed or pushed."""}
# That pilot ended three times. The worker replied with its report while its background subagent still ran, replied
# again when that subagent finished, and last answered its own fallback reminder: the recorded result above.
# `--output-format json` printed only that last result, so the first two are rebuilt from what it says.
# Each result's num_turns counts its own part. modelUsage, total_cost_usd and subagent_stats cover the session.
PILOT_REPORT = """Added `review_diff` to `workers/autopilot.py`, so a review prompt carries a bounded diff.

- **Tests.** Wrote the large-PR test first. It failed on main and passes now. The full suite passes.
- **Subagent.** A background subagent is checking deleted, binary and symlinked files. I'll review its diff.

Nothing is committed or pushed."""
PILOT_SUBAGENT_REPLY = "The subagent finished. I reviewed its diff and fixed a stray blank line in the test file."
PILOT_REMINDER_REPLY = PILOT_RECORDED["result"]
PILOT_RUN = [
    CLAUDE_INIT, said(PILOT_REPORT),
    CLAUDE_RESULT | {"result": PILOT_REPORT, "num_turns": 31, "result_index": 0, "total_cost_usd": 2.9,
                     "subagent_stats": {"spawned": 1, "started_in_background": 1, "completed": 0},
                     "modelUsage": {"claude-opus-5-5": model_usage(2_900_000, 69_000, 150_000, 80)}},
    said(PILOT_SUBAGENT_REPLY),
    CLAUDE_RESULT | {"result": PILOT_SUBAGENT_REPLY, "num_turns": 2, "result_index": 1, "total_cost_usd": 3.2,
                     "subagent_stats": {"spawned": 1, "started_in_background": 1, "completed": 1},
                     "modelUsage": {"claude-opus-5-5": model_usage(3_100_000, 74_000, 162_000, 84)}},
    said(PILOT_REMINDER_REPLY),
    PILOT_RECORDED,
]


def stream(events) -> str:
    """stream-json output: one JSON object per line. Claude Code writes characters such as U+2028 unescaped."""
    return "".join(json.dumps(event, ensure_ascii=False) + "\n" for event in events)


def claude_worker(run, events=ONE_RESULT, returncode=0):
    """Make `claude -p` print its stream-json events on stdout, as Claude Code does."""
    def subprocess_run(cmd, **kw):
        done = run(cmd, **kw)
        if cmd[:2] == ["claude", "-p"]:
            kw["stdout"].write(stream(events))
            done.returncode = returncode
        return done
    return subprocess_run


def test_build_row_picks_claude_and_the_flag_picks_codex(tmp_path, capsys, ready_claude_home):
    run, _ = fake()
    args = ["--repo", str(tmp_path / "repo"), "--dry-run", "1"]
    assert run_workers.main(args, run=run) == 0
    line = capsys.readouterr().out
    assert ": claude -p " in line and "--model opus --effort xhigh" in line
    assert run_workers.main([*args, "--engine", "codex"], run=run) == 0
    line = capsys.readouterr().out
    assert ": codex exec " in line and 'service_tier="default"' in line


def test_claude_worker_runs_headless_in_worktree_without_github_or_hub_guides(tmp_path, monkeypatch, ready_claude_home):
    owner = {"CLAUDE_CONFIG_DIR": str(tmp_path / "owner-claude"), "GH_CONFIG_DIR": str(tmp_path / "owner"),
             "GH_TOKEN": "test-gh", "GITHUB_TOKEN": "test-github", **AUTH_OVERRIDES}
    for key, value in owner.items():
        monkeypatch.setenv(key, value)
    # Setup ran in this environment, so the home also denies reads of the launcher's gh folder.
    stack = setup_codex_home.load_stack()
    (ready_claude_home / "settings.json").write_text(json.dumps(setup_claude_home.policy(stack)))
    run, calls = fake()
    runs = []

    def checked(cmd, **kw):
        if cmd[:2] == ["claude", "-p"]:
            env = kw["env"]
            assert Path(env["CLAUDE_CONFIG_DIR"]) == ready_claude_home
            assert Path(env["GH_CONFIG_DIR"]) != Path(owner["GH_CONFIG_DIR"])
            assert list(Path(env["GH_CONFIG_DIR"]).iterdir()) == []
            assert not {"GH_TOKEN", "GITHUB_TOKEN", *AUTH_OVERRIDES} & env.keys()
            assert env["CLAUDE_CODE_ADDITIONAL_DIRECTORIES_CLAUDE_MD"] == "1"
            assert env["CMUX_CLAUDE_HOOKS_DISABLED"] == "1"
            assert held_slots(ready_claude_home) == 1
            runs.append(kw)
        return run(cmd, **kw)

    clock = iter([100.0, 850.0])  # the run's start and end on the launcher's clock
    monkeypatch.setattr(run_workers, "monotonic", lambda: next(clock))
    monkeypatch.setattr(subprocess, "run", claude_worker(checked))
    assert run_workers.main(["--repo", str(tmp_path / "repo"), "--pstack", "1", "1"]) == 0

    wt = tmp_path / "repo-wt/1-replay-a-hand-pokerkit"
    cmd = next(c for c in calls if c[:2] == ["claude", "-p"])
    assert runs[0]["cwd"] == wt
    assert runs[0]["input"].startswith("/pstack:poteto-mode\n\nRead any documents") and "Issue #1:" in runs[0]["input"]
    assert {"--strict-mcp-config", "--no-session-persistence"} <= set(cmd)
    assert cmd[cmd.index("--setting-sources") + 1] == "user"  # no project or local settings from the checkout
    # Only the worktree is an added directory, so instruction files load from it alone.
    # The shared uv cache is a sandbox write grant, so one build cannot plant a guide for the next.
    assert [cmd[i + 1] for i, arg in enumerate(cmd) if arg == "--add-dir"] == [str(wt)]
    flags = json.loads(cmd[cmd.index("--settings") + 1])
    assert flags["sandbox"] == {"filesystem": {"allowWrite": ["/tmp/uv-cache"]}}
    assert cmd[cmd.index("--name") + 1] == str(wt)
    # stream-json prints every result of the run. json would print only the last.
    assert cmd[cmd.index("--output-format") + 1] == "stream-json" and "--verbose" in cmd
    assert (cmd[cmd.index("--model") + 1], cmd[cmd.index("--effort") + 1]) == ("opus", "xhigh")
    excluded = flags["claudeMdExcludes"]
    for guide in ("CLAUDE.md", "AGENTS.md", ".claude/rules/coordinator.md", "repo-wt/CLAUDE.md"):
        assert any(fnmatchcase(str(tmp_path / guide), pattern) for pattern in excluded), guide
    assert not any(fnmatchcase(str(wt / "CLAUDE.md"), pattern) for pattern in excluded)

    assert (tmp_path / "repo-wt/logs/1.jsonl").read_text() == stream(ONE_RESULT)
    assert (tmp_path / "repo-wt/logs/1.result.md").read_text() == "Changed workers/file.py."
    create = next(c for c in calls if c[:3] == ["gh", "pr", "create"])
    # One argument can hold only 128 KiB on Linux, and a body at GitHub's limit can be 256 KiB of UTF-8.
    assert create[create.index("--body-file") + 1] == "-" and "--body" not in create
    body = body_of(run)
    assert "Worker: claude -p, pstack poteto-mode." in body and body.endswith("Changed workers/file.py.")
    assert [line for line in body.splitlines() if line.startswith("Worker usage:")] == [
        "Worker usage: 12.5 min, 42 turns, 351,010 input tokens (300,000 cache reads), 2,020 output tokens, "
        "$3.46 estimated cost, 3 subagents."]
    assert held_slots(ready_claude_home) == 0


def test_claude_workers_over_the_cap_wait_for_a_slot(tmp_path, monkeypatch, capsys, ready_claude_home):
    stack = setup_codex_home.STACK_PATH
    stack.write_text(stack.read_text().replace("claude_max_workers = 2", "claude_max_workers = 1"))
    run, calls = fake(bodies={1: "Allowed paths: workers/**", 2: "Allowed paths: hooks/**"})
    both_workers, lock, running, peak = Barrier(2), Lock(), [0], [0]

    def busy(cmd, **kw):
        if cmd == ["uv", "cache", "dir"]:
            both_workers.wait(timeout=5)
        elif cmd[:2] == ["claude", "-p"]:
            with lock:
                running[0] += 1
                peak[0] = max(peak[0], running[0])
            time.sleep(0.2)
            with lock:
                running[0] -= 1
        return run(cmd, **kw)

    monkeypatch.setattr(subprocess, "run", claude_worker(busy))
    assert run_workers.main(["--repo", str(tmp_path / "repo"), "1", "2"]) == 0
    assert peak == [1] and sum(c[:3] == ["gh", "pr", "create"] for c in calls) == 2
    assert "waiting for a free Claude worker slot" in capsys.readouterr().err


def hold_every_slot(home):
    folder = home / "slots"
    folder.mkdir(exist_ok=True)
    fds = [os.open(folder / f"{index}.lock", os.O_RDWR | os.O_CREAT) for index in range(2)]
    for fd in fds:
        fcntl.flock(fd, fcntl.LOCK_EX)
    return fds


def test_claude_launch_takes_a_slot_before_it_creates_the_worktree(tmp_path, monkeypatch, capsys, ready_claude_home):
    held = hold_every_slot(ready_claude_home)

    def run_ends(seconds):
        raise TimeoutError("the run ended while this launch waited")
    monkeypatch.setattr(setup_claude_home, "sleep", run_ends)
    run, calls = fake()
    monkeypatch.setattr(subprocess, "run", claude_worker(run))
    try:
        assert run_workers.main(["--repo", str(tmp_path / "repo"), "1"]) == 1
    finally:
        for fd in held:
            os.close(fd)
    assert "#1: failed" in capsys.readouterr().out
    assert not any(c[:3] == ["git", "worktree", "add"] or c[:2] == ["claude", "-p"] for c in calls)


def test_claude_launch_checks_the_home_again_after_waiting_for_a_slot(tmp_path, monkeypatch, capsys, ready_claude_home):
    held = hold_every_slot(ready_claude_home)

    def other_run_ends(seconds):
        break_claude_home(ready_claude_home, "settings.json", monkeypatch)
        while held:
            os.close(held.pop())
    monkeypatch.setattr(setup_claude_home, "sleep", other_run_ends)
    run, calls = fake()
    monkeypatch.setattr(subprocess, "run", claude_worker(run))
    assert run_workers.main(["--repo", str(tmp_path / "repo"), "1"]) == 1
    assert "Worker Claude home is not ready" in capsys.readouterr().out
    assert not any(c[:3] == ["git", "worktree", "add"] or c[:2] == ["claude", "-p"] for c in calls)


@pytest.mark.parametrize("change", ["state", "body"])
def test_queued_claude_launch_stops_when_its_issue_changes_during_the_wait(tmp_path, monkeypatch, capsys,
                                                                           ready_claude_home, change):
    """The owner can close an issue or narrow its scope while every run slot is busy."""
    held = hold_every_slot(ready_claude_home)
    issue = {"title": "Replay a hand: PokerKit!", "body": "Allowed paths: workers/**", "state": "OPEN"}

    def owner_acts_while_the_launch_waits(seconds):
        if change == "state":
            issue["state"] = "CLOSED"
        else:
            issue["body"] = "Allowed paths: workers/one.py"
        while held:
            os.close(held.pop())
    monkeypatch.setattr(setup_claude_home, "sleep", owner_acts_while_the_launch_waits)
    run, calls = fake()

    def github(cmd, **kw):
        if cmd[:3] == ["gh", "issue", "view"]:
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, json.dumps(issue), "")
        return run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", claude_worker(github))
    assert run_workers.main(["--repo", str(tmp_path / "repo"), "1"]) == 1
    out = capsys.readouterr().out
    assert (f"#1: failed: issue #1's {change} changed while this launch fetched origin/main and waited for a run "
            "slot") in out
    assert "It created no worktree" in out
    assert sum(c[:3] == ["gh", "issue", "view"] for c in calls) == 2
    assert not any(c[:3] == ["git", "worktree", "add"] or c[:2] == ["claude", "-p"] for c in calls)
    assert not (tmp_path / "repo-wt/1-replay-a-hand-pokerkit").exists() and held_slots(ready_claude_home) == 0


@pytest.mark.parametrize("change", ["running worker", "open PR", "reopened blocker"])
def test_queued_claude_launch_checks_active_work_and_blockers_again_after_the_wait(
        tmp_path, monkeypatch, capsys, ready_claude_home, change):
    """While every run slot is busy, a Codex worker can start on the same paths, a closing PR can open, or a
    blocker can reopen."""
    worker = running_worker(tmp_path, 9, "codex")
    held = hold_every_slot(ready_claude_home)
    processes, prs, closed = [""], [], {7}

    def others_act_while_the_launch_waits(seconds):
        if change == "running worker":
            processes[0] = worker
        elif change == "open PR":
            prs.append(open_pr(15, 9))
        else:
            closed.clear()
        while held:
            os.close(held.pop())
    monkeypatch.setattr(setup_claude_home, "sleep", others_act_while_the_launch_waits)
    run, calls = fake(bodies={1: TASK.replace("none", "#7"), 7: "x", 9: "Allowed paths: workers/**"},
                      closed=closed, prs=prs)

    def ps(cmd, **kw):
        if cmd[0] == "ps":
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, processes[0], "")
        return run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", claude_worker(ps))
    assert run_workers.main(["--repo", str(tmp_path / "repo"), "1"]) == 1
    overlap = "allowed path workers/run_workers.py overlaps #9's workers/**"
    reason = {"running worker": f"{overlap} (#9 has a running worker)", "open PR": f"{overlap} (#9 has open PR #15)",
              "reopened blocker": "blocked by #7, which is still open"}[change]
    assert capsys.readouterr().out == ("#1: failed: active work or blockers changed while this launch fetched "
                                       f"origin/main and waited for a run slot: {reason}. It created no worktree\n")
    assert not any(c[:3] == ["git", "worktree", "add"] or c[:2] == ["claude", "-p"] for c in calls)
    assert held_slots(ready_claude_home) == 0 and claims(tmp_path) == []


def test_a_claude_launch_reads_its_issue_under_the_launch_lock_before_and_after_the_wait(tmp_path, monkeypatch,
                                                                                         ready_claude_home):
    """Another launch can hold the lock while the owner edits the issue, so each read waits for it."""
    run, calls = fake(bodies={1: "Allowed paths: workers/**"})
    locked = []

    def github(cmd, **kw):
        if cmd[:3] == ["gh", "issue", "view"]:
            with (tmp_path / "repo-wt/logs/launches/lock").open() as other:
                try:
                    fcntl.flock(other, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError:
                    locked.append(True)
                else:
                    locked.append(False)
        return run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", claude_worker(github))
    assert run_workers.main(["--repo", str(tmp_path / "repo"), "1"]) == 0
    assert locked == [True, True] and sum(c[:2] == ["claude", "-p"] for c in calls) == 1


def test_git_settings_in_the_launcher_environment_never_reach_a_claude_worker(tmp_path, monkeypatch,
                                                                              ready_claude_home):
    """Git reads settings from GIT_CONFIG_COUNT, GIT_CONFIG_KEY_<n> and GIT_CONFIG_VALUE_<n>, and from
    GIT_CONFIG_PARAMETERS. An http.extraHeader there would give the worker the launcher's GitHub login."""
    synthetic_git_only(tmp_path / "launcher home", monkeypatch)
    policy = setup_claude_home.policy(setup_codex_home.load_stack())
    (ready_claude_home / "settings.json").write_text(json.dumps(policy))  # setup ran in this environment
    assert extra_headers(os.environ, tmp_path) == []
    for key, value in CREDENTIAL_VARS.items():
        monkeypatch.setenv(key, value)
    assert len(extra_headers(os.environ, tmp_path)) == 2
    run, calls = fake()
    workers = []

    def checked(cmd, **kw):
        if cmd[:2] == ["claude", "-p"]:
            workers.append(kw["env"])
        return run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", claude_worker(checked))
    assert run_workers.main(["--repo", str(tmp_path / "repo"), "1"]) == 0
    [env] = workers
    assert extra_headers(env, tmp_path) == []
    assert not CREDENTIAL_VARS.keys() & env.keys() and not any(key.startswith("GIT_") for key in env)


@pytest.mark.parametrize("where", ["worktree", "checkout"])
def test_claude_launch_removes_a_worktree_whose_git_settings_name_an_undenied_store(tmp_path, monkeypatch, capsys,
                                                                                     ready_claude_home, where):
    """The repository's settings, or a file that a conditional include adds for the worktree or for the checkout's
    branch, can name a store that git's settings outside any repository do not name, so the home does not deny it.
    The launcher fetches in the checkout and pushes from the worktree."""
    wt = tmp_path / "repo-wt/1-replay-a-hand-pokerkit"
    repo = (tmp_path / "repo").resolve()
    named = {"worktree": wt, "checkout": repo}[where]
    store = tmp_path / "product credentials"
    checked = undenied_store_outside_the_root(ready_claude_home, monkeypatch, store, where={named})
    run, calls = fake()
    monkeypatch.setattr(subprocess, "run", claude_worker(run))
    assert run_workers.main(["--repo", str(tmp_path / "repo"), "1"]) == 1
    out = capsys.readouterr().out
    assert f"#1: failed: git in {named} names credential stores that the worker Claude home does not deny: " in out
    assert f"['{store}']" in out and "workers/setup_claude_home.py" in out
    assert checked == {"worktree": [wt], "checkout": [wt, repo]}[where]
    added = calls.index(["git", "worktree", "add", "-q", "-b", "1-replay-a-hand-pokerkit", str(wt), SHA])
    assert calls[added + 1:] == [["git", "worktree", "remove", "--force", str(wt)],
                                 ["git", "branch", "-D", "1-replay-a-hand-pokerkit"]]
    assert held_slots(ready_claude_home) == 0


def test_a_claude_launch_frees_its_slot_before_it_removes_its_temp_folder(tmp_path, monkeypatch, ready_claude_home):
    """Other hubs share the run slots, so they need not wait while a large temp folder goes."""
    seen = watch_temp_folders(ready_claude_home, monkeypatch)
    run, _ = fake()
    monkeypatch.setattr(subprocess, "run", claude_worker(run))
    assert run_workers.main(["--repo", str(tmp_path / "repo"), "1"]) == 0
    assert seen == [0]


def test_each_claude_run_has_its_own_temp_folder_until_it_ends(tmp_path, monkeypatch, ready_claude_home):
    """By default every Claude run of the user shares /tmp/claude-<uid>, and its sandboxed commands can write there.
    Claude Code gives them that folder too when the path of the run's claude-<uid> folder is too long for Unix
    sockets, so the run's folder has a short name."""
    run, calls = fake(bodies={1: "Allowed paths: workers/**", 2: "Allowed paths: hooks/**"})
    folders = {}

    def checked(cmd, **kw):
        if cmd[:2] == ["claude", "-p"]:
            env = kw["env"]
            folder = Path(env["CLAUDE_CODE_TMPDIR"])
            assert env["TMPDIR"] == str(folder) and folder.parent == Path(run_workers.RUN_TMP_ROOT).resolve()
            assert folder.is_dir() and stat.S_IMODE(folder.stat().st_mode) == 0o700
            assert re.fullmatch(r"ak-\w{8}", folder.name)
            assert env["CLAUDE_TMPDIR"] == str(folder / f"claude-{os.getuid()}")  # the sandboxed commands' TMPDIR
            folders[kw["cwd"].name] = folder
        return run(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", claude_worker(checked))
    assert run_workers.main(["--repo", str(tmp_path / "repo"), "1", "2"]) == 0
    assert len(set(folders.values())) == 2 and not any(folder.exists() for folder in folders.values())


def test_a_claude_run_gets_the_descriptor_that_keeps_its_temp_folder(tmp_path, monkeypatch, ready_claude_home):
    """The run gets it with the slot's descriptor, so its folder stays while it runs, even after the launcher ends."""
    scratch, kept, passed = run_workers.ENGINES["claude"].scratch, [], []
    run, _ = fake()

    @contextmanager
    def recorded():
        with scratch() as (fds, variables):
            kept.append(fds)
            yield fds, variables

    def checked(cmd, **kw):
        if cmd[:2] == ["claude", "-p"]:
            passed.append(kw["pass_fds"])
        return run(cmd, **kw)
    monkeypatch.setitem(run_workers.ENGINES, "claude", dataclasses.replace(run_workers.ENGINES["claude"],
                                                                           scratch=recorded))
    monkeypatch.setattr(subprocess, "run", claude_worker(checked))
    assert run_workers.main(["--repo", str(tmp_path / "repo"), "1"]) == 0
    [folder_fds], [run_fds] = kept, passed
    assert len(folder_fds) == 1 and len(run_fds) == 2 and set(folder_fds) < set(run_fds)


# A launcher that starts a Claude run with the run's own temp folder, as work() does, and waits until it is killed.
# The run, a stand-in for claude -p, prints the folder and its process ID and sleeps until the test ends it.
LAUNCHER_OF_A_CLAUDE_RUN = '''import subprocess, sys, time
sys.path.insert(0, sys.argv[1])
import run_workers
run_workers.RUN_TMP_ROOT = sys.argv[2]
with run_workers.ENGINES["claude"].scratch() as (fds, env):
    claude = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], stdin=subprocess.DEVNULL,
                              pass_fds=fds)
    print(env["CLAUDE_CODE_TMPDIR"], claude.pid, flush=True)
    time.sleep(60)
'''


def test_a_claude_runs_temp_folder_stays_until_the_run_ends_when_only_its_launcher_is_killed(tmp_path):
    """At its deadline autopilot kills a job's whole process group, Claude run and all. A launcher can also end
    alone while its Claude run goes on, and the run still needs its folder. The folder's path may hold spaces."""
    root = tmp_path / "runs with spaces"
    root.mkdir()
    launcher = subprocess.Popen([sys.executable, "-c", LAUNCHER_OF_A_CLAUDE_RUN, str(Path(__file__).parent),
                                 str(root)], stdout=subprocess.PIPE, text=True, start_new_session=True)
    claude = None
    try:
        with launcher.stdout:
            folder, claude = launcher.stdout.readline().rsplit(maxsplit=1)
        folder, claude = Path(folder), int(claude)
        launcher.kill()
        launcher.wait()
        time.sleep(0.5)  # a helper that held the folder for the launcher alone removes it within milliseconds
        assert folder.is_dir()
        os.kill(claude, signal.SIGKILL)
        give_up = time.monotonic() + 10
        while folder.exists() and time.monotonic() < give_up:
            time.sleep(0.05)
        assert not folder.exists()
    finally:
        launcher.kill()
        launcher.wait()
        if claude is not None:
            with suppress(ProcessLookupError):
                os.kill(claude, signal.SIGKILL)


@pytest.mark.parametrize("fault", ["login", "pstack", "settings.json"])
def test_launcher_refuses_unready_claude_home(tmp_path, monkeypatch, capsys, ready_claude_home, fault):
    break_claude_home(ready_claude_home, fault, monkeypatch)
    run, calls = fake()
    monkeypatch.setattr(subprocess, "run", run)
    assert run_workers.main(["--repo", str(tmp_path / "repo"), "1"]) == 1
    output = capsys.readouterr()
    message = output.out + output.err
    assert "workers/setup_claude_home.py" in message
    assert f"CLAUDE_CONFIG_DIR='{ready_claude_home}' claude auth login" in message
    assert not calls


def test_codex_option_keeps_the_worker_codex_home_check(tmp_path, monkeypatch, capsys, ready_claude_home):
    (ready_claude_home.parent / "worker home/auth.json").unlink()
    run, calls = fake()
    monkeypatch.setattr(subprocess, "run", run)
    assert run_workers.main(["--repo", str(tmp_path / "repo"), "--engine", "codex", "1"]) == 1
    output = capsys.readouterr()
    assert "workers/setup_codex_home.py" in output.err and "codex login" in output.err
    assert not calls


FAILED_RESULT = CLAUDE_RESULT | {"is_error": True, "subtype": "error_max_turns"}
# The result that Claude Code 2.1.349 printed in stream-json without a login, less its session and uuid.
# Its subtype says success, so only is_error shows the failure.
NOT_LOGGED_IN = json.loads("""{"duration_api_ms": 0, "stop_reason": "stop_sequence", "total_cost_usd": 0,
"usage": {"output_tokens_details": {"thinking_tokens": 0}, "input_tokens": 0, "cache_creation_input_tokens": 0,
"cache_read_input_tokens": 0, "output_tokens": 0, "server_tool_use": {"web_search_requests": 0,
"web_fetch_requests": 0}, "service_tier": "standard", "cache_creation": {"ephemeral_1h_input_tokens": 0,
"ephemeral_5m_input_tokens": 0}, "inference_geo": "", "iterations": [], "speed": "standard", "fallback_credit": null},
"modelUsage": {}, "permission_denials": [], "terminal_reason": "api_error", "fast_mode_state": "off",
"fast_mode_disabled_reason": "sdk_opt_in_required", "subagent_stats": {"spawned": 0, "requested": {"background": 0,
"foreground": 0, "unset": 0}, "started_in_background": 0, "max_depth": 0, "spawned_by_subagents": 0, "completed": 0,
"failed": 0, "killed": {"parent": 0, "user": 0, "system": 0}, "refused": {"depth_limit": 0, "concurrency_limit": 0,
"budget": 0}, "by_type": {}}, "safety_stops": 0, "is_error": true, "num_turns": 1, "subtype": "success",
"api_error_status": null, "api_error": "no_credential", "result": "Not logged in · Please run /login",
"type": "result", "duration_ms": 20, "queued_turn_count": 0, "result_index": 0, "model_usage_since_last_result": {},
"written_at": "2026-12-17T05:00:10.991Z"}""")


@pytest.mark.parametrize(("returncode", "events"), [
    (1, ONE_RESULT),
    (0, [CLAUDE_INIT, FAILED_RESULT]),
    (0, [CLAUDE_INIT, said(NOT_LOGGED_IN["result"]), NOT_LOGGED_IN]),
    (0, [*PILOT_RUN[:3], FAILED_RESULT | {"result_index": 1}, *PILOT_RUN[-2:]]),  # a later result succeeds
    (0, [CLAUDE_INIT, said("Changed workers/file.py.")]),  # the output ends before any result
], ids=["exit-1", "error-result", "recorded-not-logged-in", "error-in-the-middle", "no-result"])
def test_failed_claude_run_publishes_nothing(tmp_path, monkeypatch, capsys, ready_claude_home, returncode, events):
    run, calls = fake()
    monkeypatch.setattr(subprocess, "run", claude_worker(run, events, returncode))
    assert run_workers.main(["--repo", str(tmp_path / "repo"), "1"]) == 1
    assert "#1:" in capsys.readouterr().out
    assert not any(c[:2] in (["git", "add"], ["git", "commit"], ["git", "push"]) or c[:3] == ["gh", "pr", "create"]
               for c in calls)
    assert not (tmp_path / "repo-wt/logs/1.result.md").exists()


PILOT_PR_REPORT = f"""## Worker report

### Result 1 of 3

{PILOT_REPORT}

### Result 2 of 3

{PILOT_SUBAGENT_REPLY}

### Result 3 of 3

{PILOT_REMINDER_REPLY}"""


def test_run_with_several_results_keeps_every_report_and_whole_run_usage(tmp_path, monkeypatch, ready_claude_home):
    run, calls = fake()
    clock = iter([0.0, 1770.0])  # the pilot's 29.5 minutes
    monkeypatch.setattr(run_workers, "monotonic", lambda: next(clock))
    monkeypatch.setattr(subprocess, "run", claude_worker(run, PILOT_RUN))
    assert run_workers.main(["--repo", str(tmp_path / "repo"), "--pstack", "1", "1"]) == 0

    logs = tmp_path / "repo-wt/logs"
    assert (logs / "1.jsonl").read_text() == stream(PILOT_RUN)
    assert (logs / "1.result.md").read_text() == PILOT_PR_REPORT.removeprefix("## Worker report\n\n")
    # Turns add up over the results. Tokens, cost and subagents come from the last result, which covers the session.
    assert body_of(run) == f"""Closes #1.

Worker: claude -p, pstack poteto-mode.

Worker usage: 29.5 min, 34 turns in 3 results, 3,413,058 input tokens (3,247,900 cache reads), \
75,585 output tokens, $3.35 estimated cost, 1 subagents.

{PILOT_PR_REPORT}"""


# U+0085, U+2028 and U+2029 are legal unescaped in a JSON string, and str.splitlines() splits at each of them.
SEPARATORS = "\x85\u2028\u2029"
SEPARATED_RUN = [
    CLAUDE_INIT, said(f"Reading a file{SEPARATORS}with separators."),
    {"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "t1", "content": f"line one{SEPARATORS}line two"}]}},
    CLAUDE_RESULT | {"result": f"Changed workers/file.py.{SEPARATORS}Done."},
]


def test_unicode_line_separators_in_the_stream_do_not_stop_a_run(tmp_path, monkeypatch, ready_claude_home):
    assert SEPARATORS in stream(SEPARATED_RUN)  # written raw, as Claude Code writes them
    run, calls = fake()
    monkeypatch.setattr(subprocess, "run", claude_worker(run, SEPARATED_RUN))
    assert run_workers.main(["--repo", str(tmp_path / "repo"), "1"]) == 0
    assert (tmp_path / "repo-wt/logs/1.result.md").read_text() == f"Changed workers/file.py.{SEPARATORS}Done."
    assert body_of(run).endswith(f"Changed workers/file.py.{SEPARATORS}Done.")


def long_run(lines: int, size: int) -> list[dict]:
    """A run whose tool outputs are each `size` characters, with an emoji that widens Python strings."""
    output = {"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "t1", "content": "🙂" + "x" * (size - 1)}]}}
    return [CLAUDE_INIT, *[output] * lines, CLAUDE_RESULT]


def peak_bytes(parse) -> int:
    """The most memory that parse() adds at once. Leaves tracing on if python -X tracemalloc started it."""
    tracing = tracemalloc.is_tracing()
    if not tracing:
        tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        before = tracemalloc.get_traced_memory()[0]
        parse()
        return tracemalloc.get_traced_memory()[1] - before
    finally:
        if not tracing:
            tracemalloc.stop()


def test_peak_bytes_counts_only_its_own_peak_when_tracing_is_already_on():
    tracing = tracemalloc.is_tracing()  # on under python -X tracemalloc
    if not tracing:
        tracemalloc.start()
    try:
        held = bytearray(8 * 2 ** 20)  # held throughout, so not part of the peak
        bytearray(16 * 2 ** 20)  # an earlier peak, freed at once
        assert 2 ** 20 < peak_bytes(lambda: bytearray(2 * 2 ** 20)) < 3 * 2 ** 20
        assert tracemalloc.is_tracing()
        assert len(held) == 8 * 2 ** 20
    finally:
        if not tracing:
            tracemalloc.stop()


def test_parsing_a_long_stream_holds_one_line_at_a_time(tmp_path):
    raw, result = tmp_path / "1.jsonl", tmp_path / "1.result.md"
    text = stream(long_run(lines=128, size=64 * 1024))  # 8 MiB of tool output, 32 MiB as Python strings
    raw.write_text(text, encoding="utf-8")
    tracing = tracemalloc.is_tracing()
    # One line is 64K characters: 256 KiB as a Python string, and again once decoded.
    assert peak_bytes(lambda: run_workers.claude_result(raw, result, 60.0)) < 4 * 2 ** 20
    assert tracemalloc.is_tracing() == tracing
    assert result.read_text() == CLAUDE_RESULT["result"]


def body_of(run) -> str:
    """The body of the one PR that the fake run created."""
    [body] = run.bodies
    return body


def test_pr_body_shows_the_longest_result_and_the_last_when_all_are_too_long(tmp_path, monkeypatch,
                                                                              ready_claude_home):
    texts = ["a" * 23_000, "b" * 24_000, "c" * 22_000]  # 69,000 characters together, each one fits
    events = [CLAUDE_INIT, *(CLAUDE_RESULT | {"result": text, "result_index": i} for i, text in enumerate(texts))]
    run, calls = fake()
    monkeypatch.setattr(subprocess, "run", claude_worker(run, events))
    assert run_workers.main(["--repo", str(tmp_path / "repo"), "1"]) == 0

    saved = (tmp_path / "repo-wt/logs/1.result.md").read_text()
    assert saved == "\n\n".join(f"### Result {i} of 3\n\n{text}" for i, text in enumerate(texts, 1))
    body = body_of(run)
    assert len(body) <= run_workers.PR_BODY_MAX
    assert body.endswith(f"""## Worker report

### Result 2 of 3

{texts[1]}

### Result 3 of 3

{texts[2]}{SHORTENED}""")


SHORTENED = "\n\n(Shortened to fit GitHub's PR body limit. The launcher's logs/1.result.md holds the whole report.)"


@pytest.mark.parametrize(("texts", "start"), [
    (["€" * 70_000], ""),
    (["short report", "€" * 70_000, "reply to a reminder"], "### Result 2 of 3\n\n"),
], ids=["one-result", "longest-of-three"])
def test_pr_body_cuts_a_report_that_alone_is_too_long(texts, start):
    head = "Closes #1.\n\n## Worker report\n\n"
    body = run_workers.pr_body(head, texts, "logs/1.result.md")
    fits = run_workers.PR_BODY_MAX - len(head + start + SHORTENED)
    assert body == head + start + "€" * fits + SHORTENED
    assert len(body) == run_workers.PR_BODY_MAX


def test_pr_body_counts_characters_not_bytes(tmp_path, monkeypatch, ready_claude_home):
    """GitHub limits a PR body to 65,536 characters. These results take 75,000 UTF-8 bytes but fit."""
    texts = ["漢" * 12_000, "字" * 13_000, "That reminder asked for nothing new."]
    events = [CLAUDE_INIT, *(CLAUDE_RESULT | {"result": text, "result_index": i} for i, text in enumerate(texts))]
    run, calls = fake()
    monkeypatch.setattr(subprocess, "run", claude_worker(run, events))
    assert run_workers.main(["--repo", str(tmp_path / "repo"), "1"]) == 0
    saved = (tmp_path / "repo-wt/logs/1.result.md").read_text()
    assert body_of(run).endswith(f"## Worker report\n\n{saved}")
    assert saved == "\n\n".join(f"### Result {i} of 3\n\n{text}" for i, text in enumerate(texts, 1))


def test_pr_body_keeps_a_report_that_fits_unchanged():
    texts = ["x" * 65_000]
    assert run_workers.pr_body("Closes #1.\n\n", texts, "logs/1.result.md") == "Closes #1.\n\n" + texts[0]
