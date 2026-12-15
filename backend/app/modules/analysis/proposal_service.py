"""提案只属于发起人的分析会话。只有 receive_proposal 是工具，其余入口由流终帧或用户操作调用。"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.analysis import PROPOSAL_INTENTS, PROPOSE, AnalysisTurn, AssistantInput, Catalog, Dataset, draft_kind
from app.ai.gateway import resolve_scene_route
from app.ai.proposal import DraftCode, ProposalBatch, Proposed
from app.ai.quota import shanghai_month_start
from app.auth import TenantAuditAction, TenantContext, write_tenant_audit
from app.auth.guard import UtcClock, enter_tenant_write_guard, read_clock
from app.auth.permissions import AI_ASSISTANT_USE, ANALYSIS_CANVAS_MANAGE, ANALYSIS_DATASET_READ, ANALYSIS_PYTHON_AUTHOR
from app.auth.tenant_audit import TenantAuditActorType, TenantAuditOutcome
from app.core.errors import AppError, ErrorCode
from app.core.secret_box import SecretBox
from app.core.settings import Settings
from app.db.ai_enums import AiKeySource, AiScene
from app.db.platform.ai import AiQuotaMonth
from app.db.tenant.ai import AiConversation, AnalysisProposal
from app.db.tenant.analysis import AnalysisCanvas, AnalysisDataset, AnalysisDraft
from app.engine.analytics.nodes import DatasetNode, PythonNode, SqlNode
from app.engine.analytics.plan import Plan
from app.modules.analysis import proposal, runs, validation
from app.modules.analysis import schemas as dto


async def known_drafts(ctx: TenantContext, db: AsyncSession, plan: Plan, *, sql_only: bool = False) -> set[str]:
    try:
        fingerprints = {
            n.id: proposal.code_fingerprint(n)
            for n in plan.nodes
            if isinstance(n, SqlNode) or (not sql_only and isinstance(n, PythonNode))
        }
    except ValueError as exc:
        raise AppError(ErrorCode.VALIDATION_FAILED, "请检查代码语法") from exc
    if not fingerprints:
        return set()
    found = set(
        await db.scalars(
            sa.select(AnalysisProposal.code_fingerprint).where(
                AnalysisProposal.account_id == ctx.account_id,
                AnalysisProposal.code_fingerprint.in_(list(fingerprints.values())),
            )
        )
    )
    return {key for key, value in fingerprints.items() if value in found}


async def receive_proposal(
    turn: AnalysisTurn | None, batch: ProposalBatch | DraftCode, tool: str = PROPOSE
) -> Proposed:
    if turn is None or turn.intent not in PROPOSAL_INTENTS or turn.proposal_tool != tool:
        raise AppError(ErrorCode.PERMISSION_DENIED, "当前问题不可提出改动")
    await turn.check()
    # 同轮并发工具只接收一个批次，任何不同的第二批均使整轮失败。
    if turn.batch is not None and turn.batch != batch:
        raise AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "同轮提案冲突")
    turn.batch = batch
    return Proposed()


def _conflict() -> AppError:
    return AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "提案与当前草稿或权限不符，请重新提问")


def _confirmed_department_column(definition: dto.DatasetDefinition) -> str | None:
    if definition.kind == "employees":
        return "department_name"
    if definition.kind == "departments":
        return "name"
    if definition.external and definition.external.person_related:
        return "department_name"
    return None


async def proposal_input(
    ctx: TenantContext, db: AsyncSession, canvas_id: UUID | None, base: dto.ProposalBase, *, lock: bool = False
) -> tuple[Catalog, str | None, proposal.Vocabulary]:
    if ctx.is_support_session or ctx.is_service_account or ctx.session_id is None:
        raise AppError(ErrorCode.PERMISSION_DENIED, "仅限本人分析会话")
    for permission in (AI_ASSISTANT_USE, ANALYSIS_DATASET_READ, ANALYSIS_CANVAS_MANAGE):
        validation.require_permission(ctx, permission)
    draft = base.draft
    if draft.canvas_id != canvas_id:
        raise _conflict()
    if lock and canvas_id:
        await db.get(AnalysisCanvas, canvas_id, with_for_update={"read": True})
    from app.auth.analysis_access import evaluate_dataset_access

    base_canvas = await validation.draft_base(ctx, db, draft)
    target_project_id = base_canvas.project_id if base_canvas is not None else None
    # 与正式保存、自动保存保持相同锁序：画布、按编号排序的数据集、个人草稿。
    versions = base.dataset_versions
    await validation.check_draft_sources(ctx, db, versions, lock=lock, project_id=target_project_id)
    query = sa.select(AnalysisDraft.revision).where(*validation.draft_owner(ctx, canvas_id))
    revision = await db.scalar(query.with_for_update(read=True) if lock else query)
    if revision != base.draft_revision:
        raise _conflict()
    columns: dict[str, str] = {}
    datasets = []
    graph = draft.definition
    refs = {n.id: f"N{i}" for i, n in enumerate(graph.nodes, 1)}
    if base.anchor and base.anchor not in refs:
        raise _conflict()
    roots: dict[UUID, list[str]] = {key: [] for key in versions}
    if graph.nodes:
        plan = Plan.model_validate(graph.model_dump())
        if plan.dataset_ids != versions.keys():
            raise _conflict()
        if base.anchor and not any(
            p.name == base.anchor_port for n in plan.nodes if n.id == base.anchor for p in n.info.outputs
        ):
            raise _conflict()
        for node in plan.nodes:
            if isinstance(node, DatasetNode):
                roots[node.config.dataset_id].append(refs[node.id])
    department_ref: str | None = None
    for index, key in enumerate([base.dataset_id, *sorted(versions.keys() - {base.dataset_id})], 1):
        row = await db.get(AnalysisDataset, key)
        if not row or row.version != versions[key]:
            raise _conflict()
        definition = dto.DatasetDefinition.model_validate(row.definition)
        binding = definition.external
        all_cols = validation.all_columns_for_definition(definition)
        policy_access = await evaluate_dataset_access(
            db,
            ctx=ctx,
            dataset=row,
            target_project_id=target_project_id,
            required_operation="read",
            all_columns=all_cols,
        )
        if not policy_access.allowed:
            raise _conflict()
        fields = validation.visible_fields_for_definition(definition, policy_access=policy_access)
        if not fields:
            raise _conflict()
        code = f"D{index}"
        names = {f"F{i}": name for i, name in enumerate(fields, 1)}
        columns.update({f"{code}.{ref}": name for ref, name in names.items()})
        if index == 1:
            columns.update(names)
            dept_column = _confirmed_department_column(definition)
            if dept_column is not None:
                department_ref = next((ref for ref, name in names.items() if name == dept_column), None)
        datasets.append(
            Dataset(
                code=code,
                columns={k: fields[v] for k, v in names.items()},
                protected=binding.person_related if binding else definition.kind == "employees",
                roots=tuple(roots[key]),
            )
        )
    catalog = Catalog.model_validate(
        {
            "datasets": tuple(datasets),
            "types": tuple(
                s.type for s in validation.node_types(ctx).items if s.can_add and s.type not in {"sql", "python"}
            ),
            "nodes": {refs[n.id]: n.type for n in graph.nodes},
            "edges": tuple((refs[e.source], refs[e.target]) for e in graph.edges),
        }
    )
    columns["M1"] = "total"
    parameters = {f"P{i}": p.name for i, p in enumerate(draft.parameters, 1)}
    return (
        catalog,
        refs.get(base.anchor or ""),
        proposal.Vocabulary(
            columns,
            parameters,
            any(d.protected for d in datasets),
            department_ref=department_ref,
            primary_protected=datasets[0].protected,
        ),
    )


async def _validate(
    ctx: TenantContext,
    db: AsyncSession,
    base: dto.ProposalBase,
    changes: list[proposal.Change],
    box: SecretBox,
    settings: Settings,
    protected: bool,
    tracker: runs.RunTracker,
) -> tuple[Plan, dto.DraftValidation]:
    graph = proposal.rebuild(base, changes)
    candidate = dto.DraftContent.model_validate(
        {**base.draft.model_dump(), "definition": graph, "dataset_versions": base.dataset_versions}
    )
    _, plan, stats = await validation.validate_candidate(ctx, db, candidate, box, settings, inference=tracker)
    # 候选图自身的配置或连线错误与基线并发变更分开。基线由 proposal_input 在推导前和发布锁内复核。
    if stats.issues:
        raise validation.invalid_plan(stats.issues)
    if not plan or plan.dataset_ids != base.dataset_versions.keys():
        raise AppError(ErrorCode.VALIDATION_FAILED, "提案必须使用当前草稿的数据集")
    if protected and not any(n.info.privacy == "protect" for n in plan.nodes):
        raise AppError(ErrorCode.VALIDATION_FAILED, "涉人提案必须包含保护汇总")
    return plan, stats


async def _audit(db: AsyncSession, row: AnalysisProposal, failure: str | None = None) -> None:
    await write_tenant_audit(
        db,
        action=TenantAuditAction.AI_ANALYSIS_PROPOSAL,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=row.account_id,
        actor_employee_id=row.employee_id,
        outcome=TenantAuditOutcome.DENIED if failure else TenantAuditOutcome.ALLOWED,
        denied_reason=failure,
        target_type="analysis_proposal",
        target_id=row.id,
        detail={
            "run_id": str(row.run_id),
            "proposal_id": str(row.id),
            "state": row.state,
            "op_count": len(row.operations),
            "digest": row.candidate_digest,
            "base_digest": row.base_digest,
            **({"old_version": row.base_version} if row.base_version else {}),
            **(
                {"new_version": row.saved_version, "canvas_id": str(row.saved_canvas_id)}
                if row.saved_version and not failure
                else {}
            ),
            **({"failure_code": failure} if failure else {}),
        },
    )


async def node_input(
    ctx: TenantContext, db: AsyncSession, base: dto.ProposalBase, turn: AnalysisTurn, box: SecretBox, settings: Settings
) -> None:
    kind = draft_kind(turn.intent)
    if not kind:
        return
    if kind == "python":
        validation.require_permission(ctx, ANALYSIS_PYTHON_AUTHOR)
    graph = base.draft.definition
    selected = next((n for n in graph.nodes if n.id == base.anchor), None)
    if not selected:
        raise AppError(ErrorCode.VALIDATION_FAILED, "请选择要起草的节点或上游端口")
    source, port = selected.id, base.anchor_port
    if selected.type == kind:
        edges = [e for e in graph.edges if e.target == selected.id and e.target_port == "main"]
        if len(edges) != 1:
            raise _conflict()
        source, port = edges[0].source, edges[0].source_port
    _, _, stats = await validation.validate_candidate(ctx, db, base.draft, box, settings)
    result = next((n for n in stats.nodes if n.node_id == source and n.port == port), None)
    upstream = stats._ports.get((source, port)) if port else None
    if not result or not upstream:
        raise AppError(ErrorCode.VALIDATION_FAILED, "请先补全上游节点")
    columns = result.columns
    if kind == "formula" and upstream.person_related:
        if not upstream.protected:
            raise AppError(ErrorCode.VALIDATION_FAILED, "涉人公式须先按部门保护汇总")
        columns = {name: dtype for name, dtype in columns.items() if name in upstream.shape.view.measures}
        if not columns:
            raise AppError(ErrorCode.VALIDATION_FAILED, "请选择含有汇总度量的输入端口")
    turn.input_names = tuple(columns)
    turn.node_input = AssistantInput.model_validate(
        {
            "kind": kind,
            "protected": upstream.person_related,
            "columns": {
                f"F{i}": (
                    "number"
                    if dtype.startswith(("Int", "UInt", "Float", "Decimal"))
                    else "date"
                    if dtype.startswith("Date")
                    else "text"
                    if dtype == "String"
                    else "boolean"
                    if dtype == "Boolean"
                    else "other"
                )
                for i, dtype in enumerate(columns.values(), 1)
            },
        }
    )


@dataclass(frozen=True)
class Inferred:
    plan: Plan
    stats: dto.DraftValidation
    changes: list[proposal.Change]
    vocabulary: proposal.Vocabulary
    digest: str


async def infer(
    ctx: TenantContext,
    db: AsyncSession,
    base: dto.ProposalBase,
    changes: list[proposal.Change],
    vocabulary: proposal.Vocabulary,
    box: SecretBox,
    settings: Settings,
) -> Inferred:
    # 名额的登记与释放各自提交短事务。调用方尚未进入写守卫或持有任何行锁。
    await db.rollback()
    async with runs.RunTracker(
        ctx, db, uuid4(), validation.analysis_limits(ctx), base.draft.canvas_id, candidate=True
    ) as tracker:
        plan, stats = await _validate(ctx, db, base, changes, box, settings, vocabulary.protected, tracker)
        return Inferred(plan, stats, changes, vocabulary, proposal.candidate_digest(plan, base.draft.parameters))


async def prepare_proposal(
    ctx: TenantContext, db: AsyncSession, base: dto.ProposalBase, turn: AnalysisTurn, box: SecretBox, settings: Settings
) -> Inferred:
    catalog, anchor, vocabulary = await proposal_input(ctx, db, base.draft.canvas_id, base)
    if (catalog, anchor) != (turn.catalog, turn.anchor):
        raise _conflict()
    if isinstance(turn.batch, DraftCode) and turn.node_input:
        if turn.node_input.kind == "python":
            validation.require_permission(ctx, ANALYSIS_PYTHON_AUTHOR)
        changes = proposal.draft_changes(base, turn.batch, turn.node_input, turn.input_names)
    elif isinstance(turn.batch, ProposalBatch):
        changes = proposal.normalize(base, turn.batch, vocabulary, branch=turn.intent == "branch", intent=turn.intent)
    else:
        raise _conflict()
    return await infer(ctx, db, base, changes, vocabulary, box, settings)


async def publish_proposal(
    ctx: TenantContext,
    db: AsyncSession,
    conversation_id: UUID,
    run_id: UUID,
    base: dto.ProposalBase,
    turn: AnalysisTurn,
    checked: Inferred,
    now: datetime,
) -> UUID:
    conv = await db.get(AiConversation, conversation_id, with_for_update=True)
    if not conv or conv.active_run_id != run_id or conv.deleted_at or conv.scene != AiScene.ANALYSIS_CHAT:
        raise _conflict()
    if turn.batch is None:
        raise _conflict()
    catalog, anchor, vocabulary = await proposal_input(ctx, db, conv.canvas_id, base, lock=True)
    if (catalog, anchor) != (turn.catalog, turn.anchor):
        raise _conflict()
    # 锁内只重放已校验操作，对比当前基线重建的定义，不生成第二批节点编号或启动进程。
    changes = checked.changes
    plan = Plan.model_validate(proposal.rebuild(base, changes).model_dump())
    if vocabulary != checked.vocabulary or checked.digest != proposal.candidate_digest(plan, base.draft.parameters):
        raise _conflict()
    if any(isinstance(n, PythonNode) for n in plan.nodes):
        validation.require_permission(ctx, ANALYSIS_PYTHON_AUTHOR)
    updated = {c.after.id for c in changes if isinstance(c.after, dto.DraftNode)}
    code = next((n for n in plan.nodes if n.id in updated and isinstance(n, PythonNode | SqlNode)), None)
    row = AnalysisProposal(
        run_id=run_id,
        conversation_id=conversation_id,
        turn_id=base.turn_id,
        account_id=ctx.account_id,
        employee_id=ctx.employee_id,
        session_id=ctx.session_id,
        session_version=ctx.session_version,
        policy_version=ctx.grants.policy_version,
        canvas_id=conv.canvas_id,
        base_version=base.draft.version,
        base_digest=proposal.base_digest(base),
        candidate_digest=checked.digest,
        code_fingerprint=proposal.code_fingerprint(code) if code else None,
        operations=[c.model_dump(mode="json") for c in changes],
        state="ready",
        expires_at=now + timedelta(minutes=15),
    )
    db.add(row)
    await db.flush()
    await _audit(db, row)
    return row.id


def _owner(ctx: TenantContext) -> tuple[sa.ColumnElement[bool], ...]:
    return (
        AnalysisProposal.account_id == ctx.require_human_account_id(),
        AnalysisProposal.employee_id == ctx.employee_id,
        AnalysisProposal.session_id == ctx.session_id,
        AnalysisProposal.session_version == ctx.session_version,
    )


async def review_proposal(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    conversation_id: UUID,
    payload: dto.ProposalRequest,
    box: SecretBox,
    settings: Settings,
    clock: UtcClock,
) -> dto.ProposalReview:
    base, action = payload.base, payload.action
    query = (
        sa.select(AnalysisProposal)
        .join(AiConversation)
        .where(
            *_owner(ctx),
            AnalysisProposal.conversation_id == conversation_id,
            AnalysisProposal.turn_id == base.turn_id,
            AiConversation.scene == AiScene.ANALYSIS_CHAT,
            AiConversation.deleted_at.is_(None),
            AiConversation.account_id == ctx.account_id,
            AiConversation.employee_id == ctx.employee_id,
        )
    )
    checked = None
    if action in {"inspect", "accept"}:
        snapshot = await db.scalar(query)
        if (
            snapshot
            and snapshot.state in {"ready", "accepted"}
            and snapshot.expires_at > read_clock(clock)
            and snapshot.base_digest == proposal.base_digest(base)
            and snapshot.policy_version == ctx.grants.policy_version
        ):
            try:
                _, _, vocabulary = await proposal_input(ctx, db, snapshot.canvas_id, base)
                changes = [proposal.Change.model_validate(c) for c in snapshot.operations]
                checked = await infer(ctx, db, base, changes, vocabulary, box, settings)
            except (AppError, ValueError, KeyError) as exc:
                if isinstance(exc, AppError) and exc.code not in {
                    ErrorCode.VALIDATION_FAILED,
                    ErrorCode.PERMISSION_DENIED,
                    ErrorCode.OBJECT_VERSION_CONFLICT,
                    ErrorCode.NOT_FOUND,
                }:
                    raise
        await db.rollback()
    ctx = (await enter_tenant_write_guard(ctx, platform, db, required_permission=AI_ASSISTANT_USE, clock=clock)).ctx
    row = await db.scalar(query.with_for_update().execution_options(populate_existing=True))
    if not row or ctx.is_support_session or (payload.proposal_id and payload.proposal_id != row.id):
        raise AppError(ErrorCode.NOT_FOUND, "未找到本人提案")
    if action != "inspect" and row.decision_id and row.decision_id != payload.decision_id:
        raise _conflict()
    plan = stats = None
    previous = row.state
    failure = None
    if previous in {"ready", "accepted"} and row.expires_at <= read_clock(clock):
        row.state, failure = "expired", "expired"
    elif action in {"reject", "cancel"}:
        target = "rejected" if action == "reject" else "cancelled"
        if previous not in {"ready", target} and not (action == "cancel" and previous == "accepted"):
            raise _conflict()
        row.state = target
    elif action == "applied_local":
        if previous not in {"accepted", "applied_local"} or proposal.base_digest(base) != row.base_digest:
            raise _conflict()
        row.state = "applied_local"
    elif previous in {"ready", "accepted"}:
        try:
            if row.base_digest != proposal.base_digest(base) or row.policy_version != ctx.grants.policy_version:
                raise _conflict()
            _, _, vocabulary = await proposal_input(ctx, db, row.canvas_id, base, lock=True)
            changes = [proposal.Change.model_validate(c) for c in row.operations]
            if not checked or checked.vocabulary != vocabulary or checked.changes != changes:
                raise _conflict()
            plan, stats = checked.plan, checked.stats
            if any(isinstance(n, PythonNode) for n in plan.nodes):
                validation.require_permission(ctx, ANALYSIS_PYTHON_AUTHOR)
            if row.candidate_digest != checked.digest:
                raise _conflict()
        except (AppError, ValueError, KeyError) as exc:
            # 隔离进程或资源暂不可用不代表基线已变更，原样返回错误，允许重新复核。
            if isinstance(exc, AppError) and exc.code in {
                ErrorCode.ANALYSIS_ISOLATION,
                ErrorCode.ANALYSIS_TIMEOUT,
                ErrorCode.ANALYSIS_LIMIT,
                ErrorCode.INTERNAL_ERROR,
            }:
                raise
            row.state, failure = "conflict", exc.code.value if isinstance(exc, AppError) else "invalid_operation"
            plan = stats = None
        else:
            # 路由或额度暂时不可用时直接返回原错误，保留提案与决定供重试。
            if action == "accept":
                route = await resolve_scene_route(
                    platform,
                    db,
                    tenant_id=ctx.tenant_id,
                    scene=AiScene.ANALYSIS_CHAT,
                    app_env=settings.app_env,
                    secret_box=box,
                )
                if route.requests_per_user_per_minute <= 0:
                    raise AppError(ErrorCode.PERMISSION_DENIED, "分析问答额度不可用")
                if route.key_source == AiKeySource.PLATFORM:
                    consumed = await platform.scalar(
                        sa.select(AiQuotaMonth.used_tokens + AiQuotaMonth.reserved_tokens).where(
                            AiQuotaMonth.tenant_id == ctx.tenant_id,
                            AiQuotaMonth.month == shanghai_month_start(read_clock(clock)),
                        )
                    )
                    if (consumed or 0) >= route.monthly_token_quota:
                        raise AppError(ErrorCode.PERMISSION_DENIED, "分析问答额度已用尽")
                row.state = "accepted"
    elif action != "inspect" and previous != "applied_local":
        raise _conflict()
    if row.state != previous:
        row.decision_id = payload.decision_id
        await _audit(db, row, failure)
    response = dto.ProposalReview.model_validate(
        {
            "proposal_id": row.id,
            "state": row.state,
            "candidate": plan,
            "operation_count": len(row.operations),
            "output_count": len(stats.nodes) if stats else 0,
            "column_count": sum(len(n.columns) for n in stats.nodes) if stats else 0,
        }
    )
    await db.commit()
    return response


async def lock_for_save(ctx: TenantContext, db: AsyncSession, identifier: UUID) -> AnalysisProposal | None:
    # 与审阅一致，提案先于画布上锁，避免提交与并发审阅互等。
    return await db.scalar(
        sa.select(AnalysisProposal).where(*_owner(ctx), AnalysisProposal.id == identifier).with_for_update()
    )


async def link_save(
    ctx: TenantContext, db: AsyncSession, payload: dto.CanvasSave, canvas: AnalysisCanvas, row: AnalysisProposal | None
) -> None:
    if not row:
        # 会话变更和未知编号统一处理，不读取或披露其他会话的提案。
        await write_tenant_audit(
            db,
            action=TenantAuditAction.AI_ANALYSIS_PROPOSAL,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=ctx.require_human_account_id(),
            actor_employee_id=ctx.employee_id,
            outcome=TenantAuditOutcome.DENIED,
            denied_reason="save_link_unavailable",
            target_type="analysis_proposal",
            target_id=payload.proposal_id,
            detail={"proposal_id": str(payload.proposal_id), "failure_code": "save_link_unavailable"},
        )
        return
    if (
        row.state != "applied_local"
        or row.saved_version
        or row.canvas_id != payload.id
        or row.base_version != payload.version
        or row.candidate_digest != proposal.candidate_digest(payload.definition, payload.parameters)
    ):
        await _audit(db, row, "save_link_mismatch")
        return
    row.saved_canvas_id, row.saved_version = canvas.id, canvas.version
    await _audit(db, row)


async def purge_proposals(db: AsyncSession, conversation_id: UUID) -> None:
    for row in await db.scalars(
        sa.select(AnalysisProposal).where(AnalysisProposal.conversation_id == conversation_id).with_for_update()
    ):
        if row.state in {"ready", "accepted"}:
            row.state = "cancelled"
            await _audit(db, row)
        row.operations = []
