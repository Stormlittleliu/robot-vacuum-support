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

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any, Callable, Protocol, runtime_checkable

#: 可选钩子名（capabilities 与之对应；缺失时平台走默认行为）。
OPTIONAL_HOOKS = (
    "system_prompt",
    "new_state",
    "build_context",
    "reduce",
    "route",
    "health",
    "select_visual_route",
    "guide_visual_turn",
)

#: Typed visual-dialog route kinds.  ``scene_id`` is opaque to the platform.
VISUAL_ROUTE_KINDS = ("generic", "request_image", "guided")

#: Stable, path-free opaque scene ids.  The platform never parses this value;
#: the bound only keeps a misbehaving pack from sending a path, traversal or
#: unbounded string back through the typed contract.
VISUAL_SCENE_ID_PATTERN = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}"
_VISUAL_SCENE_ID_RE = re.compile(VISUAL_SCENE_ID_PATTERN)

#: Hard bounds for pack-declared observation schemas.  They are deliberately
#: generous for a real prompt yet small enough that one pack cannot smuggle a
#: huge/ambiguous schema through the shared vision observer.
MAX_OBSERVATION_FOCUS_LENGTH = 2000
MAX_OBSERVATION_FIELDS = 16
MAX_OBSERVATION_FIELD_NAME_LENGTH = 48
MAX_OBSERVATION_ENUM_VALUES = 16
MAX_OBSERVATION_ENUM_VALUE_LENGTH = 80
MAX_OBSERVATION_SCHEMA_LENGTH = 8192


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


def _freeze_profile_fields(
    fields: Any,
) -> Mapping[str, tuple[str, ...]]:
    if not isinstance(fields, Mapping) or not fields:
        raise ValueError("ObservationProfile.fields 必须是非空映射")
    if len(fields) > MAX_OBSERVATION_FIELDS:
        raise ValueError(
            "ObservationProfile.fields 数量超过上限 "
            f"{MAX_OBSERVATION_FIELDS}"
        )
    frozen: dict[str, tuple[str, ...]] = {}
    for name, values in fields.items():
        if not isinstance(name, str) or not name or name != name.strip():
            raise ValueError("ObservationProfile.fields 键必须是非空字符串")
        if len(name) > MAX_OBSERVATION_FIELD_NAME_LENGTH:
            raise ValueError(
                f"ObservationProfile.fields 键长度超过上限 "
                f"{MAX_OBSERVATION_FIELD_NAME_LENGTH}：{name!r}"
            )
        if isinstance(values, (str, bytes, bytearray)) or not isinstance(
            values, Sequence
        ):
            raise ValueError("ObservationProfile.fields 值必须是字符串序列")
        enum_values = tuple(values)
        if not enum_values:
            raise ValueError(f"ObservationProfile.fields[{name!r}] 不能为空")
        if len(enum_values) > MAX_OBSERVATION_ENUM_VALUES:
            raise ValueError(
                f"ObservationProfile.fields[{name!r}] 枚举值数量超过上限 "
                f"{MAX_OBSERVATION_ENUM_VALUES}"
            )
        seen: set[str] = set()
        for value in enum_values:
            if not isinstance(value, str) or not value or value != value.strip():
                raise ValueError(
                    f"ObservationProfile.fields[{name!r}] 枚举值必须是非空字符串"
                )
            if len(value) > MAX_OBSERVATION_ENUM_VALUE_LENGTH:
                raise ValueError(
                    f"ObservationProfile.fields[{name!r}] 枚举值长度超过上限 "
                    f"{MAX_OBSERVATION_ENUM_VALUE_LENGTH}：{value!r}"
                )
            key = value.lower()
            if key in seen:
                raise ValueError(
                    f"ObservationProfile.fields[{name!r}] 枚举值重复：{value!r}"
                )
            seen.add(key)
        frozen[name] = enum_values
    return MappingProxyType(frozen)


def _compact_profile_length(
    focus: str,
    fields: Mapping[str, tuple[str, ...]],
    fallback: Mapping[str, str],
) -> int:
    """Return the canonical compact-JSON length of one observation schema."""
    payload = {
        "focus": focus,
        "fields": {name: list(values) for name, values in fields.items()},
        "fallback": dict(fallback),
    }
    return len(
        json.dumps(
            payload,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )
    )


def _freeze_profile_fallback(
    fields: Mapping[str, tuple[str, ...]],
    fallback: Any,
) -> Mapping[str, str]:
    if not isinstance(fallback, Mapping):
        raise ValueError("ObservationProfile.fallback 必须是映射")
    if set(fallback.keys()) != set(fields.keys()):
        raise ValueError(
            "ObservationProfile.fallback 必须与 fields 的键完全一致"
        )
    frozen: dict[str, str] = {}
    for name, values in fields.items():
        raw = fallback[name]
        if not isinstance(raw, str):
            raise ValueError(
                f"ObservationProfile.fallback[{name!r}] 必须是字符串"
            )
        lookup = {value.lower(): value for value in values}
        selected = lookup.get(raw.strip().lower())
        if selected is None:
            raise ValueError(
                f"ObservationProfile.fallback[{name!r}] 必须是已声明枚举值"
            )
        frozen[name] = selected
    return MappingProxyType(frozen)


