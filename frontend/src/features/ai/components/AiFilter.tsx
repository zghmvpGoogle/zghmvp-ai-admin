import { Alert, Button, CloseButton, Input, Modal, Spinner } from '@heroui/react'
import { Check, Sparkles, Wand2 } from 'lucide-react'
import { type KeyboardEvent, useRef, useState } from 'react'
import { useStore } from 'zustand'

import type { AiListFilterResponse } from '@/api/generated/model'
import { hasPermission } from '@/components/common/Can'
import { ProChip } from '@/components/common/ProChip'
import { AI_PERMISSIONS, formatAiErrorMessage } from '@/features/ai/constants'
import { useRunAiListFilter } from '@/features/ai/hooks'
import { isGloballyHandledClientError } from '@/lib/api-client'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export interface AiFilterProps {
  pageKey: string
  currentFilter?: Record<string, unknown>
  requiredPermission?: string
  placeholder?: string
  helperText?: string
  applyLabel?: string
  sessionManager?: SessionManager
  onApply: (filter: Record<string, unknown>) => void
  formatFilterEntry?: (key: string, value: unknown) => { label: string; value: string } | null
}

const DEFAULT_FILTER_LABELS: Readonly<Record<string, string>> = {
  keyword: '关键字',
  department_id: '归属部门',
  include_descendants: '含下级部门',
  member_status: '成员状态',
  role_id: '角色',
  sort: '排序',
  scheme_id: '考核方案',
  assessment_month: '考核月份',
  min_score: '最低分',
  max_score: '最高分',
  sort_by: '排序字段',
  sort_order: '排序方向',
}

function defaultFormatEntry(key: string, value: unknown): { label: string; value: string } | null {
  if (value === null || value === undefined || value === '') {
    return null
  }
  const label = DEFAULT_FILTER_LABELS[key] ?? key
  if (typeof value === 'boolean') {
    return { label, value: value ? '是' : '否' }
  }
  if (key === 'member_status' && typeof value === 'string') {
    return { label, value: value === 'active' ? '正常' : value === 'disabled' ? '已停用' : value }
  }
  if (typeof value === 'string' || typeof value === 'number') {
    return { label, value: String(value) }
  }
  return null
}

