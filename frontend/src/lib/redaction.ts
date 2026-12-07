/**
 * 前端统一脱敏器：与后端 backend/app/core/redaction.py 保持完全一致的脱敏口径，
 * 并由共享测试向量 docs/agents/redaction-vectors.json 在 pytest 与 Vitest 中双向锁定。
 */

export const REDACTED_VALUE = '[已脱敏]'

export const SENSITIVE_KEY_DENYLIST: ReadonlySet<string> = new Set([
  'authorization',
  'proxy_authorization',
  'cookie',
  'cookies',
  'set_cookie',
  'password',
  'passwd',
  'password_hash',
  'initial_password',
  'current_password',
  'new_password',
  'new_password_confirm',
  'temporary_password',
  'token',
  'access_token',
  'refresh_token',
  'id_token',
  'csrf_token',
  'x_auth_token',
  'secret',
  'secret_key',
  'client_secret',
  'signing_key',
  'token_signing_key',
  'encryption_key',
  'config_encryption_key',
  'api_key',
  'apikey',
  'api_key_ciphertext',
  'x_api_key',
  'private_key',
  'dsn',
  'server_dsn',
  'sentry_dsn',
  'database_url',
  'platform_database_url',
  'migration_database_url',
  'connection_string',
  'auth',
])

const UUID_RE = /\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b/g
const URL_USERINFO_RE = /([a-zA-Z][a-zA-Z0-9+.-]*:\/\/)([^/\s@]+)@/g
const BEARER_CRED_RE = /\bBearer\s+[A-Za-z0-9._\-+/=]{8,}/gi
const COOKIE_HEADER_RE = /\b(?:Set-)?Cookie\s*[:=]\s*[^\r\n;]+/gi
const JWT_RE = /\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b/g
const PREFIXED_SECRET_RE =
  /(?<![A-Za-z0-9_-])(?:sk|pk|rk|ak|ghp|gho|ghu|ghs|glpat|xox[baprs])-[A-Za-z0-9._-]{8,}(?![A-Za-z0-9_-])/g
const KV_SECRET_RE =
  /\b(?:api[_-]?key|access[_-]?token|refresh[_-]?token|secret[_-]?key|client[_-]?secret|password|passwd|dsn)\s*[:=]\s*['"]?[A-Za-z0-9._\-+/=:@]{8,}['"]?/gi
const EMAIL_RE = /(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b/g
const ID_CARD_18_RE = /(?<!\d)[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)/g
const ID_CARD_15_RE = /(?<!\d)[1-9]\d{5}\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}(?!\d)/g
const BANK_CARD_CANDIDATE_RE = /(?<!\d)(?:\d{4}[\s-]){2,4}\d{1,4}(?!\d)|(?<!\d)\d{13,19}(?!\d)/g
const TIMESTAMP_LIKE_RE = /^\d{4}-\d{2}-\d{2}(?:[\sT]\d{2}:\d{2}(?::\d{2})?)?$/
const PHONE_MASKED_RE = /(?<!\d)1\d{2}[*＊]{4}\d{4}(?!\d)/g
const PHONE_PLAIN_RE = /(?<!\d)1[3-9]\d{9}(?!\d)/g

export function normalizeSensitiveKey(key: string): string {
  return key.trim().toLowerCase().replaceAll('-', '_')
}

export function isSensitiveKey(key: string): boolean {
  return SENSITIVE_KEY_DENYLIST.has(normalizeSensitiveKey(key))
}

export function passesLuhn(digits: string): boolean {
  if (!/^\d{13,19}$/.test(digits)) {
    return false
  }
  let total = 0
  for (let i = 0; i < digits.length; i += 1) {
    let n = digits.charCodeAt(digits.length - 1 - i) - 48
    if (i % 2 === 1) {
      n *= 2
      if (n > 9) {
        n -= 9
      }
    }
    total += n
  }
  return total % 10 === 0
}

export function redactText(text: string): string {
  if (!text) {
    return text
  }

  let result = text.replace(URL_USERINFO_RE, '$1[凭据]@')
  result = result.replace(BEARER_CRED_RE, '[凭据]')
  result = result.replace(COOKIE_HEADER_RE, '[凭据]')
  result = result.replace(JWT_RE, '[凭据]')
  result = result.replace(KV_SECRET_RE, '[凭据]')
  result = result.replace(PREFIXED_SECRET_RE, '[凭据]')

  const protectedUuids: string[] = []
  result = result.replace(UUID_RE, (match) => {
    const idx = protectedUuids.length
    protectedUuids.push(match)
    return `\u0000UUID${String(idx)}\u0000`
  })

  result = result.replace(EMAIL_RE, '[邮箱]')
  result = result.replace(ID_CARD_18_RE, '[身份证号]')
  result = result.replace(ID_CARD_15_RE, '[身份证号]')
  result = result.replace(BANK_CARD_CANDIDATE_RE, (raw) => {
    if (TIMESTAMP_LIKE_RE.test(raw)) {
      return raw
    }
    const digits = raw.replaceAll(/[\s-]/g, '')
    return passesLuhn(digits) ? '[银行卡号]' : raw
  })
  result = result.replace(PHONE_MASKED_RE, '[手机号]')
  result = result.replace(PHONE_PLAIN_RE, '[手机号]')

  for (let idx = 0; idx < protectedUuids.length; idx += 1) {
    const original = protectedUuids[idx]
    if (original !== undefined) {
      result = result.replaceAll(`\u0000UUID${String(idx)}\u0000`, original)
    }
  }
  return result
}

export function redactUrl(rawUrl: string): string {
  if (!rawUrl) {
    return rawUrl
  }

  const hasScheme = /^[a-zA-Z][a-zA-Z0-9+.-]*:\/\//.test(rawUrl)
  if (!hasScheme) {
    const withoutFragment = rawUrl.split('#', 1)[0] ?? ''
    const withoutQuery = withoutFragment.split('?', 1)[0] ?? ''
    return redactText(withoutQuery)
  }

  try {
    const parsed = new URL(rawUrl)
    const cleanPath = redactText(parsed.pathname)
    return `${parsed.protocol}//${parsed.host}${cleanPath}`
  } catch {
    const withoutFragment = rawUrl.split('#', 1)[0] ?? ''
    const withoutQuery = withoutFragment.split('?', 1)[0] ?? ''
    return redactText(withoutQuery)
  }
}

export function redactValue(value: unknown, depth = 0): unknown {
  if (depth > 16) {
    return REDACTED_VALUE
  }
  if (typeof value === 'string') {
    return redactText(value)
  }
  if (Array.isArray(value)) {
    return value.map((item) => redactValue(item, depth + 1))
  }
  if (value !== null && typeof value === 'object') {
    return redactMapping(value as Record<string, unknown>, depth + 1)
  }
  return value
}

export function redactMapping(data: Record<string, unknown>, depth = 0): Record<string, unknown> {
  const result: Record<string, unknown> = {}
  for (const [key, value] of Object.entries(data)) {
    if (isSensitiveKey(key)) {
      result[key] = REDACTED_VALUE
    } else {
      result[key] = redactValue(value, depth + 1)
    }
  }
  return result
}
