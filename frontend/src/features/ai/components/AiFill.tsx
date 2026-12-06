import { Alert, Button, CloseButton, Modal, Spinner } from '@heroui/react'
import { Check, Sparkles, Wand2 } from 'lucide-react'
import { type KeyboardEvent, useRef, useState } from 'react'
import { useStore } from 'zustand'

import type { AiFormFillResponse } from '@/api/generated/model'
import { hasPermission } from '@/components/common'
import { AI_PERMISSIONS, formatAiErrorMessage } from '@/features/ai/constants'
import { useRunAiFormFill } from '@/features/ai/hooks'
import { isStaleSessionResponseError } from '@/lib/api-client'
import { EMPTY_DISPLAY } from '@/lib/format'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export interface AiFillProps {
  formKey: string
  currentValues: Record<string, unknown>
  requiredPermission?: string
  sessionManager?: SessionManager
  onFill: (values: Record<string, unknown>) => void
  formatField?: (key: string, value: unknown) => { label: string; value: string } | null
}

/** 禁止由 AI 填写或覆盖的高危字段（前端双重防御，服务端已拦截） */
const FORBIDDEN_FILL_KEYS = new Set(['enforced', 'min_read_seconds', 'collaborators'])

const DEFAULT_FIELD_LABELS: Readonly<Record<string, string>> = {
  title: '公告标题',
  summary: '公告摘要',
  level: '提醒级别',
  targets: '发送目标',
  scheduled_at: '定时发布时间',
  expires_at: '到期时间',
  pinned: '是否置顶',
}

const LEVEL_LABELS: Readonly<Record<string, string>> = {
  normal: '普通通知',
  important: '重要公告',
  urgent: '紧急通知',
  banner: '顶部横幅',
}

function sanitizeAiFillValues(raw: Record<string, unknown>): Record<string, unknown> {
  const sanitized: Record<string, unknown> = {}
  for (const [key, value] of Object.entries(raw)) {
    if (FORBIDDEN_FILL_KEYS.has(key)) {
      continue
    }
    if (key === 'targets' && typeof value === 'object' && value !== null) {
      const targetRecord = value as Record<string, unknown>
      sanitized.targets = {
        all: Boolean(targetRecord.all),
        departments: Array.isArray(targetRecord.departments) ? targetRecord.departments : [],
        roles: Array.isArray(targetRecord.roles) ? targetRecord.roles : [],
        groups: Array.isArray(targetRecord.groups) ? targetRecord.groups : [],
      }
      continue
    }
    sanitized[key] = value
  }
  return sanitized
}

function defaultFormatFieldValue(key: string, value: unknown): { label: string; value: string } {
  const label = DEFAULT_FIELD_LABELS[key] ?? key
  if (value === null || value === undefined || value === '') {
    return { label, value: EMPTY_DISPLAY }
  }
  if (typeof value === 'boolean') {
    return { label, value: value ? '是' : '否' }
  }
  if (key === 'level' && typeof value === 'string') {
    return { label, value: LEVEL_LABELS[value] ?? value }
  }
  if (key === 'targets' && typeof value === 'object') {
    const rec = value as Record<string, unknown>
    if (rec.all) {
      return { label, value: '全租户有效成员' }
    }
    const parts: string[] = []
    if (Array.isArray(rec.departments) && rec.departments.length > 0) {
      parts.push(`部门 ${String(rec.departments.length)} 个`)
    }
    if (Array.isArray(rec.roles) && rec.roles.length > 0) {
      parts.push(`角色 ${String(rec.roles.length)} 个`)
    }
    if (Array.isArray(rec.groups) && rec.groups.length > 0) {
      parts.push(`用户组 ${String(rec.groups.length)} 个`)
    }
    return { label, value: parts.length > 0 ? parts.join('、') : EMPTY_DISPLAY }
  }
  if (typeof value === 'string' || typeof value === 'number') {
    return { label, value: String(value) }
  }
  return { label, value: EMPTY_DISPLAY }
}

