"""No guide of the kit uses a second name for a word of its dictionary. A PR cannot change the words of its review."""

import re
from pathlib import Path

import pytest

KIT = Path(__file__).resolve().parents[1]
WORDS = KIT / "skills/coordinator/references/words.md"
GUIDES = [KIT / "README.md", *(path for folder in ("skills", "templates", "plugin")
                               for path in sorted((KIT / folder).rglob("*.md")) if path != WORDS)]


def second_names():
    """The names in the third column of the table, each with the word to write in its place."""
    header, _, *rows = [[cell.strip() for cell in line.strip("|").split("|")]
                        for line in WORDS.read_text(encoding="utf-8").splitlines() if line.startswith("|")]
    assert header == ["Word", "Meaning", "Do not write"]
    return {name.strip(): word for word, _, names in rows for name in names.split(",") if name.strip()}


def problems(text):
    """Each second name in the text, also in the plural, in other letter case or across a line break."""
    text = re.sub(r"[\s-]+", " ", text)
    return [f"write {word!r}, not {name!r}" for name, word in second_names().items()
            if re.search(rf"\b{re.escape(name)}s?\b", text, re.I)]


@pytest.mark.parametrize("guide", GUIDES, ids=lambda path: str(path.relative_to(KIT)))
def test_a_guide_uses_no_second_name(guide):
    assert problems(guide.read_text(encoding="utf-8")) == []


@pytest.mark.parametrize(("text", "found"), [
    ("Open the product\nhub.", ["write 'hub', not 'product hub'"]),
    ("Project hubs share one kit.", ["write 'hub', not 'project hub'"]),
    ("The rubric names the shared kit's checks.",
     ["write 'kit checkout', not 'shared kit'", "write 'lens', not 'rubric'"]),
    ("The project's hub uses the kit checkout.", []),
])
def test_a_second_name_is_found_and_named_with_the_word_to_write(text, found):
    assert problems(text) == found


def test_the_review_lens_takes_the_style_and_the_words_from_main():
    """The reviewer runs in the PR's checkout, so a path without the ref names a file that the PR can change (L2)."""
    lens = (KIT / ".github/review-lens.md").read_text(encoding="utf-8")
    check = next(line for line in lens.splitlines() if line.startswith("- L7 "))
    assert check.startswith("- L7 [advice] ")
    assert re.findall(r"[^\s`]*(?:writing-style|words)\.md", check) == [
        f"refs/heads/main:skills/coordinator/references/{name}.md" for name in ("writing-style", "words")]
