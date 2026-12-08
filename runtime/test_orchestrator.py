"""Tests for the non-AI orchestrator prototype (time-slice, cross-review, isolation)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

import orchestrator
from orchestrator_demo import demonstrate


class OrchestratorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="orch-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.python = str(Path(sys.executable).resolve())

    def _write_config(self, data):
        path = self.root / "config.json"
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return path

    def _valid_config(self):
        return {
            "schema_version": 1, "project_id": "demo", "url": "http://127.0.0.1:8766",
            "mode": "time_slice", "batch_limit": 2,
            "coordinator_token_file": str(self.root / "coord.token"),
            "workers": [{
                "worker_id": "agent-a",
                "implementer": {
                    "principal_id": "impl-a", "token_file": str(self.root / "impl-a.token"),
                    "argv": [self.python, "-c", "print('ok')"], "timeout_seconds": 10,
                },
                "verifier": {
                    "principal_id": "verify-a", "token_file": str(self.root / "verify-a.token"),
                    "argv": [self.python, "-c", "print('ok')"], "timeout_seconds": 10,
                },
            }],
        }

    def test_config_validation_rejects_duplicate_principals_shared_coord_token_and_bad_argv(self):
        cfg = self._valid_config()
        loaded = orchestrator.load_config(self._write_config(cfg))
        self.assertEqual(loaded["project_id"], "demo")

        # coordinator トークンの流用を拒否
        bad_token = json.loads(json.dumps(cfg))
        bad_token["workers"][0]["implementer"]["token_file"] = bad_token["coordinator_token_file"]
        with self.assertRaises(orchestrator.OrchestratorError):
            orchestrator.load_config(self._write_config(bad_token))

        # 同一 principal_id の使い回しを拒否
        bad_pid = json.loads(json.dumps(cfg))
        bad_pid["workers"][0]["verifier"]["principal_id"] = "impl-a"
        with self.assertRaises(orchestrator.OrchestratorError):
            orchestrator.load_config(self._write_config(bad_pid))

        # 相対パス argv[0] と .bat を拒否
        for exe in ("python3", "/usr/bin/run.bat"):
            bad_argv = json.loads(json.dumps(cfg))
            bad_argv["workers"][0]["implementer"]["argv"] = [exe]
            with self.assertRaises(orchestrator.OrchestratorError):
                orchestrator.load_config(self._write_config(bad_argv))

        # 不正なモードを拒否
        bad_mode = json.loads(json.dumps(cfg))
        bad_mode["mode"] = "parallel_free_for_all"
        with self.assertRaises(orchestrator.OrchestratorError):
            orchestrator.load_config(self._write_config(bad_mode))

    def test_time_slice_rotates_implement_batch_then_verify_batch_with_single_worker(self):
        # 1枠（agent-a）で実装2件のバッチ後に完全セッション分離で確認2件へ切り替わり 2/2 完了することを検証する。
        out = self.root / "demo-time-slice"
        result = demonstrate(out, mode="time_slice")
        self.assertTrue(result["complete"])
        self.assertEqual((result["verified"], result["denominator"]), (2, 2))
        roles = [a["role"] for a in result["actions"]]
        self.assertEqual(roles, ["implementer", "implementer", "verifier", "verifier"])
        self.assertEqual({a["worker_id"] for a in result["actions"]}, {"agent-a"})
        self.assertEqual({a["principal_id"] for a in result["actions"][:2]}, {"impl-a"})
        self.assertEqual({a["principal_id"] for a in result["actions"][2:]}, {"verify-a"})

    def test_cross_review_pairs_different_workers_and_continues_around_blocking_question(self):
        # 2枠たすき掛けで、blocking 質問の出たチェックだけ保留し他方を先に完了させ、回答後に 2/2 完了することを検証する。
        out = self.root / "demo-cross-review"
        result = demonstrate(out, mode="cross_review")
        self.assertTrue(result["complete"])
        self.assertEqual((result["verified"], result["denominator"]), (2, 2))
        # check-alpha が質問待ちの間、check-beta が先に verified (1/2) まで到達していること。
        self.assertEqual(result["mid_waiting_verified"], 1)
        self.assertEqual(result["open_questions_after"], 0)
        self.assertEqual(result["answered_questions_after"], 1)
        # 各チェックの実装担当ワーカーと確認担当ワーカーが異なること（たすき掛けクロスレビュー）。
        by_check = {}
        for action in result["actions"]:
            by_check.setdefault(action["check_id"], {})[action["role"]] = action["worker_id"]
        for check_id in ("check-alpha", "check-beta"):
            self.assertIn("implementer", by_check[check_id])
            self.assertIn("verifier", by_check[check_id])
            self.assertNotEqual(by_check[check_id]["implementer"], by_check[check_id]["verifier"])
        # 質問待ち時のスナップショットに questions.md が生成されていること。
        self.assertTrue((out / "01-waiting-for-user" / "questions.md").exists())
        self.assertTrue((out / "02-complete" / "progress.md").exists())

    def test_dependency_upstream_priority_and_dry_run_makes_no_changes(self):
        # 下流依存が多い上流チェックを優先選択し、dry_run では assign も起動も行わないことを検証する。
        cfg = orchestrator.load_config(self._write_config(self._valid_config()))
        fake_client = mock.Mock()
        fake_client.progress.return_value = {
            "project_id": "demo", "scope_revision": "v1", "source_sequence": 5,
            "summary": {"complete": False},
            "checks": [
                {"check_id": "check-leaf", "display_status": "not_started", "dependencies": ["check-mid"],
                 "blockers": [], "dependency_blockers": ["check-mid"], "tags": [], "assignments": {}, "contributors": []},
                {"check_id": "check-mid", "display_status": "not_started", "dependencies": ["check-root"],
                 "blockers": [], "dependency_blockers": ["check-root"], "tags": [], "assignments": {}, "contributors": []},
                {"check_id": "check-root", "display_status": "not_started", "dependencies": [],
                 "blockers": [], "dependency_blockers": [], "tags": [], "assignments": {}, "contributors": []},
                {"check_id": "check-solo", "display_status": "not_started", "dependencies": [],
                 "blockers": [], "dependency_blockers": [], "tags": [], "assignments": {}, "contributors": []},
            ],
        }
        fake_client.questions.return_value = {"open_questions": []}
        service = orchestrator.Orchestrator(cfg, self.root / "state", client=fake_client)
        report = service.run_cycle(max_tasks=4, dry_run=True)
        self.assertEqual(report["status"], "planned")
        self.assertEqual(report["actions"][0]["check_id"], "check-root")
        self.assertEqual(report["actions"][0]["downstream_weight"], 2)
        fake_client.apply.assert_not_called()

    def test_waiting_for_runner_skips_verifier_and_adapter_isolates_parent_secrets(self):
        # independent_rerun 実行中は確認担当を起動せず、起動時は親の秘密環境変数を子へ渡さないことを検証する。
        cfg = orchestrator.load_config(self._write_config(self._valid_config()))
        fake_client = mock.Mock()
        fake_client.progress.return_value = {
            "project_id": "demo", "scope_revision": "v1", "source_sequence": 7,
            "summary": {"complete": False},
            "checks": [{
                "check_id": "check-run", "display_status": "review_pending",
                "method": "independent_rerun", "execution": {"state": "running", "current": True},
                "dependencies": [], "blockers": [], "dependency_blockers": [],
                "tags": [], "assignments": {}, "contributors": ["impl-a"],
            }],
        }
        fake_client.questions.return_value = {"open_questions": []}
        service = orchestrator.Orchestrator(cfg, self.root / "state-runner", client=fake_client)
        report = service.run_cycle(max_tasks=2)
        self.assertEqual(report["status"], "waiting_for_runner")
        self.assertEqual(report["dispatched"], 0)
        self.assertEqual(report["waiting_for_runner"], ["check-run"])

        # 子プロセスへ親の秘密情報や coordinator トークンが渡らないことを直接検証する。
        probe = self.root / "env_probe.py"
        probe.write_text(
            "import json, os\nprint(json.dumps(dict(os.environ), sort_keys=True))\n",
            encoding="utf-8",
        )
        adapter = {
            "principal_id": "impl-a", "token_file": str(self.root / "impl-a.token"),
            "argv": [self.python, str(probe)], "timeout_seconds": 10,
        }
        packet = {"project_id": "demo", "check_id": "check-a", "role": "implementer"}
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "secret-parent-key", "COORD_SECRET": "do-not-leak"}):
            res = orchestrator._run_adapter(adapter, packet, "http://127.0.0.1:8766")
        self.assertTrue(res["ok"], res)
        child_env = json.loads(res["stdout_tail"])
        self.assertNotIn("OPENAI_API_KEY", child_env)
        self.assertNotIn("COORD_SECRET", child_env)
        self.assertEqual(child_env["AI_RELAY_TOKEN_FILE"], str(self.root / "impl-a.token"))
        self.assertEqual(child_env["AI_RELAY_ROLE"], "implementer")

    def test_worker_failure_applies_cooldown_without_blocking_other_checks_and_timeout_kills(self):
        # 1件目のワーカーが失敗してもクールダウンして次のチェックへ進めること、およびタイムアウト停止を検証する。
        failing = self.root / "fail_once.py"
        failing.write_text(
            "import json, os, sys\n"
            "from pathlib import Path\n"
            "pkt = json.loads(Path(os.environ['AI_RELAY_PACKET_FILE']).read_text(encoding='utf-8'))\n"
            "sys.exit(1 if pkt['check_id'] == 'check-bad' else 0)\n",
            encoding="utf-8",
        )
        cfg_data = self._valid_config()
        cfg_data["workers"][0]["implementer"]["argv"] = [self.python, str(failing)]
        cfg = orchestrator.load_config(self._write_config(cfg_data))
        seq = {"val": 10}
        checks = [
            {"check_id": "check-bad", "check_revision": 1, "display_status": "not_started", "dependencies": [],
             "blockers": [], "dependency_blockers": [], "tags": [],
             "assignments": {"implementer": {"principal_id": "impl-a", "owner_generation": 1,
                                             "attempt_id": "att-1", "task_id": "t-1", "operation_id": "o-1"}},
             "contributors": []},
            {"check_id": "check-good", "check_revision": 1, "display_status": "not_started", "dependencies": [],
             "blockers": [], "dependency_blockers": [], "tags": [],
             "assignments": {"implementer": {"principal_id": "impl-a", "owner_generation": 1,
                                             "attempt_id": "att-2", "task_id": "t-2", "operation_id": "o-2"}},
             "contributors": []},
        ]
        good_done = {"flag": False}

        class FakeClient:
            def apply(self, operation, payload):
                assert operation == "worker_failure"

            def progress(self, project_id):
                # check-good の2回目読み取り時に進捗が進んだ状態を模擬する。
                rows = [
                    checks[0],
                    dict(checks[1], display_status="review_pending" if good_done["flag"] else "not_started"),
                ]
                return {"project_id": project_id, "scope_revision": "v1", "source_sequence": seq["val"],
                        "summary": {"complete": False}, "checks": rows}

            def questions(self, project_id):
                return {"open_questions": []}

            def request(self, method, path):
                return {"events": [{"sequence": seq["val"], "operation": "submit",
                                    "check_id": "check-good", "principal_id": "impl-a",
                                    "data": {"attempt_id": "att-2", "owner_generation": 1,
                                             "check_revision": 1}}], "has_more": False}

        real_run = orchestrator._run_adapter

        def tracked_run(adapter, packet, url):
            res = real_run(adapter, packet, url)
            if packet["check_id"] == "check-good" and res["ok"]:
                good_done["flag"] = True
                seq["val"] += 1
            return res

        service = orchestrator.Orchestrator(cfg, self.root / "state-fail", client=FakeClient())
        with mock.patch.object(orchestrator, "_run_adapter", side_effect=tracked_run):
            report = service.run_cycle(max_tasks=2)
        self.assertEqual([a["check_id"] for a in report["actions"]], ["check-bad", "check-good"])
        self.assertFalse(report["actions"][0]["ok"])
        self.assertIn("retry_after_seconds", report["actions"][0])
        self.assertTrue(report["actions"][1]["ok"])
        self.assertTrue(report["actions"][1]["progressed"])

        # タイムアウト超過したワーカーが確実に停止されることを検証する。
        sleeper = self.root / "hang.py"
        sleeper.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
        slow_adapter = {
            "principal_id": "impl-a", "token_file": str(self.root / "impl-a.token"),
            "argv": [self.python, str(sleeper)], "timeout_seconds": 1,
        }
        res = orchestrator._run_adapter(slow_adapter, {"project_id": "demo", "check_id": "c", "role": "implementer"},
                                        "http://127.0.0.1:8766")
        self.assertFalse(res["ok"])
        self.assertTrue(res["timed_out"])


class ReviewRegressionTests(unittest.TestCase):
    def setUp(self):
        from test_runs import RunTests
        self.fixture = RunTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.root = self.fixture.data.parent
        self.python = str(Path(sys.executable).resolve())
        self.cfg = OrchestratorTests._valid_config(self)
        self.client = mock.Mock()
        f = self.fixture
        self.client.progress.side_effect = lambda project: f.snapshot()
        self.client.questions.side_effect = lambda project: f.ledger.questions(f.tokens["coord"], project)
        self.client.apply.side_effect = lambda op, payload: f.ledger.apply(f.tokens["coord"], op, payload)
        from urllib.parse import parse_qs, urlsplit
        def events(method, path):
            after = int(parse_qs(urlsplit(path).query)["after"][0])
            return f.ledger.events(f.tokens["coord"], "demo", after)
        self.client.request.side_effect = events
        self.service = orchestrator.Orchestrator(self.cfg, self.root / "state", self.client)

    def question(self, check, mode="blocking"):
        self.fixture.op("question_open", {
            "project_id": "demo", "check_id": check, "question_id": "q-" + check,
            "mode": mode, "title": "Choice", "question": "Which option?",
            "options": [{"id": key, "label": key, "summary": key} for key in ("A", "B")],
            "default_behavior": "wait", "impact": "display"
        }, "impl-a")

    def test_failure_event_only_records_safe_stage_and_kind(self):
        self.fixture.scope()
        self.cfg["workers"][0]["implementer"]["argv"] = [
            self.python, "-c", "import sys; print('private-test REJECTED', file=sys.stderr); "
            "print('RELAY_FAILURE evidence TypeError', file=sys.stderr); sys.exit(1)",
        ]
        cycle = self.service.run_cycle(max_tasks=1)
        self.assertEqual(cycle["errors"], 1)
        event = self.client.request("GET", "/v1/events?after=0")["events"][-1]
        self.assertEqual(event["operation"], "worker_failure")
        self.assertEqual(event["data"]["stage"], "evidence")
        self.assertEqual(event["data"]["error_kind"], "TypeError")
        self.assertNotIn("private-test", json.dumps([event, cycle]))
        self.assertIsNone(self.fixture.row()["self_report"]["report_id"])

    def test_old_queue_does_not_block_revision_or_new_report(self):
        f = self.fixture
        f.scope()
        report = f.ready()
        f.request_run(report)
        self.assertEqual(self.service.run_cycle(dry_run=True)["status"], "waiting_for_runner")
        f.revise()
        self.assertFalse(f.row()["execution"]["current"])
        self.assertEqual(self.service.run_cycle(dry_run=True)["actions"][0]["reason"], "stale")
        f.submit()
        with mock.patch.object(orchestrator, "_run_adapter", wraps=orchestrator._run_adapter) as run:
            self.service.run_cycle(max_tasks=1)
        packet = run.call_args.args[1]
        self.assertEqual(packet["dispatch_reason"], "request_run")
        self.assertEqual(packet["execution"]["state"], "not_requested")
        self.assertEqual(packet["definition"]["execution"], f.definition()["execution"])

    def test_cross_review_without_independent_slot_defers(self):
        f = self.fixture
        f.scope()
        f.ready()
        self.cfg["mode"] = "cross_review"
        self.cfg["workers"].append({"worker_id": "agent-b", "implementer": {"principal_id": "impl-b"}})
        waiting = self.service.run_cycle()
        self.assertEqual(waiting["dispatched"], 0)
        self.assertEqual(waiting["status"], "waiting_for_worker")
        self.assertEqual(waiting["waiting_for_worker"], [{"check_id": "check-a", "role": "verifier"}])
        self.cfg["mode"] = "time_slice"
        self.assertEqual(self.service.run_cycle(dry_run=True)["actions"][0]["worker_id"], "agent-a")

    def test_new_assignment_keeps_the_only_review_capable_slot_free(self):
        f = self.fixture
        f.scope([f.definition(contributors=[])])
        self.cfg["mode"] = "cross_review"
        self.cfg["workers"].append({"worker_id": "agent-b", "implementer": {"principal_id": "impl-b"}})
        plan = self.service.run_cycle(dry_run=True)
        self.assertEqual(plan["actions"][0]["worker_id"], "agent-b")
        f.assign(who="impl-b")
        f.submit()
        plan = self.service.run_cycle(dry_run=True)
        self.assertEqual(plan["actions"][0]["worker_id"], "agent-a")

    def test_review_budget_waits_for_guidance_while_other_work_continues(self):
        f = self.fixture
        f.scope([f.definition(method="artifact_inspection"), f.definition("check-b")])
        report = f.ready()
        # Two reviews of one report consume just one unit of budget.
        for _ in range(2):
            f.op("verify", f.verification_payload(report, result="fail"), "verify-a")
        self.assertEqual(f.row()["rejected_reports_this_revision"], 1)
        planned = self.service.run_cycle(review_interval=1, dry_run=True)
        key = planned["planned_question"]["question_id"]
        self.assertEqual(self.client.questions("demo")["open_questions"], [])
        cycle = self.service.run_cycle(review_interval=1, max_tasks=2)
        self.assertEqual([a["check_id"] for a in cycle["actions"]], ["check-b"])
        self.assertEqual([q["question_id"] for q in cycle["open_questions"]], [key])
        # Reopening the scheduler preserves the pending question and the failed verdict.
        service = orchestrator.Orchestrator(self.cfg, self.root / "state", self.client)
        self.assertEqual(service.run_cycle(review_interval=1, dry_run=True)["actions"][0]["check_id"], "check-b")
        f.op("question_answer", {"project_id": "demo", "question_id": key, "status": "answered",
             "selected_option": "revise", "answer": "Correct the final paragraph"}, "coord")
        resumed = service.run_cycle(review_interval=1, dry_run=True)
        self.assertEqual(resumed["actions"][0]["reason"], "changes_requested")
        self.assertEqual(f.snapshot()["summary"]["verified"], 0)
        f.revise()
        self.assertEqual(f.row()["rejected_reports_this_revision"], 0)

    def test_tenth_distinct_failure_reaches_next_producer_then_requires_fresh_review(self):
        f = self.fixture
        f.scope([f.definition(method="artifact_inspection")])
        report = f.ready()
        for index in range(9):
            if index:
                report = f.submit()
            f.op("verify", f.verification_payload(report, result="fail"), "verify-a")
        f.op("verify", f.verification_payload(report, result="fail"), "verify-a")
        self.assertEqual(f.row()["rejected_reports_this_revision"], 9)
        # The snapshot abbreviates long findings. The producer must get the end too.
        findings = "長い独立所見。" * 450 + "末尾の改稿方針"
        records = []
        def adapter(config, packet, url):
            nonlocal report
            records.append(packet)
            if packet["role"] == "implementer":
                report = f.submit()
            else:
                f.inspect(report)
                note = f.evidence("check-a", f.assignments[("check-a", "verifier")], "review_note")
                result = "fail" if len(records) == 2 else "pass"
                payload = f.verification_payload(report, result=result, notes=[note["id"]])
                f.op("verify", dict(payload, findings=findings), "verify-a")
            return {"ok": True, "exit_code": 0, "timed_out": False, "duration_ms": 1}
        events = self.client.request.side_effect
        from urllib.parse import parse_qs, urlsplit
        def request(method, path):
            if path.startswith("/v1/history?"):
                after = int(parse_qs(urlsplit(path).query)["after"][0])
                return f.ledger.history(f.tokens["coord"], "demo", "check-a", after)
            return events(method, path)
        self.client.request.side_effect = request
        with mock.patch.object(orchestrator, "_run_adapter", side_effect=adapter):
            first = self.service.run_cycle(auto_revise_after=10, max_tasks=3)
            self.assertFalse(first["complete"])
            self.assertEqual(f.snapshot()["summary"]["verified"], 0)
            final = self.service.run_cycle(auto_revise_after=10, max_tasks=1)
        self.assertEqual([p["role"] for p in records], ["implementer", "verifier"] * 2)
        self.assertNotIn("revision_guidance", records[0])
        self.assertIn("request_revision_advice", records[1])
        guide = records[2]["revision_guidance"]
        self.assertEqual(guide["rejection_count"], 10)
        self.assertEqual(guide["findings"], findings)
        self.assertEqual(guide["verification_id"], first["actions"][-1]["revision_source"])
        self.assertEqual(guide["report_id"], records[1]["self_report"]["report_id"])
        self.assertNotEqual(guide["report_id"], records[3]["self_report"]["report_id"])
        self.assertNotIn("revision_guidance", records[3])
        self.assertTrue(final["complete"])
        self.assertEqual(f.snapshot()["questions_summary"]["total"], 0)

    def test_auto_revise_respects_blocking_questions_and_revision_boundaries(self):
        f = self.fixture
        f.scope([f.definition(method="artifact_inspection")])
        report = f.ready()
        f.op("verify", f.verification_payload(report, result="fail"), "verify-a")
        self.question("check-a")
        self.assertEqual(self.service.run_cycle(auto_revise_after=1)["status"], "waiting_for_user")
        f.op("question_answer", {"project_id": "demo", "question_id": "q-check-a",
             "status": "answered", "selected_option": "A", "answer": "A"}, "coord")
        f.revise()
        with mock.patch.object(orchestrator, "_run_adapter", wraps=orchestrator._run_adapter) as run:
            self.service.run_cycle(auto_revise_after=1, max_tasks=1)
        self.assertNotIn("revision_guidance", run.call_args.args[1])

    def test_assignment_response_loss_isolated_and_existing_assignment_reused(self):
        f = self.fixture
        f.scope([f.definition(), f.definition("check-b")])
        apply = self.client.apply.side_effect
        def delayed(op, data):
            response = apply(op, data)
            if op == "assign" and data["check_id"] == "check-a":
                raise orchestrator.ClientError("response lost")
            return response
        self.client.apply.side_effect = delayed
        cycle = self.service.run_cycle(max_tasks=2)
        self.assertEqual(cycle["actions"][0]["stage"], "assign")
        self.assertEqual(cycle["actions"][1]["check_id"], "check-b")
        self.assertEqual(cycle["dispatched"], 1)
        assigned = f.row()["assignments"]["implementer"]
        with mock.patch.object(orchestrator.time, "monotonic", wraps=orchestrator.time.monotonic) as clock:
            clock.return_value = self.service.retry_at["check-a"] + orchestrator.RETRY_SECONDS + 1
            with mock.patch.object(orchestrator, "_run_adapter", return_value={
                    "ok": True, "timed_out": False, "exit_code": 0, "duration_ms": 1, "error": ""}):
                recovered = self.service.run_cycle(max_tasks=1)["actions"][0]
        self.assertFalse(recovered["newly_assigned"])
        self.assertEqual(recovered["attempt_id"], assigned["attempt_id"])

    def test_fresh_worker_receives_only_target_answer(self):
        f = self.fixture
        f.scope([f.definition(), f.definition("check-b")])
        for check in ("check-a", "check-b"):
            self.question(check)
            f.op("question_answer", {"project_id": "demo", "question_id": "q-" + check,
                 "status": "answered", "selected_option": "B", "answer": "use B for " + check}, "coord")
        output = self.root / "received.json"
        self.cfg["workers"][0]["implementer"]["argv"] = [
            self.python, "-c",
            "import os, shutil, sys; shutil.copyfile(os.environ['AI_RELAY_PACKET_FILE'], sys.argv[1])",
            str(output),
        ]
        self.service.run_cycle(max_tasks=1)
        questions = json.loads(output.read_text(encoding="utf8"))["resolved_questions"]
        self.assertEqual([q["question_id"] for q in questions], ["q-check-a"])
        self.assertEqual(questions[0]["resolution"]["selected_option"], "b")
        self.assertEqual(questions[0]["resolution"]["answer"], "use B for check-a")

    def test_unrelated_update_does_not_credit_noop_worker(self):
        f = self.fixture
        f.scope([f.definition(), f.definition("check-b")])
        real_run = orchestrator._run_adapter
        def concurrent_update(adapter, packet, url):
            self.question("check-b", "provisional")
            return real_run(adapter, packet, url)
        with mock.patch.object(orchestrator, "_run_adapter", side_effect=concurrent_update):
            cycle = self.service.run_cycle(max_tasks=1)
        self.assertEqual(cycle["actions"][0]["exit_code"], 0)
        self.assertFalse(cycle["actions"][0]["progressed"])
        self.assertEqual(cycle["errors"], 1)

    def test_long_check_ids_can_be_assigned(self):
        f = self.fixture
        for length in (120, 128):
            cid = "x" * length
            f.scope([dict(f.definition(), check_id=cid)], revision="v" + str(length))
            for role, principal in (("implementer", "impl-a"), ("verifier", "verify-a")):
                assigned, new = self.service._ensure_assignment(f.row(cid), role, principal)
                self.assertTrue(new)
                self.assertEqual(f.row(cid)["assignments"][role]["task_id"], assigned["task_id"])

    def test_partial_evidence_only_exit_zero_is_not_progressed(self):
        f = self.fixture
        f.scope()
        def evidence_only(adapter, packet, url):
            f.op("evidence", {
                "project_id": "demo", "check_id": packet["check_id"],
                "check_revision": packet["check_revision"],
                "owner_generation": packet["owner_generation"],
                "attempt_id": packet["attempt_id"],
                "evidence_id": "ev-partial", "kind": "artifact",
                "name": "partial.json", "content_base64": "e30=",
            }, "impl-a")
            return {
                "ok": True, "exit_code": 0, "timed_out": False, "duration_ms": 5,
                "error": None, "stderr_tail": "RELAY_FAILURE evidence TypeError\n",
            }
        with mock.patch.object(orchestrator, "_run_adapter", side_effect=evidence_only):
            cycle = self.service.run_cycle(max_tasks=1)
        self.assertEqual(cycle["errors"], 1)
        self.assertFalse(cycle["actions"][0]["progressed"])
        # 正常終了(exit 0)かつ未進捗のときは stderr の診断で NoProgress を上書きしない。
        self.assertEqual(cycle["actions"][0]["stage"], "adapter")
        self.assertEqual(cycle["actions"][0]["error_kind"], "NoProgress")
        self.assertIn("check-a", self.service.retry_at)

    def test_worker_failure_apply_error_does_not_abort_cycle(self):
        f = self.fixture
        f.scope([f.definition("check-a"), f.definition("check-b")])
        real_apply = self.client.apply.side_effect
        def flaky_apply(op, payload):
            if op == "worker_failure":
                raise orchestrator.ClientError("temporary ledger error")
            return real_apply(op, payload)
        self.client.apply.side_effect = flaky_apply
        calls = []
        def run_per_check(adapter, packet, url):
            calls.append(packet["check_id"])
            if packet["check_id"] == "check-a":
                return {"ok": False, "exit_code": 1, "timed_out": False, "duration_ms": 5,
                        "error": "boom", "stderr_tail": "RELAY_FAILURE model ValueError\n"}
            base = {k: packet[k] for k in ("project_id", "check_id", "check_revision",
                                           "owner_generation", "attempt_id")}
            f.op("evidence", dict(base, evidence_id="ev-b", kind="artifact",
                                  name="b.json", content_base64="e30="), "impl-a")
            f.op("submit", dict(base, report_id="rep-b", claim="pass",
                                summary="ok", artifact_ids=["ev-b"]), "impl-a")
            return {"ok": True, "exit_code": 0, "timed_out": False, "duration_ms": 5,
                    "error": None, "stderr_tail": ""}
        with mock.patch.object(orchestrator, "_run_adapter", side_effect=run_per_check):
            cycle = self.service.run_cycle(max_tasks=2)
        self.assertEqual(calls, ["check-a", "check-b"])
        self.assertEqual(cycle["dispatched"], 2)
        self.assertEqual(cycle["errors"], 1)
        self.assertIn("temporary ledger error", cycle["actions"][0]["failure_record_error"])
        self.assertEqual(cycle["actions"][0]["stage"], "model")
        self.assertEqual(cycle["actions"][0]["error_kind"], "ValueError")
        self.assertTrue(cycle["actions"][1]["progressed"])

    def test_worker_progressed_breaks_on_non_advancing_cursor(self):
        stalled_client = mock.Mock()
        stalled_client.request.return_value = {"events": [], "has_more": True, "next_after": 5}
        svc = orchestrator.Orchestrator(self.cfg, self.root / "state-stalled", stalled_client)
        packet = {"check_id": "check-a", "principal_id": "impl-a", "role": "implementer",
                  "attempt_id": "att-1", "owner_generation": 1, "check_revision": 1}
        self.assertFalse(svc._worker_progressed(packet, 5, 10))
        self.assertEqual(stalled_client.request.call_count, 1)

    def test_provider_agnostic_failure_stages_are_accepted(self):
        self.fixture.scope()
        self.cfg["workers"][0]["implementer"]["argv"] = [
            self.python, "-c", "import sys; print('RELAY_FAILURE model InvalidResponse', file=sys.stderr); sys.exit(1)",
        ]
        cycle = self.service.run_cycle(max_tasks=1)
        self.assertEqual(cycle["errors"], 1)
        event = self.client.request("GET", "/v1/events?after=0")["events"][-1]
        self.assertEqual(event["operation"], "worker_failure")
        self.assertEqual(event["data"]["stage"], "model")
        self.assertEqual(event["data"]["error_kind"], "InvalidResponse")


if __name__ == "__main__":
    unittest.main(verbosity=2)
