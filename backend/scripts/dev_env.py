"""开发环境一键初始化与重置命令（仅限 APP_ENV=development）。

用途：
- `setup`：在 PG 实例级跨进程咨询锁保护下，按当前 worktree 生命周期归属标记建立（或核对已存在的）
  开发平台库，为分权平台角色授予建表所需权限，运行 platform Alembic 迁移到 head，并依次通过服务层与
  真实开通任务幂等初始化：首个开发平台管理员（`admin`）、默认基础套餐（`basic`“基础套餐”）以及两个
  就绪的开发租户（`alpha`、`beta`）；重复执行跳过已存在项并完整保留已改密码。
- `reset`：在 PG 实例级跨进程咨询锁保护下严格执行两阶段安全重置：
  - 阶段 1（全量只读核验）：核对平台库归属标记（gitdir 生命周期 UUID）并核对本平台库登记的全部
    租户库身份标记均严格等于对应 `tenant_id`；任一核对不通过立即报错中止，一个库也不删；
  - 阶段 2（统一删库）：全部核验通过后先删除已核验的登记租户库，再删除并重建平台库与全部种子数据，
    绝不删除未登记在当前平台库中的其他数据库。

不注册为 AI 工具：本脚本仅用于本地开发环境的数据库重建与重置，包含建库/删库及初始管理员种子操作，
严禁注册为 AI 工具或暴露任何 HTTP 入口。
"""

import argparse
import asyncio
import hashlib
import json
import logging
import os
import pwd
import re
import secrets
import socket
import subprocess
import sys
import time
from collections.abc import Generator, Iterable, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, NoReturn, TextIO
from urllib.parse import quote, unquote, urlsplit
from uuid import UUID, uuid4

import psycopg
from alembic import command
from psycopg import sql
from pydantic import BaseModel, ConfigDict, SecretStr, ValidationError
from sqlalchemy import Connection, func, select, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import PolicyChangePublisher
from app.auth.catalog_sync import TENANT_ADMIN_ROLE_CODE
from app.auth.field_policy import FIELD_EMPLOYEE_PHONE, FieldPolicyLevel
from app.auth.guard import build_cli_tenant_context
from app.auth.permissions import (
    AI_ASSISTANT_USE,
    ANNOUNCEMENT_DRAFT_EDIT,
    ANNOUNCEMENT_ITEM_PUBLISH,
    ANNOUNCEMENT_ITEM_PUBLISH_URGENT,
    ANNOUNCEMENT_ITEM_READ,
    ASSESSMENT_DASHBOARD_READ,
    ASSESSMENT_DATA_SOURCE_MANAGE,
    ASSESSMENT_FORMULA_EDIT,
    ASSESSMENT_FORMULA_PUBLISH_REQUEST,
    ASSESSMENT_RESULT_EXPORT,
    ASSESSMENT_RESULT_READ,
    ASSESSMENT_RUN_EXECUTE,
    ASSESSMENT_SCHEME_MANAGE,
    ASSESSMENT_SCHEME_READ,
    AUDIT_LOG_EXPORT,
    AUDIT_LOG_READ,
    ROLE_ROLE_UPDATE,
    USER_EMPLOYEE_EDIT,
    USER_EMPLOYEE_EXPORT,
    USER_EMPLOYEE_READ,
    PermissionScope,
    list_permission_codes,
)
from app.core.config_registry import SESSION_IDLE_TIMEOUT_SECONDS_KEY, WATERMARK_ENABLED_KEY
from app.core.config_store import ConfigStore, set_default_config_store
from app.core.errors import AppError
from app.core.logging import configure_logging
from app.core.secret_box import SecretBox, generate_encryption_key
from app.core.settings import (
    AppEnv,
    Settings,
    SettingsError,
    _parse_env_file,
    _parse_env_value,
)
from app.db.platform.accounts import PlatformAccount, PlatformAdmin
from app.db.platform.plans import Plan
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.platform.tenants import (
    ProvisioningStepKey,
    ProvisioningStepStatus,
    Tenant,
    TenantLifecycleStatus,
    TenantProvisioningStep,
)
from app.db.tenant.assessments import (
    AssessmentFormulaVersion,
    AssessmentFormulaVersionStatus,
    AssessmentRunBatch,
    AssessmentRunBatchStatus,
    AssessmentScheme,
)
from app.db.tenant.data_sources import DataSourceSslMode, TenantDataSource
from app.db.tenant.departments import Department
from app.db.tenant.dictionaries import DictionaryItemColor, DictionaryStatus, DictionaryType
from app.db.tenant.employees import Employee, EmployeeType
from app.db.tenant.grants import (
    PermissionTemplate,
    SodRule,
    TemplateDepartmentMode,
    TemplateItemType,
)
from app.db.tenant.groups import UserGroup, UserGroupMember, UserGroupRoleAssignment
from app.db.tenant.outbox import TenantOutbox
from app.db.tenant.rbac import (
    EmployeeDenyRule,
    EmployeeRoleAssignment,
    Role,
    TenantDataScopeType,
    TenantDenyRuleType,
)
from app.engine.formulas.models import (
    AchievementRateStep,
    CapFloorStep,
    FormulaDefinition,
    InputBindingSpec,
    InputColumnType,
    MetricDefinition,
    PiecewiseBand,
    PiecewiseScoreStep,
    RatioStep,
    RoundingMode,
    TotalScoreRule,
    ValidationRuleSpec,
)
from app.modules.ai import service as ai_service
from app.modules.announcements.schemas import (
    AnnouncementStatus,
    AnnouncementTargets,
    CreateAnnouncementDraftRequest,
    NotificationLevel,
)
from app.modules.announcements.service import create_draft as create_announcement_draft
from app.modules.announcements.service import list_announcements as list_tenant_announcements
from app.modules.approvals.schemas import DecideApprovalRequest
from app.modules.approvals.service import approve_tenant_approval
from app.modules.assessments.schemas import (
    ASSESSMENT_RUN_EXECUTE_TASK_NAME,
    ConfirmFormulaMetricsRequest,
    CreateAssessmentSchemeRequest,
    CreateFormulaVersionRequest,
    LaunchAssessmentRunRequest,
    RequestFormulaPublishRequest,
    TrialRunExpectation,
    TrialRunFormulaRequest,
    UpdateAssessmentSchemeFetchConfigRequest,
    UpdateFormulaDraftRequest,
)
from app.modules.assessments.service import (
    confirm_formula_metrics,
    create_formula_version,
    create_scheme,
    launch_assessment_run,
    request_formula_publish,
    trial_run_formula,
    update_formula_draft,
    update_scheme_fetch_config,
)
from app.modules.data_sources.schemas import CreateDataSourceRequest
from app.modules.data_sources.service import create_data_source, run_data_source_connection_test
from app.modules.dictionaries.schemas import (
    CreateDictionaryItemRequest,
    CreateDictionaryTypeRequest,
)
from app.modules.dictionaries.service import create_dictionary_item, create_dictionary_type
from app.modules.grants.schemas import (
    CreateDenyRuleRequest,
    CreatePermissionTemplateRequest,
    CreateSodRuleRequest,
    PermissionTemplateItemInput,
)
from app.modules.grants.service import (
    create_deny_rule,
    create_permission_template,
    create_sod_rule,
)
from app.modules.groups.schemas import (
    AddUserGroupMembersRequest,
    CreateGroupRoleAssignmentRequest,
    CreateUserGroupRequest,
)
from app.modules.groups.service import (
    add_user_group_members,
    create_group_role_assignment,
    create_user_group,
)
from app.modules.org.schemas import CreateDepartmentRequest
from app.modules.org.service import create_department
from app.modules.plans.schemas import CreatePlanRequest, PlanQuotasInput, UpdatePlanRequest
from app.modules.plans.service import create_plan, update_plan
from app.modules.platform.service import create_platform_admin
from app.modules.roles.schemas import (
    CreateRoleAssignmentRequest,
    CreateRoleRequest,
    RoleDataScopeConfig,
    RoleFieldPolicyItem,
)
from app.modules.roles.service import create_role, create_role_assignment, grant_tenant_admin_execute
from app.modules.settings.schemas import TenantSettingChangeInput, UpdateTenantSettingsRequest
from app.modules.settings.service import get_tenant_settings, update_tenant_settings
from app.modules.tenants.schemas import CreateTenantRequest, ExistingInitialAdminInput
from app.modules.tenants.service import create_tenant_by_platform_admin
from app.modules.users.schemas import (
    CreateEmployeeRequest,
    ExistingEmployeeAccountInput,
    NewEmployeeAccountInput,
    TransferEmployeeRequest,
)
from app.modules.users.service import create_employee, transfer_employee
from app.tasks.app import import_task_modules
from app.tasks.outbox_relay import relay_tenant_outbox
from app.tasks.worker import drain_queued_tasks_once
from app.tenancy import (
    TenantEnginePool,
    dispose_all_tenant_engines,
    open_tenant_session,
    tenant_database_lock_key,
    tenant_database_name,
    tenant_identity_marker,
    validate_tenant_database_name,
)
from app.tenancy.migration_engine import create_migration_sync_engine
from scripts._git_env import sanitized_git_env
from scripts._pg_admin import (
    drop_database_force,
    lookup_database_comment,
    set_database_comment,
    to_psycopg_dsn,
)
from scripts._pg_admin import (
    lookup_database_and_comment as _lookup_database_and_comment,
)

logger = logging.getLogger(__name__)

BACKEND_DIR: Final[Path] = Path(__file__).resolve().parent.parent
REPO_ROOT: Final[Path] = BACKEND_DIR.parent
ALEMBIC_INI: Final[Path] = BACKEND_DIR / "alembic.ini"

AUTO_ENV_FILES: Final[object] = object()
# 应用共享启动配置（与 app.core.settings 保持完全一致的来源与优先级：os.environ > backend/.env > .env）
_DEFAULT_APP_ENV_FILES: Final[tuple[Path, ...]] = (
    REPO_ROOT / ".env",
    BACKEND_DIR / ".env",
)
# 本地开发管理连接配置（优先级：os.environ > backend/.env.local > .env.local）
_DEFAULT_LOCAL_ENV_FILES: Final[tuple[Path, ...]] = (
    REPO_ROOT / ".env.local",
    BACKEND_DIR / ".env.local",
)

# 本切片命令严格只允许读取以下 3 个环境变量，禁止自行扩展未签定变量，也不触碰 .env.local 中其他密钥
_APP_SHARED_ENV_KEYS: Final[frozenset[str]] = frozenset({"APP_ENV", "PLATFORM_DATABASE_URL"})
_LOCAL_DEV_ENV_KEYS: Final[frozenset[str]] = frozenset({"DEV_POSTGRES_ADMIN_URL"})
_ALLOWED_ENV_KEYS: Final[frozenset[str]] = _APP_SHARED_ENV_KEYS | _LOCAL_DEV_ENV_KEYS

# 开发种子默认平台管理员非敏感常量（初始密码由 T3 服务层安全随机生成并仅打印一次）
DEFAULT_SEED_ADMIN_USERNAME: Final[str] = "admin"
DEFAULT_SEED_ADMIN_DISPLAY_NAME: Final[str] = "平台管理员"
DEFAULT_SEED_ADMIN_EMAIL: Final[str] = "admin@example.com"

# 开发种子默认基础套餐与双开发租户常量（只经服务层与真实开通任务创建）
DEFAULT_SEED_PLAN_CODE: Final[str] = "basic"
DEFAULT_SEED_PLAN_NAME: Final[str] = "基础套餐"
DEFAULT_SEED_TENANTS: Final[tuple[tuple[str, str], ...]] = (
    ("alpha", "开发租户 Alpha"),
    ("beta", "开发租户 Beta"),
)

OWNER_MARKER_SCHEMA: Final[str] = "zghmvp-ai-admin.dev-db-owner.v1"
OWNER_MARKER_KIND_PLATFORM: Final[str] = "platform"
OWNER_MARKER_KIND_DEMO_BIZ: Final[str] = "demo_biz"
WORKTREE_ID_FILENAME: Final[str] = "zghmvp-dev-worktree-id"
_LOCK_DATABASE_NAME: Final[str] = "postgres"

# 拒绝所有可改写路由目标/身份/库名或透传明文口令的查询参数（对齐 app.core.settings 并彻底消除 libpq 隐式覆盖）
_FORBIDDEN_QUERY_PARAMS: Final[frozenset[str]] = frozenset(
    {
        "dbname",
        "database",
        "service",
        "servicefile",
        "user",
        "password",
        "sslpassword",
        "host",
        "port",
        "hostaddr",
        "target_session_attrs",
        "load_balance_hosts",
    }
)
_SYSTEM_DATABASES: Final[frozenset[str]] = frozenset({"postgres", "template0", "template1"})
_DATABASE_NAME_RE: Final[re.Pattern[str]] = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_-]{0,62}$")
_MIN_PORT: Final[int] = 1
_MAX_PORT: Final[int] = 65535


class DevEnvError(RuntimeError):
    """开发环境命令前置校验、归属核对或执行失败时抛出的明确中文错误。"""


class _CliArgumentError(Exception):
    """命令行参数解析错误（统一转为中文提示与退出码 2）。"""


@dataclass(frozen=True)
class WorktreeIdentity:
    """当前 Git worktree 的生命周期身份（由私有 <git-dir> 持久化 UUID 与规范路径共同确定）。"""

    worktree_id: str
    worktree_path: str


@dataclass(frozen=True)
class WorktreeOwnerMarker:
    """写入目标平台库 COMMENT ON DATABASE 的稳定 worktree 归属标记（绑定生命周期与具体库名）。"""

    worktree_id: str
    worktree_path: str
    database: str
    kind: str = OWNER_MARKER_KIND_PLATFORM
    schema: str = OWNER_MARKER_SCHEMA

    def to_comment(self) -> str:
        payload = {
            "database": self.database,
            "kind": self.kind,
            "schema": self.schema,
            "worktree_id": self.worktree_id,
            "worktree_path": self.worktree_path,
        }
        return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class DevEnvConfig(BaseModel):
    """开发环境建库与种子命令的已校验配置；所有连接地址使用 SecretStr 防止口令泄露。"""

    model_config = ConfigDict(frozen=True, hide_input_in_errors=True)

    app_env: AppEnv
    admin_database_url: SecretStr
    platform_database_url: SecretStr
    target_database: str


@dataclass(frozen=True)
class SeedAdminResult:
    """首个平台管理员种子执行结果。"""

    created: bool
    account_id: UUID
    username: str
    display_name: str
    email: str
    initial_password: SecretStr | None = None


@dataclass(frozen=True)
class SeedPlanResult:
    """默认基础套餐种子执行结果。"""

    created: bool
    plan_id: UUID
    code: str
    name: str
    permission_count: int
    added_permission_codes: tuple[str, ...] = ()


_SEED_TENANT_REMEDIATION: Final[str] = "请前往平台管理页续跑或放弃开通，或执行 reset 重建开发环境"


@dataclass(frozen=True)
class SeedTenantResult:
    """开发租户种子执行结果。"""

    created: bool
    tenant_id: UUID
    code: str
    name: str
    database_name: str
    status: str
    converged: bool = False


@dataclass(frozen=True)
class SeedCreatedAccountCredential:
    """黄金样表首次新建平台账号的一次性初始凭据。"""

    username: str
    display_name: str
    email: str
    tenant_code: str
    employee_no: str
    initial_credential: SecretStr


@dataclass(frozen=True)
class SeedGoldenSampleResult:
    """跨部门权限黄金样表开发种子执行汇总。"""

    created_departments: int
    created_roles: int
    created_employees: int
    created_assignments: int
    created_deny_rules: int
    created_credentials: tuple[SeedCreatedAccountCredential, ...]

    @property
    def any_created(self) -> bool:
        return (
            self.created_departments
            + self.created_roles
            + self.created_employees
            + self.created_assignments
            + self.created_deny_rules
        ) > 0


@dataclass(frozen=True)
class SeedS4SampleResult:
    """S4 数据字典与租户系统参数覆盖开发种子执行汇总（绝不写入任何敏感配置值）。"""

    created_dict_types: int
    created_dict_items: int
    created_setting_overrides: int

    @property
    def any_created(self) -> bool:
        return (self.created_dict_types + self.created_dict_items + self.created_setting_overrides) > 0


@dataclass(frozen=True)
class SeedS5aAuditorSampleResult:
    """S5A 租户审计员角色与示例账号开发种子执行汇总。"""

    created_roles: int
    created_employees: int
    created_assignments: int
    created_credentials: tuple[SeedCreatedAccountCredential, ...]

    @property
    def any_created(self) -> bool:
        return (self.created_roles + self.created_employees + self.created_assignments) > 0


@dataclass(frozen=True)
class SeedS3bSampleResult:
    """S3B 权限治理开发种子执行汇总（双租户管理员、职责分离、示例用户组与岗位权限模板）。"""

    created_employees: int
    created_admin_assignments: int
    created_sod_rules: int
    created_groups: int
    created_group_members: int
    created_group_assignments: int
    created_templates: int
    created_credentials: tuple[SeedCreatedAccountCredential, ...]

    @property
    def any_created(self) -> bool:
        return (
            self.created_employees
            + self.created_admin_assignments
            + self.created_sod_rules
            + self.created_groups
            + self.created_group_members
            + self.created_group_assignments
            + self.created_templates
        ) > 0


@dataclass(frozen=True)
class SeedS5bSampleResult:
    """S5B 公告发布员示例角色与未发布示例草稿公告开发种子执行汇总。"""

    created_roles: int
    created_drafts: int

    @property
    def any_created(self) -> bool:
        return (self.created_roles + self.created_drafts) > 0


@dataclass(frozen=True)
class SeedV2AssessmentSampleResult:
    """v2 双月考核示例（业务库、方案、已发布公式、取数配置、双月结果、调岗与部门范围经理）执行汇总。"""

    demo_biz_database: str
    created_biz_db: bool
    created_roles: int
    created_employees: int
    created_assignments: int
    created_data_sources: int
    created_schemes: int
    published_formulas: int
    configured_fetch: bool
    executed_months: tuple[str, ...]
    transferred_employee: bool
    created_credentials: tuple[SeedCreatedAccountCredential, ...]

    @property
    def any_created(self) -> bool:
        return (
            self.created_biz_db
            or self.created_roles > 0
            or self.created_employees > 0
            or self.created_assignments > 0
            or self.created_data_sources > 0
            or self.created_schemes > 0
            or self.published_formulas > 0
            or self.configured_fetch
            or bool(self.executed_months)
            or self.transferred_employee
        )


@dataclass(frozen=True)
class VerifiedTenantDatabase:
    """两阶段安全重置阶段 1 核验通过的已登记租户物理库清单条目。"""

    tenant_id: UUID
    tenant_code: str
    database_name: str
    expected_marker: str
    expected_oid: int | None = None


@dataclass(frozen=True)
class ResetDatabasesResult:
    """两阶段安全重置执行结果。"""

    platform_dropped: bool
    dropped_tenant_databases: tuple[str, ...]


def _translate_argparse_error(message: str) -> str:
    """将 argparse 错误转为稳定中文提示，绝不回显原始未知参数或取值。"""
    if message.startswith("the following arguments are required:"):
        return "缺少必填子命令，可用子命令：setup、reset"
    if message.startswith("unrecognized arguments:"):
        return "包含不支持的命令行参数，请仅使用 setup 或 reset 子命令（禁止通过命令行传入密码）"
    if "invalid choice:" in message:
        return "无效的子命令，可用子命令：setup、reset"
    return "命令行参数格式不正确，请使用 --help 查看用法"


class _ChineseArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise _CliArgumentError(_translate_argparse_error(message))


def build_parser() -> argparse.ArgumentParser:
    parser = _ChineseArgumentParser(
        prog="python -m scripts.dev_env",
        description="开发环境一键初始化与重置命令（仅限 APP_ENV=development）",
    )
    subparsers = parser.add_subparsers(dest="command", required=True, metavar="命令")

    subparsers.add_parser(
        "setup",
        help="一键初始化本 worktree 开发环境（建库、打归属标记、迁移至 head、创建管理员/基础套餐/双开发租户）",
        description=(
            "初始化或增量更新本 worktree 开发平台库与默认开发租户（alpha、beta）；重复执行跳过已存在项并保留已改密码。"
        ),
    )
    subparsers.add_parser(
        "reset",
        help="两阶段安全重置本 worktree 开发环境（先全量核验平台库与已登记租户库标记，通过后统一删库重建）",
        description=(
            "先核对目标平台库归属标记及本平台库登记的全部租户库身份标记，任一不符立即中止不删任何库；"
            "全部通过后统一删除已核验租户库与平台库并重新初始化。"
        ),
    )
    subparsers.add_parser(
        "seed-ai",
        help="仅开发环境：按本地配置幂等录入 dev_local 开发测试用模型与 5 场景默认路由（缺项跳过，不输出密钥）",
        description=(
            "仅在 APP_ENV=development 时在进程内读取 DEV_AI_BASE_URL / DEV_AI_API_KEY / DEV_AI_MODEL，"
            "经 secret_box 加密写入 dev_local 并设为 5 场景默认主路由；"
            "任一缺失则跳过且绝不输出密钥、地址、模型名或末四位。"
        ),
    )
    return parser


def _parse_local_dev_env_file(path: Path) -> dict[str, str]:
    """安全解析 .env.local，仅按白名单提取 DEV_POSTGRES_ADMIN_URL，忽略其他密钥与配置行。"""
    values: dict[str, str] = {}
    for lineno, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line.removeprefix("export ").strip()
        if "=" not in line:
            continue
        key, raw_val = line.split("=", 1)
        clean_key = key.strip()
        if clean_key not in _LOCAL_DEV_ENV_KEYS:
            continue
        try:
            values[clean_key] = _parse_env_value(raw_val, path, lineno)
        except SettingsError as exc:
            raise DevEnvError(str(exc)) from None
    return values


def _resolve_file_sequence(
    env_files: Sequence[Path] | object | None,
    *,
    default_files: tuple[Path, ...],
    param_name: str,
) -> tuple[Path, ...]:
    if env_files is AUTO_ENV_FILES:
        return default_files
    if env_files is None:
        return ()
    if not isinstance(env_files, Sequence) or isinstance(env_files, str | bytes):
        raise TypeError(f"{param_name} 必须为 Path 序列或 None")
    return tuple(env_files)


def _collect_dev_env(
    env: Mapping[str, str] | None,
    *,
    app_env_files: Sequence[Path] | object | None,
    local_env_files: Sequence[Path] | object | None,
) -> dict[str, str]:
    """严格分流读取应用共享配置（.env）与本地管理连接（.env.local），绝不让 .env.local 覆盖应用启动项。"""
    merged: dict[str, str] = {}

    for candidate in _resolve_file_sequence(
        app_env_files,
        default_files=_DEFAULT_APP_ENV_FILES,
        param_name="app_env_files",
    ):
        if candidate.is_file():
            try:
                parsed_app = _parse_env_file(candidate)
            except SettingsError as exc:
                raise DevEnvError(str(exc)) from None
            for key in _APP_SHARED_ENV_KEYS:
                if key in parsed_app:
                    merged[key] = parsed_app[key]

    for candidate in _resolve_file_sequence(
        local_env_files,
        default_files=_DEFAULT_LOCAL_ENV_FILES,
        param_name="local_env_files",
    ):
        if candidate.is_file():
            merged.update(_parse_local_dev_env_file(candidate))

    source = os.environ if env is None else env
    for key in _ALLOWED_ENV_KEYS:
        if key in source:
            merged[key] = source[key]
    return merged


