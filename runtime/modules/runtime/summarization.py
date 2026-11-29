# -*- coding: utf-8 -*-
"""有界、可观测的上下文压缩修复。

这是母编辑器 ``modules/runtime/summarization.py`` 的语义移植，保留 LangChain
``SummarizationMiddleware`` 的中间件位置与 ``trigger`` / ``keep`` 构造参数，
但把提交边界改成：

1. 先计算候选，不直接改历史；候选必须非空、非失败占位、且 token 数严格下降；
2. system/developer 消息、真实用户消息按原顺序逐字保留；
3. AI tool call 与其 ToolMessage 成对保留，未完成的 tool call（恢复边界）不能被切走；
4. 候选全部校验通过后，才用一个 ``RemoveMessage(REMOVE_ALL_MESSAGES)`` + 候选列表
   原子替换；任何失败都保留原历史并记录 typed reason；
5. 同一 run / checkpoint 内重复的失败候选只尝试一次；每 run 的摘要调用有上限；
6. 模型 profile 或显式 policy ``context_limit`` 提供硬上限；超过时以可恢复的
   ``context_limit`` 终止，而不是继续压缩 / 重试 / 截断。

P1 的客服默认 trigger/keep 仍是消息条数（``("messages", 30)`` / ``("messages", 12)``），
它们不会被容量缩放；只有共享 contract 默认值或 ``None`` 才按模型容量 80% / 20%
缩放。业务 state 始终由业务包（如 ``business.robot_vacuum``）持有，摘要不回写业务状态。
"""
from __future__ import annotations

import hashlib
import json
import threading
from collections import OrderedDict
from dataclasses import dataclass
from enum import Enum
from typing import Any, Mapping, NoReturn

from langchain.agents.middleware import SummarizationMiddleware as _LangChainSummarizationMiddleware
from langchain_core.messages import (
    AIMessage,
    ChatMessage,
    HumanMessage,
    RemoveMessage,
    SystemMessage,
    ToolMessage,
)
from langchain_core.messages.utils import count_tokens_approximately, get_buffer_string
from langgraph.graph.message import REMOVE_ALL_MESSAGES

try:  # LangChain 1.x；旧版本缺失时仍保留 lc_source 标记。
    from langchain.agents.middleware.internal_call_transformer import internal_call_metadata
except Exception:  # pragma: no cover - compatibility fallback
    def internal_call_metadata() -> dict[str, Any]:
        return {}

from core.observability.decisions import record_middleware_decision
from core.utils.logger_handler import logger
from modules.contracts.agent import SUMMARIZATION_DEFAULT_KEEP, SUMMARIZATION_DEFAULT_TRIGGER

MIDDLEWARE_NAME = "SummarizationMiddleware"
SUMMARY_LC_SOURCE = "bounded_compaction"

DEFAULT_TRIGGER_FRACTION = 0.8
DEFAULT_KEEP_FRACTION = 0.2
DEFAULT_SUMMARY_INPUT_TOKENS = 4_000
DEFAULT_MAX_ATTEMPTS = 8

_CACHE_MAX_RUNS = 64
_CACHE_MAX_FINGERPRINTS = 32
_FALLBACK_SUMMARIES = frozenset(
    {
        "no previous conversation history",
        "previous conversation was too long to summarize",
    }
)

COMPACTION_SUMMARY_PROMPT = """You are compacting earlier agent/tool history.

Keep concrete decisions, artifacts, tool outcomes, errors and pending work.
Do not invent facts. Do not restate instructions that are preserved verbatim
elsewhere in the conversation. The server-side business state is authoritative
and is never rewritten by this summary. Return only the summary text.

<messages>
{messages}
</messages>"""


class CompactionReason(str, Enum):
    """压缩失败/终止的 typed reason。"""

    OK = "ok"
    EMPTY = "empty"
    FALLBACK = "fallback"
    TRIM = "trim"
    ERROR = "error"
    NOT_REDUCING = "not_reducing"
    NO_CUTOFF = "no_cutoff"
    INVALID_CANDIDATE = "invalid_candidate"
    DUPLICATE_FAILURE = "duplicate_failure"
    ATTEMPT_LIMIT = "attempt_limit"
    CONTEXT_LIMIT = "context_limit"


