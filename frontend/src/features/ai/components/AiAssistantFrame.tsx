import { Modal } from '@heroui/react'
import type { ReactNode } from 'react'

import { useMediaQuery } from '@/hooks/useMediaQuery'

/** 宽屏保留工作区侧栏，窄屏由弹窗管理焦点、遮罩和退出。 */
export function AiAssistantFrame({
  children,
  onClose,
  loading = false,
}: {
  children: ReactNode
  onClose: () => void
  loading?: boolean
}) {
  const compact = useMediaQuery('(width < 80rem)')
  const panel = (
    <aside
      aria-label="全局 AI 助手"
      data-testid={loading ? undefined : 'ai-assistant-sidebar'}
      className="flex min-h-0 flex-1 flex-col overflow-y-auto bg-surface xl:sticky xl:top-[52px] xl:h-[calc(100dvh-52px)] xl:w-[328px] xl:flex-none xl:border-l xl:border-separator"
    >
      {children}
    </aside>
  )
  if (!compact) return panel

  return (
    <Modal.Backdrop
      isOpen
      onOpenChange={(open) => {
        if (!open) onClose()
      }}
    >
      <Modal.Container placement="center" scroll="inside">
        <Modal.Dialog aria-label="AI 助手" className="h-[min(85dvh,840px)] w-full max-w-[600px] p-0">
          {panel}
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
