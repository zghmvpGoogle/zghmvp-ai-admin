import { render, screen, cleanup, act } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, expect, it, vi } from 'vitest'
import { HeaderAccountMenu } from '@/features/session/components/HeaderAccountMenu'
import { UiDensityProvider } from '@/components/common/UiDensity'

afterEach(() => {
  cleanup()
  localStorage.clear()
})
function layout(accountId: string) {
  return (
    <UiDensityProvider accountId={accountId}>
      <HeaderAccountMenu
        displayName="测试"
        avatarLabel="测"
        testId="account"
        isLoggingOut={false}
        onNavigateProfile={vi.fn()}
        onLogout={vi.fn()}
      />
    </UiDensityProvider>
  )
}
it('账号菜单按账号保存界面密度，退出工作区后移除全局覆盖', async () => {
  const user = userEvent.setup()
  const page = render(layout('a'))
  await user.click(screen.getByTestId('account'))
  await user.click(screen.getByText('界面密度'))
  await user.click(await screen.findByText('紧凑'))
  expect(document.documentElement).toHaveAttribute('data-ui-density', 'compact')
  page.rerender(layout('b'))
  expect(document.documentElement).toHaveAttribute('data-ui-density', 'auto')
  page.rerender(layout('a'))
  expect(document.documentElement).toHaveAttribute('data-ui-density', 'compact')
  page.unmount()
  expect(document.documentElement).not.toHaveAttribute('data-ui-density')
})

it('跨标签页更新和清除密度时同步当前账号，忽略无效值', () => {
  const page = render(layout('a'))
  const root = document.documentElement
  function sync(value: string | null) {
    if (value === null) localStorage.removeItem('ui-density:a')
    else localStorage.setItem('ui-density:a', value)
    act(() => {
      window.dispatchEvent(new StorageEvent('storage', { key: 'ui-density:a', storageArea: localStorage }))
    })
  }
  sync('standard')
  expect(root).toHaveAttribute('data-ui-density', 'standard')
  sync('unknown')
  expect(root).toHaveAttribute('data-ui-density', 'auto')
  page.rerender(layout('b'))
  sync('compact')
  expect(root).toHaveAttribute('data-ui-density', 'auto')
  page.rerender(layout('a'))
  expect(root).toHaveAttribute('data-ui-density', 'compact')
  sync(null)
  expect(root).toHaveAttribute('data-ui-density', 'auto')
})
