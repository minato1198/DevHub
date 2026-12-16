# 10. バックアップ・復元の自動化(portal DB + 全 workspace volume)

## 目的

ポータル DB(`/data/portal.db`・秘密鍵・bundle)と各ユーザーの永続 volume(`devhub-home-*` とサイドカー volume)を定期自動バックアップし、管理画面から状態確認・ファイルダウンロード・削除・復元を行えるようにする。volume 消失・DB 破損・誤削除からの復旧を可能にし、失敗を検知・通知できるようにする。

## 現状

- README に「portal DB のバックアップは volume を保存」「home volume は手動 `docker run alpine tar`」とあるのみで自動化なし
- compose は `devhub_devhub-portal-data:/data` を portal にマウント。ユーザー volume は `devhub-home-<user>`、サイドカーは `devhub-home-<user>-<sidecar>-<mount>` で、`docker_manager._ensure_volume()` が `devhub.managed=true` / `devhub.workspace=<container>` ラベルを付与
- portal DB は WAL モード。単純コピーは不整合になるため `sqlite3.Connection.backup()` が必要
- portal コンテナ内 `/data` は名前付き volume なので、ユーザー volume へアクセスするには helper コンテナへ **portal のデータ volume と対象 volume を同時にマウント**する必要がある
- 既存のバックグラウンドは 60 秒周期の `_idle_loop`。バックアップは重いので別ループにする
- 管理画面は `/admin/users`・`/admin/settings`・`/admin/audit`・`/admin/resources`・`/admin/templates`

## 設計

### 保存場所と構成

- `cfg.BACKUP_DIR = Path(os.environ.get("DEVHUB_BACKUP_DIR", str(DATA_DIR / "backups")))`(既定 `/data/backups`)。起動時に mkdir(失敗時はバックアップ機能のみ無効化しログ)
- 1 回のバックアップ = 1 ディレクトリ。作業中は `backups/<stamp>.partial/` に書き、全検証成功後に `backups/<stamp>/` へ `os.replace` で確定:
  - `manifest.json`
  - `portal.db` — SQLite backup API で取得したスナップショット(mode 600)
  - `secrets-key` — `/data/secrets-key` が存在すれば mode 600 でコピー(計画 09 の Git 認証復号に必須)
  - `session-secret` — 存在すれば mode 600 でコピー(復元時は上書きしない。計画 13 参照)
  - `bundles.tar.gz` — `/data/bundles` が存在すれば tar.gz 化
  - `volumes/<volume_name>.tar.gz` — `devhub.managed=true` ラベル付き volume ごと(portal データ volume 自身は除外)
- `stamp` は UTC `%Y%m%dT%H%M%SZ`(例 `20261216T030000Z`)。検証 regex `^\d{8}T\d{6}Z$`
- manifest:
  ```json
  {
    "format": 1,
    "created_at": "ISO8601 UTC",
    "stamp": "20261216T030000Z",
    "schema_version": 6,
    "items": [
      {"path": "portal.db", "size": 12345, "sha256": "..."},
      {"path": "volumes/devhub-home-alice.tar.gz", "size": 123, "sha256": "..."}
    ],
    "volumes": [
      {"name": "devhub-home-alice.tar.gz", "volume": "devhub-home-alice",
       "labels": {"devhub.managed": "true", "devhub.workspace": "devhub-ws-alice",
                  "devhub.username": "alice", "devhub.template": "react-vite-fastapi"}}
    ]
  }
  ```
- ディレクトリは 700、ファイルは 600。`sha256` は書き込み確定後に計算。1 つでも失敗したら `.partial` を削除し、バックアップは失敗扱い
- 空き容量: 開始前に `shutil.disk_usage(cfg.BACKUP_DIR)` で空きを確認し、`BACKUP_MIN_FREE_BYTES`(既定 512MiB)未満なら失敗理由を記録して中断

### DB(SCHEMA v6)と設定

```sql
CREATE TABLE IF NOT EXISTS backup_runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    stamp       TEXT    NOT NULL UNIQUE,
    started_at  TEXT    NOT NULL,
    finished_at TEXT,
    status      TEXT    NOT NULL,          -- running | ok | failed
    trigger     TEXT    NOT NULL,          -- scheduled | manual
    size_bytes  INTEGER,
    error       TEXT    NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS backup_runs_status_finished
    ON backup_runs(status, finished_at);
```

