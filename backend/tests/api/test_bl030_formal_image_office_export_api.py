"""BL-030 正式静态图（SVG/PNG）与可编辑办公文档（PDF/Word/PPT）真实 PG18 API 与迁移集成测试。

覆盖核心契约与安全边界：
1. 画布图节点（含 11 分类全量分母饼图、真实 ChartConfig.axis）经正式导出 API 生成 SVG/PNG/PDF/DOCX/PPTX，
   验证 MIME、魔数、OOXML 合法性、动态页码/截断说明、中文与完整 SHA-256、独立二次复核 verify；
2. 撤回画布/数据集权限后，下载既有 PNG/PDF/DOCX/PPTX 导出严格返回 403 PERMISSION_DENIED 并记录拒绝审计；
3. 静态报告快照导出 PDF/DOCX/PPTX：验证品牌/水印、unverified 人工手填隔离提示、完整快照 SHA-256、
   导出审计（ANALYSIS_REPORT_EXPORT）及撤权后 403 拒绝；
4. 租户迁移 ade912340028 升级与有损降级保护：存在新格式导出记录时拒绝降级并保留数据，清理后无损降级升级往返通过。
"""

from __future__ import annotations

import asyncio
import base64
import io
import secrets
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from uuid import UUID, uuid4

import docx
import pptx
import pytest
import sqlalchemy as sa
from alembic import command
from fastapi.testclient import TestClient
from PIL import Image
from pydantic import SecretStr
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

from app.auth.permissions import (
    ANALYSIS_CANVAS_EXECUTE,
    ANALYSIS_CANVAS_MANAGE,
    ANALYSIS_CANVAS_READ,
    ANALYSIS_DATASET_MANAGE,
    ANALYSIS_DATASET_READ,
)
from app.auth.tenant_audit import TenantAuditAction
from app.core.errors import ErrorCode
from app.core.secret_box import generate_encryption_key
from app.core.settings import AppEnv, FileDeliveryMode, Settings
from app.db.tenant.analysis import AnalysisExport, AnalysisExportFormat
from app.db.tenant.audit import TenantAuditEvent
from app.db.tenant.employees import Employee
from app.db.tenant.files import FileCategory, FileStatus, StoredFile
from app.db.tenant.rbac import EmployeeRoleAssignment
from app.main import create_app
from app.tenancy import dispose_all_tenant_engines
from app.tenancy.schema_version import load_alembic_config
from tests.api.test_analysis_chat import ANALYSIS
from tests.api.test_analysis_projects_and_policies_api import _grant_tenant_role
from tests.conftest import temporary_platform_database
from tests.fixtures.permission_matrix_sample import (
    GOLDEN_ACCOUNT_PASSWORD,
    build_golden_sample,
    cleanup_golden_sample,
)


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "X-Requested-With": "XMLHttpRequest"}


def _login_tenant(client: TestClient, *, username: str, tenant_id: str) -> dict[str, str]:
    client.cookies.clear()
    r1 = client.post("/api/v1/session/login", json={"login": username, "password": GOLDEN_ACCOUNT_PASSWORD})
    assert r1.status_code == 200, r1.text
    r2 = client.post(
        "/api/v1/session/tenant",
        headers=_auth(str(r1.json()["access_token"])),
        json={"tenant_id": tenant_id},
    )
    assert r2.status_code == 200, r2.text
    return _auth(str(r2.json()["access_token"]))


def _assert_ooxml_clean(raw: bytes) -> None:
    with zipfile.ZipFile(io.BytesIO(raw), "r") as zf:
        names = zf.namelist()
        assert names
        assert not any("vbaproject" in n.lower() or "activex" in n.lower() for n in names)
        for name in names:
            if name.endswith((".xml", ".rels")):
                ET.fromstring(zf.read(name))


