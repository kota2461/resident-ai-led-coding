"""Real registered-process tests against a temporary authoritative ledger.

Only synthetic credentials and temporary test programs are used. HTTP transport
is covered separately; this adapter lets failures occur precisely at durable
claim/finish boundaries while still using the actual ledger implementation.
"""

import base64
from concurrent.futures import ThreadPoolExecutor
import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from checklist import ClientError
from execution_contract import RunContractError, manifest_digest, validate_manifest
import runner
import test_ledger as existing


class LedgerClient:
    def __init__(self, ledger, token):
        self.ledger, self.token = ledger, token
        self.claim_lost = False
        self.finish_lost = None
        self.finish_calls = []

    def request(self, method, path, payload=None):
        assert method == "GET" and urlsplit(path).path == "/v1/runs"
        values = parse_qs(urlsplit(path).query)
        return self.ledger.run(self.token, values["project_id"][0], values["run_id"][0])

    def apply(self, operation, payload):
        if operation == "run_finish":
            self.finish_calls.append(copy.deepcopy(payload))
            if self.finish_lost == "before":
                self.finish_lost = None
                raise ClientError("Simulated connection lost before finish was accepted")
        result = self.ledger.apply(self.token, operation, payload)
        if operation == "run_claim" and self.claim_lost:
            self.claim_lost = False
            raise ClientError("Simulated claim response loss")
        if operation == "run_finish" and self.finish_lost == "after":
            self.finish_lost = None
            raise ClientError("Simulated finish response loss")
        return result


