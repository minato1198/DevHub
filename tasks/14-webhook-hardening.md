# 14. Webhook 通知の堅牢化(署名・リトライ・配信履歴)

## 目的

既存の Webhook 通知(`_notify_pass`、60 秒周期、`{"text": ...}` を 1 回 POST)を、受信側で改ざん検証できる HMAC 署名付きにし、失敗時の指数バックオフ再試行・最大試行回数・配信履歴の可視化・手動再送・テスト送信を追加する。URL や秘密情報をログに出さない方針を維持する。

## 現状

- `main._notify(url, text)` は `{"text": text}` を `urllib.request` で POST し、失敗しても次の 60 秒パスで無制限に再試行する。試行回数・最終エラー・送信履歴は残らない
- `_notify_pass` は `settings.notify_webhook_url` と `notify_events` を読み、audit イベント(`idle_stop`, `start_blocked`、計画 11 で `disk_low` 等を追加)とプローブ down を `notify_sent` テーブルで重複排除している
- 通知イベントは `NOTIFY_EVENTS` にハードコード。URL の形式検証はなく、秘密トークン(署名用)の設定はない
- 管理画面の Webhook 設定は URL とイベントチェックボックスのみ。送信履歴・失敗理由を見る画面はない
- `settings` テーブルに `llm_api_key` 等の秘密が平文で入る既存慣例がある(DB は portal データ volume 内、バックアップは管理者のみダウンロード可)

## 設計

### 設定と検証

- `DEFAULT_SETTINGS` に追加:
  - `notify_webhook_secret`: 既定 `""`。空なら署名ヘッダを付けずに送信(後方互換)。設定時は HMAC-SHA256 署名を付与
- `/admin/settings` Webhook カードの変更:
  - `notify_webhook_url`: 保存時に検証。前後空白除去後、空なら無効。`urllib.parse.urlsplit` で scheme が `http`/`https`、host 非空、fragment なし、空白・制御文字なし、長さ 2048 以下。不正なら `error.html` で理由を表示(URL 値は画面に再表示しない)
  - `notify_webhook_secret`: `<input type="password" autocomplete="new-password" value="">`。placeholder は設定済みかどうかで「設定済み(変更時のみ入力)」/「署名用の共有秘密」。**入力が空なら既存値を維持**、`notify_webhook_secret_clear` チェックボックスで削除。保存時に前後空白除去、1〜512 文字、制御文字禁止
  - 秘密は GET レスポンスの HTML に値を出さない。audit `save_settings` は従来どおり値を記録しない
- URL や秘密はログ・エラー文字列に含めない

### 署名仕様(README に受信側検証例を掲載)

- ペイロード(UTF-8 JSON): `{"text": "<通知本文>", "event": "<idle_stop|start_blocked|probe_down|disk_low|backup_failed|backup_stale|test>"}`
  - 既存の `text` キーは維持(Slack 互換)。`ensure_ascii=False` で UTF-8 バイト列を作り、署名は **その送信バイト列そのもの** に対して計算
- リクエストヘッダ:
  - `Content-Type: application/json; charset=utf-8`
  - `User-Agent: DevHub-Notifier/1`
  - `X-DevHub-Event: <event>`
  - `X-DevHub-Delivery: <dedupe_key>`(例 `audit:123`、`probe:4:30001:2026-12-16T...`。再試行でも同じ値)
  - `X-DevHub-Timestamp: <unix 秒>`(試行ごとに現在時刻で更新)
  - `X-DevHub-Signature-256: sha256=<hex>`(秘密設定時のみ)
- 署名計算: `HMAC-SHA256(key = secret.encode("utf-8"), msg = f"{timestamp}.".encode("utf-8") + body_bytes).hexdigest()`
- 受信側は `timestamp` が許容範囲(例 ±5 分)であること、`hmac.compare_digest` で署名検証することを README の Python 例で示す
- 通知モジュール `platform/app/notifier.py` 新規:
  - `build_payload(event, text) -> bytes`
  - `sign(secret, timestamp, body) -> str`
  - `send_webhook(url, secret, event, text, delivery_key, timeout=5) -> tuple[bool, str]`
    - 成功: `200 <= status < 300` で `(True, "")`
    - 失敗: `(False, "http_<code>")` / `"timeout"` / `"connection_error"` / `"invalid_url"` など **分類文字列のみ**。例外の `str` や URL は返さない・ログしない
    - `urllib.request` の `HTTPError` は `code` のみ使用。応答本文は読まない

