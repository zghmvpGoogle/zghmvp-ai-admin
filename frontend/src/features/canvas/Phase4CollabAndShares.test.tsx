import { createHash } from 'node:crypto'

import { QueryClientProvider } from '@tanstack/react-query'
import { cleanup, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'
import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from 'vitest'

import {
  AnalysisDeliverableKind,
  AnalysisDeliverableReviewStatus,
  AnalysisShareAccessOutcome,
  AnalysisShareTargetKind,
  ErrorCode,
  MergeConflictItemConflictKind,
  MergeConflictItemEntityKind,
  PublicShareDashboardWidgetStatus,
  PublicShareReportBlockStatus,
  ReportBlockBlockType,
  ShareLinkItemStatus,
  type AnalysisQuotasSummaryResponse,
  type CanvasPresenceHeartbeatRequest,
  type CanvasPresenceResponse,
  type CanvasThreeWayMergeApplyRequest,
  type CanvasThreeWayMergeApplyResponse,
  type CanvasThreeWayMergePreviewResponse,
  type CreateShareLinkRequest,
  type CreateShareLinkResponse,
  type DecideDeliverableReviewRequest,
  type DeliverableReviewItem,
  type PublicAnalysisShareResponse,
  type ShareLinkAccessLogItem,
  type ShareLinkItem,
} from '@/api/generated/model'
import { handlers } from '@/api/generated/msw/handlers'
import type { ChartProps } from '@/components/charts/Chart'
import { DeliverableReviewsDrawer } from '@/features/analysis-deliverables/DeliverableReviewsDrawer'
import { ExternalShareModal } from '@/features/analysis-deliverables/ExternalShareModal'
import { CanvasConflictMergeModal, computeSqlSha256Hex } from '@/features/canvas/CanvasConflictMergeModal'
import { CollabPresenceBar } from '@/features/canvas/CollabPresenceBar'
import { PublicShareViewerPage } from '@/features/public-share/PublicShareViewerPage'
import { createAppQueryClient } from '@/lib/query-client'

vi.mock('@/components/charts/Chart', () => ({
  Chart: ({ ariaLabel }: ChartProps) => <div data-testid="mock-public-chart">{ariaLabel}</div>,
}))

const server = setupServer(...handlers)

beforeAll(() => {
  server.listen()
})
afterAll(() => {
  server.close()
})
afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  server.resetHandlers()
})

const CANVAS_ID = '00000000-0000-4000-8000-000000004001'
const REPORT_ID = '00000000-0000-4000-8000-000000004002'
const DASHBOARD_ID = '00000000-0000-4000-8000-000000004003'
const EMP_SELF_ID = '00000000-0000-4000-8000-000000004101'
const EMP_PEER_ID = '00000000-0000-4000-8000-000000004102'
const EMP_REVIEWER_ID = '00000000-0000-4000-8000-000000004103'
const REVIEW_A_ID = '00000000-0000-4000-8000-000000004201'
const REVIEW_B_ID = '00000000-0000-4000-8000-000000004202'
const REVIEW_C_ID = '00000000-0000-4000-8000-000000004203'
const SHARE_LINK_ID = '00000000-0000-4000-8000-000000004301'
const LOG_1_ID = '00000000-0000-4000-8000-000000004401'
const LOG_2_ID = '00000000-0000-4000-8000-000000004402'

const ISO_NOW = '2026-12-16T08:00:00Z'
const ISO_FUTURE = '2026-12-30T08:00:00Z'

function makeQuotas(overrides: Partial<AnalysisQuotasSummaryResponse> = {}): AnalysisQuotasSummaryResponse {
  return {
    plan_code: 'enterprise',
    plan_name: '企业版套餐',
    max_analysis_projects: 100,
    max_analysis_concurrent_runs: 10,
    effective_concurrent_runs_limit: 10,
    max_analysis_schedules: 50,
    max_analysis_share_links: 20,
    analysis_history_retention_days: 90,
    external_sharing_enabled: false,
    external_embed_enabled: false,
    items: [
      {
        key: 'analysis_share_links',
        label: '有效外部只读链接',
        used: 0,
        limit: 20,
        remaining: 20,
        unit: '条',
        exceeded: false,
      },
    ],
    fairness: {
      global_max_concurrent: 16,
      active_total: 1,
      queued_total: 0,
      tenant_active: 1,
      tenant_queued: 0,
      effective_tenant_limit: 10,
    },
    ...overrides,
  }
}

function makeShareLinkItem(overrides: Partial<ShareLinkItem> = {}): ShareLinkItem {
  return {
    id: SHARE_LINK_ID,
    project_id: null,
    target_kind: AnalysisShareTargetKind.report_snapshot,
    target_id: REPORT_ID,
    target_version: 2,
    title: 'Q4 华东区经营月报（只读）',
    token_prefix: 'shr_a9f2',
    allow_embed: true,
    frame_ancestors: ['https://portal.example.com'],
    max_views: 50,
    view_count: 3,
    expires_at: ISO_FUTURE,
    revoked_at: null,
    revoke_reason: null,
    is_active: true,
    status: ShareLinkItemStatus.active,
    creator_employee_id: EMP_SELF_ID,
    last_accessed_at: ISO_NOW,
    created_at: ISO_NOW,
    updated_at: ISO_NOW,
    ...overrides,
  }
}

function renderWithQuery(ui: React.ReactNode) {
  const queryClient = createAppQueryClient()
  return render(<QueryClientProvider client={queryClient}>{ui}</QueryClientProvider>)
}

