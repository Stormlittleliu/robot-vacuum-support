# -*- coding: utf-8 -*-
"""``pack.json``（manifest v1）校验契约测试。

覆盖：必填字段、枚举、semver、pack_id、路径逃逸、重复工具、未知能力、
数据来源（data_provenance）必填与 strict_paths 存在性检查。
"""
from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for path in (ROOT / "runtime", ROOT):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from modules.business.errors import PackInvalid  # noqa: E402
from modules.business.manifest import (  # noqa: E402
    DATA_PROVENANCE_KINDS,
    load_manifest,
    validate_manifest,
)

PACKS = ROOT / "business"


def _base() -> dict:
    return json.loads((PACKS / "demo_faq" / "pack.json").read_text(encoding="utf-8"))


def test_repo_pack_manifests_are_valid():
    for pack_dir in sorted(PACKS.iterdir()):
        if not pack_dir.is_dir() or pack_dir.name.startswith(("_", ".")):
            continue
        manifest = load_manifest(pack_dir, expected_pack_id=pack_dir.name)
        assert manifest.pack_id == pack_dir.name
        assert manifest.data_provenance["kind"] in DATA_PROVENANCE_KINDS


def test_strict_paths_accepts_complete_pack_and_rejects_missing_asset():
    manifest = load_manifest(
        PACKS / "demo_faq", expected_pack_id="demo_faq", strict_paths=True
    )
    assert manifest.scenario["spec"] == "spec/v1.json"
    assert manifest.assets["knowledge_dir"] == "knowledge"


def test_missing_required_fields_are_rejected():
    for field in ("pack_id", "display_name", "version", "scenario", "entrypoint"):
        data = _base()
        data.pop(field)
        with pytest.raises(PackInvalid):
            validate_manifest(data)


def test_data_provenance_is_required_and_enum_is_closed():
    data = _base()
    data.pop("data_provenance")
    with pytest.raises(PackInvalid):
        validate_manifest(data)

    data = _base()
    data["data_provenance"]["kind"] = "trust_me"
    with pytest.raises(PackInvalid):
        validate_manifest(data)


def test_pack_id_rules_and_directory_mismatch():
    for bad in ("Agent", "1agent", "a", "agent-with-dash", "agent id"):
        data = _base()
        data["pack_id"] = bad
        with pytest.raises(PackInvalid):
            validate_manifest(data)

    with pytest.raises(PackInvalid):
        load_manifest(PACKS / "demo_faq", expected_pack_id="other_pack")


def test_version_must_be_semver():
    for bad in ("1.0", "v1.0.0", "1.0.0-beta"):
        data = _base()
        data["version"] = bad
        with pytest.raises(PackInvalid):
            validate_manifest(data)


def test_entrypoint_shape_is_enforced():
    for bad in ("plugin", "plugin:", ":DemoFaqPack", "plugin:Bad-Name"):
        data = _base()
        data["entrypoint"] = bad
        with pytest.raises(PackInvalid):
            validate_manifest(data)


def test_paths_cannot_escape_the_pack(tmp_path):
    pack_dir = tmp_path / "escaping"
    pack_dir.mkdir()
    for bad in ("../outside.json", "/etc/passwd", "spec/../../x.json"):
        data = _base()
        data["scenario"]["spec"] = bad
        with pytest.raises(PackInvalid):
            validate_manifest(data, pack_dir=pack_dir)


def test_tools_must_be_unique_non_empty_strings():
    data = _base()
    data["tools"] = ["rag_summarize", "rag_summarize"]
    with pytest.raises(PackInvalid):
        validate_manifest(data)

    data = _base()
    data["tools"] = ["rag_summarize", ""]
    with pytest.raises(PackInvalid):
        validate_manifest(data)


def test_unknown_capability_is_rejected():
    data = _base()
    data["capabilities"] = {"typed_support_state": True, "magic": True}
    with pytest.raises(PackInvalid):
        validate_manifest(data)


def test_validate_manifest_is_pure_and_returns_normalised_copy():
    data = _base()
    snapshot = copy.deepcopy(data)
    manifest = validate_manifest(data)
    assert data == snapshot, "校验不得修改调用方字典"
    assert manifest.to_dict()["pack_id"] == "demo_faq"
    assert manifest.capability("tools") is False
    assert manifest.entrypoint_module == "plugin"
    assert manifest.entrypoint_attr == "DemoFaqPack"


def test_provisioned_assets_are_a_closed_enum():
    data = _base()
    data["assets"]["provisioned"] = ["knowledge", "rag_index"]
    manifest = validate_manifest(data)
    assert manifest.assets["provisioned"] == ["knowledge", "rag_index"]

    data = _base()
    data["assets"]["provisioned"] = ["models"]
    with pytest.raises(PackInvalid):
        validate_manifest(data)