### 配信テーブルと再試行(SCHEMA v8)

```sql
CREATE TABLE IF NOT EXISTS notify_deliveries (
    dedupe_key      TEXT PRIMARY KEY,
    event           TEXT NOT NULL,
    text            TEXT NOT NULL,
    status          TEXT NOT NULL CHECK(status IN ('pending', 'sent', 'dead')),
    attempts        INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TEXT,
    last_error      TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL,
    last_attempt_at TEXT,
    sent_at         TEXT
);
CREATE INDEX IF NOT EXISTS notify_deliveries_due
    ON notify_deliveries(status, next_attempt_at);
```

- `SCHEMA_VERSION = 8`(計画 09 → v5、10 → v6、13 → v7 の後。追加テーブルのみで既存テーブル変更なし)
- 既存 `notify_sent` テーブルは旧データ互換のため残す。新規コードは `notify_deliveries` を正としつつ、`db.was_notified(key)` が真なら旧送信済みとしてスキップし、成功時に従来どおり `mark_notified(key)` も呼ぶ(アップグレード直後の最大 90 秒ウィンドウの二重送信を防止)
- 定数: 最大試行 `NOTIFY_MAX_ATTEMPTS = 5`、バックオフ秒 `NOTIFY_BACKOFF = (60, 300, 900, 3600)`(1 回目失敗後 60 秒、2 回目後 300 秒、3 回目後 900 秒、4 回目後 3600 秒、5 回目失敗で `dead`)。テスト用に差し替え可能な引数/定数にする
- `db` 関数:
  - `ensure_notify_delivery(dedupe_key, event, text)` — `INSERT OR IGNORE` で `pending`、`next_attempt_at = now`、`created_at = now`
  - `get_notify_delivery(dedupe_key)` / `list_notify_deliveries(limit=100, status=None)`
  - `due_notify_deliveries(now, limit=10)` — `status='pending' AND next_attempt_at <= ? ORDER BY next_attempt_at, created_at LIMIT ?`
  - `record_notify_success(dedupe_key, now)` — `status='sent'`, `attempts=attempts+1`, `sent_at=now`, `next_attempt_at=NULL`, `last_attempt_at=now`, `last_error=''`
  - `record_notify_failure(dedupe_key, error, now, max_attempts, backoff)` — `attempts+1`。`attempts >= max_attempts` なら `status='dead', next_attempt_at=NULL`、それ以外は `status='pending'` と次回時刻。`last_error` は分類文字列のみ(200 文字上限)
  - `retry_notify_delivery(dedupe_key, now)` — `dead`/`pending` を `attempts=0, status='pending', next_attempt_at=now, last_error=''` に戻す(`sent` は対象外で False)
  - `prune_notify_deliveries(days=30)` — `sent`/`dead` で `created_at` が古い行を削除
- `_notify_pass` の流れ(60 秒周期のまま):
  1. `notify_webhook_url` が空なら何もしない。イベント集合を `NOTIFY_EVENTS` と設定から計算
  2. 既存どおり候補検出(audit の `recent_audit`、プローブ flap)。`db.was_notified(key)` ならスキップ。`db.ensure_notify_delivery(key, event, text)` で enqueue。設定で無効なイベントの `pending` 行は削除(無効化後に古い通知を送らない)
  3. `db.due_notify_deliveries(now, limit=10)` を取得し、各件について現在有効なイベントか確認 → `notifier.send_webhook(...)` → 成功なら `db.mark_notified(key)` + `record_notify_success`、失敗なら `record_notify_failure`
  4. `prune_notify_deliveries()` を実行(軽量なので毎パスで可)
  - 1 パスの最大送信数 10・1 件 5 秒タイムアウト。失敗が続く場合は `_idle_loop` を長時間止めないよう send の例外/タイムアウトを必ず捕捉する
  - 通知本文・エラーに秘密や URL を含めない。テスト送信は配信テーブルに残さない(または `test:<timestamp>` を記録して sent/dead にする。実装は audit `test_webhook` + 画面メッセージで結果を返す)

### 管理 UI

