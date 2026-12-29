"""Tests for static rendering of Discord components."""

import asyncio

from plugin.bot import render_components
from tests.helpers import FakeClient, make_plugin, make_row


def deliver(p, data, **row_kw):
    return asyncio.run(p._render_and_send(make_row(**row_kw), data))


def test_link_buttons_and_disabled_buttons_markdown():
    components = [{
        "type": 1,
        "components": [
            {"type": 2, "style": 5, "label": "Open", "url": "https://example.com/open"},
            {"type": 2, "style": 1, "label": "Confirm"},
            {"type": 2, "style": 4, "label": "Delete", "disabled": True},
        ],
    }]
    md = render_components(components, "markdown")
    assert "[Open](https://example.com/open)" in md
    assert "[Confirm]" in md
    assert "[Delete] (disabled)" in md


def test_link_button_without_label_uses_url():
    md = render_components(
        [{"type": 1, "components": [
            {"type": 2, "style": 5, "url": "https://example.com/x"}
        ]}],
        "markdown",
    )
    assert "[https://example.com/x](https://example.com/x)" in md


def test_select_menu_options_are_rendered():
    components = [{
        "type": 1,
        "components": [{
            "type": 3,
            "placeholder": "Pick one",
            "options": [
                {"label": "Alpha", "value": "a"},
                {"label": "Beta", "value": "b"},
            ],
        }],
    }]
    md = render_components(components, "markdown")
    assert "Pick one" in md
    assert "Alpha" in md and "Beta" in md


def test_components_plaintext_and_html():
    components = [{
        "type": 1,
        "components": [
            {"type": 2, "style": 5, "label": "Docs", "url": "https://example.com/docs"},
            {"type": 2, "style": 2, "label": "Later", "disabled": True},
        ],
    }]
    plain = render_components(components, "plaintext")
    assert "Docs (https://example.com/docs)" in plain
    assert "###" not in plain and "**" not in plain
    html = render_components(components, "html")
    assert 'href="https://example.com/docs"' in html
    assert "Later" in html


def test_components_escape_html_and_reject_javascript_urls():
    components = [{
        "type": 1,
        "components": [
            {"type": 2, "style": 5, "label": "<script>x</script>", "url": "javascript:alert(1)"},
            {"type": 3, "placeholder": "<b>choose</b>", "options": [{"label": "<i>X</i>"}]},
        ],
    }]
    html = render_components(components, "html")
    assert "<script>" not in html
    assert "&lt;script&gt;" in html
    assert "javascript:" not in html
    assert "href=" not in html
    assert "<b>choose</b>" not in html


def test_components_only_payload_is_not_raw_json_and_combines_with_content():
    client = FakeClient()
    p = make_plugin(client=client)
    data = {
        "content": "Status",
        "embeds": [{"title": "Summary"}],
        "components": [{"type": 1, "components": [
            {"type": 2, "style": 5, "label": "Details", "url": "https://example.com/d"}
        ]}],
    }
    ok, err = deliver(p, data)[:2]
    assert ok and err is None
    content = client.sent[0][1]
    assert "Status" in content.body
    assert "Summary" in content.formatted_body
    assert 'href="https://example.com/d"' in content.formatted_body
    assert "Data received" not in content.formatted_body


def test_malformed_components_are_ignored():
    assert render_components(None) == ""
    assert render_components("nope") == ""
    assert render_components([None, 1, {"type": 1, "components": "bad"}]) == ""
    assert render_components([{"type": 1, "components": [None, {"type": 999}]}]) == ""
