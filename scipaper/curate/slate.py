"""Editorial slate selection — Editor-in-Chief pass with recent-edition memory."""

import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

from .models import ScoredPaper, canonical_arxiv_id, primary_area
from .select import SelectionConfig, get_runners_up, select_edition_papers
from ..config import DEFAULT_LLM_MODEL
from ..retry import api_retry
from ..text_utils import extract_anthropic_text

logger = logging.getLogger(__name__)


@dataclass
class EditionSlate:
    """Structured editorial plan for a Signal edition."""

    lead: ScoredPaper
    features: List[ScoredPaper] = field(default_factory=list)
    quick_takes: List[ScoredPaper] = field(default_factory=list)
    backups: List[ScoredPaper] = field(default_factory=list)
    editorial_rationale: str = ""


def load_recent_editions(
    manifest_path: Path = Path("public/editions-manifest.json"),
    limit: int = 6,
) -> List[dict]:
    """Load the most recent ``limit`` entries from ``editions-manifest.json``."""
    try:
        if not Path(manifest_path).exists():
            return []
        data = json.loads(Path(manifest_path).read_text())
        if not isinstance(data, list):
            return []
        return [item for item in data[-limit:] if isinstance(item, dict)]
    except Exception as e:
        logger.warning(f"Could not read manifest {manifest_path} ({e}); continuing without memory")
        return []


def _build_slate_pool(
    scored_papers: List[ScoredPaper],
    max_pool: int = 30,
) -> List[ScoredPaper]:
    """Select a diverse candidate pool for the Editor-in-Chief LLM.

    Guarantees representation from every available research area (up to 2 top
    papers per area) before filling remaining slots by composite_score.
    """
    if len(scored_papers) <= max_pool:
        return list(scored_papers)

    ordered = sorted(scored_papers, key=lambda s: s.composite_score or 0, reverse=True)
    pool: List[ScoredPaper] = []
    seen = set()

    # First pass: up to 2 best papers per distinct area
    per_area_taken: Dict[str, int] = {}
    for sp in ordered:
        area = primary_area(sp.paper)
        if per_area_taken.get(area, 0) < 2:
            pool.append(sp)
            seen.add(canonical_arxiv_id(sp.paper.arxiv_id))
            per_area_taken[area] = per_area_taken.get(area, 0) + 1
            if len(pool) >= max_pool:
                return pool

    # Second pass: fill remaining slots by composite score
    for sp in ordered:
        cid = canonical_arxiv_id(sp.paper.arxiv_id)
        if cid not in seen:
            pool.append(sp)
            seen.add(cid)
            if len(pool) >= max_pool:
                break

    return pool


SLATE_SELECTION_PROMPT = """\
You are the Editor-in-Chief of Signal, a weekly AI research newsletter for software engineers, PMs, and technical founders.

Pick this week's edition slate from the candidate papers below:
1. "lead": exactly 1 paper ID for the Lead Deep Dive (~850 words, strongest combination of real traction/evidence, surprise, and broad practitioner impact).
2. "features": {target_features} paper IDs for tighter Secondary Features (~550 words each).
   - Together, [lead] + features MUST span at least 3 distinct research areas (when available in the pool).
   - Avoid two features on the same narrow sub-topic (e.g., two RAG tweaks or two agent routing papers).
   - Avoid repeating the exact same topic/angle covered in recent editions unless a paper represents a genuine new development.
3. "quick_takes": {target_quick_takes} paper IDs for one-sentence Quick Takes (distinct from lead/features/backups).
4. "backups": {target_backups} ordered backup paper IDs in case a primary feature fails fact-checking.

{recent_block}
{steering_block}

Candidates:
{candidates_block}

Return ONLY valid JSON:
{{
  "lead": "<id>",
  "features": ["<id>", ...],
  "quick_takes": ["<id>", ...],
  "backups": ["<id>", ...],
  "rationale": "<1-2 sentence editorial thesis linking the slate>"
}}
"""


def _format_signals(sp: ScoredPaper) -> str:
    p = sp.paper
    parts = []
    if p.hf_upvotes:
        parts.append(f"HF:{p.hf_upvotes}")
    if p.hn_points:
        parts.append(f"HN:{p.hn_points}")
    if p.reddit_score:
        parts.append(f"Reddit:{p.reddit_score}")
    if p.github_stars:
        parts.append(f"GH:{p.github_stars}")
    if p.citation_count:
        parts.append(f"Cite:{p.citation_count}")
    affs = [a.affiliation for a in (p.authors or []) if a.affiliation]
    if affs:
        parts.append(f"Lab:{affs[0][:40]}")
    return ", ".join(parts) if parts else "fresh preprint"


