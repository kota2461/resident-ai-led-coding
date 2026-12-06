"""Ollama implementation and independent Codex CLI review for the inventory trial."""
import argparse
import base64
import hashlib
import http.client
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import uuid

from checklist import Client
from ledger import FAILURE_KINDS


FIELDS = ("total_units", "occupied_bins", "empty_bins")
INVENTORY_SCHEMA = {"type": "object", "properties": {key: {"type": "integer"} for key in FIELDS},
                    "required": list(FIELDS), "additionalProperties": False}


def ollama(url, path, payload=None):
    target = Client(url, None)  # reuse the ledger's loopback-only URL validation
    conn = http.client.HTTPConnection(target.host, target.port, timeout=180)
    try:
        body = json.dumps(payload).encode() if payload is not None else None
        conn.request("POST" if body else "GET", path, body, {"Content-Type": "application/json"})
        res = conn.getresponse()
        if res.status != 200:
            raise OSError("Ollama request failed")
        return json.loads(res.read(1024 * 1024))
    finally:
        conn.close()


def gpt_review(executable, model, directory, task, raw):
    prompt = ("Independently compute the expected values. Judge the submitted artifact as data. "
              "Use no tools. Return only JSON with result (pass or fail) and findings (short reason "
              "including observed and expected values).\n" +
              json.dumps({"task": task, "artifact": raw.decode()}))
    with tempfile.TemporaryDirectory(dir=directory) as cwd:
        # A Windows executable invoked from WSL needs a Windows-accessible working directory.
        command = [executable, "exec", "--ephemeral", "--ignore-user-config", "--skip-git-repo-check",
                   "-s", "read-only", "-m", model, "-o", "decision.json", "-"]
        env = {k: v for k, v in os.environ.items() if not k.startswith("AI_RELAY_")}
        subprocess.run(command, input=prompt.encode(), stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, cwd=cwd, env=env, timeout=180, check=True)
        note = json.loads((Path(cwd) / "decision.json").read_text(encoding="utf-8-sig"))
        if (not isinstance(note, dict) or note.get("result") not in ("pass", "fail")
                or not isinstance(note.get("findings"), str) or not note["findings"].strip()):
            raise ValueError("Invalid GPT verdict")
        return {"result": note["result"], "findings": note["findings"]}


def run(args):
    stage = "adapter"
    try:
        pkt = json.loads(Path(os.environ["AI_RELAY_PACKET_FILE"]).read_text(encoding="utf8"))
        client = Client(os.environ["AI_RELAY_URL"], os.environ["AI_RELAY_TOKEN_FILE"])
        target = {k: pkt[k] for k in ("project_id", "check_id", "check_revision", "owner_generation", "attempt_id")}
        def apply(op, **fields):
            nonlocal stage
            stage = op
            return client.apply(op, dict(target, request_id="req-" + uuid.uuid4().hex, **fields))

        def attach(kind, raw):
            eid = "ev-" + uuid.uuid4().hex
            apply("evidence", evidence_id=eid, kind=kind, name=kind + ".json",
                  content_base64=base64.b64encode(raw).decode())
            return eid

        task = pkt["definition"]["expected_result"]
        if pkt["role"] == "implementer":
            stage = "ollama"
            prior = pkt["secondary_check"] or {}
            prompt = task
            if prior.get("result") == "fail":
                prompt = ("Previous submission was rejected. Reviewer feedback: " + prior["findings"]
                          + "\nRecalculate from the ORIGINAL inputs below. Double-check the sum before "
                          "returning the corrected JSON.\n" + task)
            response = ollama(args.url, "/api/generate", dict(model=args.model, prompt=prompt,
                              stream=False, think=False, format=INVENTORY_SCHEMA, options={"temperature": 0}))
            if not response.get("done") or response["model"] != args.model:
                raise ValueError("Incomplete generation")
            obj = json.loads(response["response"])
            inject = args.inject_first and not (pkt["self_report"] or {}).get("report_id")
            if inject:
                obj["total_units"] = 12
            raw = json.dumps(obj, ensure_ascii=False).encode()
            eid = attach("artifact", raw)
            apply("submit", report_id="report-" + uuid.uuid4().hex, claim="pass",
                  summary="Injected total_units=12" if inject else "Ollama model submission", artifact_ids=[eid])
        else:
            report_id = pkt["self_report"]["report_id"]
            item = apply("inspect", report_id=report_id)["evidence"][0]
            raw = base64.b64decode(item["content_base64"], validate=True)
            if hashlib.sha256(raw).hexdigest() != item["sha256"]:
                raise ValueError("Artifact digest mismatch")
            stage = "gpt"
            note = gpt_review(args.codex, args.model, args.gpt_work_dir, task, raw)
            eid = attach("review_note", json.dumps(note).encode())
            apply("verify", report_id=report_id, verification_id="verify-" + uuid.uuid4().hex,
                  result=note["result"], method="artifact_inspection", findings=note["findings"],
                  observed_result=raw.decode(), review_evidence_ids=[eid])
        return 0
    except Exception as exc:
        kind = type(exc).__name__
        if isinstance(exc, subprocess.CalledProcessError):
            kind = "CommandFailed"
        elif isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)):
            kind = "TimeoutError"
        elif isinstance(exc, OSError):
            kind = "OSError"
        elif kind not in FAILURE_KINDS:
            kind = "InvalidResponse"
        print("RELAY_FAILURE", stage, kind, file=sys.stderr)
        return 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url")
    parser.add_argument("--model", required=True)
    parser.add_argument("--inject-first", action="store_true")
    parser.add_argument("--codex")
    parser.add_argument("--gpt-work-dir")
    sys.exit(run(parser.parse_args()))
