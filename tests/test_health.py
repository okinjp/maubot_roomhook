"""Tests for the public /health endpoint and its checks/cache."""

import asyncio
import json
from types import SimpleNamespace

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import plugin.bot as botmod
from tests.helpers import FakeClient, make_plugin


class HealthDB:
    def __init__(self, *, fail=False, delay=0.0):
        self.fail = fail
        self.delay = delay
        self.calls = []

    async def fetchrow(self, query, *args):
        self.calls.append((query, args))
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail:
            raise RuntimeError("db down")
        return {"ok": 1}

    async def execute(self, query, *args):
        pass


class HealthClient(FakeClient):
    def __init__(self, *, fail=False, delay=0.0):
        super().__init__()
        self.whoami_fail = fail
        self.whoami_delay = delay
        self.whoami_calls = 0

    async def whoami(self):
        self.whoami_calls += 1
        if self.whoami_delay:
            await asyncio.sleep(self.whoami_delay)
        if self.whoami_fail:
            raise RuntimeError("matrix down")
        return SimpleNamespace(user_id="@bot:hs")


def run(coro):
    return asyncio.run(coro)


def make_health_plugin(*, db=None, client=None):
    p = make_plugin(client=client or HealthClient())
    p.database = db or HealthDB()
    p.webapp_url = "https://hooks.example/"
    p.config.update({
        "health_enabled": True,
        "health_cache_seconds": 5,
        "health_matrix_timeout": 3,
    })
    return p


def call(p):
    return run(p.handle_health(SimpleNamespace()))


def test_health_ok_response_shape_and_headers():
    db = HealthDB()
    client = HealthClient()
    p = make_health_plugin(db=db, client=client)
    resp = call(p)
    assert resp.status == 200
    assert resp.content_type == "application/json"
    assert resp.headers.get("Cache-Control") == "no-store"
    data = json.loads(resp.text)
    assert data == {
        "status": "ok",
        "checks": {"plugin": "ok", "database": "ok", "matrix": "ok"},
    }
    assert db.calls and db.calls[0][0] == "SELECT 1"
    assert client.whoami_calls == 1
    assert "token" not in resp.text.lower() and "password" not in resp.text.lower()


def test_health_reports_database_failure():
    p = make_health_plugin(db=HealthDB(fail=True))
    resp = call(p)
    assert resp.status == 503
    data = json.loads(resp.text)
    assert data == {
        "status": "error",
        "checks": {"plugin": "ok", "database": "error", "matrix": "ok"},
    }


def test_health_reports_matrix_failure_and_timeout():
    p = make_health_plugin(client=HealthClient(fail=True))
    resp = call(p)
    assert resp.status == 503
    assert json.loads(resp.text)["checks"] == {
        "plugin": "ok", "database": "ok", "matrix": "error"
    }

    p2 = make_health_plugin(client=HealthClient(delay=0.2))
    p2.config["health_matrix_timeout"] = 0.05
    resp2 = call(p2)
    assert resp2.status == 503
    assert json.loads(resp2.text)["checks"]["matrix"] == "error"


def test_health_cache_reuses_result_until_expiry(monkeypatch):
    now = {"t": 100.0}
    monkeypatch.setattr(botmod.time, "monotonic", lambda: now["t"])
    db = HealthDB()
    client = HealthClient()
    p = make_health_plugin(db=db, client=client)
    p.config["health_cache_seconds"] = 5
    assert call(p).status == 200
    assert call(p).status == 200
    assert len(db.calls) == 1
    assert client.whoami_calls == 1
    now["t"] = 104.9
    call(p)
    assert client.whoami_calls == 1
    now["t"] = 105.1
    call(p)
    assert client.whoami_calls == 2


def test_health_cache_disabled_calls_each_time(monkeypatch):
    now = {"t": 100.0}
    monkeypatch.setattr(botmod.time, "monotonic", lambda: now["t"])
    db = HealthDB()
    client = HealthClient()
    p = make_health_plugin(db=db, client=client)
    p.config["health_cache_seconds"] = 0
    call(p)
    now["t"] = 100.1
    call(p)
    assert client.whoami_calls == 2


def test_health_concurrent_requests_share_one_check():
    db = HealthDB(delay=0.05)
    client = HealthClient(delay=0.05)
    p = make_health_plugin(db=db, client=client)

    async def two():
        return await asyncio.gather(p.handle_health(object()), p.handle_health(object()))

    r1, r2 = run(two())
    assert r1.status == 200 and r2.status == 200
    assert client.whoami_calls == 1
    assert len(db.calls) == 1


def test_health_disabled_returns_404_without_checks():
    db = HealthDB()
    client = HealthClient()
    p = make_health_plugin(db=db, client=client)
    p.config["health_enabled"] = False
    resp = call(p)
    assert resp.status == 404
    assert resp.text == "not_found"
    assert db.calls == [] and client.whoami_calls == 0


def test_health_route_is_public_and_does_not_break_guide():
    p = make_health_plugin()
    p.client.mxid = "@bot:hs"

    async def main():
        app = web.Application()
        for key in dir(type(p)):
            handler = getattr(type(p), key)
            for method, path, kwargs in getattr(handler, "__mb_web_handler__", []):
                app.router.add_route(method, path, getattr(p, key), **kwargs)
        async with TestClient(TestServer(app)) as client:
            health = await client.get("/health")
            guide = await client.get("/")
            return health.status, await health.text(), guide.status

    status, text, guide_status = run(main())
    assert status == 200
    assert json.loads(text)["status"] == "ok"
    assert guide_status == 200
