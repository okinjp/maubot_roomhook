"""Shared fakes for webhook delivery tests."""

import logging

from jinja2.sandbox import SandboxedEnvironment

from plugin.bot import RoomWebhooksPlugin


class FakeDB:
    def __init__(self):
        self.rows = []

    async def fetchrow(self, query, *args):
        if "avatar_cache" in query and "COUNT" in query:
            return {"c": 0}
        if "avatar_cache" in query:
            return None
        return None

    async def execute(self, query, *args):
        self.rows.append((query, args))


class FakeClient:
    def __init__(self):
        self.sent = []
        self.uploads = []
        self.fail_send = False
        self.fail_upload = False

    async def send_message(self, room_id, content):
        if self.fail_send:
            raise RuntimeError("send failed")
        self.sent.append((room_id, content))
        return f"$event{len(self.sent)}"

    async def upload_media(self, data, mime_type=None, filename=None):
        if self.fail_upload:
            raise RuntimeError("upload failed")
        self.uploads.append((data, mime_type, filename))
        return f"mxc://hs/upload{len(self.uploads)}"


def make_plugin(*, client=None, allow_html=False, message_format="markdown"):
    p = RoomWebhooksPlugin.__new__(RoomWebhooksPlugin)
    p.client = client or FakeClient()
    p.log = logging.getLogger("test")
    p.database = FakeDB()
    p.http = None
    p._avatar_cache = {}
    p._avatar_locks = {}
    p._media_cache = {}
    p._media_locks = {}
    p._tpl_cache = {}
    p.jinja = SandboxedEnvironment(autoescape=True)
    p.config = {
        "message_format": message_format,
        "message_type": "m.notice",
        "allow_html_format": allow_html,
        "max_chunks_per_message": 10,
        "max_body_bytes": 1048576,
        "fetch_remote_media": True,
        "remote_media_max_bytes": 5242880,
        "remote_media_max_width": 4096,
        "remote_media_max_height": 4096,
        "remote_media_display_max_width": 480,
        "remote_media_display_max_height": 640,
    }
    return p


def make_row(**kw):
    base = {
        "room_id": "!room:hs",
        "name": "hook",
        "revoked": False,
        "fmt": None,
        "msgtype": None,
        "msg_tpl": None,
        "raw": False,
        "label": None,
        "displayname": None,
        "avatar_url": None,
        "profile_mode": "static",
        "profile_prefix_fallback": True,
        "parser": "auto",
    }
    base.update(kw)
    return base
