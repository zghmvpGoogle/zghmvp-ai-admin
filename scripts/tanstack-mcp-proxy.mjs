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

/**
 * 创建增量 SSE（text/event-stream）解析器。
 * 支持 \r\n、\n、\r 行结束符与跨分片边界，每遇到空行立即派发完整 data 事件。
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
      if (lineBuf.length > 0) {
        processLine(lineBuf)
        lineBuf = ''
      }
      flushEvent()
    },
  }
}

/**
 * 一次性解析完整 SSE 文本，提取所有非空 data 事件。
 */
export function parseSseEvents(text) {
  const events = []
  const parser = createSseParser((event) => events.push(event))
  parser.push(text)
  parser.finish()
  return events
}

function isValidJsonRpcId(id) {
  return id === null || typeof id === 'string' || (typeof id === 'number' && Number.isFinite(id))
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
 * 校验单条消息是否符合 JSON-RPC 2.0 规范（请求、通知、成功响应或错误响应）。
 */
export function isValidJsonRpcMessage(payload) {
  if (!payload || typeof payload !== 'object' || Array.isArray(payload)) {
    return false
  }
  if (payload.jsonrpc !== '2.0') {
    return false
  }

  if (typeof payload.method === 'string' && payload.method.length > 0) {
    if (Object.hasOwn(payload, 'id') && !isValidJsonRpcId(payload.id)) {
      return false
    }
    return true
  }

  const hasResult = Object.hasOwn(payload, 'result')
  const hasError = Object.hasOwn(payload, 'error')
  if (hasResult === hasError) {
    return false
  }
  if (hasError && !isValidJsonRpcErrorObject(payload.error)) {
    return false
  }
  if (Object.hasOwn(payload, 'id') && !isValidJsonRpcId(payload.id)) {
    return false
  }
  if (hasResult && !Object.hasOwn(payload, 'id')) {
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
    Object.hasOwn(payload, 'error') &&
    (payload.id === null || payload.id === undefined) &&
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
 * 串行、支持背压与落盘回调的 stdout 写入器，避免进程退出前截断大响应。
 */
export function createStdoutLineWriter(stream = process.stdout) {
  let chain = Promise.resolve()

  const writeLine = (line) => {
    const task = chain.then(
      () =>
        new Promise((resolve, reject) => {
          if (stream.destroyed || stream.writableEnded) {
            resolve()
            return
          }
          let settled = false
          const finish = (err) => {
            if (settled) return
            settled = true
            stream.off('error', onError)
            stream.off('close', onClose)
            if (err) {
              reject(err)
            } else {
              resolve()
            }
          }
          const onError = (err) => finish(err)
          const onClose = () => finish()
          stream.once('error', onError)
          stream.once('close', onClose)
          stream.write(`${line}\n`, (err) => finish(err))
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

  async function emitPayload(payload, fallbackId, onRequestResponded) {
    if (Array.isArray(payload)) {
      let emitted = false
      for (const item of payload) {
        if (await emitPayload(item, fallbackId, onRequestResponded)) {
          emitted = true
        }
      }
      return emitted
    }

    if (!isValidJsonRpcMessage(payload)) {
      return false
    }

    if (typeof payload.result?.protocolVersion === 'string') {
      protocolVersion = payload.result.protocolVersion
    }

    const normalized = normalizeJsonRpcErrorId(payload, fallbackId)
    const isFinalResponse =
      fallbackId !== undefined &&
      (Object.hasOwn(normalized, 'result') || Object.hasOwn(normalized, 'error')) &&
      normalized.id === fallbackId

    await writeLine(JSON.stringify(normalized))
    if (isFinalResponse) {
      onRequestResponded()
    }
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
            try {
              while (true) {
                const { value, done } = await reader.read()
                if (done) {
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
          } else if (!response.ok && isNotification) {
            logError(`HTTP ${response.status} for notification`)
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
            if (!isNotification || response.ok) {
              const emitted = await emitPayload(parsed, requestId, markResponded)
              if (emitted) {
                return
              }
            } else {
              logError(`HTTP ${response.status} for notification`)
              return
            }
          }
        }

        if (!response.ok) {
          if (!isNotification && !respondedForRequest) {
            await writeLine(JSON.stringify(makeJsonRpcError(requestId, -32000, `TanStack MCP HTTP ${response.status}`)))
            markResponded()
          } else if (isNotification) {
            logError(`HTTP ${response.status} for notification`)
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
      if (!stdout.isTTY && !stdout.destroyed && !stdout.writableEnded) {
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
