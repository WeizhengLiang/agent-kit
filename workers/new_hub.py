"""Install a coordinator hub or check its local and GitHub settings."""

import argparse
import fcntl
import json
import os
import plistlib
import re
import shlex
import subprocess
import sys
import tomllib
from contextlib import contextmanager, suppress
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

if __package__:
    from . import setup_claude_home, setup_codex_home
else:
    import setup_claude_home
    import setup_codex_home

FIX_LABELS = ("autopilot-fix-1", "autopilot-fix-2")
INVALID_REVIEW_LABELS = ("autopilot-invalid-review-1", "autopilot-invalid-review-2")
LIST_LIMIT = "1000000"  # gh paginates up to this limit (default 30).

KIT = Path(__file__).resolve().parents[1]
NEW_PROJECT = KIT / "skills/new-project"
LABELS = ("autopilot", "needs-owner", *FIX_LABELS, *INVALID_REVIEW_LABELS)
ERRORS = (OSError, ValueError, subprocess.SubprocessError)
# The coordinator reads the hub's CLAUDE.md in every session, so this overrides the kit-change reference's labels.
KIT_USER_GUIDE = ("This machine has no kit-owner hub. To ask for a kit change, file a plain issue in the kit's "
                  "repository without a `from:<hub>` label, and skip the label steps of the kit-change reference. "
                  "Never edit, label or merge the kit.\n")


def command(*args, cwd=None):
    return subprocess.run(args, check=True, capture_output=True, text=True, cwd=cwd).stdout


def detail(exc):
    message = exc.stderr if isinstance(exc, subprocess.CalledProcessError) and exc.stderr else str(exc)
    if isinstance(message, bytes):  # the command ran for bytes, such as a git diff that lists paths
        message = message.decode(errors="replace")
    return " ".join(message.splitlines())


