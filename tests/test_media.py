"""Tests for remote card image fetching, Matrix media upload and dedupe."""

import asyncio
import hashlib
import logging

import pytest

import plugin.bot as botmod
from plugin.bot import (
    MEDIA_CACHE_MAX,
    RoomWebhooksPlugin,
    _embed_image_token,
    _restore_embed_images,
    parse_image_dimensions,
    strip_embed_markers,
)
from plugin.payloads import Card
from tests.helpers import FakeClient, make_plugin, make_row

ROOM = "!room:hs"
URL = "https://example.com/pic.png"


def run(coro):
    return asyncio.run(coro)


def png_bytes(width=1000, height=500):
    return (
        b"\x89PNG\r\n\x1a\n"
        + (13).to_bytes(4, "big")
        + b"IHDR"
        + width.to_bytes(4, "big")
        + height.to_bytes(4, "big")
        + b"\x08\x02\x00\x00\x00\x00\x00\x00\x00"
    )


def jpeg_bytes(width=64, height=32):
    return (
        b"\xff\xd8\xff\xc0\x00\x11\x08"
        + height.to_bytes(2, "big")
        + width.to_bytes(2, "big")
        + b"\x03\x01\x11\x00\x00\x00"
        + b"\x00" * 16
    )


def webp_vp8x_bytes(width=300, height=200):
    payload = b"VP8X" + (10).to_bytes(4, "little") + b"\x00\x00\x00\x00" + (
        width - 1
    ).to_bytes(3, "little") + (height - 1).to_bytes(3, "little")
    return b"RIFF" + (len(payload) + 4).to_bytes(4, "little") + b"WEBP" + payload


class MediaDB:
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
        if "content_hash=$1" in query:
            for row in self.cache.values():
                if row.get("content_hash") == args[0]:
                    return dict(row)
            return None
        if "FROM media_cache" in query:
            row = self.cache.get(args[0])
            if row:
                return dict(row)
        return None

    async def execute(self, query, *args):
        if self.execute_error:
            raise RuntimeError("db execute failed")
        self.executed.append((query, args))
        if "INSERT INTO media_cache" in query:
            self.cache[args[0]] = {
                "url_hash": args[0],
                "mxc_url": args[1],
                "width": args[2],
                "height": args[3],
                "content_type": args[4],
                "content_hash": args[5],
                "created_ts": args[6],
            }


class MediaContent:
    def __init__(self, chunks):
        self.chunks = chunks

    async def iter_chunked(self, size):
        for chunk in self.chunks:
            yield chunk


class MediaResponse:
    def __init__(
        self,
        *,
        status=200,
        body=None,
        chunks=None,
        content_type="image/png",
        content_length="auto",
    ):
        if body is None:
            body = png_bytes()
        self.status = status
        self.headers = {} if content_type is None else {"Content-Type": content_type}
        if content_length == "auto":
            content_length = len(body) if chunks is None else sum(len(c) for c in chunks)
        self.content_length = content_length
        self.content = MediaContent(chunks if chunks is not None else [body])

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class MediaHTTP:
    def __init__(self, response=None, *, error=None):
        self.response = response or MediaResponse()
        self.error = error
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if self.error:
            raise self.error
        return self.response


def make_media_plugin(*, http=None, db=None, client=None, fetch_remote_media=True):
    p = make_plugin(client=client or FakeClient())
    p.log = logging.getLogger("test")
    p.database = db or MediaDB()
    p.http = http or MediaHTTP()
    p._media_cache = {}
    p._media_locks = {}
    p.config["fetch_remote_media"] = fetch_remote_media

    async def allow(url):
        return True

    p._validate_avatar_url = allow
    return p


# ---- image dimension parser ----

