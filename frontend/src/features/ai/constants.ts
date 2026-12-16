import {
  AiContextRouteName,
  type AiPromptVersionItem,
  AiProviderCode,
  AiScene,
  AiWritingAssistMode,
  ConnectionTestResultKind,
  ErrorCode,
} from '@/api/generated/model'
import { ApiError } from '@/lib/api-client'
import { resolveUnexpectedErrorMessage } from '@/lib/chunk-error'
import { EMPTY_DISPLAY, formatNumber } from '@/lib/format'

export const AI_PERMISSIONS = {
  platformRead: 'platform:ai:read',
  platformEdit: 'platform:ai:edit',
  settingRead: 'ai:setting:read',
  settingEdit: 'ai:setting:edit',
  usageRead: 'ai:usage:read',
  assistantUse: 'ai:assistant:use',
} as const

/** 已签定的租户工作区页面语境路由名集合（直接源自后端 OpenAPI 枚举 AiContextRouteName） */
export const AI_CONTEXT_ROUTES: readonly AiContextRouteName[] = Object.values(AiContextRouteName)

export const AI_CONTEXT_ROUTE_SET: ReadonlySet<string> = new Set<string>(AI_CONTEXT_ROUTES)

export const AI_CONTEXT_ROUTE_LABELS: Readonly<Record<AiContextRouteName, string>> = {
  [AiContextRouteName.tenantworkspace]: '工作台',
  [AiContextRouteName.tenantusers]: '用户管理',
  [AiContextRouteName.tenantdepartments]: '部门管理',
  [AiContextRouteName.tenantroles]: '角色权限',
  [AiContextRouteName.tenantgroups]: '用户组管理',
  [AiContextRouteName['tenantpermission-holders']]: '权限归属查询',
  [AiContextRouteName['tenantpermission-templates']]: '权限模板',
  [AiContextRouteName['tenanttemporary-grants']]: '临时授权',
  [AiContextRouteName['tenantsod-rules']]: '职责分离规则',
  [AiContextRouteName.tenantapprovals]: '高危审批',
  [AiContextRouteName['tenantsupport-access']]: '排障授权',
  [AiContextRouteName.tenantsettings]: '系统参数',
  [AiContextRouteName.tenantdictionaries]: '数据字典',
  [AiContextRouteName.tenantfiles]: '文件管理',
  [AiContextRouteName.tenanttasks]: '任务中心',
  [AiContextRouteName.tenantmessages]: '消息中心',
  [AiContextRouteName.tenantannouncements]: '公告管理',
  [AiContextRouteName['tenantannouncements-edit']]: '公告编辑',
  [AiContextRouteName['tenantannouncements-detail']]: '公告详情',
  [AiContextRouteName.tenantaudit]: '操作审计',
  [AiContextRouteName['tenantai-settings']]: 'AI 管理',
  [AiContextRouteName.tenantprofile]: '个人中心',
  [AiContextRouteName['tenantmy-delegation']]: '我的委托',
}

