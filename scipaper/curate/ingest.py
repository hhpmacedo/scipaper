"""
Paper ingestion and signal-first discovery from multiple sources.
"""

import asyncio
import logging
import os
import re
import xml.etree.ElementTree as ET
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlencode

import httpx

from .models import (
    CATEGORY_AREAS,
    Author,
    Paper,
    PaperCategory,
    canonical_arxiv_id,
    extract_github_repo,
)

logger = logging.getLogger(__name__)

# ArXiv Atom feed namespace
ARXIV_NS = "http://www.w3.org/2005/Atom"
ARXIV_API_NS = "http://arxiv.org/schemas/atom"

_ARXIV_ID_EXTRACT_RE = re.compile(r"\b(\d{4}\.\d{4,5})(?:v\d+)?\b")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


def _norm_title(title: str) -> str:
    return _NON_ALNUM_RE.sub(" ", (title or "").lower()).strip()


def _extract_arxiv_ids_from_text(text: str) -> List[str]:
    if not text:
        return []
    return list(dict.fromkeys(_ARXIV_ID_EXTRACT_RE.findall(text)))


@dataclass
class IngestConfig:
    """Configuration for ingestion."""

    categories: List[str] = None
    days_back: int = 7
    max_papers: int = 200
    enable_twitter: bool = False
    twitter_bearer_token: Optional[str] = None

    # Signal-first discovery + stratified ArXiv coverage (v4.0)
    enable_discovery_feeds: bool = True
    stratified_per_area: int = 12
    discovery_days_back: int = 21

    def __post_init__(self):
        if self.categories is None:
            self.categories = [c.value for c in PaperCategory]
        if self.twitter_bearer_token is None:
            self.twitter_bearer_token = os.environ.get("TWITTER_BEARER_TOKEN")


