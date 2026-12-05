import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { useState } from 'react'
import { useForm } from 'react-hook-form'

import { ErrorCode, ExportJobStatus, ExportScope, type ExportJobResponse } from '@/api/generated/model'
import {
  applyServerValidationErrors,
  ExportDialog,
  FormField,
  ProChip,
  ProRowActions,
  ProStatusDot,
  ProTable,
  QueryFilter,
  type ProTableColumn,
} from '@/components/common'
import { ApiError } from '@/lib/api-client'

interface SampleRow {
  id: string
  code: string
  name: string
  enabled: boolean
  deprecated?: boolean
}

const SAMPLE_ROWS: readonly SampleRow[] = [
  { id: '1', code: 'alpha', name: '第一项', enabled: true },
  { id: '2', code: 'beta', name: '第二项', enabled: false, deprecated: true },
]

function makeExportJob(overrides?: Partial<ExportJobResponse>): ExportJobResponse {
  return {
    export_id: '00000000-0000-4000-8000-000000000901',
    scope: ExportScope.all_filtered,
    status: ExportJobStatus.ready,
    row_count: 12,
    file_name: '员工列表.xlsx',
    expires_at: '2026-12-12T00:00:00Z',
    error_message: null,
    created_at: '2026-12-05T00:00:00Z',
    finished_at: '2026-12-05T00:00:01Z',
    ...overrides,
  }
}

