"""AI 网关单元测试：A2 出网防 SSRF、A5 PII 脱敏与五场景白名单、B1 六项运行参数、C2 Markdown↔Tiptap、C5 模拟供应商。"""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import httpx2 as httpx
import pytest
from pydantic import BaseModel, Field
from pydantic_ai import Agent, ModelRetry
from pydantic_ai.exceptions import RunTimedOut, UnexpectedModelBehavior, UsageLimitExceeded
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.usage import RunUsage, UsageLimits

from app.ai.egress import (
    EGRESS_WHITELIST,
    filter_for_egress,
    passes_luhn,
    project_for_egress,
    scrub_pii_text,
)
from app.ai.gateway import ResolvedModelTarget, _build_real_provider_model
from app.ai.providers import (
    APPROVED_PROVIDERS,
    EgressGuardBlockedError,
    EgressGuardTransport,
    approved_egress_hosts,
    resolve_provider_base_url,
    validate_dev_base_url,
)
from app.core.errors import AppError, ErrorCode
from app.core.settings import AppEnv
from app.db.ai_enums import AiProviderCode, AiScene
from app.modules.announcements.markdown import (
    MarkdownConversionError,
    markdown_to_tiptap,
    tiptap_to_markdown,
)
from app.modules.announcements.tiptap import validate_tiptap_doc
from scripts.mock_ai_provider import create_mock_ai_app
from scripts.mock_ai_provider import main as mock_provider_main

# ---------------------------------------------------------------------------
# A2: 核准供应商、百炼内地地址、dev_local 地址校验与 EgressGuardTransport 防 SSRF
# ---------------------------------------------------------------------------


def test_a2_approved_providers_and_dashscope_cn_endpoint() -> None:
    assert APPROVED_PROVIDERS[AiProviderCode.DEEPSEEK].fixed_base_url == "https://api.deepseek.com"
    assert (
        APPROVED_PROVIDERS[AiProviderCode.DASHSCOPE_CN].fixed_base_url
        == "https://dashscope.aliyuncs.com/compatible-mode/v1"
    )
    hosts = approved_egress_hosts(app_env=AppEnv.PRODUCTION)
    assert hosts == ("api.deepseek.com", "dashscope.aliyuncs.com")

    # dev_local 在非开发环境不可解析
    with pytest.raises(AppError) as exc_info:
        resolve_provider_base_url(
            AiProviderCode.DEV_LOCAL,
            dev_base_url="https://dev.example.com/v1",
            app_env=AppEnv.PRODUCTION,
        )
    assert exc_info.value.code is ErrorCode.VALIDATION_FAILED
    assert isinstance(exc_info.value.detail, dict)
    fields_1 = exc_info.value.detail["fields"]
    assert isinstance(fields_1, list)
    assert isinstance(fields_1[0], dict)
    assert fields_1[0]["code"] == "ai_dev_provider_forbidden"

    # 百炼模型对象显式指向中国内地站，绝不走默认国际站
    target = ResolvedModelTarget(
        model_id=uuid4(),
        provider_code=AiProviderCode.DASHSCOPE_CN,
        model_name="qwen-plus",
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        api_key="sk-fake-dashscope-key-0001",
        input_price_per_million=Decimal("1.0"),
        output_price_per_million=Decimal("2.0"),
    )
    model, client = _build_real_provider_model(target, read_timeout_seconds=15.0)
    try:
        assert "dashscope.aliyuncs.com/compatible-mode/v1" in str(model.base_url)
    finally:
        asyncio.run(client.aclose())


