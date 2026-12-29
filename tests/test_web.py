"""Tests for webhook request parsing, auth, and error handling."""

import asyncio
import json
from types import SimpleNamespace

import pytest
from aiohttp import hdrs
from aiohttp.web import Response

from plugin.bot import (
    RoomWebhooksPlugin,
    clamp_body,
    parse_auth_token,
    read_body_limited,
    sha256_hex,
)
from tests.helpers import FakeClient, make_plugin, make_row

ROOM = "!room:hs"


class StreamContent:
    def __init__(self, chunks):
        self.chunks = list(chunks)

    async def iter_chunked(self, size):
        for chunk in self.chunks:
            yield chunk


class FakeRequest:
    def __init__(
        self,
        body=b"",
        *,
        headers=None,
        query=None,
        method="POST",
        content_length=None,
        chunks=None,
        match_info=None,
    ):
        self.method = method
        self.headers = dict(headers or {})
        if content_length is None:
            content_length = len(body)
        self.content_length = content_length
        self.content = StreamContent(chunks if chunks is not None else [body])
        self._body = body
        self.rel_url = SimpleNamespace(query=query or {})
        self.match_info = match_info or {}

    async def read(self):
        return self._body


def make_delivery_plugin(*, row=None, client=None):
    p = make_plugin(client=client)
    p._rate = {}
    p.config.update({
        "allowed_methods": ["POST"],
        "max_body_bytes": 1048576,
        "allow_query_token": True,
        "rate_limit_per_minute": 0,
        "rate_limit_burst": 0,
        "room_rate_limit_per_minute": 0,
        "room_rate_limit_burst": 0,
    })
    p.database = DeliveryDB(row)
    return p


class DeliveryDB:
    def __init__(self, row=None):
        self.row = row

    async def fetchrow(self, query, *args):
        if "FROM room_hooks" in query:
            return self.row
        if "avatar_cache" in query and "COUNT" in query:
            return {"c": 0}
        return None

    async def execute(self, query, *args):
        pass


# ---- parse_auth_token ----

def test_parse_auth_token_header():
    req = FakeRequest(headers={hdrs.AUTHORIZATION: "Bearer secret"})
    assert parse_auth_token(req, False) == "secret"
    req = FakeRequest(headers={hdrs.AUTHORIZATION: "bearer lower"})
    assert parse_auth_token(req, False) == "lower"


def test_parse_auth_token_header_requires_bearer_scheme():
    req = FakeRequest(headers={hdrs.AUTHORIZATION: "Basic secret"})
    assert parse_auth_token(req, False) is None
    req = FakeRequest(headers={hdrs.AUTHORIZATION: "no-space"})
    assert parse_auth_token(req, False) is None
    req = FakeRequest(headers={})
    assert parse_auth_token(req, False) is None


def test_parse_auth_token_query_only_when_allowed():
    req = FakeRequest(query={"token": "qtoken"})
    assert parse_auth_token(req, True) == "qtoken"
    assert parse_auth_token(req, False) is None
    assert parse_auth_token(FakeRequest(query={}), True) is None


def test_parse_auth_token_prefers_header_over_query():
    req = FakeRequest(
        headers={hdrs.AUTHORIZATION: "Bearer header-token"},
        query={"token": "query-token"},
    )
    assert parse_auth_token(req, True) == "header-token"


# ---- body limits ----

def test_clamp_body_rejects_oversized_content_length():
    req = SimpleNamespace(content_length=11, content=None)
    with pytest.raises(ValueError, match="payload_too_large"):
        clamp_body(req, 10)
    clamp_body(SimpleNamespace(content_length=10), 10)
    clamp_body(SimpleNamespace(content_length=None), 10)
    clamp_body(SimpleNamespace(content_length=100), 0)


def test_read_body_limited_without_cap_reads_all():
    req = FakeRequest(b"hello")
    assert asyncio.run(read_body_limited(req, 0)) == b"hello"
    assert asyncio.run(read_body_limited(req, -1)) == b"hello"


