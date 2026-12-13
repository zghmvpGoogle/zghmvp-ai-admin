## Web 与接口层

接口层只做三件事：校验输入、校验权限、调用服务层，不写业务逻辑和计算。

**FastAPI + Pydantic**

- 每个接口的入参和出参都用 Pydantic 模型声明，放在所属业务模块的 `app/modules/<领域>/schemas.py`。
- FastAPI 据此自动生成 OpenAPI 文档；前端用它自动生成 TypeScript 类型和请求函数。后端改了字段，前端重新生成后编译即报错，AI 能自己发现并修改。
- 接口统一加 `/api/v1` 前缀；分页、排序、筛选参数格式全站一致，与前端 URL 参数一一对应。
- 错误统一返回 `{code, message, detail}`，`message` 为中文，可直接展示给用户；`code` 是稳定的机器码，前端只按 `code` 分支处理，不解析 `message`。

**接口契约**

页面清单本身不能作为开发和验收依据。每个页面开工前，先有一份经主人签定的“页面字段与操作表”，再据此写接口契约；契约齐了才分给前后端各自实现。

- 页面字段与操作表按批签定，不一次写完整个平台。第一批全部 6 页（首个平台管理员与认证三页，以及开通租户、选择租户、受限的用户列表含敏感字段）均已签定（见下方及 ADR 0014）。个人中心紧跟第 4 个切片交付；服务账号、季度权限复核、分片续传放 v1 尾批按需排入。任何删减既定 v1 功能的调整另行确认。

*已签定：首管与认证（2026-12-04）*

| 页面 | 字段 | 操作与约束 |
| --- | --- | --- |
| 登录 | 账号（用户名或邮箱）、密码 | 登录（建立待选租户会话）；按返回的下一步进入首次改密或选择工作区 |
| 首次强制改密 | 当前密码、新密码、确认新密码 | 提交改密；完成后会话进入下一步 |
| 平台管理员管理 | 列表：账号、姓名、邮箱、状态、最后登录时间 | 重置密码（记平台审计，对方下次登录强制改密）、强制下线、启用 / 禁用；任何操作不得导致可用平台管理员为 0 |

*已签定：开通租户、选择租户、受限用户列表（2026-12-04，完整约束见 ADR 0014）*

| 页面 | 所属会话 / 路由分组 | 字段清单 | 操作与约束 | AI 工具归类（v1） |
| --- | --- | --- | --- | --- |
| 开通租户与租户管理（含套餐分配） | 平台管理（`_platform/tenants`） | **列表**：租户编码（唯一不可改，用于 `tenant_<code/id>`）、租户名称、绑定套餐、状态（开通中 / 已就绪 / 维护中 / 已停用 / 已到期 / 开通失败）、当前库迁移版本、开通进度步骤（1–6）、到期时间、创建时间；**创建表单**：租户编码、租户名称、绑定套餐、到期时间（选填）、初始租户管理员账号（选已有平台账号或新建账号：用户名、姓名、邮箱，新建自动生成一次性初始密码并强制首次改密） | 发起开通（提交异步任务，立即返回任务 ID 与 6 步进度）、查看进度、失败续跑、放弃开通（仅开通中 / 失败态可物理删库并清理平台登记）、停用 / 启用租户、修改套餐 / 到期时间；仅“已就绪”租户接业务流量；删除已就绪租户属平台一级高危 | 全部禁止 |
| 选择租户（工作区入口） | 待选租户 / 限用途（`_public/select-tenant`） | 可进入租户卡片列表：租户名称、租户编码、本人在该租户的员工姓名与主部门、租户状态标签（`我的租户列表` 接口返回当前账号成员正常且租户状态为 `ready` / `maintenance` / `expired` 的租户，`disabled` 已停用租户不返回；前端将 `ready` 渲染为可进入卡片，将 `maintenance` / `expired` 灰显并标注不可进入原因；后端进入租户接口硬校验仅 `ready` 放行）；具平台管理员身份时独立展示「进入平台管理」入口卡片 | 选择并进入某租户（递增 `session_version`、签发新 AT、写入 `current_tenant_id`）、进入平台管理、退出登录；仅 1 个可进入工作区且非双身份时登录自动进入；顶栏切换器走同一接口并经 BroadcastChannel 全标签同步（ADR 0007） | 全部禁止 |
| 受限用户列表（租户员工管理） | 租户工作（`_tenant/system/users`） | **列表**：员工编号、姓名、登录账号、邮箱、**手机号**（按记录所属部门域逐域输出明文 / `138****5678` 脱敏 / 隐藏 `null`）、主部门、兼职部门列表、岗位、所属角色标签、租户成员状态（正常 / 已停用）、最后登录时间；**详情 / 表单**：上述基础字段 + 部门归属 + 角色分配（含生效部门域） | 条件筛选（关键字、部门含下级、成员状态、角色）+ 排序 + 服务端分页（默认 20 / 上限 100）、查看详情、新建 / 编辑员工、调岗（提示并按配置回收原部门角色）、停用 / 启用本租户成员关系（仅影响本租户，ADR 0002）、后端导出（选“当前页”或“当前筛选全部”，需独立导出权限码 `user:employee:export`） | 只读：`<AiFilter>`、`<AiSummary>`；禁止：新建 / 编辑 / 调岗 / 停用 / 导出 |

