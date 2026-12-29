"""Tests for config updates, rate limiting, power levels, and room creators."""

import asyncio
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest
from mautrix.errors import MNotFound
from mautrix.types import (
    EventType,
    Membership,
    PowerLevelStateEventContent,
)
from mautrix.util.config import RecursiveDict
from ruamel.yaml import YAML

import plugin.bot as botmod
from plugin.bot import (
    PL_ROOM_CREATOR,
    PluginConfig,
)
from tests.helpers import make_plugin

ROOM = "!room:hs"
OTHER = "!other:hs"
USER = "@user:hs"


# ---- PluginConfig.do_update ----

def test_plugin_config_copies_all_known_keys_from_base():
    base_map = YAML().load(Path("base-config.yaml").read_text())
    saved = []

    cfg = PluginConfig(
        load=lambda: {},
        load_base=lambda: RecursiveDict(data=base_map),
        save=lambda data: saved.append(data),
    )
    cfg.load_and_update()

    for key in (
        "message_format",
        "message_type",
        "restrict_admin_to_local",
        "restrict_commands_to_local",
        "local_homeserver_domain",
        "pl_required",
        "adminlist",
        "rate_limit_per_minute",
        "rate_limit_burst",
        "room_rate_limit_per_minute",
        "room_rate_limit_burst",
        "max_chunks_per_message",
        "max_body_bytes",
        "allowed_methods",
        "enable_path_token_route",
        "allow_query_token",
        "allow_html_format",
        "fetch_remote_media",
        "remote_media_max_bytes",
        "remote_media_max_width",
        "remote_media_max_height",
        "remote_media_display_max_width",
        "remote_media_display_max_height",
        "health_enabled",
        "health_cache_seconds",
        "health_matrix_timeout",
        "operator_url",
        "openwebui_dedupe_ttl_seconds",
    ):
        assert key in cfg, key
    assert cfg["message_format"] == "markdown"
    assert cfg["pl_required"] == 50
    assert cfg["fetch_remote_media"] is True
    assert cfg["remote_media_display_max_width"] == 480
    assert cfg["health_enabled"] is True
    assert cfg["health_cache_seconds"] == 5
    assert cfg["health_matrix_timeout"] == 3
    assert cfg["operator_url"] == ""
    assert cfg["openwebui_dedupe_ttl_seconds"] == 3600
    assert len(saved) == 1


# ---- rate limiting ----

def test_rate_limit_disabled_and_default_burst(monkeypatch):
    p = make_plugin()
    p._rate = {}
    assert p._rate_ok("k", 0) is True
    assert p._rate == {}

    now = {"t": 100.0}
    monkeypatch.setattr(botmod.time, "monotonic", lambda: now["t"])
    # Default burst is min(rate, 10) = 3.
    assert p._rate_ok("k", 3) is True
    assert p._rate_ok("k", 3) is True
    assert p._rate_ok("k", 3) is True
    assert p._rate_ok("k", 3) is False
    # Refills continuously at rate / 60 per second.
    now["t"] += 20.0
    assert p._rate_ok("k", 3) is True
    assert p._rate_ok("k", 3) is False


def test_rate_limit_prunes_when_key_table_full(monkeypatch):
    p = make_plugin()
    p._rate = {"stale": (1.0, 0.0), "fresh": (1.0, 290.0)}
    p._RATE_MAX_KEYS = 2
    monkeypatch.setattr(botmod.time, "monotonic", lambda: 301.0)
    assert p._rate_ok("new", 10, 1) is True
    assert "stale" not in p._rate
    assert "fresh" in p._rate

    # Still at capacity after pruning stale entries: clear everything.
    p._rate = {"a": (1.0, 299.0), "b": (1.0, 299.5)}
    assert p._rate_ok("c", 10, 1) is True
    assert set(p._rate) == {"c"}


def test_prune_rate_clears_when_nothing_is_stale():
    p = make_plugin()
    p._rate = {"a": (1.0, 100.0)}
    p._RATE_MAX_KEYS = 1
    p._prune_rate(101.0)
    assert p._rate == {}


