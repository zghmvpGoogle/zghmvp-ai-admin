import { Button, Separator, Toolbar, Tooltip } from '@heroui/react'
import { EditorContent, useEditor, useEditorState } from '@tiptap/react'
import StarterKit from '@tiptap/starter-kit'
import {
  Bold,
  Heading2,
  Heading3,
  ImagePlus,
  Italic,
  List,
  ListOrdered,
  Pilcrow,
  Quote,
  Redo2,
  Undo2,
} from 'lucide-react'
import { type ReactNode, useEffect, useMemo, useRef, useState } from 'react'
import { FileTrigger } from 'react-aria-components'

import { RichTextAssetContext, SystemImageNode } from '@/components/common/rich-text/nodes'
import type { RichTextAssetFetcher } from '@/components/common/rich-text/types'

const ACCEPTED_REPORT_IMAGE_MIMES = ['image/png', 'image/jpeg', 'image/webp', 'image/gif']

function createReportTextExtensions(editable: boolean) {
  return [
    StarterKit.configure({
      heading: { levels: [1, 2, 3] },
      link: false,
      undoRedo: editable ? {} : false,
      dropcursor: editable ? {} : false,
      trailingNode: false,
    }),
    SystemImageNode,
  ]
}

/**
 * 将纯文本或白名单 HTML 规整为 Tiptap 可安全解析的初始内容：
 * Tiptap / ProseMirror 解析器仅接受白名单节点（标题、段落、加粗、斜体、列表、引用及受控鉴权图片 figure），自动丢弃任何脚本或非法属性。
 */
export function normalizeReportTextInput(raw: string | null | undefined): string {
  const trimmed = (raw ?? '').trim()
  if (!trimmed) {
    return ''
  }
  if (/^<[a-z][\s\S]*>$/i.test(trimmed)) {
    return trimmed
  }
  const paragraphs = trimmed
    .split(/\n{2,}/)
    .map((block) => block.trim())
    .filter(Boolean)
    .map((block) => {
      const escaped = block.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/\n/g, '<br />')
      return `<p>${escaped}</p>`
    })
  return paragraphs.join('')
}

/** 提取纯文本以校验富文本块是否非空。 */
export function extractPlainTextFromRichHtml(html: string | null | undefined): string {
  if (!html) {
    return ''
  }
  if (typeof DOMParser !== 'undefined') {
    const doc = new DOMParser().parseFromString(html, 'text/html')
    return doc.body.textContent.replace(/\s+/g, ' ').trim()
  }
  return html
    .replace(/<[^>]+>/g, ' ')
    .replace(/\s+/g, ' ')
    .trim()
}

/** 检查富文本 HTML 中是否包含至少一张受控鉴权图片节点。 */
export function hasRichTextInlineImage(html: string | null | undefined): boolean {
  if (!html) {
    return false
  }
  return /<figure\b[^>]*data-rich-text-image="true"[^>]*data-file-id="[^"]+"|<figure\b[^>]*data-file-id="[^"]+"[^>]*data-rich-text-image="true"/i.test(
    html,
  )
}

interface EditorToolbarButtonProps {
  label: string
  isActive?: boolean
  isDisabled?: boolean
  onPress: () => void
  children: ReactNode
}

function EditorToolbarButton({
  label,
  isActive = false,
  isDisabled = false,
  onPress,
  children,
}: EditorToolbarButtonProps) {
  return (
    <Tooltip delay={250}>
      <Button
        type="button"
        isIconOnly
        size="sm"
        variant="ghost"
        aria-label={label}
        aria-pressed={isActive}
        isDisabled={isDisabled}
        className={
          isActive
            ? 'min-w-(--ui-small) rounded-sm bg-accent-soft px-1.5 text-xs text-accent-soft-foreground'
            : 'min-w-(--ui-small) rounded-sm px-1.5 text-xs text-foreground hover:bg-surface-secondary'
        }
        onPress={onPress}
      >
        {children}
      </Button>
      <Tooltip.Content>
        <p className="text-xs">{label}</p>
      </Tooltip.Content>
    </Tooltip>
  )
}

export interface ReportRichTextEditorProps {
  value: string
  onChange: (nextHtml: string) => void
  isDisabled?: boolean
  ariaLabel?: string
  fetchAsset?: RichTextAssetFetcher
  onUploadImage?: (file: File) => Promise<{ fileId: string; alt: string } | null>
}

