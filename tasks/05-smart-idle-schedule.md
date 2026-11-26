# 05. プロジェクト単位アイドル + 定時起動

## 目的

アイドル判定を「`last_active` から global idle_minutes」から強化する:
- アクティビティ源を増やす(プレビュー up、OpenCode セッション更新)
- プロジェクト単位で猶予を上書きできる(`default` の idle_minutes=0 で「停止しない」も可能に)
- 定時起動: 「毎朝 9:00 に起動」をプロジェクト(default)単位で設定

## 現状

- `_idle_pass`(`main.py` 末尾付近): `db.list_projects()` の running を見て、`last_active` が global `idle_minutes` を超えたら stop + `audit("system","idle_stop")`
- `last_active` は `touch_project` の呼び出し時(pair/start)にしか更新されない → 開発中でも 60 分で止まる
- `projects.last_active` 列は既存。schedule 列は未存在

## 設計

### アクティビティ源(`_activity_pass`、`_idle_loop` の pass に追加、60 秒)

`db.touch_project` を呼ぶ条件を拡張(いずれか 1 つでも該当なら last_active 更新):
1. **プレビュー up**: `_probe_pass` で `ok=1` の probe が記録されたプロジェクト → 同じ pass 内で touch(02 と同じデータ。実装は `_probe_pass` 末尾に touch を足すだけでよい)
2. **OpenCode セッション更新**: `_opencode_api(ws,"GET","/api/session")` の `data[].time.updated`(最大値)が last_active より新しければ touch。1 ユーザー 1 往復/周期。失敗は log して無視
3. pair/start の touch は現状維持

### プロジェクト単位猶予(SCHEMA v3)

- `projects.idle_minutes INTEGER`(NULL = global 設定に従う。0 = 自動停止しない)
- ダッシュボードの行アクションに「アイドル猶予」(select: 既定/30/60/120/停止しない)→ `POST /projects/{id}/idle`(csrf、`owned_project`)。猶予は default プロジェクトに設定するとコンテナ全体の停止猶予になる(default の値を `_idle_pass` は採用)
- `_idle_pass`: 各 running コンテナについて、そのユーザーの default プロジェクトの `COALESCE(idle_minutes, settings.idle_minutes)` で判定

### 定時起動(SCHEMA v3)

- `projects.auto_start TEXT`(NULL = 無し。`"HH:MM"` = JST 毎日)
- `_schedule_pass`(60 秒): `auto_start` を持つ **stopped** の default プロジェクトで、現在 JST の HH が一致し、その分に起動していない(`audit` に `auto_start` を書き、`(project_id, 日付+時)` で重複防止 — `notify_sent` と同様の小さなテーブル `auto_start_fired(project_id, stamp TEXT UNIQUE)` v3)→ `capacity_block` を確認してから `manager.start` + `set_project_status` + `touch_project` + `audit("system","auto_start",slug)`。上限に達していればスキップ + `start_blocked` audit
- UI: ダッシュボード行に「定時起動」time input + 保存ボタン。admin/users にも同じ項目を出してもよい(任意)

## 実装手順

1. `db.py`: v3 列 `idle_minutes`・`auto_start`、テーブル `auto_start_fired`、`set_project_idle()`、`set_project_auto_start()`
2. `main.py`: `_probe_pass` に touch、`_activity_pass`(OpenCode sessions)追加、`_idle_pass` の判定を project 単位化、`_schedule_pass` 追加(pass 列: idle → probe → activity → schedule → notify(04))
3. `main.py`: `POST /projects/{id}/idle`、`POST /projects/{id}/auto-start`(csrf + owned)
4. `dashboard.html`: 行アクションに 2 つの小さなフォーム。`workspace_status` JSON には出さない(UI 専用)
5. 検証: idle を 1 分に下げて、プレビュー up のプロジェクトは止まり続けず、down のプロジェクトは止まることを確認。auto_start を +2 分に設定して起動されることを確認 → 設定戻し

## 受け入れ条件

- [ ] プレビューが up のプロジェクトは idle_minutes 超過でも停止しない(touch が延びる)
- [ ] OpenCode でセッションを触ると last_active が 60 秒以内に更新される
- [ ] `idle_minutes=0` の default は自動停止しない
- [ ] `auto_start "HH:MM"` の stopped プロジェクトがその分に 1 回だけ起動し、capacity 上限時は起動しない(start_blocked 監査)
- [ ] schedule/idle 設定は再起動後も保持される(DB)

## 規模・リスク

M。リスク: OpenCode API 往復の遅延(タイムアウト厳めしく、失敗無視)。auto_start と restart_policy=unless-stopped の相互作用(手動 stop したコンテナは dockerd 再起動で復活しうる — spec 13.9 の制約として明記済み、schedule は portal 側の意図なので監査で追跡可能)。
