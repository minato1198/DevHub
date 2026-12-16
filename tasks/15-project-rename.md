# 15. プロジェクトの名前・スラッグ変更

## 目的

作成後にプロジェクトの表示名とスラッグ(追加プロジェクトのディレクトリ名 `/home/dev/projects/<slug>`)を変更できるようにする。現状は作成・アーカイブ・復元・削除・エクスポート・環境変数編集のみで、名前やスラッグを直す手段がない。

## 現状

- `projects` テーブルは `name` と `slug` を持ち、`UNIQUE(user_id, slug)` 制約がある
- `POST /projects` で `name`(空なら slug)と `slug`(DB の `SLUG_RE = ^[a-z0-9](?:[a-z0-9-]{0,30}[a-z0-9])?$`、`default` 禁止)を設定。`db.valid_slug()` あり
- default プロジェクトのスラッグは `default` 固定で、ディレクトリは `/home/dev/workspace`。追加プロジェクトは `/home/dev/projects/<slug>`
- `docker_manager.project_directory(project)` が slug から実行パスを計算。`provision_project()` は `.devhub.json` に `slug` / `name` を書き込み、`run_configure()` が `AGENTS.md` を再生成
- ダッシュボード(`dashboard.html`)はカードに `project.name` と `project.slug` を表示するが編集 UI はない
- `projects` を参照する周辺機能: ポート(`port_start`/`base_port`)、プロジェクト env、git status キャッシュ、プローブ、`bundle_path`、アーカイブ、自動起動、idle 設定。いずれも主キーは `projects.id` なので slug 変更の影響を受けない
- default プロジェクトはコンテナ所有行でもある(`container_name` 等は default にのみ存在)

## 設計

### 変更ルール

- 表示名 `name`: 全プロジェクト(default 含む)でいつでも変更可。strip 後 1〜80 文字、制御文字禁止。空ならエラー
- スラッグ `slug`:
  - default プロジェクトは変更不可(入力があっても無視せずエラー。UI では編集不可)
  - 追加プロジェクトのみ変更可。`db.valid_slug` に一致、`default` 不可、現在の slug と同一なら名前のみ変更
  - 同一ユーザーの他プロジェクトと重複不可(DB の UNIQUE 制約 + 事前チェック)
  - **コンテナが running のときのみ変更可**(ディレクトリ移動に exec が必要なため。停止中はエラーで「起動中に変更してください」と案内。名前のみの変更は停止中でも可)
  - アーカイブ済みプロジェクトのスラッグ変更は不可(先に復元させる)。名前変更は可
  - スラッグ変更後はディレクトリ移動、`.devhub.json` と `AGENTS.md` の再生成を行う
- ポート番号・プロジェクト ID・ポート割当・テンプレート・env・git リポジトリの中身は変更しない

### DB 関数(`db.py`)

- `rename_project(project_id: int, name: str, slug: str) -> sqlite3.Row`:
  - `projects` 行を取得(無ければ ValueError)
  - `name` と `slug` の基本検証(呼び出し側でも実施)、`slug` が `default` でなく `valid_slug` であること
  - `UPDATE projects SET name = ?, slug = ? WHERE id = ?`。`sqlite3.IntegrityError` はそのまま送出(ルートで重複エラー表示)
  - 更新後の行を返す
- `slug_in_use(user_id: int, slug: str, exclude_project_id: int | None = None) -> bool`: 事前チェック用(移動前に重複を弾く)
- スキーマ変更なし

### ディレクトリ移動(`docker_manager.py`)

`move_project_directory(ws, project, new_slug) -> None` を追加:

- 前提: `ws` はユーザーの default プロジェクト、コンテナは running、対象は `slug != "default"`、`new_slug` は検証済み
- `old_dir = /home/dev/projects/<old_slug>`、`new_dir = /home/dev/projects/<new_slug>`(検証済み slug + 固定接頭辞を `shlex.quote`)
- `container.exec_run(["bash", "-lc", script], user="dev", demux=False)` で 1 回:
  ```bash
  set -u
  if [ -e <new_dir> ]; then exit 17; fi
  if [ -d <old_dir> ]; then mv -- <old_dir> <new_dir> || exit 18; fi
  exit 0
  ```
  - 対象ディレクトリが存在しない(未プロビジョニング等)場合は移動をスキップして成功扱い(DB 更新後の provision で新ディレクトリが作られる)
  - exit 17 は「移動先が既に存在」、18 は mv 失敗、その他は exec 失敗として `WorkspaceError` を送出(メッセージにパスを含めてよいが秘密はない)
- 失敗時は DB を更新しない

### ルート(`main.py`)

`POST /projects/{project_id}/rename`(csrf、`require_user`、`owned_project`):

- 入力: `name`、`slug`(任意。空なら現行維持)
- 検証:
  - `name = name.strip()`、1〜80 文字、制御文字なし
  - `slug = slug.strip().lower()`、空なら現行 slug
  - default で slug が現行と異なる場合はエラー(「default のスラッグは変更できません」)
  - 追加プロジェクトで slug が変わる場合: `valid_slug`、`db.slug_in_use` で重複確認、アーカイブ済みなら拒否、コンテナ running 確認(`db.get_default_project(user_id)` と `manager.status(ws) == "running"`)
