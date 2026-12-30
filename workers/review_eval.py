"""Measure what the autopilot reviewer catches: review changes with planted flaws and clean changes, and count.

A product repository keeps each case in .github/review-cases/<id>/, with synthetic data only:

  case.toml     title, issue (the issue body that the reviewer gets), expect ("changes" for a planted flaw, "approve"
                for a clean control), checks (the lens check ids that the flaw breaks, can be empty), optional keywords
                and optional base (the full id of the commit on main that the patch applies to)
  change.patch  the change, which git apply applies to base or, without it, to main

Usage: review_eval.py --repo CHECKOUT [--reviewer codex|claude] [--case ID]

The cases come from the checkout's files, which the eval reads before the first review. It reads them only as real
folders and regular files inside the checkout: a symlink, FIFO or device file as a case folder, case.toml or
change.patch makes that case an error, and the eval reads nothing from it. Each case gets a clone of main
like autopilot's review clone, with its patch committed on a local branch. The clone's files leave out the cases, which
name what the reviewer should find, but git in the clone can still show them from main. The reviewer gets autopilot's
review command and prompt, with the lens on main, in a run slot. Every case reviews against the main that the first
case's clone read. A case's branch starts at its base, so the reviewer's diff from main shows only the patch.
The eval makes no GitHub write: no label, comment, push or PR. Its clones of main are its only reads
from GitHub, and git prepares them with every hook off that Git's settings name for them. The eval ignores a repository
that the environment names, such as GIT_DIR in a Git hook.

A flaw case is caught when the verdict requests changes or, in shadow mode, when a note cites one of its check ids. A
finding or a note must also show the flaw: cite one of its check ids or, for a case without check ids, contain one of
its keywords in any letter case. A finding or a note cites a check when it starts with the check id and a colon, after
optional list markup and a priority tag such as [P1]. A pair of Markdown emphasis or code marks can wrap the id. Each
list item at the start of a line cites as a finding of its own, as each of Codex's native comments, which autopilot
keeps in one finding, but not one in a fenced code block, which shows an example such as a diff. A line reference
elsewhere, such as [L1](resume.md#L1), cites no check. Without a lens, a finding can be an object, whose texts count
and whose field names do not, and a list of text notes still counts. A control case is a false alarm when the verdict
requests changes. A case without a valid verdict is an error and counts in neither total. Its error names a command
that timed out by its step.

Git's diagnostics can show origin's URL, also through a reviewer. So the eval reads that URL once, before anything
parses it or any Git command gets it, checks with it that origin is the checkout's repository in the hub, as new_hub
does, and every clone reads that URL. It reads no push URL: it pushes nothing. The eval stops, and names no URL, when
origin has more than one URL, or when the URL could carry a credential: when it has user information, such as in
https://user:token@host/, other than SSH's user git in ssh://git@host/... or git@host:owner/repo.git, or more than a
host and a port before its path; when its path is more than owner/repo, such as with a query or a fragment; when it is
neither an https:// or ssh:// URL nor git@host:owner/repo.git, such as //user:token@host/...; or when it holds
whitespace, a control character or a character other than ASCII, such as a fullwidth @. It also stops, before git clone
gets the URL, when Git's settings for a clone, such as url.<base>.insteadOf, would give it another URL, and, without
Git's error output, which can show the URL, when Git cannot read the URL, such as with transfer.credentialsInUrl=die.
Each clone names its remote origin, whatever clone.defaultRemoteName says. As a second guard, the report and the errors
hide the user information of each URL, also in what the reviewer returns.

It prints `caught X/Y, false alarms A/B` and a line for each lens check id, which counts the catches that cite that
check, and stores the report in <repo>-wt/logs/review-eval-<date>.json. review_grade.py summary and the daily report
show the latest one.
"""
import argparse
import io
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

from autopilot_github import ERRORS, run
from autopilot_job import clone_main
import autopilot_review
import new_hub
from new_hub import detail, worktree_root
import review_grade
import run_workers as launcher

CASES = ".github/review-cases"
FIELDS = ("title", "issue", "expect", "checks", "keywords", "base")
CHECK_ID = re.compile(r"L[1-9]\d*")
COMMIT_ID = re.compile(r"[0-9a-f]{40}")
# The reviewer has no GitHub access, so the issue number in its prompt and branch names no real issue.
NUMBER = 1
# githooks(5)'s events.
HOOK_EVENTS = (
    "applypatch-msg", "pre-applypatch", "post-applypatch", "pre-commit", "pre-merge-commit", "prepare-commit-msg",
    "commit-msg", "post-commit", "pre-rebase", "post-checkout", "post-merge", "pre-push", "pre-receive", "update",
    "proc-receive", "post-receive", "post-update", "reference-transaction", "push-to-checkout", "pre-auto-gc",
    "post-rewrite", "sendemail-validate", "fsmonitor-watchman", "p4-changelist", "p4-prepare-changelist",
    "p4-post-changelist", "p4-pre-submit", "post-index-change")
