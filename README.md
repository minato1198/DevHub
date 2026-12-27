# DevHub

WSL2 上の Docker Engine で、ユーザーごとの開発コンテナを払い出す社内開発基盤です。
ユーザーはポータルにログインし、OpenCode Web（チャット）へ自動ログインして、
ファイル編集・ターミナル・プレビュー・Git 操作を行います。

```
Windows Server
└─ WSL2: devhub (Ubuntu 24.04, systemd)
   ├─ dockerd
   ├─ devhub-portal :8090   ← 認証 / ライフサイクル / 自動ペアリング
   │    └─ Docker socket を持つ唯一のサービス
   ├─ devhub-ws-alice      :30000 (OpenCode) / 30001 (Vite) / 30002 (API)
   │    ├─ /home/dev ← devhub-home-alice (永続 volume)
   │    └─ サイドカー (テンプレートが要求する場合のみ)
   ├─ devhub-ws-bob        :30010 ...
   └─ templates/ ← イメージの元。ローカルビルド（CI/レジストリは未決定）
```

非エンジニア向けの図だけ概要は `docs/overview.html`。
詳細仕様(コンテナ作成の手順・コンテナ内のデータ構造・設定の伝播)は `docs/spec.html`。ブラウザで開くと図入りで読めます。

## 現在の構成

| 項目 | 内容 |
| --- | --- |
| ディストロ | `devhub` (Ubuntu 24.04.5 LTS, 100GB, systemd) |
| Docker | Engine 29.x + compose plugin。ユーザー `dev` は docker グループ所属 |
| ポータル | FastAPI + SQLite + Docker SDK。ポート `8090` (host network) |
| 認証 | ポータル独自アカウント（scrypt + セッションCookie）。社内LANのみ |
| アカウント | `/account` で表示名とパスワードを変更。パスワード変更・管理者リセットで `session_version` が上がり、他の既存セッションは失効（操作中のセッションは継続） |
| Git 認証 | `/account/git` でホスト別に PAT / パスフレーズなし SSH 秘密鍵を登録。Fernet 暗号化で DB 保存し、稼働中コンテナへ再作成なしで exec 同期。GitHub は `gh` CLI で `gh pr create` 可 |
| 共有スキル | 管理者が `/admin/skills` で OpenCode の `SKILL.md` と補助ファイルを管理（ZIP 取込可）。ユーザーは `/account/skills` で使うスキルを選択し、`~/.config/opencode/skills/<slug>/` へ同期 |
| モデル | `local/qwen3.8-flash-next-iq3_xxs`（Qwen3.8 Flash Next, 131072 ctx / 32000 out, 推論・画像入力対応） |
| OpenCode | 各コンテナで `opencode serve --hostname 0.0.0.0 --port 4096 --service` |
| 自動ログイン | ポータルが `opencode pair --url http://<host>:<port>` で1回限りのコードを発行し、`/?session=<id>#pair=<code>` へリダイレクト。OpenCode 2.6+ の Web UI はコードを localStorage のサインイントークンに交換し、`/home/dev/workspace` のセッションを直接開く |
| OpenCode を開く | ダッシュボードのリンクはすべて別タブで開く。「起動して開く」も OpenCode 用のタブを別に開き、このタブはダッシュボードに残る |
| 決まり事 | 起動ごとに `/home/dev/workspace/AGENTS.md` の DevHub ブロックを書き換え、公開プレビューURL・`0.0.0.0` バインド・コンテナ内完結・コミット規則をエージェントに伝える(ブロックの外はユーザー編集可) |
| Git | ワークスペースは `git init -b main` 済みで、コミット身元は `<user>@devhub.local`。エージェントが自分でコミットできる |
| セッション | 未使用のワークスペースセッションがあれば再利用、無ければ `DevHub` タイトルで新規作成。直接URLは `http://<host>:<port>/?session=<id>`（未認証なら `#pair=<code>` 付きで開く） |
| ポート | 1ユーザー10個。`30000 + (slot-1)*10` から。offset 0 が OpenCode |
| 永続化 | `devhub-home-<user>` を `/home/dev` にマウント。プロジェクトは `/home/dev/workspace` |
| 制限 | 2.5GB RAM / 1.5 CPU / pids 1024（`.env` で変更可） |
| アイドル停止 | CPU とネットワークが3分連続で静止し、かつ最終利用から `IDLE_MINUTES` 経過で停止 |
| 設定反映 | 構成の指紋（`devhub.config` ラベル）が変わったコンテナは次回起動時に自動再作成 |
| 同時起動 | 既定8個まで（`MAX_RUNNING_WORKSPACES`、0で無制限）。超過時は起動を拒否 |
| バックアップ | portal DB・秘密鍵・全 managed volume を `DEVHUB_BACKUP_DIR`（既定 `/data/backups`）へ定期保存。管理者画面 `/admin/backups` で手動実行・ダウンロード・復元 |
| 監視 | `/healthz`（DB/ディスク/バックアップ/テンプレート/稼働数）、`/admin/resources` サマリ、`/metrics`（Prometheus、`DEVHUB_METRICS_TOKEN` 設定時のみ） |
| 通知 | Webhook に HMAC-SHA256 署名・バックオフ再試行・配信履歴（`/admin/notifications`）。イベントは `idle_stop` / `start_blocked` / `probe_down` / `disk_low` / `backup_failed` / `backup_stale` |
| ネットワーク | WSL `mirrored` モード（Windows と同じ LAN IP。portproxy 不要）。詳細は「LAN 公開方式」 |

テンプレート:

- `react-vite-fastapi` — OpenCode 30000 / Vite 30001 / FastAPI 30002
- `nextjs` — OpenCode 30000 / Next.js 30001
- `fastapi` — OpenCode 30000 / API 30001

## セットアップ

前提: `devhub` ディストロと Docker Engine が導入済みであること
（`scripts/setup-devhub.sh` が初期構築スクリプトです）。WSL 内のプロジェクト配置は
`/mnt/c/Users/<user>/dev/sandbox-build` を想定しています。

```powershell
# 1. 設定ファイル
Copy-Item .env.example .env
notepad .env      # DEVHUB_PUBLIC_HOST, SESSION_SECRET, 管理者パスワード, LLM を設定

# 2. イメージのビルド（base → 全テンプレート）
#    `base/` には gh CLI (v2.108.0 固定) と Git 認証同期スクリプトが入るため、
#    既存環境でもコード更新後は必ず再ビルドする
wsl -d devhub -u dev -- bash -lc "cd /mnt/c/Users/<user>/dev/sandbox-build && bash scripts/build-images.sh"

# 3. ポータル起動（--build で portal イメージも更新）
.\scripts\start-platform.ps1

# 4. LAN 公開（管理者 PowerShell）
.\scripts\devhub-network.ps1

# 5. WSL 常駐（ログオン時に自動起動。未登録だと WSL が idle で終了し、
#    ポータルと全ワークスペースが止まります）
.\scripts\install-keepalive-task.ps1
```

ブラウザで `http://<Windowsホスト>:8090` を開き、`.env` の管理者アカウントでログインします。
ユーザー管理画面からユーザーを作成すると、ワークスペースと10ポートが自動割当されます。

### Windows からの起動・停止（bat）

- `scripts\start-devhub.bat`（ダブルクリック可）: WSL を起動してポータルをビルド・起動します。
  `-NoBuild` を付けると既存イメージのまま起動します。
- `scripts\stop-devhub.bat`: ポータルと全ワークスペースを停止し、`devhub` WSL を終了します。
  DB・volume・バックアップは保持されます。

