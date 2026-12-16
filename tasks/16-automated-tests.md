# 16. 自動テストの整備と CI

## 目的

`scripts/smoke-test.sh`(WSL + Docker 必須の E2E)しかない現状に、Docker デーモン不要で高速に回る pytest のユニット/統合テストと、push/PR で実行する CI を追加する。DB マイグレーション、認証・CSRF・認可、テンプレート検証、tar 検証、暗号化・Git 認証、バックアップの純粋ロジック、署名付き Webhook、ヘルスチェック、主要ルートを固定化し、今後の変更で壊れたことに気づけるようにする。

## 現状

- テストファイル・`pytest.ini`・`tests/` ディレクトリ・CI 設定(`.github/` 等)は存在しない
- `scripts/smoke-test.sh` は実 Docker/WSL 環境で一連の E2E を確認するが、CI では動かせず、異常系・境界値・セキュリティ条件を網羅しない
- `platform/app/config.py` は import 時に `Config()` を生成して環境変数を読むため、テストでは環境変数と `cfg` 属性の差し替えが必要
- `main.py` の `lifespan` は `db.init()`・`bootstrap()`・テンプレート読込・バックグラウンドタスク起動を行う。`DockerManager.client` は遅延接続なので Docker なしでも import/lifespan は可能だが、起動系ルートは manager を呼ぶ
- 計画 09〜15 の各機能が追加するモジュール(`secrets.py`, `git_auth.py`, `backups.py`, `health.py`, `notifier.py` 等)はテストしやすい純粋関数として設計されている

## 設計

### テスト基盤

- 依存: `platform/requirements-dev.txt` 新規
  ```
  -r requirements.txt
  pytest>=8,<9
  httpx>=0.27,<1
  ```
  (FastAPI/Starlette の `TestClient` は httpx を使う)
- ルート `pytest.ini`:
  ```ini
  [pytest]
  testpaths = tests
  pythonpath = platform
  addopts = -q
  ```
- `tests/conftest.py`:
  - import 前に `DEVHUB_DATA_DIR` / `DEVHUB_TEMPLATES_DIR` を一時ディレクトリへ向け、`/data` 不在環境でも `config.py` が失敗しないようにする
  - `cfg` フィクスチャ: `monkeypatch.setattr(cfg, ...)` で `DATA_DIR` / `DB_PATH` / `SECRET_FILE` / `BACKUP_DIR` / `TEMPLATES_DIR`(一時コピーまたはテスト用 `template.json` を配置) / `SECRETS_KEY_FILE` / `METRICS_TOKEN` / admin env をテストごとに差し替え、`db.init()` と `db.bootstrap()`(既知パスワード)を実行
  - `fake_manager` フィクスチャ: 実 Docker を叩かない `FakeDockerManager`。`status()`(設定可能な dict)、`running_workspaces()`、`start()` / `stop()` / `restart()` / `provision_project()` / `run_configure()` / `preview_ports()` / `project_directory()` / `move_project_directory()`(呼び出し記録と失敗注入)、`sync_git_credentials()`、`client` 代替(`ping()` の成否を切替可)を実装。テストから `app.state.manager` に差し替える
  - `client` フィクスチャ: `with TestClient(main.app) as client:` で lifespan を実行し、`app.state.manager = fake_manager` に差し替えて返す。バックグラウンドループは 60 秒 sleep のみでテスト中に走らない。`_idle_loop` 等を直接呼ぶテストは pass 関数を個別に実行する
  - ヘルパー: `csrf_from(html)`、`login(client, username, password)`、`create_user(...)`、`fetch_csrf(client, path)`。ログインは毎回新しい Cookie jar のクライアントで行う
  - 一時 HTTP サーバー fixture(ポート 0、`http.server.ThreadingHTTPServer` + ハンドラを差し替え可能)を Webhook テスト用に提供
- Windows/WSL 両対応: パスは `pathlib`、ファイル mode のアサーションは `os.name != "nt"` のときのみ。固定ポートは使わない。時刻依存は引数/定数差し替えで制御し、`time.sleep` に依存しない

### テストモジュールと対象

