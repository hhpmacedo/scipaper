"""
Email delivery for Signal editions via Buttondown API.

Buttondown manages subscribers — this module creates and sends the email.
Every piece renders as a preview (hook + key result + "Read the full piece" link);
full text lives on the web edition.
"""

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from html import escape
from typing import List, Optional

import httpx

from ..generate.edition import (
    PREHEADER_MAX_CHARS,
    Edition,
    QuickTake,
    generate_edition_subject,
)
from ..generate.writer import Piece
from ..retry import api_retry
from ..text_utils import strip_leading_hook
from .format import abs_url, reading_minutes

logger = logging.getLogger(__name__)


@dataclass
class ButtondownConfig:
    """Buttondown API configuration."""
    api_key: Optional[str] = None
    api_url: str = "https://api.buttondown.com"


@dataclass
class DeliveryReport:
    """Report on email delivery to Buttondown."""
    edition_week: str
    sent: bool
    buttondown_id: Optional[str] = None
    errors: List[str] = field(default_factory=list)
    sent_at: Optional[str] = None


# ── HTML Rendering ────────────────────────────────────────────────────


def render_edition_html(edition: Edition, web_base_url: str) -> str:
    """
    Render edition to HTML email.

    Layout:
    - Issue summary block at top (one line per piece from signal_block)
    - Every piece, lead included: title + hook + key result + meta + link to web
    """
    # Issue summary: one sentence per piece from signal_block
    issue_summary_html = _render_issue_summary_html(edition)

    pieces_html = [
        _render_piece_preview_html(piece, edition.week, web_base_url, is_lead=(i == 0))
        for i, piece in enumerate(edition.pieces)
    ]

    quick_takes_html = _render_quick_takes_html(edition.quick_takes)

    html = f"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1.0"></head>
<body style="font-family: Georgia, 'Times New Roman', serif; max-width: 640px; margin: 0 auto; padding: 20px; color: #1a1a1a; line-height: 1.6;">
<!-- No masthead: Buttondown's template already shows the title, tagline and date. -->
{issue_summary_html}

{"".join(pieces_html)}

{quick_takes_html}

<div style="margin-top: 40px; padding-top: 20px; border-top: 1px solid #ddd; text-align: center; color: #999; font-size: 12px;">
<p>Signal #{edition.issue_number} &middot; {edition.total_words} words &middot; {len(edition.pieces)} pieces</p>
</div>
</body>
</html>"""

    return html


def _read_url(piece: Piece, week: str, web_base_url: str) -> str:
    return f"{web_base_url}/editions/{week}.html#{piece.paper_id}"


def _preview_summary(piece: Piece) -> str:
    """One sentence on what's inside: key result, else signal block lead, else first paragraph."""
    sa = piece.structured_abstract or {}
    if sa.get("key_result", "").strip():
        return sa["key_result"].strip()
    if piece.signal_block and piece.signal_block.strip():
        first = piece.signal_block.strip().split(". ")[0]
        return first if first.endswith(".") else first + "."
    para = _extract_first_paragraph(strip_leading_hook(piece.content, piece.hook))
    return para.replace("**", "").replace("`", "")


def _preview_meta(piece: Piece) -> str:
    """'Why now: ... · 5 min read' — muted metadata line."""
    parts = []
    note = getattr(piece, "relevance_note", None)
    if note and note.strip():
        parts.append(note.strip().rstrip("."))
    parts.append(f"{reading_minutes(piece.word_count)} min read")
    return " · ".join(parts)


def _render_piece_preview_html(
    piece: Piece, week: str, web_base_url: str, is_lead: bool = False
) -> str:
    """Render a piece as a preview: catchy hook + what's inside + link to the full piece."""
    url = escape(_read_url(piece, week, web_base_url))
    title_size = "24px" if is_lead else "20px"
    summary = _preview_summary(piece)
    summary_html = (
        f'<p style="margin: 0 0 10px; font-size: 16px; color: #1a1a1a;">'
        f'<strong>Key result:</strong> {escape(summary)}</p>'
        if summary
        else ""
    )
    return (
        f'<article id="{escape(piece.paper_id)}" style="margin-top: 32px; padding-bottom: 24px; '
        f'border-bottom: 1px solid #eee;">'
        f'<h2 style="font-size: {title_size}; line-height: 1.3; margin: 0 0 8px;">'
        f'<a href="{url}" style="color: #1a1a1a; text-decoration: none;">{escape(piece.title)}</a></h2>'
        f'<p style="font-size: 17px; font-style: italic; color: #333; margin: 0 0 12px;">'
        f'{escape(piece.hook)}</p>'
        f'{summary_html}'
        f'<p style="font-family: Helvetica Neue, Arial, sans-serif; font-size: 13px; '
        f'color: #888; margin: 0 0 12px;">{escape(_preview_meta(piece))}</p>'
        f'<p style="margin: 0;">'
        f'<a href="{url}" style="color: #000; font-weight: 600;">Read the full piece &rarr;</a>'
        f'</p>'
        f'</article>'
    )


