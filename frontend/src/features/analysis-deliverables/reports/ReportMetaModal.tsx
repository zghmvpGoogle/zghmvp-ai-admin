import { Alert, Button, Input, Label, Modal, TextArea, TextField } from '@heroui/react'
import { useState } from 'react'

import {
  AnalysisReportMode,
  type AnalysisProjectItem,
  type ReportCreate,
  type ReportItem,
  type ReportUpdate,
} from '@/api/generated/model'
import { ProSelect } from '@/components/common/ProSelect'
import { REPORT_MODE_OPTIONS } from '@/features/analysis-deliverables/reports/report-helpers'
import { buildProjectAssignmentOptions, SCOPE_STANDALONE } from '@/features/analysis-deliverables/utils/scope'

export interface ReportMetaModalProps {
  mode: 'create' | 'edit'
  isOpen: boolean
  initialReport?: ReportItem | null
  projects: readonly AnalysisProjectItem[]
  isSubmitting: boolean
  submitError: string | null
  onClose: () => void
  onSubmitCreate: (payload: ReportCreate) => void
  onSubmitEdit: (reportId: string, payload: ReportUpdate) => void
}

export function ReportMetaModal({
  mode,
  isOpen,
  initialReport,
  projects,
  isSubmitting,
  submitError,
  onClose,
  onSubmitCreate,
  onSubmitEdit,
}: ReportMetaModalProps) {
  const isEdit = mode === 'edit' && initialReport != null
  const [title, setTitle] = useState(() => (isEdit ? initialReport.title : ''))
  const [description, setDescription] = useState(() => (isEdit ? (initialReport.description ?? '') : ''))
  const [reportMode, setReportMode] = useState<AnalysisReportMode>(() =>
    isEdit ? initialReport.mode : AnalysisReportMode.dynamic,
  )
  const [projectChoice, setProjectChoice] = useState(() =>
    isEdit ? (initialReport.project_id ?? SCOPE_STANDALONE) : SCOPE_STANDALONE,
  )
  const [localError, setLocalError] = useState<string | null>(null)

  const projectOptions = buildProjectAssignmentOptions(projects)

  const handleSubmit = () => {
    const cleanTitle = title.trim()
    if (!cleanTitle) {
      setLocalError('请填写分析报告标题')
      return
    }
    if (cleanTitle.length > 120) {
      setLocalError('报告标题不能超过 120 个字符')
      return
    }
    setLocalError(null)
    const cleanDesc = description.trim() || null

    if (isEdit) {
      onSubmitEdit(initialReport.id, {
        version: initialReport.version,
        title: cleanTitle,
        description: cleanDesc,
        mode: reportMode,
      })
      return
    }

    onSubmitCreate({
      title: cleanTitle,
      description: cleanDesc,
      project_id: projectChoice === SCOPE_STANDALONE ? null : projectChoice,
      mode: reportMode,
      blocks: [],
    })
  }

  const displayError = localError ?? submitError

  return (
    <Modal.Backdrop
      isOpen={isOpen}
      onOpenChange={(open) => {
        if (!open) onClose()
      }}
    >
      <Modal.Container placement="center" className="p-4 sm:p-6">
        <Modal.Dialog className="flex max-h-[min(85dvh,840px)] w-full max-w-[600px] flex-col overflow-hidden rounded-lg">
          <Modal.CloseTrigger />
          <Modal.Header className="shrink-0">
            <Modal.Heading>{isEdit ? '编辑报告基本信息与模式' : '新建协作分析报告'}</Modal.Heading>
            <p className="mt-1 text-xs text-muted">
              动态报告随来源画布实时刷新；静态报告支持封版冻结不可变快照与后端多格式导出。
            </p>
          </Modal.Header>

          <Modal.Body className="flex min-h-0 flex-1 flex-col gap-3 overflow-y-auto overscroll-contain py-3">
            {displayError ? (
              <Alert status="danger">
                <Alert.Indicator />
                <Alert.Content>
                  <Alert.Title>{displayError}</Alert.Title>
                </Alert.Content>
              </Alert>
            ) : null}

            <TextField isRequired value={title} onChange={setTitle}>
              <Label>报告标题</Label>
              <Input placeholder="例如：2026 Q4 华东区域经营复盘报告" maxLength={120} />
            </TextField>

            <ProSelect
              label="报告模式"
              value={reportMode}
              options={REPORT_MODE_OPTIONS}
              onChange={(val) => {
                setReportMode(val as AnalysisReportMode)
              }}
            />

            {!isEdit ? (
              <ProSelect label="归属范围" value={projectChoice} options={projectOptions} onChange={setProjectChoice} />
            ) : null}

            <TextField value={description} onChange={setDescription}>
              <Label>报告摘要说明（可选）</Label>
              <TextArea rows={3} placeholder="说明报告受众、统计周期与口径前提…" maxLength={500} />
            </TextField>
          </Modal.Body>

          <Modal.Footer className="shrink-0">
            <Button type="button" variant="outline" isDisabled={isSubmitting} onPress={onClose}>
              取消
            </Button>
            <Button type="button" variant="primary" isPending={isSubmitting} onPress={handleSubmit}>
              {isEdit ? '保存更改' : '创建报告'}
            </Button>
          </Modal.Footer>
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
