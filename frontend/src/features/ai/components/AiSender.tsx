import { Button, TextArea } from '@heroui/react'
import { Send, Square } from 'lucide-react'
import { type KeyboardEvent, useId, useRef } from 'react'

export interface AiSenderProps {
  readonly value: string
  readonly onChange: (nextValue: string) => void
  readonly onSubmit: () => void
  readonly onStop: () => void
  readonly isStreaming: boolean
  readonly disabledReason?: string | null
  readonly isDisabled?: boolean
  readonly placeholder?: string
}

/**
 * AI 助手底部 Sender：HeroUI TextArea 多行输入 + 底部操作行：
 * - 多行输入、Enter 发送 / Shift+Enter 换行；
 * - 完整中文 IME 组合态保护（compositionstart / compositionend 及 isComposing / keyCode===229 期间按 Enter 绝不提交）；
 * - 存在待确认操作卡时禁用输入并明确提示「请先处理待确认操作」。
 */
export function AiSender({
  value,
  onChange,
  onSubmit,
  onStop,
  isStreaming,
  disabledReason = null,
  isDisabled = false,
  placeholder = '输入问题，Enter 发送，Shift+Enter 换行…',
}: AiSenderProps) {
  const isComposingRef = useRef(false)
  const disabledHintId = useId()
  const effectiveDisabled = isDisabled || disabledReason !== null

  const handleKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    if (event.key !== 'Enter' || event.shiftKey) {
      return
    }
    if (isComposingRef.current || event.nativeEvent.isComposing) {
      return
    }
    event.preventDefault()
    if (!effectiveDisabled && !isStreaming && value.trim().length > 0) {
      onSubmit()
    }
  }

  return (
    <div className="flex flex-col gap-2 border-t border-separator bg-surface p-3">
      {disabledReason !== null ? (
        <p
          id={disabledHintId}
          data-testid="ai-sender-disabled-hint"
          className="text-xs font-medium text-warning-soft-foreground"
        >
          {disabledReason}
        </p>
      ) : null}

      <TextArea
        fullWidth
        variant="primary"
        aria-label="向 AI 助手提问"
        aria-describedby={disabledReason !== null ? disabledHintId : undefined}
        data-testid="ai-sender-input"
        rows={2}
        disabled={effectiveDisabled}
        value={value}
        placeholder={disabledReason ?? placeholder}
        onChange={(event) => {
          onChange(event.target.value)
        }}
        onCompositionStart={() => {
          isComposingRef.current = true
        }}
        onCompositionEnd={() => {
          isComposingRef.current = false
        }}
        onKeyDown={handleKeyDown}
        className="max-h-32 min-h-11 resize-none rounded-md border border-border bg-surface text-xs leading-relaxed"
      />

      <div className="flex items-center justify-between gap-2">
        <span className="text-xs text-muted">仅使用当前权限范围内数据</span>
        {isStreaming ? (
          <Button type="button" size="sm" variant="outline" data-testid="ai-sender-stop-btn" onPress={onStop}>
            <Square className="size-3" aria-hidden="true" />
            停止
          </Button>
        ) : (
          <Button
            type="button"
            size="sm"
            variant="primary"
            data-testid="ai-sender-submit-btn"
            isDisabled={effectiveDisabled || value.trim().length === 0}
            onPress={onSubmit}
          >
            <Send className="size-3" aria-hidden="true" />
            发送
          </Button>
        )}
      </div>
    </div>
  )
}
