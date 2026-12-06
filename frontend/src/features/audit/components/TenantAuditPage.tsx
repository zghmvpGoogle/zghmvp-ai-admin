import { Alert, Button, Card, CloseButton, Input, Tabs } from '@heroui/react'
import { Download, FileClock } from 'lucide-react'
import { useMemo, useState } from 'react'

import {
  AuditOutcome,
  TenantAuditActorType,
  TenantAuditCategory,
  TenantAuditOutcome,
  type TenantAuditActionItem,
  type TenantAuditEventItem,
} from '@/api/generated/model'
import {
  Can,
  ProChip,
  ProRowActions,
  ProStatusDot,
  ProTable,
  QueryFilter,
  type ProTableColumn,
  type QueryFilterItem,
} from '@/components/common'
import { AuditDetailDrawer, type AuditDetailRecord } from '@/features/audit/components/AuditDetailDrawer'
import { AuditExportConfirmDialog } from '@/features/audit/components/AuditExportConfirmDialog'
import {
  AUDIT_DEFAULT_PAGE,
  AUDIT_OUTCOME_META,
  AUDIT_PAGE_SIZE_OPTIONS,
  AUDIT_PERMISSIONS,
  TENANT_ACTOR_TYPE_LABELS,
  TENANT_AUDIT_CATEGORY_LABELS,
  TENANT_AUDIT_CATEGORY_TABS,
} from '@/features/audit/constants'
import {
  useExportTenantAuditMutation,
  useTenantAuditActionsQuery,
  useTenantAuditEventsQuery,
} from '@/features/audit/hooks'
import {
  formatTenantAuditActor,
  resolveAuditExportError,
  resolveAuditQueryError,
} from '@/features/audit/utils/audit-helpers'
import { buildDefaultAuditDateRange, validateAuditDateRange } from '@/features/audit/utils/date-range'
import {
  toTenantAuditApiParams,
  toTenantAuditExportPayload,
  type TenantAuditSearchParams,
} from '@/features/audit/utils/search-params'
import { EMPTY_DISPLAY, formatDateTime, formatNumber } from '@/lib/format'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export interface TenantAuditPageProps {
  search: TenantAuditSearchParams
  sessionManager?: SessionManager
  onSearchChange: (next: TenantAuditSearchParams) => void
  triggerDownload?: (blob: Blob, fileName: string) => void
}

function toDetailRecord(item: TenantAuditEventItem): AuditDetailRecord {
  const actor = formatTenantAuditActor(item)
  return {
    id: item.id,
    occurredAt: item.occurred_at,
    category: item.category,
    action: item.action,
    actionLabel: item.action_label,
    actorTypeLabel: TENANT_ACTOR_TYPE_LABELS[item.actor_type],
    actorPrimary: actor.primary,
    actorSecondary: actor.secondary,
    targetType: item.target_type,
    targetId: item.target_id ?? null,
    outcome: item.outcome === TenantAuditOutcome.allowed ? AuditOutcome.allowed : AuditOutcome.denied,
    deniedReason: item.denied_reason ?? null,
    requestId: item.request_id ?? null,
    detail: item.detail,
  }
}

interface TenantAuditFilterBarProps {
  search: TenantAuditSearchParams
  actions: readonly TenantAuditActionItem[]
  isSubmitting: boolean
  onValidationError: (message: string) => void
  onApply: (next: TenantAuditSearchParams) => void
  onReset: () => void
}

