# -*- coding: utf-8 -*-
"""工具实现包：按能力分文件，不依赖 agent engine。

包本身不登记工具、不构建场景；场景仍通过 ``core.scenarios.pools`` 的白名单
选择工具，实现模块只提供 handler / store / builder。
"""
