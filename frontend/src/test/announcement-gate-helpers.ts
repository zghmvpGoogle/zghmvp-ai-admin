/**
 * 受强制公告门禁约束的租户会话在发出非白名单请求前，先经白名单接口核对待处理公告（lib/announcement-gate）。
 * 不涉及门禁的会话用例以“无待处理公告”应答这次核对。
 */
export const PENDING_ANNOUNCEMENTS_PATH = '/api/v1/me/announcements/pending'

export function emptyPendingAnnouncementsResponse(): Response {
  return new Response(
    JSON.stringify({
      server_now: new Date().toISOString(),
      urgent_pending: [],
      important_unread: [],
      active_banners: [],
    }),
    { status: 200, headers: { 'Content-Type': 'application/json' } },
  )
}
