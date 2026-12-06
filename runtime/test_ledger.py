"""Acceptance tests for ledger authority, evidence, transitions, and progress.

Uses temporary local databases and synthetic credentials only. No model calls.
Run: python -m unittest -v test_ledger.py
"""

import base64
import concurrent.futures
import copy
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from ledger import Ledger, LedgerError


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="relay-ledger-test-")
        self.addCleanup(self.temp.cleanup)
        self.data = Path(self.temp.name) / "data"
        self.ledger = Ledger(self.data)
        self.tokens = {name: "test-only-" + name + "-" + "x" * 40 for name in
                       ("admin", "coord", "impl-a", "impl-b", "verify-a", "verify-b", "viewer")}
        self.sequence = 0
        self.assignments = {}
        self.ledger.bootstrap(self.tokens["admin"])
        for name, role in (("coord", "coordinator"), ("impl-a", "implementer"),
                           ("impl-b", "implementer"), ("verify-a", "verifier"),
                           ("verify-b", "verifier"), ("viewer", "viewer")):
            self.op("principal", {"principal_id": name, "role": role,
                                   "projects": ["demo"], "token": self.tokens[name]})

    def identifier(self, prefix):
        self.sequence += 1
        return prefix + "-" + str(self.sequence)

    def op(self, operation, payload, who="admin", request_id=None):
        data = copy.deepcopy(payload)
        data["request_id"] = request_id or self.identifier("request")
        return self.ledger.apply(self.tokens[who], operation, data)

    def reject(self, operation, payload, who="admin", statuses=(400, 403, 409, 413)):
        with self.assertRaises(LedgerError) as caught:
            self.op(operation, payload, who)
        self.assertIn(caught.exception.status, statuses)

    def definition(self, check_id="check-a", **changes):
        value = {
            "check_id": check_id, "entity_id": "entity-" + check_id,
            "entity_label": "日本語の対象 " + check_id, "entity_type": "feature",
            "stage": "implementation", "requirement_id": "req-" + check_id,
            "criterion_id": "criterion-" + check_id, "criterion_revision": "v1",
            "expected_result": "空の入力でも安全に表示できること", "required": True,
            "baseline": {"target_revision": "artifact-v1", "spec_revision": "v1", "contract_revision": "v1"},
            "dependencies": [], "contributors": ["impl-a"], "method": "artifact_inspection",
        }
        value.update(changes)
        return value

    def scope(self, checks=None, revision="scope-v1", **extra):
        payload = {"project_id": "demo", "scope_revision": revision,
                   "reason": "テスト対象を明示して基準版を固定", "checks": checks or [self.definition()]}
        payload.update(extra)
        return self.op("scope", payload, "coord")

    def snapshot(self):
        return self.ledger.snapshot(self.tokens["viewer"], "demo")

    def row(self, check_id="check-a"):
        return next(row for row in self.snapshot()["checks"] if row["check_id"] == check_id)

    def assign(self, check_id="check-a", role="implementer", who=None):
        who = who or ("impl-a" if role == "implementer" else "verify-a")
        payload = {"project_id": "demo", "check_id": check_id, "role": role,
                   "principal_id": who, "task_id": self.identifier("task"),
                   "operation_id": self.identifier("operation"), "attempt_id": self.identifier("attempt")}
        response = self.op("assign", payload, "coord")
        assignment = dict(payload, owner_generation=response["owner_generation"])
        self.assignments[(check_id, role)] = assignment
        return assignment

    def target(self, check_id, assignment, revision=None):
        return {"project_id": "demo", "check_id": check_id,
                "check_revision": self.row(check_id)["check_revision"] if revision is None else revision,
                "owner_generation": assignment["owner_generation"], "attempt_id": assignment["attempt_id"]}

    def evidence(self, check_id="check-a", assignment=None, kind="artifact", content=None,
                 evidence_id=None, revision=None):
        role = "implementer" if kind == "artifact" else "verifier"
        assignment = assignment or self.assignments[(check_id, role)]
        raw = content if content is not None else ("固定された実物 " + check_id).encode("utf-8")
        evidence_id = evidence_id or self.identifier("evidence")
        payload = dict(self.target(check_id, assignment, revision), evidence_id=evidence_id,
                       kind=kind, name="確認対象.txt", content_base64=base64.b64encode(raw).decode("ascii"))
        response = self.op("evidence", payload, assignment["principal_id"])
        return {"id": evidence_id, "raw": raw, "payload": payload, "response": response}

    def submit(self, check_id="check-a", assignment=None, artifacts=None, claim="pass", reason=None,
               revision=None, report_id=None):
        assignment = assignment or self.assignments[(check_id, "implementer")]
        if artifacts is None:
            artifacts = [self.evidence(check_id, assignment, revision=revision)["id"]]
        payload = dict(self.target(check_id, assignment, revision), report_id=report_id or self.identifier("report"),
                       claim=claim, summary="担当範囲の実物を提出", artifact_ids=artifacts)
        if reason is not None:
            payload["not_applicable_reason"] = reason
        response = self.op("submit", payload, assignment["principal_id"])
        return {"id": payload["report_id"], "payload": payload, "response": response}

    def inspect(self, report, assignment=None):
        check_id = report["payload"]["check_id"]
        assignment = assignment or self.assignments[(check_id, "verifier")]
        payload = dict(self.target(check_id, assignment, report["payload"]["check_revision"]), report_id=report["id"])
        return self.op("inspect", payload, assignment["principal_id"])

    def verification_payload(self, report, assignment=None, result="pass", notes=None, reason=None):
        check_id = report["payload"]["check_id"]
        assignment = assignment or self.assignments[(check_id, "verifier")]
        payload = dict(self.target(check_id, assignment, report["payload"]["check_revision"]),
                       verification_id=self.identifier("verification"), report_id=report["id"], result=result,
                       method="artifact_inspection", findings="対象版の実物と受入条件を照合した",
                       observed_result="条件に対応する動作または記載を確認", review_evidence_ids=notes or [])
        if reason is not None:
            payload["not_applicable_reason"] = reason
        return payload

    def verify(self, report, assignment=None, result="pass", reason=None):
        check_id = report["payload"]["check_id"]
        assignment = assignment or self.assignments[(check_id, "verifier")]
        notes = []
        if result in ("pass", "not_applicable"):
            self.inspect(report, assignment)
            notes = [self.evidence(check_id, assignment, "review_note", revision=report["payload"]["check_revision"])["id"]]
        payload = self.verification_payload(report, assignment, result, notes, reason)
        return self.op("verify", payload, assignment["principal_id"])

    def ready(self, check_id="check-a"):
        self.assign(check_id)
        self.assign(check_id, "verifier")
        return self.submit(check_id)

    def revise(self, check_id="check-a"):
        return self.op("revise", {"project_id": "demo", "check_id": check_id,
                                  "baseline": {"target_revision": "artifact-v2", "spec_revision": "v1", "contract_revision": "v2"},
                                  "criterion_revision": "v2", "expected_result": "更新した接続契約に適合すること",
                                  "reason": "関連する契約と実装を更新"}, "coord")

    def test_definition_validation_and_stable_check_identity(self):
        invalid_sets = [
            [self.definition(required=None)], [self.definition(required="true")],
            [self.definition(), self.definition()],
            [self.definition(), self.definition("check-b", entity_id="entity-check-a", criterion_id="criterion-check-a")],
            [self.definition(dependencies=["missing"])],
            [self.definition(dependencies=["check-b"]), self.definition("check-b", dependencies=["check-a"])],
        ]
        for checks in invalid_sets:
            with self.subTest(checks=checks):
                self.reject("scope", {"project_id": "demo", "scope_revision": "scope-v1", "reason": "invalid", "checks": checks}, "coord")
        self.reject("scope", {"template_only": True, "project_id": "demo", "scope_revision": "scope-v1", "reason": "template", "checks": [self.definition()]}, "coord")
        self.scope()
        self.reject("scope", {"project_id": "demo", "scope_revision": "scope-v1", "reason": "silent mutation", "checks": [self.definition(expected_result="別の条件")]}, "coord")
        self.reject("scope", {"project_id": "demo", "scope_revision": "scope-v2", "reason": "ID reuse", "checks": [self.definition(criterion_id="different-meaning")]}, "coord")
        self.assertEqual(self.snapshot()["summary"]["required_total"], 1)

    def test_auth_roles_project_scope_and_distinct_tokens(self):
        self.scope()
        with self.assertRaises(LedgerError) as caught:
            self.ledger.snapshot("invalid-token", "demo")
        self.assertEqual(caught.exception.status, 401)
        with self.assertRaises(LedgerError) as caught:
            self.ledger.snapshot(self.tokens["viewer"], "private-other")
        self.assertEqual(caught.exception.status, 403)
        self.reject("principal", {"principal_id": "other", "role": "viewer", "projects": ["demo"], "token": "z" * 48}, "coord", (403,))
        self.reject("principal", {"principal_id": "token-alias", "role": "verifier", "projects": ["demo"], "token": self.tokens["impl-a"]})
        self.reject("principal", {"principal_id": "impl-a", "role": "verifier", "projects": ["demo"], "token": "z" * 48})
        payload = {"project_id": "demo", "check_id": "check-a", "role": "verifier", "principal_id": "impl-a",
                   "task_id": "t", "operation_id": "o", "attempt_id": "a"}
        self.reject("assign", payload, "impl-a", (403,))
        self.assertEqual(self.snapshot()["summary"]["verified"], 0)

    def test_report_is_not_verified_until_independent_inspection(self):
        self.scope()
        assignment = self.assign()
        self.assign(role="verifier")
        self.op("start", self.target("check-a", assignment), "impl-a")
        self.assertEqual(self.row()["display_status"], "in_progress")
        report = self.submit()
        self.assertTrue(report["response"]["accepted_current"])
        self.assertEqual(self.row()["display_status"], "review_pending")
        self.assertEqual(self.snapshot()["summary"]["verified"], 0)
        result = self.verify(report)
        self.assertTrue(result["accepted_current"])
        self.assertEqual(self.row()["display_status"], "verified")
        self.assertEqual(self.snapshot()["summary"]["percent"], 100)
        self.assertTrue(self.snapshot()["summary"]["complete"])

    def test_inspect_and_own_review_note_are_required_for_pass(self):
        self.scope()
        report = self.ready()
        verifier = self.assignments[("check-a", "verifier")]
        note = self.evidence(assignment=verifier, kind="review_note")
        self.reject("verify", self.verification_payload(report, notes=[note["id"]]), "verify-a")
        self.inspect(report)
        self.reject("verify", self.verification_payload(report), "verify-a")
        self.reject("verify", self.verification_payload(report, notes=report["payload"]["artifact_ids"]), "verify-a")
        wrong_method = self.verification_payload(report, notes=[note["id"]])
        wrong_method["method"] = "independent_rerun"
        self.reject("verify", wrong_method, "verify-a")
        forged = self.verification_payload(report, notes=[note["id"]])
        forged["principal_id"] = "verify-a"
        self.reject("verify", forged, "impl-a")
        self.assertEqual(self.snapshot()["summary"]["verified"], 0)
        self.op("verify", self.verification_payload(report, notes=[note["id"]]), "verify-a")
        self.assertEqual(self.row()["display_status"], "verified")

    def test_contributor_cannot_certify_own_artifact_under_verifier_role(self):
        self.scope([self.definition(contributors=["impl-a", "verify-a"])])
        self.assign()
        report = self.submit()
        try:
            self.assign(role="verifier")
            self.verify(report)
        except LedgerError as error:
            self.assertIn(error.status, (400, 403, 409))
        else:
            self.fail("A declared contributor was allowed to certify its own artifact")
        self.assertEqual(self.snapshot()["summary"]["verified"], 0)

    def test_failure_survives_start_and_new_report_does_not_reuse_verdict(self):
        self.scope()
        report = self.ready()
        self.verify(report, result="fail")
        self.assertEqual(self.row()["display_status"], "changes_requested")
        self.op("start", self.target("check-a", self.assignments[("check-a", "implementer")]), "impl-a")
        self.assertEqual(self.row()["display_status"], "changes_requested")
        repaired = self.submit()
        self.assertEqual(self.row()["display_status"], "review_pending")
        self.verify(repaired)
        self.assertEqual(self.row()["display_status"], "verified")
        third = self.submit()
        self.assertNotEqual(third["id"], repaired["id"])
        self.assertEqual(self.row()["display_status"], "review_pending")
        self.assertEqual(self.snapshot()["summary"]["verified"], 0)
        history = self.ledger.history(self.tokens["viewer"], "demo", "check-a")
        self.assertEqual(len(history["reports"]), 3)
        self.assertEqual(len(history["verifications"]), 2)
        self.assertIn("fail", json.dumps(history["verifications"]))

    def test_unverifiable_and_explicit_blockers_prevent_completion(self):
        self.scope()
        report = self.ready()
        block = dict(self.target("check-a", self.assignments[("check-a", "implementer")]),
                     blocker_id="block-a", reason="必要な入力が未確定", responsible_principal_id="coord",
                     next_action="進行担当が入力仕様を確定する", resolved=False)
        self.op("block", block, "impl-a")
        self.assertEqual(self.row()["display_status"], "blocked")
        self.verify(report, result="unverifiable")
        self.assertEqual(self.row()["display_status"], "blocked")
        self.assertFalse(self.snapshot()["summary"]["complete"])
        self.assertIn("必要な入力", json.dumps(self.row()["blockers"], ensure_ascii=False))
        self.op("block", dict(block, resolved=True), "coord")
        self.assertFalse(self.snapshot()["summary"]["complete"])
        self.verify(report)
        self.assertTrue(self.snapshot()["summary"]["complete"])
        self.op("block", dict(block, blocker_id="block-b"), "coord")
        self.assertFalse(self.snapshot()["summary"]["complete"])

    def test_old_implementer_generation_is_history_only(self):
        self.scope()
        original = self.assign()
        revision = self.row()["check_revision"]
        artifact = self.evidence(assignment=original)
        self.assign(who="impl-b")
        late = self.submit(assignment=original, artifacts=[artifact["id"]], revision=revision)
        self.assertFalse(late["response"]["accepted_current"])
        self.assertTrue(late["response"]["reasons"])
        self.assertEqual(self.snapshot()["summary"]["verified"], 0)
        forged = dict(late["payload"], report_id="forged-report", owner_generation=999999)
        self.reject("submit", forged, "impl-a", (403, 409))
        self.reject("submit", dict(late["payload"], report_id="wrong-principal"), "impl-b", (403, 409))
        self.assertIn(late["id"], json.dumps(self.ledger.history(self.tokens["viewer"], "demo", "check-a")))

    def test_old_verifier_generation_cannot_overwrite_current_report(self):
        self.scope()
        report = self.ready()
        old = self.assignments[("check-a", "verifier")]
        self.inspect(report, old)
        note = self.evidence(assignment=old, kind="review_note")
        old_payload = self.verification_payload(report, old, notes=[note["id"]])
        self.assign(role="verifier", who="verify-b")
        late = self.op("verify", old_payload, "verify-a")
        self.assertFalse(late["accepted_current"])
        self.assertEqual(self.row()["display_status"], "review_pending")
        self.verify(report)
        self.assertTrue(self.snapshot()["summary"]["complete"])
        newer_report = self.submit()
        old_report_verdict = self.verification_payload(report, notes=[])
        old_report_verdict["result"] = "fail"
        late = self.op("verify", old_report_verdict, "verify-b")
        self.assertFalse(late["accepted_current"])
        self.assertEqual(self.row()["display_status"], "review_pending")
        self.assertIn(newer_report["id"], json.dumps(self.row()["self_report"]))

    def test_evidence_is_immutable_bounded_and_bound_to_check(self):
        self.scope([self.definition(), self.definition("check-b")])
        self.assign()
        self.assign(role="verifier")
        raw = "日本語の実物\ncontent".encode("utf-8")
        artifact = self.evidence(content=raw, evidence_id="artifact-fixed")
        report = self.submit(artifacts=[artifact["id"]])
        received = self.inspect(report)["evidence"]
        self.assertEqual(len(received), 1)
        self.assertEqual(base64.b64decode(received[0]["content_base64"]), raw)
        self.assertEqual(received[0]["sha256"], hashlib.sha256(raw).hexdigest())
        self.assertEqual(received[0]["size"], len(raw))
        changed = dict(artifact["payload"], content_base64=base64.b64encode(b"changed").decode("ascii"))
        self.reject("evidence", changed, "impl-a", (409,))
        self.assign("check-b")
        wrong_check = dict(self.target("check-b", self.assignments[("check-b", "implementer")]),
                           report_id="foreign-artifact", claim="pass", summary="wrong check", artifact_ids=[artifact["id"]])
        self.reject("submit", wrong_check, "impl-a")
        oversized = dict(artifact["payload"], evidence_id="too-large", content_base64=base64.b64encode(b"a" * (1024 * 1024 + 1)).decode("ascii"))
        self.reject("evidence", oversized, "impl-a", (400, 413))
        self.reject("evidence", dict(artifact["payload"], evidence_id="bad-base64", content_base64="%%%"), "impl-a", (400,))
        self.reject("evidence", dict(artifact["payload"], evidence_id="server-path", source_path="/etc/passwd"), "impl-a", (400,))

    def test_project_progress_counts_all_entities_shared_checks_once(self):
        checks = [self.definition("shared", entity_type="interface", stage="contract"),
                  self.definition("feature", dependencies=["shared"]),
                  self.definition("optional", dependencies=["shared"], required=False),
                  self.definition("integration", entity_type="integration", stage="integration", dependencies=["feature"])]
        self.scope(checks)
        self.assertEqual(self.snapshot()["summary"]["required_total"], 3)
        for check_id in ("shared", "feature"):
            self.verify(self.ready(check_id))
        before = self.snapshot()["summary"]
        self.assertEqual(before["verified"], 2)
        self.assertEqual(before["denominator"], 3)
        self.assertFalse(before["complete"])
        self.verify(self.ready("integration"))
        summary = self.snapshot()["summary"]
        self.assertEqual(summary["verified"], 3)
        self.assertEqual(summary["denominator"], 3)
        self.assertEqual(summary["percent"], 100)
        self.assertTrue(summary["complete"])
        self.assign("feature")
        self.assertEqual(self.snapshot()["summary"]["required_total"], 3)

    def test_related_revision_stales_transitive_dependents_not_unrelated(self):
        checks = [self.definition("contract", stage="contract"),
                  self.definition("feature", dependencies=["contract"]),
                  self.definition("unrelated")]
        self.scope(checks)
        for check_id in ("contract", "feature", "unrelated"):
            self.verify(self.ready(check_id))
        revisions = {row["check_id"]: row["check_revision"] for row in self.snapshot()["checks"]}
        self.revise("contract")
        for check_id in ("contract", "feature"):
            self.assertEqual(self.row(check_id)["display_status"], "stale")
            self.assertGreater(self.row(check_id)["check_revision"], revisions[check_id])
            self.assertTrue(self.row(check_id)["stale_reasons"])
        self.assertEqual(self.row("unrelated")["display_status"], "verified")
        self.assertEqual(self.row("unrelated")["check_revision"], revisions["unrelated"])
        self.assertEqual(self.snapshot()["summary"]["verified"], 1)
        self.assertFalse(self.snapshot()["summary"]["complete"])
        history = self.ledger.history(self.tokens["viewer"], "demo", "contract")
        self.assertEqual(len(history["verifications"]), 1)
        self.assertIn("pass", json.dumps(history["verifications"]))

    def test_new_upstream_report_does_not_revive_old_downstream_pass(self):
        self.scope([self.definition("upstream"), self.definition("downstream", dependencies=["upstream"]),
                    self.definition("unrelated")])
        old_assignment = self.assign("upstream", who="impl-b")
        old_revision = self.row("upstream")["check_revision"]
        old_artifact = self.evidence("upstream", assignment=old_assignment, content=b"obsolete generation")
        for check_id in ("upstream", "downstream", "unrelated"):
            self.verify(self.ready(check_id))
        initial = {row["check_id"]: row for row in self.snapshot()["checks"]}
        self.assertTrue(self.snapshot()["summary"]["complete"])

        assignment = self.assignments[("upstream", "implementer")]
        artifact = self.evidence("upstream", content=b"changed upstream behavior, same declared baseline")
        payload = dict(self.target("upstream", assignment), request_id="upstream-replacement-request",
                       report_id="upstream-replacement-report", claim="pass", summary="成果物を差し替えた新しい申告",
                       artifact_ids=[artifact["id"]])
        response = self.ledger.apply(self.tokens["impl-a"], "submit", payload)
        self.assertTrue(response["accepted_current"])
        self.assertEqual(self.row("upstream")["check_revision"], initial["upstream"]["check_revision"])
        downstream_revision = self.row("downstream")["check_revision"]
        self.assertGreater(downstream_revision, initial["downstream"]["check_revision"])
        self.assertEqual(self.row("downstream")["display_status"], "stale")
        self.assertEqual(self.row("unrelated")["check_revision"], initial["unrelated"]["check_revision"])
        self.assertEqual(self.row("unrelated")["display_status"], "verified")

        replacement = {"id": payload["report_id"], "payload": payload}
        self.verify(replacement)
        self.assertEqual(self.row("upstream")["display_status"], "verified")
        self.assertEqual(self.row("downstream")["display_status"], "stale")
        self.assertEqual(self.snapshot()["summary"]["verified"], 2)
        self.assertFalse(self.snapshot()["summary"]["complete"])

        replay = self.ledger.apply(self.tokens["impl-a"], "submit", payload)
        self.assertEqual(replay, response)
        self.assertEqual(self.row("downstream")["check_revision"], downstream_revision)
        self.assertEqual(self.row("upstream")["display_status"], "verified")
        late = self.submit("upstream", assignment=old_assignment, artifacts=[old_artifact["id"]],
                           revision=old_revision, report_id="late-old-upstream-report")
        self.assertFalse(late["response"]["accepted_current"])
        self.assertEqual(self.row("downstream")["check_revision"], downstream_revision)
        self.assertEqual(self.row("downstream")["display_status"], "stale")
        self.assertEqual(self.row("upstream")["display_status"], "verified")
        self.assertEqual(self.row("unrelated")["display_status"], "verified")

    def test_delayed_same_principal_block_resolution_requires_current_fence(self):
        self.scope()
        old_assignment = self.assign()
        old_target = self.target("check-a", old_assignment)
        block = {"project_id": "demo", "check_id": "check-a", "blocker_id": "persistent-blocker",
                 "reason": "現行の依存確認が未完了", "responsible_principal_id": "impl-a",
                 "next_action": "現在の担当試行で依存を確認する", "resolved": False}
        self.op("block", block, "coord")
        current_assignment = self.assign(who="impl-a")
        self.assertGreater(current_assignment["owner_generation"], old_assignment["owner_generation"])
        self.assertNotEqual(current_assignment["attempt_id"], old_assignment["attempt_id"])
        delayed_resolution = dict(block, **{key: old_target[key] for key in
                                          ("check_revision", "owner_generation", "attempt_id")}, resolved=True)
        self.reject("block", delayed_resolution, "impl-a", (403, 409))
        self.reject("block", dict(block, resolved=True), "impl-a", (400, 403, 409))
        self.assertEqual(self.row()["display_status"], "blocked")
        self.assertTrue(self.row()["blockers"])
        current_target = self.target("check-a", current_assignment)
        current_resolution = dict(block, **{key: current_target[key] for key in
                                          ("check_revision", "owner_generation", "attempt_id")}, resolved=True)
        self.op("block", current_resolution, "impl-a")
        self.assertEqual(self.row()["blockers"], [])
        self.assertNotEqual(self.row()["display_status"], "blocked")

    def test_initial_upstream_report_stales_prechecked_dependent_only(self):
        self.scope([self.definition("upstream"), self.definition("downstream", dependencies=["upstream"]),
                    self.definition("unstarted", dependencies=["upstream"])])
        self.verify(self.ready("downstream"))
        prechecked = self.row("downstream")
        untouched_revision = self.row("unstarted")["check_revision"]
        self.assertEqual(prechecked["secondary_check"]["result"], "pass")
        self.assertEqual(prechecked["display_status"], "blocked")
        first_upstream_report = self.ready("upstream")
        self.assertGreater(self.row("downstream")["check_revision"], prechecked["check_revision"])
        self.assertEqual(self.row("downstream")["display_status"], "stale")
        self.assertEqual(self.row("unstarted")["check_revision"], untouched_revision)
        self.verify(first_upstream_report)
        self.assertEqual(self.row("upstream")["display_status"], "verified")
        self.assertEqual(self.row("downstream")["display_status"], "stale")
        self.assertEqual(self.row("unstarted")["check_revision"], untouched_revision)
        self.assertEqual(self.snapshot()["summary"]["verified"], 1)
        self.assertFalse(self.snapshot()["summary"]["complete"])

    def test_bounded_projections_keep_full_text_in_paginated_history(self):
        self.scope()
        implementer = self.assign()
        self.assign(role="verifier")
        artifact = self.evidence()
        long_summary = "S" * 65536
        long_findings = "F" * 65536
        long_observed = "O" * 65536
        payload = dict(self.target("check-a", implementer), report_id="long-report", claim="pass",
                       summary=long_summary, artifact_ids=[artifact["id"]])
        self.op("submit", payload, "impl-a")
        report = {"id": payload["report_id"], "payload": payload}
        self.inspect(report)
        note = self.evidence(kind="review_note")
        verification = self.verification_payload(report, notes=[note["id"]])
        verification.update(findings=long_findings, observed_result=long_observed)
        self.op("verify", verification, "verify-a")

        # A small, real sequence of transitions crosses the 50-operation page
        # boundary without fabricating hundreds of checks or huge responses.
        for index in range(26):
            blocker = {"project_id": "demo", "check_id": "check-a", "blocker_id": "page-block-" + str(index),
                       "reason": "一時的な確認待ち", "responsible_principal_id": "coord",
                       "next_action": "依存の確認結果を記録する", "resolved": False}
            self.op("block", blocker, "coord")
            self.op("block", dict(blocker, resolved=True), "coord")

        snapshot = self.snapshot()
        row = next(row for row in snapshot["checks"] if row["check_id"] == "check-a")
        self.assertLessEqual(snapshot["projection_limits"]["text_utf8_bytes"], 2000)
        for container, field in (("self_report", "summary"), ("secondary_check", "findings"),
                                 ("secondary_check", "observed_result")):
            self.assertLessEqual(len(row[container][field].encode("utf-8")), 2000)
            self.assertIn(container + "." + field, row["truncated_fields"])
        self.assertIn("/v1/history?", row["history_ref"])
        self.assertIn("check_id=check-a", row["history_ref"])
        self.assertTrue(snapshot["summary"]["complete"])
        self.assertLess(len(json.dumps(snapshot, ensure_ascii=False).encode("utf-8")), 24 * 1024 * 1024)

        after, page_count = 0, 0
        reports, verifications, blockers, event_sequences = [], [], [], []
        while True:
            page = self.ledger.history(self.tokens["viewer"], "demo", "check-a", after=after)
            page_count += 1
            self.assertEqual(page["cursor_kind"], "event_sequence")
            self.assertLessEqual(page["page_byte_limit"], 8 * 1024 * 1024)
            self.assertLessEqual(len(page["events"]), page["page_event_limit"])
            self.assertLessEqual(len(json.dumps(page, ensure_ascii=False).encode("utf-8")), page["page_byte_limit"])
            reports.extend(page["reports"])
            verifications.extend(page["verifications"])
            blockers.extend(page["blockers"])
            event_sequences.extend(event["sequence"] for event in page["events"])
            self.assertGreaterEqual(page["next_after"], after)
            if not page["has_more"]:
                break
            self.assertGreater(page["next_after"], after)
            self.assertLess(page_count, 10, "History pagination failed to make bounded progress")
            after = page["next_after"]
        self.assertGreaterEqual(page_count, 2)
        self.assertEqual(len(event_sequences), len(set(event_sequences)))
        self.assertEqual(len(reports), 1)
        self.assertEqual(reports[0]["summary"], long_summary)
        self.assertEqual(len(verifications), 1)
        self.assertEqual(verifications[0]["findings"], long_findings)
        self.assertEqual(verifications[0]["observed_result"], long_observed)
        self.assertEqual(len(blockers), 52)

        events = self.ledger.events(self.tokens["viewer"], "demo")
        compact_events = json.dumps(events, ensure_ascii=False)
        self.assertTrue(events["compact"])
        self.assertLessEqual(len(compact_events.encode("utf-8")), events["page_byte_limit"])
        for full_text in (long_summary, long_findings, long_observed):
            self.assertNotIn(full_text, compact_events)
        self.assertNotIn("content_base64", compact_events)
        self.assertLess(len(compact_events.encode("utf-8")), 65536)
        self.assertEqual({event["sequence"] for event in events["events"]}, set(event_sequences))
        for event in events["events"]:
            self.assertTrue(event["compact"])
            for payload_field in ("summary", "findings", "observed_result", "content_base64"):
                self.assertNotIn(payload_field, event["data"])

    def test_na_requires_independent_agreement_and_is_invalidated_by_scope(self):
        checks = [self.definition(), self.definition("check-b")]
        self.scope(checks)
        self.assign()
        self.assign(role="verifier")
        artifact = self.evidence()
        missing_reason = dict(self.target("check-a", self.assignments[("check-a", "implementer")]),
                              report_id="na-missing-reason", claim="not_applicable", summary="対象外", artifact_ids=[artifact["id"]])
        self.reject("submit", missing_reason, "impl-a", (400,))
        report = self.submit(artifacts=[artifact["id"]], claim="not_applicable", reason="今回のスコープに対象の機能が存在しない")
        self.assertEqual(self.snapshot()["summary"]["denominator"], 2)
        self.assertEqual(self.row()["display_status"], "review_pending")
        self.inspect(report)
        note = self.evidence(kind="review_note")
        self.reject("verify", self.verification_payload(report, notes=[note["id"]]), "verify-a")
        self.verify(report, result="not_applicable", reason="スコープ版と条件を照合し適用外と判断")
        self.assertEqual(self.row()["display_status"], "not_applicable")
        self.assertEqual(self.snapshot()["summary"]["not_applicable"], 1)
        self.assertEqual(self.snapshot()["summary"]["denominator"], 1)
        self.verify(self.ready("check-b"))
        self.assertTrue(self.snapshot()["summary"]["complete"])
        self.scope(checks, revision="scope-v2")
        self.assertEqual(self.snapshot()["summary"]["denominator"], 2)
        self.assertEqual(self.snapshot()["summary"]["not_applicable"], 0)
        self.assertFalse(self.snapshot()["summary"]["complete"])

    def test_zero_denominator_is_not_complete(self):
        self.scope([self.definition("optional", required=False)])
        summary = self.snapshot()["summary"]
        self.assertEqual(summary["denominator"], 0)
        self.assertIsNone(summary["percent"])
        self.assertFalse(summary["complete"])
        self.scope([self.definition("na-only")], revision="scope-v2")
        self.assign("na-only")
        self.assign("na-only", "verifier")
        report = self.submit("na-only", claim="not_applicable", reason="現在の対象にこの機能は含まれない")
        self.verify(report, result="not_applicable", reason="対象範囲の定義と照合済み")
        summary = self.snapshot()["summary"]
        self.assertEqual(summary["denominator"], 0)
        self.assertIsNone(summary["percent"])
        self.assertFalse(summary["complete"])

    def test_na_dependency_does_not_count_as_real_connection_success(self):
        self.scope([self.definition("connection", stage="contract"),
                    self.definition("integration", stage="integration", entity_type="integration", dependencies=["connection"])])
        self.assign("connection")
        self.assign("connection", "verifier")
        report = self.submit("connection", claim="not_applicable", reason="今回の対象に接続先が含まれない")
        self.verify(report, result="not_applicable", reason="対象範囲を照合し適用外と確認")
        integration = self.ready("integration")
        self.verify(integration)
        row = self.row("integration")
        self.assertEqual(row["secondary_check"]["result"], "pass")
        self.assertEqual(row["display_status"], "blocked")
        summary = self.snapshot()["summary"]
        self.assertEqual(summary["verified"], 0)
        self.assertEqual(summary["denominator"], 1)
        self.assertFalse(summary["complete"])

    def test_idempotency_persistence_and_no_plaintext_tokens(self):
        payload = {"project_id": "demo", "scope_revision": "scope-v1", "reason": "fixed", "checks": [self.definition()]}
        first = self.op("scope", payload, "coord", request_id="stable-request")
        repeated = self.op("scope", payload, "coord", request_id="stable-request")
        self.assertEqual(first, repeated)
        with self.assertRaises(LedgerError) as caught:
            self.op("scope", dict(payload, reason="different"), "coord", request_id="stable-request")
        self.assertEqual(caught.exception.status, 409)
        report = self.ready()
        self.verify(report)
        reopened = Ledger(self.data)
        self.assertTrue(reopened.snapshot(self.tokens["viewer"], "demo")["summary"]["complete"])
        with self.assertRaises(LedgerError) as caught:
            reopened.bootstrap("new-admin-" + "z" * 40)
        self.assertEqual(caught.exception.status, 409)
        visible = json.dumps([self.snapshot(), self.ledger.history(self.tokens["viewer"], "demo", "check-a"),
                              self.ledger.events(self.tokens["viewer"], "demo")])
        storage = b"".join(path.read_bytes() for path in self.data.glob("ledger.sqlite3*") if path.is_file())
        for token in self.tokens.values():
            self.assertNotIn(token, visible)
            self.assertNotIn(token.encode("ascii"), storage)

    def test_concurrent_same_submit_and_revision_verdict_race_are_atomic(self):
        self.scope()
        assignment = self.assign()
        self.assign(role="verifier")
        artifact = self.evidence()
        payload = dict(self.target("check-a", assignment), request_id="parallel-request", report_id="parallel-report",
                       claim="pass", summary="同じ送信の再試行", artifact_ids=[artifact["id"]])
        def send(_):
            return Ledger(self.data).apply(self.tokens["impl-a"], "submit", payload)
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(send, range(8)))
        self.assertTrue(all(result == results[0] for result in results))
        history = self.ledger.history(self.tokens["viewer"], "demo", "check-a")
        self.assertEqual(len(history["reports"]), 1)
        report = {"id": payload["report_id"], "payload": payload}
        self.inspect(report)
        note = self.evidence(kind="review_note")
        verification = self.verification_payload(report, notes=[note["id"]])
        verification["request_id"] = "race-verify"
        revision = {"request_id": "race-revise", "project_id": "demo", "check_id": "check-a",
                    "baseline": {"target_revision": "v2", "spec_revision": "v1", "contract_revision": "v2"},
                    "criterion_revision": "v2", "expected_result": "更新後の対象を確認", "reason": "race test"}
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(Ledger(self.data).apply, self.tokens["verify-a"], "verify", verification),
                       pool.submit(Ledger(self.data).apply, self.tokens["coord"], "revise", revision)]
            for future in futures:
                future.result(timeout=15)
        snapshot = self.snapshot()
        self.assertEqual(snapshot["summary"]["verified"], 0)
        self.assertFalse(snapshot["summary"]["complete"])
        self.assertNotEqual(self.row()["display_status"], "verified")
        self.assertEqual(len(self.ledger.history(self.tokens["viewer"], "demo", "check-a")["reports"]), 1)

    def test_requests_cache_omits_evidence_base64_and_rehydrates_on_replay(self):
        # inspect の応答に含まれる巨大な content_base64 を requests テーブルへ重複保存しないことを検証する。
        self.scope()
        report = self.ready()
        assignment = self.assignments[("check-a", "verifier")]
        payload = dict(self.target("check-a", assignment, report["payload"]["check_revision"]),
                       report_id=report["id"])
        first = self.op("inspect", payload, "verify-a", request_id="inspect-replay-fixed")
        self.assertTrue(first["evidence"][0]["content_base64"])
        with sqlite3.connect(self.ledger.db_path) as db:
            cached = db.execute("SELECT response_json FROM requests WHERE principal_id=? AND request_id=?",
                                ("verify-a", "inspect-replay-fixed")).fetchone()[0]
        self.assertNotIn("content_base64", cached)
        replayed = self.op("inspect", payload, "verify-a", request_id="inspect-replay-fixed")
        self.assertEqual(replayed, first)

    def test_scope_revision_preserves_unrelated_verified_checks_and_invalidates_changed_or_na(self):
        # 差分スコープ改訂で、無関係な verified 項目を維持しつつ、変更項目・依存先・N/A 項目のみ再確認へ戻す。
        checks_v1 = [
            self.definition("check-keep"),
            self.definition("check-change"),
            self.definition("check-dep", dependencies=["check-change"]),
            self.definition("check-na"),
        ]
        self.scope(checks_v1, revision="scope-v1")
        for cid in ("check-keep", "check-change", "check-dep"):
            self.verify(self.ready(cid))
        self.assign("check-na")
        self.assign("check-na", "verifier")
        na_report = self.submit("check-na", claim="not_applicable", reason="v1では対象外")
        self.verify(na_report, result="not_applicable", reason="v1のスコープ定義を確認済み")
        keep_rev_before = self.row("check-keep")["check_revision"]
        self.assertEqual(self.snapshot()["summary"]["verified"], 3)
        self.assertEqual(self.snapshot()["summary"]["not_applicable"], 1)

        checks_v2 = [
            self.definition("check-keep"),
            self.definition("check-change", criterion_revision="v2", expected_result="改訂後の期待結果"),
            self.definition("check-dep", dependencies=["check-change"]),
            self.definition("check-na"),
            self.definition("check-added"),
        ]
        res = self.scope(checks_v2, revision="scope-v2")
        self.assertEqual(res["unchanged_checks"], ["check-keep"])
        self.assertEqual(set(res["updated_checks"]), {"check-change", "check-dep", "check-na", "check-added"})
        self.assertEqual(self.row("check-keep")["check_revision"], keep_rev_before)
        self.assertEqual(self.row("check-keep")["display_status"], "verified")
        self.assertEqual(self.row("check-change")["display_status"], "stale")
        self.assertEqual(self.row("check-dep")["display_status"], "stale")
        self.assertEqual(self.row("check-na")["display_status"], "stale")
        self.assertEqual(self.row("check-added")["display_status"], "not_started")
        self.assertEqual(self.snapshot()["summary"]["verified"], 1)
        self.assertEqual(self.snapshot()["summary"]["not_applicable"], 0)
        # 変更されていない項目の履歴に重複定義が入らないことを確認する。
        keep_history = self.ledger.history(self.tokens["viewer"], "demo", "check-keep")
        self.assertEqual(len(keep_history["definitions"]), 1)

    def test_principal_revocation_blocks_auth_and_new_assignments(self):
        # 失効されたプリンシパルは認証・新規割当・ブロッカー担当指定が拒否され、履歴自体は不変のまま残る。
        self.scope()
        self.reject("principal_revoke", {"principal_id": "impl-b", "reason": "unauthorized"}, "coord", (403,))
        self.reject("principal_revoke", {"principal_id": "admin", "reason": "lockout"}, "admin", (409,))
        self.reject("principal_revoke", {"principal_id": "ghost", "reason": "missing"}, "admin", (404,))
        revoked = self.op("principal_revoke", {"principal_id": "impl-b", "reason": "トークン漏洩のため失効"},
                          "admin", request_id="revoke-impl-b-1")
        self.assertTrue(revoked["revoked"])
        # 同じ request_id の再送は冪等に同じ結果を返す。
        self.assertEqual(
            self.op("principal_revoke", {"principal_id": "impl-b", "reason": "トークン漏洩のため失効"},
                    "admin", request_id="revoke-impl-b-1"),
            revoked,
        )
        # 別 request_id での二重失効は 409。
        self.reject("principal_revoke", {"principal_id": "impl-b", "reason": "duplicate"}, "admin", (409,))
        with self.assertRaises(LedgerError) as caught:
            self.ledger.snapshot(self.tokens["impl-b"], "demo")
        self.assertEqual(caught.exception.status, 401)
        self.reject("assign", {"project_id": "demo", "check_id": "check-a", "role": "implementer",
                               "principal_id": "impl-b", "task_id": "t1", "operation_id": "o1", "attempt_id": "a1"},
                    "coord", (403,))
        self.reject("block", {"project_id": "demo", "check_id": "check-a", "blocker_id": "b1",
                              "reason": "test", "responsible_principal_id": "impl-b",
                              "next_action": "x", "resolved": False},
                    "coord", (403,))
        with sqlite3.connect(self.ledger.db_path) as db:
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("DELETE FROM principal_revocations WHERE principal_id='impl-b'")

    def test_user_question_blocking_pauses_only_target_check_while_other_checks_proceed(self):
        # blocking 質問は対象チェックのみ保留し、無関係な他チェックは並列で verified まで進められることを検証する。
        self.scope([self.definition("check-a"), self.definition("check-b")])
        q_payload = {
            "project_id": "demo", "question_id": "q-auth", "check_id": "check-a", "mode": "blocking",
            "title": "認証切れ時の遷移仕様", "question": "トークン期限切れ時にエラー画面と再ログインのどちらを優先しますか？",
            "context": "mock-a の認証フロー設計中に仕様未定義を検出",
            "options": [
                {"id": "a", "label": "エラー表示+再ログイン導線", "summary": "状態が明示的で実装も単純"},
                {"id": "b", "label": "自動リフレッシュ", "summary": "UXは良いが追加APIが必要"},
            ],
            "recommended_option": "a",
            "default_behavior": "check-a のみ保留し、check-b の実装と確認を継続する",
            "impact": "check-a のみ保留（check-b は影響なし）",
        }
        # viewer は質問起票不可。
        self.reject("question_open", q_payload, "viewer", (403,))
        opened = self.op("question_open", q_payload, "impl-a")
        self.assertEqual(opened["status"], "open")
        self.assertEqual(self.row("check-a")["display_status"], "blocked")
        self.assertIn("user_question_blocking", self.row("check-a")["tags"])
        self.assertIn("q-auth", self.row("check-a")["next_action"])
        # 無関係な check-b は質問待ちに影響されず verified まで完了できる。
        self.verify(self.ready("check-b"))
        self.assertEqual(self.row("check-b")["display_status"], "verified")
        self.assertFalse(self.snapshot()["summary"]["complete"])
        q_view = self.ledger.questions(self.tokens["viewer"], "demo")
        self.assertEqual(q_view["summary"]["open"], 1)
        self.assertEqual(q_view["summary"]["blocking_open"], 1)
        # 実装担当・確認担当・閲覧者はユーザー回答を勝手に確定できない。
        answer_payload = {"project_id": "demo", "question_id": "q-auth", "status": "answered",
                          "selected_option": "a", "answer": "A案で進めてください", "decided_by": "user"}
        for who in ("impl-a", "verify-a", "viewer"):
            self.reject("question_answer", answer_payload, who, (403,))
        # 進行役がユーザー回答を反映すると check-a のブロックが解除され、完了まで進められる。
        resolved = self.op("question_answer", answer_payload, "coord")
        self.assertEqual(resolved["status"], "answered")
        self.assertNotEqual(self.row("check-a")["display_status"], "blocked")
        self.verify(self.ready("check-a"))
        self.assertTrue(self.snapshot()["summary"]["complete"])
        q_after = self.ledger.questions(self.tokens["viewer"], "demo")
        self.assertEqual(q_after["summary"]["open"], 0)
        self.assertEqual(q_after["summary"]["answered"], 1)
        history = self.ledger.history(self.tokens["viewer"], "demo", "check-a")
        self.assertEqual(len(history["questions"]), 1)
        self.assertEqual(len(history["question_resolutions"]), 1)

    def test_user_question_provisional_allows_check_progress_but_holds_project_completion(self):
        # provisional 質問はチェック自体は止めないが、回答されるまでプロジェクト全体完了にしないことを検証する。
        self.scope([self.definition("check-a")])
        q_payload = {
            "project_id": "demo", "question_id": "q-copy", "check_id": "check-a", "mode": "provisional",
            "title": "空一覧時の仮文言確認", "question": "空状態メッセージの文言はこの案で問題ないですか？",
            "options": [
                {"id": "a", "label": "項目がありません", "summary": "簡潔な表現"},
                {"id": "b", "label": "まだデータがありません", "summary": "柔らかい表現"},
            ],
            "recommended_option": "a",
            "default_behavior": "A案で仮実装し事後確認待ちとする",
            "impact": "表示文言のみ（後で差し替え容易）",
        }
        # 存在しない recommended_option は 400 で拒否。
        self.reject("question_open", dict(q_payload, recommended_option="z"), "impl-a", (400,))
        self.op("question_open", q_payload, "impl-a")
        # 二重起票は 409。
        self.reject("question_open", q_payload, "impl-a", (409,))
        # provisional のためチェック自体は verified まで進められる。
        self.verify(self.ready("check-a"))
        self.assertEqual(self.row("check-a")["display_status"], "verified")
        self.assertIn("user_question_provisional", self.row("check-a")["tags"])
        # ただし未回答質問が残る間は全体完了にも個別エンティティ完了にもならない。
        snap_before = self.snapshot()
        self.assertFalse(snap_before["summary"]["complete"])
        self.assertFalse(snap_before["entities"][0]["summary"]["complete"])
        # superseded 時に selected_option を付けるのは 400。
        self.reject("question_answer", {"project_id": "demo", "question_id": "q-copy", "status": "superseded",
                                        "selected_option": "a", "answer": "不要化"}, "coord", (400,))
        self.op("question_answer", {"project_id": "demo", "question_id": "q-copy", "status": "answered",
                                    "selected_option": "a", "answer": "A案で承認", "decided_by": "user"}, "coord")
        # 二重回答は 409。
        self.reject("question_answer", {"project_id": "demo", "question_id": "q-copy", "status": "answered",
                                        "selected_option": "b", "answer": "上書き不可"}, "coord", (409,))
        snap_after = self.snapshot()
        self.assertTrue(snap_after["summary"]["complete"])
        self.assertTrue(snap_after["entities"][0]["summary"]["complete"])

    def test_user_question_error_boundaries_limits_idempotency_and_removed_check(self):
        # 質問キューのエラー境界（権限・冪等性・プロジェクト全体質問・スコープ除外後の不要化・未回答上限）を検証する。
        import ledger as ledger_mod
        self.scope([self.definition("check-a"), self.definition("check-b")])
        runner_token = "test-only-runner-q-" + "r" * 40
        self.op("principal", {"principal_id": "runner-q", "role": "runner", "projects": ["demo"], "token": runner_token})
        self.tokens["runner-q"] = runner_token
        base_q = {
            "project_id": "demo", "question_id": "q-proj", "mode": "blocking",
            "title": "全体方針確認", "question": "ログ保持期間は何日にしますか？",
            "options": [
                {"id": "a", "label": "30日", "summary": "標準"},
                {"id": "b", "label": "90日", "summary": "長期監査向け"},
            ],
            "default_behavior": "関連設定のみ保留", "impact": "プロジェクト全体の設定",
        }
        # runner は起票不可、重複 option id や空 options は 400、存在しない check_id は 404。
        self.reject("question_open", base_q, "runner-q", (403,))
        self.reject("question_open", dict(base_q, options=[]), "coord", (400,))
        self.reject("question_open", dict(base_q, options=[base_q["options"][0], base_q["options"][0]]), "coord", (400,))
        self.reject("question_open", dict(base_q, check_id="no-such-check"), "coord", (404,))
        # プロジェクト全体質問（check_id 省略）の起票と同一 request_id 冪等再送。
        first = self.op("question_open", base_q, "coord", request_id="q-open-idempotent")
        self.assertEqual(first["check_id"], "")
        self.assertEqual(self.op("question_open", base_q, "coord", request_id="q-open-idempotent"), first)
        # runner は回答不可、存在しない question_id 回答は 404、存在しない選択肢選択は 400。
        self.reject("question_answer", {"project_id": "demo", "question_id": "q-proj", "status": "answered", "answer": "x"}, "runner-q", (403,))
        self.reject("question_answer", {"project_id": "demo", "question_id": "q-missing", "status": "answered", "answer": "x"}, "coord", (404,))
        self.reject("question_answer", {"project_id": "demo", "question_id": "q-proj", "status": "answered", "selected_option": "z", "answer": "x"}, "coord", (400,))
        # 未回答上限（MAX_OPEN_QUESTIONS）超過時は 409 で拒否される。
        original_limit = ledger_mod.MAX_OPEN_QUESTIONS
        try:
            ledger_mod.MAX_OPEN_QUESTIONS = 1
            self.reject("question_open", dict(base_q, question_id="q-over-limit"), "coord", (409,))
        finally:
            ledger_mod.MAX_OPEN_QUESTIONS = original_limit
        # 回答の冪等再送。
        ans_payload = {"project_id": "demo", "question_id": "q-proj", "status": "answered", "selected_option": "a", "answer": "30日で確定"}
        ans = self.op("question_answer", ans_payload, "coord", request_id="q-ans-idempotent")
        self.assertEqual(self.op("question_answer", ans_payload, "coord", request_id="q-ans-idempotent"), ans)
        # チェック紐付け質問を起票後、そのチェックをスコープから外しても superseded で綺麗に閉じられる。
        self.op("question_open", dict(base_q, question_id="q-removed", check_id="check-b"), "impl-a")
        self.scope([self.definition("check-a")], revision="scope-v2")
        superseded = self.op("question_answer", {"project_id": "demo", "question_id": "q-removed",
                                                 "status": "superseded", "answer": "check-b 除外により不要化"}, "coord")
        self.assertEqual(superseded["status"], "superseded")
        self.assertEqual(self.ledger.questions(self.tokens["viewer"], "demo")["summary"]["open"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
