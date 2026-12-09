"""V2-Pack 5 考核方案文档解析（含 Zip 炸弹拦截）、AI 外发脱敏白名单、原文出处校验与月度 Diff 单元测试。"""

from __future__ import annotations

import io
import json
import zipfile
from uuid import uuid4

import openpyxl
import pytest
from pydantic_ai.messages import ModelRequest, UserPromptPart

from app.ai.egress import EGRESS_WHITELIST, filter_for_egress, project_for_egress
from app.ai.gateway import get_scene_model_timeout_seconds
from app.core.config_registry import DEFAULT_AI_MODEL_TIMEOUT_LONG_SECONDS
from app.core.config_store import ConfigStore, bind_config_store
from app.core.errors import AppError, ErrorCode
from app.core.secret_box import SecretBox, generate_encryption_key
from app.db.ai_enums import AiScene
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
)
from app.modules.assessments.diff import (
    compute_definition_hash,
    compute_metric_hash,
    diff_formula_definitions,
    validate_extracted_formula,
)
from app.modules.assessments.document_parser import (
    MAX_ZIP_ENTRY_COUNT,
    MAX_ZIP_UNCOMPRESSED_BYTES,
    extract_document_text,
)


def _make_sample_docx_bytes(paragraphs: list[str], table_rows: list[list[str]] | None = None) -> bytes:
    w_ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    body_parts: list[str] = [f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in paragraphs]
    if table_rows:
        tr_xml = "".join(
            "<w:tr>" + "".join(f"<w:tc><w:p><w:r><w:t>{cell}</w:t></w:r></w:p></w:tc>" for cell in row) + "</w:tr>"
            for row in table_rows
        )
        body_parts.append(f"<w:tbl>{tr_xml}</w:tbl>")
    doc_xml = (
        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<w:document xmlns:w="{w_ns}"><w:body>{"".join(body_parts)}</w:body></w:document>'
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", '<?xml version="1.0"?><Types/>')
        zf.writestr("word/document.xml", doc_xml.encode("utf-8"))
    return buf.getvalue()


def _make_sample_xlsx_bytes() -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "考核方案"
    ws.append(["指标名称", "权重", "规则说明"])
    ws.append(["销售业绩达成率", "60%", "按实际销售额/目标销售额线性计分，封顶120分"])
    ws.append(["回款占比得分", "40%", "回款金额/开票金额分档计分"])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _build_base_formula(*, version: int = 1, sales_weight: float = 0.6) -> FormulaDefinition:
    return FormulaDefinition(
        formula_code="sales_monthly",
        version=version,
        name="销售部月度考核方案",
        effective_month="2026-11",
        inputs=[
            InputBindingSpec(column_name="employee_no", label="工号", data_type=InputColumnType.STRING),
            InputBindingSpec(column_name="department_code", label="部门", data_type=InputColumnType.STRING),
            InputBindingSpec(column_name="sales_actual", label="实际销售额", data_type=InputColumnType.FLOAT),
            InputBindingSpec(column_name="sales_target", label="目标销售额", data_type=InputColumnType.FLOAT),
            InputBindingSpec(column_name="collection_amount", label="回款金额", data_type=InputColumnType.FLOAT),
            InputBindingSpec(column_name="invoice_amount", label="开票金额", data_type=InputColumnType.FLOAT),
        ],
        metrics=[
            MetricDefinition(
                code="sales_achievement",
                name="销售业绩达成率",
                weight=sales_weight,
                input_columns=["sales_actual", "sales_target"],
                steps=[
                    AchievementRateStep(actual_column="sales_actual", target_column="sales_target"),
                    PiecewiseScoreStep(
                        mode="step",
                        bands=[PiecewiseBand(min_value=1.0, max_value=None, score=100.0)],
                        default_score=60.0,
                    ),
                    CapFloorStep(min_score=0.0, max_score=120.0),
                ],
                source_excerpt="销售业绩按实际/目标达成率计分，权重60%。",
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
                        bands=[PiecewiseBand(min_value=0.9, max_value=None, score=100.0)],
                        default_score=70.0,
                    ),
                ],
                source_excerpt="回款占比达到90%及以上得100分，权重40%。",
            ),
        ],
    )


