import { createFileRoute } from '@tanstack/react-router'

export const Route = createFileRoute('/_public/')({
  component: () => <main className="min-h-screen bg-background p-6 text-foreground">数据分析后台</main>,
})
