/**
 * 显式保存为派生数据集弹窗（P2-05 / #340，ADR 0024 Q14/Q15）。
 *
 * 将已保存画布指定节点端口的计算结果显式物化为带快照与上游血缘的可复用派生数据集；
 * 当目标节点上游依赖临时零落盘本地 Excel/CSV 输入时提前拦截并提示先保存为持久文件数据集。
 */

import { Alert, Button, Chip, Input, Modal } from '@heroui/react'
import { CheckCircle2, Database } from 'lucide-react'
import { useMemo, useState } from 'react'

import {
  ErrorCode,
  type AnalysisDerivedRefreshMode,
  type AnalysisProjectItem,
  type DerivedDatasetChange,
  type DerivedDatasetCreate,
  type Plan,
  type RunParameters,
} from '@/api/generated/model'
import { createAnalysisDerivedDataset as createAnalysisDerivedDatasetRaw } from '@/api/generated/react-query/analysis/analysis'
import { ProSelect, type ProSelectOption } from '@/components/common/ProSelect'
import { ApiError, isGloballyHandledClientError } from '@/lib/api-client'
import { formatNumber } from '@/lib/format'
import { detectTempExcelDependency } from './ExportModal'
import { formatRunParametersSummary } from './model'

export interface SaveDerivedApi {
  createDerivedDataset: (
    payload: DerivedDatasetCreate,
    options?: { signal?: AbortSignal },
  ) => Promise<DerivedDatasetChange>
}

const DEFAULT_API: SaveDerivedApi = {
  createDerivedDataset: async (payload, options) => {
    const res = await createAnalysisDerivedDatasetRaw(payload, { signal: options?.signal })
    if (res.status !== 200) throw new Error('保存派生数据集失败')
    return res.data
  },
}

const REFRESH_MODE_OPTIONS: readonly ProSelectOption[] = [
  {
    value: 'manual',
    label: '手动刷新快照（推荐）',
    description: '冻结当前计算快照，后续仅在数据集页面点击「刷新快照」时重算并追加新快照版本',
  },
  {
    value: 'on_demand',
    label: '按需刷新快照',
    description: '支持按调用者当前实时权限按需触发快照重算与上游血缘同步',
  },
] as const

function resolveDerivedError(error: unknown): string | null {
  if (isGloballyHandledClientError(error)) return null
  if (error instanceof ApiError) {
    switch (error.code) {
      case ErrorCode.PERMISSION_DENIED:
        return '当前账号缺少创建派生数据集或依赖数据源的授权，请联系管理员核对权限。'
      case ErrorCode.VALIDATION_FAILED:
        return '当前节点不满足显式保存为派生数据集的条件（例如依赖临时 Excel 输入、包含受保护未汇总涉人明细或重名），请检查后重试。'
      case ErrorCode.OBJECT_VERSION_CONFLICT:
        return '画布或依赖数据源版本已更新，请先保存或刷新画布后再保存派生数据集。'
      case ErrorCode.PLAN_LIMIT_EXCEEDED:
        return '租户存储或数据集配额不足，无法保存新的派生数据集。'
      case ErrorCode.ANALYSIS_TIMEOUT:
        return '服务端物化派生快照超时，请缩小查询范围或先增加筛选/汇总步骤后重试。'
      case ErrorCode.ANALYSIS_LIMIT:
        return '派生结果超过分析资源限额，请先缩减输出列或行数后重试。'
      case ErrorCode.NOT_FOUND:
        return '目标画布、节点或依赖来源数据集不存在，或当前账号无权查看。'
      default:
        return '保存派生数据集失败，请稍后重试。'
    }
  }
  return '网络异常，保存派生数据集未完成，请重试。'
}

export interface SaveDerivedModalProps {
  isOpen: boolean
  onClose: () => void
  canvasId: string
  canvasName?: string
  canvasVersion: number
  canvasProjectId?: string | null
  projects?: readonly AnalysisProjectItem[]
  nodeId: string
  nodeLabel?: string
  port?: string
  parameters?: RunParameters
  missingRunParameters?: boolean
  requiredParameterNames?: readonly string[]
  plan?: Plan | null
  hasTempExcelDependency?: boolean
  hasUnsavedChanges?: boolean
  api?: SaveDerivedApi
  onCreated?: (result: DerivedDatasetChange) => void
}

export function SaveDerivedModal(props: SaveDerivedModalProps) {
  if (!props.isOpen) return null
  return <SaveDerivedModalContent key={`${props.canvasId}:${props.nodeId}:${props.port ?? 'output'}`} {...props} />
}

