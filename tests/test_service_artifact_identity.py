# -*- coding: utf-8 -*-
"""Contract tests for the generated ``serve.py`` artifact identity guard.

The prebuilt launcher pins ``RVS_BUSINESS_PACK`` in the process environment, but
the generated entry still reads the instance ``environment_file`` during
bootstrap.  For selected-pack artifacts (``business_pack.spec_source == "pack"``)
that file must not be able to override the shell pack or the artifact repo root.
Unmarked/legacy manifests keep the previous behavior.
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sys
import types
import uuid
from pathlib import Path

import pytest

from modules.artifacts.service_entry import write_service_entry
from modules.instances.runtime.bootstrap import load_instance_config

ROOT = Path(__file__).resolve().parents[1]
ARTIFACT_ID = "identity-artifact-01"
PACK_ENV = "RVS_BUSINESS_PACK"
REPO_ROOT_ENV = "RVS_REPO_ROOT"


@pytest.fixture
def workdir():
    """Workspace-local temp path; the managed sandbox denies the platform temp root."""
    base = ROOT / "tests" / ".service-artifact-identity-tmp"
    base.mkdir(parents=True, exist_ok=True)
    path = base / f"case-{uuid.uuid4().hex}"
    path.mkdir()
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)
        try:
            base.rmdir()
        except OSError:
            pass


def _load_generated_entry(path: Path):
    name = f"rvs_generated_serve_{uuid.uuid4().hex}"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _loaded_pack(pack_id: str | None):
    if pack_id is None:
        return None
    return types.SimpleNamespace(manifest=types.SimpleNamespace(pack_id=pack_id))


def _write_manifest(
    root: Path,
    *,
    pack_id: str | None = "pack_a",
    spec_source: str | None = "pack",
    include_business_pack: bool = True,
    schema_version: int = 2,
) -> None:
    manifest = {
        "schema_version": schema_version,
        "artifact_id": ARTIFACT_ID,
        "name": "pack_a",
        "version": 1,
        "workflows": ["agent"],
        "entry": {"server": "serve.py", "default_workflow": "agent"},
        "runtime": {"included": True, "python": ">=3.10", "root": "runtime"},
    }
    if include_business_pack:
        business_pack: dict[str, object] = {"pack_id": pack_id, "mode": "pack"}
        if spec_source is not None:
            business_pack["spec_source"] = spec_source
        manifest["business_pack"] = business_pack
    (root / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def _make_artifact(
    workdir: Path,
    *,
    pack_id: str | None = "pack_a",
    spec_source: str | None = "pack",
    create_pack: bool = True,
    include_business_pack: bool = True,
    schema_version: int = 2,
):
    root = workdir / "artifact"
    root.mkdir()
    (root / "runtime").mkdir()
    _write_manifest(
        root,
        pack_id=pack_id,
        spec_source=spec_source,
        include_business_pack=include_business_pack,
        schema_version=schema_version,
    )
    if create_pack and pack_id:
        pack_dir = root / "business" / pack_id
        pack_dir.mkdir(parents=True)
        (pack_dir / "pack.json").write_text(
            json.dumps({"pack_id": pack_id, "version": "1.0.0"}),
            encoding="utf-8",
        )
    write_service_entry(root)
    return root, _load_generated_entry(root / "serve.py")


def _write_instance(workdir: Path, artifact: Path, env_lines: list[str]) -> Path:
    instance_dir = workdir / "instance"
    instance_dir.mkdir()
    env_file = instance_dir / "runtime.env"
    env_file.write_text("\n".join(env_lines) + "\n", encoding="utf-8")
    config_path = instance_dir / "instance.json"
    config_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "instance_id": "inst-identity",
                "artifact_id": ARTIFACT_ID,
                "artifact_root": str(artifact),
                "name": "identity test",
                "scenario": "pack_a",
                "version": 1,
                "workflow": "agent",
                "host": "127.0.0.1",
                "port": 8902,
                "storage_root": str(workdir / "storage"),
                "environment_file": str(env_file),
                "asset_bindings": {},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return config_path


def _config_for_main(module, env_values=None):
    return types.SimpleNamespace(
        artifact_root=module.ARTIFACT_ROOT,
        env_values=dict(env_values or {}),
        host="127.0.0.1",
        port=8902,
    )


def _install_runtime_fakes(
    monkeypatch,
    *,
    config,
    config_path: Path,
    loaded_pack,
    created: list[str],
) -> None:
    fake_bootstrap = types.ModuleType("modules.instances.runtime.bootstrap")

    class FakeInstanceConfigError(ValueError):
        pass

    fake_bootstrap.InstanceConfigError = FakeInstanceConfigError
    fake_bootstrap.resolve_instance_config = lambda **_kwargs: config_path
    fake_bootstrap.load_instance_config = lambda _path: config
    fake_bootstrap.configure_environment = lambda _config: None

    fake_server = types.ModuleType("modules.instances.runtime.server")
    fake_server._BUSINESS_PACK = loaded_pack

    def create_app(_config):
        created.append("create_app")
        return object()

    fake_server.create_app = create_app

    fake_uvicorn = types.ModuleType("uvicorn")
    fake_uvicorn.run = lambda *_args, **_kwargs: created.append("run")

    import modules.instances.runtime as runtime_pkg

    monkeypatch.setitem(
        sys.modules, "modules.instances.runtime.bootstrap", fake_bootstrap
    )
    monkeypatch.setitem(sys.modules, "modules.instances.runtime.server", fake_server)
    monkeypatch.setitem(sys.modules, "uvicorn", fake_uvicorn)
    monkeypatch.setattr(runtime_pkg, "bootstrap", fake_bootstrap, raising=False)
    monkeypatch.setattr(runtime_pkg, "server", fake_server, raising=False)
    monkeypatch.setattr(
        sys, "argv", ["serve.py", "--instance-config", str(config_path)]
    )


@pytest.fixture
def generated(workdir):
    return _make_artifact(workdir)


def test_selected_pack_manifest_returns_pinned_identity(generated, workdir, monkeypatch):
    artifact, module = generated
    assert module._pinned_pack_id(artifact) == "pack_a"

    monkeypatch.setenv(PACK_ENV, "pack_a")
    module._guard_shell_pack("pack_a")

    config_path = _write_instance(
        workdir,
        artifact,
        [f"{PACK_ENV}=pack_a", f"{REPO_ROOT_ENV}={module.ARTIFACT_ROOT}"],
    )
    config = load_instance_config(config_path)
    module._guard_instance_identity(config, "pack_a", module.ARTIFACT_ROOT)

    monkeypatch.setenv(PACK_ENV, "pack_a")
    monkeypatch.setenv(REPO_ROOT_ENV, str(workdir / "ambient"))
    module._pin_environment("pack_a", module.ARTIFACT_ROOT)
    assert os.environ[PACK_ENV] == "pack_a"
    assert os.environ[REPO_ROOT_ENV] == str(module.ARTIFACT_ROOT)


def test_guard_refuses_different_shell_pack(generated, monkeypatch):
    _artifact, module = generated
    monkeypatch.setenv(PACK_ENV, "pack_b")
    with pytest.raises(
        module.ArtifactIdentityError,
        match="conflicts with artifact business pack",
    ):
        module._guard_shell_pack("pack_a")


def test_main_refuses_conflicting_shell_pack_before_config_read(
    generated, workdir, monkeypatch, capsys
):
    _artifact, module = generated
    monkeypatch.setenv(PACK_ENV, "pack_b")
    monkeypatch.setattr(
        sys,
        "argv",
        ["serve.py", "--instance-config", str(workdir / "missing-instance.json")],
    )
    code = module.main()
    assert code == 2
    error = capsys.readouterr().err
    assert "artifact identity error" in error
    assert "RVS_BUSINESS_PACK='pack_b'" in error
    assert "cannot read instance config" not in error


def test_guard_rejects_conflicting_pack_in_environment_file(generated, workdir):
    artifact, module = generated
    config_path = _write_instance(workdir, artifact, [f"{PACK_ENV}=pack_b"])
    config = load_instance_config(config_path)
    with pytest.raises(
        module.ArtifactIdentityError,
        match="environment_file RVS_BUSINESS_PACK",
    ):
        module._guard_instance_identity(config, "pack_a", module.ARTIFACT_ROOT)


def test_guard_rejects_conflicting_repo_root_in_environment_file(generated, workdir):
    artifact, module = generated
    config_path = _write_instance(
        workdir, artifact, [f"{REPO_ROOT_ENV}={workdir / 'other-root'}"]
    )
    config = load_instance_config(config_path)
    with pytest.raises(
        module.ArtifactIdentityError,
        match="environment_file RVS_REPO_ROOT",
    ):
        module._guard_instance_identity(config, "pack_a", module.ARTIFACT_ROOT)


def test_guard_rejects_instance_artifact_root_mismatch(generated):
    _artifact, module = generated
    config = types.SimpleNamespace(
        artifact_root=module.ARTIFACT_ROOT.parent,
        env_values={},
    )
    with pytest.raises(module.ArtifactIdentityError, match="artifact_root mismatch"):
        module._guard_instance_identity(config, "pack_a", module.ARTIFACT_ROOT)


def test_selected_pack_guard_requires_pack_present(workdir):
    artifact, module = _make_artifact(workdir, create_pack=False)
    with pytest.raises(module.ArtifactIdentityError, match="is not present"):
        module._pinned_pack_id(artifact)


@pytest.mark.parametrize(
    ("include_business_pack", "spec_source", "schema_version"),
    [(True, None, 2), (False, None, 1)],
)
def test_unmarked_manifest_keeps_legacy_behavior(
    workdir, include_business_pack, spec_source, schema_version
):
    artifact, module = _make_artifact(
        workdir,
        include_business_pack=include_business_pack,
        spec_source=spec_source,
        schema_version=schema_version,
        create_pack=False,
    )
    assert module._pinned_pack_id(artifact) is None


def test_main_pins_environment_after_configure_before_server(
    generated, workdir, monkeypatch
):
    _artifact, module = generated
    config = types.SimpleNamespace(
        artifact_root=module.ARTIFACT_ROOT,
        env_values={
            PACK_ENV: "pack_a",
            REPO_ROOT_ENV: str(module.ARTIFACT_ROOT),
        },
        host="127.0.0.1",
        port=8902,
    )
    config_path = workdir / "instance.json"
    config_path.write_text("{}", encoding="utf-8")

    order: list[str] = []
    captured: dict[str, str | None] = {}

    fake_bootstrap = types.ModuleType("modules.instances.runtime.bootstrap")

    class FakeInstanceConfigError(ValueError):
        pass

    fake_bootstrap.InstanceConfigError = FakeInstanceConfigError
    fake_bootstrap.resolve_instance_config = lambda **_kwargs: config_path
    fake_bootstrap.load_instance_config = lambda _path: config

    def configure_environment(_config):
        order.append("configure")
        # Simulate the environment_file override that must not survive.
        os.environ[PACK_ENV] = "pack_b"
        os.environ[REPO_ROOT_ENV] = str(workdir / "elsewhere")

    fake_bootstrap.configure_environment = configure_environment

    fake_server = types.ModuleType("modules.instances.runtime.server")
    fake_server._BUSINESS_PACK = _loaded_pack("pack_a")

    def create_app(_config):
        order.append("create_app")
        captured[PACK_ENV] = os.environ.get(PACK_ENV)
        captured[REPO_ROOT_ENV] = os.environ.get(REPO_ROOT_ENV)
        return object()

    fake_server.create_app = create_app

    fake_uvicorn = types.ModuleType("uvicorn")
    fake_uvicorn.run = lambda *_args, **_kwargs: order.append("run")

    import modules.instances.runtime as runtime_pkg

    monkeypatch.setitem(
        sys.modules, "modules.instances.runtime.bootstrap", fake_bootstrap
    )
    monkeypatch.setitem(sys.modules, "modules.instances.runtime.server", fake_server)
    monkeypatch.setitem(sys.modules, "uvicorn", fake_uvicorn)
    monkeypatch.setattr(runtime_pkg, "bootstrap", fake_bootstrap, raising=False)
    monkeypatch.setattr(runtime_pkg, "server", fake_server, raising=False)
    monkeypatch.setenv(PACK_ENV, "pack_a")
    monkeypatch.setenv(REPO_ROOT_ENV, str(workdir / "ambient"))
    monkeypatch.setattr(
        sys, "argv", ["serve.py", "--instance-config", str(config_path)]
    )

    assert module.main() == 0
    assert order == ["configure", "create_app", "run"]
    assert captured == {
        PACK_ENV: "pack_a",
        REPO_ROOT_ENV: str(module.ARTIFACT_ROOT),
    }
    assert os.environ[PACK_ENV] == "pack_a"
    assert os.environ[REPO_ROOT_ENV] == str(module.ARTIFACT_ROOT)


def test_main_refuses_generic_fallback_for_selected_pack(
    generated, workdir, monkeypatch, capsys
):
    _artifact, module = generated
    config = _config_for_main(module, {PACK_ENV: "pack_a"})
    config_path = workdir / "instance.json"
    config_path.write_text("{}", encoding="utf-8")
    created: list[str] = []
    _install_runtime_fakes(
        monkeypatch,
        config=config,
        config_path=config_path,
        loaded_pack=None,
        created=created,
    )
    monkeypatch.setenv(PACK_ENV, "pack_a")

    assert module.main() == 2
    assert created == []
    error = capsys.readouterr().err
    assert "artifact identity error" in error
    assert "generic" in error


def test_main_refuses_mismatched_loaded_pack_before_create_app(
    generated, workdir, monkeypatch, capsys
):
    _artifact, module = generated
    config = _config_for_main(
        module,
        {PACK_ENV: "pack_a", REPO_ROOT_ENV: str(module.ARTIFACT_ROOT)},
    )
    config_path = workdir / "instance.json"
    config_path.write_text("{}", encoding="utf-8")
    created: list[str] = []
    _install_runtime_fakes(
        monkeypatch,
        config=config,
        config_path=config_path,
        loaded_pack=_loaded_pack("pack_b"),
        created=created,
    )
    monkeypatch.setenv(PACK_ENV, "pack_a")

    assert module.main() == 2
    assert created == []
    error = capsys.readouterr().err
    assert "artifact identity error" in error
    assert "pack_b" in error
    assert "pack_a" in error


def test_main_unmarked_manifest_keeps_legacy_generic_behavior(workdir, monkeypatch):
    artifact, module = _make_artifact(
        workdir,
        include_business_pack=False,
        spec_source=None,
        schema_version=1,
        create_pack=False,
    )
    config = _config_for_main(module)
    config_path = workdir / "instance.json"
    config_path.write_text("{}", encoding="utf-8")
    created: list[str] = []
    _install_runtime_fakes(
        monkeypatch,
        config=config,
        config_path=config_path,
        loaded_pack=None,
        created=created,
    )

    assert module.main() == 0
    assert created == ["create_app", "run"]
    assert artifact == module.ARTIFACT_ROOT