def _ensure_development_env(raw_app_env: str | None) -> AppEnv:
    """在触碰任何数据库前先强校验运行环境必须为 development。"""
    stripped = (raw_app_env or "").strip()
    if not stripped:
        raise DevEnvError(
            "拒绝执行：未设置运行环境标识 APP_ENV，仅允许在开发环境（APP_ENV=development）中执行开发环境数据库命令"
        )
    try:
        app_env = AppEnv(stripped)
    except ValueError:
        raise DevEnvError(
            f"拒绝执行：当前运行环境 APP_ENV={stripped!r} 不是开发环境，仅允许 APP_ENV=development"
        ) from None
    if app_env is not AppEnv.DEVELOPMENT:
        raise DevEnvError(
            f"拒绝执行：当前运行环境为 {app_env.value}，仅允许在开发环境（APP_ENV=development）中执行此命令"
        )
    return app_env


def validate_database_name(db_name: str) -> str:
    """严格校验目标开发平台库名，拒绝系统库与非法标识符字符。"""
    clean = db_name.strip()
    if not clean or clean != db_name:
        raise DevEnvError("目标平台库名不能为空且不能包含首尾空白")
    lower = clean.lower()
    if lower in _SYSTEM_DATABASES or lower.startswith("pg_"):
        raise DevEnvError(f"拒绝操作：目标数据库「{clean}」为 PostgreSQL 系统保留库，禁止作为开发平台库创建或删除")
    if not _DATABASE_NAME_RE.fullmatch(clean):
        raise DevEnvError(
            f"目标数据库名「{clean}」格式无效：须以字母或下划线开头，"
            "仅限字母、数字、下划线（_）和连字符（-），长度不超过 63 字节"
        )
    return clean


def _extract_canonical_endpoint(parsed: URL, *, raw_url: str, env_name: str) -> tuple[URL, tuple[str, int]]:
    """强制 authority 显式声明用户名、单一主机与端口，拒绝任何路由/身份查询参数，返回规范化 URL 与端点 (host, port)。"""
    # 先核查原始 authority 中是否存在多主机逗号列表（如 host1:5432,host2:5433）
    netloc = urlsplit(raw_url).netloc
    hostport = netloc.rsplit("@", 1)[-1]
    if "," in hostport:
        raise DevEnvError(f"配置 {env_name} 禁止使用多主机连接列表，请仅指定单个 PostgreSQL 实例")

    bad_keys = sorted({key.lower() for key in parsed.query if key.lower() in _FORBIDDEN_QUERY_PARAMS})
    if bad_keys:
        raise DevEnvError(f"配置 {env_name} 不得包含禁止的查询参数：{', '.join(bad_keys)}")

    authority_user = (parsed.username or "").strip()
    if not authority_user:
        raise DevEnvError(f"配置 {env_name} 必须在连接地址中显式指定用户名（禁止省略用户名，避免受 PGUSER 影响）")

    authority_host = (parsed.host or "").strip()
    if not authority_host:
        raise DevEnvError(f"配置 {env_name} 必须在连接地址中显式指定 PostgreSQL 主机地址（禁止省略主机）")
    if "," in authority_host:
        raise DevEnvError(f"配置 {env_name} 禁止使用多主机连接列表，请仅指定单个 PostgreSQL 实例")

    if parsed.port is None or not (_MIN_PORT <= parsed.port <= _MAX_PORT):
        raise DevEnvError(f"配置 {env_name} 必须在连接地址中显式指定有效端口号（禁止省略端口，避免受 PGPORT 影响）")

    normalized_host = authority_host.lower()
    canonical_url = parsed.set(username=authority_user, host=normalized_host, port=parsed.port)
    return canonical_url, (normalized_host, parsed.port)


def _parse_and_validate_pg_url(raw_url: str, *, env_name: str) -> tuple[URL, tuple[str, int]]:
    """解析并校验 PostgreSQL 连接串；报错绝不回显原始 URL 或口令。"""
    stripped = raw_url.strip()
    if not stripped:
        raise DevEnvError(f"缺少必需配置 {env_name}，请在对应环境文件中配置")
    try:
        parsed = make_url(stripped)
    except ArgumentError, ValueError:
        raise DevEnvError(f"配置 {env_name} 连接地址格式无效") from None

    if parsed.drivername != "postgresql+psycopg":
        raise DevEnvError(f"配置 {env_name} 必须使用 postgresql+psycopg 驱动")
    if not parsed.database:
        raise DevEnvError(f"配置 {env_name} 必须包含数据库名")

    return _extract_canonical_endpoint(parsed, raw_url=stripped, env_name=env_name)


def _check_same_postgres_instance(
    admin_endpoint: tuple[str, int],
    platform_endpoint: tuple[str, int],
) -> None:
    if admin_endpoint != platform_endpoint:
        raise DevEnvError(
            "管理连接 DEV_POSTGRES_ADMIN_URL 与平台库连接 PLATFORM_DATABASE_URL "
            "必须指向同一 PostgreSQL 实例（主机与端口须唯一一致）"
        )


def _extract_secret_tokens(*urls: URL | None) -> tuple[str, ...]:
    tokens: list[str] = []
    for url in urls:
        if url is None or not url.password:
            continue
        raw_pwd = str(url.password)
        for candidate in (raw_pwd, quote(raw_pwd, safe=""), unquote(raw_pwd)):
            if candidate and candidate not in tokens:
                tokens.append(candidate)
    return tuple(tokens)


def _redact_secrets(message: str, secret_tokens: Iterable[str]) -> str:
    sanitized = message
    for token in secret_tokens:
        if token:
            sanitized = sanitized.replace(token, "***")
    return sanitized


def load_dev_env_config(
    *,
    env: Mapping[str, str] | None = None,
    app_env_files: Sequence[Path] | object | None = AUTO_ENV_FILES,
    local_env_files: Sequence[Path] | object | None = AUTO_ENV_FILES,
) -> tuple[DevEnvConfig, URL, URL]:
    """读取并校验开发环境命令配置；非开发环境立即拒绝。"""
    merged = _collect_dev_env(
        env,
        app_env_files=app_env_files,
        local_env_files=local_env_files,
    )
    app_env = _ensure_development_env(merged.get("APP_ENV"))

    admin_raw = merged.get("DEV_POSTGRES_ADMIN_URL", "")
    platform_raw = merged.get("PLATFORM_DATABASE_URL", "")
    admin_url, admin_endpoint = _parse_and_validate_pg_url(admin_raw, env_name="DEV_POSTGRES_ADMIN_URL")
    platform_url, platform_endpoint = _parse_and_validate_pg_url(platform_raw, env_name="PLATFORM_DATABASE_URL")

    target_db = validate_database_name(platform_url.database or "")
    _check_same_postgres_instance(admin_endpoint, platform_endpoint)
    if admin_url.database == target_db:
        raise DevEnvError(
            f"管理连接 DEV_POSTGRES_ADMIN_URL 不能直接指向目标平台库「{target_db}」，请指向维护库（如 postgres）"
        )

    try:
        config = DevEnvConfig(
            app_env=app_env,
            admin_database_url=SecretStr(admin_url.render_as_string(hide_password=False)),
            platform_database_url=SecretStr(platform_url.render_as_string(hide_password=False)),
            target_database=target_db,
        )
    except ValidationError:
        raise DevEnvError("开发环境配置校验失败") from None

    return config, admin_url, platform_url


def _run_git_rev_parse(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "rev-parse", *args],
        cwd=cwd,
        env=sanitized_git_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0 or not result.stdout.strip():
        raise DevEnvError("无法识别当前 Git worktree 元数据目录，请在有效 Git 工作树内执行")
    return result.stdout.strip()


def _load_or_create_worktree_lifecycle_id(git_dir: Path) -> str:
    """在 worktree 私有 <git-dir> 下原子懒生成并持久化一次性 UUID 生命周期标识（不入库、不含密钥）。"""
    if not git_dir.is_dir():
        raise DevEnvError("当前 worktree 的 Git 元数据目录不存在，无法建立或验证归属标识")

    id_file = git_dir / WORKTREE_ID_FILENAME
    if not id_file.exists():
        candidate = str(uuid4())
        tmp_file = git_dir / f".{WORKTREE_ID_FILENAME}.{os.getpid()}.{uuid4().hex}"
        try:
            fd = os.open(tmp_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(f"{candidate}\n")
                fh.flush()
            with suppress(FileExistsError):
                os.link(tmp_file, id_file)
        finally:
            with suppress(FileNotFoundError):
                tmp_file.unlink()

    raw = id_file.read_text(encoding="utf-8").strip()
    try:
        return str(UUID(raw))
    except ValueError:
        raise DevEnvError(f"worktree 生命周期标识文件 {id_file.name} 内容无效，已中止执行") from None


def resolve_worktree_identity(
    worktree_path: Path | None = None,
    *,
    worktree_git_dir: Path | None = None,
) -> WorktreeIdentity:
    """解析当前 Git worktree 的规范绝对路径与生命周期 UUID 标识。"""
    if worktree_git_dir is not None:
        if worktree_path is not None:
            canonical_path = worktree_path.resolve()
        else:
            canonical_path = Path(_run_git_rev_parse(BACKEND_DIR, "--show-toplevel")).resolve()
        git_dir = worktree_git_dir.resolve()
    else:
        probe_cwd = worktree_path.resolve() if worktree_path is not None else Path.cwd().resolve()
        canonical_path = Path(_run_git_rev_parse(probe_cwd, "--show-toplevel")).resolve()
        raw_git_dir = _run_git_rev_parse(probe_cwd, "--path-format=absolute", "--git-dir")
        git_dir = Path(raw_git_dir).resolve()

    lifecycle_id = _load_or_create_worktree_lifecycle_id(git_dir)
    return WorktreeIdentity(worktree_id=lifecycle_id, worktree_path=str(canonical_path))


def build_worktree_marker(identity: WorktreeIdentity, *, database: str) -> WorktreeOwnerMarker:
    validate_database_name(database)
    return WorktreeOwnerMarker(
        worktree_id=identity.worktree_id,
        worktree_path=identity.worktree_path,
        database=database,
    )


def parse_worktree_marker(comment: str | None) -> WorktreeOwnerMarker | None:
    """解析数据库 COMMENT ON DATABASE 中的归属标记；非本工具格式或字段非法返回 None。"""
    if not comment or not comment.strip():
        return None
    try:
        data = json.loads(comment)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    if data.get("schema") != OWNER_MARKER_SCHEMA or data.get("kind") != OWNER_MARKER_KIND_PLATFORM:
        return None
    worktree_id = data.get("worktree_id")
    worktree_path = data.get("worktree_path")
    database = data.get("database")
    if (
        not isinstance(worktree_id, str)
        or not worktree_id.strip()
        or not isinstance(worktree_path, str)
        or not worktree_path.strip()
        or not isinstance(database, str)
        or not database.strip()
    ):
        return None
    try:
        normalized_uuid = str(UUID(worktree_id.strip()))
    except ValueError:
        return None
    return WorktreeOwnerMarker(
        worktree_id=normalized_uuid,
        worktree_path=worktree_path,
        database=database,
    )


def advisory_lock_key_for_database(db_name: str) -> int:
    """按规范化目标库名生成稳定的 64 位有符号 PG 实例级咨询锁键（跨 worktree、跨维护库唯一一致）。"""
    clean_db = validate_database_name(db_name)
    digest = hashlib.sha256(f"zghmvp-ai-admin:dev-env-db-lock:v1:{clean_db}".encode()).digest()
    return int.from_bytes(digest[:8], byteorder="big", signed=True)


def _verify_marker_matches_current(
    *,
    db_name: str,
    comment: str | None,
    expected_marker: WorktreeOwnerMarker,
    action_label: str,
) -> None:
    parsed = parse_worktree_marker(comment)
    if parsed is None:
        raise DevEnvError(
            f"目标数据库「{db_name}」缺少有效的当前 worktree 归属标记，"
            f"已拒绝{action_label}（防止误操作未知或共享数据库）"
        )
    if parsed.database != db_name or parsed.database != expected_marker.database:
        raise DevEnvError(
            f"目标数据库「{db_name}」的归属标记绑定库名为「{parsed.database}」，"
            f"与当前目标库不符，已拒绝{action_label}（防止跨库复制注释绕过校验）"
        )
    if parsed.worktree_path != expected_marker.worktree_path:
        raise DevEnvError(
            f"目标数据库「{db_name}」归属于其他 worktree（{parsed.worktree_path}），"
            f"与当前 worktree（{expected_marker.worktree_path}）不符，已拒绝{action_label}"
        )
    if parsed.worktree_id != expected_marker.worktree_id:
        raise DevEnvError(
            f"目标数据库「{db_name}」归属于同路径旧 worktree 实例（生命周期标识不匹配），已拒绝{action_label}"
        )


def _verify_admin_connection_database(
    conn: psycopg.Connection[tuple[object, ...]],
    expected_admin_db: str,
) -> str:
    with conn.cursor() as cur:
        cur.execute("SELECT current_database(), current_user")
        row = cur.fetchone()
    actual_db = row[0] if row is not None else None
    actual_user = row[1] if row is not None else None
    if actual_db != expected_admin_db:
        raise DevEnvError(
            f"管理连接实际所在数据库为「{actual_db}」，与配置维护库「{expected_admin_db}」不一致，已中止操作"
        )
    if not isinstance(actual_user, str) or not actual_user:
        raise DevEnvError("无法识别管理连接当前数据库角色，已中止操作")
    return actual_user


def _verify_psycopg_target_connection_ownership(
    conn: psycopg.Connection[tuple[object, ...]],
    *,
    expected_db: str,
    expected_marker: WorktreeOwnerMarker,
    action_label: str,
) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT current_database(), pg_catalog.shobj_description(d.oid, 'pg_database') "
            "FROM pg_catalog.pg_database AS d "
            "WHERE d.datname = current_database()"
        )
        row = cur.fetchone()
    if row is None or not isinstance(row[0], str):
        raise DevEnvError(f"无法核验目标连接所在数据库，已中止{action_label}")
    actual_db = row[0]
    comment = row[1] if isinstance(row[1], str) else None
    if actual_db != expected_db:
        raise DevEnvError(f"当前连接数据库为「{actual_db}」，与目标平台库「{expected_db}」不一致，已中止{action_label}")
    _verify_marker_matches_current(
        db_name=actual_db,
        comment=comment,
        expected_marker=expected_marker,
        action_label=action_label,
    )


def _verify_sqlalchemy_target_connection_ownership(
    conn: Connection,
    *,
    expected_db: str,
    expected_marker: WorktreeOwnerMarker,
    action_label: str,
) -> None:
    row = conn.execute(
        text(
            "SELECT current_database(), pg_catalog.shobj_description(d.oid, 'pg_database') "
            "FROM pg_catalog.pg_database AS d "
            "WHERE d.datname = current_database()"
        )
    ).one()
    conn.commit()
    actual_db = str(row[0])
    comment = row[1] if isinstance(row[1], str) else None
    if actual_db != expected_db:
        raise DevEnvError(f"当前连接数据库为「{actual_db}」，与目标平台库「{expected_db}」不一致，已中止{action_label}")
    _verify_marker_matches_current(
        db_name=actual_db,
        comment=comment,
        expected_marker=expected_marker,
        action_label=action_label,
    )


async def _verify_async_target_connection_ownership(
    session: AsyncSession,
    *,
    expected_db: str,
    expected_marker: WorktreeOwnerMarker,
    action_label: str,
) -> None:
    row = (
        await session.execute(
            text(
                "SELECT current_database(), pg_catalog.shobj_description(d.oid, 'pg_database') "
                "FROM pg_catalog.pg_database AS d "
                "WHERE d.datname = current_database()"
            )
        )
    ).one()
    actual_db = str(row[0])
    comment = row[1] if isinstance(row[1], str) else None
    if actual_db != expected_db:
        raise DevEnvError(f"当前连接数据库为「{actual_db}」，与目标平台库「{expected_db}」不一致，已中止{action_label}")
    _verify_marker_matches_current(
        db_name=actual_db,
        comment=comment,
        expected_marker=expected_marker,
        action_label=action_label,
    )


@contextmanager
def _locked_admin_connection(
    admin_url: URL,
    *,
    target_db: str,
) -> Generator[tuple[psycopg.Connection[tuple[object, ...]], str]]:
    """统一在目标 PG 实例的固定公共维护库 postgres 上获取跨进程咨询锁，避免不同维护库导致锁域分裂。"""
    expected_admin_db = admin_url.database or ""
    lock_key = advisory_lock_key_for_database(target_db)
    lock_url = admin_url.set(database=_LOCK_DATABASE_NAME)

    with psycopg.connect(to_psycopg_dsn(lock_url), autocommit=True) as lock_conn:
        lock_role = _verify_admin_connection_database(lock_conn, _LOCK_DATABASE_NAME)
        with lock_conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_lock(%s)", (lock_key,))
        try:
            if expected_admin_db == _LOCK_DATABASE_NAME:
                yield lock_conn, lock_role
            else:
                with psycopg.connect(to_psycopg_dsn(admin_url), autocommit=True) as admin_conn:
                    admin_role = _verify_admin_connection_database(admin_conn, expected_admin_db)
                    yield admin_conn, admin_role
        finally:
            try:
                if not lock_conn.closed:
                    with lock_conn.cursor() as cur:
                        cur.execute("SELECT pg_advisory_unlock(%s)", (lock_key,))
            except psycopg.Error:
                pass


def _grant_platform_role_privileges(
    admin_conn: psycopg.Connection[tuple[object, ...]],
    admin_url: URL,
    *,
    target_db: str,
    marker: WorktreeOwnerMarker,
    admin_role: str,
    platform_role: str,
) -> None:
    """分权场景下保持管理角色为库 owner，同时授予普通平台角色建表/迁移/读写所需权限。"""
    if platform_role == admin_role:
        return
    with admin_conn.cursor() as cur:
        cur.execute(
            sql.SQL("GRANT CONNECT, TEMP, CREATE ON DATABASE {} TO {}").format(
                sql.Identifier(target_db),
                sql.Identifier(platform_role),
            )
        )
    target_admin_url = admin_url.set(database=target_db)
    with psycopg.connect(to_psycopg_dsn(target_admin_url), autocommit=True) as target_admin_conn:
        _verify_psycopg_target_connection_ownership(
            target_admin_conn,
            expected_db=target_db,
            expected_marker=marker,
            action_label="授予平台角色模式权限",
        )
        with target_admin_conn.cursor() as cur:
            cur.execute(sql.SQL("GRANT USAGE, CREATE ON SCHEMA public TO {}").format(sql.Identifier(platform_role)))
            cur.execute(
                """
                DO $$
                BEGIN
                    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'zghmvp_audit_owner') THEN
                        GRANT USAGE, CREATE ON SCHEMA public TO zghmvp_audit_owner;
                    END IF;
                END
                $$;
                """
            )


def ensure_platform_database(
    admin_conn: psycopg.Connection[tuple[object, ...]],
    admin_url: URL,
    *,
    target_db: str,
    marker: WorktreeOwnerMarker,
    admin_role: str,
    platform_role: str,
) -> bool:
    """在已持锁的管理连接上确保目标平台库存在且归属当前 worktree；新创建返回 True，已存在返回 False。"""
    validate_database_name(target_db)
    exists, comment = _lookup_database_and_comment(admin_conn, target_db)
    if exists:
        _verify_marker_matches_current(
            db_name=target_db,
            comment=comment,
            expected_marker=marker,
            action_label="初始化或迁移",
        )
        _grant_platform_role_privileges(
            admin_conn,
            admin_url,
            target_db=target_db,
            marker=marker,
            admin_role=admin_role,
            platform_role=platform_role,
        )
        return False

    with admin_conn.cursor() as cur:
        cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(target_db)))
    set_database_comment(admin_conn, target_db, marker.to_comment())
    _grant_platform_role_privileges(
        admin_conn,
        admin_url,
        target_db=target_db,
        marker=marker,
        admin_role=admin_role,
        platform_role=platform_role,
    )
    return True


def _drop_single_database_with_retry(
    conn: psycopg.Connection[tuple[object, ...]],
    *,
    db_name: str,
    db_label: str,
    raise_on_owner_privilege_error: bool = True,
) -> bool:
    """执行 DROP DATABASE（优先 WITH (FORCE)，非超管无 pg_signal_backend 时退回短时等待无 FORCE 删除）。

    返回 True 表示已删除；返回 False 仅当 raise_on_owner_privilege_error=False 且当前连接角色无库 owner 删库权限时。
    """
    try:
        drop_database_force(conn, db_name)
        return True
    except psycopg.errors.InsufficientPrivilege:
        deadline = time.monotonic() + 2.0
        with conn.cursor() as cur:
            while True:
                try:
                    cur.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(db_name)))
                    return True
                except psycopg.errors.InsufficientPrivilege:
                    if not raise_on_owner_privilege_error:
                        return False
                    raise DevEnvError(
                        f"无法删除{db_label}「{db_name}」：当前数据库角色无权删除该库，请确认库归属角色"
                    ) from None
                except psycopg.errors.ObjectInUse:
                    if time.monotonic() >= deadline:
                        raise DevEnvError(
                            f"无法删除{db_label}「{db_name}」：仍有其他角色的活跃连接未关闭，"
                            "且当前管理角色无 pg_signal_backend 强制断开权限；请关闭占用连接后重试"
                        ) from None
                    time.sleep(0.05)


def drop_owned_platform_database(
    admin_conn: psycopg.Connection[tuple[object, ...]],
    *,
    target_db: str,
    marker: WorktreeOwnerMarker,
) -> bool:
    """在已持锁的管理连接上，仅当目标平台库归属标记与当前 worktree 及库名完全匹配时才强制删除。"""
    validate_database_name(target_db)
    exists, comment = _lookup_database_and_comment(admin_conn, target_db)
    if not exists:
        return False

    _verify_marker_matches_current(
        db_name=target_db,
        comment=comment,
        expected_marker=marker,
        action_label="删除",
    )
    _drop_single_database_with_retry(
        admin_conn,
        db_name=target_db,
        db_label="目标开发平台库",
    )
    return True


def _lookup_database_oid_and_comment(
    conn: psycopg.Connection[tuple[object, ...]],
    db_name: str,
) -> tuple[int | None, str | None]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT d.oid, pg_catalog.shobj_description(d.oid, 'pg_database') "
            "FROM pg_catalog.pg_database AS d "
            "WHERE d.datname = %s",
            (db_name,),
        )
        row = cur.fetchone()
    if row is None:
        return None, None
    comment = row[1]
    return int(str(row[0])), comment if isinstance(comment, str) else None


def _verify_tenant_database_connectivity(
    platform_url: URL,
    *,
    tenant_code: str,
    database_name: str,
    expected_marker: str,
) -> None:
    """阶段 1 只读连通性核验：确认已登记租户物理库可真实连接且当前库名与身份标记严格匹配。"""
    tenant_url = platform_url.set(database=database_name)
    try:
        with psycopg.connect(to_psycopg_dsn(tenant_url), autocommit=True) as tenant_conn:
            with tenant_conn.cursor() as cur:
                cur.execute("SELECT current_database()")
                row = cur.fetchone()
            actual_comment = lookup_database_comment(tenant_conn, database_name)
    except psycopg.Error as exc:
        raise DevEnvError(
            f"登记租户「{tenant_code}」对应的物理库「{database_name}」无法连接"
            f"（{type(exc).__name__}），已中止重置，未删除任何平台库或租户库"
        ) from None
    if row is None or str(row[0]) != database_name or actual_comment != expected_marker:
        raise DevEnvError(
            f"登记租户「{tenant_code}」对应的物理库「{database_name}」连通性或身份标记核验失败，"
            "已中止重置，未删除任何平台库或租户库"
        )


