"""只从已执行的保护汇总或受控脱敏非涉人明细构造短时加密凭据，不落库、不再次执行。"""

import base64
import json
import zlib
from collections.abc import Collection, Mapping
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel

from app.ai.analysis import Fact, Facts, NodeCode
from app.ai.protocol import CalculationEvidenceRef
from app.auth import TenantContext
from app.auth.guard import UtcClock, read_clock
from app.core.errors import AppError, ErrorCode
from app.core.secret_box import SecretBox, SecretBoxDecryptError
from app.engine.analytics.graph import PlanGraph
from app.engine.analytics.nodes import AggregateNode, ChartNode, Node
from app.engine.analytics.plan import Plan
from app.modules.analysis.model_payloads import (
    DETAIL_MAX_ROWS,
    sanitize_rows_for_sealed_storage,
)
from app.modules.analysis.node_evidence import (
    build_calculation_evidence_ref,
    compute_plan_digest,
)
from app.modules.analysis.schemas import AnalysisResult, SourceVersionRef

MAX_EVIDENCE_LENGTH = 8192  # 与 AnalysisChatRequest.evidence 的长度限制一致。
_MAX_INFLATED_LINEAGE_BYTES = 65536
_ROW_SLICE_TRY_LIMITS = ((DETAIL_MAX_ROWS, 4600), (20, 4200), (10, 3800), (5, 3200), (2, 2000), (1, 1200))


class SealedRowSlice(BaseModel):
    """封装于短时加密凭据内的已脱敏受控行切片（仅非涉人非临时表格，外发前仍须二次按实时策略消毒编码）。"""

    node: NodeCode
    total_rows: int
    columns: dict[str, Literal["dimension", "measure"]]
    rows: list[dict[str, str | int | float | bool | None]]
    byte_truncated: bool = False


class _ReceiptWire(BaseModel):
    """短时加密凭据线缆载体：对高冗余血缘结构做 zlib 压缩，确保 8192 上限内不丢失来源或回退为无索引。"""

    expires: datetime
    facts: Facts | None = None
    groups: tuple[str, ...] | None = None
    aliases: tuple[str, ...] = ()
    row_slice: SealedRowSlice | None = None
    lineage_z: str | None = None


def _compress_lineage(lineage: CalculationEvidenceRef) -> str:
    raw = lineage.model_dump_json(exclude_none=True).encode("utf-8")
    return base64.urlsafe_b64encode(zlib.compress(raw, level=9)).decode("ascii")


def _decompress_lineage(encoded: str) -> CalculationEvidenceRef:
    compressed = base64.urlsafe_b64decode(encoded.encode("ascii"))
    decomp = zlib.decompressobj()
    inflated = decomp.decompress(compressed, _MAX_INFLATED_LINEAGE_BYTES)
    if decomp.unconsumed_tail:
        raise ValueError("计算证据血缘载荷超出安全解压上限")
    inflated += decomp.flush()
    return CalculationEvidenceRef.model_validate_json(inflated)


class Receipt(BaseModel):
    expires: datetime
    facts: Facts | None = None
    # 仅用于本地显示与计算证据追溯，严禁进入发往外部模型的 Facts / RowSliceEvidence 载荷或历史正文。
    groups: tuple[str, ...] | None = None  # 仅凭据超长时整批省略标签，保留事实原始组号。
    aliases: tuple[str, ...] = ()
    row_slice: SealedRowSlice | None = None
    lineage: CalculationEvidenceRef | None = None

    def seal(self, box: SecretBox, aad: bytes) -> str:
        wire = _ReceiptWire(
            expires=self.expires,
            facts=self.facts,
            groups=self.groups,
            aliases=self.aliases,
            row_slice=self.row_slice,
            lineage_z=_compress_lineage(self.lineage) if self.lineage is not None else None,
        )
        return base64.urlsafe_b64encode(box.encrypt(wire.model_dump_json(), aad=aad)).decode()


