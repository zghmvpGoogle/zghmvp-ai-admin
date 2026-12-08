import { Button, Modal } from '@heroui/react'
import { useState } from 'react'

import type { OpsHealthComponentRead, OpsMetricScalar, OpsOpenAlertRead } from '@/api/generated/model'
import { ProChip, ProStatusDot } from '@/components/common/ProChip'
import {
  formatOpsMetricScalar,
  isMonospaceOpsMetricKey,
  OPS_ALERT_SEVERITY_META,
  OPS_HEALTH_STATUS_META,
  resolveOpsCategoryLabel,
  resolveOpsComponentCategoryLabel,
  resolveOpsMetricLabel,
} from '@/features/ops/constants'
import { formatDateTime } from '@/lib/format'

export type OpsDetailTarget =
  { kind: 'component'; component: OpsHealthComponentRead } | { kind: 'alert'; alert: OpsOpenAlertRead }

export interface OpsDetailModalProps {
  target: OpsDetailTarget | null
  onClose: () => void
}

function MetricEntriesList({
  entries,
  emptyText,
}: {
  entries: ReadonlyArray<readonly [string, OpsMetricScalar | null]>
  emptyText: string
}) {
  if (entries.length === 0) {
    return <p className="py-4 text-center text-xs text-muted">{emptyText}</p>
  }

  return (
    <div className="overflow-hidden rounded-md border border-separator">
      <dl className="divide-y divide-separator text-xs">
        {entries.map(([key, rawValue]) => {
          const isMono = isMonospaceOpsMetricKey(key)
          return (
            <div
              key={key}
              className="grid grid-cols-1 gap-1 bg-surface px-3 py-2.5 sm:grid-cols-[180px_minmax(0,1fr)] sm:items-center sm:gap-3"
            >
              <dt className="font-medium text-muted">{resolveOpsMetricLabel(key)}</dt>
              <dd
                className={`break-words text-foreground ${isMono ? 'font-mono' : 'tabular-nums'}`}
                data-testid={`ops-detail-metric-${key}`}
              >
                {formatOpsMetricScalar(key, rawValue)}
              </dd>
            </div>
          )
        })}
      </dl>
    </div>
  )
}

