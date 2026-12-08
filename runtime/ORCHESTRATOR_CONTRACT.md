# 非AI進行オーケストレーター v0.8.3 設計契約（プロトタイプ）

設計ID: `SPEC-ORCH-001` / 実装: `runtime/orchestrator.py` / デモ: `runtime/orchestrator_demo.py`

## 1. 目的と位置づけ

同時に稼働できる AI エージェント枠が **1〜2 枠** しかない環境でも、品質境界（一次申告と独立した二次確認、非停止のユーザー質問キュー）を崩さずに開発を進行させるための **非 AI（決定論的）進行オーケストレーター** である。

- 監視・優先度計算・担当割当・起動制御に LLM を使わず、Python 3.10+ 標準ライブラリのみで動作する。
- 貴重な AI 枠を「実装（`implementer`）」と「独立確認（`verifier`）」の実行セッションだけに集中させる。
- 検査の自動実行は既存の `dispatcher.py` / `runner.py` に委ね、確認 AI が検査実行待ちで枠を浪費しないよう制御する。

## 2. 2つのスケジューリングモード

### 2.1 `time_slice`（1枠向け・時分割ローテーション）

利用可能なエージェント枠が 1 つだけでも、**完全なセッション分離＋別プリンシパル（別トークン）** で二重確認を成立させる。

1. `implement` フェーズで、実装対象チェック（`changes_requested` / `stale` / `not_started` / `in_progress`）を最大 `batch_limit` 件まで順次起動する。
2. 1 セッション終了ごとにプロセスを終了し、会話コンテキストを完全に破棄する。
3. `batch_limit` 件に達するか実装対象が尽きたら `verify` フェーズへ切り替え、`verifier` 用の別トークンで新規セッションを起動し、`review_pending` を最大 `batch_limit` 件まで確認する。

### 2.2 `cross_review`（2枠向け・たすき掛けクロスレビュー）

2 つ以上のエージェント枠（例：`agent-a`, `agent-b`）がある場合、専任レビュアーで枠を固定せず、**双方が実装しつつ相手の成果物をクロス確認する**。

- 確認タスク（`review_pending`）を優先処理し、対象チェックの実装主体（`self_report.principal_id` および `contributors`）が属するワーカー枠とは **別のワーカー枠の `verifier` プリンシパル** を自動選択して割り当てる。
- 同一ワーカーに実装・確認の役割を割り当てる場合も、台帳上の `implementer` / `verifier` プリンシパルとトークンは分離し、`contributors` 制約を厳守する。

## 3. 優先順位と非停止進行ルール

1. **依存グラフの上流優先**: 推移的な下流依存数（このチェックの完了を待つ項目数）が多いチェックを優先する。
2. **ユーザー質問・ブロッカーの自動回避**:
   - `user_question_blocking` タグ、`blockers`、または `dependency_blockers` を持つチェックは起動候補から除外し、依存のない他チェックを止めずに進める。
   - 実行可能なチェックが 0 件で未回答のユーザー質問（`questions_summary.open > 0`）がある場合は、`status: "waiting_for_user"` と未回答質問 ID 一覧を出力し、AI プロセスを起動せず待機する。
3. **`independent_rerun` の検査待ち回避**:
   - `method == "independent_rerun"` かつ `execution.current == true` で `execution.state` が `"queued"` / `"running"` の場合は、`dispatcher` / `runner` の終了を待ち、確認担当 AI を起動しない。
   - 現行の提出に対応する検査依頼がまだない場合（旧版の依頼だけがある場合を含む）は、確認担当を起動して `run_request` を依頼させる。
   - `execution.state == "passed"` または失敗確定（`failed` 等）の場合は、確認担当を起動して `inspect` / `run_inspect` → `verify`（合格または差し戻し）を行わせる。

## 4. 設定ファイル契約（`orchestrator-config.json`）

```json
{
  "schema_version": 1,
  "project_id": "demo",
  "url": "http://127.0.0.1:8766",
  "mode": "time_slice",
  "batch_limit": 2,
  "coordinator_token_file": "/abs/path/coordinator.token",
  "workers": [
    {
      "worker_id": "agent-a",
      "implementer": {
        "principal_id": "impl-a",
        "token_file": "/abs/path/impl-a.token",
        "argv": ["/usr/bin/python3", "/abs/path/adapter.py", "--role", "implementer"],
        "timeout_seconds": 300
      },
      "verifier": {
        "principal_id": "verify-a",
        "token_file": "/abs/path/verify-a.token",
        "argv": ["/usr/bin/python3", "/abs/path/adapter.py", "--role", "verifier"],
        "timeout_seconds": 300
      }
    }
  ]
}
```

- `argv` は固定配列（`argv[0]` は絶対パス）。`shell=False` で起動し、台帳上のテキスト（チェック説明・所見・質問本文等）をシェル引数へ展開しない。
- `workers` は 1〜16 件。各ワーカーは `implementer` / `verifier` の片方または両方を持てる（プロジェクト全体で少なくとも 1 つの `implementer` または `verifier` を定義）。

## 5. 最小権限・プロセス分離と作業パケット

子ワーカー（Codex CLI / Claude Code / ローカルアダプター等）を起動する際、オーケストレーターは以下を強制する。

