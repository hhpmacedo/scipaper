"""
Tests for the Buttondown email publishing module.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from .conftest import run_async

from scipaper.publish.email import (
    ButtondownConfig,
    generate_edition_preheader,
    render_edition_html,
    render_edition_text,
    send_edition_email,
)
from scipaper.generate.edition import Edition, QuickTake
from scipaper.generate.writer import Piece


def make_piece(
    paper_id="2403.12345",
    title="Test Piece",
    hook="A test hook.",
    content=None,
):
    return Piece(
        paper_id=paper_id,
        title=title,
        hook=hook,
        content=content or "## The Problem\nProblem text.\n\nMore problem text.\n\n## What They Did\nApproach text.",
        word_count=8,
        citations=[],
        generated_at="2025-01-01",
        model_used="test",
    )


def make_edition(**kwargs):
    defaults = dict(
        week="2026-W10",
        issue_number=1,
        pieces=[make_piece()],
        quick_takes=[
            QuickTake(
                paper_id="qt1",
                title="Quick Take Paper",
                one_liner="A brief summary.",
                paper_url="https://arxiv.org/abs/qt1",
            )
        ],
        total_words=100,
    )
    defaults.update(kwargs)
    return Edition(**defaults)


WEB_BASE_URL = "https://signal.example.com"


class TestPreviewRendering:
    """Every piece, lead included, renders as a preview: hook + key result + link."""

    def test_lead_piece_rendered_as_preview(self):
        lead = make_piece(paper_id="lead-id", title="Lead Paper", hook="Lead hook.")
        lead.structured_abstract = {"key_result": "Accuracy rose from 40% to 90%."}
        edition = make_edition(pieces=[lead, make_piece(paper_id="sec-id")])

        html = render_edition_html(edition, WEB_BASE_URL)

        assert "Lead hook." in html
        assert "Accuracy rose from 40% to 90%." in html
        assert f"{WEB_BASE_URL}/editions/2026-W10.html#lead-id" in html
        # Body text stays on the web
        assert "Approach text." not in html

    def test_every_piece_links_to_web(self):
        lead = make_piece(paper_id="lead-id")
        secondary = make_piece(paper_id="sec-id")
        edition = make_edition(pieces=[lead, secondary])

        html = render_edition_html(edition, WEB_BASE_URL)

        assert html.count("Read the full piece") == 2
        assert f"{WEB_BASE_URL}/editions/2026-W10.html#sec-id" in html

    def test_title_links_to_web_anchor(self):
        edition = make_edition(pieces=[make_piece(paper_id="only-id", title="Only Paper")])
        html = render_edition_html(edition, WEB_BASE_URL)
        assert f'href="{WEB_BASE_URL}/editions/2026-W10.html#only-id"' in html
        assert ">Only Paper</a>" in html

    def test_summary_falls_back_to_signal_block_then_first_paragraph(self):
        with_signal = make_piece(paper_id="a")
        with_signal.signal_block = "Agents now debug their own data. More detail here."
        bare = make_piece(paper_id="b")
        edition = make_edition(pieces=[with_signal, bare])

        html = render_edition_html(edition, WEB_BASE_URL)

        assert "Agents now debug their own data." in html
        assert "More detail here." not in html
        assert "More problem text." in html  # first prose paragraph fallback for `bare`

    def test_reading_time_shown(self):
        piece = make_piece()
        piece.word_count = 1150
        html = render_edition_html(make_edition(pieces=[piece]), WEB_BASE_URL)
        assert "5 min read" in html

    def test_relevance_note_rendered_when_present(self):
        lead = make_piece(paper_id="lead-id")
        lead.relevance_note = "Why now: 120 upvotes on Hugging Face Papers."
        edition = make_edition(pieces=[lead])

        html = render_edition_html(edition, WEB_BASE_URL)

        assert "Why now: 120 upvotes on Hugging Face Papers" in html

    def test_no_relevance_note_when_absent(self):
        lead = make_piece(paper_id="lead-id")
        lead.relevance_note = None
        edition = make_edition(pieces=[lead])

        html = render_edition_html(edition, WEB_BASE_URL)

        assert "Why now:" not in html

    def test_quick_takes_rendered(self):
        """Quick Takes section should appear with titles and summaries."""
        edition = make_edition()
        html = render_edition_html(edition, WEB_BASE_URL)

        assert "Quick Takes" in html
        assert "Quick Take Paper" in html
        assert "A brief summary." in html

    def test_no_quick_takes(self):
        """Edition with no quick takes should not have Quick Takes section."""
        edition = make_edition(quick_takes=[])
        html = render_edition_html(edition, WEB_BASE_URL)
        assert "Quick Takes" not in html

    def test_no_duplicate_masthead(self):
        """Buttondown renders the masthead; the body must not repeat it."""
        html = render_edition_html(make_edition(), WEB_BASE_URL)
        assert "<h1" not in html
        assert "AI Research for the Curious" not in html
        assert "Signal #1" in html  # issue number still in the footer

    def test_valid_html_structure(self):
        """Output should be valid HTML with DOCTYPE and closing tag."""
        edition = make_edition()
        html = render_edition_html(edition, WEB_BASE_URL)

        assert html.startswith("<!DOCTYPE html>")
        assert "</html>" in html

    def test_editor_note_in_email_html(self):
        """When editor_note is present, it should render as the lead in the email."""
        edition = make_edition(editor_note="This week, one clear throughline about agents.")
        html = render_edition_html(edition, WEB_BASE_URL)
        assert "This week, one clear throughline about agents." in html


    def test_body_markdown_never_reaches_email(self):
        content = "## The Problem\n\n- **Forced choice.** item\n- other"
        edition = make_edition(pieces=[make_piece(content=content)])
        html = render_edition_html(edition, WEB_BASE_URL)
        assert "**" not in html


class TestPlainTextRendering:
    """Tests for the hybrid plain text rendering."""

    def test_header_present(self):
        """Plain text should include SIGNAL header with issue and week."""
        edition = make_edition()
        text = render_edition_text(edition, WEB_BASE_URL)

        assert "SIGNAL" in text
        assert "Issue #1" in text
        assert "2026-W10" in text

    def test_lead_piece_is_preview(self):
        """Lead piece shows title, hook and key result, not the full body."""
        piece = make_piece()
        piece.structured_abstract = {"key_result": "It worked."}
        text = render_edition_text(make_edition(pieces=[piece]), WEB_BASE_URL)

        assert "TEST PIECE" in text
        assert "Key result: It worked." in text
        assert "Approach text." not in text

    def test_every_piece_has_link(self):
        """Every piece should end with a link to the full piece on the web."""
        lead = make_piece(paper_id="lead-id", title="Lead Paper", hook="Lead hook.")
        secondary = make_piece(paper_id="sec-id", title="Secondary Paper", hook="Secondary hook.")
        edition = make_edition(pieces=[lead, secondary])

        text = render_edition_text(edition, WEB_BASE_URL)

        assert text.count("Read the full piece:") == 2
        assert f"{WEB_BASE_URL}/editions/2026-W10.html#sec-id" in text

    def test_quick_takes_present(self):
        """Quick Takes section should appear in plain text."""
        edition = make_edition()
        text = render_edition_text(edition, WEB_BASE_URL)

        assert "QUICK TAKES" in text
        assert "Quick Take Paper" in text

    def test_email_text_does_not_duplicate_hook(self):
        # In plain text the hook is printed once as its own line (the byline),
        # so without the fix it appears twice: once as the byline and again as
        # the opening line of the rendered body. The fix strips the duplicated
        # leading paragraph, leaving exactly one occurrence.
        hook = "Models fail on most realistic tasks."
        content = (
            f"{hook}\n\n"
            "## The Problem\nProblem text.\n\n"
            "## What They Did\nApproach text.\n\n"
            "## The Results\nResults text.\n\n"
            "## Why It Matters\nMatters text."
        )
        piece = make_piece(hook=hook, content=content)
        edition = make_edition(pieces=[piece])

        text = render_edition_text(edition, WEB_BASE_URL)

        assert text.count(hook) == 1

    def test_editor_note_in_email_text(self):
        """When editor_note is present, it should appear at the top, before the first piece."""
        edition = make_edition(editor_note="This week, one clear throughline about agents.")
        text = render_edition_text(edition, WEB_BASE_URL)

        note = "This week, one clear throughline about agents."
        assert note in text
        assert text.index(note) < text.index(edition.pieces[0].title.upper())

    def test_no_editor_note_unchanged_in_email_text(self):
        """Without editor_note, plain text output should not gain any new content."""
        edition = make_edition()  # no editor_note
        text = render_edition_text(edition, WEB_BASE_URL)

        assert "This week" not in text


class TestPreheader:
    def test_lists_other_pieces_and_quick_takes(self):
        edition = make_edition(pieces=[
            make_piece(paper_id="a", title="Lead"),
            make_piece(paper_id="b", title="Second"),
            make_piece(paper_id="c", title="Third"),
        ])
        assert generate_edition_preheader(edition) == (
            "Also inside: Second · Third · plus 1 quick take"
        )

    def test_single_piece_uses_key_result(self):
        piece = make_piece()
        piece.structured_abstract = {"key_result": "It worked."}
        edition = make_edition(pieces=[piece], quick_takes=[])
        assert generate_edition_preheader(edition) == "It worked."


class TestButtondownConfig:
    """Tests for ButtondownConfig dataclass."""

    def test_defaults(self):
        """ButtondownConfig should have sensible defaults."""
        config = ButtondownConfig()

        assert config.api_key is None
        assert config.api_url == "https://api.buttondown.com"

    def test_custom_api_key(self):
        """ButtondownConfig should accept api_key."""
        config = ButtondownConfig(api_key="bd_test_key_123")

        assert config.api_key == "bd_test_key_123"
        assert config.api_url == "https://api.buttondown.com"

    def test_custom_api_url(self):
        """ButtondownConfig should accept custom api_url."""
        config = ButtondownConfig(api_key="key", api_url="https://custom.buttondown.com")

        assert config.api_url == "https://custom.buttondown.com"


class TestSendEditionEmail:
    """Tests for send_edition_email Buttondown integration."""

    def test_requires_api_key(self):
        """send_edition_email should raise ValueError if api_key is missing."""
        edition = make_edition()
        config = ButtondownConfig(api_key=None)

        with pytest.raises(ValueError, match="api_key"):
            run_async(send_edition_email(edition, config, WEB_BASE_URL))

    def test_sends_to_buttondown_api(self):
        """send_edition_email should POST to Buttondown /v1/emails endpoint."""
        edition = make_edition()
        config = ButtondownConfig(api_key="bd_test_key")

        mock_response = MagicMock()
        mock_response.status_code = 201
        mock_response.json.return_value = {"id": "email-abc-123", "status": "draft"}
        mock_response.raise_for_status = MagicMock()

        with patch("httpx.AsyncClient") as mock_client_cls:
            mock_client = AsyncMock()
            mock_client_cls.return_value.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client_cls.return_value.__aexit__ = AsyncMock(return_value=False)
            mock_client.post = AsyncMock(return_value=mock_response)

            run_async(send_edition_email(edition, config, WEB_BASE_URL))

        # Verify it POSTed to the right endpoint
        call_args = mock_client.post.call_args
        assert "/v1/emails" in call_args[0][0]
        assert call_args[1]["headers"]["Authorization"] == "Token bd_test_key"

        # Verify payload structure
        payload = call_args[1]["json"]
        assert "subject" in payload
        assert "body" in payload
        assert payload["status"] == "about_to_send"
        assert payload["description"] == generate_edition_preheader(edition)

    def test_delivery_report_on_success(self):
        """Successful send should return a DeliveryReport with sent=True."""
        edition = make_edition()
        config = ButtondownConfig(api_key="bd_test_key")

        mock_response = MagicMock()
        mock_response.status_code = 201
        mock_response.json.return_value = {"id": "email-abc-123"}
        mock_response.raise_for_status = MagicMock()

        with patch("httpx.AsyncClient") as mock_client_cls:
            mock_client = AsyncMock()
            mock_client_cls.return_value.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client_cls.return_value.__aexit__ = AsyncMock(return_value=False)
            mock_client.post = AsyncMock(return_value=mock_response)

            report = run_async(send_edition_email(edition, config, WEB_BASE_URL))

        assert report.sent is True
        assert report.edition_week == "2026-W10"
        assert report.buttondown_id == "email-abc-123"
        assert report.errors == []
        assert report.sent_at is not None

    def test_handles_api_error(self):
        """API errors should produce a DeliveryReport with sent=False and errors recorded."""
        edition = make_edition()
        config = ButtondownConfig(api_key="bd_test_key")

        import httpx

        with patch("httpx.AsyncClient") as mock_client_cls:
            mock_client = AsyncMock()
            mock_client_cls.return_value.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client_cls.return_value.__aexit__ = AsyncMock(return_value=False)
            mock_client.post = AsyncMock(side_effect=httpx.HTTPStatusError(
                "403 Forbidden",
                request=MagicMock(),
                response=MagicMock(status_code=403),
            ))

            report = run_async(send_edition_email(edition, config, WEB_BASE_URL))

        assert report.sent is False
        assert len(report.errors) > 0


    def test_retries_without_description_on_400(self):
        """If Buttondown rejects the payload, resend once without the preview text."""
        import httpx

        edition = make_edition()
        config = ButtondownConfig(api_key="bd_test_key")

        ok = MagicMock()
        ok.json.return_value = {"id": "email-1"}
        ok.raise_for_status = MagicMock()
        bad = MagicMock()
        bad.raise_for_status = MagicMock(side_effect=httpx.HTTPStatusError(
            "400", request=MagicMock(), response=MagicMock(status_code=400),
        ))

        with patch("httpx.AsyncClient") as mock_client_cls:
            mock_client = AsyncMock()
            mock_client_cls.return_value.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client_cls.return_value.__aexit__ = AsyncMock(return_value=False)
            mock_client.post = AsyncMock(side_effect=[bad, ok])

            report = run_async(send_edition_email(edition, config, WEB_BASE_URL))

        assert report.sent is True
        first, second = [c[1]["json"] for c in mock_client.post.call_args_list]
        assert "description" in first
        assert "description" not in second


class TestPreheaderFallbacks:
    def test_uses_generated_preheader(self):
        edition = make_edition()
        edition.email_preheader = "Better low-bit training · live AI video"
        assert generate_edition_preheader(edition) == "Better low-bit training · live AI video"

    def test_long_titles_are_shortened_to_fit(self):
        pieces = [make_piece(paper_id=str(i), title=f"A Fairly Long Research Title Number {i} About Things")
                  for i in range(4)]
        edition = make_edition(pieces=pieces)
        pre = generate_edition_preheader(edition)
        assert len(pre) <= 110
        assert pre == "Also inside: A Fairly Long Research Title Number 1 About Things · and 2 more stories"


class TestQuickTakeHeadlinesEmail:
    def test_headline_in_html_and_text(self):
        qt = QuickTake(paper_id="q", title="Paper Title", one_liner="Sentence.",
                       paper_url="https://arxiv.org/abs/q", headline="Skim line")
        edition = make_edition(quick_takes=[qt])
        html = render_edition_html(edition, WEB_BASE_URL)
        text = render_edition_text(edition, WEB_BASE_URL)
        assert ">Skim line</strong>" in html
        assert "• Skim line" in text and "  Paper Title" in text
