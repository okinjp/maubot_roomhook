"""Tests for webhook management commands and related plugin hooks."""

import logging
import re
from types import SimpleNamespace

import aiosqlite
import pytest
import pytest_asyncio
from jinja2.sandbox import SandboxedEnvironment
from mautrix.types import (
    EventType,
    MemberStateEventContent,
    Membership,
    MessageType,
    StateEvent,
)
from mautrix.util.async_db import Scheme

import plugin.bot as botmod
from plugin.bot import RoomWebhooksPlugin, sha256_hex
from plugin.migrations import (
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

ROOM = "!room:hs"
OTHER = "!other:hs"
USER = "@user:hs"
BOT = "@bot:hs"
TOKEN = "fixed-token-123"


class SQLiteDB:
    """Wrap aiosqlite with the asyncpg-style `$1` placeholders used by the bot."""

    def __init__(self, conn):
        self.conn = conn

    @staticmethod
    def _translate(query, args):
        order = [int(n) for n in re.findall(r"\$(\d+)", query)]
        q = re.sub(r"\$(\d+)", "?", query)
        if order:
            args = [args[i - 1] for i in order]
        return q, list(args)

    async def execute(self, query, *args):
        q, vals = self._translate(query, args)
        cur = await self.conn.execute(q, vals)
        await self.conn.commit()
        await cur.close()

    async def fetchrow(self, query, *args):
        q, vals = self._translate(query, args)
        cur = await self.conn.execute(q, vals)
        row = await cur.fetchone()
        await cur.close()
        return dict(row) if row is not None else None

    async def fetch(self, query, *args):
        q, vals = self._translate(query, args)
        cur = await self.conn.execute(q, vals)
        rows = await cur.fetchall()
        await cur.close()
        return [dict(row) for row in rows]


class CommandClient:
    def __init__(self):
        self.mxid = BOT
        self.messages = []
        self.notices = []
        self.markdowns = []
        self.redactions = []
        self.aliases = {}
        self.left = []
        self.fail_redact = False
        self.fail_leave = False
        self._counter = 0

    def _next_id(self):
        self._counter += 1
        return f"$sent{self._counter}"

    async def send_message(self, room_id, content):
        self.messages.append((room_id, content))
        return self._next_id()

    async def send_notice(self, room_id, text):
        self.notices.append((room_id, text))
        return self._next_id()

    async def send_markdown(self, room_id, text, msgtype="m.notice"):
        self.markdowns.append((room_id, text, msgtype))
        return self._next_id()

    async def redact(self, room_id, event_id, reason=None):
        if self.fail_redact:
            raise RuntimeError("redact failed")
        self.redactions.append((room_id, event_id, reason))

    async def resolve_room_alias(self, alias):
        value = self.aliases.get(str(alias))
        if isinstance(value, Exception):
            raise value
        return value

    async def leave_room(self, room_id):
        if self.fail_leave:
            raise RuntimeError("leave failed")
        self.left.append(room_id)


@pytest_asyncio.fixture
async def db():
    async with aiosqlite.connect(":memory:") as conn:
        conn.row_factory = aiosqlite.Row
        for upgrade in (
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
        ):
            await upgrade(conn, Scheme.SQLITE)
        await conn.commit()
        yield SQLiteDB(conn)


def make_plugin(db, *, client=None, config=None):
    p = RoomWebhooksPlugin.__new__(RoomWebhooksPlugin)
    p.client = client or CommandClient()
    p.log = logging.getLogger("test")
    p.database = db
    p.webapp_url = "https://hooks.example/"
    p.http = None
    p._tpl_cache = {}
    p._rate = {}
    p._create_cache = {}
    p._avatar_cache = {}
    p._avatar_locks = {}
    p.jinja = SandboxedEnvironment(autoescape=True)
    p.config = {
        "adminlist": [USER],
        "restrict_admin_to_local": True,
        "restrict_commands_to_local": True,
        "local_homeserver_domain": "hs",
        "pl_required": 50,
        "allow_html_format": False,
        "message_format": "markdown",
        "message_type": "m.notice",
        "max_chunks_per_message": 10,
        "max_body_bytes": 1048576,
        "allowed_methods": ["POST"],
        "rate_limit_per_minute": 0,
        "rate_limit_burst": 0,
        "room_rate_limit_per_minute": 0,
        "room_rate_limit_burst": 0,
    }
    if config:
        p.config.update(config)
    return p


def evt(sender=USER, room=ROOM):
    return SimpleNamespace(
        sender=sender,
        room_id=room,
        event_id="$cmd",
        client=SimpleNamespace(mxid=BOT),
        content=SimpleNamespace(msgtype=MessageType.TEXT),
    )


async def call(p, name, event, *args):
    handler = getattr(type(p), name)
    return await handler.__mb_func__(p, event, *args)


async def seed_hook(
    db,
    *,
    room=ROOM,
    name="hook",
    revoked=False,
    token_hash="oldhash",
    label=None,
    displayname=None,
    avatar_url="",
    profile_mode="static",
    prefix=True,
    last_token_event_id=None,
    last_token_room_id=None,
    fmt=None,
    msgtype=None,
    msg_tpl=None,
    raw=False,
    rotation=1,
):
    await db.execute(
        """
        INSERT INTO room_hooks (
            room_id, name, token_hash, revoked, created_by, created_ts,
            rotation, last_token_event_id, last_token_room_id, fmt, msgtype,
            msg_tpl, raw, label, displayname, avatar_url, profile_mode,
            profile_prefix_fallback
        ) VALUES (
            $1, $2, $3, $4, $5, 1, $6, $7, $8, $9, $10, $11, $12, $13,
            $14, $15, $16, $17
        )
        """,
        room, name, token_hash, bool(revoked), USER, rotation,
        last_token_event_id, last_token_room_id, fmt, msgtype, msg_tpl,
        bool(raw), label, displayname, avatar_url, profile_mode, bool(prefix),
    )


async def get_hook(db, room=ROOM, name="hook"):
    return await db.fetchrow(
        "SELECT * FROM room_hooks WHERE room_id=$1 AND name=$2", room, name
    )


def last_reply(p):
    return p.client.messages[-1][1].body


def last_markdown(p):
    return p.client.markdowns[-1][1]


# ---- simple commands ----

async def test_roomid_and_url_commands():
    p = make_plugin(None)
    await call(p, "cmd_roomid", evt())
    assert last_reply(p) == f"`{ROOM}`"
    await call(p, "cmd_url", evt())
    assert "https://hooks.example/send" in last_reply(p)
    assert "https://hooks.example/<token>" in last_reply(p)
    assert "/hook/" not in last_reply(p)


async def test_webhook_help_and_local_restriction():
    p = make_plugin(None)
    await call(p, "webhook_help", evt(sender="@remote:elsewhere"))
    assert "Only local users" in last_reply(p)
    assert p.client.markdowns == []
    p.client.messages.clear()

    await call(p, "webhook_help", evt())
    assert "Per-room webhooks" in p.client.markdowns[-1][1]

    delegated = []

    async def fake_help(event):
        delegated.append(event)

    p.webhook_help = fake_help
    await call(p, "webhook", evt(sender="@remote:elsewhere"))
    assert delegated == []
    await call(p, "webhook", evt())
    assert len(delegated) == 1
    p.webhook_help = getattr(type(p), "webhook_help")

    p.config["restrict_commands_to_local"] = False
    await call(p, "webhook_help", evt(sender="@remote:elsewhere"))
    assert len(p.client.markdowns) == 2


async def test_webhook_list_empty_and_populated(db):
    p = make_plugin(db)
    await call(p, "webhook_list", evt())
    assert "No hooks here yet" in last_reply(p)

    await seed_hook(db, name="alpha")
    await seed_hook(db, name="beta", revoked=True)
    p.client.messages.clear()
    await call(p, "webhook_list", evt())
    md = last_markdown(p)
    assert "alpha" in md and "active" in md
    assert "beta" in md and "revoked" in md


async def test_webhook_list_target_room_read_access(db):
    p = make_plugin(db)
    p.config["adminlist"] = []
    await seed_hook(db, room=OTHER, name="remotehook")

    async def not_member(room_id, user):
        return "leave"

    p._get_membership = not_member
    await call(p, "webhook_list", evt(), OTHER)
    assert f"You must be a member of `{OTHER}`" in last_reply(p)

    p.config["adminlist"] = [USER]
    await call(p, "webhook_list", evt(), OTHER)
    assert "remotehook" in last_markdown(p)


# ---- add ----

async def test_webhook_add_creates_hook_and_posts_token_notice(db, monkeypatch):
    monkeypatch.setattr(botmod.secrets, "token_urlsafe", lambda n: TOKEN)
    p = make_plugin(db)
    await call(p, "webhook_add", evt(), "deploy")

    row = await get_hook(db, name="deploy")
    assert row["token_hash"] == sha256_hex(TOKEN)
    assert row["revoked"] == 0
    assert row["label"] == "deploy"
    assert row["displayname"] == "deploy"
    assert row["profile_mode"] == "static"
    assert row["profile_prefix_fallback"] == 1

    md = last_markdown(p)
    assert TOKEN in md
    assert "https://hooks.example/" + TOKEN in md
    assert "https://hooks.example/hook/" not in md
    assert "https://hooks.example/send" in md
    assert row["last_token_event_id"] == "$sent1"
    assert row["last_token_room_id"] == ROOM


async def test_webhook_add_rejects_bad_names_and_existing_hooks(db, monkeypatch):
    monkeypatch.setattr(botmod.secrets, "token_urlsafe", lambda n: TOKEN)
    p = make_plugin(db)
    await call(p, "webhook_add", evt(), "")
    assert "Usage:" in last_reply(p)
    await call(p, "webhook_add", evt(), ROOM)
    assert "Usage:" in last_reply(p)
    await call(p, "webhook_add", evt(), "bad/name")
    assert "Invalid name" in last_reply(p)

    await seed_hook(db, name="deploy", token_hash="keep-me")
    await call(p, "webhook_add", evt(), "deploy")
    assert "Hook already exists" in last_reply(p)
    assert (await get_hook(db, name="deploy"))["token_hash"] == "keep-me"


async def test_webhook_add_recreates_revoked_hook_and_resets_settings(db, monkeypatch):
    monkeypatch.setattr(botmod.secrets, "token_urlsafe", lambda n: TOKEN)
    p = make_plugin(db)
    await seed_hook(
        db,
        name="deploy",
        revoked=True,
        token_hash="old",
        label="oldlabel",
        displayname="Old DN",
        profile_mode="email_from",
        prefix=False,
        fmt="markdown",
        msgtype="m.text",
        msg_tpl="tpl",
        raw=True,
        rotation=7,
    )
    await call(p, "webhook_add", evt(), "deploy")
    row = await get_hook(db, name="deploy")
    assert row["token_hash"] == sha256_hex(TOKEN)
    assert row["revoked"] == 0
    assert row["rotation"] == 1
    assert row["fmt"] is None
    assert row["msgtype"] is None
    assert row["msg_tpl"] is None
    assert row["raw"] == 0
    assert row["label"] == "oldlabel"
    assert row["displayname"] == "Old DN"
    assert row["profile_mode"] == "email_from"
    assert row["profile_prefix_fallback"] == 0


# ---- save ----

async def test_webhook_save_redacts_last_token_message(db):
    p = make_plugin(db)
    await seed_hook(
        db,
        name="deploy",
        last_token_event_id="$tok",
        last_token_room_id=OTHER,
    )
    await call(p, "webhook_save", evt(), "deploy")
    assert p.client.redactions == [(OTHER, "$tok", "Hide token")]
    assert "Stored" in last_reply(p)
    row = await get_hook(db, name="deploy")
    assert row["last_token_event_id"] is None
    assert row["last_token_room_id"] is None


async def test_webhook_save_missing_and_redact_failure(db):
    p = make_plugin(db)
    await call(p, "webhook_save", evt(), "")
    assert "Usage:" in last_reply(p)
    await call(p, "webhook_save", evt(), "nope")
    assert "No token message found" in last_reply(p)

    await seed_hook(
        db,
        name="deploy",
        last_token_event_id="$tok",
        last_token_room_id=ROOM,
    )
    p.client.fail_redact = True
    await call(p, "webhook_save", evt(), "deploy")
    assert "redaction failed" in last_reply(p)
    assert (await get_hook(db, name="deploy"))["last_token_event_id"] is None


# ---- rotate ----

async def test_webhook_rotate_updates_token_and_notice(db, monkeypatch):
    monkeypatch.setattr(botmod.secrets, "token_urlsafe", lambda n: TOKEN)
    p = make_plugin(db)
    await seed_hook(db, name="deploy", rotation=2, token_hash="old")
    await call(p, "webhook_rotate", evt(), "deploy")
    row = await get_hook(db, name="deploy")
    assert row["token_hash"] == sha256_hex(TOKEN)
    assert row["rotation"] == 3
    assert row["last_token_event_id"] == "$sent1"
    md = last_markdown(p)
    assert TOKEN in md
    assert "https://hooks.example/" + TOKEN in md
    assert "https://hooks.example/hook/" not in md
    assert "Webhook のトークンを再発行しました: `deploy`" in md
    assert "Webhook を追加しました" not in md
    assert "!webhook help" in md
    assert "Web版ガイド" in md


async def test_webhook_rotate_errors(db):
    p = make_plugin(db)
    await call(p, "webhook_rotate", evt(), "")
    assert "Usage:" in last_reply(p)
    await call(p, "webhook_rotate", evt(), "nope")
    assert "No active hook" in last_reply(p)
    await seed_hook(db, name="off", revoked=True)
    await call(p, "webhook_rotate", evt(), "off")
    assert "No active hook" in last_reply(p)


# ---- revoke / show / delete ----

async def test_webhook_revoke_states(db):
    p = make_plugin(db)
    await call(p, "webhook_revoke", evt(), "")
    assert "Usage:" in last_reply(p)
    await call(p, "webhook_revoke", evt(), "nope")
    assert "No such hook" in last_reply(p)
    await seed_hook(db, name="deploy")
    await call(p, "webhook_revoke", evt(), "deploy")
    assert "disabled" in last_reply(p)
    assert (await get_hook(db, name="deploy"))["revoked"] == 1
    await call(p, "webhook_revoke", evt(), "deploy")
    assert "already disabled" in last_reply(p)


async def test_webhook_show_states(db):
    p = make_plugin(db)
    await call(p, "webhook_show", evt(), "")
    assert "Usage:" in last_reply(p)
    await call(p, "webhook_show", evt(), "nope")
    assert "No active hook" in last_reply(p)
    await seed_hook(db, name="deploy")
    await call(p, "webhook_show", evt(), "deploy")
    md = last_markdown(p)
    assert "deploy" in md
    assert "Parser: `auto`" in md
    assert "https://hooks.example/send" in md
    assert "https://hooks.example/<token>" in md
    assert "https://hooks.example/hook/" not in md
    await seed_hook(db, name="off", revoked=True)
    await call(p, "webhook_show", evt(), "off")
    assert "No active hook" in last_reply(p)


async def test_webhook_delete_states(db):
    p = make_plugin(db)
    await call(p, "webhook_delete", evt(), "")
    assert "Usage:" in last_reply(p)
    await call(p, "webhook_delete", evt(), "nope")
    assert "No such hook" in last_reply(p)
    await seed_hook(db, name="deploy")
    await call(p, "webhook_delete", evt(), "deploy")
    assert "Deleted hook" in last_reply(p)
    assert await get_hook(db, name="deploy") is None


# ---- set ----

async def test_webhook_set_updates_and_validates(db):
    p = make_plugin(db)
    await call(p, "webhook_set", evt(), None)
    assert "Usage:" in last_reply(p)
    await call(p, "webhook_set", evt(), "deploy fmt")
    assert "Usage:" in last_reply(p)
    await call(p, "webhook_set", evt(), "nope fmt markdown")
    assert "No active hook" in last_reply(p)

    await seed_hook(db, name="deploy")
    await call(p, "webhook_set", evt(), "deploy fmt plaintext")
    assert "Updated" in last_reply(p)
    assert (await get_hook(db, name="deploy"))["fmt"] == "plaintext"

    await call(p, "webhook_set", evt(), "deploy type m.text")
    assert (await get_hook(db, name="deploy"))["msgtype"] == "m.text"

    await call(p, "webhook_set", evt(), "deploy raw on")
    assert (await get_hook(db, name="deploy"))["raw"] == 1
    await call(p, "webhook_set", evt(), "deploy raw 0")
    assert (await get_hook(db, name="deploy"))["raw"] == 0

    await call(p, "webhook_set", evt(), "deploy fmt nope")
    assert "Invalid fmt" in last_reply(p)
    await call(p, "webhook_set", evt(), "deploy type nope")
    assert "Invalid type" in last_reply(p)
    await call(p, "webhook_set", evt(), "deploy raw maybe")
    assert "Invalid raw" in last_reply(p)
    await call(p, "webhook_set", evt(), "deploy parser github")
    assert (await get_hook(db, name="deploy"))["parser"] == "github"
    await call(p, "webhook_set", evt(), "deploy parser auto")
    assert (await get_hook(db, name="deploy"))["parser"] == "auto"
    await call(p, "webhook_set", evt(), "deploy parser slack")
    assert (await get_hook(db, name="deploy"))["parser"] == "slack"
    await call(p, "webhook_set", evt(), "deploy parser jira")
    assert (await get_hook(db, name="deploy"))["parser"] == "jira"
    await call(p, "webhook_set", evt(), "deploy parser other")
    assert "Invalid parser" in last_reply(p)
    await call(p, "webhook_set", evt(), "deploy unknown x")
    assert "Unknown setting" in last_reply(p)

    await seed_hook(db, name="off", revoked=True)
    await call(p, "webhook_set", evt(), "off fmt markdown")
    assert "No active hook" in last_reply(p)


# ---- template ----

async def test_webhook_tpl_reset_and_message(db):
    p = make_plugin(db)
    await call(p, "webhook_tpl", evt(), None)
    assert "Usage:" in last_reply(p)
    await call(p, "webhook_tpl", evt(), "deploy")
    assert "Usage:" in last_reply(p)
    await call(p, "webhook_tpl", evt(), "nope message\nhi")
    assert "No active hook" in last_reply(p)

    await seed_hook(db, name="deploy", msg_tpl="old")
    await call(p, "webhook_tpl", evt(), "deploy reset")
    assert "cleared" in last_reply(p)
    assert (await get_hook(db, name="deploy"))["msg_tpl"] is None

    await call(p, "webhook_tpl", evt(), "deploy message\n{{ data.message }}")
    assert "saved" in last_reply(p)
    assert (await get_hook(db, name="deploy"))["msg_tpl"] == "{{ data.message }}"

    await call(p, "webhook_tpl", evt(), "deploy message")
    assert "Usage:" in last_reply(p)
    await call(p, "webhook_tpl", evt(), "deploy wat")
    assert "Usage:" in last_reply(p)
    await call(p, "webhook_tpl", evt(), "deploy message\n{{ broken")
    assert "Template error" in last_reply(p)
    assert (await get_hook(db, name="deploy"))["msg_tpl"] == "{{ data.message }}"


# ---- profile commands ----

async def test_webhook_profile_root_and_show(db):
    p = make_plugin(db)
    await call(p, "webhook_profile_root", evt())
    assert "Usage:" in last_reply(p)

    await call(p, "webhook_profile_show", evt(), "")
    assert "Usage:" in last_reply(p)
    await call(p, "webhook_profile_show", evt(), "nope")
    assert "No such hook" in last_reply(p)

    await seed_hook(
        db,
        name="deploy",
        label="lbl",
        displayname="Deploy Bot",
        avatar_url="mxc://hs/avatar",
        profile_mode="email_from",
        prefix=False,
    )
    await call(p, "webhook_profile_show", evt(), "deploy")
    md = last_markdown(p)
    assert "Deploy Bot" in md
    assert "mxc://hs/avatar" in md
    assert "email_from" in md
    assert "prefix_fallback: **off**" in md


async def test_webhook_profile_set_reset_mode_prefix(db):
    p = make_plugin(db)
    await call(p, "webhook_profile_set", evt(), "deploy")
    assert "Usage:" in last_reply(p)
    await call(p, "webhook_profile_set", evt(), "deploy Name https://bad")
    assert "avatar must start with mxc://" in last_reply(p)

    await seed_hook(db, name="deploy", label="lbl", displayname="Old", avatar_url="mxc://old")
    await call(p, "webhook_profile_set", evt(), "deploy NewName mxc://hs/new")
    row = await get_hook(db, name="deploy")
    assert row["displayname"] == "NewName"
    assert row["avatar_url"] == "mxc://hs/new"

    await call(p, "webhook_profile_reset", evt(), "")
    assert "Usage:" in last_reply(p)
    await call(p, "webhook_profile_reset", evt(), "nope")
    assert "No such hook" in last_reply(p)
    await call(p, "webhook_profile_reset", evt(), "deploy")
    row = await get_hook(db, name="deploy")
    assert row["displayname"] == "lbl"
    assert row["avatar_url"] == ""

    await call(p, "webhook_profile_mode", evt(), "deploy")
    assert "Usage:" in last_reply(p)
    await call(p, "webhook_profile_mode", evt(), "deploy bogus")
    assert "Invalid mode" in last_reply(p)
    await call(p, "webhook_profile_mode", evt(), "deploy email_from")
    assert (await get_hook(db, name="deploy"))["profile_mode"] == "email_from"

    await call(p, "webhook_profile_prefix", evt(), "deploy")
    assert "Usage:" in last_reply(p)
    await call(p, "webhook_profile_prefix", evt(), "deploy maybe")
    assert "Invalid value" in last_reply(p)
    await call(p, "webhook_profile_prefix", evt(), "deploy off")
    assert (await get_hook(db, name="deploy"))["profile_prefix_fallback"] == 0
    await call(p, "webhook_profile_prefix", evt(), "deploy true")
    assert (await get_hook(db, name="deploy"))["profile_prefix_fallback"] == 1


# ---- perms diagnostics ----

async def test_webhook_perms_reports_access():
    p = make_plugin(None)

    async def member(room_id, user):
        return "join"

    async def pl(room_id, user):
        return 60

    p._get_membership = member
    p._get_user_pl = pl
    await call(p, "_webhook_perms", evt(), OTHER)
    md = last_markdown(p)
    assert "- Read access (target): **ALLOWED**" in md
    assert "- Mutate access (target): **ALLOWED**" in md

    async def user_left(room_id, user):
        return "join" if user == BOT else "leave"

    p._get_membership = user_left
    p.config["adminlist"] = []
    await call(p, "_webhook_perms", evt(), OTHER)
    md = last_markdown(p)
    assert "- Read access (target): **DENIED**" in md
    assert "- Mutate access (target): **DENIED**" in md


async def test_webhook_perms_remote_sender_blocked_when_restricted():
    p = make_plugin(None)
    await call(p, "_webhook_perms", evt(sender="@remote:elsewhere"), OTHER)
    assert "Only local users" in last_reply(p)


# ---- tombstone ----

async def test_tombstone_moves_hooks_and_leaves_old_room(db):
    p = make_plugin(db)
    await seed_hook(db, room=ROOM, name="deploy")
    event = SimpleNamespace(
        room_id=ROOM, content=SimpleNamespace(replacement_room=OTHER)
    )
    await p.tombstone(event)
    assert await get_hook(db, room=ROOM, name="deploy") is None
    assert await get_hook(db, room=OTHER, name="deploy") is not None
    assert p.client.left == [ROOM]
    assert any("Room was upgraded" in text for _, text in p.client.notices)
    assert any(text.startswith("Done.") for _, text in p.client.notices)


async def test_tombstone_noop_and_failure_paths(db):
    p = make_plugin(db)
    event = SimpleNamespace(room_id=ROOM, content=SimpleNamespace(replacement_room=None))
    await p.tombstone(event)
    assert p.client.notices == []

    await seed_hook(db, room=ROOM, name="deploy")
    event = SimpleNamespace(room_id=ROOM, content=SimpleNamespace(replacement_room=OTHER))

    async def boom(query, *args):
        raise RuntimeError("db failed")

    p.database.execute = boom
    await p.tombstone(event)
    assert any("Failed to move webhooks" in text for _, text in p.client.notices)
    assert p.client.left == []


# ---- target / access helpers ----

async def test_resolve_target_room_and_peel_target():
    p = make_plugin(None)
    event = evt()
    assert await p._resolve_target_room(event, None) == ROOM
    assert await p._resolve_target_room(event, "  !x:hs ") == "!x:hs"

    p.client.aliases["#alias:hs"] = SimpleNamespace(room_id=OTHER)
    assert await p._resolve_target_room(event, "#alias:hs") == OTHER
    p.client.aliases["#dict:hs"] = {"room_id": OTHER}
    assert await p._resolve_target_room(event, "#dict:hs") == OTHER

    p.client.aliases["#bad:hs"] = RuntimeError("alias failed")
    assert await p._resolve_target_room(event, "#bad:hs") is None
    assert "Failed to resolve room alias" in last_reply(p)

    assert await p._resolve_target_room(event, "not-a-room") is None
    assert "Room target must be" in last_reply(p)

    parts = ["name", OTHER]
    assert p._maybe_peel_target(parts) == (["name"], OTHER)
    assert p._maybe_peel_target([]) == ([], None)


async def test_check_read_access_and_local_command_guard():
    p = make_plugin(None)
    assert await p._check_read_access(evt(), ROOM) is True
    p.config["adminlist"] = [USER]
    assert await p._check_read_access(evt(), OTHER) is True

    p.config["adminlist"] = []
    calls = []

    async def member(room_id, user):
        calls.append((room_id, user))
        return "join" if room_id == OTHER else "leave"

    p._get_membership = member
    assert await p._check_read_access(evt(), OTHER) is True
    assert calls == [(OTHER, USER)]
    assert await p._check_read_access(evt(), "!denied:hs") is False
    assert "You must be a member" in last_reply(p)

    p.config["restrict_commands_to_local"] = True
    assert await p._require_local_cmd(evt()) is True
    assert await p._require_local_cmd(evt(sender="@remote:elsewhere")) is False
    assert "Only local users" in last_reply(p)
    p.config["restrict_commands_to_local"] = False
    assert await p._require_local_cmd(evt(sender="@remote:elsewhere")) is True


async def test_membership_shapes():
    p = make_plugin(None)

    assert p._membership_to_str(None) is None
    assert p._membership_to_str(Membership.JOIN) == "join"
    assert p._membership_to_str("INVITE") == "invite"

    state_obj = StateEvent(
        type=EventType.ROOM_MEMBER,
        room_id=ROOM,
        event_id="$e",
        sender=USER,
        timestamp=1,
        state_key=USER,
        content=MemberStateEventContent(membership=Membership.JOIN),
    )
    state_dict = StateEvent(
        type=EventType.ROOM_MEMBER,
        room_id=ROOM,
        event_id="$e",
        sender=USER,
        timestamp=1,
        state_key=USER,
        content={"membership": "invite"},
    )

    class FakeClient:
        def __init__(self, value=None, exc=None):
            self.value = value
            self.exc = exc

        async def get_state_event(self, room_id, event_type, state_key=""):
            if self.exc:
                raise self.exc
            return self.value

    cases = [
        (MemberStateEventContent(membership=Membership.BAN), "ban"),
        (state_obj, "join"),
        (state_dict, "invite"),
        ({"content": {"membership": "leave"}}, "leave"),
        ({"membership": "join"}, "join"),
        (None, None),
    ]
    for value, expected in cases:
        p.client = FakeClient(value=value)
        assert await p._get_membership(ROOM, USER) == expected

    p.client = FakeClient(exc=RuntimeError("fetch failed"))
    assert await p._get_membership(ROOM, USER) is None


async def test_start_initializes_state_and_template_cache(monkeypatch):
    p = RoomWebhooksPlugin.__new__(RoomWebhooksPlugin)
    calls = []

    class FakeConfig:
        def load_and_update(self):
            calls.append("loaded")

    p.config = FakeConfig()
    p.webapp_url = "https://hooks.example/"
    p.log = logging.getLogger("test")
    await p.start()
    assert calls == ["loaded"]
    assert isinstance(p.jinja, SandboxedEnvironment)
    assert p._tpl_cache == {}
    assert p._rate == {}
    assert p._create_cache == {}
    assert p._avatar_cache == {}
    assert p._avatar_locks == {}

    t1 = p._get_template("hello {{ x }}")
    t2 = p._get_template("hello {{ x }}")
    assert t1 is t2
    for i in range(130):
        p._get_template(f"template {i}")
    assert len(p._tpl_cache) <= 128


# ---- guard and error paths ----

@pytest.mark.parametrize(
    "name,args",
    [
        ("webhook_list", (None,)),
        ("webhook_add", ("deploy #bad:hs",)),
        ("webhook_save", ("deploy #bad:hs",)),
        ("webhook_rotate", ("deploy #bad:hs",)),
        ("webhook_revoke", ("deploy #bad:hs",)),
        ("webhook_show", ("deploy #bad:hs",)),
        ("webhook_delete", ("deploy #bad:hs",)),
        ("webhook_set", ("deploy fmt markdown #bad:hs",)),
        ("webhook_tpl", ("deploy reset #bad:hs",)),
        ("webhook_profile_show", ("deploy #bad:hs",)),
        ("webhook_profile_set", ("deploy NewName #bad:hs",)),
        ("webhook_profile_reset", ("deploy #bad:hs",)),
        ("webhook_profile_mode", ("deploy email_from #bad:hs",)),
        ("webhook_profile_prefix", ("deploy on #bad:hs",)),
        ("_webhook_perms", ("#bad:hs",)),
    ],
)
async def test_commands_stop_when_target_resolution_fails(db, name, args):
    p = make_plugin(db)

    async def no_target(event, target):
        return None

    p._resolve_target_room = no_target
    await call(p, name, evt(), *args)
    assert p.client.messages == []
    assert p.client.markdowns == []
    assert p.client.notices == []


async def test_commands_stop_when_admin_or_read_check_fails(db):
    p = make_plugin(db)

    async def resolved(event, target):
        return OTHER

    async def denied(event, room):
        return False

    p._resolve_target_room = resolved
    p._check_admin_here = denied
    p._check_read_access = denied

    admin_cases = [
        ("webhook_add", ("deploy",)),
        ("webhook_save", ("deploy",)),
        ("webhook_rotate", ("deploy",)),
        ("webhook_revoke", ("deploy",)),
        ("webhook_delete", ("deploy",)),
        ("webhook_set", ("deploy fmt markdown",)),
        ("webhook_tpl", ("deploy reset",)),
        ("webhook_profile_set", ("deploy NewName",)),
        ("webhook_profile_reset", ("deploy",)),
        ("webhook_profile_mode", ("deploy email_from",)),
        ("webhook_profile_prefix", ("deploy on",)),
    ]
    for name, args in admin_cases:
        await call(p, name, evt(), *args)
    for name, args in [
        ("webhook_list", (None,)),
        ("webhook_show", ("deploy",)),
        ("webhook_profile_show", ("deploy",)),
    ]:
        await call(p, name, evt(), *args)

    assert p.client.messages == []
    assert p.client.markdowns == []
    assert p.client.notices == []


async def test_local_only_commands_block_remote_sender():
    p = make_plugin(None)
    remote = evt(sender="@remote:elsewhere")
    calls = [
        ("webhook_list", remote, (None,)),
        ("webhook_show", remote, ("deploy",)),
        ("webhook_profile_root", remote, ()),
        ("webhook_profile_show", remote, ("deploy",)),
        ("_webhook_perms", remote, (None,)),
    ]
    for name, event, args in calls:
        await call(p, name, event, *args)
    assert len(p.client.messages) == len(calls)
    assert all("Only local users" in content.body for _, content in p.client.messages)


async def test_reply_markdown_and_notice_helpers():
    p = make_plugin(None)
    await p._reply(evt(), "**bold**", markdown=True)
    content = p.client.messages[-1][1]
    assert content.formatted_body is not None
    assert "<strong>bold</strong>" in content.formatted_body

    await p._notice(ROOM, "plain notice")
    assert p.client.notices[-1] == (ROOM, "plain notice")


async def test_webhook_move_wrapper_reports_usage_on_empty_args():
    p = make_plugin(None)
    await call(p, "webhook_move", evt(), "")
    assert "Usage:" in last_reply(p)


async def test_tombstone_ignores_leave_failure(db):
    p = make_plugin(db)
    await seed_hook(db, room=ROOM, name="deploy")
    p.client.fail_leave = True
    event = SimpleNamespace(
        room_id=ROOM, content=SimpleNamespace(replacement_room=OTHER)
    )
    await p.tombstone(event)
    assert await get_hook(db, room=OTHER, name="deploy") is not None
    assert any(text.startswith("Done.") for _, text in p.client.notices)


async def test_webhook_add_message_is_japanese_without_app_guides(db, monkeypatch):
    monkeypatch.setattr(botmod.secrets, "token_urlsafe", lambda n: TOKEN)
    p = make_plugin(db)
    await call(p, "webhook_add", evt(), "deploy github")
    row = await get_hook(db, name="deploy")
    assert row["parser"] == "github"
    md = last_markdown(p)
    assert "Webhook を追加しました: `deploy`" in md
    assert "トークン（一度だけ表示）" in md
    assert "!webhook save deploy" in md
    assert "Authorization: Bearer " + TOKEN in md
    assert "https://hooks.example/" + TOKEN in md
    assert "**パーサー:** `github`" in md
    assert "設定例: `!webhook set deploy parser discord|slack|github|jira|openwebui|generic|auto`" in md
    assert "!webhook help" in md
    assert "Web版ガイド" in md
    assert "https://hooks.example/" in md
    assert "GitHub Payload URL" not in md
    assert "X-GitHub-Event" not in md
    assert "App URLs" not in md

    p2 = make_plugin(db)
    await call(p2, "webhook_add", evt(), "slackhook slack")
    md2 = last_markdown(p2)
    assert "**パーサー:** `slack`" in md2
    assert "Slack Incoming Webhook URL" not in md2
    assert "200 ok" not in md2

    p3 = make_plugin(db)
    await call(p3, "webhook_add", evt(), "jirahook jira")
    md3 = last_markdown(p3)
    assert "**パーサー:** `jira`" in md3
    assert "Jira Cloud Webhook URL" not in md3

    p4 = make_plugin(db)
    await call(p4, "webhook_add", evt(), "discordhook discord")
    md4 = last_markdown(p4)
    assert "**パーサー:** `discord`" in md4
    assert "Discord-compatible URL" not in md4
    assert "?wait=true" not in md4

    p5 = make_plugin(db)
    await call(p5, "webhook_add", evt(), "autohook")
    md5 = last_markdown(p5)
    assert "**パーサー:** `auto`" in md5
    assert "App URLs (path token)" not in md5
    assert "Discord-compatible" not in md5
    assert "Slack Incoming Webhook URL" not in md5
    assert "GitHub Payload URL" not in md5
    assert "Jira Cloud Webhook URL" not in md5

    p6 = make_plugin(db)
    await call(p6, "webhook_add", evt(), "badhook bogus")
    assert "Invalid parser" in last_reply(p6)

async def test_webhook_add_parser_with_target_room_and_existing_row(db, monkeypatch):
    monkeypatch.setattr(botmod.secrets, "token_urlsafe", lambda n: TOKEN)
    p = make_plugin(db)

    async def member(room_id, user):
        return "join" if room_id == OTHER else "leave"

    p._get_membership = member
    await call(p, "webhook_add", evt(), f"remote github {OTHER}")
    row = await get_hook(db, room=OTHER, name="remote")
    assert row["parser"] == "github"
    assert "**パーサー:** `github`" in last_markdown(p)
    assert "GitHub Payload URL" not in last_markdown(p)

    # Recreating a revoked hook without parser keeps the stored parser.
    await call(p, "webhook_revoke", evt(), f"remote {OTHER}")
    await call(p, "webhook_add", evt(), f"remote {OTHER}")
    row = await get_hook(db, room=OTHER, name="remote")
    assert row["parser"] == "github"
    assert "**パーサー:** `github`" in last_markdown(p)
    assert "GitHub Payload URL" not in last_markdown(p)


async def test_webhook_help_is_concise_quick_guide():
    p = make_plugin(None)
    await call(p, "webhook_help", evt())
    md = p.client.markdowns[-1][1]
    assert "Per-room webhooks — クイックガイド" in md
    assert "!webhook add <name> [parser]" in md
    assert "!webhook save <name>" in md
    assert "Discord / Slack / GitHub / Jira / Open WebUI / 汎用" in md
    assert "https://hooks.example/send" in md
    assert "https://hooks.example/<token>" in md
    assert "https://hooks.example/" in md
    assert "!webhook set <name> <key> <value>" in md
    assert "  - `fmt`: `markdown` | `html` | `plaintext`" in md
    assert "  - `type`: `m.text` | `m.notice`" in md
    assert "  - `raw`: `on` | `off`" in md
    assert "  - `parser`: `auto` | `generic` | `discord` | `slack` | `github` | `jira` | `openwebui`" in md
    assert "- ボット: `@bot:hs`" in md
