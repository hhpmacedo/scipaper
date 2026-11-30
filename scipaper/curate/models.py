"""
Data models for the curation pipeline.
"""

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import List, Optional


class PaperCategory(str, Enum):
    """ArXiv categories we track. Broadened (Phase 2) to span the field, not just LLM/ML."""
    CS_AI = "cs.AI"      # AI / agents / reasoning
    CS_LG = "cs.LG"      # machine learning methods
    CS_CL = "cs.CL"      # NLP / language
    STAT_ML = "stat.ML"  # statistical ML
    CS_CV = "cs.CV"      # computer vision
    CS_RO = "cs.RO"      # robotics
    CS_MA = "cs.MA"      # multi-agent systems
    CS_HC = "cs.HC"      # human-computer interaction
    CS_CY = "cs.CY"      # computers & society (policy, economics, ethics)
    CS_SE = "cs.SE"      # software engineering
    CS_CR = "cs.CR"      # security & cryptography
    EESS_AS = "eess.AS"  # audio & speech


# Coarse research areas for edition diversity. Maps arXiv category -> area label.
CATEGORY_AREAS = {
    "cs.CL": "nlp",
    "cs.CV": "vision",
    "eess.IV": "vision",
    "cs.RO": "robotics",
    "cs.AI": "agents",
    "cs.MA": "agents",
    "cs.LG": "ml-methods",
    "stat.ML": "ml-methods",
    "cs.HC": "hci",
    "cs.CY": "society",
    "cs.SE": "software",
    "cs.CR": "security",
    "eess.AS": "speech",
}


def primary_area(paper: "Paper") -> str:
    """
    Map a paper to ONE coarse research area via its primary (first) arXiv
    category. Falls back to scanning all categories, then "other".
    """
    cats = paper.categories or []
    if cats and cats[0] in CATEGORY_AREAS:
        return CATEGORY_AREAS[cats[0]]
    for c in cats:
        if c in CATEGORY_AREAS:
            return CATEGORY_AREAS[c]
    return "other"


_ARXIV_VERSION_RE = re.compile(r"v\d+$")
_GITHUB_REPO_RE = re.compile(
    r"https?://(?:www\.)?github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)"
)
_GITHUB_IGNORED_OWNERS = {
    "orgs",
    "topics",
    "sponsors",
    "features",
    "marketplace",
    "settings",
    "issues",
    "pulls",
    "explore",
    "collections",
}


def canonical_arxiv_id(arxiv_id: str) -> str:
    """Strip trailing arXiv version suffix (e.g., '2611.31053v1' -> '2611.31053')."""
    if not arxiv_id:
        return ""
    return _ARXIV_VERSION_RE.sub("", arxiv_id.strip())


def extract_github_repo(text: str) -> Optional[str]:
    """Extract the first 'owner/repo' GitHub slug from a URL or text block."""
    if not text:
        return None
    for match in _GITHUB_REPO_RE.finditer(text):
        slug = match.group(1).rstrip(".,;:!?)\"'`")
        if slug.endswith(".git"):
            slug = slug[:-4]
        owner, _, repo = slug.partition("/")
        if not owner or not repo:
            continue
        if owner.lower() in _GITHUB_IGNORED_OWNERS:
            continue
        return f"{owner}/{repo}"
    return None


@dataclass
class Author:
    """Paper author."""
    name: str
    affiliation: Optional[str] = None


@dataclass
class Paper:
    """
    A research paper with metadata and scores.
    """
    # Core identifiers
    arxiv_id: str
    title: str
    abstract: str
    
    # Metadata
    authors: List[Author] = field(default_factory=list)
    categories: List[str] = field(default_factory=list)
    published_date: Optional[datetime] = None
    pdf_url: Optional[str] = None
    
    # Semantic Scholar enrichment
    semantic_scholar_id: Optional[str] = None
    citation_count: int = 0
    reference_count: int = 0
    influential_citation_count: int = 0
    max_author_h_index: int = 0

    # Social signals
    twitter_mentions: int = 0
    hn_points: int = 0
    reddit_score: int = 0
    hf_upvotes: int = 0
    github_stars: int = 0
    github_repo: Optional[str] = None  # "owner/repo", populated by community signal source when discoverable
    discovery_sources: List[str] = field(default_factory=list)

    # Processing state
    ingested_at: Optional[datetime] = None
    pdf_parsed: bool = False
    full_text: Optional[str] = None
    
    # Scores (computed)
    relevance_score: Optional[float] = None
    narrative_potential_score: Optional[float] = None
    composite_score: Optional[float] = None
    
    def __post_init__(self):
        if self.ingested_at is None:
            self.ingested_at = datetime.now(timezone.utc)


@dataclass
class AnchorDocument:
    """
    Weekly relevance anchor document.
    The only human input in the entire system.
    """
    week: str  # ISO week format: 2026-W10
    updated_by: str
    updated_at: datetime
    
    hot_topics: List[str] = field(default_factory=list)
    declining_topics: List[str] = field(default_factory=list)
    boost_keywords: List[str] = field(default_factory=list)
    institutions_of_interest: List[str] = field(default_factory=list)


@dataclass
class ScoredPaper:
    """
    A paper with its scores and selection status.
    """
    paper: Paper
    relevance_score: float  # 1-10
    narrative_potential_score: float  # 1-10
    composite_score: float
    
    selected_for_edition: bool = False
    selection_reason: Optional[str] = None
