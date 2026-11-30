"""
Paper scoring on two axes: Relevance and Narrative Potential.
"""

import asyncio
import json
import logging
import math
import re
from dataclasses import dataclass
from typing import Dict, List, Optional

from .models import AnchorDocument, Paper, ScoredPaper, canonical_arxiv_id, primary_area
from .prestige import load_prestige, prestige_score
from ..config import DEFAULT_FAST_MODEL, DEFAULT_LLM_MODEL
from ..retry import api_retry
from ..text_utils import extract_anthropic_text

logger = logging.getLogger(__name__)


@dataclass
class ScoringConfig:
    """Configuration for scoring."""
    # Weights for relevance scoring components
    topic_match_weight: float = 0.20
    keyword_match_weight: float = 0.20
    institution_weight: float = 0.15
    citation_velocity_weight: float = 0.10
    social_signal_weight: float = 0.15
    quality_signal_weight: float = 0.10
    prestige_weight: float = 0.05
    recency_weight: float = 0.05
    recency_half_life_days: float = 14.0

    # Curated prestige list (labs/authors). None means "load default lazily".
    prestige: Optional[dict] = None

    # LLM settings for narrative potential
    llm_provider: str = "anthropic"
    llm_model: Optional[str] = None
    anthropic_api_key: Optional[str] = None
    openai_api_key: Optional[str] = None
    relevance_cutoff_count: int = 20


def _text_similarity(text: str, topics: List[str]) -> float:
    """
    Compute keyword-based similarity between text and a list of topics.

    Uses token overlap as a lightweight alternative to embeddings.
    When sentence-transformers is available, this could be upgraded
    to use semantic embeddings.
    """
    if not topics:
        return 0.0

    text_lower = text.lower()
    text_tokens = set(re.findall(r'\b\w+\b', text_lower))

    max_score = 0.0
    for topic in topics:
        topic_lower = topic.lower()
        topic_tokens = set(re.findall(r'\b\w+\b', topic_lower))

        if not topic_tokens:
            continue

        # Check phrase match (higher weight)
        if topic_lower in text_lower:
            max_score = max(max_score, 1.0)
            continue

        # Token overlap
        overlap = len(text_tokens & topic_tokens) / len(topic_tokens)
        max_score = max(max_score, overlap)

    return max_score


def _keyword_score(paper: Paper, anchor: AnchorDocument) -> float:
    """Score based on word-boundary keyword matches in title and abstract."""
    if not anchor.boost_keywords:
        return 0.0

    text = f"{paper.title} {paper.abstract}"
    matches = sum(
        1
        for kw in anchor.boost_keywords
        if kw and re.search(r"\b" + re.escape(kw) + r"\b", text, re.IGNORECASE)
    )
    # Normalize: up to 3 matches = full score
    return min(matches / 3.0, 1.0)


def _institution_score(paper: Paper, anchor: AnchorDocument) -> float:
    """Score based on whether paper is from institutions of interest."""
    if not anchor.institutions_of_interest or not paper.authors:
        return 0.0

    for author in paper.authors:
        if author.affiliation:
            aff_lower = author.affiliation.lower()
            for inst in anchor.institutions_of_interest:
                if inst.lower() in aff_lower:
                    return 1.0

    # Also check if institution name appears in author names/paper text
    text = " ".join(a.name for a in paper.authors).lower()
    for inst in anchor.institutions_of_interest:
        if inst.lower() in text:
            return 0.5

    return 0.0


def _citation_velocity(paper: Paper) -> float:
    """
    Compute citation velocity: citations per day since publication.
    Normalized to 0-1 scale.
    """
    if not paper.published_date or paper.citation_count == 0:
        return 0.0

    from datetime import datetime, timezone
    days_since = (datetime.now(timezone.utc).replace(tzinfo=None) - paper.published_date.replace(tzinfo=None)).days
    if days_since <= 0:
        days_since = 1

    velocity = paper.citation_count / days_since
    # Normalize: 1+ citations/day is exceptional for new papers
    return min(velocity / 1.0, 1.0)


