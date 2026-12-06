#!/usr/bin/env python3
"""1枠時分割（time_slice）および2枠たすき掛け（cross_review）の実HTTP通しデモ。

外部APIキー不要・Python標準ライブラリのみ。実際のローカルHTTP台帳サーバーと
別プロセスで起動するモックワーカーアダプターを使い、最小権限・セッション分離・
非停止ユーザー質問キューの動作を確認する。
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import secrets
import sys
import tempfile
import threading

from checklist import Client, ClientError, export_snapshot, make_server, new_credential_file
from ledger import Ledger
from orchestrator import Orchestrator, load_config


ADAPTER = Path(__file__).resolve().parent / "examples" / "mock_worker_adapter.py"


def _definition(check_id, entity_id, label, dependencies=None):
    return {
        "check_id": check_id,
        "entity_id": entity_id,
        "entity_label": label,
        "entity_type": "feature",
        "stage": "implementation",
        "requirement_id": "req-" + check_id,
        "criterion_id": "criterion-" + check_id,
        "criterion_revision": "v1",
        "expected_result": "empty_state が 'empty' の JSON 成果物を提出すること（デモ条件）",
        "required": True,
        "baseline": {"target_revision": "demo-v1", "spec_revision": "v1", "contract_revision": "v1"},
        "dependencies": dependencies or [],
        "contributors": [],
        "method": "artifact_inspection",
    }


def demonstrate(out, *, mode="cross_review"):
    output = Path(out).expanduser().absolute()
    if output.exists() and any(output.iterdir()):
        raise ClientError("Demo output must be a new or empty directory")
    output.mkdir(parents=True, exist_ok=True, mode=0o700)

    admin_token = secrets.token_urlsafe(32)
    Ledger(output / "ledger-data").bootstrap(admin_token)
    server = make_server(output / "ledger-data", 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with tempfile.TemporaryDirectory(prefix="orch-demo-creds-") as cred_dir:
            creds = Path(cred_dir)
            url = f"http://127.0.0.1:{server.server_address[1]}"
            admin_path = new_credential_file(creds / "admin.token", admin_token)
            admin = Client(url, admin_path)

            principals = [("coord", "coordinator"), ("impl-a", "implementer"), ("verify-a", "verifier")]
            if mode == "cross_review":
                principals.extend([("impl-b", "implementer"), ("verify-b", "verifier")])

            token_paths = {}
            for pid, role in principals:
                tok = secrets.token_urlsafe(32)
                path = new_credential_file(creds / f"{pid}.token", tok)
                admin.apply("principal", {
                    "request_id": f"reg-{pid}", "principal_id": pid,
                    "role": role, "projects": ["orch-demo"], "token": tok,
                })
                token_paths[pid] = path

            checks = [
                _definition("check-alpha", "mock-alpha", "一覧モックA"),
                _definition("check-beta", "mock-beta", "詳細モックB"),
            ]
            admin.apply("scope", {
                "request_id": "scope-v1", "project_id": "orch-demo",
                "scope_revision": "v1", "reason": f"オーケストレーター {mode} デモ",
                "checks": checks,
            })

            marker_dir = output / "question-markers"
            python_exe = str(Path(sys.executable).resolve())

            def _impl_argv(with_question):
                argv = [python_exe, str(ADAPTER), "--role", "implementer"]
                if with_question:
                    argv.extend(["--ask-question-check", "check-alpha", "--question-marker-dir", str(marker_dir)])
                return argv

            workers = [
                {
                    "worker_id": "agent-a",
                    "implementer": {
                        "principal_id": "impl-a", "token_file": str(token_paths["impl-a"]),
                        "argv": _impl_argv(mode == "cross_review"), "timeout_seconds": 30,
                    },
                    "verifier": {
                        "principal_id": "verify-a", "token_file": str(token_paths["verify-a"]),
                        "argv": [python_exe, str(ADAPTER), "--role", "verifier"], "timeout_seconds": 30,
                    },
                }
            ]
            if mode == "cross_review":
                workers.append({
                    "worker_id": "agent-b",
                    "implementer": {
                        "principal_id": "impl-b", "token_file": str(token_paths["impl-b"]),
                        "argv": _impl_argv(False), "timeout_seconds": 30,
                    },
                    "verifier": {
                        "principal_id": "verify-b", "token_file": str(token_paths["verify-b"]),
                        "argv": [python_exe, str(ADAPTER), "--role", "verifier"], "timeout_seconds": 30,
                    },
                })

            config_path = output / "orchestrator-config.json"
            config_path.write_text(json.dumps({
                "schema_version": 1, "project_id": "orch-demo", "url": url,
                "mode": mode, "batch_limit": 2,
                "coordinator_token_file": str(token_paths["coord"]),
                "workers": workers,
            }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

            orch = Orchestrator(load_config(config_path), output / "orch-state")
            cycles = []
            coord = Client(url, token_paths["coord"])

            # 進行: cross_review では check-alpha が質問待ちになっても check-beta が先に verified まで完了する。
            mid_snapshot = None
            for _ in range(10):
                cycle = orch.run_cycle(max_tasks=4)
                cycles.append(cycle)
                if cycle["status"] == "waiting_for_user":
                    mid_snapshot = coord.progress("orch-demo")
                    export_snapshot(mid_snapshot, output / "01-waiting-for-user",
                                    questions_snapshot=coord.questions("orch-demo"))
                    # ユーザーが質問に回答した想定で進行役が回答を登録。
                    for q in cycle["open_questions"]:
                        coord.apply("question_answer", {
                            "request_id": f"ans-{q['question_id']}",
                            "project_id": "orch-demo",
                            "question_id": q["question_id"],
                            "status": "answered",
                            "selected_option": "a",
                            "answer": "A案（empty）で確定してください",
                            "decided_by": "user",
                        })
                    continue
                if cycle["complete"]:
                    break

            final_snapshot = coord.progress("orch-demo")
            final_questions = coord.questions("orch-demo")
            export_snapshot(final_snapshot, output / "02-complete", questions_snapshot=final_questions)

            all_actions = [a for c in cycles for a in c["actions"]]
            result = {
                "demo_only": True,
                "mode": mode,
                "complete": final_snapshot["summary"]["complete"],
                "verified": final_snapshot["summary"]["verified"],
                "denominator": final_snapshot["summary"]["denominator"],
                "actions": [
                    {"check_id": a["check_id"], "role": a["role"],
                     "worker_id": a["worker_id"], "principal_id": a["principal_id"], "ok": a["ok"]}
                    for a in all_actions
                ],
                "mid_waiting_verified": mid_snapshot["summary"]["verified"] if mid_snapshot else None,
                "open_questions_after": final_questions["summary"]["open"],
                "answered_questions_after": final_questions["summary"]["answered"],
            }
            (output / "orchestrator-demo-results.json").write_text(
                json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            return result
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=["time_slice", "cross_review"], default="cross_review")
    parser.add_argument("--out", required=True)
    args = parser.parse_args()
    try:
        print(json.dumps(demonstrate(args.out, mode=args.mode), ensure_ascii=False, indent=2))
        return 0
    except (ClientError, OSError, ValueError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
