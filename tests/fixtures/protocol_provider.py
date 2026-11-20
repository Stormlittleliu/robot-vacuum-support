# -*- coding: utf-8 -*-
"""External, protocol-compatible chat provider fixture.

THIS IS NOT PRODUCT CODE.  It is a local OpenAI-compatible endpoint used only
to exercise the complete product through its normal HTTP/SSE entry with a
controllable provider.  It is deliberately marked as an external provider in
the acceptance report; no product component (state, routing, tools, RAG,
checkpoint, SSE transport) is replaced by this fixture.

Modes are selected by the bearer token, so the product only needs a normal
``DEEPSEEK_API_KEY`` value in its instance environment file:

* ``fixture-summary-ok``       - normal answer path plus a valid compaction summary
* ``fixture-summary-fallback`` - compaction summary is the known failure placeholder
* ``fixture-provider-overflow``- main-agent request is rejected with a context overflow
* ``fixture-normal``           - no compaction-specific behavior

The summary modes deliberately run a long single-turn tool loop so the bounded
middleware really crosses its message threshold inside one product turn; this
does not change the product spec or checkpoint configuration.

Run hidden from the acceptance script; it writes a small JSONL request log.
"""
from __future__ import annotations

import argparse
import json
import signal
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

DEFAULT_PORT = 18086
_PROVIDER_KEYS = {
    "fixture-summary-ok": "summary_ok",
    "fixture-summary-fallback": "summary_fallback",
    "fixture-provider-overflow": "provider_overflow",
    "fixture-normal": "normal",
}
_SUMMARY_MARKER = "compacting earlier agent/tool history"
_INTERPRETATION_MARKER = "本会话已知"
_RAG_MARKER = "参考资料"
_AGENT_MARKER = "扫地机器人信息问答客服"
_SUMMARY_TEXT = (
    "Earlier history: the user reported recharge failure; assistant guidance and "
    "tool results were removed. User messages and server-side business state remain "
    "authoritative."
)
_FALLBACK_TEXT = "Previous conversation was too long to summarize."
_FINAL_ANSWER = (
    "先确认充电座周围没有障碍物，再检查充电座电极和机器人充电触点是否干净。"
    "如果仍然回充失败，记录指示灯状态后再试一次。[故障排除.txt]"
    " 建议按顺序执行，并在每一步后观察机器人是否恢复。"
)
_FINAL_ANSWER = _FINAL_ANSWER * 12
_RAG_ANSWER = "根据资料，先清理充电座周围障碍物，再检查充电触点是否干净。[故障排除.txt]"
_INTERPRETATION = {
    "domain": "robot_vacuum_after_sales",
    "topic": "recharge_failure",
    "objects": ["charging_dock"],
    "experiencer": "user",
    "observable_symptom": {"text": "回充失败", "observed_by_user": True},
    "interaction_stage": "tried",
    "closure_signal": "failure",
}


def _text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "".join(
            str(item.get("text", "")) if isinstance(item, dict) else str(item)
            for item in value
        )
    return str(value or "")


def _classify(body: dict[str, Any]) -> str:
    messages = body.get("messages") or []
    texts = [_text(item.get("content")) for item in messages if isinstance(item, dict)]
    system = "\n".join(
        _text(item.get("content"))
        for item in messages
        if isinstance(item, dict) and item.get("role") == "system"
    )
    joined = "\n".join(texts)
    if _SUMMARY_MARKER in joined.lower():
        return "summary"
    if _INTERPRETATION_MARKER in joined:
        return "interpretation"
    if _RAG_MARKER in joined:
        return "rag"
    if _AGENT_MARKER in system:
        return "agent"
    return "other"


