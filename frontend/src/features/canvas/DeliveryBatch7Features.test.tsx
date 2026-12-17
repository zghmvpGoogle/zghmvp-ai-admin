import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { useState } from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ErrorCode, type DatasetItem, type NodeSpec, type Plan } from '@/api/generated/model'
import * as analysisApi from '@/api/generated/react-query/analysis/analysis'
import { FileBatchesModal } from '@/features/analysis/FileDatasetModals'
import { formatAutomationError } from '@/features/analysis-automation/constants'
import { formatDeliverableError } from '@/features/analysis-deliverables/utils/errors'
import { ApiError } from '@/lib/api-client'
import type { CachedExcelBinding } from './ExcelPreflight'
import { DEFAULT_FORMULA_FUNCTIONS, findActiveCallContext, findCompletionToken, FormulaEditor } from './FormulaEditor'
import {
  ManualTableBuilderModal,
  MAX_MANUAL_COLS,
  MAX_MANUAL_ROWS,
  parseTabularPaste,
  serializeGridToCsv,
} from './ManualTableBuilderModal'
import { formatAnalysisActionError, type Structure } from './model'
import { listOocFallbackNodes, oocFallbackReason } from './oocBoundary'
import { NodeEvaluationCard } from './ResultPanel'
import { allowed, catalogue, createNode, incompatibleInputReason } from './schema'

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

function mockApiError(code: ErrorCode, status = 503): ApiError {
  return new ApiError(status, { code, message: 'server msg', detail: null })
}

function makeInspectSuccess(headers: string[], rowCount: number) {
  return {
    status: 200 as const,
    headers: new Headers(),
    data: {
      sheets: ['CSV'],
      sheet: 'CSV',
      file_format: 'csv' as const,
      columns: headers.map((_, idx) => String(idx + 1)),
      headers,
      detected_types: Object.fromEntries(headers.map((h) => [h, h === '数值' ? ('数值' as const) : ('文本' as const)])),
      suggested_columns: headers.map((h, idx) => ({
        index: idx + 1,
        letter: String.fromCharCode(65 + (idx % 26)),
        header: h,
        name: h,
        kind: h === '数值' ? ('measure' as const) : ('dimension' as const),
        data_type: h === '数值' ? ('数值' as const) : ('文本' as const),
      })),
      rows: [],
      total_rows: rowCount,
      grid: [],
      merged_spans: [],
      header_warning: null,
      ticket: 'temp-ticket-zero-disk',
    },
  }
}

