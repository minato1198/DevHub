# 12. テンプレート管理の穴埋め(env 保持・完全検証・読込時検証)

## 目的

タスク 08 で追加したテンプレート管理 UI / ローダのレビュー指摘を解消する:

1. 管理 UI に `env` 入力がなく、保存するとファイル由来テンプレートの `env` が消える
2. `validate_spec()` が `env`・sidecar の image / volumes / memory / cpus / pids / env / command・ポート名重複などを検証しない
3. `load_templates()` が不正定義を検証せず、`_normalize()` が黙って補完・破棄するため、壊れた定義が残り起動時エラーになる

## 現状

- `templates_repo.validate_spec()` は id / ports の offset 0 個数・重複・container 範囲 / image 正規表現 / sidecar name のみ検査
- `_normalize()` は ports の不正要素を黙って捨て、offset 0 が無ければ OpenCode ポートを自動挿入し、`env` が dict でなければ `{}` に潰す
- `load_templates()` は正規化だけで `validate_spec()` を呼ばず、不正ファイル/DB 上書きもそのまま読む。エラーを保持する場所もない
- `admin_save_template()` は `spec = {id,name,description,image,ports,sidecars}` を組み立てて保存するため、`env` と未知トップレベルキーが失われる
- `admin_templates.html` は sidecars を JSON textarea で編集するが env 欄がない。保存失敗時の `fail()` は env を保持しない
- 既存テンプレート 3 件はすべて `env` なし、ports に offset 0(container 4096)を含む

## 設計

### 検証ルール(`templates_repo.validate_spec` を全面拡張)

エラーは「項目名 + 理由」の日本語文字列リストで全件収集(最初の 1 件で止めない)。**env の値など秘密になり得る入力値はエラーメッセージに含めない**(キー名・項目名のみ)。

- トップレベル:
  - `id`: `TEMPLATE_ID_RE`(`^[a-z0-9][a-z0-9-]{1,30}$`)
  - `name`: 文字列、trim 後 1〜60 文字
  - `description`: 文字列(無ければ可)、最大 200 文字
  - `image`: 空なら既定 `devhub/<id>:latest` を補った後の値が `IMAGE_RE` に一致し、`..` を含まないこと
  - 未知のトップレベルキーは拒否せず保持する(将来拡張のため。保存時は既存キーを引き継ぐ)
- `ports`: 非空リスト。各要素は dict:
  - `name`: 必須、`^[A-Za-z0-9][A-Za-z0-9 ._-]{0,31}$`、大小文字を区別せず重複不可
  - `container`: 1〜65535 の整数。`int()` 変換で受け付けるが bool・小数・非数値は拒否(`"8080"` は可)
  - `offset`: 0〜`WORKSPACE_SLOT_STRIDE - 1` の整数(同上)。0 はちょうど 1 個、正の offset は重複不可
  - offset 0 の `container` は `OPENCODE_PORT`(4096)であること(`_published_ports` が 4096/tcp 固定のため)
- `env`: dict(省略時は `{}`)。キーは `^[A-Z][A-Z0-9_]{0,63}$`。値は文字列(数値・bool は拒否)、NUL 禁止、1 値 4096 文字以内、キー数 50 以下・合計 32KiB 以下。`ENV_RESERVED`(`PATH`, `HOME`, `USER`, `SHELL`, `PWD`, `TMPDIR`, `LANG`)と prefix `LLM_` / `DEVHUB_` / `OPENCODE_` はポータル管理のため拒否
- `sidecars`: 省略時は `[]`。dict のリスト:
  - `name`: `SIDECAR_NAME_RE`、重複不可
  - `image`: 必須、`IMAGE_RE`、`..` なし
  - `env`: 任意 dict。キー `^[A-Z][A-Z0-9_]{0,63}$`、値は文字列/整数/bool を文字列化可、NUL 禁止、合計 16KiB 以下。prefix `LLM_` はワークスペース env で上書きされるため拒否
  - `volumes`: 任意リスト。各要素 dict で `name` は任意(既定 `"data"`、`^[a-z0-9][a-z0-9-]{0,30}$`、sidecar 内で重複不可)、`target` は必須の絶対 POSIX パス(`/` 始まり、`..` セグメントなし、`/` 単体不可、最大 256 文字)、target 重複不可
  - `memory`: 任意、既定 `"512m"`。`^\d{1,6}(kb|mb|gb|k|m|g)?$`(大小文字無視)かつ 6MiB〜1TiB
  - `cpus`: 任意、既定 0.5。数値 0.1〜64(bools 拒否)
  - `pids`: 任意、既定 256。整数 32〜1,000,000(bools 拒否)
  - `command`: 任意。文字列(空でない)または文字列のリスト(各空でない、最大 128 要素)。それ以外は拒否
- 数値変換ヘルパー `_as_int(value)` / `_as_float(value)` を用意し、文字列の数値は許可、bool・NaN/Inf・小数付き float の整数化は拒否する

### 正規化とローダ(`templates_repo.py`)

- `_normalize(template_id, data)` は **入力 dict を変更せず** deepcopy に対して既定値(`id/name/description/image/ports/sidecars/env`)のみ補う。以下は行わない:
  - 不正な port / sidecar を黙って捨てる
  - offset 0 ポートの自動挿入
  - 型が違う env を `{}` に潰す(検証でエラーにする)
