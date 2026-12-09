import { Alert, Button, Modal } from '@heroui/react'
import { AlertTriangle, Calculator, CheckCircle2, Play } from 'lucide-react'
import { useMemo, useState } from 'react'

import {
  AssessmentSchemeStatus,
  type AssessmentRunBatchDetail,
  type AssessmentRunSchemeOption,
} from '@/api/generated/model'
import { FormField } from '@/components/common/FormField'
import { ProChip } from '@/components/common/ProChip'
import { getCurrentShanghaiMonthString, ProMonthPicker } from '@/components/common/ProDateTimePicker'
import { ProSelect, type ProSelectOption } from '@/components/common/ProSelect'
import { useLaunchAssessmentRun } from '@/features/assessments/hooks'
import { resolveLaunchRunError, type ResolvedLaunchRunError } from '@/features/assessments/utils/run-helpers'
import { formatNumber } from '@/lib/format'

export interface LaunchAssessmentRunModalProps {
  isOpen: boolean
  schemeOptions: readonly AssessmentRunSchemeOption[]
  isLoadingSchemes?: boolean
  defaultSchemeId?: string
  defaultMonth?: string
  onClose: () => void
  onLaunched: (batch: AssessmentRunBatchDetail) => void
}

function LaunchAssessmentRunModalContent({
  schemeOptions,
  isLoadingSchemes = false,
  defaultSchemeId,
  defaultMonth,
  onClose,
  onLaunched,
}: Omit<LaunchAssessmentRunModalProps, 'isOpen'>) {
  const launchMutation = useLaunchAssessmentRun()

  const activeSchemes = useMemo(
    () => schemeOptions.filter((item) => item.status === AssessmentSchemeStatus.active),
    [schemeOptions],
  )

  const initialSchemeId = useMemo(() => {
    if (defaultSchemeId && schemeOptions.some((item) => item.id === defaultSchemeId)) {
      return defaultSchemeId
    }
    return activeSchemes[0]?.id ?? schemeOptions[0]?.id ?? ''
  }, [activeSchemes, defaultSchemeId, schemeOptions])

  const [schemeId, setSchemeId] = useState<string>(initialSchemeId)
  const [assessmentMonth, setAssessmentMonth] = useState<string>(() => defaultMonth ?? getCurrentShanghaiMonthString())
  const [schemeError, setSchemeError] = useState<string | null>(null)
  const [monthError, setMonthError] = useState<string | null>(null)
  const [submitError, setSubmitError] = useState<ResolvedLaunchRunError | null>(null)

  const selectOptions = useMemo<readonly ProSelectOption[]>(
    () =>
      schemeOptions.map((item) => ({
        value: item.id,
        label: item.status === AssessmentSchemeStatus.archived ? `${item.name}（已归档）` : item.name,
        description: item.code,
      })),
    [schemeOptions],
  )

  const selectedScheme = useMemo(
    () => schemeOptions.find((item) => item.id === schemeId) ?? null,
    [schemeId, schemeOptions],
  )

  const isSubmitting = launchMutation.isPending

  const handleSubmit = async () => {
    setSubmitError(null)
    setSchemeError(null)
    setMonthError(null)

    const cleanSchemeId = schemeId.trim()
    const cleanMonth = assessmentMonth.trim()
    let hasLocalError = false

    if (!cleanSchemeId) {
      setSchemeError('请选择要发起计算的考核方案')
      hasLocalError = true
    }
    if (!/^\d{4}-(0[1-9]|1[0-2])$/.test(cleanMonth)) {
      setMonthError('请选择有效的考核月份（YYYY-MM）')
      hasLocalError = true
    }
    if (hasLocalError) {
      return
    }

    try {
      const response = await launchMutation.mutateAsync({
        data: {
          scheme_id: cleanSchemeId,
          assessment_month: cleanMonth,
        },
      })
      if (response.status === 202) {
        onLaunched(response.data)
      }
    } catch (error) {
      const resolved = resolveLaunchRunError(error)
      if (resolved) {
        setSubmitError(resolved)
      }
    }
  }

  return (
    <>
      <Modal.Header className="flex shrink-0 items-center gap-2.5">
        <Modal.Icon className="bg-accent-soft text-accent-soft-foreground">
          <Calculator className="size-5" aria-hidden="true" />
        </Modal.Icon>
        <div className="min-w-0">
          <Modal.Heading>发起月度考核计算</Modal.Heading>
          <p className="text-xs text-muted">系统将异步执行只读取数、输入快照校验与向量化公式计算</p>
        </div>
      </Modal.Header>

      <Modal.Body className="flex min-h-0 flex-1 flex-col gap-4 overflow-y-auto overscroll-contain">
        {submitError ? (
          <div role="alert">
            <Alert status="danger">
              <Alert.Indicator />
              <Alert.Content>
                <Alert.Title>{submitError.title}</Alert.Title>
                <Alert.Description>{submitError.description}</Alert.Description>
              </Alert.Content>
            </Alert>
          </div>
        ) : null}

        <FormField
          htmlFor="launch-run-scheme-select"
          label="考核方案"
          required
          description="系统自动选用该考核月份生效的最新已发布公式版本，同方案同月同时仅允许运行一个批次"
          error={schemeError ?? undefined}
        >
          <ProSelect
            id="launch-run-scheme-select"
            aria-label="选择考核方案"
            searchable
            value={schemeId}
            options={selectOptions}
            disabled={isSubmitting || isLoadingSchemes}
            isInvalid={Boolean(schemeError)}
            placeholder={isLoadingSchemes ? '正在加载可用方案…' : '请选择考核方案'}
            onChange={(next) => {
              setSchemeId(next)
              setSchemeError(null)
              setSubmitError(null)
            }}
          />
        </FormField>

        <FormField
          htmlFor="launch-run-month-picker"
          label="计算考核月份"
          required
          description="用于绑定只读 SQL 中的 $effective_month 参数并匹配适用公式版本"
          error={monthError ?? undefined}
        >
          <ProMonthPicker
            id="launch-run-month-picker"
            aria-label="选择计算考核月份"
            value={assessmentMonth}
            disabled={isSubmitting}
            className="w-full"
            onChange={(next) => {
              setAssessmentMonth(next)
              setMonthError(null)
              setSubmitError(null)
            }}
          />
        </FormField>

        {selectedScheme ? (
          <div className="flex flex-col gap-2 rounded-md border border-separator bg-surface-secondary p-3">
            <div className="flex items-center justify-between gap-2">
              <span className="text-xs font-medium text-foreground">发起前配置就绪度概览</span>
              <span className="font-mono text-xs text-muted">{selectedScheme.code}</span>
            </div>
            <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
              <div className="flex items-center justify-between gap-2 rounded-md border border-separator bg-surface px-2.5 py-2">
                <span className="text-xs text-muted">取数配置</span>
                {selectedScheme.fetch_configured ? (
                  <ProChip tone="success">
                    <CheckCircle2 className="size-3" aria-hidden="true" />
                    已配置
                  </ProChip>
                ) : (
                  <ProChip tone="warning">
                    <AlertTriangle className="size-3" aria-hidden="true" />
                    未配置
                  </ProChip>
                )}
              </div>
              <div className="flex items-center justify-between gap-2 rounded-md border border-separator bg-surface px-2.5 py-2">
                <span className="text-xs text-muted">最新已发布公式</span>
                {selectedScheme.latest_published_version_no && selectedScheme.latest_published_effective_month ? (
                  <ProChip tone="success" className="tabular-nums">
                    v{formatNumber(selectedScheme.latest_published_version_no)}（
                    {selectedScheme.latest_published_effective_month}）
                  </ProChip>
                ) : (
                  <ProChip tone="warning">
                    <AlertTriangle className="size-3" aria-hidden="true" />
                    暂无发布
                  </ProChip>
                )}
              </div>
            </div>
            {selectedScheme.status === AssessmentSchemeStatus.archived ? (
              <p className="text-xs text-danger">当前所选方案已归档，如需发起计算请先在「考核方案」页面恢复启用。</p>
            ) : !selectedScheme.fetch_configured || !selectedScheme.latest_published_version_no ? (
              <p className="text-xs text-muted">如配置尚未完备，提交后系统将返回明确校验提示，不会产生无效计算批次。</p>
            ) : null}
          </div>
        ) : schemeOptions.length === 0 && !isLoadingSchemes ? (
          <Alert status="warning">
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Title>暂无可见考核方案</Alert.Title>
              <Alert.Description>
                当前账号下尚未找到已授权的考核方案，请先在「考核方案」页面创建方案或联系负责人授权。
              </Alert.Description>
            </Alert.Content>
          </Alert>
        ) : null}
      </Modal.Body>

      <Modal.Footer className="flex shrink-0 flex-wrap items-center justify-end gap-2">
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
          <Play className="size-3.5" aria-hidden="true" />
          发起计算
        </Button>
      </Modal.Footer>
    </>
  )
}

export function LaunchAssessmentRunModal(props: LaunchAssessmentRunModalProps) {
  const { isOpen, onClose, defaultSchemeId, defaultMonth } = props
  const contentKey = `${defaultSchemeId ?? 'none'}|${defaultMonth ?? 'current'}`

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
          {isOpen ? <LaunchAssessmentRunModalContent key={contentKey} {...props} /> : null}
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
