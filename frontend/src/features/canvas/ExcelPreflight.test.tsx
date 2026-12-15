import { act, cleanup, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, expect, it, vi } from 'vitest'
import type { ExcelPreview, Plan } from '@/api/generated/model'
import { inspectAnalysisExcel } from '@/api/generated/react-query/analysis/analysis'
import { sessionStore } from '@/stores/session-store'
import { contentOf } from './drafts'
import { useExcelPreflight } from './ExcelPreflight'

vi.mock('@/api/generated/react-query/analysis/analysis', () => ({ inspectAnalysisExcel: vi.fn() }))

const datasetId = crypto.randomUUID()
const excelColumns = { 区域: 'dimension' as const, 销售额: 'measure' as const }
const plan: Plan = {
  schema_version: 2,
  nodes: [
    { type: 'excel', id: 'file', config_version: 1, config: { columns: excelColumns } },
    { type: 'excel', id: 'other', config_version: 1, config: { columns: excelColumns } },
    { type: 'dataset', id: 'actual', config_version: 1, config: { dataset_id: datasetId } },
    { type: 'output', id: 'target', config_version: 1, config: {} },
  ],
  edges: [{ id: 'edge', source: 'file', source_port: 'output', target: 'target', target_port: 'main', ordinal: 0 }],
}
const base: ExcelPreview = { sheets: ['销售'], columns: [] }
const respond = (data: ExcelPreview) => ({ status: 200 as const, data, headers: new Headers() })

function mount(target?: string) {
  const result = vi.fn()
  function Harness() {
    const excel = useExcelPreflight()
    return (
      <>
        <button
          onClick={() => {
            void excel.prepare(plan, target).then(result)
          }}
        >
          运行
        </button>
        {excel.dialog}
      </>
    )
  }
  render(<Harness />)
  return { result, user: userEvent.setup() }
}

function picker() {
  const input = document.querySelector('input[type="file"]')
  if (!(input instanceof HTMLInputElement)) throw new Error('没有文件选择器')
  return input
}

afterEach(() => {
  cleanup()
  vi.resetAllMocks()
})

it('旁支不索要文件，纯自由本地表格草稿不依赖后台数据集版本', async () => {
  const { user, result } = mount('actual')
  await user.click(screen.getByText('运行'))
  expect(result).toHaveBeenCalledWith({})
  expect(screen.queryByRole('dialog')).toBeNull()
  const draft = contentOf(
    {
      plan: { ...plan, nodes: plan.nodes.filter((n) => n.type === 'excel'), edges: [] },
      parameters: [],
      selected: 'file',
    },
    {},
  )
  expect(draft.dataset_versions).toEqual({})
})

it('选文件后自动读取结构与原生中文字段，修改列配置后须重新预览，确认后重跑可显式沿用', async () => {
  vi.mocked(inspectAnalysisExcel).mockImplementation((body) =>
    Promise.resolve(
      respond(
        body.selected_columns?.length
          ? {
              ...base,
              columns: ['A', 'B', 'C'],
              headers: ['区域', '销售额', '备注'],
              ticket: '密封凭据',
              types: { 区域: '文本', 销售额: '数值' },
              rows: [{ 区域: '华东', 销售额: 1200 }],
              count: 1,
            }
          : body.sheet
            ? {
                ...base,
                columns: ['A', 'B', 'C'],
                headers: ['区域', '销售额', '备注'],
                total_rows: 1,
                grid: [
                  { row_number: 1, cells: ['区域', '销售额', '备注'] },
                  { row_number: 2, cells: ['华东', '1200', 'ok'] },
                ],
                suggested_columns: [
                  { index: 1, letter: 'A', header: '区域', name: '区域', kind: 'dimension', data_type: '文本' },
                  { index: 2, letter: 'B', header: '销售额', name: '销售额', kind: 'measure', data_type: '数值' },
                  { index: 3, letter: 'C', header: '备注', name: '备注', kind: 'dimension', data_type: '文本' },
                ],
              }
            : base,
      ),
    ),
  )

  const { user, result } = mount('target')
  await user.click(screen.getByText('运行'))
  expect(screen.getByText(/节点 Excel 输入 1/)).toBeInTheDocument()
  expect(screen.queryByText(/部门列/)).toBeNull()
  expect(screen.queryByText(/部门匹配方式/)).toBeNull()

  await user.upload(picker(), new File(['内容'], '销售台账.xlsx'))
  // 选中文件后自动拉取首张工作表结构并呈现前 15 行网格与列配置
  expect(await screen.findByRole('table', { name: '原始表结构预览' })).toBeVisible()
  expect(screen.getByRole('table', { name: '列结构配置' })).toBeVisible()

  await user.click(screen.getByText('核对并预览'))
  const authorizedTable = await screen.findByRole('table', { name: '授权数据预览' })
  expect(within(authorizedTable).getByText('华东')).toBeVisible()
  expect(result).not.toHaveBeenCalled()

  await user.click(await screen.findByText('确认并运行'))
  const calls = vi.mocked(inspectAnalysisExcel).mock.calls.map(([request]) => request)
  expect(calls.at(-1)).toMatchObject({
    node_id: 'file',
    sheet: '销售',
    header: 1,
    selected_columns: [
      { index: 1, name: '区域', kind: 'dimension' },
      { index: 2, name: '销售额', kind: 'measure' },
    ],
  })
  expect(new Set(calls.map((body) => body.run_id)).size).toBe(1)
  expect(result).toHaveBeenCalledWith({ run_id: calls[0]?.run_id, excel_inputs: { file: '密封凭据' } })
  expect(JSON.stringify(plan)).not.toContain('华东')

  // 正式重跑提供显式「沿用测试文件」快捷按钮
  await user.click(screen.getByText('运行'))
  expect(screen.getByRole('button', { name: '沿用测试文件（销售台账.xlsx）' })).toBeVisible()
  await user.click(screen.getByText('取消'))
  expect(result).toHaveBeenLastCalledWith(null)
})

