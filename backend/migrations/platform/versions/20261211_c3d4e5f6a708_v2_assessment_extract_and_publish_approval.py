"""v2_assessment_extract_and_publish_approval

Revision ID: c3d4e5f6a708
Revises: f2a3b4c5d6e7
Create Date: 2026-12-11 09:00:00.000000
"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c3d4e5f6a708"
down_revision: str | Sequence[str] | None = "f2a3b4c5d6e7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """扩展平台库 ai_scene 枚举（assessment_extract）与高危审批发布公式动作约束。"""
    op.execute("ALTER TYPE ai_scene ADD VALUE IF NOT EXISTS 'assessment_extract'")

    op.drop_constraint(op.f("ck_high_risk_approvals_action"), "high_risk_approvals", type_="check")
    op.create_check_constraint(
        op.f("ck_high_risk_approvals_action"),
        "high_risk_approvals",
        "action IN ('ban_platform_account', 'delete_tenant', 'grant_tenant_admin', "
        "'tenant_full_export', 'publish_assessment_formula')",
    )

    op.drop_constraint(op.f("ck_high_risk_approvals_scope_mode_action_match"), "high_risk_approvals", type_="check")
    op.create_check_constraint(
        op.f("ck_high_risk_approvals_scope_mode_action_match"),
        "high_risk_approvals",
        "(scope = 'platform' AND tenant_id IS NULL AND initiator_employee_id IS NULL "
        "AND action IN ('ban_platform_account', 'delete_tenant') "
        "AND mode IN ('platform_web_dual', 'platform_cli_single')) "
        "OR (scope = 'tenant' AND tenant_id IS NOT NULL AND initiator_employee_id IS NOT NULL "
        "AND ((action = 'grant_tenant_admin' AND mode IN ('tenant_dual', 'tenant_cross_platform')) "
        "OR (action IN ('tenant_full_export', 'publish_assessment_formula') AND mode = 'tenant_dual')))",
    )


def downgrade() -> None:
    """回滚高危审批发布公式动作约束（PostgreSQL 原生枚举值不支持在线删除）。"""
    op.drop_constraint(op.f("ck_high_risk_approvals_scope_mode_action_match"), "high_risk_approvals", type_="check")
    op.create_check_constraint(
        op.f("ck_high_risk_approvals_scope_mode_action_match"),
        "high_risk_approvals",
        "(scope = 'platform' AND tenant_id IS NULL AND initiator_employee_id IS NULL "
        "AND action IN ('ban_platform_account', 'delete_tenant') "
        "AND mode IN ('platform_web_dual', 'platform_cli_single')) "
        "OR (scope = 'tenant' AND tenant_id IS NOT NULL AND initiator_employee_id IS NOT NULL "
        "AND ((action = 'grant_tenant_admin' AND mode IN ('tenant_dual', 'tenant_cross_platform')) "
        "OR (action = 'tenant_full_export' AND mode = 'tenant_dual')))",
    )

    op.drop_constraint(op.f("ck_high_risk_approvals_action"), "high_risk_approvals", type_="check")
    op.create_check_constraint(
        op.f("ck_high_risk_approvals_action"),
        "high_risk_approvals",
        "action IN ('ban_platform_account', 'delete_tenant', 'grant_tenant_admin', 'tenant_full_export')",
    )