class ContextLimitError(RuntimeError):
    """模型输入超过硬上限；调用方可缩短输入后重试。

    ``retryable=False`` 表示原样重试同一输入不会恢复；``recoverable=True``
    表示用户可以通过缩减输入/新建会话恢复，由产品 typed error 边界呈现。
    """

    code = "context_limit"
    recoverable = True
    retryable = False


def _provider_context_limit(exc: Exception) -> bool:
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        body = body.get("error", body)
    code = getattr(exc, "code", None) or (body.get("code") if isinstance(body, dict) else None)
    if code in ("context_length_exceeded", "max_context_length_exceeded"):
        return True
    text = str(exc or "").lower()
    return "context_length_exceeded" in text or "maximum context length" in text


class CompactionError(RuntimeError):
    """摘要生成阶段的类型化失败，由 before_model 转成 decision。"""

    def __init__(self, reason: CompactionReason, detail: str | None = None):
        self.reason = reason
        self.detail = detail
        super().__init__(detail or reason.value)


@dataclass
class _Plan:
    messages: list[Any]
    cutoff: int
    before_tokens: int
    cap_exceeded: bool
    fingerprint: str
    run_key: Any
    task_refs: list[str]


def _is_system_or_developer(message: Any) -> bool:
    if isinstance(message, SystemMessage):
        return True
    if isinstance(message, ChatMessage):
        role = str(getattr(message, "role", "") or "").lower()
        if role in {"system", "developer"}:
            return True
    return type(message).__name__.lower() in {"systemmessage", "developermessage"}


def _is_real_user(message: Any) -> bool:
    if not isinstance(message, HumanMessage):
        return False
    source = str((getattr(message, "additional_kwargs", None) or {}).get("lc_source") or "")
    return source not in {"summarization", SUMMARY_LC_SOURCE}


def _profile_max_input_tokens(model: Any) -> int | None:
    try:
        profile = getattr(model, "profile", None)
    except Exception:
        return None
    if not isinstance(profile, Mapping):
        return None
    value = profile.get("max_input_tokens")
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


def _same_context_size(value: Any, default: tuple) -> bool:
    if isinstance(value, tuple):
        return value == default
    if isinstance(value, list) and len(value) == 2:
        return tuple(value) == default
    return False


def _resolve_context_size(value: Any, default: tuple, fraction: float, cap: int | None) -> Any:
    """None / 共享 contract 默认值 → 按容量缩放；P1 显式配置原样透传。"""
    if value is None or _same_context_size(value, default):
        if cap:
            return ("tokens", max(1, int(cap * fraction)))
        return default
    return value


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    return str(value)


def _response_text(response: Any) -> str:
    text = getattr(response, "text", None)
    if isinstance(text, str):
        return text
    content = getattr(response, "content", "")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            str(block.get("text", "")) for block in content if isinstance(block, dict)
        )
    return str(content or "")


def _matching_ai_index(messages: list[Any], tool_index: int) -> int | None:
    tool_message = messages[tool_index]
    tool_call_id = getattr(tool_message, "tool_call_id", None)
    if not tool_call_id:
        return None
    for index in range(tool_index - 1, -1, -1):
        message = messages[index]
        if not isinstance(message, AIMessage) or not getattr(message, "tool_calls", None):
            continue
        if any(call.get("id") == tool_call_id for call in message.tool_calls):
            return index
    return None


def _first_incomplete_tool_call(messages: list[Any]) -> int | None:
    """最早一个没有完整 ToolMessage 的 AI tool call；它必须留在恢复边界之后。"""
    for index, message in enumerate(messages):
        if not isinstance(message, AIMessage) or not getattr(message, "tool_calls", None):
            continue
        expected = {
            call.get("id") for call in message.tool_calls if isinstance(call, dict) and call.get("id")
        }
        if not expected:
            return index
        seen: set[str] = set()
        for later in messages[index + 1:]:
            if isinstance(later, ToolMessage) and later.tool_call_id in expected:
                seen.add(later.tool_call_id)
        if expected - seen:
            return index
    return None


