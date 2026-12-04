import {
  Button,
  ButtonGroup,
  Card,
  Checkbox,
  Chip,
  FieldError,
  Input,
  Label,
  Popover,
  Table,
  TextField,
  ToggleButton,
  ToggleButtonGroup,
} from '@heroui/react'
import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'

import '../styles/index.css'

const SAMPLE_ROWS = [
  { id: 'row-1', name: '核心营收看板', owner: '张敏', status: '运行中' },
  { id: 'row-2', name: '留存分析报表', owner: '李明', status: '草稿' },
]

function BrandThemeHarness() {
  return (
    <main className="min-h-screen bg-background p-6 text-foreground">
      <div className="mx-auto flex max-w-4xl flex-col gap-4">
        <Card data-testid="brand-surface-card">
          <Card.Header>
            <div className="flex flex-wrap items-center justify-between gap-2">
              <Card.Title>极客蓝混合品牌主题校验夹具</Card.Title>
              <div className="flex items-center gap-2">
                <Chip color="accent" variant="soft" data-testid="brand-status-chip">
                  极客蓝混合主题
                </Chip>
                <Chip color="danger" variant="primary" data-testid="brand-danger-solid-chip">
                  高危告警
                </Chip>
              </div>
            </div>
            <Card.Description>仅用于 Playwright 运行时样式、焦点环与 Portal 弹层回归验证。</Card.Description>
          </Card.Header>
          <Card.Content className="gap-4">
            <div className="flex flex-wrap items-center gap-2">
              <Button variant="primary" data-testid="brand-primary-button">
                主按钮
              </Button>
              <Button variant="outline" data-testid="brand-outline-button">
                描边按钮
              </Button>
              <Button variant="danger" data-testid="brand-danger-button">
                危险按钮
              </Button>
              <Popover>
                <Button variant="secondary" data-testid="brand-popover-trigger">
                  打开弹层
                </Button>
                <Popover.Content data-testid="brand-popover-content">
                  <Popover.Dialog>
                    <Popover.Heading>Portal 主题校验</Popover.Heading>
                    <p className="mt-1 text-sm text-muted">弹层挂载在文档根节点，应随主题切换实时生效。</p>
                  </Popover.Dialog>
                </Popover.Content>
              </Popover>
            </div>

            <div className="flex flex-wrap items-start gap-4">
              <ButtonGroup variant="outline" data-testid="brand-button-group-horizontal">
                <Button data-testid="brand-bg-h-first">日</Button>
                <Button data-testid="brand-bg-h-middle">
                  <ButtonGroup.Separator />周
                </Button>
                <Button data-testid="brand-bg-h-last">
                  <ButtonGroup.Separator />月
                </Button>
              </ButtonGroup>

              <ButtonGroup size="sm" variant="outline" data-testid="brand-button-group-sm">
                <Button data-testid="brand-bg-sm-first">紧凑</Button>
                <Button data-testid="brand-bg-sm-last">
                  <ButtonGroup.Separator />
                  默认
                </Button>
              </ButtonGroup>

              <ButtonGroup size="lg" variant="outline" data-testid="brand-button-group-lg">
                <Button data-testid="brand-bg-lg-first">大号首项</Button>
                <Button data-testid="brand-bg-lg-middle">
                  <ButtonGroup.Separator />
                  大号中项
                </Button>
                <Button data-testid="brand-bg-lg-last">
                  <ButtonGroup.Separator />
                  大号尾项
                </Button>
              </ButtonGroup>

              <ButtonGroup orientation="vertical" variant="outline" data-testid="brand-button-group-vertical">
                <Button data-testid="brand-bg-v-first">上移</Button>
                <Button data-testid="brand-bg-v-last">
                  <ButtonGroup.Separator />
                  下移
                </Button>
              </ButtonGroup>

              <ButtonGroup variant="outline" data-testid="brand-button-group-single">
                <Button data-testid="brand-bg-single">单项组</Button>
              </ButtonGroup>
            </div>

            <div className="flex flex-wrap items-start gap-4">
              <ToggleButtonGroup selectionMode="single" defaultSelectedKeys={['day']} data-testid="brand-toggle-group">
                <ToggleButton id="day" data-testid="brand-tbg-first">
                  按日
                </ToggleButton>
                <ToggleButton id="week" data-testid="brand-tbg-middle">
                  <ToggleButtonGroup.Separator />
                  按周
                </ToggleButton>
                <ToggleButton id="month" data-testid="brand-tbg-last">
                  <ToggleButtonGroup.Separator />
                  按月
                </ToggleButton>
              </ToggleButtonGroup>

              <ToggleButtonGroup
                size="sm"
                selectionMode="single"
                defaultSelectedKeys={['s1']}
                data-testid="brand-toggle-group-sm"
              >
                <ToggleButton id="s1" data-testid="brand-tbg-sm-first">
                  图表
                </ToggleButton>
                <ToggleButton id="s2" data-testid="brand-tbg-sm-last">
                  <ToggleButtonGroup.Separator />
                  明细
                </ToggleButton>
              </ToggleButtonGroup>

              <ToggleButtonGroup
                size="lg"
                selectionMode="single"
                defaultSelectedKeys={['l1']}
                data-testid="brand-toggle-group-lg"
              >
                <ToggleButton id="l1" data-testid="brand-tbg-lg-first">
                  大号切换一
                </ToggleButton>
                <ToggleButton id="l2" data-testid="brand-tbg-lg-last">
                  <ToggleButtonGroup.Separator />
                  大号切换二
                </ToggleButton>
              </ToggleButtonGroup>

              <ToggleButtonGroup
                isDetached
                selectionMode="single"
                defaultSelectedKeys={['d1']}
                data-testid="brand-toggle-group-detached"
              >
                <ToggleButton id="d1" data-testid="brand-tbg-detached-first">
                  独立项
                </ToggleButton>
              </ToggleButtonGroup>
            </div>

            <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
              <TextField name="keyword">
                <Label>常规筛选</Label>
                <Input placeholder="输入关键字校验表单描边" data-testid="brand-field-input" />
              </TextField>

              <TextField isInvalid defaultValue="bad-code" name="tenantCode">
                <Label data-testid="brand-invalid-label">租户编码</Label>
                <Input data-testid="brand-invalid-input" />
                <FieldError data-testid="brand-field-error">租户编码仅支持小写字母与数字</FieldError>
              </TextField>
            </div>
          </Card.Content>
        </Card>

        <Table data-testid="brand-table">
          <Table.ScrollContainer>
            <Table.Content
              aria-label="主题校验数据表"
              selectionMode="multiple"
              defaultSelectedKeys={new Set(['row-1'])}
            >
              <Table.Header>
                <Table.Column className="w-10">
                  <Checkbox aria-label="全选" slot="selection">
                    <Checkbox.Control>
                      <Checkbox.Indicator />
                    </Checkbox.Control>
                  </Checkbox>
                </Table.Column>
                <Table.Column isRowHeader>报表名称</Table.Column>
                <Table.Column>负责人</Table.Column>
                <Table.Column>状态</Table.Column>
              </Table.Header>
              <Table.Body>
                {SAMPLE_ROWS.map((row) => (
                  <Table.Row key={row.id} id={row.id} data-testid={`brand-table-${row.id}`}>
                    <Table.Cell>
                      <Checkbox aria-label={`选择 ${row.name}`} slot="selection">
                        <Checkbox.Control>
                          <Checkbox.Indicator />
                        </Checkbox.Control>
                      </Checkbox>
                    </Table.Cell>
                    <Table.Cell data-testid={`brand-table-${row.id}-cell`}>{row.name}</Table.Cell>
                    <Table.Cell>{row.owner}</Table.Cell>
                    <Table.Cell>{row.status}</Table.Cell>
                  </Table.Row>
                ))}
              </Table.Body>
            </Table.Content>
          </Table.ScrollContainer>
        </Table>
      </div>
    </main>
  )
}

const rootElement = document.getElementById('root')
if (!rootElement) throw new Error('缺少 #root 挂载节点')

createRoot(rootElement).render(
  <StrictMode>
    <BrandThemeHarness />
  </StrictMode>,
)
