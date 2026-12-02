"""Pure validation for immutable registered verification commands.

No paths are opened here: the ledger can validate registrations without gaining
the runner's filesystem or process-execution privileges.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import PurePosixPath, PureWindowsPath
import re


MAX_LOG_BYTES = 262144
MAX_INPUTS = 16
MAX_MANIFEST_BYTES = 65536
_HEX = re.compile(r"[0-9a-f]{64}\Z", re.ASCII)
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}\Z", re.ASCII)
_PART = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}\Z", re.ASCII)
_RESERVED = {"con", "prn", "aux", "nul", "conin", "conout"} | {
    f"{prefix}{number}" for prefix in ("com", "lpt") for number in range(1, 10)
}


class RunContractError(ValueError):
    """A registration or runner input does not meet the fixed contract."""


def _keys(value, required, label):
    if not isinstance(value, dict) or set(value) != set(required):
        raise RunContractError(f"{label} must contain exactly the documented fields")


def _text(value, label, maximum=4096, empty=False):
    if not isinstance(value, str) or (not empty and not value):
        raise RunContractError(f"{label} must be a string")
    try:
        size = len(value.encode("utf-8"))
    except UnicodeError as exc:
        raise RunContractError(f"{label} contains invalid Unicode") from exc
    if size > maximum or "\0" in value:
        raise RunContractError(f"{label} contains invalid or excessive data")
    return value


def identifier(value, label="identifier"):
    if not isinstance(value, str) or not _ID.fullmatch(value) or value.lower() in _RESERVED:
        raise RunContractError(f"{label} must be a non-reserved ASCII identifier")
    return value.lower()


def input_path(value):
    """Validate one portable relative file path, without touching the filesystem."""
    value = _text(value, "input path", 512)
    parts = value.split("/")
    if not 1 <= len(parts) <= 8:
        raise RunContractError("input path has too many components")
    for part in parts:
        if (not _PART.fullmatch(part) or part.endswith(".") or
                part.split(".", 1)[0].lower() in _RESERVED):
            raise RunContractError("input path must be a safe relative file path")
    return value


def _absolute_path(value, label):
    value = _text(value, label)
    if ("\n" in value or "\r" in value or value.startswith(("//", "\\\\")) or
            not (PurePosixPath(value).is_absolute() or PureWindowsPath(value).is_absolute())):
        raise RunContractError(f"{label} must be an absolute local path")
    if any(part in {".", ".."} for part in re.split(r"[/\\]", value)):
        raise RunContractError(f"{label} cannot contain relative traversal")
    return value


def validate_manifest(value):
    _keys(value, {"argv", "input_paths", "pinned_files", "timeout_seconds", "max_output_bytes"}, "manifest")
    argv = value["argv"]
    if not isinstance(argv, list) or not 1 <= len(argv) <= 128:
        raise RunContractError("argv must contain 1-128 fixed arguments")
    argv = [_text(item, "argv argument", empty=True) for item in argv]
    argv[0] = _absolute_path(argv[0], "executable")
    if PureWindowsPath(argv[0]).suffix.lower() in {".bat", ".cmd"}:
        raise RunContractError("Batch files are not direct registered executables")

    paths = value["input_paths"]
    if not isinstance(paths, list) or not 1 <= len(paths) <= MAX_INPUTS:
        raise RunContractError("input_paths must contain 1-16 paths")
    paths = sorted(input_path(item) for item in paths)
    folded = [item.casefold() for item in paths]
    if len(set(folded)) != len(folded) or any(
            b.startswith(a + "/") for a in folded for b in folded if a != b):
        raise RunContractError("input_paths overlap or collide")

    pins = value["pinned_files"]
    if not isinstance(pins, list) or not 1 <= len(pins) <= 64:
        raise RunContractError("pinned_files must contain 1-64 files")
    normalized_pins = []
    for item in pins:
        _keys(item, {"path", "sha256"}, "pinned file")
        path = _absolute_path(item["path"], "pinned file path")
        digest = item["sha256"]
        if not isinstance(digest, str) or not _HEX.fullmatch(digest):
            raise RunContractError("pinned file sha256 must be 64 lowercase hex characters")
        normalized_pins.append({"path": path, "sha256": digest})
    pin_paths = [item["path"] for item in normalized_pins]
    if len(set(pin_paths)) != len(pin_paths) or argv[0] not in pin_paths:
        raise RunContractError("pinned_files must be unique and include the executable")
    # Absolute script/config arguments are also part of the registered command.
    # Relative arguments refer to the fresh working directory or fixed flags.
    for argument in argv[1:]:
        if (PurePosixPath(argument).is_absolute() or PureWindowsPath(argument).is_absolute()) and argument not in pin_paths:
            raise RunContractError("Every absolute file argument must be pinned")

    timeout, limit = value["timeout_seconds"], value["max_output_bytes"]
    if type(timeout) is not int or not 1 <= timeout <= 3600:
        raise RunContractError("timeout_seconds must be an integer from 1 to 3600")
    if type(limit) is not int or not 1 <= limit <= MAX_LOG_BYTES:
        raise RunContractError("max_output_bytes must be an integer from 1 to 262144")
    result = {"argv": argv, "input_paths": paths,
              "pinned_files": sorted(normalized_pins, key=lambda item: item["path"]),
              "timeout_seconds": timeout, "max_output_bytes": limit}
    if len(_canonical(result)) > MAX_MANIFEST_BYTES:
        raise RunContractError("manifest exceeds 64 KiB")
    return result


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def manifest_digest(value):
    return hashlib.sha256(_canonical(validate_manifest(value))).hexdigest()
