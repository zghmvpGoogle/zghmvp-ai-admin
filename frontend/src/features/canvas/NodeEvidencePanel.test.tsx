import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi } from 'vitest'
import { NodeEvidencePanel, type NodeEvidence, type PortResultWithEvidence } from './NodeEvidencePanel'
import { ResultPanel } from './ResultPanel'

const fullDedupEvidence: NodeEvidence = {
  run_id: '11111111-1111-4111-8111-111111111111',
  node_id: 'dedup',
  node_type: 'deduplicate',
  execution_mode: 'full',
  is_sample: false,
  sample_limitation: null,
  input_row_counts: { main: 4 },
  output_row_count: 3,
  row_delta: -1,
  truncated: false,
  source_versions: [
    {
      dataset_id: '22222222-2222-4222-8222-222222222222',
      name: '金标准门店采集表',
      kind: 'file',
      version: 3,
      input_version: 2,
      snapshot_reproducible: true,
      reproducibility_note: '持久文件数据集（输入版本 v2），同输入版本下可复算',
    },
  ],
  formula_or_metric_summary: ['去重主键：采集编号', '保留策略：按 价格 升序保留首行'],
}

const samplePreviewEvidence: NodeEvidence = {
  run_id: '33333333-3333-4333-8333-333333333333',
  node_id: 'sql_rec',
  node_type: 'sql',
  execution_mode: 'sample_preview',
  is_sample: true,
  sample_limitation: '样本预览模式：输入仅截取前 2 行（明细展示上限 50 行），仅用于核对结构与逻辑，不可作为全量结论',
  input_row_counts: { main: 2 },
  output_row_count: 1,
  row_delta: -1,
  truncated: true,
  source_versions: [
    {
      dataset_id: '44444444-4444-4444-8444-444444444444',
      name: '实时市场报价表',
      kind: 'external',
      version: 1,
      input_version: null,
      snapshot_reproducible: false,
      reproducibility_note: '实时只读外部库表未保存历史快照，不可宣称重现历史数值',
    },
  ],
  formula_or_metric_summary: [
    '受限 SQL SHA-256：e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855',
    '代码来源：用户编写',
    '输入端口：main ← dedup:output',
    '输出列：metric_0',
  ],
}

describe('节点核查依据面板（NodeEvidencePanel）', () => {
  it('完整展示全量计算结果、输入输出行数变化、持久文件输入版本与去重口径', () => {
    render(<NodeEvidencePanel evidence={fullDedupEvidence} displayedRows={3} />)

    expect(screen.getByText('全量计算结果')).toBeVisible()
    expect(screen.getByText('上游输入 4 行 → 输出 3 行')).toBeVisible()
    expect(screen.getByText('-1 行')).toBeVisible()
    expect(screen.getByText('金标准门店采集表')).toBeVisible()
    expect(screen.getByText('输入版本 v2')).toBeVisible()
    expect(screen.getByText('去重主键：采集编号')).toBeVisible()
    expect(screen.queryByRole('note')).toBeNull()
  })

  it('醒目标识样本预览不可作全量结论、实时只读库表非快照提示与代码 SHA-256 摘要', () => {
    render(<NodeEvidencePanel evidence={samplePreviewEvidence} displayedRows={2} />)

    expect(screen.getByText('样本预览（仅前 2 行，不可作全量结论）')).toBeVisible()
    expect(screen.getByRole('note')).toHaveTextContent('不可作为全量结论')
    expect(screen.getByText('实时来源 · 未保存快照')).toBeVisible()
    expect(screen.getByText('实时只读外部库表未保存历史快照，不可宣称重现历史数值')).toBeVisible()
    expect(
      screen.getByText('受限 SQL SHA-256：e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855'),
    ).toBeVisible()
  })

  it('全量计算触发展示截断时准确区分底层总行数与当前展示行数', () => {
    const truncatedFull: NodeEvidence = {
      ...fullDedupEvidence,
      node_id: 'src',
      node_type: 'dataset',
      input_row_counts: {},
      output_row_count: 1200,
      row_delta: null,
      truncated: true,
      is_sample: true,
      sample_limitation:
        '全量计算共 1200 行，当前界面仅返回前 50 行展示样本（展示上限 50 行），不可仅凭截断展示行作全量结论',
    }
    render(<NodeEvidencePanel evidence={truncatedFull} displayedRows={50} />)

    expect(screen.getByText('全量计算 · 仅展示前 50 行样本（共 1,200 行）')).toBeVisible()
    expect(screen.getByText('底层计算共 1,200 行 · 当前展示 50 行')).toBeVisible()
    expect(screen.getByRole('note')).toHaveTextContent('不可仅凭截断展示行作全量结论')
  })

  it('在 ResultPanel 中紧凑呈现并在点击展开后查看完整来源与摘要，支持切换日志页查看', async () => {
    const user = userEvent.setup()
    const resultWithEvidence: PortResultWithEvidence = {
      node_id: 'dedup',
      port: 'output',
      columns: { 采集编号: 'String', 门店: 'String', 价格: 'Float64' },
      dimensions: ['采集编号', '门店'],
      rows: [
        { 采集编号: 'R1', 门店: '甲', 价格: 10 },
        { 采集编号: 'R2', 门店: '甲', 价格: 20 },
        { 采集编号: 'R3', 门店: '乙', 价格: 30 },
      ],
      row_count: 3,
      truncated: false,
      suppressed: false,
      small_groups: 0,
      min_group_size: 5,
      schema_only: false,
      protected_display: null,
      node_evidence: fullDedupEvidence,
    }

    render(
      <ResultPanel
        node={{
          id: 'dedup',
          type: 'deduplicate',
          config_version: 1,
          config: { keys: ['采集编号'], order_by: '价格', descending: false },
        }}
        result={resultWithEvidence}
        personal={false}
        grouped={false}
        disabled={false}
        run={vi.fn()}
      />,
    )

    expect(screen.getByText('全量计算结果')).toBeVisible()
    expect(screen.getByText('上游输入 4 行 → 输出 3 行')).toBeVisible()
    expect(screen.getByText('-1 行')).toBeVisible()
    expect(screen.queryByText('去重主键：采集编号')).toBeNull()

    await user.click(screen.getByRole('button', { name: '展开计算依据' }))
    expect(screen.getByText('去重主键：采集编号')).toBeVisible()
    expect(screen.getByText('输入版本 v2')).toBeVisible()

    await user.click(screen.getByRole('tab', { name: '日志' }))
    expect(screen.getByText('节点计算依据')).toBeVisible()
    expect(screen.getByText('金标准门店采集表')).toBeVisible()
  })
})
