# -*- coding: utf-8 -*-
"""M3.3 audit log contract tests.

The audit module is deliberately standalone, so these tests only use a
temporary root and the conda Python runtime: no server, network, model or
production ``data/`` path is touched.  They pin the frozen event schema,
append-only rotation, free-text hashing (a canary must never reach disk),
credential scrubbing, filters and malformed-line tolerance.
"""
from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for path in (ROOT / "runtime", ROOT):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from modules.instances.runtime.audit import (  # noqa: E402
    ACTOR_TYPES,
    FREE_TEXT_KEYS,
    MAX_TEXT_CHARS,
    REDACTED,
    AuditLog,
)

SCHEMA_KEYS = [
    "ts",
    "request_id",
    "actor",
    "action",
    "object",
    "result",
    "client_ip",
    "extra",
]

CANARY = "CANARY-RAW-7d1f4a"


def _emit(audit: AuditLog, **overrides):
    params = {
        "actor_type": "system",
        "actor_id": "pytest",
        "action": "test_event",
    }
    params.update(overrides)
    return audit.emit(**params)


def _lines(audit: AuditLog) -> list[str]:
    return audit.path.read_text(encoding="utf-8").splitlines()


def _payloads(audit: AuditLog) -> list[dict]:
    return [json.loads(line) for line in _lines(audit)]


def _actions(audit: AuditLog, **filters) -> list[str]:
    return [event["action"] for event in audit.iter_events(**filters)]


