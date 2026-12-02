# 常駐AI主導コーディング 作業台帳 v0.4

共通の開発ルールに沿って、**申告と独立確認を分けたID別チェックリスト**を動かすローカル実装です。
Python 3.10以上の標準ライブラリだけで動き、pipの追加インストールやモデルAPIキーは不要です。

v0.4では、登録済みの検査を常駐プロセスから自動で実行できます。**検査コマンド・終了結果・原ログまで試す場合は
[RUNNER_README.md](RUNNER_README.md)** を参照してください。以下は既存の実物確認方式の基本手順です。

## 1. まず動きを確認する

リポジトリのルートで、Windows PowerShellから次を実行します。

```powershell
py -3 -X utf8 runtime/demo.py --out .local/demo-output
```

WSL/Linuxでは `py -3 -X utf8` を `python3` に置き換えてください。
同じ出力先を再利用せず、再実行時は `--out .local/demo-output-2` など別の空フォルダを指定します。

デモは一時的なローカルHTTPサーバーを起動し、終了時に停止します。生成物は架空の進捗です。
モデルを起動せず、外部APIにも接続しません。

| 出力フォルダ | 見るもの | 動作 |
| --- | --- | --- |
| `01-review-pending/` | `progress.md`、`progress.json` | 一次申告だけでは0/3 |
| `02-changes-requested/` | 同上 | 実物の誤りを別資格情報の確認担当が指摘。0/3 |
| `03-verified/` | 同上 | 修正した固定成果物を取得して確認。1/3 |
| `04-stale/` | 同上 | 契約版が変わり、旧合格を失効。0/3 |

`demo-results.json` に、自己承認の拒否と通知再送の重複防止の結果も残します。
起動前に見たい場合は、[実行済みの架空サンプル](examples/progress-demo.md) を参照できます。
デモは一つのプログラムが別の資格情報を使ってAPIの境界を検証するものです。
独立したAI同士の判断を実施した記録ではありません。

## 2. 自分の作業用サービスを初期化する

以下もリポジトリのルートから実行します。`.local/` はGitの保存対象外です。
本運用では、サービスのデータと各担当の作業場所・資格情報をOSの権限でも分けてください。

```powershell
py -3 -X utf8 runtime/checklist.py init --data .local/ledger-data --admin-token-out .local/operator/admin.token
py -3 -X utf8 runtime/checklist.py serve --data .local/ledger-data --port 8766
```

2つ目のコマンドは起動したままにします。別のPowerShellで担当別の資格情報を作ります。

```powershell
py -3 -X utf8 runtime/checklist.py --token-file .local/operator/admin.token principal-add --principal implementer-a --role implementer --project demo --token-out .local/implementer/worker.token
py -3 -X utf8 runtime/checklist.py --token-file .local/operator/admin.token principal-add --principal verifier-b --role verifier --project demo --token-out .local/verifier/worker.token
py -3 -X utf8 runtime/checklist.py --token-file .local/operator/admin.token principal-add --principal observer --role viewer --project demo --token-out .local/observer/reader.token
```

トークンの値は表示しません。担当へは自分の資格情報だけを渡します。
実装担当に管理者・確認担当の資格情報や台帳DBを渡す運用では、独立確認の保存境界を保護できません。
この実装はAPI上の権限を強制しますが、Windows ACL・専用OSユーザー・VM等の隔離は自動設定しません。

サーバーのバインドは `127.0.0.1` 固定です。LANやクラウドへの公開を設定だけで有効にはできません。
ブラウザから直接操作する管理画面はなく、CLIまたは個別Bearer認証のAPIを使います。

## 3. スコープと担当を登録する

`examples/scope.json` はモック・実装・検査の3項目を持つ、実行可能な**架空の登録例**です。
上位の `templates/CHECKLIST_RECORD.template.json` は説明用なので、このAPIへ送らないでください。