`DEVHUB_ADMIN_PASSWORD` は管理者を新規作成するときだけ使われます。既存の管理者の
パスワードは管理画面の「ユーザー」から変更してください（`.env` を変えても反映されません）。
空にした場合、初回起動時にパスワードが生成され `docker logs devhub-portal` に一度だけ出力されます。

### LAN 公開方式（mirrored / nat）

`scripts/devhub-network.ps1` は WSL のネットワークモードを自動判定します。

- **mirrored**（推奨、Windows 11 22H2 以降）: WSL が Windows と同じ IP・インターフェースを
  共有するため portproxy は不要です。Windows ホストの LAN IP や `localhost` で直接届きます。
  ファイアウォール規則だけを登録します。WSL 再起動後も再実行は不要です。
- **nat**（従来）: `netsh interface portproxy` で `8090` と `30000-30149` を WSL IP へ転送します。
  WSL を再起動すると IP が変わるため、そのたびに再実行が必要です。

`%USERPROFILE%\.wslconfig` の設定例:

```ini
[wsl2]
memory=24GB
processors=12
networkingMode=mirrored
```

反映には `wsl --shutdown` が必要です（全ディストロが停止します）。

mirrored では、WSL 宛の受信は Hyper-V ファイアウォールで制御されます。スクリプトは
`New-NetFirewallHyperVRule` で規則を追加します。管理者権限がなく規則を追加できない間は、
`.wslconfig` に `firewall=false` を追加すると WSL のファイアウォールを無効化できます
（社内 LAN 限定の PoC 向け。本番では規則を追加して有効に戻してください）。

モードに関係なく、Windows ファイアウォールの受信規則 `DevHub Portal`（TCP 8090）と
`DevHub Workspaces`（TCP 30000-30149）も登録します。`firewall=false` の場合はこちらのほうが
効きます。開発サーバーのポートを開けずにポータルだけ公開する場合は `-PortalOnly` を使います。

状態確認（管理者不要）:

```powershell
.\scripts\devhub-network.ps1 -Check
```

### 動作確認（スモークテスト）

ポータル起動後、WSL 内で E2E テストを実行できます。管理ログイン → ユーザー作成 →
ワークスペース起動 → OpenCode の自動ログイン → ワークスペースのセッション引き継ぎまでを確認します。

```powershell
wsl -d devhub -u dev -- bash -lc "cd /mnt/c/Users/<user>/dev/sandbox-build && bash scripts/smoke-test.sh"
```

- 既定では `alice` を作成・起動します。テスト後は管理画面から `alice` を削除してください
  （home volume も削除する場合は「home volume も削除」を選択）。
- 接続先やアカウントは環境変数で上書きできます:
  `BASE` / `ADMIN_USER` / `ADMIN_PASSWORD` / `TEST_USER` / `TEST_PASSWORD` / `TEMPLATE`。
- テストは OpenCode が応答するまで最大 120 秒待機します。失敗時は
  `docker logs devhub-ws-alice` を確認してください。

### 既存環境からの更新

- ポータルを再ビルドして起動し直します（`.\scripts\start-platform.ps1`）。
  依存に `cryptography` が追加されています。
- `base` イメージに `gh` CLI と `devhub-git-sync.py`・`devhub-skills-sync.py` が追加されたため、
  `scripts/build-images.sh` で base と全テンプレートを再ビルドしてください
  （既存コンテナは次回起動時に新しいイメージへ再作成されます）。
- DB は起動時に冪等に自動移行します（v4 → v5 `git_credentials` → v6 `backup_runs`
  → v7 `users.session_version` → v8 `notify_deliveries` → v9 `skills` / `skill_files` / `user_skills`）。v7 適用後は既存セッションが
  `session_version` を持たないため、**全ユーザーが一度再ログイン**します。
  v5/v6/v8/v9 は追加テーブルのみでダウンタイムはありません。
- バックアップ機能は既定で有効です（24 時間ごと・保持 7 件）。`devhub/base:latest`
  を helper コンテナに使うので、base イメージを削除しないでください。

## 使い方

1. ユーザーはポータルにログインする。
2. 「起動して開く」を押す。コンテナ作成 → OpenCode 起動待ち → 自動ログイン後、
   `/home/dev/workspace` の新しいセッションがそのまま開く。
3. OpenCode のチャットからコード編集・ターミナル実行・テスト実行を依頼する。
4. `make api` / `make web` / `npm run dev` などで開発サーバーを起動し、
   ポータルに表示されるプレビュー URL を開く。
5. 作業内容は `/home/dev` の volume に残る。コンテナを停止・再作成しても保持される。

ペアリングはブラウザ側では完結しません。ポータルがワークスペース内でワンタイムリンクを発行し、
OpenCode 2.6+ では `/#pair=<code>` フラグメントをセッション URL に付けて
`/?session=<id>#pair=<code>` へリダイレクトします。OpenCode の Web UI はコードを
localStorage のサインイントークンに交換するため、手動でペアリング画面を出す必要はありません。
古い OpenCode (< 2.6) では従来どおり `opencode_session_<port>` Cookie(30日)を転送します。
リダイレクトが失敗した場合は引き継ぎページの「セッションを開く」→ だめなら
「ペアリングリンクを開く」の順で再試行してください（OpenCode のセッション自体は30日保持）。

## テンプレート

```
templates/<id>/
├─ Dockerfile        # FROM devhub/base:latest
├─ template.json     # ポート、環境変数、サイドカー
└─ starter/          # 初回起動時に /home/dev/workspace へコピー
```

`template.json`:

```json
{
  "id": "react-vite-fastapi",
  "name": "React + Vite + FastAPI",
  "image": "devhub/react-vite-fastapi:latest",
  "ports": [
    { "name": "OpenCode", "container": 4096, "offset": 0 },
    { "name": "Web", "container": 5173, "offset": 1 },
    { "name": "API", "container": 8000, "offset": 2 }
  ],
  "env": {},
  "sidecars": []
}
```

- `ports` には `offset: 0`（OpenCode、`container: 4096` 固定）を**ちょうど 1 個**含めます。
  自動補完はされません。追加ポートの `offset` は `1`〜`WORKSPACE_SLOT_STRIDE - 1`
  （既定 1〜9）で重複不可、`container` は 1〜65535、`name` は 1〜32 文字で重複不可です。
- `env` はメインコンテナへ渡す追加環境変数です。キーは `[A-Z][A-Z0-9_]{0,63}` で最大 50 個、
  値は文字列・1 キー 4096 文字以内・合計 32 KiB 以内です。`PATH` `HOME` `USER` `SHELL`
  `PWD` `TMPDIR` `LANG` と `LLM_*` / `DEVHUB_*` / `OPENCODE_*` の接頭辞は予約済みで
  登録できません。エラーメッセージに env の値は出ません。
- `sidecars` はプラットフォームが同じネットワークに起動します。例:

```json
"env": { "DATABASE_URL": "postgresql://app:devhub@db:5432/app" },
"sidecars": [
  {
    "name": "db",
    "image": "postgres:16-alpine",
    "env": { "POSTGRES_PASSWORD": "devhub", "POSTGRES_DB": "app" },
    "volumes": [{ "name": "data", "target": "/var/lib/postgresql/data" }],
    "memory": "512m",
    "cpus": 0.5
  }
]
```

