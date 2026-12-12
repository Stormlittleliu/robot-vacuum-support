# -*- coding: utf-8 -*-
"""Visual side-brush guidance for the Roborock T4.

This pack is intentionally small and self-contained:

* no retrieval tools (the fallback ``agent`` workflow is a plain LLM answer);
* no legacy typed support state (no ``new_state`` / ``build_context`` /
  ``reduce``);
* :meth:`RobotVacuumVisualPack.guide_image_turn` is the only business method.
  The caller passes the already-normalised observation from the vision layer
  plus a ``lookup`` callable, so this module never talks to the network.

The single stored procedure is ``roborock-t4`` / ``side-brush-replacement``.
The official source is the Roborock T4 manual, PDF page 16 (printed page 14).
The observations used by the unit tests are synthetic, independent test data;
they are not customer photos and do not claim that a repair succeeded.
"""
from __future__ import annotations

import logging
import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from modules.business.protocol import PackContext, ToolSpec

from . import docatlas
from .observation import (
    CONDITION_VALUES,
    PART_VALUES,
    SIDE_BRUSH_SCENE_ID,
    VISIBILITY_VALUES,
    ObservationSkillError,
    VisualRoute,
    VisualTurn,
    load_side_brush_observation_profile,
    normalise_observation,
)

_LOGGER = logging.getLogger(__name__)
DOCATLAS_FAILURE_LOG_PREFIX = "docatlas_bridge_failure"

# ---------------------------------------------------------------------------
# Vocabulary / contract constants
# ---------------------------------------------------------------------------

MODEL_T4 = "roborock-t4"
MODEL_MIJIA_1C = "mijia-1c"
PROCEDURE_SIDE_BRUSH = "side-brush-replacement"

ACTION_SHOW_PROCEDURE = "show_procedure"
ACTION_CLEAN_SIDE_BRUSH = "clean_side_brush"
ACTION_ASK_OBSERVED_SYMPTOMS = "ask_observed_symptoms"
ACTION_REQUEST_CLOSER_PHOTO = "request_closer_photo"
ACTION_IDENTIFY_CORRECT_PART = "identify_correct_part"
ACTION_CONFIRM_MODEL = "confirm_model"
ACTION_NO_PROCEDURE = "no_procedure"

SCENE_SIDE_BRUSH = SIDE_BRUSH_SCENE_ID
SCENE_GENERIC = "generic"

# Opaque route kinds returned by the typed visual contract.  ``guided`` is the
# only kind this pack handles; generic/request-image turns stay with the
# platform's ordinary image dialog.
ROUTE_GENERIC = "generic"
ROUTE_REQUEST_IMAGE = "request_image"
ROUTE_GUIDED = "guided"

# ---------------------------------------------------------------------------
# Text detection
# ---------------------------------------------------------------------------