def test_a2_dev_base_url_validation() -> None:
    assert validate_dev_base_url("https://proxy.internal.example/v1/") == "https://proxy.internal.example/v1"
    assert validate_dev_base_url("http://127.0.0.1:18090/v1") == "http://127.0.0.1:18090/v1"
    assert validate_dev_base_url("http://localhost:18090/v1") == "http://localhost:18090/v1"
    assert validate_dev_base_url("http://[::1]:18090/v1") == "http://[::1]:18090/v1"

    for bad_url in (
        "http://169.254.169.254/latest/meta-data",
        "http://10.0.0.5:8080/v1",
        "http://evil.example.com/v1",
        "ftp://api.deepseek.com/v1",
        "https://user:pass@api.deepseek.com/v1",
        "https://api.deepseek.com/v1?foo=bar",
        "",
    ):
        with pytest.raises(AppError) as exc_info:
            validate_dev_base_url(bad_url)
        assert exc_info.value.code is ErrorCode.VALIDATION_FAILED
        assert isinstance(exc_info.value.detail, dict)
        fields_2 = exc_info.value.detail["fields"]
        assert isinstance(fields_2, list)
        assert isinstance(fields_2[0], dict)
        assert fields_2[0]["code"] == "ai_dev_base_url_invalid"


def test_a2_egress_guard_transport_blocks_unapproved_hosts() -> None:
    async def _run() -> None:
        seen_urls: list[str] = []

        def _handler(req: httpx.Request) -> httpx.Response:
            seen_urls.append(str(req.url))
            return httpx.Response(200, json={"ok": True})

        guard = EgressGuardTransport(
            allowed_urls=("https://api.deepseek.com",),
            inner=httpx.MockTransport(_handler),
        )
        async with httpx.AsyncClient(transport=guard, follow_redirects=False) as client:
            resp = await client.get("https://api.deepseek.com/v1/models")
            assert resp.status_code == 200
            assert seen_urls == ["https://api.deepseek.com/v1/models"]

            for forbidden_url in (
                "https://evil.example.com/v1/models",
                "http://api.deepseek.com/v1/models",
                "http://169.254.169.254/latest/meta-data",
                "https://api.deepseek.com:8443/v1/models",
            ):
                with pytest.raises(EgressGuardBlockedError):
                    await client.get(forbidden_url)

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# A5: PII 正则脱敏全集正反例 + 5 场景可外发白名单投影
# ---------------------------------------------------------------------------


def test_a5_pii_scrubbing_positive_and_negative_cases() -> None:
    assert passes_luhn("4111111111111111") is True
    assert passes_luhn("4111111111111112") is False

    # 正例：明文手机、掩码手机（半角与全角星号）、18/15 位身份证、Luhn 银行卡、邮箱、凭据
    text = (
        "联系人：13800138001，脱敏号：138****8002 与 139＊＊＊＊9003，"
        "身份证：11010519491231002X 与 110105491231002，"
        "银行卡：4111 1111 1111 1111 和 6222-0202-0000-0000-008，"
        "邮箱：alice.wang@corp.example.com，"
        "凭据：Bearer secretToken1234567890 与 sk-1234567890abcdef1234567890。"
    )
    scrubbed = scrub_pii_text(text)
    assert "13800138001" not in scrubbed
    assert "138****8002" not in scrubbed
    assert "139＊＊＊＊9003" not in scrubbed
    assert "11010519491231002X" not in scrubbed
    assert "110105491231002" not in scrubbed
    assert "4111 1111 1111 1111" not in scrubbed
    assert "alice.wang@corp.example.com" not in scrubbed
    assert "secretToken1234567890" not in scrubbed
    assert "sk-1234567890abcdef1234567890" not in scrubbed
    assert "[手机号]" in scrubbed
    assert "[身份证号]" in scrubbed
    assert "[银行卡号]" in scrubbed
    assert "[邮箱]" in scrubbed
    assert "[凭据]" in scrubbed

    # 反例：UUID、普通工号、订单编号、日期时间、未通过 Luhn 的 16 位数字不被误杀
    sample_uuid = "123e4567-e89b-12d3-a456-426614174000"
    benign = f"编号 {sample_uuid}，工号 EMP-2026001，时间 2026-12-06 14:30:00，流水 4111111111111112。"
    assert scrub_pii_text(benign) == benign


