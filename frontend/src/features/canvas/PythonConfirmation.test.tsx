import { act, render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { expect, it, vi } from 'vitest'
import type { CanvasItem, PythonNode } from '@/api/generated/model'
import { PythonConfirmation, codeDigest } from './PythonConfirmation'

const editor = vi.hoisted(() =>
  vi.fn<(props: { value: string; readOnly: boolean; onReady: () => void }) => null>(() => null),
)
vi.mock('./CodeEditor', () => ({ PythonEditor: editor }))
const node: PythonNode = {
  id: 'script',
  type: 'python',
  config_version: 1,
  config: {
    code: 'def compute(df): return {"avg": df["score"].mean()}',
    code_source: 'ai_draft',
  },
}
const item: CanvasItem = {
  id: 'example',
  name: '指标',
  version: 3,
  updated_at: '2026-12-12',
  can_edit: true,
  is_owner: true,
  definition: { schema_version: 2, nodes: [node], edges: [] },
  share_count: 0,
  confirmations: {},
  python_provenance: {},
}
const props = { item, node, author: true, submit: vi.fn(), close: vi.fn(), busy: false }

it('无分析开发权限或画布只读时不提供确认操作', () => {
  const { rerender } = render(<PythonConfirmation {...props} author={false} />)
  expect(screen.queryByRole('dialog')).toBeNull()
  rerender(<PythonConfirmation {...props} item={{ ...item, can_edit: false }} />)
  expect(screen.queryByRole('dialog')).toBeNull()
})
it('确认必须先显示当前已保存的只读代码，再显式操作', async () => {
  const user = userEvent.setup()
  render(<PythonConfirmation {...props} />)
  const button = await screen.findByRole('button', { name: '确认代码' })
  expect(button).toBeDisabled()
  const shown = editor.mock.calls.at(-1)?.[0]
  expect(shown).toMatchObject({ value: node.config.code, readOnly: true })
  act(() => {
    shown?.onReady()
  })
  await user.click(button)
  expect(props.submit).toHaveBeenCalledTimes(1)
})
it('确认摘要是原始代码的 SHA-256 十六进制字符串', async () => {
  expect(await codeDigest('abc')).toBe('ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad')
})
