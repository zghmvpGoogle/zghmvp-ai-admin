import fs from 'node:fs'
import path from 'node:path'

import * as Sentry from '@sentry/react'
import type { Breadcrumb, ErrorEvent } from '@sentry/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

vi.mock('@sentry/react', () => ({
  init: vi.fn(),
}))

import {
  _resetMonitoringForTest,
  getLastFailedRequestId,
  initFrontendMonitoring,
  MONITORING_TUNNEL_PATH,
  recordLastFailedRequestId,
  scrubSentryBreadcrumb,
  scrubSentryEvent,
} from '@/lib/monitoring'
import { REDACTED_VALUE, redactMapping, redactText, redactUrl } from '@/lib/redaction'

interface TextVectorCase {
  id: string
  input: string
  expected: string
  forbidden: string[]
}

interface UrlVectorCase {
  id: string
  input: string
  expected: string
  forbidden: string[]
}

interface MappingVectorCase {
  id: string
  input: Record<string, unknown>
  expected_redacted_keys: string[]
  forbidden: string[]
}

interface RedactionVectors {
  version: number
  text_cases: TextVectorCase[]
  url_cases: UrlVectorCase[]
  mapping_cases: MappingVectorCase[]
}

const VECTORS_PATH = path.resolve(process.cwd(), '../docs/agents/redaction-vectors.json')
const vectors = JSON.parse(fs.readFileSync(VECTORS_PATH, 'utf-8')) as RedactionVectors

describe('前端统一脱敏器与共享测试向量（A3）', () => {
  it('全部自由文本向量与后端 app/core/redaction.py 输出完全一致且零原文残留', () => {
    expect(vectors.text_cases.length).toBeGreaterThan(0)
    for (const tc of vectors.text_cases) {
      const actual = redactText(tc.input)
      expect(actual, `text_case=${tc.id}`).toBe(tc.expected)
      for (const secret of tc.forbidden) {
        expect(actual, `text_case=${tc.id} leaked ${secret}`).not.toContain(secret)
      }
    }
  })

  it('全部 URL 向量彻底剥离 userinfo、查询串与片段', () => {
    for (const uc of vectors.url_cases) {
      const actual = redactUrl(uc.input)
      expect(actual, `url_case=${uc.id}`).toBe(uc.expected)
      for (const secret of uc.forbidden) {
        expect(actual, `url_case=${uc.id} leaked ${secret}`).not.toContain(secret)
      }
    }
  })

  it('全部字典映射向量按敏感键黑名单脱敏且递归清洗嵌套 PII', () => {
    for (const mc of vectors.mapping_cases) {
      const actual = redactMapping(mc.input)
      for (const key of mc.expected_redacted_keys) {
        expect(actual[key], `mapping_case=${mc.id} key=${key}`).toBe(REDACTED_VALUE)
      }
      const serialized = JSON.stringify(actual)
      for (const secret of mc.forbidden) {
        expect(serialized, `mapping_case=${mc.id} leaked ${secret}`).not.toContain(secret)
      }
    }
  })
})

