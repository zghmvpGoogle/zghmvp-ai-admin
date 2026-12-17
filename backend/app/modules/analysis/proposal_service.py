"""提案只属于发起人的分析会话。只有 receive_proposal 是工具，其余入口由流终帧或用户操作调用。"""

import ast
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.analysis import (
    PROPOSAL_INTENTS,
    PROPOSE,
    AnalysisTurn,
    AssistantInput,
    Catalog,
    CodeOperationHint,
    Dataset,
    DiagnosticErrorCode,
    draft_kind,
    explain_kind,
)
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
from app.db.tenant.ai import AiConversation, AiTenantSceneRoute, AnalysisProposal
from app.db.tenant.analysis import AnalysisCanvas, AnalysisDataset, AnalysisDraft, DatasetModelAccessLevel
from app.engine.analytics.nodes import DatasetNode, ExcelConfig, ExcelNode, PythonNode, SqlNode
from app.engine.analytics.plan import Plan
from app.engine.analytics.python_sandbox import PersonReductionError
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
    ctx: TenantContext,
    db: AsyncSession,
    canvas_id: UUID | None,
    base: dto.ProposalBase,
    *,
    lock: bool = False,
    allow_broken_anchor_code: bool = False,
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
    target_project_id = base_canvas.project_id if base_canvas is not None else base.project_id
    # 与正式保存、自动保存保持相同锁序：画布、按编号排序的数据集、个人草稿。
    versions = base.dataset_versions
    if versions:
        await validation.check_draft_sources(ctx, db, versions, lock=lock, project_id=target_project_id)
    query = sa.select(AnalysisDraft.revision).where(
        *validation.draft_owner(ctx, canvas_id, project_id=target_project_id)
    )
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
        raw_graph = graph.model_dump()
        if allow_broken_anchor_code and base.anchor:
            patched_nodes: list[dict[str, Any]] = []
            for raw_node in raw_graph.get("nodes") or []:
                if isinstance(raw_node, dict) and raw_node.get("id") == base.anchor:
                    node_type = raw_node.get("type")
                    raw_cfg = raw_node.get("config") if isinstance(raw_node.get("config"), dict) else {}
                    if node_type == "sql":
                        raw_node = {
                            **raw_node,
                            "config": {
                                "code_source": raw_cfg.get("code_source")
                                if raw_cfg.get("code_source") in ("user", "ai_draft")
                                else "user",
                                "sql": "SELECT count(*) FROM dataset",
                            },
                        }
                    elif node_type == "python":
                        raw_node = {
                            **raw_node,
                            "config": {
                                "code": "def compute(df):\n    return df",
                                "code_source": raw_cfg.get("code_source")
                                if raw_cfg.get("code_source") in ("user", "ai_draft")
                                else "user",
                                **(
                                    {"groups": raw_cfg["groups"]}
                                    if isinstance(raw_cfg.get("groups"), list)
                                    else {"groups": []}
                                ),
                            },
                        }
                    elif node_type == "formula":
                        raw_alias = raw_cfg.get("alias")
                        safe_alias = raw_alias if isinstance(raw_alias, str) and raw_alias.strip() else "calculated"
                        raw_node = {
                            **raw_node,
                            "config": {
                                "alias": safe_alias,
                                "expression": "1",
                            },
                        }
                patched_nodes.append(raw_node)
            raw_graph["nodes"] = patched_nodes
        plan = Plan.model_validate(raw_graph)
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


_SQL_CLAUSE_RE = re.compile(r"\b(SELECT|FROM|WHERE|GROUP\s+BY|HAVING|ORDER\s+BY|LIMIT)\b", re.IGNORECASE)
_SQL_AGG_RE = re.compile(r"\b(COUNT|SUM|AVG|MIN|MAX)\s*\(", re.IGNORECASE)
_SQL_UNSUPPORTED_FIX_RE = re.compile(
    r"\b(WITH|JOIN|UNION|INTERSECT|EXCEPT|OVER\s*\(|CASE\s+WHEN|EXISTS|WINDOW)\b",
    re.IGNORECASE,
)
_FORMULA_FN_RE = re.compile(
    r"\b(if|coalesce|length|year|month|day|round|abs|lower|upper|trim|concat)\s*\(", re.IGNORECASE
)
_FORMULA_CALL_NAME_RE = re.compile(r"\b([a-zA-Z_][a-zA-Z0-9_]*)\s*\(")
_SUPPORTED_FIX_FORMULA_FNS = frozenset({"coalesce", "length", "year", "if"})


