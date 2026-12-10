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

// findBy*/waitFor 的墙钟等待预算（RTL 默认 1 秒），与 vite.config.ts 的 testTimeout 是同一套整应用测试预算。
// 大量用例挂载整个路由应用；与后端 pytest -n5 及其他 worktree 的测试同机运行时（load average 11–44，8 核），
// 实测单个用例整体最长约 6.8 秒（空闲时多在 1 秒内），1 秒的单次等待会因 CPU 被抢占而超时（#234）。
// 这里只放宽“正确状态允许多久出现”，不改断言；须低于 testTimeout。不要在单个用例里再加 timeout 或重试。
configure({ asyncUtilTimeout: 10_000 })