class ArxivSource:
    """
    Fetch papers from ArXiv API.

    API Docs: https://info.arxiv.org/help/api/basics.html
    """

    BASE_URL = "https://export.arxiv.org/api/query"
    PAGE_SIZE = 100

    def __init__(self, config: IngestConfig):
        self.config = config

    def _build_query(self, categories: Optional[List[str]] = None) -> str:
        """Build ArXiv search query string for configured categories."""
        cats = categories or self.config.categories
        cat_queries = [f"cat:{cat}" for cat in cats]
        return " OR ".join(cat_queries)

    def _parse_entry(self, entry: ET.Element) -> Paper:
        """Parse a single ArXiv Atom entry into a Paper."""
        # Extract ArXiv ID from the entry id URL
        id_url = entry.findtext(f"{{{ARXIV_NS}}}id", "")
        arxiv_id = id_url.split("/abs/")[-1] if "/abs/" in id_url else id_url

        title = entry.findtext(f"{{{ARXIV_NS}}}title", "").strip()
        # Normalize whitespace in title
        title = " ".join(title.split())

        abstract = entry.findtext(f"{{{ARXIV_NS}}}summary", "").strip()
        abstract = " ".join(abstract.split())

        # Authors
        authors = []
        for author_el in entry.findall(f"{{{ARXIV_NS}}}author"):
            name = author_el.findtext(f"{{{ARXIV_NS}}}name", "")
            affiliation_el = author_el.find(f"{{{ARXIV_API_NS}}}affiliation")
            affiliation = affiliation_el.text if affiliation_el is not None else None
            authors.append(Author(name=name, affiliation=affiliation))

        # Categories
        categories = []
        for cat_el in entry.findall(f"{{{ARXIV_NS}}}category"):
            term = cat_el.get("term")
            if term:
                categories.append(term)

        # Published date
        published_str = entry.findtext(f"{{{ARXIV_NS}}}published", "")
        published_date = None
        if published_str:
            try:
                published_date = datetime.fromisoformat(
                    published_str.replace("Z", "+00:00")
                )
            except ValueError:
                pass

        # PDF link
        pdf_url = None
        for link_el in entry.findall(f"{{{ARXIV_NS}}}link"):
            if link_el.get("title") == "pdf":
                pdf_url = link_el.get("href")
                break

        if not pdf_url and arxiv_id:
            pdf_url = f"https://arxiv.org/pdf/{arxiv_id}.pdf"

        return Paper(
            arxiv_id=arxiv_id,
            title=title,
            abstract=abstract,
            authors=authors,
            categories=categories,
            published_date=published_date,
            pdf_url=pdf_url,
            github_repo=extract_github_repo(abstract),
        )

    def _parse_feed(self, xml_text: str) -> List[Paper]:
        root = ET.fromstring(xml_text)
        entries = root.findall(f"{{{ARXIV_NS}}}entry")
        papers: List[Paper] = []
        for entry in entries:
            try:
                paper = self._parse_entry(entry)
                if paper.title:
                    papers.append(paper)
            except Exception as e:
                logger.warning(f"Failed to parse entry: {e}")
        return papers

    async def fetch(
        self,
        categories: Optional[List[str]] = None,
        max_papers: Optional[int] = None,
        days_back: Optional[int] = None,
        client: Optional[httpx.AsyncClient] = None,
    ) -> List[Paper]:
        """Fetch recent papers from ArXiv."""
        cats = categories or self.config.categories
        limit = max_papers if max_papers is not None else self.config.max_papers
        lookback = days_back if days_back is not None else self.config.days_back
        query = self._build_query(cats)
        logger.info(f"Fetching papers from ArXiv for categories: {cats}")

        papers: List[Paper] = []
        start = 0

        async def _get(c: httpx.AsyncClient, url: str) -> str:
            response = await c.get(url)
            response.raise_for_status()
            return response.text

        owns_client = client is None
        c = client or httpx.AsyncClient(timeout=30.0)
        try:
            while len(papers) < limit:
                batch_size = min(self.PAGE_SIZE, limit - len(papers))
                params = {
                    "search_query": query,
                    "start": start,
                    "max_results": batch_size,
                    "sortBy": "submittedDate",
                    "sortOrder": "descending",
                }

                url = f"{self.BASE_URL}?{urlencode(params)}"
                logger.debug(f"Fetching {url}")

                xml_text = await _get(c, url)
                parsed = self._parse_feed(xml_text)

                if not parsed:
                    break

                cutoff_date = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(
                    days=lookback
                )

                for paper in parsed:
                    if (
                        paper.published_date
                        and paper.published_date.replace(tzinfo=None) < cutoff_date
                    ):
                        logger.info(f"Reached cutoff date ({cutoff_date.date()}), stopping")
                        return _deduplicate(papers)

                    papers.append(paper)

                start += len(parsed)
                if len(parsed) < batch_size:
                    break
        finally:
            if owns_client:
                await c.aclose()

        papers = _deduplicate(papers)
        logger.info(f"Fetched {len(papers)} papers from ArXiv")
        return papers

    async def fetch_by_ids(
        self,
        arxiv_ids: List[str],
        client: Optional[httpx.AsyncClient] = None,
    ) -> List[Paper]:
        """Fetch full ArXiv metadata for specific canonical arXiv IDs in batches of 50."""
        clean_ids = list(
            dict.fromkeys(canonical_arxiv_id(aid) for aid in arxiv_ids if aid)
        )
        if not clean_ids:
            return []

        results: List[Paper] = []
        owns_client = client is None
        c = client or httpx.AsyncClient(timeout=30.0)
        try:
            for i in range(0, len(clean_ids), 50):
                chunk = clean_ids[i : i + 50]
                params = {
                    "id_list": ",".join(chunk),
                    "max_results": len(chunk),
                }
                url = f"{self.BASE_URL}?{urlencode(params)}"
                try:
                    resp = await c.get(url)
                    resp.raise_for_status()
                    results.extend(self._parse_feed(resp.text))
                except Exception as e:
                    logger.warning(f"ArXiv id_list batch failed ({len(chunk)} ids): {e}")
        finally:
            if owns_client:
                await c.aclose()

        return _deduplicate(results)

    async def fetch_stratified(
        self,
        per_area: int = 12,
        days_back: int = 7,
        client: Optional[httpx.AsyncClient] = None,
    ) -> List[Paper]:
        """Fetch up to ``per_area`` recent papers per coarse research area.

        Prevents high-volume cs.CL/cs.LG submissions from drowning out robotics,
        vision, speech, HCI, security, and society papers.
        """
        by_area: Dict[str, List[str]] = defaultdict(list)
        for cat in self.config.categories:
            area = CATEGORY_AREAS.get(cat, "other")
            by_area[area].append(cat)

        sem = asyncio.Semaphore(2)
        owns_client = client is None
        c = client or httpx.AsyncClient(timeout=30.0)
        try:
            async def _fetch_area(area: str, cats: List[str]) -> List[Paper]:
                async with sem:
                    try:
                        papers = await self.fetch(
                            categories=cats,
                            max_papers=per_area,
                            days_back=days_back,
                            client=c,
                        )
                        for p in papers:
                            if "arxiv-stratified" not in p.discovery_sources:
                                p.discovery_sources.append("arxiv-stratified")
                        return papers
                    except Exception as e:
                        logger.warning(f"Stratified ArXiv fetch failed for {area}: {e}")
                        return []

            batches = await asyncio.gather(
                *[_fetch_area(area, cats) for area, cats in by_area.items()]
            )
        finally:
            if owns_client:
                await c.aclose()

        combined = [p for batch in batches for p in batch]
        return _deduplicate(combined)


