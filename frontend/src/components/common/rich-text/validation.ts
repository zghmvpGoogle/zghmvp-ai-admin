import type { JSONContent } from '@tiptap/react'

import { DEFAULT_EMPTY_TIPTAP_DOC, type TiptapDocJSON } from '@/components/common/rich-text/types'

export const MAX_RICH_TEXT_CHARACTERS = 100_000

export const WORD_LOCAL_IMAGE_PASTE_NOTICE = '从 Word 粘贴的本地图片无法自动上传，请单独插入图片'

export const ALLOWED_LINK_PROTOCOLS = ['https', 'http', 'mailto'] as const

const ALLOWED_LINK_SCHEME_SET = new Set<string>(ALLOWED_LINK_PROTOCOLS)
const CODE_LANG_RE = /^[a-z0-9+#-]{1,20}$/
const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i
const FORCED_LINK_TARGET = '_blank'
const FORCED_LINK_REL = 'noopener noreferrer nofollow'

function hasWhitespaceOrControlChar(value: string): boolean {
  for (let i = 0; i < value.length; i += 1) {
    const code = value.charCodeAt(i)
    if (code <= 0x20 || code === 0x7f || /\s/.test(value[i] ?? '')) {
      return true
    }
  }
  return false
}

export type LinkHrefValidationResult = { ok: true; href: string } | { ok: false; message: string }

/**
 * 与后端 tiptap.py `_validate_href` 严格对齐的链接协议预校验：
 * 仅允许 https / http / mailto，禁止空白、控制字符、相对链接及 javascript:/data:/file: 等协议。
 */
export function validateRichTextLinkHref(raw: string): LinkHrefValidationResult {
  const cleaned = raw.trim()
  if (!cleaned) {
    return { ok: false, message: '请输入链接地址' }
  }
  if (cleaned.length > 2048) {
    return { ok: false, message: '链接地址长度不能超过 2048 个字符' }
  }
  if (hasWhitespaceOrControlChar(cleaned)) {
    return { ok: false, message: '链接地址不得包含空白或控制字符' }
  }
  const colonIdx = cleaned.indexOf(':')
  if (colonIdx <= 0) {
    return { ok: false, message: '链接地址必须包含允许的协议（https://、http:// 或 mailto:），不支持相对链接' }
  }
  const scheme = cleaned.slice(0, colonIdx).toLowerCase()
  if (!ALLOWED_LINK_SCHEME_SET.has(scheme)) {
    return { ok: false, message: `不允许的链接协议（${scheme}），仅支持 https、http 与 mailto` }
  }
  if (scheme === 'http' || scheme === 'https') {
    try {
      const parsed = new URL(cleaned)
      if (!parsed.host) {
        return { ok: false, message: 'http/https 链接必须包含有效主机地址' }
      }
    } catch {
      return { ok: false, message: '请输入格式正确的 http/https 链接地址' }
    }
  } else if (scheme === 'mailto') {
    const rest = cleaned.slice('mailto:'.length)
    if (!rest || !rest.includes('@')) {
      return { ok: false, message: 'mailto 链接必须包含有效邮箱地址' }
    }
  }
  return { ok: true, href: cleaned }
}

export function isAllowedRichTextUri(uri: string): boolean {
  return validateRichTextLinkHref(uri).ok
}

/**
 * 过滤粘贴 HTML 中的本地 Word 图片（file:/data:/webkit-fake-url: 及非系统直链图片），
 * 防止绕过后端素材上传直接塞入外链或内联图片。
 */
export function stripDisallowedPastedImages(html: string): { html: string; strippedLocalImage: boolean } {
  if (!html || !/<img\b/i.test(html)) {
    return { html, strippedLocalImage: false }
  }

  let strippedLocalImage = false
  if (typeof DOMParser !== 'undefined') {
    const doc = new DOMParser().parseFromString(html, 'text/html')
    const images = doc.querySelectorAll('img')
    if (images.length > 0) {
      for (const img of images) {
        const src = (img.getAttribute('src') ?? '').trim().toLowerCase()
        if (
          !src ||
          src.startsWith('file:') ||
          src.startsWith('data:') ||
          src.startsWith('blob:') ||
          src.startsWith('webkit-fake-url:') ||
          src.startsWith('cid:') ||
          src.startsWith('http://') ||
          src.startsWith('https://')
        ) {
          strippedLocalImage = true
        }
        img.remove()
      }
      return { html: doc.body.innerHTML, strippedLocalImage }
    }
  }

  const cleaned = html.replace(/<img\b[^>]*>/gi, () => {
    strippedLocalImage = true
    return ''
  })
  return { html: cleaned, strippedLocalImage }
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function sanitizeMarks(rawMarks: unknown): JSONContent['marks'] | undefined {
  if (!Array.isArray(rawMarks) || rawMarks.length === 0) {
    return undefined
  }
  const out: NonNullable<JSONContent['marks']> = []
  for (const rawMark of rawMarks) {
    if (!isRecord(rawMark) || typeof rawMark.type !== 'string') {
      continue
    }
    const markType = rawMark.type
    if (
      markType === 'bold' ||
      markType === 'italic' ||
      markType === 'underline' ||
      markType === 'strike' ||
      markType === 'code'
    ) {
      out.push({ type: markType })
      continue
    }
    if (markType === 'link' && isRecord(rawMark.attrs) && typeof rawMark.attrs.href === 'string') {
      const checked = validateRichTextLinkHref(rawMark.attrs.href)
      if (checked.ok) {
        out.push({
          type: 'link',
          attrs: {
            href: checked.href,
            target: FORCED_LINK_TARGET,
            rel: FORCED_LINK_REL,
            class: null,
          },
        })
      }
    }
  }
  return out.length > 0 ? out : undefined
}

function sanitizeInlineNode(raw: unknown): JSONContent | null {
  if (!isRecord(raw) || typeof raw.type !== 'string') {
    return null
  }
  switch (raw.type) {
    case 'text': {
      if (typeof raw.text !== 'string' || raw.text.length === 0) {
        return null
      }
      const marks = sanitizeMarks(raw.marks)
      return marks ? { type: 'text', text: raw.text, marks } : { type: 'text', text: raw.text }
    }
    case 'hardBreak':
      return { type: 'hardBreak' }
    case 'image':
      return sanitizeImageNode(raw)
    case 'fileAttachment':
      return sanitizeFileAttachmentNode(raw)
    default:
      return null
  }
}

function sanitizeImageNode(raw: Record<string, unknown>): JSONContent | null {
  if (!isRecord(raw.attrs) || typeof raw.attrs.fileId !== 'string' || !UUID_RE.test(raw.attrs.fileId)) {
    return null
  }
  const attrs: Record<string, unknown> = { fileId: raw.attrs.fileId }
  if (typeof raw.attrs.alt === 'string' && raw.attrs.alt.length > 0) {
    attrs.alt = raw.attrs.alt.slice(0, 200)
  }
  return { type: 'image', attrs }
}

function sanitizeFileAttachmentNode(raw: Record<string, unknown>): JSONContent | null {
  if (
    !isRecord(raw.attrs) ||
    typeof raw.attrs.fileId !== 'string' ||
    !UUID_RE.test(raw.attrs.fileId) ||
    typeof raw.attrs.name !== 'string' ||
    !raw.attrs.name.trim()
  ) {
    return null
  }
  return {
    type: 'fileAttachment',
    attrs: {
      fileId: raw.attrs.fileId,
      name: raw.attrs.name.trim().slice(0, 255),
    },
  }
}

function sanitizeInlineChildren(rawContent: unknown): JSONContent[] | undefined {
  if (!Array.isArray(rawContent) || rawContent.length === 0) {
    return undefined
  }
  const items: JSONContent[] = []
  for (const child of rawContent) {
    const cleaned = sanitizeInlineNode(child)
    if (cleaned !== null) {
      items.push(cleaned)
    }
  }
  return items.length > 0 ? items : undefined
}

function sanitizeListItem(raw: unknown): JSONContent | null {
  if (!isRecord(raw) || raw.type !== 'listItem' || !Array.isArray(raw.content)) {
    return null
  }
  const children = raw.content.map(sanitizeBlockNode).filter((item): item is JSONContent => item !== null)
  if (children.length === 0) {
    return { type: 'listItem', content: [{ type: 'paragraph' }] }
  }
  return { type: 'listItem', content: children }
}

function sanitizeBlockNode(raw: unknown): JSONContent | null {
  if (!isRecord(raw) || typeof raw.type !== 'string') {
    return null
  }
  switch (raw.type) {
    case 'paragraph': {
      const children = sanitizeInlineChildren(raw.content)
      return children ? { type: 'paragraph', content: children } : { type: 'paragraph' }
    }
    case 'heading': {
      const rawLevel = isRecord(raw.attrs) ? raw.attrs.level : 1
      const level = rawLevel === 1 || rawLevel === 2 || rawLevel === 3 ? rawLevel : 1
      const children = sanitizeInlineChildren(raw.content)
      return children ? { type: 'heading', attrs: { level }, content: children } : { type: 'heading', attrs: { level } }
    }
    case 'bulletList': {
      if (!Array.isArray(raw.content)) {
        return null
      }
      const items = raw.content.map(sanitizeListItem).filter((item): item is JSONContent => item !== null)
      return items.length > 0 ? { type: 'bulletList', content: items } : null
    }
    case 'orderedList': {
      if (!Array.isArray(raw.content)) {
        return null
      }
      const items = raw.content.map(sanitizeListItem).filter((item): item is JSONContent => item !== null)
      if (items.length === 0) {
        return null
      }
      const rawStart = isRecord(raw.attrs) && typeof raw.attrs.start === 'number' ? raw.attrs.start : 1
      const start = Number.isInteger(rawStart) && rawStart >= 1 && rawStart <= 10000 ? rawStart : 1
      return { type: 'orderedList', attrs: { start }, content: items }
    }
    case 'blockquote': {
      if (!Array.isArray(raw.content)) {
        return null
      }
      const children = raw.content.map(sanitizeBlockNode).filter((item): item is JSONContent => item !== null)
      return children.length > 0 ? { type: 'blockquote', content: children } : null
    }
    case 'codeBlock': {
      const out: JSONContent = { type: 'codeBlock' }
      if (isRecord(raw.attrs) && typeof raw.attrs.language === 'string') {
        const cleanedLang = raw.attrs.language.trim().toLowerCase()
        if (cleanedLang && CODE_LANG_RE.test(cleanedLang)) {
          out.attrs = { language: cleanedLang }
        }
      }
      if (Array.isArray(raw.content)) {
        const textNodes: JSONContent[] = []
        for (const child of raw.content) {
          if (isRecord(child) && child.type === 'text' && typeof child.text === 'string' && child.text.length > 0) {
            textNodes.push({ type: 'text', text: child.text })
          }
        }
        if (textNodes.length > 0) {
          out.content = textNodes
        }
      }
      return out
    }
    case 'horizontalRule':
      return { type: 'horizontalRule' }
    case 'image':
      return sanitizeImageNode(raw)
    case 'fileAttachment':
      return sanitizeFileAttachmentNode(raw)
    default:
      return null
  }
}

/**
 * 将 Tiptap 编辑器产出的 JSON 规范化为与后端 `TiptapDoc`（ConfigDict(extra="forbid")）严格一致的白名单结构：
 * 去除 Tiptap 内部额外属性（如 orderedList.attrs.type、link.attrs.title）。
 */
export function serializeEditorDocForBackend(raw: JSONContent): TiptapDocJSON {
  const rawBlocks = Array.isArray(raw.content) ? raw.content : []
  const cleanedBlocks = rawBlocks.map(sanitizeBlockNode).filter((item): item is JSONContent => item !== null)
  if (cleanedBlocks.length === 0) {
    return DEFAULT_EMPTY_TIPTAP_DOC
  }
  return {
    type: 'doc',
    content: cleanedBlocks,
  }
}

/**
 * 将后端返回的 Tiptap JSON 转为编辑器/只读视图安全可挂载结构；
 * 若后端历史正文将 image / fileAttachment 放在 paragraph 内联位置，则平稳提升为相邻块节点避免丢失。
 */
export function normalizeDocForEditor(raw: unknown): JSONContent {
  if (!isRecord(raw) || raw.type !== 'doc' || !Array.isArray(raw.content)) {
    return DEFAULT_EMPTY_TIPTAP_DOC
  }

  const normalizedBlocks: JSONContent[] = []

  const expandBlock = (node: unknown): JSONContent[] => {
    const cleaned = sanitizeBlockNode(node)
    if (cleaned === null) {
      return []
    }
    if ((cleaned.type === 'paragraph' || cleaned.type === 'heading') && Array.isArray(cleaned.content)) {
      const result: JSONContent[] = []
      let currentInline: JSONContent[] = []
      const flushInline = () => {
        if (currentInline.length > 0) {
          result.push(
            cleaned.type === 'heading'
              ? { type: 'heading', attrs: cleaned.attrs, content: currentInline }
              : { type: 'paragraph', content: currentInline },
          )
          currentInline = []
        }
      }
      for (const child of cleaned.content) {
        if (child.type === 'image' || child.type === 'fileAttachment') {
          flushInline()
          result.push(child)
        } else {
          currentInline.push(child)
        }
      }
      flushInline()
      return result.length > 0 ? result : [cleaned]
    }
    return [cleaned]
  }

  for (const block of raw.content) {
    normalizedBlocks.push(...expandBlock(block))
  }

  if (normalizedBlocks.length === 0) {
    return DEFAULT_EMPTY_TIPTAP_DOC
  }

  return {
    type: 'doc',
    content: normalizedBlocks,
  }
}