def _social_signal_score(paper: Paper) -> float:
    """Aggregate social signals into 0-1 score."""
    score = 0.0

    # HN: 10+ points is notable, 100+ is very notable
    if paper.hn_points > 0:
        score = max(score, min(paper.hn_points / 100.0, 1.0))

    # Twitter: 5+ mentions is notable
    if paper.twitter_mentions > 0:
        score = max(score, min(paper.twitter_mentions / 50.0, 1.0))

    # Reddit: 10+ score is notable
    if paper.reddit_score > 0:
        score = max(score, min(paper.reddit_score / 100.0, 1.0))

    # Hugging Face Papers: 50+ upvotes is notable
    if paper.hf_upvotes > 0:
        score = max(score, min(paper.hf_upvotes / 50.0, 1.0))

    # GitHub stars: 500+ stars is notable
    if paper.github_stars > 0:
        score = max(score, min(paper.github_stars / 500.0, 1.0))

    return score


def _quality_signal(paper) -> float:
    """Influential citations + top author h-index, normalized 0-1."""
    infl = min((getattr(paper, "influential_citation_count", 0) or 0) / 10.0, 1.0)
    hidx = min((getattr(paper, "max_author_h_index", 0) or 0) / 60.0, 1.0)
    return max(infl, hidx)


def _recency_signal(paper: Paper, half_life_days: float = 14.0) -> float:
    """
    1.0 for a paper published today, decaying with the given half-life.
    0.5 at one half-life, 0.25 at two half-lives, etc.
    A small weighted tiebreaker in favor of fresher papers -- not a
    multiplier, so it cannot override real traction signals.
    """
    if not paper.published_date:
        return 0.5

    from datetime import datetime, timezone
    days = (datetime.now(timezone.utc).replace(tzinfo=None) - paper.published_date.replace(tzinfo=None)).days
    if days <= 0:
        return 1.0

    return 0.5 ** (days / half_life_days)


def _declining_topic_penalty(paper: Paper, anchor: AnchorDocument) -> float:
    """Return a penalty (0-1) if paper matches declining topics."""
    if not anchor.declining_topics:
        return 0.0

    text = f"{paper.title} {paper.abstract}".lower()
    for topic in anchor.declining_topics:
        if topic.lower() in text:
            return 0.3  # 30% penalty

    return 0.0


async def score_relevance(
    paper: Paper,
    anchor: AnchorDocument,
    config: Optional[ScoringConfig] = None
) -> float:
    """
    Score paper relevance (1-10) based on:
    - Semantic similarity to hot_topics in anchor document
    - Keyword matches to boost_keywords
    - Institution signals
    - Citation velocity (citations / days since publication)
    - Social signal strength

    Returns float between 1 and 10.
    """
    config = config or ScoringConfig()
    prestige = config.prestige if config.prestige is not None else load_prestige()

    # Compute individual components (each 0-1)
    topic_sim = _text_similarity(
        f"{paper.title} {paper.abstract}", anchor.hot_topics
    )
    keyword = _keyword_score(paper, anchor)
    institution = _institution_score(paper, anchor)
    citation_vel = _citation_velocity(paper)
    social = _social_signal_score(paper)
    quality = _quality_signal(paper)
    prestige_component = prestige_score(paper, prestige)
    recency = _recency_signal(paper, config.recency_half_life_days)

    # Weighted combination (0-1 scale)
    raw_score = (
        topic_sim * config.topic_match_weight
        + keyword * config.keyword_match_weight
        + institution * config.institution_weight
        + citation_vel * config.citation_velocity_weight
        + social * config.social_signal_weight
        + quality * config.quality_signal_weight
        + prestige_component * config.prestige_weight
        + recency * config.recency_weight
    )

    # Apply declining topic penalty
    penalty = _declining_topic_penalty(paper, anchor)
    raw_score = raw_score * (1.0 - penalty)

    # Scale to 1-10
    score = max(1.0, min(10.0, raw_score * 9.0 + 1.0))

    logger.debug(
        f"Relevance for {paper.arxiv_id}: {score:.1f} "
        f"(topic={topic_sim:.2f}, kw={keyword:.2f}, inst={institution:.2f}, "
        f"cite={citation_vel:.2f}, social={social:.2f}, quality={quality:.2f}, "
        f"recency={recency:.2f})"
    )

    return round(score, 2)