class HFDailyPapersSource:
    """Discover trending papers + upvotes + GitHub repos from Hugging Face Daily Papers."""

    API_URL = "https://huggingface.co/api/daily_papers"

    async def discover(
        self,
        limit: int = 100,
        client: Optional[httpx.AsyncClient] = None,
    ) -> Dict[str, dict]:
        """Return ``{canonical_arxiv_id: signal_dict}``. Degrades to ``{}`` on error."""
        url = f"{self.API_URL}?limit={limit}"
        try:
            if client:
                resp = await client.get(url, timeout=15.0)
            else:
                async with httpx.AsyncClient(timeout=15.0) as c:
                    resp = await c.get(url)
            resp.raise_for_status()
            items = resp.json()
            if not isinstance(items, list):
                return {}

            discovered: Dict[str, dict] = {}
            for item in items:
                if not isinstance(item, dict):
                    continue
                paper_obj = item.get("paper") or {}
                raw_id = paper_obj.get("id") or item.get("id") or ""
                cid = canonical_arxiv_id(str(raw_id))
                if not _ARXIV_ID_EXTRACT_RE.fullmatch(cid):
                    continue

                org_obj = paper_obj.get("organization") or item.get("organization") or {}
                org_name = ""
                if isinstance(org_obj, dict):
                    org_name = org_obj.get("fullname") or org_obj.get("name") or ""

                repo_slug = extract_github_repo(paper_obj.get("githubRepo") or "")
                upvotes = int(paper_obj.get("upvotes", 0) or 0)
                stars = int(paper_obj.get("githubStars", 0) or 0)

                existing = discovered.get(cid)
                if existing is None or upvotes >= existing.get("hf_upvotes", 0):
                    discovered[cid] = {
                        "hf_upvotes": upvotes,
                        "github_repo": repo_slug,
                        "github_stars": stars,
                        "organization": org_name,
                        "title": (paper_obj.get("title") or item.get("title") or "").strip(),
                        "summary": (paper_obj.get("summary") or item.get("summary") or "").strip(),
                        "published_at": paper_obj.get("publishedAt") or item.get("publishedAt"),
                    }
            logger.info(f"HF Daily Papers discovered {len(discovered)} papers")
            return discovered
        except Exception as e:
            logger.warning(f"HF Daily Papers discovery failed ({e}); skipping")
            return {}


class HNDiscoverySource:
    """Discover arXiv papers discussed on Hacker News over the past N days."""

    SEARCH_URL = "https://hn.algolia.com/api/v1/search"

    async def discover(
        self,
        days_back: int = 21,
        min_points: int = 10,
        client: Optional[httpx.AsyncClient] = None,
    ) -> Dict[str, int]:
        """Return ``{canonical_arxiv_id: max_hn_points}``. Degrades to ``{}``."""
        cutoff_ts = int(
            (datetime.now(timezone.utc) - timedelta(days=days_back)).timestamp()
        )
        params = {
            "query": "arxiv.org",
            "tags": "story",
            "numericFilters": f"created_at_i>{cutoff_ts},points>={min_points}",
            "hitsPerPage": 100,
        }
        url = f"{self.SEARCH_URL}?{urlencode(params)}"
        try:
            if client:
                resp = await client.get(url, timeout=15.0)
            else:
                async with httpx.AsyncClient(timeout=15.0) as c:
                    resp = await c.get(url)
            resp.raise_for_status()
            hits = (resp.json() or {}).get("hits") or []

            discovered: Dict[str, int] = {}
            for hit in hits:
                points = int(hit.get("points", 0) or 0)
                text = f"{hit.get('url') or ''} {hit.get('story_text') or ''}"
                for cid in _extract_arxiv_ids_from_text(text):
                    discovered[cid] = max(discovered.get(cid, 0), points)
            logger.info(f"HN discovery found {len(discovered)} arXiv papers")
            return discovered
        except Exception as e:
            logger.warning(f"HN discovery failed ({e}); skipping")
            return {}


