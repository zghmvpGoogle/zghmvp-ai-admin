import { Alert, Button, CloseButton, Modal } from '@heroui/react'
import { FilePlus2, Sparkles } from 'lucide-react'
import { useId, useState } from 'react'

import {
  MultipartUploadCategory,
  type AssessmentFormulaVersionItem,
  type CompleteMultipartUploadResponse,
} from '@/api/generated/model'
import { FormField } from '@/components/common/FormField'
import { MultipartFileUploader } from '@/components/common/MultipartFileUploader'
import { ProCheckbox } from '@/components/common/ProCheckbox'
import { getCurrentShanghaiMonthString, ProMonthPicker } from '@/components/common/ProDateTimePicker'
import { ProSelect, type ProSelectOption } from '@/components/common/ProSelect'
import { FORMULA_DOCUMENT_ACCEPTED_TYPES } from '@/features/assessments/constants'
import { useCreateAssessmentFormulaVersion, useTriggerAssessmentFormulaExtraction } from '@/features/assessments/hooks'
import { resolveAssessmentActionError } from '@/features/assessments/utils/assessment-helpers'

export interface AssessmentFormulaVersionCreateModalProps {
  isOpen: boolean
  schemeId: string
  schemeName: string
  defaultDataSourceId?: string | null
  dataSourceOptions: readonly ProSelectOption[]
  canReadDataSources: boolean
  onClose: () => void
  onCreated: (
    version: AssessmentFormulaVersionItem,
    options?: { triggeredTaskId?: string | null; extractWarning?: string | null },
  ) => void
}