export function ReportRichTextEditor({
  value,
  onChange,
  isDisabled = false,
  ariaLabel = '报告富文本内容编辑器',
  fetchAsset,
  onUploadImage,
}: ReportRichTextEditorProps) {
  const extensions = useMemo(() => createReportTextExtensions(true), [])
  const onChangeRef = useRef(onChange)
  const lastEmittedRef = useRef<string | null>(null)
  const [uploadingImage, setUploadingImage] = useState(false)
  const [uploadError, setUploadError] = useState<string | null>(null)

  useEffect(() => {
    onChangeRef.current = onChange
  }, [onChange])

  const normalizedInitial = useMemo(() => normalizeReportTextInput(value), [value])
  const lastSyncedRef = useRef<string>(normalizedInitial)

  const editor = useEditor({
    extensions,
    content: normalizedInitial,
    editable: !isDisabled,
    immediatelyRender: true,
    editorProps: {
      attributes: {
        role: 'textbox',
        'aria-multiline': 'true',
        'aria-label': ariaLabel,
        class: 'rich-text-content min-h-[120px] px-3 py-2.5 text-sm leading-relaxed text-foreground outline-none',
      },
    },
    onUpdate: ({ editor: currentEditor }) => {
      const html = currentEditor.getHTML()
      if (html === lastSyncedRef.current) {
        return
      }
      lastSyncedRef.current = html
      lastEmittedRef.current = html
      onChangeRef.current(html)
    },
  })

  useEffect(() => {
    if (editor.isDestroyed) {
      return
    }
    editor.setEditable(!isDisabled)
  }, [editor, isDisabled])

  useEffect(() => {
    if (editor.isDestroyed) {
      return
    }
    if (value === lastEmittedRef.current) {
      return
    }
    const nextContent = normalizeReportTextInput(value)
    lastSyncedRef.current = nextContent
    if (editor.getHTML() !== nextContent) {
      editor.commands.setContent(nextContent, { emitUpdate: false })
    }
  }, [editor, value])

  const toolbarState = useEditorState({
    editor,
    selector: ({ editor: ed }) => ({
      paragraph: ed.isActive('paragraph'),
      h2: ed.isActive('heading', { level: 2 }),
      h3: ed.isActive('heading', { level: 3 }),
      bold: ed.isActive('bold'),
      italic: ed.isActive('italic'),
      bulletList: ed.isActive('bulletList'),
      orderedList: ed.isActive('orderedList'),
      blockquote: ed.isActive('blockquote'),
      canUndo: ed.can().chain().focus().undo().run(),
      canRedo: ed.can().chain().focus().redo().run(),
    }),
  })

  const assetContextValue = useMemo(() => ({ fetchAsset, readOnly: isDisabled }), [fetchAsset, isDisabled])

  const handleImageFileSelected = async (file: File) => {
    if (!onUploadImage) {
      return
    }
    setUploadError(null)
    setUploadingImage(true)
    try {
      const uploaded = await onUploadImage(file)
      if (uploaded && !editor.isDestroyed) {
        editor
          .chain()
          .focus()
          .insertContent({
            type: 'image',
            attrs: {
              fileId: uploaded.fileId,
              alt: uploaded.alt || file.name,
            },
          })
          .run()
      }
    } catch (error) {
      setUploadError(error instanceof Error ? error.message : '图片上传失败，请仅上传 PNG/JPG/WEBP/GIF 图片')
    } finally {
      setUploadingImage(false)
    }
  }

  return (
    <RichTextAssetContext.Provider value={assetContextValue}>
      <div className="overflow-hidden rounded-md border border-border bg-surface focus-within:ring-2 focus-within:ring-accent">
        <Toolbar
          aria-label="富文本格式工具栏"
          className="flex flex-wrap items-center gap-0.5 border-b border-separator bg-surface-secondary px-2 py-1"
        >
          <EditorToolbarButton
            label="正文段落"
            isActive={toolbarState.paragraph}
            isDisabled={isDisabled}
            onPress={() => {
              editor.chain().focus().setParagraph().run()
            }}
          >
            <Pilcrow className="size-3.5" aria-hidden="true" />
          </EditorToolbarButton>
          <EditorToolbarButton
            label="二级标题"
            isActive={toolbarState.h2}
            isDisabled={isDisabled}
            onPress={() => {
              editor.chain().focus().toggleHeading({ level: 2 }).run()
            }}
          >
            <Heading2 className="size-3.5" aria-hidden="true" />
          </EditorToolbarButton>
          <EditorToolbarButton
            label="三级标题"
            isActive={toolbarState.h3}
            isDisabled={isDisabled}
            onPress={() => {
              editor.chain().focus().toggleHeading({ level: 3 }).run()
            }}
          >
            <Heading3 className="size-3.5" aria-hidden="true" />
          </EditorToolbarButton>

          <Separator orientation="vertical" className="mx-1 h-4" />

          <EditorToolbarButton
            label="加粗"
            isActive={toolbarState.bold}
            isDisabled={isDisabled}
            onPress={() => {
              editor.chain().focus().toggleBold().run()
            }}
          >
            <Bold className="size-3.5" aria-hidden="true" />
          </EditorToolbarButton>
          <EditorToolbarButton
            label="斜体"
            isActive={toolbarState.italic}
            isDisabled={isDisabled}
            onPress={() => {
              editor.chain().focus().toggleItalic().run()
            }}
          >
            <Italic className="size-3.5" aria-hidden="true" />
          </EditorToolbarButton>

          <Separator orientation="vertical" className="mx-1 h-4" />

          <EditorToolbarButton
            label="无序列表"
            isActive={toolbarState.bulletList}
            isDisabled={isDisabled}
            onPress={() => {
              editor.chain().focus().toggleBulletList().run()
            }}
          >
            <List className="size-3.5" aria-hidden="true" />
          </EditorToolbarButton>
          <EditorToolbarButton
            label="有序列表"
            isActive={toolbarState.orderedList}
            isDisabled={isDisabled}
            onPress={() => {
              editor.chain().focus().toggleOrderedList().run()
            }}
          >
            <ListOrdered className="size-3.5" aria-hidden="true" />
          </EditorToolbarButton>
          <EditorToolbarButton
            label="引用"
            isActive={toolbarState.blockquote}
            isDisabled={isDisabled}
            onPress={() => {
              editor.chain().focus().toggleBlockquote().run()
            }}
          >
            <Quote className="size-3.5" aria-hidden="true" />
          </EditorToolbarButton>

          {onUploadImage ? (
            <>
              <Separator orientation="vertical" className="mx-1 h-4" />
              <FileTrigger
                acceptedFileTypes={ACCEPTED_REPORT_IMAGE_MIMES}
                onSelect={(fileList) => {
                  const first = fileList?.[0]
                  if (first) {
                    void handleImageFileSelected(first)
                  }
                }}
              >
                <Button
                  type="button"
                  isIconOnly
                  size="sm"
                  variant="ghost"
                  aria-label={uploadingImage ? '正在上传图片…' : '插入受控图片'}
                  isDisabled={isDisabled || uploadingImage}
                  className="rounded-sm px-1.5 text-xs text-foreground hover:bg-surface-secondary"
                >
                  <ImagePlus className="size-3.5" aria-hidden="true" />
                </Button>
              </FileTrigger>
            </>
          ) : null}

          <Separator orientation="vertical" className="mx-1 h-4" />

          <EditorToolbarButton
            label="撤销"
            isDisabled={isDisabled || !toolbarState.canUndo}
            onPress={() => {
              editor.chain().focus().undo().run()
            }}
          >
            <Undo2 className="size-3.5" aria-hidden="true" />
          </EditorToolbarButton>
          <EditorToolbarButton
            label="重做"
            isDisabled={isDisabled || !toolbarState.canRedo}
            onPress={() => {
              editor.chain().focus().redo().run()
            }}
          >
            <Redo2 className="size-3.5" aria-hidden="true" />
          </EditorToolbarButton>
        </Toolbar>

        {uploadError ? (
          <p role="alert" className="border-b border-danger-border bg-danger-soft px-3 py-1.5 text-xs text-danger">
            {uploadError}
          </p>
        ) : null}

        <EditorContent editor={editor} />
      </div>
    </RichTextAssetContext.Provider>
  )
}

