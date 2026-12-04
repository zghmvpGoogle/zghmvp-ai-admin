#!/usr/bin/env node
/**
 * Antigravity（agy）使用的 TanStack 远程 MCP stdio 桥接脚本。
 *
 * 原因：Antigravity 的 .agents/mcp_config.json 不会在 headers 中展开 ${ENV_VAR}
 * （会按字面量发送 "${TANSTACK_API_KEY}"），但会向 stdio 子进程继承父环境中的
 * TANSTACK_API_KEY（由 scripts/with-agent-env.sh agy 从 .env.local 注入）。
 *
 * 本脚本零外部依赖（基于 Node 26 内置 fetch），将标准输入/输出上的换行分隔 JSON-RPC
 * 消息转发到固定的 Streamable HTTP 端点 https://tanstack.com/api/mcp。
 * 绝不向 stdout/stderr 打印 TANSTACK_API_KEY。
 */

import { realpathSync } from 'node:fs'
import { fileURLToPath } from 'node:url'

export const TANSTACK_MCP_URL = 'https://tanstack.com/api/mcp'
const DEFAULT_TIMEOUT_MS = 30_000
const BODY_CANCEL_TIMEOUT_MS = 500

/**
 * 创建增量 SSE（text/event-stream）解析器。
 * 严格遵循 WHATWG SSE 规范：支持 \r\n、\n、\r 行结束符与跨分片边界，仅在遇到空行时
 * 派发完整 data 事件；EOF 时丢弃未以空行结束的尾部残留缓冲。
 */
export function createSseParser(onEvent) {
  let lineBuf = ''
  let dataLines = []
  let ignoreLeadingLf = false

  const flushEvent = () => {
    if (dataLines.length > 0) {
      const payload = dataLines.join('\n').trim()
      dataLines = []
      if (payload.length > 0) {
        onEvent(payload)
      }
    }
  }

  const processLine = (line) => {
    if (line === '') {
      flushEvent()
      return
    }
    if (line.startsWith(':')) {
      return
    }
    if (line.startsWith('data:')) {
      const value = line.slice(5)
      dataLines.push(value.startsWith(' ') ? value.slice(1) : value)
    }
  }

  return {
    push(chunk) {
      let i = 0
      if (ignoreLeadingLf && chunk.startsWith('\n')) {
        i = 1
      }
      ignoreLeadingLf = false

      for (; i < chunk.length; i++) {
        const ch = chunk[i]
        if (ch === '\n') {
          processLine(lineBuf)
          lineBuf = ''
        } else if (ch === '\r') {
          processLine(lineBuf)
          lineBuf = ''
          if (i + 1 < chunk.length) {
            if (chunk[i + 1] === '\n') {
              i++
            }
          } else {
            ignoreLeadingLf = true
          }
        } else {
          lineBuf += ch
        }
      }
    },
    finish() {
      // 按 WHATWG SSE 规范，未以空行结束的残留缓冲属于未完成事件，EOF 时必须丢弃
      lineBuf = ''
      dataLines = []
      ignoreLeadingLf = false
    },
  }
}

/**
 * 一次性解析完整 SSE 文本，提取所有以空行结束的非空 data 事件。
 */
export function parseSseEvents(text) {
  const events = []
  const parser = createSseParser((event) => events.push(event))
  parser.push(text)
  parser.finish()
  return events
}

function isValidRequestId(id) {
  return typeof id === 'string' || (typeof id === 'number' && Number.isFinite(id))
}

function isValidResponseId(id) {
  return id === null || isValidRequestId(id)
}

function isValidJsonRpcParams(params) {
  return typeof params === 'object' && params !== null
}

function isValidJsonRpcErrorObject(error) {
  return (
    Boolean(error) &&
    typeof error === 'object' &&
    !Array.isArray(error) &&
    typeof error.code === 'number' &&
    Number.isInteger(error.code) &&
    typeof error.message === 'string'
  )
}

/**
 * 校验单条消息是否符合 JSON-RPC 2.0 规范，并严格互斥区分请求/通知与响应。
 */
