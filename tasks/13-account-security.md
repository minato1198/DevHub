# 13. アカウントセキュリティ(自己パスワード変更・セッション失効)

## 目的

ユーザー自身が表示名とパスワードを変更できるようにし、パスワード変更・管理者によるパスワードリセット時に既存のポータルセッションをすべて失効させる。パスワード変更後に他の端末のログインが残り続ける状態を解消する。

## 現状

- パスワード変更は管理者の「パスワード更新」(管理者画面の `POST /admin/users/{id}/password`)のみ。ユーザー自身のプロフィール/セキュリティ画面はない
- `db.update_password()` は `password_hash` を更新するだけでセッションに影響しない。ログイン中のユーザーはパスワード変更後も既存の署名 Cookie でログインし続けられる
- ログインセッションは `SessionMiddleware` の署名 Cookie に `uid` と `csrf` のみを保持。`current_user()` は `db.get_user(uid)` が存在すれば常に有効とみなす
- 管理者のパスワードリセットは audit に記録されていない
- 計画 09 で `/account/git` を追加するため、ユーザー向けアカウント画面の置き場が必要
- `db.py` は `SCHEMA_VERSION = 4`(計画 09 → v5、計画 10 → v6 の後、本項で v7)

## 設計

### DB(SCHEMA v7)

`users` テーブルに追加:

```sql
session_version INTEGER NOT NULL DEFAULT 0
```

- `SCHEMA_VERSION = 7`。`init()` に冪等な `_migrate_session_version(conn)` を追加(`PRAGMA table_info(users)` で列が無ければ `ALTER TABLE users ADD COLUMN session_version INTEGER NOT NULL DEFAULT 0`)。`CREATE TABLE users` の定義にも同じ列を追加
- 関数:
  - `update_password(user_id, password)` を次のように変更(原子的にハッシュ更新とバージョン加算):
    ```python
    UPDATE users SET password_hash = ?, session_version = session_version + 1 WHERE id = ?
    ```
    戻り値は更新後 `session_version`(または `None`)
  - `update_display_name(user_id, display_name)` — `display_name` のみ更新
  - `bump_session_version(user_id)` は不要(`update_password` に内包)
- 既存の全セッションは `sv` を持たないため、マイグレーション後は再ログインが必要になる。README の更新手順に「v7 適用後は全ユーザー再ログイン」と明記(ステージングで確認)

### セッション検証

- ログイン成功時(`POST /login`):
  ```python
  request.session.clear()
  request.session["uid"] = user["id"]
  request.session["sv"] = user["session_version"] or 0
  request.session["csrf"] = secrets.token_urlsafe(24)
  ```
- `current_user(request)`:
  - `uid` が無ければ `None`
  - ユーザーが存在しない、または `request.session.get("sv")`(無ければ `None`)が `user["session_version"]` と一致しない場合は `None`
- `session_expired(request)`: `request.session.get("uid")` が存在するのに `current_user()` が `None` を返す場合のみ `True`(削除済みユーザー・パスワード変更後の古い Cookie を含む)
- `require_user(request)`:
  - セッション期限切れなら `request.session.clear()` して 303 `/login?expired=1`
  - 未ログインなら従来どおり 303 `/login`
- `login_page(request)` は `expired=1` かつエラー未指定のとき `error="セッションの有効期限が切れました。再度ログインしてください。"` を表示(ログイン画面の既存エラー表示を利用)
- `require_admin` は `require_user` を呼ぶため自動的に同じ失効が効く。権限変更(`is_admin` なし)は対象外
- セッション Cookie の署名鍵(`session-secret`)は変更しない。ログアウトは従来どおり `session.clear()`

### ルートと UI

- `GET /account`(`require_user`): `account.html` 新規。表示名、ユーザー名、管理者フラグ、Git 認証情報へのリンク(`/account/git`、計画 09)、パスワード変更フォームを表示
- `POST /account/profile`(csrf):
  - `display_name`: strip 後 1〜60 文字、制御文字禁止。空・長すぎはエラー表示
  - `db.update_display_name(uid, value)`、audit `update_profile`(表示名のみ)
  - `/account?msg=表示名を更新しました` へ 303