it('设计期挂载测试文件返回列结构、预览自动静默重检不弹窗，失败回退弹窗，切换会话清空缓存', async () => {
  let failSilent = false
  vi.mocked(inspectAnalysisExcel).mockImplementation((body) => {
    if (failSilent && body.selected_columns?.length) {
      return Promise.reject(new Error('网络错误'))
    }
    return Promise.resolve(
      respond(
        body.selected_columns?.length
          ? {
              ...base,
              columns: ['A', 'B'],
              headers: ['区域', '销售额'],
              ticket: `凭据-${body.run_id}`,
              types: { 区域: '文本', 销售额: '数值' },
              rows: [{ 区域: '华东', 销售额: 800 }],
              count: 1,
            }
          : body.sheet
            ? {
                ...base,
                columns: ['A', 'B'],
                headers: ['区域', '销售额'],
                total_rows: 1,
                suggested_columns: [
                  { index: 1, letter: 'A', header: '区域', name: '区域', kind: 'dimension', data_type: '文本' },
                  { index: 2, letter: 'B', header: '销售额', name: '销售额', kind: 'measure', data_type: '数值' },
                ],
              }
            : base,
      ),
    )
  })

  const mountedColumns: unknown[] = []
  const preparedResults: unknown[] = []
  function DesignHarness() {
    const excel = useExcelPreflight()
    return (
      <>
        <button
          onClick={() => {
            void excel.configureNode(plan, 'file').then((cols) => {
              mountedColumns.push(cols)
            })
          }}
        >
          挂载测试文件
        </button>
        <button
          onClick={() => {
            void excel.prepare(plan, 'target', undefined, undefined, { reuseCached: true }).then((res) => {
              preparedResults.push(res)
            })
          }}
        >
          设计期预览
        </button>
        <span data-testid="cached-name">{excel.cachedFiles.file?.file.name ?? 'none'}</span>
        {excel.dialog}
      </>
    )
  }

  const user = userEvent.setup()
  render(<DesignHarness />)
  expect(screen.getByTestId('cached-name')).toHaveTextContent('none')

  await user.click(screen.getByText('挂载测试文件'))
  await user.upload(picker(), new File(['内容'], '设计期样例.xlsx'))
  await screen.findByRole('table', { name: '列结构配置' })
  await user.click(screen.getByText('核对并预览'))
  await user.click(await screen.findByText('确认并挂载'))
  expect(screen.getByTestId('cached-name')).toHaveTextContent('设计期样例.xlsx')
  expect(mountedColumns).toEqual([excelColumns])
  expect(screen.queryByRole('dialog')).toBeNull()

  // 设计期预览静默重检，不弹窗且签发新 run_id 凭据
  const callsBefore = vi.mocked(inspectAnalysisExcel).mock.calls.length
  await user.click(screen.getByText('设计期预览'))
  await waitFor(() => {
    expect(preparedResults).toHaveLength(1)
  })
  expect(screen.queryByRole('dialog')).toBeNull()
  expect(vi.mocked(inspectAnalysisExcel).mock.calls.length).toBe(callsBefore + 1)
  const latestCall = vi.mocked(inspectAnalysisExcel).mock.calls.at(-1)?.[0]
  expect(preparedResults[0]).toEqual({
    run_id: latestCall?.run_id,
    excel_inputs: { file: `凭据-${latestCall?.run_id ?? ''}` },
  })

  // 静默重检失败自动回退弹出预检窗
  failSilent = true
  await user.click(screen.getByText('设计期预览'))
  const fallbackDialog = await screen.findByRole('dialog')
  expect(fallbackDialog).toBeVisible()
  expect(within(fallbackDialog).getByText('无法核对缓存的表格文件，请重新确认或更换文件。')).toBeVisible()
  expect(within(fallbackDialog).getByText('设计期样例.xlsx')).toBeVisible()
  await user.click(within(fallbackDialog).getByText('取消'))
  failSilent = false

  // 切换会话版本立即清空本页内存缓存
  await act(async () => {
    sessionStore.getState().bumpSessionVersion()
    await Promise.resolve()
  })
  expect(screen.getByTestId('cached-name')).toHaveTextContent('none')
})

