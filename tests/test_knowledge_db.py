# -*- coding: utf-8 -*-
"""Contracts for the independent PostgreSQL/pgvector knowledge store.

Unit tests in this module run with **no database and no psycopg**: the store's
lazy import and SQL/validation contracts are exercised with a recording fake
connection.  The one ``real_db`` test is opt-in through
``RVS_KNOWLEDGE_TEST_DSN`` and is skipped otherwise; that skip is reported
separately from the unit result.

The catalog is business data (``business/robot_vacuum/knowledge/catalog-v1.json``)
and is checked against the official-source contract here.  No customer photo,
external image or network call is used.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import shutil
import sys
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for path in (ROOT / "runtime", ROOT):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from modules.knowledge import store as store_module  # noqa: E402
from modules.knowledge.store import (  # noqa: E402
    KnowledgeCatalogError,
    KnowledgeDependencyError,
    KnowledgeStore,
)

CATALOG_PATH = ROOT / "business" / "robot_vacuum" / "knowledge" / "catalog-v1.json"
SCHEMA_PATH = ROOT / "runtime" / "modules" / "knowledge" / "schema.sql"
COMPOSE_PATH = ROOT / "deploy" / "compose.knowledge.yml"

OFFICIAL_T4_URL = (
    "https://files.roborock.com/uploadImages/images/upload/File/"
    "%E7%9F%B3%E5%A4%B4%E6%89%AB%E5%9C%B0%E6%9C%BA%E5%99%A8%E4%BA%BAT4.pdf"
)
MIJIA_1C_URL = "https://www.mi.com/tw/mi-robot-vacuum-mop-combo-1c/"
T4_MODEL = "roborock-t4"
MIJIA_MODEL = "mijia-1c"
T4_PROCEDURE = "side-brush-replacement"
REAL_DSN = os.environ.get("RVS_KNOWLEDGE_TEST_DSN", "").strip()


# ---------------------------------------------------------------------------
# Recording fake database
# ---------------------------------------------------------------------------


class FakeCursor:
    def __init__(self, db: "FakeDB") -> None:
        self.db = db
        self.rows: list[object] = []

    def __enter__(self) -> "FakeCursor":
        return self

    def __exit__(self, *exc_info: object) -> bool:
        return False

    def execute(self, sql: str, params: object = None) -> None:
        normalized = " ".join(str(sql).split())
        self.db.statements.append((normalized, params))
        if self.db.fail_vector and "CREATE EXTENSION" in normalized:
            raise RuntimeError("vector extension unavailable")
        if "FROM knowledge_procedures" in normalized:
            self.rows = list(self.db.procedure_rows)
        elif "FROM knowledge_steps" in normalized:
            self.rows = list(self.db.step_rows)
        elif "FROM knowledge_media" in normalized:
            self.rows = list(self.db.media_rows)
        elif "FROM knowledge_session_images" in normalized:
            self.rows = list(self.db.image_rows)
        else:
            self.rows = []

    def fetchone(self) -> object | None:
        return self.rows[0] if self.rows else None

    def fetchall(self) -> list[object]:
        return list(self.rows)


class FakeConnection:
    def __init__(self, db: "FakeDB") -> None:
        self.db = db
        self.commits = 0
        self.rollbacks = 0
        self.closed = 0

    def cursor(self, *args: object, **kwargs: object) -> FakeCursor:
        return FakeCursor(self.db)

    def commit(self) -> None:
        self.commits += 1

    def rollback(self) -> None:
        self.rollbacks += 1

    def close(self) -> None:
        self.closed += 1


class FakeDB:
    def __init__(self) -> None:
        self.statements: list[tuple[str, object]] = []
        self.procedure_rows: list[object] = []
        self.step_rows: list[object] = []
        self.media_rows: list[object] = []
        self.image_rows: list[object] = []
        self.fail_vector = False
        self.connection: FakeConnection | None = None

    def connect(self) -> FakeConnection:
        self.connection = FakeConnection(self)
        return self.connection


def fake_store(monkeypatch: pytest.MonkeyPatch, db: FakeDB) -> KnowledgeStore:
    store = KnowledgeStore("postgresql://example.invalid/knowledge")
    monkeypatch.setattr(store, "_connect", db.connect)
    return store


def repo_catalog() -> dict:
    return json.loads(CATALOG_PATH.read_text(encoding="utf-8"))


def _statements(db: FakeDB, marker: str) -> list[tuple[str, object]]:
    return [(sql, params) for sql, params in db.statements if marker in sql]


# ---------------------------------------------------------------------------
# Lazy dependency / constructor
# ---------------------------------------------------------------------------


def test_importing_the_store_does_not_import_psycopg() -> None:
    # The module is imported at file import time above; if it had a top-level
    # ``import psycopg`` this test module would not even collect in the
    # acceptance environment (psycopg is intentionally not installed there).
    assert callable(store_module._load_psycopg)
    store = KnowledgeStore("postgresql://example.invalid/knowledge")
    assert store.dsn == "postgresql://example.invalid/knowledge"


def test_missing_psycopg_raises_an_explicit_dependency_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "psycopg", None)
    store = KnowledgeStore("postgresql://example.invalid/knowledge")
    with pytest.raises(KnowledgeDependencyError) as excinfo:
        store._connect()
    assert "psycopg" in str(excinfo.value)


def test_blank_dsn_is_rejected() -> None:
    with pytest.raises(ValueError):
        KnowledgeStore("   ")


# ---------------------------------------------------------------------------
# Migration
# ---------------------------------------------------------------------------


def test_migrate_applies_core_schema_and_isolates_vector_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = FakeDB()
    db.fail_vector = True
    store = fake_store(monkeypatch, db)

    store.migrate()

    statements = [sql for sql, _params in db.statements]
    core = next(sql for sql in statements if "CREATE TABLE IF NOT EXISTS knowledge_media" in sql)
    assert "CREATE TABLE IF NOT EXISTS knowledge_procedures" in core
    assert "CREATE TABLE IF NOT EXISTS knowledge_session_images" in core
    assert "CREATE EXTENSION" not in core
    assert any("CREATE EXTENSION IF NOT EXISTS vector" in sql for sql in statements)
    assert "ROLLBACK TO SAVEPOINT knowledge_vector" in statements
    assert "RELEASE SAVEPOINT knowledge_vector" in statements
    assert db.connection is not None
    assert db.connection.commits == 1
    assert db.connection.closed == 1


def test_migrate_keeps_vector_block_when_extension_is_available(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = FakeDB()
    store = fake_store(monkeypatch, db)

    store.migrate()

    statements = [sql for sql, _params in db.statements]
    assert any("CREATE TABLE IF NOT EXISTS knowledge_embeddings" in sql for sql in statements)
    assert "ROLLBACK TO SAVEPOINT knowledge_vector" not in statements
    assert "RELEASE SAVEPOINT knowledge_vector" in statements
    assert db.connection is not None
    assert db.connection.commits == 1


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------


def test_find_procedure_returns_the_exact_contract_from_one_select(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = FakeDB()
    # One LEFT JOIN row per ordered step; the procedure columns repeat.
    db.procedure_rows = [
        (
            T4_MODEL,
            T4_PROCEDURE,
            "T4 边刷更换（官方说明书第 14 页 / PDF 第 16 页）",
            OFFICIAL_T4_URL,
            16,
            "step-1",
            "关机并断开电源。",
            None,
        ),
        (
            T4_MODEL,
            T4_PROCEDURE,
            "T4 边刷更换（官方说明书第 14 页 / PDF 第 16 页）",
            OFFICIAL_T4_URL,
            16,
            "step-2",
            "用十字螺丝刀拧下固定螺丝。",
            "media-brush",
        ),
    ]
    store = fake_store(monkeypatch, db)

    result = store.find_procedure(T4_MODEL, T4_PROCEDURE)

    assert result == {
        "model_key": T4_MODEL,
        "procedure_key": T4_PROCEDURE,
        "title": "T4 边刷更换（官方说明书第 14 页 / PDF 第 16 页）",
        "source_url": OFFICIAL_T4_URL,
        "source_page": 16,
        "steps": [
            {"id": "step-1", "text": "关机并断开电源。", "media_id": ""},
            {"id": "step-2", "text": "用十字螺丝刀拧下固定螺丝。", "media_id": "media-brush"},
        ],
    }
    selects = [(sql, params) for sql, params in db.statements if "SELECT" in sql]
    assert len(selects) == 1
    assert "LEFT JOIN knowledge_steps" in selects[0][0]
    assert selects[0][1] == (T4_MODEL, T4_PROCEDURE)
    assert db.connection is not None
    assert db.connection.commits == 1


def test_find_procedure_without_steps_returns_empty_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = FakeDB()
    db.procedure_rows = [
        (
            T4_MODEL,
            T4_PROCEDURE,
            "T4 边刷更换（官方说明书第 14 页 / PDF 第 16 页）",
            OFFICIAL_T4_URL,
            16,
            None,
            None,
            None,
        )
    ]
    store = fake_store(monkeypatch, db)

    result = store.find_procedure(T4_MODEL, T4_PROCEDURE)

    assert result is not None
    assert result["steps"] == []
    assert result["source_page"] == 16


def test_find_procedure_is_model_scoped_and_missing_returns_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = FakeDB()
    store = fake_store(monkeypatch, db)

    assert store.find_procedure(MIJIA_MODEL, T4_PROCEDURE) is None
    assert _statements(db, "FROM knowledge_procedures")[0][1] == (
        MIJIA_MODEL,
        T4_PROCEDURE,
    )

    db.statements.clear()
    assert store.find_procedure("", T4_PROCEDURE) is None
    assert store.find_procedure(T4_MODEL, "  ") is None
    assert db.statements == []


def test_get_media_returns_id_mime_data_and_none_for_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = FakeDB()
    db.media_rows = [("asset-1", "image/png", memoryview(b"\x89PNG\r\n"))]
    store = fake_store(monkeypatch, db)

    record = store.get_media("asset-1")

    assert record == {"id": "asset-1", "mime_type": "image/png", "data": b"\x89PNG\r\n"}
    assert _statements(db, "FROM knowledge_media")[0][1] == ("asset-1",)

    db.media_rows = []
    assert store.get_media("asset-1") is None
    assert store.get_media("") is None


# ---------------------------------------------------------------------------
# Session images
# ---------------------------------------------------------------------------


def test_put_image_and_get_image_are_parameterised_and_session_scoped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = FakeDB()
    store = fake_store(monkeypatch, db)

    store.put_image("s-1", "asset-1", "image/png", bytearray(b"png-bytes"))

    upsert = _statements(db, "INSERT INTO knowledge_session_images")[0]
    assert "ON CONFLICT (session_id, asset_id) DO UPDATE" in upsert[0]
    params = upsert[1]
    assert params[0] == "s-1"
    assert params[1] == "asset-1"
    assert params[2] == "image/png"
    assert params[3] == b"png-bytes"
    assert params[4] == hashlib.sha256(b"png-bytes").hexdigest()
    assert params[5] == len(b"png-bytes")

    db.image_rows = [("asset-1", "image/png", b"png-bytes")]
    record = store.get_image("s-1", "asset-1")
    assert record == {"id": "asset-1", "mime_type": "image/png", "data": b"png-bytes"}
    assert _statements(db, "FROM knowledge_session_images")[0][1] == ("s-1", "asset-1")

    assert store.get_image("", "asset-1") is None
    assert store.get_image("s-1", "") is None


def test_put_image_rejects_empty_or_non_binary_data(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = FakeDB()
    store = fake_store(monkeypatch, db)

    with pytest.raises(ValueError):
        store.put_image("s-1", "asset-1", "image/png", b"")
    with pytest.raises(TypeError):
        store.put_image("s-1", "asset-1", "image/png", "not-bytes")
    assert db.statements == []


# ---------------------------------------------------------------------------
# Catalog import (SQL level)
# ---------------------------------------------------------------------------


def test_repo_catalog_import_is_parameterised_and_sql_idempotent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = FakeDB()
    store = fake_store(monkeypatch, db)

    result = store.import_catalog(CATALOG_PATH)

    assert result == {"models": 2, "media": 1, "procedures": 1, "steps": 5}
    procedure_writes = _statements(db, "INSERT INTO knowledge_procedures")
    assert len(procedure_writes) == 1
    procedure_sql, procedure_params = procedure_writes[0]
    assert "ON CONFLICT (model_key, procedure_key) DO UPDATE" in procedure_sql
    assert procedure_params[0] == T4_MODEL
    assert procedure_params[1] == T4_PROCEDURE
    assert procedure_params[4] == 16

    step_writes = _statements(db, "INSERT INTO knowledge_steps")
    assert len(step_writes) == 5
    assert [params[3] for _sql, params in step_writes] == [1, 2, 3, 4, 5]
    assert all(params[0] == T4_MODEL and params[1] == T4_PROCEDURE for _sql, params in step_writes)
    assert len(_statements(db, "DELETE FROM knowledge_steps")) == 1

    media_writes = _statements(db, "INSERT INTO knowledge_media")
    assert len(media_writes) == 1
    media_sql, media_params = media_writes[0]
    assert "ON CONFLICT (asset_id) DO UPDATE" in media_sql
    assert "WHEN EXCLUDED.data IS NOT NULL THEN EXCLUDED.data" in media_sql
    assert "COALESCE(EXCLUDED.data, knowledge_media.data)" not in media_sql
    for field in (
        "kind",
        "mime_type",
        "source_url",
        "source_page",
        "provenance",
        "usage_terms",
    ):
        assert (
            f"knowledge_media.{field} IS NOT DISTINCT FROM EXCLUDED.{field}"
            in media_sql
        )
    assert media_params[0] == "roborock-t4-manual-pdf"
    assert media_params[3] is None  # no base_dir => links/metadata only
    assert media_params[9]

    joined_sql = " ".join(sql for sql, _params in db.statements)
    assert "files.roborock.com" not in joined_sql
    assert "T4 边刷更换" not in joined_sql
    assert db.connection is not None
    assert db.connection.commits == 1
    assert db.connection.closed == 1

    # Re-importing emits the same upsert/delete/insert sequence, not duplicate
    # model or procedure inserts.
    second = FakeDB()
    second_store = fake_store(monkeypatch, second)
    assert second_store.import_catalog(CATALOG_PATH) == result
    assert len(second.statements) == len(db.statements)
    assert len(_statements(second, "INSERT INTO knowledge_procedures")) == 1


def test_import_catalog_with_base_dir_imports_opted_in_bytes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    catalog = repo_catalog()
    catalog["media"][0]["file"] = "manual.pdf"
    payload = b"%PDF-1.4 synthetic test page"
    # pytest's tmp_path fixture scans a sandboxed temp root on this Windows
    # host; a workspace-local directory created with normal permissions keeps
    # the test isolated and cleans itself up without touching repository files.
    base_dir = ROOT / "tests" / (".knowledge-media-" + uuid.uuid4().hex)
    base_dir.mkdir()
    try:
        (base_dir / "manual.pdf").write_bytes(payload)
        db = FakeDB()
        store = fake_store(monkeypatch, db)

        result = store.import_catalog(catalog, base_dir=base_dir)

        assert result["media"] == 1
        _sql, media_params = _statements(db, "INSERT INTO knowledge_media")[0]
        assert media_params[3] == payload
        assert media_params[4] == hashlib.sha256(payload).hexdigest()
        assert media_params[5] == len(payload)
    finally:
        shutil.rmtree(base_dir, ignore_errors=True)


def test_import_catalog_rejects_missing_or_escaping_media_before_connecting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    catalog = repo_catalog()
    catalog["media"][0]["file"] = "../escape.pdf"
    store = KnowledgeStore("postgresql://example.invalid/knowledge")

    def must_not_connect() -> None:
        raise AssertionError("validation must finish before opening a connection")

    monkeypatch.setattr(store, "_connect", must_not_connect)
    with pytest.raises(KnowledgeCatalogError):
        store.import_catalog(catalog, base_dir=ROOT)

    catalog["media"][0]["file"] = "does-not-exist.pdf"
    with pytest.raises(KnowledgeCatalogError):
        store.import_catalog(catalog, base_dir=ROOT)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda catalog: catalog.update(schema_version=2),
        lambda catalog: catalog["models"].append(dict(catalog["models"][0])),
        lambda catalog: catalog["media"][0].pop("usage_terms"),
        lambda catalog: catalog["media"][0].update(data="not-allowed"),
        lambda catalog: catalog["procedures"][0].update(source_page=None),
        lambda catalog: catalog["procedures"][0].update(model_key="unknown-model"),
        lambda catalog: catalog["procedures"][0]["steps"].append(
            dict(catalog["procedures"][0]["steps"][0])
        ),
    ],
)
def test_invalid_catalog_is_rejected_before_connecting(
    monkeypatch: pytest.MonkeyPatch,
    mutate,
) -> None:
    catalog = repo_catalog()
    mutate(catalog)
    store = KnowledgeStore("postgresql://example.invalid/knowledge")

    def must_not_connect() -> None:
        raise AssertionError("validation must finish before opening a connection")

    monkeypatch.setattr(store, "_connect", must_not_connect)
    with pytest.raises(KnowledgeCatalogError):
        store.import_catalog(catalog)


# ---------------------------------------------------------------------------
# Schema / compose / catalog contracts
# ---------------------------------------------------------------------------


def test_schema_separates_assets_and_has_optional_vector_block() -> None:
    sql = SCHEMA_PATH.read_text(encoding="utf-8")
    core, vector = store_module._split_schema(sql)

    assert "CREATE TABLE IF NOT EXISTS knowledge_media" in core
    assert "data BYTEA" in core
    assert "sha256 TEXT" in core
    assert "provenance JSONB" in core
    assert "CREATE TABLE IF NOT EXISTS knowledge_procedures" in core
    assert "CREATE TABLE IF NOT EXISTS knowledge_steps" in core
    assert "CREATE TABLE IF NOT EXISTS knowledge_session_images" in core
    assert "CREATE INDEX IF NOT EXISTS knowledge_procedures_model_idx" in core
    assert "CREATE INDEX IF NOT EXISTS knowledge_steps_media_idx" in core
    assert "CREATE INDEX IF NOT EXISTS knowledge_session_images_session_idx" in core
    assert "CREATE EXTENSION" not in core
    assert "CREATE EXTENSION IF NOT EXISTS vector" in vector
    assert "embedding vector" in vector


def test_compose_publishes_loopback_and_requires_generated_credentials() -> None:
    compose = COMPOSE_PATH.read_text(encoding="utf-8")

    assert "image: pgvector/pgvector:pg17" in compose
    assert '127.0.0.1:${KNOWLEDGE_DB_PORT:?KNOWLEDGE_DB_PORT is required}:5432' in compose
    assert 'POSTGRES_PASSWORD: "${KNOWLEDGE_DB_PASSWORD:?KNOWLEDGE_DB_PASSWORD is required}"' in compose
    assert 'POSTGRES_USER: "${KNOWLEDGE_DB_USER:?KNOWLEDGE_DB_USER is required}"' in compose
    assert 'name: "${KNOWLEDGE_DB_VOLUME:?KNOWLEDGE_DB_VOLUME must be an explicit volume name}"' in compose
    assert 'restart: "no"' in compose
    assert "password123" not in compose.lower()
    assert "up -d" in compose and "down -v" in compose


def test_catalog_uses_canonical_models_and_official_sources() -> None:
    catalog = repo_catalog()

    assert catalog["schema_version"] == 1
    models = {model["model_key"]: model for model in catalog["models"]}
    assert set(models) == {T4_MODEL, MIJIA_MODEL}
    assert models[T4_MODEL]["source_url"] == OFFICIAL_T4_URL
    assert models[T4_MODEL]["source_page"] == 16
    assert "p14" in models[T4_MODEL]["source_page_label"]
    assert "p15" not in models[T4_MODEL]["source_page_label"]
    assert models[T4_MODEL]["provenance"]["kind"] == "public"
    assert models[MIJIA_MODEL]["source_url"] == MIJIA_1C_URL
    assert models[MIJIA_MODEL]["provenance"]["kind"] == "public"

    procedures = catalog.get("procedures", [])
    t4 = [item for item in procedures if item["model_key"] == T4_MODEL]
    mijia = [item for item in procedures if item["model_key"] == MIJIA_MODEL]
    assert len(t4) == 1
    assert mijia == []
    procedure = t4[0]
    assert procedure["procedure_key"] == T4_PROCEDURE
    assert procedure["source_url"] == OFFICIAL_T4_URL
    assert procedure["source_page"] == 16
    assert "14" in procedure["title"] and "16" in procedure["title"]
    assert "15" not in procedure["title"]
    assert "p14" in procedure["source_page_label"]
    assert "p15" not in procedure["source_page_label"]

    step_text = " ".join(step["text"] for step in procedure["steps"])
    assert "螺丝" in step_text
    assert "清理" in step_text
    assert "拧紧" in step_text
    assert "售后" in step_text
    assert len({step["id"] for step in procedure["steps"]}) == len(procedure["steps"])

    media = {item["asset_id"]: item for item in catalog.get("media", [])}
    manual = media["roborock-t4-manual-pdf"]
    assert manual["mime_type"] == "application/pdf"
    assert manual["source_url"] == OFFICIAL_T4_URL
    assert manual["source_page"] == 16
    assert manual["provenance"]["kind"] == "public"
    assert manual["usage_terms"]
    assert manual["file"].endswith(".pdf")
    assert not (CATALOG_PATH.parent / manual["file"]).exists()
    assert not list(CATALOG_PATH.parent.glob("*.pdf"))


# ---------------------------------------------------------------------------
# Opt-in real PostgreSQL test
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    not REAL_DSN,
    reason=(
        "real PostgreSQL is opt-in: set RVS_KNOWLEDGE_TEST_DSN to a scratch "
        "database (see deploy/compose.knowledge.yml). Unit tests above need no DB."
    ),
)
def test_real_db_migrate_import_media_and_transactional_rollback() -> None:
    """Real database round trip; not run by the unit-only acceptance command."""
    psycopg = pytest.importorskip("psycopg")
    store = KnowledgeStore(REAL_DSN)
    store.migrate()
    store.migrate()  # idempotent

    model_key = "test-knowledge-model"
    procedure_key = "test-knowledge-procedure"
    asset_id = "test-knowledge-media"
    session_id = "test-knowledge-session"
    media_payload = b"\x89PNG\r\n\x1a\nsynthetic-test"
    base_dir = ROOT / "tests" / (".knowledge-real-" + uuid.uuid4().hex)
    base_dir.mkdir()
    (base_dir / "test.png").write_bytes(media_payload)
    catalog = {
        "schema_version": 1,
        "models": [
            {
                "model_key": model_key,
                "display_name": "Test knowledge model",
                "source_url": "https://example.invalid/test-model",
                "provenance": {"kind": "synthetic"},
            }
        ],
        "media": [
            {
                "asset_id": asset_id,
                "kind": "image",
                "mime_type": "image/png",
                "file": "test.png",
                "source_url": "https://example.invalid/test-media.png",
                "source_page": None,
                "provenance": {"kind": "synthetic"},
                "usage_terms": "Synthetic test fixture; never a customer photo.",
            }
        ],
        "procedures": [
            {
                "model_key": model_key,
                "procedure_key": procedure_key,
                "title": "Test procedure",
                "source_url": "https://example.invalid/test-model",
                "source_page": 1,
                "steps": [
                    {"id": "step-1", "text": "Do the test thing.", "media_id": asset_id}
                ],
            }
        ],
    }

    try:
        first = store.import_catalog(catalog, base_dir=base_dir)
        second = store.import_catalog(catalog, base_dir=base_dir)
        assert first == second == {
            "models": 1,
            "media": 1,
            "procedures": 1,
            "steps": 1,
        }

        found = store.find_procedure(model_key, procedure_key)
        assert found is not None
        assert found["source_page"] == 1
        assert found["steps"] == [
            {"id": "step-1", "text": "Do the test thing.", "media_id": asset_id}
        ]
        assert store.find_procedure("other-model", procedure_key) is None

        media = store.get_media(asset_id)
        assert media == {"id": asset_id, "mime_type": "image/png", "data": media_payload}
        assert store.get_media("missing-media") is None

        # Metadata-only re-import with identical identifying metadata keeps
        # the previously stored bytes.
        store.import_catalog(catalog)
        assert store.get_media(asset_id) == media

        # Changing any content-identifying field on a metadata-only import
        # clears data/sha256/byte_size together; the bytes must never be
        # re-labelled under the new metadata.
        changed_metadata = (
            ("kind", "document"),
            ("mime_type", "image/jpeg"),
            ("source_url", "https://example.invalid/changed-media.png"),
            ("source_page", 2),
            ("provenance", {"kind": "synthetic", "note": "changed"}),
            ("usage_terms", "Changed synthetic terms; review required."),
        )
        for field, value in changed_metadata:
            changed = copy.deepcopy(catalog)
            changed["media"][0][field] = value
            store.import_catalog(changed)
            assert store.get_media(asset_id) is None, field
            store.import_catalog(catalog, base_dir=base_dir)
            assert store.get_media(asset_id) == media, field

        # An import that supplies replacement bytes wins even when the new
        # metadata differs.
        replacement = copy.deepcopy(catalog)
        replacement["media"][0]["mime_type"] = "image/jpeg"
        store.import_catalog(replacement, base_dir=base_dir)
        assert store.get_media(asset_id) == {
            "id": asset_id,
            "mime_type": "image/jpeg",
            "data": media_payload,
        }
        store.import_catalog(catalog, base_dir=base_dir)
        assert store.get_media(asset_id) == media

        store.put_image(session_id, asset_id, "image/png", media_payload)
        assert store.get_image(session_id, asset_id) == media
        assert store.get_image("other-session", asset_id) is None

        # A step pointing at an unknown media_id must fail the FK and roll back
        # the whole catalog transaction, including the new procedure.
        bad_catalog = {
            "schema_version": 1,
            "models": [dict(catalog["models"][0])],
            "procedures": [
                {
                    "model_key": model_key,
                    "procedure_key": "test-rollback-procedure",
                    "title": "Rollback procedure",
                    "source_url": "https://example.invalid/test-model",
                    "source_page": 1,
                    "steps": [
                        {
                            "id": "step-1",
                            "text": "Must roll back.",
                            "media_id": "missing-media-id",
                        }
                    ],
                }
            ],
        }
        with pytest.raises(Exception):
            store.import_catalog(bad_catalog)
        assert store.find_procedure(model_key, "test-rollback-procedure") is None
        assert store.find_procedure(model_key, procedure_key) is not None
    finally:
        try:
            with psycopg.connect(REAL_DSN) as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "DELETE FROM knowledge_steps WHERE model_key = %s", (model_key,)
                    )
                    cur.execute(
                        "DELETE FROM knowledge_procedures WHERE model_key = %s",
                        (model_key,),
                    )
                    cur.execute(
                        "DELETE FROM knowledge_session_images WHERE session_id = %s",
                        (session_id,),
                    )
                    cur.execute(
                        "DELETE FROM knowledge_media WHERE asset_id = %s", (asset_id,)
                    )
                    cur.execute(
                        "DELETE FROM knowledge_models WHERE model_key = %s", (model_key,)
                    )
        finally:
            shutil.rmtree(base_dir, ignore_errors=True)
