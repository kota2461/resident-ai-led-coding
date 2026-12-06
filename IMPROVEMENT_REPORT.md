# 常駐AI主導コーディング 修正・改善レポート（v0.4.0 → v0.7.0）

作成日: 2026-12-06（日本時間）  
検証環境: WSL 2（Linux） / Python 3.12.3 / SQLite 3.45.1

---

## 1. バージョン構成サマリー

v0.4.0 をベースライン（タグ `v0.4.0`・アーカイブブランチ `archive/v0.4.0`）とし、変更の性質・後方互換性・影響範囲に応じて **5つのバージョン** に段階分割して修正・改善・検証を実施しました。

| バージョン | 種別 | コミット／タグ | テスト件数 | 主なテーマ |
| --- | --- | --- | ---: | --- |
| `v0.4.0` | 基準版 | タグ `v0.4.0` / `archive/v0.4.0` | 80 / 80 合格 | 元の公開版（自動配送・独立確認台帳） |
| `v0.4.1` | パッチ | タグ `v0.4.1` | 86 / 86 合格 | DB 肥大化防止、常駐ループのクラッシュ修正、時刻・権限エッジケース耐性、グレースフル終了 |
| `v0.5.0` | マイナー | タグ `v0.5.0` | 91 / 91 合格 | プリンシパル失効（`principal_revoke`）、差分スコープ改訂、配送キュー自動掃除、履歴クエリ最適化 |
| `v0.5.1` | 整備 | タグ `v0.5.1` | 91 / 91 合格 + デモ通し合格 | GitHub Actions CI 追加、契約書・ドキュメント整合化、本レポート作成 |
| `v0.5.2` | 案A（ルール） | タグ `v0.5.2` | 91 / 91 合格 | 非停止のユーザー質問リスト運用ルール（CR26）とテンプレート整備 |
| `v0.6.0` | 案B（機能） | タグ `v0.6.0` | 94 / 94 合格 + デモ通し合格 | 台帳へのユーザー質問キュー正本管理（`question_open` / `question_answer`）と `questions.md` 自動生成 |
| `v0.6.1` | 監査修正 | タグ `v0.6.1` | 95 / 95 合格 | 質問キューのエラー境界強化（エンティティ別完了判定、`MAX_OPEN_QUESTIONS=200`、行サイズ予算保護、CLI 空文字検証） |
| `v0.7.0` | プロトタイプ | タグ `v0.7.0` | 101 / 101 合格 + 1枠/2枠デモ合格 | 1〜2枠向け非AI進行オーケストレーター（時分割・たすき掛けクロスレビュー・最小権限アダプター起動・実HTTPデモ） |

---

## 2. バージョン別 修正・改善内容の詳細

### v0.4.1：バグ修正・信頼性改善パッチ

API 互換性および既存 SQLite スキーマ（`user_version=3`）を完全に保ったまま、長期運用や異常系で発生する重大な不具合を修正しました。

| # | 課題・不具合 | 修正内容 | 対象ファイル |
| --- | --- | --- | --- |
| 1 | **`requests` テーブルへの Base64 重複保存による DB 肥大化**<br>`inspect` / `run_claim` / `run_inspect` の応答に含まれる最大 16MiB 規模の `content_base64` が `evidence` テーブルと `requests` テーブルに二重保存されていた。 | `_strip_content_base64()` により `requests` へは参照メタデータのみ保存し、冪等リプレイ時は `_hydrate_cached_response()` で不変の `evidence` 正本から `content_base64` を復元する方式に変更。既存キャッシュとの後方互換性も維持。 | `runtime/ledger.py` |
| 2 | **`watch` 書き出し失敗時の常駐クラッシュ**<br>`export_snapshot()` 失敗時に `except` 側で再びガードなしに `export_snapshot(..., state="offline")` を呼び、常駐プロセスが異常終了していた。 | 進捗取得（`client.progress`）と書き出し（`export_snapshot`）の例外処理を分離し、`offline` 書き出し自体も安全に例外捕捉してループを継続するよう修正。 | `runtime/checklist.py` |
| 3 | **`watch` の `notify` が毎回 `after=0` から全件走査**<br>5 秒ごとの巡回でイベント 1 件目から毎回全件フェッチ・全件ロックが発生していた。 | `watch` ループ内で `notify()` の戻り値 `next_after` を保持し、次回サイクルへ引き継ぐよう修正。 | `runtime/checklist.py` |
| 4 | **壁時計の巻き戻りによる `run_finish` 永続失敗**<br>NTP 同期や WSL2 時刻補正で `finished_at < started_at` になると台帳が 400 を返し、無限リトライに陥る恐れがあった。 | `runner.py` の `_execute()` で `finished_at = max(started_at, _now())` へクランプするよう修正。 | `runtime/runner.py` |
| 5 | **子プロセスのディレクトリ権限変更による結果消失**<br>コマンドが作業ディレクトリ内を `chmod 0o500` 等へ変更すると `TemporaryDirectory` 終了時に `PermissionError` となり結果が記録されなかった。 | クリーンアップ前に非シンボリックリンクの権限を復旧して安全に削除する `_cleanup_tempdir()` を導入。 | `runtime/runner.py` |
| 6 | **`serve` / `watch` の `SIGTERM` 未対応・ロック残留・`inspect` 非原子書込**<br>強制終了時に `.progress-export.lock` が残留して以降の書き出しが止まるリスク、および `inspect` の途中破損リスクがあった。 | `serve` / `watch` に `SIGTERM` グレースフル終了ハンドラを追加。POSIX の出力ロックを OS 自動解放の `fcntl.flock` に変更し、`inspect` のファイル保存を一時ファイル＋`fsync`＋`os.replace` の原子置換に変更。 | `runtime/checklist.py` |

