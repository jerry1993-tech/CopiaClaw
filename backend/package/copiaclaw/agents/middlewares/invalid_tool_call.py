"""模型非法工具调用校验中间件。

在模型调用边界拦截两类异常响应：工具调用参数无法解析的 ``invalid_tool_calls``，
以及声明了 ``finish_reason=tool_calls`` 却未产生任何有效工具调用的响应。
中间件在有界预算内要求模型重新生成，耗尽后抛出显式错误，禁止把同一条消息里的
前置文本当作最终回答静默完成 Run。
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import Any

from langchain.agents.middleware.types import AgentMiddleware, ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.config import get_stream_writer

from copiaclaw.utils.logging_config import logger

_TOOL_CALL_FINISH_REASONS = frozenset({"tool_calls", "function_call"})
_MAX_ARGS_PREVIEW_CHARS = 300


class InvalidToolCallError(RuntimeError):
    """模型在全部重试后仍输出非法工具调用，Run 必须以 invalid_tool_call 显式失败。"""

    error_type = "invalid_tool_call"

    def __init__(self, *, attempts: int, issues: list[dict[str, Any]]):
        """根据总尝试次数和非法调用明细生成面向服务的稳定错误。"""
        tool_names = sorted({str(issue.get("name") or "未知工具") for issue in issues})
        super().__init__(
            f"模型连续 {attempts} 次输出的工具调用参数无法解析或缺少有效工具调用（{'、'.join(tool_names)}），"
            "本轮未执行该工具，请重试。"
        )
        self.attempts = attempts
        self.issues = issues


class InvalidToolCallMiddleware(AgentMiddleware):
    """拦截非法工具调用响应，有限重试后显式失败并暴露可观测事件。"""

    def __init__(self, *, max_retries: int = 2):
        """初始化初始调用之外的最大重试次数。"""
        super().__init__()
        if max_retries < 0:
            raise ValueError("max_retries 不能为负数")
        self.max_retries = max_retries

    def wrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], ModelResponse],
    ) -> ModelResponse:
        """同步模型调用路径：校验响应并在非法工具调用时重试或抛错。"""
        for attempt in range(self.max_retries + 1):
            response = handler(request)
            next_request = self._next_request_or_raise(request, response, attempt)
            if next_request is None:
                return response
            request = next_request
        raise RuntimeError("InvalidToolCallMiddleware retry loop completed without returning")

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        """异步模型调用路径：校验响应并在非法工具调用时重试或抛错。"""
        for attempt in range(self.max_retries + 1):
            response = await handler(request)
            next_request = self._next_request_or_raise(request, response, attempt)
            if next_request is None:
                return response
            request = next_request
        raise RuntimeError("InvalidToolCallMiddleware retry loop completed without returning")

    def _next_request_or_raise(
        self,
        request: ModelRequest,
        response: ModelResponse,
        attempt: int,
    ) -> ModelRequest | None:
        """检查响应是否存在非法工具调用；合法返回 None，否则返回带纠正指令的重试请求或抛错。"""
        issues = _invalid_tool_call_issues(response)
        if not issues:
            return None

        attempt_number = attempt + 1
        max_attempts = self.max_retries + 1
        retrying = attempt < self.max_retries
        run_id, request_id = _runtime_identity(request)
        status = "retrying" if retrying else "failed"
        summary = _issues_summary(issues)
        event = {
            "type": "copiaclaw.invalid_tool_call",
            "status": status,
            "attempt": attempt_number,
            "max_attempts": max_attempts,
            "run_id": run_id,
            "request_id": request_id,
            "issues": issues,
        }

        if retrying:
            logger.warning(
                f"Invalid tool call detected, retrying model output: run={run_id} request={request_id} "
                f"attempt={attempt_number}/{max_attempts} {summary}"
            )
        else:
            logger.error(
                f"Invalid tool call retries exhausted: run={run_id} request={request_id} "
                f"attempt={attempt_number}/{max_attempts} {summary}"
            )
        _emit_invalid_tool_call_event(event)

        if not retrying:
            raise InvalidToolCallError(attempts=attempt_number, issues=issues)

        return request.override(messages=[*request.messages, HumanMessage(content=_build_retry_prompt(issues))])


def _invalid_tool_call_issues(response: Any) -> list[dict[str, Any]]:
    """提取响应中的非法工具调用明细；识别 invalid_tool_calls 与 finish_reason 不一致。"""
    result = getattr(response, "result", None)
    messages = result if isinstance(result, list) else [response]
    issues: list[dict[str, Any]] = []

    for message in messages:
        if not isinstance(message, AIMessage):
            continue
        tool_calls = list(message.tool_calls or [])
        invalid_calls = list(message.invalid_tool_calls or [])
        for invalid_call in invalid_calls:
            issues.append(_invalid_call_issue(invalid_call))
        if invalid_calls:
            continue
        finish_reason = (message.response_metadata or {}).get("finish_reason")
        if finish_reason in _TOOL_CALL_FINISH_REASONS and not tool_calls:
            issues.append(
                {
                    "id": None,
                    "name": "未知工具",
                    "error": f"finish_reason={finish_reason} 但未产生有效 tool_calls",
                    "args_preview": "",
                    "type": "missing_tool_call",
                }
            )
    return issues


def _invalid_call_issue(invalid_call: Any) -> dict[str, Any]:
    """把 LangChain InvalidToolCall 规整为 JSON 安全的有界审计明细。"""
    if isinstance(invalid_call, dict):
        name = invalid_call.get("name") or "未知工具"
        call_id = invalid_call.get("id")
        error = invalid_call.get("error") or "工具调用参数无法解析"
        raw_args = invalid_call.get("args")
    else:
        name = getattr(invalid_call, "name", None) or "未知工具"
        call_id = getattr(invalid_call, "id", None)
        error = getattr(invalid_call, "error", None) or "工具调用参数无法解析"
        raw_args = getattr(invalid_call, "args", None)
    return {
        "id": call_id,
        "name": name,
        "error": str(error),
        "args_preview": _args_preview(raw_args),
        "type": "invalid_tool_call",
    }


def _args_preview(raw_args: Any) -> str:
    """把原始参数转换为有界字符串预览，异常结构安全回退为字符串。"""
    if raw_args is None:
        return ""
    if isinstance(raw_args, str):
        text = raw_args
    else:
        try:
            text = json.dumps(raw_args, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            text = str(raw_args)
    return text[:_MAX_ARGS_PREVIEW_CHARS]


def _issues_summary(issues: list[dict[str, Any]]) -> str:
    """生成用于日志的单行问题摘要，包含工具名、错误和参数预览。"""
    parts = [
        f"{issue.get('name') or '未知工具'}: {issue.get('error') or 'invalid tool call'}"
        + (f" args={issue.get('args_preview')}" if issue.get("args_preview") else "")
        for issue in issues
    ]
    return "; ".join(parts)


def _build_retry_prompt(issues: list[dict[str, Any]]) -> str:
    """构造要求模型重新生成合法工具调用或诚实回答的纠正指令。"""
    details = "\n".join(
        f"- 工具 {issue.get('name') or '未知工具'}：{issue.get('error') or '参数无法解析'}"
        + (f"；原始参数预览：{issue.get('args_preview')}" if issue.get("args_preview") else "")
        for issue in issues
    )
    return (
        "上一次输出包含无法执行的工具调用，工具没有执行，不能视为已经完成检索或核实。\n"
        f"{details}\n"
        "请重新生成合规输出：\n"
        "1. 如果仍需调用工具，只输出一个合法 JSON 参数对象，字段必须符合工具定义，"
        "不要拼接多个候选查询或多余括号；\n"
        "2. 如果不需要或无法调用工具，直接用中文如实回答，并明确说明未完成工具检索。"
    )


def _runtime_identity(request: Any) -> tuple[str | None, str | None]:
    """从中间件请求上下文提取 run_id 与 request_id，缺失时返回 None。"""
    runtime = getattr(request, "runtime", None)
    context = getattr(runtime, "context", None)
    run_id = getattr(context, "run_id", None)
    request_id = getattr(context, "request_id", None)
    return (str(run_id) if run_id else None, str(request_id) if request_id else None)


def _emit_invalid_tool_call_event(event: dict[str, Any]) -> None:
    """向当前 LangGraph 流写入非法工具调用事件；不在流式执行上下文时静默跳过。"""
    try:
        writer = get_stream_writer()
    except RuntimeError:
        return
    writer(event)