describe('P4-05 CollabPresenceBar 在线协同、互斥节点软锁与版本漂移提示', () => {
  it('挂载发送 heartbeat、展示本人与协作者并支持申请/释放软锁，卸载时发送 leave', async () => {
    const user = userEvent.setup()
    const recordedActions: CanvasPresenceHeartbeatRequest[] = []
    let selfLockedNode: string | null = null

    const buildPresence = (): CanvasPresenceResponse => ({
      canvas_id: CANVAS_ID,
      server_version: 3,
      ttl_seconds: 90,
      items: [
        {
          employee_id: EMP_SELF_ID,
          display_name: '张三',
          is_self: true,
          focused_node_id: 'node_agg_1',
          locked_node_id: selfLockedNode,
          lock_acquired_at: selfLockedNode ? ISO_NOW : null,
          base_version: 3,
          last_seen_at: ISO_NOW,
          expires_at: ISO_FUTURE,
        },
        {
          employee_id: EMP_PEER_ID,
          display_name: '李四',
          is_self: false,
          focused_node_id: 'node_other',
          locked_node_id: null,
          lock_acquired_at: null,
          base_version: 3,
          last_seen_at: ISO_NOW,
          expires_at: ISO_FUTURE,
        },
      ],
    })

    server.use(
      http.get(`*/api/v1/tenant/analysis/canvases/${CANVAS_ID}/presence`, () => HttpResponse.json(buildPresence())),
      http.post(`*/api/v1/tenant/analysis/canvases/${CANVAS_ID}/presence`, async ({ request }) => {
        const body = (await request.json()) as CanvasPresenceHeartbeatRequest
        recordedActions.push(body)
        if (body.action === 'acquire_lock') {
          selfLockedNode = body.lock_node_id ?? null
        } else if (body.action === 'release_lock') {
          selfLockedNode = null
        }
        return HttpResponse.json(buildPresence())
      }),
    )

    const view = renderWithQuery(
      <CollabPresenceBar canvasId={CANVAS_ID} serverVersion={3} selectedNodeId="node_agg_1" canEdit />,
    )

    await waitFor(() => {
      expect(recordedActions.some((req) => req.action === 'heartbeat' && req.focused_node_id === 'node_agg_1')).toBe(
        true,
      )
    })

    expect(await screen.findByTestId('collab-member-self')).toHaveTextContent('张三（本人）')
    expect(screen.getByTestId(`collab-member-${EMP_PEER_ID}`)).toHaveTextContent('李四')
    expect(screen.getByTestId('collab-ttl-hint')).toHaveTextContent('90 秒')

    // 申请节点软锁
    await user.click(screen.getByTestId('collab-acquire-lock-btn'))
    expect(await screen.findByTestId('collab-self-lock-chip')).toHaveTextContent('本人已锁定节点')
    expect(recordedActions.some((req) => req.action === 'acquire_lock' && req.lock_node_id === 'node_agg_1')).toBe(true)

    // 释放软锁
    await user.click(screen.getByTestId('collab-release-lock-btn'))
    expect(await screen.findByTestId('collab-acquire-lock-btn')).toBeVisible()
    expect(recordedActions.some((req) => req.action === 'release_lock' && req.lock_node_id === 'node_agg_1')).toBe(true)

    // 卸载时发送 leave
    view.unmount()
    await waitFor(() => {
      expect(recordedActions.some((req) => req.action === 'leave')).toBe(true)
    })
  })

  it('他人持有软锁时显式警示禁止抢占，并在服务端版本领先时提供合并冲突入口', async () => {
    const user = userEvent.setup()
    const onServerVersionChange = vi.fn()
    const onOpenMergeModal = vi.fn()

    const presencePayload: CanvasPresenceResponse = {
      canvas_id: CANVAS_ID,
      server_version: 5,
      ttl_seconds: 60,
      items: [
        {
          employee_id: EMP_SELF_ID,
          display_name: '张三',
          is_self: true,
          focused_node_id: 'node_sql_1',
          locked_node_id: null,
          lock_acquired_at: null,
          base_version: 3,
          last_seen_at: ISO_NOW,
          expires_at: ISO_FUTURE,
        },
        {
          employee_id: EMP_PEER_ID,
          display_name: '王五',
          is_self: false,
          focused_node_id: 'node_sql_1',
          locked_node_id: 'node_sql_1',
          lock_acquired_at: ISO_NOW,
          base_version: 5,
          last_seen_at: ISO_NOW,
          expires_at: ISO_FUTURE,
        },
      ],
    }

    server.use(
      http.get(`*/api/v1/tenant/analysis/canvases/${CANVAS_ID}/presence`, () => HttpResponse.json(presencePayload)),
      http.post(`*/api/v1/tenant/analysis/canvases/${CANVAS_ID}/presence`, () => HttpResponse.json(presencePayload)),
    )

    renderWithQuery(
      <CollabPresenceBar
        canvasId={CANVAS_ID}
        serverVersion={3}
        selectedNodeId="node_sql_1"
        canEdit
        onServerVersionChange={onServerVersionChange}
        onOpenMergeModal={onOpenMergeModal}
      />,
    )

    expect(await screen.findByTestId('collab-node-locked-by-other')).toHaveTextContent('由 王五 锁定中')
    expect(screen.queryByTestId('collab-acquire-lock-btn')).toBeNull()

    expect(screen.getByTestId('collab-version-drift-banner')).toHaveTextContent('v5')
    expect(onServerVersionChange).toHaveBeenCalledWith(5)

    await user.click(screen.getByTestId('collab-open-merge-btn'))
    expect(onOpenMergeModal).toHaveBeenCalledTimes(1)
  })

  it('抢锁遭遇 409 OBJECT_VERSION_CONFLICT 时展示冲突提示并刷新在线状态', async () => {
    const user = userEvent.setup()
    let conflictTriggered = false

    const buildPresence = (): CanvasPresenceResponse => ({
      canvas_id: CANVAS_ID,
      server_version: 3,
      ttl_seconds: 60,
      items: [
        {
          employee_id: EMP_SELF_ID,
          display_name: '张三',
          is_self: true,
          focused_node_id: 'node_agg_1',
          locked_node_id: null,
          lock_acquired_at: null,
          base_version: 3,
          last_seen_at: ISO_NOW,
          expires_at: ISO_FUTURE,
        },
        ...(conflictTriggered
          ? [
              {
                employee_id: EMP_PEER_ID,
                display_name: '协作者',
                is_self: false,
                focused_node_id: 'node_agg_1',
                locked_node_id: 'node_agg_1',
                lock_acquired_at: ISO_NOW,
                base_version: 3,
                last_seen_at: ISO_NOW,
                expires_at: ISO_FUTURE,
              },
            ]
          : []),
      ],
    })

    server.use(
      http.get(`*/api/v1/tenant/analysis/canvases/${CANVAS_ID}/presence`, () => HttpResponse.json(buildPresence())),
      http.post(`*/api/v1/tenant/analysis/canvases/${CANVAS_ID}/presence`, async ({ request }) => {
        const body = (await request.json()) as CanvasPresenceHeartbeatRequest
        if (body.action === 'acquire_lock') {
          conflictTriggered = true
          return HttpResponse.json(
            { code: ErrorCode.OBJECT_VERSION_CONFLICT, message: 'lock conflict' },
            { status: 409 },
          )
        }
        return HttpResponse.json(buildPresence())
      }),
    )

    renderWithQuery(<CollabPresenceBar canvasId={CANVAS_ID} serverVersion={3} selectedNodeId="node_agg_1" canEdit />)

    await user.click(await screen.findByTestId('collab-acquire-lock-btn'))
    expect(await screen.findByTestId('collab-lock-error')).toHaveTextContent('已被其他协作者锁定')
    expect(await screen.findByTestId('collab-node-locked-by-other')).toHaveTextContent('由 协作者 锁定中')
  })
})

