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

// findBy*/waitFor 的墙钟等待预算（默认 1 秒）。大量用例挂载整个路由应用，冷启动在空闲机器上约 0.2 秒，
// 但与后端 pytest -n5、其他 E2E 同时运行时 CPU 被抢占，启动与弹窗打开会超过 1 秒（#234）。
// 这里只放宽“正确状态允许多久出现”，不改变断言内容；须低于 Vitest 默认 testTimeout（5 秒），
// 不要在单个用例里再加 timeout 或重试。
configure({ asyncUtilTimeout: 3000 })
