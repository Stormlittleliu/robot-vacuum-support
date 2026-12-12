# -*- coding: utf-8 -*-
"""兼容 shim：实现见 :mod:`modules.tools.office`。"""
import sys

from modules.tools import office as _impl

sys.modules[__name__] = _impl
