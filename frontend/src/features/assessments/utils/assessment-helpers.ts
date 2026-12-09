import { ErrorCode } from '@/api/generated/model'
import { parseValidationDetail } from '@/components/common/form-validation'
import { ApiError, isGloballyHandledClientError } from '@/lib/api-client'
import { formatNumber } from '@/lib/format'

export const SCHEME_CODE_REGEX = /^[a-z][a-z0-9_-]{1,31}$/

export interface ResolvedAssessmentError {
  message: string
  shouldRefresh?: boolean
  isVersionConflict?: boolean
  currentVersion?: number | null
  isPermissionDenied?: boolean
  isObjectNotFound?: boolean
}

export function extractAssessmentValidationFieldErrors(
  error: unknown,
  allowedFields: readonly string[],
): Record<string, string> {
  const parsed = parseValidationDetail(error)
  if (!parsed.isValidationError || parsed.items.length === 0) {
    return {}
  }
  const allowed = new Set(allowedFields)
  const result: Record<string, string> = {}
  for (const item of parsed.items) {
    const matched = item.candidates.find((candidate) => allowed.has(candidate))
    if (matched) {
      result[matched] = result[matched] ? `${result[matched]}；${item.message}` : item.message
    }
  }
  return result
}

function readCurrentVersionFromError(error: ApiError): number | null {
  const detail = error.detail
  if (detail && typeof detail === 'object' && typeof detail.current_version === 'number') {
    return detail.current_version
  }
  return null
}

function readErrorDetailString(error: ApiError, key: string): string | null {
  const detail = error.detail
  if (detail && typeof detail === 'object') {
    const val = (detail as Record<string, unknown>)[key]
    if (typeof val === 'string' && val.trim().length > 0) {
      return val.trim()
    }
  }
  return null
}

function resolveAssessmentStateConflictMessage(
  error: ApiError,
  context?: 'scheme' | 'collaborators' | 'fetch-config' | 'formula',
): string {
  const reason = readErrorDetailString(error, 'reason')
  if (reason === 'published_immutable') {
    return '已发布的考核公式版本已永久锁定，不可修改；如需调整请基于该版本新建修订版本。'
  }
  if (reason === 'pending_approval') {
    return '当前公式版本正在双人高危审批中，暂不可修改或重新提取；如需调整请先撤回或等待审批结束。'
  }
  if (reason === 'extracting') {
    return '当前公式版本正在执行 AI 提取，请等待本次提取完成后再操作。'
  }
  if (context === 'formula') {
    return '当前考核公式状态不允许执行该操作，请刷新后核对最新状态。'
  }
  return '当前考核方案状态不允许执行该操作，请刷新后核对最新状态。'
}

