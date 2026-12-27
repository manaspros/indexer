from indexer.passages import best_window, word_weights

FILLER = "Nothing of interest is written in this sentence. "


def window(text, queries, size=120, others=()):
    start, length = best_window(text, word_weights(queries, [text, *others]), size)
    return text[start:start + length]


def test_a_text_that_nearly_fits_is_kept_whole():
    text = "alpha " * 24
    assert window(text, ["alpha"], size=120) == text


def test_the_window_holds_the_best_match_and_starts_at_a_sentence():
    text = FILLER * 6 + "The ledger outage began at noon. " + FILLER * 6
    shown = window(text, ["when did the ledger outage begin"])
    assert "ledger outage" in shown and len(shown) <= 120
    assert shown.startswith(("Nothing of", "The ledger"))


def test_different_words_count_more_than_one_repeated():
    text = "Ledger ledger ledger. " + FILLER * 6 + "Mei owns the ledger outage. " + FILLER * 6
    assert "Mei owns the ledger outage" in window(text, ["ledger outage Mei"])


def test_a_word_every_result_has_counts_less():
    text = "The payments team met. " + FILLER * 6 + "Kafka was dropped. " + FILLER * 6
    others = ["payments again"] * 9
    assert "Kafka" in window(text, ["payments Kafka"], others=others)


def test_without_a_match_the_start_is_shown():
    text = FILLER * 10
    assert text.startswith(window(text, ["zebra"]))


def test_a_match_near_the_end_still_fills_the_window():
    text = FILLER * 8 + "Mei decided."
    shown = window(text, ["Mei"])
    assert shown.endswith("Mei decided.") and len(shown) > 60


def test_other_forms_of_a_word_match():
    text = FILLER * 6 + "Migrations finished. " + FILLER * 6
    assert "Migrations" in window(text, ["migration"])


def test_text_without_spaces_is_still_cut_to_size():
    assert len(window("x" * 1000, ["y"])) == 120