```powershell
py -3 -X utf8 runtime/checklist.py --token-file .local/operator/admin.token request scope --json runtime/examples/scope.json
py -3 -X utf8 runtime/checklist.py --token-file .local/operator/admin.token request assign --json runtime/examples/assign-implementer.json
py -3 -X utf8 runtime/checklist.py --token-file .local/operator/admin.token request assign --json runtime/examples/assign-verifier.json
```

自分のプロジェクトでは `project_id`、対象ID、条件、基準版、依存、寄与者、担当を変更します。
スコープや必須性の変更は管理者か `coordinator` が行い、新しいスコープ版と変更理由を記録します。
同じ確認項目を作業タスクごとに複製しません。

割当応答には `owner_generation` が返ります。以降の提出は、一覧の `check_revision` と、
現在の `owner_generation`・`attempt_id` に合わせます。登録例の値1は、新規デモの初回だけの値です。

## 4. 成果物を提出する

登録例は `empty_state` が `"empty"` のJSONをモックの受入条件として使います。
これは画面や実ロジックの完成を意味するものではありません。実装・検査の項目は別に残ります。

```powershell
py -3 -X utf8 runtime/checklist.py --token-file .local/implementer/worker.token evidence-add --project demo --check check-mock --revision 1 --generation 1 --attempt attempt-implementer-1 --id artifact-mock-v1 --kind artifact --file runtime/examples/mock-output.json --request-id upload-mock-v1
py -3 -X utf8 runtime/checklist.py --token-file .local/implementer/worker.token request submit --json runtime/examples/submit.json
```

証拠はファイルパスだけを登録せず、内容をサービスへ送って固定します。サービスがSHA-256を計算します。
一件は1MiBまで、申告は最大16件です。外部URLやサーバー内の任意ファイルを読み出すAPIはありません。
大きなプロジェクトは、条件に必要な差分・対象ファイル・固定した記録へ分けて提出してください。

## 5. 別担当が実物を確認する

```powershell
py -3 -X utf8 runtime/checklist.py --token-file .local/verifier/worker.token inspect --project demo --check check-mock --revision 1 --generation 1 --attempt attempt-verifier-1 --report report-mock-v1 --out .local/verifier/inspection --request-id inspect-mock-v1
```

取得した `.artifact` ファイルを開き、条件と照合します。表示名を保存パスとして使わないため、
提出者が名前へ `../` 等を含めても取得先の外へ書き出しません。

確認後、確認担当自身が `review-note.txt` に、期待結果・実際の結果・差異・未確認点を書きます。
それを証拠として保存してから、判定を送ります。

```powershell
py -3 -X utf8 runtime/checklist.py --token-file .local/verifier/worker.token evidence-add --project demo --check check-mock --revision 1 --generation 1 --attempt attempt-verifier-1 --id note-mock-v1 --kind review_note --file .local/verifier/review-note.txt --request-id upload-review-note-v1
py -3 -X utf8 runtime/checklist.py --token-file .local/verifier/worker.token request verify --json runtime/examples/verify.json
```

`verify.json` は合格の記入例です。実際の所見へ変更し、合格しなければ `result` を `fail`、
確認できなければ `unverifiable` にします。取得記録と確認者の所見証拠がない合格は受理しません。
取得に失敗している状態でも、理由付きの `unverifiable` は残せます。

この手順の確認方式は `artifact_inspection` です。保存された実物を誰が取得して何を判断したかを追跡します。
v0.3では `independent_rerun` を追加し、登録されたコマンドをrunnerで実行して、その結果・ログを確認できます。
方式はチェック定義に固定し、弱い方式へ切り替えて合格にできません。取得した事実から読解や誠実さまでは証明できません。

## 6. 進捗を見る・定期更新する

```powershell
py -3 -X utf8 runtime/checklist.py --token-file .local/observer/reader.token progress --project demo --markdown
py -3 -X utf8 runtime/checklist.py --token-file .local/observer/reader.token export --project demo --out .local/progress
py -3 -X utf8 runtime/checklist.py --token-file .local/observer/reader.token watch --project demo --out .local/progress --interval 5
```

