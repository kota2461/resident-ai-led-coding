# v0.8.1 修正・検証レポート

実施日: 2026-12-08（日本時間） / 対象基準: `v0.8.0`（`ebb5227`）

`v0.8.0` のコードレビュー・エラーチェックで検出したオーケストレーターの進捗誤判定・例外未捕捉、実モデル連携ワーカーの入力・応答境界、台帳契約およびリンク不整合を修正し、回帰テスト9件を追加しました。

## 修正内容一覧

| 優先度 | 対象 | 問題点 | 修正内容 |
| --- | --- | --- | --- |
| 高 | `runtime/orchestrator.py` | `_worker_progressed()` が操作種別を絞っておらず、`evidence` や `inspect` のみ実行して終了コード 0 で抜けたワーカーを「進捗あり」と誤判定し、クールダウン無しで連続再起動し得る | 進捗とみなす操作を役割別の終端操作（`implementer`: `submit` / `question_open`、`verifier`: `verify` / `run_request` / `question_open`）に限定 |
| 高 | `runtime/orchestrator.py` | `run_cycle()` 内の `worker_failure` 記録が `try/except` 無しで呼ばれており、一時的な HTTP/台帳エラーで巡回ループ全体が異常終了する | `ClientError` / `OSError` を捕捉して `action_record["failure_record_error"]` に記録し、クールダウン適用・状態保存・他チェックの継続を保証 |
| 中 | `runtime/orchestrator.py` | 終了コード 0 かつ未進捗（`NoProgress`）でも `stderr` の `RELAY_FAILURE` により診断種別が上書きされる。また `_worker_progressed()` のページングに非進行ガードが無い | `RELAY_FAILURE` の取り込みを異常終了時のみに限定し、`next_after <= after` でページングを安全に打ち切るガードを追加 |
| 中 | `runtime/live_model_worker.py` / `runtime/live_model_demo.py` | Ollama 応答 1 MiB 超過時の黙示切り詰め、`:latest` タグ正規化による偽陽性不一致、在庫 JSON の型/キー検証不足、役割別必須引数未検査、コードフェンス付き GPT 応答・非 UTF-8 成果物・`tags["models"]` 欠落への耐性不足 | 1 MiB 超過の明示拒否、`model_matches()` による `:latest` 正規化一致、在庫辞書の厳密な整数・キー検証、役割別必須引数チェック、単一成果物/64 KiB/UTF-8 検証、コードフェンス除去と `decision.json` 存在確認、`tags.get("models", [])` と `sys.executable` 絶対パス解決を実装 |
| 中 | `runtime/ledger.py` / `runtime/CONTRACT.md` / `runtime/ORCHESTRATOR_CONTRACT.md` | `FAILURE_STAGES` が特定モデル名（`ollama` / `gpt`）のみに依存し、`CONTRACT.md` が `v0.6.0` のまま `worker_failure` や `registered_execution` が未反映 | `FAILURE_STAGES` にプロバイダー非依存ステージ（`model` / `review_model`）を追加（既存互換維持）。`CONTRACT.md` と `ORCHESTRATOR_CONTRACT.md` を `v0.8.1` 仕様へ更新 |
| 低 | `REPORT-v0.7.2.md` / `contexts/README.md` | `REPORT-v0.7.2.md` の GitHub 見出しアンカーに大文字 ASCII が含まれリンク不一致。`contexts/README.md` に非停止質問キューへの参照が不足 | アンカーを小文字（`#wslでollamaとgptの差し戻しを試す`）へ修正し、`contexts/README.md` に `question_open` / `question_answer` と `templates/USER_QUESTIONS.template.md` への導線を追記 |

## 追加した回帰テスト（+9件）

### `runtime/test_orchestrator.py`（+4件）

1. `test_partial_evidence_only_exit_zero_is_not_progressed`: `evidence` 登録のみで終了コード 0 となったワーカーが `progressed=False`・`NoProgress`・クールダウン扱いになり、`stderr` の `RELAY_FAILURE` で上書きされないことを検証。
2. `test_worker_failure_apply_error_does_not_abort_cycle`: `worker_failure` 記録時に `ClientError` が発生しても巡回が停止せず、`failure_record_error` を記録して後続チェックを継続できることを検証。
3. `test_worker_progressed_breaks_on_non_advancing_cursor`: `GET /v1/events` の `next_after` が前進しない異常ページで無限ループせず終了することを検証。
4. `test_provider_agnostic_failure_stages_are_accepted`: プロバイダー非依存ステージ `model` の `worker_failure` が台帳イベントへ受理されることを検証。

### `runtime/test_live_models.py`（+5件）

5. `test_model_matches_normalizes_latest_tag`: `:latest` タグの有無による正規化一致と別タグ不一致を検証。
6. `test_preflight_handles_missing_models_key_and_latest_tag`: `models` キー欠落時の安全な停止と `:latest` 一致時の通過を検証。
7. `test_ollama_rejects_oversized_response`: `MAX_OLLAMA_RESPONSE`（1 MiB）超過応答が切り詰めではなく `ValueError` で拒否されることを検証。
8. `test_validate_inventory_rejects_non_dict_and_bool`: 配列・キー不足・余剰キー・`bool` 値が拒否されることを検証。
9. `test_gpt_review_accepts_fenced_json_and_rejects_invalid_utf8_or_missing_file`: コードフェンス付き JSON の受理、非 UTF-8 成果物および `decision.json` 未出力時の `ValueError` 拒否を検証。

## 検証結果

実行環境: WSL 2（Ubuntu）、Python 3.12.3、SQLite 3.45.1

| 検証項目 | コマンド | 結果 |
| --- | --- | --- |
| バイトコード構文検証 | `python3 -m py_compile runtime/*.py runtime/examples/*.py` | **終了コード 0**（エラーなし） |
| 全件ユニット・統合テスト | `python3 -m unittest discover -s runtime -p "test_*.py" -v` | **119 / 119 合格**（36.365秒、失敗0・エラー0・スキップ0） |
| Markdown リンク・アンカー検査 | 全 `.md` ファイルの相対パス＋大文字小文字区別アンカー照合 | **全件一致（欠落・不一致 0件）** |

> [!NOTE]
> 実モデル（Ollama / Windows Codex CLI）を用いる通し試験は上記 119 件とは別系統です。再現手順は [README](README.md#wslでollamaとgptの差し戻しを試す) を参照してください。