describe('ProTable / QueryFilter / FormField / ExportDialog 通用组件底座', () => {
  test('ProTable 支持受控分页与排序切换、三档密度切换以及列显隐设置', async () => {
    const user = userEvent.setup()
    const paginationChanges: Array<{ page: number; page_size: number }> = []
    const sortChanges: Array<string | null> = []

    function Harness() {
      const [page, setPage] = useState(1)
      const [pageSize, setPageSize] = useState(10)
      const [sort, setSort] = useState<string | null>(null)

      const columns: readonly ProTableColumn<SampleRow>[] = [
        {
          id: 'code',
          header: '编码',
          isRowHeader: true,
          sortable: true,
          sortField: 'code',
          cell: (row) => row.code,
        },
        {
          id: 'name',
          header: '名称',
          cell: (row) => <ProChip tone="accent">{row.name}</ProChip>,
        },
        {
          id: 'status',
          header: '状态',
          cell: (row) => (
            <ProStatusDot tone={row.enabled ? 'success' : 'danger'} label={row.enabled ? '启用' : '停用'} />
          ),
        },
        {
          id: 'actions',
          header: '操作',
          cell: () => <ProRowActions items={[{ key: 'edit', label: '编辑', onPress: () => {} }]} />,
        },
      ]

      return (
        <ProTable
          title="测试资源"
          ariaLabel="测试资源表格"
          columns={columns}
          data={SAMPLE_ROWS}
          getRowId={(row) => row.id}
          getRowTone={(row) => (row.deprecated ? 'danger' : 'default')}
          sort={sort}
          onSortChange={(next) => {
            sortChanges.push(next)
            setSort(next)
          }}
          pagination={{
            page,
            pageSize,
            total: 25,
            onChange: (next) => {
              paginationChanges.push(next)
              setPage(next.page)
              setPageSize(next.page_size)
            },
          }}
        />
      )
    }

    render(<Harness />)

    const grid = screen.getByRole('grid', { name: '测试资源表格' })
    expect(grid).toHaveAttribute('data-density', 'default')
    expect(within(grid).getByRole('row', { name: 'beta' })).toHaveAttribute('data-row-tone', 'danger')

    // 排序三态：code -> -code -> null
    const sortBtn = within(grid).getByRole('button', { name: '编码' })
    await user.click(sortBtn)
    await user.click(sortBtn)
    await user.click(sortBtn)
    expect(sortChanges).toEqual(['code', '-code', null])

    // 分页同步
    await user.click(screen.getByRole('button', { name: '下一页' }))
    expect(paginationChanges.at(-1)).toEqual({ page: 2, page_size: 10 })

    // 密度三档切换：宽松 -> 紧凑 -> 默认
    await user.click(screen.getByRole('button', { name: '表格密度' }))
    await user.click(await screen.findByRole('menuitemradio', { name: '宽松' }))
    expect(grid).toHaveAttribute('data-density', 'comfortable')

    await user.click(screen.getByRole('button', { name: '表格密度' }))
    await user.click(await screen.findByRole('menuitemradio', { name: '紧凑' }))
    expect(grid).toHaveAttribute('data-density', 'compact')

    // 列显隐切换与重置
    expect(within(grid).getByText('第一项')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: '列设置' }))
    const dialog = await screen.findByRole('dialog')
    await user.click(within(dialog).getByRole('checkbox', { name: '名称' }))
    expect(within(grid).queryByText('第一项')).not.toBeInTheDocument()

    await user.click(within(dialog).getByRole('button', { name: '重置列' }))
    expect(within(grid).getByText('第一项')).toBeInTheDocument()
  })

  test('QueryFilter 支持超出折叠/展开与查询重置回调', async () => {
    const user = userEvent.setup()
    let searchCount = 0
    let resetCount = 0

    render(
      <QueryFilter
        defaultVisibleCount={2}
        onSearch={() => {
          searchCount += 1
        }}
        onReset={() => {
          resetCount += 1
        }}
        items={[
          { key: 'kw', label: '关键字', htmlFor: 'f-kw', content: <input id="f-kw" /> },
          { key: 'dept', label: '部门', htmlFor: 'f-dept', content: <input id="f-dept" /> },
          { key: 'role', label: '角色', htmlFor: 'f-role', content: <input id="f-role" /> },
        ]}
      />,
    )

    expect(screen.getByLabelText('关键字')).toBeInTheDocument()
    expect(screen.queryByLabelText('角色')).not.toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: '展开' }))
    expect(screen.getByLabelText('角色')).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: '查询' }))
    await user.click(screen.getByRole('button', { name: '重置' }))
    expect(searchCount).toBe(1)
    expect(resetCount).toBe(1)
  })

  test('applyServerValidationErrors 将嵌套 loc（如 ["body", "account", "login"]）准确标注到表单字段', async () => {
    interface NestedFormValues {
      account: {
        login: string
        username: string
      }
      part_time_department_ids: string[]
    }

    function FormHarness() {
      const form = useForm<NestedFormValues>({
        defaultValues: {
          account: { login: '', username: '' },
          part_time_department_ids: [],
        },
      })

      return (
        <div>
          <FormField label="关联账号" htmlFor="acc-login" error={form.formState.errors.account?.login?.message}>
            <input id="acc-login" {...form.register('account.login')} />
          </FormField>
          <FormField label="新建用户名" htmlFor="acc-user" error={form.formState.errors.account?.username?.message}>
            <input id="acc-user" {...form.register('account.username')} />
          </FormField>
          <FormField
            label="兼职部门"
            htmlFor="pt-depts"
            error={form.formState.errors.part_time_department_ids?.message}
          >
            <input id="pt-depts" />
          </FormField>
          <button
            type="button"
            onClick={() => {
              const apiErr = new ApiError(422, {
                code: ErrorCode.VALIDATION_FAILED,
                message: '参数校验失败',
                detail: {
                  fields: [
                    { loc: ['body', 'account', 'login'], message: '请输入精准登录名', code: 'value_error' },
                    { loc: ['body', 'account', 'new', 'username'], message: '用户名已被占用', code: 'value_error' },
                    {
                      loc: ['body', 'part_time_department_ids', 0],
                      message: '兼职部门不能与主部门重复',
                      code: 'value_error',
                    },
                  ],
                },
              })
              applyServerValidationErrors(apiErr, form.setError, {
                allowedFields: ['account.login', 'account.username', 'part_time_department_ids'],
              })
            }}
          >
            注入错误
          </button>
        </div>
      )
    }

    const user = userEvent.setup()
    render(<FormHarness />)

    await user.click(screen.getByRole('button', { name: '注入错误' }))

    expect(await screen.findByText('请输入精准登录名')).toBeInTheDocument()
    expect(screen.getByText('用户名已被占用')).toBeInTheDocument()
    expect(screen.getByText('兼职部门不能与主部门重复')).toBeInTheDocument()
  })

  test('ExportDialog 完整覆盖 7 种结果分支并在关闭弹窗后立即停止异步轮询', async () => {
    const user = userEvent.setup()
    const downloadedFiles: string[] = []

    // 分支 1：同步 ready 直接下载
    const { unmount: unmountSync } = render(
      <ExportDialog
        isOpen={true}
        onClose={() => {}}
        createExport={() =>
          Promise.resolve(makeExportJob({ status: ExportJobStatus.ready, file_name: '同步导出.xlsx' }))
        }
        getExport={() => Promise.resolve(makeExportJob())}
        downloadExport={() => Promise.resolve({ blob: new Blob(['xlsx']), fileName: '同步导出.xlsx' })}
        triggerBrowserDownload={(_blob, fileName) => {
          downloadedFiles.push(fileName)
        }}
      />,
    )
    await user.click(await screen.findByRole('button', { name: '确认导出' }))
    expect(await screen.findByText('导出成功，已开始下载')).toBeInTheDocument()
    expect(downloadedFiles).toEqual(['同步导出.xlsx'])
    unmountSync()

    // 分支 2：异步轮询 + EXPORT_NOT_READY 继续等待 -> ready 下载
    let pollCalls = 0
    const { unmount: unmountAsync } = render(
      <ExportDialog
        isOpen={true}
        onClose={() => {}}
        pollIntervalMs={25}
        createExport={() => Promise.resolve(makeExportJob({ status: ExportJobStatus.queued }))}
        getExport={() => {
          pollCalls += 1
          if (pollCalls === 1) {
            return Promise.reject(
              new ApiError(409, { code: ErrorCode.EXPORT_NOT_READY, message: 'not ready', detail: null }),
            )
          }
          if (pollCalls === 2) {
            return Promise.resolve(makeExportJob({ status: ExportJobStatus.running, row_count: 2500 }))
          }
          return Promise.resolve(
            makeExportJob({ status: ExportJobStatus.ready, file_name: '异步导出.xlsx', row_count: 2500 }),
          )
        }}
        downloadExport={() => Promise.resolve({ blob: new Blob(['xlsx-async']), fileName: '异步导出.xlsx' })}
        triggerBrowserDownload={(_blob, fileName) => {
          downloadedFiles.push(fileName)
        }}
      />,
    )
    await user.click(await screen.findByRole('button', { name: '确认导出' }))
    expect(await screen.findByText('导出成功，已开始下载')).toBeInTheDocument()
    expect(downloadedFiles).toContain('异步导出.xlsx')
    expect(pollCalls).toBe(3)
    unmountAsync()

    // 分支 3：empty -> “无可导出数据”
    const { unmount: unmountEmpty } = render(
      <ExportDialog
        isOpen={true}
        onClose={() => {}}
        createExport={() => Promise.resolve(makeExportJob({ status: ExportJobStatus.empty, row_count: 0 }))}
        getExport={() => Promise.resolve(makeExportJob())}
        downloadExport={() => Promise.resolve({ blob: new Blob([]) })}
      />,
    )
    await user.click(await screen.findByRole('button', { name: '确认导出' }))
    expect(await screen.findByText('无可导出数据')).toBeInTheDocument()
    unmountEmpty()

    // 分支 4–6：PERMISSION_DENIED / EXPORT_ROW_LIMIT_EXCEEDED / EXPORT_STALE
    for (const errCase of [
      {
        error: new ApiError(403, { code: ErrorCode.PERMISSION_DENIED, message: 'denied', detail: null }),
        expected: '无导出权限',
      },
      {
        error: new ApiError(422, {
          code: ErrorCode.EXPORT_ROW_LIMIT_EXCEEDED,
          message: 'limit',
          detail: { limit: 100000 },
        }),
        expected: '请缩小筛选条件',
      },
    ]) {
      const { unmount } = render(
        <ExportDialog
          isOpen={true}
          onClose={() => {}}
          createExport={() => Promise.reject(errCase.error)}
          getExport={() => Promise.resolve(makeExportJob())}
          downloadExport={() => Promise.resolve({ blob: new Blob([]) })}
        />,
      )
      await user.click(await screen.findByRole('button', { name: '确认导出' }))
      expect(await screen.findByText(new RegExp(errCase.expected))).toBeInTheDocument()
      unmount()
    }

    // EXPORT_STALE 在下载复核失败时显示“权限已变化，请重新生成”
    const { unmount: unmountStale } = render(
      <ExportDialog
        isOpen={true}
        onClose={() => {}}
        createExport={() => Promise.resolve(makeExportJob({ status: ExportJobStatus.ready }))}
        getExport={() => Promise.resolve(makeExportJob())}
        downloadExport={() =>
          Promise.reject(new ApiError(409, { code: ErrorCode.EXPORT_STALE, message: 'stale', detail: null }))
        }
      />,
    )
    await user.click(await screen.findByRole('button', { name: '确认导出' }))
    expect(await screen.findByText('权限已变化，请重新生成')).toBeInTheDocument()
    unmountStale()

    // 关闭弹窗后轮询立即停止
    let closePollCount = 0
    function CloseStopHarness() {
      const [open, setOpen] = useState(true)
      return (
        <ExportDialog
          isOpen={open}
          onClose={() => {
            setOpen(false)
          }}
          pollIntervalMs={20}
          createExport={() => Promise.resolve(makeExportJob({ status: ExportJobStatus.running }))}
          getExport={() => {
            closePollCount += 1
            return Promise.resolve(makeExportJob({ status: ExportJobStatus.running }))
          }}
          downloadExport={() => Promise.resolve({ blob: new Blob([]) })}
        />
      )
    }

    render(<CloseStopHarness />)
    await user.click(await screen.findByRole('button', { name: '确认导出' }))
    await waitFor(() => {
      expect(closePollCount).toBeGreaterThanOrEqual(1)
    })
    await user.click(screen.getByRole('button', { name: '取消' }))
    const countAtClose = closePollCount
    await new Promise((resolve) => setTimeout(resolve, 70))
    expect(closePollCount).toBe(countAtClose)
  })
})
