"""Jira Cloud webhook adapter and Atlassian Document Format (ADF) converter."""

from datetime import datetime, timezone
import re
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote, urlsplit

from .payloads import (
    COLOR_AMBER,
    COLOR_BLUE,
    COLOR_GRAY,
    COLOR_GREEN,
    COLOR_RED,
    Card,
    CardPart,
    NormalizedMessage,
    _md_escape,
    _one_line,
    _safe_url,
    _truncate,
    format_bullet_list,
)

ADF_MAX_DEPTH = 32
ADF_MAX_NODES = 3000


def _plain_to_md(text: Any) -> str:
    s = _md_escape(_truncate(text, 4000)).replace("\r\n", "\n").replace("\r", "\n")
    out = []
    for line in s.split("\n"):
        if re.match(r"^\s*(?:#{1,6}\s|>|[-*+]\s|\d+\.\s|```)", line):
            line = "\\" + line
        out.append(line)
    return "\n".join(out)


def _timestamp_iso(value: Any, *, ms: bool = False) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            sec = float(value) / (1000.0 if ms else 1.0)
            return datetime.fromtimestamp(sec, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        except Exception:
            return None
    raw = str(value).strip()
    if not raw:
        return None
    if re.fullmatch(r"\d+(?:\.\d+)?", raw):
        try:
            sec = float(raw) / (1000.0 if ms else 1.0)
            return datetime.fromtimestamp(sec, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        except Exception:
            return None
    if re.match(r"^\d{4}-\d{2}-\d{2}", raw):
        return raw
    return None


def _obj_name(value: Any) -> str:
    if isinstance(value, dict):
        for key in ("displayName", "name", "value", "key"):
            val = value.get(key)
            if isinstance(val, str) and val.strip():
                return _one_line(val, 120)
        return ""
    if isinstance(value, str):
        return _one_line(value, 120)
    return ""


def _adf_plain_text(node: Any, state: Dict[str, int], depth: int = 0) -> str:
    if not isinstance(node, dict) or depth > ADF_MAX_DEPTH:
        return ""
    state["count"] += 1
    if state["count"] > ADF_MAX_NODES:
        return ""
    if node.get("type") == "text":
        return str(node.get("text") or "")
    if node.get("type") == "hardBreak":
        return "\n"
    children = node.get("content")
    if isinstance(children, list):
        return "".join(_adf_plain_text(c, state, depth + 1) for c in children)
    return ""


def _adf_inline_children(children: Any, state: Dict[str, int], depth: int) -> str:
    if not isinstance(children, list):
        return ""
    return "".join(_adf_node(c, state, depth + 1) for c in children if isinstance(c, dict))


def _adf_block_children(children: Any, state: Dict[str, int], depth: int) -> str:
    if not isinstance(children, list):
        return ""
    pieces: List[str] = []
    for child in children:
        if not isinstance(child, dict):
            continue
        piece = _adf_node(child, state, depth + 1)
        if piece.strip():
            pieces.append(piece.strip("\n"))
        if state["count"] > ADF_MAX_NODES:
            pieces.append("…")
            break
    return "\n\n".join(pieces)


def _adf_text_node(node: Dict[str, Any]) -> str:
    raw = str(node.get("text") or "")
    marks = node.get("marks") if isinstance(node.get("marks"), list) else []
    mark_types = [
        str(m.get("type") or "").lower()
        for m in marks if isinstance(m, dict)
    ]
    if "code" in mark_types:
        segment = "`" + raw.replace("`", "'") + "`"
    else:
        segment = _md_escape(raw)
    for mark in marks:
        if not isinstance(mark, dict):
            continue
        mtype = str(mark.get("type") or "").lower()
        attrs = mark.get("attrs") if isinstance(mark.get("attrs"), dict) else {}
        if mtype == "strong":
            segment = f"**{segment}**"
        elif mtype == "em":
            segment = f"*{segment}*"
        elif mtype == "strike":
            segment = f"~~{segment}~~"
        elif mtype == "underline":
            segment = f"__{segment}__"
        elif mtype == "link":
            href = attrs.get("href")
            if isinstance(href, str) and re.match(r"^(https?://|mailto:)", href, re.IGNORECASE):
                segment = f"[{segment}]({href})"
    return segment


def _adf_node(node: Dict[str, Any], state: Dict[str, int], depth: int = 0) -> str:
    if not isinstance(node, dict):
        return ""
    if depth > ADF_MAX_DEPTH:
        return ""
    state["count"] += 1
    if state["count"] > ADF_MAX_NODES:
        return ""
    typ = str(node.get("type") or "").lower()
    attrs = node.get("attrs") if isinstance(node.get("attrs"), dict) else {}
    children = node.get("content")

    if typ == "doc":
        return _adf_block_children(children, state, depth)
    if typ == "paragraph":
        return _adf_inline_children(children, state, depth)
    if typ == "heading":
        try:
            level = max(1, min(6, int(attrs.get("level") or 1)))
        except Exception:
            level = 1
        text = _adf_inline_children(children, state, depth)
        return f"{'#' * level} {text}" if text else ""
    if typ == "text":
        return _adf_text_node(node)
    if typ == "hardBreak":
        return "\n"
    if typ == "rule":
        return "---"
    if typ in ("bulletlist", "orderedlist"):
        items = children if isinstance(children, list) else []
        lines: List[str] = []
        for idx, item in enumerate(items, 1):
            if not isinstance(item, dict):
                continue
            inner = _adf_block_children(item.get("content"), state, depth + 1)
            prefix = f"{idx}. " if typ == "orderedlist" else "- "
            inner_lines = inner.split("\n") if inner else [""]
            lines.append(prefix + inner_lines[0])
            for extra in inner_lines[1:]:
                lines.append("  " + extra)
        return "\n".join(lines)
    if typ == "listitem":
        return _adf_block_children(children, state, depth)
    if typ == "blockquote":
        inner = _adf_block_children(children, state, depth)
        return "\n".join(("> " + line).rstrip() for line in inner.split("\n"))
    if typ == "codeblock":
        language = _one_line(attrs.get("language"), 40)
        raw = _adf_plain_text(node, state, depth)
        return f"```{language}\n{raw}\n```"
    if typ == "mention":
        return "@" + _md_escape(_one_line(attrs.get("text") or attrs.get("id") or "user", 120))
    if typ == "emoji":
        text = attrs.get("text")
        if isinstance(text, str) and text:
            return text
        short = _one_line(attrs.get("shortName") or "emoji", 80)
        return f":{short}:"
    if typ == "date":
        ms = attrs.get("timestamp")
        try:
            dt = datetime.fromtimestamp(int(ms) / 1000.0, tz=timezone.utc)
            return dt.strftime("%Y-%m-%d")
        except Exception:
            return ""
    if typ == "status":
        return "**[" + _md_escape(_one_line(attrs.get("text") or "status", 60)) + "]**"
    if typ in ("inlinecard", "blockcard", "embedcard"):
        url = _safe_url(attrs.get("url"))
        label = _one_line(attrs.get("title") or url or "link", 200)
        rendered = f"[{_md_escape(label)}]({url})" if url else _md_escape(label)
        return rendered
    if typ == "media":
        url = _safe_url(attrs.get("url"))
        if url:
            return f"[Image]({url})"
        return "[media]"
    if typ in ("mediasingle", "mediagroup"):
        parts = []
        if isinstance(children, list):
            for c in children:
                if isinstance(c, dict):
                    val = _adf_node(c, state, depth + 1)
                    if val:
                        parts.append(val)
        return " ".join(parts)
    if typ == "table":
        rows = children if isinstance(children, list) else []
        lines: List[str] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            cells: List[str] = []
            rchildren = row.get("content")
            if isinstance(rchildren, list):
                for cell in rchildren:
                    if not isinstance(cell, dict):
                        continue
                    cells.append(_adf_inline_children(cell.get("content"), state, depth + 1))
            if cells:
                lines.append(" | ".join(cells))
        return "\n".join(lines)
    if typ in ("panel", "nestedexpand"):
        inner = _adf_block_children(children, state, depth)
        label = _one_line(attrs.get("panelType") or attrs.get("title") or "", 60)
        if label:
            inner = f"**{_md_escape(label)}**\n\n{inner}".strip()
        return "\n".join(("> " + line).rstrip() for line in inner.split("\n")) if typ == "panel" else inner
    if typ == "expand":
        title = _one_line(attrs.get("title") or "", 120)
        inner = _adf_block_children(children, state, depth)
        return (f"**{_md_escape(title)}**\n\n{inner}" if title else inner).strip()
    if typ == "tasklist":
        items = children if isinstance(children, list) else []
    elif typ == "taskitem":
        items = [node]
    else:
        items = []
    if typ in ("tasklist", "taskitem"):
        lines = []
        for it in items:
            if not isinstance(it, dict):
                continue
            state_attr = it.get("attrs") if isinstance(it.get("attrs"), dict) else {}
            done = str(state_attr.get("state") or "").upper() == "DONE"
            inner = _adf_block_children(it.get("content"), state, depth + 1)
            lines.append(f"- [{'x' if done else ' '}] {inner}".rstrip())
        return "\n".join(lines)
    if typ == "decisionitem":
        inner = _adf_block_children(children, state, depth + 1)
        return f"- **Decision:** {inner}".rstrip()
    if typ == "decisionlist":
        lines = []
        for item in children if isinstance(children, list) else []:
            if isinstance(item, dict):
                val = _adf_node(item, state, depth + 1)
                if val:
                    lines.append(val)
        return "\n".join(lines)
    if typ == "caption":
        inner = _adf_inline_children(children, state, depth)
        return f"_{inner}_" if inner else ""
    if typ == "extension":
        text = attrs.get("text")
        url = _safe_url(attrs.get("url"))
        if url:
            return f"[{_md_escape(text or url)}]({url})"
        return _md_escape(str(text or ""))
    if isinstance(children, list):
        # Unknown block/inline node: recurse and preserve text safely.
        rendered = _adf_inline_children(children, state, depth)
        return rendered
    text = node.get("text")
    return _md_escape(text) if isinstance(text, str) else ""


def adf_to_markdown(node: Any, max_chars: int = 4000) -> str:
    if not isinstance(node, dict) or not node:
        return ""
    state = {"count": 0}
    out = _adf_node(node, state, 0).replace("\r\n", "\n").replace("\r", "\n")
    out = re.sub(r"\n{3,}", "\n\n", out).strip()
    if max_chars > 0 and len(out) > max_chars:
        out = out[: max(0, max_chars - 1)].rstrip() + "…"
    return out


def _jira_browse_url(issue: Dict[str, Any]) -> str:
    key = _one_line(issue.get("key"), 100)
    if not key:
        return ""
    self_url = _safe_url(issue.get("self"))
    if not self_url:
        return ""
    try:
        parsed = urlsplit(self_url)
        path = parsed.path or ""
        idx = path.find("/rest/")
        base_path = path[:idx] if idx >= 0 else ""
        base = f"{parsed.scheme}://{parsed.netloc}{base_path}"
        return _safe_url(f"{base}/browse/{quote(key, safe='-._~')}")
    except Exception:
        return ""


def _jira_status_color(fields: Dict[str, Any], event: str) -> int:
    if event.endswith("deleted"):
        return COLOR_RED
    status = fields.get("status") if isinstance(fields.get("status"), dict) else {}
    status_name = (_one_line(status.get("name"), 100)).lower()
    category = status.get("statusCategory") if isinstance(status.get("statusCategory"), dict) else {}
    cat_key = (_one_line(category.get("key"), 50)).lower()
    cat_name = (_one_line(category.get("name"), 80)).lower()
    if any(word in status_name for word in ("blocked", "on hold", "hold", "waiting", "impediment")):
        return COLOR_AMBER
    if cat_key == "done" or cat_name in ("done", "complete", "completed") or status_name in (
        "done", "closed", "resolved", "complete", "completed"
    ):
        return COLOR_GREEN
    if cat_key == "indeterminate" or cat_name in ("in progress", "in-progress") or any(
        word in status_name for word in ("in progress", "in review", "review", "doing")
    ):
        return COLOR_BLUE
    if cat_key == "new" or cat_name in ("to do", "to-do", "todo") or status_name in (
        "to do", "open", "new", "backlog"
    ):
        return COLOR_GRAY
    if event in ("issue_created", "comment_created"):
        return COLOR_BLUE
    return COLOR_GRAY


def _jira_event_label(raw_event: str) -> str:
    event = (raw_event or "").strip().lower()
    if event.startswith("jira:"):
        event = event[5:]
    if not event:
        event = "jira"
    return event


def _jira_field_text(fields: Dict[str, Any]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []

    def add(name: str, value: Any, inline: bool = True) -> None:
        if value is None:
            return
        text = ""
        if isinstance(value, list):
            vals = [v for v in value if isinstance(v, str) and v]
            text = format_bullet_list(vals)
        elif isinstance(value, dict):
            text = _obj_name(value)
        else:
            text = _one_line(value, 1024)
        if text:
            out.append({"name": name, "value": _truncate(text, 1024), "inline": inline})

    add("Project", fields.get("project"))
    add("Type", fields.get("issuetype"))
    add("Status", fields.get("status"))
    add("Priority", fields.get("priority"))
    add("Assignee", fields.get("assignee"))
    add("Reporter", fields.get("reporter"))
    add("Labels", fields.get("labels"), inline=False)
    components = fields.get("components")
    if isinstance(components, list):
        add("Components", [c.get("name") for c in components if isinstance(c, dict) and c.get("name")], inline=False)
    versions = fields.get("fixVersions")
    if isinstance(versions, list):
        add("Fix Versions", [v.get("name") for v in versions if isinstance(v, dict) and v.get("name")], inline=False)
    add("Resolution", fields.get("resolution"))
    parent = fields.get("parent")
    if isinstance(parent, dict):
        add("Parent", parent.get("key"))
    return out[:12]


def _format_changes(changelog: Any) -> str:
    if not isinstance(changelog, dict):
        return ""
    items = changelog.get("items")
    if not isinstance(items, list):
        return ""
    lines: List[str] = []
    for item in items[:10]:
        if not isinstance(item, dict):
            continue
        field = _one_line(item.get("field"), 120)
        if not field:
            continue
        frm = item.get("fromString")
        if frm is None:
            frm = item.get("from")
        to = item.get("toString")
        if to is None:
            to = item.get("to")
        frm_s = _one_line(frm, 160) if frm is not None and str(frm) != "" else "(empty)"
        to_s = _one_line(to, 160) if to is not None and str(to) != "" else "(empty)"
        lines.append(f"- **{_md_escape(field)}**: {_md_escape(frm_s)} → {_md_escape(to_s)}")
    return "\n".join(lines)


def adapt_jira(data: Dict[str, Any], headers: Optional[Dict[str, Any]] = None) -> NormalizedMessage:
    data = data if isinstance(data, dict) else {}
    raw_event = str(data.get("webhookEvent") or data.get("issue_event_type_name") or "").strip()
    event = _jira_event_label(raw_event)
    issue = data.get("issue") if isinstance(data.get("issue"), dict) else {}
    fields = issue.get("fields") if isinstance(issue.get("fields"), dict) else {}
    key = _one_line(issue.get("key"), 100)
    summary = _one_line(fields.get("summary"), 256)
    browse_url = _jira_browse_url(issue)
    user = data.get("user") if isinstance(data.get("user"), dict) else {}
    comment = data.get("comment") if isinstance(data.get("comment"), dict) else {}

    author_name = _obj_name(user) or _obj_name(comment.get("author"))
    author = {"name": author_name} if author_name else None
    footer = {"text": f"Jira • {raw_event or 'jira'}"}
    timestamp = _timestamp_iso(data.get("timestamp"), ms=True)
    if not timestamp:
        timestamp = _timestamp_iso(fields.get("updated")) or _timestamp_iso(fields.get("created"))

    if not issue:
        title = f"Jira event: {event}"
        parts_fields: List[Dict[str, Any]] = []
        for label, obj in (("Sprint", data.get("sprint")), ("Board", data.get("board"))):
            if isinstance(obj, dict):
                val = _obj_name(obj)
                if val:
                    parts_fields.append({"name": label, "value": _truncate(val, 1024), "inline": True})
            elif isinstance(obj, str) and obj.strip():
                parts_fields.append({"name": label, "value": _truncate(obj.strip(), 1024), "inline": True})
        if author_name:
            parts_fields.append({"name": "User", "value": _md_escape(author_name), "inline": True})
        if event in ("sprint_started", "sprint_start"):
            color = COLOR_GREEN
        elif event.endswith("deleted") or event in ("sprint_delete",):
            color = COLOR_RED
        elif event in ("sprint_closed", "sprint_closed"):
            color = COLOR_GRAY
        else:
            color = COLOR_BLUE
        card = Card(
            title=title,
            title_url="",
            description="",
            color=color,
            fields=parts_fields[:12],
            author=author,
            footer=footer,
            timestamp=timestamp,
        )
        return NormalizedMessage(source="jira", content="", embeds=[card],
                                 parts=[CardPart(card)], meta={"event": raw_event})

    action_label = event.replace("_", " ")
    if event.startswith("comment_"):
        title = f"Comment {action_label.split(' ', 1)[1] if ' ' in action_label else action_label} on {key}"
        if summary:
            title += f": {summary}"
    else:
        title = f"{action_label.capitalize()}: {key}"
        if summary:
            title += f" {summary}"
    title_url = browse_url
    if event.startswith("comment_") and comment.get("id") is not None and browse_url:
        title_url = _safe_url(f"{browse_url}?focusedCommentId={comment.get('id')}") or browse_url

    desc_node = comment.get("body") if event.startswith("comment_") else fields.get("description")
    if isinstance(desc_node, dict):
        body_md = adf_to_markdown(desc_node, max_chars=1600)
    elif isinstance(desc_node, str):
        body_md = _plain_to_md(_truncate(desc_node, 1600))
    else:
        body_md = ""

    changes_md = _format_changes(data.get("changelog"))
    description = body_md
    if changes_md and not event.startswith("comment_"):
        description = f"{description}\n\n**Changes**\n{changes_md}".strip()
    description = _truncate(description, 3000)

    card_fields = _jira_field_text(fields)
    if event.startswith("comment_"):
        if key:
            link = f"[{_md_escape(key)}]({browse_url})" if browse_url else _md_escape(key)
            card_fields.insert(0, {"name": "Issue", "value": link, "inline": True})
        comment_author = _obj_name(comment.get("author"))
        if comment_author:
            card_fields.insert(0, {"name": "Comment author", "value": _md_escape(comment_author), "inline": True})

    color = _jira_status_color(fields, event)
    card = Card(
        title=_truncate(title, 256),
        title_url=title_url,
        description=description,
        color=color,
        fields=card_fields[:12],
        author=author,
        footer=footer,
        timestamp=timestamp,
    )
    return NormalizedMessage(
        source="jira",
        content=title,
        embeds=[card],
        parts=[CardPart(card)],
        meta={"event": raw_event, "issue": key},
    )
