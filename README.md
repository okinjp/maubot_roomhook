# maubot_roomhook
A maubot plugin for room specific webhooks configurable from any room, with possibility to set per message profile (name and avatar) per webhook to give it a much cooler visual! No more loads of messages from the same bot user, for clients that have incorporated this MSC it will show whatever profile you want it to show for a specific webhook.

There are already maubot webhook plugins, but I could mainly find versions that predominantly think that the maubot admin is the only user of the webhooks (with auth and all defined here, and no !help dialogue with the clients). But I wanted to have a webhook bot that my server's users can set up themselves, with authentication and all per room with just talking to the webhook bot. So that is what I have tried to do here!

### クイックガイド

1. ボットを対象ルームに招待
2. `!webhook add <名前> [parser]` でフックを作成（URLとトークンが一度だけ表示されます）
3. `!webhook save <名前>` でトークン投稿を削除
4. 外部サービスに、追加時に表示されたアプリ用URLを設定
5. 確認は `!webhook show <名前>`、再発行は `!webhook rotate <名前>`、停止は `!webhook revoke <名前>`、削除は `!webhook delete <名前>`
6. コマンド一覧は `!webhook help`

Webガイド: `https://<host>/webhook/roomhook/`  
Markdown版: `https://<host>/webhook/roomhook/guide.md`


対応形式: Discord / Slack / GitHub / Jira / Open WebUI / 汎用。
`parser` は `auto|discord|slack|github|jira|openwebui|generic` を指定できます（省略時は `auto`）。

Webガイドの末尾には設定 `operator_url` を設定すると運用者リンクを表示できます（空欄時は非表示）。

`!webhook set <name> <key> <value>` の設定値:

- `fmt`: `markdown` | `html` | `plaintext`
- `type`: `m.text` | `m.notice`
- `raw`: `on` | `off`（`true`/`false`/`1`/`0` も可）
- `parser`: `auto` | `generic` | `discord` | `slack` | `github` | `jira` | `openwebui`

- Path URL: `https://<host>/webhook/roomhook/<token>`
- Bearer: `POST https://<host>/webhook/roomhook/send` + `Authorization: Bearer <token>`

追加時の表示例:

```text
🔗 Webhook created: `deploy`

Token (shown once): `AbC123...`
Run `!webhook save deploy` to store and redact this message.

Generic (Bearer):
POST https://matrix.example/webhook/roomhook/send
Authorization: Bearer AbC123...
Body: { "message": "hi" }

App URLs (path token): POST https://matrix.example/webhook/roomhook/AbC123...
- Discord-compatible: same URL (?wait=true optional)
- Slack Incoming Webhook URL: same URL (200 ok)
- GitHub Payload URL: same URL (Content-Type: application/json)
- Jira Cloud Webhook URL: same URL

Parser: `auto`
```

`parser=github` などを指定すると、GitHub Payload URL / Slack Incoming Webhook URL / Jira Cloud Webhook URL / Discord-compatible URL の専用ガイドと注意事項が表示されます。


Code is not beatiful, but it seems to work (but all functions are not battle tested yet..)

So this bot will allow you to;
- Invite the bot
- !webhook add "name" to generate a webhook config with bearer token, specific to this room only
- full url with tokens displayed, both with the option to use bearer token and inline url token if that is what is needed for your service
- Define all webhooks from a mgmt room of your choosing to avoid exposing tokens to the whole room

You can define in your config;
- Only allow users from your homeserver to use this bot
- PL needed to use bot
- Whether per-hook `fmt=html` (raw HTML into `formatted_body`) is allowed — off by default; only enable if every webhook source is trusted
- Whether the path-token routes `/<token>` (and legacy `/hook/<token>`) are enabled (path tokens end up in proxy/access logs, browser history, etc.)
- PLus a bit more; this is not fully polished

### Notes on management rooms and tokens

`!webhook add <name> [!room|#alias]` posts the freshly generated token
into the room you ran the command in — not into the target room. That
is the whole point of the mgmt-room pattern: keep the token out of the
room it gives access to. But it does mean **every other member of your
mgmt room can read the token until you run `!webhook save <name>`**
(which redacts the token message). Use a private room you own as your
mgmt room, and run `save` immediately after `add`/`rotate`.

Admin/PL is checked against the **target room**, not the mgmt room.
Use `!webhook perms [!room|#alias]` to verify what the bot will let
you do.

To change a hook in another room you must

- be a joined member of that room (power levels stay in the room state
  after someone leaves, so PL alone is not accepted),
- have power level ≥ `pl_required` there (default 50), and
- be on `local_homeserver_domain` if `restrict_admin_to_local` is on.

Users on `adminlist` skip these three checks. In all cases the bot
itself must be joined to the room.

### Moving a hook to another room

```
!webhook move <name> <!to|#alias>              # from the room you are in
!webhook move <name> <!from|#alias> <!to|#alias>   # from a mgmt room
```

The last room is always the destination. You need the rights above in
**both** rooms. The token, URLs, template and profile are unchanged, so
the sending service does not need to be reconfigured — and anyone
holding the token now posts into the new room. Run `!webhook rotate`
afterwards if that is not what you want.

Works in v12 rooms since Maubot works in v12 rooms..

### Webhook URLs

Each hook has two endpoint forms under the plugin base URL
(`webapp_url`, e.g. `https://matrix.example/webhook/<instance>/`):

- Bearer: `POST <base>/send` with `Authorization: Bearer <token>`
- Path token: `POST <base>/<token>`

The legacy path `POST <base>/hook/<token>` is still accepted for
backwards compatibility. `!webhook show` displays the short path form.

### Discord-compatible payloads

