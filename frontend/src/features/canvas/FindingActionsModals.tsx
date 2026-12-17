import { Alert, Button, Input, Modal, TextArea } from '@heroui/react'
import { ExternalLink, FilePlus2, GitBranch } from 'lucide-react'
import { useMemo, useState } from 'react'

import type { AppendFindingToReportResponse, AutonomousFindingItem } from '@/api/generated/model'
import {
  getListAnalysisReportsQueryKey,
  useAppendFindingToAnalysisReport,
  useListAnalysisReports,
} from '@/api/generated/react-query/analysis/analysis'
import { FormField } from '@/components/common/FormField'
import { ProRadioGroup } from '@/components/common/ProRadioGroup'
import { ProSelect, type ProSelectOption } from '@/components/common/ProSelect'
import { ApiError } from '@/lib/api-client'
import { withTenantQueryKey } from '@/lib/query-client'

const DEFAULT_BRANCH_GOAL = '基于选中锚点节点继续拆分细分维度并核验差异成因'

export interface BranchFromFindingTarget {
  finding: AutonomousFindingItem
  findingIndex: number
  sourceTaskId: string
  anchorNodeId: string
  anchorPort: string
}

export interface BranchFromFindingModalProps {
  isOpen: boolean
  target: BranchFromFindingTarget | null
  isPending: boolean
  errorMessage: string | null
  onClose: () => void
  onConfirm: (payload: {
    goal: string
    branchFromNodeId: string
    branchFromPort: string
    sourceTaskId: string
    sourceFindingIndex: number
  }) => void
}

function BranchFromFindingForm({
  target,
  isPending,
  errorMessage,
  onClose,
  onConfirm,
}: Omit<BranchFromFindingModalProps, 'isOpen'> & { target: BranchFromFindingTarget }) {
  // 严格遵守安全边界：绝不把发现标题或敏感摘要拼进 goal，只使用中性可编辑目标，并由结构化字段绑定锚点
  const [goal, setGoal] = useState(DEFAULT_BRANCH_GOAL)
  const [localError, setLocalError] = useState<string | null>(null)

  const handleConfirm = () => {
    const clean = goal.trim()
    if (!clean) {
      setLocalError('请输入分支探索目标')
      return
    }
    setLocalError(null)
    onConfirm({
      goal: clean,
      branchFromNodeId: target.anchorNodeId,
      branchFromPort: target.anchorPort,
      sourceTaskId: target.sourceTaskId,
      sourceFindingIndex: target.findingIndex,
    })
  }

  return (
    <>
      <Modal.Header>
        <Modal.Icon className="bg-accent-soft text-accent-soft-foreground">
          <GitBranch className="size-5" aria-hidden="true" />
        </Modal.Icon>
        <div className="min-w-0 flex-1">
          <Modal.Heading>基于此发现继续分支探索</Modal.Heading>
          <p className="mt-0.5 text-xs text-muted">
            结构化绑定锚点节点 <span className="font-mono">{target.anchorNodeId}</span>（端口 {target.anchorPort}
            ），在独立工作副本中延展新分析分支。
          </p>
        </div>
      </Modal.Header>

      <Modal.Body className="flex flex-col gap-3">
        <Alert status="accent">
          <Alert.Indicator />
          <Alert.Content>
            <Alert.Description>
              系统将完整保留既有分析分支与正式画布，仅在独立工作副本中从锚点节点衍生新节点，并将首个探索动作强制挂载至该锚点。
            </Alert.Description>
          </Alert.Content>
        </Alert>

        {localError || errorMessage ? (
          <Alert status="danger">
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Description>{localError || errorMessage}</Alert.Description>
            </Alert.Content>
          </Alert>
        ) : null}

        <FormField
          htmlFor="branch-from-finding-goal"
          label="分支探索目标"
          required
          description="系统通过结构化锚点字段追踪来源发现，无需在目标文本中粘贴敏感业务值"
        >
          <TextArea
            id="branch-from-finding-goal"
            rows={3}
            maxLength={1000}
            value={goal}
            disabled={isPending}
            onChange={(e) => {
              setGoal(e.target.value)
              setLocalError(null)
            }}
          />
        </FormField>
      </Modal.Body>

      <Modal.Footer>
        <Button type="button" variant="outline" isDisabled={isPending} onPress={onClose}>
          取消
        </Button>
        <Button
          type="button"
          variant="primary"
          data-testid="confirm-branch-from-finding-btn"
          isPending={isPending}
          onPress={handleConfirm}
        >
          <GitBranch className="size-3.5" aria-hidden="true" />
          启动分支探索
        </Button>
      </Modal.Footer>
    </>
  )
}

