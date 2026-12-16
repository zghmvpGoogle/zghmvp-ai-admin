"""只从已执行的保护汇总或受控脱敏非涉人明细构造短时加密凭据，不落库、不再次执行。"""

import base64
import json
from collections.abc import Collection
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel

from app.ai.analysis import Fact, Facts, NodeCode
from app.auth import TenantContext
from app.auth.guard import UtcClock, read_clock
from app.core.errors import AppError, ErrorCode
from app.core.secret_box import SecretBox, SecretBoxDecryptError
from app.engine.analytics.nodes import AggregateNode, ChartNode
from app.engine.analytics.plan import Plan
from app.modules.analysis.model_payloads import (
    DETAIL_MAX_ROWS,
    sanitize_rows_for_sealed_storage,
)
from app.modules.analysis.schemas import AnalysisResult

MAX_EVIDENCE_LENGTH = 8192  # 与 AnalysisChatRequest.evidence 的长度限制一致。
_ROW_SLICE_TRY_LIMITS = ((DETAIL_MAX_ROWS, 4600), (20, 4200), (10, 3800), (5, 3200))


class SealedRowSlice(BaseModel):
    """封装于短时加密凭据内的已脱敏受控行切片（仅非涉人非临时表格，外发前仍须二次按实时策略消毒编码）。"""

    node: NodeCode
    total_rows: int
    columns: dict[str, Literal["dimension", "measure"]]
    rows: list[dict[str, str | int | float | bool | None]]
    byte_truncated: bool = False


class Receipt(BaseModel):
    expires: datetime
    facts: Facts | None = None
    # 仅用于本地显示，不能进入 Facts 工具结果或历史。
    groups: tuple[str, ...] | None = None  # 仅凭据超长时整批省略标签，保留事实原始组号。
    aliases: tuple[str, ...] = ()
    row_slice: SealedRowSlice | None = None

    def seal(self, box: SecretBox, aad: bytes) -> str:
        return base64.urlsafe_b64encode(box.encrypt(self.model_dump_json(), aad=aad)).decode()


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
) -> None:
    expires = read_clock(clock) + timedelta(minutes=5)
    nodes = {n.id: (i, n) for i, n in enumerate(plan.nodes, 1)}
    person_set = set(person_related_nodes)
    excel_set = set(excel_ancestor_nodes)
    row_slice_denied_set = set(row_slice_denied_nodes)
    hidden_set = set(hidden_columns)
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
            receipt = Receipt(
                expires=expires,
                facts=facts,
                groups=tuple(groups),
                aliases=tuple(m.alias for m in node.config.measures) if not output.suppressed else (),
            )
            token = receipt.seal(box, aad)
            if len(token) > MAX_EVIDENCE_LENGTH:
                receipt.groups = None
                token = receipt.seal(box, aad)
            # 省略组名后仍超长时，仅此节点无法用于问答，保留画布执行结果。
            output.evidence = token if len(token) <= MAX_EVIDENCE_LENGTH else None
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
        sealed_token: str | None = None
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
            )
            candidate_token = row_receipt.seal(box, aad)
            if len(candidate_token) <= MAX_EVIDENCE_LENGTH:
                sealed_token = candidate_token
                break
        output.evidence = sealed_token


def open_evidence(token: str, box: SecretBox, aad: bytes, clock: UtcClock) -> Receipt:
    try:
        raw = base64.b64decode(token, altchars=b"-_", validate=True)
        receipt = Receipt.model_validate_json(box.decrypt(raw, aad=aad))
        if receipt.expires > read_clock(clock):
            return receipt
    except ValueError, SecretBoxDecryptError:
        raise AppError(ErrorCode.VALIDATION_FAILED, "汇总依据无效或权限已变更，请重新运行节点") from None
    raise AppError(ErrorCode.VALIDATION_FAILED, "汇总依据已过期，请重新运行节点")
