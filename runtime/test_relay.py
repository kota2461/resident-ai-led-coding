"""Black-box checks for the local AI relay; uses only the Python standard library.

Run: python -m unittest -v test_relay.py
The suite uses temporary directories and does not touch a real relay-data folder.
"""

import concurrent.futures
import contextlib
import http.client
import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest


SCRIPT = Path(__file__).with_name("relay.py")


class RelayTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="ai-relay-test-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.data = self.root / "data"
        self.cli("init")

    def cli(self, *arguments, ok=True):
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "--data", str(self.data), *arguments],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=20,
        )
        if not ok:
            self.assertNotEqual(result.returncode, 0, "Invalid request was accepted")
            return result
        self.assertEqual(result.returncode, 0, result.stderr[:1000])
        return json.loads(result.stdout)

    def post(self, **overrides):
        values = {
            "sender": "codex",
            "recipients": ["claude"],
            "project": "demo",
            "task": "T1",
            "kind": "handoff",
            "body": "日本語の引き継ぎです。変更点と確認結果を共有します。",
        }
        values.update(overrides)
        args = ["post", "--from", values["sender"]]
        for recipient in values["recipients"]:
            args.extend(["--to", recipient])
        for field in ("project", "task", "kind", "body"):
            args.extend(["--" + field, values[field]])
        if "id" in values:
            args.extend(["--id", values["id"]])
        if "reply_to" in values:
            args.extend(["--reply-to", values["reply_to"]])
        for reference in values.get("refs", []):
            args.extend(["--ref", reference])
        return self.cli(*args)

    def inbox(self, agent="claude", *extra):
        return self.cli("inbox", "--agent", agent, *extra)["messages"]

    def test_japanese_round_trip_and_read_is_explicit(self):
        body = "変更点：入力検証を修正\n確認結果：3件成功\n次の依頼：差分をレビューしてください。"
        message = self.post(body=body, refs=["src/parser.py", "commit:abc123"])
        self.assertEqual(message["body"], body)
        self.assertEqual(message["from"], "codex")
        self.assertEqual(message["to"], ["claude"])
        self.assertEqual(message["schema_version"], 1)
        self.assertEqual(self.cli("show", "--id", message["id"]), message)
        self.assertEqual(self.inbox()[0]["id"], message["id"])
        self.assertEqual(self.inbox()[0]["id"], message["id"], "Reading marked the message read")
        self.cli("ack", "--agent", "claude", "--id", message["id"])
        self.assertEqual(self.inbox(), [])
        self.assertEqual(self.inbox("claude", "--all")[0]["id"], message["id"])
        self.assertEqual(self.cli("show", "--id", message["id"]), message, "ACK changed the task/message")

    def test_recipient_project_and_broadcast_receipts_are_separate(self):
        direct = self.post(recipients=["claude"])
        another = self.post(recipients=["codex"], project="other")
        both = self.post(recipients=["claude", "codex"])
        broadcast = self.post(recipients=["all"])
        self.assertEqual({m["id"] for m in self.inbox("codex")}, {another["id"], both["id"], broadcast["id"]})
        self.assertEqual({m["id"] for m in self.inbox("codex", "--project", "demo")}, {both["id"], broadcast["id"]})
        self.cli("ack", "--agent", "codex", "--id", direct["id"], ok=False)
        self.cli("ack", "--agent", "claude", "--id", both["id"])
        self.cli("ack", "--agent", "claude", "--id", broadcast["id"])
        self.assertIn(both["id"], {m["id"] for m in self.inbox("codex")})
        self.assertIn(broadcast["id"], {m["id"] for m in self.inbox("local")})
        self.assertEqual({m["id"] for m in self.inbox("claude")}, {direct["id"]})

    def test_reply_references_original_without_overwriting_it(self):
        first = self.post()
        reply = self.post(sender="claude", recipients=["codex"], reply_to=first["id"], kind="result", body="確認完了。問題なし。")
        self.assertEqual(reply["reply_to"], first["id"])
        self.assertEqual(self.cli("show", "--id", first["id"]), first)
        self.assertEqual(self.inbox("codex")[0]["id"], reply["id"])

    def test_concurrent_messages_are_not_lost_or_partially_published(self):
        def send(index):
            return self.post(id="concurrent-" + str(index), body="独立した投稿 " + str(index))

        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:
            results = list(pool.map(send, range(30)))
        ids = {message["id"] for message in results}
        self.assertEqual(len(ids), 30)
        self.assertEqual({message["id"] for message in self.inbox()}, ids)
        files = list((self.data / "messages").glob("*.json"))
        self.assertEqual(len(files), 30)
        self.assertEqual({json.loads(path.read_text(encoding="utf-8"))["id"] for path in files}, ids)

    def test_concurrent_retry_is_idempotent_and_conflicting_retry_fails(self):
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: self.post(id="retry-001", body="同じ依頼"), range(12)))
        self.assertTrue(all(message == results[0] for message in results))
        self.assertEqual(len(self.inbox()), 1)
        self.cli("post", "--from", "codex", "--to", "claude", "--project", "demo", "--task", "T1", "--kind", "handoff", "--id", "retry-001", "--body", "別の依頼", ok=False)
        self.assertEqual(self.cli("show", "--id", "retry-001")["body"], "同じ依頼")

    def test_unread_limit_does_not_skip_later_messages(self):
        messages = [self.post(id="page-" + str(i)) for i in range(4)]
        seen = set()
        for _ in range(4):
            page = self.inbox("claude", "--limit", "1")
            self.assertEqual(len(page), 1)
            message_id = page[0]["id"]
            self.assertNotIn(message_id, seen)
            seen.add(message_id)
            self.cli("ack", "--agent", "claude", "--id", message_id)
        self.assertEqual(seen, {message["id"] for message in messages})
        self.assertEqual(self.inbox(), [])

    def test_export_agrees_with_messages_and_filters_project(self):
        first = self.post(id="export-001", body="日本語エクスポート確認用の本文")
        self.post(project="other", body="この本文はdemo書き出しに含めない")
        result = self.cli("export", "--project", "demo")
        self.assertEqual(result["count"], 1)
        exported = json.loads((self.data / "exports" / "demo" / "messages.json").read_text(encoding="utf-8"))
        if isinstance(exported, dict):
            exported = exported["messages"]
        self.assertEqual(exported, [first])
        note = (self.data / "exports" / "demo" / "chat-notes.md").read_text(encoding="utf-8")
        self.assertIn(first["body"], note)
        self.assertIn(first["id"], note)
        self.assertNotIn("この本文はdemo書き出しに含めない", note)

    def test_path_traversal_and_large_body_are_rejected(self):
        self.cli("show", "--id", "../outside", ok=False)
        self.cli("inbox", "--agent", "../outside", ok=False)
        self.cli("export", "--project", "../outside", ok=False)
        self.cli("post", "--from", "codex", "--to", "claude", "--project", "demo", "--task", "T1", "--kind", "handoff", "--id", "../outside", "--body", "bad", ok=False)
        self.assertFalse((self.root / "outside.json").exists())
        body_file = self.root / "oversize.txt"
        body_file.write_text("a" * (1024 * 1024 + 1), encoding="utf-8")
        self.cli("post", "--from", "codex", "--to", "claude", "--project", "demo", "--task", "T1", "--kind", "handoff", "--body-file", str(body_file), ok=False)
        self.assertEqual(self.inbox(), [])

    def test_windows_identifiers_have_one_case_and_reject_device_names(self):
        message = self.post(id="CASE-001", sender="Codex", recipients=["Claude"], project="Demo", task="T1")
        self.assertEqual(message["id"], "case-001")
        self.assertEqual(message["from"], "codex")
        self.assertEqual(message["to"], ["claude"])
        self.assertEqual(message["project"], "demo")
        self.assertEqual(message["task_id"], "t1")
        self.assertEqual(self.cli("show", "--id", "CASE-001"), message)
        self.assertEqual(self.post(id="case-001"), message)
        self.cli("inbox", "--agent", "NUL", ok=False)
        self.cli("export", "--project", "CON", ok=False)
        self.cli("post", "--from", "codex", "--to", "claude", "--project", "demo", "--task", "T1", "--kind", "handoff", "--id", "AUX", "--body", "bad", ok=False)

    @contextlib.contextmanager
    def server(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        process = subprocess.Popen(
            [sys.executable, str(SCRIPT), "--data", str(self.data), "serve", "--port", str(port)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            deadline = time.monotonic() + 8
            while True:
                if process.poll() is not None:
                    stdout, stderr = process.communicate()
                    self.fail("Server stopped: " + stderr.decode("utf-8", errors="replace")[:1000])
                try:
                    status, _ = self.request(port, "GET", "/health", authenticate=False)
                    if status == 200:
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

    def request(self, port, method, route, payload=None, authenticate=True, extra_headers=None):
        headers = {}
        if authenticate:
            token = (self.data / "server.token").read_text(encoding="utf-8").strip()
            headers["Authorization"] = "Bearer " + token
        body = None
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        headers.update(extra_headers or {})
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            connection.request(method, route, body=body, headers=headers)
            response = connection.getresponse()
            content = response.read()
            return response.status, json.loads(content) if content else None
        finally:
            connection.close()

    def test_http_auth_validation_and_cli_interoperation(self):
        payload = {"from": "codex", "to": ["claude"], "project": "demo", "task_id": "T1", "kind": "handoff", "body": "HTTPからの日本語の依頼", "id": "http-001"}
        with self.server() as port:
            self.assertEqual(self.request(port, "GET", "/messages?agent=claude", authenticate=False)[0], 401)
            self.assertEqual(self.request(port, "GET", "/messages?agent=claude", extra_headers={"Host": "evil.invalid"})[0], 403)
            self.assertEqual(self.request(port, "GET", "/messages?agent=claude", extra_headers={"Origin": "https://evil.invalid"})[0], 403)
            status, message = self.request(port, "POST", "/messages", payload)
            self.assertIn(status, (200, 201))
            self.assertEqual(message["body"], payload["body"])
            self.assertEqual(self.inbox()[0]["id"], "http-001")
            for _ in range(2):
                status, inbox = self.request(port, "GET", "/messages?agent=claude&project=demo&unread=1")
                self.assertEqual(status, 200)
                self.assertEqual([m["id"] for m in inbox["messages"]], ["http-001"])
            self.assertEqual(self.request(port, "POST", "/ack", {"agent": "codex", "id": "http-001"})[0], 403)
            status, _ = self.request(port, "POST", "/ack", {"agent": "claude", "id": "http-001"})
            self.assertIn(status, (200, 201))
            self.assertEqual(self.inbox(), [])
            self.assertEqual(self.cli("show", "--id", "http-001")["body"], payload["body"])
            self.assertIn(self.request(port, "POST", "/messages", payload)[0], (200, 201))
            self.assertEqual(self.request(port, "POST", "/messages", dict(payload, body="変更"))[0], 409)
            self.assertEqual(self.request(port, "POST", "/messages", dict(payload, id="http-invalid", to="claude"))[0], 400)
            self.assertEqual(self.request(port, "POST", "/messages", dict(payload, id="../escape"))[0], 400)
            self.assertIn(self.request(port, "POST", "/messages", dict(payload, id="http-large", body="x" * (1024 * 1024 + 1)))[0], (400, 413))
            self.assertEqual(len(list((self.data / "messages").glob("*.json"))), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