*已签定：系统参数、个人中心与数据字典（S4，见 #94）*

| 页面 | 所属会话 / 路由分组 | 字段清单 | 操作与约束 | AI 工具归类（v1） |
| --- | --- | --- | --- | --- |
| 平台系统参数 | 平台管理（`_platform/platform/settings`） | 按分类分组的全部声明项：标题、说明、当前值、默认值、单位、范围、是否允许租户覆盖与方向、生效方式、最近修改人与时间；敏感项只显示“已配置 ••••末四位” | 批量修改并保存、单项恢复默认、敏感项更换 / 清除；整批原子校验、版本冲突提示刷新 | 全部禁止 |
| 租户系统参数 | 租户工作（`_tenant/system/settings`） | 允许租户覆盖的项：标题、说明、平台值、本租户覆盖值、生效值、可选区间提示、覆盖是否生效 | 批量修改并保存、单项恢复平台默认；调松被拒并标在该项；平台已强制开启的布尔项锁定 | 全部禁止 |
| 个人中心 | 平台管理（`_platform/platform/profile`）、租户工作（`_tenant/profile`） | 账号信息（登录账号、姓名、邮箱、最后登录、密码最近修改、创建时间）；员工资料（租户内只读：工号、员工姓名、主部门、兼职部门、岗位、手机号原文、角色与生效部门域）；登录设备列表（设备、IP、工作区、登录时间、最近活动、空闲到期、当前设备标记） | 编辑姓名 / 邮箱（改邮箱需当前密码）；修改密码（复用 `changePassword`，成功后其他会话全部失效）；下线指定会话、下线其他全部设备；当前会话不能在列表下线 | 全部禁止 |
| 数据字典 | 租户工作（`_tenant/system/dictionaries`） | 类型：编码、名称、说明、状态、内置、排序、字典项数、更新时间；字典项：值、显示名称、标签颜色、状态、备注、内置、排序 | 筛选（关键字、状态）+ 分页；新建 / 编辑 / 停用启用 / 删除类型（非空不可删）；新增 / 编辑 / 停用启用 / 删除字典项；拖拽排序；编码与值创建后不可改；内置只读 | 全部禁止（已签定 `form_fill` 可使用启用字典项作只读枚举，尚未接入。当前公告填写只使用表单声明的固定选项，不开放字典工具） |

- 每个接口有稳定的 `operationId`（前端生成的函数名由它决定，改名视为破坏性变更）；声明所需权限码和路由类别（见“身份与会话”）；每个接口只挂一个标签，标签名等于所属模块名，前端按标签分文件生成。
- 权限目录由后端统一维护：每个权限码关联它保护的接口、前端路由、按钮和 AI 工具，前端和 AI 工具注册表都从这里取，不另行维护。
- 列表接口统一返回 `{items, total, page, page_size}`；`page` 从 1 开始，`page_size` 有全站上限，超出上限按上限处理，页码超出范围返回空 `items` 和真实 `total`。排序参数 `sort` 写成逗号分隔的字段列表，字段前加 `-` 表示倒序，只允许接口声明过的字段；筛选参数只接受接口声明过的字段和运算方式，未声明的参数报错而不是忽略。
- 字段校验错误返回 `code=VALIDATION_FAILED`，`detail.fields` 为 `[{loc, code, message}]`，`loc` 指向出错字段的位置（如 `["body", "phone"]`），前端据此把错误显示在对应表单项上。
- 每个接口在契约里附成功样例、列表样例和主要错误样例；前端据此生成客户端代码和 MSW 模拟响应。契约变更先改契约和样例，再改实现。样例写在路由声明中（用模型实例生成，随类型检查），导出到 `backend/openapi.json`。

