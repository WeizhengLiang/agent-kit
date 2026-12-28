"""Print a Markdown list of the kit's commands: slash commands, work to ask for in plain words, and scripts.

Each row comes from the command's own file: the front matter of a skill or plugin command, or a script's docstring.
The help reads these files as text. It imports and runs none of them, so it shares no code with the other scripts.
"""

import argparse
import ast
import re
import shlex
import sys
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
USER_SKILL = "new-project"  # new_hub.py --install-user-skills links this skill for all of the user's sessions
NO_DESCRIPTION = "no description"


def front_matter(path):
    """The one-line fields of the file's YAML front matter, as plain text. The owner's python3 may have no PyYAML."""
    front = re.match(r"---[ \t]*\n(.*?)^---[ \t]*$", path.read_text(encoding="utf-8"), re.S | re.M)
    return dict(re.findall(r"^([\w-]+): *(.*)$", front[1] if front else "", re.M))


def commands():
    """The rows of the slash commands, and of the skills that have none."""
    slash, plain = {}, {}
    for path in KIT.glob("skills/*/SKILL.md"):
        name, fields = path.parent.name, front_matter(path)
        if fields.get("user-invocable", "").lower() == "false":
            plain[name] = fields
        else:
            slash[f"/{name}"] = fields, "user skill" if name == USER_SKILL else "hub skill"
    for path in KIT.glob("plugin/commands/*.md"):
        slash[f"/agent-kit:{path.stem}"] = front_matter(path), "plugin"

    def usage(name, fields):
        hint = fields.get("argument-hint", "").strip('"')  # YAML needs the quotes around a [
        return f"`{f'{name} {hint}'.strip()}`"

    def description(fields):
        return fields.get("description") or NO_DESCRIPTION

    return ([(usage(name, fields), description(fields), source) for name, (fields, source) in sorted(slash.items())],
            [(name, description(fields)) for name, fields in sorted(plain.items())])


def scripts():
    rows = []
    for path in sorted([*KIT.glob("workers/*.py"), *KIT.glob("checks/*.py")]):
        if path.name.startswith("test_"):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), str(path))
        if any(isinstance(node, ast.If) and ast.unparse(node.test) == "__name__ == '__main__'" for node in tree.body):
            summary = (ast.get_docstring(tree) or "").partition("\n")[0]
            rows.append((f"`python3 {shlex.quote(str(path))}`", summary or NO_DESCRIPTION))
    return rows


def table(head, rows):
    def line(cells):
        return f"| {' | '.join(' '.join(cell.split()).replace('|', chr(92) + '|') for cell in cells)} |"
    return [line(head), line(["---"] * len(head)), *map(line, rows)]


def kit_help():
    slash, plain = commands()
    return "\n".join([
        "### Slash commands", "",
        *table(("Command", "What it does", "From"), slash), "",
        "### Plain words", "",
        "Claude starts these skills when you ask for the work in plain words.", "",
        *table(("Skill", "What it does"), plain), "",
        "### Scripts", "",
        *table(("Command", "What it does"), scripts()), "",
        "Add `--help` after a script to see its options.",
    ])


def main(argv=None):
    argparse.ArgumentParser(description=__doc__).parse_args(argv)
    try:
        output = kit_help()
    except (OSError, SyntaxError, ValueError) as exc:
        print(f"kit_help: {exc}", file=sys.stderr)
        return 1
    print(output)
    return 0


if __name__ == "__main__":
    sys.exit(main())
