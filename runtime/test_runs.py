"""Registered-run authority and binding tests; subprocesses are tested separately."""

import base64
import concurrent.futures
import copy
import hashlib
import json
import sqlite3
import unittest

import test_ledger as existing
from ledger import Ledger, LedgerError


class RunTests(unittest.TestCase):
    identifier = existing.LedgerTests.identifier
    op = existing.LedgerTests.op
    reject = existing.LedgerTests.reject
    snapshot = existing.LedgerTests.snapshot
    row = existing.LedgerTests.row
    assign = existing.LedgerTests.assign
    target = existing.LedgerTests.target
    evidence = existing.LedgerTests.evidence
    submit = existing.LedgerTests.submit
    inspect = existing.LedgerTests.inspect
    verification_payload = existing.LedgerTests.verification_payload
    ready = existing.LedgerTests.ready
    revise = existing.LedgerTests.revise
    scope = existing.LedgerTests.scope

    def setUp(self):
        existing.LedgerTests.setUp(self)
        for name in ("runner-a", "runner-b"):
            self.tokens[name] = "synthetic-" + name + "-" + "z" * 40
            self.op("principal", {"principal_id": name, "role": "runner", "projects": ["demo"], "token": self.tokens[name]})
        self.manifest = {"argv": ["/registered/python", "-I", "/registered/check.py", "input/data.json"],
                         "input_paths": ["input/data.json"],
                         "pinned_files": [{"path": "/registered/python", "sha256": "0" * 64},
                                          {"path": "/registered/check.py", "sha256": "1" * 64}],
                         "timeout_seconds": 10, "max_output_bytes": 262144}
        self.registration = {"project_id": "demo", "command_id": "check-json", "command_revision": "v1",
                             "runner_principal_id": "runner-a", "manifest": self.manifest}
        self.command = self.op("command_register", self.registration)

    def definition(self, check_id="check-a", **changes):
        value = existing.LedgerTests.definition(self, check_id, method="independent_rerun",
                                                execution={"command_id": "check-json", "command_revision": "v1"})
        value.update(changes)
        if value["method"] == "artifact_inspection":
            value.pop("execution", None)
        return value

    def request_run(self, report, run_id=None, request_id=None):
        check = report["payload"]["check_id"]
        assignment = self.assignments[(check, "verifier")]
        payload = dict(self.target(check, assignment), report_id=report["id"], run_id=run_id or self.identifier("run"),
                       command_id="check-json", command_revision="v1",
                       input_bindings={"input/data.json": report["payload"]["artifact_ids"][0]})
        response = self.op("run_request", payload, assignment["principal_id"], request_id)
        return {"id": payload["run_id"], "payload": payload, "response": response}

    def claim(self, run, request_id=None):
        payload = {"project_id": "demo", "check_id": run["payload"]["check_id"], "run_id": run["id"],
                   "claim_id": self.identifier("claim")}
        response = self.op("run_claim", payload, "runner-a", request_id)
        return {"payload": payload, "response": response}

    def finish_payload(self, run, claim, **changes):
        value = dict(claim["payload"], outcome="passed", exit_code=0,
                     started_at="2026-12-01T00:00:00Z", finished_at="2026-12-01T00:00:01Z", duration_ms=1000,
                     environment={"os": "test", "python": "3.10", "runner_version": "0.3"},
                     stdout_base64=base64.b64encode(b"actual stdout\n").decode(), stderr_base64="",
                     stdout_bytes=14, stderr_bytes=0, stdout_truncated=False, stderr_truncated=False,
                     inputs_unchanged=True, error="")
        value.update(changes)
        return value

    def finish(self, run, claim, **changes):
        return self.op("run_finish", self.finish_payload(run, claim, **changes), "runner-a")

    def run_inspect(self, report, run):
        assignment = self.assignments[(report["payload"]["check_id"], "verifier")]
        return self.op("run_inspect", dict(self.target(report["payload"]["check_id"], assignment),
                       report_id=report["id"], run_id=run["id"]), assignment["principal_id"])

    def positive_payload(self, report, run, result="pass"):
        self.inspect(report)
        note = self.evidence(report["payload"]["check_id"], kind="review_note")
        value = self.verification_payload(report, result=result, notes=[note["id"]],
                                           reason="この版の適用条件を実物と実行記録で確認" if result == "not_applicable" else None)
        value.update(method="independent_rerun", run_id=run["id"])
        return value

    def complete(self, report):
        run = self.request_run(report)
        self.finish(run, self.claim(run))
        self.run_inspect(report, run)
        value = self.positive_payload(report, run)
        self.op("verify", value, "verify-a")
        return run, value

    def test_registration_and_requests_reject_weaker_authority_or_arbitrary_commands(self):
        self.reject("command_register", dict(self.registration, command_revision="v2"), "coord")
        self.reject("command_register", dict(self.registration, command_revision="v2", runner_principal_id="impl-a"))
        self.reject("command_register", self.registration)
        self.reject("scope", {"project_id": "demo", "scope_revision": "v1", "reason": "x",
                               "checks": [self.definition(execution={"command_id": "missing", "command_revision": "v1"})]},
                    statuses=(404,))
        self.scope()
        report = self.ready()
        run = self.request_run(report)
        for change in ({"argv": ["anything"]}, {"command_revision": "v2"},
                       {"input_bindings": {"../escape": report["payload"]["artifact_ids"][0]}},
                       {"input_bindings": {"input/data.json": "other-artifact"}}):
            self.reject("run_request", dict(run["payload"], run_id=self.identifier("run"), **change), "verify-a")
        self.reject("run_request", dict(run["payload"], run_id=self.identifier("run")), "impl-a")
        self.reject("run_claim", {"project_id": "demo", "check_id": "check-a", "run_id": run["id"], "claim_id": "c"}, "runner-b")
        with self.assertRaises(LedgerError) as caught:
            self.ledger.run(self.tokens["viewer"], "another-project", run["id"])
        self.assertEqual(caught.exception.status, 403)

    def test_success_needs_artifact_and_log_inspection_and_is_not_automatic(self):
        self.scope()
        report = self.ready()
        run = self.request_run(report)
        claim = self.claim(run)
        result = self.finish(run, claim)
        self.assertEqual(self.snapshot()["summary"]["verified"], 0)
        self.assertEqual(self.row()["execution"]["state"], "passed")
        payload = self.positive_payload(report, run)
        self.reject("verify", payload, "verify-a")
        inspected = self.run_inspect(report, run)
        self.assertEqual(base64.b64decode(inspected["result"]["stdout"]["content_base64"]), b"actual stdout\n")
        self.assertEqual(result["stdout"]["sha256"], hashlib.sha256(b"actual stdout\n").hexdigest())
        self.reject("verify", dict(payload, method="artifact_inspection"), "verify-a")
        missing = dict(payload)
        missing.pop("run_id")
        self.reject("verify", missing, "verify-a")
        self.op("verify", payload, "verify-a")
        self.assertEqual(self.row()["display_status"], "verified")
        history = self.ledger.history(self.tokens["viewer"], "demo", "check-a")
        self.assertEqual(len(history["run_requests"]), 1)
        self.assertEqual(len(history["run_results"]), 1)
        self.assertEqual(len(history["run_inspections"]), 1)
        for value in (self.snapshot(), history, self.ledger.events(self.tokens["viewer"], "demo")):
            self.assertNotIn("content_base64", json.dumps(value))

    def test_claim_and_finish_are_single_use_atomic_and_idempotent(self):
        self.scope()
        report = self.ready()
        run = self.request_run(report, request_id="request-run-fixed")
        again = self.op("run_request", run["payload"], "verify-a", "request-run-fixed")
        self.assertEqual(again, run["response"])
        first = {"project_id": "demo", "check_id": "check-a", "run_id": run["id"], "claim_id": "claim-one"}
        def take(number):
            try:
                return self.op("run_claim", dict(first, claim_id="claim-" + str(number)), "runner-a", "claim-request-" + str(number))
            except LedgerError as exc:
                return exc.status
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            values = list(pool.map(take, (1, 2)))
        self.assertEqual(sum(isinstance(value, dict) for value in values), 1)
        self.assertIn(409, values)
        winner = next(value for value in values if isinstance(value, dict))
        number = winner["claim_id"].split("-")[-1]
        payload = dict(first, claim_id=winner["claim_id"])
        self.assertEqual(self.op("run_claim", payload, "runner-a", "claim-request-" + number), winner)
        claim = {"payload": payload}
        finish = self.finish_payload(run, claim)
        for who in ("impl-a", "verify-a", "runner-b", "admin"):
            self.reject("run_finish", finish, who)
        self.reject("run_finish", dict(finish, claim_id="other"), "runner-a")
        accepted = self.op("run_finish", finish, "runner-a", "finish-fixed")
        self.assertEqual(self.op("run_finish", finish, "runner-a", "finish-fixed"), accepted)
        self.reject("run_finish", dict(finish, exit_code=1, outcome="failed"), "runner-a")
        with self.assertRaises(LedgerError):
            self.op("run_finish", dict(finish, error="changed"), "runner-a", "finish-fixed")

    def test_failure_timeout_and_incomplete_logs_cannot_certify_or_skip_execution(self):
        self.scope()
        report = self.ready()
        outcomes = [dict(outcome="failed", exit_code=1), dict(outcome="timed_out", exit_code=-15),
                    dict(outcome="output_limit", stdout_bytes=15, stdout_truncated=True),
                    dict(outcome="start_failed", exit_code=None, started_at=None),
                    dict(outcome="input_changed", inputs_unchanged=False), dict(outcome="runner_error", exit_code=None),
                    dict(outcome="indeterminate", exit_code=None, started_at=None)]
        for change in outcomes:
            with self.subTest(change=change):
                run = self.request_run(report)
                claim = self.claim(run)
                self.finish(run, claim, **change)
                self.run_inspect(report, run)
                self.reject("verify", self.positive_payload(report, run), "verify-a")
                self.assertEqual(self.row()["display_status"], "blocked")
        na_report = self.submit(claim="not_applicable", reason="適用条件を調べる")
        na_run = self.request_run(na_report)
        self.finish(na_run, self.claim(na_run), outcome="indeterminate", exit_code=None, started_at=None)
        self.run_inspect(na_report, na_run)
        self.reject("verify", self.positive_payload(na_report, na_run, "not_applicable"), "verify-a")
        run = self.request_run(na_report)
        claim = self.claim(run)
        for change in ({"stdout_bytes": 0}, {"stdout_truncated": True}, {"inputs_unchanged": False},
                       {"exit_code": None}, {"started_at": None}, {"environment": {"TOKEN": "fake"}}):
            self.reject("run_finish", self.finish_payload(run, claim, **change), "runner-a")

    def test_changed_report_revision_or_assignment_makes_late_results_history_only(self):
        for change in ("report", "revision", "implementer", "verifier"):
            with self.subTest(change=change):
                check = "check-" + change
                definitions = [self.definition(check)]
                self.scope(definitions, revision="scope-" + change)
                report = self.ready(check)
                run = self.request_run(report)
                claim = self.claim(run)
                if change == "report":
                    self.submit(check)
                elif change == "revision":
                    self.revise(check)
                else:
                    self.assign(check, change)
                finished = self.finish(run, claim)
                self.assertFalse(finished["accepted_current"])
                view = self.ledger.run(self.tokens["viewer"], "demo", run["id"])
                self.assertFalse(view["current"])
                self.assertTrue(view["stale_reasons"])
                self.assertFalse(self.row(check)["execution"]["current"])
                self.assertNotEqual(self.row(check)["display_status"], "verified")

    def test_new_run_retires_old_verdict_and_previously_reviewed_dependents(self):
        self.scope([self.definition(), self.definition("check-child", method="artifact_inspection", dependencies=["check-a"]),
                    self.definition("check-untouched", method="artifact_inspection", dependencies=["check-a"])])
        parent = self.ready()
        old_run, old_verdict = self.complete(parent)
        child = self.ready("check-child")
        existing.LedgerTests.verify(self, child)
        self.assertEqual(self.row("check-child")["display_status"], "verified")
        child_revision = self.row("check-child")["check_revision"]
        untouched_revision = self.row("check-untouched")["check_revision"]
        new_run = self.request_run(parent)
        self.assertNotEqual(self.row()["display_status"], "verified")
        self.assertFalse(self.row()["secondary_check"]["current"])
        self.assertGreater(self.row("check-child")["check_revision"], child_revision)
        self.assertEqual(self.row("check-untouched")["check_revision"], untouched_revision)
        old_verdict["verification_id"] = self.identifier("late-verification")
        late = self.op("verify", old_verdict, "verify-a")
        self.assertFalse(late["accepted_current"])
        self.finish(new_run, self.claim(new_run))
        self.run_inspect(parent, new_run)
        self.op("verify", self.positive_payload(parent, new_run), "verify-a")
        self.assertEqual(self.row()["display_status"], "verified")
        self.assertNotEqual(self.row("check-child")["display_status"], "verified")
        self.assertFalse(self.ledger.run(self.tokens["viewer"], "demo", old_run["id"])["current"])

    def test_superseded_queued_run_and_cross_report_evidence_are_rejected(self):
        self.scope([self.definition(), self.definition("check-b")])
        report = self.ready()
        other = self.ready("check-b")
        old = self.request_run(report)
        new = self.request_run(report)
        self.reject("run_claim", {"project_id": "demo", "check_id": "check-a", "run_id": old["id"], "claim_id": "old"}, "runner-a")
        bad = dict(new["payload"], run_id="mismatched", input_bindings={"input/data.json": other["payload"]["artifact_ids"][0]})
        self.reject("run_request", bad, "verify-a")
        self.finish(new, self.claim(new))
        self.run_inspect(report, new)
        bad_verdict = self.positive_payload(other, new)
        self.reject("verify", bad_verdict, "verify-a")

    def test_existing_v2_database_survives_upgrade_and_logs_remain_immutable(self):
        self.scope()
        report = self.ready()
        run, _ = self.complete(report)
        before = self.ledger.run(self.tokens["viewer"], "demo", run["id"])
        for old_version in (2, 3):
            with sqlite3.connect(self.ledger.db_path) as db:
                db.execute(f"PRAGMA user_version={old_version}")
            reopened = Ledger(self.data)
            self.assertEqual(reopened.run(self.tokens["viewer"], "demo", run["id"]), before)
            with sqlite3.connect(self.ledger.db_path) as db:
                self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 4)
        with sqlite3.connect(self.ledger.db_path) as db:
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE evidence SET content=? WHERE evidence_id=?", (b"forged", run["id"] + ":stdout"))

    def test_failed_execution_blocked_next_action_mentions_logs_not_unverifiable(self):
        # 登録検査が failed になった直後の blocked 表示で、確認不能ではなく検査ログ確認を案内する。
        self.scope()
        report = self.ready()
        run = self.request_run(report)
        self.finish(run, self.claim(run), outcome="failed", exit_code=1)
        row = self.row()
        self.assertEqual(row["display_status"], "blocked")
        self.assertIn("登録検査の結果とログを確認", row["next_action"])

    def test_run_claim_and_run_inspect_replay_rehydrates_without_storing_base64_in_requests(self):
        # run_claim / run_inspect の冪等キャッシュにバイナリが複製されず、再送時に完全復元されることを検証する。
        self.scope()
        report = self.ready()
        run = self.request_run(report)
        claim_payload = {"project_id": "demo", "check_id": "check-a", "run_id": run["id"], "claim_id": "claim-cache"}
        claimed = self.op("run_claim", claim_payload, "runner-a", request_id="claim-cache-req")
        self.assertTrue(claimed["inputs"][0]["content_base64"])
        self.finish(run, {"payload": claim_payload})
        assignment = self.assignments[("check-a", "verifier")]
        inspect_payload = dict(self.target("check-a", assignment), report_id=report["id"], run_id=run["id"])
        inspected = self.op("run_inspect", inspect_payload, "verify-a", request_id="inspect-run-cache-req")
        self.assertTrue(inspected["result"]["stdout"]["content_base64"])
        with sqlite3.connect(self.ledger.db_path) as db:
            for principal, req_id in (("runner-a", "claim-cache-req"), ("verify-a", "inspect-run-cache-req")):
                stored = db.execute("SELECT response_json FROM requests WHERE principal_id=? AND request_id=?",
                                    (principal, req_id)).fetchone()[0]
                self.assertNotIn("content_base64", stored)
        self.assertEqual(self.op("run_claim", claim_payload, "runner-a", request_id="claim-cache-req"), claimed)
        self.assertEqual(self.op("run_inspect", inspect_payload, "verify-a", request_id="inspect-run-cache-req"), inspected)


if __name__ == "__main__":
    unittest.main()
