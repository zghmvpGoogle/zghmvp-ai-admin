import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { expect, it, vi } from 'vitest'
import type { SqlNode } from '@/api/generated/model'
import { SaveDialog } from './Library'

it('按服务端清单确认 SQL，即使本地来源标为手写也必须先核对', async () => {
  const user = userEvent.setup()
  const submit = vi.fn()
  const sql: SqlNode = {
    id: 'query',
    type: 'sql',
    config_version: 1,
    config: { code_source: 'user', sql: 'SELECT count(*) FROM dataset' },
  }
  render(<SaveDialog parameters={[]} sql={[sql]} busy={false} close={vi.fn()} submit={submit} />)
  await user.type(await screen.findByLabelText('画布名称'), '部门统计')
  const save = screen.getByRole('button', { name: '保存' })
  expect(save).toBeDisabled()
  expect(screen.getByText(sql.config.sql)).toBeVisible()
  await user.click(screen.getByText('已核对并确认以上 SQL'))
  await user.click(save)
  expect(submit).toHaveBeenCalledWith('部门统计', false, [sql])
})