describe('P4-05 CanvasConflictMergeModal 三方冲突合并与 AI SQL 摘要核对', () => {
  it('零冲突预览展示自动合并提示，并在核对 AI 起草 SQL 后提交正确 SHA-256 摘要', async () => {
    const user = userEvent.setup()
    const onMerged = vi.fn()
    const aiSqlText = 'SELECT region, SUM(sales) AS total_sales FROM input GROUP BY region'
    const expectedDigest = createHash('sha256').update(aiSqlText, 'utf8').digest('hex')
    let capturedApplyBody: CanvasThreeWayMergeApplyRequest | null = null

    const previewResponse: CanvasThreeWayMergePreviewResponse = {
      canvas_id: CANVAS_ID,
      base_version: 2,
      server_version: 3,
      can_auto_merge: true,
      conflicts: [],
      merged_name: '华东销售画布',
      merged_definition: {
        schema_version: 2,
        nodes: [
          {
            id: 'sql_ai_1',
            type: 'sql',
            label: 'AI 汇总查询',
            config_version: 1,
            config: {
              code_source: 'ai_draft',
              sql: aiSqlText,
            },
          },
        ],
        edges: [],
      },
      merged_parameters: [],
      summary: {
        added_nodes: 1,
        updated_nodes: 0,
        removed_nodes: 0,
        added_edges: 1,
        updated_edges: 0,
        removed_edges: 0,
        conflict_count: 0,
      },
    }

    const applyResponse: CanvasThreeWayMergeApplyResponse = {
      canvas_id: CANVAS_ID,
      base_version: 2,
      previous_server_version: 3,
      merged_version: 4,
      resolved_conflict_count: 0,
      python_confirmations_cleared: false,
      merged_name: '华东销售画布',
      merged_definition: previewResponse.merged_definition,
      merged_parameters: [],
    }

    server.use(
      http.post(`*/api/v1/tenant/analysis/canvases/${CANVAS_ID}/merge-preview`, () =>
        HttpResponse.json(previewResponse),
      ),
      http.post(`*/api/v1/tenant/analysis/canvases/${CANVAS_ID}/merge-apply`, async ({ request }) => {
        capturedApplyBody = (await request.json()) as CanvasThreeWayMergeApplyRequest
        return HttpResponse.json(applyResponse)
      }),
    )

    renderWithQuery(
      <CanvasConflictMergeModal
        isOpen
        canvasId={CANVAS_ID}
        baseVersion={2}
        localName="华东销售画布"
        localDefinition={{ schema_version: 2, nodes: [], edges: [] }}
        onClose={vi.fn()}
        onMerged={onMerged}
      />,
    )

    expect(await screen.findByTestId('merge-zero-conflict-alert')).toHaveTextContent('零冲突，可直接自动合并')
    expect(screen.getByTestId('merge-ai-sql-confirm-section')).toHaveTextContent(aiSqlText)

    const submitBtn = screen.getByTestId('merge-apply-submit-btn')
    expect(submitBtn).toBeDisabled()

    await user.click(screen.getByRole('checkbox', { name: /sql_ai_1/ }))
    expect(submitBtn).not.toBeDisabled()

    await user.click(submitBtn)
    await waitFor(() => {
      expect(onMerged).toHaveBeenCalledWith(applyResponse)
    })

    expect(capturedApplyBody).not.toBeNull()
    expect((capturedApplyBody as unknown as CanvasThreeWayMergeApplyRequest).expected_server_version).toBe(3)
    expect((capturedApplyBody as unknown as CanvasThreeWayMergeApplyRequest).sql_confirmations).toEqual({
      sql_ai_1: expectedDigest,
    })

    // 校验纯 JS SHA-256 回退实现与 Node crypto 结果完全一致
    const originalCrypto = globalThis.crypto
    Object.defineProperty(globalThis, 'crypto', { value: undefined, configurable: true })
    try {
      const fallbackDigest = await computeSqlSha256Hex(aiSqlText)
      expect(fallbackDigest).toBe(expectedDigest)
    } finally {
      Object.defineProperty(globalThis, 'crypto', { value: originalCrypto, configurable: true })
    }
  })

  it('支持逐条裁决冲突、处理 409 重新拉取最新差异并提示重新确认 Python 节点签章', async () => {
    const user = userEvent.setup()
    const onMerged = vi.fn()
    let previewAttempt = 0
    let applyAttempt = 0
    let lastApplyBody: CanvasThreeWayMergeApplyRequest | null = null

    server.use(
      http.post(`*/api/v1/tenant/analysis/canvases/${CANVAS_ID}/merge-preview`, () => {
        previewAttempt += 1
        const serverVer = previewAttempt === 1 ? 4 : 5
        const body: CanvasThreeWayMergePreviewResponse = {
          canvas_id: CANVAS_ID,
          base_version: 2,
          server_version: serverVer,
          can_auto_merge: false,
          conflicts: [
            {
              conflict_key: 'node:agg_1',
              entity_kind: MergeConflictItemEntityKind.node,
              entity_id: 'agg_1',
              conflict_kind: MergeConflictItemConflictKind.node_both_modified,
              summary: '节点 agg_1 的聚合配置在服务端与本地均被修改',
              base_value: { id: 'agg_1', metric: 'sales' },
              server_value: { id: 'agg_1', metric: 'revenue' },
              local_value: { id: 'agg_1', metric: 'profit' },
            },
            {
              conflict_key: 'canvas_meta:name',
              entity_kind: MergeConflictItemEntityKind.canvas_meta,
              entity_id: 'name',
              conflict_kind: MergeConflictItemConflictKind.name_both_modified,
              summary: '画布名称在服务端与本地均被修改',
              base_value: '旧画布名',
              server_value: '服务端新名称',
              local_value: '本地新名称',
            },
          ],
          merged_name: '服务端新名称',
          merged_definition: { schema_version: 2, nodes: [], edges: [] },
          merged_parameters: [],
          summary: {
            added_nodes: 0,
            updated_nodes: 1,
            removed_nodes: 0,
            added_edges: 0,
            updated_edges: 0,
            removed_edges: 0,
            conflict_count: 2,
          },
        }
        return HttpResponse.json(body)
      }),
      http.post(`*/api/v1/tenant/analysis/canvases/${CANVAS_ID}/merge-apply`, async ({ request }) => {
        applyAttempt += 1
        lastApplyBody = (await request.json()) as CanvasThreeWayMergeApplyRequest
        if (applyAttempt === 1) {
          return HttpResponse.json(
            { code: ErrorCode.OBJECT_VERSION_CONFLICT, message: 'server version moved' },
            { status: 409 },
          )
        }
        const applied: CanvasThreeWayMergeApplyResponse = {
          canvas_id: CANVAS_ID,
          base_version: 2,
          previous_server_version: 5,
          merged_version: 6,
          resolved_conflict_count: 2,
          python_confirmations_cleared: true,
          merged_name: '本地新名称',
          merged_definition: { schema_version: 2, nodes: [], edges: [] },
          merged_parameters: [],
        }
        return HttpResponse.json(applied)
      }),
    )

    renderWithQuery(
      <CanvasConflictMergeModal
        isOpen
        canvasId={CANVAS_ID}
        baseVersion={2}
        localName="本地新名称"
        localDefinition={{ schema_version: 2, nodes: [], edges: [] }}
        onClose={vi.fn()}
        onMerged={onMerged}
      />,
    )

    expect(await screen.findByTestId('merge-conflicts-list')).toHaveTextContent('node:agg_1')
    expect(screen.getByTestId('merge-apply-submit-btn')).toBeDisabled()

    await user.click(screen.getByTestId('conflict-use-server-node:agg_1'))
    expect(screen.getByTestId('merge-apply-submit-btn')).toBeDisabled()

    await user.click(screen.getByTestId('conflict-use-local-canvas_meta:name'))
    expect(screen.getByTestId('merge-apply-submit-btn')).not.toBeDisabled()

    // 首次提交遇 409 冲突
    await user.click(screen.getByTestId('merge-apply-submit-btn'))
    expect(await screen.findByTestId('merge-error-alert')).toHaveTextContent('重新拉取最新差异')

    // 重新拉取最新差异至 v5 并再次裁决提交
    await user.click(screen.getByTestId('merge-refetch-btn'))
    await waitFor(() => {
      expect(screen.getByTestId('merge-summary-section')).toHaveTextContent('服务端最新 v5')
    })

    await user.click(screen.getByTestId('conflict-use-server-node:agg_1'))
    await user.click(screen.getByTestId('conflict-use-local-canvas_meta:name'))
    await user.click(screen.getByTestId('merge-apply-submit-btn'))

    expect(await screen.findByTestId('merge-python-cleared-alert')).toHaveTextContent('重新确认 Python 节点签章')
    expect(onMerged).toHaveBeenCalledWith(
      expect.objectContaining({ merged_version: 6, python_confirmations_cleared: true }),
    )
    expect((lastApplyBody as unknown as CanvasThreeWayMergeApplyRequest).resolutions).toEqual({
      'node:agg_1': 'use_server',
      'canvas_meta:name': 'use_local',
    })
  })
})

