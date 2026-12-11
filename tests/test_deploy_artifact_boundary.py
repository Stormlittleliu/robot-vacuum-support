# -*- coding: utf-8 -*-
"""Contract tests for the independent prebuilt-artifact deployment path.

These tests execute the stdlib launcher against temporary artifact/config
pairs (never a real container) and statically check the Dockerfile target and
Compose file boundaries.  Docker build/up is verified separately because it
needs a daemon; no existing service, port or artifact is touched here.
"""
from __future__ import annotations

import ast
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
LAUNCHER = ROOT / "docker" / "launch_artifact.py"
DOCKERFILE = ROOT / "Dockerfile"
ARTIFACT_COMPOSE = ROOT / "deploy" / "compose.artifact.yml"
TORCH_WHEEL = "torch-2.15.0+cpu-cp311-cp311-manylinux_2_28_x86_64.whl"
TORCH_SHA256 = (
    "cee15855a32ad89a9bb27b8a9d6e07a859dcd2e11ed1b5561f3d6206e31a103b"
)

_OMIT = object()
_ABSENT = object()


def load_launcher():
    spec = importlib.util.spec_from_file_location("rvs_launch_artifact", LAUNCHER)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    # dataclasses resolves postponed string annotations through
    # sys.modules[cls.__module__], so register the module before executing it.
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(spec.name, None)
        raise
    return module


