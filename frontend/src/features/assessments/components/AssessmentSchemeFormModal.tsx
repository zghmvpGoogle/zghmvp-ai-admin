import { Alert, Button, Input, Modal, TextArea } from '@heroui/react'
import { FileSpreadsheet } from 'lucide-react'
import { useMemo, useState } from 'react'

import { AssessmentSchemeStatus, type AssessmentSchemeItem } from '@/api/generated/model'
import { FormField } from '@/components/common/FormField'
import { ProChip } from '@/components/common/ProChip'
import { ProSelect, type ProSelectOption } from '@/components/common/ProSelect'
import { ASSESSMENT_SCHEME_STATUS_EDIT_OPTIONS } from '@/features/assessments/constants'
import { useCreateAssessmentScheme, useUpdateAssessmentScheme } from '@/features/assessments/hooks'
import {
  extractAssessmentValidationFieldErrors,
  resolveAssessmentActionError,
  SCHEME_CODE_REGEX,
} from '@/features/assessments/utils/assessment-helpers'
import { formatNumber } from '@/lib/format'

const ALLOWED_ERROR_FIELDS = [
  'code',
  'name',
  'description',
  'department_id',
  'default_data_source_id',
  'data_source_id',
  'status',
] as const

export interface AssessmentSchemeFormModalProps {
  mode: 'create' | 'edit'
  target: AssessmentSchemeItem | null
  isOpen: boolean
  departmentOptions: readonly ProSelectOption[]
  dataSourceOptions: readonly ProSelectOption[]
  canReadDepartments: boolean
  canReadDataSources: boolean
  defaultDepartmentId?: string
  onClose: () => void
  onSaved: (item: AssessmentSchemeItem, mode: 'create' | 'edit') => void
  onVersionConflict?: () => void
}

interface FormFieldErrors {
  code?: string
  name?: string
  description?: string
  department_id?: string
  default_data_source_id?: string
}

