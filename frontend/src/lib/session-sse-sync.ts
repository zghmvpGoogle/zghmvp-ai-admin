import type { CurrentSessionResponse } from '@/api/generated/model'
import type { SseClient } from '@/lib/sse'

interface SessionSyncOptions {
  getLocalVersion: () => number
  canSync: () => boolean
  sync: () => Promise<CurrentSessionResponse>
  onSynced: (session: CurrentSessionResponse) => void
  onError: (error: unknown) => void
}

/** 每个工作区的第一次 ready 已由进入会话时的请求覆盖。重连和配置、权限变化才需要补拉。 */
export function subscribeSessionSync(client: SseClient, options: SessionSyncOptions): () => void {
  let lastReadyVersion: number | null = null
  let active: { localVersion: number; pending: boolean } | null = null

  async function resync(): Promise<void> {
    if (!options.canSync()) return
    const localVersion = options.getLocalVersion()
    if (active?.localVersion === localVersion) {
      // 当前请求可能已经取到旧快照，同一轮内的后续事件只需再拉一次。
      active.pending = true
      return
    }

    const run = { localVersion, pending: false }
    active = run
    const isCurrent = () => active === run && localVersion === options.getLocalVersion()
    const hasPendingChange = () => run.pending && isCurrent() && options.canSync()
    try {
      do {
        run.pending = false
        try {
          const session = await options.sync()
          if (isCurrent()) options.onSynced(session)
        } catch (error) {
          if (isCurrent()) options.onError(error)
        }
      } while (hasPendingChange())
    } finally {
      if (active === run) active = null
    }
  }

  const unsubscribePermissions = client.subscribe('permissions.changed', () => void resync())
  const unsubscribeConfig = client.subscribe('config.changed', () => void resync())
  const unsubscribeReady = client.subscribeResync(() => {
    const version = options.getLocalVersion()
    if (lastReadyVersion === version) void resync()
    else lastReadyVersion = version
  })
  return () => {
    active = null
    unsubscribeReady()
    unsubscribeConfig()
    unsubscribePermissions()
  }
}
