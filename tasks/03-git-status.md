# 03. Git 状態表示 + git bundle アーカイブ

## 目的

ダッシュボードのプロジェクト行に branch・最終コミット(ハッシュ + 日時)・未コミット変更の有無を表示する。さらに「アーカイブ」時に git bundle を portal 側に保存し、アーカイブが実体を持つようにする。

前提: 全プロジェクトは `base/configure.py:ensure_git()` で独自リポジトリ(branch `main`、コミット身元設定済み)。

## 現状

- `docker_manager.run_configure(ws)` が AGENTS.md 更新時に git を触る(`docker_manager.py:482`)
- `db.archive_project` は `archived_at` をセットするだけ(`db.py:525`)
- ダッシュボード行には git 情報なし

## 設計

### 状態の収集(表示専用 — fingerprint 外)

- `docker_manager.git_status(ws, project) -> dict | None`: 1 回の exec で
  `git -C <quoted dir> log -1 --format=%h\ %ct 2>/dev/null; git -C <dir> status --porcelain=v1 | head -1`
  → `{branch, hash, committed_at, dirty: bool}`。`.git` なければ None
- 収集タイミング: `_probe_pass` と同じ 60 秒サイクルでよいが高コストなので **ダッシュボード表示時に遅延実行**(GET / の `project_cards` 内、稼働中コンテナのみ)。停止中プロジェクトは DB キャッシュを表示:
- `projects` に列追加(SCHEMA v3): `git_branch TEXT, git_hash TEXT, git_committed_at TEXT, git_dirty INTEGER` — 収集時に `db.record_git_status(project_id, ...)` で保存

### 表示

- 行の「ディレクトリ」セルの下に 2 行目: `main @ 1a2b3c4 (2時間前)` + dirty ならバッジ「未コミット」。`.git` なしは「git なし」

### git bundle アーカイブ(01 のダウンロード基盤を使用)

- `db.archive_project` 成功後、コンテナ稼働なら `git -C <dir> bundle create /tmp/<slug>.bundle --all` を exec → portal が取り出して `DATA_DIR/bundles/<project_id>/<slug>-<ts>.bundle` に保存 → `projects.bundle_path TEXT`(v3 列)
- アーカイブ済み行に「bundle 取得」リンク(`GET /projects/{id}/bundle`、`owned_project`)
- 復元: 01 の import 流程に `.bundle` 対応を追加(`git clone <bundle> <dir>` は `ensure_git` の代わりに実行可)
- `delete_project_row` で bundle ファイルも削除

## 実装手順

1. `db.py`: SCHEMA v3 列 4 + `bundle_path`、`_migrate` に ALTER TABLE、`record_git_status()`、`list_projects` に列が出るよう SELECT 確認
2. `docker_manager.py`: `git_status(ws, project)`、`create_bundle(ws, project) -> bytes`
3. `main.py`: `project_cards` で稼働中のみ git_status 収集 → db 保存 → context へ。`GET /projects/{id}/bundle`。archive 処理で bundle 作成(失敗してもアーカイブ自体は成功させる — log warning)
4. `dashboard.html` + `style.css`: 行内表示とバッジ
5. 検証: 実プロジェクトで commit 前後の dirty 表示変化、bundle 取得 → 別マシンで `git clone` できること

## 受け入れ条件

- [ ] 稼働中プロジェクトの行に branch・最終コミット・dirty バッジが 60 秒以内に反映される
- [ ] 停止中プロジェクトは最終キャッシュを表示する(エラーにならない)
- [ ] アーカイブすると bundle が保存され、ダウンロードした bundle から `git clone` で全履歴が復元できる
- [ ] プロジェクト削除で bundle ファイルも消える
- [ ] git 収集の失敗(リポジトリ破損等)はダッシュボードを壊さない(None 表示)

## 規模・リスク

M。リスク: exec 往復の遅延が GET / を遅くする → 収集は 1 プロジェクト 1 exec に抑え、タイムアウト(15s)超はキャッシュ表示にフォールバック。
