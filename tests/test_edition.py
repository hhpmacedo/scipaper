"""
Tests for the edition assembly module.
"""

from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch


from .conftest import run_async

from scipaper.generate.edition import (
    AssemblyConfig,
    Edition,
    QuickTake,
    _fallback_quick_take,
    assemble_edition,
    generate_edition_subject,
)
from scipaper.generate.writer import Piece
from scipaper.curate.models import Author, Paper, ScoredPaper


def make_piece(paper_id="2403.12345", title="Test Piece", hook="A surprising finding."):
    return Piece(
        paper_id=paper_id,
        title=title,
        hook=hook,
        content="Test content [§1]. More content [§2].",
        word_count=6,
        citations=[{"claim": "test", "citation": "§1"}],
        generated_at="2025-01-01T00:00:00",
        model_used="test",
    )


def make_scored_paper(arxiv_id="2403.12345", title="Test Paper", abstract="Test abstract."):
    paper = Paper(
        arxiv_id=arxiv_id,
        title=title,
        abstract=abstract,
        authors=[Author(name="Alice")],
        categories=["cs.AI"],
        pdf_url=f"https://arxiv.org/pdf/{arxiv_id}",
    )
    return ScoredPaper(
        paper=paper,
        relevance_score=8.0,
        narrative_potential_score=7.0,
        composite_score=7.5,
    )


class TestEdition:
    def test_post_init_sets_created_at(self):
        ed = Edition(week="2026-W10", issue_number=1)
        assert ed.created_at is not None

    def test_preserves_provided_created_at(self):
        dt = datetime(2025, 1, 1)
        ed = Edition(week="2026-W10", issue_number=1, created_at=dt)
        assert ed.created_at == dt


class TestQuickTake:
    def test_dataclass(self):
        qt = QuickTake(
            paper_id="test",
            title="Test Paper",
            one_liner="A brief summary.",
            paper_url="https://arxiv.org/abs/test",
        )
        assert qt.paper_id == "test"


class TestFallbackQuickTake:
    def test_uses_first_sentence(self):
        sp = make_scored_paper(abstract="First sentence here. Second sentence.")
        qt = _fallback_quick_take(sp)
        assert qt.one_liner == "First sentence here."

    def test_truncates_long_abstract(self):
        long_abstract = " ".join(["word"] * 100) + "."
        sp = make_scored_paper(abstract=long_abstract)
        qt = _fallback_quick_take(sp)
        assert len(qt.one_liner.split()) <= 51  # 50 + "..."

    def test_uses_title_for_empty_abstract(self):
        sp = make_scored_paper(abstract="")
        qt = _fallback_quick_take(sp)
        assert qt.one_liner == sp.paper.title


