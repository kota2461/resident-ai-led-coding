"""Integration checks across registration, HTTP, child execution and log review."""
import base64
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest

from checklist import ClientError, markdown, save_run_logs
from execution_demo import demonstrate


@unittest.skipUnless(os.name == "posix", "The execution adapter requires Linux/WSL")
class ExecutionHTTPTests(unittest.TestCase):
    def test_foreground_dispatcher_discovers_requests_and_restarts_idle(self):
        with tempfile.TemporaryDirectory() as directory:
            result = demonstrate(directory, dispatch=True)
        self.assertTrue(result["dispatch"]["initial_queue_empty"])
        self.assertEqual(result["dispatch"]["recorded"], [{"run_id": "run-bad", "outcome": "failed"},
                                                          {"run_id": "run-good", "outcome": "passed"}])
        self.assertEqual(result["dispatch"]["after_restart_attempted"], 0)
        self.assertEqual([step["verified"] for step in result["steps"]], [0, 0, 1, 0])

    def test_real_http_execution_review_and_revision(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "demo"
            result = demonstrate(root)
            self.assertEqual([step["verified"] for step in result["steps"]], [0, 0, 1, 0])
            self.assertTrue(result["missing_log_receipt_rejected"])
            self.assertTrue(result["repeat_run_preserved_claim_and_result"])
            self.assertFalse(result["old_run_current_after_revision"])
            self.assertEqual(result["external_api_calls"], 0)
            bad = json.loads((root / "logs-bad" / "run-bad.record.json").read_text())
            good = json.loads((root / "logs-good" / "run-good.record.json").read_text())
            self.assertEqual(bad["result"]["exit_code"], 2)
            self.assertEqual(good["result"]["exit_code"], 0)
            for view, label in ((bad, "bad"), (good, "good")):
                for stream in ("stdout", "stderr"):
                    log = (root / ("logs-" + label) / ("run-" + label + "." + stream + ".log")).read_bytes()
                    self.assertEqual(hashlib.sha256(log).hexdigest(), view["result"][stream]["sha256"])
                    self.assertEqual(len(log), view["result"][stream]["size"])
                    self.assertNotIn("content_base64", view["result"][stream])
            snapshot = json.loads((root / "03-independently-verified" / "progress.json").read_text())
            rendered = markdown(snapshot)
            self.assertIn("run-good", rendered)
            self.assertIn("登録検査", rendered)
            self.assertNotIn("content_base64", rendered)

    def test_corrupt_or_redirected_log_export_does_not_replace_files(self):
        raw = b"fixed stdout\n"
        stream = {"content_base64": base64.b64encode(raw).decode(), "size": len(raw),
                  "sha256": hashlib.sha256(raw).hexdigest(), "total_bytes": len(raw), "truncated": False}
        view = {"run_id": "run-export", "current": True,
                "result": {"outcome": "passed", "stdout": dict(stream), "stderr": dict(stream)}}
        with tempfile.TemporaryDirectory() as temporary:
            out = Path(temporary) / "out"
            out.mkdir()
            protected = Path(temporary) / "protected.txt"
            protected.write_text("retain")
            (out / "run-export.stdout.log").symlink_to(protected)
            with self.assertRaises(ClientError):
                save_run_logs(view, out)
            self.assertEqual(protected.read_text(), "retain")
            broken = json.loads(json.dumps(view))
            broken["result"]["stderr"]["sha256"] = "0" * 64
            fresh = Path(temporary) / "corrupt"
            with self.assertRaisesRegex(ClientError, "integrity"):
                save_run_logs(broken, fresh)
            self.assertFalse(list(fresh.glob("*.log")))


if __name__ == "__main__":
    unittest.main()