# Git with its hooks off, for the clones that the eval prepares in the coordinator's environment, before a run slot
# takes the GitHub login away: a hook there could publish what it commits. --no-verify leaves hooks such as
# post-checkout, post-commit and reference-transaction on. The owner's settings can name hooks in core.hooksPath, and as
# hook.<name>.command. From Git 2.56, hook.<event>.enabled=false turns those off, but Git 2.54 turns them off only by
# their names: hooks_off() adds those. core.fsmonitor can name a hook as well.
GIT = ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
       *(arg for event in HOOK_EVENTS for arg in ("-c", f"hook.{event}.enabled=false"))]
# The settings that define a hook named <name>.
HOOK_SETTING = r"^hook\..+\.(command|event)$"
# The commit of a case's patch in its clone. The owner's settings can ask for a signing key that it needs not.
COMMIT = ["-c", "user.name=agent-kit", "-c", "user.email=agent-kit@localhost", "-c", "commit.gpgsign=false",
          "commit", "--quiet", "--no-verify"]
# The variables of the environment that name Git's repository, but not its settings, which are the owner's.
SETTINGS_FROM_THE_ENVIRONMENT = {"GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT"}
# The start of a finding or note that cites a lens check, as the lens prompt asks: the check id and a colon, after
# optional list markup and a priority tag such as [P1]. A pair of Markdown emphasis or code marks can wrap the id, with
# the colon inside or after them, as **L1:** or `L1`:.
CITATION = re.compile(rf"\s*(?:(?:[-*+]|\d+[.)])[ \t]+)?(?:\[P\d+\][ \t]*)?(?P<mark>\*{{1,3}}|_{{1,3}}|`)?"
                      rf"(?P<check>{CHECK_ID.pattern})(?(mark)(?:(?P=mark):|:(?P=mark))|:)")
# A list item's marker, after its indentation, and the end of the line or the spaces or tabs before the item's text. An
# ordered list item's number has one to nine digits. A list item at the start of a line is a comment of its own, as each
# of Codex's native comments, which autopilot keeps in one finding. A comment's body is indented.
LIST_ITEM = re.compile(r"[ \t]*(?P<marker>[-*+]|[0-9]{1,9}[.)])(?:[ \t]+|$)")
# A fence of a fenced code block, after any indentation: three or more backticks or tildes, and an opening fence's info
# string.
FENCE = re.compile(r"[ \t]*(?P<marks>`{3,}|~{3,})(?P<info>.*)")
# An ATX heading, after any indentation: one to six #, then the end of the line or a space or a tab.
HEADING = re.compile(r"[ \t]*#{1,6}(?:[ \t]|$)")
# The marks of a thematic break: three or more of one of them, with only spaces among and after them, such as - - -,
# which is no list item.
BREAK_MARKS = ("-", "*", "_")
# A Setext heading's underline, after any indentation: one or more =, or one or more -, and only spaces and tabs after
# them. After a paragraph's line it makes the paragraph a heading, also as a single -, which no list item can be there.
SETEXT_UNDERLINE = re.compile(r"[ \t]*(?:=+|-+)[ \t]*")
# The spaces at the start of a line's text, whose tabs are spaces by then.
SPACES = re.compile(" *")
# Each kind of HTML block, as CommonMark numbers them from 1 to 7: how it starts, after any indentation, and what ends
# it on a line, also on its first, or None where a blank line ends it. The last kind, a lone tag, does not interrupt a
# paragraph in the containers that its line matches. An HTML block holds no other block.
HTML_TAG = r"[A-Za-z][A-Za-z0-9-]*"
HTML_ATTRIBUTE = r"""\s+[A-Za-z_:][A-Za-z0-9_.:-]*(?:\s*=\s*(?:[^"'=<>`\x00-\x20]+|'[^']*'|"[^"]*"))?"""
HTML_BLOCK_TAGS = ("address|article|aside|base|basefont|blockquote|body|caption|center|col|colgroup|dd|details|dialog|"
                   "dir|div|dl|dt|fieldset|figcaption|figure|footer|form|frame|frameset|h[1-6]|head|header|hr|html|"
                   "iframe|legend|li|link|main|menu|menuitem|nav|noframes|ol|optgroup|option|p|param|search|section|"
                   "summary|table|tbody|td|tfoot|th|thead|title|tr|track|ul")