def _map_issue_to_diagnostic_code(
    kind: Literal["sql", "python", "formula"], raw_code: str | None
) -> DiagnosticErrorCode:
    """将引擎内部校验问题码映射至严格封闭的 DiagnosticErrorCode 枚举，绝不透传任意原始字符串。"""
    token = (raw_code or "").strip().lower()
    if not token:
        return "validation_failed"
    if "person" in token or "reduction" in token:
        return "sql_person_reduction_required" if kind == "sql" else "python_person_reduction_required"
    if kind == "sql":
        if "column" in token or "field" in token or "unknown" in token:
            return "sql_unknown_column"
        if "forbid" in token or "write" in token or "readonly" in token or "subquery" in token or "alias" in token:
            return "sql_forbidden_statement"
        if "sql" in token or "syntax" in token or "parse" in token:
            return "sql_syntax_error"
        return "validation_failed"
    if kind == "python":
        if "import" in token or "forbid" in token or "unsafe" in token:
            return "python_forbidden_import"
        if "compute" in token:
            return "python_missing_compute"
        if "return" in token:
            return "python_missing_return"
        if "syntax" in token or "parse" in token or "ast" in token:
            return "python_syntax_error"
        if "runtime" in token or "exec" in token:
            return "python_runtime_error"
        return "validation_failed"
    if "column" in token or "field" in token or "unknown" in token:
        return "formula_unknown_column"
    if "zero" in token or "div" in token:
        return "formula_division_by_zero"
    if "type" in token:
        return "formula_type_error"
    if "syntax" in token or "parse" in token or "formula" in token:
        return "formula_syntax_error"
    return "validation_failed"