export function AiFill({
  formKey,
  currentValues,
  requiredPermission = 'announcement:draft:edit',
  sessionManager = defaultSessionManager,
  onFill,
  formatField,
}: AiFillProps) {
  const permissions = useStore(sessionManager.store, (state) => state.session?.permissions)
  const canUse =
    hasPermission(permissions, AI_PERMISSIONS.assistantUse) && hasPermission(permissions, requiredPermission)

  const [isOpen, setIsOpen] = useState(false)
  const [inputText, setInputText] = useState('')
  const [result, setResult] = useState<AiFormFillResponse | null>(null)
  const [errorMessage, setErrorMessage] = useState<string | null>(null)
  const isComposingRef = useRef(false)

  const formFillMutation = useRunAiFormFill()

  if (!canUse) {
    return null
  }

  const handleGenerate = async () => {
    const trimmed = inputText.trim()
    if (!trimmed || formFillMutation.isPending) {
      return
    }
    setErrorMessage(null)
    setResult(null)
    try {
      const resp = await formFillMutation.mutateAsync({
        data: {
          form_key: formKey,
          input: trimmed,
          current_values: sanitizeAiFillValues(currentValues),
        },
      })
      if (resp.status === 200) {
        setResult(resp.data)
      }
    } catch (err) {
      if (!isStaleSessionResponseError(err)) {
        setErrorMessage(formatAiErrorMessage(err, 'AI 预填表单失败，请稍后重试'))
      }
    }
  }

  const handleKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    const isIme = isComposingRef.current || event.nativeEvent.isComposing || event.key === 'Process'
    if (isIme) {
      return
    }
    if (event.key === 'Enter' && (event.metaKey || event.ctrlKey)) {
      event.preventDefault()
      void handleGenerate()
    }
  }

  const sanitizedValues = result ? sanitizeAiFillValues(result.values) : null
  const diffRows = sanitizedValues
    ? Object.entries(sanitizedValues).map(([key, nextVal]) => {
        const formattedNext = formatField
          ? (formatField(key, nextVal) ?? defaultFormatFieldValue(key, nextVal))
          : defaultFormatFieldValue(key, nextVal)
        const formattedPrev = formatField
          ? (formatField(key, currentValues[key]) ?? defaultFormatFieldValue(key, currentValues[key]))
          : defaultFormatFieldValue(key, currentValues[key])
        return {
          key,
          label: formattedNext.label,
          before: formattedPrev.value,
          after: formattedNext.value,
        }
      })
    : []

  return (
    <>
      <Button
        type="button"
        size="sm"
        variant="outline"
        data-testid="ai-fill-trigger"
        className="border-ai-user-border bg-ai-user text-accent-soft-foreground"
        onPress={() => {
          setErrorMessage(null)
          setIsOpen(true)
        }}
      >
        <Sparkles className="size-3.5" aria-hidden="true" />
        AI 预填表单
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
          <Modal.Dialog data-testid="ai-fill-dialog" className="rounded-lg sm:max-w-[580px]">
            <Modal.Header className="flex flex-row items-center gap-2 border-b border-separator pb-3">
              <span
                aria-hidden="true"
                className="flex size-7 shrink-0 items-center justify-center rounded-md bg-accent-soft text-accent-soft-foreground"
              >
                <Wand2 className="size-4" />
              </span>
              <Modal.Heading className="text-base font-semibold text-foreground">AI 表单智能预填</Modal.Heading>
            </Modal.Header>

            <Modal.Body className="flex flex-col gap-3 py-4">
              <p className="text-xs text-muted">
                用自然语言描述公告标题、摘要、级别、置顶及可见部门/角色/用户组。仅回填草稿表单，不会自动保存，且严禁修改强制模式、最短阅读、协作者与指定人员。
              </p>

              <div className="flex flex-col gap-2">
                <textarea
                  rows={3}
                  aria-label="自然语言填表描述"
                  data-testid="ai-fill-input"
                  value={inputText}
                  maxLength={1000}
                  onChange={(e) => {
                    setInputText(e.target.value)
                  }}
                  onCompositionStart={() => {
                    isComposingRef.current = true
                  }}
                  onCompositionEnd={() => {
                    isComposingRef.current = false
                  }}
                  onKeyDown={handleKeyDown}
                  placeholder="例如：发一条重要公告给全员，标题为「季度系统维护通知」，摘要说明本周六凌晨升级并置顶"
                  className="w-full resize-none rounded-lg border border-border bg-surface p-2.5 text-xs leading-relaxed text-foreground focus-visible:outline-2 focus-visible:outline-accent"
                />
                <div className="flex justify-end">
                  <Button
                    type="button"
                    size="sm"
                    variant="primary"
                    data-testid="ai-fill-generate-btn"
                    isDisabled={inputText.trim().length === 0}
                    isPending={formFillMutation.isPending}
                    onPress={() => {
                      void handleGenerate()
                    }}
                  >
                    生成预填建议
                  </Button>
                </div>
              </div>

              {formFillMutation.isPending ? (
                <div className="flex items-center gap-2 py-2 text-xs text-muted">
                  <Spinner size="sm" />
                  <span>正在解析表单字段并校验白名单与可见目标…</span>
                </div>
              ) : null}

              {errorMessage ? (
                <Alert status="danger" role="alert" data-testid="ai-fill-error">
                  <Alert.Indicator />
                  <Alert.Content>
                    <Alert.Title className="text-xs">{errorMessage}</Alert.Title>
                  </Alert.Content>
                  <CloseButton
                    aria-label="关闭预填错误提示"
                    onPress={() => {
                      setErrorMessage(null)
                    }}
                  />
                </Alert>
              ) : null}

              {result && sanitizedValues ? (
                <div data-testid="ai-fill-preview" className="flex flex-col gap-2.5">
                  {diffRows.length === 0 ? (
                    <p className="rounded-md border border-separator bg-surface-secondary p-3 text-xs text-muted">
                      未生成可回填的白名单字段建议。
                    </p>
                  ) : (
                    <div className="overflow-x-auto rounded-lg border border-separator">
                      <table className="w-full border-collapse text-left text-xs">
                        <thead className="bg-surface-secondary text-muted">
                          <tr className="border-b border-separator">
                            <th className="px-2.5 py-2 font-medium">字段</th>
                            <th className="px-2.5 py-2 font-medium">当前值</th>
                            <th className="px-2.5 py-2 font-medium">AI 建议值</th>
                          </tr>
                        </thead>
                        <tbody>
                          {diffRows.map((row) => (
                            <tr key={row.key} className="border-b border-separator last:border-b-0">
                              <td className="px-2.5 py-2 font-medium text-foreground">{row.label}</td>
                              <td className="px-2.5 py-2 text-muted">{row.before}</td>
                              <td className="px-2.5 py-2 font-medium text-accent-soft-foreground">{row.after}</td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  )}

                  {result.unresolved && result.unresolved.length > 0 ? (
                    <Alert status="warning" data-testid="ai-fill-unresolved">
                      <Alert.Indicator />
                      <Alert.Content>
                        <Alert.Title className="text-xs">以下内容未匹配或需人工手动配置</Alert.Title>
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
                data-testid="ai-fill-apply-btn"
                isDisabled={sanitizedValues === null || diffRows.length === 0}
                onPress={() => {
                  if (sanitizedValues) {
                    onFill(sanitizedValues)
                    setIsOpen(false)
                  }
                }}
              >
                <Check className="size-3.5" aria-hidden="true" />
                应用到表单
              </Button>
            </Modal.Footer>
          </Modal.Dialog>
        </Modal.Container>
      </Modal.Backdrop>
    </>
  )
}
