# -*- coding: utf-8 -*-
"""构建产物与业务包：artifact 必须携带 pack，manifest 必须记录 pack 身份与数据来源。

覆盖 ``docs/design/business-packs.md`` §6/§7：
* 默认构建包含 ``business/``，manifest 里的 ``business_pack`` 带 id/version/provenance；
* ``RVS_BUSINESS_PACK=none`` 构建 generic 产物（不含业务代码，manifest 标记 generic）；
* 产物静态校验通过（``build_project`` 内部已 verify）。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for path in (ROOT / "runtime", ROOT):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from modules.artifacts.project import build_project  # noqa: E402


def _build(tmp_path: Path, monkeypatch, pack: str | None) -> dict:
    if pack is None:
        monkeypatch.delenv("RVS_BUSINESS_PACK", raising=False)
    else:
        monkeypatch.setenv("RVS_BUSINESS_PACK", pack)
    return build_project(ROOT, tmp_path, include_assets=False)


def test_build_bundles_the_selected_business_pack(tmp_path, monkeypatch):
    result = _build(tmp_path, monkeypatch, "robot_vacuum")
    bundle = Path(result["bundle"])
    pack_dir = bundle / "business" / "robot_vacuum"
    assert (pack_dir / "pack.json").is_file()
    assert (pack_dir / "plugin.py").is_file()
    assert (pack_dir / "spec" / "v4.json").is_file()

    manifest = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))
    pack_meta = manifest["business_pack"]
    assert pack_meta["pack_id"] == "robot_vacuum"
    assert pack_meta["mode"] == "pack"
    assert pack_meta["version"]
    assert pack_meta["data_provenance"]["kind"] == "synthetic"
    # 产物文件清单/校验和必须覆盖 business/（换包后可追溯构建内容）
    assert any(path.startswith("business/") for path in manifest["checksums"])


def test_generic_build_omits_business_code(tmp_path, monkeypatch):
    result = _build(tmp_path, monkeypatch, "none")
    bundle = Path(result["bundle"])
    assert not (bundle / "business").exists()
    manifest = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["business_pack"] == {"pack_id": None, "mode": "generic"}


def test_unknown_pack_build_is_marked_missing(tmp_path, monkeypatch):
    result = _build(tmp_path, monkeypatch, "not_a_pack")
    bundle = Path(result["bundle"])
    manifest = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["business_pack"]["mode"] == "missing"
    assert manifest["business_pack"]["pack_id"] == "not_a_pack"