_T4_RE = re.compile(
    r"(?:roborock[\s_-]*t\s*4"
    r"|石头(?:扫地机器人|扫拖机器人)?[\s_-]*t\s*4"
    r"|(?<![a-z0-9])t\s*4(?![a-z0-9]))",
    re.IGNORECASE,
)
_MIJIA_1C_RE = re.compile(
    r"(?:(?:米家|小米)(?:扫地机器人|扫拖机器人)?[\s_-]*1\s*c"
    r"|mijia[\s_-]*1\s*c"
    r"|(?<![a-z0-9])1\s*c(?![a-z0-9]))",
    re.IGNORECASE,
)
_OTHER_MODEL_RE = re.compile(
    r"(?:型号|model)\s*(?:是|为|:|：|is)?\s*([A-Za-z][A-Za-z0-9_-]{0,24})",
    re.IGNORECASE,
)
_OTHER_DEVICE_MODEL_RE = re.compile(
    r"(?:我的(?:(?:扫地|扫拖)机器人|机器)?|我这台|本机|机器|设备|扫地机器人|扫地机|"
    r"robot|vacuum|device)"
    r"[^。！？!?；;\n，,]{0,12}?(?:是|为|:|：|is)\s*"
    r"([A-Za-z][A-Za-z0-9_-]{0,24})",
    re.IGNORECASE,
)
_UNSUPPORTED_BRAND_MODEL_RE = re.compile(
    r"(科沃斯|ecovacs|追觅|dreame|云鲸|narwal|小米|xiaomi|米家|mijia|美的|midea|"
    r"海尔|haier|irobot|roomba)"
    r"(?:扫地机器人|扫拖机器人|robot)?[\s_-]*([A-Za-z0-9][A-Za-z0-9_-]{0,24})",
    re.IGNORECASE,
)
_BARE_OTHER_MODEL_RE = re.compile(
    r"(?<![A-Za-z0-9])(S(?:10|[5-9])|Q[5-8]|P[5-9]|X[1-9]|T(?:10|[5-9]))"
    r"(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_SUPPORTED_T4_BRAND_RE = re.compile(
    r"(?:石头|roborock)(?:扫地机器人|扫拖机器人)?[\s_-]*$",
    re.IGNORECASE,
)
_UNSUPPORTED_T4_BRAND_RE = re.compile(
    r"(科沃斯|ecovacs|追觅|dreame|云鲸|narwal|小米|xiaomi|米家|mijia|美的|midea|"
    r"海尔|haier|irobot|roomba)"
    r"(?:扫地机器人|扫拖机器人|robot)?[\s_-]*$",
    re.IGNORECASE,
)
_DEVICE_CONTEXT_PREFIX_RE = re.compile(
    r"(?:我的(?:(?:扫地|扫拖)机器人|机器人|机器)?|我这台|本机|机器|设备|扫地机器人|"
    r"扫地机|型号|model)"
    r"[^。！？!?；;\n，,]{0,16}$",
    re.IGNORECASE,
)
_OWNER_DECLARATION_RE = re.compile(
    r"(?:我的(?:(?:扫地|扫拖)机器人|机器人|机器)?|我这台|本机|机器|设备|扫地机器人|"
    r"扫地机|robot|vacuum|device)"
    r"[^。！？!?；;\n，,]{0,16}?(?:是|为|:|：|is)\s*"
    r"([^。！？!?；;\n，,]{1,40}?)"
    r"(?=[。！？!?；;\n，,]|的|边刷|侧刷|刷|怎么|如何|更换|清理|清洁|步骤|教程|"
    r"流程|请问|顺便|想|能|可以|吗|$)",
    re.IGNORECASE,
)
_T4_EXPLICIT_NEGATION_RE = re.compile(
    r"(?:这台|我的(?:机器|机器人)?|本机|机器|设备|型号|model)?\s*"
    r"(?:不是|并非|非)\s*(?:石头|roborock)?\s*t\s*4",
    re.IGNORECASE,
)
_SUPPORTED_BRAND_TOKEN_RE = re.compile(
    r"(?:石头|roborock)(?:扫地机器人|扫拖机器人)?",
    re.IGNORECASE,
)
_MIJIA_BRAND_TOKEN_RE = re.compile(r"(?:米家|小米|mijia)", re.IGNORECASE)
_DECLARED_CONNECTOR_RE = re.compile(
    r"(?:扫地机器人|扫拖机器人|机器人|机器|型号|model|robot|vacuum|device|是|为|is)",
    re.IGNORECASE,
)
_T4_REFERENCE_RE = re.compile(
    r"(?:t\s*4[^。！？!?；;\n]{0,16}(?:能|可以|能否|是否|适用|通用|用于|用在|直接用于)"
    r"[^。！？!?；;\n]{0,16}(?:我的|机器|设备|型号|其他|别的|s\s*[5-9]|q\s*[5-8]|"
    r"p\s*[5-9]|x\s*[1-9])"
    r"|(?:想知道|请问|问一下|顺便问)[^。！？!?；;\n]{0,16}t\s*4[^。！？!?；;\n]{0,16}"
    r"(?:能|可以|能否|是否|适用|通用|用于|用在|直接用于)"
    r"|t\s*4[^。！？!?；;\n]{0,8}(?:和|与|跟|相比|对比|比较)[^。！？!?；;\n]{0,8}"
    r"(?:s\s*[5-9]|q\s*[5-8]|p\s*[5-9]|x\s*[1-9]|其他|别的|型号)"
    r"|(?:s\s*[5-9]|q\s*[5-8]|p\s*[5-9]|x\s*[1-9])[^。！？!?；;\n]{0,8}"
    r"(?:和|与|跟|相比|对比|比较)[^。！？!?；;\n]{0,8}t\s*4"
    r"|t\s*4[^。！？!?；;\n]{0,24}(?:对照|参照|参考|以便))",
    re.IGNORECASE,
)
_EXPLICIT_SIDE_BRUSH_RE = re.compile(
    r"(?:边刷|侧刷|side[\s_-]*brush|sidebrush)",
    re.IGNORECASE,
)
_MAIN_BRUSH_RE = re.compile(
    r"(?:主刷|滚刷|main[\s_-]*brush|roller[\s_-]*brush|"
    r"central[\s_-]*brush|centre?r[\s_-]*brush)",
    re.IGNORECASE,
)
_SIDE_BRUSH_NEGATION_RE = re.compile(
    r"(?:(?:不是|并非|非)\s*(?:是\s*)?(?:边刷|侧刷|side[\s_-]*brush|sidebrush)"
    r"|(?:not|no)\s+(?:a\s+)?side[\s_-]*brush)",
    re.IGNORECASE,
)
# Chinese side-brush words are already specific.  English keeps the explicit
# side-brush forms and only a *narrow* bare brush/hair alias (a brush/hair pair
# within one clause); a bare "brush" or "hair" alone would also match the main
# brush and hijack an unrelated question.
_SIDE_BRUSH_RE = re.compile(
    r"(?:边刷|侧刷|刷毛|刷盘|缠毛|缠绕|绕毛|毛发|"
    r"side[\s_-]*brush|sidebrush|"
    r"(?:small|little|three[\s-]*arm|rotating|spinning)\s+brush"
    r"|\bbrush\b[^.!?;\n]{0,24}\b(?:hair|thread|fib(?:er|re)|tangle[ds]?|"
    r"wrap(?:ped)?|wound)\b"
    r"|\b(?:hair|thread|fib(?:er|re))\b[^.!?;\n]{0,24}\bbrush\b)",
    re.IGNORECASE,
)
_IMAGE_RE = re.compile(
    r"(?:图片|照片|拍照|看图|这张|这图|图里|视频|"
    r"image|photo|picture|video|camera)",
    re.IGNORECASE,
)
_PROCEDURE_RE = re.compile(
    r"(?:怎么|如何|办法|方法|步骤|教程|流程|更换|换新|拆下|拆开|拆|"
    r"安装|装回|装上|清理|清洁|维护|"
    r"how\s+to|steps?|replace|remove|clean|install|procedure)",
    re.IGNORECASE,
)
_GENERIC_TOPIC_RE = re.compile(
    r"(?:wifi|wi-fi|无线|联网|配网|网络|连接|密码|app|固件|升级|"
    r"充电|电池|续航|地图|建图|定位|噪音|声音|价格|购买|售后|保修|"
    r"维修点|滤网|尘盒|水箱|拖布|主刷|滚刷|"
    r"main[\s_-]*brush|roller[\s_-]*brush|central[\s_-]*brush|"
    r"基站|耗材|清洗座|集尘|烘干|设置|定时|禁区|虚拟墙)",
    re.IGNORECASE,
)
_ELLIPTICAL_START_RE = re.compile(
    r"^(?:那|这|它|这个|那个|这些|那些|还|再|然后|另外|顺便|"
    r"看看|看一下|能不能|可不可以|要不要|是不是|什么|怎么办|咋)",
    re.IGNORECASE,
)
_SHORT_CONFIRMATION_RE = re.compile(
    r"^(?:(?:对|对的|是的|没错)(?:[，,]\s*(?:就是它|就是这样|继续|请继续))?"
    r"|(?:好|好的|好呀|可以|行|嗯|哦)"
    r"(?:[，,]\s*(?:继续|那继续|接着说|请继续|然后呢))?"
    r"|(?:继续|请继续|请说|请讲|接着说|然后呢|后来呢))"
    r"[。.!！?？\s]*$",
    re.IGNORECASE,
)
_TASK_REQUEST_RE = re.compile(
    r"(?:写|翻译|润色|总结|计算|推荐|介绍|搜索|查询|规划|生成|"
    r"做一份|写一份|求职信|邮件|作文|代码|方案)",
    re.IGNORECASE,
)
_BARE_OPERATION_RE = re.compile(
    r"^(?:怎么|如何|怎样)\s*(?:更换|清理|拆卸|安装|处理)(?:一下|呢)?"
    r"[？?。.!！\s]*$",
    re.IGNORECASE,
)
_DESCRIPTIVE_IMAGE_RE = re.compile(
    r"(?:描述|说明|介绍|看看|看一下|识别|判断|告诉我).{0,20}"
    r"(?:图片|照片|图像|这张|图中|里面|内容)"
    r"|(?:图片|照片|图像).{0,20}(?:描述|内容|是什么|有什么|主要)",
    re.IGNORECASE,
)
_OBSERVATION_NEGATION_RE = re.compile(
    r"(?:不需要|不用|不要|无需|不必|别).{0,16}"
    r"(?:故障|诊断|判断|维修|检修|处理|清理|更换|拆|安装|步骤|指导|建议)"
    r"|(?:只|仅).{0,8}(?:描述|看|识别|判断|观察)"
    r"|(?:不做|不进行|无需做).{0,8}(?:故障|诊断|判断|维修)",
    re.IGNORECASE,
)
_ACTIVE_GUIDANCE_RE = re.compile(
    r"(?:怎么|如何|怎样)\s*(?:更换|清理|拆卸|拆下|安装|处理|维修)"
    r"|(?:请|帮我|帮忙|给我|需要|想要|要)\s*"
    r"(?:更换|清理|拆卸|拆下|安装|处理|维修)"
    r"|(?:更换|清理|拆卸|安装|处理|维修)\s*(?:步骤|方法|教程|流程)",
    re.IGNORECASE,
)
_CORRECTION_RE = re.compile(
    r"(?:不对|不是这个|说错|记错|更正|型号.{0,12}(?:错|不对|不知道|不确定))",
    re.IGNORECASE,
)
_UPLOAD_ACK_RE = re.compile(
    r"^(?:(?:已经)?(?:重拍|重新拍|拍|照)(?:好|完)了"
    r"(?:[，,]\s*(?:给你|请你|帮我|帮忙)?(?:看看|看一下|看下))?"
    r"|(?:这张|这样|现在|这张照片|这个)(?:呢|可以吗|行吗|怎么样)"
    r"|(?:好|可以|行了)(?:了)?[，,]?\s*(?:给你|请你|帮我|帮忙)?"
    r"(?:看看|看一下|看下))[。.!！?？\s]*$",
    re.IGNORECASE,
)
_PENDING_RETAKE_RE = re.compile(
    r"(?:重拍|重新拍|再拍|上传|拍清|靠近|照片不够清晰|看不清|无法确认)",
    re.IGNORECASE,
)
_UNCERTAIN_RE = re.compile(
    r"(?:可能|好像|似乎|不确定|不清楚|不记得|忘了|也许|大概|"
    r"maybe|might|not\s+sure|unsure|probably|perhaps)",
    re.IGNORECASE,
)
_HISTORY_INVALIDATION_RE = re.compile(
    r"(?:型号.{0,12}(?:不对|错了|忘了|不记得|不知道|不确定)"
    r"|(?:不对|错了|说错|记错|更正|其实).{0,8}(?:型号|不是这个)"
    r"|(?:忘了|不知道|不记得).{0,6}型号"
    r"|forgot.{0,12}model|not\s+sure.{0,12}model)",
    re.IGNORECASE,
)
_NEGATION_BEFORE_RE = re.compile(
    r"(?:不是|并不是|并非|而非|no|not)\s*(?:a\s+)?"
    r"(?:石头|roborock|米家|mijia)?\s*$",
    re.IGNORECASE,
)
_CONFIRMATION_RE = re.compile(
    r"(?:对|是的|没错|就是|正是|确认|好|可以|请|麻烦|"
    r"yes|correct|right|that's\s+it|go\s+ahead)",
    re.IGNORECASE,
)