export function resolveAssessmentActionError(
  error: unknown,
  options?: {
    expectedVersion?: number
    context?: 'scheme' | 'collaborators' | 'fetch-config' | 'formula'
  },
): ResolvedAssessmentError | null {
  if (isGloballyHandledClientError(error)) {
    return null
  }
  if (!(error instanceof ApiError)) {
    return { message: '网络连接异常，操作未能完成，请检查网络后重试' }
  }

  const isFormulaContext = options?.context === 'formula'
  const versionPrefix = isFormulaContext ? 'r' : 'v'
  const objectLabel = isFormulaContext ? '公式版本' : '方案版本'

  switch (error.code) {
    case ErrorCode.AUTH_REQUIRED:
    case ErrorCode.AUTH_TOKEN_EXPIRED:
    case ErrorCode.AUTH_SESSION_REVOKED:
    case ErrorCode.AUTH_SESSION_STALE:
    case ErrorCode.PASSWORD_CHANGE_REQUIRED:
    case ErrorCode.TENANT_SELECTION_REQUIRED:
    case ErrorCode.TENANT_UNAVAILABLE:
    case ErrorCode.TENANT_MAINTENANCE:
    case ErrorCode.SYSTEM_MAINTENANCE:
    case ErrorCode.ANNOUNCEMENT_ACK_REQUIRED:
      return null
    case ErrorCode.OBJECT_VERSION_CONFLICT: {
      const currentVersion = readCurrentVersionFromError(error)
      const expectedVersion = options?.expectedVersion
      if (expectedVersion !== undefined && currentVersion !== null) {
        return {
          message: `${objectLabel}冲突：当前提交基于 ${versionPrefix}${formatNumber(expectedVersion)}，服务端已更新至 ${versionPrefix}${formatNumber(currentVersion)}。请刷新最新数据后再重新编辑保存。`,
          shouldRefresh: true,
          isVersionConflict: true,
          currentVersion,
        }
      }
      if (currentVersion !== null) {
        return {
          message: `${objectLabel}冲突：服务端最新版本号已变更为 ${versionPrefix}${formatNumber(currentVersion)}，请刷新最新数据后重试。`,
          shouldRefresh: true,
          isVersionConflict: true,
          currentVersion,
        }
      }
      if (expectedVersion !== undefined) {
        return {
          message: `${objectLabel}冲突：当前编辑版本 ${versionPrefix}${formatNumber(expectedVersion)} 已过期，记录已被他人修改，请刷新最新数据后重试。`,
          shouldRefresh: true,
          isVersionConflict: true,
          currentVersion: null,
        }
      }
      return {
        message: `${objectLabel}冲突：目标记录已被他人修改，请刷新最新数据后重试。`,
        shouldRefresh: true,
        isVersionConflict: true,
        currentVersion: null,
      }
    }
    case ErrorCode.PERMISSION_DENIED:
      return {
        message:
          options?.context === 'collaborators'
            ? '对象级授权拒绝：仅考核方案负责人或具备目标部门域方案管理权限的管理员可维护协作者。'
            : options?.context === 'fetch-config'
              ? '权限不足或对象级授权拒绝：仅具备方案管理权限且拥有该方案编辑权的成员可修改取数配置。'
              : isFormulaContext
                ? '权限不足或对象级授权拒绝：当前账号缺少考核公式编辑权限，或仅具备该方案的只读协作权限。'
                : '权限不足或对象级授权拒绝：当前账号缺少目标部门域的方案管理权限，或仅具备该方案的只读协作权限。',
        isPermissionDenied: true,
      }
    case ErrorCode.NOT_FOUND:
      return {
        message: isFormulaContext
          ? '目标公式版本或关联暂存文档不存在，或当前账号未被授予该方案的对象级访问权限。'
          : '目标考核方案不存在，或当前账号未被授予该方案的对象级访问权限。',
        shouldRefresh: true,
        isObjectNotFound: true,
      }
    case ErrorCode.PLAN_LIMIT_EXCEEDED:
      return {
        message: '当前租户功能套餐未开通考核方案或 AI 提取配额不足，请联系平台管理员调整套餐。',
      }
    case ErrorCode.ASSESSMENT_STATE_CONFLICT:
      return {
        message: resolveAssessmentStateConflictMessage(error, options?.context),
        shouldRefresh: true,
      }
    case ErrorCode.AI_UNAVAILABLE:
      return {
        message: 'AI 提取服务暂不可用，请检查模型配置或稍后重试。',
      }
    case ErrorCode.RATE_LIMITED:
      return {
        message: '请求过于频繁，请稍后重试。',
      }
    case ErrorCode.VALIDATION_FAILED:
      return {
        message: '输入参数校验未通过，请核对表单提示或文档格式后重试。',
      }
    default:
      return {
        message: isFormulaContext ? '考核公式操作未能完成，请稍后重试。' : '考核方案操作未能完成，请稍后重试。',
      }
  }
}