# ---- admin/locality helpers ----

def test_user_domain_and_is_local_edges():
    p = make_plugin()
    p.config["local_homeserver_domain"] = "HS"
    assert p._user_domain("@a:Sub.Example:Hidden") == "sub.example"
    assert p._user_domain("not-a-user") == ""
    assert p._is_local("@a:hs") is True
    assert p._is_local("@a:elsewhere") is False
    p.config["local_homeserver_domain"] = ""
    assert p._is_local("@a:anything") is True


# ---- _get_user_pl / _has_required_pl / _get_create_info ----

class PLClient:
    def __init__(
        self,
        *,
        create=None,
        pl=None,
        create_exc=None,
        pl_exc=None,
    ):
        self.create = create
        self.pl = pl
        self.create_exc = create_exc
        self.pl_exc = pl_exc
        self.calls = []

    async def get_state_event(self, room_id, event_type, state_key=""):
        self.calls.append(event_type)
        if event_type == EventType.ROOM_CREATE:
            if self.create_exc:
                raise self.create_exc
            return self.create
        if event_type == EventType.ROOM_POWER_LEVELS:
            if self.pl_exc:
                raise self.pl_exc
            return self.pl
        raise AssertionError(event_type)


def make_pl_plugin(client):
    p = make_plugin()
    p.client = client
    p._create_cache = {}
    p.config["pl_required"] = 50
    return p


def run(coro):
    return asyncio.run(coro)


def test_get_user_pl_accepts_dict_and_state_event_shapes():
    content = PowerLevelStateEventContent(users={USER: 60}, users_default=0)
    shapes = [
        {"room_version": "10", "creator": "@c:hs"},
        {
            "room_version": "10",
            "creator": "@c:hs",
        },
    ]
    # dict power levels  (create is a dict too)
    for create in shapes:
        p = make_pl_plugin(PLClient(create=create, pl={"users": {USER: 60}}))
        assert run(p._get_user_pl(ROOM, USER)) == 60

    # StateEvent-like object with PowerLevelStateEventContent content
    p = make_pl_plugin(PLClient(create={"room_version": "10"}, pl=SimpleNamespace(content=content)))
    assert run(p._get_user_pl(ROOM, USER)) == 60

    # StateEvent-like object with dict content
    p = make_pl_plugin(
        PLClient(
            create={"room_version": "10"},
            pl=SimpleNamespace(content={"users": {USER: 55}}),
        )
    )
    assert run(p._get_user_pl(ROOM, USER)) == 55

    # Content object serialized through __dict__
    p = make_pl_plugin(
        PLClient(
            create={"room_version": "10"},
            pl=SimpleNamespace(content=SimpleNamespace(users={USER: 45}, users_default=0)),
        )
    )
    assert run(p._get_user_pl(ROOM, USER)) == 45

    # Bare object deserialized from __dict__
    p = make_pl_plugin(
        PLClient(
            create={"room_version": "10"},
            pl=SimpleNamespace(users={USER: 35}, users_default=0),
        )
    )
    assert run(p._get_user_pl(ROOM, USER)) == 35


def test_get_user_pl_parse_and_fetch_errors_return_zero():
    p = make_pl_plugin(
        PLClient(create={"room_version": "10"}, pl={"users": "not-a-map"})
    )
    assert run(p._get_user_pl(ROOM, USER)) == 0

    p2 = make_pl_plugin(
        PLClient(create={"room_version": "10"}, pl=None, pl_exc=RuntimeError("boom"))
    )
    assert run(p2._get_user_pl(ROOM, USER)) == 0

    # MNotFound without any known legacy creator -> 0
    p3 = make_pl_plugin(
        PLClient(create_exc=RuntimeError("no create"), pl_exc=MNotFound(404, "missing"))
    )
    assert run(p3._get_user_pl(ROOM, USER)) == 0


