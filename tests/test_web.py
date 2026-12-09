"""
Tests for the web archive generation module.
"""

import json


from .conftest import run_async

from scipaper.publish.web import (
    WebConfig,
    generate_archive_page,
    generate_edition_page,
    generate_index_page,
    generate_json_feed,
    generate_landing_page,
    generate_rss_feed,
    generate_web_archive,
)
from scipaper.generate.edition import Edition, QuickTake
from scipaper.generate.writer import Piece


def make_piece(paper_id="2403.12345", title="Test Piece", hook="A test hook."):
    return Piece(
        paper_id=paper_id,
        title=title,
        hook=hook,
        content="## The Problem\nProblem text.\n\n## The Results\nResults text.",
        word_count=8,
        citations=[],
        generated_at="2025-01-01",
        model_used="test",
    )


def make_edition(week="2026-W10", issue_number=1, **kwargs):
    defaults = dict(
        week=week,
        issue_number=issue_number,
        pieces=[make_piece()],
        quick_takes=[
            QuickTake(
                paper_id="qt1",
                title="QT Paper",
                one_liner="Brief summary.",
                paper_url="https://arxiv.org/abs/qt1",
            )
        ],
        total_words=100,
    )
    defaults.update(kwargs)
    return Edition(**defaults)


class TestWebConfig:
    def test_default_buttondown_username(self):
        config = WebConfig()
        assert config.buttondown_username == "signalhhmacedo"

    def test_custom_buttondown_username(self):
        config = WebConfig(buttondown_username="hugo")
        assert config.buttondown_username == "hugo"

    def test_default_site_url(self):
        config = WebConfig()
        assert config.site_url == "https://signal.hugohmacedo.com"


