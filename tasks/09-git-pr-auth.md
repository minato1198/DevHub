# 09. Git / PR 認証(個人 PAT / SSH キーの配布)

## 目的

ユーザーがポータルで自分の PAT / SSH 秘密鍵を登録・更新・失効でき、ワークスペース内のユーザーと AI エージェントが追加設定なしで `git clone` / `git fetch` / `git push` / PR 作成(`gh pr create`)を行えるようにする。認証情報は **ユーザー単位**(1 ユーザー 1 コンテナを共有するため)で管理し、平文を UI・監査ログ・コンテナ環境変数・プロセス引数に出さない。

## 現状

- `base/Dockerfile` に `git` と `openssh-client` はあるが、`gh` CLI と認証情報の配布機構はない
- `docker_manager._workspace_env()` は template env・`LLM_*`・project env・`OPENCODE_PASSWORD`・`DEVHUB_*` を環境変数で渡すのみで、git credential / SSH 設定は注入しない
- `base/configure.py` が生成する `AGENTS.md` は push をユーザー指示時のみとするだけで、認証設定の有無を伝えない
- `/home/dev` は永続 volume だが、変更のたびにコンテナを再作成すると実行中の開発サーバーが落ちる。認証情報は fingerprint に含めず **exec で同期**する
- `platform/app/db.py` は `SCHEMA_VERSION = 4`、`platform/requirements.txt` に暗号化ライブラリはない
- README「未対応」に Git/PR 認証が記載されている

## 設計

### 保存(SCHEMA v5)

`db.py` の `SCHEMA` に追加し `SCHEMA_VERSION = 5` にする(`CREATE TABLE IF NOT EXISTS` なので `init()` で自動作成)。

```sql
CREATE TABLE IF NOT EXISTS git_credentials (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    host        TEXT    NOT NULL,               -- 正規化済みホスト名 (例: github.com)
    kind        TEXT    NOT NULL CHECK(kind IN ('pat', 'ssh')),
    username    TEXT    NOT NULL DEFAULT '',    -- HTTPS のユーザー名 (PAT 用)
    label       TEXT    NOT NULL DEFAULT '',    -- 表示用メモ
    secret_enc  TEXT    NOT NULL,               -- Fernet 暗号文
    public_key  TEXT    NOT NULL DEFAULT '',    -- SSH 公開鍵 (秘密ではない)
    created_at  TEXT    NOT NULL,
    updated_at  TEXT    NOT NULL,
    UNIQUE(user_id, host, kind)
);
```

- 同一ユーザーは同一ホストに PAT(HTTPS)と SSH の両方を登録できる
- `db` 関数:
  - `list_git_credentials(user_id)` — `secret_enc` を **返さない** 一覧(UI 用)
  - `list_git_credentials_for_sync(user_id)` — `secret_enc` を含む(portal 内部の同期専用)
  - `upsert_git_credential(user_id, host, kind, username, label, secret_enc, public_key)` — `(user_id, host, kind)` で UPSERT。更新時 `created_at` 維持
  - `delete_git_credential(user_id, credential_id) -> bool` — `user_id` 条件付きで所有権を強制
  - 1 ユーザーあたり登録数上限 20 件(超過は保存拒否)

### 暗号化と鍵管理

- `platform/requirements.txt` に `cryptography>=42,<47` を追加
- `platform/app/secrets.py`(新規):
  - `key_path()` = `cfg.SECRETS_KEY_FILE` = `DATA_DIR / "secrets-key"`(環境変数で上書き可)
  - 初回利用時に 32 バイトの urlsafe base64 鍵を生成し mode `0600` で保存。以後はファイルを読む(毎回読み直し、再起動なしで差し替え可能)
  - `encrypt(plaintext) -> str` / `decrypt(token) -> str` は Fernet。`Fernet(token)` 失敗時は例外をそのまま呼び出し側で処理
- 鍵ファイルはバックアップ(計画 10)に含める。鍵と DB の両方が揃わないと復号できない旨を README に明記

### 入力検証(平文をエラー・ログに出さない)

- 新規モジュール `platform/app/git_auth.py` に検証・同期ペイロード生成を集約
- `host`: 前後空白除去・小文字化・末尾 `.` 除去。DNS ラベル(1〜63 文字、英小数字と内部 `-`、先頭末尾 `-` 不可)を `.` 連結、全長 253 以下。`/ : @ ? # 空白`、`..`、先頭末尾 `.` を拒否。scheme・ポート・パス付きは拒否(メッセージで `github.com` 等のホスト名のみと案内)
- `kind`: `pat` または `ssh`
- `username`(PAT): 任意。空白除去後 0〜128 文字、`[A-Za-z0-9._-]` のみ。空は `x-access-token` として保存。GitLab の OAuth/PAT は `oauth2` やユーザー名を UI のヒントで案内
- `label`: 任意 0〜80 文字、制御文字禁止
- PAT: 前後空白除去、1〜1024 文字、空白・改行・NUL・制御文字を拒否。`ghp_` / `github_pat_` / `glpat-` 等の形式は強制しない
- SSH 秘密鍵: 1〜16384 文字。`cryptography` の `serialization.load_ssh_private_key(secret.encode(), password=None)` で解析成功するパスフレーズなし鍵のみ許可(失敗・パスワード要求は「パスフレーズなしの OpenSSH 形式秘密鍵を登録してください」)。公開鍵は `public_key().public_bytes(Encoding.OpenSSH, PublicFormat.OpenSSH)` で導出し `public_key` に保存。SHA256 フィンガープリント(`SHA256:...`)を UI 表示用に生成
- 入力フォームは `<input type="password">` / `<textarea autocomplete="off">`、エラーは項目名のみで値を再表示しない。例外文字列に secret を含めない