1. **環境変数の遮断**: 親プロセス環境を継承せず、最小限の変数のみを渡す。
   - `PATH`, `HOME`, `TMPDIR`, `TMP`, `TEMP`, `LANG`, `LC_ALL`, `PYTHONUTF8`, `PYTHONIOENCODING`
   - `AI_RELAY_URL`: 台帳 HTTP URL
   - `AI_RELAY_TOKEN_FILE`: **当該役割のトークンファイルのみ**（`coordinator` トークンや他役割のトークンは渡さない）
   - `AI_RELAY_PACKET_FILE`: 一時作業ディレクトリへ書き出した `packet.json` の絶対パス
   - `AI_RELAY_ROLE`: `"implementer"` または `"verifier"`
   - `AI_RELAY_PROJECT`: 対象 `project_id`
   - `AI_RELAY_CHECK_ID`: 対象 `check_id`
2. **作業パケット（`packet.json`）**: 対象チェックの定義・最新 `check_revision`・割当（`owner_generation`, `attempt_id`, `task_id`, `operation_id`）・直近の `self_report` / `secondary_check` / `execution`・対象チェックの未回答質問と解決済み質問（`resolved_questions` に選択肢と回答本文を含む）・役割別ガイドラインを構造化 JSON で渡す。
3. **タイムアウトとプロセスグループ停止**: POSIX 環境では `start_new_session=True` で起動し、`timeout_seconds` 超過時はプロセスグループへ `SIGTERM` → `SIGKILL` を送る。
4. **失敗クールダウンと診断記録**: 起動失敗・非 0 終了・台帳未更新が起きたチェックにはクールダウン（既定 30 秒）を設定し、1 件の失敗で他のチェックの進行を止めない。進捗とみなすのは役割ごとの終端操作（`implementer` は `submit` / `question_open`、`verifier` は `verify` / `run_request` / `question_open`）のみとし、`evidence` や `inspect` だけで終了したワーカーは未進捗（`NoProgress`）として扱う。異常終了時のみ `stderr` の許可済み enum 診断（`RELAY_FAILURE <stage> <error_kind>`）を取り込んで `worker_failure` へ記録し、`worker_failure` の記録自体が一時失敗してもクールダウン適用と他チェックの巡回を継続する。

## 6. CLI インタフェース

```bash
python3 runtime/orchestrator.py \
  --config path/to/orchestrator-config.json \
  --state-dir path/to/orch-state \
  [--dry-run] [--once] [--interval 5] [--max-tasks 4]
```

- `--dry-run`: 台帳更新（`assign`）および子プロセス起動を行わず、選択された次のタスク計画を JSON 出力する。
- `--once`: 1 サイクル（最大 `--max-tasks` 件）実行して終了する。
- 常駐時: `SIGINT` / `SIGTERM` を受け取ると新規起動を止め、進行中の 1 件を待ってから終了コード 0 で停止する。

## 7. 信頼境界と制限

- 本プロトタイプは既存の `runner.py` と同様に **OS サンドボックスやネットワーク遮断の代替ではない**。同一 OS ユーザー権限でのファイル保護は運用環境側（専用 OS ユーザー・コンテナ・VM 等）で行う。
- 実際の Codex CLI / Claude Code / ローカル LLM へ接続する場合は、`packet.json` を読んでモデルを呼び出し、結果を `checklist.py` 経由で提出する薄いアダプタースクリプトを `argv` に登録して接続する。


## 待機・復旧

- 新規実装担当の選択時に、別枠で確認まで行える組み合わせを優先する。適格な担当がいない場合は `waiting_for_worker` にチェックIDと必要な役割を出す。設定ファイルに適格な担当を追加した場合は同じ台帳・状態ディレクトリで進行役を再起動する。
- 割当が失敗した項目は30秒の再試行待ちに入る。他の実行可能な項目は続行する。割当の応答が失われた場合も次の巡回で現行割当を読み直し、既に成立していれば同じ試行を使う。
- `--review-interval N` を指定すると、同じチェック版で異なる提出物がN件差し戻されるごとに、該当チェックに修正方針を尋ねるblocking質問を登録する。既定は0（自動起票なし）。件数は台帳に受理された不合格判定から取得する。通常の `question_answer` で回答すると次の制作者に回答が渡り、再提出・独立確認を再開する。回答だけで合格にはならない。
- 無人で改稿する場合は `--auto-revise-after 10` を指定する。10件目の不合格になり得る確認から、dotは確認担当の作業パケットに `request_revision_advice` を入れる。確認担当は独立に判定し、不合格の場合は未達条件・直し方・維持すべき点を `findings` に記録する。次の制作者は `revision_guidance` から、直近の不合格提出ID、判定ID、チェック版、累計件数、所見の全文を受け取る。同一チェック版で差し戻しが続く間は各回の最新判定を使う。新版を提出すると、改めて独立確認が必要になる。
- モデル接続用アダプターは、前者を確認時の指示に、後者を制作時の入力に渡す。Ollamaの実装例は `live_model_worker.revision_prompt`。制作結果の記録と突き合わせる場合は、巡回結果の `actions[].revision_source` が示す判定IDを使う。手動回答を待つ `--review-interval` と自動改稿は選択式（既定は両方無効）。担当が別途起票したblocking質問は従来どおり回答を待つ。
- 常駐モードは質問待ち・検査待ち・再試行待ちでも再巡回する。プログラムから `run_cycle()` を呼ぶ場合も、`actions` が空なら `complete` と `status` を確認し、必要な回答や復旧を待って再巡回する。
