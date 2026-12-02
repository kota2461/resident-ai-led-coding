# 登録した検査を実行し、結果とログを台帳へ残す

ランタイム v0.4 / 更新日 2026-12-02（日本時間）

**管理側が登録したコマンドを専用runnerが実行し、その終了結果とログを確認担当が取得する**機能です。
台帳に保存済みの成果物を入力に使い、登録コマンドの版、入力のハッシュ、担当試行、終了状態をrun IDへ結び付けます。
確認項目の進捗は従来の `progress.md` / `progress.json` から読めます。

## 1. 最初に試す

リポジトリのルートで、**LinuxまたはWSLのターミナル**から実行します。
Python 3.10以上の標準ライブラリのみを使います。モデルAPIキーや追加パッケージは不要です。

```bash
python3 runtime/execution_demo.py --dispatch --out .local/dispatch-demo
```

デモは検査の登録前にdispatcherを立ち上げます。実際のHTTPサービス・SQLite・検査プロセスを使用します。検査対象は架空のJSONです。
一つのデモプログラムが別の資格情報を使って役割境界を確認するもので、AI二者が判断した記録ではありません。
サーバーは終了時に停止し、デモの資格情報を削除します。再実行には新しい空フォルダを指定してください。

| 出力 | 見るもの |
| --- | --- |
| `01-command-failed/` | 検査が終了コード2で失敗し、確認担当が差し戻した進捗 |
| `02-execution-passed/` | 終了コード0でも、二次確認前は確認済み0件 |
| `03-independently-verified/` | 対象の実物とログを取得し、所見を登録した後の確認済み1件 |
| `04-stale/` | 契約版の変更で旧合格を失効させた進捗 |
| `logs-bad/`, `logs-good/` | stdout、stderr、runの記録JSON。取得したbytesのhashを照合済み |
| `demo-results.json` | ログ未取得の合格拒否、同じrunの再処理、改版後の無効化の確認結果 |

Windowsネイティブのrunnerは子プロセスを起動する前にエラーを返します。
今回の手順では台帳サービスとrunnerを同じWSL/Linux内で起動してください。
従来の `demo.py` による成果物確認デモと台帳CLIは引き続き利用できます。

## 2. 継続して使うサービスと資格情報を作る

以下は新しい試運転環境の例です。既存台帳がある場合は `init` を繰り返さず、そのサービスを使います。
更新前にサービスを止め、データディレクトリをバックアップしてください。
v0.4はSQLiteのJSON関数 `json_extract` を利用し、初回に既存の未終了runから配送用の索引を作ります。
利用可否は、サービスと同じPythonで下記を実行し、結果が1かどうかで確認できます。

```bash
python3 -c "import sqlite3; print(sqlite3.connect(':memory:').execute(\"SELECT json_extract('1', '$')\").fetchone()[0])"
```

JSON関数のないSQLiteでも、索引作成前の台帳の従来機能は利用できます。自動配送の利用と、
索引を作成済みの台帳を開くには、この関数を利用できるSQLiteが必要です。

```bash
python3 runtime/checklist.py init --data .local/execution-ledger --admin-token-out .local/operator/admin.token
python3 runtime/checklist.py serve --data .local/execution-ledger --port 8766
```

2つ目のコマンドを動かしたまま、別のターミナルで登録します。

```bash
python3 runtime/checklist.py --token-file .local/operator/admin.token principal-add --principal implementer-a --role implementer --project execution-example --token-out .local/implementer/worker.token
python3 runtime/checklist.py --token-file .local/operator/admin.token principal-add --principal verifier-b --role verifier --project execution-example --token-out .local/verifier/worker.token
python3 runtime/checklist.py --token-file .local/operator/admin.token principal-add --principal runner-service --role runner --project execution-example --token-out .local/runner/service.token
```

runnerの資格情報は実装担当・確認担当に渡しません。権限の異なる主体として登録しても、
同じOSユーザーが全ファイルへアクセスできる配置は強制隔離ではありません。
本運用ではDB、registry、runner state、各資格情報を専用OSユーザー・ACL・VM等で分離してください。

## 3. コマンドとチェック項目を登録する

付属の生成スクリプトは、現在のPythonと `examples/check_json.py` の絶対パスとSHA-256を記録します。
このサンプル検査は、入力JSONの `empty_state` が文字列 `empty` かどうかを調べます。

```bash
python3 runtime/make_registry.py --out .local/operator/registry.json
python3 runtime/checklist.py --token-file .local/operator/admin.token command-register --registry .local/operator/registry.json --project execution-example --command-id check-json --command-revision v1 --request-id register-check-json-v1
python3 runtime/checklist.py --token-file .local/operator/admin.token request scope --json runtime/examples/execution/scope.json
python3 runtime/checklist.py --token-file .local/operator/admin.token request assign --json runtime/examples/execution/assign-implementer.json
python3 runtime/checklist.py --token-file .local/operator/admin.token request assign --json runtime/examples/execution/assign-verifier.json
```

