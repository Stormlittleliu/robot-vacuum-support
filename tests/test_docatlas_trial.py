# -*- coding: utf-8 -*-
"""Focused regressions for the opt-in local DocAtlas T4 pilot.

The subprocess is mocked here only as a component boundary.  No network, real
PDF, provider or bridge is used.  The product-level SSE assertion still goes
through the real ``run_visual_turn`` -> ``_persist_image_answer`` path.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys
import threading
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
for _path in (ROOT, ROOT / "runtime"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from fastapi.testclient import TestClient  # noqa: E402

from business.robot_vacuum_visual import docatlas, plugin as plugin_module  # noqa: E402
from business.robot_vacuum_visual.plugin import RobotVacuumVisualPack  # noqa: E402
from modules.instances.runtime import image_dialog, server  # noqa: E402

ACCESS_TOKEN = "user-docatlas-token"
ADMIN_TOKEN = "admin-docatlas-token"

HASH = docatlas.T4_PDF_SHA256
OFFICIAL = docatlas.OFFICIAL_T4_URL
QUOTE = "用十字螺丝刀拆下边刷固定螺丝。"
LOCAL_STEP = "拆下边刷固定螺丝，取下旧的边刷。"


def _procedure() -> dict:
    return {
        "model_key": "roborock-t4",
        "procedure_key": "side-brush-replacement",
        "title": "T4 边刷更换",
        "source_url": OFFICIAL,
        "source_page": 16,
        "steps": [
            {
                "id": "step-1",
                "text": LOCAL_STEP,
                "media_id": "media-brush",
            }
        ],
    }


class LookupRecorder:
    def __init__(self, result=None):
        self.result = result
        self.calls: list[tuple[str, str]] = []

    def __call__(self, model_key: str, procedure_key: str):
        self.calls.append((model_key, procedure_key))
        return self.result


def _payload(**overrides) -> dict:
    payload = {
        "schema_version": docatlas.SCHEMA_VERSION,
        "status": "answered",
        "answer": "关机后拆下旧边刷，再装回新的边刷。",
        "source": {"sha256": HASH},
        "citations": [{"page": 16, "quote": QUOTE}],
    }
    payload.update(overrides)
    return payload


def _exit2_payload(error_code: str) -> dict:
    return {
        "schema_version": docatlas.SCHEMA_VERSION,
        "metadata": {"error_code": error_code},
        "debug": "must-not-surface",
    }


def _fake_bridge(monkeypatch, *, payload=None, returncode=0, stdout=None):
    calls: list[tuple[list[str], dict]] = []

    def fake_run(argv, **kwargs):
        calls.append((list(argv), dict(kwargs)))
        output = (
            stdout
            if stdout is not None
            else json.dumps(payload if payload is not None else _payload()).encode("utf-8")
        )
        stream = kwargs.get("stdout")
        if not hasattr(stream, "write"):
            raise AssertionError("bridge stdout must be a writable file, not a PIPE")
        stream.write(output)
        stream.flush()
        return SimpleNamespace(returncode=returncode, stderr=b"sk-must-not-leak")

    monkeypatch.setattr(docatlas.subprocess, "run", fake_run)
    return calls


def _configure(monkeypatch, work_root: Path) -> dict[str, str]:
    pdf = work_root / "official-t4.pdf"
    pdf.write_bytes(b"%PDF-1.4\nsynthetic-test-pdf\n")
    bridge = work_root / "bridge.py"
    bridge.write_text("print('{}')\n", encoding="utf-8")
    python = work_root / "python.exe"
    python.write_bytes(b"")
    monkeypatch.setenv(docatlas.PDF_ENV, str(pdf))
    monkeypatch.setenv(docatlas.BRIDGE_ENV, str(bridge))
    monkeypatch.setenv(docatlas.PYTHON_ENV, str(python))
    return {
        "pdf": str(pdf),
        "bridge": str(bridge),
        "python": str(python),
    }


def _clear_config(monkeypatch) -> None:
    for name in docatlas.CONFIG_ENVS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv(docatlas.PROVIDER_ENV, raising=False)


@pytest.fixture()
def work_root():
    base = ROOT / ".pytest-eval-tmp" / "docatlas-trial"
    base.mkdir(parents=True, exist_ok=True)
    target = base / uuid.uuid4().hex
    target.mkdir()
    try:
        yield target
    finally:
        shutil.rmtree(target, ignore_errors=True)


# ---------------------------------------------------------------------------
# Enabled bridge: argv, contract, evidence
# ---------------------------------------------------------------------------


def test_enabled_answered_uses_direct_argv_and_returns_ordered_evidence(
    monkeypatch, work_root
):
    _clear_config(monkeypatch)
    files = _configure(monkeypatch, work_root)
    monkeypatch.setattr(docatlas, "_sha256_file", lambda path: HASH)
    monkeypatch.setenv("DASHSCOPE_API_KEY", "sk-provider-ok")
    monkeypatch.setenv("UNRELATED_SECRET", "must-not-reach-child")
    calls = _fake_bridge(
        monkeypatch,
        payload=_payload(
            answer=(
                "关机后拆下旧边刷，再装回新的边刷。"
                f"本地文件：{files['pdf']}"
            ),
            citations=[
                {"page": 16, "quote": QUOTE, "unexpected": "drop-me"},
                {"page": 17, "quote": "装回新的边刷并拧紧固定螺丝。"},
            ],
        ),
    )
    lookup = LookupRecorder(_procedure())
    prompt = "石头 T4 的边刷怎么更换？"

    result = RobotVacuumVisualPack().guide_image_turn(
        prompt=prompt,
        history=[],
        observation=None,
        lookup=lookup,
    )

    assert result is not None
    assert result["action"] == "show_procedure"
    assert result["source_url"] == OFFICIAL
    assert result["source_page"] == 16
    assert result["source_sha256"] == HASH
    assert result["citations"] == [
        {"page": 16, "quote": QUOTE},
        {"page": 17, "quote": "装回新的边刷并拧紧固定螺丝。"},
    ]
    assert "#page=16" in result["answer"]
    assert QUOTE in result["answer"]
    assert OFFICIAL in result["answer"]
    assert result["media_id"] == "media-brush"
    serialized = json.dumps(result, ensure_ascii=False)
    assert files["pdf"] not in serialized
    assert files["bridge"] not in serialized
    assert files["python"] not in serialized
    assert "sk-must-not-leak" not in serialized

    assert lookup.calls == [("roborock-t4", "side-brush-replacement")]
    assert len(calls) == 1
    argv, kwargs = calls[0]
    assert argv == [
        files["python"],
        files["bridge"],
        "--pdf",
        files["pdf"],
        "--question",
        prompt,
    ]
    assert kwargs["shell"] is False
    assert kwargs["timeout"] == 90
    assert kwargs["stdin"] is subprocess.DEVNULL
    assert kwargs["stdout"] is not subprocess.PIPE
    assert hasattr(kwargs["stdout"], "write")
    assert hasattr(kwargs["stdout"], "seek")
    assert hasattr(kwargs["stdout"], "read")
    assert kwargs["stderr"] is subprocess.DEVNULL
    assert kwargs["env"]["DASHSCOPE_API_KEY"] == "sk-provider-ok"
    assert "UNRELATED_SECRET" not in kwargs["env"]
    if os.name == "nt":
        assert kwargs["creationflags"] & subprocess.CREATE_NO_WINDOW
        assert "startupinfo" in kwargs


def test_bridge_stdout_is_seekable_file_and_timeout_is_checked(
    monkeypatch, work_root
):
    _clear_config(monkeypatch)
    _configure(monkeypatch, work_root)
    monkeypatch.setattr(docatlas, "_sha256_file", lambda path: HASH)
    calls = _fake_bridge(monkeypatch, payload=_payload())

    result = RobotVacuumVisualPack().guide_image_turn(
        prompt="石头 T4 的边刷怎么更换？",
        history=[],
        observation=None,
        lookup=LookupRecorder(_procedure()),
    )

    assert result is not None and result["action"] == "show_procedure"
    kwargs = calls[0][1]
    assert kwargs["timeout"] == 90
    assert kwargs["shell"] is False
    assert kwargs["stdout"] is not subprocess.PIPE
    assert hasattr(kwargs["stdout"], "seek")
    assert hasattr(kwargs["stdout"], "read")


def test_tempfile_oserror_fails_closed_without_leaked_text(
    monkeypatch, work_root
):
    _clear_config(monkeypatch)
    _configure(monkeypatch, work_root)
    monkeypatch.setattr(docatlas, "_sha256_file", lambda path: HASH)

    def fail_tempfile(*args, **kwargs):
        raise OSError("synthetic tempfile failure sk-must-not-leak")

    monkeypatch.setattr(docatlas.tempfile, "TemporaryFile", fail_tempfile)

    result = RobotVacuumVisualPack().guide_image_turn(
        prompt="石头 T4 的边刷怎么更换？",
        history=[],
        observation=None,
        lookup=LookupRecorder(_procedure()),
    )

    assert result is not None
    assert result["action"] == "no_procedure"
    assert "暂时不可用" in result["answer"]
    assert "citations" not in result
    serialized = json.dumps(result, ensure_ascii=False)
    assert "synthetic tempfile failure" not in serialized
    assert "sk-must-not-leak" not in serialized


def test_bridge_output_over_bound_uses_existing_output_error(
    monkeypatch, work_root
):
    _clear_config(monkeypatch)
    _configure(monkeypatch, work_root)
    monkeypatch.setattr(docatlas, "_sha256_file", lambda path: HASH)
    _fake_bridge(monkeypatch, stdout=b"x" * (docatlas.MAX_BRIDGE_OUTPUT_BYTES + 1))

    config = docatlas.load_config()
    assert config is not None
    with pytest.raises(docatlas.DocAtlasError) as excinfo:
        docatlas.query_t4("石头 T4 边刷怎么更换？", config=config)
    assert excinfo.value.code == "docatlas_output_too_large"


@pytest.mark.parametrize(
    "prompt",
    [
        "我的扫地机器人型号是 S5，想知道 T4 的边刷更换步骤能直接用于我的机器吗？",
        "我的机器是科沃斯 T4，边刷怎么更换？",
    ],
)
def test_unsupported_device_never_uses_bridge_or_local_t4_steps(
    monkeypatch, work_root, prompt
):
    _clear_config(monkeypatch)
    _configure(monkeypatch, work_root)
    monkeypatch.setattr(docatlas, "_sha256_file", lambda path: HASH)
    calls = _fake_bridge(monkeypatch, payload=_payload())
    lookup = LookupRecorder(_procedure())

    result = RobotVacuumVisualPack().guide_image_turn(
        prompt=prompt,
        history=[],
        observation=None,
        lookup=lookup,
    )

    assert result is not None
    assert result["action"] == "no_procedure"
    assert "T4" in result["answer"]
    assert LOCAL_STEP not in result["answer"]
    assert "citations" not in result
    assert "source_url" not in result
    assert "source_sha256" not in result
    assert calls == []
    assert lookup.calls == []


def test_unknown_brand_in_owner_declaration_never_uses_t4(
    monkeypatch, work_root
):
    _clear_config(monkeypatch)
    _configure(monkeypatch, work_root)
    monkeypatch.setattr(docatlas, "_sha256_file", lambda path: HASH)
    calls = _fake_bridge(monkeypatch, payload=_payload())
    lookup = LookupRecorder(_procedure())

    result = RobotVacuumVisualPack().guide_image_turn(
        prompt="我的机器人是博世 T4，边刷怎么更换？",
        history=[],
        observation=None,
        lookup=lookup,
    )

    assert result is not None
    assert result["action"] in {"confirm_model", "no_procedure"}
    assert LOCAL_STEP not in result["answer"]
    assert "citations" not in result
    assert calls == []
    assert lookup.calls == []


def test_other_owner_model_with_t4_comparison_never_uses_t4(
    monkeypatch, work_root
):
    _clear_config(monkeypatch)
    _configure(monkeypatch, work_root)
    monkeypatch.setattr(docatlas, "_sha256_file", lambda path: HASH)
    calls = _fake_bridge(monkeypatch, payload=_payload())
    lookup = LookupRecorder(_procedure())

    result = RobotVacuumVisualPack().guide_image_turn(
        prompt="我的机器是石头 Q Revo。顺便问石头 T4 的边刷如何更换以便对照？",
        history=[],
        observation=None,
        lookup=lookup,
    )

    assert result is not None
    assert result["action"] == "no_procedure"
    assert "Q Revo" in result["answer"]
    assert LOCAL_STEP not in result["answer"]
    assert "citations" not in result
    assert calls == []
    assert lookup.calls == []


def test_explicit_t4_negation_does_not_inherit_history(monkeypatch, work_root):
    _clear_config(monkeypatch)
    _configure(monkeypatch, work_root)
    monkeypatch.setattr(docatlas, "_sha256_file", lambda path: HASH)
    calls = _fake_bridge(monkeypatch, payload=_payload())
    lookup = LookupRecorder(_procedure())

    result = RobotVacuumVisualPack().guide_image_turn(
        prompt="这台不是石头 T4，边刷怎么更换？",
        history=[{"role": "user", "content": "我的型号是石头 T4"}],
        observation=None,
        lookup=lookup,
    )

    assert result is not None
    assert result["action"] == "confirm_model"
    assert LOCAL_STEP not in result["answer"]
    assert "citations" not in result
    assert calls == []
    assert lookup.calls == []


def test_newer_historic_t4_negation_stops_history_fallback(
    monkeypatch, work_root
):
    _clear_config(monkeypatch)
    _configure(monkeypatch, work_root)
    monkeypatch.setattr(docatlas, "_sha256_file", lambda path: HASH)
    calls = _fake_bridge(monkeypatch, payload=_payload())
    lookup = LookupRecorder(_procedure())

    result = RobotVacuumVisualPack().guide_image_turn(
        prompt="那边刷怎么更换？",
        history=[
            {"role": "user", "content": "我的型号是石头 T4"},
            {"role": "user", "content": "这台不是石头 T4。"},
        ],
        observation=None,
        lookup=lookup,
    )

    assert result is not None
    assert result["action"] == "confirm_model"
    assert LOCAL_STEP not in result["answer"]
    assert "citations" not in result
    assert calls == []
    assert lookup.calls == []


def test_newer_historic_model_invalidation_stops_history_fallback(
    monkeypatch, work_root
):
    _clear_config(monkeypatch)
    _configure(monkeypatch, work_root)
    monkeypatch.setattr(docatlas, "_sha256_file", lambda path: HASH)
    calls = _fake_bridge(monkeypatch, payload=_payload())
    lookup = LookupRecorder(_procedure())

    result = RobotVacuumVisualPack().guide_image_turn(
        prompt="那边刷怎么更换？",
        history=[
            {"role": "user", "content": "我的型号是石头 T4"},
            {"role": "user", "content": "型号记错了，具体型号不知道。"},
        ],
        observation=None,
        lookup=lookup,
    )

    assert result is not None
    assert result["action"] == "confirm_model"
    assert LOCAL_STEP not in result["answer"]
    assert "citations" not in result
    assert calls == []
    assert lookup.calls == []


def test_newer_t4_reconfirmation_supersedes_older_s5(
    monkeypatch, work_root
):
    _clear_config(monkeypatch)
    _configure(monkeypatch, work_root)
    monkeypatch.setattr(docatlas, "_sha256_file", lambda path: HASH)
    calls = _fake_bridge(monkeypatch, payload=_payload())
    lookup = LookupRecorder(_procedure())

    result = RobotVacuumVisualPack().guide_image_turn(
        prompt="T4 的边刷怎么更换？",
        history=[
            {"role": "user", "content": "我的机器是 S5"},
            {"role": "user", "content": "我的型号是石头 T4"},
        ],
        observation=None,
        lookup=lookup,
    )

    assert result is not None
    assert result["action"] == "show_procedure"
    assert result["source_sha256"] == HASH
    assert LOCAL_STEP not in result["answer"]
    assert calls and calls[0][0][-1] == "T4 的边刷怎么更换？"
    assert lookup.calls == [("roborock-t4", "side-brush-replacement")]


def test_comparison_only_t4_history_is_not_a_model_fact(
    monkeypatch, work_root
):
    _clear_config(monkeypatch)
    _configure(monkeypatch, work_root)
    monkeypatch.setattr(docatlas, "_sha256_file", lambda path: HASH)
    calls = _fake_bridge(monkeypatch, payload=_payload())
    lookup = LookupRecorder(_procedure())

    result = RobotVacuumVisualPack().guide_image_turn(
        prompt="那边刷怎么更换？",
        history=[
            {"role": "user", "content": "我的机器型号是S5。"},
            {
                "role": "user",
                "content": "石头 T4 的边刷更换步骤能直接用于我的设备吗？",
            },
        ],
        observation=None,
        lookup=lookup,
    )

    assert result is not None
    assert result["action"] == "no_procedure"
    assert "S5" in result["answer"]
    assert LOCAL_STEP not in result["answer"]
    assert "citations" not in result
    assert calls == []
    assert lookup.calls == []


def test_t4_and_other_model_ambiguity_requires_confirmation(
    monkeypatch, work_root
):
    _clear_config(monkeypatch)
    _configure(monkeypatch, work_root)
    monkeypatch.setattr(docatlas, "_sha256_file", lambda path: HASH)
    calls = _fake_bridge(monkeypatch, payload=_payload())
    lookup = LookupRecorder(_procedure())

    result = RobotVacuumVisualPack().guide_image_turn(
        prompt="T4 和 S5 的边刷怎么更换？",
        history=[],
        observation=None,
        lookup=lookup,
    )

    assert result is not None
    assert result["action"] == "confirm_model"
    assert LOCAL_STEP not in result["answer"]
    assert "citations" not in result
    assert calls == []
    assert lookup.calls == []


@pytest.mark.parametrize(
    "prompt",
    [
        "T4 的边刷怎么更换？",
        "石头 T4 的边刷怎么更换？",
        "Roborock T4 的边刷怎么更换？",
        "我的机器是石头 T4，边刷怎么更换？",
        "我的机器人是石头 T4，边刷怎么更换？",
    ],
)
def test_plain_and_branded_t4_still_use_docatlas(monkeypatch, work_root, prompt):
    _clear_config(monkeypatch)
    _configure(monkeypatch, work_root)
    monkeypatch.setattr(docatlas, "_sha256_file", lambda path: HASH)
    calls = _fake_bridge(monkeypatch, payload=_payload())

    result = RobotVacuumVisualPack().guide_image_turn(
        prompt=prompt,
        history=[],
        observation=None,
        lookup=LookupRecorder(_procedure()),
    )

    assert result is not None
    assert result["action"] == "show_procedure"
    assert result["source_sha256"] == HASH
    assert len(calls) == 1
    assert calls[0][0][-1] == prompt


def test_unsupported_history_blocks_latest_t4_reference(monkeypatch, work_root):
    _clear_config(monkeypatch)
    _configure(monkeypatch, work_root)
    monkeypatch.setattr(docatlas, "_sha256_file", lambda path: HASH)
    calls = _fake_bridge(monkeypatch, payload=_payload())
    lookup = LookupRecorder(_procedure())

    result = RobotVacuumVisualPack().guide_image_turn(
        prompt="T4 的边刷更换步骤能直接用于我的机器吗？",
        history=[{"role": "user", "content": "我的机器是 S5"}],
        observation=None,
        lookup=lookup,
    )

    assert result is not None
    assert result["action"] == "no_procedure"
    assert "S5" in result["answer"]
    assert LOCAL_STEP not in result["answer"]
    assert "citations" not in result
    assert calls == []
    assert lookup.calls == []


def test_unsupported_history_with_split_t4_request_requires_confirmation(
    monkeypatch, work_root
):
    _clear_config(monkeypatch)
    _configure(monkeypatch, work_root)
    monkeypatch.setattr(docatlas, "_sha256_file", lambda path: HASH)
    calls = _fake_bridge(monkeypatch, payload=_payload())
    lookup = LookupRecorder(_procedure())

    result = RobotVacuumVisualPack().guide_image_turn(
        prompt="T4 的边刷怎么更换？",
        history=[{"role": "user", "content": "我的机器是 S5"}],
        observation=None,
        lookup=lookup,
    )

    assert result is not None
    assert result["action"] == "confirm_model"
    assert LOCAL_STEP not in result["answer"]
    assert "citations" not in result
    assert calls == []
    assert lookup.calls == []


def test_exact_bridge_control_env_is_allowed_without_broad_forwarding(
    monkeypatch, work_root
):
    _clear_config(monkeypatch)
    _configure(monkeypatch, work_root)
    monkeypatch.setattr(docatlas, "_sha256_file", lambda path: HASH)
    for name in docatlas.BRIDGE_CONTROL_ENVS:
        monkeypatch.setenv(name, "1")
    monkeypatch.setenv("DOCATLAS_BRIDGE_UNLISTED", "must-not-pass")
    monkeypatch.setenv("DOCATLAS_OTHER", "must-not-pass")
    monkeypatch.setenv("UNRELATED_SECRET", "must-not-pass")
    calls = _fake_bridge(monkeypatch, payload=_payload())

    result = RobotVacuumVisualPack().guide_image_turn(
        prompt="石头 T4 的边刷怎么更换？",
        history=[],
        observation=None,
        lookup=LookupRecorder(_procedure()),
    )

    assert result is not None and result["action"] == "show_procedure"
    env = calls[0][1]["env"]
    for name in docatlas.BRIDGE_CONTROL_ENVS:
        assert env[name] == "1"
    assert "DOCATLAS_BRIDGE_UNLISTED" not in env
    assert "DOCATLAS_OTHER" not in env
    assert "UNRELATED_SECRET" not in env


def test_deepseek_mode_forwards_only_exact_key_and_controls(
    monkeypatch, work_root
):
    _clear_config(monkeypatch)
    _configure(monkeypatch, work_root)
    monkeypatch.setattr(docatlas, "_sha256_file", lambda path: HASH)
    monkeypatch.setenv(docatlas.PROVIDER_ENV, "DeepSeek")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "synthetic-deepseek-key")
    monkeypatch.setenv("DASHSCOPE_API_KEY", "synthetic-dashscope-key")
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "synthetic-azure-key")
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-openai-key")
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "https://synthetic.invalid")
    monkeypatch.setenv("DEEPSEEK_MODEL", "synthetic-model")
    monkeypatch.setenv("DOCATLAS_BRIDGE_CACHE", "synthetic-cache")
    monkeypatch.setenv("HTTP_PROXY", "http://synthetic-proxy.invalid")
    calls = _fake_bridge(monkeypatch, payload=_payload())

    result = RobotVacuumVisualPack().guide_image_turn(
        prompt="石头 T4 的边刷怎么更换？",
        history=[],
        observation=None,
        lookup=LookupRecorder(_procedure()),
    )

    assert result is not None and result["action"] == "show_procedure"
    env = calls[0][1]["env"]
    assert env[docatlas.PROVIDER_ENV] == "deepseek"
    assert env["DEEPSEEK_API_KEY"] == "synthetic-deepseek-key"
    assert env["DOCATLAS_BRIDGE_CACHE"] == "synthetic-cache"
    assert env["HTTP_PROXY"] == "http://synthetic-proxy.invalid"
    for stripped in (
        "DASHSCOPE_API_KEY",
        "AZURE_OPENAI_API_KEY",
        "OPENAI_API_KEY",
        "DEEPSEEK_BASE_URL",
        "DEEPSEEK_MODEL",
    ):
        assert stripped not in env


def test_safe_failure_code_is_finite_and_filters_untrusted():
    assert (
        docatlas.safe_failure_code("docatlas_timeout") == "docatlas_timeout"
    )
    assert (
        docatlas.safe_failure_code(
            "docatlas_bridge_provider_not_configured"
        )
        == "docatlas_bridge_provider_not_configured"
    )
    assert (
        docatlas.safe_failure_code("sk-synthetic C:\\private\\manual.pdf")
        == docatlas.GENERIC_FAILURE_CODE
    )


def _stop_query_with(error: BaseException):
    def fail(*args, **kwargs):
        raise error

    return fail


def test_docatlas_failure_logs_only_allowlisted_code(
    monkeypatch, work_root, caplog
):
    _clear_config(monkeypatch)
    _configure(monkeypatch, work_root)
    monkeypatch.setattr(docatlas, "_sha256_file", lambda path: HASH)
    monkeypatch.setattr(
        docatlas,
        "query_t4",
        _stop_query_with(docatlas.DocAtlasError("docatlas_timeout")),
    )
    caplog.set_level(logging.WARNING, logger=plugin_module.__name__)

    result = RobotVacuumVisualPack().guide_image_turn(
        prompt="石头 T4 的边刷怎么更换？",
        history=[],
        observation=None,
        lookup=LookupRecorder(_procedure()),
    )

    assert result == plugin_module._docatlas_unavailable_payload()
    records = [
        record
        for record in caplog.records
        if record.name == plugin_module.__name__
        and record.levelno == logging.WARNING
    ]
    assert len(records) == 1
    assert records[0].getMessage() == (
        f"{plugin_module.DOCATLAS_FAILURE_LOG_PREFIX} docatlas_timeout"
    )


@pytest.mark.parametrize("kind", ["untrusted_code", "unexpected_exception"])
def test_docatlas_failure_log_never_leaks_untrusted_text(
    monkeypatch, work_root, caplog, kind
):
    _clear_config(monkeypatch)
    _configure(monkeypatch, work_root)
    monkeypatch.setattr(docatlas, "_sha256_file", lambda path: HASH)
    secret = "sk-synthetic-log-secret"
    path = "C:\\private\\manual.pdf"
    if kind == "untrusted_code":
        failure: BaseException = docatlas.DocAtlasError(f"{secret} {path}")
    else:
        failure = RuntimeError(f"{secret} {path}")
    monkeypatch.setattr(docatlas, "query_t4", _stop_query_with(failure))
    caplog.set_level(logging.WARNING, logger=plugin_module.__name__)

    result = RobotVacuumVisualPack().guide_image_turn(
        prompt="石头 T4 的边刷怎么更换？",
        history=[],
        observation=None,
        lookup=LookupRecorder(_procedure()),
    )

    assert result == plugin_module._docatlas_unavailable_payload()
    records = [
        record
        for record in caplog.records
        if record.name == plugin_module.__name__
        and record.levelno == logging.WARNING
    ]
    assert len(records) == 1
    assert records[0].getMessage() == (
        f"{plugin_module.DOCATLAS_FAILURE_LOG_PREFIX} "
        f"{docatlas.GENERIC_FAILURE_CODE}"
    )
    assert secret not in caplog.text
    assert "C:\\private" not in caplog.text
    assert "Traceback" not in caplog.text


@pytest.mark.parametrize(
    "bridge_code",
    ["provider_not_configured", "deepseek_auth_unavailable"],
)
def test_exit2_known_error_code_logs_safe_namespace(
    monkeypatch, work_root, caplog, bridge_code
):
    _clear_config(monkeypatch)
    _configure(monkeypatch, work_root)
    monkeypatch.setattr(docatlas, "_sha256_file", lambda path: HASH)
    _fake_bridge(
        monkeypatch,
        payload=_exit2_payload(bridge_code),
        returncode=2,
    )
    caplog.set_level(logging.WARNING, logger=plugin_module.__name__)

    result = RobotVacuumVisualPack().guide_image_turn(
        prompt="石头 T4 的边刷怎么更换？",
        history=[],
        observation=None,
        lookup=LookupRecorder(_procedure()),
    )

    expected_code = f"docatlas_bridge_{bridge_code}"
    assert result == plugin_module._docatlas_unavailable_payload()
    assert result is not None
    assert result["action"] == "no_procedure"
    assert "暂时不可用" in result["answer"]
    assert "citations" not in result
    records = [
        record
        for record in caplog.records
        if record.name == plugin_module.__name__
        and record.levelno == logging.WARNING
    ]
    assert len(records) == 1
    assert records[0].getMessage() == (
        f"{plugin_module.DOCATLAS_FAILURE_LOG_PREFIX} {expected_code}"
    )
    assert "must-not-surface" not in caplog.text


def test_exit2_unknown_or_unsafe_code_logs_exit_nonzero(
    monkeypatch, work_root, caplog
):
    _clear_config(monkeypatch)
    _configure(monkeypatch, work_root)
    monkeypatch.setattr(docatlas, "_sha256_file", lambda path: HASH)
    secret = "sk-synthetic-exit2-secret"
    _fake_bridge(
        monkeypatch,
        payload=_exit2_payload(f"{secret} C:\\private\\manual.pdf"),
        returncode=2,
    )
    caplog.set_level(logging.WARNING, logger=plugin_module.__name__)

    result = RobotVacuumVisualPack().guide_image_turn(
        prompt="石头 T4 的边刷怎么更换？",
        history=[],
        observation=None,
        lookup=LookupRecorder(_procedure()),
    )

    assert result == plugin_module._docatlas_unavailable_payload()
    records = [
        record
        for record in caplog.records
        if record.name == plugin_module.__name__
        and record.levelno == logging.WARNING
    ]
    assert len(records) == 1
    assert records[0].getMessage() == (
        f"{plugin_module.DOCATLAS_FAILURE_LOG_PREFIX} docatlas_exit_nonzero"
    )
    assert secret not in caplog.text
    assert "C:\\private" not in caplog.text
    assert "must-not-surface" not in caplog.text


# ---------------------------------------------------------------------------
# Exit-0 insufficient evidence vs. process/contract failure
# ---------------------------------------------------------------------------


def test_insufficient_evidence_is_explicit_and_has_no_citation(monkeypatch, work_root):
    _clear_config(monkeypatch)
    _configure(monkeypatch, work_root)
    monkeypatch.setattr(docatlas, "_sha256_file", lambda path: HASH)
    _fake_bridge(
        monkeypatch,
        payload=_payload(
            status="insufficient_evidence",
            answer="",
            citations=[],
        ),
    )

    result = RobotVacuumVisualPack().guide_image_turn(
        prompt="石头 T4 边刷怎么更换？",
        history=[],
        observation=None,
        lookup=LookupRecorder(_procedure()),
    )

    assert result is not None
    assert result["action"] == "no_procedure"
    assert "资料不足" in result["answer"]
    assert "citations" not in result
    assert "source_url" not in result
    assert "source_page" not in result
    assert "source_sha256" not in result
    assert LOCAL_STEP not in result["answer"]


@pytest.mark.parametrize("returncode", [2, 7])
def test_nonzero_exit_is_temporary_unavailable_without_old_answer(
    monkeypatch, work_root, returncode
):
    _clear_config(monkeypatch)
    _configure(monkeypatch, work_root)
    monkeypatch.setattr(docatlas, "_sha256_file", lambda path: HASH)
    _fake_bridge(monkeypatch, payload=_payload(), returncode=returncode)

    result = RobotVacuumVisualPack().guide_image_turn(
        prompt="石头 T4 边刷怎么更换？",
        history=[],
        observation=None,
        lookup=LookupRecorder(_procedure()),
    )

    assert result is not None
    assert result["action"] == "no_procedure"
    assert "暂时不可用" in result["answer"]
    assert "citations" not in result
    assert "source_url" not in result
    assert LOCAL_STEP not in result["answer"]


def test_bridge_source_digest_mismatch_is_rejected(monkeypatch, work_root):
    _clear_config(monkeypatch)
    _configure(monkeypatch, work_root)
    monkeypatch.setattr(docatlas, "_sha256_file", lambda path: HASH)
    _fake_bridge(
        monkeypatch,
        payload=_payload(source={"sha256": "0" * 64}),
    )

    result = RobotVacuumVisualPack().guide_image_turn(
        prompt="石头 T4 边刷怎么更换？",
        history=[],
        observation=None,
        lookup=LookupRecorder(_procedure()),
    )

    assert result is not None
    assert result["action"] == "no_procedure"
    assert "暂时不可用" in result["answer"]
    assert "citations" not in result
    assert LOCAL_STEP not in result["answer"]


def test_local_pdf_hash_mismatch_rejects_without_spawning_bridge(
    monkeypatch, work_root
):
    _clear_config(monkeypatch)
    _configure(monkeypatch, work_root)
    monkeypatch.setattr(docatlas, "_sha256_file", lambda path: "0" * 64)
    calls = _fake_bridge(monkeypatch, payload=_payload())

    result = RobotVacuumVisualPack().guide_image_turn(
        prompt="石头 T4 边刷怎么更换？",
        history=[],
        observation=None,
        lookup=LookupRecorder(_procedure()),
    )

    assert result is not None
    assert result["action"] == "no_procedure"
    assert "暂时不可用" in result["answer"]
    assert calls == []


# ---------------------------------------------------------------------------
# Bridge text safety
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "sensitive",
    [
        "Traceback (most recent call last): internal",
        "stderr: internal diagnostic",
        "sk-synthetic-secret-value",
        "C:\\private\\unrelated.pdf",
        r"\\fileserver\share\manual.pdf",
        "/home/other/manual.pdf",
        "/home/客服/内部诊断.log",
        "/private.log",
        "file:///home/other/manual.pdf",
        "https://synthetic-user:synthetic-pass@example.test/manual.pdf",
        "Authorization: Basic c3ludGhldGljOnBhc3M=",
        "Basic c3ludGhldGljOnBhc3M=",
    ],
)
@pytest.mark.parametrize("field", ["answer", "quote"])
def test_sensitive_bridge_text_fails_closed_without_leak(
    monkeypatch, work_root, sensitive, field
):
    _clear_config(monkeypatch)
    _configure(monkeypatch, work_root)
    monkeypatch.setattr(docatlas, "_sha256_file", lambda path: HASH)
    if field == "answer":
        payload = _payload(answer=f"正常操作说明。{sensitive}")
    else:
        payload = _payload(
            citations=[{"page": 16, "quote": f"{QUOTE}{sensitive}"}]
        )
    _fake_bridge(monkeypatch, payload=payload)

    result = RobotVacuumVisualPack().guide_image_turn(
        prompt="石头 T4 的边刷怎么更换？",
        history=[],
        observation=None,
        lookup=LookupRecorder(_procedure()),
    )

    assert result is not None
    assert result["action"] == "no_procedure"
    assert "暂时不可用" in result["answer"]
    assert "citations" not in result
    assert "source_url" not in result
    serialized = json.dumps(result, ensure_ascii=False)
    assert sensitive not in serialized
    assert "Traceback" not in serialized
    assert "stderr" not in serialized
    assert "sk-synthetic" not in serialized
    assert "C:\\private" not in serialized
    assert "/home/other" not in serialized


def test_configured_path_in_quote_is_rejected_not_redacted(monkeypatch, work_root):
    _clear_config(monkeypatch)
    files = _configure(monkeypatch, work_root)
    monkeypatch.setattr(docatlas, "_sha256_file", lambda path: HASH)
    _fake_bridge(
        monkeypatch,
        payload=_payload(
            citations=[{"page": 16, "quote": f"{QUOTE}{files['pdf']}"}]
        ),
    )

    result = RobotVacuumVisualPack().guide_image_turn(
        prompt="石头 T4 的边刷怎么更换？",
        history=[],
        observation=None,
        lookup=LookupRecorder(_procedure()),
    )

    assert result is not None
    assert result["action"] == "no_procedure"
    assert "暂时不可用" in result["answer"]
    assert "citations" not in result
    assert files["pdf"] not in json.dumps(result, ensure_ascii=False)


def test_configured_child_credential_value_fails_closed(monkeypatch, work_root):
    _clear_config(monkeypatch)
    _configure(monkeypatch, work_root)
    secret = "syntheticcredentialvalue123"
    monkeypatch.setenv("DASHSCOPE_API_KEY", secret)
    monkeypatch.setattr(docatlas, "_sha256_file", lambda path: HASH)
    calls = _fake_bridge(
        monkeypatch,
        payload=_payload(answer=f"正常操作说明。{secret}"),
    )

    result = RobotVacuumVisualPack().guide_image_turn(
        prompt="石头 T4 的边刷怎么更换？",
        history=[],
        observation=None,
        lookup=LookupRecorder(_procedure()),
    )

    assert result is not None
    assert result["action"] == "no_procedure"
    assert "暂时不可用" in result["answer"]
    assert "citations" not in result
    assert secret not in json.dumps(result, ensure_ascii=False)
    assert len(calls) == 1


# ---------------------------------------------------------------------------
# All-or-none config / disabled / confirmed 1C
# ---------------------------------------------------------------------------


def test_partial_config_fails_closed_without_old_answer(monkeypatch, work_root):
    _clear_config(monkeypatch)
    only_pdf = work_root / "only.pdf"
    only_pdf.write_bytes(b"%PDF-1.4\n")
    monkeypatch.setenv(docatlas.PDF_ENV, str(only_pdf))

    def fail_if_called(*args, **kwargs):
        raise AssertionError("bridge must not be spawned for partial config")

    monkeypatch.setattr(docatlas.subprocess, "run", fail_if_called)
    result = RobotVacuumVisualPack().guide_image_turn(
        prompt="石头 T4 边刷怎么更换？",
        history=[],
        observation=None,
        lookup=LookupRecorder(_procedure()),
    )

    assert result is not None
    assert result["action"] == "no_procedure"
    assert "暂时不可用" in result["answer"]
    assert "citations" not in result
    assert LOCAL_STEP not in result["answer"]


def test_disabled_config_keeps_the_existing_local_procedure(monkeypatch):
    _clear_config(monkeypatch)

    def fail_if_called(*args, **kwargs):
        raise AssertionError("disabled DocAtlas must not be spawned")

    monkeypatch.setattr(docatlas.subprocess, "run", fail_if_called)
    result = RobotVacuumVisualPack().guide_image_turn(
        prompt="石头 T4 边刷怎么更换？",
        history=[],
        observation=None,
        lookup=LookupRecorder(_procedure()),
    )

    assert result is not None
    assert result["action"] == "show_procedure"
    assert LOCAL_STEP in result["answer"]
    assert "citations" not in result
    assert "source_sha256" not in result


def test_confirmed_mijia_1c_never_calls_the_bridge(monkeypatch, work_root):
    _clear_config(monkeypatch)
    _configure(monkeypatch, work_root)
    monkeypatch.setattr(docatlas, "_sha256_file", lambda path: HASH)

    def fail_if_called(*args, **kwargs):
        raise AssertionError("Mijia 1C must never call the T4 bridge")

    monkeypatch.setattr(docatlas.subprocess, "run", fail_if_called)
    lookup = LookupRecorder(_procedure())
    result = RobotVacuumVisualPack().guide_image_turn(
        prompt="米家 1C 的边刷怎么更换？",
        history=[],
        observation=None,
        lookup=lookup,
    )

    assert result is not None
    assert result["action"] == "no_procedure"
    assert "米家 1C" in result["answer"]
    assert "citations" not in result
    assert lookup.calls == []


# ---------------------------------------------------------------------------
# Platform pass-through validation and persistence
# ---------------------------------------------------------------------------


def test_run_visual_turn_forwards_only_normalized_evidence():
    class EvidencePack:
        def guide_image_turn(self, *, prompt, history, observation, lookup):
            return {
                "answer": "按官方说明书第 16 页处理。",
                "action": "show_procedure",
                "source_url": OFFICIAL,
                "source_page": 16,
                "source_sha256": HASH,
                "citations": [
                    {
                        "page": 16,
                        "quote": "  用十字螺丝刀拆下边刷固定螺丝。  ",
                        "extra": "drop-me",
                    }
                ],
                "pdf_path": "C:\\private\\official-t4.pdf",
                "bridge_script": "C:\\private\\bridge.py",
            }

    payload = image_dialog.run_visual_turn(
        pack=EvidencePack(),
        records=[],
        prompt="石头 T4 边刷怎么更换？",
        history=[],
        lookup=lambda *_: None,
    )

    assert payload == {
        "answer": "按官方说明书第 16 页处理。",
        "action": "show_procedure",
        "source_url": OFFICIAL,
        "source_page": 16,
        "source_sha256": HASH,
        "citations": [{"page": 16, "quote": "用十字螺丝刀拆下边刷固定螺丝。"}],
    }
    assert "pdf_path" not in payload
    assert "bridge_script" not in payload


@pytest.mark.parametrize(
    "overrides",
    [
        {"citations": [{"page": 26, "quote": "out of range"}]},
        {"citations": [{"page": 16, "quote": ""}]},
        {"source_sha256": "not-a-digest"},
        {"source_url": "C:\\private\\manual.pdf"},
        {"source_page": "C:\\private\\manual.pdf"},
    ],
)
def test_run_visual_turn_rejects_malformed_evidence(overrides):
    class MalformedPack:
        def guide_image_turn(self, *, prompt, history, observation, lookup):
            result = {
                "answer": "按官方说明书处理。",
                "action": "show_procedure",
                "source_url": OFFICIAL,
                "source_page": 16,
                "source_sha256": HASH,
                "citations": [{"page": 16, "quote": QUOTE}],
            }
            result.update(overrides)
            return result

    with pytest.raises(image_dialog.ImageDialogError) as excinfo:
        image_dialog.run_visual_turn(
            pack=MalformedPack(),
            records=[],
            prompt="石头 T4 边刷怎么更换？",
            history=[],
            lookup=lambda *_: None,
        )
    assert excinfo.value.code == "image_guide_invalid"


def _png() -> bytes:
    import io

    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (12, 12), (1, 2, 3)).save(buffer, format="PNG")
    return buffer.getvalue()


class FakeKnowledge:
    def __init__(self) -> None:
        self.media = {
            "media-brush": {
                "id": "media-brush",
                "mime_type": "image/png",
                "data": _png(),
            }
        }

    def get_media(self, asset_id):
        return dict(self.media[asset_id]) if asset_id in self.media else None

    def find_procedure(self, model_key, procedure_key):
        if (model_key, procedure_key) != ("roborock-t4", "side-brush-replacement"):
            return None
        return json.loads(json.dumps(_procedure()))


class FakePack:
    def __init__(self, result):
        self.result = result
        self.calls: list[dict] = []

    def guide_image_turn(self, *, prompt, history, observation, lookup):
        self.calls.append({"prompt": prompt, "observation": observation})
        return self.result


class FakeConfig:
    instance_id = "inst-docatlas-test"
    artifact_id = "art-docatlas-test"
    scenario = "robot_vacuum"
    version = 4
    name = "docatlas test"
    port = 8998
    workflows = ["agent"]
    default_workflow = "agent"
    issues: list = []
    manifest: dict = {}

    def __init__(self, root: Path) -> None:
        self.host = "127.0.0.1"
        self.storage_root = root
        self.sessions_root = root / "sessions"
        self.artifact_root = root / "artifact"
        self.runtime_root = self.artifact_root / "runtime"
        self.product_ui_root = ROOT / "product_ui"
        self.model_root = root / "models"
        self.artifact_root.mkdir(parents=True)
        self.runtime_root.mkdir(parents=True)
        (self.artifact_root / "manifest.json").write_text("{}", encoding="utf-8")
        scenario = self.artifact_root / self.scenario
        scenario.mkdir()
        (scenario / "active.json").write_text("{}", encoding="utf-8")
        self.model_root.mkdir()
        (root / "data" / "auth").mkdir(parents=True)
        (root / "data" / "audit").mkdir(parents=True)

    def credential_names(self):
        return []

    def required_assets(self):
        return []

    def missing_required_assets(self):
        return []

    def missing_bindings(self):
        return []


@pytest.fixture()
def sse_client(work_root, monkeypatch):
    monkeypatch.setenv("RVS_ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.setenv("RVS_ACCESS_TOKEN", ACCESS_TOKEN)
    monkeypatch.setenv("AH_VISION_ENABLED", "1")
    monkeypatch.delenv("RVS_LEGACY_OWNER", raising=False)
    monkeypatch.delenv("RVS_TRUST_PROXY_HEADERS", raising=False)

    app = server.create_app(FakeConfig(work_root))
    app.state.knowledge = FakeKnowledge()
    pack = FakePack(
        {
            "answer": f"按官方说明书第 16 页处理。\n参考：{QUOTE}",
            "action": "show_procedure",
            "source_url": OFFICIAL,
            "source_page": 16,
            "source_sha256": HASH,
            "citations": [{"page": 16, "quote": QUOTE}],
            "pdf_path": "C:\\private\\official-t4.pdf",
        }
    )
    monkeypatch.setattr(server, "_PACK_IMPL", pack)
    monkeypatch.setattr(server, "SUPPORT_ENABLED", False)
    monkeypatch.setattr(server, "latency", None)
    monkeypatch.setattr(image_dialog, "vision_enabled", lambda: True)

    def fake_reserve(manager, store, session_id, *, resume=False):
        reservation = SimpleNamespace(busy=threading.Lock())
        reservation.busy.acquire()
        return reservation

    monkeypatch.setattr(server, "reserve_session", fake_reserve)

    with TestClient(app) as client:
        client.headers.update({"Authorization": f"Bearer {ACCESS_TOKEN}"})
        yield SimpleNamespace(
            client=client,
            store=app.state.store,
            pack=pack,
        )


def _sse_events(text: str) -> list[dict]:
    events: list[dict] = []
    for line in text.splitlines():
        if line.startswith("data: "):
            events.append(json.loads(line[len("data: ") :]))
    return events


def test_sse_and_transcript_persist_only_citations_and_digest(sse_client):
    session = sse_client.client.post(
        "/api/sessions", json={"workflow": "agent"}
    ).json()["session_id"]

    response = sse_client.client.post(
        f"/api/sessions/{session}/messages",
        json={"prompt": "石头 T4 边刷怎么更换？"},
    )
    assert response.status_code == 200, response.text
    events = _sse_events(response.text)
    answer = next(event for event in events if event["type"] == "answer")
    assert answer["citations"] == [{"page": 16, "quote": QUOTE}]
    assert answer["source_sha256"] == HASH
    assert answer["source_url"] == OFFICIAL
    assert answer["source_page"] == 16
    assert "pdf_path" not in answer

    rows = sse_client.store.transcript(session)
    assistant = rows[-1]
    assert assistant["role"] == "assistant"
    assert assistant["citations"] == [{"page": 16, "quote": QUOTE}]
    assert assistant["source_sha256"] == HASH
    assert "pdf_path" not in assistant
    assert "C:\\private\\official-t4.pdf" not in response.text
