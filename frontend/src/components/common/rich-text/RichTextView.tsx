import { EditorContent, useEditor } from '@tiptap/react'
import { useEffect, useMemo } from 'react'

import { createRichTextExtensions } from '@/components/common/rich-text/extensions'
import { RichTextAssetContext } from '@/components/common/rich-text/nodes'
import type { RichTextAssetFetcher } from '@/components/common/rich-text/types'
import { normalizeDocForEditor } from '@/components/common/rich-text/validation'

export interface RichTextViewProps {
  readonly content: unknown
  readonly fetchAsset?: RichTextAssetFetcher
  readonly className?: string
  readonly testId?: string
}

/**
 * 公告富文本只读渲染器：
 * - 与 RichTextEditor 严格共用同一套白名单扩展集（editable=false）；
 * - 全程使用 ProseMirror/Tiptap JSON AST 挂载，严禁 dangerouslySetInnerHTML 与 HTML 字符串拼接。
 */
export function RichTextView({ content, fetchAsset, className, testId }: RichTextViewProps) {
  const extensions = useMemo(() => createRichTextExtensions({ editable: false }), [])
  const normalizedContent = useMemo(() => normalizeDocForEditor(content), [content])

  const editor = useEditor({
    extensions,
    content: normalizedContent,
    editable: false,
    immediatelyRender: true,
    editorProps: {
      attributes: {
        class: `rich-text-content ${className ?? ''}`.trim(),
      },
    },
  })

  useEffect(() => {
    if (editor.isDestroyed) {
      return
    }
    editor.commands.setContent(normalizedContent, { emitUpdate: false })
  }, [editor, normalizedContent])

  const assetContextValue = useMemo(() => ({ fetchAsset, readOnly: true }), [fetchAsset])

  return (
    <RichTextAssetContext.Provider value={assetContextValue}>
      <div data-testid={testId ?? 'rich-text-view'}>
        <EditorContent editor={editor} />
      </div>
    </RichTextAssetContext.Provider>
  )
}