NARRATIVE_POTENTIAL_PROMPT = """
You are evaluating a research paper's "narrative potential" for Signal, a newsletter that explains AI research to technically literate non-researchers (software engineers, PMs, founders — people who use AI daily but don't read papers).

Score this paper from 1-10 on narrative potential. The score is a weighted sum of four criteria:

1. **Surprise Factor** (weight: 30%, max 3 points)
   Does the finding contradict a common assumption, produce an unexpected result, or challenge conventional wisdom?
   - 3 pts: Clearly counterintuitive (e.g., text-only training improves vision tasks)
   - 2 pts: Interesting but not shocking (e.g., smaller model matches larger one on specific task)
   - 1 pt: Incremental with one notable wrinkle
   - 0 pts: Pure benchmark improvement with no surprise

2. **Concreteness** (weight: 25%, max 2.5 points)
   Can the method and results be explained with a concrete example that doesn't require ML expertise?
   - 2.5 pts: Paper includes demos, worked examples, or cases a non-researcher can picture
   - 1.5 pts: Method has a clear analogy; results have specific numbers
   - 0.5 pts: Abstract method with only benchmark numbers
   - 0 pts: Purely theoretical or math-heavy with no grounding

3. **Practitioner Relevance** (weight: 25%, max 2.5 points)
   Does this connect to something the audience is currently doing or deciding?
   - 2.5 pts: Directly affects a decision practitioners make now (e.g., AI governance, model selection, agent design)
   - 1.5 pts: Relevant to a near-term concern (1-2 years)
   - 0.5 pts: Interesting for the field but not actionable for practitioners
   - 0 pts: Purely academic with no practitioner angle

4. **Results Reportability** (weight: 20%, max 2 points)
   Does the paper have clear, interpretable numbers that can be reported with context?
   - 2 pts: Specific numbers with baseline comparisons (e.g., "87% vs 62% for prior best")
   - 1 pt: Numbers present but no clear baseline or comparison
   - 0 pts: Vague results ("reliable performance", "significant improvement") — papers like this produce weak articles and should be penalized

Paper Title: {title}

Paper Abstract:
{abstract}

Respond with ONLY a JSON object:
{{
  "score": <1-10, weighted sum of criteria scaled to 1-10>,
  "surprise_factor": <0-3>,
  "concreteness": <0-2.5>,
  "practitioner_relevance": <0-2.5>,
  "results_reportability": <0-2>,
  "one_line_hook": "<the surprising capability or finding, if any — not a method description>",
  "reasoning": "<brief explanation of scores>"
}}
"""


async def score_narrative_potential(
    paper: Paper,
    config: Optional[ScoringConfig] = None
) -> float:
    """
    Score paper narrative potential (1-10) using LLM assessment.

    Returns float between 1 and 10.
    """
    config = config or ScoringConfig()

    prompt = NARRATIVE_POTENTIAL_PROMPT.format(
        title=paper.title,
        abstract=paper.abstract,
    )

    try:
        if config.llm_provider == "anthropic":
            score = await _score_with_anthropic(prompt, config)
        elif config.llm_provider == "openai":
            score = await _score_with_openai(prompt, config)
        else:
            raise ValueError(f"Unknown LLM provider: {config.llm_provider}")

        score = max(1.0, min(10.0, float(score)))
        logger.debug(f"Narrative potential for {paper.arxiv_id}: {score:.1f}")
        return round(score, 2)

    except Exception as e:
        logger.warning(
            f"LLM scoring failed for {paper.arxiv_id}, using heuristic: {e}"
        )
        return _heuristic_narrative_score(paper)


@api_retry
async def _score_with_anthropic(prompt: str, config: ScoringConfig) -> float:
    """Score using Anthropic API."""
    import anthropic

    model = config.llm_model or DEFAULT_LLM_MODEL
    client = anthropic.AsyncAnthropic(api_key=config.anthropic_api_key)
    response = await client.messages.create(
        model=model,
        max_tokens=1024,
        messages=[{"role": "user", "content": prompt}],
    )

    return _parse_score_response(extract_anthropic_text(response))


@api_retry
async def _score_with_openai(prompt: str, config: ScoringConfig) -> float:
    """Score using OpenAI API."""
    from openai import AsyncOpenAI

    model = config.llm_model or DEFAULT_LLM_MODEL
    client = AsyncOpenAI(api_key=config.openai_api_key)
    response = await client.chat.completions.create(
        model=model,
        max_tokens=300,
        messages=[{"role": "user", "content": prompt}],
    )

    return _parse_score_response(response.choices[0].message.content)