export function resolveAiContextRouteFromPathname(pathname: string): AiContextRouteName {
  const normalized = pathname.length > 1 && pathname.endsWith('/') ? pathname.slice(0, -1) : pathname
  if (normalized === '/system/users' || normalized.startsWith('/system/users/')) {
    return AiContextRouteName.tenantusers
  }
  if (normalized === '/system/departments' || normalized.startsWith('/system/departments/')) {
    return AiContextRouteName.tenantdepartments
  }
  if (normalized === '/system/roles' || normalized.startsWith('/system/roles/')) {
    return AiContextRouteName.tenantroles
  }
  if (normalized === '/system/groups' || normalized.startsWith('/system/groups/')) {
    return AiContextRouteName.tenantgroups
  }
  if (normalized === '/system/permission-holders' || normalized.startsWith('/system/permission-holders/')) {
    return AiContextRouteName['tenantpermission-holders']
  }
  if (normalized === '/system/permission-templates' || normalized.startsWith('/system/permission-templates/')) {
    return AiContextRouteName['tenantpermission-templates']
  }
  if (normalized === '/system/temporary-grants' || normalized.startsWith('/system/temporary-grants/')) {
    return AiContextRouteName['tenanttemporary-grants']
  }
  if (normalized === '/system/sod-rules' || normalized.startsWith('/system/sod-rules/')) {
    return AiContextRouteName['tenantsod-rules']
  }
  if (normalized === '/system/approvals' || normalized.startsWith('/system/approvals/')) {
    return AiContextRouteName.tenantapprovals
  }
  if (normalized === '/system/support-access' || normalized.startsWith('/system/support-access/')) {
    return AiContextRouteName['tenantsupport-access']
  }
  if (normalized === '/system/settings' || normalized.startsWith('/system/settings/')) {
    return AiContextRouteName.tenantsettings
  }
  if (normalized === '/system/dictionaries' || normalized.startsWith('/system/dictionaries/')) {
    return AiContextRouteName.tenantdictionaries
  }
  if (normalized === '/system/files' || normalized.startsWith('/system/files/')) {
    return AiContextRouteName.tenantfiles
  }
  if (normalized === '/tasks' || normalized.startsWith('/tasks/')) {
    return AiContextRouteName.tenanttasks
  }
  if (normalized === '/messages' || normalized.startsWith('/messages/')) {
    return AiContextRouteName.tenantmessages
  }
  if (normalized === '/system/announcements/new') {
    return AiContextRouteName['tenantannouncements-edit']
  }
  if (normalized.startsWith('/system/announcements/') && !normalized.endsWith('/stats')) {
    return AiContextRouteName['tenantannouncements-edit']
  }
  if (normalized === '/system/announcements' || normalized.startsWith('/system/announcements/')) {
    return AiContextRouteName.tenantannouncements
  }
  if (normalized.startsWith('/announcements/')) {
    return AiContextRouteName['tenantannouncements-detail']
  }
  if (normalized === '/system/audit' || normalized.startsWith('/system/audit/')) {
    return AiContextRouteName.tenantaudit
  }
  if (normalized === '/system/ai-settings' || normalized.startsWith('/system/ai-settings/')) {
    return AiContextRouteName['tenantai-settings']
  }
  if (normalized === '/profile' || normalized.startsWith('/profile/')) {
    return AiContextRouteName.tenantprofile
  }
  if (normalized === '/me/delegations' || normalized.startsWith('/me/delegations/')) {
    return AiContextRouteName['tenantmy-delegation']
  }
  return AiContextRouteName.tenantworkspace
}

export function routePromptOption(prompt: AiPromptVersionItem) {
  const unsupportedReason =
    prompt.scene === AiScene.analysis_chat
      ? ['v1', 'v2'].includes(prompt.version)
        ? '不支持代码起草与自主规划'
        : prompt.version === 'v3'
          ? '不支持自主规划'
          : prompt.version === 'v4'
            ? '不支持自然语言条件提案'
            : null
      : null
  const disabled = unsupportedReason !== null
  return {
    value: prompt.version,
    label: `${prompt.version} · ${unsupportedReason ?? prompt.title}`,
    disabled,
  }
}

export const AI_SCENE_ORDER: readonly AiScene[] = [
  AiScene.assistant_chat,
  AiScene.analysis_chat,
  AiScene.list_filter,
  AiScene.record_summary,
  AiScene.form_fill,
  AiScene.announcement_draft,
]

export const AI_SCENE_META: Readonly<Record<AiScene, { title: string; description: string }>> = {
  [AiScene.assistant_chat]: {
    title: '全局 AI 助手对话',
    description: '租户工作区右侧助手侧栏的多轮对话、只读查询工具与受控写入确认',
  },
  [AiScene.analysis_chat]: {
    title: '分析画布问答',
    description: '解读获授权的画布结构和受保护汇总。改动提案经用户确认后应用到草稿。',
  },
  [AiScene.list_filter]: {
    title: '列表自然语言筛选',
    description: '将中文意图转换为受限员工列表筛选条件，回填筛选栏供人工核对',
  },
  [AiScene.record_summary]: {
    title: '受限记录摘要',
    description: '按当前用户权限重取员工记录，剔除敏感标识后生成摘要',
  },
  [AiScene.form_fill]: {
    title: '表单智能预填',
    description: '将自然语言描述转换为公告草稿白名单表单字段建议',
  },
  [AiScene.announcement_draft]: {
    title: '公告写作辅助',
    description: '起草、润色、改写或总结公告正文，输出白名单富文本',
  },
}

export const AI_PROVIDER_LABELS: Readonly<Record<AiProviderCode, string>> = {
  [AiProviderCode.deepseek]: 'DeepSeek（官方）',
  [AiProviderCode.dashscope_cn]: '通义千问（阿里云百炼·中国内地）',
  [AiProviderCode.dev_local]: '开发测试模型（仅开发环境）',
}

export type AiChipTone = 'default' | 'accent' | 'success' | 'warning' | 'danger'

export const CONNECTION_TEST_RESULT_META: Readonly<
  Record<ConnectionTestResultKind, { label: string; tone: AiChipTone }>
