# -*- coding: utf-8 -*-
"""Phase 1A dependency boundary regression for the corrected runtime modules.

The checks are deliberately scoped to the files touched by the forwarding-shim
correction.  ``core.agent.*`` / ``core.llm.port`` / ``core.evaluation.*`` stay
public compatibility shims for the rest of the tree; this test only forbids the
known aliases inside the modules that were migrated to their canonical owners.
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

SCOPED_FILES = (
    "runtime/modules/scenario_format/spec.py",
    "runtime/modules/scenario_format/spec_check.py",
    "runtime/modules/scenario_format/spec_nodes.py",
    "runtime/modules/evaluation/probes.py",
    "runtime/modules/evaluation/run.py",
    "runtime/modules/diagnosis/diagnosis.py",
    "runtime/modules/diagnosis/repair.py",
    "runtime/modules/diagnosis/cli.py",
)

#: Compatibility alias -> canonical owning module.  Do not add unrelated
#: ``core`` modules here: the shims remain supported public entry points.
SHIMMED_IMPORTS = {
    "core.agent.contracts": "modules.contracts.agent",
    "core.agent.framework": "modules.runtime.framework",
    "core.agent.policy_meta": "modules.runtime.policy_meta",
    "core.llm.port": "modules.contracts.model",
    "core.evaluation.tasks": "modules.evaluation.tasks",
    "core.evaluation.run": "modules.evaluation.run",
    "core.evaluation.probes": "modules.evaluation.probes",
    "core.evaluation.gate": "modules.evaluation.gate",
}

#: Canonical owner each corrected file must actually import.
CANONICAL_BY_FILE = {
    "runtime/modules/scenario_format/spec.py": {"modules.contracts.agent"},
    "runtime/modules/scenario_format/spec_check.py": {"modules.runtime.policy_meta"},
    "runtime/modules/scenario_format/spec_nodes.py": {
        "modules.contracts.agent",
        "modules.contracts.model",
        "modules.runtime.framework",
    },
    "runtime/modules/evaluation/probes.py": {
        "modules.contracts.agent",
        "modules.runtime.framework",
    },
    "runtime/modules/evaluation/run.py": {"modules.evaluation.probes"},
    "runtime/modules/diagnosis/diagnosis.py": {"modules.evaluation.tasks"},
    "runtime/modules/diagnosis/repair.py": {
        "modules.evaluation.run",
        "modules.evaluation.tasks",
    },
    "runtime/modules/diagnosis/cli.py": {"modules.evaluation.gate"},
}

#: Function-local imports that keep the heavy runtime model/agent and
#: evaluation packages out of module import time.
LAZY_SEAMS = {
    "runtime/modules/scenario_format/spec.py": {
        "build_from_spec": {"modules.contracts.agent"},
    },
    "runtime/modules/scenario_format/spec_nodes.py": {
        "llm_text": {"modules.contracts.model"},
        "llm_answer": {"modules.contracts.model"},
        "fallback_answer": {"modules.contracts.model"},
        "react_loop": {"modules.contracts.agent", "modules.runtime.framework"},
    },
    "runtime/modules/evaluation/probes.py": {
        "_scenario": {"modules.contracts.agent"},
        "run_probe": {"modules.runtime.framework"},
    },
    "runtime/modules/evaluation/run.py": {
        "main": {"modules.evaluation.probes"},
    },
    "runtime/modules/diagnosis/repair.py": {
        "verify_repair": {"modules.evaluation.run", "modules.evaluation.tasks"},
    },
}

TARGET_MODULES = (
    "modules.scenario_format.spec",
    "modules.scenario_format.spec_check",
    "modules.scenario_format.spec_nodes",
    "modules.evaluation.probes",
    "modules.evaluation.run",
    "modules.diagnosis.diagnosis",
    "modules.diagnosis.repair",
    "modules.diagnosis.cli",
)


def _imports(path: Path) -> list[tuple[str, int, str | None]]:
    """Return ``(dotted module, line, enclosing function or None)``.

    ``from pkg import name`` yields both ``pkg`` and ``pkg.name`` so package
    level aliases (``from core.agent import contracts``) are caught too.
    Relative imports are outside this scope and skipped.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: list[tuple[str, int, str | None]] = []

    def visit(node: ast.AST, scope: str | None = None) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                visit(child, child.name)
                continue
            if isinstance(child, ast.Import):
                for alias in child.names:
                    found.append((alias.name, child.lineno, scope))
            elif isinstance(child, ast.ImportFrom) and not child.level:
                module = child.module or ""
                found.append((module, child.lineno, scope))
                for alias in child.names:
                    if alias.name != "*":
                        found.append((f"{module}.{alias.name}", child.lineno, scope))
            visit(child, scope)

    visit(tree)
    return found


@pytest.mark.parametrize("relpath", SCOPED_FILES)
def test_scoped_files_do_not_import_forwarding_shims(relpath: str) -> None:
    violations = []
    for module, line, _scope in _imports(ROOT / relpath):
        canonical = SHIMMED_IMPORTS.get(module)
        if canonical is not None:
            violations.append(f"{relpath}:{line} imports {module} (use {canonical})")
    assert not violations, "scoped modules must use canonical owners:\n" + "\n".join(violations)


@pytest.mark.parametrize("relpath", SCOPED_FILES)
def test_scoped_files_import_the_canonical_owner(relpath: str) -> None:
    imported = {module for module, _line, _scope in _imports(ROOT / relpath)}
    missing = CANONICAL_BY_FILE[relpath] - imported
    assert not missing, f"{relpath} is missing canonical imports: {sorted(missing)}"


@pytest.mark.parametrize("alias,canonical", sorted(SHIMMED_IMPORTS.items()))
def test_compatibility_shim_is_the_canonical_module(alias: str, canonical: str) -> None:
    canonical_module = importlib.import_module(canonical)
    shim_module = importlib.import_module(alias)
    assert shim_module is canonical_module
    assert sys.modules[alias] is canonical_module


@pytest.mark.parametrize("relpath", sorted(LAZY_SEAMS))
def test_known_lazy_import_seams_stay_function_local(relpath: str) -> None:
    imports = _imports(ROOT / relpath)
    for function, modules in LAZY_SEAMS[relpath].items():
        for module in modules:
            matches = [
                (line, scope)
                for imported, line, scope in imports
                if imported == module
            ]
            assert any(scope == function for _line, scope in matches), (
                f"{relpath}: expected lazy import of {module} inside {function}()"
            )
            assert not any(scope is None for _line, scope in matches), (
                f"{relpath}: {module} must not be hoisted to module import time"
            )


def test_scoped_modules_import_in_a_fresh_process() -> None:
    """Catch import cycles that an already-populated pytest process can mask."""
    env = os.environ.copy()
    existing = env.get("PYTHONPATH")
    path_entries = [str(RUNTIME), str(ROOT)]
    if existing:
        path_entries.append(existing)
    env["PYTHONPATH"] = os.pathsep.join(path_entries)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    script = "\n".join(
        ["import importlib", *[f"importlib.import_module({name!r})" for name in TARGET_MODULES]]
    )
    completed = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert completed.returncode == 0, (
        f"fresh import failed ({completed.returncode})\n"
        f"stdout:\n{completed.stdout}\nstderr:\n{completed.stderr}"
    )
