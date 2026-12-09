import { Alert, Button, CloseButton, Modal } from '@heroui/react'
import { GitBranchPlus } from 'lucide-react'
import { useId, useState } from 'react'

import {
  MultipartUploadCategory,
  type AssessmentFormulaVersionItem,
  type CompleteMultipartUploadResponse,
} from '@/api/generated/model'
import { FormField } from '@/components/common/FormField'
import { MultipartFileUploader } from '@/components/common/MultipartFileUploader'
import { ProChip, ProStatusDot } from '@/components/common/ProChip'
import { ProMonthPicker } from '@/components/common/ProDateTimePicker'
import { FORMULA_DOCUMENT_ACCEPTED_TYPES, FORMULA_VERSION_STATUS_META } from '@/features/assessments/constants'
import { useCreateAssessmentFormulaRevision, useCreateAssessmentFormulaVersion } from '@/features/assessments/hooks'
import { resolveAssessmentActionError } from '@/features/assessments/utils/assessment-helpers'
import { formatNumber } from '@/lib/format'

export interface AssessmentFormulaRevisionModalProps {
  isOpen: boolean
  schemeId: string
  schemeName: string
  sourceVersion: AssessmentFormulaVersionItem | null
  onClose: () => void
  onCreated: (created: AssessmentFormulaVersionItem) => void
}

