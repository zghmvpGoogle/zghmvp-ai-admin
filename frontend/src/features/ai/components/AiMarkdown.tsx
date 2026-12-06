import { Streamdown } from 'streamdown'

export interface AiMarkdownProps {
  readonly children: string
  readonly isStreaming?: boolean
  readonly className?: string
}

/**
 * AI Markdown 渲染封装：统一经 Streamdown 渲染流式与静态 Markdown（支持未闭合语法、表格与代码块），
 * 并配合全局 .ai-markdown 语义令牌样式在亮暗模式下保持一致对比度。
 */
export function AiMarkdown({ children, isStreaming = false, className }: AiMarkdownProps) {
  return (
    <div className={`ai-markdown ${className ?? ''}`.trim()}>
      <Streamdown
        mode={isStreaming ? 'streaming' : 'static'}
        isAnimating={isStreaming}
        controls={false}
        linkSafety={{ enabled: true }}
      >
        {children}
      </Streamdown>
    </div>
  )
}
