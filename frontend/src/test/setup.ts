import { configure } from '@testing-library/react'
import '@testing-library/jest-dom/vitest'

if (typeof globalThis.ResizeObserver === 'undefined') {
  class ResizeObserverStub implements ResizeObserver {
    observe(): void {}
    unobserve(): void {}
    disconnect(): void {}
  }
  globalThis.ResizeObserver = ResizeObserverStub
}

if (typeof Element !== 'undefined' && typeof Element.prototype.getAnimations !== 'function') {
  Element.prototype.getAnimations = () => []
}

if (typeof globalThis.DOMMatrixReadOnly === 'undefined') {
  class DOMMatrixReadOnlyStub {
    a = 1
    b = 0
    c = 0
    d = 1
    e = 0
    f = 0
    m11 = 1
    m12 = 0
    m21 = 0
    m22 = 1
    m41 = 0
    m42 = 0
    constructor(init?: string | number[]) {
      if (Array.isArray(init) && init.length >= 6) {
        const [a, b, c, d, e, f] = init
        this.a = this.m11 = a ?? 1
        this.b = this.m12 = b ?? 0
        this.c = this.m21 = c ?? 0
        this.d = this.m22 = d ?? 1
        this.e = this.m41 = e ?? 0
        this.f = this.m42 = f ?? 0
      } else if (typeof init === 'string') {
        const values = init.match(/-?[\d.]+/g)?.map(Number)
        if (values && values.length >= 6) {
          this.a = this.m11 = values[0] ?? 1
          this.b = this.m12 = values[1] ?? 0
          this.c = this.m21 = values[2] ?? 0
          this.d = this.m22 = values[3] ?? 1
          this.e = this.m41 = values[4] ?? 0
          this.f = this.m42 = values[5] ?? 0
        }
      }
    }
  }
  globalThis.DOMMatrixReadOnly = DOMMatrixReadOnlyStub as unknown as typeof DOMMatrixReadOnly
}

// findBy*/waitFor 的墙钟等待预算（RTL 默认 1 秒），与 vite.config.ts 的 testTimeout 是同一套整应用测试预算。
// 大量用例挂载整个路由应用；与后端 pytest -n5 及其他 worktree 的测试同机运行时（load average 11–44，8 核），
// 实测单个用例整体最长约 6.8 秒（空闲时多在 1 秒内），1 秒的单次等待会因 CPU 被抢占而超时（#234）。
// 这里只放宽“正确状态允许多久出现”，不改断言；须低于 testTimeout。不要在单个用例里再加 timeout 或重试。
configure({ asyncUtilTimeout: 10_000 })
