#!/usr/bin/env python3
"""1〜2枠の限られたAI環境向け 非AI（決定論的）進行オーケストレーター（プロトタイプ v0.8.3）。

Python 3.10+ 標準ライブラリのみ。台帳HTTP APIを監視し、依存グラフ・質問キュー・
登録検査の実行状態を考慮して、実装担当または独立確認担当の固定CLIアダプターを
白紙のセッションかつ最小権限トークンで1件ずつ起動する。
"""

from __future__ import annotations

import argparse
import hashlib
from datetime import datetime, timezone
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import selectors
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from urllib.parse import urlencode

from checklist import VERSION, Client, ClientError
from ledger import FAILURE_KINDS, FAILURE_STAGES
from execution_contract import RunContractError, identifier
from relay import atomic_write


MODES = {"time_slice", "cross_review"}
CONFIG_LIMIT = 1024 * 1024
MAX_WORKERS = 16
MAX_OUTPUT_BYTES = 65536
RETRY_SECONDS = 30
IMPLEMENT_STATUSES = {"changes_requested", "stale", "not_started", "in_progress"}
# 進捗とみなす終端操作のみを役割別に許可する（evidence や inspect のみの途中終了は未進捗扱い）。
PROGRESS_OPERATIONS = {
    "implementer": {"submit", "question_open"},
    "verifier": {"verify", "run_request", "question_open"},
}


