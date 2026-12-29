"""Tests for GitHub webhook adaptation and parser selection."""

import asyncio

from plugin.payloads import (
    COLOR_AMBER,
    COLOR_BLUE,
    COLOR_GRAY,
    COLOR_GREEN,
    COLOR_PURPLE,
    COLOR_RED,
    adapt_github,
    header_value,
    resolve_parser,
)
from tests.helpers import FakeClient, make_plugin, make_row

ROOM = "!room:hs"


def run(coro):
    return asyncio.run(coro)


def repo(**extra):
    base = {"full_name": "o/r", "html_url": "https://github.com/o/r"}
    base.update(extra)
    return base


def user(login="alice"):
    return {"login": login, "html_url": f"https://github.com/{login}"}


def gh(event, payload):
    headers = {
        "X-GitHub-Event": event,
        "X-GitHub-Delivery": "delivery-1",
        "X-GitHub-Hook-ID": "42",
    }
    return headers, payload


def adapted(event, payload):
    headers, payload = gh(event, payload)
    return adapt_github(payload, headers)


def deliver(payload, headers, **row_kw):
    client = FakeClient()
    p = make_plugin(client=client)
    p._resolve_profile_for_message = _profile
    ok, err, info = run(p._render_and_send(make_row(**row_kw), payload, headers=headers))
    return ok, err, client, info


async def _profile(row, data):
    return ("hook", "hook", "")


# ---- parser selection / header helpers ----

def test_header_value_is_case_insensitive_and_handles_missing():
    assert header_value({"x-github-event": "push"}, "X-GitHub-Event") == "push"
    assert header_value(None, "X-GitHub-Event") == ""
    assert header_value({"X-Other": None}, "X-Other") == ""


def test_resolve_parser_auto_and_explicit():
    data = {"repository": repo()}
    assert resolve_parser(None, {}, data) == "auto"
    assert resolve_parser("auto", {"X-GitHub-Event": "push"}, data) == "github"
    assert resolve_parser("github", {}, data) == "github"
    assert resolve_parser("GENERIC", {"X-GitHub-Event": "push"}, data) == "generic"
    assert resolve_parser("bogus", {"X-GitHub-Event": "push"}, data) == "github"


# ---- adapter mapping ----

def test_github_push_card_and_commits():
    payload = {
        "ref": "refs/heads/main",
        "compare": "https://github.com/o/r/compare/a...b",
        "pusher": {"name": "alice"},
        "commits": [
            {
                "id": "1234567890abcdef",
                "message": "Fix crash\n\nMore details",
                "url": "https://github.com/o/r/commit/1234567",
                "author": {"name": "Alice"},
            },
            {"id": "abcdef123456", "message": "Second commit"},
            *[
                {"id": f"{i:040x}", "message": f"Commit {i}"}
                for i in range(20)
            ],
        ],
        "repository": repo(),
        "sender": user(),
    }
    headers, payload = gh("push", payload)
    msg = adapt_github(payload, headers)
    assert msg.source == "github"
    assert msg.meta["event"] == "push"
    assert msg.meta["delivery"] == "delivery-1"
    assert len(msg.embeds) == 1
    card = msg.embeds[0]
    assert card.title == "o/r: Push to main"
    assert card.title_url == "https://github.com/o/r/compare/a...b"
    assert card.color == COLOR_BLUE
    assert card.author == {"name": "alice", "url": "https://github.com/alice"}
    assert card.footer == {"text": "GitHub • push"}
    assert "Fix crash More details" in card.description
    assert "and 12 more commit(s)" in card.description
    fields = {f["name"]: f["value"] for f in card.fields}
    assert fields["Repository"].startswith("[o/r](https://github.com/o/r)")
    assert fields["Ref"] == "refs/heads/main"
    assert fields["Pusher"] == "alice"
    assert fields["Commits"] == "22"
    assert "View changes" in fields["Compare"]


