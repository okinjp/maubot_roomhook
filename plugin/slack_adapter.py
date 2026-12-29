"""Slack incoming-webhook / Block Kit adapter."""

from datetime import datetime, timezone
import html
import re
from typing import Any, Dict, List, Optional

from .payloads import (
    COLOR_AMBER,
    COLOR_GREEN,
    COLOR_RED,
    Action,
    ActionsPart,
    Card,
    CardPart,
    DividerPart,
    ImagePart,
    NormalizedMessage,
    TextPart,
    _md_escape,
    _one_line,
    _safe_url,
    _truncate,
    format_bullet_list,
)

SLACK_COLORS = {
    "good": COLOR_GREEN,
    "warning": COLOR_AMBER,
    "danger": COLOR_RED,
}
SLACK_TEXT_LIMIT = 3000


def _plain_to_md(text: Any) -> str:
    s = _md_escape(_truncate(text, 4000)).replace("\r\n", "\n").replace("\r", "\n")
    out = []
    for line in s.split("\n"):
        if re.match(r"^\s*(?:#{1,6}\s|>|[-*+]\s|\d+\.\s|```)", line):
            line = "\\" + line
        out.append(line)
    return "\n".join(out)


def _slack_ts_to_iso(ts: Any) -> Optional[str]:
    if ts is None:
        return None
    raw = str(ts).strip()
    if not raw:
        return None
    try:
        sec = float(raw)
        dt = datetime.fromtimestamp(sec, tz=timezone.utc)
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    except Exception:
        return raw if re.match(r"^\d{4}-\d{2}-\d{2}", raw) else None


_TOKEN_RE = re.compile(r"\x01SLK(\d+)\x02")


def slack_mrkdwn_to_markdown(text: Any) -> str:
    """Convert Slack mrkdwn to the canonical Markdown subset."""
    if text is None:
        return ""
    s = str(text).replace("\r\n", "\n").replace("\r", "\n")
    s = html.unescape(s)
    stash: List[str] = []

    def _stash(value: str) -> str:
        token = f"\x01SLK{len(stash)}\x02"
        stash.append(value)
        return token

    # Protect code blocks and inline code from formatting/link conversion.
    s = re.sub(r"```([\s\S]*?)```", lambda m: _stash("```" + m.group(1) + "```"), s)
    s = re.sub(r"`([^`\n]+)`", lambda m: _stash("`" + m.group(1) + "`"), s)

    def _link_repl(m):
        inner = m.group(1)
        if inner.startswith(("http://", "https://")):
            url, sep, label = inner.partition("|")
            if _safe_url(url):
                if sep and label:
                    return f"[{_md_escape(label)}]({url})"
                return url
            return _md_escape(inner)
        if inner.startswith("mailto:"):
            addr, sep, label = inner.partition("|")
            if sep and label:
                return f"[{_md_escape(label)}]({addr})"
            return _md_escape(addr)
        if inner.startswith("#"):
            chan, sep, label = inner.partition("|")
            return _md_escape("#" + (label or chan[1:]))
        if inner.startswith("@"):
            user, sep, label = inner.partition("|")
            return _md_escape("@" + (label or user[1:]))
        if inner.startswith("!subteam^"):
            team, sep, label = inner.partition("|")
            return _md_escape("@" + (label.lstrip("@") if label else team))
        if inner.startswith("!"):
            name, sep, label = inner.partition("|")
            key = name[1:].split("^", 1)[0]
            if key in ("here", "channel", "everyone"):
                return "@" + key
            return _md_escape(label or name)
        return _md_escape(inner)

    s = re.sub(r"<([^>\n]+)>", _link_repl, s)

    # Slack emphasis uses single markers; avoid turning already-doubled
    # Markdown markers into triple markers.
    s = re.sub(r"(?<!\*)\*([^*\n]+)\*(?!\*)", r"**\1**", s)
    s = re.sub(r"(?<![_\w])_([^_\n]+)_(?![_\w])", r"*\1*", s)
    s = re.sub(r"(?<!~)~([^~\n]+)~(?!~)", r"~~\1~~", s)

    def _restore(m):
        idx = int(m.group(1))
        return stash[idx] if 0 <= idx < len(stash) else ""

    return _TOKEN_RE.sub(_restore, s)


