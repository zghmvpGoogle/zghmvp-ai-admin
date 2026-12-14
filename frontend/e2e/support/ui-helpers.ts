import { expect, type Locator, type Page } from '@playwright/test'

/**
 * 打开 ProSelect 下拉面板并按选项值（data-key）选中目标项。
 */
export async function selectProOptionByValue(page: Page, trigger: Locator, value: string): Promise<void> {
  await expect(async () => {
    const openPopover = page.locator('[data-slot="select-popover"]:not([data-exiting="true"])')
    if ((await openPopover.count()) === 0) {
      await expect(page.locator('[data-slot="select-popover"]')).toHaveCount(0, { timeout: 2_000 })
      await expect(trigger).toBeVisible()
      await trigger.click()
    }
    const listbox = page.getByRole('listbox').last()
    await expect(listbox).toBeVisible({ timeout: 2_000 })
    const option = listbox.locator(`[role="option"][data-key="${value}"]`)
    await expect(option).toBeVisible({ timeout: 2_000 })
    await option.click()
  }).toPass({ timeout: 10_000, intervals: [250] })
  await expect(page.locator('[data-slot="select-popover"]')).toHaveCount(0, { timeout: 5_000 })
}

/**
 * 打开 ProSelect 下拉面板并按选项文本（子串或正则）选中目标项。
 */
export async function selectProOptionByText(page: Page, trigger: Locator, matcher: string | RegExp): Promise<void> {
  await expect(async () => {
    const openPopover = page.locator('[data-slot="select-popover"]:not([data-exiting="true"])')
    if ((await openPopover.count()) === 0) {
      await expect(page.locator('[data-slot="select-popover"]')).toHaveCount(0, { timeout: 2_000 })
      await expect(trigger).toBeVisible()
      await trigger.click()
    }
    const listbox = page.getByRole('listbox').last()
    await expect(listbox).toBeVisible({ timeout: 2_000 })
    const option =
      typeof matcher === 'string'
        ? listbox.locator('[role="option"]', { hasText: matcher }).first()
        : listbox.getByRole('option', { name: matcher }).first()
    await expect(option).toBeVisible({ timeout: 2_000 })
    await option.click()
  }).toPass({ timeout: 10_000, intervals: [250] })
  await expect(page.locator('[data-slot="select-popover"]')).toHaveCount(0, { timeout: 5_000 })
}

/**
 * 在真实浏览器中逐段填写 ProDateTimePicker（支持 YYYY-MM-DD、YYYY-MM-DDTHH:mm 与 YYYY-MM-DDTHH:mm:ss）。
 */
export async function fillProDateTimePicker(pickerLocator: Locator, value: string): Promise<void> {
  const match = /^(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2})(?::(\d{2}))?)?$/.exec(value.trim())
  if (!match) {
    throw new Error(`fillProDateTimePicker 仅支持 YYYY-MM-DD[THH:mm[:ss]]，收到：${value}`)
  }

  await expect(pickerLocator).toBeVisible()

  const segments: Array<[string, string | undefined]> = [
    ['year', match[1]],
    ['month', match[2]],
    ['day', match[3]],
    ['hour', match[4]],
    ['minute', match[5]],
    ['second', match[6]],
  ]

  for (const [segmentType, digits] of segments) {
    if (digits === undefined) {
      continue
    }
    const spinbutton = pickerLocator.locator(`[role="spinbutton"][data-type="${segmentType}"]`)
    if ((await spinbutton.count()) === 0) {
      if (segmentType === 'second') {
        continue
      }
      throw new Error(`在 ProDateTimePicker 中未找到分段 [data-type="${segmentType}"]`)
    }
    await spinbutton.focus()
    await spinbutton.pressSequentially(digits)
  }
}

/**
 * 通过键盘 Backspace 清空 ProDateTimePicker 指定分段（默认月份），触发不完整输入态（data-incomplete="true"）。
 */
export async function clearProDateSegment(
  pickerLocator: Locator,
  segmentType: 'year' | 'month' | 'day' | 'hour' | 'minute' | 'second' = 'month',
): Promise<void> {
  const spinbutton = pickerLocator.locator(`[role="spinbutton"][data-type="${segmentType}"]`)
  await expect(spinbutton).toBeVisible()
  await spinbutton.focus()
  const maxDeletes = segmentType === 'year' ? 4 : 2
  for (let idx = 0; idx < maxDeletes; idx += 1) {
    if ((await spinbutton.getAttribute('data-placeholder')) === 'true') {
      break
    }
    await spinbutton.press('Backspace')
  }
}

/**
 * 确保侧栏二级树形菜单中的指定父组处于展开状态。
 */
export async function ensureSidebarGroupExpanded(navLocator: Locator, groupName: string): Promise<void> {
  const groupButton = navLocator.getByRole('button', { name: groupName })
  await expect(groupButton).toBeVisible()
  if ((await groupButton.getAttribute('aria-expanded')) !== 'true') {
    await groupButton.click()
    await expect(groupButton).toHaveAttribute('aria-expanded', 'true')
  }
}

/**
 * 在侧栏二级树形菜单（含专注模式折叠图标轨 Popover）中自动展开所属父组后点击目标二级菜单项。
 */
export async function clickSidebarMenuLink(
  page: Page,
  navName: '租户工作区导航' | '平台管理导航',
  groupName: string,
  linkName: string,
): Promise<void> {
  const nav = page.getByRole('navigation', { name: navName })
  await expect(nav).toBeVisible()
  const navLink = nav.getByRole('link', { name: linkName })
  if (await navLink.isVisible()) {
    await navLink.click()
    return
  }
  const groupButton = nav.getByRole('button', { name: groupName })
  await expect(groupButton).toBeVisible()
  const popoverLink = page.getByRole('dialog', { name: groupName }).getByRole('link', { name: linkName })
  if (!(await popoverLink.isVisible())) {
    await groupButton.click()
  }
  const targetLink = navLink.or(popoverLink)
  await expect(targetLink).toBeVisible()
  await targetLink.click()
}
