"""
Edition assembly from generated pieces.
"""

import json
import logging
import re
from dataclasses import dataclass, field
from typing import List, Optional, Tuple
from datetime import datetime, timezone

import anthropic

from .writer import Piece
from ..config import DEFAULT_FAST_MODEL, get_config
from ..curate.models import ScoredPaper
from ..retry import api_retry
from ..text_utils import extract_anthropic_text

logger = logging.getLogger(__name__)


QUICK_TAKE_PROMPT = """Write a Quick Take for a Signal newsletter. Signal explains AI research to software engineers and PMs who use AI but don't read papers.

A Quick Take has two parts:
1. "headline": 5 to 8 words stating what the paper found, in plain language, no ending period. It is shown in bold above the sentence, so readers can skim the list.
2. "one_liner": ONE sentence (occasionally two) in this format:
[Brief context] — [specific finding or result with a concrete number if available].
The headline and the sentence must not open with the same words.

Rules:
- Must include what the paper FOUND, not what it STUDIED.
- Never use abstract-level descriptions like "researchers explore X" or "this paper studies Y".
- Never use banned words: revolutionary, groundbreaking, breakthrough, game-changing.
- If the paper has a concrete number, include it.

BAD: "Traditional vision-language models struggle with contrastive fine-grained taxonomic reasoning."
GOOD: "Fine-grained image classification gets harder when categories share visual features — a new benchmark shows top models drop 34 percentage points compared to standard classification tests."
GOOD headline: "Look-alike categories trip up vision models"

Paper Title: {title}
Paper Abstract: {abstract}

Return ONLY a JSON object:
{{"headline": "<5 to 8 word headline>", "one_liner": "<your one-sentence quick take>"}}
"""


EDITOR_NOTE_PROMPT = """You are the editor of Signal, a weekly newsletter that explains AI research to software engineers and PMs who use AI daily but don't read papers.

Write a 60-100 word "Editor's Note" that opens this week's edition. It must:
- Find the genuine throughline across the pieces below (a shared tension, a theme, or a useful contrast) — do NOT just list them.
- Be the MOST accessible text in the issue: plain language, no jargon, no piece titles dumped in a row.
- Have a point of view — what this week means for someone building with or deciding on AI.
- Zero hype. No "revolutionary", "breakthrough", "game-changing". State things plainly.
- End with one sentence orienting the reader ("If you read one thing this week...").

This week's pieces (hook — signal block):
{pieces_block}

Return ONLY the note text, no preamble, no heading."""


INBOX_COPY_PROMPT = """You write the inbox copy for Signal, a weekly newsletter that explains AI research to software engineers and PMs who use AI daily but don't read papers.

Write two lines:
1. "subject": the email subject after the fixed prefix "Signal #N: ". At most {subject_max} characters. About the lead piece. Make a reader want to open it: state the surprising finding plainly, as a complete phrase. No clickbait, no questions, no hype words ("revolutionary", "breakthrough", "game-changing"), no trailing ellipsis.
2. "preheader": the preview line inboxes show under the subject. At most {preheader_max} characters. Say what else is inside: two to four short topic labels for the other pieces (2 to 5 words each, plain language, not their full titles), separated by " · ". Do not repeat the subject.

Lead piece:
- Title: {lead_title}
- Hook: {lead_hook}

Other pieces (title — hook):
{others_block}

Quick takes: {n_quick_takes}

Return ONLY a JSON object:
{{"subject": "...", "preheader": "..."}}"""

SUBJECT_MAX_CHARS = 78
PREHEADER_MAX_CHARS = 110


@dataclass
class QuickTake:
    """Brief summary for runners-up papers."""
    paper_id: str
    title: str
    one_liner: str
    paper_url: str
    headline: Optional[str] = None  # 5-8 word skim line shown in bold; None for fallbacks


