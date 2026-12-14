import { cleanup, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { DatasetItem, Plan } from '@/api/generated/model'
import { responseExamples } from '@/api/generated/msw/handlers'
import { ListAnalysisNodeTypes200Response } from '@/api/generated/zod/analysis/analysis.zod'
import { sessionManager } from '@/lib/session-manager'
import { createWorkspace, type Draft } from './model'
import { NodeEditor } from './NodeEditor'
import { catalogue } from './schema'

const assistantHook = vi.hoisted(() => ({
  target: undefined as
    | {
        kind: string
        apply: (
          node: Plan['nodes'][number],
          proposal: string,
          pending?: { proposalId: string; confirm: () => Promise<void>; cancel: () => Promise<void> },
        ) => void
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
})
