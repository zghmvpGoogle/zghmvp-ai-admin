import { createMemoryHistory, createRootRoute, createRoute, createRouter, RouterProvider } from '@tanstack/react-router'
import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi } from 'vitest'

import {
  RootErrorFallback,
  RouteErrorFallback,
  RoutePendingFallback,
} from '@/features/session/components/RootErrorFallback'
import { isChunkLoadError } from '@/lib/chunk-error'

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

describe('动态分包加载失败识别与路由兜底 UI (E-08)', () => {
  it('isChunkLoadError 准确识别各浏览器动态 import 失败、CSS 预加载失败与嵌套 cause', () => {
    expect(
      isChunkLoadError(new TypeError('Failed to fetch dynamically imported module: https://app/assets/users.js')),
    ).toBe(true)
    expect(
      isChunkLoadError(new TypeError('error loading dynamically imported module: https://app/assets/roles.js')),
    ).toBe(true)
    expect(isChunkLoadError(new TypeError('Importing a module script failed.'))).toBe(true)
    expect(isChunkLoadError(new Error('Unable to preload CSS for /assets/index.css'))).toBe(true)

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

  it('RoutePendingFallback 提供无障碍状态语义与加载提示', () => {
    render(<RoutePendingFallback />)
    const card = screen.getByTestId('route-pending-fallback')
    expect(card).toHaveAttribute('role', 'status')
    expect(screen.getByText('正在加载页面…')).toBeInTheDocument()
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
})
