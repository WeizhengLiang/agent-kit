"""Install a coordinator hub or check its local and GitHub settings."""

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import tomllib
from contextlib import contextmanager
from itertools import chain
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

import setup_codex_home
from autopilot import FIX_LABELS, INVALID_REVIEW_LABELS, LIST_LIMIT

KIT = Path(__file__).resolve().parents[1]
NEW_PROJECT = KIT / "skills/new-project"
LABELS = ("autopilot", "needs-owner", *FIX_LABELS, *INVALID_REVIEW_LABELS)
ERRORS = (OSError, ValueError, subprocess.SubprocessError)


def command(*args, cwd=None):
    return subprocess.run(args, check=True, capture_output=True, text=True, cwd=cwd).stdout


def detail(exc):
    message = exc.stderr if isinstance(exc, subprocess.CalledProcessError) and exc.stderr else str(exc)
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
    origin = command("git", "-C", str(path), "remote", "get-url", "origin").strip()
    url = urlsplit(re.sub(r"^git@github\.com:", "ssh://git@github.com/", origin, flags=re.I))
    if url.hostname != "github.com":
        raise ValueError(f"{path} needs a GitHub origin")
    repo = url.path.strip("/").removesuffix(".git")
    repo_name(repo)
    return repo


def check_clone(hub, repo):
    path = hub / repo_name(repo)
    current = checkout_repo(path)
    if current.casefold() != repo.casefold():
        raise ValueError(f"{path} has origin {current}, expected {repo}")


def skills():
    return sorted(p.parent for p in (KIT / "skills").glob("*/SKILL.md"))


def user_skill_link():
    return Path.home() / ".claude/skills" / NEW_PROJECT.name


def links_to(link, source):
    return link.is_symlink() and link.exists() and link.samefile(source)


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
        if name in names or name in {".git", ".claude", "claude.md", "hub.toml", "notes"}:
            raise ValueError(f"repo name {name!r} conflicts with the hub layout")
        if not isinstance(check, str) or not check.strip() or check.splitlines() != [check]:
            raise ValueError(f"invalid required check for {repo}")
        names.add(name)
    if type(config.get("kit_owner")) is not bool or not isinstance(config.get("kit"), str):
        raise ValueError("hub.toml needs kit and kit_owner")
    return config


def read_hub(path):
    return validate_config(tomllib.loads(path.read_text(encoding="utf-8")))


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
            with TemporaryDirectory(dir=path.parent) as directory:
                staged = Path(directory) / path.name
                staged.write_bytes(updated)
                staged.chmod(path.stat().st_mode)
                staged.replace(path)


def install(hub, repo, kit_owner, adopt, dry, required_check):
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

    checkout = hub / product
    if os.path.lexists(checkout):
        check_clone(hub, repo)

    def prepare_parent(path):
        if not path.parent.resolve().is_relative_to(hub):
            raise ValueError(f"{path.parent} points outside the hub")
        if not dry:
            path.parent.mkdir(parents=True, exist_ok=True)

    def write_missing(path, content):
        if os.path.lexists(path):
            if not path.is_file():
                raise ValueError(f"expected a file at {path}")
            return
        prepare_parent(path)
        print(f"create {path}")
        if not dry:
            with path.open("x", encoding="utf-8") as out:
                out.write(content)

    # Keep the intended clones on disk so a removed checkout still fails --check.
    if not existing:
        lines = [f'kit = {json.dumps(str(KIT), ensure_ascii=False)}',
                 f'kit_owner = {str(kit_owner).lower()}', "", "[repos]"]
        lines.extend(f"{json.dumps(r)} = {json.dumps(c, ensure_ascii=False)}" for r, c in config["repos"].items())
        write_missing(config_path, "\n".join(lines) + "\n")

    if not os.path.lexists(checkout):
        clone = ["gh", "repo", "clone", repo, str(checkout)]
        print(shlex.join(clone))
        if not dry:
            command(*clone)
            check_clone(hub, repo)

    template = KIT / "templates/hub"
    guide_path = hub / "CLAUDE.md"
    repo_list = ", ".join(f"`{name}`" for name in config["repos"])
    if not guide_path.is_symlink() and guide_path.is_file():
        refresh_guide_repos(guide_path, repo_list, dry)
    else:
        guide = (template / "CLAUDE.md").read_text(encoding="utf-8")
        write_missing(guide_path, guide.format(product=product, repos=repo_list, kit=KIT,
                                               kit_owner="yes" if kit_owner else "no"))
    note = Path("notes/coordinator-resume.md")
    write_missing(hub / note, (template / note).read_text(encoding="utf-8"))
    skill_dir = hub / ".claude/skills"
    for source in skills():
        link = skill_dir / source.name
        if not os.path.lexists(link):
            prepare_parent(link)
            print(f"link {link} -> {source}")
            if not dry:
                link.symlink_to(source, target_is_directory=True)

    if adopt:
        for link in skill_dir.glob("coord-*"):
            retired = KIT / "skills" / link.name
            if link.is_symlink() and link.readlink() == retired and not retired.exists():
                prepare_parent(link)
                print(f"remove retired kit link {link}")
                if not dry:
                    link.unlink(missing_ok=True)