def test_parse_image_dimensions_png_gif_jpeg_webp():
    assert parse_image_dimensions(png_bytes(640, 480)) == (640, 480)
    gif = b"GIF89a" + (120).to_bytes(2, "little") + (80).to_bytes(2, "little") + b"\x00" * 10
    assert parse_image_dimensions(gif) == (120, 80)
    assert parse_image_dimensions(jpeg_bytes(320, 240)) == (320, 240)
    assert parse_image_dimensions(webp_vp8x_bytes(300, 200)) == (300, 200)
    assert parse_image_dimensions(b"not an image") == (0, 0)
    assert parse_image_dimensions(b"") == (0, 0)
    assert parse_image_dimensions(png_bytes(0, 100)) == (0, 0)
    assert parse_image_dimensions(b"\xff\xd8\xff\xe0\x00\x02") == (0, 0)


# ---- fetch / upload / cache ----

def test_resolve_media_fetches_uploads_and_caches():
    db = MediaDB()
    http = MediaHTTP()
    client = FakeClient()
    p = make_media_plugin(http=http, db=db, client=client)
    first = run(p._resolve_media_url(URL))
    assert first == {
        "mxc": "mxc://hs/upload1",
        "width": 480,
        "height": 240,
        "content_type": "image/png",
    }
    assert len(http.calls) == 1
    assert http.calls[0][0] == URL
    assert client.uploads[0][0] == png_bytes()
    assert client.uploads[0][1] == "image/png"
    assert client.uploads[0][2].startswith("media-")
    assert client.uploads[0][2].endswith(".png")
    assert len(db.cache) == 1
    stored = next(iter(db.cache.values()))
    assert (stored["mxc_url"], stored["width"], stored["height"]) == (
        "mxc://hs/upload1", 1000, 500
    )
    assert stored["content_type"] == "image/png"
    assert stored["content_hash"] == hashlib.sha256(png_bytes()).hexdigest()

    # Second call hits the in-memory cache: no HTTP or upload.
    second = run(p._resolve_media_url(URL))
    assert second == first
    assert len(http.calls) == 1
    assert len(client.uploads) == 1

    # Thumbnail display dimensions are derived without refetching.
    thumb = run(p._resolve_media_url(URL, thumbnail=True))
    assert thumb["width"] == 200 and thumb["height"] == 100
    assert len(http.calls) == 1

    # A new plugin instance can reuse the DB cache.
    client2 = FakeClient()
    http2 = MediaHTTP()
    p2 = make_media_plugin(http=http2, db=db, client=client2)
    cached = run(p2._resolve_media_url(URL))
    assert cached["mxc"] == "mxc://hs/upload1"
    assert http2.calls == []
    assert client2.uploads == []


def test_resolve_media_dedupes_identical_bytes_from_different_urls():
    db = MediaDB()
    http = MediaHTTP()
    client = FakeClient()
    p = make_media_plugin(http=http, db=db, client=client)
    first = run(p._resolve_media_url("https://example.com/a.png"))
    second = run(p._resolve_media_url("https://example.com/b.png"))
    assert first["mxc"] == second["mxc"] == "mxc://hs/upload1"
    assert len(http.calls) == 2
    assert len(client.uploads) == 1
    assert len(db.cache) == 2
    assert {r["content_hash"] for r in db.cache.values()} == {hashlib.sha256(png_bytes()).hexdigest()}


def test_resolve_media_concurrent_calls_deduplicate_by_url():
    db = MediaDB()
    http = MediaHTTP()
    client = FakeClient()
    p = make_media_plugin(http=http, db=db, client=client)

    async def two_calls():
        return await asyncio.gather(p._resolve_media_url(URL), p._resolve_media_url(URL))

    a, b = run(two_calls())
    assert a["mxc"] == b["mxc"] == "mxc://hs/upload1"
    assert len(http.calls) == 1
    assert len(client.uploads) == 1


def test_resolve_media_accepts_existing_mxc_and_disabled_config():
    p = make_media_plugin(fetch_remote_media=False)
    assert run(p._resolve_media_url("mxc://hs/existing")) == {
        "mxc": "mxc://hs/existing",
        "width": 0,
        "height": 0,
        "content_type": "image/*",
    }
    assert run(p._resolve_media_url(URL)) is None
    assert p.http.calls == []
    assert run(p._resolve_media_url("http://example.com/a.png")) is None
    assert run(p._resolve_media_url("")) is None


