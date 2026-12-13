import { useLayoutEffect } from 'react'
import { createStore } from 'zustand/vanilla'

import type { ProposalEditor } from '@/features/canvas/proposal'
import type { AssistantContext } from '@/features/canvas/assistant'

interface AnalysisBinding {
  context?: AssistantContext
  editor?: ProposalEditor
  tenant: string | null
  canvasId?: string
  evidence?: string | null
}

// 只在当前工作台挂载期间持有编辑器，草稿仅交给分析服务核验。
export const analysisBinding = createStore<AnalysisBinding>(() => ({ tenant: null }))

export function useAnalysisBinding(
  tenant: string | null,
  canvasId?: string,
  evidence?: string | null,
  editor?: ProposalEditor,
  context?: AssistantContext,
) {
  useLayoutEffect(() => {
    const ttl = context?.started ? context.started + 300_000 - Date.now() : 0
    const token = canvasId && context?.approved && ttl > 0 ? evidence : null
    analysisBinding.setState({ tenant, canvasId, evidence: token, editor, context }, true)
    const timer = token
      ? window.setTimeout(() => {
          analysisBinding.setState({ evidence: null })
        }, ttl)
      : undefined
    return () => {
      window.clearTimeout(timer)
      analysisBinding.setState({ tenant: null }, true)
    }
  }, [tenant, canvasId, evidence, editor, context])
}
