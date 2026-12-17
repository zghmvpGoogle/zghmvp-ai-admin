import { Alert, Button, Card, Checkbox, Modal } from '@heroui/react'
import { Check, Sparkles } from 'lucide-react'
import { useMemo, useState } from 'react'

import {
  DashboardProposeRequestFocusStyle,
  type AnalysisProjectItem,
  type CanvasItem,
  type DashboardProposalResponse,
} from '@/api/generated/model'
import { useProposeAnalysisDashboard } from '@/api/generated/react-query/analysis/analysis'
import { FormField } from '@/components/common/FormField'
import { ProChip } from '@/components/common/ProChip'
import { ProNumberInput } from '@/components/common/ProNumberInput'
import { ProSelect, type ProSelectOption } from '@/components/common/ProSelect'
import {
  DASHBOARD_CARD_VISUAL_LABELS,
  resolveVisualTypeFromWidget,
} from '@/features/analysis-deliverables/dashboards/dashboard-helpers'
import { formatDeliverableError } from '@/features/analysis-deliverables/utils/errors'
import { buildProjectAssignmentOptions, SCOPE_STANDALONE } from '@/features/analysis-deliverables/utils/scope'
import { formatNumber } from '@/lib/format'

const FOCUS_STYLE_OPTIONS: readonly ProSelectOption[] = [
  { value: DashboardProposeRequestFocusStyle.executive_overview, label: '高管总览（核心 KPI + 关键趋势）' },
  { value: DashboardProposeRequestFocusStyle.trend_diagnosis, label: '趋势诊断（波动追踪 + 异常下钻）' },
  { value: DashboardProposeRequestFocusStyle.comparison_matrix, label: '对比矩阵（多维对比 + 联动筛选）' },
  { value: DashboardProposeRequestFocusStyle.detail_audit, label: '明细核查（结构汇总 + 明细表格）' },
]

export interface DashboardAiProposeModalProps {
  isOpen: boolean
  canvases: readonly CanvasItem[]
  projects: readonly AnalysisProjectItem[]
  canCreateDashboard: boolean
  canApplyToCurrentDraft: boolean
  isApplying: boolean
  onClose: () => void
  onConfirmCreate: (proposal: DashboardProposalResponse, projectId: string | null) => void
  onApplyToCurrentDraft?: (proposal: DashboardProposalResponse) => void
}

