import { Button, Modal } from '@heroui/react'
import { PanelLeftClose, PanelLeftOpen } from 'lucide-react'
import { useEffect, useRef, useState } from 'react'

import { SidebarTreeMenu, type SidebarTreeMenuProps } from '@/components/common/SidebarTreeMenu'
import { useMediaQuery } from '@/hooks/useMediaQuery'

type NavigationProps = Omit<SidebarTreeMenuProps, 'collapsed'> & {
  /** 专注模式（如画布编辑器）：进入时自动收起至图标轨，离开时恢复之前状态 */
  focusMode?: boolean
}

function MobileNavigation(props: NavigationProps) {
  const [open, setOpen] = useState(false)
  return (
    <Modal isOpen={open} onOpenChange={setOpen}>
      <Button isIconOnly size="sm" variant="ghost" aria-label="打开导航菜单">
        <PanelLeftOpen className="size-4" aria-hidden="true" />
      </Button>
      <Modal.Backdrop>
        <Modal.Container placement="center" scroll="inside">
          <Modal.Dialog className="w-full max-w-[480px]">
            <Modal.CloseTrigger aria-label="关闭导航" />
            <Modal.Header>
              <Modal.Heading>{props.ariaLabel}</Modal.Heading>
            </Modal.Header>
            <Modal.Body>
              <SidebarTreeMenu
                {...props}
                collapsed={false}
                onNavigate={(path) => {
                  setOpen(false)
                  props.onNavigate(path)
                }}
              />
            </Modal.Body>
          </Modal.Dialog>
        </Modal.Container>
      </Modal.Backdrop>
    </Modal>
  )
}

export function useWorkspaceNavigation(props: NavigationProps) {
  const { focusMode = false, ...menuProps } = props
  const [collapsed, setCollapsed] = useState(focusMode)
  // 若直接从专注模式路由加载或刷新进入，离开专注模式时默认恢复为展开态侧栏
  const previousCollapsedRef = useRef<boolean | null>(focusMode ? false : null)
  const prevFocusModeRef = useRef(focusMode)
  const mobile = useMediaQuery('(width < 40rem)')

  useEffect(() => {
    if (focusMode === prevFocusModeRef.current) return
    prevFocusModeRef.current = focusMode
    if (focusMode) {
      setCollapsed((current) => {
        previousCollapsedRef.current = current
        return true
      })
    } else if (previousCollapsedRef.current !== null) {
      const restore = previousCollapsedRef.current
      previousCollapsedRef.current = null
      setCollapsed(restore)
    }
  }, [focusMode])

  if (mobile) {
    return { navigationToggle: <MobileNavigation {...menuProps} />, navigationSidebar: null }
  }

  return {
    navigationToggle: (
      <Button
        isIconOnly
        size="sm"
        variant="ghost"
        aria-label="侧边导航"
        aria-expanded={!collapsed}
        onPress={() => {
          setCollapsed((prev) => !prev)
        }}
      >
        {collapsed ? (
          <PanelLeftOpen className="size-4" aria-hidden="true" />
        ) : (
          <PanelLeftClose className="size-4" aria-hidden="true" />
        )}
      </Button>
    ),
    navigationSidebar: (
      <aside
        aria-label={menuProps.workspace === 'tenant' ? '租户工作区侧栏' : '平台管理侧栏'}
        className={`shrink-0 border-r border-separator bg-surface transition-[width] duration-200 motion-reduce:transition-none ${collapsed ? 'w-[56px]' : 'w-[204px]'}`}
      >
        <SidebarTreeMenu {...menuProps} collapsed={collapsed} />
      </aside>
    ),
  }
}
