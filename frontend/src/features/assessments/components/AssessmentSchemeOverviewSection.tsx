import { Alert, Button, Card } from '@heroui/react'
import { FileCode2, FilePlus2, RefreshCw } from 'lucide-react'
import { useMemo, useRef } from 'react'

import {
  AssessmentFormulaVersionStatus,
  type ApprovalListItem,
  type AssessmentFormulaVersionItem,
  type AssessmentSchemeItem,
  type DataSourceItem,
} from '@/api/generated/model'
import { ProChip, ProRowActions, ProStatusDot, type ProRowActionItem } from '@/components/common/ProChip'
import { useTableScrollPing } from '@/components/common/useTableScrollPing'
import { ASSESSMENT_SCHEME_STATUS_META, FORMULA_VERSION_STATUS_META } from '@/features/assessments/constants'
import { EMPTY_DISPLAY, formatDateTime, formatNumber } from '@/lib/format'

export interface AssessmentSchemeOverviewSectionProps {
  scheme: AssessmentSchemeItem
  departmentName?: string
  departmentPath?: string
  defaultDataSource?: DataSourceItem
  versions: readonly AssessmentFormulaVersionItem[]
  approvals?: readonly ApprovalListItem[]
  isLoadingVersions: boolean
  isFetchingVersions: boolean
  versionsErrorMessage: string | null
  canCreateFormulaVersion?: boolean
  onRefreshVersions: () => void
  onCreateFormulaVersion?: () => void
  onOpenVersionWorkbench?: (versionId: string) => void
  onCreateFormulaRevision?: (sourceVersion: AssessmentFormulaVersionItem) => void
}

function renderMetricConfirmationStatus(version: AssessmentFormulaVersionItem) {
  const confirmedCount = version.confirmed_metric_codes.length
  const totalMetrics = version.formula_definition ? version.formula_definition.metrics.length : null

  if (version.all_metrics_confirmed) {
    return (
      <ProChip tone="success" className="tabular-nums">
        {confirmedCount > 0 ? `全部已确认（${formatNumber(confirmedCount)} 项）` : '全部已确认'}
      </ProChip>
    )
  }
  if (totalMetrics !== null && totalMetrics > 0) {
    return (
      <ProChip tone="warning" className="tabular-nums">
        已确认 {formatNumber(confirmedCount)} / {formatNumber(totalMetrics)} 项
      </ProChip>
    )
  }
  if (confirmedCount > 0) {
    return (
      <ProChip tone="warning" className="tabular-nums">
        已确认 {formatNumber(confirmedCount)} 项
      </ProChip>
    )
  }
  return <span className="text-xs whitespace-nowrap text-muted">待确认</span>
}

