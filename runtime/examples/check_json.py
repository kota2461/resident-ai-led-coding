#!/usr/bin/env python3
"""Registered toy criterion: a fixed JSON artifact must have empty_state='empty'."""
import hashlib
import json
from pathlib import Path
import sys


def main():
    raw = Path(sys.argv[1]).read_bytes()
    value = json.loads(raw)
    observed = value.get("empty_state") if isinstance(value, dict) else None
    passed = observed == "empty"
    print(json.dumps({"demo_only": True, "ok": passed, "observed": observed,
                      "input_sha256": hashlib.sha256(raw).hexdigest()}, ensure_ascii=False))
    if not passed:
        print("Criterion failed: empty_state must equal 'empty'.", file=sys.stderr)
    return 0 if passed else 2


if __name__ == "__main__":
    raise SystemExit(main())
