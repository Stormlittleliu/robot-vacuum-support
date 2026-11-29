# -*- coding: utf-8 -*-
"""业务包发现/加载/选择契约测试。

覆盖：发现（含跳过脚手架）、加载入口类、pack_id 一致性、generic 模式、
环境变量选择、重复加载幂等、缺失包/坏入口的错误类型。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for path in (ROOT / "runtime", ROOT):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from modules.business.errors import PackInvalid, PackLoadError, PackNotFound  # noqa: E402
from modules.business.registry import (  # noqa: E402
    DEFAULT_PACK_ENV,
    PACKS_ROOT,
    available_packs,
    discover_packs,
    load_pack,
    pack_context,
    resolve_pack,
)

PACKS = ROOT / "business"


def test_packs_root_points_at_repo_business():
    assert PACKS_ROOT.resolve() == PACKS.resolve()


def test_discovery_lists_real_packs_and_skips_scaffolding():
    found = discover_packs()
    assert "demo_faq" in found
    assert "_template" not in found
    assert available_packs() == sorted(found)


def test_load_pack_returns_manifest_and_implementation():
    loaded = load_pack("demo_faq")
    assert loaded.pack_id == "demo_faq"
    assert loaded.display_name
    assert loaded.version == "1.0.0"
    assert loaded.data_provenance["kind"] == "synthetic"
    tools = loaded.pack.tools(pack_context(loaded))
    assert isinstance(tools, list)
    health = loaded.health()
    assert health["pack_id"] == "demo_faq"
    assert health["data_provenance"]["kind"] == "synthetic"


def test_pack_is_loaded_as_isolated_package():
    load_pack("demo_faq")
    assert "rvs_pack_demo_faq" in sys.modules
    # 包内模块以 rvs_pack_<id> 命名空间存在，不会污染顶层模块名。
    assert "plugin" not in sys.modules


def test_missing_pack_raises_not_found():
    with pytest.raises(PackNotFound):
        load_pack("does_not_exist")
    with pytest.raises(PackNotFound):
        load_pack(PACKS / "not_a_pack")


def test_pack_id_must_match_directory(tmp_path):
    source = PACKS / "demo_faq"
    target = tmp_path / "renamed"
    target.mkdir()
    for name in ("pack.json", "__init__.py", "plugin.py"):
        (target / name).write_text((source / name).read_text(encoding="utf-8"), encoding="utf-8")
    with pytest.raises(PackInvalid):
        load_pack(target)


def test_broken_entrypoint_raises_load_error(tmp_path):
    pack_dir = tmp_path / "broken"
    pack_dir.mkdir()
    manifest = dict(
        schema_version=1,
        pack_id="broken",
        display_name="broken",
        version="0.1.0",
        scenario={"name": "broken", "spec": "spec/v1.json"},
        entrypoint="plugin:Missing",
        data_provenance={"kind": "synthetic"},
    )
    (pack_dir / "pack.json").write_text(
        __import__("json").dumps(manifest), encoding="utf-8"
    )
    (pack_dir / "__init__.py").write_text("", encoding="utf-8")
    (pack_dir / "plugin.py").write_text("class Other:\n    pass\n", encoding="utf-8")
    with pytest.raises(PackLoadError):
        load_pack(pack_dir)


def test_resolve_pack_uses_env_and_falls_back_to_generic(monkeypatch):
    monkeypatch.delenv(DEFAULT_PACK_ENV, raising=False)
    assert resolve_pack() is None

    monkeypatch.setenv(DEFAULT_PACK_ENV, "demo_faq")
    loaded = resolve_pack()
    assert loaded is not None and loaded.pack_id == "demo_faq"

    monkeypatch.setenv(DEFAULT_PACK_ENV, "not_configured")
    with pytest.raises(PackNotFound):
        resolve_pack()


def test_loading_twice_is_idempotent():
    first = load_pack("demo_faq")
    second = load_pack("demo_faq")
    assert first.manifest == second.manifest
    assert type(first.pack) is type(second.pack)


def test_pack_context_requires_injected_reader():
    ctx = pack_context(None)
    with pytest.raises(RuntimeError):
        ctx.read_asset_text("knowledge/README.md")


def test_pack_asset_dir_and_provisioned_assets():
    demo = load_pack("demo_faq")
    # 自包含包：语料随包分发，平台可把它当作默认 knowledge 目录。
    knowledge = demo.asset_dir("knowledge")
    assert knowledge is not None and knowledge.is_dir()
    assert demo.asset_dir("rag_index") is None
    assert demo.provisioned_assets() == ()

    robot = load_pack("robot_vacuum")
    # 授权不明的第三方语料不随仓库分发：声明 provisioned，由部署侧挂载。
    assert robot.asset_dir("knowledge") is None
    assert set(robot.provisioned_assets()) == {"knowledge", "rag_index"}