class Report:
    def __init__(self):
        self.failed = False

    @contextmanager
    def item(self, name):
        try:
            yield
        except ERRORS as exc:
            print(f"FAIL {name}: {detail(exc)}")
            self.failed = True
        else:
            print(f"OK {name}")


def protection(repo, check):
    endpoint = f"repos/{repo}/branches/main/protection"
    try:
        data = json.loads(command("gh", "api", endpoint))
    except subprocess.CalledProcessError as exc:
        if "branch not protected" not in exc.stderr.lower():
            raise ValueError(f"{detail(exc)}. Owner can verify with: gh api {endpoint}") from exc
        data = None

    status = (data or {}).get("required_status_checks") or {}
    contexts = set(status.get("contexts", []))
    contexts.update(entry["context"] for entry in status.get("checks", []))
    strict = status.get("strict") is True
    if check in contexts and strict:
        return

    # A repo or organization ruleset can also enforce the required check on main.
    endpoint_rules = f"repos/{repo}/rules/branches/main"
    pages = json.loads(command("gh", "api", endpoint_rules, "--paginate", "--slurp"))
    effective = contexts.copy()
    for rule in chain.from_iterable(pages):
        if rule["type"] == "required_status_checks":
            params = rule["parameters"]
            effective.update(entry["context"] for entry in params["required_status_checks"])
            strict = strict or params["strict_required_status_checks_policy"] is True
    if check in effective and strict:
        return

    if data is None:
        create = ["gh", "api", "--method", "PUT", endpoint, "-F", "required_status_checks[strict]=true",
                  "-f", f"required_status_checks[contexts][]={check}", "-F", "enforce_admins=true",
                  "-F", "required_pull_request_reviews[required_approving_review_count]=0", "-F", "restrictions=null"]
        raise ValueError(f"missing strict protection for {check!r}. Owner command: {shlex.join(create)}")
    # Send all existing check bindings when adding one. PATCH leaves other branch settings intact.
    checks = list(status.get("checks", []))
    bound = {entry["context"] for entry in checks}
    checks.extend({"context": name} for name in sorted((contexts | {check}) - bound))
    payload = json.dumps({"strict": True, "checks": checks})
    update = ["gh", "api", "--method", "PATCH", endpoint + "/required_status_checks", "--input", "-"]
    raise ValueError(f"require {check!r} and strict updates. Owner command: "
                     f"printf '%s\\n' {shlex.quote(payload)} | {shlex.join(update)}")