describe('BL-022 手工建表与剪贴板粘贴解析及交互边界', () => {
  it('parseTabularPaste 支持引号内逗号、转义双引号与字段内换行，并拒绝未闭合引号与超限输入', () => {
    // 1. 合法 CSV（含字段内换行、逗号与转义引号）
    const csvWithNewline = '门店,备注,销售额\n"星光,旗舰店","第一行\n第二行 ""重点""",120\n正常店,无,95\n'
    const parsed = parseTabularPaste(csvWithNewline)
    expect(parsed.ok).toBe(true)
    if (parsed.ok) {
      expect(parsed.matrix).toEqual([
        ['门店', '备注', '销售额'],
        ['星光,旗舰店', '第一行\n第二行 "重点"', '120'],
        ['正常店', '无', '95'],
      ])
    }

    // 2. 合法 TSV（Excel 复制格式，含引号内换行）
    const tsvWithNewline = '城市\t说明\n上海\t"多行\n备注"\n'
    const parsedTsv = parseTabularPaste(tsvWithNewline)
    expect(parsedTsv.ok).toBe(true)
    if (parsedTsv.ok) {
      expect(parsedTsv.matrix).toEqual([
        ['城市', '说明'],
        ['上海', '多行\n备注'],
      ])
    }

    // 3. 未闭合引号整体拒绝
    const unclosed = parseTabularPaste('a,b\n"未闭合文本,100')
    expect(unclosed.ok).toBe(false)
    if (!unclosed.ok) {
      expect(unclosed.error).toContain('未闭合的双引号')
    }

    // 4. 超过 2000 行整体拒绝，绝不静默截断
    const tooManyRows = Array.from({ length: MAX_MANUAL_ROWS + 1 }, (_, i) => `r${String(i)},1`).join('\n')
    const rowOverflow = parseTabularPaste(tooManyRows)
    expect(rowOverflow.ok).toBe(false)
    if (!rowOverflow.ok) {
      expect(rowOverflow.error).toContain('2,000')
    }

    // 5. 超过 64 列整体拒绝，绝不静默截断
    const tooManyCols = Array.from({ length: MAX_MANUAL_COLS + 1 }, (_, i) => `c${String(i)}`).join('\t')
    const colOverflow = parseTabularPaste(tooManyCols)
    expect(colOverflow.ok).toBe(false)
    if (!colOverflow.ok) {
      expect(colOverflow.error).toContain('64')
    }

    // 6. serializeGridToCsv 正确转义并保留引号内换行与中文
    const csvOut = serializeGridToCsv(
      ['门店', '备注'],
      [
        ['星光,店', '行1\n行2'],
        ['', ''],
      ],
    )
    expect(csvOut).toBe('门店,备注\n"星光,店","行1\n行2"\n')
  })

  it('从非首格粘贴越界时整体拒绝并保留原表；大表粘贴分页渲染避免卡死', () => {
    render(<ManualTableBuilderModal open scopeKey="t1:c1" allowTemp allowPersistent onClose={vi.fn()} />)

    // 初始第 1 行第 1 列为「华东」
    const cell11 = screen.getByLabelText<HTMLInputElement>('第 1 行 类别')
    expect(cell11.value).toBe('华东')

    // 往第 1 行第 3 列（索引 2）粘贴 63 列 -> 2 + 63 = 65 > 64，必须整体拒绝且保留原值
    const cell13 = screen.getByLabelText<HTMLInputElement>('第 1 行 数值')
    const widePaste = Array.from({ length: 63 }, (_, i) => `k${String(i)}`).join('\t')
    fireEvent.paste(cell13, {
      clipboardData: {
        getData: () => widePaste,
      },
    })
    expect(screen.getByRole('alert')).toHaveTextContent('64')
    expect(screen.getByLabelText<HTMLInputElement>('第 1 行 数值').value).toBe('120')

    // 通过批量粘贴区粘贴 120 行有效数据，应仅渲染当前页 50 行输入框（分页防卡死）
    fireEvent.click(screen.getByRole('button', { name: /从剪贴板批量粘贴/ }))
    const pasteArea = screen.getByLabelText('粘贴表格文本（TSV 或 CSV）')
    const rows120 = [
      '城市\t数值',
      ...Array.from({ length: 120 }, (_, i) => `城市${String(i + 1)}\t${String(i + 1)}`),
    ].join('\n')
    fireEvent.change(pasteArea, { target: { value: rows120 } })
    fireEvent.click(screen.getByRole('button', { name: '解析并覆盖网格' }))

    expect(screen.getByText(/显示第 1–50 行（共 120 行/)).toBeVisible()
    // 第 51 行不在当前页 DOM 中，翻页后才出现
    expect(screen.queryByLabelText('第 51 行 城市')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: /下一页/ }))
    expect(screen.getByLabelText<HTMLInputElement>('第 51 行 城市').value).toBe('城市51')
  })

  it('支持零落盘临时绑定与显式持久文件保存两种独立路径，且关闭或切换上下文后废弃在途回调', async () => {
    const inspectSpy = vi
      .spyOn(analysisApi, 'inspectAnalysisExcel')
      .mockResolvedValue(makeInspectSuccess(['类别', '指标名称', '数值'], 3))
    const createSpy = vi.spyOn(analysisApi, 'createAnalysisFileDataset').mockResolvedValue({
      status: 200,
      headers: new Headers(),
      data: {
        id: '00000000-0000-4000-8000-000000000777',
        version: 1,
        input_version: 1,
        batch_id: '00000000-0000-4000-8000-000000000778',
        batch_no: 1,
        row_count: 3,
        total_rows: 3,
      },
    })
    const onBindTemp = vi.fn<(binding: CachedExcelBinding, columns: Record<string, 'dimension' | 'measure'>) => void>()
    const onCreatedDataset = vi.fn()
    const onClose = vi.fn()

    // 1. 临时分析（零落盘）路径：绝不调 createAnalysisFileDataset
    const { unmount } = render(
      <ManualTableBuilderModal
        open
        scopeKey="tenant-a:canvas-1"
        allowTemp
        allowPersistent
        onClose={onClose}
        onBindTemp={onBindTemp}
        onCreatedDataset={onCreatedDataset}
      />,
    )
    fireEvent.click(screen.getByRole('button', { name: /校验结构并识别列类型/ }))
    await waitFor(() => {
      expect(screen.getByText(/安全解析通过/)).toBeVisible()
    })
    fireEvent.click(screen.getByRole('button', { name: /绑定为临时分析表（零落盘）/ }))
    await waitFor(() => {
      expect(onBindTemp).toHaveBeenCalledTimes(1)
    })
    expect(createSpy).not.toHaveBeenCalled()
    const firstCall = onBindTemp.mock.calls[0]
    expect(firstCall).toBeDefined()
    if (firstCall) {
      const [binding, columnsMap] = firstCall
      expect(columnsMap).toEqual({ 类别: 'dimension', 指标名称: 'dimension', 数值: 'measure' })
      expect(binding.file.name).toMatch(/\.csv$/)
    }
    unmount()

    // 2. 显式持久化路径：调用 createAnalysisFileDataset
    const onCreated2 = vi.fn()
    const view2 = render(
      <ManualTableBuilderModal
        open
        scopeKey="tenant-a:canvas-1"
        allowTemp
        allowPersistent
        defaultDestination="persistent"
        onClose={vi.fn()}
        onCreatedDataset={onCreated2}
      />,
    )
    fireEvent.click(screen.getByRole('button', { name: /校验结构并识别列类型/ }))
    await waitFor(() => {
      expect(screen.getByText(/安全解析通过/)).toBeVisible()
    })
    fireEvent.click(screen.getByRole('button', { name: '保存为持久文件数据集' }))
    await waitFor(() => {
      expect(createSpy).toHaveBeenCalledTimes(1)
      expect(onCreated2).toHaveBeenCalledTimes(1)
    })
    view2.unmount()

    // 3. 切换租户/画布上下文（scopeKey 变化）时中止并废弃在途回调
    let resolveDeferred!: (val: ReturnType<typeof makeInspectSuccess>) => void
    let capturedSignal: AbortSignal | undefined
    inspectSpy.mockReset()
    inspectSpy.mockImplementation((_body, options) => {
      capturedSignal = options?.signal ?? undefined
      return new Promise((resolve) => {
        resolveDeferred = resolve
      })
    })
    const staleBind = vi.fn()
    const view3 = render(
      <ManualTableBuilderModal
        open
        scopeKey="tenant-a:canvas-1"
        allowTemp
        allowPersistent={false}
        onClose={vi.fn()}
        onBindTemp={staleBind}
      />,
    )
    fireEvent.click(screen.getByRole('button', { name: /校验结构并识别列类型/ }))
    await waitFor(() => {
      expect(inspectSpy).toHaveBeenCalledTimes(1)
    })
    // 切换租户上下文
    view3.rerender(
      <ManualTableBuilderModal
        open
        scopeKey="tenant-b:canvas-9"
        allowTemp
        allowPersistent={false}
        onClose={vi.fn()}
        onBindTemp={staleBind}
      />,
    )
    expect(capturedSignal?.aborted).toBe(true)
    resolveDeferred(makeInspectSuccess(['类别', '指标名称', '数值'], 3))
    await new Promise((r) => setTimeout(r, 20))
    expect(screen.queryByText(/安全解析通过/)).toBeNull()
    expect(staleBind).not.toHaveBeenCalled()
  })
})

