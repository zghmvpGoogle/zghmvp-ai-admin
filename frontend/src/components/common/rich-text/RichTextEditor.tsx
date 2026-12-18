import {
  Alert,
  Button,
  CloseButton,
  FieldError,
  Input,
  Label,
  Modal,
  Separator,
  TextField,
  Toolbar,
  Tooltip,
} from '@heroui/react'
import { EditorContent, useEditor, useEditorState } from '@tiptap/react'
import {
  Bold,
  Code,
  Code2,
  Heading1,
  Heading2,
  Heading3,
  ImagePlus,
  Italic,
  Link2,
  Link2Off,
  List,
  ListOrdered,
  Minus,
  Paperclip,
  Pilcrow,
  Quote,
  Redo2,
  Strikethrough,
  Underline,
  Undo2,
} from 'lucide-react'
import { type ComponentProps, type ReactNode, useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { DropZone, FileTrigger, type FileDropItem } from 'react-aria-components'

import { createRichTextExtensions } from '@/components/common/rich-text/extensions'
import { RichTextAssetContext } from '@/components/common/rich-text/nodes'
import type { RichTextAssetFetcher, RichTextUploadHandler, TiptapDocJSON } from '@/components/common/rich-text/types'
import {
  MAX_RICH_TEXT_CHARACTERS,
  normalizeDocForEditor,
  serializeEditorDocForBackend,
  stripDisallowedPastedImages,
  validateRichTextLinkHref,
  WORD_LOCAL_IMAGE_PASTE_NOTICE,
} from '@/components/common/rich-text/validation'
import { formatNumber } from '@/lib/format'

export interface RichTextEditorProps {
  readonly value: TiptapDocJSON
  readonly onChange: (nextValue: TiptapDocJSON) => void
  readonly fetchAsset?: RichTextAssetFetcher
  readonly onUploadImage?: RichTextUploadHandler
  readonly onUploadAttachment?: RichTextUploadHandler
  readonly placeholder?: string
  readonly isDisabled?: boolean
  readonly ariaLabel?: string
  readonly id?: string
}

const IMAGE_MIME_TYPES = ['image/jpeg', 'image/png', 'image/webp', 'image/gif'] as const
const IMAGE_MIME_SET = new Set<string>(IMAGE_MIME_TYPES)

type DropZoneOnDropEvent = Parameters<NonNullable<ComponentProps<typeof DropZone>['onDrop']>>[0]

function isFileDropItem(item: { kind: string }): item is FileDropItem {
  return item.kind === 'file'
}

interface ToolbarActionButtonProps {
  readonly label: string
  readonly tooltip?: string
  readonly isActive?: boolean
  readonly isIconOnly?: boolean
  readonly isDisabled: boolean
  readonly onPress?: () => void
  readonly children: ReactNode
}

function ToolbarActionButton({
  label,
  tooltip,
  isActive = false,
  isIconOnly = true,
  isDisabled,
  onPress,
  children,
}: ToolbarActionButtonProps) {
  const className = isActive
    ? 'min-w-(--ui-small) rounded-sm bg-accent-soft px-1.5 text-xs font-medium text-accent-soft-foreground'
    : 'min-w-(--ui-small) rounded-sm px-1.5 text-xs text-foreground hover:bg-surface-secondary'

  return (
    <Tooltip delay={250}>
      <Button
        isIconOnly={isIconOnly}
        size="sm"
        variant="ghost"
        aria-label={label}
        aria-pressed={onPress ? isActive : undefined}
        isDisabled={isDisabled}
        className={className}
        onPress={onPress}
      >
        {children}
      </Button>
      <Tooltip.Content>
        <p className="text-xs">{tooltip ?? label}</p>
      </Tooltip.Content>
    </Tooltip>
  )
}

export function RichTextEditor({
  value,
  onChange,
  fetchAsset,
  onUploadImage,
  onUploadAttachment,
  placeholder = '请输入公告正文内容…',
  isDisabled = false,
  ariaLabel = '公告正文编辑器',
  id,
}: RichTextEditorProps) {
  const [pasteNotice, setPasteNotice] = useState<string | null>(null)
  const [uploadError, setUploadError] = useState<string | null>(null)
  const [isUploading, setIsUploading] = useState(false)
  const [linkModalOpen, setLinkModalOpen] = useState(false)
  const [linkUrlInput, setLinkUrlInput] = useState('')
  const [linkUrlError, setLinkUrlError] = useState<string | null>(null)

  const onChangeRef = useRef(onChange)
  const lastEmittedSerializedRef = useRef<string | null>(null)
  const isInternalUpdateRef = useRef(false)

  useEffect(() => {
    onChangeRef.current = onChange
  }, [onChange])

  const extensions = useMemo(() => createRichTextExtensions({ editable: true, placeholder }), [placeholder])

  const initialContent = useMemo(() => normalizeDocForEditor(value), [value])

  const editor = useEditor({
    extensions,
    content: initialContent,
    editable: !isDisabled,
    immediatelyRender: true,
    editorProps: {
      attributes: {
        role: 'textbox',
        'aria-multiline': 'true',
        'aria-label': ariaLabel,
        class: 'rich-text-content min-h-[220px] px-3.5 py-3',
        ...(id ? { id } : {}),
      },
      transformPastedHTML: (html) => {
        const result = stripDisallowedPastedImages(html)
        if (result.strippedLocalImage) {
          setPasteNotice(WORD_LOCAL_IMAGE_PASTE_NOTICE)
        }
        return result.html
      },
      handlePaste: (_view, event) => {
        const rawHtml = event.clipboardData?.getData('text/html') ?? ''
        if (rawHtml && /<img\b/i.test(rawHtml)) {
          const check = stripDisallowedPastedImages(rawHtml)
          if (check.strippedLocalImage) {
            setPasteNotice(WORD_LOCAL_IMAGE_PASTE_NOTICE)
          }
        }
        const rawPlain = event.clipboardData?.getData('text/plain') ?? ''
        if (!rawHtml && /^(?:file:\/\/|data:image\/)/i.test(rawPlain.trim())) {
          setPasteNotice(WORD_LOCAL_IMAGE_PASTE_NOTICE)
          return true
        }
        return false
      },
    },
    onUpdate: ({ editor: currentEditor }) => {
      const normalized = serializeEditorDocForBackend(currentEditor.getJSON())
      const serialized = JSON.stringify(normalized)
      lastEmittedSerializedRef.current = serialized
      isInternalUpdateRef.current = true
      onChangeRef.current(normalized)
    },
  })

  // 当父组件因“重新加载最新内容”或切换草稿重置 value 时，同步回编辑器
  useEffect(() => {
    if (editor.isDestroyed) {
      return
    }
    const incomingNormalized = serializeEditorDocForBackend(normalizeDocForEditor(value))
    const incomingSerialized = JSON.stringify(incomingNormalized)
    if (isInternalUpdateRef.current && lastEmittedSerializedRef.current === incomingSerialized) {
      isInternalUpdateRef.current = false
      return
    }
    isInternalUpdateRef.current = false
    const currentSerialized = JSON.stringify(serializeEditorDocForBackend(editor.getJSON()))
    if (currentSerialized !== incomingSerialized) {
      lastEmittedSerializedRef.current = incomingSerialized
      editor.commands.setContent(normalizeDocForEditor(value), { emitUpdate: false })
    }
  }, [editor, value])

  useEffect(() => {
    if (!editor.isDestroyed) {
      editor.setEditable(!isDisabled)
    }
  }, [editor, isDisabled])

  const toolbarState = useEditorState({
    editor,
    selector: (ctx) => {
      const ed = ctx.editor
      const linkAttrs = ed.getAttributes('link') as { href?: unknown }
      return {
        paragraph: ed.isActive('paragraph') && !ed.isActive('heading'),
        h1: ed.isActive('heading', { level: 1 }),
        h2: ed.isActive('heading', { level: 2 }),
        h3: ed.isActive('heading', { level: 3 }),
        bold: ed.isActive('bold'),
        italic: ed.isActive('italic'),
        underline: ed.isActive('underline'),
        strike: ed.isActive('strike'),
        code: ed.isActive('code'),
        bulletList: ed.isActive('bulletList'),
        orderedList: ed.isActive('orderedList'),
        blockquote: ed.isActive('blockquote'),
        codeBlock: ed.isActive('codeBlock'),
        link: ed.isActive('link'),
        linkHref: typeof linkAttrs.href === 'string' ? linkAttrs.href : '',
        canUndo: ed.can().chain().focus().undo().run(),
        canRedo: ed.can().chain().focus().redo().run(),
        characters: ed.storage.characterCount.characters(),
      }
    },
  })

  const handleUploadImageFile = useCallback(
    async (file: File) => {
      if (!onUploadImage || isDisabled) {
        return
      }
      setUploadError(null)
      setIsUploading(true)
      try {
        const uploaded = await onUploadImage(file)
        editor
          .chain()
          .focus()
          .insertContent({
            type: 'image',
            attrs: {
              fileId: uploaded.file_id,
              alt: uploaded.original_name.slice(0, 200),
            },
          })
          .run()
      } catch (error) {
        setUploadError(error instanceof Error && error.message ? error.message : '图片上传失败，请检查文件类型与大小')
      } finally {
        setIsUploading(false)
      }
    },
    [editor, isDisabled, onUploadImage],
  )

  const handleUploadAttachmentFile = useCallback(
    async (file: File) => {
      if (!onUploadAttachment || isDisabled) {
        return
      }
      setUploadError(null)
      setIsUploading(true)
      try {
        const uploaded = await onUploadAttachment(file)
        editor
          .chain()
          .focus()
          .insertContent({
            type: 'fileAttachment',
            attrs: {
              fileId: uploaded.file_id,
              name: uploaded.original_name.slice(0, 255),
            },
          })
          .run()
      } catch (error) {
        setUploadError(error instanceof Error && error.message ? error.message : '附件上传失败，请检查文件类型与大小')
      } finally {
        setIsUploading(false)
      }
    },
    [editor, isDisabled, onUploadAttachment],
  )

  const handleDropFiles = useCallback(
    async (event: DropZoneOnDropEvent) => {
      if (isDisabled) {
        return
      }
      for (const item of event.items) {
        if (!isFileDropItem(item)) {
          continue
        }
        const file = await item.getFile()
        if (IMAGE_MIME_SET.has(file.type) && onUploadImage) {
          await handleUploadImageFile(file)
        } else if (onUploadAttachment) {
          await handleUploadAttachmentFile(file)
        }
      }
    },
    [handleUploadAttachmentFile, handleUploadImageFile, isDisabled, onUploadAttachment, onUploadImage],
  )

  const handleOpenLinkModal = () => {
    setLinkUrlInput(toolbarState.linkHref)
    setLinkUrlError(null)
    setLinkModalOpen(true)
  }

  const handleConfirmLink = () => {
    const checked = validateRichTextLinkHref(linkUrlInput)
    if (!checked.ok) {
      setLinkUrlError(checked.message)
      return
    }
    setLinkUrlError(null)
    if (editor.state.selection.empty) {
      editor
        .chain()
        .focus()
        .insertContent({
          type: 'text',
          text: checked.href,
          marks: [
            {
              type: 'link',
              attrs: {
                href: checked.href,
                target: '_blank',
                rel: 'noopener noreferrer nofollow',
                class: null,
              },
            },
          ],
        })
        .run()
    } else {
      editor
        .chain()
        .focus()
        .extendMarkRange('link')
        .setLink({
          href: checked.href,
          target: '_blank',
          rel: 'noopener noreferrer nofollow',
          class: null,
        })
        .run()
    }
    setLinkModalOpen(false)
  }

  const assetContextValue = useMemo(() => ({ fetchAsset, readOnly: isDisabled }), [fetchAsset, isDisabled])

  return (
    <RichTextAssetContext.Provider value={assetContextValue}>
      <div className="flex flex-col gap-2">
        {pasteNotice !== null ? (
          <div role="status" data-testid="rich-text-paste-notice">
            <Alert status="warning">
              <Alert.Indicator />
              <Alert.Content>
                <Alert.Title>{pasteNotice}</Alert.Title>
              </Alert.Content>
              <CloseButton
                aria-label="关闭粘贴提示"
                onPress={() => {
                  setPasteNotice(null)
                }}
              />
            </Alert>
          </div>
        ) : null}

        {uploadError !== null ? (
          <div role="alert" data-testid="rich-text-upload-error">
            <Alert status="danger">
              <Alert.Indicator />
              <Alert.Content>
                <Alert.Title>{uploadError}</Alert.Title>
              </Alert.Content>
              <CloseButton
                aria-label="关闭上传错误提示"
                onPress={() => {
                  setUploadError(null)
                }}
              />
            </Alert>
          </div>
        ) : null}

        <div className="overflow-hidden rounded-lg border border-border bg-surface">
          <Toolbar
            aria-label="富文本格式工具栏"
            className="flex flex-wrap items-center gap-1 border-b border-separator bg-surface-secondary px-2 py-1.5"
          >
            <ToolbarActionButton
              label="正文段落"
              isIconOnly={false}
              isActive={toolbarState.paragraph}
              isDisabled={isDisabled}
              onPress={() => {
                editor.chain().focus().setParagraph().run()
              }}
            >
              <Pilcrow className="size-3.5" aria-hidden="true" />
              <span className="hidden sm:inline">正文</span>
            </ToolbarActionButton>
            <ToolbarActionButton
              label="一级标题"
              isActive={toolbarState.h1}
              isDisabled={isDisabled}
              onPress={() => {
                editor.chain().focus().toggleHeading({ level: 1 }).run()
              }}
            >
              <Heading1 className="size-3.5" aria-hidden="true" />
            </ToolbarActionButton>
            <ToolbarActionButton
              label="二级标题"
              isActive={toolbarState.h2}
              isDisabled={isDisabled}
              onPress={() => {
                editor.chain().focus().toggleHeading({ level: 2 }).run()
              }}
            >
              <Heading2 className="size-3.5" aria-hidden="true" />
            </ToolbarActionButton>
            <ToolbarActionButton
              label="三级标题"
              isActive={toolbarState.h3}
              isDisabled={isDisabled}
              onPress={() => {
                editor.chain().focus().toggleHeading({ level: 3 }).run()
              }}
            >
              <Heading3 className="size-3.5" aria-hidden="true" />
            </ToolbarActionButton>

            <Separator orientation="vertical" className="mx-0.5 h-4" />

            <ToolbarActionButton
              label="加粗"
              isActive={toolbarState.bold}
              isDisabled={isDisabled}
              onPress={() => {
                editor.chain().focus().toggleBold().run()
              }}
            >
              <Bold className="size-3.5" aria-hidden="true" />
            </ToolbarActionButton>
            <ToolbarActionButton
              label="斜体"
              isActive={toolbarState.italic}
              isDisabled={isDisabled}
              onPress={() => {
                editor.chain().focus().toggleItalic().run()
              }}
            >
              <Italic className="size-3.5" aria-hidden="true" />
            </ToolbarActionButton>
            <ToolbarActionButton
              label="下划线"
              isActive={toolbarState.underline}
              isDisabled={isDisabled}
              onPress={() => {
                editor.chain().focus().toggleUnderline().run()
              }}
            >
              <Underline className="size-3.5" aria-hidden="true" />
            </ToolbarActionButton>
            <ToolbarActionButton
              label="删除线"
              isActive={toolbarState.strike}
              isDisabled={isDisabled}
              onPress={() => {
                editor.chain().focus().toggleStrike().run()
              }}
            >
              <Strikethrough className="size-3.5" aria-hidden="true" />
            </ToolbarActionButton>
            <ToolbarActionButton
              label="行内代码"
              isActive={toolbarState.code}
              isDisabled={isDisabled}
              onPress={() => {
                editor.chain().focus().toggleCode().run()
              }}
            >
              <Code className="size-3.5" aria-hidden="true" />
            </ToolbarActionButton>

            <Separator orientation="vertical" className="mx-0.5 h-4" />

            <ToolbarActionButton
              label="无序列表"
              isActive={toolbarState.bulletList}
              isDisabled={isDisabled}
              onPress={() => {
                editor.chain().focus().toggleBulletList().run()
              }}
            >
              <List className="size-3.5" aria-hidden="true" />
            </ToolbarActionButton>
            <ToolbarActionButton
              label="有序列表"
              isActive={toolbarState.orderedList}
              isDisabled={isDisabled}
              onPress={() => {
                editor.chain().focus().toggleOrderedList().run()
              }}
            >
              <ListOrdered className="size-3.5" aria-hidden="true" />
            </ToolbarActionButton>
            <ToolbarActionButton
              label="引用"
              isActive={toolbarState.blockquote}
              isDisabled={isDisabled}
              onPress={() => {
                editor.chain().focus().toggleBlockquote().run()
              }}
            >
              <Quote className="size-3.5" aria-hidden="true" />
            </ToolbarActionButton>
            <ToolbarActionButton
              label="代码块"
              isActive={toolbarState.codeBlock}
              isDisabled={isDisabled}
              onPress={() => {
                editor.chain().focus().toggleCodeBlock().run()
              }}
            >
              <Code2 className="size-3.5" aria-hidden="true" />
            </ToolbarActionButton>
            <ToolbarActionButton
              label="分割线"
              isDisabled={isDisabled}
              onPress={() => {
                editor.chain().focus().setHorizontalRule().run()
              }}
            >
              <Minus className="size-3.5" aria-hidden="true" />
            </ToolbarActionButton>

            <Separator orientation="vertical" className="mx-0.5 h-4" />

            <ToolbarActionButton
              label="插入链接"
              isActive={toolbarState.link}
              isDisabled={isDisabled}
              onPress={handleOpenLinkModal}
            >
              <Link2 className="size-3.5" aria-hidden="true" />
            </ToolbarActionButton>
            {toolbarState.link ? (
              <ToolbarActionButton
                label="取消链接"
                isDisabled={isDisabled}
                onPress={() => {
                  editor.chain().focus().unsetLink().run()
                }}
              >
                <Link2Off className="size-3.5" aria-hidden="true" />
              </ToolbarActionButton>
            ) : null}

            {onUploadImage ? (
              <FileTrigger
                acceptedFileTypes={[...IMAGE_MIME_TYPES]}
                onSelect={(fileList) => {
                  const first = fileList?.[0]
                  if (first) {
                    void handleUploadImageFile(first)
                  }
                }}
              >
                <Button
                  size="sm"
                  variant="ghost"
                  aria-label="插入图片"
                  isDisabled={isDisabled || isUploading}
                  className="min-w-7 rounded-sm px-1.5 text-xs text-foreground hover:bg-surface-secondary"
                >
                  <ImagePlus className="size-3.5" aria-hidden="true" />
                  <span className="hidden sm:inline">图片</span>
                </Button>
              </FileTrigger>
            ) : null}

            {onUploadAttachment ? (
              <FileTrigger
                onSelect={(fileList) => {
                  const first = fileList?.[0]
                  if (first) {
                    void handleUploadAttachmentFile(first)
                  }
                }}
              >
                <Button
                  size="sm"
                  variant="ghost"
                  aria-label="插入附件"
                  isDisabled={isDisabled || isUploading}
                  className="min-w-7 rounded-sm px-1.5 text-xs text-foreground hover:bg-surface-secondary"
                >
                  <Paperclip className="size-3.5" aria-hidden="true" />
                  <span className="hidden sm:inline">附件</span>
                </Button>
              </FileTrigger>
            ) : null}

            <Separator orientation="vertical" className="mx-0.5 h-4" />

            <ToolbarActionButton
              label="撤销"
              isDisabled={isDisabled || !toolbarState.canUndo}
              onPress={() => {
                editor.chain().focus().undo().run()
              }}
            >
              <Undo2 className="size-3.5" aria-hidden="true" />
            </ToolbarActionButton>
            <ToolbarActionButton
              label="重做"
              isDisabled={isDisabled || !toolbarState.canRedo}
              onPress={() => {
                editor.chain().focus().redo().run()
              }}
            >
              <Redo2 className="size-3.5" aria-hidden="true" />
            </ToolbarActionButton>
          </Toolbar>

          <DropZone
            aria-label="公告正文与拖拽上传区域"
            isDisabled={isDisabled || (!onUploadImage && !onUploadAttachment)}
            onDrop={(event) => {
              void handleDropFiles(event)
            }}
            className={({ isDropTarget }) =>
              `transition-colors motion-reduce:transition-none ${isDropTarget ? 'bg-accent-soft ring-2 ring-accent ring-inset' : 'bg-surface'}`
            }
          >
            <EditorContent editor={editor} />
          </DropZone>

          <div className="flex flex-wrap items-center justify-between gap-2 border-t border-separator bg-surface-secondary px-3 py-1.5 text-xs text-muted">
            <span>
              {isUploading
                ? '正在上传素材…'
                : '支持拖拽图片或附件到正文区域上传；链接仅允许 https / http / mailto 协议'}
            </span>
            <span className="tabular-nums" data-testid="rich-text-char-count">
              已输入 {formatNumber(toolbarState.characters)} / {formatNumber(MAX_RICH_TEXT_CHARACTERS)} 字
            </span>
          </div>
        </div>

        <Modal.Backdrop
          isOpen={linkModalOpen}
          onOpenChange={(open) => {
            setLinkModalOpen(open)
            if (!open) {
              setLinkUrlError(null)
            }
          }}
        >
          <Modal.Container placement="center">
            <Modal.Dialog className="w-full max-w-[480px]">
              <Modal.CloseTrigger />
              <Modal.Header>
                <Modal.Heading>插入链接</Modal.Heading>
              </Modal.Header>
              <Modal.Body className="flex flex-col gap-3">
                <TextField
                  isInvalid={linkUrlError !== null}
                  value={linkUrlInput}
                  onChange={(val) => {
                    setLinkUrlInput(val)
                    if (linkUrlError !== null) {
                      setLinkUrlError(null)
                    }
                  }}
                >
                  <Label>链接地址</Label>
                  <Input
                    placeholder="https://example.com 或 mailto:admin@example.com"
                    aria-label="链接地址"
                    onKeyDown={(event) => {
                      if (event.key === 'Enter' && !event.nativeEvent.isComposing) {
                        event.preventDefault()
                        handleConfirmLink()
                      }
                    }}
                  />
                  {linkUrlError !== null ? <FieldError>{linkUrlError}</FieldError> : null}
                </TextField>
                <p className="text-xs text-muted">仅允许 https://、http:// 与 mailto: 协议链接。</p>
              </Modal.Body>
              <Modal.Footer>
                <Button
                  variant="outline"
                  onPress={() => {
                    setLinkModalOpen(false)
                  }}
                >
                  取消
                </Button>
                <Button variant="primary" onPress={handleConfirmLink}>
                  确认插入
                </Button>
              </Modal.Footer>
            </Modal.Dialog>
          </Modal.Container>
        </Modal.Backdrop>
      </div>
    </RichTextAssetContext.Provider>
  )
}