登録は `command_id` と `command_revision` ごとに不変です。実行ファイル・引数・スクリプト・入力配置・制限を
変更した場合は新しいコマンド版を登録し、新しいscope版で該当チェックの `execution` を更新します。
古い登録やstateを削除して同じ版を再利用しません。

実際のプロジェクト用コマンドはregistryの `argv`、`pinned_files`、`input_paths`、制限値を設計して登録します。
`argv` は固定配列で、タスク本文の引数置換・shell実行・任意cwd・env指定はありません。
`pinned_files` は実行ファイルを含み、変更すると起動を止めます。1ファイル256MiBまでの通常ファイルを照合します。
依存パッケージやOS全体を固定する機能ではありません。
検査が読み取る対象は台帳の成果物で、作業中のフォルダを自動コピーする機能ではありません。

## 4. 成果物を提出し、登録検査を依頼する

```bash
python3 runtime/checklist.py --token-file .local/implementer/worker.token evidence-add --project execution-example --check check-empty-state --revision 1 --generation 1 --attempt attempt-implementer --id artifact-v1 --kind artifact --file runtime/examples/mock-output.json --request-id upload-artifact-v1
python3 runtime/checklist.py --token-file .local/implementer/worker.token request submit --json runtime/examples/execution/submit.json
python3 runtime/checklist.py --token-file .local/verifier/worker.token request run_request --json runtime/examples/execution/run-request.json
```

例の版・担当世代 `1` は新規登録時だけの値です。再割当や改版後は現在の一覧・割当応答に合わせます。
`run_request` は確認担当が行い、登録されたinput pathと、この申告のartifact IDを対応付けます。
チェックに指定されたコマンド版以外、申告に属さない成果物、任意の追加引数は受け付けません。

## 5. 検査を自動配送する

先に台帳サービス、runnerの資格情報、registry、スコープを準備します。下記のコマンドを起動しておくと、
手順4の `run_request` が届くたびに、このプロジェクト内で自分に割り当てられた登録検査を実行します。
すでに登録済みの未処理分も対象です。

```bash
python3 runtime/dispatcher.py --project execution-example \
  --token-file .local/runner/service.token --registry .local/operator/registry.json \
  --state-dir .local/runner/state
```

既定では1プロセスが1件ずつ実行し、1巡回で最大4件を扱い、5秒待って次を確認します。
巡回間隔は `--interval`、1巡回の件数は `--max-runs` で指定します。
起動確認には同じコマンドに `--once` を付けます。常駐中はCtrl+CまたはSIGTERMで受付を止め、
進行中の1件の結果を記録して終了します。再開時は同じ資格情報・registry・stateディレクトリを指定します。

各巡回の出力は1行のJSONです。`attempted` は配送を試みた件数、`recorded` は終了結果を確認できた件数です。
検査自体の合否は `runs` の `outcome`、配送の問題は `errors` と `queue_error` で確認します。
`--once` の終了0には、失敗した検査の結果を正常に台帳へ保存した場合も含みます。配送や取得のエラー時は終了2です。
原ログは手順6の `run-inspect` で取得できます。

個別のrun IDを指定して呼び出すときは次のコマンドを使います。

```bash
python3 runtime/runner.py --token-file .local/runner/service.token --registry .local/operator/registry.json --state-dir .local/runner/state --project execution-example --run run-v1
```

runnerは台帳の登録とローカルregistryの一致を確認してから実行を取得します。
入力を新しい作業ディレクトリへ配置し、ハッシュを照合して固定コマンドを起動します。
子プロセスへrunnerのトークンや親の環境全体を渡しません。
stdout/stderrを上限付きで取得し、時間・出力量超過時はPOSIXのプロセスグループを停止します。
正常終了後も、入力と登録ファイルが変わっていないことを照合します。

終了コード0は検査プロセスの観測結果であり、プロジェクトの合格ではありません。
runner CLI自身は `passed` なら終了0、記録済みのその他の実行結果なら終了1、受付・通信・実行基盤エラーなら終了2です。
対象版の有効性は返された `current` と台帳の進捗を確認してください。

## 6. 確認担当が実物・実行記録を取得して判定する

```bash
python3 runtime/checklist.py --token-file .local/verifier/worker.token inspect --project execution-example --check check-empty-state --revision 1 --generation 1 --attempt attempt-verifier --report report-v1 --out .local/verifier/artifacts-v1 --request-id inspect-artifact-v1
python3 runtime/checklist.py --token-file .local/verifier/worker.token run-inspect --project execution-example --check check-empty-state --revision 1 --generation 1 --attempt attempt-verifier --report report-v1 --run run-v1 --out .local/verifier/run-v1 --request-id inspect-run-v1
```

