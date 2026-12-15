import { Alert, Button, Input, Modal, TextArea } from '@heroui/react'
import { CalendarClock, Clock } from 'lucide-react'
import { useMemo, useState } from 'react'

import {
  AnalysisScheduleTargetKind,
  AnalysisScheduleTriggerKind,
  DatasetItemKind,
  type AnalysisProjectItem,
  type CanvasItem,
  type CreateScheduleRequest,
  type DatasetItem,
  type ReportItem,
  type ScheduleItem,
  type UpdateScheduleRequest,
} from '@/api/generated/model'
import { useCreateAnalysisSchedule, useUpdateAnalysisSchedule } from '@/api/generated/react-query/analysis/analysis'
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
}

function readPublishNote(target: ScheduleItem | null): string {
  const raw = target?.delivery_config?.publish_note
  return typeof raw === 'string' ? raw : ''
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

  const timezoneOptions = useMemo<ProSelectOption[]>(() => {
    const exists = SCHEDULE_TIMEZONE_OPTIONS.some((opt) => opt.value === timezone)
    if (exists || !timezone.trim()) {
      return [...SCHEDULE_TIMEZONE_OPTIONS]
    }
    return [{ value: timezone, label: `${timezone}（自定义）` }, ...SCHEDULE_TIMEZONE_OPTIONS]
  }, [timezone])

  const currentAssetOptions =
    targetKind === AnalysisScheduleTargetKind.canvas_run
      ? canvasOptions
      : targetKind === AnalysisScheduleTargetKind.derived_refresh
        ? derivedDatasetOptions
        : reportOptions

  const currentAssetValue =
    targetKind === AnalysisScheduleTargetKind.canvas_run
      ? selectedCanvasId
      : targetKind === AnalysisScheduleTargetKind.derived_refresh
        ? selectedDerivedDatasetId
        : selectedReportId

  const currentAssetLabel =
    targetKind === AnalysisScheduleTargetKind.canvas_run
      ? '目标分析画布'
      : targetKind === AnalysisScheduleTargetKind.derived_refresh
        ? '目标派生数据集'
        : '目标分析报告'

  const currentAssetEmptyText =
    targetKind === AnalysisScheduleTargetKind.canvas_run
      ? '暂无可选分析画布'
      : targetKind === AnalysisScheduleTargetKind.derived_refresh
        ? '暂无可选派生数据集（仅 kind=derived 支持后台刷新）'
        : '暂无可选分析报告'

  const isSubmitting = createMutation.isPending || updateMutation.isPending

  const validate = (): boolean => {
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

    setFieldErrors(errors)
    return Object.keys(errors).length === 0
  }

  const handleSubmit = async () => {
    setSubmitError(null)
    if (!validate()) {
      return
    }

    const cleanName = name.trim()
    const cleanDesc = description.trim() || null
    const cleanCron = triggerKind === AnalysisScheduleTriggerKind.cron ? cronExpr.trim().replace(/\s+/g, ' ') : null
    const cleanTimezone = timezone.trim() || DEFAULT_SCHEDULE_TIMEZONE
    const deliveryConfig: Record<string, string> =
      targetKind === AnalysisScheduleTargetKind.auto_report && publishNote.trim()
        ? { publish_note: publishNote.trim() }
        : {}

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
          report_id: targetKind === AnalysisScheduleTargetKind.auto_report ? selectedReportId : null,
          trigger_kind: triggerKind,
          cron_expr: cleanCron,
          timezone: cleanTimezone,
          parameters: {},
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
                } else if (targetKind === AnalysisScheduleTargetKind.derived_refresh) {
                  setSelectedDerivedDatasetId(next)
                } else {
                  setSelectedReportId(next)
                }
                setFieldErrors((prev) => ({ ...prev, targetAsset: undefined }))
              }}
            />
          </FormField>
        </div>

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
