import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi } from 'vitest'

import { ErrorCode, type AnalysisExportItem, type AnalysisExportVerifyResponse, type Plan } from '@/api/generated/model'
import { operationContracts } from '@/api/generated/response-schemas'
import {
  EXPORT_FORMAT_LABELS,
  ExportModal,
  FORMAT_OPTIONS,
  detectTempExcelDependency,
  type AnalysisExportApi,
} from '@/features/canvas/ExportModal'
import { ApiError, ContractError, createApiFetch } from '@/lib/api-client'
import { parseContentDispositionFileName } from '@/lib/download'
import { selectProOption } from '@/test/pro-controls-helpers'

const SAMPLE_SHA256 = 'a'.repeat(64)
const SAMPLE_PLAN_SHA256 = 'b'.repeat(64)
const SAMPLE_EXPORT_ID = '00000000-0000-4000-8000-000000000901'
const SAMPLE_CANVAS_ID = '00000000-0000-4000-8000-000000000902'
const SAMPLE_PROJECT_ID = '00000000-0000-4000-8000-000000000903'
const SAMPLE_ACCOUNT_ID = '00000000-0000-4000-8000-000000000904'
const SAMPLE_EMPLOYEE_ID = '00000000-0000-4000-8000-000000000905'
const SAMPLE_RUN_ID = '00000000-0000-4000-8000-000000000906'
const SAMPLE_DATASET_ID = '00000000-0000-4000-8000-000000000907'

function makeExportItem(overrides?: Partial<AnalysisExportItem>): AnalysisExportItem {
  const format = overrides?.export_format ?? 'xlsx'
  return {
    id: SAMPLE_EXPORT_ID,
    canvas_id: SAMPLE_CANVAS_ID,
    project_id: SAMPLE_PROJECT_ID,
    canvas_version: 3,
    node_id: 'agg_city',
    port: 'output',
    export_format: format,
    file_name: format === 'xlsx' ? '门店均价分析_agg_city_v3.xlsx' : '门店均价分析_agg_city_v3.csv',
    file_size_bytes: 18432,
    owner_account_id: SAMPLE_ACCOUNT_ID,
    owner_employee_id: SAMPLE_EMPLOYEE_ID,
    run_id: SAMPLE_RUN_ID,
    row_count: 128,
    result_sha256: SAMPLE_SHA256,
    created_at: '2026-12-15T08:30:00Z',
    evidence: {
      canvas_id: SAMPLE_CANVAS_ID,
      canvas_name: '华东门店均价分析',
      canvas_version: 3,
      project_id: SAMPLE_PROJECT_ID,
      node_id: 'agg_city',
      port: 'output',
      node_type: 'aggregate',
      is_recipe: false,
      run_id: SAMPLE_RUN_ID,
      export_format: format,
      row_count: 128,
      result_sha256: SAMPLE_SHA256,
      order_sensitive: false,
      plan_sha256: SAMPLE_PLAN_SHA256,
      parameters: {},
      auth_policy_revision: 5,
      platform_config_version: 2,
      tenant_config_version: 4,
      min_group_size: 5,
      columns: { city: 'text', avg_price: 'number' },
      dimensions: ['city'],
      measures: ['avg_price'],
      suppressed: false,
      sources: [
        {
          dataset_id: SAMPLE_DATASET_ID,
          name: '华东采集持久文件集',
          kind: 'file',
          version: 2,
          input_version: 4,
          row_scope_mode: 'business_key',
          row_scope_signature: 'sig-east-only',
          field_levels: { city: 'plain', price: 'plain' },
        },
      ],
    },
    ...overrides,
  }
}