def _render_issue_summary_html(edition: Edition) -> str:
    """Render the issue-level lead block.

    When the edition has a machine-generated editor's note, render it as the lead —
    the most accessible text at the top of the email. Otherwise fall back to the
    existing one-sentence-per-piece bullet summary.
    """
    if getattr(edition, "editor_note", None) and edition.editor_note.strip():
        return (
            f'<div style="margin: 24px 0; padding: 16px 20px; border: 2px solid #000; background: #fff;">'
            f'<p style="font-family: Helvetica Neue, Arial, sans-serif; font-size: 11px; '
            f'font-weight: 700; text-transform: uppercase; letter-spacing: 2px; color: #666; margin: 0 0 12px;">'
            f'This week in Signal</p>'
            f'<p style="font-size: 17px; line-height: 1.5; margin: 0; color: #1a1a1a;">'
            f'{escape(edition.editor_note.strip())}</p>'
            f'</div>'
        )

    lines = []
    for piece in edition.pieces:
        if piece.signal_block and piece.signal_block.strip():
            first_sentence = piece.signal_block.strip().split(". ")[0]
            if not first_sentence.endswith("."):
                first_sentence += "."
            lines.append(
                f'<li style="padding: 8px 0; border-bottom: 1px solid #e0e0e0; '
                f'font-size: 15px; color: #222;">{escape(first_sentence)}</li>'
            )
        elif piece.hook:
            lines.append(
                f'<li style="padding: 8px 0; border-bottom: 1px solid #e0e0e0; '
                f'font-size: 15px; color: #222;">{escape(piece.hook)}</li>'
            )
    if not lines:
        return ""
    return (
        f'<div style="margin: 24px 0; padding: 16px 20px; border: 2px solid #000; background: #fff;">'
        f'<p style="font-family: Helvetica Neue, Arial, sans-serif; font-size: 11px; '
        f'font-weight: 700; text-transform: uppercase; letter-spacing: 2px; color: #666; margin: 0 0 12px;">'
        f'This week in Signal</p>'
        f'<ul style="list-style: none; padding: 0; margin: 0;">{"".join(lines)}</ul>'
        f'</div>'
    )


def _extract_first_paragraph(content: str) -> str:
    """Extract the first non-header paragraph from content."""
    paragraphs = content.split("\n\n")
    for para in paragraphs:
        para = para.strip()
        if not para:
            continue
        # Skip section headers
        if para.startswith("## ") or (para.startswith("**") and para.endswith("**")):
            continue
        # Skip markdown lists: not prose, and they render badly as a teaser
        if para.startswith(("- ", "* ")):
            continue
        return para
    return ""


def _render_quick_takes_html(quick_takes: List[QuickTake]) -> str:
    """Render Quick Takes section to HTML."""
    if not quick_takes:
        return ""

    qt_items = []
    for qt in quick_takes:
        link = escape(abs_url(qt.paper_url, qt.paper_id))
        if getattr(qt, "headline", None):
            qt_items.append(
                f'<li style="margin-bottom: 14px;">'
                f'<strong style="color: #1a1a1a;">{escape(qt.headline)}</strong>'
                f'<br><span style="color: #333; font-size: 15px;">{escape(qt.one_liner)}</span>'
                f'<br><a href="{link}" style="color: #777; font-size: 13px;">{escape(qt.title)}</a>'
                f'</li>'
            )
        else:
            qt_items.append(
                f'<li style="margin-bottom: 12px;">'
                f'<a href="{link}" style="color: #1a1a1a; '
                f'font-weight: 600; text-decoration: none;">{escape(qt.title)}</a>'
                f'<br><span style="color: #555; font-size: 14px;">{escape(qt.one_liner)}</span>'
                f'</li>'
            )

    return (
        '<div style="margin-top: 40px; padding-top: 24px; border-top: 1px solid #ddd;">'
        '<h2 style="font-size: 20px; color: #333;">Quick Takes</h2>'
        f'<ul style="padding-left: 20px;">{"".join(qt_items)}</ul>'
        '</div>'
    )


# ── Plain Text Rendering ──────────────────────────────────────────────


