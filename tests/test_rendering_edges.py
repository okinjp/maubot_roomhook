"""Tests for pure rendering and payload-parsing edge cases."""

import pytest

import plugin.bot as botmod
from plugin.bot import (
    _safe_http_url,
    _single_line,
    _truncate_chars,
    format_discord_timestamp,
    format_embed_timestamp,
    markdown_to_html,
    parse_multipart_payload,
    render_components,
    render_embeds,
    split_chunks,
    transform_discord_tokens,
)
from tests.test_attachments import build_multipart


# ---- timestamps / tokens ----

def test_discord_timestamp_invalid_and_relative_units():
    assert format_discord_timestamp("not-a-number", "t") == "<t:not-a-number:t>"
    assert format_discord_timestamp("not-a-number") == "<t:not-a-number:f>"
    ts = 1798509600
    assert format_discord_timestamp(str(ts), "R", now=ts - 30) == "in 30 seconds"
    assert format_discord_timestamp(str(ts), "R", now=ts - 1) == "in 1 second"
    assert format_discord_timestamp(str(ts), "R", now=ts + 30) == "30 seconds ago"
    assert format_discord_timestamp(str(ts), "R", now=ts + 86400 * 2) == "2 days ago"
    assert format_discord_timestamp(str(ts), "R", now=ts) == "0 seconds ago"
    assert format_discord_timestamp(str(ts), "unknown") == "2026-12-29 02:00 UTC"


def test_transform_discord_tokens_empty():
    assert transform_discord_tokens("") == ""
    assert transform_discord_tokens(None) is None


def test_format_embed_timestamp_naive_and_invalid():
    assert format_embed_timestamp("2026-12-29T02:00:00") == "2026-12-29 02:00 UTC"
    assert format_embed_timestamp("not-a-date") == "not-a-date"
    assert format_embed_timestamp("   ") == ""
    assert format_embed_timestamp(None) == ""
    assert format_embed_timestamp(123) == ""


# ---- markdown lists and paragraphs ----

def test_markdown_list_transitions_close_both_list_types():
    md = "- one\n- two\n1. first\n2. second\n- back\nplain"
    out = markdown_to_html(md)
    assert "<ul>\n<li>one</li>" in out
    assert "<ol>\n<li>first</li>" in out
    assert "</ol>" in out
    assert "</ul>" in out
    assert "plain" in out

    out2 = markdown_to_html("1. only ordered")
    assert out2.startswith("<ol>") and out2.endswith("</ol>")
    assert "<li>only ordered</li>" in out2


def test_markdown_skips_empty_paragraph_parts():
    out = markdown_to_html("\n\nfirst\n\n\n\nsecond\n\n")
    assert "<p>first</p><p>second</p>" == out


def test_markdown_hr_heading_and_lists_close_open_scopes():
    out = markdown_to_html("> quote\n---\n# Head\n- item\n## Next\nplain")
    assert "<blockquote>\nquote\n</blockquote>" in out
    assert "<hr>" in out
    assert "<h1>Head</h1>" in out
    assert "</ul>" in out
    assert "<h2>Next</h2>" in out


def test_markdown_preserves_line_breaks_after_block_elements():
    out = markdown_to_html("### Title\nline one\nline two")
    assert "<h3>Title</h3>" in out
    assert "line one<br>line two" in out

    out2 = markdown_to_html("plain one\nplain two")
    assert out2 == "<p>plain one<br>plain two</p>"


def test_markdown_single_line_fenced_code_block():
    out = markdown_to_html("```\ncode\n```")
    assert "<pre><code>code" in out
    assert "</code></pre>" in out


def test_markdown_link_label_with_escaped_brackets_and_unescaping():
    from plugin.bot import _render_link

    md = "**" + _render_link("CI [success] #7", "https://e.test") + "**"
    out = markdown_to_html(md)
    assert 'href="https://e.test"' in out
    assert ">CI [success] #7</a>" in out
    assert "\\[" not in out and "\\#" not in out


def test_markdown_unescapes_text_but_not_code():
    out = markdown_to_html("**Issue \\#7** and `\\*code\\*`")
    assert "Issue #7" in out
    assert "\\#7" not in out
    assert "\\*code\\*" in out


