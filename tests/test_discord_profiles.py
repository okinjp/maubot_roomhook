"""Tests for Discord-style webhook profiles and avatar resolution."""

import asyncio
import logging
from types import SimpleNamespace

from plugin.bot import RoomWebhooksPlugin, sha256_hex


class FakeDB:
    def __init__(self, cached=None):
        self.cached = dict(cached or {})
        self.executed = []

    async def fetchrow(self, query, *args):
        if "avatar_cache" in query and "COUNT" in query:
            return {"c": len(self.cached)}
        if "avatar_cache" in query:
            url_hash = args[0]
            if url_hash in self.cached:
                return {"mxc_url": self.cached[url_hash]}
            return None
        return None

    async def execute(self, query, *args):
        self.executed.append((query, args))
        if "INSERT INTO avatar_cache" in query:
            self.cached[args[0]] = args[1]


def make_plugin(*, http=None, db=None):
    p = RoomWebhooksPlugin.__new__(RoomWebhooksPlugin)
    p.log = logging.getLogger("test")
    p.http = http
    p.database = db or FakeDB()
    p._avatar_cache = {}
    p._avatar_locks = {}
    return p


def row(**kw):
    base = {
        "room_id": "!r:hs",
        "name": "hook",
        "label": None,
        "displayname": None,
        "avatar_url": None,
        "profile_mode": "static",
    }
    base.update(kw)
    return base


def test_discord_username_overrides_profile_fields():
    p = make_plugin()
    pid, dn, av = asyncio.run(
        p._resolve_profile_for_message(row(label="hook"), {"username": "Deploybot"})
    )
    assert pid == "Deploybot"
    assert dn == "Deploybot"
    assert av == ""


def test_discord_avatar_url_and_icon_url_fallbacks():
    p = make_plugin()
    _, _, av = asyncio.run(
        p._resolve_profile_for_message(row(), {"avatar_url": "mxc://hs/abc"})
    )
    assert av == "mxc://hs/abc"
    _, _, av = asyncio.run(
        p._resolve_profile_for_message(row(), {"icon_url": "mxc://hs/def"})
    )
    assert av == "mxc://hs/def"
    # avatar_url wins when both are provided
    _, _, av = asyncio.run(
        p._resolve_profile_for_message(
            row(), {"avatar_url": "mxc://hs/abc", "icon_url": "mxc://hs/def"}
        )
    )
    assert av == "mxc://hs/abc"


def test_http_avatar_is_not_fetched_without_an_http_session():
    p = make_plugin(http=None)
    _, _, av = asyncio.run(
        p._resolve_profile_for_message(row(), {"avatar_url": "https://example.com/a.png"})
    )
    assert av == ""


def test_avatar_url_rejects_private_and_non_https_targets():
    p = make_plugin()
    assert asyncio.run(p._validate_avatar_url("http://example.com/a.png")) is False
    assert asyncio.run(p._validate_avatar_url("https://127.0.0.1/a.png")) is False
    assert asyncio.run(p._validate_avatar_url("https://[::1]/a.png")) is False
    assert asyncio.run(p._validate_avatar_url("https://user:pass@example.com/a.png")) is False
    assert asyncio.run(p._validate_avatar_url("https://example.com:8443/a.png")) is False


def test_cached_avatar_mxc_is_reused():
    url = "https://example.com/avatar.png"
    h = sha256_hex(url)
    db = FakeDB(cached={h: "mxc://hs/cached"})
    p = make_plugin(http=object(), db=db)
    _, _, av = asyncio.run(
        p._resolve_profile_for_message(row(), {"avatar_url": url})
    )
    assert av == "mxc://hs/cached"


def test_store_cached_avatar_inserts_into_db():
    db = FakeDB()
    p = make_plugin(db=db)
    asyncio.run(p._store_cached_avatar("abc", "mxc://hs/xyz"))
    assert p._avatar_cache["abc"] == "mxc://hs/xyz"
    assert db.cached["abc"] == "mxc://hs/xyz"
