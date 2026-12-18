/**
 * 画布多光标实时协同浮层（BL-032C）。
 *
 * 渲染在 ReactFlow 视口内，通过屏幕坐标线性变换（tx + x * zoom, ty + y * zoom）
 * 使远程协作者光标在 8%–200% 任意缩放下均保持清晰恒定尺寸且与画布节点精确对齐。
 * 全程使用主题语义令牌（bg-overlay / text-foreground / var(--chart-N)），兼容亮暗模式与减弱动态偏好。
 */

import type { CrdtRemotePeer } from './crdt-collab-types'

export interface CollabCursorsOverlayProps {
  peers: readonly CrdtRemotePeer[]
  transform: readonly [number, number, number]
}

export function CollabCursorsOverlay({ peers, transform }: CollabCursorsOverlayProps) {
  const [tx, ty, zoom] = transform
  const visiblePeers = peers.filter((peer) => !peer.isSelf && peer.cursor !== null)
  if (visiblePeers.length === 0) {
    return null
  }

  return (
    <div
      aria-hidden="true"
      data-testid="collab-cursors-overlay"
      className="pointer-events-none absolute inset-0 z-15 overflow-hidden select-none"
    >
      {visiblePeers.map((peer) => {
        if (!peer.cursor) return null
        const screenX = tx + peer.cursor.x * zoom
        const screenY = ty + peer.cursor.y * zoom
        return (
          <div
            key={peer.connectionId}
            data-testid={`collab-cursor-${peer.employeeId}`}
            data-peer-name={peer.displayName}
            style={{
              transform: `translate3d(${String(Math.round(screenX))}px, ${String(Math.round(screenY))}px, 0)`,
            }}
            className="absolute top-0 left-0 transition-transform duration-75 ease-out will-change-transform motion-reduce:transition-none"
          >
            <svg width="16" height="18" viewBox="0 0 16 18" fill="none" className="drop-shadow-xs" aria-hidden="true">
              <path
                d="M1.5 1.5L6.2 15.6L8.7 10.1L14.2 7.8L1.5 1.5Z"
                fill={peer.tokenVar}
                stroke="var(--surface)"
                strokeWidth="1.5"
                strokeLinejoin="round"
              />
            </svg>
            <div
              className="ms-3 -mt-1 inline-flex max-w-36 items-center gap-1.5 rounded-full border border-separator bg-overlay/95 px-2 py-0.5 text-[11px] font-medium text-foreground shadow-overlay backdrop-blur-xs"
              style={{ borderColor: peer.tokenVar }}
            >
              <span
                className="size-1.5 shrink-0 rounded-full"
                style={{ backgroundColor: peer.tokenVar }}
                aria-hidden="true"
              />
              <span className="truncate">{peer.displayName}</span>
              {!peer.canEdit ? <span className="shrink-0 text-[10px] text-muted">只读</span> : null}
            </div>
          </div>
        )
      })}
    </div>
  )
}