# A photo-dependent turn points at a specific image (deictic) or asks to
# inspect an image.  A request for a procedure *illustration* ("有图解吗")
# intentionally does not match the deictic form.
_IMAGE_NOUN_RE = re.compile(
    r"(?:图片|照片|图像|截图|画面|视频|图|"
    r"image|photo|picture|screenshot|video)",
    re.IGNORECASE,
)
_IMAGE_DEICTIC_RE = re.compile(
    r"(?:这张|这一张|这幅|这个图|那张|那幅|刚才(?:那张|的图|的照片)|"
    r"我(?:发|上传|拍|附)的|上传的|附上的|附图|附件|"
    r"(?:图片|照片|图像|截图|画面|图)(?:里|中|上)|"
    r"this\s+(?:image|photo|picture)|"
    r"the\s+(?:image|photo|picture)|"
    r"attached\s+(?:image|photo|picture)|"
    r"(?:image|photo|picture)\s+(?:above|below))",
    re.IGNORECASE,
)
_IMAGE_ANALYSIS_RE = re.compile(
    r"(?:看看|看下|看一下|看一看|帮我看看|帮忙看看|查看|观察|辨认|识别|"
    r"分析|判断|确认|检查|能看到|看得出|看出来|怎么了|哪(?:里|儿)|"
    r"有没有|是不是|是否|什么情况|"
    r"look\s+(?:at|closely)|check|analy[sz]e|inspect|identify|confirm|"
    r"tell\s+me|is\s+(?:there|this|it)|are\s+there|what(?:'s|\s+is)\s+wrong)",
    re.IGNORECASE,
)

_SENTENCE_BREAKS = "。！？!?；;\n"


def _text(value: Any) -> str:
    """Return a compact string; never let ``None`` become the literal 'None'."""
    if value is None:
        return ""
    if isinstance(value, str):
        return re.sub(r"\s+", " ", value).strip()
    return re.sub(r"\s+", " ", str(value)).strip()


def _content_text(value: Any) -> str:
    """Flatten the common text shapes used by chat histories."""
    if isinstance(value, str):
        return _text(value)
    if isinstance(value, Mapping):
        for key in ("text", "content", "message"):
            if key in value:
                nested = _content_text(value[key])
                if nested:
                    return nested
        return ""
    if isinstance(value, (list, tuple)):
        parts = [_content_text(item) for item in value]
        return _text(" ".join(part for part in parts if part))
    return ""


def _history_messages(history: Any) -> list[tuple[str, str]]:
    """Normalise ``history`` to ``[(role, text)]`` without assuming one schema."""
    if history is None:
        return []
    if isinstance(history, str):
        return [("user", _text(history))]
    if isinstance(history, Mapping):
        nested = history.get("messages") or history.get("history")
        if nested is not None and nested is not history:
            return _history_messages(nested)
        history = [history]
    if not isinstance(history, (list, tuple)):
        return []

    messages: list[tuple[str, str]] = []
    for item in history:
        if isinstance(item, str):
            messages.append(("user", _text(item)))
            continue
        if not isinstance(item, Mapping):
            continue
        role = _text(
            item.get("role") or item.get("from") or item.get("author") or ""
        ).lower()
        content = _content_text(
            item.get("content")
            if "content" in item
            else item.get("text", item.get("message"))
        )
        if not content:
            continue
        if not role:
            role = "user"
        messages.append((role, content))
    return messages


def _user_texts(history: Any) -> list[str]:
    return [
        text
        for role, text in _history_messages(history)
        if role in {"user", "human", "customer", "client"}
    ]


def _all_history_texts(history: Any) -> list[str]:
    return [text for _role, text in _history_messages(history)]


def _history_records(history: Any) -> list[Mapping[str, Any]]:
    """Keep raw history mappings so routing can read structured assistant actions."""
    if history is None:
        return []
    if isinstance(history, str):
        return [{"role": "user", "content": _text(history)}]
    if isinstance(history, Mapping):
        nested = history.get("messages") or history.get("history")
        if nested is not None and nested is not history:
            return _history_records(nested)
        return [history]
    if not isinstance(history, (list, tuple)):
        return []
    records: list[Mapping[str, Any]] = []
    for item in history:
        if isinstance(item, str):
            records.append({"role": "user", "content": _text(item)})
        elif isinstance(item, Mapping):
            records.append(item)
    return records


def _record_role(item: Mapping[str, Any]) -> str:
    return _text(
        item.get("role") or item.get("from") or item.get("author") or ""
    ).lower()


def _structured_action(item: Mapping[str, Any]) -> str:
    """Read an assistant action from a routing projection row."""
    for key in ("action", "structured_action", "last_action"):
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    metadata = item.get("metadata")
    if isinstance(metadata, Mapping):
        for key in ("action", "structured_action", "last_action"):
            value = metadata.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return ""


def _has_side_brush_signal(text: str) -> bool:
    """Whether one text is about the side brush rather than the main brush."""
    value = _text(text)
    if not value or _SIDE_BRUSH_NEGATION_RE.search(value):
        return False
    if _MAIN_BRUSH_RE.search(value) and not _EXPLICIT_SIDE_BRUSH_RE.search(value):
        return False
    return bool(_SIDE_BRUSH_RE.search(value))


def _pending_side_brush_retake(history: Any) -> bool:
    """Whether the latest assistant turn asked for a side-brush retake.

    Only an explicit structured ``request_closer_photo`` action counts.  T4 or
    an earlier side-brush incident in plain text is not enough to capture an
    unrelated later photo.
    """
    records = _history_records(history)
    for index in range(len(records) - 1, -1, -1):
        item = records[index]
        if _record_role(item) not in {"assistant", "bot", "ai"}:
            continue
        if _structured_action(item) != ACTION_REQUEST_CLOSER_PHOTO:
            return False
        return _latest_segment_scene(records[:index]) == SCENE_SIDE_BRUSH
    return False


def _history_has_side_brush(history: Any) -> bool:
    return any(
        _has_side_brush_signal(text) for text in _all_history_texts(history)
    )


def _clause_around(text: str, start: int, end: int) -> tuple[str, int]:
    """Return the sentence/clause containing ``[start, end)`` and its offset."""
    left = 0
    for marker in _SENTENCE_BREAKS:
        position = text.rfind(marker, 0, start)
        if position >= 0:
            left = max(left, position + 1)
    right = len(text)
    for marker in _SENTENCE_BREAKS:
        position = text.find(marker, end)
        if position >= 0:
            right = min(right, position)
    return text[left:right], left


def _is_model_question(text: str, start: int, end: int) -> bool:
    """Whether a model mention asks "is it a T4?" rather than confirms one."""
    prefix = text[max(0, start - 20) : start]
    suffix = text[end : end + 8]
    if re.search(
        r"(?:是不是|是否(?:为|是)?|是\s*叫)\s*"
        r"(?:(?:石头|roborock|米家|mijia)\s*)?$",
        prefix,
        re.IGNORECASE,
    ):
        return True
    if re.match(r"\s*(?:吗|么|嘛|\?|？)", suffix):
        return True
    if re.search(
        r"(?:is\s+(?:this|that|it)|was\s+(?:this|that|it))\s+(?:a\s+)?$",
        prefix,
        re.IGNORECASE,
    ):
        return True
    return False


