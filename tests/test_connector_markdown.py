from __future__ import annotations

import time

import pytest

from indexer.connectors import markdown
from indexer.connectors.markdown import visible_markdown, visible_title

H = "<!-- HIDDEN -->"
FENCE = "```"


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
    assert "HIDDEN" not in visible_markdown(text)


@pytest.mark.parametrize("text", [
    f"{FENCE}html\n<!-- shown -->\n{FENCE}\n", "~~~\n<!-- shown\n~~~\nafter\n",
    "Use `<!-- shown -->` here", "``a ` <!-- shown -->`` b", "text\n\n    <!-- shown -->\n",
    f"> {FENCE}\n> <!-- shown -->\n> {FENCE}\n", f"1. x\n\n   {FENCE}\n   <!-- shown -->\n   {FENCE}\n",
    "a \\<!-- shown --> b", "a <!-- shown, for it never ends", "| a |\n|---|\n| `<!-- shown -->` |\n",
    "no comment at all\r\n",
])
def test_code_and_plain_text_stay_as_they_are(text):
    assert visible_markdown(text) == text


def test_the_text_around_a_comment_stays():
    assert visible_markdown(f"one {H} two `{H}` {H}three") == f"one  two `{H}` three"
    assert visible_markdown(f"# A {H}\n\n> quote {H} end\n- item <!-- a\n  b --> end") == (
        "# A \n\n> quote  end\n- item  end")
    assert visible_markdown(f"{H} rest of the line") == " rest of the line"


def test_titles():
    assert visible_title(f"Fix login {H}") == "Fix login"
    assert visible_title("    <!-- HIDDEN --> x") == "x"
    assert visible_title("Support `<!-- x -->` in docs") == "Support `<!-- x -->` in docs"


def test_a_parser_that_fails_lets_nothing_through(monkeypatch):
    monkeypatch.setattr(markdown, "_BLOCKS", None)
    assert visible_markdown(f"shown {H} `{H}`") == "shown "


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
    assert "HIDDEN" not in visible_markdown(text)
    assert time.process_time() - start < 10


def test_a_text_with_too_many_lines_loses_its_comments_even_in_code():
    text = "a\n" * 30_000 + f"`{H}` b"
    assert visible_markdown(text).endswith("a\n`` b")
