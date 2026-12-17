"""Set up a project hub from the Claude session's start folder."""

import argparse
import subprocess
import sys
import tomllib
from pathlib import Path


def hubs_folder(kit):
    """The kit owner keeps hubs beside the kit-owner hub. A kit user keeps them beside the hubs that setup registered."""
    registry = kit.parent / "hubs.toml"
    if not (kit.parent / "hub.toml").is_file() and registry.is_file():
        hubs = tomllib.loads(registry.read_text(encoding="utf-8")).get("hubs")
        if hubs:
            return Path(hubs[0]).parent
    return kit.parent.parent


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", metavar="OWNER/NAME")
    parser.add_argument("folder", nargs="?", type=Path)
    parser.add_argument("--create-repo", action="store_true")
    parser.add_argument("--public", action="store_true")
    parser.add_argument("--adopt", action="store_true")
    parser.add_argument("--kit-owner", action="store_true")
    parser.add_argument("--required-check")
    args = parser.parse_args()

    kit = Path(__file__).resolve().parents[2]
    start = Path.cwd()
    if args.folder is not None:
        hub = args.folder.expanduser().resolve()
    elif any(start.iterdir()):
        hub = hubs_folder(kit) / args.repo.rsplit("/", 1)[-1]
    else:
        hub = start

    worker = [sys.executable, str(kit / "workers/new_hub.py"), "--hub", str(hub)]
    install = [*worker, "--repo", args.repo]
    if args.create_repo:
        install.append("--create-repo")
    if args.public:
        install.append("--public")
    if args.adopt:
        install.append("--adopt")
    if args.kit_owner:
        install.append("--kit-owner")
    if args.required_check is not None:
        install.extend(["--required-check", args.required_check])
    result = subprocess.run(install, stdout=subprocess.DEVNULL)
    if result.returncode:
        return result.returncode

    result = subprocess.run([*worker, "--check"], stdout=subprocess.PIPE, text=True)
    if hub.resolve() == start:
        print(f"Restart `claude` in `{start}` to load the hub skills.")
    else:
        print(f"Start `claude` in `{hub}`.")
    for line in result.stdout.splitlines():
        if not line.startswith(("OK ", "WARN ", "SKIP ")):
            print(line)
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())
