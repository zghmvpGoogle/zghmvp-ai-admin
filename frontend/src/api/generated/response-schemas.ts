// 由 scripts/gen-msw.ts 从 backend/openapi.json 生成，禁止手改
import type { ZodType } from 'zod'

export type LazyZodSchema = () => ZodType | Promise<ZodType>
export type SuccessContract = 'no-content' | 'binary' | 'event-stream' | ZodType | LazyZodSchema

export interface OperationContract {
  readonly operationId: string
  readonly method: string
  readonly pathTemplate: string
  readonly pattern: RegExp
  readonly statuses: Readonly<Record<number, SuccessContract>>
}

const zodTagLoaded: Record<string, Record<string, unknown> | undefined> = {}
const zodTagModules: Record<string, Promise<Record<string, unknown>> | undefined> = {}

function resolveExportedSchema(tag: string, exportName: string, mod: Record<string, unknown>): ZodType {
  const schema = mod[exportName]
  if (!schema || typeof (schema as ZodType).safeParse !== 'function') {
    throw new Error(`契约校验模块 ${tag} 缺少导出 ${exportName}`)
  }
  return schema as ZodType
}

function loadZodSchema(
  tag: string,
  exportName: string,
  importer: () => Promise<Record<string, unknown>>,
): ZodType | Promise<ZodType> {
  const loaded = zodTagLoaded[tag]
  if (loaded) {
    return resolveExportedSchema(tag, exportName, loaded)
  }
  let modPromise = zodTagModules[tag]
  if (!modPromise) {
    modPromise = importer()
      .then((mod) => {
        zodTagLoaded[tag] = mod
        return mod
      })
      .catch((error: unknown) => {
        delete zodTagModules[tag]
        throw error
      })
    zodTagModules[tag] = modPromise
  }
  return modPromise.then((mod) => resolveExportedSchema(tag, exportName, mod))
}

const s = (tag: string, exportName: string, importer: () => Promise<Record<string, unknown>>): LazyZodSchema => () =>
  loadZodSchema(tag, exportName, importer)

const loadAiZod = (): Promise<Record<string, unknown>> => import('./zod/ai/ai.zod')
const loadAnnouncementsZod = (): Promise<Record<string, unknown>> => import('./zod/announcements/announcements.zod')
const loadApprovalsZod = (): Promise<Record<string, unknown>> => import('./zod/approvals/approvals.zod')
const loadAuditZod = (): Promise<Record<string, unknown>> => import('./zod/audit/audit.zod')
const loadDictionariesZod = (): Promise<Record<string, unknown>> => import('./zod/dictionaries/dictionaries.zod')
const loadFilesZod = (): Promise<Record<string, unknown>> => import('./zod/files/files.zod')
const loadGrantsZod = (): Promise<Record<string, unknown>> => import('./zod/grants/grants.zod')
const loadGroupsZod = (): Promise<Record<string, unknown>> => import('./zod/groups/groups.zod')
const loadHealthZod = (): Promise<Record<string, unknown>> => import('./zod/health/health.zod')
const loadNotificationsZod = (): Promise<Record<string, unknown>> => import('./zod/notifications/notifications.zod')
const loadOpsZod = (): Promise<Record<string, unknown>> => import('./zod/ops/ops.zod')
const loadOrgZod = (): Promise<Record<string, unknown>> => import('./zod/org/org.zod')
const loadPlansZod = (): Promise<Record<string, unknown>> => import('./zod/plans/plans.zod')
const loadPlatformZod = (): Promise<Record<string, unknown>> => import('./zod/platform/platform.zod')
const loadProfileZod = (): Promise<Record<string, unknown>> => import('./zod/profile/profile.zod')
const loadRolesZod = (): Promise<Record<string, unknown>> => import('./zod/roles/roles.zod')
const loadSessionZod = (): Promise<Record<string, unknown>> => import('./zod/session/session.zod')
const loadSettingsZod = (): Promise<Record<string, unknown>> => import('./zod/settings/settings.zod')
const loadSupportZod = (): Promise<Record<string, unknown>> => import('./zod/support/support.zod')
const loadTasksZod = (): Promise<Record<string, unknown>> => import('./zod/tasks/tasks.zod')
const loadTenantsZod = (): Promise<Record<string, unknown>> => import('./zod/tenants/tenants.zod')
const loadUsersZod = (): Promise<Record<string, unknown>> => import('./zod/users/users.zod')

