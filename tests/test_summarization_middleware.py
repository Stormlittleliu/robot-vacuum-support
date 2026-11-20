# -*- coding: utf-8 -*-
"""Targeted checks for the bounded compaction port.

These are component checks.  Full-product acceptance is run separately through
the normal HTTP/SSE entry against a complete artifact.
"""
from __future__ import annotations

import types

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import (
    AIMessage,
    HumanMessage,
    RemoveMessage,
    SystemMessage,
    ToolMessage,
)
from langchain_core.outputs import ChatGeneration, ChatResult
from langgraph.graph.message import REMOVE_ALL_MESSAGES

from core.llm.errors import (
    ContextLimitFailure,
    as_turn_failure,
    failure_code,
    failure_recoverable,
    failure_retryable,
)
from core.observability.decisions import root_tracer_scope
from modules.contracts.agent import (
    SUMMARIZATION_DEFAULT_KEEP,
    SUMMARIZATION_DEFAULT_TRIGGER,
    ExecutionSpec,
    Scenario,
)
from modules.runtime import pipeline
from modules.runtime.summarization import (
    ContextLimitError,
    SummarizationMiddleware,
)


class _SummaryModel(BaseChatModel):
    """Minimal chat model used only as the compaction summary provider."""

    text: str = "Earlier history: user asked about recharge; tool results removed."
    profile: dict = {"max_input_tokens": 100_000}

    @property
    def _llm_type(self) -> str:
        return "test-summary-model"

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):  # noqa: ANN001
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=self.text))])


def _runtime():
    return types.SimpleNamespace(context={"_run_budget": object()})


def _long_messages() -> list:
    return [
        SystemMessage(content="稳定职责：先检索再回答。"),
        HumanMessage(content="第一轮：" + "回充失败，充电座前打转。" * 30, id="u-1"),
        AIMessage(
            content="先调用检索工具。",
            tool_calls=[
                {
                    "name": "rag_summarize",
                    "args": {"query": "回充失败"},
                    "id": "call-1",
                    "type": "tool_call",
                }
            ],
            id="a-1",
        ),
        ToolMessage(content="检索结果：" + "清理充电座周围障碍物。" * 40, tool_call_id="call-1", id="t-1"),
        AIMessage(content="建议一：" + "清理充电座并检查障碍物。" * 40, id="a-2"),
        HumanMessage(content="第二轮：" + "清理了还是不行。" * 30, id="u-2"),
        AIMessage(content="建议二：" + "检查回充指示灯和电极。" * 40, id="a-3"),
        AIMessage(content="最新回答：" + "请确认是否恢复正常。" * 20, id="a-4"),
    ]


class _CollectingTracer:
    def __init__(self):
        self.budget = None
        self.events: list[dict] = []

    def record_decision(self, *, middleware, decision, **fields):
        self.events.append({"middleware": middleware, "decision": decision, **fields})


def test_successful_compaction_preserves_system_user_and_tool_pairs():
    middleware = SummarizationMiddleware(
        _SummaryModel(),
        trigger=("messages", 3),
        keep=("messages", 1),
        max_attempts=2,
    )
    messages = _long_messages()
    before = middleware.token_counter(messages)
    result = middleware.before_model({"messages": messages}, _runtime())

    assert isinstance(result, dict)
    candidate = result["messages"]
    assert isinstance(candidate[0], RemoveMessage)
    assert candidate[0].id == REMOVE_ALL_MESSAGES
    compacted = candidate[1:]

    assert any(isinstance(item, SystemMessage) for item in compacted)
    assert {item.id for item in compacted if isinstance(item, HumanMessage)} == {"u-1", "u-2"}
    tool_ids = {item.tool_call_id for item in compacted if isinstance(item, ToolMessage)}
    for item in compacted:
        if isinstance(item, AIMessage) and item.tool_calls:
            for call in item.tool_calls:
                if call["id"] in tool_ids:
                    assert any(
                        isinstance(other, ToolMessage) and other.tool_call_id == call["id"]
                        for other in compacted
                    )
    assert any(
        isinstance(item, AIMessage)
        and (item.additional_kwargs or {}).get("lc_source") == "bounded_compaction"
        for item in compacted
    )
    assert middleware.token_counter(compacted) < before


def test_fallback_summary_preserves_history_and_records_typed_failure():
    tracer = _CollectingTracer()
    middleware = SummarizationMiddleware(
        _SummaryModel(text="Previous conversation was too long to summarize."),
        trigger=("messages", 3),
        keep=("messages", 1),
    )
    messages = _long_messages()
    with root_tracer_scope(tracer):
        result = middleware.before_model({"messages": messages}, _runtime())

    assert result is None
    assert [type(item).__name__ for item in messages] == [
        "SystemMessage",
        "HumanMessage",
        "AIMessage",
        "ToolMessage",
        "AIMessage",
        "HumanMessage",
        "AIMessage",
        "AIMessage",
    ]
    failure = [event for event in tracer.events if event["decision"] == "compression_failed"]
    assert failure and failure[-1]["reason"] == "fallback"
    assert failure[-1]["middleware"] == "SummarizationMiddleware"
    assert "messages" not in failure[-1]


