import { Alert, Button, Input, Modal, Spinner } from '@heroui/react'
import { useQueryClient } from '@tanstack/react-query'
import { ImagePlus, Palette, Trash2 } from 'lucide-react'
import { useCallback, useMemo, useState } from 'react'
import { FileTrigger } from 'react-aria-components'

import {
  ReportBrandSettingItemThemePreset,
  type ReportBrandSettingItem,
  type ReportBrandStyle,
} from '@/api/generated/model'
import {
  downloadAnalysisReportBrandLogo,
  downloadAnalysisReportStagedImage,
  getGetAnalysisReportBrandSettingsQueryKey,
  useGetAnalysisReportBrandSettings,
  useUpdateAnalysisReportBrandSettings,
  useUploadAnalysisReportImage,
} from '@/api/generated/react-query/analysis/analysis'
import { FormField } from '@/components/common/FormField'
import { ProSelect, type ProSelectOption } from '@/components/common/ProSelect'
import type { RichTextAssetFetcher } from '@/components/common/rich-text/types'
import {
  BRAND_THEME_PRESET_LABELS,
  ReportBrandBanner,
  ReportBrandFooter,
} from '@/features/analysis-deliverables/components/ReportBrandBanner'
import { formatDeliverableError } from '@/features/analysis-deliverables/utils/errors'
import { withTenantQueryKey } from '@/lib/query-client'

const THEME_PRESET_OPTIONS: readonly ProSelectOption[] = [
  {
    value: ReportBrandSettingItemThemePreset.classic,
    label: `${BRAND_THEME_PRESET_LABELS.classic ?? '经典商务'}（标准左色条）`,
  },
  {
    value: ReportBrandSettingItemThemePreset.executive,
    label: `${BRAND_THEME_PRESET_LABELS.executive ?? '高管简报'}（定制浅底页眉）`,
  },
  {
    value: ReportBrandSettingItemThemePreset.minimal,
    label: `${BRAND_THEME_PRESET_LABELS.minimal ?? '极简留白'}（极简底线风格）`,
  },
]

export interface ReportBrandSettingsModalProps {
  isOpen: boolean
  tenantId: string | null
  onClose: () => void
  onUpdated?: (item: ReportBrandSettingItem) => void
}

