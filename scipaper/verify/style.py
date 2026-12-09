"""
Style consistency checker against the Style Constitution.

Uses a single LLM call per piece for reliable, context-aware checking.
Rule-based checks (banned words, word count) still run locally for speed.
"""

import json
import logging
import re
from dataclasses import dataclass, field
from typing import List, Optional

import anthropic

from ..generate.writer import Piece
from ..config import get_config
from ..text_utils import extract_anthropic_text

logger = logging.getLogger(__name__)


# Words banned by the Style Constitution — checked locally (fast, unambiguous)
BANNED_WORDS = [
    "revolutionary", "groundbreaking", "game-changing", "breakthrough",
    "incredible", "amazing", "obviously", "clearly", "utilize", "leverage",
    "novel",  # prefer "new"
]

# Words to avoid (flag but don't fail)
CAUTION_WORDS = [
    "very", "really", "actually", "basically", "state-of-the-art",
]

STYLE_CHECK_PROMPT = """\
You are a rigorous style editor for Signal, a weekly AI research newsletter. \
Your job is to check whether a drafted article meets the Style Constitution rules below.

## Style Constitution Rules

1. **Hook form** — The hook must lead with a capability, finding, or challenged assumption. \
It must NOT start with "Researchers propose/present/introduce", "We propose", "This paper presents", \
"In this paper", or "A new method for". The hook should answer: what can now be done that couldn't before?

2. **Quantified results** — The "## The Results" section must contain at least one specific, \
concrete finding. If the paper has benchmark numbers, they must be quoted with a baseline. \
If the paper has no benchmark numbers, the article must explicitly say so (e.g. "This paper \
reports no benchmark comparisons") and give a specific qualitative finding instead. \
Vague statements like "performs well", "substantially higher", "measurable fraction", or \
"achieves reliable performance" are NOT acceptable — they are paraphrases, not results. \
Only pass this check if the article either quotes real numbers OR explicitly acknowledges \
the absence of benchmarks with a reason.

3. **Signal block** — The signal_block field must be present, at least 20 words, and cover: \
(a) what capability is emerging, (b) maturity level (lab/emerging/actionable), \
(c) what decision it informs for practitioners.

4. **Required sections** — The article must contain all four sections: \
"## The Problem", "## What They Did", "## The Results", "## Why It Matters".

5. **No repeated headline number** — The same headline metric should not be asserted verbatim in BOTH \
the signal block AND the structured abstract's key_result. Restating a number in "## The Results" with \
its baseline is fine (that's where it's explained). Flag only true redundant assertions, severity "warning".

6. **Dual-layer implications** — "## Why It Matters" should serve both a builder (what to try/adopt) \
and a non-builder decision-maker (cost/risk/capability/timing). If it speaks only to niche-infra builders, \
flag severity "warning".

## Article to Check

**Hook:** {hook}

**Signal block:** {signal_block}

**Article content:**
{content}

## Instructions

Return a JSON object with this exact structure:
{{
  "issues": [
    {{
      "severity": "error" | "warning",
      "issue_type": "hook_method_description" | "missing_performance_number" | "missing_signal_block" | "signal_block_too_short" | "missing_section" | "repeated_number" | "single_audience" | "other",
      "location": "<brief location description>",
      "description": "<what the issue is>",
      "suggestion": "<how to fix it>"
    }}
  ]
}}

Only include real issues. If the article is clean, return {{"issues": []}}.
Be strict on hook form and signal block. Be pragmatic on results numbers — \
if the paper genuinely has no quantifiable results (e.g. a theoretical or interpretability paper), \
do not flag it.
"""


@dataclass
class StyleIssue:
    """A single style issue."""
    severity: str  # "error", "warning"
    issue_type: str
    location: str
    description: str
    suggestion: Optional[str] = None


@dataclass
class StyleReport:
    """Full style compliance report."""
    piece_id: str
    compliant: bool
    issues: List[StyleIssue] = field(default_factory=list)

    word_count: int = 0
    word_count_ok: bool = True

    has_hook: bool = True
    has_limitations: bool = True
    structure_ok: bool = True


@dataclass
class StyleConfig:
    """Style checking configuration."""
    min_words: int = 800
    max_words: int = 1000
    strict_mode: bool = False