def test_markdown_code_inline_emphasis_and_links():
    out = markdown_to_html("**b** *i* ~~s~~ `c` [x](https://e.test) https://bare.test")
    assert "<strong>b</strong>" in out
    assert "<em>i</em>" in out
    assert "<del>s</del>" in out
    assert "<code>c</code>" in out
    assert 'href="https://e.test"' in out
    assert 'href="https://bare.test"' in out
    bad = markdown_to_html("[bad](javascript:alert(1))")
    assert "href=" not in bad
    assert "bad" in bad


# ---- small text helpers ----

def test_truncate_chars_and_single_line():
    assert _truncate_chars(None, 10) == ""
    assert _truncate_chars("abcdef", 4) == "abc…"
    assert _truncate_chars("abc", 10) == "abc"
    assert _truncate_chars("abc", 0) == "abc"
    assert _single_line("  a \n\t b  ") == "a b"
    assert _single_line(None) == ""


def test_safe_http_url_validation_and_parentheses():
    assert _safe_http_url(None) == ""
    assert _safe_http_url("ftp://example.com") == ""
    assert _safe_http_url("https://example.com/a b") == ""
    assert _safe_http_url('https://example.com/"x"') == ""
    assert _safe_http_url("https://example.com/a(b)c") == "https://example.com/a%28b%29c"
    assert _safe_http_url("  HTTPS://Example.com/x  ") == "HTTPS://Example.com/x"


def test_split_chunks_handles_limit_smaller_than_codepoint():
    assert split_chunks("😀😀", limit=2) == ["😀", "😀"]


# ---- embeds edge cases ----

def test_render_embeds_skips_malformed_entries_and_fields():
    assert render_embeds(["not-a-dict"], "markdown") == ""
    assert render_embeds([{"fields": ["bad", 1]}], "markdown") == ""


def test_render_embeds_name_only_and_value_only_fields():
    emb = {
        "fields": [
            {"name": "OnlyName"},
            {"value": "OnlyValue"},
            {"name": "  ", "value": "fallback value"},
        ]
    }
    md = render_embeds([emb], "markdown")
    assert "**OnlyName**" in md
    assert "OnlyValue" in md
    assert "fallback value" in md
    plain = render_embeds([emb], "plaintext")
    assert "OnlyName" in plain
    assert "**" not in plain


def test_render_embeds_provider_and_plain_author_links():
    emb = {
        "author": {"name": "Author", "url": "https://a.test"},
        "provider": {"name": "Provider", "url": "https://p.test"},
    }
    md = render_embeds([emb], "markdown")
    assert "*[Author](https://a.test)*" in md
    assert "*[Provider](https://p.test)*" in md
    plain = render_embeds([emb], "plaintext")
    assert "Author (https://a.test)" in plain
    assert "Provider (https://p.test)" in plain
    # Provider without a name is ignored.
    assert render_embeds([{"provider": {"url": "https://p.test"}}], "markdown") == ""


def test_render_embeds_all_media_types_and_empty_embed():
    emb = {
        "video": {"url": "https://v.test/v.mp4"},
        "thumbnail": {"url": "not-a-url"},
        "image": {"url": ""},
    }
    md = render_embeds([emb], "markdown")
    assert "[Video](https://v.test/v.mp4)" in md
    assert "Thumbnail" not in md
    assert render_embeds([{}], "markdown") == ""
    assert render_embeds("nope", "markdown") == ""


# ---- components edge cases ----

def test_components_top_level_buttons_selects_and_text_display():
    components = [
        {"type": 2, "style": 5, "label": "Open", "url": "https://e.test"},
        {"type": 2, "style": 1, "label": "Disabled", "disabled": True},
        {"type": 3, "placeholder": "Pick", "options": [{"label": "A"}]},
        {"type": 10, "content": "  Text display  "},
        {"type": 10, "content": "   "},
        {"type": 3},
    ]
    md = render_components(components, "markdown")
    assert "[Open](https://e.test)" in md
    assert "[Disabled] (disabled)" in md
    assert "**Pick**" in md and "- A" in md
    assert "Text display" in md

    plain = render_components(components, "plaintext")
    assert "Open (https://e.test)" in plain
    assert "Disabled (disabled)" in plain
    assert "Pick" in plain and "- A" in plain
    assert "**" not in plain


