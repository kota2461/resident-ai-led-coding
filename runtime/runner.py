#!/usr/bin/env python3
"""Execute one registered verification run through the authenticated ledger API.

The runner is a trusted local service component, not an OS sandbox. v0.3 supports
POSIX (including Linux/WSL); native Windows is rejected before any child starts.
"""

from __future__ import annotations

import argparse
import base64
import binascii
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import platform
import selectors
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlencode
import uuid

from checklist import Client, ClientError
from execution_contract import (RunContractError, identifier, input_path,
                                manifest_digest, validate_manifest)


VERSION = "0.5.1"
MAX_INPUT_BYTES = 1024 * 1024
MAX_PIN_BYTES = 256 * 1024 * 1024
STATE_LIMIT = 2 * 1024 * 1024


class RunnerError(Exception):
    pass


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def _pairs(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise RunnerError("JSON contains a duplicate key")
        value[key] = item
    return value


def _load_json(path, limit):
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise RunnerError("Runner configuration/state must be a regular file")
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise RunnerError("Runner configuration/state exceeds its size limit")
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs,
                          parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise RunnerError("Runner configuration/state is not valid finite JSON") from exc


def load_registry(path):
    """Return immutable registration descriptors keyed by project/command/version."""
    data = _load_json(Path(path).expanduser(), 1024 * 1024)
    if (not isinstance(data, dict) or set(data) != {"schema_version", "commands"} or
            type(data["schema_version"]) is not int or data["schema_version"] != 1 or
            not isinstance(data["commands"], list) or not 1 <= len(data["commands"]) <= 128):
        raise RunnerError("Registry must have schema_version 1 and 1-128 commands")
    result = {}
    fields = {"project_id", "command_id", "command_revision", "runner_principal_id", "manifest"}
    for item in data["commands"]:
        if not isinstance(item, dict) or set(item) != fields:
            raise RunnerError("Registry command has undocumented or missing fields")
        entry = {key: identifier(item[key], key) for key in fields - {"manifest"}}
        entry["manifest"] = validate_manifest(item["manifest"])
        key = tuple(entry[field] for field in ("project_id", "command_id", "command_revision"))
        if key in result:
            raise RunnerError("Registry contains duplicate command revisions")
        result[key] = entry
    return result


def _sync_dir(path):
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _save_state(path, state):
    raw = _canonical(state)
    if len(raw) > STATE_LIMIT:
        raise RunnerError("Runner state exceeds its size limit")
    fd, temporary = tempfile.mkstemp(prefix="state-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        _sync_dir(path.parent)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


@contextmanager
def _run_lock(state_dir, project, run_id):
    if os.name != "posix":
        raise RunnerError("This runner requires Linux/WSL or another POSIX system; no command was started")
    import fcntl
    state_dir = Path(state_dir).expanduser().resolve()
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    key = hashlib.sha256((project + "\0" + run_id).encode("ascii")).hexdigest()
    directory = state_dir / key
    directory.mkdir(mode=0o700, exist_ok=True)
    if directory.is_symlink() or not directory.is_dir():
        raise RunnerError("Runner state directory is invalid")
    fd = os.open(directory / "lock", os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise RunnerError("Runner lock is not a regular file")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RunnerError("This run is already being handled by another runner process") from exc
        yield directory / "state.json"
    finally:
        os.close(fd)


def _sha256_file(path, expected_size=None):
    digest = hashlib.sha256()
    # A finished command may have replaced an input with a FIFO/device. Opening
    # it in blocking mode before fstat would escape the process time limit.
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
    if expected_size is not None:
        flags |= getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        metadata = os.fstat(stream.fileno())
        if not stat.S_ISREG(metadata.st_mode):
            raise RunnerError("A pinned/input file is not a regular file")
        size = metadata.st_size
        limit = MAX_PIN_BYTES if expected_size is None else MAX_INPUT_BYTES
        if size > limit or (expected_size is not None and size != expected_size):
            raise RunnerError("A pinned/input file does not have an acceptable fixed size")
        # Read no more than the observed/expected size plus one byte. A file that
        # keeps growing must not turn post-run integrity checking into a hang.
        remaining = size
        while remaining:
            chunk = stream.read(min(1024 * 1024, remaining))
            if not chunk:
                raise RunnerError("A pinned/input file changed size during hashing")
            digest.update(chunk)
            remaining -= len(chunk)
        if stream.read(1) or os.fstat(stream.fileno()).st_size != size:
            raise RunnerError("A pinned/input file changed size during hashing")
    return digest.hexdigest()


def _pins_match(manifest):
    try:
        return (all(os.path.isabs(pin["path"]) for pin in manifest["pinned_files"]) and
                all(_sha256_file(pin["path"]) == pin["sha256"] for pin in manifest["pinned_files"]))
    except (OSError, RunnerError):
        return False


def _decode_inputs(inputs, manifest, bindings):
    if not isinstance(inputs, list) or len(inputs) != len(manifest["input_paths"]):
        raise RunnerError("Claim does not contain the registered input set")
    result = {}
    evidence_ids = set()
    for item in inputs:
        if not isinstance(item, dict):
            raise RunnerError("Claim input is invalid")
        path = input_path(item.get("path"))
        if path in result or path not in manifest["input_paths"]:
            raise RunnerError("Claim input paths do not match the registration")
        evidence_id = identifier(item.get("evidence_id"), "evidence_id")
        if evidence_id in evidence_ids or bindings.get(path) != evidence_id:
            raise RunnerError("Claim input identity does not match the immutable request")
        evidence_ids.add(evidence_id)
        encoded = item.get("content_base64")
        if not isinstance(encoded, str) or len(encoded) > 4 * ((MAX_INPUT_BYTES + 2) // 3):
            raise RunnerError("Claim input exceeds its size limit")
        try:
            raw = base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise RunnerError("Claim input has invalid base64") from exc
        if (type(item.get("size")) is not int or item["size"] != len(raw) or len(raw) > MAX_INPUT_BYTES or
                hashlib.sha256(raw).hexdigest() != item.get("sha256")):
            raise RunnerError("Claim input failed its content/hash check")
        result[path] = {"content": raw, "sha256": item["sha256"], "evidence_id": evidence_id}
    return result


def _inputs_match(directory, inputs):
    try:
        for relative, item in inputs.items():
            path = directory
            for part in relative.split("/"):
                path = path / part
                if path.is_symlink():
                    return False
            if _sha256_file(path, expected_size=len(item["content"])) != item["sha256"]:
                return False
        return True
    except (OSError, RunnerError):
        return False


def _environment():
    return {"os": platform.system(), "python": platform.python_version(), "runner_version": VERSION}


def _empty_result(outcome, error, started_at=None):
    return {"outcome": outcome, "exit_code": None, "started_at": started_at,
            "finished_at": _now(), "duration_ms": 0, "environment": _environment(),
            "stdout_base64": "", "stderr_base64": "", "stdout_bytes": 0, "stderr_bytes": 0,
            "stdout_truncated": False, "stderr_truncated": False,
            "inputs_unchanged": False, "error": error}


def _kill_group(pid, sig):
    try:
        os.killpg(pid, sig)
    except ProcessLookupError:
        pass


def _cleanup_tempdir(path):
    """子プロセスが権限を絞ったディレクトリでも結果記録を妨げず後始末する。"""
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


def _execute(manifest, inputs, before_launch, after_launch):
    """Return only supervisor-observed fields; never grant verification itself."""
    if os.name != "posix":
        raise RunnerError("This runner requires Linux/WSL; no command was started")
    if not _pins_match(manifest):
        return _empty_result("runner_error", "Registered executable or pinned file changed or is unavailable")
    work = tempfile.mkdtemp(prefix="relay-input-")
    temp = tempfile.mkdtemp(prefix="relay-temp-")
    try:
        directory = Path(work)
        for relative, item in inputs.items():
            destination = directory.joinpath(*relative.split("/"))
            destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with destination.open("xb") as stream:
                stream.write(item["content"])
            destination.chmod(0o444)
        if not _inputs_match(directory, inputs):
            return _empty_result("runner_error", "Staged inputs did not match their immutable hashes")
        # No inherited API tokens, shell setup, Python import paths or proxy config.
        # This does not prevent same-user filesystem/process access by untrusted code.
        env = {"PATH": os.defpath, "HOME": temp, "TMPDIR": temp, "TMP": temp, "TEMP": temp,
               "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
        if not before_launch():
            return _empty_result("runner_error", "Run became stale before launch; no command was started")
        start = time.monotonic()
        started_at = _now()
        try:
            process = subprocess.Popen(manifest["argv"], cwd=directory, env=env,
                                       stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE, shell=False, close_fds=True,
                                       start_new_session=True)
        except OSError:
            result = _empty_result("start_failed", "The registered process could not be started")
            result["inputs_unchanged"] = _inputs_match(directory, inputs)
            result["duration_ms"] = int((time.monotonic() - start) * 1000)
            return result
        try:
            after_launch(process.pid, started_at)
        except BaseException:
            _kill_group(process.pid, signal.SIGKILL)
            process.wait(timeout=3)
            process.stdout.close()
            process.stderr.close()
            raise

        captured = {"stdout": bytearray(), "stderr": bytearray()}
        totals = {"stdout": 0, "stderr": 0}
        limit = manifest["max_output_bytes"]
        outcome, error, stopping, killed = None, "", None, False
        deadline = start + manifest["timeout_seconds"]
        streams = selectors.DefaultSelector()
        try:
            for name in ("stdout", "stderr"):
                stream = getattr(process, name)
                os.set_blocking(stream.fileno(), False)
                streams.register(stream, selectors.EVENT_READ, name)
            while streams.get_map() or process.poll() is None:
                now = time.monotonic()
                if stopping is None and now >= deadline:
                    outcome, error, stopping = "timed_out", "The registered time limit was exceeded", now
                    _kill_group(process.pid, signal.SIGTERM)
                if stopping is not None and not killed and now - stopping >= 0.2:
                    _kill_group(process.pid, signal.SIGKILL)
                    killed = True
                if stopping is not None and now - stopping > 2:
                    # A deliberately detached descendant can keep a pipe open.
                    # We cannot promise containment without an OS sandbox.
                    error += "; process-group cleanup did not close every pipe"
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
                    name = key.data
                    totals[name] += len(chunk)
                    room = max(0, limit - len(captured[name]))
                    captured[name].extend(chunk[:room])
                    if totals[name] > limit and stopping is None:
                        outcome, error, stopping = "output_limit", "The registered output limit was exceeded", time.monotonic()
                        _kill_group(process.pid, signal.SIGTERM)
            if process.poll() is None:
                _kill_group(process.pid, signal.SIGKILL)
            exit_code = process.wait(timeout=3)
            # Normal exit with a surviving in-group descendant is not a complete
            # successful run. Reap the leader before probing the remaining group.
            remaining_group = False
            try:
                os.killpg(process.pid, 0)
                remaining_group = True
            except ProcessLookupError:
                pass
            if remaining_group:
                _kill_group(process.pid, signal.SIGKILL)
                if outcome is None:
                    outcome, error = "runner_error", "The command left a process-group descendant running"
        except BaseException:
            _kill_group(process.pid, signal.SIGKILL)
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
        unchanged = _inputs_match(directory, inputs)
        pins_unchanged = _pins_match(manifest)
        if outcome is None:
            if not unchanged:
                outcome, error = "input_changed", "The command changed or replaced a registered input"
            elif not pins_unchanged:
                outcome, error = "runner_error", "A pinned command file changed during execution"
            else:
                outcome = "passed" if exit_code == 0 else "failed"
        # NTP や WSL2 の時刻補正による壁時計の巻き戻りで run_finish が永続拒否されるのを防ぐ。
        finished_at = max(started_at, _now())
        result = {"outcome": outcome, "exit_code": exit_code, "started_at": started_at,
                  "finished_at": finished_at, "duration_ms": int((time.monotonic() - start) * 1000),
                  "environment": _environment(), "inputs_unchanged": unchanged, "error": error}
        for name in ("stdout", "stderr"):
            result[name + "_base64"] = base64.b64encode(captured[name]).decode("ascii")
            result[name + "_bytes"] = totals[name]
            result[name + "_truncated"] = totals[name] > len(captured[name])
        return result
    finally:
        _cleanup_tempdir(work)
        _cleanup_tempdir(temp)


def _remote_run(client, project, run_id):
    remote = client.request("GET", "/v1/runs?" + urlencode({"project_id": project, "run_id": run_id}))
    if not isinstance(remote, dict) or not isinstance(remote.get("request"), dict):
        raise RunnerError("Ledger run response does not match the documented contract")
    request = remote["request"]
    if (remote.get("run_id") != run_id or request.get("project_id") != project or
            request.get("run_id") != run_id):
        raise RunnerError("Ledger returned a different execution identity")
    return remote


def _summary(remote):
    result = remote.get("result")
    if not isinstance(result, dict):
        raise RunnerError("The ledger did not confirm a completed run")
    return {"run_id": remote["run_id"], "outcome": result["outcome"],
            "exit_code": result["exit_code"], "current": remote.get("current", False),
            "stale_reasons": remote.get("stale_reasons", []),
            "stdout": {key: value for key, value in result["stdout"].items() if key != "content_base64"},
            "stderr": {key: value for key, value in result["stderr"].items() if key != "content_base64"},
            "verification_created": False}


def _check_confirmed(result, payload):
    for key in ("run_id", "claim_id", "outcome", "exit_code"):
        if result.get(key) != payload[key]:
            raise RunnerError("Stored run result differs from the durable local result")
    for name in ("stdout", "stderr"):
        raw = base64.b64decode(payload[name + "_base64"], validate=True)
        log = result.get(name, {})
        if (log.get("sha256") != hashlib.sha256(raw).hexdigest() or log.get("size") != len(raw) or
                log.get("total_bytes") != payload[name + "_bytes"] or
                log.get("truncated") != payload[name + "_truncated"]):
            raise RunnerError("Stored run log differs from the durable local result")


def _send_finished(client, state_path, state, project, run_id):
    client.apply("run_finish", state["finish_payload"])
    remote = _remote_run(client, project, run_id)
    if remote.get("result") is None:
        raise RunnerError("The ledger did not retain the submitted result; retry the same run")
    _check_confirmed(remote["result"], state["finish_payload"])
    state["phase"] = "reported"
    _save_state(state_path, state)
    return _summary(remote)


def run_once(client, registry_path, state_dir, project_id, run_id):
    """Execute or resume one run, without ever automatically re-launching it.

The client must expose request(method,path,payload=None) and apply(operation,
payload), as checklist.Client does. State storage is private, durable service
storage; removing it cannot turn an already-claimed run into fresh work.
"""
    project, run_id = identifier(project_id, "project_id"), identifier(run_id, "run_id")
    with _run_lock(state_dir, project, run_id) as state_path:
        state = _load_json(state_path, STATE_LIMIT) if state_path.exists() else None
        remote = _remote_run(client, project, run_id)
        request = remote["request"]
        fingerprint = hashlib.sha256(_canonical(request)).hexdigest()
        if state is not None and (not isinstance(state, dict) or state.get("schema_version") != 1 or
                                  state.get("request_fingerprint") != fingerprint or
                                  state.get("project_id") != project or state.get("run_id") != run_id):
            raise RunnerError("Existing runner state belongs to another request or is invalid")
        if remote.get("result") is not None:
            if state and state.get("finish_payload"):
                _check_confirmed(remote["result"], state["finish_payload"])
            return _summary(remote)
        claim = remote.get("claim")
        if claim is not None and (state is None or claim.get("claim_id") != state.get("claim_id")):
            raise RunnerError("Run is already claimed without matching durable local state; automatic re-execution is forbidden")

        def finish(result):
            state["finish_payload"] = dict(result, request_id=state["finish_request_id"], project_id=project,
                                           check_id=request["check_id"], run_id=run_id, claim_id=state["claim_id"])
            state["phase"] = "finished"
            _save_state(state_path, state)
            return _send_finished(client, state_path, state, project, run_id)

        if state and state.get("phase") in {"finished", "reported"}:
            return _send_finished(client, state_path, state, project, run_id)
        if state and state.get("phase") in {"launching", "running"}:
            result = _empty_result("indeterminate", "Runner stopped after the launch boundary; no automatic re-execution occurred",
                                   state.get("started_at"))
            return finish(result)
        if state and state.get("phase") not in {"claiming", "claimed"}:
            raise RunnerError("Runner state has an unknown phase; no command was started")
        if not remote.get("current"):
            if claim is not None:
                # A matching durable pre-launch state proves the child never started.
                return finish(_empty_result("runner_error", "Run became stale before launch; no command was started"))
            raise RunnerError("Only a current run can begin execution")
        registry = load_registry(registry_path)
        key = (project, request.get("command_id"), request.get("command_revision"))
        entry = registry.get(key)
        if (entry is None or entry["runner_principal_id"] != request.get("runner_principal_id") or
                manifest_digest(entry["manifest"]) != request.get("manifest_sha256")):
            raise RunnerError("Run does not match an immutable command in the local registry")
        manifest = entry["manifest"]
        bindings = request.get("input_bindings")
        if not isinstance(bindings, dict) or set(bindings) != set(manifest["input_paths"]):
            raise RunnerError("Requested inputs do not match the local command registration")
        if state is None:
            claim_id = "claim-" + uuid.uuid4().hex
            state = {"schema_version": 1, "phase": "claiming", "project_id": project, "run_id": run_id,
                     "request_fingerprint": fingerprint, "claim_id": claim_id,
                     "claim_request": {"request_id": "claim-request-" + uuid.uuid4().hex,
                                       "project_id": project, "check_id": request["check_id"],
                                       "run_id": run_id, "claim_id": claim_id},
                     "finish_request_id": "finish-request-" + uuid.uuid4().hex, "created_at": _now()}
            _save_state(state_path, state)
        response = client.apply("run_claim", state["claim_request"])
        if (response.get("run_id") != run_id or response.get("claim_id") != state["claim_id"] or
                response.get("runner_principal_id") != entry["runner_principal_id"] or
                manifest_digest(response.get("manifest")) != manifest_digest(manifest)):
            raise RunnerError("Claim response does not match the local execution registration")
        inputs = _decode_inputs(response.get("inputs"), manifest, bindings)
        state["phase"] = "claimed"
        _save_state(state_path, state)

        def before_launch():
            latest = _remote_run(client, project, run_id)
            if latest.get("result") is not None or (latest.get("claim") or {}).get("claim_id") != state["claim_id"]:
                raise RunnerError("The ledger no longer authorizes this claim to start a command")
            if not latest.get("current"):
                return False
            state["phase"] = "launching"
            state["launch_intent_at"] = _now()
            _save_state(state_path, state)
            return True

        def after_launch(pid, started_at):
            state["phase"] = "running"
            state["pid"] = pid
            state["started_at"] = started_at
            _save_state(state_path, state)

        result = _execute(manifest, inputs, before_launch, after_launch)
        return finish(result)


def parser():
    result = argparse.ArgumentParser(description="Execute one registered verification run on Linux/WSL")
    result.add_argument("--url", default="http://127.0.0.1:8766")
    result.add_argument("--token-file", required=True)
    result.add_argument("--registry", required=True)
    result.add_argument("--state-dir", required=True)
    result.add_argument("--project", required=True)
    result.add_argument("--run", required=True)
    return result


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        result = run_once(Client(args.url, args.token_file), args.registry, args.state_dir, args.project, args.run)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["outcome"] == "passed" else 1
    except (RunnerError, RunContractError, ClientError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    except OSError:
        print(json.dumps({"error": "Local runner storage or process operation could not be completed"}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
