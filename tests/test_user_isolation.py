# -*- coding: utf-8 -*-
"""Session-ownership isolation contract for ``SessionStore`` (4.3).

These tests cover the store-level primitive only: ownership recorded in
``session.json``, owner-filtered listing, legacy backfill and the pure
``visible_to`` predicate.  They never start the product server, a worker, a
model or the network; every store is rooted in ``tmp_path``.  HTTP-level
authorization (401/403 on routes) is covered by the deployment tests owned by
another change.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / "runtime"
if str(RUNTIME) not in sys.path:
    sys.path.insert(0, str(RUNTIME))

from modules.instances.runtime.store import (  # noqa: E402
    DEFAULT_LEGACY_OWNER,
    LEGACY_OWNER_ENV,
    SessionNotFound,
    SessionStore,
    visible_to as visible_to_pure,
)


class FakeConfig:
    """Minimal instance config: SessionStore only needs identity + roots."""

    instance_id = "inst-isolation-test"
    artifact_id = "art-isolation-test"
    scenario = "robot_vacuum"

    def __init__(self, root: Path):
        self.sessions_root = root / "sessions"
        self.storage_root = root


def _store(tmp_path: Path, monkeypatch, legacy_owner: str | None = None) -> SessionStore:
    if legacy_owner is None:
        monkeypatch.delenv(LEGACY_OWNER_ENV, raising=False)
    else:
        monkeypatch.setenv(LEGACY_OWNER_ENV, legacy_owner)
    return SessionStore(FakeConfig(tmp_path))


def _ids(rows: list[dict]) -> list[str]:
    return [row["session_id"] for row in rows]


def _metadata(store: SessionStore, session_id: str) -> dict:
    path = store.session_root(session_id) / "session.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _assert_updated_at_desc(rows: list[dict]) -> None:
    stamps = [float(row["updated_at"]) for row in rows]
    assert stamps == sorted(stamps, reverse=True)


# ---------------------------------------------------------------- isolation
def test_two_users_cannot_see_each_others_sessions(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    alice = store.create(workflow="agent", owner_user="alice")["session_id"]
    bob = store.create(workflow="agent", owner_user="bob")["session_id"]

    assert _ids(store.list("alice")) == [alice]
    assert _ids(store.list("bob")) == [bob]
    assert store.list("carol") == []
    _assert_updated_at_desc(store.list("alice"))

    # get() keeps its historical semantics: no ownership gate, no 401.
    assert store.get(bob)["session_id"] == bob
    assert store.get(alice)["owner_user"] == "alice"


def test_admin_view_none_sees_every_owned_session(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    alice = store.create(owner_user="alice")["session_id"]
    bob = store.create(owner_user="bob")["session_id"]
    legacy = store.create()["session_id"]

    admin = store.list(None)
    assert set(_ids(admin)) == {alice, bob, legacy}
    _assert_updated_at_desc(admin)
    # The no-argument call is the same admin/system view (old signature).
    assert set(_ids(store.list())) == {alice, bob, legacy}


# ------------------------------------------------------------------- legacy
def test_legacy_session_is_visible_only_to_the_legacy_owner(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    assert store.legacy_owner == DEFAULT_LEGACY_OWNER

    legacy = store.create("agent")["session_id"]
    assert store.owner_of(legacy) == ""

    assert _ids(store.list(DEFAULT_LEGACY_OWNER)) == [legacy]
    assert store.list("alice") == []


def test_legacy_owner_env_overrides_the_default(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch, legacy_owner="ops-seed")
    assert store.legacy_owner == "ops-seed"

    legacy = store.create()["session_id"]
    assert _ids(store.list("ops-seed")) == [legacy]
    assert store.list(DEFAULT_LEGACY_OWNER) == []

    # A session with an explicit owner is never treated as legacy.
    owned = store.create(owner_user="alice")["session_id"]
    assert _ids(store.list("ops-seed")) == [legacy]
    assert _ids(store.list("alice")) == [owned]


# --------------------------------------------------------- backwards compat
def test_old_create_signatures_still_work_and_record_null_owner(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    plain = store.create()
    positional = store.create("agent")

    assert plain["owner_user"] is None
    assert positional["owner_user"] is None
    assert positional["workflow"] == "agent"

    for session_id in (plain["session_id"], positional["session_id"]):
        raw = _metadata(store, session_id)
        assert "owner_user" in raw
        assert raw["owner_user"] is None

    # Old callers list everything; visibility for real users is unchanged.
    assert set(_ids(store.list())) == {plain["session_id"], positional["session_id"]}


# ----------------------------------------------------------------- set_owner
def test_set_owner_backfills_without_bumping_updated_at(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    session_id = store.create(workflow="agent")["session_id"]
    before = _metadata(store, session_id)

    returned = store.set_owner(session_id, "alice")
    after = _metadata(store, session_id)

    assert returned["owner_user"] == "alice"
    assert after["owner_user"] == "alice"
    assert after["updated_at"] == before["updated_at"]
    assert after["created_at"] == before["created_at"]
    assert store.get(session_id)["owner_user"] == "alice"
    assert store.owner_of(session_id) == "alice"

    # Claimed legacy session moves from the legacy view to the new owner.
    assert _ids(store.list("alice")) == [session_id]
    assert store.list("bob") == []
    assert store.list(DEFAULT_LEGACY_OWNER) == []


def test_set_owner_allow_missing_returns_empty_dict(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)

    assert store.set_owner("s-doesnotexist", "alice", allow_missing=True) == {}
    # Invalid ids are "missing" for this helper as well; it never creates.
    assert store.set_owner("bad/id", "alice", allow_missing=True) == {}

    with pytest.raises(SessionNotFound):
        store.set_owner("s-doesnotexist", "alice")


# --------------------------------------------------------------- visible_to
def test_visible_to_matrix(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)

    owned_alice = {"owner_user": "alice", "session_id": "s-a"}
    owned_bob = {"owner_user": "bob", "session_id": "s-b"}
    legacy_empty = {"session_id": "s-c"}
    legacy_null = {"owner_user": None, "session_id": "s-d"}

    # Admin/system sees everything, including legacy.
    for metadata in (owned_alice, owned_bob, legacy_empty, legacy_null):
        assert store.visible_to(metadata, None) is True

    # Owners only see their own sessions.
    assert store.visible_to(owned_alice, "alice") is True
    assert store.visible_to(owned_alice, "bob") is False
    assert store.visible_to(owned_bob, "alice") is False

    # Legacy sessions are visible only to the configured legacy owner.
    assert store.visible_to(legacy_empty, DEFAULT_LEGACY_OWNER) is True
    assert store.visible_to(legacy_null, DEFAULT_LEGACY_OWNER) is True
    assert store.visible_to(legacy_empty, "alice") is False
    assert store.visible_to(legacy_null, "alice") is False

    # The module-level predicate is pure and defaults to the documented owner.
    assert visible_to_pure(owned_alice, "alice") is True
    assert visible_to_pure(legacy_empty, DEFAULT_LEGACY_OWNER) is True
    assert visible_to_pure(legacy_empty, "alice") is False
    # An empty legacy owner never grants access.
    assert visible_to_pure(legacy_empty, "alice", legacy_owner="") is False
    assert visible_to_pure(legacy_empty, "", legacy_owner="") is False
