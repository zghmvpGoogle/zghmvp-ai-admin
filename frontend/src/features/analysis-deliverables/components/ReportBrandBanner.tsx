import { useEffect, useState } from 'react'

import type { ReportBrandStyle } from '@/api/generated/model'
import type { RichTextAssetFetcher } from '@/components/common/rich-text/types'

export const BRAND_THEME_PRESET_LABELS: Readonly<Record<string, string>> = {
  classic: '经典商务',
  executive: '高管简报',
  minimal: '极简留白',
}

function isSafeHexColor(value: string | null | undefined): value is string {
  return typeof value === 'string' && /^#[0-9a-fA-F]{6}$/.test(value.trim())
}

export interface ReportBrandBannerProps {
  brandStyle: ReportBrandStyle | null | undefined
  fetchLogoAsset?: RichTextAssetFetcher
  testId?: string
}

/**
 * 企业级报告品牌页眉：
 * 依据租户配置或快照冻结的 brand_style 展示品牌页眉、副标题、受控鉴权 Logo 与预设主题色条。
 */
export function ReportBrandBanner({
  brandStyle,
  fetchLogoAsset,
  testId = 'report-brand-banner',
}: ReportBrandBannerProps) {
  const logoFileId = brandStyle?.logo_file_id?.trim() ?? ''
  const [logoState, setLogoState] = useState<{ fileId: string; url: string } | null>(null)

  useEffect(() => {
    if (!logoFileId || !fetchLogoAsset) {
      return
    }
    const controller = new AbortController()
    let active = true
    let createdUrl: string | null = null

    void fetchLogoAsset(logoFileId, controller.signal)
      .then((blob) => {
        if (!active || controller.signal.aborted) {
          return
        }
        createdUrl = URL.createObjectURL(blob)
        setLogoState({ fileId: logoFileId, url: createdUrl })
      })
      .catch(() => {
        if (!active || controller.signal.aborted) {
          return
        }
        setLogoState(null)
      })

    return () => {
      active = false
      controller.abort()
      if (createdUrl !== null) {
        URL.revokeObjectURL(createdUrl)
      }
    }
  }, [fetchLogoAsset, logoFileId])

  if (!brandStyle) {
    return null
  }
  const hasContent =
    Boolean(brandStyle.header_title?.trim()) || Boolean(brandStyle.header_subtitle?.trim()) || Boolean(logoFileId)
  if (!hasContent) {
    return null
  }

  const accentColor = isSafeHexColor(brandStyle.accent_color) ? brandStyle.accent_color : undefined
  const headerBg = isSafeHexColor(brandStyle.header_bg_color) ? brandStyle.header_bg_color : undefined
  const preset = brandStyle.theme_preset ?? 'classic'
  const logoUrl = logoState?.fileId === logoFileId ? logoState.url : null

  return (
    <div
      data-testid={testId}
      style={{
        ...(accentColor ? { borderLeftColor: accentColor } : {}),
        ...(preset === 'executive' && headerBg ? { backgroundColor: headerBg } : {}),
      }}
      className={`flex flex-wrap items-center justify-between gap-3 rounded-lg border border-separator bg-surface px-4 py-3 ${
        preset === 'minimal' ? 'border-b-2' : 'border-l-4'
      }`}
    >
      <div className="flex min-w-0 items-center gap-3">
        {logoUrl ? (
          <img
            src={logoUrl}
            alt={brandStyle.header_title?.trim() || '品牌标识'}
            data-testid={`${testId}-logo`}
            className="h-9 max-w-[140px] shrink-0 rounded-sm object-contain"
          />
        ) : null}
        <div className="min-w-0">
          {brandStyle.header_title?.trim() ? (
            <p className="truncate text-sm font-semibold text-foreground">{brandStyle.header_title.trim()}</p>
          ) : null}
          {brandStyle.header_subtitle?.trim() ? (
            <p className="truncate text-xs text-muted">{brandStyle.header_subtitle.trim()}</p>
          ) : null}
        </div>
      </div>

      <span className="rounded-sm border border-separator bg-surface-secondary px-2 py-0.5 text-[11px] text-muted">
        {BRAND_THEME_PRESET_LABELS[preset] ?? '经典商务'}
      </span>
    </div>
  )
}

export function ReportBrandFooter({
  brandStyle,
  testId = 'report-brand-footer',
}: {
  brandStyle: ReportBrandStyle | null | undefined
  testId?: string
}) {
  const footerText = brandStyle?.footer_text?.trim()
  if (!footerText) {
    return null
  }
  return (
    <div
      data-testid={testId}
      className="rounded-md border border-separator bg-surface-secondary px-3 py-2 text-center text-xs text-muted"
    >
      {footerText}
    </div>
  )
}
