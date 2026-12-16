import { Button } from '@heroui/react'
import { useEffect, useState } from 'react'
import { useStore } from 'zustand'
import type { AnalysisFieldBinding, AnalysisPlanOutline, AnalysisPlanSource } from '@/api/generated/model'
import { modelAccessLevelLabel } from '@/features/canvas/assistant'
import { getProposalStaleReason, type CollaborativeProposalBase, type ProposalEditor } from '@/features/canvas/proposal'
import { formatDateTimeMinute, formatNumber } from '@/lib/format'

export interface PendingPlanState {
  conversationId: string
  originalQuestion: string
  base: CollaborativeProposalBase
  outline: AnalysisPlanOutline
  status: 'pending' | 'confirmed' | 'cancelled' | 'expired'
  conflictMessage?: string
}

const SOURCE_KIND_LABELS: Record<AnalysisPlanSource['source_kind'], string> = {
  excel: '本地文件',
  file: '持久文件',
  derived: '派生数据集',
  external: '外部库表',
  employees: '员工视图',
  departments: '部门视图',
}

const USAGE_LABELS: Record<NonNullable<AnalysisFieldBinding['usage']>, string> = {
  group_by: '分组维度',
  measure: '汇总度量',
  axis: '图表横轴',
  join_key: '关联键',
  filter: '筛选列',
  deduplicate: '去重键',
  org_match: '经办匹配列',
  sort: '排序列',
  select: '输出列',
  code_input: '代码输入',
  candidate: '候选字段',
}

interface AnalysisPlanOutlineCardProps {
  plan: PendingPlanState
  editor: ProposalEditor
  busy: boolean
  streaming: boolean
  onConfirm: (plan: PendingPlanState) => void
  onRevise: (plan: PendingPlanState) => void
  onCancel: (plan: PendingPlanState) => void
}