def _parse_score_response(text: str) -> float:
    """Parse score from LLM JSON response."""
    # Try to extract JSON from the response
    text = text.strip()

    # Handle markdown code blocks
    if "```" in text:
        match = re.search(r'```(?:json)?\s*(\{.*?\})\s*```', text, re.DOTALL)
        if match:
            text = match.group(1)

    try:
        data = json.loads(text)
        score = float(data["score"])
        # Log sub-scores for debugging if present
        sub_fields = ["surprise_factor", "concreteness", "practitioner_relevance", "results_reportability"]
        if any(f in data for f in sub_fields):
            import logging
            _logger = logging.getLogger(__name__)
            _logger.debug(
                f"Narrative sub-scores: surprise={data.get('surprise_factor')}, "
                f"concreteness={data.get('concreteness')}, "
                f"relevance={data.get('practitioner_relevance')}, "
                f"reportability={data.get('results_reportability')}"
            )
        return score
    except (json.JSONDecodeError, KeyError, ValueError):
        # Try to find a number in the response
        match = re.search(r'"score"\s*:\s*(\d+(?:\.\d+)?)', text)
        if match:
            return float(match.group(1))
        raise ValueError(f"Could not parse score from response: {text[:200]}")


def _heuristic_narrative_score(paper: Paper) -> float:
    """
    Fallback heuristic scoring when LLM is unavailable.
    Based on abstract characteristics.
    """
    score = 5.0  # Base score
    abstract = paper.abstract.lower()

    # Positive signals
    if any(w in abstract for w in ["surprising", "unexpected", "contrary"]):
        score += 1.0
    if any(w in abstract for w in ["demonstrate", "demo", "example", "show that"]):
        score += 0.5
    if any(w in abstract for w in ["practical", "application", "deploy", "production"]):
        score += 0.5
    if any(w in abstract for w in ["outperform", "state-of-the-art", "sota", "benchmark"]):
        score += 0.5
    if any(w in abstract for w in ["open-source", "open source", "code available"]):
        score += 0.5

    # Negative signals
    if any(w in abstract for w in ["theoretical", "proof", "theorem"]):
        score -= 0.5
    if len(abstract) < 200:
        score -= 0.5

    return max(1.0, min(10.0, score))


def compute_composite_score(
    relevance: float,
    narrative_potential: float,
    relevance_weight: float = 0.5,
    narrative_weight: float = 0.5
) -> float:
    """
    Compute weighted composite score from relevance and narrative potential.

    Default: Equal weighting (50/50)
    """
    return round(
        (relevance * relevance_weight) + (narrative_potential * narrative_weight),
        2,
    )


async def score_papers(
    papers: List[Paper],
    anchor: AnchorDocument,
    config: Optional[ScoringConfig] = None
) -> List[ScoredPaper]:
    """
    Score all papers on both axes.

    Returns list of ScoredPaper objects sorted by composite score.
    """
    config = config or ScoringConfig()
    if config.prestige is None:
        config.prestige = load_prestige()
    scored = []

    for paper in papers:
        try:
            relevance = await score_relevance(paper, anchor, config)
            narrative = await score_narrative_potential(paper, config)
            composite = compute_composite_score(relevance, narrative)

            scored.append(ScoredPaper(
                paper=paper,
                relevance_score=relevance,
                narrative_potential_score=narrative,
                composite_score=composite,
            ))
        except Exception as e:
            logger.warning(f"Failed to score {paper.arxiv_id}: {e}")
            continue

    # Sort by composite score, descending
    scored.sort(key=lambda x: x.composite_score, reverse=True)

    logger.info(f"Scored {len(scored)}/{len(papers)} papers")
    return scored


