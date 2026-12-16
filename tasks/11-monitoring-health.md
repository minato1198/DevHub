# 11. 監視・ヘルスチェック強化

## 目的

ポータルとワークスペースの状態を外部監視と管理者が把握できるよう、`/healthz` を実用的なヘルスチェックへ拡張し、管理画面 `/admin/resources` にディスク・バックアップ・稼働状況のサマリを追加する。ディスク逼迫・バックアップ失敗/停滞を Webhook 通知イベントとして追加し、必要なら Prometheus 形式でメトリクスを出力できるようにする。既存のリソース監視(48h サンプル、24h ピーク、プローブ履歴)は維持する。

## 現状

- `GET /healthz`(`main.py`)は Docker `ping()` とテンプレート ID 一覧のみ返す認証不要エンドポイント
- `_stats_pass` が 60 秒ごとに `container_stats` へ CPU・メモリ・PID を保存し 48h 超を削除。`/admin/resources` は最新値・24h ピーク・CPU スパークライン・uptime を表示
- ホストのディスク使用量、バックアップ最終成功時刻、実際の稼働コンテナ数/上限、スキーマバージョン、テンプレート検証エラーは画面に出ていない
- 通知イベントは `NOTIFY_EVENTS = {"idle_stop", "start_blocked", "probe_down"}` のみ(`_notify_pass` は audit とプローブ flap を監視)
- ポータルの起動時刻・稼働時間は保持していない(`lifespan` で記録可能)
- 計画 10 の `backup_runs` が失敗時 audit `backup_failed` を残す設計になっている

## 設計

### 設定(`DEFAULT_SETTINGS` + `/admin/settings` の「監視・アラート」カード)

- `disk_warn_percent`: 既定 `"80"`(0〜99、0 で警告無効)
- `disk_critical_free_mb`: 既定 `"1024"`(0〜1048576、0 で空き容量クリティカル判定無効)。JSON の `disk.free_bytes` と比較する際は MiB × 1024²
- `backup_stale_hours`: 既定 `"36"`(1〜720)
- `admin_save_settings` で範囲検証し、不正値はエラー画面で拒否(既存の workspace 上限と同じ流儀)。`DEFAULT_SETTINGS` の既定値は env ではなく固定デフォルトでよい
- `Config` に `METRICS_TOKEN = os.environ.get("DEVHUB_METRICS_TOKEN", "").strip()` を追加(任意、空で `/metrics` 無効)

### ヘルススナップショット(`platform/app/health.py` 新規)

テスト可能な純粋関数 `build_health(manager, templates_map, template_errors, settings, started_at)` を切り出し、`main.py` のルートから呼ぶ。`/healthz` は後方互換(`ok`, `docker`, `templates` を維持)しつつ次を返す:

```json
{
  "ok": true,
  "docker": true,
  "db": true,
  "templates": ["fastapi", "nextjs", "react-vite-fastapi"],
  "templates_ok": true,
  "template_errors": [],
  "schema_version": 6,
  "disk": {"free_bytes": 123, "total_bytes": 456, "used_percent": 12.3, "warn": false},
  "backup": {"enabled": true, "last_ok_at": "2026-12-16T03:00:00+00:00", "age_hours": 3.2, "stale": false},
  "running_workspaces": 2,
  "max_running_workspaces": 8,
  "timestamp": "2026-12-16T06:12:00+00:00",
  "uptime_seconds": 12345
}
```

