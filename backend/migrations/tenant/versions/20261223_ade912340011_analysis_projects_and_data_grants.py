"""分析项目、项目成员、五级数据集授权策略表及存量外部表等效范围迁移（P1-04 / #311）。"""

import json
from uuid import uuid4

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "ade912340011"
down_revision = "ade912340010"
branch_labels = None
depends_on = None


def _migrate_existing_external_datasets(conn: sa.Connection) -> None:
    """将存量旧部门域非涉人外表按等效部门范围迁入五级策略表；存在歧义时阻断为待人工核对，严禁自动放宽。"""
    sources = {
        row[0]: {"status": row[1], "allowed_tables": row[2] or []}
        for row in conn.execute(sa.text("SELECT id, status, allowed_tables FROM tenant_data_sources")).all()
    }
    dept_ids = {row[0] for row in conn.execute(sa.text("SELECT id FROM departments")).all()}
    emp_ids = {row[0] for row in conn.execute(sa.text("SELECT id FROM employees")).all()}

    grants_by_dataset: dict[object, list[tuple[str, object, bool, str, object]]] = {}
    for row in conn.execute(
        sa.text(
            "SELECT object_id, grantee_type, grantee_id, include_descendants, access_level, granted_by_employee_id "
            "FROM object_grants WHERE object_type = 'analysis_dataset'"
        )
    ).all():
        grants_by_dataset.setdefault(row[0], []).append((row[1], row[2], bool(row[3]), row[4], row[5]))

    datasets = conn.execute(sa.text("SELECT id, owner_employee_id, source_id, definition FROM analysis_datasets")).all()
    migrated_or_blocked = 0

    for dataset_id, owner_emp_id, source_id, raw_def in datasets:
        if not isinstance(raw_def, dict):
            snapshot = {"migration_reasons": ["definition_invalid_or_legacy_unknown"]}
            conn.execute(
                sa.text(
                    "UPDATE analysis_datasets "
                    "SET scope_migration_status = 'pending_manual_review', "
                    "legacy_scope_snapshot = CAST(:snap AS jsonb), "
                    "version = version + 1 "
                    "WHERE id = :id"
                ),
                {"id": dataset_id, "snap": json.dumps(snapshot, ensure_ascii=False)},
            )
            migrated_or_blocked += 1
            continue

        kind = raw_def.get("kind")
        if kind in ("employees", "departments"):
            continue

        ext = raw_def.get("external") if kind == "external" else None
        if not isinstance(ext, dict):
            snapshot = {"migration_reasons": ["definition_invalid_or_legacy_unknown"]}
            conn.execute(
                sa.text(
                    "UPDATE analysis_datasets "
                    "SET scope_migration_status = 'pending_manual_review', "
                    "legacy_scope_snapshot = CAST(:snap AS jsonb), "
                    "version = version + 1 "
                    "WHERE id = :id"
                ),
                {"id": dataset_id, "snap": json.dumps(snapshot, ensure_ascii=False)},
            )
            migrated_or_blocked += 1
            continue

        person_related = bool(ext.get("person_related", True))
        if person_related:
            # 涉人工号外表维持原有工号主部门与小样本保护语义。
            continue

        dept_col = ext.get("department_id_column")
        table_name = ext.get("table")
        ext_source_id = ext.get("source_id")
        ds_grants = grants_by_dataset.get(dataset_id, [])

        reasons: list[str] = []
        if not isinstance(dept_col, str) or not dept_col.strip():
            reasons.append("missing_department_id_column")
        src = sources.get(source_id) if source_id is not None else None
        if src is None or str(source_id) != str(ext_source_id):
            reasons.append("missing_or_mismatched_data_source")
        else:
            if src["status"] != "enabled":
                reasons.append("data_source_disabled")
            if table_name not in src["allowed_tables"]:
                reasons.append("table_not_in_source_whitelist")

        dangling = any(
            (gt == "department" and gid not in dept_ids) or (gt == "employee" and gid not in emp_ids)
            for gt, gid, _inc, _lvl, _by in ds_grants
        )
        if dangling:
            reasons.append("dangling_grant_grantee")

        if reasons:
            snapshot = {
                "kind": "external",
                "department_id_column": dept_col,
                "migration_reasons": reasons,
            }
            conn.execute(
                sa.text(
                    "UPDATE analysis_datasets "
                    "SET scope_migration_status = 'pending_manual_review', "
                    "legacy_scope_snapshot = CAST(:snap AS jsonb), "
                    "version = version + 1 "
                    "WHERE id = :id"
                ),
                {"id": dataset_id, "snap": json.dumps(snapshot, ensure_ascii=False)},
            )
            migrated_or_blocked += 1
            continue

        snapshot = {
            "kind": "external",
            "department_id_column": dept_col,
            "migrated_row_scope_mode": "department_domain",
        }
        conn.execute(
            sa.text(
                "UPDATE analysis_datasets "
                "SET scope_migration_status = 'migrated_equivalent', "
                "legacy_scope_snapshot = CAST(:snap AS jsonb), "
                "version = version + 1 "
                "WHERE id = :id"
            ),
            {"id": dataset_id, "snap": json.dumps(snapshot, ensure_ascii=False)},
        )
        migrated_or_blocked += 1

        # 按原有 object_grants 生成等效 department_domain 策略，严禁自动放宽为 all_rows。
        inserted_owner = False
        for gt, gid, inc_desc, lvl, granted_by in ds_grants:
            if gt == "employee" and gid == owner_emp_id:
                inserted_owner = True
            ops = ["read", "run", "edit"] if lvl == "edit" else ["read", "run"]
            conn.execute(
                sa.text(
                    "INSERT INTO analysis_dataset_policies ("
                    "id, dataset_id, project_id, grantee_type, grantee_id, include_descendants, "
                    "effect, row_scope_mode, row_scope_config, field_policies, allowed_operations, "
                    "model_access_level, granted_by_employee_id"
                    ") VALUES ("
                    ":id, :dataset_id, NULL, :grantee_type, :grantee_id, :include_descendants, "
                    "'allow', 'department_domain', CAST(:row_cfg AS jsonb), '{}'::jsonb, CAST(:ops AS jsonb), "
                    "'schema', :granted_by"
                    ")"
                ),
                {
                    "id": uuid4(),
                    "dataset_id": dataset_id,
                    "grantee_type": gt,
                    "grantee_id": gid,
                    "include_descendants": inc_desc if gt == "department" else False,
                    "row_cfg": json.dumps({"column": dept_col}, ensure_ascii=False),
                    "ops": json.dumps(ops, ensure_ascii=False),
                    "granted_by": granted_by if granted_by in emp_ids else owner_emp_id,
                },
            )

        if not inserted_owner and owner_emp_id in emp_ids:
            conn.execute(
                sa.text(
                    "INSERT INTO analysis_dataset_policies ("
                    "id, dataset_id, project_id, grantee_type, grantee_id, include_descendants, "
                    "effect, row_scope_mode, row_scope_config, field_policies, allowed_operations, "
                    "model_access_level, granted_by_employee_id"
                    ") VALUES ("
                    ":id, :dataset_id, NULL, 'employee', :owner_id, false, "
                    "'allow', 'department_domain', CAST(:row_cfg AS jsonb), '{}'::jsonb, "
                    '\'["read", "run", "edit"]\'::jsonb, \'schema\', :owner_id'
                    ")"
                ),
                {
                    "id": uuid4(),
                    "dataset_id": dataset_id,
                    "owner_id": owner_emp_id,
                    "row_cfg": json.dumps({"column": dept_col}, ensure_ascii=False),
                },
            )

    # 发生存量外部表策略转换或歧义阻断时确定性推进租户策略版本号，使升级前旧分析凭据与授权缓存必然失效。
    if migrated_or_blocked > 0:
        conn.execute(sa.text("UPDATE policy_version SET version = version + 1, updated_at = now() WHERE id = 1"))