def repo_name(repo):
    if not isinstance(repo, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*/[\w.-]+", repo, re.ASCII):
        raise ValueError(f"expected OWNER/NAME, got {repo!r}")
    name = repo.split("/")[1]
    if name in {".", ".."}:
        raise ValueError(f"invalid repo name {name!r}")
    return name


def checkout_repo(path):
    if not (path / ".git").exists():
        raise ValueError(f"missing clone at {path}")
    origin = command("git", "remote", "get-url", "origin", cwd=path).strip()
    return github_repo(origin)


def github_repo(origin):
    url = urlsplit(re.sub(r"^git@github\.com:", "ssh://git@github.com/", origin, flags=re.I))
    if url.hostname != "github.com":
        raise ValueError("expected a GitHub origin URL")
    repo = url.path.strip("/").removesuffix(".git")
    repo_name(repo)
    return repo


def check_clone(hub, repo):
    path = hub / repo_name(repo)
    if path.is_symlink():
        raise ValueError(f"{path} must be the hub checkout")
    current = checkout_repo(path)
    if current.casefold() != repo.casefold():
        raise ValueError(f"{path} has origin {current}, expected {repo}")


def check_push_targets(checkout, repo, owners):
    for url in command("git", "remote", "get-url", "--push", "--all", "origin", cwd=checkout).splitlines():
        push_repo = github_repo(url)
        if push_repo.casefold() != repo.casefold():
            owner = owners.get(push_repo.casefold(), "unknown")
            raise ValueError(f"{checkout} pushes to {push_repo}, owned by hub {owner}")


def skills():
    return sorted(p.parent for p in (KIT / "skills").glob("*/SKILL.md"))


def user_skill_link():
    return Path.home() / ".claude/skills" / NEW_PROJECT.name


def links_to(link, source):
    return link.is_symlink() and link.exists() and link.samefile(source)


def codex_items(hub):
    """What a Codex session loads in the hub: each path, with the target of its link or the text of its file."""
    # A session that can edit the kit scripts must not run its edits outside the sandbox without a question.
    read = "prompt" if KIT.is_relative_to(hub) else "allow"
    rules = (KIT / "templates/hub/agent-kit.rules").read_text(encoding="utf-8").format(
        kit=json.dumps(str(KIT), ensure_ascii=False)[1:-1], read=read)
    return {hub / "AGENTS.md": Path("CLAUDE.md"),
            **{hub / ".agents/skills" / source.name: source for source in skills()},
            hub / ".codex/rules/agent-kit.rules": rules}


def uses_codex(hub):
    return any((hub / name).exists() for name in (".agents/skills", ".codex/rules/agent-kit.rules"))


def codex_problem(path, wanted):
    """Return None for the item that the installer adds. Otherwise say whether it is missing or different."""
    if not os.path.lexists(path):
        return "missing"
    if isinstance(wanted, Path):  # The installer links AGENTS.md before it writes CLAUDE.md.
        same = path.is_symlink() and path.readlink() == wanted or links_to(path, path.parent / wanted)
    else:
        same = path.is_file() and path.read_bytes() == wanted.encode()
    return None if same else "different"


def retired_links(folder):
    """The links in a skills folder to kit skills that no longer exist."""
    return [link for link in sorted(folder.glob("*")) if link.is_symlink() and not (link / "SKILL.md").is_file()
            and (folder / link.readlink()).parent.resolve() == KIT / "skills"]


def link_skills(hub, name, retired=True, dry=False):
    """Add the skill links that a hub's folder misses and, with retired, remove those. Return whether it changed."""
    folder = hub / name
    gone = retired_links(folder) if retired else []
    missing = [skill for skill in skills() if folder / skill.name in gone or not os.path.lexists(folder / skill.name)]
    if (missing or gone) and not folder.resolve().is_relative_to(hub):
        raise ValueError(f"{folder} points outside the hub")
    print(*[f"remove retired kit link {link}\n" for link in gone],
          *[f"link {folder / source.name} -> {source}\n" for source in missing], sep="", end="")
    for link in [] if dry else gone:
        link.unlink()
    for source in [] if dry else missing:
        folder.mkdir(parents=True, exist_ok=True)
        (folder / source.name).symlink_to(source)
    return bool(missing or gone)


def install_user_skills():
    link = user_skill_link()
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        link.symlink_to(NEW_PROJECT, target_is_directory=True)
    except FileExistsError:
        if not links_to(link, NEW_PROJECT):
            raise ValueError(f"{link} is already occupied, expected a link to {NEW_PROJECT}")
    else:
        print(f"link {link} -> {NEW_PROJECT}")


def default_check(repo):
    return "check" if repo_name(repo).lower() == "agent-kit" else "ci"


def validate_config(config):
    repos = config.get("repos")
    if not isinstance(repos, dict) or not repos:
        raise ValueError("hub.toml needs a [repos] table with a required check for each repo")
    names = set()
    for repo, check in repos.items():
        name = repo_name(repo).lower()
        if name in names or name in {".git", ".claude", ".agents", ".codex", "claude.md", "agents.md", "hub.toml",
                                     "hubs.toml", "notes"}:
            raise ValueError(f"repo name {name!r} conflicts with the hub layout")
        if not isinstance(check, str) or not check.strip() or check.splitlines() != [check]:
            raise ValueError(f"invalid required check for {repo}")
        names.add(name)
    if (type(config.get("kit_owner")) is not bool or not isinstance(config.get("kit"), str)
            or not Path(config["kit"]).is_absolute()):
        raise ValueError("hub.toml needs kit and kit_owner")
    return config


def read_hub(path):
    return validate_config(tomllib.loads(path.read_text(encoding="utf-8")))


def registered_hubs(kit):
    path = kit.parent / "hubs.toml"
    data = tomllib.loads(path.read_text(encoding="utf-8")).get("hubs")
    if not isinstance(data, list) or not all(isinstance(p, str) and Path(p).is_absolute() for p in data):
        raise ValueError(f"{path} needs a hubs array of absolute folder paths")
    hubs = [Path(p) for p in data]
    if len(set(hubs)) != len(hubs) or any(p.resolve() != p for p in hubs):
        raise ValueError(f"{path} needs distinct, canonical hub folders")
    return hubs


def current_hub():
    cwd = Path.cwd()
    for hub in (cwd, *cwd.parents):
        if (hub / "hub.toml").exists():
            return hub
    return None


def require_hub_context(hub):
    current = current_hub()
    if current is not None and current != hub:
        raise ValueError(f"run this in {hub}; the current hub is {current}")


def other_repositories(hub, hubs):
    owners = {}
    for folder in hubs:
        if folder != hub and (folder / "hub.toml").is_file():
            for repo in read_hub(folder / "hub.toml")["repos"]:
                owners[repo.casefold()] = folder
    return owners


def has_owner_hub():
    """A kit user's machine has product hubs but no kit-owner hub. Its hubs cannot label kit issues."""
    return (KIT.parent / "hub.toml").is_file()


def require_owner(hub, config):
    kit = Path(config["kit"])
    if not config["kit_owner"] or kit != KIT or hub != KIT.parent:
        if not has_owner_hub():
            raise ValueError(f"only the kit owner can do this. This machine uses the shared kit at {KIT} "
                             "without a kit-owner hub")
        raise ValueError(f"only the kit-owner hub at {KIT.parent} can do this")
    return kit


def owned_repo(target):
    """Resolve an explicit GitHub slug or checkout path in the caller's hub."""
    hub = current_hub()
    if hub is None:
        raise ValueError(f"no hub.toml above {Path.cwd()}")
    config = read_hub(hub / "hub.toml")
    kit = Path(config["kit"])
    if kit != KIT:
        raise ValueError(f"{hub} must use the shared kit at {KIT}")
    hubs = registered_hubs(kit)
    if hub not in hubs:
        raise ValueError(f"{hub} is missing from {kit.parent / 'hubs.toml'}")
    owners = other_repositories(hub, hubs)
    if isinstance(target, Path):
        path = target.resolve()
        slug = next((r for r in config["repos"] if hub / repo_name(r) == path), None)
        if slug is None:
            for other in hubs:
                if other != hub and path.parent == other:
                    raise ValueError(f"{path} belongs to hub {other}")
    else:
        slug = next((r for r in config["repos"] if r.casefold() == target.casefold()), None)
        if target.casefold() in owners:
            raise ValueError(f"{target} belongs to hub {owners[target.casefold()]}")
    if slug is None:
        raise ValueError(f"{target} is not listed by hub {hub}; no registered owner found")
    if slug.casefold() in owners:
        raise ValueError(f"{slug} is also listed by hub {owners[slug.casefold()]}")
    checkout = hub / repo_name(slug)
    if config["kit_owner"] and checkout != require_owner(hub, config):
        raise ValueError(f"production runs only the kit at {kit}")
    if not config["kit_owner"] and checkout.name == kit.name and slug.casefold() == checkout_repo(kit).casefold():
        raise ValueError(f"{slug} belongs to hub {kit.parent}" if has_owner_hub()
                         else f"{slug} is the shared kit. Only the kit owner changes it")
    check_clone(hub, slug)
    check_push_targets(checkout, slug, owners)
    return slug, checkout


def worktree_root(repo):
    repo = repo.resolve()
    root = repo.parent / f"{repo.name}-wt"
    logs = root / "logs"
    if logs.resolve() != logs:
        raise ValueError(f"{logs} points outside the worker directories for {repo}")
    return root


def write_changed(path, content):
    if path.is_symlink():
        raise ValueError(f"refusing to replace symlink {path}")
    if path.exists() and path.read_bytes() == content:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=path.parent) as directory:
        staged = Path(directory) / path.name
        staged.write_bytes(content)
        if path.exists():
            staged.chmod(path.stat().st_mode)
        staged.replace(path)


