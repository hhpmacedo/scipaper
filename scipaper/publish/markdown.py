"""
Piece body markdown -> HTML for the web edition.

Generated pieces use a small markdown subset: `## Heading` (or a paragraph that is
only `**Heading**`), `- ` / `* ` / `1. ` lists, `**bold**`, `` `code` `` and inline
citations like `[§3.2]`, `[Abstract]`, `[Table 1]`, `[Figure 2]`. A dedicated
converter keeps the output predictable (class names, no inline styles) and lets us
render citations as quiet, uniform markers.
"""

import logging
import re
from html import escape
from typing import List

logger = logging.getLogger(__name__)

_LIST_ITEM = re.compile(r"^\s*(?:[-*]|\d+[.)])\s+(.*)$")
_ORDERED_ITEM = re.compile(r"^\s*\d+[.)]\s+")
_CITE_INNER = r"(?:§\s*[\w.]+|section\s+[\w.]+|Abstract|Table\s+\w+|Figure\s+\w+|Fig\.\s*\w+|Appendix\s+\w+)"
# One or more adjacent bracketed citations, e.g. "[§1][Table 1]" or "[Abstract, §1]".
_CITE_RUN = re.compile(
    rf"(?:\[\s*{_CITE_INNER}(?:\s*[,;]\s*{_CITE_INNER})*\s*\])+",
    re.IGNORECASE,
)
_BOLD = re.compile(r"\*\*(.+?)\*\*")
_CODE = re.compile(r"`([^`]+)`")


def _render_citation(match: re.Match) -> str:
    parts = re.findall(rf"{_CITE_INNER}", match.group(0), re.IGNORECASE)
    label = ", ".join(re.sub(r"^section\s+", "§", p.strip(), flags=re.IGNORECASE) for p in parts)
    return f'<span class="cite">[{escape(label)}]</span>'


def render_inline(text: str) -> str:
    """Escape text and apply inline markup: code, bold, citations."""
    # Pull code spans out first so their contents are not touched by other rules.
    codes: List[str] = []

    def stash_code(m: re.Match) -> str:
        codes.append(f"<code>{escape(m.group(1))}</code>")
        return f"\x00{len(codes) - 1}\x00"

    text = _CODE.sub(stash_code, text)
    # Citations are matched on raw text, then escaped inside the span.
    cites: List[str] = []

    def stash_cite(m: re.Match) -> str:
        cites.append(_render_citation(m))
        return f"\x01{len(cites) - 1}\x01"

    text = _CITE_RUN.sub(stash_cite, text)
    out = escape(text, quote=False)
    out = _BOLD.sub(r"<strong>\1</strong>", out)
    out = re.sub(r"\x01(\d+)\x01", lambda m: cites[int(m.group(1))], out)
    out = re.sub(r"\x00(\d+)\x00", lambda m: codes[int(m.group(1))], out)
    return out


def _render_list(items: List[str], ordered: bool) -> str:
    tag = "ol" if ordered else "ul"
    lis = "".join(f"<li>{render_inline(i)}</li>" for i in items)
    return f"<{tag}>{lis}</{tag}>"


def markdown_to_html(content: str) -> str:
    """Convert a piece body to HTML using class-free semantic tags."""
    parts: List[str] = []
    for block in re.split(r"\n\s*\n", content.strip()):
        lines = [ln.rstrip() for ln in block.strip().split("\n") if ln.strip()]
        if not lines:
            continue
        first = lines[0].strip()
        # Heading on its own line, possibly followed by body text in the same block.
        if first.startswith("## ") or (
            first.startswith("**") and first.endswith("**") and first.count("**") == 2
        ):
            heading = first[3:] if first.startswith("## ") else first.strip("*")
            parts.append(f"<h3>{render_inline(heading.strip())}</h3>")
            lines = lines[1:]
            if not lines:
                continue

        # Walk lines, grouping consecutive list items; anything else is prose.
        prose: List[str] = []
        items: List[str] = []
        ordered = False

        def flush_prose():
            if prose:
                parts.append(f"<p>{render_inline(' '.join(prose))}</p>")
                prose.clear()

        def flush_items():
            if items:
                parts.append(_render_list(items, ordered))
                items.clear()

        for ln in lines:
            m = _LIST_ITEM.match(ln)
            if m:
                flush_prose()
                if not items:
                    ordered = bool(_ORDERED_ITEM.match(ln))
                items.append(m.group(1).strip())
            elif items and ln.startswith(("  ", "\t")):
                items[-1] += " " + ln.strip()  # wrapped continuation of a list item
            else:
                flush_items()
                prose.append(ln.strip())
        flush_items()
        flush_prose()
    return "".join(parts)


def find_markdown_leaks(html: str) -> List[str]:
    """Return snippets of raw markdown that survived rendering (should be empty)."""
    text = re.sub(r"<code>.*?</code>", "", html, flags=re.S)
    text = re.sub(r"<[^>]+>", "\n", text)
    leaks = []
    for pat in (r"\*\*[^*\n]+\*\*", r"`[^`\n]+`", r"(?m)^\s*- \S.*", r"(?m)^#{1,6} \S.*"):
        leaks += [m.group(0).strip()[:60] for m in re.finditer(pat, text)]
    return leaks