def test_github_pull_request_states_and_fields():
    payload = {
        "action": "closed",
        "pull_request": {
            "number": 7,
            "title": "Improve [auth] flow",
            "html_url": "https://github.com/o/r/pull/7",
            "state": "closed",
            "merged": True,
            "draft": False,
            "body": "Summary **bold**\r\nline two",
            "user": user("bob"),
            "base": {"label": "o:main"},
            "head": {"label": "bob:feat"},
            "labels": [{"name": "enhancement"}, {"name": "ready"}],
        },
        "repository": repo(),
        "sender": user("bob"),
    }
    headers, payload = gh("pull_request", payload)
    card = adapt_github(payload, headers).embeds[0]
    assert card.title == "PR #7 closed: Improve [auth] flow"
    assert card.color == COLOR_PURPLE
    assert card.description == "Summary **bold**\nline two"
    fields = {f["name"]: f["value"] for f in card.fields}
    assert fields["State"] == "merged"
    assert fields["Branches"] == "`bob:feat` → `o:main`"
    assert fields["Labels"] == "- enhancement\n- ready"
    assert fields["Author"] == "[bob](https://github.com/bob)"

    opened = dict(payload, action="opened")
    opened["pull_request"] = dict(payload["pull_request"], merged=False, draft=True)
    card2 = adapted("pull_request", opened).embeds[0]
    assert card2.color == COLOR_GREEN
    assert {f["name"]: f["value"] for f in card2.fields}["State"] == "draft"


def test_github_issues_and_issue_comment_cards():
    issue_payload = {
        "action": "opened",
        "issue": {
            "number": 3,
            "title": "Login broken",
            "html_url": "https://github.com/o/r/issues/3",
            "state": "open",
            "body": "Steps to reproduce",
            "user": user("carol"),
            "labels": [{"name": "bug"}],
        },
        "repository": repo(),
        "sender": user("carol"),
    }
    card = adapted("issues", issue_payload).embeds[0]
    assert card.title == "Issue #3 opened: Login broken"
    assert card.color == COLOR_GREEN
    assert card.author == {"name": "carol", "url": "https://github.com/carol"}
    fields = {f["name"]: f["value"] for f in card.fields}
    assert fields["State"] == "open"
    assert fields["Labels"] == "- bug"

    comment_payload = {
        "action": "created",
        "issue": {"number": 3, "title": "Login broken", "html_url": "https://github.com/o/r/issues/3"},
        "comment": {
            "html_url": "https://github.com/o/r/issues/3#issuecomment-9",
            "body": "I can reproduce",
            "user": user("dave"),
        },
        "repository": repo(),
        "sender": user("dave"),
    }
    card2 = adapted("issue_comment", comment_payload).embeds[0]
    assert card2.title == "Comment created on issue #3: Login broken"
    assert card2.title_url.endswith("#issuecomment-9")
    assert card2.color == COLOR_BLUE
    assert card2.description == "I can reproduce"
    assert card2.author == {"name": "dave", "url": "https://github.com/dave"}


