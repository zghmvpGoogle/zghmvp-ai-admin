import { Alert, Button, Card, Checkbox, Input, Modal, Spinner, TextArea } from '@heroui/react'
import { useQueryClient } from '@tanstack/react-query'
import { BookTemplate, FilePlus2, Trash2 } from 'lucide-react'
import { useMemo, useState } from 'react'

import {
  AnalysisReportMode,
  type AnalysisProjectItem,
  type ReportItem,
  type ReportTemplateItem,
} from '@/api/generated/model'
import {
  getListAnalysisReportTemplatesQueryKey,
  useCreateAnalysisReportFromTemplate,
  useDeleteAnalysisReportTemplate,
  useListAnalysisReportTemplates,
  useSaveAnalysisReportAsTemplate,
} from '@/api/generated/react-query/analysis/analysis'
import { FormField } from '@/components/common/FormField'
import { ProChip } from '@/components/common/ProChip'
import { ProSelect } from '@/components/common/ProSelect'
import { REPORT_MODE_LABELS, REPORT_MODE_OPTIONS } from '@/features/analysis-deliverables/reports/report-helpers'
import { formatDeliverableError } from '@/features/analysis-deliverables/utils/errors'
import {
  buildProjectAssignmentOptions,
  resolveScopeLabel,
  SCOPE_STANDALONE,
} from '@/features/analysis-deliverables/utils/scope'
import { formatDateTimeMinute, formatNumber } from '@/lib/format'
import { withTenantQueryKey } from '@/lib/query-client'

export interface SaveReportAsTemplateModalProps {
  isOpen: boolean
  report: ReportItem | null
  projectMap: ReadonlyMap<string, AnalysisProjectItem>
  tenantId: string | null
  onClose: () => void
  onSaved: (template: { id: string; name: string; version: number }) => void
}

function SaveReportAsTemplateForm({
  report,
  projectMap,
  tenantId,
  onClose,
  onSaved,
}: Omit<SaveReportAsTemplateModalProps, 'isOpen'> & { report: ReportItem }) {
  const queryClient = useQueryClient()
  const saveMutation = useSaveAnalysisReportAsTemplate()

  const [name, setName] = useState(`${report.title} 模板`)
  const [description, setDescription] = useState(report.description ?? '')
  const [includeBrandStyle, setIncludeBrandStyle] = useState(true)
  const [errorMsg, setErrorMsg] = useState<string | null>(null)

  const isTenantVisible = !report.project_id
  const scopeLabel = resolveScopeLabel(report.project_id, projectMap)

  const handleSave = async () => {
    const cleanName = name.trim()
    if (!cleanName) {
      setErrorMsg('请输入模板名称')
      return
    }
    setErrorMsg(null)
    try {
      const res = await saveMutation.mutateAsync({
        reportId: report.id,
        data: {
          name: cleanName,
          description: description.trim() || null,
          include_brand_style: includeBrandStyle,
        },
      })
      if (res.status === 200) {
        await queryClient.invalidateQueries({
          queryKey: withTenantQueryKey(getListAnalysisReportTemplatesQueryKey(), tenantId),
        })
        await queryClient.invalidateQueries({ queryKey: ['/api/v1/tenant/analysis/report-templates'] })
        onSaved({ id: res.data.id, name: cleanName, version: res.data.version })
      }
    } catch (error) {
      setErrorMsg(formatDeliverableError(error, '保存报告模板失败，请确认您具备该报告的编辑与再分享权限'))
    }
  }

  return (
    <>
      <Modal.Header>
        <Modal.Icon className="bg-accent-soft text-accent-soft-foreground">
          <BookTemplate className="size-5" aria-hidden="true" />
        </Modal.Icon>
        <div className="min-w-0 flex-1">
          <Modal.Heading>将报告章节结构存为可复用模板</Modal.Heading>
          <p className="mt-0.5 text-xs text-muted">
            来源报告：{report.title}（{scopeLabel}）
          </p>
        </div>
      </Modal.Header>

      <Modal.Body className="flex flex-col gap-3.5">
        <Alert status="warning">
          <Alert.Indicator />
          <Alert.Content>
            <Alert.Title>
              {isTenantVisible ? '可见范围提示：全租户分析成员可见' : `可见范围提示：仅「${scopeLabel}」项目成员可见`}
            </Alert.Title>
            <Alert.Description>
              为防止原报告私有素材与数据结论意外扩散，保存模板时仅保留章节结构与参数占位，自动剥离私有受控图片、含数值
              AI 结论正文及口径依据原文。
            </Alert.Description>
          </Alert.Content>
        </Alert>

        {errorMsg ? (
          <Alert status="danger">
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Description>{errorMsg}</Alert.Description>
            </Alert.Content>
          </Alert>
        ) : null}

        <FormField htmlFor="save-template-name" label="模板名称" required>
          <Input
            id="save-template-name"
            value={name}
            maxLength={120}
            disabled={saveMutation.isPending}
            placeholder="例如：月度经营复盘标准模板"
            onChange={(e) => {
              setName(e.target.value)
            }}
          />
        </FormField>

        <FormField htmlFor="save-template-desc" label="模板说明">
          <TextArea
            id="save-template-desc"
            rows={3}
            value={description}
            maxLength={500}
            disabled={saveMutation.isPending}
            placeholder="说明适用周期、章节构成与推荐参数…"
            onChange={(e) => {
              setDescription(e.target.value)
            }}
          />
        </FormField>

        <Checkbox isSelected={includeBrandStyle} isDisabled={saveMutation.isPending} onChange={setIncludeBrandStyle}>
          <Checkbox.Control>
            <Checkbox.Indicator />
          </Checkbox.Control>
          <Checkbox.Content>
            <span className="text-xs font-medium text-foreground">附带当前租户品牌页眉与主题配色配置</span>
          </Checkbox.Content>
        </Checkbox>
      </Modal.Body>

      <Modal.Footer>
        <Button type="button" variant="outline" isDisabled={saveMutation.isPending} onPress={onClose}>
          取消
        </Button>
        <Button
          type="button"
          variant="primary"
          data-testid="confirm-save-template-btn"
          isPending={saveMutation.isPending}
          onPress={() => {
            void handleSave()
          }}
        >
          保存为可复用模板
        </Button>
      </Modal.Footer>
    </>
  )
}

