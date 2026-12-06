export {
  createRichTextExtensions,
  type CreateRichTextExtensionsOptions,
} from '@/components/common/rich-text/extensions'
export { RichTextEditor, type RichTextEditorProps } from '@/components/common/rich-text/RichTextEditor'
export { RichTextView, type RichTextViewProps } from '@/components/common/rich-text/RichTextView'
export {
  DEFAULT_EMPTY_TIPTAP_DOC,
  type RichTextAssetFetcher,
  type RichTextUploadedAsset,
  type RichTextUploadHandler,
  type TiptapDocJSON,
} from '@/components/common/rich-text/types'
export {
  ALLOWED_LINK_PROTOCOLS,
  isAllowedRichTextUri,
  MAX_RICH_TEXT_CHARACTERS,
  normalizeDocForEditor,
  serializeEditorDocForBackend,
  stripDisallowedPastedImages,
  validateRichTextLinkHref,
  WORD_LOCAL_IMAGE_PASTE_NOTICE,
  type LinkHrefValidationResult,
} from '@/components/common/rich-text/validation'
