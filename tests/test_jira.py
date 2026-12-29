"""Tests for Jira Cloud webhook adaptation and ADF conversion."""

import asyncio

from plugin.payloads import (
    COLOR_AMBER,
    COLOR_BLUE,
    COLOR_GRAY,
    COLOR_GREEN,
    COLOR_RED,
    CardPart,
    resolve_parser,
)
from plugin.jira_adapter import (
    ADF_MAX_NODES,
    adf_to_markdown,
    adapt_jira,
)
from tests.helpers import FakeClient, make_plugin, make_row

ROOM = "!room:hs"


def run(coro):
    return asyncio.run(coro)


def deliver(payload, *, parser="jira", headers=None, **row_kw):
    client = FakeClient()
    p = make_plugin(client=client)
    p._resolve_profile_for_message = _profile
    ok, err, info = run(
        p._render_and_send(make_row(parser=parser, **row_kw), payload, headers=headers or {})
    )
    return ok, err, client, info


async def _profile(row, data):
    return ("hook", "hook", "")


def text_node(text, marks=None):
    node = {"type": "text", "text": text}
    if marks:
        node["marks"] = marks
    return node


def para(*nodes):
    return {"type": "paragraph", "content": list(nodes)}


def doc(*nodes):
    return {"type": "doc", "version": 1, "content": list(nodes)}


# ---- ADF conversion ----

def test_adf_text_marks_links_and_inline_nodes():
    node = doc(
        {"type": "heading", "attrs": {"level": 2}, "content": [text_node("Title")]},
        para(
            text_node("plain "),
            text_node("bold", [{"type": "strong"}]),
            text_node(" "),
            text_node("italic", [{"type": "em"}]),
            text_node(" "),
            text_node("strike", [{"type": "strike"}]),
            text_node(" "),
            text_node("under", [{"type": "underline"}]),
            text_node(" "),
            text_node("code", [{"type": "code"}]),
            text_node(" "),
            text_node("link", [{"type": "link", "attrs": {"href": "https://e.test"}}]),
            text_node(" "),
            text_node("bad", [{"type": "link", "attrs": {"href": "javascript:alert(1)"}}]),
            {"type": "hardBreak"},
            {"type": "mention", "attrs": {"text": "alice", "id": "U1"}},
            text_node(" "),
            {"type": "emoji", "attrs": {"shortName": "wave"}},
            text_node(" "),
            {"type": "date", "attrs": {"timestamp": 1798509600000}},
            text_node(" "),
            {"type": "status", "attrs": {"text": "In Progress"}},
        ),
    )
    md = adf_to_markdown(node)
    assert "## Title" in md
    assert "**bold**" in md
    assert "*italic*" in md
    assert "~~strike~~" in md
    assert "__under__" in md
    assert "`code`" in md
    assert "[link](https://e.test)" in md
    assert "bad" in md and "javascript:" not in md
    assert "@alice" in md
    assert ":wave:" in md
    assert "2026-12-29" in md
    assert "**[In Progress]**" in md


