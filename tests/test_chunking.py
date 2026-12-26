import random
import re
import time
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from indexer.chunking import MAX_CHARS, chunk_item
from indexer.lexical import tokenize
from indexer.models import Item

T = datetime(2026, 1, 1, tzinfo=UTC)


def item(body, title="", kind="document", id="s:1", container="s:c", thread=None):
    return Item(id, "s", container, kind, title, body, T, T, thread_id=thread)


def test_short_document_is_one_chunk_with_its_title():
    [piece] = chunk_item(item("# A\nhello\n# B\nbye", "Plan"), "docs")
    assert (piece.start, piece.text) == (0, "# A\nhello\n# B\nbye")
    assert piece.prefix == "Plan"


def test_title_alone_is_still_searchable_and_nothing_yields_nothing():
    assert [(p.prefix, p.text) for p in chunk_item(item("", "Plan"), "docs")] == [("Plan", "")]
    assert chunk_item(item("  \n"), "docs") == []


def test_long_document_splits_on_headings_and_carries_the_heading_path():
    body = "\n".join(["# Billing", "a " * 500, "## Refunds", "b " * 500, "# Other", "c " * 100])
    pieces = chunk_item(item(body, "Handbook"), "docs")
    assert [p.prefix for p in pieces] == [
        "Handbook > Billing",
        "Handbook > Billing > Refunds",
        "Handbook > Other",
    ]
    assert pieces[1].text.startswith("## Refunds")


def test_hash_inside_a_code_fence_is_not_a_heading():
    body = "# Real\n```sh\n# not a heading\n```\n" + "word " * 400
    assert {p.prefix for p in chunk_item(item(body, "T"), "docs")} == {"T > Real"}


def test_splits_on_paragraphs_before_sentences():
    a, b = "First one. " * 100, "Second one. " * 100
    pieces = chunk_item(item(f"{a.strip()}\n\n{b.strip()}"), "docs")
    assert [p.text for p in pieces] == [a.strip(), b.strip()]


def test_long_paragraph_splits_at_sentence_ends():
    pieces = chunk_item(item("This is a sentence. " * 300), "docs")
    assert len(pieces) > 1
    assert all(p.text.endswith(".") for p in pieces)


def test_every_chunk_fits_and_offsets_point_into_the_body():
    bodies = ["x" * 5000, "word " * 2000, "é漢 字。" * 900, "a\n" * 3000, "# h\n" * 1200, "p. q\n\n" * 900]
    for body in bodies:
        pieces = chunk_item(item(body, "t"), "docs")
        for p in pieces:
            assert 0 < len(p.text) <= MAX_CHARS
            assert body[p.start : p.start + len(p.text)] == p.text
        kept = "".join("".join(p.text.split()) for p in pieces)
        assert kept == "".join(body.split())


def test_short_message_stays_whole_and_names_its_channel():
    body = "# not a heading\n\nsecond paragraph"
    [piece] = chunk_item(item(body, kind="message"), "payments")
    assert (piece.text, piece.prefix) == (body, "payments")


def test_reply_carries_the_start_of_its_threads_first_message():
    root = item("Should we refund Acme? " + "z" * 900, kind="message", id="s:root")
    [piece] = chunk_item(item("yes", kind="message", id="s:2", thread="s:root"), "payments", root)
    assert piece.prefix.startswith("payments > Should we refund Acme?")
    assert len(piece.prefix) < 300


def test_reply_never_carries_a_first_message_from_another_container():
    root = item("SECRET", "SECRET", kind="message", id="s:root", container="s:private")
    [piece] = chunk_item(item("yes", kind="message", id="s:2", thread="s:root"), "payments", root)
    assert piece.prefix == "payments"


def test_first_message_does_not_repeat_itself():
    root = item("hello", kind="message", id="s:root", thread="s:root")
    assert chunk_item(root, "payments", root)[0].prefix == "payments"


def test_comment_without_a_title_gets_the_title_of_its_thread():
    root = item("long text", "Fix login", kind="issue", id="s:root")
    [piece] = chunk_item(item("done", kind="comment", id="s:2", thread="s:root"), "web", root)
    assert piece.prefix == "web > Fix login"


def test_odd_whitespace_does_not_make_chunking_quadratic():
    # Each "\n\f" used to rescan all the whitespace before it: 100,000 characters took minutes.
    body = "a" + "\n\x0c" * 50_000 + "b" * 2000
    started = time.process_time()
    pieces = chunk_item(item(body), "docs")
    assert time.process_time() - started < 5
    assert "".join("".join(p.text.split()) for p in pieces) == "a" + "b" * 2000