def _prefix_before(text: str, start: int, limit: int = 32) -> str:
    return text[max(0, start - limit) : start]


def _has_device_prefix(text: str, start: int) -> bool:
    """Whether the immediate clause says this model is the user's device."""
    return bool(_DEVICE_CONTEXT_PREFIX_RE.search(_prefix_before(text, start, 24)))


def _model_occurrences(text: str) -> list[dict[str, Any]]:
    occurrences: list[dict[str, Any]] = []
    for model, pattern in ((MODEL_T4, _T4_RE), (MODEL_MIJIA_1C, _MIJIA_1C_RE)):
        for match in pattern.finditer(text):
            clause, clause_start = _clause_around(text, match.start(), match.end())
            prefix = text[max(clause_start, match.start() - 32) : match.start()]
            unsupported_brand = (
                _UNSUPPORTED_T4_BRAND_RE.search(prefix)
                if model == MODEL_T4
                else None
            )
            match_text = match.group(0)
            supported_brand = (
                model == MODEL_T4
                and (
                    bool(_SUPPORTED_T4_BRAND_RE.search(prefix))
                    or bool(
                        re.match(
                            r"(?:石头|roborock)",
                            match_text,
                            re.IGNORECASE,
                        )
                    )
                )
            )
            occurrences.append(
                {
                    "model": model,
                    "start": match.start(),
                    "end": match.end(),
                    "clause": clause,
                    "negated": bool(_NEGATION_BEFORE_RE.search(prefix)),
                    "question": _is_model_question(text, match.start(), match.end()),
                    "supported_brand": supported_brand,
                    "unsupported_brand": (
                        model == MODEL_T4 and unsupported_brand is not None
                    ),
                    "unsupported_brand_name": (
                        unsupported_brand.group(1)
                        if model == MODEL_T4 and unsupported_brand is not None
                        else ""
                    ),
                    "device_context": (
                        model == MODEL_T4 and _has_device_prefix(text, match.start())
                    ),
                    "reference": (
                        model == MODEL_T4
                        and bool(_T4_REFERENCE_RE.search(clause))
                    ),
                }
            )
    return sorted(occurrences, key=lambda item: item["start"])


def _choose_occurrence_model(
    occurrences: list[dict[str, Any]],
) -> dict[str, Any]:
    """Resolve one text's T4/1C mentions; ambiguous mentions stay unconfirmed."""
    present = {item["model"] for item in occurrences}
    if len(present) == 2:
        active = {
            item["model"]
            for item in occurrences
            if not item["negated"]
        }
        # "不是 T4，是米家 1C" is a correction, not a conflict.
        if len(active) == 1:
            chosen = next(iter(active))
        else:
            return {"status": "conflict", "model_key": None}
    else:
        chosen = next(iter(present))
        selected = [item for item in occurrences if item["model"] == chosen]
        if selected and all(item["negated"] for item in selected):
            return {"status": "missing", "model_key": None}
        # "图片里是不是 T4" asks for confirmation; it is not a model fact yet.
        if selected and all(item.get("question") for item in selected):
            return {"status": "uncertain", "model_key": chosen}
        if any(_UNCERTAIN_RE.search(item["clause"]) for item in selected):
            return {"status": "uncertain", "model_key": chosen}
    return {"status": "confirmed", "model_key": chosen}


def _is_supported_model_token(value: str) -> bool:
    lowered = value.strip().lower()
    return lowered.startswith(("t4", "1c", "mijia", "roborock", "stone")) or (
        lowered == "石头"
    )


def _declared_model_key(value: str) -> str | None:
    """Return an unsupported model key for an owner's declared model text.

    ``None`` means the declaration is only plain/supported T4 or Mi 1C, which
    existing occurrence handling already covers.  Any residual brand/model token
    (for example ``博世 T4`` or ``石头 Q Revo``) is unsupported without keeping
    a growing brand list.
    """
    text = _text(value)
    if not text:
        return None
    residual = _SUPPORTED_BRAND_TOKEN_RE.sub(" ", text)
    residual = _MIJIA_BRAND_TOKEN_RE.sub(" ", residual)
    residual = _T4_RE.sub(" ", residual)
    residual = _MIJIA_1C_RE.sub(" ", residual)
    residual = re.sub(r"[\s,，。;；:：、/_+\-()\[\]{}<>\"']+", "", residual)
    residual = _DECLARED_CONNECTOR_RE.sub("", residual)
    if not residual:
        return None
    return f"other:{text}"


def _other_model_mentions(text: str) -> list[dict[str, Any]]:
    """Find explicitly named non-T4/1C models, including comparison mentions."""
    mentions: list[dict[str, Any]] = []
    seen: set[tuple[str, int, int]] = set()

    def add(model_key: str, start: int, end: int, *, explicit: bool) -> None:
        key = (model_key, start, end)
        if key in seen:
            return
        seen.add(key)
        clause, clause_start = _clause_around(text, start, end)
        prefix = text[max(clause_start, start - 12) : start]
        mentions.append(
            {
                "model": model_key,
                "start": start,
                "end": end,
                "clause": clause,
                "negated": bool(_NEGATION_BEFORE_RE.search(prefix)),
                "explicit": explicit,
            }
        )

    for match in _OTHER_MODEL_RE.finditer(text):
        value = match.group(1).strip()
        if not value or _is_supported_model_token(value):
            continue
        if _UNCERTAIN_RE.search(value):
            continue
        add(f"other:{value}", match.start(), match.end(), explicit=True)

    for match in _OTHER_DEVICE_MODEL_RE.finditer(text):
        value = match.group(1).strip()
        if not value or _is_supported_model_token(value):
            continue
        if _UNCERTAIN_RE.search(value):
            continue
        add(f"other:{value}", match.start(), match.end(), explicit=True)

    for match in _UNSUPPORTED_BRAND_MODEL_RE.finditer(text):
        brand = match.group(1).strip()
        value = match.group(2).strip()
        if value.lower().startswith("1c") and brand.lower() in {
            "米家",
            "mijia",
            "小米",
            "xiaomi",
        }:
            # Mi 1C has its own isolation path.
            continue
        add(
            f"other:{brand} {value}",
            match.start(),
            match.end(),
            explicit=True,
        )

    for match in _OWNER_DECLARATION_RE.finditer(text):
        model_key = _declared_model_key(match.group(1))
        if model_key is None:
            continue
        add(model_key, match.start(), match.end(), explicit=True)

    explicit_keys = {
        mention["model"].lower() for mention in mentions if mention["explicit"]
    }
    for match in _BARE_OTHER_MODEL_RE.finditer(text):
        value = match.group(1).strip()
        model_key = f"other:{value}"
        if model_key.lower() in explicit_keys:
            continue
        add(
            model_key,
            match.start(),
            match.end(),
            explicit=_has_device_prefix(text, match.start()),
        )
    return mentions