- 正規化の順序: 生データに既定値補完 → `validate_spec(normalized)` → 正常なら採用。ポートの数値は正規化時に int へ変換する(検証通過後のみ)
- API:
  - `load_templates(directory, errors: list[dict] | None = None) -> dict[str, dict]`(互換維持)
  - 内部で `load_templates_report(directory) -> tuple[dict, list[dict]]` を呼ぶ。error entry は `{"id": template_id, "source": "file"|"db", "errors": [...]}`
  - ファイル走査: JSON パース失敗・dict でない・id 正規表現違反・検証エラーは **スキップして errors に追加**。id は `data["id"]` が無ければディレクトリ名(正規表現で検証)
  - DB 上書き: `db.list_template_specs()` の各行を検証。不正なら errors に追加して **その上書きを無視**し、同名のファイル定義が有効ならそれを残す(ファイルも無ければスキップ)
  - 同じ id のファイルが複数ある場合はパスソート順で後勝ちにせず、先勝ち + 重複エラーを errors に記録(または明示的にエラー)
- `main.py` lifespan と再読込箇所(`admin_save_template` / `admin_delete_template`)を共通ヘルパー `reload_templates(app)` にまとめる:
  ```python
  errors: list[dict] = []
  templates_map = load_templates(cfg.TEMPLATES_DIR, errors=errors)
  app.state.templates_map = templates_map
  app.state.template_errors = errors
  ```
  - 不正定義があれば `log.warning` に id とエラー概要を出す(秘密値は出さない)
  - 起動は継続する(1 件の壊れた定義でポータル全体を落とさない)
- 計画 11 の `/healthz`・`/admin/resources` は `app.state.template_errors` を参照する

### 管理 UI / 保存ルート(`admin_templates.html`, `main.py`)

- フォームに `env` 用の JSON textarea(`name="env_json"`)を追加:
  - 編集時は現在の `env` を整形 JSON(`json.dumps(env, ensure_ascii=False, indent=2)`)で表示
  - ヘルプ: 「メインコンテナの追加環境変数(JSON object)。`LLM_*` / `DEVHUB_*` / `OPENCODE_*` と `PATH` 等は予約。プロジェクト env が同名キーを上書きします」
- `POST /admin/templates` に `env_json: str = Form("")` を追加:
  - 空欄は `{}`、JSON パース失敗・dict 以外はエラー一覧に追加して再表示
  - `existing = request.app.state.templates_map.get(template_id, {})` を deepcopy し、`id/name/description/image/ports/sidecars/env` を更新、未知の既存トップレベルキーは保持。`_updated_at` 等の内部キーは除去
  - `validate_spec(spec)` に通らない場合は保存しない
  - 成功時 `db.upsert_template_spec`、audit `save_template` detail に ports 数と env キー数(値は出さない)を含める、`reload_templates(app)`
- `fail()` の再表示では `env_raw` と `sidecars_raw` の両方をフォームへ戻し、ユーザーの入力を失わない。ports / name / description / image も同様に保持
- テンプレート一覧または詳細に `env` キー数と sidecar 数を表示する(値は表示しない)
- 既存ファイル由来テンプレートを name だけ変更して保存した場合も、`env` を含む全フィールドが DB 上書きに引き継がれることを確認
- CSV/画像ビルドは引き続き本事項の範囲外(現状の案内文を維持)

## 実装手順

1. `templates_repo.py`: 数値ヘルパー、`validate_spec` 拡張、`_normalize` の副作用除去、`load_templates_report` / `load_templates(directory, errors=None)`
2. `main.py`: `reload_templates(app)` 導入と lifespan / 保存 / 削除での使用、`admin_save_template` の env 受取・既存キー保持・再表示データ
3. `admin_templates.html`: env textarea、ヘルプ、エラー時の raw 値保持、一覧のキー数表示
4. `README.md` / `docs/spec.html` のテンプレート節に env の予約ルールと検証仕様を反映
5. テスト(計画 16): `test_templates_repo.py` と管理ルートの env 保持テスト

## 受け入れ条件

- [ ] 管理 UI でテンプレートの `env` を表示・編集・保存でき、保存後も DB 上書きに全 env が残る
- [ ] name だけ編集して保存しても既存ファイルの `env` と未知トップレベルキーが失われない
- [ ] 不正な env キー/値・sidecar の image/volumes/memory/cpus/pids/command/env・ポート名重複・bool 数値などがすべて保存時にエラー一覧で拒否される
- [ ] エラー表示に env の値や秘密が含まれず、入力した raw JSON がフォームに戻る
- [ ] 起動時、不正なファイル定義や不正な DB 上書きはスキップされ、`app.state.template_errors` に記録され、正常なテンプレートは読み込まれる
- [ ] 不正な DB 上書きがあっても同名の有効なファイル定義があればファイル版にフォールバックする
- [ ] 既存 3 テンプレートは変更なく読み込め、既存の保存・削除・使用中削除拒否の挙動が維持される

## 規模・リスク

M。リスク: (1) 検証を厳しくすると既存の手書き `template.json` や過去の DB 上書きがエラーになる → 既存 3 件が適合することを確認し、移行時はエラーをログ + `/healthz` で可視化(自動削除はしない)。(2) `load_templates` の挙動変更(自動 OpenCode ポート挿入の廃止)で offset 0 の無い既存カスタム定義が無効になる → README に明記し、errors に理由を出す。(3) deepcopy により大量定義時のコスト増は軽微。(4) env に秘密を登録され得るため、値のログ・エラー出力を禁止する。
