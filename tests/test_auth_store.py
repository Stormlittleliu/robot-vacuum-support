# -*- coding: utf-8 -*-
"""Contract tests for the P3-B1 credential store.

Every case uses a throwaway ``tmp_path`` data root, so the production ``data/``
tree is never read or written.  The tests check the *file* contract as well as
the API: only ``sha256(salt + token)`` may be persisted, and a plaintext token
must never appear in ``users.json``.
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import stat
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from starlette.requests import Request

ROOT = Path(__file__).resolve().parents[1]
for path in (ROOT / "runtime", ROOT):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from modules.instances.runtime import security  # noqa: E402
from modules.instances.runtime.auth_store import (  # noqa: E402
    AuthStore,
    AuthSubject,
)

ADMIN_TOKEN = "legacy-admin-token-for-tests"
ACCESS_TOKEN = "legacy-access-token-for-tests"
SUBJECT_FIELDS = {
    "subject_id",
    "role",
    "source",
    "created_at",
    "expires_at",
    "revoked_at",
}


# -- helpers -------------------------------------------------------------


def users_path(data_root: Path) -> Path:
    return Path(data_root) / "auth" / "users.json"


def read_document(data_root: Path) -> dict:
    return json.loads(users_path(data_root).read_text(encoding="utf-8"))


def make_request(headers: dict[str, str] | None = None) -> Request:
    pairs = [(b"host", b"testserver")]
    for key, value in (headers or {}).items():
        pairs.append((str(key).lower().encode("latin-1"), str(value).encode("latin-1")))
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/api/sessions",
        "headers": pairs,
        "client": ("203.0.113.9", 41000),
        "scheme": "http",
        "server": ("testserver", 80),
        "query_string": b"",
        "root_path": "",
        "http_version": "1.1",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "state": {},
    }
    return Request(scope)


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    for name in ("RVS_ADMIN_TOKEN", "RVS_ACCESS_TOKEN", "RVS_TRUST_PROXY_HEADERS"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def legacy_store(tmp_path: Path, monkeypatch) -> AuthStore:
    monkeypatch.setenv("RVS_ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.setenv("RVS_ACCESS_TOKEN", ACCESS_TOKEN)
    return AuthStore(tmp_path)


# -- legacy bootstrap ----------------------------------------------------


def test_legacy_bootstrap_is_idempotent_and_authenticates(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("RVS_ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.setenv("RVS_ACCESS_TOKEN", ACCESS_TOKEN)

    first = AuthStore(tmp_path)
    second = AuthStore(tmp_path)  # idempotent: same document, no duplicates

    subjects = {subject.subject_id: subject for subject in second.list()}
    assert set(subjects) == {"legacy-admin", "legacy-access"}
    assert subjects["legacy-admin"].role == "admin"
    assert subjects["legacy-admin"].is_admin is True
    assert subjects["legacy-admin"].source == "legacy_env"
    assert subjects["legacy-access"].role == "user"
    assert subjects["legacy-access"].is_admin is False

    assert second.authenticate(ADMIN_TOKEN).subject_id == "legacy-admin"
    assert second.authenticate(ACCESS_TOKEN).subject_id == "legacy-access"
    assert len(read_document(tmp_path)["users"]) == 2
    assert first.list() == second.list()
    stored_text = users_path(tmp_path).read_text(encoding="utf-8")
    assert ADMIN_TOKEN not in stored_text
    assert ACCESS_TOKEN not in stored_text


def test_bootstrap_without_environment_creates_empty_document(tmp_path: Path):
    store = AuthStore(tmp_path)

    assert store.list() == []
    assert users_path(tmp_path).is_file()
    assert read_document(tmp_path) == {"schema_version": 1, "users": []}
    assert store.authenticate("anything") is None


def test_bootstrap_with_only_admin_token(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("RVS_ADMIN_TOKEN", ADMIN_TOKEN)

    store = AuthStore(tmp_path)

    subjects = {subject.subject_id for subject in store.list()}
    assert subjects == {"legacy-admin"}
    assert store.authenticate(ADMIN_TOKEN).is_admin is True


# -- authentication failures --------------------------------------------


def test_wrong_empty_and_none_tokens_are_rejected(legacy_store: AuthStore):
    assert legacy_store.authenticate("wrong-token") is None
    assert legacy_store.authenticate("") is None
    assert legacy_store.authenticate(None) is None


def test_expired_subject_cannot_authenticate(tmp_path: Path):
    store = AuthStore(tmp_path)
    expired, expired_token = store.add(expires_at=time.time() - 60)
    live, live_token = store.add(expires_at=time.time() + 3600)

    assert store.authenticate(expired_token) is None
    assert store.authenticate(live_token).subject_id == live.subject_id
    assert store.get(expired.subject_id).expires_at is not None


def test_iso_and_datetime_expiry_are_normalised(tmp_path: Path):
    store = AuthStore(tmp_path)
    iso = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    iso_subject, iso_token = store.add(expires_at=iso)
    dt_subject, dt_token = store.add(expires_at=datetime.now(timezone.utc) + timedelta(hours=1))

    assert store.authenticate(iso_token).subject_id == iso_subject.subject_id
    assert store.authenticate(dt_token).subject_id == dt_subject.subject_id
    with pytest.raises(ValueError):
        store.add(expires_at="not-a-timestamp")


def test_revoke_blocks_authentication_and_is_idempotent(tmp_path: Path):
    store = AuthStore(tmp_path)
    subject, token = store.add(subject_id="alice", role="user")

    revoked = store.revoke("alice")
    assert revoked.revoked_at is not None
    assert store.authenticate(token) is None

    again = store.revoke("alice")
    assert again.revoked_at == revoked.revoked_at  # original revoke time kept
    assert store.get("alice").revoked_at is not None


def test_rotate_invalidates_the_previous_token(tmp_path: Path):
    store = AuthStore(tmp_path)
    subject, first_token = store.add(subject_id="bob", role="admin")

    second_token = store.rotate("bob")

    assert second_token and second_token != first_token
    assert store.authenticate(first_token) is None
    assert store.authenticate(second_token).subject_id == subject.subject_id
    assert store.authenticate(second_token).is_admin is True
    assert second_token not in users_path(tmp_path).read_text(encoding="utf-8")


def test_rotate_does_not_clear_revocation(tmp_path: Path):
    store = AuthStore(tmp_path)
    store.add(subject_id="carol")
    store.revoke("carol")

    fresh_token = store.rotate("carol")

    assert store.authenticate(fresh_token) is None


def test_unknown_subjects_raise(tmp_path: Path):
    store = AuthStore(tmp_path)
    with pytest.raises(KeyError):
        store.revoke("missing")
    with pytest.raises(KeyError):
        store.rotate("missing")


# -- add / list contract -------------------------------------------------


def test_add_returns_plaintext_once_and_stores_only_a_digest(tmp_path: Path):
    store = AuthStore(tmp_path)

    subject, token = store.add(subject_id="ops-1", role="admin", note="deploy owner")

    assert isinstance(subject, AuthSubject)
    assert subject.subject_id == "ops-1"
    assert subject.role == "admin"
    assert subject.source == "store"
    assert token
    assert store.authenticate(token).subject_id == "ops-1"

    document = read_document(tmp_path)
    entry = next(item for item in document["users"] if item["subject_id"] == "ops-1")
    assert len(entry["token_sha256"]) == 64
    assert entry["token_sha256"] == hashlib.sha256(
        (entry["salt"] + token).encode("utf-8")
    ).hexdigest()
    assert len(entry["salt"]) == 32
    assert entry["source"] == "store"
    assert entry["note"] == "deploy owner"
    assert token not in users_path(tmp_path).read_text(encoding="utf-8")


def test_add_generates_id_and_default_token(tmp_path: Path):
    store = AuthStore(tmp_path)

    subject, token = store.add()

    assert subject.subject_id.startswith("u-")
    assert subject.role == "user"
    assert store.authenticate(token).subject_id == subject.subject_id

    admin_subject, admin_token = store.add(role="admin")
    assert admin_subject.subject_id.startswith("a-")
    assert store.authenticate(admin_token).is_admin is True


def test_add_rejects_duplicate_subject_and_bad_role(tmp_path: Path):
    store = AuthStore(tmp_path)
    store.add(subject_id="dup")

    with pytest.raises(ValueError):
        store.add(subject_id="dup")
    with pytest.raises(ValueError):
        store.add(role="root")


def test_add_from_token_authenticates_the_caller_token(tmp_path: Path):
    store = AuthStore(tmp_path)

    subject = store.add_from_token("migrated", "user", "fixed-migration-token")

    assert subject.source == "store"
    assert store.authenticate("fixed-migration-token").subject_id == "migrated"
    with pytest.raises(ValueError):
        store.add_from_token("migrated", "user", "another-token")
    with pytest.raises(ValueError):
        store.add_from_token("other", "user", "")


def test_list_never_exposes_credential_material(legacy_store: AuthStore):
    names = {field.name for field in dataclasses.fields(AuthSubject)}
    assert names == SUBJECT_FIELDS

    for subject in legacy_store.list():
        assert not hasattr(subject, "token_sha256")
        assert not hasattr(subject, "salt")
        assert not hasattr(subject, "token")


def test_mutations_keep_legacy_subjects(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("RVS_ADMIN_TOKEN", ADMIN_TOKEN)
    store = AuthStore(tmp_path)

    store.add(subject_id="alice")

    subjects = {subject.subject_id for subject in store.list()}
    assert subjects == {"legacy-admin", "alice"}
    assert store.authenticate(ADMIN_TOKEN).subject_id == "legacy-admin"


# -- file hygiene --------------------------------------------------------


def test_file_and_directory_modes_are_restrictive(tmp_path: Path):
    store = AuthStore(tmp_path)
    store.add(subject_id="alice")

    path = users_path(tmp_path)
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert path.is_file()
    assert list(path.parent.glob(".users.json.tmp-*")) == []


def test_atomic_rewrites_leave_a_valid_document(tmp_path: Path):
    store = AuthStore(tmp_path)
    for index in range(5):
        store.add(subject_id=f"user-{index}")

    document = json.loads(users_path(tmp_path).read_text(encoding="utf-8"))
    assert document["schema_version"] == 1
    assert len(document["users"]) == 5
    assert {item["subject_id"] for item in document["users"]} == {
        f"user-{index}" for index in range(5)
    }


def test_concurrent_adds_do_not_lose_updates(tmp_path: Path):
    store = AuthStore(tmp_path)
    per_thread = 4
    workers = 4

    def add_batch(worker: int) -> None:
        for index in range(per_thread):
            store.add(subject_id=f"w{worker}-{index}")

    with ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(add_batch, range(workers)))

    document = read_document(tmp_path)
    subjects = {item["subject_id"] for item in document["users"]}
    assert subjects == {
        f"w{worker}-{index}"
        for worker in range(workers)
        for index in range(per_thread)
    }
    assert len(document["users"]) == workers * per_thread
    for worker in range(workers):
        assert store.get(f"w{worker}-0") is not None


def test_corrupt_document_is_backed_up_and_rebuilt(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("RVS_ADMIN_TOKEN", ADMIN_TOKEN)
    auth_dir = tmp_path / "auth"
    auth_dir.mkdir(parents=True, exist_ok=True)
    (auth_dir / "users.json").write_text("{ this is not json", encoding="utf-8")

    store = AuthStore(tmp_path)

    backups = list(auth_dir.glob("users.json.corrupt-*"))
    assert len(backups) == 1
    assert "{ this is not json" in backups[0].read_text(encoding="utf-8")
    assert store.authenticate(ADMIN_TOKEN).subject_id == "legacy-admin"
    document = json.loads((auth_dir / "users.json").read_text(encoding="utf-8"))
    assert [item["subject_id"] for item in document["users"]] == ["legacy-admin"]


def test_schema_mismatch_is_treated_as_corrupt(tmp_path: Path):
    auth_dir = tmp_path / "auth"
    auth_dir.mkdir(parents=True, exist_ok=True)
    (auth_dir / "users.json").write_text(
        json.dumps({"schema_version": 999, "users": []}), encoding="utf-8"
    )

    store = AuthStore(tmp_path)

    assert store.list() == []
    assert list(auth_dir.glob("users.json.corrupt-*"))


# -- subject helpers in security.py -------------------------------------


def test_authenticate_admin_requires_an_admin_subject(legacy_store: AuthStore):
    admin_request = make_request({"authorization": f"Bearer {ADMIN_TOKEN}"})
    access_request = make_request({"authorization": f"Bearer {ACCESS_TOKEN}"})

    assert security.authenticate_admin(admin_request, legacy_store).is_admin is True
    assert security.authenticate_admin(access_request, legacy_store) is None
    assert security.authenticate_admin(admin_request, None) is None
    assert security.authenticate_admin(make_request(), legacy_store) is None
    assert security.authenticate_admin(
        make_request({"authorization": "Bearer wrong"}), legacy_store
    ) is None


def test_authenticate_access_accepts_any_live_subject(legacy_store: AuthStore):
    access_request = make_request({"authorization": f"Bearer {ACCESS_TOKEN}"})
    cookie_request = make_request({"cookie": f"rvs_access_token={ADMIN_TOKEN}"})
    revoked_request = make_request({"authorization": "Bearer nope"})

    assert security.authenticate_access(access_request, legacy_store).role == "user"
    # The existing credential reader also accepts the access cookie.
    assert security.authenticate_access(cookie_request, legacy_store).role == "admin"
    assert security.authenticate_access(revoked_request, legacy_store) is None
    assert security.authenticate_access(access_request, None) is None
