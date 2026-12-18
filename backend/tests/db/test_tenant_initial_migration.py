"""租户库首个业务迁移与约束测试（真实 PostgreSQL 18）。"""

from collections.abc import Iterator
from datetime import UTC, datetime
from types import TracebackType
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import URL
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

import tests.conftest as conftest_mod
from app.db.platform.base import PlatformBase
from app.db.tenant.base import TenantBase
from app.db.tenant.departments import Department
from app.db.tenant.employees import Employee, EmployeeType
from app.db.tenant.meta import TenantMeta
from app.db.tenant.models import load_tenant_models
from app.db.tenant.outbox import TenantOutbox
from tests.architecture.import_rules import collect_imports, cross_db_import_violations
from tests.conftest import ALEMBIC_INI, BACKEND_DIR, temporary_tenant_database


def _constraint_name(exc_info: pytest.ExceptionInfo[IntegrityError]) -> str | None:
    orig = exc_info.value.orig
    diag = getattr(orig, "diag", None)
    return getattr(diag, "constraint_name", None)


@pytest.fixture(scope="module")
def tenant_engine_url(platform_admin_url: str) -> Iterator[str]:
    with temporary_tenant_database(platform_admin_url, use_template=False) as (_db_name, db_url):
        yield db_url


@pytest.fixture
def tenant_session(tenant_engine_url: str) -> Iterator[Session]:
    engine = create_engine(tenant_engine_url, poolclass=NullPool)
    try:
        with Session(engine) as session:
            yield session
            session.rollback()
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM tenant_outbox"))
            conn.execute(text("DELETE FROM employees"))
            conn.execute(text("DELETE FROM departments"))
            conn.execute(text("DELETE FROM tenant_meta"))
    finally:
        engine.dispose()


def test_tenant_migration_has_single_head_and_no_drift(tenant_engine_url: str) -> None:
    cfg = Config(str(ALEMBIC_INI), ini_section="tenant")
    heads = ScriptDirectory.from_config(cfg).get_heads()
    assert len(heads) == 1

    engine = create_engine(tenant_engine_url, poolclass=NullPool)
    try:
        with engine.connect() as conn:
            cfg.attributes["connection"] = conn
            command.check(cfg)
    finally:
        engine.dispose()


def test_platform_and_tenant_models_are_strictly_isolated() -> None:
    loaded = set(load_tenant_models())
    assert {
        "app.db.tenant.meta",
        "app.db.tenant.employees",
        "app.db.tenant.outbox",
        "app.db.tenant.departments",
        "app.db.tenant.rbac",
        "app.db.tenant.audit",
        "app.db.tenant.exports",
        "app.db.tenant.config",
        "app.db.tenant.dictionaries",
        "app.db.tenant.notification_preferences",
        "app.db.tenant.service_accounts",
        "app.db.tenant.access_reviews",
        "app.db.tenant.ai",
        "app.db.tenant.data_sources",
        "app.db.tenant.analysis",
    } <= loaded

    assert set(TenantBase.metadata.tables) == {
        "tenant_meta",
        "analysis_projects",
        "analysis_project_members",
        "analysis_dataset_policies",
        "analysis_file_batches",
        "analysis_exports",
        "analysis_datasets",
        "analysis_canvases",
        "analysis_drafts",
        "analysis_runs",
        "analysis_proposals",
        "analysis_plan_confirmations",
        "analysis_conversation_contexts",
        "analysis_canvas_datasets",
        "analysis_node_comments",
        "analysis_canvas_versions",
        "analysis_rule_sets",
        "analysis_rule_versions",
        "analysis_subflows",
        "analysis_derived_snapshots",
        "analysis_dashboards",
        "analysis_reports",
        "analysis_report_templates",
        "analysis_report_brand_settings",
        "analysis_report_snapshots",
        "analysis_node_cache",
        "analysis_schedules",
        "analysis_schedule_runs",
        "analysis_autonomous_tasks",
        "analysis_autonomous_steps",
        "analysis_autonomous_usage_entries",
        "analysis_model_access_records",
        "analysis_collab_presence",
        "analysis_canvas_crdt_docs",
        "analysis_canvas_crdt_updates",
        "analysis_canvas_ws_tickets",
        "analysis_deliverable_reviews",
        "analysis_asset_shares",
        "analysis_share_links",
        "analysis_share_link_access_logs",
        "employees",
        "employee_departments",
        "departments",
        "department_closure",
        "permission_catalog",
        "roles",
        "role_permissions",
        "role_scope_departments",
        "role_field_policies",
        "role_deny_rules",
        "employee_role_assignments",
        "employee_deny_rules",
        "employee_direct_grants",
        "user_groups",
        "user_group_members",
        "user_group_role_assignments",
        "delegations",
        "delegation_permissions",
        "delegation_departments",
        "sod_rules",
        "permission_templates",
        "permission_template_items",
        "policy_version",
        "tenant_audit_events",
        "export_jobs",
        "export_snapshot_rows",
        "tenant_outbox",
        "tenant_config_overrides",
        "tenant_config_state",
        "dictionary_types",
        "dictionary_items",
        "notification_preferences",
        "notifications",
        "object_grants",
        "announcements",
        "announcement_versions",
        "announcement_version_files",
        "announcement_receipts",
        "stored_files",
        "tenant_storage_usage",
        "multipart_upload_sessions",
        "multipart_upload_parts",
        "service_accounts",
        "service_account_keys",
        "access_review_campaigns",
        "access_review_items",
        "ai_tenant_keys",
        "ai_tenant_scene_routes",
        "ai_tenant_budget_settings",
        "ai_budget_months",
        "ai_budget_reservations",
        "ai_conversations",
        "ai_messages",
        "ai_runs",
        "ai_confirmations",
        "ai_model_calls",
        "tenant_data_sources",
        "tenant_data_source_connectors",
    }
    assert set(TenantBase.metadata.tables).isdisjoint(set(PlatformBase.metadata.tables))

    edges = collect_imports(BACKEND_DIR / "app" / "db", "app.db")
    migration_edges = collect_imports(BACKEND_DIR / "migrations", "migrations")
    assert cross_db_import_violations(edges) == []
    assert cross_db_import_violations(migration_edges) == []


