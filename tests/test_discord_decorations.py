"""Tests for Discord Components V2, polls, emoji images and markdown polish."""

import asyncio

from plugin.bot import markdown_to_html, render_embeds
from plugin.discord_adapter import adapt_discord
from plugin.payloads import (
    ActionsPart,
    CardPart,
    ContainerPart,
    DividerPart,
    ImagePart,
    PollPart,
    TextPart,
    resolve_parser,
)
from tests.helpers import FakeClient, make_plugin, make_row

ROOM = "!room:hs"


def run(coro):
    return asyncio.run(coro)


def deliver(payload, *, parser="auto", headers=None, p=None, **row_kw):
    p = p or make_plugin(client=FakeClient())
    if not hasattr(p, "_avatar_cache"):
        p._avatar_cache = {}
        p._avatar_locks = {}
    if not hasattr(p, "_media_cache"):
        p._media_cache = {}
        p._media_locks = {}
    if not hasattr(p, "_tpl_cache"):
        p._tpl_cache = {}
    if not hasattr(p, "_create_cache"):
        p._create_cache = {}
    if not hasattr(p, "_rate"):
        p._rate = {}
    if not hasattr(p, "_media_content_cache"):
        p._media_content_cache = {}
    try:
        from jinja2.sandbox import SandboxedEnvironment
        if not hasattr(p, "jinja"):
            p.jinja = SandboxedEnvironment(autoescape=True)
    except Exception:
        pass
    if not hasattr(p, "config") or "message_format" not in p.config:
        p.config = dict(getattr(p, "config", {}))
        p.config.setdefault("message_format", "markdown")
        p.config.setdefault("message_type", "m.notice")
        p.config.setdefault("allow_html_format", False)
        p.config.setdefault("max_chunks_per_message", 10)
    p.log = getattr(p, "log", make_plugin().log)

    async def profile(row, data):
        return ("hook", "hook", "")

    p._resolve_profile_for_message = profile
    ok, err, info = run(
        p._render_and_send(make_row(parser=parser, **row_kw), payload, headers=headers or {})
    )
    return ok, err, p, info


# ---- markdown improvements ----

def test_markdown_fenced_code_language_and_protection():
    md = "```python\n**not bold** https://example.com <@123>\n```"
    out = markdown_to_html(md)
    assert '<pre><code class="language-python">' in out
    assert "**not bold**" in out
    assert "<strong>" not in out
    assert "<a " not in out
    assert "<@123>" not in out  # Discord tokens are not transformed inside code

    bad_lang = markdown_to_html("```foo bar\ncode\n```")
    assert '<pre><code>code' in bad_lang
    assert "language-" not in bad_lang


def test_markdown_nested_lists():
    md = "- parent\n  - child\n    1. grandchild\n- sibling\n"
    out = markdown_to_html(md)
    assert out.count("<ul>") == 2
    assert out.count("<ol>") == 1
    assert "<li>parent\n<ul>" in out
    assert "<li>child\n<ol>" in out
    assert "<li>grandchild</li>" in out
    assert "<li>sibling</li>" in out
    # Flat mixed list transitions still render separate lists.
    out2 = markdown_to_html("- one\n1. first\n- back")
    assert "<ul>\n<li>one</li>\n</ul>" in out2
    assert "<ol>\n<li>first</li>\n</ol>" in out2
    assert "<ul>\n<li>back</li>\n</ul>" in out2


# ---- embed inline fields / icons ----

def test_embed_consecutive_inline_fields_are_grouped():
    emb = {
        "title": "Status",
        "fields": [
            {"name": "Host", "value": "a", "inline": True},
            {"name": "Env", "value": "prod", "inline": True},
            {"name": "Details", "value": "long", "inline": False},
            {"name": "Owner", "value": "ops", "inline": True},
        ],
    }
    md = render_embeds([emb], "markdown")
    assert "**Host**: a • **Env**: prod" in md
    assert "**Details**\nlong" in md
    assert "**Owner**: ops" in md