サイドカーの `name` はそのワークスペース専用ネットワーク内の DNS エイリアスになります
（上の例では `db`。小文字英数字とハイフン 1〜63 文字で重複不可）。サイドカーも
`unless-stopped` で起動し、ワークスペース停止時に一緒に停止します。`env` の値は文字列・
整数・真偽値（`LLM_*` は予約済み）、`volumes` は `name`（既定 `data`）と `/` で始まる
安全な `target`（重複不可）、`memory` は 6MiB〜1TiB（例 `512m`）、`cpus` は 0.1〜64、
`pids` は 32〜1000000、`command` は空でない文字列または文字列の配列です。数値項目に
真偽値は使えません。

`template.json` の検証は全項目を一括で行い、問題は日本語のエラー一覧として
管理画面（`/admin/templates`）に表示されます。起動時・再読込時に不正なファイルや
DB 上書きは**そのテンプレートだけスキップ**され、理由は `/healthz` の
`template_errors` と `/admin/resources` に表示されます（1 ファイルの誤りでポータル全体は
止まりません）。管理画面で保存すると、ファイル由来テンプレートの `env` や未知の
トップレベルキーも保持されます。保存に失敗した場合も入力中の `sidecars` / `env` の
JSON は再表示されます。

テンプレートを変更したら `scripts/build-images.sh` で再ビルドします。イメージの ID が
変わるとポータルは次回起動時にコンテナを自動で再作成するので、同じテンプレートを
再選択した場合も新しいイメージが反映されます。テンプレート自体を別のものへ変える場合は
管理画面で選び直してください（その場でスタックが破棄され、次回起動時に再作成されます）。
volume は保持されます。

### CI / レジストリ

現時点はローカルビルドです。`template.json` の `image` を GHCR 等の参照に変えれば、
ポータルはローカルに無いイメージを pull します。CI では `base` → 各テンプレートの順に
ビルドして push してください（レジストリは未決定）。

## ローカルLLM / OpenAI互換プロキシ

管理者の「設定」画面、または `.env` で設定します。実際のアドレスは `.env` だけに置き、
リポジトリには文書用の予約アドレス（RFC 5737 の `192.0.2.0/24`）を例として載せます。
LiteLLM などの OpenAI 互換プロキシを `LLM_BASE_URL` に指定できます。

```
LLM_BASE_URL=http://192.0.2.10:8080/v1      # LiteLLM 等の OpenAI 互換（auth なしなら API キー空）
LLM_MODEL_ID=qwen3.8-flash-next-iq3_xxs     # 既定モデル（上流に送るモデルID）
LLM_MODEL_NAME=Qwen3.8 Flash Next           # 表示名
LLM_API_KEY=
LLM_CONTEXT=131072
LLM_OUTPUT=32000
LLM_TOOLS=true
LLM_REASONING=true                          # reasoning_content を返すモデル
LLM_REASONING_EFFORTS=low,medium,high       # 推論レベルの候補（空時は low,medium,high）
LLM_VISION=true                             # 画像入力を許可
LLM_MODEL_DISCOVERY=openai                  # off / openai (/models) / litellm (/v1/model/info)
LLM_LOCAL_ONLY=true                         # OpenCode 組み込みの外部プロバイダを隠す
```

### 複数モデルとプロキシのモデル自動検出

管理画面の「ローカルLLM / プロキシ（OpenAI互換）」では、モデルを複数行（モデルID・表示名・
コンテキスト長・最大出力・ツール/推論/画像の能力・推論レベル）登録し、デフォルトモデルを選択できます。
OpenCode の `/models` から `local/<モデルID>` を選べます。`.env` や API から一括指定する場合は
`LLM_MODELS` に JSON 配列を渡します（モデルごとの `tools` / `reasoning` / `reasoning_efforts` / `vision` を含む）。

推論を有効にしたモデルでは、`reasoning_efforts`（カンマ区切り・各32文字以内・最大8件）が
`opencode.json` の `capabilities.reasoning.effort` に反映されます。OpenCode はこれを variants
（例: `low` / `medium` / `high`）としてモデル選択に表示し、チャットごとに推論レベルを切り替えられます。
CLI では `opencode run --model local/<モデルID>#high ...` のように指定します。空欄時は
`low,medium,high` を使います。

`LLM_MODEL_DISCOVERY` を有効にすると、`opencode.json` の `providers.local` に OpenCode の
gateway model discovery (`discovery.format`) が入り、プロキシが公開するモデルも OpenCode の
`/models` に追加表示されます（OpenCode が約10分ごとに更新）。

- `openai`: OpenAI 互換の `<baseURL>/models` を読みます（Base URL に `/v1` を含めます）。
- `litellm`: LiteLLM の `/v1/model/info` を読み、コンテキスト長・出力上限・ツール/画像/推論の
  能力も取得します（読めないキーでは `/v1/models` にフォールバック）。
- `off`: 自動検出せず、管理画面で明示したモデルだけを表示します。

明示登録したモデルの能力・上限は検出結果より優先されます。既定は `openai`（`.env` の
`LLM_MODEL_DISCOVERY` で変更可）です。複数モデル対応は `base/configure.py` の更新を含むため、
既存環境では `scripts/build-images.sh` でイメージを再ビルドしてからワークスペースを再起動してください。

`LLM_REASONING` と `LLM_VISION` はモデルの能力に合わせて設定します。推論を無効にしたモデルには
`capabilities.reasoning = {"supported": false}` を明示します（省略すると OpenCode が推論対応と
みなして既定のレベルを表示するため）。有効にすると生成される `opencode.json` の
`capabilities` が次のようになります。

```json
"capabilities": {
  "tools": true,
  "input": ["text", "image"],
  "output": ["text"],
  "reasoning": {
    "supported": true,
    "effort": ["low", "medium", "high"]
  }
}
```

コンテナ起動時に `configure.py` が `~/.config/opencode/opencode.json` を生成し、
`@opencode/ai/providers/openai-compatible` のカスタムプロバイダ `local` として登録します。
既定モデルは `model: "local/<LLM_MODEL_ID>"`、登録モデルは `local/<モデルID>` で参照されます
（`opencode models` で確認できます）。

`LLM_LOCAL_ONLY` は既定で `true` です。有効だと `opencode.json` に
`"enabled_providers": ["local"]` が入り、OpenCode 組み込みの外部プロバイダ
（`opencode/*` など）が選べなくなります。`opencode models` は `local` プロバイダの
登録モデル（自動検出が有効ならプロキシ公開モデルも含む）だけを返します。
外部プロバイダも使いたい場合は管理画面の「ローカルLLMのみ許可」を
無効にしてください（社内 LAN 外へ出るため、運用方針とあわせて判断してください）。

`/v1/models` が返す `max_model_len` が 262144 でも、メモリ余裕を見て
`LLM_CONTEXT` は 131072 に設定しています。必要なら管理画面で変更してください。

`LLM_*` は環境変数として渡されるため、API キーはイメージや volume に書き込まれません。
`opencode run` で実チャット・bash ツール呼び出し・画像入力（赤い画像を「Red」と認識）を確認済みです。

WSL が mirrored モードなら、コンテナから社内 LAN の LLM へそのまま到達できます。
nat モードでも外向き通信は通りますが、LLM 側のファイアウォールで 172.x を許可する必要があります。

設定変更を起動中のコンテナへ即時反映するには、保存時に「起動中を再作成」を選びます
（OpenCode の接続は切れます）。停止中のワークスペースは次回起動時に自動で再作成されます。
ポータルはコンテナ構成（テンプレートイメージの ID、環境変数、ポート、メモリ/CPU/pids、
サイドカー）の指紋を `devhub.config` ラベルとしてコンテナに保持し、指紋が古い、または
無い場合は作成し直します。イメージを再ビルドした場合（`scripts/build-images.sh`）も
同じ経路で次回起動時に新しいイメージへ切り替わります。home volume と OpenCode の
セッションは保持されます。

