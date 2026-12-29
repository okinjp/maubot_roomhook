"""Tests for multipart/form-data attachments."""

import asyncio

from mautrix.types import MessageType

from plugin.bot import parse_multipart_payload, sanitize_filename
from tests.helpers import FakeClient, make_plugin, make_row

BOUNDARY = "----roomhooktestboundary"


def build_multipart(fields=(), files=()):
    chunks = []
    for name, value in fields:
        chunks.append(
            f"--{BOUNDARY}\r\n"
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
            f"{value}\r\n".encode("utf-8")
        )
    for name, filename, ctype, data in files:
        chunks.append(
            (
                f"--{BOUNDARY}\r\n"
                f'Content-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'
                f"Content-Type: {ctype}\r\n\r\n"
            ).encode("utf-8")
            + data
            + b"\r\n"
        )
    chunks.append(f"--{BOUNDARY}--\r\n".encode("utf-8"))
    return b"".join(chunks), f"multipart/form-data; boundary={BOUNDARY}"


class FakeContent:
    def __init__(self, data):
        self.data = data

    async def iter_chunked(self, size):
        for i in range(0, len(self.data), size):
            yield self.data[i : i + size]


class FakeRequest:
    def __init__(self, body, content_type):
        self.headers = {"Content-Type": content_type}
        self.content_length = len(body)
        self.content = FakeContent(body)
        self._body = body

    async def read(self):
        return self._body


def deliver(p, data, **row_kw):
    return asyncio.run(p._render_and_send(make_row(**row_kw), data))


def test_parse_multipart_payload_json_and_files():
    body, ctype = build_multipart(
        fields=[("payload_json", '{"content": "chart ready", "username": "CI"}')],
        files=[
            ("files[0]", "chart.png", "image/png", b"\x89PNG\r\n\x1a\nDATA"),
            ("files[1]", "report.txt", "text/plain", b"hello"),
        ],
    )
    data = parse_multipart_payload(body, ctype)
    assert data["content"] == "chart ready"
    assert data["username"] == "CI"
    assert len(data["_files"]) == 2
    assert data["_files"][0]["filename"] == "chart.png"
    assert data["_files"][0]["content_type"] == "image/png"
    assert data["_files"][0]["data"] == b"\x89PNG\r\n\x1a\nDATA"
    assert data["_files"][1]["filename"] == "report.txt"
    assert data["_files"][1]["data"] == b"hello"


def test_parse_multipart_without_payload_json():
    body, ctype = build_multipart(
        fields=[("message", "hello from form")],
        files=[("upload", "a.bin", "application/octet-stream", b"\x00\x01")],
    )
    data = parse_multipart_payload(body, ctype)
    assert data["message"] == "hello from form"
    assert data["_files"][0]["filename"] == "a.bin"


def test_parse_body_dispatches_multipart():
    p = make_plugin()
    body, ctype = build_multipart(
        fields=[("message", "hi")],
        files=[("files[0]", "a.txt", "text/plain", b"abc")],
    )
    data = asyncio.run(p._parse_body(FakeRequest(body, ctype)))
    assert data["message"] == "hi"
    assert data["_files"][0]["data"] == b"abc"


def test_invalid_multipart_falls_back_to_text():
    p = make_plugin()
    data = asyncio.run(
        p._parse_body(FakeRequest(b"not really multipart", "multipart/form-data; boundary=x"))
    )
    assert data["message"] == "not really multipart"
    assert data["_parse_error"] == "invalid_multipart"


def test_sanitize_filename():
    assert sanitize_filename("../../evil.png") == "evil.png"
    assert sanitize_filename("C:\\temp\\a.txt") == "a.txt"
    assert sanitize_filename("bad\x00name\n.txt") == "badname.txt"
    assert sanitize_filename("") == "attachment"
    assert sanitize_filename("..") == "attachment"


def test_image_attachment_is_uploaded_and_sent_as_media_event():
    client = FakeClient()
    p = make_plugin(client=client)
    data = {
        "content": "Chart:",
        "_files": [
            {"filename": "chart.png", "content_type": "image/png", "data": b"\x89PNGDATA"}
        ],
    }
    result = deliver(p, data)
    assert result[0] is True and result[1] is None
    assert len(client.sent) == 2
    text_content = client.sent[0][1]
    assert "Chart:" in text_content.body
    media_content = client.sent[1][1]
    assert media_content.msgtype == MessageType.IMAGE
    assert media_content.body == "chart.png"
    assert media_content.url == "mxc://hs/upload1"
    assert media_content.info.mimetype == "image/png"
    assert media_content.info.size == len(b"\x89PNGDATA")
    assert media_content["com.beeper.per_message_profile"]["id"] == "hook"
    assert client.uploads == [(b"\x89PNGDATA", "image/png", "chart.png")]


def test_generic_audio_video_attachments_choose_msgtype():
    client = FakeClient()
    p = make_plugin(client=client)
    files = [
        {"filename": "a.bin", "content_type": "application/octet-stream", "data": b"\x00"},
        {"filename": "b.mp3", "content_type": "audio/mpeg", "data": b"ID3"},
        {"filename": "c.mp4", "content_type": "video/mp4", "data": b"ftyp"},
    ]
    result = deliver(p, {"_files": files})
    assert result[0] is True
    assert [c[1].msgtype for c in client.sent] == [
        MessageType.FILE,
        MessageType.AUDIO,
        MessageType.VIDEO,
    ]
    # Attachments-only payload must not produce the raw JSON fallback.
    assert all("Data received" not in c[1].body for c in client.sent)


def test_attachment_only_payload_without_content():
    client = FakeClient()
    p = make_plugin(client=client)
    result = deliver(
        p,
        {"_files": [{"filename": "doc.pdf", "content_type": "application/pdf", "data": b"%PDF"}]},
    )
    assert result[0] is True
    assert len(client.sent) == 1
    assert client.sent[0][1].msgtype == MessageType.FILE


def test_upload_failure_reports_send_failed():
    client = FakeClient()
    client.fail_upload = True
    p = make_plugin(client=client)
    result = deliver(
        p,
        {"_files": [{"filename": "a.png", "content_type": "image/png", "data": b"x"}]},
    )
    assert result[0] is False
    assert result[1] == "send_failed"


def test_raw_mode_strips_binary_file_data_from_json_text():
    client = FakeClient()
    p = make_plugin(client=client)
    data = {
        "content": "raw test",
        "_files": [{"filename": "a.bin", "content_type": "application/octet-stream", "data": b"\x00\x01"}],
    }
    result = deliver(p, data, raw=True)
    assert result[0] is True
    text_body = client.sent[0][1].formatted_body
    assert "a.bin" in text_body
    assert "\\u0000" not in text_body
    assert len(client.sent) == 2
