# -*- coding: utf-8 -*-
"""Full-product acceptance for bounded context compaction (port 18085).

The product under test is a complete, freshly built artifact served by its
normal ``serve.py --instance-config`` entry.  All turns go through the normal
HTTP/SSE API.  The only external substitution is an explicitly marked local
OpenAI-compatible provider fixture (``tests/fixtures/protocol_provider.py``);
no product state, routing, RAG, checkpoint or SSE transport is replaced.

Cases:
* success  - long single-turn tool loop crosses the 30-message threshold, a valid
             summary is atomically committed, original user message reaches the
             next main-model request, and a second turn keeps the checkpoint;
* fallback - the summary provider returns the known failure placeholder; the
             original history is preserved, ``compression_failed`` is traced,
             and the turn still answers;
* overflow-provider - the provider rejects the main request with
             ``context_length_exceeded``; SSE carries typed, non-retryable,
             recoverable ``context_limit``;
* overflow-estimate - a small configured capacity makes the request estimate
             exceed the hard cap before the provider call; same typed boundary.

This script never reads real credentials, never starts Docker/WSL, never kills
pre-existing services, and stops only the processes it started.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
for path in (ROOT, ROOT / "runtime"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from eval.runner import LiveServer  # noqa: E402

PROVIDER = ROOT / "tests" / "fixtures" / "protocol_provider.py"
SENTINEL = "SENTINEL-COMPACTION-7f3a"
DEFAULT_PORT = 18085
DEFAULT_PROVIDER_PORT = 18086
SCHEMA = "runtime-refactor-compaction-acceptance/v1"


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def port_open(port: int, host: str = "127.0.0.1") -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.8)
        return sock.connect_ex((host, port)) == 0


def http_json(url: str, payload: dict[str, Any] | None = None, *, timeout: float = 60) -> Any:
    data = None
    headers: dict[str, str] = {}
    method = "GET"
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
        method = "POST"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def send_message(base_url: str, session_id: str, prompt: str, *, timeout: float = 600) -> list[dict[str, Any]]:
    request = urllib.request.Request(
        base_url + f"/api/sessions/{session_id}/messages",
        data=json.dumps({"prompt": prompt}, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    events: list[dict[str, Any]] = []
    with urllib.request.urlopen(request, timeout=timeout) as response:
        for raw in response:
            line = raw.decode("utf-8", errors="replace").strip()
            if not line.startswith("data: "):
                continue
            try:
                event = json.loads(line[6:])
            except ValueError:
                continue
            events.append(event)
            if event.get("type") == "done":
                break
    return events


class ProviderProcess:
    def __init__(self, python: str, port: int, log_path: Path, tool_rounds: int):
        self.python = python
        self.port = port
        self.log_path = log_path
        self.tool_rounds = tool_rounds
        self.process: subprocess.Popen | None = None
        self._handles: list[Any] = []

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> dict[str, Any]:
        if port_open(self.port):
            raise RuntimeError(f"provider port {self.port} is already in use; refusing to touch it")
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        out = (self.log_path.parent / "provider.stdout.log").open("a", encoding="utf-8")
        err = (self.log_path.parent / "provider.stderr.log").open("a", encoding="utf-8")
        self._handles = [out, err]
        self.process = subprocess.Popen(
            [
                self.python,
                str(PROVIDER),
                "--port",
                str(self.port),
                "--log",
                str(self.log_path),
                "--tool-rounds",
                str(self.tool_rounds),
            ],
            cwd=str(ROOT),
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=err,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            start_new_session=os.name != "nt",
        )
        deadline = time.time() + 30
        while time.time() < deadline:
            if self.process.poll() is not None:
                raise RuntimeError(f"provider exited early: {self.process.returncode}")
            try:
                if http_json(self.base_url + "/health", timeout=2).get("status") == "ok":
                    return {"port": self.port, "pid": self.process.pid, "kind": "external_protocol_fixture"}
            except Exception:
                pass
            time.sleep(0.3)
        raise RuntimeError("provider did not become ready")

    def stop(self) -> None:
        process = self.process
        self.process = None
        if process is not None and process.poll() is None:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                    timeout=20,
                )
            else:
                process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
        for handle in self._handles:
            try:
                handle.close()
            except Exception:
                pass
        self._handles = []


def provider_rows(path: Path) -> list[dict[str, Any]]:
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


def trace_rows(case_dir: Path, session_id: str | None = None) -> list[dict[str, Any]]:
    """Read traces for the case, scoped to the session that produced them.

    The product writes per-session traces under
    ``storage/sessions/<session_id>/outputs/traces``; the instance-level
    ``storage/outputs/traces`` directory is not where the runtime lands them.
    When the session id is known, read only that session's directory so a
    reused case directory cannot mix evidence from another run.  Without a
    session id (standalone inspection), read every session in the case.
    """
    sessions_root = case_dir / "storage" / "sessions"
    if session_id:
        directories = [sessions_root / session_id / "outputs" / "traces"]
    else:
        directories = sorted(sessions_root.glob("*/outputs/traces"))
    rows: list[dict[str, Any]] = []
    for directory in directories:
        for path in sorted(directory.glob("*.jsonl")):
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict):
                    rows.append(row)
    return rows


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
        "event_types": [event.get("type") for event in events],
        "answer": (answers[-1].get("answer") if answers else ""),
        "error": errors[-1] if errors else None,
        "support": (answers[-1].get("support") if answers else (errors[-1].get("support") if errors else None)),
        "thread_id": (answers[-1].get("thread_id") if answers else None),
        "usage": (answers[-1].get("usage") if answers else None),
    }


def instance_payload(*, case: str, artifact: Path, out_dir: Path, port: int, env_path: Path) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "instance_id": f"runtime-refactor-v3-{case}",
        "artifact_id": artifact.name,
        "artifact_root": str(artifact.resolve()),
        "name": f"扫地机器人售后客服（压缩验收 {case}）",
        "scenario": "robot_vacuum",
        "version": 4,
        "workflow": "agent",
        "host": "127.0.0.1",
        "port": port,
        "storage_root": str((out_dir / "cases" / case / "storage").resolve()),
        "environment_file": str(env_path.resolve()),
        "asset_bindings": {},
    }


def env_text(*, key: str, provider_port: int, capacity: int) -> str:
    return (
        "# External protocol fixture only. This is not a real credential.\n"
        f"DEEPSEEK_API_KEY={key}\n"
        f"AH_CHAT_BASE_URL=http://127.0.0.1:{provider_port}/v1\n"
        f"AH_CHAT_MAX_INPUT_TOKENS={capacity}\n"
    )


def run_case(
    *,
    case: str,
    artifact: Path,
    out_dir: Path,
    port: int,
    provider: ProviderProcess,
    python: str,
    timeout: float,
) -> dict[str, Any]:
    case_dir = out_dir / "cases" / case
    case_dir.mkdir(parents=True, exist_ok=True)
    mode = {
        "success": ("fixture-summary-ok", 64_000),
        "fallback": ("fixture-summary-fallback", 64_000),
        "overflow-provider": ("fixture-provider-overflow", 64_000),
        "overflow-estimate": ("fixture-normal", 1_200),
    }[case]
    env_path = case_dir / "instance.env"
    env_path.write_text(env_text(key=mode[0], provider_port=provider.port, capacity=mode[1]), encoding="utf-8")
    instance_path = case_dir / "instance.json"
    write_json(instance_path, instance_payload(case=case, artifact=artifact, out_dir=out_dir, port=port, env_path=env_path))

    server = LiveServer(
        python=python,
        serve_py=artifact / "serve.py",
        instance_path=instance_path,
        host="127.0.0.1",
        port=port,
        log_path=case_dir / "product.log",
        cwd=artifact,
    )
    record: dict[str, Any] = {
        "case": case,
        "mode": mode[0],
        "capacity": mode[1],
        "checks": [],
        "sse": [],
        "provider": "external protocol fixture (not product code)",
    }
    started = time.time()
    try:
        health = server.start(timeout=180)
        record["health_ready"] = bool(health.get("ready"))
        session = http_json(server.base_url + "/api/sessions", {"workflow": "agent"}, timeout=60)
        session_id = str(session.get("session_id") or "")
        record["session_id"] = session_id
        if not session_id:
            raise RuntimeError("session creation returned no session_id")

        if case.startswith("overflow"):
            prompt = (
                SENTINEL + "：请按资料回答回充失败问题。"
                if case == "overflow-provider"
                else SENTINEL + "：" + ("回充失败，充电座前打转，请按资料给下一步。" * 300)
            )
            events = send_message(server.base_url, session_id, prompt, timeout=timeout)
            record["sse"].append(events)
            summary = sse_summary(events)
            record["sse_summary"] = summary
            detail = http_json(server.base_url + f"/api/sessions/{session_id}", timeout=30)
            record["last_status"] = detail.get("last_status")
            error = summary.get("error") or {}
            record["checks"].append({
                "name": "typed_context_limit",
                "pass": error.get("code") == "context_limit",
                "expected": "SSE error code=context_limit",
                "actual": {key: error.get(key) for key in ("code", "retryable", "recoverable", "error")},
            })
            record["checks"].append({
                "name": "non_retryable_recoverable",
                "pass": error.get("retryable") is False and error.get("recoverable") is True,
                "expected": {"retryable": False, "recoverable": True},
                "actual": {"retryable": error.get("retryable"), "recoverable": error.get("recoverable")},
            })
            record["checks"].append({
                "name": "no_fake_answer_and_failed_status",
                "pass": not summary.get("answer") and detail.get("last_status") == "error",
                "expected": "no answer + last_status=error",
                "actual": {"answer_chars": len(summary.get("answer") or ""), "last_status": detail.get("last_status")},
            })
            rows = trace_rows(case_dir, session_id)
            limit_decisions = decisions(rows, "context_limit")
            record["trace_decisions"] = limit_decisions[-3:]
            record["checks"].append({
                "name": "trace_context_limit_decision",
                "pass": bool(limit_decisions)
                and any(row.get("recoverable") is True and row.get("retryable") is False for row in limit_decisions),
                "expected": "middleware_decision context_limit with recoverable=true/retryable=false",
                "actual": [(row.get("reason"), row.get("recoverable"), row.get("retryable")) for row in limit_decisions[-3:]],
            })
        else:
            prompt = (
                SENTINEL
                + " 我的机器是石头G20，充电座前打转，回充失败。请按资料给下一步。"
            )
            events = send_message(server.base_url, session_id, prompt, timeout=timeout)
            record["sse"].append(events)
            summary = sse_summary(events)
            record["sse_summary"] = summary
            detail = http_json(server.base_url + f"/api/sessions/{session_id}", timeout=30)
            record["support"] = {
                "turn": (summary.get("support") or {}).get("turn"),
                "active_case": bool((summary.get("support") or {}).get("active_case")),
                "case_id": ((summary.get("support") or {}).get("active_case") or {}).get("case_id"),
            }
            rows = trace_rows(case_dir, session_id)
            compacted = decisions(rows, "compacted")
            failed = decisions(rows, "compression_failed")
            record["trace_decisions"] = (compacted + failed)[-6:]
            if case == "success":
                record["checks"].append({
                    "name": "answer_completed_with_support_state",
                    "pass": bool(summary.get("answer")) and bool((summary.get("support") or {}).get("active_case")) and detail.get("last_status") == "completed",
                    "expected": "answer + active_case + last_status=completed",
                    "actual": {"answer_chars": len(summary.get("answer") or ""), "support": record["support"], "last_status": detail.get("last_status")},
                })
                record["checks"].append({
                    "name": "atomic_compaction_reduced_tokens",
                    "pass": bool(compacted)
                    and compacted[-1].get("reason") == "ok"
                    and compacted[-1].get("atomic") is True
                    and int(compacted[-1].get("before_tokens") or 0) > int(compacted[-1].get("after_tokens") or 0),
                    "expected": "compacted reason=ok atomic=true and before>after",
                    "actual": {key: compacted[-1].get(key) for key in ("reason", "atomic", "before_tokens", "after_tokens", "summarized_messages", "preserved_messages")} if compacted else None,
                })
                record["checks"].append({
                    "name": "user_message_preserved",
                    "pass": bool(compacted) and bool(compacted[-1].get("preserved_user_ids")),
                    "expected": "non-empty preserved_user_ids",
                    "actual": (compacted[-1].get("preserved_user_ids") if compacted else None),
                })
            else:
                record["checks"].append({
                    "name": "answer_fallback_preserved_history",
                    "pass": bool(summary.get("answer"))
                    and bool(failed)
                    and not compacted
                    and detail.get("last_status") == "completed",
                    "expected": "answer + compression_failed + no compacted + completed",
                    "actual": {
                        "answer_chars": len(summary.get("answer") or ""),
                        "failed": [(row.get("reason"), row.get("error_type")) for row in failed[-3:]],
                        "compacted": len(compacted),
                        "last_status": detail.get("last_status"),
                    },
                })
                record["checks"].append({
                    "name": "fallback_reason_is_typed",
                    "pass": any(row.get("reason") == "fallback" for row in failed),
                    "expected": "fallback",
                    "actual": [row.get("reason") for row in failed],
                })

            provider_log = provider_rows(provider.log_path)
            summary_index = next(
                (index for index, row in enumerate(provider_log) if row.get("kind") == "summary"),
                None,
            )
            sentinel_after = (
                summary_index is not None
                and any(
                    row.get("kind") == "agent" and row.get("contains_sentinel") is True
                    for row in provider_log[summary_index + 1 :]
                )
            )
            record["provider_requests"] = {
                "summary_calls": sum(1 for row in provider_log if row.get("kind") == "summary"),
                "agent_calls": sum(1 for row in provider_log if row.get("kind") == "agent"),
                "sentinel_in_main_after_summary": sentinel_after,
            }
            record["checks"].append({
                "name": "preserved_user_message_reached_main_model",
                "pass": sentinel_after,
                "expected": "agent request contains the preserved sentinel after a summary request",
                "actual": record["provider_requests"],
            })
            usage = (summary.get("usage") or {}).get("by_layer", {}).get("main_agent", {})
            record["checks"].append({
                "name": "compaction_call_not_counted_as_main_agent",
                "pass": int(usage.get("compaction_model_calls_in_trace") or 0) >= 1,
                "expected": "compaction_model_calls_in_trace>=1",
                "actual": usage,
            })

            second = send_message(
                server.base_url,
                session_id,
                "第二轮：我按建议清理了充电座，还是回充失败。请继续。",
                timeout=timeout,
            )
            record["sse"].append(second)
            second_summary = sse_summary(second)
            second_detail = http_json(server.base_url + f"/api/sessions/{session_id}", timeout=30)
            record["checks"].append({
                "name": "checkpoint_and_state_continue",
                "pass": bool(second_summary.get("answer"))
                and second_summary.get("thread_id") == summary.get("thread_id")
                and int((second_detail.get("support") or {}).get("turn") or 0) >= 2
                and second_detail.get("last_status") == "completed",
                "expected": "same thread_id, support turn>=2, completed",
                "actual": {
                    "first_thread": summary.get("thread_id"),
                    "second_thread": second_summary.get("thread_id"),
                    "turn": (second_detail.get("support") or {}).get("turn"),
                    "last_status": second_detail.get("last_status"),
                },
            })
    except Exception as exc:  # noqa: BLE001
        record["checks"].append({
            "name": "case_execution",
            "pass": False,
            "expected": "case completes",
            "actual": f"{type(exc).__name__}: {exc}",
        })
        record["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        server.stop()
        record["elapsed_ms"] = int((time.time() - started) * 1000)

    record["checks_passed"] = all(check.get("pass") for check in record["checks"])
    write_json(case_dir / "case.json", record)
    return record


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="bounded compaction full-product acceptance")
    parser.add_argument("--artifact", required=True)
    parser.add_argument("--out-dir", default=str(ROOT / "outputs" / "runtime-refactor-v3" / "acceptance"))
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--provider-port", type=int, default=DEFAULT_PROVIDER_PORT)
    parser.add_argument("--python", default=sys.executable)
    parser.add_argument("--tool-rounds", type=int, default=16)
    parser.add_argument("--timeout", type=float, default=600)
    parser.add_argument("--skip-cleanup", action="store_true")
    args = parser.parse_args(argv)

    artifact = Path(args.artifact).expanduser().resolve()
    out_dir = Path(args.out_dir).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    if port_open(args.port) or port_open(args.provider_port):
        print(json.dumps({"ok": False, "error": "port already in use; refusing to touch pre-existing service"}), flush=True)
        return 2
    if not (artifact / "run.py").is_file():
        print(json.dumps({"ok": False, "error": f"artifact not found: {artifact}"}), flush=True)
        return 2

    check = subprocess.run(
        [args.python, str(artifact / "run.py"), "--check"],
        cwd=str(artifact),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        timeout=180,
    )
    check_payload: dict[str, Any] = {}
    try:
        check_payload = json.loads(check.stdout.strip() or "{}")
    except ValueError:
        check_payload = {"raw": check.stdout.strip()[:500]}

    report: dict[str, Any] = {
        "schema": SCHEMA,
        "created_at": now_iso(),
        "artifact": {
            "path": str(artifact),
            "id": artifact.name,
            "run_check": check_payload,
            "run_check_exit": check.returncode,
            "manifest_sha256": sha256(artifact / "manifest.json") if (artifact / "manifest.json").is_file() else None,
        },
        "entry": "serve.py --instance-config; normal HTTP/SSE",
        "ports": {"product": args.port, "provider": args.provider_port},
        "provider": {
            "kind": "external_protocol_fixture",
            "script": str(PROVIDER),
            "note": "OpenAI-compatible local fixture; not product code and not a product component",
        },
        "credentials": "dummy fixture tokens only; no real credential read or written",
        "cases": [],
        "limitations": [
            "This is one local acceptance run, not a semantic success rate.",
            "The provider fixture is external and protocol-compatible; real DeepSeek behavior is not claimed.",
            "No Docker/WSL/Engine, GUI/headless browser, or external production endpoint was used.",
            "Compaction is exercised inside one long tool loop plus a second checkpoint turn; it is not a 40-60 case evaluation.",
        ],
    }
    for case in ("success", "fallback", "overflow-provider", "overflow-estimate"):
        case_dir = out_dir / "cases" / case
        case_dir.mkdir(parents=True, exist_ok=True)
        provider = ProviderProcess(
            args.python,
            args.provider_port,
            case_dir / "provider.jsonl",
            args.tool_rounds,
        )
        try:
            started = provider.start()
            report.setdefault("providers", []).append({"case": case, **started})
            record = run_case(
                case=case,
                artifact=artifact,
                out_dir=out_dir,
                port=args.port,
                provider=provider,
                python=args.python,
                timeout=args.timeout,
            )
            report["cases"].append(record)
        except Exception as exc:  # noqa: BLE001
            report["cases"].append({
                "case": case,
                "checks": [{
                    "name": "provider_start",
                    "pass": False,
                    "expected": "external fixture starts",
                    "actual": f"{type(exc).__name__}: {exc}",
                }],
                "checks_passed": False,
            })
        finally:
            if not args.skip_cleanup:
                provider.stop()

    report["ok"] = bool(report["cases"]) and all(case.get("checks_passed") for case in report["cases"])
    report["finished_at"] = now_iso()
    write_json(out_dir / "report.json", report)
    write_json(
        out_dir / "closeout.json",
        {
            "schema": SCHEMA,
            "ok": report["ok"],
            "artifact": report["artifact"]["id"],
            "cases": [
                {"case": case["case"], "checks_passed": case["checks_passed"], "checks": case["checks"]}
                for case in report["cases"]
            ],
            "ports": report["ports"],
            "provider": report["provider"],
            "finished_at": report["finished_at"],
        },
    )
    print(json.dumps({"ok": report["ok"], "artifact": report["artifact"]["id"], "out_dir": str(out_dir)}, ensure_ascii=False))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