function CreateFormulaVersionModalBody({
  schemeId,
  schemeName,
  defaultDataSourceId,
  dataSourceOptions,
  canReadDataSources,
  onClose,
  onCreated,
}: Omit<AssessmentFormulaVersionCreateModalProps, 'isOpen'>) {
  const monthFieldId = useId()
  const dsFieldId = useId()
  const autoExtractId = useId()

  const [effectiveMonth, setEffectiveMonth] = useState<string>(() => getCurrentShanghaiMonthString())
  const [dataSourceId, setDataSourceId] = useState<string>(defaultDataSourceId ?? '')
  const [uploadedFile, setUploadedFile] = useState<CompleteMultipartUploadResponse | null>(null)
  const [autoTriggerExtract, setAutoTriggerExtract] = useState<boolean>(true)
  const [formError, setFormError] = useState<string | null>(null)

  const createVersionMutation = useCreateAssessmentFormulaVersion()
  const triggerExtractMutation = useTriggerAssessmentFormulaExtraction()
  const isSubmitting = createVersionMutation.isPending || triggerExtractMutation.isPending

  const dataSourceSelectOptions: readonly ProSelectOption[] = [
    { value: '', label: '继承方案默认数据源' },
    ...dataSourceOptions.filter((option) => option.value !== ''),
  ]

  const handleSubmit = async () => {
    setFormError(null)
    if (!/^\d{4}-(0[1-9]|1[0-2])$/.test(effectiveMonth)) {
      setFormError('请选择有效的生效月份（YYYY-MM）')
      return
    }

    try {
      const createRes = await createVersionMutation.mutateAsync({
        schemeId,
        data: {
          effective_month: effectiveMonth,
          source_file_id: uploadedFile ? uploadedFile.file_id : null,
          data_source_id: dataSourceId || null,
        },
      })
      if (createRes.status !== 201) {
        setFormError('创建公式版本失败，请稍后重试')
        return
      }

      const createdVersion = createRes.data
      if (uploadedFile && autoTriggerExtract) {
        try {
          const extractRes = await triggerExtractMutation.mutateAsync({
            schemeId,
            versionId: createdVersion.id,
            data: {
              expected_row_version: createdVersion.row_version,
              data_source_id: dataSourceId || null,
            },
          })
          if (extractRes.status === 202) {
            onCreated(
              {
                ...createdVersion,
                status: extractRes.data.status,
                row_version: extractRes.data.row_version,
              },
              { triggeredTaskId: extractRes.data.task_business_op_id },
            )
            return
          }
        } catch (extractError) {
          const resolvedExtractErr = resolveAssessmentActionError(extractError, {
            expectedVersion: createdVersion.row_version,
            context: 'formula',
          })
          onCreated(createdVersion, {
            extractWarning: resolvedExtractErr?.message ?? '草稿版本已创建，但自动触发 AI 提取失败，请在工作台中重试。',
          })
          return
        }
      }

      onCreated(createdVersion)
    } catch (error) {
      const resolved = resolveAssessmentActionError(error, { context: 'formula' })
      if (resolved) {
        setFormError(resolved.message)
      }
    }
  }

  return (
    <>
      <Modal.Header className="flex shrink-0 items-center justify-between border-b border-separator px-5 py-3.5">
        <div className="flex items-center gap-2">
          <FilePlus2 className="size-4 text-accent" aria-hidden="true" />
          <Modal.Heading className="text-sm font-semibold text-foreground">新建月度公式版本</Modal.Heading>
        </div>
        <CloseButton aria-label="关闭新建公式版本弹窗" isDisabled={isSubmitting} onPress={onClose} />
      </Modal.Header>

      <Modal.Body className="flex min-h-0 flex-1 flex-col gap-4 overflow-y-auto overscroll-contain px-5 py-4">
        <p className="text-xs leading-relaxed text-muted">
          为方案「{schemeName}」创建指定生效月份的公式草稿版本；可在此直接上传考核方案文档并自动触发 AI
          提取，或创建后进入工作台再上传。
        </p>

        {formError ? (
          <div role="alert">
            <Alert status="danger">
              <Alert.Indicator />
              <Alert.Content>
                <Alert.Description>{formError}</Alert.Description>
              </Alert.Content>
            </Alert>
          </div>
        ) : null}

        <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
          <FormField htmlFor={monthFieldId} label="生效月份" required>
            <ProMonthPicker
              id={monthFieldId}
              aria-label="公式生效月份"
              value={effectiveMonth}
              disabled={isSubmitting}
              onChange={(next) => {
                setEffectiveMonth(next)
                setFormError(null)
              }}
              className="w-full"
            />
          </FormField>

          <FormField
            htmlFor={dsFieldId}
            label="关联业务数据源（选填）"
            description={
              canReadDataSources ? '用于向 AI 注入白名单表列元数据' : '无数据源查看权限时自动继承方案默认配置'
            }
          >
            <ProSelect
              id={dsFieldId}
              aria-label="关联业务数据源"
              size="md"
              value={dataSourceId}
              disabled={isSubmitting || !canReadDataSources}
              options={dataSourceSelectOptions}
              onChange={(next) => {
                setDataSourceId(next)
              }}
            />
          </FormField>
        </div>

        <div className="flex flex-col gap-2 rounded-lg border border-separator bg-surface-secondary p-3.5">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <span className="text-xs font-medium text-foreground">上传考核方案文档（选填）</span>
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

          {uploadedFile ? (
            <div className="pt-1">
              <ProCheckbox
                id={autoExtractId}
                checked={autoTriggerExtract}
                disabled={isSubmitting}
                label="创建版本后立即触发 AI 结构化提取"
                description="后台将安全解析文档并提取逐条指标定义与原文出处，工作台实时显示提取进度"
                onChange={setAutoTriggerExtract}
              />
            </div>
          ) : null}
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
          {uploadedFile && autoTriggerExtract ? (
            <>
              <Sparkles className="size-3.5" aria-hidden="true" />
              创建并触发提取
            </>
          ) : (
            '创建并进入工作台'
          )}
        </Button>
      </Modal.Footer>
    </>
  )
}

export function AssessmentFormulaVersionCreateModal({ isOpen, ...rest }: AssessmentFormulaVersionCreateModalProps) {
  return (
    <Modal.Backdrop
      isOpen={isOpen}
      onOpenChange={(open) => {
        if (!open) {
          rest.onClose()
        }
      }}
    >
      <Modal.Container placement="center" className="p-4 sm:p-6">
        <Modal.Dialog className="flex max-h-[min(85dvh,840px)] w-full max-w-[600px] flex-col overflow-hidden rounded-lg p-0">
          {isOpen ? <CreateFormulaVersionModalBody {...rest} /> : null}
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