def test_nearly_empty_sections_join_the_next_one():
    body = "# A\n## B\n" + "text " * 200 + "\n" + "# h\n" * 1000
    pieces = chunk_item(item(body, "T"), "docs")
    assert pieces[0].prefix == "T > A > B"
    assert pieces[0].text.startswith("# A\n## B\ntext")
    assert len(pieces) < 50


# --- Slack channel references -----------------------------------------------------------------------


def slack(body, title="", kind="message", **kw):
    return Item("slack:1", "slack", "s:c", kind, title, body, T, T, **kw)


def test_channel_reference_is_masked_at_the_same_length():
    body = "see <#C0SECRET> and <#C1|old name> now"
    [piece] = chunk_item(slack(body), "general")
    assert len(piece.text) == len(body)
    assert tokenize(piece.text) == tokenize("see and now")
    assert piece.text.startswith("see ") and piece.text.endswith(" now")


def test_masks_look_the_same_whatever_the_length_of_the_id():
    pieces = [chunk_item(slack(f"see <#{id}>"), "g")[0] for id in ("C1", "C0SECRETSECRET")]
    texts = {" ".join(piece.text.split()) for piece in pieces}
    assert len(texts) == 1


def test_reference_at_the_edge_or_alone_stays_inside_the_chunk():
    for body in ("<#C0SECRET>", "<#C0SECRET> hi <#C0SECRET>"):
        [piece] = chunk_item(slack(body), "general")
        assert (piece.start, len(piece.text)) == (0, len(body))


def test_only_slack_text_is_masked():
    [piece] = chunk_item(item("use <#C0SECRET> here"), "docs")
    assert piece.text == "use <#C0SECRET> here"


def test_references_are_removed_from_the_prefix_even_if_cut_short():
    root = replace(slack("x", title="asha: moved to <#C0SECRET> today"), id="slack:root")
    [piece] = chunk_item(slack("yes", title="ben <#C0SEC", thread_id="slack:root"), "general", root)
    assert piece.prefix == "general > asha: moved to today > ben"
    root = replace(root, title="", body="z " * 86 + "<#C0SECRET>")
    assert "C0" not in chunk_item(slack("yes", thread_id="slack:root"), "general", root)[0].prefix
    heading = chunk_item(slack("# About <#C0SECRET> x\n" + "word " * 500, kind="document"), "general")
    assert {p.prefix for p in heading} == {"About x"}


REFERENCE = re.compile(r"<#[A-Z0-9]+(?:\|[^>\n]*)?>")


@pytest.mark.parametrize("seed", range(150))
def test_body_slice_is_exact_for_every_chunk(seed):
    rng = random.Random(seed)
    parts = ["<#C0SECRET>", "<#C1|a name. With a stop>", "<#", "<#C0SECRET>" * 30, "word", " ", "\n",
             "\n\n", ". ",
             "\n# Head <#C2>\n", "```\n", "x" * 700, "é漢字。", "\ue000", "\ue001", "\u25a1",
             "🙂", "\f", "a" * 1490]
    source = rng.choice(["slack", "slack", "github"])
    kind = rng.choice(["message", "comment", "issue", "document"])
    body = "".join(rng.choices(parts, k=rng.randrange(1, 60)))
    pieces = chunk_item(replace(item(body, "T", kind), source=source), "general")
    references = [m.span() for m in REFERENCE.finditer(body)] if source == "slack" else []
    end = 0
    for piece in pieces:
        shown = body[piece.start:piece.start + len(piece.text)]
        assert len(shown) == len(piece.text) <= MAX_CHARS
        assert body[end:piece.start].strip() == "", "nothing is left out between chunks"
        end = piece.start + len(piece.text)
        inside = [(a, b) for a, b in references if a < end and b > piece.start]
        assert all(piece.start <= a and b <= end for a, b in inside), "a border cuts a reference"
        if source == "slack":
            assert "C0SECRET" not in piece.text and "C0" not in piece.prefix
            assert tokenize(REFERENCE.sub(" □ ", shown)) == tokenize(piece.text)
        else:
            assert shown == piece.text
    assert body[end:].strip() == ""


def test_many_references_stay_fast():
    started = time.process_time()
    for body in ("<#C0SECRET>" * 20_000, "<#" * 100_000, "<#A|" * 50_000, "\ue000" * 200_000):
        chunk_item(slack(body), "general")
    assert time.process_time() - started < 10