def test_github_release_and_actions_checks_cards():
    release_payload = {
        "action": "published",
        "release": {
            "tag_name": "v1.0.0",
            "name": "Version 1",
            "html_url": "https://github.com/o/r/releases/tag/v1.0.0",
            "body": "Release notes",
            "author": user("alice"),
            "prerelease": True,
            "draft": False,
        },
        "repository": repo(),
        "sender": user("alice"),
    }
    card = adapted("release", release_payload).embeds[0]
    assert card.title == "Release published: Version 1"
    assert card.color == COLOR_GREEN
    fields = {f["name"]: f["value"] for f in card.fields}
    assert fields["Tag"] == "`v1.0.0`"
    assert fields["Prerelease"] == "yes"

    workflow_payload = {
        "action": "completed",
        "workflow_run": {
            "name": "CI",
            "status": "completed",
            "conclusion": "success",
            "html_url": "https://github.com/o/r/actions/runs/1",
            "head_branch": "main",
            "event": "push",
            "pull_requests": [{"number": 7, "html_url": "https://github.com/o/r/pull/7"}],
        },
        "repository": repo(),
        "sender": user("alice"),
    }
    card2 = adapted("workflow_run", workflow_payload).embeds[0]
    assert card2.title == "Workflow run completed: CI [success]"
    assert card2.color == COLOR_GREEN
    fields2 = {f["name"]: f["value"] for f in card2.fields}
    assert fields2["Status"] == "completed"
    assert fields2["Conclusion"] == "success"
    assert fields2["Trigger"] == "push"
    assert fields2["Pull requests"] == "- [#7](https://github.com/o/r/pull/7)"

    check_payload = {
        "action": "completed",
        "check_run": {
            "name": "lint",
            "status": "completed",
            "conclusion": "failure",
            "html_url": "https://github.com/o/r/runs/2",
            "head_branch": "feat",
        },
        "repository": repo(),
        "sender": user("alice"),
    }
    card3 = adapted("check_run", check_payload).embeds[0]
    assert card3.title == "Check run completed: lint [failure]"
    assert card3.color == COLOR_RED

    suite_payload = {
        "action": "requested",
        "check_suite": {
            "status": "queued",
            "conclusion": None,
            "head_branch": "feat",
            "pull_requests": [],
        },
        "repository": repo(),
        "sender": user("alice"),
    }
    card4 = adapted("check_suite", suite_payload).embeds[0]
    assert card4.title == "Check suite requested: queued [queued]"
    assert card4.color == COLOR_AMBER
    assert card4.title_url == "https://github.com/o/r"


def test_github_ping_create_delete_fork_star_watch_and_unknown():
    ping = {
        "zen": "Keep it logically awesome.",
        "hook_id": 123,
        "repository": repo(),
        "sender": user("alice"),
    }
    card = adapted("ping", ping).embeds[0]
    assert card.title == "GitHub ping"
    assert card.color == COLOR_BLUE
    assert card.description == "_Keep it logically awesome._"
    assert {f["name"]: f["value"] for f in card.fields}["Hook ID"] == "123"

    create = {"ref": "feature", "ref_type": "branch", "repository": repo(), "sender": user()}
    card = adapted("create", create).embeds[0]
    assert card.title == "Branch create: feature"
    assert card.color == COLOR_GREEN

    delete = {"ref": "feature", "ref_type": "branch", "repository": repo(), "sender": user()}
    card = adapted("delete", delete).embeds[0]
    assert card.title == "Branch delete: feature"
    assert card.color == COLOR_RED

    fork = {
        "forkee": {"full_name": "bob/r", "html_url": "https://github.com/bob/r"},
        "repository": repo(),
        "sender": user("bob"),
    }
    card = adapted("fork", fork).embeds[0]
    assert card.title == "Repository forked: bob/r"
    assert card.color == COLOR_PURPLE

    star = {"action": "created", "repository": repo(), "sender": user()}
    assert adapted("star", star).embeds[0].color == COLOR_AMBER
    watch = {"action": "started", "repository": repo(), "sender": user()}
    card = adapted("watch", watch).embeds[0]
    assert card.title == "Repository starred"
    assert card.color == COLOR_GRAY

    unknown = {"action": "did_something", "repository": repo(), "sender": user("eve")}
    card = adapted("deployment_status", unknown).embeds[0]
    assert card.title == "GitHub event: deployment_status"
    assert card.color == COLOR_GRAY
    assert {f["name"]: f["value"] for f in card.fields}["Action"] == "did\\_something"


def test_github_event_inference_without_header():
    payload = {"zen": "hello", "hook_id": 1, "repository": repo()}
    msg = adapt_github(payload, {})
    assert msg.meta["event"] == "ping"
    assert msg.embeds[0].title == "GitHub ping"