@dataclass
class Edition:
    """A complete edition ready for publishing."""
    week: str  # ISO week: 2026-W10
    issue_number: int

    # Main pieces (3-5)
    pieces: List[Piece] = field(default_factory=list)

    # Brief mentions (2-5)
    quick_takes: List[QuickTake] = field(default_factory=list)

    # Metadata
    created_at: Optional[datetime] = None
    published_at: Optional[datetime] = None

    # Stats
    total_words: int = 0
    papers_considered: int = 0
    papers_rejected: int = 0

    # Machine-generated connective throughline shown at the top of the edition.
    editor_note: Optional[str] = None

    # Machine-written inbox copy; renderers fall back to deterministic text when None.
    email_subject: Optional[str] = None  # without the "Signal #N: " prefix
    email_preheader: Optional[str] = None

    def __post_init__(self):
        if self.created_at is None:
            self.created_at = datetime.now(timezone.utc)


@dataclass
class AssemblyConfig:
    """Configuration for edition assembly."""
    max_pieces: int = 5
    max_quick_takes: int = 5
    target_word_count: int = 5000


EDITION_WORD_BUDGET = 3000


def check_edition_length(edition: "Edition", budget: int = EDITION_WORD_BUDGET) -> bool:
    """
    Return True if the edition's total feature word count is within budget.

    Non-fatal: logs a warning (does not raise) when over budget. The edition
    still ships regardless of the result — this check must never block a
    publish.
    """
    total = sum(p.word_count for p in edition.pieces)
    if total > budget:
        logger.warning(
            f"Edition {edition.week} is {total} words (> {budget} budget); "
            f"tighten the longest pieces."
        )
        return False
    return True


async def assemble_edition(
    pieces: List[Piece],
    runners_up: List[ScoredPaper],
    week: str,
    issue_number: int,
    config: Optional[AssemblyConfig] = None,
    recent_editions: Optional[List[dict]] = None,
) -> Edition:
    """
    Assemble an edition from generated pieces.

    1. Order pieces by importance (lead first)
    2. Generate Quick Takes for runners-up
    3. Calculate stats
    4. Return complete Edition object
    """
    config = config or AssemblyConfig()

    # Sort pieces (assume first piece is lead, rest by order)
    ordered_pieces = pieces[:config.max_pieces]

    # Generate Quick Takes
    quick_takes = []
    for paper in runners_up[:config.max_quick_takes]:
        try:
            qt = await generate_quick_take(paper, config)
            quick_takes.append(qt)
        except Exception as e:
            logger.warning(f"Quick take failed for {paper.paper.arxiv_id}: {e}")
            # Use fallback quick take
            qt = _fallback_quick_take(paper)
            quick_takes.append(qt)

    # Calculate total words
    total_words = sum(p.word_count for p in ordered_pieces)

    edition = Edition(
        week=week,
        issue_number=issue_number,
        pieces=ordered_pieces,
        quick_takes=quick_takes,
        total_words=total_words,
    )

    logger.info(
        f"Assembled edition {week}: "
        f"{len(ordered_pieces)} pieces, "
        f"{len(quick_takes)} quick takes, "
        f"{total_words} words"
    )

    # Autonomous, degradable Editor's Note: never raises, returns None on
    # any failure so the edition still assembles and ships.
    edition.editor_note = await generate_editor_note(
        edition.pieces, config, recent_editions=recent_editions
    )

    edition.email_subject, edition.email_preheader = await generate_inbox_copy(edition)

    # Non-fatal length check: logs a warning if over budget but never blocks
    # publishing.
    check_edition_length(edition)

    return edition


