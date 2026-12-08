# 台帳ランタイム v0.8.1 基盤契約

設計ID: `SPEC-LEDGER-001` / API境界: `IF-LEDGER-001` / 表示境界: `IF-PROGRESS-001`

Python 3.10以上・標準ライブラリのみ。既存の `relay.py` はv0.1互換のまま保持する。
新しい `ledger.py` が単一のSQLite正本を持ち、`checklist.py` がloopback HTTPとCLIを提供する。
ワーカーの更新はHTTP経由。DBを開くCLIは管理者の初期化・サーバー起動だけとする。

## 実装する範囲

- 管理者・進行役・実装担当・確認担当・閲覧者の別トークンとプロジェクト権限。
- スコープ・安定したcheck ID・基準版・担当世代と試行の管理。
- 内容を取り込んで固定する証拠、一次申告、別主体の実物確認、二次判定。
- 古い試行の履歴保存、関連変更と依存先の失効、N/Aの独立判断。
- 同じ正本からのJSON/Markdown一覧。v0.1への再送可能な参照通知。

v0.3では `independent_rerun` と専用runnerを追加した。登録コマンド、実行要求、終了記録、
原ログ取得、独立確認との接続は [RUNNER_CONTRACT.md](RUNNER_CONTRACT.md) を正本とする。
この文書の更新操作表と基本例はv0.2の操作を引き継ぐ。モデルAPI、ファイル変更の自動検出、分散配置は未実装。
取得記録は実物の受け渡しを示し、読解・誠実さ・正しさを証明するものではない。
OS/ACLでDBと他担当のトークンを保護する責任はサービス運用者にある。

## Python境界（担当間で固定）

`ledger.Ledger(data_dir)` は `data_dir/ledger.sqlite3` を使用する。

- `bootstrap(admin_token: str) -> dict`：空のDBに `admin` を登録。既存なら409。
- `apply(token: str, operation: str, payload: dict) -> dict`：下記操作。厳密な入力検査。
- `snapshot(token: str, project_id: str) -> dict`：同一DBスナップショットによる一覧。
- `history(token: str, project_id: str, check_id: str, after: int = 0) -> dict`：定義/割当/申告/判定のページ。`next_after` / `has_more`で続きを取得。
- `events(token: str, project_id: str, after: int = 0) -> dict`：正本イベントの読み取り。
- `questions(token: str, project_id: str) -> dict`：未回答（`blocking` 優先）および回答済み・不要化のユーザー質問一覧とサマリー。
- `run(token: str, project_id: str, run_id: str) -> dict`：登録検査の要求・取得・終了・ログ・現在の有効性。
- `LedgerError(message, status=400)`：HTTP/CLIへ渡すエラー。秘密の値を含めない。

すべての更新payloadは `request_id` を持つ。主体・操作・本文が同じ再送は同じ結果、
同じ主体の同じIDで本文や操作が違えば409。主体はtokenから決め、本文のprincipal偽装を拒否。
操作と応答の記録、正本更新は1トランザクション。配列/文字列/証拠には容量上限を設ける。
識別子は既存relayと同じASCII slug、小文字へ統一。未知フィールド・重複JSONキーを拒否。
要求の照合にはダイジェストだけを保存し、`principal`要求中の生トークンを要求履歴へ保存しない。
`inspect` / `run_claim` / `run_inspect` の応答キャッシュには巨大な `content_base64` を複製せず、再送時は不変の `evidence` 正本から復元する。
資格情報のハッシュは主体をまたいでも一意とし、同じ資格情報による別人登録を拒否する。

## 更新操作

共通の `request_id` を除くフィールドは以下。`?`は任意。