function SaveDerivedModalContent({
  onClose,
  canvasId,
  canvasName,
  canvasVersion,
  canvasProjectId,
  projects = [],
  nodeId,
  nodeLabel,
  port = 'output',
  parameters,
  missingRunParameters = false,
  requiredParameterNames = [],
  plan,
  hasTempExcelDependency,
  hasUnsavedChanges = false,
  api = DEFAULT_API,
  onCreated,
}: SaveDerivedModalProps) {
  const defaultName = `${canvasName || '分析结果'}_${nodeLabel || nodeId}`.slice(0, 80)
  const [name, setName] = useState(defaultName)
  const [refreshMode, setRefreshMode] = useState<AnalysisDerivedRefreshMode>('manual')
  const [projectId, setProjectId] = useState<string>(canvasProjectId ?? '')
  const [submitting, setSubmitting] = useState(false)
  const [errorMessage, setErrorMessage] = useState<string | null>(null)
  const [created, setCreated] = useState<DerivedDatasetChange | null>(null)

  const tempExcelBlocked = useMemo(
    () => hasTempExcelDependency ?? detectTempExcelDependency(plan, nodeId),
    [hasTempExcelDependency, nodeId, plan],
  )

  const editableProjects = useMemo(
    () => projects.filter((p) => p.status === 'active' && (p.can_edit || p.my_role === 'analyst')),
    [projects],
  )

  const blocked = submitting || tempExcelBlocked || hasUnsavedChanges || missingRunParameters || !name.trim()

  const handleSubmit = async () => {
    if (blocked) return
    setSubmitting(true)
    setErrorMessage(null)
    try {
      const payload: DerivedDatasetCreate = {
        name: name.trim(),
        canvas_id: canvasId,
        canvas_version: canvasVersion,
        node_id: nodeId,
        port,
        refresh_mode: refreshMode,
        ...(canvasProjectId ? { project_id: canvasProjectId } : projectId ? { project_id: projectId } : {}),
        ...(parameters && Object.keys(parameters).length > 0 ? { parameters } : {}),
      }
      const result = await api.createDerivedDataset(payload)
      setCreated(result)
      onCreated?.(result)
    } catch (error) {
      const msg = resolveDerivedError(error)
      if (msg) setErrorMessage(msg)
    } finally {
      setSubmitting(false)
    }
  }

  return (
    <Modal.Backdrop
      isOpen
      onOpenChange={(open) => {
        if (!open && !submitting) onClose()
      }}
    >
      <Modal.Container placement="center" className="p-4 sm:p-6">
        <Modal.Dialog
          // React Flow 约定类名（isInputDOMNode），防止底层画布拦截弹窗内键盘事件
          // eslint-disable-next-line better-tailwindcss/no-unknown-classes
          className="nokey flex max-h-[min(85dvh,840px)] w-full max-w-[600px] flex-col overflow-hidden rounded-lg"
        >
          <Modal.CloseTrigger isDisabled={submitting} />
          <Modal.Header className="shrink-0">
            <div className="flex items-center gap-2.5">
              <Database className="size-5 shrink-0 text-accent" aria-hidden="true" />
              <div className="min-w-0">
                <Modal.Heading>保存为派生数据集</Modal.Heading>
                <p className="mt-0.5 text-xs text-muted">
                  显式物化该节点计算结果并记录完整血缘与快照版本，可在其他画布、仪表盘与报告中复用。
                </p>
              </div>
            </div>
          </Modal.Header>

          <Modal.Body className="min-h-0 flex-1 overflow-y-auto overscroll-contain text-sm">
            <div className="grid min-w-0 gap-4">
              <section
                aria-label="来源节点信息"
                className="flex flex-wrap items-center gap-2 rounded-lg border border-separator bg-surface-secondary px-3 py-2 text-xs text-muted"
              >
                <span className="font-medium text-foreground">{canvasName || '当前画布'}</span>
                <Chip size="sm" variant="soft">
                  画布 v{formatNumber(canvasVersion)}
                </Chip>
                <Chip size="sm" variant="soft" color="accent">
                  节点：{nodeLabel ? `${nodeLabel} (${nodeId})` : nodeId}
                </Chip>
                {port !== 'output' && (
                  <Chip size="sm" variant="soft">
                    端口：{port}
                  </Chip>
                )}
                {parameters && Object.keys(parameters).length > 0 && (
                  <Chip size="sm" variant="soft" color="accent" data-testid="save-derived-bound-params-chip">
                    运行参数：{formatRunParametersSummary(parameters)}
                  </Chip>
                )}
              </section>

              {tempExcelBlocked && (
                <Alert status="warning" data-testid="temp-excel-derived-warning">
                  <Alert.Indicator />
                  <Alert.Content>
                    <Alert.Title>依赖临时本地表格输入，无法直接保存为派生数据集</Alert.Title>
                    <Alert.Description>
                      该节点上游包含零落盘临时 Excel/CSV
                      输入，无法追溯持久输入版本与重算刷新快照。请先在「数据集管理」中将该文件显式保存为持久文件数据集，替换画布输入后再保存派生数据集。
                    </Alert.Description>
                  </Alert.Content>
                </Alert>
              )}

              {!tempExcelBlocked && hasUnsavedChanges && (
                <Alert status="warning" data-testid="unsaved-canvas-derived-warning">
                  <Alert.Indicator />
                  <Alert.Content>
                    <Alert.Title>画布存在未保存修改</Alert.Title>
                    <Alert.Description>
                      派生数据集必须绑定已保存的正式画布版本。请先保存当前画布，再创建派生数据集。
                    </Alert.Description>
                  </Alert.Content>
                </Alert>
              )}

              {!tempExcelBlocked && !hasUnsavedChanges && missingRunParameters && (
                <Alert status="warning" data-testid="missing-run-params-derived-warning">
                  <Alert.Indicator />
                  <Alert.Content>
                    <Alert.Title>当前节点缺少有效的成功运行参数快照</Alert.Title>
                    <Alert.Description>
                      该节点依赖画布参数
                      {requiredParameterNames.length > 0 ? `（${requiredParameterNames.join('、')}）` : ''}
                      ，且尚未在当前版本下以明确参数成功运行（或最近一次运行已失败、取消、失效）。为防止沿用其他端口参数造成派生结果错配，请先成功运行该节点后再保存为派生数据集。
                    </Alert.Description>
                  </Alert.Content>
                </Alert>
              )}

              {errorMessage && (
                <Alert status="danger" role="alert" data-testid="save-derived-error">
                  <Alert.Indicator />
                  <Alert.Content>
                    <Alert.Title>保存未完成</Alert.Title>
                    <Alert.Description>{errorMessage}</Alert.Description>
                  </Alert.Content>
                </Alert>
              )}

              {created ? (
                <Alert status="success" data-testid="save-derived-success">
                  <Alert.Indicator>
                    <CheckCircle2 className="size-4" aria-hidden="true" />
                  </Alert.Indicator>
                  <Alert.Content>
                    <Alert.Title>派生数据集已创建并物化快照</Alert.Title>
                    <Alert.Description>
                      <div className="mt-1 grid gap-1 text-xs tabular-nums">
                        <span>
                          快照版本：v{formatNumber(created.snapshot_version)} · 共 {formatNumber(created.row_count)} 行
                          · {formatNumber(Object.keys(created.columns).length)} 列
                        </span>
                        <span className="font-mono break-all text-muted">SHA-256：{created.source_sha256}</span>
                      </div>
                    </Alert.Description>
                  </Alert.Content>
                </Alert>
              ) : (
                <div className="grid gap-3">
                  <label className="grid gap-1 text-xs">
                    <span className="font-medium text-foreground">派生数据集名称</span>
                    <Input
                      aria-label="派生数据集名称"
                      maxLength={80}
                      disabled={submitting || tempExcelBlocked || hasUnsavedChanges || missingRunParameters}
                      placeholder="请输入 1-80 字的派生数据集名称"
                      value={name}
                      onChange={(e) => {
                        setName(e.target.value)
                      }}
                    />
                  </label>

                  <ProSelect
                    label="刷新方式"
                    value={refreshMode}
                    options={REFRESH_MODE_OPTIONS}
                    disabled={submitting || tempExcelBlocked || hasUnsavedChanges || missingRunParameters}
                    onChange={(val) => {
                      if (val === 'manual' || val === 'on_demand') {
                        setRefreshMode(val)
                      }
                    }}
                    data-testid="derived-refresh-mode-select"
                  />

                  {!canvasProjectId && editableProjects.length > 0 && (
                    <ProSelect
                      label="所属分析项目（可选）"
                      value={projectId}
                      disabled={submitting || tempExcelBlocked || hasUnsavedChanges || missingRunParameters}
                      options={[
                        { value: '', label: '独立分析（不归属项目）' },
                        ...editableProjects.map((p) => ({ value: p.id, label: `分析项目 · ${p.name}` })),
                      ]}
                      onChange={setProjectId}
                    />
                  )}
                </div>
              )}
            </div>
          </Modal.Body>

          <Modal.Footer className="shrink-0">
            <Button variant="ghost" isDisabled={submitting} onPress={onClose}>
              {created ? '完成' : '取消'}
            </Button>
            {!created && (
              <Button
                variant="primary"
                isDisabled={blocked}
                isPending={submitting}
                data-testid="confirm-save-derived-btn"
                onPress={() => {
                  void handleSubmit()
                }}
              >
                {submitting ? '正在物化快照…' : '保存为派生数据集'}
              </Button>
            )}
          </Modal.Footer>
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
