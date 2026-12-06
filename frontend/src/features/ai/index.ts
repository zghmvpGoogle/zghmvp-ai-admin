export {
  AiAssistantSidebar,
  AiAssistantToggleButton,
  type AiAssistantSidebarProps,
  type AiAssistantToggleButtonProps,
} from '@/features/ai/components/AiAssistantSidebar'
export { AiConfirmationCard, type AiConfirmationCardProps } from '@/features/ai/components/AiConfirmationCard'
export { AiFill, type AiFillProps } from '@/features/ai/components/AiFill'
export { AiFilter, type AiFilterProps } from '@/features/ai/components/AiFilter'
export { AiMarkdown, type AiMarkdownProps } from '@/features/ai/components/AiMarkdown'
export { AiSender, type AiSenderProps } from '@/features/ai/components/AiSender'
export { AiSummary, type AiSummaryProps, type AiSummaryTargetProp } from '@/features/ai/components/AiSummary'
export {
  AiThoughtChain,
  type AiThoughtChainProps,
  type ThoughtStepItem,
  type ThoughtStepStatus,
} from '@/features/ai/components/AiThoughtChain'
export {
  AiWritingAssist,
  type AiWritingAssistApplyPayload,
  type AiWritingAssistProps,
} from '@/features/ai/components/AiWritingAssist'
export {
  PlatformAiProvidersPage,
  type PlatformAiProvidersPageProps,
} from '@/features/ai/components/PlatformAiProvidersPage'
export { TenantAiSettingsPage, type TenantAiSettingsPageProps } from '@/features/ai/components/TenantAiSettingsPage'
export {
  confirmationCardsReducer,
  deriveUiStatusFromPayload,
  executeConfirmationDecisionFlow,
  hasBlockingPendingConfirmations,
  type ConfirmationCardsAction,
  type ConfirmationCardsState,
  type ConfirmationCardUiStatus,
  type ManagedConfirmationCard,
  type SubmitConfirmationDecisionInput,
} from '@/features/ai/confirmation-state'
export {
  AI_CONTEXT_ROUTE_LABELS,
  AI_CONTEXT_ROUTE_SET,
  AI_CONTEXT_ROUTES,
  AI_PERMISSIONS,
  AI_PROVIDER_LABELS,
  AI_SCENE_META,
  AI_SCENE_ORDER,
  AI_TOOL_TITLES,
  AI_VOID_REASON_LABELS,
  AI_WRITING_MODE_META,
  CONNECTION_TEST_RESULT_META,
  formatAiErrorMessage,
  formatCnyAmount,
  formatVoidReason,
  getCurrentShanghaiMonth,
  resolveAiContextRouteFromPathname,
} from '@/features/ai/constants'
export {
  aiPageContextStore,
  createAiPageContextStore,
  toAiChatContextPayload,
  useAiPageContext,
  useAiSidebarOpen,
  type AiPageContextInput,
  type AiPageContextStoreState,
} from '@/features/ai/context-store'
export {
  getTenantScopedAiConversationsQueryKey,
  getTenantScopedAiSettingsQueryKey,
  getTenantScopedAiUsageQueryKey,
  useAiConversationsListQuery,
  usePlatformAiPromptVersionsQuery,
  usePlatformAiProvidersQuery,
  usePlatformAiSceneRoutesQuery,
  usePlatformAiUsageQuery,
  useTenantAiSettingsQuery,
  useTenantAiUsageQuery,
} from '@/features/ai/hooks'
export {
  GLOBAL_AI_SIDEBAR_ALLOWED_IMPORTERS,
  GLOBAL_AI_SIDEBAR_COMPONENT_NAMES,
  PAGE_AI_ALLOWED_IMPORTERS,
  PAGE_AI_COMPONENT_NAMES,
  SIGNED_FORBIDDEN_PAGE_AI_ROUTES,
} from '@/features/ai/page-ai-allowlist'