class TestGenerateEditionPage:
    def test_valid_html(self):
        edition = make_edition()
        html = generate_edition_page(edition)
        assert "<!DOCTYPE html>" in html
        assert "</html>" in html

    def test_contains_edition_info(self):
        edition = make_edition()
        html = generate_edition_page(edition)
        assert "Signal" in html
        assert "#1" in html
        assert "2026-W10" in html

    def test_contains_pieces(self):
        edition = make_edition()
        html = generate_edition_page(edition)
        assert "Test Piece" in html

    def test_contains_quick_takes(self):
        edition = make_edition()
        html = generate_edition_page(edition)
        assert "Quick Takes" in html
        assert "QT Paper" in html

    def test_includes_rss_link(self):
        edition = make_edition()
        config = WebConfig(site_url="https://signal.test")
        html = generate_edition_page(edition, config)
        assert "rss.xml" in html

    def test_has_archive_link(self):
        config = WebConfig(site_url="https://signal.test")
        edition = make_edition()
        html = generate_edition_page(edition, config)
        assert 'signal.test/archive.html' in html

    def test_has_home_link(self):
        config = WebConfig(site_url="https://signal.test")
        edition = make_edition()
        html = generate_edition_page(edition, config)
        assert 'href="https://signal.test"' in html

    def test_edition_page_has_piece_anchors(self):
        edition = make_edition()
        html = generate_edition_page(edition)
        assert 'id="2403.12345"' in html

    def test_rendered_html_does_not_duplicate_hook(self):
        # NOTE: the hook legitimately appears multiple times on the page
        # (og:description, twitter:description, meta description, the
        # `<p class="hook">` byline, and the issue-summary fallback line),
        # so a whole-page `html.count(hook) == 1` assertion cannot hold
        # regardless of this fix. What the fix actually changes is whether
        # the hook is ALSO duplicated as the opening paragraph of the
        # rendered content — so scope the assertion to that region.
        hook = "Models fail on most realistic tasks."
        content = (
            f"{hook}\n\n"
            "## The Problem\nProblem text.\n\n"
            "## What They Did\nApproach text.\n\n"
            "## The Results\nResults text.\n\n"
            "## Why It Matters\nMatters text."
        )
        piece = make_piece(hook=hook)
        piece.content = content
        edition = make_edition(pieces=[piece])

        html = generate_edition_page(edition)

        content_region = html.split('<div class="content">', 1)[1].split('</div>', 1)[0]
        assert hook not in content_region

    def test_editor_note_rendered_as_lead(self):
        piece = Piece(
            paper_id="1", title="A Title For The Piece Here", hook="Hook one.",
            content="## The Problem\nX [§1].\n\n## Why It Matters\nY [§2].",
            word_count=50, citations=[], generated_at="t", model_used="t",
            signal_block="Hook one. It is emerging. It informs a decision.",
        )
        ed = Edition(
            week="2026-W29", issue_number=18, pieces=[piece], quick_takes=[],
            editor_note="This week, one clear throughline about agents.",
        )
        html = generate_edition_page(ed, WebConfig())
        assert "This week, one clear throughline about agents." in html

    def test_relevance_note_rendered_when_present(self):
        piece = make_piece()
        piece.relevance_note = "Why now: 120 upvotes on Hugging Face Papers."
        edition = make_edition(pieces=[piece])
        html = generate_edition_page(edition)
        assert 'class="relevance-note"' in html
        assert "Why now: 120 upvotes on Hugging Face Papers." in html

    def test_no_relevance_note_markup_when_absent(self):
        piece = make_piece()
        piece.relevance_note = None
        edition = make_edition(pieces=[piece])
        html = generate_edition_page(edition)
        assert 'class="relevance-note"' not in html

    def test_falls_back_to_bullets_without_editor_note(self):
        piece = Piece(
            paper_id="1", title="A Title For The Piece Here", hook="Hook one.",
            content="## The Problem\nX [§1].", word_count=50, citations=[],
            generated_at="t", model_used="t",
            signal_block="Hook one. It is emerging. It informs a decision.",
        )
        ed = Edition(week="2026-W29", issue_number=18, pieces=[piece], quick_takes=[])  # no note
        html = generate_edition_page(ed, WebConfig())
        assert "This week in Signal" in html

    def test_signal_box_drops_sentence_already_in_summary(self):
        piece = make_piece()
        piece.signal_block = "Capability X is emerging. It is early. It informs Y."
        html = generate_edition_page(make_edition(pieces=[piece]), WebConfig())
        box = html.split('<aside class="signal-block">', 1)[1].split("</aside>", 1)[0]
        assert "Capability X is emerging." not in box
        assert "It is early. It informs Y." in box

    def test_signal_box_kept_whole_with_editor_note(self):
        piece = make_piece()
        piece.signal_block = "Capability X is emerging. It is early."
        ed = make_edition(pieces=[piece], editor_note="A throughline.")
        html = generate_edition_page(ed, WebConfig())
        box = html.split('<aside class="signal-block">', 1)[1].split("</aside>", 1)[0]
        assert "Capability X is emerging." in box

    def test_body_markdown_rendered(self):
        piece = make_piece()
        piece.content = "## The Results\n\nRates [Abstract]:\n\n- **A** 20%\n- B `x` 64%"
        html = generate_edition_page(make_edition(pieces=[piece]), WebConfig())
        assert "<li><strong>A</strong> 20%</li>" in html
        assert "<code>x</code>" in html
        assert '<span class="cite">[Abstract]</span>' in html
        assert "**" not in html.split("<style>")[0] + html.split("</style>")[1]

    def test_no_inline_styles_in_body(self):
        html = generate_edition_page(make_edition(), WebConfig())
        content = html.split('<div class="content">', 1)[1].split("</div>", 1)[0]
        assert "style=" not in content

    def test_meta_line_short_authors_reading_time_and_abs_link(self):
        piece = make_piece(paper_id="2612.08340v1")
        piece.authors = ["A", "B", "C", "D", "E"]
        piece.paper_url = "https://arxiv.org/pdf/2612.08340v1"
        piece.word_count = 1150
        html = generate_edition_page(make_edition(pieces=[piece]), WebConfig())
        assert "A, B, C et al." in html and "D, E" not in html
        assert "5 min read" in html
        assert 'href="https://arxiv.org/abs/2612.08340v1"' in html
        assert "arxiv.org/pdf/" not in html

    def test_toc_reading_time_and_back_to_top(self):
        html = generate_edition_page(make_edition(), WebConfig())
        assert '<nav class="toc" id="toc">' in html
        assert 'class="toc-time">1 min</span>' in html
        assert 'href="#toc"' in html

    def test_hero_caption_trimmed_to_sentence(self):
        piece = make_piece()
        piece.hero_figure_url = "https://x/fig.png"
        piece.hero_figure_caption = "Left: the task prompt of a task in Cacti. Middle: excerpts of the"
        html = generate_edition_page(make_edition(pieces=[piece]), WebConfig())
        assert "<figcaption>Left: the task prompt of a task in Cacti.</figcaption>" in html


