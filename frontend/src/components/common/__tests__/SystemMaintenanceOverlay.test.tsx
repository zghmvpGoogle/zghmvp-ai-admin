import { Button, Modal } from '@heroui/react'
import { act, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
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
import { enterSystemMaintenance, resetSystemMaintenance } from '@/lib/system-maintenance'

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
    act(() => {
      resetSystemMaintenance()
    })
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

  it('业务弹窗打开期间进入全局维护态：SystemMaintenanceOverlay 通过 Portal 置于顶层、可见且获焦，底层业务弹窗被阻断', async () => {
    const user = userEvent.setup()
    const onBusinessModalClose = vi.fn()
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
              <Modal.Dialog data-testid="business-modal-under-maintenance">
                <Modal.Header>
                  <Modal.Heading>业务表单弹窗</Modal.Heading>
                </Modal.Header>
                <Modal.Body>
                  <Button type="button" variant="primary">
                    保存设置
                  </Button>
                </Modal.Body>
              </Modal.Dialog>
            </Modal.Container>
          </Modal.Backdrop>
          <SystemMaintenanceOverlay probeReady={() => Promise.resolve(false)} />
        </>,
        { container: rootContainer },
      )

      const businessDialog = await screen.findByTestId('business-modal-under-maintenance')
      const businessSaveBtn = within(businessDialog).getByRole('button', { name: '保存设置' })
      act(() => {
        businessSaveBtn.focus()
      })
      expect(businessSaveBtn).toHaveFocus()

      act(() => {
        enterSystemMaintenance('系统升级维护中，请稍候')
      })

      const maintenanceDialog = await screen.findByTestId('system-maintenance-overlay')
      expect(maintenanceDialog).toBeVisible()
      expect(maintenanceDialog).toHaveAttribute('role', 'alertdialog')
      expect(rootContainer.contains(maintenanceDialog)).toBe(false)
      expect(within(maintenanceDialog).getByText('系统升级维护中，请稍候')).toBeInTheDocument()

      const businessBackdrop = businessDialog.closest('[data-slot="modal-backdrop"]')
      const maintenanceBackdrop = maintenanceDialog.closest('[data-slot="modal-backdrop"]')
      expect(businessBackdrop).not.toBeNull()
      expect(maintenanceBackdrop).not.toBeNull()
      expect(maintenanceBackdrop).toHaveAttribute('data-react-aria-top-layer', 'true')
      expect(maintenanceBackdrop?.className).toContain('z-[calc(var(--z-index-toast)+20)]')
      expect(
        businessBackdrop && maintenanceBackdrop
          ? Boolean(businessBackdrop.compareDocumentPosition(maintenanceBackdrop) & Node.DOCUMENT_POSITION_FOLLOWING)
          : false,
      ).toBe(true)

      for (let el: HTMLElement | null = maintenanceDialog; el && el !== document.body; el = el.parentElement) {
        expect(el.getAttribute('aria-hidden')).not.toBe('true')
        expect(el.inert).not.toBe(true)
      }

      await waitFor(() => {
        const blocked =
          (businessBackdrop instanceof HTMLElement && businessBackdrop.inert) ||
          businessBackdrop?.getAttribute('aria-hidden') === 'true'
        expect(blocked).toBe(true)
      })

      const checkBtn = within(maintenanceDialog).getByRole('button', { name: '立即检查恢复状态' })
      await waitFor(() => {
        expect(checkBtn).toHaveFocus()
      })

      await user.tab()
      expect(maintenanceDialog.contains(document.activeElement)).toBe(true)

      await user.keyboard('{Escape}')
      expect(screen.getByTestId('system-maintenance-overlay')).toBeInTheDocument()
      expect(onBusinessModalClose).not.toHaveBeenCalled()
    } finally {
      rootContainer.remove()
    }
  })
})
