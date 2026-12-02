# 常駐AI主導コーディング 進捗チェックリスト

**デモ用の架空データです。実際のプロジェクトの進捗ではありません。**

- プロジェクト: demo
- スコープ版: v1
- スナップショット: demo:17
- 取得時点: 2026-11-30T14:01:30.911206Z
- 正本最終更新: 2026-11-30T14:01:30.905221Z
- 接続状態: 取得済みスナップショット・以後の更新未取得

台帳に登録された版に対する進捗です。作業フォルダの未登録変更は自動検出していません。
このファイルは閲覧用です。手編集しても正本の判定は変わりません。

## 全体

**二次確認済み 1 / 3 — 33.33%**

適用外確認済み: 0 / 必須項目: 3。 全体完了には達していません。

状態別内訳: \{"blocked": 1, "changes\_requested": 0, "in\_progress": 0, "not\_applicable": 0, "not\_started": 1, "review\_pending": 0, "stale": 0, "verified": 1\}

## ID・工程別

| 対象ID・名称 | 確認項目 / 工程 | 必須 | 一次申告 | 二次判定 | 現行状態 | 理由・次の対応 |
| --- | --- | --- | --- | --- | --- | --- |
| mock-demo デモ一覧機能 | check-implementation / implementation | 必須 | not\_started | pending | 未着手 | 担当を確認し、作業と一次確認を進める。 |
| mock-demo デモ一覧機能 | check-mock / mock | 必須 | submitted / pass | pass | 確認済み |  |
| mock-demo デモ一覧機能 | check-test / test | 必須 | not\_started | pending | 確認不能・待ち | 依存する確認項目を確認する: check-implementation |

## 対象版・担当・根拠

### check-implementation

- 期待結果: 提出JSONのempty\_stateが文字列"empty"である（デモ条件）
- 対象版: \{"contract\_revision": "v1", "spec\_revision": "v1", "target\_revision": "demo-v1"\}
- 条件版: v1
- 台帳の項目版: 2
- 担当: \{"implementer": null, "verifier": null\}
- 一次申告: \{"claim": null, "current": false, "report\_id": null, "status": "not\_started"\}
- 二次判定: \{"current": false, "result": "pending", "verification\_id": null\}
- 履歴件数: \{"assignments": 0, "blocker\_events": 0, "definitions": 2, "inspections": 0, "reports": 0, "verifications": 0\}

### check-mock

- 期待結果: 提出JSONのempty\_stateが文字列"empty"である（デモ条件）
- 対象版: \{"contract\_revision": "v1", "spec\_revision": "v1", "target\_revision": "demo-v2"\}
- 条件版: v1
- 台帳の項目版: 2
- 担当: \{"implementer": \{"assigned\_by": "admin", "assigned\_revision": 1, "attempt\_id": "attempt-implementer", "check\_id": "check-mock", "check\_revision": 1, "created\_at": "2026-11-30T14:01:30.809658Z", "operation\_id": "operation-implementer", "owner\_generation": 1, "principal\_id": "implementer-a", "project\_id": "demo", "record\_sequence": 4, "role": "implementer", "session\_id": "69b4d34d-1e3b-495e-8930-bf4960dd31b9", "task\_id": "task-implementer"\}, "verifier": \{"assigned\_by": "admin", "assigned\_revision": 1, "attempt\_id": "attempt-verifier", "check\_id": "check-mock", "check\_revision": 1, "created\_at": "2026-11-30T14:01:30.814979Z", "operation\_id": "operation-verifier", "owner\_generation": 1, "principal\_id": "verifier-b", "project\_id": "demo", "record\_sequence": 5, "role": "verifier", "session\_id": "83ed1705-b943-4137-b564-174324f0ce73", "task\_id": "task-verifier"\}\}
- 一次申告: \{"accepted\_current": true, "artifact\_ids": \["artifact-v2"\], "artifacts": \[\{"evidence\_id": "artifact-v2", "sha256": "21d7f055a4eeb47602b321c25fb4aa72cf9a1b71243e69092747da2d32eafd6c", "size": 24\}\], "attempt\_id": "attempt-implementer", "baseline": \{"contract\_revision": "v1", "spec\_revision": "v1", "target\_revision": "demo-v2"\}, "check\_id": "check-mock", "check\_revision": 2, "check\_revisions": \{\}, "claim": "pass", "created\_at": "2026-11-30T14:01:30.885660Z", "criterion\_id": "accept-mock", "criterion\_revision": "v1", "current": true, "invalidated\_dependents": \[\], "not\_applicable\_reason": null, "operation\_id": "operation-implementer", "owner\_generation": 1, "principal\_id": "implementer-a", "project\_id": "demo", "reasons": \[\], "record\_sequence": 12, "report\_id": "report-v2", "scope\_revision": "v1", "session\_id": "69b4d34d-1e3b-495e-8930-bf4960dd31b9", "status": "submitted", "summary": "デモ担当の完了申告", "task\_id": "task-implementer"\}
- 二次判定: \{"accepted\_current": true, "attempt\_id": "attempt-verifier", "based\_on\_report\_id": "report-v2", "baseline": \{"contract\_revision": "v1", "spec\_revision": "v1", "target\_revision": "demo-v2"\}, "check\_id": "check-mock", "check\_revision": 2, "created\_at": "2026-11-30T14:01:30.905170Z", "criterion\_id": "accept-mock", "criterion\_revision": "v1", "current": true, "findings": "取得した固定JSONとデモ条件を比較した", "inspection\_receipt\_id": "a7cf45dc-8347-425c-a849-6c00078b6cd4", "method": "artifact\_inspection", "not\_applicable\_reason": null, "observed\_result": "\{\\"empty\_state\\": \\"empty\\"\}", "operation\_id": "operation-verifier", "owner\_generation": 1, "principal\_id": "verifier-b", "project\_id": "demo", "reasons": \[\], "record\_sequence": 14, "report\_id": "report-v2", "result": "pass", "review\_evidence": \[\{"evidence\_id": "note-verification-pass", "sha256": "b9db1b2606462baa31a813571769ce4f8c224bbdd5607c1162760e9368dee59f", "size": 56\}\], "review\_evidence\_ids": \["note-verification-pass"\], "scope\_revision": "v1", "session\_id": "83ed1705-b943-4137-b564-174324f0ce73", "task\_id": "task-verifier", "verification\_id": "verification-pass"\}
- 履歴件数: \{"assignments": 2, "blocker\_events": 0, "definitions": 2, "inspections": 2, "reports": 2, "verifications": 2\}

- 一覧では長文・多数の根拠を省略しています。全文はhistoryから取得してください。
- 履歴参照: /v1/history?project\_id=demo&amp;check\_id=check-mock

### check-test

- 期待結果: 提出JSONのempty\_stateが文字列"empty"である（デモ条件）
- 対象版: \{"contract\_revision": "v1", "spec\_revision": "v1", "target\_revision": "demo-v1"\}
- 条件版: v1
- 台帳の項目版: 2
- 担当: \{"implementer": null, "verifier": null\}
- 一次申告: \{"claim": null, "current": false, "report\_id": null, "status": "not\_started"\}
- 二次判定: \{"current": false, "result": "pending", "verification\_id": null\}
- 履歴件数: \{"assignments": 0, "blocker\_events": 0, "definitions": 2, "inspections": 0, "reports": 0, "verifications": 0\}

