/**
 * Q2-10（#385）前端单测：
 * 1. CalculationEvidenceDetail 展开明细、锁定/未锁定规则版本、小样本抑制、正式画布摘要防误定位；
 * 2. 自主探索工作副本预览节点定位门禁：绑定预览任务 ID、步骤未撤销状态与节点上游子图签名，
 *    阻断跨任务同名节点、撤销重做后同名节点与上游改动节点误定位；
 * 3. EpistemicFindingCard 反例 3：未执行发现绝不展示计算证据；
 * 4. ModelAccessRecordsModal 主用/备切/调用前零外发拦截区分、成员与审核员视角隔离、
 *    重开与切换身份绝不闪现未复核缓存（含统计与审核视角）、403/404 时完全隐藏旧数据。
 */

import { QueryClientProvider } from '@tanstack/react-query'
import { cleanup, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'
import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from 'vitest'

import type {
  AutonomousFindingItem,
  CalculationEvidenceRef,
  ModelAccessRecordItem,
  ModelAccessRecordListResponse,
} from '@/api/generated/model'
import { handlers } from '@/api/generated/msw/handlers'
import { createAppQueryClient } from '@/lib/query-client'
import { EpistemicFindingCard } from './AutonomousExploreDrawer'
import {
  CalculationEvidenceDetail,
  computeNodeSubgraphSignature,
  evaluateEvidenceLocateGuard,
} from './CalculationEvidenceDetail'
import { ModelAccessRecordsModal } from './ModelAccessRecordsModal'
import { NodeEvidencePanel } from './NodeEvidencePanel'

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

const DIGEST_A = 'a'.repeat(64)
const DIGEST_B = 'b'.repeat(64)
const RUN_ID_1 = '11111111-1111-4111-8111-111111111111'
const RULE_LOCKED_ID = '22222222-2222-4222-8222-222222222222'
const RULE_UNLOCKED_ID = '33333333-3333-4333-8333-333333333333'
const CANVAS_ID_1 = '44444444-4444-4444-8444-444444444444'
const CONV_ID_1 = '55555555-5555-4555-8555-555555555555'
const EMP_ID_A = '66666666-6666-4666-8666-666666666666'
const MODEL_ID_1 = '77777777-7777-4777-8777-777777777777'

function makeSampleEvidence(overrides: Partial<CalculationEvidenceRef> = {}): CalculationEvidenceRef {
  return {
    run_id: RUN_ID_1,
    node_id: 'agg_1',
    port: 'output',
    node_type: 'aggregate',
    canvas_version: 1,
    plan_digest: DIGEST_A,
    source_versions: [
      {
        source_id: 'dataset:aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa',
        name: '市场采价主表',
        kind: 'external',
        version: 3,
        input_version: 2,
        snapshot_reproducible: false,
      },
    ],
    rule_versions: {
      [RULE_LOCKED_ID]: [1, 2],
      [RULE_UNLOCKED_ID]: [null],
    },
    caliber_summary: ['[flt_1] 筛选条件：region = 华东区', '[agg_1] 聚合口径：avg_price = avg(price)'],
    numerator: '价格总和',
    denominator: '去重门店数',
    unit: '元',
    scope_kind: 'full',
    sample_limitation: null,
    suppressed: false,
    small_groups: 0,
    suppression_notice: null,
    ...overrides,
  }
}

function makeWorkingPlan(regionValue: string, extraDownstream = false) {
  const nodes: Array<Record<string, unknown>> = [
    { id: 'src_1', type: 'dataset', config_version: 1, config: { dataset_id: 'ds-1' } },
    {
      id: 'flt_s1',
      type: 'filter',
      config_version: 1,
      config: { column: 'region', op: 'eq', value: regionValue },
    },
    {
      id: 'auto_agg_s1',
      type: 'aggregate',
      config_version: 1,
      config: { groups: ['brand'], measures: [{ op: 'avg', column: 'price', alias: 'avg_price' }] },
    },
  ]
  const edges: Array<Record<string, unknown>> = [
    { id: 'e1', source: 'src_1', source_port: 'output', target: 'flt_s1', target_port: 'main', ordinal: 0 },
    { id: 'e2', source: 'flt_s1', source_port: 'output', target: 'auto_agg_s1', target_port: 'main', ordinal: 0 },
  ]
  if (extraDownstream) {
    nodes.push({ id: 'auto_out_s2', type: 'output', config_version: 1, config: {} })
    edges.push({
      id: 'e3',
      source: 'auto_agg_s1',
      source_port: 'output',
      target: 'auto_out_s2',
      target_port: 'main',
      ordinal: 0,
    })
  }
  return { schema_version: 2, nodes, edges }
}

function makeRecordItem(overrides: Partial<ModelAccessRecordItem> = {}): ModelAccessRecordItem {
  return {
    id: 101,
    run_id: RUN_ID_1,
    scene: 'analysis_chat',
    access_scope: 'analysis_chat',
    canvas_id: CANVAS_ID_1,
    task_id: null,
    conversation_id: CONV_ID_1,
    employee_id: EMP_ID_A,
    attempt: 'primary',
    request_no: 1,
    provider_code: 'deepseek',
    model_id: MODEL_ID_1,
    model_name: 'deepseek-chat',
    key_source: 'platform_shared',
    effective_model_access_level: 'summary',
    source_ids: ['dataset:aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'],
    payload_bytes: 512,
    catalog_count: 1,
    group_count: 4,
    sample_row_count: 0,
    input_tokens: 220,
    output_tokens: 80,
    cost_cny: '0.001200',
    latency_ms: 145,
    dispatched_to_provider: true,
    outcome: 'ok',
    recheck_result: 'passed',
    denied_reason: null,
    created_at: '2026-12-17T01:00:00Z',
    ...overrides,
  }
}

describe('CalculationEvidenceDetail 与防误定位门禁', () => {
  it('正式画布摘要一致且无脏草稿时允许定位节点并完整展开来源、规则版本与口径链', async () => {
    const user = userEvent.setup()
    const onLocate = vi.fn()
    const evidence = makeSampleEvidence({
      suppressed: true,
      small_groups: 1,
      suppression_notice: '已触发小样本保护（1 组人数不足阈值），已隐去涉人明细与受保护分组数值。',
    })

    render(
      <CalculationEvidenceDetail
        evidence={evidence}
        onLocateNode={onLocate}
        canvasNodeIds={new Set(['src_1', 'agg_1'])}
        currentPlanDigest={DIGEST_A}
        savedCanvasVersion={1}
        isDraftDirty={false}
      />,
    )

    const locateBtn = screen.getByTestId('calc-evidence-locate-btn')
    expect(locateBtn).toBeEnabled()
    await user.click(locateBtn)
    expect(onLocate).toHaveBeenCalledWith('agg_1')

    expect(screen.getByTestId('calc-evidence-suppressed')).toBeInTheDocument()
    expect(screen.getByTestId('calc-evidence-suppression-notice')).toHaveTextContent('小样本保护')

    await user.click(screen.getByTestId('calc-evidence-toggle-btn'))
    const details = screen.getByTestId('calc-evidence-details')
    expect(details).toHaveTextContent('市场采价主表')
    expect(details).toHaveTextContent('v2')
    expect(details).toHaveTextContent('未锁定')
    expect(details).toHaveTextContent('分子：价格总和')
    expect(details).toHaveTextContent('分母：去重门店数')
    expect(details).toHaveTextContent('筛选条件：region = 华东区')
    expect(details).toHaveTextContent(DIGEST_A)
  })

  it('正式画布存在同名草稿节点但草稿已修改或摘要变更时严格禁止误定位并提示原因', async () => {
    const user = userEvent.setup()
    const onLocate = vi.fn()
    const evidence = makeSampleEvidence()

    const { rerender } = render(
      <CalculationEvidenceDetail
        evidence={evidence}
        onLocateNode={onLocate}
        canvasNodeIds={new Set(['agg_1'])}
        currentPlanDigest={DIGEST_A}
        savedCanvasVersion={1}
        isDraftDirty={true}
      />,
    )

    expect(screen.getByTestId('calc-evidence-locate-btn')).toBeDisabled()
    expect(screen.getByTestId('calc-evidence-locate-warning')).toHaveTextContent('未保存修改')
    await user.click(screen.getByTestId('calc-evidence-locate-btn'))
    expect(onLocate).not.toHaveBeenCalled()

    // 正式画布升级/改写后同名节点 agg_1 摘要变化 -> 禁止误定位
    rerender(
      <CalculationEvidenceDetail
        evidence={evidence}
        onLocateNode={onLocate}
        canvasNodeIds={new Set(['agg_1'])}
        currentPlanDigest={DIGEST_B}
        savedCanvasVersion={1}
        isDraftDirty={false}
      />,
    )
    expect(screen.getByTestId('calc-evidence-locate-btn')).toBeDisabled()
    expect(screen.getByTestId('calc-evidence-locate-warning')).toHaveTextContent('结构摘要与证据摘要')
  })

  it('工作副本预览门禁：同任务追加下游节点时允许定位，跨任务同名节点与撤销重做改写上游时严格拦截', () => {
    const step1Plan = makeWorkingPlan('华东区', false)
    const step2PlanSameUpstream = makeWorkingPlan('华东区', true)
    const redoPlanDifferentUpstream = makeWorkingPlan('华南区', false)

    const sigStep1 = computeNodeSubgraphSignature(step1Plan, 'auto_agg_s1')
    const sigStep2Same = computeNodeSubgraphSignature(step2PlanSameUpstream, 'auto_agg_s1')
    const sigRedoDiff = computeNodeSubgraphSignature(redoPlanDifferentUpstream, 'auto_agg_s1')

    expect(sigStep1).not.toBeNull()
    expect(sigStep1).toBe(sigStep2Same)
    expect(sigStep1).not.toBe(sigRedoDiff)

    const evidence = makeSampleEvidence({ node_id: 'auto_agg_s1', canvas_version: 1 })
    const previewNodeIds = new Set(['src_1', 'flt_s1', 'auto_agg_s1', 'auto_out_s2'])

    // 1. 同任务、步骤已完成、节点与上游输入子图一致（即使后续追加了下游节点）-> 允许定位
    const ok = evaluateEvidenceLocateGuard({
      evidence,
      isWorkingPlanPreview: true,
      previewTaskId: 'task-A',
      evidenceTaskId: 'task-A',
      evidenceStepStatus: 'completed',
      expectedNodeSubgraphSig: sigStep1,
      previewNodeSubgraphSig: sigStep2Same,
      workingPlanNodeIds: previewNodeIds,
      workingPlanBaseVersion: 1,
    })
    expect(ok.allowed).toBe(true)

    // 2. 同一画布切换到不同任务 task-B（即使 task-B 也有同名节点 auto_agg_s1 且基线版本同为 v1）-> 必须拦截
    const diffTask = evaluateEvidenceLocateGuard({
      evidence,
      isWorkingPlanPreview: true,
      previewTaskId: 'task-B',
      evidenceTaskId: 'task-A',
      evidenceStepStatus: 'completed',
      expectedNodeSubgraphSig: sigStep1,
      previewNodeSubgraphSig: sigStep1,
      workingPlanNodeIds: previewNodeIds,
      workingPlanBaseVersion: 1,
    })
    expect(diffTask.allowed).toBe(false)
    if (!diffTask.allowed) expect(diffTask.reason).toBe('task_mismatch')

    // 3. 原步骤已撤销（step_status = 'undone'），随后重做生成了同名 auto_agg_s1 -> 必须拦截
    const undone = evaluateEvidenceLocateGuard({
      evidence,
      isWorkingPlanPreview: true,
      previewTaskId: 'task-A',
      evidenceTaskId: 'task-A',
      evidenceStepStatus: 'undone',
      expectedNodeSubgraphSig: sigStep1,
      previewNodeSubgraphSig: sigStep1,
      workingPlanNodeIds: previewNodeIds,
      workingPlanBaseVersion: 1,
    })
    expect(undone.allowed).toBe(false)
    if (!undone.allowed) expect(undone.reason).toBe('step_undone')

    // 4. 同一任务分支撤销重做后同名 auto_agg_s1 的上游筛选从华东区变为华南区 -> 必须拦截
    const changedSubgraph = evaluateEvidenceLocateGuard({
      evidence,
      isWorkingPlanPreview: true,
      previewTaskId: 'task-A',
      evidenceTaskId: 'task-A',
      evidenceStepStatus: 'completed',
      expectedNodeSubgraphSig: sigStep1,
      previewNodeSubgraphSig: sigRedoDiff,
      workingPlanNodeIds: previewNodeIds,
      workingPlanBaseVersion: 1,
    })
    expect(changedSubgraph.allowed).toBe(false)
    if (!changedSubgraph.allowed) expect(changedSubgraph.reason).toBe('digest_mismatch')
  })
})

describe('EpistemicFindingCard 与 NodeEvidencePanel 扩展', () => {
  it('反例 3：未执行验证的假设/建议绝不展示计算证据，仅已执行验证发现渲染可追溯计算证据', () => {
    const fakeEvidence = makeSampleEvidence({ node_id: 'auto_agg_s1' })
    const unexecutedHypothesis: AutonomousFindingItem = {
      category: 'hypothesis',
      title: '待验证促销假设',
      detail: '尚未拉取促销表验证。',
      confidence: 'low',
      execution_verified: false,
      calculation_evidence: fakeEvidence,
    }
    const verifiedStat: AutonomousFindingItem = {
      category: 'statistical_finding',
      title: '华东区均价统计',
      detail: '华东区均价 20 元。',
      evidence_node_id: 'auto_agg_s1',
      evidence_run_id: RUN_ID_1,
      confidence: 'high',
      execution_verified: true,
      calculation_evidence: fakeEvidence,
    }

    render(
      <div>
        <EpistemicFindingCard finding={unexecutedHypothesis} index={0} />
        <EpistemicFindingCard finding={verifiedStat} index={1} />
      </div>,
    )

    expect(screen.queryByTestId('finding-calc-evidence-0-box')).not.toBeInTheDocument()
    expect(screen.getByTestId('finding-calc-evidence-1-box')).toBeInTheDocument()
  })

  it('NodeEvidencePanel 展示锁定规则版本、未锁定标注以及计划摘要指纹', () => {
    render(
      <NodeEvidencePanel
        evidence={{
          run_id: RUN_ID_1,
          node_id: 'agg_1',
          node_type: 'aggregate',
          execution_mode: 'full',
          is_sample: false,
          output_row_count: 2,
          canvas_version: 3,
          plan_digest: DIGEST_A,
          rule_versions: { [RULE_LOCKED_ID]: [1, 2], [RULE_UNLOCKED_ID]: [null] },
        }}
      />,
    )

    const rulesBox = screen.getByTestId('node-evidence-rule-versions')
    expect(rulesBox).toHaveTextContent('v1 / v2')
    expect(rulesBox).toHaveTextContent('未锁定')
    expect(screen.getByText(new RegExp(`画布 v3 · 摘要 ${DIGEST_A.slice(0, 12)}`))).toBeInTheDocument()
  })
})

describe('ModelAccessRecordsModal 身份隔离、重开刷新与 403/404 清理', () => {
  it('区分主用成功、主备切换与调用前零外发拦截，并按 can_audit_tenant 控制全租户审阅按钮', async () => {
    const payload: ModelAccessRecordListResponse = {
      total: 3,
      page: 1,
      page_size: 20,
      can_audit_tenant: false,
      items: [
        makeRecordItem({ id: 1, attempt: 'primary', dispatched_to_provider: true, outcome: 'ok' }),
        makeRecordItem({
          id: 2,
          attempt: 'fallback',
          provider_code: 'dashscope_cn',
          model_name: 'qwen-plus',
          dispatched_to_provider: true,
          outcome: 'ok',
        }),
        makeRecordItem({
          id: 3,
          attempt: 'preflight',
          dispatched_to_provider: false,
          outcome: 'blocked',
          recheck_result: 'denied_tier',
          denied_reason: 'tenant_tier_not_allowed',
          effective_model_access_level: 'none',
          model_name: null,
          payload_bytes: 0,
          group_count: 0,
          sample_row_count: 0,
          input_tokens: 0,
          output_tokens: 0,
          cost_cny: '0.000000',
        }),
      ],
    }

    server.use(http.get('*/api/v1/tenant/analysis/model-access-records', () => HttpResponse.json(payload)))

    const qc = createAppQueryClient()
    render(
      <QueryClientProvider client={qc}>
        <ModelAccessRecordsModal
          isOpen
          tenant="tenant-a"
          actorKey="acc-1:emp-1:1"
          canvasId={CANVAS_ID_1}
          canvasName="市场采价画布"
          onClose={() => undefined}
        />
      </QueryClientProvider>,
    )

    await waitFor(() => {
      expect(screen.getByTestId('records-list')).toBeInTheDocument()
    })
    expect(screen.getByTestId('record-dispatched-ok-1')).toHaveTextContent('已外发成功')
    expect(screen.getByTestId('record-fallback-badge-2')).toHaveTextContent('备选切换')
    expect(screen.getByTestId('record-blocked-badge-3')).toHaveTextContent('调用前拦截（零外发）')
    expect(screen.getByTestId('model-access-record-3')).toHaveTextContent('tenant_tier_not_allowed')
    expect(screen.getByTestId('records-summary-strip')).toHaveTextContent('共 3 条受权记录')
    expect(screen.queryByTestId('records-scope-tenant')).not.toBeInTheDocument()
  })

  it('重开弹窗或被撤权返回 403 时不闪现上次未复核缓存（含统计与审核视角）并完全隐藏旧数据', async () => {
    let callCount = 0
    const gate: { release: (() => void) | null } = { release: null }

    server.use(
      http.get('*/api/v1/tenant/analysis/model-access-records', async () => {
        callCount += 1
        if (callCount === 1) {
          return HttpResponse.json<ModelAccessRecordListResponse>({
            total: 2,
            page: 1,
            page_size: 20,
            can_audit_tenant: true,
            items: [
              makeRecordItem({ id: 21, input_tokens: 500, output_tokens: 100 }),
              makeRecordItem({ id: 22, input_tokens: 300, output_tokens: 50 }),
            ],
          })
        }
        await new Promise<void>((resolve) => {
          gate.release = resolve
        })
        return HttpResponse.json(
          { code: 'PERMISSION_DENIED', message: '已撤销查看权限', detail: null },
          { status: 403 },
        )
      }),
    )

    const qc = createAppQueryClient()
    const { rerender } = render(
      <QueryClientProvider client={qc}>
        <ModelAccessRecordsModal
          isOpen
          tenant="tenant-a"
          actorKey="acc-auditor:emp-auditor:1"
          canvasId={CANVAS_ID_1}
          onClose={() => undefined}
        />
      </QueryClientProvider>,
    )

    await waitFor(() => {
      expect(screen.getByTestId('records-total-count')).toHaveTextContent('共 2 条受权记录')
    })
    expect(screen.getByTestId('records-scope-tenant')).toBeInTheDocument()
    expect(screen.getByTestId('model-access-record-21')).toBeInTheDocument()

    // 关闭弹窗，随后模拟权限被收回后重新打开
    rerender(
      <QueryClientProvider client={qc}>
        <ModelAccessRecordsModal
          isOpen={false}
          tenant="tenant-a"
          actorKey="acc-auditor:emp-auditor:1"
          canvasId={CANVAS_ID_1}
          onClose={() => undefined}
        />
      </QueryClientProvider>,
    )
    rerender(
      <QueryClientProvider client={qc}>
        <ModelAccessRecordsModal
          isOpen
          tenant="tenant-a"
          actorKey="acc-auditor:emp-auditor:1"
          canvasId={CANVAS_ID_1}
          onClose={() => undefined}
        />
      </QueryClientProvider>,
    )

    // 重开后在后端 403 响应返回前：必须处于核验加载态，绝不闪现旧列表、旧统计或旧审核视角开关！
    await waitFor(() => {
      expect(screen.getByTestId('records-loading-state')).toBeInTheDocument()
    })
    expect(screen.queryByTestId('records-summary-strip')).not.toBeInTheDocument()
    expect(screen.queryByTestId('records-list')).not.toBeInTheDocument()
    expect(screen.queryByTestId('records-scope-tenant')).not.toBeInTheDocument()

    // 放行 403 响应 -> 展示明确拒绝提示，所有旧数据与统计保持彻底隐藏
    gate.release?.()
    await waitFor(() => {
      expect(screen.getByTestId('records-error-alert')).toHaveTextContent('无权查看')
    })
    expect(screen.queryByTestId('records-summary-strip')).not.toBeInTheDocument()
    expect(screen.queryByTestId('records-list')).not.toBeInTheDocument()
    expect(screen.queryByTestId('records-scope-tenant')).not.toBeInTheDocument()
    expect(callCount).toBe(2)
  })

  it('切换用户身份时强制隔离查询缓存，绝不向新身份泄露前一位用户的记录或统计', async () => {
    const gateB: { release: (() => void) | null } = { release: null }
    let requests = 0

    server.use(
      http.get('*/api/v1/tenant/analysis/model-access-records', async () => {
        requests += 1
        if (requests === 1) {
          return HttpResponse.json<ModelAccessRecordListResponse>({
            total: 1,
            page: 1,
            page_size: 20,
            can_audit_tenant: true,
            items: [makeRecordItem({ id: 901, employee_id: EMP_ID_A, input_tokens: 999 })],
          })
        }
        await new Promise<void>((resolve) => {
          gateB.release = resolve
        })
        return HttpResponse.json(
          { code: 'NOT_FOUND', message: '目标画布不存在或无权访问', detail: null },
          { status: 404 },
        )
      }),
    )

    const qc = createAppQueryClient()
    const { rerender } = render(
      <QueryClientProvider client={qc}>
        <ModelAccessRecordsModal
          isOpen
          tenant="tenant-a"
          actorKey="acc-a:emp-a:1"
          canvasId={CANVAS_ID_1}
          onClose={() => undefined}
        />
      </QueryClientProvider>,
    )

    await waitFor(() => {
      expect(screen.getByTestId('model-access-record-901')).toBeInTheDocument()
    })
    expect(screen.getByTestId('records-summary-strip')).toHaveTextContent('共 1 条受权记录')

    // 切换为同一租户下的普通成员 B（无权访问 canvas-1）
    rerender(
      <QueryClientProvider client={qc}>
        <ModelAccessRecordsModal
          isOpen
          tenant="tenant-a"
          actorKey="acc-b:emp-b:2"
          canvasId={CANVAS_ID_1}
          onClose={() => undefined}
        />
      </QueryClientProvider>,
    )

    // 切身份瞬间必须立即清空 A 的记录、统计与审核开关，不得闪现未复核缓存
    await waitFor(() => {
      expect(screen.getByTestId('records-loading-state')).toBeInTheDocument()
    })
    expect(screen.queryByTestId('model-access-record-901')).not.toBeInTheDocument()
    expect(screen.queryByTestId('records-summary-strip')).not.toBeInTheDocument()
    expect(screen.queryByTestId('records-scope-tenant')).not.toBeInTheDocument()

    gateB.release?.()
    await waitFor(() => {
      expect(screen.getByTestId('records-error-alert')).toHaveTextContent('不存在')
    })
    expect(screen.queryByTestId('model-access-record-901')).not.toBeInTheDocument()
    expect(screen.queryByTestId('records-summary-strip')).not.toBeInTheDocument()
    expect(requests).toBe(2)
  })
})