def _extract_code_fix_semantics(
    *,
    kind: Literal["sql", "python", "formula"],
    code_text: str,
    col_name_to_code: dict[str, str],
) -> tuple[tuple[CodeOperationHint, ...], tuple[str, ...], bool]:
    """在服务端本地提取已有代码的受控结构化意图（仅许可操作枚举与授权 F 代号）并识别不可表达的自定义逻辑。

    返回 `(operation_hints, referenced_column_codes, has_unrecognized_custom_logic)`。
    """
    stripped = code_text.strip()
    if not stripped:
        return (), (), False

    # 仅匹配授权上游列名并即时映射为 F 代号（长名优先，避免子串误匹配），严禁外发未知列名。
    ref_codes: list[str] = []
    for col_name in sorted(col_name_to_code, key=len, reverse=True):
        if col_name and col_name in stripped:
            fcode = col_name_to_code[col_name]
            if fcode not in ref_codes:
                ref_codes.append(fcode)
    ref_codes.sort(key=lambda c: int(c[1:]))

    ops: list[CodeOperationHint] = []

    def _add_op(op: CodeOperationHint) -> None:
        if op not in ops:
            ops.append(op)

    if kind == "sql":
        if _SQL_UNSUPPORTED_FIX_RE.search(stripped) or len(stripped.splitlines()) > 12:
            return tuple(ops), tuple(ref_codes), True
        if re.search(r"\bCOUNT\s*\(", stripped, re.IGNORECASE):
            _add_op("count")
        if re.search(r"\bAVG\s*\(", stripped, re.IGNORECASE):
            _add_op("avg")
        if re.search(r"\bSUM\s*\(", stripped, re.IGNORECASE):
            _add_op("sum")
        if re.search(r"\bMIN\s*\(", stripped, re.IGNORECASE):
            _add_op("min")
        if re.search(r"\bMAX\s*\(", stripped, re.IGNORECASE):
            _add_op("max")
        if re.search(r"\bGROUP\s+BY\b", stripped, re.IGNORECASE):
            _add_op("group_by")
        if re.search(r"\bORDER\s+BY\b", stripped, re.IGNORECASE):
            _add_op("order_by")
        # 含子查询（多于一个 SELECT）或无任何可识别聚合/分组原语时，视为自定义 SQL 逻辑，拒绝盲目改写丢原意。
        if len(re.findall(r"\bSELECT\b", stripped, re.IGNORECASE)) > 1:
            return tuple(ops), tuple(ref_codes), True
        unrecognized = not ops
        return tuple(ops), tuple(ref_codes), unrecognized

    if kind == "python":
        # 过多行数或包含循环/类定义/多函数/条件分支等复杂自定义算法时，明确拒绝盲目覆写。
        if len(stripped.splitlines()) > 12 or re.search(r"\b(for|while|class|try|except|with|lambda)\b", stripped):
            return tuple(ops), tuple(ref_codes), True
        if re.search(r"\*\s*2\b|2\s*\*", stripped):
            _add_op("double")
        if re.search(r"\.mean\s*\(", stripped):
            _add_op("avg")
        if re.search(r"\.sum\s*\(", stripped):
            _add_op("sum")
        if re.search(r"\.count\s*\(|len\s*\(", stripped):
            _add_op("count")
        if re.search(r"\.with_columns\s*\(", stripped):
            _add_op("with_columns")
        if re.search(r"\.group_by\s*\(", stripped):
            _add_op("group_by")
        if not ops and re.search(r"[+\-*/]", stripped):
            _add_op("arithmetic")
        # 若语法可解析且定义了多于一个函数或超过 2 条语句，判定为复杂自定义脚本。
        try:
            tree = ast.parse(stripped)
            defs = [n for n in tree.body if isinstance(n, ast.FunctionDef)]
            if len(defs) > 1 or any(len(fn.body) > 3 for fn in defs):
                return tuple(ops), tuple(ref_codes), True
        except SyntaxError:
            pass
        unrecognized = not ops
        return tuple(ops), tuple(ref_codes), unrecognized

    # kind == "formula"
    called_fns = {m.group(1).lower() for m in _FORMULA_CALL_NAME_RE.finditer(stripped)}
    if called_fns - _SUPPORTED_FIX_FORMULA_FNS:
        return tuple(ops), tuple(ref_codes), True
    if "coalesce" in called_fns:
        _add_op("coalesce_zero")
    if "length" in called_fns:
        _add_op("text_length")
    if "year" in called_fns:
        _add_op("extract_year")
    if re.search(r"\*\s*2\b|2\s*\*", stripped):
        _add_op("double")
    elif re.search(r"[+\-*/]", stripped):
        _add_op("arithmetic")
    unrecognized = not ops
    return tuple(ops), tuple(ref_codes), unrecognized


def _extract_code_text(node_type: str, config: dict[str, Any]) -> str:
    if node_type == "sql":
        raw = config.get("sql")
    elif node_type == "python":
        raw = config.get("code")
    elif node_type == "formula":
        raw = config.get("expression")
    else:
        raw = None
    return raw if isinstance(raw, str) else ""


