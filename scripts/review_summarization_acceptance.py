# -*- coding: utf-8 -*-
"""Recompute a completed bounded-compaction acceptance run from disk evidence.

This is a review-only tool.  It never starts the product, the provider or a
model.  It reads the persisted ``case.json``, SSE streams, provider request log
and per-session trace JSONL, then recomputes the *original* assertions without
changing their conditions.  The original ``report.json`` / ``closeout.json``
and ``case.json`` files are never overwritten; the independent result goes to
``review.json``.

Why this exists: the first v3 runner read traces from
``storage/outputs/traces`` while the product writes them under
``storage/sessions/<session_id>/outputs/traces``.  That made six trace
assertions evaluate empty evidence and report false failures.  This tool
re-evaluates those assertions (and the rest of the original checks) from the
already-persisted evidence, so the historical report stays intact.
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

CASES = ("success", "fallback", "overflow-provider", "overflow-estimate")


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def trace_rows(case_dir: Path, session_id: str) -> tuple[list[dict[str, Any]], list[Path]]:
    directory = case_dir / "storage" / "sessions" / session_id / "outputs" / "traces"
    paths = sorted(directory.glob("*.jsonl"))
    rows: list[dict[str, Any]] = []
    for path in paths:
        rows.extend(load_jsonl(path))
    return rows, paths


def decisions(rows: list[dict[str, Any]], decision: str) -> list[dict[str, Any]]:
    return [
        row
        for row in rows
        if row.get("event") == "middleware_decision" and row.get("decision") == decision
    ]


def sse_summary(events: list[dict[str, Any]]) -> dict[str, Any]:
    errors = [event for event in events if event.get("type") == "error"]
    answers = [event for event in events if event.get("type") == "answer"]
    return {
        "answer": (answers[-1].get("answer") if answers else ""),
        "error": errors[-1] if errors else None,
        "support": (answers[-1].get("support") if answers else (errors[-1].get("support") if errors else None)),
        "thread_id": (answers[-1].get("thread_id") if answers else None),
        "usage": (answers[-1].get("usage") if answers else None),
    }


def provider_state(path: Path) -> dict[str, Any]:
    rows = load_jsonl(path)
    summary_index = next(
        (index for index, row in enumerate(rows) if row.get("kind") == "summary"),
        None,
    )
    sentinel_after = summary_index is not None and any(
        row.get("kind") == "agent" and row.get("contains_sentinel") is True
        for row in rows[(summary_index + 1) :]
    )
    return {
        "path": str(path),
        "summary_calls": sum(1 for row in rows if row.get("kind") == "summary"),
        "agent_calls": sum(1 for row in rows if row.get("kind") == "agent"),
        "sentinel_in_main_after_summary": sentinel_after,
    }


def original_actual(case: dict[str, Any], name: str) -> dict[str, Any]:
    for check in case.get("checks") or []:
        if check.get("name") == name:
            return check.get("actual") or {}
    return {}


def build_case(case_dir: Path) -> dict[str, Any]:
    case = load_json(case_dir / "case.json")
    session_id = str(case.get("session_id") or "")
    if not session_id:
        raise RuntimeError(f"{case_dir / 'case.json'} has no session_id")
    streams = case.get("sse") or []
    first = sse_summary(streams[0]) if streams else sse_summary([])
    second = sse_summary(streams[1]) if len(streams) > 1 else sse_summary([])
    rows, trace_paths = trace_rows(case_dir, session_id)
    compacted = decisions(rows, "compacted")
    failed = decisions(rows, "compression_failed")
    limit_decisions = decisions(rows, "context_limit")
    provider = provider_state(case_dir / "provider.jsonl")
    checks: list[dict[str, Any]] = []

    def add(name: str, passed: bool, actual: Any, evidence: str) -> None:
        original = next(
            (item for item in (case.get("checks") or []) if item.get("name") == name),
            {},
        )
        original_pass = original.get("pass")
        checks.append(
            {
                "name": name,
                "expected": original.get("expected"),
                "pass": bool(passed),
                "original_pass": original_pass,
                "changed": original_pass is not None and bool(original_pass) != bool(passed),
                "actual": actual,
                "evidence": evidence,
            }
        )

    if case_dir.name == "success":
        first_status = original_actual(case, "answer_completed_with_support_state").get("last_status")
        second_status = original_actual(case, "checkpoint_and_state_continue").get("last_status")
        add(
            "answer_completed_with_support_state",
            bool(first.get("answer")) and bool((first.get("support") or {}).get("active_case")) and first_status == "completed",
            {
                "answer_chars": len(first.get("answer") or ""),
                "support": {
                    "turn": (first.get("support") or {}).get("turn"),
                    "active_case": bool((first.get("support") or {}).get("active_case")),
                },
                "last_status": first_status,
                "last_status_source": "case.json recorded HTTP detail observation",
            },
            "case.json SSE stream 0 + recorded GET /api/sessions/<sid>",
        )
        add(
            "atomic_compaction_reduced_tokens",
            bool(compacted)
            and compacted[-1].get("reason") == "ok"
            and compacted[-1].get("atomic") is True
            and int(compacted[-1].get("before_tokens") or 0) > int(compacted[-1].get("after_tokens") or 0),
            {
                key: compacted[-1].get(key)
                for key in (
                    "reason",
                    "atomic",
                    "before_tokens",
                    "after_tokens",
                    "summarized_messages",
                    "preserved_messages",
                )
            }
            if compacted
            else None,
            "storage/sessions/<sid>/outputs/traces: last middleware_decision=compacted",
        )
        add(
            "user_message_preserved",
            bool(compacted) and bool(compacted[-1].get("preserved_user_ids")),
            compacted[-1].get("preserved_user_ids") if compacted else None,
            "storage/sessions/<sid>/outputs/traces: preserved_user_ids",
        )
        add(
            "preserved_user_message_reached_main_model",
            provider["sentinel_in_main_after_summary"],
            provider,
            "provider.jsonl: agent request contains sentinel after a summary request",
        )
        usage = (first.get("usage") or {}).get("by_layer", {}).get("main_agent", {})
        add(
            "compaction_call_not_counted_as_main_agent",
            int(usage.get("compaction_model_calls_in_trace") or 0) >= 1,
            usage,
            "case.json SSE stream 0 answer usage.by_layer.main_agent",
        )
        add(
            "checkpoint_and_state_continue",
            bool(second.get("answer"))
            and second.get("thread_id") == first.get("thread_id")
            and int((second.get("support") or {}).get("turn") or 0) >= 2
            and second_status == "completed",
            {
                "first_thread": first.get("thread_id"),
                "second_thread": second.get("thread_id"),
                "turn": (second.get("support") or {}).get("turn"),
                "last_status": second_status,
                "last_status_source": "case.json recorded HTTP detail observation",
            },
            "case.json SSE stream 1 + recorded GET /api/sessions/<sid>",
        )
    elif case_dir.name == "fallback":
        first_status = original_actual(case, "answer_fallback_preserved_history").get("last_status")
        second_status = original_actual(case, "checkpoint_and_state_continue").get("last_status")
        add(
            "answer_fallback_preserved_history",
            bool(first.get("answer")) and bool(failed) and not compacted and first_status == "completed",
            {
                "answer_chars": len(first.get("answer") or ""),
                "failed": [(row.get("reason"), row.get("error_type")) for row in failed[-3:]],
                "compacted": len(compacted),
                "last_status": first_status,
                "last_status_source": "case.json recorded HTTP detail observation",
            },
            "case.json SSE stream 0 + trace compression_failed/compacted",
        )
        add(
            "fallback_reason_is_typed",
            any(row.get("reason") == "fallback" for row in failed),
            [row.get("reason") for row in failed],
            "storage/sessions/<sid>/outputs/traces: compression_failed.reason",
        )
        add(
            "preserved_user_message_reached_main_model",
            provider["sentinel_in_main_after_summary"],
            provider,
            "provider.jsonl: agent request contains sentinel after a summary request",
        )
        usage = (first.get("usage") or {}).get("by_layer", {}).get("main_agent", {})
        add(
            "compaction_call_not_counted_as_main_agent",
            int(usage.get("compaction_model_calls_in_trace") or 0) >= 1,
            usage,
            "case.json SSE stream 0 answer usage.by_layer.main_agent",
        )
        add(
            "checkpoint_and_state_continue",
            bool(second.get("answer"))
            and second.get("thread_id") == first.get("thread_id")
            and int((second.get("support") or {}).get("turn") or 0) >= 2
            and second_status == "completed",
            {
                "first_thread": first.get("thread_id"),
                "second_thread": second.get("thread_id"),
                "turn": (second.get("support") or {}).get("turn"),
                "last_status": second_status,
                "last_status_source": "case.json recorded HTTP detail observation",
            },
            "case.json SSE stream 1 + recorded GET /api/sessions/<sid>",
        )
    else:
        error = first.get("error") or {}
        add(
            "typed_context_limit",
            error.get("code") == "context_limit",
            {key: error.get(key) for key in ("code", "retryable", "recoverable", "error")},
            "case.json SSE stream 0 error event",
        )
        add(
            "non_retryable_recoverable",
            error.get("retryable") is False and error.get("recoverable") is True,
            {"retryable": error.get("retryable"), "recoverable": error.get("recoverable")},
            "case.json SSE stream 0 error event",
        )
        add(
            "no_fake_answer_and_failed_status",
            not first.get("answer") and case.get("last_status") == "error",
            {
                "answer_chars": len(first.get("answer") or ""),
                "last_status": case.get("last_status"),
            },
            "case.json SSE stream 0 + recorded case.last_status",
        )
        add(
            "trace_context_limit_decision",
            bool(limit_decisions)
            and any(
                row.get("recoverable") is True and row.get("retryable") is False
                for row in limit_decisions
            ),
            [
                (row.get("reason"), row.get("before_tokens"), row.get("recoverable"), row.get("retryable"))
                for row in limit_decisions[-3:]
            ],
            "storage/sessions/<sid>/outputs/traces: middleware_decision=context_limit",
        )

    return {
        "case": case_dir.name,
        "session_id": session_id,
        "checks_passed": all(check["pass"] for check in checks),
        "checks_total": len(checks),
        "checks_recomputed_pass": sum(1 for check in checks if check["pass"]),
        "checks_changed": sum(1 for check in checks if check["changed"]),
        "checks": checks,
        "evidence": {
            "case_json": str(case_dir / "case.json"),
            "sse_streams": len(streams),
            "provider_jsonl": str(case_dir / "provider.jsonl"),
            "trace_files": [str(path) for path in trace_paths],
            "trace_rows": len(rows),
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="recompute compaction acceptance assertions from disk evidence")
    parser.add_argument(
        "--out-dir",
        default=str(Path(__file__).resolve().parents[1] / "outputs" / "runtime-refactor-v3" / "acceptance"),
    )
    args = parser.parse_args(argv)
    out_dir = Path(args.out_dir).expanduser().resolve()
    report_path = out_dir / "report.json"
    if not report_path.is_file():
        raise SystemExit(f"missing report.json: {report_path}")
    report = load_json(report_path)
    cases = [build_case(out_dir / "cases" / name) for name in CASES]
    changed = [check for case in cases for check in case["checks"] if check["changed"]]
    total_checks = sum(case["checks_total"] for case in cases)
    passed = sum(case["checks_recomputed_pass"] for case in cases)
    review = {
        "schema": "runtime-refactor-compaction-acceptance-review/v1",
        "reviewed_at": now_iso(),
        "mode": "recompute_from_persisted_evidence",
        "rerun": False,
        "assertions_changed": False,
        "source_report": str(report_path),
        "original_ok": report.get("ok"),
        "artifact": {
            key: (report.get("artifact") or {}).get(key)
            for key in ("path", "id", "run_check", "run_check_exit", "manifest_sha256")
        },
        "review_ok": passed == total_checks,
        "summary": {
            "cases": len(cases),
            "cases_passed": sum(1 for case in cases if case["checks_passed"]),
            "checks": total_checks,
            "checks_passed": passed,
            "checks_failed": total_checks - passed,
            "checks_changed_from_original": len(changed),
        },
        "changed_checks": [
            {
                "case": case["case"],
                "name": check["name"],
                "original_pass": check["original_pass"],
                "recomputed_pass": check["pass"],
            }
            for case in cases
            for check in case["checks"]
            if check["changed"]
        ],
        "cases": cases,
        "limitations": [
            "Review-only: no product, provider or model process was started and no branch was rerun.",
            "Only persisted case.json/SSE/provider/trace evidence was read; report.json/closeout.json/case.json were not overwritten.",
            "Assertions and pass conditions are unchanged; only the trace evidence lookup was corrected.",
            "This is not a new acceptance run and does not turn the historical exit 1 into a new runner result.",
        ],
    }
    review_path = out_dir / "review.json"
    review_path.write_text(json.dumps(review, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "ok": review["review_ok"],
                "original_ok": review["original_ok"],
                "changed_checks": len(changed),
                "review_path": str(review_path),
            },
            ensure_ascii=False,
        )
    )
    return 0 if review["review_ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
