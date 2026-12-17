"""一次性确定性规范历史规则版本 JSONB 为去重排序整数列表（#407 / BL-002）。

迁移范围与不伪造原则：
1. analysis_canvas_versions：从不可变历史 definition 递归补回同规则集多版本与子流程内嵌规则，并合并原记录值。
2. analysis_subflows：从 definition 及引用嵌套子流程递归补回全部规则版本，并合并原记录值。
3. analysis_datasets（derived）、analysis_derived_snapshots、analysis_report_snapshots、
   analysis_autonomous_tasks、analysis_autonomous_steps、ai_messages：
   仅将既有记录中的单版本标量规整为列表形式，严格保留原证据，绝不伪造未记录的版本号。
"""

from __future__ import annotations

import copy
import json
from collections.abc import Mapping, Sequence
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from alembic import op

revision = "ade912340022"
down_revision = "ade912340021"
branch_labels = None
depends_on = None

_MAX_SUBFLOW_DEPTH = 16
_REPORT_META_KEYS = frozenset(
    {
        "auth_policy_revision",
        "platform_config_version",
        "tenant_config_version",
        "min_group_size",
        "canvas_rule_versions",
        "business_rule_sets",
    }
)


def _normalize_uuid_key(raw_key: object, *, ctx: str) -> str:
    if not isinstance(raw_key, str) or not raw_key.strip():
        raise RuntimeError(f"{ctx} 包含非法规则集键：{raw_key!r}")
    try:
        return str(UUID(raw_key.strip()))
    except ValueError as exc:
        raise RuntimeError(f"{ctx} 包含无效 UUID 规则集键：{raw_key!r}") from exc


def _normalize_legacy_rule_versions(raw: object, *, ctx: str) -> dict[str, list[int]]:
    if not isinstance(raw, Mapping):
        raise RuntimeError(f"{ctx} 必须为 JSON 对象，实际为：{type(raw).__name__}")
    buckets: dict[str, set[int]] = {}
    for raw_k, raw_v in raw.items():
        key = _normalize_uuid_key(raw_k, ctx=ctx)
        if isinstance(raw_v, int) and not isinstance(raw_v, bool) and raw_v >= 1:
            buckets.setdefault(key, set()).add(int(raw_v))
        elif isinstance(raw_v, list) and len(raw_v) > 0:
            for item in raw_v:
                if not isinstance(item, int) or isinstance(item, bool) or item < 1:
                    raise RuntimeError(f"{ctx}[{key}] 包含非法版本号：{item!r}")
                buckets.setdefault(key, set()).add(int(item))
        else:
            raise RuntimeError(f"{ctx}[{key}] 包含损坏的规则版本值：{raw_v!r}")
    return {k: sorted(v) for k, v in sorted(buckets.items())}


def _normalize_legacy_nullable_rule_versions(raw: object, *, ctx: str) -> dict[str, list[int | None]]:
    if not isinstance(raw, Mapping):
        raise RuntimeError(f"{ctx} 必须为 JSON 对象，实际为：{type(raw).__name__}")
    out: dict[str, list[int | None]] = {}
    for raw_k, raw_v in raw.items():
        key = _normalize_uuid_key(raw_k, ctx=ctx)
        ints: set[int] = set()
        has_none = False
        if raw_v is None:
            has_none = True
        elif isinstance(raw_v, int) and not isinstance(raw_v, bool) and raw_v >= 1:
            ints.add(int(raw_v))
        elif isinstance(raw_v, list) and len(raw_v) > 0:
            for item in raw_v:
                if item is None:
                    has_none = True
                elif isinstance(item, int) and not isinstance(item, bool) and item >= 1:
                    ints.add(int(item))
                else:
                    raise RuntimeError(f"{ctx}[{key}] 包含非法版本号：{item!r}")
        else:
            raise RuntimeError(f"{ctx}[{key}] 包含损坏的规则版本值：{raw_v!r}")
        items: list[int | None] = [*sorted(ints)]
        if has_none:
            items.append(None)
        out[key] = items
    return dict(sorted(out.items()))


def _merge_maps(*maps: Mapping[str, list[int]]) -> dict[str, list[int]]:
    buckets: dict[str, set[int]] = {}
    for mapping in maps:
        for k, vers in mapping.items():
            buckets.setdefault(k, set()).update(vers)
    return {k: sorted(v) for k, v in sorted(buckets.items()) if v}


