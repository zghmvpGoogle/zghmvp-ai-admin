import type { SessionManager } from '@/lib/session-manager'

type WorkspaceSwitchGuard = () => Promise<void>

const guards = new Set<WorkspaceSwitchGuard>()
const canvasTenantOwnership = new WeakMap<SessionManager, { tenantId: string; canvasId: string }>()

/**
 * 注册工作区切换前置钩子（例如刷新防抖中的个人草稿）。
 * 返回取消注册函数。
 */
export function registerWorkspaceSwitchGuard(guard: WorkspaceSwitchGuard): () => void {
  guards.add(guard)
  return () => {
    guards.delete(guard)
  }
}

export type WorkspaceSwitchGuardResult = { ok: true } | { ok: false; message: string }

/**
 * 切换租户或工作区前依次执行全部前置钩子；任一失败即暂停切换并交由界面明确确认。
 */
export async function runWorkspaceSwitchGuards(): Promise<WorkspaceSwitchGuardResult> {
  for (const guard of [...guards]) {
    try {
      await guard()
    } catch (error: unknown) {
      return {
        ok: false,
        message: error instanceof Error && error.message ? error.message : '当前页面存在未同步修改，请确认后再切换。',
      }
    }
  }
  return { ok: true }
}

/**
 * 记录并校验 URL 中 canvas_id 的租户归属，防止切换租户后携带旧租户的 canvas_id 向新租户发请求。
 */
export function resolveScopedCanvasId(
  sessionManager: SessionManager,
  tenantId: string | null,
  canvasId?: string,
): { effectiveCanvasId?: string; staleCrossTenant: boolean } {
  if (!tenantId || !canvasId) {
    return { effectiveCanvasId: undefined, staleCrossTenant: false }
  }
  const tracked = canvasTenantOwnership.get(sessionManager)
  if (tracked && tracked.canvasId === canvasId && tracked.tenantId !== tenantId) {
    return { effectiveCanvasId: undefined, staleCrossTenant: true }
  }
  canvasTenantOwnership.set(sessionManager, { tenantId, canvasId })
  return { effectiveCanvasId: canvasId, staleCrossTenant: false }
}

export function clearScopedCanvasOwnership(sessionManager: SessionManager) {
  canvasTenantOwnership.delete(sessionManager)
}
