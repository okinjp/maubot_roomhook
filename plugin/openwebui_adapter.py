"""Open WebUI Event Webhook adapter."""

from typing import Any, Dict, List, Optional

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
    epoch_to_iso,
    is_openwebui_event_envelope,
)

EVENT_TITLES = {
    "user.created": "User created",
    "auth.signed_up": "Signed up",
    "chat.response_completed": "Chat response completed",
    "chat.response_failed": "Chat response failed",
    "channel.message_posted": "Channel message posted",
    "calendar.alert_triggered": "Calendar alert triggered",
    "automation.run_failed": "Automation run failed",
}


def _event_title(event: str) -> str:
    ev = (event or "").strip()
    if not ev:
        return "Open WebUI"
    mapped = EVENT_TITLES.get(ev.lower())
    if mapped:
        return f"Open WebUI: {mapped}"
    pretty = ev.replace(".", " ").replace("_", " ").strip()
    if pretty:
        pretty = pretty[0].upper() + pretty[1:]
    return f"Open WebUI: {pretty or ev}"


def _event_color(event: str, operation: str = "") -> int:
    ev = f"{event} {operation}".lower()
    if any(word in ev for word in ("failed", "failure", "error", "shutdown", "deleted")):
        return COLOR_RED
    if any(word in ev for word in ("triggered", "warning", "alert")):
        return COLOR_AMBER
    if any(word in ev for word in ("signed_up", "created", "started", "success", "published")):
        return COLOR_GREEN
    if "startup" in ev or "heartbeat" in ev:
        return COLOR_BLUE
    return COLOR_BLUE if ev.strip() else COLOR_GRAY


