import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace

from checklist import ClientError
from live_model_demo import preflight
from live_model_worker import (
    MAX_OLLAMA_RESPONSE,
    _validate_inventory,
    gpt_review,
    model_matches,
    ollama,
)


class LiveModelTests(unittest.TestCase):
    def test_preflight_rejects_external_endpoint_before_recording(self):
        args = SimpleNamespace(ollama_url="http://user:secret@example.org")
        result = {}
        with self.assertRaises(ClientError):
            preflight(args, result)
        self.assertNotIn("secret", json.dumps(result))

    def test_preflight_missing_model_stops_before_codex(self):
        args = SimpleNamespace(ollama_url="http://localhost:11434", ollama_model="absent")
        result = {}
        with patch("live_model_demo.ollama", return_value={"models": []}), self.assertRaises(ValueError):
            preflight(args, result)
        self.assertIs(result["ollama_model_found"], False)

    def test_invalid_gpt_output_cannot_pass(self):
        def invalid_reply(command, **kwargs):
            self.assertNotIn("AI_RELAY_TOKEN_FILE", kwargs["env"])
            Path(kwargs["cwd"], "decision.json").write_text('{"result":"pass"}', encoding="utf8")
        with tempfile.TemporaryDirectory() as root, patch.dict("os.environ", {"AI_RELAY_TOKEN_FILE":"private"}):
            with patch("live_model_worker.subprocess.run", side_effect=invalid_reply), self.assertRaises(ValueError):
                gpt_review("codex", "demo", root, "check totals", b'{}')

    def test_model_matches_normalizes_latest_tag(self):
        self.assertTrue(model_matches("qwen3:latest", "qwen3"))
        self.assertTrue(model_matches("qwen3", "qwen3:latest"))
        self.assertTrue(model_matches("qwen3:4b", "qwen3:4b"))
        self.assertFalse(model_matches("qwen3:4b", "qwen3:latest"))
        self.assertFalse(model_matches("", "qwen3"))
        self.assertFalse(model_matches(None, "qwen3"))

    def test_preflight_handles_missing_models_key_and_latest_tag(self):
        args = SimpleNamespace(ollama_url="http://localhost:11434", ollama_model="qwen3", codex="codex")
        result = {}
        with patch("live_model_demo.ollama", return_value={}), self.assertRaises(ValueError):
            preflight(args, result)
        self.assertIs(result["ollama_model_found"], False)

        result2 = {}
        with (patch("live_model_demo.ollama", return_value={"models": [{"name": "qwen3:latest"}]}),
              patch("live_model_demo.shutil.which", return_value="/usr/bin/codex"),
              patch("live_model_demo.subprocess.check_output", return_value="codex 1.0\n")):
            exe = preflight(args, result2)
        self.assertIs(result2["ollama_model_found"], True)
        self.assertEqual(result2["codex_version"], "codex 1.0")
        self.assertTrue(exe.endswith("codex"))

    def test_ollama_rejects_oversized_response(self):
        class FakeResponse:
            status = 200
            def read(self, limit):
                return b"x" * (MAX_OLLAMA_RESPONSE + 1)

        class FakeConn:
            def __init__(self, *args, **kwargs):
                pass
            def request(self, *args, **kwargs):
                pass
            def getresponse(self):
                return FakeResponse()
            def close(self):
                pass

        with patch("live_model_worker.http.client.HTTPConnection", FakeConn), self.assertRaises(ValueError):
            ollama("http://127.0.0.1:11434", "/api/tags")

    def test_validate_inventory_rejects_non_dict_and_bool(self):
        self.assertEqual(
            _validate_inventory({"total_units": 13, "occupied_bins": 3, "empty_bins": 2}),
            {"total_units": 13, "occupied_bins": 3, "empty_bins": 2},
        )
        for bad in (
            [13, 3, 2],
            {"total_units": 13, "occupied_bins": 3},
            {"total_units": True, "occupied_bins": 3, "empty_bins": 2},
            {"total_units": 13, "occupied_bins": 3, "empty_bins": 2, "extra": 0},
        ):
            with self.assertRaises(ValueError):
                _validate_inventory(bad)

    def test_gpt_review_accepts_fenced_json_and_rejects_invalid_utf8_or_missing_file(self):
        def fenced_reply(command, **kwargs):
            Path(kwargs["cwd"], "decision.json").write_text(
                '```json\n{"result": "pass", "findings": "matched expected 13"}\n```',
                encoding="utf8",
            )
        with tempfile.TemporaryDirectory() as root:
            with patch("live_model_worker.subprocess.run", side_effect=fenced_reply):
                verdict = gpt_review("codex", "demo", root, "check totals", b'{"total_units":13}')
            self.assertEqual(verdict, {"result": "pass", "findings": "matched expected 13"})

            with self.assertRaises(ValueError):
                gpt_review("codex", "demo", root, "check totals", b"\xff\xfe")

            with patch("live_model_worker.subprocess.run", return_value=None), self.assertRaises(ValueError):
                gpt_review("codex", "demo", root, "check totals", b"{}")
