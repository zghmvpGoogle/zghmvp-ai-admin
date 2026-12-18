import { Button, Dropdown, Label } from '@heroui/react'
import { ChevronDown, Rows3, LogOut, Share2, User } from 'lucide-react'

import { densityLabels, isUiDensity, useUiDensity } from '@/components/common/UiDensity'

export interface HeaderAccountMenuProps {
  displayName: string
  subtitle?: string
  avatarLabel: string
  testId: string
  isLoggingOut: boolean
  onNavigateProfile: () => void
  onNavigateDelegations?: () => void
  onLogout: () => void
}

export function HeaderAccountMenu({
  displayName,
  subtitle,
  avatarLabel,
  testId,
  isLoggingOut,
  onNavigateProfile,
  onNavigateDelegations,
  onLogout,
}: HeaderAccountMenuProps) {
  const ui = useUiDensity()
  return (
    <Dropdown>
      <Button
        size="sm"
        variant="ghost"
        aria-label={`账号菜单：${displayName}`}
        data-testid={testId}
        className="h-auto gap-1.5 rounded-md border border-separator bg-surface-secondary px-1.5 py-1 text-left sm:gap-2 sm:px-2.5"
      >
        <span
          aria-hidden="true"
          className="flex size-6 shrink-0 items-center justify-center rounded-sm bg-accent-soft text-xs font-semibold text-accent-soft-foreground"
        >
          {avatarLabel}
        </span>
        <span className="hidden min-w-0 flex-col leading-tight sm:flex">
          <span className="max-w-20 truncate text-xs font-medium text-foreground md:max-w-24 lg:max-w-32">
            {displayName}
          </span>
          {subtitle ? (
            <span className="hidden max-w-32 truncate text-[11px] text-muted lg:block">{subtitle}</span>
          ) : null}
        </span>
        <ChevronDown className="size-3.5 shrink-0 text-muted" aria-hidden="true" />
      </Button>
      <Dropdown.Popover placement="bottom end">
        <Dropdown.Menu
          aria-label="个人账号菜单"
          onAction={(key) => {
            if (key === 'profile') {
              onNavigateProfile()
            } else if (key === 'delegations') {
              onNavigateDelegations?.()
            } else if (key === 'logout' && !isLoggingOut) {
              onLogout()
            }
          }}
        >
          <Dropdown.Item id="profile" textValue="个人中心">
            <User className="size-4 shrink-0 text-muted" aria-hidden="true" />
            <Label>个人中心</Label>
          </Dropdown.Item>
          {onNavigateDelegations ? (
            <Dropdown.Item id="delegations" textValue="我的委托">
              <Share2 className="size-4 shrink-0 text-muted" aria-hidden="true" />
              <Label>我的委托</Label>
            </Dropdown.Item>
          ) : null}
          {ui && (
            <Dropdown.SubmenuTrigger>
              <Dropdown.Item id="density" textValue="界面密度">
                <Rows3 className="size-4 shrink-0 text-muted" aria-hidden="true" />
                <Label>界面密度</Label>
                <span className="ms-auto text-xs text-muted">{densityLabels[ui.density]}</span>
                <Dropdown.SubmenuIndicator />
              </Dropdown.Item>
              <Dropdown.Popover>
                <Dropdown.Menu
                  aria-label="界面密度"
                  selectionMode="single"
                  disallowEmptySelection
                  selectedKeys={new Set([ui.density])}
                  onAction={(key) => {
                    if (isUiDensity(key)) ui.choose(key)
                  }}
                >
                  {Object.entries(densityLabels).map(([id, label]) => (
                    <Dropdown.Item key={id} id={id} textValue={label}>
                      <Dropdown.ItemIndicator />
                      <Label>{label}</Label>
                    </Dropdown.Item>
                  ))}
                </Dropdown.Menu>
              </Dropdown.Popover>
            </Dropdown.SubmenuTrigger>
          )}
          <Dropdown.Item id="logout" textValue="退出登录" variant="danger" isDisabled={isLoggingOut}>
            <LogOut className="size-4 shrink-0" aria-hidden="true" />
            <Label>{isLoggingOut ? '正在退出…' : '退出登录'}</Label>
          </Dropdown.Item>
        </Dropdown.Menu>
      </Dropdown.Popover>
    </Dropdown>
  )
}