export function BranchFromFindingModal(props: BranchFromFindingModalProps) {
  return (
    <Modal.Backdrop
      isOpen={props.isOpen && Boolean(props.target)}
      onOpenChange={(open) => {
        if (!open && !props.isPending) props.onClose()
      }}
    >
      <Modal.Container placement="center" size="md">
        <Modal.Dialog>
          <Modal.CloseTrigger />
          {props.isOpen && props.target ? (
            <BranchFromFindingForm
              key={`${props.target.sourceTaskId}:${String(props.target.findingIndex)}:${props.target.anchorNodeId}`}
              target={props.target}
              isPending={props.isPending}
              errorMessage={props.errorMessage}
              onClose={props.onClose}
              onConfirm={props.onConfirm}
            />
          ) : null}
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}

export interface AppendFindingTarget {
  finding: AutonomousFindingItem
  findingIndex: number
  sourceTaskId: string
  isWorkingCopyOnly: boolean
}

export interface AppendFindingToReportModalProps {
  isOpen: boolean
  canvasId: string
  tenant: string | null
  target: AppendFindingTarget | null
  onClose: () => void
  onAppended?: (result: AppendFindingToReportResponse) => void
  onOpenReport?: (reportId: string) => void
}

function formatAppendFindingError(error: unknown): string {
  if (error instanceof ApiError) {
    const detail = error.detail && typeof error.detail === 'object' ? (error.detail as Record<string, unknown>) : null
    const reason = typeof detail?.reason === 'string' ? detail.reason : null
    if (reason === 'finding_working_copy_not_saved' || reason === 'finding_working_copy_diverged') {
      return '该发现依据的节点仅存在于未采纳的探索工作副本中（或正式画布结构已变化）。请先将工作副本应用并保存至正式画布，再加入分析报告。'
    }
    if (reason === 'finding_canvas_version_stale') {
      return '正式画布版本已更新，该历史发现对应的运行依据已过期，请基于最新画布重新执行后再加入报告。'
    }
    if (reason === 'ai_conclusion_missing_evidence_binding') {
      return '该发现包含数值断言但未完成受控计算验证，按口径规范禁止作为已验证结论写入分析报告。'
    }
    return error.response.message || '加入分析报告失败，请确认权限与报告版本后重试'
  }
  return error instanceof Error && error.message ? error.message : '加入分析报告失败，请稍后重试'
}

function AppendFindingForm({
  canvasId,
  tenant,
  target,
  onClose,
  onAppended,
  onOpenReport,
}: Omit<AppendFindingToReportModalProps, 'isOpen'> & { target: AppendFindingTarget }) {
  const reportsQuery = useListAnalysisReports(undefined, {
    query: {
      queryKey: withTenantQueryKey(getListAnalysisReportsQueryKey(), tenant),
    },
  })
  const appendMutation = useAppendFindingToAnalysisReport()

  const editableReports = useMemo(
    () => (reportsQuery.data?.status === 200 ? reportsQuery.data.data.items.filter((r) => r.can_edit) : []),
    [reportsQuery.data],
  )
  const reportOptions = useMemo<ProSelectOption[]>(
    () =>
      editableReports.map((r) => ({
        value: r.id,
        label: r.title,
        meta: `v${String(r.version)}`,
      })),
    [editableReports],
  )

  const [mode, setMode] = useState<'new' | 'existing'>('new')
  const [selectedReportId, setSelectedReportId] = useState('')
  const [newTitle, setNewTitle] = useState(() => `${target.finding.title.slice(0, 80)} · 分析报告`)
  const [errorMsg, setErrorMsg] = useState<string | null>(null)
  const [createdResult, setCreatedResult] = useState<AppendFindingToReportResponse | null>(null)

  const handleSubmit = async () => {
    setErrorMsg(null)
    if (mode === 'existing') {
      const chosen = editableReports.find((r) => r.id === selectedReportId)
      if (!chosen) {
        setErrorMsg('请选择要追加的目标报告草稿')
        return
      }
      try {
        const res = await appendMutation.mutateAsync({
          data: {
            canvas_id: canvasId,
            source_task_id: target.sourceTaskId,
            finding_index: target.findingIndex,
            target_report_id: chosen.id,
            expected_version: chosen.version,
          },
        })
        if (res.status === 200) {
          setCreatedResult(res.data)
          onAppended?.(res.data)
        }
      } catch (err) {
        setErrorMsg(formatAppendFindingError(err))
      }
      return
    }

    const cleanTitle = newTitle.trim()
    if (!cleanTitle) {
      setErrorMsg('请输入新报告草稿标题')
      return
    }
    try {
      const res = await appendMutation.mutateAsync({
        data: {
          canvas_id: canvasId,
          source_task_id: target.sourceTaskId,
          finding_index: target.findingIndex,
          new_report_title: cleanTitle,
        },
      })
      if (res.status === 200) {
        setCreatedResult(res.data)
        onAppended?.(res.data)
      }
    } catch (err) {
      setErrorMsg(formatAppendFindingError(err))
    }
  }

  return (
    <>
      <Modal.Header>
        <Modal.Icon className="bg-accent-soft text-accent-soft-foreground">
          <FilePlus2 className="size-5" aria-hidden="true" />
        </Modal.Icon>
        <div className="min-w-0 flex-1">
          <Modal.Heading>将洞察发现加入分析报告草稿</Modal.Heading>
          <p className="mt-0.5 truncate text-xs text-muted">发现：{target.finding.title}</p>
        </div>
      </Modal.Header>

      <Modal.Body className="flex flex-col gap-3">
        {target.isWorkingCopyOnly ? (
          <Alert status="warning">
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Title>当前发现基于未采纳的工作副本节点</Alert.Title>
              <Alert.Description>
                服务端仅允许将已保存到正式画布的受控运行依据写入报告草稿；如需加入报告，请先点击「应用到个人草稿」并保存正式画布。
              </Alert.Description>
            </Alert.Content>
          </Alert>
        ) : (
          <Alert status="accent">
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Description>
                服务端将按来源任务权威核验发现分类、运行依据节点、画布版本与数据口径后自动写入 AI
                结论块（严禁客户端伪造依据）。
              </Alert.Description>
            </Alert.Content>
          </Alert>
        )}

        {errorMsg ? (
          <Alert status="danger">
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Description>{errorMsg}</Alert.Description>
            </Alert.Content>
          </Alert>
        ) : null}

        {createdResult ? (
          <Alert status="success" data-testid="append-finding-success">
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Title>
                {createdResult.created_new ? '已新建分析报告草稿并写入该发现' : '已追加该发现至目标报告草稿'}
              </Alert.Title>
              <Alert.Description>
                报告「{createdResult.report_title}」（v{String(createdResult.report_version)}，块标识{' '}
                <span className="font-mono">{createdResult.block_id}</span>）。
              </Alert.Description>
            </Alert.Content>
          </Alert>
        ) : (
          <>
            <ProRadioGroup
              aria-label="加入报告方式"
              orientation="horizontal"
              value={mode}
              disabled={appendMutation.isPending}
              options={[
                { value: 'new', label: '新建分析报告草稿' },
                { value: 'existing', label: '追加到已有报告草稿' },
              ]}
              onChange={(next) => {
                if (next === 'new' || next === 'existing') {
                  setMode(next)
                  setErrorMsg(null)
                }
              }}
            />

            {mode === 'new' ? (
              <FormField htmlFor="append-finding-new-title" label="新报告标题" required>
                <Input
                  id="append-finding-new-title"
                  maxLength={120}
                  value={newTitle}
                  disabled={appendMutation.isPending}
                  onChange={(e) => {
                    setNewTitle(e.target.value)
                  }}
                />
              </FormField>
            ) : (
              <FormField htmlFor="append-finding-existing-report" label="选择可编辑报告草稿" required>
                <ProSelect
                  id="append-finding-existing-report"
                  aria-label="选择可编辑报告草稿"
                  value={selectedReportId}
                  options={reportOptions}
                  placeholder="请选择已有报告草稿"
                  emptyText="暂无可编辑报告，请切换为新建报告草稿"
                  disabled={appendMutation.isPending}
                  onChange={setSelectedReportId}
                />
              </FormField>
            )}
          </>
        )}
      </Modal.Body>

      <Modal.Footer>
        <Button type="button" variant="outline" isDisabled={appendMutation.isPending} onPress={onClose}>
          {createdResult ? '关闭' : '取消'}
        </Button>
        {createdResult ? (
          onOpenReport ? (
            <Button
              type="button"
              variant="primary"
              data-testid="open-appended-report-btn"
              onPress={() => {
                onClose()
                onOpenReport(createdResult.report_id)
              }}
            >
              <ExternalLink className="size-3.5" aria-hidden="true" />
              前往打开该报告
            </Button>
          ) : (
            <a
              href={`/analysis/reports?reportId=${encodeURIComponent(createdResult.report_id)}`}
              data-testid="open-appended-report-btn"
              className="inline-flex h-9 items-center justify-center gap-1.5 rounded-md bg-accent px-3 text-sm font-medium text-accent-foreground hover:opacity-90"
            >
              <ExternalLink className="size-3.5" aria-hidden="true" />
              前往打开该报告
            </a>
          )
        ) : (
          <Button
            type="button"
            variant="primary"
            data-testid="confirm-append-finding-report-btn"
            isPending={appendMutation.isPending}
            onPress={() => {
              void handleSubmit()
            }}
          >
            <FilePlus2 className="size-3.5" aria-hidden="true" />
            确认加入报告
          </Button>
        )}
      </Modal.Footer>
    </>
  )
}

export function AppendFindingToReportModal(props: AppendFindingToReportModalProps) {
  return (
    <Modal.Backdrop
      isOpen={props.isOpen && Boolean(props.target)}
      onOpenChange={(open) => {
        if (!open) props.onClose()
      }}
    >
      <Modal.Container placement="center" size="md">
        <Modal.Dialog>
          <Modal.CloseTrigger />
          {props.isOpen && props.target ? (
            <AppendFindingForm
              key={`${props.target.sourceTaskId}:${String(props.target.findingIndex)}`}
              canvasId={props.canvasId}
              tenant={props.tenant}
              target={props.target}
              onClose={props.onClose}
              onAppended={props.onAppended}
              onOpenReport={props.onOpenReport}
            />
          ) : null}
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
