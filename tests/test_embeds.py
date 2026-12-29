"""Tests for Discord embed rendering."""

import asyncio

from plugin.bot import markdown_to_html, render_embeds, strip_embed_markers
from tests.helpers import FakeClient, make_plugin, make_row


def deliver(p, data, **row_kw):
    return asyncio.run(p._render_and_send(make_row(**row_kw), data))


def sent_contents(client):
    return [content for _, content in client.sent]


def test_render_embeds_markdown_fields_and_links():
    embeds = [{
        "author": {"name": "Deployer", "url": "https://example.com/bot"},
        "title": "Deploy finished",
        "url": "https://example.com/deploy/1",
        "description": "Version **1.2.3** is live",
        "fields": [
            {"name": "Environment", "value": "production", "inline": True},
            {"name": "Duration", "value": "42s"},
        ],
        "footer": {"text": "ci.example.com"},
        "timestamp": "2026-12-29T02:00:00Z",
        "color": 3066993,
        "image": {"url": "https://example.com/status.png"},
        "thumbnail": {"url": "https://example.com/thumb.png"},
    }]
    md = render_embeds(embeds, "markdown")
    assert "<!-- mx-embed-card -->" in md
    clean = strip_embed_markers(md)
    assert "■ **[Deploy finished](https://example.com/deploy/1)**" in clean
    assert "[Deployer](https://example.com/bot)" in md
    assert "Version **1.2.3** is live" in md
    assert "**Environment**: production" in md
    assert "**Duration**\n42s" in md
    assert "[Image](https://example.com/status.png)" in md
    assert "[Thumbnail](https://example.com/thumb.png)" in md
    assert "ci.example.com" in md
    assert "2026-12-29 02:00 UTC" in md

    html = markdown_to_html(md)
    assert "<blockquote>" in html
    assert '<span data-mx-color="#2ECC71">■</span>' in html
    assert '<span data-mx-color="#2ECC71">Deploy</span> finished' in html
    assert 'href="https://example.com/deploy/1"' in html


def test_render_embeds_plaintext_has_no_markdown_markers():
    embeds = [{
        "title": "Alert",
        "url": "https://example.com/a",
        "fields": [{"name": "Host", "value": "osmanthus", "inline": True}],
        "image": {"url": "https://example.com/i.png"},
    }]
    out = render_embeds(embeds, "plaintext")
    assert "Alert (https://example.com/a)" in out
    assert "Host: osmanthus" in out
    assert "Image: https://example.com/i.png" in out
    assert "###" not in out
    assert "**" not in out


def test_render_embeds_html_escapes_untrusted_text():
    embeds = [{
        "title": "<script>alert(1)</script>",
        "description": "<img src=x onerror=alert(1)>",
        "fields": [{"name": "<b>x</b>", "value": "<i>y</i>"}],
        "image": {"url": "javascript:alert(1)"},
    }]
    out = render_embeds(embeds, "html")
    assert "<script>" not in out
    assert "&lt;script&gt;" in out
    assert "javascript:" not in out
    assert "href=" not in out


def test_embeds_only_payload_is_not_dumped_as_raw_json():
    client = FakeClient()
    p = make_plugin(client=client)
    ok, err = deliver(p, {"embeds": [{"title": "Hello", "description": "World"}]})[:2]
    assert ok and err is None
    assert len(client.sent) == 1
    content = client.sent[0][1]
    assert "Hello" in content.body
    assert "World" in content.formatted_body
    assert "Data received" not in content.body
    assert "Data received" not in content.formatted_body


def test_content_and_embeds_are_both_rendered():
    client = FakeClient()
    p = make_plugin(client=client)
    data = {
        "content": "Build started",
        "embeds": [{"title": "Details", "description": "All green"}],
    }
    ok, err = deliver(p, data)[:2]
    assert ok and err is None
    assert len(client.sent) == 1
    content = client.sent[0][1]
    assert "Build started" in content.body
    assert "Details" in content.formatted_body
    assert "All green" in content.formatted_body


def test_empty_content_does_not_drop_embeds():
    client = FakeClient()
    p = make_plugin(client=client)
    ok, err = deliver(p, {"content": "", "embeds": [{"title": "Only embed"}]})[:2]
    assert ok and err is None
    assert len(client.sent) == 1
    content = client.sent[0][1]
    assert "Only embed" in content.formatted_body
    assert "Data received" not in content.formatted_body


def test_multiple_embeds_are_separated_by_hr():
    client = FakeClient()
    p = make_plugin(client=client)
    data = {"embeds": [{"title": "One"}, {"title": "Two"}]}
    ok, err = deliver(p, data)[:2]
    assert ok and err is None
    html = client.sent[0][1].formatted_body
    assert html.count("<blockquote>") == 2
    assert "<strong>One</strong>" in html
    assert "<strong>Two</strong>" in html
    assert "<hr>" in html


