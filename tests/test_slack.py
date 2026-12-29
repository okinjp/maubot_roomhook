"""Tests for Slack Block Kit / legacy attachment adaptation."""

import asyncio

from aiohttp import hdrs
from aiohttp.web import Response

from plugin.payloads import (
    COLOR_AMBER,
    COLOR_GREEN,
    COLOR_RED,
    ActionsPart,
    CardPart,
    DividerPart,
    ImagePart,
    TextPart,
    resolve_parser,
)
from plugin.slack_adapter import (
    adapt_slack,
    slack_mrkdwn_to_markdown,
)
from tests.helpers import FakeClient, make_plugin, make_row

ROOM = "!room:hs"


def run(coro):
    return asyncio.run(coro)


def deliver(payload, *, parser="slack", headers=None, **row_kw):
    client = FakeClient()
    p = make_plugin(client=client)
    p._resolve_profile_for_message = _profile
    ok, err, info = run(
        p._render_and_send(make_row(parser=parser, **row_kw), payload, headers=headers or {})
    )
    return ok, err, client, info


async def _profile(row, data):
    return ("hook", "hook", "")


# ---- mrkdwn conversion ----

def test_slack_mrkdwn_links_mentions_and_formatting():
    out = slack_mrkdwn_to_markdown(
        "*bold* _italic_ ~strike~ <https://e.test|label> "
        "<@U123|alice> <@U999> <#C1|general> <!here> <mailto:a@b.test|mail> "
        "https://bare.test &amp; literal"
    )
    assert "**bold**" in out
    assert "*italic*" in out
    assert "~~strike~~" in out
    assert "[label](https://e.test)" in out
    assert "@alice" in out and "@U999" in out
    assert "#general" in out
    assert "@here" in out
    assert "[mail](mailto:a@b.test)" in out
    assert "https://bare.test" in out
    assert "& literal" in out


def test_slack_mrkdwn_protects_code_and_escapes_unknown_links():
    out = slack_mrkdwn_to_markdown(
        "`*not bold* <https://e.test|no>` and ```\n*raw* <@U1>\n``` "
        "javascript:<https://e.test|ok> <javascript:alert(1)>"
    )
    assert "`*not bold* <https://e.test|no>`" in out
    assert "*raw* <@U1>" in out
    assert "[ok](https://e.test)" in out
    # Disallowed/non-Slack URL target is rendered literally, not linked.
    assert "[javascript" not in out
    assert "href" not in out
    assert "javascript:alert" in out


def test_slack_mrkdwn_does_not_triple_markdown_bold():
    assert slack_mrkdwn_to_markdown("**already bold**") == "**already bold**"
    assert slack_mrkdwn_to_markdown(None) == ""


# ---- Block Kit mapping ----

