# 02. プローブ履歴のグラフ化

## 目的

`preview_probes` に 60 秒ごとに積まっている up/down 履歴をダッシュボードで可視化する。「24h稼働 %」をスパークライン(24 本のバー)に置き、ポートごとの直近状態を行内に示す。

## 現状

- `db.record_probe(project_id, port, ok, status_code, title)` / `db.prune_probes()`(`db.py` 末尾)
- `project_cards()` が up/total を計算して `dashboard.html` に渡している
- テーブル `preview_probes(project_id, port, checked_at, ok, status_code, title)` + lookup index 済み

## 設計

### データ

- `db.probe_sparkline(project_id, port, hours=24, buckets=24) -> list[int]`: 1 バケット 1 時間。SQL で `strftime('%s', checked_at)` を使い時間バケット内の `MAX(ok)` を取る(1 時間のうちに 1 回でも up なら up)
- 新規テーブル不要。`prune_probes` の保持期間が 24h より短ければ保持を 48h に延長(グラフ用)

### API / UI

- `workspace_context` / `project_cards` の previews に `spark: list[int]` を追加(`workspace_status` JSON にも同じ形で載せる — starting ページの表示には使わないが JSON 整合性のため)
- `dashboard.html`: 各プレビュー URL の横に 24 本バーの `<span class="spark">` をエスケープ済みマークアップで描画(bar は `<i>` 要素、CSS で色分け up=--success / down=--error / 未観測=--border)
- クリックでツールチップ(title 表示)は不要 — title は既に「待受なし/公開中」バッジに反映済み

## 実装手順

1. `db.py`: `probe_sparkline()` 追加(パラメータ化 SQL、`checked_at >= datetime('now','-24 hours')`)
2. `main.py`: `project_cards()` で previews に `spark` を付与
3. `dashboard.html` + `style.css`: スパークライン描画(バー高さは固定、色のみ変化。JS 不要)
4. 検証: 実ポータルで kakeibo 行に 24 本のバーが出ることをブラウザで確認。コンテナを止めて 1 時間後に down バケットが増えることを確認(待てない場合は DB に合成行を入れて描画確認 → 確認後削除)

## 受け入れ条件

- [ ] ダッシュボードの各プレビューに 24 バケットのスパークラインが表示される
- [ ] up/down/未観測の 3 状態が色で区別される
- [ ] `/workspace/status` JSON の projects[].previews に `spark` が入る
- [ ] 新規マイグレーション不要(schema 不変)

## 規模・リスク

S。リスク: ほぼなし。`prune_probes` の保持期間変更だけ probe 行数に影響(48h × 8 ポート × ユーザー数でも小さい)。
