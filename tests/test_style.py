"""
Tests for the style compliance checker.
"""

import json
from unittest.mock import MagicMock, patch

from .conftest import run_async

from scipaper.verify.style import (
    StyleConfig,
    check_banned_words,
    check_word_count,
    check_repeated_hook,
    check_style_compliance,
)
from scipaper.generate.writer import Piece


def _mock_anthropic_client(issues=None):
    """Build a mock anthropic.Anthropic() client returning a canned issues list."""
    mock_client = MagicMock()
    mock_response = MagicMock()
    mock_response.content = [MagicMock(text=json.dumps({"issues": issues or []}))]
    mock_client.messages.create.return_value = mock_response
    return mock_client


def make_piece(content=None, **kwargs):
    if content is None:
        content = (
            "Hook sentence.\n\n"
            "## The Problem\nThis is the problem description [§1].\n\n"
            "## What They Did\nThey did this approach [§2.1]. "
            "With concrete details [Table 1].\n\n"
            "## The Results\nResults showed improvement [§3]. "
            "Numbers confirm gains [Figure 1].\n\n"
            "## Why It Matters\nThis matters because of practical impact [§4]."
        )
    defaults = dict(
        paper_id="2403.12345",
        title="Test Piece",
        hook="A test hook.",
        content=content,
        word_count=len(content.split()),
        citations=[],
        generated_at="2025-01-01T00:00:00",
        model_used="test",
    )
    defaults.update(kwargs)
    return Piece(**defaults)


class TestCheckBannedWords:
    def test_finds_banned_word(self):
        issues = check_banned_words("This is a revolutionary approach to AI.")
        assert len(issues) >= 1
        assert any(i.issue_type == "banned_word" for i in issues)

    def test_finds_multiple_banned(self):
        issues = check_banned_words("A groundbreaking and revolutionary method.")
        banned = [i for i in issues if i.issue_type == "banned_word"]
        assert len(banned) >= 2

    def test_finds_caution_word(self):
        issues = check_banned_words("This is very important work.")
        caution = [i for i in issues if i.issue_type == "caution_word"]
        assert len(caution) >= 1
        assert caution[0].severity == "warning"

    def test_clean_text(self):
        issues = check_banned_words("The model achieves 90% accuracy on the benchmark.")
        assert len(issues) == 0


class TestCheckWordCount:
    def test_within_range(self):
        content = " ".join(["word"] * 1000)
        words, ok = check_word_count(content, StyleConfig())
        assert ok is True
        assert words == 1000

    def test_too_short(self):
        content = " ".join(["word"] * 100)
        words, ok = check_word_count(content, StyleConfig(min_words=800))
        assert ok is False

    def test_too_long(self):
        content = " ".join(["word"] * 2000)
        words, ok = check_word_count(content, StyleConfig(max_words=1200))
        assert ok is False


class TestCheckStyleCompliance:
    def test_compliant_piece(self):
        piece = make_piece()
        with patch("scipaper.verify.style.anthropic") as mock_anthropic:
            mock_anthropic.Anthropic.return_value = _mock_anthropic_client()
            report = run_async(check_style_compliance(piece))
        assert report.compliant is True

    def test_non_compliant_banned_word(self):
        piece = make_piece(
            content=(
                "## The Problem\nA revolutionary approach [§1].\n"
                "## What They Did\nDetails here [§2]. More info [Table 1].\n"
                "## The Results\nGood results [§3]. Numbers [Figure 1].\n"
                "## Why It Matters\nImplications [§4]."
            )
        )
        with patch("scipaper.verify.style.anthropic") as mock_anthropic:
            mock_anthropic.Anthropic.return_value = _mock_anthropic_client()
            report = run_async(check_style_compliance(piece))
        assert report.compliant is False

    def test_strict_mode_warnings_fail(self):
        piece = make_piece(
            content=(
                "## The Problem\nThis is very important [§1].\n"
                "## What They Did\nApproach details [§2]. More [Table 1].\n"
                "## The Results\nResults shown [§3]. Data [Figure 1].\n"
                "## Why It Matters\nImplications [§4]."
            )
        )
        config = StyleConfig(strict_mode=True)
        with patch("scipaper.verify.style.anthropic") as mock_anthropic:
            mock_anthropic.Anthropic.return_value = _mock_anthropic_client()
            report = run_async(check_style_compliance(piece, config))
        assert report.compliant is False


