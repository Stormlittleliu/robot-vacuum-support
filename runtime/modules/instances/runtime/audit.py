# -*- coding: utf-8 -*-
"""Append-only audit log for the artifact runtime (M3.3).

The audit trail answers "who did what, when, and with which outcome" without
ever storing conversation text, credentials or request bodies.  It is a *local
file* contract, not a logging framework: one compact JSON object per line under
``<root>/audit/audit.jsonl``, with size-based rotation and free-text
sanitisation.  ``root`` is passed in explicitly; this module never reads
environment variables and never imports the rest of the repository (stdlib
only), so it can be unit-tested in isolation and copied into an artifact
runtime unchanged.

File contract
-------------
- directory: ``<root>/audit`` (created with mode ``0700`` when absent);
- file: ``<root>/audit/audit.jsonl`` (created with mode ``0600``);
- append one line per event, flushed before ``emit`` returns;
- rotation: when the next line would push the live file past ``max_bytes``, the
  live file becomes ``audit.jsonl.1``, older segments shift to ``.2 .. .keep``
  and the oldest segment is deleted.  ``keep`` backups are the maximum.

Event schema (C3, order stable)::

    {"ts": "2026-11-29T02:40:27.123Z",
     "request_id": "3f2a...",
     "actor": {"type": "admin", "id": "shared-admin"},
     "action": "admin_write",
     "object": {"type": "case", "id": "C-17"},
     "result": "ok",
     "client_ip": "203.0.113.7",
     "extra": {...}}

``actor.type`` is restricted to ``admin | user | anonymous | system``; anything
else raises ``ValueError`` before a byte is written.  ``actor.id`` becomes the
real user id after M3, so callers must never pass a token here.

Redaction
---------
``extra`` is for short structured fields only.  Free text (keys ``note``,
``content``, ``reply``, ``detail``, ``text``, ``prompt``, ``answer``) is
**never** written verbatim: it is replaced by
``{"len": <chars>, "sha256_12": <digest>, "head": <first 200 chars>}``.
Credential-shaped fragments (``Authorization``/``Bearer``, ``api_key=``,
``sk-...``) are masked in the stored ``head`` as a second line of defence.
Other string values are truncated to 200 characters, collections are size
capped, and keys that look like secrets (``token``, ``api_key``, ``password``,
...) are replaced by ``[REDACTED]`` regardless of value.

Boundaries
----------
- ``emit`` lets real I/O errors propagate.  Callers on the request path treat
  audit as best effort and must wrap it, because a failed disk write is an
  operational incident while a failed request is not a substitute for one.
- Rotation is serialised per ``AuditLog`` instance (``threading.Lock``) and an
  append is a single ``O_APPEND`` write, so lines stay whole under threads.  Two
  *processes* sharing one file may race during rotation; the product host is
  one process per instance, so that race is out of scope.
- ``iter_events`` reads the live file and all retained rotation segments,
  oldest segment first.  Bad lines (invalid JSON, wrong schema, unparsable
  timestamp) are skipped instead of failing the query.
- POSIX mode bits are enforced with ``chmod``; on Windows ``chmod`` only maps
  the read-only bit, so permission verification is POSIX-only.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import threading
from collections.abc import Iterator, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

#: Allowed ``actor.type`` values (C3: type + id, never a token).
ACTOR_TYPES: tuple[str, ...] = ("admin", "user", "anonymous", "system")

#: ``extra`` keys whose values are free text and must be hashed, not stored.
FREE_TEXT_KEYS = frozenset(
    {"note", "content", "reply", "detail", "text", "prompt", "answer"}
)

#: Free text is stored as ``head[:MAX_TEXT_CHARS]`` plus a digest.
MAX_TEXT_CHARS = 200
#: Truncation limit for every other string value (request id, client ip, ...).
MAX_FIELD_CHARS = 200
#: Bounds that keep a malformed ``extra`` from bloating one audit line.
MAX_EXTRA_KEYS = 64
MAX_EXTRA_ITEMS = 20
MAX_EXTRA_DEPTH = 2
#: Rotation safety bounds (the defaults are 10 MiB / 5 files).
MAX_KEEP = 1000
#: Replacement marker for values whose key looks like a credential.
REDACTED = "[REDACTED]"

_SECRET_KEY_MARKERS = (
    "token",
    "secret",
    "password",
    "passwd",
    "apikey",
    "authorization",
    "cookie",
    "credential",
    "privatekey",
    "accesskey",
    "sessionkey",
)

_SECRET_TEXT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # Authorization: Bearer <token> / Authorization=<token>
    (
        re.compile(r"(?i)(\bauthorization\s*[:=]\s*)(?:bearer\s+)?[^\s,;]+"),
        r"\1" + REDACTED,
    ),
    # A bare Bearer credential.
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-]{8,}"), "Bearer " + REDACTED),
    # Provider-shaped API keys.
    (re.compile(r"\bsk-[A-Za-z0-9._\-]{8,}\b"), REDACTED),
    # key=value forms inside free text.
    (
        re.compile(
            r"(?i)(\b(?:api[_-]?key|access[_-]?token|refresh[_-]?token|secret)"
            r"\s*[:=]\s*)(\"[^\"]*\"|'[^']*'|[^\s,;}]+)"
        ),
        r"\1" + REDACTED,
    ),
)


def _utc_now_iso() -> str:
    """Return the current UTC instant as ISO-8601 with millisecond precision."""
    now = datetime.now(timezone.utc)
    return now.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _mask_secrets(text: str) -> str:
    for pattern, replacement in _SECRET_TEXT_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def _to_text(value: Any) -> str:
    """Render a value as text for hashing/truncation without raising."""
    if isinstance(value, str):
        return value
    try:
        return json.dumps(
            value, ensure_ascii=False, default=str, sort_keys=True
        )
    except (TypeError, ValueError):
        return str(value)


def _sha256_12(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:12]


def free_text_summary(value: Any) -> dict[str, Any]:
    """Return the stored representation of one free-text value.

    The digest fingerprints the original text (so repeated content can be
    correlated), while ``head`` is secret-masked and capped at 200 characters.
    """
    text = _to_text(value)
    return {
        "len": len(text),
        "sha256_12": _sha256_12(text),
        "head": _mask_secrets(text)[:MAX_TEXT_CHARS],
    }


def _short_text(value: Any) -> str:
    """Mask credentials and truncate one structured string field."""
    return _mask_secrets(str(value))[:MAX_FIELD_CHARS]


def _is_secret_key(key: str) -> bool:
    compact = re.sub(r"[^a-z0-9]", "", str(key).strip().lower())
    return any(marker in compact for marker in _SECRET_KEY_MARKERS)


def _opaque_summary(value: Any) -> dict[str, Any]:
    """Depth-limited summary: length + digest, deliberately without ``head``."""
    text = _to_text(value)
    return {"len": len(text), "sha256_12": _sha256_12(text), "head": ""}


def _sanitize_value(value: Any, *, depth: int = 0, text_mode: bool = False) -> Any:
    """Bound one ``extra`` value; never returns an unserialisable object.

    ``text_mode`` is set while walking under a free-text key: every nested
    string then becomes a hashed summary so raw text cannot reach ``head``.
    """
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, str):
        return free_text_summary(value) if text_mode else _short_text(value)
    if isinstance(value, (bytes, bytearray)):
        text = bytes(value).decode("utf-8", "replace")
        return free_text_summary(text) if text_mode else _short_text(text)
    if isinstance(value, Mapping):
        if depth >= MAX_EXTRA_DEPTH:
            return _opaque_summary(value)
        return _sanitize_mapping(value, depth=depth + 1, text_mode=text_mode)
    if isinstance(value, (list, tuple, set, frozenset)):
        if depth >= MAX_EXTRA_DEPTH:
            return _opaque_summary(list(value))
        items = list(value)[:MAX_EXTRA_ITEMS]
        return [
            _sanitize_value(item, depth=depth + 1, text_mode=text_mode)
            for item in items
        ]
    return _short_text(value)


def _sanitize_mapping(
    mapping: Mapping[Any, Any], *, depth: int = 0, text_mode: bool = False
) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for index, (raw_key, value) in enumerate(mapping.items()):
        if index >= MAX_EXTRA_KEYS:
            result["_truncated_keys"] = len(mapping) - MAX_EXTRA_KEYS
            break
        key = str(raw_key)[:100]
        if _is_secret_key(key):
            result[key] = REDACTED
        elif key.strip().lower() in FREE_TEXT_KEYS:
            sanitized = _sanitize_value(
                value, depth=depth, text_mode=True
            )
            result[key] = (
                sanitized
                if isinstance(value, (str, bytes, bytearray, int, float, bool))
                or value is None
                else free_text_summary(sanitized)
            )
        else:
            result[key] = _sanitize_value(value, depth=depth, text_mode=text_mode)
    return result


def sanitize_extra(extra: Any) -> dict[str, Any]:
    """Return a bounded, secret-free ``extra`` object safe for disk."""
    if extra is None:
        return {}
    if not isinstance(extra, Mapping):
        return {"value": _sanitize_value(extra)}
    return _sanitize_mapping(extra)


def _coerce_timestamp(value: Any, *, label: str) -> datetime:
    """Parse an ISO-8601 timestamp (or ``datetime``) to an aware UTC value."""
    if isinstance(value, datetime):
        moment = value
    else:
        text = str(value).strip()
        if not text:
            raise ValueError(f"{label} must be a non-empty ISO-8601 timestamp")
        try:
            moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(
                f"{label} must be an ISO-8601 timestamp: {value!r}"
            ) from exc
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _parse_event_timestamp(value: Any) -> datetime | None:
    try:
        return _coerce_timestamp(value, label="ts")
    except (TypeError, ValueError):
        return None


def _chmod(path: Path, mode: int) -> None:
    """Best-effort mode bit enforcement (no-op semantics on Windows)."""
    try:
        os.chmod(path, mode)
    except (OSError, NotImplementedError):
        pass


def _normalize_actor_filter(value: Any) -> frozenset[str] | None:
    if value is None:
        return None
    values = [value] if isinstance(value, str) else list(value)
    normalized: set[str] = set()
    for item in values:
        text = str(item).strip()
        if text not in ACTOR_TYPES:
            raise ValueError(
                f"actor_type must be one of {', '.join(ACTOR_TYPES)}: {item!r}"
            )
        normalized.add(text)
    return frozenset(normalized) or None


def _normalize_action_filter(value: Any) -> frozenset[str] | None:
    if value is None:
        return None
    values = [value] if isinstance(value, str) else list(value)
    normalized = {str(item) for item in values}
    return frozenset(normalized) or None


class AuditLog:
    """Append-only, size-rotated JSONL audit writer/reader."""

    def __init__(
        self,
        root: str | os.PathLike[str],
        *,
        max_bytes: int = 10 * 1024 * 1024,
        keep: int = 5,
    ) -> None:
        try:
            max_bytes = int(max_bytes)
        except (TypeError, ValueError) as exc:
            raise ValueError("max_bytes must be a positive integer") from exc
        if max_bytes <= 0:
            raise ValueError("max_bytes must be a positive integer")
        try:
            keep = int(keep)
        except (TypeError, ValueError) as exc:
            raise ValueError("keep must be an integer in [0, MAX_KEEP]") from exc
        if keep < 0 or keep > MAX_KEEP:
            raise ValueError(f"keep must be an integer in [0, {MAX_KEEP}]")

        self.root = Path(root)
        self.max_bytes = max_bytes
        self.keep = keep
        self.audit_dir = self.root / "audit"
        existed = self.audit_dir.is_dir()
        if not existed:
            self.audit_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            _chmod(self.audit_dir, 0o700)
        self.path = self.audit_dir / "audit.jsonl"
        self._lock = threading.Lock()

    # -- write ---------------------------------------------------------

    def emit(
        self,
        *,
        actor_type: str,
        actor_id: str | None,
        action: str,
        object_type: str | None = None,
        object_id: str | None = None,
        result: str = "ok",
        request_id: str | None = None,
        client_ip: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Append one audit event and return the exact object written."""
        actor_type_text = str(actor_type)
        if actor_type_text not in ACTOR_TYPES:
            raise ValueError(
                "actor_type must be one of " + ", ".join(ACTOR_TYPES)
            )

        event: dict[str, Any] = {
            "ts": _utc_now_iso(),
            "request_id": _short_text(request_id) if request_id is not None else None,
            "actor": {
                "type": actor_type_text,
                "id": _short_text(actor_id) if actor_id is not None else None,
            },
            "action": _short_text(action),
            "object": {
                "type": _short_text(object_type) if object_type is not None else None,
                "id": _short_text(object_id) if object_id is not None else None,
            },
            "result": _short_text("ok" if result is None else result),
            "client_ip": _short_text(client_ip) if client_ip is not None else None,
            "extra": sanitize_extra(extra),
        }
        data = (
            json.dumps(
                event,
                ensure_ascii=False,
                separators=(",", ":"),
                allow_nan=False,
            )
            + "\n"
        ).encode("utf-8")

        with self._lock:
            if self._should_rotate(len(data)):
                self._rotate_locked()
            self._append_locked(data)
        return event

    def _should_rotate(self, incoming_bytes: int) -> bool:
        try:
            size = self.path.stat().st_size
        except OSError:
            return False
        return size > 0 and size + incoming_bytes > self.max_bytes

    def _segment(self, index: int) -> Path:
        return self.path.with_name(f"{self.path.name}.{index}")

    def _rotate_locked(self) -> None:
        if self.keep <= 0:
            try:
                self.path.unlink()
            except FileNotFoundError:
                pass
            return
        oldest = self._segment(self.keep)
        try:
            oldest.unlink()
        except FileNotFoundError:
            pass
        for index in range(self.keep - 1, 0, -1):
            source = self._segment(index)
            if source.exists():
                os.replace(source, self._segment(index + 1))
        if self.path.exists():
            os.replace(self.path, self._segment(1))

    def _append_locked(self, data: bytes) -> None:
        created = not self.path.exists()
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT
        flags |= getattr(os, "O_BINARY", 0)
        descriptor = os.open(os.fspath(self.path), flags, 0o600)
        try:
            if created:
                _chmod(self.path, 0o600)
            view = memoryview(data)
            while view:
                written = os.write(descriptor, view)
                if written <= 0:  # pragma: no cover - defensive only
                    raise OSError("audit write made no progress")
                view = view[written:]
        finally:
            os.close(descriptor)

    # -- read ----------------------------------------------------------

    def iter_events(
        self,
        *,
        since: str | datetime | None = None,
        until: str | datetime | None = None,
        actor_type: str | list[str] | tuple[str, ...] | None = None,
        action: str | list[str] | tuple[str, ...] | None = None,
    ) -> Iterator[dict[str, Any]]:
        """Yield stored events, oldest rotation segment first.

        ``since``/``until`` are inclusive UTC bounds and accept ``datetime`` or
        ISO-8601 strings.  ``actor_type``/``action`` accept one value or an
        iterable.  Malformed lines are skipped, never raised.
        """
        since_dt = (
            _coerce_timestamp(since, label="since") if since is not None else None
        )
        until_dt = (
            _coerce_timestamp(until, label="until") if until is not None else None
        )
        actors = _normalize_actor_filter(actor_type)
        actions = _normalize_action_filter(action)
        return self._iter_events(since_dt, until_dt, actors, actions)

    def _segments(self) -> list[Path]:
        segments: list[Path] = []
        for index in range(self.keep, 0, -1):
            path = self._segment(index)
            if path.exists():
                segments.append(path)
        if self.path.exists():
            segments.append(self.path)
        return segments

    def _iter_events(
        self,
        since: datetime | None,
        until: datetime | None,
        actors: frozenset[str] | None,
        actions: frozenset[str] | None,
    ) -> Iterator[dict[str, Any]]:
        for segment in self._segments():
            try:
                handle = segment.open("rb")
            except OSError:
                continue
            with handle:
                for raw_line in handle:
                    try:
                        line = raw_line.decode("utf-8").strip()
                    except UnicodeDecodeError:
                        continue
                    if not line:
                        continue
                    try:
                        event = json.loads(line)
                    except (TypeError, ValueError):
                        continue
                    if not _valid_event(event):
                        continue
                    moment = _parse_event_timestamp(event.get("ts"))
                    if moment is None:
                        continue
                    if since is not None and moment < since:
                        continue
                    if until is not None and moment > until:
                        continue
                    if actors is not None and event["actor"].get("type") not in actors:
                        continue
                    if actions is not None and event.get("action") not in actions:
                        continue
                    yield event


def _valid_event(event: Any) -> bool:
    """Return True only for the frozen event schema; bad lines are skipped."""
    if not isinstance(event, dict):
        return False
    actor = event.get("actor")
    if not isinstance(actor, dict) or actor.get("type") not in ACTOR_TYPES:
        return False
    if not isinstance(event.get("ts"), str):
        return False
    if not isinstance(event.get("action"), str):
        return False
    if not isinstance(event.get("result"), str):
        return False
    return True


__all__ = [
    "ACTOR_TYPES",
    "AuditLog",
    "FREE_TEXT_KEYS",
    "MAX_TEXT_CHARS",
    "REDACTED",
    "free_text_summary",
    "sanitize_extra",
]