def check_repo(report, hub, repo, check, create_labels):
    with report.item(f"{repo} clone"):
        check_clone(hub, repo)
    with report.item(f"{repo} main protection ({check}, strict)"):
        protection(repo, check)
    with report.item(f"{repo} squash merges only"):
        settings = json.loads(command("gh", "api", f"repos/{repo}"))
        if (settings.get("allow_squash_merge"), settings.get("allow_merge_commit"),
                settings.get("allow_rebase_merge")) != (True, False, False):
            raise ValueError(f"Owner command: gh repo edit {repo} --enable-squash-merge "
                             "--enable-merge-commit=false --enable-rebase-merge=false")
    with report.item(f"{repo} issue form on main"):
        form = json.loads(command("gh", "api", f"repos/{repo}/contents/.github/ISSUE_TEMPLATE/task.yml?ref=main"))
        if form.get("type") != "file":
            raise ValueError("expected .github/ISSUE_TEMPLATE/task.yml")
    labels = None
    with report.item(f"{repo} autopilot label list"):
        labels = {row["name"] for row in json.loads(command(
            "gh", "label", "list", "--repo", repo, "--limit", LIST_LIMIT, "--json", "name"))}
    if labels is not None:
        for name in LABELS:
            with report.item(f"{repo} label {name}"):
                if name not in labels:
                    if not create_labels:
                        raise ValueError("missing (use --create-labels)")
                    command("gh", "label", "create", name, "--repo", repo)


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


def check_hub(hub, create_labels):
    report = Report()
    with report.item("gh auth status"):
        command("gh", "auth", "status")
    repos = {}
    with report.item("hub.toml"):
        config = read_hub(hub / "hub.toml")
        repos = config["repos"]
        if Path(config["kit"]).resolve() != KIT:
            raise ValueError(f"use the kit recorded at {config['kit']}")
    # Check direct clones added since installation, as well as every declared checkout.
    declared = {repo_name(repo).lower() for repo in repos}
    for path in checkouts(hub):
        if path.name.lower() not in declared:
            with report.item(f"{path.name} origin"):
                repo = checkout_repo(path)
                if repo_name(repo).lower() != path.name.lower():
                    raise ValueError(f"expected {repo} at {hub / repo_name(repo)}")
                repos.setdefault(repo, default_check(repo))
    for repo, check in repos.items():
        check_repo(report, hub, repo, check, create_labels)
    with report.item("worker Codex home"):
        setup_codex_home.require_ready_home()
    check_claude_pstack(hub)
    if not links_to(user_skill_link(), NEW_PROJECT):
        print("WARN /new-project: ~/.claude/skills/new-project should link to this kit's skills/new-project "
              "(install with --install-user-skills)")
    skill_dir = hub / ".claude/skills"
    sources = skills()
    for source in sources:
        link = skill_dir / source.name
        with report.item(f"skill {source.name}"):
            if not links_to(link, source):
                raise ValueError(f"expected a symlink to {source}")
    for link in skill_dir.glob("*"):
        if link.is_symlink() and not link.exists():
            target = link.parent / link.readlink()
            if target.parent.resolve() == KIT / "skills" and target not in sources:
                with report.item(f"skill {link.name}"):
                    raise ValueError(f"kit skill no longer exists at {target}")
    with report.item("CLAUDE.md"):
        if not (hub / "CLAUDE.md").is_file():
            raise ValueError(f"missing {hub / 'CLAUDE.md'}")
    return int(report.failed)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--hub", type=Path)
    target.add_argument("--install-user-skills", action="store_true", help="install /new-project for this user")
    parser.add_argument("--repo", metavar="OWNER/NAME")
    parser.add_argument("--kit-owner", action="store_true")
    parser.add_argument("--adopt", action="store_true", help="add missing items to an existing hub")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--create-labels", action="store_true", help="create missing labels during --check")
    parser.add_argument("--required-check", help="CI check name (default: ci for products, check for agent-kit)")
    args = parser.parse_args(argv)
    install_options = any((args.repo, args.kit_owner, args.adopt, args.dry_run, args.required_check))
    if args.install_user_skills and (install_options or args.check or args.create_labels):
        parser.error("use --install-user-skills on its own")
    if args.check and install_options:
        parser.error("use --check with --hub and optionally --create-labels")
    if args.hub and not args.check and (not args.repo or args.create_labels):
        parser.error("installation requires --repo, and --create-labels requires --check")
    try:
        if args.install_user_skills:
            install_user_skills()
            return 0
        hub = args.hub.expanduser().resolve()
        if args.check:
            return check_hub(hub, args.create_labels)
        install(hub, args.repo, args.kit_owner, args.adopt, args.dry_run, args.required_check)
    except ERRORS as exc:
        print(f"new_hub: {detail(exc)}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