export function AnalysisPlanOutlineCard({
  plan,
  editor,
  busy,
  streaming,
  onConfirm,
  onRevise,
  onCancel,
}: AnalysisPlanOutlineCardProps) {
  // 订阅画布工作区 revision、workspaceId、saved 与 current，直接读取字段以确保 React Compiler 依赖追踪即时重算过期态。
  const workspace = useStore(editor.store)
  const { outline } = plan
  const [nowMs, setNowMs] = useState(() => Date.now())
  const deadline = Date.parse(outline.expires_at)
  const timeExpired = Number.isFinite(deadline) && nowMs >= deadline

  useEffect(() => {
    if (plan.status !== 'pending' || !Number.isFinite(deadline)) return
    const remaining = deadline - Date.now()
    if (remaining <= 0) return
    const timer = window.setTimeout(
      () => {
        setNowMs(Date.now())
      },
      Math.min(remaining, 2_147_483_647),
    )
    return () => {
      window.clearTimeout(timer)
    }
  }, [deadline, plan.status])

  const localStaleReason =
    plan.status === 'pending'
      ? workspace.workspaceId !== plan.base.workspace_id
        ? '已切换画布工作区，待确认分析方案已失效，请重新规划。'
        : workspace.saved?.id !== plan.base.draft.canvas_id || workspace.saved?.version !== plan.base.draft.version
          ? '上游画布正式版本已变更，待确认分析方案已失效，请重新规划。'
          : workspace.revision !== plan.base.revision
            ? '上游画布草稿或字段已变更，待确认分析方案已失效，请重新规划。'
            : getProposalStaleReason(editor, plan.base, outline.source_versions)
      : null
  const effectiveExpired =
    plan.status === 'expired' || (plan.status === 'pending' && (timeExpired || Boolean(localStaleReason)))
  const staleNotice =
    plan.conflictMessage ?? localStaleReason ?? (timeExpired ? '待确认分析方案已超时过期，请重新发起规划。' : null)

  const statusMeta =
    plan.status === 'confirmed'
      ? {
          label: '已确认',
          heading: '已确认分析方案',
          badgeClass: 'border-success-border bg-success-soft text-success-soft-foreground',
        }
      : plan.status === 'cancelled'
        ? {
            label: '已取消',
            heading: '已取消分析方案',
            badgeClass: 'border-separator bg-surface-secondary text-muted',
          }
        : effectiveExpired
          ? {
              label: '已失效',
              heading: '分析方案已失效',
              badgeClass: 'border-warning-border bg-warning-soft text-warning-soft-foreground',
            }
          : {
              label: '待确认',
              heading: '待确认分析方案',
              badgeClass: 'border-accent-border bg-accent-soft text-accent-soft-foreground',
            }

  const sources = outline.sources ?? []
  const bindings = outline.field_bindings ?? []
  const methodologyNotes = outline.methodology_notes ?? []
  const riskWarnings = outline.risk_warnings ?? []
  const requiredLevel = outline.required_model_access_level ?? 'schema'

  return (
    <section
      aria-label="分析方案确认卡片"
      className="flex flex-col gap-2 rounded-lg border border-separator bg-surface p-3 text-xs leading-relaxed text-foreground"
    >
      <div className="flex flex-wrap items-center justify-between gap-1.5">
        <div className="flex flex-wrap items-center gap-1.5">
          <h3 className="font-semibold text-foreground">{statusMeta.heading}</h3>
          <span className={`rounded-sm border px-1.5 py-0.5 text-[11px] font-medium ${statusMeta.badgeClass}`}>
            {statusMeta.label}
          </span>
        </div>
        <span className="rounded-sm border border-separator bg-surface-secondary px-1.5 py-0.5 text-[11px] text-muted">
          预计模型访问档位：{modelAccessLevelLabel(requiredLevel)}
        </span>
      </div>

      <div className="flex flex-wrap items-center gap-x-3 gap-y-1 rounded-md bg-surface-secondary px-2 py-1.5 text-muted tabular-nums">
        <span>共 {formatNumber(outline.steps.length)} 个步骤</span>
        <span>有效期至 {formatDateTimeMinute(outline.expires_at)}</span>
        {sources.length > 0 && (
          <span>
            涉及来源：
            {sources.map((src) => `${src.label}（${SOURCE_KIND_LABELS[src.source_kind]}）`).join('、')}
          </span>
        )}
      </div>

      {plan.status === 'confirmed' ? (
        <p
          role="status"
          className="rounded-md border border-success-border bg-success-soft p-2 text-success-soft-foreground"
        >
          已按确认方案生成待审阅提案，请在下方核对画布差异后再手动应用到工作副本。
        </p>
      ) : plan.status === 'cancelled' ? (
        <p role="status" className="text-muted">
          已取消本次复杂分析方案。可修改要求后重新规划，未生成或写入任何画布提案。
        </p>
      ) : (
        <>
          {outline.complexity_reasons.length > 0 && (
            <div className="grid gap-1">
              <p className="font-medium text-foreground">需要前置确认的原因</p>
              <ul className="list-disc space-y-0.5 pl-4 text-muted">
                {outline.complexity_reasons.map((reason) => (
                  <li key={reason}>{reason}</li>
                ))}
              </ul>
            </div>
          )}

          <div className="grid gap-1">
            <p className="font-medium text-foreground">执行步骤大纲</p>
            <ol className="grid gap-1">
              {outline.steps.map((step) => (
                <li
                  key={`${String(step.step_no)}-${step.node_type}`}
                  className="flex items-start gap-2 rounded-md border border-separator bg-surface-secondary/70 px-2 py-1.5"
                >
                  <span className="mt-0.5 inline-flex size-4 shrink-0 items-center justify-center rounded-sm bg-accent-soft text-[11px] font-medium text-accent-soft-foreground tabular-nums">
                    {step.step_no}
                  </span>
                  <div className="min-w-0 flex-1 break-words">
                    <span className="font-medium text-foreground">{step.action_label}</span>
                    <span className="text-muted"> · {step.summary}</span>
                  </div>
                </li>
              ))}
            </ol>
          </div>

          {bindings.length > 0 && (
            <div className="grid gap-1 rounded-md border border-separator bg-surface-secondary/60 p-2">
              <p className="font-medium text-foreground">涉及字段绑定</p>
              <ul className="grid gap-0.5 text-muted">
                {bindings.map((item) => (
                  <li key={`${item.source_node_id ?? item.dataset_id ?? ''}-${item.field_id}-${item.usage ?? ''}`}>
                    {item.usage ? USAGE_LABELS[item.usage] : '绑定字段'}：{item.label}
                    {item.field_id !== item.label ? `（${item.field_id}）` : ''} ·{' '}
                    {SOURCE_KIND_LABELS[item.source_kind]}
                  </li>
                ))}
              </ul>
            </div>
          )}

          {methodologyNotes.length > 0 && (
            <div className="grid gap-1">
              <p className="font-medium text-foreground">统计与清洗口径</p>
              <ul className="list-disc space-y-0.5 pl-4 text-muted">
                {methodologyNotes.map((note) => (
                  <li key={note}>{note}</li>
                ))}
              </ul>
            </div>
          )}

          {riskWarnings.length > 0 && (
            <div className="grid gap-1 rounded-md border border-warning-border bg-warning-soft p-2 text-warning-soft-foreground">
              <p className="font-medium">风险与边界提示</p>
              <ul className="list-disc space-y-0.5 pl-4">
                {riskWarnings.map((warning) => (
                  <li key={warning}>{warning}</li>
                ))}
              </ul>
            </div>
          )}

          {effectiveExpired && staleNotice && (
            <div
              role="alert"
              className="grid gap-1 rounded-md border border-danger-border bg-danger-soft p-2 text-danger-soft-foreground"
            >
              <p className="font-medium">方案基线或状态已变更，无法继续确认</p>
              <p>{staleNotice}</p>
            </div>
          )}

          <div className="flex flex-wrap items-center gap-1.5 pt-1">
            <Button
              size="sm"
              isDisabled={busy || streaming || editor.blocked || effectiveExpired}
              onPress={() => {
                onConfirm(plan)
              }}
            >
              确认方案并生成提案
            </Button>
            <Button
              size="sm"
              variant="outline"
              isDisabled={busy || streaming}
              onPress={() => {
                onRevise(plan)
              }}
            >
              修改方案要求
            </Button>
            {!effectiveExpired && (
              <Button
                size="sm"
                variant="ghost"
                isDisabled={busy || streaming}
                onPress={() => {
                  onCancel(plan)
                }}
              >
                取消方案
              </Button>
            )}
          </div>
        </>
      )}
    </section>
  )
}
