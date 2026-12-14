import { act, cleanup, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { PythonEditor, SqlEditor } from './CodeEditor'

interface MockMonacoInstance {
  getValue: () => string
  setValue: (next: string) => void
  getPosition: () => { lineNumber: number; column: number }
  setPosition: (pos: { lineNumber: number; column: number }) => void
  updateOptions: (opts: { readOnly?: boolean }) => void
  onDidChangeModelContent: (listener: () => void) => { dispose: () => void }
  dispose: () => void
  simulateUserEdit: (next: string) => void
}

const monacoState = vi.hoisted(() => {
  const instances: MockMonacoInstance[] = []
  let deferredResolve: (() => void) | null = null
  const defineTheme = vi.fn()
  const setTheme = vi.fn()
  const create = vi.fn(
    (_host: HTMLElement, options: { value: string; language: string; readOnly?: boolean }): MockMonacoInstance => {
      let currentValue = options.value
      let position = { lineNumber: 1, column: 1 }
      const listeners = new Set<() => void>()
      const instance: MockMonacoInstance = {
        getValue: () => currentValue,
        setValue: vi.fn((next: string) => {
          currentValue = next
          for (const listener of listeners) listener()
        }),
        getPosition: vi.fn(() => position),
        setPosition: vi.fn((pos: { lineNumber: number; column: number }) => {
          position = pos
        }),
        updateOptions: vi.fn(),
        onDidChangeModelContent: (listener) => {
          listeners.add(listener)
          return {
            dispose: () => {
              listeners.delete(listener)
            },
          }
        },
        dispose: vi.fn(),
        simulateUserEdit: (next: string) => {
          currentValue = next
          for (const listener of listeners) listener()
        },
      }
      instances.push(instance)
      return instance
    },
  )
  return {
    instances,
    defineTheme,
    setTheme,
    create,
    deferNextLoad: () =>
      new Promise<void>((resolve) => {
        deferredResolve = resolve
      }),
    flushLoad: () => {
      deferredResolve?.()
      deferredResolve = null
    },
    getDeferred: () => deferredResolve,
  }
})

vi.mock('monaco-editor/nls/lang/zh-cn', () => ({}))
vi.mock('monaco-editor/languages/definitions/sql/register', () => ({}))
vi.mock('monaco-editor/languages/definitions/python/register', () => ({}))
vi.mock('monaco-editor/editor/editor.worker?worker', () => ({
  default: function MockWorker() {
    return {}
  },
}))
vi.mock('monaco-editor/editor', () => ({
  editor: {
    create: monacoState.create,
    defineTheme: monacoState.defineTheme,
    setTheme: monacoState.setTheme,
  },
}))

beforeEach(() => {
  monacoState.instances.length = 0
  monacoState.create.mockClear()
  monacoState.defineTheme.mockClear()
  monacoState.setTheme.mockClear()
})

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

describe('CodeEditor Monaco 同步与只读复制', () => {
  it('AI 外部填入代码后编辑器立即同步新值且不触发回环，用户继续编辑保留新值', async () => {
    const onChange = vi.fn()
    const onReady = vi.fn()
    const { rerender } = render(<SqlEditor value="SELECT 1" onChange={onChange} onReady={onReady} />)

    await waitFor(() => {
      expect(onReady).toHaveBeenCalledTimes(1)
    })
    const instance = monacoState.instances[0]
    if (!instance) throw new Error('Monaco 实例未创建')
    expect(instance.getValue()).toBe('SELECT 1')

    // 模拟 AI 填入新代码
    rerender(
      <SqlEditor
        value="SELECT department_name, count(*) FROM dataset GROUP BY 1"
        onChange={onChange}
        onReady={onReady}
      />,
    )
    expect(instance.setValue).toHaveBeenCalledWith('SELECT department_name, count(*) FROM dataset GROUP BY 1')
    expect(instance.getValue()).toBe('SELECT department_name, count(*) FROM dataset GROUP BY 1')
    // 外部同步不得触发内部 onChange 回环
    expect(onChange).not.toHaveBeenCalled()

    // 用户在 AI 填入后的新代码基础上继续编辑
    act(() => {
      instance.simulateUserEdit('SELECT department_name, count(*) AS cnt FROM dataset GROUP BY 1')
    })
    expect(onChange).toHaveBeenCalledExactlyOnceWith('SELECT department_name, count(*) AS cnt FROM dataset GROUP BY 1')
  })

  it('语言切换、只读切换与只读态复制代码正常工作', async () => {
    const user = userEvent.setup()
    const writeText = vi.fn().mockResolvedValue(undefined)
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText },
    })

    const onChange = vi.fn()
    const { rerender } = render(<SqlEditor value="SELECT 1" onChange={onChange} readOnly={false} />)
    await waitFor(() => {
      expect(monacoState.instances).toHaveLength(1)
    })
    const sqlInstance = monacoState.instances[0]
    if (!sqlInstance) throw new Error('SQL 实例未创建')

    rerender(<SqlEditor value="SELECT 1" onChange={onChange} readOnly />)
    expect(sqlInstance.updateOptions).toHaveBeenCalledWith({ readOnly: true })
    expect(screen.getByText('SQL 代码（只读，可复制）')).toBeVisible()
    const copyBtn = screen.getByRole('button', { name: '复制代码' })
    expect(copyBtn).toBeEnabled()
    await user.click(copyBtn)
    expect(writeText).toHaveBeenCalledWith('SELECT 1')
    expect(await screen.findByText('已复制')).toBeVisible()

    // 切换语言到 Python
    rerender(<PythonEditor value="def compute(df): return {'n': len(df)}" onChange={onChange} readOnly />)
    await waitFor(() => {
      expect(monacoState.instances).toHaveLength(2)
    })
    expect(sqlInstance.dispose).toHaveBeenCalledTimes(1)
    expect(monacoState.instances[1]?.getValue()).toBe("def compute(df): return {'n': len(df)}")
    expect(monacoState.defineTheme).toHaveBeenCalled()
  })

  it('异步加载期间外部 value 变化时，加载完成即呈现最新值且不触发回环', async () => {
    const onChange = vi.fn()
    const { container, rerender } = render(<PythonEditor value="initial" onChange={onChange} />)
    // 在微任务 loadEditor 尚未完成前立刻更新外部 value（模拟 AI 在编辑器就绪前填入）
    rerender(<PythonEditor value="ai_drafted_code" onChange={onChange} />)
    await waitFor(() => {
      expect(monacoState.instances).toHaveLength(1)
    })
    expect(monacoState.instances[0]?.getValue()).toBe('ai_drafted_code')
    expect(onChange).not.toHaveBeenCalled()
    // 编辑器容器携带 nokey 类，防止画布底层 ReactFlow 拦截空格/退格等键盘事件
    expect(container.querySelector('.nokey')).not.toBeNull()
  })
})
