"""Tests for Open WebUI Event Webhook adapter, detection and dedupe."""

import asyncio
import json
import logging

import plugin.bot as botmod
from plugin.openwebui_adapter import adapt_openwebui
from plugin.payloads import (
    COLOR_AMBER,
    COLOR_BLUE,
    COLOR_GREEN,
    COLOR_RED,
    is_openwebui_event_envelope,
    resolve_parser,
)
from tests.helpers import FakeClient, make_plugin, make_row

ROOM = "!room:hs"


def envelope(**overrides):
    payload = {
        "schema": "0.13.5",
        "id": "8b1f-event-1",
        "event": "user.created",
        "resource": "user",
        "operation": "created",
        "created_at": 1758150000,
        "source": "api",
        "actor": {
            "type": "user",
            "id": "u-1",
            "name": "Tim",
            "email": "tim@example.com",
            "role": "pending",
        },
        "subject": {"type": "user", "id": "u-1"},
        "data": {"email": "tim@example.com", "role": "pending"},
    }
    payload.update(overrides)
    return payload


class DedupeDB:
    def __init__(self, *, fail=False):
        self.rows = {}
        self.fail = fail
        self.calls = []

    async def execute(self, query, *args):
        self.calls.append((query, args))
        if self.fail:
            raise RuntimeError("db down")
        if "DELETE FROM webhook_dedupe" in query:
            cutoff = args[0]
            self.rows = {k: v for k, v in self.rows.items() if v >= cutoff}
            return "DELETE"

    async def fetchrow(self, query, *args):
        self.calls.append((query, args))
        if self.fail:
            raise RuntimeError("db down")
        if "INSERT INTO webhook_dedupe" in query:
            key, ts = args
            if key in self.rows:
                return None
            self.rows[key] = ts
            return {"dedupe_key": key}
        if "COUNT" in query:
            return {"c": 0}
        return None

    async def fetch(self, query, *args):
        return []


def make_owui_plugin(*, db=None, client=None):
    p = make_plugin(client=client or FakeClient())
    p.database = db or DedupeDB()
    p.config["openwebui_dedupe_ttl_seconds"] = 3600
    p.__dict__.setdefault("_media_cache", {})
    p.__dict__.setdefault("_media_content_cache", {})
    p.__dict__.setdefault("_media_locks", {})

    async def profile(row, data):
        return ("hook", "hook", "")

    p._resolve_profile_for_message = profile
    return p


def run(coro):
    return asyncio.run(coro)


def deliver(p, payload, *, parser="auto", headers=None, **row_kw):
    return run(p._render_and_send(
        make_row(parser=parser, **row_kw), payload, headers=headers or {}
    ))


# ---- detection ----

def test_openwebui_auto_detection_requires_strict_envelope():
    data = envelope()
    assert is_openwebui_event_envelope(data) is True
    assert resolve_parser("auto", {}, data) == "openwebui"
    assert resolve_parser("openwebui", {}, data) == "openwebui"
    assert resolve_parser("generic", {}, data) == "generic"

    for key in ("schema", "id", "event", "resource", "operation", "created_at"):
        bad = envelope()
        bad.pop(key)
        assert resolve_parser("auto", {}, bad) != "openwebui", key

    bad_cases = [
        envelope(schema=""),
        envelope(id=""),
        envelope(id=True),
        envelope(event=""),
        envelope(resource=""),
        envelope(operation=""),
        envelope(created_at="1758150000"),
        envelope(created_at=True),
    ]
    for bad in bad_cases:
        assert is_openwebui_event_envelope(bad) is False

    # Weak look-alikes must not be detected.
    assert resolve_parser("auto", {}, {
        "id": "x", "event": "user.created", "resource": "user", "operation": "created"
    }) != "openwebui"
    assert resolve_parser("auto", {}, {"event": "user.created", "id": "x"}) != "openwebui"


