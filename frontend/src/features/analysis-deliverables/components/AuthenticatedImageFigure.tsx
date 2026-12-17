import { Button, Spinner } from '@heroui/react'
import { AlertCircle, ImageOff } from 'lucide-react'
import { useEffect, useState } from 'react'

import type { RichTextAssetFetcher } from '@/components/common/rich-text/types'

export interface AuthenticatedImageFigureProps {
  fileId: string | null | undefined
  alt?: string | null
  caption?: string | null
  fetchAsset?: RichTextAssetFetcher
  className?: string
  imageClassName?: string
  testId?: string
  emptyLabel?: string
}

interface ImageLoadState {
  readonly requestKey: string
  readonly status: 'loaded' | 'error'
  readonly blobUrl: string | null
  readonly errorText: string | null
}

/**
 * 受控鉴权图片渲染容器：
 * 严禁使用未鉴权裸链或外链 URL，统一通过受控 Blob 读取器获取后创建临时 ObjectURL，并在卸载或切换时立即 revokeObjectURL。
 */
export function AuthenticatedImageFigure({
  fileId,
  alt,
  caption,
  fetchAsset,
  className = '',
  imageClassName = 'max-h-[420px] max-w-full rounded-md object-contain',
  testId,
  emptyLabel = '尚未上传受控图片',
}: AuthenticatedImageFigureProps) {
  const cleanFileId = fileId?.trim() ?? ''
  const resolvedAlt = alt?.trim() || '分析报告图片'
  const [reloadSeed, setReloadSeed] = useState(0)
  const requestKey = `${cleanFileId}:${String(reloadSeed)}`
  const [loadState, setLoadState] = useState<ImageLoadState | null>(null)

  useEffect(() => {
    if (!cleanFileId || !fetchAsset) {
      return
    }
    const controller = new AbortController()
    let active = true
    let createdUrl: string | null = null

    void fetchAsset(cleanFileId, controller.signal)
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
          errorText: '受控图片加载失败、票据已失效或无访问权限',
        })
      })

    return () => {
      active = false
      controller.abort()
      if (createdUrl !== null) {
        URL.revokeObjectURL(createdUrl)
      }
    }
  }, [cleanFileId, fetchAsset, requestKey])

  if (!cleanFileId) {
    return (
      <div
        role="status"
        data-testid={testId}
        className={`flex flex-col items-center justify-center gap-2 rounded-md border border-dashed border-separator bg-surface-secondary px-4 py-8 text-center text-xs text-muted ${className}`.trim()}
      >
        <ImageOff className="size-5" aria-hidden="true" />
        <span>{emptyLabel}</span>
      </div>
    )
  }

  const canFetch = Boolean(fetchAsset)
  const effectiveState = loadState?.requestKey === requestKey ? loadState : null
  const isLoading = canFetch && effectiveState === null
  const blobUrl = canFetch && effectiveState?.status === 'loaded' ? effectiveState.blobUrl : null
  const errorText = !canFetch ? '当前视图未获得图片读取凭证' : (effectiveState?.errorText ?? null)

  return (
    <figure
      data-testid={testId ?? `authenticated-image-${cleanFileId}`}
      className={`flex flex-col gap-2 rounded-lg border border-separator bg-surface-secondary p-2.5 ${className}`.trim()}
    >
      <div className="relative flex min-h-24 items-center justify-center overflow-hidden rounded-md bg-surface p-2">
        {isLoading ? (
          <div className="flex items-center gap-2 py-8 text-xs text-muted">
            <Spinner size="sm" />
            <span>正在加载受控图片…</span>
          </div>
        ) : blobUrl !== null ? (
          <img src={blobUrl} alt={resolvedAlt} className={imageClassName} data-file-id={cleanFileId} />
        ) : (
          <div className="flex flex-col items-center gap-2 py-6 text-xs text-danger">
            <div className="flex items-center gap-1.5">
              <AlertCircle className="size-4 shrink-0" aria-hidden="true" />
              <span>{errorText ?? '图片暂不可用'}</span>
            </div>
            {canFetch ? (
              <Button
                type="button"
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

      {caption?.trim() || resolvedAlt ? (
        <figcaption className="flex flex-wrap items-center justify-between gap-2 px-1 text-xs text-muted">
          <span>{caption?.trim() || resolvedAlt}</span>
        </figcaption>
      ) : null}
    </figure>
  )
}
