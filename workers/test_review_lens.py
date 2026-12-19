"""Exercise the review lens parser and its command line."""
import dataclasses
import re
import subprocess
import sys
from pathlib import Path

import pytest

from review_lens import JUDGE_PLACEHOLDER, Check, Source, parse_lens

KIT = Path(__file__).resolve().parents[1]
TEMPLATE = KIT / "templates/github/review-lens.md"

LENS = """\
# Review lens

Text before the first section is for people.

## Mode

block

## Judge

A hiring manager who reads the resume for 30 seconds.

## Checks

<!-- One check per line. -->
- L1 [required] The first screen names the role and the years of experience. (source: R1)
- L2 [advice] Each bullet starts with a verb
  and ends with a measured result. (source: R1, R2)

## Ignore

- Font choice.
- Colour scheme.

## Sources

- R1 Resume guide: Standard edition: https://example.org/guide; license: CC BY 4.0; used for: L1, L2
- R2 Course notes: private copy in the hub; license: paid course, all rights reserved; used for: L2
"""


def lens(**sections):
    """LENS with some level-two sections replaced."""
    text = LENS
    for name, body in sections.items():
        start = text.index(f"## {name.title()}\n")
        end = text.find("\n## ", start + 1)
        text = text[:start] + f"## {name.title()}\n\n{body}\n" + (text[end:] if end != -1 else "")
    return text


def blocking(bar, text=LENS):
    """text with a ## Blocking section that holds bar, directly after ## Mode."""
    return text.replace("\n## Judge\n", f"\n## Blocking\n\n{bar}\n\n## Judge\n", 1)


def errors(text):
    with pytest.raises(ValueError) as caught:
        parse_lens(text)
    return caught.value.errors


def test_parse_returns_each_part():
    parsed = parse_lens(LENS)
    assert parsed.mode == "block"
    assert parsed.blocking == "all"  # a lens without ## Blocking works as today
    assert parsed.judge == "A hiring manager who reads the resume for 30 seconds."
    assert parsed.checks == (
        Check("L1", "required", "The first screen names the role and the years of experience.", ("R1",)),
        Check("L2", "advice", "Each bullet starts with a verb and ends with a measured result.", ("R1", "R2")),
    )
    assert parsed.ignore == ("Font choice.", "Colour scheme.")
    assert parsed.sources == (
        Source("R1", "Resume guide: Standard edition", "https://example.org/guide", "CC BY 4.0", "L1, L2"),
        Source("R2", "Course notes", "private copy in the hub", "paid course, all rights reserved", "L2"),
    )


@pytest.mark.parametrize("newline", ["\r\n", "\r"], ids=["crlf", "cr"])
def test_parse_accepts_each_line_ending(newline):
    """The CLI reads a file with universal newlines, and autopilot parses the bytes on main. A lone "\\r" ended a line
    only in the CLI, so autopilot reviewed without a lens that the CLI accepted. Codex review of PR #128."""
    assert parse_lens(LENS.replace("\n", newline)) == parse_lens(LENS)


def test_template_is_a_shadow_contract_lens_without_checks():
    text = TEMPLATE.read_text(encoding="utf-8")
    parsed = parse_lens(text)
    assert parsed.mode == "shadow" and parsed.blocking == "contract" and parsed.judge == JUDGE_PLACEHOLDER
    assert parsed.checks == parsed.ignore == parsed.sources == ()
    headings = [line for line in text.splitlines() if line.startswith("## ")]
    assert headings == ["## Mode", "## Blocking", "## Judge", "## Checks", "## Ignore", "## Sources"]
    header = text[:text.index("## Mode")]
    assert "`contract`" in header and "`all`" in header


@pytest.mark.parametrize("doc", [TEMPLATE, KIT / "skills/coordinator/references/review-lens.md"],
                         ids=["template", "coordinator-guide"])
def test_docs_keep_the_mode_rules_under_the_bar_all(doc):
    """Under all, a failed check in shadow mode and a failed [advice] check stay notes, as all_rules() asks. The docs
    said that every problem blocks under all, so a coordinator could block a PR that autopilot approves. Review of
    PR #140."""
    text = doc.read_text(encoding="utf-8")
    assert "any problem that the reviewer finds" not in text
    rule = re.split(r"\n\n|\n- ", text[text.index("With `all`"):], maxsplit=1)[0]
    assert "outside the checks" in rule and "mode rules" in rule


def test_template_names_no_machine_path():
    text = TEMPLATE.read_text(encoding="utf-8")
    assert not any(marker in text for marker in ("/Users/", "/home/", "~/", "C:\\", "$hub"))


