import { Card } from '@heroui/react'
import { BarChart3 } from 'lucide-react'
import type { ReactNode } from 'react'

export interface AuthPageShellProps {
  title: string
  description?: string
  children: ReactNode
  footer?: ReactNode
}

export function AuthPageShell({ title, description, children, footer }: AuthPageShellProps) {
  return (
    <main className="flex min-h-screen flex-col items-center justify-center bg-background px-4 py-10 text-foreground">
      <div className="w-full max-w-[408px]">
        <header className="mb-6 flex items-center justify-center gap-2.5">
          <div
            aria-hidden="true"
            className="flex size-9 shrink-0 items-center justify-center rounded-md bg-accent text-accent-foreground shadow-sm"
          >
            <BarChart3 className="size-5" />
          </div>
          <div className="flex flex-col">
            <span className="text-base leading-tight font-semibold tracking-tight text-foreground">数据分析后台</span>
            <span className="text-xs leading-tight text-muted">企业级多租户数据分析与管理平台</span>
          </div>
        </header>

        <Card className="w-full p-6 shadow-surface">
          <Card.Header className="flex flex-col gap-1 p-0">
            <Card.Title className="text-base font-semibold text-foreground">{title}</Card.Title>
            {description ? (
              <Card.Description className="text-xs leading-5 text-muted">{description}</Card.Description>
            ) : null}
          </Card.Header>

          <Card.Content className="mt-5 flex flex-col gap-4 p-0">{children}</Card.Content>

          {footer ? (
            <Card.Footer className="mt-5 flex flex-col gap-2 border-t border-separator p-0 pt-4">{footer}</Card.Footer>
          ) : null}
        </Card>
      </div>
    </main>
  )
}
