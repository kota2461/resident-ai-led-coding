# 登録検査ランタイム v0.6.0 接続契約

設計ID `SPEC-RUNNER-001`。既存 v0.2 の台帳・HTTP・独立確認を拡張する。
登録された検査をローカルで実行し、実物・登録版・担当試行・終了結果・ログを同じ run に固定する。
終了0は実行結果であり、独立した二次確認の合格を自動登録しない。

## 所有するファイル

- ledger 担当: `ledger.py`, `test_runs.py`（台帳の専用回帰）。
- runner 担当: `runner.py`, `execution_contract.py`, `test_runner.py`。
- root: `checklist.py`, 接続デモ、HTTP結合検査、文書、Git保存。
- reviewer: 読み取り専用レビュー。共有契約の変更はrootへ連絡する。

## 不変の登録内容

`command_register` は admin のみ。project / command ID / command revision ごとに不変登録する。
runner は admin が登録した専用 `runner` ロールの主体で、implementer/verifier と資格情報を共有しない。

payload は `request_id, project_id, command_id, command_revision, runner_principal_id, manifest`。
manifest は以下のフィールドだけを持つ。

```json
{
  "argv": ["/absolute/python", "-I", "-B", "/protected/check.py", "input/result.json"],
  "input_paths": ["input/result.json"],
  "pinned_files": [{"path": "/absolute/python", "sha256": "64 lowercase hex characters"},
                   {"path": "/protected/check.py", "sha256": "64 lowercase hex characters"}],
  "timeout_seconds": 30,
  "max_output_bytes": 65536
}
```

argv は固定文字列配列。shell を使わず、要求の値を argv/cwd/env に展開しない。
argv[0] は絶対パス、実行ファイルを含む pinned_files の内容を実行直前に照合する。
argv[1:] に単体で絶対パス形式の引数が含まれる場合はすべて `pinned_files` への登録を必須とする
（`--flag=/abs/path` のような結合オプション形式や非ファイル文字列の自動判定は行わないため、絶対パスを渡す場合は独立引数と `pinned_files` 登録を組み合わせる）。
input_paths は重複・親子衝突のない、安全な相対ファイルパス（最大16件）。
timeout は1〜3600秒、出力上限は各streamあたり1〜262144 bytes。
pinned fileはrunnerで1ファイル256MiBまで。通常ファイルのみ照合し、取得時のサイズを越えて読み続けない。
環境変数・任意cwd・追加引数・外部URLの入力項目は設けない。

`execution_contract.validate_manifest(value) -> dict` は純粋な形式検査と正規化を行い、
`manifest_digest(value) -> str` は正規化JSON（UTF-8、sort_keys=True、separators=(",", ":")、
ensure_ascii=False）のSHA-256を返す。形式エラーは `RunContractError`。
この共通モジュールは台帳DB、ファイル、ネットワークを読み書きしない。

## チェック定義

method に `independent_rerun` を追加する。この場合のみ、
`execution: {command_id, command_revision}` を必須とする。
`artifact_inspection` の既存定義は変更不要で、execution は付けない。
新方式の登録には該当projectでのcommand登録が必要。
verify の method は定義の method と一致しなければならない。

## 更新API

すべて `request_id` を持つ。`target` は既存の
`project_id, check_id, check_revision, owner_generation, attempt_id`。

| operation | payload（request_id以外） | 主体 |
| --- | --- | --- |
| command_register | 上記 | admin |
| run_request | target, report_id, run_id, command_id, command_revision, input_bindings | 現行verifier |
| run_claim | project_id, check_id, run_id, claim_id | 登録runner |
| run_finish | project_id, check_id, run_id, claim_id, outcome, exit_code, started_at, finished_at, duration_ms, environment, stdout_base64, stderr_base64, stdout_bytes, stderr_bytes, stdout_truncated, stderr_truncated, inputs_unchanged, error | 同じclaimのrunner |
| run_inspect | target, report_id, run_id | 割当verifier |

input_bindings は `{登録input_path: 当該reportのartifact_id}`。登録path集合と完全一致し、
同一証拠を重複配置しない。入力のID・SHA-256・サイズ・実装/確認両担当・版・コマンドdigestをサーバーが固定する。
run_claim は単一のrunner/claimを原子的に固定し、manifest と `inputs` 配列を返す。
inputs の各要素は `path, evidence_id, sha256, size, content_base64`。
同じrequestの再送は同じ応答。別のclaim・別内容での再取得/再確定は拒否する。
runのIDはproject内で一意。現在の対象版でないrunは新しくclaimしない。

run_finish の outcome は `passed, failed, timed_out, output_limit, start_failed,
input_changed, runner_error, indeterminate`。
exit_code は整数またはnull、started_at はUTC ISO文字列またはnull、finished_at はUTC ISO文字列。
duration_ms は非負整数。environment は `os, python, runner_version` の文字列だけ。
error は秘密を含まない説明（空文字可）。bytes は取得したstream総量、切詰めと保存量を区別する。
passed は exit_code=0、入力の内容不変、両ログが完全な場合のみ。
サーバーがログをdecodeし、保存内容のSHA-256とサイズを計算する。
原記録はrunnerだけが送信でき、台帳への受理時刻と実行側の時刻を分ける。
実行中に対象版・申告・担当が変わっても終了記録は履歴に残し、現行合格の根拠にはしない。

