# -*- coding: utf-8 -*-
"""Credential store for the artifact runtime (P3-B1).

One JSON document under ``<data_root>/auth/users.json`` is the authoritative
list of auth subjects.  Only a salted SHA-256 digest of each token is stored, so
a leaked data volume does not hand out live credentials.  The plaintext token is
returned exactly once by ``add``/``rotate``; it is never written back, never
logged and never echoed in an error message.

File contract
-------------
- directory ``<data_root>/auth`` (created ``0700`` when absent);
- file ``users.json`` (``0600``), written atomically through a temporary file in
  the same directory followed by ``os.replace``;
- document::

    {"schema_version": 1,
     "users": [{"subject_id": "u-1a2b3c4d5e6f7a8b",
                "role": "user",
                "token_sha256": "<64 hex>",
                "salt": "<32 hex>",
                "created_at": 1790000000.0,
                "expires_at": null,
                "revoked_at": null,
                "note": "",
                "source": "store"}]}

  ``token_sha256`` is ``sha256(salt + token)`` hex, ``salt`` is
  ``secrets.token_hex(16)``.  ``source`` is ``store`` for tokens issued by this
  store and ``legacy_env`` for the bootstrap subjects created from
  ``RVS_ADMIN_TOKEN`` / ``RVS_ACCESS_TOKEN``; it is persisted so audit
  attribution survives a restart.

Bootstrap / recovery
--------------------
- Legacy subjects are created only when ``users.json`` is absent, so
  re-instantiating the store is idempotent and an operator edit is never
  overwritten by the environment.
- A corrupt or schema-mismatched document is moved to
  ``users.json.corrupt-<unix-ts>`` and rebuilt from the environment: nothing is
  silently discarded.
- With no legacy environment variables the store still creates an empty
  ``users.json``; later instantiations are then idempotent.

Concurrency
-----------
One ``threading.RLock`` serialises this process, and every mutation re-reads the
document immediately before writing so two threads cannot drop each other's
updates.  Two *processes* writing the same file are out of scope (the product
host runs one process per instance); ``os.replace`` still gives readers a whole
document.

Timestamps are UTC epoch seconds (float), matching the session store.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import secrets
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:  # package import (source checkout / tests)
    from .security import ACCESS_TOKEN_ENV, ADMIN_TOKEN_ENV, configured_token
except ImportError:  # pragma: no cover - flat artifact runtime
    from security import ACCESS_TOKEN_ENV, ADMIN_TOKEN_ENV, configured_token  # type: ignore

#: On-disk schema version; bump only with a read-time migration.
SCHEMA_VERSION = 1
#: Allowed subject roles.  Admin subjects may open the handoff back office.
ROLES: tuple[str, ...] = ("user", "admin")
#: Why a subject exists: issued by this store, or imported from legacy env.
SOURCES: tuple[str, ...] = ("store", "legacy_env")
#: Subject ids used by the environment bootstrap (stable, so recovery is safe).
LEGACY_ADMIN_ID = "legacy-admin"
LEGACY_ACCESS_ID = "legacy-access"
AUTH_DIR_NAME = "auth"
STORE_FILE_NAME = "users.json"
#: Length of a default token and of the stored salt, in bytes.
TOKEN_BYTES = 32
SALT_BYTES = 16
#: Notes are operator annotations, not free text storage.
MAX_NOTE_CHARS = 200

_LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class AuthSubject:
    """One authenticated principal; never carries the token or its digest."""

    subject_id: str
    role: str
    source: str = "store"
    created_at: float | None = None
    expires_at: float | None = None
    revoked_at: float | None = None

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"


def _hash_token(token: str, salt: str) -> str:
    """Return the persisted credential digest; the token itself is not stored."""
    return hashlib.sha256((str(salt) + str(token)).encode("utf-8")).hexdigest()


def _now() -> float:
    return time.time()


def _optional_float(value: Any) -> float | None:
    if value is None:
        return None
    return float(value)


def _coerce_epoch(value: Any) -> float | None:
    """Normalise an ``expires_at`` input to UTC epoch seconds.

    Accepts ``None``, epoch numbers, aware/naive ``datetime`` (naive is treated
    as UTC) and ISO-8601 strings.  Raises ``ValueError`` for anything else so a
    typo can never silently mean "never expires".
    """
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("timestamp must not be a boolean")
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, datetime):
        moment = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
        return moment.timestamp()
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return float(text)
        except ValueError:
            pass
        try:
            moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(f"invalid timestamp: {text[:32]!r}") from exc
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return moment.timestamp()
    raise ValueError(f"invalid timestamp type: {type(value).__name__}")


def _is_hex(value: str, length: int) -> bool:
    if len(value) != length:
        return False
    return all(char in "0123456789abcdef" for char in value)


class AuthStore:
    """File-backed subject store with hashed tokens and atomic writes."""

    def __init__(self, data_root: str | Path) -> None:
        self.data_root = Path(data_root)
        self.root = self.data_root / AUTH_DIR_NAME
        self.path = self.root / STORE_FILE_NAME
        self._lock = threading.RLock()
        with self._lock:
            self._ensure_bootstrapped()

    # ------------------------------------------------------------ paths/io
    @staticmethod
    def _chmod(path: Path, mode: int) -> None:
        """Best-effort POSIX mode; Windows only maps the read-only bit."""
        try:
            os.chmod(path, mode)
        except (OSError, NotImplementedError):
            pass

    def _ensure_dir(self) -> None:
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._chmod(self.root, 0o700)

    def _ensure_bootstrapped(self) -> None:
        if self.path.is_file():
            # Read once so a corrupt document is surfaced (and repaired) at
            # construction time instead of on the first request.
            self._read_users()
            return
        users = self._bootstrap_users()
        self._write_users(users)
        _LOG.info("auth store initialised at %s with %d subject(s)", self.path, len(users))

    def _write_users(self, users: list[dict[str, Any]]) -> None:
        """Atomically replace ``users.json``; the previous file stays on error."""
        self._ensure_dir()
        payload = {"schema_version": SCHEMA_VERSION, "users": users}
        text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        tmp = self.path.with_name(
            f".{STORE_FILE_NAME}.tmp-{os.getpid()}-{threading.get_ident()}-"
            f"{secrets.token_hex(4)}"
        )
        handle = None
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            handle = os.fdopen(fd, "w", encoding="utf-8")
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
            handle.close()
            handle = None
            self._chmod(tmp, 0o600)
            os.replace(tmp, self.path)
            self._chmod(self.path, 0o600)
        finally:
            if handle is not None:
                try:
                    handle.close()
                except OSError:
                    pass
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass

    def _read_users(self) -> list[dict[str, Any]]:
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            users = self._bootstrap_users()
            self._write_users(users)
            return users
        try:
            payload = json.loads(raw)
        except ValueError:
            return self._recover_corrupt()
        if not isinstance(payload, dict) or payload.get("schema_version") != SCHEMA_VERSION:
            return self._recover_corrupt()
        raw_users = payload.get("users")
        if not isinstance(raw_users, list):
            return self._recover_corrupt()
        users: list[dict[str, Any]] = []
        for item in raw_users:
            entry = self._normalise_entry(item)
            if entry is None:
                return self._recover_corrupt()
            users.append(entry)
        return users

    def _backup_path(self) -> Path:
        stamp = int(_now())
        candidate = self.root / f"{STORE_FILE_NAME}.corrupt-{stamp}"
        suffix = 0
        while candidate.exists():
            suffix += 1
            candidate = self.root / f"{STORE_FILE_NAME}.corrupt-{stamp}-{suffix}"
        return candidate

    def _recover_corrupt(self) -> list[dict[str, Any]]:
        backup = self._backup_path()
        try:
            os.replace(self.path, backup)
        except FileNotFoundError:
            pass
        users = self._bootstrap_users()
        self._write_users(users)
        _LOG.warning(
            "auth users.json was invalid; backed it up as %s and rebuilt %d "
            "subject(s) from the environment",
            backup.name,
            len(users),
        )
        return users

    # ------------------------------------------------------------ entries
    def _bootstrap_users(self) -> list[dict[str, Any]]:
        users: list[dict[str, Any]] = []
        admin_token = configured_token(ADMIN_TOKEN_ENV)
        if admin_token:
            users.append(
                self._new_entry(LEGACY_ADMIN_ID, "admin", admin_token, source="legacy_env")
            )
        access_token = configured_token(ACCESS_TOKEN_ENV)
        if access_token:
            users.append(
                self._new_entry(LEGACY_ACCESS_ID, "user", access_token, source="legacy_env")
            )
        return users

    @staticmethod
    def _normalise_entry(raw: Any) -> dict[str, Any] | None:
        """Validate one stored entry; ``None`` means the document is corrupt."""
        if not isinstance(raw, dict):
            return None
        try:
            subject_id = str(raw["subject_id"]).strip()
            role = str(raw["role"]).strip()
            digest = str(raw["token_sha256"]).strip().lower()
            salt = str(raw["salt"]).strip().lower()
        except (KeyError, TypeError):
            return None
        if not subject_id or role not in ROLES:
            return None
        if not _is_hex(digest, 64) or not _is_hex(salt, SALT_BYTES * 2):
            return None
        source = str(raw.get("source") or "store").strip()
        if source not in SOURCES:
            return None
        try:
            created_at = _coerce_epoch(raw.get("created_at"))
            expires_at = _coerce_epoch(raw.get("expires_at"))
            revoked_at = _coerce_epoch(raw.get("revoked_at"))
        except ValueError:
            return None
        if created_at is None:
            return None
        note = str(raw.get("note") or "")[:MAX_NOTE_CHARS]
        return {
            "subject_id": subject_id,
            "role": role,
            "token_sha256": digest,
            "salt": salt,
            "created_at": created_at,
            "expires_at": expires_at,
            "revoked_at": revoked_at,
            "note": note,
            "source": source,
        }

    @staticmethod
    def _new_entry(
        subject_id: str,
        role: str,
        token: str,
        *,
        source: str,
        expires_at: float | None = None,
        note: str = "",
    ) -> dict[str, Any]:
        salt = secrets.token_hex(SALT_BYTES)
        return {
            "subject_id": subject_id,
            "role": role,
            "token_sha256": _hash_token(token, salt),
            "salt": salt,
            "created_at": _now(),
            "expires_at": expires_at,
            "revoked_at": None,
            "note": str(note or "")[:MAX_NOTE_CHARS],
            "source": source,
        }

    @staticmethod
    def _to_subject(entry: dict[str, Any]) -> AuthSubject:
        return AuthSubject(
            subject_id=str(entry["subject_id"]),
            role=str(entry["role"]),
            source=str(entry.get("source") or "store"),
            created_at=_optional_float(entry.get("created_at")),
            expires_at=_optional_float(entry.get("expires_at")),
            revoked_at=_optional_float(entry.get("revoked_at")),
        )

    @staticmethod
    def _find(users: list[dict[str, Any]], subject_id: str) -> dict[str, Any] | None:
        for entry in users:
            if str(entry.get("subject_id")) == subject_id:
                return entry
        return None

    @staticmethod
    def _validate_role(role: Any) -> str:
        value = str(role or "").strip()
        if value not in ROLES:
            raise ValueError(f"invalid role: {value!r}; expected one of {ROLES}")
        return value

    @staticmethod
    def _validate_source(source: Any) -> str:
        value = str(source or "store").strip()
        if value not in SOURCES:
            raise ValueError(f"invalid source: {value!r}; expected one of {SOURCES}")
        return value

    @staticmethod
    def _new_subject_id(role: str, users: list[dict[str, Any]]) -> str:
        prefix = "a-" if role == "admin" else "u-"
        existing = {str(entry.get("subject_id")) for entry in users}
        while True:
            candidate = prefix + secrets.token_hex(8)
            if candidate not in existing:
                return candidate

    # ------------------------------------------------------------ public api
    def authenticate(self, token: str | None) -> AuthSubject | None:
        """Return the matching unrevoked, unexpired subject, else ``None``.

        Every stored digest is compared (no early exit) with
        ``hmac.compare_digest`` so one token cannot be distinguished from
        another by response time.
        """
        presented = str(token or "")
        if not presented:
            return None
        with self._lock:
            users = self._read_users()
            now = _now()
            matched: dict[str, Any] | None = None
            for entry in users:
                candidate = _hash_token(presented, str(entry["salt"]))
                if hmac.compare_digest(candidate, str(entry["token_sha256"])):
                    matched = entry
            if matched is None:
                return None
            subject = self._to_subject(matched)
        if subject.revoked_at is not None:
            return None
        if subject.expires_at is not None and subject.expires_at <= now:
            return None
        return subject

    def add(
        self,
        subject_id: str | None = None,
        role: str = "user",
        token: str | None = None,
        expires_at: float | datetime | str | None = None,
        note: str = "",
    ) -> tuple[AuthSubject, str]:
        """Create a subject and return ``(subject, plaintext_token)``.

        The plaintext token is the only copy that will ever exist in clear; the
        caller must hand it to the user/operator immediately.  Omitted ids and
        tokens are generated (``u-``/``a-`` prefix, ``secrets.token_urlsafe``).
        """
        role_value = self._validate_role(role)
        expires = _coerce_epoch(expires_at)
        supplied = str(token).strip() if token is not None else ""
        plaintext = supplied or secrets.token_urlsafe(TOKEN_BYTES)
        with self._lock:
            users = self._read_users()
            sid = str(subject_id).strip() if subject_id is not None else ""
            if not sid:
                sid = self._new_subject_id(role_value, users)
            if self._find(users, sid) is not None:
                raise ValueError(f"subject_id already exists: {sid}")
            entry = self._new_entry(
                sid,
                role_value,
                plaintext,
                source="store",
                expires_at=expires,
                note=note,
            )
            users.append(entry)
            self._write_users(users)
        _LOG.info("auth subject added subject_id=%s role=%s", sid, role_value)
        return self._to_subject(entry), plaintext

    def add_from_token(
        self,
        subject_id: str,
        role: str,
        token: str,
        source: str = "store",
    ) -> AuthSubject:
        """Register an already-issued token (bootstrap / migration path)."""
        sid = str(subject_id or "").strip()
        if not sid:
            raise ValueError("subject_id is required")
        role_value = self._validate_role(role)
        source_value = self._validate_source(source)
        plaintext = str(token).strip() if token is not None else ""
        if not plaintext:
            raise ValueError("token is required")
        with self._lock:
            users = self._read_users()
            if self._find(users, sid) is not None:
                raise ValueError(f"subject_id already exists: {sid}")
            entry = self._new_entry(sid, role_value, plaintext, source=source_value)
            users.append(entry)
            self._write_users(users)
        return self._to_subject(entry)

    def revoke(self, subject_id: str) -> AuthSubject:
        """Revoke a subject; idempotent, and the original revoke time is kept."""
        sid = str(subject_id or "").strip()
        if not sid:
            raise ValueError("subject_id is required")
        with self._lock:
            users = self._read_users()
            entry = self._find(users, sid)
            if entry is None:
                raise KeyError(f"unknown subject_id: {sid}")
            if entry.get("revoked_at") is None:
                entry["revoked_at"] = _now()
                self._write_users(users)
                _LOG.info("auth subject revoked subject_id=%s", sid)
            return self._to_subject(entry)

    def rotate(self, subject_id: str) -> str:
        """Replace a subject's token and return the new plaintext.

        Rotation never clears a revocation or an expiry: a disabled account
        stays disabled until an operator re-adds it.
        """
        sid = str(subject_id or "").strip()
        if not sid:
            raise ValueError("subject_id is required")
        plaintext = secrets.token_urlsafe(TOKEN_BYTES)
        with self._lock:
            users = self._read_users()
            entry = self._find(users, sid)
            if entry is None:
                raise KeyError(f"unknown subject_id: {sid}")
            salt = secrets.token_hex(SALT_BYTES)
            entry["salt"] = salt
            entry["token_sha256"] = _hash_token(plaintext, salt)
            self._write_users(users)
        _LOG.info("auth subject rotated subject_id=%s", sid)
        return plaintext

    def list(self) -> list[AuthSubject]:
        """All subjects, without any credential material."""
        with self._lock:
            return [self._to_subject(entry) for entry in self._read_users()]

    def get(self, subject_id: str) -> AuthSubject | None:
        sid = str(subject_id or "").strip()
        if not sid:
            return None
        with self._lock:
            entry = self._find(self._read_users(), sid)
        return self._to_subject(entry) if entry is not None else None


__all__ = [
    "ADMIN_TOKEN_ENV",
    "ACCESS_TOKEN_ENV",
    "AUTH_DIR_NAME",
    "AuthStore",
    "AuthSubject",
    "LEGACY_ACCESS_ID",
    "LEGACY_ADMIN_ID",
    "MAX_NOTE_CHARS",
    "ROLES",
    "SALT_BYTES",
    "SCHEMA_VERSION",
    "SOURCES",
    "STORE_FILE_NAME",
    "TOKEN_BYTES",
]
