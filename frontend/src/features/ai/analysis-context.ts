import { useEffect, useLayoutEffect } from 'react'
import { createStore } from 'zustand/vanilla'

import type { ProposalEditor } from '@/features/canvas/proposal'
import type { AssistantContext } from '@/features/canvas/assistant'

export interface AnalysisLineageContext {
  currentPlanDigest?: string | null
  savedCanvasVersion?: number | null
  isDraftDirty?: boolean
  canvasNodeIds?: ReadonlySet<string>
  onOpenModelAccessRecords?: (opts?: { conversationId?: string }) => void
}

interface AnalysisBinding {
  context?: AssistantContext
  editor?: ProposalEditor
  locateNode?: (nodeId: string) => void
  toggleAiTab?: () => void
  aiPanelOpen?: boolean
  tenant: string | null
  canvasId?: string
  evidence?: string | null
  currentPlanDigest?: string | null
  savedCanvasVersion?: number | null
  isDraftDirty?: boolean
  canvasNodeIds?: ReadonlySet<string>
  onOpenModelAccessRecords?: (opts?: { conversationId?: string }) => void
}

// 只在当前工作台挂载期间持有编辑器，草稿仅交给分析服务核验。
export const analysisBinding = createStore<AnalysisBinding>(() => ({ tenant: null }))

export function useAnalysisBinding(
  tenant: string | null,
  canvasId?: string,
  evidence?: string | null,
  editor?: ProposalEditor,
  context?: AssistantContext,
  locateNode?: (nodeId: string) => void,
  aiControls?: { open: boolean; toggle: () => void },
  lineageContext?: AnalysisLineageContext,
) {
  const started = context?.started
  const approved = Boolean(context?.approved || context?.rowEvidenceApproved)
  const aiPanelOpen = aiControls?.open
  const toggleAiTab = aiControls?.toggle
  const currentPlanDigest = lineageContext?.currentPlanDigest
  const savedCanvasVersion = lineageContext?.savedCanvasVersion
  const isDraftDirty = lineageContext?.isDraftDirty
  const canvasNodeIds = lineageContext?.canvasNodeIds
  const onOpenModelAccessRecords = lineageContext?.onOpenModelAccessRecords

  useLayoutEffect(() => {
    const ttl = started ? started + 300_000 - Date.now() : 0
    const token = canvasId && approved && ttl > 0 ? evidence : null
    analysisBinding.setState(
      {
        tenant,
        canvasId,
        evidence: token,
        editor,
        context,
        locateNode,
        aiPanelOpen,
        toggleAiTab,
        currentPlanDigest,
        savedCanvasVersion,
        isDraftDirty,
        canvasNodeIds,
        onOpenModelAccessRecords,
      },
      true,
    )
  }, [
    tenant,
    canvasId,
    evidence,
    editor,
    context,
    locateNode,
    aiPanelOpen,
    toggleAiTab,
    started,
    approved,
    currentPlanDigest,
    savedCanvasVersion,
    isDraftDirty,
    canvasNodeIds,
    onOpenModelAccessRecords,
  ])

  useEffect(() => {
    if (!canvasId || !approved || !evidence || !started) return
    const ttl = started + 300_000 - Date.now()
    if (ttl <= 0) {
      analysisBinding.setState({ evidence: null })
      return
    }
    const timer = window.setTimeout(() => {
      analysisBinding.setState({ evidence: null })
    }, ttl)
    return () => {
      window.clearTimeout(timer)
    }
  }, [canvasId, approved, started, evidence])

  useLayoutEffect(
    () => () => {
      analysisBinding.setState({ tenant: null }, true)
    },
    [],
  )
}