describe('BL-027 类 Excel 公式补全、实时签名高亮、IME 保护与示例帮助', () => {
  it('findActiveCallContext 准确处理嵌套调用与引号内逗号，findCompletionToken 识别前缀', () => {
    const expr = 'if(name == "a,b(c)", coalesce(discount, list_price), price)'
    expect(findActiveCallContext(expr, expr.indexOf('coalesce(') + 9)).toEqual({ fnName: 'coalesce', argIndex: 0 })
    expect(findActiveCallContext(expr, expr.indexOf('list_price'))).toEqual({ fnName: 'coalesce', argIndex: 1 })
    expect(findActiveCallContext(expr, expr.lastIndexOf('price'))).toEqual({ fnName: 'if', argIndex: 2 })
    expect(findCompletionToken('if(co', 5)).toEqual({ prefix: 'co', start: 3 })
    expect(findCompletionToken('if("co', 6)).toBeNull()
  })

  it('键入前缀触发补全、回车插入函数并实时高亮当前参数，中文 IME 组合输入期间回车不误触发补全', () => {
    function Harness() {
      const [val, setVal] = useState('')
      return (
        <FormulaEditor
          label="公式表达式"
          value={val}
          columns={['price', 'discount_price', 'order_date']}
          functions={DEFAULT_FORMULA_FUNCTIONS}
          readOnly={false}
          onChange={setVal}
        />
      )
    }

    render(<Harness />)
    const area = screen.getByLabelText<HTMLTextAreaElement>('公式表达式')
    fireEvent.focus(area)

    // 1. 正常键入 co -> 弹出补全 -> Enter 插入 coalesce()，签名条高亮参数 0（主值）
    fireEvent.change(area, { target: { value: 'co', selectionStart: 2 } })
    expect(screen.getByRole('listbox', { name: '公式补全建议' })).toBeVisible()
    fireEvent.keyDown(area, { key: 'Enter' })
    expect(area.value).toBe('coalesce()')

    const sigBar = screen.getByTestId('formula-signature-help')
    expect(sigBar).toHaveTextContent('当前参数：主值')

    // 2. 输入逗号推进到第 2 个参数（备选值）
    fireEvent.change(area, { target: { value: 'coalesce(discount_price, )', selectionStart: 25 } })
    expect(screen.getByTestId('formula-signature-help')).toHaveTextContent('当前参数：备选值')

    // 3. 中文输入法组合输入保护：compositionStart 期间或 keyCode=229 时按 Enter 不得触发补全覆盖
    fireEvent.change(area, { target: { value: 'co', selectionStart: 2 } })
    expect(screen.getByRole('listbox', { name: '公式补全建议' })).toBeVisible()
    fireEvent.compositionStart(area)
    expect(screen.queryByRole('listbox', { name: '公式补全建议' })).toBeNull()
    fireEvent.keyDown(area, { key: 'Enter', keyCode: 229 })
    expect(area.value).toBe('co')
    fireEvent.compositionEnd(area)

    // 4. 展开函数参考面板并按分类筛选 + 插入示例
    fireEvent.click(screen.getByRole('button', { name: /函数参考/ }))
    const helpPanel = screen.getByTestId('formula-help-panel')
    expect(helpPanel).toBeVisible()
    fireEvent.click(screen.getByRole('button', { name: '日期提取' }))
    expect(helpPanel).toHaveTextContent('year(order_date)')
    expect(helpPanel).not.toHaveTextContent('coalesce(discount_price')

    // 清空后点击「插入示例」
    fireEvent.change(area, { target: { value: '', selectionStart: 0 } })
    const insertExampleBtns = screen.getAllByRole('button', { name: /插入示例/ })
    const firstExampleBtn = insertExampleBtns[0]
    expect(firstExampleBtn).toBeDefined()
    if (firstExampleBtn) fireEvent.click(firstExampleBtn)
    expect(area.value).toBe('year(order_date)')
  })
})

