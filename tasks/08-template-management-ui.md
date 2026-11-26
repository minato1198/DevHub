# 08. テンプレート管理 UI

## 目的

テンプレートは `templates/<id>/template.json` + イメージビルドが手作業。portal からテンプレートの**登録・編集・追加**できるようにし、スタック追加の敷居を下げる(イメージビルド自体は host 側コマンドのまま)。

## 現状

- `templates_repo.load_templates(cfg.TEMPLATES_DIR)` がファイルのみ読込。`host_ports` / `preview_span` は dict 入力
- `template.json`: `{id,name,description,image,ports[{name,container,offset}],sidecars[]}`(sidecar は `memory/cpus/pids` 対応済み `_start_sidecars`)
- イメージ ID は fingerprint に入る(`_config_fingerprint`)→ image タグ変更は次回 start で再作成
- `base/` 変更は全テンプレートイメージの再ビルドが必要(spec 13.6 の制約)

## 設計

### 保存(SCHEMA v3)

```sql
CREATE TABLE IF NOT EXISTS templates (
  id         TEXT PRIMARY KEY,          -- ^[a-z0-9][a-z0-9-]{1,30}$
  spec       TEXT NOT NULL,             -- template.json と同形の JSON
  updated_at TEXT NOT NULL
);
```

- `templates_repo.load_templates(dir)` → **DB 行がファイル同名 id を上書き**。ファイルはデフォルト シードとして残す(削除しない)
- 検証(db/repo 層): id 正規表現、`ports` は 1 以上、offset 0 ちょうど 1 個(OpenCode)、offset は 1..STRIDE-2 の重複なし、container 1..65535、`image` 正規表現(`^[a-z0-9./:_-]+$`)、`sidecars[].name` は DNS 名(ネットワーク alias に使われる)

### 管理 UI

- `GET /admin/templates`: 一覧(id / name / ports 表 / 使用プロジェクト数 / 更新日時)。「新規」は空フォーム、「編集」は行から
- `POST /admin/templates`(csrf): 新規/更新。`preview_span` 相当のポート必要数を表示し、**ユーザーブロック(STRIDE-1=9)に収まらない offset 構成は保存拒否**
- `POST /admin/templates/{id}/delete`(csrf): 使用中(projects.template_id 参照)なら拒否。ファイル由来 id の削除は不可(DB 上書き解除のみ)
- 編集後の注意を audit に: `save_template` / `delete_template`。fingerprint 変化で次回 start 再作成になる旨を UI に明記

### イメージ準備の導線(portal 化しない)

- 編集フォームの下部に手順表示: 「`docker build -t <image> templates/<id>` → `scripts/build-images.sh` に追記」。portal はビルドしない(WSL dockerd へのビルド要求は本期の範囲外)

## 実装手順

1. `db.py`: `templates` テーブル(v3)、`list_template_specs()` / `upsert_template_spec()` / `delete_template_spec()`
2. `templates_repo.py`: `load_templates` で DB 合成 + spec 検証(`validate_spec(spec) -> list[str]` エラーメッセージ列)
3. `main.py`: `/admin/templates` GET/POST/delete。`admin_templates.html`(新規・編集フォーム: name/description/image + ports 行の動的追加(JS 小規模)+ sidecars は JSON textarea、保存時サーバー検証)
4. `base.html` admin ナビに「テンプレート」
5. 検証: 既存 `fastapi` テンプレートを name だけ変えて保存 → ダッシュボードの select 表記が変わり fingerprint 変化で次回 start 再作成されること。不正 spec(offset 0 が 2 個)が拒否されること。使用中 id の削除拒否

## 受け入れ条件

- [ ] admin からテンプレートの追加・名前/説明/image/ports/sidecars の編集ができる
- [ ] 不正 spec(ports 0・offset 重複・offset 0 不在・不正 image 名)は保存時にエラー一覧で拒否される
- [ ] 使用中テンプレートの削除は拒否。未使用のみ削除可
- [ ] 編集は次回 start で再作成として反映され、その旨が UI に書かれている
- [ ] ファイル由来テンプレートは DB 編集で上書き可能で、ファイル自体は壊れない

## 規模・リスク

L。リスク: 悪意というより誤設定(offset 競合・存在しない image)が workspace 起動失敗を生む → 保存時検証と「使用プロジェクト数」表示で予防。ports 編集 UI の JS が最大の作業量。
