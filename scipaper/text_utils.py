"""Utilities for preparing paper text for LLM consumption."""

import re


# Sections to strip before sending to LLM (case-insensitive, match at line start)
_STRIP_SECTIONS = re.compile(
    r'^(References|Bibliography|Acknowledgments?|Acknowledgements?|Appendix(?:\s+[A-Z])?)[\s:]*$',
    re.MULTILINE | re.IGNORECASE,
)


# Headings that start the part of a paper holding its numbers.
_RESULTS_HEADING = re.compile(
    r'^\s*(?:\d+(?:\.\d+)*\.?\s+)?(?:Experiments?|Experimental\s+(?:Setup|Results|Evaluation)|'
    r'Results?|Evaluation|Empirical\s+(?:Results|Evaluation|Study)|Main\s+Results)\b[^\n]{0,60}$',
    re.MULTILINE | re.IGNORECASE,
)

# Budget sized so most papers reach the generator and checker whole (~15k tokens).
# The old 15k-char cap (~4 pages) cut many papers before their results, so pieces
# shipped saying "the text available here reports no numbers".
DEFAULT_MAX_CHARS = 60000


def _cut_at_sentence(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    cut = text[:limit]
    last_period = cut.rfind(". ")
    if last_period > limit // 2:
        return cut[:last_period + 1]
    return cut.rstrip()


def prepare_text_for_llm(full_text: str, max_chars: int = DEFAULT_MAX_CHARS) -> str:
    """
    Prepare paper full text for LLM input.

    1. Strip References/Bibliography/Acknowledgments/Appendix sections
    2. If still over max_chars, keep the opening and the results section rather
       than only the opening, so pieces can report the paper's numbers.
    """
    if not full_text:
        return ""

    # Find the earliest strippable section and cut there
    match = _STRIP_SECTIONS.search(full_text)
    if match:
        full_text = full_text[:match.start()].rstrip()

    if len(full_text) <= max_chars:
        return full_text

    head_budget = int(max_chars * 0.6)
    results = _RESULTS_HEADING.search(full_text, head_budget)
    if results:
        marker = "\n\n[...]\n\n"
        head = _cut_at_sentence(full_text[:results.start()], head_budget)
        tail_budget = max_chars - len(head) - len(marker)
        return head + marker + _cut_at_sentence(full_text[results.start():], tail_budget)

    return _cut_at_sentence(full_text, max_chars)


def strip_leading_hook(content: str, hook: str) -> str:
    """
    Remove a leading paragraph that duplicates the hook.

    The generator sometimes emits the hook as the article body's opening
    paragraph, while the hook is also rendered separately. This strips that
    duplicate so it appears once. Content that does not start with the hook
    is returned unchanged.
    """
    if not content or not hook:
        return content

    def _norm(s: str) -> str:
        return re.sub(r"\s+", " ", s).strip().lower()

    stripped = content.lstrip()
    # The leading block is everything before the first blank line or heading.
    boundary = re.search(r"\n\s*\n|\n(?=#{1,6}\s)", stripped)
    if boundary:
        lead = stripped[: boundary.start()]
        rest = stripped[boundary.end():]
    else:
        lead, rest = stripped, ""

    # Only a short lead can be a hook (hooks are ~20 words); protects real paragraphs.
    if len(lead.split()) > 40:
        return content

    lead_n, hook_n = _norm(lead), _norm(hook)
    if lead_n and (lead_n == hook_n or lead_n.startswith(hook_n) or hook_n.startswith(lead_n)):
        return rest.lstrip()
    return content


def extract_anthropic_text(response) -> str:
    """Extract text content from an Anthropic Messages API response.

    Skips non-text blocks (e.g., ThinkingBlock / RedactedThinkingBlock from
    adaptive thinking) and returns the concatenated text of all text blocks.
    Compatible with both Anthropic SDK blocks and simple test mocks with `.text`.
    """
    blocks = getattr(response, "content", None) or []
    parts = []
    for block in blocks:
        block_type = getattr(block, "type", None)
        if block_type in ("thinking", "redacted_thinking"):
            continue
        text = getattr(block, "text", None)
        if isinstance(text, str):
            parts.append(text)
    if not parts:
        raise ValueError(
            "Anthropic response contained no text blocks: "
            f"{[type(b).__name__ for b in blocks]}"
        )
    return "".join(parts)
