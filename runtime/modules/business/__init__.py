# -*- coding: utf-8 -*-
"""业务包（Business Pack）平台侧契约。

平台只认识这里的 Protocol 与数据类；具体业务（售后客服、FAQ、其它 Agent）
放在仓库根 ``business/<pack_id>/``，由 ``registry`` 发现、校验、按需加载。

契约文档：``docs/design/business-packs.md``。

硬边界（由 ``tests/test_pack_boundary.py`` 强制）：

* ``runtime/`` 下的平台代码不得 import 任何 ``business.<id>`` 模块；
* 一个 pack 不得 import 另一个 pack；
* pack 只能依赖平台公开 API 与这里的契约类型。
"""
from __future__ import annotations

from .errors import (
    PackError,
    PackInvalid,
    PackLoadError,
    PackNotFound,
)
from .manifest import (
    DATA_PROVENANCE_KINDS,
    MANIFEST_SCHEMA_VERSION,
    load_manifest,
    validate_manifest,
)
from .protocol import (
    BusinessPack,
    NullPack,
    PackContext,
    ToolSpec,
)
from .registry import (
    DEFAULT_PACK_ENV,
    PACKS_ROOT,
    available_packs,
    discover_packs,
    load_pack,
    resolve_pack,
)

__all__ = [
    "BusinessPack",
    "DATA_PROVENANCE_KINDS",
    "DEFAULT_PACK_ENV",
    "MANIFEST_SCHEMA_VERSION",
    "NullPack",
    "PACKS_ROOT",
    "PackContext",
    "PackError",
    "PackInvalid",
    "PackLoadError",
    "PackNotFound",
    "ToolSpec",
    "available_packs",
    "discover_packs",
    "load_manifest",
    "load_pack",
    "resolve_pack",
    "validate_manifest",
]