**稳定错误码（前后端共用）**

| `code` | HTTP 状态 | 含义 | 前端处理 |
| --- | --- | --- | --- |
| `AUTH_REQUIRED` | 401 | 未登录或会话不存在 | 跳登录页 |
| `AUTH_INVALID_CREDENTIALS` | 401 | 账号或密码错误（账号不存在与密码错误同一提示） | 提示账号或密码错误，留在登录页 |
| `AUTH_TOKEN_EXPIRED` | 401 | 访问令牌过期 | 用刷新令牌换新令牌后重试一次 |
| `AUTH_SESSION_REVOKED` | 401 | 会话已被撤销（强制下线、改密、封号、成员停用） | 清空本地状态，跳登录页 |
| `AUTH_SESSION_STALE` | 401 | 令牌对应的会话版本已过期（如已在其他标签页切换租户） | 刷新令牌并按最新租户重置页面 |
| `AUTH_ACCOUNT_BANNED` | 403 | 平台账号已被封禁（仅在密码校验通过后返回，密码错误仍返回 `AUTH_INVALID_CREDENTIALS`） | 登录页提示账号已被封禁，联系平台管理员 |
| `PASSWORD_CHANGE_REQUIRED` | 403 | 需先修改初始密码 | 进入改密页 |
| `TENANT_SELECTION_REQUIRED` | 403 | 当前是待选租户会话，需先选租户 | 进入选租户页 |
| `TENANT_UNAVAILABLE` | 403 | 租户、成员或排障授权不可用（`detail.reason` 区分 `not_ready` 未就绪、`disabled` 已停用、`expired` 已到期、`not_found` 不存在或已放弃、`not_member` 非租户成员、`membership_disabled` 成员资格已停用、`profile_missing` 租户库缺少员工资料、`support_access_ended` 排障授权已到期/撤销/授权人失效） | 回到选租户页并提示 |
| `TENANT_MAINTENANCE` | 503 | 该租户正在迁移或恢复 | 显示租户维护提示页 |
| `SYSTEM_MAINTENANCE` | 503 | 系统处于全站计划维护窗口（Nginx 维护开关 `maintenance.on` 拦截 `/api/`，健康接口豁免） | 显示全屏「系统维护中」页并每 30 秒轮询 `getHealthReady`，恢复后整页重载 |
| `PERMISSION_DENIED` | 403 | 已登录但无此权限 | 提示无权限，并重新拉取菜单和权限码 |
| `GRANT_EXCEEDS_OPERATOR` | 403 | 授权超出操作人本人在对应部门域的权限或敏感字段级别（`detail.permission_code` / `detail.field_key`、`detail.department_id`） | 表单级提示具体越权权限与部门 |
| `PLAN_LIMIT_EXCEEDED` | 403 | 超出功能套餐或资源上限 | 提示联系管理员 |
| `APPROVAL_REQUIRED` | 403 | 该操作属于高危操作，需经审批（S3B 起引导发起审批） | 提示需走高危审批 |
| `APPROVAL_SELF_REVIEW` | 403 | 审批人与发起人相同或不满足 24h 独立性（`detail.reason`：`same_account` / `enabled_by_initiator` / `password_reset_by_initiator`） | 提示需由其他独立管理员审批 |
| `ANNOUNCEMENT_ACK_REQUIRED` | 403 | 有未确认的强制公告，业务请求被拒 | 弹出强制公告 |
| `NOT_FOUND` | 404 | 请求的资源或路由不存在 | 提示对象不存在（列表页可刷新） |
| `METHOD_NOT_ALLOWED` | 405 | 请求方法不被允许（保留 `Allow` 响应头） | 提示请求方法不被允许 |
| `AI_CONFIRMATION_INVALID` | 409 | AI 确认凭证已使用、过期或与当前操作不符（`detail.reason`：`session_changed` / `decision_locked` / `consumed` / `expired` / `args_mismatch` / `permission_changed` / `batch_incomplete` / `already_resumed` / `batch_pending`） | 作废确认卡片，提示重新发起 |
| `AI_CONVERSATION_BUSY` | 409 | 同一 AI 会话已有回复正在运行中，并发发送消息或删除会话被拒 | 提示等待当前回复完成后再操作 |
| `OBJECT_VERSION_CONFLICT` | 409 | 对象已被他人修改 | 提示刷新后重试 |
| `LAST_PLATFORM_ADMIN` | 409 | 操作会导致可用平台管理员变为 0 | 提示无法执行，保持至少一名可用平台管理员 |
| `OBJECT_IN_USE` | 409 | 对象仍被引用，不能删除（`detail.references` 给出各类引用数量） | 提示引用情况 |
| `LAST_TENANT_ADMIN` | 409 | 操作会导致本租户可用租户管理员变为 0 | 提示保持至少一名可用租户管理员 |
| `TENANT_STATE_CONFLICT` | 409 | 租户当前状态不允许该操作（`detail.status` 为当前展示状态） | 提示并刷新租户行与开通进度 |
| `EXPORT_NOT_READY` | 409 | 导出文件尚未生成完成（`detail.status`） | 继续显示进度 |
| `EXPORT_STALE` | 409 | 旧导出文件已不可下载（`detail.reason`：`authorization_changed` / `rows_changed` / `expired` / `already_downloaded`） | 提示按当前权限重新生成或重新审批 |
| `SOD_CONFLICT` | 409 | 授权会让同一非 `tenant_admin` 员工同时拥有职责分离互斥权限（`detail.rule_id`、`detail.permission_codes`、`detail.employee_ids`、`detail.total`） | 提示冲突规则与受影响人员 |
| `APPROVAL_STATE_CONFLICT` | 409 | 审批单状态或模式不允许该操作（`detail.status`、`detail.reason`：`expired` / `not_pending` / `cli_required` / `platform_review_required` / `duplicate_pending`） | 刷新详情并提示 |
| `APPROVAL_NO_SECOND_APPROVER` | 409 | 创建时不存在可用第二审批人（单租户管理员非补位动作或跨层级无其他可用平台管理员） | 提示先补位第二名管理员 |
| `TASK_NOT_RETRYABLE` | 409 | 任务当前状态非可重试失败态或所属业务类型不允许手动重试 | 提示当前任务不可重试并刷新任务状态 |
| `ANNOUNCEMENT_STATE_CONFLICT` | 409 | 公告或公告版本当前状态不允许该操作（如重复撤回、草稿正在发布、非生效态发起修订或提醒冷却未满 `detail.retry_after_seconds`） | 提示原因并刷新公告状态 |
| `ANNOUNCEMENT_MIN_READ_NOT_MET` | 409 | 强制公告最短阅读时长尚未满足（按服务端 `first_viewed_at` 计算，`detail.remaining_seconds` 给出剩余秒数） | 按服务端剩余秒数校准倒计时，暂不放行确认 |
| `VALIDATION_FAILED` | 422 | 入参校验失败 | 按 `detail.fields` 标在表单项上 |
| `ANALYSIS_TIMEOUT` | 422 | 画布执行超时 | 提示缩小范围或单独预览节点 |
| `ANALYSIS_CANCELLED` | 409 | 发起人已取消运行 | 恢复编辑，忽略过期结果 |
| `ANALYSIS_ISOLATION` | 503 | 隔离进程不可用 | 提示联系管理员检查运行环境 |
| `ANALYSIS_LIMIT` | 422 | 资源超限 | 提示缩小分析范围 |
| `ANALYSIS_USER_BUSY` | 429 | 本人运行数已达上限 | 提示稍后再试 |
| `ANALYSIS_TENANT_BUSY` | 429 | 本租户运行数已达上限 | 提示稍后再试 |
| `EXPORT_ROW_LIMIT_EXCEEDED` | 422 | 导出行数超过异步导出硬上限（`detail.row_count`、`detail.limit`） | 提示缩小筛选条件 |
| `RATE_LIMITED` | 429 | 请求过于频繁或登录连续失败被暂时锁定（`detail.retry_after_seconds`） | 提示等待秒数后再试 |
| `AI_UNAVAILABLE` | 503 | AI 服务不可用（`detail.reason`：`route_not_configured` / `provider_disabled` / `tenant_key_missing` / `upstream_failed` / `invalid_model_output`） | 中文提示稍后重试或联系管理员 |
| `INTERNAL_ERROR` | 500 | 服务端未处理异常（响应不泄露堆栈，日志与响应头带请求编号） | 提示系统内部错误，可反馈请求编号排查 |