def write_artifact(
    root: Path,
    *,
    artifact_id: str = "robot_vacuum-v4-artifact01",
    pack: str | None = "robot_vacuum",
    business_pack: object = _OMIT,
    schema_version: int = 2,
    runtime_included: bool = True,
    create_serve: bool = True,
    create_pack_manifest: bool = True,
    pack_manifest_id: str | None = None,
) -> tuple[Path, dict, str]:
    root.mkdir(parents=True, exist_ok=True)
    if create_serve:
        (root / "serve.py").write_text("# artifact-owned test entry\n", encoding="utf-8")
    (root / "runtime").mkdir(exist_ok=True)

    if business_pack is _OMIT:
        business_pack = (
            {"pack_id": pack, "mode": "generic" if pack is None else "pack"}
            if pack is not _OMIT
            else _ABSENT
        )

    manifest: dict = {
        "schema_version": schema_version,
        "artifact_id": artifact_id,
        "name": "robot_vacuum",
        "version": 4,
        "workflows": ["agent"],
        "entry": {"server": "serve.py", "default_workflow": "agent"},
        "runtime": {
            "included": runtime_included,
            "python": ">=3.10",
            "root": "runtime",
        },
    }
    if business_pack is not _ABSENT:
        manifest["business_pack"] = business_pack
    manifest_path = root / "manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    if pack is not None:
        pack_dir = root / "business" / pack
        pack_dir.mkdir(parents=True, exist_ok=True)
        if create_pack_manifest:
            (pack_dir / "pack.json").write_text(
                json.dumps(
                    {"pack_id": pack_manifest_id or pack, "version": "1.0.0"},
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
    digest = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
    return root, manifest, digest


def rewrite_manifest(root: Path, mutate) -> str:
    path = root / "manifest.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    mutate(payload)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_config(
    path: Path,
    base_root: Path,
    base_artifact_id: str,
    **overrides,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": 1,
        "instance_id": "inst-artifact-test",
        "artifact_id": base_artifact_id,
        "artifact_root": str(base_root),
        "name": "artifact test",
        "scenario": "robot_vacuum",
        "version": 4,
        "workflow": "agent",
        "host": "0.0.0.0",
        "port": 8902,
        "storage_root": "/data/storage",
        "environment_file": "/data/runtime.env",
        "asset_bindings": {},
    }
    payload.update(overrides)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


@pytest.fixture
def workdir():
    """Workspace-local temp path.

    The managed test sandbox may deny access to the platform temp root, which
    breaks pytest's built-in temporary-directory fixture before any assertion
    runs.  Keeping test data under the repository also makes cleanup
    deterministic.
    """
    base = ROOT / "tests" / ".deploy-artifact-tmp"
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


@pytest.fixture
def launcher():
    return load_launcher()


@pytest.fixture(autouse=True)
def _clean_deploy_env(monkeypatch):
    for name in (
        "RVS_BUSINESS_PACK",
        "RVS_ARTIFACT_MANIFEST_SHA256",
        "RVS_BIND_HOST",
        "RVS_PORT",
    ):
        monkeypatch.delenv(name, raising=False)


def test_launcher_accepts_matching_artifact_and_execs_its_own_serve(
    workdir, launcher, capsys
):
    artifact, manifest, digest = write_artifact(workdir / "artifact")
    config = write_config(
        workdir / "config" / "instance.json",
        artifact,
        manifest["artifact_id"],
    )

    plan = launcher.validate(artifact, config)
    assert plan.artifact_id == manifest["artifact_id"]
    assert plan.business_pack == "robot_vacuum"
    assert plan.manifest_sha256 == digest
    assert plan.serve_path == (artifact / "serve.py").resolve()

    code = launcher.main(
        [
            "--artifact-root",
            str(artifact),
            "--instance-config",
            str(config),
            "--check",
        ]
    )
    assert code == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["artifact_id"] == manifest["artifact_id"]
    assert printed["business_pack"] == "robot_vacuum"

    captured: dict = {}

    def fake_exec(path, argv):
        captured["path"] = path
        captured["argv"] = argv

    launcher.launch(plan, host="127.0.0.1", port=8123, exec_fn=fake_exec)
    assert captured["path"] == sys.executable
    assert captured["argv"][1] == str((artifact / "serve.py").resolve())
    assert captured["argv"][-4:] == [
        "--host",
        "127.0.0.1",
        "--port",
        "8123",
    ]
    index = captured["argv"].index("--instance-config")
    assert captured["argv"][index + 1] == str(config)
    assert os.environ["RVS_BUSINESS_PACK"] == "robot_vacuum"


def test_launcher_absent_pack_forces_none_and_rejects_ambient_pack(
    workdir, launcher, monkeypatch
):
    artifact, manifest, _digest = write_artifact(
        workdir / "artifact", pack=None, business_pack=_ABSENT
    )
    config = write_config(
        workdir / "config" / "instance.json",
        artifact,
        manifest["artifact_id"],
    )

    plan = launcher.validate(artifact, config)
    assert plan.business_pack == "none"
    captured: dict = {}
    launcher.launch(plan, exec_fn=lambda path, argv: captured.update(argv=argv))
    assert os.environ["RVS_BUSINESS_PACK"] == "none"

    monkeypatch.setenv("RVS_BUSINESS_PACK", "robot_vacuum")
    with pytest.raises(launcher.LaunchError, match="conflicts with artifact business pack"):
        launcher.validate(artifact, config)

    # An explicit generic manifest entry behaves like an absent pack.
    artifact2, manifest2, _ = write_artifact(
        workdir / "artifact-generic",
        pack=None,
        business_pack={"pack_id": None, "mode": "generic"},
    )
    config2 = write_config(
        workdir / "config2" / "instance.json",
        artifact2,
        manifest2["artifact_id"],
    )
    monkeypatch.delenv("RVS_BUSINESS_PACK", raising=False)
    assert launcher.validate(artifact2, config2).business_pack == "none"

    # A JSON null business_pack is also "no pack".
    artifact3, manifest3, _ = write_artifact(
        workdir / "artifact-null",
        pack=None,
        business_pack=None,
    )
    config3 = write_config(
        workdir / "config3" / "instance.json",
        artifact3,
        manifest3["artifact_id"],
    )
    assert launcher.validate(artifact3, config3).business_pack == "none"


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda data: data.update({"schema_version": 1}), "schema_version must be 2"),
        (lambda data: data.pop("artifact_id", None), "artifact_id is missing"),
        (
            lambda data: data["runtime"].update({"included": False}),
            "runtime.included must be true",
        ),
        (lambda data: data.pop("runtime", None), "runtime.included must be true"),
        (
            lambda data: data.update({"business_pack": "robot_vacuum"}),
            "business_pack must be an object",
        ),
    ],
)
def test_launcher_rejects_invalid_manifest(
    workdir, launcher, mutate, message
):
    artifact, manifest, _digest = write_artifact(workdir / "artifact")
    rewrite_manifest(artifact, mutate)
    config = write_config(
        workdir / "config" / "instance.json",
        artifact,
        manifest["artifact_id"],
    )
    with pytest.raises(launcher.LaunchError, match=re.escape(message)):
        launcher.validate(artifact, config)