| operation | payload | 権限 |
| --- | --- | --- |
| `principal` | `principal_id, role, projects, token` | adminのみ。トークンはDBにはSHA-256のみ保存。応答・イベントには含めない |
| `principal_revoke` | `principal_id, reason` | adminのみ（bootstrap admin自身の失効は不可）。失効記録は追記専用で、以後の認証・新規割当・コマンド登録を拒否 |
| `scope` | `project_id, scope_revision, reason, checks` | admin/coordinator |
| `assign` | `project_id, check_id, role, principal_id, task_id, operation_id, attempt_id` | admin/coordinator。roleはimplementer/verifier |
| `worker_failure` | `project_id, check_id, check_revision, owner_generation, attempt_id, role, principal_id, stage, error_kind` | admin/coordinator。登録済み割当と照合し、許可された `stage`（`adapter`, `model`, `review_model`, `ollama`, `evidence`, `submit`, `inspect`, `gpt`, `verify`）と `error_kind`（`TypeError`, `ValueError`, `KeyError`, `ClientError`, `OSError`, `TimeoutError`, `InvalidResponse`, `CommandFailed`, `WorkerExit`, `NoProgress`）のみを不変イベントへ記録（生の標準エラーやプロンプトは保存しない） |
| `start` | `project_id, check_id, check_revision, owner_generation, attempt_id` | 割当済みimplementer |
| `evidence` | `project_id, check_id, check_revision, owner_generation, attempt_id, evidence_id, kind, name, content_base64` | implementerのartifact / verifierのreview_note |
| `submit` | `project_id, check_id, check_revision, owner_generation, attempt_id, report_id, claim, summary, artifact_ids, not_applicable_reason?` | 割当済みimplementer |
| `inspect` | `project_id, check_id, check_revision, owner_generation, attempt_id, report_id` | 割当済みverifier。対象成果物全件の内容とサーバー計算hashを返し、取得記録を保存 |
| `verify` | `project_id, check_id, check_revision, owner_generation, attempt_id, verification_id, report_id, result, method, findings, observed_result, review_evidence_ids, not_applicable_reason?` | 割当済みverifier。作者・寄与者を除外 |
| `revise` | `project_id, check_id, baseline, criterion_revision, expected_result, reason` | admin/coordinator。対象と推移的依存先のrevisionを更新 |
| `block` | `project_id, check_id, blocker_id, reason, responsible_principal_id, next_action, resolved, check_revision?, owner_generation?, attempt_id?` | admin/coordinatorまたは現行の割当担当。ワーカーは末尾3項目を必須として現行割当を照合 |
| `question_open` | `project_id, question_id, mode, title, question, options, default_behavior, impact, check_id?, context?, recommended_option?` | admin/coordinator/implementer/verifier。`mode` は `blocking`（対象項目のみ保留）または `provisional`（推奨案で先行・事後確認） |
| `question_answer` | `project_id, question_id, status, answer, selected_option?, decided_by?, reference?` | admin/coordinator。`status` は `answered` / `superseded`。ワーカーの自己完結を拒否 |

`principal.role`: `coordinator`, `implementer`, `verifier`, `viewer`, `runner`。`admin`はbootstrap専用。
`projects`: 許可されたproject IDの配列（空も許容）。admin以外の万能スコープは作らない。
tokenは32文字以上のランダムなURL-safe値をクライアントで生成し、登録する。
同じprincipalを別名tokenで二重登録しない。各principalにサービス生成のsession IDを持たせる。

### scope内のcheck定義

必須フィールド:

```json
{
  "check_id": "check-demo-implementation",
  "entity_id": "mock-demo",
  "entity_label": "一覧機能",
  "entity_type": "feature",
  "stage": "implementation",
  "requirement_id": "req-demo",
  "criterion_id": "accept-demo",
  "criterion_revision": "v1",
  "expected_result": "空の入力でも一覧を安全に表示する",
  "required": true,
  "baseline": {"target_revision": "demo-v1", "spec_revision": "v1", "contract_revision": "v1"},
  "dependencies": [],
  "contributors": ["implementer-a"],
  "method": "artifact_inspection"
}
```

`entity_type`: project/feature/interface/integration。stageはdecision/architecture/mock/contract/
design/implementation/test/review/integration/acceptance。
依存は同一projectのcheck ID配列。依存先はverifiedを必要とする（N/Aを実接続成功と扱わない）。
重複check ID、同じentity/stage/criterionの複製、不存在/循環依存、型未設定を拒否。
チェックIDのentity/stage/criterion IDは後から別の意味へ変更しない。
`contributors`は管理側が設定し、過去の実装割当主体も自己確認から除外する。
同一scope_revisionを別内容へ変更しない。スコープ変更は新しい版と理由を必要とし、
新規追加・再有効化・定義変更のあった項目、その推移的依存先、および現行N/Aの申告/判定を持つ項目のみ `check_revision` を更新して再確認対象とする（無関係かつ定義不変の `verified` 項目は維持する）。削除されたcheckの履歴は保持する。

### 版・担当・証拠

`check_revision`はサーバーの整数で、基準・条件・関連依存変更を束ねる比較値。
`assign`の応答に `owner_generation` と割当の各IDを返す。
`submit`/`verify`は過去の正当な割当に対する遅延報告も履歴へ受理するが、
`accepted_current: false` と理由を返し、現行状態に反映しない。
知らない担当世代、他主体の割当、偽の権限は403/409で拒否する。
一次・二次の両方の担当世代・試行、最新report ID、revisionを照合する。
ワーカーによるblockerの追加・解消にも同じ照合を適用し、同一主体の古い試行の遅延解消で
現行の停止理由を消さない。管理側が明示的に解消する場合は担当試行を指定しなくてもよい。

現行版への再申告は、推移的な依存先の古い確認も失効させる。依存元だけを再合格させて、
変更前の依存先の合格が自動復活することを防ぐ。同じrequestの再送・古い試行の報告は
新しい再申告として扱わず、無関係な項目は失効させない。
初回提出でも、下流に先行した提出・判定がある場合は、その実物に結び付かない旧確認を失効させる。

