import random

import pytest

from indexer.neighbours import MAX_TEXT, Splitter, _cached_split, _split, pairs, share


@pytest.mark.parametrize("query, text, want", [
    ("billing rota", "the billing rota", 1.0),
    ("billing rota", "Billing for the rotas", 1.0),     # words that searches skip, case and endings
    ("billing rota", "rota billing", 0.0),
    ("late billing rota", "billing rota", 0.5),
    ("billing rota billing rota", "billing rota", 0.5),
    ("rota", "rota", 0.0),
    ("the of", "the of", 0.0),
    ("", "billing", 0.0),
    ("PAY-12 billing", "see PAY-12: billing", 1.0),
    ("_ -- 🙂 billing rota", "_ billing 🙂 rota _", 1.0),
    ("部署 失败", "部门 失去", 0.0),                      # the same stretch, not only its first character
    ("部署 失败", "昨天 部署 失败", 1.0),
    ("API部署 失败", "api部门 失败", 0.0),
    (f"{'x' * 50} rota", f"{'X' * 50} rota", 1.0),
])
def test_share_of_neighbouring_words(query, text, want):
    words = Splitter().words
    assert share(pairs(words(query)), words(text)) == want


def test_words_are_the_same_whether_or_not_a_text_is_cut_at_spaces_first():
    rng = random.Random(4)
    letters = "aZ é ñ 9 _ - . / : @ # + ' , \" 中 か กา ¨ ½ ﬁ 🙂".split()
    marks = ["\u0301", "\u0301" * 9, "\ufe0f"]
    spaces = [" ", " ", "\n", "\t", "\u00a0", "\u2003", "\u200b", "\x1f", "\u3000", "\u0085"]
    parts = [*letters, *marks, *spaces, "C++", "C#", "getUserById", "PAY-12", "the", "x" * 45]
    for _ in range(5000):
        text = "".join(rng.choices(parts, k=rng.randint(1, 12)))
        assert Splitter().words(text) == list(_split(text)), ascii(text)


def test_only_the_start_of_a_very_long_text_is_read():
    assert Splitter().words("word " * MAX_TEXT) == ["word"] * (MAX_TEXT // 5)


def test_the_cache_holds_only_short_plain_stretches():
    before = _cached_split.cache_info().currsize
    Splitter().words("x" * 25 + " caf\u00e9 \u90e8\u7f72")
    assert _cached_split.cache_info().currsize == before
    assert _cached_split.cache_info().maxsize <= 1 << 16