def test_launcher_rejects_missing_or_malformed_manifest(workdir, launcher):
    artifact, manifest, _digest = write_artifact(workdir / "artifact")
    config = write_config(
        workdir / "config" / "instance.json",
        artifact,
        manifest["artifact_id"],
    )
    (artifact / "manifest.json").unlink()
    with pytest.raises(launcher.LaunchError, match="cannot read artifact manifest"):
        launcher.validate(artifact, config)

    (artifact / "manifest.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(launcher.LaunchError, match="cannot read artifact manifest"):
        launcher.validate(artifact, config)


def test_launcher_rejects_missing_serve_entry(workdir, launcher):
    artifact, manifest, _digest = write_artifact(
        workdir / "artifact", create_serve=False
    )
    config = write_config(
        workdir / "config" / "instance.json",
        artifact,
        manifest["artifact_id"],
    )
    with pytest.raises(launcher.LaunchError, match="serve.py missing"):
        launcher.validate(artifact, config)


def test_launcher_rejects_unknown_or_mismatched_pack(workdir, launcher):
    artifact, manifest, _digest = write_artifact(
        workdir / "artifact",
        pack="ghost_pack",
        business_pack={"pack_id": "ghost_pack", "mode": "pack"},
        create_pack_manifest=False,
    )
    config = write_config(
        workdir / "config" / "instance.json",
        artifact,
        manifest["artifact_id"],
    )
    with pytest.raises(launcher.LaunchError, match="is not present in the artifact"):
        launcher.validate(artifact, config)

    artifact2, manifest2, _ = write_artifact(
        workdir / "artifact2",
        pack="robot_vacuum",
        pack_manifest_id="demo_faq",
    )
    config2 = write_config(
        workdir / "config2" / "instance.json",
        artifact2,
        manifest2["artifact_id"],
    )
    with pytest.raises(launcher.LaunchError, match="mismatching pack.json pack_id"):
        launcher.validate(artifact2, config2)


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"artifact_id": "robot_vacuum-v4-other"}, "artifact_id mismatch"),
        ({"artifact_root": "/somewhere/else"}, "artifact_root mismatch"),
        ({"instance_id": "../escape"}, "instance_id is missing or invalid"),
        ({"schema_version": 2}, "instance schema_version must be 1"),
        ({"artifact_root": ""}, "instance config artifact_root is missing"),
    ],
)
def test_launcher_rejects_config_identity_mismatch(
    workdir, launcher, overrides, message
):
    artifact, manifest, _digest = write_artifact(workdir / "artifact")
    config = write_config(
        workdir / "config" / "instance.json",
        artifact,
        manifest["artifact_id"],
        **overrides,
    )
    with pytest.raises(launcher.LaunchError, match=re.escape(message)):
        launcher.validate(artifact, config)