@pytest.mark.parametrize(("text", "error"), [
    (lens(mode="warn"), "unknown mode 'warn'; use shadow or block"),
    (lens(mode="shadow\nblock"), "## Mode needs one line: shadow or block"),
    (lens(checks="- L1 [required] One. (source: R1)\n- L1 [advice] Two. (source: R2)"), "duplicate id L1"),
    (lens(sources="- R1 A: https://a.example; license: MIT; used for: L1\n"
                  "- R1 B: https://b.example; license: MIT; used for: L2"), "duplicate id R1"),
    (lens(checks="- L1 [must] One. (source: R1)"), "L1 has level 'must'; use required or advice"),
    (lens(checks="- L1 [required] One. (source: R1, R3)"), "L1 cites R3, which ## Sources does not list"),
], ids=["unknown-mode", "two-modes", "duplicate-check", "duplicate-source", "unknown-level", "unlisted-source"])
def test_invalid_lens(text, error):
    assert error in errors(text)


@pytest.mark.parametrize(("text", "error"), [
    (lens(checks="- L1 [required] One."), "## Checks: expected '- L<n> [required] <check> (source: R<n>)' or "
                                          "[advice], got '- L1 [required] One.'"),
    (lens(checks="L1 [required] One. (source: R1)"), "## Checks: expected list items, got 'L1 [required] One. "
                                                     "(source: R1)'"),
    (lens(sources="- R1 Guide: /Users/someone/guide.pdf; license: MIT; used for: L1"),
     "R1 link must be an http(s) URL or 'private copy in the hub', got '/Users/someone/guide.pdf'"),
    (LENS.replace("## Ignore\n", "## Ignored\n"), "expected the sections ## Mode, ## Judge, ## Checks, ## Ignore, "
                                                  "## Sources in this order, got Mode, Judge, Checks, Ignored, Sources"),
    (lens(judge=JUDGE_PLACEHOLDER), "## Judge still holds the template's placeholder"),
], ids=["no-source", "not-a-list", "machine-path", "unknown-section", "placeholder-judge"])
def test_malformed_lens(text, error):
    assert error in errors(text)


PRIVATE = "private copy in the hub"
ANY_CASE_LINKS = ["HTTPS://example.org/guide", "Http://example.org", "hTtP://example.org/a?b=C"]
OTHER_SCHEMES = ["ftp://example.org", "javascript:alert(1)", "FTP://example.org", "HTTPS:example.org",
                 "httpſ://example.org"]


def sources(*links):
    """A ## Sources body with one source per link, R1 first."""
    return "\n".join(f"- R{n} Guide: {link}; license: MIT; used for: L1" for n, link in enumerate(links, 1))


def link_error(source_id, link):
    return f"{source_id} link must be an http(s) URL or {PRIVATE!r}, got {link!r}"


@pytest.mark.parametrize("link", ANY_CASE_LINKS)
def test_source_link_scheme_takes_any_letter_case(link):
    """URL schemes are case-insensitive, and the check took only lower case, so autopilot reviewed without a valid
    lens. Codex review of PR #128."""
    parsed = parse_lens(lens(sources=sources(link, PRIVATE)))
    assert [source.link for source in parsed.sources] == [link, PRIVATE]


@pytest.mark.parametrize("link", OTHER_SCHEMES)
def test_source_link_takes_no_other_scheme(link):
    """The long s in "httpſ" folds to "s" only under Unicode case rules, and a URL scheme is case-insensitive in ASCII
    alone."""
    assert errors(lens(sources=sources(link, PRIVATE))) == [link_error("R1", link)]


@pytest.mark.parametrize("marker", ["-", "*", "+", "1."])
def test_indented_list_item_is_an_error_and_never_continues_the_item_above(marker):
    """Joined to L1, the second item would hide L1's unlisted R9, its own level and the duplicate id. Codex review of
    PR #128."""
    text = lens(checks=f"- L1 [required] One. (source: R9)\n  {marker} L1 [must] Two. (source: R1)")
    assert errors(text) == [f"## Checks: indented list item {marker + ' L1 [must] Two. (source: R1)'!r}; start each "
                            "item at the start of its line", "L1 cites R9, which ## Sources does not list"]


def test_a_check_cites_its_sources_once():
    text = lens(checks="- L1 [required] One. (source: R9) Two. (source: R1)")
    assert errors(text) == ["## Checks: expected '- L<n> [required] <check> (source: R<n>)' or [advice], got "
                            "'- L1 [required] One. (source: R9) Two. (source: R1)'"]


def test_a_standalone_comment_is_removed_with_any_checks_inside_it():
    text = lens(checks="<!-- Each check:\n     - L9 [must] Hidden. (source: R9) -->\n"
                       "- L1 [required] One. (source: R1)\n<!-- Another comment. -->  ")
    assert parse_lens(text).checks == (Check("L1", "required", "One.", ("R1",)),)


