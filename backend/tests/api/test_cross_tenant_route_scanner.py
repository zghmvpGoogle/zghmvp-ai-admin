"""全路由跨租户隔离自动扫描器与公开路由白名单安全网（#129 / #132）。

安全红线（ADR 0001 / ADR 0012）：
1. 公开路由白名单严格等于签定集合 {login, refreshSession, getHealth, getHealthReady}，不得放宽；
2. 从 openapi.json 自动枚举全部 RouteCategory.TENANT 路由；任何新增租户路由若未纳入扫描器参数映射即直接失败；
3. 用租户 A 全权管理员会话访问租户 B 全部真实对象编号与集合接口：
   - 所有指向租户 B 对象的路径路由只得 NOT_FOUND / PERMISSION_DENIED（绝不可返回 2xx）；
   - 所有响应体与后端结构化日志中绝不得出现租户 B 的任何哨兵标识或对象编号；
   - 扫描结束后租户 B 全部数据零篡改。
"""

import asyncio
import base64
import json
import logging
import re
import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

from fastapi import FastAPI
from fastapi.routing import APIRoute, iter_route_contexts
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

from app.auth.routes import RouteCategory, parse_route_policy
from app.core.errors import ErrorCode
from app.core.secret_box import generate_encryption_key
from app.core.settings import AppEnv, FileDeliveryMode, Settings
from app.main import create_app
from app.tenancy import dispose_all_tenant_engines
from tests.api.test_ai_chat_confirmations_and_retention_api import _seed_ai_chat_route
from tests.api.test_analysis_chat import set_tenant_model_tier_grants
from tests.conftest import BACKEND_DIR, temporary_platform_database
from tests.fixtures.permission_matrix_sample import (
    GOLDEN_ACCOUNT_PASSWORD,
    build_golden_sample,
    cleanup_golden_sample,
)

OPENAPI_PATH = BACKEND_DIR / "openapi.json"
_PATH_PARAM_RE = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")

# v1/v3 签定公开路由精确白名单（#132 + Q47 签定公开外链与受控嵌入策略路由锁定，不得放宽）
SIGNED_PUBLIC_OPERATIONS = frozenset(
    {
        "login",
        "refreshSession",
        "getHealth",
        "getHealthReady",
        "getPublicAnalysisShare",
        "getPublicAnalysisShareEmbedPolicy",
    }
)

# 租户配置类固定键参数（按租户会话隔离而非对象 UUID）
_TENANT_SCOPED_KEY_PARAMS = frozenset({"provider_code", "scene"})

# 所有已知租户路由路径参数（新增未知参数会触发 Fail-Fast 报错，提醒纳入跨租户对象种子）
KNOWN_TENANT_PATH_PARAMS = frozenset(
    {
        "announcement_id",
        "approval_id",
        "asset_id",
        "asset_type",
        "assignment_id",
        "batch_id",
        "campaign_id",
        "comment_id",
        "confirmation_id",
        "conversation_id",
        "data_source_id",
        "dashboard_id",
        "dataset_id",
        "canvas_id",
        "run_id",
        "node_id",
        "delegation_id",
        "department_id",
        "employee_id",
        "export_id",
        "file_id",
        "grant_id",
        "group_id",
        "item_id",
        "key_id",
        "part_number",
        "plan_id",
        "project_id",
        "provider_code",
        "publish_version",
        "report_id",
        "result_id",
        "review_id",
        "role_id",
        "rule_id",
        "rule_set_id",
        "scene",
        "schedule_id",
        "service_account_id",
        "session_id",
        "share_link_id",
        "source_id",
        "source_type",
        "subflow_id",
        "task_id",
        "template_id",
        "type_id",
        "version_id",
    }
)


def _auth_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "X-Requested-With": "XMLHttpRequest"}


def _login_into_tenant(client: TestClient, *, username: str, password: str, tenant_id: str) -> str:
    client.cookies.clear()
    login_r = client.post("/api/v1/session/login", json={"login": username, "password": password})
    assert login_r.status_code == 200, login_r.text
    token = login_r.json()["access_token"]
    enter_r = client.post(
        "/api/v1/session/tenant",
        headers=_auth_headers(token),
        json={"tenant_id": tenant_id},
    )
    assert enter_r.status_code == 200, enter_r.text
    return str(enter_r.json()["access_token"])


def _collect_openapi_tenant_routes(app_instance: FastAPI) -> list[tuple[str, str, str]]:
    """以 openapi.json 为权威来源并与运行期路由策略交叉核对，返回全部租户类 (method, path, operation_id)。"""
    openapi_doc = json.loads(OPENAPI_PATH.read_text(encoding="utf-8"))
    openapi_ops: dict[tuple[str, str], str] = {}
    for path, path_item in openapi_doc.get("paths", {}).items():
        if not isinstance(path_item, dict):
            continue
        for method, op_spec in path_item.items():
            if method.lower() in {"get", "post", "put", "patch", "delete"} and isinstance(op_spec, dict):
                op_id = op_spec.get("operationId")
                if isinstance(op_id, str):
                    openapi_ops[(method.upper(), path)] = op_id

    tenant_routes: list[tuple[str, str, str]] = []
    for ctx in iter_route_contexts(app_instance.routes):
        if not isinstance(ctx.route, APIRoute) or ctx.path is None:
            continue
        policy = parse_route_policy(ctx.route.openapi_extra)
        if policy is None:
            continue
        for method in sorted(ctx.route.methods or ()):
            if method in {"HEAD", "OPTIONS"}:
                continue
            key = (method, ctx.path)
            assert key in openapi_ops, (
                f"运行期路由 {method} {ctx.path} 缺失于 backend/openapi.json（请运行 pnpm api:generate）"
            )
            op_id = openapi_ops[key]
            assert op_id == ctx.route.operation_id
            if policy.category is RouteCategory.TENANT:
                tenant_routes.append((method, ctx.path, op_id))

    return sorted(tenant_routes, key=lambda item: (item[1], item[0]))


def test_c2_public_route_allowlist_and_tenant_route_registry_coverage() -> None:
    """C2 安全网：公开路由集合严格等于签定集合，且全部租户路由路径参数 100% 纳入扫描器注册表。"""
    app_instance = create_app()
    public_ops: set[str] = set()
    for ctx in iter_route_contexts(app_instance.routes):
        if not isinstance(ctx.route, APIRoute):
            continue
        policy = parse_route_policy(ctx.route.openapi_extra)
        if policy is not None and policy.category is RouteCategory.PUBLIC:
            assert ctx.route.operation_id is not None
            public_ops.add(ctx.route.operation_id)

    assert public_ops == SIGNED_PUBLIC_OPERATIONS, (
        f"公开路由白名单发生偏移：期望 {sorted(SIGNED_PUBLIC_OPERATIONS)}，实际 {sorted(public_ops)}"
    )

    tenant_routes = _collect_openapi_tenant_routes(app_instance)
    assert len(tenant_routes) >= 100, f"租户类路由数量异常偏少：{len(tenant_routes)}"

    discovered_params: set[str] = set()
    for _method, path, op_id in tenant_routes:
        params = set(_PATH_PARAM_RE.findall(path))
        discovered_params.update(params)
        unknown = params - KNOWN_TENANT_PATH_PARAMS
        assert not unknown, f"新增租户路由 {op_id} ({path}) 引入未纳入跨租户扫描器的路径参数：{sorted(unknown)}"


class _LogCaptureHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(self.format(record))