def _parse_ts(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


# -- file layout and permissions ------------------------------------------


def test_creates_audit_dir_and_appends_jsonl_file(tmp_path):
    audit = AuditLog(tmp_path)
    assert audit.audit_dir == tmp_path / "audit"
    assert audit.audit_dir.is_dir()
    assert not audit.path.exists()

    event = _emit(audit)

    assert audit.path == tmp_path / "audit" / "audit.jsonl"
    assert audit.path.is_file()
    lines = _lines(audit)
    assert len(lines) == 1
    assert json.loads(lines[0]) == event


@pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits only")
def test_posix_permissions_are_restrictive(tmp_path):
    audit = AuditLog(tmp_path)
    _emit(audit)
    assert stat.S_IMODE(audit.audit_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(audit.path.stat().st_mode) == 0o600

    # A rotated segment must stay 0600 as well.
    rotating = AuditLog(tmp_path / "rotated", max_bytes=1, keep=1)
    _emit(rotating, action="first")
    _emit(rotating, action="second")
    assert stat.S_IMODE(rotating.path.stat().st_mode) == 0o600
    assert stat.S_IMODE(rotating._segment(1).stat().st_mode) == 0o600


# -- schema ----------------------------------------------------------------


def test_event_is_compact_single_line_json_with_utc_ts(tmp_path):
    audit = AuditLog(tmp_path)
    before = datetime.now(timezone.utc)
    event = audit.emit(
        actor_type="admin",
        actor_id="shared-admin",
        action="admin_write",
        object_type="case",
        object_id="C-17",
        result="ok",
        request_id="req-123",
        client_ip="203.0.113.7",
        extra={"zone": "auth", "count": 3, "ok": True},
    )
    after = datetime.now(timezone.utc)

    line = _lines(audit)[0]
    assert line == json.dumps(event, ensure_ascii=False, separators=(",", ":"))
    assert ": " not in line and ", " not in line

    payload = json.loads(line)
    assert list(payload) == SCHEMA_KEYS
    assert payload["actor"] == {"type": "admin", "id": "shared-admin"}
    assert payload["object"] == {"type": "case", "id": "C-17"}
    assert payload["request_id"] == "req-123"
    assert payload["client_ip"] == "203.0.113.7"
    assert payload["result"] == "ok"
    assert payload["extra"] == {"zone": "auth", "count": 3, "ok": True}

    assert payload["ts"].endswith("Z")
    parsed = _parse_ts(payload["ts"])
    assert parsed.utcoffset() == timedelta(0)
    assert before - timedelta(seconds=1) <= parsed <= after + timedelta(seconds=1)


def test_optional_fields_default_to_stable_nulls(tmp_path):
    audit = AuditLog(tmp_path)
    event = _emit(audit, actor_type="anonymous", actor_id=None)

    assert event["request_id"] is None
    assert event["object"] == {"type": None, "id": None}
    assert event["client_ip"] is None
    assert event["result"] == "ok"
    assert event["extra"] == {}


@pytest.mark.parametrize("bad_actor", ["root", "Admin", "", "system ", None, 0])
def test_invalid_actor_type_raises_before_any_write(tmp_path, bad_actor):
    audit = AuditLog(tmp_path)
    with pytest.raises(ValueError):
        audit.emit(actor_type=bad_actor, actor_id="x", action="admin_write")
    assert not audit.path.exists()


def test_every_contract_actor_type_is_accepted(tmp_path):
    audit = AuditLog(tmp_path)
    for actor in ACTOR_TYPES:
        _emit(audit, actor_type=actor, actor_id=f"{actor}-1")
    assert [event["actor"]["type"] for event in audit.iter_events()] == list(
        ACTOR_TYPES
    )


# -- free-text redaction ---------------------------------------------------


def test_free_text_is_hashed_and_never_stored_verbatim(tmp_path):
    audit = AuditLog(tmp_path)
    text = "A" * MAX_TEXT_CHARS + CANARY + " tail"
    for key in sorted(FREE_TEXT_KEYS):
        _emit(audit, action=f"event-{key}", extra={key: text})

    raw = audit.path.read_text(encoding="utf-8")
    assert CANARY not in raw

    expected_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
    for payload in _payloads(audit):
        key = payload["action"].removeprefix("event-")
        summary = payload["extra"][key]
        assert set(summary) == {"len", "sha256_12", "head"}
        assert summary["len"] == len(text)
        assert summary["sha256_12"] == expected_hash
        assert len(summary["head"]) == MAX_TEXT_CHARS
        assert CANARY not in summary["head"]


def test_short_free_text_is_wrapped_not_stored_raw(tmp_path):
    audit = AuditLog(tmp_path)
    message = "客户反馈充电座指示灯不亮"
    _emit(audit, action="reply", extra={"reply": message})

    payload = _payloads(audit)[0]
    summary = payload["extra"]["reply"]
    assert isinstance(summary, dict)
    assert summary["head"] == message
    assert summary["len"] == len(message)
    assert summary["sha256_12"] == hashlib.sha256(
        message.encode("utf-8")
    ).hexdigest()[:12]
    assert payload["extra"]["reply"] != message


def test_nested_free_text_is_still_hashed(tmp_path):
    audit = AuditLog(tmp_path)
    text = "B" * 250 + CANARY
    _emit(audit, extra={"context": {"note": text}, "note": {"inner": text}})

    assert CANARY not in audit.path.read_text(encoding="utf-8")
    payload = _payloads(audit)[0]

    nested = payload["extra"]["context"]["note"]
    assert nested["len"] == len(text)
    assert CANARY not in nested["head"]

    outer = payload["extra"]["note"]
    assert set(outer) == {"len", "sha256_12", "head"}
    assert CANARY not in outer["head"]


def test_long_structured_values_are_truncated_and_unicode_preserved(tmp_path):
    audit = AuditLog(tmp_path)
    _emit(
        audit,
        extra={"pad": "x" * 500, "region": "华东", "nested": {"k": ["y" * 500]}},
    )

    payload = _payloads(audit)[0]
    assert payload["extra"]["pad"] == "x" * 200
    assert payload["extra"]["region"] == "华东"
    assert payload["extra"]["nested"]["k"][0] == "y" * 200
    assert "华东" in audit.path.read_text(encoding="utf-8")


def test_credential_shaped_values_are_never_written(tmp_path):
    audit = AuditLog(tmp_path)
    secret = "sk-" + "A1b2C3d4E5f6G7h8"
    _emit(
        audit,
        extra={
            "api_key": secret,
            "note": f"call failed: Bearer {secret}",
        },
    )

    raw = audit.path.read_text(encoding="utf-8")
    assert secret not in raw

    payload = _payloads(audit)[0]
    assert payload["extra"]["api_key"] == REDACTED
    assert secret not in payload["extra"]["note"]["head"]
    assert REDACTED in payload["extra"]["note"]["head"]


# -- rotation --------------------------------------------------------------


def test_rotation_keeps_configured_backups_and_drops_oldest(tmp_path):
    audit = AuditLog(tmp_path, max_bytes=1, keep=2)
    for index in range(1, 5):
        _emit(audit, action=f"seq-{index}", extra={"seq": index})

    assert audit.path.is_file()
    assert audit._segment(1).is_file()
    assert audit._segment(2).is_file()
    assert not audit._segment(3).exists()
    # Segments are measured oldest first: .2 = seq-2, .1 = seq-3, live = seq-4.
    assert _actions(audit) == ["seq-2", "seq-3", "seq-4"]


def test_rotation_never_exceeds_max_bytes(tmp_path):
    audit = AuditLog(tmp_path, max_bytes=1024, keep=3)
    segments = [audit.path, audit._segment(1), audit._segment(2), audit._segment(3)]
    for index in range(25):
        _emit(audit, action="load", extra={"pad": f"{index:04d}" + "z" * 300})
        for segment in segments:
            if segment.exists():
                assert segment.stat().st_size <= audit.max_bytes


def test_keep_zero_rotates_without_backups(tmp_path):
    audit = AuditLog(tmp_path, max_bytes=1, keep=0)
    _emit(audit, action="first")
    _emit(audit, action="second")

    assert not audit._segment(1).exists()
    assert _actions(audit) == ["second"]


# -- queries ---------------------------------------------------------------


def test_iter_events_filters_by_time_actor_and_action(tmp_path):
    audit = AuditLog(tmp_path)
    first = _emit(
        audit,
        actor_type="admin",
        actor_id="shared-admin",
        action="admin_write",
        object_type="case",
        object_id="1",
    )
    time.sleep(0.01)
    second = _emit(audit, actor_type="user", actor_id="u-1", action="auth_ok")
    time.sleep(0.01)
    third = _emit(
        audit,
        actor_type="admin",
        actor_id="shared-admin",
        action="admin_write",
        object_type="case",
        object_id="2",
    )

    # Inclusive bounds, datetime and ISO string forms.
    assert _actions(audit, since=first["ts"]) == [
        "admin_write",
        "auth_ok",
        "admin_write",
    ]
    assert _actions(audit, until=second["ts"]) == ["admin_write", "auth_ok"]
    assert _actions(audit, since=_parse_ts(second["ts"])) == [
        "auth_ok",
        "admin_write",
    ]
    assert _actions(audit, since=second["ts"], until=third["ts"]) == [
        "auth_ok",
        "admin_write",
    ]

    assert _actions(audit, actor_type="admin") == ["admin_write", "admin_write"]
    assert _actions(audit, actor_type=["user", "system"]) == ["auth_ok"]
    assert _actions(audit, action="auth_ok") == ["auth_ok"]
    assert _actions(
        audit, action={"admin_write"}, actor_type="admin", until=second["ts"]
    ) == ["admin_write"]


def test_iter_events_skips_bad_lines(tmp_path):
    audit = AuditLog(tmp_path)
    _emit(audit, action="good")

    with audit.path.open("a", encoding="utf-8") as handle:
        handle.write("\n")
        handle.write("this is not json\n")
        handle.write(
            '{"ts": "not-a-time", "actor": {"type": "admin", "id": "a"}, '
            '"action": "bad-ts", "result": "ok"}\n'
        )
        handle.write(
            '{"ts": "2026-11-29T00:00:00Z", "actor": "admin", '
            '"action": "bad-actor", "result": "ok"}\n'
        )
        handle.write(
            '{"ts": "2026-11-29T00:00:00Z", "actor": {"type": "root", "id": "a"}, '
            '"action": "bad-role", "result": "ok"}\n'
        )
        handle.write(
            '{"ts": "2026-11-29T00:00:00Z", "actor": {"type": "admin", "id": "a"}, '
            '"action": 5, "result": "ok"}\n'
        )
        handle.write("[1, 2, 3]\n")

    with audit.path.open("ab") as handle:
        handle.write(b"\xff\xfe not utf-8\n")

    assert _actions(audit) == ["good"]


def test_iter_events_rejects_invalid_filters(tmp_path):
    audit = AuditLog(tmp_path)
    with pytest.raises(ValueError):
        audit.iter_events(since="yesterday")
    with pytest.raises(ValueError):
        audit.iter_events(actor_type="root")


def test_iter_events_is_empty_for_a_missing_file(tmp_path):
    audit = AuditLog(tmp_path / "fresh")
    assert _actions(audit) == []
    assert audit.audit_dir.is_dir()
    assert not audit.path.exists()


# -- concurrency -----------------------------------------------------------


def test_concurrent_emits_keep_every_line_well_formed(tmp_path):
    audit = AuditLog(tmp_path)
    errors: list[BaseException] = []

    def worker(worker_id: int) -> None:
        try:
            for index in range(10):
                audit.emit(
                    actor_type="system",
                    actor_id=f"w{worker_id}",
                    action=f"e{worker_id}-{index}",
                    extra={"worker": worker_id},
                )
        except BaseException as exc:  # pragma: no cover - failure detail
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    events = list(audit.iter_events())
    assert len(events) == 80
    assert {event["actor"]["id"] for event in events} == {f"w{i}" for i in range(8)}