def _text_obj(obj: Any, *, plain: bool = False) -> str:
    if isinstance(obj, str):
        return _plain_to_md(obj) if plain else slack_mrkdwn_to_markdown(obj)
    if not isinstance(obj, dict):
        return ""
    text = obj.get("text")
    typ = str(obj.get("type") or "mrkdwn").lower()
    if typ == "plain_text" or plain:
        return _plain_to_md(text)
    if typ == "mrkdwn":
        return slack_mrkdwn_to_markdown(text)
    return _plain_to_md(text)


def _raw_text(obj: Any) -> str:
    if isinstance(obj, str):
        return obj
    if isinstance(obj, dict):
        text = obj.get("text")
        return "" if text is None else str(text)
    return ""


def _select_action(comp: Dict[str, Any]) -> Optional[Action]:
    placeholder = _raw_text(comp.get("placeholder"))
    options: List[str] = []
    opts = comp.get("options")
    if isinstance(opts, list):
        for opt in opts:
            if not isinstance(opt, dict):
                continue
            label = _raw_text(opt.get("text"))
            if label:
                options.append(label)
    if not placeholder and not options:
        return None
    return Action(kind="select", placeholder=placeholder, options=options)


def _button_action(comp: Dict[str, Any]) -> Optional[Action]:
    label = _raw_text(comp.get("text"))
    url = _safe_url(comp.get("url"))
    if not label and url:
        label = url
    if not label:
        return None
    return Action(kind="button", label=label, url=url)


def _components_to_actions(elements: Any) -> List[Action]:
    actions: List[Action] = []
    if not isinstance(elements, list):
        return actions
    for comp in elements:
        if not isinstance(comp, dict):
            continue
        typ = str(comp.get("type") or "").lower()
        if typ == "button":
            act = _button_action(comp)
            if act:
                actions.append(act)
        elif typ in (
            "static_select", "external_select", "users_select", "channels_select",
            "conversations_select", "overflow", "datepicker", "timepicker",
        ):
            act = _select_action(comp)
            if act:
                actions.append(act)
    return actions


def _rich_text_inline(elements: Any) -> str:
    if not isinstance(elements, list):
        return ""
    out: List[str] = []
    for el in elements:
        if not isinstance(el, dict):
            continue
        typ = str(el.get("type") or "").lower()
        if typ == "text":
            raw = str(el.get("text") or "")
            style = el.get("style") if isinstance(el.get("style"), dict) else {}
            if style.get("code"):
                segment = "`" + raw.replace("`", "") + "`"
            else:
                segment = _md_escape(raw)
                if style.get("bold"):
                    segment = f"**{segment}**"
                if style.get("italic"):
                    segment = f"*{segment}*"
                if style.get("strike"):
                    segment = f"~~{segment}~~"
            out.append(segment)
        elif typ == "link":
            url = _safe_url(el.get("url"))
            label = el.get("text") or el.get("url") or ""
            if url:
                out.append(f"[{_md_escape(label)}]({url})")
            else:
                out.append(_md_escape(label))
        elif typ == "user":
            name = el.get("user_name") or el.get("user_id") or "user"
            out.append(_md_escape("@" + str(name)))
        elif typ == "channel":
            name = el.get("channel_name") or el.get("channel_id") or "channel"
            out.append(_md_escape("#" + str(name)))
        elif typ == "broadcast":
            out.append("@" + _md_escape(el.get("range") or "here"))
        elif typ == "emoji":
            out.append(":" + _md_escape(el.get("name") or "emoji") + ":")
        elif typ == "date":
            ts = el.get("timestamp")
            try:
                dt = datetime.fromtimestamp(int(ts), tz=timezone.utc)
                out.append(el.get("format") or dt.strftime("%Y-%m-%d %H:%M UTC"))
            except Exception:
                out.append(_md_escape(el.get("fallback") or ts or ""))
        elif typ == "usergroup":
            name = el.get("usergroup_name") or el.get("usergroup_id") or "team"
            out.append(_md_escape("@" + str(name)))
        else:
            if el.get("text"):
                out.append(_md_escape(el.get("text")))
    return "".join(out)