取得したJSON、登録された検査内容、対象版、終了状態、stdout/stderrを実際に確認します。
`run-v1.record.json` に対象とログのhash、同じフォルダに `.stdout.log` / `.stderr.log` を保存します。
新しい取得には新しい出力フォルダを使います。同じrequestの通信再送は同じIDを保持してください。
内容の異なる既存ファイルを取得処理が上書きすることはありません。

所見を自分のファイル（例 `.local/verifier/review-note.md`）へ記録してからアップロードします。

```bash
python3 runtime/checklist.py --token-file .local/verifier/worker.token evidence-add --project execution-example --check check-empty-state --revision 1 --generation 1 --attempt attempt-verifier --id note-v1 --kind review_note --file .local/verifier/review-note.md --request-id upload-note-v1
```

`runtime/examples/execution/verify.json` は成功判定の入力例です。**実際の確認結果に合わせて**
`result`、`findings`、`observed_result` を自分の作業用JSONへ記録し、`request verify --json 自分の判定.json` で送信します。
実物またはログの取得記録がない合格は拒否されます。失敗・検査不能は `fail` / `unverifiable` として理由を残せます。
`independent_rerun` のN/Aにも指定検査の成功記録が必要で、未実行・失敗をN/Aで回避できません。

## 7. 一覧と原記録を読む

```bash
python3 runtime/checklist.py --token-file .local/verifier/worker.token export --project execution-example --out .local/progress
python3 runtime/checklist.py --token-file .local/verifier/worker.token run-status --project execution-example --run run-v1
```

一覧にはrun ID、検査版、実行状態、終了コード、ログ参照、現在の版で有効かが出ます。
`run-status --out 新しいフォルダ` でもログを保存できますが、これは独立確認の取得記録を作りません。
確認担当の判定には `run-inspect` を使います。旧版のrunも閲覧用GETから調査できます。

| 実行状態 | 意味と対応 |
| --- | --- |
| `queued` / `running` | 要求済み／runner取得済み。進捗の合格件数には加算しない |
| `passed` | 終了0、ログ完全、入力・登録内容の照合成功。確認担当の判定待ち |
| `failed` | 非0終了。ログを確認し、必要な修正を新しい成果物として提出 |
| `timed_out` | 登録時間を超過。検査内容・終了状況を調べる |
| `output_limit` | 出力上限を超過。保存した部分と取得総量を区別する |
| `start_failed` / `runner_error` | 起動または実行基盤で問題。成功扱いにしない |
| `input_changed` | 検査が入力を変更・置換。結果の流用をしない（登録ファイルの変化はrunner_error） |
| `indeterminate` | 中断後など、実行結果を確定できない。実行先の状態を調べる |

## 8. 再送・中断・信頼境界

dispatcherは一巡の開始時に取得した受付順の上限まで進み、その後先頭に戻ります。
配送エラーのrunは同じプロセス内で30秒待って次の訪問時に再試行します。他のrunは先に処理できます。
台帳へ接続できない場合は待機時間を延ばします。停止・再起動時は台帳の取得記録と永続stateを照合します。

すでに取得した検査の版が変わった場合、保存済みの終了結果は旧版の履歴へ回収します。
起動前だったことが確認できれば `runner_error` と開始時刻なしを記録します。
起動をまたいで中断し結果が不明なら `indeterminate` です。取得済みrunのローカルstateが見つからない場合は、
元のstateディレクトリと稼働プロセスを確認してください。状態が一致するまで再起動を保留します。

同じrunをもう一度runnerへ渡しても、完了済みなら再起動せず台帳の結果を返します。
終了記録の送信だけが失敗した場合は、保存済みの同じ本文・request IDで再送します。
起動直前の永続記録以降で中断し、完了結果を確定できない場合は `indeterminate` として停止します。
ローカルstateが失われた取得済みrunは自動実行しません。stateやclaimを削除して再試行せず、
旧プロセスや成果物を調べてから、必要に応じて新しいrun IDで検査を依頼してください。

API上の実装担当・確認担当は、実行結果や原ログを書き込めません。専用runnerの認証でのみ受理します。
この出所の区別はrunnerとサービスを信頼する構成であり、runner資格情報を持つ主体やDB管理者の悪意まで
暗号学的に防ぐものではありません。同じOSユーザーからのファイル閲覧やネットワーク接続を封じる機能もありません。
登録コードが同じプロセスグループから離脱する場合など、OSによる隔離が必要な対象には専用の実行環境を用意します。

仕様は [RUNNER_CONTRACT.md](RUNNER_CONTRACT.md)、API基盤は [CONTRACT.md](CONTRACT.md)、
実際の確認結果は [VERIFICATION.md](VERIFICATION.md) を参照してください。