class TestAssembleEdition:
    def test_basic_assembly(self):
        pieces = [make_piece(paper_id=str(i)) for i in range(3)]
        runners = [make_scored_paper(arxiv_id=str(i + 10)) for i in range(2)]

        # Mock generate_quick_take and generate_editor_note to avoid LLM calls
        with patch("scipaper.generate.edition.generate_quick_take", new_callable=AsyncMock) as mock_qt, \
                patch("scipaper.generate.edition.generate_editor_note", new_callable=AsyncMock) as mock_note:
            mock_qt.side_effect = [
                QuickTake(paper_id=str(i + 10), title=f"Paper {i}", one_liner="Summary.", paper_url="https://arxiv.org")
                for i in range(2)
            ]
            mock_note.return_value = "Editor's note."
            edition = run_async(assemble_edition(pieces, runners, "2026-W10", 1))

        assert edition.week == "2026-W10"
        assert edition.issue_number == 1
        assert len(edition.pieces) == 3
        assert len(edition.quick_takes) == 2
        assert edition.total_words > 0
        assert edition.editor_note == "Editor's note."

    def test_respects_max_pieces(self):
        pieces = [make_piece(paper_id=str(i)) for i in range(10)]
        config = AssemblyConfig(max_pieces=3, max_quick_takes=0)

        with patch("scipaper.generate.edition.generate_editor_note", new_callable=AsyncMock) as mock_note:
            mock_note.return_value = None
            edition = run_async(assemble_edition(pieces, [], "2026-W10", 1, config))
        assert len(edition.pieces) == 3

    def test_quick_take_fallback_on_error(self):
        pieces = [make_piece()]
        runners = [make_scored_paper(arxiv_id="r1")]

        with patch("scipaper.generate.edition.generate_quick_take", new_callable=AsyncMock) as mock_qt, \
                patch("scipaper.generate.edition.generate_editor_note", new_callable=AsyncMock) as mock_note:
            mock_qt.side_effect = Exception("API error")
            mock_note.return_value = None
            edition = run_async(assemble_edition(pieces, runners, "2026-W10", 1))

        # Should still have a quick take from fallback
        assert len(edition.quick_takes) == 1

    def test_survives_editor_note_failure(self):
        pieces = [make_piece()]

        with patch("scipaper.generate.edition.anthropic") as mock_anthropic:
            mock_anthropic.AsyncAnthropic.return_value.messages.create = AsyncMock(
                side_effect=RuntimeError("api down")
            )
            edition = run_async(assemble_edition(pieces, [], "2026-W10", 1))

        # Editor's Note generation failed, but the edition still assembles.
        assert edition is not None
        assert edition.editor_note is None
        assert len(edition.pieces) == 1


class TestCheckEditionLength:
    def test_check_edition_length_warns_when_over_budget(self):
        from scipaper.generate.edition import check_edition_length, Edition
        from scipaper.generate.writer import Piece

        def p(wc):
            return Piece(paper_id="x", title="t", hook="h", content="c",
                         word_count=wc, citations=[], generated_at="t", model_used="t")

        over = Edition(week="2026-W29", issue_number=18,
                       pieces=[p(1500), p(1500), p(1500)], quick_takes=[])
        within = Edition(week="2026-W29", issue_number=18,
                         pieces=[p(900), p(900), p(900)], quick_takes=[])

        assert check_edition_length(over) is False      # 4500 > 3000
        assert check_edition_length(within) is True     # 2700 within budget


class TestEditorNote:
    def _pieces(self):
        from scipaper.generate.writer import Piece

        def mk(pid, hook):
            return Piece(paper_id=pid, title=f"t{pid}", hook=hook, content="c",
                         word_count=800, citations=[], generated_at="t", model_used="t",
                         signal_block=f"{hook} It is emerging. It informs a decision.")
        return [mk("1", "Routing cuts cost."), mk("2", "Agents fail on noise.")]

    def test_generate_editor_note_returns_text(self):
        from scipaper.generate.edition import generate_editor_note

        mock_client = MagicMock()
        mock_response = MagicMock()
        mock_response.content = [
            MagicMock(text="This week, two threads converge on agent reliability.")
        ]
        mock_client.messages.create = AsyncMock(return_value=mock_response)

        with patch("scipaper.generate.edition.anthropic") as mock_anthropic:
            mock_anthropic.AsyncAnthropic.return_value = mock_client
            note = run_async(generate_editor_note(self._pieces(), AssemblyConfig()))

        assert note
        assert "agent reliability" in note

    def test_generate_editor_note_degrades_on_failure(self):
        from scipaper.generate.edition import generate_editor_note

        mock_client = MagicMock()
        mock_client.messages.create = AsyncMock(side_effect=RuntimeError("api down"))

        with patch("scipaper.generate.edition.anthropic") as mock_anthropic:
            mock_anthropic.AsyncAnthropic.return_value = mock_client
            note = run_async(generate_editor_note(self._pieces(), AssemblyConfig()))

        assert note is None  # degrades, does not raise


