"""Shared gate for tests that read fixtures kept only on the developer machine.

The repository does not track the recorded review datasets, historical run
snapshots or raw knowledge documents (they are large and, in the case of the
runs, contain model answers). Locally every one of them exists, so the full
suite is still the release gate. CI has none of them: without this gate those
tests fail on missing files instead of telling the truth, which is that the
fixtures are absent.

Call ``require`` from a fixture/test, or ``skip_module_if_missing`` at import
time for unittest.TestCase modules (usefixtures marks are ignored there).
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
# 平台代码在 runtime/，业务包在仓库根 business/；两者都必须在 import 路径上，
# 这样测试既可以 `import modules...` 也可以 `import business.robot_vacuum`。
for _path in (ROOT, ROOT / "runtime"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

# Frozen review workspaces under outputs/ (generated from recorded sessions).
ACTION_ANSWER = ("outputs/action-state-answer-review-v1/dataset/cases.jsonl",)
DIAGNOSTIC_SCOPE = (
    "outputs/diagnostic-scope-review-v2/dataset/cases.jsonl",
    "outputs/diagnostic-scope-review-v2/freeze.json",
)
FACT_BOUNDARY = (
    "outputs/fact-boundary-closeout-v1/input-freeze.json",
    "outputs/fact-boundary-closeout-v1/residual-trace.json",
)
SELECTION = ("outputs/approved-development-selection.json",)

# Historical runs the review/judge servers expose as read-only fixtures.
RUN_SNAPSHOTS = (
    "eval/results/v1-live-regrade-development-20261113-033753-69b438",
    "eval/results/v1-live-development-20261113-032228-2f644a",
    "eval/results/v1-state-development-20261113-033740-df0c5b",
)

# Raw sources for the RAG and quote-hash tests. Keep the list in sync with
# eval/datasets/v1/evidence_index.json if the corpus grows.
KNOWLEDGE = (
    "assets/knowledge/故障排除.txt",
    "assets/knowledge/维护保养.txt",
    "assets/knowledge/扫地机器人100问2.txt",
    "assets/knowledge/扫地机器人100问.pdf",
    "assets/knowledge/选购指南.txt",
    "assets/knowledge/扫拖一体机器人100问.txt",
)


def missing_assets(*paths: str) -> list[str]:
    """Return the requested paths that are absent from this checkout."""
    return [path for path in paths if not (ROOT / path).exists()]


def require(*paths: str) -> None:
    """Skip the calling test when its local-only fixtures are not present."""
    missing = missing_assets(*paths)
    if missing:
        pytest.skip("local-only fixtures absent: " + ", ".join(missing))


def skip_module_if_missing(*paths: str) -> None:
    """Skip a whole unittest.TestCase module when its fixtures are absent."""
    missing = missing_assets(*paths)
    if missing:
        pytest.skip("local-only fixtures absent: " + ", ".join(missing), allow_module_level=True)


# pytest-style modules use these as ``usefixtures`` marks. Keeping the path
# lists here means one place to update when a frozen workspace is rebuilt.
@pytest.fixture
def requires_action_answer() -> None:
    require(*ACTION_ANSWER)


@pytest.fixture
def requires_diagnostic_scope() -> None:
    require(*DIAGNOSTIC_SCOPE)


@pytest.fixture
def requires_fact_boundary() -> None:
    require(*FACT_BOUNDARY)


@pytest.fixture
def requires_selection() -> None:
    require(*SELECTION)


@pytest.fixture
def requires_run_snapshots() -> None:
    require(*RUN_SNAPSHOTS)


@pytest.fixture
def requires_knowledge() -> None:
    require(*KNOWLEDGE)