def _assistant(content: str, *, tool_calls: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    message: dict[str, Any] = {"role": "assistant", "content": content}
    if tool_calls:
        message["tool_calls"] = tool_calls
    return {
        "id": "chatcmpl-fixture",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": "deepseek-chat",
        "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
    }


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "ProtocolProviderFixture/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        return

    @property
    def mode(self) -> str:
        auth = str(self.headers.get("Authorization") or "")
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        for key, mode in _PROVIDER_KEYS.items():
            if token.startswith(key):
                return mode
        return "normal"

    def _send(self, status: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _log_request(self, kind: str, status: int, body: dict[str, Any]) -> None:
        path = getattr(self.server, "request_log", None)
        if not path:
            return
        joined = "\n".join(
            _text(item.get("content"))
            for item in body.get("messages") or []
            if isinstance(item, dict)
        )
        row = {
            "ts": time.time(),
            "mode": self.mode,
            "kind": kind,
            "status": status,
            "messages": len(body.get("messages") or []),
            "chars": len(joined),
            # Boolean only: proves the preserved user message reached the main
            # provider after compaction without writing prompt text to logs.
            "contains_sentinel": "SENTINEL-COMPACTION-" in joined,
        }
        try:
            with self.server.log_lock:
                Path(path).parent.mkdir(parents=True, exist_ok=True)
                with Path(path).open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(row, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def do_GET(self) -> None:  # noqa: N802
        if self.path.rstrip("/") in {"/health", "/v1/health"}:
            self._send(200, {"status": "ok", "fixture": True})
            return
        self._send(404, {"error": {"message": "not found"}})

    def do_POST(self) -> None:  # noqa: N802
        if self.path.rstrip("/") not in {"/v1/chat/completions", "/chat/completions"}:
            self._send(404, {"error": {"message": "not found"}})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
        except (ValueError, OSError):
            self._send(400, {"error": {"message": "invalid json"}})
            return

        kind = _classify(body)
        mode = self.mode
        if mode == "provider_overflow" and kind == "agent":
            self._log_request(kind, 400, body)
            self._send(
                400,
                {
                    "error": {
                        "message": "This model's maximum context length was exceeded",
                        "type": "invalid_request_error",
                        "code": "context_length_exceeded",
                    }
                },
            )
            return

        if kind == "summary":
            content = _FALLBACK_TEXT if mode == "summary_fallback" else _SUMMARY_TEXT
            self._log_request(kind, 200, body)
            self._send(200, _assistant(content))
            return

        if kind == "interpretation":
            self._log_request(kind, 200, body)
            self._send(200, _assistant(json.dumps(_INTERPRETATION, ensure_ascii=False)))
            return

        if kind == "rag":
            self._log_request(kind, 200, body)
            self._send(200, _assistant(_RAG_ANSWER))
            return

        if kind == "agent":
            call_number = self.server.next_agent_call()
            if call_number > self.server.tool_rounds:
                self._log_request(kind, 200, body)
                self._send(200, _assistant(_FINAL_ANSWER))
                return
            tool_call = {
                "id": f"call_fixture_{int(time.time() * 1000)}",
                "type": "function",
                "function": {
                    "name": "rag_summarize",
                    "arguments": json.dumps({"query": "回充失败 充电座"}, ensure_ascii=False),
                },
            }
            self._log_request(kind, 200, body)
            self._send(200, _assistant("", tool_calls=[tool_call]))
            return

        self._log_request(kind, 200, body)
        self._send(200, _assistant("fixture provider"))


class ProviderServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], log_path: Path, tool_rounds: int = 16):
        super().__init__(address, _Handler)
        self.request_log = str(log_path)
        self.log_lock = threading.Lock()
        self.tool_rounds = max(0, int(tool_rounds))
        self._agent_calls = 0

    def next_agent_call(self) -> int:
        with self.log_lock:
            self._agent_calls += 1
            return self._agent_calls


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="external protocol provider fixture (not product code)")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--log", default="")
    parser.add_argument("--tool-rounds", type=int, default=16)
    args = parser.parse_args(argv)
    server = ProviderServer(
        (args.host, args.port),
        Path(args.log) if args.log else Path("provider.jsonl"),
        tool_rounds=args.tool_rounds,
    )
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, lambda *_args: server.shutdown())
    print(json.dumps({"ready": True, "port": args.port, "fixture": "external_provider"}), flush=True)
    try:
        server.serve_forever(poll_interval=0.2)
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
