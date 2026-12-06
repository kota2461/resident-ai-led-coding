"""Local HTTP/CLI acceptance tests. Temporary files and loopback only.

Core state-transition coverage lives in test_ledger.py; these tests check the
actual transport, command-line wiring, snapshots, safe downloads, and notices.
"""

import base64
import contextlib
import http.client
import io
import json
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
from urllib.parse import parse_qs, urlsplit

import checklist
from relay import Board


SCRIPT = Path(__file__).with_name("checklist.py")


class ChecklistTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="relay-http-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.data = self.root / "service"
        self.admin_file = self.root / "admin.token"
        self.sequence = 0
        initialized = self.cli("init", "--data", str(self.data), "--admin-token-out", str(self.admin_file))
        self.admin = self.admin_file.read_text(encoding="utf-8").strip()
        self.assertNotIn(self.admin, json.dumps(initialized))
        self.tokens = {"admin": self.admin, "impl": "http-test-implementer-" + "x" * 40,
                       "verifier": "http-test-verifier-" + "y" * 40, "viewer": "http-test-viewer-" + "z" * 40}
        self.token_files = {"admin": self.admin_file}
        for name in ("impl", "verifier", "viewer"):
            path = self.root / (name + ".token")
            path.write_text(self.tokens[name], encoding="utf-8")
            self.token_files[name] = path

    def cli(self, *args, ok=True):
        result = subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True,
                                text=True, encoding="utf-8", timeout=20)
        if not ok:
            self.assertNotEqual(result.returncode, 0, "Invalid CLI request was accepted")
            return result
        self.assertEqual(result.returncode, 0, result.stderr[:1000])
        return json.loads(result.stdout)

    @contextlib.contextmanager
    def server(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        process = subprocess.Popen([sys.executable, str(SCRIPT), "serve", "--data", str(self.data), "--port", str(port)],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            deadline = time.monotonic() + 8
            while True:
                if process.poll() is not None:
                    _, error = process.communicate()
                    self.fail("Server stopped: " + error.decode("utf-8", errors="replace")[:1000])
                try:
                    if self.request(port, "GET", "/health", who=None)[0] == 200:
                        break
                except (OSError, http.client.HTTPException):
                    pass
                if time.monotonic() >= deadline:
                    self.fail("Server did not become ready")
                time.sleep(0.1)
            yield port
        finally:
            process.terminate()
            try:
                process.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate(timeout=5)

    def request(self, port, method, route, payload=None, who="admin", headers=None, raw=None):
        request_headers = {}
        if who is not None:
            request_headers["Authorization"] = "Bearer " + self.tokens[who]
        body = raw
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        if body is not None:
            request_headers["Content-Type"] = "application/json"
        request_headers.update(headers or {})
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=8)
        try:
            connection.request(method, route, body=body, headers=request_headers)
            response = connection.getresponse()
            content = response.read()
            return response.status, json.loads(content) if content else None
        finally:
            connection.close()

    def op(self, port, operation, payload, who="admin"):
        self.sequence += 1
        value = dict(payload, request_id="http-request-" + str(self.sequence))
        status, result = self.request(port, "POST", "/v1/" + operation, value, who)
        self.assertIn(status, (200, 201), str(result)[:1000])
        return result

    def setup_project(self, port):
        for name, principal, role in (("impl", "impl-a", "implementer"), ("verifier", "verify-a", "verifier"), ("viewer", "viewer-a", "viewer")):
            self.op(port, "principal", {"principal_id": principal, "role": role, "projects": ["demo"], "token": self.tokens[name]})
        definition = {"check_id": "check-a", "entity_id": "mock-a", "entity_label": "日本語の表示対象",
                      "entity_type": "feature", "stage": "implementation", "requirement_id": "req-a",
                      "criterion_id": "criterion-a", "criterion_revision": "v1", "expected_result": "固定した実物を確認する",
                      "required": True, "baseline": {"target_revision": "v1", "spec_revision": "v1", "contract_revision": "v1"},
                      "dependencies": [], "contributors": ["impl-a"], "method": "artifact_inspection"}
        self.op(port, "scope", {"project_id": "demo", "scope_revision": "scope-v1", "reason": "HTTP検証", "checks": [definition]})
        return definition

    def client(self, port, who, *args, **kwargs):
        return self.cli("--url", "http://127.0.0.1:" + str(port), "--token-file", str(self.token_files[who]), *args, **kwargs)

    def test_http_identity_and_browser_guards(self):
        with self.server() as port:
            definition = self.setup_project(port)
            route = "/v1/progress?project_id=demo"
            self.assertEqual(self.request(port, "GET", route, who=None)[0], 401)
            legacy_token = Board(self.data).token()
            self.assertEqual(self.request(port, "GET", route, headers={"Authorization": "Bearer " + legacy_token})[0], 401)
            self.assertEqual(self.request(port, "GET", route, headers={"Host": "evil.invalid"})[0], 403)
            self.assertEqual(self.request(port, "GET", route, headers={"Origin": "https://evil.invalid"})[0], 403)
            self.assertEqual(self.request(port, "GET", "/v1/progress?project_id=other", who="viewer")[0], 403)
            status, progress = self.request(port, "GET", route, who="viewer")
            self.assertEqual(status, 200)
            self.assertEqual(progress["summary"]["verified"], 0)
            payload = {"request_id": "viewer-write", "project_id": "demo", "scope_revision": "v2", "reason": "forbidden", "checks": [definition]}
            self.assertEqual(self.request(port, "POST", "/v1/scope", payload, who="viewer")[0], 403)
            for token in self.tokens.values():
                self.assertNotIn(token, json.dumps(progress))

    def test_http_rejects_duplicate_json_templates_and_invalid_queries(self):
        with self.server() as port:
            self.setup_project(port)
            raw = b'{"request_id":"dup-a","request_id":"dup-b","project_id":"demo"}'
            self.assertEqual(self.request(port, "POST", "/v1/start", raw=raw)[0], 400)
            self.assertEqual(self.request(port, "POST", "/v1/scope", {"request_id": "template", "template_only": True})[0], 400)
            for route in ("/v1/progress?project_id=demo&project_id=other", "/v1/progress?project_id=../escape",
                          "/v1/events?project_id=demo&after=not-a-number"):
                with self.subTest(route=route):
                    self.assertEqual(self.request(port, "GET", route)[0], 400)
            self.assertEqual(self.request(port, "POST", "/v1/start", raw=b"not json")[0], 400)
            status, before = self.request(port, "GET", "/v1/progress?project_id=demo")
            self.assertEqual(status, 200)
            self.assertEqual(before["summary"]["verified"], 0)
            self.assertEqual(len(before["checks"]), 1)

    def test_dispatch_queue_validates_credentials_project_and_cursor(self):
        with self.server() as port:
            self.setup_project(port)
            self.tokens["runner"] = "http-test-runner-" + "r" * 40
            self.op(port, "principal", {"principal_id": "runner-a", "role": "runner",
                                        "projects": ["demo"], "token": self.tokens["runner"]})
            route = "/v1/dispatch-queue?project_id=demo"
            self.assertEqual(self.request(port, "GET", route, who=None)[0], 401)
            self.assertEqual(self.request(port, "GET", route, who="viewer")[0], 403)
            self.assertEqual(self.request(port, "GET", route.replace("=demo", "=other"), who="runner")[0], 403)
            for suffix in ("&limit=0", "&limit=101", "&limit=xx", "&after=-1",
                           "&after=9999999999999999999", "&after=1&after=2", "&runner_principal_id=someone"):
                with self.subTest(suffix=suffix):
                    self.assertEqual(self.request(port, "GET", route + suffix, who="runner")[0], 400)
            status, page = self.request(port, "GET", route, who="runner")
            self.assertEqual(status, 200)
            self.assertEqual(page["items"], [])

    def test_cli_principal_request_progress_and_read_only_export(self):
        with self.server() as port:
            self.setup_project(port)
            additional = self.root / "new-viewer.token"
            added = self.client(port, "admin", "principal-add", "--principal", "extra-viewer", "--role", "viewer", "--project", "demo", "--token-out", str(additional))
            token = additional.read_text(encoding="utf-8").strip()
            self.assertGreaterEqual(len(token), 32)
            self.assertNotIn(token, json.dumps(added))
            self.client(port, "admin", "principal-add", "--principal", "another-viewer", "--role", "viewer", "--project", "demo", "--token-out", str(additional), ok=False)
            payload_file = self.root / "assignment.json"
            payload_file.write_text(json.dumps({"request_id": "cli-assignment", "project_id": "demo", "check_id": "check-a",
                "role": "implementer", "principal_id": "impl-a", "task_id": "task-a", "operation_id": "op-a", "attempt_id": "attempt-a"}), encoding="utf-8")
            assigned = self.client(port, "admin", "request", "assign", "--json", str(payload_file))
            self.assertGreaterEqual(assigned["owner_generation"], 1)
            progress = self.client(port, "viewer", "progress", "--project", "demo")
            self.assertEqual(progress["summary"]["required_total"], 1)
            output = self.root / "export"
            self.client(port, "viewer", "export", "--project", "demo", "--out", str(output))
            exported = json.loads((output / "progress.json").read_text(encoding="utf-8"))
            markdown = (output / "progress.md").read_text(encoding="utf-8")
            visible_text = re.sub(r"\\([!-/:-@\[-`{-~])", r"\1", markdown)
            self.assertEqual(exported["sync_state"], "snapshot")
            self.assertIn(str(exported["snapshot_id"]), visible_text)
            self.assertIn(exported["as_of"], visible_text)
            self.assertIn("日本語の表示対象", visible_text)
            exported["summary"]["verified"] = 999
            exported["summary"]["complete"] = True
            (output / "progress.json").write_text(json.dumps(exported), encoding="utf-8")
            current = self.client(port, "viewer", "progress", "--project", "demo")
            self.assertEqual(current["summary"]["verified"], 0)
            self.assertFalse(current["summary"]["complete"])

    def test_cli_inspect_download_uses_safe_ids_not_supplied_name(self):
        with self.server() as port:
            self.setup_project(port)
            assignments = {}
            for role, principal in (("implementer", "impl-a"), ("verifier", "verify-a")):
                assignments[role] = self.op(port, "assign", {"project_id": "demo", "check_id": "check-a", "role": role,
                    "principal_id": principal, "task_id": "task-" + role, "operation_id": "op-" + role, "attempt_id": "attempt-" + role})
            _, snapshot = self.request(port, "GET", "/v1/progress?project_id=demo")
            revision = snapshot["checks"][0]["check_revision"]
            target = {"project_id": "demo", "check_id": "check-a", "check_revision": revision,
                      "owner_generation": assignments["implementer"]["owner_generation"], "attempt_id": "attempt-implementer"}
            original = "安全なファイル名で取得する実物".encode("utf-8")
            escape_name = self.root.name + "-escape.txt"
            self.op(port, "evidence", dict(target, evidence_id="safe-evidence", kind="artifact", name="../../" + escape_name,
                                           content_base64=base64.b64encode(original).decode("ascii")), "impl")
            self.op(port, "submit", dict(target, report_id="report-a", claim="pass", summary="実物提出", artifact_ids=["safe-evidence"]), "impl")
            output = self.root / "download"
            result = self.client(port, "verifier", "inspect", "--project", "demo", "--check", "check-a", "--revision", str(revision),
                                 "--generation", str(assignments["verifier"]["owner_generation"]), "--attempt", "attempt-verifier", "--report", "report-a", "--out", str(output))
            files = [path for path in output.rglob("*") if path.is_file()]
            self.assertTrue(any(path.read_bytes() == original for path in files))
            self.assertFalse((self.root / escape_name).exists())
            self.assertFalse((self.root.parent / escape_name).exists())
            for path in files:
                self.assertIn(output.resolve(), path.resolve().parents)
            self.assertNotIn(self.tokens["verifier"], json.dumps(result))

    def test_relay_notification_retry_is_idempotent(self):
        with self.server() as port:
            self.setup_project(port)
            relay_data = self.root / "relay"
            self.client(port, "admin", "notify", "--project", "demo", "--relay-data", str(relay_data), "--to", "coordinator")
            first = {path.name: path.read_bytes() for path in (relay_data / "messages").glob("*.json")}
            self.assertTrue(first)
            self.client(port, "admin", "notify", "--project", "demo", "--relay-data", str(relay_data), "--to", "coordinator")
            second = {path.name: path.read_bytes() for path in (relay_data / "messages").glob("*.json")}
            self.assertEqual(first, second)
            for raw in first.values():
                message = json.loads(raw)
                self.assertEqual(message["from"], "ledger-service")
                self.assertIn("coordinator", message["to"])

    def test_cli_principal_revoke_blocks_subsequent_http_access(self):
        # CLI の principal-revoke で失効したトークンが直後から HTTP 401 で拒否されることを検証する。
        with self.server() as port:
            self.setup_project(port)
            self.assertEqual(self.request(port, "GET", "/v1/progress?project_id=demo", who="viewer")[0], 200)
            revoked = self.client(port, "admin", "principal-revoke", "--principal", "viewer-a",
                                  "--reason", "ローテーションのため失効")
            self.assertTrue(revoked["revoked"])
            self.assertEqual(self.request(port, "GET", "/v1/progress?project_id=demo", who="viewer")[0], 401)

    def test_cli_question_lifecycle_and_export_generates_questions_markdown(self):
        # CLI 経由の質問起票・一覧・export(questions.md/json 生成)・回答反映と Markdown エスケープを検証する。
        with self.server() as port:
            self.setup_project(port)
            opened = self.client(
                port, "impl", "question-open", "--project", "demo", "--id", "q-ui-1",
                "--check", "check-a", "--mode", "blocking", "--title", "エラー表示形式 <script>",
                "--question", "エラー時の表示形式を選んでください",
                "--option", "a:トースト通知:画面右上に表示",
                "--option", "b:モーダル:確認ボタン付きで表示",
                "--recommended", "a", "--default-behavior", "check-a のみ保留",
                "--impact", "check-a のみ影響",
            )
            self.assertEqual(opened["question_id"], "q-ui-1")
            out_open = self.root / "export-open"
            exported = self.client(port, "viewer", "export", "--project", "demo", "--out", str(out_open))
            self.assertEqual(exported["open_questions"], 1)
            progress_md = (out_open / "progress.md").read_text(encoding="utf-8")
            questions_md = (out_open / "questions.md").read_text(encoding="utf-8")
            questions_json = json.loads((out_open / "questions.json").read_text(encoding="utf-8"))
            self.assertIn("ユーザー回答待ち: 1件", progress_md)
            self.assertIn("q-ui-1", questions_md)
            self.assertNotIn("<script>", questions_md)
            self.assertIn("&lt;script&gt;", questions_md)
            self.assertEqual(questions_json["summary"]["blocking_open"], 1)
            answered = self.client(
                port, "admin", "question-answer", "--project", "demo", "--id", "q-ui-1",
                "--status", "answered", "--select", "a", "--answer", "トースト通知を採用",
                "--decided-by", "user",
            )
            self.assertEqual(answered["status"], "answered")
            out_closed = self.root / "export-closed"
            exported_closed = self.client(port, "viewer", "export", "--project", "demo", "--out", str(out_closed))
            self.assertEqual(exported_closed["open_questions"], 0)
            closed_md = (out_closed / "questions.md").read_text(encoding="utf-8")
            self.assertIn("現在、ユーザー回答待ちの質問はありません。", closed_md)
            self.assertIn("トースト通知を採用", closed_md)
            # HTTP 認証・認可・クエリ検査および CLI 空文字引数・不正 --option 形式のエラー境界を検証する。
            self.assertEqual(self.request(port, "GET", "/v1/questions?project_id=demo", who=None)[0], 401)
            self.assertEqual(self.request(port, "GET", "/v1/questions?project_id=other", who="viewer")[0], 403)
            for bad_route in ("/v1/questions", "/v1/questions?project_id=demo&unknown=1",
                              "/v1/questions?project_id=demo&project_id=demo"):
                self.assertEqual(self.request(port, "GET", bad_route, who="viewer")[0], 400)
            self.client(
                port, "impl", "question-open", "--project", "demo", "--id", "q-bad-opt",
                "--mode", "blocking", "--title", "bad", "--question", "q",
                "--option", "broken-format", "--default-behavior", "hold", "--impact", "none", ok=False,
            )
            self.client(
                port, "impl", "question-open", "--project", "demo", "--id", "q-empty-check",
                "--check", "", "--mode", "blocking", "--title", "bad", "--question", "q",
                "--option", "a:label:sum", "--default-behavior", "hold", "--impact", "none", ok=False,
            )


class ChecklistPollingTests(unittest.TestCase):
    """Narrow client-side regressions; mock only transport and sleeping."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="relay-poll-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def snapshot(self):
        return {
            "project_id": "demo", "scope_revision": "scope-v1", "snapshot_id": "demo:8",
            "as_of": "2026-11-30T01:02:03Z", "source_last_updated_at": "2026-11-30T01:02:00Z",
            "sync_state": "live", "checks": [], "entities": [],
            "summary": {"required_total": 2, "verified": 1, "not_applicable": 0,
                        "denominator": 2, "percent": 50, "complete": False,
                        "status_counts": {"verified": 1, "review_pending": 1}},
        }

    def watch_args(self, output, cycles, relay=None):
        args = ["--url", "http://127.0.0.1:8766", "--token-file", str(self.root / "unused.token"),
                "watch", "--project", "demo", "--out", str(output), "--interval", "1", "--cycles", str(cycles)]
        if relay is not None:
            args.extend(["--relay-data", str(relay)])
        return args

    def test_notify_paginates_long_project_and_canonical_retry_is_idempotent(self):
        project = "p" * 128
        visited = []

        def event(sequence):
            return {"sequence": sequence, "project_id": project, "operation": "submit",
                    "check_id": "check-a", "created_at": "2026-11-30T01:02:03Z",
                    "payload": {"private_marker": "must-not-be-forwarded"}}

        def request(method, route):
            self.assertEqual(method, "GET")
            parsed = urlsplit(route)
            self.assertEqual(parsed.path, "/v1/events")
            query = parse_qs(parsed.query)
            self.assertEqual(query["project_id"], [project])
            after = int(query["after"][0])
            visited.append(after)
            if after == 0:
                return {"events": [event(1), event(2)], "next_after": 2, "has_more": True}
            self.assertEqual(after, 2)
            return {"events": [event(3)], "next_after": 3, "has_more": False}

        client = mock.Mock(spec=checklist.Client)
        client.request.side_effect = request
        relay = self.root / "relay"
        first_result = checklist.notify(client, project.upper(), relay, ["Verifier", "coordinator", "verifier"])
        first = {path.name: path.read_bytes() for path in (relay / "messages").glob("*.json")}
        self.assertEqual(len(first), 3)
        self.assertEqual(first_result["next_after"], 3)
        self.assertEqual(first_result["delivered_or_already_present"], 3)
        checklist.notify(client, project, relay, ["COORDINATOR", "verifier"])
        second = {path.name: path.read_bytes() for path in (relay / "messages").glob("*.json")}
        self.assertEqual(visited, [0, 2, 0, 2])
        self.assertEqual(first, second)
        references = set()
        for raw in first.values():
            message = json.loads(raw)
            self.assertLessEqual(len(message["id"]), 128)
            self.assertEqual(message["project"], project)
            self.assertEqual(message["to"], ["coordinator", "verifier"])
            self.assertNotIn("must-not-be-forwarded", raw.decode("utf-8"))
            references.update(message["refs"])
        self.assertEqual(references, {"ledger:" + project + ":event:" + str(i) for i in (1, 2, 3)})

    def test_watch_offline_keeps_last_source_snapshot_timestamp(self):
        snapshot = self.snapshot()
        client = mock.Mock(spec=checklist.Client)
        client.progress.side_effect = [snapshot, checklist.ClientError("service unavailable")]
        output = self.root / "offline-export"
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(checklist, "Client", return_value=client), \
                mock.patch.object(checklist.time, "sleep") as sleeping, \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            result = checklist.main(self.watch_args(output, cycles=2))
        self.assertEqual(result, 0)
        self.assertEqual(client.progress.call_count, 2)
        sleeping.assert_called_once_with(1)
        exported = json.loads((output / "progress.json").read_text(encoding="utf-8"))
        self.assertEqual(exported["sync_state"], "offline")
        for key in ("as_of", "snapshot_id", "scope_revision", "source_last_updated_at", "summary"):
            self.assertEqual(exported[key], snapshot[key])
        self.assertEqual(snapshot["sync_state"], "live")
        self.assertNotEqual(exported["exported_at"], exported["as_of"])
        markdown = (output / "progress.md").read_text(encoding="utf-8")
        visible_text = re.sub(r"\\([!-/:-@\[-`{-~])", r"\1", markdown)
        self.assertIn(snapshot["as_of"], visible_text)
        self.assertIn("接続失敗・更新未取得", visible_text)
        self.assertEqual(json.loads(stdout.getvalue())["sync_state"], "snapshot")
        failure = json.loads(stderr.getvalue())
        self.assertEqual(failure["sync_state"], "offline")
        self.assertEqual(failure["last_good_as_of"], snapshot["as_of"])

    def test_watch_notification_failure_does_not_mark_progress_offline(self):
        snapshot = self.snapshot()
        client = mock.Mock(spec=checklist.Client)
        client.progress.return_value = snapshot
        output = self.root / "notification-export"
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(checklist, "Client", return_value=client), \
                mock.patch.object(checklist, "notify", side_effect=checklist.ClientError("relay unavailable")), \
                mock.patch.object(checklist.time, "sleep") as sleeping, \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            result = checklist.main(self.watch_args(output, cycles=1, relay=self.root / "relay"))
        self.assertEqual(result, 0)
        sleeping.assert_not_called()
        exported = json.loads((output / "progress.json").read_text(encoding="utf-8"))
        self.assertEqual(exported["sync_state"], "snapshot")
        self.assertEqual(exported["as_of"], snapshot["as_of"])
        self.assertEqual(exported["summary"], snapshot["summary"])
        self.assertEqual(stderr.getvalue(), "")
        response = json.loads(stdout.getvalue())
        self.assertEqual(response["sync_state"], "snapshot")
        self.assertFalse(response["notification"]["delivered"])
        self.assertIn("relay unavailable", response["notification"]["error"])

    def test_watch_export_failure_does_not_crash_loop_and_advances_notify_cursor(self):
        # 書き出し失敗で常駐ループが落ちないことと、notify の after カーソルが引き継がれることを検証する。
        snapshot = self.snapshot()
        client = mock.Mock(spec=checklist.Client)
        client.progress.return_value = snapshot
        output = self.root / "watch-resilience"
        stdout, stderr = io.StringIO(), io.StringIO()
        real_export = checklist.export_snapshot
        export_calls = 0

        def flaky_export(snap, out, state="snapshot"):
            nonlocal export_calls
            export_calls += 1
            if export_calls == 1:
                raise checklist.ClientError("temporary export lock busy")
            return real_export(snap, out, state=state)

        after_calls = []

        def fake_notify(cli, project, relay_data, recipients, after=0):
            after_calls.append(after)
            return {"delivered_or_already_present": 1, "next_after": after + 5}

        with mock.patch.object(checklist, "Client", return_value=client), \
                mock.patch.object(checklist, "export_snapshot", side_effect=flaky_export), \
                mock.patch.object(checklist, "notify", side_effect=fake_notify), \
                mock.patch.object(checklist.time, "sleep"), \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            result = checklist.main(self.watch_args(output, cycles=3, relay=self.root / "relay"))
        self.assertEqual(result, 0)
        self.assertEqual(export_calls, 3)
        self.assertEqual(after_calls, [0, 5])
        err_record = json.loads(stderr.getvalue())
        self.assertEqual(err_record["sync_state"], "export_failed")
        lines = [json.loads(line) for line in stdout.getvalue().splitlines()]
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[-1]["notification"]["next_after"], 10)

    @unittest.skipUnless(os.name == "posix", "SIGTERM graceful shutdown requires POSIX")
    def test_serve_handles_sigterm_gracefully(self):
        # checklist.py serve が SIGTERM で異常終了せず終了コード 0 で停止することを検証する。
        data_dir = self.root / "sigterm-service"
        admin_file = self.root / "sigterm-admin.token"
        subprocess.run([sys.executable, str(SCRIPT), "init", "--data", str(data_dir),
                        "--admin-token-out", str(admin_file)], check=True, capture_output=True)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        process = subprocess.Popen([sys.executable, str(SCRIPT), "serve", "--data", str(data_dir), "--port", str(port)],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            ready = process.stdout.readline()
            self.assertIn("listening", ready)
            process.send_signal(signal.SIGTERM)
            _, stderr = process.communicate(timeout=5)
            self.assertEqual(process.returncode, 0, stderr)
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=5)


if __name__ == "__main__":
    unittest.main(verbosity=2)
