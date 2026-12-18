import { render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { useState } from 'react'

import { ProCheckbox } from '@/components/common/ProCheckbox'
import { ProDateTimePicker, ProMonthPicker } from '@/components/common/ProDateTimePicker'
import { ProNumberInput } from '@/components/common/ProNumberInput'
import { ProRadioGroup } from '@/components/common/ProRadioGroup'
import { ProSelect } from '@/components/common/ProSelect'

describe('Antd 风格通用表单与筛选控件套件', () => {
  test('ProSelect 支持受控选择、空值全选选项、禁用选项与可清空交互', async () => {
    const user = userEvent.setup()

    function Harness() {
      const [status, setStatus] = useState('')
      return (
        <div>
          <ProSelect
            id="demo-status"
            aria-label="状态筛选"
            value={status}
            clearable
            onChange={setStatus}
            options={[
              { value: '', label: '全部状态' },
              { value: 'active', label: '正常' },
              { value: 'disabled', label: '已停用' },
              { value: 'archived', label: '已归档（不可选）', disabled: true },
            ]}
          />
          <span data-testid="selected-status">{status || 'ALL'}</span>
        </div>
      )
    }

    render(<Harness />)

    const trigger = screen.getByRole('button', { name: /状态筛选/ })
    expect(trigger).toHaveTextContent('全部状态')

    await user.click(trigger)
    const listbox = await screen.findByRole('listbox')
    const archivedOption = within(listbox).getByRole('option', { name: '已归档（不可选）' })
    expect(archivedOption).toHaveAttribute('aria-disabled', 'true')

    await user.click(within(listbox).getByRole('option', { name: '正常' }))
    expect(screen.getByTestId('selected-status')).toHaveTextContent('active')
    expect(trigger).toHaveTextContent('正常')

    // 键盘 Backspace 清空恢复为全部状态
    trigger.focus()
    await user.keyboard('{Backspace}')
    expect(screen.getByTestId('selected-status')).toHaveTextContent('ALL')
  })

  test('ProSelect 当选项数超过 8 项时自动启用搜索过滤并匹配中文关键字', async () => {
    const user = userEvent.setup()
    const options = Array.from({ length: 10 }, (_, idx) => ({
      value: `dept-${String(idx + 1)}`,
      label: idx === 7 ? '华东财务审计部' : `业务运营分部 ${String(idx + 1)}`,
    }))

    function Harness() {
      const [dept, setDept] = useState('')
      return (
        <div>
          <ProSelect aria-label="选择部门" placeholder="请选择部门" value={dept} onChange={setDept} options={options} />
          <span data-testid="selected-dept">{dept}</span>
        </div>
      )
    }

    render(<Harness />)

    await user.click(screen.getByRole('button', { name: /选择部门/ }))
    const searchInput = await screen.findByRole('searchbox', { name: '搜索选项' })
    await user.type(searchInput, '财务审计')

    const listbox = screen.getByRole('listbox')
    expect(within(listbox).getAllByRole('option')).toHaveLength(1)
    await user.click(within(listbox).getByRole('option', { name: '华东财务审计部' }))

    expect(screen.getByTestId('selected-dept')).toHaveTextContent('dept-8')
  })

  test('ProSelect 为右侧箭头与清除按钮预留末端空间，富文本选项在触发器内仅单行截断回显 label', () => {
    render(
      <div>
        <ProSelect
          aria-label="权限码选择"
          data-testid="rich-select-md"
          clearable
          value="tenant:employee:read"
          onChange={() => {}}
          options={[
            {
              value: 'tenant:employee:read',
              label: '查看全部员工档案与组织架构详情权限',
              meta: 'tenant:employee:read',
              description: '组织与成员模块',
            },
          ]}
        />
        <ProSelect
          aria-label="紧凑选择"
          data-testid="rich-select-sm"
          size="sm"
          clearable
          value="opt-1"
          onChange={() => {}}
          options={[{ value: 'opt-1', label: '这是一个用于校验紧凑尺寸截断的超长选项名称', description: '附加说明' }]}
        />
      </div>,
    )

    const mdTrigger = screen.getByTestId('rich-select-md')
    expect(mdTrigger).toHaveClass('ui-field')
    expect(mdTrigger.className).toContain('pe-8')
    expect(mdTrigger.className).toContain('min-w-0')
    expect(mdTrigger).toHaveTextContent('查看全部员工档案与组织架构详情权限')
    expect(mdTrigger).not.toHaveTextContent('组织与成员模块')
    expect(mdTrigger).not.toHaveTextContent('tenant:employee:read')
    expect(within(mdTrigger).getByText('查看全部员工档案与组织架构详情权限')).toHaveAttribute(
      'title',
      '查看全部员工档案与组织架构详情权限',
    )
    expect(mdTrigger.querySelector('[data-slot="select-clear-button"]')).not.toBeNull()
    expect(mdTrigger.querySelector('[data-slot="select-default-indicator"]')).not.toBeNull()

    const smTrigger = screen.getByTestId('rich-select-sm')
    expect(smTrigger.className).toContain('ui-field--small')
    expect(smTrigger.className).toContain('pe-7')
    expect(smTrigger).not.toHaveTextContent('附加说明')
    expect(smTrigger.querySelector('[data-slot="select-clear-button"]')).not.toBeNull()
  })

  test('ProDateTimePicker 支持日历与中文时分选择、此刻/清空/确定按钮，以及部分删除分段后的不完整拦截态', async () => {
    const user = userEvent.setup()
    const incompleteHistory: boolean[] = []

    function Harness() {
      const [val, setVal] = useState('2028-06-15T18:30')
      const [incomplete, setIncomplete] = useState(false)
      return (
        <div>
          <ProDateTimePicker
            label="到期时间"
            value={val}
            onChange={setVal}
            onIncompleteChange={(flag) => {
              setIncomplete(flag)
              incompleteHistory.push(flag)
            }}
            data-testid="expiry-picker"
          />
          <span data-testid="picker-value">{val || 'EMPTY'}</span>
          <span data-testid="picker-incomplete">{String(incomplete)}</span>
        </div>
      )
    }

    render(<Harness />)

    // 打开弹窗修改小时为 09、分钟为 45 并点击确定
    await user.click(screen.getByRole('button', { name: /打开日期时间选择器/ }))
    const hourList = await screen.findByRole('listbox', { name: '选择小时' })
    await user.click(within(hourList).getByRole('option', { name: '09' }))
    const minuteList = screen.getByRole('listbox', { name: '选择分钟' })
    await user.click(within(minuteList).getByRole('option', { name: '45' }))
    await user.click(screen.getByRole('button', { name: '确定' }))

    expect(screen.getByTestId('picker-value')).toHaveTextContent('2028-06-15T09:45')
    expect(screen.getByTestId('picker-incomplete')).toHaveTextContent('false')

    // 键盘部分删除月份分段（06 → 占位符）：触发明确不完整态（绝不静默当作合法空值）
    const monthSpin = screen.getByRole('spinbutton', { name: /月/ })
    monthSpin.focus()
    await user.keyboard('{Backspace}')
    expect(screen.getByTestId('picker-incomplete')).toHaveTextContent('true')
    expect(screen.getByTestId('expiry-picker')).toHaveAttribute('data-incomplete', 'true')

    // 点击内置清空按钮后恢复干净空态（incomplete=false）
    await user.click(screen.getByRole('button', { name: '清空日期时间' }))
    expect(screen.getByTestId('picker-value')).toHaveTextContent('EMPTY')
    expect(screen.getByTestId('picker-incomplete')).toHaveTextContent('false')
    expect(incompleteHistory).toContain(true)

    // 点击“此刻”填入当前北京时间并关闭弹窗
    await user.click(screen.getByRole('button', { name: /打开日期时间选择器/ }))
    await user.click(await screen.findByRole('button', { name: '此刻' }))
    expect(screen.getByTestId('picker-value').textContent).toMatch(/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$/)
  })

  test('ProDateTimePicker mode="date" 与 ProMonthPicker 支持快捷选择今天与月份切换', async () => {
    const user = userEvent.setup()

    function Harness() {
      const [dateVal, setDateVal] = useState('')
      const [monthVal, setMonthVal] = useState('2026-08')
      return (
        <div>
          <ProDateTimePicker mode="date" aria-label="开始日期" value={dateVal} onChange={setDateVal} />
          <span data-testid="date-val">{dateVal || 'NONE'}</span>
          <ProMonthPicker aria-label="统计月份" value={monthVal} onChange={setMonthVal} />
          <span data-testid="month-val">{monthVal}</span>
        </div>
      )
    }

    render(<Harness />)

    await user.click(screen.getByRole('button', { name: /打开日期选择器/ }))
    await user.click(await screen.findByRole('button', { name: '今天' }))
    expect(screen.getByTestId('date-val').textContent).toMatch(/^\d{4}-\d{2}-\d{2}$/)

    await user.click(screen.getByRole('button', { name: '统计月份' }))
    await user.click(await screen.findByRole('button', { name: '上一年' }))
    await user.click(screen.getByRole('button', { name: '3月' }))
    expect(screen.getByTestId('month-val')).toHaveTextContent('2025-03')
  })

  test('ProCheckbox、ProRadioGroup、ProNumberInput 支持完整无障碍交互与步进控制', async () => {
    const user = userEvent.setup()

    function Harness() {
      const [checked, setChecked] = useState(false)
      const [radio, setRadio] = useState('mask')
      const [seconds, setSeconds] = useState<number | null>(5)
      return (
        <div>
          <ProCheckbox checked={checked} onChange={setChecked} label="含下级部门" />
          <ProRadioGroup
            label="可见级别"
            value={radio}
            onChange={setRadio}
            options={[
              { value: 'mask', label: '仅脱敏' },
              { value: 'hide', label: '完全隐藏' },
            ]}
          />
          <ProNumberInput aria-label="最短阅读时间" value={seconds} onChange={setSeconds} min={0} max={10} step={1} />
          <span data-testid="summary">{`${String(checked)}|${radio}|${String(seconds)}`}</span>
        </div>
      )
    }

    render(<Harness />)

    await user.click(screen.getByRole('checkbox', { name: '含下级部门' }))
    await user.click(screen.getByRole('radio', { name: '完全隐藏' }))
    await user.click(screen.getByRole('button', { name: '增加' }))

    expect(screen.getByTestId('summary')).toHaveTextContent('true|hide|6')
  })

  test('ProRadioGroup 普通模式与卡片描述模式均保持圆点与标签同行、描述位于同级外层', () => {
    const { container } = render(
      <div className="flex flex-col gap-4">
        <ProRadioGroup
          label="开通方式"
          orientation="horizontal"
          value="trial"
          onChange={() => {}}
          options={[
            { value: 'trial', label: '标准开通' },
            { value: 'enterprise', label: '定制开通' },
          ]}
        />
        <ProRadioGroup
          label="数据范围"
          value="dept"
          onChange={() => {}}
          options={[
            { value: 'dept', label: '本部门', description: '仅可访问所属部门及其下级数据' },
            { value: 'all', label: '全租户', description: '可访问当前租户全部部门数据' },
          ]}
        />
      </div>,
    )

    const radios = Array.from(container.querySelectorAll('[data-slot="radio"]'))
    expect(radios).toHaveLength(4)

    for (const radio of radios) {
      const content = radio.querySelector(':scope > [data-slot="radio-content"]')
      expect(content).not.toBeNull()
      const control = content?.querySelector('[data-slot="radio-control"]')
      const label = content?.querySelector('[data-slot="label"]')
      expect(control).not.toBeNull()
      expect(label).not.toBeNull()
      // 圆点控件必须位于标签之前（横向同行），绝不与 Radio.Content 纵向并列
      expect(radio.querySelector(':scope > [data-slot="radio-control"]')).toBeNull()
      if (!control || !label) {
        throw new Error('ProRadioGroup 缺少 radio-control 或 label')
      }
      expect(control.compareDocumentPosition(label) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    }

    // 卡片描述模式：描述为 Radio 直接子节点（与 Radio.Content 同级），避免拼入可访问名称且左对齐标签
    const describedRadios = radios.slice(2)
    for (const radio of describedRadios) {
      const content = radio.querySelector(':scope > [data-slot="radio-content"]')
      const desc = radio.querySelector(':scope > [data-slot="description"]')
      expect(desc).not.toBeNull()
      expect(content?.querySelector('[data-slot="description"]')).toBeNull()
    }
  })
})