- `db` 関数: `start_backup_run(stamp, trigger)` / `finish_backup_run(stamp, ok, size_bytes=None, error="")` / `list_backup_runs(limit=50)` / `latest_backup_run()` / `last_successful_backup()`(status=ok の最新 row) / `delete_backup_run(stamp)`
- 起動時に `running` のまま残った行は `failed`(error="interrupted")へ更新
- `DEFAULT_SETTINGS` へ追加(admin/settings または /admin/backups のフォームで編集):
  - `backup_enabled` 既定 `"true"`
  - `backup_interval_hours` 既定 `"24"`(1〜168)
  - `backup_keep` 既定 `"7"`(1〜60)
- 失敗時の自動再試行は 60 分後(定数 `BACKUP_RETRY_SECONDS = 3600`)。手動実行はいつでも可

### バックアップ実行(`platform/app/backups.py` 新規 + `docker_manager.py`)

- 純粋関数として切り出し、単体テスト可能にする:
  - `validate_stamp(stamp)`、`write_manifest(dir, ...)`、`verify_manifest(dir)`(全 item の size/sha256 と、パスが backup ディレクトリ内に収まることを確認)
  - `snapshot_sqlite(src_db, dest_path)`: `sqlite3.connect(src)` → `sqlite3.connect(dest)` で `source.backup(dest)`、`PRAGMA integrity_check` が `ok` であることを確認
  - `select_prunable(runs, keep)`(ok のみを新しい順に keep 件残し、残りを返す)
- portal データ mount の解決: helper 作成前に portal 自身のコンテナを inspect(`socket.gethostname()` で `client.containers.get()`、失敗時は env `DEVHUB_PORTAL_CONTAINER` の順で解決)し、`Mounts` から `Destination == str(cfg.DATA_DIR)` の mount を取得。named volume なら volume 名、bind ならホストパスを helper の `/portal-data` にマウントする
- helper コンテナ:
  - image は `cfg.BACKUP_HELPER_IMAGE`(既定 `devhub/base:latest`。ローカルに無ければ失敗確定。tar/gzip/bash 同梱)
  - 名前 `devhub-backup-<stamp>`、ラベルは `devhub.backup=true` のみ(**`devhub.managed=true` を付けない** — `running_workspaces()` の稼働数に数えられるため)
  - マウント: portal データ mount → `/portal-data`(rw)、対象ユーザー volume 各々 → `/volumes/<index>`(ro)。volume は `client.volumes.list(filters={"label": "devhub.managed=true"})` から取得し、portal データ volume 名を除外
  - コマンド: `bash -lc 'set -e; mkdir -p /portal-data/backups/<stamp>.partial/volumes; for ...; do tar czf /portal-data/backups/<stamp>.partial/volumes/<name>.tar.gz -C /volumes/<i> .; done'`。volume 名は `^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$` を検証しシェルには `shlex.quote`
  - 終了コードを確認後、必ず `remove(force=True)`。タイムアウト(例 30 分)は `container.wait(timeout=...)` 後に kill/remove
- portal 自身が行う処理: `portal.db` スナップショット、`secrets-key`/`session-secret` コピー、`bundles` の tar.gz 化、volume archive と全 item の size/sha256 計算、manifest 書き込み、`.partial` → 確定ディレクトリへ rename、`backup_runs` 更新、audit 記録(`backup_complete` / `backup_failed`。error は先頭 500 文字、秘密は含めない)
- 成功後に保持件数超過分を削除(`shutil.rmtree` + `delete_backup_run`、audit `prune_backup`)。失敗時は `.partial` と古い `.partial` を掃除
- 実行制御: `app.state.backup_lock = threading.Lock()` を非ブロッキング acquire。取得できなければ実行中としてスキップ
  - 新規 `_backup_loop(app)` を lifespan で `asyncio.create_task`、finally で cancel。60 秒ごとに設定確認し、`backup_enabled` かつ「最終試行(ok/failed)から interval 経過、初回は即時、失敗後は 60 分後」なら `await asyncio.to_thread(_run_backup_safe, app, "scheduled")`
  - `_run_backup_safe` は例外を捕捉し `backup_failed` を記録。`_idle_loop` の各 pass を遅らせない

### 復元

すべて admin 専用・CSRF 必須・確認入力あり。復元前に manifest の sha256 とパスを検証し、一致しなければ拒否。

#### ユーザー volume の復元 `POST /admin/backups/{stamp}/restore/volume`