def test_openwebui_detection_order_against_other_sources():
    # Jira unique key wins over an envelope-shaped payload.
    jira_like = envelope(webhookEvent="jira:issue_updated")
    assert resolve_parser("auto", {}, jira_like) == "jira"
    # GitHub dedicated header wins.
    assert resolve_parser("auto", {"X-GitHub-Event": "push"}, envelope()) == "github"
    # Strict Open WebUI envelope is checked before Slack/Discord heuristics.
    both_slack = envelope(blocks=[{"type": "section", "text": {"type": "mrkdwn", "text": "x"}}])
    assert resolve_parser("auto", {}, both_slack) == "openwebui"
    both_discord = envelope(flags=1 << 15)
    assert resolve_parser("auto", {}, both_discord) == "openwebui"
    # Normal Slack/Discord detection still works when envelope is absent.
    assert resolve_parser("auto", {}, {
        "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": "hi"}}]
    }) == "slack"
    assert resolve_parser("auto", {}, {"flags": 1 << 15}) == "discord"
    assert resolve_parser("auto", {}, {"poll": {"question": {"text": "q"}, "answers": []}}) == "discord"


# ---- adapter ----

def test_openwebui_adapter_maps_envelope_without_masking():
    data = envelope()
    msg = adapt_openwebui(data)
    assert msg.source == "openwebui"
    assert len(msg.parts) == 1 and len(msg.embeds) == 1
    card = msg.embeds[0]
    assert card.title == "Open WebUI: User created"
    assert card.color == COLOR_GREEN
    assert card.author == {"name": "Tim"}
    assert card.footer == {"text": "Open WebUI • user.created"}
    assert card.timestamp == "2025-09-17T23:00:00Z"
    fields = {f["name"]: f["value"] for f in card.fields}
    assert fields["Event"] == "user.created"
    assert fields["Resource"] == "user"
    assert fields["Operation"] == "created"
    assert fields["Source"] == "api"
    assert fields["Schema"] == "0.13.5"
    assert "**email**: tim@example.com" in fields["Actor"]
    assert "**name**: Tim" in fields["Actor"]
    assert "**id**: u-1" in fields["Subject"]
    assert "**email**: tim@example.com" in card.description
    assert "**role**: pending" in card.description
    assert msg.meta["id"] == "8b1f-event-1"
    assert msg.meta["event"] == "user.created"


def test_openwebui_adapter_nested_data_and_url_and_colors():
    data = envelope(
        event="chat.response_failed",
        operation="response_failed",
        data={
            "url": "https://chat.example.com/c/1",
            "error": "provider failed",
            "nested": {"a": 1, "b": [True, None, {"c": "x"}]},
        },
    )
    card = adapt_openwebui(data).embeds[0]
    assert card.title == "Open WebUI: Chat response failed"
    assert card.color == COLOR_RED
    assert card.title_url == "https://chat.example.com/c/1"
    assert "**error**: provider failed" in card.description
    assert "**nested**:" in card.description
    assert "**a**: 1" in card.description
    assert "**c**: x" in card.description

    assert adapt_openwebui(envelope(event="calendar.alert_triggered")).embeds[0].color == COLOR_AMBER
    assert adapt_openwebui(envelope(event="custom.unknown", operation="unknown")).embeds[0].color == COLOR_BLUE


def test_openwebui_lists_render_as_nested_html_lists():
    data = envelope(
        event="channel.message_posted",
        actor={
            "type": "user",
            "id": "u-1",
            "name": "Tim",
            "roles": ["admin", "user"],
        },
        subject={
            "type": "channel",
            "id": "c-1",
            "tags": ["alpha", "beta"],
        },
        data={
            "tags": ["one", "two"],
            "items": [
                {"name": "first", "vals": [1, 2]},
                {"name": "second"},
            ],
            "pairs": [[1, 2], [3, 4]],
        },
    )
    p = make_owui_plugin()
    ok, err, info = deliver(p, data)
    assert ok and err is None
    html = p.client.sent[0][1].formatted_body
    assert "<li>one</li>" in html and "<li>two</li>" in html
    assert "<li><strong>name</strong>: first" in html
    assert "<li><strong>name</strong>: second</li>" in html
    assert "<li>1</li>" in html and "<li>2</li>" in html
    assert "<li>admin</li>" in html and "<li>user</li>" in html
    assert "<li>alpha</li>" in html and "<li>beta</li>" in html
    assert "<p>  -</p>" not in html
    assert "\n- **" not in html


