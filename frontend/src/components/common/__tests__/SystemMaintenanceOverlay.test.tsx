import { act, render, screen } from '@testing-library/react'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'
import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest'

import { ErrorCode } from '@/api/generated/model'
import {
  HEALTH_READY_ENDPOINT,
  SYSTEM_MAINTENANCE_POLL_INTERVAL_MS,
  SystemMaintenanceOverlay,
} from '@/components/common/SystemMaintenanceOverlay'
import { ApiError, apiFetch } from '@/lib/api-client'
import { resetSystemMaintenance } from '@/lib/system-maintenance'

const mswServer = setupServer()

describe('全局维护门禁（SYSTEM_MAINTENANCE）与 30 秒就绪探测自动重载', () => {
  beforeAll(() => {
    mswServer.listen({ onUnhandledFrame: 'error' })
  })

  beforeEach(() => {
    resetSystemMaintenance()
  })

  afterEach(() => {
    mswServer.resetHandlers()
    resetSystemMaintenance()
    vi.useRealTimers()
  })

  afterAll(() => {
    mswServer.close()
  })

  it('apiFetch 收到 503 SYSTEM_MAINTENANCE 后展示全屏“系统维护中”，每 30 秒探测 /api/v1/health/ready，200 后自动重载', async () => {
    vi.useFakeTimers()

    let readyResponses = 0
    mswServer.use(
      http.get('/api/v1/session/me', () =>
        HttpResponse.json(
          {
            code: ErrorCode.SYSTEM_MAINTENANCE,
            message: '系统维护中，请稍后再试',
            detail: null,
          },
          {
            status: 503,
            headers: {
              'Retry-After': '300',
              'X-Request-ID': 'req-maint-503',
            },
          },
        ),
      ),
      http.get(HEALTH_READY_ENDPOINT, () => {
        readyResponses += 1
        if (readyResponses === 1) {
          return HttpResponse.json({ status: 'unavailable' }, { status: 503 })
        }
        return HttpResponse.json({ status: 'ok' }, { status: 200 })
      }),
    )

    const onRecovered = vi.fn()
    render(<SystemMaintenanceOverlay onRecovered={onRecovered} />)

    expect(screen.queryByTestId('system-maintenance-overlay')).not.toBeInTheDocument()

    await act(async () => {
      await expect(apiFetch('/api/v1/session/me', { skipSessionVersionCheck: true })).rejects.toBeInstanceOf(ApiError)
    })

    expect(screen.getByTestId('system-maintenance-overlay')).toBeInTheDocument()
    expect(screen.getByText('系统维护中')).toBeInTheDocument()
    expect(screen.getByText('系统维护中，请稍后再试')).toBeInTheDocument()

    // 第 1 次 30 秒探测：/health/ready 仍返回 503，不触发重载
    await act(async () => {
      await vi.advanceTimersByTimeAsync(SYSTEM_MAINTENANCE_POLL_INTERVAL_MS)
    })
    expect(readyResponses).toBe(1)
    expect(onRecovered).not.toHaveBeenCalled()
    expect(screen.getByTestId('system-maintenance-overlay')).toBeInTheDocument()

    // 第 2 次 30 秒探测：/health/ready 返回 200 ok，立即触发整页重载回调
    await act(async () => {
      await vi.advanceTimersByTimeAsync(SYSTEM_MAINTENANCE_POLL_INTERVAL_MS)
    })
    expect(readyResponses).toBe(2)
    expect(onRecovered).toHaveBeenCalledTimes(1)
  })
})
