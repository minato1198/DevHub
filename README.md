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
| モデル | `local/qwen3.8-flash-next-iq3_xxs`（Qwen3.8 Flash Next, 131072 ctx / 32000 out, 推論・画像入力対応） |
| OpenCode | 各コンテナで `opencode serve --hostname 0.0.0.0 --port 4096 --service` |
| 自動ログイン | ポータルがワークスペース内で `opencode pair --url http://<host>:<port>` を適用し、発行されたセッション Cookie(`opencode_session_<port>`, 30日)をブラウザに渡して `/home/dev/workspace` のセッションへ直接リダイレクト |
| OpenCode を開く | ダッシュボードのリンクはすべて別タブで開く。「起動して開く」も OpenCode 用のタブを別に開き、このタブはダッシュボードに残る |
| 決まり事 | 起動ごとに `/home/dev/workspace/AGENTS.md` の DevHub ブロックを書き換え、公開プレビューURL・`0.0.0.0` バインド・コンテナ内完結・コミット規則をエージェントに伝える(ブロックの外はユーザー編集可) |
| Git | ワークスペースは `git init -b main` 済みで、コミット身元は `<user>@devhub.local`。エージェントが自分でコミットできる |
| セッション | 未使用のワークスペースセッションがあれば再利用、無ければ `DevHub` タイトルで新規作成。直接URLは `/server/<base64url(origin)>/session/<id>` |
| ポート | 1ユーザー10個。`30000 + (slot-1)*10` から。offset 0 が OpenCode |
| 永続化 | `devhub-home-<user>` を `/home/dev` にマウント。プロジェクトは `/home/dev/workspace` |
| 制限 | 2.5GB RAM / 1.5 CPU / pids 1024（`.env` で変更可） |
| アイドル停止 | CPU とネットワークが3分連続で静止し、かつ最終利用から `IDLE_MINUTES` 経過で停止 |
| 設定反映 | 構成の指紋（`devhub.config` ラベル）が変わったコンテナは次回起動時に自動再作成 |
| 同時起動 | 既定8個まで（`MAX_RUNNING_WORKSPACES`、0で無制限）。超過時は起動を拒否 |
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

## 使い方

1. ユーザーはポータルにログインする。
2. 「起動して開く」を押す。コンテナ作成 → OpenCode 起動待ち → 自動ログイン後、
   `/home/dev/workspace` の新しいセッションがそのまま開く。
3. OpenCode のチャットからコード編集・ターミナル実行・テスト実行を依頼する。
4. `make api` / `make web` / `npm run dev` などで開発サーバーを起動し、
   ポータルに表示されるプレビュー URL を開く。
5. 作業内容は `/home/dev` の volume に残る。コンテナを停止・再作成しても保持される。

ペアリングはブラウザ側では完結しません。ポータルがワークスペース内でワンタイムリンクを適用し、
発行された `opencode_session_<port>` Cookie(30日)をレスポンスに載せてセッションURLへ
リダイレクトするため、手動でペアリング画面を出す必要はありません。リダイレクトが失敗した場合は
引き継ぎページの「セッションを開く」→ だめなら「ペアリングリンクを開く」の順で再試行してください
（OpenCode のセッション自体は30日保持）。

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

- `offset` はユーザーのベースポートからの加算値です。`offset: 0` は OpenCode 用に予約され、
  未指定なら自動で追加されます。
- `env` はメインコンテナへ渡す追加環境変数です。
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
（上の例では `db`）。サイドカーも `unless-stopped` で起動し、ワークスペース停止時に一緒に停止します。

テンプレートを変更したら `scripts/build-images.sh` で再ビルドします。イメージの ID が
変わるとポータルは次回起動時にコンテナを自動で再作成するので、同じテンプレートを
再選択した場合も新しいイメージが反映されます。テンプレート自体を別のものへ変える場合は
管理画面で選び直してください（その場でスタックが破棄され、次回起動時に再作成されます）。
volume は保持されます。

### CI / レジストリ

現時点はローカルビルドです。`template.json` の `image` を GHCR 等の参照に変えれば、
ポータルはローカルに無いイメージを pull します。CI では `base` → 各テンプレートの順に
ビルドして push してください（レジストリは未決定）。

## ローカルLLM

管理者の「設定」画面、または `.env` で設定します。実際のアドレスは `.env` だけに置き、
リポジトリには文書用の予約アドレス（RFC 5737 の `192.0.2.0/24`）を例として載せます。

```
LLM_BASE_URL=http://192.0.2.10:8080/v1      # OpenAI 互換（auth なし）
LLM_MODEL_ID=qwen3.8-flash-next-iq3_xxs     # 上流に送るモデルID
LLM_MODEL_NAME=Qwen3.8 Flash Next           # 画面表示名
LLM_API_KEY=
LLM_CONTEXT=131072
LLM_OUTPUT=32000
LLM_TOOLS=true
LLM_REASONING=true                          # reasoning_content を返すモデル
LLM_VISION=true                             # 画像入力を許可
LLM_LOCAL_ONLY=true                         # OpenCode 組み込みの外部プロバイダを隠す
```