def upgrade() -> None:
    op.create_table(
        "analysis_projects",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("name", sa.String(80), nullable=False),
        sa.Column("description", sa.String(255), nullable=True),
        sa.Column(
            "owner_employee_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("employees.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("status", sa.String(16), nullable=False, server_default=sa.text("'active'")),
        sa.Column("version", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("btrim(name) <> '' AND char_length(name) <= 80", name="ck_analysis_projects_name_not_blank"),
        sa.CheckConstraint("status IN ('active', 'archived')", name="ck_analysis_projects_status"),
        sa.CheckConstraint("version >= 1", name="ck_analysis_projects_version_positive"),
    )
    op.create_index("ix_analysis_projects_owner", "analysis_projects", ["owner_employee_id"])
    op.create_index("ix_analysis_projects_status", "analysis_projects", ["status"])

    op.create_table(
        "analysis_project_members",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column(
            "project_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("analysis_projects.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("grantee_type", sa.String(16), nullable=False),
        sa.Column("grantee_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("include_descendants", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("role", sa.String(16), nullable=False),
        sa.Column(
            "granted_by_employee_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("employees.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("granted_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("project_id", "grantee_type", "grantee_id", name="uq_analysis_project_members_grantee"),
        sa.CheckConstraint(
            "grantee_type IN ('employee', 'department')", name="ck_analysis_project_members_grantee_type"
        ),
        sa.CheckConstraint(
            "grantee_type = 'department' OR include_descendants = false",
            name="ck_analysis_project_members_include_descendants_only_department",
        ),
        sa.CheckConstraint("role IN ('owner', 'editor', 'analyst', 'viewer')", name="ck_analysis_project_members_role"),
    )
    op.create_index("ix_analysis_project_members_project", "analysis_project_members", ["project_id"])
    op.create_index("ix_analysis_project_members_grantee", "analysis_project_members", ["grantee_type", "grantee_id"])

    op.create_table(
        "analysis_dataset_policies",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column(
            "dataset_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("analysis_datasets.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "project_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("analysis_projects.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column("grantee_type", sa.String(16), nullable=False),
        sa.Column("grantee_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("include_descendants", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("effect", sa.String(16), nullable=False, server_default=sa.text("'allow'")),
        sa.Column("row_scope_mode", sa.String(32), nullable=False, server_default=sa.text("'none'")),
        sa.Column("row_scope_config", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("field_policies", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("allowed_operations", JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("model_access_level", sa.String(16), nullable=False, server_default=sa.text("'none'")),
        sa.Column(
            "granted_by_employee_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("employees.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("granted_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint(
            "dataset_id",
            "project_id",
            "grantee_type",
            "grantee_id",
            "effect",
            name="uq_analysis_dataset_policies_scope_grantee_effect",
            postgresql_nulls_not_distinct=True,
        ),
        sa.CheckConstraint(
            "grantee_type IN ('employee', 'department')", name="ck_analysis_dataset_policies_grantee_type"
        ),
        sa.CheckConstraint(
            "grantee_type = 'department' OR include_descendants = false",
            name="ck_analysis_dataset_policies_include_descendants_only_department",
        ),
        sa.CheckConstraint("effect IN ('allow', 'deny')", name="ck_analysis_dataset_policies_effect"),
        sa.CheckConstraint(
            "row_scope_mode IN ('all_rows', 'business_key', 'department_domain', 'none')",
            name="ck_analysis_dataset_policies_row_scope_mode",
        ),
        sa.CheckConstraint(
            "model_access_level IN ('none', 'schema', 'summary', 'sample', 'detail')",
            name="ck_analysis_dataset_policies_model_access_level",
        ),
    )
    op.create_index("ix_analysis_dataset_policies_dataset", "analysis_dataset_policies", ["dataset_id"])
    op.create_index("ix_analysis_dataset_policies_project", "analysis_dataset_policies", ["project_id"])
    op.create_index("ix_analysis_dataset_policies_grantee", "analysis_dataset_policies", ["grantee_type", "grantee_id"])

    op.add_column(
        "analysis_datasets",
        sa.Column(
            "project_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("analysis_projects.id", ondelete="RESTRICT"),
            nullable=True,
        ),
    )
    op.add_column(
        "analysis_datasets",
        sa.Column(
            "scope_migration_status",
            sa.String(32),
            nullable=False,
            server_default=sa.text("'not_applicable'"),
        ),
    )
    op.add_column("analysis_datasets", sa.Column("legacy_scope_snapshot", JSONB(), nullable=True))
    op.create_check_constraint(
        "ck_analysis_datasets_scope_migration_status",
        "analysis_datasets",
        "scope_migration_status IN ('not_applicable', 'migrated_equivalent', 'pending_manual_review')",
    )
    op.create_index("ix_analysis_datasets_project_id", "analysis_datasets", ["project_id"])

    op.add_column(
        "analysis_canvases",
        sa.Column(
            "project_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("analysis_projects.id", ondelete="RESTRICT"),
            nullable=True,
        ),
    )
    op.create_index("ix_analysis_canvases_project_id", "analysis_canvases", ["project_id"])

    _migrate_existing_external_datasets(op.get_bind())


def downgrade() -> None:
    op.drop_index("ix_analysis_canvases_project_id", table_name="analysis_canvases")
    op.drop_column("analysis_canvases", "project_id")

    op.drop_index("ix_analysis_datasets_project_id", table_name="analysis_datasets")
    op.drop_constraint("ck_analysis_datasets_scope_migration_status", "analysis_datasets", type_="check")
    op.drop_column("analysis_datasets", "legacy_scope_snapshot")
    op.drop_column("analysis_datasets", "scope_migration_status")
    op.drop_column("analysis_datasets", "project_id")

    op.drop_table("analysis_dataset_policies")
    op.drop_table("analysis_project_members")
    op.drop_table("analysis_projects")