class RedditDiscoverySource:
    """Discover arXiv papers trending on AI/ML subreddits."""

    SUBREDDITS = ("MachineLearning", "LocalLLaMA")

    async def discover(
        self,
        subreddits: Tuple[str, ...] = SUBREDDITS,
        min_score: int = 20,
        client: Optional[httpx.AsyncClient] = None,
    ) -> Dict[str, int]:
        """Return ``{canonical_arxiv_id: max_reddit_score}``. Degrades to ``{}``."""
        headers = {"User-Agent": "signal-newsletter/1.0 (research aggregator)"}
        discovered: Dict[str, int] = {}

        owns_client = client is None
        c = client or httpx.AsyncClient(timeout=15.0)
        try:
            for sub in subreddits:
                url = f"https://www.reddit.com/r/{sub}/top.json?t=month&limit=50"
                try:
                    resp = await c.get(url, headers=headers, timeout=10.0)
                    if resp.status_code != 200:
                        continue
                    children = ((resp.json() or {}).get("data") or {}).get("children") or []
                    for child in children:
                        post = (child or {}).get("data") or {}
                        score = int(post.get("score", 0) or 0)
                        if score < min_score:
                            continue
                        text = f"{post.get('url') or ''} {post.get('selftext') or ''}"
                        for cid in _extract_arxiv_ids_from_text(text):
                            discovered[cid] = max(discovered.get(cid, 0), score)
                except Exception as e:
                    logger.debug(f"Reddit discovery failed for r/{sub}: {e}")
        finally:
            if owns_client:
                await c.aclose()

        logger.info(f"Reddit discovery found {len(discovered)} arXiv papers")
        return discovered


class OpenAlexSource:
    """Batch-enrich papers via OpenAlex (free, no key: citations + institutional affiliations)."""

    WORKS_URL = "https://api.openalex.org/works"
    BATCH_SIZE = 40

    async def enrich_batch(
        self,
        papers: List[Paper],
        client: Optional[httpx.AsyncClient] = None,
    ) -> List[Paper]:
        """Populate citation counts and missing author affiliations in batches."""
        if not papers:
            return papers

        by_cid: Dict[str, Paper] = {canonical_arxiv_id(p.arxiv_id): p for p in papers}
        by_title: Dict[str, Paper] = {_norm_title(p.title): p for p in papers if p.title}
        cids = [cid for cid in by_cid if _ARXIV_ID_EXTRACT_RE.fullmatch(cid)]
        if not cids:
            return papers

        headers = {"User-Agent": "signal-newsletter/1.0 (mailto:signal@hugohmacedo.com)"}
        owns_client = client is None
        c = client or httpx.AsyncClient(timeout=20.0)
        try:
            for i in range(0, len(cids), self.BATCH_SIZE):
                chunk = cids[i : i + self.BATCH_SIZE]
                doi_filter = "|".join(f"https://doi.org/10.48550/arXiv.{cid}" for cid in chunk)
                params = {
                    "filter": f"doi:{doi_filter}",
                    "select": "doi,title,cited_by_count,authorships,locations",
                    "per_page": 50,
                }
                url = f"{self.WORKS_URL}?{urlencode(params)}"
                try:
                    resp = await c.get(url, headers=headers, timeout=15.0)
                    if resp.status_code != 200:
                        logger.debug(f"OpenAlex batch HTTP {resp.status_code}")
                        continue
                    works = (resp.json() or {}).get("results") or []
                    for work in works:
                        paper = self._match_work(work, by_cid, by_title)
                        if paper is not None:
                            self._apply_work(paper, work)
                except Exception as e:
                    logger.warning(f"OpenAlex batch lookup failed: {e}")
        finally:
            if owns_client:
                await c.aclose()

        return papers

    def _match_work(
        self,
        work: dict,
        by_cid: Dict[str, Paper],
        by_title: Dict[str, Paper],
    ) -> Optional[Paper]:
        doi = work.get("doi") or ""
        for cid in _extract_arxiv_ids_from_text(doi):
            if cid in by_cid:
                return by_cid[cid]
        for loc in work.get("locations") or []:
            landing = (loc or {}).get("landing_page_url") or ""
            for cid in _extract_arxiv_ids_from_text(landing):
                if cid in by_cid:
                    return by_cid[cid]
        norm = _norm_title(work.get("title") or "")
        return by_title.get(norm)

    def _apply_work(self, paper: Paper, work: dict) -> None:
        cited = int(work.get("cited_by_count") or 0)
        if cited > paper.citation_count:
            paper.citation_count = cited

        authorships = work.get("authorships") or []
        if not authorships:
            return

        # Map institution display names by author name, falling back to positional alignment.
        inst_by_name: Dict[str, str] = {}
        ordered_insts: List[Optional[str]] = []
        for auth in authorships:
            insts = [
                inst.get("display_name")
                for inst in (auth.get("institutions") or [])
                if inst.get("display_name")
            ]
            label = "; ".join(dict.fromkeys(insts)) if insts else None
            ordered_insts.append(label)
            raw_name = ((auth.get("author") or {}).get("display_name") or "").strip().lower()
            if raw_name and label:
                inst_by_name[raw_name] = label

        for idx, author in enumerate(paper.authors):
            if author.affiliation:
                continue
            matched = inst_by_name.get((author.name or "").strip().lower())
            if not matched and idx < len(ordered_insts):
                matched = ordered_insts[idx]
            if matched:
                author.affiliation = matched


