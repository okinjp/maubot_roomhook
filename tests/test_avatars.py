"""Tests for avatar fetching/caching and profile resolution."""

import asyncio
import logging
from types import SimpleNamespace

import pytest

import plugin.bot as botmod
from plugin.bot import RoomWebhooksPlugin, sha256_hex
from tests.helpers import FakeClient, make_plugin


class AvatarDB:
    def __init__(self, cached=None, *, fetch_error=False, execute_error=False):
        self.cache = dict(cached or {})
        self.fetch_error = fetch_error
        self.execute_error = execute_error
        self.executed = []
        self.count_override = None

    async def fetchrow(self, query, *args):
        if self.fetch_error:
            raise RuntimeError("db fetch failed")
        if "COUNT" in query:
            count = len(self.cache) if self.count_override is None else self.count_override
            return {"c": count}
        if "FROM avatar_cache" in query:
            url_hash = args[0]
            if url_hash in self.cache:
                return {"mxc_url": self.cache[url_hash]}
            return None
        return None

    async def execute(self, query, *args):
        if self.execute_error:
            raise RuntimeError("db execute failed")
        self.executed.append((query, args))
        if "INSERT INTO avatar_cache" in query:
            self.cache[args[0]] = args[1]


class AvatarContent:
    def __init__(self, chunks):
        self.chunks = chunks

    async def iter_chunked(self, size):
        for chunk in self.chunks:
            yield chunk


class AvatarResponse:
    def __init__(
        self,
        *,
        status=200,
        body=b"PNGDATA",
        content_type="image/png",
        content_length="auto",
        chunks=None,
    ):
        self.status = status
        self.headers = {} if content_type is None else {"Content-Type": content_type}
        if content_length == "auto":
            content_length = len(body) if chunks is None else sum(len(c) for c in chunks)
        self.content_length = content_length
        self.content = AvatarContent(chunks if chunks is not None else [body])

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class AvatarHTTP:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.response


def make_avatar_plugin(*, client=None, http=None, db=None):
    p = make_plugin(client=client or FakeClient())
    p.log = logging.getLogger("test")
    p.database = db or AvatarDB()
    p.http = http
    p._avatar_cache = {}
    p._avatar_locks = {}
    return p


def run(coro):
    return asyncio.run(coro)


# ---- _validate_avatar_url DNS checks ----

def test_validate_avatar_url_accepts_public_addresses(monkeypatch):
    calls = []

    async def fake_getaddrinfo(host, port, **kwargs):
        calls.append((host, port, kwargs))
        return [
            (2, 1, 6, "", ("93.184.216.34", 443)),
            (10, 1, 6, "", ("2606:2800:220:1:248:1893:25c8:1946", 443, 0, 0)),
        ]

    monkeypatch.setattr(
        botmod.asyncio,
        "get_running_loop",
        lambda: SimpleNamespace(getaddrinfo=fake_getaddrinfo),
    )
    p = make_avatar_plugin()
    assert run(p._validate_avatar_url("https://example.com/img.png")) is True
    assert calls[0][0:2] == ("example.com", 443)


def test_validate_avatar_url_rejects_private_or_invalid_dns(monkeypatch):
    results = [
        [(2, 1, 6, "", ("10.0.0.1", 443))],
        [(2, 1, 6, "", ("93.184.216.34", 443)), (2, 1, 6, "", ("127.0.0.1", 443))],
        [(2, 1, 6, "", ("fe80::1%eth0", 443, 0, 0))],
        [(2, 1, 6, "", ("not-an-ip", 443))],
        [],
    ]
    current = {"value": results[0]}

    async def fake_getaddrinfo(host, port, **kwargs):
        return current["value"]

    monkeypatch.setattr(
        botmod.asyncio,
        "get_running_loop",
        lambda: SimpleNamespace(getaddrinfo=fake_getaddrinfo),
    )
    p = make_avatar_plugin()
    for infos in results:
        current["value"] = infos
        assert run(p._validate_avatar_url("https://example.com/a.png")) is False


def test_validate_avatar_url_rejects_dns_error_and_bad_urls(monkeypatch):
    async def fake_getaddrinfo(host, port, **kwargs):
        raise OSError("dns down")

    monkeypatch.setattr(
        botmod.asyncio,
        "get_running_loop",
        lambda: SimpleNamespace(getaddrinfo=fake_getaddrinfo),
    )
    p = make_avatar_plugin()
    assert run(p._validate_avatar_url("https://example.com/a.png")) is False
    assert run(p._validate_avatar_url("https://example.com:bad/a.png")) is False
    assert run(p._validate_avatar_url("https:///a.png")) is False
    assert run(p._validate_avatar_url("ftp://example.com/a.png")) is False
    assert run(p._validate_avatar_url("https://[::1/a.png")) is False


# ---- _get_cached_avatar / _store_cached_avatar ----