def test_embed_author_and_footer_icons_use_media_pipeline():
    from tests.test_media import MediaDB, MediaHTTP, make_media_plugin

    client = FakeClient()
    p = make_media_plugin(http=MediaHTTP(), db=MediaDB(), client=client)
    payload = {"embeds": [{
        "title": "Icon card",
        "author": {"name": "Alice", "icon_url": "https://example.com/a.png"},
        "footer": {"text": "Footer", "icon_url": "https://example.com/f.png"},
    }]}
    ok, err, p, info = deliver(payload, p=p)
    assert ok and err is None
    html = client.sent[0][1].formatted_body
    assert '<img src="mxc://hs/upload1" alt="Author" width="24" height="24">' in html
    assert '<img src="mxc://hs/upload1" alt="Footer" width="24" height="24">' in html
    assert len(client.uploads) == 1  # identical bytes content-deduped


# ---- components v2 / poll ----

def components_v2_payload():
    return {
        "flags": 1 << 15,
        "components": [
            {"type": 10, "content": "# Heading"},
            {
                "type": 17,
                "accent_color": 703487,
                "components": [
                    {
                        "type": 9,
                        "components": [{"type": 10, "content": "Section text"}],
                        "accessory": {
                            "type": 11,
                            "media": {"url": "https://example.com/thumb.png"},
                            "description": "Thumb",
                            "spoiler": True,
                        },
                    },
                    {
                        "type": 1,
                        "components": [
                            {"type": 2, "style": 5, "label": "Open", "url": "https://example.com"},
                            {"type": 2, "style": 1, "label": "Noop", "disabled": True},
                        ],
                    },
                    {
                        "type": 12,
                        "items": [
                            {"media": {"url": "https://example.com/m1.png"}, "description": "M1"},
                            {"media": {"url": "https://example.com/m2.png"}, "spoiler": True},
                        ],
                    },
                    {"type": 14, "divider": True},
                    {"type": 14, "divider": False},
                    {"type": 13, "file": {"url": "attachment://doc.pdf"}},
                    {"type": 25, "options": [{"label": "More A"}, {"label": "More B"}]},
                ],
            },
        ],
    }


def test_components_v2_adapter_tree_and_poll_detection():
    payload = components_v2_payload()
    assert resolve_parser("auto", {}, payload) == "discord"
    msg = adapt_discord(payload)
    assert msg.source == "discord"
    assert [type(part) for part in msg.parts] == [TextPart, ContainerPart]
    container = msg.parts[1]
    assert container.color == 703487
    assert container.spoiler is False
    types = [type(part) for part in container.parts]
    assert types == [
        TextPart, ImagePart, ActionsPart, ImagePart, ImagePart,
        DividerPart, TextPart, ActionsPart,
    ]
    assert container.parts[0].text == "Section text"
    thumb = container.parts[1]
    assert thumb.small and thumb.spoiler and thumb.alt == "Thumb"
    assert [a.url for a in container.parts[2].actions] == ["https://example.com", ""]
    assert container.parts[2].actions[1].disabled is True
    assert container.parts[3].alt == "M1"
    assert container.parts[4].spoiler is True
    assert container.parts[6].text == "📎 doc.pdf"
    assert container.parts[7].actions[0].kind == "select"
    assert container.parts[7].actions[0].options == ["More A", "More B"]


def test_components_v2_delivery_renders_in_order_and_color():
    payload = components_v2_payload()
    ok, err, p, info = deliver(payload)
    assert ok and err is None
    assert info["source"] == "discord"
    html = p.client.sent[0][1].formatted_body
    assert "<h1>Heading</h1>" in html
    assert "<blockquote>" in html
    assert '<span data-mx-color="#0ABBFF">■</span>' in html
    assert "Section text" in html
    assert "https://example.com/thumb.png" in html
    assert ">Open</a>" in html and "[Noop] (disabled)" in html
    assert "https://example.com/m1.png" in html
    assert "https://example.com/m2.png" in html
    assert "<hr>" in html
    assert "📎 doc.pdf" in html
    assert "<strong>Menu</strong></p><ul>\n<li>More A</li>\n<li>More B</li>\n</ul>" in html
    assert "<li>More A</li>" in html


