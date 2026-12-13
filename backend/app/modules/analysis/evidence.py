"""只从已执行的保护汇总构造短时凭据，不存储行、不再次执行。"""

import base64
import json
from datetime import datetime, timedelta
from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel

from app.ai.analysis import Fact, Facts
from app.auth import TenantContext
from app.auth.guard import UtcClock, read_clock
from app.core.errors import AppError, ErrorCode
from app.core.secret_box import SecretBox, SecretBoxDecryptError
from app.engine.analytics.nodes import AggregateNode
from app.engine.analytics.plan import Plan
from app.modules.analysis.schemas import AnalysisResult

MAX_EVIDENCE_LENGTH = 8192  # 与 AnalysisChatRequest.evidence 的长度限制一致。


class Receipt(BaseModel):
    expires: datetime
    facts: Facts
    # 仅用于本地显示，不能进入 Facts 工具结果或历史。
    groups: tuple[str, ...] | None  # 仅凭据超长时整批省略标签，保留事实原始组号。
    aliases: tuple[str, ...]

    def seal(self, box: SecretBox, aad: bytes) -> str:
        return base64.urlsafe_b64encode(box.encrypt(self.model_dump_json(), aad=aad)).decode()


def binding(
    ctx: TenantContext, canvas_id: UUID, version: int, dataset_versions: dict[UUID, int], threshold: int
) -> bytes:
    grants = ctx.grants.raw
    # 除策略版本外绑定实际逐域授权，覆盖临时授权到期和套餐变化。
    domains = [(str(d), grants.domain_grant(d)) for d in sorted(grants.domain_ids, key=str)]
    domains.append(("self", grants.self_grant))
    scope = [(key, sorted(g.permissions), sorted(g.field_levels.items())) for key, g in domains]
    return json.dumps(
        [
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
    ).encode()


def attach_evidence(result: AnalysisResult, plan: Plan, box: SecretBox, aad: bytes, clock: UtcClock) -> None:
    expires = read_clock(clock) + timedelta(minutes=5)
    nodes = {n.id: (i, n) for i, n in enumerate(plan.nodes, 1)}
    for output in result.nodes:
        index, node = nodes[output.node_id]
        if output.schema_only or not isinstance(node, AggregateNode):
            continue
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
            if len(token) > MAX_EVIDENCE_LENGTH:
                raise ValueError("汇总凭据移除分组标签后仍超过长度上限")
        output.evidence = token


def open_evidence(token: str, box: SecretBox, aad: bytes, clock: UtcClock) -> Receipt:
    try:
        raw = base64.b64decode(token, altchars=b"-_", validate=True)
        receipt = Receipt.model_validate_json(box.decrypt(raw, aad=aad))
        if receipt.expires > read_clock(clock):
            return receipt
    except ValueError, SecretBoxDecryptError:
        raise AppError(ErrorCode.VALIDATION_FAILED, "汇总依据无效，请重新运行节点") from None
    raise AppError(ErrorCode.VALIDATION_FAILED, "汇总依据已过期，请重新运行节点")