- 入力: `volume`(対象 volume 名)、`confirm` チェックボックス。`stamp`/`volume` は regex・manifest に存在することを確認
- 対象ユーザーのコンテナが **running なら拒否**(「先に該当ユーザーのワークスペースを停止してください」)。停止中または未作成なら可
- 対象 volume が存在しない場合は manifest の `labels` で `client.volumes.create(name, labels=...)` してから復元(削除後の復旧を可能に)
- helper コンテナ(バックアップと同じ image、ラベル `devhub.backup=true`):
  - portal データ mount → `/portal-data`(ro)、対象 volume → `/restore-target`(rw)
  - `bash -lc 'set -e; find /restore-target -mindepth 1 -maxdepth 1 -exec rm -rf -- {} +; tar xzf /portal-data/backups/<stamp>/volumes/<volume>.tar.gz -C /restore-target'`
  - 成功後に削除。失敗時は error 表示 + audit `restore_volume_failed`
- 成功で audit `restore_volume` detail `stamp=<stamp> volume=<name>`。復元後はユーザーの次回起動で通常の provision/configure が走る(ファイル所有者は tar の uid/gid を維持)
- 既存 volume に入っているバックアップ以後の変更は失われるため、UI に警告と対象ユーザー名・稼働状態を表示

#### ポータル DB の復元 `POST /admin/backups/{stamp}/restore/portal-db`

- 入力: `confirm_stamp` に stamp と完全一致する文字列、csrf。一致しなければエラー
- 前提検証:
  1. バックアップの `portal.db` を一時ファイルへコピーし `PRAGMA integrity_check` と `user_version <= db.SCHEMA_VERSION` を確認。壊れていれば拒否
  2. バックアップに `secrets-key` があるか確認。無く、かつバックアップ DB の `git_credentials` が 0 件でない場合は拒否(復号不能になるため)。0 件なら現行キーを維持
- 手順:
  1. 現行状態を安全退避するため、通常バックアップを `trigger="manual"`・stamp 接頭辞 `prerestore` ではなく通常 stamp で 1 件自動作成(失敗したら復元を中止)
  2. 現行 DB を SQLite backup API で退避(上記自動作成に含まれる)。`secrets-key` をバックアップのものへ一時ファイル + `os.replace` で置換(mode 600、存在する場合のみ)。trade-off として復元後は既存の Git 認証情報がバックアップ時点の鍵で復号される
  3. バックアップ DB をソースに、`sqlite3.Connection.backup()` で **稼働中 DB(`cfg.DB_PATH`)へ書き戻す**。portal は接続を都度開く設計なので常駐接続はないが、`PRAGMA busy_timeout=30000` を設定。書き戻し後に `db.init()` を再実行し、必要ならスキーマ移行を適用
  4. `session-secret` は上書きしない(管理者の現在のログインを維持し、復元 DB に存在しないユーザーのセッションは `current_user()` が None を返して自然に無効化される)
  5. `templates_repo.load_templates(cfg.TEMPLATES_DIR)` を再読込し、`app.state.templates_map` と `template_errors` を更新。`request.app.state.template_errors` 等のキャッシュがあれば更新
  6. 復元後 DB に audit `restore_portal_db` を記録し、管理画面へ 303。失敗時はエラー表示し audit `restore_portal_db_failed`(元 DB が壊れていない限り)
- 注意点を README に明記: 実行中リクエストと競合し得るため管理者操作はメンテナンス時間帯に行う。バックアップは `.env` や compose ファイルを含まない

#### ダウンロード

- `GET /admin/backups/{stamp}/file/{path:path}`(`require_admin`): manifest の `items[].path` に完全一致するパスのみ `FileResponse` で返す(`..`・絶対パス・未登録パスは 404)。`portal.db`、`volumes/*.tar.gz` 等を個別に取得でき、外部保管(別ディスク/NAS)へコピーできる
- ディレクトリ一覧は `backups.py` で manifest を読み、欠損ファイルは UI 上で `missing` 表示

### 管理 UI