async def generate_quick_take(
    paper: ScoredPaper,
    config: Optional[AssemblyConfig] = None,
    llm_provider: str = "anthropic",
    llm_model: Optional[str] = None,
    anthropic_api_key: Optional[str] = None,
    openai_api_key: Optional[str] = None,
) -> QuickTake:
    """Generate a brief summary for a runner-up paper using LLM."""
    prompt = QUICK_TAKE_PROMPT.format(
        title=paper.paper.title,
        abstract=paper.paper.abstract[:1000],  # Cap abstract to avoid token waste
    )

    try:
        headline, one_liner = await _llm_quick_take(
            prompt,
            provider=llm_provider,
            model=llm_model,
            anthropic_api_key=anthropic_api_key,
            openai_api_key=openai_api_key,
        )
        return QuickTake(
            paper_id=paper.paper.arxiv_id,
            title=paper.paper.title,
            one_liner=one_liner,
            paper_url=paper.paper.pdf_url or f"https://arxiv.org/abs/{paper.paper.arxiv_id}",
            headline=headline,
        )
    except Exception as e:
        logger.warning(f"LLM quick take failed for {paper.paper.arxiv_id}, using fallback: {e}")
        return _fallback_quick_take(paper)


@api_retry
async def _llm_quick_take(
    prompt: str,
    provider: str = "anthropic",
    model: Optional[str] = None,
    anthropic_api_key: Optional[str] = None,
    openai_api_key: Optional[str] = None,
) -> Tuple[Optional[str], str]:
    """Call LLM and return (headline, one_liner). Headline is None if missing or malformed."""
    if provider == "anthropic":
        import anthropic
        _model = model or DEFAULT_FAST_MODEL
        client = anthropic.AsyncAnthropic(api_key=anthropic_api_key)
        response = await client.messages.create(
            model=_model,
            max_tokens=1024,
            messages=[{"role": "user", "content": prompt}],
        )
        text = extract_anthropic_text(response).strip()
    elif provider == "openai":
        from openai import AsyncOpenAI
        _model = model or "gpt-4o-mini"
        client = AsyncOpenAI(api_key=openai_api_key)
        response = await client.chat.completions.create(
            model=_model,
            max_tokens=200,
            messages=[{"role": "user", "content": prompt}],
        )
        text = response.choices[0].message.content.strip()
    else:
        raise ValueError(f"Unknown provider: {provider}")

    # Extract JSON
    if "```" in text:
        match = re.search(r'```(?:json)?\s*(\{.*?\})\s*```', text, re.DOTALL)
        if match:
            text = match.group(1)
    try:
        data = json.loads(text)
        return _clean_headline(data.get("headline")), data["one_liner"]
    except (json.JSONDecodeError, KeyError, AttributeError):
        # If not JSON, treat entire response as the one-liner
        return None, text.strip('"').strip()


def _clean_headline(value) -> Optional[str]:
    """Accept a 2-10 word headline; drop anything else so renderers fall back to the title."""
    text = re.sub(r"\s+", " ", str(value or "")).strip().strip('"').rstrip(".")
    if not text or not (2 <= len(text.split()) <= 10):
        return None
    return text


async def generate_editor_note(
    pieces: List[Piece],
    config: Optional[AssemblyConfig] = None,
    recent_editions: Optional[List[dict]] = None,
) -> Optional[str]:
    """
    Generate the edition's Editor's Note throughline.

    Degradable: returns None on any failure (missing pieces, API error) so
    the edition still ships and the renderers fall back to per-piece bullets.
    This must never raise — it's part of the fully autonomous pipeline and
    cannot be allowed to block a publish.
    """
    config = config or AssemblyConfig()
    if not pieces:
        return None

    pieces_block = "\n".join(
        f"- {p.hook} — {(p.signal_block or '').strip()}" for p in pieces
    )
    prompt = EDITOR_NOTE_PROMPT.format(pieces_block=pieces_block)
    if recent_editions:
        recent_titles = [
            f"{ed.get('week', '')}: {ed.get('title', '')}"
            for ed in recent_editions
            if ed.get("title")
        ]
        if recent_titles:
            prompt = (
                prompt
                + "\n\nRecent editions (for continuity — mention a recurring thread only if genuinely connected):\n"
                + "\n".join(f"- {t}" for t in recent_titles)
            )

    try:
        signal_config = get_config()
        client = anthropic.AsyncAnthropic(api_key=signal_config.anthropic_api_key)
        response = await client.messages.create(
            model=signal_config.llm_model,
            max_tokens=1024,
            messages=[{"role": "user", "content": prompt}],
        )
        text = extract_anthropic_text(response).strip()
        return text or None
    except Exception as e:
        logger.warning(f"Editor's Note generation failed ({e}); edition ships without it")
        return None


