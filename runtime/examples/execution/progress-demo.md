# 常駐AI主導コーディング 進捗チェックリスト

**デモ用の架空データです。実際のプロジェクトの進捗ではありません。**

- プロジェクト: execution-demo
- スコープ版: v1
- スナップショット: execution-demo:28
- 取得時点: 2026-12-01T04:21:12.407131Z
- 正本最終更新: 2026-12-01T04:21:12.399982Z
- 接続状態: 取得済みスナップショット・以後の更新未取得

台帳に登録された版に対する進捗です。作業フォルダの未登録変更は自動検出していません。
このファイルは閲覧用です。手編集しても正本の判定は変わりません。

## 全体

**二次確認済み 1 / 1 — 100%**

適用外確認済み: 0 / 必須項目: 1。 全体の必要条件を確認済みです。

状態別内訳: \{"blocked": 0, "changes\_requested": 0, "in\_progress": 0, "not\_applicable": 0, "not\_started": 0, "review\_pending": 0, "stale": 0, "verified": 1\}

## ID・工程別

| 対象ID・名称 | 確認項目 / 工程 | 必須 | 一次申告 | 二次判定 | 現行状態 | 理由・次の対応 |
| --- | --- | --- | --- | --- | --- | --- |
| mock-list 架空の一覧機能 | check-empty-state / test | 必須 | submitted / pass | pass | 確認済み |  |

## 対象版・担当・根拠

### check-empty-state

- 期待結果: 固定したJSONのempty\_stateが文字列"empty"である（デモ条件）
- 対象版: \{"contract\_revision": "v1", "spec\_revision": "v1", "target\_revision": "demo-v2"\}
- 条件版: v1
- 台帳の項目版: 2
- 担当: \{"implementer": \{"assigned\_by": "admin", "assigned\_revision": 1, "attempt\_id": "attempt-implementer", "check\_id": "check-empty-state", "check\_revision": 1, "created\_at": "2026-12-01T04:21:11.849045Z", "operation\_id": "op-implementer", "owner\_generation": 1, "principal\_id": "implementer-a", "project\_id": "execution-demo", "record\_sequence": 3, "role": "implementer", "session\_id": "78c16e80-dc22-44ff-a21f-6d1aebf1736e", "task\_id": "task-implementer"\}, "verifier": \{"assigned\_by": "admin", "assigned\_revision": 1, "attempt\_id": "attempt-verifier", "check\_id": "check-empty-state", "check\_revision": 1, "created\_at": "2026-12-01T04:21:11.855985Z", "operation\_id": "op-verifier", "owner\_generation": 1, "principal\_id": "verifier-b", "project\_id": "execution-demo", "record\_sequence": 4, "role": "verifier", "session\_id": "ab6e45d9-afd7-48ae-ab16-184e5a79dd1a", "task\_id": "task-verifier"\}\}
- 一次申告: \{"accepted\_current": true, "artifact\_ids": \["artifact-good"\], "artifacts": \[\{"evidence\_id": "artifact-good", "sha256": "21d7f055a4eeb47602b321c25fb4aa72cf9a1b71243e69092747da2d32eafd6c", "size": 24\}\], "attempt\_id": "attempt-implementer", "baseline": \{"contract\_revision": "v1", "spec\_revision": "v1", "target\_revision": "demo-v2"\}, "check\_id": "check-empty-state", "check\_revision": 2, "check\_revisions": \{\}, "claim": "pass", "created\_at": "2026-12-01T04:21:12.145541Z", "criterion\_id": "criterion-empty", "criterion\_revision": "v1", "current": true, "invalidated\_dependents": \[\], "not\_applicable\_reason": null, "operation\_id": "op-implementer", "owner\_generation": 1, "principal\_id": "implementer-a", "project\_id": "execution-demo", "reasons": \[\], "record\_sequence": 13, "report\_id": "report-good", "scope\_revision": "v1", "session\_id": "78c16e80-dc22-44ff-a21f-6d1aebf1736e", "status": "submitted", "summary": "架空の実装担当の申告", "task\_id": "task-implementer"\}
- 二次判定: \{"accepted\_current": true, "attempt\_id": "attempt-verifier", "based\_on\_report\_id": "report-good", "baseline": \{"contract\_revision": "v1", "spec\_revision": "v1", "target\_revision": "demo-v2"\}, "check\_id": "check-empty-state", "check\_revision": 2, "created\_at": "2026-12-01T04:21:12.399907Z", "criterion\_id": "criterion-empty", "criterion\_revision": "v1", "current": true, "findings": "固定した実物と登録検査の終了結果・ログを照合", "inspection\_receipt\_id": "ed3d9a90-a03e-4130-a52f-5c87377d6eda", "method": "independent\_rerun", "not\_applicable\_reason": null, "observed\_result": "pass", "operation\_id": "op-verifier", "owner\_generation": 1, "principal\_id": "verifier-b", "project\_id": "execution-demo", "reasons": \[\], "record\_sequence": 19, "report\_id": "report-good", "result": "pass", "review\_evidence": \[\{"evidence\_id": "note-good", "sha256": "8daf56a5165b7d1dfdd7d1023be51d89f3a89c8e6cac6c619f8dc96c5450de8b", "size": 251\}\], "review\_evidence\_ids": \["note-good"\], "run\_id": "run-good", "run\_inspection\_receipt\_id": "ad6224a5-5413-4f8a-8b23-07c7b9918eda", "scope\_revision": "v1", "session\_id": "ab6e45d9-afd7-48ae-ab16-184e5a79dd1a", "task\_id": "task-verifier", "verification\_id": "verification-good"\}
- 登録検査: \{"command\_id": "check-json", "command\_revision": "v1", "current": true, "duration\_ms": 76, "environment": \{"os": "Linux", "python": "3.12.14", "runner\_version": "0.3"\}, "error": "", "exit\_code": 0, "finished\_at": "2026-12-01T04:21:12.285792Z", "manifest\_sha256": "11e6dbf64689579cb6d8e45524106139c6ac629faafadf0eb95279564cf15b29", "result\_accepted\_current": true, "run\_id": "run-good", "run\_ref": "/v1/runs?project\_id=execution-demo&amp;run\_id=run-good", "runner\_principal\_id": "runner-service", "stale\_reasons": \[\], "started\_at": "2026-12-01T04:21:12.209275Z", "state": "passed", "stderr": \{"evidence\_id": "run-good:stderr", "sha256": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855", "size": 0, "total\_bytes": 0, "truncated": false\}, "stdout": \{"evidence\_id": "run-good:stdout", "sha256": "670a2b5e4e5d974e2a43363e0fc1aabb64818c6e76ea449518e6d6729e3944a6", "size": 137, "total\_bytes": 137, "truncated": false\}\}
- 履歴件数: \{"assignments": 2, "blocker\_events": 0, "definitions": 2, "inspections": 2, "reports": 2, "run\_inspections": 2, "run\_results": 2, "runs": 2, "verifications": 2\}

- 一覧では長文・多数の根拠を省略しています。全文はhistoryから取得してください。
- 履歴参照: /v1/history?project\_id=execution-demo&amp;check\_id=check-empty-state
