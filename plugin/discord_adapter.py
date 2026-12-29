"""Discord webhook adapter: embeds, Components V2, poll and attachments metadata."""

from typing import Any, Dict, List, Optional

from .payloads import (
    COLOR_BLUE,
    Action,
    ActionsPart,
    Card,
    CardPart,
    ContainerPart,
    DividerPart,
    ImagePart,
    NormalizedMessage,
    PollPart,
    TextPart,
    _md_escape,
    _one_line,
    _safe_url,
    _truncate,
)

MESSAGE_KEYS = ("message", "text", "msg", "content", "body")
COMPONENTS_V2_FLAG = 1 << 15


def _embed_to_card(emb: Dict[str, Any]) -> Card:
    fields: List[Dict[str, Any]] = []
    raw_fields = emb.get("fields")
    if isinstance(raw_fields, list):
        for f in raw_fields:
            if not isinstance(f, dict):
                continue
            fname = _one_line(f.get("name"), 256)
            fval = _truncate(f.get("value"), 1024)
            if fname or fval:
                fields.append({"name": fname, "value": fval, "inline": bool(f.get("inline"))})
    author = emb.get("author") if isinstance(emb.get("author"), dict) else None
    footer = emb.get("footer") if isinstance(emb.get("footer"), dict) else None
    image = emb.get("image") if isinstance(emb.get("image"), dict) else None
    thumbnail = emb.get("thumbnail") if isinstance(emb.get("thumbnail"), dict) else None
    video = emb.get("video") if isinstance(emb.get("video"), dict) else None
    provider = emb.get("provider") if isinstance(emb.get("provider"), dict) else None
    return Card(
        title=_one_line(emb.get("title"), 256),
        title_url=str(emb.get("url") or ""),
        description=_truncate(emb.get("description"), 4096),
        color=emb.get("color"),
        fields=fields,
        author=author,
        footer=footer,
        timestamp=emb.get("timestamp"),
        image=image,
        thumbnail=thumbnail,
        video=video,
        provider=provider,
    )


def _select_action(comp: Dict[str, Any]) -> Optional[Action]:
    placeholder = comp.get("placeholder")
    if isinstance(placeholder, dict):
        placeholder = placeholder.get("text")
    opts = comp.get("options")
    labels: List[str] = []
    if isinstance(opts, list):
        for opt in opts:
            if not isinstance(opt, dict):
                continue
            label = opt.get("label")
            if isinstance(label, dict):
                label = label.get("text")
            if not label:
                label = opt.get("value")
            if label:
                labels.append(str(label))
    placeholder_s = "" if placeholder is None else str(placeholder)
    if not placeholder_s and not labels:
        return None
    return Action(kind="select", placeholder=placeholder_s, options=labels)


def _button_action(comp: Dict[str, Any]) -> Optional[Action]:
    label = comp.get("label")
    if not label:
        emoji = comp.get("emoji")
        if isinstance(emoji, dict):
            label = emoji.get("name")
    url = _safe_url(comp.get("url"))
    if not label and url:
        label = url
    if not label:
        return None
    return Action(
        kind="button",
        label=str(label),
        url=url,
        disabled=bool(comp.get("disabled")),
    )


def _overflow_action(comp: Dict[str, Any]) -> Optional[Action]:
    opts = comp.get("options")
    labels: List[str] = []
    if isinstance(opts, list):
        for opt in opts:
            if not isinstance(opt, dict):
                continue
            label = opt.get("label") or opt.get("value")
            if label:
                labels.append(str(label))
    if not labels:
        return None
    return Action(kind="select", placeholder="Menu", options=labels)


def _component_actions(elements: Any) -> List[Action]:
    actions: List[Action] = []
    if not isinstance(elements, list):
        return actions
    for comp in elements:
        if not isinstance(comp, dict):
            continue
        typ = comp.get("type")
        if typ == 2:
            act = _button_action(comp)
            if act:
                actions.append(act)
        elif typ in (3, 5, 6, 7, 8):
            act = _select_action(comp)
            if act:
                actions.append(act)
        elif typ == 25:
            act = _overflow_action(comp)
            if act:
                actions.append(act)
    return actions


def _media_url(media: Any) -> str:
    if isinstance(media, dict):
        return _safe_url(media.get("url"))
    return ""


def _file_part(comp: Dict[str, Any]) -> Optional[TextPart]:
    file_obj = comp.get("file") if isinstance(comp.get("file"), dict) else {}
    url_raw = file_obj.get("url")
    name = _one_line(comp.get("name"), 256)
    if not name and isinstance(url_raw, str) and url_raw.startswith("attachment://"):
        name = url_raw[len("attachment://"):]
    url = _safe_url(url_raw)
    if url:
        text = f"📎 [{_md_escape(name or url)}]({url})"
    else:
        text = f"📎 {_md_escape(name or 'file')}"
    return TextPart(text=text)