def test_poll_static_card_and_detection():
    payload = {
        "content": "Vote please",
        "poll": {
            "question": {"text": "Which release?"},
            "answers": [
                {"poll_media": {"text": "Option A", "emoji": {"name": "👍"}}},
                {"poll_media": {"text": "Option B"}},
            ],
            "duration": 24,
            "allow_multiselect": True,
        },
    }
    assert resolve_parser("auto", {}, payload) == "discord"
    msg = adapt_discord(payload)
    assert isinstance(msg.parts[0], TextPart)
    poll = msg.parts[1]
    assert isinstance(poll, PollPart)
    assert poll.question == "Which release?"
    assert poll.answers == ["👍 Option A", "Option B"]
    assert poll.duration == 24 and poll.multiselect is True

    ok, err, p, _ = deliver(payload)
    assert ok and err is None
    body = p.client.sent[0][1].body
    html = p.client.sent[0][1].formatted_body
    assert "Vote please" in body
    assert "Poll: Which release?" in body
    assert "- 👍 Option A" in body and "- Option B" in body
    assert "Duration: 24h • Multiple choice: yes" in body
    assert ">Poll:</span> Which release?" in html
    assert "<blockquote>" in html


def test_components_explicit_discord_parser_covers_misc_components():
    payload = {
        "content": "Hello",
        "components": [
            {"type": 9, "components": [{"type": 10, "content": "Sect"}],
             "accessory": {"type": 2, "style": 5, "label": "Btn", "url": "https://e.test"}},
            {"type": 14, "divider": False},
            {"type": 13, "file": {"url": "https://e.test/file"}},
            {"type": 13, "file": {"url": "attachment://a.txt"}, "name": "Nice name"},
            {"type": 999, "components": [{"type": 10, "content": "Nested unknown"}]},
        ],
    }
    ok, err, p, info = deliver(payload, parser="discord")
    assert ok and err is None
    assert info["source"] == "discord"
    html = p.client.sent[0][1].formatted_body
    assert "Hello" in html
    assert "Sect" in html and ">Btn</a>" in html
    assert "Nested unknown" in html
    assert '<a href="https://e.test/file"' in html
    assert "📎 Nice name" in html


# ---- custom emoji images ----

def test_custom_emoji_tokens_become_inline_images_with_content_dedupe():
    from tests.test_media import MediaDB, MediaHTTP, make_media_plugin

    client = FakeClient()
    p = make_media_plugin(http=MediaHTTP(), db=MediaDB(), client=client)
    payload = {"content": "Hi <:party:123456789> and <a:dance:987654321>"}
    ok, err, p, _ = deliver(payload, p=p)
    assert ok and err is None
    html = p.client.sent[0][1].formatted_body
    assert '<img src="mxc://hs/upload1" alt="party" width="24" height="24">' in html
    assert '<img src="mxc://hs/upload1" alt="dance" width="24" height="24">' in html
    assert "Hi" in html and " and " in html
    # Two distinct CDN URLs were fetched, but identical bytes uploaded once.
    assert len(p.http.calls) == 2
    assert len(client.uploads) == 1
    assert any("cdn.discordapp.com/emojis/123456789.png" in c[0] for c in p.http.calls)
    assert any("cdn.discordapp.com/emojis/987654321.gif" in c[0] for c in p.http.calls)


def test_custom_emoji_falls_back_to_name_when_fetch_fails_or_disabled():
    p = make_plugin()
    payload = {"content": "Hi <:party:123456789>"}
    ok, err, p, _ = deliver(payload, p=p)  # http is None -> fallback
    assert ok and err is None
    html = p.client.sent[0][1].formatted_body
    assert ":party:" in html
    assert "<img " not in html