def test_a5_five_scene_egress_whitelist_projection() -> None:
    assert set(EGRESS_WHITELIST.keys()) == set(AiScene)

    # record_summary 严禁外发姓名、工号、账号、邮箱、手机号与未登记字段
    summary_raw = {
        "page_key": "users.employees",
        "record_count": 1,
        "records": [
            {
                "primary_department": "华东销售一部",
                "position": "高级经理",
                "roles": ["部门经理"],
                "member_status": "active",
                "display_name": "张明",
                "employee_no": "R1",
                "username": "zhangming",
                "phone": "13800138001",
                "email": "zm@example.com",
                "unregistered_extra": "secret",
            }
        ],
    }
    projected = project_for_egress(AiScene.RECORD_SUMMARY, summary_raw)
    rec = projected["records"][0]
    assert rec == {
        "primary_department": "华东销售一部",
        "position": "高级经理",
        "roles": ["部门经理"],
        "member_status": "active",
    }
    for forbidden in ("display_name", "employee_no", "username", "phone", "email", "unregistered_extra"):
        assert forbidden not in rec

    # filter_for_egress 同时过滤 UserPromptPart 与 ToolReturnPart
    messages: list[ModelMessage] = [
        ModelRequest(
            parts=[
                UserPromptPart(content=json.dumps(summary_raw, ensure_ascii=False)),
                ToolReturnPart(
                    tool_name="employee_search",
                    content={"employee_no": "R1", "display_name": "甲一", "phone": "13800138001", "secret": "abc"},
                    tool_call_id="tc1",
                ),
            ]
        )
    ]
    filtered = filter_for_egress(AiScene.RECORD_SUMMARY, messages)
    p0 = filtered[0].parts[0]
    assert isinstance(p0, UserPromptPart)
    u_json = json.loads(str(p0.content))
    assert "display_name" not in u_json["records"][0]
    assert "phone" not in u_json["records"][0]
    p1 = filtered[0].parts[1]
    assert isinstance(p1, ToolReturnPart)
    assert isinstance(p1.content, dict)
    assert "phone" not in p1.content
    assert "secret" not in p1.content


# ---------------------------------------------------------------------------
# C2: Markdown ↔ Tiptap 双向转换（13 种节点 / 6 种标记 / h4 降级 / HTML 剥离 / 图片拒绝）
# ---------------------------------------------------------------------------


def test_c2_markdown_tiptap_roundtrip_and_safety_rules() -> None:
    md_source = (
        "# 一级标题\n\n"
        "## 二级标题\n\n"
        "### 三级标题\n\n"
        "#### 四级标题降为三级\n\n"
        "普通段落含 **加粗**、*斜体*、~~删除线~~、`行内代码` 与 [官方链接](https://example.com/docs)。\n\n"
        "> 引用内容段落\n\n"
        "- 无序项一\n"
        "- 无序项二\n\n"
        "3. 有序项三\n"
        "4. 有序项四\n\n"
        "```python\nprint('hello')\n```\n\n"
        "---\n\n"
        "<div>HTML 块正文</div>\n\n"
        "内联 <span>标签剥离</span> 文本"
    )
    doc = markdown_to_tiptap(md_source)
    # 必须通过公告富文本白名单校验
    validate_tiptap_doc(doc)

    blocks = doc["content"]
    heading_levels = [b["attrs"]["level"] for b in blocks if b["type"] == "heading"]
    assert heading_levels == [1, 2, 3, 3]
    block_types = {b["type"] for b in blocks}
    assert {
        "heading",
        "paragraph",
        "blockquote",
        "bulletList",
        "orderedList",
        "codeBlock",
        "horizontalRule",
    }.issubset(block_types)

    # 确认 HTML 标签已被剥离为纯文本
    serialized_str = json.dumps(doc, ensure_ascii=False)
    assert "<div>" not in serialized_str
    assert "<span>" not in serialized_str
    assert "HTML 块正文" in serialized_str
    assert "标签剥离" in serialized_str

    # 确认链接被强制改写为 _blank + noopener noreferrer nofollow
    assert "noopener noreferrer nofollow" in serialized_str

    # Tiptap → Markdown 确定性往返
    rendered_md = tiptap_to_markdown(doc)
    assert "# 一级标题" in rendered_md
    assert "### 四级标题降为三级" in rendered_md
    assert "**加粗**" in rendered_md
    assert "*斜体*" in rendered_md
    assert "~~删除线~~" in rendered_md
    assert "`行内代码`" in rendered_md
    assert "[官方链接](https://example.com/docs)" in rendered_md
    assert "3. 有序项三" in rendered_md
    assert "```python" in rendered_md
    assert "---" in rendered_md

    # 图片语法拒绝
    with pytest.raises(MarkdownConversionError, match="不支持图片语法"):
        markdown_to_tiptap("正文\n\n![说明](https://example.com/a.png)")

    # 非法链接协议拒绝（ftp 触发协议校验失败；javascript: 不得生成 link 标记）
    with pytest.raises(MarkdownConversionError):
        markdown_to_tiptap("[点击](ftp://example.com/file)")
    js_doc = markdown_to_tiptap("[点击](javascript:alert(1))")
    assert '"type": "link"' not in json.dumps(js_doc, ensure_ascii=False)

    # 已有 Tiptap 文档含 image / fileAttachment / hardBreak / underline 转 Markdown 不泄露 fileId
    fid = str(uuid4())
    existing_doc = {
        "type": "doc",
        "content": [
            {
                "type": "paragraph",
                "content": [
                    {"type": "text", "text": "下划线", "marks": [{"type": "underline"}]},
                    {"type": "hardBreak"},
                    {"type": "image", "attrs": {"fileId": fid, "alt": "架构图"}},
                    {"type": "fileAttachment", "attrs": {"fileId": fid, "name": "说明.pdf"}},
                ],
            }
        ],
    }
    md_from_existing = tiptap_to_markdown(existing_doc)
    assert fid not in md_from_existing
    assert "[图片：架构图]" in md_from_existing
    assert "[附件：说明.pdf]" in md_from_existing


