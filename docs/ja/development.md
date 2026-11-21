# 開発ガイド

[ドキュメント一覧](../README.md) · [简体中文](../zh-CN/development.md) · [English](../en/development.md)

## リリース管理の実装

`app/releases.py` が本番概要、Tag ルールによる自動推定、MR 根拠の検証を担当し、`app/routes/releases.py` が公開 GET、管理者・CSRF 保護付き POST、および書き込み専用トークン認証の `POST /api/deployments` を提供します。マイグレーション `0003` で `git_tags`、`release_sources`、`release_plans`、`release_items`、`deployments` を追加します。稼働履歴は追記のみで、現在の本番はプロジェクト・リポジトリごとの最新レコード（またはより新しい一致 Tag）です。計画のバージョン番号で重複・古い更新を拒否し、プロジェクト書き込みロックで本番記録を直列化します。

Git 同期は branch/tag を一括公開し、失敗時は旧スナップショットを保持します。任意のローカル MR 連携はプラットフォーム記録を別途取得し、接続設定・認証変更で処理中の結果を無効化します。固定 SHA と特定 MR に一致する新鮮で完全な根拠のみマージ確認に使い、ブランチ名だけでは判断しません。完了には稼働とマージの両方が必要で、照合処理は本番履歴を変更しません。テストは `tests/test_releases.py`、`tests/test_release_tags.py`、`tests/test_releases_browser.py`、`tests/test_subtractions_and_additions.py` です。

## 1. 技術スタックと構成

Python 3.13、FastAPI、SQLAlchemy / Alembic、Jinja2、CSS / JavaScript、同梱 jQuery を使います。DB は SQLite です。Node ビルドはありません。

| パス | 役割 |
|---|---|
| `app/main.py`, `config.py`, `db.py`, `models.py` | アプリケーション工場、設定、DB、モデル |
| `app/routes/` | ログイン、公開閲覧、管理者操作の HTTP ルート |
| `app/providers/` | GitHub / GitLab API、HTTPS・URL 検証 |
| `app/git_service.py`, `git_workspace.py` | ローカル Git 実行、履歴、ファイル詳細 |
| `app/sync.py`, `jobs.py`, `scheduler.py`, `worker.py`, `server.py` | スナップショット、DB キュー、定期実行、子プロセス、単一コンテナ起動 |
| `app/relations.py`, `project_overview.py` | 関係の証拠、プロジェクト概要の一括取得 |
| `app/first_run.py`, `attention.py`, `unreleased.py` | 初期設定、「要対応」の判定、未リリースの変更 |
| `app/templates/`, `app/static/`, `app/locales/` | 画面、静的リソース、3 言語メッセージ |
| `alembic/versions/` | DB マイグレーション |
| `tests/` | 単体、規模、Chromium テスト |
| `gev`, `deploy/` | 短いコマンドの入口、唯一のデプロイ実装（Dockerfile、Compose、プロキシと CA） |
| `.agent/` | 開発用 Docker runner、サンプル、バックアップ、パッケージ検証、テストイメージ |
| `runtime/` | Git 管理外の env、CA、アクセス情報、画像、検証結果 |

変更前にルートの [AGENTS.md](../../AGENTS.md) を読んでください。

## 2. 実行ルールと準備

ホストではソース閲覧、検索、編集、読み取り専用 Git 操作だけを行います。Python、pip、pytest、マイグレーション、サーバー、整形、Git 書き込みは `bash .agent/run.sh ...` を経由します。ホストでプロジェクトコードや Docker Compose を直接実行しません。デプロイ、起動・停止、デプロイ済みイメージでのテストには `./gev`（`./gev help`）を使います。

依存関係とサービスを最短で用意するには：

```bash
./gev up
```

`.venv` は不要です。独立した開発環境は初回に別の設定、プロジェクト名、ポートを指定します。

```bash
./gev -e runtime/development.env up --project-name gev-development --port 8770
```

以後のコマンドには `-e runtime/development.env` を付けます。本番設定で開発ツールやサンプルを実行しないでください。

ソーステスト用のコンテナ専用仮想環境も作成できます。

```bash
bash .agent/run.sh python -m venv .venv
bash .agent/run.sh .venv/bin/pip install -r requirements.lock
bash .agent/run.sh .venv/bin/pip install -e . --no-deps
```