def _resolve_model_text(text: str) -> dict[str, Any]:
    """Resolve model facts from one text, including comparison mentions."""
    occurrences = _model_occurrences(text)
    active_1c = [
        item
        for item in occurrences
        if item["model"] == MODEL_MIJIA_1C and not item["negated"]
    ]
    active_t4 = [
        item
        for item in occurrences
        if item["model"] == MODEL_T4
        and not item["negated"]
        and not item.get("unsupported_brand")
    ]
    active_others = [
        item for item in _other_model_mentions(text) if not item["negated"]
    ]

    if active_others:
        if active_1c:
            return {"status": "conflict", "model_key": None}
        if active_t4:
            strong_t4 = [
                item
                for item in active_t4
                if (item["supported_brand"] or item["device_context"])
                and not item["reference"]
            ]
            ambiguous_t4 = [
                item
                for item in active_t4
                if item["device_context"] and item["reference"]
            ]
            explicit_other = [item for item in active_others if item["explicit"]]
            if strong_t4 and not explicit_other:
                return {"status": "confirmed", "model_key": MODEL_T4}
            if strong_t4 or ambiguous_t4:
                return {"status": "conflict", "model_key": None}
            if explicit_other:
                return {
                    "status": "confirmed",
                    "model_key": explicit_other[0]["model"],
                }
            # T4 and another bare model are both present, but neither is
            # clearly the user's device: ask instead of guessing.
            return {"status": "conflict", "model_key": None}
        return {"status": "confirmed", "model_key": active_others[0]["model"]}

    if (
        _T4_EXPLICIT_NEGATION_RE.search(text)
        and not active_1c
        and not active_t4
    ):
        # "这台不是石头 T4" with no replacement model: do not inherit an old
        # T4 fact from history; ask for the current model instead.
        return {"status": "missing", "model_key": None, "_block_history": True}

    unsupported_t4 = [
        item
        for item in occurrences
        if item["model"] == MODEL_T4
        and not item["negated"]
        and item.get("unsupported_brand")
    ]
    if unsupported_t4 and not active_1c:
        brand = unsupported_t4[0].get("unsupported_brand_name") or "其他品牌"
        return {"status": "confirmed", "model_key": f"other:{brand} T4"}

    if occurrences:
        resolution = _choose_occurrence_model(occurrences)
        if (
            resolution["status"] == "confirmed"
            and resolution.get("model_key") == MODEL_T4
        ):
            active = [
                item
                for item in occurrences
                if item["model"] == MODEL_T4
                and not item["negated"]
                and not item.get("unsupported_brand")
            ]
            resolution["_t4_reference_only"] = bool(active) and all(
                item["reference"] for item in active
            ) and not any(item["device_context"] for item in active)
            resolution["_t4_clear_device"] = any(
                (item["supported_brand"] or item["device_context"])
                and not item["reference"]
                for item in active
            )
        return resolution
    return {"status": "missing", "model_key": None}


def _history_resolution(text: str) -> dict[str, Any]:
    """Resolve one historical text, marking explicit invalidation barriers.

    A confirmed model in the same message still wins over an invalidation
    phrase (for example "型号记错了，是石头 T4").  A bare invalidation or
    explicit T4 negation stops older history from being inherited.
    """
    historical = _resolve_model_text(text)
    blocked = historical.pop("_block_history", False)
    reference_only = historical.pop("_t4_reference_only", False)
    historical.pop("_t4_clear_device", None)
    if historical["status"] == "confirmed":
        if reference_only and historical.get("model_key") == MODEL_T4:
            # A historical comparison ("can T4 steps be used on my device?")
            # is not a model fact; keep scanning for the actual device.
            return {"status": "missing", "model_key": None}
        return historical
    if blocked or _HISTORY_INVALIDATION_RE.search(text):
        return {"status": "missing", "model_key": None, "_history_barrier": True}
    return historical


def _resolve_model(prompt: str, history: Any) -> dict[str, Any]:
    """Use the latest explicit user model mention, then fall back to history."""
    latest = _text(prompt)
    resolution = _resolve_model_text(latest)
    reference_only = resolution.pop("_t4_reference_only", False)
    clear_device = resolution.pop("_t4_clear_device", False)
    block_history = resolution.pop("_block_history", False)
    if block_history:
        return {"status": "missing", "model_key": None}

    # A comparison-only T4 mention must not override an explicitly unsupported
    # device from history.  A non-specific T4 mention after such a history is
    # ambiguous and asks for confirmation instead of guessing.
    if reference_only or (
        resolution["status"] == "confirmed"
        and resolution.get("model_key") == MODEL_T4
        and not clear_device
    ):
        for text in reversed(_user_texts(history)):
            historical = _history_resolution(text)
            if historical.pop("_history_barrier", False):
                return {"status": "missing", "model_key": None}
            if historical["status"] == "confirmed":
                if historical.get("model_key") == MODEL_T4:
                    # A newer T4 reconfirmation supersedes older non-T4
                    # history; let the latest T4 resolution stand.
                    break
                if reference_only:
                    return historical
                return {"status": "conflict", "model_key": None}
            if historical["status"] in {"conflict", "uncertain"}:
                return historical

    if resolution["status"] != "missing":
        return resolution
    if _HISTORY_INVALIDATION_RE.search(latest):
        return {"status": "missing", "model_key": None}

    for text in reversed(_user_texts(history)):
        historical = _history_resolution(text)
        if historical.pop("_history_barrier", False):
            return {"status": "missing", "model_key": None}
        if historical["status"] != "missing":
            return historical
    return {"status": "missing", "model_key": None}


def _wants_procedure(prompt: str, history: Any) -> bool:
    if _PROCEDURE_RE.search(_text(prompt)):
        return True
    latest = _text(prompt)
    if not latest or not _CONFIRMATION_RE.search(latest):
        return False
    # A short "yes / 对，请给步骤" reply continues a procedure request that was
    # already on the table; it should not restart symptom discovery.
    return any(_PROCEDURE_RE.search(text) for text in _all_history_texts(history))


def _photo_analysis_requested(prompt: str) -> bool:
    """Whether the text asks this turn to inspect a specific photo/image.

    Such a request needs an attachment; without one the pack must ask for an
    upload instead of answering with invented visual facts.
    """
    text = _text(prompt)
    if not text:
        return False
    if _IMAGE_DEICTIC_RE.search(text):
        return True
    return bool(_IMAGE_NOUN_RE.search(text) and _IMAGE_ANALYSIS_RE.search(text))


def _is_model_mention(text: str) -> bool:
    return bool(_model_occurrences(text) or _other_model_mentions(text))


def _has_explicit_guidance_request(text: str) -> bool:
    value = _text(text)
    if not _has_side_brush_signal(value):
        return False
    for clause in re.split(r"[；;。.!！?？\n，,]", value):
        if _OBSERVATION_NEGATION_RE.search(clause):
            continue
        if _ACTIVE_GUIDANCE_RE.search(clause):
            return True
    return False


def _is_observation_only_request(text: str) -> bool:
    value = _text(text)
    return bool(
        value
        and _DESCRIPTIVE_IMAGE_RE.search(value)
        and _OBSERVATION_NEGATION_RE.search(value)
        and not _has_explicit_guidance_request(value)
    )


def _is_elliptical_or_model(text: str) -> bool:
    """Whether a short prompt is a scene follow-up, not a new task/topic."""
    value = _text(text)
    if not value or len(value) > 40:
        return False
    if _TASK_REQUEST_RE.search(value):
        return False
    return bool(
        _BARE_OPERATION_RE.match(value)
        or _ELLIPTICAL_START_RE.match(value)
        or _SHORT_CONFIRMATION_RE.match(value)
        or _CORRECTION_RE.search(value)
        or _is_model_mention(value)
    )


def _is_upload_ack(text: str) -> bool:
    value = _text(text)
    return bool(value and len(value) <= 40 and _UPLOAD_ACK_RE.match(value))


def _latest_segment_scene(history: Any) -> str:
    """Classify the latest active user segment, ignoring short continuations."""
    for text in reversed(_user_texts(history)):
        value = _text(text)
        if not value:
            continue
        if _has_side_brush_signal(value):
            return SCENE_SIDE_BRUSH
        if _GENERIC_TOPIC_RE.search(value) or _photo_analysis_requested(value):
            return SCENE_GENERIC
        if _is_elliptical_or_model(value):
            continue
        return SCENE_GENERIC
    return SCENE_GENERIC


