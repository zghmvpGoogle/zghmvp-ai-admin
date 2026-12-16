import { cleanup, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { DatasetItem, Plan } from '@/api/generated/model'
import { responseExamples } from '@/api/generated/msw/handlers'
import { ListAnalysisNodeTypes200Response } from '@/api/generated/zod/analysis/analysis.zod'
import { ProposalReceiptRejectedError, type PendingNodeProposal } from '@/features/ai/components/ProposalCard'
import { sessionManager } from '@/lib/session-manager'
import { createWorkspace, type Draft } from './model'
import { NodeEditor } from './NodeEditor'
import { catalogue } from './schema'

const assistantHook = vi.hoisted(() => ({
  target: undefined as
    | {
        kind: string
        apply: (node: Plan['nodes'][number], proposal: string, pending?: PendingNodeProposal) => void
        acknowledged: () => void
        snapshot: () => Draft
      }
    | undefined,
}))

vi.mock('./CodeEditor', () => {
  const MockEditor = ({
    label,
    value,
    onChange,
    readOnly,
  }: {
    label: string
    value: string
    onChange: (next: string) => void
    readOnly?: boolean
  }) => (
    <div>
      <button type="button">复制代码</button>
      <textarea
        aria-label={label}
        value={value}
        readOnly={readOnly}
        onChange={(event) => {
          onChange(event.target.value)
        }}
      />
    </div>
  )
  return {
    CodeEditor: MockEditor,
    SqlEditor: (props: { value: string; onChange: (next: string) => void; readOnly?: boolean }) => (
      <MockEditor label="SQL 代码" {...props} />
    ),
    PythonEditor: (props: { value: string; onChange: (next: string) => void; readOnly?: boolean }) => (
      <MockEditor label="Python 代码" {...props} />
    ),
  }
})

vi.mock('@/features/ai/components/AnalysisChatPanel', () => ({
  NodeAssistant: ({ target }: { target: NonNullable<typeof assistantHook.target> }) => {
    assistantHook.target = target
    return <div data-testid="mock-node-assistant">节点助手已就绪</div>
  },
}))

const specs = catalogue(ListAnalysisNodeTypes200Response.parse(responseExamples.listAnalysisNodeTypes['200']).items)

const dataset: DatasetItem = {
  id: '00000000-0000-4000-8000-000000000301',
  name: '部门指标',
  kind: 'external',
  version: 1,
  can_edit: true,
  columns: { department_name: 'dimension', score: 'measure' },
  filterable: ['department_name', 'score'],
  group_by: ['department_name'],
  person_related: false,
}

afterEach(() => {
  cleanup()
  assistantHook.target = undefined
})

describe('NodeEditor', () => {
  it('普通业务配置不再展示水平/垂直坐标字段，且无改动点击应用不触发 apply 或假脏', async () => {
    const user = userEvent.setup()
    const filterNode = {
      id: 'step_1',
      type: 'filter' as const,
      config_version: 1,
      config: { column: 'department_name', op: 'eq' as const, value: '研发部' },
    }
    const draft: Draft = {
      selected: 'step_1',
      parameters: [],
      plan: {
        schema_version: 2,
        nodes: [{ id: 'root', type: 'dataset', config_version: 1, config: { dataset_id: dataset.id } }, filterNode],
        edges: [{ id: 'e1', source: 'root', source_port: 'output', target: 'step_1', target_port: 'main', ordinal: 0 }],
      },
    }
    const apply = vi.fn()
    const close = vi.fn()

    render(
      <NodeEditor
        specs={specs}
        draft={draft}
        initial={filterNode}
        dataset={dataset}
        datasets={[dataset]}
        schema={{}}
        results={{}}
        close={close}
        apply={apply}
        readOnly={false}
        pending={false}
        issues={[]}
      />,
    )

    expect(screen.queryByLabelText(/水平位置|垂直位置/)).toBeNull()
    await user.click(screen.getByRole('button', { name: '应用' }))
    expect(apply).not.toHaveBeenCalled()
    expect(close).toHaveBeenCalledTimes(1)
  })

  it('AI 填入代码后继续编辑保留提案并仅在点击应用后发送 applied_local，支持补交回执', async () => {
    const user = userEvent.setup()
    const sqlNode = {
      id: 'sql_1',
      type: 'sql' as const,
      config_version: 1,
      config: { sql: 'SELECT 1', code_source: 'user' as const },
    }
    const draft: Draft = {
      selected: 'sql_1',
      parameters: [],
      plan: {
        schema_version: 2,
        nodes: [{ id: 'root', type: 'dataset', config_version: 1, config: { dataset_id: dataset.id } }, sqlNode],
        edges: [{ id: 'e1', source: 'root', source_port: 'output', target: 'sql_1', target_port: 'main', ordinal: 0 }],
      },
    }
    const store = createWorkspace()
    const apply = vi.fn()
    const close = vi.fn()
    const confirm = vi
      .fn<() => Promise<void>>()
      .mockRejectedValueOnce(new Error('网络波动'))
      .mockResolvedValueOnce(undefined)
    const cancel = vi.fn<() => Promise<void>>().mockResolvedValue(undefined)

    render(
      <NodeEditor
        specs={specs}
        draft={draft}
        initial={sqlNode}
        assistant={{
          sessionManager,
          tenant: 'tenant-1',
          editor: {
            store,
            specs,
            dataset,
            datasets: [dataset],
            flush: vi.fn().mockResolvedValue(null),
            blocked: false,
          },
        }}
        dataset={dataset}
        datasets={[dataset]}
        schema={{}}
        results={{}}
        close={close}
        apply={apply}
        readOnly={false}
        pending={false}
        issues={[]}
      />,
    )

    await user.click(screen.getByRole('button', { name: 'AI 起草' }))
    await screen.findByTestId('mock-node-assistant')
    const target = assistantHook.target
    expect(target).toBeDefined()
    if (!target) throw new Error('缺少节点助手目标')

    // 模拟 AI 节点助手填入代码候选
    target.apply(
      {
        ...sqlNode,
        config: { sql: 'SELECT department_name, COUNT(*) FROM input GROUP BY 1', code_source: 'ai_draft' },
      },
      'prop-123',
      { proposalId: 'prop-123', confirm, cancel },
    )

    const editor = await screen.findByRole('textbox', { name: 'SQL 代码' })
    await waitFor(() => {
      expect(editor).toHaveValue('SELECT department_name, COUNT(*) FROM input GROUP BY 1')
    })
    // 填入阶段不得提前发送 applied_local
    expect(confirm).not.toHaveBeenCalled()

    // 用户在 AI 候选基础上继续微调代码，提案回执不应被错误清理
    await user.type(editor, ' LIMIT 10')
    expect(editor).toHaveValue('SELECT department_name, COUNT(*) FROM input GROUP BY 1 LIMIT 10')
    expect(cancel).not.toHaveBeenCalled()

    // 点击应用写入草稿后，首次回执失败保留弹窗并提供「补交回执」
    await user.click(screen.getByRole('button', { name: '应用' }))
    await waitFor(() => {
      expect(apply).toHaveBeenCalledTimes(1)
      expect(confirm).toHaveBeenCalledTimes(1)
    })
    expect(apply.mock.calls[0]?.[1]).toBe('prop-123')
    expect(apply.mock.calls[0]?.[2]).toEqual({ keepOpen: true })
    expect(close).not.toHaveBeenCalled()

    const retryBtn = await screen.findByRole('button', { name: '补交回执' })
    await user.click(retryBtn)
    await waitFor(() => {
      expect(confirm).toHaveBeenCalledTimes(2)
      expect(close).toHaveBeenCalledTimes(1)
    })
    // 补交回执不得重复 apply
    expect(apply).toHaveBeenCalledTimes(1)
  })

  it('AI 填入后用户取消弹窗，触发 cancel 维持审计状态', async () => {
    const user = userEvent.setup()
    const sqlNode = {
      id: 'sql_1',
      type: 'sql' as const,
      config_version: 1,
      config: { sql: 'SELECT 1', code_source: 'user' as const },
    }
    const draft: Draft = {
      selected: 'sql_1',
      parameters: [],
      plan: {
        schema_version: 2,
        nodes: [{ id: 'root', type: 'dataset', config_version: 1, config: { dataset_id: dataset.id } }, sqlNode],
        edges: [{ id: 'e1', source: 'root', source_port: 'output', target: 'sql_1', target_port: 'main', ordinal: 0 }],
      },
    }
    const store = createWorkspace()
    const confirm = vi.fn<() => Promise<void>>().mockResolvedValue(undefined)
    const cancel = vi.fn<() => Promise<void>>().mockResolvedValue(undefined)
    const close = vi.fn()

    render(
      <NodeEditor
        specs={specs}
        draft={draft}
        initial={sqlNode}
        assistant={{
          sessionManager,
          tenant: 'tenant-1',
          editor: {
            store,
            specs,
            dataset,
            datasets: [dataset],
            flush: vi.fn().mockResolvedValue(null),
            blocked: false,
          },
        }}
        dataset={dataset}
        datasets={[dataset]}
        schema={{}}
        results={{}}
        close={close}
        apply={vi.fn()}
        readOnly={false}
        pending={false}
        issues={[]}
      />,
    )

    await user.click(screen.getByRole('button', { name: 'AI 起草' }))
    await screen.findByTestId('mock-node-assistant')
    const target = assistantHook.target
    if (!target) throw new Error('缺少节点助手目标')
    target.apply({ ...sqlNode, config: { sql: 'SELECT * FROM input', code_source: 'ai_draft' } }, 'prop-456', {
      proposalId: 'prop-456',
      confirm,
      cancel,
    })

    await user.click(screen.getByRole('button', { name: '取消' }))
    expect(cancel).toHaveBeenCalledTimes(1)
    expect(confirm).not.toHaveBeenCalled()
    expect(close).toHaveBeenCalledTimes(1)
  })

  it('Q2-09：节点编辑器应用前只读复核失效不写入草稿；回执被拒回滚无后续编辑或保护后来编辑', async () => {
    const user = userEvent.setup()
    const sqlNode = {
      id: 'sql_1',
      type: 'sql' as const,
      config_version: 1,
      config: { sql: 'SELECT 1', code_source: 'user' as const },
    }
    const draft: Draft = {
      selected: 'sql_1',
      parameters: [],
      plan: {
        schema_version: 2,
        nodes: [{ id: 'root', type: 'dataset', config_version: 1, config: { dataset_id: dataset.id } }, sqlNode],
        edges: [{ id: 'e1', source: 'root', source_port: 'output', target: 'sql_1', target_port: 'main', ordinal: 0 }],
      },
    }

    // 1) 应用前 verify() 返回失效 -> 不调用 apply、不发送 applied_local、保留弹窗与用户编辑
    const store1 = createWorkspace()
    store1.setState({ current: draft, draftReady: true })
    const apply1 = vi.fn((next: Draft, proposal?: string) => {
      store1.getState().edit(next, proposal)
    })
    const close1 = vi.fn()
    const verify1 = vi.fn().mockResolvedValue({ valid: false, reason: '模型授权已收回，原提案已失效' })
    const confirm1 = vi.fn<() => Promise<void>>().mockResolvedValue(undefined)
    const cancel1 = vi.fn<() => Promise<void>>().mockResolvedValue(undefined)

    const view1 = render(
      <NodeEditor
        specs={specs}
        draft={draft}
        initial={sqlNode}
        assistant={{
          sessionManager,
          tenant: 'tenant-1',
          editor: {
            store: store1,
            specs,
            dataset,
            datasets: [dataset],
            flush: vi.fn().mockResolvedValue(null),
            blocked: false,
          },
        }}
        dataset={dataset}
        datasets={[dataset]}
        schema={{}}
        results={{}}
        close={close1}
        apply={apply1}
        readOnly={false}
        pending={false}
        issues={[]}
      />,
    )

    await user.click(screen.getByRole('button', { name: 'AI 起草' }))
    await screen.findByTestId('mock-node-assistant')
    assistantHook.target?.apply(
      { ...sqlNode, config: { sql: 'SELECT COUNT(*) FROM input', code_source: 'ai_draft' } },
      'prop-expired',
      { proposalId: 'prop-expired', verify: verify1, confirm: confirm1, cancel: cancel1 },
    )
    await user.click(screen.getByRole('button', { name: '应用' }))
    expect(await screen.findByText('模型授权已收回，原提案已失效')).toBeInTheDocument()
    expect(verify1).toHaveBeenCalledTimes(1)
    expect(apply1).not.toHaveBeenCalled()
    expect(confirm1).not.toHaveBeenCalled()
    expect(close1).not.toHaveBeenCalled()
    view1.unmount()

    // 2) verify 通过并写入草稿后，applied_local 返回 conflict -> 无后续编辑时回滚草稿、不关闭、不显示补交回执
    const store2 = createWorkspace()
    store2.setState({ current: draft, draftReady: true })
    const apply2 = vi.fn((next: Draft, proposal?: string) => {
      store2.getState().edit(next, proposal)
    })
    const close2 = vi.fn()
    const verify2 = vi.fn().mockResolvedValue({ valid: true })
    const confirm2 = vi.fn<() => Promise<void>>().mockRejectedValue(
      new ProposalReceiptRejectedError({
        proposal_id: 'prop-conflict',
        state: 'conflict',
        operation_count: 1,
        stale: true,
        stale_reason: '确认回执被拒：字段策略已收紧',
        candidate: null,
      }),
    )
    const view2 = render(
      <NodeEditor
        specs={specs}
        draft={draft}
        initial={sqlNode}
        assistant={{
          sessionManager,
          tenant: 'tenant-1',
          editor: {
            store: store2,
            specs,
            dataset,
            datasets: [dataset],
            flush: vi.fn().mockResolvedValue(null),
            blocked: false,
          },
        }}
        dataset={dataset}
        datasets={[dataset]}
        schema={{}}
        results={{}}
        close={close2}
        apply={apply2}
        readOnly={false}
        pending={false}
        issues={[]}
      />,
    )
    await user.click(screen.getByRole('button', { name: 'AI 起草' }))
    await screen.findByTestId('mock-node-assistant')
    assistantHook.target?.apply(
      { ...sqlNode, config: { sql: 'SELECT COUNT(*) FROM input', code_source: 'ai_draft' } },
      'prop-conflict',
      { proposalId: 'prop-conflict', verify: verify2, confirm: confirm2, cancel: cancel1 },
    )
    await user.click(screen.getByRole('button', { name: '应用' }))
    expect(await screen.findByText('确认回执被拒：字段策略已收紧')).toBeInTheDocument()
    expect(apply2).toHaveBeenCalledTimes(1)
    expect(confirm2).toHaveBeenCalledTimes(1)
    expect(close2).not.toHaveBeenCalled()
    expect(screen.queryByRole('button', { name: '补交回执' })).toBeNull()
    expect(store2.getState().current).toBe(draft)
    expect(store2.getState().proposalId).toBeUndefined()
    view2.unmount()

    // 3) 首次回执网络失败、随后草稿出现新编辑、再补交回执返回 expired -> 保护后来编辑不被回滚且清除提案确认态
    const store3 = createWorkspace()
    store3.setState({ current: draft, draftReady: true })
    const apply3 = vi.fn((next: Draft, proposal?: string) => {
      store3.getState().edit(next, proposal)
    })
    const close3 = vi.fn()
    const confirm3 = vi
      .fn<() => Promise<void>>()
      .mockRejectedValueOnce(new Error('网络超时'))
      .mockRejectedValueOnce(
        new ProposalReceiptRejectedError({
          proposal_id: 'prop-later',
          state: 'expired',
          operation_count: 1,
          stale: true,
          stale_reason: '提案已超过有效期，请重新生成',
          candidate: null,
        }),
      )
    render(
      <NodeEditor
        specs={specs}
        draft={draft}
        initial={sqlNode}
        assistant={{
          sessionManager,
          tenant: 'tenant-1',
          editor: {
            store: store3,
            specs,
            dataset,
            datasets: [dataset],
            flush: vi.fn().mockResolvedValue(null),
            blocked: false,
          },
        }}
        dataset={dataset}
        datasets={[dataset]}
        schema={{}}
        results={{}}
        close={close3}
        apply={apply3}
        readOnly={false}
        pending={false}
        issues={[]}
      />,
    )
    await user.click(screen.getByRole('button', { name: 'AI 起草' }))
    await screen.findByTestId('mock-node-assistant')
    assistantHook.target?.apply(
      { ...sqlNode, config: { sql: 'SELECT COUNT(*) FROM input', code_source: 'ai_draft' } },
      'prop-later',
      { proposalId: 'prop-later', verify: verify2, confirm: confirm3, cancel: cancel1 },
    )
    await user.click(screen.getByRole('button', { name: '应用' }))
    const retryBtn3 = await screen.findByRole('button', { name: '补交回执' })

    const laterDraft: Draft = {
      ...store3.getState().current,
      plan: {
        ...store3.getState().current.plan,
        nodes: [
          ...store3.getState().current.plan.nodes,
          { id: 'later_node', type: 'output', config_version: 1, config: { display: 'table' } },
        ],
      },
    }
    store3.getState().edit(laterDraft)

    await user.click(retryBtn3)
    expect(await screen.findByText('提案已超过有效期，请重新生成')).toBeInTheDocument()
    expect(close3).not.toHaveBeenCalled()
    expect(store3.getState().current.plan.nodes.some((n) => n.id === 'later_node')).toBe(true)
    expect(store3.getState().proposalId).toBeUndefined()
  })

  it('Q2-09：节点编辑器异步 inspect 迟到返回时，若期间发生草稿修改、弹窗关闭或提案替换，严禁覆盖后来编辑', async () => {
    const user = userEvent.setup()
    const sqlNode = {
      id: 'sql_1',
      type: 'sql' as const,
      config_version: 1,
      config: { sql: 'SELECT 1', code_source: 'user' as const },
    }
    const draft: Draft = {
      selected: 'sql_1',
      parameters: [],
      plan: {
        schema_version: 2,
        nodes: [{ id: 'root', type: 'dataset', config_version: 1, config: { dataset_id: dataset.id } }, sqlNode],
        edges: [{ id: 'e1', source: 'root', source_port: 'output', target: 'sql_1', target_port: 'main', ordinal: 0 }],
      },
    }

    // 反例 A：verify 异步在途期间画布草稿被其他操作修改 -> 迟到 valid: true 不得 apply 或发送 applied_local
    const storeA = createWorkspace()
    storeA.setState({ current: draft, draftReady: true })
    const applyA = vi.fn((next: Draft, proposal?: string) => {
      storeA.getState().edit(next, proposal)
    })
    const confirmA = vi.fn<() => Promise<void>>().mockResolvedValue(undefined)
    const cancelA = vi.fn<() => Promise<void>>().mockResolvedValue(undefined)
    let resolveVerifyA!: (val: { valid: boolean; reason?: string }) => void
    const verifyA = vi.fn(
      () =>
        new Promise<{ valid: boolean; reason?: string }>((resolve) => {
          resolveVerifyA = resolve
        }),
    )

    const viewA = render(
      <NodeEditor
        specs={specs}
        draft={draft}
        initial={sqlNode}
        assistant={{
          sessionManager,
          tenant: 'tenant-1',
          editor: {
            store: storeA,
            specs,
            dataset,
            datasets: [dataset],
            flush: vi.fn().mockResolvedValue(null),
            blocked: false,
          },
        }}
        dataset={dataset}
        datasets={[dataset]}
        schema={{}}
        results={{}}
        close={vi.fn()}
        apply={applyA}
        readOnly={false}
        pending={false}
        issues={[]}
      />,
    )
    await user.click(screen.getByRole('button', { name: 'AI 起草' }))
    await screen.findByTestId('mock-node-assistant')
    assistantHook.target?.apply(
      { ...sqlNode, config: { sql: 'SELECT COUNT(*) FROM input', code_source: 'ai_draft' } },
      'prop-race-a',
      { proposalId: 'prop-race-a', verify: verifyA, confirm: confirmA, cancel: cancelA },
    )
    await user.click(screen.getByRole('button', { name: '应用' }))
    await waitFor(() => {
      expect(verifyA).toHaveBeenCalledTimes(1)
    })

    // 模拟等待期间画布发生新编辑
    const concurrentDraft: Draft = {
      ...draft,
      plan: {
        ...draft.plan,
        nodes: [
          ...draft.plan.nodes,
          { id: 'concurrent_out', type: 'output', config_version: 1, config: { display: 'table' } },
        ],
      },
    }
    storeA.getState().edit(concurrentDraft)
    resolveVerifyA({ valid: true })

    expect(await screen.findByText(/等待核验期间画布草稿已发生新编辑/)).toBeInTheDocument()
    expect(applyA).not.toHaveBeenCalled()
    expect(confirmA).not.toHaveBeenCalled()
    expect(storeA.getState().current.plan.nodes.some((n) => n.id === 'concurrent_out')).toBe(true)
    viewA.unmount()

    // 反例 B：verify 异步在途期间用户关闭弹窗/卸载 -> 迟到 valid: true 严禁写入草稿或发送回执
    const storeB = createWorkspace()
    storeB.setState({ current: draft, draftReady: true })
    const applyB = vi.fn()
    const confirmB = vi.fn<() => Promise<void>>().mockResolvedValue(undefined)
    let resolveVerifyB!: (val: { valid: boolean; reason?: string }) => void
    let capturedSignalB: AbortSignal | undefined
    const verifyB = vi.fn(
      (signal?: AbortSignal) =>
        new Promise<{ valid: boolean; reason?: string }>((resolve) => {
          capturedSignalB = signal
          resolveVerifyB = resolve
        }),
    )
    const viewB = render(
      <NodeEditor
        specs={specs}
        draft={draft}
        initial={sqlNode}
        assistant={{
          sessionManager,
          tenant: 'tenant-1',
          editor: {
            store: storeB,
            specs,
            dataset,
            datasets: [dataset],
            flush: vi.fn().mockResolvedValue(null),
            blocked: false,
          },
        }}
        dataset={dataset}
        datasets={[dataset]}
        schema={{}}
        results={{}}
        close={vi.fn()}
        apply={applyB}
        readOnly={false}
        pending={false}
        issues={[]}
      />,
    )
    await user.click(screen.getByRole('button', { name: 'AI 起草' }))
    await screen.findByTestId('mock-node-assistant')
    assistantHook.target?.apply({ ...sqlNode, config: { sql: 'SELECT 2', code_source: 'ai_draft' } }, 'prop-race-b', {
      proposalId: 'prop-race-b',
      verify: verifyB,
      confirm: confirmB,
      cancel: cancelA,
    })
    await user.click(screen.getByRole('button', { name: '应用' }))
    await waitFor(() => {
      expect(verifyB).toHaveBeenCalledTimes(1)
    })
    viewB.unmount()
    expect(capturedSignalB?.aborted).toBe(true)
    resolveVerifyB({ valid: true })
    await Promise.resolve()
    expect(applyB).not.toHaveBeenCalled()
    expect(confirmB).not.toHaveBeenCalled()

    // 反例 C：verify 异步在途期间待确认提案被新提案替换 -> 旧提案迟到 valid: true 严禁触发写入
    const storeC = createWorkspace()
    storeC.setState({ current: draft, draftReady: true })
    const applyC = vi.fn()
    const confirmOld = vi.fn<() => Promise<void>>().mockResolvedValue(undefined)
    const confirmNew = vi.fn<() => Promise<void>>().mockResolvedValue(undefined)
    let resolveVerifyOld!: (val: { valid: boolean; reason?: string }) => void
    const verifyOld = vi.fn(
      () =>
        new Promise<{ valid: boolean; reason?: string }>((resolve) => {
          resolveVerifyOld = resolve
        }),
    )
    render(
      <NodeEditor
        specs={specs}
        draft={draft}
        initial={sqlNode}
        assistant={{
          sessionManager,
          tenant: 'tenant-1',
          editor: {
            store: storeC,
            specs,
            dataset,
            datasets: [dataset],
            flush: vi.fn().mockResolvedValue(null),
            blocked: false,
          },
        }}
        dataset={dataset}
        datasets={[dataset]}
        schema={{}}
        results={{}}
        close={vi.fn()}
        apply={applyC}
        readOnly={false}
        pending={false}
        issues={[]}
      />,
    )
    await user.click(screen.getByRole('button', { name: 'AI 起草' }))
    await screen.findByTestId('mock-node-assistant')
    assistantHook.target?.apply({ ...sqlNode, config: { sql: 'SELECT 3', code_source: 'ai_draft' } }, 'prop-old', {
      proposalId: 'prop-old',
      verify: verifyOld,
      confirm: confirmOld,
      cancel: cancelA,
    })
    await user.click(screen.getByRole('button', { name: '应用' }))
    await waitFor(() => {
      expect(verifyOld).toHaveBeenCalledTimes(1)
    })
    assistantHook.target?.apply({ ...sqlNode, config: { sql: 'SELECT 4', code_source: 'ai_draft' } }, 'prop-new', {
      proposalId: 'prop-new',
      confirm: confirmNew,
      cancel: cancelA,
    })
    resolveVerifyOld({ valid: true })
    await Promise.resolve()
    expect(applyC).not.toHaveBeenCalled()
    expect(confirmOld).not.toHaveBeenCalled()
  })
})
