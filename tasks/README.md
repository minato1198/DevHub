# DevHub 機能実装計画

16 機能の implementation plan。1 機能 = 1 ファイル。各ファイルの「実装手順」を上から順に消化する。

- 01〜08: 実装済み(基盤・運用機能)
- 09〜16: 追加計画(Git/PR 認証、監視・バックアップ自動化、コードレビュー指摘の穴埋め、テスト)

## 実装順序(依存と価値の順)

| Phase | 計画 | 機能 | 規模 |
|---|---|---|---|
| A | [01-export-restore.md](01-export-restore.md) | プロジェクトのエクスポート/復元 | M |
| A | [02-probe-graph.md](02-probe-graph.md) | プローブ履歴のグラフ化 | S |
| B | [03-git-status.md](03-git-status.md) | Git 状態表示 + git bundle アーカイブ | M |
| B | [04-audit-ui-notifications.md](04-audit-ui-notifications.md) | 監査ログ UI + webhook 通知 | M |
| C | [05-smart-idle-schedule.md](05-smart-idle-schedule.md) | プロジェクト単位アイドル + 定時起動 | M |
| C | [06-project-env-secrets.md](06-project-env-secrets.md) | プロジェクト単位 env/シークレット | M |
| D | [07-resource-monitoring.md](07-resource-monitoring.md) | リソース監視 + ユーザー別上限 | M |
| D | [08-template-management-ui.md](08-template-management-ui.md) | テンプレート管理 UI | L |
| E | [09-git-pr-auth.md](09-git-pr-auth.md) | Git / PR 認証(PAT / SSH 配布、gh) | L |
| E | [10-backup-restore-automation.md](10-backup-restore-automation.md) | バックアップ・復元の自動化 | L |
| E | [11-monitoring-health.md](11-monitoring-health.md) | 監視・ヘルスチェック強化・メトリクス | M |
| F | [12-template-management-gaps.md](12-template-management-gaps.md) | テンプレート env 保持・完全検証・読込検証 | M |
| F | [13-account-security.md](13-account-security.md) | 自己パスワード変更・セッション失効 | M |
| F | [14-webhook-hardening.md](14-webhook-hardening.md) | Webhook 署名・リトライ・配信履歴 | M |
| F | [15-project-rename.md](15-project-rename.md) | プロジェクト名・スラッグ変更 | M |
| G | [16-automated-tests.md](16-automated-tests.md) | pytest 整備 + CI | M〜L |

依存関係:

```mermaid
graph LR
  P1[01 export/restore] --> P3[03 git bundle]
  P2[02 probe graph] --> P4[04 通知: up→down]
  P2 --> P5[05 smart idle]
  P7[07 監視] --> P8[08 テンプレ管理]
  P9[09 git 認証] --> P10[10 バックアップ: secrets-key]
  P10 --> P11[11 監視: backup 状態]
  P12[12 テンプレ検証] --> P11
  P9 --> P13[13 アカウント/セッション]
  P11 --> P14[14 Webhook 署名/配信]
  P13 --> P15[15 プロジェクト改名]
  P9 --> P16[16 テスト/CI]
  P10 --> P16
  P11 --> P16
  P12 --> P16
  P14 --> P16
  P15 --> P16
```

02・04・05・07・11 は `_idle_loop`(/新設の `_backup_loop`)に pass を追加する形になる(同一ファイル `main.py` 下部)。競合するので **同じ Phase 内でも 1 機能ずつコミット**する。実装順は 09 → 10 → 11 → 12 → 13 → 14 → 15 → 16 を推奨(16 は各機能のテストを随時追加し、最後に CI を整える)。11 は 10 の `backup_runs` と 12 の `template_errors` を参照するため、先に 10・12 を入れるか、計画 11 の記述どおりフォールバック(`getattr`)で実装する。

## 全機能共通の決まり

- **スキーマ**: `db.py` の `SCHEMA_VERSION` を上げる機能は、`init()` で既存 DB にも冪等に適用される増分マイグレーション(`ALTER TABLE ... ADD COLUMN` は列存在チェック、テーブルは `CREATE TABLE IF NOT EXISTS`)を書く。**ライブ DB に対して `DEVHUB_DATA_DIR=/tmp/...` の一時 DB でテストしてから**本番 portal に当てる。追加計画のバージョン台帳:
  - v5: 計画 09(`git_credentials`、`secrets-key` 暗号化)
  - v6: 計画 10(`backup_runs`、バックアップ設定)
  - v7: 計画 13(`users.session_version`、`update_password` で加算・全セッション失効)
  - v8: 計画 14(`notify_deliveries`)
  - 計画 11・12・15・16 はスキーマ変更なし(11 の監視設定は `settings` テーブルのみ)
- **認可**: 新規ルートは `require_user` / `require_admin` + 所有権は `owned_project()`(`main.py:560`)。状態を変える POST は必ず `check_csrf`。09 以降のユーザー単位データ(Git 認証情報、アカウント設定)は `user_id` 条件を必ず付ける。
- **コンテナ実行**: `container.exec_run([...], user="dev")` の引数配列。パスは `shlex.quote()`、ファイル内容は base64 blob 経由(`provision_project` の流儀、`docker_manager.py:437-473`)。
- **fingerprint**: env・ports・イメージ ID は `_config_fingerprint` に入る → 変更はコンテナ再作成を誘発する。再作成を避けたい表示専用データは fingerprint の外に置く(`docker_manager.py:118-121` の前例)。
- **UI**: `base.html` の stylesheet link はバージョン付き(`?v={{ static_v }}`)。`style.css` を変えたら `scripts/start-platform.ps1` で再ビルド(バージョンは自動で変わる)。
- **検証**: `python -m compileall -q platform/app` → portal 再ビルド → ヘッドレスブラウザまたは curl で実ルートを実践 → `scripts/smoke-test.sh`。`docker exec` での確認は `-u dev`(dubious ownership 回避)。
- **コミット**: 1 機能 1〜2 コミット。DB マイグレーションを含む機能は「マイグレーション + 機能」で分けてよい。

## 現状の台帳(変更の起点)

- `db.py` SCHEMA v2: `users`, `projects`(port_start/port_count/opencode_password/last_active/archived_at), `preview_probes`, `settings`, `audit`
- `main.py` ルート: `/workspace/*`, `/projects/*`, `/admin/users*`, `/admin/settings`, `/workspace/status`(JSON), バックグラウンド: `_idle_pass`, `_probe_pass`
- `docker_manager.py`: `start/stop/restart`, `_create_container`(mem_limit=cfg.WORKSPACE_MEMORY, nano_cpus, pids_limit), `_start_sidecars`, `provision_project`, `run_configure`, `probe_preview`, `_opencode_api`, `pair_cookie`, `open_session`
- `config.py`: `WORKSPACE_MEMORY=2560m`, `WORKSPACE_CPUS=1.5`, `WORKSPACE_PIDS=1024`, `IDLE_MINUTES=60`, `MAX_RUNNING_WORKSPACES=8`, `WORKSPACE_PORT_BASE=30000`, `WORKSPACE_SLOT_STRIDE=10`
- `templates/<id>/template.json`: `{id,name,description,image,ports[{name,container,offset}],sidecars[]}`
