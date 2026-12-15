"""第四阶段基础迁移、数据库约束、配置声明与通知模板测试（P4-01 / #361，真实 PG18）。"""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from app.auth.tenant_audit import TenantAuditAction
from app.core.config_registry import (
    ANALYSIS_EXTERNAL_SHARE_MAX_TTL_DAYS_KEY,
    ANALYSIS_EXTERNAL_SHARING_MODES_KEY,
    StricterDirection,
    get_config_declaration,
    parse_analysis_external_sharing_modes,
    validate_analysis_external_sharing_modes,
)
from app.core.config_store import (
    ConfigStore,
    compute_effective_value,
    is_locked_for_tenant,
    is_stricter_or_equal,
)
from app.db.platform.plans import (
    DEFAULT_ANALYSIS_HISTORY_RETENTION_DAYS,
    DEFAULT_MAX_ANALYSIS_CONCURRENT_RUNS,
    DEFAULT_MAX_ANALYSIS_PROJECTS,
    DEFAULT_MAX_ANALYSIS_SCHEDULES,
    DEFAULT_MAX_ANALYSIS_SHARE_LINKS,
    Plan,
)
from app.db.tenant.analysis import (
    AnalysisCanvas,
    AnalysisCollabPresence,
    AnalysisDeliverableReview,
    AnalysisDeliverableReviewStatus,
    AnalysisShareLink,
    AnalysisShareLinkAccessLog,
)
from app.db.tenant.departments import Department
from app.db.tenant.employees import Employee, EmployeeType
from app.modules.audit.catalog import TENANT_ACTION_LABELS
from app.notifications.templates import TemplateCode, render_template
from tests.conftest import ALEMBIC_INI, temporary_platform_database, temporary_tenant_database


def _constraint_name(exc_info: pytest.ExceptionInfo[IntegrityError]) -> str | None:
    orig = exc_info.value.orig
    diag = getattr(orig, "diag", None)
    return getattr(diag, "constraint_name", None)


def test_platform_plan_analysis_quotas_migration_roundtrip_and_constraints(platform_admin_url: str) -> None:
    with temporary_platform_database(platform_admin_url, use_template=False) as (_db_name, db_url):
        engine = create_engine(db_url, poolclass=NullPool)
        try:
            with engine.connect() as conn:
                cfg = Config(str(ALEMBIC_INI), ini_section="platform")
                cfg.attributes["connection"] = conn
                command.check(cfg)

                # downgrade -> upgrade 往返并核对零漂移
                command.downgrade(cfg, "ade812340001")
                cols_down = {c["name"] for c in inspect(conn).get_columns("plans")}
                assert "max_analysis_projects" not in cols_down

                command.upgrade(cfg, "head")
                conn.commit()
                command.check(cfg)
                cols_up = {c["name"] for c in inspect(conn).get_columns("plans")}
                assert {
                    "max_analysis_projects",
                    "max_analysis_concurrent_runs",
                    "max_analysis_schedules",
                    "max_analysis_share_links",
                    "analysis_history_retention_days",
                } <= cols_up

            with Session(engine) as session:
                plan = Plan(code="p4_std", name="四期标准套餐")
                session.add(plan)
                session.commit()
                session.refresh(plan)
                assert plan.max_analysis_projects == DEFAULT_MAX_ANALYSIS_PROJECTS
                assert plan.max_analysis_concurrent_runs == DEFAULT_MAX_ANALYSIS_CONCURRENT_RUNS
                assert plan.max_analysis_schedules == DEFAULT_MAX_ANALYSIS_SCHEDULES
                assert plan.max_analysis_share_links == DEFAULT_MAX_ANALYSIS_SHARE_LINKS
                assert plan.analysis_history_retention_days == DEFAULT_ANALYSIS_HISTORY_RETENTION_DAYS

                # 越界约束验证
                bad_plan = Plan(code="p4_bad", name="越界套餐", max_analysis_projects=0)
                session.add(bad_plan)
                with pytest.raises(IntegrityError) as exc_info:
                    session.commit()
                assert _constraint_name(exc_info) == "ck_plans_max_analysis_projects_range"
                session.rollback()

                bad_retention = Plan(code="p4_bad_ret", name="留存越界", analysis_history_retention_days=3)
                session.add(bad_retention)
                with pytest.raises(IntegrityError) as exc_ret:
                    session.commit()
                assert _constraint_name(exc_ret) == "ck_plans_analysis_history_retention_days_range"
                session.rollback()
        finally:
            engine.dispose()