def _rich_text_to_markdown(block: Dict[str, Any], depth: int = 0) -> str:
    if depth > 10:
        return ""
    elements = block.get("elements")
    if not isinstance(elements, list):
        return ""
    lines: List[str] = []
    for el in elements:
        if not isinstance(el, dict):
            continue
        typ = str(el.get("type") or "").lower()
        if typ == "rich_text_section":
            lines.append(_rich_text_inline(el.get("elements")))
        elif typ == "rich_text_list":
            style = str(el.get("style") or "bullet").lower()
            indent = "  " * max(0, int(el.get("indent") or 0))
            items = el.get("elements")
            if isinstance(items, list):
                for idx, item in enumerate(items, 1):
                    if isinstance(item, dict):
                        if item.get("type") == "rich_text_section":
                            text = _rich_text_inline(item.get("elements"))
                        else:
                            text = _rich_text_to_markdown(item, depth + 1)
                    else:
                        text = _md_escape(item)
                    prefix = f"{idx}. " if style == "ordered" else "- "
                    lines.append(f"{indent}{prefix}{text}")
        elif typ == "rich_text_preformatted":
            content = _rich_text_plain(el.get("elements"))
            lines.append("```\n" + content + "\n```")
        elif typ == "rich_text_quote":
            inner = _rich_text_inline(el.get("elements"))
            lines.append("\n".join("> " + line for line in inner.split("\n")))
        else:
            lines.append(_rich_text_inline([el]))
    return "\n".join(lines)


def _rich_text_plain(elements: Any) -> str:
    if not isinstance(elements, list):
        return ""
    out = []
    for el in elements:
        if isinstance(el, dict):
            if el.get("type") == "text":
                out.append(str(el.get("text") or ""))
            elif el.get("type") == "link":
                out.append(str(el.get("url") or el.get("text") or ""))
            else:
                out.append(str(el.get("text") or ""))
        elif el is not None:
            out.append(str(el))
    return "".join(out)


def _image_part_from(obj: Any) -> Optional[ImagePart]:
    if not isinstance(obj, dict):
        return None
    url = _safe_url(obj.get("image_url") or obj.get("url"))
    if not url:
        return None
    title = _raw_text(obj.get("title")) if isinstance(obj.get("title"), dict) else str(obj.get("title") or "")
    alt = str(obj.get("alt_text") or obj.get("alt") or title or "image")
    return ImagePart(url=url, alt=_one_line(alt, 256), title=_one_line(title, 256))


def _table_block_to_md(block: Dict[str, Any]) -> str:
    rows = block.get("rows")
    if not isinstance(rows, list):
        return ""
    lines: List[str] = []
    for row in rows[:50]:
        if not isinstance(row, list):
            continue
        cells: List[str] = []
        for cell in row[:20]:
            if isinstance(cell, dict):
                ctype = str(cell.get("type") or "").lower()
                if ctype == "rich_text":
                    cells.append(_rich_text_to_markdown(cell))
                else:
                    cells.append(_plain_to_md(cell.get("text") or cell.get("value") or ""))
            else:
                cells.append(_plain_to_md(cell))
        if cells:
            lines.append(" | ".join(cells))
    return "\n".join(lines)


