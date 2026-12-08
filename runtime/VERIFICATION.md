# 検証記録

v0.8.3のWSL試験では全124テストが合格し、OllamaとGPTが6案件の独立確認を完了した。短編の10回目の差し戻しを再現した追加試験では、自動で2回改稿方針を引き渡し、第12稿が合格した。[v0.8.3 修正レポート](../REPORT-v0.8.3.md)

v0.8.2の停止対策、WSLでの122件のテスト、担当の一時失敗から2案件が完了するまでの経過は [停止対策とWSL実機検証](../REPORT-v0.8.2.md) に記載しています。

v0.8.1 の修正・回帰テスト全119件の結果は [v0.8.1 修正・検証レポート](../REPORT-v0.8.1.md) を参照してください。

v0.8.0に収録した6分野の制作・差し戻し・独立確認の記録は [実機検証レポート](../REPORT-v0.8.0.md) を参照してください。

v0.7.2 の全110件とOllama・GPTの実機試験は [v0.7.2 改善・検証レポート](../REPORT-v0.7.2.md) に記載しています。

v0.7.1 の全106件とデモ5通りの結果は [v0.7.1 修正レポート](../REPORT-v0.7.1.md) を参照してください。

## ランタイム v0.7.0

2026年12月6日・日本時間。WSL 2（Linux）、Python 3.12.3、SQLite 3.45.1 を使用。

## 全件テスト

リポジトリのルートで `python3 -m unittest discover -s runtime -p "test_*.py" -v` を実行しました。
**101件すべて合格**、実行時間は47.472秒です（v0.4.0 の80件から21件の回帰・機能テストを追加）。

| バージョン | 追加テスト数 | 主な検証対象 |
| --- | ---: | --- |
| v0.4.0（基準） | 80 | 既存の台帳・HTTP/CLI・連絡帳・runner・dispatcher・配送キュー |
| v0.4.1 | +6 | `requests` キャッシュの Base64 非複製と再送復元、`watch` 書き出し失敗時の継続と `notify` カーソル引き継ぎ、`serve` の `SIGTERM` 停止、壁時計巻き戻りクランプ、権限変更済み作業ディレクトリの後始末保護 |
| v0.5.0 | +5 | 差分スコープ改訂（無関係な `verified` の維持と N/A・変更項目・依存先の失効）、`principal_revoke` による認証・割当・HTTP 拒否、`dispatch_supersede` による未 claim 失効行の自動掃除と移行、検査失敗時 `next_action` 文言 |
| v0.5.2（案A） | ±0 | ユーザー質問リストのルール・テンプレート追加（JSON テンプレート構文検証＋既存全91件の回帰合格） |
| v0.6.0（案B） | +3 | `blocking` 質問で対象チェックのみ保留しつつ他チェックを並列完了、`provisional` 質問の先行と全体完了抑止、ワーカーの自己回答拒否、CLI 経由の質問ライフサイクルと `questions.md`/`questions.json` 自動生成・HTML エスケープ |
| v0.6.1（監査修正） | +1 | エンティティ別 `complete` 判定の一貫性、未回答上限 `MAX_OPEN_QUESTIONS`、進捗行サイズ予算保護、プロジェクト全体質問・スコープ除外後の不要化・`runner` 権限拒否・HTTP/CLI エラー境界 |
| v0.7.0（オーケストレーター） | +6 | 1枠時分割ローテーション（完全セッション分離）、2枠たすき掛けクロスレビュー＋`blocking` 質問非停止進行、依存上流優先＆`--dry-run`、検査実行中（`waiting_for_runner`）の起動回避、親秘密環境変数の遮断、失敗クールダウン・タイムアウト強制停止 |

## 自動配送デモの通し検証

```bash
python3 runtime/execution_demo.py --dispatch --out /tmp/dispatch-demo-v060-verify
```

実際の loopback HTTP サービス・SQLite・常駐 dispatcher を起動し、以下の結果を確認しました。

| 段階 | 検査と進捗 | 状態 | 確認済み数 |
| --- | --- | --- | ---: |
| 01 誤った JSON を配送 | 検査終了コード2、確認担当が差し戻し | `changes_requested` | 0 / 1 |
| 02 修正版を配送 | 検査終了コード0、確認担当の判定待ち | `review_pending` | 0 / 1 |
| 03 独立確認 | ログ未取得合格の拒否確認後、実物・ログ取得と所見付き合格を登録 | `verified` | 1 / 1 |
| 04 契約版の更新 | 旧版の合格が失効し、旧 run の `current` が `false` へ遷移 | `stale` | 0 / 1 |

* `missing_log_receipt_rejected`: `true`
* `repeat_run_preserved_claim_and_result`: `true`
* `old_run_current_after_revision`: `false`
* dispatcher 再起動後の巡回配送件数（`after_restart_attempted`）: `0`