HTML_BLOCKS = [(re.compile(rf"[ \t]*{start}", re.IGNORECASE), end and re.compile(end, re.IGNORECASE))
               for start, end in (
    (r"<(?:script|pre|textarea|style)(?:\s|>|$)", r"</(?:script|pre|textarea|style)>"),
    (r"<!--", r"-->"),
    (r"<\?", r"\?>"),
    (r"<![A-Za-z]", r">"),
    (r"<!\[CDATA\[", r"\]\]>"),
    (rf"</?(?:{HTML_BLOCK_TAGS})(?:\s|/?>|$)", None),
    (rf"(?:<{HTML_TAG}(?:{HTML_ATTRIBUTE})*\s*/?>|</{HTML_TAG}\s*>)\s*$", None),
)]
# The open block of lines in the innermost container: a paragraph, an indented code block, and as ("fence", its marks)
# a fenced code block, and as ("html", what ends it) an HTML block.
PARAGRAPH, CODE = ("paragraph", None), ("code", None)
# A line's end, as Markdown reads it: a line feed, a carriage return, or a carriage return and a line feed.
LINE_END = re.compile(r"(\r\n?|\n)")
# A URL's user information, such as the user and token in https://user:token@host/, which can be a credential. The
# search starts at each :// whatever the scheme before it, so it reads a long word of Git's diagnostics only once.
USER_INFO = re.compile(r"://[^/?#\s]+@")
# The forms of origin's URL that the eval clones. A URL's scheme can be in any letter case. Its authority, which holds
# its user information, runs to the first /, ? or #, as Git reads it, and its path, query and fragment follow.
URL_FORM = re.compile(r"(?P<scheme>(?i:https|ssh))://(?P<authority>[^/?#]*)(?P<path>.*)")
# A host's name: letters, digits, dots and hyphens.
HOST = r"[A-Za-z0-9.-]+"
# The only authority of a URL that the eval clones: a host and an optional port, after SSH's only user information that
# the eval accepts, the user git without a password.
AUTHORITY = re.compile(rf"(?P<user>git@)?{HOST}(?::\d+)?")
# SSH's git@host:owner/repo.git. Git reads it as SSH when no / comes before the first colon, which ends the host.
SCP_FORM = re.compile(rf"git@{HOST}:(?P<path>.*)")
# The only path of origin's URL that the eval clones: a repository's owner and name, as new_hub's repo_name() takes
# them, and nothing more. A query or a fragment, after a ? or a #, or more path can hold a credential, which
# new_hub.github_repo() leaves out of the repository that it checks. A URL's path starts with a / and can end with one.
REPOSITORY = r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+"
URL_PATH = re.compile(rf"/{REPOSITORY}/?")
SCP_PATH = re.compile(REPOSITORY)
# A character other than visible ASCII: whitespace or a control character, where a search for user information can
# stop, or a character outside ASCII, such as a fullwidth @ or colon, which urlsplit() reads as @ or a colon.
NOT_VISIBLE_ASCII = re.compile(r"[^!-~]")


def leave_the_callers_repository():
    """Drop the variables that name a repository for Git, such as GIT_DIR and GIT_INDEX_FILE, which a Git hook gets for
    its own repository. They outrank a command's folder, so the eval's Git commands and the reviewer's would read and
    write that repository in place of the checkout and the clones. Git drops the same ones for a submodule."""
    for name in set(run(["git", "rev-parse", "--local-env-vars"]).stdout.split()) - SETTINGS_FROM_THE_ENVIRONMENT:
        os.environ.pop(name, None)


def hook_names(folder):
    """The names of the hooks that Git's settings in folder define as hook.<name>.command or hook.<name>.event."""
    found = run([*GIT, "config", "-z", "--get-regexp", HOOK_SETTING], cwd=folder, check=False)
    if found.returncode == 1 and not found.stdout:  # no such setting
        return set()
    found.check_returncode()
    keys = (entry.split("\n", 1)[0] for entry in found.stdout.split("\0") if entry)
    return {key.removeprefix("hook.").rpartition(".")[0] for key in keys}


def hooks_off(names):
    """GIT, which also turns off each hook of names by its name."""
    for name in sorted(names):
        if "=" in name:  # git -c would read the name up to the =
            raise ValueError(f"cannot turn off the Git hook {name!r}, whose name holds =")
    return [*GIT, *(arg for name in sorted(names) for arg in ("-c", f"hook.{name}.enabled=false"))]


class UnsafeOrigin(ValueError):
    """origin's URL could carry a credential. Every case clones origin, so it stops the eval."""


def check_origin(origin):
    """Raise UnsafeOrigin, without the URL, when origin's URL could carry a credential, which Git's diagnostics could
    show: new_hub's check of origin passes such URLs, or shows them in its error. Whitespace or a control character can
    end the search for user information, and urlsplit() reads a character outside ASCII, such as a fullwidth @, as one
    of ASCII. A URL without the scheme https or ssh, such as //user:token@host/, can hold user information that
    USER_INFO does not find. So the eval takes only a host and a port as a URL's authority, where user information
    goes, after SSH's only user, git, which is no credential. A query, a fragment or more path than owner/repo can hold
    a credential too, so the eval takes only owner/repo as the path."""
    if NOT_VISIBLE_ASCII.search(origin):
        raise UnsafeOrigin("origin's URL holds whitespace, a control character or a character other than ASCII, so the "
                           "eval cannot tell whether it holds a credential")
    url, scp = URL_FORM.match(origin), SCP_FORM.match(origin)
    if not (url or scp):
        raise UnsafeOrigin("origin's URL is neither an https:// or ssh:// URL nor git@host:owner/repo.git, so the eval "
                           "cannot tell whether it holds a credential")
    authority = url and AUTHORITY.fullmatch(url["authority"])
    if url and not (authority and (not authority["user"] or url["scheme"].lower() == "ssh")):
        raise UnsafeOrigin("origin's URL has user information, which can be a credential, or more than a host and a "
                           "port before its path: only an SSH URL can name a user, and only the user git")
    if not (URL_PATH if url else SCP_PATH).fullmatch((url or scp)["path"]):
        raise UnsafeOrigin("origin's URL has another path than owner/repo, such as one with a query or a fragment, "
                           "which can hold a credential")