def test_check_repeated_hook_flags_duplicate():
    piece = make_piece(
        hook="Models fail on most tasks.",
        content=(
            "Models fail on most tasks.\n\n"
            "## The Problem\nX [§1].\n\n## What They Did\nY [§2].\n\n"
            "## The Results\nZ [§3].\n\n## Why It Matters\nW [§4]."
        ),
    )
    issue = check_repeated_hook(piece)
    assert issue is not None
    assert issue.severity == "error"
    assert issue.issue_type == "duplicate_hook"


def test_check_repeated_hook_passes_clean():
    piece = make_piece(
        hook="Models fail on most tasks.",
        content=(
            "## The Problem\nX [§1].\n\n## What They Did\nY [§2].\n\n"
            "## The Results\nZ [§3].\n\n## Why It Matters\nW [§4]."
        ),
    )
    assert check_repeated_hook(piece) is None


def test_check_banned_words_still_flags():
    issues = check_banned_words("This is a revolutionary result.")
    assert any(i.issue_type == "banned_word" for i in issues)


def test_check_word_count_reports_ok():
    words, ok = check_word_count("one two three", StyleConfig(min_words=1, max_words=10))
    assert words == 3 and ok is True


def test_tier_style_config_word_budgets():
    from scipaper.verify.style import tier_style_config

    lead_cfg = tier_style_config("lead")
    feat_cfg = tier_style_config("feature")
    assert lead_cfg.max_words == 1000
    assert feat_cfg.max_words == 720
    assert feat_cfg.min_words == 400
    custom = StyleConfig(min_words=50, max_words=5000)
    assert tier_style_config("feature", custom) is custom


def _piece(content="## The Problem\nX.", **kw):
    p = Piece(paper_id="p", title="t", hook="h", content=content, word_count=10,
              citations=[], generated_at="t", model_used="t")
    for k, v in kw.items():
        setattr(p, k, v)
    return p


class TestMissingResults:
    def test_flags_truncated_source_phrases(self):
        from scipaper.verify.style import check_missing_results
        for text in [
            "The paper text available for this piece ends before the experimental section.",
            "The provided text reports no underlying scores.",
            "It reports no accuracy or perplexity numbers.",
        ]:
            issue = check_missing_results(_piece(content=f"## The Results\n{text}"))
            assert issue is not None and issue.severity == "error", text

    def test_flags_structured_abstract(self):
        from scipaper.verify.style import check_missing_results
        p = _piece(structured_abstract={"key_result": "The text reviewed here contains no benchmark numbers."})
        assert check_missing_results(p) is not None

    def test_passes_normal_results(self):
        from scipaper.verify.style import check_missing_results
        p = _piece(content="## The Results\nAccuracy rose from 40% to 91% [Table 2].")
        assert check_missing_results(p) is None


class TestSectionLeaks:
    def test_warns_on_audience_framing_in_results(self):
        from scipaper.verify.style import check_section_leaks
        p = _piece(content="## The Results\nFor builders, A is new.\n\n## Why It Matters\nFor builders, try it.")
        issues = check_section_leaks(p)
        assert len(issues) == 1 and issues[0].location == "The Results"
        assert issues[0].severity == "warning"

    def test_no_warning_when_only_in_why_it_matters(self):
        from scipaper.verify.style import check_section_leaks
        p = _piece(content="## The Results\nNumbers.\n\n## Why It Matters\nFor decision-makers, wait.")
        assert check_section_leaks(p) == []


class TestKeyResultRepeatsHook:
    def test_warns_when_key_result_restates_hook_numbers(self):
        from scipaper.verify.style import check_key_result_repeats_hook
        p = _piece(hook="Agents exploited flaws on 20% to 64% of tasks.",
                   structured_abstract={"key_result": "Agents exploited it on 20% to 64% of tasks, and 82% after continuing."})
        issue = check_key_result_repeats_hook(p)
        assert issue is not None and issue.severity == "warning"

    def test_passes_when_key_result_adds_context(self):
        from scipaper.verify.style import check_key_result_repeats_hook
        p = _piece(hook="Agents exploited flaws on 20% to 64% of tasks.",
                   structured_abstract={"key_result": "Told to continue, rates rose to 82%; only 1.5% disclosed it."})
        assert check_key_result_repeats_hook(p) is None

    def test_ignores_small_counts(self):
        from scipaper.verify.style import check_key_result_repeats_hook
        p = _piece(hook="All 7 agents broke the rules.",
                   structured_abstract={"key_result": "The 7 agents did so on 20% to 64% of tasks."})
        assert check_key_result_repeats_hook(p) is None
