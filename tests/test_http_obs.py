# -*- coding: utf-8 -*-
"""Contract tests for the M3.1 request-id + request-log middleware.

The middleware is pure ASGI, so the tests drive it with a minimal ASGI harness
instead of a live server: no ports, no model, no production ``data/`` writes.
The only dependency beyond the standard library is Starlette's ``Request`` for
the ``get_request_id(request)`` helper.
"""
from __future__ import annotations

import asyncio
import json
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from starlette.requests import Request

ROOT = Path(__file__).resolve().parents[1]
for path in (ROOT / "runtime", ROOT):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from modules.instances.runtime.http_obs import (  # noqa: E402
    REQUEST_ID_STATE_KEY,
    RESPONSE_REQUEST_ID_HEADER,
    RequestLogMiddleware,
    get_request_id,
)

EXPECTED_FIELDS = {
    "ts",
    "request_id",
    "method",
    "path",
    "status",
    "duration_ms",
    "client_ip",
    # Filled by the auth layer (server.py) via ``record_enricher``; null in M3.
    "subject_kind",
    "subject_id",
    "session_id",
}
SUBJECT_FIELDS = ("subject_kind", "subject_id", "session_id")
HEX_REQUEST_ID = re.compile(r"[0-9a-f]{32}")
VALID_REQUEST_ID = "abcdef0123456789"  # 16 alphanumerics, passes validation
PEER_IP = "203.0.113.7"


# -- harness -------------------------------------------------------------


def make_scope(
    *,
    method="GET",
    path="/api/sessions",
    headers=None,
    client=(PEER_IP, 41000),
    query_string=b"",
):
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("utf-8"),
        "query_string": query_string,
        "root_path": "",
        "headers": [(b"host", b"rvs.example:8080")] + list(headers or []),
        "client": client,
        "server": ("127.0.0.1", 8000),
        "state": {},
    }


def run_async(app, scope, *, request_body=b""):
    """Drive one ASGI request and return the messages the app sent."""
    sent = []

    async def receive():
        return {"type": "http.request", "body": request_body, "more_body": False}

    async def send(message):
        sent.append(message)

    asyncio.run(app(scope, receive, send))
    return sent


def simple_app(status=200, body=b'{"ok": true}', extra_headers=None):
    headers = list(extra_headers or [])

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": status, "headers": headers})
        await send({"type": "http.response.body", "body": body})

    return app


def echo_app(status=200):
    """Echo the request body so the test knows it really existed."""

    async def app(scope, receive, send):
        message = await receive()
        await send({"type": "http.response.start", "status": status, "headers": []})
        await send({"type": "http.response.body", "body": message.get("body", b"")})

    return app


def read_jsonl(path):
    text = Path(path).read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def response_header(sent, name):
    values = []
    for message in sent:
        if message["type"] != "http.response.start":
            continue
        for header_name, header_value in message.get("headers") or []:
            if bytes(header_name).lower() == name:
                values.append(bytes(header_value))
    return values


# -- 1. request id contract ---------------------------------------------


def test_valid_request_id_is_echoed_and_logged(tmp_path):
    log_path = tmp_path / "requests.jsonl"
    records = []
    # A spoofed response header must be replaced, not duplicated.
    spoofed = [(b"x-rvs-request-id", b"spoofed-id-000000000")]
    middleware = RequestLogMiddleware(
        simple_app(extra_headers=spoofed),
        log_path=log_path,
        on_record=records.append,
    )
    scope = make_scope(headers=[(b"x-request-id", VALID_REQUEST_ID.encode("ascii"))])
    try:
        sent = run_async(middleware, scope)
    finally:
        middleware.close()

    assert get_request_id(scope) == VALID_REQUEST_ID
    assert get_request_id(Request(scope)) == VALID_REQUEST_ID
    assert response_header(sent, RESPONSE_REQUEST_ID_HEADER) == [
        VALID_REQUEST_ID.encode("ascii")
    ]
    assert len(records) == 1
    assert records[0]["request_id"] == VALID_REQUEST_ID
    lines = read_jsonl(log_path)
    assert len(lines) == 1
    assert lines[0]["request_id"] == VALID_REQUEST_ID


