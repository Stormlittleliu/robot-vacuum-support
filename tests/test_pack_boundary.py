# -*- coding: utf-8 -*-
"""分层边界测试：平台不得 import 业务包，业务包之间不得互相依赖。

这是 ``docs/design/business-packs.md`` §0 的强制项。用 AST 静态扫描 import 语句
（不是 grep），因此注释/字符串里的提及不会误报。

迁移期例外：``legacy_seams`` 记录平台里仍直接 import 老业务模块
（``robot_vacuum_support``）的文件。它必须**只减不增**；P3 迁移完成后这里应为空。
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "runtime") not in sys.path:
    sys.path.insert(0, str(ROOT / "runtime"))

RUNTIME = ROOT / "runtime"
BUSINESS = ROOT / "business"
LEGACY_MODULE = "robot_vacuum_support"

#: 迁移期唯一允许直接 import 老业务模块的平台文件。
#: P3 完成后 server.py 已改为按业务包加载，因此这里必须为空；任何新增的
#: 直接 import 都会被下面用例拒绝。
LEGACY_SEAMS: set[str] = set()


def _imports(path: Path):
    """产出 ``(模块名, 行号)``；相对 import 跳过（不在本测试范围）。"""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except SyntaxError:  # pragma: no cover - 不合法文件由其它测试负责
        return
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name, node.lineno
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                continue
            yield (node.module or ""), node.lineno


def _platform_files():
    for path in sorted(RUNTIME.rglob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        if rel.startswith("runtime/modules/business/"):
            continue  # 契约本身
        if rel.startswith(f"runtime/{LEGACY_MODULE}/"):
            continue  # 被迁移的业务实现
        yield path, rel


def _pack_dirs() -> list[Path]:
    if not BUSINESS.is_dir():
        return []
    return [
        item
        for item in sorted(BUSINESS.iterdir())
        if item.is_dir() and not item.name.startswith(("_", "."))
    ]


def test_platform_does_not_import_business_packs():
    violations = []
    for path, rel in _platform_files():
        for module, line in _imports(path):
            if module == "business" or module.startswith("business."):
                violations.append(f"{rel}:{line} imports {module}")
    assert not violations, (
        "平台代码不得 import business 包（应通过 modules.business 契约）：\n"
        + "\n".join(violations)
    )


def test_platform_does_not_import_pack_entrypoints():
    pack_ids = {pack.name for pack in _pack_dirs()}
    violations = []
    for path, rel in _platform_files():
        for module, line in _imports(path):
            head = module.split(".", 1)[0]
            if head in pack_ids or head.startswith("rvs_pack_"):
                violations.append(f"{rel}:{line} imports {module}")
    assert not violations, "平台代码不得 import 具体业务包模块：\n" + "\n".join(violations)


def test_legacy_business_imports_are_contained_and_shrink_only():
    found: dict[str, list[str]] = {}
    for path, rel in _platform_files():
        for module, line in _imports(path):
            if module == LEGACY_MODULE or module.startswith(LEGACY_MODULE + "."):
                found.setdefault(rel, []).append(f"line {line}: {module}")
    unexpected = set(found) - LEGACY_SEAMS
    assert not unexpected, (
        "平台代码出现了直接 import 老业务模块的文件（应先迁移到 business 包）：\n"
        + "\n".join(f"{rel}: {', '.join(found[rel])}" for rel in sorted(unexpected))
    )
    stale = {rel for rel in LEGACY_SEAMS if rel not in found}
    assert not stale, f"LEGACY_SEAMS 中的文件已不再 import {LEGACY_MODULE}，请清空该条目：{sorted(stale)}"


def test_packs_do_not_import_other_packs_or_legacy_module():
    pack_ids = {pack.name for pack in _pack_dirs()}
    violations = []
    for pack in _pack_dirs():
        for path in sorted(pack.rglob("*.py")):
            rel = path.relative_to(ROOT).as_posix()
            for module, line in _imports(path):
                head = module.split(".", 1)[0]
                if module == "business" or module.startswith("business."):
                    violations.append(f"{rel}:{line} imports {module}")
                elif module == LEGACY_MODULE or module.startswith(LEGACY_MODULE + "."):
                    violations.append(f"{rel}:{line} imports {module}")
                elif head in pack_ids and head != pack.name:
                    violations.append(f"{rel}:{line} imports 另一个业务包 {module}")
    assert not violations, "业务包之间必须零耦合：\n" + "\n".join(violations)
