#!/usr/bin/env python3
"""Write a local, pinned registry for the bundled JSON verification example."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import sys

from execution_contract import validate_manifest
from relay import slug


def example_entry(project="execution-example", runner="runner-service"):
    executable = Path(sys.executable).resolve()
    checker = Path(__file__).resolve().parent / "examples" / "check_json.py"
    manifest = validate_manifest({
        "argv": [str(executable), "-I", "-B", str(checker), "input/result.json"],
        "input_paths": ["input/result.json"],
        "pinned_files": [{"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
                         for path in (executable, checker)],
        "timeout_seconds": 10, "max_output_bytes": 65536,
    })
    return {"project_id": slug(project, "project_id"), "command_id": "check-json", "command_revision": "v1",
            "runner_principal_id": slug(runner, "runner_principal_id"), "manifest": manifest}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", default="execution-example")
    parser.add_argument("--runner", default="runner-service")
    parser.add_argument("--out", required=True)
    args = parser.parse_args()
    entry = example_entry(args.project, args.runner)
    output = Path(args.out).expanduser().absolute()
    output.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        parser.error("Output already exists; review it or choose a new file, rather than replacing pinned commands")
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump({"schema_version": 1, "commands": [entry]}, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    print(json.dumps({"registry": str(output), "project_id": entry["project_id"],
                      "command_id": entry["command_id"], "command_revision": entry["command_revision"]}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