def test_custom_emoji_in_embed_description_and_fields():
    from tests.test_media import MediaDB, MediaHTTP, make_media_plugin

    client = FakeClient()
    p = make_media_plugin(http=MediaHTTP(), db=MediaDB(), client=client)
    payload = {
        "embeds": [{
            "title": "Emoji card",
            "description": "Desc <:wave:111111111>",
            "fields": [{"name": "Field", "value": "Value <:smile:222222222>"}],
        }]
    }
    ok, err, p, _ = deliver(payload, p=p)
    assert ok and err is None
    html = p.client.sent[0][1].formatted_body
    assert 'alt="wave"' in html
    assert 'alt="smile"' in html


# ---- attachment descriptions ----

def test_attachment_description_becomes_matrix_media_caption():
    client = FakeClient()
    p = make_plugin(client=client)
    files = [
        {"filename": "chart.png", "content_type": "image/png", "data": b"img"},
        {"filename": "plain.txt", "content_type": "text/plain", "data": b"txt"},
    ]
    data = {"attachments": [
        {"filename": "chart.png", "description": "Chart <caption>"},
        {"filename": "plain.txt", "description": ""},
    ]}
    ok, err, sent = run(p._send_attachments(ROOM, make_row(), files, data, True))
    assert ok is True and err is None
    assert len(sent) == 2
    caption_msg = client.sent[0][1]
    assert caption_msg.body == "Chart <caption>"
    assert caption_msg.filename == "chart.png"
    assert caption_msg.formatted_body == "<p>Chart &lt;caption&gt;</p>"
    plain_msg = client.sent[1][1]
    assert plain_msg.body == "plain.txt"
    assert plain_msg.filename == "plain.txt"
    assert plain_msg.formatted_body is None


def test_attachment_description_newlines_are_escaped_and_br():
    client = FakeClient()
    p = make_plugin(client=client)
    files = [{"filename": "a.png", "content_type": "image/png", "data": b"x"}]
    data = {"attachments": [{"filename": "a.png", "description": "line1\nline2"}]}
    ok, err, _ = run(p._send_attachments(ROOM, make_row(), files, data, False))
    assert ok and err is None
    msg = client.sent[0][1]
    assert msg.body == "line1\nline2"
    assert msg.formatted_body == "<p>line1<br>line2</p>"


def test_components_v2_section_accessories_and_malformed_components():
    payload = {
        "components": [
            {"type": 9, "components": [{"type": 10, "content": "Sec"}],
             "accessory": {"type": 2, "style": 1, "emoji": {"name": "🔥"}}},
            {"type": 9, "components": [{"type": 10, "content": "Sec2"}],
             "accessory": {"type": 11}},
            {"type": 12, "items": [{"media": {}}, "bad"]},
            {"type": 2, "style": 5, "url": "https://e.test/only-url"},
            {"type": 2},
            {"type": 3},
            {"type": 3, "placeholder": {"type": "plain_text", "text": "Pick"},
             "options": [{"label": {"type": "plain_text", "text": "Opt"}, "value": "o"},
                         {"value": "v"}]},
            {"type": 25},
            {"type": 25, "options": [{"label": "A"}]},
            {"type": 13},
            {"type": 14},
        ],
    }
    msg = adapt_discord(payload)
    texts = [p for p in msg.parts if isinstance(p, TextPart)]
    assert [t.text for t in texts[:2]] == ["Sec", "Sec2"]
    actions = [p for cls in (ActionsPart,) for p in msg.parts if isinstance(p, cls)]
    flat = [a for part in actions for a in part.actions]
    assert flat[0].label == "🔥"
    assert flat[1].label == "https://e.test/only-url"
    assert flat[2].options == ["Opt", "v"]
    assert flat[3].options == ["A"]
    files = [p for p in msg.parts if isinstance(p, TextPart) and p.text.startswith("📎")]
    assert files[-1].text == "📎 file"
    assert any(isinstance(p, DividerPart) for p in msg.parts)