## 読み取りと二次確認

### 常駐配送（v0.4 / v0.5.0 改善）

`GET /v1/dispatch-queue?project_id=...&after=0&limit=25` は認証済みrunner専用の読み取り操作。
project、runnerの主体とセッションを照合し、該当する検査について受付順に返す。
各行は `run_id, check_id, command_id, command_revision, sequence, state`。未取得は `queued`、
自分がすでに取得し終了を確定していないrunは `claimed`。旧版の取得済みrunも結果回収の対象になる。
v0.5.0 では改版・担当交代・新申告により未取得のまま失効した run を `dispatch_supersede` トリガーで `dispatch_pending` から自動除去し、空ページの蓄積を防ぐ（既存の `_superseded_run` 検査も安全網として維持）。
利用者向け進捗は既存のprogress APIで取得する。

ページのキーは `project_id, runner_principal_id, items, next_after, has_more, scan_through`。
`after` は非負の符号付き64ビット整数、`limit` は1〜100。対象外の行を飛ばすため、itemsが空でも
has_moreがtrueならnext_afterへ進む。scan_throughはこのrunnerに対応する未終了の候補の最大sequenceで、空なら0。
dispatcherは一巡の上限を固定し、各巡回で最大8ページ、既定4件の配送を試みる。
継続実行では巡回をまたいで位置を引き継ぐ。`--once` はそのプロセスでの最初の巡回のみ実行する。

一覧の取得後は既存のrun_onceを通し、台帳の単一claimとローカルのrunごとのロックで起動を制御する。
子の起動直前にも現行版を照合する。照合後に版が変わった場合の結果は元のrunに結び付き、最新の有効性は台帳が判定する。
Ctrl+C・SIGTERMは次の受付を止め、進行中の実行と終了記録の処理を待つ。

### runの原記録

`Ledger.run(token, project_id, run_id)` / `GET /v1/runs?project_id=...&run_id=...`
は当該projectの閲覧権限でrunの要求・claim・結果・ログを取得する（取得だけで確認済みにならない）。
run_inspect は現在の確認担当による取得記録を保存し、同じ実行結果・ログを返す。
ログ表現は `stdout` / `stderr` に `content_base64, sha256, size, total_bytes, truncated`。
読み取りの共通表現は `run_id, request, claim, result, current, stale_reasons`。
result がある場合はログが `result.stdout` / `result.stderr` に入る。

verify は任意の `run_id` を追加する。independent_rerun のpass/N/Aには、
同一現行report・版・確認試行に対する最新runのpassed結果、自分のrun_inspect取得記録、
既存のartifact inspect取得記録、自分のreview_noteがすべて必要。
未実行・失敗・結果不明をN/Aで回避しない。fail/unverifiableは未取得でも理由を残せる。
古いrunを最新runの成功として流用しない。新runの要求で旧runを根拠にした合格を現行表示に残さない。
一覧はrun ID、登録版、状態、終了コード、ログhash/参照、現在有効かを表示し、ログ本文を載せない。
履歴・イベントは既存のページ送りと容量上限を維持する。

## runnerの運用境界

registry JSON は `schema_version:1, commands:[{project_id, command_id, command_revision,
runner_principal_id, manifest}]`。台帳の登録digestとローカル登録内容が一致するものだけを実行する。
runner CLI はURL・専用token-file・registry・state-dir・project・runを指定して1件実行する。
状態ファイルを起動前に排他的・永続的に確保する。同一run再処理時に子を再起動しない。
完成した記録の送信再開は同じrequest_idと本文で行う。起動済みか不明なら自動再実行せず
indeterminateを記録する。失われたローカルstateを自動再作成して既claim済みrunを再実行しない。
入力は台帳から取得したbytesを新しい作業ディレクトリへ配置し、ハッシュを照合する。
子へtoken・registry・stateパスを引数や環境として渡さない。親の環境全体を継承しない。
stdout/stderrは上限付き取得、時間/出力超過は停止し、完全な成功として扱わない。
実行中の壁時計巻き戻り（NTP等）に対して `finished_at` を `started_at` 以上へクランプし、
子プロセスが作業ディレクトリの権限を変更した場合でも後始末失敗で結果記録を失わないよう保護する。
POSIXではプロセスグループを停止する。Windowsネイティブのrunnerは起動前に拒否する。
OSで保証できない子孫停止/隔離を保証したと表示しない。
これはOS/VMサンドボックスや通信遮断の実装ではない。同じOSユーザーの任意コードから
DB・他担当tokenを保護する設定は運用環境側で行う。モデルAPI・自律的なAI起動は今回の範囲外。