> = {
  [ConnectionTestResultKind.ok]: { label: '连接成功', tone: 'success' },
  [ConnectionTestResultKind.auth_failed]: { label: '认证失败', tone: 'danger' },
  [ConnectionTestResultKind.timeout]: { label: '请求超时', tone: 'warning' },
  [ConnectionTestResultKind.rate_limited]: { label: '触发限流', tone: 'warning' },
  [ConnectionTestResultKind.server_error]: { label: '服务端错误', tone: 'danger' },
  [ConnectionTestResultKind.model_not_found]: { label: '模型不存在', tone: 'danger' },
  [ConnectionTestResultKind.network_error]: { label: '网络不可达', tone: 'danger' },
}

export const AI_TOOL_TITLES: Readonly<Record<string, string>> = {
  analysis_propose: '提出画布改动',
  analysis_draft_python: '起草 Python',
  analysis_draft_sql: '起草 SQL',
  analysis_draft_formula: '起草公式',
  analysis_describe: '查看画布结构',
  analysis_read_facts: '读取受保护汇总',
  employee_search: '查询员工列表',
  employee_get: '查看员工详情',
  announcement_list_drafts: '列出可编辑公告草稿',
  announcement_get_draft: '读取公告草稿详情',
  announcement_update_draft: '修改公告草稿',
}

export const AI_WRITING_MODE_META: Readonly<Record<AiWritingAssistMode, { label: string; placeholder: string }>> = {
  [AiWritingAssistMode.draft]: {
    label: '起草',
    placeholder: '描述要起草的公告主题、关键时间与注意事项…',
  },
  [AiWritingAssistMode.polish]: {
    label: '润色',
    placeholder: '补充润色方向（如更正式、精简措辞，可留空）…',
  },
  [AiWritingAssistMode.rewrite]: {
    label: '改写',
    placeholder: '说明改写目标（如按要点分段、面向全员口径）…',
  },
  [AiWritingAssistMode.summarize]: {
    label: '总结',
    placeholder: '说明总结重点（如提炼三条核心行动项，可留空）…',
  },
}

export const AI_VOID_REASON_LABELS: Readonly<Record<string, string>> = {
  expired: '已过期',
  session_changed: '会话已变更',
  version_conflict: '草稿已被他人更新',
  not_found: '目标不存在或无权查看',
  permission_denied: '无操作权限',
  permission_changed: '权限已变更',
  state_invalid: '对象状态不再允许此操作',
  args_mismatch: '参数校验不通过',
  consumed: '凭证已被消费',
  decision_locked: '决定已锁定',
  conversation_deleted: '会话已删除',
  user_rejected: '已取消',
  user_cancelled_batch: '已放弃该确认批次',
  resume_interrupted: '续跑连接中断',
  batch_incomplete: '仍有未处理的待确认操作',
  already_resumed: '该批次确认已完成恢复',
}

export function formatVoidReason(reason: string | null | undefined): string {
  if (!reason) {
    return '凭证已失效'
  }
  return AI_VOID_REASON_LABELS[reason] ?? reason
}

const VALIDATION_FIELD_CODE_MESSAGES: Readonly<Record<string, string>> = {
  ai_provider_not_approved: '仅允许配置平台核准清单内的 AI 供应商',
  ai_dev_provider_forbidden: '当前非开发环境，禁止配置或启用开发测试供应商',
  ai_dev_base_url_invalid: '开发测试地址仅允许 https:// 或回环地址（127.0.0.1 / localhost / ::1）',
  ai_model_name_invalid: '模型标识名格式无效，请检查后重试',
  ai_model_in_use: '该模型正在被平台默认路由或租户场景路由引用，请先切换引用后再停用',
  ai_model_disabled: '所选模型已停用或所属供应商未启用，请选择其他已启用模型',
  ai_route_same_model: '备用模型不能与主用模型相同',
  ai_tenant_key_missing: '所选模型所属供应商尚未配置本租户自有密钥，请先在「自有密钥」页签完成配置',
  ai_tenant_key_in_use: '该租户自有密钥正在被场景模型路由引用，请先将对应场景改回平台额度或其他模型后再清除',
  ai_prompt_version_incompatible: '该版本不支持自然语言条件提案与自主探索规划，请选择 v5。',
  ai_prompt_version_unknown: '所选提示词版本未登记，请刷新后重新选择',
  ai_secret_too_short: 'API 密钥长度不足，至少需要 12 个字符',
  ai_page_key_unknown: '未登记的页面 AI 能力键',
  ai_context_route_unknown: '未登记的页面语境路由名',
}

export function extractValidationFieldCode(detail: ApiError['detail']): string | null {
  if (!detail || !Array.isArray(detail.fields)) {
    return null
  }
  for (const entry of detail.fields) {
    if (typeof entry === 'object' && entry !== null) {
      const code = (entry as Record<string, unknown>).code
      if (typeof code === 'string') {
        return code
      }
    }
  }
  return null
}

