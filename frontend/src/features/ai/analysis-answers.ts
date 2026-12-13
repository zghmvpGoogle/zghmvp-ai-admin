import type { UIMessage } from 'ai'
import { useRef, useState } from 'react'
import { analysisBinding } from './analysis-context'

// 协议先发送文本分片，最后才发送核验过的整条回答。断流、换端口或凭据失效时不显示旧分片。
export function useAnalysisAnswers(evidence?: string | null) {
  const request = useRef<symbol | null>(null)
  const [history, setHistory] = useState<Set<string>>(new Set())
  const token = evidence ?? null
  const [answers, setAnswers] = useState(() => ({ token, scope: Symbol(), ids: new Set<string>() }))
  // 切走再切回同一端口也算新一次选择，不能让旧请求重新生效。
  if (answers.token !== token) setAnswers({ token, scope: Symbol(), ids: new Set() })

  function complete(message: UIMessage) {
    const part = message.parts.find((item) => item.type === 'data-analysis-answer')
    if (!part || !('data' in part) || !part.data || typeof part.data !== 'object' || !('text' in part.data)) return
    const text = message.parts.map((p) => (p.type === 'text' ? p.text : '')).join('')
    if (!text || part.data.text !== text || !('node_code' in part.data)) return
    if (part.data.node_code !== null) {
      const current = analysisBinding.getState()
      const scope = request.current
      if (!token || current.evidence !== token || answers.scope !== scope) return
      if (current.context && current.context.nodeCode !== part.data.node_code) return
      setAnswers((state) => (state.scope === scope ? { ...state, ids: new Set(state.ids).add(message.id) } : state))
    } else {
      setHistory((ids) => new Set(ids).add(message.id))
    }
  }

  return {
    begin() {
      request.current = answers.scope
    },
    complete,
    restore(saved: UIMessage[]) {
      setHistory(new Set(saved.map((m) => m.id)))
      setAnswers({ token, scope: Symbol(), ids: new Set() })
    },
    visible(message: UIMessage) {
      return (
        message.role === 'user' || history.has(message.id) || (answers.token === token && answers.ids.has(message.id))
      )
    },
  }
}
