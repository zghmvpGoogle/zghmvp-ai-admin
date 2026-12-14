import {
  Button,
  ButtonGroup,
  Card,
  Checkbox,
  Chip,
  FieldError,
  Input,
  InputGroup,
  Label,
  Pagination,
  Popover,
  Table,
  TextField,
  ToggleButton,
  ToggleButtonGroup,
} from '@heroui/react'
import { Search } from 'lucide-react'
import { StrictMode, useState } from 'react'
import { createRoot } from 'react-dom/client'

import { ProRadioGroup } from '@/components/common/ProRadioGroup'
import { ProSelect } from '@/components/common/ProSelect'
import { QueryFilter } from '@/components/common/QueryFilter'
import '@/styles/index.css'

const SAMPLE_ROWS = [
  { id: 'row-1', name: '核心营收看板', owner: '张敏', status: '运行中' },
  { id: 'row-2', name: '留存分析报表', owner: '李明', status: '草稿' },
]

function BrandThemeHarness() {
  const [narrowSelectVal, setNarrowSelectVal] = useState('long-option')
  const [compactSelectVal, setCompactSelectVal] = useState('compact-long')
  const [filterStatus, setFilterStatus] = useState('active')
  const [pageSizeVal, setPageSizeVal] = useState('20')
  const [unitVal, setUnitVal] = useState('999999999999999999999999')
  const [radioHorizontalVal, setRadioHorizontalVal] = useState('standard')
  const [radioVerticalVal, setRadioVerticalVal] = useState('dept')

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

        <Card data-testid="brand-controls-audit-card">
          <Card.Header>
            <Card.Title>控件防重叠与 32px 统一密度夹具</Card.Title>
            <Card.Description>
              校验 ProSelect 窄宽防重叠、QueryFilter 与分页器 32px 统一高度、InputGroup 内嵌单位后缀不重叠。
            </Card.Description>
          </Card.Header>
          <Card.Content className="flex flex-col gap-4">
            <div className="flex flex-wrap items-end gap-3">
              <div className="w-[160px]">
                <ProSelect
                  aria-label="窄宽度长文案下拉"
                  data-testid="audit-select-md"
                  clearable
                  value={narrowSelectVal}
                  onChange={setNarrowSelectVal}
                  options={[
                    {
                      value: 'long-option',
                      label: '华东财务审计与组织架构权限超级长选项标题',
                      meta: 'tenant:audit:read',
                    },
                  ]}
                />
              </div>

              <div className="w-[132px]">
                <ProSelect
                  aria-label="紧凑宽度长文案下拉"
                  data-testid="audit-select-sm"
                  size="sm"
                  clearable
                  value={compactSelectVal}
                  onChange={setCompactSelectVal}
                  options={[
                    {
                      value: 'compact-long',
                      label: '紧凑尺寸下拉防重叠超长文案校验项',
                      description: '附加描述不会泄漏进触发器',
                    },
                  ]}
                />
              </div>

              <InputGroup data-testid="audit-unit-group" className="w-40">
                <InputGroup.Input
                  data-testid="audit-unit-input"
                  aria-label="会话超时阈值"
                  type="text"
                  inputMode="numeric"
                  value={unitVal}
                  className="min-w-0 flex-1 tabular-nums"
                  onChange={(event) => {
                    setUnitVal(event.target.value)
                  }}
                />
                <InputGroup.Suffix
                  data-testid="audit-unit-suffix"
                  className="shrink-0 bg-surface-secondary px-2.5 text-xs text-muted select-none"
                >
                  分钟
                </InputGroup.Suffix>
              </InputGroup>

              <InputGroup data-testid="audit-search-group" className="w-56">
                <InputGroup.Prefix data-testid="audit-search-prefix" className="border-e-0 pe-0">
                  <Search className="size-3.5 text-muted" aria-hidden="true" />
                </InputGroup.Prefix>
                <InputGroup.Input
                  data-testid="audit-search-input"
                  aria-label="前置图标搜索输入"
                  type="text"
                  defaultValue="admin@company.example.com"
                />
              </InputGroup>
            </div>

            <div data-testid="audit-query-filter">
              <QueryFilter
                ariaLabel="密度校验筛选栏"
                onSearch={() => {}}
                onReset={() => {}}
                items={[
                  {
                    key: 'kw',
                    label: '关键字',
                    htmlFor: 'audit-filter-input',
                    content: (
                      <Input id="audit-filter-input" data-testid="audit-filter-input" placeholder="输入关键字" />
                    ),
                  },
                  {
                    key: 'status',
                    label: '状态',
                    htmlFor: 'audit-filter-select',
                    content: (
                      <ProSelect
                        id="audit-filter-select"
                        data-testid="audit-filter-select"
                        aria-label="状态筛选"
                        value={filterStatus}
                        onChange={setFilterStatus}
                        options={[
                          { value: '', label: '全部状态' },
                          { value: 'active', label: '启用中' },
                        ]}
                      />
                    ),
                  },
                ]}
              />
            </div>

            <div
              data-testid="audit-pagination-strip"
              className="flex flex-wrap items-center justify-between gap-3 rounded-md border border-separator px-3 py-2"
            >
              <ProSelect
                aria-label="每页条数"
                data-testid="audit-page-size-select"
                className="w-[120px] shrink-0"
                triggerClassName="tabular-nums"
                fullWidth={false}
                searchable={false}
                value={pageSizeVal}
                onChange={setPageSizeVal}
                options={[
                  { value: '20', label: '20 条/页' },
                  { value: '50', label: '50 条/页' },
                ]}
              />
              <Pagination data-testid="audit-pagination" className="w-auto max-w-full">
                <Pagination.Content className="flex-wrap">
                  <Pagination.Item>
                    <Pagination.Previous data-testid="audit-page-prev">
                      <Pagination.PreviousIcon />
                      <span>上一页</span>
                    </Pagination.Previous>
                  </Pagination.Item>
                  <Pagination.Item>
                    <Pagination.Link isActive data-testid="audit-page-1" className="tabular-nums">
                      1
                    </Pagination.Link>
                  </Pagination.Item>
                  <Pagination.Item>
                    <Pagination.Link data-testid="audit-page-2" className="tabular-nums">
                      2
                    </Pagination.Link>
                  </Pagination.Item>
                  <Pagination.Item>
                    <Pagination.Next data-testid="audit-page-next">
                      <span>下一页</span>
                      <Pagination.NextIcon />
                    </Pagination.Next>
                  </Pagination.Item>
                </Pagination.Content>
              </Pagination>
            </div>

            <div className="grid grid-cols-1 gap-4 rounded-md border border-separator p-3 sm:grid-cols-2">
              <div data-testid="audit-radio-horizontal">
                <ProRadioGroup
                  label="横向单选校验"
                  orientation="horizontal"
                  value={radioHorizontalVal}
                  onChange={setRadioHorizontalVal}
                  options={[
                    { value: 'standard', label: '标准开通' },
                    { value: 'custom', label: '定制开通' },
                  ]}
                />
              </div>
              <div data-testid="audit-radio-vertical">
                <ProRadioGroup
                  label="带描述卡片单选校验"
                  value={radioVerticalVal}
                  onChange={setRadioVerticalVal}
                  options={[
                    { value: 'dept', label: '本部门数据域', description: '仅可查看当前部门及其下级子节点记录' },
                    { value: 'all', label: '全租户数据域', description: '允许跨部门检索并汇总全部授权数据' },
                  ]}
                />
              </div>
            </div>
          </Card.Content>
        </Card>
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
