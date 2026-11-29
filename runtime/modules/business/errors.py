# -*- coding: utf-8 -*-
"""业务包错误类型：manifest 不合法 / 找不到 / 加载失败。

三者分开，是为了让调用方能区分"用户配错了 pack id"（可提示、回退到 generic）
和"包本身坏了"（部署问题，应告警而不是静默降级）。
"""
from __future__ import annotations


class PackError(RuntimeError):
    """业务包相关错误的基类。"""


class PackNotFound(PackError):
    """请求的 pack_id 在 business 目录下不存在。"""


class PackInvalid(PackError):
    """pack.json 不满足 manifest v1 契约（字段缺失、路径逃逸、取值非法）。"""


class PackLoadError(PackError):
    """manifest 合法但入口模块/协议实现加载失败（导入错误、类型不符）。"""