## Git 認証

ユーザーは `/account/git`（ナビ「Git 認証」）で、ホストごとに次の認証情報を登録・更新・削除できます。

- **Personal Access Token (PAT)**: HTTPS 用。`host`（例 `github.com`。scheme・ポート・パスは付けずホスト名のみ）、任意の `username`（空なら `x-access-token`）、任意の `label`、PAT 本文。GitLab は `oauth2` などを UI のヒントに従って指定します。
- **SSH 秘密鍵**: パスフレーズなしの OpenSSH 形式のみ。保存時に公開鍵と `SHA256:...` フィンガープリントを導出して画面に表示します。公開鍵を GitHub / GitLab に登録してから使ってください。

1 ユーザーは同一ホストに PAT と SSH の両方を登録でき、上限は 20 件です。編集画面で秘密欄を空のまま保存すると既存の秘密（SSH は公開鍵も）を維持します。他ユーザーの認証情報 ID への操作は 404 です。

- **保存形式と鍵**: 秘密は Fernet で暗号化し、DB の `git_credentials.secret_enc` には暗号文のみを保存します。暗号化鍵は `/data/secrets-key`（`DEVHUB_SECRETS_KEY_FILE` で変更可、初回利用時に 32 バイトを生成して mode 0600）。バックアップ（後述）にはこの鍵も含まれますが、**鍵ファイルと DB の両方が揃わないと復号できません**。ポータルデータ volume の DB と鍵はセットで保管してください。UI・監査ログ・アプリログ・コンテナ環境変数・プロセス引数・構成指紋に平文は出ません。
- **ワークスペースへの反映**: 保存・削除時に、対象ユーザーの稼働中コンテナへ exec で即時同期します（コンテナは再作成しません）。停止中なら次回起動時に同期します。同期対象は `~/.config/git/devhub-credentials`（PAT、mode 600）、`~/.ssh/devhub_<id>_<host>`（SSH 秘密鍵、mode 600）、`~/.ssh/config` の `# >>> devhub managed >>>` ブロック、`~/.config/devhub/git/state.json`（秘密を含まない適用状態）、GitHub ホストの PAT に対する `gh auth login` です。同期に失敗しても保存自体は成功し、次回起動または次回保存時に再同期されます。
- 認証情報はユーザー単位（1 ユーザー 1 コンテナ）で管理します。**登録先ホストは commit 対象にしないでください**。`AGENTS.md` にも秘密ファイルを `cat`・ログ出力・コミットしない旨と、push / PR 作成はユーザーの依頼があるまで行わない既存方針を記載します。
- GitHub ホスト（`github.com` / `*.github.com`）に PAT を登録すると `gh` CLI が認証済みになり、ワークスペース内で `gh pr create` が使えます（`gh auth status` で確認）。`gh` は `base/Dockerfile` に固定バージョン v2.108.0・SHA256 検証で導入しています。`base` 更新後は `scripts/build-images.sh` で全イメージを再ビルドしてください。
- 監査ログには `git_credential_save` / `git_credential_delete`（ホスト名・種別のみ）を記録します。

## 共有スキル (OpenCode)

管理者が DevHub 側で共有スキルを管理し、各ユーザーは自分のアカウントで使うスキルを選べます。OpenCode はグローバル探索先 `~/.config/opencode/skills` を自動で読むため、`opencode.json` の変更は不要です。

- **管理者 (`/admin/skills`)**:
  - 新しいスキルを作成・編集・削除できます。スキル ID は 1〜64 文字の小文字英数字とハイフン（先頭・末尾は英数字、作成後は変更不可）、表示名は 80 文字以内、説明は 500 文字以内、本文は Markdown で最大 256 KiB です。`SKILL.md` の frontmatter (`name` / `description`) は保存時に自動生成されます。
  - **ZIP 取込**で、1 つのスキルディレクトリ（`SKILL.md` と任意の `scripts/`・`references/` など）をまとめて追加・更新できます。UTF-8 テキストのみ、ZIP は 2 MiB まで（展開後も 2 MiB まで）、補助ファイルは `SKILL.md` とは別に最大 64 個・1 ファイル 256 KiB・合計 1 MiB までです。スキル ID 欄が空なら ZIP 内のフォルダ名を使います（ZIP 直下に `SKILL.md` がある場合やフォルダ名がスキル ID 形式でない場合は ID 指定が必要）。同じ ID がある場合は本文と補助ファイルを ZIP の内容で置き換えます。パストラバーサル・絶対パス・バックスラッシュ・シンボリックリンク・暗号化 ZIP・バイナリ（非 UTF-8）は拒否し、`.DS_Store` などの隠しファイルと `__MACOSX` は無視します。
  - 保存・削除は、そのスキルを有効にしているユーザーの稼働中コンテナへ即時同期します（停止中は次回起動時）。監査ログには `skill_create` / `skill_update` / `skill_import_create` / `skill_import_update` / `skill_delete` を残します。
- **ユーザー (`/account/skills`)**:
  - 共有スキルの一覧から使うものをチェックボックスで選びます。新規ユーザーおよび未設定ユーザーは全スキルが既定で有効です。選択はユーザーごとに独立して DB (`user_skills`) に保存されます。
  - 保存時に稼働中コンテナへ即時同期し、停止中は次回起動時に同期します。監査ログには `skills_update`（有効数とスキル ID）を残します。
- **コンテナ内の配置**:
  - 有効なスキルを `~/.config/opencode/skills/<slug>/SKILL.md` と補助ファイルへ配置します。`scripts/*.sh` などスクリプト系拡張子（`.sh` / `.bash` / `.py` / `.js` / `.mjs` / `.cjs` / `.ts`）は実行可能 mode 0755、それ以外は 0644、ディレクトリは 0755 です。
  - 同期スクリプト `base/devhub-skills-sync.py`（コンテナ内 `/usr/local/lib/devhub/skills_sync.py`）は、`.devhub-managed` マーカーのあるディレクトリだけを置換・削除します。ユーザーがコンテナ内で自分で作ったスキルディレクトリやファイルは保持します。同じ ID の未管理ディレクトリがある場合は上書きせずエラーにします。
  - ペイロードは既存の Git 認証同期と同様に `put_archive` の一時ファイル（mode 0600）経由で渡し、argv や環境変数には出しません。
  - OpenCode は起動中でも `~/.config/opencode/skills` の変更を自動で認識します。反映されない場合は `opencode reload` または OpenCode / ワークスペースの再起動で再読み込みしてください。
- `base` イメージ更新後は `scripts/build-images.sh` で再ビルドしてください。DB はスキーマ v9 で `skills` / `skill_files` / `user_skills` テーブルを追加します（既存 DB からは起動時に自動移行）。

## アカウントとセッション

- `/account`（ナビ「アカウント」）で表示名（strip 後 1〜60 文字、制御文字禁止）とパスワードを変更できます。パスワード変更には現在のパスワード確認、10〜200 文字、現在と異なる値、確認欄との一致が必要です。
- 自分のパスワードを変更すると、操作中のセッションは新しい CSRF トークンで継続し、**同じユーザーの他のセッションはすべて失効**します。
- 管理者が `/admin/users` でパスワードをリセットした場合も、対象ユーザーの既存セッションは即時失効します（対象ユーザーは再ログインが必要）。管理者が自分自身をリセットすると `/login?expired=1` へ遷移します。
- 期限切れセッションでページを開くと `/login?expired=1` にリダイレクトされ、「セッションの有効期限が切れました」と表示されます。
- 監査アクションは `update_profile` / `change_password` / `change_password_failed` / `reset_password` で、パスワードやハッシュの値は記録しません。
- スキーマ v7 で `users.session_version` を追加しました。移行直後は既存 Cookie に `sv` がないため、全ユーザーが一度再ログインする必要があります。