async def score_papers_two_pass(
    papers: List[Paper],
    anchor: AnchorDocument,
    config: Optional[ScoringConfig] = None,
) -> List[ScoredPaper]:
    """
    Two-pass scoring: relevance first (pure Python), then LLM narrative
    only for the top N candidates.
    """
    config = config or ScoringConfig()
    if config.prestige is None:
        config.prestige = load_prestige()

    # Pass 1: score relevance for all papers (no LLM, instant)
    relevance_scores = {}
    for paper in papers:
        relevance_scores[paper.arxiv_id] = await score_relevance(paper, anchor, config)

    # Rank by relevance, take top N for LLM scoring
    sorted_by_relevance = sorted(papers, key=lambda p: relevance_scores[p.arxiv_id], reverse=True)
    top_candidates = sorted_by_relevance[:config.relevance_cutoff_count]
    rest = sorted_by_relevance[config.relevance_cutoff_count:]

    # Pass 2: LLM narrative scoring for top candidates only (concurrent)
    sem = asyncio.Semaphore(5)

    async def _score_one(paper):
        async with sem:
            narrative = await score_narrative_potential(paper, config)
        relevance = relevance_scores[paper.arxiv_id]
        composite = compute_composite_score(relevance, narrative)
        return ScoredPaper(
            paper=paper,
            relevance_score=relevance,
            narrative_potential_score=narrative,
            composite_score=composite,
        )

    scored = list(await asyncio.gather(*[_score_one(p) for p in top_candidates]))

    # Rest get heuristic narrative score (no LLM)
    for paper in rest:
        relevance = relevance_scores[paper.arxiv_id]
        narrative = _heuristic_narrative_score(paper)
        composite = compute_composite_score(relevance, narrative)
        scored.append(ScoredPaper(
            paper=paper,
            relevance_score=relevance,
            narrative_potential_score=narrative,
            composite_score=composite,
        ))

    scored.sort(key=lambda x: x.composite_score, reverse=True)
    logger.info(f"Two-pass scored {len(scored)} papers ({len(top_candidates)} with LLM)")
    return scored


def score_signals(
    papers: List[Paper],
    prestige: Optional[dict] = None,
    half_life_days: float = 14.0,
) -> Dict[str, float]:
    """Compute a 1.0–10.0 signal strength score per paper without keyword gates.

    Combines log-scaled community traction (with a multi-source bonus),
    citation/author quality, curated lab/author prestige, and a gentle recency
    tiebreaker. Returns ``{paper.arxiv_id: score}``.
    """
    if not papers:
        return {}
    prestige_map = prestige if prestige is not None else load_prestige()
    scores: Dict[str, float] = {}

    for paper in papers:
        comm_components = []
        if (paper.hf_upvotes or 0) > 0:
            comm_components.append(min(math.log1p(paper.hf_upvotes) / math.log1p(80), 1.0))
        if (paper.hn_points or 0) > 0:
            comm_components.append(min(math.log1p(paper.hn_points) / math.log1p(150), 1.0))
        if (paper.reddit_score or 0) > 0:
            comm_components.append(min(math.log1p(paper.reddit_score) / math.log1p(150), 1.0))
        if (paper.github_stars or 0) > 0:
            comm_components.append(min(math.log1p(paper.github_stars) / math.log1p(1000), 1.0))
        if (paper.twitter_mentions or 0) > 0:
            comm_components.append(min(math.log1p(paper.twitter_mentions) / math.log1p(100), 1.0))

        traction = max(comm_components) if comm_components else 0.0
        if len(comm_components) >= 3:
            traction = min(1.0, traction + 0.15)
        elif len(comm_components) == 2:
            traction = min(1.0, traction + 0.10)

        cite_norm = (
            min(math.log1p(paper.citation_count) / math.log1p(30), 1.0)
            if (paper.citation_count or 0) > 0
            else 0.0
        )
        infl_norm = (
            min(math.log1p(paper.influential_citation_count) / math.log1p(10), 1.0)
            if (getattr(paper, "influential_citation_count", 0) or 0) > 0
            else 0.0
        )
        h_norm = min((getattr(paper, "max_author_h_index", 0) or 0) / 60.0, 1.0)
        quality = max(cite_norm, infl_norm, h_norm)

        prestige_comp = prestige_score(paper, prestige_map)
        recency = _recency_signal(paper, half_life_days)

        raw = 0.45 * traction + 0.25 * quality + 0.15 * prestige_comp + 0.15 * recency
        scores[paper.arxiv_id] = round(max(1.0, min(10.0, raw * 9.0 + 1.0)), 2)

    return scores


