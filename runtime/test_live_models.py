import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace

from checklist import ClientError
from live_model_demo import preflight
from live_model_worker import gpt_review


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
