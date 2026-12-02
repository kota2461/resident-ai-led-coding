#!/usr/bin/env python3
"""Run an isolated, explicitly fictional checklist demonstration over real HTTP.

Creates a local SQLite demo and four read-only progress snapshots. Does not
start an AI, execute submitted code, or contact any external service.
"""

from __future__ import annotations

import argparse
import base64
import json
from pathlib import Path
import secrets
import tempfile
import threading

from checklist import Client, ClientError, export_snapshot, make_server, new_credential_file, notify
from ledger import Ledger
from relay import Board


def demonstrate(out):
    output = Path(out).expanduser().absolute()
    if output.exists() and any(output.iterdir()):
        raise ClientError("Demo output must be a new or empty directory")
    output.mkdir(parents=True, exist_ok=True)
    admin_token = secrets.token_urlsafe(32)
    Ledger(output / "ledger-data").bootstrap(admin_token)
    server = make_server(output / "ledger-data", 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with tempfile.TemporaryDirectory(prefix="relay-demo-credentials-") as credential_dir:
            credentials = Path(credential_dir)
            admin_path = new_credential_file(credentials / "admin.token", admin_token)
            url = f"http://127.0.0.1:{server.server_address[1]}"
            admin = Client(url, admin_path)
            clients = {}
            for principal, role in (("implementer-a", "implementer"), ("verifier-b", "verifier")):
                token = secrets.token_urlsafe(32)
                path = new_credential_file(credentials / (principal + ".token"), token)
                admin.apply("principal", {"request_id": "register-" + principal,
                            "principal_id": principal, "role": role, "projects": ["demo"], "token": token})
                clients[role] = Client(url, path)
            checks = []
            for stage, dependency in (("mock", []), ("implementation", ["check-mock"]), ("test", ["check-implementation"])):
                checks.append({
                    "check_id": "check-" + stage, "entity_id": "mock-demo", "entity_label": "デモ一覧機能",
                    "entity_type": "feature", "stage": stage, "requirement_id": "req-demo",
                    "criterion_id": "accept-" + stage, "criterion_revision": "v1",
                    "expected_result": '提出JSONのempty_stateが文字列"empty"である（デモ条件）',
                    "required": True,
                    "baseline": {"target_revision": "demo-v1", "spec_revision": "v1", "contract_revision": "v1"},
                    "dependencies": dependency, "contributors": ["implementer-a"], "method": "artifact_inspection",
                })
            admin.apply("scope", {"request_id": "scope-v1", "project_id": "demo",
                                  "scope_revision": "v1", "reason": "架空の動作確認用スコープ", "checks": checks})
            generations = {}
            for role, principal in (("implementer", "implementer-a"), ("verifier", "verifier-b")):
                assigned = admin.apply("assign", {"request_id": "assign-" + role, "project_id": "demo",
                    "check_id": "check-mock", "role": role, "principal_id": principal,
                    "task_id": "task-" + role, "operation_id": "operation-" + role, "attempt_id": "attempt-" + role})
                generations[role] = assigned.get("owner_generation", assigned.get("assignment", {}).get("owner_generation"))
                if generations[role] is None:
                    raise AssertionError("Assignment response lacks owner_generation")
            step_results = []

            def revision():
                snap = admin.progress("demo")
                return next(row["check_revision"] for row in snap["checks"] if row["check_id"] == "check-mock")

            def common(role, rid):
                return {"request_id": rid, "project_id": "demo", "check_id": "check-mock",
                        "check_revision": revision(), "owner_generation": generations[role],
                        "attempt_id": "attempt-" + role}

            def upload(role, eid, kind, data):
                payload = common(role, "upload-" + eid)
                payload.update({"evidence_id": eid, "kind": kind, "name": eid + ".json",
                                "content_base64": base64.b64encode(json.dumps(data, ensure_ascii=False).encode()).decode()})
                clients[role].apply("evidence", payload)

            def submit(report_id, artifact_id):
                payload = common("implementer", "submit-" + report_id)
                payload.update({"report_id": report_id, "claim": "pass", "summary": "デモ担当の完了申告",
                                "artifact_ids": [artifact_id]})
                clients["implementer"].apply("submit", payload)

            def verify(report_id, verification_id, expected_pass):
                payload = common("verifier", "inspect-" + report_id)
                payload["report_id"] = report_id
                retrieved = clients["verifier"].apply("inspect", payload)
                actual = json.loads(base64.b64decode(retrieved["evidence"][0]["content_base64"]))
                passed = actual.get("empty_state") == "empty"
                assert passed is expected_pass
                note_id = "note-" + verification_id
                upload("verifier", note_id, "review_note", {"expected": "empty", "observed": actual.get("empty_state"), "pass": passed})
                payload = common("verifier", "verify-" + verification_id)
                payload.update({"verification_id": verification_id, "report_id": report_id,
                    "result": "pass" if passed else "fail", "method": "artifact_inspection",
                    "findings": "取得した固定JSONとデモ条件を比較した", "observed_result": json.dumps(actual, ensure_ascii=False),
                    "review_evidence_ids": [note_id]})
                clients["verifier"].apply("verify", payload)

            def snapshot(label, expected_status, verified_count):
                snap = admin.progress("demo")
                snap["demo"] = True
                row = next(row for row in snap["checks"] if row["check_id"] == "check-mock")
                assert row["display_status"] == expected_status, row
                assert snap["summary"]["verified"] == verified_count
                paths = export_snapshot(snap, output / label)
                step_results.append({"step": label, "status": row["display_status"],
                                     "verified": verified_count, "denominator": snap["summary"]["denominator"], **paths})

            upload("implementer", "artifact-v1", "artifact", {"empty_state": None})
            submit("report-v1", "artifact-v1")
            snapshot("01-review-pending", "review_pending", 0)
            verify("report-v1", "verification-fail", False)
            snapshot("02-changes-requested", "changes_requested", 0)
            payload = common("implementer", "self-approval-attempt")
            payload.update({"verification_id": "invalid-self", "report_id": "report-v1", "result": "pass",
                "method": "artifact_inspection", "findings": "自己承認を試すデモ", "observed_result": "claimed pass",
                "review_evidence_ids": []})
            self_approval_blocked = False
            try:
                clients["implementer"].apply("verify", payload)
            except ClientError:
                self_approval_blocked = True
            assert self_approval_blocked
            admin.apply("revise", {"request_id": "revise-v2", "project_id": "demo", "check_id": "check-mock",
                "baseline": {"target_revision": "demo-v2", "spec_revision": "v1", "contract_revision": "v1"},
                "criterion_revision": "v1", "expected_result": checks[0]["expected_result"], "reason": "誤ったデモ成果物を修正"})
            upload("implementer", "artifact-v2", "artifact", {"empty_state": "empty"})
            submit("report-v2", "artifact-v2")
            verify("report-v2", "verification-pass", True)
            snapshot("03-verified", "verified", 1)
            admin.apply("revise", {"request_id": "revise-v3", "project_id": "demo", "check_id": "check-mock",
                "baseline": {"target_revision": "demo-v3", "spec_revision": "v1", "contract_revision": "v2"},
                "criterion_revision": "v1", "expected_result": checks[0]["expected_result"], "reason": "契約更新後の失効を確認"})
            snapshot("04-stale", "stale", 0)
            relay_dir = output / "relay-data"
            notify(admin, "demo", relay_dir, ["coordinator"])
            before = len(Board(relay_dir).inbox("coordinator", "demo", unread=False, limit=1000)["messages"])
            notify(admin, "demo", relay_dir, ["coordinator"])
            after = len(Board(relay_dir).inbox("coordinator", "demo", unread=False, limit=1000)["messages"])
            assert before == after
            result = {"demo_only": True, "steps": step_results, "self_approval_blocked": self_approval_blocked,
                      "notification_retry_created_duplicates": False, "notification_count": after,
                      "external_api_calls": 0, "ai_processes_started": 0}
            (output / "demo-results.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            return result
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default="demo-output")
    args = parser.parse_args()
    try:
        print(json.dumps(demonstrate(args.out), ensure_ascii=False, indent=2))
        return 0
    except (ClientError, OSError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
