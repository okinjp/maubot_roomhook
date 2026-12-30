import asyncio, copy, ipaddress, socket, time, json, hashlib, secrets, jinja2, re, html
from jinja2.sandbox import SandboxedEnvironment
from typing import Optional, Dict, Any, Tuple, List
from urllib.parse import parse_qs, quote, urlsplit
from email.utils import parseaddr
from datetime import datetime, timezone
from email.parser import BytesParser
from email import policy as email_policy

from aiohttp.web import Request, Response
from aiohttp import hdrs, ClientTimeout

from maubot import Plugin, PluginWebApp, MessageEvent
from maubot.handlers import command, event, web
from mautrix.types import (
    RoomID, RoomAlias, UserID, EventType, MessageEventContent,
    PowerLevelStateEventContent, StateEvent, TextMessageEventContent, Format,
    MemberStateEventContent, Membership,
    MediaMessageEventContent, MessageType, FileInfo, ImageInfo, AudioInfo, VideoInfo
)
from mautrix.util.config import BaseProxyConfig, ConfigUpdateHelper
from mautrix.errors import MNotFound

from .migrations import upgrade_table
from .payloads import (
    Action, ActionsPart, Card, CardPart, ContainerPart, DividerPart,
    ImagePart, NormalizedMessage, PollPart, TextPart, adapt_github,
    format_bullet_list, resolve_parser,
)
from .discord_adapter import adapt_discord
from .slack_adapter import adapt_slack
from .jira_adapter import adapt_jira
from .openwebui_adapter import adapt_openwebui
from .guide import (
    GUIDE_TITLE, SETTING_VALUES, render_guide_markdown, render_help_markdown,
)

# ---------------- utils ----------------

def sha256_hex(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()

def row_to_dict(row):
    """Normalize a database row (dict, asyncpg.Record, sqlite3.Row) to dict."""
    if row is None:
        return {}
    if isinstance(row, dict):
        return row
    try:
        return {k: row[k] for k in row.keys()}
    except Exception:
        return dict(row)

def now_ms() -> int:
    return int(time.time() * 1000)

def clamp_body(req: Request, max_bytes: int) -> None:
    if max_bytes and req.content_length and req.content_length > max_bytes:
        raise ValueError("payload_too_large")

async def read_body_limited(req: Request, max_bytes: int) -> bytes:
    """Read the request body, enforcing max_bytes even when Content-Length
    is missing or lies. Streams chunks and aborts as soon as the running
    total exceeds the cap."""
    if max_bytes <= 0:
        return await req.read()
    chunks: List[bytes] = []
    total = 0
    async for chunk in req.content.iter_chunked(8192):
        total += len(chunk)
        if total > max_bytes:
            raise ValueError("payload_too_large")
        chunks.append(chunk)
    return b"".join(chunks)

def parse_auth_token(req: Request, allow_query: bool) -> Optional[str]:
    h = req.headers.get(hdrs.AUTHORIZATION)
    if h and " " in h:
        typ, val = h.split(" ", 1)
        if typ.lower() == "bearer":
            return val
    if allow_query:
        tok = req.rel_url.query.get("token")
        if tok:
            return tok
    return None

HOOK_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

# Room version 12+ creators outrank every power level.
PL_ROOM_CREATOR = 1_000_000

def room_version_int(rv: Any) -> int:
    """Numeric room version, or 0 for missing/non-numeric (custom) versions
    so they are treated as pre-v12."""
    try:
        return int(str(rv))
    except (TypeError, ValueError):
        return 0

# Message-field names commonly used by webhook senders, in priority order:
# "message" (generic), "text" (Slack-compatible), "msg" (Uptime Kuma),
# "content" (Discord-compatible), "body" (Apprise, email gateways).
MESSAGE_KEYS = ("message", "text", "msg", "content", "body")

AVATAR_MAX_BYTES = 512 * 1024
AVATAR_CACHE_MAX = 2000
AVATAR_ALLOWED_TYPES = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/webp": "webp",
    "image/gif": "gif",
}

MEDIA_CACHE_MAX = 2000
MEDIA_ALLOWED_TYPES = dict(AVATAR_ALLOWED_TYPES)
DISCORD_CUSTOM_EMOJI_RE = re.compile(
    r"<(?P<anim>a?):(?P<name>[A-Za-z0-9_~+\-]{1,64}):(?P<id>\d{5,30})>"
)

# Internal marker emitted by render_embeds() for an uploaded inline image.
# Both the marker-line filter and the inline token are stripped from the
# plain-text fallback body.
EMBED_IMAGE_TOKEN_RE = re.compile(r"\x01MXIMGHEX:([^\x02]*)\x02")


def parse_image_dimensions(data: bytes) -> Tuple[int, int]:
    """Best-effort width/height parser for PNG, GIF, JPEG and WebP."""
    try:
        if len(data) >= 24 and data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
            w = int.from_bytes(data[16:20], "big")
            h = int.from_bytes(data[20:24], "big")
            return (w, h) if w > 0 and h > 0 else (0, 0)
        if len(data) >= 10 and data[:6] in (b"GIF87a", b"GIF89a"):
            w = int.from_bytes(data[6:8], "little")
            h = int.from_bytes(data[8:10], "little")
            return (w, h) if w > 0 and h > 0 else (0, 0)
        if len(data) >= 4 and data[:2] == b"\xff\xd8":
            i = 2
            sof_markers = {
                0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
                0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF,
            }
            while i + 4 <= len(data):
                if data[i] != 0xFF:
                    i += 1
                    continue
                while i < len(data) and data[i] == 0xFF:
                    i += 1
                if i >= len(data):
                    break
                marker = data[i]
                i += 1
                if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7 or marker == 0x01:
                    continue
                if i + 2 > len(data):
                    break
                seg_len = int.from_bytes(data[i:i + 2], "big")
                if seg_len < 2 or i + seg_len > len(data):
                    break
                if marker in sof_markers and seg_len >= 7:
                    h = int.from_bytes(data[i + 3:i + 5], "big")
                    w = int.from_bytes(data[i + 5:i + 7], "big")
                    return (w, h) if w > 0 and h > 0 else (0, 0)
                i += seg_len
            return (0, 0)
        if len(data) >= 30 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            chunk = data[12:16]
            if chunk == b"VP8X" and len(data) >= 30:
                w = int.from_bytes(data[24:27], "little") + 1
                h = int.from_bytes(data[27:30], "little") + 1
                return (w, h) if w > 0 and h > 0 else (0, 0)
            if chunk == b"VP8 " and len(data) >= 30 and data[23:26] == b"\x9d\x01\x2a":
                w = int.from_bytes(data[26:28], "little") & 0x3FFF
                h = int.from_bytes(data[28:30], "little") & 0x3FFF
                return (w, h) if w > 0 and h > 0 else (0, 0)
            if chunk == b"VP8L" and len(data) >= 25 and data[20] == 0x2F:
                bits = int.from_bytes(data[21:25], "little")
                w = (bits & 0x3FFF) + 1
                h = ((bits >> 14) & 0x3FFF) + 1
                return (w, h) if w > 0 and h > 0 else (0, 0)
    except Exception:
        return (0, 0)
    return (0, 0)


def _embed_image_token(media: Dict[str, Any]) -> str:
    import json as _json
    rec = {
        "src": str(media.get("src") or ""),
        "width": int(media.get("width") or 0),
        "height": int(media.get("height") or 0),
        "alt": str(media.get("alt") or "image")[:256],
    }
    payload = _json.dumps(rec, ensure_ascii=False, separators=(",", ":")).encode("utf-8").hex()
    return f"\x01MXIMGHEX:{payload}\x02"


def _restore_embed_images(text: str) -> str:
    import json as _json

    def repl(m):
        try:
            rec = _json.loads(bytes.fromhex(m.group(1)).decode("utf-8"))
        except Exception:
            return ""
        src = str(rec.get("src") or "")
        if not src.startswith("mxc://") or any(ch.isspace() or ch in '"<>' for ch in src):
            return ""
        try:
            w = max(0, min(int(rec.get("width") or 0), 4096))
            h = max(0, min(int(rec.get("height") or 0), 4096))
        except Exception:
            w = h = 0
        alt = html.escape(str(rec.get("alt") or "image"), quote=True)
        attrs = [f'src="{html.escape(src, quote=True)}"', f'alt="{alt}"']
        if w:
            attrs.append(f'width="{w}"')
        if h:
            attrs.append(f'height="{h}"')
        return "<img " + " ".join(attrs) + ">"

    return EMBED_IMAGE_TOKEN_RE.sub(repl, text)

def extract_message(data: Dict[str, Any]) -> Tuple[Optional[Any], Optional[str]]:
    """Find the human-readable message in a webhook payload.

    Returns (body, title). A payload with only a title (Grafana, Gotify,
    ntfy, Home Assistant style) uses the title as the body."""
    body = None
    for key in MESSAGE_KEYS:
        v = data.get(key)
        if v is not None:
            body = v
            break
    title = data.get("title")
    title = title.strip() if isinstance(title, str) and title.strip() else None
    if body is None and title is not None:
        return title, None
    return body, title

def escape_md(s: str) -> str:
    return re.sub(r'([\\`*_{}\[\]()#+\-!])', r'\\\1', str(s or ""))

def split_chunks(text: str, limit: int = 16000) -> List[str]:
    """Split text into chunks of at most `limit` UTF-8 bytes. Matrix caps
    the whole event at 64 KiB including both body and formatted_body, so
    the per-chunk limit must be well below that and measured in bytes,
    not characters (a character can be up to 4 bytes)."""
    text = text or ""
    if len(text.encode("utf-8")) <= limit:
        return [text]
    chunks: List[str] = []
    rest = text
    while rest:
        head = trim_utf8_bytes(rest, limit)
        if not head:
            # limit smaller than one codepoint; emit it anyway to make progress
            head = rest[0]
        chunks.append(head)
        rest = rest[len(head):]
    return chunks

def trim_utf8_bytes(s: str, limit: int) -> str:
    """Trim string to at most `limit` UTF-8 bytes."""
    s = s or ""
    b = s.encode("utf-8")
    if len(b) <= limit:
        return s
    lo, hi = 0, len(s)
    while lo < hi:
        mid = (lo + hi) // 2
        if len(s[:mid].encode("utf-8")) <= limit:
            lo = mid + 1
        else:
            hi = mid
    return s[: lo - 1]