class SemanticScholarSource:
    """
    Enrich papers with Semantic Scholar data.

    API Docs: https://api.semanticscholar.org/
    """

    BASE_URL = "https://api.semanticscholar.org/graph/v1"
    BATCH_SIZE = 100

    def __init__(self, api_key: Optional[str] = None):
        self.api_key = (
            api_key
            or os.environ.get("SEMANTIC_SCHOLAR_KEY")
            or os.environ.get("SEMANTIC_SCHOLAR_API_KEY")
        )

    def _apply_payload(self, paper: Paper, data: dict) -> None:
        if not isinstance(data, dict):
            return
        paper.citation_count = max(paper.citation_count, int(data.get("citationCount", 0) or 0))
        paper.reference_count = max(paper.reference_count, int(data.get("referenceCount", 0) or 0))

        ext_ids = data.get("externalIds") or {}
        if ext_ids and not paper.semantic_scholar_id:
            paper.semantic_scholar_id = ext_ids.get("CorpusId")

        paper.influential_citation_count = max(
            paper.influential_citation_count,
            int(data.get("influentialCitationCount", 0) or 0),
        )
        authors = data.get("authors") or []
        h_indices = [(a.get("hIndex") or 0) for a in authors if isinstance(a, dict)]
        if h_indices:
            paper.max_author_h_index = max(paper.max_author_h_index, max(h_indices))

    async def enrich(self, paper: Paper, client: Optional[httpx.AsyncClient] = None) -> Paper:
        """Add citation counts and other metadata from Semantic Scholar."""
        logger.debug(f"Enriching paper {paper.arxiv_id} with Semantic Scholar data")

        headers = {}
        if self.api_key:
            headers["x-api-key"] = self.api_key

        cid = canonical_arxiv_id(paper.arxiv_id)
        url = (
            f"{self.BASE_URL}/paper/ArXiv:{cid}"
            f"?fields=citationCount,referenceCount,influentialCitationCount,externalIds,authors.hIndex"
        )

        try:
            if client:
                response = await client.get(url, headers=headers, timeout=10.0)
            else:
                async with httpx.AsyncClient(timeout=10.0) as c:
                    response = await c.get(url, headers=headers)

            if response.status_code == 404:
                logger.debug(f"Paper {paper.arxiv_id} not found in Semantic Scholar")
                return paper

            response.raise_for_status()
            self._apply_payload(paper, response.json())

        except Exception as e:
            logger.warning(f"Semantic Scholar lookup failed for {paper.arxiv_id}: {e}")

        return paper

    async def enrich_batch(
        self,
        papers: List[Paper],
        client: Optional[httpx.AsyncClient] = None,
    ) -> List[Paper]:
        """Enrich up to 100 papers per request via Semantic Scholar /paper/batch."""
        if not papers:
            return papers

        headers = {}
        if self.api_key:
            headers["x-api-key"] = self.api_key

        url = (
            f"{self.BASE_URL}/paper/batch"
            "?fields=citationCount,referenceCount,influentialCitationCount,externalIds,authors.hIndex"
        )
        valid_papers = [
            p for p in papers if _ARXIV_ID_EXTRACT_RE.fullmatch(canonical_arxiv_id(p.arxiv_id))
        ]
        if not valid_papers:
            return papers

        owns_client = client is None
        c = client or httpx.AsyncClient(timeout=20.0)
        try:
            for i in range(0, len(valid_papers), self.BATCH_SIZE):
                chunk = valid_papers[i : i + self.BATCH_SIZE]
                payload = {"ids": [f"ARXIV:{canonical_arxiv_id(p.arxiv_id)}" for p in chunk]}
                try:
                    resp = await c.post(url, headers=headers, json=payload, timeout=15.0)
                    if resp.status_code != 200:
                        logger.warning(f"Semantic Scholar batch HTTP {resp.status_code}")
                        continue
                    items = resp.json()
                    if not isinstance(items, list):
                        continue
                    for paper, data in zip(chunk, items):
                        if isinstance(data, dict):
                            self._apply_payload(paper, data)
                except Exception as e:
                    logger.warning(f"Semantic Scholar batch failed: {e}")
        finally:
            if owns_client:
                await c.aclose()

        return papers