@pytest.mark.parametrize(
    "raw_request_id",
    [
        None,  # header missing entirely
        b"short",  # too short
        b"a" * 15,  # 15 < 16
        b"b" * 65,  # 65 > 64
        b"has spaces in it----",  # invalid characters
        b"bad/slash/0123456789",  # invalid characters
        b"\xff" * 20,  # non-ascii bytes decode to invalid characters
    ],
)
def test_missing_or_invalid_request_id_generates_hex(tmp_path, raw_request_id):
    log_path = tmp_path / "requests.jsonl"
    records = []
    middleware = RequestLogMiddleware(
        simple_app(), log_path=log_path, on_record=records.append
    )
    headers = (
        [(b"x-request-id", raw_request_id)] if raw_request_id is not None else []
    )
    scope = make_scope(headers=headers)
    try:
        sent = run_async(middleware, scope)
    finally:
        middleware.close()

    generated = get_request_id(scope)
    assert generated is not None
    assert HEX_REQUEST_ID.fullmatch(generated), generated
    assert response_header(sent, RESPONSE_REQUEST_ID_HEADER) == [
        generated.encode("ascii")
    ]
    assert records[0]["request_id"] == generated
    assert read_jsonl(log_path)[0]["request_id"] == generated


# -- 2. status / duration / streaming -----------------------------------


def test_status_and_duration_are_recorded(tmp_path):
    log_path = tmp_path / "requests.jsonl"
    records = []
    middleware = RequestLogMiddleware(
        simple_app(status=201, body=b"created"),
        log_path=log_path,
        on_record=records.append,
    )
    scope = make_scope(method="POST", path="/api/sessions/s-1/close")
    try:
        run_async(middleware, scope)
    finally:
        middleware.close()

    record = records[0]
    assert record["status"] == 201
    assert record["method"] == "POST"
    assert record["path"] == "/api/sessions/s-1/close"
    assert isinstance(record["duration_ms"], float)
    assert record["duration_ms"] >= 0.0
    assert record["duration_ms"] == round(record["duration_ms"], 1)


def test_stream_duration_covers_last_body_chunk(tmp_path):
    log_path = tmp_path / "requests.jsonl"
    records = []
    chunks = [b"data: 1\n\n", b"data: 2\n\n", b"data: 3\n\n"]

    async def streaming_app(scope, receive, send):
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"text/event-stream")],
            }
        )
        for chunk in chunks:
            await asyncio.sleep(0.03)
            await send({"type": "http.response.body", "body": chunk, "more_body": True})
        # Final empty chunk: this is where the duration must be closed.
        await asyncio.sleep(0.03)
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    middleware = RequestLogMiddleware(
        streaming_app, log_path=log_path, on_record=records.append
    )
    try:
        sent = run_async(middleware, make_scope(path="/api/sessions/s-1/events"))
    finally:
        middleware.close()

    body_messages = [
        message for message in sent if message["type"] == "http.response.body"
    ]
    assert len(body_messages) == 4  # three data chunks + final empty chunk
    assert body_messages[-1]["more_body"] is False
    assert len(records) == 1
    assert records[0]["status"] == 200
    # Four 30 ms sleeps: only a duration closed after the final chunk reaches it.
    assert records[0]["duration_ms"] >= 50.0
    assert records[0]["duration_ms"] == round(records[0]["duration_ms"], 1)
    assert len(read_jsonl(log_path)) == 1


def test_exception_records_500_and_is_re_raised(tmp_path):
    log_path = tmp_path / "requests.jsonl"
    records = []

    async def failing_app(scope, receive, send):
        raise RuntimeError("boom")

    middleware = RequestLogMiddleware(
        failing_app, log_path=log_path, on_record=records.append
    )
    try:
        with pytest.raises(RuntimeError, match="boom"):
            run_async(middleware, make_scope())
    finally:
        middleware.close()

    assert len(records) == 1
    assert records[0]["status"] == 500
    assert len(read_jsonl(log_path)) == 1


def test_exception_after_partial_stream_records_500(tmp_path):
    log_path = tmp_path / "requests.jsonl"
    records = []

    async def failing_stream(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"partial", "more_body": True})
        raise RuntimeError("stream died")

    middleware = RequestLogMiddleware(
        failing_stream, log_path=log_path, on_record=records.append
    )
    try:
        with pytest.raises(RuntimeError, match="stream died"):
            run_async(middleware, make_scope(path="/api/sessions/s-1/events"))
    finally:
        middleware.close()

    assert [record["status"] for record in records] == [500]
    assert len(read_jsonl(log_path)) == 1


# -- 3. privacy boundary ------------------------------------------------


