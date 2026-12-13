import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { RichTextEditor } from '@/components/common/rich-text/RichTextEditor'
import { RichTextView } from '@/components/common/rich-text/RichTextView'
import { DEFAULT_EMPTY_TIPTAP_DOC, type TiptapDocJSON } from '@/components/common/rich-text/types'
import {
  serializeEditorDocForBackend,
  stripDisallowedPastedImages,
  validateRichTextLinkHref,
  WORD_LOCAL_IMAGE_PASTE_NOTICE,
} from '@/components/common/rich-text/validation'

describe('安全富文本组件（F2）', () => {
  const createdUrls: string[] = []
  let revokeObjectUrlSpy: { mock: { calls: unknown[][] } }

  beforeEach(() => {
    createdUrls.length = 0
    vi.spyOn(URL, 'createObjectURL').mockImplementation(() => {
      const next = `blob:mock-asset-${String(createdUrls.length + 1)}`
      createdUrls.push(next)
      return next
    })
    revokeObjectUrlSpy = vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => undefined)
  })

  afterEach(() => {
    vi.restoreAllMocks()
  })

  it('校验链接协议白名单与后端 serializeEditorDocForBackend 契约', () => {
    expect(validateRichTextLinkHref('https://example.com/docs').ok).toBe(true)
    expect(validateRichTextLinkHref('http://intranet.local/a?b=1').ok).toBe(true)
    expect(validateRichTextLinkHref('mailto:ops@example.com').ok).toBe(true)

    expect(validateRichTextLinkHref('javascript:alert(1)').ok).toBe(false)
    expect(validateRichTextLinkHref('data:text/html,<script>alert(1)</script>').ok).toBe(false)
    expect(validateRichTextLinkHref('/relative/path').ok).toBe(false)
    expect(validateRichTextLinkHref('https://example.com/with space').ok).toBe(false)

    const sanitized = serializeEditorDocForBackend({
      type: 'doc',
      content: [
        {
          type: 'orderedList',
          attrs: { start: 1, type: null },
          content: [
            {
              type: 'listItem',
              content: [
                {
                  type: 'paragraph',
                  content: [
                    {
                      type: 'text',
                      text: '安全链接',
                      marks: [
                        {
                          type: 'link',
                          attrs: {
                            href: 'https://example.com',
                            target: '_blank',
                            rel: 'noopener noreferrer',
                            title: null,
                            class: null,
                          },
                        },
                      ],
                    },
                  ],
                },
              ],
            },
          ],
        },
      ],
    })

    const listNode = (sanitized.content as Array<Record<string, unknown>>)[0]
    expect(listNode?.attrs).toEqual({ start: 1 })
    const listItem = (listNode?.content as Array<Record<string, unknown>>)[0]
    const paragraph = (listItem?.content as Array<Record<string, unknown>>)[0]
    const textNode = (paragraph?.content as Array<Record<string, unknown>>)[0]
    const linkMark = (textNode?.marks as Array<Record<string, unknown>>)[0]
    expect(linkMark?.attrs).toEqual({
      href: 'https://example.com',
      target: '_blank',
      rel: 'noopener noreferrer nofollow',
      class: null,
    })
  })

  it('工具栏全中文且全部按钮带中文 aria-label，链接对话框拦截非法协议', async () => {
    const user = userEvent.setup()
    const onChange = vi.fn()

    render(
      <RichTextEditor
        value={DEFAULT_EMPTY_TIPTAP_DOC}
        onChange={onChange}
        onUploadImage={vi.fn()}
        onUploadAttachment={vi.fn()}
        fetchAsset={vi.fn()}
      />,
    )

    const toolbar = screen.getByRole('toolbar', { name: '富文本格式工具栏' })
    const buttons = toolbar.querySelectorAll('button')
    expect(buttons.length).toBeGreaterThanOrEqual(15)
    for (const btn of buttons) {
      const label = btn.getAttribute('aria-label')
      expect(label).toBeTruthy()
      expect(/[\u4e00-\u9fa5]/.test(label ?? '')).toBe(true)
    }

    // 打开链接对话框并提交 javascript: 协议
    await user.click(screen.getByRole('button', { name: '插入链接' }))
    const hrefInput = await screen.findByLabelText('链接地址')
    await user.type(hrefInput, 'javascript:alert(1)')
    await user.click(screen.getByRole('button', { name: '确认插入' }))

    expect(await screen.findByText(/不允许的链接协议/)).toBeInTheDocument()
  })

  it('粘贴含 Word 本地图片（file: / data:）时自动剔除并展示中文提示', () => {
    const pastedHtml =
      '<p>正文段落</p><img src="file:///C:/Users/word/image001.png" /><img src="data:image/png;base64,AAAA" />'
    const stripped = stripDisallowedPastedImages(pastedHtml)
    expect(stripped.strippedLocalImage).toBe(true)
    expect(stripped.html).not.toContain('file:///')
    expect(stripped.html).not.toContain('data:image')
    expect(stripped.html).toContain('正文段落')

    render(
      <RichTextEditor
        value={DEFAULT_EMPTY_TIPTAP_DOC}
        onChange={vi.fn()}
        onUploadImage={vi.fn()}
        onUploadAttachment={vi.fn()}
        fetchAsset={vi.fn()}
      />,
    )

    const editorContent = document.querySelector('.ProseMirror')
    expect(editorContent).not.toBeNull()
    act(() => {
      const pasteEvent = new Event('paste', { bubbles: true, cancelable: true }) as Event & {
        clipboardData?: { getData: (type: string) => string }
      }
      pasteEvent.clipboardData = {
        getData: (type: string) => (type === 'text/html' ? pastedHtml : type === 'text/plain' ? '正文段落' : ''),
      }
      editorContent?.dispatchEvent(pasteEvent)
    })

    expect(screen.getByText(WORD_LOCAL_IMAGE_PASTE_NOTICE)).toBeInTheDocument()
  })

  it('RichTextView 仅按白名单安全渲染：不产生 script 或事件属性，图片经鉴权以 blob 地址展示并在卸载时回收', async () => {
    const fetchAsset = vi.fn((fileId: string) => Promise.resolve(new Blob([`img:${fileId}`], { type: 'image/png' })))
    const doc: TiptapDocJSON = {
      type: 'doc',
      content: [
        {
          type: 'paragraph',
          content: [
            { type: 'text', text: '<script>alert(1)</script> 普通正文 ' },
            {
              type: 'text',
              text: '外链',
              marks: [{ type: 'link', attrs: { href: 'https://example.com' } }],
            },
            {
              type: 'text',
              text: '恶意链',
              marks: [{ type: 'link', attrs: { href: 'javascript:alert(1)' } }],
            },
          ],
        },
        {
          type: 'image',
          attrs: { fileId: '00000000-0000-4000-8000-000000000881', alt: '巡检拓扑图' },
        },
        {
          type: 'fileAttachment',
          attrs: {
            fileId: '00000000-0000-4000-8000-000000000882',
            name: '操作手册.pdf',
          },
        },
      ],
    }

    const { container, unmount } = render(<RichTextView content={doc} fetchAsset={fetchAsset} />)

    // 不存在 <script> 标签，也不存在任何 on* 事件属性或 javascript: 链接
    expect(container.querySelector('script')).toBeNull()
    const allElements = container.querySelectorAll('*')
    for (const el of allElements) {
      for (const attr of Array.from(el.attributes)) {
        expect(attr.name.toLowerCase().startsWith('on')).toBe(false)
        if (attr.name.toLowerCase() === 'href') {
          expect(attr.value.toLowerCase().startsWith('javascript:')).toBe(false)
        }
      }
    }

    // 图片节点调用 fetchAsset 并使用 blob: 地址渲染
    await waitFor(() => {
      const img = screen.getByRole('img', { name: '巡检拓扑图' })
      expect(img).toHaveAttribute('src', 'blob:mock-asset-1')
    })
    expect(fetchAsset).toHaveBeenCalledWith('00000000-0000-4000-8000-000000000881', expect.any(AbortSignal))

    // 附件节点可点击下载并通过 fetchAsset 获取 blob
    expect(screen.getByText('操作手册.pdf')).toBeInTheDocument()
    const downloadBtn = screen.getByRole('button', { name: '下载附件：操作手册.pdf' })
    fireEvent.click(downloadBtn)
    await waitFor(() => {
      expect(fetchAsset).toHaveBeenCalledWith('00000000-0000-4000-8000-000000000882')
    })

    await waitFor(() => {
      expect(revokeObjectUrlSpy).toHaveBeenCalledWith('blob:mock-asset-2')
    })
    expect(revokeObjectUrlSpy).not.toHaveBeenCalledWith('blob:mock-asset-1')

    // 卸载时回收 blob URL
    unmount()
    expect(revokeObjectUrlSpy).toHaveBeenCalledWith('blob:mock-asset-1')
  })
})
