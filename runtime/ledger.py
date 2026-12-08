"""Transactional checklist ledger. Python 3.10+, standard library only.

The database is the service's private state. Application-level append-only
records do not replace operating-system protection of the database and tokens.
This module never runs commands, fetches URLs, or reads client-supplied paths.
"""

from __future__ import annotations

import base64
import binascii
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import uuid

from execution_contract import RunContractError, manifest_digest, validate_manifest


MAX_EVIDENCE = 1024 * 1024
MAX_REQUEST = 2 * 1024 * 1024
MAX_CHECKS = 500
MAX_ATTACHMENTS = 16
READ_PAGE_BYTES = 8 * 1024 * 1024
HISTORY_PAGE_EVENTS = 50
PROGRESS_TEXT_BYTES = 2000
PROGRESS_BLOCKERS = 5
PROGRESS_EXTRA_BYTES = 20 * 1024
ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}\Z", re.ASCII)
TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-]{32,128}\Z", re.ASCII)
RESERVED = {"con", "prn", "aux", "nul", "conin", "conout"} | {
    f"{prefix}{number}" for prefix in ("com", "lpt") for number in range(1, 10)
}
ROLES = {"coordinator", "implementer", "verifier", "viewer", "runner"}
METHODS = {"artifact_inspection", "independent_rerun"}
QUESTION_MODES = {"blocking", "provisional"}
QUESTION_RESOLUTIONS = {"answered", "superseded"}
MAX_QUESTION_OPTIONS = 8
MAX_OPEN_QUESTIONS = 200
RUN_OUTCOMES = {"passed", "failed", "timed_out", "output_limit", "start_failed",
                "input_changed", "runner_error", "indeterminate"}
MAX_RUN_LOG = 262144
DISPATCH_PAGE_LIMIT = 100
# Each accepted request captures the complete current report and both assignments.
# Only these subsequent records can supersede one of its immutable bindings.
RUN_BOUNDARY = """(kind IN ('definition','assignment','run_request')
                   OR (kind='report' AND json_extract(data_json,'$.accepted_current')=1))"""
STAGES = {"decision", "architecture", "mock", "contract", "design",
          "implementation", "test", "review", "integration", "acceptance"}
ENTITY_TYPES = {"project", "feature", "interface", "integration"}
DISPLAY_STATUSES = ("not_started", "in_progress", "review_pending", "verified",
                    "changes_requested", "blocked", "stale", "not_applicable")


class LedgerError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _json(value):
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError, RecursionError) as exc:
        raise LedgerError("Input must be finite JSON data") from exc


def _id(value, field):
    if not isinstance(value, str) or not ID_PATTERN.fullmatch(value):
        raise LedgerError(f"{field} must be an ASCII identifier of 1-128 characters")
    value = value.lower()
    if value in RESERVED:
        raise LedgerError(f"{field} uses a reserved device name")
    return value


def _text(value, field, maximum=4096, empty=False):
    if not isinstance(value, str) or (not empty and not value.strip()):
        raise LedgerError(f"{field} must be a non-empty string")
    try:
        size = len(value.encode("utf-8"))
    except UnicodeError as exc:
        raise LedgerError(f"{field} contains invalid Unicode") from exc
    if size > maximum:
        raise LedgerError(f"{field} exceeds its size limit", 413)
    return value


def _integer(value, field, minimum=1):
    if type(value) is not int or value < minimum or value > 2**63 - 1:
        raise LedgerError(f"{field} must be an integer >= {minimum}")
    return value


def _keys(value, required, optional=(), label="payload"):
    if not isinstance(value, dict) or any(not isinstance(k, str) for k in value):
        raise LedgerError(f"{label} must be a JSON object")
    if set(value) - set(required) - set(optional):
        raise LedgerError(f"{label} has unknown fields")
    if set(required) - set(value):
        raise LedgerError(f"{label} is missing required fields")


def _ids(values, field, maximum=128, minimum=0):
    if not isinstance(values, list) or not minimum <= len(values) <= maximum:
        raise LedgerError(f"{field} must contain {minimum}-{maximum} identifiers")
    values = [_id(value, field) for value in values]
    if len(set(values)) != len(values):
        raise LedgerError(f"{field} contains duplicate identifiers")
    return sorted(values)


def _enum(value, choices, field):
    if not isinstance(value, str) or value not in choices:
        raise LedgerError(f"{field} is not a supported value")
    return value


def _token(value):
    if not isinstance(value, str) or not TOKEN_PATTERN.fullmatch(value):
        raise LedgerError("Token must contain 32-128 URL-safe random characters")
    return value


def _baseline(value):
    fields = {"target_revision", "spec_revision", "contract_revision"}
    _keys(value, fields, label="baseline")
    return {key: _id(value[key], key) for key in sorted(fields)}


def _utc_timestamp(value, field, nullable=False):
    if nullable and value is None:
        return None
    value = _text(value, field, 64)
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None or parsed.utcoffset().total_seconds() != 0:
            raise ValueError("not UTC")
    except (ValueError, OverflowError) as exc:
        raise LedgerError(f"{field} must be a UTC ISO timestamp") from exc
    return parsed.isoformat(timespec="microseconds").replace("+00:00", "Z")


