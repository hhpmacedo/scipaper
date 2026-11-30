"""Tests for Editor-in-Chief slate selection and recent-edition memory."""

import json
from unittest.mock import AsyncMock, patch

from scipaper.curate.models import Paper, ScoredPaper
from scipaper.curate.slate import (
    _build_slate_pool,
    load_recent_editions,
    select_editorial_slate,
)

from .conftest import run_async


def _sp(pid: str, cat: str, comp: float, hf: int = 0) -> ScoredPaper:
    p = Paper(
        arxiv_id=pid,
        title=f"Paper {pid}",
        abstract=f"Abstract about {cat}",
        categories=[cat],
        hf_upvotes=hf,
    )
    return ScoredPaper(
        paper=p,
        relevance_score=comp,
        narrative_potential_score=comp,
        composite_score=comp,
    )


def test_load_recent_editions_reads_tail(tmp_path):
    manifest = tmp_path / "editions-manifest.json"
    entries = [{"week": f"2026-W{i:02d}", "title": f"Ed {i}"} for i in range(1, 10)]
    manifest.write_text(json.dumps(entries))

    recent = load_recent_editions(manifest, limit=4)
    assert [e["week"] for e in recent] == ["2026-W06", "2026-W07", "2026-W08", "2026-W09"]


def test_load_recent_editions_degrades_on_missing_or_corrupt(tmp_path):
    assert load_recent_editions(tmp_path / "nope.json") == []
    bad = tmp_path / "bad.json"
    bad.write_text("{bad")
    assert load_recent_editions(bad) == []


def test_build_slate_pool_guarantees_area_breadth():
    scored = [_sp(f"cl{i}", "cs.CL", 9.0 - i * 0.1) for i in range(25)]
    scored.append(_sp("ro1", "cs.RO", 4.0))
    scored.append(_sp("cr1", "cs.CR", 3.5))

    pool = _build_slate_pool(scored, max_pool=15)
    ids = {sp.paper.arxiv_id for sp in pool}
    assert len(pool) == 15
    assert "ro1" in ids
    assert "cr1" in ids


def test_select_editorial_slate_parses_llm_response_and_enforces_no_dups():
    scored = [
        _sp("2611.00001v1", "cs.AI", 9.0, hf=40),
        _sp("2611.00002v1", "cs.RO", 8.5),
        _sp("2611.00003v1", "cs.CV", 8.2),
        _sp("2611.00004v1", "cs.CR", 8.0),
        _sp("2611.00005v1", "cs.HC", 7.5),
        _sp("2611.00006v1", "eess.AS", 7.2),
        _sp("2611.00007v1", "cs.CL", 7.0),
        _sp("2611.00008v1", "cs.SE", 6.8),
        _sp("2611.00009v1", "cs.LG", 6.5),
    ]
    llm_json = json.dumps({
        "lead": "2611.00001",
        "features": ["2611.00002", "2611.00003", "2611.00001"],  # dup lead should be deduped+backfilled
        "quick_takes": ["2611.00005", "2611.00006"],
        "backups": ["2611.00004", "2611.00007"],
        "rationale": "Spanning agents, robotics, and vision.",
    })

    with patch(
        "scipaper.curate.slate._slate_with_anthropic",
        new_callable=AsyncMock,
        return_value=llm_json,
    ):
        slate = run_async(
            select_editorial_slate(
                scored,
                target_features=3,
                target_quick_takes=2,
                target_backups=2,
            )
        )

    assert slate.lead.paper.arxiv_id == "2611.00001v1"
    assert len(slate.features) == 3
    all_ids = [
        sp.paper.arxiv_id
        for sp in [slate.lead, *slate.features, *slate.quick_takes, *slate.backups]
    ]
    assert len(all_ids) == len(set(all_ids))
    assert slate.editorial_rationale == "Spanning agents, robotics, and vision."


def test_select_editorial_slate_falls_back_on_error():
    scored = [
        _sp("1", "cs.AI", 9.0),
        _sp("2", "cs.RO", 8.5),
        _sp("3", "cs.CV", 8.0),
        _sp("4", "cs.CR", 7.5),
        _sp("5", "cs.HC", 7.0),
        _sp("6", "eess.AS", 6.5),
    ]
    with patch(
        "scipaper.curate.slate._slate_with_anthropic",
        new_callable=AsyncMock,
        side_effect=RuntimeError("API error"),
    ):
        slate = run_async(
            select_editorial_slate(
                scored,
                target_features=2,
                target_quick_takes=2,
                target_backups=1,
            )
        )

    assert slate.lead is not None
    assert len(slate.features) == 2
    assert len(slate.backups) <= 1
