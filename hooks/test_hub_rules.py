"""Prove the Codex rules that new_hub.py writes into a hub from templates/hub/agent-kit.rules.

Each decision runs through a matcher in this file, which CI has, and through `codex execpolicy check` where Codex is
installed.
"""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "workers"))
import new_hub  # noqa: E402

STRICTNESS = ["none", "allow", "prompt", "forbidden"]
READ_SCRIPTS = [
    ["kit_map.py"],
    ["kit_map.py", "--all"],
    ["kit_help.py"],
    ["issue_check.py", "--repo", "team/product", "draft.md"],
    ["new_hub.py", "--check", "--hub", "/hubs/product"],
]
ASK_SCRIPTS = [
    ["run_workers.py", "--repo", "product", "12"],
    ["autopilot.py", "--repo", "product", "--hours", "8"],
    ["merge_pr.py", "--repo", "team/product", "--pr", "3", "--check", "ci"],
    ["cleanup_worktrees.py", "--hub", "/hubs/product"],
]
READ_GH = ["gh issue list --repo team/product", "gh issue view 3", "gh pr list", "gh pr view 3", "gh pr checks 3"]
ASK_GH = ["gh issue create --title x", "gh issue edit 3 --add-label autopilot", "gh pr create --fill"]
UNMATCHED_SCRIPTS = [
    ["new_hub.py"],
    ["new_hub.py", "--hub", "/hubs/product", "--repo", "team/product", "--adopt"],
    ["new_hub.py", "--hub", "/hubs/product", "--install-daily", "06:30"],
    ["daily.py", "--hub", "."],
]
UNMATCHED = [
    ["python3"],
    ["python3", "-c", "print(1)"],
    ["python3", "-"],
    ["python3", "kit_map.py"],
    ["python3", "workers/kit_map.py"],
    ["python3", "/elsewhere/agent-kit/workers/kit_map.py"],
    ["bash", "-lc", "gh issue list"],
    ["sh", "-c", "gh issue list"],
    ["zsh", "-lc", "gh issue list"],
    ["env", "gh", "issue", "list"],
    ["gh"],
    ["gh", "issue"],
    ["gh", "issue", "delete", "3"],
    ["gh", "pr", "merge", "3"],
    ["gh", "api", "repos/team/product"],
    ["gh", "auth", "token"],
    ["gh", "repo", "delete", "team/product"],
]


@pytest.fixture
def kit(tmp_path, monkeypatch):
    """A kit whose path needs quoting in the rules file."""
    kit = tmp_path / 'own "hub"/agent-kit'
    shutil.copytree(ROOT / "templates/hub", kit / "templates/hub")
    monkeypatch.setattr(new_hub, "KIT", kit)
    return kit


@pytest.fixture(params=["product", "owner", "folder above the owner hub"])
def hub(request, tmp_path, kit):
    return {"product": tmp_path / "product", "owner": kit.parent}.get(request.param, tmp_path)


def rules_text(hub):
    return new_hub.codex_items(hub)[hub / ".codex/rules/agent-kit.rules"]


def parsed(text):
    """The rules as (pattern, decision). This subset of Starlark is also Python."""
    rules = []
    exec(text, {"prefix_rule": lambda pattern, decision: rules.append((pattern, decision))})
    return rules


def matcher_decision(text, command, folder):
    def matches(pattern):
        return len(pattern) <= len(command) and all(
            word in ([want] if isinstance(want, str) else want) for want, word in zip(pattern, command))
    return max([d for pattern, d in parsed(text) if matches(pattern)], key=STRICTNESS.index, default="none")


def codex_decision(text, command, folder):
    rules = folder / "hub.rules"
    rules.write_text(text, encoding="utf-8")
    out = subprocess.run(["codex", "execpolicy", "check", "--rules", str(rules), *command],
                         capture_output=True, text=True, check=True).stdout
    return json.loads(out).get("decision", "none")


@pytest.fixture(params=[
    pytest.param(matcher_decision, id="matcher"),
    pytest.param(codex_decision, id="codex", marks=pytest.mark.skipif(
        shutil.which("codex") is None, reason="codex CLI not installed")),
])
def decisions(request, tmp_path):
    def decide(hub, commands):
        text = rules_text(hub)
        return {tuple(command): request.param(text, command, tmp_path) for command in commands}
    return decide


def script(kit, words):
    return ["python3", str(kit / "workers" / words[0]), *words[1:]]


def test_kit_scripts_that_only_read_run_without_a_question_where_the_session_cannot_edit_them(decisions, hub, kit):
    commands = [script(kit, words) for words in READ_SCRIPTS]
    expected = "allow" if hub.name == "product" else "prompt"
    assert set(decisions(hub, commands).values()) == {expected}


def test_kit_scripts_that_change_something_ask_first(decisions, hub, kit):
    assert set(decisions(hub, [script(kit, words) for words in ASK_SCRIPTS]).values()) == {"prompt"}


def test_gh_reads_run_without_a_question_and_writes_ask_first(decisions, hub):
    assert set(decisions(hub, [command.split() for command in READ_GH]).values()) == {"allow"}
    assert set(decisions(hub, [command.split() for command in ASK_GH]).values()) == {"prompt"}


def test_no_rule_matches_another_command(decisions, hub, kit):
    found = decisions(hub, [*UNMATCHED, *(script(kit, words) for words in UNMATCHED_SCRIPTS)])
    assert {command: decision for command, decision in found.items() if decision != "none"} == {}


def test_each_rule_names_a_kit_script_by_its_full_path_or_a_gh_subcommand(hub, kit):
    rules = parsed(rules_text(hub))
    assert rules
    for pattern, decision in rules:
        assert decision in {"allow", "prompt"}
        if pattern[0] == "gh":
            assert len(pattern) >= 3, f"{pattern} covers a whole gh command group"
            continue
        assert pattern[0] == "python3" and isinstance(pattern[1], str), pattern
        path = Path(pattern[1])
        assert path.parent == kit / "workers" and (ROOT / "workers" / path.name).is_file(), pattern
        assert path.name != "new_hub.py" or pattern[2:] == ["--check"], pattern