| ファイル | 対象 |
|---|---|
| `tests/test_db.py` | `init()` の冪等性、v1/v2 からの移行、v4 相当 DB への `session_version` 等の追加マイグレーション、`PRAGMA user_version`、FK CASCADE(ユーザー削除で projects / project_env / git_credentials が消える)、ポート割当の競合・アーカイブ・復元、`DEFAULT_SETTINGS` 既定値 |
| `tests/test_auth_sessions.py` | scrypt ハッシュ/検証、`valid_username` / `valid_password`、ログイン成功・失敗・スロットル、CSRF 欠落/不一致 400、非管理者の `/admin/*` 403、`session_version` 不一致で期限切れ、自己パスワード変更後の現セッション継続と他セッション失効、管理者リセットの失効、監査に秘密が入らないこと |
| `tests/test_templates_repo.py` | 計画 12 の全検証ルール(ports 0 個/offset 0 不在・2 個/重複/container 範囲/OpenCode 4096、env キー・予約 prefix・値型、sidecar の name/image/env/volumes/memory/cpus/pids/command、bool 拒否)、`_normalize` が副作用なく既定値のみ補うこと、不正ファイルのスキップと `errors` 記録、不正 DB 上書きのフォールバック、`host_ports` / `preview_span`、管理ルートでの env 保存・保持・エラー時 raw 再表示 |
| `tests/test_git_credentials.py` | 計画 09: Fernet 暗号化/復号と鍵ファイル生成、host/PAT/SSH 検証(テスト内で Ed25519 OpenSSH 鍵を生成、暗号化鍵は拒否)、`(user,host,kind)` UPSERT、一覧に `secret_enc` が出ないこと、所有権チェックと 404、CASCADE、監査に secret が無いこと、`base/devhub-git-sync.py` を一時 HOME で実行してファイル生成・置換・削除・mode(非 Windows)・SSH config の managed ブロックを検証(非 GitHub host で `gh` 不要) |
| `tests/test_import_validation.py` | `DockerManager._validate_tar_listing` / パス検証: `..`、絶対パス、ディレクトリ外参照、シンボリックリンク等の不正 tar を拒否し、正常な tar は通す |
| `tests/test_backups.py` | 計画 10 の純粋ロジック: stamp 検証、manifest 生成・検証(改ざん・欠損・manifest 外パス・`..` を拒否)、SQLite online backup スナップショットの整合性(WAL 書き込み中でも `integrity_check` が ok)、保持件数選択、ダウンロードパスの許可リスト検証。Docker helper 実行は Fake/単体対象外とし E2E スモークで確認 |
| `tests/test_health.py` | 計画 11: `build_health` の正常系、Docker 失敗、DB 失敗、ディスク取得失敗、空き容量クリティカル、`disk_warn_percent` 警告、バックアップ無効/未成功/stale、テンプレート 0 件・`template_errors` ありの各分岐、`/healthz` の互換フィールドと `?strict=1` の 503、`/metrics` の 404/401/200 と主要メトリクス文字列、`_health_pass` の 1 日 1 回 audit 重複防止 |
| `tests/test_notifications.py` | 計画 14: 署名計算の既知ベクタと `hmac.compare_digest` 検証、ローカル HTTP サーバーでヘッダ(`X-DevHub-*`)・本文 JSON・UTF-8 バイト列への署名を検証、秘密未設定で署名ヘッダなし、HTTP 500/タイムアウト/接続失敗の分類文字列、配信状態遷移(失敗→バックオフ→最大 5 回で dead、成功で sent、sent は再送しない、dead の手動 retry、イベント無効化で pending 削除、prune)、URL/秘密検証と設定画面に秘密が表示されないこと、`/admin/notifications` の認可 |
| `tests/test_project_rename.py` | 計画 15: 名前のみ変更(停止中可)、default スラッグ拒否、重複スラッグ拒否、停止中/アーカイブ済みのスラッグ変更拒否、移動先存在時のエラーで DB 未変更、移動成功時の slug 更新と provision/configure 呼び出し(Fake manager)、DB 更新失敗時の逆移動補償(エラー注入)、他ユーザーのプロジェクト 404、CSRF 400、audit |
| `tests/test_routes_smoke.py` | TestClient での基本導線: ログイン→ダッシュボード、プロジェクト作成、env 追加(マスク表示・監査値なし)、アカウント画面、管理画面(users/settings/templates/audit/resources/backups/notifications)の 200、管理者設定の範囲検証エラー、Webhook 秘密の非表示 |