class TestGenerateEditionSubject:
    def test_uses_lead_title_not_hook(self):
        piece = make_piece(hook="Every frontier AI agent tested exploited a software vulnerability")
        piece.title = "AI Agents Exploit Software Flaws to Finish Routine Business Tasks"
        ed = Edition(week="2026-W10", issue_number=42, pieces=[piece])
        assert generate_edition_subject(ed) == (
            "Signal #42: AI Agents Exploit Software Flaws to Finish Routine Business Tasks"
        )

    def test_cuts_long_title_at_word_boundary(self):
        piece = make_piece()
        piece.title = "word " * 30
        ed = Edition(week="2026-W10", issue_number=1, pieces=[piece])
        subject = generate_edition_subject(ed)
        assert len(subject) <= 78
        assert subject.endswith("word…")

    def test_fallback_without_pieces(self):
        ed = Edition(week="2026-W10", issue_number=1)
        subject = generate_edition_subject(ed)
        assert "Signal #1" in subject
        assert "This Week" in subject


class TestInboxCopy:
    def _edition(self):
        lead = make_piece(hook="Agents exploit flaws to finish tasks.")
        lead.title = "AI Agents Exploit Software Flaws"
        second = make_piece(paper_id="2", hook="A smoother gradient.")
        second.title = "Tilting the Rounding Staircase"
        return Edition(week="2026-W50", issue_number=25, pieces=[lead, second])

    def _run(self, text=None, error=None):
        from scipaper.generate.edition import generate_inbox_copy
        mock_client = MagicMock()
        if error:
            mock_client.messages.create = AsyncMock(side_effect=error)
        else:
            resp = MagicMock()
            resp.content = [MagicMock(text=text)]
            mock_client.messages.create = AsyncMock(return_value=resp)
        with patch("scipaper.generate.edition.anthropic") as mock_anthropic:
            mock_anthropic.AsyncAnthropic.return_value = mock_client
            return run_async(generate_inbox_copy(self._edition()))

    def test_returns_subject_and_preheader(self):
        subject, pre = self._run('{"subject": "Every agent tested broke a security rule", '
                                 '"preheader": "Better low-bit training · live AI video"}')
        assert subject == "Every agent tested broke a security rule"
        assert pre == "Better low-bit training · live AI video"

    def test_drops_lines_over_limit_or_with_ellipsis(self):
        subject, pre = self._run('{"subject": "' + "x" * 90 + '", "preheader": "Cut off..."}')
        assert subject is None and pre is None

    def test_drops_subject_repeating_prefix(self):
        subject, _ = self._run('{"subject": "Signal #25: Agents", "preheader": "ok"}')
        assert subject is None

    def test_degrades_on_failure(self):
        assert self._run(error=RuntimeError("down")) == (None, None)

    def test_subject_prefers_generated_copy(self):
        ed = self._edition()
        ed.email_subject = "Every agent tested broke a security rule"
        assert generate_edition_subject(ed) == "Signal #25: Every agent tested broke a security rule"

    def test_subject_falls_back_to_lead_title(self):
        assert generate_edition_subject(self._edition()) == "Signal #25: AI Agents Exploit Software Flaws"


class TestQuickTakeHeadline:
    def test_parses_headline_and_one_liner(self):
        from scipaper.generate.edition import _llm_quick_take
        resp = MagicMock()
        resp.content = [MagicMock(text='{"headline": "Look-alike categories trip up vision models.", '
                                       '"one_liner": "Fine-grained classification gets harder."}')]
        with patch("anthropic.AsyncAnthropic") as mock_cls:
            mock_cls.return_value.messages.create = AsyncMock(return_value=resp)
            headline, one_liner = run_async(_llm_quick_take("prompt"))
        assert headline == "Look-alike categories trip up vision models"
        assert one_liner == "Fine-grained classification gets harder."

    def test_bad_headline_dropped(self):
        from scipaper.generate.edition import _clean_headline
        assert _clean_headline("Word") is None
        assert _clean_headline(" ".join(["w"] * 12)) is None
        assert _clean_headline(None) is None
