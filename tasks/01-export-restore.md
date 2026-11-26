# 01. プロジェクトのエクスポート/復元(バックアップ)

## 目的

プロジェクトディレクトリ(`/home/dev/projects/<slug>`、default は `/home/dev/workspace`)を tar.gz でダウンロードでき、アップロードから新しいプロジェクトとして復元できるようにする。volume 消失・誤削除への保険。「アーカイブ」の実体にもなる(03 と接続)。

## 現状

- `docker_manager.provision_project` / `remove_project_directory` が exec_run 配列 + `shlex.quote` の雛形(`docker_manager.py:437-510`)
- `project_directory(project)` がパスを返す(`docker_manager.py:419`)
- 復元先プロジェクトは `db.create_project`(slug 検証・ポート確保済み)で作る

## 設計

### ダウンロード

- ルート: `GET /projects/{id}/export`(`owned_project` 必須。GET だが読み取りのみ)
- コンテナ稼働中のみ: `exec_run(["tar","czf","-","-C",dir,"."])` の stdout を StreamingResponse で流す。`Content-Disposition: attachment; filename="<slug>-<UTC日付>.tar.gz"`
- demux=True で stdout だけ取る(stderr の警告を混入させない)
- コンテナ停止中 → error.html「起動中のみエクスポートできます」

### アップロード(復元)

- ルート: `POST /projects` の拡張ではなく専用: `POST /projects/{id}/restore-upload`(csrf)。既存プロジェクトへの**上書き復元**は行わない。新規作成のみ:
  - `POST /projects/import`(csrf、multipart): `file`(tar.gz)+ `slug` + `name` + `template_id` → `db.create_project` → コンテナ稼働なら `provision_project` 相当でディレクトリ作成 → `tar xzf` で中身を解く
- tar 展開の安全: コンテナ内で `tar xzf` する前に `tar tzf` でリストを取り、**絶対パス・`..`・ symlink エントリを拒否**(展開は `dev` ユーザー権限、宛先は quote 済みプロジェクトディレクトリ)。展開失敗時は `remove_project_directory` でロールバック
- サイズ上限: 200 MiB(フォーム側 + サーバー側でストリーム長をチェック)

### 監査

`db.audit(user, "export_project", slug)` / `"import_project", slug`。

## 実装手順

1. `docker_manager.py`: `export_archive(ws, project) -> iterator[bytes]`(exec_run demux=True)、`import_archive(ws, project, fileobj)`(一時ファイルへ書き出し → list → validate → extract)。両方 `shlex.quote`
2. `main.py`: `GET /projects/{id}/export`、`POST /projects/import`(UploadFile)。StreamingResponse は `media_type="application/gzip"`
3. `dashboard.html`: 行アクションに「書き出し」(リンク)、「復元」(ファイル選択 + slug/name 入力 form)。ヘルプ drawer の補足に 1 行
4. `style.css`: form の小さいファイル入力スタイル(既存 `.pop` を流用可)
5. 検証: 実プロジェクトで書き出し → `tar tzf` で中身確認 → 別 slug で import → プレビュー URL で動くこと → 不正 tar(`../evil`)が拒否されること

## 受け入れ条件

- [ ] 稼働中プロジェクトの書き出しが tar.gz としてダウンロードでき、展開すると starter 由来でないファイルも含まれる
- [ ] 停止中コンテナの書き出しはエラーページ(500 ではない)
- [ ] 不正エントリ(`..`/絶対パス/symlink)を含む tar の import が拒否され、DB に残骸が残らない
- [ ] import 後のプロジェクトは通常のプロジェクトと同じポート・ディレクトリ規則で動く
- [ ] audit に export/import が記録される

## 規模・リスク

M。リスク: 大容量 tar のメモリ(ストリーム処理で回避)、FastAPI の multipart は `python-multipart` 依存(既に requirements にあるか確認 → なければ追加)。