it('支持 .csv 上传、多行表头、点击网格行号刷新与自定义中文字段名', async () => {
  vi.mocked(inspectAnalysisExcel).mockImplementation((body) => {
    if (!body.sheet) {
      return Promise.resolve(respond({ sheets: ['CSV'], columns: [], detected_format: 'csv' }))
    }
    if (!body.selected_columns?.length) {
      return Promise.resolve(
        respond({
          sheets: ['CSV'],
          columns: ['A', 'B'],
          headers: ['区域', '2026Q1_销售额'],
          total_rows: 2,
          detected_format: 'csv',
          grid: [
            { row_number: 1, cells: ['报表标题', ''] },
            { row_number: 2, cells: ['区域', '2026Q1_销售额'] },
            { row_number: 3, cells: ['华东', '1500'] },
          ],
          merged_spans: [{ start_row: 1, end_row: 1, start_col: 1, end_col: 2 }],
          suggested_columns: [
            { index: 1, letter: 'A', header: '区域', name: '区域', kind: 'dimension', data_type: '文本' },
            { index: 2, letter: 'B', header: '2026Q1_销售额', name: '销售额', kind: 'measure', data_type: '数值' },
          ],
        }),
      )
    }
    return Promise.resolve(
      respond({
        sheets: ['CSV'],
        columns: ['A', 'B'],
        headers: ['区域', '2026Q1_销售额'],
        ticket: 'csv-ticket',
        types: { 区域: '文本', 销售额: '数值' },
        rows: [{ 区域: '华东', 销售额: 1500 }],
        count: 2,
      }),
    )
  })

  const { user, result } = mount('target')
  await user.click(screen.getByText('运行'))
  await user.upload(picker(), new File(['区域,销售额\n华东,1500\n'], '台账.csv', { type: 'text/csv' }))
  expect(await screen.findByRole('table', { name: '原始表结构预览' })).toBeVisible()
  expect(screen.getByText(/检测到 1 处合并单元格/)).toBeVisible()

  await user.click(screen.getByText(/高级表结构设置/))
  expect(screen.getByText('数据区合并单元格向下填充')).toBeVisible()
  expect(screen.getByText('忽略隐藏行与隐藏列')).toBeVisible()

  await user.click(screen.getByTitle('将第 2 行设为表头起始行并刷新'))
  await waitFor(() => {
    expect(vi.mocked(inspectAnalysisExcel).mock.calls.at(-1)?.[0]).toMatchObject({
      sheet: 'CSV',
      header: 2,
      header_end: 2,
    })
  })

  await user.click(screen.getByText('核对并预览'))
  const authorizedTable = await screen.findByRole('table', { name: '授权数据预览' })
  expect(within(authorizedTable).getByText('华东')).toBeVisible()
  await user.click(screen.getByText('确认并运行'))
  expect(result).toHaveBeenCalledWith(expect.objectContaining({ excel_inputs: { file: 'csv-ticket' } }))
})

it('解析期间取消会中断请求，切换会话清除弹窗，画布 revision 变化自动关闭', async () => {
  vi.mocked(inspectAnalysisExcel).mockImplementation(() => new Promise(() => {}))
  const listeners = new Set<
    (state: { revision: string; saved?: unknown }, prev: { revision: string; saved?: unknown }) => void
  >()
  let state = { revision: 'rev-1', saved: undefined as unknown }
  const mockStore = {
    getState: () => state,
    subscribe: (
      listener: (next: { revision: string; saved?: unknown }, prev: { revision: string; saved?: unknown }) => void,
    ) => {
      listeners.add(listener)
      return () => {
        listeners.delete(listener)
      }
    },
    bump() {
      const prev = state
      state = { revision: 'rev-2', saved: undefined }
      for (const listener of listeners) listener(state, prev)
    },
  }
  const result = vi.fn()
  function Harness() {
    const excel = useExcelPreflight(mockStore)
    return (
      <>
        <button
          onClick={() => {
            void excel.prepare(plan, 'target').then(result)
          }}
        >
          运行
        </button>
        {excel.dialog}
      </>
    )
  }
  const user = userEvent.setup()
  render(<Harness />)
  await user.click(screen.getByText('运行'))
  await user.upload(picker(), new File(['内容'], '测试.xlsx'))
  await waitFor(() => {
    expect(inspectAnalysisExcel).toHaveBeenCalledOnce()
  })
  const signal = vi.mocked(inspectAnalysisExcel).mock.calls[0]?.[1]?.signal
  await user.click(screen.getByText('取消'))
  expect(signal?.aborted).toBe(true)
  expect(result).toHaveBeenCalledWith(null)

  await user.click(screen.getByText('运行'))
  await act(async () => {
    mockStore.bump()
    await Promise.resolve()
  })
  expect(screen.queryByRole('dialog')).toBeNull()
})
