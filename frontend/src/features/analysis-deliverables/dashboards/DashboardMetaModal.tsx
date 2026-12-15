import { Alert, Button, Input, Label, Modal, TextArea, TextField } from '@heroui/react'
import { useState } from 'react'

import type { AnalysisProjectItem, DashboardCreate, DashboardItem, DashboardUpdate } from '@/api/generated/model'
import { ProSelect } from '@/components/common/ProSelect'
import { buildProjectAssignmentOptions, SCOPE_STANDALONE } from '@/features/analysis-deliverables/utils/scope'

export interface DashboardMetaModalProps {
  mode: 'create' | 'edit'
  isOpen: boolean
  initialDashboard?: DashboardItem | null
  projects: readonly AnalysisProjectItem[]
  isSubmitting: boolean
  submitError: string | null
  onClose: () => void
  onSubmitCreate: (payload: DashboardCreate) => void
  onSubmitEdit: (dashboardId: string, payload: DashboardUpdate) => void
}

export function DashboardMetaModal({
  mode,
  isOpen,
  initialDashboard,
  projects,
  isSubmitting,
  submitError,
  onClose,
  onSubmitCreate,
  onSubmitEdit,
}: DashboardMetaModalProps) {
  const isEdit = mode === 'edit' && initialDashboard != null
  const [name, setName] = useState(() => (isEdit ? initialDashboard.name : ''))
  const [description, setDescription] = useState(() => (isEdit ? (initialDashboard.description ?? '') : ''))
  const [projectChoice, setProjectChoice] = useState(() =>
    isEdit ? (initialDashboard.project_id ?? SCOPE_STANDALONE) : SCOPE_STANDALONE,
  )
  const [localError, setLocalError] = useState<string | null>(null)

  const projectOptions = buildProjectAssignmentOptions(projects)

  const handleSubmit = () => {
    const trimmed = name.trim()
    if (!trimmed) {
      setLocalError('请填写仪表盘名称')
      return
    }
    if (trimmed.length > 80) {
      setLocalError('仪表盘名称不能超过 80 个字符')
      return
    }
    setLocalError(null)
    const cleanedDesc = description.trim() || null

    if (isEdit) {
      onSubmitEdit(initialDashboard.id, {
        version: initialDashboard.version,
        name: trimmed,
        description: cleanedDesc,
      })
      return
    }

    onSubmitCreate({
      name: trimmed,
      description: cleanedDesc,
      project_id: projectChoice === SCOPE_STANDALONE ? null : projectChoice,
      layout: { columns: 12, widgets: [] },
      global_filters: [],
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
            <Modal.Heading>{isEdit ? '编辑仪表盘信息' : '新建多画布仪表盘'}</Modal.Heading>
            <p className="mt-1 text-xs text-muted">
              {isEdit
                ? '更新名称与说明将校验当前版本号，确保多人协作时不覆盖他人布局。'
                : '支持在同一看板内编排来自多张分析画布的图表、指标与明细组件，并按当前访问者实时权限隔离展示。'}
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

            <TextField isRequired value={name} onChange={setName}>
              <Label>仪表盘名称</Label>
              <Input placeholder="例如：华东区经营监测多画布看板" maxLength={80} />
            </TextField>

            {!isEdit ? (
              <ProSelect label="归属范围" value={projectChoice} options={projectOptions} onChange={setProjectChoice} />
            ) : null}

            <TextField value={description} onChange={setDescription}>
              <Label>看板说明（可选）</Label>
              <TextArea rows={3} placeholder="描述看板监测指标、更新频率与适用范围…" maxLength={500} />
            </TextField>
          </Modal.Body>

          <Modal.Footer className="shrink-0">
            <Button type="button" variant="outline" isDisabled={isSubmitting} onPress={onClose}>
              取消
            </Button>
            <Button type="button" variant="primary" isPending={isSubmitting} onPress={handleSubmit}>
              {isEdit ? '保存更改' : '创建仪表盘'}
            </Button>
          </Modal.Footer>
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
