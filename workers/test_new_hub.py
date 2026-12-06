"""Exercise the hub commands with local Git checkouts and an offline gh executable."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from test_setup_codex_home import ready_worker_home

KIT = Path(__file__).resolve().parents[1]
LABELS = ["autopilot", "needs-owner", "autopilot-fix-1", "autopilot-fix-2",
          "autopilot-invalid-review-1", "autopilot-invalid-review-2"]

FAKE_GH = '''#!/usr/bin/env python3
import json, os, subprocess, sys
from pathlib import Path
args = sys.argv[1:]
root = Path(os.environ["FAKE_GH"])
state = json.loads((root / "state").read_text())
with (root / "calls").open("a") as log:
    print(json.dumps(args), file=log)
if args[:2] == ["repo", "clone"]:
    repo, path = args[2:]
    subprocess.run(["git", "init", "-q", path], check=True)
    subprocess.run(["git", "-C", path, "remote", "add", "origin", "https://github.com/" + repo + ".git"], check=True)
elif args == ["auth", "status"]:
    sys.exit(int(not state["login"]))
elif args[0] == "api" and args[2:] in ([], ["--paginate", "--slurp"]):
    endpoint = args[1]
    if endpoint.endswith("/branches/main/protection"):
        if state["protection"] is None:
            sys.exit("gh: Branch not protected (HTTP 404)")
        print(json.dumps({"required_status_checks": state["protection"]}))
    elif endpoint.endswith("/rules/branches/main"):
        print(json.dumps([state.get("rules", [])]))
    elif "/contents/.github/ISSUE_TEMPLATE/task.yml?ref=main" in endpoint:
        if not state["form"]:
            sys.exit("missing form")
        print('{"type":"file"}')
    elif endpoint.count("/") == 2:
        print(json.dumps(state["merge"]))
    else:
        sys.exit("unexpected endpoint " + endpoint)
elif args[:2] == ["label", "list"]:
    print(json.dumps([{"name": name} for name in state["labels"]]))
elif args[:2] == ["label", "create"]:
    state["labels"].append(args[2])
    (root / "state").write_text(json.dumps(state))
else:
    sys.exit("unexpected gh call: " + repr(args))
'''


@pytest.fixture
def offline(tmp_path, monkeypatch, ready_worker_home):
    fake = tmp_path / "gh"
    fake.write_text(FAKE_GH)
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("FAKE_GH", str(tmp_path))
    claude = tmp_path / "claude"
    claude.write_text("""#!/usr/bin/env python3