def _blocks_to_parts(blocks: Any) -> List[Any]:
    parts: List[Any] = []
    if not isinstance(blocks, list):
        return parts
    for block in blocks:
        if not isinstance(block, dict):
            continue
        typ = str(block.get("type") or "").lower()
        if typ == "header":
            title = _text_obj(block.get("text"), plain=True)
            if title:
                parts.append(TextPart(text=f"### {title}", style="header"))
        elif typ == "section":
            text = _text_obj(block.get("text"))
            if text:
                parts.append(TextPart(text=text))
            fields = block.get("fields")
            if isinstance(fields, list):
                ftexts = [_text_obj(f) for f in fields]
                ftexts = [f for f in ftexts if f]
                if ftexts:
                    parts.append(TextPart(text=format_bullet_list(ftexts)))
            accessory = block.get("accessory")
            if isinstance(accessory, dict):
                atype = str(accessory.get("type") or "").lower()
                if atype == "image":
                    img = _image_part_from(accessory)
                    if img:
                        parts.append(img)
                elif atype == "button":
                    act = _button_action(accessory)
                    if act:
                        parts.append(ActionsPart([act]))
                else:
                    act = _select_action(accessory)
                    if act:
                        parts.append(ActionsPart([act]))
        elif typ == "context":
            elements = block.get("elements")
            texts: List[str] = []
            images: List[ImagePart] = []
            if isinstance(elements, list):
                for el in elements:
                    if isinstance(el, dict) and el.get("type") == "image":
                        img = _image_part_from(el)
                        if img:
                            images.append(img)
                    else:
                        val = _text_obj(el)
                        if val:
                            texts.append(val)
            if texts:
                parts.append(TextPart(text="-# " + " • ".join(texts), style="context"))
            parts.extend(images)
        elif typ == "divider":
            parts.append(DividerPart())
        elif typ == "image":
            img = _image_part_from(block)
            if img:
                parts.append(img)
        elif typ == "actions":
            acts = _components_to_actions(block.get("elements"))
            if acts:
                parts.append(ActionsPart(acts))
        elif typ == "rich_text":
            text = _rich_text_to_markdown(block)
            if text:
                parts.append(TextPart(text=text))
        elif typ == "input":
            label = _text_obj(block.get("label"), plain=True)
            hint = _text_obj(block.get("hint"), plain=True)
            elem = block.get("element") if isinstance(block.get("element"), dict) else {}
            placeholder = _raw_text(elem.get("placeholder"))
            lines: List[str] = []
            if label:
                lines.append(f"**{label}**")
            if hint:
                lines.append(hint)
            if placeholder:
                lines.append(f"*{placeholder}*")
            if lines:
                parts.append(TextPart(text="\n".join(lines)))
        elif typ == "file":
            ext = _raw_text(block.get("external_id"))
            src = _raw_text(block.get("source"))
            url = _safe_url(block.get("url"))
            label = ext or _raw_text(block.get("file_id")) or src or "file"
            if url:
                parts.append(TextPart(text=f"📎 [{_md_escape(label)}]({url})"))
            else:
                parts.append(TextPart(text=f"📎 {_plain_to_md(label)}"))
        elif typ == "video":
            title = _raw_text(block.get("title"))
            url = _safe_url(block.get("title_url"))
            desc = _raw_text(block.get("description"))
            line = f"[{_md_escape(title or 'Video')}]({url})" if url else _plain_to_md(title or "Video")
            if desc:
                line += "\n" + _plain_to_md(desc)
            parts.append(TextPart(text=line))
            thumb = _image_part_from({
                "image_url": block.get("thumbnail_url"),
                "alt_text": title or "video thumbnail",
            })
            if thumb:
                parts.append(thumb)
        elif typ == "table":
            text = _table_block_to_md(block)
            if text:
                parts.append(TextPart(text=text))
        # Unknown blocks are ignored; top-level text is used as fallback.
    return parts


