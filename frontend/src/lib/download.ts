export function parseContentDispositionFileName(headerValue: string | null): string | null {
  if (!headerValue) {
    return null
  }
  const utf8Match = /filename\*=UTF-8''([^;]+)/i.exec(headerValue)
  if (utf8Match?.[1]) {
    try {
      return decodeURIComponent(utf8Match[1].trim())
    } catch {
      return utf8Match[1].trim()
    }
  }
  const plainMatch = /filename="?([^";]+)"?/i.exec(headerValue)
  return plainMatch?.[1]?.trim() ?? null
}

export function triggerBrowserBlobDownload(blob: Blob, fileName: string): void {
  const anchor = document.createElement('a')
  const objectUrl = URL.createObjectURL(blob)
  try {
    anchor.href = objectUrl
    anchor.download = fileName
    anchor.rel = 'noopener noreferrer'
    anchor.style.display = 'none'
    document.body.appendChild(anchor)
    anchor.click()
  } finally {
    anchor.remove()
    setTimeout(() => {
      URL.revokeObjectURL(objectUrl)
    }, 0)
  }
}
