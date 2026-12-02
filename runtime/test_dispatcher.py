"""Tests for scheduling, retries and signal handling around the existing runner."""

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from checklist import ClientError
import dispatcher
from runner import RunnerError


def entry(sequence, state="queued"):
    return {"sequence": sequence, "run_id": f"run-{sequence}", "check_id": f"check-{sequence}",
            "command_id": "check-json", "command_revision": "v1", "state": state}


class Queue:
    def __init__(self, sequences):
        self.entries = [entry(sequence) for sequence in sequences]
        self.reads = []

    def request(self, method, path):
        assert method == "GET"
        route = urlsplit(path)
        assert route.path == "/v1/dispatch-queue"
        params = parse_qs(route.query)
        after, limit = int(params["after"][0]), int(params["limit"][0])
        self.reads.append(after)
        rows = [row for row in self.entries if row["sequence"] > after]
        items = rows[:limit]
        return {"project_id": params["project_id"][0], "runner_principal_id": "runner-a",
                "items": items, "next_after": items[-1]["sequence"] if items else after,
                "scan_through": max((row["sequence"] for row in self.entries), default=0),
                "has_more": len(rows) > limit}


def recorded(run_id):
    return {"run_id": run_id, "outcome": "failed", "exit_code": 2, "current": True,
            "stderr": {"content_base64": "private-log"}}


