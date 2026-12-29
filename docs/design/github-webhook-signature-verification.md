# GitHub Webhook Secret 署名検証の設計検討

Status: **設計のみ（未実装）**  
対象: `parser=github` / GitHub Webhook (`X-Hub-Signature-256`)

## 背景

GitHub の標準 Webhook は任意の HTTP ヘッダーを追加できないため、
`Authorization: Bearer <token>` を GitHub から直接送ることはできない。
現状のプラグインでは以下の Path token URL を使用している。

```text
POST https://<host>/webhook/roomhook/<token>
```

Path token は URL に含まれるためアクセスログ等に残る可能性がある。
GitHub の Webhook Secret による HMAC-SHA256 署名検証を併用すると、
トークンが漏洩しても Secret を知らない第三者は正規の署名リクエストを作れない。

## 目標

- GitHub の `X-Hub-Signature-256` をフック単位の Secret で検証できるようにする
- Secret 未設定の既存フックは従来どおり動作させる
- 署名検証失敗時は配信・JSON parse を行わず 401 を返す
- Secret をログ、エラー応答、`!webhook show` 等に漏らさない
- 既存の Path token / parser 自動判定 / 各アダプターと共存させる

## 現状の処理フローと問題

```text
_run_webhook()
  → _parse_body() がリクエスト本文を読み取り JSON 等へ変換
  → _deliver_by_token() がトークンからフックを解決
  → _render_and_send()
```

署名検証は **JSON 変換前の raw body バイト列** に対して行う必要があるが、
現状は `_parse_body()` 内で本文を読み切って変換している。
またトークン解決より前に本文を読んでいるため、Secret の取得順序も変更が必要。

## 設計

### 1. raw body の保持

`_run_webhook()` で `max_body_bytes` を適用しながら本文を1回だけ読み、
raw bytes を保持したまま `_deliver_by_token()` へ渡す。

```text
_run_webhook()
  → raw body を上限付きで読む
  → _deliver_by_token(token, raw_body, headers)
      → フック解決（token / revoked）
      → Secret があれば X-Hub-Signature-256 を raw body で検証
      → 成功後に _parse_body_raw(raw_body, headers) で JSON/form/multipart 変換
      → Rate limit / render / send
```

注意:

- JSON をパースして再シリアライズすると空白・改行・キー順が変わるため署名が一致しない
- `application/json` / `application/x-www-form-urlencoded` の `payload=...` のどちらも raw body 全体が署名対象
- `max_body_bytes` 超過は署名検証前でも 413
- `ping` イベントも署名検証対象
- 署名検証失敗時は JSON parse や配信処理へ進まない

### 2. Secret の保存

`room_hooks` にフック単位の Secret カラムを追加する案。

```sql
ALTER TABLE room_hooks ADD COLUMN github_secret TEXT NOT NULL DEFAULT '';
```

- 空文字 = 署名検証無効（既存フック互換）
- フックごとに異なる Secret を設定可能
- HMAC 検証には元の Secret が必要なのでハッシュ化保存はできない
- DB ファイルの権限管理を前提とする
- 将来 Slack 等の署名検証にも展開するなら `webhook_secret` 等の共通名も検討

### 3. Secret 設定方法

既存の `!webhook set` に追加する案:

```text
!webhook set <name> secret <secret>
!webhook set <name> secret off
```

- Secret 値はコマンドメッセージに残るため、管理ルームまたは DM で設定するよう案内する
- ボットの応答には Secret 値を含めない
- `!webhook show` では `secret_configured: yes/no` のみ表示
- `!webhook rotate` は URL token の再発行であり、GitHub Secret とは別物
- Secret 変更時は GitHub 側の Secret も同時に変更する必要がある

### 4. 署名検証アルゴリズム

1. `X-Hub-Signature-256` ヘッダーを大文字小文字を無視して取得
2. 値が `sha256=<64桁hex>` の形式であることを確認
3. `hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()` を計算
4. `hmac.compare_digest()` で timing-safe に比較
5. 失敗時は `401 bad_signature`（内部情報なし）

方針:

- SHA-256 のみ対応。旧 `X-Hub-Signature`（SHA-1）は使わない
- ヘッダーなし / 形式不正 / 不一致はすべて失敗
- Secret が空欄なら検証を行わず従来動作
- GitHub Enterprise も同じヘッダー仕様なので同じ処理で対応可能

### 5. エラー応答・ログ

- 署名失敗: HTTP 401、本文は `bad_signature` 程度に限定
- ログには event 種別・`X-GitHub-Delivery` 等の限定情報のみ
- Secret、署名値、raw body、期待値はログへ出さない
- GitHub は非 2xx を配信失敗として扱うため、Secret 設定ミス時は Ping 等で確認できるようにする

### 6. リプレイと重複

GitHub の HMAC 署名にはタイムスタンプが含まれないため、
署名検証は「正規の送信元が作ったリクエストであること」を示すが、
捕捉したリクエストの再送を完全には防げない。

- HTTPS と Path token の秘匿性で緩和
- 必要なら `X-GitHub-Delivery` をキーにした TTL 付き重複排除を追加
- GitHub の再配信を考慮し、重複排除は任意機能とする

## 互換性

- `github_secret` が空欄の既存フックは署名検証なしで従来どおり動作
- Path token のみの既存設定も維持
- `parser=auto` の GitHub ヘッダー判定は従来どおり
- Webhook 配信以外の `!webhook` コマンドやガイドには影響させない

## テスト観点

- 正しい署名で 200/204
- Secret 未設定時は署名ヘッダーなしでも成功
- 署名ヘッダーなし / 形式不正 / 異なる Secret / body 改ざんで 401
- JSON の空白・改行を変えると署名不一致になることを確認
- SHA-1 の旧ヘッダーのみの場合は拒否
- 署名検証失敗時に JSON parse・配信・rate limit が実行されない
- `ping` / URL-encoded form / 大きい body の扱い
- Secret が show・ログ・エラー応答に含まれない
- migration と既存 SQLite/Postgres テスト
- 実環境 GitHub Webhook の Ping とイベント配信確認

## 実装タスク

- [ ] raw body を1回だけ読み、parse と配信を分離する
- [ ] `room_hooks.github_secret` 追加マイグレーション
- [ ] 署名検証関数とタイミングセーフ比較
- [ ] `!webhook set ... secret ...` と `show` の表示対応
- [ ] 401 エラー応答とログの秘匿対応
- [ ] 単体・結合テスト
- [ ] README / Webガイドの GitHub 設定手順更新
- [ ] 実環境 Webhook での Ping / イベント確認

## 未決事項

- Secret の設定をコマンド引数で受けるか、より秘匿性の高い入力方法にするか
- Secret のフック単位保存 vs インスタンス共通設定
- 将来の共通署名基盤（Slack signing secret 等）を見据えたカラム名
- `X-GitHub-Delivery` による重複排除を初期実装に含めるか
