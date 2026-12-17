import { Alert, Button, Input, Modal, TextArea } from '@heroui/react'
import { CalendarClock, Clock } from 'lucide-react'
import { useMemo, useState } from 'react'

import {
  AnalysisScheduleTargetKind,
  AnalysisScheduleTriggerKind,
  DatasetItemKind,
  ParameterKind,
  type AnalysisProjectItem,
  type CanvasItem,
  type CreateScheduleRequest,
  type DatasetItem,
  type JsonValue,
  type ReportItem,
  type ScheduleItem,
  type UpdateScheduleRequest,
} from '@/api/generated/model'
import {
  useCreateAnalysisSchedule,
  useListAnalysisReportTemplates,
  useUpdateAnalysisSchedule,
} from '@/api/generated/react-query/analysis/analysis'
import { FormField } from '@/components/common/FormField'
import { ProRadioGroup } from '@/components/common/ProRadioGroup'
import { ProSelect, type ProSelectOption } from '@/components/common/ProSelect'
import {
  DEFAULT_SCHEDULE_TIMEZONE,
  formatAutomationError,
  isVersionConflictApiError,
  SCHEDULE_CRON_PRESETS,
  SCHEDULE_TARGET_KIND_META,
  SCHEDULE_TARGET_KIND_OPTIONS,
  SCHEDULE_TIMEZONE_OPTIONS,
  SCHEDULE_TRIGGER_KIND_RADIO_OPTIONS,
  validateCronSyntaxBasic,
} from '@/features/analysis-automation/constants'
import {
  collectReportParameters,
  formatParameterScalarInput,
  PARAMETER_KIND_LABELS,
  parseParameterScalarValue,
  type ParameterScalarValue,
} from '@/features/analysis-deliverables/reports/report-helpers'
import { COMMON_PORT_OPTIONS, getCanvasNodeOptions } from '@/features/analysis-deliverables/utils/canvas-helpers'
import {
  buildProjectAssignmentOptions,
  resolveScopeLabel,
  SCOPE_STANDALONE,
} from '@/features/analysis-deliverables/utils/scope'

export interface ScheduleFormModalProps {
  isOpen: boolean
  mode: 'create' | 'edit'
  target: ScheduleItem | null
  projects: readonly AnalysisProjectItem[]
  canvases: readonly CanvasItem[]
  datasets: readonly DatasetItem[]
  reports: readonly ReportItem[]
  onClose: () => void
  onSaved: (item: ScheduleItem, mode: 'create' | 'edit') => void
  onVersionConflict?: () => void
}

interface FieldErrors {
  name?: string
  targetAsset?: string
  cron_expr?: string
  timezone?: string
  description?: string
  publishNote?: string
  parameters?: Record<string, string>
}

const ALL_TERMINAL_BRANCHES_VALUE = '__all_terminal_branches__'

function toJsonValueRecord(raw: Record<string, unknown> | null | undefined): Record<string, JsonValue> {
  const result: Record<string, JsonValue> = {}
  if (!raw) return result
  for (const [key, val] of Object.entries(raw)) {
    if (
      val === null ||
      typeof val === 'string' ||
      typeof val === 'number' ||
      typeof val === 'boolean' ||
      Array.isArray(val) ||
      typeof val === 'object'
    ) {
      result[key] = val as JsonValue
    }
  }
  return result
}

function readPublishNote(target: ScheduleItem | null): string {
  const raw = target?.delivery_config?.publish_note
  return typeof raw === 'string' ? raw : ''
}

function readDeliveryNodeId(target: ScheduleItem | null): string {
  const raw = target?.delivery_config?.node_id
  return typeof raw === 'string' && raw.trim() ? raw.trim() : ALL_TERMINAL_BRANCHES_VALUE
}

function readDeliveryPort(target: ScheduleItem | null): string {
  const raw = target?.delivery_config?.port
  return typeof raw === 'string' && raw.trim() ? raw.trim() : 'output'
}

function readInitialParamInputs(target: ScheduleItem | null): Record<string, string> {
  const raw = target?.parameters
  if (!raw) return {}
  const entries: Record<string, string> = {}
  for (const [k, v] of Object.entries(raw)) {
    const formatted = formatParameterScalarInput(v)
    if (formatted !== '') {
      entries[k] = formatted
    }
  }
  return entries
}