def test_get_cached_avatar_uses_db_and_ignores_invalid_values():
    url_hash = "abc"
    db = AvatarDB(cached={url_hash: "mxc://hs/cached"})
    p = make_avatar_plugin(db=db)
    assert run(p._get_cached_avatar(url_hash)) == "mxc://hs/cached"
    assert p._avatar_cache[url_hash] == "mxc://hs/cached"

    db2 = AvatarDB(cached={"bad": "https://not-mxc"})
    p2 = make_avatar_plugin(db=db2)
    assert run(p2._get_cached_avatar("bad")) is None
    assert "bad" not in p2._avatar_cache


def test_get_cached_avatar_handles_db_errors():
    p = make_avatar_plugin(db=AvatarDB(fetch_error=True))
    assert run(p._get_cached_avatar("x")) is None


def test_store_cached_avatar_swallows_db_errors_and_keeps_memory_cache():
    p = make_avatar_plugin(db=AvatarDB(execute_error=True))
    run(p._store_cached_avatar("h", "mxc://hs/x"))
    assert p._avatar_cache["h"] == "mxc://hs/x"


def test_store_cached_avatar_prunes_when_db_count_exceeds_limit(monkeypatch):
    db = AvatarDB()
    db.count_override = 10
    monkeypatch.setattr(botmod, "AVATAR_CACHE_MAX", 8)
    p = make_avatar_plugin(db=db)
    run(p._store_cached_avatar("h", "mxc://hs/x"))
    deletes = [q for q, _ in db.executed if "DELETE FROM avatar_cache" in q]
    assert len(deletes) == 1
    assert db.executed[-1][1] == (10 - (8 - 500),)


def test_store_cached_avatar_clears_memory_cache_when_full():
    p = make_avatar_plugin(db=AvatarDB())
    p._avatar_cache = {f"k{i}": "mxc://hs/x" for i in range(5000)}
    run(p._store_cached_avatar("new", "mxc://hs/new"))
    assert p._avatar_cache == {"new": "mxc://hs/new"}


# ---- _resolve_avatar_url ----

def test_resolve_avatar_url_returns_mxc_directly():
    p = make_avatar_plugin()
    assert run(p._resolve_avatar_url("mxc://hs/direct")) == "mxc://hs/direct"


def test_resolve_avatar_url_ignores_bad_or_unavailable_sources():
    p = make_avatar_plugin(http=None)
    assert run(p._resolve_avatar_url("https://example.com/a.png")) == ""
    p = make_avatar_plugin(http=AvatarHTTP(AvatarResponse()))
    assert run(p._resolve_avatar_url("")) == ""
    assert run(p._resolve_avatar_url("http://example.com/a.png")) == ""


def test_resolve_avatar_url_downloads_uploads_and_caches(monkeypatch):
    url = "https://cdn.example.com/a.png"
    url_hash = sha256_hex(url)
    client = FakeClient()
    http = AvatarHTTP(AvatarResponse(body=b"PNGDATA", content_type="image/png"))
    db = AvatarDB()
    p = make_avatar_plugin(client=client, http=http, db=db)

    async def allow(url):  # noqa: ARG001
        return True

    p._validate_avatar_url = allow
    mxc = run(p._resolve_avatar_url(url))
    assert mxc == "mxc://hs/upload1"
    assert client.uploads == [(
        b"PNGDATA", "image/png", f"avatar-{url_hash[:12]}.png"
    )]
    assert db.cache == {url_hash: "mxc://hs/upload1"}
    assert len(http.calls) == 1
    assert http.calls[0][1]["allow_redirects"] is False
    assert "User-Agent" in http.calls[0][1]["headers"]

    # Memory cache hit avoids another HTTP request.
    assert run(p._resolve_avatar_url(url)) == "mxc://hs/upload1"
    assert len(http.calls) == 1
    assert len(client.uploads) == 1

    # A fresh instance reuses the database cache.
    p2 = make_avatar_plugin(client=client, http=http, db=db)
    p2._validate_avatar_url = allow
    assert run(p2._resolve_avatar_url(url)) == "mxc://hs/upload1"
    assert len(http.calls) == 1
    assert len(client.uploads) == 1


def test_resolve_avatar_url_rejects_validation_failure():
    status = AvatarResponse()
    http = AvatarHTTP(status)
    p = make_avatar_plugin(http=http)

    async def deny(url):  # noqa: ARG001
        return False

    p._validate_avatar_url = deny
    assert run(p._resolve_avatar_url("https://example.com/a.png")) == ""
    assert http.calls == []


def test_resolve_avatar_url_rechecks_cache_after_acquiring_lock():
    p = make_avatar_plugin(http=AvatarHTTP(AvatarResponse()))
    calls = {"n": 0}

    async def fake_get(url_hash):  # noqa: ARG001
        calls["n"] += 1
        return None if calls["n"] == 1 else "mxc://hs/race"

    p._get_cached_avatar = fake_get
    assert run(p._resolve_avatar_url("https://example.com/a.png")) == "mxc://hs/race"
    assert calls["n"] == 2