export function SaveReportAsTemplateModal(props: SaveReportAsTemplateModalProps) {
  return (
    <Modal.Backdrop
      isOpen={props.isOpen && Boolean(props.report)}
      onOpenChange={(open) => {
        if (!open) props.onClose()
      }}
    >
      <Modal.Container placement="center" size="md">
        <Modal.Dialog>
          <Modal.CloseTrigger />
          {props.isOpen && props.report ? (
            <SaveReportAsTemplateForm
              key={props.report.id}
              report={props.report}
              projectMap={props.projectMap}
              tenantId={props.tenantId}
              onClose={props.onClose}
              onSaved={props.onSaved}
            />
          ) : null}
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}

export interface ReportTemplatesLibraryModalProps {
  isOpen: boolean
  projects: readonly AnalysisProjectItem[]
  projectMap: ReadonlyMap<string, AnalysisProjectItem>
  canCreateReport: boolean
  tenantId: string | null
  onClose: () => void
  onCreatedReport: (report: { id: string; title: string; version: number }) => void
}

export function ReportTemplatesLibraryModal({
  isOpen,
  projects,
  projectMap,
  canCreateReport,
  tenantId,
  onClose,
  onCreatedReport,
}: ReportTemplatesLibraryModalProps) {
  const queryClient = useQueryClient()
  const templatesQuery = useListAnalysisReportTemplates(undefined, {
    query: {
      enabled: isOpen,
      queryKey: withTenantQueryKey(getListAnalysisReportTemplatesQueryKey(), tenantId),
    },
  })
  const createFromTemplateMutation = useCreateAnalysisReportFromTemplate()
  const deleteTemplateMutation = useDeleteAnalysisReportTemplate()

  const templates = useMemo(
    () => (templatesQuery.data?.status === 200 ? templatesQuery.data.data.items : []),
    [templatesQuery.data],
  )
  const [selectedTemplate, setSelectedTemplate] = useState<ReportTemplateItem | null>(null)
  const [newTitle, setNewTitle] = useState('')
  const [newDescription, setNewDescription] = useState('')
  const [newMode, setNewMode] = useState<AnalysisReportMode>(AnalysisReportMode.dynamic)
  const [newProjectScope, setNewProjectScope] = useState<string>(SCOPE_STANDALONE)
  const [actionError, setActionError] = useState<string | null>(null)

  const projectOptions = useMemo(() => buildProjectAssignmentOptions(projects), [projects])

  const openUseTemplate = (tpl: ReportTemplateItem) => {
    setSelectedTemplate(tpl)
    setNewTitle(`${tpl.name} · 新报告`)
    setNewDescription(tpl.description ?? '')
    setNewMode(tpl.mode)
    setNewProjectScope(tpl.project_id ?? SCOPE_STANDALONE)
    setActionError(null)
  }

  const handleCreateReport = async () => {
    if (!selectedTemplate) return
    const cleanTitle = newTitle.trim()
    if (!cleanTitle) {
      setActionError('请输入新报告标题')
      return
    }
    setActionError(null)
    try {
      const res = await createFromTemplateMutation.mutateAsync({
        templateId: selectedTemplate.id,
        data: {
          title: cleanTitle,
          description: newDescription.trim() || null,
          mode: newMode,
          project_id: newProjectScope === SCOPE_STANDALONE ? null : newProjectScope,
        },
      })
      if (res.status === 200) {
        setSelectedTemplate(null)
        onCreatedReport({ id: res.data.id, title: cleanTitle, version: res.data.version })
      }
    } catch (error) {
      setActionError(formatDeliverableError(error, '基于模板新建报告失败，请稍后重试'))
    }
  }

  const handleDeleteTemplate = async (tpl: ReportTemplateItem) => {
    setActionError(null)
    try {
      const res = await deleteTemplateMutation.mutateAsync({
        templateId: tpl.id,
        params: { version: tpl.version },
      })
      if (res.status === 200) {
        if (selectedTemplate?.id === tpl.id) {
          setSelectedTemplate(null)
        }
        await queryClient.invalidateQueries({ queryKey: ['/api/v1/tenant/analysis/report-templates'] })
      }
    } catch (error) {
      setActionError(formatDeliverableError(error, '删除模板失败，可能存在版本冲突或无权限'))
    }
  }

  return (
    <Modal.Backdrop
      isOpen={isOpen}
      onOpenChange={(open) => {
        if (!open) {
          setSelectedTemplate(null)
          onClose()
        }
      }}
    >
      <Modal.Container placement="center" size="lg">
        <Modal.Dialog className="max-h-[85vh]">
          <Modal.CloseTrigger />
          <Modal.Header className="shrink-0">
            <Modal.Icon className="bg-accent-soft text-accent-soft-foreground">
              <BookTemplate className="size-5" aria-hidden="true" />
            </Modal.Icon>
            <div className="min-w-0 flex-1">
              <Modal.Heading>可复用报告模板库</Modal.Heading>
              <p className="mt-0.5 text-xs text-muted">
                按当前权限筛选展示租户级与项目内可用报告模板；也可在自动化调度中直接按模板生成周期报告草稿。
              </p>
            </div>
          </Modal.Header>

          <Modal.Body className="flex min-h-0 flex-1 flex-col gap-3 overflow-y-auto overscroll-contain">
            {actionError ? (
              <Alert status="danger">
                <Alert.Indicator />
                <Alert.Content>
                  <Alert.Description>{actionError}</Alert.Description>
                </Alert.Content>
              </Alert>
            ) : null}

            {selectedTemplate ? (
              <Card
                data-testid="create-from-template-form"
                className="flex flex-col gap-3 rounded-lg border border-accent-border bg-surface-secondary p-4"
              >
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <h3 className="text-sm font-semibold text-foreground">基于模板「{selectedTemplate.name}」新建报告</h3>
                  <Button
                    type="button"
                    size="sm"
                    variant="ghost"
                    onPress={() => {
                      setSelectedTemplate(null)
                    }}
                  >
                    返回模板列表
                  </Button>
                </div>

                <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                  <FormField htmlFor="tpl-new-report-title" label="新报告标题" required>
                    <Input
                      id="tpl-new-report-title"
                      value={newTitle}
                      maxLength={120}
                      disabled={createFromTemplateMutation.isPending}
                      onChange={(e) => {
                        setNewTitle(e.target.value)
                      }}
                    />
                  </FormField>

                  <FormField htmlFor="tpl-new-report-mode" label="报告模式">
                    <ProSelect
                      id="tpl-new-report-mode"
                      aria-label="新报告模式"
                      value={newMode}
                      options={REPORT_MODE_OPTIONS}
                      disabled={createFromTemplateMutation.isPending}
                      onChange={(val) => {
                        if (val === AnalysisReportMode.dynamic || val === AnalysisReportMode.static) {
                          setNewMode(val)
                        }
                      }}
                    />
                  </FormField>
                </div>

                <FormField htmlFor="tpl-new-report-scope" label="目标归属项目">
                  <ProSelect
                    id="tpl-new-report-scope"
                    aria-label="目标归属项目"
                    value={newProjectScope}
                    options={projectOptions}
                    disabled={createFromTemplateMutation.isPending}
                    onChange={setNewProjectScope}
                  />
                </FormField>

                <FormField htmlFor="tpl-new-report-desc" label="报告说明（可选）">
                  <TextArea
                    id="tpl-new-report-desc"
                    rows={2}
                    value={newDescription}
                    maxLength={500}
                    disabled={createFromTemplateMutation.isPending}
                    onChange={(e) => {
                      setNewDescription(e.target.value)
                    }}
                  />
                </FormField>

                <div className="flex justify-end gap-2">
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    isDisabled={createFromTemplateMutation.isPending}
                    onPress={() => {
                      setSelectedTemplate(null)
                    }}
                  >
                    取消
                  </Button>
                  <Button
                    type="button"
                    size="sm"
                    variant="primary"
                    data-testid="confirm-create-from-template-btn"
                    isPending={createFromTemplateMutation.isPending}
                    onPress={() => {
                      void handleCreateReport()
                    }}
                  >
                    <FilePlus2 className="size-3.5" aria-hidden="true" />
                    确认创建报告
                  </Button>
                </div>
              </Card>
            ) : templatesQuery.isLoading ? (
              <div className="flex items-center justify-center gap-2 py-8 text-xs text-muted">
                <Spinner size="sm" />
                <span>正在加载模板库…</span>
              </div>
            ) : templates.length === 0 ? (
              <div className="rounded-lg border border-dashed border-separator bg-surface-secondary px-4 py-8 text-center text-xs text-muted">
                暂无可复用报告模板。可在已有分析报告工具栏中点击「存为模板」沉淀标准章节结构。
              </div>
            ) : (
              <div className="grid gap-2.5" data-testid="report-templates-list">
                {templates.map((tpl) => (
                  <Card
                    key={tpl.id}
                    data-testid={`report-template-item-${tpl.id}`}
                    className="flex flex-col gap-2 rounded-lg border border-separator bg-surface p-3.5"
                  >
                    <div className="flex flex-wrap items-start justify-between gap-2">
                      <div className="min-w-0 flex-1">
                        <div className="flex flex-wrap items-center gap-1.5">
                          <span className="text-sm font-semibold text-foreground">{tpl.name}</span>
                          <ProChip tone={tpl.project_id ? 'default' : 'warning'}>
                            {tpl.project_id
                              ? `项目内可见 · ${resolveScopeLabel(tpl.project_id, projectMap)}`
                              : '全租户可见'}
                          </ProChip>
                          <ProChip tone="default">{REPORT_MODE_LABELS[tpl.mode]}</ProChip>
                          <ProChip tone="default">{formatNumber(tpl.blocks?.length ?? 0)} 个内容块</ProChip>
                        </div>
                        {tpl.description ? (
                          <p className="mt-1 text-xs leading-relaxed text-muted">{tpl.description}</p>
                        ) : null}
                        <p className="mt-1 text-[11px] text-muted tabular-nums">
                          版本 v{formatNumber(tpl.version)} · 更新于 {formatDateTimeMinute(tpl.updated_at)}
                        </p>
                      </div>

                      <div className="flex shrink-0 items-center gap-1.5">
                        {canCreateReport ? (
                          <Button
                            type="button"
                            size="sm"
                            variant="primary"
                            data-testid={`use-template-btn-${tpl.id}`}
                            onPress={() => {
                              openUseTemplate(tpl)
                            }}
                          >
                            <FilePlus2 className="size-3.5" aria-hidden="true" />
                            按此模板新建
                          </Button>
                        ) : null}
                        {tpl.can_edit ? (
                          <Button
                            type="button"
                            size="sm"
                            variant="outline"
                            isIconOnly
                            aria-label={`删除模板：${tpl.name}`}
                            isDisabled={deleteTemplateMutation.isPending}
                            onPress={() => {
                              void handleDeleteTemplate(tpl)
                            }}
                          >
                            <Trash2 className="size-3.5 text-danger" aria-hidden="true" />
                          </Button>
                        ) : null}
                      </div>
                    </div>
                  </Card>
                ))}
              </div>
            )}
          </Modal.Body>

          <Modal.Footer className="shrink-0">
            <Button type="button" variant="outline" onPress={onClose}>
              关闭
            </Button>
          </Modal.Footer>
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
