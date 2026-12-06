import { Button, Spinner } from '@heroui/react'
import { mergeAttributes, Node, NodeViewWrapper, ReactNodeViewRenderer, type ReactNodeViewProps } from '@tiptap/react'
import { AlertCircle, Download, Paperclip, Trash2 } from 'lucide-react'
import { createContext, useContext, useEffect, useState } from 'react'

import type { RichTextAssetFetcher } from '@/components/common/rich-text/types'

export interface RichTextAssetContextValue {
  readonly fetchAsset?: RichTextAssetFetcher
  readonly readOnly: boolean
}

export const RichTextAssetContext = createContext<RichTextAssetContextValue>({
  readOnly: true,
})

function triggerBlobDownload(blob: Blob, fileName: string): void {
  const blobUrl = URL.createObjectURL(blob)
  try {
    const anchor = document.createElement('a')
    anchor.href = blobUrl
    anchor.download = fileName
    anchor.rel = 'noopener noreferrer'
    document.body.appendChild(anchor)
    anchor.click()
    anchor.remove()
  } finally {
    URL.revokeObjectURL(blobUrl)
  }
}

interface ImageLoadState {
  readonly requestKey: string
  readonly status: 'loaded' | 'error'
  readonly blobUrl: string | null
  readonly errorText: string | null
}

function AuthenticatedImageNodeView({ node, deleteNode }: ReactNodeViewProps) {
  const { fetchAsset, readOnly } = useContext(RichTextAssetContext)
  const fileId = typeof node.attrs.fileId === 'string' ? node.attrs.fileId : ''
  const alt = typeof node.attrs.alt === 'string' && node.attrs.alt.trim() ? node.attrs.alt.trim() : '公告图片'

  const [reloadSeed, setReloadSeed] = useState(0)
  const requestKey = `${fileId}:${String(reloadSeed)}`
  const [loadState, setLoadState] = useState<ImageLoadState | null>(null)

  useEffect(() => {
    if (!fileId || !fetchAsset) {
      return
    }

    const controller = new AbortController()
    let active = true
    let createdUrl: string | null = null

    void fetchAsset(fileId, controller.signal)
      .then((blob) => {
        if (!active || controller.signal.aborted) {
          return
        }
        createdUrl = URL.createObjectURL(blob)
        setLoadState({
          requestKey,
          status: 'loaded',
          blobUrl: createdUrl,
          errorText: null,
        })
      })
      .catch(() => {
        if (!active || controller.signal.aborted) {
          return
        }
        setLoadState({
          requestKey,
          status: 'error',
          blobUrl: null,
          errorText: '图片加载失败或无访问权限',
        })
      })

    return () => {
      active = false
      controller.abort()
      if (createdUrl !== null) {
        URL.revokeObjectURL(createdUrl)
      }
    }
  }, [fetchAsset, fileId, requestKey])

  const canFetch = Boolean(fileId && fetchAsset)
  const effectiveState = loadState?.requestKey === requestKey ? loadState : null
  const isLoading = canFetch && effectiveState === null
  const blobUrl = canFetch && effectiveState?.status === 'loaded' ? effectiveState.blobUrl : null
  const errorText = !canFetch ? (fileId ? '未配置图片鉴权读取器' : '图片编号无效') : (effectiveState?.errorText ?? null)

  return (
    <NodeViewWrapper
      as="figure"
      data-testid={`rich-text-image-${fileId}`}
      className="my-3 flex flex-col gap-1.5 rounded-lg border border-separator bg-surface-secondary p-2"
    >
      <div className="relative flex min-h-20 items-center justify-center overflow-hidden rounded-md bg-surface">
        {isLoading ? (
          <div className="flex items-center gap-2 py-8 text-xs text-muted">
            <Spinner size="sm" />
            <span>正在加载图片…</span>
          </div>
        ) : blobUrl !== null ? (
          <img
            src={blobUrl}
            alt={alt}
            className="max-h-[420px] max-w-full rounded-md object-contain"
            data-file-id={fileId}
          />
        ) : (
          <div className="flex flex-col items-center gap-2 py-6 text-xs text-danger">
            <div className="flex items-center gap-1.5">
              <AlertCircle className="size-4" aria-hidden="true" />
              <span>{errorText ?? '图片暂不可用'}</span>
            </div>
            {fetchAsset && fileId ? (
              <Button
                size="sm"
                variant="outline"
                onPress={() => {
                  setReloadSeed((prev) => prev + 1)
                }}
              >
                重试加载
              </Button>
            ) : null}
          </div>
        )}
      </div>

      <figcaption className="flex items-center justify-between gap-2 px-1 text-xs text-muted">
        <span className="truncate">{alt}</span>
        {!readOnly ? (
          <Button
            isIconOnly
            size="sm"
            variant="ghost"
            aria-label="删除图片"
            onPress={() => {
              deleteNode()
            }}
          >
            <Trash2 className="size-3.5 text-danger" aria-hidden="true" />
          </Button>
        ) : null}
      </figcaption>
    </NodeViewWrapper>
  )
}

