"""租户数据迁移 ade912340022（rule_versions 标量升级为有序整数列表）真实 PostgreSQL 18 回归测试（#407 / BL-002）。"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from alembic import command
from sqlalchemy import Connection, create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

from app.tenancy.schema_version import load_alembic_config
from tests.conftest import ALEMBIC_INI
from tests.support.pg import temporary_tenant_database


def _upgrade_tenant(db_url: str, rev: str) -> None:
    engine = create_engine(db_url, poolclass=NullPool)
    try:
        with engine.connect() as conn:
            cfg = load_alembic_config(ALEMBIC_INI, ini_section="tenant")
            cfg.attributes["connection"] = conn
            command.upgrade(cfg, rev)
    finally:
        engine.dispose()


def _seed_member_employee(
    conn: Connection,
    *,
    emp_id: UUID,
    acct_id: UUID,
    emp_no: str,
    display_name: str,
    now: datetime,
) -> None:
    dept_id = uuid4()
    conn.execute(
        text(
            "INSERT INTO departments (id, parent_id, name, sort_order, version, created_at, updated_at) "
            "VALUES (:id, NULL, '总部', 0, 1, :now, :now)"
        ),
        {"id": dept_id, "now": now},
    )
    conn.execute(
        text(
            "INSERT INTO employees "
            "(id, account_id, employee_type, employee_no, primary_department_id, "
            "display_name, version, created_at, updated_at) "
            "VALUES (:id, :acct, 'member', :eno, :dept, :name, 1, :now, :now)"
        ),
        {"id": emp_id, "acct": acct_id, "eno": emp_no, "dept": dept_id, "name": display_name, "now": now},
    )


def test_migration_ade912340022_recovers_multi_version_and_preserves_historical_evidence(
    platform_admin_url: str,
) -> None:
    """升级前写入全部历史标量 JSONB 行，迁移至 head 后确定性恢复可推导多版本且不伪造派生/报告/对话原证据。"""
    db_alias = f"test_mig_rv_{uuid4().hex[:8]}"
    with temporary_tenant_database(platform_admin_url, db_name=db_alias, migrate=False) as db_name:
        db_url = make_url(platform_admin_url).set(database=db_name).render_as_string(hide_password=False)
        _upgrade_tenant(db_url, "ade912340021")

        now = datetime.now(UTC)
        emp_id = uuid4()
        acct_id = uuid4()
        rs_dual = str(uuid4())
        rs_sub = str(uuid4())
        rs_child_sf = str(uuid4())
        rs_derived_only = str(uuid4())
        rs_report_only = str(uuid4())
        rs_unlocked = str(uuid4())
        sf_child_id = uuid4()
        sf_parent_id = uuid4()
        canvas_id = uuid4()
        canvas_ver_id = uuid4()
        ds_derived_id = uuid4()
        stored_file_id = uuid4()
        derived_snap_id = uuid4()
        report_id = uuid4()
        report_snap_id = uuid4()
        task_id = uuid4()
        step_id = uuid4()
        conv_id = uuid4()
        msg_id = 1001
        run_id = str(uuid4())

        canvas_def = {
            "schema_version": 2,
            "nodes": [
                {
                    "id": "std_v2",
                    "type": "standardize",
                    "config_version": 1,
                    "config": {"column": "brand", "rule_set_id": rs_dual, "rule_version": 2, "rules": []},
                },
                {
                    "id": "std_v1",
                    "type": "standardize",
                    "config_version": 1,
                    "config": {"column": "brand", "rule_set_id": rs_dual, "rule_version": 1, "rules": []},
                },
                {
                    "id": "sf_embed",
                    "type": "subflow",
                    "config_version": 1,
                    "config": {
                        "subflow_id": str(sf_parent_id),
                        "subflow_version": 1,
                        "steps": [
                            {
                                "id": "inner_std",
                                "type": "standardize",
                                "config_version": 1,
                                "config": {
                                    "column": "brand",
                                    "rule_set_id": rs_sub,
                                    "rule_version": 3,
                                    "rules": [],
                                },
                            }
                        ],
                    },
                },
            ],
            "edges": [],
            "positions": {},
        }

        engine = create_engine(db_url, poolclass=NullPool)
        try:
            with engine.begin() as conn:
                _seed_member_employee(
                    conn,
                    emp_id=emp_id,
                    acct_id=acct_id,
                    emp_no="EMP001",
                    display_name="历史迁移测试员",
                    now=now,
                )
                # 子流程（子 + 父嵌套），旧 rule_versions 仅存单值标量
                sf_insert_sql = text(
                    "INSERT INTO analysis_subflows "
                    "(id, name, version, input_ports, output_ports, parameters, "
                    "definition, rule_versions, owner_employee_id, created_at, updated_at) "
                    "VALUES (:id, :name, 1, '[]'::jsonb, '[]'::jsonb, '[]'::jsonb, "
                    "CAST(:defn AS jsonb), CAST(:rv AS jsonb), :emp, :now, :now)"
                )
                conn.execute(
                    sf_insert_sql,
                    {
                        "id": sf_child_id,
                        "name": "子流程B",
                        "defn": json.dumps(
                            {
                                "nodes": [
                                    {
                                        "id": "c_std",
                                        "type": "standardize",
                                        "config": {"rule_set_id": rs_child_sf, "rule_version": 4},
                                    }
                                ],
                                "edges": [],
                                "positions": {},
                            }
                        ),
                        "rv": json.dumps({rs_child_sf: 4}),
                        "emp": emp_id,
                        "now": now,
                    },
                )
                conn.execute(
                    sf_insert_sql,
                    {
                        "id": sf_parent_id,
                        "name": "父子流程A",
                        "defn": json.dumps(
                            {
                                "nodes": [
                                    {
                                        "id": "p_std",
                                        "type": "standardize",
                                        "config": {"rule_set_id": rs_sub, "rule_version": 3},
                                    },
                                    {
                                        "id": "call_child",
                                        "type": "subflow",
                                        "config": {"subflow_id": str(sf_child_id)},
                                    },
                                ],
                                "edges": [],
                                "positions": {},
                            }
                        ),
                        "rv": json.dumps({rs_sub: 3}),
                        "emp": emp_id,
                        "now": now,
                    },
                )
                # 画布 + 历史版本快照（旧 rule_versions 丢失了 v1 和子流程 rs_sub，仅保留 rs_dual: 2）
                conn.execute(
                    text(
                        "INSERT INTO analysis_canvases "
                        "(id, name, definition, is_recipe, parameters, confirmations, "
                        "python_provenance, version, created_by, updated_at) "
                        "VALUES (:id, '历史画布', CAST(:defn AS jsonb), false, '[]'::jsonb, "
                        "'{}'::jsonb, '{}'::jsonb, 1, :emp, :now)"
                    ),
                    {"id": canvas_id, "defn": json.dumps(canvas_def), "emp": emp_id, "now": now},
                )
                conn.execute(
                    text(
                        "INSERT INTO analysis_canvas_versions "
                        "(id, canvas_id, version, name, definition, parameters, is_recipe, "
                        "dataset_ids, rule_versions, plan_sha256, created_by, created_at) "
                        "VALUES (:id, :cid, 1, '历史画布', CAST(:defn AS jsonb), '[]'::jsonb, false, "
                        "'[]'::jsonb, CAST(:rv AS jsonb), :sha, :emp, :now)"
                    ),
                    {
                        "id": canvas_ver_id,
                        "cid": canvas_id,
                        "defn": json.dumps(canvas_def),
                        "rv": json.dumps({rs_dual: 2}),
                        "sha": "a" * 64,
                        "emp": emp_id,
                        "now": now,
                    },
                )
                # 派生数据集 + 派生快照（旧单值标量，不可推断多版本，原样升列表绝不伪造）
                conn.execute(
                    text(
                        "INSERT INTO stored_files "
                        "(id, category, status, owner_account_id, owner_employee_id, "
                        "bound_object_type, bound_object_id, original_name, extension, "
                        "mime_type, size_bytes, sha256, storage_key, created_at, bound_at) "
                        "VALUES (:id, 'business_attachment', 'bound', :acct, :emp, "
                        "'analysis_derived_dataset', :bid, 'legacy.parquet', 'parquet', "
                        "'application/vnd.apache.parquet', 16, :sha, :skey, :now, :now)"
                    ),
                    {
                        "id": stored_file_id,
                        "acct": acct_id,
                        "emp": emp_id,
                        "bid": str(ds_derived_id),
                        "sha": "b" * 64,
                        "skey": f"tenants/{uuid4()}/business_attachment/2026/12/{uuid4()}",
                        "now": now,
                    },
                )
                derived_def = {
                    "schema_version": 1,
                    "kind": "derived",
                    "derived": {
                        "columns": {"brand": "dimension"},
                        "field_metadata": {},
                        "snapshot_version": 1,
                        "source_canvas_id": str(canvas_id),
                        "source_canvas_version": 1,
                        "source_node_id": "std_v2",
                        "source_port": "output",
                        "total_rows": 10,
                        "refresh_mode": "manual",
                        "upstream_dataset_ids": [],
                        "rule_versions": {rs_derived_only: 2},
                        "plan_sha256": "c" * 64,
                    },
                }
                conn.execute(
                    text(
                        "INSERT INTO analysis_datasets "
                        "(id, name, definition, version, owner_employee_id, scope_migration_status) "
                        "VALUES (:id, '历史派生集', CAST(:defn AS jsonb), 1, :emp, 'migrated_equivalent')"
                    ),
                    {"id": ds_derived_id, "defn": json.dumps(derived_def), "emp": emp_id},
                )
                conn.execute(
                    text(
                        "INSERT INTO analysis_derived_snapshots "
                        "(id, dataset_id, snapshot_version, source_canvas_id, source_canvas_version, "
                        "source_node_id, source_port, stored_file_id, source_sha256, row_count, "
                        "column_schema, lineage_json, refresh_mode, created_by_employee_id, created_at) "
                        "VALUES (:id, :did, 1, :cid, 1, 'std_v2', 'output', :fid, :sha, 10, "
                        "'{\"brand\":\"dimension\"}'::jsonb, CAST(:lin AS jsonb), 'manual', :emp, :now)"
                    ),
                    {
                        "id": derived_snap_id,
                        "did": ds_derived_id,
                        "cid": canvas_id,
                        "fid": stored_file_id,
                        "sha": "b" * 64,
                        "lin": json.dumps({"rule_versions": {rs_derived_only: 2}, "sources": []}),
                        "emp": emp_id,
                        "now": now,
                    },
                )
                # 报告 + 历史快照
                conn.execute(
                    text(
                        "INSERT INTO analysis_reports "
                        "(id, title, mode, blocks_json, canvas_ids, version, latest_published_version, "
                        "owner_employee_id, created_at, updated_at) "
                        "VALUES (:id, '历史报告', 'static', '[]'::jsonb, '[]'::jsonb, 1, 1, :emp, :now, :now)"
                    ),
                    {"id": report_id, "emp": emp_id, "now": now},
                )
                legacy_report_ev = {
                    "rule_versions": {
                        "auth_policy_revision": 1,
                        "platform_config_version": 1,
                        "tenant_config_version": 1,
                        "min_group_size": 5,
                        "canvas_rule_versions": {str(canvas_id): {rs_report_only: 1}},
                        "business_rule_sets": {
                            rs_report_only: {
                                "rule_set_id": rs_report_only,
                                "name": "历史规则集",
                                "rule_kind": "value_mapping",
                                "version_no": 1,
                                "rules_sha256": "d" * 64,
                            }
                        },
                    }
                }
                conn.execute(
                    text(
                        "INSERT INTO analysis_report_snapshots "
                        "(id, report_id, publish_version, title, frozen_blocks_json, evidence_json, "
                        "snapshot_sha256, published_by_account_id, published_by_employee_id, published_at) "
                        "VALUES (:id, :rid, 1, '历史报告', '[]'::jsonb, CAST(:ev AS jsonb), :sha, :acct, :emp, :now)"
                    ),
                    {
                        "id": report_snap_id,
                        "rid": report_id,
                        "ev": json.dumps(legacy_report_ev),
                        "sha": "e" * 64,
                        "acct": acct_id,
                        "emp": emp_id,
                        "now": now,
                    },
                )
                # 自主探索任务 & 步骤 findings_json / evidence_json
                legacy_calc_ev = {
                    "run_id": run_id,
                    "node_id": "std_v2",
                    "port": "output",
                    "node_type": "standardize",
                    "plan_digest": "a" * 64,
                    "rule_versions": {rs_dual: 2, rs_unlocked: None},
                }
                conn.execute(
                    text(
                        "INSERT INTO analysis_autonomous_tasks "
                        "(id, canvas_id, base_canvas_version, goal, mode, status, max_steps, used_steps, "
                        "token_budget, used_tokens, estimated_cost_micro_usd, model_access_level_ceiling, "
                        "working_plan_json, findings_json, applied_to_draft, owner_account_id, "
                        "owner_employee_id, version, created_at, updated_at) "
                        "VALUES (:id, :cid, 1, '历史探索', 'autonomous', 'completed', 5, 1, "
                        "1000, 100, 0, 'none', '{}'::jsonb, CAST(:findings AS jsonb), false, "
                        ":acct, :emp, 1, :now, :now)"
                    ),
                    {
                        "id": task_id,
                        "cid": canvas_id,
                        "findings": json.dumps([{"title": "旧发现", "calculation_evidence": legacy_calc_ev}]),
                        "acct": acct_id,
                        "emp": emp_id,
                        "now": now,
                    },
                )
                step_ev_payload = {"step_findings": [{"title": "旧发现", "calculation_evidence": legacy_calc_ev}]}
                conn.execute(
                    text(
                        "INSERT INTO analysis_autonomous_steps "
                        "(id, task_id, step_no, action_kind, status, summary, plan_before_json, "
                        "plan_after_json, evidence_json, tokens_used, created_at) "
                        "VALUES (:id, :tid, 1, 'aggregate', 'completed', '旧步骤', '{}'::jsonb, "
                        "'{}'::jsonb, CAST(:ev AS jsonb), 100, :now)"
                    ),
                    {"id": step_id, "tid": task_id, "ev": json.dumps(step_ev_payload), "now": now},
                )
                # AI 对话消息 ui_message
                conn.execute(
                    text(
                        "INSERT INTO ai_conversations "
                        "(id, account_id, employee_id, scene, canvas_id, title, created_at, last_message_at) "
                        "VALUES (:id, :acct, :emp, 'analysis_chat', :cid, '历史分析问答', :now, :now)"
                    ),
                    {"id": conv_id, "acct": acct_id, "emp": emp_id, "cid": canvas_id, "now": now},
                )
                ui_payload = {
                    "id": "m1",
                    "role": "assistant",
                    "parts": [
                        {
                            "type": "data-analysis-answer",
                            "data": {
                                "calculation_evidence": legacy_calc_ev,
                                "fact_citations": [{"calculation_evidence": legacy_calc_ev}],
                            },
                        }
                    ],
                }
                conn.execute(
                    text(
                        "INSERT INTO ai_messages "
                        "(id, conversation_id, seq, run_id, role, ui_message, model_messages, created_at) "
                        "VALUES (:id, :cid, 1, :rid, 'assistant', CAST(:ui AS jsonb), '[]'::jsonb, :now)"
                    ),
                    {"id": msg_id, "cid": conv_id, "rid": UUID(run_id), "ui": json.dumps(ui_payload), "now": now},
                )

            # 执行升级迁移至 head（ade912340022）
            _upgrade_tenant(db_url, "head")

            with engine.connect() as conn:
                cv_rv = conn.execute(
                    text("SELECT rule_versions FROM analysis_canvas_versions WHERE id = :id"),
                    {"id": canvas_ver_id},
                ).scalar_one()
                assert cv_rv == {rs_dual: [1, 2], rs_sub: [3]}

                sf_parent_rv = conn.execute(
                    text("SELECT rule_versions FROM analysis_subflows WHERE id = :id"),
                    {"id": sf_parent_id},
                ).scalar_one()
                assert sf_parent_rv == {rs_child_sf: [4], rs_sub: [3]}

                ds_def = conn.execute(
                    text("SELECT definition FROM analysis_datasets WHERE id = :id"),
                    {"id": ds_derived_id},
                ).scalar_one()
                assert ds_def["derived"]["rule_versions"] == {rs_derived_only: [2]}

                snap_lin = conn.execute(
                    text("SELECT lineage_json FROM analysis_derived_snapshots WHERE id = :id"),
                    {"id": derived_snap_id},
                ).scalar_one()
                assert snap_lin["rule_versions"] == {rs_derived_only: [2]}

                rep_ev = conn.execute(
                    text("SELECT evidence_json FROM analysis_report_snapshots WHERE id = :id"),
                    {"id": report_snap_id},
                ).scalar_one()
                assert rep_ev["rule_versions"]["canvas_rule_versions"][str(canvas_id)] == {rs_report_only: [1]}
                assert rep_ev["rule_versions"]["business_rule_sets"][rs_report_only]["versions"] == [1]
                assert rep_ev["rule_versions"]["business_rule_sets"][rs_report_only]["version_no"] == 1

                task_findings = conn.execute(
                    text("SELECT findings_json FROM analysis_autonomous_tasks WHERE id = :id"),
                    {"id": task_id},
                ).scalar_one()
                assert task_findings[0]["calculation_evidence"]["rule_versions"] == {
                    rs_dual: [2],
                    rs_unlocked: [None],
                }

                step_ev = conn.execute(
                    text("SELECT evidence_json FROM analysis_autonomous_steps WHERE id = :id"),
                    {"id": step_id},
                ).scalar_one()
                assert step_ev["step_findings"][0]["calculation_evidence"]["rule_versions"] == {
                    rs_dual: [2],
                    rs_unlocked: [None],
                }

                ui_msg = conn.execute(
                    text("SELECT ui_message FROM ai_messages WHERE id = :id"),
                    {"id": msg_id},
                ).scalar_one()
                ans_data = ui_msg["parts"][0]["data"]
                assert ans_data["calculation_evidence"]["rule_versions"] == {rs_dual: [2], rs_unlocked: [None]}
                assert ans_data["fact_citations"][0]["calculation_evidence"]["rule_versions"] == {
                    rs_dual: [2],
                    rs_unlocked: [None],
                }
        finally:
            engine.dispose()


def test_migration_ade912340022_fails_fast_on_corrupted_legacy_rule_versions(
    platform_admin_url: str,
) -> None:
    """历史库包含损坏的 rule_versions（非数字/非法键）时迁移必须明确抛错，绝不静默丢弃。"""
    db_alias = f"test_mig_rv_bad_{uuid4().hex[:8]}"
    with temporary_tenant_database(platform_admin_url, db_name=db_alias, migrate=False) as db_name:
        db_url = make_url(platform_admin_url).set(database=db_name).render_as_string(hide_password=False)
        _upgrade_tenant(db_url, "ade912340021")

        now = datetime.now(UTC)
        emp_id = uuid4()
        canvas_id = uuid4()
        empty_def = json.dumps({"schema_version": 2, "nodes": [], "edges": []})
        engine = create_engine(db_url, poolclass=NullPool)
        try:
            with engine.begin() as conn:
                _seed_member_employee(
                    conn,
                    emp_id=emp_id,
                    acct_id=uuid4(),
                    emp_no="EMP002",
                    display_name="损坏迁移测试员",
                    now=now,
                )
                conn.execute(
                    text(
                        "INSERT INTO analysis_canvases "
                        "(id, name, definition, is_recipe, parameters, confirmations, "
                        "python_provenance, version, created_by, updated_at) "
                        "VALUES (:id, '损坏画布', CAST(:defn AS jsonb), false, '[]'::jsonb, "
                        "'{}'::jsonb, '{}'::jsonb, 1, :emp, :now)"
                    ),
                    {"id": canvas_id, "defn": empty_def, "emp": emp_id, "now": now},
                )
                conn.execute(
                    text(
                        "INSERT INTO analysis_canvas_versions "
                        "(id, canvas_id, version, name, definition, parameters, is_recipe, "
                        "dataset_ids, rule_versions, plan_sha256, created_by, created_at) "
                        "VALUES (:id, :cid, 1, '损坏画布', CAST(:defn AS jsonb), '[]'::jsonb, false, "
                        "'[]'::jsonb, CAST(:rv AS jsonb), :sha, :emp, :now)"
                    ),
                    {
                        "id": uuid4(),
                        "cid": canvas_id,
                        "defn": empty_def,
                        "rv": json.dumps({str(uuid4()): "bad-version"}),
                        "sha": "a" * 64,
                        "emp": emp_id,
                        "now": now,
                    },
                )
        finally:
            engine.dispose()

        with pytest.raises(RuntimeError, match="损坏的规则版本值"):
            _upgrade_tenant(db_url, "head")