def permission_rules(hub, kit, hubs, check=False):
    roots = set(hubs) - {hub}
    if hub != kit.parent:
        roots.add(kit)
    # Claude Code anchors // at the filesystem root. Escape gitignore metacharacters.
    rules = set()
    for root in roots:
        pattern = re.sub(r"([\\*?\[])", r"\\\1", str(root))
        rules.update(f"{tool}(/{pattern}/**)" for tool in ("Edit", "Write", "NotebookEdit"))
    directory = hub / ".claude"
    if directory.resolve() != directory:
        raise ValueError(f"{directory} must be inside the hub")
    settings = directory / "settings.json"
    manifest = directory / "agent-kit-deny.json"

    def load(path, default):
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default

    data = load(settings, {})
    if not isinstance(data, dict) or not isinstance(data.setdefault("permissions", {}), dict):
        raise ValueError(f"invalid permissions in {settings}")
    deny = data["permissions"].setdefault("deny", [])
    managed = load(manifest, [])
    for items in (deny, managed):
        if not isinstance(items, list) or not all(isinstance(v, str) for v in items):
            raise ValueError(f"invalid deny rule list under {directory}")
    missing = rules.difference(deny)
    stale = set(managed).difference(rules)
    problems = [f"missing {r}" for r in sorted(missing)] + [f"stale {r}" for r in sorted(stale)]
    if not problems and settings.is_file():  # a write would set the layout of the owner's file
        return
    if check:
        raise ValueError(f"{settings}: " + (", ".join(problems) or "missing file"))
    # Remember only our additions so an owner-authored deny survives a registry change.
    def save(path, value):
        write_changed(path, (json.dumps(value, indent=2, ensure_ascii=False) + "\n").encode())

    pending = set(managed) | missing
    save(manifest, sorted(pending))
    data["permissions"]["deny"] = [v for v in deny if v not in stale] + sorted(missing)
    save(settings, data)
    if stale:
        save(manifest, sorted(pending - stale))