class TestGenerateIndexPage:
    def test_valid_html(self):
        editions = [make_edition()]
        html = generate_index_page(editions)
        assert "<!DOCTYPE html>" in html

    def test_lists_editions(self):
        editions = [
            make_edition(week="2026-W10", issue_number=1),
            make_edition(week="2025-W11", issue_number=2),
        ]
        html = generate_index_page(editions)
        assert "2026-W10" in html
        assert "2025-W11" in html
        assert "#1" in html
        assert "#2" in html


class TestGenerateLandingPage:
    def test_valid_html(self):
        editions = [make_edition()]
        html = generate_landing_page(editions)
        assert "<!DOCTYPE html>" in html
        assert "</html>" in html

    def test_contains_branding(self):
        html = generate_landing_page([make_edition()])
        assert "Signal" in html
        assert "AI Research for the Curious" in html

    def test_contains_subscribe_form(self):
        config = WebConfig(buttondown_username="testuser")
        html = generate_landing_page([make_edition()], config)
        assert '<form' in html
        assert 'buttondown.com/api/emails/embed-subscribe/testuser' in html
        assert 'type="email"' in html

    def test_contains_value_prop(self):
        html = generate_landing_page([make_edition()])
        assert "weekly" in html.lower()

    def test_contains_latest_edition_link(self):
        editions = [make_edition(week="2026-W10", issue_number=1)]
        config = WebConfig(site_url="https://signal.test")
        html = generate_landing_page(editions, config)
        assert "2026-W10" in html
        assert "signal.test/editions/2026-W10.html" in html

    def test_contains_archive_link(self):
        config = WebConfig(site_url="https://signal.test")
        html = generate_landing_page([make_edition()], config)
        assert "signal.test/archive.html" in html

    def test_contains_rss_link(self):
        config = WebConfig(site_url="https://signal.test")
        html = generate_landing_page([make_edition()], config)
        assert "rss.xml" in html

    def test_empty_editions(self):
        """Landing page should work with no editions yet."""
        html = generate_landing_page([])
        assert "Signal" in html
        assert '<form' in html


class TestGenerateArchivePage:
    def test_valid_html(self):
        editions = [make_edition()]
        html = generate_archive_page(editions)
        assert "<!DOCTYPE html>" in html

    def test_lists_editions(self):
        editions = [
            make_edition(week="2026-W10", issue_number=1),
            make_edition(week="2025-W11", issue_number=2),
        ]
        html = generate_archive_page(editions)
        assert "2026-W10" in html
        assert "2025-W11" in html

    def test_has_home_link(self):
        """Archive page should link back to the landing page."""
        config = WebConfig(site_url="https://signal.test")
        editions = [make_edition()]
        html = generate_archive_page(editions, config)
        assert 'href="https://signal.test"' in html or 'href="https://signal.test/"' in html


