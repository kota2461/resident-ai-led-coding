#!/usr/bin/env python3
"""Local AI-relay checklist service and authenticated client (Python 3.10+).

Worker commands use HTTP. Only init and serve open the authoritative database.
No model, shell command, or remote URL from a message is executed.
"""

from __future__ import annotations

import argparse
import base64
import binascii
from contextlib import contextmanager
from copy import deepcopy
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import signal
import sqlite3
import sys
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlencode, urlsplit
import uuid

from ledger import Ledger, LedgerError
from relay import Board, RelayError, atomic_write, decode_json, encode_json, slug, utc_now


VERSION = "0.8.3"
REQUEST_LIMIT = 2 * 1024 * 1024
RESPONSE_LIMIT = 24 * 1024 * 1024
EVIDENCE_LIMIT = 1024 * 1024
OPERATIONS = {
    "principal", "principal_revoke", "scope", "assign", "start", "evidence", "submit", "inspect",
    "verify", "revise", "block", "worker_failure",
    "command_register", "run_request", "run_claim", "run_finish", "run_inspect",
    "question_open", "question_answer",
}
TOKEN = re.compile(r"[A-Za-z0-9_-]{32,128}\Z", re.ASCII)
STATUS_JA = {
    "not_started": "未着手", "in_progress": "作業中",
    "review_pending": "二次確認待ち", "verified": "確認済み",
    "changes_requested": "要修正", "blocked": "確認不能・待ち",
    "stale": "再確認必要", "not_applicable": "適用外確認済み",
}


class ClientError(Exception):
    pass


def fresh_id(prefix="request"):
    return prefix + "-" + uuid.uuid4().hex


def read_limited(path, limit):
    path = Path(path).expanduser()
    if not path.is_file():
        raise ClientError("Input must be a regular file")
    with path.open("rb") as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ClientError("Input file exceeds the size limit")
    return raw


def credential(path):
    if not path:
        raise ClientError("Use --token-file with your own credential file")
    try:
        token = read_limited(path, 256).decode("ascii").strip()
    except (UnicodeError, OSError) as exc:
        raise ClientError("Cannot read the credential file") from exc
    if not TOKEN.fullmatch(token):
        raise ClientError("Credential file format is invalid")
    return token


def new_credential_file(path, token):
    path = Path(path).expanduser().absolute()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError as exc:
        raise ClientError("Credential output already exists; it will not be overwritten") from exc
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write((token + "\n").encode("ascii"))
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return path


class Client:
    def __init__(self, url, token_file):
        try:
            parsed = urlsplit(url)
            port = parsed.port or 80
        except ValueError as exc:
            raise ClientError("Invalid local server URL") from exc
        if (parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost"}
                or parsed.username is not None or parsed.password is not None
                or parsed.path not in {"", "/"} or parsed.query or parsed.fragment
                or not 1 <= port <= 65535):
            raise ClientError("This version accepts only an http://127.0.0.1:PORT or localhost URL")
        self.host, self.port, self.token_file = parsed.hostname, port, token_file

    def request(self, method, path, payload=None):
        token = credential(self.token_file)
        raw = encode_json(payload) if payload is not None else None
        if raw is not None and len(raw) > REQUEST_LIMIT:
            raise ClientError("Request exceeds 2 MiB")
        connection = http.client.HTTPConnection(self.host, self.port, timeout=20)
        headers = {"Authorization": "Bearer " + token, "Accept": "application/json"}
        if raw is not None:
            headers["Content-Type"] = "application/json"
        try:
            connection.request(method, path, body=raw, headers=headers)
            response = connection.getresponse()
            body = response.read(RESPONSE_LIMIT + 1)
            if len(body) > RESPONSE_LIMIT:
                raise ClientError("Server response exceeds 24 MiB")
            try:
                data = json.loads(body.decode("utf-8"))
            except (ValueError, UnicodeError, RecursionError) as exc:
                raise ClientError("Server did not return valid UTF-8 JSON") from exc
            if response.status != 200:
                detail = data.get("error", "Request rejected") if isinstance(data, dict) else "Request rejected"
                raise ClientError(f"HTTP {response.status}: {detail}")
            return data
        except (OSError, http.client.HTTPException) as exc:
            raise ClientError("Local service could not be reached; a timed-out write may have succeeded. Retry with the same request_id.") from exc
        finally:
            connection.close()

    def apply(self, operation, payload):
        return self.request("POST", "/v1/" + operation, payload)

    def progress(self, project):
        return self.request("GET", "/v1/progress?" + urlencode({"project_id": project}))

    def questions(self, project):
        return self.request("GET", "/v1/questions?" + urlencode({"project_id": project}))