describe('P4-05 DeliverableReviewsDrawer 分析成果双人复核工作台', () => {
  it('支持发起审核申请、拦截 409 重复提审并展示工单历史', async () => {
    const user = userEvent.setup()
    let hasPending = false
    const reviewItems: DeliverableReviewItem[] = [
      {
        id: REVIEW_A_ID,
        project_id: null,
        target_kind: AnalysisDeliverableKind.report,
        target_id: REPORT_ID,
        target_version: 1,
        title: 'Q4 华东区经营月报',
        summary: '初版口径核对',
        status: AnalysisDeliverableReviewStatus.approved,
        requester_employee_id: EMP_SELF_ID,
        requester_name: '张三',
        reviewer_employee_id: EMP_REVIEWER_ID,
        reviewer_name: '赵六',
        decision_note: '指标口径一致，同意发布',
        decided_by_employee_id: EMP_REVIEWER_ID,
        decided_by_name: '赵六',
        decided_at: ISO_NOW,
        version: 2,
        can_decide: false,
        can_cancel: false,
        created_at: ISO_NOW,
        updated_at: ISO_NOW,
      },
    ]

    server.use(
      http.get('*/api/v1/tenant/analysis/reviews', () => HttpResponse.json({ items: reviewItems })),
      http.post('*/api/v1/tenant/analysis/reviews', async ({ request }) => {
        if (hasPending) {
          return HttpResponse.json(
            { code: ErrorCode.OBJECT_VERSION_CONFLICT, message: 'already pending' },
            { status: 409 },
          )
        }
        const body = (await request.json()) as { summary?: string | null; reviewer_employee_id?: string | null }
        hasPending = true
        const created: DeliverableReviewItem = {
          id: REVIEW_B_ID,
          project_id: null,
          target_kind: AnalysisDeliverableKind.report,
          target_id: REPORT_ID,
          target_version: 2,
          title: 'Q4 华东区经营月报',
          summary: body.summary ?? null,
          status: AnalysisDeliverableReviewStatus.pending,
          requester_employee_id: EMP_SELF_ID,
          requester_name: '张三',
          reviewer_employee_id: body.reviewer_employee_id ?? null,
          reviewer_name: body.reviewer_employee_id ? '赵六' : null,
          decision_note: null,
          decided_by_employee_id: null,
          decided_by_name: null,
          decided_at: null,
          version: 1,
          can_decide: false,
          can_cancel: true,
          created_at: ISO_NOW,
          updated_at: ISO_NOW,
        }
        reviewItems.unshift(created)
        return HttpResponse.json(created)
      }),
    )

    renderWithQuery(
      <DeliverableReviewsDrawer
        isOpen
        targetKind={AnalysisDeliverableKind.report}
        targetId={REPORT_ID}
        targetTitle="Q4 华东区经营月报"
        onClose={vi.fn()}
      />,
    )

    expect(await screen.findByTestId(`review-item-${REVIEW_A_ID}`)).toHaveTextContent('已通过')
    expect(screen.getByTestId(`review-item-${REVIEW_A_ID}`)).toHaveTextContent('指标口径一致，同意发布')

    await user.type(screen.getByTestId('review-summary-input'), '请重点核查华东区毛利率口径')
    await user.click(screen.getByTestId('submit-deliverable-review-btn'))

    expect(await screen.findByTestId('deliverable-review-success')).toHaveTextContent('已成功发起审核申请')
    expect(await screen.findByTestId(`review-item-${REVIEW_B_ID}`)).toHaveTextContent('待审核')
    expect(screen.getByTestId(`review-self-constraint-${REVIEW_B_ID}`)).toHaveTextContent(
      '双人复核约束：提审人不可自审',
    )

    // 重复提审遇 409
    await user.click(screen.getByTestId('submit-deliverable-review-btn'))
    expect(await screen.findByTestId('deliverable-review-error')).toHaveTextContent('已存在待审核工单，不可重复提审')
  })

  it('待审核工单按权限展示审核通过/退回修改/撤回申请并处理 APPROVAL_SELF_REVIEW', async () => {
    const user = userEvent.setup()
    const decisions: Array<{ reviewId: string; body: DecideDeliverableReviewRequest }> = []
    let simulateSelfReviewError = true

    const reviewItems: DeliverableReviewItem[] = [
      {
        id: REVIEW_A_ID,
        project_id: null,
        target_kind: AnalysisDeliverableKind.canvas,
        target_id: CANVAS_ID,
        target_version: 5,
        title: '华东销售画布（待退回）',
        summary: '补充毛利口径节点',
        status: AnalysisDeliverableReviewStatus.pending,
        requester_employee_id: EMP_PEER_ID,
        requester_name: '李四',
        reviewer_employee_id: EMP_SELF_ID,
        reviewer_name: '张三',
        decision_note: null,
        decided_by_employee_id: null,
        decided_by_name: null,
        decided_at: null,
        version: 1,
        can_decide: true,
        can_cancel: false,
        created_at: ISO_NOW,
        updated_at: ISO_NOW,
      },
      {
        id: REVIEW_B_ID,
        project_id: null,
        target_kind: AnalysisDeliverableKind.canvas,
        target_id: CANVAS_ID,
        target_version: 4,
        title: '华东销售画布',
        summary: '新增区域异常检测节点',
        status: AnalysisDeliverableReviewStatus.pending,
        requester_employee_id: EMP_PEER_ID,
        requester_name: '李四',
        reviewer_employee_id: EMP_SELF_ID,
        reviewer_name: '张三',
        decision_note: null,
        decided_by_employee_id: null,
        decided_by_name: null,
        decided_at: null,
        version: 1,
        can_decide: true,
        can_cancel: false,
        created_at: ISO_NOW,
        updated_at: ISO_NOW,
      },
      {
        id: REVIEW_C_ID,
        project_id: null,
        target_kind: AnalysisDeliverableKind.canvas,
        target_id: CANVAS_ID,
        target_version: 3,
        title: '华东销售画布',
        summary: '本人提交待撤回工单',
        status: AnalysisDeliverableReviewStatus.pending,
        requester_employee_id: EMP_SELF_ID,
        requester_name: '张三',
        reviewer_employee_id: null,
        reviewer_name: null,
        decision_note: null,
        decided_by_employee_id: null,
        decided_by_name: null,
        decided_at: null,
        version: 1,
        can_decide: false,
        can_cancel: true,
        created_at: ISO_NOW,
        updated_at: ISO_NOW,
      },
    ]

    server.use(
      http.get('*/api/v1/tenant/analysis/reviews', () => HttpResponse.json({ items: reviewItems })),
      http.post('*/api/v1/tenant/analysis/reviews/:reviewId/decision', async ({ params, request }) => {
        const reviewId = String(params.reviewId)
        const body = (await request.json()) as DecideDeliverableReviewRequest
        if (reviewId === REVIEW_A_ID && simulateSelfReviewError) {
          simulateSelfReviewError = false
          return HttpResponse.json(
            { code: ErrorCode.APPROVAL_SELF_REVIEW, message: 'self review denied' },
            { status: 403 },
          )
        }
        decisions.push({ reviewId, body })
        const target = reviewItems.find((r) => r.id === reviewId)
        if (!target) {
          return HttpResponse.json({ code: ErrorCode.NOT_FOUND, message: 'not found' }, { status: 404 })
        }
        target.status =
          body.decision === 'approved'
            ? AnalysisDeliverableReviewStatus.approved
            : body.decision === 'changes_requested'
              ? AnalysisDeliverableReviewStatus.changes_requested
              : AnalysisDeliverableReviewStatus.cancelled
        target.decision_note = body.decision_note ?? null
        target.can_decide = false
        target.can_cancel = false
        target.version += 1
        return HttpResponse.json(target)
      }),
    )

    renderWithQuery(
      <DeliverableReviewsDrawer
        isOpen
        targetKind={AnalysisDeliverableKind.canvas}
        targetId={CANVAS_ID}
        targetTitle="华东销售画布"
        onClose={vi.fn()}
      />,
    )

    // 先触发 APPROVAL_SELF_REVIEW 错误提示，再点击退回修改
    await user.click(await screen.findByTestId(`reject-review-btn-${REVIEW_A_ID}`))
    expect(await screen.findByTestId('deliverable-review-error')).toHaveTextContent('提审人不可自审')

    await user.type(screen.getByTestId(`review-decision-note-${REVIEW_A_ID}`), '请补充缺失样本说明')
    await user.click(screen.getByTestId(`reject-review-btn-${REVIEW_A_ID}`))
    await waitFor(() => {
      expect(decisions).toContainEqual({
        reviewId: REVIEW_A_ID,
        body: { decision: 'changes_requested', expected_version: 1, decision_note: '请补充缺失样本说明' },
      })
    })
    expect(await screen.findByTestId(`review-status-${REVIEW_A_ID}`)).toHaveTextContent('需修改')

    // 审他人提交的工单：填写批注并点击审核通过
    const noteInput = screen.getByTestId(`review-decision-note-${REVIEW_B_ID}`)
    await user.type(noteInput, '逻辑与血缘核查无误')
    await user.click(screen.getByTestId(`approve-review-btn-${REVIEW_B_ID}`))

    await waitFor(() => {
      expect(decisions).toContainEqual({
        reviewId: REVIEW_B_ID,
        body: { decision: 'approved', expected_version: 1, decision_note: '逻辑与血缘核查无误' },
      })
    })
    expect(await screen.findByTestId(`review-status-${REVIEW_B_ID}`)).toHaveTextContent('已通过')

    // 本人提审工单：展示防自审提示，并可撤回申请
    expect(screen.getByTestId(`review-self-constraint-${REVIEW_C_ID}`)).toHaveTextContent(
      '双人复核约束：提审人不可自审',
    )
    expect(screen.queryByTestId(`approve-review-btn-${REVIEW_C_ID}`)).toBeNull()

    await user.click(screen.getByTestId(`cancel-review-btn-${REVIEW_C_ID}`))
    await waitFor(() => {
      expect(decisions).toContainEqual({
        reviewId: REVIEW_C_ID,
        body: { decision: 'cancelled', expected_version: 1 },
      })
    })
    expect(await screen.findByTestId(`review-status-${REVIEW_C_ID}`)).toHaveTextContent('已撤回')
  })
})

