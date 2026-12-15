"""第四阶段画布确定性三方冲突合并与 @提及 令牌解析纯单元测试（P4-02 / #362，Q52）。"""

from __future__ import annotations

import copy
from typing import Any

import pytest

from app.core.errors import AppError, ErrorCode
from app.modules.analysis.collab_service import compute_three_way_merge, extract_mention_tokens


def _base_definition() -> dict[str, Any]:
    return {
        "schema_version": 2,
        "nodes": [
            {
                "id": "root",
                "type": "dataset",
                "config_version": 1,
                "config": {"dataset_id": "00000000-0000-4000-8000-000000000001"},
            },
            {
                "id": "flt_city",
                "type": "filter",
                "label": "城市筛选",
                "config_version": 1,
                "config": {"column": "city", "op": "eq", "value": "上海"},
            },
            {
                "id": "agg_main",
                "type": "aggregate",
                "label": "主汇总",
                "config_version": 1,
                "config": {
                    "groups": ["city"],
                    "measures": [{"op": "sum", "column": "price", "alias": "total_price"}],
                },
            },
        ],
        "edges": [
            {
                "id": "e1",
                "source": "root",
                "source_port": "output",
                "target": "flt_city",
                "target_port": "main",
                "ordinal": 0,
            },
            {
                "id": "e2",
                "source": "flt_city",
                "source_port": "output",
                "target": "agg_main",
                "target_port": "main",
                "ordinal": 0,
            },
        ],
        "positions": {
            "root": {"x": 0, "y": 0},
            "flt_city": {"x": 200, "y": 0},
            "agg_main": {"x": 400, "y": 0},
        },
    }


def test_three_way_auto_merge_disjoint_node_edge_param_and_position_edits() -> None:
    """无冲突两端各自增删改不同节点、连线、参数与坐标时自动合并，绝不误报冲突。"""
    base_def = _base_definition()
    base_params = [
        {"name": "p_city", "kind": "dimension"},
        {"name": "p_keep", "kind": "number"},
    ]

    # 服务端：新增节点 sort_s 与连线 e_s、修改 agg_main 配置、新增参数 p_srv、拖动 flt_city 顶层坐标
    server_def = copy.deepcopy(base_def)
    server_def["nodes"][2]["config"]["measures"].append({"op": "count", "alias": "row_cnt"})
    server_def["nodes"].append(
        {
            "id": "sort_s",
            "type": "sort",
            "config_version": 1,
            "config": {"by": [{"column": "total_price", "descending": True}]},
        }
    )
    server_def["edges"].append(
        {
            "id": "e_s",
            "source": "agg_main",
            "source_port": "output",
            "target": "sort_s",
            "target_port": "main",
            "ordinal": 0,
        }
    )
    server_def["positions"]["flt_city"] = {"x": 240, "y": 80}
    server_def["positions"]["sort_s"] = {"x": 600, "y": 0}
    server_params = [*copy.deepcopy(base_params), {"name": "p_srv", "kind": "dimension"}]

    # 本地：修改 flt_city 配置（与服务端移动 flt_city 坐标不冲突）、新增节点 chart_l 与连线 e_l、删除 p_keep、改名
    local_def = copy.deepcopy(base_def)
    local_def["nodes"][1]["config"]["value"] = "杭州"
    local_def["nodes"].append(
        {
            "id": "chart_l",
            "type": "chart",
            "config_version": 1,
            "config": {"chart_type": "bar", "x": "city", "measures": ["total_price"]},
        }
    )
    local_def["edges"].append(
        {
            "id": "e_l",
            "source": "agg_main",
            "source_port": "output",
            "target": "chart_l",
            "target_port": "main",
            "ordinal": 0,
        }
    )
    local_def["positions"]["chart_l"] = {"x": 600, "y": 200}
    local_params = [{"name": "p_city", "kind": "dimension"}]

    base_snapshot = copy.deepcopy(base_def)
    outcome = compute_three_way_merge(
        base_name="华东看板",
        server_name="华东看板",
        local_name="华东看板-本地升级",
        base_definition=base_def,
        server_definition=server_def,
        local_definition=local_def,
        base_parameters=base_params,
        server_parameters=server_params,
        local_parameters=local_params,
    )

    assert base_def == base_snapshot, "纯函数不得修改调用方传入的原始字典"
    assert outcome.can_auto_merge is True
    assert outcome.conflicts == []
    assert outcome.resolved_conflict_count == 0
    assert outcome.merged_name == "华东看板-本地升级"

    nodes_by_id = {n["id"]: n for n in outcome.merged_definition["nodes"]}
    assert set(nodes_by_id) == {"root", "flt_city", "agg_main", "sort_s", "chart_l"}
    assert nodes_by_id["flt_city"]["config"]["value"] == "杭州"
    assert len(nodes_by_id["agg_main"]["config"]["measures"]) == 2

    # 服务端对 flt_city 的 UI 坐标拖动与本地配置修改同时保留
    assert outcome.merged_definition["positions"]["flt_city"] == {"x": 240, "y": 80}
    assert outcome.merged_definition["positions"]["sort_s"] == {"x": 600, "y": 0}
    assert outcome.merged_definition["positions"]["chart_l"] == {"x": 600, "y": 200}

    edge_ids = {e["id"] for e in outcome.merged_definition["edges"]}
    assert edge_ids == {"e1", "e2", "e_s", "e_l"}

    param_names = [p["name"] for p in outcome.merged_parameters]
    assert param_names == ["p_city", "p_srv"]

    assert outcome.summary.added_nodes == 2
    assert outcome.summary.updated_nodes == 2
    assert outcome.summary.removed_nodes == 0
    assert outcome.summary.added_edges == 2
    assert outcome.summary.updated_edges == 0
    assert outcome.summary.removed_edges == 0
    assert outcome.summary.conflict_count == 0


