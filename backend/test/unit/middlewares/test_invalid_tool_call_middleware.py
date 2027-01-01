"""非法工具调用中间件测试：覆盖解析失败重试、重试耗尽显式失败、finish_reason 不一致负向案例与合法调用透传。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from copiaclaw.agents.middlewares import invalid_tool_call as invalid_tool_call_module
from copiaclaw.agents.middlewares.invalid_tool_call import InvalidToolCallError, InvalidToolCallMiddleware
from langchain.agents import create_agent
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import tool

pytestmark = pytest.mark.unit


def _request() -> ModelRequest:
    """构造携带运行身份与用户问题的模型请求。"""
    return ModelRequest(
        model=SimpleNamespace(),
        messages=[HumanMessage(content="北京银行的行长是谁现在？")],
        runtime=SimpleNamespace(context=SimpleNamespace(run_id="run-1", request_id="req-1")),
    )


def _invalid_response() -> ModelResponse:
    """构造本次 badcase 形态：先输出完成式文本，再携带无法解析 JSON 的 web_search 调用。"""
    return ModelResponse(
        result=[
            AIMessage(
                content=[
                    {
                        "type": "text",
                        "text": "我通过联网搜索为您核实当前行长人选。",
                    }
                ],
                invalid_tool_calls=[
                    {
                        "type": "invalid_tool_call",
                        "id": "call_bad",
                        "name": "web_search",
                        "args": (
                            '{"query": "北京银行 行长 现任": "北京银行 行长 现任 2025"}, "search_depth": "advanced"}'
                        ),
                        "error": "Failed to parse tool call arguments as JSON",
                    }
                ],
                response_metadata={"finish_reason": "tool_calls", "model_name": "deepseek"},
            )
        ]
    )


def _valid_response() -> ModelResponse:
    """构造直接给出诚实文本结果的正常模型响应。"""
    return ModelResponse(
        result=[
            AIMessage(
                content="未经联网检索，暂未确认当前行长。",
                response_metadata={"finish_reason": "stop"},
            )
        ]
    )


def _capture_events(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    """替换 LangGraph stream writer，收集中间件发出的可观测事件。"""
    events: list[dict] = []

    def fake_get_stream_writer():
        """返回只记录事件载荷的 writer。"""
        return events.append

    monkeypatch.setattr(invalid_tool_call_module, "get_stream_writer", fake_get_stream_writer)
    return events


@pytest.mark.asyncio
@pytest.mark.parametrize("use_async", [False, True])
async def test_retries_invalid_tool_call_then_returns_valid_response(
    monkeypatch: pytest.MonkeyPatch, use_async: bool
) -> None:
    """首次非法工具调用触发纠正重试，第二次合法响应直接返回且不再静默结束。"""
    events = _capture_events(monkeypatch)
    middleware = InvalidToolCallMiddleware(max_retries=2)
    requests: list[ModelRequest] = []

    def sync_handler(request: ModelRequest) -> ModelResponse:
        """记录请求并按序返回非法与合法响应。"""
        requests.append(request)
        return _invalid_response() if len(requests) == 1 else _valid_response()

    async def async_handler(request: ModelRequest) -> ModelResponse:
        """异步版本记录请求并按序返回非法与合法响应。"""
        return sync_handler(request)

    request = _request()
    if use_async:
        response = await middleware.awrap_model_call(request, async_handler)
    else:
        response = middleware.wrap_model_call(request, sync_handler)

    assert len(requests) == 2
    assert len(requests[1].messages) == 2
    retry_message = requests[1].messages[-1]
    assert isinstance(retry_message, HumanMessage)
    assert "web_search" in retry_message.content
    assert "Failed to parse tool call arguments as JSON" in retry_message.content
    assert "工具没有执行" in retry_message.content
    assert response.result[0].content == "未经联网检索，暂未确认当前行长。"
    assert len(events) == 1
    assert events[0]["type"] == "copiaclaw.invalid_tool_call"
    assert events[0]["status"] == "retrying"
    assert events[0]["attempt"] == 1
    assert events[0]["max_attempts"] == 3
    assert events[0]["run_id"] == "run-1"
    assert events[0]["request_id"] == "req-1"
    assert events[0]["issues"][0]["name"] == "web_search"
    assert events[0]["issues"][0]["type"] == "invalid_tool_call"


@pytest.mark.asyncio
async def test_exhausted_invalid_tool_call_raises_explicit_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """模型持续输出非法工具调用时，重试耗尽必须在正确原因上显式失败。"""
    events = _capture_events(monkeypatch)
    middleware = InvalidToolCallMiddleware(max_retries=1)
    calls = 0

    async def handler(_request: ModelRequest) -> ModelResponse:
        """始终返回非法工具调用响应。"""
        nonlocal calls
        calls += 1
        return _invalid_response()

    with pytest.raises(InvalidToolCallError) as exc_info:
        await middleware.awrap_model_call(_request(), handler)

    error = exc_info.value
    assert calls == 2
    assert error.error_type == "invalid_tool_call"
    assert error.attempts == 2
    assert "web_search" in str(error)
    assert "2 次" in str(error)
    assert error.issues[0]["error"] == "Failed to parse tool call arguments as JSON"
    assert [event["status"] for event in events] == ["retrying", "failed"]
    assert events[1]["attempt"] == 2
    assert events[1]["max_attempts"] == 2


@pytest.mark.asyncio
async def test_finish_reason_tool_calls_without_tool_calls_cannot_complete_silently(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """finish_reason 声称工具调用但有效 tool_calls 为空时，不得把前置文本当最终回答正常结束。"""
    events = _capture_events(monkeypatch)
    middleware = InvalidToolCallMiddleware(max_retries=0)
    calls = 0

    async def handler(_request: ModelRequest) -> ModelResponse:
        """返回 finish_reason=tool_calls 但无任何有效工具调用的响应。"""
        nonlocal calls
        calls += 1
        return ModelResponse(
            result=[
                AIMessage(
                    content="我通过联网搜索为您核实当前行长人选。",
                    tool_calls=[],
                    invalid_tool_calls=[],
                    response_metadata={"finish_reason": "tool_calls"},
                )
            ]
        )

    with pytest.raises(InvalidToolCallError) as exc_info:
        await middleware.awrap_model_call(_request(), handler)

    assert calls == 1
    assert exc_info.value.error_type == "invalid_tool_call"
    assert exc_info.value.issues[0]["type"] == "missing_tool_call"
    assert len(events) == 1
    assert events[0]["type"] == "copiaclaw.invalid_tool_call"
    assert events[0]["status"] == "failed"
    assert events[0]["attempt"] == 1
    assert events[0]["max_attempts"] == 1


@pytest.mark.asyncio
async def test_valid_tool_call_passes_without_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    """合法工具调用不触发重试、纠错消息或失败事件。"""
    events = _capture_events(monkeypatch)
    middleware = InvalidToolCallMiddleware(max_retries=2)
    calls = 0
    response = ModelResponse(
        result=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "type": "tool_call",
                        "id": "call_ok",
                        "name": "web_search",
                        "args": {"query": "北京银行 行长"},
                    }
                ],
                response_metadata={"finish_reason": "tool_calls"},
            )
        ]
    )

    async def handler(_request: ModelRequest) -> ModelResponse:
        """返回合法的 web_search 工具调用。"""
        nonlocal calls
        calls += 1
        return response

    result = await middleware.awrap_model_call(_request(), handler)

    assert result is response
    assert calls == 1
    assert events == []


def test_rejects_negative_max_retries() -> None:
    """负重试预算属于配置错误，初始化时必须显式拒绝。"""
    with pytest.raises(ValueError, match="max_retries"):
        InvalidToolCallMiddleware(max_retries=-1)


class _BoundFakeChatModel(FakeMessagesListChatModel):
    """支持工具绑定的假模型，按预设响应序列驱动真实 create_agent 图。"""

    def bind_tools(self, _tools, **_kwargs):
        """返回自身，保留预设响应序列。"""
        return self


@tool
def _web_search(query: str) -> str:
    """记录测试工具收到查询词。"""
    return f"searched:{query}"


@pytest.mark.asyncio
async def test_real_agent_graph_discards_invalid_attempt_and_returns_rewritten_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真实 create_agent 图在非法工具调用重试成功后，终态仅保留最后一次合法响应。"""
    events = _capture_events(monkeypatch)
    model = _BoundFakeChatModel(responses=[_invalid_response().result[0], _valid_response().result[0]])
    agent = create_agent(
        model=model,
        tools=[_web_search],
        middleware=[InvalidToolCallMiddleware(max_retries=1)],
        system_prompt="test",
    )

    result = await agent.ainvoke({"messages": [HumanMessage(content="北京银行的行长是谁现在？")]})

    assert [type(message).__name__ for message in result["messages"]] == ["HumanMessage", "AIMessage"]
    assert result["messages"][0].content == "北京银行的行长是谁现在？"
    assistant_messages = [message for message in result["messages"] if isinstance(message, AIMessage)]
    assert len(assistant_messages) == 1
    assert assistant_messages[0].content == "未经联网检索，暂未确认当前行长。"
    assert assistant_messages[0].invalid_tool_calls == []
    assert len(events) == 1
    assert events[0]["status"] == "retrying"


@pytest.mark.asyncio
async def test_real_agent_graph_propagates_exhausted_invalid_tool_call_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真实 create_agent 图在重试耗尽时必须抛出显式错误，而不是产出正常终态回答。"""
    _capture_events(monkeypatch)
    model = _BoundFakeChatModel(responses=[_invalid_response().result[0], _invalid_response().result[0]])
    agent = create_agent(
        model=model,
        tools=[_web_search],
        middleware=[InvalidToolCallMiddleware(max_retries=1)],
        system_prompt="test",
    )

    with pytest.raises(InvalidToolCallError) as exc_info:
        await agent.ainvoke({"messages": [HumanMessage(content="北京银行的行长是谁现在？")]})

    assert exc_info.value.error_type == "invalid_tool_call"
    assert exc_info.value.attempts == 2
