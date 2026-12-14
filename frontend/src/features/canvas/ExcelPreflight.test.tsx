import { act, cleanup, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, expect, it, vi } from 'vitest'
import type { DatasetItem, ExcelPreview, Plan } from '@/api/generated/model'
import { inspectAnalysisExcel } from '@/api/generated/react-query/analysis/analysis'
import { sessionStore } from '@/stores/session-store'
import { contentOf } from './drafts'
import { useExcelPreflight } from './ExcelPreflight'

vi.mock('@/api/generated/react-query/analysis/analysis', () => ({ inspectAnalysisExcel: vi.fn() }))
const dataset: DatasetItem = {
  id: crypto.randomUUID(),
  version: 1,
  name: '部门',
  kind: 'departments',
  columns: { name: 'dimension' },
  group_by: ['name'],
  filterable: ['name'],
  person_related: false,
  can_edit: true,
}
const source = { type: 'excel' as const, config_version: 1, config: { dataset_id: dataset.id } }
const plan: Plan = {
  schema_version: 2,
  nodes: [
    { ...source, id: 'file' },
    { ...source, id: 'other' },
    { ...source, type: 'dataset', id: 'actual' },
    { type: 'output', id: 'target', config_version: 1, config: {} },
  ],
  edges: [{ id: 'edge', source: 'file', source_port: 'output', target: 'target', target_port: 'main', ordinal: 0 }],
}
const base: ExcelPreview = { sheets: ['销售'], columns: [], suggested: {} }
const respond = (data: ExcelPreview) => ({ status: 200 as const, data, headers: new Headers() })
function mount(target?: string) {
  const result = vi.fn()
  function Harness() {
    const excel = useExcelPreflight()
    return (
      <>
        <button
          onClick={() => {
            void excel.prepare(plan, target, [dataset]).then(result)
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

it('旁支不索要文件，草稿仅保留模板依赖', async () => {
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
    { [dataset.id]: 1 },
  )
  expect(draft.dataset_versions).toEqual({ [dataset.id]: 1 })
})

it('只核对目标祖先，修改映射后须再次预览，确认后重跑须重新选择文件', async () => {
  vi.mocked(inspectAnalysisExcel).mockImplementation((body) =>
    Promise.resolve(
      respond(
        body.mapping
          ? { ...base, ticket: '密封凭据', types: { name: '文本' }, rows: [{ name: '样本值' }], count: 1 }
          : body.sheet
            ? { ...base, columns: ['A', 'B', 'C'], department: 1, suggested: { name: 2 } }
            : base,
      ),
    ),
  )
  const { user, result } = mount('target')
  await user.click(screen.getByText('运行'))
  expect(screen.getByText(/节点 Excel 输入 1/)).toBeInTheDocument()
  expect(screen.queryByText(/节点 file/)).toBeNull()
  expect(screen.getByText(/2 MiB.*\.xlsx.*\.csv.*多行合并表头/)).toBeVisible()
  await user.upload(picker(), new File(['内容'], '测试.xlsx'))
  await screen.findByText('工作表')
  await user.click(screen.getByText('读取表头'))
  expect(await screen.findByText('核对并预览')).toBeDisabled()
  await user.click(screen.getByRole('button', { name: /部门匹配方式/ }))
  await user.click(await screen.findByRole('option', { name: '唯一部门名称' }))
  await user.click(screen.getByText('核对并预览'))
  expect(await screen.findByText('样本值')).toBeInTheDocument()
  expect(result).not.toHaveBeenCalled()
  expect(vi.mocked(inspectAnalysisExcel).mock.calls.at(-1)?.[0].department_mode).toBe('name')
  await user.click(screen.getByRole('button', { name: /部门匹配方式/ }))
  await user.click(await screen.findByRole('option', { name: '完整部门路径' }))
  expect(screen.queryByText('样本值')).toBeNull()
  expect(screen.getByText(/总部\/华东区\/销售部/)).toBeVisible()
  await user.click(screen.getByText('核对并预览'))
  expect(await screen.findByText('样本值')).toBeVisible()
  await user.click(screen.getByRole('button', { name: /name · 维度/ }))
  await user.click(await screen.findByRole('option', { name: 'C 列' }))
  expect(screen.queryByText('样本值')).toBeNull()
  await user.click(screen.getByText('核对并预览'))
  await user.click(await screen.findByText('确认并运行'))
  const calls = vi.mocked(inspectAnalysisExcel).mock.calls.map(([request]) => request)
  expect(calls.at(-1)).toMatchObject({
    node_id: 'file',
    department: 1,
    department_mode: 'path',
    mapping: { name: 3 },
    sheet: '销售',
    header: 1,
  })
  expect(new Set(calls.map((body) => body.run_id)).size).toBe(1)
  expect(result).toHaveBeenCalledWith({ run_id: calls[0]?.run_id, excel_inputs: { file: '密封凭据' } })
  expect(JSON.stringify(plan)).not.toContain('样本值')
  await user.click(screen.getByText('运行'))
  expect(screen.getByRole('button', { name: '沿用测试文件（测试.xlsx）' })).toBeVisible()
  await user.click(screen.getByText('取消'))
  expect(result).toHaveBeenLastCalledWith(null)
})

it('设计期挂载测试文件后预览自动静默重检不弹窗，失败回退弹窗，切换会话立即清空缓存', async () => {
  let failSilent = false
  vi.mocked(inspectAnalysisExcel).mockImplementation((body) => {
    if (failSilent && body.mapping) {
      return Promise.reject(new Error('网络错误'))
    }
    return Promise.resolve(
      respond(
        body.mapping
          ? { ...base, ticket: `凭据-${body.run_id}`, types: { name: '文本' }, rows: [{ name: '样本值' }], count: 1 }
          : body.sheet
            ? { ...base, columns: ['A', 'B', 'C'], department: 1, suggested: { name: 2 } }
            : base,
      ),
    )
  })

  const preparedResults: unknown[] = []
  function DesignHarness() {
    const excel = useExcelPreflight()
    return (
      <>
        <button
          onClick={() => {
            void excel.configureNode(plan, 'file', dataset)
          }}
        >
          挂载测试文件
        </button>
        <button
          onClick={() => {
            void excel.prepare(plan, 'target', [dataset], undefined, { reuseCached: true }).then((res) => {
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

  // 1. 通过属性面板入口挂载测试文件
  await user.click(screen.getByText('挂载测试文件'))
  await user.upload(picker(), new File(['内容'], '设计期样例.xlsx'))
  await screen.findByText('工作表')
  await user.click(screen.getByText('读取表头'))
  await user.click(await screen.findByRole('button', { name: /部门匹配方式/ }))
  await user.click(await screen.findByRole('option', { name: '唯一部门名称' }))
  await user.click(screen.getByText('核对并预览'))
  await user.click(await screen.findByText('确认并挂载'))
  expect(screen.getByTestId('cached-name')).toHaveTextContent('设计期样例.xlsx')
  expect(screen.queryByRole('dialog')).toBeNull()

  // 2. 设计期预览自动静默重检，不弹窗且签发新 run_id 凭据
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

  // 3. 静默重检失败时自动回退弹出预检窗并预填文件与报错提示
  failSilent = true
  await user.click(screen.getByText('设计期预览'))
  const fallbackDialog = await screen.findByRole('dialog')
  expect(fallbackDialog).toBeVisible()
  expect(within(fallbackDialog).getByText('无法核对缓存的 Excel 文件，请重新确认或更换文件。')).toBeVisible()
  expect(within(fallbackDialog).getByText('设计期样例.xlsx')).toBeVisible()
  await user.click(within(fallbackDialog).getByText('取消'))
  failSilent = false

  // 4. 切换会话版本立即释放本页内存缓存
  await act(async () => {
    sessionStore.getState().bumpSessionVersion()
    await Promise.resolve()
  })
  expect(screen.getByTestId('cached-name')).toHaveTextContent('none')
})

it('解析期间取消会中断请求，切换会话清除弹窗', async () => {
  vi.mocked(inspectAnalysisExcel).mockImplementation(() => new Promise(() => {}))
  const { user, result } = mount()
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
    sessionStore.getState().bumpSessionVersion()
    await Promise.resolve()
  })
  expect(screen.queryByRole('dialog')).toBeNull()
  expect(result).toHaveBeenCalledTimes(2)
  expect(result).toHaveBeenLastCalledWith(null)
})

it('保留前端显式错误提示，空表头明确报错，画布 revision 变化时自动关闭弹窗', async () => {
  vi.mocked(inspectAnalysisExcel)
    .mockResolvedValueOnce(respond({ sheets: [], columns: [], suggested: {} }))
    .mockResolvedValueOnce(respond(base))
    .mockResolvedValueOnce(respond({ sheets: ['销售'], columns: [], suggested: {} }))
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
            void excel.prepare(plan, 'target', [dataset]).then(result)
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
  await user.upload(picker(), new File(['内容'], '空表.xlsx'))
  expect(await screen.findByText('没有可见的工作表')).toBeVisible()

  await user.upload(picker(), new File(['内容'], '空表头.xlsx'))
  await screen.findByText('工作表')
  await user.click(screen.getByText('读取表头'))
  expect(await screen.findByText('当前表头行未读取到有效列，请调整表头行号后重试。')).toBeVisible()

  await act(async () => {
    mockStore.bump()
    await Promise.resolve()
  })
  expect(screen.queryByRole('dialog')).toBeNull()
  expect(result).toHaveBeenCalledWith(null)
})

it('支持 .csv 上传、多行表头、高级结构选项、前 15 行网格预览与真实表头列名映射', async () => {
  vi.mocked(inspectAnalysisExcel).mockImplementation((body) => {
    if (!body.sheet) {
      return Promise.resolve(respond({ sheets: ['CSV'], columns: [], suggested: {}, detected_format: 'csv' }))
    }
    if (!body.mapping) {
      return Promise.resolve(
        respond({
          sheets: ['CSV'],
          columns: ['A', 'B', 'C'],
          headers: ['部门名称', '2026Q1 / name', '2026Q1 / 备注'],
          total_rows: 2,
          detected_format: 'csv',
          grid: [
            { row_number: 1, cells: ['报表标题', '', ''] },
            { row_number: 2, cells: ['部门名称', '2026Q1', '2026Q1'] },
            { row_number: 3, cells: ['', 'name', '备注'] },
            { row_number: 4, cells: ['销售一部', '项目甲', 'ok'] },
          ],
          merged_spans: [{ start_row: 2, end_row: 2, start_col: 2, end_col: 3 }],
          department: 1,
          suggested: { name: 2 },
        }),
      )
    }
    return Promise.resolve(
      respond({
        sheets: ['CSV'],
        columns: ['A', 'B', 'C'],
        headers: ['部门名称', '2026Q1 / name', '2026Q1 / 备注'],
        suggested: { name: 2 },
        ticket: 'csv-ticket',
        types: { name: '文本' },
        rows: [{ name: '项目甲' }],
        count: 2,
      }),
    )
  })

  const { user, result } = mount('target')
  await user.click(screen.getByText('运行'))
  await user.upload(picker(), new File(['部门名称,name\n销售一部,项目甲\n'], '台账.csv', { type: 'text/csv' }))
  await screen.findByText('工作表')

  // 展开高级表结构设置并开启多行表头
  await user.click(screen.getByText(/高级表结构设置/))
  expect(screen.getByText('数据区合并单元格向下填充')).toBeVisible()
  expect(screen.getByText('忽略隐藏行与隐藏列')).toBeVisible()

  await user.click(screen.getByText('读取表头'))
  // 验证前 15 行原始表结构网格与合并单元格提示显示
  expect(await screen.findByRole('table', { name: '原始表结构预览' })).toBeVisible()
  expect(screen.getByText(/检测到 1 处合并单元格/)).toBeVisible()
  // 列映射下拉显示真实拼接表头名而非盲选字母
  expect(screen.getByRole('button', { name: /部门列/ })).toHaveTextContent('A · 部门名称')
  expect(screen.getByRole('button', { name: /name · 维度/ })).toHaveTextContent('B · 2026Q1 / name')

  // 点击网格第 2 行行号快速切换表头起始行并刷新结构
  await user.click(screen.getByTitle('将第 2 行设为表头起始行并刷新'))
  await waitFor(() => {
    expect(vi.mocked(inspectAnalysisExcel).mock.calls.at(-1)?.[0]).toMatchObject({
      sheet: 'CSV',
      header: 2,
      header_end: 2,
    })
  })

  await user.click(screen.getByRole('button', { name: /部门匹配方式/ }))
  await user.click(await screen.findByRole('option', { name: '唯一部门名称' }))
  await user.click(screen.getByText('核对并预览'))
  const authorizedTable = await screen.findByRole('table', { name: '授权数据预览' })
  expect(within(authorizedTable).getByText('项目甲')).toBeVisible()
  await user.click(screen.getByText('确认并运行'))
  expect(result).toHaveBeenCalledWith(expect.objectContaining({ excel_inputs: { file: 'csv-ticket' } }))
})