describe('BL-024 / BL-025 / BL-026 新算子外存边界、涉人保护与评估卡片', () => {
  it('oocFallbackReason 精确区分等值关联（支持外存）与模糊/时间邻近关联（回落内存）', () => {
    const specs = catalogue([
      {
        type: 'join',
        label: '左右关联',
        category: '组合数据',
        description: '关联',
        icon: 'join',
        privacy: 'combine',
        transform: 'combine',
        config_version: 1,
        can_add: true,
        out_of_core_supported: true,
        inputs: [
          { name: 'left', label: '左表', kind: 'table', required: true, multiple: false },
          { name: 'right', label: '右表', kind: 'table', required: true, multiple: false },
        ],
        outputs: [{ name: 'output', label: '结果', kind: 'table', required: false, multiple: true }],
        config_schema: { properties: {} },
      } as unknown as NodeSpec,
    ])

    const exactStep = {
      id: 'j1',
      type: 'join',
      config_version: 1,
      config: {
        left_key: 'a',
        right_key: 'a',
        extra_keys: [{ left_key: 'b', right_key: 'b' }],
        how: 'left',
        match_mode: 'exact',
      },
    } as Plan['nodes'][number]
    const fuzzyStep = {
      id: 'j2',
      type: 'join',
      config_version: 1,
      config: { left_key: 'store', right_key: 'std_store', how: 'left', match_mode: 'fuzzy' },
    } as Plan['nodes'][number]
    const asofStep = {
      id: 'j3',
      type: 'join',
      config_version: 1,
      config: { left_key: 'dt', right_key: 'rdt', how: 'left', match_mode: 'asof' },
    } as Plan['nodes'][number]

    expect(oocFallbackReason(exactStep, specs)).toBeNull()
    expect(oocFallbackReason(fuzzyStep, specs)).toBe('join_mode')
    expect(oocFallbackReason(asofStep, specs)).toBe('join_mode')

    const fallbacks = listOocFallbackNodes(
      { schema_version: 2, nodes: [exactStep, fuzzyStep, asofStep], edges: [] },
      specs,
    )
    expect(fallbacks.map((f) => [f.id, f.reason])).toEqual([
      ['j2', 'join_mode'],
      ['j3', 'join_mode'],
    ])
  })

  it('5 个独立高级统计算子拒绝涉人输入，且 createNode 为 7 个新算子生成合法默认配置', () => {
    const rawSpecs = [
      'drop_empty',
      'split_merge_columns',
      'cohort_retention',
      'hypothesis_test',
      'anova_test',
      'weighted_stats',
      'crosstab_analysis',
    ].map(
      (type) =>
        ({
          type,
          label: type,
          category: '统计计算',
          description: type,
          icon: 'sigma',
          privacy: type === 'drop_empty' || type === 'split_merge_columns' ? 'row_filter' : 'post',
          transform: 'same',
          config_version: 1,
          can_add: true,
          inputs: [{ name: 'main', label: '输入', kind: 'table', required: true, multiple: false }],
          outputs: [{ name: 'output', label: '输出', kind: 'table', required: false, multiple: true }],
          config_schema: { properties: {} },
        }) as unknown as NodeSpec,
    )
    const specs = catalogue(rawSpecs)

    const bizStruct: Structure = {
      columns: ['uid', 'dt', 'grp', 'opt', 'val', 'w'],
      dimensions: ['uid', 'dt', 'grp', 'opt'],
      measures: ['val', 'w'],
      personal: false,
      personRelated: false,
      grouped: false,
      owned: true,
      lookupPending: false,
    }
    const personStruct: Structure = {
      ...bizStruct,
      personRelated: true,
      grouped: true,
    }

    for (const statType of [
      'cohort_retention',
      'hypothesis_test',
      'anova_test',
      'weighted_stats',
      'crosstab_analysis',
    ]) {
      const spec = specs[statType]
      expect(spec).toBeDefined()
      if (!spec) continue
      expect(allowed(spec, bizStruct)).toBe(true)
      expect(allowed(spec, personStruct)).toBe(false)
      expect(incompatibleInputReason(spec, personStruct)).toContain('涉人')
    }

    for (const nodeType of Object.keys(specs)) {
      const spec = specs[nodeType]
      if (!spec) continue
      const created = createNode(spec, `n_${nodeType}`, undefined, { main: bizStruct })
      expect(created.type).toBe(nodeType)
    }

    // 评估卡片正确展示高级统计 p 值、Kish 有效样本量与局限说明
    render(
      <NodeEvaluationCard
        evaluation={{
          operator: 'weighted_stats',
          min_effective_n: 12.34,
          limitations: ['存在权重极值导致有效样本量偏小'],
        }}
      />,
    )
    expect(screen.getByText('抽样加权统计')).toBeVisible()
    expect(screen.getByText(/最小 Kish 有效样本量/)).toBeVisible()
    expect(screen.getByTestId('evaluation-limitation-notice')).toHaveTextContent('有效样本量偏小')
  })
})