def test_openwebui_adapter_html_escaping_and_fallback():
    data = envelope(
        event="<script>bad</script>",
        data={
            "title": "<img src=x onerror=alert(1)>",
            "link": "javascript:alert(1)",
        },
    )
    msg = adapt_openwebui(data)
    card = msg.embeds[0]
    assert "<script>" in card.title
    assert card.title_url == ""
    p = make_owui_plugin()
    ok, err, info = deliver(p, data)
    assert ok and err is None
    html = p.client.sent[0][1].formatted_body
    assert "<script>" not in html
    assert "&lt;script&gt;" in html
    assert "<img src=x" not in html

    fallback = adapt_openwebui({"id": "f1", "title": "Custom", "message": "hello"})
    assert fallback.source == "openwebui"
    assert fallback.embeds[0].title == "Custom"
    assert fallback.embeds[0].description == "hello"
    assert fallback.meta["id"] == "f1"
    assert adapt_openwebui("not-dict").parts == []


def test_openwebui_delivery_renders_card_and_does_not_log_data(caplog):
    p = make_owui_plugin()
    caplog.set_level(logging.DEBUG)
    data = envelope()
    ok, err, info = deliver(p, data)
    assert ok and err is None
    assert info["source"] == "openwebui"
    html = p.client.sent[0][1].formatted_body
    assert "<blockquote>" in html
    assert "Open WebUI" in html
    assert "tim@example.com" in html
    assert "User created" in html
    assert "Data received" not in html
    assert "tim@example.com" not in caplog.text
    assert "8b1f-event-1" not in caplog.text
    assert "u-1" not in caplog.text


# ---- dedupe ----

def test_openwebui_dedupe_suppresses_duplicate_id_per_hook():
    db = DedupeDB()
    p = make_owui_plugin(db=db)
    data = envelope(id="dup-1")
    ok, err, info = deliver(p, data, room_id=ROOM, name="owui")
    assert ok and err is None and not info.get("duplicate")
    assert len(p.client.sent) == 1

    ok2, err2, info2 = deliver(p, data, room_id=ROOM, name="owui")
    assert ok2 and err2 is None and info2.get("duplicate") is True
    assert len(p.client.sent) == 1
    assert info2["event_id"] is None

    # Different event id is delivered.
    ok3, _, info3 = deliver(p, envelope(id="dup-2"), room_id=ROOM, name="owui")
    assert ok3 and not info3.get("duplicate")
    assert len(p.client.sent) == 2

    # Same id on a different hook is scoped separately.
    ok4, _, info4 = deliver(p, data, room_id=ROOM, name="other")
    assert ok4 and not info4.get("duplicate")
    assert len(p.client.sent) == 3


def test_openwebui_dedupe_ttl_and_disable(monkeypatch):
    now = {"t": 1000}
    monkeypatch.setattr(botmod, "now_ms", lambda: now["t"])
    db = DedupeDB()
    p = make_owui_plugin(db=db)
    data = envelope(id="ttl-1")
    deliver(p, data, room_id=ROOM, name="owui")
    assert len(p.client.sent) == 1
    now["t"] += 3600 * 1000 + 1
    ok, _, info = deliver(p, data, room_id=ROOM, name="owui")
    assert ok and not info.get("duplicate")
    assert len(p.client.sent) == 2

    p2 = make_owui_plugin(db=DedupeDB())
    p2.config["openwebui_dedupe_ttl_seconds"] = 0
    deliver(p2, envelope(id="ttl-2"), room_id=ROOM, name="owui")
    deliver(p2, envelope(id="ttl-2"), room_id=ROOM, name="owui")
    assert len(p2.client.sent) == 2


def test_openwebui_dedupe_failure_is_fail_open_and_logs_no_data(caplog):
    p = make_owui_plugin(db=DedupeDB(fail=True))
    caplog.set_level(logging.DEBUG)
    data = envelope(id="fail-1")
    ok, err, info = deliver(p, data)
    assert ok and err is None and not info.get("duplicate")
    assert len(p.client.sent) == 1
    assert "OpenWebUI dedupe check failed" in caplog.text
    assert "tim@example.com" not in caplog.text
    assert "fail-1" not in caplog.text
