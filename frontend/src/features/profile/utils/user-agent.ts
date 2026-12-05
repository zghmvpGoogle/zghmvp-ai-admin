function detectBrowser(ua: string): string {
  if (/Edg\//i.test(ua) || /Edge\//i.test(ua)) {
    return 'Edge'
  }
  if (/OPR\//i.test(ua) || /Opera/i.test(ua)) {
    return 'Opera'
  }
  if (/Firefox\//i.test(ua) || /FxiOS\//i.test(ua)) {
    return 'Firefox'
  }
  if (/Chrome\//i.test(ua) || /CriOS\//i.test(ua) || /HeadlessChrome\//i.test(ua)) {
    return 'Chrome'
  }
  if (/Safari\//i.test(ua)) {
    return 'Safari'
  }
  if (/curl\//i.test(ua)) {
    return 'curl 客户端'
  }
  if (/python-httpx|httpx/i.test(ua)) {
    return 'API 客户端'
  }
  return '未知浏览器'
}

function detectOperatingSystem(ua: string): string {
  if (/iPhone|iPad|iPod/i.test(ua)) {
    return 'iOS'
  }
  if (/Android/i.test(ua)) {
    return 'Android'
  }
  if (/Windows NT/i.test(ua)) {
    return 'Windows'
  }
  if (/Mac OS X|Macintosh/i.test(ua)) {
    return 'macOS'
  }
  if (/Linux/i.test(ua)) {
    return 'Linux'
  }
  return '未知系统'
}

export function parseUserAgentSummary(userAgent: string | null | undefined): string {
  const trimmed = userAgent?.trim() ?? ''
  if (trimmed.length === 0) {
    return '未知设备'
  }
  const browser = detectBrowser(trimmed)
  const os = detectOperatingSystem(trimmed)
  if (browser === '未知浏览器' && os === '未知系统') {
    return '其他客户端'
  }
  return `${browser} · ${os}`
}
