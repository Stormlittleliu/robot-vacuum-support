# -*- coding: utf-8 -*-
"""Independent knowledge store (PostgreSQL + optional pgvector).

Importing this package is side-effect free: it does not import ``psycopg``,
open a connection, run a migration or read the business catalog.  Callers opt
in by constructing :class:`KnowledgeStore` with their own DSN.
"""
from __future__ import annotations

from modules.knowledge.store import (
    CATALOG_SCHEMA_VERSION,
    PROVENANCE_KINDS,
    SCHEMA_VERSION,
    KnowledgeCatalogError,
    KnowledgeDependencyError,
    KnowledgeStore,
    KnowledgeStoreError,
)

__all__ = [
    "CATALOG_SCHEMA_VERSION",
    "PROVENANCE_KINDS",
    "SCHEMA_VERSION",
    "KnowledgeCatalogError",
    "KnowledgeDependencyError",
    "KnowledgeStore",
    "KnowledgeStoreError",
]