**追加した回帰テスト（6件）**:
* `test_requests_cache_omits_evidence_base64_and_rehydrates_on_replay` (`runtime/test_ledger.py`)
* `test_run_claim_and_run_inspect_replay_rehydrates_without_storing_base64_in_requests` (`runtime/test_runs.py`)
* `test_watch_export_failure_does_not_crash_loop_and_advances_notify_cursor` (`runtime/test_checklist.py`)
* `test_serve_handles_sigterm_gracefully` (`runtime/test_checklist.py`)
* `test_clock_rollback_clamps_finished_at_so_run_finish_succeeds` (`runtime/test_runner.py`)
* `test_restricted_workdir_permissions_do_not_lose_run_result` (`runtime/test_runner.py`)

---

### v0.5.0：運用機能・設計改善マイナーリリース

実プロジェクトでの継続運用に向けて、セキュリティ管理・スコープ改訂運用・キュー保守・検索性能・UX を改善しました（SQLite スキーマを `user_version=4` へ引き上げ、v2 / v3 からの自動アップグレードに対応）。

| # | 課題・ニーズ | 改善内容 | 対象ファイル |
| --- | --- | --- | --- |
| 1 | **トークン漏洩時の即時失効手段の欠如**<br>`principals` が追記専用のため、漏洩・離任時に主体を無効化できなかった。 | 追記専用の `principal_revocations` テーブル（UPDATE/DELETE 禁止トリガー付き）と admin 専用 API `principal_revoke`、CLI `principal-revoke` を追加。失効後は認証（401）・新規割当・コマンド登録・ブロッカー担当指定（403）を即座に拒否。`admin` 本人の自己失効はロックアウト防止のため 409 で拒否。 | `runtime/ledger.py`<br>`runtime/checklist.py` |
| 2 | **`scope` 改訂で無関係な `verified` 項目まで一斉失効**<br>チェック項目を 1 件追加するだけで全項目の `check_revision` が上がり、すべての確認済み項目が `stale` になっていた。 | 差分ベース改訂へ改善。新規追加・再有効化・定義変更・その推移的依存先、および現行 N/A の申告/判定を持つ項目のみ `check_revision` を更新。変更のない既存 `verified` 項目は維持し、応答へ `updated_checks` / `unchanged_checks` / `removed_checks` を追加。`_history_group()` での定義重複も防止。 | `runtime/ledger.py` |
| 3 | **`dispatch_pending` への未 claim 失効行の蓄積**<br>改版・新申告・担当交代で未 claim のまま失効した `run_request` が削除されず、空ページ走査と `scan_through` 汚染の原因になっていた。 | `dispatch_supersede` トリガーを追加し、境界イベント発生時に未 claim の失効行を即座に除去。v0.4 DB 再オープン時にも残留ゴミ行を自動掃除。既存の `_superseded_run` 検査も安全網として維持。 | `runtime/ledger.py` |
| 4 | **履歴クエリのフルスキャン負荷**<br>`history()` が対象外チェックのイベントも含めプロジェクト全件を走査していた。 | `events_project_check` 複合インデックスを追加し、`history()` の SQL で対象 `check_id` または波及操作（`scope`/`revise`/`submit`/`run_request`）のみを絞り込んで走査するよう最適化。 | `runtime/ledger.py` |
| 5 | **登録検査失敗時の `next_action` 文言のズレ**<br>検査が `failed` 等で `blocked` になった直後に「確認不能の理由を解消し〜」と表示されていた。 | `execution_*` タグが付く場合は「登録検査の結果とログを確認し、差し戻しまたは原因調査を行う。」を案内するよう改善。 | `runtime/ledger.py` |