- `docker`: `manager.client.ping()` 成功。例外は `false`
- `db`: `SELECT 1` 成功かつ `PRAGMA user_version` 取得可。失敗時 `false`、`schema_version` は `null`
- `templates`: `templates_map` のキー一覧(ソート済み)。`templates_ok`: 1 件以上 **かつ** `template_errors` が空。`template_errors`: 計画 12 の `app.state.template_errors`(無ければ `[]`)。テンプレート読み込み失敗で 0 件のときは `ok=false`
- `disk`: `shutil.disk_usage(cfg.BACKUP_DIR が存在すればそれ、無ければ cfg.DATA_DIR)`。失敗時は `null` とし `ok=false`。`warn = disk_warn_percent > 0 and used_percent >= disk_warn_percent`
- クリティカル: `disk_critical_free_mb > 0 and free_bytes < disk_critical_free_mb * 1024 * 1024` なら `ok=false`
- `backup`: 計画 10 の `db.last_successful_backup()` から算出。`backup_enabled` が false のとき `enabled=false, stale=false, age_hours=null`。有効で成功履歴なしは `last_ok_at=null, age_hours=null, stale=true`。有効で履歴ありは `finished_at` からの経過時間が `backup_stale_hours` 超で `stale=true`。`stale` は `ok` を false にしない(警告扱い)
- `running_workspaces`: `manager.running_workspaces()` の件数(失敗時 `null`)。`max_running_workspaces`: 設定値(0 = 無制限)
- `ok` は `docker && db && templates_ok && disk != null && !disk_critical`
- HTTP ステータス: 基本は 200(`ok` フィールドで判定)。`?strict=1` のとき `ok=false` または `disk.warn` / `backup.stale` が真なら 503 を返す(監視側で警告も拾いたい場合用)
- `Cache-Control: no-store` を付与。秘密情報・ユーザー名・ファイルパスは含めない
- `build_health` は Docker/DB 例外を握って各 `false`/`null` を返し、例外で 500 にならない

### 監視パスとイベント通知(`_health_pass`)

- `_idle_loop` の pass 列に `_health_pass` を追加(60 秒周期、`_stats_pass` の後)
- 1 日 1 回だけ audit を記録するため `notify_sent` をアラーム重複防止キーとして流用(`alarm:<event>:<UTC日付>` を `db.was_notified` / `db.mark_notified` で判定。通知自体の既読管理 `audit:<id>` とは別キー):
  - ディスク使用率が `disk_warn_percent` 以上 → その UTC 日に未記録なら `db.audit("system", "disk_low", f"used {used_percent:.1f}% free {free_mb}MiB")`
  - バックアップ有効かつ最終成功なし or `backup_stale_hours` 超過 → その UTC 日に未記録なら `db.audit("system", "backup_stale", f"last_ok={last_ok_at or 'never'}")`
- `NOTIFY_EVENTS` を `{"idle_stop", "start_blocked", "probe_down", "disk_low", "backup_failed", "backup_stale"}` に拡張
- `_notify_pass` の audit 監視対象を `NOTIFY_EVENTS - {"probe_down"}` に変更(`recent_audit` の 90 秒ウィンドウで `disk_low` / `backup_failed` / `backup_stale` を拾う。`backup_failed` は計画 10 が記録)
- `_notify_audit_text` に各イベントの日本語文面を追加(例: 「DevHub: ディスク使用率が 85.0% に達しました(空き 1.2GiB)」「DevHub: バックアップに失敗しました: ...」「DevHub: バックアップが 36 時間以上成功していません」)
- `admin_settings.html` の通知イベントチェックボックスに 3 イベントを追加(計画 14 で HMAC 署名対応)
- 通知の送信失敗・リトライは計画 14 の配信テーブルで扱う。計画 11 時点では既存の `_notify_sent` 方式を維持してよい

### 管理画面 `/admin/resources` の拡張

- `admin_resources` ルートで `build_health` 相当のサマリを取得しテンプレートへ渡す:
  - ディスク使用量(使用/合計/空き、使用率、警告色)
  - バックアップ状態(有効/無効、最終成功時刻、経過時間、stale、`/admin/backups` へのリンク、保持数・間隔)
  - 稼働ワークスペース数 / 上限(上限 0 は「無制限」)、テンプレート数と検証エラー数、スキーマバージョン、ポータル稼働時間
- `admin_resources.html` の既存コンテナ表の上にサマリカードを追加(CSS は既存 `stat`/`card` 系を再利用)
- テンプレート検証エラーがある場合は ID とエラー概要を表示(計画 12 の `template_errors`)
- `/admin/users` の稼働数表示は既存のまま

### Prometheus メトリクス `GET /metrics`(任意・トークン保護)