def _collect_from_nodes(
    nodes: Sequence[Any],
    buckets: dict[str, set[int]],
    *,
    ctx: str,
    depth: int = 0,
) -> None:
    if depth > _MAX_SUBFLOW_DEPTH:
        raise RuntimeError(f"{ctx} 子流程嵌套深度超过上限（{_MAX_SUBFLOW_DEPTH}）")
    for node in nodes:
        if not isinstance(node, Mapping):
            continue
        node_type = node.get("type")
        cfg = node.get("config")
        if not isinstance(cfg, Mapping):
            continue
        if node_type == "standardize":
            raw_id = cfg.get("rule_set_id")
            if raw_id is None:
                continue
            key = _normalize_uuid_key(raw_id, ctx=f"{ctx}.node.rule_set_id")
            raw_ver = cfg.get("rule_version")
            if raw_ver is None:
                continue
            if not isinstance(raw_ver, int) or isinstance(raw_ver, bool) or raw_ver < 1:
                raise RuntimeError(f"{ctx} standardize 节点包含非法 rule_version：{raw_ver!r}")
            buckets.setdefault(key, set()).add(int(raw_ver))
        elif node_type == "subflow":
            steps = cfg.get("steps")
            if isinstance(steps, Sequence) and not isinstance(steps, (str, bytes)):
                _collect_from_nodes(steps, buckets, ctx=ctx, depth=depth + 1)
            sub_def = cfg.get("definition")
            if isinstance(sub_def, Mapping):
                sub_nodes = sub_def.get("nodes")
                if isinstance(sub_nodes, Sequence) and not isinstance(sub_nodes, (str, bytes)):
                    _collect_from_nodes(sub_nodes, buckets, ctx=ctx, depth=depth + 1)


def _extract_from_definition(definition: object, *, ctx: str) -> dict[str, list[int]]:
    if not isinstance(definition, Mapping):
        return {}
    nodes = definition.get("nodes")
    if not isinstance(nodes, list):
        return {}
    buckets: dict[str, set[int]] = {}
    _collect_from_nodes(nodes, buckets, ctx=ctx)
    return {k: sorted(v) for k, v in sorted(buckets.items()) if v}


def _extract_subflow_ref_ids(definition: object, *, ctx: str, depth: int = 0) -> set[str]:
    if depth > _MAX_SUBFLOW_DEPTH:
        raise RuntimeError(f"{ctx} 子流程嵌套深度超过上限（{_MAX_SUBFLOW_DEPTH}）")
    if not isinstance(definition, Mapping):
        return set()
    nodes = definition.get("nodes")
    if not isinstance(nodes, list):
        return set()
    refs: set[str] = set()

    def _walk(items: Sequence[Any], cur_depth: int) -> None:
        if cur_depth > _MAX_SUBFLOW_DEPTH:
            raise RuntimeError(f"{ctx} 子流程嵌套深度超过上限（{_MAX_SUBFLOW_DEPTH}）")
        for item in items:
            if not isinstance(item, Mapping) or item.get("type") != "subflow":
                continue
            cfg = item.get("config")
            if not isinstance(cfg, Mapping):
                continue
            raw_sf_id = cfg.get("subflow_id")
            if isinstance(raw_sf_id, str) and raw_sf_id.strip():
                try:
                    refs.add(str(UUID(raw_sf_id.strip())))
                except ValueError as exc:
                    raise RuntimeError(f"{ctx} 包含无效 subflow_id：{raw_sf_id!r}") from exc
            steps = cfg.get("steps")
            if isinstance(steps, Sequence) and not isinstance(steps, (str, bytes)):
                _walk(steps, cur_depth + 1)

    _walk(nodes, depth)
    return refs


def _normalize_calc_evidence(calc_ev: object, *, ctx: str) -> bool:
    if not isinstance(calc_ev, dict) or "rule_versions" not in calc_ev:
        return False
    before = calc_ev["rule_versions"]
    after = _normalize_legacy_nullable_rule_versions(before, ctx=f"{ctx}.rule_versions")
    if after != before:
        calc_ev["rule_versions"] = after
        return True
    return False


