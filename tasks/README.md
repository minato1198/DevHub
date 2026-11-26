# DevHub 機能実装計画

8 機能の implementation plan。1 機能 = 1 ファイル。各ファイルの「実装手順」を上から順に消化する。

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

依存関係:

```mermaid
graph LR
  P1[01 export/restore] --> P3[03 git bundle]
  P2[02 probe graph] --> P4[04 通知: up→down]
  P2 --> P5[05 smart idle]
  P7[07 監視] --> P8[08 テンプレ管理]
```

02・04・05・07 は `_idle_loop` に pass を追加する形になる(同一ファイル `main.py` 下部)。競合するので **同じ Phase 内でも 1 機能ずつコミット**する。

## 全機能共通の決まり

- **スキーマ**: `db.py` の `SCHEMA_VERSION` を 2 → 3 に上げる機能は、`_migrate()` と同じ流儀で `PRAGMA user_version` 判定の増分マイグレーションを書く(`db.py:124-162` 参照)。v1→v2 のときと同様、**ライブ DB に対して `DEVHUB_DATA_DIR=/tmp/...` の一時 DB でテストしてから**本番 portal に当てる。**v3 への引き上げは最初に実装する機能(03)が 1 度だけ行い**、以降の機能(05・06・07・08)は v3 内で `ALTER TABLE ... ADD COLUMN`(列存在チェック付き)と `CREATE TABLE IF NOT EXISTS` の追加のみ行う。
- **認可**: 新規ルートは `require_user` / `require_admin` + 所有権は `owned_project()`(`main.py:560`)。状態を変える POST は必ず `check_csrf`。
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