describe('P4-05 ExternalShareModal 外链策略拦截、一次性令牌创建、撤销与访问台账', () => {
  it('当租户 external_sharing_enabled 为 false 时展示默认关闭横幅并禁用创建表单', async () => {
    server.use(
      http.get('*/api/v1/tenant/analysis/quotas', () =>
        HttpResponse.json(makeQuotas({ external_sharing_enabled: false, external_embed_enabled: false })),
      ),
      http.get('*/api/v1/tenant/analysis/share-links', () =>
        HttpResponse.json({
          items: [],
          sharing_enabled: false,
          embed_enabled: false,
          max_ttl_days: 30,
        }),
      ),
    )

    renderWithQuery(
      <ExternalShareModal
        isOpen
        targetKind={AnalysisShareTargetKind.report_snapshot}
        targetId={REPORT_ID}
        targetTitle="Q4 华东区经营月报"
        targetVersion={2}
        onClose={vi.fn()}
      />,
    )

    expect(await screen.findByTestId('external-sharing-disabled-banner')).toHaveTextContent('外部只读分享默认关闭')
    expect(screen.getByTestId('external-sharing-disabled-banner')).toHaveTextContent('系统设置')
    expect(screen.getByTestId('create-share-link-btn')).toBeDisabled()
    expect(screen.getByTestId('share-title-input')).toBeDisabled()
  })

  it('开启外链与受控嵌入后支持创建一次性令牌卡片、查看脱敏访问台账与即时撤销外链', async () => {
    const user = userEvent.setup()
    let capturedCreateBody: CreateShareLinkRequest | null = null
    let links: ShareLinkItem[] = []
    const accessLogs: ShareLinkAccessLogItem[] = [
      {
        id: LOG_1_ID,
        share_link_id: SHARE_LINK_ID,
        outcome: AnalysisShareAccessOutcome.allowed,
        denied_reason: null,
        is_embed: false,
        client_ip_hash: 'secret_ip_hash_must_never_render_9999',
        referer_origin: null,
        accessed_at: ISO_NOW,
      },
      {
        id: LOG_2_ID,
        share_link_id: SHARE_LINK_ID,
        outcome: AnalysisShareAccessOutcome.denied,
        denied_reason: 'referer_not_allowed',
        is_embed: true,
        client_ip_hash: 'secret_ip_hash_must_never_render_8888',
        referer_origin: 'https://evil.example.net',
        accessed_at: ISO_NOW,
      },
    ]

    server.use(
      http.get('*/api/v1/tenant/analysis/quotas', () =>
        HttpResponse.json(makeQuotas({ external_sharing_enabled: true, external_embed_enabled: true })),
      ),
      http.get('*/api/v1/tenant/analysis/share-links', () =>
        HttpResponse.json({
          items: links,
          sharing_enabled: true,
          embed_enabled: true,
          max_ttl_days: 30,
        }),
      ),
      http.post('*/api/v1/tenant/analysis/share-links', async ({ request }) => {
        capturedCreateBody = (await request.json()) as CreateShareLinkRequest
        const item = makeShareLinkItem({
          title: capturedCreateBody.title ?? 'Q4 华东区经营月报',
          allow_embed: Boolean(capturedCreateBody.allow_embed),
          frame_ancestors: capturedCreateBody.frame_ancestors ?? [],
          max_views: capturedCreateBody.max_views ?? null,
          view_count: 0,
        })
        links = [item]
        const response: CreateShareLinkResponse = {
          item,
          share_token: 'shr_once_plain_secret_token_xyz',
          public_path: '/share/alpha/shr_once_plain_secret_token_xyz',
          api_path: '/api/v1/public/analysis-shares/alpha/shr_once_plain_secret_token_xyz',
        }
        return HttpResponse.json(response)
      }),
      http.get(`*/api/v1/tenant/analysis/share-links/${SHARE_LINK_ID}/access-logs`, () =>
        HttpResponse.json({ items: accessLogs }),
      ),
      http.post(`*/api/v1/tenant/analysis/share-links/${SHARE_LINK_ID}/revoke`, () => {
        const revoked = makeShareLinkItem({
          status: ShareLinkItemStatus.revoked,
          is_active: false,
          revoked_at: ISO_NOW,
          revoke_reason: '手动即时撤销外链',
        })
        links = [revoked]
        return HttpResponse.json(revoked)
      }),
    )

    renderWithQuery(
      <ExternalShareModal
        isOpen
        targetKind={AnalysisShareTargetKind.report_snapshot}
        targetId={REPORT_ID}
        targetTitle="Q4 华东区经营月报"
        targetVersion={2}
        onClose={vi.fn()}
      />,
    )

    await waitFor(() => {
      expect(screen.getByTestId('create-share-link-btn')).not.toBeDisabled()
    })

    await user.type(screen.getByTestId('share-title-input'), '管理层季度审阅链接')
    await user.click(screen.getByTestId('share-ttl-30d'))
    await user.click(screen.getByRole('switch', { name: '启用受控 iframe 嵌入' }))
    await user.type(screen.getByTestId('share-frame-ancestors-input'), 'https://portal.example.com')

    await user.click(screen.getByTestId('create-share-link-btn'))

    // 校验一次性高亮卡片展示完整外链、iframe 片段与安全提示
    const onceCard = await screen.findByTestId('share-link-once-card')
    expect(onceCard).toHaveTextContent('令牌仅展示这一次，关闭后无法再次查看明文')
    expect(within(onceCard).getByTestId('share-link-full-url')).toHaveTextContent(
      `${window.location.origin}/share/alpha/shr_once_plain_secret_token_xyz`,
    )
    expect(within(onceCard).getByTestId('share-link-iframe-snippet')).toHaveTextContent('<iframe')
    expect((capturedCreateBody as unknown as CreateShareLinkRequest).allow_embed).toBe(true)
    expect((capturedCreateBody as unknown as CreateShareLinkRequest).frame_ancestors).toEqual([
      'https://portal.example.com',
    ])

    // 展开访问台账：校验结果与拒绝原因，确认严禁渲染 IP 哈希
    await user.click(await screen.findByTestId(`toggle-access-logs-btn-${SHARE_LINK_ID}`))
    const logsPanel = await screen.findByTestId(`share-access-logs-panel-${SHARE_LINK_ID}`)
    expect(await within(logsPanel).findByTestId(`share-access-logs-list-${SHARE_LINK_ID}`)).toHaveTextContent(
      '允许访问',
    )
    expect(logsPanel).toHaveTextContent('已拒绝')
    expect(logsPanel).toHaveTextContent('嵌入来源不在 HTTPS 白名单内')
    expect(logsPanel).toHaveTextContent('iframe 嵌入')
    expect(logsPanel).not.toHaveTextContent('secret_ip_hash_must_never_render')

    // 即时撤销外链
    await user.click(screen.getByTestId(`revoke-share-link-btn-${SHARE_LINK_ID}`))
    expect(await screen.findByTestId(`share-link-status-${SHARE_LINK_ID}`)).toHaveTextContent('已撤销')
    expect(screen.queryByTestId(`revoke-share-link-btn-${SHARE_LINK_ID}`)).toBeNull()
  })

  it('仪表盘受控嵌入开启时拒绝非 HTTPS 来源白名单并展示校验提示', async () => {
    const user = userEvent.setup()

    server.use(
      http.get('*/api/v1/tenant/analysis/quotas', () =>
        HttpResponse.json(makeQuotas({ external_sharing_enabled: true, external_embed_enabled: true })),
      ),
      http.get('*/api/v1/tenant/analysis/share-links', () =>
        HttpResponse.json({
          items: [],
          sharing_enabled: true,
          embed_enabled: true,
          max_ttl_days: 30,
        }),
      ),
    )

    renderWithQuery(
      <ExternalShareModal
        isOpen
        targetKind={AnalysisShareTargetKind.dashboard}
        targetId={DASHBOARD_ID}
        targetTitle="华东经营监控仪表盘"
        onClose={vi.fn()}
      />,
    )

    await waitFor(() => {
      expect(screen.getByTestId('create-share-link-btn')).not.toBeDisabled()
    })

    await user.click(screen.getByRole('switch', { name: '启用受控 iframe 嵌入' }))
    await user.type(screen.getByTestId('share-frame-ancestors-input'), 'http://insecure.example.com')
    await user.click(screen.getByTestId('create-share-link-btn'))

    expect(await screen.findByTestId('external-share-error')).toHaveTextContent('仅允许 HTTPS 协议来源')
  })
})

