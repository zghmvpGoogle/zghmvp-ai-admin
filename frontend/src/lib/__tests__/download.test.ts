import { afterEach, expect, it, vi } from 'vitest'
import { parseContentDispositionFileName, triggerBrowserBlobDownload } from '@/lib/download'

afterEach(() => {
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  vi.useRealTimers()
})

it.each([
  [null, null],
  ['attachment; filename="table.xlsx"', 'table.xlsx'],
  ["attachment; filename=table.xlsx; filename*=UTF-8''%E8%A1%A8.xlsx", '表.xlsx'],
  ["attachment; filename*=UTF-8''%ZZ.xlsx", '%ZZ.xlsx'],
])('解析后端交付的文件名 %s', (header, name) => {
  expect(parseContentDispositionFileName(header)).toBe(name)
})

it.each([true, false])('下载后移除链接并在下一轮释放一次 URL，点击异常为 %s', (failure) => {
  vi.useFakeTimers()
  const revoke = vi.fn()
  vi.stubGlobal(
    'URL',
    class extends URL {
      static override createObjectURL = () => 'blob:test'
      static override revokeObjectURL = revoke
    },
  )
  const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (this: HTMLAnchorElement) {
    expect(this.isConnected).toBe(true)
    expect(this.download).toBe('记录.xlsx')
    if (failure) throw new Error('点击失败')
  })
  const download = () => {
    triggerBrowserBlobDownload(new Blob(['1']), '记录.xlsx')
  }
  if (failure) expect(download).toThrow('点击失败')
  else download()
  expect(click).toHaveBeenCalledTimes(1)
  expect(document.querySelector('a[href="blob:test"]')).toBeNull()
  expect(revoke).not.toHaveBeenCalled()
  vi.runAllTimers()
  expect(revoke).toHaveBeenCalledExactlyOnceWith('blob:test')
})