def parse_email_from(value: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    if not value:
        return None, None
    name, addr = parseaddr(str(value))
    name = name.strip() if name else None
    addr = addr.strip() if addr else None
    return (name or None), (addr or None)

# ---- Discord tokens and timestamp formatting ----

def format_discord_timestamp(raw_ts: Any, style: Optional[str] = None,
                             now: Optional[float] = None) -> str:
    """Format a Discord <t:epoch:style> timestamp in UTC."""
    try:
        epoch = int(str(raw_ts))
    except Exception:
        return f"<t:{raw_ts}:{style or 'f'}>"
    style = style or "f"
    try:
        dt = datetime.fromtimestamp(epoch, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return f"<t:{raw_ts}:{style}>"
    if style == "t":
        return dt.strftime("%H:%M UTC")
    if style == "T":
        return dt.strftime("%H:%M:%S UTC")
    if style == "d":
        return dt.strftime("%Y-%m-%d")
    if style == "D":
        return dt.strftime("%b %d, %Y")
    if style == "F":
        return dt.strftime("%Y-%m-%d %H:%M:%S UTC")
    if style == "R":
        current = time.time() if now is None else now
        delta = epoch - current
        future = delta > 0
        secs = int(abs(delta))
        if secs < 60:
            n, unit = secs, "second"
        elif secs < 3600:
            n, unit = secs // 60, "minute"
        elif secs < 86400:
            n, unit = secs // 3600, "hour"
        else:
            n, unit = secs // 86400, "day"
        text = f"{n} {unit}{'' if n == 1 else 's'}"
        return f"in {text}" if future else f"{text} ago"
    return dt.strftime("%Y-%m-%d %H:%M UTC")


def transform_discord_tokens(text: str, now: Optional[float] = None) -> str:
    """Rewrite Discord-only tokens (<@id>, <:emoji:id>, <t:...>) to text."""
    if not text:
        return text
    # </command:id> -> /command
    text = re.sub(r"</([^:>\s]+):\d+>", r"/\1", text)
    # <@&role> must be checked before the user mention pattern.
    text = re.sub(r"<@&(\d+)>", r"@role(\1)", text)
    text = re.sub(r"<@!?(\d+)>", r"@user(\1)", text)
    text = re.sub(r"<#(\d+)>", r"#channel(\1)", text)
    text = re.sub(r"<a?:([A-Za-z0-9_]+):\d+>", r":\1:", text)

    def _ts(match: "re.Match[str]") -> str:
        return format_discord_timestamp(match.group(1), match.group(2) or "f", now=now)

    text = re.sub(r"<t:(\d+)(?::([tTdDfFR]))?>", _ts, text)
    return text


def format_embed_timestamp(raw: Any) -> str:
    if not isinstance(raw, str) or not raw.strip():
        return ""
    s = raw.strip()
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        dt = dt.astimezone(timezone.utc)
        return dt.strftime("%Y-%m-%d %H:%M UTC")
    except Exception:
        return s


# ---- multipart attachments ----

def sanitize_filename(name: Any) -> str:
    base = re.split(r"[/\\]", str(name or ""))[-1]
    base = re.sub(r"[\x00-\x1f\x7f]", "", base).strip()
    if base in ("", ".", ".."):
        return "attachment"
    return base[:255]


def parse_multipart_payload(raw: bytes, content_type: str) -> Dict[str, Any]:
    """Parse a Discord-style multipart/form-data webhook body."""
    if not content_type:
        raise ValueError("invalid_multipart")
    header = (
        f"Content-Type: {content_type}\r\n"
        f"MIME-Version: 1.0\r\n\r\n"
    ).encode("latin-1", "replace")
    try:
        msg = BytesParser(policy=email_policy.default).parsebytes(header + raw)
    except Exception as e:
        raise ValueError("invalid_multipart") from e
    if not msg.is_multipart():
        raise ValueError("invalid_multipart")

    data: Dict[str, Any] = {}
    payload_json_raw: Optional[str] = None
    files: List[Dict[str, Any]] = []
    for part in msg.iter_parts():
        name = part.get_param("name", header="content-disposition") or ""
        filename = part.get_filename()
        payload = part.get_payload(decode=True) or b""
        part_ctype = (part.get_content_type() or "application/octet-stream").strip().lower()
        if filename is not None or str(name).startswith("files["):
            files.append({
                "filename": sanitize_filename(filename or name or "attachment"),
                "content_type": part_ctype,
                "data": payload,
            })
            continue
        text = payload.decode("utf-8", errors="replace")
        if name == "payload_json":
            payload_json_raw = text
        elif name:
            data[str(name)] = text

    if payload_json_raw is not None:
        try:
            parsed = json.loads(payload_json_raw or "{}")
        except Exception:
            parsed = {
                "message": payload_json_raw,
                "_raw": payload_json_raw,
                "_parse_error": "invalid_payload_json",
            }
        if isinstance(parsed, dict):
            merged = dict(parsed)
            for key, value in data.items():
                merged.setdefault(key, value)
            data = merged
        else:
            data = {
                "message": payload_json_raw,
                "_raw": payload_json_raw,
                "_json": parsed,
            }
    if files:
        data["_files"] = files
    return data


def json_safe_payload(data: Dict[str, Any]) -> Dict[str, Any]:
    """Copy a payload without raw attachment bytes for JSON/template output."""
    out = dict(data)
    files = out.get("_files")
    if isinstance(files, list):
        out["_files"] = [
            {
                "filename": f.get("filename"),
                "content_type": f.get("content_type"),
                "size": len(f.get("data") or b""),
            }
            for f in files
            if isinstance(f, dict)
        ]
    return out


# ---- tiny Markdown → HTML renderer (safe & minimal) ----

MD_BLOCK_TAGS = ("<pre", "<ul", "<ol", "<h1", "<h2", "<h3", "<h4", "<h5", "<h6", "<blockquote", "<small")

def _escape_html(s: str) -> str:
    return html.escape(s, quote=False)

EMBED_CARD_MARKER_LINE_RE = re.compile(
    r"^\s*<!--\s*(?:mx-embed-card(?::#[0-9A-Fa-f]{6})?|/mx-embed-card)\s*-->\s*$"
)
EMBED_COLOR_OPEN_RE = re.compile(r"\x01MXCS:([0-9A-Fa-f]{6})\x02")
EMBED_COLOR_CLOSE = "\x01MXCE\x02"


def _embed_color_hex(color: Any) -> Optional[str]:
    if isinstance(color, bool) or color is None:
        return None
    if isinstance(color, int):
        value = color
    elif isinstance(color, str):
        raw = color.strip()
        if re.fullmatch(r"#[0-9A-Fa-f]{6}", raw):
            return raw.upper()
        try:
            value = int(raw, 10)
        except ValueError:
            return None
    else:
        return None
    if value < 0 or value > 0xFFFFFF:
        return None
    return f"#{value:06X}"


def _embed_color_mark(text: str, color: Optional[str]) -> str:
    if not color:
        return text
    return f"\x01MXCS:{color[1:].upper()}\x02{text}{EMBED_COLOR_CLOSE}"


def strip_embed_markers(text: str) -> str:
    if not text:
        return "" if text is None else str(text)
    s = EMBED_COLOR_OPEN_RE.sub("", str(text)).replace(EMBED_COLOR_CLOSE, "")
    s = EMBED_IMAGE_TOKEN_RE.sub("", s)
    return "\n".join(
        line for line in s.split("\n")
        if not EMBED_CARD_MARKER_LINE_RE.match(line)
    )


_MD_ESCAPE_UNESCAPE_RE = re.compile(r"\\([\\`*_{}\[\]()#+\-!~|>])")


def _unescape_md_text_html(html_text: str) -> str:
    """Turn Markdown backslash escapes back into literal text outside tags/code."""
    parts = re.split(r"(<[^>]+>)", html_text)
    out: List[str] = []
    code_depth = 0
    for part in parts:
        if part.startswith("<") and part.endswith(">"):
            tag = part.lower()
            if tag.startswith("<pre") or tag.startswith("<code"):
                code_depth += 1
            elif tag.startswith("</pre") or tag.startswith("</code"):
                code_depth = max(0, code_depth - 1)
            out.append(part)
        else:
            out.append(part if code_depth else _MD_ESCAPE_UNESCAPE_RE.sub(r"\1", part))
    return "".join(out)


def markdown_to_html(md: str) -> str:
    """
    Minimal and safe Markdown → HTML converter.
    Supported:
      - Headings: # .. ######  → <h1> .. <h6>
      - Fenced code blocks: ```lang?\n...\n``` → <pre><code>...</code></pre>
      - Inline code: `code` → <code>code</code>
      - Emphasis: **bold**, *italic*, ~~strike~~
      - Links: [label](url) (http/https/mailto only)
      - Autolink bare URLs: https://example.com → <a href="...">...</a>
      - Lists: unordered (-, *), ordered (1.)
      - Blockquotes: lines starting with ">"
      - Horizontal rules: lines of --- or *** or ___
      - Paragraphs: blank lines split paragraphs, single newlines → <br>
    Notes:
      - HTML is escaped first to avoid injection; only specific tags are emitted.
      - This is intentionally minimal; it does not support tables, nested lists, or advanced Markdown extensions.
    """
    if md is None:
        return ""
    text = str(md).replace("\r\n", "\n").replace("\r", "\n")

    # Embed card markers and color spans are generated internally by
    # render_embeds(). Hide the markers from HTML escaping and handle the
    # card wrappers line-wise.
    def _hide_embed_marker(m):
        marker = m.group(0).strip()
        if marker.startswith("<!-- /"):
            return "\x00MXEMBEDEND\x00"
        return "\x00MXEMBEDSTART\x00"

    text = re.sub(
        r"(?m)^[ \t]*<!--\s*(?:mx-embed-card(?::#[0-9A-Fa-f]{6})?|/mx-embed-card)\s*-->[ \t]*$",
        _hide_embed_marker,
        text,
    )

    # Discord tokens and multi-line blockquotes (>>>) are rewritten before
    # HTML escaping, so the generic escaping/link logic still protects them.
    text = transform_discord_tokens(text)
    raw_lines = text.split("\n")
    converted_lines = []
    in_multi_bq = False
    for raw_ln in raw_lines:
        lstripped = raw_ln.lstrip()
        if not in_multi_bq and lstripped.startswith(">>>"):
            rest = lstripped[3:]
            if rest.startswith(" "):
                rest = rest[1:]
            in_multi_bq = True
            converted_lines.append("> " + rest if rest else ">")
            continue
        if in_multi_bq:
            converted_lines.append("> " + raw_ln)
            continue
        converted_lines.append(raw_ln)
    text = "\n".join(converted_lines)

    # Discord image syntax -> ordinary link (clients do not render images
    # from formatted_body).
    text = re.sub(
        r"(?<!\\)!\[([^\]]*)\]\((https?://[^)\s]+)\)",
        lambda m: f"[{m.group(1).strip() or 'image'}]({m.group(2)})",
        text,
    )

    # 1) Escape all HTML up front
    text = _escape_html(text)

    # 2) Fenced code blocks: guarded by placeholders
    code_blocks: List[str] = []

    def _codeblock_repl(m):
        code = m.group(2)
        language = (m.group(1) or "").strip().lower()
        cls = ""
        if re.fullmatch(r"[a-z0-9_+-]{1,20}", language):
            cls = f' class="language-{language}"'
        token = f"\x01MXCODEBLK{len(code_blocks)}\x02"
        code_blocks.append(f"<pre><code{cls}>{code}</code></pre>")
        return token

    text = re.sub(
        r"(?m)^```([^\n`]*)\n([\s\S]*?)^```[ \t]*$",
        _codeblock_repl,
        text,
    )

    # 3) Inline code: `code` (not inside fenced blocks anymore). Protect the
    # code spans from emphasis/link transforms until the end.
    code_spans: List[str] = []

    def _inline_code_repl(m):
        token = f"\x01MXCODE{len(code_spans)}\x02"
        code_spans.append(m.group(1))
        return token

    text = re.sub(r"(?<!`)(?<!\\)`([^`\n]+)`(?!`)", _inline_code_repl, text)

    # 4) Emphasis
    text = re.sub(r"(?<!\\)\*\*([^\n*]+)\*\*", r"<strong>\1</strong>", text)  # bold
    text = re.sub(r"(?<!\\)\*([^\n*]+)\*", r"<em>\1</em>", text)              # italic
    text = re.sub(r"(?<!\\)~~([^\n~]+)~~", r"<del>\1</del>", text)            # strike
    text = re.sub(r"(?<!\\)\|\|([^|\n]+)\|\|", r'<span data-mx-spoiler>\1</span>', text)
    text = re.sub(r"(?<!\\)__([^_\n]+)__", r"<u>\1</u>", text)                # underline

    # 5) Links: [label](url) — allow only http/https/mailto
    def _unescape_label(s):
        return re.sub(r"\\([\\`*_{}\[\]()#+\-!~|>])", r"\1", s)

    def _link_repl(m):
        label = _unescape_label(m.group(1))
        url = m.group(2)
        if not re.match(r"^(https?://|mailto:)", url, flags=re.IGNORECASE):
            return label  # do not link if scheme not allowed
        # The text was HTML-escaped already; unescape+escape with quote=True
        # avoids double-escaping & while protecting the href attribute.
        safe_url = html.escape(html.unescape(url), quote=True)
        return f'<a href="{safe_url}" rel="noreferrer noopener">{label}</a>'

    text = re.sub(r"(?<!\\)\[((?:\\.|[^\]])+)\]\(([^)\s]+)\)", _link_repl, text)

    # 6) Autolink bare URLs (simple heuristic, avoid double-linking)
    #    We try not to match inside an existing tag/attribute by excluding quotes/brackets around.
    def _autolink_repl(m):
        url = m.group(0)
        safe_url = html.escape(html.unescape(url), quote=True)
        return f'<a href="{safe_url}" rel="noreferrer noopener">{url}</a>'

    # `>` is excluded so URLs already wrapped in an <a> tag by the markdown
    # link pass (whose label starts right after `>`) are not linked twice;
    # literal `>` from the source text was escaped to &gt; in step 1.
    text = re.sub(
        r"(?<![\"=>\\])\bhttps?://[^\s<>()]+",
        _autolink_repl,
        text,
        flags=re.IGNORECASE,
    )

    # 7) Line-wise processing for headings, lists, blockquotes, and hr.
    #    Plain lines are grouped into paragraphs with explicit <br> between
    #    lines so newlines survive in formatted_body.
    lines = text.split("\n")
    blocks: List[str] = []
    plain_lines: List[str] = []
    bq_lines: List[str] = []
    pre_lines: List[str] = []
    in_pre = False
    in_card = False

    def flush_plain() -> None:
        nonlocal plain_lines
        if plain_lines:
            blocks.append("<p>" + "<br>".join(plain_lines) + "</p>")
            plain_lines = []

    def flush_bq() -> None:
        nonlocal bq_lines
        if bq_lines:
            blocks.append(
                "<blockquote>\n" + "<br>".join(bq_lines) + "\n</blockquote>"
            )
            bq_lines = []

    def list_match(line: str):
        expanded = line.replace("\t", "    ")
        stripped_line = expanded.lstrip(" ")
        indent = len(expanded) - len(stripped_line)
        m_ol = re.match(r"^\d+\.\s+(.*)$", stripped_line)
        if m_ol:
            return (indent, "ol", m_ol.group(1))
        m_ul = re.match(r"^[-*](?:\s+(.*))?$", stripped_line)
        if m_ul:
            return (indent, "ul", m_ul.group(1) or "")
        return None

    def render_list(entries, pos: int, base_indent: int):
        kind = entries[pos][1]
        parts = [f"<{kind}>"]
        while pos < len(entries):
            ind, k, item_text = entries[pos]
            if ind < base_indent:
                break
            if ind == base_indent and k != kind:
                break
            if ind > base_indent:
                nested, pos = render_list(entries, pos, ind)
                if parts[-1].endswith("</li>"):
                    parts[-1] = parts[-1][:-5] + "\n" + nested + "</li>"
                else:
                    parts.append(nested)
                continue
            parts.append(f"<li>{item_text}</li>")
            pos += 1
        parts.append(f"</{kind}>")
        return "\n".join(parts), pos

    idx = 0
    while idx < len(lines):
        ln = lines[idx]
        stripped = ln.strip()

        if in_pre:
            pre_lines.append(ln)
            if "</pre>" in ln:
                blocks.append("\n".join(pre_lines))
                pre_lines = []
                in_pre = False
            idx += 1
            continue

        m_cb = re.match(r"^\x01MXCODEBLK(\d+)\x02$", stripped)
        if m_cb:
            flush_plain()
            flush_bq()
            blocks.append(stripped)
            idx += 1
            continue

        if stripped == "\x00MXEMBEDSTART\x00":
            flush_plain()
            flush_bq()
            if not in_card:
                blocks.append("<blockquote>")
                in_card = True
            idx += 1
            continue
        if stripped == "\x00MXEMBEDEND\x00":
            flush_plain()
            flush_bq()
            if in_card:
                blocks.append("</blockquote>")
                in_card = False
            idx += 1
            continue

        if not stripped:
            flush_plain()
            flush_bq()
            idx += 1
            continue

        if "<pre" in stripped:
            flush_plain()
            flush_bq()
            if "</pre>" in stripped:
                blocks.append(ln)
            else:
                pre_lines = [ln]
                in_pre = True
            idx += 1
            continue

        # Horizontal rule
        if re.match(r"^(\*\s*\*\s*\*|-{3,}|_{3,})\s*$", stripped):
            flush_plain()
            flush_bq()
            blocks.append("<hr>")
            idx += 1
            continue

        # Headings: ^#{1..6} <space> text
        m_h = re.match(r"^\s*(#{1,6})\s+(.+?)\s*$", ln)
        if m_h:
            flush_plain()
            flush_bq()
            level = len(m_h.group(1))
            blocks.append(f"<h{level}>{m_h.group(2)}</h{level}>")
            idx += 1
            continue

        # Blockquote line: leading ">" (escaped to &gt; in step 1)
        m_bq = re.match(r"^\s*(?:>|&gt;)\s?(.*)$", ln)
        if m_bq:
            flush_plain()
            bq_lines.append(m_bq.group(1))
            idx += 1
            continue

        # Discord subtext: -# text
        m_sub = re.match(r"^\s*-#\s+(.*)$", ln)
        if m_sub:
            flush_plain()
            flush_bq()
            blocks.append(f"<small>{m_sub.group(1)}</small>")
            idx += 1
            continue

        # Lists (including nested bullet/ordered lists)
        if list_match(ln) is not None:
            flush_plain()
            flush_bq()
            entries = []
            while idx < len(lines):
                lm = list_match(lines[idx])
                if lm is None:
                    break
                entries.append(lm)
                idx += 1
            pos = 0
            while pos < len(entries):
                base_indent = entries[pos][0]
                list_html, pos = render_list(entries, pos, base_indent)
                blocks.append(list_html)
            continue

        # Plain line
        flush_bq()
        plain_lines.append(ln)
        idx += 1

    flush_plain()
    flush_bq()
    if pre_lines:
        blocks.append("\n".join(pre_lines))
    html_out = "".join(blocks)
    html_out = EMBED_COLOR_OPEN_RE.sub(
        lambda m: f'<span data-mx-color="#{m.group(1).upper()}">',
        html_out,
    )
    html_out = html_out.replace(EMBED_COLOR_CLOSE, "</span>")
    html_out = re.sub(
        r"\x01MXCODEBLK(\d+)\x02",
        lambda m: code_blocks[int(m.group(1))],
        html_out,
    )
    html_out = _unescape_md_text_html(html_out)
    html_out = _restore_embed_images(html_out)
    html_out = re.sub(
        r"\x01MXCODE(\d+)\x02",
        lambda m: f"<code>{code_spans[int(m.group(1))]}</code>",
        html_out,
    )
    return html_out


# ---- Discord embeds / components rendering ----

def _truncate_chars(value: Any, limit: int) -> str:
    s = "" if value is None else str(value)
    if limit > 0 and len(s) > limit:
        return s[: max(0, limit - 1)] + "…"
    return s


def _single_line(value: Any) -> str:
    return re.sub(r"\s+", " ", "" if value is None else str(value)).strip()


def _safe_http_url(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    url = value.strip()
    if not re.match(r"^https?://", url, flags=re.IGNORECASE):
        return ""
    if any(ch.isspace() or ch in '"<>\'' for ch in url):
        return ""
    # Parentheses break the Markdown [label](url) syntax.
    return url.replace("(", "%28").replace(")", "%29")


def _escape_md_label(s: str) -> str:
    # Link labels only need characters that would end the label or trigger
    # another Markdown construct.  Leaving #, - and + alone keeps issue/PR
    # titles readable in both HTML and the plain-text fallback.
    return re.sub(r"([\\`*_{}\[\]()])", r"\\\1", str(s or ""))


def _render_link(label: str, url: str, plain: bool = False) -> str:
    safe = _safe_http_url(url)
    if plain:
        return f"{label} ({safe})" if safe else label
    if not safe:
        return _escape_md_label(label)
    return f"[{_escape_md_label(label)}]({safe})"


def render_embeds(embeds: Any, fmt: str = "markdown") -> str:
    """Render Discord embeds as Markdown/plaintext/HTML."""
    if not isinstance(embeds, list):
        return ""
    plain = fmt == "plaintext"
    blocks: List[str] = []
    for emb in embeds:
        if isinstance(emb, Card):
            emb = emb.to_embed()
        if not isinstance(emb, dict):
            continue
        lines: List[str] = []

        author = emb.get("author")
        if isinstance(author, dict):
            aname = _single_line(_truncate_chars(author.get("name"), 256))
            aurl = _safe_http_url(author.get("url"))
            if aname:
                link = _render_link(aname, aurl, plain)
                atext = link if plain else f"*{link}*"
                aicon = author.get("_inline_media")
                if (not plain and isinstance(aicon, dict)
                        and str(aicon.get("src") or "").startswith("mxc://")):
                    atext = _embed_image_token(aicon) + " " + atext
                lines.append(atext)

        color = _embed_color_hex(emb.get("color")) if not plain else None
        title = _single_line(_truncate_chars(emb.get("title"), 256))
        if title:
            turl = _safe_http_url(emb.get("url"))
            if plain or not color:
                title_md = title
                swatch = ""
            else:
                first_word, sep, rest = title.partition(" ")
                title_md = _embed_color_mark(first_word, color) + (sep + rest if sep else "")
                swatch = _embed_color_mark("■", color) + " "
            tlink = _render_link(title_md, turl, plain)
            lines.append(tlink if plain else f"{swatch}**{tlink}**")

        desc = _truncate_chars(emb.get("description"), 4096).replace("\r\n", "\n").replace("\r", "\n").strip()
        if desc:
            lines.append(desc)

        fields = emb.get("fields")
        if isinstance(fields, list):
            pending_inline: List[str] = []

            def _flush_inline():
                if pending_inline:
                    lines.append(" • ".join(pending_inline))
                    pending_inline.clear()

            for field in fields:
                if not isinstance(field, dict):
                    continue
                fname = _single_line(_truncate_chars(field.get("name"), 256))
                fval = _truncate_chars(field.get("value"), 1024).strip()
                if fname and fval:
                    if plain:
                        lines.append(f"{fname}: {fval}")
                    elif field.get("inline") and "\n" not in fval:
                        pending_inline.append(f"**{escape_md(fname)}**: {fval}")
                    else:
                        _flush_inline()
                        lines.append(f"**{escape_md(fname)}**\n{fval}")
                elif fname:
                    _flush_inline()
                    lines.append(fname if plain else f"**{escape_md(fname)}**")
                elif fval:
                    _flush_inline()
                    lines.append(fval)
            _flush_inline()

        for key, label in (("thumbnail", "Thumbnail"), ("image", "Image"), ("video", "Video")):
            media = emb.get(key)
            if isinstance(media, dict):
                inline = media.get("_inline_media")
                if (not plain and isinstance(inline, dict)
                        and str(inline.get("src") or "").startswith("mxc://")):
                    lines.append(_embed_image_token(inline))
                murl = _safe_http_url(media.get("url"))
                if murl:
                    lines.append(f"{label}: {murl}" if plain else f"[{label}]({murl})")

        provider = emb.get("provider")
        if isinstance(provider, dict):
            pname = _single_line(_truncate_chars(provider.get("name"), 256))
            purl = _safe_http_url(provider.get("url"))
            if pname:
                plink = _render_link(pname, purl, plain)
                lines.append(plink if plain else f"*{plink}*")

        footer = emb.get("footer")
        footer_text = ""
        if isinstance(footer, dict):
            footer_text = _single_line(_truncate_chars(footer.get("text"), 2048))
        ts = format_embed_timestamp(emb.get("timestamp"))
        tail = [part for part in (footer_text, ts) if part]
        if tail:
            joined = " • ".join(tail)
            ftext = joined if plain else f"*{joined}*"
            ficon = footer.get("_inline_media") if isinstance(footer, dict) else None
            if (not plain and isinstance(ficon, dict)
                    and str(ficon.get("src") or "").startswith("mxc://")):
                ftext = _embed_image_token(ficon) + " " + ftext
            lines.append(ftext)

        if lines:
            block = "\n".join(lines)
            if fmt != "plaintext":
                block = (
                    "<!-- mx-embed-card -->\n"
                    f"{block}\n"
                    "<!-- /mx-embed-card -->"
                )
            blocks.append(block)
    md = "\n\n---\n\n".join(blocks)
    if fmt == "html":
        return markdown_to_html(md)
    return md


def render_components(components: Any, fmt: str = "markdown") -> str:
    """Statically render Discord webhook components (buttons/selects)."""
    if not isinstance(components, list):
        return ""
    plain = fmt == "plaintext"
    lines: List[str] = []

    def add_button(btn: Any) -> None:
        if not isinstance(btn, dict):
            return
        label = _single_line(_truncate_chars(btn.get("label"), 80))
        url = _safe_http_url(btn.get("url"))
        if btn.get("style") == 5 and url:
            text = label or url
            if plain:
                lines.append(text if text == url else f"{text} ({url})")
            else:
                lines.append(f"[{escape_md(text)}]({url})")
            return
        if not label:
            emoji = btn.get("emoji")
            if isinstance(emoji, dict):
                label = _single_line(_truncate_chars(emoji.get("name"), 80))
        if not label:
            return
        suffix = " (disabled)" if btn.get("disabled") else ""
        lines.append(f"{label}{suffix}" if plain else f"[{escape_md(label)}]{suffix}")

    def add_select(comp: Any) -> None:
        if not isinstance(comp, dict):
            return
        placeholder = _single_line(_truncate_chars(comp.get("placeholder"), 150))
        options = comp.get("options")
        labels: List[str] = []
        if isinstance(options, list):
            for opt in options:
                if isinstance(opt, dict):
                    ol = _single_line(_truncate_chars(opt.get("label"), 100))
                    if ol:
                        labels.append(ol)
        if not placeholder and not labels:
            return
        if plain:
            head = placeholder or "Select"
            lines.append(head)
            if labels:
                lines.append(format_bullet_list(labels))
        else:
            head = escape_md(placeholder) if placeholder else "Select"
            lines.append(f"**{head}**")
            if labels:
                lines.append(format_bullet_list([escape_md(x) for x in labels]))

    for comp in components:
        if not isinstance(comp, dict):
            continue
        ctype = comp.get("type")
        if ctype == 1:
            children = comp.get("components")
            if isinstance(children, list):
                for child in children:
                    if not isinstance(child, dict):
                        continue
                    cchild = child.get("type")
                    if cchild == 2:
                        add_button(child)
                    elif cchild in (3, 5, 6, 7, 8):
                        add_select(child)
        elif ctype == 2:
            add_button(comp)
        elif ctype in (3, 5, 6, 7, 8):
            add_select(comp)
        elif ctype == 10:
            # Components v2 text display
            content = _truncate_chars(comp.get("content"), 4000).strip()
            if content:
                lines.append(content)

    md = "\n".join(lines)
    if fmt == "html":
        return markdown_to_html(md)
    return md


# ---------------- config ----------------

class PluginConfig(BaseProxyConfig):
    def do_update(self, h: ConfigUpdateHelper) -> None:
        # message defaults
        h.copy("message_format")   # markdown|html|plaintext
        h.copy("message_type")     # m.text|m.notice
        # admin / locality
        h.copy("restrict_admin_to_local")
        h.copy("restrict_commands_to_local")
        h.copy("local_homeserver_domain")
        h.copy("pl_required")
        h.copy("adminlist")
        # http
        h.copy("rate_limit_per_minute")
        h.copy("rate_limit_burst")
        h.copy("room_rate_limit_per_minute")
        h.copy("room_rate_limit_burst")
        h.copy("max_chunks_per_message")
        h.copy("max_body_bytes")
        h.copy("allowed_methods")
        h.copy("enable_path_token_route")
        h.copy("allow_query_token")
        h.copy("allow_html_format")
        h.copy("health_enabled")
        h.copy("health_cache_seconds")
        h.copy("health_matrix_timeout")
        h.copy("operator_url")
        h.copy("openwebui_dedupe_ttl_seconds")
        h.copy("fetch_remote_media")
        h.copy("remote_media_max_bytes")
        h.copy("remote_media_max_width")
        h.copy("remote_media_max_height")
        h.copy("remote_media_display_max_width")
        h.copy("remote_media_display_max_height")

# ---------------- plugin ----------------

class RoomWebhooksPlugin(Plugin):
    config: PluginConfig
    webapp: PluginWebApp

    @classmethod
    def get_db_upgrade_table(cls):
        return upgrade_table

    @classmethod
    def get_config_class(cls):
        return PluginConfig

    async def start(self) -> None:
        self.config.load_and_update()
        # Sandboxed: templates are authored by room admins, who are not
        # necessarily trusted with code execution on the maubot host. The
        # sandbox blocks access to Python internals (__class__, __mro__, …).
        self.jinja = SandboxedEnvironment(autoescape=True)
        # compiled-template cache: sha256(source) -> Template
        self._tpl_cache: Dict[str, jinja2.Template] = {}
        # token buckets: key -> (tokens, last_refill_monotonic). Keys are
        # resolved hooks/rooms only (never attempted tokens), so the dict is
        # bounded by real hooks; idle entries are pruned when it grows large.
        self._rate: Dict[str, Tuple[float, float]] = {}
        # room_id -> creator info from the immutable m.room.create event
        self._create_cache: Dict[str, Dict[str, Any]] = {}
        # avatar URL hash -> mxc URI / per-URL fetch locks
        self._avatar_cache: Dict[str, str] = {}
        self._avatar_locks: Dict[str, asyncio.Lock] = {}
        self._media_cache: Dict[str, Dict[str, Any]] = {}
        self._media_content_cache: Dict[str, Dict[str, Any]] = {}
        self._media_locks: Dict[str, asyncio.Lock] = {}
        self._health_cache: Optional[Dict[str, Any]] = None
        self._health_lock: Optional[asyncio.Lock] = None
        self.log.info(f"Webhook base URL: {self.webapp_url}")

    def _get_template(self, src: str) -> jinja2.Template:
        key = sha256_hex(src)
        tpl = self._tpl_cache.get(key)
        if tpl is None:
            if len(self._tpl_cache) >= 128:
                self._tpl_cache.clear()
            tpl = self.jinja.from_string(src)
            self._tpl_cache[key] = tpl
        return tpl

    # ---- rate limiting (in-memory token bucket) ----
    _RATE_MAX_KEYS = 10_000

    def _rate_ok(self, key: str, limit_per_minute: int, burst: Optional[int] = None) -> bool:
        """Token bucket: refills continuously at `limit_per_minute`/60 per
        second, holds at most `burst` tokens. Unlike a fixed minute window,
        this stops a runaway script after `burst` messages instead of
        letting a whole minute's quota through in one second, while still
        allowing small legitimate bursts."""
        if limit_per_minute <= 0:
            return True
        cap = float(burst) if burst and burst > 0 else float(min(limit_per_minute, 10))
        now = time.monotonic()
        cur = self._rate.get(key)
        if cur is None:
            tokens = cap
            if len(self._rate) >= self._RATE_MAX_KEYS:
                self._prune_rate(now)
        else:
            tokens = min(cap, cur[0] + (now - cur[1]) * limit_per_minute / 60.0)
        if tokens < 1.0:
            self._rate[key] = (tokens, now)
            return False
        self._rate[key] = (tokens - 1.0, now)
        return True

    def _prune_rate(self, now: float) -> None:
        stale = [k for k, (_, last) in self._rate.items() if now - last > 300]
        for k in stale:
            del self._rate[k]
        if len(self._rate) >= self._RATE_MAX_KEYS:
            self._rate.clear()

    # ---- admin & local guards ----
    def _user_domain(self, user: UserID) -> str:
        try:
            server = str(user).split(":", 1)[1]
        except Exception:
            return ""
        return server.split(":", 1)[0].lower()

    def _is_local(self, user: UserID) -> bool:
        want = (self.config["local_homeserver_domain"] or "").lower()
        have = self._user_domain(user)
        if not want:
            return True
        return have == want

    async def _get_user_pl(self, room_id: RoomID, user: UserID) -> int:
        info = await self._get_create_info(room_id)
        if info and str(user) in info["creators"]:
            return PL_ROOM_CREATOR

        try:
            ev = await self.client.get_state_event(room_id, EventType.ROOM_POWER_LEVELS)
        except MNotFound:
            # Only a room with no power levels event at all gives its
            # creator the implicit 100. Once the event exists (in practice
            # always), the creator's level is whatever it says, so a demoted
            # creator must not keep admin rights.
            if info and info["legacy_creator"] == str(user):
                return 100
            return 0
        except Exception as e:
            self.log.warning(f"PL fetch failed in {room_id} for {user}: {e}")
            return 0

        try:
            if isinstance(ev, PowerLevelStateEventContent):
                pls = ev
            elif isinstance(ev, dict):
                pls = PowerLevelStateEventContent.deserialize(ev)
            elif hasattr(ev, "content"):
                c = ev.content
                if isinstance(c, PowerLevelStateEventContent):
                    pls = c
                elif isinstance(c, dict):
                    pls = PowerLevelStateEventContent.deserialize(c)
                else:
                    pls = PowerLevelStateEventContent.deserialize(getattr(c, "__dict__", {}))
            else:
                pls = PowerLevelStateEventContent.deserialize(getattr(ev, "__dict__", {}))
        except Exception as e:
            self.log.warning(f"PL parse failed in {room_id} for {user}: {e}")
            return 0

        level = pls.users.get(user)
        if level is None:
            level = pls.users.get(str(user))
        if level is None:
            level = pls.users_default or 0
        try:
            return int(level or 0)
        except Exception:
            return 0

    async def _has_required_pl(self, room_id: RoomID, user: UserID) -> bool:
        required = int(self.config["pl_required"] or 0)
        if required <= 0:
            return True
        level = await self._get_user_pl(room_id, user)
        return level >= required

    async def _require_local_cmd(self, evt: MessageEvent) -> bool:
        restrict = bool(self.config.get("restrict_commands_to_local", False))
        if restrict and not self._is_local(evt.sender):
            await self._reply(evt, "Only local users are allowed to use webhook commands.")
            return False
        return True

    _CREATE_CACHE_MAX = 2000

    async def _get_create_info(self, room_id: RoomID) -> Optional[Dict[str, Any]]:
        """Who created the room, as far as power is concerned.

        Returns {"creators": frozenset of user IDs with unlimited power
        (room version 12+: the create event's sender plus
        additional_creators), "legacy_creator": the `creator` field of
        room versions 1-10 or None}. Returns None when it cannot be
        determined, in which case callers fall back to plain power levels.

        m.room.create never changes, so a resolved result is cached for the
        lifetime of the plugin instance.
        """
        key = str(room_id)
        cached = self._create_cache.get(key)
        if cached is not None:
            return cached

        try:
            ev = await self.client.get_state_event(room_id, EventType.ROOM_CREATE)
        except Exception as e:
            self.log.debug(f"create event fetch failed in {room_id}: {e}")
            return None

        content: Dict[str, Any] = {}
        if isinstance(ev, dict):
            content = ev
        elif ev is not None:
            try:
                content = ev.serialize()
            except Exception:
                content = getattr(ev, "__dict__", {}) or {}

        info: Dict[str, Any] = {"creators": frozenset(), "legacy_creator": None}
        if room_version_int(content.get("room_version")) >= 12:
            sender = await self._fetch_create_sender(room_id)
            if not sender:
                # Not cached, so it is retried next time.
                return None
            addl = content.get("additional_creators")
            extra = [u for u in addl if isinstance(u, str)] if isinstance(addl, list) else []
            info["creators"] = frozenset([sender, *extra])
        else:
            creator = content.get("creator")
            info["legacy_creator"] = creator if isinstance(creator, str) and creator else None

        if len(self._create_cache) >= self._CREATE_CACHE_MAX:
            self._create_cache.clear()
        self._create_cache[key] = info
        return info

    async def _fetch_create_sender(self, room_id: RoomID) -> str:
        """Sender of m.room.create. The state API only returns the event
        content, so this needs the full event."""
        rid = str(room_id)
        # From room version 12 the room ID is the create event's ID with a
        # different sigil, so the event can be fetched directly instead of
        # downloading the whole room state.
        if ":" not in rid:
            try:
                path = f"/_matrix/client/v3/rooms/{quote(rid, safe='')}/event/{quote('$' + rid[1:], safe='')}"
                e = await self.client.api.request("GET", path)
                if isinstance(e, dict) and e.get("type") == "m.room.create" and e.get("sender"):
                    return str(e["sender"])
            except Exception as ex:
                self.log.debug(f"create event fetch by ID failed in {room_id}: {ex}")
        try:
            path = f"/_matrix/client/v3/rooms/{quote(rid, safe='')}/state"
            raw_state = await self.client.api.request("GET", path)
            if isinstance(raw_state, list):
                for e in raw_state:
                    if isinstance(e, dict) and e.get("type") == "m.room.create" and e.get("state_key", "") == "":
                        return str(e.get("sender", "") or "")
        except Exception as ex:
            self.log.debug(f"create sender fetch via /state failed in {room_id}: {ex}")
        return ""

    # --------- MEMBERSHIP (single source of truth) ---------

    def _membership_to_str(self, m: Any) -> Optional[str]:
        if m is None:
            return None
        if isinstance(m, Membership):
            return m.value.lower()
        try:
            return str(m).lower()
        except Exception:
            return None

    async def _get_membership(self, room_id: RoomID, user: UserID) -> Optional[str]:
        """
        Return 'join' | 'invite' | 'leave' | 'ban' | None using only get_state_event.
        """
        try:
            ev = await self.client.get_state_event(room_id, EventType.ROOM_MEMBER, state_key=str(user))
        except Exception as e:
            self.log.debug(f"membership fetch failed in {room_id} for {user}: {e}")
            return None

        if isinstance(ev, MemberStateEventContent):
            return self._membership_to_str(ev.membership)

        if isinstance(ev, StateEvent) and isinstance(ev.content, MemberStateEventContent):
            return self._membership_to_str(ev.content.membership)

        if isinstance(ev, StateEvent) and isinstance(ev.content, dict):
            v = ev.content.get("membership")
            return self._membership_to_str(v)

        if isinstance(ev, dict):
            c = ev.get("content", ev)
            if isinstance(c, dict):
                v = c.get("membership")
                return self._membership_to_str(v)

        return None

    # ---- room upgrade (tombstone) ----
    @event.on(EventType.ROOM_TOMBSTONE)
    async def tombstone(self, evt: StateEvent) -> None:
        new_room = evt.content.replacement_room
        if not new_room:
            return
        old_room = str(evt.room_id)
        await self.client.send_notice(evt.room_id, f"Room was upgraded → moving webhooks to {new_room} …")
        try:
            await self.database.execute(
                "UPDATE room_hooks SET room_id=$1 WHERE room_id=$2",
                new_room, old_room
            )
        except Exception:
            # e.g. a hook with the same name already exists in the new room
            # → moving would violate the (room_id, name) primary key.
            self.log.exception(f"Failed to move hooks from {old_room} to {new_room}")
            await self.client.send_notice(
                evt.room_id,
                f"Failed to move webhooks to {new_room} — name conflict or DB error; hooks remain bound to the old room ID.",
            )
            return
        await self.client.send_notice(
            evt.room_id,
            "Done. Webhooks now target the upgraded room (tokens and endpoints are unchanged)."
        )
        try:
            await self.client.leave_room(evt.room_id)
        except Exception:
            pass

    # ---- (removed) invite/join hint ----
    # No automatic greeting on invite/join anymore.

    # ---- convenience ----
    @command.new(name="roomid")
    async def cmd_roomid(self, evt: MessageEvent) -> None:
        await self._reply(evt, f"`{evt.room_id}`")

    @command.new(name="url")
    async def cmd_url(self, evt: MessageEvent) -> None:
        await self._reply(evt, f"`{self.webapp_url}send` and `{self.webapp_url}<token>`")

    # ---- commands ----
    @command.new(name="webhook", require_subcommand=True, help="Manage webhooks in this room")
    async def webhook(self, evt: MessageEvent) -> None:
        if not await self._require_local_cmd(evt):
            return
        await self.webhook_help(evt)

    # ---- perms diag ----
    @webhook.subcommand(name="perms", help="Show permission diagnostics")
    @command.argument("tail", required=False, pass_raw=True)
    async def _webhook_perms(self, evt: MessageEvent, tail: Optional[str] = None) -> None:
        if not await self._require_local_cmd(evt):
            return
        parts = (tail or "").split()
        _, target = self._maybe_peel_target(parts)
        rid = await self._resolve_target_room(evt, target)
        if not rid:
            return

        in_adminlist = evt.sender in set(self.config["adminlist"] or [])
        local_ok = self._is_local(evt.sender)
        required = int(self.config["pl_required"] or 0)

        pl_here = await self._get_user_pl(evt.room_id, evt.sender)

        bot_mem = await self._get_membership(rid, self.client.mxid)
        you_mem = await self._get_membership(rid, evt.sender)
        bot_in_target = (bot_mem == "join")
        you_in_target = (you_mem == "join")

        pl_target = await self._get_user_pl(rid, evt.sender)

        read_ok = bot_in_target and you_in_target
        local_gate = local_ok or not self.config["restrict_admin_to_local"]
        mutate_ok = bot_in_target and (
            in_adminlist or (local_gate and you_in_target and pl_target >= required)
        )

        await self._notice(
            evt.room_id,
            "**Webhook permission diagnostics**\n"
            f"- You: `{evt.sender}` (server: `{self._user_domain(evt.sender)}`)\n"
            f"- Target room: `{rid}`\n"
            f"- In adminlist: **{'yes' if in_adminlist else 'no'}**\n"
            f"- Local OK (needs `{self.config['local_homeserver_domain']}`): **{'yes' if local_ok else 'no'}**\n"
            f"- Bot membership: `{bot_mem or 'unknown'}` → in target: **{'yes' if bot_in_target else 'no'}**\n"
            f"- Your membership: `{you_mem or 'unknown'}` → in target: **{'yes' if you_in_target else 'no'}**\n"
            f"- Required PL in target: **{required}**\n"
            f"- Your PL in mgmt room: **{pl_here}** (informational)\n"
            f"- Your PL in target: **{pl_target}**\n"
            f"- Read access (target): **{'ALLOWED' if read_ok else 'DENIED'}**\n"
            f"- Mutate access (target): **{'ALLOWED' if mutate_ok else 'DENIED'}**",
            markdown=True,
        )

    _WEBHOOK_PARSERS = tuple(SETTING_VALUES["parser"])

    def _endpoint_urls(self, token: str) -> Tuple[str, str]:
        return f"{self.webapp_url}send", f"{self.webapp_url}{token}"

    def _app_endpoint_lines(self, url_path: str, parser: str) -> List[str]:
        parser = (parser or "auto").lower()
        if parser == "auto":
            return [
                f"**App URLs (path token):** `POST {url_path}`",
                "- Discord-compatible: same URL (`?wait=true` optional)",
                "- Slack Incoming Webhook URL: same URL (`200 ok`)",
                "- GitHub Payload URL: same URL (`Content-Type: application/json`)",
                "- Jira Cloud Webhook URL: same URL",
            ]
        if parser == "discord":
            return [
                "**Discord-compatible URL:**",
                f"`{url_path}`",
                "- embeds / Components V2 / poll / attachments",
                "- Optional: `?wait=true`",
            ]
        if parser == "slack":
            return [
                "**Slack Incoming Webhook URL:**",
                f"`{url_path}`",
                "- Block Kit / attachments",
                "- Response: `200 ok`",
            ]
        if parser == "github":
            return [
                "**GitHub Payload URL:**",
                f"`{url_path}`",
                "- Content type: `application/json`",
                "- `X-GitHub-Event` auto-detected",
                "- Secret: leave empty",
            ]
        if parser == "jira":
            return [
                "**Jira Cloud Webhook URL:**",
                f"`{url_path}`",
                "- issue/comment events + ADF supported",
            ]
        return [
            "**Path endpoint:**",
            f"`POST {url_path}`",
        ]

    def _token_message(self, name: str, token: str, parser: str, *, created: bool = True) -> str:
        url_send, url_path = self._endpoint_urls(token)
        parser = (parser or "auto").lower()
        base = str(self.webapp_url or "").rstrip("/")
        title = (
            f"🔗 **Webhook を追加しました: `{name}`**"
            if created
            else f"🔁 **Webhook のトークンを再発行しました: `{name}`**"
        )
        lines = [title, ""]
        lines.append(f"**トークン（一度だけ表示）:** `{token}`")
        lines.append(
            f"_このトークン投稿を削除するには `!webhook save {name}` を実行してください。_"
        )
        lines.append("")
        lines.append("**エンドポイント**")
        lines.append(f"- Bearer: `POST {url_send}`")
        lines.append(f"  - `Authorization: Bearer {token}`")
        lines.append(f"- Path: `POST {url_path}`")
        lines.append("")
        lines.append('**本文例:** `{"message": "hi"}`')
        lines.append(f"**パーサー:** `{parser}`")
        lines.append(
            f"設定例: `!webhook set {name} parser discord|slack|github|jira|openwebui|generic|auto`"
        )
        lines.append("")
        lines.append(
            "詳しい使い方・設定は `!webhook help` または Web版ガイドを見てください:"
        )
        lines.append(f"{base}/")
        return "\n".join(lines)

    def _guide_bot_id(self) -> str:
        return str(getattr(self.client, "mxid", "") or "").strip()

    def _guide_operator_url(self) -> str:
        return str(self.config.get("operator_url", "") or "").strip()

    @webhook.subcommand(name="help", help="Show help")
    async def webhook_help(self, evt: MessageEvent) -> None:
        if not await self._require_local_cmd(evt):
            return
        base = str(self.webapp_url or "").rstrip("/")
        await self._notice(
            evt.room_id,
            render_help_markdown(base, self._guide_bot_id()),
            markdown=True,
        )

    # ---- health check ----

    async def _health_checks(self) -> Tuple[int, Dict[str, Any]]:
        timeout = float(self.config.get("health_matrix_timeout", 3) or 3)
        timeout = max(0.1, timeout)

        async def db_check() -> str:
            try:
                await asyncio.wait_for(self.database.fetchrow("SELECT 1"), timeout=timeout)
                return "ok"
            except Exception as e:
                self.log.debug(f"Health database check failed: {type(e).__name__}")
                return "error"

        async def matrix_check() -> str:
            try:
                await asyncio.wait_for(self.client.whoami(), timeout=timeout)
                return "ok"
            except Exception as e:
                self.log.debug(f"Health matrix check failed: {type(e).__name__}")
                return "error"

        db_status, matrix_status = await asyncio.gather(db_check(), matrix_check())
        checks = {
            "plugin": "ok",
            "database": db_status,
            "matrix": matrix_status,
        }
        overall = "ok" if all(v == "ok" for v in checks.values()) else "error"
        payload = {"status": overall, "checks": checks}
        return (200 if overall == "ok" else 503), payload

    async def _health_result(self) -> Tuple[int, Dict[str, Any]]:
        raw_cache = self.config.get("health_cache_seconds", 5)
        try:
            cache_seconds = float(5 if raw_cache is None else raw_cache)
        except (TypeError, ValueError):
            cache_seconds = 5.0
        cache_seconds = max(0.0, cache_seconds)
        cache = getattr(self, "_health_cache", None)
        now = time.monotonic()
        if cache and cache_seconds > 0 and now - float(cache.get("ts", 0.0)) < cache_seconds:
            return int(cache["status"]), dict(cache["payload"])
        lock = getattr(self, "_health_lock", None)
        if lock is None:
            lock = self._health_lock = asyncio.Lock()
        async with lock:
            cache = getattr(self, "_health_cache", None)
            now = time.monotonic()
            if cache and cache_seconds > 0 and now - float(cache.get("ts", 0.0)) < cache_seconds:
                return int(cache["status"]), dict(cache["payload"])
            status, payload = await self._health_checks()
            self._health_cache = {
                "ts": time.monotonic(),
                "status": status,
                "payload": dict(payload),
            }
            return status, payload

    @web.get("/health")
    async def handle_health(self, req: Request) -> Response:
        if not bool(self.config.get("health_enabled", True)):
            return Response(status=404, text="not_found")
        status, payload = await self._health_result()
        return Response(
            status=status,
            text=json.dumps(payload, ensure_ascii=False),
            content_type="application/json",
            headers={"Cache-Control": "no-store"},
        )

    # ---- web guide ----

    @web.get("/")
    @web.get("/guide")
    async def handle_guide(self, req: Request) -> Response:
        base = str(self.webapp_url or "").rstrip("/")
        inner = markdown_to_html(
            render_guide_markdown(base, self._guide_bot_id(), self._guide_operator_url())
        )
        page = (
            "<!doctype html>\n"
            "<html lang=\"ja\">\n"
            "<head>\n"
            "<meta charset=\"utf-8\">\n"
            "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">\n"
            f"<title>{html.escape(GUIDE_TITLE)}</title>\n"
            "<style>\n"
            ":root { color-scheme: light dark; }\n"
            "body { font-family: system-ui, -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif; "
            "line-height: 1.7; margin: 0; padding: 0 1rem; }\n"
            "main { max-width: 900px; margin: 2rem auto 4rem; }\n"
            "h1 { font-size: 1.8rem; border-bottom: 1px solid #8884; padding-bottom: .4rem; }\n"
            "h2 { margin-top: 2rem; border-bottom: 1px solid #8884; padding-bottom: .2rem; }\n"
            "code { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; "
            "background: #8881; padding: .1em .3em; border-radius: 4px; }\n"
            "pre { background: #8881; padding: 1rem; overflow-x: auto; border-radius: 6px; }\n"
            "pre code { background: none; padding: 0; }\n"
            "blockquote { border-left: 4px solid #3498db; margin: 1rem 0; padding: .2rem 1rem; background: #8881; }\n"
            "a { color: #2980b9; }\n"
            "li { margin: .2rem 0; }\n"
            "ul ul { margin-top: .2rem; }\n"
            "</style>\n"
            "</head>\n"
            "<body><main>\n"
            f"{inner}\n"
            "</main></body>\n"
            "</html>\n"
        )
        return Response(status=200, text=page, content_type="text/html")

    @web.get("/guide.md")
    async def handle_guide_md(self, req: Request) -> Response:
        base = str(self.webapp_url or "").rstrip("/")
        return Response(
            status=200,
            text=render_guide_markdown(
                base, self._guide_bot_id(), self._guide_operator_url()
            ),
            content_type="text/markdown",
        )

    # ---- list ----
    @webhook.subcommand(name="list", help="List hooks in this room or a target room")
    @command.argument("tail", required=False, pass_raw=True)
    async def webhook_list(self, evt: MessageEvent, tail: Optional[str] = None) -> None:
        if not await self._require_local_cmd(evt):
            return
        parts = (tail or "").split()
        _, target = self._maybe_peel_target(parts)
        rid = await self._resolve_target_room(evt, target)
        if not rid:
            return
        if not await self._check_read_access(evt, rid):
            return
        rows = await self.database.fetch(
            "SELECT name, revoked FROM room_hooks WHERE room_id=$1 ORDER BY name", str(rid)
        )
        if not rows:
            await self._reply(evt, "No hooks here yet. Use `!webhook add <name>`.")
        else:
            lines = [f"- **{r['name']}** — {'revoked' if r['revoked'] else 'active'}" for r in rows]
            await self._notice(evt.room_id, "\n".join(lines), markdown=True)

    # ---- add ----
    @webhook.subcommand(name="add", help="Create a new hook: !webhook add <name> [parser] [!room|#alias]")
    @command.argument("args", required=True, pass_raw=True)
    async def webhook_add(self, evt: MessageEvent, args: str) -> None:
        parts = args.split()
        if not parts:
            await self._reply(evt, "Usage: `!webhook add <name> [parser] [!room|#alias]`")
            return
        parts2, target = self._maybe_peel_target(parts)
        if not parts2:
            await self._reply(evt, "Usage: `!webhook add <name> [parser] [!room|#alias]`")
            return
        name = parts2[0]
        parser_opt: Optional[str] = None
        if len(parts2) > 1:
            cand = parts2[1].lower()
            if cand not in self._WEBHOOK_PARSERS:
                await self._reply(evt, "Invalid parser: use `auto|generic|discord|slack|github|jira|openwebui`")
                return
            parser_opt = cand
        if not HOOK_NAME_RE.match(name):
            await self._reply(evt, "Invalid name: use 1–64 characters from `a-z A-Z 0-9 . _ -`.")
            return
        rid = await self._resolve_target_room(evt, target)
        if not rid:
            return
        if not await self._check_admin_here(evt, rid):
            return

        rid_s = str(rid)
        tok = secrets.token_urlsafe(24)
        tok_h = sha256_hex(tok)

        row = await self.database.fetchrow(
            "SELECT revoked, COALESCE(parser, 'auto') AS parser FROM room_hooks WHERE room_id=$1 AND name=$2",
            rid_s, name
        )
        if row and not row["revoked"]:
            await self._reply(evt, "Hook already exists. Use `!webhook rotate <name>` or `!webhook show <name>`.")
            return

        if row:
            await self.database.execute("""
                UPDATE room_hooks
                   SET token_hash=$1, revoked=FALSE, created_by=$2, created_ts=$3, rotation=1,
                       raw=FALSE, fmt=NULL, msgtype=NULL, msg_tpl=NULL,
                       label=COALESCE(label, $6), displayname=COALESCE(displayname, $6),
                       avatar_url=COALESCE(avatar_url, ''), profile_mode=COALESCE(profile_mode, 'static'),
                       profile_prefix_fallback=COALESCE(profile_prefix_fallback, TRUE),
                       parser=COALESCE($7, parser, 'auto')
                 WHERE room_id=$4 AND name=$5
            """, tok_h, str(evt.sender), now_ms(), rid_s, name, name, parser_opt)
        else:
            await self.database.execute("""
                INSERT INTO room_hooks (
                    room_id, name, token_hash, revoked, created_by, created_ts, rotation,
                    label, displayname, avatar_url, profile_mode, profile_prefix_fallback, parser
                )
                VALUES ($1, $2, $3, FALSE, $4, $5, 1, $2, $2, '', 'static', TRUE, $6)
            """, rid_s, name, tok_h, str(evt.sender), now_ms(), parser_opt or "auto")

        effective_parser = parser_opt or (row["parser"] if row and row.get("parser") else "auto")
        text = self._token_message(name, tok, effective_parser, created=True)
        ev_id = await self._notice(evt.room_id, text, markdown=True)

        await self.database.execute("""
            UPDATE room_hooks SET last_token_event_id=$1, last_token_room_id=$2 WHERE room_id=$3 AND name=$4
        """, str(ev_id), str(evt.room_id), rid_s, name)

    # ---- save ----
    @webhook.subcommand(name="save", help="Redact the token message")
    @command.argument("args", required=True, pass_raw=True)
    async def webhook_save(self, evt: MessageEvent, args: str) -> None:
        parts = args.split()
        parts2, target = self._maybe_peel_target(parts)
        if not parts2:
            await self._reply(evt, "Usage: `!webhook save <name> [!room|#alias]`")
            return
        name = parts2[0]
        rid = await self._resolve_target_room(evt, target)
        if not rid:
            return
        if not await self._check_admin_here(evt, rid):
            return

        rid_s = str(rid)
        row = await self.database.fetchrow("""
            SELECT last_token_event_id, last_token_room_id FROM room_hooks WHERE room_id=$1 AND name=$2
        """, rid_s, name)
        if not row or not row["last_token_event_id"]:
            await self._reply(evt, "No token message found to redact.")
            return
        ev_id = row["last_token_event_id"]
        # The token message is posted in the room the command was run in
        # (the mgmt room), which is not necessarily the target room.
        redact_room = RoomID(row["last_token_room_id"]) if row["last_token_room_id"] else evt.room_id
        await self.database.execute("""
            UPDATE room_hooks SET last_token_event_id=NULL, last_token_room_id=NULL WHERE room_id=$1 AND name=$2
        """, rid_s, name)
        try:
            await self.client.redact(redact_room, ev_id, reason="Hide token")
            await self._reply(evt, "✅ Stored. The token message has been redacted.")
        except Exception as e:
            self.log.exception("Redact failed")
            await self._reply(evt, f"Token stored, but redaction failed: {e}")

    # ---- rotate ----
    @webhook.subcommand(name="rotate", help="Rotate token")
    @command.argument("args", required=True, pass_raw=True)
    async def webhook_rotate(self, evt: MessageEvent, args: str) -> None:
        parts = args.split()
        parts2, target = self._maybe_peel_target(parts)
        if not parts2:
            await self._reply(evt, "Usage: `!webhook rotate <name> [!room|#alias]`")
            return
        name = parts2[0]
        rid = await self._resolve_target_room(evt, target)
        if not rid:
            return
        if not await self._check_admin_here(evt, rid):
            return
        rid_s = str(rid)

        tok = secrets.token_urlsafe(24)
        tok_h = sha256_hex(tok)
        row = await self.database.fetchrow("""
            SELECT revoked, COALESCE(parser, 'auto') AS parser
              FROM room_hooks WHERE room_id=$1 AND name=$2
        """, rid_s, name)
        if not row or row["revoked"]:
            await self._reply(evt, "No active hook. Run `!webhook add <name>` first.")
            return
        await self.database.execute("""
            UPDATE room_hooks
               SET token_hash=$1, rotation=rotation+1, created_by=$2, created_ts=$3
             WHERE room_id=$4 AND name=$5
        """, tok_h, str(evt.sender), now_ms(), rid_s, name)

        ev_id = await self._notice(
            evt.room_id,
            self._token_message(name, tok, row["parser"] or "auto", created=False),
            markdown=True,
        )
        await self.database.execute("""
            UPDATE room_hooks SET last_token_event_id=$1, last_token_room_id=$2 WHERE room_id=$3 AND name=$4
        """, str(ev_id), str(evt.room_id), rid_s, name)

    # ---- revoke ----
    @webhook.subcommand(name="revoke", help="Disable a hook")
    @command.argument("args", required=True, pass_raw=True)
    async def webhook_revoke(self, evt: MessageEvent, args: str) -> None:
        parts = args.split()
        parts2, target = self._maybe_peel_target(parts)
        if not parts2:
            await self._reply(evt, "Usage: `!webhook revoke <name> [!room|#alias]`")
            return
        name = parts2[0]
        rid = await self._resolve_target_room(evt, target)
        if not rid:
            return
        if not await self._check_admin_here(evt, rid):
            return
        rid_s = str(rid)

        row = await self.database.fetchrow("""
            SELECT revoked FROM room_hooks WHERE room_id=$1 AND name=$2
        """, rid_s, name)
        if not row:
            await self._reply(evt, "No such hook.")
            return
        if row["revoked"]:
            await self._reply(evt, "Hook is already disabled.")
            return
        await self.database.execute("""
            UPDATE room_hooks SET revoked=TRUE WHERE room_id=$1 AND name=$2
        """, rid_s, name)
        await self._reply(evt, f"🚫 Hook **{name}** disabled.")

    # ---- show ----
    @webhook.subcommand(name="show", help="Show endpoints")
    @command.argument("args", required=True, pass_raw=True)
    async def webhook_show(self, evt: MessageEvent, args: str) -> None:
        if not await self._require_local_cmd(evt):
            return
        parts = args.split()
        parts2, target = self._maybe_peel_target(parts)
        if not parts2:
            await self._reply(evt, "Usage: `!webhook show <name> [!room|#alias]`")
            return
        name = parts2[0]
        rid = await self._resolve_target_room(evt, target)
        if not rid:
            return
        if not await self._check_read_access(evt, rid):
            return

        rid_s = str(rid)
        row = await self.database.fetchrow("""
            SELECT revoked, COALESCE(parser, 'auto') AS parser
              FROM room_hooks WHERE room_id=$1 AND name=$2
        """, rid_s, name)
        if not row or row["revoked"]:
            await self._reply(evt, "No active hook.")
            return
        url_send = f"{self.webapp_url}send"
        url_path = f"{self.webapp_url}<token>"
        parser_name = row["parser"] if row else "auto"
        app_lines = "\n".join(self._app_endpoint_lines(url_path, parser_name))
        await self._notice(
            evt.room_id,
            f"**{name}**\n"
            f"- Bearer: `POST {url_send}` with `Authorization: Bearer <token>`\n"
            f"- Path:   `POST {url_path}`\n"
            f"- Parser: `{parser_name}`\n"
            f"{app_lines}",
            markdown=True,
        )

    # ---- delete ----
    @webhook.subcommand(name="delete", help="Permanently delete a hook")
    @command.argument("args", required=True, pass_raw=True)
    async def webhook_delete(self, evt: MessageEvent, args: str) -> None:
        parts = args.split()
        parts2, target = self._maybe_peel_target(parts)
        if not parts2:
            await self._reply(evt, "Usage: `!webhook delete <name> [!room|#alias]`")
            return
        name = parts2[0]
        rid = await self._resolve_target_room(evt, target)
        if not rid:
            return
        if not await self._check_admin_here(evt, rid):
            return

        rid_s = str(rid)
        row = await self.database.fetchrow(
            "SELECT 1 FROM room_hooks WHERE room_id=$1 AND name=$2",
            rid_s, name
        )
        if not row:
            await self._reply(evt, "No such hook.")
            return

        await self.database.execute(
            "DELETE FROM room_hooks WHERE room_id=$1 AND name=$2",
            rid_s, name
        )
        await self._reply(evt, f"🗑️ Deleted hook **{name}**.")

    # ---- move ----
    _MOVE_USAGE = "Usage: `!webhook move <name> [!from|#alias] <!to|#alias>`"

    @webhook.subcommand(name="move", help="Move a hook to another room: !webhook move <name> [!from|#alias] <!to|#alias>")
    @command.argument("args", required=True, pass_raw=True)
    async def webhook_move(self, evt: MessageEvent, args: str) -> None:
        await self._move_hook(evt, args)

    async def _move_hook(self, evt: MessageEvent, args: str) -> None:
        # The last room argument is always the destination. With one room
        # the hook is taken from the current room; with two, the first is
        # the source (for use from a mgmt room).
        parts = args.split()
        rooms: List[str] = []
        while parts and len(rooms) < 2 and parts[-1][:1] in ("!", "#"):
            rooms.insert(0, parts.pop())
        if len(parts) != 1 or not rooms:
            await self._reply(evt, self._MOVE_USAGE)
            return
        name = parts[0]

        src = await self._resolve_target_room(evt, rooms[0] if len(rooms) == 2 else None)
        if not src:
            return
        dst = await self._resolve_target_room(evt, rooms[-1])
        if not dst:
            return
        if src == dst:
            await self._reply(evt, "The hook is already in that room.")
            return
        # Source: so nobody can take a hook they do not control. Destination:
        # so nobody can plant an external message channel in a room they do
        # not control.
        if not await self._check_admin_here(evt, src):
            return
        if not await self._check_admin_here(evt, dst):
            return

        src_s, dst_s = str(src), str(dst)
        row = await self.database.fetchrow(
            "SELECT revoked FROM room_hooks WHERE room_id=$1 AND name=$2", src_s, name
        )
        if not row:
            await self._reply(evt, f"No hook named **{name}** in `{src}`.", markdown=True)
            return
        conflict = await self.database.fetchrow(
            "SELECT 1 FROM room_hooks WHERE room_id=$1 AND name=$2", dst_s, name
        )
        if conflict:
            await self._reply(
                evt,
                f"A hook named **{name}** already exists in `{dst}`. Delete it there first.",
                markdown=True,
            )
            return
        try:
            await self.database.execute(
                "UPDATE room_hooks SET room_id=$1 WHERE room_id=$2 AND name=$3",
                dst_s, src_s, name,
            )
        except Exception:
            self.log.exception(f"Failed to move hook {src_s}/{name} to {dst_s}")
            await self._reply(evt, "Failed to move the hook (database error).")
            return
        state = " It is still disabled." if row["revoked"] else ""
        await self._reply(
            evt,
            f"📦 Moved hook **{name}** from `{src}` to `{dst}`.{state}\n"
            "Token, URLs, template and profile are unchanged, so anyone holding "
            f"the token now posts into the new room. Run `!webhook rotate {name} {dst}` "
            "if that is not intended.",
            markdown=True,
        )

    # ---- set (fmt/type/raw) ----
    @webhook.subcommand(name="set", help="Set per-hook format/type/raw/parser: !webhook set <name> <fmt|type|raw|parser> <value> [!room|#alias]")
    @command.argument("args", pass_raw=True, required=False)
    async def webhook_set(self, evt: MessageEvent, args: Optional[str] = None) -> None:
        if not args:
            await self._reply(evt, "Usage: `!webhook set <name> <fmt|type|raw|parser> <value> [!room|#alias]`")
            return

        parts = args.split()
        parts2, target = self._maybe_peel_target(parts)
        if len(parts2) < 3:
            await self._reply(evt, "Usage: `!webhook set <name> <fmt|type|raw|parser> <value> [!room|#alias]`")
            return

        name, key, value = parts2[0], parts2[1].lower(), " ".join(parts2[2:])
        rid = await self._resolve_target_room(evt, target)
        if not rid:
            return
        if not await self._check_admin_here(evt, rid):
            return
        rid_s = str(rid)

        exists = await self.database.fetchrow(
            "SELECT revoked FROM room_hooks WHERE room_id=$1 AND name=$2", rid_s, name
        )
        if not exists or exists["revoked"]:
            await self._reply(evt, "No active hook.")
            return

        if key in ("fmt", "format"):
            if value not in ("markdown", "html", "plaintext"):
                await self._reply(evt, "Invalid fmt: use `markdown|html|plaintext`"); return
            await self.database.execute(
                "UPDATE room_hooks SET fmt=$1 WHERE room_id=$2 AND name=$3", value, rid_s, name
            )
        elif key == "type":
            if value not in ("m.text", "m.notice"):
                await self._reply(evt, "Invalid type: use `m.text|m.notice`"); return
            await self.database.execute(
                "UPDATE room_hooks SET msgtype=$1 WHERE room_id=$2 AND name=$3", value, rid_s, name
            )
        elif key == "raw":
            v = value.lower()
            if v not in ("on", "off", "true", "false", "1", "0"):
                await self._reply(evt, "Invalid raw: use `on|off`"); return
            flag = v in ("on", "true", "1")
            await self.database.execute(
                "UPDATE room_hooks SET raw=$1 WHERE room_id=$2 AND name=$3", flag, rid_s, name
            )
        elif key == "parser":
            v = value.strip().lower()
            if v not in SETTING_VALUES["parser"]:
                await self._reply(evt, "Invalid parser: use `auto|generic|discord|slack|github|jira|openwebui`"); return
            await self.database.execute(
                "UPDATE room_hooks SET parser=$1 WHERE room_id=$2 AND name=$3", v, rid_s, name
            )
        else:
            await self._reply(evt, "Unknown setting. Use `fmt|type|raw|parser`"); return
        await self._reply(evt, "✅ Updated.")

    # ---- template ----
    @webhook.subcommand(name="tpl", help="Template: !webhook tpl <name> reset|message <code> [!room|#alias]")
    @command.argument("args", pass_raw=True, required=False)
    async def webhook_tpl(self, evt: MessageEvent, args: Optional[str] = None) -> None:
        if not args:
            await self._reply(evt, "Usage: `!webhook tpl <name> reset|message <code> [!room|#alias]`")
            return

        # Split the input into "head" (first line) and "body" (the rest)
        head, sep, body_rest = args.partition("\n")
        head_parts = head.split()
        head_parts2, target = self._maybe_peel_target(head_parts)

        if len(head_parts2) < 2:
            await self._reply(evt, "Usage: `!webhook tpl <name> reset|message <code> [!room|#alias]`")
            return

        name = head_parts2[0]
        sub = head_parts2[1].lower()

        # For 'reset', we don't need a body
        rid = await self._resolve_target_room(evt, target)
        if not rid:
            return
        if not await self._check_admin_here(evt, rid):
            return
        rid_s = str(rid)

        exists = await self.database.fetchrow(
            "SELECT revoked FROM room_hooks WHERE room_id=$1 AND name=$2", rid_s, name
        )
        if not exists or exists["revoked"]:
            await self._reply(evt, "No active hook.")
            return

        if sub == "reset":
            await self.database.execute(
                "UPDATE room_hooks SET msg_tpl=NULL WHERE room_id=$1 AND name=$2", rid_s, name
            )
            await self._reply(evt, "✅ Template cleared (using default simple message).")
            return

        if sub != "message":
            await self._reply(evt, "Usage: `!webhook tpl <name> message <code> [!room|#alias]`")
            return

        # The rest of the message (after the first line) is the template body – keep newlines!
        body = body_rest.lstrip("\n")
        if not body:
            await self._reply(evt, "Usage: `!webhook tpl <name> message <code> [!room|#alias]`")
            return

        try:
            self.jinja.from_string(body)
        except Exception as e:
            await self._reply(evt, f"Template error: {e}")
            return

        await self.database.execute(
            "UPDATE room_hooks SET msg_tpl=$1 WHERE room_id=$2 AND name=$3", body, rid_s, name
        )
        await self._reply(evt, "✅ Template saved.")

    # ---- profile commands (per hook) ----

    @webhook.subcommand(name="profile", help="Manage per-hook profile (label/display/avatar/mode/prefix)")
    async def webhook_profile_root(self, evt: MessageEvent) -> None:
        if not await self._require_local_cmd(evt):
            return
        await self._reply(evt, 
            "Usage:\n"
            "`!webhook profile show <name> [!room|#alias]`\n"
            "`!webhook profile set <name> <displayname> [mxc://…] [!room|#alias]`\n"
            "`!webhook profile reset <name> [!room|#alias]`\n"
            "`!webhook profile mode <name> <static|email_from> [!room|#alias]`\n"
            "`!webhook profile prefix <name> <on|off> [!room|#alias]`"
        )

    @webhook_profile_root.subcommand(name="show", help="Show profile")
    @command.argument("args", required=True, pass_raw=True)
    async def webhook_profile_show(self, evt: MessageEvent, args: str) -> None:
        if not await self._require_local_cmd(evt):
            return
        parts = args.split()
        parts2, target = self._maybe_peel_target(parts)
        if not parts2:
            await self._reply(evt, "Usage: `!webhook profile show <name> [!room|#alias]`")
            return
        name = parts2[0]
        rid = await self._resolve_target_room(evt, target)
        if not rid:
            return
        if not await self._check_read_access(evt, rid):
            return
        rid_s = str(rid)

        row = await self.database.fetchrow("""
            SELECT label, displayname, avatar_url, profile_mode, COALESCE(profile_prefix_fallback, TRUE) AS prefix_fb
              FROM room_hooks
             WHERE room_id=$1 AND name=$2
        """, rid_s, name)
        if not row:
            await self._reply(evt, "No such hook.")
            return
        await self._notice(
            evt.room_id,
            "**Profile**\n"
            f"- label: `{row['label'] or ''}`\n"
            f"- displayname: `{row['displayname'] or ''}`\n"
            f"- avatar mxc: `{(row['avatar_url'] or '') or '(none)'}`\n"
            f"- profile_mode: `{row['profile_mode'] or 'static'}`\n"
            f"- prefix_fallback: **{'on' if row['prefix_fb'] else 'off'}**",
            markdown=True,
        )

    @webhook_profile_root.subcommand(name="set", help="Set displayname and optional avatar")
    @command.argument("args", required=True, pass_raw=True)
    async def webhook_profile_set(self, evt: MessageEvent, args: str) -> None:
        parts = args.split()
        parts2, target = self._maybe_peel_target(parts)
        if len(parts2) < 2:
            await self._reply(evt, "Usage: `!webhook profile set <name> <displayname> [mxc://…] [!room|#alias]`")
            return
        name = parts2[0]
        displayname = parts2[1]
        avatar_mxc = parts2[2] if len(parts2) >= 3 else None
        rid = await self._resolve_target_room(evt, target)
        if not rid:
            return
        if not await self._check_admin_here(evt, rid):
            return
        rid_s = str(rid)

        if avatar_mxc and not avatar_mxc.startswith("mxc://"):
            await self._reply(evt, "avatar must start with mxc:// or be omitted.")
            return
        displayname = trim_utf8_bytes(displayname, 255)
        await self.database.execute("""
            UPDATE room_hooks
               SET displayname=$1, avatar_url=$2
             WHERE room_id=$3 AND name=$4
        """, displayname, (avatar_mxc or ""), rid_s, name)
        await self._reply(evt, f"✅ Profile updated: **{displayname}** {(avatar_mxc or '').strip()}")

    @webhook_profile_root.subcommand(name="reset", help="Reset profile to label/no avatar")
    @command.argument("args", required=True, pass_raw=True)
    async def webhook_profile_reset(self, evt: MessageEvent, args: str) -> None:
        parts = args.split()
        parts2, target = self._maybe_peel_target(parts)
        if not parts2:
            await self._reply(evt, "Usage: `!webhook profile reset <name> [!room|#alias]`")
            return
        name = parts2[0]
        rid = await self._resolve_target_room(evt, target)
        if not rid:
            return
        if not await self._check_admin_here(evt, rid):
            return
        rid_s = str(rid)

        row = await self.database.fetchrow("""
            SELECT label FROM room_hooks WHERE room_id=$1 AND name=$2
        """, rid_s, name)
        if not row:
            await self._reply(evt, "No such hook.")
            return
        await self.database.execute("""
            UPDATE room_hooks
               SET displayname=$1, avatar_url=''
             WHERE room_id=$2 AND name=$3
        """, row["label"], rid_s, name)
        await self._reply(evt, f"♻️ Profile reset to default ({row['label']})")

    @webhook_profile_root.subcommand(name="mode", help="Set profile mode")
    @command.argument("args", required=True, pass_raw=True)
    async def webhook_profile_mode(self, evt: MessageEvent, args: str) -> None:
        parts = args.split()
        parts2, target = self._maybe_peel_target(parts)
        if len(parts2) < 2:
            await self._reply(evt, "Usage: `!webhook profile mode <name> <static|email_from> [!room|#alias]`")
            return
        name, v = parts2[0], parts2[1].lower()
        if v not in ("static", "email_from"):
            await self._reply(evt, "Invalid mode: use `static|email_from`"); return
        rid = await self._resolve_target_room(evt, target)
        if not rid:
            return
        if not await self._check_admin_here(evt, rid):
            return
        rid_s = str(rid)

        await self.database.execute(
            "UPDATE room_hooks SET profile_mode=$1 WHERE room_id=$2 AND name=$3",
            v, rid_s, name
        )
        await self._reply(evt, f"✅ profile_mode set to **{v}**.")

    @webhook_profile_root.subcommand(name="prefix", help="Toggle inline fallback")
    @command.argument("args", required=True, pass_raw=True)
    async def webhook_profile_prefix(self, evt: MessageEvent, args: str) -> None:
        parts = args.split()
        parts2, target = self._maybe_peel_target(parts)
        if len(parts2) < 2:
            await self._reply(evt, "Usage: `!webhook profile prefix <name> <on|off> [!room|#alias]`")
            return
        name, v = parts2[0], parts2[1].lower()
        if v not in ("on", "off", "true", "false", "1", "0"):
            await self._reply(evt, "Invalid value: use `on|off`"); return
        flag = v in ("on", "true", "1")
        rid = await self._resolve_target_room(evt, target)
        if not rid:
            return
        if not await self._check_admin_here(evt, rid):
            return
        rid_s = str(rid)

        await self.database.execute(
            "UPDATE room_hooks SET profile_prefix_fallback=$1 WHERE room_id=$2 AND name=$3",
            flag, rid_s, name
        )
        await self._reply(evt, f"✅ prefix_fallback **{'on' if flag else 'off'}**.")

    # ---------------- web handlers ----------------

    async def _parse_body(self, req: Request, max_bytes: int = 0) -> Dict[str, Any]:
        raw_ctype = req.headers.get("Content-Type") or ""
        ctype = raw_ctype.lower()
        raw = await read_body_limited(req, max_bytes)
        if "multipart/form-data" in ctype:
            try:
                return parse_multipart_payload(raw, raw_ctype)
            except ValueError:
                text = raw.decode(errors="replace")
                return {
                    "message": text,
                    "_raw": text,
                    "_parse_error": "invalid_multipart",
                }
        text = raw.decode(errors="replace")

        def _as_dict(parsed: Any) -> Dict[str, Any]:
            # A JSON body can legally be a list/string/number; the rest of
            # the pipeline expects a dict, so wrap non-dict payloads.
            if isinstance(parsed, dict):
                return parsed
            return {"message": text, "_raw": text, "_json": parsed}

        # If explicitly JSON, try JSON but fallback safely
        if "application/json" in ctype:
            try:
                return _as_dict(json.loads(text or "{}"))
            except Exception:
                return {
                    "message": text,
                    "_raw": text,
                    "_parse_error": "invalid_json_but_treated_as_text",
                }

        # Form-encoded
        if "application/x-www-form-urlencoded" in ctype:
            return {k: v[0] for k, v in parse_qs(text).items()}

        # Plain text or missing
        if "text/plain" in ctype or not ctype:
            return {
                "message": text,
                "_raw": text,
            }

        # Unknown content-type → try JSON, fallback to raw
        try:
            return _as_dict(json.loads(text or "{}"))
        except Exception:
            return {
                "message": text,
                "_raw": text,
                "_parse_error": "unknown_content_type_fallback",
            }


    async def _run_webhook(self, req: Request, token: Optional[str]) -> Response:
        if req.method not in set(self.config["allowed_methods"] or []):
            return Response(status=405, text="method_not_allowed")
        max_bytes = int(self.config["max_body_bytes"] or 0)
        try:
            clamp_body(req, max_bytes)
        except ValueError:
            return Response(status=413, text="payload_too_large")

        if not token:
            return Response(status=401, text="missing_token")

        try:
            data = await self._parse_body(req, max_bytes)
        except ValueError as e:
            msg = str(e)
            status = 413 if msg == "payload_too_large" else 400
            return Response(status=status, text=msg)

        ok, err, info = await self._deliver_by_token(token, data, headers=req.headers)
        if not ok:
            return self._err_to_resp(err)
        if isinstance(info, dict) and info.get("source") == "slack":
            return Response(status=200, text="ok", content_type="text/plain")
        wait_raw = ""
        try:
            wait_raw = req.rel_url.query.get("wait", "")
            if isinstance(wait_raw, (list, tuple)):
                wait_raw = wait_raw[0] if wait_raw else ""
        except Exception:
            wait_raw = ""
        if str(wait_raw).strip().lower() in ("1", "true"):
            info = info or {}
            payload = {
                "id": info.get("event_id") or "",
                "type": 0,
                "content": info.get("content") or "",
                "channel_id": info.get("room_id") or "",
                "timestamp": datetime.now(timezone.utc).isoformat(
                    timespec="milliseconds"
                ).replace("+00:00", "Z"),
                "attachments": info.get("attachments") or [],
                "embeds": [],
                "components": [],
                "mentions": [],
                "mention_roles": [],
                "pinned": False,
                "mention_everyone": False,
                "tts": False,
                "flags": 0,
            }
            return Response(
                status=200,
                text=json.dumps(payload, ensure_ascii=False),
                content_type="application/json",
            )
        return Response(status=204)

    async def _run_path_token(self, req: Request, token: str) -> Response:
        if not self.config["enable_path_token_route"]:
            return Response(status=404, text="not_found")
        return await self._run_webhook(req, token)

    @web.post("/send")
    async def handle_send(self, req: Request) -> Response:
        token = parse_auth_token(req, self.config["allow_query_token"])
        return await self._run_webhook(req, token)

    @web.post("/hook/{token}")
    async def handle_hook_token(self, req: Request) -> Response:
        token = req.match_info["token"]
        return await self._run_path_token(req, token)

    @web.post("/{token}")
    async def handle_short_token(self, req: Request) -> Response:
        token = req.match_info["token"]
        if token == "send":
            return await self.handle_send(req)
        return await self._run_path_token(req, token)

    def _err_to_resp(self, err: Optional[str]) -> Response:
        if err == "bad_token":
            return Response(status=401, text="bad_token")
        if err == "rate_limited":
            return Response(status=429, text="rate_limited")
        if err == "revoked":
            return Response(status=404, text="no_active_hook")
        if err == "template_error":
            return Response(status=400, text="template_error")
        if err == "send_failed":
            return Response(status=500, text="send_failed")
        if err == "empty":
            return Response(status=204)
        return Response(status=400, text=err or "bad_request")

    # ---------------- core delivery ----------------

    async def _deliver_by_token(
        self, token: str, data: Dict[str, Any], headers: Optional[Dict[str, Any]] = None
    ) -> Tuple[bool, Optional[str], Optional[Dict[str, Any]]]:
        tok_h = sha256_hex(token)
        row = await self.database.fetchrow("""
            SELECT room_id, name, revoked, fmt, msgtype, msg_tpl, raw,
                   COALESCE(parser, 'auto') AS parser,
                   label, displayname, avatar_url, profile_mode,
                   COALESCE(profile_prefix_fallback, TRUE) AS profile_prefix_fallback
              FROM room_hooks
             WHERE token_hash=$1
             LIMIT 1
        """, tok_h)
        if not row:
            return False, "bad_token", None
        row = row_to_dict(row)
        if row["revoked"]:
            return False, "revoked", None
        # Flood protection: limit per hook and per room (all hooks in the
        # room combined), so a runaway script cannot flood a room. Keyed on
        # the resolved hook, not the attempted token, so invalid tokens
        # never consume buckets or memory.
        hook_limit = int(self.config["rate_limit_per_minute"] or 0)
        room_limit = int(self.config["room_rate_limit_per_minute"] or 0)
        hook_burst = int(self.config["rate_limit_burst"] or 0)
        room_burst = int(self.config["room_rate_limit_burst"] or 0)
        if not self._rate_ok(f"hook:{row['room_id']}:{row['name']}", hook_limit, hook_burst):
            return False, "rate_limited", None
        if not self._rate_ok(f"room:{row['room_id']}", room_limit, room_burst):
            return False, "rate_limited", None
        return await self._render_and_send(row, data, headers=headers)

    async def _validate_avatar_url(self, url: str) -> bool:
        try:
            parsed = urlsplit(url)
        except Exception:
            return False
        if parsed.scheme.lower() != "https" or not parsed.hostname:
            return False
        if parsed.username is not None or parsed.password is not None:
            return False
        try:
            port = parsed.port or 443
        except ValueError:
            return False
        if port != 443:
            return False
        try:
            infos = await asyncio.get_running_loop().getaddrinfo(
                parsed.hostname, port, type=socket.SOCK_STREAM
            )
        except Exception:
            return False
        if not infos:
            return False
        for info in infos:
            addr = info[4][0]
            if "%" in addr:
                addr = addr.split("%", 1)[0]
            try:
                ip = ipaddress.ip_address(addr)
            except ValueError:
                return False
            if not ip.is_global:
                return False
        return True

    async def _get_cached_avatar(self, url_hash: str) -> Optional[str]:
        cached = self._avatar_cache.get(url_hash)
        if cached:
            return cached
        try:
            row = await self.database.fetchrow(
                "SELECT mxc_url FROM avatar_cache WHERE url_hash=$1", url_hash
            )
        except Exception as e:
            self.log.debug(f"Avatar cache lookup failed: {e}")
            return None
        if row:
            mxc = row["mxc_url"]
            if isinstance(mxc, str) and mxc.startswith("mxc://"):
                self._avatar_cache[url_hash] = mxc
                return mxc
        return None

    async def _store_cached_avatar(self, url_hash: str, mxc: str) -> None:
        if len(self._avatar_cache) >= 5000:
            self._avatar_cache.clear()
        self._avatar_cache[url_hash] = mxc
        try:
            await self.database.execute(
                "INSERT INTO avatar_cache (url_hash, mxc_url, created_ts) "
                "VALUES ($1, $2, $3) "
                "ON CONFLICT(url_hash) DO UPDATE SET "
                "mxc_url=EXCLUDED.mxc_url, created_ts=EXCLUDED.created_ts",
                url_hash, mxc, now_ms(),
            )
            cnt = await self.database.fetchrow("SELECT COUNT(*) AS c FROM avatar_cache")
            count = int(cnt["c"]) if cnt else 0
            if count > AVATAR_CACHE_MAX:
                await self.database.execute(
                    "DELETE FROM avatar_cache WHERE url_hash IN ("
                    "SELECT url_hash FROM avatar_cache ORDER BY created_ts ASC LIMIT $1)",
                    count - (AVATAR_CACHE_MAX - 500),
                )
        except Exception as e:
            self.log.debug(f"Avatar cache store failed: {e}")

    async def _resolve_avatar_url(self, url: str) -> str:
        url = (url or "").strip()
        if url.startswith("mxc://"):
            return url
        if not url.startswith("https://") or self.http is None:
            return ""
        url_hash = sha256_hex(url)
        cached = await self._get_cached_avatar(url_hash)
        if cached:
            return cached
        if len(self._avatar_locks) >= 2000:
            self._avatar_locks.clear()
        lock = self._avatar_locks.setdefault(url_hash, asyncio.Lock())
        async with lock:
            cached = await self._get_cached_avatar(url_hash)
            if cached:
                return cached
            if not await self._validate_avatar_url(url):
                self.log.warning("Rejected avatar URL (must be public HTTPS on port 443)")
                return ""
            try:
                timeout = ClientTimeout(total=10)
                headers = {"User-Agent": "maubot-roomhook/0.5.0"}
                async with self.http.get(
                    url, timeout=timeout, allow_redirects=False, headers=headers
                ) as resp:
                    if resp.status != 200:
                        self.log.warning(f"Avatar fetch failed: HTTP {resp.status}")
                        return ""
                    ctype = (resp.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
                    ext = AVATAR_ALLOWED_TYPES.get(ctype)
                    if not ext:
                        self.log.warning(f"Avatar fetch rejected content type: {ctype or 'unknown'}")
                        return ""
                    if resp.content_length is not None and resp.content_length > AVATAR_MAX_BYTES:
                        self.log.warning("Avatar fetch rejected: image too large")
                        return ""
                    chunks: List[bytes] = []
                    total = 0
                    async for chunk in resp.content.iter_chunked(16384):
                        total += len(chunk)
                        if total > AVATAR_MAX_BYTES:
                            self.log.warning("Avatar fetch rejected: image too large")
                            return ""
                        chunks.append(chunk)
                    data = b"".join(chunks)
                    if not data:
                        return ""
                mxc = str(await self.client.upload_media(
                    data,
                    mime_type=ctype,
                    filename=f"avatar-{url_hash[:12]}.{ext}",
                ))
            except Exception as e:
                self.log.warning(f"Avatar fetch/upload failed: {type(e).__name__}: {e}")
                return ""
            if not mxc.startswith("mxc://"):
                self.log.warning("Avatar upload returned an invalid URI")
                return ""
            await self._store_cached_avatar(url_hash, mxc)
            return mxc

    # ---- remote media (inline images in webhook cards) ----

    def _media_display_dims(self, width: int, height: int, *, thumbnail: bool = False) -> Tuple[int, int]:
        if width <= 0 or height <= 0:
            return (0, 0)
        if thumbnail:
            max_w = 200
            max_h = 240
        else:
            max_w = int(self.config.get("remote_media_display_max_width", 480) or 480)
            max_h = int(self.config.get("remote_media_display_max_height", 640) or 640)
        scale = 1.0
        if max_w > 0 and width > max_w:
            scale = min(scale, max_w / float(width))
        if max_h > 0 and height > max_h:
            scale = min(scale, max_h / float(height))
        return (max(1, int(round(width * scale))), max(1, int(round(height * scale))))

    async def _get_cached_media(self, url_hash: str) -> Optional[Dict[str, Any]]:
        cache = getattr(self, "_media_cache", None)
        if cache is None:
            cache = self._media_cache = {}
        cached = cache.get(url_hash)
        if isinstance(cached, dict) and cached.get("mxc"):
            return cached
        try:
            row = await self.database.fetchrow(
                "SELECT mxc_url, width, height, content_type, content_hash "
                "FROM media_cache WHERE url_hash=$1",
                url_hash,
            )
        except Exception as e:
            self.log.debug(f"Media cache lookup failed: {e}")
            return None
        if row:
            mxc = row["mxc_url"]
            if isinstance(mxc, str) and mxc.startswith("mxc://"):
                rec = {
                    "mxc": mxc,
                    "width": int(row["width"] or 0),
                    "height": int(row["height"] or 0),
                    "content_type": str(row["content_type"] or ""),
                    "content_hash": str(row["content_hash"] or ""),
                }
                cache[url_hash] = rec
                if rec["content_hash"]:
                    ccache = getattr(self, "_media_content_cache", None)
                    if ccache is None:
                        ccache = self._media_content_cache = {}
                    ccache.setdefault(rec["content_hash"], rec)
                return rec
        return None

    async def _get_cached_media_by_content(self, content_hash: str) -> Optional[Dict[str, Any]]:
        if not content_hash:
            return None
        ccache = getattr(self, "_media_content_cache", None)
        if ccache is None:
            ccache = self._media_content_cache = {}
        cached = ccache.get(content_hash)
        if isinstance(cached, dict) and cached.get("mxc"):
            return cached
        try:
            row = await self.database.fetchrow(
                "SELECT mxc_url, width, height, content_type, content_hash "
                "FROM media_cache WHERE content_hash=$1 LIMIT 1",
                content_hash,
            )
        except Exception as e:
            self.log.debug(f"Media content cache lookup failed: {e}")
            return None
        if row:
            mxc = row["mxc_url"]
            if isinstance(mxc, str) and mxc.startswith("mxc://"):
                rec = {
                    "mxc": mxc,
                    "width": int(row["width"] or 0),
                    "height": int(row["height"] or 0),
                    "content_type": str(row["content_type"] or ""),
                    "content_hash": content_hash,
                }
                ccache[content_hash] = rec
                return rec
        return None

    async def _store_cached_media(
        self, url_hash: str, mxc: str, width: int, height: int, content_type: str,
        content_hash: str = ""
    ) -> None:
        cache = getattr(self, "_media_cache", None)
        if cache is None:
            cache = self._media_cache = {}
        if len(cache) >= 5000:
            cache.clear()
        rec = {
            "mxc": mxc,
            "width": width,
            "height": height,
            "content_type": content_type,
            "content_hash": content_hash,
        }
        cache[url_hash] = rec
        if content_hash:
            ccache = getattr(self, "_media_content_cache", None)
            if ccache is None:
                ccache = self._media_content_cache = {}
            ccache[content_hash] = rec
        try:
            await self.database.execute(
                "INSERT INTO media_cache "
                "(url_hash, mxc_url, width, height, content_type, content_hash, created_ts) "
                "VALUES ($1, $2, $3, $4, $5, $6, $7) "
                "ON CONFLICT(url_hash) DO UPDATE SET "
                "mxc_url=EXCLUDED.mxc_url, width=EXCLUDED.width, height=EXCLUDED.height, "
                "content_type=EXCLUDED.content_type, content_hash=EXCLUDED.content_hash, "
                "created_ts=EXCLUDED.created_ts",
                url_hash, mxc, width, height, content_type, content_hash, now_ms(),
            )
            cnt = await self.database.fetchrow("SELECT COUNT(*) AS c FROM media_cache")
            count = int(cnt["c"]) if cnt else 0
            if count > MEDIA_CACHE_MAX:
                await self.database.execute(
                    "DELETE FROM media_cache WHERE url_hash IN ("
                    "SELECT url_hash FROM media_cache ORDER BY created_ts ASC LIMIT $1)",
                    count - (MEDIA_CACHE_MAX - 500),
                )
        except Exception as e:
            self.log.debug(f"Media cache store failed: {e}")

    async def _resolve_media_url(self, url: str, *, thumbnail: bool = False) -> Optional[Dict[str, Any]]:
        url = (url or "").strip()
        if not url:
            return None
        if url.startswith("mxc://"):
            return {"mxc": url, "width": 0, "height": 0, "content_type": "image/*"}
        if not bool(self.config.get("fetch_remote_media", True)):
            return None
        if not url.startswith("https://") or self.http is None:
            return None
        url_hash = sha256_hex(url)
        cached = await self._get_cached_media(url_hash)
        if cached:
            dw, dh = self._media_display_dims(
                int(cached.get("width") or 0), int(cached.get("height") or 0), thumbnail=thumbnail
            )
            return {
                "mxc": cached["mxc"],
                "width": dw,
                "height": dh,
                "content_type": cached.get("content_type") or "",
            }
        locks = getattr(self, "_media_locks", None)
        if locks is None:
            locks = self._media_locks = {}
        if len(locks) >= 2000:
            locks.clear()
        lock = locks.setdefault(url_hash, asyncio.Lock())
        async with lock:
            cached = await self._get_cached_media(url_hash)
            if cached:
                dw, dh = self._media_display_dims(
                    int(cached.get("width") or 0), int(cached.get("height") or 0), thumbnail=thumbnail
                )
                return {
                    "mxc": cached["mxc"],
                    "width": dw,
                    "height": dh,
                    "content_type": cached.get("content_type") or "",
                }
            if not await self._validate_avatar_url(url):
                self.log.warning("Rejected media URL (must be public HTTPS on port 443)")
                return None
            max_bytes = int(self.config.get("remote_media_max_bytes", 5242880) or 5 * 1024 * 1024)
            max_width = int(self.config.get("remote_media_max_width", 4096) or 4096)
            max_height = int(self.config.get("remote_media_max_height", 4096) or 4096)
            try:
                timeout = ClientTimeout(total=15)
                headers = {"User-Agent": "maubot-roomhook/0.5.0"}
                async with self.http.get(
                    url, timeout=timeout, allow_redirects=False, headers=headers
                ) as resp:
                    if resp.status != 200:
                        self.log.warning(f"Media fetch failed: HTTP {resp.status}")
                        return None
                    ctype = (resp.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
                    ext = MEDIA_ALLOWED_TYPES.get(ctype)
                    if not ext:
                        self.log.warning(f"Media fetch rejected content type: {ctype or 'unknown'}")
                        return None
                    if resp.content_length is not None and resp.content_length > max_bytes:
                        self.log.warning("Media fetch rejected: image too large")
                        return None
                    chunks: List[bytes] = []
                    total = 0
                    async for chunk in resp.content.iter_chunked(16384):
                        total += len(chunk)
                        if total > max_bytes:
                            self.log.warning("Media fetch rejected: image too large")
                            return None
                        chunks.append(chunk)
                    raw = b"".join(chunks)
                    if not raw:
                        return None
                width, height = parse_image_dimensions(raw)
                if width <= 0 or height <= 0:
                    self.log.warning("Media fetch rejected: could not determine image dimensions")
                    return None
                if width > max_width or height > max_height:
                    self.log.warning(f"Media fetch rejected: dimensions {width}x{height} too large")
                    return None
                content_hash = hashlib.sha256(raw).hexdigest()
                by_content = await self._get_cached_media_by_content(content_hash)
                if by_content:
                    mxc = by_content["mxc"]
                else:
                    mxc = str(await self.client.upload_media(
                        raw,
                        mime_type=ctype,
                        filename=f"media-{url_hash[:12]}.{ext}",
                    ))
            except Exception as e:
                self.log.warning(f"Media fetch/upload failed: {type(e).__name__}: {e}")
                return None
            if not mxc.startswith("mxc://"):
                self.log.warning("Media upload returned an invalid URI")
                return None
            await self._store_cached_media(
                url_hash, mxc, width, height, ctype, content_hash=content_hash
            )
            dw, dh = self._media_display_dims(width, height, thumbnail=thumbnail)
            return {"mxc": mxc, "width": dw, "height": dh, "content_type": ctype}

    async def _prepare_embeds_media(self, embeds: Any) -> Any:
        if not isinstance(embeds, list) or not embeds:
            return embeds
        max_media = 4
        attempts = 0
        emoji_state = {"count": 0, "max": 8}
        out: List[Any] = []
        for emb in embeds:
            if isinstance(emb, Card):
                emb = emb.to_embed()
            if not isinstance(emb, dict):
                out.append(emb)
                continue
            copy = dict(emb)
            for key, label in (("image", "Image"), ("thumbnail", "Thumbnail")):
                media = emb.get(key)
                if not isinstance(media, dict):
                    continue
                url = media.get("url")
                if not isinstance(url, str) or not url.strip():
                    continue
                if attempts >= max_media:
                    continue
                attempts += 1
                resolved = await self._resolve_media_url(url, thumbnail=(key == "thumbnail"))
                if not resolved:
                    continue
                mcopy = dict(media)
                mcopy["_inline_media"] = {
                    "src": resolved["mxc"],
                    "width": resolved.get("width") or 0,
                    "height": resolved.get("height") or 0,
                    "alt": label,
                }
                copy[key] = mcopy
            for key, label in (("author", "Author"), ("footer", "Footer")):
                icon_obj = emb.get(key)
                if not isinstance(icon_obj, dict):
                    continue
                icon_url = icon_obj.get("icon_url")
                if not isinstance(icon_url, str) or not icon_url.strip():
                    continue
                if attempts >= max_media:
                    continue
                attempts += 1
                resolved = await self._resolve_media_url(icon_url, thumbnail=True)
                if resolved:
                    icopy = dict(icon_obj)
                    icopy["_inline_media"] = {
                        "src": resolved["mxc"],
                        "width": 24,
                        "height": 24,
                        "alt": label,
                    }
                    copy[key] = icopy
            if isinstance(copy.get("description"), str):
                copy["description"] = await self._resolve_discord_emojis(
                    copy["description"], "markdown", emoji_state
                )
            if isinstance(copy.get("fields"), list):
                new_fields = []
                for field in copy["fields"]:
                    if isinstance(field, dict):
                        fcopy = dict(field)
                        if isinstance(fcopy.get("value"), str):
                            fcopy["value"] = await self._resolve_discord_emojis(
                                fcopy["value"], "markdown", emoji_state
                            )
                        new_fields.append(fcopy)
                    else:
                        new_fields.append(field)
                copy["fields"] = new_fields
            out.append(copy)
        return out

    async def _resolve_profile_for_message(self, row: Dict[str, Any], data: Dict[str, Any]) -> Tuple[str, str, str]:
        label = (row.get("label") or row.get("name") or "").strip()
        stored_display = (row.get("displayname") or label or "").strip()
        stored_avatar = (row.get("avatar_url") or "").strip()
        profile_mode = (row.get("profile_mode") or "static").strip().lower()
        hook_name = (row.get("name") or "").strip()

        # Discord-style webhook fields (also usable by Slack-style payloads).
        if isinstance(data, dict):
            discord_username = data.get("username")
            if isinstance(discord_username, str) and discord_username.strip():
                uname = trim_utf8_bytes(discord_username.strip(), 255)
                stored_display = uname
                label = uname
            discord_avatar = data.get("avatar_url")
            if not (isinstance(discord_avatar, str) and discord_avatar.strip()):
                discord_avatar = data.get("icon_url")
            if isinstance(discord_avatar, str) and discord_avatar.strip():
                stored_avatar = discord_avatar.strip()

        pr = data.get("_profile") if isinstance(data, dict) else None
        if isinstance(pr, dict):
            o_id = pr.get("id")
            o_dn = pr.get("displayname")
            o_av = pr.get("avatar_url")
            if o_dn:
                stored_display = str(o_dn).strip()
            if o_id:
                label = str(o_id).strip()
            if o_av and isinstance(o_av, str):
                stored_avatar = o_av.strip()

        if profile_mode == "email_from":
            from_value = None
            candidate_paths = [
                ["from"],
                ["headers", "From"],
                ["email", "from"],
                ["gmail", "from"],
            ]
            for p in candidate_paths:
                t = data
                ok = True
                for k in p:
                    if isinstance(t, dict) and k in t:
                        t = t[k]
                    else:
                        ok = False
                        break
                if ok and t:
                    from_value = t
                    break

            name_from, addr_from = parse_email_from(from_value)
            if name_from:
                stored_display = name_from
            if addr_from:
                label = addr_from

        final_id = trim_utf8_bytes(label or hook_name or "hook", 255)
        final_dn = trim_utf8_bytes(stored_display or final_id, 255)
        final_av = await self._resolve_avatar_url(stored_avatar) if stored_avatar else ""
        return final_id, final_dn, final_av

    @staticmethod
    def _make_prefix_html(displayname: str) -> str:
        return f'<strong data-mx-profile-fallback>{html.escape(displayname)}: </strong>'

    @staticmethod
    def _wrap_html_with_prefix(inner: str, prefix: str, inject_into_p: bool = False) -> str:
        """Prepend `prefix` to already-HTML `inner`. When `inject_into_p` is
        true and `inner` opens with `<p>`, the prefix is injected inside
        that paragraph (so the markdown renderer's own `<p>` wrapper isn't
        double-wrapped). For other block-level openings emit
        `<p>prefix</p>inner`; for inline content emit `<p>prefix inner</p>`."""
        inner_stripped = inner.lstrip().lower()
        if inject_into_p and inner_stripped.startswith("<p"):
            # Use a callable replacement: `prefix` contains user-controlled
            # text (displayname) where backslashes/group refs would otherwise
            # be interpreted by re.sub and could raise or corrupt output.
            return re.sub(r"(?i)^(\s*<p\s*>)", lambda m: m.group(1) + prefix, inner, count=1)
        if any(inner_stripped.startswith(tag) for tag in MD_BLOCK_TAGS):
            return f"<p>{prefix}</p>{inner}"
        return f"<p>{prefix}{inner}</p>"

    def _build_plain_and_html(self, displayname: str, content: str, fmt: str, prefix_enabled: bool) -> Tuple[str, str]:
        if fmt == "html":
            inner = str(content)
            if prefix_enabled:
                html_body = self._wrap_html_with_prefix(inner, self._make_prefix_html(displayname))
                plain = f"{displayname}: {self._strip_html_to_plain(inner)}"
            else:
                html_body = inner
                plain = self._strip_html_to_plain(inner)
            return plain, html_body

        if fmt == "markdown":
            inner = markdown_to_html(str(content))
            plain_content = strip_embed_markers(str(content))
            if prefix_enabled:
                html_body = self._wrap_html_with_prefix(
                    inner, self._make_prefix_html(displayname), inject_into_p=True
                )
                plain = f"{displayname}: {plain_content}"
            else:
                html_body = inner
                plain = plain_content
            return plain, html_body

        # plaintext
        plain_content = str(content)
        esc = html.escape(plain_content)
        html_esc = esc.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "<br>")
        if prefix_enabled:
            html_body = f"<p>{self._make_prefix_html(displayname)}{html_esc}</p>"
            plain = f"{displayname}: {plain_content}"
        else:
            html_body = f"<p>{html_esc}</p>"
            plain = plain_content
        return plain, html_body


    def _strip_html_to_plain(self, html_in: str) -> str:
        s = re.sub(r"(?i)<\s*br\s*/?\s*>", "\n", html_in)
        s = re.sub(r"(?i)</\s*p\s*>", "\n", s)
        s = re.sub(r"(?i)<[^>]+>", "", s)
        s = html.unescape(s)
        return s

    def _capped_chunks(self, text: str) -> List[str]:
        """Split into Matrix-sized chunks, but cap how many events a single
        webhook request may emit so one oversized payload cannot flood the
        room on its own."""
        chunks = split_chunks(text)
        cap = int(self.config["max_chunks_per_message"] or 0)
        if cap > 0 and len(chunks) > cap:
            dropped = len(chunks) - cap
            chunks = chunks[:cap]
            chunks[-1] += f"\n… [truncated: {dropped} more chunk(s) dropped]"
        return chunks

    async def _claim_openwebui_delivery(
        self, row: Dict[str, Any], event_id: str, ttl_seconds: float
    ) -> bool:
        """Return True when this Open WebUI event id is new for this hook."""
        if not event_id or ttl_seconds <= 0:
            return True
        key = sha256_hex(
            f"openwebui\x00{row.get('room_id')}\x00{row.get('name')}\x00{event_id}"
        )
        now = now_ms()
        cutoff = now - int(ttl_seconds * 1000)
        try:
            await self.database.execute(
                "DELETE FROM webhook_dedupe WHERE created_ts < $1", cutoff
            )
            inserted = await self.database.fetchrow(
                "INSERT INTO webhook_dedupe (dedupe_key, created_ts) "
                "VALUES ($1, $2) ON CONFLICT(dedupe_key) DO NOTHING "
                "RETURNING dedupe_key",
                key, now,
            )
            return inserted is not None
        except Exception as e:
            # Do not drop notifications if dedupe storage is unavailable.
            self.log.warning(f"OpenWebUI dedupe check failed: {type(e).__name__}")
            return True

    async def _resolve_discord_emojis(
        self, text: Any, fmt: str = "markdown",
        state: Optional[Dict[str, int]] = None
    ) -> Any:
        if not isinstance(text, str) or "<" not in text:
            return text
        if fmt == "plaintext":
            return DISCORD_CUSTOM_EMOJI_RE.sub(lambda m: f":{m.group('name')}:", text)
        matches = list(DISCORD_CUSTOM_EMOJI_RE.finditer(text))
        if not matches:
            return text
        if state is None:
            state = {"count": 0, "max": 8}
        out: List[str] = []
        last = 0
        for m in matches:
            out.append(text[last:m.start()])
            last = m.end()
            name = m.group("name")
            if state.get("count", 0) >= state.get("max", 8):
                out.append(f":{name}:")
                continue
            state["count"] = state.get("count", 0) + 1
            ext = "gif" if m.group("anim") == "a" else "png"
            url = f"https://cdn.discordapp.com/emojis/{m.group('id')}.{ext}?size=64"
            resolved = await self._resolve_media_url(url)
            if resolved:
                out.append(_embed_image_token({
                    "src": resolved["mxc"],
                    "width": 24,
                    "height": 24,
                    "alt": name,
                }))
            else:
                out.append(f":{name}:")
        out.append(text[last:])
        return "".join(out)

    @staticmethod
    def _actions_to_components(actions: Any) -> List[Dict[str, Any]]:
        comps: List[Dict[str, Any]] = []
        if not isinstance(actions, list):
            return comps
        for act in actions:
            if not isinstance(act, Action):
                continue
            if act.kind == "select":
                comps.append({
                    "type": 3,
                    "placeholder": act.placeholder,
                    "options": [
                        {"label": opt, "value": opt} for opt in act.options if opt
                    ],
                })
            elif act.url:
                comps.append({
                    "type": 2, "style": 5, "label": act.label, "url": act.url,
                })
            else:
                comps.append({
                    "type": 2, "style": 1, "label": act.label,
                    "disabled": bool(act.disabled),
                })
        return comps

    async def _prepare_parts_media(self, parts: List[Any], fmt: str = "markdown") -> List[Any]:
        out: List[Any] = []
        max_media = 4
        attempts = 0
        emoji_state = {"count": 0, "max": 8}
        for part in copy.deepcopy(parts):
            if isinstance(part, CardPart):
                card = part.card
                for attr, label, is_thumb in (
                    ("image", "Image", False),
                    ("thumbnail", "Thumbnail", True),
                ):
                    media = getattr(card, attr, None)
                    if not isinstance(media, dict):
                        continue
                    url = media.get("url")
                    if not isinstance(url, str) or not url.strip():
                        continue
                    if attempts >= max_media:
                        continue
                    attempts += 1
                    resolved = await self._resolve_media_url(url, thumbnail=is_thumb)
                    if not resolved:
                        continue
                    mcopy = dict(media)
                    mcopy["_inline_media"] = {
                        "src": resolved["mxc"],
                        "width": resolved.get("width") or 0,
                        "height": resolved.get("height") or 0,
                        "alt": label,
                    }
                    setattr(card, attr, mcopy)
                for attr, label in (("author", "Author"), ("footer", "Footer")):
                    icon_obj = getattr(card, attr, None)
                    if not isinstance(icon_obj, dict):
                        continue
                    icon_url = icon_obj.get("icon_url")
                    if not isinstance(icon_url, str) or not icon_url.strip():
                        continue
                    if attempts >= max_media:
                        continue
                    attempts += 1
                    resolved = await self._resolve_media_url(icon_url, thumbnail=True)
                    if resolved:
                        icopy = dict(icon_obj)
                        icopy["_inline_media"] = {
                            "src": resolved["mxc"],
                            "width": 24,
                            "height": 24,
                            "alt": label,
                        }
                        setattr(card, attr, icopy)
                card.description = await self._resolve_discord_emojis(card.description, fmt, emoji_state)
                for field in card.fields:
                    if isinstance(field, dict) and isinstance(field.get("value"), str):
                        field["value"] = await self._resolve_discord_emojis(field["value"], fmt, emoji_state)
            elif isinstance(part, ImagePart):
                url = (part.url or "").strip()
                if url and attempts < max_media:
                    attempts += 1
                    resolved = await self._resolve_media_url(url, thumbnail=part.small)
                    if resolved:
                        part.inline_media = {
                            "src": resolved["mxc"],
                            "width": resolved.get("width") or 0,
                            "height": resolved.get("height") or 0,
                            "alt": part.alt or part.title or "Image",
                        }
            elif isinstance(part, TextPart):
                part.text = await self._resolve_discord_emojis(part.text, fmt, emoji_state)
            elif isinstance(part, PollPart):
                part.question = await self._resolve_discord_emojis(part.question, fmt, emoji_state)
                part.answers = [
                    await self._resolve_discord_emojis(a, fmt, emoji_state)
                    for a in part.answers
                ]
            out.append(part)
        return out

    def _render_image_part(self, part: ImagePart, fmt: str) -> str:
        label = part.title or part.alt or "Image"
        link_url = _safe_http_url(part.link_url) or _safe_http_url(part.url)
        if fmt == "plaintext":
            if link_url:
                return f"{label}: {link_url}" if label else link_url
            return label
        lines: List[str] = []
        inline = part.inline_media if isinstance(part.inline_media, dict) else None
        if inline and str(inline.get("src") or "").startswith("mxc://"):
            token = _embed_image_token({
                "src": inline["src"],
                "width": inline.get("width") or 0,
                "height": inline.get("height") or 0,
                "alt": part.alt or label,
            })
            if part.spoiler:
                token = "||" + token + "||"
            lines.append(token)
        if link_url:
            link_md = f"[{_escape_md_label(label)}]({link_url})"
            if part.spoiler and fmt != "plaintext":
                link_md = "||" + link_md + "||"
            lines.append(link_md)
        if not lines and label:
            lines.append(_escape_md_label(label))
        md = "\n".join(lines)
        if fmt == "html":
            return markdown_to_html(md)
        return md

    def _render_parts(self, parts: List[Any], fmt: str) -> str:
        rendered: List[str] = []
        for part in parts:
            if isinstance(part, TextPart):
                text = part.text or ""
                if not text.strip():
                    continue
                if fmt == "html":
                    rendered.append(markdown_to_html(text))
                elif fmt == "plaintext":
                    rendered.append(self._strip_html_to_plain(markdown_to_html(text)))
                else:
                    rendered.append(text)
            elif isinstance(part, CardPart):
                out = render_embeds([part.card], fmt)
                if out:
                    rendered.append(out)
            elif isinstance(part, DividerPart):
                if fmt == "html":
                    rendered.append("<hr>")
                elif fmt == "markdown":
                    rendered.append("---")
                else:
                    rendered.append("---")
            elif isinstance(part, ActionsPart):
                comps = self._actions_to_components(part.actions)
                out = render_components(comps, fmt)
                if out:
                    rendered.append(out)
            elif isinstance(part, ImagePart):
                out = self._render_image_part(part, fmt)
                if out:
                    rendered.append(out)
            elif isinstance(part, ContainerPart):
                if fmt == "plaintext":
                    out = self._render_parts(part.parts, "plaintext")
                    if out:
                        rendered.append(out)
                else:
                    inner = self._render_parts(part.parts, "markdown")
                    color = _embed_color_hex(part.color) if part.color is not None else None
                    if color:
                        swatch = _embed_color_mark("■", color)
                        inner = swatch + ("\n" + inner if inner else "")
                    block = "<!-- mx-embed-card -->\n" + inner + "\n<!-- /mx-embed-card -->"
                    rendered.append(markdown_to_html(block) if fmt == "html" else block)
            elif isinstance(part, PollPart):
                meta = []
                if part.duration:
                    meta.append(f"Duration: {part.duration}h")
                meta.append("Multiple choice: yes" if part.multiselect else "Single choice")
                card = Card(
                    title=f"Poll: {part.question}" if part.question else "Poll",
                    description=format_bullet_list(part.answers),
                    color=0x3498DB,
                    footer={"text": " • ".join(meta)} if meta else None,
                )
                out = render_embeds([card], fmt)
                if out:
                    rendered.append(out)
        sep = "\n" if fmt == "html" else "\n\n"
        return sep.join(rendered)

    async def _render_and_send(
        self, row: Dict[str, Any], data: Dict[str, Any],
        headers: Optional[Dict[str, Any]] = None
    ) -> Tuple[bool, Optional[str], Optional[Dict[str, Any]]]:
        room = RoomID(row["room_id"])
        parser_used = resolve_parser(row.get("parser"), headers, data)
        normalized: Optional[NormalizedMessage] = None
        if parser_used == "github":
            normalized = adapt_github(data, headers)
        elif parser_used == "slack":
            normalized = adapt_slack(data, headers)
        elif parser_used == "jira":
            normalized = adapt_jira(data, headers)
        elif parser_used == "discord":
            normalized = adapt_discord(data, headers)
        elif parser_used == "openwebui":
            normalized = adapt_openwebui(data, headers)
        if normalized is not None and normalized.source == "openwebui":
            event_id = str(normalized.meta.get("id") or "").strip()
            if event_id:
                raw_ttl = self.config.get("openwebui_dedupe_ttl_seconds", 3600)
                try:
                    ttl_seconds = float(3600 if raw_ttl is None else raw_ttl)
                except (TypeError, ValueError):
                    ttl_seconds = 3600.0
                fresh = await self._claim_openwebui_delivery(row, event_id, ttl_seconds)
                if not fresh:
                    return True, None, {
                        "event_id": None,
                        "event_ids": [],
                        "attachments": [],
                        "content": "",
                        "room_id": str(row["room_id"]),
                        "source": "openwebui",
                        "duplicate": True,
                    }
        fmt = (row["fmt"] or self.config["message_format"]).lower()
        msgtype = (row["msgtype"] or self.config["message_type"])
        prefix_enabled = bool(row.get("profile_prefix_fallback", True))
        allow_html = bool(self.config["allow_html_format"])
        if fmt == "html" and not allow_html:
            self.log.warning(
                f"Hook {row['room_id']}/{row['name']} has fmt=html but "
                f"allow_html_format is disabled; falling back to plaintext"
            )
            fmt = "plaintext"

        raw_files = data.get("_files")
        files = [f for f in raw_files if isinstance(f, dict)] if isinstance(raw_files, list) else []
        safe_data = json_safe_payload(data)
        text_to_send: Optional[str] = None
        text_fmt = fmt

        tpl_src = row["msg_tpl"]
        if tpl_src:
            try:
                tpl = self._get_template(tpl_src)
                rendered = tpl.render({"json": safe_data, "data": safe_data, "escape_md": escape_md})
            except Exception as e:
                self.log.error(f"Template render error for {row['room_id']}/{row['name']}: {e}")
                return False, "template_error", None
            text_to_send = rendered
        elif bool(row.get("raw", False)):
            raw_text = json.dumps(safe_data, ensure_ascii=False, indent=2)
            text_to_send = f"**Data received**\n```\n{raw_text}\n```"
            text_fmt = "markdown"
        elif "html" in data and data["html"] is not None and fmt == "html":
            text_to_send = str(data["html"])
            text_fmt = "html"
        else:
            if normalized is not None and normalized.parts:
                parts_input = normalized.parts
                if fmt in ("markdown", "html"):
                    parts_input = await self._prepare_parts_media(parts_input, fmt)
                text_to_send = self._render_parts(parts_input, fmt) or None
                text_fmt = "html" if fmt == "html" else fmt
            else:
                if normalized is not None:
                    body, title = normalized.content, None
                    embeds_source: Any = [c.to_embed() for c in normalized.embeds]
                    components_source: Any = normalized.components
                else:
                    body, title = extract_message(data)
                    embeds_source = data.get("embeds")
                    components_source = data.get("components")
                if fmt in ("markdown", "html"):
                    embeds_source = await self._prepare_embeds_media(embeds_source)
                    if body is not None and str(body).strip() != "":
                        body = await self._resolve_discord_emojis(str(body), fmt)
                embeds_text = render_embeds(embeds_source, fmt)
                parts: List[str] = []
                if body is not None and str(body).strip() != "":
                    text_out = str(body)
                    if title and fmt == "markdown":
                        text_out = f"**{title}**\n{text_out}"
                    elif title and fmt == "plaintext":
                        text_out = f"{title}\n{text_out}"
                    parts.append(text_out)
                if embeds_text:
                    parts.append(embeds_text)
                components_text = render_components(components_source, fmt)
                if components_text:
                    parts.append(components_text)
                if parts:
                    text_to_send = "\n\n".join(parts)
                elif not files:
                    raw_text = json.dumps(safe_data, ensure_ascii=False, indent=2)
                    text_to_send = f"**Data received**\n```\n{raw_text}\n```"
                    text_fmt = "markdown"

        event_ids: List[str] = []
        attachments: List[Dict[str, Any]] = []
        if text_to_send is not None:
            for chunk in self._capped_chunks(text_to_send):
                ok, err, event_id = await self._send_profiled_content(
                    room, row, chunk, text_fmt, msgtype, data, prefix_enabled
                )
                if not ok:
                    return False, err, None
                if event_id:
                    event_ids.append(event_id)
        if files:
            ok, err, sent_attachments = await self._send_attachments(
                room, row, files, data, prefix_enabled
            )
            if not ok:
                return False, err, None
            for att in sent_attachments:
                attachments.append(att)
                if att.get("id"):
                    event_ids.append(att["id"])

        if normalized is not None:
            response_content = normalized.content
            if not response_content and normalized.embeds:
                response_content = normalized.embeds[0].title
        else:
            body, _ = extract_message(data)
            if isinstance(data.get("content"), str):
                response_content = data["content"]
            elif body is not None:
                response_content = str(body)
            else:
                response_content = ""
        info = {
            "event_id": event_ids[0] if event_ids else None,
            "event_ids": event_ids,
            "attachments": attachments,
            "content": response_content,
            "room_id": str(room),
            "source": normalized.source if normalized is not None else "generic",
        }
        return True, None, info

    async def _send_attachments(
        self,
        room: RoomID,
        row: Dict[str, Any],
        files: List[Dict[str, Any]],
        data: Dict[str, Any],
        prefix_enabled: bool,
    ) -> Tuple[bool, Optional[str], List[Dict[str, Any]]]:
        try:
            prof_id, prof_dn, prof_av = await self._resolve_profile_for_message(row, data)
        except Exception as e:
            self.log.warning(
                f"Profile resolution failed for {row.get('room_id')}/{row.get('name')}: "
                f"{type(e).__name__}: {e}"
            )
            return False, "send_failed", []

        desc_by_name: Dict[str, str] = {}
        raw_atts = data.get("attachments") if isinstance(data, dict) else None
        if isinstance(raw_atts, list):
            for att in raw_atts:
                if not isinstance(att, dict):
                    continue
                desc = att.get("description")
                if not isinstance(desc, str) or not desc.strip():
                    continue
                aname = sanitize_filename(att.get("filename"))
                if aname:
                    desc_by_name[aname] = desc.strip()
        sent_attachments: List[Dict[str, Any]] = []
        for f in files:
            payload = f.get("data")
            if not isinstance(payload, (bytes, bytearray)):
                continue
            raw = bytes(payload)
            filename = sanitize_filename(f.get("filename"))
            ctype = str(f.get("content_type") or "application/octet-stream").split(";", 1)[0].strip().lower()
            if not ctype:
                ctype = "application/octet-stream"
            if ctype.startswith("image/"):
                media_type, info_cls = MessageType.IMAGE, ImageInfo
            elif ctype.startswith("audio/"):
                media_type, info_cls = MessageType.AUDIO, AudioInfo
            elif ctype.startswith("video/"):
                media_type, info_cls = MessageType.VIDEO, VideoInfo
            else:
                media_type, info_cls = MessageType.FILE, FileInfo
            try:
                mxc = str(await self.client.upload_media(raw, mime_type=ctype, filename=filename))
                caption = desc_by_name.get(filename) or desc_by_name.get(sanitize_filename(f.get("filename")))
                content_kwargs: Dict[str, Any] = {}
                if caption:
                    content_kwargs["body"] = caption
                    content_kwargs["format"] = Format.HTML
                    cap_html = html.escape(caption).replace("\n", "<br>")
                    content_kwargs["formatted_body"] = f"<p>{cap_html}</p>"
                else:
                    content_kwargs["body"] = filename
                mec = MediaMessageEventContent(
                    msgtype=media_type,
                    url=mxc,
                    filename=filename,
                    info=info_cls(mimetype=ctype, size=len(raw)),
                    **content_kwargs,
                )
                mec["com.beeper.per_message_profile"] = {
                    "id": prof_id,
                    "displayname": prof_dn,
                    "avatar_url": prof_av,
                    "has_fallback": bool(prefix_enabled),
                }
                event_id = await self.client.send_message(room, mec)
                sent_attachments.append({
                    "id": str(event_id) if event_id else "",
                    "filename": filename,
                    "size": len(raw),
                    "content_type": ctype,
                    "url": mxc,
                })
            except Exception as e:
                self.log.warning(
                    f"Attachment send failed for {row.get('room_id')}/{row.get('name')}: "
                    f"{type(e).__name__}: {e}"
                )
                self.log.debug("Attachment failure traceback:", exc_info=True)
                return False, "send_failed", []
        return True, None, sent_attachments

    async def _send_profiled_content(
        self,
        room: RoomID,
        row: Dict[str, Any],
        content: str,
        fmt: str,
        msgtype: str,
        data: Dict[str, Any],
        prefix_enabled: bool,
    ) -> Tuple[bool, Optional[str], Optional[str]]:
        try:
            prof_id, prof_dn, prof_av = await self._resolve_profile_for_message(row, data)
            plain, html_body = self._build_plain_and_html(prof_dn, content, fmt, prefix_enabled)

            mec = TextMessageEventContent(
                msgtype=msgtype,
                body=plain,
                format=Format.HTML,
                formatted_body=html_body,
            )
            mec["com.beeper.per_message_profile"] = {
                "id": prof_id,
                "displayname": prof_dn,
                "avatar_url": prof_av,
                "has_fallback": bool(prefix_enabled),
            }
            event_id = await self.client.send_message(room, mec)
            return True, None, str(event_id) if event_id else None
        except Exception as e:
            self.log.warning(
                f"Send failed for {row.get('room_id')}/{row.get('name')}: "
                f"{type(e).__name__}: {e}"
            )
            self.log.debug("Send failure traceback:", exc_info=True)
            return False, "send_failed", None

    # --------- TARGET ROOM HELPERS ---------

    async def _resolve_target_room(self, evt: MessageEvent, target: Optional[str]) -> Optional[RoomID]:
        if not target:
            return evt.room_id
        target = target.strip()
        if target.startswith("!"):
            return RoomID(target)
        if target.startswith("#"):
            try:
                res = await self.client.resolve_room_alias(RoomAlias(target))
                rid = getattr(res, "room_id", None) or res["room_id"]
                return RoomID(rid)
            except Exception as e:
                await self._reply(evt, f"Failed to resolve room alias `{target}`: {e}")
                return None
        await self._reply(evt, "Room target must be `!roomid` or `#alias` if provided.")
        return None

    def _maybe_peel_target(self, parts: List[str]) -> Tuple[List[str], Optional[str]]:
        if not parts:
            return parts, None
        last = parts[-1]
        if last.startswith("!") or last.startswith("#"):
            return parts[:-1], last
        return parts, None

    async def _check_read_access(self, evt: MessageEvent, room_id: RoomID) -> bool:
        """Read-only commands (list/show/profile show) targeting another
        room require the caller to actually be a member of that room, so
        arbitrary users cannot enumerate hooks in rooms they are not in."""
        if room_id == evt.room_id:
            return True
        if evt.sender in set(self.config["adminlist"] or []):
            return True
        mem = await self._get_membership(room_id, evt.sender)
        if mem != "join":
            await self._reply(evt, f"You must be a member of `{room_id}` to view its hooks.")
            return False
        return True

    async def _check_admin_here(self, evt: MessageEvent, room_id: Optional[RoomID] = None) -> bool:
        rid = room_id or evt.room_id
        remote = rid != evt.room_id
        in_adminlist = evt.sender in set(self.config["adminlist"] or [])
        if not in_adminlist and self.config["restrict_admin_to_local"] and not self._is_local(evt.sender):
            await self._reply(evt, "Only local users are allowed to do this.")
            return False
        # Applies to adminlist users too: a hook bound to a room the bot is
        # not in can never deliver.
        if remote:
            bot_mem = await self._get_membership(rid, self.client.mxid)
            if bot_mem != "join":
                await self._reply(evt, f"Bot is not joined to target room `{rid}`.")
                return False
        if in_adminlist:
            return True
        # Power levels outlive membership: someone who left the room keeps
        # their entry in m.room.power_levels, so PL alone is not enough.
        if remote and await self._get_membership(rid, evt.sender) != "join":
            await self._reply(evt, f"You must be a member of target room `{rid}` to manage its hooks.")
            return False
        if not await self._has_required_pl(rid, evt.sender):
            where = f"target room `{rid}`" if remote else "this room"
            await self._reply(evt, f"You need power level ≥ {self.config['pl_required']} in {where}.")
            return False
        return True

    # ---- m.notice helpers for command output ----
    async def _reply(self, evt: MessageEvent, text: str, markdown: bool = False):
        """Reply to a command as m.notice so phone clients don't push-notify.
        Renders markdown to HTML when `markdown=True`."""
        if markdown:
            content = TextMessageEventContent(
                msgtype="m.notice",
                body=text,
                format=Format.HTML,
                formatted_body=markdown_to_html(text),
            )
        else:
            content = TextMessageEventContent(msgtype="m.notice", body=text)
        content.set_reply(evt)
        return await self.client.send_message(evt.room_id, content)

    async def _notice(self, room_id: RoomID, text: str, markdown: bool = False):
        """Send a notice into a room without a reply relation."""
        if markdown:
            return await self.client.send_markdown(room_id, text, msgtype="m.notice")
        return await self.client.send_notice(room_id, text)
