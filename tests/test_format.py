"""Tests for shared display helpers."""

from scipaper.publish.format import abs_url, clean_caption, reading_minutes, short_authors


def test_reading_minutes():
    assert reading_minutes(0) == 1
    assert reading_minutes(1150) == 5


def test_short_authors():
    assert short_authors(["A", "B"]) == "A, B"
    assert short_authors(["A", "B", "C", "D"]) == "A, B, C et al."
    assert short_authors(None) == ""


def test_abs_url_converts_pdf_links():
    assert abs_url("https://arxiv.org/pdf/2612.08340v1", "x") == "https://arxiv.org/abs/2612.08340v1"
    assert abs_url("https://arxiv.org/pdf/2612.08340v1.pdf", "x") == "https://arxiv.org/abs/2612.08340v1"
    assert abs_url("", "2612.1") == "https://arxiv.org/abs/2612.1"
    assert abs_url("https://example.com/paper", "x") == "https://example.com/paper"


def test_clean_caption_keeps_complete_sentences():
    assert clean_caption("A full caption.") == "A full caption."
    cut = "Left: the task prompt of a task in Cacti. Middle: excerpts of the trajectory"
    assert clean_caption(cut) == "Left: the task prompt of a task in Cacti."
    assert clean_caption("Short fragment") == "Short fragment…"
    assert clean_caption(None) == ""
    assert clean_caption("Figure 3") == ""
    assert clean_caption("Fig. 2:") == ""