describe('P4-05 PublicShareViewerPage 公开只读静态报告、仪表盘与异常态', () => {
  it('渲染静态报告快照（文本、KPI、表格与小样本抑制保护），且绝不渲染被抑制数据与租户导航', async () => {
    const publicReport: PublicAnalysisShareResponse = {
      share_link_id: SHARE_LINK_ID,
      tenant_code: 'alpha',
      target_kind: AnalysisShareTargetKind.report_snapshot,
      title: '2026 Q4 区域经营只读月报',
      target_version: 2,
      allow_embed: false,
      expires_at: ISO_FUTURE,
      view_count: 8,
      max_views: 100,
      generated_at: ISO_NOW,
      report_blocks: [
        {
          block_id: 'blk_text',
          block_type: ReportBlockBlockType.text,
          title: '经营摘要',
          status: PublicShareReportBlockStatus.ok,
          content: '<p>华东区本季度总体营收保持稳健增长。</p>',
        },
        {
          block_id: 'blk_kpi',
          block_type: ReportBlockBlockType.canvas_metric,
          title: '季度总营收',
          status: PublicShareReportBlockStatus.ok,
          columns: { revenue: 'Float64' },
          rows: [{ revenue: 128500 }],
          row_count: 1,
          metric_definition: { metric_column: 'revenue' },
        },
        {
          block_id: 'blk_table',
          block_type: ReportBlockBlockType.canvas_table,
          title: '分区域汇总表',
          status: PublicShareReportBlockStatus.ok,
          columns: { region: 'String', sales: 'Float64' },
          rows: [
            { region: '华东', sales: 82000 },
            { region: '华南', sales: 46500 },
          ],
          row_count: 2,
        },
        {
          block_id: 'blk_suppressed',
          block_type: ReportBlockBlockType.canvas_table,
          title: '小团队薪酬敏感汇总',
          status: PublicShareReportBlockStatus.suppressed,
          suppressed: true,
          rows: [{ secret_col: 'LEAKED_SENSITIVE_999' }],
          row_count: 0,
        },
      ],
      dashboard_widgets: [],
    }

    server.use(
      http.get('*/api/v1/public/analysis-shares/alpha/shr_report_token', () => HttpResponse.json(publicReport)),
    )

    renderWithQuery(<PublicShareViewerPage tenantCode="alpha" token="shr_report_token" />)

    expect(await screen.findByTestId('public-share-header')).toHaveTextContent('2026 Q4 区域经营只读月报')
    expect(screen.getByTestId('public-share-header')).toHaveTextContent('版本 v2')
    expect(screen.getByTestId('public-share-expiry')).toHaveTextContent('有效期至')
    expect(screen.getByTestId('public-report-text-blk_text')).toHaveTextContent('华东区本季度总体营收保持稳健增长')
    expect(screen.getByTestId('public-report-kpi-blk_kpi')).toHaveTextContent('128,500')
    expect(screen.getByTestId('public-report-block-blk_table')).toHaveTextContent('华东')

    // 小样本抑制保护生效，严禁显示被抑制明细
    expect(screen.getByTestId('public-report-block-suppressed-blk_suppressed')).toHaveTextContent('已触发小样本保护')
    expect(screen.queryByText('LEAKED_SENSITIVE_999')).toBeNull()

    // 严格独立只读容器，无侧栏/导航栏
    expect(screen.queryByRole('navigation')).toBeNull()
  })

  it('在受控嵌入模式下渲染只读仪表盘网格（KPI、表格与小样本抑制）并携带 embed=true 查询参数', async () => {
    let seenEmbedQuery: string | null = null
    const publicDashboard: PublicAnalysisShareResponse = {
      share_link_id: SHARE_LINK_ID,
      tenant_code: 'alpha',
      target_kind: AnalysisShareTargetKind.dashboard,
      title: '华东销售公开监控大盘',
      target_version: 3,
      allow_embed: true,
      expires_at: ISO_FUTURE,
      view_count: 12,
      max_views: null,
      generated_at: ISO_NOW,
      report_blocks: [],
      dashboard_widgets: [
        {
          widget_id: 'w_kpi',
          title: '活跃订单数',
          widget_type: 'metric',
          status: PublicShareDashboardWidgetStatus.ok,
          columns: { orders: 'Int64' },
          rows: [{ orders: 3420 }],
          row_count: 1,
          metric_summary: { orders: { sum: 3420 } },
          position: { w: 4 },
        },
        {
          widget_id: 'w_table',
          title: 'Top 城市表现',
          widget_type: 'table',
          status: PublicShareDashboardWidgetStatus.ok,
          columns: { city: 'String', gmv: 'Int64' },
          rows: [{ city: '上海', gmv: 96000 }],
          row_count: 1,
          position: { w: 8 },
        },
        {
          widget_id: 'w_suppressed',
          title: '小样本部门分布',
          widget_type: 'table',
          status: PublicShareDashboardWidgetStatus.suppressed,
          suppressed: true,
          rows: [],
          row_count: 0,
          position: { w: 12 },
        },
      ],
    }

    server.use(
      http.get('*/api/v1/public/analysis-shares/alpha/shr_dash_token', ({ request }) => {
        seenEmbedQuery = new URL(request.url).searchParams.get('embed')
        return HttpResponse.json(publicDashboard)
      }),
    )

    renderWithQuery(<PublicShareViewerPage tenantCode="alpha" token="shr_dash_token" embed />)

    expect(await screen.findByTestId('public-share-header')).toHaveTextContent('华东销售公开监控大盘')
    expect(screen.getByTestId('public-share-header')).toHaveTextContent('受控嵌入视图')
    expect(seenEmbedQuery).toBe('true')
    expect(screen.getByTestId('public-widget-kpi-w_kpi')).toHaveTextContent('3,420')
    expect(screen.getByTestId('public-dashboard-widget-w_table')).toHaveTextContent('上海')
    expect(screen.getByTestId('public-widget-suppressed-w_suppressed')).toHaveTextContent('已触发小样本保护')
  })

  it('404 失效态、403 权限失效与 429 限流态均展示统一安全中文提示卡片', async () => {
    // 1. 404 NOT_FOUND
    server.use(
      http.get('*/api/v1/public/analysis-shares/alpha/expired_token', () =>
        HttpResponse.json({ code: ErrorCode.NOT_FOUND, message: 'INTERNAL_SECRET_TRACE_404' }, { status: 404 }),
      ),
    )
    const view404 = renderWithQuery(<PublicShareViewerPage tenantCode="alpha" token="expired_token" />)
    const card404 = await screen.findByTestId('public-share-error-card')
    expect(card404).toHaveTextContent('分享链接不存在或已失效')
    expect(card404).not.toHaveTextContent('INTERNAL_SECRET_TRACE_404')
    view404.unmount()

    // 2. 403 PERMISSION_DENIED
    server.use(
      http.get('*/api/v1/public/analysis-shares/alpha/disabled_token', () =>
        HttpResponse.json({ code: ErrorCode.PERMISSION_DENIED, message: 'tenant policy off' }, { status: 403 }),
      ),
    )
    const view403 = renderWithQuery(<PublicShareViewerPage tenantCode="alpha" token="disabled_token" />)
    expect(await screen.findByTestId('public-share-error-card')).toHaveTextContent('当前分享链接暂不可访问')
    view403.unmount()

    // 3. 429 RATE_LIMITED
    server.use(
      http.get('*/api/v1/public/analysis-shares/alpha/throttled_token', () =>
        HttpResponse.json({ code: ErrorCode.RATE_LIMITED, message: 'too many requests' }, { status: 429 }),
      ),
    )
    renderWithQuery(<PublicShareViewerPage tenantCode="alpha" token="throttled_token" />)
    const card429 = await screen.findByTestId('public-share-error-card')
    expect(card429).toHaveTextContent('访问过于频繁')
    expect(within(card429).getByRole('button', { name: /重新加载/ })).toBeVisible()
  })

  it('公开外链接口返回 401 AUTH_TOKEN_EXPIRED / AUTH_REQUIRED 时完全隔离会话运行时（零刷新、零 onAuthRequired）', async () => {
    const { createApiFetch } = await import('@/lib/api-client')
    const getAccessToken = vi.fn(() => 'should-never-be-read')
    const refreshAccessToken = vi.fn()
    const onAuthRequired = vi.fn()
    const onSessionRevoked = vi.fn()
    const onSessionStale = vi.fn()
    const onPasswordChangeRequired = vi.fn()
    const onTenantSelectionRequired = vi.fn()
    const onPermissionDenied = vi.fn()
    const abortController = new AbortController()

    const isolatedFetch = createApiFetch([], {
      getRuntime: () => ({
        getAccessToken,
        getSessionVersion: () => 1,
        getSessionAbortSignal: () => abortController.signal,
        refreshAccessToken,
        onAuthRequired,
        onSessionRevoked,
        onSessionStale,
        onPasswordChangeRequired,
        onTenantSelectionRequired,
        onPermissionDenied,
      }),
    })

    for (const errCode of [ErrorCode.AUTH_TOKEN_EXPIRED, ErrorCode.AUTH_REQUIRED]) {
      server.use(
        http.get('*/api/v1/public/analysis-shares/alpha/shr_isolated_401_token', () =>
          HttpResponse.json({ code: errCode, message: 'unauthorized' }, { status: 401 }),
        ),
      )
      await expect(
        isolatedFetch('/api/v1/public/analysis-shares/alpha/shr_isolated_401_token', { method: 'GET' }),
      ).rejects.toMatchObject({ status: 401, code: errCode })
    }

    expect(getAccessToken).not.toHaveBeenCalled()
    expect(refreshAccessToken).not.toHaveBeenCalled()
    expect(onAuthRequired).not.toHaveBeenCalled()
    expect(onSessionRevoked).not.toHaveBeenCalled()
    expect(onSessionStale).not.toHaveBeenCalled()
  })
})