def origin_urls(folder, *options):
    """What git remote get-url shows for origin in folder, as bytes. Raise UnsafeOrigin, without Git's error output,
    when Git fails: with transfer.credentialsInUrl=die, Git refuses a URL with a password, and its error shows the URL
    with only the password hidden."""
    try:
        return run([*GIT, "remote", "get-url", *options, "origin"], cwd=folder, text=False).stdout
    except subprocess.CalledProcessError as exc:
        raise UnsafeOrigin(f"the eval cannot read origin's URL: git remote get-url failed with exit status "
                           f"{exc.returncode}. Git's error output, which can show the URL, is left out") from None


def origin_url(repo):
    """origin's URL in the checkout repo, which the eval reads once, before anything parses it or any Git command gets
    it, for its check of the checkout and every clone. Git can give origin more than one URL, and git remote get-url
    shows only the first without --all. So the read takes every URL. Raise UnsafeOrigin when origin has more than one,
    or when its URL could carry a credential. Git shows each URL on a line of its own, so a URL with a line break shows
    as two. Only the newline that ends Git's output goes: a space or a tab at either end is the URL's. Text mode would
    read a carriage return as a newline."""
    origin = origin_urls(repo, "--all").removesuffix(b"\n")
    if b"\n" in origin:
        raise UnsafeOrigin("origin has more than one URL, or a URL with a line break, so the eval cannot tell which "
                           "URL Git reads")
    origin = origin.decode(errors="replace")  # a byte that is not UTF-8 reads as U+FFFD, which check_origin refuses
    check_origin(origin)
    return origin


def owned_checkout(target):
    """The GitHub repository, the checkout and origin's URL of target, a checkout in the caller's hub, after the checks
    of new_hub's owned_repo(). owned_repo() reads origin's URL, and each push URL, and parses them before the eval's
    check: urlsplit()'s error can show a credential, such as one before a fullwidth colon, and the URL that a later read
    gets can differ from the one checked. So this makes owned_repo()'s checks with the URL that origin_url() reads once
    and checks first. It reads no push URL, which can hold a credential too: the eval pushes nothing."""
    hub = new_hub.current_hub()
    if hub is None:
        raise ValueError(f"no hub.toml above {Path.cwd()}")
    config = new_hub.read_hub(hub / "hub.toml")
    kit = Path(config["kit"])
    if kit != new_hub.KIT:
        raise ValueError(f"{hub} must use the shared kit at {new_hub.KIT}")
    hubs = new_hub.registered_hubs(kit)
    if hub not in hubs:
        raise ValueError(f"{hub} is missing from {kit.parent / 'hubs.toml'}")
    owners = new_hub.other_repositories(hub, hubs)
    path = target.resolve()
    slug = next((r for r in config["repos"] if hub / new_hub.repo_name(r) == path), None)
    if slug is None:
        for other in hubs:
            if other != hub and path.parent == other:
                raise ValueError(f"{path} belongs to hub {other}")
        raise ValueError(f"{target} is not listed by hub {hub}; no registered owner found")
    if slug.casefold() in owners:
        raise ValueError(f"{slug} is also listed by hub {owners[slug.casefold()]}")
    checkout = hub / new_hub.repo_name(slug)
    if config["kit_owner"] and checkout != new_hub.require_owner(hub, config):
        raise ValueError(f"production runs only the kit at {kit}")
    if (not config["kit_owner"] and checkout.name == kit.name
            and slug.casefold() == new_hub.checkout_repo(kit).casefold()):
        raise ValueError(f"{slug} belongs to hub {kit.parent}" if new_hub.has_owner_hub()
                         else f"{slug} is the shared kit. Only the kit owner changes it")
    # new_hub's check_clone(), with origin's URL that origin_url() checks before github_repo() parses it.
    if checkout.is_symlink():
        raise ValueError(f"{checkout} must be the hub checkout")
    if not (checkout / ".git").exists():
        raise ValueError(f"missing clone at {checkout}")
    origin = origin_url(checkout)
    current = new_hub.github_repo(origin)
    if current.casefold() != slug.casefold():
        raise ValueError(f"{checkout} has origin {current}, expected {slug}")
    return slug, checkout, origin


def require_origin(folder, origin):
    """Raise UnsafeOrigin unless Git's settings in folder, a clone or its stand-in, give its remote origin only origin's
    URL, which the eval read and checked. git clone writes that URL as the clone's origin, and Git applies a setting
    such as url.<base>.insteadOf to it again, for git clone too. A file that the settings include only for the clone's
    folder or branch can also hold such a setting, or another URL for origin, which comes first."""
    if origin_urls(folder, "--all") != f"{origin}\n".encode():
        raise UnsafeOrigin("Git's settings give the clone another URL than origin's, which the eval read and checked, "
                           "so the eval cannot tell whether that URL holds a credential")


def clone_settings(repo, wt, branches, origin):
    """The names of the hooks that Git's settings define for git clone of origin into wt and for the clone on each of
    the branches: those of the checkout, where git clone runs, and those of the clone, whose settings can include a
    file only for its folder, for its branch or for its origin's URL. git clone, and git init, run reference-transaction
    hooks. So the clone's names come from a stand-in for it, which no Git command makes, and which goes before the
    clone comes. Raise UnsafeOrigin, before git clone gets origin's URL, when the clone's settings would give it
    another URL: see require_origin()."""
    stand_in = wt / ".git"
    try:
        for folder in ("objects", "refs"):
            (stand_in / folder).mkdir(parents=True)
        run([*GIT, "config", "--file", str(stand_in / "config"), "remote.origin.url", origin], cwd=wt.parent)
        names = hook_names(repo)
        for branch in branches:
            (stand_in / "HEAD").write_text(f"ref: refs/heads/{branch}\n", encoding="utf-8")
            names |= hook_names(wt)
            require_origin(wt, origin)
        return names
    finally:
        shutil.rmtree(wt, ignore_errors=True)