def _verify_all_databases_for_reset_phase1(
    admin_conn: psycopg.Connection[tuple[object, ...]],
    platform_url: URL,
    *,
    target_db: str,
    marker: WorktreeOwnerMarker,
    platform_conn: psycopg.Connection[tuple[object, ...]] | None = None,
) -> tuple[bool, tuple[VerifiedTenantDatabase, ...]]:
    """两阶段安全重置阶段 1（全量只读核验）：核对平台库归属标记与本平台库登记的全部租户库存在性、连通性与身份标记。

    任一平台库或已登记租户库缺失（非第 1 步前状态）、不可连接或标记不符立即抛出 DevEnvError，绝不执行任何删库 DDL。
    """
    validate_database_name(target_db)
    platform_exists, platform_comment = _lookup_database_and_comment(admin_conn, target_db)
    if not platform_exists:
        return False, ()

    _verify_marker_matches_current(
        db_name=target_db,
        comment=platform_comment,
        expected_marker=marker,
        action_label="重置",
    )

    def _inspect_on_platform_conn(
        p_conn: psycopg.Connection[tuple[object, ...]],
    ) -> tuple[list[tuple[UUID, str, str, str]], bool, dict[UUID, str], set[UUID]]:
        _verify_psycopg_target_connection_ownership(
            p_conn,
            expected_db=target_db,
            expected_marker=marker,
            action_label="重置前核验已登记租户库",
        )
        registered: list[tuple[UUID, str, str, str]] = []
        has_steps_table = False
        step1_status_by_tenant: dict[UUID, str] = {}
        post_step1_tenants: set[UUID] = set()
        with p_conn.cursor() as cur:
            cur.execute("SELECT to_regclass('public.tenants')")
            table_row = cur.fetchone()
            has_tenants_table = table_row is not None and table_row[0] is not None
            if has_tenants_table:
                if not p_conn.autocommit:
                    cur.execute("LOCK TABLE public.tenants IN SHARE MODE")
                cur.execute(
                    "SELECT id, code, database_name, lifecycle_status "
                    "FROM public.tenants ORDER BY database_name ASC, id ASC"
                )
                for raw_id, raw_code, raw_db_name, raw_status in cur.fetchall():
                    try:
                        parsed_tid = UUID(str(raw_id))
                    except ValueError:
                        raise DevEnvError(
                            f"平台库「{target_db}」登记的租户编号格式无效，已中止重置，未删除任何平台库或租户库"
                        ) from None
                    registered.append((parsed_tid, str(raw_code), str(raw_db_name), str(raw_status)))

                cur.execute("SELECT to_regclass('public.tenant_provisioning_steps')")
                steps_row = cur.fetchone()
                has_steps_table = steps_row is not None and steps_row[0] is not None
                if has_steps_table:
                    if not p_conn.autocommit:
                        cur.execute("LOCK TABLE public.tenant_provisioning_steps IN SHARE MODE")
                    cur.execute("SELECT tenant_id, step_key, status FROM public.tenant_provisioning_steps")
                    for raw_tid, raw_step_key, raw_step_status in cur.fetchall():
                        with suppress(ValueError):
                            tid_val = UUID(str(raw_tid))
                            step_key_str = str(raw_step_key)
                            step_status_str = str(raw_step_status)
                            if step_key_str == ProvisioningStepKey.CREATE_DATABASE.value:
                                step1_status_by_tenant[tid_val] = step_status_str
                            elif step_status_str == ProvisioningStepStatus.SUCCEEDED.value:
                                post_step1_tenants.add(tid_val)
        return registered, has_steps_table, step1_status_by_tenant, post_step1_tenants

    if platform_conn is not None:
        (
            registered_tenants,
            has_steps_table,
            step1_status_by_tenant,
            post_step1_tenants,
        ) = _inspect_on_platform_conn(platform_conn)
    else:
        with psycopg.connect(to_psycopg_dsn(platform_url), autocommit=True) as temp_platform_conn:
            (
                registered_tenants,
                has_steps_table,
                step1_status_by_tenant,
                post_step1_tenants,
            ) = _inspect_on_platform_conn(temp_platform_conn)

    validated_rows: list[tuple[UUID, str, str, str]] = []
    for tenant_id, tenant_code, database_name, lifecycle_status in registered_tenants:
        try:
            validate_database_name(database_name)
            validate_tenant_database_name(database_name)
            expected_db_name = tenant_database_name(tenant_code)
        except (DevEnvError, ValueError) as exc:
            raise DevEnvError(
                f"登记租户「{tenant_code}」的库名「{database_name}」不符合规范（{exc}），"
                "已中止重置，未删除任何平台库或租户库"
            ) from None
        if database_name != expected_db_name or database_name == target_db:
            raise DevEnvError(
                f"登记租户「{tenant_code}」的库名「{database_name}」异常，已中止重置，未删除任何平台库或租户库"
            )
        validated_rows.append((tenant_id, tenant_code, database_name, lifecycle_status))

    if platform_conn is not None and not platform_conn.autocommit and validated_rows:
        with platform_conn.cursor() as cur:
            for _tid, _code, db_name, _status in sorted(validated_rows, key=lambda item: item[2]):
                cur.execute("SELECT pg_advisory_xact_lock(%s)", (tenant_database_lock_key(db_name),))

    pre_create_step_statuses = {
        ProvisioningStepStatus.PENDING.value,
        ProvisioningStepStatus.RUNNING.value,
        ProvisioningStepStatus.FAILED.value,
    }
    verified_tenant_dbs: list[VerifiedTenantDatabase] = []
    for tenant_id, tenant_code, database_name, lifecycle_status in validated_rows:
        tenant_oid, tenant_db_comment = _lookup_database_oid_and_comment(admin_conn, database_name)
        if tenant_oid is None:
            step1_status = step1_status_by_tenant.get(tenant_id)
            allowed_pre_create_missing = (
                lifecycle_status in {TenantLifecycleStatus.PROVISIONING.value, TenantLifecycleStatus.FAILED.value}
                and has_steps_table
                and step1_status in pre_create_step_statuses
                and tenant_id not in post_step1_tenants
            )
            if allowed_pre_create_missing:
                continue
            raise DevEnvError(
                f"登记租户「{tenant_code}」对应的物理库「{database_name}」缺失（当前状态：{lifecycle_status}），"
                "已中止重置，未删除任何平台库或租户库"
            )

        expected_tenant_marker = tenant_identity_marker(tenant_id)
        if tenant_db_comment != expected_tenant_marker:
            raise DevEnvError(
                f"登记租户「{tenant_code}」对应的物理库「{database_name}」身份标记不符"
                f"（预期归属租户 {tenant_id}），已中止重置，未删除任何平台库或租户库"
            )
        _verify_tenant_database_connectivity(
            platform_url,
            tenant_code=tenant_code,
            database_name=database_name,
            expected_marker=expected_tenant_marker,
        )
        verified_tenant_dbs.append(
            VerifiedTenantDatabase(
                tenant_id=tenant_id,
                tenant_code=tenant_code,
                database_name=database_name,
                expected_marker=expected_tenant_marker,
                expected_oid=tenant_oid,
            )
        )

    return True, tuple(verified_tenant_dbs)


def _drop_verified_tenant_database(
    admin_conn: psycopg.Connection[tuple[object, ...]],
    admin_url: URL,
    platform_url: URL,
    *,
    verified: VerifiedTenantDatabase,
    admin_role: str,
    platform_role: str,
) -> bool:
    """在阶段 2 删库前再次复核物理库 OID 与身份标记一致后删库；分权场景下回退由租户库 owner 角色删除。"""
    current_oid, _ = _lookup_database_oid_and_comment(admin_conn, verified.database_name)
    if current_oid is None:
        return False
    current_comment = lookup_database_comment(admin_conn, verified.database_name)
    if (
        verified.expected_oid is not None and current_oid != verified.expected_oid
    ) or current_comment != verified.expected_marker:
        raise DevEnvError(
            f"租户库「{verified.database_name}」身份标记或物理库标识在重置执行期间发生变更，已中止删除该库"
        )

    dropped = _drop_single_database_with_retry(
        admin_conn,
        db_name=verified.database_name,
        db_label=f"租户「{verified.tenant_code}」物理库",
        raise_on_owner_privilege_error=(platform_role == admin_role),
    )
    if dropped:
        return True

    # 分权场景下非超管管理角色不是租户库 owner，切至租户库建库角色（platform_role）在维护库上执行删除
    maint_db = admin_url.database or _LOCK_DATABASE_NAME
    platform_maint_url = platform_url.set(database=maint_db)
    with psycopg.connect(to_psycopg_dsn(platform_maint_url), autocommit=True) as owner_conn:
        oid_again, _ = _lookup_database_oid_and_comment(owner_conn, verified.database_name)
        if oid_again is None:
            return False
        comment_again = lookup_database_comment(owner_conn, verified.database_name)
        if (
            verified.expected_oid is not None and oid_again != verified.expected_oid
        ) or comment_again != verified.expected_marker:
            raise DevEnvError(
                f"租户库「{verified.database_name}」身份标记或物理库标识在重置执行期间发生变更，已中止删除该库"
            )
        _drop_single_database_with_retry(
            owner_conn,
            db_name=verified.database_name,
            db_label=f"租户「{verified.tenant_code}」物理库",
            raise_on_owner_privilege_error=True,
        )
    return True


def _read_current_registered_tenants(
    platform_conn: psycopg.Connection[tuple[object, ...]],
) -> tuple[tuple[UUID, str, str], ...]:
    with platform_conn.cursor() as cur:
        cur.execute("SELECT to_regclass('public.tenants')")
        row = cur.fetchone()
        if row is None or row[0] is None:
            return ()
        cur.execute("SELECT id, code, database_name FROM public.tenants ORDER BY id ASC")
        return tuple((UUID(str(raw_id)), str(raw_code), str(raw_db)) for raw_id, raw_code, raw_db in cur.fetchall())


def _fence_and_terminate_platform_sessions(
    admin_conn: psycopg.Connection[tuple[object, ...]],
    platform_conn: psycopg.Connection[tuple[object, ...]],
    *,
    target_db: str,
) -> None:
    """封闭目标平台库新连接（ALLOW_CONNECTIONS false）并终止除当前核验连接外的全部外部会话。"""
    plat_pid = platform_conn.info.backend_pid
    admin_pid = admin_conn.info.backend_pid
    with admin_conn.cursor() as cur:
        cur.execute(sql.SQL("ALTER DATABASE {} WITH ALLOW_CONNECTIONS false").format(sql.Identifier(target_db)))

    # 先通过同角色的 platform_conn 终止普通平台角色会话（兼容非超管分权部署），再由管理连接兜底终止其余会话
    with suppress(psycopg.Error), platform_conn.cursor() as cur:
        cur.execute(
            "SELECT pg_catalog.pg_terminate_backend(pid) "
            "FROM pg_catalog.pg_stat_activity "
            "WHERE datname = %s AND pid <> %s AND pid <> %s",
            (target_db, plat_pid, admin_pid),
        )
    platform_conn.rollback()

    with suppress(psycopg.Error), admin_conn.cursor() as cur:
        cur.execute(
            "SELECT pg_catalog.pg_terminate_backend(pid) "
            "FROM pg_catalog.pg_stat_activity "
            "WHERE datname = %s AND pid <> %s AND pid <> %s",
            (target_db, plat_pid, admin_pid),
        )

    deadline = time.monotonic() + 2.0
    while True:
        with admin_conn.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) FROM pg_catalog.pg_stat_activity WHERE datname = %s AND pid <> %s AND pid <> %s",
                (target_db, plat_pid, admin_pid),
            )
            cnt_row = cur.fetchone()
            remaining = int(str(cnt_row[0])) if cnt_row is not None else 0
        if remaining == 0:
            return
        if time.monotonic() >= deadline:
            raise DevEnvError(
                f"无法封闭平台库「{target_db}」的外部活跃连接（仍有 {remaining} 个会话未退出），"
                "已中止重置，未删除任何平台库或租户库"
            )
        time.sleep(0.025)


def _terminate_backends_on_databases(
    admin_conn: psycopg.Connection[tuple[object, ...]],
    admin_url: URL,
    platform_url: URL,
    *,
    db_names: Sequence[str],
    admin_role: str,
    platform_role: str,
) -> None:
    if not db_names:
        return
    names_list = list(db_names)
    admin_pid = admin_conn.info.backend_pid
    with suppress(psycopg.Error), admin_conn.cursor() as cur:
        cur.execute(
            "SELECT pg_catalog.pg_terminate_backend(pid) "
            "FROM pg_catalog.pg_stat_activity "
            "WHERE datname = ANY(%s) AND pid <> %s",
            (names_list, admin_pid),
        )
    if platform_role != admin_role:
        maint_db = admin_url.database or _LOCK_DATABASE_NAME
        platform_maint_url = platform_url.set(database=maint_db)
        with (
            suppress(psycopg.Error),
            psycopg.connect(to_psycopg_dsn(platform_maint_url), autocommit=True) as owner_conn,
            owner_conn.cursor() as cur,
        ):
            cur.execute(
                "SELECT pg_catalog.pg_terminate_backend(pid) "
                "FROM pg_catalog.pg_stat_activity "
                "WHERE datname = ANY(%s) AND pid <> %s",
                (names_list, owner_conn.info.backend_pid),
            )


def reset_owned_databases_two_phase(
    admin_conn: psycopg.Connection[tuple[object, ...]],
    admin_url: URL,
    platform_url: URL,
    *,
    target_db: str,
    marker: WorktreeOwnerMarker,
    admin_role: str,
    platform_role: str,
) -> ResetDatabasesResult:
    """两阶段安全重置：先封闭平台库外部连接并清退外部会话，再执行阶段 1 全量只读核验与阶段 2 删库。"""
    validate_database_name(target_db)
    platform_exists, platform_comment = _lookup_database_and_comment(admin_conn, target_db)
    if not platform_exists:
        return ResetDatabasesResult(platform_dropped=False, dropped_tenant_databases=())

    _verify_marker_matches_current(
        db_name=target_db,
        comment=platform_comment,
        expected_marker=marker,
        action_label="重置",
    )

    dropped_tenants: list[str] = []
    connections_fenced = False
    try:
        with psycopg.connect(to_psycopg_dsn(platform_url), autocommit=False) as platform_conn:
            _verify_psycopg_target_connection_ownership(
                platform_conn,
                expected_db=target_db,
                expected_marker=marker,
                action_label="重置前封闭平台库外部连接",
            )
            platform_conn.rollback()

            # R2-B3：在读取权威阶段 1 快照前封闭平台库新连接并终止其余会话，杜绝并发 worker 跨阶段漏建租户库
            connections_fenced = True
            _fence_and_terminate_platform_sessions(admin_conn, platform_conn, target_db=target_db)
            platform_conn.rollback()

            registered_snapshot_phase1 = _read_current_registered_tenants(platform_conn)
            platform_exists_checked, verified_tenant_dbs = _verify_all_databases_for_reset_phase1(
                admin_conn,
                platform_url,
                target_db=target_db,
                marker=marker,
                platform_conn=platform_conn,
            )
            if not platform_exists_checked:
                connections_fenced = False
                return ResetDatabasesResult(platform_dropped=False, dropped_tenant_databases=())

            registered_snapshot_phase2 = _read_current_registered_tenants(platform_conn)
            if registered_snapshot_phase2 != registered_snapshot_phase1:
                raise DevEnvError("平台库已登记租户集合在重置核验期间发生变动，已中止重置，未删除任何数据库")

            platform_conn.rollback()

        candidate_db_names = [db_name for _tid, _code, db_name in registered_snapshot_phase1]
        tenant_pg_lock_keys = sorted({advisory_lock_key_for_database(db_name) for db_name in candidate_db_names})
        lock_url = admin_url.set(database=_LOCK_DATABASE_NAME)
        acquired_keys: list[int] = []
        with psycopg.connect(to_psycopg_dsn(lock_url), autocommit=True) as tenant_lock_conn:
            try:
                if tenant_pg_lock_keys:
                    with tenant_lock_conn.cursor() as cur:
                        for key in tenant_pg_lock_keys:
                            cur.execute("SELECT pg_advisory_lock(%s)", (key,))
                            acquired_keys.append(key)

                _terminate_backends_on_databases(
                    admin_conn,
                    admin_url,
                    platform_url,
                    db_names=candidate_db_names,
                    admin_role=admin_role,
                    platform_role=platform_role,
                )

                verified_by_db = {item.database_name: item for item in verified_tenant_dbs}
                for reg_tid, reg_code, reg_db_name in registered_snapshot_phase1:
                    verified_item = verified_by_db.get(reg_db_name)
                    if verified_item is not None:
                        if _drop_verified_tenant_database(
                            admin_conn,
                            admin_url,
                            platform_url,
                            verified=verified_item,
                            admin_role=admin_role,
                            platform_role=platform_role,
                        ):
                            dropped_tenants.append(reg_db_name)
                        continue

                    # 阶段 1 允许缺失的第 1 步前租户：再次核查是否出现带该租户标记的残留库
                    extra_oid, extra_comment = _lookup_database_oid_and_comment(admin_conn, reg_db_name)
                    expected_marker = tenant_identity_marker(reg_tid)
                    if (
                        extra_oid is not None
                        and extra_comment == expected_marker
                        and _drop_verified_tenant_database(
                            admin_conn,
                            admin_url,
                            platform_url,
                            verified=VerifiedTenantDatabase(
                                tenant_id=reg_tid,
                                tenant_code=reg_code,
                                database_name=reg_db_name,
                                expected_marker=expected_marker,
                                expected_oid=extra_oid,
                            ),
                            admin_role=admin_role,
                            platform_role=platform_role,
                        )
                    ):
                        dropped_tenants.append(reg_db_name)
            finally:
                if acquired_keys and not tenant_lock_conn.closed:
                    with suppress(psycopg.Error), tenant_lock_conn.cursor() as cur:
                        for key in reversed(acquired_keys):
                            cur.execute("SELECT pg_advisory_unlock(%s)", (key,))

        _drop_owned_demo_biz_database_if_exists(
            admin_conn,
            target_db=target_db,
            marker=marker,
        )

        platform_dropped = drop_owned_platform_database(
            admin_conn,
            target_db=target_db,
            marker=marker,
        )
        connections_fenced = False
        return ResetDatabasesResult(
            platform_dropped=platform_dropped,
            dropped_tenant_databases=tuple(dropped_tenants),
        )
    except BaseException:
        if connections_fenced:
            with suppress(psycopg.Error):
                still_exists, _ = _lookup_database_and_comment(admin_conn, target_db)
                if still_exists:
                    with admin_conn.cursor() as cur:
                        cur.execute(
                            sql.SQL("ALTER DATABASE {} WITH ALLOW_CONNECTIONS true").format(sql.Identifier(target_db))
                        )
        raise


def migrate_platform_database(
    platform_url: URL,
    *,
    target_db: str,
    marker: WorktreeOwnerMarker,
) -> None:
    """在目标开发平台库的实际物理连接上复核库名与归属标记，确认一致后运行 platform 迁移树到 head。"""
    from app.tenancy.schema_version import load_alembic_config

    cfg = load_alembic_config(ALEMBIC_INI, ini_section="platform")
    engine = create_migration_sync_engine(platform_url)
    try:
        with engine.connect() as conn:
            _verify_sqlalchemy_target_connection_ownership(
                conn,
                expected_db=target_db,
                expected_marker=marker,
                action_label="迁移",
            )
            cfg.attributes["connection"] = conn
            command.upgrade(cfg, "head")
    finally:
        engine.dispose()


def _resolve_os_user() -> str:
    try:
        os_user = pwd.getpwuid(os.getuid()).pw_name.strip()
    except (KeyError, OSError) as exc:
        raise DevEnvError("无法根据当前进程 UID 获取操作系统用户名，已中止执行") from exc
    if not os_user:
        raise DevEnvError("无法根据当前进程 UID 获取操作系统用户名，已中止执行")
    return os_user


async def seed_first_platform_admin(
    platform_db_url: str,
    *,
    target_db: str,
    marker: WorktreeOwnerMarker,
    username: str = DEFAULT_SEED_ADMIN_USERNAME,
    display_name: str = DEFAULT_SEED_ADMIN_DISPLAY_NAME,
    email: str = DEFAULT_SEED_ADMIN_EMAIL,
    os_user: str,
    hostname: str,
) -> SeedAdminResult:
    """在实际物理会话连接上复核库名与归属标记后执行首个平台管理员种子（已存在保留原密码，否则调 T3 服务层）。"""
    engine = create_platform_engine(platform_db_url)
    session_factory = create_platform_session_factory(engine)
    try:
        async with session_factory() as session:
            await _verify_async_target_connection_ownership(
                session,
                expected_db=target_db,
                expected_marker=marker,
                action_label="执行开发种子",
            )

            existing_row = (
                await session.execute(
                    select(
                        PlatformAccount.id,
                        PlatformAccount.username,
                        PlatformAccount.display_name,
                        PlatformAccount.email,
                        PlatformAdmin.account_id.label("admin_account_id"),
                    )
                    .outerjoin(PlatformAdmin, PlatformAdmin.account_id == PlatformAccount.id)
                    .where(func.lower(PlatformAccount.username) == username.lower())
                )
            ).one_or_none()

            if existing_row is not None:
                if existing_row.admin_account_id is None:
                    raise DevEnvError(
                        f"用户名「{existing_row.username}」已被非平台管理员账号占用，无法跳过或覆写开发种子"
                    )
                return SeedAdminResult(
                    created=False,
                    account_id=existing_row.id,
                    username=existing_row.username,
                    display_name=existing_row.display_name,
                    email=existing_row.email,
                    initial_password=None,
                )

            created = await create_platform_admin(
                session,
                username=username,
                display_name=display_name,
                email=email,
                os_user=os_user,
                hostname=hostname,
            )
            return SeedAdminResult(
                created=True,
                account_id=created.account_id,
                username=created.username,
                display_name=created.display_name,
                email=created.email,
                initial_password=created.initial_password,
            )
    finally:
        await engine.dispose()


async def seed_default_plan(
    platform_db_url: str,
    *,
    target_db: str,
    marker: WorktreeOwnerMarker,
    actor_account_id: UUID,
    code: str = DEFAULT_SEED_PLAN_CODE,
    name: str = DEFAULT_SEED_PLAN_NAME,
) -> SeedPlanResult:
    """幂等通过套餐服务层创建默认基础套餐（默认配额，权限码为当前权限目录全部租户类权限码）。

    套餐已存在时按种子定义对账：以平台管理员身份经 update_plan 补齐后续版本新增的租户权限码（写审计），
    名称、配额与已有权限码原样保留，只增不删；已齐全时不改套餐、不写审计。
    """
    engine = create_platform_engine(platform_db_url)
    session_factory = create_platform_session_factory(engine)
    try:
        async with session_factory() as session:
            await _verify_async_target_connection_ownership(
                session,
                expected_db=target_db,
                expected_marker=marker,
                action_label="创建默认基础套餐种子",
            )
            tenant_permission_codes = list(list_permission_codes(scope=PermissionScope.TENANT))
            existing_plan = (await session.execute(select(Plan).where(Plan.code == code))).scalar_one_or_none()
            if existing_plan is not None:
                existing_codes = set(existing_plan.permission_codes)
                missing_codes = tuple(c for c in tenant_permission_codes if c not in existing_codes)
                if not missing_codes:
                    return SeedPlanResult(
                        created=False,
                        plan_id=existing_plan.id,
                        code=existing_plan.code,
                        name=existing_plan.name,
                        permission_count=len(existing_plan.permission_codes),
                    )
                updated = await update_plan(
                    session,
                    plan_id=existing_plan.id,
                    payload=UpdatePlanRequest(
                        name=existing_plan.name,
                        permission_codes=[*existing_plan.permission_codes, *missing_codes],
                        quotas=PlanQuotasInput(
                            max_users=existing_plan.max_users,
                            storage_quota_gb=existing_plan.storage_quota_gb,
                            max_concurrent_tasks=existing_plan.max_concurrent_tasks,
                            ai_monthly_token_quota=existing_plan.ai_monthly_token_quota,
                            ai_requests_per_user_per_minute=existing_plan.ai_requests_per_user_per_minute,
                        ),
                        version=existing_plan.version,
                    ),
                    actor_account_id=actor_account_id,
                )
                return SeedPlanResult(
                    created=False,
                    plan_id=updated.plan_id,
                    code=updated.code,
                    name=updated.name,
                    permission_count=updated.permission_count,
                    added_permission_codes=missing_codes,
                )

            created = await create_plan(
                session,
                payload=CreatePlanRequest(
                    code=code,
                    name=name,
                    permission_codes=tenant_permission_codes,
                ),
                actor_account_id=actor_account_id,
            )
            return SeedPlanResult(
                created=True,
                plan_id=created.plan_id,
                code=created.code,
                name=created.name,
                permission_count=created.permission_count,
            )
    finally:
        await engine.dispose()


