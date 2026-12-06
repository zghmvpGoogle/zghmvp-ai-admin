"""s3b_groups_grants_delegations_sod_templates

Revision ID: f6a7b8c9d0e1
Revises: d4e5f6a7b8c9
Create Date: 2026-12-05 21:30:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "f6a7b8c9d0e1"
down_revision: str | Sequence[str] | None = "d4e5f6a7b8c9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade tenant schema: user groups, direct grants, role deny rules, delegations, SoD, templates, archive exports."""
    # 1. 用户组三表
    op.create_table(
        "user_groups",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("code", sa.String(length=32), nullable=False),
        sa.Column("name", sa.String(length=64), nullable=False),
        sa.Column("description", sa.String(length=200), nullable=True),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("created_by_employee_id", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("code ~ '^[a-z][a-z0-9_]{1,31}$'", name=op.f("ck_user_groups_code_format")),
        sa.CheckConstraint(
            "btrim(name) <> '' AND char_length(name) <= 64",
            name=op.f("ck_user_groups_name_not_blank"),
        ),
        sa.CheckConstraint(
            "description IS NULL OR char_length(description) <= 200",
            name=op.f("ck_user_groups_description_length"),
        ),
        sa.CheckConstraint("version >= 1", name=op.f("ck_user_groups_version_positive")),
        sa.ForeignKeyConstraint(
            ["created_by_employee_id"],
            ["employees.id"],
            name=op.f("fk_user_groups_created_by_employee_id_employees"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_user_groups")),
        sa.UniqueConstraint("code", name=op.f("uq_user_groups_code")),
    )

    op.create_table(
        "user_group_members",
        sa.Column("group_id", sa.Uuid(), nullable=False),
        sa.Column("employee_id", sa.Uuid(), nullable=False),
        sa.Column("added_by_employee_id", sa.Uuid(), nullable=True),
        sa.Column("added_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(
            ["added_by_employee_id"],
            ["employees.id"],
            name=op.f("fk_user_group_members_added_by_employee_id_employees"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["employee_id"],
            ["employees.id"],
            name=op.f("fk_user_group_members_employee_id_employees"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["group_id"],
            ["user_groups.id"],
            name=op.f("fk_user_group_members_group_id_user_groups"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("group_id", "employee_id", name=op.f("pk_user_group_members")),
    )
    op.create_index("ix_user_group_members_employee_id", "user_group_members", ["employee_id"], unique=False)

    op.create_table(
        "user_group_role_assignments",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("group_id", sa.Uuid(), nullable=False),
        sa.Column("role_id", sa.Uuid(), nullable=False),
        sa.Column("department_id", sa.Uuid(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_by_employee_id", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "expires_at IS NULL OR expires_at > created_at",
            name=op.f("ck_user_group_role_assignments_expires_after_created"),
        ),
        sa.ForeignKeyConstraint(
            ["created_by_employee_id"],
            ["employees.id"],
            name=op.f("fk_user_group_role_assignments_created_by_employee_id_employees"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["department_id"],
            ["departments.id"],
            name=op.f("fk_user_group_role_assignments_department_id_departments"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["group_id"],
            ["user_groups.id"],
            name=op.f("fk_user_group_role_assignments_group_id_user_groups"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["role_id"],
            ["roles.id"],
            name=op.f("fk_user_group_role_assignments_role_id_roles"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_user_group_role_assignments")),
        sa.UniqueConstraint(
            "group_id",
            "role_id",
            "department_id",
            name="uq_user_group_role_assignments_grp_role_dept",
        ),
    )
    op.create_index(
        "ix_user_group_role_assignments_role_id",
        "user_group_role_assignments",
        ["role_id"],
        unique=False,
    )
    op.create_index(
        "ix_user_group_role_assignments_department_id",
        "user_group_role_assignments",
        ["department_id"],
        unique=False,
    )
    op.create_index(
        "ix_user_group_role_assignments_expires_at",
        "user_group_role_assignments",
        ["expires_at"],
        unique=False,
        postgresql_where=sa.text("expires_at IS NOT NULL"),
    )

    # 2. employee_role_assignments 扩展到期时间与审批单编号
    op.add_column("employee_role_assignments", sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("employee_role_assignments", sa.Column("approval_id", sa.Uuid(), nullable=True))
    op.create_check_constraint(
        op.f("ck_employee_role_assignments_expires_after_created"),
        "employee_role_assignments",
        "expires_at IS NULL OR expires_at > created_at",
    )
    op.create_index(
        "uq_employee_role_assignments_approval_id",
        "employee_role_assignments",
        ["approval_id"],
        unique=True,
        postgresql_where=sa.text("approval_id IS NOT NULL"),
    )
    op.create_index(
        "ix_employee_role_assignments_expires_at",
        "employee_role_assignments",
        ["expires_at"],
        unique=False,
        postgresql_where=sa.text("expires_at IS NOT NULL"),
    )

    # 3. 角色级拒绝规则表
    op.create_table(
        "role_deny_rules",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("role_id", sa.Uuid(), nullable=False),
        sa.Column("rule_type", sa.String(length=16), nullable=False),
        sa.Column("permission_code", sa.String(length=128), nullable=True),
        sa.Column("field_key", sa.String(length=128), nullable=True),
        sa.Column("denied_level", sa.String(length=16), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("rule_type IN ('permission', 'field')", name=op.f("ck_role_deny_rules_rule_type")),
        sa.CheckConstraint(
            "denied_level IS NULL OR denied_level IN ('plain', 'mask')",
            name=op.f("ck_role_deny_rules_denied_level"),
        ),
        sa.CheckConstraint(
            "(rule_type = 'permission' AND permission_code IS NOT NULL AND btrim(permission_code) <> '' "
            "AND field_key IS NULL AND denied_level IS NULL) "
            "OR (rule_type = 'field' AND permission_code IS NULL AND field_key IS NOT NULL "
            "AND btrim(field_key) <> '' AND denied_level IS NOT NULL AND denied_level IN ('plain', 'mask'))",
            name=op.f("ck_role_deny_rules_rule_type_columns_match"),
        ),
        sa.ForeignKeyConstraint(
            ["permission_code"],
            ["permission_catalog.code"],
            name=op.f("fk_role_deny_rules_permission_code_permission_catalog"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["role_id"],
            ["roles.id"],
            name=op.f("fk_role_deny_rules_role_id_roles"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_role_deny_rules")),
    )
    op.create_index(
        "uq_role_deny_rules_role_perm",
        "role_deny_rules",
        ["role_id", "permission_code"],
        unique=True,
        postgresql_where=sa.text("rule_type = 'permission'"),
    )
    op.create_index(
        "uq_role_deny_rules_role_field",
        "role_deny_rules",
        ["role_id", "field_key"],
        unique=True,
        postgresql_where=sa.text("rule_type = 'field'"),
    )
    op.create_index("ix_role_deny_rules_role_id", "role_deny_rules", ["role_id"], unique=False)

    # 4. 成员直接授权表
    op.create_table(
        "employee_direct_grants",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("employee_id", sa.Uuid(), nullable=False),
        sa.Column("department_id", sa.Uuid(), nullable=False),
        sa.Column("grant_type", sa.String(length=16), nullable=False),
        sa.Column("permission_code", sa.String(length=128), nullable=True),
        sa.Column("field_key", sa.String(length=128), nullable=True),
        sa.Column("field_level", sa.String(length=16), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_by_employee_id", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("grant_type IN ('permission', 'field')", name=op.f("ck_employee_direct_grants_grant_type")),
        sa.CheckConstraint(
            "field_level IS NULL OR field_level IN ('plain', 'mask', 'hide')",
            name=op.f("ck_employee_direct_grants_field_level"),
        ),
        sa.CheckConstraint(
            "(grant_type = 'permission' AND permission_code IS NOT NULL AND btrim(permission_code) <> '' "
            "AND field_key IS NULL AND field_level IS NULL) "
            "OR (grant_type = 'field' AND permission_code IS NULL AND field_key IS NOT NULL "
            "AND btrim(field_key) <> '' AND field_level IS NOT NULL AND field_level IN ('plain', 'mask', 'hide'))",
            name=op.f("ck_employee_direct_grants_grant_type_columns_match"),
        ),
        sa.CheckConstraint(
            "expires_at IS NULL OR expires_at > created_at",
            name=op.f("ck_employee_direct_grants_expires_after_created"),
        ),
        sa.ForeignKeyConstraint(
            ["created_by_employee_id"],
            ["employees.id"],
            name=op.f("fk_employee_direct_grants_created_by_employee_id_employees"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["department_id"],
            ["departments.id"],
            name=op.f("fk_employee_direct_grants_department_id_departments"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["employee_id"],
            ["employees.id"],
            name=op.f("fk_employee_direct_grants_employee_id_employees"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["permission_code"],
            ["permission_catalog.code"],
            name=op.f("fk_employee_direct_grants_permission_code_permission_catalog"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_employee_direct_grants")),
    )
    op.create_index(
        "uq_employee_direct_grants_emp_dept_perm",
        "employee_direct_grants",
        ["employee_id", "department_id", "permission_code"],
        unique=True,
        postgresql_where=sa.text("grant_type = 'permission'"),
    )
    op.create_index(
        "uq_employee_direct_grants_emp_dept_field",
        "employee_direct_grants",
        ["employee_id", "department_id", "field_key"],
        unique=True,
        postgresql_where=sa.text("grant_type = 'field'"),
    )
    op.create_index("ix_employee_direct_grants_employee_id", "employee_direct_grants", ["employee_id"], unique=False)
    op.create_index(
        "ix_employee_direct_grants_department_id",
        "employee_direct_grants",
        ["department_id"],
        unique=False,
    )
    op.create_index(
        "ix_employee_direct_grants_expires_at",
        "employee_direct_grants",
        ["expires_at"],
        unique=False,
        postgresql_where=sa.text("expires_at IS NOT NULL"),
    )

    # 5. 委托三表
    op.create_table(
        "delegations",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("delegator_employee_id", sa.Uuid(), nullable=False),
        sa.Column("delegatee_employee_id", sa.Uuid(), nullable=False),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ends_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("reason", sa.String(length=200), nullable=False),
        sa.Column("status", sa.String(length=16), server_default=sa.text("'active'"), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_by_employee_id", sa.Uuid(), nullable=True),
        sa.Column("revoked_reason", sa.String(length=200), nullable=True),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("delegator_employee_id <> delegatee_employee_id", name=op.f("ck_delegations_not_self")),
        sa.CheckConstraint("ends_at > starts_at", name=op.f("ck_delegations_ends_after_starts")),
        sa.CheckConstraint("status IN ('active', 'revoked')", name=op.f("ck_delegations_status")),
        sa.CheckConstraint(
            "(status = 'revoked' AND revoked_at IS NOT NULL) "
            "OR (status = 'active' AND revoked_at IS NULL AND revoked_by_employee_id IS NULL "
            "AND revoked_reason IS NULL)",
            name=op.f("ck_delegations_revoked_consistency"),
        ),
        sa.CheckConstraint(
            "btrim(reason) <> '' AND char_length(reason) <= 200",
            name=op.f("ck_delegations_reason_not_blank"),
        ),
        sa.CheckConstraint(
            "revoked_reason IS NULL OR char_length(revoked_reason) <= 200",
            name=op.f("ck_delegations_revoked_reason_length"),
        ),
        sa.CheckConstraint("version >= 1", name=op.f("ck_delegations_version_positive")),
        sa.ForeignKeyConstraint(
            ["delegatee_employee_id"],
            ["employees.id"],
            name=op.f("fk_delegations_delegatee_employee_id_employees"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["delegator_employee_id"],
            ["employees.id"],
            name=op.f("fk_delegations_delegator_employee_id_employees"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["revoked_by_employee_id"],
            ["employees.id"],
            name=op.f("fk_delegations_revoked_by_employee_id_employees"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_delegations")),
    )
    op.create_index(
        "ix_delegations_delegatee_ends_at",
        "delegations",
        ["delegatee_employee_id", "ends_at"],
        unique=False,
    )
    op.create_index("ix_delegations_delegator", "delegations", ["delegator_employee_id"], unique=False)

    op.create_table(
        "delegation_permissions",
        sa.Column("delegation_id", sa.Uuid(), nullable=False),
        sa.Column("permission_code", sa.String(length=128), nullable=False),
        sa.ForeignKeyConstraint(
            ["delegation_id"],
            ["delegations.id"],
            name=op.f("fk_delegation_permissions_delegation_id_delegations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["permission_code"],
            ["permission_catalog.code"],
            name=op.f("fk_delegation_permissions_permission_code_permission_catalog"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("delegation_id", "permission_code", name=op.f("pk_delegation_permissions")),
    )

    op.create_table(
        "delegation_departments",
        sa.Column("delegation_id", sa.Uuid(), nullable=False),
        sa.Column("department_id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(
            ["delegation_id"],
            ["delegations.id"],
            name=op.f("fk_delegation_departments_delegation_id_delegations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["department_id"],
            ["departments.id"],
            name=op.f("fk_delegation_departments_department_id_departments"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("delegation_id", "department_id", name=op.f("pk_delegation_departments")),
    )
    op.create_index(
        "ix_delegation_departments_department_id",
        "delegation_departments",
        ["department_id"],
        unique=False,
    )

    # 6. 职责分离规则表
    op.create_table(
        "sod_rules",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=64), nullable=False),
        sa.Column("permission_code_a", sa.String(length=128), nullable=False),
        sa.Column("permission_code_b", sa.String(length=128), nullable=False),
        sa.Column("description", sa.String(length=200), nullable=True),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("created_by_employee_id", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("permission_code_a < permission_code_b", name=op.f("ck_sod_rules_code_order")),
        sa.CheckConstraint(
            "btrim(name) <> '' AND char_length(name) <= 64",
            name=op.f("ck_sod_rules_name_not_blank"),
        ),
        sa.CheckConstraint(
            "description IS NULL OR char_length(description) <= 200",
            name=op.f("ck_sod_rules_description_length"),
        ),
        sa.CheckConstraint("version >= 1", name=op.f("ck_sod_rules_version_positive")),
        sa.ForeignKeyConstraint(
            ["created_by_employee_id"],
            ["employees.id"],
            name=op.f("fk_sod_rules_created_by_employee_id_employees"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["permission_code_a"],
            ["permission_catalog.code"],
            name=op.f("fk_sod_rules_permission_code_a_permission_catalog"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["permission_code_b"],
            ["permission_catalog.code"],
            name=op.f("fk_sod_rules_permission_code_b_permission_catalog"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_sod_rules")),
        sa.UniqueConstraint("permission_code_a", "permission_code_b", name="uq_sod_rules_pair"),
    )

    # 7. 岗位权限模板两表
    op.create_table(
        "permission_templates",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("code", sa.String(length=32), nullable=False),
        sa.Column("name", sa.String(length=64), nullable=False),
        sa.Column("description", sa.String(length=200), nullable=True),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("created_by_employee_id", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("code ~ '^[a-z][a-z0-9_]{1,31}$'", name=op.f("ck_permission_templates_code_format")),
        sa.CheckConstraint(
            "btrim(name) <> '' AND char_length(name) <= 64",
            name=op.f("ck_permission_templates_name_not_blank"),
        ),
        sa.CheckConstraint(
            "description IS NULL OR char_length(description) <= 200",
            name=op.f("ck_permission_templates_description_length"),
        ),
        sa.CheckConstraint("version >= 1", name=op.f("ck_permission_templates_version_positive")),
        sa.ForeignKeyConstraint(
            ["created_by_employee_id"],
            ["employees.id"],
            name=op.f("fk_permission_templates_created_by_employee_id_employees"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_permission_templates")),
        sa.UniqueConstraint("code", name=op.f("uq_permission_templates_code")),
    )

    op.create_table(
        "permission_template_items",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("template_id", sa.Uuid(), nullable=False),
        sa.Column("item_type", sa.String(length=16), nullable=False),
        sa.Column("role_id", sa.Uuid(), nullable=True),
        sa.Column("department_mode", sa.String(length=32), nullable=True),
        sa.Column("department_id", sa.Uuid(), nullable=True),
        sa.Column("group_id", sa.Uuid(), nullable=True),
        sa.CheckConstraint("item_type IN ('role', 'group')", name=op.f("ck_permission_template_items_item_type")),
        sa.CheckConstraint(
            "department_mode IS NULL OR department_mode IN ('target_primary', 'fixed')",
            name=op.f("ck_permission_template_items_department_mode"),
        ),
        sa.CheckConstraint(
            "(item_type = 'role' AND role_id IS NOT NULL AND group_id IS NULL "
            "AND ((department_mode = 'target_primary' AND department_id IS NULL) "
            "OR (department_mode = 'fixed' AND department_id IS NOT NULL))) "
            "OR (item_type = 'group' AND group_id IS NOT NULL AND role_id IS NULL "
            "AND department_mode IS NULL AND department_id IS NULL)",
            name=op.f("ck_permission_template_items_item_type_columns_match"),
        ),
        sa.ForeignKeyConstraint(
            ["department_id"],
            ["departments.id"],
            name=op.f("fk_permission_template_items_department_id_departments"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["group_id"],
            ["user_groups.id"],
            name=op.f("fk_permission_template_items_group_id_user_groups"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["role_id"],
            ["roles.id"],
            name=op.f("fk_permission_template_items_role_id_roles"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["template_id"],
            ["permission_templates.id"],
            name=op.f("fk_permission_template_items_template_id_permission_templates"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_permission_template_items")),
    )
    op.create_index(
        "ix_permission_template_items_template_id",
        "permission_template_items",
        ["template_id"],
        unique=False,
    )
    op.create_index("ix_permission_template_items_role_id", "permission_template_items", ["role_id"], unique=False)
    op.create_index("ix_permission_template_items_group_id", "permission_template_items", ["group_id"], unique=False)
    op.create_index(
        "ix_permission_template_items_department_id",
        "permission_template_items",
        ["department_id"],
        unique=False,
    )

    # 8. export_jobs 扩展全量归档导出与一次性下载列
    op.drop_constraint(op.f("ck_export_jobs_scope"), "export_jobs", type_="check")
    op.create_check_constraint(
        op.f("ck_export_jobs_scope"),
        "export_jobs",
        "scope IN ('current_page', 'all_filtered', 'tenant_archive')",
    )
    op.add_column("export_jobs", sa.Column("approval_id", sa.Uuid(), nullable=True))
    op.add_column("export_jobs", sa.Column("max_downloads", sa.Integer(), nullable=True))
    op.add_column(
        "export_jobs",
        sa.Column("download_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
    )
    op.add_column("export_jobs", sa.Column("first_downloaded_at", sa.DateTime(timezone=True), nullable=True))
    op.create_check_constraint(
        op.f("ck_export_jobs_download_count_non_negative"),
        "export_jobs",
        "download_count >= 0",
    )
    op.create_check_constraint(
        op.f("ck_export_jobs_max_downloads_positive"),
        "export_jobs",
        "max_downloads IS NULL OR max_downloads >= 1",
    )
    op.create_check_constraint(
        op.f("ck_export_jobs_download_count_within_limit"),
        "export_jobs",
        "max_downloads IS NULL OR download_count <= max_downloads",
    )
    op.create_check_constraint(
        op.f("ck_export_jobs_tenant_archive_consistency"),
        "export_jobs",
        "(scope = 'tenant_archive' AND approval_id IS NOT NULL AND max_downloads = 1) "
        "OR (scope <> 'tenant_archive' AND approval_id IS NULL)",
    )
    op.create_check_constraint(
        op.f("ck_export_jobs_first_downloaded_consistency"),
        "export_jobs",
        "(download_count = 0 AND first_downloaded_at IS NULL) "
        "OR (download_count > 0 AND first_downloaded_at IS NOT NULL)",
    )
    op.create_index(
        "uq_export_jobs_approval_id",
        "export_jobs",
        ["approval_id"],
        unique=True,
        postgresql_where=sa.text("approval_id IS NOT NULL"),
    )


def downgrade() -> None:
    """Downgrade tenant schema."""
    op.drop_index("uq_export_jobs_approval_id", table_name="export_jobs")
    op.drop_constraint(op.f("ck_export_jobs_first_downloaded_consistency"), "export_jobs", type_="check")
    op.drop_constraint(op.f("ck_export_jobs_tenant_archive_consistency"), "export_jobs", type_="check")
    op.drop_constraint(op.f("ck_export_jobs_download_count_within_limit"), "export_jobs", type_="check")
    op.drop_constraint(op.f("ck_export_jobs_max_downloads_positive"), "export_jobs", type_="check")
    op.drop_constraint(op.f("ck_export_jobs_download_count_non_negative"), "export_jobs", type_="check")
    op.drop_column("export_jobs", "first_downloaded_at")
    op.drop_column("export_jobs", "download_count")
    op.drop_column("export_jobs", "max_downloads")
    op.drop_column("export_jobs", "approval_id")
    op.drop_constraint(op.f("ck_export_jobs_scope"), "export_jobs", type_="check")
    op.create_check_constraint(
        op.f("ck_export_jobs_scope"),
        "export_jobs",
        "scope IN ('current_page', 'all_filtered')",
    )

    op.drop_index("ix_permission_template_items_department_id", table_name="permission_template_items")
    op.drop_index("ix_permission_template_items_group_id", table_name="permission_template_items")
    op.drop_index("ix_permission_template_items_role_id", table_name="permission_template_items")
    op.drop_index("ix_permission_template_items_template_id", table_name="permission_template_items")
    op.drop_table("permission_template_items")
    op.drop_table("permission_templates")
    op.drop_table("sod_rules")

    op.drop_index("ix_delegation_departments_department_id", table_name="delegation_departments")
    op.drop_table("delegation_departments")
    op.drop_table("delegation_permissions")
    op.drop_index("ix_delegations_delegator", table_name="delegations")
    op.drop_index("ix_delegations_delegatee_ends_at", table_name="delegations")
    op.drop_table("delegations")

    op.drop_index("ix_employee_direct_grants_expires_at", table_name="employee_direct_grants")
    op.drop_index("ix_employee_direct_grants_department_id", table_name="employee_direct_grants")
    op.drop_index("ix_employee_direct_grants_employee_id", table_name="employee_direct_grants")
    op.drop_index("uq_employee_direct_grants_emp_dept_field", table_name="employee_direct_grants")
    op.drop_index("uq_employee_direct_grants_emp_dept_perm", table_name="employee_direct_grants")
    op.drop_table("employee_direct_grants")

    op.drop_index("ix_role_deny_rules_role_id", table_name="role_deny_rules")
    op.drop_index("uq_role_deny_rules_role_field", table_name="role_deny_rules")
    op.drop_index("uq_role_deny_rules_role_perm", table_name="role_deny_rules")
    op.drop_table("role_deny_rules")

    op.drop_index("ix_employee_role_assignments_expires_at", table_name="employee_role_assignments")
    op.drop_index("uq_employee_role_assignments_approval_id", table_name="employee_role_assignments")
    op.drop_constraint(
        op.f("ck_employee_role_assignments_expires_after_created"),
        "employee_role_assignments",
        type_="check",
    )
    op.drop_column("employee_role_assignments", "approval_id")
    op.drop_column("employee_role_assignments", "expires_at")

    op.drop_index("ix_user_group_role_assignments_expires_at", table_name="user_group_role_assignments")
    op.drop_index("ix_user_group_role_assignments_department_id", table_name="user_group_role_assignments")
    op.drop_index("ix_user_group_role_assignments_role_id", table_name="user_group_role_assignments")
    op.drop_table("user_group_role_assignments")

    op.drop_index("ix_user_group_members_employee_id", table_name="user_group_members")
    op.drop_table("user_group_members")
    op.drop_table("user_groups")
