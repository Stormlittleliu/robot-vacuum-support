# -*- coding: utf-8 -*-
"""Per-request observability for the artifact runtime (M3.1).

Pure ASGI middleware that emits exactly one JSON line per HTTP request with a
stable request id.  It is deliberately standalone: no imports from the rest of
this repository, so it can be unit-tested in isolation and wired by the server
owner later.

Why pure ASGI instead of ``BaseHTTPMiddleware``
-----------------------------------------------
The duration has to cover the *whole* response, including long-lived SSE
streams.  ``BaseHTTPMiddleware`` only sees the response start; the trailing body
is consumed in a separate task, which is exactly where SSE status/duration goes
wrong.  A pure ASGI wrapper observes ``http.response.start`` and the final
``http.response.body`` with ``more_body=False`` on the real send path.

Privacy boundary
----------------
Never read or log ``Authorization``, ``Cookie``, the request body, the raw query
string, tokens or conversation text.  The only request headers inspected are
``x-request-id`` (validated, echoed) and, only when ``trust_proxy_headers=True``,
``x-real-ip`` (IP-validated).  The log line contains only the seven fields in
``_record``.

Contract
--------
``RequestLogMiddleware(app, *, enabled=True, log_path=None, on_record=None,
on_start=None, on_finish=None, trust_proxy_headers=False,
record_enricher=None)``

- non-``http`` scopes (lifespan/websocket) pass through untouched;
- request id: valid ``x-request-id`` matching ``[A-Za-z0-9-]{16,64}`` else
  ``uuid4().hex``; stored in ``scope["state"]["rvs_request_id"]`` and echoed on
  ``http.response.start`` as ``X-RVS-Request-Id`` (replacing a spoofed one);
- ``on_start(scope)``: optional best-effort hook called once, after the request
  id is on the scope and just before timing starts (for in-flight gauges);
- client ip: validated ``x-real-ip`` when trusted, otherwise the transport peer
  ``scope["client"][0]``;
- timing covers the last body chunk (``more_body=False``);
- record: the seven base fields ``ts/request_id/method/path/status/duration_ms/
  client_ip`` plus ``subject_kind/subject_id/session_id`` (``None`` whenever the
  auth layer has nothing to add, e.g. M3);
- ``record_enricher``: optional ``callable(scope) -> dict | None`` invoked after
  the base record is built; only the keys ``subject_kind``/``subject_id``/
  ``session_id`` are merged (unknown keys ignored, so it cannot forge ``status``
  or ``request_id``); exceptions and non-dict results are swallowed;
- on error, a ``status=500`` record is emitted and the exception is re-raised;
- output: append one JSON line to ``log_path`` (UTF-8, ``ensure_ascii=False``,
  line buffered + explicit flush) or ``print(..., flush=True)``; then call
  ``on_record(record)`` if callable, then ``on_finish(scope)`` if callable (once
  per request, including the error path, for SSE/in-flight gauge teardown).  The
  callbacks are called synchronously and must stay cheap; their exceptions (and
  logging failures) are swallowed so observability can never fail a request.

``get_request_id(scope_or_request)`` reads the id back from the request state
and returns ``None`` when it was not set.
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import threading
import time
import uuid
from collections.abc import Mapping
from datetime import datetime, timezone

#: Incoming request-id header (nginx ``$request_id`` is 32 lowercase hex).
REQUEST_ID_HEADER = b"x-request-id"
#: Proxy-provided client ip; only trusted when explicitly enabled.
REAL_IP_HEADER = b"x-real-ip"
#: Response header echoing the resolved request id (ASGI headers are lowercase).
RESPONSE_REQUEST_ID_HEADER = b"x-rvs-request-id"
#: ``scope["state"]`` key shared with the audit/metrics modules.
REQUEST_ID_STATE_KEY = "rvs_request_id"
#: The only fields a ``record_enricher`` is allowed to fill in.
ENRICHABLE_FIELDS = ("subject_kind", "subject_id", "session_id")

#: nginx ``$request_id`` is 32 hex chars; accept 16-64 alphanumerics/hyphens.
REQUEST_ID_PATTERN = re.compile(r"[A-Za-z0-9-]{16,64}")


def _first_header(scope, name):
    """Return the first raw value of a request header, case-insensitively."""
    for key, value in scope.get("headers") or ():
        try:
            if bytes(key).lower() == name:
                return bytes(value)
        except (TypeError, ValueError):  # pragma: no cover - malformed ASGI input
            continue
    return None


def _header_text(value):
    """Decode a raw header value without ever raising."""
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("latin-1")
    return str(value or "")


def resolve_request_id(scope):
    """Return a validated incoming request id or a fresh ``uuid4().hex``."""
    candidate = _header_text(_first_header(scope, REQUEST_ID_HEADER))
    if candidate and REQUEST_ID_PATTERN.fullmatch(candidate):
        return candidate
    return uuid.uuid4().hex


def client_ip_from_scope(scope, trust_proxy_headers=False):
    """Return the caller ip, optionally trusting a validated ``x-real-ip``.

    ``None`` means unknown (ASGI allows ``scope["client"]`` to be ``None``).
    """
    if trust_proxy_headers:
        candidate = _header_text(_first_header(scope, REAL_IP_HEADER)).strip()
        if candidate:
            try:
                return str(ipaddress.ip_address(candidate))
            except ValueError:
                pass  # untrusted/malformed proxy value: fall back to the peer
    client = scope.get("client")
    if isinstance(client, (tuple, list)) and client and client[0]:
        return str(client[0])
    return None


def get_request_id(scope_or_request):
    """Read ``rvs_request_id`` from a raw ASGI scope or a Starlette request."""
    if scope_or_request is None:
        return None
    if isinstance(scope_or_request, dict):
        state = scope_or_request.get("state")
    else:
        try:
            state = scope_or_request.state
        except (AttributeError, KeyError):
            return None
    if state is None:
        return None
    try:
        value = state[REQUEST_ID_STATE_KEY]
    except (KeyError, TypeError):
        value = getattr(state, REQUEST_ID_STATE_KEY, None)
    return str(value) if value else None


class RequestLogMiddleware:
    """Pure ASGI middleware logging one JSON record per HTTP request."""

    def __init__(
        self,
        app,
        *,
        enabled=True,
        log_path=None,
        on_record=None,
        on_start=None,
        on_finish=None,
        trust_proxy_headers=False,
        record_enricher=None,
    ):
        self.app = app
        self.enabled = bool(enabled)
        self.log_path = os.fspath(log_path) if log_path is not None else None
        self.on_record = on_record if callable(on_record) else None
        self.on_start = on_start if callable(on_start) else None
        self.on_finish = on_finish if callable(on_finish) else None
        self.trust_proxy_headers = bool(trust_proxy_headers)
        self.record_enricher = record_enricher if callable(record_enricher) else None
        self._file_lock = threading.Lock()
        self._log_file = None
        self._log_file_path = None

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or not self.enabled:
            await self.app(scope, receive, send)
            return

        state = scope.setdefault("state", {})
        request_id = resolve_request_id(scope)
        try:
            state[REQUEST_ID_STATE_KEY] = request_id
        except TypeError:  # pragma: no cover - non-mapping state is non-conformant
            pass
        client_ip = client_ip_from_scope(scope, trust_proxy_headers=self.trust_proxy_headers)

        # Lifecycle hook (in-flight gauge): the request id is already visible on
        # the scope, and the clock starts right after this cheap callback.
        self._invoke(self.on_start, scope)

        started = time.perf_counter()
        status = None
        finished = False

        def finish(final_status, ended_at):
            nonlocal finished
            if finished:
                return
            finished = True
            record = {
                "ts": datetime.now(timezone.utc).isoformat(),
                "request_id": request_id,
                "method": str(scope.get("method") or ""),
                "path": str(scope.get("path") or ""),
                "status": int(final_status),
                "duration_ms": round((ended_at - started) * 1000.0, 1),
                "client_ip": client_ip,
                # Filled by the auth layer via ``record_enricher``; None in M3
                # before user isolation (4.3) lands.
                "subject_kind": None,
                "subject_id": None,
                "session_id": None,
            }
            self._enrich(record, scope)
            self._emit(record)  # writes the log line, then calls on_record
            self._invoke(self.on_finish, scope)  # e.g. decrement in-flight gauge

        async def send_wrapper(message):
            nonlocal status
            message_type = message.get("type")
            if message_type == "http.response.start":
                status = int(message.get("status") or 500)
                message = dict(message)
                headers = [
                    (name, value)
                    for name, value in (message.get("headers") or [])
                    if bytes(name).lower() != RESPONSE_REQUEST_ID_HEADER
                ]
                headers.append((RESPONSE_REQUEST_ID_HEADER, request_id.encode("ascii")))
                message["headers"] = headers
                await send(message)
                return
            if message_type == "http.response.body":
                await send(message)
                if not message.get("more_body", False):
                    finish(status if status is not None else 500, time.perf_counter())
                return
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        except BaseException:
            # The failure is recorded, then the original exception is preserved.
            finish(500, time.perf_counter())
            raise
        else:
            # An app that returns without a final body chunk must still keep the
            # one-record-per-request invariant.
            if not finished:
                finish(status if status is not None else 500, time.perf_counter())

    # -- lifecycle hooks ------------------------------------------------

    @staticmethod
    def _invoke(callback, scope):
        """Call an optional best-effort hook; never fail the request."""
        if callback is None:
            return
        try:
            callback(scope)
        except Exception:
            pass

    # -- enrichment -----------------------------------------------------

    def _enrich(self, record, scope):
        """Merge the auth layer's subject/session fields; never fail a request.

        Only ``ENRICHABLE_FIELDS`` are accepted, so an enricher cannot overwrite
        ``status``/``request_id``/``path`` or inject arbitrary keys.  A raising
        enricher, a non-mapping result or an unserialisable value simply leaves
        the defaults (``None``) in place.
        """
        enricher = self.record_enricher
        if enricher is None:
            return
        try:
            extra = enricher(scope)
        except Exception:
            return
        if not isinstance(extra, Mapping):
            return
        try:
            for key in ENRICHABLE_FIELDS:
                if key not in extra:
                    continue
                value = extra[key]
                if value is None or isinstance(value, (str, int, float, bool)):
                    record[key] = value
                else:
                    record[key] = str(value)
        except Exception:  # pragma: no cover - hostile mapping/enricher
            pass

    # -- output ---------------------------------------------------------

    def _emit(self, record):
        try:
            line = json.dumps(record, ensure_ascii=False)
        except (TypeError, ValueError):  # pragma: no cover - defensive
            return
        try:
            if self.log_path:
                self._append_line(line)
            else:
                print(line, flush=True)
        except Exception:
            # Observability must never fail a request.
            pass
        callback = self.on_record
        if callback is not None:
            try:
                callback(record)
            except Exception:
                pass

    def _append_line(self, line):
        with self._file_lock:
            if self._log_file is None or self._log_file_path != self.log_path:
                directory = os.path.dirname(os.path.abspath(self.log_path))
                if directory:
                    os.makedirs(directory, exist_ok=True)
                self._log_file = open(self.log_path, "a", encoding="utf-8", buffering=1)
                self._log_file_path = self.log_path
            self._log_file.write(line + "\n")
            self._log_file.flush()

    def close(self):
        """Flush and release the log file (best effort, safe to call twice)."""
        with self._file_lock:
            stream, self._log_file = self._log_file, None
            self._log_file_path = None
        if stream is not None:
            try:
                stream.close()
            except OSError:  # pragma: no cover - defensive
                pass


__all__ = [
    "ENRICHABLE_FIELDS",
    "REAL_IP_HEADER",
    "REQUEST_ID_HEADER",
    "REQUEST_ID_PATTERN",
    "REQUEST_ID_STATE_KEY",
    "RESPONSE_REQUEST_ID_HEADER",
    "RequestLogMiddleware",
    "client_ip_from_scope",
    "get_request_id",
    "resolve_request_id",
]
