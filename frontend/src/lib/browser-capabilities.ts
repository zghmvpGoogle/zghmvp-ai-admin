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
  crypto: 'Web Crypto API（安全标识生成）',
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
  crypto?: unknown
}

export interface BrowserCapabilitiesResult {
  supported: boolean
  missing: BrowserCapabilityKey[]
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

  if (typeof env.crypto !== 'object' || env.crypto === null) {
    missing.push(BrowserCapability.crypto)
  }

  return {
    supported: missing.length === 0,
    missing,
  }
}
