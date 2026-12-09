import { Alert, Button, Modal, Spinner } from '@heroui/react'
import {
  AlertTriangle,
  Check,
  CheckCircle2,
  Clock,
  Copy,
  Database,
  FileCode2,
  RefreshCw,
  ShieldAlert,
} from 'lucide-react'
import { useState } from 'react'

import {
  AssessmentRunBatchStatus,
  type AssessmentRunBatchDetail,
  type InputValidationIssue,
} from '@/api/generated/model'
import { ProChip, ProStatusDot } from '@/components/common/ProChip'
import {
  ASSESSMENT_RUN_POLLING_INTERVAL_MS,
  ASSESSMENT_RUN_STAGE_LABELS,
  ASSESSMENT_RUN_STATUS_META,
  VALIDATION_DIMENSION_META,
} from '@/features/assessments/constants'
import { useAssessmentRunDetailQuery } from '@/features/assessments/hooks'
import {
  computeRunProgressPercent,
  formatDurationMs,
  isAssessmentRunActive,
  resolveRunPageError,
} from '@/features/assessments/utils/run-helpers'
import { EMPTY_DISPLAY, formatDateTime, formatNumber } from '@/lib/format'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export interface AssessmentRunDetailModalProps {
  batchId: string | null
  sessionManager?: SessionManager
  onClose: () => void
}

const STAGE_ORDER = ['fetching', 'validating', 'calculating', 'total'] as const

function CopyableMonoValue({ value, label }: { value: string; label: string }) {
  const [copied, setCopied] = useState(false)

  const handleCopy = async () => {
    try {
      await navigator.clipboard.writeText(value)
      setCopied(true)
      window.setTimeout(() => {
        setCopied(false)
      }, 1600)
    } catch {
      // 忽略无剪贴板权限环境
    }
  }

  return (
    <div className="flex items-start justify-between gap-2">
      <code className="min-w-0 flex-1 font-mono text-xs break-all text-foreground">{value}</code>
      <Button
        type="button"
        isIconOnly
        size="sm"
        variant="ghost"
        aria-label={copied ? `已复制${label}` : `复制${label}`}
        onPress={() => {
          void handleCopy()
        }}
        className="size-6 min-w-6 shrink-0"
      >
        {copied ? (
          <Check className="size-3.5 text-success" aria-hidden="true" />
        ) : (
          <Copy className="size-3.5 text-muted" aria-hidden="true" />
        )}
      </Button>
    </div>
  )
}

function ValidationIssuesSection({ issues }: { issues: readonly InputValidationIssue[] }) {
  return (
    <section aria-label="输入校验与失败问题清单" className="flex flex-col gap-2.5">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-1.5">
          <ShieldAlert className="size-4 text-danger" aria-hidden="true" />
          <h3 className="text-sm font-semibold text-foreground">
            问题清单（共 <span className="tabular-nums">{formatNumber(issues.length)}</span> 项）
          </h3>
        </div>
        <span className="text-xs text-muted">请按下方指引完成数据清洗或档案维护后，重新发起本月计算</span>
      </div>

      <div className="flex flex-col gap-2.5">
        {issues.map((issue, index) => {
          const meta = VALIDATION_DIMENSION_META[issue.dimension]
          const sampleKeys = issue.sample_keys ?? []
          return (
            <article
              key={`${issue.dimension}-${issue.code}-${issue.column ?? 'none'}-${String(index)}`}
              className="flex flex-col gap-2 rounded-md border border-separator bg-surface p-3"
            >
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex flex-wrap items-center gap-1.5">
                  <ProChip tone={meta.chipColor}>{meta.label}</ProChip>
                  {issue.column ? (
                    <span className="rounded-sm border border-separator bg-surface-secondary px-1.5 py-0.5 font-mono text-xs text-foreground">
                      列：{issue.column}
                    </span>
                  ) : null}
                  <span className="font-mono text-xs text-muted">{issue.code}</span>
                </div>
                {typeof issue.affected_count === 'number' && issue.affected_count > 0 ? (
                  <span className="text-xs font-medium text-danger tabular-nums">
                    影响 {formatNumber(issue.affected_count)} 条
                  </span>
                ) : null}
              </div>

              <p className="text-sm leading-relaxed text-foreground">{issue.message}</p>

              {sampleKeys.length > 0 ? (
                <div className="flex flex-col gap-1">
                  <span className="text-xs font-medium text-muted">
                    受影响员工工号（显示 {formatNumber(sampleKeys.length)} 项）：
                  </span>
                  <div className="flex flex-wrap gap-1.5">
                    {sampleKeys.map((sampleKey) => (
                      <code
                        key={sampleKey}
                        className="rounded-sm border border-separator bg-surface-secondary px-1.5 py-0.5 font-mono text-xs text-foreground"
                      >
                        {sampleKey}
                      </code>
                    ))}
                  </div>
                </div>
              ) : null}

              <p className="rounded-sm bg-surface-secondary px-2.5 py-1.5 text-xs leading-relaxed text-muted">
                处理建议：{meta.guidance}
              </p>
            </article>
          )
        })}
      </div>
    </section>
  )
}