def render_edition_text(edition: Edition, web_base_url: str) -> str:
    """
    Render edition to plain text. Mirrors the HTML: every piece is a preview
    (hook + key result + meta + link to the full piece on the web).
    """
    lines = []
    lines.append("=" * 50)
    lines.append("SIGNAL — AI Research for the Curious")
    lines.append(f"Issue #{edition.issue_number} · {edition.week}")
    lines.append("=" * 50)
    lines.append("")

    if getattr(edition, "editor_note", None) and edition.editor_note.strip():
        lines.append(edition.editor_note.strip())
        lines.append("")

    for i, piece in enumerate(edition.pieces):
        if i > 0:
            lines.append("")
            lines.append("-" * 40)
            lines.append("")

        lines.append(piece.title.upper())
        lines.append("")
        lines.append(piece.hook)
        lines.append("")
        summary = _preview_summary(piece)
        if summary:
            lines.append(f"Key result: {summary}")
            lines.append("")
        lines.append(_preview_meta(piece))
        lines.append(f"Read the full piece: {_read_url(piece, edition.week, web_base_url)}")

    if edition.quick_takes:
        lines.append("")
        lines.append("-" * 40)
        lines.append("QUICK TAKES")
        lines.append("-" * 40)
        lines.append("")
        for qt in edition.quick_takes:
            if getattr(qt, "headline", None):
                lines.append(f"• {qt.headline}")
                lines.append(f"  {qt.one_liner}")
                lines.append(f"  {qt.title}")
            else:
                lines.append(f"• {qt.title}")
                lines.append(f"  {qt.one_liner}")
            lines.append(f"  {abs_url(qt.paper_url, qt.paper_id)}")
            lines.append("")

    lines.append("=" * 50)
    lines.append(
        f"Signal #{edition.issue_number} · "
        f"{edition.total_words} words · "
        f"{len(edition.pieces)} pieces"
    )

    return "\n".join(lines)


def generate_edition_preheader(edition: Edition) -> str:
    """
    Inbox preview text (the line under the subject). Uses the machine-written
    `email_preheader` when present; otherwise lists what else is inside, shortened
    to fit what inboxes show (~110 characters).
    """
    if getattr(edition, "email_preheader", None):
        return edition.email_preheader
    others = [p.title for p in edition.pieces[1:]]
    n_qt = len(edition.quick_takes)
    qt = f"{n_qt} quick take{'s' if n_qt != 1 else ''}" if n_qt else ""
    if others:
        full = "Also inside: " + " · ".join(others) + (f" · plus {qt}" if qt else "")
        if len(full) <= PREHEADER_MAX_CHARS:
            return full
        rest = len(others) - 1
        short = f"Also inside: {others[0]}" + (f" · and {rest} more stories" if rest else "")
        if len(short) <= PREHEADER_MAX_CHARS:
            return short
        return f"{len(others)} more stories" + (f" and {qt}" if qt else "") + " inside"
    if edition.pieces:
        return _preview_summary(edition.pieces[0])
    return ""


# ── Buttondown API ────────────────────────────────────────────────────


@api_retry
async def _post_to_buttondown(
    api_url: str,
    api_key: str,
    subject: str,
    body: str,
    description: Optional[str] = None,
) -> dict:
    """
    POST an email to Buttondown for immediate send. Decorated with api_retry so transient
    network errors (connection refused, timeouts) are retried automatically.
    """
    payload = {"subject": subject, "body": body, "status": "about_to_send"}
    if description:
        payload["description"] = description
    async with httpx.AsyncClient() as client:
        response = await client.post(
            f"{api_url}/v1/emails",
            headers={
                "Authorization": f"Token {api_key}",
                "Content-Type": "application/json",
                "X-Buttondown-Live-Dangerously": "true",
            },
            json=payload,
        )
        response.raise_for_status()
        return response.json()


async def send_edition_email(
    edition: Edition,
    config: ButtondownConfig,
    web_base_url: str,
) -> DeliveryReport:
    """
    Send edition to Buttondown for immediate delivery.

    Buttondown manages subscribers — no subscriber list needed here.
    Creates an email via POST /v1/emails with status="about_to_send".

    Returns DeliveryReport with sent=True on success.
    """
    if not config.api_key:
        raise ValueError("ButtondownConfig.api_key is required to send email")

    html = render_edition_html(edition, web_base_url)
    subject = generate_edition_subject(edition)
    preheader = generate_edition_preheader(edition)

    errors: List[str] = []
    buttondown_id: Optional[str] = None
    sent = False

    try:
        try:
            data = await _post_to_buttondown(
                api_url=config.api_url,
                api_key=config.api_key,
                subject=subject,
                body=html,
                description=preheader,
            )
        except httpx.HTTPStatusError as e:
            # If Buttondown rejects the payload, retry once without the preview
            # text rather than lose the send.
            if not preheader or e.response.status_code not in (400, 422):
                raise
            logger.warning(f"Buttondown rejected description ({e}); retrying without it")
            data = await _post_to_buttondown(
                api_url=config.api_url,
                api_key=config.api_key,
                subject=subject,
                body=html,
            )
        buttondown_id = data.get("id")
        sent = True
        logger.info(
            f"Buttondown email created for {edition.week}: id={buttondown_id}"
        )
    except Exception as e:
        errors.append(str(e))
        logger.error(f"Buttondown email failed for {edition.week}: {e}")

    return DeliveryReport(
        edition_week=edition.week,
        sent=sent,
        buttondown_id=buttondown_id,
        errors=errors,
        sent_at=datetime.now(timezone.utc).isoformat() if sent else None,
    )