@unittest.skipUnless(os.name == "posix", "Registered runner v0.3 requires Linux/WSL/POSIX")
class RunnerTests(unittest.TestCase):
    identifier = existing.LedgerTests.identifier
    op = existing.LedgerTests.op
    snapshot = existing.LedgerTests.snapshot
    row = existing.LedgerTests.row
    assign = existing.LedgerTests.assign
    target = existing.LedgerTests.target
    evidence = existing.LedgerTests.evidence
    submit = existing.LedgerTests.submit

    def setUp(self):
        existing.LedgerTests.setUp(self)
        self.root = Path(self.temp.name)
        self.script = self.root / "registered_check.py"
        self.marker = self.root / "launches.txt"
        self.registry = self.root / "registry.json"
        self.state = self.root / "runner-state"
        self.tokens["runner-a"] = "test-only-runner-a-" + "q" * 40
        self.op("principal", {"principal_id": "runner-a", "role": "runner", "projects": ["demo"],
                              "token": self.tokens["runner-a"]})
        self.client = LedgerClient(self.ledger, self.tokens["runner-a"])

    def job(self, body, *, timeout=3, limit=8192, executable=False):
        self.script.write_text(body, encoding="utf-8")
        python = str(Path(sys.executable).resolve())
        argv = [str(self.script)] if executable else [python, "-I", "-B", str(self.script), "input/data.json"]
        pins = [str(self.script)] if executable else [python, str(self.script)]
        self.manifest = {"argv": argv, "input_paths": ["input/data.json"],
                         "pinned_files": [{"path": path, "sha256": hashlib.sha256(Path(path).read_bytes()).hexdigest()}
                                          for path in pins],
                         "timeout_seconds": timeout, "max_output_bytes": limit}
        entry = {"project_id": "demo", "command_id": "check-json", "command_revision": "v1",
                 "runner_principal_id": "runner-a", "manifest": self.manifest}
        self.registry.write_text(json.dumps({"schema_version": 1, "commands": [entry]}), encoding="utf-8")
        self.op("command_register", entry)
        definition = existing.LedgerTests.definition(self, method="independent_rerun",
                                                     execution={"command_id": "check-json", "command_revision": "v1"})
        self.op("scope", {"project_id": "demo", "scope_revision": "scope-v1", "reason": "実行境界の検査",
                          "checks": [definition]})
        self.assign()
        self.assign(role="verifier")
        evidence = self.evidence(content=b'{"value": 42}\n')
        report = self.submit(artifacts=[evidence["id"]])
        self.run_id = "run-test"
        self.op("run_request", dict(self.target("check-a", self.assignments[("check-a", "verifier")]),
                                    report_id=report["id"], run_id=self.run_id, command_id="check-json",
                                    command_revision="v1", input_bindings={"input/data.json": evidence["id"]}), "verify-a")
        return report

    def execute(self):
        return runner.run_once(self.client, self.registry, self.state, "demo", self.run_id)

    def view(self):
        return self.ledger.run(self.tokens["viewer"], "demo", self.run_id)

    def log(self, name="stdout"):
        return base64.b64decode(self.view()["result"][name]["content_base64"])

    def counted_body(self, tail="print('done')\n"):
        return "from pathlib import Path\np=Path(" + repr(str(self.marker)) + ")\nwith p.open('a') as f: f.write('launch\\n')\n" + tail

    def test_actual_result_logs_hashes_and_parent_credentials_are_not_inherited(self):
        self.job("import json,os,sys\nfrom pathlib import Path\n"
                 "assert json.loads(Path(sys.argv[1]).read_text())['value'] == 42\n"
                 "print(json.dumps(dict(os.environ),sort_keys=True))\nprint('日本語の検査',file=sys.stderr)\n")
        with mock.patch.dict(os.environ, {"RUNNER_TOKEN": self.tokens["runner-a"], "OPENAI_API_KEY": "synthetic-parent-secret",
                                         "PYTHONPATH": "/untrusted-parent-imports", "HTTPS_PROXY": "http://untrusted-parent-proxy"}):
            result = self.execute()
        self.assertEqual(result["outcome"], "passed")
        self.assertFalse(result["verification_created"])
        self.assertEqual(self.snapshot()["summary"]["verified"], 0)
        env = json.loads(self.log())
        for field in ("RUNNER_TOKEN", "OPENAI_API_KEY", "PYTHONPATH", "HTTPS_PROXY"):
            self.assertNotIn(field, env)
        self.assertNotIn(str(self.state), json.dumps(env))
        self.assertEqual(self.log("stderr"), "日本語の検査\n".encode())
        for name in ("stdout", "stderr"):
            self.assertEqual(result[name]["sha256"], hashlib.sha256(self.log(name)).hexdigest())
            self.assertFalse(result[name]["truncated"])

    def test_nonzero_exit_is_retained_as_failure(self):
        self.job("import sys\nprint('assertion failed',file=sys.stderr)\nsys.exit(7)\n")
        result = self.execute()
        self.assertEqual((result["outcome"], result["exit_code"]), ("failed", 7))
        self.assertEqual(self.log("stderr"), b"assertion failed\n")

    def test_timeout_stops_process_group_and_preserves_partial_logs(self):
        self.job("import subprocess,sys,time\n"
                 "p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)'])\n"
                 "print(p.pid,flush=True)\ntime.sleep(30)\n", timeout=1)
        before = time.monotonic()
        result = self.execute()
        self.assertEqual(result["outcome"], "timed_out")
        self.assertLess(time.monotonic() - before, 5)
        child = int(self.log().strip())
        proc = Path("/proc") / str(child) / "stat"
        if proc.exists():
            self.assertEqual(proc.read_text().split(")", 1)[1].split()[0], "Z")

    def test_output_limit_is_bounded_and_cannot_be_a_success(self):
        self.job("import os\nwhile True: os.write(1,b'x'*65536)\n", limit=512)
        result = self.execute()
        self.assertEqual(result["outcome"], "output_limit")
        self.assertEqual(len(self.log()), 512)
        self.assertTrue(result["stdout"]["truncated"])
        self.assertGreater(result["stdout"]["total_bytes"], 512)

    def test_changed_input_does_not_certify_original_bytes(self):
        self.job("from pathlib import Path\np=Path('input/data.json')\np.chmod(0o600)\np.write_text('changed')\n")
        result = self.execute()
        self.assertEqual((result["outcome"], result["exit_code"]), ("input_changed", 0))
        self.assertFalse(self.view()["result"]["inputs_unchanged"])

    def test_start_failure_is_recorded_without_execution(self):
        self.job(self.counted_body(), executable=True)
        result = self.execute()
        self.assertEqual(result["outcome"], "start_failed")
        self.assertIsNone(self.view()["result"]["started_at"])
        self.assertFalse(self.marker.exists())

    def test_changed_pinned_program_is_never_started(self):
        self.job(self.counted_body())
        self.script.write_text(self.counted_body("print('changed')\n"), encoding="utf-8")
        result = self.execute()
        self.assertEqual(result["outcome"], "runner_error")
        self.assertFalse(self.marker.exists())

    def test_fifo_replacement_cannot_block_post_run_integrity_check(self):
        self.job("import os\nfrom pathlib import Path\np=Path('input/data.json')\np.unlink()\nos.mkfifo(p)\nprint('replaced')\n")
        code = ("import json,sys\nfrom pathlib import Path\nfrom ledger import Ledger\n"
                "from test_runner import LedgerClient\nfrom runner import run_once\n"
                "p=Path(sys.argv[1])\nclient=LedgerClient(Ledger(p/'data'),'test-only-runner-a-'+'q'*40)\n"
                "print(json.dumps(run_once(client,p/'registry.json',p/'runner-state','demo','run-test')))\n")
        child = subprocess.run([sys.executable, "-c", code, str(self.root)],
                               cwd=Path(__file__).resolve().parent,
                               capture_output=True, text=True, encoding="utf-8", timeout=4, check=True)
        self.assertEqual(json.loads(child.stdout)["outcome"], "input_changed")
        self.assertEqual(self.log(), b"replaced\n")

    def test_enlarged_inputs_and_oversized_pins_are_rejected_without_reading_all_bytes(self):
        huge = self.root / "huge-sparse-input"
        with huge.open("wb") as stream:
            stream.truncate(1024 ** 4)
        code = ("import sys\nfrom pathlib import Path\nimport runner\n"
                "p=Path(sys.argv[1])\n"
                "print(runner._inputs_match(p.parent,{p.name:{'content':b'x','sha256':'0'*64}}))\n"
                "print(runner._pins_match({'pinned_files':[{'path':str(p),'sha256':'0'*64}]}))\n")
        child = subprocess.run([sys.executable, "-c", code, str(huge)], capture_output=True,
                               cwd=Path(__file__).resolve().parent,
                               text=True, encoding="utf-8", timeout=2, check=True)
        self.assertEqual(child.stdout.splitlines(), ["False", "False"])

    def test_registry_mismatch_and_unsafe_paths_reject_before_claim(self):
        self.job(self.counted_body())
        config = json.loads(self.registry.read_text())
        config["commands"][0]["manifest"]["max_output_bytes"] += 1
        self.registry.write_text(json.dumps(config), encoding="utf-8")
        with self.assertRaises(runner.RunnerError):
            self.execute()
        self.assertIsNone(self.view()["claim"])
        self.assertFalse(self.marker.exists())
        for paths in (["../escape"], ["/absolute"], ["a", "a/b"], ["A", "a"], ["con.txt"], ["a\\b"]):
            with self.subTest(paths=paths), self.assertRaises(RunContractError):
                validate_manifest(dict(self.manifest, input_paths=paths))
        self.assertEqual(manifest_digest(self.manifest), manifest_digest(validate_manifest(self.manifest)))

    def test_lost_claim_response_retries_claim_without_duplicate_execution(self):
        self.job(self.counted_body())
        self.client.claim_lost = True
        with self.assertRaises(ClientError):
            self.execute()
        self.assertFalse(self.marker.exists())
        self.assertEqual(self.execute()["outcome"], "passed")
        self.assertEqual(self.execute()["outcome"], "passed")
        self.assertEqual(self.marker.read_text().splitlines(), ["launch"])

    def test_finish_transport_failure_replays_exact_payload_without_rerunning(self):
        self.job(self.counted_body())
        self.client.finish_lost = "before"
        with self.assertRaises(ClientError):
            self.execute()
        self.assertEqual(self.execute()["outcome"], "passed")
        self.assertEqual(self.client.finish_calls[0], self.client.finish_calls[1])
        self.assertEqual(self.marker.read_text().splitlines(), ["launch"])
        self.assertEqual(self.execute()["outcome"], "passed")
        self.assertEqual(len(self.client.finish_calls), 2)

    def test_accepted_finish_with_lost_response_is_recovered_by_readback(self):
        self.job(self.counted_body())
        self.client.finish_lost = "after"
        with self.assertRaises(ClientError):
            self.execute()
        self.assertEqual(self.execute()["outcome"], "passed")
        self.assertEqual(self.marker.read_text().splitlines(), ["launch"])
        self.assertEqual(len(self.client.finish_calls), 1)

    def test_crash_after_launch_yields_indeterminate_without_automatic_rerun(self):
        self.job(self.counted_body())
        class SimulatedCrash(BaseException):
            pass
        save = runner._save_state
        def interrupted_save(path, state):
            if state["phase"] == "finished":
                raise SimulatedCrash()
            return save(path, state)
        with mock.patch.object(runner, "_save_state", side_effect=interrupted_save):
            with self.assertRaises(SimulatedCrash):
                self.execute()
        self.assertEqual(self.execute()["outcome"], "indeterminate")
        self.assertEqual(self.marker.read_text().splitlines(), ["launch"])
        self.assertEqual(self.snapshot()["summary"]["verified"], 0)

    def test_missing_state_for_already_claimed_run_cannot_authorize_a_launch(self):
        self.job(self.counted_body())
        self.op("run_claim", {"project_id": "demo", "check_id": "check-a", "run_id": self.run_id,
                              "claim_id": "claim-without-local-state"}, "runner-a")
        with self.assertRaises(runner.RunnerError):
            self.execute()
        self.assertFalse(self.marker.exists())
        self.assertIsNone(self.view()["result"])

    def test_recovery_closes_stale_prelaunch_claim_without_starting_child(self):
        self.job(self.counted_body())
        self.client.claim_lost = True
        with self.assertRaises(ClientError):
            self.execute()
        existing.LedgerTests.revise(self)
        result = self.execute()
        self.assertEqual(result["outcome"], "runner_error")
        self.assertFalse(result["current"])
        self.assertIsNone(self.view()["result"]["started_at"])
        self.assertFalse(self.marker.exists())

    def test_superseded_after_claim_is_rechecked_before_launch(self):
        self.job(self.counted_body())
        original_apply = self.client.apply

        def revise_after_claim(operation, payload):
            response = original_apply(operation, payload)
            if operation == "run_claim":
                existing.LedgerTests.revise(self)
            return response

        with mock.patch.object(self.client, "apply", side_effect=revise_after_claim):
            result = self.execute()
        self.assertEqual(result["outcome"], "runner_error")
        self.assertIsNone(self.view()["result"]["started_at"])
        self.assertFalse(self.marker.exists())

    def test_concurrent_workers_for_the_same_run_do_not_launch_twice(self):
        self.job(self.counted_body("import time\ntime.sleep(0.25)\n"))
        entered, release = threading.Event(), threading.Event()
        real_execute = runner._execute
        def guarded_execute(*args):
            entered.set()
            self.assertTrue(release.wait(3))
            return real_execute(*args)
        with mock.patch.object(runner, "_execute", side_effect=guarded_execute):
            with ThreadPoolExecutor(max_workers=1) as pool:
                first = pool.submit(self.execute)
                self.assertTrue(entered.wait(3))
                try:
                    with self.assertRaises(runner.RunnerError):
                        self.execute()
                finally:
                    release.set()
                self.assertEqual(first.result(timeout=5)["outcome"], "passed")
        self.assertEqual(self.marker.read_text().splitlines(), ["launch"])

    def test_native_windows_is_rejected_before_state_or_process_work(self):
        self.job(self.counted_body())
        with mock.patch.object(runner.os, "name", "nt"):
            with self.assertRaises(runner.RunnerError):
                self.execute()
        self.assertFalse(self.marker.exists())
        self.assertIsNone(self.view()["claim"])

    def test_clock_rollback_clamps_finished_at_so_run_finish_succeeds(self):
        # 実行中に壁時計が巻き戻っても finished_at >= started_at にクランプされ受理されることを検証する。
        self.job("print('ok')\n")
        real_now = runner._now
        started = "2026-12-05T12:00:10.000000Z"
        rolled_back = "2026-12-05T12:00:05.000000Z"
        calls = {"count": 0}

        def skewed_now():
            calls["count"] += 1
            # _execute 内で started_at を取得した後の finished_at で巻き戻りを模擬する。
            if calls["count"] == 4:
                return started
            if calls["count"] == 5:
                return rolled_back
            return real_now()

        with mock.patch.object(runner, "_now", side_effect=skewed_now):
            result = self.execute()
        self.assertEqual(result["outcome"], "passed")
        stored = self.view()["result"]
        self.assertGreaterEqual(stored["finished_at"], stored["started_at"])

    def test_restricted_workdir_permissions_do_not_lose_run_result(self):
        # 子プロセスが作業ディレクトリ配下を書き込み不可にしても、後始末失敗で結果が失われないことを検証する。
        self.job("from pathlib import Path\n"
                 "sub = Path('locked-dir')\n"
                 "sub.mkdir()\n"
                 "(sub / 'note.txt').write_text('x')\n"
                 "sub.chmod(0o500)\n"
                 "print('completed')\n")
        result = self.execute()
        self.assertEqual(result["outcome"], "passed")
        self.assertEqual(self.log(), b"completed\n")


if __name__ == "__main__":
    unittest.main()
