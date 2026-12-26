import time
from datetime import UTC, datetime

from indexer.chunking import MAX_CHARS, chunk_item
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
