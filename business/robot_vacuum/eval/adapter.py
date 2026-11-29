# -*- coding: utf-8 -*-
"""``robot_vacuum`` 业务包的评测适配层。

平台评测器（``eval/runner.py``）只应该知道通用流程：读数据集、跑 case、打分、
写报告。凡是"只有这个业务才成立"的东西——P1 状态源码在哪、状态模块叫什么、
哪些 topic 算本业务的诊断范围——都放在这个文件里，由 ``pack.json`` 的
``eval.adapter`` 声明。换业务包时平台代码零改动。

平台按需加载本模块，因此这里**不要**在 import 时执行副作用或读模型。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

#: 相对仓库根的 P1 状态实现路径（source_snapshot 的 hash 校验对象）。
STATE_SOURCE_RELATIVE = ("business", "robot_vacuum", "state.py")
#: 状态模块的 import 名（评测状态模式直接调用纯函数）。
STATE_MODULE_NAME = "business.robot_vacuum.state"
#: 本业务唯一的 typed 主流程 topic；其它 topic 视为"非本流程"。
PRIMARY_TOPIC = "recharge_failure"
PRIMARY_SCOPE = "recharge"


def state_source_path(repo_root: Path | str) -> Path:
    """P1 状态源码路径（用于 source_snapshot 哈希比对）。"""
    return Path(repo_root).joinpath(*STATE_SOURCE_RELATIVE)


def load_state_module() -> Any:
    """加载状态模块（纯函数：apply_user_turn/public_view/empty_state...）。"""
    import importlib

    return importlib.import_module(STATE_MODULE_NAME)


def classify_scope(support: dict[str, Any] | None) -> str | None:
    """把一次问答的售后状态归到本业务的诊断范围。

    返回 ``"recharge"``（主流程）、``"other"``（有 typed case 但不是主流程）
    或 ``None``（没有 typed case）。平台只记录这个字符串，不解释业务含义。
    """
    case = (support or {}).get("active_case") or {}
    topic = case.get("topic")
    if topic == PRIMARY_TOPIC:
        return PRIMARY_SCOPE
    return "other" if (support or {}).get("active_case") is not None else None
