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


class HoldNextRequest(BaseModel):
    """控制接口 POST /__mock/hold-next 入参（用于零竞态验证运行中强制公告拦截）。"""

    model_config = ConfigDict(extra="forbid")

    after_tool_results: int = Field(
        default=1, ge=0, le=10, description="当请求消息中工具返回条数达到该值时挂起等待放行"
    )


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
        self.hold_after_tool_results: int | None = None
        self.hold_event: asyncio.Event | None = None
        self.is_holding: bool = False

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

    def arm_hold(self, after_tool_results: int) -> None:
        self.hold_after_tool_results = after_tool_results
        self.hold_event = asyncio.Event()
        self.is_holding = False

    def release_hold(self) -> None:
        self.hold_after_tool_results = None
        self.is_holding = False
        if self.hold_event is not None:
            self.hold_event.set()

    def reset(self) -> None:
        self.failures.clear()
        self.primary_429_seen.clear()
        self.request_count = 0
        self.release_hold()
        self.hold_event = None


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


def _try_parse_json_dict(raw: str) -> dict[str, Any] | None:
    stripped = raw.strip()
    if not stripped.startswith("{"):
        return None
    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _build_mock_extracted_formula(payload: Mapping[str, Any]) -> dict[str, Any]:
    """根据考核方案脱敏外发载荷确定性构造合法的 FormulaDefinition 结构化 JSON（含原文摘录）。"""
    raw_code = str(payload.get("scheme_code") or "monthly_assessment").replace("-", "_")
    scheme_name = str(payload.get("scheme_name") or "月度考核方案")[:100]
    effective_month = str(payload.get("effective_month") or "2026-10")
    version_no = int(payload.get("version_no") or 1)
    doc_text = str(payload.get("document_text") or "")

    lines = [ln.strip() for ln in doc_text.splitlines() if ln.strip()]
    sales_line = next((ln for ln in lines if any(k in ln for k in ("销售", "业绩", "营收", "达成率"))), None)
    collection_line = next((ln for ln in lines if any(k in ln for k in ("回款", "收款", "开票", "占比"))), None)

    inputs: list[dict[str, Any]] = [
        {"column_name": "employee_no", "label": "员工工号", "data_type": "string", "required": True},
        {"column_name": "department_code", "label": "部门编码", "data_type": "string", "required": True},
        {
            "column_name": "sales_actual",
            "label": "实际销售额",
            "data_type": "float",
            "required": True,
            "min_value": 0.0,
        },
        {
            "column_name": "sales_target",
            "label": "目标销售额",
            "data_type": "float",
            "required": True,
            "min_value": 0.0,
        },
    ]

    sales_excerpt = (sales_line or (lines[0] if lines else f"{scheme_name} 销售业绩达成率条款"))[:500]
    metrics: list[dict[str, Any]] = [
        {
            "code": "sales_achievement",
            "name": "销售业绩达成率",
            "weight": 0.6 if collection_line is not None else 1.0,
            "input_columns": ["sales_actual", "sales_target"],
            "steps": [
                {
                    "op": "achievement_rate",
                    "actual_column": "sales_actual",
                    "target_column": "sales_target",
                    "direction": "higher_is_better",
                },
                {
                    "op": "piecewise_score",
                    "mode": "linear",
                    "bands": [
                        {"min_value": 0.0, "max_value": 0.8, "score": 0.0, "end_score": 60.0},
                        {"min_value": 0.8, "max_value": 1.0, "score": 60.0, "end_score": 100.0},
                        {
                            "min_value": 1.0,
                            "max_value": 1.2,
                            "include_max": True,
                            "score": 100.0,
                            "end_score": 120.0,
                        },
                        {"min_value": 1.2, "max_value": None, "include_min": False, "score": 120.0},
                    ],
                    "default_score": 0.0,
                },
                {"op": "cap_floor", "min_score": 0.0, "max_score": 120.0},
            ],
            "precision_scale": 2,
            "source_excerpt": sales_excerpt,
        }
    ]

    if collection_line is not None:
        inputs.extend(
            [
                {
                    "column_name": "collection_amount",
                    "label": "回款金额",
                    "data_type": "float",
                    "required": True,
                    "min_value": 0.0,
                },
                {
                    "column_name": "invoice_amount",
                    "label": "开票金额",
                    "data_type": "float",
                    "required": True,
                    "min_value": 0.0,
                },
            ]
        )
        metrics.append(
            {
                "code": "collection_ratio",
                "name": "回款占比得分",
                "weight": 0.4,
                "input_columns": ["collection_amount", "invoice_amount"],
                "steps": [
                    {
                        "op": "ratio",
                        "numerator_column": "collection_amount",
                        "denominator_column": "invoice_amount",
                    },
                    {
                        "op": "piecewise_score",
                        "mode": "step",
                        "bands": [
                            {"min_value": 0.95, "max_value": None, "score": 100.0},
                            {"min_value": 0.85, "max_value": 0.95, "score": 85.0},
                            {"min_value": 0.70, "max_value": 0.85, "score": 70.0},
                            {"min_value": None, "max_value": 0.70, "score": 50.0},
                        ],
                        "default_score": 50.0,
                    },
                ],
                "precision_scale": 2,
                "source_excerpt": collection_line[:500],
            }
        )

    return {
        "formula_code": raw_code,
        "version": version_no,
        "name": scheme_name,
        "effective_month": effective_month,
        "precision_scale": 2,
        "rounding_mode": "half_up",
        "inputs": inputs,
        "validation": {"key_column": "employee_no", "department_column": "department_code"},
        "metrics": metrics,
        "total_score": {
            "normalize_weights": False,
            "rank_method": "min",
            "tie_breaker_columns": ["employee_no"],
        },
    }