def _summarize_code_locally(
    *,
    kind: Literal["sql", "python", "formula"],
    node_label: str,
    config: dict[str, Any],
    upstream_columns: tuple[str, ...],
    protected: bool,
    issues: list[dto.Issue],
    diagnostic_error_code: str | None,
) -> str:
    """在服务端本地生成受控代码解释（严禁向外部模型外发原始代码正文或业务行，BL-040 / Q33）。"""
    code_text = _extract_code_text(kind, config).strip()
    kind_title = {"sql": "SQL 节点", "python": "Python 节点", "formula": "公式节点"}[kind]
    lines: list[str] = [f"当前选中节点：{node_label}（{kind_title}）"]
    if upstream_columns:
        shown_cols = "、".join(upstream_columns[:12])
        suffix = f" 等共 {len(upstream_columns)} 列" if len(upstream_columns) > 12 else ""
        lines.append(f"上游授权输入列：{shown_cols}{suffix}。")
    if protected:
        lines.append("安全与隐私约束：上游包含涉人来源，仅允许输出受保护汇总结果，禁止暴露个人明细。")

    if not code_text:
        lines.append("当前节点尚未填写代码，可使用「起草」指令生成候选代码。")
    elif kind == "sql":
        clauses = list(dict.fromkeys(m.group(1).upper().replace("  ", " ") for m in _SQL_CLAUSE_RE.finditer(code_text)))
        aggs = list(dict.fromkeys(m.group(1).upper() for m in _SQL_AGG_RE.finditer(code_text)))
        referenced = [col for col in upstream_columns if col in code_text]
        lines.append(
            f"SQL 结构摘要：共 {len(code_text.splitlines())} 行，"
            f"包含子句 {' / '.join(clauses) if clauses else '基础查询'}"
            + (f"，聚合函数 {'、'.join(aggs)}" if aggs else "")
            + "。"
        )
        if referenced:
            lines.append(f"引用的授权输入列：{'、'.join(referenced[:10])}。")
        lines.append("安全门禁：只读 DuckDB 沙箱执行，每次修改 SQL 须经人工核对并重新计算 SHA-256 签章后方可保存运行。")
    elif kind == "python":
        line_cnt = len(code_text.splitlines())
        try:
            tree = ast.parse(code_text)
            fn_names = [n.name for n in tree.body if isinstance(n, ast.FunctionDef)]
            return_cnt = sum(1 for n in ast.walk(tree) if isinstance(n, ast.Return))
            calls = sorted(
                {n.func.attr for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}
            )
            call_hint = f"，调用算子 {'、'.join(calls[:8])}" if calls else ""
            lines.append(
                f"Python 结构摘要：共 {line_cnt} 行，定义函数 {'、'.join(fn_names) if fn_names else '无'}，"
                f"包含 {return_cnt} 处 return{call_hint}。"
            )
        except SyntaxError as exc:
            lines.append(f"Python 语法解析失败（第 {exc.lineno or '?'} 行存在语法错误），建议点击「修复报错代码」。")
        lines.append("安全门禁：独立隔离沙箱运行，起草或修改 Python 代码须具备分析开发权限并经人工确认。")
    else:
        out_col = str(config.get("alias") or config.get("output_column") or "新列").strip()
        fns = list(dict.fromkeys(m.group(1).lower() for m in _FORMULA_FN_RE.finditer(code_text)))
        referenced = [col for col in upstream_columns if col in code_text]
        fn_hint = f"，使用函数 {'、'.join(fns)}" if fns else ""
        ref_hint = f"，引用列 {'、'.join(referenced[:10])}" if referenced else ""
        lines.append(f"公式结构摘要：输出新列「{out_col}」{fn_hint}{ref_hint}。")

    if issues:
        issue_codes = "、".join(dict.fromkeys(iss.code for iss in issues[:4]))
        first_field = f"（涉及列 {issues[0].field}）" if issues[0].field else ""
        lines.append(f"当前检测到报错/校验问题（{issue_codes}）{first_field}。可点击「修复报错代码」获取受控修复提案。")
    elif diagnostic_error_code:
        lines.append(f"关联脱敏诊断错误码：{diagnostic_error_code}。可点击「修复报错代码」获取受控修复提案。")
    else:
        lines.append("当前节点静态结构校验未发现阻断报错。")
    return "\n".join(lines)


