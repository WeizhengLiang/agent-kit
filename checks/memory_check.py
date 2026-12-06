"""Audit one Claude Code memory directory and its hub's resume note, without editing either."""

import argparse
import json
import posixpath
import re
import subprocess
from pathlib import Path
from urllib.parse import unquote

INDEX = "MEMORY.md"
INDEX_LINE_LIMIT = 150
RESUME_LIMIT = 100
WIKI = re.compile(r"(?<!\\)\[\[([^\[\]]+)\]\]")
MARKDOWN = re.compile(r"\[[^\]]*\]\(\s*(?:<([^>]+)>|([^\s)]+))(?:\s+[\"'][^\"']*[\"'])?\s*\)")
# Use the same YAML parser as the skills lint. Parse all headers in one process.
PARSE_HEADERS = """
require 'date'
JSON.parse(STDIN.read).each do |file, header|
  begin
    fields = YAML.safe_load(header, permitted_classes: [Date, Time])
    raise 'expected a mapping' unless fields.is_a?(Hash)
    %w[name description type].each do |key|
      raise "expected a nonempty #{key}" unless fields[key].is_a?(String) && !fields[key].strip.empty?
    end
    raise 'unknown memory type' unless %w[user feedback project reference].include?(fields['type'])
  rescue Psych::Exception, RuntimeError => error
    puts "#{file}: bad front matter: #{error.message.lines.first.strip}"
  end
end
"""


def link_targets(line, index):
    """Yield relative topic paths from wiki links, plus Markdown pointers in the index."""
    line = re.sub(r"(`+).*?\1", "", line)
    for match in WIKI.finditer(line):
        path = match[1].split("|", 1)[0].split("#", 1)[0].strip()
        if path:
            yield path if path.endswith(".md") else path + ".md"
    if index:
        for match in MARKDOWN.finditer(line):
            path = unquote((match[1] or match[2]).split("#", 1)[0])
            if path.endswith(".md") and not re.match(r"(?:[a-zA-Z][\w+.-]*:|/)", path):
                yield path


def check_memory(directory):
    notes = {p.relative_to(directory).as_posix(): p for p in sorted(directory.rglob("*.md")) if p.is_file()}
    indexed = set()
    headers = {}
    problems = []
    if INDEX not in notes:
        problems.append(f"{directory / INDEX}: missing index")

    for name, path in notes.items():
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeError) as exc:
            problems.append(f"{name}: {exc}")
            continue
        if name != INDEX:
            if lines[:1] == ["---"] and "---" in lines[1:]:
                end = lines.index("---", 1)
                headers[name] = "\n".join(lines[1:end])
            else:
                problems.append(f"{name}: bad front matter: expected a --- delimited header")
        elif lines[:1] == ["---"]:
            problems.append(f"{INDEX}: bad front matter: the index has no header")

        fence = ""
        for number, line in enumerate(lines, 1):
            if name == INDEX and len(line) > INDEX_LINE_LIMIT:
                problems.append(f"{name}:{number}: {len(line)} characters (limit {INDEX_LINE_LIMIT})")
            marker = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line)
            if fence:
                if marker and marker[1].startswith(fence) and not marker[2].strip():
                    fence = ""
                continue
            if marker:
                fence = marker[1]
                continue
            for target in link_targets(line, name == INDEX):
                relative = posixpath.normpath(posixpath.join(posixpath.dirname(name), target))
                if relative not in notes:
                    problems.append(f"{name}:{number}: missing target {relative}")
                elif name == INDEX:
                    if relative in indexed:
                        problems.append(f"{name}:{number}: duplicate index entry for {relative}")
                    indexed.add(relative)

    if headers:
        parsed = subprocess.run(["ruby", "-ryaml", "-rjson", "-e", PARSE_HEADERS], input=json.dumps(headers),
                                text=True, capture_output=True, check=True)
        problems.extend(parsed.stdout.splitlines())
    for name in sorted(notes.keys() - indexed - {INDEX}):
        problems.append(f"{name}: not indexed in {INDEX}")
    return problems


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--memory-dir", required=True, type=Path, help="this session's memory directory")
    parser.add_argument("--resume", required=True, type=Path, help="the hub's coordinator resume note")
    args = parser.parse_args(argv)
    try:
        problems = check_memory(args.memory_dir)
    except (OSError, subprocess.SubprocessError) as exc:
        problems = [f"could not audit {args.memory_dir}: {exc}"]
    try:
        count = len(args.resume.read_text(encoding="utf-8").splitlines())
        if count > RESUME_LIMIT:
            problems.append(f"{args.resume}: {count} lines (limit {RESUME_LIMIT})")
    except (OSError, UnicodeError) as exc:
        problems.append(str(exc))
    for problem in problems:
        print(problem)
    if problems:
        return 1
    print("OK memory index, topic files and resume note")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
