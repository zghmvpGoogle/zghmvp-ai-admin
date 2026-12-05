// 由 scripts/gen-msw.ts 从 backend/openapi.json 生成，禁止手改
import type { ZodType } from 'zod'

import { ChangePassword200Response, CreateDepartment201Response, CreateEmployee201Response, CreateEmployeeExport201Response, CreateEmployeeExport202Response, CreatePlan201Response, CreateRole201Response, CreateRoleAssignment201Response, CreateTenant202Response, DisableEmployee200Response, DisableTenant200Response, EnableEmployee200Response, EnableTenant200Response, EnterPlatform200Response, EnterTenant200Response, GetCurrentSession200Response, GetDepartmentTree200Response, GetEmployee200Response, GetEmployeeExport200Response, GetHealth200Response, GetPlan200Response, GetRole200Response, GetTenant200Response, GetTenantProvisioning200Response, ListEmployeeFilterOptions200Response, ListEmployees200Response, ListFieldCatalog200Response, ListMyTenants200Response, ListPermissionCatalog200Response, ListPlanPermissionOptions200Response, ListPlans200Response, ListPlatformAdmins200Response, ListRoles200Response, ListTenantAdminCandidates200Response, ListTenants200Response, Login200Response, MoveDepartment200Response, PreviewEmployeeTransfer200Response, RefreshSession200Response, ResetPlatformAdminPassword200Response, RetryTenantProvisioning202Response, TransferEmployee200Response, UpdateDepartment200Response, UpdateEmployee200Response, UpdatePlan200Response, UpdatePlanStatus200Response, UpdatePlatformAdminStatus200Response, UpdateRole200Response, UpdateTenantExpiry200Response, UpdateTenantPlan200Response } from './zod/index.zod'

export type SuccessContract = 'no-content' | 'binary' | ZodType

export interface OperationContract {
  readonly operationId: string
  readonly method: string
  readonly pathTemplate: string
  readonly pattern: RegExp
  readonly statuses: Readonly<Record<number, SuccessContract>>
}

