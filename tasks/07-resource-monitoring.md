# 07. リソース監視 + ユーザー別上限

## 目的

上限(mem/cpus/pids)は既に `_create_container` で global 適用済み(`docker_manager.py:249-251`)。本期の価値は (a) 使用量の可視化(admin)と (b) ユーザー別の上限上書き。

## 現状

- `cfg.WORKSPACE_MEMORY=2560m`, `WORKSPACE_CPUS=1.5`, `WORKSPACE_PIDS=1024` — 全 workspace 同一
- sidecar は template.json の `memory/cpus/pids`(`_start_sidecars:285-287`)
- 使用量の計測は無し。capacity は個数上限(`MAX_RUNNING_WORKSPACES`)のみ

## 設計

### 計測(`_stats_pass`、`_idle_loop` に追加、60 秒)

- `docker_manager.container_stats() -> list[dict]`: `client.containers.list(filters={"label":"devhub.managed=true"})` に対して `container.stats(stream=False, decode=True)` を 1 回(`cpu_percent`, `memory_usage`, `memory_limit`, `pids`)。sidecar も devhub ラベルで拾える(`_labels`)
- DB(SCHEMA v3):

```sql
CREATE TABLE IF NOT EXISTS container_stats (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  container TEXT NOT NULL,
  sampled_at TEXT NOT NULL,
  cpu_percent REAL, mem_used INTEGER, mem_limit INTEGER, pids INTEGER
);
CREATE INDEX IF NOT EXISTS container_stats_lookup ON container_stats(container, sampled_at);
```

- `db.prune_container_stats(hours=48)`(`prune_probes` と同流儀)

### 表示

- 新規 `GET /admin/resources`(`require_admin`): コンテナごとの最新サンプル( CPU% / mem used/limit / pids / 起動時間)+ 24h の最大 CPU・mem。スパークラインは 02 の CSS を再利用
- `/admin/users` の各行にも最新 CPU/mem を 1 列追加(運用判断に有用)

### ユーザー別上限(SCHEMA v3)

- `users.mem_limit TEXT`(例 `3072m`)、`users.cpus REAL`、`users.pids INTEGER`(NULL = global)
- `_create_container`: `COALESCE` 相当でユーザー行の値を優先(workspace 作成時 `db.get_user` 済み — ws dict に載せるか `db.user_limits(user_id)` を参照)
- **上限変更は fingerprint に含める**(`_config_fingerprint` の spec 部分に mem/cpus/pids を追加)→ 変更後次回 start で再作成。admin/users 行に「上限」フォーム(csrf)
- admin/settings に global デフォルト(3 項目)追加 → `DEFAULT_SETTINGS` 経由で settings 保存、`Config` の env 値はフォールバックとして維持

## 実装手順

1. `db.py`: `container_stats` テーブル + `record_container_stats()` / `latest_container_stats()` / `prune_container_stats()`。users 3 列 + `set_user_limits()`(v3)
2. `docker_manager.py`: `container_stats()`、`_create_container` の上限解決、`_config_fingerprint` に上限追加
3. `main.py`: `_stats_pass` 追加(pass 列に)。`GET /admin/resources` + `admin_resources.html`。`POST /admin/users/{id}/limits`
4. `base.html` admin ナビに「リソース」
5. 検証: 負荷(例: workspace 内で `yes > /dev/null` を 2 本 10 秒)→ CPU% が admin ページに反映されること。mem 上限を 256m に下げたユーザーで再作成後に limit が 256m 表示になること

## 受け入れ条件

- [ ] `/admin/resources` に全 managed コンテナ(main + sidecar)の最新使用量と 24h ピークが出る
- [ ] サンプルは 60 秒周期で更新され、48h より古い行は消える
- [ ] ユーザー別上限が次の起動からコンテナに反映され(mem limit 表示が変わる)、未設定ユーザーは global を維持
- [ ] 上限変更が fingerprint を変え、古いコンテナが次回 start で再作成される
- [ ] stats 取得失敗(docker API 一時障害)が `_idle_loop` を落とさない

## 規模・リスク

M。リスク: `stats(stream=False)` を N コンテナ × 60 秒 — WSL の dockerd に対して軽量だが、失敗時の例外処理は必須。fingerprint 変更で全 workspace が次回 start で再作成になる(意図的。volume は保持)。