@api_retry
async def _slate_with_anthropic(
    prompt: str,
    model: str,
    api_key: Optional[str],
) -> str:
    import anthropic

    client = anthropic.AsyncAnthropic(api_key=api_key)
    response = await client.messages.create(
        model=model,
        max_tokens=4096,
        messages=[{"role": "user", "content": prompt}],
    )
    return extract_anthropic_text(response)


def _parse_slate_json(text: str) -> Optional[dict]:
    cleaned = text.strip()
    if "```" in cleaned:
        m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", cleaned, re.DOTALL)
        if m:
            cleaned = m.group(1)
    try:
        data = json.loads(cleaned)
        return data if isinstance(data, dict) else None
    except json.JSONDecodeError:
        pass
    m = re.search(r"\{.*\}", cleaned, re.DOTALL)
    if m:
        try:
            data = json.loads(m.group(0))
            return data if isinstance(data, dict) else None
        except json.JSONDecodeError:
            pass
    return None


def _fallback_slate(
    scored_papers: List[ScoredPaper],
    target_features: int,
    target_quick_takes: int,
    target_backups: int,
    rationale: str = "",
) -> EditionSlate:
    """Deterministic fallback using diversity-aware selection."""
    primary_target = 1 + target_features
    selected = select_edition_papers(
        scored_papers,
        SelectionConfig(
            target_count=primary_target + target_backups,
            min_count=min(3, len(scored_papers)),
            max_count=primary_target + target_backups,
            min_relevance=1.0,
            min_narrative_potential=1.0,
        ),
    )
    if not selected:
        selected = list(scored_papers[: primary_target + target_backups])

    lead = selected[0]
    features = selected[1:primary_target]
    backups = selected[primary_target : primary_target + target_backups]
    used_ids = {canonical_arxiv_id(s.paper.arxiv_id) for s in [lead, *features, *backups]}
    quick_takes = [
        sp
        for sp in get_runners_up(scored_papers, [lead, *features, *backups], count=target_quick_takes + 5)
        if canonical_arxiv_id(sp.paper.arxiv_id) not in used_ids
    ][:target_quick_takes]

    return EditionSlate(
        lead=lead,
        features=features,
        quick_takes=quick_takes,
        backups=backups,
        editorial_rationale=rationale,
    )


