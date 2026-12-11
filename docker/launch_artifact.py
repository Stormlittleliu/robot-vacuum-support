# -*- coding: utf-8 -*-
"""Stdlib-only launcher for a prebuilt, read-only v2 artifact.

This is the entrypoint of the ``platform`` Dockerfile target.  It deliberately
depends on no checkout code: the complete artifact is mounted read-only at
``/artifact`` and the matching instance config is mounted read-only at
``/config/instance.json``.  ``/data`` is the only writable volume.

Before starting the artifact's own ``serve.py`` the launcher fails closed on:

* a missing/unreadable manifest, wrong ``schema_version`` or missing
  ``artifact_id``;
* ``runtime.included`` not being exactly ``true``;
* a business pack recorded in the manifest that is not present in the
  artifact (or a manifest without a pack when the ambient
  ``RVS_BUSINESS_PACK`` would otherwise select the source default);
* an instance config whose ``artifact_root`` or ``artifact_id`` does not
  match the mounted manifest;
* an optional pinned ``RVS_ARTIFACT_MANIFEST_SHA256`` mismatch.

Usage:
  python /usr/local/bin/launch_artifact.py
  python /usr/local/bin/launch_artifact.py --check
  python /usr/local/bin/launch_artifact.py --artifact-root /artifact \
      --instance-config /config/instance.json
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_ARTIFACT_ROOT = "/artifact"
DEFAULT_CONFIG_PATH = "/config/instance.json"
DEFAULT_BIND_HOST = "0.0.0.0"
DEFAULT_PORT = 8000
PINNED_SHA_ENV = "RVS_ARTIFACT_MANIFEST_SHA256"
PACK_ENV = "RVS_BUSINESS_PACK"

_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_SHA256_RE = re.compile(r"[0-9a-fA-F]{64}")


class LaunchError(RuntimeError):
    """The artifact/config pair does not satisfy the deployment contract."""


@dataclass(frozen=True)
class LaunchPlan:
    artifact_root: Path
    config_path: Path
    serve_path: Path
    artifact_id: str
    business_pack: str
    manifest_sha256: str
    instance_id: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "artifact_root": str(self.artifact_root),
            "instance_config": str(self.config_path),
            "serve": str(self.serve_path),
            "artifact_id": self.artifact_id,
            "business_pack": self.business_pack,
            "manifest_sha256": self.manifest_sha256,
            "instance_id": self.instance_id,
        }


def _read_json_object(path: Path, label: str) -> dict[str, Any]:
    if not path.is_file():
        raise LaunchError(f"{label} missing: {path}")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise LaunchError(f"cannot read {label}: {exc}") from exc
    if not isinstance(payload, dict):
        raise LaunchError(f"{label} must contain a JSON object")
    return payload


def _resolve_artifact_root(value: str | Path) -> Path:
    root = Path(str(value)).expanduser()
    try:
        root = root.resolve()
    except OSError as exc:
        raise LaunchError(f"cannot resolve artifact root: {exc}") from exc
    if not root.is_dir():
        raise LaunchError(f"artifact root is not a directory: {root}")
    return root


def _declared_artifact_root(config: dict[str, Any], config_path: Path) -> Path:
    value = config.get("artifact_root")
    if not isinstance(value, str) or not value.strip():
        raise LaunchError("instance config artifact_root is missing")
    declared = Path(value.strip()).expanduser()
    if not declared.is_absolute():
        # Match the instance runtime: relative declared paths are relative to
        # the directory containing instance.json.
        declared = config_path.parent / declared
    try:
        return declared.resolve()
    except OSError as exc:
        raise LaunchError(f"cannot resolve instance artifact_root: {exc}") from exc


def _resolve_pack(artifact_root: Path, manifest: dict[str, Any]) -> str:
    """Return the pack id to force, or ``none`` for an artifact without one."""
    pack_meta = manifest.get("business_pack")
    if pack_meta is None:
        return "none"
    if not isinstance(pack_meta, dict):
        raise LaunchError("manifest.business_pack must be an object")

    raw_pack_id = pack_meta.get("pack_id")
    if raw_pack_id is None or not str(raw_pack_id).strip():
        return "none"
    pack_id = str(raw_pack_id).strip()
    if pack_id.lower() == "none":
        return "none"
    if not _ID_RE.fullmatch(pack_id):
        raise LaunchError(f"invalid manifest.business_pack.pack_id: {pack_id!r}")

    # "Known" means the artifact itself carries that pack.  A manifest that
    # names a pack absent from the immutable artifact must not silently load
    # the source default (or any other pack).
    pack_manifest = artifact_root / "business" / pack_id / "pack.json"
    if not pack_manifest.is_file():
        raise LaunchError(
            f"manifest.business_pack {pack_id!r} is not present in the artifact"
        )
    declared = _read_json_object(pack_manifest, f"business pack {pack_id!r}")
    if str(declared.get("pack_id") or "") != pack_id:
        raise LaunchError(
            f"business pack {pack_id!r} has a mismatching pack.json pack_id"
        )
    return pack_id


def _check_pack_env(pack_id: str, pack_env: str | None) -> None:
    if pack_env is None:
        pack_env = os.getenv(PACK_ENV, "")
    value = str(pack_env or "").strip()
    if not value:
        return
    if value.lower() != pack_id.lower():
        raise LaunchError(
            f"{PACK_ENV}={value!r} conflicts with artifact business pack {pack_id!r}"
        )


def _resolve_serve(artifact_root: Path) -> Path:
    serve = artifact_root / "serve.py"
    try:
        resolved = serve.resolve()
    except OSError as exc:
        raise LaunchError(f"cannot resolve artifact serve.py: {exc}") from exc
    try:
        resolved.relative_to(artifact_root)
    except ValueError as exc:
        raise LaunchError("artifact serve.py escapes the artifact root") from exc
    if not resolved.is_file():
        raise LaunchError(f"artifact serve.py missing: {resolved}")
    return resolved


def validate(
    artifact_root: str | Path,
    config_path: str | Path,
    *,
    expected_sha256: str | None = None,
    pack_env: str | None = None,
) -> LaunchPlan:
    """Validate the mounted artifact/config pair without executing anything."""
    root = _resolve_artifact_root(artifact_root)
    config_file = Path(str(config_path)).expanduser()
    try:
        config_file = config_file.resolve()
    except OSError as exc:
        raise LaunchError(f"cannot resolve instance config: {exc}") from exc

    manifest_path = root / "manifest.json"
    try:
        manifest_bytes = manifest_path.read_bytes()
    except OSError as exc:
        raise LaunchError(f"cannot read artifact manifest: {exc}") from exc
    actual_sha256 = hashlib.sha256(manifest_bytes).hexdigest()
    try:
        manifest = json.loads(manifest_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise LaunchError(f"cannot read artifact manifest: {exc}") from exc
    if not isinstance(manifest, dict):
        raise LaunchError("artifact manifest must contain a JSON object")

    if manifest.get("schema_version") != 2:
        raise LaunchError(
            f"artifact schema_version must be 2, got {manifest.get('schema_version')!r}"
        )

    artifact_id = str(manifest.get("artifact_id") or "").strip()
    if not _ID_RE.fullmatch(artifact_id):
        raise LaunchError("artifact manifest.artifact_id is missing or invalid")

    runtime = manifest.get("runtime")
    if not isinstance(runtime, dict) or runtime.get("included") is not True:
        raise LaunchError("artifact manifest.runtime.included must be true")

    serve_path = _resolve_serve(root)
    business_pack = _resolve_pack(root, manifest)
    _check_pack_env(business_pack, pack_env)

    pinned = expected_sha256
    if pinned is None:
        pinned = os.getenv(PINNED_SHA_ENV, "")
    pinned = str(pinned or "").strip()
    if pinned:
        if not _SHA256_RE.fullmatch(pinned):
            raise LaunchError(
                f"{PINNED_SHA_ENV} must be a 64-character hex SHA-256 digest"
            )
        if not hmac.compare_digest(actual_sha256, pinned.lower()):
            raise LaunchError(
                f"artifact manifest sha256 mismatch: expected {pinned.lower()} "
                f"got {actual_sha256}"
            )

    config = _read_json_object(config_file, "instance config")
    if config.get("schema_version") != 1:
        raise LaunchError("instance schema_version must be 1")
    instance_id = str(config.get("instance_id") or "").strip()
    if not _ID_RE.fullmatch(instance_id):
        raise LaunchError("instance config instance_id is missing or invalid")
    config_artifact_id = str(config.get("artifact_id") or "").strip()
    if config_artifact_id != artifact_id:
        raise LaunchError(
            "instance config artifact_id mismatch: "
            f"instance={config_artifact_id!r} manifest={artifact_id!r}"
        )
    declared_root = _declared_artifact_root(config, config_file)
    if declared_root != root:
        raise LaunchError(
            "instance config artifact_root mismatch: "
            f"instance={str(declared_root)!r} mounted={str(root)!r}"
        )

    return LaunchPlan(
        artifact_root=root,
        config_path=config_file,
        serve_path=serve_path,
        artifact_id=artifact_id,
        business_pack=business_pack,
        manifest_sha256=actual_sha256,
        instance_id=instance_id,
    )


def launch(
    plan: LaunchPlan,
    *,
    host: str | None = None,
    port: int | None = None,
    exec_fn: Any = None,
) -> None:
    """Force the validated pack selection and exec the artifact's own serve.py."""
    os.environ[PACK_ENV] = plan.business_pack

    if host is None:
        host = os.getenv("RVS_BIND_HOST", "").strip() or None
    if port is None:
        raw_port = os.getenv("RVS_PORT", "").strip()
        if raw_port:
            try:
                port = int(raw_port)
            except ValueError as exc:
                raise LaunchError(f"RVS_PORT must be an integer: {raw_port!r}") from exc
    argv = [
        sys.executable,
        str(plan.serve_path),
        "--instance-config",
        str(plan.config_path),
    ]
    if host:
        argv.extend(["--host", host])
    if port is not None:
        argv.extend(["--port", str(port)])

    print(
        f"[launcher] artifact={plan.artifact_id} "
        f"pack={plan.business_pack} sha256={plan.manifest_sha256}",
        flush=True,
    )
    runner = exec_fn if exec_fn is not None else os.execv
    runner(sys.executable, argv)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Launch a prebuilt, read-only v2 artifact"
    )
    parser.add_argument(
        "--artifact-root",
        default=os.getenv("RVS_ARTIFACT_ROOT", DEFAULT_ARTIFACT_ROOT),
        help="read-only artifact root (default: /artifact)",
    )
    parser.add_argument(
        "--instance-config",
        default=os.getenv("RVS_INSTANCE_CONFIG", DEFAULT_CONFIG_PATH),
        help="read-only instance.json (default: /config/instance.json)",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="validate and print the resolved launch plan, then exit",
    )
    args = parser.parse_args(argv)

    try:
        plan = validate(args.artifact_root, args.instance_config)
    except LaunchError as exc:
        print(f"[launcher] {exc}", file=sys.stderr)
        return 2

    if args.check:
        print(json.dumps(plan.as_dict(), ensure_ascii=False, indent=2))
        return 0

    try:
        launch(plan)
    except LaunchError as exc:
        print(f"[launcher] {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"[launcher] cannot exec artifact serve.py: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
