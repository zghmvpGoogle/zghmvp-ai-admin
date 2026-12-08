import { Button, Modal } from '@heroui/react'
import { createMemoryHistory, createRootRoute, createRoute, createRouter, RouterProvider } from '@tanstack/react-router'
import { act, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { lazy, Suspense } from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { z } from 'zod'

import type { OperationContract } from '@/api/generated/response-schemas'
import { ChunkReloadPromptModal } from '@/components/common/ChunkReloadPromptModal'
import { formatAiErrorMessage } from '@/features/ai/constants'
import { UrgentOverlayLoadingFallback } from '@/features/notifications/components/UrgentOverlayLoadingFallback'
import {
  RootErrorFallback,
  RouteErrorFallback,
  RoutePendingFallback,
  WorkspaceShellProvider,
} from '@/features/session/components/RootErrorFallback'
import { resolveEmployeeActionError } from '@/features/users/utils/user-helpers'
import { createApiFetch, isGloballyHandledClientError } from '@/lib/api-client'
import {
  isChunkLoadError,
  isSchemaChunkLoadError,
  resetChunkReloadPrompt,
  SchemaChunkLoadError,
} from '@/lib/chunk-error'
import { shouldRetryQuery } from '@/lib/query-client'

function renderWithSimpleRouter(element: React.ReactNode) {
  const rootRoute = createRootRoute({
    component: () => <>{element}</>,
  })
  const indexRoute = createRoute({
    getParentRoute: () => rootRoute,
    path: '/',
    component: () => null,
  })
  const router = createRouter({
    routeTree: rootRoute.addChildren([indexRoute]),
    history: createMemoryHistory({ initialEntries: ['/'] }),
  })
  const invalidateSpy = vi.spyOn(router, 'invalidate').mockResolvedValue()
  render(<RouterProvider router={router} />)
  return { router, invalidateSpy }
}

afterEach(() => {
  act(() => {
    resetChunkReloadPrompt()
  })
})

describe('动态分包加载失败识别与路由兜底 UI (E-08 & PR #192 跟进 #13-#16)', () => {
  it('isChunkLoadError 准确识别各浏览器动态 import 失败、CSS 预加载失败、SchemaChunkLoadError 与嵌套 cause', () => {
    expect(
      isChunkLoadError(new TypeError('Failed to fetch dynamically imported module: https://app/assets/users.js')),
    ).toBe(true)
    expect(
      isChunkLoadError(new TypeError('error loading dynamically imported module: https://app/assets/roles.js')),
    ).toBe(true)
    expect(isChunkLoadError(new TypeError('Importing a module script failed.'))).toBe(true)
    expect(isChunkLoadError(new Error('Unable to preload CSS for /assets/index.css'))).toBe(true)

    const schemaErr = new SchemaChunkLoadError({
      status: 200,
      method: 'POST',
      operationId: 'createEmployee',
      mutationSucceeded: true,
      cause: new TypeError('Failed to fetch dynamically imported module: /assets/users.zod.js'),
    })
    expect(isChunkLoadError(schemaErr)).toBe(true)
    expect(isSchemaChunkLoadError(schemaErr)).toBe(true)
    expect(shouldRetryQuery(0, schemaErr)).toBe(false)

    const named = new Error('chunk missing')
    named.name = 'ChunkLoadError'
    expect(isChunkLoadError(named)).toBe(true)

    const wrapped = new Error('route failed', {
      cause: new TypeError('Failed to fetch dynamically imported module: /assets/page.js'),
    })
    expect(isChunkLoadError(wrapped)).toBe(true)

    expect(isChunkLoadError(new Error('普通的网络超时错误'))).toBe(false)
    expect(isChunkLoadError(null)).toBe(false)
    expect(isChunkLoadError(undefined)).toBe(false)
  })

  it('RoutePendingFallback 首屏未挂载工作区壳层时提供页面内边距容器，工作区壳层内渲染则不重复嵌套边距', () => {
    const { unmount } = render(<RoutePendingFallback />)
    const shell = screen.getByTestId('route-fallback-viewport-shell')
    expect(shell.className).toContain('min-h-screen')
    expect(shell.className).toContain('p-4')
    const card = within(shell).getByTestId('route-pending-fallback')
    expect(card).toHaveAttribute('role', 'status')
    expect(screen.getByText('正在加载页面…')).toBeInTheDocument()
    unmount()

    render(
      <WorkspaceShellProvider>
        <RoutePendingFallback />
      </WorkspaceShellProvider>,
    )
    expect(screen.queryByTestId('route-fallback-viewport-shell')).toBeNull()
    expect(screen.getByTestId('route-pending-fallback')).toBeInTheDocument()
  })

  it('UrgentOverlayLoadingFallback 在紧急公告分片 Suspense 加载期间渲染不可关闭的阻断遮罩与加载指示器', async () => {
    const user = userEvent.setup()
    const NeverResolvedLazy = lazy(() => new Promise<{ default: () => null }>(() => {}))

    render(
      <div>
        <button type="button">底层页面按钮</button>
        <Suspense fallback={<UrgentOverlayLoadingFallback />}>
          <NeverResolvedLazy />
        </Suspense>
      </div>,
    )

    const dialog = screen.getByTestId('urgent-overlay-loading-fallback')
    expect(dialog).toHaveAttribute('role', 'alertdialog')
    expect(screen.getByTestId('urgent-overlay-loading-body')).toHaveAttribute('aria-busy', 'true')
    expect(within(dialog).getByText('正在加载必读公告…')).toBeInTheDocument()

    await user.keyboard('{Escape}')
    expect(screen.getByTestId('urgent-overlay-loading-fallback')).toBeInTheDocument()
  })

  it('发版后懒加载 Zod 分片失败：展示“页面已更新，请刷新”，且服务端已 2xx 成功的写操作绝不误报为通用失败诱发重复提交', async () => {
    const chunkFailure = new TypeError('Failed to fetch dynamically imported module: https://app/assets/users.zod.js')
    const contracts: readonly OperationContract[] = [
      {
        operationId: 'listEmployees',
        method: 'GET',
        pathTemplate: '/api/v1/tenant/users',
        pattern: /^\/api\/v1\/tenant\/users$/,
        statuses: {
          200: () => Promise.reject(chunkFailure),
        },
      },
      {
        operationId: 'createEmployee',
        method: 'POST',
        pathTemplate: '/api/v1/tenant/users',
        pattern: /^\/api\/v1\/tenant\/users$/,
        statuses: {
          201: () => Promise.reject(chunkFailure),
        },
      },
    ]

    const apiFetch = createApiFetch(contracts, {
      allowedOrigin: 'https://app.example.com',
      fetchImpl: (_input, init) =>
        Promise.resolve(
          new Response(JSON.stringify({ ok: true }), {
            status: init?.method === 'POST' ? 201 : 200,
            headers: { 'content-type': 'application/json' },
          }),
        ),
    })

    render(<ChunkReloadPromptModal />)
    expect(screen.queryByTestId('chunk-reload-prompt-modal')).toBeNull()

    // 1) GET 读请求分片失效：弹出“页面已更新，请刷新”阻断提示（mutationSucceeded=false）
    let readErr: unknown
    try {
      await apiFetch('https://app.example.com/api/v1/tenant/users')
    } catch (err) {
      readErr = err
    }
    expect(isSchemaChunkLoadError(readErr)).toBe(true)
    expect((readErr as SchemaChunkLoadError).mutationSucceeded).toBe(false)

    const modalAfterRead = await screen.findByTestId('chunk-reload-prompt-modal')
    expect(within(modalAfterRead).getByText('页面已更新，请刷新')).toBeInTheDocument()
    expect(within(modalAfterRead).getByTestId('chunk-reload-action-btn')).toHaveTextContent('刷新页面')
    expect(within(modalAfterRead).queryByText('刚才提交的操作已在服务端执行成功')).toBeNull()

    // 2) POST 写请求服务端已返回 201 但懒加载 Zod 分片失效：明确告知“已在服务端执行成功 / 请勿重复提交”，业务错误转换器不渲染通用“失败/重试”
    let writeErr: unknown
    try {
      await apiFetch('https://app.example.com/api/v1/tenant/users', { method: 'POST', body: '{}' })
    } catch (err) {
      writeErr = err
    }
    expect(isSchemaChunkLoadError(writeErr)).toBe(true)
    expect((writeErr as SchemaChunkLoadError).mutationSucceeded).toBe(true)
    expect(isGloballyHandledClientError(writeErr)).toBe(true)
    expect(resolveEmployeeActionError(writeErr)).toBeNull()
    const aiFormatted = formatAiErrorMessage(writeErr, '保存失败，请检查网络后重试')
    expect(aiFormatted).toContain('已在服务端执行成功')
    expect(aiFormatted).toContain('请勿重复提交')
    expect(aiFormatted).not.toContain('保存失败')

    const modalAfterWrite = await screen.findByTestId('chunk-reload-prompt-modal')
    expect(within(modalAfterWrite).getByText('页面已更新，请刷新')).toBeInTheDocument()
    expect(within(modalAfterWrite).getByText('刚才提交的操作已在服务端执行成功')).toBeInTheDocument()
    expect(within(modalAfterWrite).getByText(/请勿重复提交/)).toBeInTheDocument()
  })

  it('业务表单弹窗打开期间发生写操作后分片加载失败：ChunkReloadPromptModal 通过 Portal 渲染于 body 顶层，可见、获焦且阻断底层业务弹窗操作', async () => {
    const user = userEvent.setup()
    const onBusinessModalClose = vi.fn()
    const chunkFailure = new TypeError(
      'Failed to fetch dynamically imported module: https://app/assets/dictionaries.zod.js',
    )
    const contracts: readonly OperationContract[] = [
      {
        operationId: 'createDictionaryType',
        method: 'POST',
        pathTemplate: '/api/v1/tenant/dictionaries/types',
        pattern: /^\/api\/v1\/tenant\/dictionaries\/types$/,
        statuses: {
          201: () => Promise.reject(chunkFailure),
        },
      },
    ]

    const apiFetch = createApiFetch(contracts, {
      allowedOrigin: 'https://app.example.com',
      fetchImpl: () =>
        Promise.resolve(
          new Response(JSON.stringify({ ok: true }), {
            status: 201,
            headers: { 'content-type': 'application/json' },
          }),
        ),
    })

    const rootContainer = document.createElement('div')
    rootContainer.id = 'root'
    document.body.appendChild(rootContainer)

    try {
      render(
        <>
          <Modal.Backdrop
            isOpen
            isDismissable
            onOpenChange={(open) => {
              if (!open) {
                onBusinessModalClose()
              }
            }}
          >
            <Modal.Container placement="center">
              <Modal.Dialog data-testid="business-form-modal">
                <Modal.Header>
                  <Modal.Heading>新建字典类型</Modal.Heading>
                </Modal.Header>
                <Modal.Body>
                  <input aria-label="类型编码" defaultValue="customer_level" />
                </Modal.Body>
                <Modal.Footer>
                  <Button type="button" variant="primary">
                    确认新建
                  </Button>
                </Modal.Footer>
              </Modal.Dialog>
            </Modal.Container>
          </Modal.Backdrop>
          <ChunkReloadPromptModal />
        </>,
        { container: rootContainer },
      )

      const businessDialog = await screen.findByTestId('business-form-modal')
      const businessSubmitBtn = within(businessDialog).getByRole('button', { name: '确认新建' })
      act(() => {
        businessSubmitBtn.focus()
      })
      expect(businessSubmitBtn).toHaveFocus()

      // 模拟业务弹窗内 POST 201 成功后懒加载 Zod 分片失败
      let writeErr: unknown
      await act(async () => {
        try {
          await apiFetch('https://app.example.com/api/v1/tenant/dictionaries/types', { method: 'POST', body: '{}' })
        } catch (err) {
          writeErr = err
        }
      })
      expect(isSchemaChunkLoadError(writeErr)).toBe(true)

      const promptDialog = await screen.findByTestId('chunk-reload-prompt-modal')
      expect(promptDialog).toBeVisible()
      expect(promptDialog).toHaveAttribute('role', 'alertdialog')
      expect(rootContainer.contains(promptDialog)).toBe(false)
      expect(within(promptDialog).getByText('页面已更新，请刷新')).toBeInTheDocument()
      expect(within(promptDialog).getByText(/请勿重复提交/)).toBeInTheDocument()

      const businessBackdrop = businessDialog.closest('[data-slot="modal-backdrop"]')
      const promptBackdrop = promptDialog.closest('[data-slot="modal-backdrop"]')
      expect(businessBackdrop).not.toBeNull()
      expect(promptBackdrop).not.toBeNull()
      expect(promptBackdrop).toHaveAttribute('data-react-aria-top-layer', 'true')
      expect(promptBackdrop?.className).toContain('z-[calc(var(--z-index-toast)+10)]')
      expect(
        businessBackdrop && promptBackdrop
          ? Boolean(businessBackdrop.compareDocumentPosition(promptBackdrop) & Node.DOCUMENT_POSITION_FOLLOWING)
          : false,
      ).toBe(true)

      // 提示弹窗及其所有祖先不得被底层业务弹窗 aria-hidden / inert 隐藏
      for (let el: HTMLElement | null = promptDialog; el && el !== document.body; el = el.parentElement) {
        expect(el.getAttribute('aria-hidden')).not.toBe('true')
        expect(el.inert).not.toBe(true)
      }

      // 底层业务弹窗须被 React Aria 阻断（inert 或 aria-hidden="true"）
      await waitFor(() => {
        const blocked =
          (businessBackdrop instanceof HTMLElement && businessBackdrop.inert) ||
          businessBackdrop?.getAttribute('aria-hidden') === 'true'
        expect(blocked).toBe(true)
      })

      // “刷新页面”主按钮必须获焦且 Tab 焦点锁定在提示弹窗内，Escape 不可关闭
      const reloadBtn = within(promptDialog).getByTestId('chunk-reload-action-btn')
      await waitFor(() => {
        expect(reloadBtn).toHaveFocus()
      })

      await user.tab()
      expect(promptDialog.contains(document.activeElement)).toBe(true)

      await user.keyboard('{Escape}')
      expect(screen.getByTestId('chunk-reload-prompt-modal')).toBeInTheDocument()
      expect(onBusinessModalClose).not.toHaveBeenCalled()
    } finally {
      rootContainer.remove()
    }
  })

  it('getCurrentSession 发起网络请求前即并行预加载 session.zod 分片，避免与 /api/v1/session/me 串行瀑布', async () => {
    const events: string[] = []
    let releaseFetch!: () => void
    const fetchGate = new Promise<void>((resolve) => {
      releaseFetch = resolve
    })
    const sessionSchema = z.object({ ok: z.boolean() })

    const contracts: readonly OperationContract[] = [
      {
        operationId: 'getCurrentSession',
        method: 'GET',
        pathTemplate: '/api/v1/session/me',
        pattern: /^\/api\/v1\/session\/me$/,
        statuses: {
          200: () => {
            events.push('preload_or_load_session_zod')
            return Promise.resolve(sessionSchema)
          },
        },
      },
    ]

    const apiFetch = createApiFetch(contracts, {
      allowedOrigin: 'https://app.example.com',
      fetchImpl: async () => {
        events.push('fetch_started')
        await fetchGate
        events.push('fetch_resolved')
        return new Response(JSON.stringify({ ok: true }), {
          status: 200,
          headers: { 'content-type': 'application/json' },
        })
      },
    })

    const pending = apiFetch<{ status: number; data: { ok: boolean } }>('https://app.example.com/api/v1/session/me')
    // 在 fetch 尚未返回前，session.zod 懒加载器已被提前触发
    expect(events).toEqual(['preload_or_load_session_zod', 'fetch_started'])

    releaseFetch()
    const result = await pending
    expect(result.status).toBe(200)
    expect(result.data).toEqual({ ok: true })
  })

  it('RouteErrorFallback 在分包加载失败时展示刷新页面与重试操作，且点击重试会调用 reset 与 router.invalidate', async () => {
    const user = userEvent.setup()
    const reset = vi.fn()
    const chunkErr = new TypeError('Failed to fetch dynamically imported module: https://app/assets/users-old.js')
    const { invalidateSpy } = renderWithSimpleRouter(<RouteErrorFallback error={chunkErr} reset={reset} />)

    expect(await screen.findByText('页面资源已更新或加载失败')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '刷新页面' })).toBeInTheDocument()
    const retryBtn = screen.getByRole('button', { name: '重试' })
    await user.click(retryBtn)

    await waitFor(() => {
      expect(reset).toHaveBeenCalledTimes(1)
      expect(invalidateSpy).toHaveBeenCalledTimes(1)
    })
  })

  it('RootErrorFallback 区分分包加载失败与普通会话初始化失败', async () => {
    const reset = vi.fn()
    const chunkErr = new TypeError('Failed to fetch dynamically imported module: https://app/assets/route-old.js')
    renderWithSimpleRouter(<RootErrorFallback error={chunkErr} reset={reset} />)

    expect(await screen.findByText('页面资源已更新或加载失败')).toBeInTheDocument()
    expect(screen.getByText('无法加载页面资源')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '刷新页面' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '重试' })).toBeInTheDocument()
  })

  it('main.tsx 在 initFrontendMonitoring 懒加载分片失败时静默兜底，不触发未捕获 Promise 拒绝', async () => {
    vi.resetModules()
    const unhandled: unknown[] = []
    const onUnhandled = (reason: unknown) => {
      unhandled.push(reason)
    }
    process.on('unhandledRejection', onUnhandled)

    const rootDiv = document.createElement('div')
    rootDiv.id = 'root'
    document.body.appendChild(rootDiv)

    const rootRoute = createRootRoute({ component: () => <div>mounted</div> })
    const indexRoute = createRoute({ getParentRoute: () => rootRoute, path: '/', component: () => null })
    const dummyRouter = createRouter({
      routeTree: rootRoute.addChildren([indexRoute]),
      history: createMemoryHistory({ initialEntries: ['/'] }),
    })

    const initSpy = vi.fn(() =>
      Promise.reject(new TypeError('Failed to fetch dynamically imported module: /assets/sentry-init.js')),
    )
    vi.doMock('@/lib/monitoring', () => ({ initFrontendMonitoring: initSpy }))
    vi.doMock('@/app/router', () => ({ router: dummyRouter }))

    try {
      await import('@/main')
      await new Promise((resolve) => setTimeout(resolve, 25))
      expect(initSpy).toHaveBeenCalledTimes(1)
      expect(unhandled).toEqual([])
    } finally {
      process.off('unhandledRejection', onUnhandled)
      vi.doUnmock('@/lib/monitoring')
      vi.doUnmock('@/app/router')
      rootDiv.remove()
    }
  })
})