function BrandSettingsEditor({
  initial,
  tenantId,
  onClose,
  onUpdated,
}: {
  initial: ReportBrandSettingItem
  tenantId: string | null
  onClose: () => void
  onUpdated?: (item: ReportBrandSettingItem) => void
}) {
  const queryClient = useQueryClient()
  const updateMutation = useUpdateAnalysisReportBrandSettings()
  const uploadMutation = useUploadAnalysisReportImage()

  const [headerTitle, setHeaderTitle] = useState(initial.header_title ?? '')
  const [headerSubtitle, setHeaderSubtitle] = useState(initial.header_subtitle ?? '')
  const [footerText, setFooterText] = useState(initial.footer_text ?? '')
  const [themePreset, setThemePreset] = useState<ReportBrandSettingItemThemePreset>(
    initial.theme_preset ?? ReportBrandSettingItemThemePreset.classic,
  )
  const [accentColor, setAccentColor] = useState(initial.accent_color ?? '#1D4ED8')
  const [headerBgColor, setHeaderBgColor] = useState(initial.header_bg_color ?? '#F8FAFC')
  const [logoFileId, setLogoFileId] = useState<string | null>(initial.logo_file_id ?? null)
  const [stagedLogoIds, setStagedLogoIds] = useState<ReadonlySet<string>>(() => new Set())
  const [errorMsg, setErrorMsg] = useState<string | null>(null)

  const canEdit = Boolean(initial.can_edit)

  const previewStyle = useMemo<ReportBrandStyle>(
    () => ({
      header_title: headerTitle.trim() || '租户分析报告页眉预览',
      header_subtitle: headerSubtitle.trim() || null,
      footer_text: footerText.trim() || null,
      theme_preset: themePreset,
      accent_color: accentColor,
      header_bg_color: headerBgColor,
      logo_file_id: logoFileId,
    }),
    [accentColor, footerText, headerBgColor, headerSubtitle, headerTitle, logoFileId, themePreset],
  )

  const fetchPreviewLogo = useCallback<RichTextAssetFetcher>(
    async (fileId, signal) => {
      if (stagedLogoIds.has(fileId)) {
        const res = await downloadAnalysisReportStagedImage(fileId, { signal })
        if (res.status === 200) return res.data
      }
      const res = await downloadAnalysisReportBrandLogo(undefined, { signal })
      if (res.status === 200) return res.data
      const fallback = await downloadAnalysisReportStagedImage(fileId, { signal })
      if (fallback.status === 200) return fallback.data
      throw new Error('加载品牌 Logo 失败')
    },
    [stagedLogoIds],
  )

  const handleUploadLogoFile = async (file: File) => {
    setErrorMsg(null)
    try {
      const res = await uploadMutation.mutateAsync({ data: { file } })
      if (res.status === 200) {
        setLogoFileId(res.data.file_id)
        setStagedLogoIds((prev) => new Set(prev).add(res.data.file_id))
      }
    } catch (error) {
      setErrorMsg(formatDeliverableError(error, '上传品牌 Logo 失败，请确认文件为 PNG/JPG/WEBP/GIF 图片'))
    }
  }

  const handleSave = async () => {
    if (!canEdit) return
    if (!/^#[0-9a-fA-F]{6}$/.test(accentColor.trim()) || !/^#[0-9a-fA-F]{6}$/.test(headerBgColor.trim())) {
      setErrorMsg('配色必须为标准 6 位十六进制颜色值，例如 #1D4ED8')
      return
    }
    setErrorMsg(null)
    try {
      const res = await updateMutation.mutateAsync({
        data: {
          version: initial.version ?? 1,
          header_title: headerTitle.trim() || null,
          header_subtitle: headerSubtitle.trim() || null,
          footer_text: footerText.trim() || null,
          theme_preset: themePreset,
          accent_color: accentColor.trim(),
          header_bg_color: headerBgColor.trim(),
          logo_file_id: logoFileId,
        },
      })
      if (res.status === 200) {
        await queryClient.invalidateQueries({
          queryKey: withTenantQueryKey(getGetAnalysisReportBrandSettingsQueryKey(), tenantId),
        })
        await queryClient.invalidateQueries({ queryKey: ['/api/v1/tenant/analysis/reports/brand-settings'] })
        onUpdated?.(res.data)
        onClose()
      }
    } catch (error) {
      setErrorMsg(formatDeliverableError(error, '保存租户品牌样式失败，若提示版本冲突请刷新后重试'))
    }
  }

  return (
    <>
      <Modal.Body className="flex min-h-0 flex-1 flex-col gap-3.5 overflow-y-auto overscroll-contain">
        {!canEdit ? (
          <Alert status="accent">
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Description>
                当前账号仅可预览租户报告品牌样式，如需修改请联系具备报告管理权限的成员。
              </Alert.Description>
            </Alert.Content>
          </Alert>
        ) : null}

        {errorMsg ? (
          <Alert status="danger">
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Description>{errorMsg}</Alert.Description>
            </Alert.Content>
          </Alert>
        ) : null}

        <div className="flex flex-col gap-2">
          <span className="text-xs font-medium text-muted">实时页眉与页脚预览</span>
          <ReportBrandBanner
            brandStyle={previewStyle}
            fetchLogoAsset={fetchPreviewLogo}
            testId="brand-settings-preview"
          />
          <ReportBrandFooter brandStyle={previewStyle} testId="brand-settings-footer-preview" />
        </div>

        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          <FormField htmlFor="brand-header-title" label="品牌页眉主标题">
            <Input
              id="brand-header-title"
              value={headerTitle}
              maxLength={120}
              disabled={!canEdit || updateMutation.isPending}
              placeholder="例如：星海集团经营分析部"
              onChange={(e) => {
                setHeaderTitle(e.target.value)
              }}
            />
          </FormField>

          <FormField htmlFor="brand-header-subtitle" label="品牌页眉副标题">
            <Input
              id="brand-header-subtitle"
              value={headerSubtitle}
              maxLength={200}
              disabled={!canEdit || updateMutation.isPending}
              placeholder="例如：内部经营复盘 · 机密受控"
              onChange={(e) => {
                setHeaderSubtitle(e.target.value)
              }}
            />
          </FormField>
        </div>

        <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
          <FormField htmlFor="brand-theme-preset" label="排版主题预设">
            <ProSelect
              id="brand-theme-preset"
              aria-label="排版主题预设"
              value={themePreset}
              options={THEME_PRESET_OPTIONS}
              disabled={!canEdit || updateMutation.isPending}
              onChange={(val) => {
                if (
                  val === ReportBrandSettingItemThemePreset.classic ||
                  val === ReportBrandSettingItemThemePreset.executive ||
                  val === ReportBrandSettingItemThemePreset.minimal
                ) {
                  setThemePreset(val)
                }
              }}
            />
          </FormField>

          <FormField htmlFor="brand-accent-color" label="主题强调色（HEX）">
            <Input
              id="brand-accent-color"
              value={accentColor}
              maxLength={7}
              disabled={!canEdit || updateMutation.isPending}
              placeholder="#1D4ED8"
              onChange={(e) => {
                setAccentColor(e.target.value)
              }}
            />
          </FormField>

          <FormField htmlFor="brand-header-bg-color" label="页眉背景色（HEX）">
            <Input
              id="brand-header-bg-color"
              value={headerBgColor}
              maxLength={7}
              disabled={!canEdit || updateMutation.isPending}
              placeholder="#F8FAFC"
              onChange={(e) => {
                setHeaderBgColor(e.target.value)
              }}
            />
          </FormField>
        </div>

        <FormField htmlFor="brand-footer-text" label="报告页脚声明">
          <Input
            id="brand-footer-text"
            value={footerText}
            maxLength={200}
            disabled={!canEdit || updateMutation.isPending}
            placeholder="例如：本报告由受控数据分析平台生成，仅供授权人员审阅"
            onChange={(e) => {
              setFooterText(e.target.value)
            }}
          />
        </FormField>

        <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-separator bg-surface-secondary px-3 py-2.5">
          <div className="min-w-0">
            <p className="text-xs font-medium text-foreground">受控品牌 Logo（仅 PNG/JPG/WEBP/GIF）</p>
            <p className="text-[11px] text-muted">
              {logoFileId
                ? `已绑定受控图片 ${logoFileId.slice(0, 8)}…`
                : '尚未上传品牌 Logo；静态封版时自动冻结当前版本'}
            </p>
          </div>
          {canEdit ? (
            <div className="flex items-center gap-2">
              <FileTrigger
                acceptedFileTypes={['image/png', 'image/jpeg', 'image/webp', 'image/gif']}
                onSelect={(fileList) => {
                  const first = fileList?.[0]
                  if (first) {
                    void handleUploadLogoFile(first)
                  }
                }}
              >
                <Button type="button" size="sm" variant="outline" isPending={uploadMutation.isPending}>
                  <ImagePlus className="size-3.5" aria-hidden="true" />
                  {logoFileId ? '更换 Logo' : '上传 Logo'}
                </Button>
              </FileTrigger>
              {logoFileId ? (
                <Button
                  type="button"
                  size="sm"
                  variant="ghost"
                  onPress={() => {
                    setLogoFileId(null)
                  }}
                >
                  <Trash2 className="size-3.5 text-danger" aria-hidden="true" />
                  移除
                </Button>
              ) : null}
            </div>
          ) : null}
        </div>
      </Modal.Body>

      <Modal.Footer className="shrink-0">
        <Button type="button" variant="outline" isDisabled={updateMutation.isPending} onPress={onClose}>
          关闭
        </Button>
        {canEdit ? (
          <Button
            type="button"
            variant="primary"
            data-testid="save-brand-settings-btn"
            isPending={updateMutation.isPending}
            onPress={() => {
              void handleSave()
            }}
          >
            保存品牌样式
          </Button>
        ) : null}
      </Modal.Footer>
    </>
  )
}