async def _load_provisioning_failure_reason(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    lifecycle_status: TenantLifecycleStatus,
) -> str:
    failed_steps = (
        (
            await session.execute(
                select(TenantProvisioningStep)
                .where(
                    TenantProvisioningStep.tenant_id == tenant_id,
                    TenantProvisioningStep.status == ProvisioningStepStatus.FAILED,
                )
                .order_by(TenantProvisioningStep.step_number.asc())
            )
        )
        .scalars()
        .all()
    )
    if failed_steps and failed_steps[0].error_message:
        return failed_steps[0].error_message
    return f"当前状态为 {lifecycle_status.value}"


async def seed_default_tenants(
    platform_db_url: str,
    *,
    target_db: str,
    marker: WorktreeOwnerMarker,
    actor_account_id: UUID,
    plan_id: UUID,
    tenants: Sequence[tuple[str, str]] = DEFAULT_SEED_TENANTS,
) -> tuple[SeedTenantResult, ...]:
    """幂等通过租户服务层发起默认开发租户（alpha、beta）开通并收敛至就绪：

    - ready（含已到期）/ disabled / maintenance：幂等跳过，保留原 UUID、数据与管理员密码；
    - provisioning：纳入本轮真实 worker 消费批次以收敛至 ready；
    - failed（或 worker 消费后仍未达到 ready）：立即抛出 DevEnvError（非 0 退出）并输出中文原因与处置建议。
    """
    engine = create_platform_engine(platform_db_url)
    session_factory = create_platform_session_factory(engine)
    existing_results: dict[str, SeedTenantResult] = {}
    pending_drain: list[tuple[str, UUID, bool]] = []
    try:
        async with session_factory() as session:
            await _verify_async_target_connection_ownership(
                session,
                expected_db=target_db,
                expected_marker=marker,
                action_label="发起默认开发租户开通",
            )
            seed_codes = [code for code, _ in tenants]
            existing_rows_by_code = {
                row.code: row
                for row in (
                    await session.execute(
                        select(
                            Tenant.id,
                            Tenant.code,
                            Tenant.name,
                            Tenant.database_name,
                            Tenant.lifecycle_status,
                        ).where(Tenant.code.in_(seed_codes))
                    )
                ).all()
            }

            # 先全量核查是否已有处于 failed 的开发租户：一旦发现立即快速报错中止，不提前写入其余新租户
            for code, _name in tenants:
                existing_row = existing_rows_by_code.get(code)
                if existing_row is not None and existing_row.lifecycle_status is TenantLifecycleStatus.FAILED:
                    reason = await _load_provisioning_failure_reason(
                        session,
                        tenant_id=existing_row.id,
                        lifecycle_status=existing_row.lifecycle_status,
                    )
                    raise DevEnvError(f"开发租户「{code}」处于开通失败状态：{reason}。{_SEED_TENANT_REMEDIATION}")

            for code, name in tenants:
                existing_row = existing_rows_by_code.get(code)
                if existing_row is not None:
                    if existing_row.lifecycle_status is TenantLifecycleStatus.PROVISIONING:
                        pending_drain.append((code, existing_row.id, False))
                        continue
                    existing_results[code] = SeedTenantResult(
                        created=False,
                        converged=False,
                        tenant_id=existing_row.id,
                        code=existing_row.code,
                        name=existing_row.name,
                        database_name=existing_row.database_name,
                        status=existing_row.lifecycle_status.value,
                    )
                    continue

                created = await create_tenant_by_platform_admin(
                    session,
                    actor_account_id=actor_account_id,
                    payload=CreateTenantRequest(
                        code=code,
                        name=name,
                        plan_id=plan_id,
                        initial_admin=ExistingInitialAdminInput(
                            mode="existing",
                            account_id=actor_account_id,
                        ),
                    ),
                )
                pending_drain.append((code, created.tenant.tenant_id, True))

        if pending_drain:
            # 在命令内启动真实 Procrastinate worker（wait=False）同步执行 6 步开通任务直至队列清空
            await drain_queued_tasks_once(platform_db_url, migration_database_url=platform_db_url)

            async with session_factory() as verify_session:
                await _verify_async_target_connection_ownership(
                    verify_session,
                    expected_db=target_db,
                    expected_marker=marker,
                    action_label="核验默认开发租户开通结果",
                )
                for code, tenant_id, created_now in pending_drain:
                    tenant_row = await verify_session.get(Tenant, tenant_id, populate_existing=True)
                    if tenant_row is None:
                        raise DevEnvError(f"开发租户「{code}」开通记录丢失。{_SEED_TENANT_REMEDIATION}")
                    if tenant_row.lifecycle_status is not TenantLifecycleStatus.READY:
                        reason = await _load_provisioning_failure_reason(
                            verify_session,
                            tenant_id=tenant_id,
                            lifecycle_status=tenant_row.lifecycle_status,
                        )
                        raise DevEnvError(f"开发租户「{code}」开通未达到就绪状态：{reason}。{_SEED_TENANT_REMEDIATION}")
                    existing_results[code] = SeedTenantResult(
                        created=created_now,
                        converged=not created_now,
                        tenant_id=tenant_row.id,
                        code=tenant_row.code,
                        name=tenant_row.name,
                        database_name=tenant_row.database_name,
                        status=tenant_row.lifecycle_status.value,
                    )
    finally:
        await engine.dispose()

    return tuple(existing_results[code] for code, _ in tenants)


@dataclass(frozen=True)
class _GoldenRoleSpec:
    code: str
    name: str
    scope_type: TenantDataScopeType
    permission_codes: tuple[str, ...]
    phone_level: FieldPolicyLevel


@dataclass(frozen=True)
class _GoldenEmployeeSpec:
    employee_no: str
    username: str
    display_name: str
    email: str
    primary_dept_key: str
    part_time_dept_keys: tuple[str, ...] = ()
    phone: str | None = None


_ALPHA_ROLE_SPECS: Final[tuple[_GoldenRoleSpec, ...]] = (
    _GoldenRoleSpec(
        code="dept_manager",
        name="部门经理",
        scope_type=TenantDataScopeType.DEPARTMENT_AND_BELOW,
        permission_codes=(USER_EMPLOYEE_READ, USER_EMPLOYEE_EDIT, USER_EMPLOYEE_EXPORT, AI_ASSISTANT_USE),
        phone_level=FieldPolicyLevel.PLAIN,
    ),
    _GoldenRoleSpec(
        code="staff",
        name="普通成员",
        scope_type=TenantDataScopeType.DEPARTMENT,
        permission_codes=(USER_EMPLOYEE_READ, AI_ASSISTANT_USE),
        phone_level=FieldPolicyLevel.MASK,
    ),
    _GoldenRoleSpec(
        code="hidden_viewer",
        name="隐藏手机号查看员",
        scope_type=TenantDataScopeType.DEPARTMENT,
        permission_codes=(USER_EMPLOYEE_READ, AI_ASSISTANT_USE),
        phone_level=FieldPolicyLevel.HIDE,
    ),
)

_BETA_ROLE_SPECS: Final[tuple[_GoldenRoleSpec, ...]] = (
    _GoldenRoleSpec(
        code="hidden_viewer",
        name="隐藏手机号查看员",
        scope_type=TenantDataScopeType.DEPARTMENT,
        permission_codes=(USER_EMPLOYEE_READ, AI_ASSISTANT_USE),
        phone_level=FieldPolicyLevel.HIDE,
    ),
)

_ALPHA_EMPLOYEE_SPECS: Final[tuple[_GoldenEmployeeSpec, ...]] = (
    _GoldenEmployeeSpec(
        employee_no="R1",
        username="golden_r1",
        display_name="员工甲一",
        email="golden_r1@example.com",
        primary_dept_key="sales_1",
        phone="13800138001",
    ),
    _GoldenEmployeeSpec(
        employee_no="R2",
        username="golden_r2",
        display_name="员工甲二",
        email="golden_r2@example.com",
        primary_dept_key="sales_2",
        phone="13800138002",
    ),
    _GoldenEmployeeSpec(
        employee_no="R3",
        username="golden_r3",
        display_name="员工甲三",
        email="golden_r3@example.com",
        primary_dept_key="finance",
        phone="13800138003",
    ),
    _GoldenEmployeeSpec(
        employee_no="SUBJ_ZM",
        username="zhang_ming",
        display_name="张明",
        email="zhang_ming@example.com",
        primary_dept_key="sales_1",
        part_time_dept_keys=("sales_2",),
    ),
    _GoldenEmployeeSpec(
        employee_no="SUBJ_LH",
        username="li_hua",
        display_name="李华",
        email="li_hua@example.com",
        primary_dept_key="sales_1",
    ),
    _GoldenEmployeeSpec(
        employee_no="SUBJ_ZL",
        username="zhao_lei",
        display_name="赵磊",
        email="zhao_lei@example.com",
        primary_dept_key="sales_2",
    ),
    _GoldenEmployeeSpec(
        employee_no="SUBJ_WF",
        username="wang_fang",
        display_name="王芳",
        email="wang_fang@example.com",
        primary_dept_key="east",
    ),
    _GoldenEmployeeSpec(
        employee_no="SUBJ_CJ",
        username="chen_jing",
        display_name="陈静",
        email="chen_jing@example.com",
        primary_dept_key="sales_1",
    ),
)

_BETA_EMPLOYEE_SPECS: Final[tuple[_GoldenEmployeeSpec, ...]] = (
    _GoldenEmployeeSpec(
        employee_no="R4",
        username="golden_r4",
        display_name="员工乙四",
        email="golden_r4@example.com",
        primary_dept_key="ops",
        phone="13900139004",
    ),
    _GoldenEmployeeSpec(
        employee_no="SUBJ_CJ_B",
        username="chen_jing",
        display_name="陈静",
        email="chen_jing@example.com",
        primary_dept_key="ops",
    ),
)

_ALPHA_ASSIGNMENT_SPECS: Final[tuple[tuple[str, str, str], ...]] = (
    ("SUBJ_ZM", "dept_manager", "sales_1"),
    ("SUBJ_ZM", "staff", "sales_2"),
    ("SUBJ_LH", "dept_manager", "sales_1"),
    ("SUBJ_ZL", "staff", "sales_2"),
    ("SUBJ_WF", "dept_manager", "east"),
    ("SUBJ_CJ", "dept_manager", "sales_1"),
)

_BETA_ASSIGNMENT_SPECS: Final[tuple[tuple[str, str, str], ...]] = (("SUBJ_CJ_B", "hidden_viewer", "ops"),)


async def _reset_sessions(platform_session: AsyncSession, tenant_session: AsyncSession) -> None:
    if tenant_session.in_transaction():
        await tenant_session.rollback()
    if platform_session.in_transaction():
        await platform_session.rollback()


async def seed_golden_sample_data(
    platform_db_url: str,
    *,
    target_db: str,
    marker: WorktreeOwnerMarker,
    actor_account_id: UUID,
    tenant_results: Sequence[SeedTenantResult],
) -> SeedGoldenSampleResult:
    """按 ADR 0014 §2.1 经服务层幂等扩充 alpha / beta 跨部门权限黄金样表开发种子。"""
    tenant_by_code = {item.code: item for item in tenant_results}
    engine = create_platform_engine(platform_db_url)
    session_factory = create_platform_session_factory(engine)
    local_pool = TenantEnginePool()

    created_depts = 0
    created_roles = 0
    created_emps = 0
    created_assigns = 0
    created_denies = 0
    credentials: list[SeedCreatedAccountCredential] = []

    try:
        async with PolicyChangePublisher(platform_engine=engine, cache=None) as publisher:
            async with session_factory() as verify_session:
                await _verify_async_target_connection_ownership(
                    verify_session,
                    expected_db=target_db,
                    expected_marker=marker,
                    action_label="创建跨部门权限黄金样表种子",
                )

            alpha_item = tenant_by_code.get("alpha")
            if alpha_item is not None and alpha_item.status == TenantLifecycleStatus.READY.value:
                async with (
                    session_factory() as p_sess,
                    open_tenant_session(
                        alpha_item.tenant_id,
                        platform_session=p_sess,
                        engine_pool=local_pool,
                    ) as t_sess,
                ):
                    ctx = await build_cli_tenant_context(
                        p_sess,
                        t_sess,
                        tenant_id=alpha_item.tenant_id,
                        actor_account_id=actor_account_id,
                    )
                    root_id = (
                        await t_sess.execute(select(Department.id).where(Department.parent_id.is_(None)))
                    ).scalar_one()
                    dept_rows = (
                        await t_sess.execute(select(Department.id, Department.parent_id, Department.name))
                    ).all()
                    await _reset_sessions(p_sess, t_sess)

                    dept_by_parent_name: dict[tuple[UUID | None, str], UUID] = {
                        (row.parent_id, row.name): row.id for row in dept_rows
                    }
                    depts_a: dict[str, UUID] = {"root": root_id}

                    for key, parent_key, dept_name, sort_order in (
                        ("east", "root", "华东大区", 10),
                        ("finance", "root", "财务部", 20),
                        ("sales_1", "east", "销售一部", 10),
                        ("sales_2", "east", "销售二部", 20),
                    ):
                        parent_id = depts_a[parent_key]
                        existing_dept_id = dept_by_parent_name.get((parent_id, dept_name))
                        if existing_dept_id is None:
                            created_dept = await create_department(
                                ctx,
                                t_sess,
                                p_sess,
                                publisher=publisher,
                                payload=CreateDepartmentRequest(
                                    parent_id=parent_id,
                                    name=dept_name,
                                    sort_order=sort_order,
                                ),
                            )
                            await _reset_sessions(p_sess, t_sess)
                            existing_dept_id = created_dept.department_id
                            dept_by_parent_name[(parent_id, dept_name)] = existing_dept_id
                            created_depts += 1
                        depts_a[key] = existing_dept_id

                    role_rows = (await t_sess.execute(select(Role.code, Role.id))).all()
                    await _reset_sessions(p_sess, t_sess)
                    roles_a: dict[str, UUID] = {row.code: row.id for row in role_rows}

                    for r_spec in _ALPHA_ROLE_SPECS:
                        if r_spec.code not in roles_a:
                            created_role = await create_role(
                                ctx,
                                t_sess,
                                p_sess,
                                publisher=publisher,
                                payload=CreateRoleRequest(
                                    code=r_spec.code,
                                    name=r_spec.name,
                                    permission_codes=list(r_spec.permission_codes),
                                    data_scope=RoleDataScopeConfig(type=r_spec.scope_type),
                                    field_policies=[
                                        RoleFieldPolicyItem(
                                            field_key=FIELD_EMPLOYEE_PHONE,
                                            level=r_spec.phone_level,
                                        )
                                    ],
                                ),
                            )
                            await _reset_sessions(p_sess, t_sess)
                            roles_a[r_spec.code] = created_role.role_id
                            created_roles += 1

                    emp_rows = (
                        await t_sess.execute(
                            select(Employee.employee_no, Employee.id).where(
                                Employee.employee_type == EmployeeType.MEMBER.value
                            )
                        )
                    ).all()
                    await _reset_sessions(p_sess, t_sess)
                    emps_a: dict[str, UUID] = {str(row.employee_no): row.id for row in emp_rows if row.employee_no}

                    for e_spec in _ALPHA_EMPLOYEE_SPECS:
                        if e_spec.employee_no in emps_a:
                            continue
                        acc_exists = (
                            await p_sess.execute(
                                select(PlatformAccount.id).where(
                                    func.lower(PlatformAccount.username) == e_spec.username.lower()
                                )
                            )
                        ).scalar_one_or_none() is not None
                        await _reset_sessions(p_sess, t_sess)

                        account_payload = (
                            ExistingEmployeeAccountInput(mode="existing", login=e_spec.username)
                            if acc_exists
                            else NewEmployeeAccountInput(
                                mode="new",
                                username=e_spec.username,
                                display_name=e_spec.display_name,
                                email=e_spec.email,
                            )
                        )
                        created_emp = await create_employee(
                            ctx,
                            t_sess,
                            p_sess,
                            payload=CreateEmployeeRequest(
                                account=account_payload,
                                employee_no=e_spec.employee_no,
                                display_name=e_spec.display_name,
                                phone=e_spec.phone,
                                primary_department_id=depts_a[e_spec.primary_dept_key],
                                part_time_department_ids=[depts_a[k] for k in e_spec.part_time_dept_keys],
                            ),
                        )
                        await _reset_sessions(p_sess, t_sess)
                        emps_a[e_spec.employee_no] = created_emp.employee_id
                        created_emps += 1
                        if created_emp.initial_password is not None:
                            credentials.append(
                                SeedCreatedAccountCredential(
                                    username=created_emp.username,
                                    display_name=created_emp.display_name,
                                    email=created_emp.email,
                                    tenant_code=alpha_item.code,
                                    employee_no=created_emp.employee_no,
                                    initial_credential=SecretStr(created_emp.initial_password),
                                )
                            )

                    existing_assigns_a = {
                        (row.employee_id, row.role_id, row.department_id)
                        for row in (
                            await t_sess.execute(
                                select(
                                    EmployeeRoleAssignment.employee_id,
                                    EmployeeRoleAssignment.role_id,
                                    EmployeeRoleAssignment.department_id,
                                )
                            )
                        ).all()
                    }
                    await _reset_sessions(p_sess, t_sess)

                    for emp_no, role_code, dept_key in _ALPHA_ASSIGNMENT_SPECS:
                        emp_id = emps_a[emp_no]
                        role_id = roles_a[role_code]
                        dept_id = depts_a[dept_key]
                        if (emp_id, role_id, dept_id) in existing_assigns_a:
                            continue
                        await create_role_assignment(
                            ctx,
                            t_sess,
                            p_sess,
                            publisher=publisher,
                            payload=CreateRoleAssignmentRequest(
                                employee_id=emp_id,
                                role_id=role_id,
                                department_id=dept_id,
                            ),
                        )
                        await _reset_sessions(p_sess, t_sess)
                        existing_assigns_a.add((emp_id, role_id, dept_id))
                        created_assigns += 1

                    lh_id = emps_a["SUBJ_LH"]
                    sales1_id = depts_a["sales_1"]
                    existing_denies = {
                        (
                            row.employee_id,
                            row.department_id,
                            row.rule_type,
                            row.permission_code,
                            row.field_key,
                            row.denied_level,
                        )
                        for row in (
                            await t_sess.execute(
                                select(
                                    EmployeeDenyRule.employee_id,
                                    EmployeeDenyRule.department_id,
                                    EmployeeDenyRule.rule_type,
                                    EmployeeDenyRule.permission_code,
                                    EmployeeDenyRule.field_key,
                                    EmployeeDenyRule.denied_level,
                                ).where(EmployeeDenyRule.employee_id == lh_id)
                            )
                        ).all()
                    }
                    await _reset_sessions(p_sess, t_sess)

                    for deny_input in (
                        CreateDenyRuleRequest(
                            employee_id=lh_id,
                            department_id=sales1_id,
                            rule_type=TenantDenyRuleType.PERMISSION,
                            permission_code=USER_EMPLOYEE_EXPORT,
                        ),
                        CreateDenyRuleRequest(
                            employee_id=lh_id,
                            department_id=sales1_id,
                            rule_type=TenantDenyRuleType.FIELD,
                            field_key=FIELD_EMPLOYEE_PHONE,
                            denied_level=FieldPolicyLevel.PLAIN,
                        ),
                    ):
                        deny_key = (
                            deny_input.employee_id,
                            deny_input.department_id,
                            deny_input.rule_type.value,
                            deny_input.permission_code,
                            deny_input.field_key,
                            deny_input.denied_level.value if deny_input.denied_level is not None else None,
                        )
                        if deny_key in existing_denies:
                            continue
                        await create_deny_rule(
                            ctx,
                            t_sess,
                            p_sess,
                            publisher=publisher,
                            payload=deny_input,
                        )
                        await _reset_sessions(p_sess, t_sess)
                        existing_denies.add(deny_key)
                        created_denies += 1

            beta_item = tenant_by_code.get("beta")
            if beta_item is not None and beta_item.status == TenantLifecycleStatus.READY.value:
                async with (
                    session_factory() as p_sess,
                    open_tenant_session(
                        beta_item.tenant_id,
                        platform_session=p_sess,
                        engine_pool=local_pool,
                    ) as t_sess,
                ):
                    ctx_b = await build_cli_tenant_context(
                        p_sess,
                        t_sess,
                        tenant_id=beta_item.tenant_id,
                        actor_account_id=actor_account_id,
                    )
                    root_b_id = (
                        await t_sess.execute(select(Department.id).where(Department.parent_id.is_(None)))
                    ).scalar_one()
                    dept_rows_b = (
                        await t_sess.execute(select(Department.id, Department.parent_id, Department.name))
                    ).all()
                    await _reset_sessions(p_sess, t_sess)

                    dept_b_map: dict[tuple[UUID | None, str], UUID] = {
                        (row.parent_id, row.name): row.id for row in dept_rows_b
                    }
                    ops_id = dept_b_map.get((root_b_id, "运营部"))
                    if ops_id is None:
                        created_ops = await create_department(
                            ctx_b,
                            t_sess,
                            p_sess,
                            publisher=publisher,
                            payload=CreateDepartmentRequest(
                                parent_id=root_b_id,
                                name="运营部",
                                sort_order=10,
                            ),
                        )
                        await _reset_sessions(p_sess, t_sess)
                        ops_id = created_ops.department_id
                        created_depts += 1
                    depts_b: dict[str, UUID] = {"root": root_b_id, "ops": ops_id}

                    role_rows_b = (await t_sess.execute(select(Role.code, Role.id))).all()
                    await _reset_sessions(p_sess, t_sess)
                    roles_b: dict[str, UUID] = {row.code: row.id for row in role_rows_b}

                    for r_spec in _BETA_ROLE_SPECS:
                        if r_spec.code not in roles_b:
                            created_role_b = await create_role(
                                ctx_b,
                                t_sess,
                                p_sess,
                                publisher=publisher,
                                payload=CreateRoleRequest(
                                    code=r_spec.code,
                                    name=r_spec.name,
                                    permission_codes=list(r_spec.permission_codes),
                                    data_scope=RoleDataScopeConfig(type=r_spec.scope_type),
                                    field_policies=[
                                        RoleFieldPolicyItem(
                                            field_key=FIELD_EMPLOYEE_PHONE,
                                            level=r_spec.phone_level,
                                        )
                                    ],
                                ),
                            )
                            await _reset_sessions(p_sess, t_sess)
                            roles_b[r_spec.code] = created_role_b.role_id
                            created_roles += 1

                    emp_rows_b = (
                        await t_sess.execute(
                            select(Employee.employee_no, Employee.id).where(
                                Employee.employee_type == EmployeeType.MEMBER.value
                            )
                        )
                    ).all()
                    await _reset_sessions(p_sess, t_sess)
                    emps_b: dict[str, UUID] = {str(row.employee_no): row.id for row in emp_rows_b if row.employee_no}

                    for e_spec in _BETA_EMPLOYEE_SPECS:
                        if e_spec.employee_no in emps_b:
                            continue
                        acc_exists_b = (
                            await p_sess.execute(
                                select(PlatformAccount.id).where(
                                    func.lower(PlatformAccount.username) == e_spec.username.lower()
                                )
                            )
                        ).scalar_one_or_none() is not None
                        await _reset_sessions(p_sess, t_sess)

                        account_payload_b = (
                            ExistingEmployeeAccountInput(mode="existing", login=e_spec.username)
                            if acc_exists_b
                            else NewEmployeeAccountInput(
                                mode="new",
                                username=e_spec.username,
                                display_name=e_spec.display_name,
                                email=e_spec.email,
                            )
                        )
                        created_emp_b = await create_employee(
                            ctx_b,
                            t_sess,
                            p_sess,
                            payload=CreateEmployeeRequest(
                                account=account_payload_b,
                                employee_no=e_spec.employee_no,
                                display_name=e_spec.display_name,
                                phone=e_spec.phone,
                                primary_department_id=depts_b[e_spec.primary_dept_key],
                                part_time_department_ids=[depts_b[k] for k in e_spec.part_time_dept_keys],
                            ),
                        )
                        await _reset_sessions(p_sess, t_sess)
                        emps_b[e_spec.employee_no] = created_emp_b.employee_id
                        created_emps += 1
                        if created_emp_b.initial_password is not None:
                            credentials.append(
                                SeedCreatedAccountCredential(
                                    username=created_emp_b.username,
                                    display_name=created_emp_b.display_name,
                                    email=created_emp_b.email,
                                    tenant_code=beta_item.code,
                                    employee_no=created_emp_b.employee_no,
                                    initial_credential=SecretStr(created_emp_b.initial_password),
                                )
                            )

                    existing_assigns_b = {
                        (row.employee_id, row.role_id, row.department_id)
                        for row in (
                            await t_sess.execute(
                                select(
                                    EmployeeRoleAssignment.employee_id,
                                    EmployeeRoleAssignment.role_id,
                                    EmployeeRoleAssignment.department_id,
                                )
                            )
                        ).all()
                    }
                    await _reset_sessions(p_sess, t_sess)

                    for emp_no, role_code, dept_key in _BETA_ASSIGNMENT_SPECS:
                        emp_id = emps_b[emp_no]
                        role_id = roles_b[role_code]
                        dept_id = depts_b[dept_key]
                        if (emp_id, role_id, dept_id) in existing_assigns_b:
                            continue
                        await create_role_assignment(
                            ctx_b,
                            t_sess,
                            p_sess,
                            publisher=publisher,
                            payload=CreateRoleAssignmentRequest(
                                employee_id=emp_id,
                                role_id=role_id,
                                department_id=dept_id,
                            ),
                        )
                        await _reset_sessions(p_sess, t_sess)
                        existing_assigns_b.add((emp_id, role_id, dept_id))
                        created_assigns += 1
    finally:
        await local_pool.dispose_all()
        await dispose_all_tenant_engines()
        await engine.dispose()

    return SeedGoldenSampleResult(
        created_departments=created_depts,
        created_roles=created_roles,
        created_employees=created_emps,
        created_assignments=created_assigns,
        created_deny_rules=created_denies,
        created_credentials=tuple(credentials),
    )