def require_hooks_off(wt, names):
    """Raise when Git's settings in the clone wt name a hook that is not one of names: it could have run."""
    late = hook_names(wt) - names
    if late:
        raise RuntimeError("Git's settings name hooks for the clone that were not off while the eval prepared it: "
                           + ", ".join(sorted(late)))


def load_case(cases, case_id):
    """The case case_id in the open folder cases, or raise ValueError with each error found."""
    try:
        fd = cases.open(case_id, os.O_RDONLY | os.O_DIRECTORY)
    except NotADirectoryError:  # such as a FIFO or a device file
        raise ValueError(f"{cases.path / case_id} is not a folder") from None
    try:
        return read_case(review_grade.Folder(fd, cases.path / case_id))
    finally:
        os.close(fd)


def read_case(folder):
    """The case in the open folder, from its regular files case.toml and change.patch."""
    path = folder.path / "case.toml"
    try:
        case = tomllib.loads(folder.read(path.name))
    except (OSError, ValueError) as exc:  # TOMLDecodeError and UnicodeDecodeError are ValueErrors
        raise ValueError(f"cannot read {path}: {exc}") from exc
    case.setdefault("keywords", [])
    errors = [f"unknown field {key}" for key in case if key not in FIELDS]
    errors += [f"{key} must be text that is not blank" for key in ("title", "issue")
               if not isinstance(case.get(key), str) or not case[key].strip()]
    if case.get("expect") not in ("changes", "approve"):
        errors.append('expect must be "changes" or "approve"')
    checks, keywords = case.get("checks"), case["keywords"]
    if not isinstance(checks, list) or not all(isinstance(c, str) and CHECK_ID.fullmatch(c) for c in checks):
        errors.append("checks must be a list of lens check ids such as L1")
    elif not isinstance(keywords, list) or not all(isinstance(word, str) and word.strip() for word in keywords):
        errors.append("keywords must be a list of texts that are not blank")
    elif case.get("expect") == "changes" and not (checks or keywords):
        errors.append("a flaw case needs checks or keywords that a finding or note must show")
    elif case.get("expect") == "approve" and (checks or keywords):
        errors.append("a control case has no flaw, so it takes no checks or keywords")
    if "base" in case and not (isinstance(case["base"], str) and COMMIT_ID.fullmatch(case["base"])):
        errors.append("base must be the full id of a commit on main")
    # The patch goes with the issue and the expectations that the eval reads now, also when the file changes later.
    patch, why = b"", "missing or empty"
    try:
        with os.fdopen(folder.file("change.patch", os.O_RDONLY), "rb") as file:
            patch = file.read()
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as exc:  # such as a symlink, a FIFO or a folder
        why = f"unreadable: {exc}"
    if not patch:
        errors.append(f"change.patch is {why}")
    if errors:
        raise ValueError("; ".join(errors))
    return {"id": folder.path.name, **case, "patch": patch}


def load_cases(repo, only=None):
    """The checkout's cases by id, or only the case only. Raise ValueError with each error of each case, before any
    review spends a run.

    Each folder from the root to a case's files opens without following a symlink, which could lead out of the
    repository, and only regular files are read: a read of a FIFO or a device file could block or never end. So each
    entry of the cases folder that is not a regular file is a case, and one that is not a real folder is an error. The
    checkout's path stays as owned_checkout() checked it: a symlink that replaced the checkout or a folder above it
    since then stops the eval."""
    folder = Path(repo) / CASES
    try:
        with review_grade.walk(folder) as at:
            ids = sorted(name for name in os.listdir(at.fd)
                         if (entry := at.entry(name)) and not stat.S_ISREG(entry.st_mode))
            if not ids:
                raise ValueError(f"{folder} holds no cases")
            if only is not None:
                if only not in ids:
                    raise ValueError(f"no case {only!r} in {folder}")
                ids = [only]
            cases, errors = [], []
            for case_id in ids:
                try:
                    cases.append(load_case(at, case_id))
                except (OSError, ValueError) as exc:
                    errors.append(f"{case_id}: {exc}")
    except FileNotFoundError:
        raise ValueError(f"{folder} holds no cases") from None
    if errors:
        raise ValueError("; ".join(errors))
    return cases


def indentation(line, at):
    """How many spaces line holds from at. Its tabs are spaces by then, each to the next multiple of four columns."""
    return SPACES.match(line, at).end() - at


def interrupts(line, listed):
    """Whether the list item whose marker listed found in line can interrupt a paragraph, as Markdown reads it: only
    with text on its first line and, for an ordered list item, only with the number 1."""
    marker = listed["marker"]
    return bool(line[listed.end():].strip()) and (marker in ("-", "*", "+") or marker[:-1].lstrip("0") == "1")