def test_resolve_media_rejects_validation_failure():
    p = make_media_plugin()

    async def deny(url):
        return False

    p._validate_avatar_url = deny
    assert run(p._resolve_media_url(URL)) is None
    assert p.http.calls == []


@pytest.mark.parametrize(
    "response",
    [
        MediaResponse(status=404),
        MediaResponse(content_type="text/html"),
        MediaResponse(content_type="image/svg+xml"),
        MediaResponse(content_length=10 * 1024 * 1024, content_type="image/png"),
        MediaResponse(chunks=[b"a" * 10], content_length=None, content_type="image/png"),
        MediaResponse(body=b"not-a-png"),
        MediaResponse(body=png_bytes(5000, 100)),
        MediaResponse(body=png_bytes(100, 5000)),
        MediaResponse(body=b""),
    ],
)
def test_resolve_media_rejects_bad_responses(monkeypatch, response):
    p = make_media_plugin(http=MediaHTTP(response))
    p.config["remote_media_max_bytes"] = 4096
    p.config["remote_media_max_width"] = 4096
    p.config["remote_media_max_height"] = 4096
    assert run(p._resolve_media_url(URL)) is None
    assert p.client.uploads == []


def test_resolve_media_handles_http_and_upload_exceptions():
    p = make_media_plugin(http=MediaHTTP(error=RuntimeError("network down")))
    assert run(p._resolve_media_url(URL)) is None

    class BadUploadClient(FakeClient):
        async def upload_media(self, data, mime_type=None, filename=None):
            return "not-mxc"

    p2 = make_media_plugin(client=BadUploadClient())
    assert run(p2._resolve_media_url(URL)) is None


def test_resolve_media_cache_errors_are_ignored():
    db = MediaDB(fetch_error=True, execute_error=True)
    p = make_media_plugin(db=db)
    # fetch_error prevents reading; fetching still succeeds and store is skipped.
    result = run(p._resolve_media_url(URL))
    assert result["mxc"] == "mxc://hs/upload1"
    assert p.http.calls


def test_store_cached_media_prunes_when_over_limit():
    db = MediaDB()
    db.count_override = MEDIA_CACHE_MAX + 100
    p = make_media_plugin(db=db)
    run(p._store_cached_media("h", "mxc://hs/x", 10, 20, "image/png"))
    deletes = [q for q, _ in db.executed if "DELETE FROM media_cache" in q]
    assert len(deletes) == 1
    assert db.executed[-1][1] == (db.count_override - (MEDIA_CACHE_MAX - 500),)


def test_store_cached_media_clears_in_memory_cache_when_full():
    p = make_media_plugin(db=MediaDB())
    p._media_cache = {f"k{i}": {"mxc": "mxc://hs/x"} for i in range(5000)}
    run(p._store_cached_media("new", "mxc://hs/new", 1, 2, "image/png"))
    assert set(p._media_cache) == {"new"}


# ---- render integration ----

def test_render_and_send_fetches_and_inlines_embed_image():
    http = MediaHTTP()
    client = FakeClient()
    p = make_media_plugin(http=http, client=client)
    payload = {
        "embeds": [{
            "title": "Picture card",
            "color": 0x2ECC71,
            "image": {"url": URL},
        }]
    }
    ok, err, info = run(p._render_and_send(make_row(), payload))
    assert ok is True and err is None
    assert len(client.sent) == 1
    content = client.sent[0][1]
    html = content.formatted_body
    assert '<img src="mxc://hs/upload1" alt="Image" width="480" height="240">' in html
    assert 'href="https://example.com/pic.png"' in html
    assert "[Image](https://example.com/pic.png)" in content.body
    assert "MXIMG" not in content.body and "\x01" not in content.body
    assert "mxc://" not in content.body

    # Same URL on the next message reuses the uploaded media.
    ok2, err2, _ = run(p._render_and_send(make_row(), payload))
    assert ok2 is True and err2 is None
    assert len(client.uploads) == 1
    assert client.sent[1][1].formatted_body.count("<img ") == 1