def test_tenant_schema_contains_expected_org_auth_columns(tenant_engine_url: str) -> None:
    engine = create_engine(tenant_engine_url, poolclass=NullPool)
    try:
        inspector = inspect(engine)
        assert set(inspector.get_table_names()) >= {
            "tenant_meta",
            "employees",
            "employee_departments",
            "departments",
            "department_closure",
            "permission_catalog",
            "roles",
            "role_permissions",
            "role_scope_departments",
            "role_field_policies",
            "employee_role_assignments",
            "employee_deny_rules",
            "policy_version",
            "tenant_audit_events",
            "export_jobs",
            "export_snapshot_rows",
            "tenant_outbox",
        }

        meta_cols = {col["name"] for col in inspector.get_columns("tenant_meta")}
        assert meta_cols == {"id", "tenant_id", "tenant_code", "initialized_at"}

        employee_cols = {col["name"] for col in inspector.get_columns("employees")}
        assert employee_cols == {
            "id",
            "account_id",
            "employee_type",
            "employee_no",
            "primary_department_id",
            "display_name",
            "position",
            "phone",
            "dingtalk_user_id",
            "version",
            "created_at",
            "updated_at",
        }

        outbox_cols = {col["name"] for col in inspector.get_columns("tenant_outbox")}
        assert outbox_cols == {
            "id",
            "business_op_id",
            "run_no",
            "task_name",
            "payload",
            "task_meta",
            "not_before",
            "created_at",
            "relayed_at",
            "attempt_count",
            "last_error",
        }
    finally:
        engine.dispose()


def test_tenant_meta_enforces_at_most_one_row(tenant_session: Session) -> None:
    first = TenantMeta(tenant_id=uuid4(), tenant_code="alpha")
    tenant_session.add(first)
    tenant_session.commit()
    tenant_session.refresh(first)
    assert first.id == 1
    assert first.initialized_at is not None

    # 试图插入第二行（默认主键 id=1）必被拒绝
    tenant_session.add(TenantMeta(tenant_id=uuid4(), tenant_code="beta"))
    with pytest.raises(IntegrityError) as exc_pk:
        tenant_session.commit()
    assert _constraint_name(exc_pk) == "pk_tenant_meta"
    tenant_session.rollback()

    # 试图绕过单行限制插入 id=2 必被 CHECK 约束拒绝
    tenant_session.add(TenantMeta(id=2, tenant_id=uuid4(), tenant_code="gamma"))
    with pytest.raises(IntegrityError) as exc_ck:
        tenant_session.commit()
    assert _constraint_name(exc_ck) == "ck_tenant_meta_single_row"
    tenant_session.rollback()