def opening(line, start):
    """The fence at start in line, if it opens a fenced code block: backticks in the info string of a fence of backticks
    make no fence."""
    found = FENCE.match(line, start)
    return found if found and not (found["marks"][0] == "`" and "`" in found["info"]) else None


def block_start(line, at, paragraph, own, breaks):
    """The block that starts in line from at, as CommonMark reads it, if any: ("quote", where its text starts),
    ("item", (where its marker starts, how far its text is indented from at, where its text starts)), or ("leaf", the
    block of lines that it leaves open, if any). paragraph tells whether a paragraph goes on in the line unless a block
    starts, and own whether that paragraph is in each container that the line goes on in. A thematic break can start
    only from breaks."""
    indent = indentation(line, at)
    start = at + indent
    if start == len(line) or indent > 3 and paragraph:
        return None  # a blank line, or the paragraph's next line
    if indent > 3:
        return "leaf", CODE
    if line[start] == ">":
        return "quote", start + 1 + line.startswith(" ", start + 1)
    if found := opening(line, start):
        return "leaf", ("fence", found["marks"])
    for kind, (begins, ends) in enumerate(HTML_BLOCKS, 1):
        if begins.match(line, start) and not (own and kind == len(HTML_BLOCKS)):
            return "leaf", None if ends and ends.search(line, at) else ("html", ends)
    if (HEADING.match(line, start) or own and SETEXT_UNDERLINE.fullmatch(line, start)
            or start >= breaks and line.count(line[start], start) >= 3):
        return "leaf", None
    listed = LIST_ITEM.match(line, start)
    if not listed or own and not interrupts(line, listed):
        return None
    marker, text = listed.end("marker"), listed.end()
    if text == len(line) or text - marker > 4:
        # Without text, or with an indented code block's, the item's text starts one column after the marker.
        return "item", (start, marker + 1 - at, min(text, marker + 1))
    return "item", (start, text - at, text)


def comment_starts(text):
    """Where the comments of a finding or a note start: at its start, and at each list item at the start of a line.
    Such a list item is a comment of its own, as each of Codex's native comments, whose body is indented. A list item
    elsewhere starts no comment: in another list item or a block quote, in a fenced or indented code block that shows
    an example, such as a diff, in an HTML block, or as a paragraph's next line.

    The blocks are read as GitHub's cmark-gfm reads them. A line goes on in each open container, a block quote or a list
    item, that it matches. A block quote's line starts with a >. A list item's line is indented as far as the item's
    text, or is blank after a block in the item. Then the line can start blocks, each indented by up to three spaces: a
    block quote, a fenced code block, an HTML block, a heading, a thematic break or a list item. Four spaces start an
    indented code block. A line of only = or - after a paragraph's line in the same containers makes the paragraph a
    Setext heading. A list item interrupts such a paragraph only with text, and an ordered one only with the number 1. A
    lone HTML tag does not interrupt it. A line that starts no block goes on in the open block of the containers that it
    matches, such as a paragraph or a fenced code block. A line that misses a container continues the open paragraph, if
    any, which keeps its containers. Else the containers that the line misses end. A line ends with a line feed, a
    carriage return, or both."""
    starts, end = [0], 0
    containers = []  # each open block quote, as None, and list item, as [its text's indentation, whether it has text]
    leaf = None  # the open block of lines in the innermost container
    parts = LINE_END.split(text)  # each line, then the line end after it
    for line, ending in zip(parts[::2], [*parts[1::2], ""]):
        offset, end = end, end + len(line) + len(ending)
        line = line.expandtabs(4)
        at = matched = 0  # where the line's text in the containers that it goes on in starts, and how many those are
        for container in containers:
            indent = indentation(line, at)
            if container is None:
                if indent > 3 or not line.startswith(">", at + indent):
                    break
                at += indent + 1 + line.startswith(" ", at + indent + 1)
            elif at + indent == len(line):
                if not container[1]:
                    break  # a list item starts with at most one blank line
            elif indent >= container[0]:
                at += container[0]
                container[1] = True
            else:
                break
            matched += 1
        indent = indentation(line, at)
        blank = at + indent == len(line)
        if matched == len(containers) and leaf not in (None, PARAGRAPH):
            kind, ends = leaf
            if kind == "fence":
                found = FENCE.match(line, at)
                if indent < 4 and found and found["marks"].startswith(ends) and not found["info"].strip(" "):
                    leaf = None
                continue
            if kind == "html":
                if ends.search(line, at) if ends else blank:
                    leaf = None
                continue
            if blank or indent > 3:
                continue  # the indented code block's line
            leaf = None
        mark = line.rstrip(" ")[-1:]
        breaks = len(line.rstrip(mark + " ")) if mark in BREAK_MARKS else len(line)
        paragraph = leaf is PARAGRAPH
        own = paragraph and matched == len(containers)
        while block := block_start(line, at, paragraph, own, breaks):
            kind, value = block
            del containers[matched:]
            leaf, paragraph, own = None, False, False
            if kind == "leaf":
                leaf = value
                break
            if kind == "quote":
                containers.append(None)
                at = value
            else:
                marker, width, at = value
                containers.append([width, at + indentation(line, at) < len(line)])
                if offset and not marker:
                    starts.append(offset)
            matched += 1
        else:
            if paragraph and matched < len(containers) and not blank:
                continue  # the paragraph's lazy continuation line, which stays in each container of the paragraph
            if matched < len(containers):
                del containers[matched:]
                leaf = None
            if at + indentation(line, at) == len(line):
                leaf = None
            elif leaf is None:
                leaf = PARAGRAPH
    return starts