function TenantAuditFilterBar({
  search,
  actions,
  isSubmitting,
  onValidationError,
  onApply,
  onReset,
}: TenantAuditFilterBarProps) {
  const [draftFrom, setDraftFrom] = useState(search.occurred_from)
  const [draftTo, setDraftTo] = useState(search.occurred_to)
  const [draftAction, setDraftAction] = useState(search.action ?? '')
  const [draftOutcome, setDraftOutcome] = useState<string>(search.outcome ?? '')
  const [draftActorType, setDraftActorType] = useState<string>(search.actor_type ?? '')
  const [draftTargetType, setDraftTargetType] = useState(search.target_type ?? '')
  const [draftTargetId, setDraftTargetId] = useState(search.target_id ?? '')
  const [draftRequestId, setDraftRequestId] = useState(search.request_id ?? '')

  const filterItems = useMemo<readonly QueryFilterItem[]>(
    () => [
      {
        key: 'occurred_from',
        label: '开始日期（必填）',
        htmlFor: 'tenant-audit-from',
        className: 'min-w-[156px]',
        content: (
          <input
            id="tenant-audit-from"
            type="date"
            required
            aria-label="开始日期"
            value={draftFrom}
            onChange={(e) => {
              setDraftFrom(e.target.value)
            }}
            className="h-8 w-full rounded-md border border-border bg-surface px-2.5 text-xs text-foreground focus-visible:outline-2 focus-visible:outline-accent"
          />
        ),
      },
      {
        key: 'occurred_to',
        label: '结束日期（必填）',
        htmlFor: 'tenant-audit-to',
        className: 'min-w-[156px]',
        content: (
          <input
            id="tenant-audit-to"
            type="date"
            required
            aria-label="结束日期"
            value={draftTo}
            onChange={(e) => {
              setDraftTo(e.target.value)
            }}
            className="h-8 w-full rounded-md border border-border bg-surface px-2.5 text-xs text-foreground focus-visible:outline-2 focus-visible:outline-accent"
          />
        ),
      },
      {
        key: 'action',
        label: '动作',
        htmlFor: 'tenant-audit-action',
        className: 'min-w-[190px]',
        content: (
          <select
            id="tenant-audit-action"
            aria-label="动作"
            value={draftAction}
            onChange={(e) => {
              setDraftAction(e.target.value)
            }}
            className="h-8 w-full rounded-md border border-border bg-surface px-2.5 text-xs text-foreground focus-visible:outline-2 focus-visible:outline-accent"
          >
            <option value="">全部动作</option>
            {actions.map((item) => (
              <option key={item.action} value={item.action}>
                {item.label}
              </option>
            ))}
          </select>
        ),
      },
      {
        key: 'outcome',
        label: '结果',
        htmlFor: 'tenant-audit-outcome',
        className: 'min-w-[140px]',
        content: (
          <select
            id="tenant-audit-outcome"
            aria-label="结果"
            value={draftOutcome}
            onChange={(e) => {
              setDraftOutcome(e.target.value)
            }}
            className="h-8 w-full rounded-md border border-border bg-surface px-2.5 text-xs text-foreground focus-visible:outline-2 focus-visible:outline-accent"
          >
            <option value="">全部结果</option>
            <option value={TenantAuditOutcome.allowed}>允许</option>
            <option value={TenantAuditOutcome.denied}>拒绝</option>
          </select>
        ),
      },
      {
        key: 'actor_type',
        label: '执行者类型',
        htmlFor: 'tenant-audit-actor-type',
        className: 'min-w-[150px]',
        content: (
          <select
            id="tenant-audit-actor-type"
            aria-label="执行者类型"
            value={draftActorType}
            onChange={(e) => {
              setDraftActorType(e.target.value)
            }}
            className="h-8 w-full rounded-md border border-border bg-surface px-2.5 text-xs text-foreground focus-visible:outline-2 focus-visible:outline-accent"
          >
            <option value="">全部类型</option>
            {Object.values(TenantAuditActorType).map((actorType) => (
              <option key={actorType} value={actorType}>
                {TENANT_ACTOR_TYPE_LABELS[actorType]}
              </option>
            ))}
          </select>
        ),
      },
      {
        key: 'target_type',
        label: '对象类型',
        htmlFor: 'tenant-audit-target-type',
        className: 'min-w-[160px]',
        content: (
          <Input
            id="tenant-audit-target-type"
            value={draftTargetType}
            onChange={(e) => {
              setDraftTargetType(e.target.value)
            }}
            placeholder="如 employee / role"
            className="h-8 text-xs"
          />
        ),
      },
      {
        key: 'target_id',
        label: '对象编号',
        htmlFor: 'tenant-audit-target-id',
        className: 'min-w-[180px]',
        content: (
          <Input
            id="tenant-audit-target-id"
            value={draftTargetId}
            onChange={(e) => {
              setDraftTargetId(e.target.value)
            }}
            placeholder="精确对象编号"
            className="h-8 text-xs"
          />
        ),
      },
      {
        key: 'request_id',
        label: '请求编号',
        htmlFor: 'tenant-audit-request-id',
        className: 'min-w-[180px]',
        content: (
          <Input
            id="tenant-audit-request-id"
            value={draftRequestId}
            onChange={(e) => {
              setDraftRequestId(e.target.value)
            }}
            placeholder="请求追踪编号"
            className="h-8 text-xs"
          />
        ),
      },
    ],
    [
      actions,
      draftAction,
      draftActorType,
      draftFrom,
      draftOutcome,
      draftRequestId,
      draftTargetId,
      draftTargetType,
      draftTo,
    ],
  )

  return (
    <QueryFilter
      ariaLabel="租户审计筛选条件"
      items={filterItems}
      defaultVisibleCount={4}
      isSubmitting={isSubmitting}
      onSearch={() => {
        const rangeError = validateAuditDateRange(draftFrom, draftTo)
        if (rangeError !== null) {
          onValidationError(rangeError)
          return
        }
        const validOutcome = Object.values(TenantAuditOutcome).includes(draftOutcome as TenantAuditOutcome)
          ? (draftOutcome as TenantAuditOutcome)
          : undefined
        const validActorType = Object.values(TenantAuditActorType).includes(draftActorType as TenantAuditActorType)
          ? (draftActorType as TenantAuditActorType)
          : undefined

        onApply({
          category: search.category,
          occurred_from: draftFrom.trim(),
          occurred_to: draftTo.trim(),
          page: AUDIT_DEFAULT_PAGE,
          page_size: search.page_size,
          ...(draftAction ? { action: draftAction } : {}),
          ...(validOutcome ? { outcome: validOutcome } : {}),
          ...(validActorType ? { actor_type: validActorType } : {}),
          ...(draftTargetType.trim() ? { target_type: draftTargetType.trim() } : {}),
          ...(draftTargetId.trim() ? { target_id: draftTargetId.trim() } : {}),
          ...(draftRequestId.trim() ? { request_id: draftRequestId.trim() } : {}),
        })
      }}
      onReset={() => {
        const defaults = buildDefaultAuditDateRange()
        setDraftFrom(defaults.from)
        setDraftTo(defaults.to)
        setDraftAction('')
        setDraftOutcome('')
        setDraftActorType('')
        setDraftTargetType('')
        setDraftTargetId('')
        setDraftRequestId('')
        onReset()
      }}
    />
  )
}

