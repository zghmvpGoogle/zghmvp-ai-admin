import { createFileRoute } from '@tanstack/react-router'

export const Route = createFileRoute('/_platform/platform/')({
  component: () => <main className="min-h-screen bg-background p-6 text-foreground">平台管理工作区</main>,
})