def _classify_scene(prompt: str, history: Any, *, has_image: bool) -> str:
    """Explicit generic-vs-side-brush scene decision.

    A pending retake is inherited only for a blank image turn or a short,
    anchored real-upload acknowledgement.  Arbitrary image questions and
    unrelated text stay generic even when the previous side-brush turn asked
    for a closer photo.
    """
    text = _text(prompt)
    # Explicit "describe only / no fault judgement" image requests are
    # ordinary vision even when they mention the side brush; a real guidance
    # request in the same prompt still wins.
    if _is_observation_only_request(text):
        return SCENE_GENERIC
    if _has_side_brush_signal(text):
        return SCENE_SIDE_BRUSH
    pending = _pending_side_brush_retake(history)
    generic_text = bool(
        _GENERIC_TOPIC_RE.search(text) or _photo_analysis_requested(text)
    )

    if has_image:
        if pending and (not text or _is_upload_ack(text)):
            return SCENE_SIDE_BRUSH
        return SCENE_GENERIC

    if _is_upload_ack(text):
        return _latest_segment_scene(history)
    if generic_text:
        return SCENE_GENERIC
    if pending:
        return SCENE_SIDE_BRUSH if _is_elliptical_or_model(text) else SCENE_GENERIC
    if _is_elliptical_or_model(text):
        return _latest_segment_scene(history)
    return SCENE_GENERIC


# ---------------------------------------------------------------------------
# Observation / lookup handling
# ---------------------------------------------------------------------------


def _normalise_observation(observation: Any) -> dict[str, str] | None:
    """Compatibility alias; the pack-owned profile lives in observation.py."""
    return normalise_observation(observation)


def _lookup_procedure(
    lookup: Callable[..., Any], model_key: str, procedure_key: str
) -> dict[str, Any] | None:
    if not callable(lookup):
        return None
    try:
        result = lookup(model_key, procedure_key)
    except Exception:  # noqa: BLE001 - a missing/broken lookup is a user-visible gap
        return None
    if not isinstance(result, Mapping) or not result:
        return None
    if str(result.get("model_key") or model_key) != model_key:
        return None
    if str(result.get("procedure_key") or procedure_key) != procedure_key:
        return None
    return dict(result)


def _steps_of(result: Mapping[str, Any]) -> list[dict[str, Any]]:
    raw = result.get("steps")
    if not isinstance(raw, (list, tuple)):
        return []
    steps: list[dict[str, Any]] = []
    for index, item in enumerate(raw, start=1):
        if isinstance(item, Mapping):
            text = _text(item.get("text"))
            if not text:
                continue
            steps.append(
                {
                    "id": _text(item.get("id")) or f"step-{index}",
                    "text": text,
                    "media_id": _text(item.get("media_id")),
                }
            )
        elif isinstance(item, str) and _text(item):
            steps.append(
                {"id": f"step-{index}", "text": _text(item), "media_id": ""}
            )
    return steps


def _visual_media_id(result: Mapping[str, Any], steps: Sequence[Mapping[str, Any]]) -> str | None:
    """Prefer the procedure's own brush visual over any generic illustration."""
    preferred = [
        step
        for step in steps
        if step.get("media_id")
        and _SIDE_BRUSH_RE.search(str(step.get("text") or ""))
    ]
    candidates = preferred + [step for step in steps if step.get("media_id")]
    for step in candidates:
        media_id = _text(step.get("media_id"))
        if media_id:
            return media_id
    top_level = _text(result.get("media_id"))
    return top_level or None


def _format_steps(steps: Sequence[Mapping[str, Any]]) -> str:
    return "\n".join(
        f"{index}. {step['text']}" for index, step in enumerate(steps, start=1)
    )


def _model_label(model_key: str) -> str:
    if model_key == MODEL_T4:
        return "石头/Roborock T4"
    if model_key == MODEL_MIJIA_1C:
        return "米家 1C"
    if model_key.startswith("other:"):
        return model_key.split(":", 1)[1]
    return model_key


def _confirm_model_answer(status: str, model_key: str | None) -> str:
    if status == "conflict":
        return (
            "你提到的型号信息存在冲突（石头/Roborock T4 与米家 1C）。"
            "不同型号的边刷结构不同，请先确认实际型号：是 T4，还是米家 1C？"
            "确认后我再给对应的边刷处理步骤。"
        )
    if status == "uncertain" and model_key:
        return (
            f"你提到可能是{_model_label(model_key)}，但我还不能确认。"
            "请查看机身铭牌或 APP 中的型号，确认是石头/Roborock T4 还是米家 1C；"
            "确认后才能使用对应的边刷步骤。"
        )
    return (
        "请先确认扫地机器人的实际型号：是石头/Roborock T4，还是米家 1C？"
        "两者边刷结构不同，不能混用步骤。你可以查看机身底部铭牌或 APP 的设备信息，"
        "确认后我再继续。"
    )


def _no_procedure_answer(model_key: str) -> str:
    label = _model_label(model_key)
    if model_key == MODEL_MIJIA_1C:
        return (
            "已确认是米家 1C。当前只收录了石头/Roborock T4 的边刷更换步骤，"
            "米家 1C 的边刷结构与 T4 不同，不能把 T4 的步骤套用到 1C。"
            "请以米家 1C 的官方说明书或官方售后指导为准；如果方便，"
            "也可以拍清边刷位置，我再帮你确认看到的是不是边刷。"
        )
    return (
        f"已确认型号为 {label}。当前只收录了石头/Roborock T4 的边刷更换步骤，"
        "其他型号不能直接套用。请以该型号的官方说明书或官方售后指导为准。"
    )


def _missing_lookup_answer() -> str:
    return (
        "已确认型号为石头/Roborock T4，但当前没有查到可核验的边刷更换步骤。"
        "先不要拆机或强行拉扯边刷；请以官方说明书或官方售后为准，稍后再试。"
    )


def _docatlas_insufficient_answer() -> str:
    return (
        "已确认型号为石头/Roborock T4，但当前资料不足以核验这个问题的答案。"
        "为避免编造，我不会给出未经官方引用核验的步骤或页码；"
        "请补充更具体的问题，或直接查看官方说明书/联系官方售后。"
    )


def _docatlas_unavailable_answer() -> str:
    return (
        "已确认型号为石头/Roborock T4，但本地文档核验服务暂时不可用，"
        "无法读取可核验的官方内容。为避免编造，我暂不提供步骤或引用；"
        "请稍后重试，或直接查看官方说明书/联系官方售后。"
    )


def _docatlas_unavailable_payload() -> dict[str, Any]:
    return {
        "answer": _docatlas_unavailable_answer(),
        "action": ACTION_NO_PROCEDURE,
    }


def _docatlas_insufficient_payload() -> dict[str, Any]:
    return {
        "answer": _docatlas_insufficient_answer(),
        "action": ACTION_NO_PROCEDURE,
    }


def _docatlas_answered_payload(
    *,
    outcome: docatlas.DocAtlasResult,
    lookup: Callable[..., Any],
) -> dict[str, Any]:
    """Build the answered payload with a page link and a short quote.

    The evidence ranking is the bridge's ordered citations.  The local
    procedure lookup is only used, when available, for its reference image.
    """
    primary = outcome.citations[0]
    page = int(primary["page"])
    quote = _text(primary["quote"])
    answer = (
        f"{outcome.answer}\n\n"
        f"参考：官方说明书第 {page} 页（PDF）：“{quote}”\n"
        f"{docatlas.OFFICIAL_T4_URL}#page={page}\n"
        "操作前请先关机并断开电源；照片观察本身不能证明故障已经排除，"
        "如有异常请停止操作并联系官方售后。"
    )
    payload: dict[str, Any] = {
        "answer": answer,
        "action": ACTION_SHOW_PROCEDURE,
        "source_url": docatlas.OFFICIAL_T4_URL,
        "source_page": page,
        "citations": [dict(item) for item in outcome.citations],
        "source_sha256": outcome.source_sha256,
    }

    # Reference media and its page/source remain a local convenience; they do
    # not override the bridge's citations or digest.
    local = _lookup_procedure(lookup, MODEL_T4, PROCEDURE_SIDE_BRUSH)
    if local is not None:
        media_id = _visual_media_id(local, _steps_of(local))
        if media_id:
            payload["media_id"] = media_id
    return payload