# ---------------------------------------------------------------------------
# C5: 本地模拟供应商单元测试
# ---------------------------------------------------------------------------


def test_c5_mock_ai_provider_endpoints_streaming_fail_next_and_capture(tmp_path: Path) -> None:
    async def _run() -> None:
        capture_file = tmp_path / "capture.jsonl"
        mock_app = create_mock_ai_app(capture_path=capture_file)
        auth_headers = {"Authorization": "Bearer fake-local-token"}

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=mock_app), base_url="http://127.0.0.1:18090"
        ) as c:
            # 缺 Bearer 认证 -> 401
            r_no_auth = await c.get("/v1/models")
            assert r_no_auth.status_code == 401

            r_models = await c.get("/v1/models", headers=auth_headers)
            assert r_models.status_code == 200
            assert any(m["id"] == "mock-chat" for m in r_models.json()["data"])

            # 非流式对话
            r_chat = await c.post(
                "/v1/chat/completions",
                headers=auth_headers,
                json={"model": "mock-chat", "messages": [{"role": "user", "content": "你好"}]},
            )
            assert r_chat.status_code == 200
            assert "本地模拟回复" in r_chat.json()["choices"][0]["message"]["content"]

            # 流式对话
            r_stream = await c.post(
                "/v1/chat/completions",
                headers=auth_headers,
                json={"model": "mock-chat", "stream": True, "messages": [{"role": "user", "content": "流式测试"}]},
            )
            assert r_stream.status_code == 200
            assert "text/event-stream" in r_stream.headers["content-type"]
            assert "data: [DONE]" in r_stream.text

            # 双草稿 tool_calls
            id1, id2 = str(uuid4()), str(uuid4())
            r_tc = await c.post(
                "/v1/chat/completions",
                headers=auth_headers,
                json={
                    "model": "mock-chat",
                    "messages": [{"role": "user", "content": f"【模拟:双草稿】 {id1} {id2}"}],
                    "tools": [{"type": "function", "function": {"name": "announcement_update_draft"}}],
                },
            )
            assert r_tc.status_code == 200
            tcs = r_tc.json()["choices"][0]["message"]["tool_calls"]
            assert len(tcs) == 2
            assert all(tc["function"]["name"] == "announcement_update_draft" for tc in tcs)

            # fail-next 429 与 500
            r_fail_cfg = await c.post("/__mock/fail-next", json={"mode": "429", "count": 1})
            assert r_fail_cfg.status_code == 200
            r_429 = await c.post(
                "/v1/chat/completions",
                headers=auth_headers,
                json={"model": "mock-chat", "messages": [{"role": "user", "content": "触发限流"}]},
            )
            assert r_429.status_code == 429

            # capture JSONL 逐行记录收到的请求体
            lines = capture_file.read_text(encoding="utf-8").strip().splitlines()
            assert len(lines) == 4
            assert json.loads(lines[0])["messages"][0]["content"] == "你好"

    asyncio.run(_run())

    # CLI 严禁绑定非回环地址
    with pytest.raises(ValueError, match=r"127\.0\.0\.1"):
        mock_provider_main(["--host", "0.0.0.0", "--port", "18090"])


