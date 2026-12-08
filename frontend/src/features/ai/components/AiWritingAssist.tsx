import { Alert, Button, Checkbox, CloseButton, Modal, Spinner, TextArea } from '@heroui/react'
import { FilePlus2, Replace, Sparkles } from 'lucide-react'
import { type KeyboardEvent, useRef, useState } from 'react'
import { useStore } from 'zustand'

import { type AiWritingAssistCurrent, AiWritingAssistMode, type AiWritingAssistResponse } from '@/api/generated/model'
import { hasPermission } from '@/components/common/Can'
import { RichTextView } from '@/components/common/rich-text/RichTextView'
import type { TiptapDocJSON } from '@/components/common/rich-text/types'
import { serializeEditorDocForBackend } from '@/components/common/rich-text/validation'
import { AI_PERMISSIONS, AI_WRITING_MODE_META, formatAiErrorMessage } from '@/features/ai/constants'
import { useRunAiWritingAssist } from '@/features/ai/hooks'
import { isGloballyHandledClientError } from '@/lib/api-client'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export interface AiWritingAssistApplyPayload {
  readonly content: TiptapDocJSON
  readonly titleSuggestion?: string | null
  readonly summarySuggestion?: string | null
}

export interface AiWritingAssistProps {
  formKey: string
  current: AiWritingAssistCurrent
  requiredPermission?: string
  sessionManager?: SessionManager
  onReplaceContent: (payload: AiWritingAssistApplyPayload) => void
  onInsertContent: (payload: AiWritingAssistApplyPayload) => void
}

const WRITING_MODES: readonly AiWritingAssistMode[] = [
  AiWritingAssistMode.draft,
  AiWritingAssistMode.polish,
  AiWritingAssistMode.rewrite,
  AiWritingAssistMode.summarize,
]