function BatchDetailBody({ detail }: { detail: AssessmentRunBatchDetail }) {
  const statusMeta = ASSESSMENT_RUN_STATUS_META[detail.status]
  const progressPercent = computeRunProgressPercent(detail)
  const timings = detail.stage_timings_ms ?? {}
  const issues = detail.validation_issues ?? []

  return (
    <div className="flex flex-col gap-4">
      <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2 lg:grid-cols-4">
        <div className="rounded-md border border-separator bg-surface-secondary p-2.5">
          <div className="text-xs text-muted">考核方案</div>
          <div className="mt-0.5 truncate text-sm font-medium text-foreground" title={detail.scheme_name}>
            {detail.scheme_name}
          </div>
          <div className="truncate font-mono text-xs text-muted" title={detail.scheme_code}>
            {detail.scheme_code}
          </div>
        </div>
        <div className="rounded-md border border-separator bg-surface-secondary p-2.5">
          <div className="text-xs text-muted">计算考核月份</div>
          <div className="mt-0.5 text-sm font-semibold text-foreground tabular-nums">{detail.assessment_month}</div>
          <div className="text-xs text-muted">{detail.is_current ? '当前现行生效批次' : '历史 / 待生效批次'}</div>
        </div>
        <div className="rounded-md border border-separator bg-surface-secondary p-2.5">
          <div className="text-xs text-muted">所用公式版本</div>
          <div className="mt-0.5 font-mono text-sm font-semibold text-foreground tabular-nums">
            v{formatNumber(detail.formula_version_no)}
          </div>
          <div className="text-xs text-muted tabular-nums">自 {detail.formula_effective_month} 起生效</div>
        </div>
        <div className="rounded-md border border-separator bg-surface-secondary p-2.5">
          <div className="text-xs text-muted">发起人与时间</div>
          <div className="mt-0.5 truncate text-sm font-medium text-foreground" title={detail.initiator_name}>
            {detail.initiator_name}
          </div>
          <div className="text-xs text-muted tabular-nums">
            {formatDateTime(detail.created_at, { emptyText: EMPTY_DISPLAY })}
          </div>
        </div>
      </div>

      <div className="flex flex-col gap-2 rounded-md border border-separator bg-surface p-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <ProStatusDot tone={statusMeta.tone} label={statusMeta.label} />
            {detail.stage_label ? <span className="text-xs text-muted">{detail.stage_label}</span> : null}
          </div>
          <span className="font-mono text-xs font-medium text-foreground tabular-nums">{progressPercent}%</span>
        </div>
        <div
          role="progressbar"
          aria-label="计算批次执行进度"
          aria-valuemin={0}
          aria-valuemax={100}
          aria-valuenow={progressPercent}
          className="h-2 w-full overflow-hidden rounded-sm bg-surface-secondary"
        >
          <div
            className={`h-full rounded-sm transition-[width] duration-200 motion-reduce:transition-none ${
              detail.status === AssessmentRunBatchStatus.failed
                ? 'bg-danger'
                : detail.status === AssessmentRunBatchStatus.succeeded
                  ? 'bg-success'
                  : 'bg-accent'
            }`}
            style={{ width: `${String(progressPercent)}%` }}
          />
        </div>
        <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-muted tabular-nums">
          <span>开始时间：{formatDateTime(detail.started_at, { emptyText: EMPTY_DISPLAY })}</span>
          <span>完成时间：{formatDateTime(detail.completed_at, { emptyText: EMPTY_DISPLAY })}</span>
        </div>
      </div>

      {detail.status === AssessmentRunBatchStatus.failed && detail.error_message ? (
        <div role="alert">
          <Alert status="danger">
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Title>本次月度计算未通过</Alert.Title>
              <Alert.Description>{detail.error_message}（本次失败未覆盖或影响该月已有生效结果。）</Alert.Description>
            </Alert.Content>
          </Alert>
        </div>
      ) : null}

      {issues.length > 0 ? <ValidationIssuesSection issues={issues} /> : null}

      {detail.status === AssessmentRunBatchStatus.succeeded ? (
        <Alert status="success">
          <Alert.Indicator />
          <Alert.Content>
            <Alert.Title>输入快照校验与向量化计算已通过</Alert.Title>
            <Alert.Description>
              已固化{' '}
              {detail.input_row_count !== null && detail.input_row_count !== undefined
                ? formatNumber(detail.input_row_count)
                : '0'}{' '}
              条输入快照记录并通过五维数据校验，计算引擎执行无异常。
            </Alert.Description>
          </Alert.Content>
        </Alert>
      ) : null}

      <section aria-label="各阶段执行耗时" className="flex flex-col gap-2">
        <div className="flex items-center gap-1.5">
          <Clock className="size-4 text-muted" aria-hidden="true" />
          <h3 className="text-sm font-semibold text-foreground">阶段耗时明细</h3>
        </div>
        <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
          {STAGE_ORDER.map((stageKey) => {
            const rawMs = timings[stageKey]
            return (
              <div key={stageKey} className="rounded-md border border-separator bg-surface-secondary px-2.5 py-2">
                <div className="text-xs text-muted">{ASSESSMENT_RUN_STAGE_LABELS[stageKey] ?? stageKey}</div>
                <div className="mt-1 font-mono text-sm font-medium text-foreground tabular-nums">
                  {formatDurationMs(rawMs)}
                </div>
              </div>
            )
          })}
        </div>
      </section>

      <section aria-label="输入快照与取数配置快照" className="flex flex-col gap-2">
        <div className="flex items-center gap-1.5">
          <Database className="size-4 text-muted" aria-hidden="true" />
          <h3 className="text-sm font-semibold text-foreground">输入快照与取数留痕</h3>
        </div>
        <div className="flex flex-col gap-2.5 rounded-md border border-separator bg-surface p-3">
          <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
            <div>
              <div className="text-xs text-muted">输入快照行数</div>
              <div className="mt-0.5 font-mono text-sm font-medium text-foreground tabular-nums">
                {detail.input_row_count !== null && detail.input_row_count !== undefined
                  ? `${formatNumber(detail.input_row_count)} 行`
                  : EMPTY_DISPLAY}
              </div>
            </div>
            <div>
              <div className="text-xs text-muted">关联业务数据源</div>
              <div className="mt-0.5 text-sm font-medium text-foreground">
                {detail.fetch_config_snapshot.data_source_name}{' '}
                <span className="font-mono text-xs text-muted">({detail.fetch_config_snapshot.data_source_code})</span>
              </div>
            </div>
          </div>

          <div>
            <div className="text-xs text-muted">输入快照 SHA-256 校验摘要</div>
            <div className="mt-0.5">
              {detail.input_snapshot_sha256 ? (
                <CopyableMonoValue value={detail.input_snapshot_sha256} label="SHA-256 摘要" />
              ) : (
                <span className="text-xs text-muted">{EMPTY_DISPLAY}</span>
              )}
            </div>
          </div>

          {detail.input_snapshot_storage_key ? (
            <div>
              <div className="text-xs text-muted">租户文件命名空间存储键</div>
              <div className="mt-0.5">
                <CopyableMonoValue value={detail.input_snapshot_storage_key} label="存储键" />
              </div>
            </div>
          ) : null}

          <div>
            <div className="flex items-center gap-1.5 text-xs text-muted">
              <FileCode2 className="size-3.5" aria-hidden="true" />
              <span>发起时固化的只读取数 SQL</span>
            </div>
            <pre className="mt-1 max-h-40 overflow-auto rounded-md border border-separator bg-surface-secondary p-2.5 font-mono text-xs leading-relaxed whitespace-pre-wrap text-foreground">
              {detail.fetch_config_snapshot.fetch_sql}
            </pre>
          </div>
        </div>
      </section>
    </div>
  )
}