export function formatAiErrorMessage(error: unknown, fallback: string): string {
  if (!(error instanceof ApiError)) {
    return resolveUnexpectedErrorMessage(error, fallback)
  }
  switch (error.code) {
    case ErrorCode.PLAN_LIMIT_EXCEEDED: {
      const quota = typeof error.detail?.quota === 'string' ? error.detail.quota : null
      if (quota === 'ai_monthly_tokens') {
        const limit = typeof error.detail?.limit === 'number' ? error.detail.limit : null
        const used = typeof error.detail?.used === 'number' ? error.detail.used : null
        if (limit !== null && used !== null) {
          return `本月平台 AI 额度已用尽（已用 ${formatNumber(used)} / 上限 ${formatNumber(limit)} Token），请联系管理员调整套餐或改用租户自有密钥`
        }
        return '本月平台 AI 额度已用尽，请联系管理员调整套餐或改用租户自有密钥'
      }
      return '已达到套餐资源上限，请稍后再试'
    }
    case ErrorCode.RATE_LIMITED: {
      const retryAfter = typeof error.detail?.retry_after_seconds === 'number' ? error.detail.retry_after_seconds : null
      return retryAfter !== null
        ? `AI 请求过于频繁，请 ${formatNumber(retryAfter)} 秒后再试`
        : 'AI 请求过于频繁，请稍后再试'
    }
    case ErrorCode.AI_UNAVAILABLE: {
      const reason = typeof error.detail?.reason === 'string' ? error.detail.reason : null
      if (reason === 'tenant_key_missing') {
        return '当前场景配置为使用本租户密钥，但对应供应商密钥未配置或已清除'
      }
      if (reason === 'route_not_configured') {
        return '当前 AI 场景尚未配置可用模型路由，请联系管理员完成配置'
      }
      if (reason === 'invalid_model_output') {
        return 'AI 返回的结构化结果不符合规范，请调整描述后重试'
      }
      return 'AI 服务暂时不可用，请稍后重试'
    }
    case ErrorCode.AI_CONVERSATION_BUSY:
      return '当前会话正在生成回复，请等待本轮完成后再发送'
    case ErrorCode.AI_CONFIRMATION_INVALID: {
      const reason = typeof error.detail?.reason === 'string' ? error.detail.reason : null
      if (reason === 'batch_pending') {
        return '请先处理待确认操作'
      }
      return `确认凭证不可用（${formatVoidReason(reason)}），请让 AI 重新发起`
    }
    case ErrorCode.OBJECT_VERSION_CONFLICT: {
      const currentVersion = typeof error.detail?.current_version === 'number' ? error.detail.current_version : null
      return currentVersion !== null
        ? `数据已被他人更新（最新版本 v${formatNumber(currentVersion)}），请刷新后重试`
        : '数据已被他人更新，请刷新后重试'
    }
    case ErrorCode.ANNOUNCEMENT_ACK_REQUIRED:
      return '您有未确认的强制公告，请先完成阅读确认后再使用 AI 功能'
    case ErrorCode.PERMISSION_DENIED:
      return '您没有执行该 AI 操作的权限'
    case ErrorCode.NOT_FOUND:
      return '目标记录或会话不存在，或您无权访问'
    case ErrorCode.VALIDATION_FAILED: {
      const fieldCode = extractValidationFieldCode(error.detail)
      if (fieldCode !== null && VALIDATION_FIELD_CODE_MESSAGES[fieldCode] !== undefined) {
        return VALIDATION_FIELD_CODE_MESSAGES[fieldCode]
      }
      return error.response.message || fallback
    }
    default:
      return error.response.message || fallback
  }
}

export function formatCnyAmount(value: string | number | null | undefined): string {
  if (value === null || value === undefined || value === '') {
    return EMPTY_DISPLAY
  }
  const num = typeof value === 'number' ? value : Number(value)
  if (Number.isNaN(num)) {
    return EMPTY_DISPLAY
  }
  return `¥${formatNumber(num, { minimumFractionDigits: 2, maximumFractionDigits: 4 })}`
}

export function getCurrentShanghaiMonth(now: Date = new Date()): string {
  const formatter = new Intl.DateTimeFormat('zh-CN', {
    timeZone: 'Asia/Shanghai',
    year: 'numeric',
    month: '2-digit',
  })
  const parts = new Map<Intl.DateTimeFormatPartTypes, string>()
  for (const part of formatter.formatToParts(now)) {
    parts.set(part.type, part.value)
  }
  const year = parts.get('year') ?? '2026'
  const month = parts.get('month') ?? '01'
  return `${year}-${month}`
}
