# 04. 監査ログ閲覧 UI + webhook 通知

## 目的

`audit()` は全イベントを記録済みなのに管理画面から見えない。admin に監査ページを与え、さらに重要イベント(アイドル停止・起動ブロック・プレビュー up→down)を webhook(LINE/Slack 形式)で通知する。

## 現状

- `audit` テーブル(`created_at, actor, action, detail`)+ `db.audit()`。記録例: `bootstrap_admin`, `create_user`, `create_project`, `workspace_stop`, `idle_stop`, `start_blocked`, `workspace_pair`, `archive_project` …
- admin 画面は `/admin/users` と `/admin/settings` のみ
- `_idle_pass`(idle_stop)・`_probe_pass`(probe 記録)が 60 秒サイクル

## 設計

### 監査ページ

- `GET /admin/audit`(`require_admin`): 直近 200 件 + フィルタ(`?actor=`、`?action=`、`?q=`(detail LIKE、パラメータ化))、ページネーション(`?before=<audit_id>`)
- `db.list_audit(actor=None, action=None, q=None, before=None, limit=200)`
- `admin_audit.html`: 時刻・actor・action・detail のテーブル。admin ナビ(ユーザー/設定)に「監査」タブ追加
- 保持: `audit` は無制限のまま(小さい)。将来必要なら prune

### 通知

- settings 追加(`DEFAULT_SETTINGS` + admin_settings.html):
  - `notify_webhook_url`(空 = 無効)
  - `notify_events`(カンマ区切り: `idle_stop,start_blocked,probe_down`)
- 検出は `_notify_pass`(`_idle_loop` の 3 本目の pass、60 秒):
  - `idle_stop` / `start_blocked`: 直近 60 秒の audit 行を読む(`action` + `created_at >= datetime('now','-60 seconds')`)→ 送信済み id を `notify_sent(audit_id)` テーブル(v3)で重複防止
  - `probe_down`: 各稼働プロジェクトの最新 probe が ok=1 で、1 周期前の最新が ok=0 → 遷移を 1 回だけ送信(`preview_probes` から 2 周期分の最新を比較)
- 送信: stdlib `urllib.request.urlopen` POST `{"text": "..."}`(JSON)。タイムアウト 5s、失敗は log + 次周期で再試行(送信済みテーブルに書かない)
- 文例: `DevHub: kakeibo の Web :30003 が down に転落` / `DevHub: orca のワークスペースをアイドル停止`

## 実装手順

1. `db.py`: `list_audit()`、`notify_sent` テーブル(v3)、`settings` の DEFAULT 2 キー
2. `main.py`: `GET /admin/audit` + `admin_audit.html`。`admin_save_settings` に 2 フィールド追加(`admin_settings.html`)
3. `main.py`: `_notify_pass(app)` を `_idle_loop` の pass 列に追加。webhook 送信ヘルパー `_notify(settings, text)`
4. `base.html` admin ナビにリンク
5. 検証: webhook URL に httpbin 風のローカルエコー(webhook.site ではなく検証用ローカルサーバー、`.tmp` スクリプト)を指し、idle を 1 分に下げて idle_stop 通知が 1 回だけ届くことを確認 → 設定を戻す

## 受け入れ条件

- [ ] `/admin/audit` が actor/action/detail フィルタとページネーションで監査を表示する
- [ ] 非 admin は `/admin/audit` にアクセスできない(403/404)
- [ ] webhook 設定時、idle_stop・start_blocked・probe up→down が 1 回だけ通知される(重複送信なし)
- [ ] webhook 未設定(空)では一切の送信がない
- [ ] webhook 失敗が `_idle_loop` を落とさない(例外は log して次周期)

## 規模・リスク

M。リスク: 通知の重複(送信済みテーブルで担保)・webhook URL に秘密が載る可能性(URL 自体を audit に書かない)。