- 各テストは独立した一時 DB を使い、グローバル状態(`_login_attempts`、`app.state`、`notify` キャッシュ等)を fixture でリセットする
- 実 Docker が必要な確認は引き続き `scripts/smoke-test.sh` が担当。必要ならスモークに `/healthz` 新フィールド確認・テンプレート env 保存・バックアップ手動実行を追加してよいが、CI には含めない

### CI

- `.github/workflows/tests.yml` 新規:
  - トリガー: `push`、`pull_request`
  - `ubuntu-latest`、Python 3.12(setup-python、pip cache)
  - steps:
    1. `pip install -r platform/requirements-dev.txt`
    2. `python -m compileall -q platform/app base/configure.py base/devhub-git-sync.py`
    3. `bash -n scripts/*.sh`(構文チェック)
    4. `pytest -q`
  - Docker サービスは使わない。環境変数はテストの conftest が一時ディレクトリを設定するため不要
- GitHub を使わない環境でも `pip install -r platform/requirements-dev.txt && pytest -q` でローカル実行可能。README のテスト節に両方を記載
- 将来 CI/レジストリ配布(README の未対応)に進む際はこのワークフローを土台にできる

### README・開発者向け

- README に「テスト」節を追加: 初回セットアップ、`pytest -q`、特定ファイル実行例、WSL での `scripts/smoke-test.sh`、CI ワークフローの説明
- テスト命名・モジュール追加場所(`platform/app` に純粋ロジックを切り出す方針)を簡潔に記載

## 実装手順

1. `platform/requirements-dev.txt`、`pytest.ini`、`tests/conftest.py`(config 隔離、FakeDockerManager、TestClient、HTTP サーバー fixture)
2. 各機能実装と並行して上記テストモジュールを作成(計画 09〜15 の実装手順にテスト項目を紐付け)
3. `.github/workflows/tests.yml` 追加
4. README のテスト節を追加
5. ローカル(WSL/Windows)と CI で全テストが通ることを確認。失敗しやすい時刻・ポート・権限依存を排除

## 受け入れ条件

- [ ] `pytest -q` が Docker デーモンなしで完走し、テスト間で状態が漏れない(一時 DB・一時テンプレート・一時 HOME を使用)
- [ ] 計画 09〜15 の主要ロジックと異常系がテストで固定化されている(暗号化・検証・マイグレーション・CSRF/認可・署名・バックオフ・復元パス検証・リネーム)
- [ ] Webhook テストがローカル HTTP サーバーで署名・ヘッダ・本文を検証し、固定ポートや実ネットワークに依存しない
- [ ] テストのどこにも本物の認証情報・秘密鍵・Webhook 秘密が含まれない(テスト内で都度生成)
- [ ] CI ワークフローが compileall・シェル構文チェック・pytest を実行し、push/PR で結果が確認できる
- [ ] 既存の `scripts/smoke-test.sh` はそのまま WSL の E2E として動作する
- [ ] Windows ローカルでも mode アサーション等のプラットフォーム差で不要に失敗しない

## 規模・リスク

M〜L。リスク: (1) `config.py` / `db.py` が import 時に環境を読むため、テスト隔離を怠ると実データディレクトリを汚す — conftest で import 前に一時ディレクトリを強制し、`cfg` 属性を毎テスト差し替える。(2) バックグラウンドタスクやスレッドがテスト終了後も動く — TestClient の context 終了で lifespan の cancel を待ち、直接呼ぶ pass は同期テストで制御する。(3) `main.py` が大きいためルートテストのモックが煩雑 — FakeDockerManager を必要最小限のメソッドに絞り、純粋ロジックを各新規モジュールへ切り出す。(4) テストが仕様変更に追従せず形骸化する — 各計画の受け入れ条件とテストを対応付け、CI を必須化する。
