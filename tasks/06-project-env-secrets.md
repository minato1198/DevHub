# 06. プロジェクト単位 env / シークレット

## 目的

`LLM_*` はグローバル設定のみ。プロジェクトが外部 API キー(例: 天気 API、DB 接続文字列)を持つとき、portal で管理してコンテナに注入できるようにする。

## 現状

- `docker_manager._workspace_env(ws, template, settings, public_host)`: settings の `LLM_*` を merge(`docker_manager.py:120-135` 付近)
- env は `_config_fingerprint(ws, template, env)` に含まれる → **env 変更はコンテナ再作成を誘発する**(意図した挙動として受け入れる)
- `settings.llm_api_key` は portal.db に平文保存(前例)。プロジェクト env も同じ信頼レベルで平文保存する(暗号化ライブラリ追加は本期では行わない)

## 設計

### DB(SCHEMA v3)

```sql
CREATE TABLE IF NOT EXISTS project_env (
  project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  key        TEXT NOT NULL,
  value      TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (project_id, key)
);
```

- key 検証: `^[A-Z][A-Z0-9_]{0,63}$`(シェル安全な大文字識別子)。value は 4096 字まで、改行禁止(`\n\r\0` を拒否)
- 予約語禁止: `PATH`, `HOME`, `USER`, `DEVHUB_*`, `LLM_*`(portal 自身の注入変数と衝突させない)

### 注入

- `_workspace_env` に `db.project_env_map(user_default_project)` を merge — **コンテナは 1 ユーザー 1 つなので、そのユーザーの全プロジェクトの env がコンテナ環境に入る**。プロジェクト間の分離は AGENTS.md/`.devhub.json` で案内(プロジェクト固有の key 名を規約にする)
- 変更後: fingerprint が変わる → 稼働中なら次回 start/restart で再作成。「今すぐ反映」ボタンは `POST /projects/{id}/env` 成功後に `restart_running` と同じ流儀で任意で再作成(任意チェックボックス、デフォルト OFF — 開発中コンテナを勝手に落とさない)

### UI

- ダッシュボード行アクション「環境変数」→ `GET /projects/{id}/env`(owned)で編集ページ(key/value 行 + 追加フォーム + 削除ボタン)。value は表示時に `••••`(最後 4 文字のみ)でマスク、編集時に再入力方式(マスク値を送信しない)
- `.devhub.json` payload に key 名だけ載せる(value は載せない)→ OpenCode/AGENTS.md が「この key 名で env が入る」ことを知れる

## 実装手順

1. `db.py`: `project_env` テーブル(v3)、`set_project_env(project_id, key, value)`、`delete_project_env(project_id, key)`、`project_env_map(user_id)`、`list_project_env(project_id)`。key/value 検証は db 層で ValueError
2. `docker_manager.py`: `_workspace_env` で `project_env_map` を merge(merge 順: LLM_* → project env → portal 固定変数の順で上書き、固定変数は常に最後)
3. `main.py`: `GET/POST /projects/{id}/env`、`POST /projects/{id}/env/delete`(csrf + owned)。変更 audit(`set_project_env` は key 名のみ detail に記録 — value は絶対に audit に書かない)
4. `docker_manager.provision_project` の payload に `"env_keys": [...]` 追加 → `base/configure.py` の AGENTS.md テンプレートに 1 行(「環境変数 <keys> が注入されている」)
5. 検証: 実プロジェクトに `TEST_API_KEY=abc` を設定 → restart 後コンテナ内 `env | grep TEST_API_KEY` → OpenCode セッションで AGENTS.md が key 名を案内していることを確認

## 受け入れ条件

- [ ] 設定した env がコンテナ内に見え、テンプレートの dev サーバー(make api 等)から読める
- [ ] value は portal の UI・audit・ログに平文で出ない(マスク表示。DB 保存は平文 — portal.db へのアクセス権が信頼境界)
- [ ] 不正 key(小文字・`LLM_*`・`PATH`)は保存拒否
- [ ] env 変更は fingerprint を通じて再作成で反映され、即時反映は明示的な操作でのみ起きる
- [ ] プロジェクト削除で env 行も消える(ON DELETE CASCADE)

## 規模・リスク

M。リスク: env 変更 → 再作成で開発サーバーが落ちる(即時反映をデフォルト OFF にして緩和)。共有コンテナのため env はユーザー内全プロジェクト共有(分離は命名規約)。
