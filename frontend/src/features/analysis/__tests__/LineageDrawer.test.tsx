import { QueryClientProvider } from '@tanstack/react-query'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'
import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from 'vitest'

import type { DatasetItem, DatasetLineageAndImpact, DerivedDatasetChange } from '@/api/generated/model'
import { DatasetsPage } from '@/features/analysis/DatasetsPage'
import { LineageDrawer, type DatasetLineageApi } from '@/features/analysis/LineageDrawer'
import { setDefaultApiRuntime } from '@/lib/api-client'
import { createAppQueryClient } from '@/lib/query-client'
import { sessionManager } from '@/lib/session-manager'
import { PENDING_ANNOUNCEMENTS_PATH, emptyPendingAnnouncementsResponse } from '@/test/announcement-gate-helpers'
import { makeSession, TENANT_ID } from '@/test/data-source-fixtures'

const DERIVED_ID = '00000000-0000-4000-8000-000000000801'
const SOURCE_CANVAS_ID = '00000000-0000-4000-8000-000000000802'
const UPSTREAM_FILE_ID = '00000000-0000-4000-8000-000000000803'

const derivedDataset: DatasetItem = {
  id: DERIVED_ID,
  name: '华东季度标准派生集',
  kind: 'derived',
  version: 2,
  columns: { region: 'dimension', revenue: 'measure' },
  group_by: ['region'],
  filterable: ['region', 'revenue'],
  person_related: false,
  can_edit: true,
}

const sampleLineage: DatasetLineageAndImpact = {
  dataset_id: DERIVED_ID,
  dataset_name: '华东季度标准派生集',
  dataset_kind: 'derived',
  dataset_version: 2,
  is_derived: true,
  input_version: 5,
  snapshot_version: 2,
  source_canvas_id: SOURCE_CANVAS_ID,
  source_canvas_name: '华东季度汇总画布',
  source_canvas_version: 4,
  source_node_id: 'agg_region',
  source_port: 'output',
  plan_sha256: 'c'.repeat(64),
  rule_versions: { 'rule-std-01': [1, 3] },
  upstream_sources: [
    {
      dataset_id: UPSTREAM_FILE_ID,
      name: '门店月报文件集',
      kind: 'file',
      dataset_version: 3,
      input_version: 7,
      required_operations: ['analysis:execute'],
      still_exists: true,
    },
  ],
  downstream_canvases: [
    { asset_type: 'canvas', asset_id: '00000000-0000-4000-8000-000000000811', name: '全国对比画布', direct: true },
  ],
  downstream_derived_datasets: [
    {
      asset_type: 'derived_dataset',
      asset_id: '00000000-0000-4000-8000-000000000812',
      name: '华东年度汇总派生集',
      direct: true,
    },
  ],
  downstream_dashboards: [
    { asset_type: 'dashboard', asset_id: '00000000-0000-4000-8000-000000000813', name: '华东经营看板', direct: true },
  ],
  downstream_reports: [
    { asset_type: 'report', asset_id: '00000000-0000-4000-8000-000000000814', name: 'Q4 经营复盘报告', direct: true },
  ],
  total_downstream_affected: 4,
}

const refreshedResult: DerivedDatasetChange = {
  id: DERIVED_ID,
  version: 3,
  snapshot_id: '00000000-0000-4000-8000-000000000899',
  snapshot_version: 3,
  source_canvas_id: SOURCE_CANVAS_ID,
  source_canvas_version: 4,
  source_node_id: 'agg_region',
  source_port: 'output',
  row_count: 356,
  source_sha256: 'd'.repeat(64),
  columns: { region: 'dimension', revenue: 'measure' },
  refresh_mode: 'manual',
}

const server = setupServer(
  http.get(PENDING_ANNOUNCEMENTS_PATH, emptyPendingAnnouncementsResponse),
  http.get('/api/v1/tenant/analysis/datasets', () => HttpResponse.json({ items: [derivedDataset], can_manage: true })),
  http.get('/api/v1/tenant/analysis/projects', () => HttpResponse.json({ items: [], can_create: false })),
  http.get(`/api/v1/tenant/analysis/datasets/${DERIVED_ID}/lineage`, () => HttpResponse.json(sampleLineage)),
  http.post(`/api/v1/tenant/analysis/derived-datasets/${DERIVED_ID}/refresh`, () => HttpResponse.json(refreshedResult)),
)

beforeAll(() => {
  server.listen({ onUnhandledFrame: 'error' })
})

afterEach(() => {
  server.resetHandlers()
  sessionManager.store.getState().reset()
  setDefaultApiRuntime(null)
})

afterAll(() => {
  server.close()
})