def make_server(data_dir, port):
    if type(port) is not int or not 0 <= port <= 65535:
        raise ClientError("port must be 0-65535")
    ledger = Ledger(data_dir)

    class Handler(BaseHTTPRequestHandler):
        server_version = "AIRelayChecklist/" + VERSION
        sys_version = ""

        def setup(self):
            super().setup()
            self.connection.settimeout(10)

        def log_message(self, fmt, *args):
            # Never log paths, query strings, request bodies or credentials.
            sys.stderr.write(f"[checklist] {self.command} request completed\n")

        def send_json(self, status, data):
            raw = encode_json(data)
            if len(raw) > RESPONSE_LIMIT:
                status, raw = 500, b'{"error":"Response size limit exceeded"}\n'
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(raw)
            self.close_connection = True

        def guard(self, public):
            actual_port = self.server.server_address[1]
            hosts = self.headers.get_all("Host", [])
            if len(hosts) != 1 or hosts[0].lower() not in {
                    f"127.0.0.1:{actual_port}", f"localhost:{actual_port}"}:
                raise LedgerError("Host is not allowed", 403)
            if self.headers.get_all("Origin"):
                raise LedgerError("Browser-origin requests are not enabled", 403)
            if public:
                return None
            auth = self.headers.get_all("Authorization", [])
            if len(auth) != 1 or not auth[0].startswith("Bearer "):
                raise LedgerError("Individual Bearer token required", 401)
            token = auth[0][7:]
            if not TOKEN.fullmatch(token):
                raise LedgerError("Individual Bearer token required", 401)
            return token

        def body(self):
            if self.headers.get_all("Transfer-Encoding"):
                raise LedgerError("Transfer-Encoding is not supported")
            lengths = self.headers.get_all("Content-Length", [])
            if len(lengths) != 1 or not re.fullmatch(r"[0-9]+", lengths[0]):
                raise LedgerError("Exactly one numeric Content-Length is required")
            size = int(lengths[0])
            if not 0 < size <= REQUEST_LIMIT:
                raise LedgerError("Request body must be 1 byte to 2 MiB", 413)
            if len(self.headers.get_all("Content-Type", [])) != 1 or self.headers.get_content_type() != "application/json":
                raise LedgerError("Content-Type must be application/json", 415)
            raw = self.rfile.read(size)
            if len(raw) != size:
                raise LedgerError("Incomplete request body")
            return decode_json(raw)

        def query(self, raw, allowed, required):
            query = parse_qs(raw, keep_blank_values=True)
            if set(query) - set(allowed) or set(required) - set(query):
                raise LedgerError("Missing or unknown query parameter")
            if any(len(values) != 1 or not values[0] for values in query.values()):
                raise LedgerError("Empty or duplicate query parameter")
            return {key: value[0] for key, value in query.items()}

        def dispatch(self):
            parsed = urlsplit(self.path)
            if parsed.scheme or parsed.netloc or parsed.fragment:
                raise LedgerError("Only relative API paths are accepted")
            public = self.command == "GET" and parsed.path == "/health" and not parsed.query
            token = self.guard(public)
            if public:
                return {"ok": True, "service": "ai-relay-checklist", "version": VERSION}
            if self.command == "POST" and parsed.path.startswith("/v1/"):
                operation = parsed.path[4:]
                if operation not in OPERATIONS:
                    raise LedgerError("API endpoint not found", 404)
                if parsed.query:
                    raise LedgerError("This endpoint does not accept query parameters")
                return ledger.apply(token, operation, self.body())
            if self.command == "GET" and parsed.path == "/v1/progress":
                query = self.query(parsed.query, {"project_id"}, {"project_id"})
                return ledger.snapshot(token, query["project_id"])
            if self.command == "GET" and parsed.path == "/v1/questions":
                query = self.query(parsed.query, {"project_id"}, {"project_id"})
                return ledger.questions(token, query["project_id"])
            if self.command == "GET" and parsed.path == "/v1/runs":
                query = self.query(parsed.query, {"project_id", "run_id"}, {"project_id", "run_id"})
                return ledger.run(token, query["project_id"], query["run_id"])
            if self.command == "GET" and parsed.path == "/v1/dispatch-queue":
                query = self.query(parsed.query, {"project_id", "after", "limit"}, {"project_id"})
                after, limit = query.get("after", "0"), query.get("limit", "25")
                if not re.fullmatch(r"[0-9]{1,19}", after) or not re.fullmatch(r"[0-9]{1,3}", limit):
                    raise LedgerError("after and limit must be non-negative decimal integers")
                return ledger.dispatch_queue(token, query["project_id"], int(after), int(limit))
            if self.command == "GET" and parsed.path == "/v1/history":
                query = self.query(parsed.query, {"project_id", "check_id", "after"}, {"project_id", "check_id"})
                after = query.get("after", "0")
                if not re.fullmatch(r"[0-9]{1,18}", after):
                    raise LedgerError("after must be a non-negative integer")
                return ledger.history(token, query["project_id"], query["check_id"], int(after))
            if self.command == "GET" and parsed.path == "/v1/events":
                query = self.query(parsed.query, {"project_id", "after"}, {"project_id"})
                after = query.get("after", "0")
                if not re.fullmatch(r"[0-9]{1,18}", after):
                    raise LedgerError("after must be a non-negative integer")
                return ledger.events(token, query["project_id"], int(after))
            raise LedgerError("API endpoint not found", 404)

        def handle_api(self):
            try:
                self.send_json(200, self.dispatch())
            except (LedgerError, RelayError) as exc:
                self.send_json(exc.status, {"error": str(exc)})
            except (BrokenPipeError, ConnectionResetError, TimeoutError):
                self.close_connection = True
            except (OSError, sqlite3.Error):
                self.send_json(500, {"error": "Service storage operation failed"})
            except (ValueError, RecursionError):
                self.send_json(400, {"error": "Invalid request format"})
            except Exception as exc:
                sys.stderr.write(f"[checklist] internal error type={type(exc).__name__}\n")
                self.send_json(500, {"error": "Internal service error"})

        do_GET = handle_api
        do_POST = handle_api
        do_OPTIONS = handle_api
        do_HEAD = handle_api

    class Server(ThreadingHTTPServer):
        daemon_threads = True
        allow_reuse_address = False

    return Server(("127.0.0.1", port), Handler)


def text(value):
    if value is None:
        return "—"
    if isinstance(value, (dict, list)):
        value = json.dumps(value, ensure_ascii=False, sort_keys=True)
    return str(value)


def md(value):
    # Escape untrusted Markdown/HTML, including images and embedded links.
    value = text(value).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    value = re.sub(r"[\r\n\t]+", " ", value)
    return re.sub(r"([\\`*_{}\[\]()#+!|~])", r"\\\1", value)


