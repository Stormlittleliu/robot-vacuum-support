-- PostgreSQL schema for the independent knowledge store.
--
-- The core section is applied unconditionally and is idempotent.  The optional
-- vector section is separated by markers so ``KnowledgeStore.migrate()`` can
-- apply it inside a savepoint and keep the core schema usable when the
-- ``vector`` extension is unavailable.  No embedding is generated here.
--
-- Table boundaries:
--   knowledge_models          business model identity (scoping root)
--   knowledge_media           official media metadata + optional bytes
--   knowledge_procedures      indexed procedure/guide records
--   knowledge_steps           ordered steps + media relation
--   knowledge_session_images  per-session image refs (session scoped)
--   knowledge_embeddings      optional pgvector storage (no generation)

CREATE TABLE IF NOT EXISTS knowledge_models (
    model_key TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    source_url TEXT NOT NULL,
    provenance JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS knowledge_media (
    asset_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    mime_type TEXT NOT NULL,
    data BYTEA,
    sha256 TEXT,
    byte_size BIGINT,
    source_url TEXT NOT NULL,
    source_page INTEGER,
    provenance JSONB NOT NULL,
    usage_terms TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT knowledge_media_bytes_consistent CHECK (
        (data IS NULL AND sha256 IS NULL AND byte_size IS NULL)
        OR (data IS NOT NULL AND sha256 IS NOT NULL AND byte_size IS NOT NULL)
    )
);

CREATE INDEX IF NOT EXISTS knowledge_media_sha256_idx
    ON knowledge_media (sha256);

CREATE INDEX IF NOT EXISTS knowledge_media_source_idx
    ON knowledge_media (source_url);

CREATE TABLE IF NOT EXISTS knowledge_procedures (
    model_key TEXT NOT NULL REFERENCES knowledge_models(model_key) ON DELETE CASCADE,
    procedure_key TEXT NOT NULL,
    title TEXT NOT NULL,
    source_url TEXT NOT NULL,
    source_page INTEGER NOT NULL CHECK (source_page >= 1),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (model_key, procedure_key)
);

CREATE INDEX IF NOT EXISTS knowledge_procedures_model_idx
    ON knowledge_procedures (model_key);

CREATE TABLE IF NOT EXISTS knowledge_steps (
    model_key TEXT NOT NULL,
    procedure_key TEXT NOT NULL,
    step_id TEXT NOT NULL,
    position INTEGER NOT NULL CHECK (position >= 1),
    text TEXT NOT NULL,
    media_id TEXT REFERENCES knowledge_media(asset_id) ON DELETE SET NULL,
    PRIMARY KEY (model_key, procedure_key, step_id),
    UNIQUE (model_key, procedure_key, position),
    FOREIGN KEY (model_key, procedure_key)
        REFERENCES knowledge_procedures(model_key, procedure_key)
        ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS knowledge_steps_media_idx
    ON knowledge_steps (media_id);

CREATE TABLE IF NOT EXISTS knowledge_session_images (
    session_id TEXT NOT NULL,
    asset_id TEXT NOT NULL,
    mime_type TEXT NOT NULL,
    data BYTEA NOT NULL,
    sha256 TEXT NOT NULL,
    byte_size BIGINT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (session_id, asset_id)
);

CREATE INDEX IF NOT EXISTS knowledge_session_images_session_idx
    ON knowledge_session_images (session_id, created_at DESC);

-- BEGIN OPTIONAL VECTOR
-- Applied by KnowledgeStore.migrate() in a savepoint.  If the extension is not
-- installed, this whole block rolls back and the core schema stays usable.
CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS knowledge_embeddings (
    asset_id TEXT NOT NULL REFERENCES knowledge_media(asset_id) ON DELETE CASCADE,
    model_key TEXT NOT NULL REFERENCES knowledge_models(model_key) ON DELETE CASCADE,
    embedding vector NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (asset_id, model_key)
);

CREATE INDEX IF NOT EXISTS knowledge_embeddings_model_idx
    ON knowledge_embeddings (model_key);
-- END OPTIONAL VECTOR
