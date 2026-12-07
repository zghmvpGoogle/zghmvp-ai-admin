import { screen, within } from '@testing-library/react'
import type { UserEvent } from '@testing-library/user-event'

type NameMatcher = string | RegExp

/**
 * 打开 ProSelect 下拉面板并返回列表容器（role="listbox"）。
 */
export async function openProSelectListbox(user: UserEvent, trigger: HTMLElement): Promise<HTMLElement> {
  await user.click(trigger)
  return screen.findByRole('listbox')
}

/**
 * 点击 ProSelect 触发按钮并选择指定文本的选项。
 */
export async function selectProOption(user: UserEvent, trigger: HTMLElement, optionName: NameMatcher): Promise<void> {
  const listbox = await openProSelectListbox(user, trigger)
  await user.click(within(listbox).getByRole('option', { name: optionName }))
}

/**
 * 通过键盘逐段填写 ProDateTimePicker（支持 `YYYY-MM-DD` 与 `YYYY-MM-DDTHH:mm`）。
 * 传入控件对应的 `role="group"` 容器（例如 `getByRole('group', { name: '开始日期' })`）。
 */
export async function fillProDateTimePicker(user: UserEvent, groupElement: HTMLElement, value: string): Promise<void> {
  const match = /^(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2}))?$/.exec(value.trim())
  if (!match) {
    throw new Error(`fillProDateTimePicker 仅支持 YYYY-MM-DD 或 YYYY-MM-DDTHH:mm，收到：${value}`)
  }

  const segments: Array<[string, string | undefined]> = [
    ['year', match[1]],
    ['month', match[2]],
    ['day', match[3]],
    ['hour', match[4]],
    ['minute', match[5]],
  ]

  for (const [segmentType, digits] of segments) {
    if (digits === undefined) {
      continue
    }
    const spinbutton = groupElement.querySelector<HTMLElement>(`[role="spinbutton"][data-type="${segmentType}"]`)
    if (!spinbutton) {
      throw new Error(`在 ProDateTimePicker 中未找到分段 [data-type="${segmentType}"]`)
    }
    spinbutton.focus()
    await user.keyboard(digits)
  }
}

/**
 * 清空 ProDateTimePicker 指定分段（默认清空月份），用于触发真实的不完整输入态（data-incomplete="true"）。
 */
export async function clearProDateSegment(
  user: UserEvent,
  groupElement: HTMLElement,
  segmentType: 'year' | 'month' | 'day' | 'hour' | 'minute' = 'month',
): Promise<void> {
  const spinbutton = groupElement.querySelector<HTMLElement>(`[role="spinbutton"][data-type="${segmentType}"]`)
  if (!spinbutton) {
    throw new Error(`在 ProDateTimePicker 中未找到分段 [data-type="${segmentType}"]`)
  }
  spinbutton.focus()
  const maxDeletes = segmentType === 'year' ? 4 : 2
  for (let idx = 0; idx < maxDeletes; idx += 1) {
    if (spinbutton.getAttribute('data-placeholder') === 'true') {
      break
    }
    await user.keyboard('{Backspace}')
  }
}