class SummarizationMiddleware(_LangChainSummarizationMiddleware):
    """LangChain SummarizationMiddleware 的有界提交版本（同名以保持策略/基线名称）。"""

    name = "summarization"

    def __init__(
        self,
        model: Any,
        *,
        trigger: Any = None,
        keep: Any = None,
        token_counter: Any = count_tokens_approximately,
        summary_prompt: str | None = None,
        trim_tokens_to_summarize: int | None = None,
        context_limit: int | None = None,
        max_attempts: int | None = None,
        **deprecated_kwargs: Any,
    ) -> None:
        if context_limit is not None and (
            isinstance(context_limit, bool)
            or not isinstance(context_limit, int)
            or context_limit <= 0
        ):
            raise ValueError("context_limit must be a positive integer")
        if max_attempts is not None and (
            isinstance(max_attempts, bool) or not isinstance(max_attempts, int) or max_attempts <= 0
        ):
            raise ValueError("max_attempts must be a positive integer")

        profile_limit = _profile_max_input_tokens(model)
        self.context_limit = context_limit if context_limit is not None else profile_limit
        self.capacity_source = (
            "policy_override"
            if context_limit is not None
            else ("model_profile" if profile_limit is not None else "unknown")
        )
        self.max_attempts = max_attempts if max_attempts is not None else DEFAULT_MAX_ATTEMPTS

        resolved_trigger = _resolve_context_size(
            trigger, SUMMARIZATION_DEFAULT_TRIGGER, DEFAULT_TRIGGER_FRACTION, self.context_limit
        )
        resolved_keep = _resolve_context_size(
            keep, SUMMARIZATION_DEFAULT_KEEP, DEFAULT_KEEP_FRACTION, self.context_limit
        )
        super().__init__(
            model=model,
            trigger=resolved_trigger,
            keep=resolved_keep,
            token_counter=token_counter,
            summary_prompt=summary_prompt or COMPACTION_SUMMARY_PROMPT,
            trim_tokens_to_summarize=trim_tokens_to_summarize,
            **deprecated_kwargs,
        )

        self._lock = threading.Lock()
        self._failed: OrderedDict[Any, OrderedDict[str, str]] = OrderedDict()
        self._attempts: OrderedDict[Any, int] = OrderedDict()

    # ------------------------------------------------------------ 观测
    def _estimate_provenance(self) -> str:
        func = getattr(self.token_counter, "func", None)
        if func is count_tokens_approximately:
            return "approximate_chars"
        return "custom_token_counter"

    def _threshold_tokens(self) -> int | None:
        for clause in getattr(self, "_trigger_clauses", None) or ():
            if "tokens" in clause:
                return int(clause["tokens"])
            if "fraction" in clause and self.context_limit:
                return max(1, int(self.context_limit * clause["fraction"]))
        return None

    @staticmethod
    def _task_refs(messages: list[Any]) -> list[str]:
        refs = [getattr(message, "id", None) for message in messages if _is_real_user(message)]
        return [str(ref) for ref in refs[-12:] if ref]

    def _decision_fields(self, plan: _Plan, after_tokens: int | None = None) -> dict[str, Any]:
        return {
            "before_tokens": plan.before_tokens,
            "after_tokens": after_tokens,
            "threshold_tokens": self._threshold_tokens(),
            "trigger": _json_safe(self.trigger),
            "keep": _json_safe(self.keep),
            "estimate_provenance": self._estimate_provenance(),
            "capacity_source": self.capacity_source,
            "context_limit": self.context_limit,
            "task_refs": list(plan.task_refs),
            "cutoff": plan.cutoff,
        }

    # ------------------------------------------------------------ run 去重
    @staticmethod
    def _run_key(runtime: Any) -> Any:
        context = getattr(runtime, "context", None)
        if isinstance(context, Mapping):
            budget = context.get("_run_budget")
            if budget is not None:
                return ("budget", id(budget))
        info = getattr(runtime, "execution_info", None)
        if info is not None:
            for name in ("run_id", "thread_id"):
                value = getattr(info, name, None)
                if value:
                    return (name, value)
        if isinstance(context, Mapping):
            return ("context", id(context))
        return ("runtime", id(runtime))

    def _seen_failure(self, run_key: Any, fingerprint: str) -> str | None:
        with self._lock:
            bucket = self._failed.get(run_key)
            if bucket is None:
                return None
            reason = bucket.get(fingerprint)
            if reason is not None:
                bucket.move_to_end(fingerprint)
            return reason

    def _mark_failure(self, run_key: Any, fingerprint: str, reason: str) -> None:
        if not fingerprint:
            return
        with self._lock:
            bucket = self._failed.get(run_key)
            if bucket is None:
                bucket = OrderedDict()
                self._failed[run_key] = bucket
                while len(self._failed) > _CACHE_MAX_RUNS:
                    self._failed.popitem(last=False)
            bucket[fingerprint] = reason
            bucket.move_to_end(fingerprint)
            while len(bucket) > _CACHE_MAX_FINGERPRINTS:
                bucket.popitem(last=False)
            self._failed.move_to_end(run_key)

    def _attempt_count(self, run_key: Any) -> int:
        with self._lock:
            count = self._attempts.get(run_key, 0) + 1
            self._attempts[run_key] = count
            self._attempts.move_to_end(run_key)
            while len(self._attempts) > _CACHE_MAX_RUNS:
                self._attempts.popitem(last=False)
            return count

    # ------------------------------------------------------------ 同步/异步入口
    def before_model(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        plan = self._plan(state, runtime)
        if not isinstance(plan, _Plan):
            return plan
        try:
            summary = self._create_summary(plan.messages[: plan.cutoff])
        except CompactionError as exc:
            return self._fail(plan, exc.reason, runtime, detail=exc.detail, exc=exc)
        except Exception as exc:  # noqa: BLE001 - 失败必须保留原历史并记录原因
            return self._fail(plan, CompactionReason.ERROR, runtime, exc=exc)
        return self._commit(plan, summary, runtime)

    async def abefore_model(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        plan = self._plan(state, runtime)
        if not isinstance(plan, _Plan):
            return plan
        try:
            summary = await self._acreate_summary(plan.messages[: plan.cutoff])
        except CompactionError as exc:
            return self._fail(plan, exc.reason, runtime, detail=exc.detail, exc=exc)
        except Exception as exc:  # noqa: BLE001
            return self._fail(plan, CompactionReason.ERROR, runtime, exc=exc)
        return self._commit(plan, summary, runtime)

    # ------------------------------------------------------------ 规划
    def _plan(self, state: Any, runtime: Any) -> _Plan | dict[str, Any] | None:
        messages = list(state.get("messages") or [])
        if not messages:
            return None
        self._ensure_message_ids(messages)
        before_tokens = self.token_counter(messages)
        cap_exceeded = self.context_limit is not None and before_tokens > self.context_limit
        if not cap_exceeded and not self._should_summarize(messages, before_tokens):
            return None

        cutoff = self._determine_cutoff_index(messages)
        while cutoff > 0 and self.token_counter(messages[:cutoff]) > self._summary_input_limit():
            previous = self._repair_cutoff(messages, cutoff - 1)
            cutoff = previous if previous < cutoff else 0
        fingerprint = self._fingerprint(messages, cutoff)
        plan = _Plan(
            messages=messages,
            cutoff=cutoff,
            before_tokens=before_tokens,
            cap_exceeded=cap_exceeded,
            fingerprint=fingerprint,
            run_key=self._run_key(runtime),
            task_refs=self._task_refs(messages),
        )
        if cutoff <= 0:
            return self._fail(plan, CompactionReason.NO_CUTOFF, runtime, detail="no_safe_cutoff")

        previous = self._seen_failure(plan.run_key, fingerprint)
        if previous is not None:
            self._record_skip(plan, CompactionReason.DUPLICATE_FAILURE, previous)
            if cap_exceeded:
                return self._context_limit_result(plan, CompactionReason.DUPLICATE_FAILURE, runtime)
            return None

        attempt = self._attempt_count(plan.run_key)
        if attempt > self.max_attempts:
            self._record_skip(plan, CompactionReason.ATTEMPT_LIMIT, None)
            if cap_exceeded:
                return self._context_limit_result(plan, CompactionReason.ATTEMPT_LIMIT, runtime)
            return None
        return plan

    # ------------------------------------------------------------ 摘要
    def _summary_input_limit(self) -> int:
        if self.trim_tokens_to_summarize is not None:
            limit = int(self.trim_tokens_to_summarize)
        else:
            limit = DEFAULT_SUMMARY_INPUT_TOKENS
            if self.context_limit:
                limit = min(limit, max(64, self.context_limit // 2))
        if limit <= 0:
            raise CompactionError(CompactionReason.TRIM, "summary input limit must be positive")
        return limit

    def _bounded_summary_input(self, messages: list[Any]) -> list[Any]:
        if not messages:
            return []
        limit = self._summary_input_limit()
        if self.token_counter(messages) <= limit:
            return list(messages)

        raise CompactionError(CompactionReason.TRIM, "summary input exceeds its token budget")

    def _summary_prompt(self, messages_to_summarize: list[Any]) -> str:
        if not messages_to_summarize:
            raise CompactionError(CompactionReason.EMPTY, "no messages to summarize")
        bounded = self._bounded_summary_input(messages_to_summarize)
        if not bounded:
            raise CompactionError(CompactionReason.TRIM, "bounded summary input is empty")
        formatted = get_buffer_string(bounded, format="xml")
        if not formatted.strip():
            raise CompactionError(CompactionReason.TRIM, "formatted summary input is empty")
        max_chars = max(256, self._summary_input_limit() * 4)
        if len(formatted) > max_chars:
            raise CompactionError(CompactionReason.TRIM, "serialized summary input exceeds its budget")
        try:
            return self.summary_prompt.format(messages=formatted).rstrip()
        except Exception as exc:  # noqa: BLE001
            raise CompactionError(CompactionReason.ERROR, "summary prompt format failed") from exc

    def _summary_call_config(self) -> dict[str, Any]:
        return {
            "metadata": {
                "lc_source": "summarization",
                **internal_call_metadata(),
            }
        }

    def _create_summary(self, messages_to_summarize: list[Any]) -> str:
        prompt = self._summary_prompt(messages_to_summarize)
        response = self._summary_model.invoke(prompt, config=self._summary_call_config())
        return _response_text(response).strip()

    async def _acreate_summary(self, messages_to_summarize: list[Any]) -> str:
        prompt = self._summary_prompt(messages_to_summarize)
        response = await self._summary_model.ainvoke(prompt, config=self._summary_call_config())
        return _response_text(response).strip()

    # ------------------------------------------------------------ 候选
    @staticmethod
    def _validate_summary(summary: str) -> CompactionReason | None:
        if not summary:
            return CompactionReason.EMPTY
        normalized = " ".join(summary.split()).strip().strip(" .").casefold()
        if normalized in _FALLBACK_SUMMARIES or "too long to summarize" in normalized:
            return CompactionReason.FALLBACK
        return None

    @staticmethod
    def _build_candidate(messages: list[Any], cutoff: int, summary: str) -> list[Any]:
        pinned: list[Any] = []
        seen: set[int] = set()
        for index, message in enumerate(messages):
            if not (_is_system_or_developer(message) or (index < cutoff and _is_real_user(message))):
                continue
            if id(message) in seen:
                continue
            pinned.append(message)
            seen.add(id(message))

        suffix = [
            message
            for message in messages[cutoff:]
            if not _is_system_or_developer(message) and id(message) not in seen
        ]
        summary_message = AIMessage(
            content=f"Earlier assistant/tool history (user messages remain authoritative):\n\n{summary}",
            additional_kwargs={"lc_source": SUMMARY_LC_SOURCE},
        )
        return [*pinned, summary_message, *suffix]

    @staticmethod
    def _candidate_valid(original: list[Any], candidate: list[Any]) -> tuple[bool, str | None]:
        candidate_ids = {id(message) for message in candidate}
        for message in original:
            if (_is_system_or_developer(message) or _is_real_user(message)) and id(message) not in candidate_ids:
                return False, "missing_system_or_user"

        ai_by_tool_id: dict[str, Any] = {}
        for message in original:
            if isinstance(message, AIMessage) and getattr(message, "tool_calls", None):
                for call in message.tool_calls:
                    tool_call_id = call.get("id") if isinstance(call, dict) else None
                    if tool_call_id:
                        ai_by_tool_id[tool_call_id] = message

        positions = {id(message): index for index, message in enumerate(candidate)}
        for message in candidate:
            if isinstance(message, ToolMessage) and message.tool_call_id in ai_by_tool_id:
                ai_message = ai_by_tool_id[message.tool_call_id]
                if id(ai_message) not in positions:
                    return False, "orphan_tool_message"
                if positions[id(ai_message)] >= positions[id(message)]:
                    return False, "tool_pair_order"

        for message in candidate:
            if not isinstance(message, AIMessage) or not getattr(message, "tool_calls", None):
                continue
            for call in message.tool_calls:
                tool_call_id = call.get("id") if isinstance(call, dict) else None
                if not tool_call_id:
                    continue
                expected = [
                    item
                    for item in original
                    if isinstance(item, ToolMessage) and item.tool_call_id == tool_call_id
                ]
                present = [
                    item
                    for item in candidate
                    if isinstance(item, ToolMessage) and item.tool_call_id == tool_call_id
                ]
                if expected and len(present) != len(expected):
                    return False, "partial_tool_pair"
        return True, None

    # ------------------------------------------------------------ 提交/失败
    def _commit(self, plan: _Plan, summary: Any, runtime: Any) -> dict[str, Any] | None:
        summary_text = str(summary or "").strip()
        invalid = self._validate_summary(summary_text)
        if invalid is not None:
            return self._fail(plan, invalid, runtime, detail="summary_invalid")
        candidate = self._build_candidate(plan.messages, plan.cutoff, summary_text)
        valid, detail = self._candidate_valid(plan.messages, candidate)
        if not valid:
            return self._fail(plan, CompactionReason.INVALID_CANDIDATE, runtime, detail=detail)
        after_tokens = self.token_counter(candidate)
        if after_tokens >= plan.before_tokens:
            return self._fail(
                plan,
                CompactionReason.NOT_REDUCING,
                runtime,
                after_tokens=after_tokens,
                detail=f"{after_tokens} >= {plan.before_tokens}",
            )
        if self.context_limit is not None and after_tokens > self.context_limit:
            return self._fail(
                plan,
                CompactionReason.CONTEXT_LIMIT,
                runtime,
                after_tokens=after_tokens,
                detail=f"candidate {after_tokens} > context_limit {self.context_limit}",
            )

        fields = self._decision_fields(plan, after_tokens=after_tokens)
        fields.update(
            {
                "reason": CompactionReason.OK.value,
                "summarized_messages": plan.cutoff,
                "preserved_messages": len(candidate),
                "preserved_user_ids": [
                    str(getattr(message, "id", ""))
                    for message in candidate
                    if _is_real_user(message) and getattr(message, "id", None)
                ],
                "summary_chars": len(summary_text),
                "atomic": True,
            }
        )
        record_middleware_decision(MIDDLEWARE_NAME, "compacted", **fields)
        logger.info(
            "[summarization]压缩提交：%s -> %s tokens（threshold=%s）",
            plan.before_tokens,
            after_tokens,
            self._threshold_tokens(),
        )
        return {"messages": [RemoveMessage(id=REMOVE_ALL_MESSAGES), *candidate]}

    def _fail(
        self,
        plan: _Plan,
        reason: CompactionReason,
        runtime: Any,
        *,
        detail: str | None = None,
        after_tokens: int | None = None,
        exc: Exception | None = None,
    ) -> dict[str, Any] | None:
        self._mark_failure(plan.run_key, plan.fingerprint, reason.value)
        if plan.cap_exceeded:
            return self._context_limit_result(
                plan, reason, runtime, detail=detail, after_tokens=after_tokens
            )
        fields = self._decision_fields(plan, after_tokens=after_tokens)
        fields["reason"] = reason.value
        if detail:
            fields["failure_detail"] = detail
        if exc is not None:
            fields["error_type"] = type(exc).__name__
        record_middleware_decision(MIDDLEWARE_NAME, "compression_failed", **fields)
        logger.warning(
            "[summarization]压缩失败（%s），保留原历史：%s tokens",
            reason.value,
            plan.before_tokens,
        )
        return None

    def _record_skip(self, plan: _Plan, reason: CompactionReason, previous: str | None) -> None:
        fields = self._decision_fields(plan)
        fields["reason"] = reason.value
        if previous:
            fields["previous_reason"] = previous
        record_middleware_decision(MIDDLEWARE_NAME, "compression_skipped", **fields)

    def _context_limit_result(
        self,
        plan: _Plan,
        reason: CompactionReason,
        runtime: Any,
        *,
        detail: str | None = None,
        after_tokens: int | None = None,
    ) -> NoReturn:
        fields = self._decision_fields(plan, after_tokens=after_tokens)
        fields.update(
            {
                "reason": CompactionReason.CONTEXT_LIMIT.value,
                "failure_reason": reason.value,
                "recoverable": True,
                "retryable": False,
            }
        )
        if detail:
            fields["failure_detail"] = detail
        record_middleware_decision(MIDDLEWARE_NAME, "context_limit", **fields)
        logger.warning(
            "[summarization]上下文硬上限：%s > %s（%s）",
            plan.before_tokens,
            self.context_limit,
            reason.value,
        )
        raise ContextLimitError(
            f"历史约 {plan.before_tokens} tokens，超过模型输入上限 {self.context_limit}。"
            "原历史已保留，请缩减输入后重试。"
        )

    def _check_request_limit(self, request):
        cap = self.context_limit
        if cap is None:
            return
        messages = list(request.messages)
        if request.system_message is not None:
            messages.insert(0, request.system_message)
        estimate = count_tokens_approximately(messages, tools=list(request.tools))
        if estimate > cap:
            record_middleware_decision(
                MIDDLEWARE_NAME, "context_limit", reason="request_estimate",
                before_tokens=estimate, threshold_tokens=cap,
                estimate_source="approximate_messages_and_tool_schema",
                recoverable=True, retryable=False,
            )
            raise ContextLimitError(f"模型请求约 {estimate} tokens，超过输入上限 {cap}。请缩减输入后重试。")

    def wrap_model_call(self, request, handler):
        self._check_request_limit(request)
        try:
            return handler(request)
        except Exception as exc:
            if not _provider_context_limit(exc):
                raise
            record_middleware_decision(
                MIDDLEWARE_NAME, "context_limit", reason="provider_rejected",
                recoverable=True, retryable=False,
            )
            raise ContextLimitError("模型拒绝了超出上下文上限的请求，请缩减输入后重试。") from None

    async def awrap_model_call(self, request, handler):
        self._check_request_limit(request)
        try:
            return await handler(request)
        except Exception as exc:
            if not _provider_context_limit(exc):
                raise
            record_middleware_decision(
                MIDDLEWARE_NAME, "context_limit", reason="provider_rejected",
                recoverable=True, retryable=False,
            )
            raise ContextLimitError("模型拒绝了超出上下文上限的请求，请缩减输入后重试。") from None

    # ------------------------------------------------------------ 边界修复
    def _determine_cutoff_index(self, messages: list[Any]) -> int:
        return self._repair_cutoff(messages, super()._determine_cutoff_index(messages))

    @staticmethod
    def _repair_cutoff(messages: list[Any], cutoff: int) -> int:
        total = len(messages)
        cutoff = max(0, min(int(cutoff), total))

        pending = _first_incomplete_tool_call(messages)
        if pending is not None and cutoff > pending:
            cutoff = pending

        changed = True
        while changed:
            changed = False
            if cutoff <= 0 or cutoff >= total:
                break
            if isinstance(messages[cutoff], ToolMessage):
                ai_index = _matching_ai_index(messages, cutoff)
                if ai_index is not None and ai_index < cutoff:
                    cutoff = ai_index
                else:
                    while cutoff < total and isinstance(messages[cutoff], ToolMessage):
                        cutoff += 1
                changed = True
                continue
            if cutoff > 0:
                previous = messages[cutoff - 1]
                if isinstance(previous, AIMessage) and getattr(previous, "tool_calls", None):
                    ids = {
                        call.get("id")
                        for call in previous.tool_calls
                        if isinstance(call, dict) and call.get("id")
                    }
                    for index in range(cutoff, total):
                        message = messages[index]
                        if isinstance(message, ToolMessage) and message.tool_call_id in ids:
                            cutoff -= 1
                            changed = True
                            break
        return cutoff

    @staticmethod
    def _fingerprint(messages: list[Any], cutoff: int) -> str:
        payload = []
        for message in messages:
            payload.append(
                {
                    "type": type(message).__name__,
                    "id": getattr(message, "id", None),
                    "content": str(getattr(message, "content", "")),
                    "tool_calls": getattr(message, "tool_calls", None),
                    "tool_call_id": getattr(message, "tool_call_id", None),
                    "lc_source": (getattr(message, "additional_kwargs", None) or {}).get("lc_source"),
                }
            )
        blob = json.dumps([payload, cutoff], ensure_ascii=False, sort_keys=True, default=str)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()
