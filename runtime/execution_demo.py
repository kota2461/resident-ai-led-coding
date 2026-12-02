#!/usr/bin/env python3
"""Demonstrate registered checks and independent log review over real HTTP.

Runs two fixed, local toy checks on fictional artifacts. No model or external
API is called. The server is stopped and demo credentials removed on exit.
The execution adapter currently requires Linux/WSL or another POSIX host.
"""

from __future__ import annotations

import argparse
import base64
from contextlib import ExitStack
import json
import os
from pathlib import Path
import secrets
import select
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import urlencode

from checklist import (Client, ClientError, export_snapshot, make_server,
                       new_credential_file, parser as cli_parser, run as cli_run)
from ledger import Ledger
from make_registry import example_entry
from runner import run_once


def demonstrate(out, *, dispatch=False):
    if os.name != "posix":
        raise ClientError("Registered execution currently requires Linux/WSL; run this demo inside WSL")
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
        with tempfile.TemporaryDirectory(prefix="relay-execution-credentials-") as credential_dir, ExitStack() as services:
            credentials = Path(credential_dir)
            admin_path = new_credential_file(credentials / "admin.token", admin_token)
            url = f"http://127.0.0.1:{server.server_address[1]}"
            admin = Client(url, admin_path)
            clients = {}
            for role, principal in (("implementer", "implementer-a"),
                                    ("verifier", "verifier-b"), ("runner", "runner-service")):
                token = secrets.token_urlsafe(32)
                path = new_credential_file(credentials / (principal + ".token"), token)
                admin.apply("principal", {"request_id": "register-" + principal,
                    "principal_id": principal, "role": role, "projects": ["execution-demo"], "token": token})
                clients[role] = Client(url, path)
            entry = example_entry("execution-demo", "runner-service")
            registry_path = output / "registry.json"
            registry_path.write_text(json.dumps({"schema_version": 1, "commands": [entry]},
                                               ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            cli_run(cli_parser().parse_args([
                "--url", url, "--token-file", str(admin_path), "command-register",
                "--registry", str(registry_path), "--project", "execution-demo",
                "--command-id", "check-json", "--command-revision", "v1", "--request-id", "register-command",
            ]))
            definition = {
                "check_id": "check-empty-state", "entity_id": "mock-list", "entity_label": "架空の一覧機能",
                "entity_type": "feature", "stage": "test", "requirement_id": "req-empty",
                "criterion_id": "criterion-empty", "criterion_revision": "v1",
                "expected_result": '固定したJSONのempty_stateが文字列"empty"である（デモ条件）',
                "required": True,
                "baseline": {"target_revision": "demo-v1", "spec_revision": "v1", "contract_revision": "v1"},
                "dependencies": [], "contributors": ["implementer-a"], "method": "independent_rerun",
                "execution": {"command_id": "check-json", "command_revision": "v1"},
            }
            admin.apply("scope", {"request_id": "scope-v1", "project_id": "execution-demo",
                "scope_revision": "v1", "reason": "登録コマンドと実行ログの架空デモ", "checks": [definition]})
            generations = {}
            for role, principal in (("implementer", "implementer-a"), ("verifier", "verifier-b")):
                assignment = admin.apply("assign", {"request_id": "assign-" + role,
                    "project_id": "execution-demo", "check_id": "check-empty-state", "role": role,
                    "principal_id": principal, "task_id": "task-" + role, "operation_id": "op-" + role,
                    "attempt_id": "attempt-" + role})
                generations[role] = assignment["owner_generation"]
            steps = []
            dispatch_summary = {}
            if dispatch:
                daemon_argv = [
                    sys.executable, str(Path(__file__).with_name("dispatcher.py")), "--url", url,
                    "--token-file", str(clients["runner"].token_file), "--project", "execution-demo",
                    "--registry", str(registry_path), "--state-dir", str(output / "runner-state"),
                    "--interval", "1", "--max-runs", "1",
                ]
                daemon = subprocess.Popen(daemon_argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                          text=True, encoding="utf-8")
                cycles = []

                def stop_daemon():
                    if daemon.poll() is None:
                        daemon.terminate()
                    try:
                        stdout, stderr = daemon.communicate(timeout=20)
                    except subprocess.TimeoutExpired:
                        daemon.kill()
                        daemon.communicate()
                        raise ClientError("Demo dispatcher did not stop in time")
                    if daemon.returncode:
                        raise ClientError("Demo dispatcher exited unexpectedly: " + stderr[-400:])
                    cycles.extend(json.loads(line) for line in stdout.splitlines())

                services.callback(stop_daemon)
                if not select.select([daemon.stdout], [], [], 15)[0]:
                    raise ClientError("Demo dispatcher did not announce its first poll")
                first_cycle = json.loads(daemon.stdout.readline())
                assert first_cycle["attempted"] == 0 and not first_cycle["errors"]

            def target(role, request_id):
                snapshot = admin.progress("execution-demo")
                return {"request_id": request_id, "project_id": "execution-demo",
                        "check_id": "check-empty-state", "check_revision": snapshot["checks"][0]["check_revision"],
                        "owner_generation": generations[role], "attempt_id": "attempt-" + role}

            def upload(role, evidence_id, content):
                body = target(role, "upload-" + evidence_id)
                body.update(evidence_id=evidence_id, kind="artifact" if role == "implementer" else "review_note",
                            name=evidence_id + ".json", content_base64=base64.b64encode(
                                json.dumps(content, ensure_ascii=False).encode("utf-8")).decode("ascii"))
                return clients[role].apply("evidence", body)

            def submit_and_request(suffix, value):
                artifact_id, report_id, run_id = "artifact-" + suffix, "report-" + suffix, "run-" + suffix
                upload("implementer", artifact_id, {"empty_state": value})
                body = target("implementer", "submit-" + suffix)
                body.update(report_id=report_id, claim="pass", summary="架空の実装担当の申告", artifact_ids=[artifact_id])
                clients["implementer"].apply("submit", body)
                body = target("verifier", "request-run-" + suffix)
                body.update(report_id=report_id, run_id=run_id, command_id="check-json", command_revision="v1",
                            input_bindings={"input/result.json": artifact_id})
                clients["verifier"].apply("run_request", body)
                if dispatch:
                    deadline = time.monotonic() + 20
                    while get_run(run_id)["result"] is None:
                        if daemon.poll() is not None or time.monotonic() >= deadline:
                            raise ClientError("Demo dispatcher did not record the registered check")
                        time.sleep(0.1)
                else:
                    run_once(clients["runner"], registry_path, output / "runner-state", "execution-demo", run_id)
                return report_id, run_id

            def get_run(run_id):
                return admin.request("GET", "/v1/runs?" + urlencode({"project_id": "execution-demo", "run_id": run_id}))

            def inspect_artifact(report_id, suffix):
                body = target("verifier", "inspect-artifact-" + suffix)
                body["report_id"] = report_id
                return clients["verifier"].apply("inspect", body)

            def inspect_run(report_id, run_id, suffix):
                body = target("verifier", "inspect-run-" + suffix)
                retrieved = cli_run(cli_parser().parse_args([
                    "--url", url, "--token-file", str(clients["verifier"].token_file), "run-inspect",
                    "--project", body["project_id"], "--check", body["check_id"],
                    "--revision", str(body["check_revision"]), "--generation", str(body["owner_generation"]),
                    "--attempt", body["attempt_id"], "--request-id", body["request_id"],
                    "--report", report_id, "--run", run_id, "--out", str(output / ("logs-" + suffix)),
                ]))
                view = json.loads(Path(retrieved["record_file"]).read_text(encoding="utf-8"))
                stdout = Path(retrieved["stdout"]["local_path"]).read_bytes()
                actual = json.loads(stdout)
                return view, actual

            def verdict(report_id, run_id, suffix, result, note_id):
                body = target("verifier", "verify-" + suffix)
                body.update(report_id=report_id, run_id=run_id, verification_id="verification-" + suffix,
                            result=result, method="independent_rerun", findings="固定した実物と登録検査の終了結果・ログを照合",
                            observed_result=result, review_evidence_ids=[note_id])
                return clients["verifier"].apply("verify", body)

            def snapshot(label, expected_verified, expected_status=None):
                view = admin.progress("execution-demo")
                view["demo"] = True
                assert view["summary"]["verified"] == expected_verified, view
                if expected_status:
                    assert view["checks"][0]["display_status"] == expected_status, view
                paths = export_snapshot(view, output / label)
                steps.append({"step": label, "verified": expected_verified,
                              "status": view["checks"][0]["display_status"], **paths})

            failed_report, failed_run = submit_and_request("bad", None)
            assert get_run(failed_run)["result"]["outcome"] == "failed"
            inspect_artifact(failed_report, "bad")
            bad_view, bad_actual = inspect_run(failed_report, failed_run, "bad")
            assert bad_actual["ok"] is False and bad_view["result"]["exit_code"] == 2
            upload("verifier", "note-bad", {"observed": bad_actual, "exit_code": 2})
            verdict(failed_report, failed_run, "bad", "fail", "note-bad")
            snapshot("01-command-failed", 0, "changes_requested")

            admin.apply("revise", {"request_id": "revise-fixed", "project_id": "execution-demo",
                "check_id": "check-empty-state", "baseline": {"target_revision": "demo-v2",
                "spec_revision": "v1", "contract_revision": "v1"}, "criterion_revision": "v1",
                "expected_result": definition["expected_result"], "reason": "架空成果物の修正"})
            passed_report, passed_run = submit_and_request("good", "empty")
            assert get_run(passed_run)["result"]["outcome"] == "passed"
            snapshot("02-execution-passed", 0)
            inspect_artifact(passed_report, "good")
            upload("verifier", "note-before-log", {"purpose": "ログ未取得時の合格拒否を確認する架空の試行"})
            missing_log_receipt_rejected = False
            try:
                verdict(passed_report, passed_run, "before-log", "pass", "note-before-log")
            except ClientError as exc:
                if "409" not in str(exc):
                    raise
                missing_log_receipt_rejected = True
            assert missing_log_receipt_rejected
            good_view, good_actual = inspect_run(passed_report, passed_run, "good")
            assert good_actual["ok"] is True and good_view["result"]["exit_code"] == 0
            upload("verifier", "note-good", {"observed": good_actual, "exit_code": 0,
                "stdout_sha256": good_view["result"]["stdout"]["sha256"]})
            verdict(passed_report, passed_run, "good", "pass", "note-good")
            snapshot("03-independently-verified", 1, "verified")
            before_repeat = get_run(passed_run)
            if dispatch:
                services.close()
                runs = [run for cycle in cycles for run in cycle["runs"]]
                assert all(not cycle["errors"] for cycle in cycles)
                assert [(item["run_id"], item["outcome"]) for item in runs] == [
                    (failed_run, "failed"), (passed_run, "passed")]
                restart = subprocess.run([*daemon_argv, "--once"], check=True, capture_output=True,
                                         text=True, encoding="utf-8", timeout=20)
                after_restart = json.loads(restart.stdout)
                assert after_restart["attempted"] == 0 and not after_restart["errors"]
                dispatch_summary = {"mode": "automatic", "initial_queue_empty": True,
                                    "recorded": [{"run_id": item["run_id"], "outcome": item["outcome"]}
                                                 for item in runs], "after_restart_attempted": 0}
            else:
                run_once(clients["runner"], registry_path, output / "runner-state", "execution-demo", passed_run)
            after_repeat = get_run(passed_run)
            assert before_repeat["claim"] == after_repeat["claim"]
            assert before_repeat["result"] == after_repeat["result"]
            admin.apply("revise", {"request_id": "revise-contract", "project_id": "execution-demo",
                "check_id": "check-empty-state", "baseline": {"target_revision": "demo-v2",
                "spec_revision": "v1", "contract_revision": "v2"}, "criterion_revision": "v1",
                "expected_result": definition["expected_result"], "reason": "契約変更後に旧runが現行合格へ流用されないことを確認"})
            snapshot("04-stale", 0, "stale")
            assert get_run(passed_run)["current"] is False
            result = {"demo_only": True, "steps": steps, "registered_runs": 2,
                      "missing_log_receipt_rejected": missing_log_receipt_rejected,
                      "repeat_run_preserved_claim_and_result": True, "old_run_current_after_revision": False,
                      "external_api_calls": 0, "ai_processes_started": 0}
            if dispatch:
                result["dispatch"] = dispatch_summary
            (output / "demo-results.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            return result
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default=".local/execution-demo")
    parser.add_argument("--dispatch", action="store_true",
                        help="Start a real dispatcher process before submitting the checks")
    args = parser.parse_args()
    try:
        print(json.dumps(demonstrate(args.out, dispatch=args.dispatch), ensure_ascii=False, indent=2))
        return 0
    except (ClientError, OSError, ValueError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
