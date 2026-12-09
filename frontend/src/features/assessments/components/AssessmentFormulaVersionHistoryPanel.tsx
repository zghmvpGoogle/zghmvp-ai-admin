import { Button, Card } from '@heroui/react'
import { History, RefreshCw } from 'lucide-react'
import { useMemo, useRef } from 'react'

import {
  AssessmentFormulaVersionStatus,
  type ApprovalDetail,
  type ApprovalListItem,
  type AssessmentFormulaVersionItem,
} from '@/api/generated/model'
import { ProChip, ProRowActions, ProStatusDot, type ProRowActionItem } from '@/components/common/ProChip'
import { useTableScrollPing } from '@/components/common/useTableScrollPing'
import { FORMULA_VERSION_STATUS_META } from '@/features/assessments/constants'
import { EMPTY_DISPLAY, formatDateTime, formatNumber } from '@/lib/format'

export interface AssessmentFormulaVersionHistoryPanelProps {
  versions: readonly AssessmentFormulaVersionItem[]
  currentVersionId?: string | null
  approvals: readonly ApprovalListItem[]
  activeApprovalDetail?: ApprovalDetail | null
  canEditFormula: boolean
  canReadApprovals: boolean
  isFetching?: boolean
  onRefresh?: () => void
  onOpenVersion: (versionId: string) => void
  onCreateRevision: (sourceVersion: AssessmentFormulaVersionItem) => void
  onOpenApproval?: (approvalId: string) => void
}

function isImmutableForRevision(status: AssessmentFormulaVersionStatus): boolean {
  return status === AssessmentFormulaVersionStatus.published || status === AssessmentFormulaVersionStatus.superseded
}

function formatActorLabel(actor: { display_name?: string | null; username?: string | null }): string {
  const displayName = actor.display_name?.trim() || ''
  const username = actor.username?.trim() || ''
  if (displayName && username) {
    return `${displayName}（${username}）`
  }
  return displayName || username || EMPTY_DISPLAY
}

function resolvePublisherLabel(
  ver: AssessmentFormulaVersionItem,
  approvalById: ReadonlyMap<string, ApprovalListItem>,
  activeApprovalDetail: ApprovalDetail | null | undefined,
): string {
  const approvalId = ver.published_approval_id ?? ver.pending_approval_id
  if (activeApprovalDetail && approvalId && activeApprovalDetail.approval_id === approvalId) {
    if (activeApprovalDetail.decided_by) {
      const approverName =
        activeApprovalDetail.decided_by.display_name?.trim() ||
        activeApprovalDetail.decided_by.username?.trim() ||
        EMPTY_DISPLAY
      const initiatorName =
        activeApprovalDetail.initiator.display_name?.trim() || activeApprovalDetail.initiator.username?.trim() || ''
      return initiatorName ? `${approverName}（${initiatorName} 发起）` : approverName
    }
    return formatActorLabel(activeApprovalDetail.initiator)
  }

  if (approvalId) {
    const matched = approvalById.get(approvalId)
    if (matched) {
      return formatActorLabel(matched.initiator)
    }
    return `审批单 #${approvalId.slice(0, 8)}`
  }

  return EMPTY_DISPLAY
}

