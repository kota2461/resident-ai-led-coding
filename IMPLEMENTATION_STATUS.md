# 常駐AI主導コーディング 実装状況

更新日: 2026-12-08（日本時間）

設計基準: `shared-dev-context-v0.3`  
ランタイム: `runtime-v0.8.3`

## 今回の実装範囲

| 項目 | 状態 | 確認先 |
| --- | --- | --- |
| 7グループの選択コンテキスト | dotが案件の成果物に応じて主担当と補助グループを選ぶための文書。非コーディングの代表6案件を実機検証 | [選択表](contexts/README.md) ／ [検証記録](REPORT-v0.8.0.md) |
| v0.1メッセージ・既読・書き出し | 既存互換で同梱 | `runtime/relay.py` |
| ID別の単一正本台帳 | SQLiteで実装（スキーマ v4） | `runtime/ledger.py` |
| 個別認証、役割、対象プロジェクト、担当世代・試行 | APIで検証 | `runtime/ledger.py` |
| プリンシパルの追記専用失効（トークン即時無効化） | v0.5.0で実装 | `principal_revoke` / `principal-revoke` |
| 証拠の内容取込・固定・ハッシュ照合・キャッシュ非重複化 | 実装（v0.4.1で `requests` キャッシュの Base64 重複排除） | `evidence` / `inspect` |
| 一次申告と独立した二次判定 | 別の入口・履歴・権限で実装 | `submit` / `verify` |
| 古い試行、N/A、関連変更・依存先の失効・差分スコープ改訂 | 実装（v0.5.0で無関係な `verified` 項目を維持） | `revise` / `scope` / 進捗導出 |
| 全対象IDの進捗、理由・根拠・次の対応 | JSON/Markdownで実装（検査失敗時の案内改善・未回答質問件数表示） | `progress` / `export` |
| 非停止のユーザー質問キュー・`questions.md` 自動生成 | v0.5.2（ルール・テンプレート）/ v0.6.0（台帳API・CLI・自動生成）で実装 | `question_open` / `question_answer` / `questions` / `export` |
| 定期取得と連絡帳への参照配送 | 読取・配送の常駐処理を実装（`after` カーソル維持・`SIGTERM`・`flock` 対応） | `watch` / `notify` |
| 登録コマンドの不変版・専用runner権限 | 実装 | `command_register` / `runner` role |
| 固定成果物の検査実行、終了結果とstdout/stderr | Linux/WSLで実装（時刻巻き戻り・権限変更耐性） | `runtime/runner.py` / `run_claim` / `run_finish` |
| runと対象版・両担当・入力hashの結合 | 実装 | `run_request` / `run_inspect` / `independent_rerun` |
| 再送時の重複起動防止・結果不明の扱い | 永続状態と単一claimで実装 | `runtime/runner.py` |
| 検査要求の自動配送・runner常駐キュー | 実装（v0.5.0で未claim失効行の自動除去トリガーを追加） | `runtime/dispatcher.py` / `GET /v1/dispatch-queue` |
| 自動テスト・デモ検証 CI | v0.5.1で実装（v0.7.0でオーケストレーターデモ検証を追加） | `.github/workflows/test.yml` |
| 1〜2枠向け非AI進行オーケストレーター（時分割・たすき掛け・最小権限アダプター起動） | v0.7.0プロトタイプで実装 | `runtime/orchestrator.py` / `runtime/ORCHESTRATOR_CONTRACT.md` |
| Ollama提出・GPT独立確認 | v0.7.2で在庫JSONの差し戻し、再提出、再確認を実機検証。WindowsのCodex CLIを使用 | [実モデル検証](REPORT-v0.7.2.md) ／ `runtime/live_model_worker.py` |
| モデル接続の事前確認・試験レポート | Ollamaモデルの存在とCLI起動を確認し、提出物のハッシュ・件数・取得記録を集約 | `runtime/live_model_demo.py` |
| 担当プロセスの失敗診断 | 進行役が段階、例外種別、試行IDを対象チェックの履歴に記録（v0.8.1で終端操作のみの進捗判定・診断記録エラー耐性・プロバイダー非依存ステージを追加） | `worker_failure` ／ [v0.8.1修正レポート](REPORT-v0.8.1.md) |
| 差し戻し後の自動改稿 | dotが直近の独立確認の所見を制作者へ渡し、再提出した版を再確認 | [v0.8.3 自動改稿と実機検証](REPORT-v0.8.3.md) |
| 担当割当失敗・差し戻し中の継続運用 | 項目単位の再試行、独立確認枠を確保する新規割当、差し戻し回数に応じた質問起票 | [v0.8.2 実機検証](REPORT-v0.8.2.md) |
| 作業フォルダ変更の自動検出 | 未実装 | 現在は管理側が基準版変更を登録 |
| クラウド・複数ホスト間の接続 | 未実装 | 現在はloopbackのみ |
| OSユーザー・ACL・VMによる強制隔離 | 自動設定なし | 導入環境の運用者が設定 |

本体を開かない進捗確認は、生成する `progress.md` / `progress.json` で行えます。
確認担当自身は、固定した実物を取得して条件と照合します。
確認方式は `artifact_inspection` と `independent_rerun`。後者は登録検査の成功結果と
確認担当の原ログ取得を必要とし、終了0だけでは確認済みになりません。
実行基盤はPOSIX向けで、Windowsネイティブのrunnerは起動前に拒否します。

## 読み方

案件での分担と進め方は [コーディング用共通コンテキスト](SHARED_CONTEXT.md)、現在の実装範囲は本ファイルと
[runtime/README.md](runtime/README.md)、検証結果は
[runtime/VERIFICATION.md](runtime/VERIFICATION.md) を参照してください。

設計用の `templates/` を、このランタイムのAPI要求として直接送信しません。
実行可能な入力例は `runtime/examples/`、受付契約は `runtime/CONTRACT.md` にあります。

## 続く実装

登録検査の自動配送と、在庫集計課題の実モデル連携を実装済みです。他の課題やモデルへの展開には、成果物の形式、アダプター、確認手順の実装と検証が必要です。
今回の実装だけで、AIの虚偽や二者が同じ誤りを見逃す可能性を完全に排除したとは扱いません。