def _run_log(encoded, field):
    encoded = _text(encoded, field, 4 * ((MAX_RUN_LOG + 2) // 3), empty=True)
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError, UnicodeError) as exc:
        raise LedgerError(f"{field} must be valid base64") from exc
    if len(raw) > MAX_RUN_LOG:
        raise LedgerError("Run log exceeds its size limit", 413)
    return base64.b64encode(raw).decode("ascii")


def _strip_content_base64(value):
    # 大きな不変バイナリは evidence テーブルに正本があるため、イベントや要求キャッシュから除外する。
    if isinstance(value, dict):
        return {key: _strip_content_base64(item) for key, item in value.items() if key != "content_base64"}
    if isinstance(value, list):
        return [_strip_content_base64(item) for item in value]
    return value


def _definition(value):
    fields = {"check_id", "entity_id", "entity_label", "entity_type", "stage",
              "requirement_id", "criterion_id", "criterion_revision", "expected_result",
              "required", "baseline", "dependencies", "contributors", "method"}
    _keys(value, fields, {"execution"}, label="check definition")
    result = {}
    for field in ("check_id", "entity_id", "requirement_id", "criterion_id", "criterion_revision"):
        result[field] = _id(value[field], field)
    result["entity_label"] = _text(value["entity_label"], "entity_label", 512)
    result["entity_type"] = _enum(value["entity_type"], ENTITY_TYPES, "entity_type")
    result["stage"] = _enum(value["stage"], STAGES, "stage")
    result["expected_result"] = _text(value["expected_result"], "expected_result", 16384)
    if type(value["required"]) is not bool:
        raise LedgerError("required must be a boolean")
    result["required"] = value["required"]
    result["baseline"] = _baseline(value["baseline"])
    result["dependencies"] = _ids(value["dependencies"], "dependencies", MAX_CHECKS)
    result["contributors"] = _ids(value["contributors"], "contributors")
    result["method"] = _enum(value["method"], METHODS, "method")
    if result["method"] == "independent_rerun":
        execution = value.get("execution")
        _keys(execution, {"command_id", "command_revision"}, label="execution")
        result["execution"] = {key: _id(execution[key], key) for key in ("command_id", "command_revision")}
    elif "execution" in value:
        raise LedgerError("artifact_inspection cannot declare an execution")
    return result


FAILURE_STAGES = {"adapter", "model", "review_model", "ollama", "evidence", "submit", "inspect", "gpt", "verify"}
FAILURE_KINDS = {"TypeError", "ValueError", "KeyError", "ClientError", "OSError",
                 "TimeoutError", "InvalidResponse", "CommandFailed", "WorkerExit", "NoProgress"}


def _normalize(operation, payload):
    common = {"request_id"}
    definitions = {
        "principal": ({"principal_id", "role", "projects", "token"}, set()),
        "principal_revoke": ({"principal_id", "reason"}, set()),
        "scope": ({"project_id", "scope_revision", "reason", "checks"}, set()),
        "assign": ({"project_id", "check_id", "role", "principal_id", "task_id",
                    "operation_id", "attempt_id"}, set()),
        "worker_failure": ({"project_id", "check_id", "check_revision", "owner_generation",
                            "attempt_id", "role", "principal_id", "stage", "error_kind"}, set()),
        "start": ({"project_id", "check_id", "check_revision", "owner_generation", "attempt_id"}, set()),
        "evidence": ({"project_id", "check_id", "check_revision", "owner_generation", "attempt_id",
                      "evidence_id", "kind", "name", "content_base64"}, set()),
        "submit": ({"project_id", "check_id", "check_revision", "owner_generation", "attempt_id",
                    "report_id", "claim", "summary", "artifact_ids"}, {"not_applicable_reason"}),
        "inspect": ({"project_id", "check_id", "check_revision", "owner_generation", "attempt_id", "report_id"}, set()),
        "verify": ({"project_id", "check_id", "check_revision", "owner_generation", "attempt_id",
                    "verification_id", "report_id", "result", "method", "findings", "observed_result",
                    "review_evidence_ids"}, {"not_applicable_reason", "run_id"}),
        "revise": ({"project_id", "check_id", "baseline", "criterion_revision", "expected_result", "reason"}, set()),
        "block": ({"project_id", "check_id", "blocker_id", "reason", "responsible_principal_id",
                   "next_action", "resolved"}, {"check_revision", "owner_generation", "attempt_id"}),
        "command_register": ({"project_id", "command_id", "command_revision", "runner_principal_id", "manifest"}, set()),
        "run_request": ({"project_id", "check_id", "check_revision", "owner_generation", "attempt_id",
                         "report_id", "run_id", "command_id", "command_revision", "input_bindings"}, set()),
        "run_claim": ({"project_id", "check_id", "run_id", "claim_id"}, set()),
        "run_finish": ({"project_id", "check_id", "run_id", "claim_id", "outcome", "exit_code", "started_at",
                        "finished_at", "duration_ms", "environment", "stdout_base64", "stderr_base64",
                        "stdout_bytes", "stderr_bytes", "stdout_truncated", "stderr_truncated",
                        "inputs_unchanged", "error"}, set()),
        "run_inspect": ({"project_id", "check_id", "check_revision", "owner_generation", "attempt_id",
                         "report_id", "run_id"}, set()),
        "question_open": ({"project_id", "question_id", "mode", "title", "question", "options",
                           "default_behavior", "impact"},
                          {"check_id", "context", "recommended_option"}),
        "question_answer": ({"project_id", "question_id", "status", "answer"},
                            {"selected_option", "decided_by", "reference"}),
    }
    if operation not in definitions:
        raise LedgerError("Unknown operation")
    required, optional = definitions[operation]
    _keys(payload, common | required, optional)
    try:
        if len(_json(payload).encode("utf-8")) > MAX_REQUEST:
            raise LedgerError("Request exceeds 2 MiB", 413)
    except UnicodeError as exc:
        raise LedgerError("Request contains invalid Unicode") from exc
    result = dict(payload)
    for field in ("request_id", "project_id", "check_id", "principal_id", "task_id", "operation_id",
                  "attempt_id", "evidence_id", "report_id", "verification_id", "blocker_id",
                  "responsible_principal_id", "scope_revision", "criterion_revision", "command_id",
                  "command_revision", "runner_principal_id", "run_id", "claim_id", "question_id"):
        if field in result:
            result[field] = _id(result[field], field)
    for field in ("check_revision", "owner_generation"):
        if field in result:
            result[field] = _integer(result[field], field)
    for field in ("reason", "next_action"):
        if field in result:
            result[field] = _text(result[field], field)
    for field in ("summary", "findings", "observed_result"):
        if field in result:
            result[field] = _text(result[field], field, 65536)
    if "not_applicable_reason" in result:
        result["not_applicable_reason"] = _text(result["not_applicable_reason"], "not_applicable_reason")
    if operation == "principal":
        result["role"] = _enum(result["role"], ROLES, "role")
        result["projects"] = _ids(result["projects"], "projects", MAX_CHECKS)
        result["token"] = _token(result["token"])
    elif operation == "scope":
        if not isinstance(result["checks"], list) or len(result["checks"]) > MAX_CHECKS:
            raise LedgerError(f"checks must be a list of at most {MAX_CHECKS} items")
        result["checks"] = sorted((_definition(item) for item in result["checks"]), key=lambda item: item["check_id"])
        _validate_graph(result["checks"])
    elif operation == "worker_failure":
        result["role"] = _enum(result["role"], {"implementer", "verifier"}, "role")
        result["stage"] = _enum(result["stage"], FAILURE_STAGES, "stage")
        result["error_kind"] = _enum(result["error_kind"], FAILURE_KINDS, "error_kind")
    elif operation == "assign":
        result["role"] = _enum(result["role"], {"implementer", "verifier"}, "role")
    elif operation == "evidence":
        result["kind"] = _enum(result["kind"], {"artifact", "review_note"}, "kind")
        result["name"] = _text(result["name"], "name", 512)
        encoded = _text(result["content_base64"], "content_base64", 4 * ((MAX_EVIDENCE + 2) // 3), empty=True)
        try:
            content = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError, UnicodeError) as exc:
            raise LedgerError("content_base64 is not valid base64") from exc
        if len(content) > MAX_EVIDENCE:
            raise LedgerError("Evidence exceeds 1 MiB", 413)
        # Canonical base64 makes equivalent retries consistent.
        result["content_base64"] = base64.b64encode(content).decode("ascii")
    elif operation == "submit":
        result["claim"] = _enum(result["claim"], {"pass", "not_applicable"}, "claim")
        result["artifact_ids"] = _ids(result["artifact_ids"], "artifact_ids", MAX_ATTACHMENTS, 1)
        if result["claim"] == "not_applicable" and not result.get("not_applicable_reason"):
            raise LedgerError("N/A submission requires not_applicable_reason")
    elif operation == "verify":
        result["result"] = _enum(result["result"], {"pass", "fail", "unverifiable", "not_applicable"}, "result")
        result["method"] = _enum(result["method"], METHODS, "method")
        minimum = 1 if result["result"] in {"pass", "not_applicable"} else 0
        result["review_evidence_ids"] = _ids(result["review_evidence_ids"], "review_evidence_ids", MAX_ATTACHMENTS, minimum)
        if result["result"] == "not_applicable" and not result.get("not_applicable_reason"):
            raise LedgerError("N/A verification requires not_applicable_reason")
    elif operation == "revise":
        result["baseline"] = _baseline(result["baseline"])
        result["expected_result"] = _text(result["expected_result"], "expected_result", 16384)
    elif operation == "block":
        if type(result["resolved"]) is not bool:
            raise LedgerError("resolved must be a boolean")
    elif operation == "command_register":
        try:
            result["manifest"] = validate_manifest(result["manifest"])
        except RunContractError as exc:
            raise LedgerError(str(exc)) from exc
    elif operation == "run_request":
        bindings = result["input_bindings"]
        if not isinstance(bindings, dict) or not 1 <= len(bindings) <= MAX_ATTACHMENTS:
            raise LedgerError("input_bindings must map 1-16 registered paths to artifact IDs")
        result["input_bindings"] = {_text(path, "input path", 1024): _id(evidence_id, "evidence_id")
                                    for path, evidence_id in bindings.items()}
        if len(set(result["input_bindings"].values())) != len(bindings):
            raise LedgerError("Each input must reference a different artifact")
    elif operation == "run_finish":
        result["outcome"] = _enum(result["outcome"], RUN_OUTCOMES, "outcome")
        code = result["exit_code"]
        if code is not None and (type(code) is not int or not -(2**63) <= code < 2**63):
            raise LedgerError("exit_code must be an integer or null")
        result["started_at"] = _utc_timestamp(result["started_at"], "started_at", nullable=True)
        result["finished_at"] = _utc_timestamp(result["finished_at"], "finished_at")
        if result["started_at"] is not None and result["finished_at"] < result["started_at"]:
            raise LedgerError("finished_at precedes started_at")
        result["duration_ms"] = _integer(result["duration_ms"], "duration_ms", minimum=0)
        _keys(result["environment"], {"os", "python", "runner_version"}, label="environment")
        result["environment"] = {key: _text(value, key, 256) for key, value in result["environment"].items()}
        result["error"] = _text(result["error"], "error", 4096, empty=True)
        for stream in ("stdout", "stderr"):
            result[stream + "_base64"] = _run_log(result[stream + "_base64"], stream + "_base64")
            result[stream + "_bytes"] = _integer(result[stream + "_bytes"], stream + "_bytes", minimum=0)
        for field in ("stdout_truncated", "stderr_truncated", "inputs_unchanged"):
            if type(result[field]) is not bool:
                raise LedgerError(f"{field} must be a boolean")
        if result["outcome"] == "passed" and (code != 0 or result["started_at"] is None or
                not result["inputs_unchanged"] or result["stdout_truncated"] or result["stderr_truncated"]):
            raise LedgerError("passed requires exit 0, a start time, unchanged inputs and complete logs")
        if result["outcome"] == "failed" and (code is None or code == 0 or result["started_at"] is None):
            raise LedgerError("failed requires a nonzero exit code and a start time")
    elif operation == "question_open":
        result["mode"] = _enum(result["mode"], QUESTION_MODES, "mode")
        result["title"] = _text(result["title"], "title", 256)
        result["question"] = _text(result["question"], "question", 4096)
        result["default_behavior"] = _text(result["default_behavior"], "default_behavior", 1024)
        result["impact"] = _text(result["impact"], "impact", 1024)
        if "context" in result:
            result["context"] = _text(result["context"], "context", 4096)
        raw_options = result["options"]
        if not isinstance(raw_options, list) or not 1 <= len(raw_options) <= MAX_QUESTION_OPTIONS:
            raise LedgerError(f"options must contain 1-{MAX_QUESTION_OPTIONS} items")
        options = []
        seen_option_ids = set()
        for item in raw_options:
            _keys(item, {"id", "label", "summary"}, label="question option")
            opt_id = _id(item["id"], "option id")
            if opt_id in seen_option_ids:
                raise LedgerError("options contains duplicate option ids")
            seen_option_ids.add(opt_id)
            options.append({"id": opt_id, "label": _text(item["label"], "option label", 256),
                            "summary": _text(item["summary"], "option summary", 1024)})
        result["options"] = options
        if "recommended_option" in result:
            rec = _id(result["recommended_option"], "recommended_option")
            if rec not in seen_option_ids:
                raise LedgerError("recommended_option must match one of the declared option ids")
            result["recommended_option"] = rec
    elif operation == "question_answer":
        result["status"] = _enum(result["status"], QUESTION_RESOLUTIONS, "status")
        result["answer"] = _text(result["answer"], "answer", 4096)
        if "selected_option" in result:
            if result["status"] != "answered":
                raise LedgerError("selected_option can only be set when status is answered")
            result["selected_option"] = _id(result["selected_option"], "selected_option")
        if "decided_by" in result:
            result["decided_by"] = _text(result["decided_by"], "decided_by", 128)
        if "reference" in result:
            result["reference"] = _text(result["reference"], "reference", 512)
    return result


def _validate_graph(checks):
    by_id = {item["check_id"]: item for item in checks}
    if len(by_id) != len(checks):
        raise LedgerError("Duplicate check_id")
    identities = set()
    entities = {}
    for item in checks:
        identity = (item["entity_id"], item["stage"], item["criterion_id"])
        if identity in identities:
            raise LedgerError("Duplicate entity/stage/criterion condition")
        identities.add(identity)
        metadata = (item["entity_type"], item["entity_label"])
        if item["entity_id"] in entities and entities[item["entity_id"]] != metadata:
            raise LedgerError("Entity type and label must be consistent within the scope")
        entities[item["entity_id"]] = metadata
        if any(dep not in by_id for dep in item["dependencies"]):
            raise LedgerError("Dependency refers to an absent check")
    visiting, visited = set(), set()

    def visit(check_id):
        if check_id in visiting:
            raise LedgerError("Cyclic check dependencies")
        if check_id in visited:
            return
        visiting.add(check_id)
        for dependency in by_id[check_id]["dependencies"]:
            visit(dependency)
        visiting.remove(check_id)
        visited.add(check_id)

    for check_id in by_id:
        visit(check_id)


class Ledger:
    def __init__(self, data_dir):
        self.data_dir = Path(data_dir).expanduser().resolve()
        self.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db_path = self.data_dir / "ledger.sqlite3"
        try:
            with self._connection() as db:
                try:
                    self.dispatch_enabled = db.execute("SELECT json_extract('1','$')").fetchone()[0] == 1
                except sqlite3.OperationalError:
                    self.dispatch_enabled = False
                self._check_dispatch_compatibility(db)
                db.execute("PRAGMA journal_mode=WAL")
                version = db.execute("PRAGMA user_version").fetchone()[0]
                if version not in (0, 2, 3, 4):
                    raise LedgerError("Unsupported ledger database version", 409)
                db.executescript("""
                    CREATE TABLE IF NOT EXISTS principals (
                        principal_id TEXT PRIMARY KEY, role TEXT NOT NULL,
                        projects_json TEXT NOT NULL, token_hash TEXT NOT NULL UNIQUE,
                        session_id TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS principal_revocations (
                        principal_id TEXT PRIMARY KEY REFERENCES principals(principal_id),
                        reason TEXT NOT NULL, revoked_by TEXT NOT NULL, created_at TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS projects (
                        project_id TEXT PRIMARY KEY, scope_revision TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS scopes (
                        project_id TEXT NOT NULL, scope_revision TEXT NOT NULL,
                        data_json TEXT NOT NULL, created_at TEXT NOT NULL,
                        PRIMARY KEY(project_id, scope_revision)
                    );
                    CREATE TABLE IF NOT EXISTS checks (
                        project_id TEXT NOT NULL, check_id TEXT NOT NULL,
                        revision INTEGER NOT NULL, active INTEGER NOT NULL,
                        definition_json TEXT NOT NULL, updated_at TEXT NOT NULL,
                        PRIMARY KEY(project_id, check_id)
                    );
                    CREATE TABLE IF NOT EXISTS records (
                        sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                        kind TEXT NOT NULL, project_id TEXT NOT NULL, check_id TEXT NOT NULL,
                        record_id TEXT NOT NULL, revision INTEGER,
                        data_json TEXT NOT NULL, created_at TEXT NOT NULL,
                        UNIQUE(kind, project_id, record_id)
                    );
                    CREATE INDEX IF NOT EXISTS records_check ON records(project_id, check_id, kind, sequence);
                    CREATE TABLE IF NOT EXISTS evidence (
                        sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                        project_id TEXT NOT NULL, check_id TEXT NOT NULL,
                        evidence_id TEXT NOT NULL, metadata_json TEXT NOT NULL,
                        content BLOB NOT NULL, created_at TEXT NOT NULL,
                        UNIQUE(project_id, evidence_id)
                    );
                    CREATE INDEX IF NOT EXISTS evidence_check ON evidence(project_id, check_id);
                    CREATE TABLE IF NOT EXISTS events (
                        sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                        project_id TEXT, check_id TEXT, principal_id TEXT NOT NULL,
                        operation TEXT NOT NULL, data_json TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS events_project ON events(project_id, sequence);
                    CREATE INDEX IF NOT EXISTS events_project_check ON events(project_id, check_id, sequence);
                    CREATE TABLE IF NOT EXISTS requests (
                        principal_id TEXT NOT NULL, request_id TEXT NOT NULL,
                        operation TEXT NOT NULL, payload_hash TEXT NOT NULL,
                        response_json TEXT NOT NULL, created_at TEXT NOT NULL,
                        PRIMARY KEY(principal_id, request_id)
                    );
                    PRAGMA user_version=4;
                """)
                for table in ("principals", "principal_revocations", "scopes", "records", "evidence", "events", "requests"):
                    for action in ("UPDATE", "DELETE"):
                        db.execute(f"CREATE TRIGGER IF NOT EXISTS {table}_no_{action.lower()} "
                                   f"BEFORE {action} ON {table} BEGIN SELECT RAISE(ABORT, 'immutable record'); END")
            if self.dispatch_enabled:
                self._initialize_dispatch_index()
            try:
                os.chmod(self.db_path, 0o600)
            except OSError:
                pass
        except sqlite3.Error as exc:
            raise LedgerError("Could not initialize the local ledger database", 500) from exc

    def _check_dispatch_compatibility(self, db):
        if not self.dispatch_enabled and db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='dispatch_pending'").fetchone():
            raise LedgerError("This ledger has a dispatch index and requires SQLite with json_extract", 503)

    def _initialize_dispatch_index(self):
        """Install a derived list of unfinished requests, including v0.3/v0.4 data.

        The creation, backfill and trigger installation share a write transaction.
        Reads never update the queue. The triggers also track older ledger writers.
        """
        with self._transaction(write=True) as db:
            has_table = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='dispatch_pending'"
            ).fetchone()
            if not has_table:
                db.execute("""CREATE TABLE dispatch_pending (
                    sequence INTEGER PRIMARY KEY REFERENCES records(sequence), project_id TEXT NOT NULL,
                    check_id TEXT NOT NULL, run_id TEXT NOT NULL, runner_id TEXT NOT NULL,
                    runner_session TEXT NOT NULL, UNIQUE(project_id, run_id))""")
                db.execute("""CREATE INDEX dispatch_runner ON dispatch_pending
                              (project_id, runner_id, runner_session, sequence)""")
                db.execute("CREATE INDEX dispatch_check ON dispatch_pending(project_id, check_id)")
                db.execute(f"""CREATE INDEX records_run_boundary ON records(project_id, check_id, sequence)
                               WHERE {RUN_BOUNDARY}""")
                db.execute(f"""INSERT INTO dispatch_pending
                    SELECT r.sequence, r.project_id, r.check_id, r.record_id,
                           json_extract(r.data_json,'$.runner_principal_id'), json_extract(r.data_json,'$.runner_session_id')
                    FROM records AS r
                    WHERE r.kind='run_request' AND NOT EXISTS (
                        SELECT 1 FROM records WHERE kind='run_result' AND project_id=r.project_id AND record_id=r.record_id)
                    AND (EXISTS (
                        SELECT 1 FROM records WHERE kind='run_claim' AND project_id=r.project_id AND record_id=r.record_id)
                        OR NOT EXISTS (
                        SELECT 1 FROM records WHERE project_id=r.project_id AND check_id=r.check_id
                        AND sequence>r.sequence AND {RUN_BOUNDARY}))""")
                db.execute("""CREATE TRIGGER dispatch_new_request AFTER INSERT ON records WHEN NEW.kind='run_request'
                    BEGIN
                        DELETE FROM dispatch_pending WHERE project_id=NEW.project_id AND check_id=NEW.check_id
                        AND NOT EXISTS (SELECT 1 FROM records WHERE kind='run_claim'
                            AND project_id=NEW.project_id AND record_id=dispatch_pending.run_id);
                        INSERT INTO dispatch_pending VALUES (NEW.sequence, NEW.project_id, NEW.check_id, NEW.record_id,
                            json_extract(NEW.data_json,'$.runner_principal_id'), json_extract(NEW.data_json,'$.runner_session_id'));
                    END""")
                db.execute("""CREATE TRIGGER dispatch_finished AFTER INSERT ON records WHEN NEW.kind='run_result'
                    BEGIN
                        DELETE FROM dispatch_pending WHERE project_id=NEW.project_id AND run_id=NEW.record_id;
                    END""")
            has_supersede = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='trigger' AND name='dispatch_supersede'"
            ).fetchone()
            if not has_supersede:
                # 改版・担当変更・新申告で未 claim のまま失効した run_request を即座に掃除する。
                db.execute("""CREATE TRIGGER dispatch_supersede AFTER INSERT ON records
                    WHEN NEW.kind IN ('definition','assignment')
                      OR (NEW.kind='report' AND json_extract(NEW.data_json,'$.accepted_current')=1)
                    BEGIN
                        DELETE FROM dispatch_pending
                        WHERE project_id=NEW.project_id AND check_id=NEW.check_id
                          AND NOT EXISTS (SELECT 1 FROM records WHERE kind='run_claim'
                              AND project_id=NEW.project_id AND record_id=dispatch_pending.run_id);
                    END""")
                if has_table:
                    db.execute(f"""DELETE FROM dispatch_pending
                        WHERE NOT EXISTS (SELECT 1 FROM records WHERE kind='run_claim'
                            AND project_id=dispatch_pending.project_id AND record_id=dispatch_pending.run_id)
                        AND EXISTS (SELECT 1 FROM records WHERE project_id=dispatch_pending.project_id
                            AND check_id=dispatch_pending.check_id AND sequence>dispatch_pending.sequence
                            AND {RUN_BOUNDARY})""")

    @contextmanager
    def _connection(self):
        db = sqlite3.connect(str(self.db_path), timeout=15, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA busy_timeout=15000")
        db.execute("PRAGMA synchronous=FULL")
        try:
            yield db
        finally:
            db.close()

    @contextmanager
    def _transaction(self, write=False):
        try:
            with self._connection() as db:
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                try:
                    if write:
                        self._check_dispatch_compatibility(db)
                    yield db
                except BaseException:
                    db.rollback()
                    raise
                else:
                    db.commit()
        except sqlite3.IntegrityError as exc:
            raise LedgerError("A record with this identity already exists or violates an invariant", 409) from exc
        except sqlite3.OperationalError as exc:
            status = 503 if "locked" in str(exc).lower() else 500
            raise LedgerError("Ledger database operation could not be completed", status) from exc

    def _is_revoked(self, db, principal_id):
        return db.execute(
            "SELECT 1 FROM principal_revocations WHERE principal_id=?", (principal_id,)
        ).fetchone() is not None

    def _auth(self, db, token):
        if not isinstance(token, str) or not TOKEN_PATTERN.fullmatch(token):
            raise LedgerError("Valid bearer credentials are required", 401)
        digest = hashlib.sha256(token.encode("ascii")).hexdigest()
        row = db.execute("SELECT * FROM principals WHERE token_hash=?", (digest,)).fetchone()
        if row is None:
            raise LedgerError("Valid bearer credentials are required", 401)
        if self._is_revoked(db, row["principal_id"]):
            raise LedgerError("Principal credentials have been revoked", 401)
        return {"principal_id": row["principal_id"], "role": row["role"],
                "projects": json.loads(row["projects_json"]), "session_id": row["session_id"]}

    def _project_access(self, actor, project_id):
        if actor["role"] != "admin" and project_id not in actor["projects"]:
            raise LedgerError("Principal is not authorized for this project", 403)

    @staticmethod
    def _require_role(actor, roles):
        if actor["role"] not in roles:
            raise LedgerError("Principal is not authorized for this operation", 403)

    def _project(self, db, project_id):
        row = db.execute("SELECT * FROM projects WHERE project_id=?", (project_id,)).fetchone()
        if row is None:
            raise LedgerError("Project not found", 404)
        return dict(row)

    def _check(self, db, project_id, check_id, active=True):
        row = db.execute("SELECT * FROM checks WHERE project_id=? AND check_id=?", (project_id, check_id)).fetchone()
        if row is None:
            raise LedgerError("Check not found", 404)
        if active and not row["active"]:
            raise LedgerError("Check is no longer in the current scope", 409)
        return {"project_id": project_id, "check_id": check_id, "check_revision": row["revision"],
                "active": bool(row["active"]), "definition": json.loads(row["definition_json"]),
                "updated_at": row["updated_at"]}

    def _records(self, db, project, check_id=None, kind=None):
        clauses, args = ["project_id=?"], [project]
        if check_id is not None:
            clauses.append("check_id=?")
            args.append(check_id)
        if kind is not None:
            clauses.append("kind=?")
            args.append(kind)
        rows = db.execute("SELECT * FROM records WHERE " + " AND ".join(clauses) + " ORDER BY sequence", args)
        return [dict(json.loads(row["data_json"]), record_sequence=row["sequence"]) for row in rows]

    def _record(self, db, project, kind, record_id):
        row = db.execute("SELECT * FROM records WHERE project_id=? AND kind=? AND record_id=?",
                         (project, kind, record_id)).fetchone()
        if row is None:
            raise LedgerError(f"{kind} record not found", 404)
        return dict(json.loads(row["data_json"]), record_sequence=row["sequence"])

    def _insert(self, db, kind, record_id, data):
        cursor = db.execute("INSERT INTO records(kind,project_id,check_id,record_id,revision,data_json,created_at) VALUES(?,?,?,?,?,?,?)",
                            (kind, data["project_id"], data["check_id"], record_id, data.get("check_revision"),
                             _json(data), data["created_at"]))
        return dict(data, record_sequence=cursor.lastrowid)

    def _version(self, db, project, check_id, revision):
        rows = db.execute("SELECT data_json FROM records WHERE kind='definition' AND project_id=? AND check_id=? AND revision=?",
                          (project, check_id, revision)).fetchall()
        if len(rows) != 1:
            raise LedgerError("Unknown check_revision", 409)
        result = json.loads(rows[0]["data_json"])
        if not result["active"]:
            raise LedgerError("A removed check revision cannot be submitted", 409)
        return result

    def _assignments(self, db, project, check_id):
        result = {"implementer": None, "verifier": None}
        for item in self._records(db, project, check_id, "assignment"):
            result[item["role"]] = item
        return result

    def _assignment(self, db, actor, payload, role, allow_stale=False):
        self._require_role(actor, {role})
        check = self._check(db, payload["project_id"], payload["check_id"], active=not allow_stale)
        assignments = self._records(db, payload["project_id"], payload["check_id"], "assignment")
        assignment = next((item for item in assignments if item["role"] == role and
                           item["owner_generation"] == payload["owner_generation"]), None)
        if assignment is None or assignment["principal_id"] != actor["principal_id"] or assignment["session_id"] != actor["session_id"]:
            raise LedgerError("Unknown or unauthorized assignment generation", 403)
        if assignment["attempt_id"] != payload["attempt_id"]:
            raise LedgerError("attempt_id does not match the assignment", 409)
        version = self._version(db, payload["project_id"], payload["check_id"], payload["check_revision"])
        if payload["check_revision"] < assignment["assigned_revision"]:
            raise LedgerError("Assignment did not exist for this check revision", 409)
        current = self._assignments(db, payload["project_id"], payload["check_id"])[role]
        reasons = []
        if not check["active"]:
            reasons.append("check_removed_from_scope")
        if check["check_revision"] != payload["check_revision"]:
            reasons.append("check_revision_changed")
        if current is None or current["owner_generation"] != assignment["owner_generation"]:
            reasons.append(role + "_assignment_changed")
        if reasons and not allow_stale:
            raise LedgerError("Operation requires the current revision and assignment", 409)
        return check, version, assignment, reasons

    def _event(self, db, actor, operation, data, project=None, check_id=None):
        timestamp = _now()
        cursor = db.execute("INSERT INTO events(project_id,check_id,principal_id,operation,data_json,created_at) VALUES(?,?,?,?,?,?)",
                            (project, check_id, actor["principal_id"], operation, _json(data), timestamp))
        if project:
            db.execute("UPDATE projects SET updated_at=? WHERE project_id=?", (timestamp, project))
        return cursor.lastrowid

    def bootstrap(self, admin_token):
        token = _token(admin_token)
        with self._transaction(write=True) as db:
            if db.execute("SELECT COUNT(*) FROM principals").fetchone()[0]:
                raise LedgerError("Ledger has already been bootstrapped", 409)
            actor = {"principal_id": "admin", "role": "admin", "projects": [], "session_id": str(uuid.uuid4())}
            timestamp = _now()
            db.execute("INSERT INTO principals VALUES(?,?,?,?,?,?)",
                       ("admin", "admin", "[]", hashlib.sha256(token.encode("ascii")).hexdigest(), actor["session_id"], timestamp))
            sequence = self._event(db, actor, "bootstrap", {"principal_id": "admin", "role": "admin"})
            return dict(actor, created_at=timestamp, event_sequence=sequence)

    def _hydrate_cached_response(self, db, operation, response):
        # キャッシュ保存時に省略した content_base64 を不変の evidence 正本から復元する。
        if operation == "inspect":
            project = response["project_id"]
            for item in response.get("evidence", []):
                if "content_base64" not in item:
                    item["content_base64"] = self._evidence(db, project, item["evidence_id"], content=True)["content_base64"]
        elif operation == "run_claim":
            project = response["project_id"]
            for item in response.get("inputs", []):
                if "content_base64" not in item:
                    item["content_base64"] = self._evidence(db, project, item["evidence_id"], content=True)["content_base64"]
        elif operation == "run_inspect":
            result = response.get("result")
            if isinstance(result, dict):
                project = response["request"]["project_id"]
                for stream in ("stdout", "stderr"):
                    meta = result.get(stream)
                    if isinstance(meta, dict) and "content_base64" not in meta:
                        meta["content_base64"] = self._evidence(db, project, meta["evidence_id"], content=True)["content_base64"]
        return response

    def apply(self, token, operation, payload):
        if not isinstance(operation, str):
            raise LedgerError("Unknown operation")
        with self._transaction(write=True) as db:
            actor = self._auth(db, token)
            data = _normalize(operation, payload)
            fingerprint = hashlib.sha256(_json(data).encode("utf-8")).hexdigest()
            cached = db.execute("SELECT * FROM requests WHERE principal_id=? AND request_id=?",
                                (actor["principal_id"], data["request_id"])).fetchone()
            if cached:
                if cached["operation"] != operation or cached["payload_hash"] != fingerprint:
                    raise LedgerError("request_id was already used with a different operation or payload", 409)
                return self._hydrate_cached_response(db, operation, json.loads(cached["response_json"]))
            if operation not in {"principal", "principal_revoke"}:
                self._project_access(actor, data["project_id"])
            response = getattr(self, "_op_" + operation)(db, actor, data)
            if operation in {"inspect", "run_claim", "run_inspect"}:
                stored_response = _strip_content_base64(response)
            else:
                stored_response = dict(response)
            event_check_id = data.get("check_id")
            if event_check_id is None and operation == "question_answer":
                event_check_id = response.get("check_id") or None
            event_sequence = self._event(db, actor, operation, stored_response, data.get("project_id"), event_check_id)
            response["event_sequence"] = event_sequence
            stored_response["event_sequence"] = event_sequence
            db.execute("INSERT INTO requests VALUES(?,?,?,?,?,?)", (actor["principal_id"], data["request_id"], operation,
                       fingerprint, _json(stored_response), _now()))
            return response

    def _op_principal(self, db, actor, data):
        self._require_role(actor, {"admin"})
        if data["principal_id"] == "admin":
            raise LedgerError("The bootstrap principal cannot be registered again", 409)
        digest = hashlib.sha256(data["token"].encode("ascii")).hexdigest()
        if db.execute("SELECT 1 FROM principals WHERE principal_id=? OR token_hash=?", (data["principal_id"], digest)).fetchone():
            raise LedgerError("Principal or token is already registered", 409)
        result = {"principal_id": data["principal_id"], "role": data["role"], "projects": data["projects"],
                  "session_id": str(uuid.uuid4()), "created_at": _now()}
        db.execute("INSERT INTO principals VALUES(?,?,?,?,?,?)", (result["principal_id"], result["role"],
                   _json(result["projects"]), digest, result["session_id"], result["created_at"]))
        return result

    def _op_principal_revoke(self, db, actor, data):
        self._require_role(actor, {"admin"})
        target = data["principal_id"]
        if target == "admin":
            raise LedgerError("The bootstrap admin principal cannot be revoked", 409)
        row = db.execute("SELECT * FROM principals WHERE principal_id=?", (target,)).fetchone()
        if row is None:
            raise LedgerError("Principal not found", 404)
        if self._is_revoked(db, target):
            raise LedgerError("Principal is already revoked", 409)
        timestamp = _now()
        db.execute("INSERT INTO principal_revocations VALUES(?,?,?,?)",
                   (target, data["reason"], actor["principal_id"], timestamp))
        return {"principal_id": target, "role": row["role"], "revoked": True,
                "reason": data["reason"], "revoked_by": actor["principal_id"], "created_at": timestamp}

    def _identity_unchanged(self, old, new):
        if any(old[key] != new[key] for key in ("entity_id", "entity_type", "stage", "criterion_id")):
            raise LedgerError("Existing check_id cannot be reused for a different entity/stage/criterion", 409)

    def _criterion_consistent(self, db, project, check_id, definition):
        for version in self._records(db, project, check_id, "definition"):
            previous = version["definition"]
            if previous["criterion_revision"] == definition["criterion_revision"] and previous["expected_result"] != definition["expected_result"]:
                raise LedgerError("A criterion revision cannot be reused with a different expected_result", 409)

    def _set_definition(self, db, actor, project, scope_revision, definition, reason, active=True):
        check_id = definition["check_id"]
        previous = db.execute("SELECT revision FROM checks WHERE project_id=? AND check_id=?", (project, check_id)).fetchone()
        revision = previous[0] + 1 if previous else 1
        timestamp = _now()
        db.execute("INSERT INTO checks VALUES(?,?,?,?,?,?) ON CONFLICT(project_id,check_id) DO UPDATE SET "
                   "revision=excluded.revision,active=excluded.active,definition_json=excluded.definition_json,updated_at=excluded.updated_at",
                   (project, check_id, revision, int(active), _json(definition), timestamp))
        version = {"project_id": project, "check_id": check_id, "check_revision": revision,
                   "scope_revision": scope_revision, "definition": definition, "active": active,
                   "reason": reason, "principal_id": actor["principal_id"], "created_at": timestamp}
        self._insert(db, "definition", f"{check_id}:revision:{revision}", version)
        return revision

    def _has_current_na(self, db, project, check_id, revision):
        # 現行リビジョンで N/A の申告または判定がある項目は、スコープ改訂時に必ず再評価させる。
        for kind, field in (("report", "claim"), ("verification", "result")):
            for item in self._records(db, project, check_id, kind):
                if item.get("accepted_current") and item.get("check_revision") == revision and item.get(field) == "not_applicable":
                    return True
        return False

    def _op_scope(self, db, actor, data):
        self._require_role(actor, {"admin", "coordinator"})
        project = data["project_id"]
        for item in data["checks"]:
            if item["method"] == "independent_rerun":
                self._command(db, project, **item["execution"])
        definition = {"checks": data["checks"], "reason": data["reason"]}
        saved = db.execute("SELECT * FROM scopes WHERE project_id=? AND scope_revision=?", (project, data["scope_revision"])).fetchone()
        if saved:
            if json.loads(saved["data_json"])["definition"] != definition:
                raise LedgerError("scope_revision already identifies different content", 409)
            if self._project(db, project)["scope_revision"] != data["scope_revision"]:
                raise LedgerError("An old scope_revision cannot be reactivated; create a new revision", 409)
            return {"project_id": project, "scope_revision": data["scope_revision"], "changed": False,
                    "check_revisions": {row["check_id"]: row["revision"] for row in db.execute("SELECT * FROM checks WHERE project_id=? AND active=1", (project,))}}
        old_rows = {row["check_id"]: row for row in db.execute("SELECT * FROM checks WHERE project_id=?", (project,))}
        for item in data["checks"]:
            if item["check_id"] in old_rows:
                self._identity_unchanged(json.loads(old_rows[item["check_id"]]["definition_json"]), item)
                self._criterion_consistent(db, project, item["check_id"], item)
        timestamp = _now()
        db.execute("INSERT INTO projects VALUES(?,?,?) ON CONFLICT(project_id) DO UPDATE SET scope_revision=excluded.scope_revision,updated_at=excluded.updated_at",
                   (project, data["scope_revision"], timestamp))
        scope_record = {"project_id": project, "scope_revision": data["scope_revision"], "definition": definition,
                        "principal_id": actor["principal_id"], "created_at": timestamp}
        db.execute("INSERT INTO scopes VALUES(?,?,?,?)", (project, data["scope_revision"], _json(scope_record), timestamp))
        by_id = {item["check_id"]: item for item in data["checks"]}
        dirty = set()
        for check_id, item in by_id.items():
            old = old_rows.get(check_id)
            if old is None or not old["active"]:
                dirty.add(check_id)
            elif json.loads(old["definition_json"]) != item:
                dirty.add(check_id)
            elif self._has_current_na(db, project, check_id, old["revision"]):
                dirty.add(check_id)
        # 定義変更や N/A 再評価が入った項目の推移的依存先も更新対象に含める。
        while True:
            expanded = dirty | {cid for cid, item in by_id.items() if set(item["dependencies"]) & dirty}
            if expanded == dirty:
                break
            dirty = expanded
        revisions = {}
        updated_checks = []
        unchanged_checks = []
        removed_checks = []
        new_ids = set(by_id)
        for item in data["checks"]:
            check_id = item["check_id"]
            if check_id in dirty:
                revisions[check_id] = self._set_definition(db, actor, project, data["scope_revision"], item, data["reason"])
                updated_checks.append(check_id)
            else:
                revisions[check_id] = old_rows[check_id]["revision"]
                unchanged_checks.append(check_id)
        for check_id, row in old_rows.items():
            if row["active"] and check_id not in new_ids:
                self._set_definition(db, actor, project, data["scope_revision"], json.loads(row["definition_json"]), data["reason"], active=False)
                removed_checks.append(check_id)
        return {"project_id": project, "scope_revision": data["scope_revision"], "changed": True,
                "check_revisions": revisions, "updated_checks": sorted(updated_checks),
                "unchanged_checks": sorted(unchanged_checks), "removed_checks": sorted(removed_checks),
                "active_check_count": len(revisions)}

    def _contributors(self, db, project, check_id, version=None):
        authors = set(self._check(db, project, check_id, active=False)["definition"]["contributors"])
        if version:
            authors.update(version["definition"]["contributors"])
        authors.update(item["principal_id"] for item in self._records(db, project, check_id, "assignment") if item["role"] == "implementer")
        return authors

    def _op_worker_failure(self, db, actor, data):
        self._require_role(actor, {"admin", "coordinator"})
        self._version(db, data["project_id"], data["check_id"], data["check_revision"])
        assignments = self._records(db, data["project_id"], data["check_id"], "assignment")
        fields = ("attempt_id", "owner_generation", "principal_id", "role")
        if not any(all(item[k] == data[k] for k in fields)
                   and item["assigned_revision"] <= data["check_revision"] for item in assignments):
            raise LedgerError("Diagnostic does not match a recorded assignment", 409)
        # apply() persists this response as an immutable event in the check history.
        return {k: v for k, v in data.items() if k != "request_id"}

    def _op_assign(self, db, actor, data):
        self._require_role(actor, {"admin", "coordinator"})
        check = self._check(db, data["project_id"], data["check_id"])
        principal = db.execute("SELECT * FROM principals WHERE principal_id=?", (data["principal_id"],)).fetchone()
        if principal is None:
            raise LedgerError("Assignment principal not found", 404)
        if self._is_revoked(db, data["principal_id"]):
            raise LedgerError("Revoked principal cannot be assigned", 403)
        if principal["role"] != data["role"] or data["project_id"] not in json.loads(principal["projects_json"]):
            raise LedgerError("Assignment principal lacks the required project role", 403)
        if data["role"] == "verifier" and data["principal_id"] in self._contributors(db, data["project_id"], data["check_id"]):
            raise LedgerError("A contributor cannot verify this check", 403)
        history = [item for item in self._records(db, data["project_id"], data["check_id"], "assignment") if item["role"] == data["role"]]
        if any(item["attempt_id"] == data["attempt_id"] for item in history):
            raise LedgerError("Each new assignment must use a new attempt_id", 409)
        generation = max((item["owner_generation"] for item in history), default=0) + 1
        record = {key: data[key] for key in ("project_id", "check_id", "role", "principal_id", "task_id", "operation_id", "attempt_id")}
        record.update(owner_generation=generation, session_id=principal["session_id"], assigned_revision=check["check_revision"],
                      check_revision=check["check_revision"], assigned_by=actor["principal_id"], created_at=_now())
        return self._insert(db, "assignment", f"{data['check_id']}:{data['role']}:{generation}", record)

    @staticmethod
    def _task_fields(assignment):
        return {key: assignment[key] for key in ("principal_id", "session_id", "task_id", "operation_id", "attempt_id", "owner_generation")}

    def _command(self, db, project, command_id, command_revision):
        return self._record(db, project, "command", f"{command_id}:{command_revision}")

    def _op_command_register(self, db, actor, data):
        self._require_role(actor, {"admin"})
        runner = db.execute("SELECT * FROM principals WHERE principal_id=?", (data["runner_principal_id"],)).fetchone()
        if (runner is None or self._is_revoked(db, data["runner_principal_id"]) or
                runner["role"] != "runner" or data["project_id"] not in json.loads(runner["projects_json"])):
            raise LedgerError("Registered command requires a runner authorized for this project", 403)
        record = {key: data[key] for key in ("project_id", "command_id", "command_revision", "runner_principal_id", "manifest")}
        record.update(check_id="", manifest_sha256=manifest_digest(data["manifest"]),
                      runner_session_id=runner["session_id"], registered_by=actor["principal_id"], created_at=_now())
        return self._insert(db, "command", f"{data['command_id']}:{data['command_revision']}", record)

    def _optional_record(self, db, project, kind, record_id):
        row = db.execute("SELECT * FROM records WHERE project_id=? AND kind=? AND record_id=?",
                         (project, kind, record_id)).fetchone()
        return dict(json.loads(row["data_json"]), record_sequence=row["sequence"]) if row else None

    def _run_parts(self, db, project, run_id, check_id=None):
        request = self._record(db, project, "run_request", run_id)
        if check_id is not None and request["check_id"] != check_id:
            raise LedgerError("run_id belongs to a different check", 409)
        return (request, self._optional_record(db, project, "run_claim", run_id),
                self._optional_record(db, project, "run_result", run_id))

    def _superseded_run(self, db, request):
        return db.execute(f"""SELECT 1 FROM records WHERE project_id=? AND check_id=? AND sequence>?
                              AND {RUN_BOUNDARY} LIMIT 1""",
                          (request["project_id"], request["check_id"], request["record_sequence"])).fetchone() is not None

    def _run_reasons(self, db, request):
        check = self._check(db, request["project_id"], request["check_id"], active=False)
        assignments = self._assignments(db, request["project_id"], request["check_id"])
        report = self._current_report(db, check)
        reasons = []
        if not check["active"]:
            reasons.append("check_removed_from_scope")
        if check["check_revision"] != request["check_revision"]:
            reasons.append("check_revision_changed")
        if not self._matches(request, check, assignments["verifier"]):
            reasons.append("verifier_assignment_or_revision_changed")
        implementer = assignments["implementer"]
        if not implementer or any(request["implementer"][key] != implementer[key]
                                  for key in ("principal_id", "session_id", "owner_generation", "attempt_id")):
            reasons.append("implementer_assignment_changed")
        if report is None or report["report_id"] != request["report_id"]:
            reasons.append("report_is_not_latest_current_submission")
        expected = {key: request[key] for key in ("command_id", "command_revision")}
        if check["definition"].get("execution") != expected or check["definition"]["method"] != "independent_rerun":
            reasons.append("registered_check_command_changed")
        candidates = [item for item in self._records(db, request["project_id"], request["check_id"], "run_request")
                      if report and item["report_id"] == report["report_id"] and
                      self._matches(item, check, assignments["verifier"])]
        if candidates and candidates[-1]["run_id"] != request["run_id"]:
            reasons.append("run_is_not_latest_current_request")
        return sorted(set(reasons))

    def _run_view(self, db, request, claim, result, include_logs=True):
        reasons = self._run_reasons(db, request)
        if result:
            result = dict(result)
            for stream in ("stdout", "stderr"):
                metadata = self._evidence(db, request["project_id"], result[stream]["evidence_id"], content=include_logs)
                result[stream] = {key: metadata[key] for key in
                                  ("evidence_id", "sha256", "size", "total_bytes", "truncated")}
                if include_logs:
                    result[stream]["content_base64"] = metadata["content_base64"]
        return {"run_id": request["run_id"], "request": request, "claim": claim, "result": result,
                "current": not reasons, "stale_reasons": reasons}

    def run(self, token, project_id, run_id):
        project_id, run_id = _id(project_id, "project_id"), _id(run_id, "run_id")
        with self._transaction() as db:
            actor = self._auth(db, token)
            self._project_access(actor, project_id)
            return self._run_view(db, *self._run_parts(db, project_id, run_id))

    def dispatch_queue(self, token, project_id, after=0, limit=25):
        """Page through this runner's work. Claim remains the authoritative launch gate."""
        project_id = _id(project_id, "project_id")
        after, limit = _integer(after, "after", 0), _integer(limit, "limit")
        if limit > DISPATCH_PAGE_LIMIT:
            raise LedgerError(f"limit must be at most {DISPATCH_PAGE_LIMIT}")
        with self._transaction() as db:
            actor = self._auth(db, token)
            self._require_role(actor, {"runner"})
            self._project_access(actor, project_id)
            self._project(db, project_id)
            if not self.dispatch_enabled:
                raise LedgerError("Automatic dispatch requires SQLite with json_extract", 503)
            scope = (project_id, actor["principal_id"], actor["session_id"])
            high = db.execute("""SELECT max(sequence) FROM dispatch_pending
                                 WHERE project_id=? AND runner_id=? AND runner_session=?""", scope).fetchone()[0]
            rows = db.execute("""SELECT p.sequence, r.data_json, c.sequence AS claimed
                FROM dispatch_pending AS p
                JOIN records AS r ON r.sequence=p.sequence
                LEFT JOIN records AS c ON c.kind='run_claim' AND c.project_id=p.project_id AND c.record_id=p.run_id
                WHERE p.project_id=? AND p.runner_id=? AND p.runner_session=? AND p.sequence>?
                ORDER BY p.sequence LIMIT ?""",
                (*scope, after, limit + 1)).fetchall()
            items = []
            for row in rows[:limit]:
                after = row["sequence"]
                request = dict(json.loads(row["data_json"]), record_sequence=after)
                # An old claim may still need its existing result uploaded.
                # Unclaimed obsolete work must never be offered for execution.
                if row["claimed"] is None and self._superseded_run(db, request):
                    continue
                item = {key: request[key] for key in ("run_id", "check_id", "command_id", "command_revision")}
                items.append(dict(item, sequence=after, state="claimed" if row["claimed"] is not None else "queued"))
            return {"project_id": project_id, "runner_principal_id": actor["principal_id"], "items": items,
                    "scan_through": high or 0, "next_after": after, "has_more": len(rows) > limit}

    def _invalidate_submitted_dependents(self, db, actor, project, check_id, reason):
        definitions = {row["check_id"]: json.loads(row["definition_json"])
                       for row in db.execute("SELECT * FROM checks WHERE project_id=? AND active=1", (project,))}
        affected = {check_id}
        while True:
            expanded = affected | {key for key, item in definitions.items() if set(item["dependencies"]) & affected}
            if expanded == affected:
                break
            affected = expanded
        scope_revision = self._project(db, project)["scope_revision"]
        revisions = {}
        for dependent_id in sorted(affected - {check_id}):
            current = self._check(db, project, dependent_id)
            submitted = any(item.get("accepted_current") and item["check_revision"] == current["check_revision"]
                            for kind in ("report", "verification") for item in self._records(db, project, dependent_id, kind))
            if submitted:
                revisions[dependent_id] = self._set_definition(db, actor, project, scope_revision,
                                                               definitions[dependent_id], reason)
        return revisions

    def _op_run_request(self, db, actor, data):
        check, version, assignment, _ = self._assignment(db, actor, data, "verifier")
        if actor["principal_id"] in self._contributors(db, data["project_id"], data["check_id"], version):
            raise LedgerError("A contributor cannot request an independent run", 403)
        definition = version["definition"]
        selection = {key: data[key] for key in ("command_id", "command_revision")}
        if definition["method"] != "independent_rerun" or definition.get("execution") != selection:
            raise LedgerError("Run must use the command and revision required by this check", 409)
        report = self._current_report(db, check)
        if report is None or report["report_id"] != data["report_id"]:
            raise LedgerError("Run requires the latest current report", 409)
        command = self._command(db, data["project_id"], **selection)
        bindings = data["input_bindings"]
        if set(bindings) != set(command["manifest"]["input_paths"]):
            raise LedgerError("input_bindings must exactly match the registered paths", 409)
        if not set(bindings.values()) <= set(report["artifact_ids"]):
            raise LedgerError("Run input must come from the target report", 409)
        inputs = []
        for path, evidence_id in sorted(bindings.items()):
            evidence = self._evidence(db, data["project_id"], evidence_id)
            inputs.append(dict(path=path, **{key: evidence[key] for key in ("evidence_id", "sha256", "size")}))
        revisions = self._invalidate_submitted_dependents(
            db, actor, data["project_id"], data["check_id"],
            f"Upstream check {data['check_id']} requested a new independent run {data['run_id']}")
        record = dict(self._task_fields(assignment), project_id=data["project_id"], check_id=data["check_id"],
                      check_revision=data["check_revision"], scope_revision=version["scope_revision"],
                      run_id=data["run_id"], report_id=data["report_id"], command_id=data["command_id"],
                      command_revision=data["command_revision"], manifest_sha256=command["manifest_sha256"],
                      runner_principal_id=command["runner_principal_id"], runner_session_id=command["runner_session_id"],
                      input_bindings=bindings, inputs=inputs, implementer=self._task_fields(report),
                      baseline=definition["baseline"], criterion_id=definition["criterion_id"],
                      criterion_revision=definition["criterion_revision"], state="queued", accepted_current=True,
                      invalidated_dependents=sorted(revisions), check_revisions=revisions, created_at=_now())
        return self._insert(db, "run_request", data["run_id"], record)

    def _op_run_claim(self, db, actor, data):
        self._require_role(actor, {"runner"})
        request, claim, result = self._run_parts(db, data["project_id"], data["run_id"], data["check_id"])
        if actor["principal_id"] != request["runner_principal_id"] or actor["session_id"] != request["runner_session_id"]:
            raise LedgerError("Only the registered runner may claim this run", 403)
        if claim or result:
            raise LedgerError("Run has already been claimed; replay the original request or inspect its state", 409)
        if self._run_reasons(db, request):
            raise LedgerError("Only the latest current run can be claimed", 409)
        record = {key: data[key] for key in ("project_id", "check_id", "run_id", "claim_id")}
        record.update(principal_id=actor["principal_id"], runner_principal_id=actor["principal_id"],
                      session_id=actor["session_id"], check_revision=request["check_revision"],
                      manifest_sha256=request["manifest_sha256"], state="running", accepted_current=True, created_at=_now())
        record = self._insert(db, "run_claim", data["run_id"], record)
        command = self._command(db, data["project_id"], request["command_id"], request["command_revision"])
        inputs = []
        for item in request["inputs"]:
            evidence = self._evidence(db, data["project_id"], item["evidence_id"], content=True)
            inputs.append(dict(item, content_base64=evidence["content_base64"]))
        return dict(record, manifest=command["manifest"], inputs=inputs)

    def _op_run_finish(self, db, actor, data):
        self._require_role(actor, {"runner"})
        request, claim, existing = self._run_parts(db, data["project_id"], data["run_id"], data["check_id"])
        if (claim is None or claim["claim_id"] != data["claim_id"] or
                claim["principal_id"] != actor["principal_id"] or claim["session_id"] != actor["session_id"]):
            raise LedgerError("Finishing a run requires its original runner and claim", 403)
        if existing:
            raise LedgerError("Run already has an immutable result; replay the original request", 409)
        command = self._command(db, data["project_id"], request["command_id"], request["command_revision"])
        logs = {}
        timestamp = _now()
        for stream in ("stdout", "stderr"):
            raw = base64.b64decode(data[stream + "_base64"], validate=True)
            total, truncated = data[stream + "_bytes"], data[stream + "_truncated"]
            limit = command["manifest"]["max_output_bytes"]
            if len(raw) > limit or total < len(raw) or (not truncated and total != len(raw)) or (truncated and total <= len(raw)):
                raise LedgerError("Run log sizes and truncation must agree with the registered limit", 409)
            evidence_id = f"{data['run_id']}:{stream}"
            metadata = {"project_id": data["project_id"], "check_id": data["check_id"],
                        "check_revision": request["check_revision"], "evidence_id": evidence_id,
                        "kind": "run_log", "stream": stream, "run_id": data["run_id"], "claim_id": data["claim_id"],
                        "principal_id": actor["principal_id"], "session_id": actor["session_id"],
                        "size": len(raw), "size_bytes": len(raw), "total_bytes": total, "truncated": truncated,
                        "sha256": hashlib.sha256(raw).hexdigest(), "created_at": timestamp}
            db.execute("INSERT INTO evidence(project_id,check_id,evidence_id,metadata_json,content,created_at) VALUES(?,?,?,?,?,?)",
                       (data["project_id"], data["check_id"], evidence_id, _json(metadata), sqlite3.Binary(raw), timestamp))
            logs[stream] = {key: metadata[key] for key in ("evidence_id", "sha256", "size", "total_bytes", "truncated")}
        reasons = self._run_reasons(db, request)
        record = {key: data[key] for key in ("project_id", "check_id", "run_id", "claim_id", "outcome", "exit_code",
                  "started_at", "finished_at", "duration_ms", "environment", "inputs_unchanged", "error")}
        record.update(check_revision=request["check_revision"], report_id=request["report_id"],
                      command_id=request["command_id"], command_revision=request["command_revision"],
                      manifest_sha256=request["manifest_sha256"], principal_id=actor["principal_id"],
                      runner_principal_id=actor["principal_id"], session_id=actor["session_id"],
                      accepted_current=not reasons, reasons=reasons, created_at=timestamp, **logs)
        return self._insert(db, "run_result", data["run_id"], record)

    def _op_run_inspect(self, db, actor, data):
        check, version, assignment, _ = self._assignment(db, actor, data, "verifier")
        if actor["principal_id"] in self._contributors(db, data["project_id"], data["check_id"], version):
            raise LedgerError("A contributor cannot independently inspect a run", 403)
        request, claim, result = self._run_parts(db, data["project_id"], data["run_id"], data["check_id"])
        if (request["report_id"] != data["report_id"] or self._run_reasons(db, request) or
                any(request[key] != assignment[key] for key in ("principal_id", "session_id", "owner_generation", "attempt_id"))):
            raise LedgerError("Run inspection requires this verifier's latest current run", 409)
        if result is None:
            raise LedgerError("Run does not have a finished result yet", 409)
        record = dict(self._task_fields(assignment), project_id=data["project_id"], check_id=data["check_id"],
                      check_revision=data["check_revision"], report_id=data["report_id"], run_id=data["run_id"],
                      receipt_id=str(uuid.uuid4()), result_sequence=result["record_sequence"],
                      log_hashes={stream: result[stream]["sha256"] for stream in ("stdout", "stderr")}, created_at=_now())
        record = self._insert(db, "run_inspection", record["receipt_id"], record)
        return dict(self._run_view(db, request, claim, result), receipt_id=record["receipt_id"],
                    record_sequence=record["record_sequence"], accepted_current=True)

    def _op_start(self, db, actor, data):
        _, version, assignment, _ = self._assignment(db, actor, data, "implementer")
        record = dict(self._task_fields(assignment), project_id=data["project_id"], check_id=data["check_id"],
                      check_revision=data["check_revision"], scope_revision=version["scope_revision"],
                      status="in_progress", created_at=_now())
        return self._insert(db, "start", str(uuid.uuid4()), record)

    def _op_evidence(self, db, actor, data):
        role = "implementer" if data["kind"] == "artifact" else "verifier"
        _, version, assignment, _ = self._assignment(db, actor, data, role)
        if role == "verifier" and actor["principal_id"] in self._contributors(db, data["project_id"], data["check_id"], version):
            raise LedgerError("A contributor cannot provide independent review evidence", 403)
        content = base64.b64decode(data["content_base64"], validate=True)
        record = dict(self._task_fields(assignment), project_id=data["project_id"], check_id=data["check_id"],
                      check_revision=data["check_revision"], scope_revision=version["scope_revision"],
                      evidence_id=data["evidence_id"], role=role, kind=data["kind"], name=data["name"],
                      size=len(content), size_bytes=len(content), sha256=hashlib.sha256(content).hexdigest(), created_at=_now())
        db.execute("INSERT INTO evidence(project_id,check_id,evidence_id,metadata_json,content,created_at) VALUES(?,?,?,?,?,?)",
                   (data["project_id"], data["check_id"], data["evidence_id"], _json(record), sqlite3.Binary(content), record["created_at"]))
        return record

    def _evidence(self, db, project, evidence_id, content=False):
        columns = "metadata_json,content" if content else "metadata_json"
        row = db.execute(f"SELECT {columns} FROM evidence WHERE project_id=? AND evidence_id=?", (project, evidence_id)).fetchone()
        if row is None:
            raise LedgerError("Evidence not found", 404)
        result = json.loads(row["metadata_json"])
        if content:
            raw = bytes(row["content"])
            if hashlib.sha256(raw).hexdigest() != result["sha256"] or len(raw) != result["size"]:
                raise LedgerError("Stored evidence failed its integrity check", 500)
            result["content_base64"] = base64.b64encode(raw).decode("ascii")
        return result

    def _validate_evidence(self, db, actor, data, ids, kind):
        result = []
        for evidence_id in ids:
            item = self._evidence(db, data["project_id"], evidence_id)
            if item["principal_id"] != actor["principal_id"] or item["session_id"] != actor["session_id"] or item["kind"] != kind:
                raise LedgerError("Evidence is not owned by the required authenticated contributor", 403)
            if any(item[key] != data[key] for key in ("check_id", "check_revision", "owner_generation", "attempt_id")):
                raise LedgerError("Evidence does not match this check revision and assignment attempt", 409)
            result.append(item)
        return result

    def _op_submit(self, db, actor, data):
        _, version, assignment, reasons = self._assignment(db, actor, data, "implementer", allow_stale=True)
        evidence = self._validate_evidence(db, actor, data, data["artifact_ids"], "artifact")
        previous_reports = [item for item in self._records(db, data["project_id"], data["check_id"], "report")
                            if item["accepted_current"] and item["check_revision"] == data["check_revision"]]
        dependent_revisions = {}
        if not reasons:
            # A new current report is a new review boundary even when the bytes
            # happen to be identical. Previously reviewed dependents must not
            # silently revive after the replacement receives a new pass.
            # Initial submissions preserve entirely unsubmitted downstream
            # work, but also retire downstream reports already reviewed against
            # an as-yet-unsubmitted upstream artifact.
            project = self._project(db, data["project_id"])
            definitions = {row["check_id"]: json.loads(row["definition_json"])
                           for row in db.execute("SELECT * FROM checks WHERE project_id=? AND active=1", (data["project_id"],))}
            affected = {data["check_id"]}
            while True:
                expanded = affected | {key for key, item in definitions.items() if set(item["dependencies"]) & affected}
                if expanded == affected:
                    break
                affected = expanded
            for dependent_id in sorted(affected - {data["check_id"]}):
                if not previous_reports:
                    current_dependent = self._check(db, data["project_id"], dependent_id)
                    dependent_records = self._records(db, data["project_id"], dependent_id)
                    has_submission = any(
                        item.get("accepted_current") and
                        item.get("check_revision") == current_dependent["check_revision"] and
                        ("report_id" in item or "verification_id" in item)
                        for item in dependent_records
                    )
                    if not has_submission:
                        continue
                reason = (f"Upstream check {data['check_id']} replaced its current report "
                          f"with {data['report_id']}; independent review is required again")
                dependent_revisions[dependent_id] = self._set_definition(
                    db, actor, data["project_id"], project["scope_revision"],
                    definitions[dependent_id], reason)
        record = dict(self._task_fields(assignment), project_id=data["project_id"], check_id=data["check_id"],
                      check_revision=data["check_revision"], scope_revision=version["scope_revision"],
                      report_id=data["report_id"], status="submitted", claim=data["claim"], summary=data["summary"],
                      artifact_ids=data["artifact_ids"], artifacts=evidence, baseline=version["definition"]["baseline"],
                      criterion_id=version["definition"]["criterion_id"], criterion_revision=version["definition"]["criterion_revision"],
                      not_applicable_reason=data.get("not_applicable_reason"), accepted_current=not reasons,
                      reasons=reasons, invalidated_dependents=sorted(dependent_revisions),
                      check_revisions=dependent_revisions, created_at=_now())
        return self._insert(db, "report", data["report_id"], record)

    @staticmethod
    def _matches(record, check, assignment):
        return bool(assignment and record.get("accepted_current", True) and check["active"] and
                    record["check_revision"] == check["check_revision"] and
                    all(record[key] == assignment[key] for key in ("principal_id", "session_id", "owner_generation", "attempt_id")))

    def _current_report(self, db, check):
        assignment = self._assignments(db, check["project_id"], check["check_id"])["implementer"]
        reports = self._records(db, check["project_id"], check["check_id"], "report")
        return next((item for item in reversed(reports) if self._matches(item, check, assignment)), None)

    def _op_inspect(self, db, actor, data):
        check, version, assignment, _ = self._assignment(db, actor, data, "verifier")
        if actor["principal_id"] in self._contributors(db, data["project_id"], data["check_id"], version):
            raise LedgerError("A contributor cannot independently inspect this check", 403)
        report = self._record(db, data["project_id"], "report", data["report_id"])
        current = self._current_report(db, check)
        if report["check_id"] != data["check_id"] or current is None or current["report_id"] != report["report_id"]:
            raise LedgerError("inspect requires the latest current report for this check", 409)
        evidence = [self._evidence(db, data["project_id"], evidence_id, content=True) for evidence_id in report["artifact_ids"]]
        record = dict(self._task_fields(assignment), project_id=data["project_id"], check_id=data["check_id"],
                      check_revision=data["check_revision"], report_id=report["report_id"], receipt_id=str(uuid.uuid4()),
                      evidence_ids=report["artifact_ids"], evidence_hashes={item["evidence_id"]: item["sha256"] for item in evidence},
                      created_at=_now())
        record = self._insert(db, "inspection", record["receipt_id"], record)
        return dict(record, evidence=evidence, accepted_current=True)

    def _op_verify(self, db, actor, data):
        check, version, assignment, reasons = self._assignment(db, actor, data, "verifier", allow_stale=True)
        if data["method"] != version["definition"]["method"]:
            raise LedgerError("Verification method must match this check definition", 409)
        if data["method"] == "artifact_inspection" and "run_id" in data:
            raise LedgerError("artifact_inspection does not accept a run_id")
        report = self._record(db, data["project_id"], "report", data["report_id"])
        if report["check_id"] != data["check_id"] or report["check_revision"] != data["check_revision"]:
            raise LedgerError("Verification and report target different check revisions", 409)
        if actor["principal_id"] == report["principal_id"] or actor["principal_id"] in self._contributors(db, data["project_id"], data["check_id"], version):
            raise LedgerError("A contributor cannot verify their own work", 403)
        if data["result"] in {"pass", "not_applicable"} and report["claim"] != data["result"]:
            raise LedgerError("Verification pass/N/A must match the submitted claim", 409)
        reviews = self._validate_evidence(db, actor, data, data["review_evidence_ids"], "review_note")
        receipt = None
        inspections = self._records(db, data["project_id"], data["check_id"], "inspection")
        for item in reversed(inspections):
            if item["report_id"] == report["report_id"] and item["check_revision"] == data["check_revision"] and all(
                    item[key] == assignment[key] for key in ("principal_id", "session_id", "owner_generation", "attempt_id")):
                receipt = item
                break
        if data["result"] in {"pass", "not_applicable"} and receipt is None:
            raise LedgerError("Passing verification requires an inspect receipt from this verification attempt", 409)
        run_receipt = None
        if data["method"] == "independent_rerun":
            positive = data["result"] in {"pass", "not_applicable"}
            if positive and not data.get("run_id"):
                raise LedgerError("Independent rerun verification requires its run_id", 409)
            if data.get("run_id"):
                request, claim, result = self._run_parts(db, data["project_id"], data["run_id"], data["check_id"])
                expected = version["definition"]["execution"]
                if (request["report_id"] != data["report_id"] or request["check_revision"] != data["check_revision"] or
                        any(request[key] != assignment[key] for key in ("principal_id", "session_id", "owner_generation", "attempt_id")) or
                        any(request[key] != expected[key] for key in ("command_id", "command_revision"))):
                    raise LedgerError("Run does not match this report, verifier attempt and registered command", 409)
                for item in reversed(self._records(db, data["project_id"], data["check_id"], "run_inspection")):
                    if (item["run_id"] == data["run_id"] and result and item["result_sequence"] == result["record_sequence"] and
                            all(item[key] == assignment[key] for key in ("principal_id", "session_id", "owner_generation", "attempt_id"))):
                        run_receipt = item
                        break
                if positive and (result is None or result["outcome"] != "passed" or run_receipt is None):
                    raise LedgerError("Positive independent verification requires a passed run and your log inspection receipt", 409)
                reasons.extend(self._run_reasons(db, request))
        current_report = self._current_report(db, check)
        if current_report is None or current_report["report_id"] != report["report_id"]:
            reasons.append("report_is_not_latest_current_submission")
        record = dict(self._task_fields(assignment), project_id=data["project_id"], check_id=data["check_id"],
                      check_revision=data["check_revision"], scope_revision=version["scope_revision"],
                      verification_id=data["verification_id"], report_id=report["report_id"], based_on_report_id=report["report_id"],
                      result=data["result"], method=data["method"], findings=data["findings"], observed_result=data["observed_result"],
                      review_evidence_ids=data["review_evidence_ids"], review_evidence=reviews,
                      inspection_receipt_id=receipt["receipt_id"] if receipt else None,
                      run_id=data.get("run_id"), run_inspection_receipt_id=run_receipt["receipt_id"] if run_receipt else None,
                      baseline=version["definition"]["baseline"], criterion_id=version["definition"]["criterion_id"],
                      criterion_revision=version["definition"]["criterion_revision"],
                      not_applicable_reason=data.get("not_applicable_reason"), accepted_current=not reasons,
                      reasons=sorted(set(reasons)), created_at=_now())
        return self._insert(db, "verification", data["verification_id"], record)

    def _op_revise(self, db, actor, data):
        self._require_role(actor, {"admin", "coordinator"})
        project = self._project(db, data["project_id"])
        check = self._check(db, data["project_id"], data["check_id"])
        new_definition = dict(check["definition"], baseline=data["baseline"], criterion_revision=data["criterion_revision"], expected_result=data["expected_result"])
        self._criterion_consistent(db, data["project_id"], data["check_id"], new_definition)
        if new_definition == check["definition"]:
            raise LedgerError("revise requires a target or criterion change", 409)
        definitions = {row["check_id"]: json.loads(row["definition_json"]) for row in db.execute("SELECT * FROM checks WHERE project_id=? AND active=1", (data["project_id"],))}
        affected = {data["check_id"]}
        while True:
            expanded = affected | {key for key, item in definitions.items() if set(item["dependencies"]) & affected}
            if expanded == affected:
                break
            affected = expanded
        definitions[data["check_id"]] = new_definition
        revisions = {}
        for check_id in sorted(affected):
            reason = data["reason"] if check_id == data["check_id"] else f"Dependency {data['check_id']} changed: {data['reason']}"
            revisions[check_id] = self._set_definition(db, actor, data["project_id"], project["scope_revision"], definitions[check_id], reason)
        return {"project_id": data["project_id"], "check_id": data["check_id"],
                "check_revision": revisions[data["check_id"]], "affected_checks": sorted(affected), "check_revisions": revisions,
                "reason": data["reason"]}

    def _op_block(self, db, actor, data):
        check = self._check(db, data["project_id"], data["check_id"])
        assignment = None
        if actor["role"] not in {"admin", "coordinator"}:
            self._require_role(actor, {"implementer", "verifier"})
            if not {"check_revision", "owner_generation", "attempt_id"} <= set(data):
                raise LedgerError("Worker blocker updates require check_revision, owner_generation and attempt_id")
            _, _, assignment, _ = self._assignment(db, actor, data, actor["role"])
        elif "check_revision" in data and data["check_revision"] != check["check_revision"]:
            raise LedgerError("Blocker update targets an old check revision", 409)
        responsible = db.execute("SELECT * FROM principals WHERE principal_id=?", (data["responsible_principal_id"],)).fetchone()
        if (responsible is None or self._is_revoked(db, data["responsible_principal_id"]) or
                (responsible["role"] != "admin" and data["project_id"] not in json.loads(responsible["projects_json"]))):
            raise LedgerError("Responsible principal is not available in this project", 403)
        history = [item for item in self._records(db, data["project_id"], data["check_id"], "blocker") if item["blocker_id"] == data["blocker_id"]]
        if data["resolved"] and not history:
            raise LedgerError("Cannot resolve an unknown blocker", 409)
        record = {key: data[key] for key in ("project_id", "check_id", "blocker_id", "reason", "responsible_principal_id", "next_action", "resolved")}
        if assignment:
            record.update(self._task_fields(assignment))
        record.update(principal_id=actor["principal_id"], session_id=actor["session_id"],
                      check_revision=check["check_revision"], created_at=_now())
        return self._insert(db, "blocker", str(uuid.uuid4()), record)

    def _op_question_open(self, db, actor, data):
        # ユーザーへの問いは閲覧専用・runner 以外のプロジェクト参加者が起票できる。
        self._require_role(actor, {"admin", "coordinator", "implementer", "verifier"})
        project = self._project(db, data["project_id"])
        check_id = data.get("check_id", "")
        entity_id = None
        if check_id:
            check = self._check(db, data["project_id"], check_id, active=True)
            entity_id = check["definition"]["entity_id"]
        if self._optional_record(db, data["project_id"], "question_open", data["question_id"]) is not None:
            raise LedgerError("Question with this question_id already exists", 409)
        open_count = self._questions_projection(db, data["project_id"])["summary"]["open"]
        if open_count >= MAX_OPEN_QUESTIONS:
            raise LedgerError(f"Project already has {MAX_OPEN_QUESTIONS} open questions; resolve existing ones first", 409)
        record = {
            "project_id": data["project_id"], "question_id": data["question_id"],
            "check_id": check_id, "entity_id": entity_id,
            "scope_revision": project["scope_revision"],
            "mode": data["mode"], "title": data["title"], "question": data["question"],
            "context": data.get("context"), "options": data["options"],
            "recommended_option": data.get("recommended_option"),
            "default_behavior": data["default_behavior"], "impact": data["impact"],
            "status": "open", "asked_by": actor["principal_id"],
            "principal_id": actor["principal_id"], "session_id": actor["session_id"],
            "created_at": _now(),
        }
        return self._insert(db, "question_open", data["question_id"], record)

    def _op_question_answer(self, db, actor, data):
        # ユーザー回答の反映は管理者または進行役のみに限定し、ワーカーの自己完結を防ぐ。
        self._require_role(actor, {"admin", "coordinator"})
        self._project(db, data["project_id"])
        opened = self._record(db, data["project_id"], "question_open", data["question_id"])
        if self._optional_record(db, data["project_id"], "question_resolution", data["question_id"]) is not None:
            raise LedgerError("Question has already been resolved", 409)
        selected = data.get("selected_option")
        if selected is not None:
            valid_ids = {item["id"] for item in opened["options"]}
            if selected not in valid_ids:
                raise LedgerError("selected_option does not match any option of this question")
        record = {
            "project_id": data["project_id"], "question_id": data["question_id"],
            "check_id": opened["check_id"], "entity_id": opened.get("entity_id"),
            "status": data["status"], "selected_option": selected,
            "answer": data["answer"], "decided_by": data.get("decided_by") or actor["principal_id"],
            "reference": data.get("reference"),
            "principal_id": actor["principal_id"], "session_id": actor["session_id"],
            "created_at": _now(),
        }
        return self._insert(db, "question_resolution", data["question_id"], record)

    def _questions_projection(self, db, project_id):
        opened = self._records(db, project_id, kind="question_open")
        resolutions = {
            item["question_id"]: item
            for item in self._records(db, project_id, kind="question_resolution")
        }
        open_items = []
        resolved_items = []
        by_check = {}
        blocking_open = 0
        provisional_open = 0
        answered = 0
        superseded = 0
        for item in opened:
            resolution = resolutions.get(item["question_id"])
            entry = dict(item)
            entry["resolution"] = resolution
            if resolution is None:
                entry["status"] = "open"
                open_items.append(entry)
                if entry["mode"] == "blocking":
                    blocking_open += 1
                else:
                    provisional_open += 1
                if entry["check_id"]:
                    by_check.setdefault(entry["check_id"], []).append(entry)
            else:
                entry["status"] = resolution["status"]
                resolved_items.append(entry)
                if resolution["status"] == "answered":
                    answered += 1
                else:
                    superseded += 1
        # blocking の質問を優先し、同一区分内は起票順に並べる。
        open_items.sort(key=lambda item: (0 if item["mode"] == "blocking" else 1, item["record_sequence"]))
        resolved_items.sort(key=lambda item: item["resolution"]["record_sequence"], reverse=True)
        summary = {
            "total": len(opened), "open": len(open_items),
            "blocking_open": blocking_open, "provisional_open": provisional_open,
            "answered": answered, "superseded": superseded,
        }
        return {"summary": summary, "open_questions": open_items,
                "resolved_questions": resolved_items, "open_by_check": by_check}

    def questions(self, token, project_id):
        project_id = _id(project_id, "project_id")
        with self._transaction() as db:
            actor = self._auth(db, token)
            self._project_access(actor, project_id)
            project = self._project(db, project_id)
            projection = self._questions_projection(db, project_id)
            sequence = db.execute("SELECT COALESCE(MAX(sequence),0) FROM events WHERE project_id=?", (project_id,)).fetchone()[0]
            return {
                "project_id": project_id, "scope_revision": project["scope_revision"],
                "snapshot_id": f"{project_id}:{sequence}", "as_of": _now(),
                "source_last_updated_at": project["updated_at"], "source_sequence": sequence,
                "sync_state": "current", "summary": projection["summary"],
                "open_questions": projection["open_questions"],
                "resolved_questions": projection["resolved_questions"],
            }

    def _project_records(self, db, project):
        grouped = {}
        for row in db.execute("SELECT * FROM records WHERE project_id=? ORDER BY sequence", (project,)):
            grouped.setdefault(row["check_id"], {}).setdefault(row["kind"], []).append(
                dict(json.loads(row["data_json"]), record_sequence=row["sequence"]))
        return grouped

    def _row_projection(self, check, records):
        assignments = {"implementer": None, "verifier": None}
        for assignment in records.get("assignment", []):
            assignments[assignment["role"]] = assignment
        reports = records.get("report", [])
        verifications = records.get("verification", [])
        current_report = next((item for item in reversed(reports) if self._matches(item, check, assignments["implementer"])), None)
        runs = records.get("run_request", [])
        current_run = next((item for item in reversed(runs) if current_report and
                            item["report_id"] == current_report["report_id"] and
                            self._matches(item, check, assignments["verifier"])), None)
        def verification_current(item):
            if not current_report or item["report_id"] != current_report["report_id"] or not self._matches(item, check, assignments["verifier"]):
                return False
            if item["method"] == "independent_rerun" and item.get("run_id"):
                return bool(current_run and current_run["run_id"] == item["run_id"])
            return True
        current_verification = next((item for item in reversed(verifications) if current_report and
                                     verification_current(item)), None)
        historical_report = next((item for item in reversed(reports) if item["accepted_current"]), reports[-1] if reports else None)
        historical_verification = next((item for item in reversed(verifications) if item["accepted_current"]), verifications[-1] if verifications else None)
        selected_report = current_report or historical_report
        selected_verification = current_verification or historical_verification
        starts = [item for item in records.get("start", []) if self._matches(item, check, assignments["implementer"])]
        latest_start = starts[-1] if starts else None
        self_status = "submitted" if current_report else "not_started"
        if latest_start and (not current_report or latest_start["record_sequence"] > current_report["record_sequence"]):
            self_status = "in_progress"
        elif selected_report and not current_report:
            self_status = "submitted"
        self_report = dict(selected_report or {}, status=self_status, current=current_report is not None)
        self_report.setdefault("report_id", None)
        self_report.setdefault("claim", None)
        secondary = dict(selected_verification or {}, current=current_verification is not None)
        secondary.setdefault("verification_id", None)
        secondary.setdefault("result", "pending")
        blocker_map = {}
        for blocker in records.get("blocker", []):
            blocker_map[blocker["blocker_id"]] = blocker
        blockers = [item for item in blocker_map.values() if not item["resolved"]]
        stale_reasons = []
        if selected_report and selected_report["check_revision"] != check["check_revision"]:
            stale_reasons.append("check_revision_changed")
        if selected_report and not current_report and selected_report["check_revision"] == check["check_revision"]:
            stale_reasons.append("implementer_assignment_changed_or_report_not_current")
        if current_report and selected_verification and not current_verification:
            if selected_verification["report_id"] != current_report["report_id"]:
                stale_reasons.append("verification_targets_an_older_report")
            else:
                stale_reasons.append("verifier_assignment_changed_or_verification_not_current")
        selected_run = current_run or (runs[-1] if runs else None)
        execution = None
        if selected_run:
            claim = next((item for item in reversed(records.get("run_claim", [])) if item["run_id"] == selected_run["run_id"]), None)
            result = next((item for item in reversed(records.get("run_result", [])) if item["run_id"] == selected_run["run_id"]), None)
            run_reasons = []
            if selected_run["check_revision"] != check["check_revision"]:
                run_reasons.append("check_revision_changed")
            if not current_report or selected_run["report_id"] != current_report["report_id"]:
                run_reasons.append("report_is_not_latest_current_submission")
            if not self._matches(selected_run, check, assignments["verifier"]):
                run_reasons.append("verifier_assignment_or_revision_changed")
            if current_run and selected_run["run_id"] != current_run["run_id"]:
                run_reasons.append("run_is_not_latest_current_request")
            execution = {key: selected_run[key] for key in ("run_id", "command_id", "command_revision", "manifest_sha256", "runner_principal_id")}
            execution.update(state=result["outcome"] if result else ("running" if claim else "queued"),
                             current=current_run is not None, stale_reasons=sorted(set(run_reasons)),
                             exit_code=result["exit_code"] if result else None,
                             result_accepted_current=result["accepted_current"] if result else None,
                             run_ref=f"/v1/runs?project_id={check['project_id']}&run_id={selected_run['run_id']}")
            if result:
                execution.update({key: result[key] for key in ("stdout", "stderr", "started_at", "finished_at", "duration_ms", "environment", "error")})
        elif check["definition"].get("execution"):
            execution = dict(check["definition"]["execution"], run_id=None, state="not_requested", current=False,
                             stale_reasons=[], exit_code=None, run_ref=None)
        if current_verification:
            status = {"pass": "verified", "fail": "changes_requested", "unverifiable": "blocked",
                      "not_applicable": "not_applicable"}[current_verification["result"]]
        elif current_report:
            status = "blocked" if blockers else "review_pending"
        elif selected_verification and selected_verification["check_revision"] == check["check_revision"] and selected_verification["result"] == "fail" and selected_verification["accepted_current"]:
            status = "changes_requested"
        elif stale_reasons and (selected_report or selected_verification):
            status = "stale"
        elif blockers:
            status = "blocked"
        else:
            status = "in_progress" if latest_start else "not_started"
        tags = []
        if current_report and current_report["claim"] == "not_applicable" and not current_verification:
            tags.append("not_applicable_requested")
        if current_report and not current_verification:
            tags.append("review_pending")
        if blockers:
            tags.append("unresolved_blocker")
            if status == "verified":
                status = "blocked"
        if historical_verification and historical_verification["result"] == "fail" and not current_verification:
            tags.append("previous_verification_failed")
        if current_run and execution and not current_verification and execution["state"] not in {"queued", "running", "passed"}:
            tags.append("execution_" + execution["state"])
            status = "blocked"
        if blockers:
            next_action = blockers[0]["next_action"]
        elif status == "changes_requested":
            next_action = "実装担当が指摘を修正し、新しい申告を提出する。"
        elif status == "stale":
            next_action = "現行版の成果物を提出し、独立した二次確認を行う。"
        elif status == "review_pending":
            next_action = ("確認担当が登録検査を依頼し、成果物と実行ログを取得して二次判定を提出する。"
                           if check["definition"]["method"] == "independent_rerun" else
                           "確認担当が提出物を取得し、二次判定を提出する。")
        elif status == "blocked":
            if any(tag.startswith("execution_") for tag in tags):
                next_action = "登録検査の結果とログを確認し、差し戻しまたは原因調査を行う。"
            else:
                next_action = "確認不能の理由を解消し、必要な二次確認を行う。"
        elif status in {"verified", "not_applicable"}:
            next_action = None
        else:
            next_action = "担当を確認し、作業と一次確認を進める。"
        rejected_reports = {v["report_id"] for v in verifications
                            if v["result"] == "fail" and v.get("accepted_current")
                            and v["check_revision"] == check["check_revision"]}
        return dict(check["definition"], rejected_reports_this_revision=len(rejected_reports), project_id=check["project_id"], check_revision=check["check_revision"],
                    assignments=assignments, self_report=self_report, secondary_check=secondary,
                    display_status=status, blockers=blockers, stale_reasons=sorted(set(stale_reasons)), tags=tags,
                    next_action=next_action, dependency_blockers=[], execution=execution,
                    registered_execution=check["definition"].get("execution"),
                    history_counts={"definitions": len(records.get("definition", [])), "assignments": len(records.get("assignment", [])),
                                    "reports": len(reports), "verifications": len(verifications),
                                    "inspections": len(records.get("inspection", [])), "blocker_events": len(records.get("blocker", [])),
                                    "runs": len(runs), "run_results": len(records.get("run_result", [])),
                                    "run_inspections": len(records.get("run_inspection", []))})

    @staticmethod
    def _summary(rows, required=True):
        selected = [row for row in rows if row["required"] is required]
        required_total = len(selected)
        not_applicable = sum(row["display_status"] == "not_applicable" for row in selected)
        verified = sum(row["display_status"] == "verified" for row in selected)
        denominator = required_total - not_applicable
        counts = Counter(row["display_status"] for row in selected)
        complete = bool(denominator > 0 and verified == denominator and
                        not any(row["blockers"] or row["dependency_blockers"] or row.get("open_questions")
                                for row in selected))
        return {"required_total": required_total, "verified": verified, "not_applicable": not_applicable,
                "denominator": denominator, "percent": round(100.0 * verified / denominator, 2) if denominator else None,
                "complete": complete, "status_counts": {status: counts.get(status, 0) for status in DISPLAY_STATUSES},
                "self_submitted": sum(row["self_report"].get("current", False) for row in selected),
                "not_applicable_requested": sum("not_applicable_requested" in row["tags"] for row in selected)}

    @staticmethod
    def _short_text(value, maximum):
        raw = value.encode("utf-8")
        if len(raw) <= maximum:
            return value, False
        return raw[:maximum - 3].decode("utf-8", errors="ignore") + "…", True

    def _compact_progress_row(self, source):
        """Keep identifiers intact; bound only displayed detail after counting.

        Scope definitions together are bounded by the 2 MiB write limit. Runtime
        detail is capped at 20 KiB per row (500 rows), before the small entity
        summaries. This keeps valid live progress well below the HTTP 24 MiB
        budget without dropping check IDs or changing any derived status.
        """
        definition_keys = {"check_id", "entity_id", "entity_label", "entity_type", "stage",
                           "requirement_id", "criterion_id", "criterion_revision", "expected_result",
                           "required", "baseline", "dependencies", "contributors", "method"}
        text_keys = {"summary", "findings", "observed_result", "reason", "next_action",
                     "expected_result", "not_applicable_reason", "title", "default_behavior"}
        original = json.loads(_json(source))
        history_ref = f"/v1/history?project_id={source['project_id']}&check_id={source['check_id']}"

        def build(text_limit, blocker_limit):
            row = json.loads(_json(original))
            truncated = []
            for container, field in (("self_report", "artifacts"), ("secondary_check", "review_evidence")):
                if field in row[container]:
                    row[container][field] = [
                        {key: item[key] for key in ("evidence_id", "sha256", "size")}
                        for item in row[container][field]
                    ]
                    if row[container][field]:
                        truncated.append(f"{container}.{field}.metadata")
            # These routing arrays can repeat every check ID in the scope.
            # Definitions retain the complete dependency IDs; detail/history
            # retains every invalidation, while the live view shows a sample.
            row["dependency_blockers_total"] = len(row["dependency_blockers"])
            if len(row["dependency_blockers"]) > 20:
                row["dependency_blockers"] = row["dependency_blockers"][:20]
                truncated.append("dependency_blockers")
            invalidated = row["self_report"].get("invalidated_dependents", [])
            if invalidated:
                row["self_report"]["invalidated_dependents_total"] = len(invalidated)
                if len(invalidated) > 20:
                    row["self_report"]["invalidated_dependents"] = invalidated[:20]
                    truncated.append("self_report.invalidated_dependents")
            revisions = row["self_report"].get("check_revisions", {})
            if revisions:
                row["self_report"]["check_revisions_total"] = len(revisions)
                if len(revisions) > 20:
                    row["self_report"]["check_revisions"] = dict(list(revisions.items())[:20])
                    truncated.append("self_report.check_revisions")
            row["blockers_total"] = len(row["blockers"])
            row["blockers_has_more"] = len(row["blockers"]) > blocker_limit
            if row["blockers_has_more"]:
                truncated.append("blockers")
            row["blockers"] = row["blockers"][:blocker_limit]

            def shorten(value, prefix=""):
                if isinstance(value, dict):
                    for key, item in list(value.items()):
                        path = f"{prefix}.{key}" if prefix else key
                        if isinstance(item, str) and key in text_keys:
                            limit = min(text_limit, 512) if prefix.startswith("blockers") else text_limit
                            value[key], cut = self._short_text(item, limit)
                            if cut:
                                truncated.append(path)
                        else:
                            shorten(item, path)
                elif isinstance(value, list):
                    for index, item in enumerate(value):
                        shorten(item, f"{prefix}[{index}]")

            shorten(row)
            row["truncated_fields"] = sorted(set(truncated))
            row["history_ref"] = history_ref
            return row

        row = None
        for text_limit, blocker_limit in ((2000, 5), (512, 1), (128, 0)):
            row = build(text_limit, blocker_limit)
            extra = {key: value for key, value in row.items() if key not in definition_keys}
            if len(_json(extra).encode("utf-8")) <= PROGRESS_EXTRA_BYTES:
                return row
        # The remaining large arrays repeat IDs already retained in artifact_ids
        # / review_evidence_ids. Their full metadata remains in the history.
        for container, field in (("self_report", "artifacts"), ("secondary_check", "review_evidence")):
            if row[container].get(field):
                row[container][field] = []
                row["truncated_fields"].append(f"{container}.{field}")
        extra = {key: value for key, value in row.items() if key not in definition_keys}
        if len(_json(extra).encode("utf-8")) > PROGRESS_EXTRA_BYTES:
            # Samples are optional; all original dependency IDs are still in
            # the definition, and counts/history retain the routing details.
            for container, key, path in ((row, "dependency_blockers", "dependency_blockers"),
                                         (row, "open_questions", "open_questions"),
                                         (row["self_report"], "invalidated_dependents", "self_report.invalidated_dependents"),
                                         (row["self_report"], "check_revisions", "self_report.check_revisions")):
                if container.get(key):
                    container[key] = {} if isinstance(container[key], dict) else []
                    row["truncated_fields"].append(path)
        row["truncated_fields"] = sorted(set(row["truncated_fields"]))
        return row

    def snapshot(self, token, project_id):
        project_id = _id(project_id, "project_id")
        with self._transaction() as db:
            actor = self._auth(db, token)
            self._project_access(actor, project_id)
            project = self._project(db, project_id)
            records = self._project_records(db, project_id)
            q_proj = self._questions_projection(db, project_id)
            rows = []
            for item in db.execute("SELECT * FROM checks WHERE project_id=? AND active=1 ORDER BY check_id", (project_id,)):
                check = {"project_id": project_id, "check_id": item["check_id"], "check_revision": item["revision"],
                         "active": True, "definition": json.loads(item["definition_json"])}
                row = self._row_projection(check, records.get(item["check_id"], {}))
                check_questions = q_proj["open_by_check"].get(item["check_id"], [])
                row["open_questions_total"] = len(check_questions)
                row["open_questions"] = [
                    {key: q[key] for key in ("question_id", "mode", "title", "recommended_option", "default_behavior")}
                    for q in check_questions[:10]
                ]
                blocking_questions = [q for q in check_questions if q["mode"] == "blocking"]
                provisional_questions = [q for q in check_questions if q["mode"] == "provisional"]
                if blocking_questions:
                    row["tags"].append("user_question_blocking")
                    if row["display_status"] in {"verified", "review_pending", "in_progress", "not_started"}:
                        row["display_status"] = "blocked"
                    if not row["blockers"]:
                        ids = ", ".join(q["question_id"] for q in blocking_questions[:3])
                        row["next_action"] = f"ユーザー質問 ({ids}) の回答を待つ（他項目は並列継続可能）。"
                if provisional_questions:
                    row["tags"].append("user_question_provisional")
                rows.append(row)
            by_id = {row["check_id"]: row for row in rows}
            visited = set()

            def dependencies(check_id):
                if check_id in visited:
                    return
                row = by_id[check_id]
                for dep in row["dependencies"]:
                    dependencies(dep)
                missing = [dep for dep in row["dependencies"] if by_id[dep]["display_status"] != "verified"]
                # A genuinely inapplicable condition does not demand its own execution dependencies.
                if missing and row["display_status"] != "not_applicable":
                    row["dependency_blockers"] = missing
                    row["tags"].append("dependencies_unverified")
                    if row["display_status"] in {"verified", "review_pending", "in_progress", "not_started"}:
                        row["display_status"] = "blocked"
                    row["next_action"] = "依存する確認項目を確認する: " + ", ".join(missing)
                visited.add(check_id)

            for check_id in by_id:
                dependencies(check_id)
            entity_rows = {}
            for row in rows:
                entity_rows.setdefault(row["entity_id"], []).append(row)
            entities = []
            for entity_id, subset in sorted(entity_rows.items()):
                entities.append({"entity_id": entity_id, "entity_label": subset[0]["entity_label"],
                                 "entity_type": subset[0]["entity_type"], "check_ids": [item["check_id"] for item in subset],
                                 "summary": self._summary(subset), "optional_summary": self._summary(subset, required=False)})
            sequence = db.execute("SELECT COALESCE(MAX(sequence),0) FROM events WHERE project_id=?", (project_id,)).fetchone()[0]
            summary = self._summary(rows)
            if q_proj["summary"]["open"] > 0:
                # 未回答のユーザー質問（blocking / provisional）が残る間は全体完了にしない。
                summary["complete"] = False
            optional_summary = self._summary(rows, required=False)
            compact_rows = [self._compact_progress_row(row) for row in rows]
            return {"project_id": project_id, "scope_revision": project["scope_revision"],
                    "snapshot_id": f"{project_id}:{sequence}", "as_of": _now(),
                    "source_last_updated_at": project["updated_at"], "source_sequence": sequence, "sync_state": "current",
                    "checks": compact_rows, "summary": summary, "optional_summary": optional_summary,
                    "questions_summary": q_proj["summary"],
                    "entities": entities, "projection_limits": {"text_utf8_bytes": PROGRESS_TEXT_BYTES,
                    "blockers_shown": PROGRESS_BLOCKERS, "blocker_text_utf8_bytes": 512,
                    "runtime_detail_bytes_per_row": PROGRESS_EXTRA_BYTES}}

    @staticmethod
    def _event_row(row):
        return {"sequence": row["sequence"], "project_id": row["project_id"], "check_id": row["check_id"],
                "principal_id": row["principal_id"], "operation": row["operation"],
                "created_at": row["created_at"], "data": json.loads(row["data_json"])}

    def _history_group(self, db, event, project_id, check_id):
        """Resolve one immutable event's records without mixing table cursors."""
        payload = json.loads(event["data_json"])
        operation = event["operation"]
        group = {key: [] for key in ("definitions", "assignments", "starts", "reports", "verifications",
                                    "inspections", "blockers", "evidence", "events", "run_requests", "run_claims",
                                    "run_results", "run_inspections", "questions", "question_resolutions")}
        updated_in_scope = payload.get("updated_checks") if operation == "scope" else None
        removed_in_scope = payload.get("removed_checks") if operation == "scope" else None
        if operation == "scope" and isinstance(updated_in_scope, list):
            # v0.5.0 以降の差分スコープ改訂では、実際に更新または削除された項目だけを履歴へ含める。
            relevant = check_id in updated_in_scope or (isinstance(removed_in_scope, list) and check_id in removed_in_scope)
        else:
            relevant = event["check_id"] == check_id or operation == "scope"
        key_by_kind = {"definition": "definitions", "assignment": "assignments", "start": "starts",
                       "report": "reports", "verification": "verifications", "inspection": "inspections", "blocker": "blockers",
                       "run_request": "run_requests", "run_claim": "run_claims", "run_result": "run_results",
                       "run_inspection": "run_inspections", "question_open": "questions",
                       "question_resolution": "question_resolutions"}
        record_sequence = payload.get("record_sequence")
        if type(record_sequence) is int:
            record = db.execute("SELECT * FROM records WHERE sequence=? AND project_id=? AND check_id=?",
                                (record_sequence, project_id, check_id)).fetchone()
            if record:
                group[key_by_kind[record["kind"]]].append(dict(json.loads(record["data_json"]), record_sequence=record["sequence"]))
                relevant = True
        changed_revision = payload.get("check_revisions", {}).get(check_id)
        scope_changed_this_check = (operation != "scope") or (
            payload.get("changed") is not False and (updated_in_scope is None or check_id in updated_in_scope)
        )
        if type(changed_revision) is int and scope_changed_this_check:
            record = db.execute("SELECT * FROM records WHERE kind='definition' AND project_id=? AND check_id=? AND revision=?",
                                (project_id, check_id, changed_revision)).fetchone()
            if record:
                group["definitions"].append(dict(json.loads(record["data_json"]), record_sequence=record["sequence"]))
                relevant = True
        if operation == "scope" and payload.get("changed") is not False and changed_revision is None:
            # Removed checks are intentionally absent from the active revisions
            # map, but their removal record still belongs to this scope event.
            for record in db.execute("SELECT * FROM records WHERE kind='definition' AND project_id=? AND check_id=?", (project_id, check_id)):
                value = json.loads(record["data_json"])
                if not value["active"] and value["scope_revision"] == payload.get("scope_revision"):
                    group["definitions"].append(dict(value, record_sequence=record["sequence"]))
                    relevant = True
        if operation == "evidence" and event["check_id"] == check_id:
            group["evidence"].append(self._evidence(db, project_id, payload["evidence_id"]))
        if relevant:
            group["events"].append(self._event_row(event))
        return group, relevant

    def history(self, token, project_id, check_id, after=0):
        project_id, check_id = _id(project_id, "project_id"), _id(check_id, "check_id")
        after = _integer(after, "after", minimum=0)
        with self._transaction() as db:
            actor = self._auth(db, token)
            self._project_access(actor, project_id)
            check = self._check(db, project_id, check_id, active=False)
            data = {"project_id": project_id, "check_id": check_id, "active": check["active"], "check_revision": check["check_revision"],
                    "definitions": [], "assignments": [], "starts": [], "reports": [], "verifications": [],
                    "inspections": [], "blockers": [], "evidence": [], "events": [],
                    "run_requests": [], "run_claims": [], "run_results": [], "run_inspections": [],
                    "questions": [], "question_resolutions": [],
                    "next_after": after, "has_more": False, "cursor_kind": "event_sequence",
                    "page_byte_limit": READ_PAGE_BYTES, "page_event_limit": HISTORY_PAGE_EVENTS}
            used = len(_json(data).encode("utf-8")) + 1024
            returned = 0
            # 当該チェックまたは他チェックの改版を引き起こし得る操作だけを絞り込んで走査する。
            candidate_sql = """SELECT * FROM events
                WHERE project_id=? AND sequence>?
                  AND (check_id=? OR operation IN ('scope', 'revise', 'submit', 'run_request'))
                ORDER BY sequence"""
            for event in db.execute(candidate_sql, (project_id, after, check_id)):
                group, relevant = self._history_group(db, event, project_id, check_id)
                if not relevant:
                    data["next_after"] = event["sequence"]
                    continue
                group_size = sum(len(_json(item).encode("utf-8")) + 1 for items in group.values() for item in items)
                if returned >= HISTORY_PAGE_EVENTS or used + group_size > READ_PAGE_BYTES:
                    break
                for key, values in group.items():
                    data[key].extend(values)
                used += group_size
                returned += 1
                data["next_after"] = event["sequence"]
            data["has_more"] = db.execute(
                """SELECT 1 FROM events
                   WHERE project_id=? AND sequence>?
                     AND (check_id=? OR operation IN ('scope', 'revise', 'submit', 'run_request'))
                   LIMIT 1""",
                (project_id, data["next_after"], check_id),
            ).fetchone() is not None
            return data

    def _compact_event(self, row):
        event = self._event_row(row)
        source = event["data"]
        scalar_fields = {"report_id", "verification_id", "receipt_id", "evidence_id", "blocker_id", "role",
                         "principal_id", "task_id", "operation_id", "attempt_id", "owner_generation", "check_revision",
                         "scope_revision", "status", "result", "claim", "accepted_current", "changed", "active_check_count",
                         "resolved", "sha256", "size", "size_bytes", "record_sequence", "run_id", "claim_id",
                         "runner_principal_id", "command_id", "command_revision", "manifest_sha256", "outcome", "exit_code", "state",
                         "question_id", "mode", "title", "selected_option", "decided_by", "stage", "error_kind"}
        event["data"] = {key: value for key, value in source.items() if key in scalar_fields and
                         (value is None or type(value) in (str, int, bool, float))}
        for key in ("affected_checks", "invalidated_dependents", "reasons"):
            if key in source:
                event["data"][key] = source[key][:20]
                event["data"][key + "_total"] = len(source[key])
        if "check_revisions" in source:
            event["data"]["changed_check_count"] = len(source["check_revisions"])
        event["compact"] = True
        if event["check_id"]:
            event["history_ref"] = f"/v1/history?project_id={event['project_id']}&check_id={event['check_id']}"
        return event

    def events(self, token, project_id, after=0):
        project_id = _id(project_id, "project_id")
        after = _integer(after, "after", minimum=0)
        with self._transaction() as db:
            actor = self._auth(db, token)
            self._project_access(actor, project_id)
            self._project(db, project_id)
            events = []
            used = 1024
            for row in db.execute("SELECT * FROM events WHERE project_id=? AND sequence>? ORDER BY sequence LIMIT 1001", (project_id, after)):
                event = self._compact_event(row)
                size = len(_json(event).encode("utf-8")) + 1
                if len(events) >= 1000 or used + size > READ_PAGE_BYTES:
                    break
                events.append(event)
                used += size
            next_after = events[-1]["sequence"] if events else after
            has_more = db.execute("SELECT 1 FROM events WHERE project_id=? AND sequence>? LIMIT 1", (project_id, next_after)).fetchone() is not None
            return {"project_id": project_id, "events": events, "next_after": next_after,
                    "has_more": has_more, "page_byte_limit": READ_PAGE_BYTES, "compact": True}