### ワークスペースへの注入(コンテナ再作成なし)

`base/devhub-git-sync.py`(新規、`base/Dockerfile` で `/usr/local/lib/devhub/git_sync.py` に COPY)を追加する。python3 標準ライブラリのみで動作し、portal から渡された JSON を受け取って `/home/dev` 配下の管理ファイルだけを **毎回全量書き直す**。

- 入力 JSON: `{"credentials":[{"host","kind","username","secret","public_key"}]}`(同期対象ユーザーの全件)
- 冒頭で `umask 077`。書き込みは同ディレクトリの一時ファイル → `os.replace` で原子的に。秘密ファイルは mode `0600`、`~/.ssh` は `0700`
- 管理ファイル:
  - PAT: `~/.config/git/devhub-credentials` に `https://<urlencoded user>:<urlencoded token>@<host>` 行を生成(mode 600)。`git config --global credential.helper "store --file=/home/dev/.config/git/devhub-credentials"` を設定(PAT が 0 件なら `--unset-all` を無視して解除)。URL エンコードで `:` `@` `/` 等を安全化
  - SSH: `~/.ssh/devhub_<cred_id>_<host>` に秘密鍵(mode 600)。`~/.ssh/config` の `# >>> devhub managed >>>` 〜 `# <<< devhub managed <<<` ブロックに SSH 認証情報ごとに `Host <host>` / `IdentityFile <path>` / `IdentitiesOnly yes` / `StrictHostKeyChecking accept-new` / `UserKnownHostsFile ~/.ssh/known_hosts` を出力(ブロック外の既存設定は保持)。使われなくなった `~/.ssh/devhub_*` は削除
  - GitHub PAT: host が `github.com` または `*.github.com` のとき `gh auth login --hostname <host> --with-token`(秘密は stdin で渡し argv に出さない)。前回同期時の GitHub host 一覧を `~/.config/devhub/git/state.json` に持ち、削除された host は `gh auth logout --hostname <host>`。`gh` 不在時は警告のみで git 設定は継続
  - `~/.config/devhub/git/state.json` に「適用済み credential の id/host/kind と公開情報」のみ保存(秘密は保存しない)。configure.py はこれと環境変数 `DEVHUB_GIT_*` を参照して `AGENTS.md` に案内を書く
- `base/Dockerfile`: `gh` CLI を公式リリースの固定バージョン + SHA256 検証でインストール(`/usr/local/bin/gh`)。追加 apt パッケージなし

portal 側 `docker_manager.sync_git_credentials(ws, credentials) -> None`:

- 実行中コンテナに対してのみ呼ばれる(`status(ws) == "running"` を呼び出し側で確認)
- 平文を argv・環境変数に載せないため、`_stage_upload()` と同様にホストの一時ディレクトリで JSON(uid/gid 1000, mode 0600 の tar メンバー)を作り、`put_archive` で `/tmp/devhub-git-sync/` に配置 → `exec_run(["bash","-lc","umask 077; python3 /usr/local/lib/devhub/git_sync.py /tmp/devhub-git-sync/payload.json"], user="dev")` → 成否に関わらず `/tmp/devhub-git-sync` を削除。ホスト側一時ファイルも `finally` で削除
- 失敗時は `log.warning`(payload・secret は記録しない)のみ。DB が正で、次回 start / 次回保存時に再同期される
- コンテナ stopped / 未作成の場合は何もしない(次回 start 時に同期)

### 同期タイミング

- ワークスペース起動成功後(`workspace_start` / `workspace_restart` / 管理者 start / 自動起動 `_schedule_pass`): `provision_project` → **git 同期** → `run_configure` の順で実行し、`AGENTS.md` に最新状態を反映
- 認証情報の保存・削除ルート: DB 更新後、対象ユーザーの default プロジェクトのコンテナが running なら即同期 + `run_configure`。同期失敗でも保存自体は成功として扱い、画面メッセージで「次回起動時に再同期されます」と案内
- 起動済みでも管理画面のユーザー操作で `admin_start` 等があるため、共通ヘルパー `sync_user_git_credentials(app, user_id)` を `main.py` に置き、全起動経路から呼ぶ
- コンテナ再作成(fingerprint 変化)後も volume は残るが、必ず start 時に全量同期する。fingerprint・`_workspace_env` には認証情報を一切追加しない