describe('前端错误监控初始化与 Sentry 事件脱敏（A3）', () => {
  afterEach(() => {
    _resetMonitoringForTest()
    vi.clearAllMocks()
  })

  it('VITE_SENTRY_DSN 为空或占位符时不初始化 Sentry', async () => {
    const initMock = vi.mocked(Sentry.init)
    expect(await initFrontendMonitoring({ dsn: '' })).toBe(false)
    expect(await initFrontendMonitoring({ dsn: 'CHANGE_ME' })).toBe(false)
    expect(initMock).not.toHaveBeenCalled()
  })

  it('提供有效 DSN 时启用同源隧道、关闭默认 PII 与 Replay 并开启 0.1 采样率', async () => {
    const initMock = vi.mocked(Sentry.init)
    const ok = await initFrontendMonitoring({
      dsn: 'https://publickey@glitchtip.local/1',
      release: 'v1.0.0',
      environment: 'production',
    })
    expect(ok).toBe(true)
    expect(initMock).toHaveBeenCalledTimes(1)
    const opts = initMock.mock.calls[0]?.[0]
    expect(opts?.tunnel).toBe(MONITORING_TUNNEL_PATH)
    expect(opts?.dataCollection).toEqual({
      userInfo: false,
      cookies: false,
      httpHeaders: false,
      httpBodies: [],
      urlQueryParams: false,
      stackFrameVariables: false,
    })
    expect(opts?.tracesSampleRate).toBe(0.1)
    expect(opts?.release).toBe('v1.0.0')
    expect(typeof opts?.beforeSend).toBe('function')
    expect(typeof opts?.beforeBreadcrumb).toBe('function')
  })

  it('beforeSend 与 beforeBreadcrumb 清除认证头、Cookie、请求体、查询串、PII 并注入最近失败请求 request_id', () => {
    recordLastFailedRequestId('req-frontend-trace-001')
    expect(getLastFailedRequestId()).toBe('req-frontend-trace-001')

    const rawEvent = {
      message: '提交失败：员工 13812345678 邮箱 zhang.ming@corp.example.com',
      request: {
        url: 'https://admin.example.com/api/v1/users?token=secret123#frag',
        query_string: 'token=secret123',
        data: '{"password":"MyPassword#2026"}',
        cookies: { refresh_token: 'rt_secret_999' },
        headers: {
          Authorization: 'Bearer eyJhbGciOiJIUzI1NiJ9.abcdef123456.sig789012345',
          Cookie: 'refresh_token=rt_secret_999',
          'X-Request-ID': 'req-frontend-trace-001',
        },
      },
      user: {
        id: 'acc-1',
        email: 'zhang.ming@corp.example.com',
        ip_address: '10.0.0.1',
      },
      exception: {
        values: [
          {
            type: 'Error',
            value: '卡号 6222 0202 0001 2345 670 身份证 11010519900307123X 密钥 sk-live-secret9876543210',
          },
        ],
      },
      breadcrumbs: [
        {
          message: '点击按钮 13812345678',
          data: {
            url: '/api/v1/exports/download?access_token=tok_999#hash',
            body: 'secret_body_value',
            authorization: 'Bearer hidden',
          },
        },
      ],
      extra: {
        api_key: 'sk-proj-secret1234567890',
        note: '联系 138****5678',
      },
    } as unknown as ErrorEvent

    const scrubbed = scrubSentryEvent(rawEvent)
    const serialized = JSON.stringify(scrubbed)

    expect(scrubbed.request?.url).toBe('https://admin.example.com/api/v1/users')
    expect(scrubbed.request?.data).toBeUndefined()
    expect(scrubbed.request?.cookies).toBeUndefined()
    expect(scrubbed.request?.query_string).toBeUndefined()
    expect(scrubbed.request?.headers?.Authorization).toBeUndefined()
    expect(scrubbed.request?.headers?.Cookie).toBeUndefined()
    expect(scrubbed.user?.email).toBeUndefined()
    expect(scrubbed.user?.ip_address).toBeUndefined()
    expect(scrubbed.tags?.request_id).toBe('req-frontend-trace-001')

    for (const forbidden of [
      '13812345678',
      '138****5678',
      'zhang.ming@corp.example.com',
      'secret123',
      'MyPassword#2026',
      'rt_secret_999',
      'eyJhbGciOiJIUzI1NiJ9',
      '6222 0202',
      '11010519900307123X',
      'sk-live-secret9876543210',
      'sk-proj-secret1234567890',
      'tok_999',
      'secret_body_value',
      '10.0.0.1',
    ]) {
      expect(serialized).not.toContain(forbidden)
    }

    const crumb: Breadcrumb = scrubSentryBreadcrumb({
      message: '请求 13812345678',
      data: {
        url: 'https://admin.example.com/api/v1/files?token=abc#h',
        cookie: 'refresh_token=xyz',
      },
    })
    expect(crumb.message).toBe('请求 [手机号]')
    expect(crumb.data?.url).toBe('https://admin.example.com/api/v1/files')
    expect(crumb.data?.cookie).toBeUndefined()
  })
})