def test_launcher_switches_between_different_artifact_identities(
    workdir, launcher
):
    artifact_a, manifest_a, _ = write_artifact(
        workdir / "artifact-a",
        artifact_id="robot_vacuum-v4-aaaaaaaaaa",
        pack="robot_vacuum",
    )
    artifact_b, manifest_b, _ = write_artifact(
        workdir / "artifact-b",
        artifact_id="demo_faq-v1-bbbbbbbbbb",
        pack="demo_faq",
    )
    config_a = write_config(
        workdir / "config-a" / "instance.json",
        artifact_a,
        manifest_a["artifact_id"],
    )
    config_b = write_config(
        workdir / "config-b" / "instance.json",
        artifact_b,
        manifest_b["artifact_id"],
    )

    plan_a = launcher.validate(artifact_a, config_a)
    plan_b = launcher.validate(artifact_b, config_b)
    assert (plan_a.artifact_id, plan_a.business_pack) == (
        "robot_vacuum-v4-aaaaaaaaaa",
        "robot_vacuum",
    )
    assert (plan_b.artifact_id, plan_b.business_pack) == (
        "demo_faq-v1-bbbbbbbbbb",
        "demo_faq",
    )

    # The config for the old artifact can never silently start the new one,
    # even though both artifacts are otherwise valid.
    with pytest.raises(launcher.LaunchError, match="artifact_id mismatch"):
        launcher.validate(artifact_b, config_a)
    with pytest.raises(launcher.LaunchError, match="artifact_id mismatch"):
        launcher.validate(artifact_a, config_b)

    captured: dict = {}
    launcher.launch(plan_b, exec_fn=lambda path, argv: captured.update(argv=argv))
    assert os.environ["RVS_BUSINESS_PACK"] == "demo_faq"
    assert captured["argv"][1] == str((artifact_b / "serve.py").resolve())


def test_launcher_pinned_manifest_sha256_is_optional_but_fail_closed(
    workdir, launcher, monkeypatch
):
    artifact, manifest, digest = write_artifact(workdir / "artifact")
    config = write_config(
        workdir / "config" / "instance.json",
        artifact,
        manifest["artifact_id"],
    )

    assert launcher.validate(artifact, config, expected_sha256=digest).manifest_sha256 == digest
    assert (
        launcher.validate(artifact, config, expected_sha256=digest.upper()).manifest_sha256
        == digest
    )

    with pytest.raises(launcher.LaunchError, match="manifest sha256 mismatch"):
        launcher.validate(artifact, config, expected_sha256="0" * 64)

    with pytest.raises(launcher.LaunchError, match="64-character hex"):
        launcher.validate(artifact, config, expected_sha256="not-a-digest")

    monkeypatch.setenv("RVS_ARTIFACT_MANIFEST_SHA256", "1" * 64)
    with pytest.raises(launcher.LaunchError, match="manifest sha256 mismatch"):
        launcher.validate(artifact, config)

    monkeypatch.setenv("RVS_ARTIFACT_MANIFEST_SHA256", digest)
    assert launcher.validate(artifact, config).manifest_sha256 == digest


def test_launcher_rejects_conflicting_business_pack_environment(
    workdir, launcher, monkeypatch
):
    artifact, manifest, _digest = write_artifact(workdir / "artifact")
    config = write_config(
        workdir / "config" / "instance.json",
        artifact,
        manifest["artifact_id"],
    )

    monkeypatch.setenv("RVS_BUSINESS_PACK", "demo_faq")
    with pytest.raises(launcher.LaunchError, match="conflicts with artifact business pack"):
        launcher.validate(artifact, config)

    monkeypatch.setenv("RVS_BUSINESS_PACK", "none")
    with pytest.raises(launcher.LaunchError, match="conflicts with artifact business pack"):
        launcher.validate(artifact, config)

    monkeypatch.setenv("RVS_BUSINESS_PACK", "robot_vacuum")
    assert launcher.validate(artifact, config).business_pack == "robot_vacuum"


def test_launcher_main_fails_closed_without_exec(
    workdir, launcher, monkeypatch, capsys
):
    artifact, manifest, _digest = write_artifact(workdir / "artifact")
    config = write_config(
        workdir / "config" / "instance.json",
        artifact,
        "robot_vacuum-v4-other",
    )
    called = []
    monkeypatch.setattr(launcher.os, "execv", lambda *args: called.append(args))

    code = launcher.main(
        ["--artifact-root", str(artifact), "--instance-config", str(config)]
    )
    assert code == 2
    assert called == []
    assert "artifact_id mismatch" in capsys.readouterr().err