**字段级错误码（`VALIDATION_FAILED` 的 `detail.fields[].code`）**

前端按字段级 `code` 与 `loc` 将错误精确定位到对应表单项，不解析 `message`：

| 字段级 `code` | 场景 |
| --- | --- |
| `config_unknown` | 配置键未登记 |
| `config_not_overridable` | 租户尝试写入仅平台级配置项 |
| `config_type_mismatch` / `config_out_of_range` / `config_pattern_mismatch` | 配置值类型、范围或格式不符 |
| `config_not_stricter` | 租户覆盖值比平台当前值更宽松（`message` 含平台值与方向） |
| `config_cross_rule` | 跨配置项约束不满足（`message` 指出相关项） |
| `config_duplicate_key` | 同批保存包含重复配置键 |
| `email_unavailable` / `current_password_required` / `invalid_current_password` | 个人中心修改邮箱（邮箱被占、缺少或错误当前密码） |
| `current_session` | 在本人会话列表中尝试下线当前会话（应改用退出登录） |
| `audit_range_too_wide` | 审计日志查询或导出时间跨度超过 366 天 |
| `file_type_not_allowed` / `file_mime_mismatch` / `file_too_large` / `storage_quota_exceeded` | 文件上传扩展名不在白名单、魔数/内容嗅探不匹配、超过单文件上限或超出租户存储配额 |
| `code_taken` / `name_taken` / `value_taken` / `label_taken` | 数据字典编码、类型名称、字典项值或显示名称唯一冲突 |
| `builtin_readonly` | 尝试修改、停用、删除或排序内置数据字典 |
| `item_limit_exceeded` / `item_set_mismatch` | 单类型字典项超 500 上限 / 排序提交的字典项集合不匹配 |
| `ai_dev_provider_forbidden` / `ai_provider_not_approved` | 非开发环境配置 `dev_local` / 租户配置未核准供应商或 `dev_local` 密钥 |
| `ai_model_name_invalid` / `ai_model_disabled` / `ai_model_in_use` | 模型名非法 / 路由引用停用模型 / 停用被平台或任一租户路由引用的模型 |
| `ai_route_same_model` / `ai_prompt_version_unknown` | 场景路由主备模型相同 / 引用未登记提示词版本 |
| `ai_prompt_version_incompatible` | 分析对话路由所选提示词版本不支持代码起草，请选择 v3。已发布的 v1、v2 仅供查阅 |
| `ai_tenant_key_missing` / `ai_tenant_key_in_use` | 租户路由选用 `tenant` 密钥但未配置对应供应商密钥 / 删除正被租户路由引用的自有密钥 |
| `ai_context_route_unknown` / `ai_page_key_unknown` | 对话上报的 `context.route_name` 未登记 / 页面 AI 的 `page_key` 或 `form_key` 未登记 |

**认证**

- 账号密码登录换取 JWT；访问令牌短有效期，刷新令牌放 HttpOnly Cookie，每次刷新都轮换（旧刷新令牌立即作废，旧令牌再次使用视为泄露，撤销整个会话）。因为同一浏览器的标签页共享刷新令牌，前端必须跨标签页只发起一次刷新并共享结果（见前端方案“权限设计”），否则多个标签页同时刷新会触发撤销。
- 登录、选租户、切换租户、刷新、“当前用户”的协议，以及三种会话的区别，见“权限系统 → 身份与会话”。
- “当前用户”接口返回当前会话类型、账号、当前租户与员工资料、菜单和权限码，前端据此控制菜单和按钮。
- 授权体系见下一节“权限系统”。

