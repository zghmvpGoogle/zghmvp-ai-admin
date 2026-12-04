import { Button, Card, Chip, Input } from '@heroui/react'
import { createFileRoute } from '@tanstack/react-router'

export const Route = createFileRoute('/')({
  component: IndexPlaceholder,
})

function IndexPlaceholder() {
  return (
    <main className="min-h-screen bg-background p-6 text-foreground">
      <Card className="mx-auto max-w-xl" data-testid="brand-surface-card">
        <Card.Header>
          <div className="flex items-center justify-between gap-2">
            <Card.Title>数据分析后台</Card.Title>
            <Chip color="accent" variant="soft" data-testid="brand-status-chip">
              极客蓝混合主题
            </Chip>
          </div>
          <Card.Description>设计令牌与 HeroUI v3 品牌主题基线已就绪。</Card.Description>
        </Card.Header>
        <Card.Content className="gap-3">
          <Input aria-label="主题校验输入框" placeholder="输入关键字校验表单令牌" data-testid="brand-field-input" />
          <div className="flex flex-wrap items-center gap-2">
            <Button variant="primary" data-testid="brand-primary-button">
              主按钮
            </Button>
            <Button variant="outline" data-testid="brand-outline-button">
              次按钮
            </Button>
          </div>
        </Card.Content>
      </Card>
    </main>
  )
}