`progress.md` と `progress.json` には、ID・工程、一次申告、二次判定、根拠、対象版、
止まり理由、次の対応、スコープ、取得時刻、スナップショットIDが入ります。
長い所見や多数の停止理由は一覧では省略を明示し、全文を履歴へ分けます。集計は省略前の正本から行います。
任意項目を必須項目に混ぜず、N/Aも別担当の確認が終わるまで分母から外しません。
対象必須項目が0なら100%ではなく「対象必須項目なし」です。

`watch` は台帳の定期取得です。実装ファイルの変更を自動検出したり、AIを起動したりするものではありません。
接続できないときは、最後の取得時刻を維持したまま更新未取得と表示します。
`--cycles 2` などで有限回だけ実行でき、常駐時はCtrl+Cで停止します。
書き出しは閲覧用で、手でチェックを付けても台帳は変わりません。

関連コード・契約・条件が変わったら、管理側が `revise` に新しい基準版と理由を登録します。
該当項目と推移的な依存先を再確認へ戻し、無関係な項目の合格は維持します。
未登録の作業フォルダ変更を検出したとは扱いません。

## 7. 既存の連絡帳へ通知する

サービス運用者が実行します。既存 `relay.py` のメッセージ形式は変更していません。

```powershell
py -3 -X utf8 runtime/checklist.py --token-file .local/observer/reader.token notify --project demo --relay-data .local/relay-data --to coordinator
py -3 -X utf8 runtime/relay.py --data .local/relay-data inbox --agent coordinator --project demo
```

`watch` に `--relay-data .local/relay-data --to coordinator` を追加して定期配送もできます。
通知には確定イベントへの参照だけを載せ、同じイベント・宛先への再送は増殖させません。
通知が失敗しても、台帳で受理済みの提出や判定を取り消しません。通知だけを再送できます。
通知本文や既読から合格を確定したり、同じ確認を無限に起動したりしません。

## 8. API・再送・保守

接続部の正式な項目と権限は [CONTRACT.md](CONTRACT.md) を参照してください。
`GET /health` は認証不要で、他の操作は担当別のBearer tokenを必要とします。

```powershell
py -3 -X utf8 runtime/checklist.py --token-file .local/observer/reader.token history --project demo --check check-mock
```

履歴の `has_more` がtrueなら、返された `next_after` の数値を `--after` に指定して続きを取得します。
大きな履歴を一度に応答上限へ詰め込まず、固定証拠・所見の原文をページに分けて参照します。

タイムアウトなどで書き込みの成否が不明なら、**同じ `request_id` と同じ本文**で再送します。
同じIDの内容違いは409です。古い正当な試行の提出は履歴に残り、
`accepted_current: false` のときは現行の進捗へ反映されません。
同一要求の再送では元の受付結果を返すため、`accepted_current` はその受理時点の値です。
現在も有効かは `progress` の `current` と表示状態で確認してください。
資格情報登録の成否が不明な場合は、残したtokenファイルと元のrequest IDを用い、
`principal-add --reuse-token-file --request-id ...` で再送できます。

稼働中のSQLiteファイルをクラウド同期フォルダやNASへ置かないでください。
バックアップはサービスを停止して、データディレクトリ全体を保管します。
台帳・資格情報・実プロジェクトの証拠はリポジトリへコミットしません。
証拠のサイズ・件数は制限していますが、長期運用の総容量管理や保存期限は未実装です。

## 9. 検証

```powershell
py -3 -X utf8 -m unittest discover -s runtime -p "test_*.py" -v
```

各テストは一時ディレクトリとloopback接続を使います。
実行基盤のテストはLinux/WSL上で行います。Windowsネイティブでは該当テストをskipします。
実際に実行した結果と未確認範囲は [VERIFICATION.md](VERIFICATION.md) に記録します。