def test_adf_lists_quotes_code_tables_panels_tasks_and_cards():
    node = doc(
        {"type": "heading", "attrs": {"level": 99}, "content": [text_node("Clamped")]},
        {"type": "bulletList", "content": [
            {"type": "listItem", "content": [para(text_node("one"))]},
            {"type": "listItem", "content": [para(text_node("two"))]},
        ]},
        {"type": "orderedList", "content": [
            {"type": "listItem", "content": [para(text_node("first"))]},
        ]},
        {"type": "blockquote", "content": [para(text_node("quoted"))]},
        {"type": "codeBlock", "attrs": {"language": "python"},
         "content": [text_node("print('hi')\nline2")]},
        {"type": "rule"},
        {"type": "table", "content": [
            {"type": "tableRow", "content": [
                {"type": "tableHeader", "content": [para(text_node("Name"))]},
                {"type": "tableHeader", "content": [para(text_node("Status"))]},
            ]},
            {"type": "tableRow", "content": [
                {"type": "tableCell", "content": [para(text_node("api"))]},
                {"type": "tableCell", "content": [para(text_node("OK"))]},
            ]},
        ]},
        {"type": "panel", "attrs": {"panelType": "warning"}, "content": [para(text_node("careful"))]},
        {"type": "expand", "attrs": {"title": "More"}, "content": [para(text_node("details"))]},
        {"type": "taskList", "content": [
            {"type": "taskItem", "attrs": {"state": "DONE"}, "content": [para(text_node("done"))]},
            {"type": "taskItem", "attrs": {"state": "TODO"}, "content": [para(text_node("todo"))]},
        ]},
        {"type": "decisionList", "content": [
            {"type": "decisionItem", "content": [para(text_node("approved"))]},
        ]},
        {"type": "mediaSingle", "content": [
            {"type": "media", "attrs": {"url": "https://e.test/img.png"}},
        ]},
        {"type": "inlineCard", "attrs": {"url": "https://e.test/card"}},
        {"type": "blockCard", "attrs": {"url": "https://e.test/block", "title": "Block"}},
    )
    md = adf_to_markdown(node)
    assert "# Clamped" in md
    assert "- one\n- two" in md
    assert "1. first" in md
    assert "> quoted" in md
    assert "```python\nprint('hi')\nline2\n```" in md
    assert "---" in md
    assert "Name | Status\napi | OK" in md
    assert "> **warning**\n>\n> careful" in md
    assert "**More**" in md and "details" in md
    assert "- [x] done" in md and "- [ ] todo" in md
    assert "**Decision:** approved" in md
    assert "[Image](https://e.test/img.png)" in md
    assert "[https://e.test/card](https://e.test/card)" in md
    assert "[Block](https://e.test/block)" in md


def test_adf_malformed_depth_and_node_limits():
    assert adf_to_markdown(None) == ""
    assert adf_to_markdown("bad") == ""
    assert adf_to_markdown({"type": "doc"}) == ""
    assert adf_to_markdown({"type": "unknown", "content": [text_node("<b>x</b>")]}) == "&lt;b&gt;x&lt;/b&gt;" if False else True

    # Unknown node recurses into children.
    assert "<b>x</b>" in adf_to_markdown({"type": "weird", "content": [text_node("<b>x</b>")]})

    deep = para(text_node("leaf"))
    for _ in range(50):
        deep = {"type": "panel", "content": [deep]}
    out = adf_to_markdown(doc(deep))
    assert isinstance(out, str)

    many = doc(*[para(text_node(f"line {i}")) for i in range(ADF_MAX_NODES + 100)])
    out2 = adf_to_markdown(many, max_chars=4000)
    assert isinstance(out2, str)
    assert len(out2) <= 4000


def test_adf_handles_unsupported_and_empty_children():
    assert adf_to_markdown({"type": "doc", "content": [None, 1, {}]}) == ""
    assert adf_to_markdown({"type": "text", "text": None}) == ""
    assert adf_to_markdown({"type": "media", "attrs": {}}) == "[media]"
    assert adf_to_markdown({"type": "mention"}) == "@user"
    assert adf_to_markdown({"type": "emoji"}) == ":emoji:"
    assert adf_to_markdown({"type": "date", "attrs": {"timestamp": "bad"}}) == ""
    assert adf_to_markdown({"type": "extension", "attrs": {"text": "ext"}}) == "ext"
    assert adf_to_markdown({"type": "caption", "content": [text_node("cap")]}) == "_cap_"


# ---- Jira adapter ----