class TestGenerateRssFeed:
    def test_valid_rss(self):
        editions = [make_edition()]
        rss = generate_rss_feed(editions)
        assert '<?xml version="1.0"' in rss
        assert "<rss" in rss
        assert "<channel>" in rss

    def test_contains_items(self):
        editions = [make_edition(week="2026-W10", issue_number=1)]
        rss = generate_rss_feed(editions)
        assert "<item>" in rss
        assert "Signal #1" in rss

    def test_includes_link(self):
        config = WebConfig(site_url="https://signal.test")
        editions = [make_edition()]
        rss = generate_rss_feed(editions, config)
        assert "signal.test" in rss


class TestGenerateJsonFeed:
    def test_valid_json(self):
        editions = [make_edition()]
        feed_str = generate_json_feed(editions)
        feed = json.loads(feed_str)
        assert "version" in feed
        assert "items" in feed

    def test_contains_items(self):
        editions = [make_edition(week="2026-W10", issue_number=1)]
        feed = json.loads(generate_json_feed(editions))
        assert len(feed["items"]) == 1
        assert "Signal #1" in feed["items"][0]["title"]

    def test_jsonfeed_version(self):
        feed = json.loads(generate_json_feed([]))
        assert "jsonfeed.org" in feed["version"]


class TestGenerateWebArchive:
    def test_creates_files(self, tmp_path):
        config = WebConfig(output_dir=tmp_path / "public")
        editions = [make_edition()]

        output = run_async(generate_web_archive(editions, config))

        assert (output / "index.html").exists()
        assert (output / "archive.html").exists()
        assert (output / "editions" / "2026-W10.html").exists()
        assert (output / "rss.xml").exists()
        assert (output / "feed.json").exists()

    def test_index_is_landing_page(self, tmp_path):
        """index.html should be the landing page with subscribe form."""
        config = WebConfig(output_dir=tmp_path / "public", buttondown_username="testuser")
        editions = [make_edition()]

        output = run_async(generate_web_archive(editions, config))

        index_html = (output / "index.html").read_text()
        assert "buttondown.com/api/emails/embed-subscribe/testuser" in index_html

    def test_archive_lists_editions(self, tmp_path):
        """archive.html should list all editions."""
        config = WebConfig(output_dir=tmp_path / "public")
        editions = [make_edition(week="2026-W10", issue_number=1)]

        output = run_async(generate_web_archive(editions, config))

        archive_html = (output / "archive.html").read_text()
        assert "2026-W10" in archive_html

    def test_multiple_editions(self, tmp_path):
        config = WebConfig(output_dir=tmp_path / "public")
        editions = [
            make_edition(week="2026-W10", issue_number=1),
            make_edition(week="2025-W11", issue_number=2),
        ]

        output = run_async(generate_web_archive(editions, config))

        assert (output / "editions" / "2026-W10.html").exists()
        assert (output / "editions" / "2025-W11.html").exists()

        archive = (output / "archive.html").read_text()
        assert "2026-W10" in archive
        assert "2025-W11" in archive


class TestQuickTakeHeadlines:
    def test_headline_rendered_above_sentence_with_paper_link(self):
        qt = QuickTake(paper_id="2612.1", title="Long Paper Title", one_liner="Sentence.",
                       paper_url="https://arxiv.org/pdf/2612.1", headline="Short skim line")
        html = generate_edition_page(make_edition(quick_takes=[qt]), WebConfig())
        assert '<p class="qt-headline">Short skim line</p>' in html
        assert html.index("Short skim line") < html.index("Sentence.") < html.index("Long Paper Title</a>")
        assert 'href="https://arxiv.org/abs/2612.1"' in html

    def test_without_headline_title_is_the_lead(self):
        html = generate_edition_page(make_edition(), WebConfig())
        assert 'qt-headline' not in html.split("</style>")[1]
        assert ">QT Paper</a><p>Brief summary.</p>" in html