@pytest.mark.parametrize(
    "response",
    [
        AvatarResponse(status=404),
        AvatarResponse(content_type="text/plain"),
        AvatarResponse(content_type=None),
        AvatarResponse(body=b""),
        AvatarResponse(content_type="application/octet-stream"),
    ],
)
def test_resolve_avatar_url_rejects_http_or_type_failures(response):
    http = AvatarHTTP(response)
    client = FakeClient()
    p = make_avatar_plugin(client=client, http=http)
    p._validate_avatar_url = lambda url: asyncio.sleep(0, result=True)
    assert run(p._resolve_avatar_url("https://example.com/a.png")) == ""
    assert client.uploads == []


def test_resolve_avatar_url_rejects_oversized_responses(monkeypatch):
    monkeypatch.setattr(botmod, "AVATAR_MAX_BYTES", 8)
    # Declared content length is too large.
    response = AvatarResponse(body=b"123456789", content_length=9)
    p = make_avatar_plugin(http=AvatarHTTP(response))
    p._validate_avatar_url = lambda url: asyncio.sleep(0, result=True)
    assert run(p._resolve_avatar_url("https://example.com/a.png")) == ""

    # Streaming body exceeds the limit even without Content-Length.
    response2 = AvatarResponse(
        chunks=[b"1234", b"5678", b"9"], content_length=None
    )
    client = FakeClient()
    p2 = make_avatar_plugin(client=client, http=AvatarHTTP(response2))
    p2._validate_avatar_url = lambda url: asyncio.sleep(0, result=True)
    assert run(p2._resolve_avatar_url("https://example.com/a.png")) == ""
    assert client.uploads == []


def test_resolve_avatar_url_handles_upload_errors_and_non_mxc_result():
    client = FakeClient()
    client.fail_upload = True
    p = make_avatar_plugin(client=client, http=AvatarHTTP(AvatarResponse()))
    p._validate_avatar_url = lambda url: asyncio.sleep(0, result=True)
    assert run(p._resolve_avatar_url("https://example.com/a.png")) == ""

    class BadClient(FakeClient):
        async def upload_media(self, data, mime_type=None, filename=None):
            return "https://not-an-mxc"

    bad = BadClient()
    p2 = make_avatar_plugin(client=bad, http=AvatarHTTP(AvatarResponse()))
    p2._validate_avatar_url = lambda url: asyncio.sleep(0, result=True)
    assert run(p2._resolve_avatar_url("https://example.com/a.png")) == ""


# ---- _resolve_profile_for_message ----

def make_row(**kw):
    base = {
        "room_id": "!room:hs",
        "name": "hook",
        "label": None,
        "displayname": None,
        "avatar_url": "",
        "profile_mode": "static",
    }
    base.update(kw)
    return base


@pytest.mark.parametrize(
    "payload",
    [
        {"from": "Alice <alice@example.com>"},
        {"headers": {"From": "Alice <alice@example.com>"}},
        {"email": {"from": "Alice <alice@example.com>"}},
        {"gmail": {"from": "Alice <alice@example.com>"}},
    ],
)
def test_profile_email_from_sources(payload):
    p = make_plugin()
    row = make_row(label="hook", profile_mode="email_from")
    pid, dn, av = run(p._resolve_profile_for_message(row, payload))
    assert pid == "alice@example.com"
    assert dn == "Alice"
    assert av == ""


def test_profile_email_from_falls_back_when_missing():
    p = make_plugin()
    row = make_row(label="hook", displayname="Hook DN", profile_mode="email_from")
    pid, dn, av = run(p._resolve_profile_for_message(row, {}))
    assert pid == "hook"
    assert dn == "Hook DN"
    assert av == ""


def test_profile_override_takes_precedence_and_hashes_discord_fields():
    p = make_plugin()
    row = make_row(label="hook", avatar_url="mxc://hs/stored")
    data = {
        "username": "Discord Name",
        "avatar_url": "mxc://hs/discord",
        "icon_url": "mxc://hs/icon",
        "_profile": {
            "id": "override-id",
            "displayname": "Override DN",
            "avatar_url": "mxc://hs/override",
        },
    }
    assert run(p._resolve_profile_for_message(row, data)) == (
        "override-id",
        "Override DN",
        "mxc://hs/override",
    )


def test_profile_uses_icon_url_when_avatar_url_absent_and_trims_name():
    p = make_plugin()
    row = make_row(name="hook")
    long_name = "😀" * 100
    pid, dn, av = run(
        p._resolve_profile_for_message(
            row, {"username": long_name, "icon_url": "mxc://hs/icon"}
        )
    )
    assert len(pid.encode("utf-8")) <= 255
    assert len(dn.encode("utf-8")) <= 255
    assert av == "mxc://hs/icon"


def test_profile_remote_avatar_without_http_falls_back_to_empty():
    p = make_plugin()
    row = make_row(label="hook", avatar_url="https://example.com/a.png")
    pid, dn, av = run(p._resolve_profile_for_message(row, {}))
    assert pid == "hook"
    assert dn == "hook"
    assert av == ""