def test_extract_document_text_supports_txt_md_csv_xlsx_and_docx() -> None:
    txt_out = extract_document_text("销售业绩权重60%，回款占比权重40%".encode(), extension="txt")
    assert "销售业绩权重60%" in txt_out

    md_out = extract_document_text("# 12月考核方案\n- 销售业绩权重60%".encode(), extension="md")
    assert "12月考核方案" in md_out

    csv_out = extract_document_text("指标,权重\n销售业绩,60%\n".encode(), extension="csv")
    assert "销售业绩 | 60%" in csv_out

    xlsx_out = extract_document_text(_make_sample_xlsx_bytes(), extension="xlsx")
    assert "[工作表: 考核方案]" in xlsx_out
    assert "销售业绩达成率 | 60%" in xlsx_out

    docx_bytes = _make_sample_docx_bytes(
        paragraphs=["2026年12月销售部考核方案", "第一条：销售业绩权重60%，封顶120分。"],
        table_rows=[["指标", "权重"], ["回款占比", "40%"]],
    )
    docx_out = extract_document_text(docx_bytes, extension="docx")
    assert "2026年12月销售部考核方案" in docx_out
    assert "回款占比 | 40%" in docx_out


def test_extract_document_text_blocks_zip_bombs_entry_flood_xxe_and_bad_ext() -> None:
    # 1) Zip Bomb：高压缩比零字节载荷解压超 10 MB 上限必须拦截
    bomb_buf = io.BytesIO()
    with zipfile.ZipFile(bomb_buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("word/document.xml", b"A" * (MAX_ZIP_UNCOMPRESSED_BYTES + 1024))
    with pytest.raises(AppError) as bomb_exc:
        extract_document_text(bomb_buf.getvalue(), extension="docx")
    assert bomb_exc.value.code is ErrorCode.VALIDATION_FAILED
    assert bomb_exc.value.detail is not None
    assert bomb_exc.value.detail.get("reason") == "zip_bomb_detected"

    # 2) Zip 条目数量洪水超过上限拦截
    flood_buf = io.BytesIO()
    with zipfile.ZipFile(flood_buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for i in range(MAX_ZIP_ENTRY_COUNT + 5):
            zf.writestr(f"entry_{i}.txt", b"x")
    with pytest.raises(AppError) as flood_exc:
        extract_document_text(flood_buf.getvalue(), extension="xlsx")
    assert flood_exc.value.code is ErrorCode.VALIDATION_FAILED
    assert flood_exc.value.detail is not None
    assert flood_exc.value.detail.get("reason") == "zip_entry_limit_exceeded"

    # 3) XML 实体炸弹 / DOCTYPE 拦截（含位于 4096 字节之后的声明）
    for xml_payload in (
        b'<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY lol "lol">]><w:document/>',
        b'<?xml version="1.0"?>' + (b" " * 5000) + b'<!DOCTYPE lolz [<!ENTITY lol "lol">]><w:document/>',
    ):
        xxe_buf = io.BytesIO()
        with zipfile.ZipFile(xxe_buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("word/document.xml", xml_payload)
        with pytest.raises(AppError) as xxe_exc:
            extract_document_text(xxe_buf.getvalue(), extension="docx")
        assert xxe_exc.value.code is ErrorCode.VALIDATION_FAILED
        assert "XML 实体" in xxe_exc.value.message

    # 3b) 损坏压缩流 / 加密条目统一拦截为 422 VALIDATION_FAILED
    corrupt_zip = bytearray(_make_sample_docx_bytes(paragraphs=["测试正文" * 20]))
    # 破坏压缩载荷字节以触发 zlib.error 或 BadZipFile
    payload_idx = bytes(corrupt_zip).find(b"word/document.xml")
    assert payload_idx > 0
    corrupt_zip[payload_idx + 20] ^= 0xFF
    corrupt_zip[payload_idx + 21] ^= 0xFF
    with pytest.raises(AppError) as corrupt_exc:
        extract_document_text(bytes(corrupt_zip), extension="docx")
    assert corrupt_exc.value.code is ErrorCode.VALIDATION_FAILED

    # 4) 不支持的扩展名拦截
    with pytest.raises(AppError) as ext_exc:
        extract_document_text(b"binary", extension="exe")
    assert ext_exc.value.code is ErrorCode.VALIDATION_FAILED


def test_assessment_extract_egress_whitelist_redacts_pii_and_strips_employee_rows() -> None:
    assert AiScene.ASSESSMENT_EXTRACT in EGRESS_WHITELIST
    defaults_store = ConfigStore.create_defaults_store(secret_box=SecretBox(generate_encryption_key()))
    with bind_config_store(defaults_store):
        assert get_scene_model_timeout_seconds(AiScene.ASSESSMENT_EXTRACT, tenant_id=uuid4()) == (
            DEFAULT_AI_MODEL_TIMEOUT_LONG_SECONDS
        )

    raw_payload = {
        "scheme_code": "sales_monthly",
        "scheme_name": "销售考核方案",
        "effective_month": "2026-12",
        "version_no": 1,
        "document_text": "联系人手机 13812345678，身份证 110101199001011234，邮箱 hr@example.com，销售业绩权重60%。",
        "data_source_tables": [
            {
                "table_name": "monthly_sales",
                "columns": [{"column_name": "sales_actual", "data_type": "numeric", "is_nullable": False}],
            }
        ],
        # 故意注入禁止外发的员工明细行与敏感字段，必须被白名单与黑名单双重剔除
        "employees": [{"employee_no": "E001", "display_name": "张三", "salary": 20000}],
        "employee_rows": [{"employee_no": "E001", "sales_actual": 99999}],
        "phone": "13812345678",
        "api_key": "sk-secret-value-1234567890",
    }
    projected = project_for_egress(AiScene.ASSESSMENT_EXTRACT, raw_payload)
    assert "employees" not in projected
    assert "employee_rows" not in projected
    assert "phone" not in projected
    assert "api_key" not in projected
    assert projected["scheme_code"] == "sales_monthly"
    assert "13812345678" not in projected["document_text"]
    assert "110101199001011234" not in projected["document_text"]
    assert "hr@example.com" not in projected["document_text"]
    assert "销售业绩权重60%" in projected["document_text"]

    # 同样验证 filter_for_egress 对完整消息体执行脱敏
    msgs = [ModelRequest(parts=[UserPromptPart(content=json.dumps(raw_payload, ensure_ascii=False))])]
    filtered = filter_for_egress(AiScene.ASSESSMENT_EXTRACT, msgs)
    part = filtered[0].parts[0]
    assert isinstance(part, UserPromptPart)
    content = part.content
    assert isinstance(content, str)
    assert "13812345678" not in content
    assert "110101199001011234" not in content
    assert "employees" not in content


def test_validate_extracted_formula_requires_non_blank_source_excerpt() -> None:
    formula = _build_base_formula()
    no_excerpt_metric = formula.metrics[0].model_copy(update={"source_excerpt": "   "})
    bad_formula = formula.model_copy(update={"metrics": [no_excerpt_metric, formula.metrics[1]]})

    with pytest.raises(ValueError, match="source_excerpt"):
        validate_extracted_formula(
            bad_formula,
            scheme_code="sales-monthly",
            scheme_name="销售部月度考核方案",
            effective_month="2026-12",
            version_no=2,
        )

    valid = validate_extracted_formula(
        formula,
        scheme_code="sales-monthly",
        scheme_name="销售部月度考核方案",
        effective_month="2026-12",
        version_no=2,
    )
    assert valid.formula_code == "sales_monthly"
    assert valid.effective_month == "2026-12"
    assert valid.version == 2


def test_diff_formula_definitions_classifies_added_removed_modified_unchanged() -> None:
    baseline = _build_base_formula(version=1, sales_weight=0.6)
    modified_sales = baseline.metrics[0].model_copy(update={"weight": 0.5})
    added_quality = MetricDefinition(
        code="quality_control",
        name="质量控制",
        weight=0.1,
        input_columns=["sales_actual", "sales_target"],
        steps=[
            AchievementRateStep(actual_column="sales_actual", target_column="sales_target"),
            PiecewiseScoreStep(
                mode="step",
                bands=[PiecewiseBand(min_value=1.0, max_value=None, score=100.0)],
                default_score=80.0,
            ),
        ],
        source_excerpt="新增质量控制指标，权重10%。",
    )
    current = baseline.model_copy(
        update={
            "version": 2,
            "effective_month": "2026-12",
            "metrics": [modified_sales, added_quality],
        }
    )

    assert compute_definition_hash(current) != compute_definition_hash(baseline)
    assert compute_metric_hash(modified_sales) != compute_metric_hash(baseline.metrics[0])

    diff = diff_formula_definitions(
        formula_version_id=uuid4(),
        effective_month="2026-12",
        current=current,
        baseline=baseline,
        baseline_version_id=uuid4(),
        baseline_effective_month="2026-11",
        baseline_version_no=1,
    )
    assert diff.added_count == 1
    assert diff.removed_count == 1
    assert diff.modified_count == 1
    assert diff.unchanged_count == 0
    by_code = {item.metric_code: item for item in diff.items}
    assert by_code["quality_control"].change_type == "added"
    assert by_code["collection_ratio"].change_type == "removed"
    assert by_code["sales_achievement"].change_type == "modified"
    assert [c.field for c in by_code["sales_achievement"].changed_fields] == ["weight"]