describe('BL-044 隔离错误文案统一与文件批次自动递增缺省标签', () => {
  it('ANALYSIS_ISOLATION 在画布、交付物与自动化调度处均返回统一隔离环境指引文案', () => {
    const err = mockApiError(ErrorCode.ANALYSIS_ISOLATION)
    expect(formatAnalysisActionError(err)).toContain('无法建立分析隔离执行环境')
    expect(formatDeliverableError(err)).toContain('无法建立分析隔离执行环境')
    expect(formatAutomationError(err)).toContain('无法建立分析隔离执行环境')
  })

  it('FileBatchesModal 缺省标签按 max(batch_no)+1 提示且留空可提交 null 给后端自动防冲突生成', async () => {
    vi.spyOn(analysisApi, 'useListAnalysisDatasetBatches').mockReturnValue({
      isLoading: false,
      isError: false,
      refetch: vi.fn(),
      data: {
        status: 200,
        headers: new Headers(),
        data: {
          dataset_id: '00000000-0000-4000-8000-000000000111',
          dataset_version: 5,
          input_version: 4,
          total_rows: 100,
          items: [
            {
              id: 'b1',
              batch_no: 1,
              batch_label: '批次 1',
              input_version: 1,
              status: 'active',
              original_filename: 'a.csv',
              file_format: 'csv',
              row_count: 40,
              created_at: '2026-04-01T00:00:00Z',
            },
            {
              id: 'b4',
              batch_no: 4,
              batch_label: '批次 4',
              input_version: 4,
              status: 'active',
              original_filename: 'd.csv',
              file_format: 'csv',
              row_count: 60,
              created_at: '2026-04-04T00:00:00Z',
            },
          ],
        },
      },
    } as unknown as ReturnType<typeof analysisApi.useListAnalysisDatasetBatches>)

    const appendSpy = vi.spyOn(analysisApi, 'appendAnalysisDatasetBatch').mockResolvedValue({
      status: 200,
      headers: new Headers(),
      data: {
        dataset_id: '00000000-0000-4000-8000-000000000111',
        version: 6,
        input_version: 5,
        batch_id: 'b5',
        batch_no: 5,
        row_count: 2,
        total_rows: 102,
      },
    })
    vi.spyOn(analysisApi, 'inspectAnalysisExcel').mockResolvedValue(makeInspectSuccess(['城市', '数值'], 2))

    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const dataset: DatasetItem = {
      id: '00000000-0000-4000-8000-000000000111',
      name: '采集文件集',
      kind: 'file',
      person_related: false,
      has_department_mapping: false,
      version: 5,
      input_version: 4,
      columns: { 城市: 'dimension', 数值: 'measure' },
      group_by: ['城市'],
      filterable: ['城市'],
      can_edit: true,
    }

    render(
      <QueryClientProvider client={qc}>
        <FileBatchesModal tenant="t1" dataset={dataset} canManage close={vi.fn()} onChanged={vi.fn()} />
      </QueryClientProvider>,
    )

    const fileInput = document.body.querySelector('input[type="file"]') as HTMLInputElement
    expect(fileInput).not.toBeNull()
    const csvFile = new File(['城市,数值\n上海,10\n'], 'new_batch.csv', { type: 'text/csv' })
    fireEvent.change(fileInput, { target: { files: [csvFile] } })

    const labelInput = await screen.findByPlaceholderText('留空自动生成「批次 5」')
    expect((labelInput as HTMLInputElement).value).toBe('')

    const submitBtn = screen.getByRole('button', { name: '确认追加批次' })
    expect(submitBtn).not.toBeDisabled()
    fireEvent.click(submitBtn)

    await waitFor(() => {
      expect(appendSpy).toHaveBeenCalledTimes(1)
    })
    expect(appendSpy.mock.calls[0]?.[1]?.batch_label).toBeNull()
  })
})