def test_read_body_limited_streams_and_enforces_cap():
    req = FakeRequest(chunks=[b"abc", b"def"], content_length=None)
    assert asyncio.run(read_body_limited(req, 6)) == b"abcdef"
    req = FakeRequest(chunks=[b"abc", b"def"], content_length=None)
    with pytest.raises(ValueError, match="payload_too_large"):
        asyncio.run(read_body_limited(req, 5))


# ---- _parse_body ----

def test_parse_body_json_dict_and_non_dict():
    p = make_plugin()
    req = FakeRequest(b'{"message":"hi","n":1}', headers={"Content-Type": "application/json"})
    assert asyncio.run(p._parse_body(req)) == {"message": "hi", "n": 1}

    req = FakeRequest(b'[1,2]', headers={"Content-Type": "application/json"})
    data = asyncio.run(p._parse_body(req))
    assert data["_json"] == [1, 2]
    assert data["message"] == "[1,2]"
    assert data["_raw"] == "[1,2]"


def test_parse_body_json_empty_and_invalid_fallbacks():
    p = make_plugin()
    data = asyncio.run(
        p._parse_body(FakeRequest(b"", headers={"Content-Type": "application/json"}))
    )
    assert data == {}
    data = asyncio.run(
        p._parse_body(FakeRequest(b"{bad", headers={"Content-Type": "application/json"}))
    )
    assert data["_parse_error"] == "invalid_json_but_treated_as_text"
    assert data["message"] == "{bad"