マウント先の `.venv` は Linux コンテナのプログラムを含みます。macOS ホストから直接起動しません。依存関係は `requirements.lock` に合わせ、Python を任意に更新しないでください。

## 3. 編集とホットリロード

通常の `web` はインストール済みイメージで実行します。ソースの変更を反映するには再度 `./gev up` を実行します。画面調整にはソースをマウントする `tools` を別ポートで起動できます。

```bash
./gev compose run --rm --no-deps -p 127.0.0.1:8768:8000 tools uvicorn app.main:create_app --factory --host 0.0.0.0 --port 8000 --reload
```

[http://127.0.0.1:8768](http://127.0.0.1:8768) を開き、終了は Ctrl+C です。local の DB とキャッシュを共用するので、必要なら development 設定に変更してください。Python ファイルの変更は `--reload`、テンプレート・静的ファイルはブラウザー更新で反映します。worker はビルド済みコードを使うため、同期処理の変更時は開発環境を再デプロイします。

シェルもコンテナ内で起動します。

```bash
./gev shell
```

## 4. アーキテクチャと維持する挙動

`app.server` がマイグレーション後に Web と `app.worker` を起動します。worker は同期対象を検出して SQLite にジョブを保存し、独立子プロセスを順次起動します。子プロセスはリポジトリロックを取得して Git/API を取得し、固定 OID のスナップショットを公開します。中断ジョブは DB から復旧します。SQLite は WAL と 30 秒の待機を使い、トランザクションは短く保ちます。時間超過時は子プロセスを終了し、最大 5 回試行します。書き込みロック中にネットワーク処理を行わないでください。

Git と API の更新日時は独立です。比較キャッシュは不変 OID とルールのバージョンで識別し、動く ref を解析中に混在させません。派生元候補、手動宣言、予定ターゲット、現在の到達可能性、過去 PR/MR を別々に表示します。

公開 GET は `optional_user` を使用します。プロジェクトは公開、非管理者のリポジトリアクセスは現在のプロジェクト関連付けを検証します。管理設定と新しい同期／比較要求は `require_admin`、POST は CSRF 検証を維持します。HTML フラグメント、JSON、コミット URL にも同じ確認が必要です。

`optional_user` は「閲覧にログインを必須にする」スイッチ（`app_settings` テーブルの `require_login`）も適用します。オンの場合、匿名リクエストはログインページへリダイレクトされるため、新しい公開ルートも引き続きこれに依存させてください。アカウントが一つもない場合、ホームとログインページは `/setup` へリダイレクトします。このページは `users` テーブルが空のときだけ利用でき、本番モードではセッション秘密鍵から導出したセットアップコードも検証します。「要対応」は公開済みスナップショットの行だけを読み、Git プロセスを起動しません。「未リリースの変更」は固定 OID に対してローカル Git を実行し、プロセス内でキャッシュします。

公開 GET で DB とローカル Git を読めますが、リモート取得やプラットフォームへの書き込みは開始しません。管理者の接続確認・リポジトリ検出は既存フローでプラットフォームへアクセスします。TLS、HTTPS URL 検証、出力・時間制限、キャッシュロック、ログの資格情報保護を維持してください。

フロントエンドは古いリクエストとキャンセル処理を扱い、遅い応答で新しい絞り込み結果を上書きさせません。ブランチ、コミット、絞り込み、ページ、表示密度を URL から復元します。

ローカル取得元は `app/providers/local.py` で実装し、接続・インポート・同期モデルを再利用するため新しいテーブルは不要です。ホストの `GEV_LOCAL_GIT_DIRECTORY` はマウント設定、サービスの `GEV_LOCAL_GIT_ROOT`（標準 `/data/local-git`）はアクセス範囲の制限に使います。検索・登録の両方で実パスと Git メタデータを検証します。キャッシュのコピーは file プロトコルのみ許可し、元ディレクトリを読み取り専用に保ちます。API 時刻が空でもローカル取得元は「対象外」であり、同期待ちとして扱いません。回帰テストは `tests/test_local_repositories.py`、3 言語の選択・再試行・一括登録のブラウザーテストは `tests/test_admin_experience_browser.py` にあります。

## 5. コードスタイル、i18n、依存関係

Python は 4 スペース、関数・モジュールは `snake_case`、クラスは `PascalCase`、サービスインターフェースには型注釈を使います。HTML / JavaScript は既存の 2 スペースに合わせ、provider 処理は provider 層に置きます。統一 formatter / linter は設定されていません。

`app/locales/messages.json` は中国語のメッセージを key とし、`ja` と `en` を定義します。動的値は `{name}` などの名前付きプレースホルダーを使います。テンプレートは `t(...)`、サービスエラーは `Message` を利用できます。HTML エスケープを維持し、リポジトリ名やコミットなどのユーザーデータは翻訳しません。文言変更後は i18n テストと 3 言語のレイアウトを確認します。

依存関係の変更は `pyproject.toml` と `requirements.lock` を更新し、Python 3.13 Docker で検証します。`Dockerfile` はロック済み依存関係と wheel をインストールします。テンプレート、静的リソース、メッセージを追加したらパッケージ収録設定も確認してください。

## 6. DB マイグレーション

永続化モデルの変更には Alembic migration を追加します。稼働済みの local 開発 DB で差分を生成・確認する例：

```bash
./gev compose run --rm --no-deps tools alembic revision --autogenerate -m "describe schema change"
./gev compose run --rm --no-deps migrate
./gev compose run --rm --no-deps tools alembic check
```

自動生成結果、データ変換、制約、downgrade をレビューします。`init-db` は空の非本番開発 DB 用で、本番マイグレーションの代用にはなりません。ユーザーデータがある DB で downgrade を試さず、使い捨てのテスト DB を使用してください。

## 7. テストと検証

pytest のファイル／関数は `test_*.py` / `test_*`、共通 fixture は `tests/conftest.py` です。数値によるカバレッジ基準はありません。権限、スナップショット整合性、障害復旧、操作の変更には意味のある回帰テストを追加します。

デプロイ済みイメージの依存関係とマウントしたソースで実行できます。

```bash
./gev test -q
./gev test tests/test_deploy.py tests/test_i18n.py -q
./gev compose run --rm --no-deps tools python -I .agent/check-installed.py
bash .agent/run.sh python .agent/check-docs.py
```

`test-unit.py` は引き継いだ `GEV_*` デプロイ設定を除外し、独立した単体テストへの影響を防ぎます。`.venv` があれば `bash .agent/run.sh .venv/bin/pytest -q` も利用できます。`-I` はインストール済み wheel のリソースを確認します。ソーステストだけでは代替できません。文書検証はローカルリンク、見出し、3 言語の shell コマンド一致、shell 構文を確認します。

任意の追加テストは **local** 設定で、既定アプリケーションイメージ（`./gev up`）とテストイメージを用意して実行します。

```bash
./gev compose build browser
./gev compose run --rm --no-deps -e GEV_SCALE=1 tools python -m pytest tests/test_scale.py -q -s
./gev compose run --rm -e GEV_E2E=1 browser python -m pytest tests/test_e2e.py -q
```

既定テストは SQLite の実 worker 子プロセスを検証します。規模テストは独立 SQLite で 100 リポジトリ（各 55 refs、3 コミット）を生成し、大きな履歴の性能保証にはなりません。

完全 E2E の `test_compose_public_demo_screenshots` は、明示的に初期化した local サンプル（3 リポジトリ × 55 ブランチ）と一致する `runtime/demo-access.json` の管理者情報が必要です。空の環境で隔離 fixture だけを検証する場合は `-k 'not compose_public_demo_screenshots'` を追加します。既存 DB を seed する必要はありません。画像は `runtime/screenshots/`、規模結果は `runtime/verification/` に保存します。

## 8. コミットと PR

履歴には命令形の要約を使用し、`feat:`、`fix:`、`docs:` がよく使われます。接頭辞のないコミットもあります。1 コミットの目的を絞ってください。

PR に問題、挙動変更、関連 issue、検証コマンドと結果を記載します。UI 変更には画像、設定・schema 変更にはマイグレーションと運用影響を添えます。機能やコマンド変更は中国語、日本語、英語の文書にも反映してください。`runtime/`、`.env`、DB、キャッシュ、資格情報、秘密を含む画像はコミットしません。

Git 書き込みも Docker 経由です。

```bash
bash .agent/run.sh git -c safe.directory=/workspace switch -c codex/describe-change
bash .agent/run.sh git -c safe.directory=/workspace add app tests docs
bash .agent/run.sh git -c safe.directory=/workspace commit -m "docs: describe deployment workflow"
```

読み取り専用の `git status`、`git diff`、`git log` はホストで実行できます。差分に秘密がないことを確認し、変更に必要な検証を実行してください。