def test_github_escapes_and_bounds_untrusted_content():
    payload = {
        "action": "opened",
        "issue": {
            "number": 1,
            "title": "<script>alert(1)</script>",
            "html_url": "javascript:alert(1)",
            "state": "open",
            "body": "x" * 3000 + "<img src=x onerror=alert(1)>",
            "user": {"login": "<b>evil</b>"},
            "labels": [{"name": "<i>l</i>"}],
        },
        "repository": repo(),
        "sender": {"login": "eve"},
    }
    headers, payload = gh("issues", payload)
    msg = adapt_github(payload, headers)
    card = msg.embeds[0]
    assert len(card.description) <= 1200
    assert card.title_url == "https://github.com/o/r"
    assert "<script>" in card.title
    ok, err, client, _ = deliver(payload, headers)
    assert ok is True and err is None
    html = client.sent[0][1].formatted_body
    assert "<script>" not in html
    assert "&lt;script&gt;" in html
    assert "javascript:" not in html


# ---- delivery integration ----

def test_render_and_send_github_card_through_common_renderer():
    payload = {
        "action": "opened",
        "pull_request": {
            "number": 12,
            "title": "Use [new] API #12",
            "html_url": "https://github.com/o/r/pull/12",
            "state": "open",
            "merged": False,
            "draft": False,
            "body": "Body line 1\nBody line 2",
            "user": user("bob"),
            "base": {"label": "o:main"},
            "head": {"label": "bob:feature"},
            "labels": [],
        },
        "repository": repo(),
        "sender": user("bob"),
    }
    headers, payload = gh("pull_request", payload)
    ok, err, client, info = deliver(payload, headers)
    assert ok is True and err is None
    content = client.sent[0][1]
    assert "<blockquote>" in content.formatted_body
    assert '<span data-mx-color="#2ECC71">■</span>' in content.formatted_body
    assert "<span data-mx-color=\"#2ECC71\">PR</span> #12 opened: Use [new] API #12" in content.formatted_body
    assert 'href="https://github.com/o/r/pull/12"' in content.formatted_body
    assert "Body line 1<br>Body line 2" in content.formatted_body
    assert content.body.startswith("hook: ")
    assert "GitHub • pull_request" in content.formatted_body
    assert info["content"] == "PR #12 opened: Use [new] API #12"


def test_github_parser_override_keeps_generic_behaviour():
    payload = {"message": "hello", "repository": repo()}
    headers = {"X-GitHub-Event": "push"}
    ok, err, client, _ = deliver(payload, headers, parser="generic")
    assert ok is True and err is None
    content = client.sent[0][1]
    assert "hello" in content.body
    assert "GitHub" not in content.formatted_body


def test_run_webhook_passes_headers_and_github_parser_to_delivery(monkeypatch):
    from aiohttp import hdrs
    from aiohttp.web import Response
    from tests.test_web import FakeRequest, make_delivery_plugin

    p = make_delivery_plugin()
    seen = {}

    async def deliver(token, data, headers=None):
        seen["token"] = token
        seen["data"] = data
        seen["headers"] = headers
        return True, None, {"event_id": "$e1", "room_id": ROOM, "content": "ok"}

    p._deliver_by_token = deliver
    req = FakeRequest(
        b'{"zen":"hi"}',
        headers={hdrs.CONTENT_TYPE: "application/json", "X-GitHub-Event": "ping"},
    )
    resp = run(p._run_webhook(req, "tok"))
    assert resp.status == 204
    assert seen["headers"]["X-GitHub-Event"] == "ping"
    assert seen["data"] == {"zen": "hi"}


