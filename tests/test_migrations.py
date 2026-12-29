"""Tests for database schema migrations."""

import aiosqlite
import pytest
from mautrix.util.async_db import Scheme

from plugin.bot import PluginConfig, RoomWebhooksPlugin
from plugin.migrations import (
    _add_column,
    upgrade_table,
    upgrade_v1,
    upgrade_v2,
    upgrade_v3,
    upgrade_v4,
    upgrade_v5,
    upgrade_v6,
    upgrade_v7,
    upgrade_v8,
    upgrade_v9,
    upgrade_v10,
)

pytestmark = pytest.mark.asyncio

ALL_UPGRADES = (
    upgrade_v1,
    upgrade_v2,
    upgrade_v3,
    upgrade_v4,
    upgrade_v5,
    upgrade_v6,
    upgrade_v7,
    upgrade_v8,
    upgrade_v9,
    upgrade_v10,
)

EXPECTED_ROOM_HOOK_COLUMNS = {
    "room_id",
    "name",
    "token_hash",
    "revoked",
    "created_by",
    "created_ts",
    "rotation",
    "last_token_event_id",
    "fmt",
    "msgtype",
    "msg_tpl",
    "parser",
    "raw",
    "label",
    "displayname",
    "avatar_url",
    "profile_mode",
    "profile_prefix_fallback",
    "last_token_room_id",
}


async def _rows(conn, query, args=()):
    cursor = await conn.execute(query, args)
    rows = await cursor.fetchall()
    await cursor.close()
    return rows


async def test_sqlite_schema_applies_v1_to_v10():
    async with aiosqlite.connect(":memory:") as conn:
        conn.row_factory = aiosqlite.Row
        for upgrade in ALL_UPGRADES:
            await upgrade(conn, Scheme.SQLITE)

        columns = {
            row["name"] for row in await _rows(conn, "PRAGMA table_info(room_hooks)")
        }
        assert EXPECTED_ROOM_HOOK_COLUMNS <= columns

        indexes = {
            row["name"]
            for row in await _rows(
                conn,
                "SELECT name FROM sqlite_master WHERE type='index'",
            )
        }
        assert {"idx_room_hooks_token_hash", "idx_room_hooks_room_id"} <= indexes

        avatar_columns = {
            row["name"] for row in await _rows(conn, "PRAGMA table_info(avatar_cache)")
        }
        assert avatar_columns == {"url_hash", "mxc_url", "created_ts"}

        media_columns = {
            row["name"] for row in await _rows(conn, "PRAGMA table_info(media_cache)")
        }
        assert media_columns == {
            "url_hash", "mxc_url", "width", "height", "content_type",
            "content_hash", "created_ts",
        }
        dedupe_columns = {
            row["name"] for row in await _rows(conn, "PRAGMA table_info(webhook_dedupe)")
        }
        assert dedupe_columns == {"dedupe_key", "created_ts"}
        assert "idx_webhook_dedupe_created_ts" in indexes

        # Defaults are usable after all migrations.
        await conn.execute(
            "INSERT INTO room_hooks (room_id, name, token_hash, created_by, created_ts) "
            "VALUES ('!r:hs', 'hook', 'hash', '@u:hs', 1)"
        )
        await conn.commit()
        row = (await _rows(conn, "SELECT * FROM room_hooks"))[0]
        assert row["revoked"] == 0
        assert row["rotation"] == 1
        assert row["parser"] == "auto"
        assert row["raw"] == 0
        assert row["profile_mode"] == "static"
        assert row["profile_prefix_fallback"] == 1


async def test_sqlite_add_column_is_idempotent_but_reraises_other_errors():
    async with aiosqlite.connect(":memory:") as conn:
        await upgrade_v1(conn, Scheme.SQLITE)
        # Re-running each add-column migration is tolerated on SQLite.
        for upgrade in (upgrade_v3, upgrade_v4, upgrade_v5, upgrade_v7):
            await upgrade(conn, Scheme.SQLITE)
            await upgrade(conn, Scheme.SQLITE)

        class BrokenConn:
            async def execute(self, query):
                raise RuntimeError("syntax error")

        with pytest.raises(RuntimeError, match="syntax error"):
            await _add_column(BrokenConn(), Scheme.SQLITE, "room_hooks", "x TEXT")


async def test_add_column_postgres_uses_if_not_exists():
    queries = []

    class FakeConn:
        async def execute(self, query):
            queries.append(query)

    await _add_column(FakeConn(), Scheme.POSTGRES, "room_hooks", "x TEXT")
    assert queries == ["ALTER TABLE room_hooks ADD COLUMN IF NOT EXISTS x TEXT"]


async def test_v1_postgres_sql_uses_boolean_defaults_and_avatar_table():
    queries = []

    class FakeConn:
        async def execute(self, query):
            queries.append(query)

    await upgrade_v1(FakeConn(), Scheme.POSTGRES)
    assert "revoked BOOLEAN NOT NULL DEFAULT FALSE" in queries[0]
    await upgrade_v8(FakeConn(), Scheme.POSTGRES)
    assert "CREATE TABLE IF NOT EXISTS avatar_cache" in queries[-1]
    await upgrade_v9(FakeConn(), Scheme.POSTGRES)
    assert any("CREATE TABLE IF NOT EXISTS media_cache" in q for q in queries)
    assert any("idx_media_cache_content_hash" in q for q in queries)
    await upgrade_v10(FakeConn(), Scheme.POSTGRES)
    assert any("CREATE TABLE IF NOT EXISTS webhook_dedupe" in q for q in queries)
    assert any("idx_webhook_dedupe_created_ts" in q for q in queries)


async def test_v3_and_v5_postgres_use_boolean_columns():
    queries = []

    class FakeConn:
        async def execute(self, query):
            queries.append(query)

    conn = FakeConn()
    await upgrade_v3(conn, Scheme.POSTGRES)
    await upgrade_v5(conn, Scheme.POSTGRES)
    joined = "\n".join(queries)
    assert "raw BOOLEAN DEFAULT FALSE" in joined
    assert "profile_prefix_fallback BOOLEAN DEFAULT TRUE" in joined
    assert "IF NOT EXISTS" in joined


async def test_upgrade_table_registration_and_plugin_hooks():
    # v1..v8 are registered in order in the shared upgrade table.
    assert upgrade_table.upgrades is not None
    assert len(upgrade_table.upgrades) >= 10
    assert RoomWebhooksPlugin.get_db_upgrade_table() is upgrade_table
    assert RoomWebhooksPlugin.get_config_class() is PluginConfig