def _component_to_parts(comp: Any, depth: int = 0) -> List[Any]:
    if not isinstance(comp, dict) or depth > 20:
        return []
    typ = comp.get("type")
    if typ == 1:  # Action Row
        actions = _component_actions(comp.get("components"))
        return [ActionsPart(actions)] if actions else []
    if typ == 2:  # Button
        act = _button_action(comp)
        return [ActionsPart([act])] if act else []
    if typ in (3, 5, 6, 7, 8):  # Selects
        act = _select_action(comp)
        return [ActionsPart([act])] if act else []
    if typ == 25:  # Overflow menu
        act = _overflow_action(comp)
        return [ActionsPart([act])] if act else []
    if typ == 9:  # Section
        parts: List[Any] = []
        children = comp.get("components")
        if isinstance(children, list):
            for child in children:
                if isinstance(child, dict) and child.get("type") == 10:
                    content = _truncate(child.get("content"), 4000)
                    if content:
                        parts.append(TextPart(text=content))
        accessory = comp.get("accessory")
        if isinstance(accessory, dict):
            parts.extend(_component_to_parts(accessory, depth + 1))
        return parts
    if typ == 10:  # Text Display
        content = _truncate(comp.get("content"), 4000)
        return [TextPart(text=content)] if content else []
    if typ == 11:  # Thumbnail
        url = _media_url(comp.get("media"))
        if url:
            return [ImagePart(
                url=url,
                alt=_one_line(comp.get("description"), 256) or "Thumbnail",
                small=True,
                spoiler=bool(comp.get("spoiler")),
            )]
        return []
    if typ == 12:  # Media Gallery
        parts = []
        items = comp.get("items")
        if isinstance(items, list):
            for item in items[:10]:
                if not isinstance(item, dict):
                    continue
                url = _media_url(item.get("media"))
                if not url:
                    continue
                parts.append(ImagePart(
                    url=url,
                    alt=_one_line(item.get("description"), 256) or "Image",
                    spoiler=bool(item.get("spoiler")),
                ))
        return parts
    if typ == 13:  # File
        part = _file_part(comp)
        return [part] if part else []
    if typ == 14:  # Separator
        if comp.get("divider") is False:
            return []
        return [DividerPart()]
    if typ == 17:  # Container
        children = comp.get("components")
        child_parts: List[Any] = []
        if isinstance(children, list):
            for child in children:
                child_parts.extend(_component_to_parts(child, depth + 1))
        if not child_parts:
            return []
        return [ContainerPart(
            color=comp.get("accent_color"),
            spoiler=bool(comp.get("spoiler")),
            parts=child_parts,
        )]
    # Unknown/unsupported component: recurse children if present.
    children = comp.get("components")
    if isinstance(children, list):
        out: List[Any] = []
        for child in children:
            out.extend(_component_to_parts(child, depth + 1))
        return out
    return []


def _poll_part(poll: Any) -> Optional[PollPart]:
    if not isinstance(poll, dict):
        return None
    q = poll.get("question")
    if isinstance(q, dict):
        q = q.get("text")
    question = _one_line(q, 300)
    answers: List[str] = []
    raw_answers = poll.get("answers")
    if isinstance(raw_answers, list):
        for ans in raw_answers[:25]:
            if not isinstance(ans, dict):
                continue
            media = ans.get("poll_media") if isinstance(ans.get("poll_media"), dict) else ans
            text = media.get("text") if isinstance(media, dict) else None
            emoji = media.get("emoji") if isinstance(media, dict) else None
            emoji_s = ""
            if isinstance(emoji, dict):
                emoji_s = emoji.get("name") or emoji.get("text") or ""
            if emoji_s and text:
                label = f"{emoji_s} {text}"
            elif text:
                label = str(text)
            else:
                label = str(emoji_s or "").strip()
            if label:
                answers.append(_truncate(label, 200))
    if not question and not answers:
        return None
    duration = poll.get("duration")
    try:
        duration_i = int(duration) if duration is not None else None
    except Exception:
        duration_i = None
    return PollPart(
        question=question,
        answers=answers,
        duration=duration_i,
        multiselect=bool(poll.get("allow_multiselect")),
    )


def adapt_discord(data: Dict[str, Any], headers: Optional[Dict[str, Any]] = None) -> NormalizedMessage:
    data = data if isinstance(data, dict) else {}
    parts: List[Any] = []
    content: Any = None
    for key in MESSAGE_KEYS:
        if data.get(key) is not None:
            content = data.get(key)
            break
    title = data.get("title")
    title = title.strip() if isinstance(title, str) and title.strip() else None
    if content is None and title is not None:
        content = title
        title = None
    if content is not None and str(content).strip() != "":
        text = str(content)
        if title:
            text = f"**{_md_escape(title)}**\n{text}"
        parts.append(TextPart(text=text))

    embeds: List[Card] = []
    raw_embeds = data.get("embeds")
    if isinstance(raw_embeds, list):
        for emb in raw_embeds:
            if isinstance(emb, dict):
                card = _embed_to_card(emb)
                embeds.append(card)
                parts.append(CardPart(card))

    poll = _poll_part(data.get("poll"))
    if poll is not None:
        parts.append(poll)

    raw_components = data.get("components")
    if isinstance(raw_components, list):
        for comp in raw_components:
            parts.extend(_component_to_parts(comp))

    profile: Dict[str, str] = {}
    if isinstance(data.get("username"), str) and data["username"].strip():
        profile["username"] = data["username"].strip()
    avatar = data.get("avatar_url") or data.get("icon_url")
    if isinstance(avatar, str) and avatar.strip():
        profile["avatar_url"] = avatar.strip()

    return NormalizedMessage(
        source="discord",
        content=str(content) if content is not None else "",
        embeds=embeds,
        parts=parts,
        meta={"components_v2": bool(int(data.get("flags") or 0) & COMPONENTS_V2_FLAG)
              if isinstance(data.get("flags"), int) else False},
        profile=profile,
    )
