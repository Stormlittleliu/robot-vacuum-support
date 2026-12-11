# -*- coding: utf-8 -*-
"""Build exactly one registered business pack into a neutral v2 artifact.

The legacy build path (``project.py`` / ``modules.artifacts.builder``) is left
untouched.  This adapter creates a short-lived, neutral source project instead
of reusing the checkout's ``project.json``:

* only ``runtime/``, ``product_ui/``, ``requirements*.txt`` and the selected
  ``business/<pack_id>/`` tree are copied into the temporary project; old
  outputs, indexes, data, secrets and unrelated packs are never inputs;
* the generated project metadata points at the spec declared by the selected
  pack's ``pack.json`` (``scenario.spec``), not at an old repository spec;
* ``RVS_BUSINESS_PACK`` is set only around ``build_project`` and restored;
* the emitted v2 manifest keeps the builder's ``business_pack`` identity and
  is extended, at the existing manifest seam, with the selected pack's spec
  path and a deterministic source hash.  The artifact is re-verified with
  ``verify_artifact(require_service=True)`` afterwards, so a manifest that no
  longer matches its bytes fails the build.

The source repository is derived from this file's location.  Tests may pass an
explicit ``repo_root`` to the Python entry point to build from a temp root; the
CLI intentionally has no such flag.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import uuid
import zipfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

# scripts/build_selected_pack.py -> repository root
SCRIPT_ROOT = Path(__file__).resolve().parents[1]
for _path in (SCRIPT_ROOT / "runtime", SCRIPT_ROOT):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from modules.artifacts import project as artifacts_project  # noqa: E402
from modules.artifacts.manifest import hash_tree, verify_artifact  # noqa: E402
from modules.business.errors import PackInvalid  # noqa: E402
from modules.business.manifest import PACK_ID_RE, load_manifest  # noqa: E402
from modules.business.registry import discover_packs  # noqa: E402

PACK_ENV = "RVS_BUSINESS_PACK"
PROJECT_SCHEMA_VERSION = 1

#: Spec-adjacent files the builder knows how to carry into an artifact spec dir.
_SPEC_COMPANIONS = (
    ".pool",
    "prompt.yml",
    "entry.yml",
    "gate.yml",
    "cases.jsonl",
    "state.json",
)
_SCENARIO_RE = re.compile(r"^[^/\\:]+$")


class PackBuildError(ValueError):
    """The selected pack or the build boundary is invalid; fail explicitly."""


# ---------------------------------------------------------------------------
# Selection / boundaries
# ---------------------------------------------------------------------------
def _normalize_pack_id(value: Any) -> str:
    text = str(value or "").strip()
    if not PACK_ID_RE.fullmatch(text):
        raise PackBuildError(
            f"invalid pack id {value!r}; expected lowercase letters/digits/underscore "
            "(2-32 chars, starting with a letter)"
        )
    return text


def _scenario_name(manifest: Any) -> str:
    scenario = str(manifest.scenario.get("name") or "").strip()
    if not scenario or scenario in {".", ".."} or not _SCENARIO_RE.fullmatch(scenario):
        raise PackBuildError(f"pack scenario name is not a safe directory name: {scenario!r}")
    return scenario


def _resolve_pack(repo_root: Path, pack_id: str) -> tuple[Path, Any]:
    """Require a registered, fully valid pack; never fall back to generic."""
    business_root = repo_root / "business"
    if not business_root.is_dir():
        raise PackBuildError(f"business directory is missing under {repo_root}")
    pack_dir = business_root / pack_id
    if not pack_dir.is_dir():
        known = sorted(discover_packs(business_root))
        raise PackBuildError(
            f"unknown business pack {pack_id!r} under {business_root}; "
            f"available: {known or '（无）'}"
        )

    # discover_packs() skips invalid packs, so a present-but-invalid directory
    # would otherwise look "unknown".  Surface the manifest error instead.
    if pack_id not in discover_packs(business_root):
        try:
            load_manifest(pack_dir, expected_pack_id=pack_id, strict_paths=True)
        except PackInvalid as exc:
            raise PackBuildError(f"invalid business pack {pack_id!r}: {exc}") from exc
        raise PackBuildError(
            f"business pack {pack_id!r} is not registered (directory names starting "
            "with '_' or '.' are scaffolding)"
        )

    try:
        manifest = load_manifest(pack_dir, expected_pack_id=pack_id, strict_paths=True)
    except PackInvalid as exc:
        raise PackBuildError(f"invalid business pack {pack_id!r}: {exc}") from exc

    # Static entrypoint checks mirror the registry's loader requirements without
    # importing (and thus executing) business code during a build.
    if not (pack_dir / "__init__.py").is_file():
        raise PackBuildError(
            f"invalid business pack {pack_id!r}: missing __init__.py"
        )
    module_relative = manifest.entrypoint_module.replace(".", "/") + ".py"
    module_path = (pack_dir / module_relative).resolve()
    root = pack_dir.resolve()
    if module_path != root and root not in module_path.parents:
        raise PackBuildError(
            f"invalid business pack {pack_id!r}: entrypoint escapes the pack: "
            f"{manifest.entrypoint_module!r}"
        )
    if not module_path.is_file():
        raise PackBuildError(
            f"invalid business pack {pack_id!r}: entrypoint module is missing: "
            f"{module_relative}"
        )
    return pack_dir, manifest


def _resolve_frontend(repo_root: Path, value: Any) -> Path:
    if value is None:
        candidate = repo_root / "product_ui"
    else:
        candidate = Path(value).expanduser()
        if not candidate.is_absolute():
            candidate = repo_root / candidate
    resolved_repo = repo_root.resolve()
    try:
        candidate = candidate.resolve()
        candidate.relative_to(resolved_repo)
    except (OSError, ValueError) as exc:
        raise PackBuildError(
            f"frontend source must stay inside the repository {resolved_repo}: {value!r}"
        ) from exc
    if not candidate.is_dir():
        raise PackBuildError(f"frontend source is not a directory: {candidate}")
    return candidate


def _repo_root() -> Path:
    return SCRIPT_ROOT


def _resolve_output(output_dir: Any, repo_root: Path) -> tuple[Path, Path]:
    """Return (output, writable parent) without nesting inside source roots."""
    output = Path(output_dir).expanduser().resolve()
    for source in (repo_root / "runtime", repo_root / "product_ui", repo_root / "business"):
        try:
            output.relative_to(source.resolve())
        except ValueError:
            continue
        raise PackBuildError(
            f"output directory must not be inside a build input: {source}"
        )
    parent = output.parent
    parent.mkdir(parents=True, exist_ok=True)
    return output, parent


def _make_temp_project(parent: Path) -> Path:
    """Create the temporary project with default permissions.

    ``tempfile.mkdtemp`` creates mode ``0o700`` directories.  On Windows those
    can receive an ACL that the DSH sandbox cannot write into, so allocate a
    normal directory explicitly and still keep the name unique.
    """
    for _ in range(20):
        candidate = parent / f".rvs-pack-build-{uuid.uuid4().hex}"
        try:
            os.mkdir(candidate)
        except FileExistsError:
            continue
        return candidate
    raise PackBuildError(f"could not allocate a temporary project under {parent}")


@contextmanager
def _selected_pack_env(pack_id: str) -> Iterator[None]:
    """Set RVS_BUSINESS_PACK for the builder and restore the previous value."""
    previous = os.environ.get(PACK_ENV)
    os.environ[PACK_ENV] = pack_id
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop(PACK_ENV, None)
        else:
            os.environ[PACK_ENV] = previous


# ---------------------------------------------------------------------------
# Neutral temporary source project
# ---------------------------------------------------------------------------
def _write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def _read_json(path: Path, field: str) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PackBuildError(f"cannot read {field}: {exc}") from exc
    if not isinstance(data, dict):
        raise PackBuildError(f"{field} must contain a JSON object")
    return data


def _spec_version(spec_path: Path, payload: dict[str, Any]) -> int:
    match = re.fullmatch(r"v(\d+)\.json", spec_path.name)
    if match:
        return int(match.group(1))
    value = payload.get("version")
    if isinstance(value, int) and not isinstance(value, bool) and value >= 1:
        return value
    raise PackBuildError(
        f"cannot infer an integer spec version from {spec_path.name!r}; "
        "rename it to v<N>.json or add an integer 'version'"
    )


def _workflow_names(payload: dict[str, Any]) -> list[str]:
    raw = payload.get("workflows")
    if isinstance(raw, dict):
        return [str(key) for key in raw if str(key).strip()]
    if isinstance(raw, list):
        return [str(item) for item in raw if str(item).strip()]
    return []


def _default_workflow(manifest: Any, payload: dict[str, Any]) -> str:
    workflows = _workflow_names(payload)
    if not workflows:
        raise PackBuildError("pack spec declares no workflows")
    declared = manifest.scenario.get("default_workflow")
    workflow = str(declared or "").strip() or workflows[0]
    if workflow not in workflows:
        raise PackBuildError(
            f"pack default_workflow {workflow!r} is not in spec workflows {workflows}"
        )
    return workflow


def _safe_pack_relative(value: Any, field: str, pack_dir: Path) -> tuple[str, Path]:
    """Validate a declared asset path stays beneath the selected pack."""
    if not isinstance(value, str):
        raise PackBuildError(f"{field} must be a string")
    text = value.strip().replace("\\", "/")
    if not text or text == ".":
        raise PackBuildError(f"{field} must be a non-empty path beneath the pack")
    if text.startswith("/") or re.match(r"^[A-Za-z]:", text):
        raise PackBuildError(f"{field} must be a pack-relative path: {value!r}")
    if ".." in Path(text).parts:
        raise PackBuildError(f"{field} must not contain '..': {value!r}")
    root = pack_dir.resolve()
    target = (pack_dir / text).resolve()
    if target != root and root not in target.parents:
        raise PackBuildError(f"{field} escapes the selected pack: {value!r}")
    return Path(text).as_posix(), target


def _count_files(path: Path) -> int:
    if path.is_file():
        return 1
    return sum(1 for item in path.rglob("*") if item.is_file())


def _collect_packaged_assets(
    *,
    source_pack: Path,
    packaged_pack: Path,
    pack_id: str,
    manifest: Any,
) -> list[dict[str, Any]]:
    """Record declared assets that physically exist inside the selected pack.

    Only ``knowledge_dir``, ``rag_index_dir`` and ``models`` are packaged.  The
    externally provisioned category is intentionally not materialized here and
    must stay explicit in the instance configuration.
    """
    records: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    def add(category: str, value: Any, field: str) -> None:
        relative, source_target = _safe_pack_relative(value, field, source_pack)
        if not source_target.exists():
            # ``models`` may name a model rather than a packaged path.
            return
        packaged_target = packaged_pack / relative
        if not packaged_target.exists():
            raise PackBuildError(
                f"declared asset {field} was not packaged: {relative}"
            )
        key = (category, relative)
        if key in seen:
            return
        seen.add(key)
        artifact_path = f"business/{pack_id}/{relative}"
        records.append(
            {
                "category": category,
                "source": artifact_path,
                "path": artifact_path,
                "files": _count_files(packaged_target),
            }
        )

    for key, category in (("knowledge_dir", "knowledge"), ("rag_index_dir", "rag_index")):
        value = manifest.assets.get(key)
        if value:
            add(category, value, f"assets.{key}")
    for value in manifest.assets.get("models") or ():
        add("models", value, "assets.models")
    return records


def _prepare_project(
    *,
    tmp_root: Path,
    repo_root: Path,
    pack_dir: Path,
    pack_id: str,
    manifest: Any,
    frontend: Path,
) -> dict[str, Any]:
    """Copy only packageable platform inputs + the selected pack into tmp_root."""
    runtime_source = repo_root / "runtime"
    if not runtime_source.is_dir():
        raise PackBuildError(f"runtime directory is missing under {repo_root}")

    # Reuse the builder's own copy/exclusion rules so secrets, caches, venvs and
    # runtime state cannot enter the temporary project by accident.
    artifacts_project._copy_tree(
        runtime_source, tmp_root / "runtime", base=repo_root, scope="runtime"
    )
    artifacts_project._copy_tree(
        frontend, tmp_root / "product_ui", base=repo_root, scope="frontend"
    )

    requirements = sorted(repo_root.glob("requirements*.txt"))
    if not requirements:
        raise PackBuildError(f"no requirements*.txt found under {repo_root}")
    for source in requirements:
        if source.is_file():
            artifacts_project._copy_file(
                source,
                tmp_root / source.name,
                base=repo_root,
                field=f"requirements:{source.name}",
            )

    pack_dest = tmp_root / "business" / pack_id
    artifacts_project._copy_tree(pack_dir, pack_dest, base=repo_root, scope="business")
    # Hash the packaged pack tree (builder exclusions already applied); this is
    # the exact source identity recorded in the emitted v2 manifest.
    source_hash = hash_tree(pack_dest)
    packaged_assets = _collect_packaged_assets(
        source_pack=pack_dir,
        packaged_pack=pack_dest,
        pack_id=pack_id,
        manifest=manifest,
    )

    scenario = _scenario_name(manifest)
    spec_relative = str(manifest.scenario.get("spec") or "").strip()
    spec_source = pack_dir / spec_relative
    if not spec_source.is_file():
        raise PackBuildError(f"pack spec is missing: {spec_relative}")
    payload = _read_json(spec_source, f"pack spec {spec_relative}")
    version = _spec_version(spec_source, payload)
    workflow = _default_workflow(manifest, payload)

    spec_dest = tmp_root / scenario
    spec_dest.mkdir(parents=True, exist_ok=True)
    artifacts_project._copy_file(
        spec_source,
        spec_dest / spec_source.name,
        base=pack_dir,
        field=f"pack.{spec_relative}",
    )
    for name in _SPEC_COMPANIONS:
        companion = spec_source.parent / name
        if companion.is_file():
            artifacts_project._copy_file(
                companion,
                spec_dest / name,
                base=pack_dir,
                field=f"pack.{spec_relative}.{name}",
            )
    _write_json(spec_dest / "active.json", {"version": version, "file": spec_source.name})

    project = {
        "schema": PROJECT_SCHEMA_VERSION,
        "schema_version": PROJECT_SCHEMA_VERSION,
        "name": scenario,
        "scenario": scenario,
        "project_name": f"selected-pack-{pack_id}",
        "spec_root": ".",
        "runtime_source": "runtime",
        "frontend_source": "product_ui",
        "default_workflow": workflow,
        # Neutral lineage: this project was generated from the selected pack,
        # not forked from an old artifact.  The hash covers the packaged pack.
        "source_artifact_id": None,
        "source_content_hash": source_hash,
        "source_schema_version": 2,
        "source_scenario": scenario,
        "source_version": manifest.version,
        "dependencies_not_included": {},
        "needs_configuration": [],
        "required_assets": [],
        "asset_bindings": {},
        "asset_source": {},
        "include_assets": False,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    _write_json(tmp_root / "project.json", project)
    return {
        "scenario": scenario,
        "spec_relative": spec_relative,
        "version": version,
        "default_workflow": workflow,
        "source_hash": source_hash,
        "assets": packaged_assets,
    }


# ---------------------------------------------------------------------------
# Manifest pinning / verification
# ---------------------------------------------------------------------------
def _same_text(left: Any, right: Any) -> bool:
    return str(left or "").strip() == str(right or "").strip()


def _merge_packaged_assets(
    emitted: dict[str, Any], prepared: dict[str, Any], bundle: Path
) -> None:
    """Add declared in-pack assets to the top-level manifest.assets list."""
    existing = emitted.get("assets")
    if existing is None:
        existing = []
    if not isinstance(existing, list) or not all(
        isinstance(item, dict) for item in existing
    ):
        raise PackBuildError("builder manifest.assets must be a list of objects")
    merged = list(existing)
    seen = {
        (str(item.get("category")), str(item.get("path") or item.get("source")))
        for item in merged
    }
    bundle_root = bundle.resolve()
    for record in prepared.get("assets") or ():
        target = (bundle / record["path"]).resolve()
        if target != bundle_root and bundle_root not in target.parents:
            raise PackBuildError(
                f"packaged asset escapes the artifact: {record['path']}"
            )
        if not target.exists():
            raise PackBuildError(f"packaged asset is missing: {record['path']}")
        key = (record["category"], record["path"])
        if key not in seen:
            merged.append(record)
            seen.add(key)
    emitted["assets"] = merged


def _pin_manifest(
    bundle: Path,
    *,
    pack_id: str,
    manifest: Any,
    prepared: dict[str, Any],
) -> dict[str, Any]:
    """Add source identity at the existing manifest seam; never fake fields.

    ``business_pack`` is not covered by ``manifest.checksums`` (checksums cover
    artifact files), so extending it does not change ``content_hash``.  The
    artifact is re-verified immediately afterwards; if a future builder starts
    covering this block, verification fails instead of accepting a mismatch.
    """
    manifest_path = bundle / "manifest.json"
    emitted = _read_json(manifest_path, "emitted manifest.json")
    pack_meta = emitted.get("business_pack")
    if not isinstance(pack_meta, dict):
        raise PackBuildError("builder manifest has no business_pack object")
    if not _same_text(pack_meta.get("pack_id"), pack_id) or pack_meta.get("mode") != "pack":
        raise PackBuildError(
            "builder did not pin the selected pack: "
            f"business_pack={pack_meta!r}, selected={pack_id!r}"
        )
    if not _same_text(pack_meta.get("version"), manifest.version):
        raise PackBuildError(
            f"builder pinned pack version {pack_meta.get('version')!r}, "
            f"expected {manifest.version!r}"
        )
    if not _same_text(pack_meta.get("display_name"), manifest.display_name):
        raise PackBuildError(
            f"builder pinned display_name {pack_meta.get('display_name')!r}, "
            f"expected {manifest.display_name!r}"
        )
    provenance = pack_meta.get("data_provenance")
    expected_kind = manifest.data_provenance.get("kind")
    if (
        not isinstance(provenance, dict)
        or str(provenance.get("kind") or "").strip() != expected_kind
    ):
        raise PackBuildError(
            f"builder pinned data_provenance {provenance!r}, expected kind {expected_kind!r}"
        )

    project = emitted.get("project")
    source_hash = prepared["source_hash"]
    if not isinstance(project, dict) or project.get("source_content_hash") != source_hash:
        raise PackBuildError(
            "builder did not carry the selected pack source hash into manifest.project"
        )

    _merge_packaged_assets(emitted, prepared, bundle)

    pinned = dict(pack_meta)
    pinned.update(
        {
            "source_hash": source_hash,
            "spec": prepared["spec_relative"],
            "spec_source": "pack",
            "scenario": prepared["scenario"],
            "source": f"business/{pack_id}",
        }
    )
    emitted["business_pack"] = pinned
    _write_json(manifest_path, emitted)
    return emitted


def _rewrite_zip(bundle: Path, zip_path: Path) -> None:
    """Keep the convenience zip in sync with the pinned bundle manifest."""
    temp_zip = zip_path.with_name(zip_path.name + ".tmp")
    try:
        with zipfile.ZipFile(temp_zip, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for path in sorted(
                bundle.rglob("*"), key=lambda item: item.relative_to(bundle).as_posix()
            ):
                if path.is_file():
                    archive.write(path, path.relative_to(bundle).as_posix())
        temp_zip.replace(zip_path)
    finally:
        if temp_zip.exists():
            temp_zip.unlink()


# ---------------------------------------------------------------------------
# Public entry points
# ---------------------------------------------------------------------------
def build_selected_pack(
    pack_id: str,
    output_dir: str | Path,
    *,
    repo_root: str | Path | None = None,
    frontend_source: str | Path | None = None,
) -> dict[str, Any]:
    """Build one selected pack and return the emitted manifest + verification.

    ``repo_root`` exists for tests and embedders; the CLI always uses the
    repository derived from this script's location.
    """
    repo = (
        Path(repo_root).expanduser().resolve()
        if repo_root is not None
        else _repo_root().resolve()
    )
    if not repo.is_dir():
        raise PackBuildError(f"repository root is not a directory: {repo}")

    selected = _normalize_pack_id(pack_id)
    pack_dir, pack_manifest = _resolve_pack(repo, selected)
    frontend = _resolve_frontend(repo, frontend_source)
    output, temp_parent = _resolve_output(output_dir, repo)

    tmp_root = _make_temp_project(temp_parent)
    try:
        prepared = _prepare_project(
            tmp_root=tmp_root,
            repo_root=repo,
            pack_dir=pack_dir,
            pack_id=selected,
            manifest=pack_manifest,
            frontend=frontend,
        )
        with _selected_pack_env(selected):
            built = artifacts_project.build_project(
                tmp_root, output, include_assets=False
            )
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)

    bundle = Path(built["bundle"]).resolve()
    emitted = _pin_manifest(
        bundle,
        pack_id=selected,
        manifest=pack_manifest,
        prepared=prepared,
    )
    verification = verify_artifact(bundle, require_service=True)
    if not verification.get("ok") or not verification.get("service_ready"):
        raise PackBuildError(
            "built artifact failed verify_artifact(require_service=True): "
            + "; ".join(verification.get("issues") or ["not service ready"])
        )

    zip_path = Path(built["zip"])
    _rewrite_zip(bundle, zip_path)

    return {
        "status": "built",
        "pack_id": selected,
        "pack_version": pack_manifest.version,
        "display_name": pack_manifest.display_name,
        "data_provenance": dict(pack_manifest.data_provenance),
        "scenario": prepared["scenario"],
        "spec": prepared["spec_relative"],
        "default_workflow": prepared["default_workflow"],
        "source_hash": prepared["source_hash"],
        "artifact": str(bundle),
        "zip": str(zip_path),
        "manifest": emitted,
        "verification": verification,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build one registered business pack into a neutral v2 artifact."
    )
    parser.add_argument("--pack", required=True, help="registered business pack id")
    parser.add_argument("--output", required=True, help="artifact output directory")
    parser.add_argument(
        "--frontend-source",
        help="optional frontend directory; must stay inside this repository",
    )
    args = parser.parse_args(argv)

    try:
        result = build_selected_pack(
            args.pack,
            args.output,
            repo_root=_repo_root(),
            frontend_source=args.frontend_source,
        )
    except (PackBuildError, artifacts_project.ProjectError) as exc:
        print(f"build selected pack failed: {exc}", file=sys.stderr)
        return 2

    summary = {
        "status": result["status"],
        "pack_id": result["pack_id"],
        "pack_version": result["pack_version"],
        "scenario": result["scenario"],
        "spec": result["spec"],
        "source_hash": result["source_hash"],
        "artifact": result["artifact"],
        "zip": result["zip"],
        "service_ready": bool(result["verification"].get("service_ready")),
        "runtime_hash": (result["manifest"].get("runtime") or {}).get("hash"),
        "content_hash": result["manifest"].get("content_hash"),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