async def select_editorial_slate(
    scored_papers: List[ScoredPaper],
    recent_editions: Optional[List[dict]] = None,
    steering=None,
    target_features: int = 3,
    target_quick_takes: int = 5,
    target_backups: int = 3,
    min_distinct_areas: int = 3,
    llm_model: Optional[str] = None,
    anthropic_api_key: Optional[str] = None,
) -> EditionSlate:
    """Select an editorial slate (lead + features + quick takes + backups).

    Uses Claude Sonnet 5.5 as Editor-in-Chief with recent-edition memory and
    optional steering, then deterministically validates IDs, deduplicates across
    slots, enforces area breadth, and falls back gracefully on any failure.
    """
    if not scored_papers:
        raise ValueError("Cannot select editorial slate from empty paper list")

    ordered = sorted(scored_papers, key=lambda s: s.composite_score or 0, reverse=True)
    pool = _build_slate_pool(ordered, max_pool=30)
    by_cid: Dict[str, ScoredPaper] = {
        canonical_arxiv_id(sp.paper.arxiv_id): sp for sp in ordered
    }

    recent_lines = []
    for ed in (recent_editions or []):
        wk = ed.get("week", "")
        title = ed.get("title", "")
        if title:
            recent_lines.append(f"- {wk}: {title}")
    recent_block = (
        "Recent editions (avoid repeating the same narrow theme):\n" + "\n".join(recent_lines)
        if recent_lines
        else "Recent editions: none recorded."
    )
    steering_block = steering.to_prompt_block() if steering is not None else ""

    cand_lines = []
    for sp in pool:
        cid = canonical_arxiv_id(sp.paper.arxiv_id)
        area = primary_area(sp.paper)
        pitch = getattr(sp, "selection_reason", None) or (sp.paper.abstract or "")[:220]
        cand_lines.append(
            f"- id: {cid} | area: {area} | composite: {sp.composite_score:.2f} "
            f"(signal:{sp.relevance_score:.1f}, narrative:{sp.narrative_potential_score:.1f}) "
            f"| signals: [{_format_signals(sp)}]\n"
            f"  title: {sp.paper.title}\n"
            f"  summary: {pitch}"
        )

    prompt = SLATE_SELECTION_PROMPT.format(
        target_features=target_features,
        target_quick_takes=target_quick_takes,
        target_backups=target_backups,
        recent_block=recent_block,
        steering_block=steering_block,
        candidates_block="\n".join(cand_lines),
    )

    model = llm_model or DEFAULT_LLM_MODEL
    try:
        raw = await _slate_with_anthropic(prompt, model=model, api_key=anthropic_api_key)
        parsed = _parse_slate_json(raw)
        if not parsed:
            raise ValueError("Could not parse slate JSON from LLM response")

        used: set = set()

        def _take(raw_id) -> Optional[ScoredPaper]:
            cid = canonical_arxiv_id(str(raw_id or ""))
            if not cid or cid in used or cid not in by_cid:
                return None
            used.add(cid)
            return by_cid[cid]

        lead = _take(parsed.get("lead"))
        features = [
            sp for sp in (_take(x) for x in (parsed.get("features") or [])) if sp is not None
        ][:target_features]
        quick_takes = [
            sp for sp in (_take(x) for x in (parsed.get("quick_takes") or [])) if sp is not None
        ][:target_quick_takes]
        backups = [
            sp for sp in (_take(x) for x in (parsed.get("backups") or [])) if sp is not None
        ][:target_backups]

        if lead is None:
            lead = next(
                (sp for sp in ordered if canonical_arxiv_id(sp.paper.arxiv_id) not in used),
                ordered[0],
            )
            used.add(canonical_arxiv_id(lead.paper.arxiv_id))

        # Backfill missing feature slots
        for sp in ordered:
            if len(features) >= target_features:
                break
            cid = canonical_arxiv_id(sp.paper.arxiv_id)
            if cid not in used:
                used.add(cid)
                features.append(sp)

        # Enforce minimum area diversity across [lead] + features when pool allows
        available_areas = {primary_area(sp.paper) for sp in ordered}
        target_areas = min(min_distinct_areas, len(available_areas), 1 + len(features))
        while len({primary_area(sp.paper) for sp in [lead, *features]}) < target_areas:
            present = {primary_area(sp.paper) for sp in [lead, *features]}
            area_counts: Dict[str, int] = {}
            for sp in [lead, *features]:
                a = primary_area(sp.paper)
                area_counts[a] = area_counts.get(a, 0) + 1
            droppable = sorted(
                (sp for sp in features if area_counts.get(primary_area(sp.paper), 0) > 1),
                key=lambda s: s.composite_score or 0,
            )
            if not droppable:
                break
            missing_cand = next(
                (
                    sp
                    for sp in ordered
                    if canonical_arxiv_id(sp.paper.arxiv_id) not in used
                    and primary_area(sp.paper) not in present
                ),
                None,
            )
            if missing_cand is None:
                break
            drop = droppable[0]
            features.remove(drop)
            used.discard(canonical_arxiv_id(drop.paper.arxiv_id))
            used.add(canonical_arxiv_id(missing_cand.paper.arxiv_id))
            features.append(missing_cand)

        # Backfill backups and quick takes
        for sp in ordered:
            if len(backups) >= target_backups:
                break
            cid = canonical_arxiv_id(sp.paper.arxiv_id)
            if cid not in used:
                used.add(cid)
                backups.append(sp)

        for sp in ordered:
            if len(quick_takes) >= target_quick_takes:
                break
            cid = canonical_arxiv_id(sp.paper.arxiv_id)
            if cid not in used:
                used.add(cid)
                quick_takes.append(sp)

        rationale = str(parsed.get("rationale") or "").strip()
        for sp in [lead, *features]:
            sp.selected_for_edition = True
            if rationale:
                sp.selection_reason = rationale

        return EditionSlate(
            lead=lead,
            features=features,
            quick_takes=quick_takes,
            backups=backups,
            editorial_rationale=rationale,
        )
    except Exception as e:
        logger.warning(f"Editorial slate LLM failed ({e}); using deterministic fallback")
        return _fallback_slate(
            ordered,
            target_features=target_features,
            target_quick_takes=target_quick_takes,
            target_backups=target_backups,
        )
