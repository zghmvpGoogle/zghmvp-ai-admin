import { Alert, Button, Modal, Spinner } from '@heroui/react'
import { ChevronDown, ChevronRight, Clock, ShieldCheck } from 'lucide-react'
import { useState } from 'react'

import type {
  EffectiveDomainTrace,
  EffectiveGrantSourceItem,
  EffectiveGrantSuppressionItem,
} from '@/api/generated/model'
import { ProChip } from '@/components/common/ProChip'
import {
  EFFECTIVE_SOURCE_TYPE_META,
  GRANT_FIELD_LEVEL_LABELS,
  SUPPRESSION_REASON_LABELS,
} from '@/features/grants/constants'
import { useEmployeeEffectivePermissionsQuery } from '@/features/grants/hooks'
import { formatDateTime, formatRemainingDuration } from '@/lib/format'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export interface EffectivePermissionsDrawerProps {
  employeeId: string | null
  sessionManager?: SessionManager
  onClose: () => void
}

function formatSourceLabel(source: EffectiveGrantSourceItem): string {
  const base = EFFECTIVE_SOURCE_TYPE_META[source.source_type]?.label ?? source.source_type
  const details: string[] = []
  if (source.source_type === 'role' && source.role) {
    details.push(source.role.name)
  } else if (source.source_type === 'group_role') {
    const groupName = source.group?.name ?? ''
    const roleName = source.role?.name ?? ''
    if (groupName || roleName) {
      details.push([groupName, roleName].filter(Boolean).join(' · '))
    }
  } else if (source.source_type === 'delegation' && source.delegator) {
    details.push(`委托人：${source.delegator.display_name}`)
  }
  if (source.expires_at) {
    details.push(`到期：${formatDateTime(source.expires_at)}`)
  }
  return details.length > 0 ? `${base}（${details.join('，')}）` : base
}

function formatSuppressionLabel(item: EffectiveGrantSuppressionItem): string {
  const base = SUPPRESSION_REASON_LABELS[item.reason] ?? `被压降（${item.reason}）`
  return item.detail ? `${base}：${item.detail}` : base
}

function DomainTraceCard({
  domainKey,
  title,
  trace,
  defaultOpen,
}: {
  domainKey: string
  title: string
  trace: EffectiveDomainTrace
  defaultOpen: boolean
}) {
  const [expanded, setExpanded] = useState(defaultOpen)
  const effectiveCount = trace.permissions.filter((p) => p.effective).length
  const suppressedCount = trace.permissions.filter((p) => !p.effective).length

  return (
    <div data-testid={`effective-domain-${domainKey}`} className="rounded-md border border-separator bg-surface">
      <button
        type="button"
        aria-expanded={expanded}
        onClick={() => {
          setExpanded((prev) => !prev)
        }}
        className="flex w-full items-center justify-between gap-2 rounded-md px-3.5 py-2.5 text-left transition-colors hover:bg-surface-secondary focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent motion-reduce:transition-none"
      >
        <span className="flex items-center gap-2 text-xs font-semibold text-foreground">
          {expanded ? (
            <ChevronDown className="size-4 shrink-0 text-muted" aria-hidden="true" />
          ) : (
            <ChevronRight className="size-4 shrink-0 text-muted" aria-hidden="true" />
          )}
          <span>{title}</span>
        </span>
        <span className="flex items-center gap-1.5 text-[11px] tabular-nums">
          <ProChip tone="success">生效 {String(effectiveCount)} 项</ProChip>
          {suppressedCount > 0 ? <ProChip tone="danger">压降 {String(suppressedCount)} 项</ProChip> : null}
        </span>
      </button>

      {expanded ? (
        <div className="flex flex-col gap-3 border-t border-separator p-3.5">
          <div className="flex flex-col gap-2">
            <span className="text-[11px] font-semibold text-muted">功能权限码</span>
            {trace.permissions.length === 0 ? (
              <p className="text-xs text-muted">该部门域无功能权限码</p>
            ) : (
              <div className="flex flex-col divide-y divide-separator rounded-md border border-separator bg-surface-secondary">
                {trace.permissions.map((perm) => (
                  <div key={perm.code} className="flex flex-col gap-1.5 px-3 py-2 text-xs">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <span className="font-medium text-foreground">
                        {perm.title} <span className="font-mono text-[11px] text-muted">({perm.code})</span>
                      </span>
                      <ProChip tone={perm.effective ? 'success' : 'danger'}>
                        {perm.effective ? '最终生效' : '已被拒绝/压降'}
                      </ProChip>
                    </div>
                    <div className="flex flex-wrap gap-1">
                      {perm.sources.map((src, idx) => (
                        <ProChip
                          key={`${src.source_type}:${src.source_id ?? String(idx)}`}
                          tone={EFFECTIVE_SOURCE_TYPE_META[src.source_type]?.tone ?? 'default'}
                        >
                          {formatSourceLabel(src)}
                        </ProChip>
                      ))}
                      {perm.suppressed_by.map((sup, idx) => (
                        <ProChip key={`${sup.reason}:${sup.rule_id ?? String(idx)}`} tone="danger">
                          {formatSuppressionLabel(sup)}
                        </ProChip>
                      ))}
                    </div>
                  </div>
                ))}
              </div>
            )}
          </div>

          {trace.fields.length > 0 ? (
            <div className="flex flex-col gap-2">
              <span className="text-[11px] font-semibold text-muted">敏感字段可见级别</span>
              <div className="flex flex-col divide-y divide-separator rounded-md border border-separator bg-surface-secondary">
                {trace.fields.map((field) => (
                  <div key={field.field_key} className="flex flex-col gap-1.5 px-3 py-2 text-xs">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <span className="font-medium text-foreground">{field.title}</span>
                      <ProChip
                        tone={field.level === 'plain' ? 'success' : field.level === 'mask' ? 'warning' : 'default'}
                      >
                        最终：{GRANT_FIELD_LEVEL_LABELS[field.level]}
                      </ProChip>
                    </div>
                    <div className="flex flex-wrap gap-1">
                      {field.sources.map((src, idx) => (
                        <ProChip
                          key={`${src.source_type}:${src.source_id ?? String(idx)}`}
                          tone={EFFECTIVE_SOURCE_TYPE_META[src.source_type]?.tone ?? 'default'}
                        >
                          {formatSourceLabel(src)}
                        </ProChip>
                      ))}
                      {field.capped_by.map((cap, idx) => (
                        <ProChip key={`${cap.reason}:${cap.rule_id ?? String(idx)}`} tone="danger">
                          {formatSuppressionLabel(cap)}
                        </ProChip>
                      ))}
                    </div>
                  </div>
                ))}
              </div>
            </div>
          ) : null}
        </div>
      ) : null}
    </div>
  )
}