def test_three_way_inline_position_vs_config_and_convergent_edits() -> None:
    """节点内嵌 position 坐标变化与语义配置修改自动合并；两端完全一致的修改零冲突。"""
    base_def: dict[str, Any] = {
        "schema_version": 2,
        "nodes": [
            {
                "id": "n1",
                "type": "filter",
                "config_version": 1,
                "config": {"column": "city", "op": "eq", "value": "北京"},
                "position": {"x": 10, "y": 20},
            },
            {
                "id": "n_drop",
                "type": "sort",
                "config_version": 1,
                "config": {"by": [{"column": "price", "descending": False}]},
            },
        ],
        "edges": [],
    }
    server_def = copy.deepcopy(base_def)
    server_def["nodes"][0]["position"] = {"x": 150, "y": 90}
    server_def["nodes"].pop(1)

    local_def = copy.deepcopy(base_def)
    local_def["nodes"][0]["config"]["value"] = "深圳"
    local_def["nodes"].pop(1)

    outcome = compute_three_way_merge(
        base_name="原名",
        server_name="统一新名",
        local_name="统一新名",
        base_definition=base_def,
        server_definition=server_def,
        local_definition=local_def,
    )
    assert outcome.can_auto_merge is True
    assert outcome.conflicts == []
    assert outcome.merged_name == "统一新名"
    assert len(outcome.merged_definition["nodes"]) == 1
    merged_n1 = outcome.merged_definition["nodes"][0]
    assert merged_n1["config"]["value"] == "深圳"
    assert merged_n1["position"] == {"x": 150, "y": 90}
    assert outcome.summary.removed_nodes == 1
    assert outcome.summary.updated_nodes == 1


