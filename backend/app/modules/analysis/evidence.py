"""只从已执行的保护汇总构造短时凭据，不存储行、不再次执行。"""

import base64
import json
import math
import time
from uuid import UUID

from pydantic import BaseModel

from app.ai.analysis import Fact, Facts
from app.auth import TenantContext
from app.core.errors import AppError, ErrorCode
from app.core.secret_box import SecretBox, SecretBoxDecryptError
from app.engine.analytics.nodes import AggregateNode
from app.engine.analytics.plan import Plan
from app.modules.analysis.schemas import AnalysisResult


class Receipt(BaseModel):
    expires: float
    facts: Facts


def binding(
    ctx: TenantContext, canvas_id: UUID, version: int, dataset_id: UUID, dataset_version: int, threshold: int
) -> bytes:
    grants = ctx.grants.raw
    # 除策略版本外绑定实际逐域授权，覆盖临时授权到期和套餐变化。
    domains = [(str(d), grants.domain_grant(d)) for d in sorted(grants.domain_ids, key=str)]
    domains.append(("self", grants.self_grant))
    scope = [(key, sorted(g.permissions), sorted(g.field_levels.items())) for key, g in domains]
    return json.dumps(
        [
            "analysis-facts-v1",
            str(ctx.tenant_id),
            str(ctx.account_id),
            str(ctx.employee_id),
            str(ctx.session_id),
            ctx.session_version,
            str(canvas_id),
            version,
            str(dataset_id),
            dataset_version,
            threshold,
            ctx.grants.policy_version,
            sorted(ctx.plan_permissions),
            scope,
        ]
    ).encode()


def attach_evidence(result: AnalysisResult, plan: Plan, box: SecretBox, aad: bytes) -> None:
    nodes = {n.id: (i, n) for i, n in enumerate(plan.nodes, 1)}
    for output in result.nodes:
        index, node = nodes[output.node_id]
        if output.schema_only or not isinstance(node, AggregateNode):
            continue
        # 不从别名推断指标。只取引擎生成的聚合列，任何隐藏均关闭整节点数值。
        items: list[Fact] = []
        if not output.suppressed:
            if len(output.rows) * len(node.config.measures) > 50:
                continue
            for group, row in enumerate(output.rows, 1):
                for metric, measure in enumerate(node.config.measures, 1):
                    value = row[measure.alias]
                    if isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value):
                        items.append(Fact(group=group, metric=metric, operation=measure.op, value=value))
        facts = Facts(node=f"N{index}", suppressed=output.suppressed, items=tuple(items))
        receipt = Receipt(expires=time.time() + 300, facts=facts)
        output.evidence = base64.urlsafe_b64encode(box.encrypt(receipt.model_dump_json(), aad=aad)).decode()


def open_evidence(token: str, box: SecretBox, aad: bytes) -> Facts:
    try:
        raw = base64.b64decode(token, altchars=b"-_", validate=True)
        receipt = Receipt.model_validate_json(box.decrypt(raw, aad=aad))
        if receipt.expires > time.time():
            return receipt.facts
    except ValueError, SecretBoxDecryptError:
        raise AppError(ErrorCode.VALIDATION_FAILED, "汇总依据无效，请重新运行节点") from None
    raise AppError(ErrorCode.VALIDATION_FAILED, "汇总依据已过期，请重新运行节点")