def test_discord_adapter_content_title_profile_and_bad_input():
    msg = adapt_discord({
        "message": "hello",
        "title": "Title",
        "username": "Bot",
        "avatar_url": "https://e.test/a.png",
        "embeds": [{
            "title": "T",
            "fields": [{"name": "N", "value": "V", "inline": True}, "bad", {"name": "Empty"}],
            "author": {"name": "A"},
            "footer": {"text": "F"},
            "image": {"url": "https://e.test/i.png"},
            "thumbnail": {"url": "https://e.test/t.png"},
            "video": {"url": "https://e.test/v.mp4"},
            "provider": {"name": "P"},
        }],
    })
    assert msg.parts[0].text == "**Title**\nhello"
    card = msg.parts[1].card
    assert card.title == "T"
    assert card.fields == [
        {"name": "N", "value": "V", "inline": True},
        {"name": "Empty", "value": "", "inline": False},
    ]
    assert card.image == {"url": "https://e.test/i.png"}
    assert msg.profile == {"username": "Bot", "avatar_url": "https://e.test/a.png"}
    assert adapt_discord("bad").parts == []
    assert adapt_discord({"title": "Only title"}).parts[0].text == "Only title"
    assert adapt_discord({"flags": "bad", "components": [None]}).parts == []


def test_poll_edge_shapes_and_malformed_values():
    poll = adapt_discord({"poll": {
        "question": "Plain question",
        "answers": [
            {"text": "A"},
            {"poll_media": {"text": "B", "emoji": {"text": "✅"}}},
            {"poll_media": {}},
            "bad",
        ],
        "duration": "bad",
        "allow_multiselect": False,
    }}).parts[0]
    assert isinstance(poll, PollPart)
    assert poll.question == "Plain question"
    assert poll.answers == ["A", "✅ B"]
    assert poll.duration is None and poll.multiselect is False
    assert adapt_discord({"poll": {"answers": []}}).parts == []
    assert adapt_discord({"poll": "bad"}).parts == []


def test_custom_emoji_in_discord_parser_path_and_plaintext():
    from tests.test_media import MediaDB, MediaHTTP, make_media_plugin

    client = FakeClient()
    p = make_media_plugin(http=MediaHTTP(), db=MediaDB(), client=client)
    payload = {"content": "Hi <:party:123456789>", "embeds": [{"title": "T"}]}
    ok, err, p, _ = deliver(payload, parser="discord", p=p)
    assert ok and err is None
    assert 'alt="party"' in p.client.sent[0][1].formatted_body
    assert len(client.uploads) == 1

    p2 = make_media_plugin(http=MediaHTTP(), db=MediaDB(), client=FakeClient())
    ok, err, p2, _ = deliver(payload, parser="discord", p=p2, fmt="plaintext")
    assert ok and err is None
    assert ":party:" in p2.client.sent[0][1].body
    assert p2.http.calls == []


def test_custom_emoji_limits_and_malformed_tokens():
    from tests.test_media import MediaDB, MediaHTTP, make_media_plugin

    client = FakeClient()
    p = make_media_plugin(http=MediaHTTP(), db=MediaDB(), client=client)
    text = " ".join(f"<:e{i}:{100000000 + i}>" for i in range(10))
    payload = {"content": text}
    ok, err, p, _ = deliver(payload, p=p)
    assert ok and err is None
    html = p.client.sent[0][1].formatted_body
    assert html.count("<img ") == 8
    assert ":e8:" in html and ":e9:" in html
    # Malformed tokens are left for the regular token fallback.
    ok, err, p2, _ = deliver({"content": "bad <:x:notid>"}, p=make_media_plugin())
    assert ok and err is None
    assert "bad" in p2.client.sent[0][1].body


def test_image_part_spoiler_renders_inside_spoiler_span():
    from tests.test_media import MediaDB, MediaHTTP, make_media_plugin

    client = FakeClient()
    p = make_media_plugin(http=MediaHTTP(), db=MediaDB(), client=client)
    payload = {
        "components": [{
            "type": 12,
            "items": [{
                "media": {"url": "https://example.com/pic.png"},
                "description": "secret",
                "spoiler": True,
            }],
        }],
    }
    ok, err, p, _ = deliver(payload, parser="discord", p=p)
    assert ok and err is None
    html = p.client.sent[0][1].formatted_body
    assert '<span data-mx-spoiler><img src="mxc://hs/upload1"' in html
    assert 'alt="secret"' in html