function ScheduleFormModalContent({
  mode,
  target,
  projects,
  canvases,
  datasets,
  reports,
  onClose,
  onSaved,
  onVersionConflict,
}: Omit<ScheduleFormModalProps, 'isOpen'>) {
  const createMutation = useCreateAnalysisSchedule()
  const updateMutation = useUpdateAnalysisSchedule()

  const [name, setName] = useState(() => (mode === 'edit' && target ? target.name : ''))
  const [description, setDescription] = useState(() => (mode === 'edit' && target ? (target.description ?? '') : ''))
  const [projectScope, setProjectScope] = useState<string>(() =>
    mode === 'edit' && target ? (target.project_id ?? SCOPE_STANDALONE) : SCOPE_STANDALONE,
  )
  const [targetKind, setTargetKind] = useState<AnalysisScheduleTargetKind>(() =>
    mode === 'edit' && target ? target.target_kind : AnalysisScheduleTargetKind.canvas_run,
  )
  const [selectedCanvasId, setSelectedCanvasId] = useState(() =>
    mode === 'edit' && target ? (target.canvas_id ?? '') : '',
  )
  const [selectedDerivedDatasetId, setSelectedDerivedDatasetId] = useState(() =>
    mode === 'edit' && target ? (target.derived_dataset_id ?? '') : '',
  )
  const [selectedReportId, setSelectedReportId] = useState(() =>
    mode === 'edit' && target ? (target.report_id ?? '') : '',
  )
  const [selectedReportTemplateId, setSelectedReportTemplateId] = useState(() =>
    mode === 'edit' && target ? (target.report_template_id ?? '') : '',
  )
  const [autoReportSourceMode, setAutoReportSourceMode] = useState<'report' | 'template'>(() =>
    mode === 'edit' && target?.report_template_id ? 'template' : 'report',
  )
  const templatesQuery = useListAnalysisReportTemplates(undefined, {
    query: {
      enabled: targetKind === AnalysisScheduleTargetKind.auto_report,
    },
  })
  const reportTemplates = useMemo(
    () => (templatesQuery.data?.status === 200 ? templatesQuery.data.data.items : []),
    [templatesQuery.data],
  )
  const [triggerKind, setTriggerKind] = useState<AnalysisScheduleTriggerKind>(() =>
    mode === 'edit' && target ? target.trigger_kind : AnalysisScheduleTriggerKind.cron,
  )
  const [cronExpr, setCronExpr] = useState(() =>
    mode === 'edit' && target ? (target.cron_expr ?? '0 9 * * *') : '0 9 * * *',
  )
  const [timezone, setTimezone] = useState(() =>
    mode === 'edit' && target ? target.timezone : DEFAULT_SCHEDULE_TIMEZONE,
  )
  const [publishNote, setPublishNote] = useState(() => (mode === 'edit' ? readPublishNote(target) : ''))
  const [targetNodeId, setTargetNodeId] = useState(() =>
    mode === 'edit' ? readDeliveryNodeId(target) : ALL_TERMINAL_BRANCHES_VALUE,
  )
  const [targetPort, setTargetPort] = useState(() => (mode === 'edit' ? readDeliveryPort(target) : 'output'))
  const [paramInputs, setParamInputs] = useState<Record<string, string>>(() =>
    mode === 'edit' ? readInitialParamInputs(target) : {},
  )
  const [fieldErrors, setFieldErrors] = useState<FieldErrors>({})
  const [submitError, setSubmitError] = useState<string | null>(null)

  const projectMap = useMemo(() => new Map(projects.map((p) => [p.id, p])), [projects])
  const projectOptions = useMemo(() => buildProjectAssignmentOptions(projects), [projects])

  const derivedDatasets = useMemo(() => datasets.filter((item) => item.kind === DatasetItemKind.derived), [datasets])

  const canvasOptions = useMemo<ProSelectOption[]>(
    () =>
      canvases.map((item) => ({
        value: item.id,
        label: item.name,
        meta: `${resolveScopeLabel(item.project_id, projectMap)} · v${String(item.version)}`,
      })),
    [canvases, projectMap],
  )

  const derivedDatasetOptions = useMemo<ProSelectOption[]>(
    () =>
      derivedDatasets.map((item) => ({
        value: item.id,
        label: item.name,
        meta: `${resolveScopeLabel(item.project_id, projectMap)} · v${String(item.version)}`,
      })),
    [derivedDatasets, projectMap],
  )

  const reportOptions = useMemo<ProSelectOption[]>(
    () =>
      reports.map((item) => ({
        value: item.id,
        label: item.title,
        meta: `${resolveScopeLabel(item.project_id, projectMap)} · v${String(item.version)}`,
      })),
    [projectMap, reports],
  )

  const reportTemplateOptions = useMemo<ProSelectOption[]>(
    () =>
      reportTemplates.map((item) => ({
        value: item.id,
        label: item.name,
        meta: `${item.project_id ? resolveScopeLabel(item.project_id, projectMap) : '全租户可见'} · v${String(item.version)}`,
      })),
    [projectMap, reportTemplates],
  )

  const timezoneOptions = useMemo<ProSelectOption[]>(() => {
    const exists = SCHEDULE_TIMEZONE_OPTIONS.some((opt) => opt.value === timezone)
    if (exists || !timezone.trim()) {
      return [...SCHEDULE_TIMEZONE_OPTIONS]
    }
    return [{ value: timezone, label: `${timezone}（自定义）` }, ...SCHEDULE_TIMEZONE_OPTIONS]
  }, [timezone])

  const isTemplateAutoReport =
    targetKind === AnalysisScheduleTargetKind.auto_report && autoReportSourceMode === 'template'

  const currentAssetOptions =
    targetKind === AnalysisScheduleTargetKind.canvas_run
      ? canvasOptions
      : targetKind === AnalysisScheduleTargetKind.derived_refresh
        ? derivedDatasetOptions
        : isTemplateAutoReport
          ? reportTemplateOptions
          : reportOptions

  const currentAssetValue =
    targetKind === AnalysisScheduleTargetKind.canvas_run
      ? selectedCanvasId
      : targetKind === AnalysisScheduleTargetKind.derived_refresh
        ? selectedDerivedDatasetId
        : isTemplateAutoReport
          ? selectedReportTemplateId
          : selectedReportId

  const currentAssetLabel =
    targetKind === AnalysisScheduleTargetKind.canvas_run
      ? '目标分析画布'
      : targetKind === AnalysisScheduleTargetKind.derived_refresh
        ? '目标派生数据集'
        : isTemplateAutoReport
          ? '目标报告模板'
          : '目标分析报告'

  const currentAssetEmptyText =
    targetKind === AnalysisScheduleTargetKind.canvas_run
      ? '暂无可选分析画布'
      : targetKind === AnalysisScheduleTargetKind.derived_refresh
        ? '暂无可选派生数据集（仅 kind=derived 支持后台刷新）'
        : isTemplateAutoReport
          ? '暂无可选报告模板（可先在协作分析报告页存为模板）'
          : '暂无可选分析报告'

  const selectedCanvas = useMemo(() => canvases.find((c) => c.id === selectedCanvasId), [canvases, selectedCanvasId])
  const selectedReport = useMemo(() => reports.find((r) => r.id === selectedReportId), [reports, selectedReportId])
  const selectedReportTemplate = useMemo(
    () => reportTemplates.find((tpl) => tpl.id === selectedReportTemplateId),
    [reportTemplates, selectedReportTemplateId],
  )

  const canvasTargetNodeOptions = useMemo<ProSelectOption[]>(() => {
    const base: ProSelectOption[] = [
      {
        value: ALL_TERMINAL_BRANCHES_VALUE,
        label: '全部终端输出分支（默认执行画布全部输出）',
      },
    ]
    if (!selectedCanvas) {
      if (targetNodeId !== ALL_TERMINAL_BRANCHES_VALUE) {
        return [...base, { value: targetNodeId, label: `${targetNodeId}（既有配置）` }]
      }
      return base
    }
    const nodes = getCanvasNodeOptions(selectedCanvas)
    if (targetNodeId !== ALL_TERMINAL_BRANCHES_VALUE && !nodes.some((n) => n.value === targetNodeId)) {
      return [...base, { value: targetNodeId, label: `${targetNodeId}（既有配置）` }, ...nodes]
    }
    return [...base, ...nodes]
  }, [selectedCanvas, targetNodeId])

  const scheduleParamInfo = useMemo(() => {
    const declared: Array<{ name: string; kind: ParameterKind; required: boolean }> = []
    let conflicts: Array<{ name: string; detail: string }> = []

    if (targetKind === AnalysisScheduleTargetKind.canvas_run && selectedCanvas?.parameters?.length) {
      for (const p of selectedCanvas.parameters) {
        declared.push({ name: p.name, kind: p.kind, required: true })
      }
    } else if (targetKind === AnalysisScheduleTargetKind.auto_report) {
      const targetBlocks = isTemplateAutoReport
        ? (selectedReportTemplate?.blocks ?? [])
        : (selectedReport?.blocks ?? [])
      if (targetBlocks.length > 0) {
        const collected = collectReportParameters(targetBlocks, canvases)
        for (const sp of collected.sharedParams) {
          declared.push({ name: sp.name, kind: sp.kind, required: !sp.allBlocksHaveDefault })
        }
        conflicts = collected.conflictingParams.map((c) => ({
          name: c.name,
          detail: c.declarations.map((d) => `${d.canvasName}:${PARAMETER_KIND_LABELS[d.kind]}`).join(' / '),
        }))
      }
    }

    // 编辑模式下若既有 parameters 包含未在列表中声明的参数键，完整保留展示，绝不静默丢弃
    if (mode === 'edit' && target?.parameters) {
      const existingNames = new Set(declared.map((d) => d.name))
      for (const [k, v] of Object.entries(target.parameters)) {
        if (!existingNames.has(k)) {
          declared.push({
            name: k,
            kind: typeof v === 'number' ? ParameterKind.number : ParameterKind.dimension,
            required: false,
          })
        }
      }
    }

    return { declared, conflicts }
  }, [canvases, isTemplateAutoReport, mode, selectedCanvas, selectedReport, selectedReportTemplate, target, targetKind])

  const isSubmitting = createMutation.isPending || updateMutation.isPending

  const validateAndBuildParameters = (): {
    ok: boolean
    errors: Record<string, string>
    values: Record<string, ParameterScalarValue>
  } => {
    const paramErrors: Record<string, string> = {}
    const resolved: Record<string, ParameterScalarValue> = {}
    for (const p of scheduleParamInfo.declared) {
      const raw = paramInputs[p.name] ?? ''
      if (!raw.trim()) {
        if (p.required) {
          paramErrors[p.name] = `请填写参数「${p.name}」（${PARAMETER_KIND_LABELS[p.kind]}）`
        }
        continue
      }
      const parsed = parseParameterScalarValue(raw, p.kind)
      if (!parsed.ok) {
        paramErrors[p.name] = parsed.error
        continue
      }
      resolved[p.name] = parsed.value
    }
    return { ok: Object.keys(paramErrors).length === 0, errors: paramErrors, values: resolved }
  }

  const validate = (): { ok: boolean; parameters: Record<string, ParameterScalarValue> } => {
    const errors: FieldErrors = {}
    const cleanName = name.trim()
    const cleanDesc = description.trim()
    const cleanPublishNote = publishNote.trim()

    if (!cleanName) {
      errors.name = '请输入调度名称'
    } else if (cleanName.length > 80) {
      errors.name = '调度名称长度不能超过 80 个字符'
    }

    if (cleanDesc.length > 500) {
      errors.description = '用途说明长度不能超过 500 个字符'
    }

    if (mode === 'create' && !currentAssetValue) {
      errors.targetAsset = `请选择${currentAssetLabel}`
    }

    if (triggerKind === AnalysisScheduleTriggerKind.cron) {
      const cronErr = validateCronSyntaxBasic(cronExpr)
      if (cronErr) {
        errors.cron_expr = cronErr
      }
      if (!timezone.trim()) {
        errors.timezone = '请选择调度时区'
      }
    }

    if (targetKind === AnalysisScheduleTargetKind.auto_report && cleanPublishNote.length > 255) {
      errors.publishNote = '默认发布说明长度不能超过 255 个字符'
    }

    const paramCheck = validateAndBuildParameters()
    if (!paramCheck.ok) {
      errors.parameters = paramCheck.errors
    }

    setFieldErrors(errors)
    return { ok: Object.keys(errors).length === 0, parameters: paramCheck.values }
  }

  const handleSubmit = async () => {
    setSubmitError(null)
    const validation = validate()
    if (!validation.ok) {
      return
    }

    const cleanName = name.trim()
    const cleanDesc = description.trim() || null
    const cleanCron = triggerKind === AnalysisScheduleTriggerKind.cron ? cronExpr.trim().replace(/\s+/g, ' ') : null
    const cleanTimezone = timezone.trim() || DEFAULT_SCHEDULE_TIMEZONE

    // 编辑时以既有 delivery_config 为基座，完整保留既有键与扩展配置，绝不静默抹除
    const deliveryConfig: Record<string, JsonValue> = mode === 'edit' ? toJsonValueRecord(target?.delivery_config) : {}

    if (targetKind === AnalysisScheduleTargetKind.auto_report) {
      if (publishNote.trim()) {
        deliveryConfig.publish_note = publishNote.trim()
      } else {
        delete deliveryConfig.publish_note
      }
    } else if (targetKind === AnalysisScheduleTargetKind.canvas_run) {
      if (targetNodeId && targetNodeId !== ALL_TERMINAL_BRANCHES_VALUE) {
        deliveryConfig.node_id = targetNodeId
        deliveryConfig.port = targetPort.trim() || 'output'
      } else {
        delete deliveryConfig.node_id
        delete deliveryConfig.port
      }
    }

    try {
      if (mode === 'create') {
        const payload: CreateScheduleRequest = {
          name: cleanName,
          description: cleanDesc,
          project_id: projectScope === SCOPE_STANDALONE ? null : projectScope,
          target_kind: targetKind,
          canvas_id: targetKind === AnalysisScheduleTargetKind.canvas_run ? selectedCanvasId : null,
          derived_dataset_id:
            targetKind === AnalysisScheduleTargetKind.derived_refresh ? selectedDerivedDatasetId : null,
          report_id:
            targetKind === AnalysisScheduleTargetKind.auto_report && !isTemplateAutoReport ? selectedReportId : null,
          report_template_id:
            targetKind === AnalysisScheduleTargetKind.auto_report && isTemplateAutoReport
              ? selectedReportTemplateId
              : null,
          trigger_kind: triggerKind,
          cron_expr: cleanCron,
          timezone: cleanTimezone,
          parameters: validation.parameters,
          delivery_config: deliveryConfig,
        }
        const res = await createMutation.mutateAsync({ data: payload })
        if (res.status === 200) {
          onSaved(res.data, 'create')
        }
      } else if (target) {
        const payload: UpdateScheduleRequest = {
          expected_version: target.version,
          name: cleanName,
          description: cleanDesc,
          trigger_kind: triggerKind,
          cron_expr: cleanCron,
          timezone: cleanTimezone,
          parameters: validation.parameters,
          delivery_config: deliveryConfig,
        }
        const res = await updateMutation.mutateAsync({
          scheduleId: target.id,
          data: payload,
        })
        if (res.status === 200) {
          onSaved(res.data, 'edit')
        }
      }
    } catch (error) {
      const message = formatAutomationError(error, '保存调度配置失败，请检查表单后重试')
      if (message) {
        setSubmitError(message)
      }
      if (isVersionConflictApiError(error)) {
        onVersionConflict?.()
      }
    }
  }

  return (
    <>
      <Modal.Header className="shrink-0">
        <Modal.Icon className="bg-accent-soft text-accent-soft-foreground">
          <CalendarClock className="size-5" aria-hidden="true" />
        </Modal.Icon>
        <div className="min-w-0 flex-1">
          <Modal.Heading>{mode === 'create' ? '新建自动化调度' : '编辑自动化调度'}</Modal.Heading>
          <p className="mt-0.5 text-xs text-muted">
            配置定时计划或数据源更新触发规则，支持画布运行、派生数据集刷新与自动定期报告草稿生成。
          </p>
        </div>
      </Modal.Header>

      <Modal.Body className="flex min-h-0 flex-1 flex-col gap-4 overflow-y-auto overscroll-contain">
        <Alert status="warning">
          <Alert.Indicator />
          <Alert.Content>
            <Alert.Title>后台调度安全约束</Alert.Title>
            <Alert.Description>
              含临时 Excel
              节点的资产禁止配置后台调度；每次运行前系统均按调度负责人实时权限重验数据访问范围，权限撤销后将自动阻断执行。
            </Alert.Description>
          </Alert.Content>
        </Alert>

        {submitError ? (
          <Alert status="danger">
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Description>{submitError}</Alert.Description>
            </Alert.Content>
          </Alert>
        ) : null}

        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          <FormField htmlFor="schedule-name-input" label="调度名称" required error={fieldErrors.name}>
            <Input
              id="schedule-name-input"
              value={name}
              disabled={isSubmitting}
              placeholder="例如：每日经营看板画布刷新"
              onChange={(event) => {
                setName(event.target.value)
                setFieldErrors((prev) => ({ ...prev, name: undefined }))
              }}
            />
          </FormField>

          <FormField
            htmlFor="schedule-project-select"
            label="所属分析范围"
            description={mode === 'edit' ? '编辑时不可变更所属项目范围' : '可归属至具体分析项目或作为独立调度维护'}
          >
            <ProSelect
              id="schedule-project-select"
              aria-label="所属分析范围"
              value={projectScope}
              options={projectOptions}
              disabled={mode === 'edit' || isSubmitting}
              onChange={setProjectScope}
            />
          </FormField>
        </div>

        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          <FormField
            htmlFor="schedule-target-kind-select"
            label="调度目标类型"
            required
            description={SCHEDULE_TARGET_KIND_META[targetKind].description}
          >
            <ProSelect
              id="schedule-target-kind-select"
              aria-label="调度目标类型"
              value={targetKind}
              options={SCHEDULE_TARGET_KIND_OPTIONS}
              disabled={mode === 'edit' || isSubmitting}
              onChange={(next) => {
                if (
                  next === AnalysisScheduleTargetKind.canvas_run ||
                  next === AnalysisScheduleTargetKind.derived_refresh ||
                  next === AnalysisScheduleTargetKind.auto_report
                ) {
                  setTargetKind(next)
                  setFieldErrors((prev) => ({ ...prev, targetAsset: undefined }))
                }
              }}
            />
          </FormField>

          <FormField
            htmlFor="schedule-target-asset-select"
            label={currentAssetLabel}
            required
            description={mode === 'edit' ? '编辑时不可更换已绑定的目标资产' : undefined}
            error={fieldErrors.targetAsset}
          >
            <ProSelect
              id="schedule-target-asset-select"
              aria-label={currentAssetLabel}
              value={currentAssetValue}
              options={currentAssetOptions}
              placeholder={`请选择${currentAssetLabel}`}
              emptyText={currentAssetEmptyText}
              disabled={mode === 'edit' || isSubmitting}
              isInvalid={Boolean(fieldErrors.targetAsset)}
              onChange={(next) => {
                if (targetKind === AnalysisScheduleTargetKind.canvas_run) {
                  setSelectedCanvasId(next)
                  setTargetNodeId(ALL_TERMINAL_BRANCHES_VALUE)
                  setTargetPort('output')
                  setParamInputs({})
                } else if (targetKind === AnalysisScheduleTargetKind.derived_refresh) {
                  setSelectedDerivedDatasetId(next)
                  setParamInputs({})
                } else if (isTemplateAutoReport) {
                  setSelectedReportTemplateId(next)
                  setParamInputs({})
                } else {
                  setSelectedReportId(next)
                  setParamInputs({})
                }
                setFieldErrors((prev) => ({ ...prev, targetAsset: undefined, parameters: undefined }))
              }}
            />
          </FormField>
        </div>

        {targetKind === AnalysisScheduleTargetKind.auto_report ? (
          <div className="rounded-lg border border-separator bg-surface-secondary p-3">
            <FormField
              htmlFor="schedule-auto-report-source-mode"
              label="自动报告来源"
              description={
                mode === 'edit'
                  ? '编辑时不可切换既有报告与模板绑定方式'
                  : '可绑定已有报告草稿，或绑定可复用报告模板（审核批准后按模板自动生成新报告并封版 v1）'
              }
            >
              <ProRadioGroup
                aria-label="自动报告来源"
                orientation="horizontal"
                value={autoReportSourceMode}
                disabled={mode === 'edit' || isSubmitting}
                options={[
                  { value: 'report', label: '已有分析报告' },
                  { value: 'template', label: '可复用报告模板' },
                ]}
                onChange={(next) => {
                  if (next === 'report' || next === 'template') {
                    setAutoReportSourceMode(next)
                    setParamInputs({})
                    setFieldErrors((prev) => ({ ...prev, targetAsset: undefined, parameters: undefined }))
                  }
                }}
              />
            </FormField>
          </div>
        ) : null}

        {targetKind === AnalysisScheduleTargetKind.canvas_run && selectedCanvasId ? (
          <div className="grid grid-cols-1 gap-3 rounded-lg border border-separator bg-surface-secondary p-3 sm:grid-cols-2">
            <FormField
              htmlFor="schedule-target-node-select"
              label="运行目标节点"
              description="留默认时执行画布全部终端输出分支；指定节点时仅运行该目标子图"
            >
              <ProSelect
                id="schedule-target-node-select"
                aria-label="运行目标节点"
                value={targetNodeId}
                options={canvasTargetNodeOptions}
                disabled={isSubmitting}
                onChange={(next) => {
                  setTargetNodeId(next || ALL_TERMINAL_BRANCHES_VALUE)
                }}
              />
            </FormField>

            {targetNodeId !== ALL_TERMINAL_BRANCHES_VALUE ? (
              <FormField
                htmlFor="schedule-target-port-select"
                label="目标输出端口（port）"
                description="仅当指定单一运行目标节点时生效"
              >
                <ProSelect
                  id="schedule-target-port-select"
                  aria-label="目标输出端口"
                  value={targetPort}
                  options={COMMON_PORT_OPTIONS}
                  disabled={isSubmitting}
                  onChange={(next) => {
                    setTargetPort(next || 'output')
                  }}
                />
              </FormField>
            ) : null}
          </div>
        ) : null}

        {scheduleParamInfo.declared.length > 0 || scheduleParamInfo.conflicts.length > 0 ? (
          <div className="flex flex-col gap-3 rounded-lg border border-separator bg-surface-secondary p-3">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <span className="text-xs font-semibold text-foreground">配方运行参数（parameters）</span>
              <span className="text-[11px] text-muted">调度触发时自动传入目标画布/报告执行</span>
            </div>

            {scheduleParamInfo.conflicts.length > 0 ? (
              <Alert status="warning">
                <Alert.Indicator />
                <Alert.Content>
                  <Alert.Title>报告含跨画布同名异型参数</Alert.Title>
                  <Alert.Description>
                    {scheduleParamInfo.conflicts.map((c) => `「${c.name}」（${c.detail}）`).join('；')}
                    请先在报告编辑器中按各内容块分别配置块级参数，调度层不会下发冲突共享参数。
                  </Alert.Description>
                </Alert.Content>
              </Alert>
            ) : null}

            {scheduleParamInfo.declared.length > 0 ? (
              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                {scheduleParamInfo.declared.map((param: { name: string; kind: ParameterKind; required: boolean }) => (
                  <FormField
                    key={param.name}
                    htmlFor={`schedule-param-${param.name}`}
                    label={`${param.name}（${PARAMETER_KIND_LABELS[param.kind]}）`}
                    required={param.required}
                    error={fieldErrors.parameters?.[param.name]}
                  >
                    <Input
                      id={`schedule-param-${param.name}`}
                      inputMode={param.kind === ParameterKind.number ? 'decimal' : undefined}
                      value={paramInputs[param.name] ?? ''}
                      disabled={isSubmitting}
                      placeholder={
                        param.kind === ParameterKind.number
                          ? '请输入数字，例如 100'
                          : `请输入${PARAMETER_KIND_LABELS[param.kind]}取值`
                      }
                      onChange={(event) => {
                        const nextVal = event.target.value
                        setParamInputs((prev) => ({ ...prev, [param.name]: nextVal }))
                        setFieldErrors((prev) => {
                          if (!prev.parameters) return prev
                          const rest = Object.fromEntries(
                            Object.entries(prev.parameters).filter(([k]) => k !== param.name),
                          )
                          return { ...prev, parameters: Object.keys(rest).length > 0 ? rest : undefined }
                        })
                      }}
                    />
                  </FormField>
                ))}
              </div>
            ) : null}
          </div>
        ) : null}

        {targetKind === AnalysisScheduleTargetKind.auto_report ? (
          <div className="flex flex-col gap-3 rounded-lg border border-accent-border bg-accent-soft p-3">
            <p className="text-xs leading-relaxed text-accent-soft-foreground">
              自动定期报告受人工复核门禁保护：调度运行仅生成待复核草稿（不会自动对外发布），需审核人在运行台账中打开草稿核验后手动批准发布。
            </p>
            <FormField
              htmlFor="schedule-publish-note-input"
              label="默认发布备注"
              description="可选，最多 255 字；人工批准发布且未另行填写意见时将作为快照发布说明"
              error={fieldErrors.publishNote}
            >
              <Input
                id="schedule-publish-note-input"
                value={publishNote}
                disabled={isSubmitting}
                placeholder="例如：周一例会定期经营复盘快照"
                onChange={(event) => {
                  setPublishNote(event.target.value)
                  setFieldErrors((prev) => ({ ...prev, publishNote: undefined }))
                }}
              />
            </FormField>
          </div>
        ) : null}

        <div className="flex flex-col gap-3 rounded-lg border border-separator bg-surface-secondary p-3">
          <ProRadioGroup
            id="schedule-trigger-kind-group"
            label="触发模式"
            value={triggerKind}
            options={SCHEDULE_TRIGGER_KIND_RADIO_OPTIONS}
            disabled={isSubmitting}
            onChange={(next) => {
              if (next === AnalysisScheduleTriggerKind.cron || next === AnalysisScheduleTriggerKind.on_source_update) {
                setTriggerKind(next)
                setFieldErrors((prev) => ({ ...prev, cron_expr: undefined }))
              }
            }}
          />

          {triggerKind === AnalysisScheduleTriggerKind.cron ? (
            <div className="flex flex-col gap-3 border-t border-separator pt-3">
              <div className="flex flex-col gap-1.5">
                <span className="text-xs font-medium text-foreground">常用 Cron 预设</span>
                <div className="flex flex-wrap gap-1.5">
                  {SCHEDULE_CRON_PRESETS.map((preset) => {
                    const isActive = cronExpr.trim() === preset.expr
                    return (
                      <Button
                        key={preset.id}
                        type="button"
                        size="sm"
                        variant={isActive ? 'primary' : 'outline'}
                        isDisabled={isSubmitting}
                        onPress={() => {
                          setCronExpr(preset.expr)
                          setFieldErrors((prev) => ({ ...prev, cron_expr: undefined }))
                        }}
                      >
                        <Clock className="size-3" aria-hidden="true" />
                        {preset.label}
                      </Button>
                    )
                  })}
                </div>
              </div>

              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                <FormField
                  htmlFor="schedule-cron-input"
                  label="Cron 表达式（5 段标准格式）"
                  required
                  description="格式：分 时 日 月 周，例如 0 9 * * 1-5（工作日 09:00）"
                  error={fieldErrors.cron_expr}
                >
                  <Input
                    id="schedule-cron-input"
                    className="font-mono"
                    value={cronExpr}
                    disabled={isSubmitting}
                    placeholder="0 9 * * *"
                    onChange={(event) => {
                      setCronExpr(event.target.value)
                      setFieldErrors((prev) => ({ ...prev, cron_expr: undefined }))
                    }}
                  />
                </FormField>

                <FormField
                  htmlFor="schedule-timezone-select"
                  label="执行时区"
                  required
                  description="按指定 IANA 时区计算下次触发时间"
                  error={fieldErrors.timezone}
                >
                  <ProSelect
                    id="schedule-timezone-select"
                    aria-label="调度执行时区"
                    value={timezone}
                    options={timezoneOptions}
                    disabled={isSubmitting}
                    onChange={(next) => {
                      setTimezone(next)
                      setFieldErrors((prev) => ({ ...prev, timezone: undefined }))
                    }}
                  />
                </FormField>
              </div>
            </div>
          ) : (
            <p className="border-t border-separator pt-2.5 text-xs text-muted">
              数据更新触发模式无需配置 Cron 表达式。系统将在依赖的上游数据源或数据集批次更新后按幂等键自动入队触发。
            </p>
          )}
        </div>

        <FormField
          htmlFor="schedule-description-input"
          label="用途说明"
          description="可选，最多 500 字，记录调度业务背景、消费对象与维护注意事项"
          error={fieldErrors.description}
        >
          <TextArea
            id="schedule-description-input"
            rows={2}
            value={description}
            disabled={isSubmitting}
            placeholder="例如：每日晨会前自动更新华东大区销售业绩指标"
            onChange={(event) => {
              setDescription(event.target.value)
              setFieldErrors((prev) => ({ ...prev, description: undefined }))
            }}
          />
        </FormField>
      </Modal.Body>

      <Modal.Footer className="flex shrink-0 items-center justify-end gap-2">
        <Button type="button" size="sm" variant="outline" isDisabled={isSubmitting} onPress={onClose}>
          取消
        </Button>
        <Button
          type="button"
          size="sm"
          variant="primary"
          isPending={isSubmitting}
          onPress={() => {
            void handleSubmit()
          }}
        >
          {mode === 'create' ? '创建调度' : '保存修改'}
        </Button>
      </Modal.Footer>
    </>
  )
}

export function ScheduleFormModal(props: ScheduleFormModalProps) {
  const { isOpen, mode, target, onClose } = props
  const contentKey = mode === 'edit' && target ? `edit-${target.id}-${String(target.version)}` : 'create'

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
          {isOpen ? <ScheduleFormModalContent key={contentKey} {...props} /> : null}
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