class SocialSignalSource:
    """
    Gather social signals (Twitter, HN, Reddit) for papers.
    These are optional enrichments — failures are silently ignored.
    """

    async def get_twitter_mentions(
        self,
        paper: Paper,
        client: Optional[httpx.AsyncClient] = None,
        enabled: bool = False,
        bearer_token: Optional[str] = None,
    ) -> int:
        """
        Count mentions on X/Twitter via the recent-search counts endpoint.

        Off by default: makes NO network call unless explicitly enabled
        AND a bearer token is configured. Any error degrades to 0.
        """
        if not enabled or not bearer_token:
            return 0

        try:
            cid = canonical_arxiv_id(paper.arxiv_id)
            url = f"https://api.twitter.com/2/tweets/counts/recent?query={cid}"
            headers = {"Authorization": f"Bearer {bearer_token}"}
            if client:
                response = await client.get(url, headers=headers, timeout=5.0)
            else:
                async with httpx.AsyncClient(timeout=5.0) as c:
                    response = await c.get(url, headers=headers)
            if response.status_code == 200:
                response.raise_for_status()
                data = response.json()
                meta = data.get("meta") or {}
                return int(meta.get("total_tweet_count", 0) or 0)
        except Exception as e:
            logger.debug(f"Twitter lookup failed for {paper.arxiv_id}: {e}")
        return 0

    async def get_hn_points(self, paper: Paper, client: Optional[httpx.AsyncClient] = None) -> int:
        """Check if paper was posted on HN and get points."""
        try:
            cid = canonical_arxiv_id(paper.arxiv_id)
            url = f"https://hn.algolia.com/api/v1/search?query={cid}&tags=story"
            if client:
                response = await client.get(url, timeout=5.0)
            else:
                async with httpx.AsyncClient(timeout=5.0) as c:
                    response = await c.get(url)
            if response.status_code == 200:
                data = response.json()
                hits = data.get("hits", [])
                if hits:
                    return max(h.get("points", 0) or 0 for h in hits)
        except Exception as e:
            logger.debug(f"HN lookup failed for {paper.arxiv_id}: {e}")
        return 0

    async def get_reddit_score(self, paper: Paper, client: Optional[httpx.AsyncClient] = None) -> int:
        """Check r/MachineLearning for paper mentions and return the top post score."""
        try:
            cid = canonical_arxiv_id(paper.arxiv_id)
            url = (
                "https://www.reddit.com/r/MachineLearning/search.json"
                f"?q={cid}&restrict_sr=1&sort=top"
            )
            headers = {"User-Agent": "signal-newsletter/1.0 (research aggregator)"}
            if client:
                response = await client.get(url, headers=headers, timeout=5.0)
            else:
                async with httpx.AsyncClient(timeout=5.0) as c:
                    response = await c.get(url, headers=headers)
            if response.status_code == 200:
                data = response.json()
                children = (data.get("data") or {}).get("children") or []
                scores = [
                    (child.get("data") or {}).get("score", 0) or 0
                    for child in children
                ]
                if scores:
                    return max(scores)
        except Exception as e:
            logger.debug(f"Reddit lookup failed for {paper.arxiv_id}: {e}")
        return 0


class CommunitySignalSource:
    """
    Gather community signals (Hugging Face Papers upvotes, GitHub stars).

    These are the most fragile external sources — any deviation in response
    shape, any network error, any missing field must degrade to 0. Never raise.
    """

    async def get_hf_upvotes(self, paper: Paper, client: Optional[httpx.AsyncClient] = None) -> int:
        """Look up Hugging Face Papers upvotes for this arXiv ID."""
        try:
            cid = canonical_arxiv_id(paper.arxiv_id)
            url = f"https://huggingface.co/api/papers/{cid}"
            if client:
                response = await client.get(url, timeout=5.0)
            else:
                async with httpx.AsyncClient(timeout=5.0) as c:
                    response = await c.get(url)
            if response.status_code == 200:
                response.raise_for_status()
                data = response.json()
                return int(data.get("upvotes", 0) or 0)
        except Exception as e:
            logger.debug(f"HF Papers lookup failed for {paper.arxiv_id}: {e}")
        return 0

    async def get_github_stars(self, paper: Paper, client: Optional[httpx.AsyncClient] = None) -> int:
        """Look up GitHub stars for the paper's linked repo, if known."""
        if not paper.github_repo:
            return 0
        try:
            url = f"https://api.github.com/repos/{paper.github_repo}"
            if client:
                response = await client.get(url, timeout=5.0)
            else:
                async with httpx.AsyncClient(timeout=5.0) as c:
                    response = await c.get(url)
            if response.status_code == 200:
                response.raise_for_status()
                data = response.json()
                return int(data.get("stargazers_count", 0) or 0)
        except Exception as e:
            logger.debug(f"GitHub stars lookup failed for {paper.github_repo}: {e}")
        return 0