export function isValidJsonRpcMessage(payload) {
  if (!payload || typeof payload !== 'object' || Array.isArray(payload)) {
    return false
  }
  if (payload.jsonrpc !== '2.0') {
    return false
  }

  const hasMethod = Object.hasOwn(payload, 'method')
  const hasResult = Object.hasOwn(payload, 'result')
  const hasError = Object.hasOwn(payload, 'error')

  if (hasMethod) {
    // 请求/通知禁止混入 result 或 error
    if (hasResult || hasError) {
      return false
    }
    if (typeof payload.method !== 'string' || payload.method.length === 0) {
      return false
    }
    if (Object.hasOwn(payload, 'params') && payload.params !== undefined && !isValidJsonRpcParams(payload.params)) {
      return false
    }
    if (Object.hasOwn(payload, 'id') && !isValidRequestId(payload.id)) {
      return false
    }
    return true
  }

  // 响应禁止含 method，必须有合法 id，且 result 与 error 严格互斥
  if (hasResult === hasError) {
    return false
  }
  if (hasError && !isValidJsonRpcErrorObject(payload.error)) {
    return false
  }
  if (!Object.hasOwn(payload, 'id') || !isValidResponseId(payload.id)) {
    return false
  }
  if (hasResult && payload.id === null) {
    return false
  }
  return true
}

function makeJsonRpcError(id, code, message) {
  return {
    jsonrpc: '2.0',
    id,
    error: { code, message },
  }
}

function normalizeJsonRpcErrorId(payload, fallbackId) {
  if (
    payload &&
    typeof payload === 'object' &&
    !Array.isArray(payload) &&
    !Object.hasOwn(payload, 'method') &&
    Object.hasOwn(payload, 'error') &&
    payload.id === null &&
    fallbackId !== undefined
  ) {
    return { ...payload, id: fallbackId }
  }
  return payload
}

function isTimeoutOrAbortError(err) {
  return Boolean(err && typeof err === 'object' && (err.name === 'TimeoutError' || err.name === 'AbortError'))
}

/**
 * 返回完全脱敏的固定错误描述，绝不透出 err.message（可能包含 Authorization 请求头值）。
 */
function safeRequestErrorMessage(err) {
  return isTimeoutOrAbortError(err)
    ? 'TanStack MCP request timed out'
    : 'TanStack MCP request failed (network or invalid header configuration)'
}

function safeStreamErrorMessage(err) {
  return isTimeoutOrAbortError(err)
    ? 'TanStack MCP response stream timed out'
    : 'TanStack MCP response stream failed'
}

/**
 * 主动取消未消费的响应体，释放连接并防止上游保持连接打开导致进程无法自然退出。
 */
async function cancelResponseBody(response, controller) {
  if (!response?.body || typeof response.body.cancel !== 'function') {
    return
  }
  let cancelTimer
  try {
    await Promise.race([
      response.body.cancel(),
      new Promise((resolve) => {
        cancelTimer = setTimeout(() => {
          controller?.abort()
          resolve()
        }, BODY_CANCEL_TIMEOUT_MS)
        cancelTimer.unref?.()
      }),
    ])
  } catch {
    // 忽略取消响应体时的清理异常
  } finally {
    clearTimeout(cancelTimer)
  }
}

/**
 * 串行、支持背压与全生命周期错误监听的 stdout 写入器，防止截断大响应或 EPIPE 未捕获异常。
 */
export function createStdoutLineWriter(stream = process.stdout) {
  let chain = Promise.resolve()
  let failedError = null
  let closed = false
  let activeReject = null
  let activeResolve = null

  const onStreamError = (err) => {
    failedError = failedError ?? err ?? new Error('stdout write failed')
    const reject = activeReject
    activeReject = null
    activeResolve = null
    if (reject) {
      reject(failedError)
    }
  }

  const onStreamClose = () => {
    closed = true
    const resolve = activeResolve
    activeReject = null
    activeResolve = null
    if (resolve) {
      resolve()
    }
  }

  // 持久化监听覆盖整个流生命周期，避免写回调之后触发的 EPIPE 事件演变为 uncaughtException
  stream.on('error', onStreamError)
  stream.on('close', onStreamClose)

  const writeLine = (line) => {
    const task = chain.then(
      () =>
        new Promise((resolve, reject) => {
          if (failedError) {
            reject(failedError)
            return
          }
          if (closed || stream.destroyed || stream.writableEnded) {
            resolve()
            return
          }
          let settled = false
          const finish = (err) => {
            if (settled) return
            settled = true
            activeReject = null
            activeResolve = null
            if (err) {
              failedError = failedError ?? err
              reject(err)
            } else {
              resolve()
            }
          }
          activeReject = (err) => finish(err)
          activeResolve = () => finish()
          try {
            stream.write(`${line}\n`, (err) => finish(err))
          } catch (err) {
            finish(err)
          }
        }),
    )
    chain = task.catch(() => {})
    return task
  }

  return {
    writeLine,
    flush() {
      return chain
    },
    isFailed() {
      return failedError !== null
    },
  }
}

/**
 * 创建可测试的 stdio ↔ Streamable HTTP 桥接处理器。
 */