function FileAttachmentNodeView({ node, deleteNode }: ReactNodeViewProps) {
  const { fetchAsset, readOnly } = useContext(RichTextAssetContext)
  const fileId = typeof node.attrs.fileId === 'string' ? node.attrs.fileId : ''
  const name = typeof node.attrs.name === 'string' && node.attrs.name.trim() ? node.attrs.name.trim() : '公告附件'

  const [isDownloading, setIsDownloading] = useState(false)
  const [downloadError, setDownloadError] = useState<string | null>(null)

  const handleDownload = async () => {
    if (!fileId || !fetchAsset || isDownloading) {
      return
    }
    setDownloadError(null)
    setIsDownloading(true)
    try {
      const blob = await fetchAsset(fileId)
      triggerBlobDownload(blob, name)
    } catch {
      setDownloadError('附件下载失败，请稍后重试')
    } finally {
      setIsDownloading(false)
    }
  }

  return (
    <NodeViewWrapper
      as="div"
      data-testid={`rich-text-attachment-${fileId}`}
      className="my-2.5 flex flex-col gap-1 rounded-lg border border-separator bg-surface-secondary px-3 py-2.5"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex min-w-0 items-center gap-2">
          <span
            aria-hidden="true"
            className="flex size-7 shrink-0 items-center justify-center rounded-md bg-accent-soft text-accent-soft-foreground"
          >
            <Paperclip className="size-3.5" />
          </span>
          <span className="truncate text-sm font-medium text-foreground" title={name}>
            {name}
          </span>
        </div>

        <div className="flex shrink-0 items-center gap-1.5">
          {fetchAsset ? (
            <Button
              size="sm"
              variant="outline"
              isPending={isDownloading}
              aria-label={`下载附件：${name}`}
              onPress={() => {
                void handleDownload()
              }}
            >
              <Download className="size-3.5" aria-hidden="true" />
              下载附件
            </Button>
          ) : null}
          {!readOnly ? (
            <Button
              isIconOnly
              size="sm"
              variant="ghost"
              aria-label={`删除附件：${name}`}
              onPress={() => {
                deleteNode()
              }}
            >
              <Trash2 className="size-3.5 text-danger" aria-hidden="true" />
            </Button>
          ) : null}
        </div>
      </div>

      {downloadError !== null ? (
        <p role="alert" className="text-xs text-danger">
          {downloadError}
        </p>
      ) : null}
    </NodeViewWrapper>
  )
}

export const SystemImageNode = Node.create({
  name: 'image',
  group: 'block',
  atom: true,
  draggable: true,
  selectable: true,

  addAttributes() {
    return {
      fileId: {
        default: null,
        parseHTML: (element: HTMLElement) => element.getAttribute('data-file-id'),
        renderHTML: (attributes: Record<string, unknown>) =>
          typeof attributes.fileId === 'string' ? { 'data-file-id': attributes.fileId } : {},
      },
      alt: {
        default: null,
        parseHTML: (element: HTMLElement) => element.getAttribute('data-alt'),
        renderHTML: (attributes: Record<string, unknown>) =>
          typeof attributes.alt === 'string' ? { 'data-alt': attributes.alt } : {},
      },
    }
  },

  parseHTML() {
    return [{ tag: 'figure[data-rich-text-image="true"][data-file-id]' }]
  },

  renderHTML({ HTMLAttributes }) {
    return ['figure', mergeAttributes({ 'data-rich-text-image': 'true' }, HTMLAttributes)]
  },

  addNodeView() {
    return ReactNodeViewRenderer(AuthenticatedImageNodeView)
  },
})

export const FileAttachmentNode = Node.create({
  name: 'fileAttachment',
  group: 'block',
  atom: true,
  draggable: true,
  selectable: true,

  addAttributes() {
    return {
      fileId: {
        default: null,
        parseHTML: (element: HTMLElement) => element.getAttribute('data-file-id'),
        renderHTML: (attributes: Record<string, unknown>) =>
          typeof attributes.fileId === 'string' ? { 'data-file-id': attributes.fileId } : {},
      },
      name: {
        default: '',
        parseHTML: (element: HTMLElement) => element.getAttribute('data-name') ?? '',
        renderHTML: (attributes: Record<string, unknown>) =>
          typeof attributes.name === 'string' ? { 'data-name': attributes.name } : {},
      },
    }
  },

  parseHTML() {
    return [{ tag: 'div[data-rich-text-attachment="true"][data-file-id]' }]
  },

  renderHTML({ HTMLAttributes }) {
    return ['div', mergeAttributes({ 'data-rich-text-attachment': 'true' }, HTMLAttributes)]
  },

  addNodeView() {
    return ReactNodeViewRenderer(FileAttachmentNodeView)
  },
})
