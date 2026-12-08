import { Alert, Button, Modal } from '@heroui/react'
import { RotateCw } from 'lucide-react'
import { useEffect, useRef } from 'react'
import { useStore } from 'zustand'

import { reloadCurrentPage } from '@/features/session/components/RootErrorFallback'
import { chunkReloadStore } from '@/lib/chunk-error'

export function ChunkReloadPromptModal() {
  const isOpen = useStore(chunkReloadStore, (state) => state.isOpen)
  const mutationSucceeded = useStore(chunkReloadStore, (state) => state.mutationSucceeded)
  const actionRef = useRef<HTMLButtonElement | null>(null)

  useEffect(() => {
    if (!isOpen) {
      return
    }
    actionRef.current?.focus()
  }, [isOpen])

  if (!isOpen) {
    return null
  }

  return (
    <Modal.Backdrop
      isOpen
      isDismissable={false}
      isKeyboardDismissDisabled
      data-react-aria-top-layer="true"
      onOpenChange={() => {
        // 发版后分片失效阻断提示严禁通过 Esc 或点击遮罩关闭，必须刷新页面恢复
      }}
      className="z-[calc(var(--z-index-toast)+10)] bg-backdrop"
    >
      <Modal.Container placement="center" scroll="inside">
        <Modal.Dialog
          role="alertdialog"
          aria-describedby="chunk-reload-prompt-desc"
          data-testid="chunk-reload-prompt-modal"
          className="w-full max-w-[460px]"
        >
          <Modal.Header className="border-b border-separator pb-3">
            <Modal.Heading className="text-base font-semibold text-foreground">页面已更新，请刷新</Modal.Heading>
          </Modal.Header>

          <Modal.Body id="chunk-reload-prompt-desc" className="flex flex-col gap-3 py-3.5">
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
          </Modal.Body>

          <Modal.Footer className="border-t border-separator pt-3">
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
          </Modal.Footer>
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
