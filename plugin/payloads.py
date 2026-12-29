"""Common webhook payload model and source adapters.

The helpers here normalize source-specific webhook payloads (starting with
GitHub) into a small, source-agnostic Message/Card model.  Rendering still
happens in ``plugin.bot`` so existing Discord/generic behaviour is preserved.
"""

from dataclasses import dataclass, field
import json
import re
from typing import Any, Dict, List, Optional, Tuple


PARSERS = ("auto", "generic", "discord", "slack", "github", "jira", "openwebui")

COLOR_GREEN = 0x2ECC71
COLOR_RED = 0xE74C3C
COLOR_BLUE = 0x3498DB
COLOR_PURPLE = 0x9B59B6
COLOR_AMBER = 0xF1C40F
COLOR_GRAY = 0x95A5A6

GITHUB_EVENTS = (
    "push",
    "pull_request",
    "issues",
    "issue_comment",
    "release",
    "workflow_run",
    "check_run",
    "check_suite",
    "create",
    "delete",
    "fork",
    "star",
    "watch",
    "ping",
)


@dataclass
class Card:
    """Source-neutral card, compatible with Discord embed rendering."""

    title: str = ""
    title_url: str = ""
    description: str = ""
    color: Optional[Any] = None
    fields: List[Dict[str, Any]] = field(default_factory=list)
    author: Optional[Dict[str, Any]] = None
    footer: Optional[Dict[str, Any]] = None
    timestamp: Optional[Any] = None
    image: Optional[Dict[str, Any]] = None
    thumbnail: Optional[Dict[str, Any]] = None
    video: Optional[Dict[str, Any]] = None
    provider: Optional[Dict[str, Any]] = None

    def to_embed(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {}
        if self.title:
            out["title"] = self.title
        if self.title_url:
            out["url"] = self.title_url
        if self.description:
            out["description"] = self.description
        if self.color is not None:
            out["color"] = self.color
        if self.fields:
            out["fields"] = self.fields
        if self.author:
            out["author"] = self.author
        if self.footer:
            out["footer"] = self.footer
        if self.timestamp is not None:
            out["timestamp"] = self.timestamp
        if self.image:
            out["image"] = self.image
        if self.thumbnail:
            out["thumbnail"] = self.thumbnail
        if self.video:
            out["video"] = self.video
        if self.provider:
            out["provider"] = self.provider
        return out


@dataclass
class Action:
    kind: str = "button"
    label: str = ""
    url: str = ""
    disabled: bool = False
    placeholder: str = ""
    options: List[str] = field(default_factory=list)


@dataclass
class TextPart:
    text: str = ""
    style: str = "normal"


@dataclass
class CardPart:
    card: Card = field(default_factory=Card)


@dataclass
class DividerPart:
    pass


@dataclass
class ActionsPart:
    actions: List[Action] = field(default_factory=list)


@dataclass
class ImagePart:
    url: str = ""
    alt: str = ""
    title: str = ""
    link_url: str = ""
    small: bool = False
    spoiler: bool = False
    inline_media: Optional[Dict[str, Any]] = None


@dataclass
class ContainerPart:
    color: Optional[Any] = None
    spoiler: bool = False
    parts: List[Any] = field(default_factory=list)


@dataclass
class PollPart:
    question: str = ""
    answers: List[str] = field(default_factory=list)
    duration: Optional[int] = None
    multiselect: bool = False


@dataclass
class NormalizedMessage:
    """One webhook request after source-specific adaptation."""

    source: str = "generic"
    content: str = ""
    embeds: List[Card] = field(default_factory=list)
    parts: List[Any] = field(default_factory=list)
    components: Any = None
    files: List[Dict[str, Any]] = field(default_factory=list)
    profile: Dict[str, str] = field(default_factory=dict)
    meta: Dict[str, Any] = field(default_factory=dict)


# ---- header / text helpers ----

def header_value(headers: Optional[Dict[str, Any]], name: str) -> str:
    if not headers:
        return ""
    wanted = name.lower()
    for key, value in headers.items():
        if str(key).lower() == wanted:
            return "" if value is None else str(value)
    return ""


def is_openwebui_event_envelope(data: Any) -> bool:
    """Strict signature for Open WebUI Admin Event Webhook envelopes."""
    if not isinstance(data, dict):
        return False
    schema = data.get("schema")
    event_id = data.get("id")
    event = data.get("event")
    resource = data.get("resource")
    operation = data.get("operation")
    created_at = data.get("created_at")
    return (
        isinstance(schema, str) and bool(schema.strip())
        and (isinstance(event_id, (str, int)) and not isinstance(event_id, bool)
             and bool(str(event_id).strip()))
        and isinstance(event, str) and bool(event.strip())
        and isinstance(resource, str) and bool(resource.strip())
        and isinstance(operation, str) and bool(operation.strip())
        and isinstance(created_at, (int, float)) and not isinstance(created_at, bool)
    )


def epoch_to_iso(value: Any, *, milliseconds: bool = False) -> Optional[str]:
    """Normalize Unix seconds/milliseconds or an ISO date string to ISO UTC."""
    from datetime import datetime, timezone

    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            sec = float(value) / (1000.0 if milliseconds else 1.0)
            return datetime.fromtimestamp(sec, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        except Exception:
            return None
    raw = str(value).strip()
    if not raw:
        return None
    if re.fullmatch(r"\d+(?:\.\d+)?", raw):
        try:
            sec = float(raw) / (1000.0 if milliseconds else 1.0)
            return datetime.fromtimestamp(sec, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        except Exception:
            return None
    if re.match(r"^\d{4}-\d{2}-\d{2}", raw):
        return raw
    return None


def resolve_parser(parser: Optional[str], headers: Optional[Dict[str, Any]],
                   data: Dict[str, Any]) -> str:
    parser = (parser or "auto").strip().lower()
    if parser not in PARSERS:
        parser = "auto"
    if parser != "auto":
        return parser
    if header_value(headers, "X-GitHub-Event"):
        return "github"
    if isinstance(data, dict):
        if isinstance(data.get("webhookEvent"), str) and data.get("webhookEvent"):
            return "jira"
        issue = data.get("issue")
        if isinstance(issue, dict) and (
            isinstance(data.get("issue_event_type_name"), str)
            or isinstance(data.get("changelog"), dict)
        ):
            return "jira"
        # Open WebUI envelope has a strict multi-field signature; check it
        # before the looser UI-specific heuristics.
        if is_openwebui_event_envelope(data):
            return "openwebui"
        flags = data.get("flags")
        if isinstance(flags, int) and (flags & (1 << 15)):
            return "discord"
        if isinstance(data.get("poll"), dict):
            return "discord"
        comps = data.get("components")
        if isinstance(comps, list) and any(
            isinstance(c, dict) and c.get("type") in (9, 11, 12, 13, 14, 17, 24, 25)
            for c in comps
        ):
            return "discord"
        blocks = data.get("blocks")
        if isinstance(blocks, list) and blocks and any(
            isinstance(b, dict) and b.get("type") in (
                "header", "section", "context", "divider", "image",
                "actions", "rich_text", "input", "file", "video", "table",
            )
            for b in blocks
        ):
            return "slack"
        attachments = data.get("attachments")
        if isinstance(attachments, list) and any(
            isinstance(a, dict) and any(
                k in a for k in ("fallback", "pretext", "title_link", "mrkdwn_in", "author_name")
            )
            for a in attachments
        ):
            return "slack"
    return "auto"


def _truncate(value: Any, limit: int = 0) -> str:
    s = "" if value is None else str(value)
    s = s.replace("\r\n", "\n").replace("\r", "\n").strip()
    if limit > 0 and len(s) > limit:
        return s[: max(0, limit - 1)].rstrip() + "…"
    return s


def _one_line(value: Any, limit: int = 0) -> str:
    s = re.sub(r"\s+", " ", "" if value is None else str(value)).strip()
    if limit > 0 and len(s) > limit:
        return s[: max(0, limit - 1)].rstrip() + "…"
    return s


def _md_escape(value: Any) -> str:
    return re.sub(r"([\\`*_{}\[\]~|])", r"\\\1", "" if value is None else str(value))


def _safe_url(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    url = value.strip()
    if not re.match(r"^https?://", url, flags=re.IGNORECASE):
        return ""
    if any(ch.isspace() or ch in '"<>\'' for ch in url):
        return ""
    return url.replace("(", "%28").replace(")", "%29")


def _link(label: Any, url: Any) -> str:
    text = _md_escape(label)
    safe = _safe_url(url)
    return f"[{text}]({safe})" if safe else text


def _author(user: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(user, dict):
        return None
    login = _one_line(user.get("login"), 100)
    if not login:
        return None
    author: Dict[str, Any] = {"name": login}
    url = _safe_url(user.get("html_url"))
    if url:
        author["url"] = url
    return author


def format_bullet_list(items: Any, *, limit: int = 0) -> str:
    """Format a list of strings as a Markdown bullet list."""
    if not isinstance(items, list):
        return ""
    out: List[str] = []
    seq = items[:limit] if limit and limit > 0 else items
    for item in seq:
        text = "" if item is None else str(item).strip()
        if text:
            out.append(f"- {text}")
    return "\n".join(out)


def _add_field(fields: List[Dict[str, Any]], name: str, value: Any,
               inline: bool = True) -> None:
    if value is None:
        return
    text = _truncate(value, 1024)
    if not text:
        return
    fields.append({"name": _one_line(name, 256), "value": text, "inline": bool(inline)})


def _repo(data: Dict[str, Any]) -> Dict[str, Any]:
    repo = data.get("repository")
    return repo if isinstance(repo, dict) else {}


def _repo_name(data: Dict[str, Any]) -> str:
    repo = _repo(data)
    return _one_line(repo.get("full_name"), 200)


def _repo_url(data: Dict[str, Any]) -> str:
    repo = _repo(data)
    return _safe_url(repo.get("html_url"))


def _repo_field(fields: List[Dict[str, Any]], data: Dict[str, Any]) -> None:
    name = _repo_name(data)
    if name:
        _add_field(fields, "Repository", _link(name, _repo_url(data)))


def _pr_links(items: Any) -> str:
    if not isinstance(items, list):
        return ""
    links = []
    for item in items[:5]:
        if isinstance(item, dict):
            num = item.get("number")
            url = item.get("html_url")
            if num is not None:
                links.append(_link(f"#{num}", url))
    return format_bullet_list(links)


def _github_color(action: Optional[str] = None, *, conclusion: Optional[str] = None,
                  status: Optional[str] = None, merged: bool = False) -> int:
    conclusion = (conclusion or "").lower()
    status = (status or "").lower()
    action = (action or "").lower()
    if conclusion:
        if conclusion in ("success",):
            return COLOR_GREEN
        if conclusion in ("failure", "timed_out", "cancelled", "startup_failure"):
            return COLOR_RED
        if conclusion in ("neutral", "skipped", "stale"):
            return COLOR_GRAY
    if status in ("in_progress", "queued", "waiting", "requested", "pending"):
        return COLOR_AMBER
    if merged:
        return COLOR_PURPLE
    if action in ("opened", "reopened", "created", "published", "started", "success", "completed"):
        return COLOR_GREEN
    if action in ("closed", "deleted", "removed", "failure"):
        return COLOR_RED
    if action in ("edited", "updated", "synchronize", "synchronized", "edited_title", "edited_body", "converted_to_draft", "ready_for_review"):
        return COLOR_BLUE
    return COLOR_BLUE if not action else COLOR_GRAY


def _footer(event: str) -> Dict[str, Any]:
    return {"text": f"GitHub • {event}"}


def _github_card(event: str, data: Dict[str, Any]) -> Card:
    fields: List[Dict[str, Any]] = []
    repo_name = _repo_name(data)
    repo_url = _repo_url(data)
    sender = data.get("sender")
    action = _one_line(data.get("action"), 50) if isinstance(data.get("action"), str) else ""
    body: Optional[str] = None
    title = ""
    title_url = ""
    color = _github_color(action)

    if event == "ping":
        title = "GitHub ping"
        title_url = repo_url
        color = COLOR_BLUE
        _repo_field(fields, data)
        hook_id = data.get("hook_id")
        if hook_id is not None:
            _add_field(fields, "Hook ID", str(hook_id))
        zen = _one_line(data.get("zen"), 200)
        if zen:
            body = f"_{zen}_"
        _add_field(fields, "Sender", _author(sender).get("name") if _author(sender) else "")
        return Card(title=title, title_url=title_url, description=body or "",
                    color=color, fields=fields, author=_author(sender),
                    footer=_footer(event))

    if event == "push":
        ref = _one_line(data.get("ref"), 200)
        branch = ref[11:] if ref.startswith("refs/heads/") else (
            ref[10:] if ref.startswith("refs/tags/") else ref
        ) or "unknown"
        title = f"Push to {branch}"
        if repo_name:
            title = f"{repo_name}: {title}"
        title_url = _safe_url(data.get("compare")) or repo_url
        _repo_field(fields, data)
        _add_field(fields, "Ref", _one_line(ref, 200))
        pusher = data.get("pusher") if isinstance(data.get("pusher"), dict) else {}
        pusher_name = _one_line(pusher.get("name"), 100)
        if pusher_name:
            _add_field(fields, "Pusher", _md_escape(pusher_name))
        commits = data.get("commits")
        if isinstance(commits, list):
            _add_field(fields, "Commits", str(len(commits)))
            lines = []
            for commit in commits[:10]:
                if not isinstance(commit, dict):
                    continue
                msg = _one_line(commit.get("message"), 120)
                sha = _one_line(commit.get("id"), 7)[:7]
                url = commit.get("url")
                author = commit.get("author") if isinstance(commit.get("author"), dict) else {}
                who = _one_line(author.get("name") or author.get("username"), 60)
                line = f"- `{_md_escape(sha)}` {_md_escape(msg)}"
                if who:
                    line += f" — {_md_escape(who)}"
                if _safe_url(url):
                    line += f" ({_link('view', url)})"
                lines.append(line)
            if len(commits) > 10:
                lines.append(f"- … and {len(commits) - 10} more commit(s)")
            if lines:
                body = "\n".join(lines)
        compare = _safe_url(data.get("compare"))
        if compare:
            _add_field(fields, "Compare", _link("View changes", compare), inline=False)
        author = _author(sender)
        color = COLOR_BLUE
        return Card(title=title, title_url=title_url, description=body or "",
                    color=color, fields=fields, author=author, footer=_footer(event))

    if event == "pull_request":
        pr = data.get("pull_request") if isinstance(data.get("pull_request"), dict) else {}
        number = pr.get("number")
        pr_title = _one_line(pr.get("title"), 200)
        merged = bool(pr.get("merged"))
        draft = bool(pr.get("draft"))
        action_text = action or "updated"
        title = f"PR #{number} {action_text}: {pr_title}" if number is not None else f"PR {action_text}: {pr_title}"
        title_url = _safe_url(pr.get("html_url")) or repo_url
        _repo_field(fields, data)
        _add_field(fields, "Author", _link(_author(pr.get("user")).get("name") if _author(pr.get("user")) else "", _author(pr.get("user")).get("url") if _author(pr.get("user")) else ""))
        state = "merged" if merged else ("draft" if draft else _one_line(pr.get("state"), 30))
        if state:
            _add_field(fields, "State", _md_escape(state))
        base = pr.get("base") if isinstance(pr.get("base"), dict) else {}
        head = pr.get("head") if isinstance(pr.get("head"), dict) else {}
        base_label = _one_line(base.get("label") or (base.get("ref") or ""), 100)
        head_label = _one_line(head.get("label") or (head.get("ref") or ""), 100)
        if base_label or head_label:
            _add_field(fields, "Branches", f"`{_md_escape(head_label)}` → `{_md_escape(base_label)}`")
        labels = pr.get("labels")
        if isinstance(labels, list) and labels:
            names = []
            for label in labels[:10]:
                if isinstance(label, dict) and label.get("name"):
                    names.append(_md_escape(_one_line(label.get("name"), 50)))
            if names:
                _add_field(fields, "Labels", format_bullet_list(names), inline=False)
        body = _truncate(pr.get("body"), 1200) or None
        color = _github_color(action, merged=merged)
        return Card(title=title, title_url=title_url, description=body or "",
                    color=color, fields=fields, author=_author(pr.get("user")),
                    footer=_footer(event))

    if event == "issues":
        issue = data.get("issue") if isinstance(data.get("issue"), dict) else {}
        number = issue.get("number")
        issue_title = _one_line(issue.get("title"), 200)
        action_text = action or "updated"
        title = f"Issue #{number} {action_text}: {issue_title}" if number is not None else f"Issue {action_text}: {issue_title}"
        title_url = _safe_url(issue.get("html_url")) or repo_url
        _repo_field(fields, data)
        issue_author = _author(issue.get("user"))
        if issue_author:
            _add_field(fields, "Author", _link(issue_author.get("name"), issue_author.get("url")))
        issue_state = _one_line(issue.get("state"), 30)
        if issue_state:
            _add_field(fields, "State", _md_escape(issue_state))
        labels = issue.get("labels")
        if isinstance(labels, list) and labels:
            names = [_md_escape(_one_line(x.get("name"), 50)) for x in labels[:10] if isinstance(x, dict) and x.get("name")]
            if names:
                _add_field(fields, "Labels", format_bullet_list(names), inline=False)
        body = _truncate(issue.get("body"), 1200) or None
        color = _github_color(action)
        return Card(title=title, title_url=title_url, description=body or "",
                    color=color, fields=fields, author=_author(sender),
                    footer=_footer(event))

    if event == "issue_comment":
        issue = data.get("issue") if isinstance(data.get("issue"), dict) else {}
        comment = data.get("comment") if isinstance(data.get("comment"), dict) else {}
        number = issue.get("number")
        issue_title = _one_line(issue.get("title"), 200)
        action_text = action or "created"
        title = f"Comment {action_text} on issue #{number}: {issue_title}" if number is not None else f"Comment {action_text}: {issue_title}"
        title_url = _safe_url(comment.get("html_url")) or _safe_url(issue.get("html_url")) or repo_url
        _repo_field(fields, data)
        if number is not None:
            _add_field(fields, "Issue", _link(f"#{number}", issue.get("html_url")))
        comment_author = _author(comment.get("user"))
        if comment_author:
            _add_field(fields, "Author", _link(comment_author.get("name"), comment_author.get("url")))
        body = _truncate(comment.get("body"), 1200) or None
        color = COLOR_BLUE if action_text == "created" else _github_color(action)
        return Card(title=title, title_url=title_url, description=body or "",
                    color=color, fields=fields, author=comment_author,
                    footer=_footer(event))

    if event == "release":
        release = data.get("release") if isinstance(data.get("release"), dict) else {}
        tag = _one_line(release.get("tag_name"), 100)
        name = _one_line(release.get("name"), 200)
        action_text = action or "updated"
        title = f"Release {action_text}: {name or tag or 'release'}"
        title_url = _safe_url(release.get("html_url")) or repo_url
        _repo_field(fields, data)
        if tag:
            _add_field(fields, "Tag", f"`{_md_escape(tag)}`")
        if release.get("prerelease"):
            _add_field(fields, "Prerelease", "yes")
        if release.get("draft"):
            _add_field(fields, "Draft", "yes")
        release_author = _author(release.get("author"))
        if release_author:
            _add_field(fields, "Author", _link(release_author.get("name"), release_author.get("url")))
        body = _truncate(release.get("body"), 1200) or None
        color = _github_color(action)
        return Card(title=title, title_url=title_url, description=body or "",
                    color=color, fields=fields, author=release_author,
                    footer=_footer(event))

    if event in ("workflow_run", "check_run", "check_suite"):
        key = event
        obj = data.get(key) if isinstance(data.get(key), dict) else {}
        name = _one_line(obj.get("name"), 200)
        action_text = action or "updated"
        status = _one_line(obj.get("status"), 40)
        conclusion = _one_line(obj.get("conclusion"), 40)
        label = "Workflow run" if event == "workflow_run" else ("Check run" if event == "check_run" else "Check suite")
        result = conclusion or status or "unknown"
        title = f"{label} {action_text}: {name or result} [{result}]"
        title_url = _safe_url(obj.get("html_url")) or _safe_url(obj.get("details_url")) or repo_url
        _repo_field(fields, data)
        if status:
            _add_field(fields, "Status", _md_escape(status))
        if conclusion:
            _add_field(fields, "Conclusion", _md_escape(conclusion))
        branch = _one_line(obj.get("head_branch"), 120)
        if branch:
            _add_field(fields, "Branch", _md_escape(branch))
        if event == "workflow_run":
            event_name = _one_line(obj.get("event"), 60)
            if event_name:
                _add_field(fields, "Trigger", _md_escape(event_name))
        prs = obj.get("pull_requests")
        pr_links = _pr_links(prs)
        if pr_links:
            _add_field(fields, "Pull requests", pr_links, inline=False)
        color = _github_color(action, conclusion=conclusion, status=status)
        body = _truncate(obj.get("head_commit", {}).get("message") if isinstance(obj.get("head_commit"), dict) else None, 600) or None
        return Card(title=title, title_url=title_url, description=body or "",
                    color=color, fields=fields, author=_author(sender),
                    footer=_footer(event))

    if event in ("create", "delete"):
        ref_type = _one_line(data.get("ref_type"), 50) or "ref"
        ref = _one_line(data.get("ref"), 150)
        title = f"{ref_type.title()} {action or event}: {ref}" if ref else f"{ref_type.title()} {action or event}"
        title_url = repo_url
        _repo_field(fields, data)
        if ref_type:
            _add_field(fields, "Ref type", _md_escape(ref_type))
        if ref:
            _add_field(fields, "Ref", f"`{_md_escape(ref)}`")
        color = COLOR_GREEN if event == "create" else COLOR_RED
        return Card(title=title, title_url=title_url, color=color, fields=fields,
                    author=_author(sender), footer=_footer(event))

    if event == "fork":
        forkee = data.get("forkee") if isinstance(data.get("forkee"), dict) else {}
        fork_name = _one_line(forkee.get("full_name"), 200)
        title = f"Repository forked: {fork_name}" if fork_name else "Repository forked"
        title_url = _safe_url(forkee.get("html_url")) or repo_url
        _repo_field(fields, data)
        if fork_name:
            _add_field(fields, "Fork", _link(fork_name, forkee.get("html_url")))
        return Card(title=title, title_url=title_url, color=COLOR_PURPLE,
                    fields=fields, author=_author(sender), footer=_footer(event))

    if event in ("star", "watch"):
        label = "Star" if event == "star" else "Repository starred"
        action_text = action or ("created" if event == "star" else "started")
        title = f"{label} {action_text}" if event == "star" else label
        _repo_field(fields, data)
        color = COLOR_AMBER if action_text == "created" else COLOR_GRAY
        return Card(title=title, title_url=repo_url, color=color, fields=fields,
                    author=_author(sender), footer=_footer(event))

    # Unknown event: useful generic summary instead of dumping raw JSON.
    title = f"GitHub event: {event or 'unknown'}"
    title_url = repo_url
    _repo_field(fields, data)
    if action:
        _add_field(fields, "Action", _md_escape(action))
    sender_author = _author(sender)
    if sender_author:
        _add_field(fields, "Sender", _link(sender_author.get("name"), sender_author.get("url")))
    return Card(title=title, title_url=title_url, color=COLOR_GRAY,
                fields=fields, author=sender_author, footer=_footer(event))


def adapt_github(data: Dict[str, Any], headers: Optional[Dict[str, Any]] = None) -> NormalizedMessage:
    data = data if isinstance(data, dict) else {}
    # Legacy GitHub webhooks may deliver form-encoded `payload=<json>`.
    if isinstance(data.get("payload"), str) and set(data) <= {"payload"}:
        try:
            parsed = json.loads(data["payload"])
            if isinstance(parsed, dict):
                data = parsed
        except Exception:
            pass
    event = _one_line(header_value(headers, "X-GitHub-Event"), 80).lower()
    if not event:
        if "zen" in data:
            event = "ping"
        elif isinstance(data.get("pull_request"), dict):
            event = "pull_request"
        elif isinstance(data.get("issue"), dict) and isinstance(data.get("comment"), dict):
            event = "issue_comment"
        elif isinstance(data.get("issue"), dict):
            event = "issues"
        elif isinstance(data.get("commits"), list) and data.get("ref"):
            event = "push"
        elif isinstance(data.get("release"), dict):
            event = "release"
        elif isinstance(data.get("workflow_run"), dict):
            event = "workflow_run"
        elif isinstance(data.get("check_run"), dict):
            event = "check_run"
        elif isinstance(data.get("check_suite"), dict):
            event = "check_suite"
    card = _github_card(event, data)
    return NormalizedMessage(
        source="github",
        content="",
        embeds=[card],
        parts=[CardPart(card)],
        meta={
            "event": event,
            "delivery": header_value(headers, "X-GitHub-Delivery"),
            "hook_id": header_value(headers, "X-GitHub-Hook-ID"),
        },
    )