def test_tenant_phase4_migration_roundtrip_and_db_invariants(platform_admin_url: str) -> None:
    with temporary_tenant_database(platform_admin_url, use_template=False) as (_db_name, db_url):
        engine = create_engine(db_url, poolclass=NullPool)
        try:
            with engine.connect() as conn:
                cfg = Config(str(ALEMBIC_INI), ini_section="tenant")
                cfg.attributes["connection"] = conn
                command.check(cfg)

                # 往返降级至 ade912340017 再升级至 head 并校验零漂移
                command.downgrade(cfg, "ade912340017")
                tables_down = set(inspect(conn).get_table_names())
                assert "analysis_share_links" not in tables_down
                assert "analysis_collab_presence" not in tables_down

                command.upgrade(cfg, "head")
                conn.commit()
                command.check(cfg)
                tables_up = set(inspect(conn).get_table_names())
                assert {
                    "analysis_collab_presence",
                    "analysis_deliverable_reviews",
                    "analysis_share_links",
                    "analysis_share_link_access_logs",
                } <= tables_up

            with Session(engine) as session:
                dept = Department(name="市场分析部", parent_id=None)
                session.add(dept)
                session.flush()
                emp_a = Employee(
                    account_id=uuid4(),
                    employee_type=EmployeeType.MEMBER,
                    employee_no="P4001",
                    primary_department_id=dept.id,
                    display_name="甲分析师",
                )
                emp_b = Employee(
                    account_id=uuid4(),
                    employee_type=EmployeeType.MEMBER,
                    employee_no="P4002",
                    primary_department_id=dept.id,
                    display_name="乙复核员",
                )
                session.add_all([emp_a, emp_b])
                session.flush()
                canvas = AnalysisCanvas(
                    name="四期测试画布",
                    created_by=emp_a.id,
                    definition={"schema_version": 2, "nodes": [], "edges": []},
                    is_recipe=False,
                    parameters=[],
                    confirmations={},
                    python_provenance={},
                )
                session.add(canvas)
                session.commit()

                now = datetime.now(UTC)

                # 1. 节点软锁互斥部分唯一索引：两人同时锁同一节点被数据库拒绝
                p1 = AnalysisCollabPresence(
                    canvas_id=canvas.id,
                    account_id=emp_a.account_id,
                    employee_id=emp_a.id,
                    locked_node_id="n1",
                    lock_acquired_at=now,
                    base_version=1,
                    expires_at=now + timedelta(minutes=2),
                )
                p2 = AnalysisCollabPresence(
                    canvas_id=canvas.id,
                    account_id=emp_b.account_id,
                    employee_id=emp_b.id,
                    locked_node_id="n1",
                    lock_acquired_at=now,
                    base_version=1,
                    expires_at=now + timedelta(minutes=2),
                )
                session.add(p1)
                session.commit()
                session.add(p2)
                with pytest.raises(IntegrityError) as exc_lock:
                    session.commit()
                assert _constraint_name(exc_lock) == "uq_analysis_collab_presence_canvas_lock"
                session.rollback()

                # 2. 成果审核防自审与单目标单一 pending 约束
                rev = AnalysisDeliverableReview(
                    target_kind="canvas",
                    target_id=canvas.id,
                    target_version=1,
                    title="Q4 市场分析评审",
                    status=AnalysisDeliverableReviewStatus.PENDING.value,
                    requester_account_id=emp_a.account_id,
                    requester_employee_id=emp_a.id,
                )
                session.add(rev)
                session.commit()

                dup_pending = AnalysisDeliverableReview(
                    target_kind="canvas",
                    target_id=canvas.id,
                    target_version=1,
                    title="重复待审工单",
                    status=AnalysisDeliverableReviewStatus.PENDING.value,
                    requester_account_id=emp_b.account_id,
                    requester_employee_id=emp_b.id,
                )
                session.add(dup_pending)
                with pytest.raises(IntegrityError) as exc_dup_rev:
                    session.commit()
                assert _constraint_name(exc_dup_rev) == "uq_analysis_deliverable_reviews_pending_target"
                session.rollback()

                # 试图指派本人为审核人 -> 数据库 CHECK 拒绝
                bad_self_rev = AnalysisDeliverableReview(
                    target_kind="report",
                    target_id=uuid4(),
                    target_version=1,
                    title="自审指派反例",
                    status=AnalysisDeliverableReviewStatus.PENDING.value,
                    requester_account_id=emp_a.account_id,
                    requester_employee_id=emp_a.id,
                    reviewer_employee_id=emp_a.id,
                )
                session.add(bad_self_rev)
                with pytest.raises(IntegrityError) as exc_self_rev:
                    session.commit()
                assert _constraint_name(exc_self_rev) == "ck_analysis_deliverable_reviews_no_self_reviewer"
                session.rollback()

                # 试图自审批准 -> 数据库 CHECK 拒绝
                with pytest.raises(IntegrityError) as exc_self:
                    session.execute(
                        text(
                            "UPDATE analysis_deliverable_reviews "
                            "SET status = 'approved', decided_by_employee_id = :emp_id, decided_at = now() "
                            "WHERE id = :rev_id"
                        ),
                        {"emp_id": emp_a.id, "rev_id": rev.id},
                    )
                assert _constraint_name(exc_self) == "ck_analysis_deliverable_reviews_no_self_decision"
                session.rollback()

                # 3. 外链 token_hash SHA-256 约束与 allow_embed / frame_ancestors 一致性
                bad_embed = AnalysisShareLink(
                    target_kind="dashboard",
                    target_id=uuid4(),
                    target_version=1,
                    title="缺失嵌入来源的外链",
                    token_hash="a" * 64,
                    token_prefix="shr_1234",
                    allow_embed=True,
                    frame_ancestors=[],
                    expires_at=now + timedelta(days=7),
                    creator_account_id=emp_a.account_id,
                    creator_employee_id=emp_a.id,
                )
                session.add(bad_embed)
                with pytest.raises(IntegrityError) as exc_embed:
                    session.commit()
                assert _constraint_name(exc_embed) == "ck_analysis_share_links_embed_frame_ancestors_consistent"
                session.rollback()

                valid_link = AnalysisShareLink(
                    target_kind="report_snapshot",
                    target_id=uuid4(),
                    target_version=1,
                    title="静态市场月报外链",
                    token_hash="b" * 64,
                    token_prefix="shr_abcd",
                    allow_embed=False,
                    frame_ancestors=[],
                    max_views=100,
                    expires_at=now + timedelta(days=7),
                    creator_account_id=emp_a.account_id,
                    creator_employee_id=emp_a.id,
                )
                session.add(valid_link)
                session.commit()

                # 外链访问拒绝台账必须填写 denied_reason
                bad_log = AnalysisShareLinkAccessLog(
                    share_link_id=valid_link.id,
                    outcome="denied",
                    denied_reason=None,
                )
                session.add(bad_log)
                with pytest.raises(IntegrityError) as exc_log:
                    session.commit()
                assert _constraint_name(exc_log) == "ck_analysis_share_link_access_logs_denied_reason_consistent"
                session.rollback()

                # 有访问日志的外链不可被物理删除（ON DELETE RESTRICT 保护 Q47 审计台账）
                good_log = AnalysisShareLinkAccessLog(
                    share_link_id=valid_link.id,
                    outcome="allowed",
                    denied_reason=None,
                )
                session.add(good_log)
                session.commit()
                session.delete(valid_link)
                with pytest.raises(IntegrityError):
                    session.commit()
                session.rollback()
        finally:
            engine.dispose()