## バックアップと復元

### 自動バックアップ

- 既定で有効（`backup_enabled=true`）、24 時間ごと（`backup_interval_hours=24`、1〜168 時間）、成功分を 7 件保持（`backup_keep=7`、1〜60 件）。60 秒ごとのバックグラウンドで設定を確認し、初回は起動後 1 分以内、失敗後は 60 分後に再試行します。手動実行はいつでも可能です。
- 保存先は `DEVHUB_BACKUP_DIR`（既定 `/data/backups`）。1 回のバックアップは `/data/backups/<UTC stamp>/`（例 `20261216T030000Z`、mode 700）に作ります。実行中は `<stamp>.partial` に書き、検証後に `os.replace` で確定するので、途中失敗で既存バックアップは壊れません。失敗時は `.partial` を削除し、空き容量が `DEVHUB_BACKUP_MIN_FREE_BYTES`（既定 512 MiB）未満なら開始前に中止します。
- **対象**: `portal.db`（SQLite backup API による WAL 安全なスナップショット）、`secrets-key`（存在時）、`session-secret`（存在時）、`bundles.tar.gz`（`/data/bundles` がある場合）、`devhub.managed=true` ラベル付き volume（`devhub-home-<user>` とサイドカー volume。portal データ volume 自身は除外）の `volumes/<name>.tar.gz`、各ファイルの size/sha256 を記録した `manifest.json`。
- **対象外**: `.env`、compose ファイル、テンプレート定義・リポジトリ。これらは git / ホスト側で管理してください。volume の tar 化には `DEVHUB_BACKUP_HELPER_IMAGE`（既定 `devhub/base:latest`）の一時 helper コンテナを使います。base イメージを削除しないでください。
- 管理者画面 `/admin/backups`（ナビ「バックアップ」）で、有効/無効・間隔・保持数の設定、サマリ、バックアップ一覧、**今すぐバックアップ**、個別ファイルのダウンロード（manifest に載るパスのみ）、削除ができます。監査には `backup_start` / `backup_complete` / `backup_failed` / `prune_backup` / `delete_backup` / `save_backup_settings` / `restore_volume` / `restore_portal_db` などが残ります。
- バックアップはポータルデータ volume 内にあるため、ディスク障害に備えて `/admin/backups` からダウンロードするか、ホストの別場所へコピーしてください（例）:

```powershell
wsl -d devhub -u dev -- docker run --rm --entrypoint bash -v devhub_devhub-portal-data:/portal-data:ro -v /mnt/c/DevHubBackups:/out devhub/base:latest -lc "mkdir -p /out && cp -a /portal-data/backups/. /out/"
```

### 復元

管理者専用・CSRF 必須です。復元前に manifest の sha256 とパスを検証し、改ざん・欠損があれば拒否します。

- **ユーザー volume の復元**: `/admin/backups` の「volume を復元」で対象 volume と確認チェックを入れます。対象ユーザーのコンテナが running の場合は拒否されます（先に停止）。存在しない volume は manifest のラベル付きで再作成してから、一時領域に tar を展開します。展開が成功してから既存内容と差し替え、途中で失敗した場合は元の内容を復元します。バックアップ以後の変更は失われます。
- **ポータル DB の復元**: `confirm_stamp` に stamp と完全一致する文字列を入力します。バックアップ DB の `integrity_check` とスキーマバージョン、`secrets-key` の有無（Git 認証情報があるのに鍵が無い場合は拒否）を検証し、**復元前に現行状態の自動バックアップを 1 件作成**したうえで、`portal.db` と `secrets-key` を戻し、テンプレートとスキーマを再読込します。`session-secret` は上書きしないため管理者の現在のログインは維持されます。実行中リクエストと競合し得るので、**メンテナンス時間帯に実行**してください。
- **オフライン復元手順（portal 自体が起動しない場合）**: portal を停止し、`devhub/base:latest` helper でポータルデータ volume と各 volume を直接戻します。DB と鍵はポータルデータ volume の `/portal-data/` に、volume は `/portal-data/backups/<stamp>/volumes/<volume>.tar.gz` にあります（stamp・volume 名は実際のものに置換）。

```powershell
$STAMP = "20261216T030000Z"
# 1. portal を停止
wsl -d devhub -u dev -- docker stop devhub-portal

# 2. portal.db と secrets-key を戻す（旧 DB は .before-restore に退避）
wsl -d devhub -u dev -- docker run --rm --entrypoint bash -v devhub_devhub-portal-data:/portal-data devhub/base:latest -lc "set -e; cp /portal-data/portal.db /portal-data/portal.db.before-restore 2>/dev/null || true; cp /portal-data/backups/$STAMP/portal.db /portal-data/portal.db; rm -f /portal-data/portal.db-wal /portal-data/portal.db-shm; cp /portal-data/backups/$STAMP/secrets-key /portal-data/secrets-key; chmod 600 /portal-data/portal.db /portal-data/secrets-key"

# 3. ユーザー volume を戻す（volume ごとに、中身を空にしてから展開）
wsl -d devhub -u dev -- docker run --rm --entrypoint bash -v devhub_devhub-portal-data:/portal-data:ro -v devhub-home-alice:/restore-target devhub/base:latest -lc "set -e; find /restore-target -mindepth 1 -maxdepth 1 -exec rm -rf -- {} +; tar xzf /portal-data/backups/$STAMP/volumes/devhub-home-alice.tar.gz -C /restore-target"

# 4. portal を起動
.\scripts\start-platform.ps1
```

バックアップに `secrets-key` が無い（Git 認証情報が 0 件の）バックアップでは 2 の `secrets-key` コピー行を省略し、現行の鍵を残してください。バックアップへ `session-secret` が含まれる場合も、オフライン復元では上書きせず現行を維持するのが安全です。volume を戻した後はユーザーの次回起動で通常の provision / configure が走ります。

## 監視・ヘルスチェックと通知

### ヘルスチェック `/healthz`

認証不要の `GET /healthz` は後方互換の `ok` / `docker` / `templates` を維持しつつ、次を返します（`Cache-Control: no-store`、秘密情報・ユーザー名・ファイルパスは含みません）。

```json
{
  "ok": true,
  "docker": true,
  "db": true,
  "templates": ["fastapi", "nextjs", "react-vite-fastapi"],
  "templates_ok": true,
  "template_errors": [],
  "schema_version": 8,
  "disk": {"free_bytes": 123456789, "total_bytes": 987654321, "used_percent": 42.1, "warn": false},
  "backup": {"enabled": true, "last_ok_at": "2026-12-16T03:00:00+00:00", "age_hours": 3.2, "stale": false},
  "running_workspaces": 2,
  "max_running_workspaces": 8,
  "timestamp": "2026-12-16T06:12:00+00:00",
  "uptime_seconds": 12345
}
```