export function TenantAuditPage({
  search,
  sessionManager = defaultSessionManager,
  onSearchChange,
  triggerDownload,
}: TenantAuditPageProps) {
  const [selectedRecord, setSelectedRecord] = useState<AuditDetailRecord | null>(null)
  const [isExportDialogOpen, setIsExportDialogOpen] = useState(false)
  const [exportDialogError, setExportDialogError] = useState<string | null>(null)
  const [feedback, setFeedback] = useState<{ status: 'success' | 'danger'; message: string } | null>(null)

  const rangeValidationError = validateAuditDateRange(search.occurred_from, search.occurred_to)
  const apiParams = useMemo(() => toTenantAuditApiParams(search), [search])

  const actionsQuery = useTenantAuditActionsQuery(search.category, sessionManager)
  const eventsQuery = useTenantAuditEventsQuery(apiParams, sessionManager, {
    enabled: rangeValidationError === null,
  })
  const exportMutation = useExportTenantAuditMutation(triggerDownload)

  const actionOptions: TenantAuditActionItem[] = actionsQuery.data?.status === 200 ? actionsQuery.data.data.items : []
  const listData = eventsQuery.data?.status === 200 ? eventsQuery.data.data : undefined
  const items: TenantAuditEventItem[] = listData?.items ?? []
  const total = listData?.total ?? 0
  const effectivePageSize = listData?.page_size ?? search.page_size

  const columns = useMemo<readonly ProTableColumn<TenantAuditEventItem>[]>(
    () => [
      {
        id: 'occurred_at',
        header: '发生时间',
        isRowHeader: true,
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap text-xs text-foreground tabular-nums',
        cell: (row) => formatDateTime(row.occurred_at),
      },
      {
        id: 'actor',
        header: '执行者',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap',
        cell: (row) => {
          const actor = formatTenantAuditActor(row)
          return (
            <div className="flex flex-col leading-tight">
              <span className="font-medium text-foreground">{actor.primary}</span>
              {actor.secondary ? <span className="font-mono text-[11px] text-muted">{actor.secondary}</span> : null}
            </div>
          )
        },
      },
      {
        id: 'action',
        header: '动作',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap',
        cell: (row) => (
          <div className="flex flex-col leading-tight">
            <span className="font-medium text-foreground">{row.action_label}</span>
            <span className="font-mono text-[11px] text-muted">{row.action}</span>
          </div>
        ),
      },
      {
        id: 'target',
        header: '操作对象',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap',
        cell: (row) => (
          <div className="flex flex-col leading-tight">
            <span className="font-mono text-xs text-foreground">{row.target_type}</span>
            {row.target_id ? <span className="font-mono text-[11px] text-muted">{row.target_id}</span> : null}
          </div>
        ),
      },
      {
        id: 'outcome',
        header: '结果',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap',
        cell: (row) => {
          const outcomeKey = row.outcome === TenantAuditOutcome.allowed ? AuditOutcome.allowed : AuditOutcome.denied
          const meta = AUDIT_OUTCOME_META[outcomeKey]
          return (
            <div className="inline-flex items-center gap-2">
              <ProStatusDot tone={meta.dotTone} label="" />
              <ProChip tone={meta.chipTone}>{meta.label}</ProChip>
            </div>
          )
        },
      },
      {
        id: 'request_id',
        header: '请求编号',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap font-mono text-xs text-muted',
        cell: (row) => row.request_id ?? EMPTY_DISPLAY,
      },
      {
        id: 'actions',
        header: '操作',
        headerClassName: 'whitespace-nowrap',
        cellClassName: 'whitespace-nowrap',
        cell: (row) => (
          <ProRowActions
            items={[
              {
                key: 'detail',
                label: '查看明细',
                onPress: () => {
                  setSelectedRecord(toDetailRecord(row))
                },
              },
            ]}
          />
        ),
      },
    ],
    [],
  )

  const handleConfirmExport = async () => {
    setExportDialogError(null)
    try {
      const fileName = await exportMutation.mutateAsync(toTenantAuditExportPayload(search))
      setIsExportDialogOpen(false)
      setFeedback({
        status: 'success',
        message: `已导出带水印审计文件「${fileName}」，本次导出已记入数据访问审计日志`,
      })
      void eventsQuery.refetch()
    } catch (error) {
      const msg = resolveAuditExportError(error)
      if (msg !== null) {
        setExportDialogError(msg)
      }
    }
  }

  const filterSignature = `${search.category}|${search.occurred_from}|${search.occurred_to}|${search.action ?? ''}|${search.outcome ?? ''}|${search.actor_type ?? ''}|${search.target_type ?? ''}|${search.target_id ?? ''}|${search.request_id ?? ''}`

  return (
    <div className="flex flex-col gap-3">
      <Card className="rounded-lg border border-separator bg-surface px-4 py-2.5">
        <Tabs
          selectedKey={search.category}
          onSelectionChange={(key) => {
            const nextCategory = Object.values(TenantAuditCategory).includes(key as TenantAuditCategory)
              ? (key as TenantAuditCategory)
              : TenantAuditCategory.operation
            if (nextCategory !== search.category) {
              setFeedback(null)
              onSearchChange({
                category: nextCategory,
                occurred_from: search.occurred_from,
                occurred_to: search.occurred_to,
                page: AUDIT_DEFAULT_PAGE,
                page_size: search.page_size,
              })
            }
          }}
        >
          <Tabs.ListContainer>
            <Tabs.List aria-label="审计日志分类">
              {TENANT_AUDIT_CATEGORY_TABS.map((tab) => (
                <Tabs.Tab key={tab.id} id={tab.id}>
                  {tab.label}
                  <Tabs.Indicator />
                </Tabs.Tab>
              ))}
            </Tabs.List>
          </Tabs.ListContainer>
        </Tabs>
      </Card>

      <TenantAuditFilterBar
        key={filterSignature}
        search={search}
        actions={actionOptions}
        isSubmitting={eventsQuery.isFetching}
        onValidationError={(message) => {
          setFeedback({ status: 'danger', message })
        }}
        onApply={(next) => {
          setFeedback(null)
          onSearchChange(next)
        }}
        onReset={() => {
          setFeedback(null)
          const defaults = buildDefaultAuditDateRange()
          onSearchChange({
            category: search.category,
            occurred_from: defaults.from,
            occurred_to: defaults.to,
            page: AUDIT_DEFAULT_PAGE,
            page_size: search.page_size,
          })
        }}
      />

      {feedback !== null ? (
        <div role={feedback.status === 'danger' ? 'alert' : 'status'}>
          <Alert status={feedback.status}>
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Title>{feedback.message}</Alert.Title>
            </Alert.Content>
            <CloseButton
              aria-label="关闭审计提示"
              onPress={() => {
                setFeedback(null)
              }}
            />
          </Alert>
        </div>
      ) : null}

      <ProTable
        title={`审计日志 · ${TENANT_AUDIT_CATEGORY_LABELS[search.category]}`}
        description="只追加记录本单位的操作、授权与数据访问事件；明细经读时白名单复核与敏感脱敏"
        ariaLabel="租户审计日志列表"
        minTableWidthClassName="min-w-[960px]"
        columns={columns}
        data={items}
        getRowId={(row) => row.id}
        totalLabel={(count) => `共 ${formatNumber(count)} 条审计记录`}
        isLoading={eventsQuery.isPending && rangeValidationError === null}
        loadingText="正在加载租户审计日志…"
        isFetching={eventsQuery.isFetching}
        errorMessage={rangeValidationError ?? (eventsQuery.isError ? resolveAuditQueryError(eventsQuery.error) : null)}
        onRefresh={() => {
          void eventsQuery.refetch()
        }}
        secondaryActions={
          <Can permission={AUDIT_PERMISSIONS.tenantExport}>
            <Button
              size="sm"
              variant="outline"
              isDisabled={rangeValidationError !== null}
              onPress={() => {
                setExportDialogError(null)
                setIsExportDialogOpen(true)
              }}
            >
              <Download className="size-3.5" aria-hidden="true" />
              导出
            </Button>
          </Can>
        }
        pagination={{
          page: search.page,
          pageSize: effectivePageSize,
          total,
          pageSizeOptions: AUDIT_PAGE_SIZE_OPTIONS,
          onChange: (next) => {
            onSearchChange({
              ...search,
              page: next.page,
              page_size: next.page_size,
            })
          },
        }}
        emptyState={
          <div className="flex flex-col items-center justify-center gap-2 text-center">
            <FileClock className="size-8 text-muted" aria-hidden="true" />
            <p className="text-sm font-medium text-foreground">暂无匹配的审计日志</p>
            <p className="text-xs text-muted">可切换审计类别或调整筛选条件后重新查询。</p>
          </div>
        }
      />

      <AuditDetailDrawer
        record={selectedRecord}
        onClose={() => {
          setSelectedRecord(null)
        }}
      />

      <AuditExportConfirmDialog
        isOpen={isExportDialogOpen}
        isPending={exportMutation.isPending}
        scopeLabel={TENANT_AUDIT_CATEGORY_LABELS[search.category]}
        dateRangeText={`${search.occurred_from} 至 ${search.occurred_to}`}
        errorMessage={exportDialogError}
        onCancel={() => {
          setIsExportDialogOpen(false)
          setExportDialogError(null)
        }}
        onConfirm={() => {
          void handleConfirmExport()
        }}
      />
    </div>
  )
}