export function createTanStackMcpBridge({
  url = TANSTACK_MCP_URL,
  apiKey = process.env.TANSTACK_API_KEY ?? '',
  fetchImpl = globalThis.fetch,
  timeoutMs = DEFAULT_TIMEOUT_MS,
  writeLine = (line) => {
    process.stdout.write(`${line}\n`)
  },
  logError = (msg) => {
    process.stderr.write(`[tanstack-mcp-proxy] ${msg}\n`)
  },
} = {}) {
  let sessionId = null
  let protocolVersion = null

  async function emitPayload(payload, requestId, onRequestResponded) {
    if (Array.isArray(payload)) {
      let emitted = false
      for (const item of payload) {
        if (await emitPayload(item, requestId, onRequestResponded)) {
          emitted = true
        }
      }
      return emitted
    }

    if (!isValidJsonRpcMessage(payload)) {
      return false
    }

    // 服务端主动发出的请求或通知：直接转发，不视为当前请求的最终响应
    if (Object.hasOwn(payload, 'method')) {
      await writeLine(JSON.stringify(payload))
      return true
    }

    // JSON-RPC 响应：notification 不应产出响应；request 仅接受与原 requestId 严格匹配的响应
    if (requestId === undefined) {
      logError('ignored unexpected JSON-RPC response for notification')
      return false
    }

    const normalized = normalizeJsonRpcErrorId(payload, requestId)
    if (normalized.id !== requestId) {
      logError('ignored JSON-RPC response with mismatched id')
      return false
    }

    if (typeof normalized.result?.protocolVersion === 'string') {
      protocolVersion = normalized.result.protocolVersion
    }

    await writeLine(JSON.stringify(normalized))
    onRequestResponded()
    return true
  }

  async function handleLine(rawLine) {
    const trimmed = rawLine.trim()
    if (!trimmed) return

    let message
    try {
      message = JSON.parse(trimmed)
    } catch {
      await writeLine(JSON.stringify(makeJsonRpcError(null, -32700, 'Parse error')))
      return
    }

    const requestId =
      message && typeof message === 'object' && !Array.isArray(message) && Object.hasOwn(message, 'id')
        ? message.id
        : undefined
    const isNotification = requestId === undefined
    let respondedForRequest = false
    const markResponded = () => {
      respondedForRequest = true
    }

    const headers = {
      'Content-Type': 'application/json',
      Accept: 'application/json, text/event-stream',
    }
    const trimmedKey = typeof apiKey === 'string' ? apiKey.trim() : ''
    if (trimmedKey.length > 0) {
      headers.Authorization = `Bearer ${trimmedKey}`
    }
    if (sessionId) {
      headers['Mcp-Session-Id'] = sessionId
    }
    if (protocolVersion) {
      headers['MCP-Protocol-Version'] = protocolVersion
    }

    const controller = new AbortController()
    const timer = setTimeout(() => {
      controller.abort(new DOMException('Request timed out', 'TimeoutError'))
    }, timeoutMs)
    timer.unref?.()

    try {
      let response
      try {
        response = await fetchImpl(url, {
          method: 'POST',
          headers,
          body: JSON.stringify(message),
          signal: controller.signal,
        })
      } catch (err) {
        const safeMsg = safeRequestErrorMessage(err)
        if (!isNotification) {
          await writeLine(JSON.stringify(makeJsonRpcError(requestId, -32000, safeMsg)))
          markResponded()
        } else {
          logError(`notification failed: ${safeMsg}`)
        }
        return
      }

      const nextSessionId = response.headers.get('mcp-session-id')
      if (nextSessionId) {
        sessionId = nextSessionId
      }

      if (response.status === 202 || response.status === 204) {
        await cancelResponseBody(response, controller)
        return
      }

      if (isNotification && !response.ok) {
        await cancelResponseBody(response, controller)
        logError(`HTTP ${response.status} for notification`)
        return
      }

      const contentType = (response.headers.get('content-type') ?? '').toLowerCase()

      try {
        if (contentType.includes('text/event-stream')) {
          const pendingEvents = []
          const parser = createSseParser((eventData) => {
            pendingEvents.push(eventData)
          })

          const flushPendingEvents = async () => {
            while (pendingEvents.length > 0) {
              const data = pendingEvents.shift()
              let parsed
              try {
                parsed = JSON.parse(data)
              } catch {
                logError('ignored non-JSON SSE event from TanStack MCP')
                continue
              }
              const ok = await emitPayload(parsed, requestId, markResponded)
              if (!ok) {
                logError('ignored invalid JSON-RPC SSE event from TanStack MCP')
              }
            }
          }

          if (response.body && typeof response.body.getReader === 'function') {
            const reader = response.body.getReader()
            const decoder = new TextDecoder()
            let streamDone = false
            try {
              while (true) {
                const { value, done } = await reader.read()
                if (done) {
                  streamDone = true
                  const tail = decoder.decode()
                  if (tail.length > 0) {
                    parser.push(tail)
                  }
                  parser.finish()
                  await flushPendingEvents()
                  break
                }
                if (value && value.byteLength > 0) {
                  parser.push(decoder.decode(value, { stream: true }))
                  await flushPendingEvents()
                }
              }
            } finally {
              if (!streamDone) {
                await reader.cancel().catch(() => {})
              }
              reader.releaseLock()
            }
          } else {
            parser.push(await response.text())
            parser.finish()
            await flushPendingEvents()
          }

          if (!response.ok && !isNotification && !respondedForRequest) {
            await writeLine(JSON.stringify(makeJsonRpcError(requestId, -32000, `TanStack MCP HTTP ${response.status}`)))
            markResponded()
          } else if (!isNotification && !respondedForRequest) {
            await writeLine(
              JSON.stringify(
                makeJsonRpcError(requestId, -32000, 'TanStack MCP response stream ended without a response'),
              ),
            )
            markResponded()
          }
          return
        }

        const bodyText = await response.text()
        if (bodyText.trim().length > 0) {
          let parsed
          try {
            parsed = JSON.parse(bodyText)
          } catch {
            parsed = undefined
          }

          if (parsed !== undefined) {
            await emitPayload(parsed, requestId, markResponded)
            if (isNotification || respondedForRequest) {
              return
            }
          }
        }

        if (!response.ok) {
          if (!isNotification && !respondedForRequest) {
            await writeLine(JSON.stringify(makeJsonRpcError(requestId, -32000, `TanStack MCP HTTP ${response.status}`)))
            markResponded()
          }
        } else if (!isNotification && !respondedForRequest) {
          await writeLine(
            JSON.stringify(makeJsonRpcError(requestId, -32000, 'TanStack MCP returned an invalid JSON-RPC response')),
          )
          markResponded()
        }
      } catch (err) {
        const safeMsg = safeStreamErrorMessage(err)
        if (!isNotification && !respondedForRequest) {
          await writeLine(JSON.stringify(makeJsonRpcError(requestId, -32000, safeMsg)))
          markResponded()
        } else {
          logError(safeMsg)
        }
      }
    } finally {
      clearTimeout(timer)
    }
  }

  return { handleLine }
}