- 基本は HTTP 200（判定は `ok` フィールド）。`?strict=1` のとき `ok=false` または `disk.warn` / `backup.stale` が真なら 503 を返します。
- `ok` は Docker ping・DB・テンプレート 1 件以上かつ検証エラーなし・ディスク取得可・空き容量クリティカル未満で決まります。バックアップの stale は警告扱いで `ok` は false にしません。Docker/DB 例外で 500 にはなりません。
- ディスク使用量はポータルコンテナから見たバックアップ先（無ければデータ領域）のファイルシステムのみで、個々のユーザー volume や Docker イメージ領域までは含みません。
- 管理画面の「設定」→「監視・アラート」で `disk_warn_percent`（既定 80、0〜99、0 で警告無効）、`disk_critical_free_mb`（既定 1024、0〜1048576、0 で無効）、`backup_stale_hours`（既定 36、1〜720）を変更できます。範囲外は保存時に拒否されます。
- 60 秒周期の `_health_pass` が、ディスク逼迫で `disk_low`、バックアップ未成功/停滞で `backup_stale` を **UTC 日付ごとに 1 回だけ**監査ログへ記録します（通知イベントが有効なら Webhook へ）。バックアップ失敗は `backup_failed` として記録されます。
- `/admin/resources` には既存のコンテナ表に加えて、ディスク使用量、バックアップ状態（`/admin/backups` へのリンク付き）、稼働数/上限、テンプレート数と検証エラー、スキーマバージョン、稼働時間のサマリを表示します。

### Prometheus メトリクス `/metrics`

- `.env` または環境変数に `DEVHUB_METRICS_TOKEN=<長いランダム値>` を設定したときだけ有効です。**未設定時は 404**（存在を隠す）、`Authorization: Bearer <token>` が無い・不一致は 401 を返します。公開 LAN では必ずトークンを設定し、社内の監視系からのみ取得してください。
- 出力は Prometheus text exposition（`text/plain; version=0.0.4; charset=utf-8`）。主なメトリクス: `devhub_up`, `devhub_docker_ok`, `devhub_db_ok`, `devhub_schema_version`, `devhub_disk_used_percent`, `devhub_disk_free_bytes`, `devhub_disk_total_bytes`, `devhub_running_workspaces`, `devhub_max_running_workspaces`, `devhub_templates_total`, `devhub_template_errors`, `devhub_last_backup_timestamp_seconds`, `devhub_last_backup_ok`, `devhub_backup_age_seconds`, `devhub_uptime_seconds`, `devhub_container_cpu_percent{container="..."}`, `devhub_container_mem_used_bytes{container="..."}`, `devhub_container_mem_limit_bytes{container="..."}`, `devhub_container_pids{container="..."}`。

```powershell
curl.exe -H "Authorization: Bearer <token>" http://<Windowsホスト>:8090/metrics
```

### Webhook 通知（署名・再試行・配信履歴）

管理画面「設定」の通知カードで Webhook URL・署名秘密・通知イベントを設定します。URL は `http` / `https` のみ（ホスト必須、fragment 不可、2048 文字以内、空白・制御文字不可）。秘密は `1〜512` 文字・制御文字不可で、**入力欄を空のまま保存すると既存の秘密を維持**し、「保存済みの署名秘密を削除する」チェックで削除します。GET 画面・監査ログ・アプリログ・エラー文字列に URL や秘密の値は出ません。

- **配信ペイロード**: UTF-8 JSON `{"text":"...","event":"..."}`（`ensure_ascii=False`、Slack 互換の `text` キーを維持）。`event` は `idle_stop` / `start_blocked` / `probe_down` / `disk_low` / `backup_failed` / `backup_stale` / `test` のいずれか。
- **ヘッダ**:
  - `Content-Type: application/json; charset=utf-8`
  - `User-Agent: DevHub-Notifier/1`
  - `X-DevHub-Event: <event>`
  - `X-DevHub-Delivery: <dedupe_key>`（例 `audit:123`、`probe:4:30001:...`。再試行でも同じ値）
  - `X-DevHub-Timestamp: <Unix 秒>`（試行ごとに更新）
  - `X-DevHub-Signature-256: sha256=<hex>`（秘密設定時のみ。未設定時は従来どおり署名ヘッダなし）
- **署名**: `HMAC-SHA256(key = secret の UTF-8 バイト列, message = f"{timestamp}.".encode("utf-8") + 送信した body バイト列)` の hex。受信側は**受け取った raw body バイト列そのもの**で検証し、timestamp が許容範囲（例 ±5 分）内であること、`hmac.compare_digest` を使うことを推奨します。受信側検証例:

```python
import hashlib
import hmac
import time

SECRET = "..."  # 管理画面で設定した共有秘密


def verify_devhub(headers, body: bytes, tolerance_seconds: int = 300) -> bool:
    try:
        timestamp = int(headers["X-DevHub-Timestamp"])
    except (KeyError, ValueError):
        return False
    if abs(time.time() - timestamp) > tolerance_seconds:
        return False
    expected = "sha256=" + hmac.new(
        SECRET.encode("utf-8"),
        f"{timestamp}.".encode("utf-8") + body,
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(headers.get("X-DevHub-Signature-256", ""), expected)
```

- **再試行**: 60 秒周期の `_notify_pass` が最大 10 件/パス・1 件 5 秒タイムアウトで送信します。失敗（HTTP 4xx/5xx は `http_<code>`、タイムアウトは `timeout`、接続失敗は `connection_error` などの分類文字列のみ記録）は最大 5 回まで、失敗後に 60 秒 → 300 秒 → 900 秒 → 3600 秒のバックオフで再試行し、5 回失敗で `dead` になります。成功は `sent` として再送しません。イベントを無効化するとそのイベントの `pending` 配信は削除され、30 日より古い `sent` / `dead` は定期削除されます。
- **配信履歴・再送・テスト送信**: `/admin/notifications`（ナビ「通知」）で新しい順に最大 100 件、`?status=pending|sent|dead` フィルタ、試行回数・最終エラー・次回時刻を確認できます。`dead` / `pending` は「再送」で `attempts=0` に戻し次の 60 秒パスで送信します（監査 `retry_notification`）。設定画面の**テスト送信**は `event="test"`・本文「DevHub: Webhook テスト通知」を現在の URL/秘密で同期送信し、結果を画面に表示します（監査 `test_webhook`、配信履歴には残しません）。

## プロジェクト名・スラッグ変更

- ダッシュボードの各プロジェクトの「編集」から表示名を変更できます（全プロジェクト、strip 後 1〜80 文字、制御文字禁止）。
- 追加プロジェクト（`default` 以外）はスラッグも変更できます。スラッグは `db.valid_slug`（小文字英数字とハイフン、3〜32 文字、先頭末尾は英数字）に一致し、`default` と同一ユーザーの他プロジェクトと重複不可です。
- **スラッグ変更はコンテナが running のときのみ**実行できます（停止中は「起動中に変更してください」とエラー。表示名のみの変更は停止中でも可）。アーカイブ済みプロジェクトのスラッグ変更は不可です（先に復元）。`default` のスラッグは変更できません。
- スラッグを変更すると `/home/dev/projects/<旧slug>` を `/home/dev/projects/<新slug>` へ移動し、DB の `slug` / `name`、`.devhub.json`、`AGENTS.md` を更新します。移動先が既に存在する場合は DB を変更せずエラー、DB 更新に失敗した場合はディレクトリを逆移動して補償します。ポート番号・プロジェクト ID・ポート割当・テンプレート・env・git リポジトリ・プローブ履歴は変わりません。
- **注意**: 既存の OpenCode セッションは旧パスを参照したままになるため、**新しいセッションを開き直して**ください。実行中の開発サーバーは同じポートで動き続けることが多いものの、HMR 等が不調なら再起動してください。アーカイブ時の git バンドルのファイル名はアーカイブ時の slug のまま、エクスポートのファイル名は現在の slug を使います。
- 監査ログに `rename_project` を記録します。

## テスト

Docker デーモン不要のユニット/統合テストが `tests/` にあります。Windows / WSL の両方で実行できます。