def cites(text, check):
    """Whether a finding or note cites the check: one of its comments starts with the check id and a colon. A line
    reference elsewhere, such as the label or the anchor of [L1](resume.md#L1), cites no check."""
    return any((match := CITATION.match(text, start)) and match["check"] == check for start in comment_starts(text))


def texts(items):
    """The texts of findings and notes. Without a lens, a finding can be an object, whose texts are its values, and not
    its field names."""
    found = []
    for item in items:
        if isinstance(item, str):
            found.append(item)
        elif isinstance(item, (dict, list)):
            found += texts(item.values() if isinstance(item, dict) else item)
    return found


def caught_checks(case, verdict, findings, notes, mode):
    """The case's check ids that the review catches: each that a finding or a note cites when the verdict requests
    changes, or, in shadow mode, that a note cites."""
    shown = texts(findings + notes) if verdict == "changes" else notes if mode == "shadow" else []
    return [check for check in case["checks"] if any(cites(text, check) for text in shown)]


def result(case, verdict, findings, notes, mode):
    """caught or missed for a flaw case, false alarm or clean for a control case."""
    if case["expect"] == "approve":
        return "false alarm" if verdict == "changes" else "clean"
    if case["checks"]:
        caught = caught_checks(case, verdict, findings, notes, mode)
    else:
        caught = verdict == "changes" and any(
            word.casefold() in text.casefold() for text in texts(findings + notes) for word in case["keywords"])
    return "caught" if caught else "missed"


def step(cmd):
    """What a command does, for an error: its program and, for Git, its subcommand, such as git clone. Its other
    arguments, such as a clone's URL, can hold a credential."""
    words = cmd.split() if isinstance(cmd, str) else [os.fsdecode(word) for word in cmd]
    program, rest = Path(words[0]).name, iter(words[1:])
    if program == "git":
        for word in rest:
            if word in ("-c", "-C"):
                next(rest, None)
            elif not word.startswith("-"):
                return f"git {word}"
    return program


def redact(value):
    """value with the user information of each URL hidden, in a text and in each text of a list or a dict: origin's URL
    can hold a credential, and Git's diagnostics can show it, also through a reviewer."""
    if isinstance(value, str):
        return USER_INFO.sub("://<redacted>@", value)
    if isinstance(value, list):
        return [redact(item) for item in value]
    if isinstance(value, dict):
        return {redact(key): redact(item) for key, item in value.items()}
    return value


def failure(exc):
    """detail(exc) without a credential, also for a Git command that ran for bytes, whose error output is bytes. A
    command that timed out or failed without error output is named by its step, and the text is redacted."""
    if isinstance(exc, subprocess.TimeoutExpired):
        return f"{step(exc.cmd)} timed out after {exc.timeout:g} seconds"
    if isinstance(exc, subprocess.CalledProcessError):
        stderr = exc.stderr.decode(errors="replace") if isinstance(exc.stderr, bytes) else exc.stderr
        if not stderr:
            return f"{step(exc.cmd)} failed with exit status {exc.returncode}"
        exc = subprocess.CalledProcessError(exc.returncode, exc.cmd, exc.output, stderr)
    return redact(detail(exc))