BATCH_TRIAGE_PROMPT = """\
You are screening AI research papers for Signal, a weekly newsletter for technically literate non-researchers (software engineers, PMs, founders — people who build with or decide on AI, not paper readers).

For each paper below, score its editorial value from 1 to 10 on:
- Surprise factor: challenges assumptions or reveals an unexpected capability/failure
- Concreteness: clear real-world example or measurable result with baseline (penalize vague claims)
- Practitioner relevance: informs a decision builders or leaders face now
- Non-researcher legibility: explainable without transformer/math internals

{steering_block}

Papers:
{papers_block}

Respond with ONLY a JSON array (one object per paper, in order):
[
  {{
    "id": "<paper id>",
    "score": <number 1-10>,
    "topic_tag": "<2-4 word topic label>",
    "pitch": "<one sentence: what can now be done or what assumption broke>"
  }}
]
"""


@api_retry
async def _triage_batch_with_anthropic(
    prompt: str,
    model: str,
    api_key: Optional[str],
) -> str:
    import anthropic

    client = anthropic.AsyncAnthropic(api_key=api_key)
    response = await client.messages.create(
        model=model,
        max_tokens=2048,
        messages=[{"role": "user", "content": prompt}],
    )
    return extract_anthropic_text(response)


def _parse_triage_batch_response(text: str) -> List[dict]:
    cleaned = text.strip()
    if "```" in cleaned:
        m = re.search(r"```(?:json)?\s*(\[.*?\])\s*```", cleaned, re.DOTALL)
        if m:
            cleaned = m.group(1)
    try:
        data = json.loads(cleaned)
        if isinstance(data, list):
            return [d for d in data if isinstance(d, dict)]
    except json.JSONDecodeError:
        pass
    m = re.search(r"\[.*\]", cleaned, re.DOTALL)
    if m:
        try:
            data = json.loads(m.group(0))
            if isinstance(data, list):
                return [d for d in data if isinstance(d, dict)]
        except json.JSONDecodeError:
            pass
    return []


async def triage_papers_batch(
    papers: List[Paper],
    steering=None,
    config: Optional[ScoringConfig] = None,
    batch_size: int = 15,
) -> Dict[str, dict]:
    """Score a pool of papers in batches using Claude Haiku 5.5.

    Returns ``{paper.arxiv_id: {"score": float, "topic_tag": str, "pitch": str}}``.
    Degrades per-batch to ``_heuristic_narrative_score`` on any failure.
    """
    if not papers:
        return {}
    config = config or ScoringConfig()
    model = config.llm_model or DEFAULT_FAST_MODEL
    steering_block = steering.to_prompt_block() if steering is not None else ""

    results: Dict[str, dict] = {}
    batches = [papers[i : i + batch_size] for i in range(0, len(papers), batch_size)]
    sem = asyncio.Semaphore(4)

    async def _run_batch(batch: List[Paper]) -> None:
        lines = []
        by_cid = {}
        for p in batch:
            cid = canonical_arxiv_id(p.arxiv_id)
            by_cid[cid] = p
            area = primary_area(p)
            abstract_snippet = (p.abstract or "")[:650]
            lines.append(
                f"- id: {cid} | area: {area} | title: {p.title}\n  abstract: {abstract_snippet}"
            )
        prompt = BATCH_TRIAGE_PROMPT.format(
            steering_block=steering_block,
            papers_block="\n".join(lines),
        )
        try:
            async with sem:
                raw = await _triage_batch_with_anthropic(
                    prompt, model=model, api_key=config.anthropic_api_key
                )
            parsed = _parse_triage_batch_response(raw)
            for item in parsed:
                raw_id = canonical_arxiv_id(str(item.get("id") or ""))
                paper = by_cid.get(raw_id)
                if paper is None:
                    continue
                try:
                    sc = max(1.0, min(10.0, float(item["score"])))
                except (KeyError, TypeError, ValueError):
                    sc = _heuristic_narrative_score(paper)
                results[paper.arxiv_id] = {
                    "score": round(sc, 2),
                    "topic_tag": str(item.get("topic_tag") or "").strip(),
                    "pitch": str(item.get("pitch") or "").strip(),
                }
        except Exception as e:
            logger.warning(f"Batch triage failed ({e}); using heuristic fallback for batch")

        for p in batch:
            if p.arxiv_id not in results:
                results[p.arxiv_id] = {
                    "score": round(_heuristic_narrative_score(p), 2),
                    "topic_tag": primary_area(p),
                    "pitch": "",
                }

    await asyncio.gather(*[_run_batch(b) for b in batches])
    return results