def _build_minimal_payload(
    *,
    method: str,
    op_id: str,
    tenant_b_ids: dict[str, str],
) -> dict[str, Any] | None:
    """为写接口提供合法最小载荷（优先引用租户 B 真实编号以穿透参数校验直达服务/数据库隔离层）。"""
    if method in {"GET", "DELETE"}:
        return None

    tb_dept = tenant_b_ids["department_id"]
    tb_emp = tenant_b_ids["employee_id"]
    tb_role = tenant_b_ids["role_id"]
    tb_file = tenant_b_ids["file_id"]

    custom: dict[str, dict[str, Any]] = {
        # 含对象引用的跨租户探测载荷
        "saveAnalysisCanvas": {
            "id": tenant_b_ids["canvas_id"],
            "version": 1,
            "name": "跨租户改写",
            "definition": {
                "schema_version": 2,
                "nodes": [
                    {
                        "id": "root",
                        "type": "dataset",
                        "config_version": 1,
                        "config": {"dataset_id": tenant_b_ids["dataset_id"]},
                    }
                ],
                "edges": [],
            },
        },
        "replaceAnalysisInternalShares": {"expected_version": 1, "items": []},
        "executeAnalysisCanvas": {"version": 1},
        "inspectAnalysisNodeDiff": {
            "canvas_id": tenant_b_ids["canvas_id"],
            "version": 1,
            "candidate": False,
            "node_id": "root",
            "port": "output",
        },
        "createAnalysisExport": {"version": 1, "node_id": "root", "port": "output", "export_format": "xlsx"},
        "verifyAnalysisExport": {},
        "heartbeatCanvasPresence": {"base_version": 1, "action": "heartbeat", "focused_node_id": "root"},
        "previewCanvasThreeWayMerge": {
            "base_version": 1,
            "local_definition": {
                "schema_version": 2,
                "nodes": [
                    {
                        "id": "root",
                        "type": "dataset",
                        "config_version": 1,
                        "config": {"dataset_id": tenant_b_ids["dataset_id"]},
                    }
                ],
                "edges": [],
            },
        },
        "applyCanvasThreeWayMerge": {
            "base_version": 1,
            "expected_server_version": 1,
            "local_definition": {
                "schema_version": 2,
                "nodes": [
                    {
                        "id": "root",
                        "type": "dataset",
                        "config_version": 1,
                        "config": {"dataset_id": tenant_b_ids["dataset_id"]},
                    }
                ],
                "edges": [],
            },
            "resolutions": {},
        },
        "createAnalysisDeliverableReview": {
            "target_kind": "canvas",
            "target_id": tenant_b_ids["canvas_id"],
            "summary": "跨租户探测审核",
        },
        "decideAnalysisDeliverableReview": {
            "decision": "approved",
            "decision_note": "跨租户探测",
            "expected_version": 1,
        },
        "createAnalysisShareLink": {
            "target_kind": "report_snapshot",
            "target_id": tenant_b_ids["report_id"],
            "target_version": 1,
            "expires_at": (datetime.now(UTC) + timedelta(days=7)).isoformat(),
        },
        "revokeAnalysisShareLink": {"reason": "跨租户探测撤销"},
        "rollbackCanvasVersion": {"expected_version": 1, "target_version": 1},
        "createAnalysisRuleSet": {
            "name": "跨租户探测规则集",
            "rule_kind": "value_mapping",
            "rules": [{"source": "A", "target": "B"}],
        },
        "publishAnalysisRuleVersion": {
            "expected_version": 1,
            "rules": [{"source": "A", "target": "C"}],
        },
        "recommendAnalysisRuleMappings": {
            "dataset_id": tenant_b_ids["dataset_id"],
            "column": "name",
        },
        "createAnalysisSubflow": {
            "name": "跨租户探测子流程",
            "input_ports": [{"name": "in_main", "label": "主输入", "node_id": "c1", "port": "main"}],
            "output_ports": [{"name": "out_main", "label": "主输出", "node_id": "c1", "port": "main"}],
            "definition": {
                "schema_version": 2,
                "nodes": [{"id": "c1", "type": "clean", "config_version": 1, "config": {"operations": []}}],
                "edges": [],
            },
        },
        "updateAnalysisSubflow": {"expected_version": 1, "name": "跨租户篡改子流程"},
        "createAnalysisDerivedDataset": {
            "name": "跨租户探测派生集",
            "canvas_id": tenant_b_ids["canvas_id"],
            "canvas_version": 1,
            "node_id": "root",
            "port": "output",
        },
        "refreshAnalysisDerivedDataset": {"expected_version": 1},
        "createAnalysisDashboard": {"name": "跨租户探测仪表盘"},
        "proposeAnalysisDashboard": {"canvas_ids": [tenant_b_ids["canvas_id"]]},
        "updateAnalysisDashboard": {"version": 1, "name": "跨租户篡改仪表盘"},
        "queryAnalysisDashboardData": {"filter_values": {}},
        "createAnalysisReport": {
            "title": "跨租户探测报告",
            "blocks": [{"block_id": "t1", "block_type": "text", "title": "概述", "content": "探测"}],
        },
        "updateAnalysisReport": {"version": 1, "title": "跨租户篡改报告"},
        "renderAnalysisDynamicReport": {"parameter_values": {}},
        "publishAnalysisStaticReport": {"version": 1, "publish_note": "跨租户探测发布"},
        "saveAnalysisReportAsTemplate": {"name": "跨租户探测模板"},
        "updateAnalysisReportTemplate": {"version": 1, "name": "跨租户篡改模板"},
        "createAnalysisReportFromTemplate": {"title": "跨租户基于模板新建"},
        "appendFindingToAnalysisReport": {
            "source_task_id": tenant_b_ids["task_id"],
            "finding_index": 0,
            "target_report_id": tenant_b_ids["report_id"],
        },
        "updateAnalysisReportBrandSettings": {"version": 1, "header_title": "跨租户探测品牌头"},
        "deriveAnalysisSchema": {"version": 1},
        "confirmAnalysisPython": {"version": 1, "code_sha256": "a" * 64},
        "createAnalysisNodeComment": {"node_id": "root", "body": "跨租户探测评论"},
        "updateAnalysisNodeComment": {"resolved": True},
        "renameAnalysisDataset": {"name": "跨租户改名", "version": 1},
        "saveAnalysisDataset": {
            "id": tenant_b_ids["dataset_id"],
            "version": 1,
            "name": "跨租户替换",
            "definition": {"kind": "employees"},
        },
        "createAnalysisProject": {
            "name": "跨租户探测项目",
            "members": [{"grantee_type": "employee", "grantee_id": tb_emp, "role": "analyst"}],
        },
        "updateAnalysisProject": {"version": 1, "name": "跨租户篡改项目"},
        "replaceAnalysisProjectMembers": {"version": 1, "members": []},
        "replaceAnalysisDatasetPolicies": {"version": 1, "policies": []},
        "cleanupExpiredAnalysisCache": {},
        "createAnalysisSchedule": {
            "name": "跨租户探测调度",
            "target_kind": "canvas_run",
            "canvas_id": tenant_b_ids["canvas_id"],
            "trigger_kind": "cron",
            "cron_expr": "0 9 * * *",
            "timezone": "Asia/Shanghai",
        },
        "updateAnalysisSchedule": {"expected_version": 1, "name": "跨租户篡改调度"},
        "pauseAnalysisSchedule": {},
        "resumeAnalysisSchedule": {},
        "triggerAnalysisSchedule": {"idempotency_key": f"probe-{uuid4().hex[:8]}", "trigger_source": "manual"},
        "reviewAnalysisScheduleRun": {"action": "reject", "review_note": "跨租户探测"},
        "startAnalysisAutonomousTask": {"canvas_id": tenant_b_ids["canvas_id"], "goal": "跨租户探测探索目标"},
        "stepAnalysisAutonomousTask": {"instruction": "跨租户探测"},
        "streamAnalysisAutonomousTask": {"instruction": "跨租户流式探测"},
        "pauseAnalysisAutonomousTask": {},
        "resumeAnalysisAutonomousTask": {},
        "stopAnalysisAutonomousTask": {},
        "undoAnalysisAutonomousStep": {},
        "applyAnalysisAutonomousDraft": {},
        "generateAnalysisProactiveInsights": {"goal": "跨租户探测洞察"},
        "createAnalysisFileDataset": {
            "name": "跨租户探测文件集",
            "original_filename": "probe.csv",
            "batch_label": "探测批",
            "xlsx": base64.b64encode(b"city,price\nA,10\n").decode(),
            "sheet": "CSV",
            "file_format": "csv",
            "selected_columns": [
                {"index": 1, "name": "city", "kind": "dimension"},
                {"index": 2, "name": "price", "kind": "measure"},
            ],
        },
        "appendAnalysisDatasetBatch": {
            "expected_version": 1,
            "original_filename": "probe2.csv",
            "batch_label": "探测批2",
            "xlsx": base64.b64encode(b"city,price\nB,20\n").decode(),
            "sheet": "CSV",
            "file_format": "csv",
            "selected_columns": [
                {"index": 1, "name": "city", "kind": "dimension"},
                {"index": 2, "name": "price", "kind": "measure"},
            ],
        },
        "updateDepartment": {"name": "跨租户篡改部门", "sort_order": 1, "version": 1},
        "moveDepartment": {"target_parent_id": tb_dept, "version": 1},
        "updateEmployee": {"display_name": "跨租户篡改员工", "version": 1},
        "disableEmployee": {"reason": "cross_tenant_probe"},
        "enableEmployee": {"reason": "cross_tenant_probe"},
        "transferEmployee": {"target_department_id": tb_dept, "version": 1},
        "previewEmployeeTransfer": {"target_department_id": tb_dept},
        "updateRole": {"name": "跨租户篡改角色", "description": "probe", "permission_codes": [], "version": 1},
        "createRoleAssignment": {"employee_id": tb_emp, "role_id": tb_role, "scope_type": "all"},
        "updateUserGroup": {"name": "跨租户篡改用户组", "description": "probe", "version": 1},
        "addUserGroupMembers": {"employee_ids": [tb_emp]},
        "createGroupRoleAssignment": {"role_id": tb_role, "scope_type": "all"},
        "updateAnnouncementDraft": {"title": "跨租户篡改公告", "body_markdown": "probe", "version": 1},
        "updateAnnouncementCollaborators": {"employee_ids": [tb_emp]},
        "publishAnnouncement": {"version": 1},
        "revokeAnnouncement": {"reason": "cross_tenant_probe"},
        "estimateAnnouncementRecipients": {},
        "remindAnnouncementUnviewed": {},
        "exportAnnouncementVersionRecipients": {},
        "approveTenantApproval": {"comment": "probe"},
        "rejectTenantApproval": {"comment": "probe"},
        "cancelTenantApproval": {"comment": "probe"},
        "updateDictionaryType": {"name": "跨租户字典", "description": "probe", "version": 1},
        "createDictionaryItem": {"code": "k1", "label": "项1", "sort_order": 1},
        "updateDictionaryItem": {"label": "改项1", "sort_order": 1, "version": 1},
        "createDirectGrant": {"employee_id": tb_emp, "permission_code": "user:employee:read", "scope_type": "all"},
        "createDenyRule": {
            "employee_id": tb_emp,
            "rule_type": "permission",
            "target_code": "user:employee:read",
            "scope_type": "all",
        },
        "copyEmployeePermissions": {"source_employee_id": tb_emp, "target_employee_id": tb_emp},
        "updatePermissionTemplate": {"name": "跨租户模板", "description": "probe", "items": [], "version": 1},
        "applyPermissionTemplate": {"employee_ids": [tb_emp]},
        "updateSodRule": {"name": "跨租户互斥", "description": "probe", "version": 1},
        "revokeDelegation": {"reason": "cross_tenant_probe"},
        "revokeTemporaryGrant": {"reason": "cross_tenant_probe"},
        "revokeSupportAccessGrant": {"reason": "cross_tenant_probe"},
        "saveAiConfirmationDecision": {"decision": "rejected"},
        "streamAiChat": {"message": "跨租户探测"},
        "createEmployee": {
            "username": f"probe_{uuid4().hex[:6]}",
            "display_name": "跨租户员工探测",
            "email": f"probe_{uuid4().hex[:6]}@example.com",
            "employee_no": f"PRB{uuid4().hex[:5].upper()}",
            "primary_department_id": tb_dept,
        },
        "createDepartment": {"name": f"跨租户探测部门_{uuid4().hex[:6]}", "parent_id": tb_dept},
        "createAnnouncementDraft": {
            "title": "隔离探测草稿",
            "body_markdown": "正文",
            "attachment_file_ids": [tb_file],
        },
        "createSupportAccessGrant": {
            "platform_admin_account_id": str(uuid4()),
            "reason": "cross_tenant_probe",
            "duration_minutes": 30,
        },
        "updateTenantSettings": {"items": []},
        "updateTenantAiKey": {"api_key": "sk-probe-never-used-1234567890"},
        "testTenantAiKey": {},
        "updateTenantAiSceneRoute": {"primary_provider": "deepseek", "primary_model": "deepseek-chat"},
        "updateTenantAiBudgetSettings": {
            "user_monthly_budget_cny": "50.00",
            "budget_warn_percent": 80,
            "expected_version": 0,
        },
        "updateTenantAiModelTierGrants": {"grants": {}, "expected_config_version": 0},
        "runAiFormFill": {"form_id": "employee_create", "instruction": "探测", "context": {}},
        "runAiListFilter": {"list_id": "employees", "instruction": "探测"},
        "runAiRecordSummary": {"record_type": "employee", "record_id": tb_emp},
        "runAiWritingAssist": {"scene": "announcement", "instruction": "探测", "draft_text": "正文"},
        "createServiceAccount": {
            "code": f"probe_sa_{uuid4().hex[:6]}",
            "name": "跨租户探测服务账号",
            "primary_department_id": tb_dept,
            "role_assignments": [{"role_id": tb_role, "department_id": tb_dept}],
        },
        "updateServiceAccount": {
            "expected_version": 1,
            "name": "跨租户篡改服务账号",
            "primary_department_id": tb_dept,
            "role_assignments": [],
        },
        "disableServiceAccount": {"expected_version": 1},
        "enableServiceAccount": {"expected_version": 1},
        "createServiceAccountKey": {"name": "跨租户探测密钥", "allowed_cidrs": [], "expires_at": None},
        "createAccessReviewCampaign": {"period_code": "2026-Q4", "title": "跨租户探测复核批次"},
        "cancelAccessReviewCampaign": {"expected_version": 1},
        "decideAccessReviewItem": {"decision": "retain", "note": "跨租户探测"},
        "initMultipartUpload": {
            "category": "staged_upload",
            "original_name": "probe.txt",
            "total_size_bytes": 65536,
            "part_size_bytes": 65536,
        },
        "completeMultipartUpload": {},
        "abortMultipartUpload": {},
        "createDataSource": {
            "code": f"probe_ds_{uuid4().hex[:6]}",
            "name": "跨租户探测数据源",
            "db_kind": "postgresql",
            "host": "127.0.0.1",
            "port": 5432,
            "database_name": "sales_probe_db",
            "schema_name": "public",
            "username": "ro_user",
            "password": "ProbePassword#2026",
            "ssl_mode": "prefer",
            "allowed_tables": ["monthly_sales"],
        },
        "previewDataSourceConnection": {
            "db_kind": "postgresql",
            "host": "169.254.169.254",
            "port": 5432,
            "database_name": "sales_probe_db",
            "schema_name": "public",
            "username": "ro_user",
            "password": "ProbePassword#2026",
            "ssl_mode": "prefer",
        },
        "updateDataSource": {
            "expected_version": 1,
            "name": "跨租户篡改数据源",
        },
        "enableDataSource": {"expected_version": 1},
        "disableDataSource": {"expected_version": 1},
        "testDataSourceConnection": {},
    }
    if op_id in {"saveAnalysisDraft", "validateAnalysisDraft", "previewAnalysisDraft"}:
        return {
            "canvas_id": tenant_b_ids["canvas_id"],
            "version": 1,
            "dataset_versions": {tenant_b_ids["dataset_id"]: 1},
            "definition": custom["saveAnalysisCanvas"]["definition"],
            **({"node_id": "root", "port": "output"} if op_id == "previewAnalysisDraft" else {}),
        }
    if op_id in custom:
        return custom[op_id]
    return {}


