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


def _build_ops_from_nl_hints_fragments(fragments: list[dict[str, Any]]) -> list[dict[str, Any]] | None:
    """当请求携带 nl_plan_hints 受控代号片段时，按批准代号（D/N/F/M/V）构造合法多步提案。"""
    hints = next((f for f in fragments if f.get("source") == "nl_plan_hints"), None)
    catalog = next((f for f in fragments if f.get("source") == "catalog"), None)
    if not isinstance(hints, dict) or not isinstance(catalog, dict):
        return None
    raw_nodes = catalog.get("nodes")
    node_keys = list(raw_nodes.keys()) if isinstance(raw_nodes, dict) else []
    existing_nums = [int(k[1:]) for k in node_keys if isinstance(k, str) and k.startswith("N") and k[1:].isdigit()]
    next_n = max(existing_nums, default=0) + 1

    def alloc() -> str:
        nonlocal next_n
        code = f"N{next_n}"
        next_n += 1
        return code

    ops: list[dict[str, Any]] = []
    datasets = catalog.get("datasets") or []
    if not datasets:
        return None
    d1 = datasets[0]
    if d1.get("roots"):
        cur = str(d1["roots"][0])
    else:
        cur = alloc()
        ops.append({"op": "add_node", "node": cur, "config": {"type": "dataset", "dataset": "D1"}})

    if join_hint := hints.get("join"):
        right_ds_code = str(join_hint["right_key"]).split(".", 1)[0]
        right_ds = next(ds for ds in datasets if ds.get("code") == right_ds_code)
        j_id = alloc()
        ops.append(
            {
                "op": "add_node",
                "node": j_id,
                "config": {
                    "type": "join",
                    "left_key": join_hint["left_key"],
                    "right_key": join_hint["right_key"],
                    "how": join_hint["how"],
                },
            }
        )
        ops.append({"op": "add_edge", "source": cur, "target": j_id, "target_port": "left"})
        ops.append({"op": "add_edge", "source": str(right_ds["roots"][0]), "target": j_id, "target_port": "right"})
        cur = j_id

    def _emit_filters(upstream: str) -> str:
        filters = hints.get("filters") or []
        if not filters:
            return upstream
        if hints.get("filter_combine") == "union" and len(filters) >= 2:
            branch_nodes: list[str] = []
            for flt in filters:
                nid = alloc()
                cfg: dict[str, Any] = {
                    "type": "filter",
                    "column": flt["column"],
                    "op": flt["op"],
                    "value_code": flt["value_code"],
                }
                ops.append({"op": "add_node", "node": nid, "config": cfg})
                ops.append({"op": "add_edge", "source": upstream, "target": nid})
                branch_nodes.append(nid)
            u_id = alloc()
            ops.append({"op": "add_node", "node": u_id, "config": {"type": "union"}})
            for idx, b_id in enumerate(branch_nodes):
                ops.append({"op": "add_edge", "source": b_id, "target": u_id, "target_port": "main", "ordinal": idx})
            return u_id
        head = upstream
        for flt in filters:
            nid = alloc()
            cfg = {"type": "filter", "column": flt["column"], "op": flt["op"], "value_code": flt["value_code"]}
            ops.append({"op": "add_node", "node": nid, "config": cfg})
            ops.append({"op": "add_edge", "source": head, "target": nid})
            head = nid
        return head

    def _emit_dedup(upstream: str) -> str:
        dedup_keys = hints.get("dedup_keys") or []
        if not dedup_keys:
            return upstream
        d_id = alloc()
        ops.append(
            {
                "op": "add_node",
                "node": d_id,
                "config": {
                    "type": "deduplicate",
                    "keys": dedup_keys,
                    "order_by": hints.get("dedup_order_by") or dedup_keys[0],
                    "descending": bool(hints.get("dedup_descending", False)),
                },
            }
        )
        ops.append({"op": "add_edge", "source": upstream, "target": d_id})
        return d_id

    if hints.get("dedup_before_filter"):
        cur = _emit_dedup(cur)
        cur = _emit_filters(cur)
    else:
        cur = _emit_filters(cur)
        cur = _emit_dedup(cur)

    if hints.get("agg_op"):
        a_id = alloc()
        agg_cfg: dict[str, Any] = {
            "type": "aggregate",
            "groups": hints.get("group_by") or [],
            "operation": hints["agg_op"],
        }
        if hints.get("measure"):
            agg_cfg["column"] = hints["measure"]
        ops.append({"op": "add_node", "node": a_id, "config": agg_cfg})
        ops.append({"op": "add_edge", "source": cur, "target": a_id})
        cur = a_id

    if hints.get("sort_descending") is not None:
        s_id = alloc()
        ops.append(
            {
                "op": "add_node",
                "node": s_id,
                "config": {"type": "sort", "column": "M1", "descending": bool(hints["sort_descending"])},
            }
        )
        ops.append({"op": "add_edge", "source": cur, "target": s_id})
        cur = s_id
    return ops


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

    if user_text.startswith('[{"source":"autonomous_context",'):
        fragments = json.loads(user_text)
        req_ctx = fragments[0] if isinstance(fragments, list) and fragments and isinstance(fragments[0], dict) else {}
        requested_action = req_ctx.get("requested_action")
        mode = str(req_ctx.get("mode") or "autonomous")
        raw_sources = req_ctx.get("sources")
        sources: list[Any] = raw_sources if isinstance(raw_sources, list) else []
        raw_steps = req_ctx.get("completed_steps")
        completed_steps: list[Any] = raw_steps if isinstance(raw_steps, list) else []
        first_src: dict[str, Any] = sources[0] if sources and isinstance(sources[0], dict) else {}
        src_node_code = str(first_src.get("root") or "") or None
        raw_cols_obj = first_src.get("columns")
        raw_cols: dict[str, Any] = raw_cols_obj if isinstance(raw_cols_obj, dict) else {}
        key_dims = [str(k) for k, role in raw_cols.items() if role == "key_dimension"]
        dims = [str(k) for k, role in raw_cols.items() if role in ("dimension", "key_dimension", "time_dimension")]
        measures = [str(k) for k, role in raw_cols.items() if role == "measure"]
        protected = bool(req_ctx.get("protected", False))
        hinted_dims = [str(d) for d in (req_ctx.get("hinted_dimensions") or []) if isinstance(d, str)]
        hinted_measures = [str(m) for m in (req_ctx.get("hinted_measures") or []) if isinstance(m, str)]
        hinted_dedup = [str(d) for d in (req_ctx.get("hinted_dedup_fields") or []) if isinstance(d, str)]
        hinted_agg_op = req_ctx.get("hinted_agg_op")
        hinted_filter = req_ctx.get("hinted_filter") if isinstance(req_ctx.get("hinted_filter"), dict) else None

        if mode == "proactive_insight":
            decision_payload: dict[str, Any] = {
                "action_kind": "profile_schema",
                "source_node": src_node_code,
                "rationale": f"核准模型完成画布主动结构巡检，共识别 {len(dims)} 个维度与 {len(measures)} 个度量。",
                "proposed_findings": [
                    {
                        "category": "hypothesis",
                        "title": "各业务维度之间可能存在显著指标分化",
                        "detail": "基于当前可见受控结构提出初步假设，建议在工作副本汇总并执行节点后核实。",
                        "confidence": "medium",
                    },
                    {
                        "category": "recommendation",
                        "title": "建议优先对核心维度构建受控汇总与异常监测分支",
                        "detail": "先在独立工作副本构建汇总节点，核查口径后再写入个人草稿执行计算。",
                        "confidence": "high",
                    },
                ],
            }
        elif isinstance(requested_action, str) and requested_action:
            decision_payload = {
                "action_kind": requested_action,
                "source_node": req_ctx.get("requested_source_node") or src_node_code,
                "source_port": req_ctx.get("requested_source_port"),
                "rationale": f"核准模型已按显式请求执行「{requested_action}」步骤并保留受权字段边界。",
                "proposed_findings": [],
            }
            if requested_action == "add_filter":
                if hinted_filter:
                    decision_payload["filter_column"] = hinted_filter.get("field")
                    decision_payload["filter_op"] = hinted_filter.get("op")
                    decision_payload["filter_value_code"] = hinted_filter.get("value_code")
                elif measures:
                    decision_payload["filter_column"] = measures[0]
                    decision_payload["filter_op"] = "ge"
                    decision_payload["filter_number_value"] = 0
            elif requested_action == "add_deduplicate" and (hinted_dedup or key_dims or dims):
                dedup_col = (hinted_dedup or key_dims or dims)[0]
                decision_payload["dedup_keys"] = [dedup_col]
                decision_payload["dedup_order_by"] = dedup_col
                decision_payload["dedup_descending"] = False
        else:
            done_actions = {str(s.get("action_kind") or "") for s in completed_steps if isinstance(s, dict)}
            dedup_candidates = hinted_dedup or key_dims
            if not protected and dedup_candidates and "add_deduplicate" not in done_actions:
                dedup_col = dedup_candidates[0]
                decision_payload = {
                    "action_kind": "add_deduplicate",
                    "source_node": src_node_code,
                    "dedup_keys": [dedup_col],
                    "dedup_order_by": dedup_col,
                    "dedup_descending": False,
                    "rationale": f"检测到主键编号列 {dedup_col}，先按 {dedup_col} 去重以避免重复记录扭曲均值。",
                    "proposed_findings": [],
                }
            elif "add_summary" not in done_actions and (dims or measures):
                chosen_dim = hinted_dims[0] if hinted_dims else (dims[0] if dims else None)
                chosen_measure = hinted_measures[0] if hinted_measures else (measures[0] if measures else None)
                agg_op = (
                    "distinct_person" if protected else (hinted_agg_op if isinstance(hinted_agg_op, str) else "sum")
                )
                decision_payload = {
                    "action_kind": "add_summary",
                    "source_node": src_node_code,
                    "group_by": [chosen_dim] if chosen_dim else [],
                    "measure_columns": [] if protected else ([chosen_measure] if chosen_measure else []),
                    "agg_op": agg_op,
                    "rationale": "核准模型根据当前受控意图与字段代号结构构建分组汇总基线。",
                    "proposed_findings": [],
                }
            elif (
                not protected
                and "add_filter" not in done_actions
                and isinstance(req_ctx.get("execution_evidence"), list)
                and any(
                    isinstance(ev, dict) and ev.get("node_kind") == "aggregate" and ev.get("groups")
                    for ev in req_ctx.get("execution_evidence") or ()
                )
                and dims
            ):
                agg_ev = next(
                    ev
                    for ev in req_ctx.get("execution_evidence") or ()
                    if isinstance(ev, dict) and ev.get("node_kind") == "aggregate" and ev.get("groups")
                )
                first_grp = agg_ev["groups"][0]
                kv = first_grp.get("key_values") if isinstance(first_grp, dict) else {}
                target_col = next((c for c in dims if isinstance(kv, dict) and c in kv), dims[0])
                ranked: list[tuple[float, str]] = []
                for grp in agg_ev["groups"]:
                    if not isinstance(grp, dict):
                        continue
                    g_kv = grp.get("key_values") or {}
                    g_m = grp.get("metrics") or {}
                    if target_col in g_kv and g_m:
                        ranked.append((float(next(iter(g_m.values()))), str(g_kv[target_col])))
                if len(ranked) >= 2:
                    ranked.sort(key=lambda pair: pair[0])
                    low_val, low_code = ranked[0]
                    decision_payload = {
                        "action_kind": "add_filter",
                        "source_node": src_node_code,
                        "filter_column": target_col,
                        "filter_op": "eq",
                        "filter_value_code": low_code,
                        "rationale": (
                            f"依据上一步实测中间汇总，{target_col}={low_code} 对应均值最低（{low_val:.2f}），"
                            "动态构建该分组下钻筛选分支。"
                        ),
                        "proposed_findings": [],
                    }
                else:
                    decision_payload = {
                        "action_kind": "complete",
                        "rationale": "核准模型判定当前工作副本分析分支已完整覆盖探索目标，结束本轮探索。",
                        "proposed_findings": [],
                    }
            elif not protected and "add_anomaly_check" not in done_actions and measures:
                chosen_measure = hinted_measures[0] if hinted_measures else measures[0]
                decision_payload = {
                    "action_kind": "add_anomaly_check",
                    "measure_columns": [chosen_measure],
                    "rationale": f"基于前置汇总结构对 {chosen_measure} 追加异常分位监测节点。",
                    "proposed_findings": [],
                }
            else:
                decision_payload = {
                    "action_kind": "complete",
                    "rationale": "核准模型判定当前工作副本分析分支已完整覆盖探索目标，结束本轮探索。",
                    "proposed_findings": [
                        {
                            "category": "recommendation",
                            "title": "请复核工作副本节点配置并写入个人草稿执行验收",
                            "detail": "当前步骤均已通过核准模型结构化决策落入工作副本，正式画布未被修改。",
                            "confidence": "high",
                        }
                    ],
                }
        if output_tool:
            return 200, None, [_make_tool_call(output_tool, decision_payload)]
        return 200, json.dumps(decision_payload, ensure_ascii=False), None

    if user_text.startswith('[{"source":"intent","intent":'):
        intent = json.loads(user_text)[0]["intent"]
        for kind in ("python", "sql", "formula"):
            tool = f"analysis_draft_{kind}"
            if not _has_tool_named(tool_list, tool):
                continue
            context = json.loads(user_text)[1]
            measure = next((k for k, t in context["columns"].items() if t == "number"), None)
            codes = {
                "sql_count": "SELECT F1, count(*) FROM dataset GROUP BY F1",
                "sql_avg": f"SELECT avg({measure}) FROM dataset",
                "python_double": f'def compute(df): return df.with_columns((pl.col("{measure}") * 2).alias("result"))',
                "python_mean": f'def compute(df): return {{"result": df["{measure}"].mean()}}',
                "formula_double": f"{measure} * 2",
                "formula_null": f"coalesce({measure}, 0)",
                "formula_year": "year(F1)",
                "formula_length": "length(F1)",
            }
            return 200, None, [_make_tool_call(tool, {"code": codes[intent]})]
        if _has_tool_named(tool_list, "analysis_propose"):
            fragments = json.loads(user_text)
            if isinstance(fragments, list):
                nl_ops = _build_ops_from_nl_hints_fragments([f for f in fragments if isinstance(f, dict)])
                if nl_ops is not None:
                    return 200, None, [_make_tool_call("analysis_propose", {"operations": nl_ops})]
            source = fragments[1]["datasets"][0]
            operation = "distinct_person" if source["protected"] else "count"
            operations = [
                {"op": "add_node", "node": "N1", "config": {"type": "dataset", "dataset": "D1"}},
                {
                    "op": "add_node",
                    "node": "N2",
                    "config": {"type": "aggregate", "groups": ["F1"], "operation": operation},
                },
                {"op": "add_edge", "source": "N1", "target": "N2"},
            ]
            if intent == "bar":
                operations.extend(
                    [
                        {
                            "op": "add_node",
                            "node": "N3",
                            "config": {"type": "chart", "chart_type": "bar", "axis": "F1", "measures": ["M1"]},
                        },
                        {"op": "add_edge", "source": "N2", "target": "N3"},
                    ]
                )
            return 200, None, [_make_tool_call("analysis_propose", {"operations": operations})]
        name = "analysis_read_facts" if intent == "facts" else "analysis_describe"
        if intent == "sample" and _has_tool_named(tool_list, "analysis_read_sample"):
            name = "analysis_read_sample"
        elif tool_list and not _has_tool_named(tool_list, name):
            fn = tool_list[0].get("function")
            if isinstance(fn, Mapping) and isinstance(fn.get("name"), str):
                name = fn["name"]
        if _has_tool_named(tool_list, name):
            return 200, None, [_make_tool_call(name, {})]
        return 200, intent, None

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