def _merge_papers(dst: Paper, src: Paper) -> None:
    """Merge traction signals, repo, affiliations, and discovery sources from ``src`` into ``dst``."""
    dst.citation_count = max(dst.citation_count, src.citation_count)
    dst.reference_count = max(dst.reference_count, src.reference_count)
    dst.influential_citation_count = max(
        dst.influential_citation_count, src.influential_citation_count
    )
    dst.max_author_h_index = max(dst.max_author_h_index, src.max_author_h_index)
    dst.twitter_mentions = max(dst.twitter_mentions, src.twitter_mentions)
    dst.hn_points = max(dst.hn_points, src.hn_points)
    dst.reddit_score = max(dst.reddit_score, src.reddit_score)
    dst.hf_upvotes = max(dst.hf_upvotes, src.hf_upvotes)
    dst.github_stars = max(dst.github_stars, src.github_stars)

    if not dst.github_repo and src.github_repo:
        dst.github_repo = src.github_repo
    if not dst.semantic_scholar_id and src.semantic_scholar_id:
        dst.semantic_scholar_id = src.semantic_scholar_id
    if not dst.full_text and src.full_text:
        dst.full_text = src.full_text

    for s in src.discovery_sources or []:
        if s not in dst.discovery_sources:
            dst.discovery_sources.append(s)

    if src.authors and dst.authors:
        for i, author in enumerate(dst.authors):
            if not author.affiliation and i < len(src.authors) and src.authors[i].affiliation:
                author.affiliation = src.authors[i].affiliation


def _deduplicate(papers: List[Paper]) -> List[Paper]:
    """Deduplicate papers by canonical ArXiv ID, merging signals on collisions."""
    by_cid: Dict[str, Paper] = {}
    unique: List[Paper] = []
    for paper in papers:
        cid = canonical_arxiv_id(paper.arxiv_id)
        existing = by_cid.get(cid)
        if existing is None:
            by_cid[cid] = paper
            unique.append(paper)
        else:
            _merge_papers(existing, paper)
    return unique


async def enrich_papers_batch(
    papers: List[Paper],
    config: Optional[IngestConfig] = None,
    client: Optional[httpx.AsyncClient] = None,
    refresh_community: bool = False,
) -> List[Paper]:
    """Batch-enrich a list of papers (used for both fresh ingestion and backlog refresh).

    - Extracts GitHub repo slugs from abstracts when missing
    - Batch-queries OpenAlex (citations + institutions) and Semantic Scholar
    - Fetches GitHub stars for papers with a known repo
    - Optionally refreshes HF/HN/Reddit for papers whose signals weren't already
      supplied by discovery feeds
    """
    if not papers:
        return papers

    config = config or IngestConfig()
    for p in papers:
        if not p.github_repo and p.abstract:
            p.github_repo = extract_github_repo(p.abstract)

    owns_client = client is None
    c = client or httpx.AsyncClient(timeout=20.0, follow_redirects=True)
    try:
        openalex = OpenAlexSource()
        semantic = SemanticScholarSource()
        community = CommunitySignalSource()
        social = SocialSignalSource()

        await asyncio.gather(
            openalex.enrich_batch(papers, c),
            semantic.enrich_batch(papers, c),
        )

        # Fetch GitHub stars for papers with a repo slug and stars == 0 (or refreshing).
        sem_gh = asyncio.Semaphore(5)

        async def _gh(paper: Paper):
            if not paper.github_repo:
                return
            if paper.github_stars > 0 and not refresh_community:
                return
            async with sem_gh:
                stars = await community.get_github_stars(paper, c)
                paper.github_stars = max(paper.github_stars, stars)

        await asyncio.gather(*[_gh(p) for p in papers])

        if refresh_community:
            sem_comm = asyncio.Semaphore(5)

            async def _refresh_one(paper: Paper):
                async with sem_comm:
                    hf, hn = await asyncio.gather(
                        community.get_hf_upvotes(paper, c),
                        social.get_hn_points(paper, c),
                    )
                    paper.hf_upvotes = max(paper.hf_upvotes, hf)
                    paper.hn_points = max(paper.hn_points, hn)

            await asyncio.gather(*[_refresh_one(p) for p in papers])

        if config.enable_twitter and config.twitter_bearer_token:
            sem_tw = asyncio.Semaphore(5)

            async def _tw(paper: Paper):
                async with sem_tw:
                    paper.twitter_mentions = max(
                        paper.twitter_mentions,
                        await social.get_twitter_mentions(
                            paper,
                            c,
                            enabled=True,
                            bearer_token=config.twitter_bearer_token,
                        ),
                    )

            await asyncio.gather(*[_tw(p) for p in papers])
    finally:
        if owns_client:
            await c.aclose()

    return papers


