import { Alert, Button, CloseButton, Modal, Spinner } from '@heroui/react'
import { RefreshCw, ShieldCheck, Sparkles } from 'lucide-react'
import { useState } from 'react'
import { useStore } from 'zustand'

import type { AiRecordSummaryResponse, AiRecordSummaryTarget } from '@/api/generated/model'
import { hasPermission } from '@/components/common/Can'
import { ProChip } from '@/components/common/ProChip'
import { AiMarkdown } from '@/features/ai/components/AiMarkdown'
import { AI_PERMISSIONS, formatAiErrorMessage } from '@/features/ai/constants'
import { useRunAiRecordSummary } from '@/features/ai/hooks'
import { isGloballyHandledClientError } from '@/lib/api-client'
import { formatNumber } from '@/lib/format'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export type AiSummaryTargetProp = { readonly list_query: Record<string, unknown> } | { readonly record_id: string }

export interface AiSummaryProps {
  pageKey: 'users.employees' | 'users.employee' | 'assessments.result'
  target: AiSummaryTargetProp
  requiredPermission?: string
  label?: string
  sessionManager?: SessionManager
}

const ALLOWED_LIST_QUERY_KEYS = new Set([
  'page',
  'page_size',
  'keyword',
  'department_id',
  'include_descendants',
  'member_status',
  'role_id',
  'sort',
])

/** 仅提取受控查询参数或记录编号，绝不向服务端提交任何前端列表行数据 */
function buildStrictSummaryTarget(target: AiSummaryTargetProp): AiRecordSummaryTarget {
  if ('record_id' in target) {
    return { record_id: target.record_id }
  }
  const cleanQuery: Record<string, unknown> = {}
  for (const [key, value] of Object.entries(target.list_query)) {
    if (ALLOWED_LIST_QUERY_KEYS.has(key) && value !== undefined && value !== null && value !== '') {
      cleanQuery[key] = value
    }
  }
  return { list_query: cleanQuery }
}

export function AiSummary({
  pageKey,
  target,
  requiredPermission = 'user:employee:read',
  label = 'AI 摘要',
  sessionManager = defaultSessionManager,
}: AiSummaryProps) {
  const permissions = useStore(sessionManager.store, (state) => state.session?.permissions)
  const canUse =
    hasPermission(permissions, AI_PERMISSIONS.assistantUse) && hasPermission(permissions, requiredPermission)

  const [isOpen, setIsOpen] = useState(false)
  const [result, setResult] = useState<AiRecordSummaryResponse | null>(null)
  const [errorMessage, setErrorMessage] = useState<string | null>(null)

  const summaryMutation = useRunAiRecordSummary()

  if (!canUse) {
    return null
  }

  const runSummary = async () => {
    setErrorMessage(null)
    try {
      const resp = await summaryMutation.mutateAsync({
        data: {
          page_key: pageKey,
          target: buildStrictSummaryTarget(target),
        },
      })
      if (resp.status === 200) {
        setResult(resp.data)
      }
    } catch (err) {
      if (!isGloballyHandledClientError(err)) {
        setErrorMessage(formatAiErrorMessage(err, '生成受限摘要失败，请稍后重试'))
      }
    }
  }

  const handleOpen = () => {
    setIsOpen(true)
    setResult(null)
    void runSummary()
  }

  return (
    <>
      <Button
        type="button"
        size="sm"
        variant="outline"
        data-testid={`ai-summary-trigger-${pageKey}`}
        className="border-ai-user-border bg-ai-user text-accent-soft-foreground"
        onPress={handleOpen}
      >
        <Sparkles className="size-3.5" aria-hidden="true" />
        {label}
      </Button>

      <Modal.Backdrop
        isOpen={isOpen}
        onOpenChange={(open) => {
          setIsOpen(open)
          if (!open) {
            setErrorMessage(null)
          }
        }}
      >
        <Modal.Container placement="center">
          <Modal.Dialog data-testid={`ai-summary-dialog-${pageKey}`} className="w-full max-w-[600px] rounded-lg">
            <Modal.Header className="flex flex-row items-center justify-between gap-2 border-b border-separator pb-3">
              <div className="flex items-center gap-2">
                <span
                  aria-hidden="true"
                  className="flex size-7 shrink-0 items-center justify-center rounded-md bg-accent-soft text-accent-soft-foreground"
                >
                  <Sparkles className="size-4" />
                </span>
                <Modal.Heading className="text-base font-semibold text-foreground">{label}</Modal.Heading>
              </div>
              <ProChip tone="success">
                <span className="inline-flex items-center gap-1">
                  <ShieldCheck className="size-3" aria-hidden="true" />
                  已按字段策略与外发清单处理
                </span>
              </ProChip>
            </Modal.Header>

            <Modal.Body className="flex flex-col gap-3 py-4">
              {summaryMutation.isPending ? (
                <div className="flex min-h-32 flex-col items-center justify-center gap-2 text-xs text-muted">
                  <Spinner size="sm" />
                  <span>正在按当前权限重取可见记录并脱敏生成摘要…</span>
                </div>
              ) : errorMessage ? (
                <Alert status="danger" role="alert" data-testid={`ai-summary-error-${pageKey}`}>
                  <Alert.Indicator />
                  <Alert.Content>
                    <Alert.Title className="text-xs">{errorMessage}</Alert.Title>
                  </Alert.Content>
                  <CloseButton
                    aria-label="关闭摘要错误提示"
                    onPress={() => {
                      setErrorMessage(null)
                    }}
                  />
                </Alert>
              ) : result ? (
                <div data-testid={`ai-summary-content-${pageKey}`} className="flex flex-col gap-3">
                  <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-separator bg-surface-secondary px-3 py-2 text-xs text-muted">
                    <span>
                      {pageKey === 'assessments.result'
                        ? '服务端已按当前用户数据范围重取数据，已剔除工号、姓名与手机号并以匿名序号代替'
                        : '服务端已按当前用户权限重取数据并剔除手机号等敏感字段'}
                    </span>
                    <span className="font-medium text-foreground tabular-nums">
                      纳入摘要：{formatNumber(result.record_count)} 条记录
                    </span>
                  </div>
                  <div className="max-h-[400px] overflow-y-auto overscroll-contain rounded-lg border border-separator bg-surface p-3.5">
                    <AiMarkdown>{result.summary_markdown}</AiMarkdown>
                  </div>
                </div>
              ) : null}
            </Modal.Body>

            <Modal.Footer className="flex justify-between gap-2 border-t border-separator pt-3">
              <Button
                type="button"
                size="sm"
                variant="outline"
                isDisabled={summaryMutation.isPending}
                onPress={() => {
                  void runSummary()
                }}
              >
                <RefreshCw className="size-3.5" aria-hidden="true" />
                重新生成
              </Button>
              <Button
                type="button"
                size="sm"
                variant="primary"
                onPress={() => {
                  setIsOpen(false)
                }}
              >
                关闭
              </Button>
            </Modal.Footer>
          </Modal.Dialog>
        </Modal.Container>
      </Modal.Backdrop>
    </>
  )
}