The webhook endpoint accepts Discord-style JSON payloads in addition to the
generic message fields:

- `content` is rendered as Markdown, and `embeds` are rendered into the same
  message (title, description, fields, author, footer, timestamp, image,
  thumbnail and video links). Each embed is rendered as a blockquote card; its
  `color` is applied to a title swatch and the first word of the title.
  Consecutive inline fields share a line, and author/footer icons are fetched
  through the same media cache as card images.
- `components` are rendered statically, including Components V2 (`container`,
  `section`, `text display`, `thumbnail`, `media gallery`, `file`, `separator`)
  and the legacy action-row buttons/selects. Link buttons become links; other
  interactive components are shown as text. Interaction callbacks are not
  supported.
- `poll` payloads are rendered as static cards (question, answers, duration
  and single/multiple-choice metadata). Voting itself is not supported.
- `username`, `avatar_url` and `icon_url` override the hook's display name and
  avatar for that message. Remote avatars must be public HTTPS images up to
  512 KiB and are uploaded to Matrix media and cached.
- Discord tokens such as `<@user>`, `<@&role>`, `<#channel>` and
  `<t:epoch:style>` timestamps are converted to readable text. Custom emoji
  (`<:name:id>` / `<a:name:id>`) are fetched from the Discord CDN, uploaded to
  Matrix media and shown inline (falling back to `:name:`). Discord's
  `||spoiler||`, `__underline__`, `-# subtext` and `>>>` blockquote Markdown
  are supported; fenced code blocks keep their language class and are protected
  from other formatting passes, and nested lists are supported.
- Attachments can be sent as `multipart/form-data` with a `payload_json` field
  and `files[n]` parts. Files are uploaded as Matrix media events after the
  text/embed message. Discord `attachments[].description` metadata becomes a
  Matrix media caption. The whole request (including attachments) is subject to
  `max_body_bytes`.
- Add `?wait=true` (or `?wait=1`) to receive HTTP 200 with a simplified Discord
  message object: the first Matrix event ID, room ID, content, timestamp and
  uploaded attachments (Matrix event ID, filename, size, content type and
  `mxc://` URL). Without `wait`, successful deliveries still return HTTP 204.

These features are a compatibility bridge, not a full Discord webhook server:
Discord snowflake IDs, interaction responses, editing/deleting messages and
other Discord API features are not emulated.

### Payload formats (parser)

Each hook has a `parser` setting (default `auto`). Set it with
`!webhook set <name> parser <auto|generic|discord|slack|github|jira> [!room|#alias]`
and inspect it with `!webhook show`.

- `auto` detects GitHub webhooks from the `X-GitHub-Event` header; other
  payloads keep the existing generic/Discord behaviour.
- `github` adapts common GitHub events (`push`, `pull_request`, `issues`,
  `issue_comment`, `release`, `workflow_run`, `check_run`, `check_suite`,
  `create`, `delete`, `fork`, `star`, `watch`, `ping`) into the common card
  renderer. Unknown events get a generic GitHub summary card.
- `generic` / `discord` explicitly keep the old behaviour.
- `parser=slack` adapts Block Kit blocks (`header`, `section`, `context`,
  `divider`, `image`, `actions`, `rich_text`, `input`, `file`, `video`,
  `table`) and legacy `attachments`, plus Slack mrkdwn. Successful requests
  return HTTP 200 with body `ok`.
- `parser=jira` adapts Jira Cloud `webhookEvent` payloads, issue fields,
  changelogs, comments and Atlassian Document Format (ADF) descriptions.
  Embed accent color follows the issue status category.

### Remote card images

Images referenced by webhook cards (for example Discord embed `image` /
`thumbnail`) are fetched from public HTTPS URLs, uploaded to Matrix media
and rendered inline as `<img src="mxc://...">` inside the card. Fetching is
enabled by default and can be disabled with `fetch_remote_media: false`.
Uploads are cached by both source URL and file content hash, so repeated
URLs and identical bytes from different URLs reuse the same Matrix media.
Size, content-type, DNS/private-address and dimension limits apply.

### Install

Grab the latest `.mbp` from the
[Releases](https://github.com/palchrb/maubot_roomhook/releases) page
and upload it to your maubot instance via the web UI. A new release
is built automatically when the `version` field in `maubot.yaml`
is bumped on `main`.

### Build from source

```sh
zip -r vibb.me.roomwebhooks.mbp maubot.yaml base-config.yaml plugin \
    -x 'plugin/__pycache__/*' 'plugin/*.pyc'
```

Then upload the resulting `.mbp` to maubot.

Feel free to contact me [on Matrix](https://matrix.to/#/#whatever:vibb.me)

### 死活監視

公開ヘルスチェック:

```text
GET https://<host>/webhook/roomhook/health
```

- 正常時: HTTP 200
  ```json
  {"status":"ok","checks":{"plugin":"ok","database":"ok","matrix":"ok"}}
  ```
- 異常時: HTTP 503（`checks` 内の失敗項目が `error`）
- `health_enabled` / `health_cache_seconds` / `health_matrix_timeout` で制御可能

Zabbixテンプレートは `contrib/zabbix/webhook_bot_health.yaml` にあります。
Uptime KumaのJSON Query設定例は `contrib/uptime-kuma/webhook_bot_health.txt` にあります。
HTTP agentで `/health` を取得し、JSONPathで `status` / `checks.*` を依存アイテム化します。
URL・監視間隔・タイムアウト・NODATA期間・許容ステータスコード・正常値はテンプレートマクロ
（`{$WEBHOOK.HEALTH.URL}` など）でホスト/テンプレート単位に変更できます。
