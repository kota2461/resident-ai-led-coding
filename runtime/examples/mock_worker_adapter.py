#!/usr/bin/env python3
"""非AI進行オーケストレーター用のサンプル・モックワーカーアダプター。

実際の運用では、このスクリプトと同様に AI_RELAY_PACKET_FILE を読み込み、
Codex CLI / Claude Code / ローカルLLM を呼び出して結果を台帳へ登録する
薄いアダプターを orchestrator-config.json の argv に登録する。
"""

from __future__ import annotations

import argparse
import base64
import json
import os
from pathlib import Path
import sys
import uuid

# runtime/ をインポートパスへ追加
RUNTIME_DIR = Path(__file__).resolve().parent.parent
if str(RUNTIME_DIR) not in sys.path:
    sys.path.insert(0, str(RUNTIME_DIR))

from checklist import Client


def _fresh(prefix):
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--role", choices=["implementer", "verifier"], required=True)
    parser.add_argument("--ask-question-check", help="指定された check_id の初回実装時に blocking 質問を起票する（デモ用）")
    parser.add_argument("--question-marker-dir", help="質問起票済みマーカーを置く一時ディレクトリ（デモ用）")
    args = parser.parse_args(argv)

    url = os.environ["AI_RELAY_URL"]
    token_file = os.environ["AI_RELAY_TOKEN_FILE"]
    packet_file = Path(os.environ["AI_RELAY_PACKET_FILE"])
    packet = json.loads(packet_file.read_text(encoding="utf-8"))
    if packet["role"] != args.role:
        print(json.dumps({"error": "Packet role does not match adapter role"}), file=sys.stderr)
        return 2

    client = Client(url, token_file)
    base_target = {
        "project_id": packet["project_id"],
        "check_id": packet["check_id"],
        "check_revision": packet["check_revision"],
        "owner_generation": packet["owner_generation"],
        "attempt_id": packet["attempt_id"],
    }

    if args.role == "implementer":
        # デモ用: 指定チェックでまだ質問を起票していなければ blocking 質問を登録して他チェックへ譲る。
        if args.ask_question_check == packet["check_id"]:
            question_id = f"q-{packet['check_id']}"
            previous = next((q for q in packet["resolved_questions"]
                             if q["question_id"] == question_id), None)
            if previous is None:
                client.apply("question_open", {
                    "request_id": _fresh("req-q"),
                    "project_id": packet["project_id"],
                    "question_id": f"q-{packet['check_id']}",
                    "check_id": packet["check_id"],
                    "mode": "blocking",
                    "title": f"{packet['check_id']} の空データ表示仕様確認",
                    "question": "空リスト時のステータス文字列は 'empty' で確定してよいですか？",
                    "options": [
                        {"id": "a", "label": "empty で確定", "summary": "既存契約どおり"},
                        {"id": "b", "label": "none に変更", "summary": "契約版の更新が必要"},
                    ],
                    "recommended_option": "a",
                    "default_behavior": f"{packet['check_id']} のみ保留し、他チェックの実装と確認を継続する",
                    "impact": f"{packet['check_id']} のみ保留（無関係なチェックは継続）",
                })
                print(json.dumps({"action": "question_open", "check_id": packet["check_id"],
                                  "worker_id": packet["worker_id"]}))
                return 0

            if previous["resolution"].get("selected_option") != "a":
                print("The decision requires updating the demo contract", file=sys.stderr)
                return 1

        artifact_id = _fresh("artifact")
        content = json.dumps({
            "check_id": packet["check_id"],
            "empty_state": "empty",
            "implemented_by": packet["principal_id"],
            "worker_id": packet["worker_id"],
        }, ensure_ascii=False).encode("utf-8")
        client.apply("evidence", dict(
            base_target,
            request_id=_fresh("req-ev"),
            evidence_id=artifact_id,
            kind="artifact",
            name=f"{packet['check_id']}.json",
            content_base64=base64.b64encode(content).decode("ascii"),
        ))
        report_id = _fresh("report")
        client.apply("submit", dict(
            base_target,
            request_id=_fresh("req-sub"),
            report_id=report_id,
            claim="pass",
            summary=f"{packet['worker_id']} ({packet['principal_id']}) によるモック実装提出",
            artifact_ids=[artifact_id],
        ))
        print(json.dumps({"action": "submit", "check_id": packet["check_id"],
                          "report_id": report_id, "worker_id": packet["worker_id"]}))
        return 0

    # role == "verifier"
    report = packet.get("self_report") or {}
    report_id = report.get("report_id")
    if not report_id:
        print(json.dumps({"error": "No report_id available to verify"}), file=sys.stderr)
        return 1
    inspected = client.apply("inspect", dict(
        base_target, request_id=_fresh("req-ins"), report_id=report_id,
    ))
    raw_bytes = base64.b64decode(inspected["evidence"][0]["content_base64"], validate=True)
    parsed = json.loads(raw_bytes.decode("utf-8"))
    passed = parsed.get("empty_state") == "empty"
    note_id = _fresh("note")
    note_bytes = json.dumps({
        "verified_by": packet["principal_id"],
        "worker_id": packet["worker_id"],
        "observed_empty_state": parsed.get("empty_state"),
        "passed": passed,
    }, ensure_ascii=False).encode("utf-8")
    client.apply("evidence", dict(
        base_target,
        request_id=_fresh("req-note"),
        evidence_id=note_id,
        kind="review_note",
        name=f"review-{packet['check_id']}.json",
        content_base64=base64.b64encode(note_bytes).decode("ascii"),
    ))
    verdict = "pass" if passed else "fail"
    client.apply("verify", dict(
        base_target,
        request_id=_fresh("req-ver"),
        verification_id=_fresh("ver"),
        report_id=report_id,
        result=verdict,
        method=packet["definition"]["method"],
        findings=f"{packet['worker_id']} ({packet['principal_id']}) が実物を取得し empty_state を照合した。",
        observed_result=f"empty_state={parsed.get('empty_state')}",
        review_evidence_ids=[note_id],
    ))
    print(json.dumps({"action": "verify", "check_id": packet["check_id"],
                      "result": verdict, "worker_id": packet["worker_id"]}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