def test_employees_enforces_single_system_user_and_unique_account_id(tenant_session: Session) -> None:
    # 首个内置系统用户（无账号编号）允许写入
    sys_user = Employee(account_id=None, employee_type=EmployeeType.SYSTEM, display_name="系统")
    tenant_session.add(sys_user)
    tenant_session.commit()
    tenant_session.refresh(sys_user)
    assert sys_user.account_id is None
    assert sys_user.employee_type == EmployeeType.SYSTEM
    assert sys_user.created_at is not None
    assert sys_user.updated_at is not None

    # 第二个系统用户必被数据库部分唯一索引拒绝
    tenant_session.add(Employee(account_id=None, employee_type=EmployeeType.SYSTEM, display_name="系统2"))
    with pytest.raises(IntegrityError) as exc_sys:
        tenant_session.commit()
    assert _constraint_name(exc_sys) == "uq_employees_single_system"
    tenant_session.rollback()

    # 系统用户不得绑定账号编号
    tenant_session.add(Employee(account_id=uuid4(), employee_type=EmployeeType.SYSTEM, display_name="非法系统用户"))
    with pytest.raises(IntegrityError) as exc_sys_acct:
        tenant_session.commit()
    assert _constraint_name(exc_sys_acct) == "ck_employees_account_id_matches_type"
    tenant_session.rollback()

    root_dept = Department(name="总公司", parent_id=None)
    tenant_session.add(root_dept)
    tenant_session.commit()

    # 成员必须绑定账号编号
    tenant_session.add(
        Employee(
            account_id=None,
            employee_type=EmployeeType.MEMBER,
            employee_no="E000",
            primary_department_id=root_dept.id,
            display_name="无账号成员",
        )
    )
    with pytest.raises(IntegrityError) as exc_mem_acct:
        tenant_session.commit()
    assert _constraint_name(exc_mem_acct) == "ck_employees_account_id_matches_type"
    tenant_session.rollback()

    # 正常成员允许写入，不同账号编号可多条共存
    account_a = uuid4()
    account_b = uuid4()
    tenant_session.add_all(
        [
            Employee(
                account_id=account_a,
                employee_type=EmployeeType.MEMBER,
                employee_no="E001",
                primary_department_id=root_dept.id,
                display_name="张三",
            ),
            Employee(
                account_id=account_b,
                employee_type=EmployeeType.MEMBER,
                employee_no="E002",
                primary_department_id=root_dept.id,
                display_name="李四",
            ),
        ]
    )
    tenant_session.commit()

    # 同一账号编号第二条必被唯一约束拒绝
    tenant_session.add(
        Employee(
            account_id=account_a,
            employee_type=EmployeeType.MEMBER,
            employee_no="E003",
            primary_department_id=root_dept.id,
            display_name="张三重复",
        )
    )
    with pytest.raises(IntegrityError) as exc_dup_acct:
        tenant_session.commit()
    assert _constraint_name(exc_dup_acct) == "uq_employees_account_id"
    tenant_session.rollback()

    # 非法员工类型必被 CHECK 约束拒绝
    with pytest.raises(IntegrityError) as exc_bad_type:
        tenant_session.execute(
            text(
                "INSERT INTO employees (id, account_id, employee_type, display_name) "
                "VALUES (:id, :account_id, 'admin', '非法类型')"
            ),
            {"id": uuid4(), "account_id": uuid4()},
        )
    assert _constraint_name(exc_bad_type) in {"ck_employees_employee_type", "ck_employees_account_id_matches_type"}
    tenant_session.rollback()


