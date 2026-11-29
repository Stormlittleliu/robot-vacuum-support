# -*- coding: utf-8 -*-
"""M4.3 user credentials, admin user API and per-user session isolation.

The app is built from a temporary root; no model, network or real credential
file is touched.  Tokens minted in a test exist only inside ``tmp_path``.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
for path in (ROOT / "runtime", ROOT):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from modules.instances.runtime.server import create_app  # noqa: E402

ADMIN_TOKEN = "admin-test-token"
ACCESS_TOKEN = "user-test-token"


class FakeConfig:
    instance_id = "inst-user-test"
    artifact_id = "art-user-test"
    scenario = "robot_vacuum"
    version = 4
    name = "user test"
    port = 8998
    workflows = ["agent"]
    default_workflow = "agent"
    issues = []
    manifest = {}

    def __init__(self, root: Path, host: str = "127.0.0.1"):
        self.host = host
        self.storage_root = root
        self.sessions_root = root / "sessions"
        self.artifact_root = root / "artifact"
        self.runtime_root = root / "artifact" / "runtime"
        self.product_ui_root = ROOT / "product_ui"
        self.model_root = root / "models"
        self.artifact_root.mkdir(parents=True, exist_ok=True)
        self.runtime_root.mkdir(parents=True, exist_ok=True)
        (self.artifact_root / "manifest.json").write_text("{}", encoding="utf-8")
        spec = self.artifact_root / self.scenario
        spec.mkdir(parents=True, exist_ok=True)
        (spec / "active.json").write_text("{}", encoding="utf-8")
        self.model_root.mkdir(parents=True, exist_ok=True)

    def credential_names(self):
        return []

    def required_assets(self):
        return []

    def missing_required_assets(self):
        return []

    def missing_bindings(self):
        return []


def bearer(value: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {value}"}


@pytest.fixture
def app_client(tmp_path, monkeypatch):
    monkeypatch.setenv("RVS_ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.setenv("RVS_ACCESS_TOKEN", ACCESS_TOKEN)
    monkeypatch.delenv("RVS_LEGACY_OWNER", raising=False)
    monkeypatch.delenv("RVS_AUTH_FAIL_LIMIT", raising=False)
    monkeypatch.delenv("RVS_TRUST_PROXY_HEADERS", raising=False)
    app = create_app(FakeConfig(tmp_path))
    with TestClient(app) as client:
        yield app, client, tmp_path


def _create_user(app, subject_id: str, role: str = "user", expires_at=None):
    credentials = app.state.auth_store
    subject, token = credentials.add(
        subject_id=subject_id, role=role, expires_at=expires_at
    )
    return subject, token


def test_admin_user_api_lists_and_never_leaks_hashes(app_client):
    app, api, tmp_path = app_client
    response = api.get("/api/admin/users", headers=bearer(ADMIN_TOKEN))
    assert response.status_code == 200
    users = response.json()["users"]
    ids = {item["subject_id"] for item in users}
    assert {"legacy-admin", "legacy-access"} <= ids
    text = response.text
    assert "token_sha256" not in text and "salt" not in text
    assert ADMIN_TOKEN not in text and ACCESS_TOKEN not in text

    created = api.post(
        "/api/admin/users",
        headers=bearer(ADMIN_TOKEN),
        json={"role": "user", "subject_id": "alice", "note": "测试用户"},
    )
    assert created.status_code == 200, created.text
    payload = created.json()
    assert payload["user"]["subject_id"] == "alice"
    assert payload["user"]["role"] == "user"
    assert payload["token"]
    # The plaintext token is returned once and never stored in clear.
    users_file = tmp_path / "data" / "auth" / "users.json"
    assert users_file.is_file()
    raw = users_file.read_text(encoding="utf-8")
    assert payload["token"] not in raw
    listed = api.get("/api/admin/users", headers=bearer(ADMIN_TOKEN)).json()["users"]
    assert payload["token"] not in json.dumps(listed)

    # Admin endpoints stay admin-only.
    assert api.get("/api/admin/users", headers=bearer(ACCESS_TOKEN)).status_code == 401


def test_user_tokens_authenticate_and_are_isolated(app_client):
    app, api, tmp_path = app_client
    _, alice = _create_user(app, "alice")
    _, bob = _create_user(app, "bob")

    created = api.post("/api/sessions", headers=bearer(alice), json={"workflow": None})
    assert created.status_code == 200, created.text
    session_id = created.json()["session_id"]
    metadata = json.loads(
        (tmp_path / "sessions" / session_id / "session.json").read_text(encoding="utf-8")
    )
    assert metadata["owner_user"] == "alice"

    alice_list = api.get("/api/sessions", headers=bearer(alice)).json()["sessions"]
    bob_list = api.get("/api/sessions", headers=bearer(bob)).json()["sessions"]
    assert {item["session_id"] for item in alice_list} == {session_id}
    assert bob_list == []

    # A guessed id looks like "not found", never "forbidden".
    assert api.get(f"/api/sessions/{session_id}", headers=bearer(bob)).status_code == 404
    assert (
        api.get(f"/api/sessions/{session_id}", headers=bearer(bob)).json()["detail"]["code"]
        == "session_not_found"
    )
    assert api.get(f"/api/sessions/{session_id}", headers=bearer(alice)).status_code == 200
    assert api.get("/api/sessions/s-doesnotexist", headers=bearer(bob)).status_code == 404

    # The admin still sees every session (admin role is never filtered), and the
    # legacy shared token keeps the pre-4.3 view (it is the configured legacy
    # owner, so it sees only what it owns).
    admin_list = api.get("/api/admin/handoff", headers=bearer(ADMIN_TOKEN))
    assert admin_list.status_code == 200
    legacy_list = api.get("/api/sessions", headers=bearer(ACCESS_TOKEN)).json()["sessions"]
    assert legacy_list == []
    admin_all = api.get("/api/sessions", headers=bearer(ADMIN_TOKEN))
    assert admin_all.status_code == 200
    assert {item["session_id"] for item in admin_all.json()["sessions"]} == {session_id}


def test_legacy_sessions_stay_visible_to_the_legacy_owner(app_client):
    app, api, tmp_path = app_client
    created = api.post("/api/sessions", headers=bearer(ACCESS_TOKEN), json={"workflow": None})
    assert created.status_code == 200
    session_id = created.json()["session_id"]
    listed = api.get("/api/sessions", headers=bearer(ACCESS_TOKEN)).json()["sessions"]
    assert {item["session_id"] for item in listed} == {session_id}
    # A pre-4.3 session (no owner field) belongs to RVS_LEGACY_OWNER.
    metadata = json.loads(
        (tmp_path / "sessions" / session_id / "session.json").read_text(encoding="utf-8")
    )
    assert metadata["owner_user"] == "legacy-access"


def test_revoked_expired_and_rotated_tokens_are_rejected(app_client):
    app, api, tmp_path = app_client
    _, alice = _create_user(app, "alice")
    _, carol = _create_user(app, "carol")
    _, dave = _create_user(app, "dave", expires_at=time.time() - 60)
    assert api.get("/api/sessions", headers=bearer(alice)).status_code == 200

    # Revoked: the token stops working immediately and the admin API shows it.
    app.state.auth_store.revoke("alice")
    assert api.get("/api/sessions", headers=bearer(alice)).status_code == 401
    listed = api.get("/api/admin/users", headers=bearer(ADMIN_TOKEN)).json()["users"]
    alice_row = next(item for item in listed if item["subject_id"] == "alice")
    assert alice_row["revoked_at"] is not None

    # Expired: never authenticates, and cannot be rotated back to life.
    assert api.get("/api/sessions", headers=bearer(dave)).status_code == 401
    expired_rotate = api.post(
        "/api/admin/users/dave/rotate", headers=bearer(ADMIN_TOKEN), json={}
    )
    assert expired_rotate.status_code == 409
    assert expired_rotate.json()["detail"]["code"] == "user_expired"

    # Rotated: the old token dies and the new one works.
    new_token = app.state.auth_store.rotate("carol")
    assert new_token != carol
    assert api.get("/api/sessions", headers=bearer(carol)).status_code == 401
    assert api.get("/api/sessions", headers=bearer(new_token)).status_code == 200

    # Revoking an unknown subject is a plain 404.
    assert (
        api.post(
            "/api/admin/users/nobody/revoke",
            headers=bearer(ADMIN_TOKEN),
            json={},
        ).status_code
        == 404
    )


def test_last_admin_cannot_be_revoked(app_client):
    app, api, tmp_path = app_client
    only_admin = api.post(
        "/api/admin/users/legacy-admin/revoke", headers=bearer(ADMIN_TOKEN), json={}
    )
    assert only_admin.status_code == 409
    assert only_admin.json()["detail"]["code"] == "last_admin"
    # With a second admin present the revoke is allowed.
    api.post(
        "/api/admin/users",
        headers=bearer(ADMIN_TOKEN),
        json={"role": "admin", "subject_id": "ops-2"},
    )
    allowed = api.post(
        "/api/admin/users/legacy-admin/revoke", headers=bearer(ADMIN_TOKEN), json={}
    )
    assert allowed.status_code == 200, allowed.text