function FormulaRevisionModalBody({
  schemeId,
  schemeName,
  sourceVersion,
  onClose,
  onCreated,
}: {
  schemeId: string
  schemeName: string
  sourceVersion: AssessmentFormulaVersionItem
  onClose: () => void
  onCreated: (created: AssessmentFormulaVersionItem) => void
}) {
  const monthFieldId = useId()
  const [targetMonth, setTargetMonth] = useState<string>(sourceVersion.effective_month)
  const [uploadedFile, setUploadedFile] = useState<CompleteMultipartUploadResponse | null>(null)
  const [formError, setFormError] = useState<string | null>(null)

  const createRevisionMutation = useCreateAssessmentFormulaRevision()
  const createVersionMutation = useCreateAssessmentFormulaVersion()
  const isSubmitting = createRevisionMutation.isPending || createVersionMutation.isPending

  const isSameMonth = targetMonth === sourceVersion.effective_month
  const sourceStatusMeta = FORMULA_VERSION_STATUS_META[sourceVersion.status]

  const handleSubmit = async () => {
    setFormError(null)
    if (!/^\d{4}-(0[1-9]|1[0-2])$/.test(targetMonth)) {
      setFormError('请选择有效的目标生效月份（YYYY-MM）')
      return
    }

    try {
      if (isSameMonth) {
        const res = await createRevisionMutation.mutateAsync({
          schemeId,
          versionId: sourceVersion.id,
          data: {
            source_file_id: uploadedFile ? uploadedFile.file_id : null,
          },
        })
        if (res.status === 201) {
          onCreated(res.data)
        }
        return
      }

      if (!sourceVersion.formula_definition) {
        setFormError('源公式版本缺少结构化公式定义，无法跨月克隆为新版本。')
        return
      }

      const res = await createVersionMutation.mutateAsync({
        schemeId,
        data: {
          effective_month: targetMonth,
          source_file_id: uploadedFile ? uploadedFile.file_id : null,
          data_source_id: sourceVersion.data_source_id ?? null,
          formula_definition: {
            ...sourceVersion.formula_definition,
            effective_month: targetMonth,
          },
        },
      })
      if (res.status === 201) {
        onCreated(res.data)
      }
    } catch (error) {
      const resolved = resolveAssessmentActionError(error, { context: 'revision' })
      if (resolved) {
        setFormError(resolved.message)
      }
    }
  }

  return (
    <>
      <Modal.Header className="flex shrink-0 items-center justify-between border-b border-separator px-5 py-3.5">
        <div className="flex items-center gap-2">
          <GitBranchPlus className="size-4 text-accent" aria-hidden="true" />
          <Modal.Heading className="text-sm font-semibold text-foreground">基于历史版本新建修订版</Modal.Heading>
        </div>
        <CloseButton aria-label="关闭新建修订版弹窗" isDisabled={isSubmitting} onPress={onClose} />
      </Modal.Header>

      <Modal.Body className="flex min-h-0 flex-1 flex-col gap-4 overflow-y-auto overscroll-contain px-5 py-4">
        <div className="rounded-md border border-separator bg-surface-secondary p-3.5">
          <span className="text-xs font-semibold text-foreground">源基准公式版本</span>
          <div className="mt-2 flex flex-wrap items-center gap-2 text-xs">
            <span className="font-medium text-foreground">{schemeName}</span>
            <ProChip tone="accent" className="font-mono tabular-nums">
              {sourceVersion.effective_month} v{formatNumber(sourceVersion.version_no)}
            </ProChip>
            <ProStatusDot tone={sourceStatusMeta.tone} label={sourceStatusMeta.label} />
          </div>
          <p className="mt-2 text-xs leading-relaxed text-muted">
            已发布的源版本将保持永久只读且完整留痕。新建修订版会自动复制全部指标定义并重置逐条确认与试算状态，需重新核对试算并经双人审批后才可生效。
          </p>
        </div>

        {formError ? (
          <div role="alert">
            <Alert status="danger">
              <Alert.Indicator />
              <Alert.Content>
                <Alert.Description className="text-xs">{formError}</Alert.Description>
              </Alert.Content>
            </Alert>
          </div>
        ) : null}

        <FormField
          htmlFor={monthFieldId}
          label="目标生效月份"
          required
          description={
            isSameMonth
              ? `保持源版本月份 ${sourceVersion.effective_month}：将在同月下递增版本号新建修订版，发布后自动替代当前已发布版本。`
              : `切换为 ${targetMonth}：将复制当前已发布公式作为 ${targetMonth} 的初始待确认版本，适用于跨月沿用并微调。`
          }
        >
          <ProMonthPicker
            id={monthFieldId}
            aria-label="目标生效月份"
            value={targetMonth}
            disabled={isSubmitting}
            onChange={(next) => {
              setTargetMonth(next)
              setFormError(null)
            }}
            className="w-full sm:w-64"
          />
        </FormField>

        <div className="flex flex-col gap-2 rounded-lg border border-separator bg-surface-secondary p-3.5">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <span className="text-xs font-medium text-foreground">绑定修订版方案文档（选填）</span>
            <span className="text-xs text-muted">支持 .txt / .md / .csv / .xlsx / .docx，上限 10 MB</span>
          </div>
          <MultipartFileUploader
            category={MultipartUploadCategory.staged_upload}
            showPartSizeSelector={false}
            acceptedFileTypes={FORMULA_DOCUMENT_ACCEPTED_TYPES}
            onCompleted={(result) => {
              setUploadedFile(result)
              setFormError(null)
            }}
            onAborted={() => {
              setUploadedFile(null)
            }}
          />
        </div>
      </Modal.Body>

      <Modal.Footer className="flex shrink-0 items-center justify-end gap-2 border-t border-separator px-5 py-3">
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
          <GitBranchPlus className="size-3.5" aria-hidden="true" />
          创建修订版并进入工作台
        </Button>
      </Modal.Footer>
    </>
  )
}

export function AssessmentFormulaRevisionModal({
  isOpen,
  schemeId,
  schemeName,
  sourceVersion,
  onClose,
  onCreated,
}: AssessmentFormulaRevisionModalProps) {
  return (
    <Modal.Backdrop
      isOpen={isOpen && sourceVersion !== null}
      onOpenChange={(open) => {
        if (!open) {
          onClose()
        }
      }}
    >
      <Modal.Container placement="center" className="p-4 sm:p-6">
        <Modal.Dialog className="flex max-h-[min(85dvh,840px)] w-full max-w-[600px] flex-col overflow-hidden rounded-lg p-0">
          {isOpen && sourceVersion !== null ? (
            <FormulaRevisionModalBody
              key={sourceVersion.id}
              schemeId={schemeId}
              schemeName={schemeName}
              sourceVersion={sourceVersion}
              onClose={onClose}
              onCreated={onCreated}
            />
          ) : null}
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
