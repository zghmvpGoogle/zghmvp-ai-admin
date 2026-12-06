export type TiptapDocJSON = Record<string, unknown>

export const DEFAULT_EMPTY_TIPTAP_DOC: TiptapDocJSON = {
  type: 'doc',
  content: [{ type: 'paragraph' }],
}

export interface RichTextUploadedAsset {
  readonly file_id: string
  readonly original_name: string
  readonly mime_type: string
  readonly size_bytes: number
}

export type RichTextAssetFetcher = (fileId: string, signal?: AbortSignal) => Promise<Blob>

export type RichTextUploadHandler = (file: File) => Promise<RichTextUploadedAsset>