_ALPHA_DICT_SPECS: Final[
    tuple[tuple[str, str, str, tuple[tuple[str, str, DictionaryItemColor, str | None], ...]], ...]
] = (
    (
        "customer_level",
        "客户等级",
        "客户分级示例字典（开发种子）",
        (
            ("vip", "核心客户", DictionaryItemColor.ACCENT, "重点客户"),
            ("standard", "标准客户", DictionaryItemColor.SUCCESS, "常规合作客户"),
            ("prospect", "潜在客户", DictionaryItemColor.DEFAULT, "待跟进线索"),
        ),
    ),
    (
        "contract_type",
        "合同类型",
        "合同业务分类示例字典（开发种子）",
        (
            ("annual", "年度框架", DictionaryItemColor.ACCENT, "按年签约"),
            ("project", "项目制", DictionaryItemColor.WARNING, "按项目里程碑结算"),
            ("trial", "试用协议", DictionaryItemColor.DEFAULT, "短期试点合作"),
        ),
    ),
)

_ALPHA_IDLE_TIMEOUT_OVERRIDE: Final[int] = 14400


async def seed_s4_sample_data(
    platform_db_url: str,
    *,
    target_db: str,
    marker: WorktreeOwnerMarker,
    actor_account_id: UUID,
    tenant_results: Sequence[SeedTenantResult],
) -> SeedS4SampleResult:
    """经服务层幂等扩充 S4 开发种子：alpha 2 个自定义字典与空闲超时覆盖，beta 水印覆盖（绝不写敏感配置）。"""
    tenant_by_code = {item.code: item for item in tenant_results}
    engine = create_platform_engine(platform_db_url)
    session_factory = create_platform_session_factory(engine)
    local_pool = TenantEnginePool()

    raw_enc_key = os.environ.get("CONFIG_ENCRYPTION_KEY", "").strip() or generate_encryption_key()
    config_store = ConfigStore(platform_engine=engine, secret_box=SecretBox(raw_enc_key), engine_pool=local_pool)
    set_default_config_store(config_store)

    created_dict_types = 0
    created_dict_items = 0
    created_setting_overrides = 0

    try:
        async with session_factory() as verify_session:
            await _verify_async_target_connection_ownership(
                verify_session,
                expected_db=target_db,
                expected_marker=marker,
                action_label="创建 S4 数据字典与参数覆盖开发种子",
            )
            await config_store.load_platform_snapshot(session=verify_session)

        alpha_item = tenant_by_code.get("alpha")
        if alpha_item is not None and alpha_item.status == TenantLifecycleStatus.READY.value:
            async with (
                session_factory() as p_sess,
                open_tenant_session(
                    alpha_item.tenant_id,
                    platform_session=p_sess,
                    engine_pool=local_pool,
                ) as t_sess,
            ):
                ctx_a = await build_cli_tenant_context(
                    p_sess,
                    t_sess,
                    tenant_id=alpha_item.tenant_id,
                    actor_account_id=actor_account_id,
                )
                existing_types = {
                    row.code: (row.id, row.version)
                    for row in (
                        await t_sess.execute(select(DictionaryType.code, DictionaryType.id, DictionaryType.version))
                    ).all()
                }
                await _reset_sessions(p_sess, t_sess)

                for code, name, description, item_specs in _ALPHA_DICT_SPECS:
                    if code not in existing_types:
                        created_type = await create_dictionary_type(
                            ctx_a,
                            t_sess,
                            p_sess,
                            CreateDictionaryTypeRequest(code=code, name=name, description=description),
                        )
                        await _reset_sessions(p_sess, t_sess)
                        created_dict_types += 1
                        type_id = created_type.type_id
                        type_version = created_type.version
                        for val, label, color, remark in item_specs:
                            await create_dictionary_item(
                                ctx_a,
                                t_sess,
                                p_sess,
                                type_id=type_id,
                                payload=CreateDictionaryItemRequest(
                                    value=val,
                                    label=label,
                                    color=color,
                                    status=DictionaryStatus.ENABLED,
                                    remark=remark,
                                    type_version=type_version,
                                ),
                            )
                            await _reset_sessions(p_sess, t_sess)
                            type_version += 1
                            created_dict_items += 1

                alpha_settings = await get_tenant_settings(p_sess, t_sess, ctx_a)
                await _reset_sessions(p_sess, t_sess)
                idle_item = next(
                    (it for it in alpha_settings.items if it.key == SESSION_IDLE_TIMEOUT_SECONDS_KEY),
                    None,
                )
                if idle_item is not None and idle_item.override_value is None:
                    platform_idle = idle_item.platform_value
                    target_idle = (
                        min(_ALPHA_IDLE_TIMEOUT_OVERRIDE, platform_idle)
                        if isinstance(platform_idle, int) and not isinstance(platform_idle, bool)
                        else _ALPHA_IDLE_TIMEOUT_OVERRIDE
                    )
                    await update_tenant_settings(
                        p_sess,
                        t_sess,
                        ctx_a,
                        payload=UpdateTenantSettingsRequest(
                            expected_version=alpha_settings.config_version,
                            changes=[
                                TenantSettingChangeInput(
                                    key=SESSION_IDLE_TIMEOUT_SECONDS_KEY,
                                    action="set",
                                    value=target_idle,
                                )
                            ],
                        ),
                    )
                    await _reset_sessions(p_sess, t_sess)
                    created_setting_overrides += 1

        beta_item = tenant_by_code.get("beta")
        if beta_item is not None and beta_item.status == TenantLifecycleStatus.READY.value:
            async with (
                session_factory() as p_sess,
                open_tenant_session(
                    beta_item.tenant_id,
                    platform_session=p_sess,
                    engine_pool=local_pool,
                ) as t_sess,
            ):
                ctx_b = await build_cli_tenant_context(
                    p_sess,
                    t_sess,
                    tenant_id=beta_item.tenant_id,
                    actor_account_id=actor_account_id,
                )
                beta_settings = await get_tenant_settings(p_sess, t_sess, ctx_b)
                await _reset_sessions(p_sess, t_sess)
                wm_item = next(
                    (it for it in beta_settings.items if it.key == WATERMARK_ENABLED_KEY),
                    None,
                )
                if wm_item is not None and wm_item.override_value is None:
                    await update_tenant_settings(
                        p_sess,
                        t_sess,
                        ctx_b,
                        payload=UpdateTenantSettingsRequest(
                            expected_version=beta_settings.config_version,
                            changes=[
                                TenantSettingChangeInput(
                                    key=WATERMARK_ENABLED_KEY,
                                    action="set",
                                    value=True,
                                )
                            ],
                        ),
                    )
                    await _reset_sessions(p_sess, t_sess)
                    created_setting_overrides += 1
    finally:
        await local_pool.dispose_all()
        await dispose_all_tenant_engines()
        await engine.dispose()

    return SeedS4SampleResult(
        created_dict_types=created_dict_types,
        created_dict_items=created_dict_items,
        created_setting_overrides=created_setting_overrides,
    )


S5A_AUDITOR_ROLE_CODE: Final[str] = "tenant_auditor"
S5A_AUDITOR_ROLE_NAME: Final[str] = "租户审计员"
S5A_AUDITOR_EMPLOYEE_NO: Final[str] = "SUBJ_SL"
S5A_AUDITOR_USERNAME: Final[str] = "sun_lin"
S5A_AUDITOR_DISPLAY_NAME: Final[str] = "孙林"
S5A_AUDITOR_EMAIL: Final[str] = "sun_lin@example.com"


async def seed_s5a_auditor_sample_data(
    platform_db_url: str,
    *,
    target_db: str,
    marker: WorktreeOwnerMarker,
    actor_account_id: UUID,
    tenant_results: Sequence[SeedTenantResult],
) -> SeedS5aAuditorSampleResult:
    """经服务层幂等扩充 S5A 租户审计员角色（audit:log:read + audit:log:export）与示例账号。"""
    tenant_by_code = {item.code: item for item in tenant_results}
    alpha_item = tenant_by_code.get("alpha")
    if alpha_item is None or alpha_item.status != TenantLifecycleStatus.READY.value:
        return SeedS5aAuditorSampleResult(
            created_roles=0,
            created_employees=0,
            created_assignments=0,
            created_credentials=(),
        )

    engine = create_platform_engine(platform_db_url)
    session_factory = create_platform_session_factory(engine)
    local_pool = TenantEnginePool()
    publisher = PolicyChangePublisher(platform_engine=engine, cache=None)

    created_roles = 0
    created_employees = 0
    created_assignments = 0
    created_credentials: list[SeedCreatedAccountCredential] = []

    try:
        async with session_factory() as verify_session:
            await _verify_async_target_connection_ownership(
                verify_session,
                expected_db=target_db,
                expected_marker=marker,
                action_label="创建 S5A 租户审计员开发种子",
            )

        async with (
            session_factory() as p_sess,
            open_tenant_session(
                alpha_item.tenant_id,
                platform_session=p_sess,
                engine_pool=local_pool,
            ) as t_sess,
        ):
            ctx = await build_cli_tenant_context(
                p_sess,
                t_sess,
                tenant_id=alpha_item.tenant_id,
                actor_account_id=actor_account_id,
            )
            root_dept_id = (
                await t_sess.execute(select(Department.id).where(Department.parent_id.is_(None)).limit(1))
            ).scalar_one_or_none()
            await _reset_sessions(p_sess, t_sess)
            if root_dept_id is None:
                raise DevEnvError("开发租户 alpha 缺少根部门，无法初始化租户审计员示例数据")

            role_id = (
                await t_sess.execute(select(Role.id).where(Role.code == S5A_AUDITOR_ROLE_CODE))
            ).scalar_one_or_none()
            await _reset_sessions(p_sess, t_sess)
            if role_id is None:
                created_role = await create_role(
                    ctx,
                    t_sess,
                    p_sess,
                    publisher=publisher,
                    payload=CreateRoleRequest(
                        code=S5A_AUDITOR_ROLE_CODE,
                        name=S5A_AUDITOR_ROLE_NAME,
                        permission_codes=[AUDIT_LOG_READ, AUDIT_LOG_EXPORT],
                        data_scope=RoleDataScopeConfig(type=TenantDataScopeType.ALL),
                        field_policies=[
                            RoleFieldPolicyItem(
                                field_key=FIELD_EMPLOYEE_PHONE,
                                level=FieldPolicyLevel.MASK,
                            )
                        ],
                    ),
                )
                await _reset_sessions(p_sess, t_sess)
                role_id = created_role.role_id
                created_roles += 1

            emp_id = (
                await t_sess.execute(
                    select(Employee.id).where(
                        Employee.employee_no == S5A_AUDITOR_EMPLOYEE_NO,
                        Employee.employee_type == EmployeeType.MEMBER.value,
                    )
                )
            ).scalar_one_or_none()
            await _reset_sessions(p_sess, t_sess)
            if emp_id is None:
                acc_exists = (
                    await p_sess.execute(
                        select(PlatformAccount.id).where(
                            func.lower(PlatformAccount.username) == S5A_AUDITOR_USERNAME.lower()
                        )
                    )
                ).scalar_one_or_none() is not None
                await _reset_sessions(p_sess, t_sess)
                account_payload = (
                    ExistingEmployeeAccountInput(mode="existing", login=S5A_AUDITOR_USERNAME)
                    if acc_exists
                    else NewEmployeeAccountInput(
                        mode="new",
                        username=S5A_AUDITOR_USERNAME,
                        display_name=S5A_AUDITOR_DISPLAY_NAME,
                        email=S5A_AUDITOR_EMAIL,
                    )
                )
                created_emp = await create_employee(
                    ctx,
                    t_sess,
                    p_sess,
                    payload=CreateEmployeeRequest(
                        account=account_payload,
                        employee_no=S5A_AUDITOR_EMPLOYEE_NO,
                        display_name=S5A_AUDITOR_DISPLAY_NAME,
                        primary_department_id=root_dept_id,
                    ),
                )
                await _reset_sessions(p_sess, t_sess)
                emp_id = created_emp.employee_id
                created_employees += 1
                if created_emp.initial_password is not None:
                    created_credentials.append(
                        SeedCreatedAccountCredential(
                            username=S5A_AUDITOR_USERNAME,
                            display_name=S5A_AUDITOR_DISPLAY_NAME,
                            email=S5A_AUDITOR_EMAIL,
                            tenant_code=alpha_item.code,
                            employee_no=S5A_AUDITOR_EMPLOYEE_NO,
                            initial_credential=SecretStr(created_emp.initial_password),
                        )
                    )

            assignment_exists = (
                await t_sess.execute(
                    select(EmployeeRoleAssignment.id).where(
                        EmployeeRoleAssignment.employee_id == emp_id,
                        EmployeeRoleAssignment.role_id == role_id,
                        EmployeeRoleAssignment.department_id == root_dept_id,
                    )
                )
            ).scalar_one_or_none() is not None
            await _reset_sessions(p_sess, t_sess)
            if not assignment_exists:
                await create_role_assignment(
                    ctx,
                    t_sess,
                    p_sess,
                    publisher=publisher,
                    payload=CreateRoleAssignmentRequest(
                        employee_id=emp_id,
                        role_id=role_id,
                        department_id=root_dept_id,
                    ),
                )
                await _reset_sessions(p_sess, t_sess)
                created_assignments += 1
    finally:
        await local_pool.dispose_all()
        await dispose_all_tenant_engines()
        await engine.dispose()

    return SeedS5aAuditorSampleResult(
        created_roles=created_roles,
        created_employees=created_employees,
        created_assignments=created_assignments,
        created_credentials=tuple(created_credentials),
    )


S3B_SECOND_ADMIN_EMPLOYEE_NO: Final[str] = "S3B_TADMIN2"
S3B_SECOND_ADMIN_USERNAME: Final[str] = "zhou_min"
S3B_SECOND_ADMIN_DISPLAY_NAME: Final[str] = "周敏"
S3B_SECOND_ADMIN_EMAIL: Final[str] = "zhou_min@example.com"
S3B_SOD_RULE_NAME: Final[str] = "角色管理与审计导出职责分离"
S3B_SOD_CODE_A: Final[str] = AUDIT_LOG_EXPORT
S3B_SOD_CODE_B: Final[str] = ROLE_ROLE_UPDATE
S3B_GROUP_CODE: Final[str] = "sales_ops_group"
S3B_GROUP_NAME: Final[str] = "销售运营示例组"
S3B_TEMPLATE_CODE: Final[str] = "sales_staff_onboarding"
S3B_TEMPLATE_NAME: Final[str] = "销售新员工标准模板"


async def seed_s3b_sample_data(
    platform_db_url: str,
    *,
    target_db: str,
    marker: WorktreeOwnerMarker,
    actor_account_id: UUID,
    tenant_results: Sequence[SeedTenantResult],
) -> SeedS3bSampleResult:
    """在 S3A 黄金样表上幂等追加 S3B 示例数据：

    - alpha 保持 2 名可用租户管理员（初始管理员 admin + 第二名租户管理员周敏 zhou_min），
      beta 保持 1 名可用租户管理员（用于跨层级补位与 #41 场景），平台保持 1 名可用平台管理员（单首管场景）；
    - alpha 追加 1 条职责分离示例规则、1 个示例用户组（组内成员张明、授予销售二部普通成员角色，
      不改变既有黄金样表有效权限）与 1 套岗位权限模板。
    """
    tenant_by_code = {item.code: item for item in tenant_results}
    alpha_item = tenant_by_code.get("alpha")
    if alpha_item is None or alpha_item.status != TenantLifecycleStatus.READY.value:
        return SeedS3bSampleResult(
            created_employees=0,
            created_admin_assignments=0,
            created_sod_rules=0,
            created_groups=0,
            created_group_members=0,
            created_group_assignments=0,
            created_templates=0,
            created_credentials=(),
        )

    engine = create_platform_engine(platform_db_url)
    session_factory = create_platform_session_factory(engine)
    local_pool = TenantEnginePool()
    publisher = PolicyChangePublisher(platform_engine=engine, cache=None)

    created_employees = 0
    created_admin_assignments = 0
    created_sod_rules = 0
    created_groups = 0
    created_group_members = 0
    created_group_assignments = 0
    created_templates = 0
    created_credentials: list[SeedCreatedAccountCredential] = []

    try:
        async with session_factory() as verify_session:
            await _verify_async_target_connection_ownership(
                verify_session,
                expected_db=target_db,
                expected_marker=marker,
                action_label="创建 S3B 权限治理开发种子",
            )

        async with (
            session_factory() as p_sess,
            open_tenant_session(
                alpha_item.tenant_id,
                platform_session=p_sess,
                engine_pool=local_pool,
            ) as t_sess,
        ):
            ctx = await build_cli_tenant_context(
                p_sess,
                t_sess,
                tenant_id=alpha_item.tenant_id,
                actor_account_id=actor_account_id,
            )
            root_dept_id = (
                await t_sess.execute(select(Department.id).where(Department.parent_id.is_(None)).limit(1))
            ).scalar_one_or_none()
            sales2_dept_id = (
                await t_sess.execute(select(Department.id).where(Department.name == "销售二部").limit(1))
            ).scalar_one_or_none()
            tenant_admin_role_id = (
                await t_sess.execute(select(Role.id).where(Role.code == TENANT_ADMIN_ROLE_CODE))
            ).scalar_one_or_none()
            staff_role_id = (await t_sess.execute(select(Role.id).where(Role.code == "staff"))).scalar_one_or_none()
            zm_emp_id = (
                await t_sess.execute(
                    select(Employee.id).where(
                        Employee.employee_no == "SUBJ_ZM",
                        Employee.employee_type == EmployeeType.MEMBER.value,
                    )
                )
            ).scalar_one_or_none()
            await _reset_sessions(p_sess, t_sess)
            if root_dept_id is None or tenant_admin_role_id is None:
                raise DevEnvError("开发租户 alpha 缺少根部门或内置租户管理员角色，无法初始化 S3B 示例数据")

            # 1. alpha 第二名可用租户管理员（周敏 zhou_min）
            second_admin_emp_id = (
                await t_sess.execute(
                    select(Employee.id).where(
                        Employee.employee_no == S3B_SECOND_ADMIN_EMPLOYEE_NO,
                        Employee.employee_type == EmployeeType.MEMBER.value,
                    )
                )
            ).scalar_one_or_none()
            await _reset_sessions(p_sess, t_sess)
            if second_admin_emp_id is None:
                acc_exists = (
                    await p_sess.execute(
                        select(PlatformAccount.id).where(
                            func.lower(PlatformAccount.username) == S3B_SECOND_ADMIN_USERNAME.lower()
                        )
                    )
                ).scalar_one_or_none() is not None
                await _reset_sessions(p_sess, t_sess)
                account_payload = (
                    ExistingEmployeeAccountInput(mode="existing", login=S3B_SECOND_ADMIN_USERNAME)
                    if acc_exists
                    else NewEmployeeAccountInput(
                        mode="new",
                        username=S3B_SECOND_ADMIN_USERNAME,
                        display_name=S3B_SECOND_ADMIN_DISPLAY_NAME,
                        email=S3B_SECOND_ADMIN_EMAIL,
                    )
                )
                created_emp = await create_employee(
                    ctx,
                    t_sess,
                    p_sess,
                    payload=CreateEmployeeRequest(
                        account=account_payload,
                        employee_no=S3B_SECOND_ADMIN_EMPLOYEE_NO,
                        display_name=S3B_SECOND_ADMIN_DISPLAY_NAME,
                        primary_department_id=root_dept_id,
                    ),
                )
                await _reset_sessions(p_sess, t_sess)
                second_admin_emp_id = created_emp.employee_id
                created_employees += 1
                if created_emp.initial_password is not None:
                    created_credentials.append(
                        SeedCreatedAccountCredential(
                            username=S3B_SECOND_ADMIN_USERNAME,
                            display_name=S3B_SECOND_ADMIN_DISPLAY_NAME,
                            email=S3B_SECOND_ADMIN_EMAIL,
                            tenant_code=alpha_item.code,
                            employee_no=S3B_SECOND_ADMIN_EMPLOYEE_NO,
                            initial_credential=SecretStr(created_emp.initial_password),
                        )
                    )

            has_admin_role = (
                await t_sess.execute(
                    select(EmployeeRoleAssignment.id).where(
                        EmployeeRoleAssignment.employee_id == second_admin_emp_id,
                        EmployeeRoleAssignment.role_id == tenant_admin_role_id,
                        EmployeeRoleAssignment.department_id == root_dept_id,
                    )
                )
            ).scalar_one_or_none() is not None
            await _reset_sessions(p_sess, t_sess)
            if not has_admin_role:
                await grant_tenant_admin_execute(
                    t_sess,
                    tenant_id=alpha_item.tenant_id,
                    employee_id=second_admin_emp_id,
                    approval_id=uuid4(),
                    actor_account_id=actor_account_id,
                    actor_employee_id=ctx.employee_id,
                    cross_tier=False,
                    publisher=publisher,
                    now=datetime.now(UTC),
                )
                await t_sess.commit()
                await _reset_sessions(p_sess, t_sess)
                created_admin_assignments += 1

            # 2. 职责分离示例规则（audit:log:export × role:role:update）
            code_a, code_b = sorted((S3B_SOD_CODE_A, S3B_SOD_CODE_B))
            sod_exists = (
                await t_sess.execute(
                    select(SodRule.id).where(
                        SodRule.permission_code_a == code_a,
                        SodRule.permission_code_b == code_b,
                    )
                )
            ).scalar_one_or_none() is not None
            await _reset_sessions(p_sess, t_sess)
            if not sod_exists:
                await create_sod_rule(
                    ctx,
                    t_sess,
                    p_sess,
                    publisher=publisher,
                    payload=CreateSodRuleRequest(
                        name=S3B_SOD_RULE_NAME,
                        permission_code_a=code_a,
                        permission_code_b=code_b,
                        description="避免同一非管理员员工同时修改角色权限并导出审计日志（S3B 开发种子）",
                    ),
                )
                await _reset_sessions(p_sess, t_sess)
                created_sod_rules += 1

            # 3. 示例用户组（sales_ops_group）
            group_id = (
                await t_sess.execute(select(UserGroup.id).where(UserGroup.code == S3B_GROUP_CODE))
            ).scalar_one_or_none()
            await _reset_sessions(p_sess, t_sess)
            if group_id is None:
                created_group = await create_user_group(
                    ctx,
                    t_sess,
                    p_sess,
                    publisher=publisher,
                    payload=CreateUserGroupRequest(
                        code=S3B_GROUP_CODE,
                        name=S3B_GROUP_NAME,
                        description="华东大区销售运营协作组（S3B 开发种子）",
                    ),
                )
                await _reset_sessions(p_sess, t_sess)
                group_id = created_group.group_id
                created_groups += 1

            if zm_emp_id is not None:
                member_exists = (
                    await t_sess.execute(
                        select(UserGroupMember.group_id).where(
                            UserGroupMember.group_id == group_id,
                            UserGroupMember.employee_id == zm_emp_id,
                        )
                    )
                ).scalar_one_or_none() is not None
                await _reset_sessions(p_sess, t_sess)
                if not member_exists:
                    await add_user_group_members(
                        ctx,
                        t_sess,
                        p_sess,
                        publisher=publisher,
                        group_id=group_id,
                        payload=AddUserGroupMembersRequest(employee_ids=[zm_emp_id]),
                    )
                    await _reset_sessions(p_sess, t_sess)
                    created_group_members += 1

            if staff_role_id is not None and sales2_dept_id is not None:
                grp_assign_exists = (
                    await t_sess.execute(
                        select(UserGroupRoleAssignment.id).where(
                            UserGroupRoleAssignment.group_id == group_id,
                            UserGroupRoleAssignment.role_id == staff_role_id,
                            UserGroupRoleAssignment.department_id == sales2_dept_id,
                        )
                    )
                ).scalar_one_or_none() is not None
                await _reset_sessions(p_sess, t_sess)
                if not grp_assign_exists:
                    await create_group_role_assignment(
                        ctx,
                        t_sess,
                        p_sess,
                        publisher=publisher,
                        group_id=group_id,
                        payload=CreateGroupRoleAssignmentRequest(
                            role_id=staff_role_id,
                            department_id=sales2_dept_id,
                        ),
                    )
                    await _reset_sessions(p_sess, t_sess)
                    created_group_assignments += 1

            # 4. 岗位权限模板示例（sales_staff_onboarding）
            template_exists = (
                await t_sess.execute(select(PermissionTemplate.id).where(PermissionTemplate.code == S3B_TEMPLATE_CODE))
            ).scalar_one_or_none() is not None
            await _reset_sessions(p_sess, t_sess)
            if not template_exists and staff_role_id is not None:
                await create_permission_template(
                    ctx,
                    t_sess,
                    p_sess,
                    publisher=publisher,
                    payload=CreatePermissionTemplateRequest(
                        code=S3B_TEMPLATE_CODE,
                        name=S3B_TEMPLATE_NAME,
                        description="新员工入职默认赋予主部门普通成员角色并加入销售运营示例组（S3B 开发种子）",
                        items=[
                            PermissionTemplateItemInput(
                                item_type=TemplateItemType.ROLE,
                                role_id=staff_role_id,
                                department_mode=TemplateDepartmentMode.TARGET_PRIMARY,
                            ),
                            PermissionTemplateItemInput(
                                item_type=TemplateItemType.GROUP,
                                group_id=group_id,
                            ),
                        ],
                    ),
                )
                await _reset_sessions(p_sess, t_sess)
                created_templates += 1
    finally:
        await local_pool.dispose_all()
        await dispose_all_tenant_engines()
        await engine.dispose()

    return SeedS3bSampleResult(
        created_employees=created_employees,
        created_admin_assignments=created_admin_assignments,
        created_sod_rules=created_sod_rules,
        created_groups=created_groups,
        created_group_members=created_group_members,
        created_group_assignments=created_group_assignments,
        created_templates=created_templates,
        created_credentials=tuple(created_credentials),
    )