export function resolveAssessmentPageLoadError(error: unknown): {
  title: string
  description: string
  kind: 'permission' | 'not_found' | 'plan' | 'generic'
} {
  if (error instanceof ApiError) {
    if (error.code === ErrorCode.PERMISSION_DENIED) {
      return {
        kind: 'permission',
        title: '无权访问该考核方案',
        description: '当前账号缺少访问该考核方案所需的功能权限或部门域授权，请联系租户管理员确认权限配置。',
      }
    }
    if (error.code === ErrorCode.NOT_FOUND) {
      return {
        kind: 'not_found',
        title: '无法访问该考核方案',
        description:
          '该考核方案不存在，或当前账号未被授予该方案的对象级访问权限（仅方案负责人、部门域管理者与受邀协作者可查看）。',
      }
    }
    if (error.code === ErrorCode.PLAN_LIMIT_EXCEEDED) {
      return {
        kind: 'plan',
        title: '当前套餐未开通考核方案功能',
        description: '当前租户功能套餐不包含考核方案权限，请联系平台管理员调整套餐配置。',
      }
    }
  }
  return {
    kind: 'generic',
    title: '加载考核方案详情失败',
    description: '获取考核方案信息时发生异常，请检查网络后点击重试。',
  }
}

export interface ResolvedFetchPreviewError {
  kind:
    | 'missing_columns'
    | 'timeout'
    | 'invalid_sql'
    | 'not_configured'
    | 'data_source'
    | 'query_failed'
    | 'permission'
    | 'generic'
  title: string
  description: string
  missingColumns: string[]
  returnedColumns: string[]
  missingKeyColumn: boolean
  keyColumn: string | null
}

function readStringArray(value: unknown): string[] {
  if (!Array.isArray(value)) {
    return []
  }
  return value.filter((item): item is string => typeof item === 'string' && item.trim().length > 0)
}