- 実行順序:
  1. 追加プロジェクトの slug 変更なら `manager.move_project_directory(ws, project, new_slug)`(失敗時はここでエラー画面、DB 未変更)
  2. `db.rename_project(project_id, name, new_slug)`。万一 DB 更新が失敗したら移動を元に戻す補償処理(`move_project_directory` の逆方向呼び出し。補償失敗はログに残す)
  3. コンテナ running なら `provision_projects(request, workspace)` 相当で対象プロジェクトの `.devhub.json` を新しい `slug`/`name` で書き直し、`run_configure` で全プロジェクトの `AGENTS.md` を更新(既存関数 `provision_projects(request, workspace)` を利用)
  4. `db.audit(user["username"], "rename_project", f"{project['id']} {old_slug}->{new_slug} name={name}")`
  5. 303 `/` へ「プロジェクトを更新しました。スラッグを変更した場合、既存の OpenCode セッションは新しいパスで開き直してください」とメッセージ
- エラーは `error.html`(back="/") で理由を表示。他人のプロジェクトは `owned_project` が 404

### UI(`dashboard.html`)

- 各プロジェクト行(アクティブ)に `<details class="pop">` の「編集」ポップオーバーを追加(既存の管理画面の pop パターンを再利用):
  - `name` 入力(必須、maxlength=80、現在値)
  - 追加プロジェクトかつ非アーカイブのときのみ `slug` 入力(現在値、`pattern="[a-z0-9][a-z0-9-]{1,30}[a-z0-9]"`、ヒント「変更するとディレクトリも移動。コンテナ起動中のみ。既存の OpenCode セッションは開き直しが必要」)。default では slug 欄を出さず固定表示
  - csrf hidden、action `/projects/{{ card.project.id }}/rename`、`onsubmit` で slug が変わっている場合のみ confirm(「ディレクトリも移動します。よろしいですか?」)
- アーカイブ済み行でも名前変更フォームは出す(slug 欄なし)。アーカイブ操作とフォームが混在しないようポップオーバー内にまとめる
- CSS は既存 `details.pop` / `pop-body` / `small-input` を再利用し、新規スタイルは最小限

### 注意点・README

- スラッグ変更で既存の OpenCode セッションの作業ディレクトリ参照が古くなるため、新しいセッションを開くよう UI と README に案内
- 実行中の開発サーバーは同じポートで動き続けることが多いが、HMR 等が不調な場合はユーザーが再起動する
- 既存の archive bundle のファイル名はアーカイブ時の slug のまま(機能上問題なし)
- エクスポート tar.gz のファイル名はダウンロード時の slug を使う(既存実装のままで新しい slug が反映される)

## 実装手順

1. `db.py`: `slug_in_use()`、`rename_project()`
2. `docker_manager.py`: `move_project_directory()`(exit code の判別、`WorkspaceError`)
3. `main.py`: `POST /projects/{project_id}/rename`(検証・移動・DB 更新・補償・provision/configure・audit)
4. `dashboard.html`: 編集ポップオーバー(名前・スラッグ、アーカイブ行の扱い)
5. `README.md`: プロジェクト名/スラッグ変更の説明と注意点
6. テスト(計画 16): 名前変更(停止中でも可)、重複スラッグ拒否、default スラッグ拒否、停止中のスラッグ変更拒否、移動成功時の DB 更新と `.devhub.json` 再生成(Fake manager / 実コンテナのスモーク)

## 受け入れ条件

- [ ] ダッシュボードから全プロジェクトの表示名を変更でき、1〜80 文字・制御文字の検証が効く
- [ ] 追加プロジェクトのスラッグをコンテナ起動中に変更でき、`/home/dev/projects/<旧slug>` が新 slug へ移動し、DB・`.devhub.json`・`AGENTS.md` が更新される
- [ ] default プロジェクトのスラッグ変更、停止中・アーカイブ済みプロジェクトのスラッグ変更、重複スラッグは理由付きで拒否される
- [ ] 移動先ディレクトリが既に存在する場合は DB を変更せずエラーになる
- [ ] DB 更新失敗時に移動を巻き戻す補償処理が動く
- [ ] スラッグ変更後もプロジェクトのポート、プロジェクト ID、env、git リポジトリ、プローブ履歴が維持される
- [ ] 他人のプロジェクト ID に対する変更は 404、CSRF なしは 400 になる
- [ ] audit に `rename_project` が記録される

## 規模・リスク

M。リスク: (1) 実行中の OpenCode セッションや dev サーバーが旧パスを参照する — 新規セッションを開くよう案内し、HMR 不調時は再起動を推奨。(2) 移動と DB 更新の間で失敗すると不整合 — 移動先存在チェックを先に行い、DB 失敗時は逆移動で補償。(3) 同時リクエストでスラッグ重複 — DB の UNIQUE 制約で最終防衛し、IntegrityError をエラー表示。(4) シェルコマンドのインジェクション — slug を `valid_slug` で検証したうえで `shlex.quote` を使う。
