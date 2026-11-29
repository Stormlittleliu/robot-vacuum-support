# -*- coding: utf-8 -*-
"""``demo_faq`` 最小业务包。

用途：验证"同一平台换一个 pack 就是另一个业务 Agent"。它**不**提供工具、不做
typed 会话状态，只靠场景 spec + 自带知识库回答，因此是接入新业务的最小形状。

真正的业务包请复制 ``business/_template``。
"""
from __future__ import annotations

from modules.business.protocol import PackContext, ToolSpec


class DemoFaqPack:
    pack_id = "demo_faq"

    def tools(self, ctx: PackContext) -> list[ToolSpec]:
        # 最小包不提供业务工具；RAG 工具由场景 spec 的 tools 声明，平台提供。
        return []

    def system_prompt(self, ctx: PackContext) -> str | None:
        # 演示：系统提示词也可以由 pack 提供，而不是写死在 spec 里。
        return (
            "你是「示例 FAQ 助手」。只根据知识库回答演示问题；"
            "知识库没有依据时直接说明资料不足，不要编造。"
        )

    def health(self) -> dict:
        return {"mode": "minimal", "tools": 0}