def test_context_limit_estimate_raises_non_retryable_recoverable_error():
    tracer = _CollectingTracer()
    middleware = SummarizationMiddleware(
        _SummaryModel(),
        trigger=("messages", 3),
        keep=("messages", 1),
        context_limit=20,
    )
    with root_tracer_scope(tracer):
        with pytest.raises(ContextLimitError) as caught:
            middleware.before_model({"messages": _long_messages()}, _runtime())

    error = caught.value
    assert error.code == "context_limit"
    assert error.retryable is False
    assert error.recoverable is True
    decision = [event for event in tracer.events if event["decision"] == "context_limit"][-1]
    assert decision["recoverable"] is True
    assert decision["retryable"] is False
    assert decision["reason"] == "context_limit"


def test_provider_context_overflow_is_mapped_and_other_errors_are_not():
    middleware = SummarizationMiddleware(
        _SummaryModel(),
        trigger=("messages", 3),
        keep=("messages", 1),
        context_limit=100_000,
    )

    class _Request:
        messages = [HumanMessage(content="hi")]
        system_message = None
        tools = []

    class _ProviderError(Exception):
        code = "context_length_exceeded"
        body = {"error": {"code": "context_length_exceeded"}}

    def _overflow(_request):
        raise _ProviderError("provider says too long")

    with pytest.raises(ContextLimitError):
        middleware.wrap_model_call(_Request(), _overflow)

    def _other(_request):
        raise ValueError("not a context error")

    with pytest.raises(ValueError):
        middleware.wrap_model_call(_Request(), _other)


def test_product_error_boundary_keeps_code_and_recoverability():
    failure = as_turn_failure(ContextLimitError("too long"))
    assert isinstance(failure, ContextLimitFailure)
    assert failure.code == "context_limit"
    assert failure.retryable is False
    assert failure.recoverable is True
    assert failure_code(failure) == "context_limit"
    assert failure_retryable(failure) is False
    assert failure_recoverable(failure) is True
    assert "context_limit" in type(failure).__name__ or failure.user_message

    class _ProviderError(Exception):
        code = "context_length_exceeded"
        body = {"error": {"code": "context_length_exceeded"}}

    mapped = as_turn_failure(_ProviderError("maximum context length exceeded"))
    assert mapped.code == "context_limit"
    assert mapped.retryable is False
    assert mapped.recoverable is True


def test_p1_message_defaults_are_not_overwritten_by_shared_token_contract():
    scenario = Scenario(name="p1", description="p1")
    assert scenario.summarization_trigger == ("messages", 30)
    assert scenario.summarization_keep == ("messages", 12)
    assert SUMMARIZATION_DEFAULT_TRIGGER == ("tokens", 60_000)
    assert SUMMARIZATION_DEFAULT_KEEP == ("tokens", 12_000)

    execution = ExecutionSpec(model=_SummaryModel(), policies=None)
    built = pipeline.build_pipeline(scenario, execution=execution)
    summarization = [
        item for item in built if isinstance(item, SummarizationMiddleware)
    ][0]
    assert summarization.trigger == ("messages", 30)
    assert summarization.keep == ("messages", 12)
    # The model profile still supplies the hard cap; it does not rewrite P1 trigger.
    assert summarization.context_limit == 100_000
    assert summarization.capacity_source == "model_profile"


def test_shared_token_defaults_scale_with_capacity_and_policy_override_wins():
    scenario = Scenario(
        name="shared",
        description="shared",
        summarization_trigger=SUMMARIZATION_DEFAULT_TRIGGER,
        summarization_keep=SUMMARIZATION_DEFAULT_KEEP,
    )
    execution = ExecutionSpec(
        model=_SummaryModel(),
        policies=[{"name": "summarization", "args": {"context_limit": 10_000}}],
    )
    built = pipeline.build_pipeline(scenario, execution=execution)
    summarization = [item for item in built if isinstance(item, SummarizationMiddleware)][0]
    assert summarization.context_limit == 10_000
    assert summarization.capacity_source == "policy_override"
    assert summarization.trigger == ("tokens", 8_000)
    assert summarization.keep == ("tokens", 2_000)

    rows = {
        row["name"]: row
        for row in pipeline.effective_policies(scenario, execution=execution)
    }
    assert rows["summarization"]["args"]["context_limit"] == 10_000
    assert rows["summarization"]["source"] == "scenario_policy"


def test_tool_call_boundary_repair_keeps_incomplete_pair_before_cutoff():
    messages = [
        SystemMessage(content="system"),
        HumanMessage(content="u1" * 100, id="u1"),
        AIMessage(
            content="pending tool call",
            tool_calls=[
                {
                    "name": "rag_summarize",
                    "args": {"query": "x"},
                    "id": "pending-call",
                    "type": "tool_call",
                }
            ],
            id="pending-ai",
        ),
        HumanMessage(content="u2" * 100, id="u2"),
        AIMessage(content="answer", id="a2"),
    ]
    repaired = SummarizationMiddleware._repair_cutoff(messages, 4)
    assert repaired <= 2
    # The incomplete AI call stays at/after the cutoff so the recovery boundary
    # is never summarized away.
    assert repaired <= messages.index(messages[2])
