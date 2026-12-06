"""本地模拟 OpenAI 兼容 AI 供应商（仅限开发联调与 E2E，应用代码 app/ 严禁导入，#121 / #124）。

特性：
- 仅允许绑定回环地址 127.0.0.1；
- 实现 GET /v1/models 与 POST /v1/chat/completions（支持非流式、SSE 流式与 tool_calls）；
- 认证校验 Authorization: Bearer <任意非空虚构值>；
- 控制接口 POST /__mock/fail-next（429 / 500 / timeout）与 POST /__mock/reset；
- 支持 --capture <jsonl> 逐行记录收到的真实请求体，供外发白名单与脱敏断言消费。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import time
from collections import deque
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Literal
from uuid import uuid4

import uvicorn
from fastapi import FastAPI, Header, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

ALLOWED_LOOPBACK_HOST: Final[str] = "127.0.0.1"
_UUID_RE: Final[re.Pattern[str]] = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)


class FailNextRequest(BaseModel):
    """控制接口 POST /__mock/fail-next 入参。"""

    model_config = ConfigDict(extra="forbid")

    mode: Literal["429", "500", "timeout"] = Field(description="下一次故障模式：429 / 500 / timeout")
    count: int = Field(default=1, ge=1, le=20, description="连续触发次数")
    delay_seconds: float = Field(default=1.5, ge=0.0, le=30.0, description="timeout 模式休眠秒数")


@dataclass(slots=True)
class _QueuedFailure:
    mode: Literal["429", "500", "timeout"]
    delay_seconds: float


class MockAiProviderState:
    """本地模拟供应商运行时状态（独立实例，便于单测隔离）。"""

    def __init__(self, *, capture_path: Path | None = None) -> None:
        self.capture_path = capture_path
        self.failures: deque[_QueuedFailure] = deque()
        self.primary_429_seen: set[str] = set()
        self.request_count: int = 0

    def record_capture(self, body: Mapping[str, Any]) -> None:
        if self.capture_path is None:
            return
        self.capture_path.parent.mkdir(parents=True, exist_ok=True)
        with self.capture_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(dict(body), ensure_ascii=False) + "\n")

    def enqueue_failure(self, req: FailNextRequest) -> None:
        for _ in range(req.count):
            self.failures.append(_QueuedFailure(mode=req.mode, delay_seconds=req.delay_seconds))

    def pop_failure(self) -> _QueuedFailure | None:
        if self.failures:
            return self.failures.popleft()
        return None

    def reset(self) -> None:
        self.failures.clear()
        self.primary_429_seen.clear()
        self.request_count = 0


def _validate_bearer_auth(authorization: str | None) -> JSONResponse | None:
    if not authorization or not authorization.startswith("Bearer ") or not authorization[7:].strip():
        return JSONResponse(
            status_code=401,
            content={"error": {"message": "缺少有效的 Bearer 认证令牌", "type": "authentication_error"}},
        )
    return None


def _extract_last_user_text(messages: list[dict[str, Any]]) -> str:
    for msg in reversed(messages):
        if msg.get("role") == "user":
            content = msg.get("content")
            if isinstance(content, str):
                return content
            if isinstance(content, list):
                parts = [str(p.get("text") or "") for p in content if isinstance(p, Mapping)]
                return "".join(parts)
    return ""


def _extract_tool_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [m for m in messages if m.get("role") == "tool"]


def _find_structured_output_tool(tools: list[dict[str, Any]] | None) -> str | None:
    if not tools:
        return None
    for t in tools:
        fn = t.get("function") if isinstance(t, Mapping) else None
        if isinstance(fn, Mapping) and fn.get("name") == "final_result":
            return "final_result"
    return None


def _has_tool_named(tools: list[dict[str, Any]] | None, name: str) -> bool:
    if not tools:
        return False
    for t in tools:
        fn = t.get("function") if isinstance(t, Mapping) else None
        if isinstance(fn, Mapping) and fn.get("name") == name:
            return True
    return False


def _decide_response(
    state: MockAiProviderState,
    body: Mapping[str, Any],
) -> tuple[int, str | None, list[dict[str, Any]] | None]:
    """根据最后一条用户消息中的确定性标记与工具定义，决定状态码、回复文本或 tool_calls。"""
    messages = body.get("messages")
    msg_list: list[dict[str, Any]] = [m for m in messages if isinstance(m, dict)] if isinstance(messages, list) else []
    tools = body.get("tools")
    tool_list: list[dict[str, Any]] = [t for t in tools if isinstance(t, dict)] if isinstance(tools, list) else []

    user_text = _extract_last_user_text(msg_list)
    tool_results = _extract_tool_messages(msg_list)
    output_tool = _find_structured_output_tool(tool_list)

    # 1) 场景标记：主用429（同用户消息首次请求返回 429，第二次成功）
    if "【模拟:主用429】" in user_text:
        marker_key = f"429:{user_text}"
        if marker_key not in state.primary_429_seen:
            state.primary_429_seen.add(marker_key)
            return 429, None, None
        return 200, "已通过备用模型完成回答：主用限流切换正常。", None

    # 2) 页面 AI 结构化输出场景（Pydantic AI 通过 final_result 工具或 JSON 模式获取结构化结果）
    if "【模拟:筛选】" in user_text or (
        '"page_key": "users.employees"' in user_text and '"filter_schema"' in user_text
    ):
        payload = {
            "member_status": "active",
            "explanation": "已根据意图筛选正常在职员工，请核对后点击查询。",
            "unresolved": [],
        }
        if output_tool:
            return 200, None, [_make_tool_call(output_tool, payload)]
        return 200, json.dumps(payload, ensure_ascii=False), None

    if "【模拟:摘要】" in user_text or ('"record_count":' in user_text and '"stats":' in user_text):
        payload = {
            "summary_markdown": (
                "### 受限记录摘要\n\n当前可见范围内记录已按部门、岗位与状态汇总完毕，未包含任何个人敏感标识。"
            ),
        }
        if output_tool:
            return 200, None, [_make_tool_call(output_tool, payload)]
        return 200, json.dumps(payload, ensure_ascii=False), None

    if "【模拟:填表】" in user_text or (
        '"form_key": "announcements.edit"' in user_text and '"form_schema"' in user_text
    ):
        payload = {
            "title": "关于周五晚间系统例行维护的通知",
            "summary": "本周五 22:00 进行例行维护，请提前保存数据。",
            "level": "important",
            "all_members": True,
            "department_names": [],
            "role_names": [],
            "group_names": [],
            "pinned": False,
            "unresolved": [],
        }
        if output_tool:
            return 200, None, [_make_tool_call(output_tool, payload)]
        return 200, json.dumps(payload, ensure_ascii=False), None

    if "【模拟:写作】" in user_text or ('"mode":' in user_text and '"content_markdown":' in user_text):
        payload = {
            "content_markdown": (
                "## 系统维护通知\n\n各位同事好：\n\n系统将于本周五 22:00 进行例行维护，请提前保存正在编辑的工作内容。"
            ),
            "title_suggestion": "关于本周五系统例行维护的通知",
            "summary_suggestion": "本周五 22:00 系统例行维护，请提前保存工作。",
        }
        if output_tool:
            return 200, None, [_make_tool_call(output_tool, payload)]
        return 200, json.dumps(payload, ensure_ascii=False), None

    # 3) 场景标记：双草稿（单条回复同时提出 2 份 announcement_update_draft 写入调用）
    if "【模拟:双草稿】" in user_text:
        if tool_results:
            return 200, f"已处理全部 {len(tool_results)} 项草稿更新确认结果，请核对草稿列表。", None
        uuids = _UUID_RE.findall(user_text)
        if len(uuids) >= 2 and _has_tool_named(tool_list, "announcement_update_draft"):
            calls = [
                _make_tool_call(
                    "announcement_update_draft",
                    {
                        "announcement_id": uuids[0],
                        "expected_version": 1,
                        "title": "模拟更新草稿一",
                        "content_markdown": "这是模拟供应商提出的第一份草稿更新内容。",
                        "summary": "模拟摘要一",
                    },
                ),
                _make_tool_call(
                    "announcement_update_draft",
                    {
                        "announcement_id": uuids[1],
                        "expected_version": 1,
                        "title": "模拟更新草稿二",
                        "content_markdown": "这是模拟供应商提出的第二份草稿更新内容。",
                        "summary": "模拟摘要二",
                    },
                ),
            ]
            return 200, None, calls

    # 4) 默认确定性回复
    if tool_results:
        return 200, f"已完成工具查询并汇总结果（共 {len(tool_results)} 条工具返回）。", None
    return 200, f"【本地模拟回复】已收到您的问题：{user_text[:40]}", None


def _make_tool_call(name: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": f"call_{uuid4().hex[:16]}",
        "type": "function",
        "function": {
            "name": name,
            "arguments": json.dumps(dict(arguments), ensure_ascii=False),
        },
    }


def create_mock_ai_app(*, capture_path: Path | None = None) -> FastAPI:
    """构造本地模拟 OpenAI 兼容供应商 FastAPI 实例（供脚本运行及单元测试复用）。"""
    state = MockAiProviderState(capture_path=capture_path)
    mock_app = FastAPI(title="本地模拟 AI 供应商（仅开发与 E2E）")
    mock_app.state.mock_state = state

    @mock_app.post("/__mock/fail-next")
    async def configure_fail_next(payload: FailNextRequest) -> dict[str, Any]:
        state.enqueue_failure(payload)
        return {"ok": True, "queued": len(state.failures)}

    @mock_app.post("/__mock/reset")
    async def reset_mock() -> dict[str, Any]:
        state.reset()
        return {"ok": True}

    @mock_app.get("/v1/models")
    async def list_models(authorization: str | None = Header(default=None)) -> JSONResponse:
        auth_err = _validate_bearer_auth(authorization)
        if auth_err is not None:
            return auth_err
        return JSONResponse(
            {
                "object": "list",
                "data": [
                    {"id": "mock-chat", "object": "model", "owned_by": "mock-local"},
                    {"id": "mock-backup", "object": "model", "owned_by": "mock-local"},
                ],
            }
        )

    @mock_app.post("/v1/chat/completions", response_model=None)
    async def chat_completions(
        request: Request,
        authorization: str | None = Header(default=None),
    ) -> JSONResponse | StreamingResponse:
        auth_err = _validate_bearer_auth(authorization)
        if auth_err is not None:
            return auth_err

        body: dict[str, Any] = await request.json()
        state.request_count += 1
        state.record_capture(body)

        queued = state.pop_failure()
        if queued is not None:
            if queued.mode == "timeout":
                await asyncio.sleep(queued.delay_seconds)
                return JSONResponse(status_code=504, content={"error": {"message": "模拟上游超时"}})
            status_code = 429 if queued.mode == "429" else 500
            return JSONResponse(status_code=status_code, content={"error": {"message": f"模拟故障 HTTP {status_code}"}})

        status_code, reply_text, tool_calls = _decide_response(state, body)
        if status_code != 200:
            return JSONResponse(
                status_code=status_code,
                content={"error": {"message": f"模拟场景故障 HTTP {status_code}"}},
            )

        model_name = str(body.get("model") or "mock-chat")
        completion_id = f"chatcmpl-{uuid4().hex[:16]}"
        created_ts = int(time.time())
        is_stream = bool(body.get("stream", False))

        if not is_stream:
            message: dict[str, Any] = {"role": "assistant", "content": reply_text}
            finish_reason = "stop"
            if tool_calls:
                message["content"] = None
                message["tool_calls"] = tool_calls
                finish_reason = "tool_calls"
            return JSONResponse(
                {
                    "id": completion_id,
                    "object": "chat.completion",
                    "created": created_ts,
                    "model": model_name,
                    "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
                    "usage": {"prompt_tokens": 32, "completion_tokens": 16, "total_tokens": 48},
                }
            )

        async def _sse_gen() -> AsyncIterator[str]:
            if tool_calls:
                for idx, tc in enumerate(tool_calls):
                    chunk = {
                        "id": completion_id,
                        "object": "chat.completion.chunk",
                        "created": created_ts,
                        "model": model_name,
                        "choices": [
                            {
                                "index": 0,
                                "delta": {
                                    "role": "assistant" if idx == 0 else None,
                                    "tool_calls": [
                                        {
                                            "index": idx,
                                            "id": tc["id"],
                                            "type": "function",
                                            "function": tc["function"],
                                        }
                                    ],
                                },
                                "finish_reason": None,
                            }
                        ],
                    }
                    yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"
                end_chunk = {
                    "id": completion_id,
                    "object": "chat.completion.chunk",
                    "created": created_ts,
                    "model": model_name,
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                    "usage": {"prompt_tokens": 32, "completion_tokens": 16, "total_tokens": 48},
                }
                yield f"data: {json.dumps(end_chunk, ensure_ascii=False)}\n\n"
                yield "data: [DONE]\n\n"
                return

            text = reply_text or ""
            # 按小块流式吐出
            step = max(1, len(text) // 2) if text else 1
            for offset in range(0, len(text), step):
                piece = text[offset : offset + step]
                chunk = {
                    "id": completion_id,
                    "object": "chat.completion.chunk",
                    "created": created_ts,
                    "model": model_name,
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"role": "assistant", "content": piece} if offset == 0 else {"content": piece},
                            "finish_reason": None,
                        }
                    ],
                }
                yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"
            end_chunk = {
                "id": completion_id,
                "object": "chat.completion.chunk",
                "created": created_ts,
                "model": model_name,
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 32, "completion_tokens": 16, "total_tokens": 48},
            }
            yield f"data: {json.dumps(end_chunk, ensure_ascii=False)}\n\n"
            yield "data: [DONE]\n\n"

        return StreamingResponse(_sse_gen(), media_type="text/event-stream")

    return mock_app


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="本地模拟 OpenAI 兼容 AI 供应商（仅允许绑定 127.0.0.1）")
    parser.add_argument("--host", default=ALLOWED_LOOPBACK_HOST, help="监听地址（仅允许 127.0.0.1）")
    parser.add_argument("--port", type=int, default=18090, help="监听端口")
    parser.add_argument("--capture", type=Path, default=None, help="将收到的请求体追加写入的 JSONL 文件路径")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.host != ALLOWED_LOOPBACK_HOST:
        raise ValueError(f"本地模拟 AI 供应商仅允许绑定 {ALLOWED_LOOPBACK_HOST}，禁止绑定 {args.host!r}")
    app = create_mock_ai_app(capture_path=args.capture)
    uvicorn.run(app, host=ALLOWED_LOOPBACK_HOST, port=args.port, log_level="warning")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
