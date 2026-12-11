# -*- coding: utf-8 -*-
"""Generate the stdlib ``serve.py`` entry for a service-capable artifact.

The generated file lives at the artifact root.  It adds the product
``artifact/runtime`` directory to ``sys.path`` and imports the real package
``modules.instances.runtime.bootstrap`` / ``.server``.  The product runtime root
is always ``artifact/runtime`` (never the editor repository).  ``core.paths`` is
imported only after ``bootstrap.configure_environment`` applies instance roots.
For selected-pack artifacts the entry also verifies that the imported server
actually loaded the pinned pack instead of silently falling back to generic.
"""
from __future__ import annotations

from pathlib import Path

SERVICE_ENTRY = '''# -*- coding: utf-8 -*-
"""Auto-generated instance product entry (stdlib bootstrap).

Usage:
  python serve.py --instance-config <instances/id/instance.json> [--port N]
  python serve.py --instance-root <instances/id> [--port N]
"""
from __future__ import annotations

import json
import os
import sys

# The artifact tree is program source and must stay byte-for-byte immutable.
sys.dont_write_bytecode = True

import argparse
from pathlib import Path

ARTIFACT_ROOT = Path(__file__).resolve().parent
RUNTIME_ROOT = ARTIFACT_ROOT / "runtime"
PACK_ENV = "RVS_BUSINESS_PACK"
REPO_ROOT_ENV = "RVS_REPO_ROOT"


class ArtifactIdentityError(RuntimeError):
    """The artifact manifest/config pair does not pin one business identity."""


def _pinned_pack_id(artifact_root: Path) -> str | None:
    """Return the pack pinned by a selected-pack manifest, or ``None``.

    Only manifests explicitly marked ``business_pack.spec_source == "pack"``
    are constrained.  Unmarked/legacy manifests keep their previous behavior.
    """
    manifest_path = artifact_root / "manifest.json"
    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise ArtifactIdentityError(f"cannot read artifact manifest: {exc}") from exc
    if not isinstance(payload, dict):
        raise ArtifactIdentityError("artifact manifest must be a JSON object")
    pack_meta = payload.get("business_pack")
    if not isinstance(pack_meta, dict) or pack_meta.get("spec_source") != "pack":
        return None
    pack_id = str(pack_meta.get("pack_id") or "").strip()
    if not pack_id or pack_id.lower() == "none":
        raise ArtifactIdentityError(
            "manifest.business_pack.pack_id is missing for a selected-pack artifact"
        )
    pack_manifest = artifact_root / "business" / pack_id / "pack.json"
    if not pack_manifest.is_file():
        raise ArtifactIdentityError(
            f"manifest business pack {pack_id!r} is not present in the artifact"
        )
    return pack_id


def _guard_shell_pack(pack_id: str) -> None:
    shell_pack = str(os.environ.get(PACK_ENV, "") or "").strip()
    if shell_pack and shell_pack.lower() != pack_id.lower():
        raise ArtifactIdentityError(
            f"{PACK_ENV}={shell_pack!r} conflicts with artifact business pack "
            f"{pack_id!r}"
        )


def _guard_instance_identity(config, pack_id: str, artifact_root: Path) -> None:
    if config.artifact_root != artifact_root:
        raise ArtifactIdentityError(
            "instance config artifact_root mismatch: "
            f"config={str(config.artifact_root)!r} "
            f"artifact={str(artifact_root)!r}"
        )
    env_values = getattr(config, "env_values", {})
    if not isinstance(env_values, dict):
        env_values = {}
    if PACK_ENV in env_values:
        env_pack = str(env_values.get(PACK_ENV) or "").strip()
        if env_pack and env_pack.lower() != pack_id.lower():
            raise ArtifactIdentityError(
                f"environment_file {PACK_ENV}={env_pack!r} conflicts with "
                f"artifact business pack {pack_id!r}"
            )
    if REPO_ROOT_ENV in env_values:
        raw_root = str(env_values.get(REPO_ROOT_ENV) or "").strip()
        try:
            env_root = Path(raw_root).expanduser().resolve() if raw_root else None
        except (OSError, RuntimeError):
            env_root = None
        if env_root != artifact_root:
            raise ArtifactIdentityError(
                f"environment_file {REPO_ROOT_ENV}={raw_root!r} conflicts with "
                f"artifact root {str(artifact_root)!r}"
            )


def _pin_environment(pack_id: str, artifact_root: Path) -> None:
    os.environ[PACK_ENV] = pack_id
    os.environ[REPO_ROOT_ENV] = str(artifact_root)


def _loaded_pack_id(server_module) -> str | None:
    loaded = getattr(server_module, "_BUSINESS_PACK", None)
    manifest = getattr(loaded, "manifest", None)
    pack_id = str(getattr(manifest, "pack_id", "") or "").strip()
    if not pack_id or pack_id.lower() == "none":
        return None
    return pack_id


def _guard_loaded_pack(server_module, pack_id: str) -> None:
    """Reject a generic fallback or a different pack loaded by the server.

    The artifact manifest pin is not enough: ``server`` swallows business-pack
    import failures and falls back to generic mode.  A selected-pack artifact
    must prove that the runtime actually loaded the pinned pack before it
    creates the app.
    """
    loaded_pack = _loaded_pack_id(server_module)
    if loaded_pack is None:
        raise ArtifactIdentityError(
            f"artifact business pack {pack_id!r} was not loaded; "
            "the runtime fell back to generic mode"
        )
    if loaded_pack.lower() != pack_id.lower():
        raise ArtifactIdentityError(
            f"loaded business pack {loaded_pack!r} does not match artifact "
            f"business pack {pack_id!r}"
        )


def main() -> int:
    parser = argparse.ArgumentParser(description="Agent Harness instance product")
    parser.add_argument("--instance-config")
    parser.add_argument("--instance-root")
    parser.add_argument("--host")
    parser.add_argument("--port", type=int)
    args = parser.parse_args()
    if not RUNTIME_ROOT.is_dir():
        print(f"runtime root missing: {RUNTIME_ROOT}", file=sys.stderr)
        return 2
    if str(RUNTIME_ROOT) not in sys.path:
        sys.path.insert(0, str(RUNTIME_ROOT))
    # Package imports: bootstrap/server live under runtime/modules/instances/runtime.
    from modules.instances.runtime.bootstrap import (
        InstanceConfigError,
        configure_environment,
        load_instance_config,
        resolve_instance_config,
    )
    try:
        pinned_pack = _pinned_pack_id(ARTIFACT_ROOT)
        if pinned_pack is not None:
            _guard_shell_pack(pinned_pack)
    except ArtifactIdentityError as exc:
        print(f"artifact identity error: {exc}", file=sys.stderr)
        return 2
    try:
        config_path = resolve_instance_config(
            instance_config=args.instance_config,
            instance_root=args.instance_root,
        )
        config = load_instance_config(config_path)
        if args.port is not None:
            config.port = args.port
        if args.host:
            config.host = args.host
        if pinned_pack is not None:
            _guard_instance_identity(config, pinned_pack, ARTIFACT_ROOT)
        configure_environment(config)
        if pinned_pack is not None:
            _pin_environment(pinned_pack, ARTIFACT_ROOT)
    except ArtifactIdentityError as exc:
        print(f"artifact identity error: {exc}", file=sys.stderr)
        return 2
    except InstanceConfigError as exc:
        print(f"instance config error: {exc}", file=sys.stderr)
        return 2

    # Only now may runtime modules import core.paths / scenario code.
    from modules.instances.runtime import server

    if pinned_pack is not None:
        try:
            _guard_loaded_pack(server, pinned_pack)
        except ArtifactIdentityError as exc:
            print(f"artifact identity error: {exc}", file=sys.stderr)
            return 2

    app = server.create_app(config)
    try:
        import uvicorn
    except ImportError:
        print("uvicorn is required to serve this artifact", file=sys.stderr)
        return 2
    # One process owns the session store and its file locks.  Multiple uvicorn
    # workers would each hold independent in-memory session state, so keep the
    # worker count explicit and let Docker stop signals reach this process.
    uvicorn.run(
        app,
        host=config.host,
        port=config.port,
        workers=1,
        timeout_graceful_shutdown=10,
        access_log=False,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''


def write_service_entry(bundle: str | Path) -> Path:
    """Write ``<bundle>/serve.py``; returns the path.  Does not copy secrets."""
    root = Path(bundle).expanduser().resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"artifact root is not a directory: {root}")
    runtime = root / "runtime"
    if not runtime.is_dir():
        raise FileNotFoundError(f"artifact runtime root is missing: {runtime}")
    target = root / "serve.py"
    target.write_text(SERVICE_ENTRY, encoding="utf-8")
    return target