async def ingest_papers(
    config: Optional[IngestConfig] = None,
    client: Optional[httpx.AsyncClient] = None,
) -> List[Paper]:
    """
    Signal-first + stratified paper ingestion pipeline.

    1. Discover trending arXiv IDs concurrently from HF Daily Papers, HN, and Reddit
    2. Fetch ArXiv metadata for discovered IDs via ``id_list`` + stratified recent
       papers across all research areas (preventing cs.CL/cs.LG monoculture)
    3. Merge discovered community signals (upvotes, HN points, Reddit score, GitHub repo)
    4. Batch-enrich via OpenAlex (affiliations + citations), Semantic Scholar, and GitHub
    """
    config = config or IngestConfig()
    logger.info(f"Starting paper ingestion (days_back={config.days_back})")

    owns_client = client is None
    c = client or httpx.AsyncClient(timeout=20.0, follow_redirects=True)
    try:
        arxiv = ArxivSource(config)

        if not config.enable_discovery_feeds:
            papers = await arxiv.fetch(client=c)
            return await enrich_papers_batch(papers, config, c, refresh_community=True)

        hf_src = HFDailyPapersSource()
        hn_src = HNDiscoverySource()
        reddit_src = RedditDiscoverySource()

        hf_map, hn_map, reddit_map, stratified_papers = await asyncio.gather(
            hf_src.discover(limit=100, client=c),
            hn_src.discover(days_back=config.discovery_days_back, client=c),
            reddit_src.discover(client=c),
            arxiv.fetch_stratified(
                per_area=config.stratified_per_area,
                days_back=config.days_back,
                client=c,
            ),
        )

        discovered_ids = list(
            dict.fromkeys([*hf_map.keys(), *hn_map.keys(), *reddit_map.keys()])
        )
        discovered_papers = (
            await arxiv.fetch_by_ids(discovered_ids, client=c) if discovered_ids else []
        )

        # Fallback: if discovery + stratified both came back empty (e.g., mocked ArXiv fetch),
        # fall back to standard ArxivSource.fetch().
        if not discovered_papers and not stratified_papers:
            papers = await arxiv.fetch(client=c)
            return await enrich_papers_batch(papers, config, c, refresh_community=True)

        papers = _deduplicate([*discovered_papers, *stratified_papers])

        # Apply discovered community signals and ensure HF-discovered papers that ArXiv
        # didn't return still enter the pool with their HF metadata.
        by_cid = {canonical_arxiv_id(p.arxiv_id): p for p in papers}
        for cid, hf_info in hf_map.items():
            if cid not in by_cid and hf_info.get("title"):
                pub_dt = None
                if hf_info.get("published_at"):
                    try:
                        pub_dt = datetime.fromisoformat(
                            str(hf_info["published_at"]).replace("Z", "+00:00")
                        )
                    except ValueError:
                        pass
                p = Paper(
                    arxiv_id=cid,
                    title=hf_info["title"],
                    abstract=hf_info.get("summary") or "",
                    authors=[Author(name="Unknown", affiliation=hf_info.get("organization") or None)]
                    if hf_info.get("organization")
                    else [],
                    categories=["cs.AI"],
                    published_date=pub_dt,
                    pdf_url=f"https://arxiv.org/pdf/{cid}.pdf",
                )
                by_cid[cid] = p
                papers.append(p)

        for p in papers:
            cid = canonical_arxiv_id(p.arxiv_id)
            if cid in hf_map:
                info = hf_map[cid]
                p.hf_upvotes = max(p.hf_upvotes, info.get("hf_upvotes", 0))
                p.github_stars = max(p.github_stars, info.get("github_stars", 0))
                if not p.github_repo and info.get("github_repo"):
                    p.github_repo = info["github_repo"]
                if info.get("organization"):
                    for author in p.authors:
                        if not author.affiliation:
                            author.affiliation = info["organization"]
                            break
                if "hf-daily" not in p.discovery_sources:
                    p.discovery_sources.append("hf-daily")
            if cid in hn_map:
                p.hn_points = max(p.hn_points, hn_map[cid])
                if "hn" not in p.discovery_sources:
                    p.discovery_sources.append("hn")
            if cid in reddit_map:
                p.reddit_score = max(p.reddit_score, reddit_map[cid])
                if "reddit" not in p.discovery_sources:
                    p.discovery_sources.append("reddit")

        papers = await enrich_papers_batch(papers, config, c, refresh_community=False)
        logger.info(f"Ingestion complete: {len(papers)} papers processed")
        return papers
    finally:
        if owns_client:
            await c.aclose()