import sys
from pathlib import Path
assert sys.argv[1:] == ["plugin", "list", "--json"]
print((Path.cwd() / "plugins.json").read_text() if Path("plugins.json").exists() else "[]")
""")
    claude.chmod(0o755)
    state = {"login": True, "protection": {"strict": True, "contexts": ["ci"]},
             "merge": {"allow_squash_merge": True, "allow_merge_commit": False, "allow_rebase_merge": False},
             "form": True, "labels": LABELS}
    (tmp_path / "state").write_text(json.dumps(state))
    return tmp_path / "hub with spaces"


def run(hub, *args):
    from new_hub import main
    return main(["--hub", str(hub), *args])


def calls(hub):
    return [json.loads(line) for line in (hub.parent / "calls").read_text().splitlines()]


def test_install_check_and_reinstall(offline):
    hub = offline
    args = ["--repo", "team/product"]
    cli = [sys.executable, str(KIT / "workers/new_hub.py"), "--hub", str(hub), *args]
    subprocess.run([*cli, "--dry-run"], cwd=hub.parent, check=True)
    assert not hub.exists() and not (hub.parent / "calls").exists()
    subprocess.run(cli, cwd=hub.parent, check=True)
    assert (hub / "product/.git").is_dir()
    guide = (hub / "CLAUDE.md").read_text()
    assert len(guide.splitlines()) <= 6
    assert "/coord-" not in guide and "/tidy-memory" not in guide
    for item in ("team/product", str(KIT), "Kit-owner hub: **no**", "coordinator skill"):
        assert item in guide
    assert (hub / "notes/coordinator-resume.md").is_file()
    for source in (KIT / "skills").glob("*/SKILL.md"):
        link = hub / ".claude/skills" / source.parent.name
        assert link.is_symlink() and link.resolve() == source.parent
    before = {p: p.lstat().st_mtime_ns for p in hub.rglob("*")}
    assert run(hub, *args) == 0
    assert {p: p.lstat().st_mtime_ns for p in hub.rglob("*")} == before
    assert calls(hub) == [["repo", "clone", "team/product", str(hub / "product")]]
    assert run(hub, "--check") == 0


def test_adopt_preserves_files_and_remembers_sibling_clones(offline, capsys):
    hub = offline
    (hub / "notes").mkdir(parents=True)
    for path in ("CLAUDE.md", "notes/coordinator-resume.md"):
        (hub / path).write_bytes(b"owner text\r\n")
    other = hub / "second"
    subprocess.run(["git", "init", "-q", str(other)], check=True)
    subprocess.run(["git", "-C", str(other), "remote", "add", "origin", "git@github.com:other/second.git"], check=True)
    assert run(hub, "--adopt", "--kit-owner", "--repo", "team/product") == 0
    for path in ("CLAUDE.md", "notes/coordinator-resume.md"):
        assert (hub / path).read_bytes() == b"owner text\r\n"
    assert run(hub, "--check") == 0
    shutil.rmtree(other)
    assert run(hub, "--check") == 1
    assert any("FAIL" in s and "other/second" in s and "clone" in s for s in capsys.readouterr().out.splitlines())


def test_check_reports_independent_failures_and_only_creates_missing_labels(offline, ready_worker_home, capsys):
    hub = offline
    assert run(hub, "--repo", "team/product", "--required-check", "build") == 0
    state_file = hub.parent / "state"
    state = json.loads(state_file.read_text())
    state.update(login=False, form=False, labels=LABELS[1:])
    state["protection"]["strict"] = False
    state["merge"]["allow_rebase_merge"] = True
    state_file.write_text(json.dumps(state))
    (ready_worker_home / "auth.json").unlink()
    (hub / "CLAUDE.md").unlink()
    link = hub / ".claude/skills/coordinator"
    link.unlink()
    link.symlink_to(hub)
    assert run(hub, "--check") == 1
    out = capsys.readouterr().out
    for item in ("auth", "protection", "squash", "issue form", "autopilot", "Codex", "CLAUDE.md", "skill coordinator"):
        assert any("FAIL" in line and item in line for line in out.splitlines()), out
    assert "gh api" in out and "build" in out and "strict" in out and "gh repo edit" in out
    assert state == json.loads(state_file.read_text())
    state["login"] = True
    state_file.write_text(json.dumps(state))
    assert run(hub, "--check", "--create-labels") == 1  # Other failures remain.
    assert [cmd[2] for cmd in calls(hub) if cmd[:2] == ["label", "create"]] == ["autopilot"]
    assert not any("PATCH" in cmd or "PUT" in cmd or "edit" in cmd for cmd in calls(hub))


@pytest.mark.parametrize("protection", [None, {"strict": False, "contexts": ["ci"]},
                                        {"strict": True, "contexts": ["wrong"]}])
def test_protection_refuses_missing_strict_or_wrong_context(offline, capsys, protection):
    assert run(offline, "--repo", "team/product") == 0
    state_file = offline.parent / "state"
    state = json.loads(state_file.read_text())
    state["protection"] = protection
    state_file.write_text(json.dumps(state))
    assert run(offline, "--check") == 1
    out = capsys.readouterr().out
    assert "gh api" in out and "repos/team/product/branches/main/protection" in out and "strict" in out


def test_refuses_an_occupied_clone_path(offline):
    product = offline / "product"
    product.mkdir(parents=True)
    (product / "keep").write_bytes(b"mine")
    assert run(offline, "--adopt", "--repo", "team/product") == 1
    assert (product / "keep").read_bytes() == b"mine"
    assert not (offline.parent / "calls").exists()


def test_reports_retired_kit_skill_but_keeps_custom_skills(offline, capsys):
    assert run(offline, "--repo", "team/product") == 0
    skills = offline / ".claude/skills"
    (skills / "my-skill").mkdir()
    assert run(offline, "--check") == 0
    retired = skills / "old-action"
    retired.symlink_to(KIT / "skills/old-action")
    assert run(offline, "--check") == 1
    assert any("FAIL" in line and "old-action" in line for line in capsys.readouterr().out.splitlines())
    assert retired.is_symlink()


def test_ruleset_can_supply_strict_required_check(offline):
    assert run(offline, "--repo", "team/product") == 0
    state_file = offline.parent / "state"
    state = json.loads(state_file.read_text())
    state["protection"] = None
    state["rules"] = [{"type": "required_status_checks", "parameters": {
        "strict_required_status_checks_policy": True, "required_status_checks": [{"context": "ci"}]}}]
    state_file.write_text(json.dumps(state))
    assert run(offline, "--check") == 0


def test_conflicting_clone_and_guidance_name_is_refused_before_install(offline):
    assert run(offline, "--repo", "team/CLAUDE.md") == 1
    assert not offline.exists()


def test_invalid_check_cannot_create_a_broken_inventory(offline):
    assert run(offline, "--repo", "team/product", "--required-check", "ci\nsecond line") == 1
    assert not offline.exists()


@pytest.mark.parametrize(("plugins", "warn"), [
    ([], True),
    ([{"id": "pstack@cursor-plugins", "enabled": False}], True),
    ([{"id": "pstack@cursor-plugins", "enabled": True}], False),
    ([{"id": "pstack@cursor-plugins", "scope": "project", "projectPath": "/elsewhere", "enabled": True}], True),
])
def test_claude_pstack_warning_is_hub_specific_and_nonfatal(offline, capsys, plugins, warn):
    assert run(offline, "--repo", "team/product") == 0
    (offline / "plugins.json").write_text(json.dumps(plugins))
    assert run(offline, "--check") == 0
    warnings = [line for line in capsys.readouterr().out.splitlines() if "WARN" in line and "pstack" in line]
    assert bool(warnings) == warn


def test_adopt_refreshes_old_kit_links_and_preserves_custom_links(offline):
    args = ("--repo", "team/product", "--adopt")
    assert run(offline, *args) == 0
    skills = offline / ".claude/skills"
    retired = skills / "coord-start"
    retired.symlink_to(KIT / "skills/coord-start")
    custom = skills / "coord-custom"
    custom.symlink_to(offline / "custom")
    assert run(offline, *args, "--dry-run") == 0
    assert retired.is_symlink()
    assert run(offline, *args) == 0
    assert not retired.is_symlink()
    assert custom.is_symlink()
    assert (skills / "coordinator/SKILL.md").is_file()
