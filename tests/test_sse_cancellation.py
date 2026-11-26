# -*- coding: utf-8 -*-
"""SSE client-disconnect cancellation contract (local fakes only).

A disconnected SSE client must stop the in-flight run and release the worker
slot instead of leaving a daemon thread holding one of MAX_WORKERS until a slow
model call finishes.  These tests use fakes and make no network/provider call;
they are not evidence about real provider latency.
"""
from __future__ import annotations

import inspect
import logging
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "runtime"))

from modules.instances.runtime import server as server_module  # noqa: E402
from modules.instances.runtime import worker as worker_module  # noqa: E402


def test_session_cancelled_is_a_runtime_error():
    """Cancellation is a typed RuntimeError so existing handlers can branch."""
    assert issubclass(worker_module.SessionCancelled, RuntimeError)


def test_manager_run_and_resume_accept_cancel_event():
    """Both manager entry points expose the cancellation keyword."""
    run_params = inspect.signature(worker_module.SessionManager.run).parameters
    resume_params = inspect.signature(worker_module.SessionManager.resume).parameters
    assert "cancel_event" in run_params
    assert "cancel_event" in resume_params


def test_session_request_accepts_cancel_event():
    """SessionProcess.request accepts the cancellation keyword."""
    params = inspect.signature(worker_module.SessionProcess.request).parameters
    assert "cancel_event" in params


def test_worker_request_stops_on_preset_cancel_event():
    """A pre-set cancel_event aborts the run and terminates the process."""
    terminated = []

    class FakeStdin:
        def write(self, _text):
            return len(_text)

        def flush(self):
            return None

    class FakeStdout:
        def readline(self):
            # Empty line makes the reader thread exit instead of spinning.
            return ""

    class FakeProcess:
        def __init__(self):
            self.stdin = FakeStdin()
            self.stdout = FakeStdout()

        def poll(self):
            return None

    proc = FakeProcess()
    session = worker_module.SessionProcess.__new__(worker_module.SessionProcess)
    session.process = proc
    session.closing = False
    session.running = False
    session.last_used = time.time()
    session.scenario = "robot_vacuum"
    session.pending_thread_id = None
    session.log = logging.getLogger("test-sse-cancel")

    original = worker_module.terminate_process
    worker_module.terminate_process = lambda p: terminated.append(p)
    try:
        flag = threading.Event()
        flag.set()
        try:
            session.request({"prompt": "hi"}, action="run", cancel_event=flag)
        except worker_module.SessionCancelled:
            pass
        else:
            raise AssertionError("expected SessionCancelled")
        assert terminated == [proc]
    finally:
        worker_module.terminate_process = original
