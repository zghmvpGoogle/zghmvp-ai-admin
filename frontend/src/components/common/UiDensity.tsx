import { createContext, useContext, useLayoutEffect, useSyncExternalStore, type ReactNode } from 'react'

export const densityLabels = { auto: '自动', standard: '标准', compact: '紧凑' } as const
export type UiDensity = keyof typeof densityLabels

export function isUiDensity(value: unknown): value is UiDensity {
  return value === 'auto' || value === 'standard' || value === 'compact'
}

const Context = createContext<{ density: UiDensity; choose: (value: UiDensity) => void } | null>(null)
export function useUiDensity() {
  return useContext(Context)
}

// storage 事件只发往其他标签页，当前页的菜单变更单独通知。
const changeEvent = 'ui-density-change'
function subscribe(notify: () => void) {
  window.addEventListener('storage', notify)
  window.addEventListener(changeEvent, notify)
  return () => {
    window.removeEventListener('storage', notify)
    window.removeEventListener(changeEvent, notify)
  }
}

/** 平台与租户共用账号偏好。挂到文档根，弹层也能继承。 */
export function UiDensityProvider({ accountId, children }: { accountId?: string; children: ReactNode }) {
  const key = accountId ? 'ui-density:' + accountId : undefined
  const density = useSyncExternalStore(subscribe, (): UiDensity => {
    const value = key && localStorage.getItem(key)
    return isUiDensity(value) ? value : 'auto'
  })
  useLayoutEffect(() => {
    const root = document.documentElement
    root.dataset.uiDensity = density
    return () => {
      delete root.dataset.uiDensity
    }
  }, [density])

  function choose(next: UiDensity) {
    if (!key) return
    localStorage.setItem(key, next)
    window.dispatchEvent(new Event(changeEvent))
  }

  return (
    <Context.Provider value={key ? { density, choose } : null}>
      <div className="flex min-h-screen flex-col bg-background text-foreground">{children}</div>
    </Context.Provider>
  )
}