@dataclass(frozen=True)
class ObservationProfile:
    """Pack-declared observation schema.

    The platform only reads ``focus`` / ``fields`` / ``fallback``; field names
    and enum values are pack-owned.  The schema is bounded in focus length,
    field count, field-name length, enum count/value length and total compact
    JSON length.  Both mappings are copied and frozen so a loaded profile
    cannot drift at runtime.
    """

    focus: str
    fields: Mapping[str, tuple[str, ...]]
    fallback: Mapping[str, str]

    def __post_init__(self) -> None:
        if not isinstance(self.focus, str):
            raise ValueError("ObservationProfile.focus 必须是字符串")
        if not self.focus.strip():
            raise ValueError("ObservationProfile.focus 不能为空")
        if len(self.focus) > MAX_OBSERVATION_FOCUS_LENGTH:
            raise ValueError(
                "ObservationProfile.focus 长度超过上限 "
                f"{MAX_OBSERVATION_FOCUS_LENGTH}"
            )
        frozen_fields = _freeze_profile_fields(self.fields)
        frozen_fallback = _freeze_profile_fallback(
            frozen_fields, self.fallback
        )
        schema_length = _compact_profile_length(
            self.focus, frozen_fields, frozen_fallback
        )
        if schema_length > MAX_OBSERVATION_SCHEMA_LENGTH:
            raise ValueError(
                "ObservationProfile 紧凑 schema 长度超过上限 "
                f"{MAX_OBSERVATION_SCHEMA_LENGTH}（实际 {schema_length}）"
            )
        object.__setattr__(self, "fields", frozen_fields)
        object.__setattr__(self, "fallback", frozen_fallback)


@dataclass(frozen=True)
class VisualTurn:
    """One pre-observation turn passed to the optional visual pack hook."""

    prompt: str
    history: Any
    has_image: bool

    def __post_init__(self) -> None:
        if not isinstance(self.prompt, str):
            raise ValueError("VisualTurn.prompt 必须是字符串")
        if not isinstance(self.has_image, bool):
            raise ValueError("VisualTurn.has_image 必须是布尔值")


@dataclass(frozen=True)
class VisualRoute:
    """Typed route selected before any observer/provider call.

    ``scene_id`` is an opaque pack id; the platform must only pass it back to
    the same pack's ``guide_visual_turn``.  It is bounded to a stable ASCII
    identifier (no paths/traversal).  ``observation_profile`` is only valid on
    ``guided`` routes; ``generic`` and ``request_image`` routes must leave both
    fields empty.  A guided scene may optionally declare a typed profile.
    """

    kind: str
    scene_id: str = ""
    observation_profile: ObservationProfile | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.kind, str) or self.kind not in VISUAL_ROUTE_KINDS:
            raise ValueError(
                f"VisualRoute.kind 必须是 {VISUAL_ROUTE_KINDS} 之一"
            )
        if not isinstance(self.scene_id, str):
            raise ValueError("VisualRoute.scene_id 必须是字符串")
        if self.observation_profile is not None and not isinstance(
            self.observation_profile, ObservationProfile
        ):
            raise ValueError(
                "VisualRoute.observation_profile 必须是 ObservationProfile"
            )

        if self.kind == "guided":
            if not self.scene_id:
                raise ValueError("guided VisualRoute 必须提供非空 scene_id")
            if _VISUAL_SCENE_ID_RE.fullmatch(self.scene_id) is None:
                raise ValueError(
                    "guided VisualRoute.scene_id 必须是稳定 ASCII 标识，"
                    f"匹配 {VISUAL_SCENE_ID_PATTERN}"
                )
        else:
            if self.scene_id:
                raise ValueError(
                    f"{self.kind} VisualRoute 不能携带 scene_id"
                )
            if self.observation_profile is not None:
                raise ValueError(
                    f"{self.kind} VisualRoute 不能携带 observation_profile"
                )


@runtime_checkable
class VisualPack(Protocol):
    """Optional typed visual-dialog hooks; ordinary BusinessPack stays valid."""

    pack_id: str

    def select_visual_route(self, turn: VisualTurn) -> VisualRoute:
        ...

    def guide_visual_turn(
        self,
        *,
        scene_id: str,
        turn: VisualTurn,
        observation: Any,
        lookup: Callable[..., Any],
    ) -> dict[str, Any] | None:
        ...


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
    * optional typed visual dialog: ``select_visual_route`` / ``guide_visual_turn``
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
    "MAX_OBSERVATION_ENUM_VALUE_LENGTH",
    "MAX_OBSERVATION_ENUM_VALUES",
    "MAX_OBSERVATION_FIELDS",
    "MAX_OBSERVATION_FIELD_NAME_LENGTH",
    "MAX_OBSERVATION_FOCUS_LENGTH",
    "MAX_OBSERVATION_SCHEMA_LENGTH",
    "OPTIONAL_HOOKS",
    "VISUAL_ROUTE_KINDS",
    "VISUAL_SCENE_ID_PATTERN",
    "BusinessPack",
    "NullPack",
    "ObservationProfile",
    "PackContext",
    "ToolSpec",
    "VisualPack",
    "VisualRoute",
    "VisualTurn",
    "call_hook",
    "get_hook",
]