def test_embeds_in_plaintext_format():
    client = FakeClient()
    p = make_plugin(client=client)
    ok, err = deliver(
        p,
        {"embeds": [{"title": "Plain", "url": "https://example.com/p"}]},
        fmt="plaintext",
    )[:2]
    assert ok and err is None
    content = client.sent[0][1]
    assert "Plain (https://example.com/p)" in content.body
    assert "###" not in content.formatted_body
    assert "&lt;p" not in content.formatted_body


def test_embeds_in_html_format_escape_untrusted_html():
    client = FakeClient()
    p = make_plugin(client=client, allow_html=True)
    ok, err = deliver(
        p,
        {"embeds": [{"title": "<b>Title</b>", "description": "<script>x</script>"}]},
        fmt="html",
    )[:2]
    assert ok and err is None
    content = client.sent[0][1]
    assert "<script>" not in content.formatted_body
    assert "&lt;script&gt;" in content.formatted_body
    assert "&lt;b&gt;Title&lt;/b&gt;" in content.formatted_body


def test_zabbix_embed_payload_with_crlf_and_http_link():
    client = FakeClient()
    p = make_plugin(client=client)
    data = {
        "embeds": [{
            "color": 16762969,
            "url": "http://zabbix.lan/tr_events.php?triggerid=33319&eventid=602620",
            "title": "Problem: メモリ使用率80%",
            "description": (
                "Problem started at 16:48:48 on 2026.12.28\r\n"
                "Problem name: メモリ使用率80%\r\n"
                "Host: yojo-art-dev\r\n"
                "Severity: Warning\r\n"
                "Operational data: 69.45 %\r\n"
                "Original problem ID: 602620\r\n"
            ),
        }]
    }
    ok, err = deliver(p, data)[:2]
    assert ok and err is None
    assert len(client.sent) == 1
    content = client.sent[0][1]
    assert "Data received" not in content.body
    assert "Data received" not in content.formatted_body
    assert "■ **[Problem: メモリ使用率80%]" in content.body
    assert "<!--" not in content.body
    html = content.formatted_body
    assert html.startswith("<p><strong data-mx-profile-fallback>hook: </strong></p><blockquote>")
    assert html.endswith("</blockquote>")
    assert "triggerid=33319&amp;eventid=602620" in html
    assert '<span data-mx-color="#FFC859">■</span>' in html
    assert '<strong><a href="http://zabbix.lan/tr_events.php?triggerid=33319&amp;eventid=602620" rel="noreferrer noopener"><span data-mx-color="#FFC859">Problem:</span> メモリ使用率80%</a></strong>' in html
    assert "Problem started at 16:48:48 on 2026.12.28<br>" in html
    assert "Problem name: メモリ使用率80%<br>" in html
    assert "Host: yojo-art-dev<br>" in html
    assert "Severity: Warning<br>" in html
    assert "Operational data: 69.45 %<br>" in html
    assert "Original problem ID: 602620" in html
    assert "▌" not in html
    assert "16762969" not in html


def test_embed_color_is_validated_and_rendered_in_html():
    html = render_embeds([{
        "title": "Alert now",
        "color": 0x2ECC71,
        "description": "line one\nline two",
    }], "html")
    assert '<span data-mx-color="#2ECC71">■</span>' in html
    assert '<span data-mx-color="#2ECC71">Alert</span> now' in html
    assert "line one<br>line two" in html
    assert html.startswith("<blockquote>") and html.endswith("</blockquote>")

    for invalid in (None, True, -1, 0x1000000, "red", "", "#GGGGGG", []):
        html = render_embeds([{"title": "No bar", "color": invalid}], "html")
        assert "data-mx-color" not in html, invalid
        assert "■" not in html

    html_hex = render_embeds([{"title": "Hex value", "color": "#2ecc71"}], "html")
    assert '<span data-mx-color="#2ECC71">■</span>' in html_hex
    assert '<span data-mx-color="#2ECC71">Hex</span> value' in html_hex

    plain = render_embeds([{"title": "Plain", "color": 0xFFC859}], "plaintext")
    assert "<!--" not in plain
    assert "data-mx-color" not in plain
    assert "■" not in plain

    assert strip_embed_markers(None) == ""
    assert strip_embed_markers("") == ""


def test_embed_title_without_space_colors_entire_first_word():
    html = render_embeds([{"title": "OnlyWord", "color": 0x112233}], "html")
    assert '<span data-mx-color="#112233">OnlyWord</span>' in html
    assert '■</span>' in html


def test_inline_field_with_multiline_list_is_not_grouped_inline():
    emb = {
        "title": "T",
        "fields": [
            {"name": "A", "value": "1", "inline": True},
            {"name": "List", "value": "- one\n- two", "inline": True},
            {"name": "B", "value": "2", "inline": True},
        ],
    }
    md = render_embeds([emb], "markdown")
    assert "**A**: 1" in md
    assert "**B**: 2" in md
    assert "**List**\n- one\n- two" in md
    html = markdown_to_html(md)
    assert "<li>one</li>" in html and "<li>two</li>" in html
