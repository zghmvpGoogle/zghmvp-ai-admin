import { Button, Dropdown, Label } from '@heroui/react'
import { ChevronDown, LogOut, Share2, User } from 'lucide-react'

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
  return (
    <Dropdown>
      <Button
        size="sm"
        variant="ghost"
        aria-label={`账号菜单：${displayName}`}
        data-testid={testId}
        className="h-auto min-h-8 gap-1.5 rounded-md border border-separator bg-surface-secondary px-1.5 py-1 text-left sm:gap-2 sm:px-2.5"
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
          <Dropdown.Item id="logout" textValue="退出登录" variant="danger" isDisabled={isLoggingOut}>
            <LogOut className="size-4 shrink-0" aria-hidden="true" />
            <Label>{isLoggingOut ? '正在退出…' : '退出登录'}</Label>
          </Dropdown.Item>
        </Dropdown.Menu>
      </Dropdown.Popover>
    </Dropdown>
  )
}