export function DashboardAiProposeModal({
  isOpen,
  canvases,
  projects,
  canCreateDashboard,
  canApplyToCurrentDraft,
  isApplying,
  onClose,
  onConfirmCreate,
  onApplyToCurrentDraft,
}: DashboardAiProposeModalProps) {
  const proposeMutation = useProposeAnalysisDashboard()
  const [selectedCanvasIds, setSelectedCanvasIds] = useState<string[]>([])
  const [focusStyle, setFocusStyle] = useState<DashboardProposeRequestFocusStyle>(
    DashboardProposeRequestFocusStyle.executive_overview,
  )
  const [maxWidgets, setMaxWidgets] = useState<number>(6)
  const [projectScope, setProjectScope] = useState<string>(SCOPE_STANDALONE)
  const [proposal, setProposal] = useState<DashboardProposalResponse | null>(null)
  const [errorMsg, setErrorMsg] = useState<string | null>(null)

  const projectOptions = useMemo(() => buildProjectAssignmentOptions(projects), [projects])

  const toggleCanvas = (canvasId: string, selected: boolean) => {
    setErrorMsg(null)
    setSelectedCanvasIds((prev) => {
      if (selected) {
        if (prev.includes(canvasId)) return prev
        if (prev.length >= 5) {
          setErrorMsg('单次 AI 仪表盘提案最多选择 5 张已授权画布')
          return prev
        }
        return [...prev, canvasId]
      }
      return prev.filter((id) => id !== canvasId)
    })
  }

  const handleGenerateProposal = async () => {
    if (selectedCanvasIds.length === 0) {
      setErrorMsg('请至少选择 1 张已保存的分析画布作为提案来源')
      return
    }
    setErrorMsg(null)
    setProposal(null)
    try {
      const res = await proposeMutation.mutateAsync({
        data: {
          canvas_ids: selectedCanvasIds,
          focus_style: focusStyle,
          max_widgets: Math.max(2, Math.min(12, maxWidgets)),
          project_id: projectScope === SCOPE_STANDALONE ? null : projectScope,
        },
      })
      if (res.status === 200) {
        setProposal(res.data)
      }
    } catch (error) {
      setErrorMsg(formatDeliverableError(error, '生成 AI 仪表盘提案失败，请确认画布与模型访问策略允许后重试'))
    }
  }

  const handleClose = () => {
    if (proposeMutation.isPending || isApplying) return
    setProposal(null)
    setErrorMsg(null)
    onClose()
  }

  return (
    <Modal.Backdrop
      isOpen={isOpen}
      onOpenChange={(open) => {
        if (!open) handleClose()
      }}
    >
      <Modal.Container placement="center" size="lg">
        <Modal.Dialog className="max-h-[86vh]">
          <Modal.CloseTrigger />
          <Modal.Header className="shrink-0">
            <Modal.Icon className="bg-accent-soft text-accent-soft-foreground">
              <Sparkles className="size-5" aria-hidden="true" />
            </Modal.Icon>
            <div className="min-w-0 flex-1">
              <Modal.Heading>AI 智能建议仪表盘布局</Modal.Heading>
              <p className="mt-0.5 text-xs text-muted">
                由已核准 AI 模型仅基于脱敏结构代号生成 12
                列布局与联动提案（绝不外发真实业务行数据），须人工预览确认后保存。
              </p>
            </div>
          </Modal.Header>

          <Modal.Body className="flex min-h-0 flex-1 flex-col gap-3.5 overflow-y-auto overscroll-contain">
            {errorMsg ? (
              <Alert status="danger">
                <Alert.Indicator />
                <Alert.Content>
                  <Alert.Description>{errorMsg}</Alert.Description>
                </Alert.Content>
              </Alert>
            ) : null}

            <div className="flex flex-col gap-2">
              <div className="flex items-center justify-between gap-2">
                <span className="text-xs font-semibold text-foreground">
                  选择来源画布（已选 {formatNumber(selectedCanvasIds.length)} / 5）
                </span>
                <span className="text-[11px] text-muted">仅展示当前具备访问权限的已保存画布</span>
              </div>
              {canvases.length === 0 ? (
                <div className="rounded-md border border-dashed border-separator bg-surface-secondary p-4 text-center text-xs text-muted">
                  暂无可用分析画布，请先在画布中心创建并保存画布。
                </div>
              ) : (
                <div className="grid max-h-40 grid-cols-1 gap-1.5 overflow-y-auto rounded-md border border-separator bg-surface-secondary p-2.5 sm:grid-cols-2">
                  {canvases.map((canvas) => {
                    const checked = selectedCanvasIds.includes(canvas.id)
                    return (
                      <Checkbox
                        key={canvas.id}
                        isSelected={checked}
                        isDisabled={proposeMutation.isPending}
                        onChange={(isSel) => {
                          toggleCanvas(canvas.id, isSel)
                        }}
                      >
                        <Checkbox.Control>
                          <Checkbox.Indicator />
                        </Checkbox.Control>
                        <Checkbox.Content>
                          <span className="truncate text-xs font-medium text-foreground">
                            {canvas.name}{' '}
                            <span className="font-mono text-[11px] text-muted">v{String(canvas.version)}</span>
                          </span>
                        </Checkbox.Content>
                      </Checkbox>
                    )
                  })}
                </div>
              )}
            </div>

            <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
              <FormField htmlFor="ai-propose-focus-style" label="排版重心风格">
                <ProSelect
                  id="ai-propose-focus-style"
                  aria-label="排版重心风格"
                  value={focusStyle}
                  options={FOCUS_STYLE_OPTIONS}
                  disabled={proposeMutation.isPending}
                  onChange={(val) => {
                    if (
                      val === DashboardProposeRequestFocusStyle.executive_overview ||
                      val === DashboardProposeRequestFocusStyle.trend_diagnosis ||
                      val === DashboardProposeRequestFocusStyle.comparison_matrix ||
                      val === DashboardProposeRequestFocusStyle.detail_audit
                    ) {
                      setFocusStyle(val)
                    }
                  }}
                />
              </FormField>

              <FormField htmlFor="ai-propose-max-widgets" label="建议组件上限">
                <ProNumberInput
                  id="ai-propose-max-widgets"
                  aria-label="建议组件上限"
                  size="sm"
                  min={2}
                  max={12}
                  value={maxWidgets}
                  disabled={proposeMutation.isPending}
                  onChange={(val) => {
                    if (val !== null) {
                      setMaxWidgets(Math.max(2, Math.min(12, Math.round(val))))
                    }
                  }}
                />
              </FormField>

              <FormField htmlFor="ai-propose-project" label="新建归属项目">
                <ProSelect
                  id="ai-propose-project"
                  aria-label="新建归属项目"
                  value={projectScope}
                  options={projectOptions}
                  disabled={proposeMutation.isPending}
                  onChange={setProjectScope}
                />
              </FormField>
            </div>

            <div className="flex justify-end">
              <Button
                type="button"
                size="sm"
                variant="primary"
                data-testid="generate-ai-dashboard-proposal-btn"
                isPending={proposeMutation.isPending}
                isDisabled={selectedCanvasIds.length === 0 || isApplying}
                onPress={() => {
                  void handleGenerateProposal()
                }}
              >
                <Sparkles className="size-3.5" aria-hidden="true" />
                <span>{proposal ? '重新生成提案' : '生成 AI 布局提案'}</span>
              </Button>
            </div>

            {proposal ? (
              <Card
                data-testid="ai-dashboard-proposal-preview"
                className="flex flex-col gap-3 rounded-lg border border-accent-border bg-surface-secondary p-4"
              >
                <Alert status="warning">
                  <Alert.Indicator />
                  <Alert.Content>
                    <Alert.Title>提案尚未自动保存（须人工确认）</Alert.Title>
                    <Alert.Description>
                      请核对下方模型建议的组件绑定、12
                      列坐标与筛选器，确认无误后再点击「确认创建新看板」或「应用到当前草稿」。
                    </Alert.Description>
                  </Alert.Content>
                </Alert>

                <div className="flex flex-wrap items-start justify-between gap-2">
                  <div>
                    <h3 className="text-sm font-semibold text-foreground">{proposal.suggested_name}</h3>
                    {proposal.suggested_description ? (
                      <p className="mt-0.5 text-xs text-muted">{proposal.suggested_description}</p>
                    ) : null}
                  </div>
                  <div className="flex flex-wrap items-center gap-1.5 text-[11px] text-muted tabular-nums">
                    {proposal.model_name ? <ProChip tone="accent">模型：{proposal.model_name}</ProChip> : null}
                    <ProChip tone="default">{formatNumber(proposal.layout.widgets?.length ?? 0)} 个建议组件</ProChip>
                    {proposal.cost_cny ? <ProChip tone="default">成本 ¥{proposal.cost_cny}</ProChip> : null}
                  </div>
                </div>

                <p className="rounded-md border border-separator bg-surface px-3 py-2 text-xs leading-relaxed text-foreground">
                  <span className="font-semibold">设计理由：</span>
                  {proposal.rationale}
                </p>

                <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                  {(proposal.layout.widgets ?? []).map((widget) => {
                    const visualType = resolveVisualTypeFromWidget(widget)
                    const reason = proposal.widget_reasons?.[widget.widget_id]
                    return (
                      <div
                        key={widget.widget_id}
                        className="flex flex-col gap-1 rounded-md border border-separator bg-surface p-2.5 text-xs"
                      >
                        <div className="flex flex-wrap items-center justify-between gap-1">
                          <span className="font-semibold text-foreground">{widget.title}</span>
                          <ProChip tone="default">{DASHBOARD_CARD_VISUAL_LABELS[visualType]}</ProChip>
                        </div>
                        <span className="font-mono text-[11px] text-muted">
                          坐标 ({String(widget.position?.x ?? 0)}, {String(widget.position?.y ?? 0)}) · 尺寸{' '}
                          {String(widget.position?.w ?? 6)}×{String(widget.position?.h ?? 4)}
                          {widget.node_id ? ` · 节点 ${widget.node_id}` : ''}
                        </span>
                        {reason ? <p className="text-[11px] leading-snug text-muted">{reason}</p> : null}
                      </div>
                    )
                  })}
                </div>

                {(proposal.global_filters?.length ?? 0) > 0 ? (
                  <div className="flex flex-wrap items-center gap-1.5 text-xs">
                    <span className="font-medium text-foreground">建议全局筛选器：</span>
                    {(proposal.global_filters ?? []).map((flt) => (
                      <ProChip key={flt.filter_id} tone="accent">
                        {flt.label}
                      </ProChip>
                    ))}
                  </div>
                ) : null}
              </Card>
            ) : null}
          </Modal.Body>

          <Modal.Footer className="shrink-0">
            <Button
              type="button"
              variant="outline"
              isDisabled={proposeMutation.isPending || isApplying}
              onPress={handleClose}
            >
              关闭
            </Button>
            {proposal && canApplyToCurrentDraft && onApplyToCurrentDraft ? (
              <Button
                type="button"
                variant="secondary"
                data-testid="apply-ai-proposal-to-draft-btn"
                isDisabled={isApplying}
                onPress={() => {
                  onApplyToCurrentDraft(proposal)
                }}
              >
                应用到当前看板草稿（待保存）
              </Button>
            ) : null}
            {proposal && canCreateDashboard ? (
              <Button
                type="button"
                variant="primary"
                data-testid="confirm-create-ai-dashboard-btn"
                isPending={isApplying}
                onPress={() => {
                  onConfirmCreate(proposal, projectScope === SCOPE_STANDALONE ? null : projectScope)
                }}
              >
                <Check className="size-3.5" aria-hidden="true" />
                <span>确认创建新看板</span>
              </Button>
            ) : null}
          </Modal.Footer>
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
