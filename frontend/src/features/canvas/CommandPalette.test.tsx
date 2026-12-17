import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi } from 'vitest'
import { responseExamples } from '@/api/generated/msw/handlers'
import { ListAnalysisNodeTypes200Response } from '@/api/generated/zod/analysis/analysis.zod'
import { CommandPalette } from './CommandPalette'
import type { CanvasCommandMap } from './commands'
import { catalogue } from './schema'

const specs = catalogue(ListAnalysisNodeTypes200Response.parse(responseExamples.listAnalysisNodeTypes['200']).items)

function makeCommands(overrides: Partial<CanvasCommandMap> = {}): CanvasCommandMap {
  const base = (id: keyof CanvasCommandMap, label: string, enabled = true, shortcut?: string) => ({
    id,
    label,
    enabled,
    shortcut,
    run: vi.fn(),
  })
  return {
    undo: base('undo', '撤销', false, '⌘Z'),
    redo: base('redo', '重做', false, '⇧⌘Z'),
    autoLayout: base('autoLayout', '自动布局', true),
    fitView: base('fitView', '适应画布', true, '⇧1'),
    save: base('save', '保存画布', true, '⌘S'),
    run: base('run', '运行画布', false, '⌘↵'),
    previewNode: base('previewNode', '预览当前节点', false, '⌘↵'),
    configureNode: base('configureNode', '配置节点', false),
    duplicateNode: base('duplicateNode', '复制选中节点', false, '⌘C/V'),
    cloneComparisonBranch: base('cloneComparisonBranch', '复制为对比分支', false),
    deleteNode: base('deleteNode', '删除节点', false, 'Delete'),
    deleteBranch: base('deleteBranch', '删除分支', false, '⇧Delete'),
    locateNode: base('locateNode', '定位节点', false),
    toggleLibrary: base('toggleLibrary', '收起节点库', true, '⌘B'),
    toggleInspector: base('toggleInspector', '收起属性面板', true, '⌘I'),
    toggleDock: base('toggleDock', '切换结果区', true, '⌘J'),
    openCommandPalette: base('openCommandPalette', '打开命令面板', true, '⌘K'),
    openShortcuts: base('openShortcuts', '快捷键说明', true, '?'),
    ...overrides,
  }
}

describe('CommandPalette 画布命令面板（⌘K）', () => {
  it('支持模糊搜索画布命令与可添加节点并按回车执行', async () => {
    const user = userEvent.setup()
    const commands = makeCommands()
    const onAddNode = vi.fn()
    const onClose = vi.fn()

    render(<CommandPalette commands={commands} specs={specs} canAddNodes onAddNode={onAddNode} onClose={onClose} />)

    const input = screen.getByRole('textbox', { name: '搜索命令或节点' })
    await user.type(input, '自动布局')
    expect(screen.getByRole('option', { name: /自动布局/ })).toBeVisible()
    await user.keyboard('{Enter}')
    expect(onClose).toHaveBeenCalledTimes(1)
    expect(commands.autoLayout.run).toHaveBeenCalledTimes(1)
  })

  it('支持搜索添加节点并触发 onAddNode', async () => {
    const user = userEvent.setup()
    const commands = makeCommands()
    const onAddNode = vi.fn()
    const onClose = vi.fn()

    render(<CommandPalette commands={commands} specs={specs} canAddNodes onAddNode={onAddNode} onClose={onClose} />)

    const input = screen.getByRole('textbox', { name: '搜索命令或节点' })
    await user.type(input, '分组汇总')
    await user.click(screen.getByRole('option', { name: /添加：分组汇总/ }))
    expect(onClose).toHaveBeenCalledTimes(1)
    expect(onAddNode).toHaveBeenCalledWith(expect.objectContaining({ type: 'aggregate' }))
  })
})