def _normalize_findings_list(findings: object, *, ctx: str) -> bool:
    if not isinstance(findings, list):
        return False
    changed = False
    for idx, item in enumerate(findings):
        if (
            isinstance(item, dict)
            and isinstance(item.get("calculation_evidence"), dict)
            and _normalize_calc_evidence(item["calculation_evidence"], ctx=f"{ctx}[{idx}].calculation_evidence")
        ):
            changed = True
    return changed


def upgrade() -> None:
    conn = op.get_bind()

    # 1. analysis_subflows：从定义与嵌套子流程递归补回全部规则版本，并合并原记录值
    sf_rows = conn.execute(sa.text("SELECT id, definition, rule_versions FROM analysis_subflows")).all()
    sf_direct: dict[str, dict[str, list[int]]] = {}
    sf_refs: dict[str, set[str]] = {}
    sf_raw: dict[str, object] = {}
    for row_id, definition, rule_versions in sf_rows:
        sid = str(row_id)
        ctx = f"analysis_subflows[{sid}]"
        sf_raw[sid] = rule_versions
        existing_norm = _normalize_legacy_rule_versions(rule_versions, ctx=f"{ctx}.rule_versions")
        extracted = _extract_from_definition(definition, ctx=f"{ctx}.definition")
        sf_direct[sid] = _merge_maps(existing_norm, extracted)
        sf_refs[sid] = _extract_subflow_ref_ids(definition, ctx=f"{ctx}.definition")

    resolved_sf_cache: dict[str, dict[str, list[int]]] = {}

    def _resolve_subflow(sid: str, stack: tuple[str, ...]) -> dict[str, list[int]]:
        if sid in resolved_sf_cache:
            return resolved_sf_cache[sid]
        if len(stack) > _MAX_SUBFLOW_DEPTH:
            raise RuntimeError(f"analysis_subflows[{sid}] 嵌套引用深度超过上限（{_MAX_SUBFLOW_DEPTH}）")
        merged = sf_direct[sid]
        for ref_id in sorted(sf_refs.get(sid, ())):
            if ref_id in stack:
                raise RuntimeError(f"analysis_subflows[{sid}] 存在循环嵌套引用：{ref_id}")
            if ref_id in sf_direct:
                merged = _merge_maps(merged, _resolve_subflow(ref_id, (*stack, ref_id)))
        resolved_sf_cache[sid] = merged
        return merged

    for sid in sorted(sf_direct):
        final_rules = _resolve_subflow(sid, (sid,))
        if final_rules != sf_raw[sid]:
            conn.execute(
                sa.text("UPDATE analysis_subflows SET rule_versions = CAST(:rv AS jsonb) WHERE id = :id"),
                {"id": sid, "rv": json.dumps(final_rules, ensure_ascii=False)},
            )

    # 2. analysis_canvas_versions：从历史 definition 确定性补回同规则集多版本与内嵌子流程规则
    cv_rows = conn.execute(sa.text("SELECT id, definition, rule_versions FROM analysis_canvas_versions")).all()
    for row_id, definition, rule_versions in cv_rows:
        cid = str(row_id)
        ctx = f"analysis_canvas_versions[{cid}]"
        existing_norm = _normalize_legacy_rule_versions(rule_versions, ctx=f"{ctx}.rule_versions")
        extracted = _extract_from_definition(definition, ctx=f"{ctx}.definition")
        merged = _merge_maps(existing_norm, extracted)
        if merged != rule_versions:
            conn.execute(
                sa.text("UPDATE analysis_canvas_versions SET rule_versions = CAST(:rv AS jsonb) WHERE id = :id"),
                {"id": cid, "rv": json.dumps(merged, ensure_ascii=False)},
            )

    # 3. analysis_datasets（derived）：仅规范 definition.derived.rule_versions，不伪造
    ds_rows = conn.execute(
        sa.text(
            "SELECT id, definition FROM analysis_datasets "
            "WHERE definition->>'kind' = 'derived' AND jsonb_typeof(definition->'derived') = 'object'"
        )
    ).all()
    for row_id, definition in ds_rows:
        did = str(row_id)
        if not isinstance(definition, Mapping):
            continue
        derived = definition.get("derived")
        if not isinstance(derived, Mapping) or "rule_versions" not in derived:
            continue
        norm_rv = _normalize_legacy_rule_versions(
            derived["rule_versions"], ctx=f"analysis_datasets[{did}].definition.derived.rule_versions"
        )
        if norm_rv != derived["rule_versions"]:
            updated_def = copy.deepcopy(dict(definition))
            updated_def["derived"] = {**dict(derived), "rule_versions": norm_rv}
            conn.execute(
                sa.text("UPDATE analysis_datasets SET definition = CAST(:defn AS jsonb) WHERE id = :id"),
                {"id": did, "defn": json.dumps(updated_def, ensure_ascii=False)},
            )

    # 4. analysis_derived_snapshots：仅规范 lineage_json.rule_versions，不伪造
    snap_rows = conn.execute(
        sa.text("SELECT id, lineage_json FROM analysis_derived_snapshots WHERE lineage_json ? 'rule_versions'")
    ).all()
    for row_id, lineage_json in snap_rows:
        sid = str(row_id)
        if not isinstance(lineage_json, Mapping) or "rule_versions" not in lineage_json:
            continue
        norm_rv = _normalize_legacy_rule_versions(
            lineage_json["rule_versions"], ctx=f"analysis_derived_snapshots[{sid}].lineage_json.rule_versions"
        )
        if norm_rv != lineage_json["rule_versions"]:
            updated_lin = copy.deepcopy(dict(lineage_json))
            updated_lin["rule_versions"] = norm_rv
            conn.execute(
                sa.text("UPDATE analysis_derived_snapshots SET lineage_json = CAST(:lin AS jsonb) WHERE id = :id"),
                {"id": sid, "lin": json.dumps(updated_lin, ensure_ascii=False)},
            )

    # 5. analysis_report_snapshots：规范 evidence_json.rule_versions 中的业务规则版本，严格保留原证据
    rep_rows = conn.execute(
        sa.text(
            "SELECT id, evidence_json FROM analysis_report_snapshots "
            "WHERE jsonb_typeof(evidence_json->'rule_versions') = 'object'"
        )
    ).all()
    for row_id, evidence_json in rep_rows:
        rid = str(row_id)
        if not isinstance(evidence_json, Mapping):
            continue
        ev_rv = evidence_json.get("rule_versions")
        if not isinstance(ev_rv, Mapping):
            continue
        updated_ev = copy.deepcopy(dict(evidence_json))
        updated_rv = copy.deepcopy(dict(ev_rv))
        changed = False

        canvas_rv = updated_rv.get("canvas_rule_versions")
        if isinstance(canvas_rv, Mapping):
            new_canvas_rv: dict[str, dict[str, list[int]]] = {}
            for cid_key, per_canvas in canvas_rv.items():
                new_canvas_rv[str(cid_key)] = _normalize_legacy_rule_versions(
                    per_canvas,
                    ctx=f"analysis_report_snapshots[{rid}].evidence_json.rule_versions.canvas_rule_versions[{cid_key}]",
                )
            if new_canvas_rv != canvas_rv:
                updated_rv["canvas_rule_versions"] = new_canvas_rv
                changed = True

        brs = updated_rv.get("business_rule_sets")
        if isinstance(brs, Mapping):
            new_brs = copy.deepcopy(dict(brs))
            for br_key, br_entry in list(new_brs.items()):
                if not isinstance(br_entry, dict):
                    raise RuntimeError(
                        f"analysis_report_snapshots[{rid}].business_rule_sets[{br_key}] 格式无效：{br_entry!r}"
                    )
                if "versions" not in br_entry:
                    raw_vno = br_entry.get("version_no")
                    if not isinstance(raw_vno, int) or isinstance(raw_vno, bool) or raw_vno < 1:
                        msg = (
                            f"analysis_report_snapshots[{rid}].business_rule_sets[{br_key}] "
                            f"缺少合法 version_no：{raw_vno!r}"
                        )
                        raise RuntimeError(msg)
                    br_entry["versions"] = [int(raw_vno)]
                    changed = True
                else:
                    norm_vers = _normalize_legacy_rule_versions(
                        {br_key: br_entry["versions"]},
                        ctx=f"analysis_report_snapshots[{rid}].business_rule_sets[{br_key}].versions",
                    )
                    normalized_key = next(iter(norm_vers))
                    if br_entry["versions"] != norm_vers[normalized_key]:
                        br_entry["versions"] = norm_vers[normalized_key]
                        changed = True
            if changed:
                updated_rv["business_rule_sets"] = new_brs

        # 若历史快照在顶层直接含业务规则集 UUID 键，一并规范为 list[int]
        for k, v in list(updated_rv.items()):
            if k in _REPORT_META_KEYS:
                continue
            norm_direct = _normalize_legacy_rule_versions(
                {k: v}, ctx=f"analysis_report_snapshots[{rid}].evidence_json.rule_versions"
            )
            norm_k = next(iter(norm_direct))
            if norm_k != k:
                del updated_rv[k]
                updated_rv[norm_k] = norm_direct[norm_k]
                changed = True
            elif updated_rv[k] != norm_direct[norm_k]:
                updated_rv[k] = norm_direct[norm_k]
                changed = True

        if changed:
            updated_ev["rule_versions"] = updated_rv
            conn.execute(
                sa.text("UPDATE analysis_report_snapshots SET evidence_json = CAST(:ev AS jsonb) WHERE id = :id"),
                {"id": rid, "ev": json.dumps(updated_ev, ensure_ascii=False)},
            )

    # 6. analysis_autonomous_tasks.findings_json
    task_rows = conn.execute(
        sa.text(
            "SELECT id, findings_json FROM analysis_autonomous_tasks "
            "WHERE jsonb_typeof(findings_json) = 'array' AND jsonb_array_length(findings_json) > 0"
        )
    ).all()
    for row_id, findings_json in task_rows:
        tid = str(row_id)
        updated_findings = copy.deepcopy(findings_json)
        if _normalize_findings_list(updated_findings, ctx=f"analysis_autonomous_tasks[{tid}].findings_json"):
            conn.execute(
                sa.text("UPDATE analysis_autonomous_tasks SET findings_json = CAST(:f AS jsonb) WHERE id = :id"),
                {"id": tid, "f": json.dumps(updated_findings, ensure_ascii=False)},
            )

    # 7. analysis_autonomous_steps.evidence_json.step_findings
    step_rows = conn.execute(
        sa.text("SELECT id, evidence_json FROM analysis_autonomous_steps WHERE evidence_json ? 'step_findings'")
    ).all()
    for row_id, evidence_json in step_rows:
        sid = str(row_id)
        if not isinstance(evidence_json, Mapping):
            continue
        updated_ev = copy.deepcopy(dict(evidence_json))
        if _normalize_findings_list(
            updated_ev.get("step_findings"), ctx=f"analysis_autonomous_steps[{sid}].evidence_json.step_findings"
        ):
            conn.execute(
                sa.text("UPDATE analysis_autonomous_steps SET evidence_json = CAST(:ev AS jsonb) WHERE id = :id"),
                {"id": sid, "ev": json.dumps(updated_ev, ensure_ascii=False)},
            )

    # 8. ai_messages.ui_message 中的 data-analysis-answer 计算证据
    msg_rows = conn.execute(
        sa.text("SELECT id, ui_message FROM ai_messages WHERE jsonb_typeof(ui_message->'parts') = 'array'")
    ).all()
    for row_id, ui_message in msg_rows:
        mid = str(row_id)
        if not isinstance(ui_message, Mapping):
            continue
        parts = ui_message.get("parts")
        if not isinstance(parts, list):
            continue
        updated_msg = copy.deepcopy(dict(ui_message))
        msg_changed = False
        for p_idx, part in enumerate(updated_msg.get("parts", [])):
            if not isinstance(part, dict) or part.get("type") != "data-analysis-answer":
                continue
            data = part.get("data")
            if not isinstance(data, dict):
                continue
            if _normalize_calc_evidence(
                data.get("calculation_evidence"),
                ctx=f"ai_messages[{mid}].parts[{p_idx}].data.calculation_evidence",
            ):
                msg_changed = True
            citations = data.get("fact_citations")
            if isinstance(citations, list):
                for c_idx, cit in enumerate(citations):
                    if isinstance(cit, dict) and _normalize_calc_evidence(
                        cit.get("calculation_evidence"),
                        ctx=f"ai_messages[{mid}].parts[{p_idx}].data.fact_citations[{c_idx}].calculation_evidence",
                    ):
                        msg_changed = True
        if msg_changed:
            conn.execute(
                sa.text("UPDATE ai_messages SET ui_message = CAST(:msg AS jsonb) WHERE id = :id"),
                {"id": row_id, "msg": json.dumps(updated_msg, ensure_ascii=False)},
            )


def downgrade() -> None:
    # 规则版本列表升级后不可无损降级为单值标量，降级保留既有历史多版本血缘以免静默丢失依据。
    pass
