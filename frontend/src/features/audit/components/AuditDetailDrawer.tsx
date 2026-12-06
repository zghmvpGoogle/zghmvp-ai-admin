import { Button, Drawer } from '@heroui/react'

import type { AuditDetailItem, AuditOutcome, TenantAuditCategory } from '@/api/generated/model'
import { ProChip, ProStatusDot } from '@/components/common'
import { AUDIT_OUTCOME_META, TENANT_AUDIT_CATEGORY_LABELS } from '@/features/audit/constants'
import { EMPTY_DISPLAY, formatDateTime } from '@/lib/format'

export interface AuditDetailRecord {
  readonly id: string
  readonly occurredAt: string
  readonly category?: TenantAuditCategory
  readonly action: string
  readonly actionLabel: string
  readonly actorTypeLabel: string
  readonly actorPrimary: string
  readonly actorSecondary: string | null
  readonly targetType: string
  readonly targetId: string | null
  readonly outcome: AuditOutcome
  readonly deniedReason: string | null
  readonly reason?: string | null
  readonly requestId: string | null
  readonly clientIp?: string | null
  readonly detail: readonly AuditDetailItem[]
}

export interface AuditDetailDrawerProps {
  record: AuditDetailRecord | null
  onClose: () => void
}

export function AuditDetailDrawer({ record, onClose }: AuditDetailDrawerProps) {
  const outcomeMeta = record ? AUDIT_OUTCOME_META[record.outcome] : null

  return (
    <Drawer.Backdrop
      isOpen={record !== null}
      onOpenChange={(open) => {
        if (!open) {
          onClose()
        }
      }}
    >
      <Drawer.Content placement="right">
        <Drawer.Dialog className="w-full sm:w-[540px] sm:max-w-[92vw]">
          <Drawer.CloseTrigger aria-label="关闭审计明细抽屉" />
          <Drawer.Header className="border-b border-separator pb-4">
            <div className="flex flex-col gap-1 pr-6">
              <Drawer.Heading>审计日志明细</Drawer.Heading>
              {record ? (
                <p className="text-xs text-muted">
                  <span className="font-medium text-foreground">{record.actionLabel}</span>（
                  <span className="font-mono">{record.action}</span>）
                </p>
              ) : null}
            </div>
          </Drawer.Header>

          <Drawer.Body className="flex flex-col gap-4 py-4">
            {record !== null && outcomeMeta !== null ? (
              <>
                <section
                  aria-label="基础信息"
                  className="rounded-lg border border-separator bg-surface-secondary p-3.5"
                >
                  <h3 className="mb-3 text-xs font-semibold text-foreground">基础信息</h3>
                  <dl className="grid grid-cols-1 gap-x-4 gap-y-2.5 text-xs sm:grid-cols-2">
                    <div className="flex flex-col gap-0.5">
                      <dt className="text-muted">发生时间</dt>
                      <dd className="font-medium text-foreground tabular-nums">{formatDateTime(record.occurredAt)}</dd>
                    </div>

                    <div className="flex flex-col gap-0.5">
                      <dt className="text-muted">操作结果</dt>
                      <dd className="inline-flex items-center gap-2">
                        <ProStatusDot tone={outcomeMeta.dotTone} label="" />
                        <ProChip tone={outcomeMeta.chipTone}>{outcomeMeta.label}</ProChip>
                      </dd>
                    </div>

                    {record.category ? (
                      <div className="flex flex-col gap-0.5">
                        <dt className="text-muted">审计类别</dt>
                        <dd>
                          <ProChip tone="accent">{TENANT_AUDIT_CATEGORY_LABELS[record.category]}</ProChip>
                        </dd>
                      </div>
                    ) : null}

                    <div className="flex flex-col gap-0.5">
                      <dt className="text-muted">执行者类型</dt>
                      <dd className="text-foreground">{record.actorTypeLabel}</dd>
                    </div>

                    <div className="flex flex-col gap-0.5 sm:col-span-2">
                      <dt className="text-muted">执行者</dt>
                      <dd className="font-medium text-foreground">
                        {record.actorPrimary}
                        {record.actorSecondary ? (
                          <span className="ml-1.5 font-mono text-muted">（{record.actorSecondary}）</span>
                        ) : null}
                      </dd>
                    </div>

                    <div className="flex flex-col gap-0.5">
                      <dt className="text-muted">操作对象类型</dt>
                      <dd className="font-mono text-foreground">{record.targetType}</dd>
                    </div>

                    <div className="flex flex-col gap-0.5">
                      <dt className="text-muted">操作对象编号</dt>
                      <dd className="font-mono break-all text-foreground">{record.targetId ?? EMPTY_DISPLAY}</dd>
                    </div>

                    <div className="flex flex-col gap-0.5 sm:col-span-2">
                      <dt className="text-muted">请求编号</dt>
                      <dd className="font-mono break-all text-foreground">{record.requestId ?? EMPTY_DISPLAY}</dd>
                    </div>

                    {record.clientIp !== undefined ? (
                      <div className="flex flex-col gap-0.5">
                        <dt className="text-muted">客户端 IP</dt>
                        <dd className="font-mono text-foreground">{record.clientIp ?? EMPTY_DISPLAY}</dd>
                      </div>
                    ) : null}

                    {record.deniedReason ? (
                      <div className="flex flex-col gap-0.5 sm:col-span-2">
                        <dt className="text-muted">拒绝原因码</dt>
                        <dd className="font-mono text-danger">{record.deniedReason}</dd>
                      </div>
                    ) : null}

                    {record.reason ? (
                      <div className="flex flex-col gap-0.5 sm:col-span-2">
                        <dt className="text-muted">操作原因</dt>
                        <dd className="text-foreground">{record.reason}</dd>
                      </div>
                    ) : null}
                  </dl>
                </section>

                <section aria-label="审计明细字段" className="rounded-lg border border-separator bg-surface p-3.5">
                  <h3 className="mb-3 text-xs font-semibold text-foreground">明细字段（已按读时白名单复核与脱敏）</h3>
                  {record.detail.length === 0 ? (
                    <p className="py-4 text-center text-xs text-muted">无附加明细字段</p>
                  ) : (
                    <dl className="flex flex-col divide-y divide-separator text-xs">
                      {record.detail.map((item) => (
                        <div
                          key={item.key}
                          data-testid={`audit-detail-field-${item.key}`}
                          className="flex flex-col gap-1 py-2 sm:flex-row sm:items-start sm:justify-between sm:gap-4"
                        >
                          <dt className="shrink-0 font-medium text-muted">{item.label}</dt>
                          <dd className="break-all text-foreground sm:text-right">
                            {item.value !== null && item.value !== undefined && item.value !== ''
                              ? item.value
                              : EMPTY_DISPLAY}
                          </dd>
                        </div>
                      ))}
                    </dl>
                  )}
                </section>
              </>
            ) : null}
          </Drawer.Body>

          <Drawer.Footer className="border-t border-separator pt-4">
            <Button size="sm" variant="outline" onPress={onClose}>
              关闭
            </Button>
          </Drawer.Footer>
        </Drawer.Dialog>
      </Drawer.Content>
    </Drawer.Backdrop>
  )
}