def test_launcher_imports_only_the_standard_library():
    tree = ast.parse(LAUNCHER.read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and not node.level:
            imported.add((node.module or "").split(".")[0])
    assert imported
    assert imported <= set(sys.stdlib_module_names)


def _dockerfile_stages(text: str) -> tuple[list[str], dict[str, str]]:
    pattern = re.compile(r"(?mi)^FROM\s+(\S+)(?:\s+AS\s+(\S+))?\s*$")
    matches = list(pattern.finditer(text))
    order: list[str] = []
    stages: dict[str, str] = {}
    for index, match in enumerate(matches):
        name = match.group(2) or f"stage{index}"
        order.append(name)
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        stages[name] = text[match.start():end]
    return order, stages


def test_dockerfile_platform_target_contains_only_dependencies_and_launcher():
    order, stages = _dockerfile_stages(DOCKERFILE.read_text(encoding="utf-8"))
    assert order[:2] == ["torch_wheels", "base"]
    assert "platform" in stages
    assert order[-1] == "app"

    platform = stages["platform"]
    assert "launch_artifact.py" in platform
    assert "healthcheck.py" in platform
    assert 'ENTRYPOINT ["python", "/usr/local/bin/launch_artifact.py"]' in platform
    for forbidden in (
        "/app/runtime",
        "/app/business",
        "/app/project.json",
        "/app/robot_vacuum",
        "/app/product_ui",
        "COPY assets",
        "COPY outputs",
        "docker/entrypoint.py",
    ):
        assert forbidden not in platform

    # Dependencies come from the shared named base; the default stage remains
    # the original source-build image.
    assert "requirements-docker.txt" in stages["base"]
    assert "requirements.txt" in stages["base"]
    app = stages["app"]
    assert "COPY --chown=rvs:rvs runtime /app/runtime" in app
    assert "COPY --chown=rvs:rvs business /app/business" in app
    assert "docker/entrypoint.py" in app
    assert "launch_artifact.py" not in app
    assert "USER 10001:10001" in platform
    assert "USER 10001:10001" in app


def _squash_dockerfile(text: str) -> str:
    return " ".join(text.replace("\\", " ").split())


def test_dockerfile_torch_wheel_context_is_opt_in_exact_and_digest_verified():
    text = DOCKERFILE.read_text(encoding="utf-8")
    order, stages = _dockerfile_stages(text)
    assert order[:2] == ["torch_wheels", "base"]
    assert "FROM scratch AS torch_wheels" in text
    assert "# Build override: --build-context torch_wheels=<path>" in text

    torch_stage = stages["torch_wheels"]
    assert "COPY" not in torch_stage
    assert "RUN" not in torch_stage

    base = stages["base"]
    # The optional wheel context is mounted only in the torch layer.
    assert text.count("from=torch_wheels") == 1
    assert "--mount=type=bind,from=torch_wheels,target=/wheels,ro" in base
    assert text.count("target=/wheels") == 1

    # Exactly one filename and one pinned digest; no globs or unverified path.
    assert TORCH_WHEEL in base
    assert TORCH_SHA256 in base
    assert "sha256sum -c -" in base
    assert '"$TORCH_WHEEL"' in base
    assert '[ -e "$TORCH_WHEEL" ]' in base
    assert '[ -f "$TORCH_WHEEL" ]' in base
    for pattern in ("*.whl", "/wheels/*", "torch-*"):
        assert pattern not in base

    wheel_branch, else_branch = base.split("else", 1)
    wheel_squashed = _squash_dockerfile(wheel_branch)
    else_squashed = _squash_dockerfile(else_branch)
    official = (
        "python -m pip install --no-cache-dir "
        "--index-url https://download.pytorch.org/whl/cpu "
        "--extra-index-url https://pypi.org/simple "
        "-r /app/requirements-docker.txt"
    )
    # Both branches retain the same index, constraints and dependencies.
    assert official in wheel_squashed
    assert official in else_squashed
    assert '-r /app/requirements-docker.txt "$TORCH_WHEEL"' in wheel_squashed
    # The wheel is an explicit input only in the mounted-wheel branch.
    assert '"$TORCH_WHEEL"' not in else_squashed

    # requirements.txt is copied after the exact torch layer so normal
    # requirement edits do not invalidate the verified torch install layer.
    assert "COPY requirements.txt requirements-docker.txt /app/" not in base
    copy_docker = base.index("COPY requirements-docker.txt /app/")
    torch_mount = base.index("--mount=type=bind,from=torch_wheels")
    copy_requirements = base.index("COPY requirements.txt /app/")
    second_pip = base.index("python -m pip install -r /app/requirements.txt")
    assert copy_docker < torch_mount < copy_requirements < second_pip


def _compose_path(value: str) -> Path:
    """Normalize Compose's WSL-style absolute path for comparison."""
    match = re.match(r"^/mnt/([A-Za-z])/(.*)$", value)
    if match:
        value = f"{match.group(1).upper()}:/{match.group(2)}"
    return Path(value).resolve()


def test_artifact_compose_mounts_explicit_complete_artifact_and_isolated_data():
    text = ARTIFACT_COMPOSE.read_text(encoding="utf-8")
    compose = yaml.safe_load(text)
    assert set(compose["services"]) == {"platform"}
    service = compose["services"]["platform"]

    # `docker compose -f deploy/compose.artifact.yml` uses deploy/ as the
    # project directory, so the Dockerfile build context must be its parent.
    assert service["build"]["context"] == ".."
    resolved_context = (ARTIFACT_COMPOSE.parent / service["build"]["context"]).resolve()
    assert resolved_context == ROOT
    assert (resolved_context / "Dockerfile").is_file()
    assert service["build"]["target"] == "platform"
    assert service["user"] == "10001:10001"
    assert service["image"] == "${RVS_ARTIFACT_IMAGE:-rvs-artifact-platform:local}"

    environment = service["environment"]
    assert environment["RVS_ARTIFACT_ROOT"] == "/artifact"
    assert environment["RVS_INSTANCE_CONFIG"] == "/config/instance.json"
    assert environment["RVS_SERVE_STATIC"] == "true"
    assert ":?" in environment["RVS_ADMIN_TOKEN"]
    assert ":?" in environment["RVS_ACCESS_TOKEN"]
    # The explicit provider env file owns both providers; there must be no
    # process-level credential passthrough that could make readiness unreliable.
    assert "DEEPSEEK_API_KEY" not in environment
    assert "DASHSCOPE_API_KEY" not in environment

    volumes = "\n".join(service["volumes"])
    assert "${RVS_ARTIFACT_HOST_DIR:?" in volumes
    assert ":/artifact:ro" in volumes
    assert "${RVS_INSTANCE_CONFIG_FILE:?" in volumes
    assert ":/config/instance.json:ro" in volumes
    assert "${RVS_PROVIDER_ENV_FILE:?" in volumes
    assert ":/config/provider.env:ro" in volumes
    assert "artifact-data:/data" in volumes
    assert not any("/assets" in item or "./assets" in item for item in service["volumes"])

    assert service["ports"] == ["127.0.0.1:${RVS_ARTIFACT_PORT:-0}:8000"]
    assert "0.0.0.0:" not in "\n".join(service["ports"])
    assert compose["volumes"]["artifact-data"]["name"] == (
        "${RVS_DATA_VOLUME:?RVS_DATA_VOLUME must be an explicit volume name}"
    )

    # Every documented deployment variable is a comment, not a YAML key.
    for variable in (
        "RVS_ARTIFACT_HOST_DIR",
        "RVS_INSTANCE_CONFIG_FILE",
        "RVS_PROVIDER_ENV_FILE",
        "RVS_DATA_VOLUME",
        "RVS_ARTIFACT_PORT",
        "RVS_ARTIFACT_MANIFEST_SHA256",
    ):
        assert f"#   {variable}" in text
    assert "rvs-backend:smoke" not in text

    # The documented provider env file keys are names only: no credential
    # values, no YAML passthrough and no example secrets in comments.
    for key in (
        "DEEPSEEK_API_KEY",
        "DASHSCOPE_API_KEY",
        "AH_VISION_ENABLED",
        "AH_VISION_MODEL",
        "RVS_KNOWLEDGE_DSN",
    ):
        assert key in text
        assert f"{key}=" not in text
    assert "environment_file=/config/provider.env" in text
    assert "empty file" in text
    assert "sk-" not in text


def test_artifact_compose_config_resolves_repository_root_and_provider_env(workdir):
    if shutil.which("docker") is None:
        pytest.skip("docker CLI is unavailable")
    artifact_dir = workdir / "artifact"
    artifact_dir.mkdir()
    provider_env = workdir / "provider.env"
    provider_env.write_text("", encoding="utf-8")
    instance_file = workdir / "instance.json"
    instance_file.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "instance_id": "inst-compose-contract",
                "artifact_id": "robot_vacuum-v4-contract",
                "artifact_root": "/artifact",
                "name": "compose contract",
                "scenario": "robot_vacuum",
                "version": 4,
                "workflow": "agent",
                "host": "0.0.0.0",
                "port": 8000,
                "storage_root": "/data/storage",
                "environment_file": "/config/provider.env",
                "asset_bindings": {},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    data_volume = f"rvs-contract-{uuid.uuid4().hex[:12]}"
    env_file = workdir / "compose.env"
    placeholders = {
        "RVS_ARTIFACT_HOST_DIR": str(artifact_dir),
        "RVS_INSTANCE_CONFIG_FILE": str(instance_file),
        "RVS_PROVIDER_ENV_FILE": str(provider_env),
        "RVS_DATA_VOLUME": data_volume,
        "RVS_ADMIN_TOKEN": "synthetic-admin-token",
        "RVS_ACCESS_TOKEN": "synthetic-access-token",
        "RVS_ARTIFACT_PORT": "0",
        "RVS_ARTIFACT_IMAGE": "rvs-artifact-platform:contract",
    }
    env_file.write_text(
        "\n".join(f"{key}={value}" for key, value in placeholders.items()) + "\n",
        encoding="utf-8",
    )

    completed = subprocess.run(
        [
            "docker",
            "compose",
            "--env-file",
            str(env_file),
            "-f",
            str(ARTIFACT_COMPOSE),
            "-p",
            f"rvs-contract-{uuid.uuid4().hex[:12]}",
            "config",
            "--format",
            "json",
        ],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=120,
    )
    if completed.returncode != 0:
        # The managed sandbox may expose the docker CLI while hiding the
        # daemon socket.  That is an environment limit, not a compose defect;
        # the static test above still verifies the resolved context root.
        stderr = completed.stderr.strip()
        for marker in (
            "DockerEngine is not ready",
            "Cannot connect to the Docker daemon",
            "docker.sock",
            "permission denied while trying to connect to the Docker daemon",
        ):
            if marker.lower() in stderr.lower():
                pytest.skip(f"docker compose config unavailable: {stderr}")
    assert completed.returncode == 0, completed.stderr
    compose = json.loads(completed.stdout)
    service = compose["services"]["platform"]

    # With deploy/ as the default project directory, ".." must resolve to the
    # repository root that owns Dockerfile, not to deploy/.
    context = _compose_path(service["build"]["context"])
    assert context == ROOT
    assert (context / "Dockerfile").is_file()
    assert service["build"]["target"] == "platform"
    assert service["environment"]["RVS_SERVE_STATIC"] == "true"
    assert "DEEPSEEK_API_KEY" not in service["environment"]
    assert "DASHSCOPE_API_KEY" not in service["environment"]

    provider_mounts = [
        item for item in service["volumes"] if item.get("target") == "/config/provider.env"
    ]
    assert len(provider_mounts) == 1
    assert provider_mounts[0]["read_only"] is True
    assert _compose_path(provider_mounts[0]["source"]) == provider_env.resolve()
    assert provider_env.read_text(encoding="utf-8") == ""
    assert json.loads(instance_file.read_text(encoding="utf-8"))[
        "environment_file"
    ] == "/config/provider.env"
    assert compose["volumes"]["artifact-data"]["name"] == data_volume