export function AiFilter({
  pageKey,
  currentFilter = {},
  requiredPermission = 'user:employee:read',
  placeholder = '例如：查找销售一部所有在职员工',
  helperText = '用自然语言描述筛选意图，系统将在您当前可见部门与权限范围内生成筛选建议。回填后不会自动触发查询。',
  applyLabel = '回填到筛选栏',
  sessionManager = defaultSessionManager,
  onApply,
  formatFilterEntry,
}: AiFilterProps) {
  const permissions = useStore(sessionManager.store, (state) => state.session?.permissions)
  const canUse =
    hasPermission(permissions, AI_PERMISSIONS.assistantUse) && hasPermission(permissions, requiredPermission)

  const [isOpen, setIsOpen] = useState(false)
  const [queryText, setQueryText] = useState('')
  const [result, setResult] = useState<AiListFilterResponse | null>(null)
  const [errorMessage, setErrorMessage] = useState<string | null>(null)
  const isComposingRef = useRef(false)

  const listFilterMutation = useRunAiListFilter()

  if (!canUse) {
    return null
  }

  const handleGenerate = async () => {
    const trimmed = queryText.trim()
    if (!trimmed || listFilterMutation.isPending) {
      return
    }
    setErrorMessage(null)
    setResult(null)
    try {
      const resp = await listFilterMutation.mutateAsync({
        data: {
          page_key: pageKey,
          query: trimmed,
          current_filter: currentFilter,
        },
      })
      if (resp.status === 200) {
        setResult(resp.data)
      }
    } catch (err) {
      if (!isGloballyHandledClientError(err)) {
        setErrorMessage(formatAiErrorMessage(err, 'AI 生成筛选条件失败，请稍后重试'))
      }
    }
  }

  const handleKeyDown = (event: KeyboardEvent<HTMLInputElement>) => {
    const isIme = isComposingRef.current || event.nativeEvent.isComposing || event.key === 'Process'
    if (isIme) {
      return
    }
    if (event.key === 'Enter') {
      event.preventDefault()
      void handleGenerate()
    }
  }

  const proposedEntries = result
    ? Object.entries(result.filter)
        .map(([k, v]) => (formatFilterEntry ? formatFilterEntry(k, v) : defaultFormatEntry(k, v)))
        .filter((item): item is { label: string; value: string } => item !== null)
    : []

  return (
    <>
      <Button
        type="button"
        size="sm"
        variant="outline"
        data-testid="ai-filter-trigger"
        className="border-ai-user-border bg-ai-user text-accent-soft-foreground"
        onPress={() => {
          setErrorMessage(null)
          setIsOpen(true)
        }}
      >
        <Sparkles className="size-3.5" aria-hidden="true" />
        AI 筛选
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
          <Modal.Dialog data-testid="ai-filter-dialog" className="w-full max-w-[600px] rounded-lg">
            <Modal.Header className="flex flex-row items-center gap-2 border-b border-separator pb-3">
              <span
                aria-hidden="true"
                className="flex size-7 shrink-0 items-center justify-center rounded-md bg-accent-soft text-accent-soft-foreground"
              >
                <Wand2 className="size-4" />
              </span>
              <Modal.Heading className="text-base font-semibold text-foreground">AI 自然语言筛选</Modal.Heading>
            </Modal.Header>

            <Modal.Body className="flex flex-col gap-3 py-4">
              <p className="text-xs text-muted">{helperText}</p>

              <div className="flex items-center gap-2">
                <Input
                  type="text"
                  aria-label="自然语言筛选条件"
                  data-testid="ai-filter-input"
                  value={queryText}
                  maxLength={500}
                  onChange={(e) => {
                    setQueryText(e.target.value)
                  }}
                  onCompositionStart={() => {
                    isComposingRef.current = true
                  }}
                  onCompositionEnd={() => {
                    isComposingRef.current = false
                  }}
                  onKeyDown={handleKeyDown}
                  placeholder={placeholder}
                  className="flex-1 text-xs"
                />
                <Button
                  type="button"
                  size="sm"
                  variant="primary"
                  data-testid="ai-filter-generate-btn"
                  isDisabled={queryText.trim().length === 0}
                  isPending={listFilterMutation.isPending}
                  onPress={() => {
                    void handleGenerate()
                  }}
                >
                  生成条件
                </Button>
              </div>

              {listFilterMutation.isPending ? (
                <div className="flex items-center gap-2 py-3 text-xs text-muted">
                  <Spinner size="sm" />
                  <span>正在解析筛选意图并校验可见数据范围…</span>
                </div>
              ) : null}

              {errorMessage ? (
                <Alert status="danger" role="alert" data-testid="ai-filter-error">
                  <Alert.Indicator />
                  <Alert.Content>
                    <Alert.Title className="text-xs">{errorMessage}</Alert.Title>
                  </Alert.Content>
                  <CloseButton
                    aria-label="关闭筛选错误提示"
                    onPress={() => {
                      setErrorMessage(null)
                    }}
                  />
                </Alert>
              ) : null}

              {result ? (
                <div
                  data-testid="ai-filter-result"
                  className="flex flex-col gap-2.5 rounded-lg border border-separator bg-surface-secondary p-3"
                >
                  <div className="text-xs leading-relaxed text-foreground">
                    <span className="font-semibold">解析说明：</span>
                    {result.explanation}
                  </div>

                  <div className="flex flex-wrap gap-1.5">
                    {proposedEntries.length === 0 ? (
                      <span className="text-xs text-muted">未生成新的筛选条件</span>
                    ) : (
                      proposedEntries.map((entry) => (
                        <ProChip key={`${entry.label}:${entry.value}`} tone="accent">
                          {entry.label}：{entry.value}
                        </ProChip>
                      ))
                    )}
                  </div>

                  {result.unresolved && result.unresolved.length > 0 ? (
                    <Alert status="warning" data-testid="ai-filter-unresolved">
                      <Alert.Indicator />
                      <Alert.Content>
                        <Alert.Title className="text-xs">以下条件未能识别或超出可见范围</Alert.Title>
                        <ul className="mt-1 list-disc space-y-0.5 pl-4 text-xs text-muted">
                          {result.unresolved.map((item, idx) => (
                            <li key={`${String(idx)}:${item}`}>{item}</li>
                          ))}
                        </ul>
                      </Alert.Content>
                    </Alert>
                  ) : null}
                </div>
              ) : null}
            </Modal.Body>

            <Modal.Footer className="flex justify-end gap-2 border-t border-separator pt-3">
              <Button
                type="button"
                size="sm"
                variant="outline"
                onPress={() => {
                  setIsOpen(false)
                }}
              >
                取消
              </Button>
              <Button
                type="button"
                size="sm"
                variant="primary"
                data-testid="ai-filter-apply-btn"
                isDisabled={result === null}
                onPress={() => {
                  if (result) {
                    onApply(result.filter)
                    setIsOpen(false)
                  }
                }}
              >
                <Check className="size-3.5" aria-hidden="true" />
                {applyLabel}
              </Button>
            </Modal.Footer>
          </Modal.Dialog>
        </Modal.Container>
      </Modal.Backdrop>
    </>
  )
}
