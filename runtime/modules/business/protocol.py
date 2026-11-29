# -*- coding: utf-8 -*-
"""平台与业务包之间**唯一**的 Python 接口。

平台只依赖这里的类型，不 import 任何具体业务模块：

* :class:`ToolSpec` —— 业务提供给模型调用的工具（平台负责超时/异常/审计包装）；
* :class:`PackContext` —— 平台交给业务的只读上下文（配置、数据根、读资产）；
* :class:`BusinessPack` —— 业务入口协议：``pack_id`` + ``tools()`` 是必需项，
  其余钩子按 ``pack.json`` 的 ``capabilities`` 可选实现。

契约文档：``docs/design/business-packs.md`` §3。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol, runtime_checkable

#: 可选钩子名（capabilities 与之对应；缺失时平台走默认行为）。
OPTIONAL_HOOKS = (
    "system_prompt",
    "new_state",
    "build_context",
    "reduce",
    "route",
    "health",
)


@dataclass(frozen=True)
class ToolSpec:
    """一个业务工具的声明。

    ``handler`` 由平台包装后才会暴露给模型：参数校验、超时、异常转错误消息、
    审计与指标都在包装层完成，业务实现里不要自己写重试/日志/审计。
    """

    name: str
    description: str
    parameters: dict[str, Any]
    handler: Callable[..., Any]
    dangerous: bool = False

    def __post_init__(self) -> None:
        if not str(self.name or "").strip():
            raise ValueError("ToolSpec.name 不能为空")
        if not callable(self.handler):
            raise ValueError(f"ToolSpec({self.name!r}) 的 handler 必须可调用")
        if not isinstance(self.parameters, dict):
            raise ValueError(f"ToolSpec({self.name!r}) 的 parameters 必须是 JSON Schema 对象")

    def as_openai_tool(self) -> dict[str, Any]:
        """OpenAI/DeepSeek 兼容的 function calling 声明。"""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


@dataclass
class PackContext:
    """平台交给业务包的上下文（只读语义；业务不得绕过它直接读环境变量）。"""

    instance_config: Any = None
    data_root: Path | None = None
    read_asset: Callable[[str], bytes] | None = None
    logger: Any = None
    audit: Any = None
    metrics: Any = None
    extras: dict[str, Any] = field(default_factory=dict)

    def read_asset_text(self, relative: str, encoding: str = "utf-8") -> str:
        """读取包内资产文本；``read_asset`` 未注入时抛错而不是猜路径。"""
        if self.read_asset is None:
            raise RuntimeError("PackContext.read_asset 未注入，无法读取包内资产")
        return self.read_asset(relative).decode(encoding)


@runtime_checkable
class BusinessPack(Protocol):
    """业务包入口协议（必需项）。

    可选钩子（实现即生效，由 ``capabilities`` 声明）：

    * ``system_prompt(ctx) -> str | None``
    * ``new_state(session_id) -> dict | None``
    * ``build_context(state, message) -> str``
    * ``reduce(state, message, result) -> dict``
    * ``route(message) -> str | None``
    * ``health() -> dict``
    """

    pack_id: str

    def tools(self, ctx: PackContext) -> list[ToolSpec]:
        """返回本包提供的工具；平台按名字去重，未知名字只告警不崩溃。"""


class NullPack:
    """generic 模式：没有业务包时的空实现（纯 agent + 场景自带工具）。"""

    pack_id = ""

    def tools(self, ctx: PackContext) -> list[ToolSpec]:  # noqa: D401 - 协议实现
        return []

    def health(self) -> dict[str, Any]:
        return {"pack_id": "", "mode": "generic"}


def get_hook(pack: Any, name: str) -> Callable[..., Any] | None:
    """安全取可选钩子：不存在、或不是可调用对象时返回 ``None``。"""
    if name not in OPTIONAL_HOOKS:
        raise ValueError(f"未知钩子 {name!r}")
    hook = getattr(pack, name, None)
    return hook if callable(hook) else None


def call_hook(pack: Any, name: str, *args: Any, default: Any = None) -> Any:
    """调用可选钩子；缺失或抛错时返回 ``default``（业务故障不得拖垮平台）。"""
    hook = get_hook(pack, name)
    if hook is None:
        return default
    try:
        return hook(*args)
    except Exception:  # noqa: BLE001 - 钩子故障降级为默认行为
        import logging

        logging.getLogger("rvs.business").exception("业务钩子 %s 执行失败", name)
        return default


__all__ = [
    "OPTIONAL_HOOKS",
    "BusinessPack",
    "NullPack",
    "PackContext",
    "ToolSpec",
    "call_hook",
    "get_hook",
]