def binding(
    ctx: TenantContext,
    canvas_id: UUID,
    version: int,
    dataset_versions: dict[UUID, int],
    threshold: int,
    *,
    policy_scope_digest: str | None = None,
) -> bytes:
    grants = ctx.grants.raw
    # 除策略版本外绑定实际逐域授权，覆盖临时授权到期、套餐变化与数据集行/列策略收窄。
    domains = [(str(d), grants.domain_grant(d)) for d in sorted(grants.domain_ids, key=str)]
    domains.append(("self", grants.self_grant))
    scope = [(key, sorted(g.permissions), sorted(g.field_levels.items())) for key, g in domains]
    payload: list[object] = [
        "analysis-facts-v2",
        str(ctx.tenant_id),
        str(ctx.account_id),
        str(ctx.employee_id),
        str(ctx.session_id),
        ctx.session_version,
        str(canvas_id),
        version,
        [(str(key), value) for key, value in sorted(dataset_versions.items())],
        threshold,
        ctx.grants.policy_version,
        sorted(ctx.plan_permissions),
        scope,
    ]
    if policy_scope_digest is not None:
        payload.append(policy_scope_digest)
    return json.dumps(payload).encode()


def _shrink_lineage_variants(lineage: CalculationEvidenceRef | None) -> list[CalculationEvidenceRef | None]:
    """按保底顺序生成血缘瘦身候选：绝不丢弃真实运行索引、绝不静默截断来源列表、绝不改写实际 scope 或清除样本局限。"""
    if lineage is None:
        return [None]
    variants: list[CalculationEvidenceRef | None] = [lineage]
    if len(lineage.caliber_summary) > 3:
        variants.append(lineage.model_copy(update={"caliber_summary": lineage.caliber_summary[-3:]}))
    if len(lineage.caliber_summary) > 1 or any(len(src.name) > 24 for src in lineage.source_versions):
        variants.append(
            lineage.model_copy(
                update={
                    "caliber_summary": lineage.caliber_summary[-1:],
                    "source_versions": [
                        src.model_copy(update={"name": src.name[:24] or "源"}) for src in lineage.source_versions
                    ],
                }
            )
        )
    # 最小完整可核实保底：保留 run_id/node_id/port/plan_digest/canvas_version/rule_versions/全部来源与实际 scope。
    variants.append(
        lineage.model_copy(
            update={
                "caliber_summary": [],
                "source_versions": [
                    src.model_copy(update={"name": src.name[:12] or "源"}) for src in lineage.source_versions
                ],
            }
        )
    )
    return variants


