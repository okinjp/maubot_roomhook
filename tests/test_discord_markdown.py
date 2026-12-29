"""Tests for Discord-style Markdown and token conversions."""

from plugin.bot import (
    format_discord_timestamp,
    markdown_to_html,
    transform_discord_tokens,
)


def test_discord_mentions_roles_channels_and_commands():
    assert transform_discord_tokens("hi <@123> <@!456> <@&789> <#555>") == (
        "hi @user(123) @user(456) @role(789) #channel(555)"
    )
    assert transform_discord_tokens("run </deploy:123456>") == "run /deploy"


def test_discord_custom_emoji_tokens():
    assert transform_discord_tokens("ok <:party:111> <a:dance:222>") == (
        "ok :party: :dance:"
    )


def test_discord_timestamp_styles():
    # 2026-12-29T02:00:00Z
    ts = "1798509600"
    assert format_discord_timestamp(ts, "t") == "02:00 UTC"
    assert format_discord_timestamp(ts, "T") == "02:00:00 UTC"
    assert format_discord_timestamp(ts, "d") == "2026-12-29"
    assert format_discord_timestamp(ts, "D") == "Dec 29, 2026"
    assert format_discord_timestamp(ts, "f") == "2026-12-29 02:00 UTC"
    assert format_discord_timestamp(ts, "F") == "2026-12-29 02:00:00 UTC"
    assert format_discord_timestamp(ts, "R", now=1798509600 - 7200) == "in 2 hours"
    assert format_discord_timestamp(ts, "R", now=1798509600 + 60) == "1 minute ago"


def test_discord_timestamp_token_in_markdown():
    out = markdown_to_html("at <t:1798509600:f>")
    assert "2026-12-29 02:00 UTC" in out


def test_discord_timestamp_rejects_unrepresentable_epoch():
    assert format_discord_timestamp("99999999999999999999", "f") == (
        "<t:99999999999999999999:f>"
    )


def test_discord_spoiler_and_underline():
    out = markdown_to_html("||secret <b>|| and __under__")
    assert '<span data-mx-spoiler>secret &lt;b&gt;</span>' in out
    assert "<u>under</u>" in out


def test_discord_multiline_blockquote():
    out = markdown_to_html(">>> line one\nline two")
    assert "<blockquote>" in out
    assert "line one" in out
    assert "line two" in out


def test_discord_single_line_blockquote_after_html_escape():
    out = markdown_to_html("> quoted")
    assert "<blockquote>" in out
    assert "quoted" in out


def test_discord_subtext():
    out = markdown_to_html("-# tiny note")
    assert "<small>tiny note</small>" in out


def test_discord_markdown_image_becomes_link():
    out = markdown_to_html("![pic](https://example.com/a.png)")
    assert 'href="https://example.com/a.png"' in out
    assert "pic" in out
    assert "!" not in out.replace("&", "")


def test_discord_mention_tokens_are_escaped_in_markdown():
    out = markdown_to_html("<@123> & <:wave:42>")
    assert "@user(123)" in out
    assert ":wave:" in out
    assert "&amp;" in out