evidenceはbase64の実データを受け付ける。任意のサーバーパス/URLは読み込まない。
サーバーがSHA-256とサイズを計算し、SQLite BLOBへ不変保存する。
一件最大1MiB、申告最大16件。名前は単なる表示名で、サーバー上のパスにしない。
一次申告は1件以上の当該版・当該実装担当のartifactを必要とする。
二次pass/N/Aは当該確認試行でのinspect取得記録と1件以上の自分のreview_noteを必要とする。
fail/unverifiableは成果物を取得できなくても理由を記録できる。
`claim`: pass/not_applicable。`result`: pass/fail/unverifiable/not_applicable。
N/Aの申告と判定には理由を必須とし、claimと二次pass/N/Aの意味を一致させる。

### 進捗

snapshotは以下のキーを返す（追加の説明キーは可）:

- `project_id, scope_revision, snapshot_id, as_of, source_last_updated_at, sync_state, questions_summary`
- `checks`: 各行に定義、`check_revision`、`assignments`、`self_report`、`secondary_check`、
  `execution`、`registered_execution`（`independent_rerun` の登録検査定義）、`display_status`、`blockers`、`dependency_blockers`、`open_questions`、`tags`、`stale_reasons`、`next_action`、`history_counts`。
- `summary`: `required_total, verified, not_applicable, denominator, percent, complete, status_counts`。
- `entities`: entityごとの同じ集計。任意項目は別集計。

進捗の長文と証拠メタデータは表示用に上限を設け、省略を明示して履歴参照を付ける。
正本の原文・履歴は削らない。イベント一覧は通知用の軽い参照情報とし、履歴はページ送りで
HTTP応答上限内へ収める。省略した長文をもとに合否や分母を計算せず、集計後の表示だけを制限する。

`self_report`には最新提出の情報と一次状態を保持し、作業再開で未解消のfailを隠さない。
最新の現行reportだけに二次判定を適用し、新申告へ旧passを流用しない。
関連版変更はstale。依存未達やblockerで全体完了にしない。
分母は現行必須checkの一意集合から現行の独立N/Aを除いた数。
0件ならpercentはnull、completeはfalse。プロジェクト全対象IDから集計する。
表示状態の優先順位は上位 `CHECKLIST_VERIFICATION_SPEC.md` の5.3に従う。

## HTTP/CLI境界（root担当）

- `GET /health`: 認証不要の起動確認。
- `POST /v1/<operation>`: JSON、個別Bearer token、上記applyへ渡す。
- `GET /v1/progress?project_id=...` / `GET /v1/questions?project_id=...` / `GET /v1/history?project_id=...&check_id=...&after=0`
- `GET /v1/events?project_id=...&after=...`
- `GET /v1/runs?project_id=...&run_id=...`、v0.4のrunner専用 `GET /v1/dispatch-queue` とrun更新操作は追加契約に従う。
- bindは127.0.0.1のみ。Hostを実ポートと照合し、Originを拒否。CORS無し。
- リクエストは2MiB、応答は24MiBを上限とする。inspectの16成果物をbase64で取得できる容量を確保する。
- `checklist.py init --data DIR --admin-token-out FILE`
- `checklist.py serve --data DIR --port 8766`
- `checklist.py --url http://127.0.0.1:8766 --token-file FILE request OP --json INPUT`
- `... principal-add --principal NAME --role ROLE --project PROJECT --token-out FILE`
- `... principal-revoke --principal NAME --reason REASON [--request-id ID]`
- `... progress --project PROJECT` / `... questions --project PROJECT [--markdown]` / `... history --project PROJECT --check CHECK`
- `... question-open ...` / `... question-answer ...`：ユーザーへの問いを質問キューへ起票・回答反映する補助。
- `... export --project PROJECT --out DIR`：`progress.json` / `progress.md` に加え、`questions.json` / `questions.md` の読取専用スナップショットを出力。POSIXでは `flock` による排他ロックを使う。
- `... evidence-add` / `... inspect`：ファイルbytesとAPIの間を安全に接続する補助（`inspect` は一時ファイル経由で原子書き込み）。
- `... notify --project PROJECT --relay-data DIR`：確定eventを既存Board.postへ参照通知。
  event IDから決まるmessage IDで再送。同じ通知から再確認を自動発火しない。
- `... watch --project PROJECT --out DIR --interval 5 [--relay-data DIR]`：進捗を定期取得し、
  必要なら参照通知を配送する（前回通知済みの `next_after` カーソルを保持）。AI・CLI・検査を自動起動しない。
  接続失敗時は古い取得時刻を保ち更新未取得と表示し、書き出し失敗時も常駐ループを落とさず継続する。`serve` / `watch` とも `SIGINT`・`SIGTERM` で安全に停止する。`--cycles N` で有限回の確認もできる。

## 担当範囲

以下はv0.2実装時の分担記録。v0.3の分担は [RUNNER_CONTRACT.md](RUNNER_CONTRACT.md) にある。

- build_relay: `ledger.py`のみ（正本・認証・更新・集計）。契約変更はrootと相談。
- root: `checklist.py`、導入説明、デモ、Git保存、統合。
- test_relay: `test_ledger.py`、`test_checklist.py`。旧test_relayは回帰を維持。
- coordination_review: 読取専用の設計/実装レビュー。