export function AssessmentRunDetailModal({
  batchId,
  sessionManager = defaultSessionManager,
  onClose,
}: AssessmentRunDetailModalProps) {
  const isOpen = batchId !== null
  const [pollActive, setPollActive] = useState(false)

  const detailQuery = useAssessmentRunDetailQuery(batchId, sessionManager, {
    enabled: isOpen,
    refetchInterval: pollActive ? ASSESSMENT_RUN_POLLING_INTERVAL_MS : false,
  })

  const detail = detailQuery.data?.status === 200 ? detailQuery.data.data : null
  const nextPollActive = detail !== null && isAssessmentRunActive(detail.status)
  if (nextPollActive !== pollActive) {
    setPollActive(nextPollActive)
  }

  const isFailed = detail?.status === AssessmentRunBatchStatus.failed
  const statusMeta = detail ? ASSESSMENT_RUN_STATUS_META[detail.status] : null

  return (
    <Modal.Backdrop
      isOpen={isOpen}
      onOpenChange={(open) => {
        if (!open) {
          onClose()
        }
      }}
    >
      <Modal.Container placement="center">
        <Modal.Dialog className="flex max-h-[min(85dvh,840px)] w-full max-w-[880px] flex-col overflow-hidden rounded-lg">
          <Modal.Header className="flex shrink-0 flex-wrap items-center justify-between gap-2">
            <div className="flex min-w-0 items-center gap-2.5">
              <Modal.Icon
                className={
                  isFailed
                    ? 'bg-danger-soft text-danger-soft-foreground'
                    : detail?.status === AssessmentRunBatchStatus.succeeded
                      ? 'bg-success-soft text-success-soft-foreground'
                      : 'bg-accent-soft text-accent-soft-foreground'
                }
              >
                {isFailed ? (
                  <AlertTriangle className="size-5" aria-hidden="true" />
                ) : (
                  <CheckCircle2 className="size-5" aria-hidden="true" />
                )}
              </Modal.Icon>
              <div className="min-w-0">
                <Modal.Heading>{isFailed ? '失败问题清单与批次详情' : '计算批次详情'}</Modal.Heading>
                {batchId ? <p className="truncate font-mono text-xs text-muted">批次 ID：{batchId}</p> : null}
              </div>
            </div>
            {statusMeta ? (
              <div className="flex items-center gap-1.5">
                <ProChip tone={statusMeta.chipColor}>{statusMeta.label}</ProChip>
                {detail?.is_current ? <ProChip tone="success">现行生效</ProChip> : null}
              </div>
            ) : null}
          </Modal.Header>

          <Modal.Body className="flex min-h-0 flex-1 flex-col gap-4 overflow-y-auto overscroll-contain">
            {detailQuery.isPending ? (
              <div className="flex flex-col items-center justify-center gap-2 py-12">
                <Spinner size="md" aria-label="正在加载计算批次详情" />
                <span className="text-xs text-muted">正在加载计算批次详情…</span>
              </div>
            ) : detailQuery.isError ? (
              <div role="alert">
                <Alert status="danger">
                  <Alert.Indicator />
                  <Alert.Content>
                    <Alert.Title>加载计算批次详情失败</Alert.Title>
                    <Alert.Description>{resolveRunPageError(detailQuery.error)}</Alert.Description>
                  </Alert.Content>
                </Alert>
              </div>
            ) : detail ? (
              <BatchDetailBody detail={detail} />
            ) : null}
          </Modal.Body>

          <Modal.Footer className="flex shrink-0 flex-wrap items-center justify-between gap-2">
            <div>
              {detailQuery.isError || (detail && isAssessmentRunActive(detail.status)) ? (
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  isPending={detailQuery.isFetching}
                  onPress={() => {
                    void detailQuery.refetch()
                  }}
                >
                  <RefreshCw className="size-3.5" aria-hidden="true" />
                  刷新状态
                </Button>
              ) : null}
            </div>
            <Button type="button" size="sm" variant="primary" onPress={onClose}>
              关闭
            </Button>
          </Modal.Footer>
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