def tier_style_config(tier: str, base: Optional[StyleConfig] = None) -> StyleConfig:
    """Return tier-appropriate StyleConfig (tighter word budget for secondary features).

    Preserves explicit test/caller word-bound overrides when ``base`` differs from
    the default ``StyleConfig(min_words=800, max_words=1000)``.
    """
    if base is not None and (base.min_words != 800 or base.max_words != 1000):
        return base
    strict = base.strict_mode if base is not None else False
    if tier == "feature":
        return StyleConfig(min_words=400, max_words=720, strict_mode=strict)
    return StyleConfig(min_words=700, max_words=1000, strict_mode=strict)


def _check_banned_words(content: str) -> List[StyleIssue]:
    """Fast local check for banned and caution words."""
    issues = []
    for word in BANNED_WORDS:
        matches = list(re.finditer(r'\b' + re.escape(word) + r'\b', content, re.IGNORECASE))
        for match in matches:
            idx = match.start()
            context = content[max(0, idx - 20):idx + len(word) + 20]
            issues.append(StyleIssue(
                severity="error",
                issue_type="banned_word",
                location=f"...{context}...",
                description=f"Banned word: '{word}'",
                suggestion=f"Replace '{word}' with more measured language",
            ))
    for word in CAUTION_WORDS:
        matches = list(re.finditer(r'\b' + re.escape(word) + r'\b', content, re.IGNORECASE))
        for match in matches:
            idx = match.start()
            context = content[max(0, idx - 20):idx + len(word) + 20]
            issues.append(StyleIssue(
                severity="warning",
                issue_type="caution_word",
                location=f"...{context}...",
                description=f"Consider removing: '{word}'",
                suggestion=f"'{word}' often adds no value",
            ))
    return issues


def _check_word_count(content: str, config: StyleConfig) -> tuple:
    words = len(content.split())
    ok = config.min_words <= words <= config.max_words
    return words, ok


def check_banned_words(content: str) -> List[StyleIssue]:
    """Public wrapper: fast local banned/caution word check."""
    return _check_banned_words(content)


def check_word_count(content: str, config: Optional[StyleConfig] = None) -> tuple:
    """Public wrapper: returns (word_count, ok)."""
    return _check_word_count(content, config or StyleConfig())


def check_repeated_hook(piece: Piece) -> Optional[StyleIssue]:
    """Error if the hook is repeated as the opening paragraph of the content."""
    from ..text_utils import strip_leading_hook
    if not piece.hook or not piece.content:
        return None
    if strip_leading_hook(piece.content, piece.hook) != piece.content:
        return StyleIssue(
            severity="error",
            issue_type="duplicate_hook",
            location="content opening",
            description="The hook is repeated as the opening paragraph of the article body.",
            suggestion="Start the content at '## The Problem'; the hook is rendered separately.",
        )
    return None


# Phrases the writer uses when its source text stopped before the paper's numbers.
# A piece like that should not ship as a feature: rejecting it promotes a backup.
_MISSING_RESULTS = re.compile(
    r"(?:\b(?:available|provided|reviewed|supplied)\s+(?:paper\s+)?text\b"
    r"|\btext\s+(?:available|provided|reviewed|supplied)\b"
    r"|\btext\s+reviewed\s+here\b"
    r"|\bends\s+before\s+the\s+(?:experiment|result|evaluation)"
    r"|\breports\s+no\s+(?:accuracy|benchmark|underlying|experimental)\b"
    r"|\bcontains\s+no\s+(?:benchmark|experimental)\s+(?:numbers|results)\b)",
    re.IGNORECASE,
)


def check_missing_results(piece: Piece) -> Optional[StyleIssue]:
    """Error if the piece says its source text lacked the paper's results."""
    fields = [piece.content or "", piece.signal_block or ""]
    fields += [str(v) for v in (piece.structured_abstract or {}).values()]
    for text in fields:
        m = _MISSING_RESULTS.search(text)
        if m:
            start = max(0, m.start() - 40)
            return StyleIssue(
                severity="error",
                issue_type="missing_results",
                location="content",
                description=f"Piece says its source lacked results: '...{text[start:m.end() + 40]}...'",
                suggestion="Regenerate from the full paper, or drop the piece for a backup.",
            )
    return None


def check_section_leaks(piece: Piece) -> List[StyleIssue]:
    """Warn when audience framing ('For builders', 'For decision-makers') appears
    outside 'Why It Matters', where the structure says it belongs."""
    issues = []
    for m in re.finditer(r"(?ms)^##\s*(.+?)\s*$(.*?)(?=^##\s|\Z)", piece.content or ""):
        heading, body = m.group(1).strip(), m.group(2)
        if heading.lower().startswith("why it matters"):
            continue
        if re.search(r"\bFor (?:builders|decision-makers|organi[sz]ations)\b", body):
            issues.append(StyleIssue(
                severity="warning",
                issue_type="section_leak",
                location=heading,
                description=f"Audience framing appears in '{heading}' instead of 'Why It Matters'.",
                suggestion="Move builder/decision-maker implications to 'Why It Matters'.",
            ))
    return issues


