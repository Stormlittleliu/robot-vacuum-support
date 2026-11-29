# -*- coding: utf-8 -*-
"""新业务包脚手架。

复制整个 ``business/_template`` 为 ``business/<pack_id>``，然后：

1. 改 ``pack.json``：``pack_id``（必须等于目录名）、``display_name``、
   ``scenario``、``tools``、``ui``、``data_provenance``；
2. 改本文件里的 ``pack_id`` 与 ``tools()``（以及需要的可选钩子）；
3. 把语料放进 ``knowledge/``，评测数据放进 ``eval/``；
4. 用 ``python -m modules.artifacts.builder --pack business/<pack_id>`` 构建。

可选钩子（实现即生效，``capabilities`` 里声明）：
``system_prompt(ctx)`` / ``new_state(session_id)`` / ``build_context(state, message)`` /
``reduce(state, message, result)`` / ``route(message)`` / ``health()``。
"""
from __future__ import annotations

from modules.business.protocol import PackContext, ToolSpec


class MyAgentPack:
    pack_id = "my_agent"

    def tools(self, ctx: PackContext) -> list[ToolSpec]:
        return []

    def system_prompt(self, ctx: PackContext) -> str | None:
        return None

    def health(self) -> dict:
        return {"mode": "template"}