def test_slack_blocks_to_parts_order_and_properties():
    blocks = [
        {"type": "header", "text": {"type": "plain_text", "text": "Deploy [prod]"}},
        {"type": "section", "text": {"type": "mrkdwn", "text": "*Build* ok"}},
        {"type": "section", "fields": [
            {"type": "mrkdwn", "text": "*Env*: prod"},
            {"type": "plain_text", "text": "*literal*"},
        ]},
        {"type": "context", "elements": [
            {"type": "plain_text", "text": "Context"},
            {"type": "image", "image_url": "https://e.test/t.png", "alt_text": "thumb"},
        ]},
        {"type": "divider"},
        {"type": "actions", "elements": [
            {"type": "button", "text": {"type": "plain_text", "text": "Open"}, "url": "https://e.test"},
            {"type": "button", "text": {"type": "plain_text", "text": "Noop"}},
            {"type": "static_select", "placeholder": {"type": "plain_text", "text": "Pick"},
             "options": [{"text": {"type": "plain_text", "text": "A"}, "value": "a"}]},
        ]},
        {"type": "image", "title": {"type": "plain_text", "text": "Main"}, "alt_text": "alt",
         "image_url": "https://e.test/main.png"},
        {"type": "rich_text", "elements": [
            {"type": "rich_text_section", "elements": [
                {"type": "text", "text": "Hello ", "style": {}},
                {"type": "text", "text": "bold", "style": {"bold": True}},
                {"type": "text", "text": " ", "style": {}},
                {"type": "text", "text": "italic", "style": {"italic": True}},
                {"type": "text", "text": " ", "style": {}},
                {"type": "text", "text": "code", "style": {"code": True}},
                {"type": "text", "text": " ", "style": {}},
                {"type": "link", "url": "https://e.test/r", "text": "link"},
                {"type": "text", "text": " ", "style": {}},
                {"type": "user", "user_name": "bob"},
                {"type": "text", "text": " ", "style": {}},
                {"type": "channel", "channel_name": "ops"},
                {"type": "text", "text": " ", "style": {}},
                {"type": "broadcast", "range": "channel"},
                {"type": "text", "text": " ", "style": {}},
                {"type": "emoji", "name": "wave"},
            ]},
            {"type": "rich_text_list", "style": "ordered", "indent": 0, "elements": [
                {"type": "rich_text_section", "elements": [{"type": "text", "text": "first"}]},
                {"type": "rich_text_section", "elements": [{"type": "text", "text": "second"}]},
            ]},
            {"type": "rich_text_preformatted", "elements": [{"type": "text", "text": "raw *code*"}]},
            {"type": "rich_text_quote", "elements": [{"type": "text", "text": "quoted"}]},
        ]},
    ]
    msg = adapt_slack({"blocks": blocks})
    assert msg.source == "slack"
    assert isinstance(msg.parts[0], TextPart) and msg.parts[0].text == "### Deploy \\[prod\\]"
    assert msg.parts[1].text == "**Build** ok"
    assert "- **Env**: prod" in msg.parts[2].text
    assert "- \\*literal\\*" in msg.parts[2].text
    rendered_parts = make_plugin()._render_parts(msg.parts, "html")
    assert "<li><strong>Env</strong>: prod</li>" in rendered_parts
    assert "<li>*literal*</li>" in rendered_parts
    assert isinstance(msg.parts[3], TextPart) and msg.parts[3].text.startswith("-# Context")
    assert isinstance(msg.parts[4], ImagePart)
    assert isinstance(msg.parts[5], DividerPart)
    actions = msg.parts[6]
    assert isinstance(actions, ActionsPart)
    assert [a.kind for a in actions.actions] == ["button", "button", "select"]
    assert actions.actions[0].url == "https://e.test"
    assert actions.actions[2].options == ["A"]
    assert isinstance(msg.parts[7], ImagePart) and msg.parts[7].url == "https://e.test/main.png"
    rich = msg.parts[8].text
    assert "Hello **bold** *italic* `code` [link](https://e.test/r) @bob #ops @channel :wave:" in rich
    assert "1. first" in rich and "2. second" in rich
    assert "```\nraw *code*\n```" in rich
    assert "> quoted" in rich

    # Renderer preserves part order and produces expected Markdown/HTML.
    p = make_plugin()
    md = p._render_parts(msg.parts, "markdown")
    assert md.index("### Deploy") < md.index("---") < md.index("[Open](https://e.test)") < md.index("[Main](https://e.test/main.png)")
    html = p._render_parts(msg.parts, "html")
    assert "<h3>Deploy [prod]</h3>" in html
    assert "<hr>" in html
    assert 'href="https://e.test/main.png"' in html
    plain = p._render_parts(msg.parts, "plaintext")
    assert "Deploy" in plain and "Build" in plain