def test_components_link_button_without_label_plaintext_and_emoji_fallback():
    link_no_label = {"type": 2, "style": 5, "url": "https://e.test/x"}
    md = render_components([link_no_label], "markdown")
    assert "[https://e.test/x](https://e.test/x)" in md
    # Link with label equal to URL in plaintext only renders once.
    same = {"type": 2, "style": 5, "label": "https://e.test/x", "url": "https://e.test/x"}
    assert render_components([same], "plaintext") == "https://e.test/x"

    emoji_btn = {"type": 2, "style": 1, "emoji": {"name": "🔥"}}
    assert render_components([emoji_btn], "markdown") == "[🔥]"
    assert render_components([{"type": 2, "emoji": {"name": ""}}], "markdown") == ""
    assert render_components([{"type": 2, "emoji": "bad"}], "markdown") == ""


def test_components_selects_placeholder_only_options_only_and_plaintext():
    placeholder_only = {"type": 3, "placeholder": "Choose", "options": []}
    assert render_components([placeholder_only], "markdown") == "**Choose**"
    assert render_components([placeholder_only], "plaintext") == "Choose"

    options_only = {"type": 3, "options": [{"label": "One"}, {"label": "Two"}]}
    assert render_components([options_only], "markdown") == "**Select**\n- One\n- Two"
    assert render_components([options_only], "plaintext") == "Select\n- One\n- Two"

    weird_options = {"type": 3, "placeholder": "X", "options": ["bad", {"label": None}, {"label": "Ok"}]}
    assert render_components([weird_options], "plaintext") == "X\n- Ok"
    assert render_components([{"type": 3, "options": [{"label": " "}]}], "markdown") == ""


def test_components_group_with_mixed_children():
    components = [{
        "type": 1,
        "components": [
            "bad",
            {"type": 2, "label": "Btn"},
            {"type": 5, "placeholder": "Dropdown", "options": [{"label": "Opt"}]},
            {"type": 10, "content": "ignored in group"},
        ],
    }]
    md = render_components(components, "markdown")
    assert "[Btn]" in md
    assert "**Dropdown**" in md and "- Opt" in md


# ---- multipart edge cases ----

def test_parse_multipart_rejects_missing_content_type():
    with pytest.raises(ValueError, match="invalid_multipart"):
        parse_multipart_payload(b"data", "")


def test_parse_multipart_handles_parser_exception(monkeypatch):
    class BrokenParser:
        def parsebytes(self, raw):
            raise ValueError("parser boom")

    monkeypatch.setattr(botmod, "BytesParser", lambda policy: BrokenParser())
    with pytest.raises(ValueError, match="invalid_multipart"):
        parse_multipart_payload(b"data", "multipart/form-data; boundary=x")


def test_parse_multipart_invalid_payload_json_fallback():
    body, ctype = build_multipart(
        fields=[("payload_json", "{not json")],
    )
    data = parse_multipart_payload(body, ctype)
    assert data["message"] == "{not json"
    assert data["_raw"] == "{not json"
    assert data["_parse_error"] == "invalid_payload_json"


def test_parse_multipart_non_dict_payload_json():
    body, ctype = build_multipart(
        fields=[("payload_json", '["a", "b"]')],
    )
    data = parse_multipart_payload(body, ctype)
    assert data["_json"] == ["a", "b"]
    assert data["message"] == '["a", "b"]'
    assert data["_raw"] == '["a", "b"]'


def test_parse_multipart_form_fields_merge_without_overwriting_json():
    body, ctype = build_multipart(
        fields=[
            ("payload_json", '{"content": "from json"}'),
            ("content", "from form"),
            ("username", "CI"),
        ],
    )
    data = parse_multipart_payload(body, ctype)
    assert data == {"content": "from json", "username": "CI"}