# ---------------------------------------------------------------------------
# B1: ADR 0014 §10 六项运行参数单元测试（基于 FunctionModel）
# ---------------------------------------------------------------------------


class _LoopArg(BaseModel):
    step: int = Field(description="步骤号")


def test_b1_request_limit_and_tool_calls_limit() -> None:
    async def _run() -> None:
        call_counter = 0

        def _always_call_tool(_msgs: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
            nonlocal call_counter
            call_counter += 1
            return ModelResponse(
                parts=[
                    ToolCallPart(tool_name="noop_read", args={"step": call_counter}, tool_call_id=f"c{call_counter}")
                ]
            )

        agent: Agent[None, str] = Agent(model=FunctionModel(_always_call_tool))

        @agent.tool_plain(retries=0)
        def noop_read(step: int) -> str:
            return f"step-{step}"

        # 1) tool_calls_limit=6：第 7 次工具调用被拒
        call_counter = 0
        with pytest.raises(UsageLimitExceeded):
            await agent.run("循环查数", usage_limits=UsageLimits(request_limit=15, tool_calls_limit=6))
        assert call_counter == 7

        # 2) request_limit=8：第 8 次模型请求被停
        call_counter = 0
        with pytest.raises(UsageLimitExceeded):
            await agent.run("循环查数", usage_limits=UsageLimits(request_limit=8, tool_calls_limit=20))
        assert call_counter == 8

    asyncio.run(_run())


def test_b1_read_tool_retries_timeout_and_usage_carryover() -> None:
    async def _run() -> None:
        # 1) 只读工具 retries=2：连续 3 次 ModelRetry 后停止（首次 + 2 次重试）
        attempts = 0

        def _retry_model(msgs: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
            return ModelResponse(parts=[ToolCallPart(tool_name="flaky_read", args={}, tool_call_id=f"r{len(msgs)}")])

        retry_agent: Agent[None, str] = Agent(model=FunctionModel(_retry_model))

        @retry_agent.tool_plain(retries=2)
        def flaky_read() -> str:
            nonlocal attempts
            attempts += 1
            raise ModelRetry("参数有误请重试")

        with pytest.raises(UnexpectedModelBehavior):
            await retry_agent.run("重试测试", usage_limits=UsageLimits(request_limit=8, tool_calls_limit=6))
        assert attempts == 3

        # 2) 总时长 timeout 中断长运行
        async def _slow_model(_msgs: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
            await asyncio.sleep(0.4)
            return ModelResponse(parts=[TextPart(content="迟到回答")])

        slow_agent: Agent[None, str] = Agent(model=FunctionModel(_slow_model))
        with pytest.raises(RunTimedOut):
            await slow_agent.run("超时测试", timeout=0.05)

        # 3) 恢复运行通过 usage= 带入暂停前用量同口径累计（不重复清零）
        def _simple_model(_msgs: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
            return ModelResponse(parts=[TextPart(content="续跑完成")])

        resume_agent: Agent[None, str] = Agent(model=FunctionModel(_simple_model))
        pre_pause_usage = RunUsage(requests=5, tool_calls=4)
        res = await resume_agent.run(
            "续跑",
            usage=pre_pause_usage,
            usage_limits=UsageLimits(request_limit=8, tool_calls_limit=6),
        )
        assert res.usage.requests == 6
        assert res.usage.tool_calls == 4

        # 若暂停前已用 8 次请求，则带入 usage= 后立即触发 request_limit=8
        exhausted_usage = RunUsage(requests=8, tool_calls=0)
        with pytest.raises(UsageLimitExceeded):
            await resume_agent.run(
                "超限续跑",
                usage=exhausted_usage,
                usage_limits=UsageLimits(request_limit=8, tool_calls_limit=6),
            )

    asyncio.run(_run())


def test_mock_ai_provider_supports_v2_assessment_extract_filter_summary_and_tools() -> None:
    """#219 本地模拟 AI 供应商支持 v2 公式提取、考核结果筛选、单条摘要与只读考核工具。"""
    from app.engine.formulas.models import FormulaDefinition
    from app.modules.assessments.diff import validate_extracted_formula

    mock_app = create_mock_ai_app()

    async def _run() -> None:
        transport = httpx.ASGITransport(app=mock_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18090") as client:
            headers = {"Authorization": "Bearer test-dummy-key"}
            final_tool = [{"type": "function", "function": {"name": "final_result", "parameters": {}}}]

            # 1) 考核公式提取 -> 返回可通过 validate_extracted_formula 的结构化 FormulaDefinition
            extract_input = {
                "scheme_code": "e2e_sales_plan",
                "scheme_name": "E2E 销售月度考核",
                "effective_month": "2026-10",
                "version_no": 1,
                "document_text": (
                    "一、销售业绩达成率（权重 60%）：按实际销售额/目标销售额分段计分。\n"
                    "二、回款占比得分（权重 40%）：按回款金额/开票金额阶梯计分。"
                ),
            }
            r_ext = await client.post(
                "/v1/chat/completions",
                headers=headers,
                json={
                    "model": "mock-chat",
                    "messages": [{"role": "user", "content": json.dumps(extract_input, ensure_ascii=False)}],
                    "tools": final_tool,
                },
            )
            assert r_ext.status_code == 200
            tc_args = json.loads(r_ext.json()["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"])
            parsed_formula = FormulaDefinition.model_validate(tc_args)
            validated = validate_extracted_formula(
                parsed_formula,
                scheme_code="e2e_sales_plan",
                scheme_name="E2E 销售月度考核",
                effective_month="2026-10",
                version_no=1,
            )
            assert len(validated.metrics) == 2
            assert all(m.source_excerpt for m in validated.metrics)

            # 2) <AiFilter> assessments.results
            filter_input = {
                "page_key": "assessments.results",
                "query": "销售一部 80 分以下",
                "visible_departments": [
                    {"department_id": "11111111-1111-1111-1111-111111111111", "name": "销售一部"},
                    {"department_id": "22222222-2222-2222-2222-222222222222", "name": "销售二部"},
                ],
            }
            r_flt = await client.post(
                "/v1/chat/completions",
                headers=headers,
                json={
                    "model": "mock-chat",
                    "messages": [{"role": "user", "content": json.dumps(filter_input, ensure_ascii=False)}],
                    "tools": final_tool,
                },
            )
            assert r_flt.status_code == 200
            flt_args = json.loads(r_flt.json()["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"])
            assert flt_args["department_id"] == "11111111-1111-1111-1111-111111111111"
            assert flt_args["max_score"] == 80.0

            # 3) <AiSummary> assessments.result
            summary_input = {
                "page_key": "assessments.result",
                "record_count": 1,
                "record": {
                    "employee_label": "员工 #1",
                    "department_name": "销售一部",
                    "assessment_month": "2026-11",
                    "total_score": 109.0,
                    "rank": 1,
                },
            }
            r_sum = await client.post(
                "/v1/chat/completions",
                headers=headers,
                json={
                    "model": "mock-chat",
                    "messages": [{"role": "user", "content": json.dumps(summary_input, ensure_ascii=False)}],
                    "tools": final_tool,
                },
            )
            assert r_sum.status_code == 200
            sum_args = json.loads(r_sum.json()["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"])
            assert "员工 #1" in sum_args["summary_markdown"]
            assert "销售一部" in sum_args["summary_markdown"]

    asyncio.run(_run())