export interface ReportRichTextViewProps {
  content: string | null | undefined
  fetchAsset?: RichTextAssetFetcher
  className?: string
  testId?: string
}

/**
 * 报告富文本安全只读渲染视图：
 * 通过 Tiptap / ProseMirror 白名单 AST 渲染，严格禁止使用 dangerouslySetInnerHTML。
 */
export function ReportRichTextView({ content, fetchAsset, className = '', testId }: ReportRichTextViewProps) {
  const extensions = useMemo(() => createReportTextExtensions(false), [])
  const normalizedContent = useMemo(() => normalizeReportTextInput(content), [content])
  const assetContextValue = useMemo(() => ({ fetchAsset, readOnly: true }), [fetchAsset])

  const editor = useEditor({
    extensions,
    content: normalizedContent,
    editable: false,
    immediatelyRender: true,
    editorProps: {
      attributes: {
        class: `rich-text-content text-sm leading-relaxed text-foreground ${className}`.trim(),
      },
    },
  })

  useEffect(() => {
    if (editor.isDestroyed) {
      return
    }
    editor.commands.setContent(normalizedContent, { emitUpdate: false })
  }, [editor, normalizedContent])

  return (
    <RichTextAssetContext.Provider value={assetContextValue}>
      <div data-testid={testId ?? 'report-rich-text-view'}>
        <EditorContent editor={editor} />
      </div>
    </RichTextAssetContext.Provider>
  )
}