- `cfg.METRICS_TOKEN` が空なら 404(存在自体を隠す)。設定時は `Authorization: Bearer <token>` を `hmac.compare_digest` で検証し、不一致は 401。公開 LAN 向けに README でトークン必須を案内
- Content-Type `text/plain; version=0.0.4; charset=utf-8`。ラベル値は `\` `"` 改行をエスケープ
- 出力メトリクス例:
  - `devhub_up 1`
  - `devhub_docker_ok 1|0`、`devhub_db_ok 1|0`、`devhub_schema_version 6`
  - `devhub_disk_used_percent`、`devhub_disk_free_bytes`、`devhub_disk_total_bytes`
  - `devhub_running_workspaces`、`devhub_max_running_workspaces`
  - `devhub_templates_total`、`devhub_template_errors`
  - `devhub_last_backup_timestamp_seconds`(最終成功の epoch 秒、無ければ 0)、`devhub_last_backup_ok 1|0`、`devhub_backup_age_seconds`
  - `devhub_uptime_seconds`
  - `devhub_container_cpu_percent{container="..."}`、`devhub_container_mem_used_bytes{container="..."}`、`devhub_container_mem_limit_bytes{container="..."}`、`devhub_container_pids{container="..."}`(`db.latest_container_stats()` から。Docker を直接叩かない)
- ルートは `def`(sync)で実装し、FastAPI のスレッドプールで実行。失敗時も 500 にせず取れる範囲を返す

## 実装手順

1. `config.py`: `METRICS_TOKEN`。`db.py`: `DEFAULT_SETTINGS` に監視設定 3 キー追加(スキーマ変更なし)
2. `health.py` 新規: `build_health()`、ディスク/バックアップ/DB/テンプレート/稼働数の算出。`parse_disk_settings` 等の検証ヘルパーも
3. `main.py`: `/healthz` を `build_health` ベースへ置換(`strict` クエリ)、`/metrics` 追加、`lifespan` で `app.state.started_at` 記録、`_health_pass` と `_idle_loop` 登録、`NOTIFY_EVENTS` / `_notify_pass` / `_notify_audit_text` 拡張
4. `admin_save_settings`: 監視設定の受け取りと範囲検証。`admin_settings.html` にカードと通知イベント追加
5. `main.py` `admin_resources` + `admin_resources.html`: サマリ表示
6. `README.md`: `/healthz` の例・`?strict=1`・通知イベント・`/metrics` のトークン設定を追記
7. テスト(計画 16): `test_health.py` で正常/DB 障害/ディスク警告/バックアップ stale/テンプレートエラーを Fake manager で検証。`/metrics` の認証と形式検証

## 受け入れ条件

- [ ] `/healthz` が既存フィールド(`ok`, `docker`, `templates`)を維持したまま db・disk・backup・running・schema_version 等を返し、例外で 500 にならない
- [ ] `?strict=1` で異常または警告時に 503 を返す
- [ ] ディスク警告閾値・クリティカル空き容量・バックアップ stale 時間が管理画面の設定で変更でき、範囲外は拒否される
- [ ] ディスク逼迫・バックアップ停滞が 1 日 1 回 audit に記録され、選択した Webhook イベントに応じて通知される
- [ ] `/admin/resources` にディスク、バックアップ最終成功、稼働数/上限、テンプレート検証エラー、スキーマ、稼働時間が表示される
- [ ] `DEVHUB_METRICS_TOKEN` 設定時のみ `/metrics` がベアラ認証付きで Prometheus 形式を返し、未設定時は 404
- [ ] `_health_pass` の失敗が `_idle_loop` を落とさない

## 規模・リスク

M。リスク: (1) `shutil.disk_usage` はポータルコンテナから見た `/data` のファイルシステムのみで、個々のユーザー volume や Docker イメージ領域までは測れない → 必要なら将来 `client.df()` をキャッシュ付きで追加。README に計測範囲を明記。(2) `running_workspaces()` は毎回 Docker API を呼ぶ → 既存 60 秒パスと同程度で許容。`/healthz` 高頻度スクレイプ時はキャッシュを検討。(3) `/metrics` のトークン未設定で 404 にする仕様を README に明記。(4) 計画 10 のテーブルが未実装の段階では `build_health` のバックアップ部分を `enabled=false` として安全にフォールバックする(実装順は 10 → 11 を推奨)。
