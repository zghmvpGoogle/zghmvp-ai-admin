import type { ErrorResponseDetail } from '@/api/generated/model'

const zhIntegerFormatter = new Intl.NumberFormat('zh-CN')

export function extractRetryAfterSeconds(detail: ErrorResponseDetail | undefined): number | null {
  if (!detail || typeof detail !== 'object') {
    return null
  }
  const raw = (detail as Record<string, unknown>).retry_after_seconds
  if (typeof raw === 'number' && Number.isInteger(raw) && raw > 0) {
    return raw
  }
  return null
}

export function formatRateLimitedMessage(detail: ErrorResponseDetail | undefined): string {
  const seconds = extractRetryAfterSeconds(detail)
  if (seconds === null) {
    return '登录失败次数过多，请稍后再试'
  }

  if (seconds >= 60) {
    const minutes = Math.floor(seconds / 60)
    const remainingSeconds = seconds % 60
    const formattedMinutes = zhIntegerFormatter.format(minutes)
    const formattedSeconds = zhIntegerFormatter.format(seconds)
    if (remainingSeconds === 0) {
      return `登录失败次数过多，请 ${formattedMinutes} 分钟（${formattedSeconds} 秒）后再试`
    }
    const formattedRemainder = zhIntegerFormatter.format(remainingSeconds)
    return `登录失败次数过多，请 ${formattedMinutes} 分 ${formattedRemainder} 秒后再试`
  }

  return `登录失败次数过多，请 ${zhIntegerFormatter.format(seconds)} 秒后再试`
}