S5B_PUBLISHER_ROLE_CODE: Final[str] = "announcement_publisher"
S5B_PUBLISHER_ROLE_NAME: Final[str] = "公告发布员"
S5B_SAMPLE_DRAFT_TITLE: Final[str] = "季度系统巡检安排（示例草稿）"


async def seed_s5b_sample_data(
    platform_db_url: str,
    *,
    target_db: str,
    marker: WorktreeOwnerMarker,
    actor_account_id: UUID,
    tenant_results: Sequence[SeedTenantResult],
    storage_root: Path,
) -> SeedS5bSampleResult:
    """经服务层幂等扩充 S5B 公告发布员示例角色与 1 条未发布示例草稿公告。"""
    tenant_by_code = {item.code: item for item in tenant_results}
    alpha_item = tenant_by_code.get("alpha")
    if alpha_item is None or alpha_item.status != TenantLifecycleStatus.READY.value:
        return SeedS5bSampleResult(created_roles=0, created_drafts=0)

    engine = create_platform_engine(platform_db_url)
    session_factory = create_platform_session_factory(engine)
    local_pool = TenantEnginePool()
    publisher = PolicyChangePublisher(platform_engine=engine, cache=None)

    created_roles = 0
    created_drafts = 0

    try:
        async with session_factory() as verify_session:
            await _verify_async_target_connection_ownership(
                verify_session,
                expected_db=target_db,
                expected_marker=marker,
                action_label="创建 S5B 公告发布员与示例草稿开发种子",
            )

        async with (
            session_factory() as p_sess,
            open_tenant_session(
                alpha_item.tenant_id,
                platform_session=p_sess,
                engine_pool=local_pool,
            ) as t_sess,
        ):
            ctx = await build_cli_tenant_context(
                p_sess,
                t_sess,
                tenant_id=alpha_item.tenant_id,
                actor_account_id=actor_account_id,
            )

            role_exists = (
                await t_sess.execute(select(Role.id).where(Role.code == S5B_PUBLISHER_ROLE_CODE))
            ).scalar_one_or_none() is not None
            await _reset_sessions(p_sess, t_sess)
            if not role_exists:
                await create_role(
                    ctx,
                    t_sess,
                    p_sess,
                    publisher=publisher,
                    payload=CreateRoleRequest(
                        code=S5B_PUBLISHER_ROLE_CODE,
                        name=S5B_PUBLISHER_ROLE_NAME,
                        permission_codes=[
                            ANNOUNCEMENT_ITEM_READ,
                            ANNOUNCEMENT_DRAFT_EDIT,
                            ANNOUNCEMENT_ITEM_PUBLISH,
                            ANNOUNCEMENT_ITEM_PUBLISH_URGENT,
                        ],
                        data_scope=RoleDataScopeConfig(type=TenantDataScopeType.ALL),
                        field_policies=[
                            RoleFieldPolicyItem(
                                field_key=FIELD_EMPLOYEE_PHONE,
                                level=FieldPolicyLevel.MASK,
                            )
                        ],
                    ),
                )
                await _reset_sessions(p_sess, t_sess)
                created_roles += 1

            existing_drafts = await list_tenant_announcements(
                ctx,
                t_sess,
                status=AnnouncementStatus.DRAFT,
                keyword=S5B_SAMPLE_DRAFT_TITLE,
                page=1,
                page_size=20,
            )
            await _reset_sessions(p_sess, t_sess)
            has_sample_draft = any(item.title == S5B_SAMPLE_DRAFT_TITLE for item in existing_drafts.items)
            if not has_sample_draft:
                await create_announcement_draft(
                    ctx,
                    t_sess,
                    p_sess,
                    payload=CreateAnnouncementDraftRequest(
                        title=S5B_SAMPLE_DRAFT_TITLE,
                        summary="本公告为 S5B 开发种子预置示例草稿，尚未发布，可在公告管理中继续编辑或发布。",
                        content={
                            "type": "doc",
                            "content": [
                                {
                                    "type": "heading",
                                    "attrs": {"level": 2},
                                    "content": [{"type": "text", "text": "季度系统巡检安排说明"}],
                                },
                                {
                                    "type": "paragraph",
                                    "content": [
                                        {
                                            "type": "text",
                                            "text": (
                                                "本条为未发布的示例草稿公告，用于联调富文本编辑、预览与发布确认流程。"
                                            ),
                                        }
                                    ],
                                },
                            ],
                        },
                        level=NotificationLevel.NORMAL,
                        enforced=False,
                        min_read_seconds=0,
                        targets=AnnouncementTargets(all=True),
                        pinned=False,
                    ),
                    storage_root=storage_root,
                )
                await _reset_sessions(p_sess, t_sess)
                created_drafts += 1
    finally:
        await local_pool.dispose_all()
        await dispose_all_tenant_engines()
        await engine.dispose()

    return SeedS5bSampleResult(
        created_roles=created_roles,
        created_drafts=created_drafts,
    )


V2_ASSESSMENT_DATA_SOURCE_CODE: Final[str] = "demo_sales_dw"
V2_ASSESSMENT_DATA_SOURCE_NAME: Final[str] = "示例销售业绩只读库"
V2_ASSESSMENT_BIZ_TABLE: Final[str] = "demo_sales_monthly"
V2_ASSESSMENT_SCHEME_CODE: Final[str] = "sales_monthly_demo"
V2_ASSESSMENT_SCHEME_NAME: Final[str] = "销售月度绩效考核示例方案"
V2_ASSESSMENT_MONTH_1: Final[str] = "2026-10"
V2_ASSESSMENT_MONTH_2: Final[str] = "2026-11"
V2_ASSESSMENT_MANAGER_ROLE_CODE: Final[str] = "assessment_manager"
V2_ASSESSMENT_MANAGER_ROLE_NAME: Final[str] = "考核部门经理"
V2_ASSESSMENT_SPECIALIST_ROLE_CODE: Final[str] = "assessment_specialist"
V2_ASSESSMENT_SPECIALIST_ROLE_NAME: Final[str] = "考核方案专员"
V2_MGR_S1_EMPLOYEE_NO: Final[str] = "V2_MGR_S1"
V2_MGR_S1_USERNAME: Final[str] = "assess_mgr_s1"
V2_MGR_S1_DISPLAY_NAME: Final[str] = "林一凡"
V2_MGR_S1_EMAIL: Final[str] = "assess_mgr_s1@example.com"
V2_MGR_S2_EMPLOYEE_NO: Final[str] = "V2_MGR_S2"
V2_MGR_S2_USERNAME: Final[str] = "assess_mgr_s2"
V2_MGR_S2_DISPLAY_NAME: Final[str] = "沈二鸣"
V2_MGR_S2_EMAIL: Final[str] = "assess_mgr_s2@example.com"
V2_TRANSFER_EMPLOYEE_NO: Final[str] = "V2_TRANSFER"
V2_TRANSFER_USERNAME: Final[str] = "assess_transfer"
V2_TRANSFER_DISPLAY_NAME: Final[str] = "韩调岗"
V2_TRANSFER_EMAIL: Final[str] = "assess_transfer@example.com"
V2_ASSESSMENT_FETCH_SQL: Final[str] = (
    "SELECT employee_no, department_code, sales_actual, sales_target, collection_amount, invoice_amount "
    f"FROM {V2_ASSESSMENT_BIZ_TABLE} "
    "WHERE assessment_month = $effective_month "
    "ORDER BY employee_no"
)

# 双月示例业务数据（字段：assessment_month, employee_no, department_code,
# sales_actual, sales_target, collection_amount, invoice_amount）
# - 2026-10: V2_TRANSFER 归属 sales_1；2026-11 计算前通过 transfer_employee 调岗至 sales_2
# - 覆盖 sales_1 / sales_2 / finance 三部门与 80 分上下梯度，月度人数 6->6、总量波动 <5%
_V2_DEMO_BIZ_ROWS: Final[tuple[tuple[str, str, str, float, float, float, float], ...]] = (
    (V2_ASSESSMENT_MONTH_1, "R1", "sales_1", 110.0, 100.0, 96.0, 100.0),
    (V2_ASSESSMENT_MONTH_1, "SUBJ_ZM", "sales_1", 80.0, 100.0, 80.0, 100.0),
    (V2_ASSESSMENT_MONTH_1, V2_TRANSFER_EMPLOYEE_NO, "sales_1", 95.0, 100.0, 90.0, 100.0),
    (V2_ASSESSMENT_MONTH_1, "R2", "sales_2", 100.0, 100.0, 92.0, 100.0),
    (V2_ASSESSMENT_MONTH_1, "SUBJ_ZL", "sales_2", 72.0, 100.0, 75.0, 100.0),
    (V2_ASSESSMENT_MONTH_1, "R3", "finance", 90.0, 100.0, 95.0, 100.0),
    (V2_ASSESSMENT_MONTH_2, "R1", "sales_1", 115.0, 100.0, 96.0, 100.0),
    (V2_ASSESSMENT_MONTH_2, "SUBJ_ZM", "sales_1", 85.0, 100.0, 82.0, 100.0),
    (V2_ASSESSMENT_MONTH_2, V2_TRANSFER_EMPLOYEE_NO, "sales_2", 105.0, 100.0, 96.0, 100.0),
    (V2_ASSESSMENT_MONTH_2, "R2", "sales_2", 95.0, 100.0, 96.0, 100.0),
    (V2_ASSESSMENT_MONTH_2, "SUBJ_ZL", "sales_2", 80.0, 100.0, 88.0, 100.0),
    (V2_ASSESSMENT_MONTH_2, "R3", "finance", 92.0, 100.0, 95.0, 100.0),
)


def demo_biz_database_name(target_db: str) -> str:
    """按目标平台库名确定性派生独立的示例只读业务库名（绝不命中内部平台/租户库前缀）。"""
    digest = hashlib.blake2b(target_db.encode("utf-8"), digest_size=6).hexdigest()
    return f"demo_biz_{digest}"


def demo_biz_role_name(target_db: str) -> str:
    """按目标平台库名确定性派生示例业务库只读 PostgreSQL 角色名。"""
    digest = hashlib.blake2b(target_db.encode("utf-8"), digest_size=6).hexdigest()
    return f"demo_biz_ro_{digest}"


def build_demo_biz_marker(marker: WorktreeOwnerMarker, *, database: str) -> WorktreeOwnerMarker:
    validate_database_name(database)
    return WorktreeOwnerMarker(
        worktree_id=marker.worktree_id,
        worktree_path=marker.worktree_path,
        database=database,
        kind=OWNER_MARKER_KIND_DEMO_BIZ,
    )


def _can_manage_pg_roles(conn: psycopg.Connection[tuple[object, ...]]) -> bool:
    with conn.cursor() as cur:
        cur.execute("SELECT rolsuper OR rolcreaterole FROM pg_catalog.pg_roles WHERE rolname = current_user")
        row = cur.fetchone()
    return bool(row and row[0])


def _drop_owned_demo_biz_database_if_exists(
    admin_conn: psycopg.Connection[tuple[object, ...]],
    *,
    target_db: str,
    marker: WorktreeOwnerMarker,
) -> bool:
    """在 reset 期间仅当示例业务库存在且归属标记与当前 worktree 完全匹配时才删除其库与只读角色。"""
    biz_db = demo_biz_database_name(target_db)
    biz_marker = build_demo_biz_marker(marker, database=biz_db)
    exists, comment = _lookup_database_and_comment(admin_conn, biz_db)
    dropped = False
    if exists and comment == biz_marker.to_comment():
        _drop_single_database_with_retry(
            admin_conn,
            db_name=biz_db,
            db_label="示例业务数据库",
        )
        dropped = True
    if _can_manage_pg_roles(admin_conn):
        ro_role = demo_biz_role_name(target_db)
        with suppress(psycopg.Error), admin_conn.cursor() as cur:
            cur.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(ro_role)))
    return dropped


def ensure_demo_biz_database(
    admin_conn: psycopg.Connection[tuple[object, ...]],
    admin_url: URL,
    *,
    target_db: str,
    marker: WorktreeOwnerMarker,
    provision_credentials: bool,
) -> tuple[str, str, str | None, bool]:
    """幂等准备只读示例业务库、双月销售业绩表与只读连接凭据（绝不硬编码口令，绝不拼接 f-string DDL）。"""
    biz_db = demo_biz_database_name(target_db)
    biz_marker = build_demo_biz_marker(marker, database=biz_db)
    exists, comment = _lookup_database_and_comment(admin_conn, biz_db)
    created_db = False
    if not exists:
        with admin_conn.cursor() as cur:
            cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(biz_db)))
        set_database_comment(admin_conn, biz_db, biz_marker.to_comment())
        created_db = True
    elif comment != biz_marker.to_comment():
        raise DevEnvError(f"拒绝使用示例业务库「{biz_db}」：该库归属标记与当前 worktree 不一致，已中止初始化")

    can_create_role = _can_manage_pg_roles(admin_conn)
    ro_user: str
    ro_credential: str | None = None
    if can_create_role:
        ro_user = demo_biz_role_name(target_db)
        with admin_conn.cursor() as cur:
            cur.execute("SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = %s", (ro_user,))
            role_exists = cur.fetchone() is not None
        if not role_exists:
            ro_credential = f"DemoRo#{secrets.token_urlsafe(18)}"
            with admin_conn.cursor() as cur:
                cur.execute(
                    sql.SQL("CREATE ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD {}").format(
                        sql.Identifier(ro_user),
                        sql.Literal(ro_credential),
                    )
                )
        elif provision_credentials:
            ro_credential = f"DemoRo#{secrets.token_urlsafe(18)}"
            with admin_conn.cursor() as cur:
                cur.execute(
                    sql.SQL("ALTER ROLE {} WITH LOGIN PASSWORD {}").format(
                        sql.Identifier(ro_user),
                        sql.Literal(ro_credential),
                    )
                )
    else:
        ro_user = str(admin_url.username or "")
        ro_credential = str(admin_url.password) if admin_url.password else None
        if provision_credentials and (not ro_user or not ro_credential):
            raise DevEnvError("当前管理数据库角色无 CREATEROLE 权限且连接串未提供口令，无法配置示例只读业务数据源")

    biz_url = admin_url.set(database=biz_db)
    with psycopg.connect(to_psycopg_dsn(biz_url), autocommit=False) as biz_conn:
        with biz_conn.cursor() as cur:
            cur.execute(
                sql.SQL(
                    """
                    CREATE TABLE IF NOT EXISTS {} (
                        assessment_month VARCHAR(7) NOT NULL,
                        employee_no VARCHAR(32) NOT NULL,
                        department_code VARCHAR(32) NOT NULL,
                        sales_actual DOUBLE PRECISION NOT NULL,
                        sales_target DOUBLE PRECISION NOT NULL,
                        collection_amount DOUBLE PRECISION NOT NULL,
                        invoice_amount DOUBLE PRECISION NOT NULL,
                        PRIMARY KEY (assessment_month, employee_no)
                    )
                    """
                ).format(sql.Identifier("public", V2_ASSESSMENT_BIZ_TABLE))
            )
            for row_values in _V2_DEMO_BIZ_ROWS:
                cur.execute(
                    sql.SQL(
                        """
                        INSERT INTO {} (
                            assessment_month,
                            employee_no,
                            department_code,
                            sales_actual,
                            sales_target,
                            collection_amount,
                            invoice_amount
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s)
                        ON CONFLICT (assessment_month, employee_no) DO NOTHING
                        """
                    ).format(sql.Identifier("public", V2_ASSESSMENT_BIZ_TABLE)),
                    row_values,
                )
            if can_create_role:
                cur.execute(sql.SQL("REVOKE CREATE ON SCHEMA public FROM {}").format(sql.Identifier(ro_user)))
                cur.execute(sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(sql.Identifier(ro_user)))
                cur.execute(
                    sql.SQL("GRANT SELECT ON TABLE {} TO {}").format(
                        sql.Identifier("public", V2_ASSESSMENT_BIZ_TABLE),
                        sql.Identifier(ro_user),
                    )
                )
        biz_conn.commit()

    return biz_db, ro_user, ro_credential, created_db


def _build_v2_demo_formula_definition() -> FormulaDefinition:
    """构造示例销售月度考核方案的标准双指标公式定义（含中文方案原文出处）。"""
    return FormulaDefinition(
        formula_code=V2_ASSESSMENT_SCHEME_CODE,
        version=1,
        name=V2_ASSESSMENT_SCHEME_NAME,
        effective_month=V2_ASSESSMENT_MONTH_1,
        precision_scale=2,
        rounding_mode=RoundingMode.HALF_UP,
        inputs=[
            InputBindingSpec(column_name="employee_no", label="员工工号", data_type=InputColumnType.STRING),
            InputBindingSpec(column_name="department_code", label="部门编码", data_type=InputColumnType.STRING),
            InputBindingSpec(
                column_name="sales_actual",
                label="实际销售额",
                data_type=InputColumnType.FLOAT,
                min_value=0.0,
            ),
            InputBindingSpec(
                column_name="sales_target",
                label="目标销售额",
                data_type=InputColumnType.FLOAT,
                min_value=0.0,
            ),
            InputBindingSpec(
                column_name="collection_amount",
                label="回款金额",
                data_type=InputColumnType.FLOAT,
                min_value=0.0,
            ),
            InputBindingSpec(
                column_name="invoice_amount",
                label="开票金额",
                data_type=InputColumnType.FLOAT,
                min_value=0.0,
            ),
        ],
        validation=ValidationRuleSpec(key_column="employee_no", department_column="department_code"),
        metrics=[
            MetricDefinition(
                code="sales_achievement",
                name="销售业绩达成率",
                weight=0.6,
                input_columns=["sales_actual", "sales_target"],
                steps=[
                    AchievementRateStep(actual_column="sales_actual", target_column="sales_target"),
                    PiecewiseScoreStep(
                        mode="linear",
                        bands=[
                            PiecewiseBand(min_value=0.0, max_value=0.8, score=0.0, end_score=60.0),
                            PiecewiseBand(min_value=0.8, max_value=1.0, score=60.0, end_score=100.0),
                            PiecewiseBand(min_value=1.0, max_value=1.2, include_max=True, score=100.0, end_score=120.0),
                            PiecewiseBand(min_value=1.2, max_value=None, include_min=False, score=120.0),
                        ],
                        default_score=0.0,
                    ),
                    CapFloorStep(min_score=0.0, max_score=120.0),
                ],
                source_excerpt=(
                    "条款一：销售业绩达成率（权重 60%），按实际销售额/目标销售额分段线性计分，封顶 120 分、保底 0 分。"
                ),
            ),
            MetricDefinition(
                code="collection_ratio",
                name="回款占比得分",
                weight=0.4,
                input_columns=["collection_amount", "invoice_amount"],
                steps=[
                    RatioStep(numerator_column="collection_amount", denominator_column="invoice_amount"),
                    PiecewiseScoreStep(
                        mode="step",
                        bands=[
                            PiecewiseBand(min_value=0.95, max_value=None, score=100.0),
                            PiecewiseBand(min_value=0.85, max_value=0.95, score=85.0),
                            PiecewiseBand(min_value=0.70, max_value=0.85, score=70.0),
                            PiecewiseBand(min_value=None, max_value=0.70, score=50.0),
                        ],
                        default_score=50.0,
                    ),
                ],
                source_excerpt="条款二：回款占比得分（权重 40%），按回款金额/开票金额阶梯计分，95% 以上得 100 分。",
            ),
        ],
        total_score=TotalScoreRule(normalize_weights=False, rank_method="min", tie_breaker_columns=["employee_no"]),
    )