def test_literal_comment_markers_stay_in_check_text():
    """A global comment removal joined L1 and L2 into one check with L2's source. Codex review of PR #128."""
    text = lens(checks="- L1 [required] Open hidden text with `<!--`. (source: R1)\n"
                       "- L2 [required] Close hidden text with `-->`. (source: R2)")
    assert parse_lens(text).checks == (Check("L1", "required", "Open hidden text with `<!--`.", ("R1",)),
                                       Check("L2", "required", "Close hidden text with `-->`.", ("R2",)))


def test_literal_comment_markers_never_hide_errors(tmp_path):
    """Codex review of PR #128: the removal hid a duplicate id, a level and a source, and the CLI printed OK."""
    path = tmp_path / "lens.md"
    path.write_text(lens(checks="- L1 [required] Open with `<!--`. (source: R1)\n"
                                "- L1 [must] Close with `-->`. (source: R9)"), encoding="utf-8")
    result = cli(path)
    assert result.returncode == 1
    assert result.stdout.splitlines() == ["duplicate id L1", "L1 has level 'must'; use required or advice",
                                          "L1 cites R9, which ## Sources does not list"]


@pytest.mark.parametrize(("checks", "error"), [
    ("<!-- Why. --> - L1 [required] One. (source: R1)", "## Checks: expected list items, got '<!-- Why. --> - L1 "
                                                         "[required] One. (source: R1)'"),
    ("<!-- Unclosed on its line\n- L1 [required] Close with `-->`. (source: R1)",
     "## Checks: expected list items, got '<!-- Unclosed on its line'"),
    ("- L1 [required] One. (source: R1)\n  <!-- An indented line continues the check. -->",
     "## Checks: expected '- L<n> [required] <check> (source: R<n>)' or [advice], got '- L1 [required] One. "
     "(source: R1) <!-- An indented line continues the check. -->'"),
], ids=["comment-before-a-check", "comment-closed-inside-a-check", "indented-comment"])
def test_a_comment_that_shares_a_line_with_text_is_text(checks, error):
    assert error in errors(lens(checks=checks))


BLANK_FIELDS = lens(checks="- L1 [required]  \t  (source: R1)",
                    sources="- R1   : https://example.org/guide; license:   ; used for: L1")


@pytest.mark.parametrize(("text", "error"), [
    (lens(checks="- L1 [required]    (source: R1)"), "L1 has a blank check text"),
    (lens(checks="- L1 [required] \u00a0\t (source: R1)"), "L1 has a blank check text"),
    (lens(sources="- R1    : https://example.org/guide; license: MIT; used for: L1"), "R1 has a blank title"),
    (lens(sources="- R1 Guide: https://example.org/guide; license:    ; used for: L1"), "R1 has a blank license"),
], ids=["check-spaces", "check-other-whitespace", "source-title", "source-license"])
def test_whitespace_only_fields_are_blank(text, error):
    """The patterns took spaces as content, and the CLI printed OK. Codex review of PR #128."""
    assert error in errors(text)


@pytest.mark.parametrize("checks", ["- L1 [required] (source: R1)", "- L1 [required]  (source: R1)"])
def test_check_without_text_is_malformed(checks):
    assert errors(lens(checks=checks)) == ["## Checks: expected '- L<n> [required] <check> (source: R<n>)' or "
                                           f"[advice], got {checks!r}"]


def test_cli_rejects_whitespace_only_fields(tmp_path):
    path = tmp_path / "lens.md"
    path.write_text(BLANK_FIELDS, encoding="utf-8")
    result = cli(path)
    assert result.returncode == 1
    assert result.stdout.splitlines() == ["L1 has a blank check text", "R1 has a blank title", "R1 has a blank license"]


def test_fields_keep_no_outer_whitespace():
    text = lens(checks="- L1 [required]   One.   (source: R1)",
                sources="- R1   Guide  : https://example.org/guide; license:   MIT  ; used for: L1")
    parsed = parse_lens(text)
    assert parsed.checks == (Check("L1", "required", "One.", ("R1",)),)
    assert parsed.sources == (Source("R1", "Guide", "https://example.org/guide", "MIT", "L1"),)


@pytest.mark.parametrize("bar", ["all", "contract"])
def test_blocking_section_sets_the_bar_and_nothing_else(bar):
    parsed = parse_lens(blocking(bar))
    assert parsed.blocking == bar
    assert dataclasses.replace(parsed, blocking="all") == parse_lens(LENS)
    assert parse_lens(blocking(bar).replace("\n", "\r\n")) == parsed
    assert parse_lens(blocking(f"<!-- The bar. -->\n{bar}")) == parsed