def test_slack_simple_table_input_file_display():
    blocks = [
        {"type": "table", "rows": [
            [{"type": "raw_text", "text": "Name"}, {"type": "raw_text", "text": "Status"}],
            [{"type": "raw_text", "text": "api"}, {"type": "raw_text", "text": "OK"}],
            [{"type": "rich_text", "elements": [
                {"type": "rich_text_section", "elements": [{"type": "text", "text": "rich cell"}]}
            ]}, {"type": "raw_text", "text": "done"}],
        ]},
        {"type": "input", "label": {"type": "plain_text", "text": "Input label"},
         "hint": {"type": "plain_text", "text": "Hint text"},
         "element": {"type": "plain_text_input",
                     "placeholder": {"type": "plain_text", "text": "placeholder"}}},
        {"type": "file", "external_id": "F123", "source": "remote"},
        {"type": "file", "external_id": "F456", "url": "https://e.test/file"},
    ]
    msg = adapt_slack({"blocks": blocks})
    md = make_plugin()._render_parts(msg.parts, "markdown")
    assert "Name | Status\napi | OK\nrich cell | done" in md
    assert "**Input label**\nHint text\n*placeholder*" in md
    assert "📎 F123" in md
    assert "📎 [F456](https://e.test/file)" in md


def test_slack_blocks_fallback_text_and_unknown_blocks():
    msg = adapt_slack({"blocks": [{"type": "unknown"}], "text": "*fallback* text"})
    assert len(msg.parts) == 1
    assert msg.parts[0].text == "**fallback** text"
    msg2 = adapt_slack({"blocks": [], "text": "plain fallback"})
    assert msg2.parts[0].text == "plain fallback"
    msg3 = adapt_slack({})
    assert msg3.parts == []
    msg4 = adapt_slack("not-a-dict")
    assert msg4.parts == []


def test_slack_context_and_section_accessories():
    msg = adapt_slack({"blocks": [
        {"type": "section", "text": {"type": "plain_text", "text": "Text"},
         "accessory": {"type": "button", "text": {"type": "plain_text", "text": "Click"},
                       "url": "https://e.test/x"}},
        {"type": "section", "text": {"type": "mrkdwn", "text": "Text2"},
         "accessory": {"type": "image", "image_url": "https://e.test/i.png", "alt_text": "icon"}},
        {"type": "section", "text": {"type": "mrkdwn", "text": "Text3"},
         "accessory": {"type": "static_select", "placeholder": {"type": "plain_text", "text": "Sel"},
                       "options": [{"text": {"type": "plain_text", "text": "X"}}]}},
        {"type": "section", "accessory": {"type": "button", "text": {"type": "plain_text", "text": ""}}},
    ]})
    types = [type(p).__name__ for p in msg.parts]
    assert types == ["TextPart", "ActionsPart", "TextPart", "ImagePart", "TextPart", "ActionsPart"]
    assert msg.parts[1].actions[0].url == "https://e.test/x"
    assert msg.parts[5].actions[0].kind == "select"


# ---- legacy attachments ----

def test_slack_legacy_attachment_card_mapping():
    payload = {
        "attachments": [{
            "color": "danger",
            "pretext": "Alert",
            "author_name": "Monitor",
            "author_link": "https://e.test/mon",
            "title": "Disk full",
            "title_link": "https://e.test/disk",
            "text": "*90%* used",
            "fields": [
                {"title": "Host", "value": "osmanthus", "short": True},
                {"title": "Disk", "value": "/", "short": False},
            ],
            "image_url": "https://e.test/img.png",
            "thumb_url": "https://e.test/thumb.png",
            "footer": "monitor",
            "ts": "1700000000.000200",
        }],
    }
    msg = adapt_slack(payload)
    assert len(msg.parts) == 1
    card = msg.parts[0].card
    assert card.color == COLOR_RED
    assert card.title == "Disk full"
    assert card.title_url == "https://e.test/disk"
    assert card.description == "Alert\n\n**90%** used"
    assert card.author == {"name": "Monitor", "url": "https://e.test/mon"}
    assert card.fields == [
        {"name": "Host", "value": "osmanthus", "inline": True},
        {"name": "Disk", "value": "/", "inline": False},
    ]
    assert card.footer == {"text": "monitor"}
    assert card.timestamp == "2023-11-14T22:13:20Z"
    assert card.image == {"url": "https://e.test/img.png"}
    assert card.thumbnail == {"url": "https://e.test/thumb.png"}

    ok, err, client, info = deliver(payload)
    assert ok and err is None
    html = client.sent[0][1].formatted_body
    assert '<span data-mx-color="#E74C3C">■</span>' in html
    assert ">Disk</span> full" in html
    assert "2023-11-14 22:13 UTC" in html