### ルートと UI

- `GET /account/git`(`require_user`): 自分の認証情報一覧(host / kind / username / label / SSH 公開鍵とフィンガープリント / 更新日時 / 同期状態の案内)。新規登録・更新フォーム、各行に削除ボタン
- `GET /account/git?edit=<id>`: 既存項目の編集(秘密は空欄。空欄なら既存 secret を維持、SSH は公開鍵も維持)
- `POST /account/git`(csrf): `id`(任意)、`host`、`kind`、`username`、`label`、`secret`、action(save)。検証 → 暗号化 → `upsert_git_credential` → `db.audit(user, "git_credential_save", f"{host} kind={kind} action={'update' if id else 'create'}")` → 同期 → 303 リダイレクト。更新で `host`/`kind` を変えた場合は新規行扱いとし、旧行は削除しない(UI で別途削除)
- `POST /account/git/{id}/delete`(csrf): 所有権確認 → 削除 → `audit("git_credential_delete", f"{host} kind={kind}")` → 同期
- 他ユーザーの credential id への操作は 404(存在を漏らさない)
- `base.html` のユーザーナビに「Git 認証」(`/account/git`)を追加。管理画面から他ユーザーの秘密は閲覧・編集できない
- README に「PAT またはパスフレーズなし SSH 鍵を登録。SSH は公開鍵を GitHub/GitLab に登録してから使う。GitHub は `gh pr create` が使える。登録先ホストは commit 対象にしない」と追記

### AGENTS.md への案内(`base/configure.py`)

- 認証情報が同期済みなら、ホスト名と種別(secret は含めない)を列挙し、次を追記:
  - HTTPS は git credential helper、SSH は `~/.ssh/config` で設定済み。`git clone/push` は通常手順でよい
  - GitHub ホストで `gh` が使える場合は `gh pr create` で PR を作成できる
  - `~/.config/git/devhub-credentials`・`~/.ssh/devhub_*`・`~/.config/gh/hosts.yml` を `cat`/ログ出力/コミットしない
  - push と PR 作成はユーザーの依頼があるまで行わない(既存方針維持)

## 実装手順

1. `platform/requirements.txt` に `cryptography`。`config.py` に `SECRETS_KEY_FILE`
2. `db.py`: `SCHEMA_VERSION = 5`、テーブルと 5 関数
3. `secrets.py` / `git_auth.py` 新規(暗号化、host/PAT/SSH 検証、SSH 公開鍵導出、同期ペイロード)
4. `base/devhub-git-sync.py` 新規 + `base/Dockerfile` に COPY と `gh` 固定導入
5. `docker_manager.py`: `sync_git_credentials()`(put_archive ステージング + exec)
6. `main.py`: `/account/git` GET/POST/delete、`sync_user_git_credentials()`、起動各経路・自動起動へのフック。`account_git.html` 新規 + `base.html` ナビ
7. `base/configure.py`: AGENTS.md の Git 認証案内
8. テスト(計画 16 の `test_git_credentials.py` / `test_git_sync.py`)、README 更新

## 受け入れ条件

- [ ] ユーザーが PAT と SSH 秘密鍵をホスト別に登録・更新・削除でき、他ユーザーの認証情報に触れられない
- [ ] DB には暗号文のみが保存され、UI・監査ログ・アプリログ・コンテナ環境変数・fingerprint に平文が出ない
- [ ] コンテナ稼働中の登録・更新・削除が再作成なしで即反映され、`git clone`(HTTPS/SSH)と `git push` が追加設定なしで動く
- [ ] コンテナ停止中の登録は次回起動時に反映され、削除した認証情報はファイル・SSH config・gh 認証から消える
- [ ] `github.com` の PAT 登録後、ワークスペース内で `gh pr create` が使える
- [ ] SSH 鍵はパスフレーズなし OpenSSH 形式のみ受け付け、公開鍵とフィンガープリントが UI に表示される
- [ ] 秘密鍵・PAT の値がエラーメッセージや例外ログに含まれない
- [ ] ユーザー削除で `git_credentials` が CASCADE 削除される

## 規模・リスク

L。リスク: (1) 平文をコンテナへ渡す経路 — argv/env を避け、put_archive → 0600 一時ファイル → 即削除 + umask で最小化する。(2) `gh` のバージョン差による `auth login` 仕様変更 — 固定バージョンを Dockerfile に明記し、スモークでは `gh --version` と `gh auth status` を確認。(3) `base` 変更のため全 workspace イメージ再ビルドが必要。README とビルド手順に明記する。(4) 同期失敗時は古い認証情報が残り得る → 次回 start/保存で再同期し、削除時は「次回起動時に反映」の表示を出す。