@pytest.mark.parametrize(("bar", "error"), [
    ("warn", "unknown blocking bar 'warn'; use all or contract"),
    ("Contract", "unknown blocking bar 'Contract'; use all or contract"),
    ("all\ncontract", "## Blocking needs one line: all or contract"),
    ("contract\ncontract", "## Blocking needs one line: all or contract"),
    ("all contract", "## Blocking needs one line: all or contract"),
    ("", "## Blocking needs one line: all or contract"),
    ("<!-- all -->", "## Blocking needs one line: all or contract"),
], ids=["unknown", "letter-case", "two-lines", "repeated-line", "two-words", "empty", "only-a-comment"])
def test_invalid_blocking_bar(bar, error):
    assert errors(blocking(bar)) == [error]


IN_ORDER = "expected the sections ## Mode, ## Blocking, ## Judge, ## Checks, ## Ignore, ## Sources in this order, got "


@pytest.mark.parametrize(("text", "names"), [
    (LENS.replace("\n## Checks\n", "\n## Blocking\n\ncontract\n\n## Checks\n"),
     "Mode, Judge, Blocking, Checks, Ignore, Sources"),
    (LENS.replace("\n## Mode\n", "\n## Blocking\n\ncontract\n\n## Mode\n"),
     "Blocking, Mode, Judge, Checks, Ignore, Sources"),
    (LENS + "\n## Blocking\n\ncontract\n", "Mode, Judge, Checks, Ignore, Sources, Blocking"),
    (blocking("all", blocking("contract")), "Mode, Blocking, Blocking, Judge, Checks, Ignore, Sources"),
    (blocking("contract", LENS.replace("## Ignore\n", "## Ignored\n")),
     "Mode, Blocking, Judge, Checks, Ignored, Sources"),
], ids=["after-judge", "before-mode", "last", "twice", "with-an-unknown-section"])
def test_blocking_section_in_another_position_is_an_error(text, names):
    assert errors(text) == [IN_ORDER + names]


def test_a_lens_without_blocking_keeps_the_section_error_of_today():
    """review_eval.py reports this error, and autopilot logs it, for a lens without ## Blocking."""
    assert errors("not a lens\n") == ["expected the sections ## Mode, ## Judge, ## Checks, ## Ignore, ## Sources in "
                                      "this order, got none"]


def test_every_error_is_reported():
    text = lens(mode="warn", checks="- L1 [must] One. (source: R9)\n- L1 [advice] Two. (source: R1)")
    assert errors(text) == ["unknown mode 'warn'; use shadow or block",
                            "L1 has level 'must'; use required or advice",
                            "L1 cites R9, which ## Sources does not list", "duplicate id L1"]


def cli(path):
    return subprocess.run([sys.executable, str(KIT / "workers/review_lens.py"), str(path)],
                          capture_output=True, text=True)


def test_cli_prints_ok_for_a_valid_lens(tmp_path):
    (tmp_path / "lens.md").write_text(LENS, encoding="utf-8")
    (tmp_path / "contract.md").write_text(blocking("contract"), encoding="utf-8")
    for path in (tmp_path / "lens.md", tmp_path / "contract.md", TEMPLATE):
        result = cli(path)
        assert (result.returncode, result.stdout, result.stderr) == (0, "OK\n", "")


def test_cli_prints_each_blocking_error(tmp_path):
    path = tmp_path / "lens.md"
    path.write_text(blocking("strict", lens(mode="warn")), encoding="utf-8")
    result = cli(path)
    assert result.returncode == 1
    assert result.stdout.splitlines() == ["unknown mode 'warn'; use shadow or block",
                                          "unknown blocking bar 'strict'; use all or contract"]


def test_cli_takes_a_source_link_scheme_in_any_letter_case(tmp_path):
    path = tmp_path / "lens.md"
    path.write_text(lens(sources=sources(*ANY_CASE_LINKS, PRIVATE)), encoding="utf-8")
    result = cli(path)
    assert (result.returncode, result.stdout, result.stderr) == (0, "OK\n", "")


def test_cli_rejects_other_source_link_schemes(tmp_path):
    path = tmp_path / "lens.md"
    path.write_text(lens(sources=sources(*OTHER_SCHEMES)), encoding="utf-8")
    result = cli(path)
    assert result.returncode == 1
    assert result.stdout.splitlines() == [link_error(f"R{n}", link) for n, link in enumerate(OTHER_SCHEMES, 1)]


def test_cli_prints_each_error_and_exits_1(tmp_path):
    path = tmp_path / "lens.md"
    path.write_text(lens(mode="warn", checks="- L1 [must] One. (source: R1)"), encoding="utf-8")
    result = cli(path)
    assert result.returncode == 1
    assert result.stdout.splitlines() == ["unknown mode 'warn'; use shadow or block",
                                          "L1 has level 'must'; use required or advice"]


def test_cli_reports_an_unreadable_file(tmp_path):
    result = cli(tmp_path / "missing.md")
    assert result.returncode == 1 and "missing.md" in result.stdout