def _subject_prefix(edition: Edition) -> str:
    return f"Signal #{edition.issue_number}: "


async def generate_inbox_copy(edition: Edition) -> Tuple[Optional[str], Optional[str]]:
    """
    Write the email subject and inbox preview line in one call.

    Degradable: returns (None, None) on any failure, and drops either line if it
    breaks its length limit, so the renderers use their deterministic fallbacks.
    Never raises: it cannot block a publish.
    """
    if not edition.pieces:
        return None, None
    lead, others = edition.pieces[0], edition.pieces[1:]
    subject_max = SUBJECT_MAX_CHARS - len(_subject_prefix(edition))
    prompt = INBOX_COPY_PROMPT.format(
        subject_max=subject_max,
        preheader_max=PREHEADER_MAX_CHARS,
        lead_title=lead.title,
        lead_hook=lead.hook,
        others_block="\n".join(f"- {p.title} — {p.hook}" for p in others) or "- (none)",
        n_quick_takes=len(edition.quick_takes),
    )
    try:
        signal_config = get_config()
        client = anthropic.AsyncAnthropic(api_key=signal_config.anthropic_api_key)
        response = await client.messages.create(
            model=signal_config.llm_model,
            max_tokens=512,
            messages=[{"role": "user", "content": prompt}],
        )
        raw = extract_anthropic_text(response)
        match = re.search(r"\{.*\}", raw, re.DOTALL)
        data = json.loads(match.group()) if match else {}
    except Exception as e:
        logger.warning(f"Inbox copy generation failed ({e}); using fallback subject/preview")
        return None, None

    def _clean(value, limit):
        text = re.sub(r"\s+", " ", str(value or "")).strip().strip('"')
        if not text or len(text) > limit or text.endswith(("...", "…")):
            return None
        return text

    subject = _clean(data.get("subject"), subject_max)
    if subject and subject.lower().startswith("signal #"):
        subject = None  # model repeated the prefix
    preheader = _clean(data.get("preheader"), PREHEADER_MAX_CHARS)
    return subject, preheader


def _fallback_quick_take(paper: ScoredPaper) -> QuickTake:
    """Generate a quick take from abstract without LLM (fallback only)."""
    abstract = paper.paper.abstract
    # Take first sentence of abstract as one-liner
    first_sentence = abstract.split(". ")[0] + "." if abstract else paper.paper.title
    # Truncate to ~50 words
    words = first_sentence.split()
    if len(words) > 50:
        first_sentence = " ".join(words[:50]) + "..."

    return QuickTake(
        paper_id=paper.paper.arxiv_id,
        title=paper.paper.title,
        one_liner=first_sentence,
        paper_url=paper.paper.pdf_url or f"https://arxiv.org/abs/{paper.paper.arxiv_id}",
    )


def generate_edition_subject(edition: Edition) -> str:
    """
    Email subject line for the edition.

    Format: "Signal #{n}: {subject}", where subject is the machine-written
    `email_subject` when present, else the lead piece title. The lead title is written to stand
    alone, unlike the hook, which was cut mid-sentence at 50 characters
    ("...tested exploited a..."). Long titles are cut at a word boundary.
    """
    if edition.email_subject:
        return _subject_prefix(edition) + edition.email_subject
    if edition.pieces:
        lead = edition.pieces[0]
        prefix = _subject_prefix(edition)
        text = (lead.title or lead.hook or "").strip()
        budget = SUBJECT_MAX_CHARS - len(prefix)
        if len(text) > budget:
            text = text[: budget - 1].rsplit(" ", 1)[0].rstrip(" ,;:-") + "…"
        return prefix + text

    return f"Signal #{edition.issue_number} — This Week in AI Research"