def _log_docatlas_failure(code: Any) -> None:
    """Log one constant-prefixed warning with only an allowlisted code."""
    _LOGGER.warning(
        "%s %s",
        DOCATLAS_FAILURE_LOG_PREFIX,
        docatlas.safe_failure_code(code),
    )


def _try_docatlas(
    *,
    prompt: str,
    lookup: Callable[..., Any],
) -> dict[str, Any] | None:
    """Return a DocAtlas payload when opted in, or ``None`` when disabled.

    Any configured-but-broken state fails closed with an explicit temporary
    unavailable answer.  There is deliberately no fallback to the old local
    procedure once the bridge has been configured.
    """
    try:
        config = docatlas.load_config()
    except docatlas.DocAtlasError as exc:
        _log_docatlas_failure(exc.code)
        return _docatlas_unavailable_payload()
    except Exception:  # noqa: BLE001 - partial/unsafe config fails closed
        _log_docatlas_failure(docatlas.GENERIC_FAILURE_CODE)
        return _docatlas_unavailable_payload()
    if config is None:
        return None

    try:
        outcome = docatlas.query_t4(prompt, config=config)
        if outcome.status != "answered":
            return _docatlas_insufficient_payload()
        return _docatlas_answered_payload(outcome=outcome, lookup=lookup)
    except docatlas.DocAtlasError as exc:
        _log_docatlas_failure(exc.code)
        return _docatlas_unavailable_payload()
    except Exception:  # noqa: BLE001 - bridge/contract failure fails closed
        _log_docatlas_failure(docatlas.GENERIC_FAILURE_CODE)
        return _docatlas_unavailable_payload()


def _procedure_turn(
    *,
    action: str,
    prompt: str,
    history: Any,
    lookup: Callable[..., Any],
) -> dict[str, Any]:
    resolution = _resolve_model(prompt, history)
    if resolution["status"] != "confirmed":
        return {
            "answer": _confirm_model_answer(
                resolution["status"], resolution.get("model_key")
            ),
            "action": ACTION_CONFIRM_MODEL,
        }

    model_key = str(resolution["model_key"])
    if model_key != MODEL_T4:
        return {
            "answer": _no_procedure_answer(model_key),
            "action": ACTION_NO_PROCEDURE,
        }

    # Only the confirmed-T4 text procedure branch is in this pilot.  Image
    # guidance (ACTION_CLEAN_SIDE_BRUSH) and model mismatch stay on the
    # existing local path.
    if action == ACTION_SHOW_PROCEDURE:
        docatlas_payload = _try_docatlas(prompt=prompt, lookup=lookup)
        if docatlas_payload is not None:
            return docatlas_payload

    result = _lookup_procedure(lookup, MODEL_T4, PROCEDURE_SIDE_BRUSH)
    if result is None:
        return {"answer": _missing_lookup_answer(), "action": ACTION_NO_PROCEDURE}
    steps = _steps_of(result)
    if not steps:
        return {"answer": _missing_lookup_answer(), "action": ACTION_NO_PROCEDURE}

    title = _text(result.get("title")) or "T4 边刷更换"
    if action == ACTION_CLEAN_SIDE_BRUSH:
        intro = (
            "从照片看，边刷可见且有异物缠绕。请先关机并断开电源，"
            f"再按《{title}》中的说明书步骤清理或更换边刷。"
        )
    else:
        intro = (
            "已确认型号为石头/Roborock T4。"
            f"下面是《{title}》中的官方说明书步骤；操作前请先关机并断开电源。"
        )

    source_page = result.get("source_page")
    page_line = ""
    if source_page is not None and _text(source_page):
        page_line = f"\n参考：官方说明书第 {_text(source_page)} 页。"

    answer = (
        f"{intro}\n{_format_steps(steps)}{page_line}\n"
        "处理完请重新观察边刷是否仍被缠绕；照片观察本身不能证明故障已经排除，"
        "如有异常请停止操作并联系官方售后。"
    )
    payload: dict[str, Any] = {"answer": answer, "action": action}
    media_id = _visual_media_id(result, steps)
    if media_id:
        payload["media_id"] = media_id
    source_url = _text(result.get("source_url"))
    if source_url:
        payload["source_url"] = source_url
    if source_page is not None and _text(source_page):
        payload["source_page"] = source_page
    return payload


def _ask_symptoms(*, observed: bool = True) -> dict[str, Any]:
    if observed:
        answer = (
            "照片显示边刷可见、未见明显阻塞，但仅凭照片不能判断它工作正常。"
            "请描述你实际观察到的现象：边刷是不转、转动无力、有异响或抖动，"
            "还是清洁效果变差？"
        )
    else:
        # No image was observed, so do not claim what a photo shows.
        answer = (
            "请描述你实际观察到的现象：边刷是不转、转动无力、有异响或抖动，"
            "还是清洁效果变差？"
        )
    return {"answer": answer, "action": ACTION_ASK_OBSERVED_SYMPTOMS}


def _request_closer_photo() -> dict[str, Any]:
    return {
        "answer": (
            "这张照片不够清晰，无法确认边刷和轴心的状态。"
            "请靠近边刷、在光线充足处重拍一张，确保边刷和轴心完整入镜，"
            "我再帮你判断。"
        ),
        "action": ACTION_REQUEST_CLOSER_PHOTO,
    }


def _request_upload() -> dict[str, Any]:
    """Ask for the missing attachment instead of inventing a visual verdict."""
    return {
        "answer": (
            "我还没有收到照片，看不到边刷的实际状态，无法判断是否缠毛或需要清理。"
            "请上传一张能看清边刷和轴心的照片（靠近边刷、光线充足），"
            "我再帮你确认。"
        ),
        "action": ACTION_REQUEST_CLOSER_PHOTO,
    }


def _with_t4_guidance(
    payload: dict[str, Any],
    *,
    prompt: str,
    history: Any,
    lookup: Callable[..., Any],
) -> dict[str, Any]:
    """Attach a real T4 diagram/source without changing the current verdict."""
    resolution = _resolve_model(prompt, history)
    if resolution["status"] != "confirmed" or resolution.get("model_key") != MODEL_T4:
        return payload
    result = _lookup_procedure(lookup, MODEL_T4, PROCEDURE_SIDE_BRUSH)
    if result is None:
        return payload
    steps = _steps_of(result)
    media_id = _visual_media_id(result, steps)
    if media_id:
        payload["media_id"] = media_id
    source_url = _text(result.get("source_url"))
    if source_url:
        payload["source_url"] = source_url
    source_page = result.get("source_page")
    if source_page is not None and _text(source_page):
        payload["source_page"] = source_page
    return payload


def _identify_correct_part() -> dict[str, Any]:
    return {
        "answer": (
            "照片里看到的是其他部件，不是边刷。请重新确认边刷位置"
            "（通常在机身底部前侧的三臂刷盘），拍清边刷和轴心后我再判断。"
        ),
        "action": ACTION_IDENTIFY_CORRECT_PART,
    }


def _legacy_scene_payload(route: VisualRoute) -> dict[str, Any]:
    """Translate the typed route back to the legacy ``classify_scene`` dict."""
    if route.kind == ROUTE_GUIDED:
        return {
            "scene": route.scene_id or SCENE_SIDE_BRUSH,
            "needs_attachment": False,
        }
    return {
        "scene": SCENE_GENERIC,
        "needs_attachment": route.kind == ROUTE_REQUEST_IMAGE,
    }