**追加・拡充したテスト（+5件）**:
* `test_scope_revision_preserves_unrelated_verified_checks_and_invalidates_changed_or_na` (`runtime/test_ledger.py`)
* `test_principal_revocation_blocks_auth_and_new_assignments` (`runtime/test_ledger.py`)
* `test_failed_execution_blocked_next_action_mentions_logs_not_unverifiable` (`runtime/test_runs.py`)
* `test_legacy_stale_entries_in_dispatch_pending_still_advance_cursor_and_are_cleaned_on_upgrade` (`runtime/test_dispatch_queue.py`)
* `test_cli_principal_revoke_blocks_subsequent_http_access` (`runtime/test_checklist.py`)
* 既存の `test_existing_v2_database_survives_upgrade_and_logs_remain_immutable` を v2/v3 → v4 移行検証へ拡張

---

### v0.5.1：CI・ドキュメント整備リリース

継続的な品質保証とドキュメント整合性の維持を目的とした整備を実施しました。

1. **GitHub Actions CI ワークフロー追加（`.github/workflows/test.yml`）**:
   * `ubuntu-latest` / Python `3.10` & `3.12` マトリクスで、SQLite `json_extract` 確認 → 全ユニットテスト → `execution_demo.py --dispatch` 通し検証を自動実行。
2. **契約書・状況文書の最新化**:
   * `runtime/CONTRACT.md`、`runtime/RUNNER_CONTRACT.md`、`IMPLEMENTATION_STATUS.md`、`README.md`、`runtime/VERIFICATION.md` を v0.5.1 の仕様・実測値に更新。
   * `execution_contract.py` の絶対パス引数の仕様・制約（単体絶対パス引数の `pinned_files` 必須ルール、`--flag=/path` 結合形式の扱い）を `runtime/RUNNER_CONTRACT.md` に明文化。
3. **本レポート（`IMPROVEMENT_REPORT.md`）の追加**。

---

### v0.5.2（案A）：非停止のユーザー質問リスト運用ルールとテンプレート整備

開発中にユーザーへの問いが生じた際、プロジェクト全体を止めず影響箇所だけ保留（または許可範囲で推奨案先行）し、質問を溜めて区切りで一括確認する運用フローをルール化しました。

1. **テンプレート追加**:
   * `templates/USER_QUESTIONS.template.md`：未回答サマリー、まとめ聞き目安、1問10秒で判断できる一覧表（質問ID / 対象ID / 区分 / 影響範囲 / 質問要点 / 選択肢・推奨案 / 未回答時の扱い）、詳細・回答履歴の標準書式。
   * `templates/USER_QUESTION.template.json`：1件の質問の構造例（`template_only: true`）。
2. **ルール追記**:
   * `CODING_RULES.md`：CR12 の補足および **CR26（ユーザーへの問いは質問リストへ溜め、依存のない作業を止めない）** を追加し、`blocking`（要停止）と `provisional`（推奨案先行・事後確認）の境界を明文化。
   * `SHARED_CONTEXT.md`、`AGENT_RULES_FRAGMENT.md`、`README.md` に質問リスト運用とテンプレート参照を反映。

---

### v0.6.0（案B）：台帳ランタイム統合・ユーザー質問キューと `questions.md` 自動生成

案A で定義した運用フローを既存の台帳正本（SQLite `records` の追記専用履歴）と HTTP/CLI へ統合しました（既存スキーマ v4 と 100% 後方互換）。

| # | 機能・改善 | 内容 | 対象ファイル |
| --- | --- | --- | --- |
| 1 | **質問キューの正本 API** | `POST /v1/question_open`（起票：admin/coordinator/implementer/verifier）、`POST /v1/question_answer`（回答・不要化：admin/coordinator のみ、ワーカー自己完結を防止）、`GET /v1/questions`（`blocking` 優先の一覧とサマリー）を追加。 | `runtime/ledger.py`<br>`runtime/checklist.py` |
| 2 | **非停止進行を保証する状態導出** | `blocking` 質問は紐付く対象チェックのみを `blocked`（`user_question_blocking` タグ）にし、無関係な並列チェックは通常通り `verified` まで進行可能。`provisional` 質問はチェック自体を止めず先行を許容しつつ、未回答質問（`open > 0`）が残る間はプロジェクト全体の `complete` を `false` に維持。 | `runtime/ledger.py` |
| 3 | **`questions.md` / `questions.json` 自動生成と CLI** | `checklist.py export` / `watch` で `progress.md` / `progress.json` と同時に `questions.md` / `questions.json` を原子書き出し。`progress.md` 先頭にも未回答件数サマリーを表示。CLI に `questions`, `question-open`, `question-answer` を追加。 | `runtime/checklist.py` |