```powershell
# 初回のみ
python -m pip install -r platform/requirements-dev.txt

# 全テスト（pytest.ini で testpaths=tests / pythonpath=platform を設定済み）
pytest -q
# コンソールスクリプトが PATH に無い場合は
python -m pytest -q

# 特定ファイルだけ実行する例
pytest -q tests/test_health.py
```

- テストは一時 DB・一時テンプレート・一時 HOME を使い、実データディレクトリや Docker を触りません。時刻・ポート・ファイル permission は差し替えまたはプラットフォーム判定で固定し、`time.sleep` に依存しません。
- カバー範囲: DB 初期化・移行・FK・ポート割当（`test_db.py`）、認証・CSRF・セッション失効（`test_auth_sessions.py`）、テンプレート検証・管理 UI（`test_templates_repo.py`）、暗号化・Git 認証・同期スクリプト（`test_git_credentials.py`）、共有スキルの検証・ZIP 取込・管理/選択 UI・同期スクリプト（`test_skills.py`）、tar インポート検証（`test_import_validation.py`）、バックアップ純粋ロジック（`test_backups.py`）、ヘルスチェック・メトリクス（`test_health.py`）、署名付き Webhook のローカル HTTP サーバー検証（`test_notifications.py`）、プロジェクト改名（`test_project_rename.py`）、主要ルートのスモーク（`test_routes_smoke.py`）。
- 新しいロジックは `platform/app` の純粋関数（`secrets.py`, `git_auth.py`, `skills.py`, `backups.py`, `health.py`, `notifier.py`, `templates_repo.py` など）に切り出してテストを追加する方針です。Docker 実機が必要な確認は従来どおり WSL 上の E2E `bash scripts/smoke-test.sh` が担当します。
- CI は `.github/workflows/tests.yml` が `push` / `pull_request` で `ubuntu-latest` + Python 3.12 を使い、`pip install -r platform/requirements-dev.txt` → `python -m compileall -q platform/app base/configure.py base/devhub-git-sync.py base/devhub-skills-sync.py` → `bash -n scripts/*.sh` → `pytest -q` を実行します（Docker サービスは不使用）。
- ローカルでの構文チェックも同じコマンドで行えます:

```powershell
python -m compileall -q platform/app base/configure.py base/devhub-git-sync.py base/devhub-skills-sync.py
bash -n scripts/*.sh
```

## 運用

```bash
# ログ
wsl -d devhub -u dev -- docker logs -f devhub-portal
wsl -d devhub -u dev -- docker logs -f devhub-ws-alice

# 状態
wsl -d devhub -u dev -- docker ps -a --filter label=devhub.managed=true

# 手動で停止（通常はポータル/アイドル停止を使う）
wsl -d devhub -u dev -- docker stop devhub-ws-alice

# ヘルスチェック（?strict=1 で異常・警告時に HTTP 503）
curl.exe http://localhost:8090/healthz

# Prometheus メトリクス（DEVHUB_METRICS_TOKEN 設定時のみ）
curl.exe -H "Authorization: Bearer <token>" http://localhost:8090/metrics
```

- ユーザー削除時、home volume は既定で保持されます。管理画面の「home volume も削除」で消去できます。
- 監査ログは SQLite の `audit` テーブルに記録されます
  （`/data/portal.db`, volume `devhub_devhub-portal-data`）。
- バックアップは既定で 24 時間ごとに `/data/backups`（ポータルデータ volume 内）へ作られ、`/admin/backups` から確認・ダウンロード・復元できます。`.env` と compose ファイルは含まれないため、これらは別途管理してください。詳しくは「バックアップと復元」を参照。
- Windows 起動時に自動起動する場合は、タスクスケジューラで
  `scripts/start-platform.ps1` と（管理者として）`scripts/devhub-network.ps1` を実行します。
  mirrored モードではファイアウォール規則は保持されるため、毎回の実行は不要です
  （nat モードでは WSL IP が変わるため毎回必要）。

## セキュリティと制約

- ユーザーコンテナに Docker socket は渡していません。Compose 相当の構成は
  テンプレートの `sidecars` としてポータルだけが適用します。
- 分離は「同一 dockerd 上のコンテナ分離」です。信頼できる同僚向けの前提で、
  委託先など強い分離が必要な場合はユーザーごとの VM / rootless を検討してください。
- HTTP + ポート分けのため、OpenCode のパスワードやセッションは LAN 上で平文です。
  社内LAN限定で運用し、必要になったら Caddy 等で TLS を終端してください。
- ポータルは Docker socket を持つため、ポータルの侵害はホスト全体の侵害に相当します。
  管理者アカウントのパスワードと `.env` の管理に注意してください。
- ペアリングのサーバー側適用（ワークスペース内にワンタイムリンクを適用して `#pair=` フラグメント
  またはセッション Cookie を取得する処理）は、管理画面で宣言した公開ホスト、またはプライベート
  アドレスリテラル/`localhost` に対してだけ行います。Host ヘッダーから導いたホストには
  コードや Cookie を発行せず、ブラウザ側の手動引き継ぎページにフォールバックします
  （Host ヘッダー偽装でワンタイムトークンを外部へ流出させないため）。
- フラグメントは `#pair=<code>` / `#token=<code>`（`[A-Za-z0-9._~-]{1,512}`）の形だけを
  受け入れます。古い OpenCode 向けに転送する Cookie は `opencode_session_<公開ポート>` と
  確認した値だけで、ワークスペースが別の Cookie 名（例: ポータル自身の `session`）を返しても
  拒否します。
- ログインは CSRF トークン必須、さらにユーザー名 + クライアントIPごとに 60秒中10回まで
  （超過時は 1分待ってから再試行）。失敗は `audit` に残ります。パスワード変更・管理者リセット時は `session_version` を上げて既存セッションを失効させます。
- Git 認証情報は Fernet 暗号化して DB に保存し、暗号化鍵は `/data/secrets-key`（mode 0600）に置きます。平文は UI・監査ログ・アプリログ・コンテナ env・argv・構成指紋に出しません。鍵と DB はセットでバックアップしてください。
- 共有スキルは管理者のみ作成・ZIP 取込・削除でき、スキル ID・補助パス・frontmatter・サイズを検証します。ZIP のパストラバーサル・絶対パス・シンボリックリンク・隠しファイルを拒否し、コンテナ同期では `.devhub-managed` ディレクトリだけを置換・削除してユーザー作成分を守ります。
- バックアップディレクトリは mode 700、各ファイルは mode 600 で、ダウンロード・復元は管理者のみです。バックアップには `secrets-key` と `portal.db` が含まれるため、取り扱いはポータルデータ volume と同等にしてください。
- Webhook は秘密設定時に HMAC-SHA256 署名（`timestamp.body`）を付け、最大 5 回のバックオフ再試行後に `dead` とします。URL・秘密は画面・監査ログ・アプリログ・エラー文字列に記録しません。
- `/metrics` は `DEVHUB_METRICS_TOKEN` 未設定なら 404、トークン不一致は 401 です。設定時も LAN 内の監視系以外に公開しないでください。
- 同時起動は `MAX_RUNNING_WORKSPACES`（既定8、0で無制限。管理画面の「同時起動の上限」でも変更可）で
  強制します。上限に達すると起動だけ拒否され、起動中の一覧と経過分を画面に表示します。
  ユーザー作成・停止・削除はそのまま可能です。サイドカーはワークスペース1個として数えます。
- 同時利用の目安は 5〜8 人です（WSL 24GB / ホスト 32GB）。15人同時は
  RAM/ディスク増設、または別の Linux サーバーへの移行が必要です。
