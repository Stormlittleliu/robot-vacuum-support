# -*- coding: utf-8 -*-
"""兼容 shim：业务实现已迁移到 ``business/robot_vacuum/``。

这个包只做转发，保证迁移期旧 import 路径（``robot_vacuum_support.state`` 等）
继续可用；新代码应依赖业务包契约（``modules.business``）或直接引用
``business.robot_vacuum``，而不是这个目录。

删除条件：仓库内不再有 ``from robot_vacuum_support ...`` 的引用（见
``tests/test_pack_boundary.py`` 的 ``LEGACY_SEAMS`` 为空且无测试引用）。
"""
from __future__ import annotations

import sys as _sys

try:  # 仓库根在 sys.path 上（开发/测试）；artifact 里由 entrypoint 保证
    from business import robot_vacuum as _pkg
    from business.robot_vacuum import (  # noqa: F401
        actions,
        diagnostic_scope,
        evidence,
        execution,
        interpretation,
        questions,
        routing,
        state,
    )
    from business.robot_vacuum import *  # noqa: F401,F403
except ImportError as exc:  # pragma: no cover - 部署配置错误
    raise ImportError(
        "业务实现已迁移到 business/robot_vacuum；请把仓库根加入 sys.path，"
        "或设置 RVS_BUSINESS_PACK=<pack_id> 由平台按业务包加载"
    ) from exc

# 把子模块注册成 ``robot_vacuum_support.<name>``，旧路径
# ``from robot_vacuum_support.state import ...`` 因此继续可用。
_SUBMODULES = {
    "actions": actions,
    "diagnostic_scope": diagnostic_scope,
    "evidence": evidence,
    "execution": execution,
    "interpretation": interpretation,
    "questions": questions,
    "routing": routing,
    "state": state,
}
for _name, _module in _SUBMODULES.items():
    _sys.modules[f"{__name__}.{_name}"] = _module

__all__ = list(getattr(_pkg, "__all__", ())) or [
    name for name in dir(actions) if not name.startswith("_")
]