def test_c2_full_route_cross_tenant_isolation_scanner(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """C2：枚举全部 RouteCategory.TENANT 路由，以租户 A 管理员扫描租户 B 真实对象与集合接口。"""
    storage_root = tmp_path / "files"
    storage_root.mkdir()

    with temporary_platform_database(platform_admin_url) as (_db_name, platform_url):
        sample = asyncio.run(build_golden_sample(platform_url))
        try:
            enc_key = generate_encryption_key()
            settings = Settings(
                app_env=AppEnv.TEST,
                platform_database_url=SecretStr(platform_url),
                migration_database_url=SecretStr(platform_url),
                token_signing_key=SecretStr(secrets.token_hex(32)),
                config_encryption_key=SecretStr(enc_key),
                file_storage_root=storage_root,
                file_delivery_mode=FileDeliveryMode.DIRECT,
            )
            real_analysis_model_id = asyncio.run(_seed_ai_chat_route(platform_url, enc_key=enc_key))
            app_instance = create_app(settings=settings)
            tenant_routes = _collect_openapi_tenant_routes(app_instance)

            tenant_a = sample.tenants["A"]
            tenant_b = sample.tenants["B"]

            canary_dept = f"CANARY_TB_DEPT_{uuid4().hex[:8]}"
            canary_group = f"CANARY_TB_GROUP_{uuid4().hex[:8]}"
            canary_ann = f"CANARY_TB_ANN_{uuid4().hex[:8]}"
            canary_dict = f"CANARY_TB_DICT_{uuid4().hex[:8]}"
            canary_conv = f"CANARY_TB_CONV_{uuid4().hex[:8]}"
            canary_role = f"CANARY_TB_ROLE_{uuid4().hex[:8]}"
            canary_tpl = f"CANARY_TB_TPL_{uuid4().hex[:8]}"

            with TestClient(app_instance) as client:
                # 1. 以租户 B 初始管理员身份种下带哨兵标记的真实业务对象
                tb_token = _login_into_tenant(
                    client,
                    username=tenant_b.initial_admin_username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=str(tenant_b.tenant_id),
                )
                tb_headers = _auth_headers(tb_token)

                tb_root_dept = str(next(iter(tenant_b.departments.values())))
                tb_emp_id = str(next(iter(tenant_b.records.values())))

                r_dept = client.post(
                    "/api/v1/tenant/org/departments",
                    headers=tb_headers,
                    json={"name": canary_dept, "parent_id": tb_root_dept},
                )
                assert r_dept.status_code in (200, 201), r_dept.text
                tb_dept_id = str(r_dept.json()["department_id"])

                r_role = client.post(
                    "/api/v1/tenant/roles",
                    headers=tb_headers,
                    json={
                        "code": f"tb_canary_{uuid4().hex[:6]}",
                        "name": canary_role,
                        "description": "租户B哨兵角色",
                        "permission_codes": ["user:employee:read"],
                        "data_scope": {"type": "all"},
                    },
                )
                assert r_role.status_code in (200, 201), r_role.text
                tb_role_id = str(r_role.json()["role_id"])

                r_grp = client.post(
                    "/api/v1/tenant/groups",
                    headers=tb_headers,
                    json={
                        "code": f"tb_grp_{uuid4().hex[:6]}",
                        "name": canary_group,
                        "description": "租户B哨兵用户组",
                    },
                )
                assert r_grp.status_code in (200, 201), r_grp.text
                tb_group_id = str(r_grp.json()["group_id"])

                r_dict = client.post(
                    "/api/v1/tenant/dictionaries/types",
                    headers=tb_headers,
                    json={"code": f"tb_dict_{uuid4().hex[:6]}", "name": canary_dict, "description": "哨兵字典"},
                )
                assert r_dict.status_code in (200, 201), r_dict.text
                tb_type_id = str(r_dict.json()["type_id"])
                tb_type_ver = int(r_dict.json()["version"])

                r_item = client.post(
                    f"/api/v1/tenant/dictionaries/types/{tb_type_id}/items",
                    headers=tb_headers,
                    json={"value": "tb_item_1", "label": f"{canary_dict}_ITEM", "type_version": tb_type_ver},
                )
                assert r_item.status_code in (200, 201), r_item.text
                tb_item_id = str(r_item.json()["item_id"])

                r_ann = client.post(
                    "/api/v1/tenant/announcements",
                    headers=tb_headers,
                    json={"title": canary_ann, "summary": f"摘要 {canary_ann}"},
                )
                assert r_ann.status_code in (200, 201), r_ann.text
                tb_ann_id = str(r_ann.json()["id"])

                r_conv = client.post(
                    "/api/v1/tenant/ai/conversations",
                    headers=tb_headers,
                )
                assert r_conv.status_code in (200, 201), r_conv.text
                tb_conv_id = str(r_conv.json()["conversation_id"])

                r_tpl = client.post(
                    "/api/v1/tenant/grants/templates",
                    headers=tb_headers,
                    json={
                        "code": f"tb_tpl_{uuid4().hex[:6]}",
                        "name": canary_tpl,
                        "description": "租户B哨兵模板",
                        "items": [{"item_type": "group", "group_id": tb_group_id}],
                    },
                )
                assert r_tpl.status_code in (200, 201), r_tpl.text
                tb_tpl_id = str(r_tpl.json()["template_id"])

                canary_sa = f"CANARY_TB_SA_{uuid4().hex[:6]}"
                r_sa = client.post(
                    "/api/v1/tenant/service-accounts",
                    headers=tb_headers,
                    json={
                        "code": f"tb_sa_{uuid4().hex[:6]}",
                        "name": canary_sa,
                        "description": "租户B哨兵服务账号",
                        "primary_department_id": tb_dept_id,
                        "role_assignments": [{"role_id": tb_role_id, "department_id": tb_dept_id}],
                    },
                )
                assert r_sa.status_code in (200, 201), r_sa.text
                tb_sa_id = str(r_sa.json()["id"])

                r_sa_key = client.post(
                    f"/api/v1/tenant/service-accounts/{tb_sa_id}/keys",
                    headers=tb_headers,
                    json={"name": f"{canary_sa}_KEY", "allowed_cidrs": [], "expires_at": None},
                )
                assert r_sa_key.status_code in (200, 201), r_sa_key.text
                tb_key_id = str(r_sa_key.json()["key"]["id"])

                canary_review = f"CANARY_TB_REVIEW_{uuid4().hex[:6]}"
                r_rev = client.post(
                    "/api/v1/tenant/access-reviews/campaigns",
                    headers=tb_headers,
                    json={"period_code": "2026-Q4", "title": canary_review},
                )
                assert r_rev.status_code in (200, 201), r_rev.text
                tb_campaign_id = str(r_rev.json()["campaign_id"])

                r_mp = client.post(
                    "/api/v1/tenant/files/multipart",
                    headers=tb_headers,
                    json={
                        "category": "staged_upload",
                        "original_name": f"canary_tb_{uuid4().hex[:6]}.txt",
                        "total_size_bytes": 65536,
                        "part_size_bytes": 65536,
                    },
                )
                assert r_mp.status_code in (200, 201), r_mp.text
                tb_session_id = str(r_mp.json()["session_id"])

                canary_ds = f"CANARY_TB_DS_{uuid4().hex[:6]}"
                r_ds = client.post(
                    "/api/v1/tenant/data-sources",
                    headers=tb_headers,
                    json={
                        "code": f"tb_ds_{uuid4().hex[:6]}",
                        "name": canary_ds,
                        "description": f"租户B哨兵数据源 {canary_ds}",
                        "db_kind": "postgresql",
                        "host": "10.0.99.21",
                        "port": 5432,
                        "database_name": "tb_sales_dw",
                        "schema_name": "public",
                        "username": "tb_ro",
                        "password": "TbSecretPassword#2026",
                        "ssl_mode": "prefer",
                        "allowed_tables": ["monthly_sales"],
                    },
                )
                assert r_ds.status_code in (200, 201), r_ds.text
                tb_ds_id = str(r_ds.json()["id"])

                canary_project = f"租户乙分析项目_{uuid4().hex[:8]}"
                project_resp = client.post(
                    "/api/v1/tenant/analysis/projects",
                    headers=tb_headers,
                    json={"name": canary_project},
                )
                assert project_resp.status_code == 200, project_resp.text
                tb_project_id = project_resp.json()["id"]

                canary_file_ds = f"租户乙文件集_{uuid4().hex[:8]}"
                file_ds_resp = client.post(
                    "/api/v1/tenant/analysis/datasets/file",
                    headers=tb_headers,
                    json={
                        "name": canary_file_ds,
                        "original_filename": "tb_quotes.csv",
                        "batch_label": "乙方首批",
                        "xlsx": base64.b64encode("city,price\n华南,99\n".encode()).decode(),
                        "sheet": "CSV",
                        "file_format": "csv",
                        "selected_columns": [
                            {"index": 1, "name": "city", "kind": "dimension"},
                            {"index": 2, "name": "price", "kind": "measure"},
                        ],
                    },
                )
                assert file_ds_resp.status_code == 200, file_ds_resp.text
                tb_file_ds_id = file_ds_resp.json()["id"]
                tb_batch_id = file_ds_resp.json()["batch_id"]

                canary_dataset = f"租户乙数据集_{uuid4().hex[:8]}"
                datasets_url = "/api/v1/tenant/analysis/datasets"
                dataset = client.post(
                    datasets_url, headers=tb_headers, json={"name": canary_dataset, "definition": {"kind": "employees"}}
                )
                assert dataset.status_code == 200, dataset.text
                tb_dataset_id = dataset.json()["id"]
                canvas = client.post(
                    "/api/v1/tenant/analysis/canvases",
                    headers=tb_headers,
                    json={
                        "name": "乙方专属画布",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "root",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": tb_dataset_id},
                                }
                            ],
                            "edges": [],
                        },
                    },
                )
                assert canvas.status_code == 200, canvas.text
                tb_canvas_id = canvas.json()["id"]
                canary_comment = f"CANARY_TB_COMMENT_{uuid4().hex[:8]}"
                comment_resp = client.post(
                    f"/api/v1/tenant/analysis/canvases/{tb_canvas_id}/comments",
                    headers=tb_headers,
                    json={"node_id": "root", "body": canary_comment},
                )
                assert comment_resp.status_code == 200, comment_resp.text
                tb_comment_id = comment_resp.json()["id"]
                execution = client.post(
                    f"/api/v1/tenant/analysis/canvases/{tb_canvas_id}/execute", headers=tb_headers, json={"version": 1}
                )
                assert execution.status_code == 200, execution.text
                tb_run_id = execution.json()["status"]["run_id"]
                file_canvas = client.post(
                    "/api/v1/tenant/analysis/canvases",
                    headers=tb_headers,
                    json={
                        "name": "乙方导出画布",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "root",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": tb_file_ds_id},
                                }
                            ],
                            "edges": [],
                        },
                    },
                )
                assert file_canvas.status_code == 200, file_canvas.text
                tb_file_canvas_id = file_canvas.json()["id"]
                export_resp = client.post(
                    f"/api/v1/tenant/analysis/canvases/{tb_file_canvas_id}/exports",
                    headers=tb_headers,
                    json={"version": 1, "node_id": "root", "port": "output", "export_format": "xlsx"},
                )
                assert export_resp.status_code == 200, export_resp.text
                tb_export_id = export_resp.json()["id"]

                # 租户 B 真实分析会话 + 真实待确认分析方案（零模型调用短路落库，state=pending）
                r_analysis_conv = client.post(
                    "/api/v1/tenant/ai/analysis/conversations",
                    headers=tb_headers,
                    json={"canvas_id": tb_file_canvas_id},
                )
                assert r_analysis_conv.status_code == 201, r_analysis_conv.text
                tb_analysis_conv_id = str(r_analysis_conv.json()["conversation_id"])
                r_plan_chat = client.post(
                    f"/api/v1/tenant/ai/analysis/conversations/{tb_analysis_conv_id}/chat",
                    headers=tb_headers,
                    json={
                        "question": "city=华南按city统计平均price并降序",
                        "proposal": {
                            "dataset_id": tb_file_ds_id,
                            "workspace_id": "00000000-0000-4000-8000-000000000099",
                            "revision": "00000000-0000-4000-8000-000000000088",
                            "turn_id": str(uuid4()),
                            "anchor": "root",
                            "anchor_port": "output",
                            "draft": {
                                "canvas_id": tb_file_canvas_id,
                                "version": 1,
                                "dataset_versions": {tb_file_ds_id: 1},
                                "definition": {
                                    "schema_version": 2,
                                    "nodes": [
                                        {
                                            "id": "root",
                                            "type": "dataset",
                                            "config_version": 1,
                                            "config": {"dataset_id": tb_file_ds_id},
                                        }
                                    ],
                                    "edges": [],
                                },
                            },
                        },
                    },
                )
                assert r_plan_chat.status_code == 200, r_plan_chat.text
                tb_plan_id = ""
                for raw_line in r_plan_chat.text.splitlines():
                    if not raw_line.startswith("data: "):
                        continue
                    chunk_text = raw_line[6:].strip()
                    if not chunk_text or chunk_text == "[DONE]":
                        continue
                    chunk_obj = json.loads(chunk_text)
                    if chunk_obj.get("type") == "data-analysis-plan-outline":
                        tb_plan_id = str(chunk_obj["data"]["plan_id"])
                        break
                assert tb_plan_id, f"未生成租户 B 真实待确认分析方案：{r_plan_chat.text[:300]}"

                canary_rule_set = f"CANARY_TB_RULE_{uuid4().hex[:8]}"
                rule_resp = client.post(
                    "/api/v1/tenant/analysis/rules",
                    headers=tb_headers,
                    json={
                        "name": canary_rule_set,
                        "rule_kind": "value_mapping",
                        "rules": [{"source": "华南区", "target": "华南"}],
                    },
                )
                assert rule_resp.status_code == 200, rule_resp.text
                tb_rule_set_id = rule_resp.json()["id"]

                canary_subflow = f"CANARY_TB_SUBFLOW_{uuid4().hex[:8]}"
                subflow_resp = client.post(
                    "/api/v1/tenant/analysis/subflows",
                    headers=tb_headers,
                    json={
                        "name": canary_subflow,
                        "input_ports": [{"name": "in_main", "label": "输入", "node_id": "c1", "port": "main"}],
                        "output_ports": [{"name": "out_main", "label": "输出", "node_id": "c1", "port": "main"}],
                        "definition": {
                            "schema_version": 2,
                            "nodes": [{"id": "c1", "type": "clean", "config_version": 1, "config": {"operations": []}}],
                            "edges": [],
                        },
                    },
                )
                assert subflow_resp.status_code == 200, subflow_resp.text
                tb_subflow_id = subflow_resp.json()["id"]

                canary_dashboard = f"CANARY_TB_DASH_{uuid4().hex[:8]}"
                dash_resp = client.post(
                    "/api/v1/tenant/analysis/dashboards",
                    headers=tb_headers,
                    json={
                        "name": canary_dashboard,
                        "layout": {
                            "columns": 12,
                            "widgets": [
                                {
                                    "widget_id": "w1",
                                    "title": f"卡片_{canary_dashboard}",
                                    "widget_type": "table",
                                    "canvas_id": tb_file_canvas_id,
                                    "node_id": "root",
                                    "port": "output",
                                    "position": {"x": 0, "y": 0, "w": 6, "h": 4},
                                }
                            ],
                        },
                    },
                )
                assert dash_resp.status_code == 200, dash_resp.text
                tb_dashboard_id = dash_resp.json()["id"]

                canary_report = f"CANARY_TB_REPORT_{uuid4().hex[:8]}"
                report_resp = client.post(
                    "/api/v1/tenant/analysis/reports",
                    headers=tb_headers,
                    json={
                        "title": canary_report,
                        "blocks": [
                            {
                                "block_id": "intro",
                                "block_type": "text",
                                "title": "摘要",
                                "content": f"租户乙机密报告_{canary_report}",
                            }
                        ],
                    },
                )
                assert report_resp.status_code == 200, report_resp.text
                tb_report_id = report_resp.json()["id"]
                pub_resp = client.post(
                    f"/api/v1/tenant/analysis/reports/{tb_report_id}/publish",
                    headers=tb_headers,
                    json={"version": 1, "publish_note": f"封版_{canary_report}"},
                )
                assert pub_resp.status_code == 200, pub_resp.text

                canary_report_tpl = f"CANARY_TB_RPT_TPL_{uuid4().hex[:8]}"
                tb_rpt_tpl_resp = client.post(
                    f"/api/v1/tenant/analysis/reports/{tb_report_id}/save-as-template",
                    headers=tb_headers,
                    json={"name": canary_report_tpl, "include_brand_style": True},
                )
                assert tb_rpt_tpl_resp.status_code == 200, tb_rpt_tpl_resp.text
                tb_report_tpl_id = tb_rpt_tpl_resp.json()["id"]

                # 为租户 B 预置受控图片，验证跨租户不可读取暂存图/报告图/模板图
                tiny_png = (
                    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
                    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
                    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
                )
                tb_img_resp = client.post(
                    "/api/v1/tenant/analysis/reports/images",
                    headers=tb_headers,
                    files={"file": ("canary_tb.png", tiny_png, "image/png")},
                )
                assert tb_img_resp.status_code == 200, tb_img_resp.text
                tb_report_img_id = tb_img_resp.json()["file_id"]

                canary_schedule = f"CANARY_TB_SCHED_{uuid4().hex[:8]}"
                sched_resp = client.post(
                    "/api/v1/tenant/analysis/schedules",
                    headers=tb_headers,
                    json={
                        "name": canary_schedule,
                        "target_kind": "canvas_run",
                        "canvas_id": tb_file_canvas_id,
                        "trigger_kind": "cron",
                        "cron_expr": "0 9 * * *",
                        "timezone": "Asia/Shanghai",
                    },
                )
                assert sched_resp.status_code == 200, sched_resp.text
                tb_schedule_id = sched_resp.json()["id"]

                set_tenant_model_tier_grants(client, tb_headers, {real_analysis_model_id: "summary"})
                canary_auto_goal = f"CANARY_TB_AUTO_{uuid4().hex[:8]}"
                auto_resp = client.post(
                    "/api/v1/tenant/analysis/autonomous/tasks",
                    headers=tb_headers,
                    json={"canvas_id": tb_file_canvas_id, "goal": canary_auto_goal},
                )
                assert auto_resp.status_code == 200, auto_resp.text
                tb_task_id = auto_resp.json()["id"]

                canary_deliv_review = f"CANARY_TB_DELIV_REV_{uuid4().hex[:8]}"
                deliv_rev_resp = client.post(
                    "/api/v1/tenant/analysis/reviews",
                    headers=tb_headers,
                    json={
                        "target_kind": "canvas",
                        "target_id": tb_file_canvas_id,
                        "summary": canary_deliv_review,
                    },
                )
                assert deliv_rev_resp.status_code == 200, deliv_rev_resp.text
                tb_review_id = deliv_rev_resp.json()["id"]

                tb_cfg_resp = client.get("/api/v1/tenant/settings", headers=tb_headers)
                assert tb_cfg_resp.status_code == 200, tb_cfg_resp.text
                tb_cfg_ver = tb_cfg_resp.json()["config_version"]
                tb_enable_share = client.put(
                    "/api/v1/tenant/settings",
                    headers=tb_headers,
                    json={
                        "expected_version": tb_cfg_ver,
                        "changes": [
                            {
                                "key": "analysis.external_sharing_modes",
                                "action": "set",
                                "value": "link",
                            }
                        ],
                    },
                )
                assert tb_enable_share.status_code == 200, tb_enable_share.text

                canary_share_title = f"CANARY_TB_SHARE_{uuid4().hex[:8]}"
                share_resp = client.post(
                    "/api/v1/tenant/analysis/share-links",
                    headers=tb_headers,
                    json={
                        "target_kind": "report_snapshot",
                        "target_id": tb_report_id,
                        "target_version": 1,
                        "title": canary_share_title,
                        "expires_at": (datetime.now(UTC) + timedelta(days=7)).isoformat(),
                    },
                )
                assert share_resp.status_code == 200, share_resp.text
                tb_share_link_id = share_resp.json()["item"]["id"]
                tb_share_token = share_resp.json()["share_token"]

                tenant_b_ids: dict[str, str] = {
                    "canvas_id": tb_canvas_id,
                    "comment_id": tb_comment_id,
                    "run_id": tb_run_id,
                    "node_id": "root",
                    "dashboard_id": tb_dashboard_id,
                    "dataset_id": tb_dataset_id,
                    "announcement_id": tb_ann_id,
                    "approval_id": str(uuid4()),
                    "asset_id": tb_dashboard_id,
                    "asset_type": "dashboard",
                    "assignment_id": str(uuid4()),
                    "batch_id": tb_batch_id,
                    "campaign_id": tb_campaign_id,
                    "confirmation_id": str(uuid4()),
                    "conversation_id": tb_conv_id,
                    "data_source_id": tb_ds_id,
                    "delegation_id": str(uuid4()),
                    "department_id": tb_dept_id,
                    "employee_id": tb_emp_id,
                    "export_id": tb_export_id,
                    "file_id": str(uuid4()),
                    "grant_id": str(uuid4()),
                    "group_id": tb_group_id,
                    "item_id": tb_item_id,
                    "key_id": tb_key_id,
                    "part_number": "1",
                    "plan_id": tb_plan_id,
                    "project_id": tb_project_id,
                    "provider_code": "deepseek",
                    "publish_version": "1",
                    "report_id": tb_report_id,
                    "result_id": str(uuid4()),
                    "review_id": tb_review_id,
                    "role_id": tb_role_id,
                    "rule_id": str(uuid4()),
                    "rule_set_id": tb_rule_set_id,
                    "scene": "chat_assistant",
                    "schedule_id": tb_schedule_id,
                    "service_account_id": tb_sa_id,
                    "session_id": tb_session_id,
                    "share_link_id": tb_share_link_id,
                    "source_id": str(uuid4()),
                    "source_type": "direct_grant",
                    "subflow_id": tb_subflow_id,
                    "task_id": tb_task_id,
                    "template_id": tb_tpl_id,
                    "type_id": tb_type_id,
                    "version_id": str(uuid4()),
                }
                assert set(tenant_b_ids.keys()) == KNOWN_TENANT_PATH_PARAMS

                # 所有绝不可在租户 A 响应体或后端日志中出现的租户 B 哨兵串
                canaries = (
                    canary_dept,
                    canary_group,
                    canary_ann,
                    canary_dict,
                    canary_conv,
                    canary_role,
                    canary_tpl,
                    canary_sa,
                    canary_review,
                    canary_ds,
                    tb_canvas_id,
                    tb_comment_id,
                    canary_comment,
                    tb_project_id,
                    canary_project,
                    tb_batch_id,
                    canary_file_ds,
                    tb_run_id,
                    tb_export_id,
                    tb_rule_set_id,
                    canary_rule_set,
                    tb_subflow_id,
                    canary_subflow,
                    tb_dashboard_id,
                    canary_dashboard,
                    tb_report_id,
                    canary_report,
                    tb_report_tpl_id,
                    canary_report_tpl,
                    tb_report_img_id,
                    tb_schedule_id,
                    canary_schedule,
                    tb_task_id,
                    canary_auto_goal,
                    tb_review_id,
                    canary_deliv_review,
                    tb_share_link_id,
                    canary_share_title,
                    tb_share_token,
                    "乙方专属画布",
                    "乙方导出画布",
                    tb_dataset_id,
                    canary_dataset,
                    tb_dept_id,
                    tb_role_id,
                    tb_group_id,
                    tb_type_id,
                    tb_item_id,
                    tb_ann_id,
                    tb_conv_id,
                    tb_analysis_conv_id,
                    tb_plan_id,
                    tb_tpl_id,
                    tb_sa_id,
                    tb_key_id,
                    tb_campaign_id,
                    tb_session_id,
                    tb_ds_id,
                )

                # 2. 切换为租户 A 全权管理员并挂载日志捕获
                ta_token = _login_into_tenant(
                    client,
                    username=tenant_a.initial_admin_username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=str(tenant_a.tenant_id),
                )
                ta_headers = _auth_headers(ta_token)

                # 为租户 A 配置合法品牌 Logo，使 downloadAnalysisReportBrandLogo
                # 集合读接口真实返回租户 A 自身资产（零泄露租户 B）
                ta_logo_up = client.post(
                    "/api/v1/tenant/analysis/reports/images",
                    headers=ta_headers,
                    files={"file": ("ta_logo.png", tiny_png, "image/png")},
                )
                assert ta_logo_up.status_code == 200, ta_logo_up.text
                ta_logo_file_id = ta_logo_up.json()["file_id"]
                ta_brand_cur = client.get("/api/v1/tenant/analysis/reports/brand-settings", headers=ta_headers)
                assert ta_brand_cur.status_code == 200, ta_brand_cur.text
                ta_brand_upd = client.put(
                    "/api/v1/tenant/analysis/reports/brand-settings",
                    headers=ta_headers,
                    json={
                        "version": ta_brand_cur.json()["version"],
                        "header_title": "租户A品牌页眉",
                        "logo_file_id": ta_logo_file_id,
                    },
                )
                assert ta_brand_upd.status_code == 200, ta_brand_upd.text

                required_query_params: dict[str, dict[str, str]] = {
                    "deleteAnalysisDataset": {"version": "1"},
                    "deleteAnalysisDatasetBatch": {"version": "1"},
                    "deleteAnalysisCanvas": {"version": "1"},
                    "diffCanvasVersions": {"from_version": "1", "to_version": "1"},
                    "diffAnalysisRuleVersions": {"from_version": "1", "to_version": "1"},
                    "deleteAnalysisRuleSet": {"expected_version": "1"},
                    "deleteAnalysisSubflow": {"expected_version": "1"},
                    "deleteAnalysisDashboard": {"version": "1"},
                    "deleteAnalysisReport": {"version": "1"},
                    "discardAnalysisDraft": {"revision": tenant_b_ids["canvas_id"]},
                    "listAnnouncementTargetOptions": {"type": "department"},
                    "listTenantAuditEvents": {
                        "occurred_from": "2026-12-01T00:00:00Z",
                        "occurred_to": "2026-12-31T23:59:59Z",
                    },
                    "listPermissionHolders": {"permission_code": "user:employee:read"},
                }

                log_handler = _LogCaptureHandler()
                root_logger = logging.getLogger()
                root_logger.addHandler(log_handler)
                scanned_ops: set[str] = set()
                try:
                    for method, path_tpl, op_id in tenant_routes:
                        params = _PATH_PARAM_RE.findall(path_tpl)
                        concrete_path = path_tpl
                        for p in params:
                            if p == "conversation_id" and "/tenant/ai/analysis/conversations/" in path_tpl:
                                param_val = tb_analysis_conv_id
                            elif p == "template_id" and "/tenant/analysis/report-templates/" in path_tpl:
                                param_val = tb_report_tpl_id
                            elif p == "file_id" and "/tenant/analysis/report" in path_tpl:
                                param_val = tb_report_img_id
                            else:
                                param_val = tenant_b_ids[p]
                            concrete_path = concrete_path.replace(f"{{{p}}}", param_val)

                        # 区分：按 UUID 访问租户 B 具体对象 vs 集合接口/租户配置键接口
                        has_object_id_param = bool(set(params) - _TENANT_SCOPED_KEY_PARAMS)

                        if op_id == "uploadAnnouncementAsset":
                            resp = client.post(
                                concrete_path,
                                headers=ta_headers,
                                files={"file": ("probe.txt", b"probe", "text/plain")},
                            )
                        elif op_id == "uploadMultipartPart":
                            resp = client.put(
                                concrete_path,
                                headers={**ta_headers, "Content-Type": "application/octet-stream"},
                                content=b"x" * 65536,
                            )
                        else:
                            payload = _build_minimal_payload(
                                method=method,
                                op_id=op_id,
                                tenant_b_ids=tenant_b_ids,
                            )
                            resp = client.request(
                                method,
                                concrete_path,
                                headers=ta_headers,
                                params=required_query_params.get(op_id),
                                json=payload,
                            )

                        scanned_ops.add(op_id)
                        body_text = resp.text

                        if op_id in {
                            "saveAnalysisCanvas",
                            "saveAnalysisDraft",
                            "validateAnalysisDraft",
                            "previewAnalysisDraft",
                            "getAnalysisCanvas",
                            "listAnalysisCanvasRuns",
                            "listAnalysisNodeComments",
                            "createAnalysisNodeComment",
                            "updateAnalysisNodeComment",
                            "deleteAnalysisNodeComment",
                            "listAnalysisInternalShares",
                            "replaceAnalysisInternalShares",
                            "deleteAnalysisCanvas",
                            "deriveAnalysisSchema",
                            "executeAnalysisCanvas",
                            "inspectAnalysisNodeDiff",
                            "createAnalysisExport",
                            "downloadAnalysisExport",
                            "verifyAnalysisExport",
                            "getAnalysisRun",
                            "cancelAnalysisRun",
                            "confirmAnalysisPython",
                            "saveAnalysisDataset",
                            "renameAnalysisDataset",
                            "deleteAnalysisDataset",
                            "listCanvasVersions",
                            "diffCanvasVersions",
                            "rollbackCanvasVersion",
                            "getAnalysisRuleSet",
                            "publishAnalysisRuleVersion",
                            "diffAnalysisRuleVersions",
                            "explainAnalysisRuleImpact",
                            "deleteAnalysisRuleSet",
                            "recommendAnalysisRuleMappings",
                            "getAnalysisSubflow",
                            "updateAnalysisSubflow",
                            "deleteAnalysisSubflow",
                            "refreshAnalysisDerivedDataset",
                            "getAnalysisDatasetLineage",
                            "getAnalysisDashboard",
                            "updateAnalysisDashboard",
                            "deleteAnalysisDashboard",
                            "queryAnalysisDashboardData",
                            "getAnalysisReport",
                            "updateAnalysisReport",
                            "deleteAnalysisReport",
                            "renderAnalysisDynamicReport",
                            "publishAnalysisStaticReport",
                            "listAnalysisReportSnapshots",
                            "getAnalysisReportSnapshot",
                            "exportAnalysisReportSnapshot",
                            "downloadAnalysisReportImage",
                            "downloadAnalysisReportStagedImage",
                            "saveAnalysisReportAsTemplate",
                            "getAnalysisReportTemplate",
                            "updateAnalysisReportTemplate",
                            "deleteAnalysisReportTemplate",
                            "createAnalysisReportFromTemplate",
                            "downloadAnalysisReportTemplateImage",
                            "listAnalysisCanvasCache",
                            "purgeAnalysisCanvasCache",
                            "createAnalysisSchedule",
                            "getAnalysisSchedule",
                            "updateAnalysisSchedule",
                            "pauseAnalysisSchedule",
                            "resumeAnalysisSchedule",
                            "deleteAnalysisSchedule",
                            "listAnalysisScheduleRuns",
                            "getAnalysisScheduleRunDraft",
                            "triggerAnalysisSchedule",
                            "reviewAnalysisScheduleRun",
                            "startAnalysisAutonomousTask",
                            "getAnalysisAutonomousTask",
                            "stepAnalysisAutonomousTask",
                            "streamAnalysisAutonomousTask",
                            "pauseAnalysisAutonomousTask",
                            "resumeAnalysisAutonomousTask",
                            "stopAnalysisAutonomousTask",
                            "undoAnalysisAutonomousStep",
                            "applyAnalysisAutonomousDraft",
                            "getAnalysisProactiveInsights",
                            "generateAnalysisProactiveInsights",
                            "cancelAnalysisPlan",
                        }:
                            assert resp.status_code == 404, resp.text
                            assert resp.json()["code"] == ErrorCode.NOT_FOUND.value
                        # 断言 A：任何响应体中绝不可出现租户 B 的任何哨兵或对象编号
                        for canary in canaries:
                            assert canary not in body_text, (
                                f"跨租户泄露！路由 {method} {path_tpl} ({op_id}) 返回体包含租户 B 哨兵 {canary!r}"
                            )

                        # 断言 B：所有带租户 B 对象 ID 的路由绝不可返回 2xx；仅允许 NOT_FOUND / PERMISSION_DENIED
                        if has_object_id_param:
                            assert resp.status_code not in range(200, 300), (
                                f"跨租户越权！路由 {method} {concrete_path} ({op_id}) "
                                f"以租户 A 访问租户 B 对象却返回 {resp.status_code}: {body_text[:200]}"
                            )
                            if resp.status_code in (403, 404):
                                err_code = resp.json().get("code")
                                assert err_code in {
                                    ErrorCode.NOT_FOUND.value,
                                    ErrorCode.PERMISSION_DENIED.value,
                                }, f"路由 {op_id} 返回异常错误码：{err_code}"
                        elif method == "GET":
                            # 无参租户集合只读路由应正常返回 200（仅含租户 A 自身数据，不含任何租户 B 哨兵）
                            assert resp.status_code == 200, (
                                f"租户 A 正常集合读接口 {method} {path_tpl} ({op_id}) "
                                f"返回 {resp.status_code}: {body_text[:200]}"
                            )
                finally:
                    root_logger.removeHandler(log_handler)

                # 断言 C：100% 路由覆盖（零遗漏）
                assert scanned_ops == {op_id for _, _, op_id in tenant_routes}

                # 断言 D：扫描期间后端日志中零租户 B 业务内容哨兵（不检测 URL 路径中原本传入的 UUID，只检查业务内容）
                all_logs = "\n".join(log_handler.messages)
                for content_canary in (
                    canary_dept,
                    canary_group,
                    canary_ann,
                    canary_dict,
                    canary_conv,
                    canary_role,
                    canary_tpl,
                    canary_ds,
                    canary_dataset,
                    canary_comment,
                    canary_rule_set,
                    canary_subflow,
                    canary_dashboard,
                    canary_report,
                ):
                    assert content_canary not in all_logs, f"后端日志泄露租户 B 业务内容：{content_canary}"

                # 断言 E：扫描结束后切回租户 B 复核全部哨兵对象完好无损（零跨租户篡改或删除）
                tb_token2 = _login_into_tenant(
                    client,
                    username=tenant_b.initial_admin_username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=str(tenant_b.tenant_id),
                )
                tb_headers2 = _auth_headers(tb_token2)
                preserved = client.get(datasets_url, headers=tb_headers2).json()["items"]
                assert len(preserved) == 2
                assert {(item["id"], item["name"], item["version"]) for item in preserved} == {
                    (tb_dataset_id, canary_dataset, 1),
                    (tb_file_ds_id, canary_file_ds, 1),
                }

                assert (
                    client.get(f"/api/v1/tenant/roles/{tb_role_id}", headers=tb_headers2).json()["name"] == canary_role
                )
                assert (
                    client.get(f"/api/v1/tenant/groups/{tb_group_id}", headers=tb_headers2).json()["name"]
                    == canary_group
                )
                assert (
                    client.get(f"/api/v1/tenant/announcements/{tb_ann_id}", headers=tb_headers2).json()["title"]
                    == canary_ann
                )
                assert (
                    client.get(f"/api/v1/tenant/ai/conversations/{tb_conv_id}", headers=tb_headers2).json()[
                        "conversation_id"
                    ]
                    == tb_conv_id
                )
                assert (
                    client.get(f"/api/v1/tenant/grants/templates/{tb_tpl_id}", headers=tb_headers2).json()["name"]
                    == canary_tpl
                )
                assert (
                    client.get(f"/api/v1/tenant/data-sources/{tb_ds_id}", headers=tb_headers2).json()["name"]
                    == canary_ds
                )
                # 核验租户 B 真实待确认分析方案在租户 A 跨租户探测后仍保持 pending，且原会话可正常取消
                tb_engine = create_engine(
                    make_url(platform_url).set(database=tenant_b.database_name), poolclass=NullPool
                )
                try:
                    with tb_engine.connect() as conn:
                        plan_state_row = conn.execute(
                            text("SELECT state, decided_at FROM analysis_plan_confirmations WHERE id = :pid"),
                            {"pid": tb_plan_id},
                        ).one()
                    assert plan_state_row.state == "pending"
                    assert plan_state_row.decided_at is None
                finally:
                    tb_engine.dispose()
                tb_cancel = client.post(
                    f"/api/v1/tenant/ai/analysis/conversations/{tb_analysis_conv_id}/plans/{tb_plan_id}/cancel",
                    headers=tb_headers,
                )
                assert tb_cancel.status_code == 200, tb_cancel.text
                assert tb_cancel.json() == {"plan_id": tb_plan_id, "state": "cancelled"}
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))