_NUMBER = re.compile(r"\d+(?:[.,]\d+)?\s*%?")


def _numbers(text: str) -> set:
    # Ignore bare single digits ("7 agents", "3 tasks"): they are counts, not headline figures.
    return {n.replace(" ", "") for n in _NUMBER.findall(text or "") if len(n.strip(" %")) > 1 or "%" in n}


def check_key_result_repeats_hook(piece: Piece) -> Optional[StyleIssue]:
    """Warn when the Key result restates the hook's headline numbers (Style Constitution v1.3.0)."""
    key_result = (piece.structured_abstract or {}).get("key_result", "")
    hook_numbers = _numbers(piece.hook)
    if not key_result or not hook_numbers:
        return None
    if hook_numbers <= _numbers(key_result):
        return StyleIssue(
            severity="warning",
            issue_type="key_result_repeats_hook",
            location="structured_abstract.key_result",
            description=f"Key result repeats the hook's numbers {sorted(hook_numbers)}.",
            suggestion="Give the baseline, scope, or caveat instead of restating the hook.",
        )
    return None


async def check_style_compliance(
    piece: Piece,
    config: Optional[StyleConfig] = None,
) -> StyleReport:
    """
    Check a piece against the Style Constitution using an LLM call.

    Local checks (banned words, word count) run first for speed.
    All structural/semantic rules (hook form, results numbers, signal block,
    section presence) are delegated to a single Sonnet call.
    """
    config = config or StyleConfig()
    issues: List[StyleIssue] = []

    # --- Fast local checks ---
    issues.extend(_check_banned_words(piece.content))

    hook_issue = check_repeated_hook(piece)
    if hook_issue:
        issues.append(hook_issue)

    missing_results = check_missing_results(piece)
    if missing_results:
        issues.append(missing_results)

    issues.extend(check_section_leaks(piece))

    repeat_issue = check_key_result_repeats_hook(piece)
    if repeat_issue:
        issues.append(repeat_issue)

    word_count, word_count_ok = _check_word_count(piece.content, config)
    if not word_count_ok:
        issues.append(StyleIssue(
            severity="warning",
            issue_type="word_count",
            location="overall",
            description=f"Word count {word_count} outside target {config.min_words}-{config.max_words}",
            suggestion="Adjust length to target range",
        ))

    # --- LLM structural check ---
    signal_config = get_config()
    client = anthropic.Anthropic(api_key=signal_config.anthropic_api_key)

    prompt = STYLE_CHECK_PROMPT.format(
        hook=piece.hook or "",
        signal_block=piece.signal_block or "",
        content=piece.content,
    )

    try:
        response = client.messages.create(
            model=signal_config.llm_model,
            max_tokens=2048,
            messages=[{"role": "user", "content": prompt}],
        )
        raw = extract_anthropic_text(response).strip()
        # Extract JSON object robustly — find first { ... } block
        match = re.search(r'\{.*\}', raw, re.DOTALL)
        if not match:
            raise ValueError("No JSON object found in LLM response")
        data = json.loads(match.group())
        for item in data.get("issues", []):
            issues.append(StyleIssue(
                severity=item.get("severity", "warning"),
                issue_type=item.get("issue_type", "other"),
                location=item.get("location", "unknown"),
                description=item.get("description", ""),
                suggestion=item.get("suggestion"),
            ))
    except Exception as e:
        logger.warning(f"LLM style check failed for {piece.paper_id}: {e} — skipping structural checks")

    # Determine compliance
    errors = [i for i in issues if i.severity == "error"]
    compliant = len(errors) == 0
    if config.strict_mode:
        warnings = [i for i in issues if i.severity == "warning"]
        compliant = compliant and len(warnings) == 0

    report = StyleReport(
        piece_id=piece.paper_id,
        compliant=compliant,
        issues=issues,
        word_count=word_count,
        word_count_ok=word_count_ok,
    )

    logger.info(
        f"Style check for {piece.paper_id}: "
        f"{'PASS' if compliant else 'FAIL'} "
        f"({len(errors)} errors, {len(issues) - len(errors)} warnings)"
    )
    for issue in issues:
        logger.info(
            f"  [{issue.severity.upper()}] {issue.issue_type} @ {issue.location}: {issue.description}"
        )

    return report
