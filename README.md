# GitLab Docs Navigator

GitLab のグループ、サブグループ、リポジトリに分散した Markdown 文書を収集し、階層表示と全文検索を行う FastAPI 製 Web アプリです。

## 起動

`.env.example` を `.env` にコピーし、接続先を編集します。

```powershell
Copy-Item .env.example .env
# .env の GITLAB_URL、GITLAB_GROUP、必要に応じて GITLAB_TOKEN を編集
python -m pip install -r requirements.txt
python app.py
```

起動時にプロジェクト直下の `.env` が自動で読み込まれます。OS 側ですでに設定されている環境変数は `.env` より優先されます。ブラウザで <http://localhost:8000> を開きます。環境変数を設定しない場合は、組み込みのデモ文書が表示されます。

### 環境変数

| 変数 | 既定値 | 説明 |
|---|---|---|
| `GITLAB_URL` | なし | GitLab の URL |
| `GITLAB_TOKEN` | なし | 任意。非公開文書では `read_api` / `read_repository` 権限のアクセストークン |
| `GITLAB_GROUP` | なし | ルートグループの ID またはフルパス |
| `GITLAB_LINK_BRANCH` | `main` | 「GitLabで開く」ボタンのブランチ。`main` または `draft` |
| `DOC_EXTENSIONS` | `.md,.mdx,.txt,.rst,.adoc` | 収集対象の拡張子 |
| `DOC_MAX_BYTES` | `1000000` | 文書 1 ファイルの最大サイズ |
| `CACHE_TTL_SECONDS` | `300` | GitLab データのキャッシュ秒数 |
| `CACHE_DIR` | `.cache` | 再起動後も再利用するGitLab取得結果の保存先 |
| `PORT` | `8000` | 待受ポート |

公開グループと公開リポジトリだけを扱う場合、トークンは不要です。指定したトークンはサーバー内だけで使われ、ブラウザには送信されません。画面右上で `main` / `draft` ブランチを切り替え、「強制取得」で表示中のブランチのキャッシュを更新できます。

GitLabから取得した文書は `CACHE_DIR` に保存され、`CACHE_TTL_SECONDS` の期間はプロセス再起動後も再利用されます。変換済みHTMLも内容のハッシュ単位でブラウザに保存され、文書が変わらない限り再変換されません。「強制取得」はサーバー側キャッシュを使わずGitLabから取得します。

## API

- `GET /api/tree` — グループ、プロジェクト、文書の階層
- `GET /api/doc?id=...` — 文書本文
- `GET /api/search?q=...` — タイトル、パス、本文を検索
- `POST /api/refresh?branch=main|draft` — 指定ブランチを GitLab から強制再取得
- `GET /api/health` — 稼働状態

FastAPI が生成する API ドキュメントは <http://localhost:8000/docs> で確認できます。

## テスト

```powershell
python -m pip install -r requirements-dev.txt
python -m unittest discover -s tests
# Node.js 18 以降が利用できる場合
node --test tests/test_markdown_links.js
```

## SMB 共有の PDF・PowerPoint

Markdown の `file://fileserver/documents/report.pdf` や UNC パス
`\\fileserver\documents\slides.pptx` を開くと、ナビゲーターが共有からファイルを読み取って配信します。
PDF はブラウザ内表示、`.ppt` と `.pptx` はダウンロードとして返します。
名前に空白がある場合は `[資料](<file://fileserver/documents/会議 資料.pdf>)` の形式も使えます。

サーバーの `.env` または環境変数で、リンクに書かれる小文字の `サーバー名/共有名` を配信元の絶対パスに割り当てます。

```dotenv
# Linux・OpenShift の例。共有をこのディレクトリに読み取り専用でマウントする
DOC_SMB_SHARES={"fileserver/documents":"/mnt/documents"}
# Windows の例。JSON ではバックスラッシュをエスケープする
# DOC_SMB_SHARES={"fileserver/documents":"\\\\fileserver\\documents"}
```

サーバープロセスに読み取り権限を付与してください。OpenShift では Pod からマウント先を読み取れるようにします。
本番の HTTPS はナビゲーターの既存の Route やリバースプロキシで終端できます。
配信 API は利用者ごとの閲覧権限を確認しないため、ナビゲーターにアクセスできる全員に公開できる共有だけを登録してください。
共有の内容を変更できるユーザーも信頼できる管理者・運用担当者に限定してください。設定が空の場合、配信 API は 404 を返します。

## Azure Red Hat OpenShift

ARO 用のコンテナ定義とマニフェストは、`Dockerfile` と
`deploy/aro.yaml` にあります。

1. `deploy/aro.yaml` の `GITLAB_URL`、`GITLAB_GROUP`、`YOUR_ACR` を環境に合わせて変更します。
2. 対象の OpenShift プロジェクトで ACR Pull Secret を作成します。非公開文書を取得する場合だけ、GitLab トークンの Secret も作成します。

```powershell
oc create secret docker-registry acr-pull-secret `
  --docker-server="<ACR name>.azurecr.io" `
  --docker-username="<ACR username>" `
  --docker-password="<ACR password>" `
  --docker-email="unused@example.com"
```

3. ACR でイメージをビルドし、マニフェストを適用します。

```powershell
az acr build `
  --registry "<ACR name>" `
  --image "docsviewer:1.0.0" `
  .

oc apply -f deploy/aro.yaml
oc rollout status deployment/docsviewer
oc get route docsviewer
```

非公開文書を取得する場合は、追加で次の Secret を作成します。

```powershell
oc create secret generic docsviewer-gitlab `
  --from-literal=GITLAB_TOKEN="<GitLab token>"
```

GitLab トークンをソースコードやマニフェストへ直接記載しないでください。
