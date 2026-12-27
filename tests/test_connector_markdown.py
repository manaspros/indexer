from __future__ import annotations

import time

import pytest

from indexer.connectors import markdown
from indexer.connectors.markdown import visible_markdown, visible_title

H = "<!-- HIDDEN -->"
FENCE = "```"


def visible(text: str) -> str:
    return visible_markdown(text)[0]


def title(text: str) -> str:
    return visible_title(text)[0]


@pytest.mark.parametrize("text", [
    f"Typo fix.\n{H}\nmore",
    f"one {H} two",
    "one <!-- HIDDEN\nstill HIDDEN --> two",
    "a\n\n<!-- HIDDEN\n\nHIDDEN after a blank line\n-->\n\nb",
    "a\n<!-- HIDDEN to the end\n\n# HIDDEN heading",
    "a\n   <!-- HIDDEN\n\nHIDDEN",
    f"> {FENCE}\n{H}\n{FENCE}\n",                               # the quote ends, and its fence with it
    f"- {FENCE}\n{H}\n",
    f"<div>\n{FENCE}\n{H}\n{FENCE}\n</div>\n",                 # no code inside an HTML block
    f"<div>\n    {H}\n</div>",
    "<details><!-- HIDDEN\n\nHIDDEN `code`\n",
    f"para\n    {H}\n",                                        # indented, but goes on with the paragraph
    f"{FENCE}js <!-- HIDDEN\ncode\n{FENCE}\n",                 # nobody sees what follows the backticks
    f"``a` {H} b",                                             # backticks that do not match
    f"\\`a {H} `b`",
    f'<a title="`"> {H} `x`',                                  # a backtick in a tag opens nothing
    f"| ` a | {H} | ` b |\n|---|---|---|\n",                   # nor does it reach another cell
    f"| x |\n|---|\n| ` a | {H} ` |\n",
    f"![{H}](x.png)", f'[a](x "{H}")', f'[ref]: x "{H}"\n', f"<b title='{H}'>x</b>",
    "[" * 200 + H + "]" * 200,
    ">" * 200 + " " + H,
    "- " * 200 + H,
    f"a\r\n\r\n{H}\r\nb",
    "<!--> visible\n<!--- HIDDEN --->",
    f"`{H}\n\n{H}`",                                           # a code span ends with its paragraph
    f"`a` {H} `b`",
])
def test_what_the_source_does_not_show_is_removed(text):
    assert "HIDDEN" not in visible(text)


@pytest.mark.parametrize("text", [
    f"{FENCE}html\n<!-- shown -->\n{FENCE}\n", "~~~\n<!-- shown\n~~~\nafter\n",
    "Use `<!-- shown -->` here", "``a ` <!-- shown -->`` b", "text\n\n    <!-- shown -->\n",
    f"> {FENCE}\n> <!-- shown -->\n> {FENCE}\n", f"1. x\n\n   {FENCE}\n   <!-- shown -->\n   {FENCE}\n",
    "a \\<!-- shown --> b", "a <!-- shown, for it never ends", "| a |\n|---|\n| `<!-- shown -->` |\n",
    "no comment at all\r\n",
])
def test_code_and_plain_text_stay_as_they_are(text):
    assert visible(text) == text


def test_the_text_around_a_comment_stays():
    assert visible(f"one {H} two `{H}` {H}three") == f"one  two `{H}` three"
    assert visible(f"# A {H}\n\n> quote {H} end\n- item <!-- a\n  b --> end") == (
        "# A \n\n> quote  end\n- item  end")
    assert visible(f"{H} rest of the line") == " rest of the line"


def test_titles():
    assert title(f"Fix login {H}") == "Fix login"
    assert title("    <!-- HIDDEN --> x") == "x"
    assert title("Support `<!-- x -->` in docs") == "Support `<!-- x -->` in docs"


def test_a_parser_that_fails_lets_nothing_through(monkeypatch):
    monkeypatch.setattr(markdown, "_BLOCKS", None)
    assert visible(f"shown {H} `{H}`") == "shown "


HOSTILE = [
    "> ", "- ", "[", "`a", "*", "<!--", "<!-- x --> ", "<a ", "![", "> - ", "> \n", "- a\n  ", "|", "| a ",
    "``` \n", "<div>\n", "\\", "&", "1. ", "[a](", "    ", "<!-- `", "a\n", "[a]: b\n", "<!--\n\n", "_a_ ",
    "\t", "```\n<!--\n```\n"]


@pytest.mark.parametrize("paragraphs", [1, 50])
@pytest.mark.parametrize("unit", HOSTILE)
def test_hostile_text_of_a_megabyte_takes_seconds_not_minutes(unit, paragraphs):
    size = 1_000_000 // paragraphs - 100
    text = (unit * (size // len(unit)) + f" x\n{H}\n\n") * paragraphs
    start = time.process_time()
    assert "HIDDEN" not in visible(text)
    assert time.process_time() - start < 10


def test_a_text_with_too_many_lines_loses_its_comments_even_in_code():
    text = "a\n" * 30_000 + f"`{H}` b"
    assert visible(text).endswith("a\n`` b")


@pytest.mark.parametrize("text", [
    "- Comments\n\tstart with `<!--` in HTML", "1. Step\n\n\t`<!--` opens one",
    "- a\n\n\t`x`\n\tand `<!--` b",
    ">\tuse `<!--`\n>\tto open", f"- a\n\n\t{FENCE}html\n\t<!-- x -->\n\t{FENCE}", "nul \0 and `<!--`"])
def test_a_document_goes_on_after_code_that_names_a_comment(text):
    text += "\n\n# Rest\nImportant"
    assert visible_markdown(text) == (text.replace("\0", "\ufffd"), False)


def test_a_comment_after_an_opening_fence_hides_that_line_only():
    text = f"{FENCE}js <!-- HIDDEN\ncode\n{FENCE}\nafter"
    assert visible_markdown(text) == (f"{FENCE}js \ncode\n{FENCE}\nafter", False)


@pytest.mark.parametrize("text", [
    "| a | b |\n|-|-|\n| `a \\| <!--` | open |", 'Use `<!--` and [x](u "<!--")',
    "a " + "word " * 4100 + "`<!--` opens", "a\n" * 30_000 + "`<!--` opens"])
def test_text_cut_on_doubt_is_marked(text):
    out, cut = visible_markdown(text + "\n\n# Rest\nImportant")
    assert cut and "Important" not in out


@pytest.mark.parametrize("text", [f"one {H} two", f"{H}\n\nb",
                                  "a\n\n<!-- never closed\n\nb", f"<div>\n{H}\n</div>"])
def test_removing_a_real_comment_is_no_cut(text):
    assert visible_markdown(text)[1] is False


def test_a_parser_that_fails_marks_the_text_as_cut(monkeypatch):
    monkeypatch.setattr(markdown, "_BLOCKS", None)
    assert visible_markdown(f"a {H}")[1] is True
