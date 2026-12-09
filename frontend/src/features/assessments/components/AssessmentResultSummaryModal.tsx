import { Button, Modal } from '@heroui/react'
import { Award } from 'lucide-react'

import { FieldPolicyLevel, type AssessmentResultItem } from '@/api/generated/model'
import { ProChip } from '@/components/common/ProChip'
import { EMPTY_DISPLAY, formatDateTime, formatNumber, formatPercent } from '@/lib/format'

export interface AssessmentResultSummaryModalProps {
  item: AssessmentResultItem | null
  onClose: () => void
}

function formatScore(value: number | null | undefined): string {
  return formatNumber(value, { minimumFractionDigits: 2, maximumFractionDigits: 2 })
}

export function AssessmentResultSummaryModal({ item, onClose }: AssessmentResultSummaryModalProps) {
  const isOpen = item !== null
  const summaries = item?.metric_summaries ?? []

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
        <Modal.Dialog className="flex max-h-[min(85dvh,840px)] w-full max-w-[760px] flex-col overflow-hidden rounded-lg">
          <Modal.Header className="flex shrink-0 flex-wrap items-center justify-between gap-2">
            <div className="flex min-w-0 items-center gap-2.5">
              <Modal.Icon className="bg-accent-soft text-accent-soft-foreground">
                <Award className="size-5" aria-hidden="true" />
              </Modal.Icon>
              <div className="min-w-0">
                <Modal.Heading>考核结果摘要</Modal.Heading>
                {item ? (
                  <p className="truncate text-xs text-muted">
                    {item.employee_name}（{item.employee_no}）· {item.assessment_month}
                  </p>
                ) : null}
              </div>
            </div>
            {item ? (
              <div className="flex items-center gap-1.5">
                <ProChip tone={item.is_current_batch ? 'success' : 'default'}>
                  {item.is_current_batch ? '当前生效批次' : '历史计算批次'}
                </ProChip>
                <ProChip tone="accent" className="tabular-nums">
                  公式 v{formatNumber(item.formula_version_no)}
                </ProChip>
              </div>
            ) : null}
          </Modal.Header>

          <Modal.Body className="flex min-h-0 flex-1 flex-col gap-4 overflow-y-auto overscroll-contain">
            {item ? (
              <>
                <section aria-label="计算固化信息" className="grid grid-cols-1 gap-3 sm:grid-cols-3">
                  <div className="rounded-md border border-separator bg-surface-secondary px-3 py-2.5">
                    <p className="text-xs text-muted">综合总分</p>
                    <p className="mt-1 text-xl font-semibold text-foreground tabular-nums">
                      {formatScore(item.total_score)}
                    </p>
                  </div>
                  <div className="rounded-md border border-separator bg-surface-secondary px-3 py-2.5">
                    <p className="text-xs text-muted">批次排名 / 部门排名</p>
                    <p className="mt-1 text-xl font-semibold text-foreground tabular-nums">
                      第 {formatNumber(item.rank)} 名
                      <span className="ml-2 text-xs font-normal text-muted">
                        部门第 {formatNumber(item.department_rank)}
                      </span>
                    </p>
                  </div>
                  <div className="rounded-md border border-separator bg-surface-secondary px-3 py-2.5">
                    <p className="text-xs text-muted">计算时固化部门</p>
                    <p className="mt-1 truncate text-sm font-medium text-foreground" title={item.department_name}>
                      {item.department_name}
                    </p>
                    <p className="mt-0.5 text-xs text-muted tabular-nums">
                      落库于 {formatDateTime(item.calculated_at)}
                    </p>
                  </div>
                </section>

                <dl className="grid grid-cols-1 gap-x-4 gap-y-2 rounded-md border border-separator bg-surface px-3.5 py-3 text-xs sm:grid-cols-2">
                  <div className="flex items-center justify-between gap-2">
                    <dt className="text-muted">考核方案</dt>
                    <dd className="truncate font-medium text-foreground" title={item.scheme_name}>
                      {item.scheme_name}
                    </dd>
                  </div>
                  <div className="flex items-center justify-between gap-2">
                    <dt className="text-muted">公式生效月</dt>
                    <dd className="font-mono text-foreground tabular-nums">{item.formula_effective_month}</dd>
                  </div>
                  <div className="flex items-center justify-between gap-2">
                    <dt className="text-muted">手机号（按固化部门字段策略）</dt>
                    <dd className="flex items-center gap-1.5">
                      {item.employee_phone_level === FieldPolicyLevel.hide ? (
                        <ProChip tone="default">已隐藏</ProChip>
                      ) : (
                        <>
                          <span className="font-mono text-foreground tabular-nums">
                            {item.employee_phone ?? EMPTY_DISPLAY}
                          </span>
                          {item.employee_phone_level === FieldPolicyLevel.mask ? (
                            <ProChip tone="warning">脱敏</ProChip>
                          ) : null}
                        </>
                      )}
                    </dd>
                  </div>
                  <div className="flex items-center justify-between gap-2">
                    <dt className="text-muted">批次编号</dt>
                    <dd className="truncate font-mono text-muted" title={item.batch_id}>
                      {item.batch_id.slice(0, 12)}…
                    </dd>
                  </div>
                </dl>

                <section aria-label="逐指标得分概览" className="flex flex-col gap-2">
                  <h3 className="text-sm font-semibold text-foreground">
                    逐指标得分概览（{formatNumber(summaries.length)} 项）
                  </h3>
                  {summaries.length === 0 ? (
                    <p className="rounded-md border border-separator bg-surface-secondary px-3 py-4 text-center text-xs text-muted">
                      暂无指标得分摘要记录
                    </p>
                  ) : (
                    <div className="overflow-x-auto rounded-md border border-separator">
                      <table className="w-full border-collapse text-left text-xs">
                        <thead>
                          <tr className="border-b border-separator bg-surface-secondary text-muted">
                            <th className="px-3 py-2 font-medium">指标名称</th>
                            <th className="px-3 py-2 text-right font-medium">分项得分</th>
                            <th className="px-3 py-2 text-right font-medium">权重</th>
                            <th className="px-3 py-2 text-right font-medium">加权得分</th>
                          </tr>
                        </thead>
                        <tbody>
                          {summaries.map((metric) => (
                            <tr key={metric.metric_code} className="border-b border-separator last:border-b-0">
                              <td className="px-3 py-2">
                                <div className="font-medium text-foreground">{metric.metric_name}</div>
                                <div className="font-mono text-[11px] text-muted">{metric.metric_code}</div>
                              </td>
                              <td className="px-3 py-2 text-right font-mono text-foreground tabular-nums">
                                {formatScore(metric.final_metric_score)}
                              </td>
                              <td className="px-3 py-2 text-right font-mono text-muted tabular-nums">
                                {formatPercent(metric.weight, { maximumFractionDigits: 1 })}
                              </td>
                              <td className="px-3 py-2 text-right font-mono font-medium text-foreground tabular-nums">
                                {formatScore(metric.weighted_score)}
                              </td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  )}
                </section>
              </>
            ) : null}
          </Modal.Body>

          <Modal.Footer className="flex shrink-0 items-center justify-end gap-2">
            <Button type="button" size="sm" variant="primary" onPress={onClose}>
              关闭
            </Button>
          </Modal.Footer>
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