export const operationContracts: readonly OperationContract[] = [
  { operationId: "previewEmployeeTransfer", method: "POST", pathTemplate: "/api/v1/tenant/users/employees/{employee_id}/transfer/preview", pattern: /^\/api\/v1\/tenant\/users\/employees\/[^/]+\/transfer\/preview$/, statuses: { 200: PreviewEmployeeTransfer200Response } },
  { operationId: "moveDepartment", method: "POST", pathTemplate: "/api/v1/tenant/org/departments/{department_id}/move", pattern: /^\/api\/v1\/tenant\/org\/departments\/[^/]+\/move$/, statuses: { 200: MoveDepartment200Response } },
  { operationId: "disableEmployee", method: "POST", pathTemplate: "/api/v1/tenant/users/employees/{employee_id}/disable", pattern: /^\/api\/v1\/tenant\/users\/employees\/[^/]+\/disable$/, statuses: { 200: DisableEmployee200Response } },
  { operationId: "enableEmployee", method: "POST", pathTemplate: "/api/v1/tenant/users/employees/{employee_id}/enable", pattern: /^\/api\/v1\/tenant\/users\/employees\/[^/]+\/enable$/, statuses: { 200: EnableEmployee200Response } },
  { operationId: "transferEmployee", method: "POST", pathTemplate: "/api/v1/tenant/users/employees/{employee_id}/transfer", pattern: /^\/api\/v1\/tenant\/users\/employees\/[^/]+\/transfer$/, statuses: { 200: TransferEmployee200Response } },
  { operationId: "downloadEmployeeExport", method: "GET", pathTemplate: "/api/v1/tenant/users/exports/{export_id}/file", pattern: /^\/api\/v1\/tenant\/users\/exports\/[^/]+\/file$/, statuses: { 200: 'binary' } },
  { operationId: "deleteDepartment", method: "DELETE", pathTemplate: "/api/v1/tenant/org/departments/{department_id}", pattern: /^\/api\/v1\/tenant\/org\/departments\/[^/]+$/, statuses: { 204: 'no-content' } },
  { operationId: "updateDepartment", method: "PUT", pathTemplate: "/api/v1/tenant/org/departments/{department_id}", pattern: /^\/api\/v1\/tenant\/org\/departments\/[^/]+$/, statuses: { 200: UpdateDepartment200Response } },
  { operationId: "deleteRoleAssignment", method: "DELETE", pathTemplate: "/api/v1/tenant/roles/assignments/{assignment_id}", pattern: /^\/api\/v1\/tenant\/roles\/assignments\/[^/]+$/, statuses: { 204: 'no-content' } },
  { operationId: "getEmployee", method: "GET", pathTemplate: "/api/v1/tenant/users/employees/{employee_id}", pattern: /^\/api\/v1\/tenant\/users\/employees\/[^/]+$/, statuses: { 200: GetEmployee200Response } },
  { operationId: "updateEmployee", method: "PUT", pathTemplate: "/api/v1/tenant/users/employees/{employee_id}", pattern: /^\/api\/v1\/tenant\/users\/employees\/[^/]+$/, statuses: { 200: UpdateEmployee200Response } },
  { operationId: "getEmployeeExport", method: "GET", pathTemplate: "/api/v1/tenant/users/exports/{export_id}", pattern: /^\/api\/v1\/tenant\/users\/exports\/[^/]+$/, statuses: { 200: GetEmployeeExport200Response } },
  { operationId: "listPlanPermissionOptions", method: "GET", pathTemplate: "/api/v1/platform/plans/permission-options", pattern: /^\/api\/v1\/platform\/plans\/permission-options$/, statuses: { 200: ListPlanPermissionOptions200Response } },
  { operationId: "listTenantAdminCandidates", method: "GET", pathTemplate: "/api/v1/platform/tenants/admin-candidates", pattern: /^\/api\/v1\/platform\/tenants\/admin-candidates$/, statuses: { 200: ListTenantAdminCandidates200Response } },
  { operationId: "getDepartmentTree", method: "GET", pathTemplate: "/api/v1/tenant/org/departments", pattern: /^\/api\/v1\/tenant\/org\/departments$/, statuses: { 200: GetDepartmentTree200Response } },
  { operationId: "createDepartment", method: "POST", pathTemplate: "/api/v1/tenant/org/departments", pattern: /^\/api\/v1\/tenant\/org\/departments$/, statuses: { 201: CreateDepartment201Response } },
  { operationId: "createRoleAssignment", method: "POST", pathTemplate: "/api/v1/tenant/roles/assignments", pattern: /^\/api\/v1\/tenant\/roles\/assignments$/, statuses: { 201: CreateRoleAssignment201Response } },
  { operationId: "listFieldCatalog", method: "GET", pathTemplate: "/api/v1/tenant/roles/field-catalog", pattern: /^\/api\/v1\/tenant\/roles\/field-catalog$/, statuses: { 200: ListFieldCatalog200Response } },
  { operationId: "listPermissionCatalog", method: "GET", pathTemplate: "/api/v1/tenant/roles/permission-catalog", pattern: /^\/api\/v1\/tenant\/roles\/permission-catalog$/, statuses: { 200: ListPermissionCatalog200Response } },
  { operationId: "listEmployees", method: "GET", pathTemplate: "/api/v1/tenant/users/employees", pattern: /^\/api\/v1\/tenant\/users\/employees$/, statuses: { 200: ListEmployees200Response } },
  { operationId: "createEmployee", method: "POST", pathTemplate: "/api/v1/tenant/users/employees", pattern: /^\/api\/v1\/tenant\/users\/employees$/, statuses: { 201: CreateEmployee201Response } },
  { operationId: "createEmployeeExport", method: "POST", pathTemplate: "/api/v1/tenant/users/exports", pattern: /^\/api\/v1\/tenant\/users\/exports$/, statuses: { 201: CreateEmployeeExport201Response, 202: CreateEmployeeExport202Response } },
  { operationId: "listEmployeeFilterOptions", method: "GET", pathTemplate: "/api/v1/tenant/users/filter-options", pattern: /^\/api\/v1\/tenant\/users\/filter-options$/, statuses: { 200: ListEmployeeFilterOptions200Response } },
  { operationId: "abandonTenantProvisioning", method: "POST", pathTemplate: "/api/v1/platform/tenants/{tenant_id}/provisioning/abandon", pattern: /^\/api\/v1\/platform\/tenants\/[^/]+\/provisioning\/abandon$/, statuses: { 204: 'no-content' } },
  { operationId: "retryTenantProvisioning", method: "POST", pathTemplate: "/api/v1/platform/tenants/{tenant_id}/provisioning/retry", pattern: /^\/api\/v1\/platform\/tenants\/[^/]+\/provisioning\/retry$/, statuses: { 202: RetryTenantProvisioning202Response } },
  { operationId: "forcePlatformAdminLogout", method: "POST", pathTemplate: "/api/v1/platform/admins/{account_id}/force-logout", pattern: /^\/api\/v1\/platform\/admins\/[^/]+\/force-logout$/, statuses: { 204: 'no-content' } },
  { operationId: "resetPlatformAdminPassword", method: "POST", pathTemplate: "/api/v1/platform/admins/{account_id}/reset-password", pattern: /^\/api\/v1\/platform\/admins\/[^/]+\/reset-password$/, statuses: { 200: ResetPlatformAdminPassword200Response } },
  { operationId: "updatePlatformAdminStatus", method: "PUT", pathTemplate: "/api/v1/platform/admins/{account_id}/status", pattern: /^\/api\/v1\/platform\/admins\/[^/]+\/status$/, statuses: { 200: UpdatePlatformAdminStatus200Response } },
  { operationId: "updatePlanStatus", method: "PUT", pathTemplate: "/api/v1/platform/plans/{plan_id}/status", pattern: /^\/api\/v1\/platform\/plans\/[^/]+\/status$/, statuses: { 200: UpdatePlanStatus200Response } },
  { operationId: "disableTenant", method: "POST", pathTemplate: "/api/v1/platform/tenants/{tenant_id}/disable", pattern: /^\/api\/v1\/platform\/tenants\/[^/]+\/disable$/, statuses: { 200: DisableTenant200Response } },
  { operationId: "enableTenant", method: "POST", pathTemplate: "/api/v1/platform/tenants/{tenant_id}/enable", pattern: /^\/api\/v1\/platform\/tenants\/[^/]+\/enable$/, statuses: { 200: EnableTenant200Response } },
  { operationId: "updateTenantExpiry", method: "PUT", pathTemplate: "/api/v1/platform/tenants/{tenant_id}/expiry", pattern: /^\/api\/v1\/platform\/tenants\/[^/]+\/expiry$/, statuses: { 200: UpdateTenantExpiry200Response } },
  { operationId: "updateTenantPlan", method: "PUT", pathTemplate: "/api/v1/platform/tenants/{tenant_id}/plan", pattern: /^\/api\/v1\/platform\/tenants\/[^/]+\/plan$/, statuses: { 200: UpdateTenantPlan200Response } },
  { operationId: "getTenantProvisioning", method: "GET", pathTemplate: "/api/v1/platform/tenants/{tenant_id}/provisioning", pattern: /^\/api\/v1\/platform\/tenants\/[^/]+\/provisioning$/, statuses: { 200: GetTenantProvisioning200Response } },
  { operationId: "getPlan", method: "GET", pathTemplate: "/api/v1/platform/plans/{plan_id}", pattern: /^\/api\/v1\/platform\/plans\/[^/]+$/, statuses: { 200: GetPlan200Response } },
  { operationId: "updatePlan", method: "PUT", pathTemplate: "/api/v1/platform/plans/{plan_id}", pattern: /^\/api\/v1\/platform\/plans\/[^/]+$/, statuses: { 200: UpdatePlan200Response } },
  { operationId: "getTenant", method: "GET", pathTemplate: "/api/v1/platform/tenants/{tenant_id}", pattern: /^\/api\/v1\/platform\/tenants\/[^/]+$/, statuses: { 200: GetTenant200Response } },
  { operationId: "deleteRole", method: "DELETE", pathTemplate: "/api/v1/tenant/roles/{role_id}", pattern: /^\/api\/v1\/tenant\/roles\/[^/]+$/, statuses: { 204: 'no-content' } },
  { operationId: "getRole", method: "GET", pathTemplate: "/api/v1/tenant/roles/{role_id}", pattern: /^\/api\/v1\/tenant\/roles\/[^/]+$/, statuses: { 200: GetRole200Response } },
  { operationId: "updateRole", method: "PUT", pathTemplate: "/api/v1/tenant/roles/{role_id}", pattern: /^\/api\/v1\/tenant\/roles\/[^/]+$/, statuses: { 200: UpdateRole200Response } },
  { operationId: "listPlatformAdmins", method: "GET", pathTemplate: "/api/v1/platform/admins", pattern: /^\/api\/v1\/platform\/admins$/, statuses: { 200: ListPlatformAdmins200Response } },
  { operationId: "listPlans", method: "GET", pathTemplate: "/api/v1/platform/plans", pattern: /^\/api\/v1\/platform\/plans$/, statuses: { 200: ListPlans200Response } },
  { operationId: "createPlan", method: "POST", pathTemplate: "/api/v1/platform/plans", pattern: /^\/api\/v1\/platform\/plans$/, statuses: { 201: CreatePlan201Response } },
  { operationId: "listTenants", method: "GET", pathTemplate: "/api/v1/platform/tenants", pattern: /^\/api\/v1\/platform\/tenants$/, statuses: { 200: ListTenants200Response } },
  { operationId: "createTenant", method: "POST", pathTemplate: "/api/v1/platform/tenants", pattern: /^\/api\/v1\/platform\/tenants$/, statuses: { 202: CreateTenant202Response } },
  { operationId: "login", method: "POST", pathTemplate: "/api/v1/session/login", pattern: /^\/api\/v1\/session\/login$/, statuses: { 200: Login200Response } },
  { operationId: "logout", method: "POST", pathTemplate: "/api/v1/session/logout", pattern: /^\/api\/v1\/session\/logout$/, statuses: { 204: 'no-content' } },
  { operationId: "getCurrentSession", method: "GET", pathTemplate: "/api/v1/session/me", pattern: /^\/api\/v1\/session\/me$/, statuses: { 200: GetCurrentSession200Response } },
  { operationId: "changePassword", method: "POST", pathTemplate: "/api/v1/session/password", pattern: /^\/api\/v1\/session\/password$/, statuses: { 200: ChangePassword200Response } },
  { operationId: "enterPlatform", method: "POST", pathTemplate: "/api/v1/session/platform", pattern: /^\/api\/v1\/session\/platform$/, statuses: { 200: EnterPlatform200Response } },
  { operationId: "refreshSession", method: "POST", pathTemplate: "/api/v1/session/refresh", pattern: /^\/api\/v1\/session\/refresh$/, statuses: { 200: RefreshSession200Response } },
  { operationId: "enterTenant", method: "POST", pathTemplate: "/api/v1/session/tenant", pattern: /^\/api\/v1\/session\/tenant$/, statuses: { 200: EnterTenant200Response } },
  { operationId: "listMyTenants", method: "GET", pathTemplate: "/api/v1/session/tenants", pattern: /^\/api\/v1\/session\/tenants$/, statuses: { 200: ListMyTenants200Response } },
  { operationId: "listRoles", method: "GET", pathTemplate: "/api/v1/tenant/roles", pattern: /^\/api\/v1\/tenant\/roles$/, statuses: { 200: ListRoles200Response } },
  { operationId: "createRole", method: "POST", pathTemplate: "/api/v1/tenant/roles", pattern: /^\/api\/v1\/tenant\/roles$/, statuses: { 201: CreateRole201Response } },
  { operationId: "getHealth", method: "GET", pathTemplate: "/api/v1/health", pattern: /^\/api\/v1\/health$/, statuses: { 200: GetHealth200Response } },
]