def test_tenant_outbox_enforces_unique_business_op_id_and_has_pending_partial_index(tenant_session: Session) -> None:
    op_id = uuid4()
    row = TenantOutbox(
        business_op_id=op_id,
        task_name="notifications.deliver_announcement",
        payload={"payload_version": 1, "announcement_id": str(uuid4())},
    )
    tenant_session.add(row)
    tenant_session.commit()
    tenant_session.refresh(row)
    assert row.id >= 1
    assert row.attempt_count == 0
    assert row.relayed_at is None
    assert row.last_error is None
    assert row.created_at is not None

    # 重复业务操作编号必被唯一约束拒绝
    tenant_session.add(
        TenantOutbox(
            business_op_id=op_id,
            task_name="notifications.deliver_announcement",
            payload={"payload_version": 1},
        )
    )
    with pytest.raises(IntegrityError) as exc_dup_op:
        tenant_session.commit()
    assert _constraint_name(exc_dup_op) == "uq_tenant_outbox_business_op_run"
    tenant_session.rollback()

    # 负数尝试次数必被 CHECK 约束拒绝
    tenant_session.add(
        TenantOutbox(
            business_op_id=uuid4(),
            task_name="notifications.deliver_announcement",
            payload={"payload_version": 1},
            attempt_count=-1,
        )
    )
    with pytest.raises(IntegrityError) as exc_neg:
        tenant_session.commit()
    assert _constraint_name(exc_neg) == "ck_tenant_outbox_attempt_count_non_negative"
    tenant_session.rollback()

    # 标记已转交可正常更新
    row = tenant_session.get(TenantOutbox, row.id)
    assert row is not None
    row.attempt_count = 1
    row.relayed_at = datetime.now(UTC)
    tenant_session.commit()

    # 验证未转交行部分索引确实存在于 PostgreSQL 系统目录
    index_defs = tenant_session.execute(
        text(
            "SELECT indexname, indexdef FROM pg_indexes "
            "WHERE schemaname = current_schema() AND tablename = 'tenant_outbox'"
        )
    ).all()
    partial_indexes = [
        (name, definition)
        for name, definition in index_defs
        if "WHERE" in definition.upper() and "relayed_at IS NULL" in definition
    ]
    assert len(partial_indexes) == 1, f"未找到未转交行部分索引，现有索引：{index_defs}"
    assert partial_indexes[0][0] == "ix_tenant_outbox_pending"
    assert "(id)" in partial_indexes[0][1]


def test_temporary_tenant_database_creates_migrates_downgrades_and_drops_cleanly(platform_admin_url: str) -> None:
    admin_engine = create_engine(platform_admin_url, poolclass=NullPool)
    created_name = ""
    try:
        with temporary_tenant_database(platform_admin_url, use_template=False) as (db_name, db_url):
            created_name = db_name
            with admin_engine.connect() as conn:
                exists_during = conn.execute(
                    text("SELECT 1 FROM pg_database WHERE datname = :name"),
                    {"name": db_name},
                ).scalar_one_or_none()
            assert exists_during == 1

            temp_engine = create_engine(db_url, poolclass=NullPool)
            try:
                with temp_engine.connect() as temp_conn:
                    assert temp_conn.execute(text("SELECT current_database()")).scalar_one() == db_name
                    cfg = Config(str(ALEMBIC_INI), ini_section="tenant")
                    cfg.attributes["connection"] = temp_conn
                    command.downgrade(cfg, "base")
                    assert set(inspect(temp_conn).get_table_names()) - {"alembic_version"} == set()
                    command.upgrade(cfg, "head")
                    assert set(inspect(temp_conn).get_table_names()) >= {
                        "tenant_meta",
                        "employees",
                        "tenant_outbox",
                    }
            finally:
                temp_engine.dispose()

        with admin_engine.connect() as conn:
            exists_after = conn.execute(
                text("SELECT 1 FROM pg_database WHERE datname = :name"),
                {"name": created_name},
            ).scalar_one_or_none()
        assert exists_after is None
    finally:
        admin_engine.dispose()


def test_temporary_tenant_database_rejects_non_pg18_before_create_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executed_sql: list[str] = []

    class _FakeScalar:
        def scalar_one(self) -> str:
            return "170004"

    class _FakeConn:
        def __enter__(self) -> _FakeConn:
            return self

        def __exit__(
            self,
            _exc_type: type[BaseException] | None,
            _exc: BaseException | None,
            _tb: TracebackType | None,
        ) -> None:
            return None

        def execute(self, statement: object) -> _FakeScalar:
            executed_sql.append(str(statement))
            return _FakeScalar()

    class _FakeEngine:
        def connect(self) -> _FakeConn:
            return _FakeConn()

        def dispose(self) -> None:
            return None

    def _fake_create_engine(_url: URL, **_kwargs: object) -> _FakeEngine:
        return _FakeEngine()

    monkeypatch.setattr(conftest_mod, "create_engine", _fake_create_engine)

    with (
        pytest.raises(RuntimeError, match="PostgreSQL 18"),
        temporary_tenant_database("postgresql+psycopg://postgres:postgres@localhost:5432/postgres"),
    ):
        pass

    assert executed_sql == ["SHOW server_version_num"]