- 新規 `GET /admin/backups`(`require_admin`) + `admin_backups.html`:
  - サマリ: 有効/無効、間隔、保持数、最終成功時刻、最終バックアップサイズ、実行中フラグ
  - 「今すぐバックアップ」ボタン(`POST /admin/backups`、csrf): `asyncio.create_task(asyncio.to_thread(_run_backup_safe, app, "manual"))` を起動して即 303(ロック中の場合は「実行中」メッセージ)。実行結果は一覧の status で確認
  - バックアップ一覧(新しい順): stamp / status / trigger / 開始・終了 / サイズ / error / ファイルリンク / 削除ボタン / ボリューム復元フォーム(`volumes` 選択 + confirm)/ ポータル DB 復元フォーム(`confirm_stamp` 入力 + csrf)
  - ダウンロードリンクは manifest items ごと
- `POST /admin/backups/{stamp}/delete`(csrf): `stamp` 検証 → ディレクトリ削除 → `delete_backup_run` → audit `delete_backup`。存在しない場合は 303 メッセージ
- `DEFAULT_SETTINGS` のバックアップ設定フォームを `/admin/backups` に置き `POST /admin/backups/settings`(csrf)で範囲検証して保存(audit `save_backup_settings`)。または既存 `/admin/settings` のカードに置いてもよいが、バックアップ画面に集約する
- `base.html` の admin ナビに「バックアップ」を追加
- 計画 11 の `/healthz`・`/admin/resources` は `db.last_successful_backup()` を参照し、計画 11 の通知イベント `backup_failed` / `backup_stale` が audit `backup_failed` を拾えるよう、失敗時は必ず audit を残す

### オフライン復元手順(README 追記)

portal 自体が起動しない場合の手動復元コマンドを README に記載: portal 停止 → `devhub/base:latest` で `devhub_devhub-portal-data` を mount し `portal.db` / `secrets-key` を戻す → 各 volume を同様に空にして tar 展開 → portal 起動。バックアップディレクトリをホストの別場所へコピーする運用も案内する。

## 実装手順

1. `config.py`: `BACKUP_DIR`、`BACKUP_HELPER_IMAGE`、`BACKUP_MIN_FREE_BYTES`
2. `db.py`: `SCHEMA_VERSION = 6`、`backup_runs` テーブルと関数群、`DEFAULT_SETTINGS` 追加、起動時 interrupted 更新
3. `backups.py` 新規: manifest/検証/スナップショット/prune の純粋関数、helper 起動、`run_backup(app, trigger)`、復元関数 2 種
4. `docker_manager.py`: portal データ mount 解決、helper 共通実行ヘルパー(必要なら `backups.py` 側に Docker client を渡す形)
5. `main.py`: lifespan で `_backup_loop` 起動・停止、管理ルート群、`admin_backups.html`、`base.html` ナビ
6. `README.md`: 自動バックアップ、保存先、ダウンロード、復元、オフライン手順、`.env` は対象外を追記
7. テスト(計画 16): manifest 検証・SQLite スナップショット・prune・パストラバーサル拒否

## 受け入れ条件

- [ ] 管理者が有効化した状態で 24 時間ごと(初回は起動後 1 分以内)に portal.db・secrets-key・全 managed volume のバックアップが作られ、`backup_runs` に記録される
- [ ] バックアップは `.partial` 中に失敗すると確定せず、既存の成功バックアップを壊さない
- [ ] manifest の sha256 改ざん・欠損を復元/ダウンロード前に検出する
- [ ] 管理画面から手動実行・状態確認・個別ファイルダウンロード・保持数超過分の自動削除ができる
- [ ] ユーザー volume の復元が稼働中コンテナを拒否し、停止中なら空にして展開・欠損 volume はラベル付きで再作成する
- [ ] ポータル DB の復元が確認文字列必須・事前自動バックアップ付きで動作し、復元後にテンプレートとスキーマが整合する
- [ ] バックアップ失敗が audit に残り、`_idle_loop` や他パスを停止させない
- [ ] 保持数(`backup_keep`)を超えた古い成功バックアップが削除される

## 規模・リスク

L。リスク: (1) helper コンテナの mount 解決ミスで別 volume を破壊し得る → 復元対象は manifest に載る volume 名のみ、ポータル mount 解決失敗時はバックアップを中止する。(2) ポータル DB のライブ復元は他リクエストと競合する → 管理者操作・確認入力・事前退避バックアップで限定し、README でメンテナンス時間帯を推奨。(3) バックアップが同一ホスト volume 上にありディスク障害で同時に失われる → ダウンロード機能と外部コピー手順で緩和。(4) 秘密鍵と DB を同じ場所に置くためバックアップディレクトリの権限を 700 にし、admin のみダウンロード可とする。
