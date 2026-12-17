"""提案只属于发起人的分析会话。只有 receive_proposal 是工具，其余入口由流终帧或用户操作调用。"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.analysis import PROPOSAL_INTENTS, PROPOSE, AnalysisTurn, AssistantInput, Catalog, Dataset, draft_kind
from app.ai.gateway import resolve_scene_route
from app.ai.proposal import DraftCode, ProposalBatch, Proposed
from app.ai.quota import shanghai_month_start
from app.auth import TenantAuditAction, TenantContext, write_tenant_audit
from app.auth.guard import UtcClock, enter_tenant_write_guard, read_clock, verify_live_tenant_session
from app.auth.permissions import AI_ASSISTANT_USE, ANALYSIS_CANVAS_MANAGE, ANALYSIS_DATASET_READ, ANALYSIS_PYTHON_AUTHOR
from app.auth.tenant_audit import TenantAuditActorType, TenantAuditOutcome
from app.core.errors import AppError, ErrorCode
from app.core.secret_box import SecretBox
from app.core.settings import Settings
from app.db.ai_enums import AiKeySource, AiScene
from app.db.platform.ai import AiModel, AiPlatformSceneRoute, AiProvider, AiQuotaMonth
from app.db.tenant.ai import AiConversation, AiRun, AiTenantSceneRoute, AnalysisProposal
from app.db.tenant.analysis import AnalysisCanvas, AnalysisDataset, AnalysisDraft, DatasetModelAccessLevel
from app.engine.analytics.nodes import DatasetNode, ExcelConfig, ExcelNode, PythonNode, SqlNode
from app.engine.analytics.plan import Plan
from app.modules.analysis import excel, proposal, runs, validation
from app.modules.analysis import schemas as dto
from app.modules.analysis.model_access import SourceAccessInput, ensure_model_target_authorized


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


def _excel_schema_version_int(columns: dict[str, dto.Classification]) -> int:
    return int(excel.schema_digest(columns)[:8], 16)


async def proposal_input(
    ctx: TenantContext, db: AsyncSession, canvas_id: UUID | None, base: dto.ProposalBase, *, lock: bool = False
) -> tuple[Catalog, str | None, proposal.Vocabulary]:
    if ctx.is_support_session or ctx.is_service_account or ctx.session_id is None:
        raise AppError(ErrorCode.PERMISSION_DENIED, "仅限本人分析会话")
    required_perms = (
        (AI_ASSISTANT_USE, ANALYSIS_CANVAS_MANAGE)
        if base.is_pure_file
        else (AI_ASSISTANT_USE, ANALYSIS_DATASET_READ, ANALYSIS_CANVAS_MANAGE)
    )
    for permission in required_perms:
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
    if versions:
        await validation.check_draft_sources(ctx, db, versions, lock=lock, project_id=target_project_id)
    query = sa.select(AnalysisDraft.revision).where(*validation.draft_owner(ctx, canvas_id))
    revision = await db.scalar(query.with_for_update(read=True) if lock else query)
    if revision != base.draft_revision:
        raise _conflict()
    columns: dict[str, str] = {}
    bindings: dict[str, proposal.ColumnBinding] = {}
    source_versions: dict[str, int] = {}
    source_labels: dict[str, str] = {}
    source_access_inputs: list[SourceAccessInput] = []
    datasets: list[Dataset] = []
    graph = draft.definition
    draft_labels = {n.id: (n.label or "").strip() for n in graph.nodes}
    refs = {n.id: f"N{i}" for i, n in enumerate(graph.nodes, 1)}
    if base.anchor and base.anchor not in refs:
        raise _conflict()
    roots: dict[UUID, list[str]] = {key: [] for key in versions}
    root_node_ids: dict[UUID, list[str]] = {key: [] for key in versions}
    excel_nodes: list[ExcelNode] = []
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
                root_node_ids[node.config.dataset_id].append(node.id)
            elif isinstance(node, ExcelNode) and node.config.columns:
                excel_nodes.append(node)

    department_ref: str | None = None
    primary_source_nodes: tuple[str, ...] = ()

    if base.is_pure_file:
        # 纯文件画布路径：只绑定当前画布已批准的本地文件节点结构，严禁触碰后台无关数据集。
        if not excel_nodes:
            raise _conflict()
        preferred_id = base.source_node_id or (
            base.anchor if any(n.id == base.anchor for n in excel_nodes) else excel_nodes[0].id
        )
        ordered_excel = [n for n in excel_nodes if n.id == preferred_id] + [
            n for n in excel_nodes if n.id != preferred_id
        ]
        if not ordered_excel or ordered_excel[0].id != preferred_id:
            raise _conflict()
        primary_source_nodes = (ordered_excel[0].id,)
        for index, node in enumerate(ordered_excel, 1):
            parsed_cfg = ExcelConfig.model_validate(node.config.model_dump())
            fields = dict(parsed_cfg.columns)
            if not fields:
                raise _conflict()
            code = f"D{index}"
            source_labels[code] = draft_labels.get(node.id) or node.id
            names = {f"F{i}": name for i, name in enumerate(fields, 1)}
            columns.update({f"{code}.{ref}": name for ref, name in names.items()})
            if index == 1:
                columns.update(names)
            for ref, col_name in names.items():
                col_binding = proposal.ColumnBinding(
                    code=f"{code}.{ref}",
                    short_code=ref if index == 1 else None,
                    source_node_id=node.id,
                    dataset_id=None,
                    source_kind="excel",
                    port="output",
                    field_id=col_name,
                    column=col_name,
                    label=col_name,
                    role=fields[col_name],
                )
                bindings[f"{code}.{ref}"] = col_binding
                if index == 1:
                    bindings[ref] = col_binding
            source_versions[f"excel:{node.id}"] = _excel_schema_version_int(fields)
            source_access_inputs.append(
                SourceAccessInput(
                    source_id=f"excel:{node.id}",
                    source_kind="excel",
                    policy_model_access_level=DatasetModelAccessLevel.SCHEMA,
                    has_explicit_policy=True,
                    uses_legacy_object_grants=False,
                    person_related=False,
                )
            )
            datasets.append(
                Dataset(
                    code=code,
                    columns={k: fields[v] for k, v in names.items()},
                    protected=False,
                    roots=(refs[node.id],),
                )
            )
        excluded_types = {"sql", "python", "dataset"}
    else:
        assert base.dataset_id is not None
        primary_source_nodes = tuple(root_node_ids.get(base.dataset_id, ()))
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
            field_meta = validation.field_metadata_for_definition(definition, fields)
            code = f"D{index}"
            source_labels[code] = row.name
            names = {f"F{i}": name for i, name in enumerate(fields, 1)}
            columns.update({f"{code}.{ref}": name for ref, name in names.items()})
            node_id_for_ds = root_node_ids[key][0] if root_node_ids[key] else None
            if index == 1:
                columns.update(names)
                dept_column = _confirmed_department_column(definition)
                if dept_column is not None:
                    department_ref = next((ref for ref, name in names.items() if name == dept_column), None)
            for ref, col_name in names.items():
                meta = field_meta[col_name]
                col_binding = proposal.ColumnBinding(
                    code=f"{code}.{ref}",
                    short_code=ref if index == 1 else None,
                    source_node_id=node_id_for_ds,
                    dataset_id=key,
                    source_kind=definition.kind,
                    port="output",
                    field_id=meta.field_id,
                    column=col_name,
                    label=meta.label,
                    role=fields[col_name],
                )
                bindings[f"{code}.{ref}"] = col_binding
                if index == 1:
                    bindings[ref] = col_binding
            source_versions[f"dataset:{key}"] = row.version
            if definition.file is not None:
                source_versions[f"file_input:{key}"] = definition.file.input_version
            elif definition.derived is not None:
                source_versions[f"derived_input:{key}"] = definition.derived.snapshot_version
            is_person_related = binding.person_related if binding else definition.kind == "employees"
            source_access_inputs.append(
                SourceAccessInput(
                    source_id=f"dataset:{key}",
                    source_kind=definition.kind,
                    policy_model_access_level=policy_access.model_access_level,
                    has_explicit_policy=not policy_access.uses_legacy_object_grants,
                    uses_legacy_object_grants=policy_access.uses_legacy_object_grants,
                    person_related=is_person_related,
                    has_masked_or_hidden_columns=bool(
                        policy_access.masked_columns
                        or policy_access.hidden_columns
                        or policy_access.partially_hidden_columns
                    ),
                )
            )
            datasets.append(
                Dataset(
                    code=code,
                    columns={k: fields[v] for k, v in names.items()},
                    protected=is_person_related,
                    roots=tuple(roots[key]),
                )
            )
        # 若跨源画布同时包含已配置列的本地 Excel 节点，一并纳入来源指纹与字段绑定（不覆盖 D1 主数据集）。
        next_index = len(datasets) + 1
        for node in excel_nodes:
            fields = dict(node.config.columns)
            if not fields:
                continue
            code = f"D{next_index}"
            source_labels[code] = draft_labels.get(node.id) or node.id
            next_index += 1
            names = {f"F{i}": name for i, name in enumerate(fields, 1)}
            columns.update({f"{code}.{ref}": name for ref, name in names.items()})
            for ref, col_name in names.items():
                bindings[f"{code}.{ref}"] = proposal.ColumnBinding(
                    code=f"{code}.{ref}",
                    short_code=None,
                    source_node_id=node.id,
                    dataset_id=None,
                    source_kind="excel",
                    port="output",
                    field_id=col_name,
                    column=col_name,
                    label=col_name,
                    role=fields[col_name],
                )
            source_versions[f"excel:{node.id}"] = _excel_schema_version_int(fields)
            source_access_inputs.append(
                SourceAccessInput(
                    source_id=f"excel:{node.id}",
                    source_kind="excel",
                    policy_model_access_level=DatasetModelAccessLevel.SCHEMA,
                    has_explicit_policy=True,
                    uses_legacy_object_grants=False,
                    person_related=False,
                )
            )
            datasets.append(
                Dataset(
                    code=code,
                    columns={k: fields[v] for k, v in names.items()},
                    protected=False,
                    roots=(refs[node.id],),
                )
            )
        excluded_types = {"sql", "python"}

    catalog = Catalog.model_validate(
        {
            "datasets": tuple(datasets),
            "types": tuple(
                s.type for s in validation.node_types(ctx).items if s.can_add and s.type not in excluded_types
            ),
            "nodes": {refs[n.id]: n.type for n in graph.nodes},
            "edges": tuple((refs[e.source], refs[e.target]) for e in graph.edges),
        }
    )
    columns["M1"] = "total"
    columns["M2"] = "denominator_total"
    columns["M3"] = "ratio"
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
            bindings=bindings,
            primary_source_nodes=primary_source_nodes,
            source_versions=source_versions,
            source_access_inputs=tuple(source_access_inputs),
            source_labels=source_labels,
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
    _, plan, stats = await validation.validate_candidate(
        ctx, db, candidate, box, settings, inference=tracker, release_readonly_before_eval=True
    )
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
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    base: dto.ProposalBase,
    turn: AnalysisTurn,
    box: SecretBox,
    settings: Settings,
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
    # BL-042：零行结构推导纳入并发名额保护，并在进入名额短事务前释放只读事务，避免持锁起子进程。
    if db.in_transaction():
        await db.rollback()
    async with runs.RunTracker(
        ctx,
        db,
        uuid4(),
        validation.analysis_limits(ctx),
        base.draft.canvas_id,
        candidate=True,
        platform=platform,
    ) as tracker:
        _, _, stats = await validation.validate_candidate(
            ctx,
            db,
            base.draft,
            box,
            settings,
            tracker=tracker,
            release_readonly_before_eval=True,
        )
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
    field_bindings: tuple[dto.FieldBindingItem, ...] = ()
    source_versions: dict[str, int] | None = None


async def infer(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    base: dto.ProposalBase,
    changes: list[proposal.Change],
    vocabulary: proposal.Vocabulary,
    box: SecretBox,
    settings: Settings,
) -> Inferred:
    # 名额的登记与释放各自提交短事务。调用方尚未进入写守卫或持有任何行锁。
    await db.rollback()
    async with runs.RunTracker(
        ctx, db, uuid4(), validation.analysis_limits(ctx), base.draft.canvas_id, candidate=True, platform=platform
    ) as tracker:
        plan, stats = await _validate(ctx, db, base, changes, box, settings, vocabulary.protected, tracker)
        bindings = tuple(proposal.extract_field_bindings(changes, vocabulary))
        return Inferred(
            plan,
            stats,
            changes,
            vocabulary,
            proposal.candidate_digest(plan, base.draft.parameters),
            field_bindings=bindings,
            source_versions=dict(vocabulary.source_versions),
        )


async def prepare_proposal(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    base: dto.ProposalBase,
    turn: AnalysisTurn,
    box: SecretBox,
    settings: Settings,
) -> Inferred:
    catalog, anchor, vocabulary = await proposal_input(ctx, db, base.draft.canvas_id, base)
    if (catalog, anchor) != (turn.catalog, turn.anchor):
        raise _conflict()
    if isinstance(turn.batch, DraftCode) and turn.node_input:
        if turn.node_input.kind == "python":
            validation.require_permission(ctx, ANALYSIS_PYTHON_AUTHOR)
        changes = proposal.draft_changes(base, turn.batch, turn.node_input, turn.input_names)
    elif isinstance(turn.batch, ProposalBatch):
        changes = proposal.normalize(
            base,
            turn.batch,
            vocabulary,
            branch=turn.intent == "branch",
            intent=turn.intent,
            target_group_ref=turn.target_group_ref,
            target_measure_ref=turn.target_measure_ref,
            target_operation=turn.target_operation,
            nl_hints=turn.nl_hints,
            fixed_combine=turn.fixed_combine,
            value_literals=turn.value_literals,
        )
    else:
        raise _conflict()
    return await infer(ctx, db, platform, base, changes, vocabulary, box, settings)


def _proposal_metadata_snapshot(
    base: dto.ProposalBase,
    turn: AnalysisTurn,
    checked: Inferred,
) -> dict[str, Any]:
    return {
        "plan_revision": str(base.revision),
        "source_versions": dict(checked.source_versions or checked.vocabulary.source_versions),
        "effective_model_access_level": turn.effective_model_access_level,
        "used_model_id": str(turn.used_model_id) if turn.used_model_id is not None else None,
        "field_bindings": [b.model_dump(mode="json") for b in checked.field_bindings],
    }


def _read_proposal_metadata(run_row: AiRun | None) -> dict[str, Any]:
    if run_row is None or not isinstance(run_row.usage_snapshot, dict):
        return {}
    meta = run_row.usage_snapshot.get("analysis_metadata")
    return meta if isinstance(meta, dict) else {}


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
    run_row = await db.get(AiRun, run_id)
    if run_row is not None:
        existing_snapshot = dict(run_row.usage_snapshot) if isinstance(run_row.usage_snapshot, dict) else {}
        existing_snapshot["analysis_metadata"] = _proposal_metadata_snapshot(base, turn, checked)
        run_row.usage_snapshot = existing_snapshot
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


def _proposal_query(ctx: TenantContext, conversation_id: UUID, turn_id: UUID) -> sa.Select[AnalysisProposal]:
    return (
        sa.select(AnalysisProposal)
        .join(AiConversation)
        .where(
            *_owner(ctx),
            AnalysisProposal.conversation_id == conversation_id,
            AnalysisProposal.turn_id == turn_id,
            AiConversation.scene == AiScene.ANALYSIS_CHAT,
            AiConversation.deleted_at.is_(None),
            AiConversation.account_id == ctx.account_id,
            AiConversation.employee_id == ctx.employee_id,
        )
    )


_VALID_PROPOSAL_MODEL_TIERS = frozenset(
    {
        DatasetModelAccessLevel.SCHEMA.value,
        DatasetModelAccessLevel.SUMMARY.value,
        DatasetModelAccessLevel.SAMPLE.value,
        DatasetModelAccessLevel.DETAIL.value,
    }
)


def _parse_proposal_model_metadata(
    metadata: dict[str, Any],
) -> tuple[UUID | None, DatasetModelAccessLevel | None, bool]:
    """严格解析提案模型元数据；缺失或损坏时严禁默认降为低档，返回 invalid=True 强制拒绝。"""
    if not metadata:
        return None, None, True
    raw_model_id = metadata.get("used_model_id")
    if not isinstance(raw_model_id, str) or not raw_model_id.strip():
        return None, None, True
    try:
        used_model_id = UUID(raw_model_id.strip())
    except ValueError:
        return None, None, True
    raw_level = metadata.get("effective_model_access_level")
    if not isinstance(raw_level, str) or raw_level not in _VALID_PROPOSAL_MODEL_TIERS:
        return used_model_id, None, True
    return used_model_id, DatasetModelAccessLevel(raw_level), False


async def _verify_proposal_model_authorized(
    platform: AsyncSession,
    db: AsyncSession,
    *,
    tenant_id: UUID,
    sources: list[SourceAccessInput] | tuple[SourceAccessInput, ...],
    used_model_id: UUID | None,
    required_level: DatasetModelAccessLevel | None,
    metadata_invalid: bool = False,
) -> None:
    """复核提案实际生成模型（含备选与换路由前的旧模型）及当前场景主模型的实时启用与四档授权。"""
    if metadata_invalid or used_model_id is None or required_level is None:
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "提案的模型授权元数据缺失或无效，旧提案已失效，请重新生成",
            detail={"reason": "proposal_model_metadata_invalid"},
        )
    checked_ids: set[UUID] = set()
    used_row = (
        await platform.execute(
            sa.select(AiModel, AiProvider)
            .join(AiProvider, AiProvider.provider_code == AiModel.provider_code)
            .where(AiModel.id == used_model_id)
            .execution_options(populate_existing=True)
        )
    ).one_or_none()
    if used_row is None:
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "生成该提案的模型已不可用，旧提案已失效，请重新生成",
            detail={"reason": "proposal_model_revoked"},
        )
    used_model, used_provider = used_row
    if not used_model.enabled or not used_provider.enabled:
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "生成该提案的模型或供应商已停用，旧提案已失效，请重新生成",
            detail={"reason": "proposal_model_revoked"},
        )
    ensure_model_target_authorized(
        model_id=used_model.id,
        model_name=used_model.model_name,
        provider_code=used_provider.provider_code.value,
        is_backup=False,
        tenant_id=tenant_id,
        sources=sources,
        purpose="structure_proposal",
        requested_level=required_level,
    )
    checked_ids.add(used_model.id)

    tenant_route = await db.scalar(
        sa.select(AiTenantSceneRoute)
        .where(AiTenantSceneRoute.scene == AiScene.ANALYSIS_CHAT)
        .limit(1)
        .execution_options(populate_existing=True)
    )
    primary_model_id: UUID | None = tenant_route.primary_model_id if tenant_route is not None else None
    if primary_model_id is None:
        platform_route = await platform.scalar(
            sa.select(AiPlatformSceneRoute)
            .where(AiPlatformSceneRoute.scene == AiScene.ANALYSIS_CHAT)
            .limit(1)
            .execution_options(populate_existing=True)
        )
        if platform_route is not None:
            primary_model_id = platform_route.primary_model_id

    if primary_model_id is not None and primary_model_id not in checked_ids:
        primary_row = (
            await platform.execute(
                sa.select(AiModel, AiProvider)
                .join(AiProvider, AiProvider.provider_code == AiModel.provider_code)
                .where(AiModel.id == primary_model_id)
                .execution_options(populate_existing=True)
            )
        ).one_or_none()
        if primary_row is not None:
            pm, pp = primary_row
            if pm.enabled and pp.enabled:
                ensure_model_target_authorized(
                    model_id=pm.id,
                    model_name=pm.model_name,
                    provider_code=pp.provider_code.value,
                    is_backup=False,
                    tenant_id=tenant_id,
                    sources=sources,
                    purpose="structure_proposal",
                    requested_level=DatasetModelAccessLevel.SCHEMA,
                )
            elif used_model_id is None:
                raise AppError(
                    ErrorCode.PERMISSION_DENIED,
                    "当前分析场景主模型已停用，旧提案已失效，请重新生成",
                    detail={"reason": "proposal_model_revoked"},
                )
        elif used_model_id is None:
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "当前分析场景主模型不可用，旧提案已失效，请重新生成",
                detail={"reason": "proposal_model_revoked"},
            )


def _assert_bindings_still_visible(
    raw_bindings: object,
    live_vocab: proposal.Vocabulary,
) -> None:
    """确认提案绑定的全部业务列在当前实时词表中仍可见，杜绝隐藏列绕过 applied_local。"""
    if not isinstance(raw_bindings, list):
        return
    visible_by_node: dict[str, set[str]] = {}
    for binding in live_vocab.bindings.values():
        if binding.source_node_id is not None:
            visible_by_node.setdefault(binding.source_node_id, set()).add(binding.column)
    all_visible = {binding.column for binding in live_vocab.bindings.values()}
    for entry in raw_bindings:
        if not isinstance(entry, dict):
            continue
        col = entry.get("column")
        if not isinstance(col, str) or not col:
            continue
        src_node_id = entry.get("source_node_id")
        if isinstance(src_node_id, str) and src_node_id in visible_by_node:
            if col not in visible_by_node[src_node_id]:
                raise AppError(ErrorCode.PERMISSION_DENIED, "提案引用的部分字段已被隐藏或撤权")
        elif col not in all_visible:
            raise AppError(ErrorCode.PERMISSION_DENIED, "提案引用的部分字段已被隐藏或撤权")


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
    checked = None
    if action in {"inspect", "accept"}:
        # 预执行隔离校验前先核验会话实时状态，避免过期/撤权会话触发隔离进程。
        await verify_live_tenant_session(ctx, platform, now=read_clock(clock))
        snapshot = await db.scalar(_proposal_query(ctx, conversation_id, base.turn_id))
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
                checked = await infer(ctx, db, platform, base, changes, vocabulary, box, settings)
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
    row = await db.scalar(
        _proposal_query(ctx, conversation_id, base.turn_id).with_for_update().execution_options(populate_existing=True)
    )
    if not row or ctx.is_support_session or (payload.proposal_id and payload.proposal_id != row.id):
        raise AppError(ErrorCode.NOT_FOUND, "未找到本人提案")
    if action != "inspect" and row.decision_id and row.decision_id != payload.decision_id:
        raise _conflict()
    plan = stats = None
    previous = row.state
    failure = None
    run_row = await db.get(AiRun, row.run_id)
    metadata = _read_proposal_metadata(run_row)
    saved_source_versions = (
        metadata.get("source_versions") if isinstance(metadata.get("source_versions"), dict) else None
    )
    used_model_id, effective_level, model_metadata_invalid = _parse_proposal_model_metadata(metadata)
    required_model_level = effective_level
    stale_reason: str | None = None
    live_bindings_verified = False
    if previous in {"ready", "accepted"} and row.expires_at <= read_clock(clock):
        row.state, failure = "expired", "expired"
        stale_reason = "提案已超过有效期，请重新生成"
    elif action in {"reject", "cancel"}:
        target = "rejected" if action == "reject" else "cancelled"
        if previous not in {"ready", target} and not (action == "cancel" and previous == "accepted"):
            raise _conflict()
        row.state = target
    elif action == "applied_local":
        if previous not in {"accepted", "applied_local"} or proposal.base_digest(base) != row.base_digest:
            raise _conflict()
        if previous == "accepted":
            # 确认本地应用前再次校验策略版本、实时依赖权限、可见列、来源版本及实际生成模型授权。
            try:
                if row.policy_version != ctx.grants.policy_version:
                    stale_reason = "当前运行者权限策略已变更，旧提案已失效，请重新生成"
                    raise _conflict()
                _, _, live_vocab = await proposal_input(ctx, db, row.canvas_id, base, lock=True)
                if saved_source_versions is not None and live_vocab.source_versions != saved_source_versions:
                    stale_reason = "上游数据集版本或文件输入批次已变更，旧提案已过期，请重新生成"
                    raise _conflict()
                _assert_bindings_still_visible(metadata.get("field_bindings"), live_vocab)
                await _verify_proposal_model_authorized(
                    platform,
                    db,
                    tenant_id=ctx.tenant_id,
                    sources=live_vocab.source_access_inputs,
                    used_model_id=used_model_id,
                    required_level=required_model_level,
                    metadata_invalid=model_metadata_invalid,
                )
            except (AppError, ValueError, KeyError) as exc:
                row.state, failure = "conflict", exc.code.value if isinstance(exc, AppError) else "invalid_operation"
                if stale_reason is None:
                    if isinstance(exc, AppError) and exc.code is ErrorCode.PERMISSION_DENIED:
                        stale_reason = "当前或生成该提案的模型或字段数据访问授权已收回或变更，旧提案已失效，请重新生成"
                    else:
                        stale_reason = "上游画布字段、输入版本或授权已变更，提案已过期，请重新生成"
            else:
                row.state = "applied_local"
                live_bindings_verified = True
        else:
            row.state = "applied_local"
    elif previous in {"ready", "accepted"}:
        try:
            if row.base_digest != proposal.base_digest(base):
                stale_reason = "上游画布结构或字段已变更，旧提案已过期，请重新生成"
                raise _conflict()
            if row.policy_version != ctx.grants.policy_version:
                stale_reason = "当前运行者权限策略已变更，旧提案已失效，请重新生成"
                raise _conflict()
            _, _, vocabulary = await proposal_input(ctx, db, row.canvas_id, base, lock=True)
            if saved_source_versions is not None and vocabulary.source_versions != saved_source_versions:
                stale_reason = "上游数据集版本或文件输入批次已变更，旧提案已过期，请重新生成"
                raise _conflict()
            changes = [proposal.Change.model_validate(c) for c in row.operations]
            if not checked or checked.vocabulary != vocabulary or checked.changes != changes:
                stale_reason = "上游字段或依赖状态已变更，旧提案已过期，请重新生成"
                raise _conflict()
            plan, stats = checked.plan, checked.stats
            if any(isinstance(n, PythonNode) for n in plan.nodes):
                validation.require_permission(ctx, ANALYSIS_PYTHON_AUTHOR)
            if row.candidate_digest != checked.digest:
                stale_reason = "候选画布摘要不匹配，旧提案已过期，请重新生成"
                raise _conflict()
            await _verify_proposal_model_authorized(
                platform,
                db,
                tenant_id=ctx.tenant_id,
                sources=vocabulary.source_access_inputs,
                used_model_id=used_model_id,
                required_level=required_model_level,
                metadata_invalid=model_metadata_invalid,
            )
            live_bindings_verified = True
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
            if stale_reason is None:
                if isinstance(exc, AppError) and exc.code is ErrorCode.PERMISSION_DENIED:
                    stale_reason = "当前或生成该提案的模型或字段数据访问授权已收回或变更，旧提案已失效，请重新生成"
                else:
                    stale_reason = "上游画布字段、输入版本或授权已变更，提案已过期，请重新生成"
            plan = stats = None
            live_bindings_verified = False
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
                try:
                    ensure_model_target_authorized(
                        model_id=route.primary.model_id,
                        model_name=route.primary.model_name,
                        provider_code=route.primary.provider_code.value,
                        is_backup=False,
                        tenant_id=ctx.tenant_id,
                        sources=vocabulary.source_access_inputs,
                        purpose="structure_proposal",
                        requested_level=DatasetModelAccessLevel.SCHEMA,
                    )
                except AppError as exc:
                    row.state, failure = "conflict", exc.code.value
                    stale_reason = "当前模型数据访问授权已收回或变更，旧提案已失效，请重新生成"
                    plan = stats = None
                    live_bindings_verified = False
                else:
                    if route.requests_per_user_per_minute <= 0:
                        raise AppError(
                            ErrorCode.PLAN_LIMIT_EXCEEDED, "分析问答额度不可用，已保留当前画布草稿与审计记录"
                        )
                    if route.key_source == AiKeySource.PLATFORM:
                        consumed = await platform.scalar(
                            sa.select(AiQuotaMonth.used_tokens + AiQuotaMonth.reserved_tokens).where(
                                AiQuotaMonth.tenant_id == ctx.tenant_id,
                                AiQuotaMonth.month == shanghai_month_start(read_clock(clock)),
                            )
                        )
                        if (consumed or 0) >= route.monthly_token_quota:
                            raise AppError(
                                ErrorCode.PLAN_LIMIT_EXCEEDED,
                                "本月平台 AI 配额已用尽，已停止新增调用并保留当前画布与审计记录",
                                detail={
                                    "quota": "ai_monthly_tokens",
                                    "limit": route.monthly_token_quota,
                                    "used": int(consumed or 0),
                                },
                            )
                    row.state = "accepted"
    elif action != "inspect" and previous != "applied_local":
        raise _conflict()
    if row.state != previous:
        row.decision_id = payload.decision_id
        await _audit(db, row, failure)
    is_stale = row.state in {"conflict", "expired"}
    if is_stale and stale_reason is None:
        stale_reason = (
            "提案已超过有效期，请重新生成"
            if row.state == "expired"
            else "上游画布字段、输入版本或授权已变更，提案已过期，请重新生成"
        )
    # 失效、冲突或未做实时词表校验的终态提案严禁回传 field_bindings 等旧元数据，杜绝隐藏列名泄露。
    expose_metadata = live_bindings_verified and row.state in {"ready", "accepted", "applied_local"}
    if expose_metadata:
        raw_bindings = metadata.get("field_bindings")
        field_bindings = (
            [dto.FieldBindingItem.model_validate(item) for item in raw_bindings]
            if isinstance(raw_bindings, list)
            else list(checked.field_bindings)
            if checked
            else []
        )
        out_source_versions = (
            saved_source_versions
            if saved_source_versions is not None
            else dict(checked.source_versions or {})
            if checked
            else {}
        )
        out_effective_level = effective_level
        out_used_model_id = used_model_id
    else:
        plan = None
        stats = None
        field_bindings = []
        out_source_versions = {}
        out_effective_level = None
        out_used_model_id = None
    raw_plan_rev = metadata.get("plan_revision")
    plan_revision = UUID(raw_plan_rev) if isinstance(raw_plan_rev, str) and raw_plan_rev else base.revision
    response = dto.ProposalReview.model_validate(
        {
            "proposal_id": row.id,
            "state": row.state,
            "candidate": plan,
            "operation_count": len(row.operations),
            "output_count": len(stats.nodes) if stats else 0,
            "column_count": sum(len(n.columns) for n in stats.nodes) if stats else 0,
            "stale": is_stale,
            "stale_reason": stale_reason,
            "plan_revision": plan_revision,
            "source_versions": out_source_versions,
            "effective_model_access_level": out_effective_level,
            "used_model_id": out_used_model_id,
            "field_bindings": field_bindings,
            "fact_citations": [],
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
