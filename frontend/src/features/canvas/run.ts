import { useEffect, useRef, useState } from 'react'
import type { AnalysisResult, NodeStatus, Plan } from '@/api/generated/model'
import { cancelAnalysisRun, getAnalysisRun } from '@/api/generated/react-query/analysis/analysis'
import { GetAnalysisRun200Response } from '@/api/generated/zod/analysis/analysis.zod'
import { ApiError } from '@/lib/api-client'
import { sessionStore } from '@/stores/session-store'
import { ancestors } from './model'

export const stateLabels = {
  queued: '等待中',
  running: '运行中',
  succeeded: '已完成',
  failed: '失败',
  cancelled: '已取消',
  skipped: '已跳过',
}

interface Flight {
  id: string
  session: number
  finished: boolean
  timer?: number
}

// 浏览器只提交一次运算。轮询只读状态，结果随原请求返回，取消后不再应用迟到的结果。
export function useCanvasRun(plan: Plan) {
  const active = useRef<Flight | null>(null)
  const last = useRef<Flight | null>(null)
  const [progress, setProgress] = useState<{ plan: Plan; nodes: NodeStatus[] }>()
  const [running, setRunning] = useState(false)
  const [warning, setWarning] = useState('')
  useEffect(
    () => () => {
      window.clearTimeout(active.current?.timer)
      active.current = null
      last.current = null
    },
    [],
  )

  async function start(snapshot: Plan, target: string | undefined, request: (id: string) => Promise<AnalysisResult>) {
    const flight: Flight = { id: crypto.randomUUID(), session: sessionStore.getState().sessionVersion, finished: false }
    const scope = target ? ancestors(snapshot, target) : snapshot.nodes
    active.current = flight
    last.current = flight
    setRunning(true)
    setWarning('')
    setProgress({ plan: snapshot, nodes: scope.map((n) => ({ node_id: n.id, state: 'queued', duration_ms: 0 })) })
    const current = () => active.current === flight && flight.session === sessionStore.getState().sessionVersion
    async function poll() {
      if (!current()) return
      try {
        const response = await getAnalysisRun(flight.id)
        if (!current()) return
        if (response.status !== 200 || response.data.run_id !== flight.id) throw new Error('运行状态无效')
        if (response.data.nodes.length) setProgress({ plan: snapshot, nodes: response.data.nodes })
        if (!['running', 'queued'].includes(response.data.state)) return
      } catch (error) {
        if (!current()) return
        // 执行请求可能仍在登记运行编号。
        if (!(error instanceof ApiError && error.code === 'NOT_FOUND')) {
          setWarning('无法读取节点状态，请等待运行结果。')
          return
        }
      }
      flight.timer = window.setTimeout(() => void poll(), 200)
    }
    flight.timer = window.setTimeout(() => void poll(), 120)
    try {
      const result = await request(flight.id)
      if (!current()) return
      if (result.status?.run_id !== flight.id) throw new Error('运行编号不一致')
      setProgress({ plan: snapshot, nodes: result.status.nodes })
      return result
    } catch (error) {
      if (last.current !== flight || flight.session !== sessionStore.getState().sessionVersion) return
      const parsed = GetAnalysisRun200Response.safeParse(error instanceof ApiError && error.detail?.status)
      setProgress(
        parsed.success && parsed.data.run_id === flight.id ? { plan: snapshot, nodes: parsed.data.nodes } : undefined,
      )
      if (current()) throw error
    } finally {
      flight.finished = true
      window.clearTimeout(flight.timer)
      if (current()) {
        active.current = null
        setRunning(false)
        setWarning('')
      }
    }
  }

  async function cancel() {
    const flight = active.current
    if (!flight) return
    active.current = null
    window.clearTimeout(flight.timer)
    setRunning(false)
    setProgress(undefined)
    setWarning('')
    while (!flight.finished && flight.session === sessionStore.getState().sessionVersion) {
      try {
        await cancelAnalysisRun(flight.id)
        return
      } catch (error) {
        if (!(error instanceof ApiError && error.code === 'NOT_FOUND')) {
          if (last.current === flight) setWarning('取消请求未送达，分析可能仍在运行。')
          return
        }
        await new Promise((resolve) => window.setTimeout(resolve, 100))
      }
    }
  }
  return { start, running, cancel, warning, nodes: progress?.plan === plan ? progress.nodes : [] }
}