def attach_evidence(
    result: AnalysisResult,
    plan: Plan,
    box: SecretBox,
    aad: bytes,
    clock: UtcClock,
    *,
    person_related_nodes: Collection[str] = (),
    excel_ancestor_nodes: Collection[str] = (),
    row_slice_denied_nodes: Collection[str] = (),
    hidden_columns: Collection[str] = (),
    masked_columns: Collection[str] = (),
    run_id: UUID | None = None,
    canvas_version: int | None = None,
    source_refs: Mapping[UUID, SourceVersionRef] | None = None,
    live_rule_versions: Mapping[UUID, int] | None = None,
) -> None:
    expires = read_clock(clock) + timedelta(minutes=5)
    nodes = {n.id: (i, n) for i, n in enumerate(plan.nodes, 1)}
    plan_digest = compute_plan_digest(plan)
    graph_cache: dict[str, PlanGraph] = {}
    person_set = set(person_related_nodes)
    excel_set = set(excel_ancestor_nodes)
    row_slice_denied_set = set(row_slice_denied_nodes)
    hidden_set = set(hidden_columns)
    refs_map = source_refs or {}

    def _build_sealed_lineage(
        output_node_id: str,
        output_port: str,
        node_obj: Node,
        *,
        node_evidence_obj: object,
        suppressed: bool,
        small_groups: int,
        min_group_size: int,
        output_truncated: bool,
        default_scope: Literal["full", "sample", "detail_slice"],
        max_caliber: int = 8,
    ) -> CalculationEvidenceRef | None:
        effective_run_id = run_id
        if effective_run_id is None and node_evidence_obj is not None:
            raw_rid = getattr(node_evidence_obj, "run_id", None)
            if isinstance(raw_rid, str):
                try:
                    effective_run_id = UUID(raw_rid)
                except ValueError:
                    effective_run_id = None
        if effective_run_id is None:
            return None
        g = graph_cache.get(output_node_id)
        if g is None:
            g = PlanGraph(plan, output_node_id)
            graph_cache[output_node_id] = g
        src_versions = list(getattr(node_evidence_obj, "source_versions", ()) or ())
        ev_mode = getattr(node_evidence_obj, "execution_mode", None)
        ev_is_sample = bool(getattr(node_evidence_obj, "is_sample", False))
        ev_limitation = getattr(node_evidence_obj, "sample_limitation", None)
        is_sample_scope = ev_mode == "sample_preview" or ev_is_sample or output_truncated
        scope_kind: Literal["full", "sample", "detail_slice"] = (
            "sample" if (default_scope == "full" and is_sample_scope) else default_scope
        )
        effective_limitation = (
            ev_limitation
            if isinstance(ev_limitation, str) and ev_limitation.strip()
            else ("当前为样本预览或截断结果，不可作为全量计算结论。" if scope_kind == "sample" else None)
        )
        return build_calculation_evidence_ref(
            run_id=effective_run_id,
            graph=g,
            node=node_obj,
            port=output_port,
            plan_digest=plan_digest,
            canvas_version=canvas_version,
            source_versions=src_versions,
            source_refs=refs_map,
            live_rule_versions=live_rule_versions,
            scope_kind=scope_kind,
            sample_limitation=effective_limitation,
            suppressed=suppressed,
            small_groups=small_groups,
            min_group_size=min_group_size,
            max_caliber_entries=max_caliber,
        )

    for output in result.nodes:
        index, node = nodes[output.node_id]
        if output.schema_only:
            continue
        if isinstance(node, AggregateNode):
            # 不从别名推断指标。只取引擎生成的聚合列，任何隐藏均关闭整节点数值。
            items: list[Fact] = []
            groups: list[str] = []
            if not output.suppressed:
                if len(output.rows) * len(node.config.measures) > 50:
                    continue
                result.facts.check_rows(output.node_id, output.port, output.rows)
                for group, row in enumerate(output.rows, 1):
                    groups.append(" · ".join("（空）" if row[d] is None else str(row[d]) for d in output.dimensions))
                    for metric, measure in enumerate(node.config.measures, 1):
                        if row[measure.alias] is None:
                            continue
                        # 和卡片共用同次执行的可见事实。render_sentence 会带真实组名和列名，不能作为外发片段。
                        point = result.facts.point(output.node_id, output.port, measure.alias, group - 1)
                        if point.value is None:
                            raise ValueError("汇总事实缺少数值")
                        value = float(point.value) if isinstance(point.value, Decimal) else point.value
                        items.append(Fact(group=group, metric=metric, operation=measure.op, value=value))
            facts = Facts(node=f"N{index}", suppressed=output.suppressed, items=tuple(items))
            lineage = _build_sealed_lineage(
                output.node_id,
                output.port,
                node,
                node_evidence_obj=output.node_evidence,
                suppressed=output.suppressed,
                small_groups=output.small_groups,
                min_group_size=output.min_group_size,
                output_truncated=bool(output.truncated),
                default_scope="full",
                max_caliber=8,
            )
            receipt = Receipt(
                expires=expires,
                facts=facts,
                groups=tuple(groups),
                aliases=tuple(m.alias for m in node.config.measures) if not output.suppressed else (),
                lineage=lineage,
            )
            # 优先保留完整 groups 与完整 lineage；若超 8192 字符，先瘦身口径文本但绝不降为 lineage=None 或丢弃来源；
            # 若保留 groups 仍放不下最小完整血缘，则省略 groups 回退原始序号并重新优先尝试完整血缘。
            chosen_token: str | None = None
            lineage_candidates = _shrink_lineage_variants(lineage)
            for candidate_groups in (tuple(groups), None):
                for candidate_lineage in lineage_candidates:
                    receipt.groups = candidate_groups
                    receipt.lineage = candidate_lineage
                    token = receipt.seal(box, aad)
                    if len(token) <= MAX_EVIDENCE_LENGTH:
                        chosen_token = token
                        break
                if chosen_token is not None:
                    break
            output.evidence = chosen_token
            continue

        # 非汇总节点：仅非涉人、非临时 Excel、策略允许样本/明细且非图表的未抑制结果签发已脱敏有界样本/明细凭据。
        if (
            isinstance(node, ChartNode)
            or output.suppressed
            or output.node_id in person_set
            or output.node_id in excel_set
            or output.node_id in row_slice_denied_set
            or not output.rows
        ):
            continue
        dim_set = set(output.dimensions)
        visible_cols = [c for c in output.columns if c not in hidden_set]
        if not visible_cols:
            continue
        col_roles: dict[str, Literal["dimension", "measure"]] = {
            c: ("dimension" if c in dim_set else "measure") for c in visible_cols
        }
        total_rows = max(int(output.row_count or 0), len(output.rows))
        row_lineage = _build_sealed_lineage(
            output.node_id,
            output.port,
            node,
            node_evidence_obj=output.node_evidence,
            suppressed=output.suppressed,
            small_groups=output.small_groups,
            min_group_size=output.min_group_size,
            output_truncated=bool(output.truncated),
            default_scope="sample",
            max_caliber=6,
        )
        sealed_token: str | None = None
        row_lineage_variants = _shrink_lineage_variants(row_lineage)
        for max_r, max_b in _ROW_SLICE_TRY_LIMITS:
            cleaned_rows, byte_trunc = sanitize_rows_for_sealed_storage(
                rows=output.rows,
                visible_columns=visible_cols,
                hidden_columns=hidden_set,
                masked_columns=masked_columns,
                max_rows=max_r,
                max_bytes=max_b,
            )
            if not cleaned_rows:
                continue
            for candidate_lineage in row_lineage_variants:
                row_receipt = Receipt(
                    expires=expires,
                    facts=None,
                    row_slice=SealedRowSlice(
                        node=f"N{index}",
                        total_rows=total_rows,
                        columns=col_roles,
                        rows=cleaned_rows,
                        byte_truncated=byte_trunc,
                    ),
                    lineage=candidate_lineage,
                )
                candidate_token = row_receipt.seal(box, aad)
                if len(candidate_token) <= MAX_EVIDENCE_LENGTH:
                    sealed_token = candidate_token
                    break
            if sealed_token is not None:
                break
        output.evidence = sealed_token


def open_evidence(token: str, box: SecretBox, aad: bytes, clock: UtcClock) -> Receipt:
    try:
        raw = base64.b64decode(token, altchars=b"-_", validate=True)
        wire = _ReceiptWire.model_validate_json(box.decrypt(raw, aad=aad))
        lineage = _decompress_lineage(wire.lineage_z) if wire.lineage_z is not None else None
        receipt = Receipt(
            expires=wire.expires,
            facts=wire.facts,
            groups=wire.groups,
            aliases=wire.aliases,
            row_slice=wire.row_slice,
            lineage=lineage,
        )
        if receipt.expires > read_clock(clock):
            return receipt
    except ValueError, SecretBoxDecryptError, zlib.error:
        raise AppError(ErrorCode.VALIDATION_FAILED, "汇总依据无效或权限已变更，请重新运行节点") from None
    raise AppError(ErrorCode.VALIDATION_FAILED, "汇总依据已过期，请重新运行节点")
