import { Button, Modal } from '@heroui/react'
import { PanelLeftClose, PanelLeftOpen } from 'lucide-react'
import { useState } from 'react'

import { SidebarTreeMenu, type SidebarTreeMenuProps } from '@/components/common/SidebarTreeMenu'
import { useMediaQuery } from '@/hooks/useMediaQuery'

type NavigationProps = Omit<SidebarTreeMenuProps, 'collapsed'>

function MobileNavigation(props: NavigationProps) {
  const [open, setOpen] = useState(false)
  return (
    <Modal isOpen={open} onOpenChange={setOpen}>
      <Button isIconOnly size="sm" variant="ghost" aria-label="展开侧边导航">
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
  const [collapsed, setCollapsed] = useState(false)
  const mobile = useMediaQuery('(width < 40rem)')
  if (mobile) {
    return { navigationToggle: <MobileNavigation {...props} />, navigationSidebar: null }
  }

  return {
    navigationToggle: (
      <Button
        isIconOnly
        size="sm"
        variant="ghost"
        aria-label={collapsed ? '展开侧边导航' : '收起侧边导航'}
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
        aria-label={props.workspace === 'tenant' ? '租户工作区侧栏' : '平台管理侧栏'}
        className={`shrink-0 border-r border-separator bg-surface transition-[width] duration-200 motion-reduce:transition-none ${collapsed ? 'w-[56px]' : 'w-[204px]'}`}
      >
        <SidebarTreeMenu {...props} collapsed={collapsed} />
      </aside>
    ),
  }
}