export function EffectivePermissionsDrawer({
  employeeId,
  sessionManager = defaultSessionManager,
  onClose,
}: EffectivePermissionsDrawerProps) {
  const query = useEmployeeEffectivePermissionsQuery(employeeId, sessionManager, { enabled: employeeId !== null })
  const data = query.data?.status === 200 ? query.data.data : null

  return (
    <Modal.Backdrop
      isOpen={employeeId !== null}
      onOpenChange={(open) => {
        if (!open) {
          onClose()
        }
      }}
    >
      <Modal.Container placement="center">
        <Modal.Dialog className="w-full max-w-[880px]">
          <Modal.CloseTrigger />
          <Modal.Header className="border-b border-separator pb-3">
            <Modal.Heading className="flex flex-wrap items-center gap-2 pe-8 text-base font-semibold text-foreground">
              <ShieldCheck className="size-4 shrink-0 text-accent" aria-hidden="true" />
              有效权限溯源
              {data ? <span className="text-sm font-normal text-muted">· {data.employee.display_name}</span> : null}
            </Modal.Heading>
          </Modal.Header>

          <Modal.Body className="py-3">
            {query.isPending ? (
              <div className="flex min-h-56 flex-col items-center justify-center gap-3">
                <Spinner size="md" />
                <p className="text-sm text-muted">正在实时计算员工有效权限溯源…</p>
              </div>
            ) : query.isError || !data ? (
              <Alert status="danger" role="alert">
                <Alert.Indicator />
                <Alert.Content>
                  <Alert.Title>无法加载有效权限溯源</Alert.Title>
                  <Alert.Description>该员工可能不在您的可见部门范围内，请刷新后重试。</Alert.Description>
                </Alert.Content>
              </Alert>
            ) : (
              <div className="flex flex-col gap-4">
                <div className="grid grid-cols-1 gap-2 rounded-md border border-separator bg-surface-secondary p-3 text-xs sm:grid-cols-3">
                  <div>
                    <span className="text-muted">评估时间（Asia/Shanghai）</span>
                    <p className="mt-0.5 font-medium text-foreground tabular-nums">
                      {formatDateTime(data.evaluated_at)}
                    </p>
                  </div>
                  <div>
                    <span className="text-muted">策略版本</span>
                    <p className="mt-0.5 font-mono font-medium text-foreground tabular-nums">
                      v{String(data.policy_version)}
                    </p>
                  </div>
                  <div>
                    <span className="text-muted">缓存生效边界（valid_until）</span>
                    <p className="mt-0.5 flex items-center gap-1 font-medium text-foreground tabular-nums">
                      <Clock className="size-3.5 shrink-0 text-muted" aria-hidden="true" />
                      {data.valid_until
                        ? `${formatDateTime(data.valid_until)}（${formatRemainingDuration(data.valid_until)}）`
                        : '无近期到期边界'}
                    </p>
                  </div>
                </div>

                {data.unavailable_delegations.length > 0 ? (
                  <Alert status="warning" role="status" data-testid="unavailable-delegations-alert">
                    <Alert.Indicator />
                    <Alert.Content>
                      <Alert.Title>存在委托人当前不可用的委托</Alert.Title>
                      <Alert.Description>
                        {data.unavailable_delegations
                          .map(
                            (d) =>
                              `来自「${d.delegator.display_name}」的委托（${formatDateTime(d.starts_at)} 至 ${formatDateTime(d.ends_at)}）因委托人当前不可用已自动失效`,
                          )
                          .join('；')}
                      </Alert.Description>
                    </Alert.Content>
                  </Alert>
                ) : null}

                <div className="flex flex-col gap-2.5">
                  {data.domains.map((domain, idx) => (
                    <DomainTraceCard
                      key={domain.department?.department_id ?? `domain-${String(idx)}`}
                      domainKey={domain.department?.department_id ?? `domain-${String(idx)}`}
                      title={domain.department ? `部门域：${domain.department.name}` : '未命名部门域'}
                      trace={domain}
                      defaultOpen={idx < 2}
                    />
                  ))}
                  <DomainTraceCard
                    domainKey="self"
                    title="@self（本人记录域）"
                    trace={data.self_domain}
                    defaultOpen={data.domains.length === 0}
                  />
                </div>
              </div>
            )}
          </Modal.Body>

          <Modal.Footer className="flex justify-between border-t border-separator pt-3">
            <Button
              type="button"
              size="sm"
              variant="outline"
              isPending={query.isFetching}
              onPress={() => {
                void query.refetch()
              }}
            >
              重新现算
            </Button>
            <Button type="button" size="sm" variant="primary" onPress={onClose}>
              关闭
            </Button>
          </Modal.Footer>
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
