export { Can, hasPermission, type CanProps } from '@/components/common/Can'
export { ExportDialog, type ExportDialogProps, type ExportDownloadPayload } from '@/components/common/ExportDialog'
export { FormField, type FormFieldProps } from '@/components/common/FormField'
export {
  applyServerValidationErrors,
  parseValidationDetail,
  type ApplyServerValidationErrorsOptions,
  type ApplyServerValidationErrorsResult,
  type NormalizedValidationFieldError,
} from '@/components/common/form-validation'
export { ProCheckbox, type ProCheckboxProps } from '@/components/common/ProCheckbox'
export {
  getCurrentShanghaiDateString,
  getCurrentShanghaiDateTimeString,
  getCurrentShanghaiMonthString,
  ProDateTimePicker,
  ProMonthPicker,
  type ProDateTimePickerProps,
  type ProMonthPickerProps,
} from '@/components/common/ProDateTimePicker'
export { ProNumberInput, type ProNumberInputProps } from '@/components/common/ProNumberInput'
export { ProRadioGroup, type ProRadioGroupProps, type ProRadioOption } from '@/components/common/ProRadioGroup'
export { ProSelect, type ProSelectOption, type ProSelectProps } from '@/components/common/ProSelect'
export {
  buildSidebarGroups,
  isSidebarPathActive,
  PLATFORM_SIDEBAR_GROUPS,
  SidebarTreeMenu,
  TENANT_SIDEBAR_GROUPS,
  type ResolvedSidebarGroup,
  type SidebarGroupDefinition,
  type SidebarTreeMenuProps,
  type SidebarWorkspace,
} from '@/components/common/SidebarTreeMenu'
export {
  ProChip,
  ProRowActions,
  ProStatusDot,
  ProTable,
  type ProChipColor,
  type ProRowActionItem,
  type ProStatusTone,
  type ProTableColumn,
  type ProTableColumnFixed,
  type ProTableDensity,
  type ProTablePaginationProps,
  type ProTableProps,
} from '@/components/common/ProTable'
export { useTableScrollPing, type TableScrollPingState } from '@/components/common/useTableScrollPing'
export { QueryFilter, type QueryFilterItem, type QueryFilterProps } from '@/components/common/QueryFilter'
export {
  ALLOWED_LINK_PROTOCOLS,
  DEFAULT_EMPTY_TIPTAP_DOC,
  isAllowedRichTextUri,
  MAX_RICH_TEXT_CHARACTERS,
  normalizeDocForEditor,
  RichTextEditor,
  RichTextView,
  serializeEditorDocForBackend,
  stripDisallowedPastedImages,
  validateRichTextLinkHref,
  WORD_LOCAL_IMAGE_PASTE_NOTICE,
  type LinkHrefValidationResult,
  type RichTextAssetFetcher,
  type RichTextEditorProps,
  type RichTextUploadedAsset,
  type RichTextUploadHandler,
  type RichTextViewProps,
  type TiptapDocJSON,
} from '@/components/common/rich-text'
export { SessionNotificationHost, type SessionNotificationHostProps } from '@/components/common/SessionNotificationHost'
export {
  HEALTH_READY_ENDPOINT,
  SYSTEM_MAINTENANCE_POLL_INTERVAL_MS,
  SystemMaintenanceOverlay,
  type SystemMaintenanceOverlayProps,
} from '@/components/common/SystemMaintenanceOverlay'