class OrchestratorError(Exception):
    """オーケストレーター設定・実行境界のエラー。"""


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _pairs(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise OrchestratorError("JSON contains a duplicate key")
        value[key] = item
    return value


def _load_json(path, limit):
    target = Path(path).expanduser()
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(target, flags)
    except OSError as exc:
        raise OrchestratorError(f"Cannot open JSON file: {target}") from exc
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise OrchestratorError("Configuration/state must be a regular file")
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise OrchestratorError("Configuration/state exceeds its size limit")
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs,
                          parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise OrchestratorError("Configuration/state is not valid finite JSON") from exc


def _absolute_executable(value):
    if not isinstance(value, str) or not value or "\0" in value or "\n" in value or "\r" in value:
        raise OrchestratorError("argv[0] must be a valid absolute executable path")
    if value.startswith(("//", "\\\\")) or not (
            PurePosixPath(value).is_absolute() or PureWindowsPath(value).is_absolute()):
        raise OrchestratorError("argv[0] must be an absolute local executable path")
    if PureWindowsPath(value).suffix.lower() in {".bat", ".cmd"}:
        raise OrchestratorError("Batch files are not supported as direct worker executables")
    return value


def _validate_role_adapter(value, role_name):
    required = {"principal_id", "token_file", "argv", "timeout_seconds"}
    if not isinstance(value, dict) or set(value) != required:
        raise OrchestratorError(f"{role_name} adapter must contain exactly {sorted(required)}")
    principal_id = identifier(value["principal_id"], f"{role_name}.principal_id")
    token_file = value["token_file"]
    if not isinstance(token_file, str) or not token_file.strip():
        raise OrchestratorError(f"{role_name}.token_file must be a non-empty path string")
    argv = value["argv"]
    if not isinstance(argv, list) or not 1 <= len(argv) <= 128:
        raise OrchestratorError(f"{role_name}.argv must contain 1-128 fixed string arguments")
    if any(not isinstance(arg, str) or "\0" in arg for arg in argv):
        raise OrchestratorError(f"{role_name}.argv contains invalid arguments")
    _absolute_executable(argv[0])
    timeout = value["timeout_seconds"]
    if type(timeout) is not int or not 1 <= timeout <= 7200:
        raise OrchestratorError(f"{role_name}.timeout_seconds must be an integer from 1 to 7200")
    return {
        "principal_id": principal_id,
        "token_file": str(Path(token_file).expanduser().resolve()),
        "argv": list(argv),
        "timeout_seconds": timeout,
    }


def load_config(path):
    """固定アダプター設定ファイルを厳格検証して正規化する。"""
    data = _load_json(path, CONFIG_LIMIT)
    required = {"schema_version", "project_id", "url", "mode", "batch_limit",
                "coordinator_token_file", "workers"}
    if not isinstance(data, dict) or set(data) != required:
        raise OrchestratorError(f"Config must contain exactly {sorted(required)}")
    if type(data["schema_version"]) is not int or data["schema_version"] != 1:
        raise OrchestratorError("Config schema_version must be 1")
    project_id = identifier(data["project_id"], "project_id")
    mode = data["mode"]
    if mode not in MODES:
        raise OrchestratorError("Config mode must be 'time_slice' or 'cross_review'")
    batch_limit = data["batch_limit"]
    if type(batch_limit) is not int or not 1 <= batch_limit <= 100:
        raise OrchestratorError("Config batch_limit must be an integer from 1 to 100")
    coord_token = data["coordinator_token_file"]
    if not isinstance(coord_token, str) or not coord_token.strip():
        raise OrchestratorError("coordinator_token_file must be a non-empty path")
    coord_token_resolved = str(Path(coord_token).expanduser().resolve())
    # URL のローカルホスト制約は既存 Client に委ねて検証する。
    Client(data["url"], coord_token_resolved)

    raw_workers = data["workers"]
    if not isinstance(raw_workers, list) or not 1 <= len(raw_workers) <= MAX_WORKERS:
        raise OrchestratorError(f"Config workers must contain 1-{MAX_WORKERS} entries")
    workers = []
    seen_worker_ids = set()
    seen_principals = set()
    has_implementer = False
    has_verifier = False
    for raw in raw_workers:
        if not isinstance(raw, dict) or "worker_id" not in raw:
            raise OrchestratorError("Each worker entry must be an object with worker_id")
        unknown = set(raw) - {"worker_id", "implementer", "verifier"}
        if unknown:
            raise OrchestratorError("Worker entry contains unknown fields")
        worker_id = identifier(raw["worker_id"], "worker_id")
        if worker_id in seen_worker_ids:
            raise OrchestratorError("Duplicate worker_id in config")
        seen_worker_ids.add(worker_id)
        entry = {"worker_id": worker_id, "implementer": None, "verifier": None}
        for role in ("implementer", "verifier"):
            if role in raw and raw[role] is not None:
                adapter = _validate_role_adapter(raw[role], f"{worker_id}.{role}")
                if adapter["token_file"] == coord_token_resolved:
                    raise OrchestratorError("Worker token_file must not reuse coordinator_token_file")
                if adapter["principal_id"] in seen_principals:
                    raise OrchestratorError("Each role adapter must use a distinct principal_id")
                seen_principals.add(adapter["principal_id"])
                entry[role] = adapter
                if role == "implementer":
                    has_implementer = True
                else:
                    has_verifier = True
        if entry["implementer"] is None and entry["verifier"] is None:
            raise OrchestratorError(f"Worker {worker_id} must define implementer and/or verifier")
        workers.append(entry)
    if not has_implementer and not has_verifier:
        raise OrchestratorError("Config must define at least one implementer or verifier adapter")
    return {
        "schema_version": 1,
        "project_id": project_id,
        "url": data["url"],
        "mode": mode,
        "batch_limit": batch_limit,
        "coordinator_token_file": coord_token_resolved,
        "workers": workers,
    }


def _downstream_weights(checks):
    """各 check_id に推移的に依存している下流チェック数を返す。"""
    dependents = {row["check_id"]: set() for row in checks}
    for row in checks:
        cid = row["check_id"]
        for dep in row.get("dependencies", []):
            if dep in dependents:
                dependents[dep].add(cid)

    weights = {}
    for cid in dependents:
        visited = set()
        stack = list(dependents[cid])
        while stack:
            current = stack.pop()
            if current in visited:
                continue
            visited.add(current)
            stack.extend(dependents.get(current, ()))
        weights[cid] = len(visited)
    return weights


def _is_hard_blocked(row):
    """明示ブロッカー・依存未達・blocking ユーザー質問のいずれかで停止中か判定する。"""
    if row.get("blockers") or row.get("dependency_blockers"):
        return True
    if "user_question_blocking" in row.get("tags", []):
        return True
    return False


def _classify_check(row):
    """1チェックの現行状態から次に必要な役割（implementer / verifier / None）を導出する。"""
    if _is_hard_blocked(row):
        return None, "blocked"
    status = row.get("display_status")
    tags = row.get("tags", [])
    execution = row.get("execution") or {}
    exec_state = execution.get("state") if execution.get("current") else "not_requested"

    # 登録検査が実行中・キュー待ちの間は確認担当 AI を起動せず runner の完了を待つ。
    if row.get("method") == "independent_rerun" and exec_state in {"queued", "running"}:
        return None, "waiting_for_runner"

    # 登録検査が失敗・タイムアウト等で終了し、まだ二次判定がない場合は確認担当が差し戻し判定を行う。
    if status == "blocked" and any(tag.startswith("execution_") for tag in tags):
        return "verifier", "verify_failed_execution"

    if status == "review_pending":
        if row.get("method") == "independent_rerun" and exec_state == "not_requested":
            return "verifier", "request_run"
        return "verifier", "verify"

    if status in IMPLEMENT_STATUSES:
        return "implementer", status

    return None, "idle"


def _cleanup_tempdir(path):
    """子プロセスが権限を変更した一時ディレクトリでも確実に後始末する。"""
    root = Path(path)
    if not root.exists():
        return
    try:
        os.chmod(root, 0o700)
    except OSError:
        pass
    for current, dirs, files in os.walk(root, topdown=True, followlinks=False):
        current_path = Path(current)
        for name in dirs:
            target = current_path / name
            if not target.is_symlink():
                try:
                    os.chmod(target, 0o700)
                except OSError:
                    pass
        for name in files:
            target = current_path / name
            if not target.is_symlink():
                try:
                    os.chmod(target, 0o600)
                except OSError:
                    pass
    shutil.rmtree(root, ignore_errors=True)


def _kill_process(process, sig):
    try:
        if os.name == "posix":
            os.killpg(process.pid, sig)
        else:
            if sig == signal.SIGTERM:
                process.terminate()
            else:
                process.kill()
    except ProcessLookupError:
        pass


def _run_adapter(adapter, packet, url):
    """固定アダプターを最小環境・白紙セッションとして 1 回起動する。"""
    work = tempfile.mkdtemp(prefix="orch-work-")
    temp = tempfile.mkdtemp(prefix="orch-temp-")
    try:
        work_path = Path(work)
        packet_path = work_path / "packet.json"
        atomic_write(packet_path, (json.dumps(packet, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
        # 親プロセスの秘密情報や coordinator トークンを一切継承しない。
        env = {
            "PATH": os.defpath,
            "HOME": temp,
            "TMPDIR": temp,
            "TMP": temp,
            "TEMP": temp,
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "utf-8",
            "AI_RELAY_URL": url,
            "AI_RELAY_TOKEN_FILE": adapter["token_file"],
            "AI_RELAY_PACKET_FILE": str(packet_path),
            "AI_RELAY_ROLE": packet["role"],
            "AI_RELAY_PROJECT": packet["project_id"],
            "AI_RELAY_CHECK_ID": packet["check_id"],
        }
        start = time.monotonic()
        popen_kwargs = {
            "cwd": work_path,
            "env": env,
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "shell": False,
            "close_fds": True,
        }
        if os.name == "posix":
            popen_kwargs["start_new_session"] = True
        try:
            process = subprocess.Popen(adapter["argv"], **popen_kwargs)
        except OSError as exc:
            return {"ok": False, "exit_code": None, "timed_out": False,
                    "duration_ms": int((time.monotonic() - start) * 1000),
                    "error": f"Worker process could not be started: {exc.strerror or type(exc).__name__}",
                    "stdout_tail": "", "stderr_tail": ""}

        captured = {"stdout": bytearray(), "stderr": bytearray()}
        timed_out = False
        stopping = None
        killed = False
        deadline = start + adapter["timeout_seconds"]
        if os.name == "posix":
            streams = selectors.DefaultSelector()
            try:
                for name in ("stdout", "stderr"):
                    stream = getattr(process, name)
                    os.set_blocking(stream.fileno(), False)
                    streams.register(stream, selectors.EVENT_READ, name)
                while streams.get_map() or process.poll() is None:
                    now = time.monotonic()
                    if stopping is None and now >= deadline:
                        timed_out = True
                        stopping = now
                        _kill_process(process, signal.SIGTERM)
                    if stopping is not None and not killed and now - stopping >= 0.5:
                        _kill_process(process, signal.SIGKILL)
                        killed = True
                    if stopping is not None and now - stopping > 3.0:
                        break
                    for key, _ in streams.select(0.05):
                        try:
                            chunk = os.read(key.fileobj.fileno(), 65536)
                        except BlockingIOError:
                            continue
                        if not chunk:
                            streams.unregister(key.fileobj)
                            key.fileobj.close()
                            continue
                        buf = captured[key.data]
                        room = max(0, MAX_OUTPUT_BYTES - len(buf))
                        if room:
                            buf.extend(chunk[:room])
                if process.poll() is None:
                    _kill_process(process, signal.SIGKILL)
                exit_code = process.wait(timeout=3)
            except BaseException:
                _kill_process(process, signal.SIGKILL)
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    pass
                raise
            finally:
                for key in list(streams.get_map().values()):
                    streams.unregister(key.fileobj)
                    key.fileobj.close()
                streams.close()
        else:
            try:
                out_raw, err_raw = process.communicate(timeout=adapter["timeout_seconds"])
                captured["stdout"].extend(out_raw[:MAX_OUTPUT_BYTES])
                captured["stderr"].extend(err_raw[:MAX_OUTPUT_BYTES])
                exit_code = process.returncode
            except subprocess.TimeoutExpired:
                timed_out = True
                process.kill()
                out_raw, err_raw = process.communicate(timeout=3)
                captured["stdout"].extend((out_raw or b"")[:MAX_OUTPUT_BYTES])
                captured["stderr"].extend((err_raw or b"")[:MAX_OUTPUT_BYTES])
                exit_code = process.returncode

        return {
            "ok": (not timed_out) and exit_code == 0,
            "exit_code": exit_code,
            "timed_out": timed_out,
            "duration_ms": int((time.monotonic() - start) * 1000),
            "error": "Worker exceeded timeout_seconds" if timed_out else ("" if exit_code == 0 else f"Worker exited with code {exit_code}"),
            "stdout_tail": captured["stdout"].decode("utf-8", errors="replace")[-1000:],
            "stderr_tail": captured["stderr"].decode("utf-8", errors="replace")[-1000:],
        }
    finally:
        _cleanup_tempdir(work)
        _cleanup_tempdir(temp)


class Orchestrator:
    """1〜2枠のワーカーを時分割またはクロスレビューで安全に回す進行エンジン。"""

    def __init__(self, config, state_dir, client=None):
        self.config = config
        self.project_id = config["project_id"]
        self.state_dir = Path(state_dir).expanduser().resolve()
        self.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.state_path = self.state_dir / "orchestrator-state.json"
        self.client = client or Client(config["url"], config["coordinator_token_file"])
        self.state = self._load_state()
        self.retry_at = {}

    def _load_state(self):
        if self.state_path.exists():
            data = _load_json(self.state_path, 65536)
            if isinstance(data, dict) and data.get("schema_version") == 1:
                return data
        return {"schema_version": 1, "phase": "implement", "phase_count": 0,
                "implement_cursor": 0, "verify_cursor": 0, "updated_at": _now()}

    def _save_state(self):
        self.state["updated_at"] = _now()
        atomic_write(self.state_path, (json.dumps(self.state, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))

    def _author_workers(self, row):
        """対象チェックの実装に関与した principal_id と対応 worker_id 集合を返す。"""
        excluded = set(row.get("contributors", []))
        impl_assign = (row.get("assignments") or {}).get("implementer")
        if impl_assign and impl_assign.get("principal_id"):
            excluded.add(impl_assign["principal_id"])
        self_report = row.get("self_report") or {}
        if self_report.get("principal_id"):
            excluded.add(self_report["principal_id"])
        author_workers = set()
        for worker in self.config["workers"]:
            impl = worker.get("implementer")
            if impl and impl["principal_id"] in excluded:
                author_workers.add(worker["worker_id"])
        return excluded, author_workers

    def _pick_worker(self, row, role):
        """役割とモード（time_slice / cross_review）に応じて最適なワーカー枠を選ぶ。"""
        workers = self.config["workers"]
        existing = (row.get("assignments") or {}).get(role)
        existing_principal = existing.get("principal_id") if existing else None

        if role == "implementer":
            candidates = [w for w in workers if w.get("implementer") is not None]
            if not candidates:
                return None, None
            if existing_principal:
                for w in candidates:
                    if w["implementer"]["principal_id"] == existing_principal:
                        return w, w["implementer"]
            if self.config["mode"] == "cross_review":
                excluded, author_slots = self._author_workers(row)
                reviewers = {w["worker_id"] for w in workers if w.get("verifier")
                             and w["verifier"]["principal_id"] not in excluded
                             and w["worker_id"] not in author_slots}
                # Keep another review-capable slot free when choosing a new author.
                candidates = [w for w in candidates if reviewers - {w["worker_id"]}] or candidates
            idx = self.state["implement_cursor"] % len(candidates)
            chosen = candidates[idx]
            return chosen, chosen["implementer"]

        # role == "verifier"
        excluded_principals, author_workers = self._author_workers(row)
        eligible = [
            w for w in workers
            if w.get("verifier") is not None and w["verifier"]["principal_id"] not in excluded_principals
        ]
        if not eligible:
            return None, None

        # 別ワーカー枠（クロスレビュー）を最優先する。
        cross = [w for w in eligible if w["worker_id"] not in author_workers]
        if self.config["mode"] == "cross_review" and not cross:
            return None, None
        pool = cross or eligible

        if existing_principal:
            for w in pool:
                if w["verifier"]["principal_id"] == existing_principal:
                    return w, w["verifier"]

        idx = self.state["verify_cursor"] % len(pool)
        chosen = pool[idx]
        return chosen, chosen["verifier"]

    def _collect_candidates(self, snapshot, waiting_workers):
        """進行可能なチェックを実装系・確認系に分類し、上流依存優先で並べる。"""
        checks = snapshot.get("checks", [])
        weights = _downstream_weights(checks)
        implement_list = []
        verify_list = []
        waiting_for_runner = []
        skipped_cooldown = 0
        now = time.monotonic()

        status_priority = {"changes_requested": 0, "stale": 1, "in_progress": 2, "not_started": 3}

        for row in checks:
            cid = row["check_id"]
            if self.retry_at.get(cid, 0) > now:
                skipped_cooldown += 1
                continue
            role, reason = _classify_check(row)
            if reason == "waiting_for_runner":
                waiting_for_runner.append(cid)
                continue
            if role is None:
                continue
            worker, adapter = self._pick_worker(row, role)
            if worker is None:
                waiting_workers.append({"check_id": cid, "role": role})
                continue
            item = {
                "check_id": cid, "role": role, "reason": reason,
                "downstream_weight": weights.get(cid, 0),
                "row": row, "worker": worker, "adapter": adapter,
            }
            if role == "implementer":
                item["sort_key"] = (-item["downstream_weight"],
                                    status_priority.get(row.get("display_status"), 9), cid)
                implement_list.append(item)
            else:
                item["sort_key"] = (-item["downstream_weight"],
                                    0 if reason == "verify_failed_execution" else 1, cid)
                verify_list.append(item)

        implement_list.sort(key=lambda x: x["sort_key"])
        verify_list.sort(key=lambda x: x["sort_key"])
        return implement_list, verify_list, waiting_for_runner, skipped_cooldown

    def _select_next(self, snapshot, waiting_workers):
        """現在モードとフェーズに従い、次に起動すべき 1 件を決定する。"""
        impl_list, verify_list, waiting_runner, skipped_cooldown = self._collect_candidates(snapshot, waiting_workers)
        mode = self.config["mode"]
        batch_limit = self.config["batch_limit"]

        if mode == "cross_review":
            # 2枠クロスレビューでは確認待ちを優先してパイプライン詰まりを防ぐ。
            if verify_list:
                return verify_list[0], waiting_runner, skipped_cooldown
            if impl_list:
                return impl_list[0], waiting_runner, skipped_cooldown
            return None, waiting_runner, skipped_cooldown

        # mode == "time_slice"（1枠向け時分割ローテーション）
        phase = self.state.get("phase", "implement")
        phase_count = self.state.get("phase_count", 0)
        if phase == "implement":
            if impl_list and (phase_count < batch_limit or not verify_list):
                return impl_list[0], waiting_runner, skipped_cooldown
            if verify_list:
                self.state["phase"] = "verify"
                self.state["phase_count"] = 0
                return verify_list[0], waiting_runner, skipped_cooldown
            if impl_list:
                self.state["phase_count"] = 0
                return impl_list[0], waiting_runner, skipped_cooldown
        else:
            if verify_list and (phase_count < batch_limit or not impl_list):
                return verify_list[0], waiting_runner, skipped_cooldown
            if impl_list:
                self.state["phase"] = "implement"
                self.state["phase_count"] = 0
                return impl_list[0], waiting_runner, skipped_cooldown
            if verify_list:
                self.state["phase_count"] = 0
                return verify_list[0], waiting_runner, skipped_cooldown
        return None, waiting_runner, skipped_cooldown

    def _ensure_assignment(self, row, role, principal_id):
        """現行の役割割当が一致していれば再利用し、未割当・別主体なら台帳へ assign する。"""
        existing = (row.get("assignments") or {}).get(role)
        if existing and existing.get("principal_id") == principal_id:
            return existing, False
        suffix = uuid.uuid4().hex
        check_key = hashlib.sha256(row["check_id"].encode("ascii")).hexdigest()
        payload = {
            "request_id": f"orch-assign-{check_key}-{role}-{suffix}",
            "project_id": self.project_id,
            "check_id": row["check_id"],
            "role": role,
            "principal_id": principal_id,
            "task_id": f"task-{check_key}-{role}-{suffix}",
            "operation_id": f"op-{check_key}-{role}",
            "attempt_id": f"attempt-{role}-{suffix}",
        }
        assigned = self.client.apply("assign", payload)
        return assigned, True

    def _build_packet(self, snapshot, candidate, assignment, questions):
        """ワーカーへ渡す白紙セッション用の作業パケットを構築する。"""
        row = candidate["row"]
        role = candidate["role"]
        execution = row.get("execution")
        registered = row.get("registered_execution")
        if execution and not execution.get("current") and registered:
            execution = dict(registered, state="not_requested", run_id=None, current=False)
        if role == "implementer":
            instructions = [
                "対象チェックの期待結果・基準版・前回指摘(secondary_check)を確認し、実装と自己検証を行う。",
                "成果物は evidence-add でアップロードし、submit で一次申告を提出する。",
                "ユーザー判断が必要な仕様未定義・権限・破壊的変更が見つかった場合は独断で進めず、question_open で質問キューへ起票して終了する。",
            ]
        else:
            instructions = [
                "独立した確認担当として、最新の提出成果物を inspect で取得して実物を照合する。",
                "method が independent_rerun の場合は、未実行なら run_request を出し、完了済みなら run-inspect で原ログを取得して確認する。",
                "所見を review_note として evidence-add し、verify で pass / fail / unverifiable / not_applicable を提出する。",
            ]
        return {
            "schema_version": 1,
            "orchestrator_version": VERSION,
            "project_id": self.project_id,
            "scope_revision": snapshot.get("scope_revision"),
            "check_id": row["check_id"],
            "check_revision": row["check_revision"],
            "role": role,
            "worker_id": candidate["worker"]["worker_id"],
            "principal_id": assignment["principal_id"],
            "owner_generation": assignment["owner_generation"],
            "attempt_id": assignment["attempt_id"],
            "task_id": assignment["task_id"],
            "operation_id": assignment["operation_id"],
            "dispatch_reason": candidate["reason"],
            "definition": {
                key: row.get(key) for key in (
                    "entity_id", "entity_label", "entity_type", "stage",
                    "requirement_id", "criterion_id", "criterion_revision",
                    "expected_result", "required", "baseline", "dependencies",
                    "method",
                )
            } | {"execution": registered},
            "self_report": row.get("self_report"),
            "secondary_check": row.get("secondary_check"),
            "execution": execution,
            "open_questions": row.get("open_questions", []),
            "resolved_questions": [
                q for q in questions.get("resolved_questions", [])
                if q.get("check_id") == row["check_id"]
            ],
            "instructions": instructions,
        }

    def _worker_progressed(self, packet, after, through):
        allowed_ops = PROGRESS_OPERATIONS.get(packet.get("role"), {"submit", "verify", "run_request", "question_open"})
        while after < through:
            query = urlencode({"project_id": self.project_id, "after": after})
            page = self.client.request("GET", "/v1/events?" + query)
            for event in page["events"]:
                if event["sequence"] > through:
                    return False
                if (event["check_id"] != packet["check_id"]
                        or event["principal_id"] != packet["principal_id"]
                        or event["operation"] not in allowed_ops):
                    continue
                if event["operation"] == "question_open":
                    return True
                data = event["data"]
                if (data.get("accepted_current", True)
                        and all(data.get(key) == packet[key]
                                for key in ("attempt_id", "owner_generation", "check_revision"))):
                    return True
            if not page["has_more"]:
                break
            next_after = page.get("next_after")
            if not isinstance(next_after, int) or next_after <= after:
                break
            after = next_after
        return False

    def _review_question(self, candidate, every, questions):
        row = candidate["row"]
        count = row.get("rejected_reports_this_revision", 0)
        if not every or candidate["reason"] != "changes_requested" or not count or count % every:
            return None
        identity = [self.project_id, row["check_id"], row["check_revision"], count]
        key = "review-" + hashlib.sha256(json.dumps(identity).encode()).hexdigest()
        if any(q["question_id"] == key for q in questions.get("resolved_questions", [])):
            return None
        return {
            "request_id": key, "question_id": key, "project_id": self.project_id,
            "check_id": row["check_id"], "mode": "blocking",
            "title": "差し戻しが続いています",
            "question": f"この版で{count}件の提出が差し戻されました。次に直す箇所と方針を指定してください。",
            "options": [{"id": "revise", "label": "指示を追加して再制作", "summary": "回答を次の担当へ渡す"}],
            "default_behavior": "この項目を保留し、独立した他の項目を進める",
            "impact": "対象チェックとその依存先",
        }

    def _revision_feedback(self, candidate, threshold):
        """次の不合格で閾値に達する確認担当と、閾値以降の再制作担当を結ぶ。"""
        row = candidate["row"]
        count = row.get("rejected_reports_this_revision", 0)
        if not threshold:
            return {}
        if candidate["role"] == "verifier" and count + 1 >= threshold:
            return {"request_revision_advice":
                    "不合格の場合のみ、findings に、未達条件・具体的な直し方・維持すべき点を簡潔に記す。"
                    "完成稿を代筆せず、元の受入条件で独立に判定する。"}
        if candidate["reason"] != "changes_requested" or count < threshold:
            return {}
        verdict = row["secondary_check"]
        if not (verdict.get("accepted_current") and verdict["result"] == "fail"
                and verdict["check_revision"] == row["check_revision"]
                and verdict["report_id"] == row["self_report"]["report_id"]):
            return {}
        findings = verdict["findings"]
        if "secondary_check.findings" in row.get("truncated_fields", []):
            # 履歴はイベントカーソルでページングする。記録番号とは異なる。
            after = 0
            while True:
                page = self.client.request("GET", row["history_ref"] + "&after=" + str(after))
                full = next((v for v in page["verifications"]
                             if v["verification_id"] == verdict["verification_id"]), None)
                if full:
                    findings = full["findings"]
                    break
                if not page["has_more"] or page["next_after"] <= after:
                    raise ClientError("Could not retrieve the source verification for revision guidance")
                after = page["next_after"]
        return {"revision_guidance": {"report_id": verdict["report_id"],
                                     "verification_id": verdict["verification_id"],
                                     "check_revision": row["check_revision"],
                                     "rejection_count": count, "findings": findings}}

    def run_cycle(self, *, max_tasks=4, dry_run=False, stop=None, review_interval=0, auto_revise_after=0):
        """1巡回（最大 max_tasks 件）を実行し、構造化レポートを返す。"""
        if auto_revise_after < 0 or (auto_revise_after and review_interval):
            raise OrchestratorError("Choose either a non-negative auto_revise_after or review_interval")
        stop = stop or (lambda: False)
        now = time.monotonic()
        self.retry_at = {cid: due for cid, due in self.retry_at.items() if due > now}
        report = {
            "project_id": self.project_id, "mode": self.config["mode"],
            "dry_run": dry_run, "status": "idle", "dispatched": 0, "errors": 0,
            "actions": [], "waiting_for_runner": [], "open_questions": [],
            "complete": False,
        }

        for _ in range(max_tasks):
            if stop():
                break
            snapshot = self.client.progress(self.project_id)
            q_view = self.client.questions(self.project_id)
            report["complete"] = bool((snapshot.get("summary") or {}).get("complete"))
            report["open_questions"] = [
                {"question_id": q["question_id"], "mode": q["mode"],
                 "check_id": q.get("check_id") or None, "title": q["title"]}
                for q in q_view.get("open_questions", [])
            ]
            if report["complete"]:
                report["status"] = "complete"
                break

            report["waiting_for_worker"] = []
            candidate, waiting_runner, skipped_cooldown = self._select_next(snapshot, report["waiting_for_worker"])
            report["waiting_for_runner"] = waiting_runner
            if candidate is None:
                if waiting_runner:
                    report["status"] = "waiting_for_runner"
                elif report["waiting_for_worker"]:
                    report["status"] = "waiting_for_worker"
                elif report["open_questions"]:
                    report["status"] = "waiting_for_user"
                elif skipped_cooldown:
                    report["status"] = "cooling_down"
                else:
                    report["status"] = "idle"
                break

            action_plan = {
                "check_id": candidate["check_id"],
                "role": candidate["role"],
                "reason": candidate["reason"],
                "worker_id": candidate["worker"]["worker_id"],
                "principal_id": candidate["adapter"]["principal_id"],
                "downstream_weight": candidate["downstream_weight"],
            }
            question = self._review_question(candidate, review_interval, q_view)
            if question and dry_run:
                report["status"] = "waiting_for_user"
                report["planned_question"] = question
                break
            if dry_run:
                report["status"] = "planned"
                report["actions"].append(action_plan)
                break

            before_seq = snapshot.get("source_sequence", 0)
            stage = "question_open" if question else "assign"
            try:
                if question:
                    self.client.apply("question_open", question)
                    report["status"] = "waiting_for_user"
                    report["open_questions"].append({k: question[k] for k in ("question_id", "mode", "check_id", "title")})
                    continue
                stage = "revision_guidance"
                feedback = self._revision_feedback(candidate, auto_revise_after)
                if "revision_guidance" in feedback:
                    action_plan["revision_source"] = feedback["revision_guidance"]["verification_id"]
                stage = "assign"
                assignment, newly_assigned = self._ensure_assignment(
                    candidate["row"], candidate["role"], candidate["adapter"]["principal_id"]
                )
            except (ClientError, OSError) as exc:
                # A timed-out write may already have committed. Re-read the ledger before retrying.
                self.retry_at[candidate["check_id"]] = time.monotonic() + RETRY_SECONDS
                report["errors"] += 1
                report["status"] = "cooling_down"
                report["actions"].append(dict(action_plan, ok=False, progressed=False,
                                              stage=stage,
                                              error=str(exc), retry_after_seconds=RETRY_SECONDS))
                continue
            if newly_assigned:
                if candidate["role"] == "implementer":
                    self.state["implement_cursor"] += 1
                else:
                    self.state["verify_cursor"] += 1
                before_seq = assignment["event_sequence"]
            packet = self._build_packet(snapshot, candidate, assignment, q_view)
            packet.update(feedback)
            exec_result = _run_adapter(candidate["adapter"], packet, self.config["url"])
            after_snapshot = self.client.progress(self.project_id)
            after_seq = after_snapshot.get("source_sequence", 0)
            progressed = self._worker_progressed(packet, before_seq, after_seq)

            action_record = dict(
                action_plan,
                owner_generation=assignment["owner_generation"],
                attempt_id=assignment["attempt_id"],
                newly_assigned=newly_assigned,
                ok=exec_result["ok"],
                exit_code=exec_result["exit_code"],
                timed_out=exec_result["timed_out"],
                duration_ms=exec_result["duration_ms"],
                progressed=progressed,
            )
            if not exec_result["ok"] or not progressed:
                self.retry_at[candidate["check_id"]] = time.monotonic() + RETRY_SECONDS
                action_record["retry_after_seconds"] = RETRY_SECONDS
                if exec_result["error"]:
                    action_record["error"] = exec_result["error"]
                elif not progressed:
                    action_record["error"] = "Worker exited 0 without recording a ledger update"
                stage = "adapter"
                kind = "TimeoutError" if exec_result["timed_out"] else "WorkerExit"
                if exec_result["ok"]:
                    kind = "NoProgress"
                else:
                    # 異常終了時のみ、許可された enum 値に一致するアダプター診断を取り込む。
                    for line in exec_result.get("stderr_tail", "").splitlines():
                        parts = line.split()
                        if (len(parts) == 3 and parts[0] == "RELAY_FAILURE"
                                and parts[1] in FAILURE_STAGES and parts[2] in FAILURE_KINDS):
                            stage, kind = parts[1:]
                diagnostic = {k: packet[k] for k in ("project_id", "check_id", "check_revision",
                                                      "attempt_id", "owner_generation", "role", "principal_id")}
                diagnostic.update(stage=stage, error_kind=kind)
                try:
                    self.client.apply("worker_failure", dict(diagnostic, request_id="failure-" + uuid.uuid4().hex))
                except (ClientError, OSError) as exc:
                    # 診断イベントの記録失敗で巡回全体やクールダウン適用を止めない。
                    action_record["failure_record_error"] = str(exc)
                action_record.update(stage=stage, error_kind=kind)
                report["errors"] += 1
            else:
                if self.config["mode"] == "time_slice":
                    self.state["phase"] = "implement" if candidate["role"] == "implementer" else "verify"
                    self.state["phase_count"] = self.state.get("phase_count", 0) + 1
            self._save_state()
            report["dispatched"] += 1
            report["actions"].append(action_record)
            report["status"] = "active"
            report["complete"] = bool((after_snapshot.get("summary") or {}).get("complete"))
            if report["complete"]:
                report["status"] = "complete"
                break

        report["phase"] = self.state.get("phase")
        return report


def parser():
    result = argparse.ArgumentParser(description=__doc__)
    result.add_argument("--config", required=True, help="Path to orchestrator-config.json")
    result.add_argument("--state-dir", required=True, help="Directory for orchestrator scheduling state")
    result.add_argument("--dry-run", action="store_true", help="Plan the next action without modifying ledger or launching workers")
    result.add_argument("--once", action="store_true", help="Run one bounded cycle then exit")
    reviews = result.add_mutually_exclusive_group()
    reviews.add_argument("--review-interval", type=int, default=0, help="Ask for guidance every N rejected submissions per check revision (0 disables)")
    reviews.add_argument("--auto-revise-after", type=int, default=0, metavar="N",
                         help="Forward the independent reviewer's revision advice after N rejected submissions (0 disables)")
    result.add_argument("--interval", type=float, default=5, help="Seconds between cycles in daemon mode (1-3600)")
    result.add_argument("--max-tasks", type=int, default=4, help="Maximum worker launches per cycle (1-50)")
    return result


def main(argv=None):
    args = parser().parse_args(argv)
    if args.review_interval < 0 or args.auto_revise_after < 0:
        print("Review thresholds must be non-negative", file=sys.stderr)
        return 2
    if not 1 <= args.interval <= 3600:
        print(json.dumps({"error": "--interval must be 1-3600 seconds"}), file=sys.stderr, flush=True)
        return 2
    if not 1 <= args.max_tasks <= 50:
        print(json.dumps({"error": "--max-tasks must be 1-50"}), file=sys.stderr, flush=True)
        return 2
    try:
        config = load_config(args.config)
        service = Orchestrator(config, args.state_dir)
    except (OrchestratorError, RunContractError, ClientError, OSError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr, flush=True)
        return 2

    stopping = False

    def _stop(signum, frame):
        nonlocal stopping
        stopping = True

    installed = {}
    for sig in (signal.SIGINT, getattr(signal, "SIGTERM", None)):
        if sig is not None:
            installed[sig] = signal.signal(sig, _stop)

    try:
        while not stopping:
            try:
                report = service.run_cycle(max_tasks=args.max_tasks, dry_run=args.dry_run, stop=lambda: stopping,
                                           review_interval=args.review_interval, auto_revise_after=args.auto_revise_after)
            except (OrchestratorError, ClientError, OSError) as exc:
                print(json.dumps({"error": str(exc), "status": "error"}, ensure_ascii=False), file=sys.stderr, flush=True)
                if args.once or args.dry_run:
                    return 2
            else:
                print(json.dumps(report, ensure_ascii=False), flush=True)
                if args.once or args.dry_run or report["complete"]:
                    return 2 if report["errors"] else 0
            deadline = time.monotonic() + args.interval
            while not stopping:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(remaining, 0.5))
    finally:
        for sig, previous in installed.items():
            signal.signal(sig, previous)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
