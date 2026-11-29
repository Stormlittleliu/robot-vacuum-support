# -*- coding: utf-8 -*-
"""``robot_vacuum`` 业务包入口：把原 ``robot_vacuum_support`` 业务整体作为包暴露。

平台只通过 :class:`modules.business.protocol.BusinessPack` 认识这个对象：

* ``tools()`` —— 本包没有额外业务工具；RAG 工具由场景 spec 的 ``tools`` 声明；
* ``execution`` / ``load_state`` / ``public_view`` / ``handoff_summary`` 是
  **typed support 会话状态**的可选钩子，平台在 ``capabilities.typed_support_state``
  为真时才使用；generic 包不提供它们，平台走纯 agent 路径。

数据来源见 ``pack.json`` 的 ``data_provenance``：本包是 ``synthetic``（演示数据），
不声称代表真实厂商政策。
"""
from __future__ import annotations

from modules.business.protocol import PackContext, ToolSpec

from . import execution as execution_module
from .state import handoff_summary, load_state, public_view


class RobotVacuumPack:
    """扫地机器人售后客服业务包（回充失败 typed 流程 + 检索证据）。"""

    pack_id = "robot_vacuum"

    def __init__(self) -> None:
        #: 业务执行入口（平台在 typed_support_state 能力为真时调用）。
        self.execution = execution_module
        self.load_state = load_state
        self.public_view = public_view
        self.handoff_summary = handoff_summary

    def tools(self, ctx: PackContext) -> list[ToolSpec]:
        # 本轮不新增业务工具：检索工具由 spec 声明，平台提供实现。
        return []

    def system_prompt(self, ctx: PackContext) -> str | None:
        # 提示词目前由场景 spec 的 system_prompt 提供；这里返回 None 表示
        # "沿用 spec"，接入方可以改成从包内 assets 读取。
        return None

    def health(self) -> dict:
        return {"mode": "typed_support", "flow": "recharge"}
