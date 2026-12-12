# -*- coding: utf-8 -*-
"""MCP 传输层：只做 JSON 包装，domain 在 resources / workspace / editor。

子模块按需加载。``context_server`` 的可选 ``modules.workspace`` 后端可能不在
发布产物里；包级 import 不能因此阻塞 ``client`` / ``resource_server`` 等其他
独立 MCP。``from modules.mcp import context_server, resource_server`` 仍然可用。
"""
from __future__ import annotations

import importlib

__all__ = ["context_server", "resource_server"]


def __getattr__(name: str):
    """按需导入公开子模块，避免 ``modules.mcp`` 包级 eager dependency。"""
    if name in __all__:
        module = importlib.import_module(f"{__name__}.{name}")
        globals()[name] = module
        return module
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
