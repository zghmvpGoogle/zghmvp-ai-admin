import { FileCategory, FileListSort, FileStatus } from '@/api/generated/model'
import type { ProChipColor, ProStatusTone } from '@/components/common/ProChip'

export const FILE_PERMISSIONS = {
  read: 'file:item:read',
  upload: 'file:item:upload',
} as const

export const FILES_DEFAULT_PAGE = 1
export const FILES_DEFAULT_PAGE_SIZE = 20
export const FILES_MAX_PAGE_SIZE = 100
export const FILES_PAGE_SIZE_OPTIONS = [10, 20, 50, 100] as const

export const FILE_CATEGORY_LABELS: Readonly<Record<FileCategory, string>> = {
  [FileCategory.export]: '导出文件',
  [FileCategory.staged_upload]: '暂存上传',
  [FileCategory.announcement_asset]: '公告附件',
  [FileCategory.business_attachment]: '业务附件',
  [FileCategory.ai_attachment]: 'AI 附件',
}

export interface FileStatusMeta {
  readonly label: string
  readonly dotTone: ProStatusTone
  readonly chipTone: ProChipColor
}

export const FILE_STATUS_META: Readonly<Record<FileStatus, FileStatusMeta>> = {
  [FileStatus.staged]: {
    label: '暂存中',
    dotTone: 'warning',
    chipTone: 'warning',
  },
  [FileStatus.bound]: {
    label: '已绑定',
    dotTone: 'success',
    chipTone: 'success',
  },
  [FileStatus.deleted]: {
    label: '待清理',
    dotTone: 'danger',
    chipTone: 'danger',
  },
  [FileStatus.purged]: {
    label: '已清理',
    dotTone: 'muted',
    chipTone: 'default',
  },
}

export const DEFAULT_FILES_SORT: FileListSort = FileListSort.created_at_desc