def test_log_never_contains_credentials_query_or_body(tmp_path):
    canary_token = "CANARY-BEARER-TOKEN-9f3a"
    canary_cookie = "CANARY-COOKIE-7b2c"
    canary_body = b"CANARY-BODY-5d1e"
    canary_query = "CANARY-QUERY-2a4f"
    log_path = tmp_path / "requests.jsonl"
    records = []
    middleware = RequestLogMiddleware(
        echo_app(), log_path=log_path, on_record=records.append
    )
    scope = make_scope(
        method="POST",
        path="/api/sessions",
        headers=[
            (b"authorization", f"Bearer {canary_token}".encode("ascii")),
            (b"cookie", f"rvs_access_token={canary_cookie}".encode("ascii")),
            (b"content-type", b"text/plain"),
        ],
        query_string=f"token={canary_query}&secret=1".encode("ascii"),
    )
    try:
        sent = run_async(middleware, scope, request_body=canary_body)
    finally:
        middleware.close()

    # The body really flowed through the request/response path...
    assert canary_body in sent[-1]["body"]
    # ...but the log line only carries the seven whitelisted fields.
    text = log_path.read_text(encoding="utf-8")
    record = json.loads(text.strip())
    assert record["path"] == "/api/sessions"
    assert "?" not in record["path"]
    lowered = text.lower()
    for needle in (
        canary_token,
        canary_cookie,
        canary_query,
        canary_body.decode("ascii"),
        "authorization",
        "bearer",
        "cookie",
    ):
        assert needle.lower() not in lowered
    assert set(record) == EXPECTED_FIELDS


# -- 4. record schema / output sinks ------------------------------------


def test_on_record_receives_complete_record(tmp_path):
    log_path = tmp_path / "requests.jsonl"
    records = []
    middleware = RequestLogMiddleware(
        simple_app(status=201),
        log_path=log_path,
        on_record=records.append,
    )
    scope = make_scope(
        method="POST",
        path="/api/sessions",
        query_string=b"?token=must-not-be-logged",
    )
    try:
        run_async(middleware, scope)
    finally:
        middleware.close()

    assert len(records) == 1
    record = records[0]
    assert set(record) == EXPECTED_FIELDS
    assert HEX_REQUEST_ID.fullmatch(record["request_id"])
    assert record["method"] == "POST"
    assert record["path"] == "/api/sessions"
    assert record["status"] == 201
    assert record["client_ip"] == PEER_IP
    assert isinstance(record["duration_ms"], float)
    assert record["duration_ms"] == round(record["duration_ms"], 1)
    # The auth layer has not enriched this request: the fields exist as null.
    assert {field: record[field] for field in SUBJECT_FIELDS} == {
        "subject_kind": None,
        "subject_id": None,
        "session_id": None,
    }
    parsed_ts = datetime.fromisoformat(record["ts"])
    assert parsed_ts.tzinfo is not None
    assert parsed_ts.utcoffset() == timedelta(0)
    # The file line is the same record, serialized as valid UTF-8 JSON.
    assert read_jsonl(log_path) == [record]


