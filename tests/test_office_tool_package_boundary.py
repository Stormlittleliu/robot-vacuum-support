# -*- coding: utf-8 -*-
"""Boundary check for the standalone office tool package.

The office handlers moved to ``modules.tools.office``; the old
``modules.runtime.office_tools`` path stays a tiny identity alias.  These are
component checks only: no model, network, server, or scenario construction.
"""
from __future__ import annotations

import ast
import importlib
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / "runtime"
if str(RUNTIME) not in sys.path:
    sys.path.insert(0, str(RUNTIME))

PACKAGE_DIR = RUNTIME / "modules" / "tools"
EXPECTED_TOOL_NAMES = (
    "list_notes",
    "read_note",
    "search_notes",
    "write_note",
    "remember",
    "recall",
    "list_memory",
    "translate",
    "summarize",
)
AGENT_ENGINE_PREFIXES = (
    "core.agent",
    "modules.runtime",
    "modules.instances.runtime",
)


def _imports(path: Path) -> set[str]:
    """Top-level and function-local imports, including ``from pkg import name``."""
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and not node.level:
            module = node.module or ""
            found.add(module)
            found.update(
                f"{module}.{alias.name}" for alias in node.names if alias.name != "*"
            )
    return found


def _fresh_env() -> dict[str, str]:
    """Pin the subprocess import path without mutating this test process."""
    env = os.environ.copy()
    path_entries = [str(RUNTIME), str(ROOT)]
    existing = env.get("PYTHONPATH")
    if existing:
        path_entries.append(existing)
    env["PYTHONPATH"] = os.pathsep.join(path_entries)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONHASHSEED"] = "0"
    return env


def test_legacy_module_is_the_canonical_identity_alias() -> None:
    canonical = importlib.import_module("modules.tools.office")
    legacy = importlib.import_module("modules.runtime.office_tools")

    assert legacy is canonical
    assert sys.modules["modules.runtime.office_tools"] is canonical
    for name in ("NoteStore", "MemoryStore", "build_office_tools"):
        assert getattr(legacy, name) is getattr(canonical, name)


@pytest.mark.parametrize("path", sorted(PACKAGE_DIR.glob("*.py")), ids=lambda p: p.name)
def test_package_does_not_import_agent_engine(path: Path) -> None:
    violations = sorted(
        module
        for module in _imports(path)
        if any(
            module == prefix or module.startswith(prefix + ".")
            for prefix in AGENT_ENGINE_PREFIXES
        )
    )
    assert not violations, f"{path.name} imports agent engine modules: {violations}"


def test_known_descriptor_names_and_source_are_retained() -> None:
    from core.scenarios import pools
    from modules.tools.office import build_office_tools

    tools = build_office_tools(object(), object())
    assert tuple(tool.name for tool in tools) == EXPECTED_TOOL_NAMES
    assert all(tool.description for tool in tools)

    office = pools.toolbox_meta("office")
    assert office is not None
    assert office.source == "modules/tools/office.py"
    assert office.tools == EXPECTED_TOOL_NAMES


def test_package_imports_on_demand_in_a_fresh_process() -> None:
    script = "\n".join(
        [
            "import importlib",
            "import sys",
            "office = importlib.import_module('modules.tools.office')",
            "legacy = importlib.import_module('modules.runtime.office_tools')",
            "assert legacy is office",
            "assert sys.modules['modules.runtime.office_tools'] is office",
            "assert 'core.agent' not in sys.modules",
            "assert 'modules.runtime.framework' not in sys.modules",
            "assert 'modules.instances.runtime.execution' not in sys.modules",
            "assert 'core.llm.factory' not in sys.modules",
            "print('ok')",
        ]
    )
    completed = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(ROOT),
        env=_fresh_env(),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert completed.returncode == 0, (
        f"fresh import failed ({completed.returncode})\n"
        f"stdout:\n{completed.stdout}\nstderr:\n{completed.stderr}"
    )
    assert completed.stdout.strip() == "ok"
