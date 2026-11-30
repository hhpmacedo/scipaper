"""
End-to-end Signal pipeline orchestrator.

Wires together all stages:
  1. Curate:  Signal-first ingest → Rolling backlog + re-enrich → Triage → Editorial slate
  2. Generate: PDF parse → Tiered piece generation (1 Lead + tighter Features)
  3. Verify:  Concurrent fact-check + style check + lazy backup promotion
  4. Publish: Assemble edition (with recent-edition memory) → Email + Web
"""

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional

from .curate.ingest import IngestConfig, enrich_papers_batch, ingest_papers
from .curate.models import AnchorDocument, Paper, ScoredPaper, canonical_arxiv_id, primary_area
from .curate.score import (
    ScoringConfig,
    score_papers_two_pass,
    score_signals,
    triage_papers_batch,
)
from .curate.select import SelectionConfig, get_runners_up, select_edition_papers
from .curate.slate import load_recent_editions, select_editorial_slate
from .curate.steering import SteeringConfig, load_steering
from .generate.edition import AssemblyConfig, Edition, assemble_edition
from .generate.pdf_parser import ParserConfig, download_paper_pdf, parse_paper_pdf, save_hero_figure
from .generate.writer import GenerationConfig, generate_piece
from .publish.email import ButtondownConfig, DeliveryReport, send_edition_email
from .publish.web import (
    MANIFEST_FILE,
    WebConfig,
    generate_web_archive,
    issue_number_for_week,
    manifest_has_week,
)
from .verify.checker import VerificationConfig, attempt_auto_fix, verify_piece
from .verify.style import StyleConfig, check_style_compliance, tier_style_config

logger = logging.getLogger(__name__)


@dataclass
class PipelineConfig:
    """Top-level configuration for the full pipeline."""

    # Stage configs
    ingest: IngestConfig = field(default_factory=IngestConfig)
    scoring: ScoringConfig = field(default_factory=ScoringConfig)
    selection: SelectionConfig = field(default_factory=SelectionConfig)
    generation: GenerationConfig = field(default_factory=GenerationConfig)
    parser: ParserConfig = field(default_factory=ParserConfig)
    verification: VerificationConfig = field(default_factory=VerificationConfig)
    style: StyleConfig = field(default_factory=StyleConfig)
    assembly: AssemblyConfig = field(default_factory=AssemblyConfig)
    email: Optional[ButtondownConfig] = None
    web: Optional[WebConfig] = None

    # Pipeline settings
    week: str = ""
    issue_number: int = 1
    web_base_url: str = "https://signal.hugohmacedo.com"
    pdf_cache_dir: Path = Path("data/pdfs")
    max_verification_retries: int = 1
    skip_pdf_download: bool = False  # For testing without network
    use_cache: bool = True
    cache_db_path: Path = Path("data/cache.db")
    backlog_path: Path = Path("data/backlog.json")
    rolling_window_days: int = 28
    use_rolling_window: bool = True

    # Editorial slate & tiered edition settings (v4.0 / v5.0)
    use_editorial_slate: bool = True
    target_secondary_features: int = 3
    target_quick_takes: int = 5
    target_backups: int = 3
    triage_pool_size: int = 80
    steering_path: Path = Path("data/steering.yaml")


@dataclass
class PipelineResult:
    """Result of a full pipeline run."""

    edition: Optional[Edition] = None
    papers_ingested: int = 0
    papers_scored: int = 0
    papers_selected: int = 0
    pieces_generated: int = 0
    pieces_verified: int = 0
    pieces_passed: int = 0
    delivery_report: Optional[DeliveryReport] = None
    web_output: Optional[Path] = None
    errors: List[str] = field(default_factory=list)


def _select_triage_pool(
    pool: List[Paper],
    signal_scores: dict,
    max_size: int,
) -> List[Paper]:
    """Select top ``max_size`` candidates by signal score while preserving area breadth."""
    if len(pool) <= max_size:
        return list(pool)

    ordered = sorted(pool, key=lambda p: signal_scores.get(p.arxiv_id, 0.0), reverse=True)
    chosen: List[Paper] = []
    seen = set()

    # Reserve up to 3 top candidates per distinct research area first.
    per_area: dict = {}
    for p in ordered:
        area = primary_area(p)
        if per_area.get(area, 0) < 3:
            chosen.append(p)
            seen.add(p.arxiv_id)
            per_area[area] = per_area.get(area, 0) + 1
            if len(chosen) >= max_size:
                return chosen

    for p in ordered:
        if p.arxiv_id not in seen:
            chosen.append(p)
            seen.add(p.arxiv_id)
            if len(chosen) >= max_size:
                break

    return chosen