**追加したテスト（+3件）**:
* `test_user_question_blocking_pauses_only_target_check_while_other_checks_proceed` (`runtime/test_ledger.py`)
* `test_user_question_provisional_allows_check_progress_but_holds_project_completion` (`runtime/test_ledger.py`)
* `test_cli_question_lifecycle_and_export_generates_questions_markdown` (`runtime/test_checklist.py`)

---

### v0.6.1（監査修正）：新規実装のエラー境界・防御強化

`v0.6.0` の差分監査で検出したエッジケースを修正し、エラー系テストを拡充しました。

1. **エンティティ別 `complete` 判定の一貫性**: `_summary()` に `row.get("open_questions")` 検査を追加し、`provisional` 質問が残るエンティティが `complete: true` にならないよう修正。
2. **進捗行のサイズ予算保護**: `_compact_progress_row()` の短縮対象に `title` / `default_behavior` およびフォールバック対象に `open_questions` を追加。
3. **AI 暴走起票ガード**: 1プロジェクトの未回答質問上限 `MAX_OPEN_QUESTIONS = 200` を追加（超過時は 409）。
4. **CLI 空文字引数検証 & 防御的レンダリング**: `question-open` / `question-answer` の任意引数判定を `is not None` へ厳格化し、`questions_markdown()` を防御的アクセスへ改善。
5. **追加テスト**: `test_user_question_error_boundaries_limits_idempotency_and_removed_check`（`runtime/test_ledger.py`）および `GET /v1/questions` の認証・認可・クエリ・CLI 空文字異常系（`runtime/test_checklist.py`）。

---

### v0.7.0：1〜2枠向け 非AI進行オーケストレーター（プロトタイプ）

利用可能な AI エージェント枠が少ない環境（1〜2枠）でも、監視・割当・順番制御に LLM を消費せず、品質境界を保って開発を進められる決定論的オーケストレーターを設計・実装しました。

| # | 成果物 | 内容 |
| --- | --- | --- |
| 1 | `runtime/ORCHESTRATOR_CONTRACT.md` | `time_slice`（1枠時分割）／`cross_review`（2枠たすき掛け）の仕様、設定ファイル契約、最小権限環境・作業パケット仕様、信頼境界を定義。 |
| 2 | `runtime/orchestrator.py` | 依存グラフの上流優先選択、質問待ち・`runner` 実行中の起動回避、親環境変数の遮断と最小権限トークン渡し、失敗クールダウン、タイムアウト時のプロセスグループ停止、`--dry-run` / `--once` / `SIGTERM` グレースフル終了を実装。 |
| 3 | `runtime/examples/mock_worker_adapter.py` | Codex CLI / Claude Code アダプターの雛形を兼ねた独立プロセスワーカー（`packet.json` 読込 → `evidence`/`submit`/`question_open`/`inspect`/`verify`）。 |
| 4 | `runtime/orchestrator_demo.py` | 1枠時分割・2枠たすき掛け（`blocking` 質問を跨いだ非停止進行を含む）の実 HTTP 通しデモ。 |
| 5 | `runtime/test_orchestrator.py` / CI 更新 | 設定検証・1枠時分割・2枠たすき掛け・依存優先＆`--dry-run`・`waiting_for_runner`＆親秘密遮断・失敗クールダウン＆タイムアウト停止の 6 テスト追加および GitHub Actions CI へのデモ組み込み。 |

---

## 3. 最終検証結果

* **ユニットテスト**: `python3 -m unittest discover -s runtime -p "test_*.py" -v`
  * **101 / 101 合格**（所要時間: 47.472秒 / エラー・スキップ 0 件）
* **自動配送デモ**: `python3 runtime/execution_demo.py --dispatch`
  * 検査失敗（`changes_requested`, 0/1）→ 修正後実行成功（`review_pending`, 0/1）→ ログ未取得合格の拒否確認 → 独立確認（`verified`, 1/1）→ 契約版更新による失効（`stale`, 0/1）→ dispatcher 再起動後の再配送 0 件、すべて正常確認。

---

## 4. 今後の推奨ロードマップ（v0.7.0 以降）

1. **AI エージェント接続アダプター / MCP サーバー層（v0.7.0 候補）**:
   * 厳格な台帳 API（`request_id`, `check_revision`, `owner_generation`, `attempt_id`, 質問起票・証拠提出・判定）を、実装担当 AI / 確認担当 AI / 進行役 AI が役割別の最小権限で安全に操作できる薄いラッパーまたは MCP サーバーとして提供。
2. **大規模プロジェクト向け `snapshot()` キャッシュ（v0.7.x 候補）**:
   * `source_sequence` をキーにしたメモリ内スナップショットキャッシュを導入し、履歴が数万件に増加した環境での高頻度 `watch` ポーリング負荷を削減。
3. **ライセンス明示（`LICENSE` ファイル）**:
   * 公開リポジトリとしての利用条件を明確化するため、希望のライセンスファイルを追加。