function makeMockApi(overrides?: Partial<AnalysisExportApi>): AnalysisExportApi {
  return {
    createExport: vi.fn<AnalysisExportApi['createExport']>().mockResolvedValue(makeExportItem()),
    listExports: vi.fn<AnalysisExportApi['listExports']>().mockResolvedValue({ items: [] }),
    downloadExport: vi.fn<AnalysisExportApi['downloadExport']>().mockResolvedValue({
      blob: new Blob(['server-generated-xlsx-bytes'], {
        type: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
      }),
      fileName: '服务端复核_门店均价分析.xlsx',
    }),
    verifyExport: vi.fn<AnalysisExportApi['verifyExport']>().mockResolvedValue({
      export_id: SAMPLE_EXPORT_ID,
      verified: true,
      status: 'verified',
      reason: '源数据重算结果与导出证据完全一致',
      hash_matched: true,
      row_count_matched: true,
      metrics_matched: true,
      expected_row_count: 128,
      recomputed_row_count: 128,
      expected_result_sha256: SAMPLE_SHA256,
      recomputed_result_sha256: SAMPLE_SHA256,
      verified_at: '2026-12-15T09:00:00Z',
    }),
    ...overrides,
  }
}

describe('ExportModal（后端可复核分析结果导出弹窗）', () => {
  it('节点依赖未持久化临时表格输入时提前提示并禁止生成后端导出', async () => {
    const planWithTempExcel: Plan = {
      schema_version: 2,
      nodes: [
        {
          id: 'tmp_sheet',
          type: 'excel',
          config_version: 1,
          config: { columns: { city: 'dimension' } },
        },
        {
          id: 'agg_city',
          type: 'aggregate',
          config_version: 1,
          config: { groups: ['city'], measures: [{ column: 'city', op: 'count', alias: 'cnt' }] },
        },
      ],
      edges: [
        {
          id: 'e1',
          source: 'tmp_sheet',
          source_port: 'output',
          target: 'agg_city',
          target_port: 'main',
          ordinal: 0,
        },
      ],
    }

    expect(detectTempExcelDependency(planWithTempExcel, 'agg_city')).toBe(true)

    const api = makeMockApi()
    render(
      <ExportModal
        isOpen
        onClose={vi.fn()}
        canvasId="canvas-001"
        canvasName="临时表格分析画布"
        canvasVersion={2}
        nodeId="agg_city"
        plan={planWithTempExcel}
        api={api}
      />,
    )

    const warning = await screen.findByTestId('temp-excel-export-warning')
    expect(warning).toHaveTextContent('包含未持久化临时表格输入，无法生成可复核持久导出')
    expect(warning).toHaveTextContent('显式保存为持久文件数据集')
    await waitFor(() => {
      expect(api.listExports).toHaveBeenCalledTimes(1)
    })

    const createBtn = screen.getByTestId('create-analysis-export-btn')
    expect(createBtn).toBeDisabled()
    expect(api.createExport).not.toHaveBeenCalled()
  })

  it('发起后端 Excel 导出后展示完整复核依据并支持后端复核下载与源数据重算复核', async () => {
    const user = userEvent.setup()
    const createdItem = makeExportItem()
    const api = makeMockApi({
      createExport: vi.fn<AnalysisExportApi['createExport']>().mockResolvedValue(createdItem),
    })
    const triggerDownload = vi.fn<(blob: Blob, fileName: string) => void>()

    render(
      <ExportModal
        isOpen
        onClose={vi.fn()}
        canvasId="canvas-001"
        canvasName="华东门店均价分析"
        canvasVersion={3}
        nodeId="agg_city"
        nodeLabel="城市均价汇总"
        api={api}
        triggerBrowserDownload={triggerDownload}
      />,
    )

    await waitFor(() => {
      expect(api.listExports).toHaveBeenCalledWith({ canvas_id: 'canvas-001', limit: 20 })
    })

    // 1. 触发后端生成导出
    await user.click(screen.getByTestId('create-analysis-export-btn'))
    await waitFor(() => {
      expect(api.createExport).toHaveBeenCalledWith('canvas-001', {
        version: 3,
        node_id: 'agg_city',
        port: 'output',
        export_format: 'xlsx',
      })
    })

    // 2. 校验复核依据面板内容：画布版本、输入版本、运行标识、SHA-256
    const evidencePanel = await screen.findByTestId('export-evidence-panel')
    expect(evidencePanel).toHaveTextContent('v3')
    expect(screen.getByTestId('evidence-run-id')).toHaveTextContent(SAMPLE_RUN_ID)
    expect(screen.getByTestId('evidence-result-sha256')).toHaveTextContent(SAMPLE_SHA256)
    expect(screen.getByTestId(`source-input-version-${SAMPLE_DATASET_ID}`)).toHaveTextContent('输入版本 v4')

    // 3. 触发后端复核下载：只交付后端返回的 Blob，不在浏览器生成表格
    await user.click(screen.getByTestId('download-analysis-export-btn'))
    await waitFor(() => {
      expect(api.downloadExport).toHaveBeenCalledWith(SAMPLE_EXPORT_ID)
    })
    expect(triggerDownload).toHaveBeenCalledTimes(1)
    const [downloadedBlob, downloadedName] = triggerDownload.mock.calls[0] ?? []
    expect(downloadedBlob).toBeInstanceOf(Blob)
    expect(downloadedName).toBe('服务端复核_门店均价分析.xlsx')
    expect(await screen.findByTestId('export-download-success')).toHaveTextContent('二次复核通过，已开始下载')

    // 4. 触发源数据重算复核
    await user.click(screen.getByTestId('verify-analysis-export-btn'))
    await waitFor(() => {
      expect(api.verifyExport).toHaveBeenCalledWith(SAMPLE_EXPORT_ID)
    })
    expect(await screen.findByTestId('verify-status-chip')).toHaveTextContent('复核一致')
    expect(screen.getByTestId('export-verify-result')).toHaveTextContent('哈希比对：一致')
    expect(screen.getByTestId('export-verify-result')).toHaveTextContent('128 → 128')
  })

  it('可通过 ProSelect 切换 CSV 格式发起后端导出', async () => {
    const user = userEvent.setup()
    const csvItem = makeExportItem({ id: 'exp-csv-01', export_format: 'csv' })
    const api = makeMockApi({
      createExport: vi.fn<AnalysisExportApi['createExport']>().mockResolvedValue(csvItem),
    })

    render(<ExportModal isOpen onClose={vi.fn()} canvasId="canvas-001" canvasVersion={3} nodeId="agg_city" api={api} />)

    await waitFor(() => {
      expect(api.listExports).toHaveBeenCalledTimes(1)
    })
    const selectTrigger = screen.getByTestId('export-format-select')
    await user.click(selectTrigger)
    await user.click(await screen.findByRole('option', { name: /CSV 表格/ }))

    await user.click(screen.getByTestId('create-analysis-export-btn'))
    await waitFor(() => {
      expect(api.createExport).toHaveBeenCalledWith('canvas-001', {
        version: 3,
        node_id: 'agg_city',
        port: 'output',
        export_format: 'csv',
      })
    })
    expect(await screen.findByTestId('export-evidence-panel')).toHaveTextContent('CSV (.csv)')
  })

  it('下载被撤权或来源失效拒绝时按稳定错误码提示，且权限更窄用户复核不泄露超范围行数', async () => {
    const user = userEvent.setup()
    const existing = makeExportItem()
    const narrowVerify: AnalysisExportVerifyResponse = {
      export_id: 'exp-001',
      verified: false,
      status: 'scope_narrower',
      reason: '当前账号的数据行级权限窄于原导出范围，无法完成一致性格核',
      hash_matched: false,
      row_count_matched: false,
      metrics_matched: false,
      expected_row_count: null,
      recomputed_row_count: null,
      expected_result_sha256: null,
      recomputed_result_sha256: null,
      verified_at: '2026-12-15T09:10:00Z',
    }
    const triggerDownload = vi.fn<(blob: Blob, fileName: string) => void>()
    const api = makeMockApi({
      listExports: vi.fn<AnalysisExportApi['listExports']>().mockResolvedValue({ items: [existing] }),
      downloadExport: vi
        .fn<AnalysisExportApi['downloadExport']>()
        .mockRejectedValueOnce(
          new ApiError(403, { code: ErrorCode.PERMISSION_DENIED, message: 'RAW_INTERNAL_DETAIL_DO_NOT_SHOW' }),
        )
        .mockRejectedValueOnce(
          new ApiError(409, { code: ErrorCode.EXPORT_STALE, message: 'RAW_STALE_DETAIL_DO_NOT_SHOW' }),
        ),
      verifyExport: vi.fn<AnalysisExportApi['verifyExport']>().mockResolvedValue(narrowVerify),
    })

    render(
      <ExportModal
        isOpen
        onClose={vi.fn()}
        canvasId="canvas-001"
        canvasVersion={3}
        nodeId="agg_city"
        initialExport={existing}
        api={api}
        triggerBrowserDownload={triggerDownload}
      />,
    )

    // 权限撤销（403 PERMISSION_DENIED）：严格按错误码映射提示，不透出后端 raw message
    await user.click(await screen.findByTestId('download-analysis-export-btn'))
    const err403 = await screen.findByTestId('export-error-alert')
    expect(err403).toHaveTextContent('二次复核未通过：当前权限已撤销或已降权')
    expect(err403).not.toHaveTextContent('RAW_INTERNAL_DETAIL_DO_NOT_SHOW')
    expect(triggerDownload).not.toHaveBeenCalled()

    // 来源/策略变化（409 EXPORT_STALE）
    await user.click(await screen.findByTestId('download-analysis-export-btn'))
    const err409 = await screen.findByTestId('export-error-alert')
    expect(err409).toHaveTextContent('二次复核未通过：来源数据集版本、字段策略或行级范围已变化')
    expect(err409).not.toHaveTextContent('RAW_STALE_DETAIL_DO_NOT_SHOW')
    expect(triggerDownload).not.toHaveBeenCalled()

    // 权限更窄用户复核：展示 scope_narrower 且不渲染任何行数对比
    await user.click(await screen.findByTestId('verify-analysis-export-btn'))
    expect(await screen.findByTestId('verify-status-chip')).toHaveTextContent('权限范围更窄')
    const verifyAlert = screen.getByTestId('export-verify-result')
    expect(verifyAlert).toHaveTextContent('哈希比对：不一致')
    expect(verifyAlert).not.toHaveTextContent('→')
  })

  it('exportsApi 通过 createApiFetch 执行强类型响应契约校验并解析下载文件名', async () => {
    const sampleItem = makeExportItem()
    const verifyBody: AnalysisExportVerifyResponse = {
      export_id: sampleItem.id,
      verified: true,
      status: 'verified',
      reason: '一致',
      hash_matched: true,
      row_count_matched: true,
      metrics_matched: true,
      expected_row_count: 128,
      recomputed_row_count: 128,
      expected_result_sha256: SAMPLE_SHA256,
      recomputed_result_sha256: SAMPLE_SHA256,
      verified_at: '2026-12-15T09:00:00Z',
    }
    const fetchMock = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(
        new Response(JSON.stringify(sampleItem), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        }),
      )
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ items: [sampleItem] }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        }),
      )
      .mockResolvedValueOnce(
        new Response(new Blob(['PK\x03\x04']), {
          status: 200,
          headers: {
            'Content-Type': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            'Content-Disposition': "attachment; filename*=UTF-8''%E5%9B%9E%E6%94%BE%E5%AF%BC%E5%87%BA.xlsx",
          },
        }),
      )
      .mockResolvedValueOnce(
        new Response(JSON.stringify(verifyBody), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        }),
      )
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ unexpected: true }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        }),
      )

    const testFetcher = createApiFetch(operationContracts, { fetchImpl: fetchMock })

    const created = await testFetcher<{ data: AnalysisExportItem }>(
      `/api/v1/tenant/analysis/canvases/${SAMPLE_CANVAS_ID}/exports`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ version: 3, node_id: 'agg_city', export_format: 'xlsx' }),
      },
    )
    expect(created.data.result_sha256).toBe(SAMPLE_SHA256)

    const listed = await testFetcher<{ data: { items: AnalysisExportItem[] } }>(
      `/api/v1/tenant/analysis/exports?canvas_id=${SAMPLE_CANVAS_ID}&limit=10`,
      { method: 'GET' },
    )
    expect(listed.data.items).toHaveLength(1)

    const downloaded = await testFetcher<{ data: Blob; headers: Headers }>(
      `/api/v1/tenant/analysis/exports/${sampleItem.id}/download`,
      { method: 'GET' },
    )
    expect(parseContentDispositionFileName(downloaded.headers.get('content-disposition'))).toBe('回放导出.xlsx')
    expect(downloaded.data.size).toBeGreaterThan(0)

    const verified = await testFetcher<{ data: AnalysisExportVerifyResponse }>(
      `/api/v1/tenant/analysis/exports/${sampleItem.id}/verify`,
      { method: 'POST' },
    )
    expect(verified.data.verified).toBe(true)

    await expect(
      testFetcher(`/api/v1/tenant/analysis/exports/${sampleItem.id}/verify`, { method: 'POST' }),
    ).rejects.toBeInstanceOf(ContractError)
  })

  it('FORMAT_OPTIONS 完整支持全部 12 种后端可复核导出格式（含静态图与办公文档）并提交所选格式', async () => {
    const expectedFormats = [
      'xlsx',
      'csv',
      'json',
      'parquet',
      'html',
      'md',
      'canvas_json',
      'svg',
      'png',
      'pdf',
      'docx',
      'pptx',
    ] as const
    expect(FORMAT_OPTIONS.map((opt) => opt.value)).toEqual([...expectedFormats])
    for (const fmt of expectedFormats) {
      expect(EXPORT_FORMAT_LABELS[fmt]).toBeTruthy()
    }

    const user = userEvent.setup()
    const createdDocx = makeExportItem({
      export_format: 'docx',
      file_name: '门店均价分析_agg_city_v3.docx',
    })
    const api = makeMockApi({
      createExport: vi.fn<AnalysisExportApi['createExport']>().mockResolvedValue(createdDocx),
    })

    render(
      <ExportModal
        isOpen
        onClose={vi.fn()}
        canvasId={SAMPLE_CANVAS_ID}
        canvasName="华东门店均价分析"
        canvasVersion={3}
        nodeId="agg_city"
        api={api}
      />,
    )

    await waitFor(() => {
      expect(api.listExports).toHaveBeenCalledTimes(1)
    })

    const selectBtn = screen.getByRole('button', { name: /导出文件格式/ })
    await selectProOption(user, selectBtn, /Word 可编辑文档/)

    await user.click(screen.getByTestId('create-analysis-export-btn'))
    await waitFor(() => {
      expect(api.createExport).toHaveBeenCalledWith(
        SAMPLE_CANVAS_ID,
        expect.objectContaining({
          version: 3,
          node_id: 'agg_city',
          export_format: 'docx',
        }),
      )
    })
    expect(await screen.findByText('门店均价分析_agg_city_v3.docx')).toBeVisible()
  })

  it('BL-055：当历史导出 can_download 为 false 时禁用下载并提示来源已更新，但保留源数据重算复核能力', async () => {
    const user = userEvent.setup()
    const staleItem = makeExportItem({
      can_download: false,
      file_name: '华东历史台账_v3.xlsx',
    })
    const api = makeMockApi({
      listExports: vi.fn<AnalysisExportApi['listExports']>().mockResolvedValue({ items: [staleItem] }),
      verifyExport: vi.fn<AnalysisExportApi['verifyExport']>().mockResolvedValue({
        export_id: SAMPLE_EXPORT_ID,
        verified: false,
        status: 'data_changed',
        reason: '来源文件数据集版本已变化，重算结果与原导出不一致',
        hash_matched: false,
        row_count_matched: false,
        metrics_matched: false,
        expected_row_count: 128,
        recomputed_row_count: 140,
        expected_result_sha256: SAMPLE_SHA256,
        recomputed_result_sha256: 'c'.repeat(64),
        verified_at: '2026-12-16T09:00:00Z',
      }),
    })

    render(
      <ExportModal
        isOpen
        onClose={vi.fn()}
        canvasId={SAMPLE_CANVAS_ID}
        canvasName="华东门店均价分析"
        canvasVersion={3}
        nodeId="agg_city"
        api={api}
      />,
    )

    const notice = await screen.findByTestId('export-stale-download-notice')
    expect(notice).toHaveTextContent('来源数据已更新，旧导出文件已不可继续下载')
    expect(screen.getByText('来源已变')).toBeVisible()

    const downloadBtn = screen.getByTestId('download-analysis-export-btn')
    expect(downloadBtn).toBeDisabled()
    expect(api.downloadExport).not.toHaveBeenCalled()

    const verifyBtn = screen.getByTestId('verify-analysis-export-btn')
    expect(verifyBtn).toBeEnabled()
    await user.click(verifyBtn)
    await waitFor(() => {
      expect(api.verifyExport).toHaveBeenCalledWith(SAMPLE_EXPORT_ID)
    })
    expect(await screen.findByTestId('verify-status-chip')).toHaveTextContent('源数据已变化')
  })

  it('BL-055：撤权后刷新返回空列表时立即清空旧选中详情、复核结果与下载成功提示，且不信任过期的 initialExport，同时兼顾新建导出', async () => {
    const user = userEvent.setup()
    const secretFile = '华东机密营收台账_v3.xlsx'
    const existing = makeExportItem({ file_name: secretFile, row_count: 888 })
    const newlyCreated = makeExportItem({
      id: '00000000-0000-4000-8000-000000000999',
      file_name: '最新合规导出_v3.xlsx',
      row_count: 42,
    })
    const listExportsMock = vi
      .fn<AnalysisExportApi['listExports']>()
      .mockResolvedValueOnce({ items: [existing] })
      .mockResolvedValueOnce({ items: [] })
    const triggerDownload = vi.fn<(blob: Blob, fileName: string) => void>()
    const api = makeMockApi({
      listExports: listExportsMock,
      createExport: vi.fn<AnalysisExportApi['createExport']>().mockResolvedValue(newlyCreated),
    })

    const { unmount } = render(
      <ExportModal
        isOpen
        onClose={vi.fn()}
        canvasId={SAMPLE_CANVAS_ID}
        canvasName="华东门店均价分析"
        canvasVersion={3}
        nodeId="agg_city"
        initialExport={existing}
        api={api}
        triggerBrowserDownload={triggerDownload}
      />,
    )

    // 1. 首次有权态：正常展示详情、下载成功提示与复核结果
    expect(await screen.findByTestId('export-evidence-panel')).toHaveTextContent(SAMPLE_SHA256)
    await user.click(screen.getByTestId('download-analysis-export-btn'))
    expect(await screen.findByTestId('export-download-success')).toBeVisible()
    await user.click(screen.getByTestId('verify-analysis-export-btn'))
    expect(await screen.findByTestId('export-verify-result')).toBeVisible()

    // 2. 撤权后手动刷新返回 [] -> 必须彻底清除选中详情、复核结果与下载成功提示，不残留旧文件名/行数/哈希
    await user.click(screen.getByRole('button', { name: '刷新' }))
    await waitFor(() => {
      expect(listExportsMock).toHaveBeenCalledTimes(2)
    })
    expect(screen.queryByTestId('export-evidence-panel')).not.toBeInTheDocument()
    expect(screen.queryByTestId('export-verify-result')).not.toBeInTheDocument()
    expect(screen.queryByTestId('export-download-success')).not.toBeInTheDocument()
    expect(screen.queryByText(secretFile)).not.toBeInTheDocument()
    expect(screen.queryByText(SAMPLE_SHA256)).not.toBeInTheDocument()
    expect(screen.queryByText('888 行')).not.toBeInTheDocument()

    // 3. 新建导出成功态仍正常展示最新导出记录
    await user.click(screen.getByTestId('create-analysis-export-btn'))
    expect(await screen.findByTestId('export-evidence-panel')).toHaveTextContent('42 行')
    expect(screen.getByText('最新合规导出_v3.xlsx')).toBeVisible()
    unmount()

    // 4. 初始打开即带过期 initialExport 但实时列表返回 [] -> 绝不渲染旧敏感元数据
    const emptyApi = makeMockApi({
      listExports: vi.fn<AnalysisExportApi['listExports']>().mockResolvedValue({ items: [] }),
    })
    render(
      <ExportModal
        isOpen
        onClose={vi.fn()}
        canvasId={SAMPLE_CANVAS_ID}
        canvasName="华东门店均价分析"
        canvasVersion={3}
        nodeId="agg_city"
        initialExport={existing}
        api={emptyApi}
      />,
    )
    await waitFor(() => {
      expect(emptyApi.listExports).toHaveBeenCalledTimes(1)
    })
    expect(screen.queryByTestId('export-evidence-panel')).not.toBeInTheDocument()
    expect(screen.queryByText(secretFile)).not.toBeInTheDocument()
    expect(screen.queryByText(SAMPLE_SHA256)).not.toBeInTheDocument()
  })

  it('BL-055：下载或复核被 403/404 拒绝时立即清空旧敏感详情、复核/下载反馈并触发实时列表刷新', async () => {
    const user = userEvent.setup()
    const secretFile = '待撤权敏感台账_v3.xlsx'
    const existing = makeExportItem({ file_name: secretFile, row_count: 666 })

    // 场景 A：下载返回 403 PERMISSION_DENIED，刷新列表返回 []
    const listAfter403 = vi
      .fn<AnalysisExportApi['listExports']>()
      .mockResolvedValueOnce({ items: [existing] })
      .mockResolvedValueOnce({ items: [] })
    const api403 = makeMockApi({
      listExports: listAfter403,
      downloadExport: vi
        .fn<AnalysisExportApi['downloadExport']>()
        .mockRejectedValueOnce(new ApiError(403, { code: ErrorCode.PERMISSION_DENIED, message: 'revoked' })),
    })
    const { unmount } = render(
      <ExportModal
        isOpen
        onClose={vi.fn()}
        canvasId={SAMPLE_CANVAS_ID}
        canvasVersion={3}
        nodeId="agg_city"
        api={api403}
      />,
    )

    expect(await screen.findByTestId('export-evidence-panel')).toHaveTextContent(SAMPLE_SHA256)
    // 先产生一条旧复核结果，验证 403 拒绝后一并清空
    await user.click(screen.getByTestId('verify-analysis-export-btn'))
    expect(await screen.findByTestId('export-verify-result')).toBeVisible()

    await user.click(screen.getByTestId('download-analysis-export-btn'))
    const err403 = await screen.findByTestId('export-error-alert')
    expect(err403).toHaveTextContent('二次复核未通过：当前权限已撤销或已降权')
    await waitFor(() => {
      expect(listAfter403).toHaveBeenCalledTimes(2)
    })
    expect(screen.queryByTestId('export-evidence-panel')).not.toBeInTheDocument()
    expect(screen.queryByTestId('export-verify-result')).not.toBeInTheDocument()
    expect(screen.queryByText(secretFile)).not.toBeInTheDocument()
    expect(screen.queryByText(SAMPLE_SHA256)).not.toBeInTheDocument()
    unmount()

    // 场景 B：复核返回 404 NOT_FOUND，刷新列表返回 []
    const listAfter404 = vi
      .fn<AnalysisExportApi['listExports']>()
      .mockResolvedValueOnce({ items: [existing] })
      .mockResolvedValueOnce({ items: [] })
    const api404 = makeMockApi({
      listExports: listAfter404,
      verifyExport: vi
        .fn<AnalysisExportApi['verifyExport']>()
        .mockRejectedValueOnce(new ApiError(404, { code: ErrorCode.NOT_FOUND, message: 'not found' })),
    })
    render(
      <ExportModal
        isOpen
        onClose={vi.fn()}
        canvasId={SAMPLE_CANVAS_ID}
        canvasVersion={3}
        nodeId="agg_city"
        api={api404}
      />,
    )

    expect(await screen.findByTestId('export-evidence-panel')).toHaveTextContent(SAMPLE_SHA256)
    await user.click(screen.getByTestId('verify-analysis-export-btn'))
    const err404 = await screen.findByTestId('export-error-alert')
    expect(err404).toHaveTextContent('目标导出记录、画布或依赖数据源不存在，或当前账号无权查看')
    await waitFor(() => {
      expect(listAfter404).toHaveBeenCalledTimes(2)
    })
    expect(screen.queryByTestId('export-evidence-panel')).not.toBeInTheDocument()
    expect(screen.queryByText(secretFile)).not.toBeInTheDocument()
    expect(screen.queryByText(SAMPLE_SHA256)).not.toBeInTheDocument()
  })
})