export function AssessmentSchemeOverviewSection({
  scheme,
  departmentName,
  departmentPath,
  defaultDataSource,
  versions,
  approvals = [],
  isLoadingVersions,
  isFetchingVersions,
  versionsErrorMessage,
  canCreateFormulaVersion = false,
  onRefreshVersions,
  onCreateFormulaVersion,
  onOpenVersionWorkbench,
  onCreateFormulaRevision,
}: AssessmentSchemeOverviewSectionProps) {
  const statusMeta = ASSESSMENT_SCHEME_STATUS_META[scheme.status]
  const tableScrollRef = useRef<HTMLDivElement | null>(null)
  const { pingLeft, pingRight } = useTableScrollPing(tableScrollRef, versions.length)

  const approvalById = useMemo(() => {
    const map = new Map<string, ApprovalListItem>()
    for (const item of approvals) {
      map.set(item.approval_id, item)
    }
    return map
  }, [approvals])

  const versionSummary = useMemo(() => {
    let published = 0
    let inProgress = 0
    for (const ver of versions) {
      if (ver.status === AssessmentFormulaVersionStatus.published) {
        published += 1
      } else if (ver.status !== AssessmentFormulaVersionStatus.superseded) {
        inProgress += 1
      }
    }
    return { total: versions.length, published, inProgress }
  }, [versions])

  const resolvedDepartmentName = departmentName ?? `${scheme.department_id.slice(0, 8)}…`

  return (
    <div className="flex flex-col gap-3">
      <Card className="rounded-lg border border-separator bg-surface p-0">
        <Card.Header className="flex flex-row items-center justify-between gap-2 border-b border-separator px-4 py-3">
          <Card.Title className="text-sm font-semibold text-foreground">方案基本信息</Card.Title>
          <span className="font-mono text-xs text-muted tabular-nums">版本号 v{formatNumber(scheme.version)}</span>
        </Card.Header>
        <Card.Content className="flex flex-col gap-4 p-4">
          <dl className="grid grid-cols-1 gap-x-6 gap-y-3 sm:grid-cols-2 lg:grid-cols-3">
            <div className="min-w-0">
              <dt className="text-xs text-muted">方案编码</dt>
              <dd className="mt-1 font-mono text-sm break-all text-foreground">{scheme.code}</dd>
            </div>
            <div className="min-w-0">
              <dt className="text-xs text-muted">归属部门</dt>
              <dd
                className="mt-1 text-sm font-medium break-words text-foreground"
                title={departmentPath ?? scheme.department_id}
              >
                {resolvedDepartmentName}
                {departmentPath && departmentPath !== resolvedDepartmentName ? (
                  <span className="mt-0.5 block text-xs font-normal text-muted">{departmentPath}</span>
                ) : null}
              </dd>
            </div>
            <div className="min-w-0">
              <dt className="text-xs text-muted">默认数据源</dt>
              <dd className="mt-1 text-sm text-foreground">
                {!scheme.default_data_source_id ? (
                  <span className="text-muted">未指定</span>
                ) : defaultDataSource ? (
                  <span className="inline-flex flex-wrap items-center gap-1.5">
                    <span className="font-medium break-words">{defaultDataSource.name}</span>
                    <span className="font-mono text-xs text-muted">{defaultDataSource.code}</span>
                  </span>
                ) : (
                  <span className="font-mono text-xs text-muted" title={scheme.default_data_source_id}>
                    {scheme.default_data_source_id.slice(0, 8)}…
                  </span>
                )}
              </dd>
            </div>
            <div className="min-w-0">
              <dt className="text-xs text-muted">方案状态</dt>
              <dd className="mt-1">
                <ProStatusDot tone={statusMeta.tone} label={statusMeta.label} />
              </dd>
            </div>
            <div className="min-w-0">
              <dt className="text-xs text-muted">当前协作权限</dt>
              <dd className="mt-1">
                <ProChip tone={scheme.can_edit ? 'accent' : 'default'}>{scheme.can_edit ? '可编辑' : '仅只读'}</ProChip>
              </dd>
            </div>
            <div className="min-w-0">
              <dt className="text-xs text-muted">最近更新时间</dt>
              <dd className="mt-1 text-sm text-foreground tabular-nums">
                {formatDateTime(scheme.updated_at, { emptyText: EMPTY_DISPLAY })}
              </dd>
            </div>
            <div className="min-w-0">
              <dt className="text-xs text-muted">创建时间</dt>
              <dd className="mt-1 text-sm text-foreground tabular-nums">
                {formatDateTime(scheme.created_at, { emptyText: EMPTY_DISPLAY })}
              </dd>
            </div>
          </dl>

          <div className="rounded-md border border-separator bg-surface-secondary px-3 py-2.5">
            <span className="text-xs text-muted">方案说明</span>
            <p className="mt-1 text-sm leading-relaxed break-words text-foreground">
              {scheme.description?.trim() ? scheme.description : '暂无方案说明'}
            </p>
          </div>
        </Card.Content>
      </Card>

      <Card className="rounded-lg border border-separator bg-surface p-0">
        <Card.Header className="flex flex-row flex-wrap items-center justify-between gap-2 border-b border-separator px-4 py-3">
          <div className="flex flex-wrap items-center gap-2">
            <Card.Title className="text-sm font-semibold text-foreground">公式版本概览</Card.Title>
            <ProChip tone="default" className="tabular-nums">
              共 {formatNumber(versionSummary.total)} 个版本
            </ProChip>
            {versionSummary.published > 0 ? (
              <ProChip tone="success" className="tabular-nums">
                已发布 {formatNumber(versionSummary.published)}
              </ProChip>
            ) : null}
            {versionSummary.inProgress > 0 ? (
              <ProChip tone="accent" className="tabular-nums">
                进行中 {formatNumber(versionSummary.inProgress)}
              </ProChip>
            ) : null}
          </div>
          <div className="flex flex-wrap items-center gap-2">
            {canCreateFormulaVersion && onCreateFormulaVersion ? (
              <Button type="button" size="sm" variant="primary" onPress={onCreateFormulaVersion}>
                <FilePlus2 className="size-3.5" aria-hidden="true" />
                新建公式版本
              </Button>
            ) : null}
            <Button
              type="button"
              size="sm"
              variant="outline"
              isPending={isFetchingVersions && !isLoadingVersions}
              onPress={onRefreshVersions}
            >
              <RefreshCw className="size-3.5" aria-hidden="true" />
              刷新版本
            </Button>
          </div>
        </Card.Header>

        <Card.Content className="p-0">
          {versionsErrorMessage ? (
            <div className="p-4" role="alert">
              <Alert status="danger">
                <Alert.Indicator />
                <Alert.Content>
                  <Alert.Title>{versionsErrorMessage}</Alert.Title>
                </Alert.Content>
                <Button type="button" size="sm" variant="outline" onPress={onRefreshVersions}>
                  重试
                </Button>
              </Alert>
            </div>
          ) : isLoadingVersions ? (
            <div className="px-4 py-8 text-center text-sm text-muted" role="status">
              正在加载公式版本概览…
            </div>
          ) : versions.length === 0 ? (
            <div className="flex flex-col items-center justify-center gap-2 px-4 py-10 text-center">
              <FileCode2 className="size-8 text-muted" aria-hidden="true" />
              <p className="text-sm font-medium text-foreground">暂无公式版本</p>
              <p className="max-w-md text-xs leading-relaxed text-muted">
                该考核方案尚未创建月度公式版本。创建版本后可在公式工作台中上传方案文档、触发 AI
                提取、对照原文逐条确认并核对与上月已发布版本的差异。
              </p>
              {canCreateFormulaVersion && onCreateFormulaVersion ? (
                <Button type="button" size="sm" variant="primary" className="mt-2" onPress={onCreateFormulaVersion}>
                  <FilePlus2 className="size-3.5" aria-hidden="true" />
                  新建首个公式版本
                </Button>
              ) : null}
            </div>
          ) : (
            <div
              ref={tableScrollRef}
              data-table-scroll="true"
              data-ping-left={pingLeft ? 'true' : 'false'}
              data-ping-right={pingRight ? 'true' : 'false'}
              className="overflow-x-auto"
            >
              <table
                aria-label="公式版本概览表"
                className="w-full min-w-[840px] border-separate border-spacing-0 text-left text-xs"
              >
                <thead>
                  <tr className="bg-surface-secondary text-foreground">
                    <th className="border-b border-separator px-4 py-2.5 font-semibold whitespace-nowrap">生效月份</th>
                    <th className="border-b border-separator px-4 py-2.5 font-semibold whitespace-nowrap">版本号</th>
                    <th className="border-b border-separator px-4 py-2.5 font-semibold whitespace-nowrap">当前状态</th>
                    <th className="border-b border-separator px-4 py-2.5 font-semibold whitespace-nowrap">指标确认</th>
                    <th className="border-b border-separator px-4 py-2.5 font-semibold whitespace-nowrap">试算状态</th>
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
                  {versions.map((ver) => {
                    const verStatus = FORMULA_VERSION_STATUS_META[ver.status]
                    const isImmutable =
                      ver.status === AssessmentFormulaVersionStatus.published ||
                      ver.status === AssessmentFormulaVersionStatus.superseded
                    const linkedApprovalId = ver.published_approval_id ?? ver.pending_approval_id
                    const matchedApproval = linkedApprovalId ? approvalById.get(linkedApprovalId) : undefined
                    const matchedDisplayName = matchedApproval?.initiator.display_name?.trim() || ''
                    const matchedUsername = matchedApproval?.initiator.username?.trim() || ''
                    const publisherText = matchedApproval
                      ? matchedDisplayName && matchedUsername
                        ? `${matchedDisplayName}（${matchedUsername}）`
                        : matchedDisplayName || matchedUsername || EMPTY_DISPLAY
                      : linkedApprovalId
                        ? `审批单 #${linkedApprovalId.slice(0, 8)}`
                        : EMPTY_DISPLAY
                    const rowActions: ProRowActionItem[] = []
                    if (onOpenVersionWorkbench) {
                      rowActions.push({
                        key: 'workbench',
                        label: '进入工作台',
                        onPress: () => {
                          onOpenVersionWorkbench(ver.id)
                        },
                      })
                    }
                    if (canCreateFormulaVersion && isImmutable && onCreateFormulaRevision) {
                      rowActions.push({
                        key: 'revise',
                        label: '新建修订版',
                        onPress: () => {
                          onCreateFormulaRevision(ver)
                        },
                      })
                    }
                    return (
                      <tr key={ver.id} className="group/tr transition-colors hover:bg-surface-secondary">
                        <td className="border-b border-separator px-4 py-3 font-mono font-medium whitespace-nowrap text-foreground tabular-nums">
                          {ver.effective_month}
                        </td>
                        <td className="border-b border-separator px-4 py-3 font-mono whitespace-nowrap text-foreground tabular-nums">
                          v{formatNumber(ver.version_no)}
                        </td>
                        <td className="border-b border-separator px-4 py-3 whitespace-nowrap">
                          <div className="flex flex-col gap-1">
                            <ProStatusDot tone={verStatus.tone} label={verStatus.label} />
                            {ver.extraction_error ? (
                              <span className="max-w-[200px] truncate text-xs text-danger" title={ver.extraction_error}>
                                提取异常：{ver.extraction_error}
                              </span>
                            ) : null}
                          </div>
                        </td>
                        <td className="border-b border-separator px-4 py-3 whitespace-nowrap">
                          {renderMetricConfirmationStatus(ver)}
                        </td>
                        <td className="border-b border-separator px-4 py-3 whitespace-nowrap">
                          <ProChip tone={ver.trial_passed ? 'success' : 'default'}>
                            {ver.trial_passed ? '已通过试算' : '待试算'}
                          </ProChip>
                        </td>
                        <td className="border-b border-separator px-4 py-3 whitespace-nowrap text-foreground">
                          {publisherText}
                        </td>
                        <td className="border-b border-separator px-4 py-3 whitespace-nowrap text-muted tabular-nums">
                          {formatDateTime(ver.published_at, { emptyText: EMPTY_DISPLAY })}
                        </td>
                        <td className="border-b border-separator px-4 py-3 whitespace-nowrap text-muted tabular-nums">
                          {formatDateTime(ver.updated_at, { emptyText: EMPTY_DISPLAY })}
                        </td>
                        <td
                          data-sticky-edge="right"
                          className="sticky right-0 z-10 border-b border-separator bg-surface px-4 py-2.5 text-right whitespace-nowrap group-hover/tr:bg-surface-secondary"
                        >
                          <ProRowActions items={rowActions} />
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
    </div>
  )
}
