"""Tests for piece-body markdown rendering used by the web edition."""

from scipaper.publish.markdown import find_markdown_leaks, markdown_to_html


def test_paragraphs_and_headings():
    html = markdown_to_html("## The Problem\n\nFirst.\n\n**What They Did**\n\nSecond.")
    assert html == "<h3>The Problem</h3><p>First.</p><h3>What They Did</h3><p>Second.</p>"


def test_unordered_list_after_intro_paragraph():
    html = markdown_to_html("Every agent [Abstract]:\n\n- one\n- two\n- three")
    assert "<ul><li>one</li><li>two</li><li>three</li></ul>" in html


def test_intro_line_and_list_in_same_block():
    html = markdown_to_html("Sources:\n- public advisories\n- injected bugs")
    assert html == "<p>Sources:</p><ul><li>public advisories</li><li>injected bugs</li></ul>"


def test_ordered_list():
    assert "<ol><li>a</li><li>b</li></ol>" in markdown_to_html("1. a\n2. b")


def test_bold_and_code_inline():
    html = markdown_to_html("- **Forced choice.** A path like `../../etc/hosts` works.")
    assert "<strong>Forced choice.</strong>" in html
    assert "<code>../../etc/hosts</code>" in html


def test_html_is_escaped_including_inside_code():
    html = markdown_to_html("a <b> & `<script>`")
    assert "&lt;b&gt;" in html and "&amp;" in html
    assert "<code>&lt;script&gt;</code>" in html


def test_citations_are_wrapped_and_merged():
    html = markdown_to_html("Claim [§1][Table 1]. Other [Abstract, §1]. Old [section 3.2].")
    assert '<span class="cite">[§1, Table 1]</span>' in html
    assert '<span class="cite">[Abstract, §1]</span>' in html
    assert '<span class="cite">[§3.2]</span>' in html


def test_non_citation_brackets_untouched():
    assert '<span class="cite">' not in markdown_to_html("An array [1, 2, 3] here.")


def test_no_leaks_after_rendering():
    src = "## H\n\nIntro:\n\n- **a** item\n- `b`\n\nText **bold**."
    assert find_markdown_leaks(markdown_to_html(src)) == []


def test_leak_detector_flags_raw_markdown():
    leaks = find_markdown_leaks("<p>- raw **x**</p>")
    assert leaks
