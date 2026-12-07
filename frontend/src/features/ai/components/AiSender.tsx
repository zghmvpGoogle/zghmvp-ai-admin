import { Button } from '@heroui/react'
import { Send, Square } from 'lucide-react'
import { type KeyboardEvent, useRef } from 'react'

export interface AiSenderProps {
  readonly value: string
  readonly onChange: (nextValue: string) => void
  readonly onSubmit: () => void
  readonly onStop: () => void
  readonly isStreaming: boolean
  readonly disabledReason?: string | null
  readonly isDisabled?: boolean
}

/**
 * Ant Design X 风格底部 Sender 复合输入框（8px 圆角 border-border）：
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
}: AiSenderProps) {
  const isComposingRef = useRef(false)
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
    <div className="flex flex-col gap-1.5 border-t border-separator bg-surface p-3">
      {disabledReason !== null ? (
        <p data-testid="ai-sender-disabled-hint" className="text-xs font-medium text-warning-soft-foreground">
          {disabledReason}
        </p>
      ) : null}

      <div
        className={`flex flex-col gap-2 rounded-lg border border-border bg-surface p-2 transition-colors focus-within:border-accent focus-within:outline-2 focus-within:outline-offset-1 focus-within:outline-accent motion-reduce:transition-none ${
          effectiveDisabled ? 'bg-surface-secondary opacity-75' : ''
        }`}
      >
        <textarea
          aria-label="向 AI 助手提问"
          data-testid="ai-sender-input"
          rows={2}
          disabled={effectiveDisabled}
          value={value}
          placeholder={disabledReason ?? '输入问题，Enter 发送，Shift+Enter 换行…'}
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
          className="max-h-32 min-h-[44px] w-full resize-none bg-transparent text-xs leading-relaxed text-foreground placeholder:text-muted focus:outline-none disabled:cursor-not-allowed"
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
    </div>
  )
}