export function AssessmentFormulaVersionHistoryPanel({
  versions,
  currentVersionId = null,
  approvals,
  activeApprovalDetail = null,
  canEditFormula,
  canReadApprovals,
  isFetching = false,
  onRefresh,
  onOpenVersion,
  onCreateRevision,
  onOpenApproval,
}: AssessmentFormulaVersionHistoryPanelProps) {
  const tableScrollRef = useRef<HTMLDivElement | null>(null)
  const { pingLeft, pingRight } = useTableScrollPing(tableScrollRef, versions.length)

  const approvalById = useMemo(() => {
    const map = new Map<string, ApprovalListItem>()
    for (const item of approvals) {
      map.set(item.approval_id, item)
    }
    return map
  }, [approvals])

  const sortedVersions = useMemo(() => {
    return [...versions].sort((a, b) => {
      const monthCmp = b.effective_month.localeCompare(a.effective_month)
      if (monthCmp !== 0) {
        return monthCmp
      }
      return b.version_no - a.version_no
    })
  }, [versions])

  const publishedCount = useMemo(
    () => sortedVersions.filter((ver) => ver.status === AssessmentFormulaVersionStatus.published).length,
    [sortedVersions],
  )

  return (
    <Card className="rounded-lg border border-separator bg-surface p-0" data-testid="formula-version-history-panel">
      <Card.Header className="flex flex-row flex-wrap items-center justify-between gap-2 border-b border-separator px-4 py-3">
        <div className="flex flex-wrap items-center gap-2">
          <History className="size-4 text-accent" aria-hidden="true" />
          <Card.Title className="text-sm font-semibold text-foreground">公式版本历史</Card.Title>
          <ProChip tone="default" className="tabular-nums">
            共 {formatNumber(sortedVersions.length)} 个版本
          </ProChip>
          {publishedCount > 0 ? (
            <ProChip tone="success" className="tabular-nums">
              当前生效 {formatNumber(publishedCount)}
            </ProChip>
          ) : null}
        </div>

        {onRefresh ? (
          <Button type="button" size="sm" variant="outline" isPending={isFetching} onPress={onRefresh}>
            <RefreshCw className="size-3.5" aria-hidden="true" />
            刷新历史
          </Button>
        ) : null}
      </Card.Header>

      <Card.Content className="p-0">
        {sortedVersions.length === 0 ? (
          <div className="px-4 py-8 text-center text-xs text-muted">暂无公式版本历史记录。</div>
        ) : (
          <div
            ref={tableScrollRef}
            data-table-scroll="true"
            data-ping-left={pingLeft ? 'true' : 'false'}
            data-ping-right={pingRight ? 'true' : 'false'}
            className="overflow-x-auto"
          >
            <table
              aria-label="公式版本历史表"
              className="w-full min-w-[920px] border-separate border-spacing-0 text-left text-xs"
            >
              <thead>
                <tr className="bg-surface-secondary text-foreground">
                  <th className="border-b border-separator px-4 py-2.5 font-semibold whitespace-nowrap">生效月份</th>
                  <th className="border-b border-separator px-4 py-2.5 font-semibold whitespace-nowrap">版本号</th>
                  <th className="border-b border-separator px-4 py-2.5 font-semibold whitespace-nowrap">状态</th>
                  <th className="border-b border-separator px-4 py-2.5 font-semibold whitespace-nowrap">确认与试算</th>
                  <th className="border-b border-separator px-4 py-2.5 font-semibold whitespace-nowrap">发布人</th>
                  <th className="border-b border-separator px-4 py-2.5 font-semibold whitespace-nowrap">发布时间</th>
                  <th className="border-b border-separator px-4 py-2.5 font-semibold whitespace-nowrap">更新时间</th>
                  <th
                    data-sticky-edge="right"
                    className="sticky right-0 z-20 border-b border-separator bg-surface-secondary px-4 py-2.5 text-right font-semibold whitespace-nowrap"
                  >
                    操作
                  </th>
                </tr>
              </thead>
              <tbody>
                {sortedVersions.map((ver) => {
                  const statusMeta = FORMULA_VERSION_STATUS_META[ver.status]
                  const isCurrent = currentVersionId !== null && ver.id === currentVersionId
                  const canRevise = canEditFormula && isImmutableForRevision(ver.status)
                  const linkedApprovalId = ver.pending_approval_id ?? ver.published_approval_id
                  const publisherLabel = resolvePublisherLabel(ver, approvalById, activeApprovalDetail)

                  const actions: ProRowActionItem[] = []
                  if (!isCurrent) {
                    actions.push({
                      key: 'open',
                      label: isImmutableForRevision(ver.status) ? '查看只读版本' : '进入工作台',
                      onPress: () => {
                        onOpenVersion(ver.id)
                      },
                    })
                  }
                  if (canRevise) {
                    actions.push({
                      key: 'revise',
                      label: '基于此版本新建修订版',
                      onPress: () => {
                        onCreateRevision(ver)
                      },
                    })
                  }
                  if (linkedApprovalId && canReadApprovals && onOpenApproval) {
                    actions.push({
                      key: 'approval',
                      label: '审批单',
                      onPress: () => {
                        onOpenApproval(linkedApprovalId)
                      },
                    })
                  }

                  const rowBg = isCurrent ? 'bg-accent-soft' : 'bg-surface group-hover/tr:bg-surface-secondary'

                  return (
                    <tr
                      key={ver.id}
                      className={`group/tr transition-colors ${isCurrent ? 'bg-accent-soft' : 'hover:bg-surface-secondary'}`}
                    >
                      <td className="border-b border-separator px-4 py-3 font-mono font-medium whitespace-nowrap text-foreground tabular-nums">
                        <div className="flex items-center gap-1.5">
                          <span>{ver.effective_month}</span>
                          {isCurrent ? <ProChip tone="accent">当前</ProChip> : null}
                        </div>
                      </td>
                      <td className="border-b border-separator px-4 py-3 font-mono whitespace-nowrap text-foreground tabular-nums">
                        <span>v{formatNumber(ver.version_no)}</span>
                        <span className="ml-1.5 text-muted">r{formatNumber(ver.row_version)}</span>
                      </td>
                      <td className="border-b border-separator px-4 py-3 whitespace-nowrap">
                        <ProStatusDot tone={statusMeta.tone} label={statusMeta.label} />
                      </td>
                      <td className="border-b border-separator px-4 py-3 whitespace-nowrap">
                        <div className="flex items-center gap-1.5">
                          <ProChip tone={ver.all_metrics_confirmed ? 'success' : 'warning'}>
                            {ver.all_metrics_confirmed ? '全指标已确认' : '待确认'}
                          </ProChip>
                          <ProChip tone={ver.trial_passed ? 'success' : 'default'}>
                            {ver.trial_passed ? '试算通过' : '待试算'}
                          </ProChip>
                        </div>
                      </td>
                      <td className="border-b border-separator px-4 py-3 whitespace-nowrap text-foreground">
                        {publisherLabel}
                      </td>
                      <td className="border-b border-separator px-4 py-3 whitespace-nowrap text-muted tabular-nums">
                        {formatDateTime(ver.published_at, { emptyText: EMPTY_DISPLAY })}
                      </td>
                      <td className="border-b border-separator px-4 py-3 whitespace-nowrap text-muted tabular-nums">
                        {formatDateTime(ver.updated_at, { emptyText: EMPTY_DISPLAY })}
                      </td>
                      <td
                        data-sticky-edge="right"
                        className={`sticky right-0 z-10 border-b border-separator px-4 py-2.5 text-right whitespace-nowrap ${rowBg}`}
                      >
                        <ProRowActions items={actions} />
                      </td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </div>
        )}
      </Card.Content>
    </Card>
  )
}