export const operationContracts: readonly OperationContract[] = [
  { operationId: "listDelegatablePermissions", method: "GET", pathTemplate: "/api/v1/tenant/me/delegations/delegatable", pattern: /^\/api\/v1\/tenant\/me\/delegations\/delegatable$/, statuses: { 200: s("grants", "ListDelegatablePermissions200Response", loadGrantsZod) } },
  { operationId: "reorderDictionaryItems", method: "PUT", pathTemplate: "/api/v1/tenant/dictionaries/types/{type_id}/items/order", pattern: /^\/api\/v1\/tenant\/dictionaries\/types\/[^/]+\/items\/order$/, statuses: { 200: s("dictionaries", "ReorderDictionaryItems200Response", loadDictionariesZod) } },
  { operationId: "previewEmployeeTransfer", method: "POST", pathTemplate: "/api/v1/tenant/users/employees/{employee_id}/transfer/preview", pattern: /^\/api\/v1\/tenant\/users\/employees\/[^/]+\/transfer\/preview$/, statuses: { 200: s("users", "PreviewEmployeeTransfer200Response", loadUsersZod) } },
  { operationId: "createPlatformAiModel", method: "POST", pathTemplate: "/api/v1/platform/ai/providers/{provider_code}/models", pattern: /^\/api\/v1\/platform\/ai\/providers\/[^/]+\/models$/, statuses: { 201: s("ai", "CreatePlatformAiModel201Response", loadAiZod) } },
  { operationId: "testPlatformAiProvider", method: "POST", pathTemplate: "/api/v1/platform/ai/providers/{provider_code}/test", pattern: /^\/api\/v1\/platform\/ai\/providers\/[^/]+\/test$/, statuses: { 200: s("ai", "TestPlatformAiProvider200Response", loadAiZod) } },
  { operationId: "saveAiConfirmationDecision", method: "POST", pathTemplate: "/api/v1/tenant/ai/confirmations/{confirmation_id}/decision", pattern: /^\/api\/v1\/tenant\/ai\/confirmations\/[^/]+\/decision$/, statuses: { 200: s("ai", "SaveAiConfirmationDecision200Response", loadAiZod) } },
  { operationId: "streamAiChat", method: "POST", pathTemplate: "/api/v1/tenant/ai/conversations/{conversation_id}/chat", pattern: /^\/api\/v1\/tenant\/ai\/conversations\/[^/]+\/chat$/, statuses: { 200: 'event-stream' } },
  { operationId: "testTenantAiKey", method: "POST", pathTemplate: "/api/v1/tenant/ai/keys/{provider_code}/test", pattern: /^\/api\/v1\/tenant\/ai\/keys\/[^/]+\/test$/, statuses: { 200: s("ai", "TestTenantAiKey200Response", loadAiZod) } },
  { operationId: "createDictionaryItem", method: "POST", pathTemplate: "/api/v1/tenant/dictionaries/types/{type_id}/items", pattern: /^\/api\/v1\/tenant\/dictionaries\/types\/[^/]+\/items$/, statuses: { 201: s("dictionaries", "CreateDictionaryItem201Response", loadDictionariesZod) } },
  { operationId: "updateDictionaryTypeStatus", method: "POST", pathTemplate: "/api/v1/tenant/dictionaries/types/{type_id}/status", pattern: /^\/api\/v1\/tenant\/dictionaries\/types\/[^/]+\/status$/, statuses: { 200: s("dictionaries", "UpdateDictionaryTypeStatus200Response", loadDictionariesZod) } },
  { operationId: "revokeDelegation", method: "POST", pathTemplate: "/api/v1/tenant/grants/delegations/{delegation_id}/revoke", pattern: /^\/api\/v1\/tenant\/grants\/delegations\/[^/]+\/revoke$/, statuses: { 200: s("grants", "RevokeDelegation200Response", loadGrantsZod) } },
  { operationId: "applyPermissionTemplate", method: "POST", pathTemplate: "/api/v1/tenant/grants/templates/{template_id}/apply", pattern: /^\/api\/v1\/tenant\/grants\/templates\/[^/]+\/apply$/, statuses: { 200: s("grants", "ApplyPermissionTemplate200Response", loadGrantsZod) } },
  { operationId: "revokeMyDelegation", method: "POST", pathTemplate: "/api/v1/tenant/me/delegations/{delegation_id}/revoke", pattern: /^\/api\/v1\/tenant\/me\/delegations\/[^/]+\/revoke$/, statuses: { 200: s("grants", "RevokeMyDelegation200Response", loadGrantsZod) } },
  { operationId: "moveDepartment", method: "POST", pathTemplate: "/api/v1/tenant/org/departments/{department_id}/move", pattern: /^\/api\/v1\/tenant\/org\/departments\/[^/]+\/move$/, statuses: { 200: s("org", "MoveDepartment200Response", loadOrgZod) } },
  { operationId: "disableEmployee", method: "POST", pathTemplate: "/api/v1/tenant/users/employees/{employee_id}/disable", pattern: /^\/api\/v1\/tenant\/users\/employees\/[^/]+\/disable$/, statuses: { 200: s("users", "DisableEmployee200Response", loadUsersZod) } },
  { operationId: "enableEmployee", method: "POST", pathTemplate: "/api/v1/tenant/users/employees/{employee_id}/enable", pattern: /^\/api\/v1\/tenant\/users\/employees\/[^/]+\/enable$/, statuses: { 200: s("users", "EnableEmployee200Response", loadUsersZod) } },
  { operationId: "transferEmployee", method: "POST", pathTemplate: "/api/v1/tenant/users/employees/{employee_id}/transfer", pattern: /^\/api\/v1\/tenant\/users\/employees\/[^/]+\/transfer$/, statuses: { 200: s("users", "TransferEmployee200Response", loadUsersZod) } },
  { operationId: "downloadEmployeeExport", method: "GET", pathTemplate: "/api/v1/tenant/users/exports/{export_id}/file", pattern: /^\/api\/v1\/tenant\/users\/exports\/[^/]+\/file$/, statuses: { 200: 'binary' } },
  { operationId: "retryEmployeeExport", method: "POST", pathTemplate: "/api/v1/tenant/users/exports/{export_id}/retry", pattern: /^\/api\/v1\/tenant\/users\/exports\/[^/]+\/retry$/, statuses: { 202: s("users", "RetryEmployeeExport202Response", loadUsersZod) } },
  { operationId: "revokeTemporaryGrant", method: "POST", pathTemplate: "/api/v1/tenant/grants/temporary/{source_type}/{source_id}/revoke", pattern: /^\/api\/v1\/tenant\/grants\/temporary\/[^/]+\/[^/]+\/revoke$/, statuses: { 204: 'no-content' } },
  { operationId: "updatePlatformAiModel", method: "PATCH", pathTemplate: "/api/v1/platform/ai/models/{model_id}", pattern: /^\/api\/v1\/platform\/ai\/models\/[^/]+$/, statuses: { 200: s("ai", "UpdatePlatformAiModel200Response", loadAiZod) } },
  { operationId: "updatePlatformAiProvider", method: "PUT", pathTemplate: "/api/v1/platform/ai/providers/{provider_code}", pattern: /^\/api\/v1\/platform\/ai\/providers\/[^/]+$/, statuses: { 200: s("ai", "UpdatePlatformAiProvider200Response", loadAiZod) } },
  { operationId: "updatePlatformAiSceneRoute", method: "PUT", pathTemplate: "/api/v1/platform/ai/scene-routes/{scene}", pattern: /^\/api\/v1\/platform\/ai\/scene-routes\/[^/]+$/, statuses: { 200: s("ai", "UpdatePlatformAiSceneRoute200Response", loadAiZod) } },
  { operationId: "downloadPlatformAnnouncementStagedAsset", method: "GET", pathTemplate: "/api/v1/platform/announcements/assets/{file_id}", pattern: /^\/api\/v1\/platform\/announcements\/assets\/[^/]+$/, statuses: { 200: 'binary' } },
  { operationId: "deleteAiConversation", method: "DELETE", pathTemplate: "/api/v1/tenant/ai/conversations/{conversation_id}", pattern: /^\/api\/v1\/tenant\/ai\/conversations\/[^/]+$/, statuses: { 204: 'no-content' } },
  { operationId: "getAiConversation", method: "GET", pathTemplate: "/api/v1/tenant/ai/conversations/{conversation_id}", pattern: /^\/api\/v1\/tenant\/ai\/conversations\/[^/]+$/, statuses: { 200: s("ai", "GetAiConversation200Response", loadAiZod) } },
  { operationId: "deleteTenantAiKey", method: "DELETE", pathTemplate: "/api/v1/tenant/ai/keys/{provider_code}", pattern: /^\/api\/v1\/tenant\/ai\/keys\/[^/]+$/, statuses: { 204: 'no-content' } },
  { operationId: "updateTenantAiKey", method: "PUT", pathTemplate: "/api/v1/tenant/ai/keys/{provider_code}", pattern: /^\/api\/v1\/tenant\/ai\/keys\/[^/]+$/, statuses: { 200: s("ai", "UpdateTenantAiKey200Response", loadAiZod) } },
  { operationId: "resetTenantAiSceneRoute", method: "DELETE", pathTemplate: "/api/v1/tenant/ai/scene-routes/{scene}", pattern: /^\/api\/v1\/tenant\/ai\/scene-routes\/[^/]+$/, statuses: { 204: 'no-content' } },
  { operationId: "updateTenantAiSceneRoute", method: "PUT", pathTemplate: "/api/v1/tenant/ai/scene-routes/{scene}", pattern: /^\/api\/v1\/tenant\/ai\/scene-routes\/[^/]+$/, statuses: { 200: s("ai", "UpdateTenantAiSceneRoute200Response", loadAiZod) } },
  { operationId: "downloadAnnouncementStagedAsset", method: "GET", pathTemplate: "/api/v1/tenant/announcements/assets/{file_id}", pattern: /^\/api\/v1\/tenant\/announcements\/assets\/[^/]+$/, statuses: { 200: 'binary' } },
  { operationId: "deleteDictionaryItem", method: "DELETE", pathTemplate: "/api/v1/tenant/dictionaries/items/{item_id}", pattern: /^\/api\/v1\/tenant\/dictionaries\/items\/[^/]+$/, statuses: { 204: 'no-content' } },
  { operationId: "updateDictionaryItem", method: "PUT", pathTemplate: "/api/v1/tenant/dictionaries/items/{item_id}", pattern: /^\/api\/v1\/tenant\/dictionaries\/items\/[^/]+$/, statuses: { 200: s("dictionaries", "UpdateDictionaryItem200Response", loadDictionariesZod) } },
  { operationId: "deleteDictionaryType", method: "DELETE", pathTemplate: "/api/v1/tenant/dictionaries/types/{type_id}", pattern: /^\/api\/v1\/tenant\/dictionaries\/types\/[^/]+$/, statuses: { 204: 'no-content' } },
  { operationId: "getDictionaryType", method: "GET", pathTemplate: "/api/v1/tenant/dictionaries/types/{type_id}", pattern: /^\/api\/v1\/tenant\/dictionaries\/types\/[^/]+$/, statuses: { 200: s("dictionaries", "GetDictionaryType200Response", loadDictionariesZod) } },
  { operationId: "updateDictionaryType", method: "PUT", pathTemplate: "/api/v1/tenant/dictionaries/types/{type_id}", pattern: /^\/api\/v1\/tenant\/dictionaries\/types\/[^/]+$/, statuses: { 200: s("dictionaries", "UpdateDictionaryType200Response", loadDictionariesZod) } },
  { operationId: "deleteDenyRule", method: "DELETE", pathTemplate: "/api/v1/tenant/grants/deny-rules/{rule_id}", pattern: /^\/api\/v1\/tenant\/grants\/deny-rules\/[^/]+$/, statuses: { 204: 'no-content' } },
  { operationId: "deleteDirectGrant", method: "DELETE", pathTemplate: "/api/v1/tenant/grants/direct/{grant_id}", pattern: /^\/api\/v1\/tenant\/grants\/direct\/[^/]+$/, statuses: { 204: 'no-content' } },
  { operationId: "deleteSodRule", method: "DELETE", pathTemplate: "/api/v1/tenant/grants/sod-rules/{rule_id}", pattern: /^\/api\/v1\/tenant\/grants\/sod-rules\/[^/]+$/, statuses: { 204: 'no-content' } },
  { operationId: "updateSodRule", method: "PUT", pathTemplate: "/api/v1/tenant/grants/sod-rules/{rule_id}", pattern: /^\/api\/v1\/tenant\/grants\/sod-rules\/[^/]+$/, statuses: { 200: s("grants", "UpdateSodRule200Response", loadGrantsZod) } },
  { operationId: "deletePermissionTemplate", method: "DELETE", pathTemplate: "/api/v1/tenant/grants/templates/{template_id}", pattern: /^\/api\/v1\/tenant\/grants\/templates\/[^/]+$/, statuses: { 204: 'no-content' } },
  { operationId: "getPermissionTemplate", method: "GET", pathTemplate: "/api/v1/tenant/grants/templates/{template_id}", pattern: /^\/api\/v1\/tenant\/grants\/templates\/[^/]+$/, statuses: { 200: s("grants", "GetPermissionTemplate200Response", loadGrantsZod) } },
  { operationId: "updatePermissionTemplate", method: "PUT", pathTemplate: "/api/v1/tenant/grants/templates/{template_id}", pattern: /^\/api\/v1\/tenant\/grants\/templates\/[^/]+$/, statuses: { 200: s("grants", "UpdatePermissionTemplate200Response", loadGrantsZod) } },
  { operationId: "deleteDepartment", method: "DELETE", pathTemplate: "/api/v1/tenant/org/departments/{department_id}", pattern: /^\/api\/v1\/tenant\/org\/departments\/[^/]+$/, statuses: { 204: 'no-content' } },
  { operationId: "updateDepartment", method: "PUT", pathTemplate: "/api/v1/tenant/org/departments/{department_id}", pattern: /^\/api\/v1\/tenant\/org\/departments\/[^/]+$/, statuses: { 200: s("org", "UpdateDepartment200Response", loadOrgZod) } },
  { operationId: "deleteRoleAssignment", method: "DELETE", pathTemplate: "/api/v1/tenant/roles/assignments/{assignment_id}", pattern: /^\/api\/v1\/tenant\/roles\/assignments\/[^/]+$/, statuses: { 204: 'no-content' } },
  { operationId: "getEmployee", method: "GET", pathTemplate: "/api/v1/tenant/users/employees/{employee_id}", pattern: /^\/api\/v1\/tenant\/users\/employees\/[^/]+$/, statuses: { 200: s("users", "GetEmployee200Response", loadUsersZod) } },
  { operationId: "updateEmployee", method: "PUT", pathTemplate: "/api/v1/tenant/users/employees/{employee_id}", pattern: /^\/api\/v1\/tenant\/users\/employees\/[^/]+$/, statuses: { 200: s("users", "UpdateEmployee200Response", loadUsersZod) } },
  { operationId: "getEmployeeExport", method: "GET", pathTemplate: "/api/v1/tenant/users/exports/{export_id}", pattern: /^\/api\/v1\/tenant\/users\/exports\/[^/]+$/, statuses: { 200: s("users", "GetEmployeeExport200Response", loadUsersZod) } },
  { operationId: "listPendingAnnouncements", method: "GET", pathTemplate: "/api/v1/me/announcements/pending", pattern: /^\/api\/v1\/me\/announcements\/pending$/, statuses: { 200: s("announcements", "ListPendingAnnouncements200Response", loadAnnouncementsZod) } },
  { operationId: "markMyNotificationsRead", method: "POST", pathTemplate: "/api/v1/me/notifications/read", pattern: /^\/api\/v1\/me\/notifications\/read$/, statuses: { 200: s("notifications", "MarkMyNotificationsRead200Response", loadNotificationsZod) } },
  { operationId: "getMyNotificationSummary", method: "GET", pathTemplate: "/api/v1/me/notifications/summary", pattern: /^\/api\/v1\/me\/notifications\/summary$/, statuses: { 200: s("notifications", "GetMyNotificationSummary200Response", loadNotificationsZod) } },
  { operationId: "listPlatformAiPromptVersions", method: "GET", pathTemplate: "/api/v1/platform/ai/prompt-versions", pattern: /^\/api\/v1\/platform\/ai\/prompt-versions$/, statuses: { 200: s("ai", "ListPlatformAiPromptVersions200Response", loadAiZod) } },
  { operationId: "listPlatformAiProviders", method: "GET", pathTemplate: "/api/v1/platform/ai/providers", pattern: /^\/api\/v1\/platform\/ai\/providers$/, statuses: { 200: s("ai", "ListPlatformAiProviders200Response", loadAiZod) } },
  { operationId: "listPlatformAiSceneRoutes", method: "GET", pathTemplate: "/api/v1/platform/ai/scene-routes", pattern: /^\/api\/v1\/platform\/ai\/scene-routes$/, statuses: { 200: s("ai", "ListPlatformAiSceneRoutes200Response", loadAiZod) } },
  { operationId: "getPlatformAiUsage", method: "GET", pathTemplate: "/api/v1/platform/ai/usage", pattern: /^\/api\/v1\/platform\/ai\/usage$/, statuses: { 200: s("ai", "GetPlatformAiUsage200Response", loadAiZod) } },
  { operationId: "uploadPlatformAnnouncementAsset", method: "POST", pathTemplate: "/api/v1/platform/announcements/assets", pattern: /^\/api\/v1\/platform\/announcements\/assets$/, statuses: { 200: s("announcements", "UploadPlatformAnnouncementAsset200Response", loadAnnouncementsZod) } },
  { operationId: "listPlatformAnnouncementTargetOptions", method: "GET", pathTemplate: "/api/v1/platform/announcements/target-options", pattern: /^\/api\/v1\/platform\/announcements\/target-options$/, statuses: { 200: s("announcements", "ListPlatformAnnouncementTargetOptions200Response", loadAnnouncementsZod) } },
  { operationId: "exportPlatformAuditLogs", method: "POST", pathTemplate: "/api/v1/platform/audit-logs/exports", pattern: /^\/api\/v1\/platform\/audit-logs\/exports$/, statuses: { 200: 'binary' } },
  { operationId: "getPlatformOpsHealth", method: "GET", pathTemplate: "/api/v1/platform/ops/health", pattern: /^\/api\/v1\/platform\/ops\/health$/, statuses: { 200: s("ops", "GetPlatformOpsHealth200Response", loadOpsZod) } },
  { operationId: "listPlanPermissionOptions", method: "GET", pathTemplate: "/api/v1/platform/plans/permission-options", pattern: /^\/api\/v1\/platform\/plans\/permission-options$/, statuses: { 200: s("plans", "ListPlanPermissionOptions200Response", loadPlansZod) } },
  { operationId: "listTenantAdminCandidates", method: "GET", pathTemplate: "/api/v1/platform/tenants/admin-candidates", pattern: /^\/api\/v1\/platform\/tenants\/admin-candidates$/, statuses: { 200: s("tenants", "ListTenantAdminCandidates200Response", loadTenantsZod) } },
  { operationId: "revokeMyOtherSessions", method: "POST", pathTemplate: "/api/v1/profile/sessions/revoke-others", pattern: /^\/api\/v1\/profile\/sessions\/revoke-others$/, statuses: { 200: s("profile", "RevokeMyOtherSessions200Response", loadProfileZod) } },
  { operationId: "listAiConversations", method: "GET", pathTemplate: "/api/v1/tenant/ai/conversations", pattern: /^\/api\/v1\/tenant\/ai\/conversations$/, statuses: { 200: s("ai", "ListAiConversations200Response", loadAiZod) } },
  { operationId: "createAiConversation", method: "POST", pathTemplate: "/api/v1/tenant/ai/conversations", pattern: /^\/api\/v1\/tenant\/ai\/conversations$/, statuses: { 201: s("ai", "CreateAiConversation201Response", loadAiZod) } },
  { operationId: "runAiFormFill", method: "POST", pathTemplate: "/api/v1/tenant/ai/form-fill", pattern: /^\/api\/v1\/tenant\/ai\/form-fill$/, statuses: { 200: s("ai", "RunAiFormFill200Response", loadAiZod) } },
  { operationId: "runAiListFilter", method: "POST", pathTemplate: "/api/v1/tenant/ai/list-filter", pattern: /^\/api\/v1\/tenant\/ai\/list-filter$/, statuses: { 200: s("ai", "RunAiListFilter200Response", loadAiZod) } },
  { operationId: "runAiRecordSummary", method: "POST", pathTemplate: "/api/v1/tenant/ai/record-summary", pattern: /^\/api\/v1\/tenant\/ai\/record-summary$/, statuses: { 200: s("ai", "RunAiRecordSummary200Response", loadAiZod) } },
  { operationId: "getTenantAiSettings", method: "GET", pathTemplate: "/api/v1/tenant/ai/settings", pattern: /^\/api\/v1\/tenant\/ai\/settings$/, statuses: { 200: s("ai", "GetTenantAiSettings200Response", loadAiZod) } },
  { operationId: "getTenantAiUsage", method: "GET", pathTemplate: "/api/v1/tenant/ai/usage", pattern: /^\/api\/v1\/tenant\/ai\/usage$/, statuses: { 200: s("ai", "GetTenantAiUsage200Response", loadAiZod) } },
  { operationId: "runAiWritingAssist", method: "POST", pathTemplate: "/api/v1/tenant/ai/writing-assist", pattern: /^\/api\/v1\/tenant\/ai\/writing-assist$/, statuses: { 200: s("ai", "RunAiWritingAssist200Response", loadAiZod) } },
  { operationId: "uploadAnnouncementAsset", method: "POST", pathTemplate: "/api/v1/tenant/announcements/assets", pattern: /^\/api\/v1\/tenant\/announcements\/assets$/, statuses: { 200: s("announcements", "UploadAnnouncementAsset200Response", loadAnnouncementsZod) } },
  { operationId: "listAnnouncementTargetOptions", method: "GET", pathTemplate: "/api/v1/tenant/announcements/target-options", pattern: /^\/api\/v1\/tenant\/announcements\/target-options$/, statuses: { 200: s("announcements", "ListAnnouncementTargetOptions200Response", loadAnnouncementsZod) } },
  { operationId: "exportTenantAuditEvents", method: "POST", pathTemplate: "/api/v1/tenant/audit-events/exports", pattern: /^\/api\/v1\/tenant\/audit-events\/exports$/, statuses: { 200: 'binary' } },
  { operationId: "listDictionaryTypes", method: "GET", pathTemplate: "/api/v1/tenant/dictionaries/types", pattern: /^\/api\/v1\/tenant\/dictionaries\/types$/, statuses: { 200: s("dictionaries", "ListDictionaryTypes200Response", loadDictionariesZod) } },
  { operationId: "createDictionaryType", method: "POST", pathTemplate: "/api/v1/tenant/dictionaries/types", pattern: /^\/api\/v1\/tenant\/dictionaries\/types$/, statuses: { 201: s("dictionaries", "CreateDictionaryType201Response", loadDictionariesZod) } },
  { operationId: "getTenantStorageUsage", method: "GET", pathTemplate: "/api/v1/tenant/files/usage", pattern: /^\/api\/v1\/tenant\/files\/usage$/, statuses: { 200: s("files", "GetTenantStorageUsage200Response", loadFilesZod) } },
  { operationId: "copyEmployeePermissions", method: "POST", pathTemplate: "/api/v1/tenant/grants/copy", pattern: /^\/api\/v1\/tenant\/grants\/copy$/, statuses: { 200: s("grants", "CopyEmployeePermissions200Response", loadGrantsZod) } },
  { operationId: "listDelegations", method: "GET", pathTemplate: "/api/v1/tenant/grants/delegations", pattern: /^\/api\/v1\/tenant\/grants\/delegations$/, statuses: { 200: s("grants", "ListDelegations200Response", loadGrantsZod) } },
  { operationId: "createDenyRule", method: "POST", pathTemplate: "/api/v1/tenant/grants/deny-rules", pattern: /^\/api\/v1\/tenant\/grants\/deny-rules$/, statuses: { 201: s("grants", "CreateDenyRule201Response", loadGrantsZod) } },
  { operationId: "createDirectGrant", method: "POST", pathTemplate: "/api/v1/tenant/grants/direct", pattern: /^\/api\/v1\/tenant\/grants\/direct$/, statuses: { 201: s("grants", "CreateDirectGrant201Response", loadGrantsZod) } },
  { operationId: "listPermissionHolders", method: "GET", pathTemplate: "/api/v1/tenant/grants/holders", pattern: /^\/api\/v1\/tenant\/grants\/holders$/, statuses: { 200: s("grants", "ListPermissionHolders200Response", loadGrantsZod) } },
  { operationId: "listSodRules", method: "GET", pathTemplate: "/api/v1/tenant/grants/sod-rules", pattern: /^\/api\/v1\/tenant\/grants\/sod-rules$/, statuses: { 200: s("grants", "ListSodRules200Response", loadGrantsZod) } },
  { operationId: "createSodRule", method: "POST", pathTemplate: "/api/v1/tenant/grants/sod-rules", pattern: /^\/api\/v1\/tenant\/grants\/sod-rules$/, statuses: { 201: s("grants", "CreateSodRule201Response", loadGrantsZod) } },
  { operationId: "listPermissionTemplates", method: "GET", pathTemplate: "/api/v1/tenant/grants/templates", pattern: /^\/api\/v1\/tenant\/grants\/templates$/, statuses: { 200: s("grants", "ListPermissionTemplates200Response", loadGrantsZod) } },
  { operationId: "createPermissionTemplate", method: "POST", pathTemplate: "/api/v1/tenant/grants/templates", pattern: /^\/api\/v1\/tenant\/grants\/templates$/, statuses: { 201: s("grants", "CreatePermissionTemplate201Response", loadGrantsZod) } },
  { operationId: "listTemporaryGrants", method: "GET", pathTemplate: "/api/v1/tenant/grants/temporary", pattern: /^\/api\/v1\/tenant\/grants\/temporary$/, statuses: { 200: s("grants", "ListTemporaryGrants200Response", loadGrantsZod) } },
  { operationId: "listMyDelegations", method: "GET", pathTemplate: "/api/v1/tenant/me/delegations", pattern: /^\/api\/v1\/tenant\/me\/delegations$/, statuses: { 200: s("grants", "ListMyDelegations200Response", loadGrantsZod) } },
  { operationId: "createMyDelegation", method: "POST", pathTemplate: "/api/v1/tenant/me/delegations", pattern: /^\/api\/v1\/tenant\/me\/delegations$/, statuses: { 201: s("grants", "CreateMyDelegation201Response", loadGrantsZod) } },
  { operationId: "getDepartmentTree", method: "GET", pathTemplate: "/api/v1/tenant/org/departments", pattern: /^\/api\/v1\/tenant\/org\/departments$/, statuses: { 200: s("org", "GetDepartmentTree200Response", loadOrgZod) } },
  { operationId: "createDepartment", method: "POST", pathTemplate: "/api/v1/tenant/org/departments", pattern: /^\/api\/v1\/tenant\/org\/departments$/, statuses: { 201: s("org", "CreateDepartment201Response", loadOrgZod) } },
  { operationId: "createRoleAssignment", method: "POST", pathTemplate: "/api/v1/tenant/roles/assignments", pattern: /^\/api\/v1\/tenant\/roles\/assignments$/, statuses: { 201: s("roles", "CreateRoleAssignment201Response", loadRolesZod) } },
  { operationId: "listFieldCatalog", method: "GET", pathTemplate: "/api/v1/tenant/roles/field-catalog", pattern: /^\/api\/v1\/tenant\/roles\/field-catalog$/, statuses: { 200: s("roles", "ListFieldCatalog200Response", loadRolesZod) } },
  { operationId: "listPermissionCatalog", method: "GET", pathTemplate: "/api/v1/tenant/roles/permission-catalog", pattern: /^\/api\/v1\/tenant\/roles\/permission-catalog$/, statuses: { 200: s("roles", "ListPermissionCatalog200Response", loadRolesZod) } },
  { operationId: "listSupportAccessCandidates", method: "GET", pathTemplate: "/api/v1/tenant/support-access/candidates", pattern: /^\/api\/v1\/tenant\/support-access\/candidates$/, statuses: { 200: s("support", "ListSupportAccessCandidates200Response", loadSupportZod) } },
  { operationId: "listEmployees", method: "GET", pathTemplate: "/api/v1/tenant/users/employees", pattern: /^\/api\/v1\/tenant\/users\/employees$/, statuses: { 200: s("users", "ListEmployees200Response", loadUsersZod) } },
  { operationId: "createEmployee", method: "POST", pathTemplate: "/api/v1/tenant/users/employees", pattern: /^\/api\/v1\/tenant\/users\/employees$/, statuses: { 201: s("users", "CreateEmployee201Response", loadUsersZod) } },
  { operationId: "createEmployeeExport", method: "POST", pathTemplate: "/api/v1/tenant/users/exports", pattern: /^\/api\/v1\/tenant\/users\/exports$/, statuses: { 201: s("users", "CreateEmployeeExport201Response", loadUsersZod), 202: s("users", "CreateEmployeeExport202Response", loadUsersZod) } },
  { operationId: "listEmployeeFilterOptions", method: "GET", pathTemplate: "/api/v1/tenant/users/filter-options", pattern: /^\/api\/v1\/tenant\/users\/filter-options$/, statuses: { 200: s("users", "ListEmployeeFilterOptions200Response", loadUsersZod) } },
  { operationId: "abandonTenantProvisioning", method: "POST", pathTemplate: "/api/v1/platform/tenants/{tenant_id}/provisioning/abandon", pattern: /^\/api\/v1\/platform\/tenants\/[^/]+\/provisioning\/abandon$/, statuses: { 204: 'no-content' } },
  { operationId: "retryTenantProvisioning", method: "POST", pathTemplate: "/api/v1/platform/tenants/{tenant_id}/provisioning/retry", pattern: /^\/api\/v1\/platform\/tenants\/[^/]+\/provisioning\/retry$/, statuses: { 202: s("tenants", "RetryTenantProvisioning202Response", loadTenantsZod) } },
  { operationId: "exportPlatformAnnouncementVersionRecipients", method: "POST", pathTemplate: "/api/v1/platform/announcements/{announcement_id}/versions/{version_id}/recipients/exports", pattern: /^\/api\/v1\/platform\/announcements\/[^/]+\/versions\/[^/]+\/recipients\/exports$/, statuses: { 200: 'binary' } },
  { operationId: "exportAnnouncementVersionRecipients", method: "POST", pathTemplate: "/api/v1/tenant/announcements/{announcement_id}/versions/{version_id}/recipients/exports", pattern: /^\/api\/v1\/tenant\/announcements\/[^/]+\/versions\/[^/]+\/recipients\/exports$/, statuses: { 200: 'binary' } },
  { operationId: "listPlatformAnnouncementVersionRecipients", method: "GET", pathTemplate: "/api/v1/platform/announcements/{announcement_id}/versions/{version_id}/recipients", pattern: /^\/api\/v1\/platform\/announcements\/[^/]+\/versions\/[^/]+\/recipients$/, statuses: { 200: s("announcements", "ListPlatformAnnouncementVersionRecipients200Response", loadAnnouncementsZod) } },
  { operationId: "remindPlatformAnnouncementUnviewed", method: "POST", pathTemplate: "/api/v1/platform/announcements/{announcement_id}/versions/{version_id}/remind", pattern: /^\/api\/v1\/platform\/announcements\/[^/]+\/versions\/[^/]+\/remind$/, statuses: { 200: s("announcements", "RemindPlatformAnnouncementUnviewed200Response", loadAnnouncementsZod) } },
  { operationId: "getPlatformAnnouncementVersionStats", method: "GET", pathTemplate: "/api/v1/platform/announcements/{announcement_id}/versions/{version_id}/stats", pattern: /^\/api\/v1\/platform\/announcements\/[^/]+\/versions\/[^/]+\/stats$/, statuses: { 200: s("announcements", "GetPlatformAnnouncementVersionStats200Response", loadAnnouncementsZod) } },
  { operationId: "listAnnouncementVersionRecipients", method: "GET", pathTemplate: "/api/v1/tenant/announcements/{announcement_id}/versions/{version_id}/recipients", pattern: /^\/api\/v1\/tenant\/announcements\/[^/]+\/versions\/[^/]+\/recipients$/, statuses: { 200: s("announcements", "ListAnnouncementVersionRecipients200Response", loadAnnouncementsZod) } },
  { operationId: "remindAnnouncementUnviewed", method: "POST", pathTemplate: "/api/v1/tenant/announcements/{announcement_id}/versions/{version_id}/remind", pattern: /^\/api\/v1\/tenant\/announcements\/[^/]+\/versions\/[^/]+\/remind$/, statuses: { 200: s("announcements", "RemindAnnouncementUnviewed200Response", loadAnnouncementsZod) } },
  { operationId: "getAnnouncementVersionStats", method: "GET", pathTemplate: "/api/v1/tenant/announcements/{announcement_id}/versions/{version_id}/stats", pattern: /^\/api\/v1\/tenant\/announcements\/[^/]+\/versions\/[^/]+\/stats$/, statuses: { 200: s("announcements", "GetAnnouncementVersionStats200Response", loadAnnouncementsZod) } },
  { operationId: "downloadPlatformAnnouncementAsset", method: "GET", pathTemplate: "/api/v1/platform/announcements/{announcement_id}/assets/{file_id}", pattern: /^\/api\/v1\/platform\/announcements\/[^/]+\/assets\/[^/]+$/, statuses: { 200: 'binary' } },
  { operationId: "getPlatformAnnouncementVersion", method: "GET", pathTemplate: "/api/v1/platform/announcements/{announcement_id}/versions/{version_id}", pattern: /^\/api\/v1\/platform\/announcements\/[^/]+\/versions\/[^/]+$/, statuses: { 200: s("announcements", "GetPlatformAnnouncementVersion200Response", loadAnnouncementsZod) } },
  { operationId: "downloadAnnouncementAsset", method: "GET", pathTemplate: "/api/v1/tenant/announcements/{announcement_id}/assets/{file_id}", pattern: /^\/api\/v1\/tenant\/announcements\/[^/]+\/assets\/[^/]+$/, statuses: { 200: 'binary' } },
  { operationId: "getAnnouncementVersion", method: "GET", pathTemplate: "/api/v1/tenant/announcements/{announcement_id}/versions/{version_id}", pattern: /^\/api\/v1\/tenant\/announcements\/[^/]+\/versions\/[^/]+$/, statuses: { 200: s("announcements", "GetAnnouncementVersion200Response", loadAnnouncementsZod) } },
  { operationId: "removeUserGroupMember", method: "DELETE", pathTemplate: "/api/v1/tenant/groups/{group_id}/members/{employee_id}", pattern: /^\/api\/v1\/tenant\/groups\/[^/]+\/members\/[^/]+$/, statuses: { 204: 'no-content' } },
  { operationId: "deleteGroupRoleAssignment", method: "DELETE", pathTemplate: "/api/v1/tenant/groups/{group_id}/role-assignments/{assignment_id}", pattern: /^\/api\/v1\/tenant\/groups\/[^/]+\/role-assignments\/[^/]+$/, statuses: { 204: 'no-content' } },
  { operationId: "acknowledgeMyNotification", method: "POST", pathTemplate: "/api/v1/me/notifications/{notification_id}/ack", pattern: /^\/api\/v1\/me\/notifications\/[^/]+\/ack$/, statuses: { 200: s("notifications", "AcknowledgeMyNotification200Response", loadNotificationsZod) } },
  { operationId: "dismissMyNotificationBanner", method: "POST", pathTemplate: "/api/v1/me/notifications/{notification_id}/dismiss", pattern: /^\/api\/v1\/me\/notifications\/[^/]+\/dismiss$/, statuses: { 200: s("notifications", "DismissMyNotificationBanner200Response", loadNotificationsZod) } },
  { operationId: "unbanPlatformAccount", method: "POST", pathTemplate: "/api/v1/platform/accounts/{account_id}/unban", pattern: /^\/api\/v1\/platform\/accounts\/[^/]+\/unban$/, statuses: { 200: s("platform", "UnbanPlatformAccount200Response", loadPlatformZod) } },
  { operationId: "forcePlatformAdminLogout", method: "POST", pathTemplate: "/api/v1/platform/admins/{account_id}/force-logout", pattern: /^\/api\/v1\/platform\/admins\/[^/]+\/force-logout$/, statuses: { 204: 'no-content' } },
  { operationId: "resetPlatformAdminPassword", method: "POST", pathTemplate: "/api/v1/platform/admins/{account_id}/reset-password", pattern: /^\/api\/v1\/platform\/admins\/[^/]+\/reset-password$/, statuses: { 200: s("platform", "ResetPlatformAdminPassword200Response", loadPlatformZod) } },
  { operationId: "updatePlatformAdminStatus", method: "PUT", pathTemplate: "/api/v1/platform/admins/{account_id}/status", pattern: /^\/api\/v1\/platform\/admins\/[^/]+\/status$/, statuses: { 200: s("platform", "UpdatePlatformAdminStatus200Response", loadPlatformZod) } },
  { operationId: "copyPlatformAnnouncement", method: "POST", pathTemplate: "/api/v1/platform/announcements/{announcement_id}/copy", pattern: /^\/api\/v1\/platform\/announcements\/[^/]+\/copy$/, statuses: { 200: s("announcements", "CopyPlatformAnnouncement200Response", loadAnnouncementsZod) } },
  { operationId: "updatePlatformAnnouncementDraft", method: "PATCH", pathTemplate: "/api/v1/platform/announcements/{announcement_id}/draft", pattern: /^\/api\/v1\/platform\/announcements\/[^/]+\/draft$/, statuses: { 200: s("announcements", "UpdatePlatformAnnouncementDraft200Response", loadAnnouncementsZod) } },
  { operationId: "publishPlatformAnnouncement", method: "POST", pathTemplate: "/api/v1/platform/announcements/{announcement_id}/publish", pattern: /^\/api\/v1\/platform\/announcements\/[^/]+\/publish$/, statuses: { 200: s("announcements", "PublishPlatformAnnouncement200Response", loadAnnouncementsZod) } },
  { operationId: "estimatePlatformAnnouncementRecipients", method: "POST", pathTemplate: "/api/v1/platform/announcements/{announcement_id}/recipient-estimate", pattern: /^\/api\/v1\/platform\/announcements\/[^/]+\/recipient-estimate$/, statuses: { 200: s("announcements", "EstimatePlatformAnnouncementRecipients200Response", loadAnnouncementsZod) } },
  { operationId: "revokePlatformAnnouncement", method: "POST", pathTemplate: "/api/v1/platform/announcements/{announcement_id}/revoke", pattern: /^\/api\/v1\/platform\/announcements\/[^/]+\/revoke$/, statuses: { 200: s("announcements", "RevokePlatformAnnouncement200Response", loadAnnouncementsZod) } },
  { operationId: "approvePlatformApproval", method: "POST", pathTemplate: "/api/v1/platform/approvals/{approval_id}/approve", pattern: /^\/api\/v1\/platform\/approvals\/[^/]+\/approve$/, statuses: { 200: s("approvals", "ApprovePlatformApproval200Response", loadApprovalsZod) } },
  { operationId: "cancelPlatformApproval", method: "POST", pathTemplate: "/api/v1/platform/approvals/{approval_id}/cancel", pattern: /^\/api\/v1\/platform\/approvals\/[^/]+\/cancel$/, statuses: { 200: s("approvals", "CancelPlatformApproval200Response", loadApprovalsZod) } },
  { operationId: "rejectPlatformApproval", method: "POST", pathTemplate: "/api/v1/platform/approvals/{approval_id}/reject", pattern: /^\/api\/v1\/platform\/approvals\/[^/]+\/reject$/, statuses: { 200: s("approvals", "RejectPlatformApproval200Response", loadApprovalsZod) } },
  { operationId: "updatePlanStatus", method: "PUT", pathTemplate: "/api/v1/platform/plans/{plan_id}/status", pattern: /^\/api\/v1\/platform\/plans\/[^/]+\/status$/, statuses: { 200: s("plans", "UpdatePlanStatus200Response", loadPlansZod) } },
  { operationId: "disableTenant", method: "POST", pathTemplate: "/api/v1/platform/tenants/{tenant_id}/disable", pattern: /^\/api\/v1\/platform\/tenants\/[^/]+\/disable$/, statuses: { 200: s("tenants", "DisableTenant200Response", loadTenantsZod) } },
  { operationId: "enableTenant", method: "POST", pathTemplate: "/api/v1/platform/tenants/{tenant_id}/enable", pattern: /^\/api\/v1\/platform\/tenants\/[^/]+\/enable$/, statuses: { 200: s("tenants", "EnableTenant200Response", loadTenantsZod) } },
  { operationId: "updateTenantExpiry", method: "PUT", pathTemplate: "/api/v1/platform/tenants/{tenant_id}/expiry", pattern: /^\/api\/v1\/platform\/tenants\/[^/]+\/expiry$/, statuses: { 200: s("tenants", "UpdateTenantExpiry200Response", loadTenantsZod) } },
  { operationId: "updateTenantPlan", method: "PUT", pathTemplate: "/api/v1/platform/tenants/{tenant_id}/plan", pattern: /^\/api\/v1\/platform\/tenants\/[^/]+\/plan$/, statuses: { 200: s("tenants", "UpdateTenantPlan200Response", loadTenantsZod) } },
  { operationId: "getTenantProvisioning", method: "GET", pathTemplate: "/api/v1/platform/tenants/{tenant_id}/provisioning", pattern: /^\/api\/v1\/platform\/tenants\/[^/]+\/provisioning$/, statuses: { 200: s("tenants", "GetTenantProvisioning200Response", loadTenantsZod) } },
  { operationId: "revokeMySession", method: "POST", pathTemplate: "/api/v1/profile/sessions/{session_id}/revoke", pattern: /^\/api\/v1\/profile\/sessions\/[^/]+\/revoke$/, statuses: { 204: 'no-content' } },
  { operationId: "updateAnnouncementCollaborators", method: "PUT", pathTemplate: "/api/v1/tenant/announcements/{announcement_id}/collaborators", pattern: /^\/api\/v1\/tenant\/announcements\/[^/]+\/collaborators$/, statuses: { 200: s("announcements", "UpdateAnnouncementCollaborators200Response", loadAnnouncementsZod) } },
  { operationId: "copyAnnouncement", method: "POST", pathTemplate: "/api/v1/tenant/announcements/{announcement_id}/copy", pattern: /^\/api\/v1\/tenant\/announcements\/[^/]+\/copy$/, statuses: { 200: s("announcements", "CopyAnnouncement200Response", loadAnnouncementsZod) } },
  { operationId: "updateAnnouncementDraft", method: "PATCH", pathTemplate: "/api/v1/tenant/announcements/{announcement_id}/draft", pattern: /^\/api\/v1\/tenant\/announcements\/[^/]+\/draft$/, statuses: { 200: s("announcements", "UpdateAnnouncementDraft200Response", loadAnnouncementsZod) } },
  { operationId: "publishAnnouncement", method: "POST", pathTemplate: "/api/v1/tenant/announcements/{announcement_id}/publish", pattern: /^\/api\/v1\/tenant\/announcements\/[^/]+\/publish$/, statuses: { 200: s("announcements", "PublishAnnouncement200Response", loadAnnouncementsZod) } },
  { operationId: "estimateAnnouncementRecipients", method: "POST", pathTemplate: "/api/v1/tenant/announcements/{announcement_id}/recipient-estimate", pattern: /^\/api\/v1\/tenant\/announcements\/[^/]+\/recipient-estimate$/, statuses: { 200: s("announcements", "EstimateAnnouncementRecipients200Response", loadAnnouncementsZod) } },
  { operationId: "revokeAnnouncement", method: "POST", pathTemplate: "/api/v1/tenant/announcements/{announcement_id}/revoke", pattern: /^\/api\/v1\/tenant\/announcements\/[^/]+\/revoke$/, statuses: { 200: s("announcements", "RevokeAnnouncement200Response", loadAnnouncementsZod) } },
  { operationId: "approveTenantApproval", method: "POST", pathTemplate: "/api/v1/tenant/approvals/{approval_id}/approve", pattern: /^\/api\/v1\/tenant\/approvals\/[^/]+\/approve$/, statuses: { 200: s("approvals", "ApproveTenantApproval200Response", loadApprovalsZod) } },
  { operationId: "cancelTenantApproval", method: "POST", pathTemplate: "/api/v1/tenant/approvals/{approval_id}/cancel", pattern: /^\/api\/v1\/tenant\/approvals\/[^/]+\/cancel$/, statuses: { 200: s("approvals", "CancelTenantApproval200Response", loadApprovalsZod) } },
  { operationId: "rejectTenantApproval", method: "POST", pathTemplate: "/api/v1/tenant/approvals/{approval_id}/reject", pattern: /^\/api\/v1\/tenant\/approvals\/[^/]+\/reject$/, statuses: { 200: s("approvals", "RejectTenantApproval200Response", loadApprovalsZod) } },
  { operationId: "getEmployeeEffectivePermissions", method: "GET", pathTemplate: "/api/v1/tenant/employees/{employee_id}/effective-permissions", pattern: /^\/api\/v1\/tenant\/employees\/[^/]+\/effective-permissions$/, statuses: { 200: s("grants", "GetEmployeeEffectivePermissions200Response", loadGrantsZod) } },
  { operationId: "listEmployeeGrantRules", method: "GET", pathTemplate: "/api/v1/tenant/employees/{employee_id}/grant-rules", pattern: /^\/api\/v1\/tenant\/employees\/[^/]+\/grant-rules$/, statuses: { 200: s("grants", "ListEmployeeGrantRules200Response", loadGrantsZod) } },
  { operationId: "addUserGroupMembers", method: "POST", pathTemplate: "/api/v1/tenant/groups/{group_id}/members", pattern: /^\/api\/v1\/tenant\/groups\/[^/]+\/members$/, statuses: { 200: s("groups", "AddUserGroupMembers200Response", loadGroupsZod) } },
  { operationId: "createGroupRoleAssignment", method: "POST", pathTemplate: "/api/v1/tenant/groups/{group_id}/role-assignments", pattern: /^\/api\/v1\/tenant\/groups\/[^/]+\/role-assignments$/, statuses: { 201: s("groups", "CreateGroupRoleAssignment201Response", loadGroupsZod) } },
  { operationId: "revokeSupportAccessGrant", method: "POST", pathTemplate: "/api/v1/tenant/support-access/{grant_id}/revoke", pattern: /^\/api\/v1\/tenant\/support-access\/[^/]+\/revoke$/, statuses: { 200: s("support", "RevokeSupportAccessGrant200Response", loadSupportZod) } },
  { operationId: "downloadMyAnnouncementAsset", method: "GET", pathTemplate: "/api/v1/me/announcements/{source}/{version_id}/assets/{file_id}", pattern: /^\/api\/v1\/me\/announcements\/[^/]+\/[^/]+\/assets\/[^/]+$/, statuses: { 200: 'binary' } },
  { operationId: "acknowledgeMyAnnouncement", method: "POST", pathTemplate: "/api/v1/me/announcements/{source}/{version_id}/ack", pattern: /^\/api\/v1\/me\/announcements\/[^/]+\/[^/]+\/ack$/, statuses: { 200: s("announcements", "AcknowledgeMyAnnouncement200Response", loadAnnouncementsZod) } },
  { operationId: "dismissMyAnnouncementBanner", method: "POST", pathTemplate: "/api/v1/me/announcements/{source}/{version_id}/dismiss", pattern: /^\/api\/v1\/me\/announcements\/[^/]+\/[^/]+\/dismiss$/, statuses: { 200: s("announcements", "DismissMyAnnouncementBanner200Response", loadAnnouncementsZod) } },
  { operationId: "recordMyAnnouncementView", method: "POST", pathTemplate: "/api/v1/me/announcements/{source}/{version_id}/view", pattern: /^\/api\/v1\/me\/announcements\/[^/]+\/[^/]+\/view$/, statuses: { 200: s("announcements", "RecordMyAnnouncementView200Response", loadAnnouncementsZod) } },
  { operationId: "getMyAnnouncement", method: "GET", pathTemplate: "/api/v1/me/announcements/{source}/{version_id}", pattern: /^\/api\/v1\/me\/announcements\/[^/]+\/[^/]+$/, statuses: { 200: s("announcements", "GetMyAnnouncement200Response", loadAnnouncementsZod) } },
  { operationId: "getMyTask", method: "GET", pathTemplate: "/api/v1/me/tasks/{task_id}", pattern: /^\/api\/v1\/me\/tasks\/[^/]+$/, statuses: { 200: s("tasks", "GetMyTask200Response", loadTasksZod) } },
  { operationId: "deletePlatformAnnouncementDraft", method: "DELETE", pathTemplate: "/api/v1/platform/announcements/{announcement_id}", pattern: /^\/api\/v1\/platform\/announcements\/[^/]+$/, statuses: { 200: s("announcements", "DeletePlatformAnnouncementDraft200Response", loadAnnouncementsZod) } },
  { operationId: "getPlatformAnnouncement", method: "GET", pathTemplate: "/api/v1/platform/announcements/{announcement_id}", pattern: /^\/api\/v1\/platform\/announcements\/[^/]+$/, statuses: { 200: s("announcements", "GetPlatformAnnouncement200Response", loadAnnouncementsZod) } },
  { operationId: "getPlatformApproval", method: "GET", pathTemplate: "/api/v1/platform/approvals/{approval_id}", pattern: /^\/api\/v1\/platform\/approvals\/[^/]+$/, statuses: { 200: s("approvals", "GetPlatformApproval200Response", loadApprovalsZod) } },
  { operationId: "getPlan", method: "GET", pathTemplate: "/api/v1/platform/plans/{plan_id}", pattern: /^\/api\/v1\/platform\/plans\/[^/]+$/, statuses: { 200: s("plans", "GetPlan200Response", loadPlansZod) } },
  { operationId: "updatePlan", method: "PUT", pathTemplate: "/api/v1/platform/plans/{plan_id}", pattern: /^\/api\/v1\/platform\/plans\/[^/]+$/, statuses: { 200: s("plans", "UpdatePlan200Response", loadPlansZod) } },
  { operationId: "getTenant", method: "GET", pathTemplate: "/api/v1/platform/tenants/{tenant_id}", pattern: /^\/api\/v1\/platform\/tenants\/[^/]+$/, statuses: { 200: s("tenants", "GetTenant200Response", loadTenantsZod) } },
  { operationId: "deleteAnnouncementDraft", method: "DELETE", pathTemplate: "/api/v1/tenant/announcements/{announcement_id}", pattern: /^\/api\/v1\/tenant\/announcements\/[^/]+$/, statuses: { 200: s("announcements", "DeleteAnnouncementDraft200Response", loadAnnouncementsZod) } },
  { operationId: "getAnnouncement", method: "GET", pathTemplate: "/api/v1/tenant/announcements/{announcement_id}", pattern: /^\/api\/v1\/tenant\/announcements\/[^/]+$/, statuses: { 200: s("announcements", "GetAnnouncement200Response", loadAnnouncementsZod) } },
  { operationId: "getTenantApproval", method: "GET", pathTemplate: "/api/v1/tenant/approvals/{approval_id}", pattern: /^\/api\/v1\/tenant\/approvals\/[^/]+$/, statuses: { 200: s("approvals", "GetTenantApproval200Response", loadApprovalsZod) } },
  { operationId: "deleteUserGroup", method: "DELETE", pathTemplate: "/api/v1/tenant/groups/{group_id}", pattern: /^\/api\/v1\/tenant\/groups\/[^/]+$/, statuses: { 204: 'no-content' } },
  { operationId: "getUserGroup", method: "GET", pathTemplate: "/api/v1/tenant/groups/{group_id}", pattern: /^\/api\/v1\/tenant\/groups\/[^/]+$/, statuses: { 200: s("groups", "GetUserGroup200Response", loadGroupsZod) } },
  { operationId: "updateUserGroup", method: "PUT", pathTemplate: "/api/v1/tenant/groups/{group_id}", pattern: /^\/api\/v1\/tenant\/groups\/[^/]+$/, statuses: { 200: s("groups", "UpdateUserGroup200Response", loadGroupsZod) } },
  { operationId: "deleteRole", method: "DELETE", pathTemplate: "/api/v1/tenant/roles/{role_id}", pattern: /^\/api\/v1\/tenant\/roles\/[^/]+$/, statuses: { 204: 'no-content' } },
  { operationId: "getRole", method: "GET", pathTemplate: "/api/v1/tenant/roles/{role_id}", pattern: /^\/api\/v1\/tenant\/roles\/[^/]+$/, statuses: { 200: s("roles", "GetRole200Response", loadRolesZod) } },
  { operationId: "updateRole", method: "PUT", pathTemplate: "/api/v1/tenant/roles/{role_id}", pattern: /^\/api\/v1\/tenant\/roles\/[^/]+$/, statuses: { 200: s("roles", "UpdateRole200Response", loadRolesZod) } },
  { operationId: "openEventStream", method: "GET", pathTemplate: "/api/v1/events/stream", pattern: /^\/api\/v1\/events\/stream$/, statuses: { 200: 'event-stream' } },
  { operationId: "getHealthReady", method: "GET", pathTemplate: "/api/v1/health/ready", pattern: /^\/api\/v1\/health\/ready$/, statuses: { 200: s("health", "GetHealthReady200Response", loadHealthZod) } },
  { operationId: "listMyAnnouncements", method: "GET", pathTemplate: "/api/v1/me/announcements", pattern: /^\/api\/v1\/me\/announcements$/, statuses: { 200: s("announcements", "ListMyAnnouncements200Response", loadAnnouncementsZod) } },
  { operationId: "getMyNotificationPreferences", method: "GET", pathTemplate: "/api/v1/me/notification-preferences", pattern: /^\/api\/v1\/me\/notification-preferences$/, statuses: { 200: s("notifications", "GetMyNotificationPreferences200Response", loadNotificationsZod) } },
  { operationId: "updateMyNotificationPreferences", method: "PUT", pathTemplate: "/api/v1/me/notification-preferences", pattern: /^\/api\/v1\/me\/notification-preferences$/, statuses: { 200: s("notifications", "UpdateMyNotificationPreferences200Response", loadNotificationsZod) } },
  { operationId: "listMyNotifications", method: "GET", pathTemplate: "/api/v1/me/notifications", pattern: /^\/api\/v1\/me\/notifications$/, statuses: { 200: s("notifications", "ListMyNotifications200Response", loadNotificationsZod) } },
  { operationId: "listMyTasks", method: "GET", pathTemplate: "/api/v1/me/tasks", pattern: /^\/api\/v1\/me\/tasks$/, statuses: { 200: s("tasks", "ListMyTasks200Response", loadTasksZod) } },
  { operationId: "listPlatformAccounts", method: "GET", pathTemplate: "/api/v1/platform/accounts", pattern: /^\/api\/v1\/platform\/accounts$/, statuses: { 200: s("platform", "ListPlatformAccounts200Response", loadPlatformZod) } },
  { operationId: "listPlatformAdmins", method: "GET", pathTemplate: "/api/v1/platform/admins", pattern: /^\/api\/v1\/platform\/admins$/, statuses: { 200: s("platform", "ListPlatformAdmins200Response", loadPlatformZod) } },
  { operationId: "listPlatformAnnouncements", method: "GET", pathTemplate: "/api/v1/platform/announcements", pattern: /^\/api\/v1\/platform\/announcements$/, statuses: { 200: s("announcements", "ListPlatformAnnouncements200Response", loadAnnouncementsZod) } },
  { operationId: "createPlatformAnnouncementDraft", method: "POST", pathTemplate: "/api/v1/platform/announcements", pattern: /^\/api\/v1\/platform\/announcements$/, statuses: { 200: s("announcements", "CreatePlatformAnnouncementDraft200Response", loadAnnouncementsZod) } },
  { operationId: "listPlatformApprovals", method: "GET", pathTemplate: "/api/v1/platform/approvals", pattern: /^\/api\/v1\/platform\/approvals$/, statuses: { 200: s("approvals", "ListPlatformApprovals200Response", loadApprovalsZod) } },
  { operationId: "createPlatformApproval", method: "POST", pathTemplate: "/api/v1/platform/approvals", pattern: /^\/api\/v1\/platform\/approvals$/, statuses: { 201: s("approvals", "CreatePlatformApproval201Response", loadApprovalsZod) } },
  { operationId: "listPlatformAuditActions", method: "GET", pathTemplate: "/api/v1/platform/audit-actions", pattern: /^\/api\/v1\/platform\/audit-actions$/, statuses: { 200: s("audit", "ListPlatformAuditActions200Response", loadAuditZod) } },
  { operationId: "listPlatformAuditLogs", method: "GET", pathTemplate: "/api/v1/platform/audit-logs", pattern: /^\/api\/v1\/platform\/audit-logs$/, statuses: { 200: s("audit", "ListPlatformAuditLogs200Response", loadAuditZod) } },
  { operationId: "listPlans", method: "GET", pathTemplate: "/api/v1/platform/plans", pattern: /^\/api\/v1\/platform\/plans$/, statuses: { 200: s("plans", "ListPlans200Response", loadPlansZod) } },
  { operationId: "createPlan", method: "POST", pathTemplate: "/api/v1/platform/plans", pattern: /^\/api\/v1\/platform\/plans$/, statuses: { 201: s("plans", "CreatePlan201Response", loadPlansZod) } },
  { operationId: "getPlatformSettings", method: "GET", pathTemplate: "/api/v1/platform/settings", pattern: /^\/api\/v1\/platform\/settings$/, statuses: { 200: s("settings", "GetPlatformSettings200Response", loadSettingsZod) } },
  { operationId: "updatePlatformSettings", method: "PUT", pathTemplate: "/api/v1/platform/settings", pattern: /^\/api\/v1\/platform\/settings$/, statuses: { 200: s("settings", "UpdatePlatformSettings200Response", loadSettingsZod) } },
  { operationId: "listMySupportAccessGrants", method: "GET", pathTemplate: "/api/v1/platform/support-access", pattern: /^\/api\/v1\/platform\/support-access$/, statuses: { 200: s("support", "ListMySupportAccessGrants200Response", loadSupportZod) } },
  { operationId: "listPlatformTasks", method: "GET", pathTemplate: "/api/v1/platform/tasks", pattern: /^\/api\/v1\/platform\/tasks$/, statuses: { 200: s("tasks", "ListPlatformTasks200Response", loadTasksZod) } },
  { operationId: "listTenants", method: "GET", pathTemplate: "/api/v1/platform/tenants", pattern: /^\/api\/v1\/platform\/tenants$/, statuses: { 200: s("tenants", "ListTenants200Response", loadTenantsZod) } },
  { operationId: "createTenant", method: "POST", pathTemplate: "/api/v1/platform/tenants", pattern: /^\/api\/v1\/platform\/tenants$/, statuses: { 202: s("tenants", "CreateTenant202Response", loadTenantsZod) } },
  { operationId: "getMyProfile", method: "GET", pathTemplate: "/api/v1/profile/me", pattern: /^\/api\/v1\/profile\/me$/, statuses: { 200: s("profile", "GetMyProfile200Response", loadProfileZod) } },
  { operationId: "updateMyProfile", method: "PUT", pathTemplate: "/api/v1/profile/me", pattern: /^\/api\/v1\/profile\/me$/, statuses: { 200: s("profile", "UpdateMyProfile200Response", loadProfileZod) } },
  { operationId: "listMySessions", method: "GET", pathTemplate: "/api/v1/profile/sessions", pattern: /^\/api\/v1\/profile\/sessions$/, statuses: { 200: s("profile", "ListMySessions200Response", loadProfileZod) } },
  { operationId: "login", method: "POST", pathTemplate: "/api/v1/session/login", pattern: /^\/api\/v1\/session\/login$/, statuses: { 200: s("session", "Login200Response", loadSessionZod) } },
  { operationId: "logout", method: "POST", pathTemplate: "/api/v1/session/logout", pattern: /^\/api\/v1\/session\/logout$/, statuses: { 204: 'no-content' } },
  { operationId: "getCurrentSession", method: "GET", pathTemplate: "/api/v1/session/me", pattern: /^\/api\/v1\/session\/me$/, statuses: { 200: s("session", "GetCurrentSession200Response", loadSessionZod) } },
  { operationId: "changePassword", method: "POST", pathTemplate: "/api/v1/session/password", pattern: /^\/api\/v1\/session\/password$/, statuses: { 200: s("session", "ChangePassword200Response", loadSessionZod) } },
  { operationId: "enterPlatform", method: "POST", pathTemplate: "/api/v1/session/platform", pattern: /^\/api\/v1\/session\/platform$/, statuses: { 200: s("session", "EnterPlatform200Response", loadSessionZod) } },
  { operationId: "refreshSession", method: "POST", pathTemplate: "/api/v1/session/refresh", pattern: /^\/api\/v1\/session\/refresh$/, statuses: { 200: s("session", "RefreshSession200Response", loadSessionZod) } },
  { operationId: "enterSupportSession", method: "POST", pathTemplate: "/api/v1/session/support", pattern: /^\/api\/v1\/session\/support$/, statuses: { 200: s("session", "EnterSupportSession200Response", loadSessionZod) } },
  { operationId: "enterTenant", method: "POST", pathTemplate: "/api/v1/session/tenant", pattern: /^\/api\/v1\/session\/tenant$/, statuses: { 200: s("session", "EnterTenant200Response", loadSessionZod) } },
  { operationId: "listMyTenants", method: "GET", pathTemplate: "/api/v1/session/tenants", pattern: /^\/api\/v1\/session\/tenants$/, statuses: { 200: s("session", "ListMyTenants200Response", loadSessionZod) } },
  { operationId: "listAnnouncements", method: "GET", pathTemplate: "/api/v1/tenant/announcements", pattern: /^\/api\/v1\/tenant\/announcements$/, statuses: { 200: s("announcements", "ListAnnouncements200Response", loadAnnouncementsZod) } },
  { operationId: "createAnnouncementDraft", method: "POST", pathTemplate: "/api/v1/tenant/announcements", pattern: /^\/api\/v1\/tenant\/announcements$/, statuses: { 200: s("announcements", "CreateAnnouncementDraft200Response", loadAnnouncementsZod) } },
  { operationId: "listTenantApprovals", method: "GET", pathTemplate: "/api/v1/tenant/approvals", pattern: /^\/api\/v1\/tenant\/approvals$/, statuses: { 200: s("approvals", "ListTenantApprovals200Response", loadApprovalsZod) } },
  { operationId: "createTenantApproval", method: "POST", pathTemplate: "/api/v1/tenant/approvals", pattern: /^\/api\/v1\/tenant\/approvals$/, statuses: { 201: s("approvals", "CreateTenantApproval201Response", loadApprovalsZod) } },
  { operationId: "listTenantAuditActions", method: "GET", pathTemplate: "/api/v1/tenant/audit-actions", pattern: /^\/api\/v1\/tenant\/audit-actions$/, statuses: { 200: s("audit", "ListTenantAuditActions200Response", loadAuditZod) } },
  { operationId: "listTenantAuditEvents", method: "GET", pathTemplate: "/api/v1/tenant/audit-events", pattern: /^\/api\/v1\/tenant\/audit-events$/, statuses: { 200: s("audit", "ListTenantAuditEvents200Response", loadAuditZod) } },
  { operationId: "listTenantFiles", method: "GET", pathTemplate: "/api/v1/tenant/files", pattern: /^\/api\/v1\/tenant\/files$/, statuses: { 200: s("files", "ListTenantFiles200Response", loadFilesZod) } },
  { operationId: "listUserGroups", method: "GET", pathTemplate: "/api/v1/tenant/groups", pattern: /^\/api\/v1\/tenant\/groups$/, statuses: { 200: s("groups", "ListUserGroups200Response", loadGroupsZod) } },
  { operationId: "createUserGroup", method: "POST", pathTemplate: "/api/v1/tenant/groups", pattern: /^\/api\/v1\/tenant\/groups$/, statuses: { 201: s("groups", "CreateUserGroup201Response", loadGroupsZod) } },
  { operationId: "listRoles", method: "GET", pathTemplate: "/api/v1/tenant/roles", pattern: /^\/api\/v1\/tenant\/roles$/, statuses: { 200: s("roles", "ListRoles200Response", loadRolesZod) } },
  { operationId: "createRole", method: "POST", pathTemplate: "/api/v1/tenant/roles", pattern: /^\/api\/v1\/tenant\/roles$/, statuses: { 201: s("roles", "CreateRole201Response", loadRolesZod) } },
  { operationId: "getTenantSettings", method: "GET", pathTemplate: "/api/v1/tenant/settings", pattern: /^\/api\/v1\/tenant\/settings$/, statuses: { 200: s("settings", "GetTenantSettings200Response", loadSettingsZod) } },
  { operationId: "updateTenantSettings", method: "PUT", pathTemplate: "/api/v1/tenant/settings", pattern: /^\/api\/v1\/tenant\/settings$/, statuses: { 200: s("settings", "UpdateTenantSettings200Response", loadSettingsZod) } },
  { operationId: "listSupportAccessGrants", method: "GET", pathTemplate: "/api/v1/tenant/support-access", pattern: /^\/api\/v1\/tenant\/support-access$/, statuses: { 200: s("support", "ListSupportAccessGrants200Response", loadSupportZod) } },
  { operationId: "createSupportAccessGrant", method: "POST", pathTemplate: "/api/v1/tenant/support-access", pattern: /^\/api\/v1\/tenant\/support-access$/, statuses: { 201: s("support", "CreateSupportAccessGrant201Response", loadSupportZod) } },
  { operationId: "listTenantTasks", method: "GET", pathTemplate: "/api/v1/tenant/tasks", pattern: /^\/api\/v1\/tenant\/tasks$/, statuses: { 200: s("tasks", "ListTenantTasks200Response", loadTasksZod) } },
  { operationId: "getHealth", method: "GET", pathTemplate: "/api/v1/health", pattern: /^\/api\/v1\/health$/, statuses: { 200: s("health", "GetHealth200Response", loadHealthZod) } },
]