def test_render_and_send_thumbnail_and_max_media_limit():
    http = MediaHTTP(MediaResponse(body=png_bytes(800, 400)))
    client = FakeClient()
    p = make_media_plugin(http=http, client=client)
    payload = {
        "embeds": [
            {"title": f"E{i}", "image": {"url": f"https://example.com/{i}.png"}}
            for i in range(6)
        ] + [{"title": "Thumb", "thumbnail": {"url": "https://example.com/t.png"}}]
    }
    ok, err, _ = run(p._render_and_send(make_row(), payload))
    assert ok is True and err is None
    html = client.sent[0][1].formatted_body
    # At most 4 remote media fetches per message; identical bytes are
    # content-deduplicated to a single Matrix upload.
    assert len(client.uploads) == 1
    assert html.count("<img ") == 4
    assert html.count("rel=\"noreferrer noopener\">Image</a>") == 6
    assert html.count("rel=\"noreferrer noopener\">Thumbnail</a>") == 1

    thumb_payload = {"embeds": [{"title": "T", "thumbnail": {"url": "https://example.com/thumb2.png"}}]}
    ok, err, _ = run(p._render_and_send(make_row(), thumb_payload))
    assert ok is True and err is None
    html2 = client.sent[1][1].formatted_body
    assert '<img src="mxc://hs/upload1" alt="Thumbnail" width="200" height="100">' in html2


def test_render_and_send_media_fetch_disabled_and_plaintext_skips_network():
    http = MediaHTTP()
    p = make_media_plugin(http=http, fetch_remote_media=False)
    payload = {"embeds": [{"title": "Pic", "image": {"url": URL}}]}
    ok, _, _ = run(p._render_and_send(make_row(), payload))
    assert ok is True
    assert p.client.uploads == []
    assert http.calls == []
    assert "<img " not in p.client.sent[0][1].formatted_body
    assert 'href="https://example.com/pic.png"' in p.client.sent[0][1].formatted_body
    assert ">Image</a>" in p.client.sent[0][1].formatted_body

    http2 = MediaHTTP()
    p2 = make_media_plugin(http=http2)
    ok, _, _ = run(p2._render_and_send(make_row(fmt="plaintext"), payload))
    assert ok is True
    assert http2.calls == []
    assert p2.client.uploads == []


def test_prepare_embeds_media_accepts_card_objects_and_malformed_entries():
    p = make_media_plugin()
    card = Card(title="Card", image={"url": URL})
    prepared = run(p._prepare_embeds_media([card, "bad", {"image": "nope"}]))
    assert isinstance(prepared[0], dict)
    assert prepared[1] == "bad"
    assert prepared[2] == {"image": "nope"}
    assert prepared[0]["image"]["_inline_media"]["src"].startswith("mxc://")


def test_embed_image_token_helpers_and_markdown_restore():
    token = _embed_image_token({
        "src": "mxc://hs/img",
        "width": 120,
        "height": 80,
        "alt": 'a"b',
    })
    html = _restore_embed_images(token)
    assert html == '<img src="mxc://hs/img" alt="a&quot;b" width="120" height="80">'
    # Invalid src or malformed token is dropped.
    assert _restore_embed_images(_embed_image_token({"src": "https://bad"})) == ""
    assert _restore_embed_images("\x01MXIMGHEX:zz\x02") == ""
    assert strip_embed_markers(token) == ""
    assert strip_embed_markers(None) == ""


def test_media_uses_defaults_when_config_get_requires_default_value():
    class StrictConfig(dict):
        def get(self, key, default_value):
            return super().get(key, default_value)

    db = MediaDB()
    http = MediaHTTP()
    client = FakeClient()
    p = make_media_plugin(http=http, db=db, client=client)
    p.config = StrictConfig(p.config)
    result = run(p._resolve_media_url(URL))
    assert result["mxc"] == "mxc://hs/upload1"
    assert p.config.get("missing-key", "fallback") == "fallback"