def test_slack_attachment_colors_and_empty_attachment():
    for color, expected in (("good", COLOR_GREEN), ("warning", COLOR_AMBER), ("#AABBCC", "#AABBCC")):
        card = adapt_slack({"attachments": [{"color": color, "text": "hi"}]}).parts[0].card
        assert card.color == expected
    empty = adapt_slack({"attachments": [{"color": "good"}, "bad", None]})
    assert empty.parts == []
    card = adapt_slack({"attachments": [{"fallback": "only fallback"}]}).parts[0].card
    assert card.description == "only fallback"


def test_slack_profile_override_is_exposed():
    msg = adapt_slack({"username": "Bot", "icon_url": "https://e.test/a.png", "text": "hi"})
    assert msg.profile == {"username": "Bot", "avatar_url": "https://e.test/a.png"}


# ---- parser / response / media ----

def test_slack_auto_detection_and_explicit_override():
    blocks = {"blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": "hi"}}]}
    assert resolve_parser("auto", {}, blocks) == "slack"
    attachments = {"attachments": [{"fallback": "x", "text": "hi"}]}
    assert resolve_parser("auto", {}, attachments) == "slack"
    discord_attachments = {"embeds": [], "attachments": [{"id": 1, "filename": "a.txt"}]}
    assert resolve_parser("auto", {}, discord_attachments) == "auto"
    assert resolve_parser("generic", {}, blocks) == "generic"


def test_slack_delivery_and_200_ok_response():
    payload = {"blocks": [
        {"type": "section", "text": {"type": "mrkdwn", "text": "*Build* ok"}},
    ]}
    ok, err, client, info = deliver(payload)
    assert ok and err is None
    assert info["source"] == "slack"
    html = client.sent[0][1].formatted_body
    assert "<strong>Build</strong> ok" in html

    from tests.test_web import FakeRequest, make_delivery_plugin

    p = make_delivery_plugin()

    async def fake_deliver(token, data, headers=None):
        return True, None, {"source": "slack", "event_id": "$e", "content": "hi"}

    p._deliver_by_token = fake_deliver
    resp = run(p._run_webhook(
        FakeRequest(b'{"blocks":[]}', headers={hdrs.CONTENT_TYPE: "application/json"}),
        "tok",
    ))
    assert resp.status == 200
    assert resp.text == "ok"
    assert resp.content_type == "text/plain"


def test_slack_image_block_uses_remote_media_pipeline():
    from tests.test_media import MediaDB, MediaHTTP, make_media_plugin

    http = MediaHTTP()
    client = FakeClient()
    p = make_media_plugin(http=http, db=MediaDB(), client=client)
    p._resolve_profile_for_message = _profile
    payload = {"blocks": [
        {"type": "image", "title": {"type": "plain_text", "text": "Main"},
         "alt_text": "alt", "image_url": "https://example.com/pic.png"},
        {"type": "context", "elements": [
            {"type": "image", "image_url": "https://example.com/thumb.png", "alt_text": "thumb"}
        ]},
    ]}
    ok, err, info = run(p._render_and_send(make_row(parser="slack"), payload, headers={}))
    assert ok and err is None
    html = client.sent[0][1].formatted_body
    assert '<img src="mxc://hs/upload1" alt="alt"' in html
    assert '<img src="mxc://hs/upload1" alt="thumb"' in html
    assert len(client.uploads) == 1  # identical bytes content-deduped
    assert "[Main](https://example.com/pic.png)" in client.sent[0][1].body