class Eval:
    def __init__(self, repo, logs, reviewer, origin):
        self.repo, self.logs, self.reviewer = repo, logs, reviewer
        self.origin = origin  # origin's URL, which origin_url() read and checked
        self.main = ""  # the commit of main that every case reviews against: the first case's clone reads it
        self.lens, self.lens_error = None, ""

    def invalid_lens(self, why):
        self.lens_error = why

    def clone(self, scratch, case):
        """Clone main as autopilot's review does, commit the case's patch on a local branch from its base or main, and
        return the clone, its head and the lens on main."""
        wt = scratch / "worktree"
        branch = f"{NUMBER}-{launcher.slug(case['title']) or 'change'}"
        names = clone_settings(self.repo, wt, ("main", branch), self.origin)
        git = hooks_off(names)
        # Git's settings can give the clone's remote another name than origin, which the eval checks, in
        # clone.defaultRemoteName. Autopilot's clones keep that name.
        clone_main(self.repo, wt, [self.reviewer], [*git, "-c", "clone.defaultRemoteName=origin"], origin=self.origin)
        require_hooks_off(wt, names)
        require_origin(wt, self.origin)
        main = run([*git, "rev-parse", "--verify", "main^{commit}"], cwd=wt).stdout.strip()
        if not self.main:
            self.main = main
        elif main != self.main:
            run([*git, "update-ref", "refs/heads/main", self.main], cwd=wt)
        self.lens = autopilot_review.main_lens(wt, self.invalid_lens)
        base = case.get("base", "main")
        if "base" in case and base not in run([*git, "rev-list", "refs/heads/main"], cwd=wt).stdout.split():
            raise ValueError(f"base {base} is not a commit on main")
        # Git's diffs of the branch still show only the patch, and git status shows nothing.
        run([*git, "sparse-checkout", "set", "--no-cone", "/*", f"!/{CASES}/"], cwd=wt)
        run([*git, "checkout", "--quiet", "-b", branch, base], cwd=wt)
        # Git's settings on the branch can name other hooks, or give origin another URL, than on main.
        require_hooks_off(wt, names)
        require_origin(wt, self.origin)
        run([*git, "apply", "--index", "-"], cwd=wt, input=case["patch"], text=False)
        run([*git, *COMMIT, "-m", case["title"]], cwd=wt)
        return wt, run([*git, "rev-parse", "HEAD"], cwd=wt).stdout.strip(), self.lens

    def review(self, case):
        """The case's record: the verdict and its result, or the error that kept the case from a valid verdict."""
        record = {key: case[key] for key in ("id", "title", "expect", "checks", "keywords")}
        out = io.StringIO()
        try:
            # A folder of its own in the logs folder, as autopilot gives each review.
            with tempfile.TemporaryDirectory(prefix="item-", dir=self.logs) as folder:
                scratch = Path(folder)
                wt, head, lens = self.clone(scratch, case)
                (scratch / "gh").mkdir()
                issue = {"number": NUMBER, "title": case["title"], "body": case["issue"]}
                verdict = autopilot_review.run_review(wt, scratch, self.reviewer, self.repo, head, issue, lens,
                                                      out=out)
        except (launcher.HomeNotReady, UnsafeOrigin):  # every later case would fail alike
            raise
        except ERRORS as exc:
            return {**record, "result": "error", "error": failure(exc), "output": out.getvalue()}
        # Without a lens, the reviewer was asked for no notes, and autopilot keeps none. A list of text notes that it
        # still returns can show the flaw.
        notes = verdict.get("notes", [])
        if not isinstance(notes, list) or not all(isinstance(note, str) for note in notes):
            notes = []
        scored = (case, verdict["verdict"], verdict["findings"], notes, lens and lens.mode)
        return {**record, "head": head, "verdict": verdict["verdict"], "findings": verdict["findings"],
                "notes": notes, "result": result(*scored), "caught_checks": caught_checks(*scored),
                "output": out.getvalue()}


def summarize(remote, reviewer, ran, records):
    """The eval's report, redacted: its counts, each check's counts, and each case's record, whose reviewer output,
    findings and notes can show Git's diagnostics. A case without a valid verdict counts in neither total. A check
    counts a catch only when the review cites it."""
    valid = [record for record in records if record["result"] != "error"]
    levels = {check.id: check.level for check in ran.lens.checks} if ran.lens else {}
    named = {check for record in records for check in record["checks"]} - set(levels)
    checks = []
    for check in [*levels, *sorted(named, key=lambda check: int(check[1:]))]:
        cases = [record for record in records if check in record["checks"]]
        reviewed = [record for record in cases if record["result"] != "error"]
        checks.append({"id": check, "level": levels.get(check), "cases": len(cases), "reviewed": len(reviewed),
                       "caught": sum(check in record["caught_checks"] for record in reviewed)})
    return redact({
        "repository": remote, "reviewer": reviewer, "main": ran.main, "lens_mode": ran.lens and ran.lens.mode,
        "lens_error": ran.lens_error or None,
        "caught": sum(record["result"] == "caught" for record in valid),
        "flaws": sum(record["expect"] == "changes" for record in valid),
        "false_alarms": sum(record["result"] == "false alarm" for record in valid),
        "controls": sum(record["expect"] == "approve" for record in valid),
        "errors": len(records) - len(valid), "checks": checks, "cases": records})


def lines(report):
    yield review_grade.eval_line(report)
    for check in report["checks"]:
        level = f"[{check['level']}]" if check["level"] else "[not in the lens on main]"
        yield f"{check['id']} {level}: " + (
            f"caught {check['caught']}/{check['reviewed']}" if check["cases"] else "no case")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo", type=Path, required=True, help="the product repository's checkout in this hub")
    parser.add_argument("--reviewer", choices=("codex", "claude"), default="codex")
    parser.add_argument("--case", metavar="ID", help=f"review only the case in {CASES}/ID")
    args = parser.parse_args(argv)
    try:
        leave_the_callers_repository()
        remote, repo, origin = owned_checkout(args.repo)
        logs = worktree_root(repo) / "logs"
        cases = load_cases(repo, args.case)
        logs.mkdir(parents=True, exist_ok=True)
        ran, records = Eval(repo, logs, args.reviewer, origin), []
        for case in cases:
            records.append(ran.review(case))
            print(f"{case['id']}: {records[-1]['result']}"
                  + (f": {records[-1]['error']}" if "error" in records[-1] else ""), file=sys.stderr, flush=True)
        report = summarize(remote, args.reviewer, ran, records)
        path = review_grade.store_eval(logs, report)
    except ERRORS as exc:
        print(f"review_eval: {failure(exc)}", file=sys.stderr)
        return 1
    if report["lens_error"]:
        print(f"review_eval: {report['lens_error']}", file=sys.stderr)
    print("\n".join(lines(report)))
    print(f"review_eval: stored {path}", file=sys.stderr)
    return int(bool(report["errors"]))


if __name__ == "__main__":
    sys.exit(main())