async def explain_code_node(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    canvas_id: UUID | None,
    base: dto.ProposalBase | None,
    turn: AnalysisTurn,
    box: SecretBox,
    settings: Settings,
) -> None:
    """为只读代码解释意图（sql_explain/python_explain/formula_explain）在本地生成受控代码说明，不发原码、不建提案。"""
    kind = explain_kind(turn.intent)
    if not kind:
        return

    selected_node = None
    upstream_columns: tuple[str, ...] = ()
    protected = False
    node_issues: list[dto.Issue] = []
    diag_code: str | None = None

    if base is not None:
        if base.draft.canvas_id != canvas_id:
            raise _conflict()
        graph = base.draft.definition
        selected_node = next((n for n in graph.nodes if n.id == base.anchor and n.type == kind), None)
        if selected_node is None:
            selected_node = next((n for n in graph.nodes if n.type == kind), None)
        diag_code = base.diagnostic_error_code
        if selected_node is not None:
            edges = [e for e in graph.edges if e.target == selected_node.id and e.target_port == "main"]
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
            node_issues = [iss for iss in stats.issues if iss.node_id == selected_node.id]
            if len(edges) == 1:
                src_id, src_port = edges[0].source, edges[0].source_port
                res = next((n for n in stats.nodes if n.node_id == src_id and n.port == src_port), None)
                up = stats._ports.get((src_id, src_port)) if src_port else None
                if res is not None:
                    upstream_columns = tuple(res.columns)
                if up is not None:
                    protected = bool(up.person_related)
    elif canvas_id is not None:
        row = await validation.load_canvas(ctx, db, canvas_id, None)
        if row is not None:
            plan = validation.stored_plan(row)
            found = next((n for n in plan.nodes if n.type == kind), None)
            if found is not None:
                selected_node = dto.DraftNode.model_validate(
                    {"id": found.id, "type": found.type, "label": found.label, "config": found.config.model_dump()}
                )

    if selected_node is None:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            f"当前画布未选中或不存在可解释的 {kind.upper()} 节点，请先选中对应代码节点后重试",
        )

    turn.code_explanation = _summarize_code_locally(
        kind=kind,
        node_label=(selected_node.label or selected_node.id),
        config=dict(selected_node.config),
        upstream_columns=upstream_columns,
        protected=protected,
        issues=node_issues,
        diagnostic_error_code=diag_code,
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
    is_fix_intent = turn.intent in ("sql_fix", "python_fix", "formula_fix")
    if is_fix_intent and selected.type != kind:
        raise AppError(ErrorCode.VALIDATION_FAILED, f"请先选中待修复的 {kind.upper()} 节点")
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
    if any(issue.code == PersonReductionError.code for issue in stats.issues):
        raise validation.invalid_plan(stats.issues)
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
    assistant_payload: dict[str, Any] = {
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
    if is_fix_intent:
        existing_code = _extract_code_text(kind, dict(selected.config))
        col_name_to_code = {col_name: f"F{i}" for i, col_name in enumerate(columns, 1)}
        op_hints, ref_codes, unrecognized_custom = _extract_code_fix_semantics(
            kind=kind,
            code_text=existing_code,
            col_name_to_code=col_name_to_code,
        )
        if existing_code.strip() and unrecognized_custom:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "当前代码包含超出受控自动修复表达范围的自定义逻辑，为避免重写丢失原意已停止自动生成；请结合「解释当前代码」与校验提示手动修正。",
                detail={"reason": "code_fix_custom_logic_unsupported"},
            )
        node_issue = next((iss for iss in stats.issues if iss.node_id == selected.id), None)
        resolved_err_code: DiagnosticErrorCode | None = (
            _map_issue_to_diagnostic_code(kind, node_issue.code)
            if node_issue is not None
            else base.diagnostic_error_code
        )
        assistant_payload["task"] = "fix"
        assistant_payload["error_code"] = resolved_err_code
        assistant_payload["operation_hints"] = op_hints
        assistant_payload["referenced_columns"] = ref_codes
        assistant_payload["has_existing_code"] = bool(existing_code.strip())
    turn.node_input = AssistantInput.model_validate(assistant_payload)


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


def _read_proposal_metadata(row: AnalysisProposal) -> dict[str, Any]:
    return row.analysis_metadata if isinstance(row.analysis_metadata, dict) else {}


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
        analysis_metadata=_proposal_metadata_snapshot(base, turn, checked),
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
        checked_person_reduction_error: AppError | None = None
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
                if (
                    isinstance(exc, AppError)
                    and isinstance(exc.detail, dict)
                    and isinstance((raw_issues := exc.detail.get("issues")), list)
                    and any(
                        isinstance(item, dict) and item.get("code") == PersonReductionError.code for item in raw_issues
                    )
                ):
                    checked_person_reduction_error = exc
        await db.rollback()
    else:
        checked_person_reduction_error = None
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
    metadata = _read_proposal_metadata(row)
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
            if checked_person_reduction_error is not None:
                raise checked_person_reduction_error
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
