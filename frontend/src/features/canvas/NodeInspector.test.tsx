import { act, fireEvent, render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi } from 'vitest'
import type { DatasetItem } from '@/api/generated/model'
import { responseExamples } from '@/api/generated/msw/handlers'
import { ListAnalysisNodeTypes200Response } from '@/api/generated/zod/analysis/analysis.zod'
import { NodeInspector } from './NodeInspector'
import type { Draft } from './model'
import { catalogue } from './schema'

const specs = catalogue(ListAnalysisNodeTypes200Response.parse(responseExamples.listAnalysisNodeTypes['200']).items)

const wideDataset: DatasetItem = {
  id: '00000000-0000-4000-8000-000000000701',
  name: '宽表部门数据',
  kind: 'departments',
  version: 1,
  columns: {
    col_1: 'dimension',
    col_2: 'dimension',
    col_3: 'dimension',
    col_4: 'dimension',
    col_5: 'dimension',
    col_6: 'dimension',
    amount: 'measure',
  },
  group_by: ['col_1', 'col_2', 'col_3', 'col_4', 'col_5', 'col_6'],
  filterable: ['col_1', 'col_2', 'col_3', 'col_4', 'col_5', 'col_6', 'amount'],
  person_related: false,
  can_edit: true,
}

describe('NodeInspector 非模态右侧属性面板', () => {
  it('未选中节点时展示画布概要，问题页签支持点击定位问题节点', async () => {
    const user = userEvent.setup()
    const onLocateNode = vi.fn()
    const draft: Draft = {
      selected: '',
      parameters: [{ name: 'dept', kind: 'dimension' }],
      plan: {
        schema_version: 2,
        nodes: [
          { id: 'root', type: 'dataset', config_version: 1, config: { dataset_id: wideDataset.id } },
          { id: 'step_2', type: 'filter', config_version: 1, config: { column: 'col_1', op: 'eq' } },
        ],
        edges: [],
      },
    }

    render(
      <NodeInspector
        specs={specs}
        draft={draft}
        datasets={[wideDataset]}
        schema={{}}
        results={{}}
        issues={[{ node_id: 'step_2', port: 'main', code: 'required_input' }]}
        editable
        busy={false}
        onCommit={vi.fn()}
        onOpenModal={vi.fn()}
        onLocateNode={onLocateNode}
        onCollapse={vi.fn()}
      />,
    )

    expect(screen.getByText('未保存的新画布')).toBeVisible()
    expect(screen.getByText('宽表部门数据')).toBeVisible()
    expect(screen.getByText(/dept · 维度文本/)).toBeVisible()

    // 切换到问题页签并点击定位
    await user.click(screen.getByRole('tab', { name: /问题/ }))
    const list = screen.getByRole('list', { name: '画布校验问题列表' })
    await user.click(within(list).getByRole('button', { name: /筛选 1/ }))
    expect(onLocateNode).toHaveBeenCalledWith('step_2')
  })

  it('选中节点支持防抖编辑自定义别名、搜索宽表上游字段与展开代码工作室', () => {
    const onCommit = vi.fn()
    const onOpenModal = vi.fn()
    const onToast = vi.fn()

    const draft: Draft = {
      selected: 'step_sql',
      parameters: [],
      plan: {
        schema_version: 2,
        nodes: [
          { id: 'root', type: 'dataset', config_version: 1, config: { dataset_id: wideDataset.id } },
          {
            id: 'step_sql',
            type: 'sql',
            config_version: 1,
            config: { sql: 'SELECT col_1 FROM dataset', code_source: 'user' },
          },
        ],
        edges: [
          { id: 'e1', source: 'root', source_port: 'output', target: 'step_sql', target_port: 'main', ordinal: 0 },
        ],
      },
    }

    render(
      <NodeInspector
        specs={specs}
        draft={draft}
        datasets={[wideDataset]}
        schema={{}}
        results={{}}
        issues={[]}
        editable
        busy={false}
        onCommit={onCommit}
        onOpenModal={onOpenModal}
        onLocateNode={vi.fn()}
        onCollapse={vi.fn()}
        onToast={onToast}
      />,
    )

    // 可搜索上游字段胶囊
    const fieldSearch = screen.getByRole('textbox', { name: '搜索上游字段' })
    fireEvent.change(fieldSearch, { target: { value: 'amount' } })
    expect(screen.getByRole('button', { name: 'amount' })).toBeVisible()
    expect(screen.queryByRole('button', { name: 'col_1' })).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'amount' }))
    expect(onToast).toHaveBeenCalledWith('已复制字段名「amount」')

    // 展开代码工作室弹窗
    fireEvent.click(screen.getByRole('button', { name: '代码工作室' }))
    expect(onOpenModal).toHaveBeenCalledTimes(1)

    // 修改节点自定义别名（防抖 400ms 写入草稿）
    vi.useFakeTimers()
    try {
      const aliasInput = screen.getByRole('textbox', { name: '节点别名' })
      fireEvent.change(aliasInput, { target: { value: 'Q4 汇总 SQL' } })
      expect(onCommit).not.toHaveBeenCalled()
      act(() => {
        vi.advanceTimersByTime(450)
      })
      expect(onCommit).toHaveBeenCalledTimes(1)
      const committed = onCommit.mock.calls[0]?.[0] as Draft
      expect(committed.plan.nodes.find((n) => n.id === 'step_sql')?.label).toBe('Q4 汇总 SQL')
    } finally {
      vi.useRealTimers()
    }
  })

  it('支持切换 AI 页签、提案对比态保持 AI 面板可用，并在画布概览展示本人近期运行记录元数据', async () => {
    const user = userEvent.setup()
    const onRefreshRuns = vi.fn()
    const draft: Draft = {
      selected: '',
      parameters: [],
      plan: {
        schema_version: 2,
        nodes: [{ id: 'root', type: 'dataset', config_version: 1, config: { dataset_id: wideDataset.id } }],
        edges: [],
      },
    }

    render(
      <NodeInspector
        saved={{
          id: '00000000-0000-4000-8000-000000000901',
          name: '年度经营分析',
          version: 3,
          definition: draft.plan,
          updated_at: '2026-12-14T10:00:00Z',
          can_edit: true,
          is_owner: true,
          is_recipe: false,
          parameters: [],
          confirmations: {},
          python_provenance: {},
          grants: [],
        }}
        specs={specs}
        draft={draft}
        datasets={[wideDataset]}
        schema={{}}
        results={{}}
        issues={[]}
        editable
        busy={false}
        aiPanel={<div>嵌入式 AI 对话区</div>}
        runs={[
          {
            run_id: '00000000-0000-4000-8000-000000000902',
            state: 'succeeded',
            error_code: null,
            duration_ms: 420,
            occurred_at: '2026-12-14T09:30:00Z',
            is_recipe: false,
          },
          {
            run_id: '00000000-0000-4000-8000-000000000903',
            state: 'failed',
            error_code: 'ANALYSIS_TIMEOUT',
            duration_ms: 5000,
            occurred_at: '2026-12-14T09:15:00Z',
            is_recipe: true,
          },
        ]}
        onRefreshRuns={onRefreshRuns}
        onCommit={vi.fn()}
        onOpenModal={vi.fn()}
        onLocateNode={vi.fn()}
        onCollapse={vi.fn()}
      />,
    )

    // 画布概览中可见本人近期运行记录元数据
    const historyRegion = screen.getByRole('region', { name: '本人近期运行记录' })
    expect(within(historyRegion).getByText('420 ms')).toBeVisible()
    expect(within(historyRegion).getByText('ANALYSIS_TIMEOUT')).toBeVisible()
    await user.click(within(historyRegion).getByRole('button', { name: '刷新运行记录' }))
    expect(onRefreshRuns).toHaveBeenCalledTimes(1)

    // 切到 AI 页签，嵌入式对话区可见
    await user.click(screen.getByRole('tab', { name: /AI/ }))
    const aiRegion = screen.getByRole('region', { name: '分析对话' })
    expect(within(aiRegion).getByText('嵌入式 AI 对话区')).toBeVisible()
  })

  it('Excel 输入节点在属性面板提供设计期选择、预览、更换与清除本地测试文件入口', async () => {
    const user = userEvent.setup()
    const onConfigure = vi.fn().mockResolvedValue(undefined)
    const onClear = vi.fn()
    const onPreview = vi.fn()
    const draft: Draft = {
      selected: 'excel_1',
      parameters: [],
      plan: {
        schema_version: 2,
        nodes: [{ id: 'excel_1', type: 'excel', config_version: 1, config: { dataset_id: wideDataset.id } }],
        edges: [],
      },
    }

    const { rerender } = render(
      <NodeInspector
        specs={specs}
        draft={draft}
        datasets={[wideDataset]}
        schema={{}}
        results={{}}
        issues={[]}
        editable
        busy={false}
        excelSession={{ cachedFiles: {}, onConfigure, onClear, onPreview }}
        onCommit={vi.fn()}
        onOpenModal={vi.fn()}
        onLocateNode={vi.fn()}
        onCollapse={vi.fn()}
      />,
    )

    // 未挂载时显示引导与「选择测试文件 (.xlsx)」按钮
    expect(screen.getByText(/仅暂存于浏览器内存/)).toBeVisible()
    await user.click(screen.getByRole('button', { name: /选择测试文件/ }))
    expect(onConfigure).toHaveBeenCalledWith('excel_1', wideDataset)

    // 挂载后展示文件名、工作表信息及预览/更换/清除操作
    const sampleFile = new File(['xlsx'], '2026Q4销售.xlsx')
    rerender(
      <NodeInspector
        specs={specs}
        draft={draft}
        datasets={[wideDataset]}
        schema={{}}
        results={{}}
        issues={[]}
        editable
        busy={false}
        excelSession={{
          cachedFiles: {
            excel_1: {
              nodeId: 'excel_1',
              datasetId: wideDataset.id,
              datasetVersion: wideDataset.version,
              file: sampleFile,
              sheet: '明细',
              header: 2,
              headerEnd: 2,
              headerSeparator: ' / ',
              skipTailRows: 0,
              fillMergedCells: true,
              ignoreHidden: false,
              formulaErrorsAsNull: true,
              columns: ['A', 'B'],
              headers: ['部门名称', 'col_1'],
              department: 1,
              departmentMode: 'name',
              mapping: { col_1: 2 },
            },
          },
          onConfigure,
          onClear,
          onPreview,
        }}
        onCommit={vi.fn()}
        onOpenModal={vi.fn()}
        onLocateNode={vi.fn()}
        onCollapse={vi.fn()}
      />,
    )

    const testFileRegion = screen.getByRole('region', { name: '本地测试文件' })
    expect(within(testFileRegion).getByText('2026Q4销售.xlsx')).toBeVisible()
    expect(within(testFileRegion).getByText(/工作表「明细」/)).toBeVisible()
    await user.click(within(testFileRegion).getByRole('button', { name: '预览此节点' }))
    expect(onPreview).toHaveBeenCalledWith('excel_1')
    await user.click(within(testFileRegion).getByRole('button', { name: '清除测试文件' }))
    expect(onClear).toHaveBeenCalledWith('excel_1')
  })
})