@unittest.skipUnless(os.name == "posix", "Registered execution uses a POSIX runner")
class DispatchTests(unittest.TestCase):
    def service(self, queue, max_runs=4, page_size=25):
        return dispatcher.Dispatcher(queue, "registry", "state", "project", max_runs=max_runs, page_size=page_size)

    def test_persistent_error_does_not_block_later_entries_or_trigger_immediate_retry(self):
        queue = Queue([1, 2, 3])
        queue.entries[0]["state"] = "claimed"
        service = self.service(queue, max_runs=1)
        attempts = []

        def execute(client, registry, state, project, run_id):
            attempts.append(run_id)
            if run_id == "run-1":
                raise RunnerError("Run is already claimed without matching durable local state")
            queue.entries = [row for row in queue.entries if row["run_id"] != run_id]
            return recorded(run_id)

        with patch.object(dispatcher, "run_once", side_effect=execute), patch.object(
                dispatcher.time, "monotonic", return_value=100) as clock:
            first = service.dispatch_cycle()
            second = service.dispatch_cycle()
            third = service.dispatch_cycle()
            self.assertEqual([first["next_after"], second["next_after"], third["next_after"]], [1, 2, 0])
            self.assertEqual(attempts, ["run-1", "run-2", "run-3"])
            self.assertEqual((second["recorded"], second["errors"]), (1, 0))
            self.assertNotIn("private-log", json.dumps(second))
            cooling = service.dispatch_cycle()
            self.assertEqual((cooling["deferred"], cooling["attempted"]), (1, 0))
            clock.return_value = 100 + dispatcher.RETRY_SECONDS
            self.assertEqual(service.dispatch_cycle()["errors"], 1)
            self.assertEqual(attempts.count("run-1"), 2)

    def test_empty_filtered_pages_advance_within_budget_then_resume(self):
        class FilteredQueue(Queue):
            def request(self, method, path):
                page = super().request(method, path)
                page["items"] = [row for row in page["items"] if row["sequence"] > dispatcher.MAX_PAGES]
                return page

        queue = FilteredQueue(range(1, dispatcher.MAX_PAGES + 2))
        service = self.service(queue, page_size=1)
        with patch.object(dispatcher, "run_once", return_value=recorded(f"run-{dispatcher.MAX_PAGES + 1}")) as execute:
            first = service.dispatch_cycle()
            self.assertEqual((first["pages"], first["next_after"]), (dispatcher.MAX_PAGES, dispatcher.MAX_PAGES))
            execute.assert_not_called()
            second = service.dispatch_cycle()
            self.assertEqual((second["recorded"], second["next_after"]), (1, 0))
            execute.assert_called_once()

    def test_continuous_new_arrivals_do_not_strand_earlier_retry(self):
        class GrowingQueue(Queue):
            def request(self, method, path):
                page = super().request(method, path)
                self.entries.append(entry(self.entries[-1]["sequence"] + 1))
                return page

        queue = GrowingQueue([1, 2, 3])
        service = self.service(queue, max_runs=1, page_size=1)
        seen = []
        def execute(client, registry, state, project, run_id):
            seen.append(run_id)
            if run_id == "run-1" and seen.count(run_id) == 1:
                raise ClientError("Connection lost during final result delivery")
            queue.entries = [row for row in queue.entries if row["run_id"] != run_id]
            return recorded(run_id)

        with patch.object(dispatcher, "run_once", side_effect=execute), patch.object(
                dispatcher.time, "monotonic", return_value=100) as clock:
            for index in range(5):
                service.dispatch_cycle()
                clock.return_value += dispatcher.RETRY_SECONDS
            self.assertEqual(seen, ["run-1", "run-2", "run-3", "run-1", "run-4"])

    def test_connection_loss_preserves_cursor_and_rejects_nonadvancing_or_foreign_pages(self):
        queue = Queue([1, 2])
        service = self.service(queue, page_size=1)
        original = queue.request
        def outage(method, path):
            if parse_qs(urlsplit(path).query)["after"] == ["1"]:
                raise ClientError("HTTP 503: private service response")
            return original(method, path)

        with patch.object(dispatcher, "run_once", side_effect=lambda *args: recorded(args[-1])) as execute:
            with patch.object(queue, "request", side_effect=outage):
                partial = service.dispatch_cycle()
            self.assertEqual((partial["recorded"], partial["errors"], partial["next_after"]), (1, 1, 1))
            self.assertNotIn("private service response", json.dumps(partial))
            self.assertEqual(service.dispatch_cycle()["recorded"], 1)
            self.assertEqual([call.args[-1] for call in execute.call_args_list], ["run-1", "run-2"])
            for invalid in ({"project_id": "another"}, {"items": [], "next_after": 0, "has_more": True}):
                with self.subTest(invalid=invalid):
                    bad = original("GET", "/v1/dispatch-queue?project_id=project&limit=1&after=0")
                    bad.update(invalid)
                    with patch.object(queue, "request", return_value=bad):
                        report = service.dispatch_cycle()
                    self.assertEqual(report["attempted"], 0)
                    self.assertTrue(report["queue_error"])

    def test_sigterm_drains_current_run_then_exits_before_next_entry(self):
        # Exercise the actual CLI signal handlers. The parent only releases the
        # first in-flight call after sending SIGTERM to the worker process.
        script = '''
import sys, time
from pathlib import Path
import dispatcher
from test_dispatcher import Queue, recorded
work = Path(sys.argv[1])
dispatcher.Client = lambda *args: Queue([1, 2])
def execute(client, registry, state, project, run_id):
    (work / run_id).write_text("entered")
    until = time.monotonic() + 8
    while not (work / "release").exists() and time.monotonic() < until:
        time.sleep(0.02)
    return recorded(run_id)
dispatcher.run_once = execute
raise SystemExit(dispatcher.main(["--token-file", "token", "--registry", "registry",
                                  "--state-dir", "state", "--project", "project"]))
'''
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with subprocess.Popen([sys.executable, "-c", script, directory],
                                  cwd=Path(__file__).resolve().parent, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True) as child:
                try:
                    deadline = time.monotonic() + 6
                    while not (root / "run-1").exists() and child.poll() is None and time.monotonic() < deadline:
                        time.sleep(0.02)
                    self.assertTrue((root / "run-1").exists())
                    child.send_signal(signal.SIGTERM)
                    (root / "release").touch()
                    stdout, stderr = child.communicate(timeout=5)
                    self.assertEqual(child.returncode, 0, stderr)
                    self.assertEqual(json.loads(stdout)["runs"][0]["run_id"], "run-1")
                    self.assertFalse((root / "run-2").exists())
                finally:
                    if child.poll() is None:
                        child.kill()
                        child.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