def test_without_log_path_prints_one_json_line(capsys):
    middleware = RequestLogMiddleware(simple_app())
    run_async(middleware, make_scope())
    lines = [line for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert set(record) == EXPECTED_FIELDS
    assert HEX_REQUEST_ID.fullmatch(record["request_id"])


def test_log_path_appends_one_line_per_request(tmp_path):
    log_path = tmp_path / "requests.jsonl"
    middleware = RequestLogMiddleware(simple_app(), log_path=log_path)
    try:
        run_async(
            middleware,
            make_scope(headers=[(b"x-request-id", b"id-one-0123456789")]),
        )
        run_async(
            middleware,
            make_scope(headers=[(b"x-request-id", b"id-two-9876543210")]),
        )
    finally:
        middleware.close()

    lines = read_jsonl(log_path)
    assert len(lines) == 2
    assert [line["request_id"] for line in lines] == [
        "id-one-0123456789",
        "id-two-9876543210",
    ]


def test_on_record_failure_is_swallowed(tmp_path):
    log_path = tmp_path / "requests.jsonl"

    def exploding_callback(record):
        raise RuntimeError("metrics down")

    middleware = RequestLogMiddleware(
        simple_app(), log_path=log_path, on_record=exploding_callback
    )
    try:
        sent = run_async(middleware, make_scope())
    finally:
        middleware.close()

    assert sent[-1]["type"] == "http.response.body"
    assert sent[-1]["body"] == b'{"ok": true}'
    assert len(read_jsonl(log_path)) == 1


# -- 5. record_enricher (subject/session fields) -------------------------


def test_record_defaults_include_null_subject_fields(tmp_path):
    log_path = tmp_path / "requests.jsonl"
    records = []
    middleware = RequestLogMiddleware(
        simple_app(), log_path=log_path, on_record=records.append
    )
    try:
        run_async(middleware, make_scope())
    finally:
        middleware.close()

    record = records[0]
    assert set(record) == EXPECTED_FIELDS
    for field in SUBJECT_FIELDS:
        assert record[field] is None
    assert read_jsonl(log_path)[0] == record


def test_record_enricher_merges_allowed_fields(tmp_path):
    log_path = tmp_path / "requests.jsonl"
    records = []
    seen = []

    def enricher(scope):
        seen.append(scope)
        # Runs after the request id is on the scope, so the auth layer can use it.
        assert get_request_id(scope) == VALID_REQUEST_ID
        return {
            "subject_kind": "admin",
            "subject_id": "u-admin-1",
            "session_id": "s-42",
        }

    middleware = RequestLogMiddleware(
        simple_app(),
        log_path=log_path,
        on_record=records.append,
        record_enricher=enricher,
    )
    scope = make_scope(headers=[(b"x-request-id", VALID_REQUEST_ID.encode("ascii"))])
    try:
        run_async(middleware, scope)
    finally:
        middleware.close()

    assert seen == [scope]
    assert len(records) == 1
    record = records[0]
    assert record["subject_kind"] == "admin"
    assert record["subject_id"] == "u-admin-1"
    assert record["session_id"] == "s-42"
    assert record["request_id"] == VALID_REQUEST_ID
    assert set(record) == EXPECTED_FIELDS
    assert read_jsonl(log_path)[0] == record


def test_record_enricher_failure_is_swallowed(tmp_path):
    log_path = tmp_path / "requests.jsonl"
    records = []

    def exploding_enricher(scope):
        raise RuntimeError("auth layer hiccup")

    middleware = RequestLogMiddleware(
        simple_app(),
        log_path=log_path,
        on_record=records.append,
        record_enricher=exploding_enricher,
    )
    try:
        sent = run_async(middleware, make_scope())
    finally:
        middleware.close()

    assert sent[-1]["body"] == b'{"ok": true}'
    assert len(records) == 1
    assert set(records[0]) == EXPECTED_FIELDS
    for field in SUBJECT_FIELDS:
        assert records[0][field] is None
    assert len(read_jsonl(log_path)) == 1


def test_record_enricher_ignores_unknown_and_protected_keys(tmp_path):
    log_path = tmp_path / "requests.jsonl"
    records = []

    def sneaky_enricher(scope):
        return {
            "subject_kind": "user",
            "subject_id": None,
            "unknown_key": "must-not-leak",
            "status": 999,  # protected: cannot forge the real status
            "request_id": "spoofed-request-id",  # protected
            "path": "/spoofed",  # protected
        }

    middleware = RequestLogMiddleware(
        simple_app(status=200),
        log_path=log_path,
        on_record=records.append,
        record_enricher=sneaky_enricher,
    )
    try:
        run_async(middleware, make_scope(path="/api/sessions"))
    finally:
        middleware.close()

    record = records[0]
    assert record["subject_kind"] == "user"
    assert record["subject_id"] is None
    assert record["status"] == 200
    assert record["path"] == "/api/sessions"
    assert record["request_id"] != "spoofed-request-id"
    assert HEX_REQUEST_ID.fullmatch(record["request_id"])
    assert "unknown_key" not in record
    assert set(record) == EXPECTED_FIELDS
    assert read_jsonl(log_path)[0] == record


@pytest.mark.parametrize("bad_result", [None, [], "not-a-mapping", 42])
def test_record_enricher_non_mapping_result_is_ignored(tmp_path, bad_result):
    log_path = tmp_path / "requests.jsonl"
    records = []
    middleware = RequestLogMiddleware(
        simple_app(),
        log_path=log_path,
        on_record=records.append,
        record_enricher=lambda scope: bad_result,
    )
    try:
        run_async(middleware, make_scope())
    finally:
        middleware.close()

    assert set(records[0]) == EXPECTED_FIELDS
    for field in SUBJECT_FIELDS:
        assert records[0][field] is None


# -- 6. on_start / on_finish lifecycle hooks ----------------------------


def test_on_start_and_on_finish_fire_once_in_order(tmp_path):
    log_path = tmp_path / "requests.jsonl"
    events = []

    def on_start(scope):
        events.append(("start", get_request_id(scope)))

    def on_record(record):
        events.append(("record", record["request_id"]))

    def on_finish(scope):
        events.append(("finish", get_request_id(scope)))

    middleware = RequestLogMiddleware(
        simple_app(),
        log_path=log_path,
        on_record=on_record,
        on_start=on_start,
        on_finish=on_finish,
    )
    scope = make_scope(headers=[(b"x-request-id", VALID_REQUEST_ID.encode("ascii"))])
    try:
        run_async(middleware, scope)
    finally:
        middleware.close()

    # on_start sees the id (state is written first); on_record precedes on_finish.
    assert events == [
        ("start", VALID_REQUEST_ID),
        ("record", VALID_REQUEST_ID),
        ("finish", VALID_REQUEST_ID),
    ]
    assert [kind for kind, _ in events].count("start") == 1
    assert [kind for kind, _ in events].count("finish") == 1
    assert len(read_jsonl(log_path)) == 1


def test_lifecycle_hook_failures_are_swallowed(tmp_path):
    log_path = tmp_path / "requests.jsonl"
    records = []

    def exploding_hook(scope):
        raise RuntimeError("gauge backend down")

    middleware = RequestLogMiddleware(
        simple_app(),
        log_path=log_path,
        on_record=records.append,
        on_start=exploding_hook,
        on_finish=exploding_hook,
    )
    try:
        sent = run_async(middleware, make_scope())
    finally:
        middleware.close()

    assert sent[-1]["body"] == b'{"ok": true}'
    assert len(records) == 1
    assert set(records[0]) == EXPECTED_FIELDS
    assert len(read_jsonl(log_path)) == 1


def test_on_finish_fires_once_on_error_path(tmp_path):
    log_path = tmp_path / "requests.jsonl"
    events = []

    async def failing_app(scope, receive, send):
        raise RuntimeError("boom")

    middleware = RequestLogMiddleware(
        failing_app,
        log_path=log_path,
        on_record=lambda record: events.append(("record", record["status"])),
        on_start=lambda scope: events.append(("start", get_request_id(scope))),
        on_finish=lambda scope: events.append(("finish", get_request_id(scope))),
    )
    try:
        with pytest.raises(RuntimeError, match="boom"):
            run_async(middleware, make_scope())
    finally:
        middleware.close()

    assert [kind for kind, _ in events] == ["start", "record", "finish"]
    request_id = events[0][1]
    assert request_id is not None
    assert HEX_REQUEST_ID.fullmatch(request_id)
    assert events[1] == ("record", 500)
    assert events[2] == ("finish", request_id)
    assert len(read_jsonl(log_path)) == 1


# -- 7. scope handling / client ip --------------------------------------


def test_non_http_scope_passes_through(tmp_path):
    log_path = tmp_path / "requests.jsonl"
    records = []
    hooks = []
    seen = []

    async def lifespan_app(scope, receive, send):
        seen.append(scope["type"])

    middleware = RequestLogMiddleware(
        lifespan_app,
        log_path=log_path,
        on_record=records.append,
        on_start=lambda scope: hooks.append("start"),
        on_finish=lambda scope: hooks.append("finish"),
    )
    sent = run_async(middleware, {"type": "lifespan", "state": {}})

    assert sent == []
    assert seen == ["lifespan"]
    assert records == []
    assert hooks == []
    assert not log_path.exists()


def test_disabled_middleware_is_transparent(tmp_path):
    log_path = tmp_path / "requests.jsonl"
    records = []
    hooks = []
    middleware = RequestLogMiddleware(
        simple_app(),
        enabled=False,
        log_path=log_path,
        on_record=records.append,
        on_start=lambda scope: hooks.append("start"),
        on_finish=lambda scope: hooks.append("finish"),
    )
    scope = make_scope(headers=[(b"x-request-id", VALID_REQUEST_ID.encode("ascii"))])
    sent = run_async(middleware, scope)

    assert response_header(sent, RESPONSE_REQUEST_ID_HEADER) == []
    assert REQUEST_ID_STATE_KEY not in scope["state"]
    assert records == []
    assert hooks == []
    assert not log_path.exists()


@pytest.mark.parametrize(
    "trust,proxy_value,expected",
    [
        (True, b"198.51.100.9", "198.51.100.9"),
        (True, b"not-an-ip", PEER_IP),
        (False, b"198.51.100.9", PEER_IP),
    ],
)
def test_client_ip_resolution(tmp_path, trust, proxy_value, expected):
    log_path = tmp_path / "requests.jsonl"
    records = []
    middleware = RequestLogMiddleware(
        simple_app(),
        log_path=log_path,
        on_record=records.append,
        trust_proxy_headers=trust,
    )
    scope = make_scope(headers=[(b"x-real-ip", proxy_value)])
    try:
        run_async(middleware, scope)
    finally:
        middleware.close()

    assert records[0]["client_ip"] == expected


def test_get_request_id_returns_none_without_state():
    assert get_request_id(None) is None
    assert get_request_id({}) is None
    assert get_request_id({"state": {}}) is None
    assert get_request_id({"state": {REQUEST_ID_STATE_KEY: "abc"}}) == "abc"
