import {
  AchievementRateStepDirection,
  ErrorCode,
  InputColumnType,
  PiecewiseScoreStepMode,
  RoundingMode,
  type ErrorResponseDetail,
  type FormulaDefinition,
} from '@/api/generated/model'
import { resolveApprovalError } from '@/features/approvals/utils/approval-helpers'
import { resolveAssessmentActionError } from '@/features/assessments/utils/assessment-helpers'
import {
  buildTrialSampleTemplate,
  formatTrialDelta,
  parsePastedTrialData,
  serializeTrialRowsToRequest,
} from '@/features/assessments/utils/trial-run-helpers'
import { ApiError } from '@/lib/api-client'

function makeSampleFormula(): FormulaDefinition {
  return {
    formula_code: 'sales_monthly',
    version: 1,
    name: '销售部月度绩效考核方案',
    effective_month: '2026-12',
    precision_scale: 2,
    rounding_mode: RoundingMode.half_up,
    inputs: [
      {
        column_name: 'employee_no',
        label: '员工工号',
        data_type: InputColumnType.string,
        required: true,
        allow_null: false,
      },
      {
        column_name: 'department_code',
        label: '部门编码',
        data_type: InputColumnType.string,
        required: true,
        allow_null: false,
      },
      {
        column_name: 'sales_actual',
        label: '实际销售额',
        data_type: InputColumnType.float,
        required: true,
        allow_null: false,
      },
      {
        column_name: 'sales_target',
        label: '目标销售额',
        data_type: InputColumnType.float,
        required: true,
        allow_null: false,
      },
    ],
    validation: {
      key_column: 'employee_no',
    },
    metrics: [
      {
        code: 'sales_achievement',
        name: '销售业绩达成率',
        weight: 0.7,
        input_columns: ['sales_actual', 'sales_target'],
        steps: [
          {
            op: 'achievement_rate',
            actual_column: 'sales_actual',
            target_column: 'sales_target',
            direction: AchievementRateStepDirection.higher_is_better,
          },
          {
            op: 'piecewise_score',
            mode: PiecewiseScoreStepMode.step,
            bands: [{ min_value: 1, max_value: null, include_min: true, include_max: false, score: 100 }],
            default_score: 60,
          },
        ],
      },
      {
        code: 'quality_bonus',
        name: '质量附加分',
        weight: 0.3,
        input_columns: ['sales_actual'],
        steps: [{ op: 'cap_floor', min_score: 0, max_score: 100 }],
      },
    ],
  }
}

function makeApiError(code: ErrorCode, detail: ErrorResponseDetail = null, status = 409): ApiError {
  return new ApiError(status, {
    code,
    message: 'RAW_BACKEND_INTERNAL_MESSAGE_SHOULD_NOT_BE_PARSED',
    detail,
  })
}

describe('标准答案试算解析与请求构造辅助函数', () => {
  test('根据公式定义生成可用的示例模板行与 TSV/JSON 文本', () => {
    const formula = makeSampleFormula()
    const template = buildTrialSampleTemplate(formula)

    expect(template.rows).toHaveLength(2)
    expect(template.rows[0]?.inputs.employee_no).toBe('E001')
    expect(template.tsvText).toContain('employee_no\tdepartment_code\tsales_actual\tsales_target')
    expect(template.tsvText).toContain('expected_total_score')
    expect(template.tsvText).toContain('expected_sales_achievement')
    expect(template.jsonText).toContain('"sample_rows"')
    expect(template.jsonText).toContain('"expectations"')
  })

  test('解析 Excel 粘贴的 TSV（支持中英文表头）并转换为标准试算请求', () => {
    const formula = makeSampleFormula()
    const rawTsv = [
      '员工工号\t部门编码\t实际销售额\t目标销售额\t期望总分\texpected_sales_achievement\t期望_质量附加分',
      'E101\tSALES_EAST\t120000\t100000\t96.5\t100\t88.33',
      'E102\tSALES_SOUTH\t85000\t100000\t75\t80\t63.33',
    ].join('\n')

    const parsed = parsePastedTrialData(rawTsv, formula)
    expect(parsed.ok).toBe(true)
    if (!parsed.ok) return

    expect(parsed.rows).toHaveLength(2)
    const serialized = serializeTrialRowsToRequest(parsed.rows, formula, 4)
    expect(serialized.ok).toBe(true)
    if (!serialized.ok) return

    expect(serialized.request).toEqual({
      expected_row_version: 4,
      sample_rows: [
        { employee_no: 'E101', department_code: 'SALES_EAST', sales_actual: 120000, sales_target: 100000 },
        { employee_no: 'E102', department_code: 'SALES_SOUTH', sales_actual: 85000, sales_target: 100000 },
      ],
      expectations: [
        {
          employee_no: 'E101',
          expected_total_score: 96.5,
          expected_metrics: [
            { metric_code: 'sales_achievement', expected_final_score: 100 },
            { metric_code: 'quality_bonus', expected_final_score: 88.33 },
          ],
        },
        {
          employee_no: 'E102',
          expected_total_score: 75,
          expected_metrics: [
            { metric_code: 'sales_achievement', expected_final_score: 80 },
            { metric_code: 'quality_bonus', expected_final_score: 63.33 },
          ],
        },
      ],
    })
  })

  test('解析 JSON 格式（sample_rows + expectations 结构）并正确回填表格行', () => {
    const formula = makeSampleFormula()
    const rawJson = JSON.stringify({
      sample_rows: [{ employee_no: 'E201', department_code: 'OPS', sales_actual: 90, sales_target: 100 }],
      expectations: [
        {
          employee_no: 'E201',
          expected_total_score: 82,
          expected_metrics: [{ metric_code: 'sales_achievement', expected_final_score: 85 }],
        },
      ],
    })

    const parsed = parsePastedTrialData(rawJson, formula)
    expect(parsed.ok).toBe(true)
    if (!parsed.ok) return
    expect(parsed.rows).toHaveLength(1)
    expect(parsed.rows[0]?.inputs.employee_no).toBe('E201')
    expect(parsed.rows[0]?.expectedTotalScore).toBe('82')
    expect(parsed.rows[0]?.expectedMetrics.sales_achievement).toBe('85')
  })

  test('粘贴内容缺少必填列或未提供任何期望得分时返回明确中文校验错误', () => {
    const formula = makeSampleFormula()
    const missingColCsv = ['employee_no,department_code,sales_actual,expected_total_score', 'E001,SALES,100,90'].join(
      '\n',
    )
    const missingRes = parsePastedTrialData(missingColCsv, formula)
    expect(missingRes.ok).toBe(false)
    if (!missingRes.ok) {
      expect(missingRes.errors.join(' ')).toContain('sales_target')
    }

    const noExpectCsv = ['employee_no,department_code,sales_actual,sales_target', 'E001,SALES,100,100'].join('\n')
    const noExpectParsed = parsePastedTrialData(noExpectCsv, formula)
    expect(noExpectParsed.ok).toBe(true)
    if (noExpectParsed.ok) {
      const serialized = serializeTrialRowsToRequest(noExpectParsed.rows, formula, 2)
      expect(serialized.ok).toBe(false)
      if (!serialized.ok) {
        expect(serialized.errors.join(' ')).toContain('期望总分')
      }
    }
  })

  test('格式化差值保留正负号并支持空值兜底', () => {
    expect(formatTrialDelta(2.5)).toBe('+2.5')
    expect(formatTrialDelta(-1.25)).toBe('-1.25')
    expect(formatTrialDelta(0)).toBe('0')
    expect(formatTrialDelta(null)).toBe('—')
  })
})