- mirrored モード + `firewall=false` の間は、WSL 内で公開しているポートが Windows
  ファイアウォールの対象外になります。公開範囲は LAN 内に限定し、本番では
  Hyper-V ファイアウォール規則に切り替えてください。
- `scripts/devhub-network.ps1` が作る規則は `-Profile Any`（Domain/Private/Public すべて）です。
  接続中のネットワーク分類が `Public` だと（`Get-NetConnectionProfile` で確認）、その LAN 上の
  誰でもプレビューポート（30000 以降）に到達できます。対策は接続先を `Private` に分類し直すこと
  （設定 → ネットワーク → このネットワーク → プライベート）。Hyper-V 規則には `RemoteAddress`
  相当の宛先制限が無いので、セグメント制限はルーター側で実施してください。
- アイドル停止は CPU 2% 未満かつネットワーク増分 4KB 未満が3回連続した場合に判定します。
  長時間のビルドやテスト中は停止しませんが、静かな待機は停止対象になります。

## トラブルシューティング

| 症状 | 確認 |
| --- | --- |
| ポータルに LAN から繋がらない | `.\scripts\devhub-network.ps1 -Check` でモードと到達性を確認。mirrored なら Hyper-V ファイアウォール規則、nat なら portproxy と WSL IP を確認 |
| 数分ごとにポータルごと止まる | WSL が idle で VM を終了させています（`wsl --list --verbose` が Stopped）。`.\scripts\install-keepalive-task.ps1` を登録するか、`.\scripts\keepalive.ps1` を手動で常駐させてください |
| プレビュー URL（30000 以降）が LAN 端末から開けない | `DevHub Workspaces` 規則が無いと Windows ファイアウォールが通信を落とします。管理者 PowerShell で `.\scripts\devhub-network.ps1`（`-PortalOnly` を付けない）を実行し、別端末から `curl.exe http://<host>:30020/` が 200 を返すことを確認してください |
| `Pairing link expired or already used` | ペアリングコードは1回限り・5分有効。ダッシュボードの「OpenCode を開く」を押し直して新しいコードを取得してください（OpenCode 2.6+ では自動で取得します） |
| OpenCode が真っ黒／骨組みだけ表示される | 古い版の OpenCode が `/server/.../session/...` 形式のURLを開いていた場合に起こります。ポータルを更新して「OpenCode を開く」を押し直し、`/?session=<id>` 形式で開くことを確認してください。ブラウザの古いタブやキャッシュが残る場合はハードリロード（Ctrl+Shift+R）。`docker exec -u dev devhub-ws-<user> opencode api GET /api/session` で `/home/dev/workspace` のセッションが見えるかも確認 |
| OpenCode の「サーバーに接続」画面が出る | サインイントークンがブラウザの localStorage に無い状態です。ダッシュボードの「OpenCode を開く」から開き直してください（`#pair=<code>` が自動で付与されます） |
| 起動が `error` になる | `docker logs devhub-ws-<user>`、ポート衝突、イメージの有無を確認 |
| 「これ以上起動できません」 | 同時起動上限に到達。管理画面のユーザー一覧の「起動中 N / 上限」を確認し、不要なワークスペースを停止するか上限を上げる |
| ペアリングリンクが作れない | コンテナ内で `opencode serve` が起動しているか、`OPENCODE_PASSWORD` が一致しているか確認 |
| OpenCode にモデルが出ない | `LLM_BASE_URL` が WSL から到達可能か、`LLM_MODEL_ID` が上流と一致するか確認 |
| `docker compose` が `.env` 無しで失敗 | `.env.example` を `.env` にコピー |
| ディスク不足 | `docker system df`、未使用イメージ/volume を整理。`C:\WSL\devhub\ext4.vhdx` の実サイズを確認 |
| ログインしたのに「セッションの有効期限が切れました」と出る | パスワード変更・管理者リセット・v7 移行でセッションが失効しています。再ログインしてください |
| Git 認証を登録したのにワークスペースで使えない | ワークスペースを起動中か確認。停止中は次回起動時に同期されます。稼働中なら保存し直すか再起動してください。`base` 再ビルド後にコンテナが再作成されたか、`gh --version` / `gh auth status` も確認 |
| 共有スキルが OpenCode に出ない | `/account/skills` で有効になっているか確認。稼働中なら保存し直すか OpenCode を再読み込み/再起動してください。`base` 再ビルド後にコンテナが再作成されたか、`~/.config/opencode/skills/<id>/SKILL.md` と `/usr/local/lib/devhub/skills_sync.py` の存在も確認 |
| バックアップが失敗する | `/admin/backups` の error を確認。`devhub/base:latest` があるか、空き容量が 512MiB 以上か、ポータルデータ volume の mount を特定できるかを確認 |
| バックアップから復元できない | manifest の sha256 検証に失敗していないか確認。ポータル DB の復元は stamp の完全一致が必要。Git 認証情報があるバックアップに `secrets-key` が無い場合は復元できません |
| `/metrics` が 404 / 401 になる | 404 は `DEVHUB_METRICS_TOKEN` 未設定、401 は `Authorization: Bearer <token>` の不一致です。`.env` 変更後は portal を再起動してください |
| テンプレートが一覧に出ない | `/healthz` の `template_errors` と `/admin/resources` の検証エラーを確認。`env` の予約名・ports の offset 0/重複などが原因です |
| スラッグを変更できない | 追加プロジェクトかつコンテナ起動中・非アーカイブで、重複しないスラッグにしてください。default は変更不可です |

## 本番前チェックリスト

PoC の既定値のままでは運用しないでください。

- [ ] `.env` の `DEVHUB_ADMIN_PASSWORD` と `SESSION_SECRET` を推測できない値に変更し、
      `docker compose -f compose.platform.yaml up -d` で再起動
- [ ] 管理画面（または `.env` の初期値）で `admin` のパスワードを変更
- [ ] `.env` の `DEVHUB_PUBLIC_HOST` に Windows ホストの IP / ホスト名を設定
      （空の場合はアクセス時の Host ヘッダを使いますが、その状態での自動ペアリングは
      プライベートIP/`localhost` 限定。ホスト名で運用するなら必ず設定してください）
- [ ] 管理者 PowerShell で `scripts/devhub-network.ps1` を実行し、LAN 端末から
      ポータルと `30000-30149` に到達できることを確認
- [ ] `.wslconfig` の `firewall=false` を外し、Hyper-V ファイアウォール規則で公開範囲を絞る
- [ ] 管理画面の「設定」でローカル LLM の URL / モデル ID を登録し、実チャットで確認
- [ ] `/admin/backups` で自動バックアップの有効・間隔・保持数と空き容量を確認し、一度手動実行して成功を確認
- [ ] バックアップの外部保管（`/admin/backups` からダウンロード、またはホストの別場所へコピー）を決め、
      `secrets-key` と `portal.db` をセットで保管する
- [ ] 必要なら `.env` で `DEVHUB_METRICS_TOKEN` を設定し、監視から `/metrics` を取得
- [ ] Webhook を使う場合は URL と署名秘密を設定し、テスト送信と受信側の署名検証を確認
- [ ] 必要なら TLS（Caddy 等）と社内 DNS を導入

## 未対応 / 次に決めること

- 長文コンテキスト（131072 tokens）での実運用確認
- CI / レジストリ（GitHub Actions + GHCR / GitLab / ACR / セルフホスト）
- TLS（Caddy 内部 CA 等）と社内 DNS
- バックアップの外部ストレージへの自動転送（現状は管理画面ダウンロードまたは手動コピー）
- Docker イメージ領域や各 volume を含むディスク使用量の計測（現状はポータルデータ領域のファイルシステムのみ）
