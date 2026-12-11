#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Operate the independent PostgreSQL/pgvector knowledge store.

The database is optional and separate from the product runtime.  This CLI is
the explicit opt-in surface:

  python scripts/knowledge_db.py migrate --dsn postgresql://...
  python scripts/knowledge_db.py import --dsn postgresql://...
  python scripts/knowledge_db.py import --dsn ... --base-dir /secure/manuals
  python scripts/knowledge_db.py find --dsn ... \
      --model-key roborock-t4 --procedure-key side-brush-replacement
  python scripts/knowledge_db.py get-media --dsn ... \
      --asset-id roborock-t4-manual-pdf --output /tmp/t4-manual.pdf

``--base-dir`` is the opt-in for raw official media.  Without it, only links,
provenance and usage terms are imported; no file is read and no bytes are
stored.  A DSN can also be supplied with ``RVS_KNOWLEDGE_DSN``.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import sys
from pathlib import Path
from typing import Any, Sequence

ROOT = Path(__file__).resolve().parents[1]
for _path in (ROOT / "runtime", ROOT):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from modules.knowledge.store import (  # noqa: E402
    KnowledgeCatalogError,
    KnowledgeStore,
    KnowledgeStoreError,
)

DEFAULT_CATALOG = ROOT / "business" / "robot_vacuum" / "knowledge" / "catalog-v1.json"
DSN_ENV = "RVS_KNOWLEDGE_DSN"


def _dsn(args: argparse.Namespace) -> str:
    value = str(getattr(args, "dsn", "") or os.environ.get(DSN_ENV, "")).strip()
    if not value:
        raise ValueError(f"a PostgreSQL DSN is required (--dsn or {DSN_ENV})")
    return value


def _print(payload: Any) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def _cmd_migrate(args: argparse.Namespace) -> int:
    store = KnowledgeStore(_dsn(args))
    store.migrate()
    _print({"status": "ok", "migrated": True})
    return 0


def _cmd_import(args: argparse.Namespace) -> int:
    store = KnowledgeStore(_dsn(args))
    if not args.no_migrate:
        store.migrate()
    result = store.import_catalog(args.catalog, base_dir=args.base_dir)
    result = {"status": "ok", **result}
    _print(result)
    return 0


def _cmd_find(args: argparse.Namespace) -> int:
    store = KnowledgeStore(_dsn(args))
    result = store.find_procedure(args.model_key, args.procedure_key)
    _print(result)
    return 0


def _cmd_get_media(args: argparse.Namespace) -> int:
    store = KnowledgeStore(_dsn(args))
    record = store.get_media(args.asset_id)
    if record is None:
        _print(None)
        return 0
    data = record["data"]
    if args.output:
        target = Path(args.output)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        _print(
            {
                "id": record["id"],
                "mime_type": record["mime_type"],
                "bytes": len(data),
                "output": str(target),
            }
        )
    else:
        _print(
            {
                "id": record["id"],
                "mime_type": record["mime_type"],
                "bytes": len(data),
                "data_base64": base64.b64encode(data).decode("ascii"),
            }
        )
    return 0


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--dsn",
        default="",
        help=f"PostgreSQL DSN (default: ${DSN_ENV})",
    )
    parser = argparse.ArgumentParser(
        description="Independent PostgreSQL/pgvector knowledge store operations.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    migrate = subparsers.add_parser(
        "migrate", help="apply the idempotent schema", parents=[common]
    )
    migrate.set_defaults(handler=_cmd_migrate)

    import_parser = subparsers.add_parser(
        "import",
        help="upsert the catalog; media bytes require --base-dir",
        parents=[common],
    )
    import_parser.add_argument(
        "--catalog",
        default=str(DEFAULT_CATALOG),
        help=f"catalog JSON (default: {DEFAULT_CATALOG})",
    )
    import_parser.add_argument(
        "--base-dir",
        default=None,
        help="opt-in directory containing local media files; omit to keep links only",
    )
    import_parser.add_argument(
        "--no-migrate",
        action="store_true",
        help="skip the default idempotent migration before importing",
    )
    import_parser.set_defaults(handler=_cmd_import)

    find = subparsers.add_parser("find", help="look up one procedure", parents=[common])
    find.add_argument("--model-key", required=True)
    find.add_argument("--procedure-key", required=True)
    find.set_defaults(handler=_cmd_find)

    get_media = subparsers.add_parser(
        "get-media", help="read one imported media asset", parents=[common]
    )
    get_media.add_argument("--asset-id", required=True)
    get_media.add_argument(
        "--output",
        default="",
        help="write raw bytes to this path; omit to print base64 JSON",
    )
    get_media.set_defaults(handler=_cmd_get_media)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.handler(args))
    except (KnowledgeStoreError, KnowledgeCatalogError, ValueError, OSError) as exc:
        print(f"knowledge_db: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
