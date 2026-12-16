"""Small display helpers shared by the email and web renderers."""

import re
from typing import List, Optional

WORDS_PER_MINUTE = 230
MAX_AUTHORS_SHOWN = 3


def reading_minutes(word_count: Optional[int]) -> int:
    return max(1, round((word_count or 0) / WORDS_PER_MINUTE))


def short_authors(authors: Optional[List[str]]) -> str:
    """'A, B, C et al.' for long author lists; full list when short."""
    if not authors:
        return ""
    if len(authors) <= MAX_AUTHORS_SHOWN:
        return ", ".join(authors)
    return ", ".join(authors[:MAX_AUTHORS_SHOWN]) + " et al."


def abs_url(paper_url: str, paper_id: str) -> str:
    """Prefer the arXiv abstract page over the raw PDF."""
    url = paper_url or f"https://arxiv.org/abs/{paper_id}"
    m = re.match(r"^(https?://(?:www\.)?arxiv\.org)/pdf/([^?#]+?)(?:\.pdf)?(?:[?#].*)?$", url)
    if m:
        return f"{m.group(1)}/abs/{m.group(2)}"
    return url


def clean_caption(caption: Optional[str], max_chars: int = 240) -> str:
    """
    Keep figure captions to complete sentences. Captions pulled from PDFs are often
    cut at a line break; end them on a sentence boundary or mark the cut with an ellipsis.
    """
    text = re.sub(r"\s+", " ", (caption or "")).strip()
    if not text:
        return ""
    # A bare label ("Figure 3") is the parser's fallback when no caption was found.
    if re.fullmatch(r"(?i)fig(?:ure)?\.?\s*\d+[.:]?", text):
        return ""
    if len(text) > max_chars:
        text = text[:max_chars]
    if text.endswith((".", "!", "?")):
        return text
    last = max(text.rfind(". "), text.rfind("! "), text.rfind("? "))
    if last >= 40:
        return text[: last + 1]
    return text.rstrip(" ,;:") + "…"