async def run_pipeline(
    anchor: Optional[AnchorDocument] = None,
    config: Optional[PipelineConfig] = None,
    papers: Optional[List[Paper]] = None,
    steering: Optional[SteeringConfig] = None,
) -> PipelineResult:
    """
    Run the full Signal pipeline end-to-end.

    When ``anchor`` is omitted and ``config.use_editorial_slate`` is True, runs
    the autonomous v4/v5 curation pipeline (signal scoring + Haiku batch triage
    + Sonnet Editor-in-Chief slate selection with recent-edition memory and
    optional ``steering``). Passing an explicit ``AnchorDocument`` preserves
    legacy two-pass scoring for backward compatibility.
    """
    config = config or PipelineConfig()
    result = PipelineResult()
    live_ingest = papers is None

    # ── Stage 1: Curate ──────────────────────────────────────────────
    logger.info("Stage 1: Curating papers")
    stage_start = time.time()

    if papers is None:
        papers = await ingest_papers(config.ingest)
    result.papers_ingested = len(papers)
    logger.info(f"Ingested {len(papers)} papers")

    pool = papers
    backlog = None
    if config.use_rolling_window:
        try:
            from .curate.backlog import Backlog

            backlog = Backlog(config.backlog_path)
            backlog.merge_new(papers, seen_at=datetime.now(timezone.utc))
            eligible = backlog.eligible(within_days=config.rolling_window_days)

            fresh_by_cid = {canonical_arxiv_id(p.arxiv_id): p for p in papers}
            older_backlog = [
                p for p in eligible if canonical_arxiv_id(p.arxiv_id) not in fresh_by_cid
            ]
            if live_ingest and older_backlog:
                try:
                    await enrich_papers_batch(
                        older_backlog[:60],
                        config.ingest,
                        refresh_community=True,
                    )
                    backlog.merge_new(older_backlog[:60], seen_at=datetime.now(timezone.utc))
                except Exception as e:
                    logger.warning(f"Backlog re-enrichment failed ({e}); using cached signals")

            pool = [
                fresh_by_cid.get(canonical_arxiv_id(p.arxiv_id), p) for p in eligible
            ]
            if not pool:
                pool = papers
            logger.info(f"Rolling window: {len(pool)} eligible ({len(papers)} fresh)")
        except Exception as e:
            logger.warning(f"Backlog unavailable ({e}); using fresh papers only")
            pool = papers
            backlog = None

    manifest_path = (
        Path(config.web.output_dir) / MANIFEST_FILE
        if config.web is not None
        else Path("public") / MANIFEST_FILE
    )
    recent_editions = load_recent_editions(manifest_path, limit=6)

    if config.use_editorial_slate and anchor is None:
        if not pool:
            logger.info("No candidate papers available — exiting stage 1")
            return result

        active_steering = (
            steering if steering is not None else load_steering(config.steering_path)
        )
        signal_scores = score_signals(pool)
        triage_candidates = _select_triage_pool(
            pool, signal_scores, max_size=config.triage_pool_size
        )
        triage_results = await triage_papers_batch(
            triage_candidates, steering=active_steering, config=config.scoring
        )

        scored: List[ScoredPaper] = []
        for p in triage_candidates:
            sig = signal_scores.get(p.arxiv_id, 1.0)
            tr = triage_results.get(p.arxiv_id) or {}
            nar = float(tr.get("score", 5.0))
            comp = round(0.4 * sig + 0.6 * nar, 2)
            scored.append(
                ScoredPaper(
                    paper=p,
                    relevance_score=sig,
                    narrative_potential_score=nar,
                    composite_score=comp,
                    selection_reason=tr.get("pitch") or None,
                )
            )
        scored.sort(key=lambda s: s.composite_score, reverse=True)
        result.papers_scored = len(scored)
        logger.info(f"Scored {len(scored)} papers (signal + batch triage)")

        slate = await select_editorial_slate(
            scored,
            recent_editions=recent_editions,
            steering=active_steering,
            target_features=config.target_secondary_features,
            target_quick_takes=config.target_quick_takes,
            target_backups=config.target_backups,
            llm_model=config.scoring.llm_model,
            anthropic_api_key=config.scoring.anthropic_api_key,
        )
        primary_selected = [slate.lead, *slate.features]
        backups = list(slate.backups)
        runners_up = list(slate.quick_takes)
        result.papers_selected = len(primary_selected)
        logger.info(
            f"Editorial slate: 1 lead + {len(slate.features)} features, "
            f"{len(backups)} backups, {len(runners_up)} quick takes"
        )
    else:
        scored = await score_papers_two_pass(pool, anchor, config.scoring)
        result.papers_scored = len(scored)
        logger.info(f"Scored {len(scored)} papers")

        selected = select_edition_papers(scored, config.selection)
        runners_up = get_runners_up(scored, selected)
        primary_cap = 1 + config.target_secondary_features
        if config.use_editorial_slate and len(selected) > primary_cap:
            primary_selected = selected[:primary_cap]
            backups = selected[primary_cap:]
        else:
            primary_selected = selected
            backups = []
        result.papers_selected = len(primary_selected)
        logger.info(
            f"Selected {len(primary_selected)} primary papers (+{len(backups)} backups), "
            f"{len(runners_up)} runners-up"
        )

    logger.info(f"Stage 1 complete in {time.time() - stage_start:.1f}s")

    # ── Stage 2 & 3 Helpers ──────────────────────────────────────────
    sem_pdf = asyncio.Semaphore(3)
    sem_gen = asyncio.Semaphore(4)
    sem_verify = asyncio.Semaphore(4)

    async def _generate_one(sp: ScoredPaper, tier: str):
        try:
            paper = sp.paper
            parsed_paper = None
            is_lead = tier == "lead"

            async with sem_pdf:
                if not paper.full_text and not config.skip_pdf_download:
                    pdf_path = await download_paper_pdf(
                        paper.arxiv_id, config.pdf_cache_dir
                    )
                    parsed_paper = await parse_paper_pdf(
                        pdf_path, paper.arxiv_id, config.parser
                    )
                    paper.full_text = parsed_paper.full_text

            if not paper.full_text:
                logger.warning(f"No full text for {paper.arxiv_id}, skipping")
                return None

            async with sem_gen:
                piece = await generate_piece(
                    paper,
                    config.generation,
                    parsed_paper=parsed_paper if is_lead else None,
                    tier=tier,
                )
            logger.info(f"Generated piece for {paper.arxiv_id} (tier={tier}, {piece.word_count}w)")
            return (piece, paper)
        except Exception as e:
            msg = f"Generation failed for {sp.paper.arxiv_id}: {e}"
            logger.error(msg)
            result.errors.append(msg)
            return None

    async def _verify_one(piece, paper):
        async with sem_verify:
            try:
                report = await verify_piece(piece, paper, config.verification)
                result.pieces_verified += 1

                if report.status == "needs_revision":
                    for _ in range(config.max_verification_retries):
                        piece = await attempt_auto_fix(
                            piece, report.issues, config.verification
                        )
                        report = await verify_piece(piece, paper, config.verification)
                        if report.status == "pass":
                            break

                style_cfg = tier_style_config(getattr(piece, "tier", "lead"), config.style)
                style_report = await check_style_compliance(piece, style_cfg)

                if report.status != "fail" and style_report.compliant:
                    piece.verified = True
                    piece.verification_report = {
                        "status": report.status,
                        "claims_checked": report.claims_checked,
                        "claims_verified": report.claims_verified,
                        "pass_rate": report.pass_rate,
                    }
                    result.pieces_passed += 1
                    logger.info(f"Piece {paper.arxiv_id}: PASSED")
                    return piece

                reasons = []
                if report.status == "fail":
                    reasons.append(f"verification={report.status}")
                if not style_report.compliant:
                    reasons.append(
                        f"style errors={len([i for i in style_report.issues if i.severity == 'error'])}"
                    )
                logger.warning(
                    f"Piece {paper.arxiv_id}: REJECTED ({', '.join(reasons)})"
                )
                return None
            except Exception as e:
                msg = f"Verification failed for {piece.paper_id}: {e}"
                logger.error(msg)
                result.errors.append(msg)
                return None

    # ── Stage 2: Tiered Generation ───────────────────────────────────
    logger.info("Stage 2: Generating pieces")
    stage_start = time.time()

    gen_results = await asyncio.gather(
        *[
            _generate_one(sp, tier="lead" if i == 0 else "feature")
            for i, sp in enumerate(primary_selected)
        ],
        return_exceptions=False,
    )

    pieces = []
    for r in gen_results:
        if r is not None:
            pieces.append(r)
            result.pieces_generated += 1

    logger.info(f"Stage 2 complete in {time.time() - stage_start:.1f}s")

    # ── Stage 3: Concurrent Verification + Lazy Backup Promotion ─────
    logger.info("Stage 3: Verifying pieces")
    stage_start = time.time()

    verify_results = await asyncio.gather(
        *[_verify_one(piece, paper) for piece, paper in pieces],
        return_exceptions=False,
    )
    verified_pieces = [p for p in verify_results if p is not None]

    # Lazy backup promotion: generate + verify backups only if primaries dropped.
    target_total = len(primary_selected)
    backup_queue = list(backups)
    while len(verified_pieces) < target_total and backup_queue:
        backup_sp = backup_queue.pop(0)
        tier = "lead" if not verified_pieces else "feature"
        logger.info(f"Promoting backup {backup_sp.paper.arxiv_id} (tier={tier})")
        gen = await _generate_one(backup_sp, tier=tier)
        if gen is None:
            continue
        result.pieces_generated += 1
        verified = await _verify_one(*gen)
        if verified is not None:
            verified_pieces.append(verified)

    # Save hero figure for the surviving lead piece (index 0)
    if verified_pieces:
        lead_piece = verified_pieces[0]
        hero_fig = getattr(lead_piece, "_hero_figure", None)
        if hero_fig is not None:
            figures_dir = Path("public/figures")
            save_hero_figure(hero_fig, lead_piece.paper_id, figures_dir)
            safe_id = lead_piece.paper_id.replace("/", "_")
            lead_piece.hero_figure_url = (
                f"{config.web_base_url}/figures/{safe_id}_fig{hero_fig.index}.png"
            )
            logger.info(f"Hero figure saved for lead piece: {lead_piece.hero_figure_url}")

    logger.info(f"Stage 3 complete in {time.time() - stage_start:.1f}s")

    # ── Stage 4: Publish ─────────────────────────────────────────────
    logger.info("Stage 4: Publishing edition")
    stage_start = time.time()

    if not verified_pieces:
        logger.warning("No verified pieces — skipping publishing")
        return result

    edition_week = config.week or (anchor.week if anchor else "")
    edition_issue = config.issue_number or issue_number_for_week(edition_week, config.web)
    already_published = manifest_has_week(edition_week, config.web)

    edition = await assemble_edition(
        verified_pieces,
        runners_up,
        edition_week,
        edition_issue,
        config.assembly,
        recent_editions=recent_editions,
    )
    result.edition = edition
    logger.info(
        f"Assembled edition: {len(edition.pieces)} pieces, "
        f"{len(edition.quick_takes)} quick takes, "
        f"{edition.total_words} words"
    )

    if backlog is not None:
        try:
            covered_ids = [canonical_arxiv_id(p.paper_id) for p in edition.pieces] + [
                canonical_arxiv_id(qt.paper_id) for qt in edition.quick_takes
            ]
            backlog.mark_covered(covered_ids, week=edition_week)
        except Exception as e:
            logger.warning(f"Failed to mark covered: {e}")

    # Email — skip on idempotent re-runs to avoid duplicate Buttondown sends.
    if config.email:
        if already_published:
            logger.warning(
                f"Edition {edition_week} (#{edition_issue}) already in manifest; "
                f"skipping Buttondown email to avoid duplicate."
            )
        else:
            try:
                report = await send_edition_email(edition, config.email, config.web_base_url)
                result.delivery_report = report
                logger.info(f"Email sent to Buttondown: {report.sent}, id={report.buttondown_id}")
            except Exception as e:
                msg = f"Email delivery failed: {e}"
                logger.error(msg)
                result.errors.append(msg)

    # Web archive
    if config.web:
        try:
            output = await generate_web_archive([edition], config.web)
            result.web_output = output
            logger.info(f"Web archive generated: {output}")
        except Exception as e:
            msg = f"Web generation failed: {e}"
            logger.error(msg)
            result.errors.append(msg)

    logger.info(f"Stage 4 complete in {time.time() - stage_start:.1f}s")
    logger.info(
        f"Pipeline complete: {result.papers_ingested} ingested → "
        f"{result.papers_selected} selected → "
        f"{result.pieces_generated} generated → "
        f"{result.pieces_passed} passed"
    )

    return result
