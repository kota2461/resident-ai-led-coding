#!/usr/bin/env python3
"""Poll the local ledger and dispatch registered verification runs serially."""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import sys
import time
from urllib.parse import urlencode

from checklist import Client, ClientError
from execution_contract import RunContractError, identifier
from runner import RunnerError, run_once


MAX_PAGES = 8
RETRY_SECONDS = 30
MAX_SEQUENCE = 2**63 - 1
DISPATCH_ERRORS = (ClientError, RunnerError, RunContractError, OSError)


def _integer(value, lower, upper):
    return type(value) is int and lower <= value <= upper


def _safe_error(exc):
    # Child output belongs to the run record. Do not include remote response
    # text, credential file paths or exception representations in service logs.
    if isinstance(exc, ClientError):
        status = re.match(r"HTTP ([0-9]{3}):", str(exc))
        if status:
            return f"Ledger returned HTTP {status[1]}. Check runner permissions and the current run in the ledger."
        return "Could not read the local ledger. Check the service URL, credential file and connection."
    if isinstance(exc, OSError):
        return "Local I/O failed. Check access to the registry and durable runner state."
    if isinstance(exc, RunContractError):
        return "Invalid identifier or registry manifest. Check the local command registration."
    # RunnerError messages originate from our own runner and page checks.
    return str(exc)


def _page(client, project, after, limit):
    query = urlencode({"project_id": project, "after": after, "limit": limit})
    page = client.request("GET", "/v1/dispatch-queue?" + query)
    if not isinstance(page, dict) or page.get("project_id") != project:
        raise RunnerError("Ledger returned a queue for a different project or an invalid response")
    identifier(page.get("runner_principal_id"), "runner_principal_id")
    items, next_after, has_more = page.get("items"), page.get("next_after"), page.get("has_more")
    scan_through = page.get("scan_through")
    if (not isinstance(items, list) or len(items) > limit or type(has_more) is not bool
            or not _integer(scan_through, 0, MAX_SEQUENCE)
            or not _integer(next_after, after, MAX_SEQUENCE) or (has_more and next_after == after)):
        raise RunnerError("Ledger returned an invalid queue page or cursor")
    previous = after
    for item in items:
        if (not isinstance(item, dict) or item.get("state") not in ("queued", "claimed")
                or not _integer(item.get("sequence"), previous + 1, min(next_after, scan_through))):
            raise RunnerError("Ledger returned invalid or unordered queue entries")
        for field in ("run_id", "check_id", "command_id", "command_revision"):
            identifier(item.get(field), field)
        previous = item["sequence"]
    return page


class Dispatcher:
    """One project's poll cursor and short-lived retry timers.

    The cursor only schedules visits. The ledger claim and the runner's
    durable launch state remain authoritative across dispatcher restarts.
    """

    def __init__(self, client, registry_path, state_dir, project_id, *, max_runs=4, page_size=25):
        if os.name != "posix":
            raise RunnerError("The dispatcher requires Linux/WSL or another POSIX host")
        if not _integer(max_runs, 1, 100) or not _integer(page_size, 1, 100):
            raise RunnerError("max-runs and page-size must each be an integer from 1 to 100")
        self.client = client
        self.registry_path = registry_path
        self.state_dir = state_dir
        self.project = identifier(project_id, "project_id")
        self.max_runs = max_runs
        self.page_size = page_size
        self.after = 0
        self.scan_through = None
        self.retry_at = {}

    def dispatch_cycle(self, stop=None):
        """Return a compact cycle record. stop() requests a drain after the current run."""
        stop = stop or (lambda: False)
        now = time.monotonic()
        self.retry_at = {run_id: due for run_id, due in self.retry_at.items() if due > now}
        report = {"project_id": self.project, "attempted": 0, "recorded": 0, "errors": 0,
                  "deferred": 0, "pages": 0, "runs": [], "queue_error": None}
        for _ in range(MAX_PAGES):
            if stop() or report["attempted"] == self.max_runs:
                break
            try:
                page = _page(self.client, self.project, self.after, self.page_size)
            except DISPATCH_ERRORS as exc:
                report["errors"] += 1
                report["queue_error"] = _safe_error(exc)
                break
            report["pages"] += 1
            report["runner_principal_id"] = page["runner_principal_id"]
            if self.scan_through is None:
                # New arrivals belong to the next sweep. Without an end point,
                # a continuously growing queue could strand earlier retries.
                self.scan_through = page["scan_through"]
            for item in (row for row in page["items"] if row["sequence"] <= self.scan_through):
                if stop() or report["attempted"] == self.max_runs:
                    break
                self.after = item["sequence"]
                run_id = item["run_id"]
                if self.retry_at.get(run_id, 0) > time.monotonic():
                    report["deferred"] += 1
                    continue
                report["attempted"] += 1
                try:
                    result = run_once(self.client, self.registry_path, self.state_dir, self.project, run_id)
                except DISPATCH_ERRORS as exc:
                    self.retry_at[run_id] = time.monotonic() + RETRY_SECONDS
                    report["errors"] += 1
                    report["runs"].append({"run_id": run_id, "error": _safe_error(exc),
                                           "retry_after_seconds": RETRY_SECONDS})
                else:
                    report["recorded"] += 1
                    report["runs"].append({key: result[key] for key in ("run_id", "outcome", "exit_code", "current")})
            else:
                # The server can advance across rows omitted from an empty or
                # partial page. If we stopped within a page, retain the sequence
                # of the last visited entry instead, for next cycle's first GET.
                if page["has_more"] and page["next_after"] < self.scan_through:
                    self.after = page["next_after"]
                    continue
                self.after = 0
                self.scan_through = None
            break
        report["next_after"] = self.after
        return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8766")
    parser.add_argument("--token-file", required=True)
    parser.add_argument("--registry", required=True)
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--project", required=True)
    parser.add_argument("--once", action="store_true", help="Perform one bounded queue scan, then exit")
    parser.add_argument("--interval", type=float, default=5, help="Seconds between cycles (1-3600)")
    parser.add_argument("--max-runs", type=int, default=4, help="Maximum dispatch attempts in one cycle (1-100)")
    parser.add_argument("--page-size", type=int, default=25, help="Maximum queue entries per read (1-100)")
    args = parser.parse_args(argv)
    if not 1 <= args.interval <= 3600:
        parser.error("--interval must be 1-3600 seconds")
    try:
        service = Dispatcher(Client(args.url, args.token_file), args.registry, args.state_dir, args.project,
                             max_runs=args.max_runs, page_size=args.page_size)
    except DISPATCH_ERRORS as exc:
        print(json.dumps({"error": _safe_error(exc)}), file=sys.stderr, flush=True)
        return 2

    stopping = False

    def stop(signum, frame):
        nonlocal stopping
        stopping = True

    handlers = {sig: signal.signal(sig, stop) for sig in (signal.SIGINT, signal.SIGTERM)}
    delay = args.interval
    try:
        while not stopping:
            report = service.dispatch_cycle(lambda: stopping)
            print(json.dumps(report, ensure_ascii=False), flush=True)
            if args.once:
                return 2 if report["errors"] else 0
            if report["queue_error"]:
                delay = min(max(60, args.interval), delay * 2)
            else:
                delay = args.interval
            deadline = time.monotonic() + delay
            while not stopping:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(remaining, 0.5))
    finally:
        for sig, handler in handlers.items():
            signal.signal(sig, handler)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
