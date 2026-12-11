# -*- coding: utf-8 -*-
"""Focused tests for ``scripts/build_selected_pack.py``.

The adapter must build exactly one registered pack from a temporary, neutral
source project: no old ``project.json``, outputs/data/index, unrelated packs or
secrets may leak into the artifact, and switching packs must not change the
runtime hash.  Pack A / Pack B below are minimal generated packs under temp
roots (mirroring ``tests/test_pack_build.py``'s fixture style).
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sys
import uuid
import zipfile
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
for _path in (ROOT / "runtime", ROOT):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from modules.artifacts.manifest import hash_tree, verify_artifact  # noqa: E402
from modules.instances.runtime.assets import resolve_asset_sources  # noqa: E402


def _load_adapter() -> Any:
    path = ROOT / "scripts" / "build_selected_pack.py"
    spec = importlib.util.spec_from_file_location("build_selected_pack_under_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


bsp = _load_adapter()


@pytest.fixture
def tmp_path():
    """Workspace-backed replacement for pytest's 0o700 system-temp fixture.

    Python's ``tempfile``/pytest create mode ``0o700`` directories; under the
    Windows DSH sandbox those can receive an ACL that denies the confined
    process.  A normal-permission directory inside the workspace stays
    writable and is still removed after the test.
    """
    base = ROOT / ".pytest-build-selected-pack"
    base.mkdir(parents=True, exist_ok=True)
    path = base / f"case-{uuid.uuid4().hex}"
    os.mkdir(path)
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)
        try:
            base.rmdir()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Fixtures: minimal packs in a temp repository
# ---------------------------------------------------------------------------
def _write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def _minimal_spec(pack_id: str, description: str | None = None) -> dict[str, Any]:
    return {
        "schema_version": 2,
        "name": pack_id,
        "description": description or f"{pack_id} test spec",
        "kind": "agent",
        "tools": [],
        "system_prompt": f"You are {pack_id}.",
        "prompt": None,
        "cases_path": None,
        "response_format": None,
        "harness": {
            "enable_todo": False,
            "enable_summarization": False,
            "tool_call_limit": None,
            "token_budget": None,
        },
        "policies": None,
        "workflows": {
            "agent": {
                "nodes": [],
                "inputs": [],
                "outputs": [],
                "edges": [["__start__", "agent"], ["agent", "__end__"]],
            }
        },
        "provenance": None,
    }


def _make_pack(
    business_root: Path,
    pack_id: str,
    *,
    version: str = "1.0.0",
    display_name: str | None = None,
    provenance_kind: str = "synthetic",
    inactive_spec: bool = False,
    assets: dict[str, Any] | None = None,
) -> Path:
    display_name = display_name or f"Pack {pack_id}"
    pack_dir = business_root / pack_id
    spec_dir = pack_dir / "spec"
    spec_dir.mkdir(parents=True, exist_ok=True)
    _write_json(spec_dir / "v1.json", _minimal_spec(pack_id))
    if inactive_spec:
        # The selected pack may carry older spec versions; the build must use
        # only the manifest-declared active spec at the artifact root.
        _write_json(spec_dir / "v2.json", _minimal_spec(pack_id, "inactive legacy"))

    _write_json(
        pack_dir / "pack.json",
        {
            "schema_version": 1,
            "pack_id": pack_id,
            "display_name": display_name,
            "version": version,
            "scenario": {
                "name": pack_id,
                "spec": "spec/v1.json",
                "default_workflow": "agent",
            },
            "entrypoint": "plugin:TestPack",
            "tools": [],
            "assets": dict(assets or {}),
            "prompts": {},
            "eval": {},
            "ui": {"title": display_name},
            "data_provenance": {
                "kind": provenance_kind,
                "sources": [{"name": f"{pack_id} fixture", "license": "project-original"}],
                "reviewed_by": None,
                "notes": "test fixture only",
            },
            "capabilities": {"tools": False, "rag": False},
        },
    )
    (pack_dir / "__init__.py").write_text("", encoding="utf-8")
    (pack_dir / "plugin.py").write_text(
        f'class TestPack:\n    pack_id = "{pack_id}"\n\n'
        "    def tools(self, ctx):\n        return []\n",
        encoding="utf-8",
    )
    (pack_dir / "payload.txt").write_text(f"{pack_id} payload\n", encoding="utf-8")
    return pack_dir


def _make_temp_repo(root: Path) -> Path:
    """Create the minimum platform tree plus deliberate legacy/secret decoys."""
    runtime = root / "runtime"
    (runtime / "config").mkdir(parents=True)
    (runtime / "marker.txt").write_text("runtime-v1\n", encoding="utf-8")
    (runtime / "config" / "rag.yml").write_text(
        "embedding_provider: none\n", encoding="utf-8"
    )

    (root / "product_ui").mkdir()
    (root / "product_ui" / "index.html").write_text(
        "<!doctype html><title>platform shell</title>\n", encoding="utf-8"
    )
    (root / "requirements.txt").write_text("fastapi==0.0\n", encoding="utf-8")
    (root / "requirements-dev.txt").write_text("pytest==0.0\n", encoding="utf-8")
    (root / "requirements-docker.txt").write_text("uvicorn==0.0\n", encoding="utf-8")

    business = root / "business"
    business.mkdir()

    # Legacy project metadata / runtime state / assets that must not leak.
    _write_json(
        root / "project.json",
        {"schema": 1, "name": "legacy", "scenario": "legacy"},
    )
    (root / "README.md").write_text("legacy readme must not leak\n", encoding="utf-8")
    (root / ".env").write_text("DEEPSEEK_API_KEY=not-a-real-key\n", encoding="utf-8")
    (root / "instance.json").write_text("{}\n", encoding="utf-8")
    (root / "outputs").mkdir()
    (root / "outputs" / "legacy.json").write_text("{}\n", encoding="utf-8")
    (root / "data").mkdir()
    (root / "data" / "legacy.db").write_text("legacy\n", encoding="utf-8")
    (root / "assets" / "rag_index").mkdir(parents=True)
    (root / "assets" / "rag_index" / "legacy.bin").write_text(
        "legacy index\n", encoding="utf-8"
    )
    (root / "legacy_spec").mkdir()
    (root / "legacy_spec" / "v1.json").write_text("{}\n", encoding="utf-8")
    return business


def _manifest_of(bundle: Path) -> dict[str, Any]:
    return json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------
def test_build_selected_pack_pins_pack_identity_and_source_hash(tmp_path):
    repo = tmp_path / "repo"
    business = _make_temp_repo(repo)
    pack_a = _make_pack(
        business,
        "pack_a",
        version="2.3.4",
        display_name="Pack A",
        inactive_spec=True,
    )
    _make_pack(business, "pack_b", version="9.9.9", display_name="Pack B")

    result = bsp.build_selected_pack("pack_a", tmp_path / "out", repo_root=repo)
    bundle = Path(result["artifact"])
    manifest = _manifest_of(bundle)
    expected_source_hash = hash_tree(pack_a)

    pack_meta = manifest["business_pack"]
    assert pack_meta["pack_id"] == "pack_a"
    assert pack_meta["mode"] == "pack"
    assert pack_meta["version"] == "2.3.4"
    assert pack_meta["display_name"] == "Pack A"
    assert pack_meta["data_provenance"]["kind"] == "synthetic"
    assert pack_meta["source_hash"] == expected_source_hash
    assert pack_meta["spec"] == "spec/v1.json"
    assert pack_meta["spec_source"] == "pack"
    assert pack_meta["scenario"] == "pack_a"
    assert manifest["project"]["source_content_hash"] == expected_source_hash
    assert manifest["name"] == "pack_a"
    assert manifest["version"] == 1

    report = verify_artifact(bundle, require_service=True)
    assert report["ok"] is True
    assert report["service_ready"] is True
    assert report["manifest"]["business_pack"]["source_hash"] == expected_source_hash

    # Only the selected pack tree is present; the sibling pack cannot leak.
    assert (bundle / "business" / "pack_a" / "pack.json").is_file()
    assert sorted(path.name for path in (bundle / "business").iterdir()) == ["pack_a"]
    assert not (bundle / "business" / "pack_b").exists()

    # The artifact spec dir is generated from the manifest-declared active spec.
    assert (bundle / "pack_a" / "active.json").is_file()
    assert (bundle / "pack_a" / "v1.json").is_file()
    assert not (bundle / "pack_a" / "v2.json").exists()

    # Legacy repo inputs are excluded by construction.
    for relative in (
        "project.json",
        "outputs",
        "data",
        "assets",
        "legacy_spec",
        ".env",
        "instance.json",
        "requirements-dev.txt",
        "requirements-docker.txt",
    ):
        assert not (bundle / relative).exists(), relative
    assert "legacy readme" not in (bundle / "README.md").read_text(encoding="utf-8")

    # Convenience zip carries the same pinned manifest.
    with zipfile.ZipFile(result["zip"]) as archive:
        zipped = json.loads(archive.read("manifest.json").decode("utf-8"))
    assert zipped["business_pack"]["source_hash"] == expected_source_hash


def test_bundled_knowledge_asset_is_resolved_from_artifact(tmp_path):
    repo = tmp_path / "repo"
    business = _make_temp_repo(repo)
    pack = _make_pack(
        business,
        "pack_k",
        assets={"knowledge_dir": "knowledge"},
    )
    knowledge = pack / "knowledge"
    knowledge.mkdir()
    (knowledge / "note.txt").write_text("bundled knowledge\n", encoding="utf-8")

    result = bsp.build_selected_pack("pack_k", tmp_path / "out", repo_root=repo)
    bundle = Path(result["artifact"])
    manifest = _manifest_of(bundle)

    records = [
        item for item in manifest["assets"] if item.get("category") == "knowledge"
    ]
    assert len(records) == 1
    assert records[0]["path"] == "business/pack_k/knowledge"
    assert records[0]["source"] == "business/pack_k/knowledge"

    # The real resolver must return exactly the packaged knowledge directory.
    resolved = resolve_asset_sources(bundle, {}, manifest)
    expected = (bundle / "business" / "pack_k" / "knowledge").resolve()
    assert resolved == {"knowledge": expected}
    assert (resolved["knowledge"] / "note.txt").read_text(
        encoding="utf-8"
    ) == "bundled knowledge\n"
    assert verify_artifact(bundle, require_service=True)["service_ready"] is True


def test_declared_models_asset_is_recorded_and_escapes_are_rejected(tmp_path):
    repo = tmp_path / "repo"
    business = _make_temp_repo(repo)
    pack = _make_pack(
        business,
        "pack_m",
        assets={"models": ["models/bge-test"]},
    )
    model = pack / "models" / "bge-test"
    model.mkdir(parents=True)
    (model / "config.json").write_text("{}\n", encoding="utf-8")

    result = bsp.build_selected_pack("pack_m", tmp_path / "out", repo_root=repo)
    bundle = Path(result["artifact"])
    manifest = _manifest_of(bundle)
    records = [item for item in manifest["assets"] if item.get("category") == "models"]
    assert len(records) == 1
    assert records[0]["path"] == "business/pack_m/models/bge-test"
    resolved = resolve_asset_sources(bundle, {}, manifest)
    assert resolved["models"] == (
        bundle / "business" / "pack_m" / "models" / "bge-test"
    ).resolve()
    assert (resolved["models"] / "config.json").is_file()

    for pack_id, value, message in (
        ("escape_rel", "../outside", "must not contain"),
        ("escape_abs", "C:/outside", "pack-relative"),
    ):
        _make_pack(business, pack_id, assets={"models": [value]})
        with pytest.raises(bsp.PackBuildError, match=message):
            bsp.build_selected_pack(
                pack_id, tmp_path / ("out-" + pack_id), repo_root=repo
            )


def test_provisioned_assets_are_not_packaged_or_recorded(tmp_path):
    repo = tmp_path / "repo"
    business = _make_temp_repo(repo)
    _make_pack(
        business,
        "pack_p",
        assets={"provisioned": ["knowledge", "rag_index"]},
    )

    result = bsp.build_selected_pack("pack_p", tmp_path / "out", repo_root=repo)
    bundle = Path(result["artifact"])
    manifest = _manifest_of(bundle)
    assert manifest["assets"] == []
    assert resolve_asset_sources(bundle, {}, manifest) == {}
    assert not (bundle / "business" / "pack_p" / "knowledge").exists()
    assert not (bundle / "business" / "pack_p" / "rag_index").exists()


def test_pack_switch_changes_identity_but_keeps_runtime_hash(tmp_path):
    repo = tmp_path / "repo"
    business = _make_temp_repo(repo)
    _make_pack(business, "pack_a", version="1.2.3", display_name="Pack A")
    _make_pack(business, "pack_b", version="4.5.6", display_name="Pack B")

    result_a = bsp.build_selected_pack("pack_a", tmp_path / "out", repo_root=repo)
    result_b = bsp.build_selected_pack("pack_b", tmp_path / "out", repo_root=repo)
    bundle_a = Path(result_a["artifact"])
    bundle_b = Path(result_b["artifact"])
    manifest_a = _manifest_of(bundle_a)
    manifest_b = _manifest_of(bundle_b)

    assert manifest_a["business_pack"]["pack_id"] == "pack_a"
    assert manifest_b["business_pack"]["pack_id"] == "pack_b"
    assert manifest_a["business_pack"]["version"] == "1.2.3"
    assert manifest_b["business_pack"]["version"] == "4.5.6"
    assert manifest_a["business_pack"]["source_hash"] != manifest_b["business_pack"][
        "source_hash"
    ]

    # The platform runtime is byte-identical across the pack switch.
    assert manifest_a["runtime"]["hash"] == manifest_b["runtime"]["hash"]
    assert manifest_a["content_hash"] != manifest_b["content_hash"]

    assert (bundle_a / "business" / "pack_a").is_dir()
    assert not (bundle_a / "business" / "pack_b").exists()
    assert not (bundle_a / "pack_b").exists()
    assert (bundle_b / "business" / "pack_b").is_dir()
    assert not (bundle_b / "business" / "pack_a").exists()
    assert not (bundle_b / "pack_a").exists()

    for bundle in (bundle_a, bundle_b):
        report = verify_artifact(bundle, require_service=True)
        assert report["ok"] is True and report["service_ready"] is True


def test_unknown_and_invalid_packs_fail_without_creating_output(tmp_path):
    repo = tmp_path / "repo"
    business = _make_temp_repo(repo)
    _make_pack(business, "pack_a")
    output = tmp_path / "out"

    with pytest.raises(bsp.PackBuildError, match="unknown business pack"):
        bsp.build_selected_pack("missing_pack", output, repo_root=repo)
    assert not output.exists()

    with pytest.raises(bsp.PackBuildError, match="invalid pack id"):
        bsp.build_selected_pack("../escape", output, repo_root=repo)
    assert not output.exists()

    # Present directory, but pack.json fails the manifest contract.
    bad_dir = business / "bad_pack"
    bad_dir.mkdir()
    (bad_dir / "spec").mkdir()
    _write_json(bad_dir / "spec" / "v1.json", _minimal_spec("bad_pack"))
    _write_json(
        bad_dir / "pack.json",
        {
            "schema_version": 1,
            "pack_id": "bad_pack",
            "display_name": "Bad Pack",
            "version": "1.0.0",
            "scenario": {"name": "bad_pack", "spec": "spec/v1.json"},
            "entrypoint": "plugin:TestPack",
        },
    )
    (bad_dir / "__init__.py").write_text("", encoding="utf-8")
    (bad_dir / "plugin.py").write_text("class TestPack:\n    pass\n", encoding="utf-8")

    with pytest.raises(bsp.PackBuildError, match="invalid business pack 'bad_pack'"):
        bsp.build_selected_pack("bad_pack", output, repo_root=repo)
    assert not output.exists()

    # Registered manifest, but the declared spec is missing: also invalid.
    _make_pack(business, "missing_spec")
    manifest_path = business / "missing_spec" / "pack.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["scenario"]["spec"] = "spec/v9.json"
    _write_json(manifest_path, manifest)

    with pytest.raises(bsp.PackBuildError, match="invalid business pack 'missing_spec'"):
        bsp.build_selected_pack("missing_spec", output, repo_root=repo)
    assert not output.exists()

    # Registered manifest, but the declared entrypoint module is absent.
    _make_pack(business, "missing_entry")
    (business / "missing_entry" / "plugin.py").unlink()
    with pytest.raises(bsp.PackBuildError, match="invalid business pack 'missing_entry'"):
        bsp.build_selected_pack("missing_entry", output, repo_root=repo)
    assert not output.exists()


def test_frontend_source_is_confined_to_the_repository(tmp_path):
    repo = tmp_path / "repo"
    business = _make_temp_repo(repo)
    _make_pack(business, "pack_a")

    outside = tmp_path / "outside_ui"
    outside.mkdir()
    (outside / "index.html").write_text("outside\n", encoding="utf-8")
    with pytest.raises(bsp.PackBuildError, match="frontend source must stay inside"):
        bsp.build_selected_pack(
            "pack_a",
            tmp_path / "out",
            repo_root=repo,
            frontend_source=outside,
        )

    inside = repo / "custom_ui"
    inside.mkdir()
    (inside / "index.html").write_text("inside custom frontend\n", encoding="utf-8")
    result = bsp.build_selected_pack(
        "pack_a",
        tmp_path / "out",
        repo_root=repo,
        frontend_source=inside,
    )
    bundle = Path(result["artifact"])
    assert (bundle / "product_ui" / "index.html").read_text(
        encoding="utf-8"
    ) == "inside custom frontend\n"
    assert verify_artifact(bundle, require_service=True)["service_ready"] is True


def test_intermediate_project_paths_do_not_invalidate_artifact(tmp_path):
    repo = tmp_path / "repo"
    business = _make_temp_repo(repo)
    _make_pack(business, "pack_a")

    result = bsp.build_selected_pack("pack_a", tmp_path / "out", repo_root=repo)
    bundle = Path(result["artifact"])
    manifest_text = (bundle / "manifest.json").read_text(encoding="utf-8")
    assert str(repo) not in manifest_text
    assert "rvs-pack-build-" not in manifest_text

    # The temporary source project is gone; the artifact must still verify.
    shutil.rmtree(repo)
    report = verify_artifact(bundle, require_service=True)
    assert report["ok"] is True
    assert report["service_ready"] is True


def test_cli_rejects_unknown_pack_explicitly(tmp_path, capsys):
    output = tmp_path / "cli-out"
    code = bsp.main(
        ["--pack", "definitely_not_a_pack", "--output", str(output)]
    )
    captured = capsys.readouterr()
    assert code == 2
    assert "unknown business pack" in captured.err
    assert not output.exists()


def test_cli_builds_a_registered_pack(tmp_path, capsys):
    """The CLI derives its repository from the script location."""
    output = tmp_path / "cli-out"
    code = bsp.main(["--pack", "demo_faq", "--output", str(output)])
    captured = capsys.readouterr()
    assert code == 0, captured.err
    summary = json.loads(captured.out)
    assert summary["pack_id"] == "demo_faq"
    assert summary["service_ready"] is True
    bundle = Path(summary["artifact"])
    manifest = _manifest_of(bundle)
    assert manifest["business_pack"]["pack_id"] == "demo_faq"
    assert manifest["business_pack"]["source_hash"]
    assert manifest["business_pack"]["spec_source"] == "pack"
    assert verify_artifact(bundle, require_service=True)["service_ready"] is True