def open_items_hook(hub, check=False):
    """Add the hook that gives the hub's Claude sessions the open items, unless the settings have its command."""
    settings = hub / ".claude/settings.json"
    # Status 2 would stop the owner's message, and python3 ends with it when the script is missing.
    command = shlex.join(["python3", str(KIT / "workers/open_items.py"), "--hub", str(hub)]) + " || true"
    data = json.loads(settings.read_text(encoding="utf-8"))
    try:
        entries = data.setdefault("hooks", {}).setdefault("UserPromptSubmit", [])
        if any(hook.get("command") == command for entry in entries for hook in entry["hooks"]):
            return
        entries.append({"hooks": [{"type": "command", "command": command}]})
    except (AttributeError, KeyError, TypeError) as exc:
        raise ValueError(f"invalid hooks in {settings}") from exc
    if check:
        raise ValueError(f"missing hook in {settings}. Run new_hub.py with --repo to add it")
    write_changed(settings, (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode())


def shows_map(line, command, hub):
    """Whether a status line has the command of the small kit map, in itself or in a script that it names."""
    shown = str(line.get("command")) if isinstance(line, dict) else ""
    with suppress(OSError, ValueError):  # a script that cannot be read shows no map. A program can be large
        files = [hub / os.path.expanduser(os.path.expandvars(word)) for word in shlex.split(shown.replace(";", " "))]
        shown = "\n".join([shown, *(f.read_bytes()[:10**6].decode(errors="replace") for f in files if os.path.isfile(f))])
    wanted, shown = (re.sub(r"""['"\\]| --status-line""", "", text) for text in (command, shown))
    return re.search(rf"(?m)^(?!\s*#).*{re.escape(wanted)}(?![\w./-])", shown)


def status_line(hub, check=False):
    """Add the status line that shows the small kit map in the hub's Claude sessions. One that the owner wrote stays."""
    settings = hub / ".claude/settings.json"
    command = shlex.join(["python3", str(KIT / "workers/kit_map.py"), "--tail", "--status-line", "--hub", str(hub)])
    ours = {"type": "command", "command": f"{command} || true", "refreshInterval": 60}  # a failure would show no row
    data = json.loads(settings.read_text(encoding="utf-8"))
    if check and not shows_map(data.get("statusLine"), command, hub):
        raise ValueError(f"the owner's own statusLine is in {settings}, and it stays. To show the small kit map too, "
                         f"add this command to it: {command.replace(' --status-line', '')}" if "statusLine" in data else
                         f"missing statusLine in {settings}. Run new_hub.py with --repo to add it")
    if "statusLine" not in data:
        write_changed(settings, (json.dumps(data | {"statusLine": ours}, indent=2, ensure_ascii=False) + "\n").encode())


@contextmanager
def registry_lock():
    fd = os.open(KIT.parent, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def register(hub, hubs):
    ordered = sorted(set(hubs) | {hub})
    for folder in ordered:
        if folder.is_dir():
            cfg = read_hub(folder / "hub.toml")
            if Path(cfg["kit"]) != KIT or cfg["kit_owner"] != (folder == KIT.parent):
                raise ValueError(f"inconsistent kit ownership in {folder / 'hub.toml'}")
            permission_rules(folder, KIT, ordered)
    content = "hubs = " + json.dumps([str(h) for h in ordered], ensure_ascii=False) + "\n"
    write_changed(KIT.parent / "hubs.toml", content.encode())


def schedule_daily(hub, clock):
    kit = require_owner(hub, read_hub(hub / "hub.toml"))
    label = "com.agent-kit.daily"
    path = Path.home() / "Library/LaunchAgents" / f"{label}.plist"
    if clock is None:
        path.unlink(missing_ok=True)
        return
    if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", clock):
        raise ValueError("--install-daily needs a 24-hour time HH:MM")
    hour, minute = map(int, clock.split(":"))
    job = {"Label": label, "ProgramArguments": [sys.executable, str(kit / "workers/daily.py"), "--hub", str(hub)],
           "WorkingDirectory": str(hub), "StartCalendarInterval": {"Hour": hour, "Minute": minute},
           "EnvironmentVariables": {"PATH": os.environ["PATH"]}}
    write_changed(path, plistlib.dumps(job))
    print(shlex.join(["launchctl", "bootstrap", f"gui/{os.getuid()}", str(path)]))


def checkouts(hub):
    return sorted(path.parent for path in hub.glob("*/.git"))


def refresh_guide_repos(path, repos, dry):
    # Replace only the inventory in the kit's generated header, including the old
    # single-repo spelling. Keep the owner's other bytes and line endings intact.
    original = path.read_bytes()
    header = (rb"\A(# [\w.-]+ coordinator\r?\n\r?\n)"
              rb"(?:Product repository|Repositories): `[^`\r\n]+`(?:, `[^`\r\n]+`)*"
              rb"(?=\r?\nKit checkout: `)")
    updated = re.sub(header, lambda m: m[1] + f"Repositories: {repos}".encode(), original)
    if updated != original:
        print(f"update repository list in {path}")
        if not dry:
            write_changed(path, updated)


def repo_exists(repo):
    try:
        command("gh", "api", f"repos/{repo}")
    except subprocess.CalledProcessError as exc:
        if "(HTTP 404)" in exc.stderr:
            return False
        raise
    return True


def merge_settings(repo):
    return ["gh", "repo", "edit", repo, "--enable-squash-merge", "--enable-merge-commit=false",
            "--enable-rebase-merge=false", "--delete-branch-on-merge"]


def protect_main(repo, check):
    return ["gh", "api", "--method", "PUT", f"repos/{repo}/branches/main/protection",
            "-F", "required_status_checks[strict]=true", "-f", f"required_status_checks[contexts][]={check}",
            "-F", "enforce_admins=true", "-F", "required_pull_request_reviews[required_approving_review_count]=0",
            "-F", "restrictions=null"]


def seed_files(check, public):
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", check):
        raise ValueError(f"--create-repo needs a valid Actions job ID for --required-check, got {check!r}")
    template = KIT / "templates/github"
    form = "ISSUE_TEMPLATE/task.yml"
    workflow = "workflows/ci.yml"
    content = (template / workflow).read_text().replace("  ci:\n", f'  "{check}":\n')
    if public:
        # A public repo runs the code of every PR branch. Its jobs name a GitHub-hosted runner, so no repository
        # or organization CI_RUNS_ON variable can send them to a self-hosted runner.
        content = re.sub(r"(?m)^(\s+runs-on:) .*$", r"\1 ubuntu-latest", content)
    # The guides at the repo root name the default check `ci`, which becomes the hub's required check.
    guides = {name: (template / name).read_text(encoding="utf-8").replace("`ci`", f"`{check}`").encode("utf-8")
              for name in ("CONTRIBUTING.md", "AGENTS.md", "CLAUDE.md")}
    # The lens has no checks, so reviews run as without one until the owner adds checks.
    return {f".github/{form}": (template / form).read_bytes(), f".github/{workflow}": content.encode(),
            ".github/review-lens.md": (template / "review-lens.md").read_bytes(), **guides}


def seed_main(checkout, files):
    if command("git", "for-each-ref", "--count=1", cwd=checkout).strip():
        raise ValueError(f"expected an empty repository at {checkout} before the first commit")
    command("git", "switch", "--orphan", "main", cwd=checkout)
    for name, content in files.items():
        path = checkout / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as out:
            out.write(content)
    command("git", "add", "--", *files, cwd=checkout)
    command("git", "-c", "user.name=agent-kit", "-c", "user.email=agent-kit@localhost", "commit", "-m",
            "Add the task issue form, starter CI workflow, review lens, contributing guide and agent guide",
            "--", *files, cwd=checkout)
    command("git", "-c", "credential.https://github.com.helper=",
            "-c", "credential.https://github.com.helper=!gh auth git-credential",
            "push", "--set-upstream", "origin", "refs/heads/main", cwd=checkout)


def install(hub, repo, kit_owner, adopt, dry, required_check, create_repo=False, public=False):
    if kit_owner != (KIT.parent == hub):
        raise ValueError(f"the kit-owner hub is {KIT.parent}")
    product = repo_name(repo)
    config_path = hub / "hub.toml"
    existing = os.path.lexists(config_path)
    if hub.exists() and any(hub.iterdir()) and not existing and not adopt:
        raise ValueError(f"use --adopt for the existing hub {hub}")

    if existing:
        config = read_hub(config_path)
        if config["kit_owner"] != kit_owner or Path(config["kit"]).resolve() != KIT:
            raise ValueError("kit ownership or checkout differs from hub.toml")
        if repo not in config["repos"]:
            raise ValueError(f"add {repo} and its required check to {config_path} before installing it")
        if required_check and config["repos"][repo] != required_check:
            raise ValueError(f"required check differs from {config_path}")
    else:
        repos = {repo: required_check or default_check(repo)}
        for path in checkouts(hub):
            sibling = checkout_repo(path)
            if repo_name(sibling).lower() != path.name.lower():
                raise ValueError(f"expected {sibling} at {hub / repo_name(sibling)}")
            if sibling.casefold() != repo.casefold():
                repos[sibling] = default_check(sibling)
        config = validate_config({"kit_owner": kit_owner, "kit": str(KIT), "repos": repos})

    hubs = registered_hubs(KIT) if (KIT.parent / "hubs.toml").exists() else []
    owners = other_repositories(hub, hubs)
    for name in config["repos"]:
        if name.casefold() in owners:
            raise ValueError(f"{name} belongs to hub {owners[name.casefold()]}")
    checkout = hub / product
    has_checkout = os.path.lexists(checkout)
    if has_checkout:
        check_clone(hub, repo)

    if not dry and (create_repo or not has_checkout):
        exists = repo_exists(repo)
        if create_repo and exists:
            raise ValueError(f"{repo} already exists. Rerun without --create-repo to finish setup.")
        if not create_repo and not exists:
            raise ValueError(f"{repo} was not found. Use --create-repo to create it.")
    check = config["repos"][repo]
    if create_repo:
        if has_checkout:
            raise ValueError(f"creating {repo} needs a new checkout at {checkout}")
        files = seed_files(check, public)
        create = ["gh", "repo", "create", repo, "--public" if public else "--private"]
        print(shlex.join(create))
        if not dry:
            command(*create)

    def write_missing(path, content):
        if os.path.lexists(path):
            if not path.is_file():
                raise ValueError(f"expected a file at {path}")
            return
        if not path.parent.resolve().is_relative_to(hub):
            raise ValueError(f"{path.parent} points outside the hub")
        print(f"link {path} -> {content}" if isinstance(content, Path) else f"create {path}")
        if isinstance(content, Path) and not dry:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.symlink_to(content)
        elif not dry:
            write_changed(path, content.encode())

    # Keep the intended clones on disk so a removed checkout still fails --check.
    if not existing:
        lines = [f'kit = {json.dumps(str(KIT), ensure_ascii=False)}',
                 f'kit_owner = {str(kit_owner).lower()}', "", "[repos]"]
        lines.extend(f"{json.dumps(r)} = {json.dumps(c, ensure_ascii=False)}" for r, c in config["repos"].items())
        write_missing(config_path, "\n".join(lines) + "\n")

    # The rules let commands run outside Codex's sandbox, so an existing hub gets these files only with --adopt.
    # They come before the clone, because a plain rerun finishes a new hub whose clone or repo setup failed.
    if adopt or not existing:
        for path, wanted in codex_items(hub).items():
            if (problem := codex_problem(path, wanted)) == "missing":
                write_missing(path, wanted)
            else:  # /new-project hides this command's stdout.
                print(f"keep {path}: it {'differs from' if problem else 'matches'} the kit's version", file=sys.stderr)

    if not has_checkout:
        clone = ["gh", "repo", "clone", repo, str(checkout)]
        print(shlex.join(clone))
        if not dry:
            command(*clone)
            check_clone(hub, repo)

    if create_repo:
        print(f"seed main with the task form, {check} workflow, review lens, CONTRIBUTING.md, AGENTS.md and CLAUDE.md, "
              "configure merges, protect main and add labels")
        if not dry:
            check_push_targets(checkout, repo, owners)
            seed_main(checkout, files)
            command(*merge_settings(repo))
            command(*protect_main(repo, check))
            labels = repo_labels(repo)
            for name in LABELS:
                ensure_label(repo, name, labels, create=True)
            if not kit_owner and has_owner_hub():
                kit_label(hub, create=True)

    template = KIT / "templates/hub"
    guide_path = hub / "CLAUDE.md"
    repo_list = ", ".join(f"`{name}`" for name in config["repos"])
    if not guide_path.is_symlink() and guide_path.is_file():
        refresh_guide_repos(guide_path, repo_list, dry)
    else:
        guide = (template / "CLAUDE.md").read_text(encoding="utf-8").format(
            product=product, repos=repo_list, kit=KIT, kit_owner="yes" if kit_owner else "no")
        write_missing(guide_path, guide if kit_owner or has_owner_hub() else guide + KIT_USER_GUIDE)
    note = Path("notes/coordinator-resume.md")
    write_missing(hub / note, (template / note).read_text(encoding="utf-8"))
    link_skills(hub, ".claude/skills", retired=adopt, dry=dry)
    if not dry:
        register(hub, hubs)
        open_items_hook(hub)
        status_line(hub)


class MissingRepoSetup(ValueError):
    """A check confirmed that a repository setup item is missing."""


class Report:
    def __init__(self):
        self.failed = False
        self.unanswered = []  # each failed read of GitHub, with its error. It shows no missing part.
        self.needs_setup = {}

    @contextmanager
    def item(self, name, *, setup=None):
        try:
            yield
        except ERRORS as exc:
            print(f"FAIL {name}: {detail(exc)}")
            self.failed = True
            if setup and isinstance(exc, MissingRepoSetup):
                repo, item = setup
                self.needs_setup.setdefault(repo, set()).add(item)
            elif setup or "gh" in getattr(exc, "cmd", ()):
                self.unanswered.append(f"{name}: {detail(exc)}")
        else:
            print(f"OK {name}")


def protection(repo, check):
    endpoint = f"repos/{repo}/branches/main/protection"
    try:
        data = json.loads(command("gh", "api", endpoint))
    except subprocess.CalledProcessError as exc:
        if "branch not protected" in exc.stderr.lower():
            create = shlex.join(protect_main(repo, check))
            raise MissingRepoSetup(f"missing strict protection for {check!r}. Owner command: {create}") from exc
        message = f"{detail(exc)}. Owner can verify with: gh api {endpoint}"
        if "(HTTP 404)" in exc.stderr or "upgrade to github" in exc.stderr.lower():  # the plan has no protection
            raise MissingRepoSetup(message) from exc
        raise ValueError(message) from exc

    status = data.get("required_status_checks") or {}
    contexts = {*status.get("contexts", []), *(entry["context"] for entry in status.get("checks", []))}
    missing = [] if check in contexts else [f"the required check {check!r}"]
    if status.get("strict") is not True:
        missing.append("strict updates (require branches to be up to date before merging)")
    if missing:
        raise MissingRepoSetup(f"main's protection lacks {' and '.join(missing)}. "
                               "Owner: correct it in GitHub's settings, under Branches")


def repo_labels(repo):
    return {row["name"] for row in json.loads(command(
        "gh", "label", "list", "--repo", repo, "--limit", LIST_LIMIT, "--json", "name"))}


def ensure_label(repo, name, labels, create):
    if name not in labels:
        if not create:
            raise MissingRepoSetup(f"missing {name} in {repo} (use --create-labels)")
        command("gh", "label", "create", name, "--repo", repo)


def kit_label(hub, create):
    repo = checkout_repo(KIT)
    ensure_label(repo, f"from:{hub.name}", repo_labels(repo), create)


def check_names(workflow):
    """A pattern for each check that the jobs report for a pull request. The hub commands have no YAML parser: this
    reads block style, and the events in flow style too."""
    lines = re.sub(r"(?m)^\s*(?:#.*)?\n", "", workflow.replace("\r", "") + "\n")  # without comments and empty lines
    on = re.sub(" #.*", "", "".join(re.findall(r"""(?m)^["']?on["']?:(.*\n(?:[ -].*\n)*)""", lines)))
    first, _, block = on.partition("\n")
    indent = re.match(" *", block)[0]
    events = dict(re.findall(r"""(\w+)["']?(?:: *(\{.*?\}))?""", first)  # each event with the text of its filters
                  + re.findall(rf"""(?m)^{indent}[- "']*(\w+)(.*\n(?:{indent} .*\n)*)""", block))
    push = events.get("push", "tags:")  # no push event is like a push of only tags: it runs for no branch
    every_branch = r"""branches-ignore|branches["']?:[^:]*["']\*\*?["']"""
    if not ({"pull_request", "pull_request_target"} & events.keys() or re.search(every_branch, push)
            or not re.search(r"(branches|tags)\S*:", push)):
        return  # GitHub reports none of its checks for a pull request
    for jobs in re.findall(r"(?m)^jobs:.*\n((?: .*\n)+)", lines):
        for _, job, body in re.findall(r"""(?m)^( +)["']?([\w-]+)["']?: *(?:[#&].*)?\n((?:\1 .*\n)*)""", jobs):
            indent = re.match(" *", body)[0]
            keys = dict(re.findall(rf"""(?m)^{indent}([\w-]+): *(".*?"|'.*?'|.*?)(?: +#.*)? *$""", body))
            words = re.split(r"\$\{\{.*?\}\}", keys.get("name", "").strip("\"'") or job)  # the name replaces the ID
            matrix = "strategy" in keys and "matrix:" in body and len(words) == 1  # GitHub adds its values to the name
            if any(words):  # a name that is only an expression does not show its check
                yield ".+".join(map(re.escape, words)) + r" \(.+\)" * matrix + " / .+" * ("uses" in keys)


def check_repo(report, hub, repo, check, create_labels):
    """Report the repo's setup items. Return its visibility, or None when the check could not read it."""
    visibility = None
    with report.item(f"{repo} clone"):
        check_clone(hub, repo)
    with report.item(f"{repo} main protection ({check}, strict)", setup=(repo, "protection")):
        protection(repo, check)
    with report.item(f"{repo} squash merges only", setup=(repo, "settings")):
        settings = json.loads(command("gh", "api", f"repos/{repo}"))
        visibility = settings.get("visibility")
        if (settings.get("allow_squash_merge"), settings.get("allow_merge_commit"),
                settings.get("allow_rebase_merge")) != (True, False, False):
            raise MissingRepoSetup(f"Owner command: {shlex.join(merge_settings(repo))}")
    with report.item(f"{repo} issue form on main", setup=(repo, "form")):
        try:
            form = json.loads(command("gh", "api", f"repos/{repo}/contents/.github/ISSUE_TEMPLATE/task.yml?ref=main"))
        except subprocess.CalledProcessError as exc:
            if "(HTTP 404)" in exc.stderr or "repository is empty" in exc.stderr.lower():
                raise MissingRepoSetup(detail(exc)) from exc
            raise
        if form.get("type") != "file":
            raise MissingRepoSetup("expected .github/ISSUE_TEMPLATE/task.yml")
    with report.item(f"{repo} test run on main", setup=(repo, "workflow")):
        query = ('query={ repository(owner: "%s", name: "%s") { object(expression: "refs/heads/main:.github/workflows"'
                 ") { ... on Tree { entries { name object { ... on Blob { text } } } } } } }") % tuple(repo.split("/"))
        texts = command("gh", "api", "graphql", "-f", query, "--jq", "[.data.repository.object.entries[]? | "
                        'select(.name | test("[.]ya?ml$")) | .object.text // empty]')  # GitHub runs no other ending
        if not any(re.fullmatch(pattern, check) for text in json.loads(texts) for pattern in check_names(text)):
            raise MissingRepoSetup(f"no job in .github/workflows reports the check {check!r} for a pull request")
    labels = None
    with report.item(f"{repo} autopilot label list", setup=(repo, "labels")):
        labels = repo_labels(repo)
    if labels is not None:
        for name in LABELS:
            with report.item(f"{repo} label {name}", setup=(repo, "labels")):
                ensure_label(repo, name, labels, create_labels)
    return visibility


def is_kit(repo):
    try:
        return checkout_repo(KIT).casefold() == repo.casefold()
    except ERRORS:
        return False


def check_agent_guide(report, repo):
    """Warn when a worker would start without the repo's agent guide. Codex reads AGENTS.md, and Claude Code reads it
    only through the import in CLAUDE.md. The warning is no setup item, so it changes no exit status."""
    if is_kit(repo):
        return  # checks/stack_check.py keeps agent guides out of the kit.

    def problem(name):
        try:
            text = command("gh", "api", "-H", "Accept: application/vnd.github.raw+json",
                           f"repos/{repo}/contents/{name}?ref=main")
        except ERRORS as exc:
            missing = "HTTP 404" in detail(exc)
            report.unanswered += [f"{repo} agent guide on main, {name}: {detail(exc)}"] * (not missing)
            return f"{name} is missing" if missing else f"could not read {name}: {detail(exc)}"
        lines = [line.strip() for line in text.splitlines()]
        if name == "AGENTS.md" and any(line.startswith("<!-- agent-kit template:") for line in lines):
            return "AGENTS.md still has its template line"
        if name == "CLAUDE.md" and "@AGENTS.md" not in lines:
            return "CLAUDE.md has no line @AGENTS.md"
        return None

    problems = [found for found in map(problem, ("AGENTS.md", "CLAUDE.md")) if found]
    if problems:
        print(f"WARN {repo} agent guide on main: {', '.join(problems)}")


def print_setup_steps(hub, repo, check, missing, public):
    print(f"First setup for {repo}")
    if "settings" in missing:
        print(f"  1. Configure repo settings with {shlex.join(merge_settings(repo))}")
    if {"form", "workflow"} & missing:  # one first PR adds both
        # A public repo runs the code of every PR branch, so no CI_RUNS_ON variable may send its jobs to a
        # self-hosted runner.
        runner = (f"{repo} is public, so set each job's runs-on to ubuntu-latest in the copied workflow. "
                  if public else "")
        print(f"  2. Open a first PR with .github/ISSUE_TEMPLATE/task.yml, a workflow running the {check!r} job, "
              ".github/review-lens.md, CLAUDE.md, and a CONTRIBUTING.md and an AGENTS.md that name the "
              f"{check!r} check. "
              f"Copy missing files from {KIT / 'templates/github'}. "
              "CONTRIBUTING.md, AGENTS.md and CLAUDE.md go at the repository root, not in .github/. "
              "The other files go into .github/. "
              f"{runner}If the repo is empty, initialize main with a README first.")
        print(f"  3. Squash merge the PR when {check!r} is green.")
    if "protection" in missing:
        print(f"  4. Protect main with the strict {check!r} check, require a PR with 0 approvals and enforce admins.")
    if "protection" in missing or "labels" in missing:
        labels = [sys.executable, str(KIT / "workers/new_hub.py"), "--hub", str(hub), "--check", "--create-labels"]
        print(f"  5. Create the labels with {shlex.join(labels)}")


def check_claude_pstack(hub):
    try:
        plugins = json.loads(command("claude", "plugin", "list", "--json", cwd=hub))
        if not isinstance(plugins, list):
            raise ValueError("expected a plugin list")
        for plugin in plugins:
            if not isinstance(plugin, dict) or plugin.get("id") != setup_codex_home.PSTACK:
                continue
            project = plugin.get("projectPath")
            if plugin.get("enabled") is True and (not project or Path(project).resolve() == hub):
                return
        print("WARN Claude Code: pstack is missing or disabled in this hub")
    except ERRORS as exc:
        print(f"WARN Claude Code: could not check pstack: {detail(exc)}")


def check_codex_items(hub, with_skills=True):
    """Warn when a Codex session here would miss its guide, a skill or its command rules. The warning is no setup
    item, so it changes no exit status. It leaves the skills out without with_skills."""
    found = {"missing": [], "different": []}
    try:
        for path, wanted in codex_items(hub).items():
            if (problem := codex_problem(path, wanted)) and (with_skills or path.parent != hub / ".agents/skills"):
                found[problem].append(path.relative_to(hub).as_posix())
        config = read_hub(hub / "hub.toml")
    except ERRORS as exc:
        print(f"WARN Codex in this hub: could not check its files: {detail(exc)}")
        return
    if any(found.values()):
        problems = "; ".join(f"{problem}: {', '.join(paths)}" for problem, paths in found.items() if paths)
        adopt = shlex.join(["python3", str(KIT / "workers/new_hub.py"), "--hub", str(hub), "--adopt", "--repo",
                            next(iter(config["repos"])), *["--kit-owner"] * config["kit_owner"]])
        move = f'cd {shlex.quote(str(hub))} && mv {shlex.join(found["different"])} "$(mktemp -d replaced-XXXXXX)"'
        print(f"WARN Codex in this hub: {problems}. To add a missing item, run: {adopt}" +
              f". It keeps a different one. To replace that one too, first run: {move}" * bool(found["different"]))


def has_codex_home():
    """A bad worker_codex_home setting counts as present, so the readiness check reports it."""
    try:
        return os.path.lexists(setup_codex_home.worker_home())
    except ERRORS:
        return True


def needs_codex_home():
    """The owner's machine always needs both worker homes. A kit user's machine needs the engines that
    /agent-kit:setup saved in setup.json beside the kit, or without that file, a Codex home that exists."""
    if has_owner_hub():
        return True
    answers = KIT.parent / "setup.json"
    engines = json.loads(answers.read_text(encoding="utf-8")).get("engines") if answers.is_file() else None
    return "codex" in engines.split(",") if engines else has_codex_home()


def check_hub(report, hub, create_labels, codex_skills=False):  # with codex_skills, a missing one fails too
    with report.item("gh auth status"):
        command("gh", "auth", "status")
    repos = {}
    with report.item("hub.toml"):
        config = read_hub(hub / "hub.toml")
        repos = config["repos"]
        if Path(config["kit"]).resolve() != KIT:
            raise ValueError(f"use the kit recorded at {config['kit']}")
    with report.item("hub registry"):
        hubs = registered_hubs(KIT)
        missing = [str(h) for h in hubs if not h.is_dir()]
        if hub not in hubs:
            missing.append(f"{hub} not registered")
        if missing:
            raise ValueError(", ".join(missing))
    with report.item("Claude permissions"):
        permission_rules(hub, KIT, registered_hubs(KIT), check=True)
    if hub != KIT.parent:
        if has_owner_hub():
            with report.item(f"kit issue label from:{hub.name}"):
                kit_label(hub, create_labels)
        else:
            print("SKIP kit issue label: this machine has no kit-owner hub. File kit issues without a label, "
                  "and leave kit changes and merges to the kit owner")
    # Report undeclared clones without managing their remote settings.
    declared = {repo_name(repo).lower() for repo in repos}
    for path in checkouts(hub):
        if path.name.lower() not in declared:
            with report.item(f"{path.name} origin"):
                repo = checkout_repo(path)
                if repo_name(repo).lower() != path.name.lower():
                    raise ValueError(f"expected {repo} at {hub / repo_name(repo)}")
                raise ValueError(f"declare {repo} in {hub / 'hub.toml'} before running it")
    public = set()
    for repo, check in repos.items():
        if check_repo(report, hub, repo, check, create_labels) == "public":
            public.add(repo)
        check_agent_guide(report, repo)
    # Builds use either engine (the stack's build row picks the default), and autopilot reviews with
    # Codex by default, so both worker homes must be ready. A kit user who builds with Claude only has no Codex home.
    homes = [("worker Claude home", setup_claude_home)]
    if needs_codex_home():
        homes.append(("worker Codex home", setup_codex_home))
    else:
        print("SKIP worker Codex home: this machine builds with Claude only. Run autopilot with --reviewer claude")
    for name, home in homes:
        with report.item(name):
            home.require_ready_home()
    check_claude_pstack(hub)
    for name, item in (("open items", open_items_hook), ("small kit map", status_line)):
        try:
            item(hub, check=True)
        except (*ERRORS, AttributeError) as exc:  # settings that are no JSON object have no get()
            print(f"WARN {name} in Claude sessions: {detail(exc)}")
    if not links_to(user_skill_link(), NEW_PROJECT):
        print("WARN /new-project: ~/.claude/skills/new-project should link to this kit's skills/new-project "
              "(install with --install-user-skills)")
    for folder, reader in ((".claude/skills", ""), (".agents/skills", " for Codex"))[:1 + codex_skills]:
        for source in skills():
            with report.item(f"skill {source.name}{reader}"):
                if not links_to(link := hub / folder / source.name, source):
                    raise ValueError(f"expected a symlink to {source}" + os.path.lexists(link) * (
                        f". To replace your own item, first run: cd {shlex.quote(str(hub))} && "
                        f'mv {folder}/{source.name} "$(mktemp -d replaced-XXXXXX)"'))
    for link in retired_links(hub / ".claude/skills"):
        with report.item(f"skill {link.name}"):
            raise ValueError(f"kit skill no longer exists at {link.readlink()}")
    with report.item("CLAUDE.md"):
        if not (hub / "CLAUDE.md").is_file():
            raise ValueError(f"missing {hub / 'CLAUDE.md'}. Run new_hub.py with --repo to add it")
    check_codex_items(hub, with_skills=not codex_skills)
    for repo, missing in sorted(report.needs_setup.items()):
        print_setup_steps(hub, repo, repos[repo], missing, repo in public)
    return int(report.failed)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--hub", type=Path)
    target.add_argument("--install-user-skills", action="store_true", help="install /new-project for this user")
    parser.add_argument("--repo", metavar="OWNER/NAME")
    parser.add_argument("--create-repo", action="store_true", help="create and seed a new private repo")
    parser.add_argument("--public", action="store_true", help="make the --create-repo repo public")
    parser.add_argument("--kit-owner", action="store_true")
    parser.add_argument("--adopt", action="store_true", help="add missing items to an existing hub")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--create-labels", action="store_true", help="create missing labels during --check")
    parser.add_argument("--required-check", help="CI check name (default: ci for products, check for agent-kit)")
    daily = parser.add_mutually_exclusive_group()
    daily.add_argument("--install-daily", metavar="HH:MM")
    daily.add_argument("--uninstall-daily", action="store_true")
    args = parser.parse_args(argv)
    install_options = any((args.repo, args.kit_owner, args.adopt, args.dry_run, args.required_check, args.create_repo,
                           args.public))
    if args.install_daily is not None or args.uninstall_daily:
        if args.install_user_skills or install_options or args.check or args.create_labels:
            parser.error("use the daily schedule options with --hub")
        try:
            hub = args.hub.expanduser().resolve() if args.hub else current_hub()
            if hub is None:
                raise ValueError("run this in the kit-owner hub or specify --hub")
            require_hub_context(hub)
            schedule_daily(hub, args.install_daily)
        except ERRORS as exc:
            print(f"new_hub: {detail(exc)}", file=sys.stderr)
            return 1
        return 0
    if not args.hub and not args.install_user_skills:
        parser.error("specify --hub or --install-user-skills")
    if args.install_user_skills and (install_options or args.check or args.create_labels):
        parser.error("use --install-user-skills on its own")
    if args.check and install_options:
        parser.error("use --check with --hub and optionally --create-labels")
    if args.hub and not args.check and (not args.repo or args.create_labels):
        parser.error("installation requires --repo, and --create-labels requires --check")
    if args.public and not args.create_repo:
        parser.error("--public requires --create-repo")
    try:
        if args.install_user_skills:
            install_user_skills()
            return 0
        hub = args.hub.expanduser().resolve()
        if args.check:
            return check_hub(Report(), hub, args.create_labels)
        with registry_lock():
            install(hub, args.repo, args.kit_owner, args.adopt, args.dry_run, args.required_check, args.create_repo,
                    args.public)
    except ERRORS as exc:
        print(f"new_hub: {detail(exc)}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
