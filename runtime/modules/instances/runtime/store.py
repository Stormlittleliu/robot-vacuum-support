# -*- coding: utf-8 -*-
"""Server-authoritative session store for instance products.

Metadata and transcript live under ``storage_root/sessions/<sid>/``.  The UI
never has to supply chat history; the server rebuilds it after a restart.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any

SESSION_SCHEMA_VERSION = 1
_SID_RE = re.compile(r"[A-Za-z0-9_-]{1,80}")

#: Env var naming the effective owner of sessions created before ownership
#: existed.  Those sessions have no ``owner_user`` field; they must stay
#: readable by exactly one deployment-level identity instead of becoming
#: invisible to everyone after ownership is enabled.
LEGACY_OWNER_ENV = "RVS_LEGACY_OWNER"
DEFAULT_LEGACY_OWNER = "legacy-access"


class SessionStoreError(RuntimeError):
    pass


class SessionNotFound(SessionStoreError):
    pass


class SessionBindingError(SessionStoreError):
    pass


class SessionEnded(SessionStoreError):
    pass


def valid_session_id(session_id: str) -> bool:
    return bool(_SID_RE.fullmatch(str(session_id or "")))


def legacy_owner_from_env() -> str:
    """Effective legacy owner: ``RVS_LEGACY_OWNER`` or the safe default."""
    value = str(os.getenv(LEGACY_OWNER_ENV, "") or "").strip()
    return value or DEFAULT_LEGACY_OWNER


def _owner_name(value: Any) -> str:
    """Normalise one owner value; missing / null / blank means "no owner"."""
    return str(value).strip() if value is not None else ""


def visible_to(
    metadata: dict[str, Any] | None,
    owner_user: str | None,
    legacy_owner: str = DEFAULT_LEGACY_OWNER,
) -> bool:
    """Pure ownership predicate (no I/O, no mutation).

    ``owner_user is None`` is the admin/system view and sees everything.  Any
    explicit viewer sees a session when the recorded owner matches, or when the
    session predates ownership (owner empty) and the viewer *is* the configured
    legacy owner.  An empty ``legacy_owner`` never grants access.
    """
    if owner_user is None:
        return True
    owner = _owner_name((metadata or {}).get("owner_user"))
    viewer = _owner_name(owner_user)
    if owner:
        return owner == viewer
    expected = _owner_name(legacy_owner)
    return bool(expected) and viewer == expected


class SessionStore:
    def __init__(self, config):
        self.instance_id = str(config.instance_id)
        self.artifact_id = str(config.artifact_id)
        self.scenario = str(config.scenario)
        self.root = Path(getattr(config, "sessions_root", Path(config.storage_root) / "sessions"))
        self.root.mkdir(parents=True, exist_ok=True)
        # Resolved once per store so one request path cannot mix two owners when
        # the process environment changes mid-flight.
        self.legacy_owner = legacy_owner_from_env()
        self._lock = threading.RLock()
        self._session_locks: dict[str, threading.RLock] = {}

    # ------------------------------------------------------------ paths
    def session_root(self, session_id: str) -> Path:
        if not valid_session_id(session_id):
            raise SessionNotFound("无效会话标识")
        return self.root / session_id

    def workspace_path(self, session_id: str) -> Path:
        return self.session_root(session_id) / "workspace"

    def data_path(self, session_id: str) -> Path:
        return self.session_root(session_id) / "data"

    def _metadata_path(self, session_id: str) -> Path:
        return self.session_root(session_id) / "session.json"

    def _transcript_path(self, session_id: str) -> Path:
        return self.session_root(session_id) / "transcript.jsonl"

    def _support_state_path(self, session_id: str) -> Path:
        return self.session_root(session_id) / "support_state.json"

    def _lock_for(self, session_id: str) -> threading.RLock:
        with self._lock:
            lock = self._session_locks.get(session_id)
            if lock is None:
                lock = threading.RLock()
                self._session_locks[session_id] = lock
            return lock

    # ------------------------------------------------------------ metadata
    def _write_metadata(self, session_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        root = self.session_root(session_id)
        root.mkdir(parents=True, exist_ok=True)
        path = self._metadata_path(session_id)
        tmp = path.with_name(path.name + f".tmp-{os.getpid()}-{threading.get_ident()}")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(path)
        return payload

    def read_metadata(self, session_id: str) -> dict[str, Any] | None:
        path = self._metadata_path(session_id)
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def _validate_binding(self, metadata: dict[str, Any]) -> dict[str, Any]:
        if metadata.get("instance_id") != self.instance_id:
            raise SessionBindingError("会话不属于当前实例")
        if metadata.get("artifact_id") != self.artifact_id:
            raise SessionBindingError("会话绑定的是其它 artifact")
        if metadata.get("scenario") not in (None, self.scenario):
            raise SessionBindingError("会话绑定的是其它场景")
        return metadata

    def get(self, session_id: str) -> dict[str, Any]:
        metadata = self.read_metadata(session_id)
        if metadata is None:
            raise SessionNotFound("会话不存在")
        return self._validate_binding(metadata)

    def list(self, owner_user: str | None = None) -> list[dict[str, Any]]:
        """List sessions, newest ``updated_at`` first.

        ``owner_user is None`` keeps the historical admin/system behaviour and
        returns every session bound to this instance.  An explicit viewer only
        gets sessions they own plus legacy sessions (no recorded owner) when
        that viewer is the configured legacy owner.  No ownership check is
        written to disk here; filtering is read-only.
        """
        rows: list[dict[str, Any]] = []
        if not self.root.is_dir():
            return rows
        for directory in sorted(self.root.iterdir()):
            if not directory.is_dir() or not valid_session_id(directory.name):
                continue
            metadata = self.read_metadata(directory.name)
            if metadata is None:
                continue
            try:
                self._validate_binding(metadata)
            except SessionBindingError:
                continue
            if not self.visible_to(metadata, owner_user):
                continue
            metadata["session_id"] = directory.name
            metadata["workspace"] = str(directory / "workspace")
            rows.append(metadata)
        rows.sort(key=lambda item: float(item.get("updated_at") or 0), reverse=True)
        return rows

    def create(self, workflow: str | None = None, owner_user: str | None = None) -> dict[str, Any]:
        """Create a session; ``owner_user`` is optional for old callers.

        ``owner_user=None`` keeps the historical signature working and records a
        null owner, which later counts as a legacy session.
        """
        session_id = "s-" + uuid.uuid4().hex[:16]
        now = time.time()
        metadata = {
            "schema_version": SESSION_SCHEMA_VERSION,
            "session_id": session_id,
            "instance_id": self.instance_id,
            "artifact_id": self.artifact_id,
            "scenario": self.scenario,
            "workflow": workflow,
            "owner_user": owner_user,
            "status": "active",
            "created_at": now,
            "updated_at": now,
            "thread_id": None,
        }
        root = self.session_root(session_id)
        (root / "workspace").mkdir(parents=True, exist_ok=True)
        (root / "data").mkdir(parents=True, exist_ok=True)
        self._write_metadata(session_id, metadata)
        self._transcript_path(session_id).touch()
        return metadata

    def update(self, session_id: str, **fields: Any) -> dict[str, Any]:
        with self._lock_for(session_id):
            metadata = self.get(session_id)
            metadata.update(fields)
            metadata["updated_at"] = time.time()
            return self._write_metadata(session_id, metadata)

    def mark(self, session_id: str, status: str, **fields: Any) -> dict[str, Any]:
        if status not in {"active", "ended"}:
            raise ValueError("无效会话状态")
        return self.update(session_id, status=status, **fields)

    def require_active(self, session_id: str) -> dict[str, Any]:
        metadata = self.get(session_id)
        if metadata.get("status") == "ended":
            raise SessionEnded("会话已结束，请先重新打开")
        return metadata

    # ------------------------------------------------------------ ownership
    def visible_to(self, metadata: dict[str, Any] | None, owner_user: str | None) -> bool:
        """Ownership predicate bound to this instance's legacy owner."""
        return visible_to(metadata, owner_user, self.legacy_owner)

    def owner_of(self, session_id: str) -> str:
        """Read one session's owner.

        Missing / invalid sessions and legacy sessions both read as ``""``.
        This is a convenience lookup only: it never authorises a request.
        """
        if not valid_session_id(session_id):
            return ""
        metadata = self.read_metadata(session_id)
        return _owner_name((metadata or {}).get("owner_user"))

    def set_owner(
        self,
        session_id: str,
        owner_user: str | None,
        *,
        allow_missing: bool = False,
    ) -> dict[str, Any]:
        """Backfill ownership without bumping ``updated_at``.

        Used once per legacy session when it is first claimed; callers keep the
        existing ordering of the session list.  With ``allow_missing`` a race
        against session deletion returns ``{}`` instead of raising.
        """
        with self._lock_for(session_id):
            try:
                metadata = self.get(session_id)
            except SessionNotFound:
                if allow_missing:
                    return {}
                raise
            metadata["owner_user"] = owner_user
            return self._write_metadata(session_id, metadata)

    # ------------------------------------------------------------ support state
    def load_support_state(self, session_id: str) -> dict[str, Any] | None:
        """Read the project-owned support state; missing/corrupt = legacy lazy init."""
        self.get(session_id)
        path = self._support_state_path(session_id)
        if not path.is_file():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return payload if isinstance(payload, dict) else None

    def save_support_state(self, session_id: str, state: dict[str, Any]) -> dict[str, Any]:
        """Atomically persist support state under the same per-session lock.

        The caller holds the existing worker busy reservation; this lock only
        serialises file writes so a state file can never be half-written.
        """
        if not isinstance(state, dict):
            raise ValueError("support state must be an object")
        with self._lock_for(session_id):
            self.get(session_id)
            path = self._support_state_path(session_id)
            tmp = path.with_name(path.name + f".tmp-{os.getpid()}-{threading.get_ident()}")
            tmp.write_text(
                json.dumps(state, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            tmp.replace(path)
        return state

    # ------------------------------------------------------------ transcript
    def append_message(
        self,
        session_id: str,
        role: str,
        content: str,
        *,
        allow_empty: bool = False,
        **extra: Any,
    ) -> dict[str, Any]:
        # Image-only turns have no text but still carry safe descriptors.  The
        # caller must opt in explicitly so the historical "empty content is a
        # no-op" contract for ordinary text callers is preserved.
        if not content and not allow_empty:
            return {}
        if not content and not (extra.get("attachments") or extra.get("images")):
            return {}
        record = {
            "role": str(role),
            "content": str(content),
            "at": time.time(),
            "message_id": "m-" + uuid.uuid4().hex[:12],
        }
        record.update(extra)
        with self._lock_for(session_id):
            self.get(session_id)
            path = self._transcript_path(session_id)
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        return record

    def transcript(self, session_id: str) -> list[dict[str, Any]]:
        self.get(session_id)
        path = self._transcript_path(session_id)
        if not path.is_file():
            return []
        rows: list[dict[str, Any]] = []
        try:
            for line in path.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                if isinstance(item, dict) and (
                    item.get("content")
                    or item.get("attachments")
                    or item.get("images")
                ):
                    rows.append(item)
        except OSError:
            return rows
        return rows

    def history(self, session_id: str, limit: int = 24) -> list[dict[str, str]]:
        """Build model-safe history.

        Human agent replies are stored as ``role=human`` so they are never
        mistaken for model output.  The model contract only accepts
        ``user`` / ``assistant``; convert a human row into a clearly labelled
        user row (``[人工客服]``) instead of passing an unknown role through.
        The original row keeps its real role and author metadata for the UI.
        """
        return self._project_history(session_id, limit=limit, keep_action=False)

    def scene_history(self, session_id: str, limit: int = 24) -> list[dict[str, Any]]:
        """Narrow routing projection that keeps an assistant structured action.

        Scene routing needs to know whether the last assistant turn explicitly
        asked for a retake (``action=request_closer_photo``).  That action is
        deliberately not part of the model prompt projection in :meth:`history`;
        changing the global projection would leak UI/state metadata into every
        worker prompt.  This method is read-only and mirrors ``history`` except
        for the extra assistant ``action`` key.
        """
        return self._project_history(session_id, limit=limit, keep_action=True)

    def _project_history(
        self, session_id: str, *, limit: int, keep_action: bool
    ) -> list[dict[str, Any]]:
        rows = self.transcript(session_id)
        history: list[dict[str, Any]] = []
        for item in rows:
            role = str(item.get("role"))
            if item.get("interrupted"):
                continue
            content = str(item.get("content") or "")
            if not content:
                # Image-only rows have descriptors for the UI but no safe model
                # text; the following assistant answer carries the context.
                continue
            if role == "human":
                role = "user"
                content = "[人工客服] " + content
            elif role not in {"user", "assistant"}:
                continue
            entry: dict[str, Any] = {"role": role, "content": content}
            if keep_action and role == "assistant":
                action = item.get("action")
                if isinstance(action, str) and action.strip():
                    entry["action"] = action.strip()
            history.append(entry)
        return history[-limit:]

    # ------------------------------------------------------------ files
    def workspace_files(self, session_id: str, limit: int = 500) -> list[dict[str, Any]]:
        self.get(session_id)
        root = self.workspace_path(session_id).resolve()
        files: list[dict[str, Any]] = []
        if not root.is_dir():
            return files
        for path in sorted(root.rglob("*")):
            if not path.is_file():
                continue
            try:
                resolved = path.resolve()
                relative = resolved.relative_to(root)
            except (OSError, ValueError):
                continue
            files.append({"path": relative.as_posix(), "bytes": path.stat().st_size})
            if len(files) >= limit:
                break
        return files

    def resolve_workspace_file(self, session_id: str, relative: str) -> Path:
        self.get(session_id)
        root = self.workspace_path(session_id).resolve()
        target = (root / str(relative or "")).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            raise FileNotFoundError("文件不存在或不属于当前工作区")
        return target