def test_github_event_inference_for_all_structured_payloads():
    cases = [
        ({"pull_request": {}}, "pull_request"),
        ({"issue": {}, "comment": {}}, "issue_comment"),
        ({"issue": {}}, "issues"),
        ({"commits": [], "ref": "refs/heads/main"}, "push"),
        ({"release": {}}, "release"),
        ({"workflow_run": {}}, "workflow_run"),
        ({"check_run": {}}, "check_run"),
        ({"check_suite": {}}, "check_suite"),
    ]
    for payload, expected in cases:
        msg = adapt_github(payload, {})
        assert msg.meta["event"] == expected


def test_github_payload_model_contains_all_card_fields():
    from plugin.payloads import Card

    card = Card(
        title="T",
        title_url="https://example.com",
        description="D",
        color=0x123456,
        fields=[{"name": "n", "value": "v"}],
        author={"name": "a"},
        footer={"text": "f"},
        timestamp="2026-12-29T00:00:00Z",
        image={"url": "https://example.com/i.png"},
        thumbnail={"url": "https://example.com/t.png"},
        video={"url": "https://example.com/v.mp4"},
        provider={"name": "p"},
    )
    embed = card.to_embed()
    assert set(embed) == {
        "title", "url", "description", "color", "fields", "author", "footer",
        "timestamp", "image", "thumbnail", "video", "provider",
    }
    assert Card().to_embed() == {}


def test_github_helpers_handle_malformed_values():
    from plugin.payloads import _add_field, _author, _safe_url

    assert _safe_url(None) == ""
    assert _safe_url("ftp://example.com/x") == ""
    assert _safe_url("https://example.com/a b") == ""
    assert _safe_url('https://example.com/"x"') == ""
    assert _safe_url("https://example.com/a(b)") == "https://example.com/a%28b%29"
    assert _author("not-a-dict") is None
    assert _author({"login": ""}) is None
    assert _author({"login": "alice"}) == {"name": "alice"}
    fields = []
    _add_field(fields, "x", None)
    _add_field(fields, "x", "   ")
    _add_field(fields, "x", "ok")
    assert fields == [{"name": "x", "value": "ok", "inline": True}]


def test_github_gray_conclusion_and_release_draft_and_bad_commits():
    workflow = {
        "action": "completed",
        "workflow_run": {
            "name": "CI",
            "status": "completed",
            "conclusion": "neutral",
            "html_url": "https://github.com/o/r/actions/runs/3",
        },
        "repository": repo(),
        "sender": user(),
    }
    assert adapted("workflow_run", workflow).embeds[0].color == COLOR_GRAY

    release = {
        "action": "edited",
        "release": {
            "tag_name": "v1",
            "name": "",
            "html_url": "https://github.com/o/r/releases/tag/v1",
            "draft": True,
            "prerelease": False,
            "body": "",
        },
        "repository": repo(),
        "sender": user(),
    }
    card = adapted("release", release).embeds[0]
    assert card.title == "Release edited: v1"
    assert {f["name"]: f["value"] for f in card.fields}["Draft"] == "yes"

    push = {
        "ref": "refs/tags/v1",
        "commits": ["bad", {"id": "abc", "message": "ok"}],
        "repository": repo(),
        "sender": user(),
    }
    push_card = adapted("push", push).embeds[0]
    assert push_card.title == "o/r: Push to v1"
    assert "- `abc` ok" in push_card.description


def test_github_form_encoded_payload_json_is_expanded():
    import json

    payload = {"payload": json.dumps({
        "action": "opened",
        "issue": {
            "number": 5,
            "title": "Form payload",
            "html_url": "https://github.com/o/r/issues/5",
            "state": "open",
        },
        "repository": repo(),
        "sender": user(),
    })}
    card = adapted("issues", payload).embeds[0]
    assert card.title == "Issue #5 opened: Form payload"
    # Non-JSON/extra form fields are left untouched and degrade safely.
    msg = adapt_github({"payload": "not-json"}, {"X-GitHub-Event": "unknown"})
    assert msg.embeds[0].title == "GitHub event: unknown"