- `POST /account/password`(csrf):
  - 入力: `current_password`、`new_password`、`confirm_password`
  - 検証: 現在のパスワードを `auth.verify_password(current, user["password_hash"])` で確認(不一致は「現在のパスワードが正しくありません」、audit `change_password_failed` に username のみ、パスワード値は記録しない)
  - `auth.valid_password(new_password)`(10〜200 文字)、`new_password != current_password`、`new_password == confirm_password`。違反は具体理由を表示しパスワード値は再表示しない
  - `new_version = db.update_password(uid, new_password)` で他セッションを全部失効(自分の既存 Cookie も `sv` 不一致になる)
  - 現在のセッションだけ再発行: `request.session.clear()` → `uid`、`sv = db.get_user(uid)["session_version"]`、新しい `csrf` を設定
  - audit `change_password` detail は username のみ。パスワード・ハッシュは絶対に記録しない
  - `/account?msg=パスワードを変更しました。他のセッションはログアウトされました` へ 303
- 管理者パスワードリセット(`POST /admin/users/{user_id}/password`):
  - 既存の `db.update_password()` により対象ユーザーの全セッションが即時失効する
  - audit `reset_password` detail `target=<username> by=<admin>` を追加
  - 対象が自分自身(`user_id == admin["id"]`)の場合はセッションをクリアして 303 `/login?expired=1`(強制再ログイン)。他ユーザーの場合は従来どおり `/admin/users` へ戻り、メッセージに「対象ユーザーは再ログインが必要」を含める
  - `admin_users.html` の新パスワード入力を `type="password"`、`autocomplete="new-password"` に変更(現在は text)
- `base.html` のユーザーナビに「アカウント」(`/account`)を追加(全ユーザー)。ログイン画面・エラー画面に影響なし
- `render()` は `user=current_user(request)` のまま。`template_errors` 等の追加コンテキストは不要
- 計画 09 の `/account/git` は `/account` からリンクし、どちらの画面にも共通のアカウントナビ(アカウント / Git 認証)を置くと導線が明確になる

## 実装手順

1. `db.py`: `SCHEMA_VERSION = 7`、`users` 定義に `session_version`、`_migrate_session_version`、`update_password` の加算、`update_display_name`
2. `main.py`: ログイン時の `sv` 保存、`current_user` / `session_expired` / `require_user` の失効処理、`login_page` の expired メッセージ
3. `main.py`: `/account`、`/account/profile`、`/account/password`、管理者リセットの audit と自己リセット処理
4. `account.html` 新規、`base.html` ナビ、`admin_users.html` の入力 type 変更
5. `README.md`: パスワード変更・セッション失効の説明、v7 適用後の再ログイン案内
6. テスト(計画 16): `test_auth_sessions.py`(sv 不一致でログアウト、他セッション失効、自己変更後は現セッション継続)

## 受け入れ条件

- [ ] ユーザーが `/account` で表示名を変更でき、1〜60 文字・制御文字の検証が効く
- [ ] ユーザーが現在のパスワードを確認したうえで新しいパスワード(10 文字以上)に変更でき、確認不一致・同一パスワード・弱いパスワードは拒否される
- [ ] 自己パスワード変更後、変更操作を行ったセッションは新 CSRF トークンで継続し、同じユーザーの他のセッションは次のリクエストで `/login?expired=1` にリダイレクトされる
- [ ] 管理者によるパスワードリセット後、対象ユーザーの既存セッションがすべて無効になる
- [ ] 管理者が自分自身のパスワードをリセットした場合は再ログイン画面へ遷移する
- [ ] 期限切れセッションで管理画面・プロジェクト操作を試みても認可されず、`/login?expired=1` へ遷移する
- [ ] audit に `change_password` / `change_password_failed` / `reset_password` / `update_profile` が記録され、パスワードやハッシュが含まれない
- [ ] 既存 DB(v1〜v6)からの `init()` が冪等に v7 へ移行し、`session_version` の既定値が 0 で既存ユーザーが再ログインできる

## 規模・リスク

M。リスク: (1) 既存ユーザーはマイグレーション直後に全員ログアウトされる — 意図した挙動として README に明記。(2) `current_user` を呼ぶ箇所が多数あるため、`current_user` は「無効なら None」に統一し、セッションのクリアは `require_user` に集約して副作用を限定する。(3) 自己パスワード変更で `request.session.clear()` 後に CSRF を再発行し忘れると直後の POST が 400 になる — 新 `csrf` をセッションに設定する手順をテストで固定化する。(4) `session_version` 加算とハッシュ更新は 1 文の UPDATE で原子的に行う。