- 新規 `GET /admin/notifications`(`require_admin`)+ `admin_notifications.html`:
  - 一覧(新しい順、最大 100 件): event / dedupe_key / status バッジ / attempts / last_error / created_at / last_attempt_at / next_attempt_at / sent_at
  - `?status=pending|sent|dead` フィルタ
  - `dead` または `pending` に「再送」ボタン(`POST /admin/notifications/retry`、csrf、hidden `key`)。`db.retry_notify_delivery` 成功後 audit `retry_notification`、303。再送は次の 60 秒パスで送られる(即時実行しない)
  - 説明: 最大 5 回・指数バックオフ、URL/秘密変更後の再送は手動
- `admin_settings.html` の Webhook カード:
  - 上記 URL/秘密/クリアの入力、署名の説明、`/admin/notifications` へのリンク
  - 「テスト送信」ボタン(`POST /admin/settings/webhook-test`、csrf): 現在の URL/秘密で `event="test"`、本文 `DevHub: Webhook テスト通知` を同期送信し、成功/失敗(分類文字列のみ)を `/admin/settings?msg=...` に表示。audit `test_webhook` detail 成功可否。URL 未設定ならエラー。送信結果の詳細エラーは URL を含まない
- `base.html` の admin ナビに「通知」を追加(または設定画面からのリンクのみでもよいが、履歴を見る導線として追加)
- イベント一覧は計画 11 の追加分(`disk_low`, `backup_failed`, `backup_stale`)を含む。`_notify_audit_text` は各イベントの日本語文面を返す
- README に署名仕様・検証サンプル・再試行仕様・テスト送信・既存の「URL はログに出さない」方針を追記

## 実装手順

1. `notifier.py` 新規(`build_payload` / `sign` / `send_webhook`、HMAC 検証サンプル用の純粋関数)
2. `db.py`: `SCHEMA_VERSION = 8`、`notify_deliveries` テーブルと 7 関数
3. `main.py`: `_notify` を `notifier.send_webhook` に置換、`_notify_pass` を配信テーブル方式へ、`NOTIFY_BACKOFF` / `NOTIFY_MAX_ATTEMPTS`、`admin_save_settings` の URL/秘密検証、`/admin/notifications`、retry、`/admin/settings/webhook-test`
4. `admin_settings.html` 更新、`admin_notifications.html` 新規、`base.html` ナビ
5. `README.md` 署名仕様と受信側検証例
6. テスト(計画 16): ローカル HTTP サーバーでヘッダ・署名・本文を検証、4xx/5xx/タイムアウトの分類、バックオフ・最大試行・dead・再送・prune の状態遷移

## 受け入れ条件

- [ ] 秘密設定時、全通知に `X-DevHub-Event` / `X-DevHub-Delivery` / `X-DevHub-Timestamp` / `X-DevHub-Signature-256` が付き、受信側で `timestamp + "." + body` の HMAC-SHA256 を検証できる
- [ ] 秘密未設定時は従来どおり `{"text": ...}` が届き、署名ヘッダは付かない(UI に未設定の注意が表示される)
- [ ] URL と秘密は GET 画面・audit・アプリログ・エラー文字列に出ない。空欄保存で既存秘密が維持され、クリアで削除される
- [ ] 送信失敗は最大 5 回・指定バックオフで再試行され、5 回失敗で `dead` になる。成功した通知は再送されない
- [ ] `/admin/notifications` で履歴・失敗理由・試行回数・次回時刻を確認でき、dead/pending を手動再送できる
- [ ] テスト送信ボタンで現在の設定のまま署名付きテスト通知を送り、結果を画面で確認できる
- [ ] イベント無効化後はそのイベントの pending 通知が送られない
- [ ] 不正な Webhook URL(http/https 以外、制御文字、長すぎ)が保存時に拒否される

## 規模・リスク

M。リスク: (1) 通知パスが遅い Webhook で `_idle_loop` を遅らせる — タイムアウト 5 秒・1 パス最大 10 件に制限し、失敗を記録して次パスへ。(2) バックオフ中に URL/秘密を変更した場合の扱い — 次回試行時に新しい設定で送られる。即時再送は履歴画面の再送ボタンで行う。(3) `notify_deliveries.text` にプロジェクト名や監査 detail が保存される — 既存 audit と同じ機密度として扱い、保持 30 日の prune と管理者のみの閲覧にする。(4) 既存 `notify_sent` との二重管理 — 成功時に両方記録し、旧キーはスキップ判定にのみ使う。移行は追加テーブルのみでダウンタイムなし。
