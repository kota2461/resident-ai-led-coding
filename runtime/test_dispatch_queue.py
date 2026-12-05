"""Runner-scoped discovery on existing v0.3 data and application transitions."""
import concurrent.futures
from contextlib import contextmanager
import sqlite3
import unittest

import test_runs
from ledger import Ledger, LedgerError


class DispatchQueueTests(unittest.TestCase):
    def setUp(self):
        self.f = test_runs.RunTests()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()

    def queue(self, who="runner-a", project="demo", after=0, limit=25):
        return self.f.ledger.dispatch_queue(self.f.tokens[who], project, after, limit)

    def test_discovery_is_project_and_runner_scoped_and_does_not_claim(self):
        f = self.f
        f.op("command_register", dict(f.registration, command_id="other-command", runner_principal_id="runner-b"))
        second = f.definition("check-b", execution={"command_id": "other-command", "command_revision": "v1"})
        f.scope([f.definition(), second])
        own = f.request_run(f.ready(), "own-run")
        other_report = f.ready("check-b")
        payload = dict(f.target("check-b", f.assignments[("check-b", "verifier")]), report_id=other_report["id"],
                       run_id="other-run", command_id="other-command", command_revision="v1",
                       input_bindings={"input/data.json": other_report["payload"]["artifact_ids"][0]})
        f.op("run_request", payload, "verify-a")
        stamp = f.snapshot()["snapshot_id"]
        expected = {"run_id": "own-run", "check_id": "check-a", "command_id": "check-json", "command_revision": "v1",
                    "sequence": own["response"]["record_sequence"], "state": "queued"}
        page = self.queue()
        self.assertEqual(page, {"project_id": "demo", "runner_principal_id": "runner-a", "items": [expected],
                                "next_after": expected["sequence"], "scan_through": expected["sequence"], "has_more": False})
        self.assertEqual([entry["run_id"] for entry in self.queue("runner-b")["items"]], ["other-run"])
        self.assertEqual(f.snapshot()["snapshot_id"], stamp)
        self.assertIsNone(f.ledger.run(f.tokens["runner-a"], "demo", "own-run")["claim"])
        for principal in ("admin", "coord", "verify-a", "impl-a", "viewer"):
            with self.subTest(principal=principal), self.assertRaises(LedgerError) as caught:
                self.queue(principal)
            self.assertEqual(caught.exception.status, 403)
        with self.assertRaises(LedgerError) as caught:
            self.queue(project="forbidden")
        self.assertEqual(caught.exception.status, 403)
        for after, limit in ((-1, 1), (0, 101), (0, 0), (True, 1), (0, 1.5)):
            with self.subTest(after=after, limit=limit), self.assertRaises(LedgerError):
                self.queue(after=after, limit=limit)

    def test_filtered_pages_advance_past_stale_unclaimed_work(self):
        f = self.f
        changes = ("revision", "report", "implementer", "verifier", "unchanged")
        f.scope([f.definition("check-" + change) for change in changes])
        runs = {}
        for change in changes:
            check = "check-" + change
            report = f.ready(check)
            runs[change] = f.request_run(report, "run-" + change)
            if change == "revision":
                f.revise(check)
            elif change == "report":
                f.submit(check)
            elif change in {"implementer", "verifier"}:
                f.assign(check, change)
        # v0.5.0 の dispatch_supersede トリガーにより失効した未 claim 行は即座に除去され、空ページが発生しない。
        page = self.queue(after=0, limit=1)
        self.assertEqual([entry["run_id"] for entry in page["items"]], ["run-unchanged"])
        self.assertEqual(page["next_after"], runs["unchanged"]["response"]["record_sequence"])
        self.assertEqual(page["scan_through"], runs["unchanged"]["response"]["record_sequence"])
        self.assertFalse(page["has_more"])
        empty = self.queue(after=page["next_after"], limit=1)
        self.assertEqual((empty["items"], empty["next_after"], empty["has_more"]), ([], page["next_after"], False))

    def test_legacy_stale_entries_in_dispatch_pending_still_advance_cursor_and_are_cleaned_on_upgrade(self):
        # v0.4 相当で未 claim 失効行が残留している場合でも安全にスキップし、再オープン移行で掃除されることを検証する。
        f = self.f
        f.scope([f.definition("check-stale"), f.definition("check-live")])
        with sqlite3.connect(f.ledger.db_path) as db:
            db.execute("DROP TRIGGER dispatch_supersede")
        stale_run = f.request_run(f.ready("check-stale"), "run-stale")
        f.revise("check-stale")
        live_run = f.request_run(f.ready("check-live"), "run-live")
        # トリガー不在時でも _superseded_run により未 claim 失効行は提供されずカーソルが前進する。
        first = self.queue(after=0, limit=1)
        self.assertEqual(first["items"], [])
        self.assertEqual(first["next_after"], stale_run["response"]["record_sequence"])
        self.assertTrue(first["has_more"])
        second = self.queue(after=first["next_after"], limit=1)
        self.assertEqual([entry["run_id"] for entry in second["items"]], ["run-live"])
        self.assertFalse(second["has_more"])
        # v0.5.0 として再オープンするとトリガーが再設置され、残留ゴミ行も掃除される。
        reopened = Ledger(f.data)
        cleaned = reopened.dispatch_queue(f.tokens["runner-a"], "demo", after=0, limit=1)
        self.assertEqual([entry["run_id"] for entry in cleaned["items"]], ["run-live"])
        self.assertFalse(cleaned["has_more"])

    def test_late_historical_submission_cannot_hide_current_queued_work(self):
        f = self.f
        f.scope()
        first = f.ready()
        old_assignment = f.assignments[("check-a", "implementer")]
        f.assign()
        current = f.submit()
        run = f.request_run(current)
        late = f.submit(assignment=old_assignment, artifacts=first["payload"]["artifact_ids"])
        self.assertFalse(late["response"]["accepted_current"])
        self.assertEqual([entry["run_id"] for entry in self.queue()["items"]], [run["id"]])

    def test_v03_backfill_reopens_and_retains_superseded_claim_for_recovery(self):
        f = self.f
        # Restore the exact v0.3 records-only schema in this temporary DB. Write
        # through the unchanged v0.3 request/claim/finish API before reopening.
        with sqlite3.connect(f.ledger.db_path) as db:
            db.execute("DROP TRIGGER dispatch_new_request")
            db.execute("DROP TRIGGER dispatch_finished")
            db.execute("DROP TRIGGER IF EXISTS dispatch_supersede")
            db.execute("DROP INDEX records_run_boundary")
            db.execute("DROP TABLE dispatch_pending")
        f.scope([f.definition(), f.definition("check-b")])
        report = f.ready()
        old = f.request_run(report, "claimed-old")
        claim = f.claim(old)
        f.request_run(report, "queued-old")
        fresh = f.request_run(report, "fresh")
        other = f.request_run(f.ready("check-b"), "finished")
        f.finish(other, f.claim(other))
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as workers:
            copies = list(workers.map(lambda _: Ledger(f.data), range(2)))
        for ledger in copies:
            items = ledger.dispatch_queue(f.tokens["runner-a"], "demo")["items"]
            self.assertEqual([(item["run_id"], item["state"]) for item in items],
                             [("claimed-old", "claimed"), ("fresh", "queued")])
        closed = f.finish(old, claim)
        self.assertFalse(closed["accepted_current"])
        self.assertEqual([item["run_id"] for item in self.queue()["items"]], [fresh["id"]])
        f.finish(fresh, f.claim(fresh))
        self.assertEqual(self.queue()["items"], [])
        self.assertEqual(f.ledger.run(f.tokens["runner-a"], "demo", "finished")["result"]["outcome"], "passed")

    def test_json_disabled_sqlite_keeps_base_features_until_a_dispatch_index_is_installed(self):
        class JsonDisabledLedger(Ledger):
            @contextmanager
            def _connection(self):
                with super()._connection() as db:
                    def authorizer(action, first, second, database, trigger):
                        if action == sqlite3.SQLITE_FUNCTION and second == "json_extract":
                            return sqlite3.SQLITE_DENY
                        return sqlite3.SQLITE_OK
                    db.set_authorizer(authorizer)
                    yield db

        directory = self.f.data.parent / "legacy"
        limited = JsonDisabledLedger(directory)
        admin = self.f.tokens["admin"]
        runner = self.f.tokens["runner-a"]
        limited.bootstrap(admin)
        limited.apply(admin, "principal", {"request_id": "add-runner", "principal_id": "runner", "role": "runner",
                                         "projects": ["demo"], "token": runner})
        scope = {"request_id": "scope-v1", "project_id": "demo", "scope_revision": "v1", "reason": "test", "checks": []}
        limited.apply(admin, "scope", scope)
        self.assertEqual(limited.snapshot(admin, "demo")["scope_revision"], "v1")
        with self.assertRaisesRegex(LedgerError, "requires SQLite") as error:
            limited.dispatch_queue(runner, "demo")
        self.assertEqual(error.exception.status, 503)
        upgraded = Ledger(directory)
        self.assertEqual(upgraded.dispatch_queue(runner, "demo")["items"], [])
        with self.assertRaisesRegex(LedgerError, "dispatch index"):
            JsonDisabledLedger(directory)
        with self.assertRaisesRegex(LedgerError, "dispatch index"):
            limited.apply(admin, "scope", dict(scope, request_id="scope-v2", scope_revision="v2"))
        self.assertEqual(upgraded.snapshot(admin, "demo")["scope_revision"], "v1")