def test_phase4_config_registry_audit_catalog_and_notification_templates() -> None:
    decl_modes = get_config_declaration(ANALYSIS_EXTERNAL_SHARING_MODES_KEY)
    assert decl_modes.default == "link,embed"
    assert decl_modes.allow_tenant_override is True
    assert decl_modes.stricter_direction is StricterDirection.SUBSET
    assert validate_analysis_external_sharing_modes("none") is None
    assert validate_analysis_external_sharing_modes("link") is None
    assert validate_analysis_external_sharing_modes("link,embed") is None
    # 禁止 none 与开启模式并存，禁止单独开启 embed
    assert validate_analysis_external_sharing_modes("none,link") is not None
    assert validate_analysis_external_sharing_modes("none,link,embed") is not None
    assert validate_analysis_external_sharing_modes("embed") is not None
    assert validate_analysis_external_sharing_modes("public") is not None
    assert parse_analysis_external_sharing_modes("none") == frozenset()
    assert parse_analysis_external_sharing_modes("link") == frozenset({"link"})
    assert parse_analysis_external_sharing_modes("link,embed") == frozenset({"link", "embed"})
    assert parse_analysis_external_sharing_modes("invalid") == frozenset()

    # 单向收紧矩阵：租户显式关闭（none）对任意平台值均合法且永不 fail-open
    assert is_stricter_or_equal(
        StricterDirection.SUBSET,
        platform_value="link,embed",
        override_value="none",
        key=ANALYSIS_EXTERNAL_SHARING_MODES_KEY,
    )
    assert is_stricter_or_equal(
        StricterDirection.SUBSET,
        platform_value="link",
        override_value="none",
        key=ANALYSIS_EXTERNAL_SHARING_MODES_KEY,
    )
    assert is_stricter_or_equal(
        StricterDirection.SUBSET,
        platform_value="link,embed",
        override_value="link,embed",
        key=ANALYSIS_EXTERNAL_SHARING_MODES_KEY,
    )
    assert not is_stricter_or_equal(
        StricterDirection.SUBSET,
        platform_value="none",
        override_value="link",
        key=ANALYSIS_EXTERNAL_SHARING_MODES_KEY,
    )
    assert not is_stricter_or_equal(
        StricterDirection.SUBSET,
        platform_value="link",
        override_value="link,embed",
        key=ANALYSIS_EXTERNAL_SHARING_MODES_KEY,
    )

    # 生效值严格向关闭方向截断（核心防 fail-open 回归）：
    # 1. 租户未覆盖（None）一律默认关闭（none）
    assert compute_effective_value(decl_modes, platform_value="link,embed", override_value=None) == ("none", False)
    # 2. 租户显式设为 none，即使平台设为 link,embed 或 link，生效值仍保持 none
    assert compute_effective_value(decl_modes, platform_value="link,embed", override_value="none") == ("none", True)
    assert compute_effective_value(decl_modes, platform_value="link", override_value="none") == ("none", True)
    # 3. 租户显式设为 link,embed，平台收紧为 link 时截断为 link；平台收紧为 none 时强制关闭
    assert compute_effective_value(decl_modes, platform_value="link", override_value="link,embed") == ("link", False)
    assert compute_effective_value(decl_modes, platform_value="none", override_value="link,embed") == ("none", False)
    assert is_locked_for_tenant(decl_modes, platform_value="none") is True
    assert is_locked_for_tenant(decl_modes, platform_value="link,embed") is False

    # 未配置租户覆盖时，消费方读取 get_tenant_override_value 得 None、get_tenant_value 得 none（双路径均默认关闭）
    store = ConfigStore.create_defaults_store()
    tenant_id = uuid4()
    assert store.get_tenant_override_value(ANALYSIS_EXTERNAL_SHARING_MODES_KEY, tenant_id) is None
    assert store.get_tenant_value(ANALYSIS_EXTERNAL_SHARING_MODES_KEY, tenant_id) == "none"

    decl_ttl = get_config_declaration(ANALYSIS_EXTERNAL_SHARE_MAX_TTL_DAYS_KEY)
    assert decl_ttl.default == 30
    assert decl_ttl.stricter_direction is StricterDirection.LOWER

    for action in (
        TenantAuditAction.ANALYSIS_CANVAS_MERGE,
        TenantAuditAction.ANALYSIS_DELIVERABLE_REVIEW,
        TenantAuditAction.ANALYSIS_SHARE_LINK_CREATE,
        TenantAuditAction.ANALYSIS_SHARE_LINK_REVOKE,
        TenantAuditAction.ANALYSIS_SHARE_LINK_ACCESS,
    ):
        assert TENANT_ACTION_LABELS[action].strip()

    _, m_title, m_body = render_template(
        TemplateCode.ANALYSIS_COMMENT_MENTION,
        {"actor_name": "张三", "canvas_name": "华东市场分析", "node_id": "agg1", "excerpt": "@李四 请核对均价"},
    )
    assert "华东市场分析" in m_title
    assert "@李四" in m_body

    _, p_title, p_body = render_template(
        TemplateCode.ANALYSIS_DELIVERABLE_REVIEW_PENDING,
        {"requester_name": "张三", "target_kind_label": "静态报告", "target_title": "Q4 月报", "target_version": 2},
    )
    assert "Q4 月报" in p_title
    assert "v2" in p_body

    _, d_title, d_body = render_template(
        TemplateCode.ANALYSIS_DELIVERABLE_REVIEW_DECIDED,
        {"decider_name": "李四", "target_kind_label": "仪表盘", "target_title": "门店看板", "outcome_label": "已批准"},
    )
    assert "已批准" in d_title
    assert "李四" in d_body