async def seed_v2_assessment_sample_data(
    platform_db_url: str,
    *,
    admin_conn: psycopg.Connection[tuple[object, ...]],
    admin_url: URL,
    target_db: str,
    marker: WorktreeOwnerMarker,
    actor_account_id: UUID,
    tenant_results: Sequence[SeedTenantResult],
    storage_root: Path,
    encryption_key: str,
) -> SeedV2AssessmentSampleResult:
    """经服务层幂等扩充 v2 双月考核示例：只读业务库、角色/经理账号、方案与已发布公式、取数配置、双月结果及调岗隔离。"""
    biz_db = demo_biz_database_name(target_db)
    tenant_by_code = {item.code: item for item in tenant_results}
    alpha_item = tenant_by_code.get("alpha")
    if alpha_item is None or alpha_item.status != TenantLifecycleStatus.READY.value:
        return SeedV2AssessmentSampleResult(
            demo_biz_database=biz_db,
            created_biz_db=False,
            created_roles=0,
            created_employees=0,
            created_assignments=0,
            created_data_sources=0,
            created_schemes=0,
            published_formulas=0,
            configured_fetch=False,
            executed_months=(),
            transferred_employee=False,
            created_credentials=(),
        )

    # 全新 setup 进程若跳过了租户开通（未经 worker 消费），任务模块尚未导入；须先登记再转发发件箱，
    # 否则月度计算任务会被当作未登记任务拒投
    import_task_modules()

    engine = create_platform_engine(platform_db_url)
    session_factory = create_platform_session_factory(engine)
    local_pool = TenantEnginePool()
    secret_box = SecretBox(encryption_key)
    seed_settings = Settings(
        platform_database_url=SecretStr(platform_db_url),
        token_signing_key=SecretStr(secrets.token_hex(32)),
        config_encryption_key=SecretStr(encryption_key),
        app_env=AppEnv.DEVELOPMENT,
        file_storage_root=storage_root,
    )
    config_store = ConfigStore(platform_engine=engine, secret_box=secret_box, engine_pool=local_pool)
    set_default_config_store(config_store)

    created_biz_db = False
    created_roles = 0
    created_employees = 0
    created_assignments = 0
    created_data_sources = 0
    created_schemes = 0
    published_formulas = 0
    configured_fetch = False
    executed_months: list[str] = []
    transferred_employee = False
    created_credentials: list[SeedCreatedAccountCredential] = []

    try:
        async with PolicyChangePublisher(platform_engine=engine, cache=None) as publisher:
            async with session_factory() as verify_session:
                await _verify_async_target_connection_ownership(
                    verify_session,
                    expected_db=target_db,
                    expected_marker=marker,
                    action_label="创建 v2 双月考核示例开发种子",
                )
                await config_store.load_platform_snapshot(session=verify_session)

            async with (
                session_factory() as p_sess,
                open_tenant_session(
                    alpha_item.tenant_id,
                    platform_session=p_sess,
                    engine_pool=local_pool,
                ) as t_sess,
            ):
                ctx = await build_cli_tenant_context(
                    p_sess,
                    t_sess,
                    tenant_id=alpha_item.tenant_id,
                    actor_account_id=actor_account_id,
                )
                second_admin_account_id = (
                    await p_sess.execute(
                        select(PlatformAccount.id).where(
                            func.lower(PlatformAccount.username) == S3B_SECOND_ADMIN_USERNAME.lower()
                        )
                    )
                ).scalar_one_or_none()
                if second_admin_account_id is None:
                    raise DevEnvError("开发租户 alpha 缺少第二名租户管理员（zhou_min），无法完成双人公式发布审批")
                second_ctx = await build_cli_tenant_context(
                    p_sess,
                    t_sess,
                    tenant_id=alpha_item.tenant_id,
                    actor_account_id=second_admin_account_id,
                )

                dept_rows = (await t_sess.execute(select(Department.id, Department.parent_id, Department.name))).all()
                await _reset_sessions(p_sess, t_sess)
                root_dept_id = next((row.id for row in dept_rows if row.parent_id is None), None)
                sales1_dept_id = next((row.id for row in dept_rows if row.name == "销售一部"), None)
                sales2_dept_id = next((row.id for row in dept_rows if row.name == "销售二部"), None)
                if root_dept_id is None or sales1_dept_id is None or sales2_dept_id is None:
                    raise DevEnvError("开发租户 alpha 缺少根部门、销售一部或销售二部，无法初始化 v2 考核示例数据")

                # 1. 考核部门经理与考核方案专员角色（服务层幂等创建）
                existing_roles = {row.code: row.id for row in (await t_sess.execute(select(Role.code, Role.id))).all()}
                await _reset_sessions(p_sess, t_sess)

                role_defs: tuple[tuple[str, str, TenantDataScopeType, list[str]], ...] = (
                    (
                        V2_ASSESSMENT_MANAGER_ROLE_CODE,
                        V2_ASSESSMENT_MANAGER_ROLE_NAME,
                        TenantDataScopeType.DEPARTMENT_AND_BELOW,
                        [
                            ASSESSMENT_SCHEME_READ,
                            ASSESSMENT_RESULT_READ,
                            ASSESSMENT_RESULT_EXPORT,
                            ASSESSMENT_DASHBOARD_READ,
                            AI_ASSISTANT_USE,
                        ],
                    ),
                    (
                        V2_ASSESSMENT_SPECIALIST_ROLE_CODE,
                        V2_ASSESSMENT_SPECIALIST_ROLE_NAME,
                        TenantDataScopeType.ALL,
                        [
                            ASSESSMENT_SCHEME_READ,
                            ASSESSMENT_SCHEME_MANAGE,
                            ASSESSMENT_FORMULA_EDIT,
                            ASSESSMENT_FORMULA_PUBLISH_REQUEST,
                            ASSESSMENT_RUN_EXECUTE,
                            ASSESSMENT_RESULT_READ,
                            ASSESSMENT_RESULT_EXPORT,
                            ASSESSMENT_DASHBOARD_READ,
                            ASSESSMENT_DATA_SOURCE_MANAGE,
                            AI_ASSISTANT_USE,
                        ],
                    ),
                )
                for r_code, r_name, r_scope, r_perms in role_defs:
                    if r_code not in existing_roles:
                        created_role = await create_role(
                            ctx,
                            t_sess,
                            p_sess,
                            publisher=publisher,
                            payload=CreateRoleRequest(
                                code=r_code,
                                name=r_name,
                                permission_codes=r_perms,
                                data_scope=RoleDataScopeConfig(type=r_scope),
                                field_policies=[
                                    RoleFieldPolicyItem(
                                        field_key=FIELD_EMPLOYEE_PHONE,
                                        level=FieldPolicyLevel.MASK,
                                    )
                                ],
                            ),
                        )
                        await _reset_sessions(p_sess, t_sess)
                        existing_roles[r_code] = created_role.role_id
                        created_roles += 1

                # 2. 不同部门范围的考核经理账号与调岗示例员工（初始归属销售一部，2026-10 计算后调岗至销售二部）
                existing_emps = {
                    str(row.employee_no): (row.id, row.primary_department_id, int(row.version))
                    for row in (
                        await t_sess.execute(
                            select(
                                Employee.employee_no,
                                Employee.id,
                                Employee.primary_department_id,
                                Employee.version,
                            ).where(Employee.employee_type == EmployeeType.MEMBER.value)
                        )
                    ).all()
                    if row.employee_no
                }
                await _reset_sessions(p_sess, t_sess)

                emp_specs: tuple[tuple[str, str, str, str, UUID], ...] = (
                    (
                        V2_MGR_S1_EMPLOYEE_NO,
                        V2_MGR_S1_USERNAME,
                        V2_MGR_S1_DISPLAY_NAME,
                        V2_MGR_S1_EMAIL,
                        sales1_dept_id,
                    ),
                    (
                        V2_MGR_S2_EMPLOYEE_NO,
                        V2_MGR_S2_USERNAME,
                        V2_MGR_S2_DISPLAY_NAME,
                        V2_MGR_S2_EMAIL,
                        sales2_dept_id,
                    ),
                    (
                        V2_TRANSFER_EMPLOYEE_NO,
                        V2_TRANSFER_USERNAME,
                        V2_TRANSFER_DISPLAY_NAME,
                        V2_TRANSFER_EMAIL,
                        sales1_dept_id,
                    ),
                )
                for emp_no, username, display_name, email, dept_id in emp_specs:
                    if emp_no in existing_emps:
                        continue
                    acc_exists = (
                        await p_sess.execute(
                            select(PlatformAccount.id).where(func.lower(PlatformAccount.username) == username.lower())
                        )
                    ).scalar_one_or_none() is not None
                    await _reset_sessions(p_sess, t_sess)
                    account_payload = (
                        ExistingEmployeeAccountInput(mode="existing", login=username)
                        if acc_exists
                        else NewEmployeeAccountInput(
                            mode="new",
                            username=username,
                            display_name=display_name,
                            email=email,
                        )
                    )
                    created_emp = await create_employee(
                        ctx,
                        t_sess,
                        p_sess,
                        payload=CreateEmployeeRequest(
                            account=account_payload,
                            employee_no=emp_no,
                            display_name=display_name,
                            primary_department_id=dept_id,
                        ),
                    )
                    await _reset_sessions(p_sess, t_sess)
                    existing_emps[emp_no] = (created_emp.employee_id, dept_id, 1)
                    created_employees += 1
                    if created_emp.initial_password is not None:
                        created_credentials.append(
                            SeedCreatedAccountCredential(
                                username=username,
                                display_name=display_name,
                                email=email,
                                tenant_code=alpha_item.code,
                                employee_no=emp_no,
                                initial_credential=SecretStr(created_emp.initial_password),
                            )
                        )

                existing_assigns = {
                    (row.employee_id, row.role_id, row.department_id)
                    for row in (
                        await t_sess.execute(
                            select(
                                EmployeeRoleAssignment.employee_id,
                                EmployeeRoleAssignment.role_id,
                                EmployeeRoleAssignment.department_id,
                            )
                        )
                    ).all()
                }
                await _reset_sessions(p_sess, t_sess)

                mgr_role_id = existing_roles[V2_ASSESSMENT_MANAGER_ROLE_CODE]
                for emp_no, dept_id in (
                    (V2_MGR_S1_EMPLOYEE_NO, sales1_dept_id),
                    (V2_MGR_S2_EMPLOYEE_NO, sales2_dept_id),
                ):
                    emp_id = existing_emps[emp_no][0]
                    if (emp_id, mgr_role_id, dept_id) in existing_assigns:
                        continue
                    await create_role_assignment(
                        ctx,
                        t_sess,
                        p_sess,
                        publisher=publisher,
                        payload=CreateRoleAssignmentRequest(
                            employee_id=emp_id,
                            role_id=mgr_role_id,
                            department_id=dept_id,
                        ),
                    )
                    await _reset_sessions(p_sess, t_sess)
                    existing_assigns.add((emp_id, mgr_role_id, dept_id))
                    created_assignments += 1

                # 3. 准备独立只读业务库与租户业务数据源（仅在数据源尚不存在时轮换/创建凭据）
                ds_id = (
                    await t_sess.execute(
                        select(TenantDataSource.id).where(TenantDataSource.code == V2_ASSESSMENT_DATA_SOURCE_CODE)
                    )
                ).scalar_one_or_none()
                await _reset_sessions(p_sess, t_sess)

                biz_db, ro_user, ro_credential, created_biz_db = ensure_demo_biz_database(
                    admin_conn,
                    admin_url,
                    target_db=target_db,
                    marker=marker,
                    provision_credentials=(ds_id is None),
                )
                if ds_id is None:
                    if not ro_credential:
                        raise DevEnvError("示例业务库只读连接凭据生成失败，无法注册业务数据源")
                    created_ds = await create_data_source(
                        ctx,
                        t_sess,
                        p_sess,
                        secret_box=secret_box,
                        settings=seed_settings,
                        payload=CreateDataSourceRequest(
                            code=V2_ASSESSMENT_DATA_SOURCE_CODE,
                            name=V2_ASSESSMENT_DATA_SOURCE_NAME,
                            description="开发环境预置双月销售业绩只读示例业务库（开发种子）",
                            host=admin_url.host or "127.0.0.1",
                            port=int(admin_url.port or 5432),
                            database_name=biz_db,
                            schema_name="public",
                            username=ro_user,
                            password=ro_credential,
                            ssl_mode=DataSourceSslMode.PREFER,
                            allowed_tables=[V2_ASSESSMENT_BIZ_TABLE],
                        ),
                    )
                    await _reset_sessions(p_sess, t_sess)
                    ds_id = created_ds.id
                    created_data_sources += 1

                    probe_res = await run_data_source_connection_test(
                        ctx,
                        t_sess,
                        p_sess,
                        secret_box=secret_box,
                        settings=seed_settings,
                        data_source_id=ds_id,
                    )
                    await _reset_sessions(p_sess, t_sess)
                    if not probe_res.ok:
                        raise DevEnvError(f"示例业务数据源只读连接测试未通过：{probe_res.message}")

                # 4. 示例考核方案（服务层幂等创建）
                scheme_row = (
                    await t_sess.execute(
                        select(
                            AssessmentScheme.id,
                            AssessmentScheme.version,
                            AssessmentScheme.fetch_data_source_id,
                            AssessmentScheme.fetch_sql,
                        ).where(AssessmentScheme.code == V2_ASSESSMENT_SCHEME_CODE)
                    )
                ).one_or_none()
                await _reset_sessions(p_sess, t_sess)

                if scheme_row is None:
                    created_scheme = await create_scheme(
                        ctx,
                        t_sess,
                        p_sess,
                        payload=CreateAssessmentSchemeRequest(
                            code=V2_ASSESSMENT_SCHEME_CODE,
                            name=V2_ASSESSMENT_SCHEME_NAME,
                            description="开发种子预置双月考核示例方案（覆盖销售一部、销售二部、财务部及跨月调岗场景）",
                            department_id=root_dept_id,
                            default_data_source_id=ds_id,
                        ),
                    )
                    await _reset_sessions(p_sess, t_sess)
                    scheme_id = created_scheme.id
                    scheme_version = created_scheme.version
                    has_fetch_config = False
                    created_schemes += 1
                else:
                    scheme_id = scheme_row.id
                    scheme_version = int(scheme_row.version)
                    has_fetch_config = bool(scheme_row.fetch_data_source_id and scheme_row.fetch_sql)

                # 5. 示例公式版本：创建 -> 写公式 -> 确认 -> 试算 -> zhou_min 发起审批 -> admin 批准发布
                published_ver_id = (
                    await t_sess.execute(
                        select(AssessmentFormulaVersion.id).where(
                            AssessmentFormulaVersion.scheme_id == scheme_id,
                            AssessmentFormulaVersion.status == AssessmentFormulaVersionStatus.PUBLISHED.value,
                        )
                    )
                ).scalar_one_or_none()
                await _reset_sessions(p_sess, t_sess)

                if published_ver_id is None:
                    formula_def = _build_v2_demo_formula_definition()
                    created_ver = await create_formula_version(
                        ctx,
                        t_sess,
                        p_sess,
                        scheme_id=scheme_id,
                        payload=CreateFormulaVersionRequest(
                            effective_month=V2_ASSESSMENT_MONTH_1,
                            data_source_id=ds_id,
                        ),
                        storage_root=storage_root,
                    )
                    await _reset_sessions(p_sess, t_sess)

                    updated_ver = await update_formula_draft(
                        ctx,
                        t_sess,
                        p_sess,
                        scheme_id=scheme_id,
                        version_id=created_ver.id,
                        payload=UpdateFormulaDraftRequest(
                            expected_row_version=created_ver.row_version,
                            formula_definition=formula_def,
                            data_source_id=ds_id,
                        ),
                    )
                    await _reset_sessions(p_sess, t_sess)

                    confirmed_ver = await confirm_formula_metrics(
                        ctx,
                        t_sess,
                        p_sess,
                        scheme_id=scheme_id,
                        version_id=updated_ver.id,
                        payload=ConfirmFormulaMetricsRequest(
                            expected_row_version=updated_ver.row_version,
                            metric_codes=[m.code for m in formula_def.metrics],
                        ),
                    )
                    await _reset_sessions(p_sess, t_sess)

                    trial_res = await trial_run_formula(
                        ctx,
                        t_sess,
                        p_sess,
                        scheme_id=scheme_id,
                        version_id=confirmed_ver.id,
                        payload=TrialRunFormulaRequest(
                            expected_row_version=confirmed_ver.row_version,
                            sample_rows=[
                                {
                                    "employee_no": "R1",
                                    "department_code": "sales_1",
                                    "sales_actual": 100.0,
                                    "sales_target": 100.0,
                                    "collection_amount": 96.0,
                                    "invoice_amount": 100.0,
                                },
                                {
                                    "employee_no": "SUBJ_ZM",
                                    "department_code": "sales_1",
                                    "sales_actual": 80.0,
                                    "sales_target": 100.0,
                                    "collection_amount": 80.0,
                                    "invoice_amount": 100.0,
                                },
                            ],
                            expectations=[
                                TrialRunExpectation(employee_no="R1", expected_total_score=100.0),
                                TrialRunExpectation(employee_no="SUBJ_ZM", expected_total_score=64.0),
                            ],
                        ),
                    )
                    await _reset_sessions(p_sess, t_sess)
                    if not trial_res.trial_passed:
                        raise DevEnvError("示例考核公式标准答案试算未通过，无法继续发布")

                    # 由第二名租户管理员周敏发起发布审批，由初始租户管理员 admin 复核批准（满足 24 小时独立性校验）
                    approval_detail = await request_formula_publish(
                        second_ctx,
                        t_sess,
                        p_sess,
                        scheme_id=scheme_id,
                        version_id=confirmed_ver.id,
                        payload=RequestFormulaPublishRequest(
                            expected_row_version=trial_res.row_version,
                            reason="开发种子初始化示例月度考核公式发布申请",
                        ),
                    )
                    await _reset_sessions(p_sess, t_sess)

                    await approve_tenant_approval(
                        ctx,
                        t_sess,
                        p_sess,
                        approval_id=approval_detail.approval_id,
                        payload=DecideApprovalRequest(
                            version=approval_detail.version,
                            comment="开发种子双人复核通过并正式发布示例公式",
                        ),
                        publisher=publisher,
                        storage_root=storage_root,
                    )
                    await _reset_sessions(p_sess, t_sess)
                    published_formulas += 1

                # 6. 保存方案只读取数 SQL 配置（服务层幂等保存）
                if not has_fetch_config:
                    await update_scheme_fetch_config(
                        ctx,
                        t_sess,
                        p_sess,
                        scheme_id=scheme_id,
                        payload=UpdateAssessmentSchemeFetchConfigRequest(
                            expected_version=scheme_version,
                            data_source_id=ds_id,
                            fetch_sql=V2_ASSESSMENT_FETCH_SQL,
                        ),
                    )
                    await _reset_sessions(p_sess, t_sess)
                    configured_fetch = True

                # 7. 双月正式计算（2026-10 -> 调岗 V2_TRANSFER 至销售二部 -> 2026-11），全程走发件箱与队列流水线
                succeeded_months = set(
                    (
                        await t_sess.execute(
                            select(AssessmentRunBatch.assessment_month).where(
                                AssessmentRunBatch.scheme_id == scheme_id,
                                AssessmentRunBatch.status == AssessmentRunBatchStatus.SUCCEEDED.value,
                                AssessmentRunBatch.is_current.is_(True),
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                await _reset_sessions(p_sess, t_sess)

                async def _launch_and_drain_month(month_str: str) -> None:
                    launched = await launch_assessment_run(
                        ctx,
                        t_sess,
                        p_sess,
                        payload=LaunchAssessmentRunRequest(
                            scheme_id=scheme_id,
                            assessment_month=month_str,
                        ),
                    )
                    await _reset_sessions(p_sess, t_sess)

                    relay_result = await relay_tenant_outbox(
                        alpha_item.tenant_id,
                        session_factory,
                        engine_pool=local_pool,
                    )
                    if relay_result.rejected_count:
                        relay_errors = (
                            (
                                await t_sess.execute(
                                    select(TenantOutbox.last_error)
                                    .where(
                                        TenantOutbox.task_name == ASSESSMENT_RUN_EXECUTE_TASK_NAME,
                                        TenantOutbox.relayed_at.is_(None),
                                        TenantOutbox.last_error.is_not(None),
                                    )
                                    .order_by(TenantOutbox.id.desc())
                                )
                            )
                            .scalars()
                            .all()
                        )
                        await _reset_sessions(p_sess, t_sess)
                        reason = "；".join(e for e in relay_errors if e) or (
                            f"发件箱拒投 {relay_result.rejected_count} 条任务且未记录原因"
                        )
                        raise DevEnvError(f"开发种子执行 {month_str} 月度考核计算失败：{reason}")
                    await drain_queued_tasks_once(
                        platform_db_url,
                        file_storage_root=storage_root,
                        migration_database_url=platform_db_url,
                        secret_box=secret_box,
                        app_env=AppEnv.DEVELOPMENT,
                    )

                    batch_row = (
                        await t_sess.execute(
                            select(
                                AssessmentRunBatch.status,
                                AssessmentRunBatch.is_current,
                                AssessmentRunBatch.error_message,
                            ).where(AssessmentRunBatch.id == launched.id)
                        )
                    ).one_or_none()
                    await _reset_sessions(p_sess, t_sess)
                    if (
                        batch_row is None
                        or batch_row.status != AssessmentRunBatchStatus.SUCCEEDED.value
                        or not batch_row.is_current
                    ):
                        if batch_row is None:
                            reason = "批次记录丢失"
                        elif batch_row.error_message:
                            reason = batch_row.error_message
                        else:
                            reason = (
                                f"批次状态为 {batch_row.status}（is_current={batch_row.is_current}），未记录失败原因"
                            )
                        raise DevEnvError(f"开发种子执行 {month_str} 月度考核计算失败：{reason}")
                    executed_months.append(month_str)

                if V2_ASSESSMENT_MONTH_1 not in succeeded_months:
                    await _launch_and_drain_month(V2_ASSESSMENT_MONTH_1)

                if V2_ASSESSMENT_MONTH_2 not in succeeded_months:
                    transfer_row = (
                        await t_sess.execute(
                            select(
                                Employee.id,
                                Employee.primary_department_id,
                                Employee.version,
                            ).where(
                                Employee.employee_no == V2_TRANSFER_EMPLOYEE_NO,
                                Employee.employee_type == EmployeeType.MEMBER.value,
                            )
                        )
                    ).one_or_none()
                    await _reset_sessions(p_sess, t_sess)
                    if transfer_row is not None and transfer_row.primary_department_id == sales1_dept_id:
                        await transfer_employee(
                            ctx,
                            t_sess,
                            p_sess,
                            publisher=publisher,
                            employee_id=transfer_row.id,
                            payload=TransferEmployeeRequest(
                                to_department_id=sales2_dept_id,
                                revoke_old_roles=False,
                                version=int(transfer_row.version),
                            ),
                        )
                        await _reset_sessions(p_sess, t_sess)
                        transferred_employee = True

                    await _launch_and_drain_month(V2_ASSESSMENT_MONTH_2)
    finally:
        await local_pool.dispose_all()
        await dispose_all_tenant_engines()
        await engine.dispose()

    return SeedV2AssessmentSampleResult(
        demo_biz_database=biz_db,
        created_biz_db=created_biz_db,
        created_roles=created_roles,
        created_employees=created_employees,
        created_assignments=created_assignments,
        created_data_sources=created_data_sources,
        created_schemes=created_schemes,
        published_formulas=published_formulas,
        configured_fetch=configured_fetch,
        executed_months=tuple(executed_months),
        transferred_employee=transferred_employee,
        created_credentials=tuple(created_credentials),
    )


def ensure_worktree_storage_dir(
    worktree_root: Path,
    *,
    app_env_files: Sequence[Path] | object | None = None,
) -> Path:
    """创建 `.dev-data/storage` 目录，并在本地 .env 缺项时补齐 FILE_STORAGE_ROOT 与 CONFIG_ENCRYPTION_KEY。"""
    storage_dir = (worktree_root / ".dev-data" / "storage").resolve()
    storage_dir.mkdir(parents=True, exist_ok=True)
    for candidate in _resolve_file_sequence(
        app_env_files,
        default_files=_DEFAULT_APP_ENV_FILES,
        param_name="app_env_files",
    ):
        if not candidate.is_file():
            continue
        try:
            resolved_env = candidate.resolve()
            resolved_env.relative_to(worktree_root.resolve())
        except OSError, ValueError:
            continue
        parsed = _parse_env_file(resolved_env)
        missing_storage = not parsed.get("FILE_STORAGE_ROOT", "").strip()
        missing_delivery_mode = not parsed.get("FILE_DELIVERY_MODE", "").strip()
        missing_enc_key = not parsed.get("CONFIG_ENCRYPTION_KEY", "").strip()
        if not missing_storage and not missing_delivery_mode and not missing_enc_key:
            continue
        raw = resolved_env.read_text(encoding="utf-8")
        lines = raw.splitlines()
        if missing_storage:
            updated = False
            for idx, line in enumerate(lines):
                stripped = line.strip()
                if stripped.startswith("FILE_STORAGE_ROOT=") or stripped.startswith("export FILE_STORAGE_ROOT="):
                    lines[idx] = f"FILE_STORAGE_ROOT={storage_dir}"
                    updated = True
                    break
            if not updated:
                lines.append(f"FILE_STORAGE_ROOT={storage_dir}")
        if missing_delivery_mode:
            updated_mode = False
            for idx, line in enumerate(lines):
                stripped = line.strip()
                if stripped.startswith(("FILE_DELIVERY_MODE=", "export FILE_DELIVERY_MODE=")):
                    lines[idx] = "FILE_DELIVERY_MODE=direct"
                    updated_mode = True
                    break
            if not updated_mode:
                lines.append("FILE_DELIVERY_MODE=direct")
        if missing_enc_key:
            generated_key = generate_encryption_key()
            updated_key = False
            for idx, line in enumerate(lines):
                stripped = line.strip()
                if stripped.startswith(("CONFIG_ENCRYPTION_KEY=", "export CONFIG_ENCRYPTION_KEY=")):
                    lines[idx] = f"CONFIG_ENCRYPTION_KEY={generated_key}"
                    updated_key = True
                    break
            if not updated_key:
                lines.append(f"CONFIG_ENCRYPTION_KEY={generated_key}")
        resolved_env.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return storage_dir


def _run_setup_pipeline(
    admin_conn: psycopg.Connection[tuple[object, ...]],
    config: DevEnvConfig,
    admin_url: URL,
    platform_url: URL,
    *,
    marker: WorktreeOwnerMarker,
    admin_role: str,
    platform_role: str,
    os_user: str,
    hostname: str,
    stdout: TextIO,
    env: Mapping[str, str] | None = None,
    app_env_files: Sequence[Path] | object | None = None,
) -> None:
    created_db = ensure_platform_database(
        admin_conn,
        admin_url,
        target_db=config.target_database,
        marker=marker,
        admin_role=admin_role,
        platform_role=platform_role,
    )
    if created_db:
        stdout.write(f"已创建开发平台库「{config.target_database}」并写入当前 worktree 归属标记。\n")
    else:
        stdout.write(f"开发平台库「{config.target_database}」已存在且归属当前 worktree，继续执行迁移与种子。\n")

    storage_dir = ensure_worktree_storage_dir(Path(marker.worktree_path), app_env_files=app_env_files)
    stdout.write(f"已就绪本地文件存储目录：{storage_dir}\n")

    migrate_platform_database(platform_url, target_db=config.target_database, marker=marker)
    stdout.write("已完成平台库迁移至 head。\n")

    resolved_app_files = _resolve_file_sequence(
        app_env_files,
        default_files=_DEFAULT_APP_ENV_FILES,
        param_name="app_env_files",
    )
    enc_map = _read_in_process_env_keys(frozenset({"CONFIG_ENCRYPTION_KEY"}), env=env, files=resolved_app_files)
    raw_enc_key = enc_map.get("CONFIG_ENCRYPTION_KEY", "").strip() or generate_encryption_key()
    set_default_config_store(ConfigStore.create_defaults_store(secret_box=SecretBox(raw_enc_key)))

    seed_result = asyncio.run(
        seed_first_platform_admin(
            config.platform_database_url.get_secret_value(),
            target_db=config.target_database,
            marker=marker,
            username=DEFAULT_SEED_ADMIN_USERNAME,
            display_name=DEFAULT_SEED_ADMIN_DISPLAY_NAME,
            email=DEFAULT_SEED_ADMIN_EMAIL,
            os_user=os_user,
            hostname=hostname,
        )
    )
    if seed_result.created and seed_result.initial_password is not None:
        logger.info(
            "开发环境种子已创建首个平台管理员：database=%s username=%s os_user=%s",
            config.target_database,
            seed_result.username,
            os_user,
        )
        stdout.write(
            "已创建开发默认平台管理员：\n"
            f"  用户名：{seed_result.username}\n"
            f"  姓名：{seed_result.display_name}\n"
            f"  邮箱：{seed_result.email}\n"
            f"  初始密码（仅显示一次，首次登录必须修改）：{seed_result.initial_password.get_secret_value()}\n"
        )
    else:
        logger.info(
            "开发环境种子检测到默认平台管理员已存在，已保留原密码：database=%s username=%s",
            config.target_database,
            seed_result.username,
        )
        stdout.write(
            "默认平台管理员账号已存在，已保留原账号与当前密码：\n"
            f"  用户名：{seed_result.username}\n"
            f"  邮箱：{seed_result.email}\n"
        )

    plan_result = asyncio.run(
        seed_default_plan(
            config.platform_database_url.get_secret_value(),
            target_db=config.target_database,
            marker=marker,
            actor_account_id=seed_result.account_id,
        )
    )
    if plan_result.created:
        stdout.write(
            f"已创建默认基础套餐：{plan_result.name}（编码：{plan_result.code}，"
            f"租户权限数：{plan_result.permission_count}）。\n"
        )
    elif plan_result.added_permission_codes:
        stdout.write(
            f"默认基础套餐已存在，已补齐 {len(plan_result.added_permission_codes)} 个租户权限码："
            f"{plan_result.name}（编码：{plan_result.code}，新增：{'、'.join(plan_result.added_permission_codes)}）。\n"
        )
    else:
        stdout.write(f"默认基础套餐已存在，已跳过：{plan_result.name}（编码：{plan_result.code}）。\n")

    tenant_results = asyncio.run(
        seed_default_tenants(
            config.platform_database_url.get_secret_value(),
            target_db=config.target_database,
            marker=marker,
            actor_account_id=seed_result.account_id,
            plan_id=plan_result.plan_id,
        )
    )
    for tenant_item in tenant_results:
        if tenant_item.created:
            stdout.write(
                f"已开通开发租户并就绪：{tenant_item.name}（编码：{tenant_item.code}，"
                f"数据库：{tenant_item.database_name}，状态：{tenant_item.status}）。\n"
            )
        elif tenant_item.converged:
            stdout.write(
                f"已收敛待完成开发租户并就绪：{tenant_item.name}（编码：{tenant_item.code}，"
                f"数据库：{tenant_item.database_name}，状态：{tenant_item.status}）。\n"
            )
        else:
            stdout.write(
                f"开发租户已存在，已跳过：{tenant_item.name}（编码：{tenant_item.code}，"
                f"数据库：{tenant_item.database_name}，状态：{tenant_item.status}）。\n"
            )

    golden_result = asyncio.run(
        seed_golden_sample_data(
            config.platform_database_url.get_secret_value(),
            target_db=config.target_database,
            marker=marker,
            actor_account_id=seed_result.account_id,
            tenant_results=tenant_results,
        )
    )
    if golden_result.any_created:
        stdout.write(
            "已初始化跨部门权限黄金样表开发数据："
            f"新增部门 {golden_result.created_departments} 个、"
            f"角色 {golden_result.created_roles} 个、"
            f"员工 {golden_result.created_employees} 名、"
            f"角色分配 {golden_result.created_assignments} 条、"
            f"同域拒绝规则 {golden_result.created_deny_rules} 条。\n"
        )
        for cred in golden_result.created_credentials:
            stdout.write(
                f"  黄金样表账号 {cred.username}（{cred.display_name}，租户：{cred.tenant_code}，"
                f"工号：{cred.employee_no}）初始密码（仅显示一次，首次登录必须修改）："
                f"{cred.initial_credential.get_secret_value()}\n"
            )
    else:
        stdout.write("跨部门权限黄金样表开发数据已存在，已跳过（保留现有账号与已改密码）。\n")

    s4_result = asyncio.run(
        seed_s4_sample_data(
            config.platform_database_url.get_secret_value(),
            target_db=config.target_database,
            marker=marker,
            actor_account_id=seed_result.account_id,
            tenant_results=tenant_results,
        )
    )
    if s4_result.any_created:
        stdout.write(
            "已初始化 S4 数据字典与租户系统参数覆盖开发数据："
            f"新增字典类型 {s4_result.created_dict_types} 个、"
            f"字典项 {s4_result.created_dict_items} 个、"
            f"租户参数覆盖 {s4_result.created_setting_overrides} 项（未写入任何敏感配置）。\n"
        )
    else:
        stdout.write("S4 数据字典与租户系统参数覆盖开发数据已存在，已跳过。\n")

    s5a_result = asyncio.run(
        seed_s5a_auditor_sample_data(
            config.platform_database_url.get_secret_value(),
            target_db=config.target_database,
            marker=marker,
            actor_account_id=seed_result.account_id,
            tenant_results=tenant_results,
        )
    )
    if s5a_result.any_created:
        stdout.write(
            "已初始化 S5A 租户审计员开发数据："
            f"新增角色 {s5a_result.created_roles} 个、"
            f"员工 {s5a_result.created_employees} 名、"
            f"角色分配 {s5a_result.created_assignments} 条。\n"
        )
        for cred in s5a_result.created_credentials:
            stdout.write(
                f"  审计员示例账号 {cred.username}（{cred.display_name}，租户：{cred.tenant_code}，"
                f"工号：{cred.employee_no}）初始密码（仅显示一次，首次登录必须修改）："
                f"{cred.initial_credential.get_secret_value()}\n"
            )
    else:
        stdout.write("S5A 租户审计员开发数据已存在，已跳过（保留现有账号与已改密码）。\n")

    s3b_result = asyncio.run(
        seed_s3b_sample_data(
            config.platform_database_url.get_secret_value(),
            target_db=config.target_database,
            marker=marker,
            actor_account_id=seed_result.account_id,
            tenant_results=tenant_results,
        )
    )
    if s3b_result.any_created:
        stdout.write(
            "已初始化 S3B 权限治理开发数据："
            f"新增租户管理员 {s3b_result.created_employees} 名（授权 {s3b_result.created_admin_assignments} 条）、"
            f"职责分离规则 {s3b_result.created_sod_rules} 条、"
            f"示例用户组 {s3b_result.created_groups} 个（成员 {s3b_result.created_group_members} 人、"
            f"组角色 {s3b_result.created_group_assignments} 条）、"
            f"权限模板 {s3b_result.created_templates} 套（alpha 双租户管理员，beta 单租户管理员）。\n"
        )
        for cred in s3b_result.created_credentials:
            stdout.write(
                f"  S3B 租户管理员账号 {cred.username}（{cred.display_name}，租户：{cred.tenant_code}，"
                f"工号：{cred.employee_no}）初始密码（仅显示一次，首次登录必须修改）："
                f"{cred.initial_credential.get_secret_value()}\n"
            )
    else:
        stdout.write("S3B 权限治理开发数据已存在，已跳过（保留现有账号与已改密码）。\n")

    s5b_result = asyncio.run(
        seed_s5b_sample_data(
            config.platform_database_url.get_secret_value(),
            target_db=config.target_database,
            marker=marker,
            actor_account_id=seed_result.account_id,
            tenant_results=tenant_results,
            storage_root=storage_dir,
        )
    )
    if s5b_result.any_created:
        stdout.write(
            "已初始化 S5B 通知与公告开发数据："
            f"新增角色 {s5b_result.created_roles} 个（公告发布员）、"
            f"示例草稿公告 {s5b_result.created_drafts} 条（未发布）。\n"
        )
    else:
        stdout.write("S5B 通知与公告开发数据已存在，已跳过。\n")

    v2_result = asyncio.run(
        seed_v2_assessment_sample_data(
            config.platform_database_url.get_secret_value(),
            admin_conn=admin_conn,
            admin_url=admin_url,
            target_db=config.target_database,
            marker=marker,
            actor_account_id=seed_result.account_id,
            tenant_results=tenant_results,
            storage_root=storage_dir,
            encryption_key=raw_enc_key,
        )
    )
    if v2_result.any_created:
        months_text = "、".join(v2_result.executed_months) if v2_result.executed_months else "无新增"
        stdout.write(
            "已初始化 v2 双月考核示例开发数据："
            f"示例业务库「{v2_result.demo_biz_database}」、"
            f"新增角色 {v2_result.created_roles} 个、"
            f"员工 {v2_result.created_employees} 名、"
            f"授权 {v2_result.created_assignments} 条、"
            f"业务数据源 {v2_result.created_data_sources} 个、"
            f"考核方案 {v2_result.created_schemes} 个、"
            f"已发布公式 {v2_result.published_formulas} 版、"
            f"完成计算月份（{months_text}）。\n"
        )
        for cred in v2_result.created_credentials:
            stdout.write(
                f"  v2 考核示例账号 {cred.username}（{cred.display_name}，租户：{cred.tenant_code}，"
                f"工号：{cred.employee_no}）初始密码（仅显示一次，首次登录必须修改）："
                f"{cred.initial_credential.get_secret_value()}\n"
            )
    else:
        stdout.write("v2 双月考核示例开发数据已存在，已跳过（保留现有账号与已改密码）。\n")


_DEV_AI_ENV_KEYS: Final[frozenset[str]] = frozenset({"DEV_AI_BASE_URL", "DEV_AI_API_KEY", "DEV_AI_MODEL"})


def _read_in_process_env_keys(
    keys: frozenset[str],
    *,
    env: Mapping[str, str] | None,
    files: Sequence[Path],
) -> dict[str, str]:
    """仅在进程内按既有优先级读取指定白名单键（os.environ > 靠后文件 > 靠前文件），严禁写日志或回显。"""
    merged: dict[str, str] = {}
    for file_path in files:
        if not file_path.is_file():
            continue
        for lineno, raw_line in enumerate(file_path.read_text(encoding="utf-8").splitlines(), start=1):
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line.removeprefix("export ").strip()
            if "=" not in line:
                continue
            k, v = line.split("=", 1)
            clean_k = k.strip()
            if clean_k in keys:
                parsed_v = _parse_env_value(v, file_path, lineno)
                if parsed_v:
                    merged[clean_k] = parsed_v
    source_env = os.environ if env is None else env
    for key in keys:
        val = source_env.get(key)
        if val is not None and val.strip():
            merged[key] = val.strip()
    return merged


async def _seed_dev_ai_async(
    platform_database_url: str,
    *,
    base_url: str,
    api_key: str,
    model_name: str,
    config_encryption_key: str,
) -> ai_service.SeedDevAiResult:
    engine = create_platform_engine(platform_database_url)
    session_factory = create_platform_session_factory(engine)
    try:
        async with session_factory() as p_sess, p_sess.begin():
            actor_id = (
                await p_sess.execute(select(PlatformAdmin.account_id).order_by(PlatformAdmin.created_at.asc()).limit(1))
            ).scalar_one_or_none()
            if actor_id is None:
                raise DevEnvError("请先执行 setup 初始化开发平台管理员后再录入开发测试用模型")
            return await ai_service.seed_dev_local_ai(
                p_sess,
                base_url=base_url,
                api_key=api_key,
                model_name=model_name,
                actor_account_id=actor_id,
                app_env=AppEnv.DEVELOPMENT,
                secret_box=SecretBox(config_encryption_key),
            )
    finally:
        await engine.dispose()


def _run_seed_ai(
    config: DevEnvConfig,
    *,
    env: Mapping[str, str] | None,
    app_env_files: Sequence[Path] | object | None,
    local_env_files: Sequence[Path] | object | None,
    stdout: TextIO,
) -> tuple[str, ...]:
    """执行 seed-ai：仅在 APP_ENV=development 进程内读取 DEV_AI_*，返回需脱敏的敏感片段元组。"""
    resolved_local_files: Sequence[Path] = (
        _DEFAULT_LOCAL_ENV_FILES
        if local_env_files is AUTO_ENV_FILES
        else (tuple(local_env_files) if isinstance(local_env_files, Sequence) else ())
    )
    resolved_app_files: Sequence[Path] = (
        _DEFAULT_APP_ENV_FILES
        if app_env_files is AUTO_ENV_FILES
        else (tuple(app_env_files) if isinstance(app_env_files, Sequence) else ())
    )
    dev_ai = _read_in_process_env_keys(_DEV_AI_ENV_KEYS, env=env, files=resolved_local_files)
    base_url = dev_ai.get("DEV_AI_BASE_URL", "").strip()
    api_key = dev_ai.get("DEV_AI_API_KEY", "").strip()
    model_name = dev_ai.get("DEV_AI_MODEL", "").strip()
    redaction_tokens = tuple(t for t in (base_url, api_key, model_name, api_key[-4:] if len(api_key) >= 4 else "") if t)

    if not base_url or not api_key or not model_name:
        stdout.write("未配置开发测试用模型，已跳过。\n")
        return redaction_tokens

    enc_map = _read_in_process_env_keys(frozenset({"CONFIG_ENCRYPTION_KEY"}), env=env, files=resolved_app_files)
    enc_key = enc_map.get("CONFIG_ENCRYPTION_KEY", "").strip()
    if not enc_key:
        raise DevEnvError("缺少 CONFIG_ENCRYPTION_KEY，请先执行 setup 或在 .env 中配置")

    try:
        asyncio.run(
            _seed_dev_ai_async(
                config.platform_database_url.get_secret_value(),
                base_url=base_url,
                api_key=api_key,
                model_name=model_name,
                config_encryption_key=enc_key,
            )
        )
    except DevEnvError as exc:
        raise DevEnvError(_redact_secrets(str(exc), redaction_tokens)) from None
    except AppError as exc:
        raise DevEnvError(_redact_secrets(exc.message, redaction_tokens)) from None
    stdout.write("已录入开发测试用模型与默认路由。\n")
    return redaction_tokens


def main(
    argv: Sequence[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    app_env_files: Sequence[Path] | object | None = AUTO_ENV_FILES,
    local_env_files: Sequence[Path] | object | None = AUTO_ENV_FILES,
    worktree_path: Path | None = None,
    worktree_git_dir: Path | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """开发环境建库与重置命令入口，返回标准退出码（0 成功，非 0 失败）。"""
    out = sys.stdout if stdout is None else stdout
    err = sys.stderr if stderr is None else stderr
    configure_logging()

    parser = build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except _CliArgumentError as exc:
        err.write(f"参数错误：{exc}\n")
        return 2
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 1

    secret_tokens: tuple[str, ...] = ()
    try:
        config, admin_url, platform_url = load_dev_env_config(
            env=env,
            app_env_files=app_env_files,
            local_env_files=local_env_files,
        )
        secret_tokens = _extract_secret_tokens(admin_url, platform_url)
        identity = resolve_worktree_identity(worktree_path, worktree_git_dir=worktree_git_dir)
        marker = build_worktree_marker(identity, database=config.target_database)
        os_user = _resolve_os_user()
        if not platform_url.username:
            raise DevEnvError("配置 PLATFORM_DATABASE_URL 必须显式指定用户名")
        platform_role = platform_url.username
        hostname = socket.gethostname()

        with _locked_admin_connection(admin_url, target_db=config.target_database) as (admin_conn, admin_role):
            if args.command == "reset":
                reset_result = reset_owned_databases_two_phase(
                    admin_conn,
                    admin_url,
                    platform_url,
                    target_db=config.target_database,
                    marker=marker,
                    admin_role=admin_role,
                    platform_role=platform_role,
                )
                if reset_result.dropped_tenant_databases:
                    out.write(
                        f"已核对租户库身份标记并删除 {len(reset_result.dropped_tenant_databases)} 个已登记租户库："
                        f"{', '.join(reset_result.dropped_tenant_databases)}。\n"
                    )
                if reset_result.platform_dropped:
                    out.write(f"已核对归属标记并删除旧开发平台库「{config.target_database}」。\n")
                else:
                    out.write(f"目标开发平台库「{config.target_database}」尚不存在，将直接新建并初始化。\n")
                _run_setup_pipeline(
                    admin_conn,
                    config,
                    admin_url,
                    platform_url,
                    marker=marker,
                    admin_role=admin_role,
                    platform_role=platform_role,
                    os_user=os_user,
                    hostname=hostname,
                    stdout=out,
                    env=env,
                    app_env_files=app_env_files,
                )
                ai_secret_tokens = _run_seed_ai(
                    config,
                    env=env,
                    app_env_files=app_env_files,
                    local_env_files=local_env_files,
                    stdout=out,
                )
                secret_tokens = (*secret_tokens, *ai_secret_tokens)
                return 0

            if args.command == "setup":
                _run_setup_pipeline(
                    admin_conn,
                    config,
                    admin_url,
                    platform_url,
                    marker=marker,
                    admin_role=admin_role,
                    platform_role=platform_role,
                    os_user=os_user,
                    hostname=hostname,
                    stdout=out,
                    env=env,
                    app_env_files=app_env_files,
                )
                return 0

            if args.command == "seed-ai":
                ai_secret_tokens = _run_seed_ai(
                    config,
                    env=env,
                    app_env_files=app_env_files,
                    local_env_files=local_env_files,
                    stdout=out,
                )
                secret_tokens = (*secret_tokens, *ai_secret_tokens)
                return 0

            raise _CliArgumentError("无效的子命令，可用子命令：setup、reset、seed-ai")
    except DevEnvError as exc:
        err.write(f"错误：{_redact_secrets(str(exc), secret_tokens)}\n")
        return 1
    except AppError as exc:
        err.write(f"错误：{_redact_secrets(exc.message, secret_tokens)}\n")
        return 1
    except (psycopg.Error, SQLAlchemyError) as exc:
        logger.error(
            "开发环境数据库命令执行失败",
            extra={"exception_type": type(exc).__qualname__},
        )
        err.write(
            "数据库操作失败：请检查 PostgreSQL 实例状态、管理连接 DEV_POSTGRES_ADMIN_URL "
            f"与平台库连接 PLATFORM_DATABASE_URL 配置（错误类型：{type(exc).__name__}）\n"
        )
        return 1
    except Exception as exc:
        logger.error(
            "开发环境命令执行发生未预期异常",
            extra={"exception_type": type(exc).__qualname__},
        )
        err.write("执行失败：发生未预期的内部错误\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
