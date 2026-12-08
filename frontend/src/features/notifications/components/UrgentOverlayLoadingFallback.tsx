import { Modal, Spinner } from '@heroui/react'

/**
 * 紧急必读公告与紧急通知分片异步加载期间的不可关闭阻断遮罩：
 * 在 LazyUrgentOverlay 代码分片完成加载前立即接管焦点与指针事件，防止用户操作底层页面绕过必读门禁。
 */
export function UrgentOverlayLoadingFallback() {
  return (
    <Modal.Backdrop
      isOpen
      isDismissable={false}
      isKeyboardDismissDisabled
      onOpenChange={() => {
        // 紧急遮罩分片加载期间禁止通过 Esc 或点击遮罩关闭
      }}
      className="z-50 bg-backdrop"
    >
      <Modal.Container placement="center" scroll="inside">
        <Modal.Dialog
          role="alertdialog"
          aria-describedby="urgent-overlay-loading-desc"
          data-testid="urgent-overlay-loading-fallback"
          className="flex max-h-[min(85dvh,840px)] w-full max-w-[420px] flex-col rounded-lg border border-separator bg-surface shadow-overlay"
        >
          <Modal.Header className="sr-only">
            <Modal.Heading>正在加载必读公告</Modal.Heading>
          </Modal.Header>
          <Modal.Body
            role="status"
            aria-live="polite"
            aria-busy="true"
            data-testid="urgent-overlay-loading-body"
            className="flex flex-col items-center justify-center gap-2.5 py-8 text-center"
          >
            <Spinner size="sm" />
            <p id="urgent-overlay-loading-desc" className="text-sm text-muted">
              正在加载必读公告…
            </p>
          </Modal.Body>
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