export function resolveFetchPreviewError(error: unknown): ResolvedFetchPreviewError | null {
  if (isGloballyHandledClientError(error)) {
    return null
  }
  if (!(error instanceof ApiError)) {
    return {
      kind: 'generic',
      title: '取数预览请求失败',
      description: '网络连接异常，未能完成取数预览，请检查网络后重试。',
      missingColumns: [],
      returnedColumns: [],
      missingKeyColumn: false,
      keyColumn: null,
    }
  }

  if (
    error.code === ErrorCode.AUTH_REQUIRED ||
    error.code === ErrorCode.AUTH_TOKEN_EXPIRED ||
    error.code === ErrorCode.AUTH_SESSION_REVOKED ||
    error.code === ErrorCode.AUTH_SESSION_STALE ||
    error.code === ErrorCode.PASSWORD_CHANGE_REQUIRED ||
    error.code === ErrorCode.TENANT_SELECTION_REQUIRED ||
    error.code === ErrorCode.TENANT_UNAVAILABLE ||
    error.code === ErrorCode.TENANT_MAINTENANCE ||
    error.code === ErrorCode.SYSTEM_MAINTENANCE ||
    error.code === ErrorCode.ANNOUNCEMENT_ACK_REQUIRED
  ) {
    return null
  }

  if (error.code === ErrorCode.PERMISSION_DENIED) {
    return {
      kind: 'permission',
      title: '无权执行取数预览',
      description: '当前账号无权覆盖未保存的取数配置，或当前会话不允许连接外部业务库执行预览。',
      missingColumns: [],
      returnedColumns: [],
      missingKeyColumn: false,
      keyColumn: null,
    }
  }

  if (error.code === ErrorCode.NOT_FOUND) {
    return {
      kind: 'generic',
      title: '考核方案不存在或无访问权限',
      description: '请刷新页面确认方案是否存在或当前账号是否具备访问权限。',
      missingColumns: [],
      returnedColumns: [],
      missingKeyColumn: false,
      keyColumn: null,
    }
  }

  if (error.code === ErrorCode.VALIDATION_FAILED) {
    const detail = error.detail && typeof error.detail === 'object' ? error.detail : null
    const reason = detail && typeof detail.reason === 'string' ? detail.reason : null
    const parsedFields = parseValidationDetail(error)
    const firstFieldMsg = parsedFields.items[0]?.message ?? null

    if (reason === 'missing_required_columns') {
      const missingColumns = readStringArray(detail?.missing_columns)
      const returnedColumns = readStringArray(detail?.returned_columns)
      const missingKeyColumn = detail?.missing_key_column === true
      const keyColumn = typeof detail?.key_column === 'string' ? detail.key_column : null
      return {
        kind: 'missing_columns',
        title: missingKeyColumn ? '取数结果缺少员工工号列或公式必填列' : '取数结果缺少已发布公式必填输入列',
        description: firstFieldMsg ?? '请在取数 SQL 的 SELECT 列清单中补齐下方缺失列后重新预览。',
        missingColumns,
        returnedColumns,
        missingKeyColumn,
        keyColumn,
      }
    }

    if (reason === 'fetch_query_timeout') {
      const timeoutSeconds = typeof detail?.timeout_seconds === 'number' ? detail.timeout_seconds : null
      return {
        kind: 'timeout',
        title: '取数查询执行超时',
        description:
          timeoutSeconds !== null
            ? `查询超过 ${formatNumber(timeoutSeconds)} 秒上限已自动中止。建议在 WHERE 子句中使用 $effective_month 缩小数据范围，或减少不必要的全表关联。`
            : '取数查询执行超时已自动中止，请优化 SQL 筛选条件后重试。',
        missingColumns: [],
        returnedColumns: [],
        missingKeyColumn: false,
        keyColumn: null,
      }
    }

    if (reason === 'invalid_readonly_sql') {
      return {
        kind: 'invalid_sql',
        title: '只读 SQL 校验未通过',
        description: firstFieldMsg ?? '仅允许单条只读 SELECT / WITH 查询语句，禁止写入语句、多语句及未支持的命名参数。',
        missingColumns: [],
        returnedColumns: [],
        missingKeyColumn: false,
        keyColumn: null,
      }
    }

    if (reason === 'fetch_config_not_configured') {
      return {
        kind: 'not_configured',
        title: '尚未配置取数数据源与 SQL',
        description: '请先选择只读业务数据源并填写取数 SQL，再执行按月预览。',
        missingColumns: [],
        returnedColumns: [],
        missingKeyColumn: false,
        keyColumn: null,
      }
    }

    if (
      reason === 'data_source_disabled' ||
      reason === 'data_source_no_allowed_tables' ||
      reason === 'data_source_not_found'
    ) {
      return {
        kind: 'data_source',
        title: '业务数据源不可用',
        description: firstFieldMsg ?? '所选业务数据源不存在、已停用或尚未配置白名单表，请先检查业务数据源设置。',
        missingColumns: [],
        returnedColumns: [],
        missingKeyColumn: false,
        keyColumn: null,
      }
    }

    if (reason === 'fetch_query_failed') {
      return {
        kind: 'query_failed',
        title: '取数 SQL 执行失败',
        description: firstFieldMsg ?? '请检查 SQL 语法、表名是否已加入数据源白名单以及数据库连接状态。',
        missingColumns: [],
        returnedColumns: [],
        missingKeyColumn: false,
        keyColumn: null,
      }
    }

    return {
      kind: 'generic',
      title: '预览参数校验未通过',
      description: firstFieldMsg ?? '请检查预览月份（YYYY-MM）与参数配置后重试。',
      missingColumns: [],
      returnedColumns: [],
      missingKeyColumn: false,
      keyColumn: null,
    }
  }

  return {
    kind: 'generic',
    title: '取数预览执行失败',
    description: '执行取数预览时发生异常，请稍后重试。',
    missingColumns: [],
    returnedColumns: [],
    missingKeyColumn: false,
    keyColumn: null,
  }
}
