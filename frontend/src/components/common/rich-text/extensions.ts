import { CharacterCount, Placeholder } from '@tiptap/extensions'
import type { Extensions } from '@tiptap/react'
import StarterKit from '@tiptap/starter-kit'

import { FileAttachmentNode, SystemImageNode } from '@/components/common/rich-text/nodes'
import {
  ALLOWED_LINK_PROTOCOLS,
  isAllowedRichTextUri,
  MAX_RICH_TEXT_CHARACTERS,
} from '@/components/common/rich-text/validation'

export interface CreateRichTextExtensionsOptions {
  readonly editable: boolean
  readonly placeholder?: string
}

/**
 * 编辑器与只读视图共用的 Tiptap 白名单扩展集：
 * - StarterKit 精确匹配后端 11 种基础节点 + 6 种标记（heading 限 1–3 级，link 限 https/http/mailto 且 openOnClick=false）；
 * - 自定义 image / fileAttachment 节点通过 React NodeView 鉴权拉取系统文件；
 * - @tiptap/extensions 仅使用 Placeholder 与 CharacterCount。
 */
export function createRichTextExtensions({ editable, placeholder }: CreateRichTextExtensionsOptions): Extensions {
  const extensions: Extensions = [
    StarterKit.configure({
      heading: { levels: [1, 2, 3] },
      link: {
        openOnClick: false,
        autolink: false,
        linkOnPaste: false,
        protocols: [...ALLOWED_LINK_PROTOCOLS],
        isAllowedUri: (url) => isAllowedRichTextUri(url),
        HTMLAttributes: {
          target: '_blank',
          rel: 'noopener noreferrer nofollow',
          class: null,
        },
      },
      undoRedo: editable ? {} : false,
      dropcursor: editable ? {} : false,
      trailingNode: editable ? {} : false,
    }),
    SystemImageNode,
    FileAttachmentNode,
  ]

  if (editable) {
    extensions.push(
      Placeholder.configure({
        placeholder: placeholder ?? '请输入公告正文内容…',
      }),
      CharacterCount.configure({
        limit: MAX_RICH_TEXT_CHARACTERS,
      }),
    )
  }

  return extensions
}
