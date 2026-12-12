import { useLayoutEffect } from 'react'
import { createStore } from 'zustand/vanilla'

interface AnalysisBinding {
  tenant: string | null
  canvasId?: string
  evidence?: string | null
}

// 只在当前工作台内传递画布编号和短时凭据，不把定义、结果行或字段名带入助手。
export const analysisBinding = createStore<AnalysisBinding>(() => ({ tenant: null }))

export function useAnalysisBinding(tenant: string | null, canvasId?: string, evidence?: string | null) {
  useLayoutEffect(() => {
    analysisBinding.setState({ tenant, canvasId, evidence }, true)
    return () => {
      analysisBinding.setState({ tenant: null }, true)
    }
  }, [tenant, canvasId, evidence])
}
