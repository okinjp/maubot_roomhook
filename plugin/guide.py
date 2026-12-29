"""Single source for user-facing help/guide text (Matrix and web)."""

import re
from typing import Dict, Tuple

GUIDE_TITLE = "Matrix Webhook 使い方"

SETTING_VALUES: Dict[str, Tuple[str, ...]] = {
    "fmt": ("markdown", "html", "plaintext"),
    "type": ("m.text", "m.notice"),
    "raw": ("on", "off", "true", "false", "1", "0"),
    "parser": ("auto", "generic", "discord", "slack", "github", "jira", "openwebui"),
}


def _set_help_lines() -> str:
    fmt = " | ".join(f"`{v}`" for v in SETTING_VALUES["fmt"])
    mtype = " | ".join(f"`{v}`" for v in SETTING_VALUES["type"])
    parser = " | ".join(f"`{v}`" for v in SETTING_VALUES["parser"])
    return "\n".join([
        "- `!webhook set <name> <key> <value>` — フック設定変更",
        f"  - `fmt`: {fmt}",
        f"  - `type`: {mtype}",
        "  - `raw`: `on` | `off` (`true`/`false`/`1`/`0` も可)",
        f"  - `parser`: {parser}",
    ])


def _bot_label(bot_id: str = "", with_markup: bool = True) -> str:
    bid = (bot_id or "").strip()
    if not bid:
        return "ボット"
    if with_markup:
        return f"ボット（`{bid}`）"
    return f"ボット（{bid}）"


def render_help_markdown(base_url: str = "", bot_id: str = "") -> str:
    base = (base_url or "").rstrip("/")
    bot_line = f"- ボット: `{bot_id.strip()}`\n" if (bot_id or "").strip() else ""
    return (
        "**Per-room webhooks — クイックガイド**\n\n"
        "1. `!webhook add <name> [parser]` — URLとトークンを表示（一度だけ）\n"
        "2. `!webhook save <name>` — トークン投稿を削除\n"
        "3. 外部サービスに表示されたURLを設定\n"
        "4. `!webhook show <name>` — URL確認（トークンなし）\n"
        "5. `!webhook rotate <name>` — トークン再発行 / `revoke` 停止 / `delete` 削除\n\n"
        f"{bot_line}"
        "**対応形式**\n"
        "- Discord / Slack / GitHub / Jira / Open WebUI / 汎用（`parser` で指定、既定は自動判定）\n"
        f"- Path URL: `{base}/<token>`\n"
        f"- Bearer: `POST {base}/send` + `Authorization: Bearer <token>`\n"
        f"- Webガイド: `{base}/`（Markdown: `{base}/guide.md`）\n\n"
        "**管理**\n"
        "- `!webhook list` / `move` / `perms`\n"
        f"{_set_help_lines()}\n"
        "- `!webhook tpl` / `!webhook profile ...`\n"
    )


def _operator_link(operator_url: str = "") -> str:
    url = (operator_url or "").strip()
    if not re.fullmatch(r"https://?[^\s<>\"\'()]+", url, re.IGNORECASE):
        return ""
    return f"運用者: [{url}]({url})"