def _attachment_to_card(att: Dict[str, Any]) -> Optional[Card]:
    title = _truncate(att.get("title"), 256)
    text = _truncate(att.get("text"), SLACK_TEXT_LIMIT)
    pretext = _truncate(att.get("pretext"), SLACK_TEXT_LIMIT)
    fallback = _truncate(att.get("fallback"), SLACK_TEXT_LIMIT)
    desc_parts = []
    if pretext:
        desc_parts.append(slack_mrkdwn_to_markdown(pretext))
    if text:
        desc_parts.append(slack_mrkdwn_to_markdown(text))
    description = "\n\n".join(desc_parts) or (
        slack_mrkdwn_to_markdown(fallback) if fallback else ""
    )
    fields: List[Dict[str, Any]] = []
    raw_fields = att.get("fields")
    if isinstance(raw_fields, list):
        for f in raw_fields:
            if not isinstance(f, dict):
                continue
            fname = _truncate(f.get("title"), 256)
            fval = slack_mrkdwn_to_markdown(_truncate(f.get("value"), 1024))
            if fname or fval:
                fields.append({
                    "name": fname or "Field",
                    "value": fval,
                    "inline": bool(f.get("short")),
                })
    color_raw = att.get("color")
    color: Any = None
    if isinstance(color_raw, str):
        c = color_raw.strip()
        if c.lower() in SLACK_COLORS:
            color = SLACK_COLORS[c.lower()]
        elif re.fullmatch(r"#[0-9A-Fa-f]{6}", c):
            color = c.upper()
    author = None
    if att.get("author_name"):
        author = {"name": _truncate(att.get("author_name"), 256)}
        aurl = _safe_url(att.get("author_link"))
        if aurl:
            author["url"] = aurl
    image_url = _safe_url(att.get("image_url"))
    thumb_url = _safe_url(att.get("thumb_url"))
    title_url = _safe_url(att.get("title_link"))
    footer_text = _truncate(att.get("footer"), 2048)
    footer = {"text": footer_text} if footer_text else None
    ts = _slack_ts_to_iso(att.get("ts"))
    if not any([title, description, fields, image_url, thumb_url, footer]):
        return None
    return Card(
        title=title,
        title_url=title_url,
        description=description,
        color=color,
        fields=fields,
        author=author,
        footer=footer,
        timestamp=ts,
        image={"url": image_url} if image_url else None,
        thumbnail={"url": thumb_url} if thumb_url else None,
    )


def adapt_slack(data: Dict[str, Any], headers: Optional[Dict[str, Any]] = None) -> NormalizedMessage:
    data = data if isinstance(data, dict) else {}
    parts: List[Any] = []
    profile: Dict[str, str] = {}
    username = data.get("username")
    if isinstance(username, str) and username.strip():
        profile["username"] = username.strip()
    icon_url = data.get("icon_url")
    if isinstance(icon_url, str) and icon_url.strip():
        profile["avatar_url"] = icon_url.strip()

    blocks = data.get("blocks")
    block_parts = _blocks_to_parts(blocks) if isinstance(blocks, list) else []
    if block_parts:
        parts.extend(block_parts)
    else:
        fallback_text = data.get("text")
        if isinstance(fallback_text, str) and fallback_text.strip():
            parts.append(TextPart(text=slack_mrkdwn_to_markdown(fallback_text)))

    attachments = data.get("attachments")
    if isinstance(attachments, list):
        for att in attachments:
            if isinstance(att, dict):
                card = _attachment_to_card(att)
                if card:
                    parts.append(CardPart(card))

    if not parts:
        text = data.get("text")
        if isinstance(text, str) and text.strip():
            parts.append(TextPart(text=slack_mrkdwn_to_markdown(text)))

    embeds = [p.card for p in parts if isinstance(p, CardPart)]
    content = ""
    for p in parts:
        if isinstance(p, TextPart) and p.text:
            content = p.text
            break
    return NormalizedMessage(
        source="slack",
        content=content,
        embeds=embeds,
        parts=parts,
        profile=profile,
        meta={
            "block_kit": isinstance(blocks, list) and bool(blocks),
            "attachments": len(embeds),
        },
    )