def markdown(snapshot):
    summary = snapshot.get("summary", {})
    percent = summary.get("percent")
    rate = "対象必須項目なし" if percent is None else f"{percent:g}%"
    state = snapshot.get("sync_state")
    freshness = "取得済みスナップショット・以後の更新未取得"
    if state == "offline":
        freshness = "接続失敗・更新未取得（以下は最後に取得できた内容）"
    elif state in {"live", "current"}:
        freshness = "この取得時点の台帳"
    q_summary = snapshot.get("questions_summary") or {}
    q_line = (
        [f"ユーザー回答待ち: {q_summary.get('open', 0)}件"
         f"（進行停止 blocking: {q_summary.get('blocking_open', 0)}件 / "
         f"推奨案先行 provisional: {q_summary.get('provisional_open', 0)}件）"
         " — 詳細は questions.md を参照してください。", ""]
        if q_summary.get("open", 0) > 0 else []
    )
    lines = [
        "# 常駐AI主導コーディング 進捗チェックリスト", "",
        *( ["**デモ用の架空データです。実際のプロジェクトの進捗ではありません。**", ""]
           if snapshot.get("demo") else [] ),
        f"- プロジェクト: {md(snapshot.get('project_id'))}",
        f"- スコープ版: {md(snapshot.get('scope_revision'))}",
        f"- スナップショット: {md(snapshot.get('snapshot_id'))}",
        f"- 取得時点: {md(snapshot.get('as_of'))}",
        f"- 正本最終更新: {md(snapshot.get('source_last_updated_at'))}",
        f"- 接続状態: {freshness}", "",
        "台帳に登録された版に対する進捗です。作業フォルダの未登録変更は自動検出していません。",
        "このファイルは閲覧用です。手編集しても正本の判定は変わりません。", "",
        "## 全体", "",
        f"**二次確認済み {summary.get('verified', 0)} / {summary.get('denominator', 0)} — {rate}**", "",
        f"適用外確認済み: {summary.get('not_applicable', 0)} / 必須項目: {summary.get('required_total', 0)}。"
        + (" 全体の必要条件を確認済みです。" if summary.get("complete") else " 全体完了には達していません。"),
        "", *q_line, "状態別内訳: " + md(summary.get("status_counts", {})), "",
        "## ID・工程別", "",
        "| 対象ID・名称 | 確認項目 / 工程 | 必須 | 一次申告 | 二次判定 | 現行状態 | 理由・次の対応 |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for row in snapshot.get("checks", []):
        definition = row.get("definition", row)
        first = row.get("self_report") or {}
        second = row.get("secondary_check") or {}
        primary = " / ".join(text(first[k]) for k in ("status", "claim") if first.get(k)) or "未申告"
        if first.get("report_id") and first.get("current") is False:
            primary += "（旧提出）"
        secondary = text(second.get("result")) if second else "未確認"
        if second and (second.get("current") is False or second.get("accepted_current") is False) and second.get("verification_id"):
            secondary += "（履歴）"
        reasons = [row.get("next_action", "")]
        reasons.extend(text(item) for item in row.get("stale_reasons", []))
        for blocker in row.get("blockers", []):
            if not blocker.get("resolved", False):
                reasons.append(" / ".join(text(blocker.get(k)) for k in (
                    "reason", "responsible_principal_id", "next_action") if blocker.get(k)))
        columns = [
            text(definition.get("entity_id")) + " " + text(definition.get("entity_label")),
            text(definition.get("check_id", row.get("check_id"))) + " / " + text(definition.get("stage")),
            "必須" if definition.get("required") else "任意", primary, secondary,
            STATUS_JA.get(row.get("display_status"), row.get("display_status", "不明")),
            " / ".join(reason for reason in reasons if reason),
        ]
        lines.append("| " + " | ".join(md(value) for value in columns) + " |")
    lines.extend(["", "## 対象版・担当・根拠", ""])
    for row in snapshot.get("checks", []):
        definition = row.get("definition", row)
        truncation = row.get("truncated_fields", [])
        lines.extend([
            "### " + md(row.get("check_id", definition.get("check_id"))), "",
            "- 期待結果: " + md(definition.get("expected_result")),
            "- 対象版: " + md(definition.get("baseline")),
            "- 条件版: " + md(definition.get("criterion_revision")),
            "- 台帳の項目版: " + md(row.get("check_revision")),
            "- 担当: " + md(row.get("assignments", {})),
            "- 一次申告: " + md(row.get("self_report")),
            "- 二次判定: " + md(row.get("secondary_check")),
            *(["- 登録検査: " + md(row["execution"])] if row.get("execution") else []),
            "- 履歴件数: " + md(row.get("history_counts", {})), "",
        ])
        if truncation:
            lines.extend(["- 一覧では長文・多数の根拠を省略しています。全文はhistoryから取得してください。",
                          "- 履歴参照: " + md(row.get("history_ref")), ""])
    return "\n".join(lines) + "\n"


@contextmanager
def _export_lock(directory):
    """出力先の同時書き出しを防ぐ。POSIXではプロセス異常終了時に自動解放されるflockを使う。"""
    lock_path = directory / ".progress-export.lock"
    if os.name == "posix":
        import fcntl
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise ClientError("Export directory is busy; another exporter is running") from exc
            yield
        finally:
            os.close(fd)
    else:
        try:
            lock_fd = os.open(lock_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError as exc:
            raise ClientError("Export directory is busy; stop other exporters before clearing a stale .progress-export.lock") from exc
        try:
            os.close(lock_fd)
            yield
        finally:
            lock_path.unlink(missing_ok=True)


def questions_markdown(questions_snapshot):
    """台帳正本の質問キューから閲覧用 questions.md を生成する。"""
    summary = questions_snapshot.get("summary", {})
    state = questions_snapshot.get("sync_state")
    freshness = "取得済みスナップショット・以後の更新未取得"
    if state == "offline":
        freshness = "接続失敗・更新未取得（以下は最後に取得できた内容）"
    elif state in {"live", "current"}:
        freshness = "この取得時点の台帳"
    lines = [
        "# 常駐AI主導コーディング ユーザー質問リスト（判断待ち一覧）", "",
        f"- プロジェクト: {md(questions_snapshot.get('project_id'))}",
        f"- スコープ版: {md(questions_snapshot.get('scope_revision'))}",
        f"- スナップショット: {md(questions_snapshot.get('snapshot_id'))}",
        f"- 取得時点: {md(questions_snapshot.get('as_of'))}",
        f"- 正本最終更新: {md(questions_snapshot.get('source_last_updated_at'))}",
        f"- 接続状態: {freshness}", "",
        "このファイルは台帳から生成した閲覧用一覧です。回答は管理者・進行役が `question_answer` API / CLI で登録します。", "",
        "## サマリー", "",
        f"- 未回答（open）: **{summary.get('open', 0)}件**"
        f"（進行停止 blocking: {summary.get('blocking_open', 0)}件 / 推奨案先行 provisional: {summary.get('provisional_open', 0)}件）",
        f"- 回答済み（answered）: {summary.get('answered', 0)}件 / 不要化（superseded）: {summary.get('superseded', 0)}件", "",
        "## 未回答の質問（open）", "",
    ]
    open_items = questions_snapshot.get("open_questions", [])
    if not open_items:
        lines.extend(["現在、ユーザー回答待ちの質問はありません。", ""])
    else:
        lines.extend([
            "| 質問ID | 対象チェック | 区分 | 影響範囲 | 質問要点 | 選択肢・推奨案 | 未回答時の扱い |",
            "| --- | --- | --- | --- | --- | --- | --- |",
        ])
        for item in open_items:
            rec = item.get("recommended_option")
            opts = " / ".join(
                (f"{o.get('id')}(推奨): {o.get('label')}" if o.get("id") == rec else f"{o.get('id')}: {o.get('label')}")
                for o in item.get("options", [])
            )
            mode_label = "blocking（保留）" if item.get("mode") == "blocking" else "provisional（先行）"
            target = item.get("check_id") or "プロジェクト全体"
            cols = [item.get("question_id"), target, mode_label, item.get("impact"),
                    item.get("title"), opts, item.get("default_behavior")]
            lines.append("| " + " | ".join(md(c) for c in cols) + " |")
        lines.extend(["", "### 未回答の詳細", ""])
        for item in open_items:
            rec = item.get("recommended_option")
            lines.extend([
                f"#### {md(item.get('question_id'))}: {md(item.get('title'))}", "",
                f"- 区分: {md(item.get('mode'))} / 対象チェック: {md(item.get('check_id') or 'プロジェクト全体')}",
                f"- 影響範囲: {md(item.get('impact'))}",
                f"- 質問: {md(item.get('question'))}",
                *( [f"- 背景・制約: {md(item.get('context'))}"] if item.get("context") else [] ),
                f"- 未回答時の扱い: {md(item.get('default_behavior'))}",
                f"- 起票者・時刻: {md(item.get('asked_by'))} / {md(item.get('created_at'))}",
                "- 選択肢:",
            ])
            for opt in item.get("options", []):
                mark = "（推奨）" if opt.get("id") == rec else ""
                lines.append(f"  - **{md(opt.get('id'))}{mark} — {md(opt.get('label'))}**: {md(opt.get('summary'))}")
            lines.append("")
    lines.extend(["## 回答済み・履歴（answered / superseded）", ""])
    resolved_items = questions_snapshot.get("resolved_questions", [])
    if not resolved_items:
        lines.extend(["回答済みの履歴はまだありません。", ""])
    else:
        lines.extend([
            "| 質問ID | 対象チェック | 状態 | 採用案 | 決定内容 | 決定者・日時 |",
            "| --- | --- | --- | --- | --- | --- |",
        ])
        for item in resolved_items:
            res = item.get("resolution") or {}
            cols = [item.get("question_id"), item.get("check_id") or "プロジェクト全体",
                    res.get("status"), res.get("selected_option") or "—", res.get("answer"),
                    f"{res.get('decided_by') or '—'} / {res.get('created_at') or '—'}"]
            lines.append("| " + " | ".join(md(c) for c in cols) + " |")
        lines.append("")
    return "\n".join(lines) + "\n"


def export_snapshot(snapshot, out, state="snapshot", questions_snapshot=None):
    value = deepcopy(snapshot)
    value["sync_state"] = state
    value["exported_at"] = utc_now()
    q_value = None
    if questions_snapshot is not None:
        q_value = deepcopy(questions_snapshot)
        q_value["sync_state"] = state
        q_value["exported_at"] = value["exported_at"]
    directory = Path(out).expanduser().absolute()
    directory.mkdir(parents=True, exist_ok=True)
    json_path, md_path = directory / "progress.json", directory / "progress.md"
    q_json_path, q_md_path = directory / "questions.json", directory / "questions.md"
    with _export_lock(directory):
        atomic_write(json_path, encode_json(value))
        atomic_write(md_path, markdown(value).encode("utf-8"))
        if q_value is not None:
            atomic_write(q_json_path, encode_json(q_value))
            atomic_write(q_md_path, questions_markdown(q_value).encode("utf-8"))
    result = {"progress_json": str(json_path), "progress_md": str(md_path),
              "snapshot_id": value.get("snapshot_id"), "as_of": value.get("as_of"),
              "sync_state": state}
    if q_value is not None:
        result.update(questions_json=str(q_json_path), questions_md=str(q_md_path),
                      open_questions=(q_value.get("summary") or {}).get("open", 0))
    return result


def notify(client, project, relay_data, recipients, after=0):
    project = slug(project, "project")
    recipients = sorted({slug(recipient, "recipient") for recipient in (recipients or ["coordinator"])})
    route_digest = hashlib.sha256((project + "\n" + "\n".join(recipients)).encode("ascii")).hexdigest()[:24]
    board = Board(relay_data)
    count = 0
    while True:
        data = client.request("GET", "/v1/events?" + urlencode({"project_id": project, "after": after}))
        for event in data.get("events", []):
            sequence = event["sequence"]
            # Deliberately select only routing metadata, not payloads or evidence bytes.
            selected = {key: event.get(key) for key in (
                "sequence", "project_id", "operation", "check_id", "created_at")}
            body = "台帳イベントの参照通知です。判定は台帳の進捗・履歴で確認してください。\n" + json.dumps(
                selected, ensure_ascii=False, sort_keys=True)
            board.post({
                "schema_version": 1, "id": f"ledger-{route_digest}-{sequence}",
                "from": "ledger-service", "to": recipients,
                "project": project, "task_id": event.get("check_id") or "ledger",
                "kind": "checklist-update", "body": body,
                "refs": [f"ledger:{project}:event:{sequence}"], "reply_to": None,
            })
            count += 1
        next_after = data.get("next_after", after)
        if not data.get("has_more"):
            return {"delivered_or_already_present": count, "next_after": next_after}
        if type(next_after) is not int or next_after <= after:
            raise ClientError("Event pagination did not advance")
        after = next_after


def assignment_arguments(command):
    command.add_argument("--project", required=True)
    command.add_argument("--check", required=True)
    command.add_argument("--revision", type=int, required=True)
    command.add_argument("--generation", type=int, required=True)
    command.add_argument("--attempt", required=True)
    command.add_argument("--request-id")


def assignment_payload(args):
    return {"request_id": args.request_id or fresh_id(), "project_id": args.project,
            "check_id": args.check, "check_revision": args.revision,
            "owner_generation": args.generation, "attempt_id": args.attempt}


def save_run_logs(view, out):
    """Save fixed log bytes separately from their bounded metadata view."""
    identifier = slug(view["run_id"], "run_id")
    value = deepcopy(view)
    result = value.get("result")
    if result is None:
        raise ClientError("This run has no completed log record yet")
    output = Path(out).expanduser().absolute()
    output.mkdir(parents=True, exist_ok=True, mode=0o700)
    pending = []
    for name in ("stdout", "stderr"):
        record = result[name]
        try:
            raw = base64.b64decode(record.pop("content_base64"), validate=True)
        except (KeyError, ValueError, binascii.Error) as exc:
            raise ClientError("Server returned invalid run-log encoding") from exc
        if (len(raw) > 262144 or len(raw) != record["size"] or
                hashlib.sha256(raw).hexdigest() != record["sha256"]):
            raise ClientError("Run-log integrity check failed")
        destination = output / (identifier + "." + name + ".log")
        record["local_path"] = str(destination)
        pending.append((destination, raw))
    pending.append((output / (identifier + ".record.json"), encode_json(value)))
    # Validate every destination before creating any new file. Never follow or
    # overwrite a supplied symlink, or replace a different historical record.
    for destination, raw in pending:
        if destination.is_symlink():
            raise ClientError("Run-log output must not be a symbolic link")
        if destination.exists() and read_limited(destination, RESPONSE_LIMIT) != raw:
            raise ClientError("Output already contains a different record; use a new output directory")
    for destination, raw in pending:
        if not destination.exists():
            fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
    return {"run_id": identifier, "record_file": str(pending[-1][0]),
            "stdout": result["stdout"], "stderr": result["stderr"],
            "outcome": result["outcome"], "current": value.get("current"),
            "notice": "Review the command, target revision, exit status and logs before submitting a verification."}


def parser():
    result = argparse.ArgumentParser(description=__doc__)
    result.add_argument("--url", default="http://127.0.0.1:8766")
    result.add_argument("--token-file", default=os.environ.get("AI_RELAY_TOKEN_FILE"))
    commands = result.add_subparsers(dest="command", required=True)
    init = commands.add_parser("init", help="Operator: initialize ledger and write a private admin credential")
    init.add_argument("--data", required=True)
    init.add_argument("--admin-token-out", required=True)
    serve = commands.add_parser("serve", help="Operator: run loopback-only ledger service")
    serve.add_argument("--data", required=True)
    serve.add_argument("--port", type=int, default=8766)
    request = commands.add_parser("request", help="Send a versioned JSON operation with your own token")
    request.add_argument("operation", choices=sorted(OPERATIONS))
    request.add_argument("--json", dest="json_file", required=True)
    request.add_argument("--request-id")
    principal = commands.add_parser("principal-add", help="Admin: register a separate role/project credential")
    principal.add_argument("--principal", required=True)
    principal.add_argument("--role", choices=["coordinator", "implementer", "verifier", "viewer", "runner"], required=True)
    principal.add_argument("--project", action="append", default=[])
    principal.add_argument("--token-out", required=True)
    principal.add_argument("--request-id")
    principal.add_argument("--reuse-token-file", action="store_true", help="Retry an uncertain registration using the existing private token")
    revoke = commands.add_parser("principal-revoke", help="Admin: revoke an existing principal credential")
    revoke.add_argument("--principal", required=True)
    revoke.add_argument("--reason", required=True)
    revoke.add_argument("--request-id")
    progress = commands.add_parser("progress", help="Read current registered-scope progress")
    progress.add_argument("--project", required=True)
    progress.add_argument("--markdown", action="store_true")
    q_list = commands.add_parser("questions", help="Read current user question queue")
    q_list.add_argument("--project", required=True)
    q_list.add_argument("--markdown", action="store_true")
    q_open = commands.add_parser("question-open", help="Register a user question without halting unrelated work")
    q_open.add_argument("--project", required=True)
    q_open.add_argument("--id", required=True)
    q_open.add_argument("--mode", choices=["blocking", "provisional"], required=True)
    q_open.add_argument("--title", required=True)
    q_open.add_argument("--question", required=True)
    q_open.add_argument("--option", action="append", required=True, help="Format: id:label:summary (repeatable)")
    q_open.add_argument("--recommended")
    q_open.add_argument("--default-behavior", required=True)
    q_open.add_argument("--impact", required=True)
    q_open.add_argument("--check")
    q_open.add_argument("--context")
    q_open.add_argument("--request-id")
    q_answer = commands.add_parser("question-answer", help="Coordinator/Admin: record a user answer or supersede a question")
    q_answer.add_argument("--project", required=True)
    q_answer.add_argument("--id", required=True)
    q_answer.add_argument("--status", choices=["answered", "superseded"], required=True)
    q_answer.add_argument("--answer", required=True)
    q_answer.add_argument("--select")
    q_answer.add_argument("--decided-by")
    q_answer.add_argument("--reference")
    q_answer.add_argument("--request-id")
    history = commands.add_parser("history", help="Read append-only evidence and decision history")
    history.add_argument("--project", required=True)
    history.add_argument("--check", required=True)
    history.add_argument("--after", type=int, default=0, help="Continue a history page using next_after")
    export = commands.add_parser("export", help="Export one snapshot as read-only JSON and Markdown")
    export.add_argument("--project", required=True)
    export.add_argument("--out", required=True)
    evidence = commands.add_parser("evidence-add", help="Upload file bytes as immutable artifact/review evidence")
    assignment_arguments(evidence)
    evidence.add_argument("--id", required=True)
    evidence.add_argument("--kind", choices=["artifact", "review_note"], required=True)
    evidence.add_argument("--file", required=True)
    evidence.add_argument("--name")
    inspect = commands.add_parser("inspect", help="Verifier: retrieve submitted artifacts and record retrieval")
    assignment_arguments(inspect)
    inspect.add_argument("--report", required=True)
    inspect.add_argument("--out", required=True)
    registration = commands.add_parser("command-register", help="Admin: register one immutable command from a local registry")
    registration.add_argument("--registry", required=True)
    registration.add_argument("--project", required=True)
    registration.add_argument("--command-id", required=True)
    registration.add_argument("--command-revision", required=True)
    registration.add_argument("--request-id", required=True)
    run_status = commands.add_parser("run-status", help="Read a run; --out saves its fixed logs without recording a verifier inspection")
    run_status.add_argument("--project", required=True)
    run_status.add_argument("--run", required=True)
    run_status.add_argument("--out")
    run_inspect = commands.add_parser("run-inspect", help="Verifier: retrieve the run and logs, recording independent retrieval")
    assignment_arguments(run_inspect)
    run_inspect.add_argument("--report", required=True)
    run_inspect.add_argument("--run", required=True)
    run_inspect.add_argument("--out", required=True)
    notification = commands.add_parser("notify", help="Operator: send idempotent ledger references to relay v0.1")
    notification.add_argument("--project", required=True)
    notification.add_argument("--relay-data", required=True)
    notification.add_argument("--to", action="append")
    notification.add_argument("--after", type=int, default=0)
    watch = commands.add_parser("watch", help="Poll progress and optionally deliver reference notifications; starts no AI")
    watch.add_argument("--project", required=True)
    watch.add_argument("--out", required=True)
    watch.add_argument("--interval", type=float, default=5)
    watch.add_argument("--cycles", type=int, default=0, help="0 means continue until Ctrl+C")
    watch.add_argument("--relay-data")
    watch.add_argument("--to", action="append")
    return result


def run(args):
    if args.command == "init":
        token = secrets.token_urlsafe(32)
        path = new_credential_file(args.admin_token_out, token)
        try:
            result = Ledger(args.data).bootstrap(token)
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        return {"data_dir": str(Path(args.data).expanduser().absolute()),
                "admin_token_file": str(path), "service": "ai-relay-checklist", "version": VERSION,
                "initialized": True}
    if args.command == "serve":
        with make_server(args.data, args.port) as server:
            shutdown_started = threading.Event()

            def _request_shutdown(signum, frame):
                if not shutdown_started.is_set():
                    shutdown_started.set()
                    # serve_forever() のスレッド内から shutdown() を直接呼ぶとデッドロックするため別スレッドで停止する。
                    threading.Thread(target=server.shutdown, daemon=True).start()

            installed = {}
            for sig in (signal.SIGINT, getattr(signal, "SIGTERM", None)):
                if sig is not None:
                    installed[sig] = signal.signal(sig, _request_shutdown)
            print(json.dumps({"listening": f"http://127.0.0.1:{server.server_address[1]}",
                              "data_dir": str(Path(args.data).expanduser().absolute()),
                              "version": VERSION}, ensure_ascii=False), flush=True)
            try:
                server.serve_forever(poll_interval=0.25)
            except KeyboardInterrupt:
                pass
            finally:
                for sig, previous in installed.items():
                    signal.signal(sig, previous)
        return None
    client = Client(args.url, args.token_file)
    if args.command == "request":
        payload = decode_json(read_limited(args.json_file, REQUEST_LIMIT))
        if not isinstance(payload, dict):
            raise ClientError("Request input must be a JSON object")
        if args.request_id:
            if "request_id" in payload and payload["request_id"] != args.request_id:
                raise ClientError("Conflicting request_id values")
            payload["request_id"] = args.request_id
        if "request_id" not in payload:
            raise ClientError("JSON input must include request_id (or use --request-id) for safe retry")
        return client.apply(args.operation, payload)
    if args.command == "principal-add":
        request_id = args.request_id or fresh_id("principal")
        if args.reuse_token_file:
            if not args.request_id:
                raise ClientError("A registration retry requires its original --request-id")
            path, token = Path(args.token_out).expanduser().absolute(), credential(args.token_out)
        else:
            token = secrets.token_urlsafe(32)
            path = new_credential_file(args.token_out, token)
        try:
            result = client.apply("principal", {"request_id": request_id, "principal_id": args.principal,
                                  "role": args.role, "projects": args.project, "token": token})
        except ClientError as exc:
            raise ClientError(f"Registration not confirmed; the private token file was retained. Retry with --reuse-token-file --request-id {request_id}. {exc}") from exc
        return {"principal": result, "token_file": str(path), "request_id": request_id}
    if args.command == "principal-revoke":
        request_id = args.request_id or fresh_id("revoke")
        return client.apply("principal_revoke", {"request_id": request_id, "principal_id": args.principal,
                                                 "reason": args.reason})
    if args.command == "progress":
        snapshot = client.progress(args.project)
        if args.markdown:
            print(markdown(snapshot), end="")
            return None
        return snapshot
    if args.command == "questions":
        q_snapshot = client.questions(args.project)
        if args.markdown:
            print(questions_markdown(q_snapshot), end="")
            return None
        return q_snapshot
    if args.command == "question-open":
        options = []
        for raw_opt in args.option:
            parts = raw_opt.split(":", 2)
            if len(parts) != 3 or not all(part.strip() for part in parts):
                raise ClientError("--option must use 'id:label:summary' format")
            options.append({"id": parts[0].strip(), "label": parts[1].strip(), "summary": parts[2].strip()})
        payload = {
            "request_id": args.request_id or fresh_id("question"),
            "project_id": args.project, "question_id": args.id, "mode": args.mode,
            "title": args.title, "question": args.question, "options": options,
            "default_behavior": args.default_behavior, "impact": args.impact,
        }
        if args.check is not None:
            payload["check_id"] = args.check
        if args.context is not None:
            payload["context"] = args.context
        if args.recommended is not None:
            payload["recommended_option"] = args.recommended
        return client.apply("question_open", payload)
    if args.command == "question-answer":
        payload = {
            "request_id": args.request_id or fresh_id("answer"),
            "project_id": args.project, "question_id": args.id,
            "status": args.status, "answer": args.answer,
        }
        if args.select is not None:
            payload["selected_option"] = args.select
        if args.decided_by is not None:
            payload["decided_by"] = args.decided_by
        if args.reference is not None:
            payload["reference"] = args.reference
        return client.apply("question_answer", payload)
    if args.command == "history":
        if args.after < 0:
            raise ClientError("after must be non-negative")
        return client.request("GET", "/v1/history?" + urlencode({"project_id": args.project, "check_id": args.check, "after": args.after}))
    if args.command == "export":
        snap = client.progress(args.project)
        q_snap = client.questions(args.project)
        return export_snapshot(snap, args.out, questions_snapshot=q_snap if isinstance(q_snap, dict) else None)
    if args.command == "evidence-add":
        raw = read_limited(args.file, EVIDENCE_LIMIT)
        payload = assignment_payload(args)
        payload.update({"evidence_id": args.id, "kind": args.kind,
                        "name": args.name or Path(args.file).name,
                        "content_base64": base64.b64encode(raw).decode("ascii")})
        return client.apply("evidence", payload)
    if args.command == "command-register":
        from execution_contract import RunContractError, validate_manifest
        registry = decode_json(read_limited(args.registry, REQUEST_LIMIT))
        if (not isinstance(registry, dict) or set(registry) != {"schema_version", "commands"}
                or type(registry["schema_version"]) is not int or registry["schema_version"] != 1
                or not isinstance(registry["commands"], list)):
            raise ClientError("Registry must contain schema_version=1 and a commands array")
        project = slug(args.project, "project_id")
        command_id = slug(args.command_id, "command_id")
        revision = slug(args.command_revision, "command_revision")
        matches, seen = [], set()
        fields = {"project_id", "command_id", "command_revision", "runner_principal_id", "manifest"}
        for entry in registry["commands"]:
            if not isinstance(entry, dict) or set(entry) != fields:
                raise ClientError("Registry command has missing or unknown fields")
            normalized = {key: slug(entry[key], key) for key in fields - {"manifest"}}
            identity = tuple(normalized[key] for key in ("project_id", "command_id", "command_revision"))
            if identity in seen:
                raise ClientError("Duplicate registered command identity")
            seen.add(identity)
            try:
                normalized["manifest"] = validate_manifest(entry["manifest"])
            except RunContractError as exc:
                raise ClientError(str(exc)) from exc
            if identity == (project, command_id, revision):
                matches.append(normalized)
        if len(matches) != 1:
            raise ClientError("Exactly one matching registered command is required")
        return client.apply("command_register", dict(matches[0], request_id=args.request_id))
    if args.command in {"run-status", "run-inspect"}:
        if args.command == "run-inspect":
            payload = assignment_payload(args)
            payload.update(report_id=args.report, run_id=args.run)
            view = client.apply("run_inspect", payload)
        else:
            view = client.request("GET", "/v1/runs?" + urlencode({"project_id": args.project, "run_id": args.run}))
        if args.out:
            return save_run_logs(view, args.out)
        value = deepcopy(view)
        if value.get("result"):
            for name in ("stdout", "stderr"):
                value["result"][name].pop("content_base64", None)
        return value
    if args.command == "inspect":
        payload = assignment_payload(args)
        payload["report_id"] = args.report
        response = client.apply("inspect", payload)
        output = Path(args.out).expanduser().absolute()
        output.mkdir(parents=True, exist_ok=True)
        files = []
        for evidence in response["evidence"]:
            identifier = slug(evidence["evidence_id"], "evidence_id")
            try:
                raw = base64.b64decode(evidence["content_base64"], validate=True)
            except (ValueError, binascii.Error) as exc:
                raise ClientError("Server returned invalid evidence encoding") from exc
            if len(raw) > EVIDENCE_LIMIT or hashlib.sha256(raw).hexdigest() != evidence["sha256"]:
                raise ClientError("Evidence integrity check failed")
            destination = output / (identifier + ".artifact")
            if destination.is_symlink():
                raise ClientError("Evidence output must not be a symbolic link")
            if destination.exists():
                if read_limited(destination, EVIDENCE_LIMIT) != raw:
                    raise ClientError("Evidence output already contains different content")
            else:
                # 書き込み途中の破損ファイルが残らないよう、一時ファイルへ fsync 後に原子置換する。
                fd, temp_name = tempfile.mkstemp(prefix=".artifact-", suffix=".tmp", dir=output)
                try:
                    os.chmod(temp_name, 0o600)
                    with os.fdopen(fd, "wb") as stream:
                        stream.write(raw)
                        stream.flush()
                        os.fsync(stream.fileno())
                    os.replace(temp_name, destination)
                finally:
                    try:
                        os.unlink(temp_name)
                    except FileNotFoundError:
                        pass
            files.append({"evidence_id": identifier, "name": evidence["name"],
                          "sha256": evidence["sha256"], "path": str(destination)})
        return {"report_id": args.report, "retrieved": files,
                "notice": "Read the retrieved artifacts and compare them with the criterion before submitting a verification."}
    if args.command == "notify":
        if args.after < 0:
            raise ClientError("after must be non-negative")
        return notify(client, args.project, args.relay_data, args.to, args.after)
    if args.command == "watch":
        if not 1 <= args.interval <= 3600 or args.cycles < 0:
            raise ClientError("interval must be 1-3600 seconds and cycles must be non-negative")
        last_snapshot, last_questions, cycle, notify_after = None, None, 0, 0
        stopping = False
        sleeping = False

        class _StopWatch(BaseException):
            pass

        def _handle_stop(signum, frame):
            nonlocal stopping
            stopping = True
            if sleeping:
                raise _StopWatch()

        installed = {}
        for sig in (signal.SIGINT, getattr(signal, "SIGTERM", None)):
            if sig is not None:
                installed[sig] = signal.signal(sig, _handle_stop)
        try:
            while not stopping and (args.cycles == 0 or cycle < args.cycles):
                cycle += 1
                try:
                    fetched = client.progress(args.project)
                    fetched_q = client.questions(args.project)
                    fetched_q = fetched_q if isinstance(fetched_q, dict) else None
                except (ClientError, RelayError, OSError) as exc:
                    if last_snapshot is not None:
                        try:
                            if last_questions is not None:
                                export_snapshot(last_snapshot, args.out, state="offline", questions_snapshot=last_questions)
                            else:
                                export_snapshot(last_snapshot, args.out, state="offline")
                        except (ClientError, RelayError, OSError) as export_exc:
                            print(json.dumps({"error": str(export_exc), "sync_state": "offline_export_failed",
                                              "last_good_as_of": last_snapshot.get("as_of")}, ensure_ascii=False),
                                  file=sys.stderr, flush=True)
                    print(json.dumps({"error": str(exc), "sync_state": "offline",
                                      "last_good_as_of": (last_snapshot or {}).get("as_of")}, ensure_ascii=False),
                          file=sys.stderr, flush=True)
                else:
                    last_snapshot = fetched
                    if fetched_q is not None:
                        last_questions = fetched_q
                    try:
                        if fetched_q is not None:
                            result = export_snapshot(last_snapshot, args.out, questions_snapshot=fetched_q)
                        else:
                            result = export_snapshot(last_snapshot, args.out)
                    except (ClientError, RelayError, OSError) as exc:
                        print(json.dumps({"error": str(exc), "sync_state": "export_failed",
                                          "last_good_as_of": last_snapshot.get("as_of")}, ensure_ascii=False),
                              file=sys.stderr, flush=True)
                    else:
                        if args.relay_data:
                            try:
                                notification = notify(client, args.project, args.relay_data, args.to, after=notify_after)
                                notify_after = notification.get("next_after", notify_after)
                                result["notification"] = notification
                            except (ClientError, RelayError, OSError) as exc:
                                result["notification"] = {"delivered": False, "error": str(exc),
                                                          "notice": "Progress was fetched; ledger results remain accepted. Retry notification separately."}
                        print(json.dumps(result, ensure_ascii=False), flush=True)
                if not stopping and (args.cycles == 0 or cycle < args.cycles):
                    try:
                        sleeping = True
                        time.sleep(args.interval)
                    except _StopWatch:
                        break
                    finally:
                        sleeping = False
        except (KeyboardInterrupt, _StopWatch):
            pass
        finally:
            for sig, previous in installed.items():
                signal.signal(sig, previous)
        return None
    raise ClientError("Unknown command")


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        result = run(args)
        if result is not None:
            print(encode_json(result).decode("utf-8"), end="")
        return 0
    except (ClientError, LedgerError, RelayError, OSError, UnicodeError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="strict")
        sys.stderr.reconfigure(encoding="utf-8", errors="backslashreplace")
    raise SystemExit(main())
