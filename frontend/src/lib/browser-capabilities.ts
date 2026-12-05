export const BrowserCapability = {
  webLocks: 'webLocks',
  broadcastChannel: 'broadcastChannel',
  fetch: 'fetch',
  abortController: 'abortController',
  crypto: 'crypto',
} as const

export type BrowserCapabilityKey = (typeof BrowserCapability)[keyof typeof BrowserCapability]

export const BROWSER_CAPABILITY_LABELS: Readonly<Record<BrowserCapabilityKey, string>> = {
  webLocks: 'Web Locks（跨标签页令牌刷新协调）',
  broadcastChannel: 'BroadcastChannel（跨标签页会话同步）',
  fetch: 'Fetch API（网络请求）',
  abortController: 'AbortController（请求取消控制）',
  crypto: 'Web Crypto API（crypto.randomUUID 安全标识生成）',
}

export interface BrowserCapabilityEnvironment {
  navigator?: {
    locks?: {
      request?: unknown
    }
  }
  BroadcastChannel?: unknown
  fetch?: unknown
  AbortController?: unknown
  crypto?: {
    randomUUID?: unknown
  } | null
}

export interface BrowserCapabilitiesResult {
  supported: boolean
  missing: BrowserCapabilityKey[]
}

export class BrowserCapabilityError extends Error {
  readonly missing: readonly BrowserCapabilityKey[]

  constructor(missing: readonly BrowserCapabilityKey[]) {
    const labels = missing.map((key) => BROWSER_CAPABILITY_LABELS[key]).join('、')
    super(`当前浏览器缺少必需能力（${labels}），请切换至受支持的现代浏览器后重试`)
    this.name = 'BrowserCapabilityError'
    this.missing = [...missing]
  }
}

export function checkBrowserCapabilities(env: BrowserCapabilityEnvironment = globalThis): BrowserCapabilitiesResult {
  const missing: BrowserCapabilityKey[] = []

  if (typeof env.navigator?.locks?.request !== 'function') {
    missing.push(BrowserCapability.webLocks)
  }

  if (typeof env.BroadcastChannel !== 'function') {
    missing.push(BrowserCapability.broadcastChannel)
  }

  if (typeof env.fetch !== 'function') {
    missing.push(BrowserCapability.fetch)
  }

  if (typeof env.AbortController !== 'function') {
    missing.push(BrowserCapability.abortController)
  }

  if (typeof env.crypto !== 'object' || env.crypto === null || typeof env.crypto.randomUUID !== 'function') {
    missing.push(BrowserCapability.crypto)
  }

  return {
    supported: missing.length === 0,
    missing,
  }
}

export function assertBrowserCapabilities(env: BrowserCapabilityEnvironment = globalThis): void {
  const result = checkBrowserCapabilities(env)
  if (!result.supported) {
    throw new BrowserCapabilityError(result.missing)
  }
}