/**
 * 启动 stdio 桥接主循环；stdin EOF 后等待所有在途请求与 stdout 缓冲排空后自然退出。
 */
export function runStdioBridge({
  url = TANSTACK_MCP_URL,
  apiKey = process.env.TANSTACK_API_KEY ?? '',
  fetchImpl = globalThis.fetch,
  timeoutMs = DEFAULT_TIMEOUT_MS,
  stdin = process.stdin,
  stdout = process.stdout,
  stderr = process.stderr,
} = {}) {
  const writer = createStdoutLineWriter(stdout)
  const bridge = createTanStackMcpBridge({
    url,
    apiKey,
    fetchImpl,
    timeoutMs,
    writeLine: writer.writeLine,
    logError: (msg) => {
      stderr.write(`[tanstack-mcp-proxy] ${msg}\n`)
    },
  })
  const pending = new Set()
  let buffer = ''
  let ended = false

  const maybeFinish = () => {
    if (!ended || pending.size > 0) return
    void writer.flush().finally(() => {
      if (!writer.isFailed() && !stdout.isTTY && !stdout.destroyed && !stdout.writableEnded) {
        stdout.end()
      }
    })
  }

  const enqueueLine = (line) => {
    const task = bridge
      .handleLine(line)
      .catch(() => {
        stderr.write('[tanstack-mcp-proxy] Unexpected bridge error\n')
      })
      .finally(() => {
        pending.delete(task)
        maybeFinish()
      })
    pending.add(task)
  }

  stdin.setEncoding('utf8')
  stdin.on('data', (chunk) => {
    buffer += chunk
    const lines = buffer.split(/\r?\n/)
    buffer = lines.pop() ?? ''
    for (const line of lines) {
      enqueueLine(line)
    }
  })

  stdin.on('end', () => {
    if (buffer.trim().length > 0) {
      enqueueLine(buffer)
      buffer = ''
    }
    ended = true
    maybeFinish()
  })
}

function isMainModule() {
  if (!process.argv[1]) return false
  try {
    return realpathSync(process.argv[1]) === realpathSync(fileURLToPath(import.meta.url))
  } catch {
    return false
  }
}

if (isMainModule()) {
  runStdioBridge()
}