function AssessmentSchemeFormModalContent({
  mode,
  target,
  departmentOptions,
  dataSourceOptions,
  canReadDepartments,
  canReadDataSources,
  defaultDepartmentId,
  onClose,
  onSaved,
  onVersionConflict,
}: Omit<AssessmentSchemeFormModalProps, 'isOpen'>) {
  const createMutation = useCreateAssessmentScheme()
  const updateMutation = useUpdateAssessmentScheme()

  const initialDepartmentId =
    mode === 'edit' && target ? target.department_id : (defaultDepartmentId ?? departmentOptions[0]?.value ?? '')

  const [code, setCode] = useState(() => (mode === 'edit' && target ? target.code : ''))
  const [name, setName] = useState(() => (mode === 'edit' && target ? target.name : ''))
  const [description, setDescription] = useState(() => (mode === 'edit' && target ? (target.description ?? '') : ''))
  const [departmentId, setDepartmentId] = useState<string>(initialDepartmentId)
  const [defaultDataSourceId, setDefaultDataSourceId] = useState<string>(() =>
    mode === 'edit' && target ? (target.default_data_source_id ?? '') : '',
  )
  const [status, setStatus] = useState<AssessmentSchemeStatus>(() =>
    mode === 'edit' && target ? target.status : AssessmentSchemeStatus.active,
  )
  const [fieldErrors, setFieldErrors] = useState<FormFieldErrors>({})
  const [submitError, setSubmitError] = useState<string | null>(null)
  const [isVersionConflict, setIsVersionConflict] = useState(false)

  const resolvedDepartmentOptions = useMemo<readonly ProSelectOption[]>(() => {
    if (departmentId && !departmentOptions.some((opt) => opt.value === departmentId)) {
      return [
        {
          value: departmentId,
          label: `当前部门（${departmentId.slice(0, 8)}…）`,
        },
        ...departmentOptions,
      ]
    }
    return departmentOptions
  }, [departmentId, departmentOptions])

  const resolvedDataSourceOptions = useMemo<readonly ProSelectOption[]>(() => {
    if (defaultDataSourceId && !dataSourceOptions.some((opt) => opt.value === defaultDataSourceId)) {
      return [
        ...dataSourceOptions,
        {
          value: defaultDataSourceId,
          label: `当前已绑数据源（${defaultDataSourceId.slice(0, 8)}…）`,
        },
      ]
    }
    return dataSourceOptions
  }, [dataSourceOptions, defaultDataSourceId])

  const isSubmitting = createMutation.isPending || updateMutation.isPending

  const validateBeforeSubmit = (): boolean => {
    const errors: FormFieldErrors = {}
    const cleanCode = code.trim()
    const cleanName = name.trim()
    const cleanDesc = description.trim()

    if (mode === 'create') {
      if (!cleanCode) {
        errors.code = '请输入方案编码'
      } else if (!SCHEME_CODE_REGEX.test(cleanCode)) {
        errors.code = '须以小写字母开头，仅含小写字母、数字、下划线或连字符，长度 2–32 位'
      }
    }

    if (!cleanName) {
      errors.name = '请输入方案名称'
    } else if (cleanName.length > 120) {
      errors.name = '方案名称长度不能超过 120 个字符'
    }

    if (cleanDesc.length > 500) {
      errors.description = '方案说明长度不能超过 500 个字符'
    }

    if (!departmentId.trim()) {
      errors.department_id = '请选择归属部门'
    }

    setFieldErrors(errors)
    return Object.keys(errors).length === 0
  }

  const handleSubmit = async () => {
    setSubmitError(null)
    setIsVersionConflict(false)
    if (!validateBeforeSubmit()) {
      return
    }

    try {
      if (mode === 'create') {
        const res = await createMutation.mutateAsync({
          data: {
            code: code.trim(),
            name: name.trim(),
            description: description.trim() || null,
            department_id: departmentId.trim(),
            default_data_source_id: defaultDataSourceId.trim() || null,
          },
        })
        if (res.status === 201) {
          onSaved(res.data, 'create')
        }
      } else if (target) {
        const cleanDataSourceId = defaultDataSourceId.trim()
        const shouldClearDataSource = Boolean(target.default_data_source_id) && cleanDataSourceId === ''
        const res = await updateMutation.mutateAsync({
          schemeId: target.id,
          data: {
            expected_version: target.version,
            name: name.trim(),
            description: description.trim(),
            department_id: departmentId.trim(),
            ...(shouldClearDataSource
              ? { clear_default_data_source: true }
              : cleanDataSourceId
                ? { default_data_source_id: cleanDataSourceId }
                : {}),
            status,
          },
        })
        if (res.status === 200) {
          onSaved(res.data, 'edit')
        }
      }
    } catch (error) {
      const fieldMap = extractAssessmentValidationFieldErrors(error, ALLOWED_ERROR_FIELDS)
      if (Object.keys(fieldMap).length > 0) {
        const normalized: FormFieldErrors = {
          ...(fieldMap.code ? { code: fieldMap.code } : {}),
          ...(fieldMap.name ? { name: fieldMap.name } : {}),
          ...(fieldMap.description ? { description: fieldMap.description } : {}),
          ...(fieldMap.department_id ? { department_id: fieldMap.department_id } : {}),
          ...(fieldMap.default_data_source_id || fieldMap.data_source_id
            ? { default_data_source_id: fieldMap.default_data_source_id ?? fieldMap.data_source_id }
            : {}),
        }
        setFieldErrors((prev) => ({ ...prev, ...normalized }))
      }

      const resolved = resolveAssessmentActionError(error, {
        expectedVersion: mode === 'edit' && target ? target.version : undefined,
        context: 'scheme',
      })
      if (resolved) {
        setSubmitError(resolved.message)
        if (resolved.isVersionConflict) {
          setIsVersionConflict(true)
        }
        if (resolved.shouldRefresh) {
          onVersionConflict?.()
        }
      }
    }
  }

  return (
    <>
      <Modal.Header className="flex shrink-0 items-center justify-between gap-2">
        <div className="flex min-w-0 items-center gap-2.5">
          <Modal.Icon className="bg-accent-soft text-accent-soft-foreground">
            <FileSpreadsheet className="size-5" aria-hidden="true" />
          </Modal.Icon>
          <Modal.Heading>{mode === 'create' ? '新建考核方案' : '编辑考核方案'}</Modal.Heading>
        </div>
        {mode === 'edit' && target ? (
          <ProChip tone="default" className="font-mono tabular-nums">
            v{formatNumber(target.version)}
          </ProChip>
        ) : null}
      </Modal.Header>

      <Modal.Body className="flex min-h-0 flex-1 flex-col gap-4 overflow-y-auto overscroll-contain">
        {submitError ? (
          <div role="alert">
            <Alert status={isVersionConflict ? 'warning' : 'danger'}>
              <Alert.Indicator />
              <Alert.Content>
                <Alert.Title>{isVersionConflict ? '检测到并发版本冲突' : '保存未能完成'}</Alert.Title>
                <Alert.Description>{submitError}</Alert.Description>
              </Alert.Content>
            </Alert>
          </div>
        ) : null}

        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          <FormField
            htmlFor="assessment-scheme-code-input"
            label="方案编码"
            required
            description={
              mode === 'create' ? '小写字母开头，可含数字、下划线或连字符，创建后不可修改' : '方案编码创建后不可修改'
            }
            error={fieldErrors.code}
          >
            <Input
              id="assessment-scheme-code-input"
              value={code}
              disabled={mode === 'edit' || isSubmitting}
              placeholder="例如：sales_monthly"
              onChange={(event) => {
                setCode(event.target.value)
                setFieldErrors((prev) => ({ ...prev, code: undefined }))
              }}
            />
          </FormField>

          <FormField htmlFor="assessment-scheme-name-input" label="方案名称" required error={fieldErrors.name}>
            <Input
              id="assessment-scheme-name-input"
              value={name}
              disabled={isSubmitting}
              placeholder="例如：销售部月度绩效考核方案"
              onChange={(event) => {
                setName(event.target.value)
                setFieldErrors((prev) => ({ ...prev, name: undefined }))
              }}
            />
          </FormField>
        </div>

        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          <FormField
            htmlFor="assessment-scheme-department-select"
            label="归属部门"
            required
            description={
              canReadDepartments
                ? '决定考核方案所属的部门域与管理数据范围'
                : '当前账号缺少部门树查看权限，仅可选择本人主部门或保留原归属部门'
            }
            error={fieldErrors.department_id}
          >
            <ProSelect
              id="assessment-scheme-department-select"
              aria-label="选择归属部门"
              searchable
              value={departmentId}
              options={resolvedDepartmentOptions}
              disabled={isSubmitting}
              isInvalid={Boolean(fieldErrors.department_id)}
              placeholder="请选择归属部门"
              onChange={(next) => {
                setDepartmentId(next)
                setFieldErrors((prev) => ({ ...prev, department_id: undefined }))
              }}
            />
          </FormField>

          <FormField
            htmlFor="assessment-scheme-datasource-select"
            label="默认数据源"
            description={
              canReadDataSources
                ? '可选，新建月度公式版本时将默认继承此只读业务数据源'
                : '当前账号缺少数据源查看权限，暂不可切换默认数据源'
            }
            error={fieldErrors.default_data_source_id}
          >
            <ProSelect
              id="assessment-scheme-datasource-select"
              aria-label="选择默认数据源"
              searchable
              value={defaultDataSourceId}
              options={resolvedDataSourceOptions}
              disabled={isSubmitting || !canReadDataSources}
              isInvalid={Boolean(fieldErrors.default_data_source_id)}
              placeholder="不指定默认数据源"
              onChange={(next) => {
                setDefaultDataSourceId(next)
                setFieldErrors((prev) => ({ ...prev, default_data_source_id: undefined }))
              }}
            />
          </FormField>
        </div>

        {mode === 'edit' ? (
          <FormField
            htmlFor="assessment-scheme-status-select"
            label="方案状态"
            description="归档后保留历史公式与结果，不再用于新的常规月度考核"
          >
            <ProSelect
              id="assessment-scheme-status-select"
              aria-label="选择方案状态"
              value={status}
              options={ASSESSMENT_SCHEME_STATUS_EDIT_OPTIONS}
              disabled={isSubmitting}
              onChange={(next) => {
                if (next === AssessmentSchemeStatus.active || next === AssessmentSchemeStatus.archived) {
                  setStatus(next)
                }
              }}
            />
          </FormField>
        ) : null}

        <FormField
          htmlFor="assessment-scheme-description-input"
          label="方案说明"
          description="可选，最多 500 字，描述适用团队范围、指标构成与考核周期"
          error={fieldErrors.description}
        >
          <TextArea
            id="assessment-scheme-description-input"
            rows={3}
            value={description}
            disabled={isSubmitting}
            placeholder="例如：覆盖华东与华南销售团队月度销售额、回款率与客户满意度综合考核"
            onChange={(event) => {
              setDescription(event.target.value)
              setFieldErrors((prev) => ({ ...prev, description: undefined }))
            }}
          />
        </FormField>
      </Modal.Body>

      <Modal.Footer className="flex shrink-0 flex-wrap items-center justify-end gap-2">
        <Button type="button" size="sm" variant="outline" isDisabled={isSubmitting} onPress={onClose}>
          {isVersionConflict ? '关闭并查看最新' : '取消'}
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
          {mode === 'create' ? '创建方案' : '保存修改'}
        </Button>
      </Modal.Footer>
    </>
  )
}

export function AssessmentSchemeFormModal(props: AssessmentSchemeFormModalProps) {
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
        <Modal.Dialog className="flex max-h-[min(85dvh,840px)] w-full max-w-[600px] flex-col overflow-hidden rounded-lg">
          {isOpen ? <AssessmentSchemeFormModalContent key={contentKey} {...props} /> : null}
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