def _build_mock_assessment_filter_proposal(payload: Mapping[str, Any]) -> dict[str, Any]:
    """根据考核结果自然语言筛选外发载荷确定性构造结构化筛选建议。"""
    query_text = str(payload.get("query") or "")
    visible_depts = payload.get("visible_departments")
    dept_list = visible_depts if isinstance(visible_depts, list) else []

    proposal: dict[str, Any] = {
        "explanation": "已根据自然语言意图生成考核结果筛选条件，请核对后应用。",
        "unresolved": [],
    }
    matched_parts: list[str] = []

    for dept in dept_list:
        if isinstance(dept, Mapping):
            d_name = str(dept.get("name") or "").strip()
            d_id = str(dept.get("department_id") or "").strip()
            if d_name and d_id and d_name in query_text:
                proposal["department_id"] = d_id
                proposal["department_name"] = d_name
                matched_parts.append(f"固化部门「{d_name}」")
                break

    max_m = re.search(r"(\d+(?:\.\d+)?)\s*分?(?:以下|以内|及以下|低于)", query_text)
    if max_m is None:
        max_m = re.search(r"(?:低于|小于|不超过)\s*(\d+(?:\.\d+)?)\s*分?", query_text)
    if max_m:
        proposal["max_score"] = float(max_m.group(1))
        matched_parts.append(f"总分 ≤ {max_m.group(1)}")

    min_m = re.search(r"(\d+(?:\.\d+)?)\s*分?(?:以上|及以上|高于)", query_text)
    if min_m is None:
        min_m = re.search(r"(?:高于|大于|不低于)\s*(\d+(?:\.\d+)?)\s*分?", query_text)
    if min_m:
        proposal["min_score"] = float(min_m.group(1))
        matched_parts.append(f"总分 ≥ {min_m.group(1)}")

    month_m = re.search(r"\b(\d{4}-(?:0[1-9]|1[0-2]))\b", query_text)
    if month_m:
        proposal["assessment_month"] = month_m.group(1)
        matched_parts.append(f"月份 {month_m.group(1)}")

    if matched_parts:
        proposal["explanation"] = f"已解析筛选条件：{'、'.join(matched_parts)}，请核对后应用。"
    return proposal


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
    parsed_user_json = _try_parse_json_dict(user_text)

    # 1) 场景标记：主用429（同用户消息首次请求返回 429，第二次成功）
    if "【模拟:主用429】" in user_text:
        marker_key = f"429:{user_text}"
        if marker_key not in state.primary_429_seen:
            state.primary_429_seen.add(marker_key)
            return 429, None, None
        return 200, "已通过备用模型完成回答：主用限流切换正常。", None

    # 2a) v2 考核方案 AI 公式提取场景（AiScene.ASSESSMENT_EXTRACT）
    if parsed_user_json is not None and "document_text" in parsed_user_json and "scheme_code" in parsed_user_json:
        formula_payload = _build_mock_extracted_formula(parsed_user_json)
        if output_tool:
            return 200, None, [_make_tool_call(output_tool, formula_payload)]
        return 200, json.dumps(formula_payload, ensure_ascii=False), None

    # 2b) v2 考核结果自然语言筛选场景（assessments.results）
    if parsed_user_json is not None and parsed_user_json.get("page_key") == "assessments.results":
        filter_payload = _build_mock_assessment_filter_proposal(parsed_user_json)
        if output_tool:
            return 200, None, [_make_tool_call(output_tool, filter_payload)]
        return 200, json.dumps(filter_payload, ensure_ascii=False), None

    # 2c) v2 单条考核结果受限摘要场景（assessments.result，严格匿名化）
    if parsed_user_json is not None and parsed_user_json.get("page_key") == "assessments.result":
        rec = parsed_user_json.get("record")
        rec_map = rec if isinstance(rec, Mapping) else {}
        emp_label = str(rec_map.get("employee_label") or "员工 #1")
        dept_name = str(rec_map.get("department_name") or "所属部门")
        month_str = str(rec_map.get("assessment_month") or "")
        total_score = rec_map.get("total_score")
        rank = rec_map.get("rank")
        summary_payload = {
            "summary_markdown": (
                f"### 单条考核结果受限解读（{emp_label}）\n\n"
                f"- **归属固化部门**：{dept_name}\n"
                f"- **考核月份**：{month_str}\n"
                f"- **综合总分**：{total_score} 分（批次排名第 {rank}）\n"
                "- **隐私保护**：本摘要仅基于匿名序号与分项计算过程生成，未外发工号、姓名与手机号。"
            )
        }
        if output_tool:
            return 200, None, [_make_tool_call(output_tool, summary_payload)]
        return 200, json.dumps(summary_payload, ensure_ascii=False), None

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

    # 3b) 场景标记：单草稿（提出 1 份 announcement_update_draft 写入调用，供并发冲突/切租户验收）
    if "【模拟:单草稿】" in user_text:
        if tool_results:
            return 200, f"已处理单草稿确认结果（共 {len(tool_results)} 项）。", None
        uuids = _UUID_RE.findall(user_text)
        if len(uuids) >= 1 and _has_tool_named(tool_list, "announcement_update_draft"):
            return (
                200,
                None,
                [
                    _make_tool_call(
                        "announcement_update_draft",
                        {
                            "announcement_id": uuids[0],
                            "expected_version": 1,
                            "title": "模拟更新单草稿",
                            "content_markdown": "这是模拟供应商提出的单份草稿更新内容。",
                            "summary": "模拟单草稿摘要",
                        },
                    )
                ],
            )

    # 3c) 场景标记：查员工（调用 employee_search 只读工具并汇总可见员工姓名/工号，供黄金样表四出口验收）
    if "【模拟:查员工】" in user_text:
        if not tool_results and _has_tool_named(tool_list, "employee_search"):
            return 200, None, [_make_tool_call("employee_search", {"page_size": 20})]
        if tool_results:
            raw_content = str(tool_results[-1].get("content") or "")
            try:
                parsed = json.loads(raw_content)
                items = parsed.get("items") if isinstance(parsed, dict) else None
                if isinstance(items, list):
                    names = [
                        str(it.get("display_name") or it.get("employee_no") or "")
                        for it in items
                        if isinstance(it, dict)
                    ]
                    joined = "、".join(n for n in names if n) or "无"
                    return 200, f"共查询到 {len(items)} 名可见员工：{joined}。", None
            except Exception:
                pass
            return 200, f"已完成员工查询（共 {len(tool_results)} 条工具返回）。", None

    # 3d) 场景标记：查详情（按 UUID 调用 employee_get 只读工具）
    if "【模拟:查详情】" in user_text:
        uuids = _UUID_RE.findall(user_text)
        if not tool_results and uuids and _has_tool_named(tool_list, "employee_get"):
            return 200, None, [_make_tool_call("employee_get", {"employee_id": uuids[0]})]
        if tool_results:
            raw_content = str(tool_results[-1].get("content") or "")
            return 200, f"员工详情查询结果：{raw_content[:200]}", None

    # 3e) 场景标记：两步查员工（连续两次调用 employee_search，配合 /__mock/hold-next 验运行中强制公告拦截）
    if "【模拟:两步查员工】" in user_text:
        if len(tool_results) < 2 and _has_tool_named(tool_list, "employee_search"):
            return 200, None, [_make_tool_call("employee_search", {"page_size": 10})]
        return 200, f"已完成两步查询（共 {len(tool_results)} 次工具调用）。", None

    # 3f) 场景标记：v2 考核结果摘要与指标解释只读工具
    if "【模拟:考核摘要】" in user_text:
        if not tool_results and _has_tool_named(tool_list, "assessment_results_summary"):
            return 200, None, [_make_tool_call("assessment_results_summary", {})]
        if tool_results:
            raw_content = str(tool_results[-1].get("content") or "")
            parsed = _try_parse_json_dict(raw_content)
            if parsed is not None:
                return (
                    200,
                    (
                        f"已查询 {parsed.get('scheme_name', '考核方案')}（{parsed.get('assessment_month', '')}）："
                        f"当前可见参评 {parsed.get('participant_count', 0)} 人，"
                        f"平均分 {parsed.get('average_score', 0)} 分（已按匿名序号脱敏）。"
                    ),
                    None,
                )
            return 200, f"已完成考核结果摘要查询（共 {len(tool_results)} 条工具返回）。", None

    if "【模拟:指标解释】" in user_text:
        if not tool_results and _has_tool_named(tool_list, "assessment_indicator_explain"):
            return 200, None, [_make_tool_call("assessment_indicator_explain", {"indicator": "sales_achievement"})]
        if tool_results:
            raw_content = str(tool_results[-1].get("content") or "")
            parsed = _try_parse_json_dict(raw_content)
            if parsed is not None:
                return (
                    200,
                    (
                        f"指标「{parsed.get('metric_name', '销售业绩达成率')}」权重为 "
                        f"{parsed.get('weight', '')}，依据方案原文进行分段计分。"
                    ),
                    None,
                )
            return 200, f"已完成指标解释查询（共 {len(tool_results)} 条工具返回）。", None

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

    @mock_app.post("/__mock/hold-next")
    async def configure_hold_next(payload: HoldNextRequest) -> dict[str, Any]:
        state.arm_hold(payload.after_tool_results)
        return {"ok": True, "after_tool_results": payload.after_tool_results}

    @mock_app.post("/__mock/release-hold")
    async def release_hold() -> dict[str, Any]:
        state.release_hold()
        return {"ok": True}

    @mock_app.get("/__mock/status")
    async def mock_status() -> dict[str, Any]:
        return {
            "status": "ok",
            "request_count": state.request_count,
            "queued_failures": len(state.failures),
            "is_holding": state.is_holding,
        }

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

        raw_msgs = body.get("messages")
        tool_msg_count = (
            sum(1 for m in raw_msgs if isinstance(m, dict) and m.get("role") == "tool")
            if isinstance(raw_msgs, list)
            else 0
        )
        if (
            state.hold_after_tool_results is not None
            and state.hold_event is not None
            and tool_msg_count >= state.hold_after_tool_results
        ):
            hold_ev = state.hold_event
            state.hold_after_tool_results = None
            state.is_holding = True
            try:
                await asyncio.wait_for(hold_ev.wait(), timeout=30.0)
            except TimeoutError:
                pass
            finally:
                state.is_holding = False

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
