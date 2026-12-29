"""Tests for message building and delivery edge cases."""

import asyncio

import pytest

from plugin.bot import RoomWebhooksPlugin
from tests.helpers import FakeClient, make_plugin, make_row

ROOM = "!room:hs"


def run(coro):
    return asyncio.run(coro)


def deliver(p, data, **row_kw):
    return run(p._render_and_send(make_row(**row_kw), data))


@pytest.mark.parametrize(
    "fmt,prefix,expected_plain,expected_html_bits",
    [
        ("html", True, "hook: hello", ["<p>", "hook", "hello"]),
        ("html", False, "hello", ["hello"]),
        ("markdown", True, "hook: **hello**", ["<p>", "hook", "<strong>hello</strong>"]),
        ("markdown", False, "**hello**", ["<strong>hello</strong>"]),
        ("plaintext", True, "hook: a & b", ["<p>", "hook", "a &amp; b"]),
        ("plaintext", False, "a & b", ["<p>a &amp; b</p>"]),
    ],
)
def test_build_plain_and_html_formats(fmt, prefix, expected_plain, expected_html_bits):
    p = make_plugin()
    content = "a & b" if fmt == "plaintext" else "**hello**" if fmt == "markdown" else "hello"
    plain, html = p._build_plain_and_html("hook", content, fmt, prefix)
    assert plain == expected_plain
    for bit in expected_html_bits:
        assert bit in html


def test_html_format_falls_back_when_not_allowed(caplog):
    client = FakeClient()
    p = make_plugin(client=client, allow_html=False)
    ok, err, info = deliver(
        p,
        {"content": "<b>x</b>"},
        fmt="html",
        profile_prefix_fallback=False,
    )
    assert ok is True and err is None
    content = client.sent[0][1]
    assert content.body == "<b>x</b>"
    assert "&lt;b&gt;x&lt;/b&gt;" in content.formatted_body
    assert "<b>x</b>" not in content.formatted_body


def test_html_payload_shortcut_when_allowed():
    client = FakeClient()
    p = make_plugin(client=client, allow_html=True)
    ok, err, _ = deliver(
        p,
        {"html": "<b>raw</b>", "content": "fallback"},
        fmt="html",
        profile_prefix_fallback=False,
    )
    assert ok is True and err is None
    content = client.sent[0][1]
    assert content.formatted_body == "<b>raw</b>"
    assert content.body == "raw"


def test_template_success_and_template_error():
    client = FakeClient()
    p = make_plugin(client=client)
    ok, err, _ = deliver(
        p,
        {"message": "hello", "title": "a_b"},
        msg_tpl="{{ data.title }}: {{ escape_md(data.message) }}",
    )
    assert ok is True and err is None
    assert "a_b" in client.sent[0][1].body

    client2 = FakeClient()
    p2 = make_plugin(client=client2)
    ok, err, info = deliver(p2, {"message": "hello"}, msg_tpl="{% if %}")
    assert (ok, err, info) == (False, "template_error", None)
    assert client2.sent == []


def test_title_prefix_for_markdown_and_plaintext_payloads():
    md_client = FakeClient()
    p = make_plugin(client=md_client)
    ok, err, _ = deliver(
        p,
        {"title": "Release", "message": "v1"},
        profile_prefix_fallback=False,
    )
    assert ok is True
    assert md_client.sent[0][1].body == "**Release**\nv1"
    assert "<strong>Release</strong>" in md_client.sent[0][1].formatted_body

    plain_client = FakeClient()
    p2 = make_plugin(client=plain_client, message_format="plaintext")
    ok, err, _ = deliver(
        p2,
        {"title": "Release", "message": "v1"},
        profile_prefix_fallback=False,
    )
    assert ok is True
    assert plain_client.sent[0][1].body == "Release\nv1"
    assert "<p>Release<br>v1</p>" == plain_client.sent[0][1].formatted_body


def test_empty_payload_is_dumped_as_raw_json():
    client = FakeClient()
    p = make_plugin(client=client)
    ok, err, info = deliver(p, {"foo": "bar"})
    assert ok is True and err is None
    content = client.sent[0][1]
    assert "Data received" in content.formatted_body
    assert "foo" in content.formatted_body
    assert info["content"] == ""
    assert info["event_id"] == "$event1"


def test_content_field_is_reported_in_response_info():
    client = FakeClient()
    p = make_plugin(client=client)
    ok, err, info = deliver(p, {"content": "hello", "message": "ignored"})
    assert ok is True
    assert info["content"] == "hello"


def test_send_failure_propagates_from_render_and_send():
    client = FakeClient()
    client.fail_send = True
    p = make_plugin(client=client)
    ok, err, info = deliver(p, {"content": "hello"})
    assert (ok, err, info) == (False, "send_failed", None)


def test_send_profiled_content_profile_and_send_failures():
    p = make_plugin()

    async def boom(row, data):
        raise RuntimeError("profile failed")

    p._resolve_profile_for_message = boom
    assert run(
        p._send_profiled_content(ROOM, make_row(), "hi", "markdown", "m.notice", {}, True)
    ) == (False, "send_failed", None)

    client = FakeClient()
    client.fail_send = True
    p2 = make_plugin(client=client)
    assert run(
        p2._send_profiled_content(ROOM, make_row(), "hi", "markdown", "m.notice", {}, True)
    ) == (False, "send_failed", None)

    class NoEventClient(FakeClient):
        async def send_message(self, room_id, content):
            self.sent.append((room_id, content))
            return None

    p3 = make_plugin(client=NoEventClient())
    assert run(
        p3._send_profiled_content(ROOM, make_row(), "hi", "markdown", "m.notice", {}, True)
    ) == (True, None, None)


def test_attachment_profile_resolution_failure_returns_send_failed():
    p = make_plugin()

    async def boom(row, data):
        raise RuntimeError("profile failed")

    p._resolve_profile_for_message = boom
    files = [{"filename": "a.txt", "content_type": "text/plain", "data": b"abc"}]
    assert run(p._send_attachments(ROOM, make_row(), files, {}, True)) == (
        False,
        "send_failed",
        [],
    )


def test_attachment_skips_non_bytes_and_defaults_empty_content_type():
    client = FakeClient()
    p = make_plugin(client=client)
    files = [
        {"filename": "ignored.txt", "content_type": "text/plain", "data": "not-bytes"},
        {"filename": "..", "content_type": " ; charset=x", "data": b"abc"},
    ]
    ok, err, sent = run(p._send_attachments(ROOM, make_row(), files, {}, True))
    assert ok is True and err is None
    assert len(sent) == 1
    att = sent[0]
    assert att["id"] == "$event1"
    assert att["filename"] == "attachment"
    assert att["content_type"] == "application/octet-stream"
    assert att["size"] == 3
    assert client.uploads == [(b"abc", "application/octet-stream", "attachment")]


def test_render_and_send_attachment_failure_after_text():
    client = FakeClient()
    client.fail_upload = True
    p = make_plugin(client=client)
    data = {
        "content": "hello",
        "_files": [
            {"filename": "a.txt", "content_type": "text/plain", "data": b"abc"}
        ],
    }
    ok, err, info = deliver(p, data)
    assert (ok, err, info) == (False, "send_failed", None)
    assert len(client.sent) == 1