export function OpsDetailModal({ target, onClose }: OpsDetailModalProps) {
  const [retainedTarget, setRetainedTarget] = useState<OpsDetailTarget | null>(target)
  if (target !== null && target !== retainedTarget) {
    setRetainedTarget(target)
  }

  const isOpen = target !== null
  const displayTarget = target ?? retainedTarget

  const headingText =
    displayTarget?.kind === 'component'
      ? `组件指标详情 · ${displayTarget.component.label}`
      : displayTarget?.kind === 'alert'
        ? `告警详情 · ${displayTarget.alert.title}`
        : '运维详情'

  const scalarEntries: ReadonlyArray<readonly [string, OpsMetricScalar | null]> =
    displayTarget?.kind === 'component'
      ? Object.entries(displayTarget.component.metrics ?? {})
      : displayTarget?.kind === 'alert'
        ? Object.entries(displayTarget.alert.detail ?? {})
        : []

  return (
    <Modal.Backdrop
      isOpen={isOpen}
      onOpenChange={(open) => {
        if (!open) {
          onClose()
        }
      }}
    >
      <Modal.Container placement="center" scroll="inside">
        <Modal.Dialog
          data-testid="ops-detail-modal"
          className="flex max-h-[min(85dvh,840px)] w-full max-w-[600px] flex-col"
        >
          <Modal.CloseTrigger aria-label="关闭运维详情弹窗" />
          <Modal.Header className="border-b border-separator pe-8 pb-3">
            <Modal.Heading className="text-base font-semibold text-foreground">{headingText}</Modal.Heading>
          </Modal.Header>

          <Modal.Body className="flex flex-1 flex-col gap-3 overflow-y-auto overscroll-contain py-3">
            {displayTarget?.kind === 'component' ? (
              <>
                <div className="flex flex-wrap items-center gap-2 rounded-md border border-separator bg-surface-secondary px-3 py-2.5">
                  <ProStatusDot
                    tone={OPS_HEALTH_STATUS_META[displayTarget.component.status].dotTone}
                    label={OPS_HEALTH_STATUS_META[displayTarget.component.status].label}
                  />
                  <span className="h-3.5 w-px bg-separator" aria-hidden="true" />
                  <ProChip tone="default">{resolveOpsComponentCategoryLabel(displayTarget.component.key)}</ProChip>
                  <span className="font-mono text-xs text-muted">{displayTarget.component.key}</span>
                </div>

                <div className="flex flex-col gap-1">
                  <span className="text-xs font-medium text-muted">状态摘要</span>
                  <p className="rounded-md border border-separator bg-surface px-3 py-2 text-xs leading-relaxed text-foreground">
                    {displayTarget.component.summary}
                  </p>
                </div>

                <div className="flex flex-col gap-1.5">
                  <span className="text-xs font-medium text-muted">只读观测指标</span>
                  <MetricEntriesList entries={scalarEntries} emptyText="该组件未返回附加结构化指标" />
                </div>
              </>
            ) : null}

            {displayTarget?.kind === 'alert' ? (
              <>
                <div className="flex flex-wrap items-center gap-2 rounded-md border border-separator bg-surface-secondary px-3 py-2.5">
                  <ProStatusDot
                    tone={OPS_ALERT_SEVERITY_META[displayTarget.alert.severity].dotTone}
                    label={OPS_ALERT_SEVERITY_META[displayTarget.alert.severity].label}
                  />
                  <span className="h-3.5 w-px bg-separator" aria-hidden="true" />
                  <ProChip tone={OPS_ALERT_SEVERITY_META[displayTarget.alert.severity].chipTone}>
                    {resolveOpsCategoryLabel(displayTarget.alert.category)}
                  </ProChip>
                  <span className="font-mono text-xs break-all text-muted">{displayTarget.alert.alert_key}</span>
                </div>

                <div className="overflow-hidden rounded-md border border-separator">
                  <dl className="divide-y divide-separator text-xs">
                    <div className="grid grid-cols-1 gap-1 bg-surface px-3 py-2 sm:grid-cols-[180px_minmax(0,1fr)] sm:items-center sm:gap-3">
                      <dt className="font-medium text-muted">首次触发时间</dt>
                      <dd className="text-foreground tabular-nums">
                        {formatDateTime(displayTarget.alert.first_seen_at)}
                      </dd>
                    </div>
                    <div className="grid grid-cols-1 gap-1 bg-surface px-3 py-2 sm:grid-cols-[180px_minmax(0,1fr)] sm:items-center sm:gap-3">
                      <dt className="font-medium text-muted">最近命中时间</dt>
                      <dd className="text-foreground tabular-nums">
                        {formatDateTime(displayTarget.alert.last_seen_at)}
                      </dd>
                    </div>
                    <div className="grid grid-cols-1 gap-1 bg-surface px-3 py-2 sm:grid-cols-[180px_minmax(0,1fr)] sm:items-center sm:gap-3">
                      <dt className="font-medium text-muted">最近通知发送时间</dt>
                      <dd className="text-foreground tabular-nums">
                        {displayTarget.alert.last_notified_at
                          ? formatDateTime(displayTarget.alert.last_notified_at)
                          : '尚未发送外部通知'}
                      </dd>
                    </div>
                  </dl>
                </div>

                <div className="flex flex-col gap-1.5">
                  <span className="text-xs font-medium text-muted">告警现场标量明细</span>
                  <MetricEntriesList entries={scalarEntries} emptyText="该告警无附加标量明细" />
                </div>
              </>
            ) : null}
          </Modal.Body>

          <Modal.Footer className="flex justify-end border-t border-separator pt-3">
            <Button type="button" size="sm" variant="outline" onPress={onClose}>
              关闭
            </Button>
          </Modal.Footer>
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