`LLM_REASONING` と `LLM_VISION` はモデルの能力に合わせて設定します。有効にすると
生成される `opencode.json` の `capabilities` が次のようになります。

```json
"capabilities": {
  "tools": true,
  "input": ["text", "image"],
  "output": ["text"],
  "reasoning": { "supported": true }
}
```

コンテナ起動時に `configure.py` が `~/.config/opencode/opencode.json` を生成し、
`@opencode/ai/providers/openai-compatible` のカスタムプロバイダ `local` として登録します。
モデルは `local/<LLM_MODEL_ID>` で参照されます（`opencode models` で確認できます）。

`LLM_LOCAL_ONLY` は既定で `true` です。有効だと `opencode.json` に
`"enabled_providers": ["local"]` が入り、OpenCode 組み込みの外部プロバイダ
（`opencode/*` など）が選べなくなります。`opencode models` は `local/<LLM_MODEL_ID>`
だけを返します。外部プロバイダも使いたい場合は管理画面の「ローカルLLMのみ許可」を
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

## 運用

```bash
# ログ
wsl -d devhub -u dev -- docker logs -f devhub-portal
wsl -d devhub -u dev -- docker logs -f devhub-ws-alice

# 状態
wsl -d devhub -u dev -- docker ps -a --filter label=devhub.managed=true

# 手動で停止（通常はポータル/アイドル停止を使う）
wsl -d devhub -u dev -- docker stop devhub-ws-alice

# volume のバックアップ
wsl -d devhub -u dev -- docker run --rm -v devhub-home-alice:/src -v /tmp:/backup \
  alpine tar czf /backup/alice.tgz -C /src .
```

- ユーザー削除時、home volume は既定で保持されます。管理画面の「home volume も削除」で消去できます。
- 監査ログは SQLite の `audit` テーブルに記録されます
  （`/data/portal.db`, volume `devhub_devhub-portal-data`）。
- ポータルのバックアップは `devhub_devhub-portal-data` volume を保存してください。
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
- ペアリングのサーバー側適用（ワークスペース内にワンタイムリンクを適用してセッション
  Cookie を受け取る処理）は、管理画面で宣言した公開ホスト、またはプライベートアドレス
  リテラル/`localhost` に対してだけ行います。Host ヘッダーから導いたホストには Cookie を
  発行せず、ブラウザ側の手動引き継ぎページにフォールバックします（Host ヘッダー偽装で
  ワンタイムトークンを外部へ流出させないため）。
- 引き継ぎでブラウザに渡す Cookie は `opencode_session_<公開ポート>` と確認した値だけです。
  ワークスペースが別の Cookie 名（例: ポータル自身の `session`）を返しても拒否します。
- ログインは CSRF トークン必須、さらにユーザー名 + クライアントIPごとに 60秒中10回まで
  （超過時は 1分待ってから再試行）。失敗は `audit` に残ります。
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
| `Pairing link expired or already used` | ペアリングリンクは1回限り・5分有効。ダッシュボードで「起動」（または「再起動」）を押して新しいリンクを取得してください |
| OpenCode は開くがセッションが動かない | 引き継ぎページの「セッションを開く」URLが `/server/<base64url(origin)>/session/<id>` になっているか確認。`docker exec -u dev devhub-ws-<user> opencode api GET /api/session` で `/home/dev/workspace` のセッション一覧が見えるか |
| OpenCode を開くとブラウザのログインダイアログが一瞬出て消える | OpenCode の API は Basic 認証(`401` + `WWW-Authenticate: Basic realm="Secure Area"`)。セッション Cookie が無い状態で OpenCode のページが起動するとブラウザが認証ボックスを出し、アプリの再試行で閉じます。ポータルは Cookie を先に渡すため、出る場合は Cookie が破棄された直後(コンテナ再作成後や別ブラウザ)です。「OpenCode を開く」を押し直してください |
| 起動が `error` になる | `docker logs devhub-ws-<user>`、ポート衝突、イメージの有無を確認 |
| 「これ以上起動できません」 | 同時起動上限に到達。管理画面のユーザー一覧の「起動中 N / 上限」を確認し、不要なワークスペースを停止するか上限を上げる |
| ペアリングリンクが作れない | コンテナ内で `opencode serve` が起動しているか、`OPENCODE_PASSWORD` が一致しているか確認 |
| OpenCode にモデルが出ない | `LLM_BASE_URL` が WSL から到達可能か、`LLM_MODEL_ID` が上流と一致するか確認 |
| `docker compose` が `.env` 無しで失敗 | `.env.example` を `.env` にコピー |
| ディスク不足 | `docker system df`、未使用イメージ/volume を整理。`C:\WSL\devhub\ext4.vhdx` の実サイズを確認 |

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
- [ ] `devhub_devhub-portal-data` と各 home volume のバックアップ方法を決める
- [ ] 必要なら TLS（Caddy 等）と社内 DNS を導入

## 未対応 / 次に決めること

- 長文コンテキスト（131072 tokens）での実運用確認
- CI / レジストリ（GitHub Actions + GHCR / GitLab / ACR / セルフホスト）
- Git/PR 認証（個人 PAT / SSH キーの配布方法）
- TLS（Caddy 内部 CA 等）と社内 DNS
- 監視・バックアップ