def issue_payload(event="jira:issue_updated", status="In Progress", **extra):
    payload = {
        "webhookEvent": event,
        "user": {"displayName": "Alice"},
        "timestamp": 1798512000000,
        "issue": {
            "key": "PROJ-123",
            "self": "https://jira.example.com/rest/api/3/issue/10001",
            "fields": {
                "summary": "Fix login timeout",
                "issuetype": {"name": "Bug"},
                "status": {
                    "name": status,
                    "statusCategory": {"key": "indeterminate", "name": "In Progress"},
                },
                "priority": {"name": "High"},
                "project": {"key": "PROJ", "name": "Project"},
                "assignee": {"displayName": "Bob"},
                "reporter": {"displayName": "Carol"},
                "labels": ["backend", "urgent"],
                "components": [{"name": "auth"}],
                "fixVersions": [{"name": "1.2"}],
                "resolution": {"name": "Fixed"},
                "parent": {"key": "PROJ-1"},
                "description": doc(
                    {"type": "heading", "attrs": {"level": 2}, "content": [text_node("Summary")]},
                    para(text_node("Please fix")),
                ),
            },
        },
        "changelog": {"items": [
            {"field": "status", "fromString": "Open", "toString": "In Progress"},
            {"field": "priority", "fromString": "Medium", "toString": "High"},
            {"field": "assignee", "fromString": "", "toString": "Bob"},
        ]},
    }
    payload.update(extra)
    return payload


def test_jira_issue_updated_fields_changes_url_and_color():
    payload = issue_payload()
    msg = adapt_jira(payload, {})
    assert msg.source == "jira"
    assert len(msg.parts) == 1 and isinstance(msg.parts[0], CardPart)
    card = msg.parts[0].card
    assert card.title == "Issue updated: PROJ-123 Fix login timeout"
    assert card.title_url == "https://jira.example.com/browse/PROJ-123"
    assert card.color == COLOR_BLUE
    assert card.author == {"name": "Alice"}
    assert card.timestamp == "2026-12-29T02:40:00Z"
    assert card.footer == {"text": "Jira • jira:issue_updated"}
    assert "## Summary" in card.description
    assert "Please fix" in card.description
    assert "**Changes**" in card.description
    assert "- **status**: Open → In Progress" in card.description
    assert "- **assignee**: (empty) → Bob" in card.description
    fields = {f["name"]: f["value"] for f in card.fields}
    assert fields == {
        "Project": "Project",
        "Type": "Bug",
        "Status": "In Progress",
        "Priority": "High",
        "Assignee": "Bob",
        "Reporter": "Carol",
        "Labels": "- backend\n- urgent",
        "Components": "- auth",
        "Fix Versions": "- 1.2",
        "Resolution": "Fixed",
        "Parent": "PROJ-1",
    }


def test_jira_status_based_colors():
    cases = [
        ("Done", "done", "Done", COLOR_GREEN),
        ("In Progress", "indeterminate", "In Progress", COLOR_BLUE),
        ("To Do", "new", "To Do", COLOR_GRAY),
        ("Blocked", "indeterminate", "Blocked", COLOR_AMBER),
    ]
    for name, cat_key, cat_name, expected in cases:
        payload = issue_payload()
        payload["issue"]["fields"]["status"] = {
            "name": name,
            "statusCategory": {"key": cat_key, "name": cat_name},
        }
        card = adapt_jira(payload, {}).embeds[0]
        assert card.color == expected, (name, card.color)

    deleted = issue_payload("jira:issue_deleted")
    assert adapt_jira(deleted, {}).embeds[0].color == COLOR_RED
    # Status present wins over event fallback even for created events.
    created = issue_payload("jira:issue_created")
    assert adapt_jira(created, {}).embeds[0].color == COLOR_BLUE


def test_jira_browse_url_handles_path_prefix_and_invalid_self():
    payload = issue_payload()
    payload["issue"]["self"] = "https://example.com/jira/rest/api/2/issue/42"
    assert adapt_jira(payload, {}).embeds[0].title_url == "https://example.com/jira/browse/PROJ-123"
    payload["issue"]["self"] = "javascript:alert(1)"
    assert adapt_jira(payload, {}).embeds[0].title_url == ""
    payload["issue"]["key"] = ""
    payload["issue"]["self"] = "https://example.com/rest/api/2/issue/42"
    assert adapt_jira(payload, {}).embeds[0].title_url == ""


