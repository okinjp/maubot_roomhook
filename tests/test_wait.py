"""Tests for Discord wait=true responses."""

import asyncio
import json
from types import SimpleNamespace

from tests.helpers import FakeClient, make_plugin, make_row

BOUNDARY = "----roomhookwaitboundary"


class FakeContent:
    def __init__(self, data):
        self.data = data

    async def iter_chunked(self, size):
        for i in range(0, len(self.data), size):
            yield self.data[i : i + size]


class FakeRequest:
    def __init__(self, body=b"", query=None, content_type="application/json"):
        self.method = "POST"
        self.headers = {"Content-Type": content_type}
        self._body = body
        self.content_length = len(body)
        self.content = FakeContent(body)
        self.rel_url = SimpleNamespace(query=query or {})

    async def read(self):
        return self._body


class HookDB:
    def __init__(self, row):
        self.row = dict(row)

    async def fetchrow(self, query, *args):
        if "FROM room_hooks" in query:
            return self.row
        if "avatar_cache" in query and "COUNT" in query:
            return {"c": 0}
        return None

    async def execute(self, query, *args):
        pass


def make_delivery_plugin(*, client=None, row=None):
    p = make_plugin(client=client)
    p.database = HookDB(row or make_row())
    p.config.update({
        "allowed_methods": ["POST"],
        "max_body_bytes": 1048576,
        "rate_limit_per_minute": 0,
        "rate_limit_burst": 0,
        "room_rate_limit_per_minute": 0,
        "room_rate_limit_burst": 0,
    })
    return p


def post(p, body=b'{"content":"hello"}', query=None):
    return asyncio.run(p._run_webhook(FakeRequest(body, query), "token"))


def multipart_file_body():
    return (
        f"--{BOUNDARY}\r\n"
        'Content-Disposition: form-data; name="payload_json"\r\n\r\n'
        '{"content":"file"}\r\n'
        f"--{BOUNDARY}\r\n"
        'Content-Disposition: form-data; name="files[0]"; filename="a.txt"\r\n'
        "Content-Type: text/plain\r\n\r\n"
        "abc\r\n"
        f"--{BOUNDARY}--\r\n"
    ).encode("utf-8")


def test_wait_true_returns_json_with_event_id_and_content():
    client = FakeClient()
    p = make_delivery_plugin(client=client)
    resp = post(p, query={"wait": "true"})
    assert resp.status == 200
    assert resp.content_type == "application/json"
    payload = json.loads(resp.text)
    assert payload["id"] == "$event1"
    assert payload["channel_id"] == "!room:hs"
    assert payload["content"] == "hello"
    assert payload["attachments"] == []
    assert payload["type"] == 0
    assert payload["timestamp"].endswith("Z")


def test_wait_1_is_accepted_as_true():
    client = FakeClient()
    p = make_delivery_plugin(client=client)
    resp = post(p, query={"wait": "1"})
    assert resp.status == 200
    assert json.loads(resp.text)["id"] == "$event1"


def test_without_wait_or_wait_false_returns_204():
    client = FakeClient()
    p = make_delivery_plugin(client=client)
    assert post(p).status == 204
    assert post(p, query={"wait": "false"}).status == 204


def test_wait_true_with_attachment_lists_attachments():
    client = FakeClient()
    p = make_delivery_plugin(client=client)
    resp = asyncio.run(
        p._run_webhook(
            FakeRequest(
                multipart_file_body(),
                {"wait": "true"},
                content_type=f"multipart/form-data; boundary={BOUNDARY}",
            ),
            "token",
        )
    )
    assert resp.status == 200
    payload = json.loads(resp.text)
    assert payload["id"] == "$event1"
    assert payload["content"] == "file"
    assert payload["attachments"] == [{
        "id": "$event2",
        "filename": "a.txt",
        "size": 3,
        "content_type": "text/plain",
        "url": "mxc://hs/upload1",
    }]


def test_wait_true_error_response_unchanged():
    p = make_delivery_plugin()

    async def bad(token, data, headers=None):
        return False, "bad_token", None

    p._deliver_by_token = bad
    resp = post(p, query={"wait": "true"})
    assert resp.status == 401
    assert resp.text == "bad_token"