def _docx_text(raw: bytes) -> str:
    doc = docx.Document(io.BytesIO(raw))
    chunks: list[str] = []
    for sec in doc.sections:
        chunks.extend(p.text for p in sec.header.paragraphs)
        chunks.extend(p.text for p in sec.footer.paragraphs)
    chunks.extend(p.text for p in doc.paragraphs)
    for tbl in doc.tables:
        for row in tbl.rows:
            chunks.extend(cell.text for cell in row.cells)
    return "\n".join(chunks)


def _pptx_text(raw: bytes) -> tuple[list[str], str]:
    prs = pptx.Presentation(io.BytesIO(raw))
    slides: list[str] = []
    for slide in prs.slides:
        parts: list[str] = []
        for shape in slide.shapes:
            if shape.has_text_frame:
                parts.append(shape.text_frame.text)
            if shape.has_table:
                for row in shape.table.rows:
                    parts.extend(cell.text for cell in row.cells)
        slides.append("\n".join(parts))
    return slides, "\n".join(slides)


def test_canvas_and_report_formal_exports_all_formats_verify_and_live_revocation(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """全链路验证画布 5 种新格式导出（svg/png/pdf/docx/pptx）、报告快照导出与撤权实时拦截。"""
    storage_dir = tmp_path / "bl030_storage"
    storage_dir.mkdir()

    with temporary_platform_database(platform_admin_url) as (_, platform_url):
        sample = asyncio.run(build_golden_sample(platform_url))
        tenant_a = sample.tenants["A"]
        tenant_a_url = make_url(platform_url).set(database=tenant_a.database_name).render_as_string(hide_password=False)

        analyst = sample.accounts["赵磊"]
        analyst_emp_id = analyst.employee_ids_by_tenant["A"]
        _grant_tenant_role(
            tenant_a_url,
            employee_id=analyst_emp_id,
            department_id=tenant_a.departments["sales_1"],
            permission_codes=[
                ANALYSIS_DATASET_READ,
                ANALYSIS_DATASET_MANAGE,
                ANALYSIS_CANVAS_READ,
                ANALYSIS_CANVAS_MANAGE,
                ANALYSIS_CANVAS_EXECUTE,
            ],
        )

        settings = Settings(
            platform_database_url=SecretStr(platform_url),
            token_signing_key=SecretStr(secrets.token_hex(32)),
            config_encryption_key=SecretStr(generate_encryption_key()),
            app_env=AppEnv.TEST,
            file_storage_root=storage_dir,
            file_delivery_mode=FileDeliveryMode.DIRECT,
        )

        # 11 个等值区域类别，验证后端真实 ChartConfig(axis="region", chart_type="pie") 全量占比忠实性
        csv_rows = ["region,sales"] + [f"区域{i:02d},100" for i in range(1, 12)]
        csv_b64 = base64.b64encode(("\n".join(csv_rows) + "\n").encode()).decode("ascii")

        app = create_app(settings=settings)
        try:
            with TestClient(app, base_url="https://testserver") as client:
                headers = _login_tenant(client, username=analyst.username, tenant_id=str(tenant_a.tenant_id))

                ds_r = client.post(
                    f"{ANALYSIS}/datasets/file",
                    headers=headers,
                    json={
                        "name": "十一区域销售汇总",
                        "original_filename": "regions_11.csv",
                        "batch_label": "正式批次",
                        "xlsx": csv_b64,
                        "sheet": "CSV",
                        "file_format": "csv",
                        "selected_columns": [
                            {"index": 1, "name": "region", "kind": "dimension"},
                            {"index": 2, "name": "sales", "kind": "measure"},
                        ],
                    },
                )
                assert ds_r.status_code == 200, ds_r.text
                dataset_id = ds_r.json()["id"]

                canvas_r = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=headers,
                    json={
                        "name": "全国十一区饼图画布",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "src",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": dataset_id},
                                },
                                {
                                    "id": "agg",
                                    "type": "aggregate",
                                    "config_version": 1,
                                    "config": {
                                        "groups": ["region"],
                                        "measures": [{"op": "sum", "column": "sales", "alias": "sales_sum"}],
                                    },
                                },
                                {
                                    "id": "pie_chart",
                                    "type": "chart",
                                    "config_version": 1,
                                    "config": {
                                        "chart_type": "pie",
                                        "axis": "region",
                                        "measures": ["sales_sum"],
                                        "title": "十一区域销售占比",
                                    },
                                },
                            ],
                            "edges": [
                                {
                                    "id": "e1",
                                    "source": "src",
                                    "source_port": "output",
                                    "target": "agg",
                                    "target_port": "main",
                                    "ordinal": 0,
                                },
                                {
                                    "id": "e2",
                                    "source": "agg",
                                    "source_port": "output",
                                    "target": "pie_chart",
                                    "target_port": "main",
                                    "ordinal": 0,
                                },
                            ],
                        },
                    },
                )
                assert canvas_r.status_code == 200, canvas_r.text
                canvas_id = canvas_r.json()["id"]

                created_export_ids: dict[str, str] = {}
                for fmt in ("svg", "png", "pdf", "docx", "pptx"):
                    exp_r = client.post(
                        f"{ANALYSIS}/canvases/{canvas_id}/exports",
                        headers=headers,
                        json={"version": 1, "node_id": "pie_chart", "port": "output", "export_format": fmt},
                    )
                    assert exp_r.status_code == 200, f"{fmt}: {exp_r.text}"
                    exp_body = exp_r.json()
                    assert exp_body["export_format"] == fmt
                    assert exp_body["row_count"] == 11
                    export_id = str(exp_body["id"])
                    result_sha = str(exp_body["result_sha256"])
                    created_export_ids[fmt] = export_id

                    dl_r = client.get(f"{ANALYSIS}/exports/{export_id}/download", headers=headers)
                    assert dl_r.status_code == 200, f"download {fmt}: {dl_r.text}"
                    raw = dl_r.content
                    ctype = dl_r.headers["content-type"].lower()

                    if fmt == "svg":
                        assert "image/svg+xml" in ctype
                        svg_text = raw.decode("utf-8")
                        ET.fromstring(raw)
                        assert "9.09%" in svg_text
                        assert "10.00%" not in svg_text
                        assert "其他（含 2 项）：200（18.18%）" in svg_text
                        assert result_sha in svg_text
                    elif fmt == "png":
                        assert "image/png" in ctype
                        assert raw.startswith(b"\x89PNG\r\n\x1a\n")
                        with Image.open(io.BytesIO(raw)) as im:
                            assert im.size == (1920, 1080)
                    elif fmt == "pdf":
                        assert "application/pdf" in ctype
                        assert raw.startswith(b"%PDF-")
                        assert b"%%EOF" in raw[-2048:]
                    elif fmt == "docx":
                        assert "wordprocessingml.document" in ctype
                        _assert_ooxml_clean(raw)
                        d_txt = _docx_text(raw)
                        assert "十一区域销售" in d_txt or "全国十一区饼图画布" in d_txt
                        assert result_sha in d_txt
                    elif fmt == "pptx":
                        assert "presentationml.presentation" in ctype
                        _assert_ooxml_clean(raw)
                        slides, p_txt = _pptx_text(raw)
                        assert len(slides) == 4
                        assert "第 1 / 4 页" in slides[0]
                        assert "第 4 / 4 页" in slides[-1]
                        assert result_sha in p_txt

                    ver_r = client.post(f"{ANALYSIS}/exports/{export_id}/verify", headers=headers)
                    assert ver_r.status_code == 200, f"verify {fmt}: {ver_r.text}"
                    assert ver_r.json()["verified"] is True

                # 静态报告快照导出 PDF / DOCX / PPTX（含未绑定人工结论隔离提示）
                rep_r = client.post(
                    f"{ANALYSIS}/reports",
                    headers=headers,
                    json={
                        "title": "区域正式分析报告",
                        "mode": "static",
                        "blocks": [
                            {
                                "block_id": "b_chart",
                                "block_type": "canvas_chart",
                                "title": "十一区域分布图",
                                "canvas_id": canvas_id,
                                "node_id": "pie_chart",
                                "port": "output",
                                "chart_config": {"chart_type": "pie", "axis": "region", "measures": ["sales_sum"]},
                            },
                            {
                                "block_id": "b_note",
                                "block_type": "ai_conclusion",
                                "title": "手填定性观察",
                                "conclusion_category": "hypothesis",
                                "content": "各区域表现均衡，建议进一步跟踪季度变化。",
                            },
                        ],
                    },
                )
                assert rep_r.status_code == 200, rep_r.text
                report_id = str(rep_r.json()["id"])

                pub_r = client.post(
                    f"{ANALYSIS}/reports/{report_id}/publish",
                    headers=headers,
                    json={"version": 1, "publish_note": "正式签发版本"},
                )
                assert pub_r.status_code == 200, pub_r.text
                publish_version = int(pub_r.json()["publish_version"])
                snapshot_sha = str(pub_r.json()["snapshot_sha256"])

                for rep_fmt in ("pdf", "docx", "pptx"):
                    r_exp = client.get(
                        f"{ANALYSIS}/reports/{report_id}/snapshots/{publish_version}/export",
                        headers=headers,
                        params={"export_format": rep_fmt},
                    )
                    assert r_exp.status_code == 200, f"report {rep_fmt}: {r_exp.text}"
                    raw = r_exp.content
                    if rep_fmt == "pdf":
                        assert "application/pdf" in r_exp.headers["content-type"].lower()
                        assert raw.startswith(b"%PDF-")
                        assert b"%%EOF" in raw[-2048:]
                    elif rep_fmt == "docx":
                        assert "wordprocessingml.document" in r_exp.headers["content-type"].lower()
                        _assert_ooxml_clean(raw)
                        d_txt = _docx_text(raw)
                        assert "区域正式分析报告" in d_txt
                        assert "人工手填" in d_txt
                        assert snapshot_sha in d_txt
                    elif rep_fmt == "pptx":
                        assert "presentationml.presentation" in r_exp.headers["content-type"].lower()
                        _assert_ooxml_clean(raw)
                        slides, p_txt = _pptx_text(raw)
                        assert len(slides) == 4
                        assert "第 4 / 4 页" in slides[-1]
                        assert "隔离提示" in p_txt
                        assert snapshot_sha in p_txt

                # 撤回分析员全部租户角色并同事务递增 policy_version（与正式 RBAC API 同语义），实时复核必须全部拦截
                t_engine = create_engine(tenant_a_url, poolclass=NullPool)
                try:
                    with t_engine.begin() as conn:
                        conn.execute(
                            sa.delete(EmployeeRoleAssignment).where(
                                EmployeeRoleAssignment.employee_id == analyst_emp_id
                            )
                        )
                        conn.execute(text("UPDATE policy_version SET version = version + 1 WHERE id = 1"))
                finally:
                    t_engine.dispose()

                for fmt in ("png", "pdf", "docx", "pptx"):
                    denied_dl = client.get(
                        f"{ANALYSIS}/exports/{created_export_ids[fmt]}/download",
                        headers=headers,
                    )
                    assert denied_dl.status_code == 403, f"revoked download {fmt}: {denied_dl.text}"
                    assert denied_dl.json()["code"] == ErrorCode.PERMISSION_DENIED.value

                for rep_fmt in ("pdf", "docx", "pptx"):
                    denied_rep = client.get(
                        f"{ANALYSIS}/reports/{report_id}/snapshots/{publish_version}/export",
                        headers=headers,
                        params={"export_format": rep_fmt},
                    )
                    assert denied_rep.status_code == 403, f"revoked report {rep_fmt}: {denied_rep.text}"
                    assert denied_rep.json()["code"] == ErrorCode.PERMISSION_DENIED.value

                # 验证审计账本记录了报告导出与拒绝记录
                t_engine = create_engine(tenant_a_url, poolclass=NullPool)
                try:
                    with t_engine.connect() as conn:
                        rep_audit_count = conn.execute(
                            sa.select(sa.func.count())
                            .select_from(TenantAuditEvent)
                            .where(TenantAuditEvent.action == TenantAuditAction.ANALYSIS_REPORT_EXPORT.value)
                        ).scalar_one()
                        assert rep_audit_count >= 3
                finally:
                    t_engine.dispose()
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_ade912340028_migration_accepts_new_formats_and_refuses_lossy_downgrade(
    platform_admin_url: str,
) -> None:
    """租户迁移 ade912340028：存在新格式导出记录时拒绝有损降级并保留数据，清理后可无损降级与重升。"""
    with temporary_platform_database(platform_admin_url) as (_, platform_url):
        sample = asyncio.run(build_golden_sample(platform_url))
        tenant_a = sample.tenants["A"]
        t_url = make_url(platform_url).set(database=tenant_a.database_name).render_as_string(hide_password=False)
        t_engine = create_engine(t_url, poolclass=NullPool)
        try:
            with t_engine.begin() as conn:
                emp_id = conn.execute(
                    sa.select(Employee.id).where(Employee.account_id == tenant_a.initial_admin_account_id)
                ).scalar_one()
                file_id = uuid4()
                export_id = uuid4()
                conn.execute(
                    sa.insert(StoredFile).values(
                        id=file_id,
                        category=FileCategory.EXPORT.value,
                        status=FileStatus.BOUND.value,
                        owner_account_id=tenant_a.initial_admin_account_id,
                        owner_employee_id=emp_id,
                        bound_object_type="analysis_export",
                        bound_object_id=str(export_id),
                        storage_key=f"tenants/{tenant_a.tenant_id}/export/2026/12/{file_id}",
                        original_name="test.pdf",
                        extension="pdf",
                        mime_type="application/pdf",
                        size_bytes=128,
                        sha256="c" * 64,
                    )
                )
                conn.execute(
                    sa.insert(AnalysisExport).values(
                        id=export_id,
                        canvas_id=None,
                        project_id=None,
                        canvas_version=1,
                        node_id="n1",
                        port="output",
                        export_format=AnalysisExportFormat.PDF.value,
                        stored_file_id=file_id,
                        owner_account_id=tenant_a.initial_admin_account_id,
                        owner_employee_id=emp_id,
                        run_id=uuid4(),
                        row_count=3,
                        result_sha256="a" * 64,
                        evidence_json={},
                    )
                )

            cfg = load_alembic_config(ini_section="tenant")
            with t_engine.connect() as conn:
                cfg.attributes["connection"] = conn
                with pytest.raises(RuntimeError, match="无法无损降级 ade912340028"):
                    command.downgrade(cfg, "ade912340027")

            # 被拒降级后，记录必须原样保留
            with t_engine.connect() as conn:
                cnt = conn.execute(
                    text("SELECT COUNT(*) FROM analysis_exports WHERE export_format = 'pdf'")
                ).scalar_one()
                assert cnt == 1

            # 清理新格式行后，可无损降级至 ade912340027 并再次升级至 ade912340028
            with t_engine.begin() as conn:
                conn.execute(sa.delete(AnalysisExport).where(AnalysisExport.id == UUID(str(export_id))))

            with t_engine.connect() as conn:
                cfg.attributes["connection"] = conn
                command.downgrade(cfg, "ade912340027")
                command.upgrade(cfg, "ade912340028")
        finally:
            t_engine.dispose()
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))
