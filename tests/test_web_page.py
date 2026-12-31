"""What a person sees. Needs Node to run the page's script; skipped without it."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from indexer import web

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")

ROW = {"ref": "slack:msg:1", "source": "slack", "kind": "message", "author": "Asha",
       "created": "2026-11-02T09:00:00Z", "text": "retry storm"}
SEARCH = {"do": "search", "replies": [[200, {"results": [ROW]}]]}


def run(*steps):
    done = subprocess.run(
        ["node", str(Path(__file__).with_name("web_page.js")), json.dumps(steps)],
        input=web._JS, capture_output=True, text=True, encoding="utf-8", check=True, timeout=30,
    )
    return json.loads(done.stdout)


def test_a_failed_ask_clears_the_old_results():
    _, after = run(SEARCH, {"do": "ask", "replies": [[400, {"error": "No answer."}]]})
    assert after == {"results": "", "source": "", "message": "No answer."}


def test_a_thread_shows_who_wrote_each_part_and_when():
    part = {"ref": "slack:msg:2", "author": "Ben", "created": "2026-11-03T10:00:00Z", "text": "1\tI own it"}
    _, after = run(SEARCH, {"do": "open", "replies": [[200, {"source": "slack", "parts": [part]}]]})
    assert "Ben · 2026-11-03T10:00:00Z" in after["source"]


@pytest.mark.parametrize(("cited", "heading"), [
    (True, "Sources cited in the answer"), (False, "Sources looked at, not necessarily used")])
def test_the_source_list_says_what_it_is(cited, heading):
    body = {"answer": "Yes [2].", "citations": [ROW | {"label": 2}]} | ({"cited": True} if cited else {})
    (after,) = run({"do": "ask", "replies": [[200, body]]})
    assert heading in after["results"] and "[2] slack message" in after["results"]