def test_three_way_conflict_detection_across_nodes_edges_params_and_name() -> None:
    """节点/连线/参数/名称的双端异变与删改冲突全部精确识别，绝不静默覆盖。"""
    base_def = _base_definition()
    base_params = [
        {"name": "p_edit", "kind": "dimension"},
        {"name": "p_del_mod", "kind": "number"},
    ]

    server_def = copy.deepcopy(base_def)
    # 1. 节点双端修改：flt_city
    server_def["nodes"][1]["config"]["value"] = "广州"
    # 2. 节点删改冲突：服务端删除 agg_main，本地将修改 agg_main
    server_def["nodes"] = [n for n in server_def["nodes"] if n["id"] != "agg_main"]
    # 3. 连线双端修改：e1 改 ordinal
    server_def["edges"][0]["ordinal"] = 1
    # 4. 连线删改冲突：服务端删除 e2，本地将修改 e2
    server_def["edges"] = [e for e in server_def["edges"] if e["id"] != "e2"]
    server_params = [
        {"name": "p_edit", "kind": "department"},
    ]

    local_def = copy.deepcopy(base_def)
    local_def["nodes"][1]["config"]["value"] = "成都"
    local_def["nodes"][2]["label"] = "本地改名主汇总"
    local_def["edges"][0]["ordinal"] = 2
    local_def["edges"][1]["target_port"] = "left"
    local_params = [
        {"name": "p_edit", "kind": "number"},
        {"name": "p_del_mod", "kind": "dimension"},
    ]

    preview = compute_three_way_merge(
        base_name="基础画布",
        server_name="服务端画布",
        local_name="本地画布",
        base_definition=base_def,
        server_definition=server_def,
        local_definition=local_def,
        base_parameters=base_params,
        server_parameters=server_params,
        local_parameters=local_params,
    )

    assert preview.can_auto_merge is False
    by_key = {item.conflict_key: item for item in preview.conflicts}
    assert set(by_key) == {
        "canvas_meta:name",
        "node:flt_city",
        "node:agg_main",
        "edge:e1",
        "edge:e2",
        "parameter:p_edit",
        "parameter:p_del_mod",
    }
    assert by_key["canvas_meta:name"].conflict_kind == "name_both_modified"
    assert by_key["node:flt_city"].conflict_kind == "node_both_modified"
    assert by_key["node:agg_main"].conflict_kind == "node_delete_modify"
    assert by_key["node:agg_main"].server_value is None
    assert by_key["edge:e1"].conflict_kind == "edge_both_modified"
    assert by_key["edge:e2"].conflict_kind == "edge_delete_modify"
    assert by_key["parameter:p_edit"].conflict_kind == "parameter_both_modified"
    assert by_key["parameter:p_del_mod"].conflict_kind == "parameter_delete_modify"
    assert preview.summary.conflict_count == 7

    # 仅提供部分决议时，未解决冲突必须继续保留，严禁放行
    partial = compute_three_way_merge(
        base_name="基础画布",
        server_name="服务端画布",
        local_name="本地画布",
        base_definition=base_def,
        server_definition=server_def,
        local_definition=local_def,
        base_parameters=base_params,
        server_parameters=server_params,
        local_parameters=local_params,
        resolutions={"canvas_meta:name": "use_local", "node:flt_city": "use_local"},
    )
    assert partial.resolved_conflict_count == 2
    assert len(partial.conflicts) == 5
    assert partial.summary.conflict_count == 5

    # 提供全部显式决议：混合采用 use_server 与 use_local
    resolved = compute_three_way_merge(
        base_name="基础画布",
        server_name="服务端画布",
        local_name="本地画布",
        base_definition=base_def,
        server_definition=server_def,
        local_definition=local_def,
        base_parameters=base_params,
        server_parameters=server_params,
        local_parameters=local_params,
        resolutions={
            "canvas_meta:name": "use_local",
            "node:flt_city": "use_local",
            "node:agg_main": "use_local",
            "edge:e1": "use_server",
            "edge:e2": "use_server",
            "parameter:p_edit": "use_server",
            "parameter:p_del_mod": "use_local",
        },
    )
    assert resolved.can_auto_merge is False
    assert resolved.conflicts == []
    assert resolved.resolved_conflict_count == 7
    assert resolved.summary.conflict_count == 0
    assert resolved.merged_name == "本地画布"

    res_nodes = {n["id"]: n for n in resolved.merged_definition["nodes"]}
    assert res_nodes["flt_city"]["config"]["value"] == "成都"
    assert "agg_main" in res_nodes
    assert res_nodes["agg_main"]["label"] == "本地改名主汇总"

    res_edges = {e["id"]: e for e in resolved.merged_definition["edges"]}
    assert res_edges["e1"]["ordinal"] == 1
    assert "e2" not in res_edges

    res_params = {p["name"]: p["kind"] for p in resolved.merged_parameters}
    assert res_params == {"p_edit": "department", "p_del_mod": "dimension"}


def test_three_way_merge_validation_errors_and_omitted_optional_inputs() -> None:
    """重复节点 ID 立即 Fail-Fast 报 422；省略 local_name / local_parameters 时自动继承服务端变更。"""
    base_def = _base_definition()
    server_def = copy.deepcopy(base_def)
    local_def = copy.deepcopy(base_def)

    outcome = compute_three_way_merge(
        base_name="v1名称",
        server_name="v2名称",
        local_name=None,
        base_definition=base_def,
        server_definition=server_def,
        local_definition=local_def,
        base_parameters=[],
        server_parameters=[{"name": "p_new", "kind": "number"}],
        local_parameters=None,
    )
    assert outcome.can_auto_merge is True
    assert outcome.merged_name == "v2名称"
    assert outcome.merged_parameters == [{"name": "p_new", "kind": "number"}]

    dup_local = copy.deepcopy(base_def)
    dup_local["nodes"].append(copy.deepcopy(dup_local["nodes"][0]))
    with pytest.raises(AppError) as exc_info:
        compute_three_way_merge(
            base_name="v1",
            server_name="v1",
            local_name="v1",
            base_definition=base_def,
            server_definition=server_def,
            local_definition=dup_local,
        )
    assert exc_info.value.code is ErrorCode.VALIDATION_FAILED


def test_extract_mention_tokens_handles_employee_no_chinese_names_and_skips_emails() -> None:
    """验证 @提及 解析支持工号与中文姓名、保序去重并自动忽略邮箱地址。"""
    body = "请 @SUBJ_ZL 和 @王芳 复核数据，抄送 alice@example.com，再次提醒 @SUBJ_ZL！"
    assert extract_mention_tokens(body) == ["SUBJ_ZL", "王芳"]
    assert extract_mention_tokens("普通评论不含提及 test@corp.cn") == []
