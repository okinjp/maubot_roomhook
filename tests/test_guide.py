"""Tests for the shared help guide and public web guide endpoints."""

import asyncio

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from plugin.bot import markdown_to_html
from plugin.guide import GUIDE_TITLE, SETTING_VALUES, render_guide_markdown, render_help_markdown
from tests.helpers import make_plugin


def run(coro):
    return asyncio.run(coro)


def test_help_markdown_has_nested_setting_values_and_web_link():
    md = render_help_markdown("https://hooks.example/", "@bot:hs")
    assert "Per-room webhooks — クイックガイド" in md
    assert "- `!webhook set <name> <key> <value>` — フック設定変更" in md
    assert "  - `fmt`: `markdown` | `html` | `plaintext`" in md
    assert "  - `type`: `m.text` | `m.notice`" in md
    assert "  - `raw`: `on` | `off` (`true`/`false`/`1`/`0` も可)" in md
    assert "  - `parser`: `auto` | `generic` | `discord` | `slack` | `github` | `jira` | `openwebui`" in md
    assert "https://hooks.example/send" in md
    assert "https://hooks.example/<token>" in md
    assert "https://hooks.example/" in md
    assert "https://hooks.example/guide.md" in md
    assert "- ボット: `@bot:hs`" in md

    html = markdown_to_html(md)
    assert "<li><code>fmt</code>" in html
    assert "<li><code>parser</code>" in html
    assert html.count("<ul>") >= 2


def test_guide_markdown_contains_sections_endpoints_and_examples():
    md = render_guide_markdown("https://hooks.example/", "@bot:hs")
    for heading in (
        f"# {GUIDE_TITLE}",
        "## クイックスタート",
        "## エンドポイント",
        "## アプリ別設定",
        "### Discord",
        "### Slack",
        "### GitHub",
        "### Jira Cloud",
        "### Open WebUI",
        "### 汎用",
        "## コマンド一覧",
        "## parser の種類",
        "## 参考",
        "### リクエスト例",
        "### ヘルスチェック",
        "## セキュリティと注意",
    ):
        assert heading in md
    assert "https://hooks.example/send" in md
    assert "https://hooks.example/<token>" in md
    assert "`fmt`: `markdown` | `html` | `plaintext`" in md
    assert "  - `parser`: `auto` | `generic` | `discord` | `slack` | `github` | `jira` | `openwebui`" in md
    assert "## 対象ボット" not in md
    assert "GitHub標準WebhookはAuthorizationヘッダーを設定できない" in md
    assert '"content": "Deploy finished"' in md
    app_section = md.split("## アプリ別設定", 1)[1].split("## コマンド一覧", 1)[0]
    assert "POST https://hooks.example/<token>" not in app_section
    for values in SETTING_VALUES.values():
        for value in values:
            assert value in md


def test_web_guide_routes_html_and_markdown():
    p = make_plugin()
    p.webapp_url = "https://hooks.example/"
    p.client.mxid = "@bot:hs"
    p.config["operator_url"] = "https://www.okin-jp.net/about"

    async def main():
        app = web.Application()
        for key in dir(type(p)):
            handler = getattr(type(p), key)
            for method, path, kwargs in getattr(handler, "__mb_web_handler__", []):
                app.router.add_route(method, path, getattr(p, key), **kwargs)
        async with TestClient(TestServer(app)) as client:
            root = await client.get("/")
            guide = await client.get("/guide")
            guide_md = await client.get("/guide.md")
            root_text = await root.text()
            guide_text = await guide.text()
            md_text = await guide_md.text()
            return (
                root.status,
                root.content_type,
                root_text,
                guide.status,
                guide_text,
                guide_md.status,
                guide_md.content_type,
                md_text,
            )

    root_status, root_ct, root_text, guide_status, guide_text, md_status, md_ct, md_text = run(main())
    assert root_status == 200
    assert root_ct == "text/html"
    assert guide_status == 200
    assert guide_text == root_text
    assert "<!doctype html>" in root_text
    assert '<meta name="viewport"' in root_text
    assert "<h1>Matrix Webhook 使い方</h1>" in root_text
    assert "<title>Matrix Webhook 使い方</title>" in root_text
    assert 'href="https://hooks.example/send"' not in root_text  # code, not auto-linked URL
    assert "https://hooks.example/send" in root_text
    assert "<pre><code" in root_text
    assert "<li><code>fmt</code>" in root_text
    assert "AbC123" not in root_text

    assert md_status == 200
    assert md_ct.startswith("text/markdown")
    assert md_text == render_guide_markdown(
        "https://hooks.example/", "@bot:hs", "https://www.okin-jp.net/about"
    )
    assert md_text.rstrip().endswith(
        "運用者: [https://www.okin-jp.net/about](https://www.okin-jp.net/about)"
    )
    assert 'href="https://www.okin-jp.net/about"' in root_text


def test_guide_bot_id_uses_logged_in_client_mxid():
    p = make_plugin()
    p.client.mxid = "@client:hs"
    assert p._guide_bot_id() == "@client:hs"
    p.client.mxid = ""
    assert p._guide_bot_id() == ""
    assert "ボット（``）" not in render_guide_markdown("https://hooks.example/", "")
    assert "ボットを対象ルームに招待" in render_guide_markdown("https://hooks.example/", "")
    assert "ボット（`@client:hs`）" in render_guide_markdown("https://hooks.example/", "@client:hs")


def test_guide_operator_url_hidden_when_empty_or_invalid():
    md = render_guide_markdown("https://hooks.example/", "@bot:hs", "")
    assert "運用者" not in md
    assert not md.rstrip().endswith("---")
    for bad in ("javascript:alert(1)", "ftp://example.com/a", "https://example.com/a b"):
        assert "運用者" not in render_guide_markdown("https://hooks.example/", "@bot:hs", bad)
    valid = render_guide_markdown("https://hooks.example/", "@bot:hs", " https://www.okin-jp.net/about ")
    assert valid.rstrip().endswith(
        "運用者: [https://www.okin-jp.net/about](https://www.okin-jp.net/about)"
    )
    assert "## セキュリティと注意" in valid
    assert valid.index("## セキュリティと注意") < valid.index("運用者:")