export function ReportBrandSettingsModal({ isOpen, tenantId, onClose, onUpdated }: ReportBrandSettingsModalProps) {
  const settingsQuery = useGetAnalysisReportBrandSettings({
    query: {
      enabled: isOpen,
      queryKey: withTenantQueryKey(getGetAnalysisReportBrandSettingsQueryKey(), tenantId),
    },
  })

  const data = settingsQuery.data?.status === 200 ? settingsQuery.data.data : null

  return (
    <Modal.Backdrop
      isOpen={isOpen}
      onOpenChange={(open) => {
        if (!open) onClose()
      }}
    >
      <Modal.Container placement="center" size="lg">
        <Modal.Dialog className="max-h-[85vh]">
          <Modal.CloseTrigger />
          <Modal.Header className="shrink-0">
            <Modal.Icon className="bg-accent-soft text-accent-soft-foreground">
              <Palette className="size-5" aria-hidden="true" />
            </Modal.Icon>
            <div className="min-w-0 flex-1">
              <Modal.Heading>租户报告品牌样式配置</Modal.Heading>
              <p className="mt-0.5 text-xs text-muted">
                配置全租户协作报告与导出文档的统一页眉、配色主题、受控 Logo
                与页脚声明；静态封版后历史快照不受后续样式修改影响。
              </p>
            </div>
          </Modal.Header>

          {settingsQuery.isLoading || !data ? (
            <Modal.Body className="flex items-center justify-center gap-2 py-10 text-xs text-muted">
              <Spinner size="sm" />
              <span>正在加载品牌样式配置…</span>
            </Modal.Body>
          ) : (
            <BrandSettingsEditor
              key={`${String(data.version ?? 1)}:${data.updated_at ?? 'init'}`}
              initial={data}
              tenantId={tenantId}
              onClose={onClose}
              onUpdated={onUpdated}
            />
          )}
        </Modal.Dialog>
      </Modal.Container>
    </Modal.Backdrop>
  )
}
