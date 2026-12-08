"""Run one autonomous Ollama -> GPT rejection and repair trial on WSL."""
import argparse
import json
from pathlib import Path
import platform
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading

from checklist import Client, make_server, new_credential_file
from ledger import Ledger
from live_model_worker import model_matches, ollama
from orchestrator import Orchestrator, VERSION, load_config
from orchestrator_demo import _definition
from relay import atomic_write

TASK = ("Input bins contain [4,0,7,0,2] units. Return only a JSON object with exactly three integer "
        "fields: total_units (sum), occupied_bins (number of nonzero bins), empty_bins (number of zero bins).")


def preflight(args, result):
    result["environment"] = platform.release()
    Client(args.ollama_url, None)  # validate before recording the endpoint
    result["ollama_url"] = args.ollama_url
    result["stage"] = "ollama_preflight"
    tags = ollama(args.ollama_url, "/api/tags")
    models = tags.get("models", []) if isinstance(tags, dict) else []
    result["ollama_model_found"] = any(
        isinstance(m, dict) and model_matches(m.get("name"), args.ollama_model)
        for m in models
    )
    if not result["ollama_model_found"]:
        raise ValueError("Requested Ollama model is unavailable")
    result["stage"] = "gpt_preflight"
    exe = shutil.which(args.codex) if args.codex else shutil.which("codex.exe") or shutil.which("codex")
    if not exe:
        raise FileNotFoundError("Codex executable unavailable")
    result["codex_version"] = subprocess.check_output([exe, "--version"], stdin=subprocess.DEVNULL, text=True, timeout=15).strip()
    return str(Path(exe).absolute())


def run_trial(args, out, result):
    exe = preflight(args, result)
    result["stage"] = "setup"
    worker = str(Path(__file__).with_name("live_model_worker.py").resolve())
    work = Path(args.gpt_work_dir or out).resolve()
    if not work.is_dir():
        raise ValueError("GPT working directory must exist")
    with tempfile.TemporaryDirectory() as tmp:
        creds = Path(tmp)
        token = secrets.token_urlsafe(32)
        data = out / "ledger"
        Ledger(data).bootstrap(token)
        server = make_server(data, 0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_address[1]}"
            admin = Client(url, new_credential_file(creds / "admin", token))
            paths = {}
            for pid, role in (("coord", "coordinator"), ("ollama", "implementer"), ("gpt", "verifier")):
                tok = secrets.token_urlsafe(32)
                paths[pid] = str(new_credential_file(creds / pid, tok))
                admin.apply("principal", dict(request_id="add-" + pid, principal_id=pid,
                            role=role, projects=["live"], token=tok))
            check = _definition("inventory", "bins", "Inventory summary")
            check["expected_result"] = TASK
            admin.apply("scope", dict(request_id="scope", project_id="live", scope_revision="v1",
                        reason="Rejection and repair trial", checks=[check]))
            workers = []
            python_exe = str(Path(sys.executable).resolve())
            for pid, role, argv in (
                ("ollama", "implementer", ["--url", args.ollama_url, "--model", args.ollama_model, "--inject-first"]),
                ("gpt", "verifier", ["--codex", exe, "--model", args.gpt_model, "--gpt-work-dir", str(work)]),
            ):
                adapter = dict(principal_id=pid, token_file=paths[pid], timeout_seconds=240,
                               argv=[python_exe, worker, *argv])
                workers.append({"worker_id": pid, role: adapter})
            config = creds / "config.json"
            config.write_text(json.dumps(dict(schema_version=1, mode="cross_review", project_id="live",
                              url=url, batch_limit=1, coordinator_token_file=paths["coord"], workers=workers)))
            engine = Orchestrator(load_config(config), creds / "state")
            for role, status, count in (("implementer", "review_pending", 0), ("verifier", "changes_requested", 0),
                                        ("implementer", "review_pending", 0), ("verifier", "verified", 1)):
                result["stage"] = role
                cycle = engine.run_cycle(max_tasks=1)
                snapshot = admin.progress("live")
                row = snapshot["checks"][0]
                report = row["self_report"]
                verdict = row["secondary_check"]
                step = dict(actions=cycle["actions"], status=row["display_status"],
                            verified=snapshot["summary"]["verified"], denominator=snapshot["summary"]["denominator"],
                            report_id=report["report_id"], artifacts=report.get("artifacts", []))
                result["steps"].append(step)
                if cycle["errors"] or not cycle["actions"] or cycle["actions"][0]["role"] != role:
                    raise RuntimeError("Dispatch failed")
                if role == "verifier":
                    step.update(result=verdict["result"], findings=verdict["findings"],
                                observed=json.loads(verdict["observed_result"]),
                                receipt=verdict["inspection_receipt_id"], reviewed_report=verdict["report_id"])
                    expected = {"total_units": 13 if count else 12, "occupied_bins": 3, "empty_bins": 2}
                    if (not step["receipt"] or step["reviewed_report"] != step["report_id"]
                            or step["observed"] != expected or any(type(v) is not int for v in step["observed"].values())
                            or step["result"] != ("pass" if count else "fail")):
                        raise ValueError("Unexpected review evidence")
                if (step["status"], step["verified"], step["denominator"]) != (status, count, 1):
                    raise ValueError("Unexpected ledger transition")
            first, last = result["steps"][1::2]
            if (first["report_id"] == last["report_id"] or first["receipt"] == last["receipt"]
                    or first["artifacts"][0]["sha256"] == last["artifacts"][0]["sha256"]):
                raise ValueError("Expected two distinct inspected submissions")
            result["complete"] = snapshot["summary"]["complete"]
            result["stage"] = "complete"
        finally:
            server.shutdown()
            server.server_close()
            thread.join()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True)
    parser.add_argument("--ollama-url", default="http://127.0.0.1:11434")
    parser.add_argument("--ollama-model", default="qwen3:4b")
    parser.add_argument("--gpt-model", required=True)
    parser.add_argument("--codex")
    parser.add_argument("--gpt-work-dir", help="Existing Windows-accessible temporary-work parent for codex.exe")
    args = parser.parse_args()
    out = Path(args.out).resolve()
    out.mkdir(mode=0o700, parents=True, exist_ok=False)
    result = dict(runtime_version=VERSION, ollama_model=args.ollama_model, gpt_model=args.gpt_model,
                  manual_relay=False, injected_first_total=12, complete=False, steps=[])
    try:
        run_trial(args, out, result)
    except Exception as exc:
        result["error_kind"] = type(exc).__name__
        print("Trial failed:", type(exc).__name__, file=sys.stderr)
    atomic_write(out / "report.json", json.dumps(result, indent=2, ensure_ascii=False).encode())
    print(out / "report.json")
    return 0 if result["complete"] else 1


if __name__ == "__main__":
    sys.exit(main())
