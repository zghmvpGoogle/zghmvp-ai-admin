import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'

import { AiThoughtChain, type ThoughtStepItem } from '@/features/ai/components/AiThoughtChain'
import { AI_TOOL_TITLES } from '@/features/ai/constants'

describe('考核只读 AI 工具结果展示卡片 (#218)', () => {
  it('AI_TOOL_TITLES 登记两项考核只读工具的简体中文名称', () => {
    expect(AI_TOOL_TITLES.assessment_results_summary).toBe('考核结果摘要')
    expect(AI_TOOL_TITLES.assessment_indicator_explain).toBe('指标解释')
  })

  it('AiThoughtChain 渲染 assessment_results_summary 专用匿名化汇总卡片', async () => {
    const user = userEvent.setup()
    const steps: ThoughtStepItem[] = [
      {
        toolCallId: 'tc_assess_summary_1',
        toolName: 'assessment_results_summary',
        status: 'completed',
        elapsedMs: 180,
        output: {
          scheme_code: 'sales_monthly',
          scheme_name: '销售月度绩效方案',
          assessment_month: '2026-11',
          department_filter: '销售一部',
          formula_version_no: 2,
          participant_count: 8,
          average_score: 86.25,
          median_score: 88.0,
          min_score: 71.5,
          max_score: 98.4,
          score_bands: [
            { band_label: '90 分及以上', count: 3, ratio: 0.375 },
            { band_label: '80–89 分', count: 4, ratio: 0.5 },
            { band_label: '70–79 分', count: 1, ratio: 0.125 },
          ],
          department_averages: [
            {
              department_name: '销售一部',
              participant_count: 8,
              average_score: 86.25,
              min_score: 71.5,
              max_score: 98.4,
            },
          ],
          top_samples: [
            { employee_label: '员工 #1', department_name: '销售一部', total_score: 98.4, rank: 1, department_rank: 1 },
            { employee_label: '员工 #2', department_name: '销售一部', total_score: 94.0, rank: 2, department_rank: 2 },
          ],
          bottom_samples: [
            { employee_label: '员工 #3', department_name: '销售一部', total_score: 71.5, rank: 8, department_rank: 8 },
          ],
        },
      },
    ]

    render(<AiThoughtChain steps={steps} />)

    await user.click(screen.getByRole('button', { name: /已完成 1 项工具调用/ }))

    expect(screen.getByTestId('ai-thought-step-assessment_results_summary')).toHaveTextContent('考核结果摘要')
    const card = screen.getByTestId('ai-tool-card-assessment-results-summary')
    expect(card).toHaveTextContent('销售月度绩效方案')
    expect(card).toHaveTextContent('2026-11 · 销售一部 · 公式 v2')
    expect(card).toHaveTextContent('匿名口径')
    expect(card).toHaveTextContent('8 人')
    expect(card).toHaveTextContent('86.25')
    expect(card).toHaveTextContent('88.00')
    expect(card).toHaveTextContent('98.40 / 71.50')
    expect(card).toHaveTextContent('90 分及以上：3人')
    expect(card).toHaveTextContent('员工 #1')
    expect(card).toHaveTextContent('员工 #3')
  })

  it('AiThoughtChain 渲染 assessment_indicator_explain 专用指标解释卡片', async () => {
    const user = userEvent.setup()
    const steps: ThoughtStepItem[] = [
      {
        toolCallId: 'tc_assess_explain_1',
        toolName: 'assessment_indicator_explain',
        status: 'completed',
        elapsedMs: 95,
        output: {
          scheme_code: 'sales_monthly',
          scheme_name: '销售月度绩效方案',
          formula_version_no: 1,
          formula_effective_month: '2026-11',
          metric_code: 'sales_achievement',
          metric_name: '销售额达成',
          weight: 0.6,
          precision_scale: 2,
          normalize_weights: false,
          input_columns: [
            { column_name: 'sales_actual', label: '实际销售额', required: true },
            { column_name: 'sales_target', label: '目标销售额', required: true },
          ],
          source_excerpt: '销售额达成率 = 实际销售额 / 目标销售额，按区间线性插值计分，最高 115 分封顶。',
          steps: [
            {
              step_no: 1,
              op: 'achievement_rate',
              op_label: '达成率计算',
              description: '计算正向达成率（越高越好）：「实际销售额」÷「目标销售额」。',
            },
            {
              step_no: 2,
              op: 'cap_floor',
              op_label: '封顶保底裁剪',
              description: '对当前指标得分应用封顶保底裁剪（保底 0 分、封顶 115 分）。',
            },
          ],
          total_score_rule: '总分汇总方式：按各指标权重直接加权求和；总分上下界：保底 0 分、封顶 120 分。',
        },
      },
    ]

    render(<AiThoughtChain steps={steps} />)

    await user.click(screen.getByRole('button', { name: /已完成 1 项工具调用/ }))

    expect(screen.getByTestId('ai-thought-step-assessment_indicator_explain')).toHaveTextContent('指标解释')
    const card = screen.getByTestId('ai-tool-card-assessment-indicator-explain')
    expect(card).toHaveTextContent('销售额达成')
    expect(card).toHaveTextContent('sales_achievement')
    expect(card).toHaveTextContent('权重 60%')
    expect(card).toHaveTextContent('实际销售额')
    expect(card).toHaveTextContent('目标销售额')
    expect(card).toHaveTextContent('达成率计算')
    expect(card).toHaveTextContent('封顶保底裁剪')
    expect(card).toHaveTextContent('原文依据：')
    expect(card).toHaveTextContent('总分汇总方式：')
  })
})