def _scalar_text(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    return _md_escape(_truncate(value, 2000))


def _flatten_dict_entry(
    key: Any, val: Any, indent: int, depth: int
) -> List[str]:
    pad = "  " * indent
    k = _md_escape(_one_line(key, 200))
    if isinstance(val, (dict, list)) and val:
        lines = [f"{pad}- **{k}**:"]
        lines.extend(_flatten_value(val, indent + 1, depth + 1))
        return lines
    return [f"{pad}- **{k}**: {_scalar_text(val)}"]


def _flatten_dict_item(value: Dict[str, Any], indent: int, depth: int) -> List[str]:
    """Flatten a dict used as a list item, keeping it under one bullet."""
    items = list(value.items())
    if not items:
        pad = "  " * indent
        return [f"{pad}- {_scalar_text(value)}"]
    # Prefer a scalar headline so sibling keys don't appear nested under a
    # nested object/list.
    first_idx = next(
        (
            i for i, (_, val) in enumerate(items)
            if not (isinstance(val, (dict, list)) and val)
        ),
        0,
    )
    first_key, first_val = items[first_idx]
    lines = _flatten_dict_entry(first_key, first_val, indent, depth)
    for key, val in items[:first_idx] + items[first_idx + 1:]:
        lines.extend(_flatten_dict_entry(key, val, indent + 1, depth + 1))
    return lines


def _flatten_value(value: Any, indent: int = 0, depth: int = 0) -> List[str]:
    pad = "  " * indent
    if depth > 6:
        return [f"{pad}- …"]
    if isinstance(value, dict):
        lines: List[str] = []
        for key, val in value.items():
            lines.extend(_flatten_dict_entry(key, val, indent, depth))
        return lines
    if isinstance(value, list):
        lines = []
        for item in value[:100]:
            if isinstance(item, dict):
                lines.extend(_flatten_dict_item(item, indent, depth + 1))
            elif isinstance(item, list):
                if not item:
                    lines.append(f"{pad}- {_scalar_text(item)}")
                else:
                    lines.append(f"{pad}-")
                    lines.extend(_flatten_value(item, indent + 1, depth + 1))
            else:
                lines.append(f"{pad}- {_scalar_text(item)}")
        return lines
    return [f"{pad}- {_scalar_text(value)}"]


def _first_url(data: Any) -> str:
    if not isinstance(data, dict):
        return ""
    for key in ("url", "link", "href", "chat_url", "chat_link"):
        val = data.get(key)
        safe = _safe_url(val)
        if safe:
            return safe
    return ""


def _find_message(data: Dict[str, Any]) -> str:
    for key in ("message", "text", "msg", "content", "body"):
        val = data.get(key)
        if val is not None:
            return str(val)
    return ""


def _actor_name(actor: Any) -> str:
    if not isinstance(actor, dict):
        return ""
    for key in ("name", "email", "id", "username"):
        val = actor.get(key)
        if isinstance(val, (str, int)) and not isinstance(val, bool) and str(val).strip():
            return _one_line(val, 256)
    return ""


def _envelope_card(data: Dict[str, Any]) -> Card:
    event = _one_line(data.get("event"), 200)
    resource = _one_line(data.get("resource"), 100)
    operation = _one_line(data.get("operation"), 100)
    source = _one_line(data.get("source"), 100)
    schema = _one_line(data.get("schema"), 50)
    data_obj = data.get("data")
    actor = data.get("actor") if isinstance(data.get("actor"), dict) else None
    subject = data.get("subject") if isinstance(data.get("subject"), dict) else None

    fields: List[Dict[str, Any]] = []

    def add_field(name: str, value: Any, inline: bool = True) -> None:
        if value is None:
            return
        text = _truncate(value, 1024)
        if text:
            fields.append({"name": name, "value": text, "inline": bool(inline)})

    add_field("Event", _md_escape(event))
    add_field("Resource", _md_escape(resource))
    add_field("Operation", _md_escape(operation))
    add_field("Source", _md_escape(source))
    add_field("Schema", _md_escape(schema))
    if actor:
        add_field("Actor", "\n".join(_flatten_value(actor)), inline=False)
    if subject:
        add_field("Subject", "\n".join(_flatten_value(subject)), inline=False)

    description = ""
    if isinstance(data_obj, dict) and data_obj:
        description = "\n".join(_flatten_value(data_obj))
    elif isinstance(data_obj, list) and data_obj:
        description = "\n".join(_flatten_value(data_obj))
    elif data_obj is not None:
        description = "\n".join(_flatten_value(data_obj))

    title = _event_title(event)
    author_name = _actor_name(actor)
    author = {"name": author_name} if author_name else None
    title_url = _first_url(data_obj)
    timestamp = epoch_to_iso(data.get("created_at"), milliseconds=False)
    return Card(
        title=_truncate(title, 256),
        title_url=title_url,
        description=_truncate(description, 4096),
        color=_event_color(event, operation),
        fields=fields,
        author=author,
        footer={"text": f"Open WebUI • {event}"} if event else {"text": "Open WebUI"},
        timestamp=timestamp,
    )


def _fallback_card(data: Dict[str, Any]) -> Card:
    title_raw = data.get("title") or data.get("event") or "Open WebUI event"
    title = str(title_raw).strip() or "Open WebUI event"
    body = _find_message(data)
    desc = _truncate(body, 4096) if body else ""
    if not desc:
        other = {k: v for k, v in data.items() if k not in (
            "title", "message", "text", "msg", "content", "body", "event", "id"
        )}
        if other:
            desc = _truncate("\n".join(_flatten_value(other)), 4096)
    event = _one_line(data.get("event"), 200)
    fields: List[Dict[str, Any]] = []
    if event:
        fields.append({"name": "Event", "value": _md_escape(event), "inline": True})
    ts_raw = data.get("created_at", data.get("timestamp", data.get("ts")))
    timestamp = epoch_to_iso(ts_raw, milliseconds=False)
    return Card(
        title=_truncate(title, 256),
        title_url=_first_url(data),
        description=desc,
        color=_event_color(event),
        fields=fields,
        author={"name": _actor_name(data.get("actor"))} if _actor_name(data.get("actor")) else None,
        footer={"text": f"Open WebUI • {event}" if event else "Open WebUI"},
        timestamp=timestamp,
    )


def adapt_openwebui(data: Any, headers: Optional[Dict[str, Any]] = None) -> NormalizedMessage:
    if not isinstance(data, dict):
        return NormalizedMessage(source="openwebui")
    envelope = is_openwebui_event_envelope(data)
    card = _envelope_card(data) if envelope else _fallback_card(data)
    event_raw = data.get("event")
    event = _one_line(event_raw, 200) if isinstance(event_raw, str) else ""
    event_id = data.get("id")
    meta: Dict[str, Any] = {"envelope": envelope}
    if event:
        meta["event"] = event
    if isinstance(event_id, (str, int)) and not isinstance(event_id, bool):
        eid = str(event_id).strip()
        if eid:
            meta["id"] = eid
    if isinstance(data.get("schema"), str):
        meta["schema"] = data["schema"]
    return NormalizedMessage(
        source="openwebui",
        content=card.title,
        embeds=[card],
        parts=[CardPart(card)],
        meta=meta,
    )