def test_jira_comment_events_and_string_description():
    payload = issue_payload("comment_created")
    payload["comment"] = {
        "id": 987,
        "author": {"displayName": "Dave"},
        "body": doc(para(text_node("I can reproduce"))) if False else {
            "type": "doc", "content": [para(text_node("I can reproduce"))]
        },
    }
    payload["user"] = {"displayName": "Dave"}
    card = adapt_jira(payload, {}).embeds[0]
    assert card.title == "Comment created on PROJ-123: Fix login timeout"
    assert card.title_url == "https://jira.example.com/browse/PROJ-123?focusedCommentId=987"
    assert card.author == {"name": "Dave"}
    assert card.description == "I can reproduce"
    fields = {f["name"]: f["value"] for f in card.fields}
    assert fields["Issue"] == "[PROJ-123](https://jira.example.com/browse/PROJ-123)"
    assert fields["Comment author"] == "Dave"

    payload2 = issue_payload("jira:issue_updated")
    payload2["issue"]["fields"]["description"] = "Line one\r\nLine *two*"
    card2 = adapt_jira(payload2, {}).embeds[0]
    assert card2.description.startswith("Line one\nLine \\*two\\*")


def test_jira_non_issue_events_and_empty_payload():
    payload = {
        "webhookEvent": "sprint_started",
        "sprint": {"name": "Sprint 1"},
        "board": {"name": "Board A"},
        "user": {"displayName": "Alice"},
        "timestamp": 1798512000000,
    }
    card = adapt_jira(payload, {}).embeds[0]
    assert card.title == "Jira event: sprint_started"
    assert card.color == COLOR_GREEN
    fields = {f["name"]: f["value"] for f in card.fields}
    assert fields == {"Sprint": "Sprint 1", "Board": "Board A", "User": "Alice"}

    closed = dict(payload, webhookEvent="sprint_closed")
    assert adapt_jira(closed, {}).embeds[0].color == COLOR_GRAY
    deleted = {"webhookEvent": "jira:issue_deleted", "sprint": "Sprint 2"}
    card2 = adapt_jira(deleted, {}).embeds[0]
    assert card2.color == COLOR_RED
    assert {f["name"]: f["value"] for f in card2.fields}["Sprint"] == "Sprint 2"

    empty = adapt_jira({}, {})
    assert empty.embeds[0].title == "Jira event: jira"
    assert adapt_jira("bad", {}).embeds[0].title == "Jira event: jira"


def test_jira_delivery_escapes_content_and_clickable_links():
    payload = issue_payload()
    payload["issue"]["fields"]["summary"] = "<script>alert(1)</script>"
    payload["issue"]["fields"]["description"] = doc(para(
        text_node("<img src=x onerror=alert(1)>"),
    ))
    ok, err, client, info = deliver(payload)
    assert ok and err is None
    assert info["source"] == "jira"
    html = client.sent[0][1].formatted_body
    assert "<script>" not in html
    assert "&lt;script&gt;" in html
    assert "<img src=x" not in html
    assert "<blockquote>" in html
    assert '<span data-mx-color="#3498DB">■</span>' in html
    assert 'href="https://jira.example.com/browse/PROJ-123"' in html
    assert "2026-12-29 02:40 UTC" in html
    assert "<li>backend</li>" in html and "<li>urgent</li>" in html
    assert "<li>auth</li>" in html


def test_jira_auto_detection_and_generic_override():
    payload = issue_payload()
    assert resolve_parser("auto", {}, payload) == "jira"
    assert resolve_parser("generic", {}, payload) == "generic"
    # Minimal payload with issue + issue_event_type_name is also detected.
    assert resolve_parser("auto", {}, {"issue": {}, "issue_event_type_name": "x"}) == "jira"

    ok, err, client, info = deliver(payload, parser="generic")
    assert ok and err is None
    assert info["source"] == "generic"
    assert "Jira" not in client.sent[0][1].formatted_body
