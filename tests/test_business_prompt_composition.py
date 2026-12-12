# -*- coding: utf-8 -*-
"""Business-pack trusted prompt composition and zero-tool construction."""
from __future__ import annotations

import json
import logging
import shutil
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
for _path in (ROOT, ROOT / "runtime"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from core.scenarios import generic, pools  # noqa: E402
from core.scenarios.spec import SpecError  # noqa: E402

PACK_DIR = ROOT / "business" / "robot_vacuum_visual"
SCENARIO = "robot_vacuum_visual"


@pytest.fixture()
def spec_root():
    base = ROOT / ".pytest-eval-tmp" / "business-prompt-composition"
    target = base / uuid.uuid4().hex
    scenario_dir = target / SCENARIO
    scenario_dir.mkdir(parents=True)
    for name in ("active.json", "v1.json"):
        shutil.copy2(PACK_DIR / "spec" / name, scenario_dir / name)
    try:
        yield target
    finally:
        shutil.rmtree(target, ignore_errors=True)


def _build(spec_root: Path, monkeypatch, *, pack: str | None):
    if pack is None:
        monkeypatch.delenv("RVS_BUSINESS_PACK", raising=False)
    else:
        monkeypatch.setenv("RVS_BUSINESS_PACK", pack)
    monkeypatch.setitem(
        sys.modules,
        "core.llm.factory",
        SimpleNamespace(chat_model=object()),
    )
    return generic.build_generic_spec_scenario(SCENARIO, root=spec_root)


def _spec_prompt() -> str:
    payload = json.loads(
        (PACK_DIR / "spec" / "v1.json").read_text(encoding="utf-8")
    )
    return str(payload.get("system_prompt") or "")


def test_visual_pack_composes_trusted_prompt_and_skips_toolbox(
    spec_root, monkeypatch
):
    def fail_toolbox(*args, **kwargs):
        raise AssertionError("zero-tool visual pack must not open a toolbox")

    monkeypatch.setattr(pools, "toolbox", fail_toolbox)
    scenario = _build(spec_root, monkeypatch, pack=SCENARIO)

    system_text = (ROOT / "runtime/config/prompts/system.md").read_text(
        encoding="utf-8"
    ).strip()
    pack_text = (PACK_DIR / "prompts" / "pack.md").read_text(
        encoding="utf-8"
    ).strip()
    assert scenario.tools == []
    assert scenario.runtime is None
    assert system_text in scenario.system_prompt
    assert pack_text in scenario.system_prompt
    assert scenario.system_prompt.index(system_text) < scenario.system_prompt.index(
        pack_text
    )


def test_opted_in_missing_system_prompt_raises_fixed_error(
    spec_root, monkeypatch
):
    monkeypatch.setattr(
        generic,
        "RUNTIME_SYSTEM_PROMPT",
        Path("config/prompts/this-file-does-not-exist.md"),
    )
    monkeypatch.setattr(
        pools,
        "toolbox",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("toolbox must not open")
        ),
    )

    with pytest.raises(SpecError) as caught:
        _build(spec_root, monkeypatch, pack=SCENARIO)

    assert caught.value.errors == [generic.SYSTEM_PROMPT_SPEC_ERROR]
    assert "this-file-does-not-exist" not in str(caught.value)


def test_opted_in_missing_pack_prompt_raises_fixed_error(
    spec_root, monkeypatch
):
    monkeypatch.setattr(
        generic,
        "_pack_prompt_relative",
        lambda loaded: "prompts/this-file-does-not-exist.md",
    )
    monkeypatch.setattr(
        pools,
        "toolbox",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("toolbox must not open")
        ),
    )

    with pytest.raises(SpecError) as caught:
        _build(spec_root, monkeypatch, pack=SCENARIO)

    assert caught.value.errors == [generic.PACK_PROMPT_SPEC_ERROR]
    assert "this-file-does-not-exist" not in str(caught.value)


@pytest.mark.parametrize(
    "payload",
    [
        b"",
        b"\xff\xfe",
        b"x" * (generic.MAX_TRUSTED_PROMPT_BYTES + 1),
    ],
    ids=["empty", "invalid_utf8", "oversized"],
)
def test_invalid_system_prompt_bytes_raise_fixed_error(
    spec_root, monkeypatch, payload
):
    path = spec_root / "bad-system.md"
    path.write_bytes(payload)
    monkeypatch.setattr(generic, "_runtime_system_prompt_path", lambda: path)
    monkeypatch.setattr(
        pools,
        "toolbox",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("toolbox must not open")
        ),
    )

    with pytest.raises(SpecError) as caught:
        _build(spec_root, monkeypatch, pack=SCENARIO)

    assert caught.value.errors == [generic.SYSTEM_PROMPT_SPEC_ERROR]
    assert "bad-system" not in str(caught.value)


def test_unconfigured_pack_keeps_legacy_prompt_and_toolbox(
    spec_root, monkeypatch
):
    monkeypatch.setattr(
        generic,
        "_read_runtime_system_prompt",
        lambda: (_ for _ in ()).throw(
            AssertionError("trusted prompt must not be read without a pack")
        ),
    )
    called: list[str] = []
    real_toolbox = pools.toolbox

    def spy_toolbox(name: str):
        called.append(name)
        return real_toolbox(name)

    monkeypatch.setattr(pools, "toolbox", spy_toolbox)
    scenario = _build(spec_root, monkeypatch, pack=None)

    assert called
    assert scenario.system_prompt == _spec_prompt()


def test_unrelated_pack_keeps_legacy_prompt_and_toolbox(
    spec_root, monkeypatch
):
    monkeypatch.setattr(
        generic,
        "_read_runtime_system_prompt",
        lambda: (_ for _ in ()).throw(
            AssertionError("trusted prompt must not be read for another pack")
        ),
    )
    called: list[str] = []
    real_toolbox = pools.toolbox

    def spy_toolbox(name: str):
        called.append(name)
        return real_toolbox(name)

    monkeypatch.setattr(pools, "toolbox", spy_toolbox)
    scenario = _build(spec_root, monkeypatch, pack="robot_vacuum")

    assert called
    assert scenario.system_prompt == _spec_prompt()


def test_pack_resolution_error_falls_back_to_legacy_generic(
    spec_root, monkeypatch, caplog
):
    caplog.set_level(logging.WARNING, logger="rvs.business")
    monkeypatch.setattr(
        generic,
        "_read_runtime_system_prompt",
        lambda: (_ for _ in ()).throw(
            AssertionError("trusted prompt must not be read when resolution fails")
        ),
    )
    called: list[str] = []
    real_toolbox = pools.toolbox

    def spy_toolbox(name: str):
        called.append(name)
        return real_toolbox(name)

    monkeypatch.setattr(pools, "toolbox", spy_toolbox)
    scenario = _build(
        spec_root, monkeypatch, pack="pack-that-does-not-exist"
    )

    assert called == [SCENARIO]
    assert scenario.system_prompt == _spec_prompt()
    assert "PackNotFound" in caplog.text
    assert "pack-that-does-not-exist" not in caplog.text


def test_pack_resolution_unrelated_error_propagates(spec_root, monkeypatch):
    def explode():
        raise RuntimeError("registry exploded")

    monkeypatch.setattr("modules.business.registry.resolve_pack", explode)
    monkeypatch.setattr(
        pools,
        "toolbox",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("toolbox must not open when resolution fails")
        ),
    )

    with pytest.raises(RuntimeError, match="registry exploded"):
        _build(spec_root, monkeypatch, pack=SCENARIO)
