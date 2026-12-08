import { Alert, Button, Card } from '@heroui/react'
import { RotateCw } from 'lucide-react'
import { useEffect, useRef } from 'react'
import { useStore } from 'zustand'

import { reloadCurrentPage } from '@/features/session/components/RootErrorFallback'
import { chunkReloadStore } from '@/lib/chunk-error'

export function ChunkReloadPromptModal() {
  const isOpen = useStore(chunkReloadStore, (state) => state.isOpen)
  const mutationSucceeded = useStore(chunkReloadStore, (state) => state.mutationSucceeded)
  const overlayRef = useRef<HTMLDivElement | null>(null)
  const actionRef = useRef<HTMLButtonElement | null>(null)

  useEffect(() => {
    if (!isOpen) {
      return
    }
    const overlayEl = overlayRef.current
    const parentEl = overlayEl?.parentElement ?? null
    const inertAdjusted: Array<{ el: HTMLElement; prevInert: boolean }> = []
    if (parentEl && overlayEl) {
      for (const child of Array.from(parentEl.children)) {
        if (child !== overlayEl && child instanceof HTMLElement) {
          inertAdjusted.push({ el: child, prevInert: child.inert })
          child.inert = true
        }
      }
    }
    actionRef.current?.focus()
    return () => {
      for (const { el, prevInert } of inertAdjusted) {
        el.inert = prevInert
      }
    }
  }, [isOpen])

  if (!isOpen) {
    return null
  }

  return (
    <div
      ref={overlayRef}
      className="fixed inset-0 z-50 flex items-center justify-center overflow-y-auto overscroll-contain bg-backdrop p-4"
      onKeyDown={(event) => {
        if (event.key === 'Tab') {
          event.preventDefault()
          actionRef.current?.focus()
        } else if (event.key === 'Escape') {
          event.preventDefault()
          event.stopPropagation()
        }
      }}
    >
      <Card
        role="alertdialog"
        aria-modal="true"
        aria-labelledby="chunk-reload-prompt-title"
        aria-describedby="chunk-reload-prompt-desc"
        data-testid="chunk-reload-prompt-modal"
        className="flex max-h-[min(85dvh,840px)] w-full max-w-[460px] flex-col rounded-lg border border-separator bg-surface p-0 shadow-overlay"
      >
        <div className="border-b border-separator px-5 py-3.5">
          <h2 id="chunk-reload-prompt-title" className="text-base font-semibold text-foreground">
            页面已更新，请刷新
          </h2>
        </div>

        <div
          id="chunk-reload-prompt-desc"
          className="flex flex-1 flex-col gap-3 overflow-y-auto overscroll-contain px-5 py-4"
        >
          {mutationSucceeded ? (
            <>
              <Alert status="success" role="status">
                <Alert.Indicator />
                <Alert.Content>
                  <Alert.Title>刚才提交的操作已在服务端执行成功</Alert.Title>
                  <Alert.Description>请勿重复提交。刷新页面后即可查看最新处理结果。</Alert.Description>
                </Alert.Content>
              </Alert>
              <p className="text-xs leading-relaxed text-muted">
                系统刚完成版本更新，当前标签页缓存的旧版校验脚本已失效。点击下方按钮刷新页面即可恢复正常操作。
              </p>
            </>
          ) : (
            <p className="text-sm leading-relaxed text-muted">
              系统已发布新版本，当前标签页的部分校验或页面资源已更新。请刷新页面加载最新版本后继续操作。
            </p>
          )}
        </div>

        <div className="flex justify-end border-t border-separator px-5 py-3">
          <Button
            ref={actionRef}
            type="button"
            variant="primary"
            data-testid="chunk-reload-action-btn"
            onPress={reloadCurrentPage}
          >
            <RotateCw className="size-4" aria-hidden="true" />
            刷新页面
          </Button>
        </div>
      </Card>
    </div>
  )
}
