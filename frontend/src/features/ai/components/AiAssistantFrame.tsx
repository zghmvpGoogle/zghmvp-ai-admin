import { Modal } from '@heroui/react'
import { useCallback, useState, type ReactNode } from 'react'
import { createPortal } from 'react-dom'

import { useMediaQuery } from '@/hooks/useMediaQuery'

/** 弹窗与侧栏共用挂载点，切换宽度时保留对话、输入和滚动位置。 */
export function AiAssistantFrame({
  children,
  open,
  onClose,
}: {
  children: ReactNode
  open: boolean
  onClose: () => void
}) {
  const compact = useMediaQuery('(width < 80rem)')
  const [host] = useState(() => {
    const element = document.createElement('div')
    element.className = 'flex min-h-0 flex-1 flex-col'
    return element
  })
  const attach = useCallback(
    (element: HTMLElement | null) => {
      element?.append(host)
    },
    [host],
  )
  const panel = (
    <aside
      ref={attach}
      aria-label="全局 AI 助手"
      data-ui-workbench=""
      data-testid="ai-assistant-sidebar"
      className="flex min-h-0 flex-1 flex-col overflow-y-auto bg-surface xl:sticky xl:top-[52px] xl:h-[calc(100dvh-52px)] xl:w-[328px] xl:flex-none xl:border-l xl:border-separator"
    />
  )
  return (
    <>
      {open &&
        (compact ? (
          <Modal.Backdrop
            isOpen
            onOpenChange={(next) => {
              if (!next) onClose()
            }}
          >
            <Modal.Container placement="center" scroll="inside">
              <Modal.Dialog
                aria-label="AI 助手"
                className="h-[min(85dvh,840px)] w-full max-w-[600px] rounded-lg bg-surface p-0"
              >
                {panel}
              </Modal.Dialog>
            </Modal.Container>
          </Modal.Backdrop>
        ) : (
          panel
        ))}
      {createPortal(children, host)}
    </>
  )
}
