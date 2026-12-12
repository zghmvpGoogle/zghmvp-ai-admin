import { QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'
import { afterAll, afterEach, beforeAll, expect, it, vi } from 'vitest'
import { SessionType } from '@/api/generated/model'
import { handlers, responseExamples } from '@/api/generated/msw/handlers'
import { createAppQueryClient } from '@/lib/query-client'
import { sessionManager } from '@/lib/session-manager'
import { CanvasPage } from './CanvasPage'

const server = setupServer(...handlers)
const draftUrl = '*/api/v1/tenant/analysis/draft'
const revision = '00000000-0000-4000-8000-000000000501'
const canvas = responseExamples.getAnalysisCanvas['200']
const unavailable = { draft: null, revision, conflict: false, unavailable: true }

beforeAll(() => {
  server.listen()
})
afterAll(() => {
  server.close()
})
afterEach(() => {
  cleanup()
  server.resetHandlers()
  sessionManager.store.getState().reset()
})

function mount() {
  const tenant = { tenant_id: '00000000-0000-4000-8000-000000000101', name: '样本', code: 'alpha' }
  const state = sessionManager.store.getState()
  state.setAccessToken('test-token', 600, Date.now(), {
    sessionType: SessionType.tenant,
    sessionVersion: 1,
    tenantId: tenant.tenant_id,
  })
  state.setSession({
    ...responseExamples.getCurrentSession['200'],
    session_type: SessionType.tenant,
    tenant,
    password_change_required: false,
    menus: [],
    permissions: ['analysis:canvas:read', 'analysis:canvas:manage', 'analysis:dataset:read'],
  })
  const discard = vi.fn()
  const write = vi.fn()
  server.use(
    http.delete(draftUrl, ({ request }) => {
      discard(Object.fromEntries(new URL(request.url).searchParams))
      return HttpResponse.json(responseExamples.discardAnalysisDraft['200'])
    }),
    http.put(draftUrl, () => {
      write()
      return HttpResponse.json(responseExamples.saveAnalysisDraft['200'])
    }),
  )
  render(
    <QueryClientProvider client={createAppQueryClient()}>
      <CanvasPage />
    </QueryClientProvider>,
  )
  return { discard, write, user: userEvent.setup() }
}

it('新建草稿的数据集已删除，确认丢弃后可重新选择数据集', async () => {
  server.use(http.get(draftUrl, () => HttpResponse.json(unavailable)))
  const { user, discard, write } = mount()
  const restart = await screen.findByRole('button', { name: '丢弃草稿并重新开始' })
  expect(screen.getByText(/丢弃草稿后可重新创建画布/)).toBeVisible()
  expect(screen.getByRole('button', { name: /读取数据集/ })).toBeDisabled()
  await user.click(restart)
  expect(discard).not.toHaveBeenCalled()
  await user.click(await screen.findByRole('button', { name: '丢弃草稿' }))
  await waitFor(() => {
    expect(screen.getByRole('button', { name: /读取数据集/ })).toBeEnabled()
  })
  expect(discard).toHaveBeenCalledWith({ revision })
  expect(write).not.toHaveBeenCalled()
})

it.each([true, false])('草稿无法恢复时可按修订号丢弃，正式画布编辑权保持为 %s', async (canEdit) => {
  server.use(
    http.get('*/api/v1/tenant/analysis/canvases/:id', () => HttpResponse.json({ ...canvas, can_edit: canEdit })),
    http.get('*/api/v1/tenant/analysis/canvases', () => HttpResponse.json({ items: [canvas] })),
    http.get(draftUrl, ({ request }) =>
      HttpResponse.json(
        new URL(request.url).searchParams.has('canvas_id') ? unavailable : responseExamples.getAnalysisDraft['200'],
      ),
    ),
  )
  const { user, discard, write } = mount()
  await waitFor(() => {
    expect(screen.getByRole('button', { name: '画布与配方' })).toBeEnabled()
  })
  await user.click(screen.getByRole('button', { name: '画布与配方' }))
  await waitFor(() => {
    expect(screen.getByRole('button', { name: '打开' })).toBeEnabled()
  })
  fireEvent.click(screen.getByRole('button', { name: '打开' }))
  expect(await screen.findByText(/当前显示正式版本/)).toBeVisible()
  expect(await screen.findByRole('heading', { name: canvas.name })).toBeVisible()
  expect(screen.queryByRole('button', { name: '保存画布' })).toBeNull()
  await user.click(screen.getByRole('button', { name: '丢弃个人草稿' }))
  await user.click(await screen.findByRole('button', { name: '丢弃草稿' }))
  await waitFor(() => {
    expect(screen.queryByText(/当前显示正式版本/)).toBeNull()
    expect(screen.queryByRole('dialog')).toBeNull()
  })
  if (canEdit) expect(screen.getByRole('button', { name: '保存画布' })).toBeEnabled()
  else expect(screen.queryByRole('button', { name: '保存画布' })).toBeNull()
  expect(discard).toHaveBeenCalledWith({ revision, canvas_id: canvas.id })
  expect(write).not.toHaveBeenCalled()
})