def test_parse_body_form_urlencoded():
    p = make_plugin()
    data = asyncio.run(
        p._parse_body(
            FakeRequest(
                b"a=1&a=2&b=hello+world",
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
        )
    )
    assert data == {"a": "1", "b": "hello world"}


def test_parse_body_plain_text_and_missing_content_type():
    p = make_plugin()
    data = asyncio.run(
        p._parse_body(FakeRequest(b"hello", headers={"Content-Type": "text/plain"}))
    )
    assert data == {"message": "hello", "_raw": "hello"}
    data = asyncio.run(p._parse_body(FakeRequest(b"raw body")))
    assert data == {"message": "raw body", "_raw": "raw body"}


def test_parse_body_unknown_content_type_json_or_raw_fallback():
    p = make_plugin()
    data = asyncio.run(
        p._parse_body(
            FakeRequest(b'{"message":"ok"}', headers={"Content-Type": "application/xml"})
        )
    )
    assert data == {"message": "ok"}
    data = asyncio.run(
        p._parse_body(
            FakeRequest(b"not json", headers={"Content-Type": "application/xml"})
        )
    )
    assert data["message"] == "not json"
    assert data["_parse_error"] == "unknown_content_type_fallback"


# ---- _err_to_resp ----

@pytest.mark.parametrize(
    "err,status,text",
    [
        ("bad_token", 401, "bad_token"),
        ("rate_limited", 429, "rate_limited"),
        ("revoked", 404, "no_active_hook"),
        ("template_error", 400, "template_error"),
        ("send_failed", 500, "send_failed"),
        (None, 400, "bad_request"),
        ("something_else", 400, "something_else"),
    ],
)
def test_err_to_resp_mapping(err, status, text):
    p = make_plugin()
    resp = p._err_to_resp(err)
    assert resp.status == status
    assert resp.text == text


def test_err_to_resp_empty_is_204():
    p = make_plugin()
    resp = p._err_to_resp("empty")
    assert resp.status == 204


# ---- _run_webhook ----

def test_run_webhook_method_not_allowed():
    p = make_delivery_plugin()
    req = FakeRequest(method="GET")
    resp = asyncio.run(p._run_webhook(req, "token"))
    assert resp.status == 405
    assert resp.text == "method_not_allowed"


def test_run_webhook_rejects_large_content_length():
    p = make_delivery_plugin()
    p.config["max_body_bytes"] = 5
    req = FakeRequest(b"123456", content_length=6)
    resp = asyncio.run(p._run_webhook(req, "token"))
    assert resp.status == 413
    assert resp.text == "payload_too_large"


def test_run_webhook_rejects_streaming_oversized_body():
    p = make_delivery_plugin()
    p.config["max_body_bytes"] = 5
    req = FakeRequest(chunks=[b"123", b"456"], content_length=None)
    resp = asyncio.run(p._run_webhook(req, "token"))
    assert resp.status == 413
    assert resp.text == "payload_too_large"


def test_run_webhook_missing_token():
    p = make_delivery_plugin()
    resp = asyncio.run(p._run_webhook(FakeRequest(), None))
    assert resp.status == 401
    assert resp.text == "missing_token"


def test_run_webhook_parse_error_is_400():
    p = make_delivery_plugin()

    async def parse(req, max_bytes=0):
        raise ValueError("bad_request")

    p._parse_body = parse
    resp = asyncio.run(p._run_webhook(FakeRequest(), "token"))
    assert resp.status == 400
    assert resp.text == "bad_request"


def test_run_webhook_success_returns_204_and_delivers_parsed_data():
    p = make_delivery_plugin()
    seen = {}

    async def deliver(token, data, headers=None):
        seen["token"] = token
        seen["data"] = data
        return True, None, {"event_id": "$e1", "room_id": ROOM, "content": "hi"}

    p._deliver_by_token = deliver
    resp = asyncio.run(
        p._run_webhook(
            FakeRequest(b'{"message":"hi"}', headers={"Content-Type": "application/json"}),
            "tok",
        )
    )
    assert resp.status == 204
    assert seen == {"token": "tok", "data": {"message": "hi"}}


def test_run_webhook_wait_accepts_list_value_and_handles_broken_query():
    p = make_delivery_plugin()

    async def deliver(token, data, headers=None):
        return True, None, {"event_id": "$e1", "room_id": ROOM, "content": "hi"}

    p._deliver_by_token = deliver
    resp = asyncio.run(
        p._run_webhook(FakeRequest(query={"wait": ["true"]}), "tok")
    )
    assert resp.status == 200
    assert json.loads(resp.text)["id"] == "$e1"

    class BrokenQuery:
        def get(self, key, default=None):
            raise RuntimeError("query broken")

        def __bool__(self):
            return True

    req = FakeRequest()
    req.rel_url = SimpleNamespace(query=BrokenQuery())
    resp = asyncio.run(p._run_webhook(req, "tok"))
    assert resp.status == 204


@pytest.mark.parametrize(
    "err,status",
    [
        ("bad_token", 401),
        ("revoked", 404),
        ("rate_limited", 429),
        ("template_error", 400),
        ("send_failed", 500),
    ],
)
def test_run_webhook_maps_delivery_errors(err, status):
    p = make_delivery_plugin()

    async def deliver(token, data, headers=None):
        return False, err, None

    p._deliver_by_token = deliver
    resp = asyncio.run(p._run_webhook(FakeRequest(), "tok"))
    assert resp.status == status


# ---- route handlers ----

def test_handle_send_uses_bearer_or_query_token():
    p = make_delivery_plugin()
    seen = []

    async def rw(req, token):
        seen.append(token)
        return Response(status=204)

    p._run_webhook = rw
    req = FakeRequest(headers={hdrs.AUTHORIZATION: "Bearer hdr"})
    assert asyncio.run(p.handle_send(req)).status == 204
    req = FakeRequest(query={"token": "qry"})
    assert asyncio.run(p.handle_send(req)).status == 204
    assert seen == ["hdr", "qry"]


def test_handle_send_disallowed_query_token_is_missing_token():
    p = make_delivery_plugin()
    p.config["allow_query_token"] = False

    async def rw(req, token):
        assert token is None
        return Response(status=401)

    p._run_webhook = rw
    resp = asyncio.run(p.handle_send(FakeRequest(query={"token": "qry"})))
    assert resp.status == 401


def test_handle_hook_token_route_enabled_and_disabled():
    p = make_delivery_plugin()
    seen = []

    async def rw(req, token):
        seen.append(token)
        return Response(status=204)

    p._run_webhook = rw
    for handler in (p.handle_hook_token, p.handle_short_token):
        seen.clear()
        p.config["enable_path_token_route"] = False
        resp = asyncio.run(handler(FakeRequest(match_info={"token": "t"})))
        assert resp.status == 404
        assert resp.text == "not_found"
        p.config["enable_path_token_route"] = True
        resp = asyncio.run(handler(FakeRequest(match_info={"token": "t"})))
        assert resp.status == 204
        assert seen == ["t"]


def test_web_routes_prefer_send_and_support_short_and_legacy_hook_paths():
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    p = make_delivery_plugin()
    p.config["enable_path_token_route"] = True
    seen = []

    async def rw(req, token):
        seen.append(token)
        return Response(status=204)

    p._run_webhook = rw

    async def main():
        app = web.Application()
        for key in dir(type(p)):
            handler = getattr(type(p), key)
            for method, path, kwargs in getattr(handler, "__mb_web_handler__", []):
                app.router.add_route(method, path, getattr(p, key), **kwargs)
        async with TestClient(TestServer(app)) as client:
            resp_send = await client.post(
                "/send", headers={hdrs.AUTHORIZATION: "Bearer bearer-token"}
            )
            resp_legacy = await client.post("/hook/legacy-token")
            resp_short = await client.post("/short-token")
        return resp_send.status, resp_legacy.status, resp_short.status

    assert asyncio.run(main()) == (204, 204, 204)
    assert seen == ["bearer-token", "legacy-token", "short-token"]


def test_short_token_route_handles_send_path_even_if_registered_first():
    p = make_delivery_plugin()
    p.config["enable_path_token_route"] = True
    seen = []

    async def rw(req, token):
        seen.append(token)
        return Response(status=204)

    p._run_webhook = rw
    req = FakeRequest(
        headers={hdrs.AUTHORIZATION: "Bearer bearer-token"},
        match_info={"token": "send"},
    )
    resp = asyncio.run(p.handle_short_token(req))
    assert resp.status == 204
    assert seen == ["bearer-token"]


# ---- _deliver_by_token ----

def test_deliver_bad_token_and_revoked():
    p = make_delivery_plugin(row=None)
    assert asyncio.run(p._deliver_by_token("tok", {"message": "hi"})) == (
        False, "bad_token", None
    )
    p.database = DeliveryDB(make_row(revoked=True))
    assert asyncio.run(p._deliver_by_token("tok", {"message": "hi"})) == (
        False, "revoked", None
    )


def test_deliver_success_passes_event_metadata():
    client = FakeClient()
    p = make_delivery_plugin(row=make_row(), client=client)
    ok, err, info = asyncio.run(p._deliver_by_token("tok", {"content": "hello"}))
    assert ok is True and err is None
    assert info["event_id"] == "$event1"
    assert info["room_id"] == ROOM
    assert info["content"] == "hello"
    assert len(client.sent) == 1


def test_deliver_rate_limit_hook_and_room():
    p = make_delivery_plugin(row=make_row())
    p.config["rate_limit_per_minute"] = 1
    p.config["rate_limit_burst"] = 1
    assert asyncio.run(p._deliver_by_token("tok", {"content": "one"}))[0] is True
    assert asyncio.run(p._deliver_by_token("tok", {"content": "two"})) == (
        False, "rate_limited", None
    )

    p2 = make_delivery_plugin(row=make_row())
    p2.config["room_rate_limit_per_minute"] = 1
    p2.config["room_rate_limit_burst"] = 1
    assert asyncio.run(p2._deliver_by_token("tok", {"content": "one"}))[0] is True
    assert asyncio.run(p2._deliver_by_token("tok", {"content": "two"})) == (
        False, "rate_limited", None
    )