describe('LineageDrawer（数据集血缘、影响面与派生快照刷新）', () => {
  it('展示上游来源、来源画布与规则版本、下游四类受影响资产，并支持刷新派生快照', async () => {
    const user = userEvent.setup()
    const onRefreshed = vi.fn()
    const onOpenCanvas = vi.fn()
    const api: DatasetLineageApi = {
      getLineage: vi
        .fn<DatasetLineageApi['getLineage']>()
        .mockResolvedValueOnce(sampleLineage)
        .mockResolvedValueOnce({ ...sampleLineage, dataset_version: 3, snapshot_version: 3 }),
      refreshDerived: vi.fn<DatasetLineageApi['refreshDerived']>().mockResolvedValue(refreshedResult),
    }

    render(
      <LineageDrawer
        isOpen
        onClose={vi.fn()}
        dataset={derivedDataset}
        canRefresh
        onOpenCanvas={onOpenCanvas}
        onRefreshed={onRefreshed}
        api={api}
      />,
    )

    await waitFor(() => {
      expect(api.getLineage).toHaveBeenCalledWith(DERIVED_ID)
    })

    // 上游来源与来源画布 / 规则版本
    const upstreamList = await screen.findByTestId('lineage-upstream-list')
    expect(upstreamList).toHaveTextContent('门店月报文件集')
    expect(upstreamList).toHaveTextContent('持久文件集')
    expect(screen.getByText(/华东季度汇总画布/)).toBeVisible()
    expect(screen.getByText(/规则集 rule-std · v1 \/ v3/)).toBeVisible()

    // 点击打开来源画布
    const summarySection = screen.getByRole('region', { name: '数据集血缘摘要' })
    await user.click(within(summarySection).getByRole('button', { name: '打开画布' }))
    expect(onOpenCanvas).toHaveBeenCalledWith(SOURCE_CANVAS_ID)

    // 下游受影响资产四类清单
    expect(screen.getByTestId('lineage-downstream-canvases')).toHaveTextContent('全国对比画布')
    expect(screen.getByTestId('lineage-downstream-derived')).toHaveTextContent('华东年度汇总派生集')
    expect(screen.getByTestId('lineage-downstream-dashboards')).toHaveTextContent('华东经营看板')
    expect(screen.getByTestId('lineage-downstream-reports')).toHaveTextContent('Q4 经营复盘报告')

    // 点击刷新快照
    await user.click(screen.getByTestId('lineage-refresh-snapshot-btn'))
    await waitFor(() => {
      expect(api.refreshDerived).toHaveBeenCalledWith(DERIVED_ID, { expected_version: 2 })
    })
    expect(onRefreshed).toHaveBeenCalledWith(refreshedResult)
    expect(await screen.findByTestId('lineage-refresh-success')).toHaveTextContent('356')
    await waitFor(() => {
      expect(api.getLineage).toHaveBeenCalledTimes(2)
    })
  })

  it('DatasetsPage 对派生数据集集成「查看血缘」与快捷「刷新快照」交互', async () => {
    const user = userEvent.setup()
    let refreshCalledBody: unknown = null
    server.use(
      http.post(`/api/v1/tenant/analysis/derived-datasets/${DERIVED_ID}/refresh`, async ({ request }) => {
        refreshCalledBody = await request.json()
        return HttpResponse.json(refreshedResult)
      }),
    )

    const session = makeSession([
      'data_source:read',
      'data_source:manage',
      'analysis:canvas:read',
      'analysis:canvas:execute',
      'analysis:dataset:manage',
    ])
    const store = sessionManager.store.getState()
    store.setAccessToken('test-token', 600, Date.now(), {
      sessionType: session.session_type,
      sessionVersion: 2,
      tenantId: TENANT_ID,
    })
    store.setSession(session)
    store.setInitialized(true)
    setDefaultApiRuntime(sessionManager.apiRuntime)

    const client = createAppQueryClient()
    render(
      <QueryClientProvider client={client}>
        <DatasetsPage />
      </QueryClientProvider>,
    )

    expect(await screen.findByText('华东季度标准派生集')).toBeVisible()
    expect(screen.getByText('派生数据集')).toBeVisible()

    // 快捷刷新派生快照
    await user.click(screen.getByRole('button', { name: '刷新快照' }))
    await waitFor(() => {
      expect(refreshCalledBody).toEqual({ expected_version: 2 })
    })

    // 打开血缘与影响面弹窗
    await user.click(screen.getByRole('button', { name: '查看血缘' }))
    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByText('华东季度标准派生集 · 血缘与影响面')).toBeVisible()
    expect(await within(dialog).findByText('门店月报文件集')).toBeVisible()
    expect(within(dialog).getByText('华东经营看板')).toBeVisible()
  })
})