def _guide_side_brush_turn(
    *,
    prompt: str,
    history: Any,
    observation: Any,
    lookup: Callable[..., Any],
) -> dict[str, Any]:
    """Observation/text branches shared by the typed and legacy guide hooks."""
    normalised = normalise_observation(observation)
    if normalised is not None:
        if normalised["visibility"] != "clear":
            return _with_t4_guidance(
                _request_closer_photo(),
                prompt=prompt,
                history=history,
                lookup=lookup,
            )
        if normalised["part"] == "other":
            return _with_t4_guidance(
                _identify_correct_part(),
                prompt=prompt,
                history=history,
                lookup=lookup,
            )
        if normalised["part"] == "unknown":
            return _with_t4_guidance(
                _request_closer_photo(),
                prompt=prompt,
                history=history,
                lookup=lookup,
            )
        if normalised["condition"] == "obstructed":
            return _procedure_turn(
                action=ACTION_CLEAN_SIDE_BRUSH,
                prompt=prompt,
                history=history,
                lookup=lookup,
            )
        if normalised["condition"] == "clear":
            return _with_t4_guidance(
                _ask_symptoms(),
                prompt=prompt,
                history=history,
                lookup=lookup,
            )
        # A clear photo with an unknown condition is not enough to start a
        # disassembly procedure; ask for a closer look instead.
        return _with_t4_guidance(
            _request_closer_photo(),
            prompt=prompt,
            history=history,
            lookup=lookup,
        )

    # A short acknowledgement of a pending retake still has no attachment;
    # ask for the upload instead of treating it as a symptom description.
    if _pending_side_brush_retake(history) and _is_upload_ack(prompt):
        return _request_upload()
    # Text that asks us to inspect a photo needs an attachment.  Do this
    # before the generic text fallback so the pack cannot answer with a
    # visual verdict it never observed.
    if _photo_analysis_requested(prompt):
        # Negative-control turn: there is no image to reference, so do not
        # attach a diagram or source that would imply one was observed.
        return _request_upload()
    if _wants_procedure(prompt, history):
        return _procedure_turn(
            action=ACTION_SHOW_PROCEDURE,
            prompt=prompt,
            history=history,
            lookup=lookup,
        )
    return _ask_symptoms(observed=False)


# ---------------------------------------------------------------------------
# Business pack
# ---------------------------------------------------------------------------


class RobotVacuumVisualPack:
    """Minimal image-guided side-brush pack (T4 only, no retrieval/state)."""

    pack_id = "robot_vacuum_visual"

    def tools(self, ctx: PackContext) -> list[ToolSpec]:
        # The image guide is an explicit platform call, not a model tool; the
        # fallback agent workflow needs no retrieval tools.
        return []

    def system_prompt(self, ctx: PackContext) -> str | None:
        # The scenario spec owns the fallback prompt so unaffiliated text uses
        # the normal agent workflow unchanged.
        return None

    def health(self) -> dict[str, Any]:
        return {
            "mode": "visual_side_brush",
            "procedure": PROCEDURE_SIDE_BRUSH,
            "models": [MODEL_T4],
        }

    def select_visual_route(self, turn: VisualTurn) -> VisualRoute:
        """Translate the existing scene decision into a typed visual route.

        ``generic`` and ``request_image`` stay with the platform's ordinary
        image dialog.  ``guided`` carries the opaque pack-owned scene id and,
        only for a real attachment, the observation profile selected from the
        packaged skill.  Text-only guided turns do not open the skill body.

        A selected-but-broken skill fails closed: the typed error propagates so
        the platform's existing route boundary maps it to ``image_guide_failed``
        before any observer/provider call.  It must never downgrade to the
        unrestricted generic image route or fake a profile/focus fallback.
        """
        has_image = bool(turn.has_image)
        scene = _classify_scene(turn.prompt, turn.history, has_image=has_image)
        if scene == SCENE_SIDE_BRUSH:
            profile = None
            if has_image:
                try:
                    profile = load_side_brush_observation_profile()
                except ObservationSkillError as exc:
                    _LOGGER.warning(
                        "observation_skill_failure %s", exc.code
                    )
                    raise
            return VisualRoute(
                kind=ROUTE_GUIDED,
                scene_id=SCENE_SIDE_BRUSH,
                observation_profile=profile,
            )
        if not has_image and _photo_analysis_requested(turn.prompt):
            return VisualRoute(kind=ROUTE_REQUEST_IMAGE)
        return VisualRoute(kind=ROUTE_GENERIC)

    def classify_scene(
        self,
        *,
        prompt: str,
        history: Any,
        has_image: bool = False,
    ) -> dict[str, Any]:
        """Select the scene before any observer/provider call.

        The optional platform hook uses this dict; ``generic`` means the
        ordinary assistant/multimodal path, never the T4 side-brush guide.
        The legacy classifier is used directly so this hook never opens the
        selected observation skill body.
        """
        has_image = bool(has_image)
        scene = _classify_scene(prompt, history, has_image=has_image)
        if scene == SCENE_SIDE_BRUSH:
            return {"scene": SCENE_SIDE_BRUSH, "needs_attachment": False}
        return {
            "scene": SCENE_GENERIC,
            "needs_attachment": bool(
                not has_image and _photo_analysis_requested(prompt)
            ),
        }

    def guide_visual_turn(
        self,
        *,
        scene_id: str,
        turn: VisualTurn,
        observation: Any,
        lookup: Callable[[str, str], Any],
    ) -> dict[str, Any] | None:
        """Guide one already-selected specialist scene.

        The route decision is final: this method never reclassifies the turn.
        Unknown/generic scene ids return ``None`` so the platform keeps its
        normal image-dialog path.  The observation branches are the same ones
        used by the legacy ``guide_image_turn`` hook.
        """
        if scene_id != SCENE_SIDE_BRUSH:
            return None
        return _guide_side_brush_turn(
            prompt=turn.prompt,
            history=turn.history,
            observation=observation,
            lookup=lookup,
        )

    def guide_image_turn(
        self,
        *,
        prompt: str,
        history: Any,
        observation: Any,
        lookup: Callable[[str, str], Any],
    ) -> dict[str, Any] | None:
        """Guide one side-brush visual turn, or return None when unaffiliated.

        ``observation`` is either ``None`` or the vision layer's structured
        result with ``visibility`` / ``part`` / ``condition`` / ``description``.
        ``lookup(model_key, procedure_key)`` returns the stored procedure with
        ``title`` / ``source_url`` / ``source_page`` / ``steps``.  The method
        never claims that a repair succeeded merely because a photo was seen.
        """
        has_image = observation is not None
        turn = VisualTurn(
            prompt=prompt,
            history=history,
            has_image=has_image,
        )
        # The legacy hook already has the observation, so it reuses the pack
        # classifier and shared handler directly.  It must not open the
        # selected skill merely to route the turn.
        if _classify_scene(prompt, history, has_image=has_image) != SCENE_SIDE_BRUSH:
            return None
        return self.guide_visual_turn(
            scene_id=SCENE_SIDE_BRUSH,
            turn=turn,
            observation=observation,
            lookup=lookup,
        )


__all__ = [
    "ACTION_ASK_OBSERVED_SYMPTOMS",
    "ACTION_CLEAN_SIDE_BRUSH",
    "ACTION_CONFIRM_MODEL",
    "ACTION_IDENTIFY_CORRECT_PART",
    "ACTION_NO_PROCEDURE",
    "ACTION_REQUEST_CLOSER_PHOTO",
    "ACTION_SHOW_PROCEDURE",
    "DOCATLAS_FAILURE_LOG_PREFIX",
    "MODEL_MIJIA_1C",
    "MODEL_T4",
    "PROCEDURE_SIDE_BRUSH",
    "ROUTE_GENERIC",
    "ROUTE_GUIDED",
    "ROUTE_REQUEST_IMAGE",
    "RobotVacuumVisualPack",
    "SCENE_GENERIC",
    "SCENE_SIDE_BRUSH",
]