describe('职责分离、自审拦截与高危审批错误码中文映射（不解析后端 message）', () => {
  test('resolveAssessmentActionError 精确映射 SOD_CONFLICT、APPROVAL_SELF_REVIEW 与 APPROVAL_NO_SECOND_APPROVER', () => {
    const sod = resolveAssessmentActionError(makeApiError(ErrorCode.SOD_CONFLICT), { context: 'publish' })
    expect(sod?.message).toContain('职责分离')
    expect(sod?.message).not.toContain('RAW_BACKEND_INTERNAL_MESSAGE')

    const selfReview = resolveAssessmentActionError(
      makeApiError(ErrorCode.APPROVAL_SELF_REVIEW, { reason: 'same_account' }, 403),
      { context: 'publish' },
    )
    expect(selfReview?.message).toContain('严禁自审')
    expect(selfReview?.message).not.toContain('RAW_BACKEND_INTERNAL_MESSAGE')

    const windowReview = resolveAssessmentActionError(
      makeApiError(ErrorCode.APPROVAL_SELF_REVIEW, { reason: 'password_reset_by_initiator' }, 403),
      { context: 'publish' },
    )
    expect(windowReview?.message).toContain('24 小时独立性')

    const noSecond = resolveAssessmentActionError(makeApiError(ErrorCode.APPROVAL_NO_SECOND_APPROVER), {
      context: 'publish',
    })
    expect(noSecond?.message).toContain('第二名租户管理员')

    const permPublish = resolveAssessmentActionError(makeApiError(ErrorCode.PERMISSION_DENIED, null, 403), {
      context: 'publish',
    })
    expect(permPublish?.message).toContain('assessment:formula:publish_request')
  })

  test('resolveApprovalError 精确映射 SOD_CONFLICT、APPROVAL_SELF_REVIEW 与 ASSESSMENT_STATE_CONFLICT 且不透传原始 message', () => {
    const sod = resolveApprovalError(makeApiError(ErrorCode.SOD_CONFLICT))
    expect(sod?.message).toContain('职责分离')
    expect(sod?.message).not.toContain('RAW_BACKEND_INTERNAL_MESSAGE')

    const selfReview = resolveApprovalError(
      makeApiError(ErrorCode.APPROVAL_SELF_REVIEW, { reason: 'same_account' }, 403),
    )
    expect(selfReview?.message).toContain('严禁自审')
    expect(selfReview?.message).not.toContain('RAW_BACKEND_INTERNAL_MESSAGE')

    const stateConflict = resolveApprovalError(makeApiError(ErrorCode.ASSESSMENT_STATE_CONFLICT))
    expect(stateConflict?.message).toContain('考核公式')
    expect(stateConflict?.message).not.toContain('RAW_BACKEND_INTERNAL_MESSAGE')
  })
})