def test_get_user_pl_invalid_user_level_and_default_fallback():
    p = make_pl_plugin(
        PLClient(create={"room_version": "10"}, pl={"users": {USER: "bad"}})
    )
    assert run(p._get_user_pl(ROOM, USER)) == 0

    p2 = make_pl_plugin(
        PLClient(
            create={"room_version": "10"},
            pl={"users": {}, "users_default": 25},
        )
    )
    assert run(p2._get_user_pl(ROOM, USER)) == 25


def test_has_required_pl_threshold_and_disabled():
    p = make_plugin()

    async def level(room_id, user):
        return 60

    p._get_user_pl = level
    p.config["pl_required"] = 50
    assert run(p._has_required_pl(ROOM, USER)) is True
    p.config["pl_required"] = 70
    assert run(p._has_required_pl(ROOM, USER)) is False
    p._get_user_pl = None
    p.config["pl_required"] = 0
    assert run(p._has_required_pl(ROOM, USER)) is True
    p.config["pl_required"] = None
    assert run(p._has_required_pl(ROOM, USER)) is True


def test_get_create_info_serialization_fallback_and_cache_eviction():
    class Unserializable:
        def __init__(self):
            self.room_version = "10"
            self.creator = "@creator:hs"

        def serialize(self):
            raise RuntimeError("cannot serialize")

    client = PLClient(create=Unserializable())
    p = make_pl_plugin(client)
    info = run(p._get_create_info(ROOM))
    assert info == {"creators": frozenset(), "legacy_creator": "@creator:hs"}

    # Dictionary create event path.
    client2 = PLClient(create={"room_version": "10", "creator": "@dict:hs"})
    p2 = make_pl_plugin(client2)
    assert run(p2._get_create_info(ROOM)) == {
        "creators": frozenset(),
        "legacy_creator": "@dict:hs",
    }

    # Cache eviction once the cap is hit.
    p3 = make_pl_plugin(PLClient(create={"room_version": "10", "creator": "@c:hs"}))
    p3._CREATE_CACHE_MAX = 1
    run(p3._get_create_info(ROOM))
    run(p3._get_create_info(OTHER))
    assert list(p3._create_cache) == [OTHER]


def test_get_user_pl_creator_cache_and_v12_creator_paths():
    create = {"room_version": "12", "additional_creators": [USER]}
    v12_room = "!v12roomid"

    class ApiClient(PLClient):
        def __init__(self):
            super().__init__(create=create, pl={"users": {}})
            self.requests = []
            self.api = SimpleNamespace(request=self._request)

        async def _request(self, method, path):
            self.requests.append(path)
            if "/event/" in path:
                return {"type": "m.room.create", "sender": "@owner:hs"}
            return []

    client = ApiClient()
    p = make_pl_plugin(client)
    assert run(p._get_user_pl(v12_room, USER)) == PL_ROOM_CREATOR
    assert run(p._get_user_pl(v12_room, "@owner:hs")) == PL_ROOM_CREATOR
    assert p._create_cache[v12_room]["creators"] == frozenset({"@owner:hs", USER})


def test_membership_to_str_handles_broken_str():
    class Broken:
        def __str__(self):
            raise RuntimeError("no str")

    p = make_plugin()
    assert p._membership_to_str(Broken()) is None
    assert p._membership_to_str(Membership.LEAVE) == "leave"


def test_avatar_locks_pruned_when_full():
    from tests.test_avatars import AvatarDB, AvatarHTTP, AvatarResponse, FakeClient, make_avatar_plugin

    client = FakeClient()
    http = AvatarHTTP(AvatarResponse())
    db = AvatarDB()
    p = make_avatar_plugin(client=client, http=http, db=db)
    p._validate_avatar_url = lambda url: asyncio.sleep(0, result=True)
    p._avatar_locks = {f"old{i}": asyncio.Lock() for i in range(2000)}
    assert run(p._resolve_avatar_url("https://example.com/new.png")) == "mxc://hs/upload1"
    assert "old0" not in p._avatar_locks