def render_guide_markdown(
    base_url: str = "", bot_id: str = "", operator_url: str = ""
) -> str:
    base = (base_url or "").rstrip("/")
    bot_label = _bot_label(bot_id)
    bot_plain = _bot_label(bot_id, with_markup=False)
    operator = _operator_link(operator_url)
    operator_block = f"\n\n---\n\n{operator}" if operator else ""
    return f"""# {GUIDE_TITLE}

## クイックスタート

1. {bot_label}を対象ルームに招待
2. `!webhook add <名前> [parser]` でフックを作成（URLとトークンが一度だけ表示されます）
3. `!webhook save <名前>` でトークン投稿を削除
4. 外部サービスに、追加時に表示されたURLを設定
5. `!webhook show <名前>` でURL確認
6. `!webhook rotate <名前>` で再発行、`revoke` で停止、`delete` で削除

## エンドポイント

- Bearer: `POST {base}/send` + `Authorization: Bearer <token>`
- Path token: `POST {base}/<token>`
- 旧互換: `POST {base}/hook/<token>`（互換用。新しい設定はPath tokenを推奨）

## アプリ別設定

### Discord / Discord互換サービス

- URL: `POST {base}/<token>`
- 形式: JSON または multipart/form-data
- 対応: content、embeds、Components V2、poll、attachments、custom emoji
- `?wait=true` を付けると作成されたイベント情報をJSONで返します
- 返却: 通常 `204`、`wait=true` は `200`

### Slack

- Slack Incoming Webhook URL: `POST {base}/<token>`
- 形式: Block Kit `blocks` / 旧式 `attachments`
- 対応: mrkdwn、rich_text、table、input、file、select、button
- 返却: 成功時 `200 ok`

### GitHub

- GitHub Payload URL: `POST {base}/<token>`
- Content-Type: `application/json`
- `X-GitHub-Event` からイベント種別を自動判定
- GitHub標準WebhookはAuthorizationヘッダーを設定できないため、Path token URLを使用してください
- Secretは空欄（署名検証は未実装）
- 主な対応: push / pull_request / issues / issue_comment / release / workflow_run / check_run / check_suite など

### Jira Cloud

- Jira Cloud Webhook URL: `POST {base}/<token>`
- 形式: Jira Cloud `webhookEvent` JSON
- 対応: issue / comment / changelog / ADF description
- 色はStatus基準（done=緑、in progress=青、blocked=黄、to do=灰、deleted=赤）

### Open WebUI

- Open WebUI Admin Event Webhook URL: `POST {base}/<token>`
- 汎用URLとしてイベントエンベロープJSONを受信します
- `schema` / `id` / `event` / `resource` / `operation` / `created_at` などをカード表示します
- `actor` / `subject` / `data` はマスクせずそのまま表示します
- `id` による多重通知防止（既定TTL 3600秒）に対応しています
- フォームサインアップは `user.created` と `auth.signed_up` の2イベントを発火するため、必要ならOpen WebUI側で購読イベントを絞ってください

### 汎用

- `message` / `text` / `msg` / `content` / `body` を本文として受け付けます
- `title` を付けると見出しとして表示されます
- それ以外のフィールドのみの場合はJSONとして表示されます

## コマンド一覧

- `!webhook add <name> [parser] [!room|#alias]` — フック作成
- `!webhook save <name> [!room|#alias]` — トークン投稿を削除
- `!webhook show <name> [!room|#alias]` — エンドポイント確認
- `!webhook rotate <name> [!room|#alias]` — トークン再発行
- `!webhook revoke <name> [!room|#alias]` — 停止
- `!webhook delete <name> [!room|#alias]` — 削除
- `!webhook move <name> [!from|#alias] <!to|#alias>` — 別ルームへ移動
- `!webhook list [!room|#alias]` — 一覧
- `!webhook perms [!room|#alias]` — 権限診断
{_set_help_lines()}
- `!webhook tpl <name> reset|message <code> [!room|#alias]` — テンプレート
- `!webhook profile show|set|reset|mode|prefix <name> ...` — プロフィール設定
  - `mode`: `static` | `email_from`
  - `prefix`: `on` | `off`

## parser の種類

- `auto` — 高信頼な形式を自動判定（GitHub/Slack/Jira/Discordの専用形式）
- `generic` — 汎用フィールド処理
- `discord` — Discord形式として処理
- `slack` — Slack Block Kit / attachments として処理
- `github` — GitHub Webhook として処理
- `jira` — Jira Cloud Webhook として処理
- `openwebui` — Open WebUI Event Webhook エンベロープとして処理

## リクエスト例

### 汎用 Bearer

```bash
curl -X POST "{base}/send" \\
  -H "Authorization: Bearer <token>" \\
  -H "Content-Type: application/json" \\
  -d '{{"message":"hello"}}'
```

### Path token

```bash
curl -X POST "{base}/<token>" \\
  -H "Content-Type: application/json" \\
  -d '{{"message":"hello"}}'
```

### Discord形式

```json
{{
  "username": "Deploy Bot",
  "content": "Deploy finished",
  "embeds": [
    {{
      "title": "Release 1.2.3",
      "description": "Production deploy succeeded",
      "color": 3066993
    }}
  ]
}}
```

### Slack形式

```json
{{
  "text": "Deploy finished",
  "blocks": [
    {{
      "type": "section",
      "text": {{"type": "mrkdwn", "text": "*Deploy* finished"}}
    }}
  ]
}}
```

### GitHub形式

GitHub WebhookのPayload URLに `{base}/<token>` を設定し、Content-Typeを `application/json`、Secretを空欄にします。

### Jira Cloud形式

Jira Cloud Webhook URLに `{base}/<token>` を設定します。

## ヘルスチェック

- `GET {base}/health`
- 正常時: HTTP 200、`{{"status":"ok","checks":{{"plugin":"ok","database":"ok","matrix":"ok"}}}}`
- 異常時: HTTP 503

## 対象ボット

- {bot_plain}

## セキュリティと注意

- トークンは作成時のみ表示されます
- `!webhook save <name>` でトークン投稿を早めに削除してください
- Path token URLはアクセスログに残る可能性があります
- 漏洩したら `!webhook rotate <name>` で再発行してください
- 不要になったフックは `!webhook delete <name>` で削除してください{operator_block}
"""