export function AiWritingAssist({
  formKey,
  current,
  requiredPermission = 'announcement:draft:edit',
  sessionManager = defaultSessionManager,
  onReplaceContent,
  onInsertContent,
}: AiWritingAssistProps) {
  const permissions = useStore(sessionManager.store, (state) => state.session?.permissions)
  const canUse =
    hasPermission(permissions, AI_PERMISSIONS.assistantUse) && hasPermission(permissions, requiredPermission)

  const [isOpen, setIsOpen] = useState(false)
  const [mode, setMode] = useState<AiWritingAssistMode>(AiWritingAssistMode.draft)
  const [instruction, setInstruction] = useState('')
  const [result, setResult] = useState<AiWritingAssistResponse | null>(null)
  const [applyTitle, setApplyTitle] = useState(true)
  const [applySummary, setApplySummary] = useState(true)
  const [errorMessage, setErrorMessage] = useState<string | null>(null)
  const isComposingRef = useRef(false)

  const writingMutation = useRunAiWritingAssist()

  if (!canUse) {
    return null
  }

  const openWithMode = (targetMode: AiWritingAssistMode) => {
    setMode(targetMode)
    setErrorMessage(null)
    setResult(null)
    setIsOpen(true)
  }

  const handleGenerate = async () => {
    if (writingMutation.isPending) {
      return
    }
    setErrorMessage(null)
    setResult(null)
    try {
      const resp = await writingMutation.mutateAsync({
        data: {
          form_key: formKey,
          mode,
          instruction: instruction.trim(),
          current,
        },
      })
      if (resp.status === 200) {
        setResult(resp.data)
        setApplyTitle(Boolean(resp.data.title_suggestion))
        setApplySummary(Boolean(resp.data.summary_suggestion))
      }
    } catch (err) {
      if (!isGloballyHandledClientError(err)) {
        setErrorMessage(formatAiErrorMessage(err, 'AI 写作辅助生成失败，请稍后重试'))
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

  const previewDoc = result ? serializeEditorDocForBackend(result.content) : null

  const buildPayload = (): AiWritingAssistApplyPayload | null => {
    if (!result || !previewDoc) {
      return null
    }
    return {
      content: previewDoc,
      titleSuggestion: applyTitle ? result.title_suggestion : null,
      summarySuggestion: applySummary ? result.summary_suggestion : null,
    }
  }

  return (
    <>
      <div
        data-testid="ai-writing-assist-bar"
        className="flex flex-wrap items-center gap-1.5 rounded-md border border-ai-user-border bg-ai-user px-2.5 py-1.5"
      >
        <span className="inline-flex items-center gap-1 text-xs font-medium text-accent-soft-foreground">
          <Sparkles className="size-3.5" aria-hidden="true" />
          AI 写作助手：
        </span>
        {WRITING_MODES.map((m) => (
          <Button
            key={m}
            type="button"
            size="sm"
            variant="ghost"
            data-testid={`ai-writing-mode-${m}`}
            className="h-7 px-2 text-xs text-accent-soft-foreground"
            onPress={() => {
              openWithMode(m)
            }}
          >
            {AI_WRITING_MODE_META[m].label}
          </Button>
        ))}
      </div>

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
          <Modal.Dialog data-testid="ai-writing-dialog" className="w-full max-w-[760px] rounded-lg">
            <Modal.Header className="flex flex-row items-center gap-2 border-b border-separator pb-3">
              <span
                aria-hidden="true"
                className="flex size-7 shrink-0 items-center justify-center rounded-md bg-accent-soft text-accent-soft-foreground"
              >
                <Sparkles className="size-4" />
              </span>
              <Modal.Heading className="text-base font-semibold text-foreground">
                AI 公告写作辅助 · {AI_WRITING_MODE_META[mode].label}
              </Modal.Heading>
            </Modal.Header>

            <Modal.Body className="flex flex-col gap-3 py-4">
              <div className="flex flex-wrap items-center gap-1.5">
                {WRITING_MODES.map((m) => (
                  <Button
                    key={m}
                    type="button"
                    size="sm"
                    variant={mode === m ? 'primary' : 'outline'}
                    onPress={() => {
                      setMode(m)
                    }}
                  >
                    {AI_WRITING_MODE_META[m].label}
                  </Button>
                ))}
              </div>

              <TextArea
                fullWidth
                rows={3}
                aria-label="补充写作指令"
                data-testid="ai-writing-instruction"
                value={instruction}
                maxLength={500}
                onChange={(e) => {
                  setInstruction(e.target.value)
                }}
                onCompositionStart={() => {
                  isComposingRef.current = true
                }}
                onCompositionEnd={() => {
                  isComposingRef.current = false
                }}
                onKeyDown={handleKeyDown}
                placeholder={AI_WRITING_MODE_META[mode].placeholder}
                className="resize-none text-xs leading-relaxed"
              />

              <div className="flex items-center justify-between gap-2">
                <span className="text-xs text-muted">应用到编辑器后不会自动保存或发布，请人工审阅后再保存草稿。</span>
                <Button
                  type="button"
                  size="sm"
                  variant="primary"
                  data-testid="ai-writing-generate-btn"
                  isPending={writingMutation.isPending}
                  onPress={() => {
                    void handleGenerate()
                  }}
                >
                  生成正文建议
                </Button>
              </div>

              {writingMutation.isPending ? (
                <div className="flex items-center gap-2 py-3 text-xs text-muted">
                  <Spinner size="sm" />
                  <span>正在生成符合安全白名单的富文本建议…</span>
                </div>
              ) : null}

              {errorMessage ? (
                <Alert status="danger" role="alert" data-testid="ai-writing-error">
                  <Alert.Indicator />
                  <Alert.Content>
                    <Alert.Title className="text-xs">{errorMessage}</Alert.Title>
                  </Alert.Content>
                  <CloseButton
                    aria-label="关闭写作辅助错误提示"
                    onPress={() => {
                      setErrorMessage(null)
                    }}
                  />
                </Alert>
              ) : null}

              {result && previewDoc ? (
                <div data-testid="ai-writing-preview" className="flex flex-col gap-2.5">
                  {result.title_suggestion ? (
                    <Checkbox isSelected={applyTitle} onChange={setApplyTitle} className="text-xs">
                      <Checkbox.Control>
                        <Checkbox.Indicator />
                      </Checkbox.Control>
                      <Checkbox.Content className="text-xs text-foreground">
                        同步采纳建议标题：{result.title_suggestion}
                      </Checkbox.Content>
                    </Checkbox>
                  ) : null}

                  {result.summary_suggestion ? (
                    <Checkbox isSelected={applySummary} onChange={setApplySummary} className="text-xs">
                      <Checkbox.Control>
                        <Checkbox.Indicator />
                      </Checkbox.Control>
                      <Checkbox.Content className="text-xs text-foreground">
                        同步采纳建议摘要：{result.summary_suggestion}
                      </Checkbox.Content>
                    </Checkbox>
                  ) : null}

                  <div className="flex flex-col gap-1">
                    <span className="text-xs font-medium text-muted">富文本预览（只读）</span>
                    <div className="max-h-72 overflow-y-auto overscroll-contain rounded-lg border border-separator bg-surface-secondary p-3.5">
                      <RichTextView content={previewDoc} />
                    </div>
                  </div>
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
                variant="outline"
                data-testid="ai-writing-insert-btn"
                isDisabled={previewDoc === null}
                onPress={() => {
                  const payload = buildPayload()
                  if (payload) {
                    onInsertContent(payload)
                    setIsOpen(false)
                  }
                }}
              >
                <FilePlus2 className="size-3.5" aria-hidden="true" />
                插入正文
              </Button>
              <Button
                type="button"
                size="sm"
                variant="primary"
                data-testid="ai-writing-replace-btn"
                isDisabled={previewDoc === null}
                onPress={() => {
                  const payload = buildPayload()
                  if (payload) {
                    onReplaceContent(payload)
                    setIsOpen(false)
                  }
                }}
              >
                <Replace className="size-3.5" aria-hidden="true" />
                替换正文
              </Button>
            </Modal.Footer>
          </Modal.Dialog>
        </Modal.Container>
      </Modal.Backdrop>
    </>
  )
}
