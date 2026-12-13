"""AI 工具与页面 AI 规格集中注册表、按有效权限动态构建 FunctionToolset 与统一执行包装（#121 / #123 / #124）。

不注册为 AI 工具：工具注册表本身是权限过滤与确认凭证校验底座，严禁暴露给 AI 智能体。
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib
import json
import logging
from collections.abc import AsyncGenerator, Awaitable, Callable, Collection, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Final

from pydantic import BaseModel, ValidationError
from pydantic_ai import ModelRetry, RunContext
from pydantic_ai.tools import Tool
from pydantic_ai.toolsets import FunctionToolset
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.agent import AiRunDeps, ConsumedConfirmationInfo
from app.ai.protocol import AiConfirmationCardField, AnnouncementGateInterruptedError
from app.auth.announcement_gate import (
    count_pending_enforced_platform_announcements,
    count_pending_enforced_tenant_announcements,
)
from app.auth.authorization import TenantContext, has_permission_anywhere
from app.auth.permissions import PERMISSION_CATALOG, PermissionScope
from app.auth.tenant_audit import (
    TenantAuditAction,
    TenantAuditAiContext,
    bind_tenant_audit_ai_context,
    write_tenant_audit,
)
from app.auth.workspace_access import verify_support_grant_live, verify_tenant_workspace_access
from app.core.cancellation import await_completion
from app.core.errors import AppError, ErrorCode
from app.db.ai_enums import AiConfirmationOutcome, AiScene
from app.db.platform.accounts import PlatformAccount, PlatformAccountStatus
from app.db.platform.auth_sessions import ServerSession, SessionStatus, SessionType
from app.db.tenant.ai import AiConfirmation
from app.db.tenant.audit import TenantAuditActorType, TenantAuditCategory, TenantAuditEvent, TenantAuditOutcome
from app.tenancy import open_tenant_session

logger = logging.getLogger(__name__)

# 显式业务工具模块清单：架构测试断言与实际存在的 app/modules/*/tools.py 完全一致
TOOL_MODULES: Final[tuple[str, ...]] = (
    "app.modules.analysis.tools",
    "app.modules.users.tools",
    "app.modules.announcements.tools",
)

# 签定的页面 AI 键恒等集合（受安全网测试保护，只随签定契约变更）
SIGNED_LIST_FILTER_PAGE_KEYS: Final[frozenset[str]] = frozenset({"users.employees"})
SIGNED_RECORD_SUMMARY_PAGE_KEYS: Final[frozenset[str]] = frozenset({"users.employees", "users.employee"})
SIGNED_FORM_FILL_KEYS: Final[frozenset[str]] = frozenset({"announcements.edit"})
SIGNED_WRITING_ASSIST_KEYS: Final[frozenset[str]] = frozenset({"announcements.edit"})

# 任何 AI 工具出参白名单模型都禁止包含的敏感字段名（C4 自检 + 运行时双重守卫）
FORBIDDEN_OUTPUT_FIELD_NAMES: Final[frozenset[str]] = frozenset(
    {
        "phone",
        "mobile",
        "telephone",
        "email",
        "id_card",
        "id_number",
        "identity_card",
        "password",
        "password_hash",
        "secret",
        "api_key",
        "api_key_ciphertext",
        "access_token",
        "refresh_token",
        "token",
        "bank_card",
    }
)


class ToolRisk(StrEnum):
    """AI 工具风险分级（仅两档；禁止类工具直接不注册，在服务函数注释写明原因）。"""

    READ_ONLY = "read_only"
    CONFIRM_WRITE = "confirm_write"


@dataclass(frozen=True, slots=True)
class TargetPrecheckResult:
    """写入工具暂停预检与消费前复检统一结果。"""

    ok: bool
    target_type: str | None = None
    target_id: str | None = None
    target_version: int | None = None
    target_display_name: str = ""
    void_reason: str | None = None
    detail_message: str | None = None


@dataclass(frozen=True, slots=True)
class ToolCardDescription:
    """写入工具确认卡片展示内容。"""

    description: str
    fields: tuple[AiConfirmationCardField, ...]
    target_display_name: str


type AiToolHandler = Callable[[AiRunDeps, Any], Awaitable[BaseModel | Mapping[str, Any]]]
type AiTargetResolver = Callable[[AiRunDeps, Any], Awaitable[TargetPrecheckResult]]
type AiCardBuilder = Callable[[Any, TargetPrecheckResult], ToolCardDescription]


@dataclass(frozen=True, slots=True)
class RegisteredAiTool:
    """已登记的单个助手工具元数据与执行句柄。"""

    name: str
    title: str
    description: str
    params_model: type[BaseModel]
    output_model: type[BaseModel]
    permission: str
    risk: ToolRisk
    scenes: frozenset[AiScene]
    handler: AiToolHandler
    target_resolver: AiTargetResolver | None = None
    card_builder: AiCardBuilder | None = None

    @property
    def requires_approval(self) -> bool:
        return self.risk is ToolRisk.CONFIRM_WRITE

    @property
    def fixed_retries(self) -> int | None:
        return 0 if self.risk is ToolRisk.CONFIRM_WRITE else None


# ---------------------------------------------------------------------------
# 页面 AI 规格数据结构
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ListFilterContextBundle:
    """<AiFilter> 规格准备器产出：外发给模型的筛选 Schema、可见选项与当前条件。"""

    egress_payload: dict[str, Any]
    output_model: type[BaseModel]
    validate_proposal: Callable[[BaseModel], tuple[dict[str, Any], str, list[str]]]


@dataclass(frozen=True, slots=True)
class RecordSummaryContextBundle:
    """<AiSummary> 规格准备器产出：经服务端重取与字段策略/白名单投影后的摘要输入与记录数。"""

    egress_payload: dict[str, Any]
    record_count: int


@dataclass(frozen=True, slots=True)
class FormFillContextBundle:
    """<AiFill> 规格准备器产出：表单 Schema、可见目标选项与输出再校验回调。"""

    egress_payload: dict[str, Any]
    output_model: type[BaseModel]
    validate_proposal: Callable[[BaseModel], tuple[dict[str, Any], list[str]]]


@dataclass(frozen=True, slots=True)
class WritingAssistContextBundle:
    """写作辅助规格准备器产出：经 Tiptap 校验并脱敏的上下文与后处理回调。"""

    egress_payload: dict[str, Any]
    output_model: type[BaseModel]
    finalize_output: Callable[[BaseModel], tuple[dict[str, Any], str, str | None, str | None]]


type ListFilterPrepareFn = Callable[[AiRunDeps, str, Mapping[str, Any]], Awaitable[ListFilterContextBundle]]
type RecordSummaryPrepareFn = Callable[
    [AiRunDeps, Mapping[str, Any] | None, Any], Awaitable[RecordSummaryContextBundle]
]
type FormFillPrepareFn = Callable[[AiRunDeps, str, Mapping[str, Any]], Awaitable[FormFillContextBundle]]
type WritingAssistPrepareFn = Callable[[AiRunDeps, str, str, Mapping[str, Any]], Awaitable[WritingAssistContextBundle]]


@dataclass(frozen=True, slots=True)
class RegisteredListFilterSpec:
    page_key: str
    permission: str
    title: str
    description: str
    prepare: ListFilterPrepareFn


@dataclass(frozen=True, slots=True)
class RegisteredRecordSummarySpec:
    page_key: str
    permission: str
    title: str
    description: str
    prepare: RecordSummaryPrepareFn


@dataclass(frozen=True, slots=True)
class RegisteredFormFillSpec:
    form_key: str
    permission: str
    title: str
    description: str
    prepare: FormFillPrepareFn


@dataclass(frozen=True, slots=True)
class RegisteredWritingAssistSpec:
    form_key: str
    permission: str
    title: str
    description: str
    prepare: WritingAssistPrepareFn


# 全局登记容器
_TOOLS: dict[str, RegisteredAiTool] = {}
_LIST_FILTER_SPECS: dict[str, RegisteredListFilterSpec] = {}
_RECORD_SUMMARY_SPECS: dict[str, RegisteredRecordSummarySpec] = {}
_FORM_FILL_SPECS: dict[str, RegisteredFormFillSpec] = {}
_WRITING_ASSIST_SPECS: dict[str, RegisteredWritingAssistSpec] = {}
_LOADED_MODULES: set[str] = set()


def _validate_tenant_permission_code(permission: str) -> None:
    desc = PERMISSION_CATALOG.get(permission)
    if desc is None or desc.scope is not PermissionScope.TENANT:
        raise ValueError(f"AI 工具/页面规格必须声明已登记的租户权限码：{permission!r}")


def _strip_strings_recursive(value: object) -> object:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, Mapping):
        return {str(k): _strip_strings_recursive(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_strip_strings_recursive(item) for item in value]
    return value


def canonicalize_tool_args(
    params_model: type[BaseModel],
    raw_args: Mapping[str, Any] | BaseModel,
) -> tuple[BaseModel, dict[str, Any], str]:
    """用参数模型校验并规范化工具参数（字符串去首尾空白 + 键排序 JSON + SHA-256 十六进制摘要）。"""
    if isinstance(raw_args, params_model):
        dumped_raw = raw_args.model_dump(mode="python")
        cleaned = _strip_strings_recursive(dumped_raw)
        validated = params_model.model_validate(cleaned)
    elif isinstance(raw_args, Mapping):
        cleaned = _strip_strings_recursive(dict(raw_args))
        validated = params_model.model_validate(cleaned)
    else:
        raise ValueError("工具参数必须为对象字典")

    normalized_json_obj = validated.model_dump(mode="json")
    canonical_str = json.dumps(normalized_json_obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    args_hash = hashlib.sha256(canonical_str.encode("utf-8")).hexdigest()
    return validated, normalized_json_obj, args_hash


def ai_tool(
    *,
    name: str,
    title: str,
    description: str,
    params: type[BaseModel],
    output: type[BaseModel],
    permission: str,
    risk: ToolRisk,
    scenes: Collection[AiScene] = (AiScene.ASSISTANT_CHAT,),
    target: AiTargetResolver | None = None,
    card: AiCardBuilder | None = None,
) -> Callable[[AiToolHandler], AiToolHandler]:
    """装饰器：将业务模块函数登记为 AI 助手工具（只读或可确认写入）。"""
    _validate_tenant_permission_code(permission)
    if not name.strip() or not title.strip() or not description.strip():
        raise ValueError("AI 工具必须提供非空的 name、title 与中文 description")
    if risk is ToolRisk.CONFIRM_WRITE and (target is None or card is None):
        raise ValueError(f"写入类 AI 工具 {name!r} 必须同时声明 target 目标解析器与 card 卡片描述器")

    scene_set = frozenset(scenes)
    if not scene_set:
        raise ValueError(f"AI 工具 {name!r} 至少声明一个适用场景")

    def _decorator(fn: AiToolHandler) -> AiToolHandler:
        spec = RegisteredAiTool(
            name=name.strip(),
            title=title.strip(),
            description=description.strip(),
            params_model=params,
            output_model=output,
            permission=permission,
            risk=risk,
            scenes=scene_set,
            handler=fn,
            target_resolver=target,
            card_builder=card,
        )
        _TOOLS[spec.name] = spec
        return fn

    return _decorator


def ai_list_filter(
    page_key: str,
    *,
    permission: str,
    title: str,
    description: str,
) -> Callable[[ListFilterPrepareFn], ListFilterPrepareFn]:
    """装饰器：登记 <AiFilter> 页面自然语言筛选规格。"""
    _validate_tenant_permission_code(permission)

    def _decorator(fn: ListFilterPrepareFn) -> ListFilterPrepareFn:
        _LIST_FILTER_SPECS[page_key] = RegisteredListFilterSpec(
            page_key=page_key,
            permission=permission,
            title=title,
            description=description,
            prepare=fn,
        )
        return fn

    return _decorator


def ai_record_summary(
    page_key: str,
    *,
    permission: str,
    title: str,
    description: str,
) -> Callable[[RecordSummaryPrepareFn], RecordSummaryPrepareFn]:
    """装饰器：登记 <AiSummary> 页面受限记录摘要规格。"""
    _validate_tenant_permission_code(permission)

    def _decorator(fn: RecordSummaryPrepareFn) -> RecordSummaryPrepareFn:
        _RECORD_SUMMARY_SPECS[page_key] = RegisteredRecordSummarySpec(
            page_key=page_key,
            permission=permission,
            title=title,
            description=description,
            prepare=fn,
        )
        return fn

    return _decorator


def ai_form_fill(
    form_key: str,
    *,
    permission: str,
    title: str,
    description: str,
) -> Callable[[FormFillPrepareFn], FormFillPrepareFn]:
    """装饰器：登记 <AiFill> 表单自然语言预填规格。"""
    _validate_tenant_permission_code(permission)

    def _decorator(fn: FormFillPrepareFn) -> FormFillPrepareFn:
        _FORM_FILL_SPECS[form_key] = RegisteredFormFillSpec(
            form_key=form_key,
            permission=permission,
            title=title,
            description=description,
            prepare=fn,
        )
        return fn

    return _decorator


def ai_writing_assist(
    form_key: str,
    *,
    permission: str,
    title: str,
    description: str,
) -> Callable[[WritingAssistPrepareFn], WritingAssistPrepareFn]:
    """装饰器：登记公告写作辅助规格。"""
    _validate_tenant_permission_code(permission)

    def _decorator(fn: WritingAssistPrepareFn) -> WritingAssistPrepareFn:
        _WRITING_ASSIST_SPECS[form_key] = RegisteredWritingAssistSpec(
            form_key=form_key,
            permission=permission,
            title=title,
            description=description,
            prepare=fn,
        )
        return fn

    return _decorator


def ensure_tools_loaded() -> None:
    """按 TOOL_MODULES 显式清单幂等加载全部业务模块工具与页面 AI 规格。"""
    for mod_path in TOOL_MODULES:
        if mod_path in _LOADED_MODULES:
            continue
        importlib.import_module(mod_path)
        _LOADED_MODULES.add(mod_path)


def list_registered_tools() -> tuple[RegisteredAiTool, ...]:
    ensure_tools_loaded()
    return tuple(_TOOLS.values())


def get_registered_tool(name: str) -> RegisteredAiTool | None:
    ensure_tools_loaded()
    return _TOOLS.get(name)


def get_list_filter_spec(page_key: str) -> RegisteredListFilterSpec | None:
    ensure_tools_loaded()
    return _LIST_FILTER_SPECS.get(page_key)


def get_record_summary_spec(page_key: str) -> RegisteredRecordSummarySpec | None:
    ensure_tools_loaded()
    return _RECORD_SUMMARY_SPECS.get(page_key)


def get_form_fill_spec(form_key: str) -> RegisteredFormFillSpec | None:
    ensure_tools_loaded()
    return _FORM_FILL_SPECS.get(form_key)


def get_writing_assist_spec(form_key: str) -> RegisteredWritingAssistSpec | None:
    ensure_tools_loaded()
    return _WRITING_ASSIST_SPECS.get(form_key)


def list_registered_page_ai_keys() -> dict[str, frozenset[str]]:
    ensure_tools_loaded()
    return {
        "list_filter": frozenset(_LIST_FILTER_SPECS.keys()),
        "record_summary": frozenset(_RECORD_SUMMARY_SPECS.keys()),
        "form_fill": frozenset(_FORM_FILL_SPECS.keys()),
        "writing_assist": frozenset(_WRITING_ASSIST_SPECS.keys()),
    }


# ---------------------------------------------------------------------------
# 运行内强制公告复查 & 工具审计写入 & 动态权限 FunctionToolset 构建
# ---------------------------------------------------------------------------


async def verify_live_ai_session_state(deps: AiRunDeps, *, check_announcement_gate: bool = True) -> None:
    """运行中实时复核当前服务端会话、版本、账号、成员关系（或排障限时授权）与可选强制公告门禁。"""
    now = deps.now()
    async with deps.platform_session_factory() as p_sess:
        sess_row = (
            await p_sess.execute(
                select(ServerSession, PlatformAccount)
                .outerjoin(PlatformAccount, PlatformAccount.id == ServerSession.account_id)
                .where(ServerSession.id == deps.session_id)
            )
        ).one_or_none()
        if sess_row is None:
            raise AppError(ErrorCode.AUTH_REQUIRED, "会话不存在或已失效，请重新登录")
        server_session, account = sess_row
        if server_session.account_id != deps.account_id:
            raise AppError(ErrorCode.AUTH_REQUIRED, "会话不存在或已失效，请重新登录")
        if now >= server_session.idle_expires_at or now >= server_session.absolute_expires_at:
            raise AppError(ErrorCode.AUTH_REQUIRED, "会话已过期，请重新登录")
        if server_session.status is not SessionStatus.ACTIVE:
            raise AppError(ErrorCode.AUTH_SESSION_REVOKED, "当前会话已失效，请重新登录")
        if server_session.session_version != deps.session_version:
            raise AppError(ErrorCode.AUTH_SESSION_STALE, "会话状态已变更，请刷新会话")
        if server_session.session_type is not SessionType.TENANT or server_session.current_tenant_id != deps.tenant_id:
            raise AppError(ErrorCode.TENANT_SELECTION_REQUIRED, "当前工作区已切换，请重新发起请求")
        if account is None or account.status is not PlatformAccountStatus.ACTIVE:
            raise AppError(ErrorCode.AUTH_SESSION_REVOKED, "账号状态异常，当前会话已失效")
        if account.password_change_required:
            raise AppError(ErrorCode.PASSWORD_CHANGE_REQUIRED, "请先修改初始密码后再继续操作")

        if deps.is_support_session:
            if server_session.support_grant_id is None:
                raise AppError(
                    ErrorCode.TENANT_UNAVAILABLE,
                    "排障授权已结束，当前会话已退出",
                    detail={"reason": "support_access_ended"},
                )
            await verify_support_grant_live(
                p_sess,
                grant_id=server_session.support_grant_id,
                tenant_id=deps.tenant_id,
                platform_admin_account_id=deps.account_id,
                now=now,
            )
            return

        if server_session.support_grant_id is not None:
            raise AppError(ErrorCode.AUTH_SESSION_STALE, "会话模式已变更，请刷新会话")
        await verify_tenant_workspace_access(p_sess, account_id=deps.account_id, tenant_id=deps.tenant_id, now=now)

        if not check_announcement_gate:
            return

        async with open_tenant_session(
            deps.tenant_id,
            platform_session=p_sess,
            engine_pool=deps.engine_pool,
            now=now,
        ) as t_sess:
            platform_pending = await count_pending_enforced_platform_announcements(
                p_sess,
                account_id=deps.account_id,
                now=now,
            )
            tenant_pending = await count_pending_enforced_tenant_announcements(
                t_sess,
                account_id=deps.account_id,
                now=now,
            )
    pending_count = platform_pending + tenant_pending
    if pending_count > 0:
        raise AnnouncementGateInterruptedError(pending_count)


async def _check_runtime_announcement_gate(deps: AiRunDeps) -> None:
    """运行内任何工具调用前实时复查服务端会话活性、成员关系与强制公告门禁。"""
    await verify_live_ai_session_state(deps, check_announcement_gate=True)


@asynccontextmanager
async def _tool_audit_session(deps: AiRunDeps) -> AsyncGenerator[AsyncSession]:
    now = deps.now()
    async with (
        deps.platform_session_factory() as p_sess,
        open_tenant_session(
            deps.tenant_id,
            platform_session=p_sess,
            engine_pool=deps.engine_pool,
            now=now,
        ) as t_sess,
        t_sess.begin(),
    ):
        yield t_sess


async def _append_tool_audit(
    session: AsyncSession,
    deps: AiRunDeps,
    *,
    tool_name: str,
    args_hash: str,
    result_status: str,
    confirmation_id: str | None,
) -> None:
    outcome = (
        TenantAuditOutcome.ALLOWED
        if result_status in {"ok", "not_found_or_denied", "committed_response_failed"}
        else TenantAuditOutcome.DENIED
    )
    detail: dict[str, Any] = {
        "tool_name": tool_name,
        "args_hash": args_hash,
        "status": result_status,
        "run_id": str(deps.run_id),
        "via_ai": True,
    }
    if confirmation_id is not None:
        detail["confirmation_id"] = confirmation_id
    await write_tenant_audit(
        session,
        action=TenantAuditAction.AI_TOOL_CALLED,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=deps.account_id,
        actor_employee_id=deps.employee_id,
        outcome=outcome,
        denied_reason=None if outcome is TenantAuditOutcome.ALLOWED else result_status,
        target_type="ai_tool",
        target_id=deps.run_id,
        detail=detail,
    )


async def _record_tool_audit(
    deps: AiRunDeps,
    *,
    tool_name: str,
    args_hash: str,
    result_status: str,
    confirmation_id: str | None = None,
) -> None:
    """在独立短事务中写入 ai.tool_called（data_access）审计，绝不记录参数明文或返回正文。"""
    async with _tool_audit_session(deps) as session:
        await _append_tool_audit(
            session,
            deps,
            tool_name=tool_name,
            args_hash=args_hash,
            result_status=result_status,
            confirmation_id=confirmation_id,
        )


async def _write_committed(session: AsyncSession, approval: ConsumedConfirmationInfo) -> bool:
    # 和草稿提交在同一确认行上串行，避免提交应答丢失时读取到旧状态。
    outcome = await session.scalar(
        select(AiConfirmation.outcome).where(AiConfirmation.id == approval.confirmation_id).with_for_update()
    )
    return outcome is AiConfirmationOutcome.EXECUTED


async def _audit_interrupted_write(
    deps: AiRunDeps, approval: ConsumedConfirmationInfo, result_status: str | None
) -> None:
    """只补中断的本次调用。审计提交后也可能收到取消，不重放写入或重复追加。"""
    async with _tool_audit_session(deps) as session:
        if result_status is None:
            committed = await _write_committed(session, approval)
            result_status = "committed_response_failed" if committed else "cancelled"
        else:
            # 工具已有结果，检查独立审计事务是否已经提交。
            recorded = await session.scalar(
                select(TenantAuditEvent.id)
                .where(
                    TenantAuditEvent.category == TenantAuditCategory.DATA_ACCESS.value,
                    TenantAuditEvent.action == TenantAuditAction.AI_TOOL_CALLED.value,
                    TenantAuditEvent.target_id == str(deps.run_id),
                    TenantAuditEvent.detail["confirmation_id"].astext == str(approval.confirmation_id),
                )
                .limit(1)
            )
            if recorded is not None:
                return
        await _append_tool_audit(
            session,
            deps,
            tool_name=approval.tool_name,
            args_hash=approval.args_hash,
            result_status=result_status,
            confirmation_id=str(approval.confirmation_id),
        )


async def _write_error_result(
    deps: AiRunDeps, approval: ConsumedConfirmationInfo, exc: Exception
) -> tuple[dict[str, str | bool], str]:
    """写工具不重试。先读业务事务的结果，再区分返回详情失败和真正未写入。"""
    async with _tool_audit_session(deps) as session:
        committed = await _write_committed(session, approval)
    if committed:
        logger.warning(
            "AI 写入已提交，返回详情中断",
            extra={"tool_name": approval.tool_name, "exception_type": type(exc).__qualname__},
        )
        status = "committed_response_failed"
        outcome = AiConfirmationOutcome.EXECUTED
        result: dict[str, str | bool] = {"ok": True, "message": "写入已提交，详情返回中断，请刷新页面核对。"}
    elif isinstance(exc, TimeoutError):
        status = "timeout"
        outcome = AiConfirmationOutcome.FAILED
        result = {"ok": False, "message": "写入执行超时，请刷新页面核对草稿实际状态"}
    elif isinstance(exc, AppError):
        conflict = exc.code is ErrorCode.OBJECT_VERSION_CONFLICT
        status = "version_conflict" if conflict else "failed"
        outcome = AiConfirmationOutcome.VERSION_CONFLICT if conflict else AiConfirmationOutcome.FAILED
        result = {
            "ok": False,
            "code": exc.code.value,
            "message": "草稿已被他人更新，本次写入未覆盖他人修改，请重新读取最新版本后再发起修改。"
            if conflict
            else f"写入执行未完成：{exc.message}，请刷新页面核对实际状态。",
        }
    else:
        logger.exception(
            "AI 工具执行发生未预期异常",
            extra={"tool_name": approval.tool_name, "exception_type": type(exc).__qualname__},
        )
        status = "unexpected_error"
        outcome = AiConfirmationOutcome.FAILED
        result = {"ok": False, "message": "写入执行发生异常，请刷新页面并以审计记录为准核对实际状态。"}
    deps.confirmation_outcomes[approval.tool_call_id] = (
        outcome,
        None if outcome is AiConfirmationOutcome.EXECUTED else str(result["message"]),
    )
    return result, status


async def _execute_confirmed_write(
    deps: AiRunDeps,
    approval: ConsumedConfirmationInfo,
    invoke: Callable[[], Awaitable[dict[str, Any]]],
) -> dict[str, Any]:
    """确认写工具只执行一次。取消时先完成审计，再将取消交回运行收尾。"""
    status = None
    try:
        try:
            with bind_tenant_audit_ai_context(
                TenantAuditAiContext(via_ai=True, confirmation_id=approval.confirmation_id)
            ):
                result = await invoke()
        except Exception as exc:
            result, status = await _write_error_result(deps, approval, exc)
        else:
            deps.confirmation_outcomes[approval.tool_call_id] = (AiConfirmationOutcome.EXECUTED, None)
            status = "ok"
        await await_completion(
            _record_tool_audit(
                deps,
                tool_name=approval.tool_name,
                args_hash=approval.args_hash,
                result_status=status,
                confirmation_id=str(approval.confirmation_id),
            )
        )
        return result
    except asyncio.CancelledError as exc:
        await await_completion(_audit_interrupted_write(deps, approval, status), cancel_sink=[exc])
        raise


def _make_pydantic_tool(
    spec: RegisteredAiTool,
    *,
    read_tool_retries: int,
    tool_timeout_seconds: float | None = None,
) -> Tool[AiRunDeps]:
    """将已登记工具包装为带运行内门禁、凭证复核、出参白名单投影与审计的 Pydantic AI Tool。"""

    async def _wrapped(ctx: RunContext[AiRunDeps], **raw_kwargs: object) -> object:
        deps = ctx.deps
        # 1) 任何工具执行前均实时复查强制公告门禁
        await _check_runtime_announcement_gate(deps)

        # 2) 校验与规范化入参
        try:
            if deps.analysis is not None:
                if spec.name != deps.analysis.tool:
                    raise ValueError("当前分析意图不允许调用该工具")
                # 部分兼容供应商给参数多包一层。只展开唯一对象，仍按原模型严格校验。
                params = raw_kwargs.get("parameters")
                if len(raw_kwargs) == 1 and isinstance(params, dict):
                    raw_kwargs = params
            validated_params, _normalized_dict, args_hash = canonicalize_tool_args(spec.params_model, raw_kwargs)
        except (ValidationError, ValueError) as exc:
            if spec.risk is ToolRisk.READ_ONLY:
                if deps.scene is AiScene.ANALYSIS_CHAT:
                    await _record_tool_audit(
                        deps,
                        tool_name=spec.name,
                        args_hash=hashlib.sha256(b"{}").hexdigest(),
                        result_status="validation_failed",
                    )
                    if deps.analysis is None:
                        raise AppError(ErrorCode.AI_UNAVAILABLE, "缺少分析上下文") from None
                    raise ModelRetry(deps.analysis.tool_instruction()) from None
                raise ModelRetry(f"工具「{spec.title}」参数校验失败，请修正后重试：{exc}") from None
            if ctx.tool_call_id:
                deps.confirmation_outcomes[ctx.tool_call_id] = (
                    AiConfirmationOutcome.INVALID,
                    "参数校验未通过",
                )
            raise AppError(
                ErrorCode.AI_CONFIRMATION_INVALID,
                "确认凭证参数校验未通过",
                detail={"reason": "args_mismatch"},
            ) from None

        async def invoke() -> object:
            if tool_timeout_seconds is not None and tool_timeout_seconds > 0:
                return await asyncio.wait_for(spec.handler(deps, validated_params), timeout=tool_timeout_seconds)
            return await spec.handler(deps, validated_params)

        def project(raw: object) -> dict[str, Any]:
            projected = raw if isinstance(raw, spec.output_model) else spec.output_model.model_validate(raw)
            return projected.model_dump(mode="json")

        # 3) 写入类工具必须持有本次请求已原子消费且匹配 tool_call_id + args_hash 的确认凭证。
        if spec.risk is ToolRisk.CONFIRM_WRITE:
            tc_id = ctx.tool_call_id or ""
            consumed = deps.approved_confirmations.get(tc_id)
            meta = ctx.tool_call_metadata if isinstance(ctx.tool_call_metadata, Mapping) else {}
            meta_conf_id = str(meta.get("confirmation_id") or "")
            meta_args_hash = str(meta.get("args_hash") or "")
            if (
                consumed is None
                or consumed.tool_name != spec.name
                or consumed.args_hash != args_hash
                or meta_conf_id != str(consumed.confirmation_id)
                or meta_args_hash != args_hash
            ):
                if tc_id:
                    deps.confirmation_outcomes[tc_id] = (
                        AiConfirmationOutcome.INVALID,
                        "缺少有效确认凭证或参数摘要不匹配",
                    )
                await _record_tool_audit(
                    deps,
                    tool_name=spec.name,
                    args_hash=args_hash,
                    result_status="confirmation_invalid",
                    confirmation_id=str(consumed.confirmation_id) if consumed is not None else None,
                )
                raise AppError(
                    ErrorCode.AI_CONFIRMATION_INVALID,
                    "写操作缺少有效的已确认一次性凭证，已拒绝执行",
                    detail={"reason": "args_mismatch"},
                )

            async def write() -> dict[str, Any]:
                return project(await invoke())

            return await _execute_confirmed_write(deps, consumed, write)

        # 4) 只读工具不继承写入工具的审计上下文。
        try:
            with bind_tenant_audit_ai_context(None):
                raw_result = await invoke()
        except asyncio.CancelledError as exc:
            await await_completion(
                _record_tool_audit(deps, tool_name=spec.name, args_hash=args_hash, result_status="cancelled"),
                cancel_sink=[exc],
            )
            raise
        except Exception as exc:
            if isinstance(exc, TimeoutError):
                await _record_tool_audit(deps, tool_name=spec.name, args_hash=args_hash, result_status="timeout")
                return "工具执行超时，请缩小查询范围后重试"
            if isinstance(exc, AppError):
                if deps.scene is AiScene.ANALYSIS_CHAT:
                    await _record_tool_audit(
                        deps, tool_name=spec.name, args_hash=args_hash, result_status=exc.code.value.lower()
                    )
                    raise AppError(exc.code, "分析工具不可用") from None
                if exc.code in {ErrorCode.NOT_FOUND, ErrorCode.PERMISSION_DENIED}:
                    await _record_tool_audit(
                        deps,
                        tool_name=spec.name,
                        args_hash=args_hash,
                        result_status="not_found_or_denied",
                    )
                    return "无权限或不存在"
                if exc.code is ErrorCode.VALIDATION_FAILED:
                    await _record_tool_audit(
                        deps,
                        tool_name=spec.name,
                        args_hash=args_hash,
                        result_status="validation_failed",
                    )
                    raise ModelRetry(f"查询参数有误，请修正：{exc.message}") from None
                await _record_tool_audit(
                    deps,
                    tool_name=spec.name,
                    args_hash=args_hash,
                    result_status=exc.code.value.lower(),
                )
                return f"工具调用失败：{exc.message}"

            logger.exception(
                "AI 工具执行发生未预期异常",
                extra={"tool_name": spec.name, "exception_type": type(exc).__qualname__},
            )
            await _record_tool_audit(deps, tool_name=spec.name, args_hash=args_hash, result_status="unexpected_error")
            return "工具暂时不可用，请稍后重试"

        projected_dict = project(raw_result)
        await _record_tool_audit(deps, tool_name=spec.name, args_hash=args_hash, result_status="ok")
        if deps.analysis is not None:
            deps.analysis.returned.add(spec.name)
        return projected_dict

    tool = Tool.from_schema(
        _wrapped,
        name=spec.name,
        description=f"{spec.title}：{spec.description}",
        json_schema=spec.params_model.model_json_schema(),
        takes_ctx=True,
    )
    tool.requires_approval = spec.requires_approval
    fixed = spec.fixed_retries
    tool.max_retries = fixed if fixed is not None else max(0, int(read_tool_retries))
    return tool


def build_toolset_for_run(
    *,
    tenant_context: TenantContext,
    scene: AiScene = AiScene.ASSISTANT_CHAT,
    read_tool_retries: int = 2,
    tool_timeout_seconds: float | None = None,
    extra_tools: Sequence[RegisteredAiTool] = (),
) -> FunctionToolset[AiRunDeps]:
    """按当前用户实时有效权限构建本轮专属 FunctionToolset（无权限工具绝不加入）。"""
    ensure_tools_loaded()
    toolset: FunctionToolset[AiRunDeps] = FunctionToolset()
    candidates: list[RegisteredAiTool] = list(_TOOLS.values()) + list(extra_tools)
    for spec in candidates:
        if scene not in spec.scenes:
            continue
        if not has_permission_anywhere(tenant_context, spec.permission):
            continue
        toolset.add_tool(
            _make_pydantic_tool(
                spec,
                read_tool_retries=read_tool_retries,
                tool_timeout_seconds=tool_timeout_seconds,
            )
        )
    return toolset


__all__ = [
    "FORBIDDEN_OUTPUT_FIELD_NAMES",
    "SIGNED_FORM_FILL_KEYS",
    "SIGNED_LIST_FILTER_PAGE_KEYS",
    "SIGNED_RECORD_SUMMARY_PAGE_KEYS",
    "SIGNED_WRITING_ASSIST_KEYS",
    "TOOL_MODULES",
    "AiCardBuilder",
    "AiTargetResolver",
    "AiToolHandler",
    "FormFillContextBundle",
    "ListFilterContextBundle",
    "RecordSummaryContextBundle",
    "RegisteredAiTool",
    "RegisteredFormFillSpec",
    "RegisteredListFilterSpec",
    "RegisteredRecordSummarySpec",
    "RegisteredWritingAssistSpec",
    "TargetPrecheckResult",
    "ToolCardDescription",
    "ToolRisk",
    "WritingAssistContextBundle",
    "ai_form_fill",
    "ai_list_filter",
    "ai_record_summary",
    "ai_tool",
    "ai_writing_assist",
    "build_toolset_for_run",
    "canonicalize_tool_args",
    "ensure_tools_loaded",
    "get_form_fill_spec",
    "get_list_filter_spec",
    "get_record_summary_spec",
    "get_registered_tool",
    "get_writing_assist_spec",
    "list_registered_page_ai_keys",
    "list_registered_tools",
]
