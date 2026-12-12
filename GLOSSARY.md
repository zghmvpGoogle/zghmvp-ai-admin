# 数据分析后台

v1 通用后台管理平台的领域术语。词条只收本项目特有的概念；定义以两份架构方案和 `docs/adr/` 为准，冲突时以 ADR 为准。

## 账号与平台管理员

**平台账号**：
存在平台库、全平台唯一的登录身份，持有登录凭据和账号状态（正常、封禁）。一个平台账号可以加入多个租户。
_Avoid_: 用户（泛指时易与员工资料混淆）、帐户

**员工资料**：
存在租户库、描述某平台账号在该租户内的部门、岗位和角色，通过 `account_id` 关联平台账号。
_Avoid_: 用户资料、成员

**租户成员关系**：
“哪个平台账号属于哪个租户”的唯一权威记录，存在平台库，状态为正常或停用（ADR 0001）。
_Avoid_: 租户用户、成员资格表

**平台管理员**：
被授予平台管理身份的平台账号，可进入平台管理工作区。平台管理员身份的状态是启用或禁用，与平台账号的正常 / 封禁是两回事。
_Avoid_: 超级管理员、系统管理员、平台超管

**可用平台管理员**：
平台管理员身份为启用、且平台账号状态为正常的平台管理员。任何操作都不得让可用平台管理员变为 0 名；对最后一名可用平台管理员的**禁用**和**强制下线**均必须拒绝并返回 `LAST_PLATFORM_ADMIN`（仅剩 1 名时 `forcePlatformAdminLogout` 返回 `LAST_PLATFORM_ADMIN` 而非 204）。
_Avoid_: 有效管理员、在线管理员

**可用租户管理员**：
在平台库中租户成员关系为正常、平台账号状态为正常，且在租户库中持有内置角色 `tenant_admin` 分配的成员。任何操作（停用成员、调岗回收角色、撤销角色分配）都不得让本租户的可用租户管理员变为 0 名，否则拒绝并返回 `LAST_TENANT_ADMIN`；仅剩 1 名时发起“授予租户管理员角色”审批单走跨层级复核（ADR 0014）。
_Avoid_: 有效租户管理员、租户超管

**禁用（平台管理员）**：
收回某账号的平台管理员身份，不影响该账号登录和它在租户内的身份。
_Avoid_: 封禁、停用（这两个词分别指平台账号和租户成员关系）

**封禁**：
让平台账号在全平台不可登录，需要单独的平台权限（ADR 0002）。
_Avoid_: 禁用、冻结

## 会话与令牌

**服务端会话记录**：
存在平台库、每次请求都要核对的会话记录，含会话类型、当前租户、会话版本号和状态；同一浏览器只有一条。
_Avoid_: 登录态、session（泛指时）

**会话类型**：
待选租户会话、平台管理会话、租户工作会话三种之一（ADR 0001）。

**待选租户会话**：
账号密码校验通过即建立、尚未进入任何工作区时的服务端会话类型（`pending_tenant`），只能调用限用途接口。账号带有需改密标记（`password_change_required=true`）时不阻止建立该会话，仅通过路由守卫限制可调用接口（初始密码验密后、改密前，`getCurrentSession` 已返回 `pending_tenant` 且 `password_change_required=true`，下一步操作为首次强制改密）。
_Avoid_: 临时会话、半登录

**平台管理会话**：
平台管理员执行“进入平台管理”后的会话，只能访问平台库的平台管理接口。

**租户工作会话**：
选择某个租户后的会话，只能访问该租户库。

**会话版本号**：
服务端会话记录上的递增整数；进入平台管理、选择或切换租户、修改本人密码时加 1，携带旧版本号的访问令牌随即失效（`AUTH_SESSION_STALE`）。

**访问令牌**：
短有效期的 JWT；业务载荷只包含账号编号（`account_id`）、会话编号和会话版本号（另含 JWT 标准声明 `iat` 签发时间与 `exp` 过期时间），不携带租户身份、角色或权限，租户与权限全部在服务端按会话记录判定。
_Avoid_: token（泛指时）、登录凭证

**刷新令牌**：
放在 HttpOnly Cookie 中、用于换取新访问令牌的长效凭据；每次刷新都轮换，旧刷新令牌再次出示视为泄露并撤销整条会话。

**撤销**：
把服务端会话记录标为已撤销，使该会话的访问令牌和刷新令牌在下一次请求时立即失效（`AUTH_SESSION_REVOKED`）。
_Avoid_: 注销（指用户主动退出时用“退出”）

**强制下线**：
管理员主动撤销会话的操作（含按相同规则对自己执行，受“可用平台管理员不得为 0”约束），按操作对象区分粒度：按会话执行时撤销指定会话（保留同账号其他设备会话）；在平台管理员管理页按账号执行时撤销该账号的全部有效会话。
_Avoid_: 踢下线、封号

**退出**：
用户撤销自己当前会话的操作。
_Avoid_: 注销、登出

## 密码与登录安全

**需改密标记**：
平台账号上的标记；为真时，该账号的会话只能调用“当前会话”“修改本人密码”“退出”，其余接口返回 `PASSWORD_CHANGE_REQUIRED`。

**首次强制改密**：
需改密标记为真的账号登录后必须完成的改密步骤；初始密码和被重置后的临时密码都会触发它。
_Avoid_: 初始化密码、激活

**初始密码 / 临时密码**：
由系统生成、只显示一次的密码：初始密码在创建平台管理员时生成，临时密码在重置密码时生成；设置后需改密标记为真。

**登录失败锁定**：
按登录标识统计连续失败次数，达到阈值后在一段时间内拒绝该标识的全部登录尝试。
_Avoid_: 封号、冻结账号

**服务器命令**：
只能在服务器上执行、没有网页入口的运维命令，包含“创建平台管理员”（`create-platform-admin`）“重置平台管理员密码”（ADR 0013）以及仅在审批单创建时可用平台管理员为 1 人时对平台一级高危审批单执行第二层复核的 `approve-high-risk`（ADR 0014）；均写入平台审计（含操作系统用户与时间），其中“重置平台管理员密码”必须额外填写执行人与原因，`approve-high-risk` 必须额外记录发起人、操作系统用户、`--operator` 署名、主机名、时间与原因。
_Avoid_: 后门、超级口令、万能码

## 接口与权限

**路由类别**：
每个接口必须声明的四类之一：公开、限用途、平台、租户；平台和租户类必须声明权限码。

**限用途接口**：
列入白名单、以有效会话（含待选租户会话与需改密会话）为调用前提、只读写本人账号信息的接口。拥有有效会话只是调用前提，实际仍受需改密标记及各接口具体操作条件约束（例如需改密标记为真时，仅允许调用“当前会话”“修改本人密码”“退出”，调用限用途 `enterPlatform` 返回 `PASSWORD_CHANGE_REQUIRED`）。
_Avoid_: 半公开接口

**权限码**：
形如 `模块:对象:动作` 的操作权限标识，由后端统一声明，前端菜单、按钮和 AI 工具都从这里取。

**统一判定入口**：
`app/auth/` 中唯一的权限判定函数；列表、详情、写入、导出和 AI 工具都调用它。

**部门域**：
逐域权限判定的作用域标识，对应租户内的一个部门（员工记录归属其主部门，兼职部门不扩展记录本身的归属域）；数据范围为 `self`（仅本人）的角色展开到保留域 `@self`，不覆盖任何部门（ADR 0003）。
_Avoid_: 权限域、组织域

**有效授权（按域）**：
某个员工在各部门域（及保留域 `@self`）上经五步逐域判定（确定适用域与范围覆盖、同域并集与字段取最宽、同域拒绝优先与字段降级、套餐权限码与委托上限封顶，最终按记录所属域汇总）后得到的权限码集合与敏感字段级别映射；结果只能按域查询，严禁跨域合并为“全局有效权限”（ADR 0003）。
_Avoid_: 全局有效权限、合并权限

**策略版本**：
存在各租户库 `policy_version` 表（全表仅一行）的递增整数；角色、角色权限、数据范围、字段策略、角色分配、成员拒绝规则以及部门新增 / 移动 / 删除在同一事务内将其加 1，用于有效授权缓存键与平台库 `LISTEN/NOTIFY` 断线后的持久校准。
_Avoid_: 权限版本号、缓存版本号

**授权快照**：
后端生成正式导出文件时持久化记录的逐行授权依据（每行对象主键、生成时所属部门域及各敏感字段处理方式）；下载旧导出文件时须按发起人当前授权逐行对称复核，任一行不再满足即拒绝下载并返回 `EXPORT_STALE`（ADR 0004、ADR 0014）。
_Avoid_: 导出清单、权限缓存

**稳定错误码**：
错误响应中的 `code`，前后端共用的机器码；前端只按它分支处理，不解析 `message`。

**平台审计**：
存在平台库、只追加的审计记录，记录平台一级操作与服务器命令的主体、动作、对象、结果和原因，不记录口令、令牌等明文。
_Avoid_: 平台日志、访问日志（指“谁看了、导出了什么”的记录）

**配置声明**：
在 `app/core/config_registry.py` 中用代码登记的系统参数元数据（键、标题、说明、分类、值类型、单位、范围、格式、生效方式、是否允许租户覆盖、单向收紧方向与跨项约束），驱动前后端校验与系统参数自动表单，新增配置无需手写页面。
_Avoid_: 配置表结构、硬编码常量

**平台值 / 覆盖值 / 生效值**：
系统参数的三态口径——**平台值**是平台级设定（无表行时取声明默认值）；**覆盖值**是单个租户在租户库中保存的覆盖设定（无行时为空）；**生效值**是运行期实际生效的值，对允许租户覆盖且带单向收紧方向的配置项恒取平台值与覆盖值中更严者。
_Avoid_: 租户配置值、最终默认值

**单向收紧**：
允许租户覆盖的安全或限额类系统参数，租户仅可朝更严格方向调整（如超时更短、导出上限更小、强制水印只能开启不可关闭），不可放宽超过平台值；若平台后续调得比既有租户覆盖更严，生效值立即跟随平台值，原租户覆盖行保留并标为“覆盖已失效”。
_Avoid_: 向下兼容覆盖、双向覆盖

**配置版本**：
分别存在平台库 `platform_config_state` 与各租户库 `tenant_config_state`（各全表仅一行）的递增整数；每次有实际改动的配置保存行锁校验 `expected_version` 后加 1，用于防并发覆盖以及经平台库 `config_changed` 频道与断线校准实现跨实例快照同步。
_Avoid_: 参数修订号、缓存版本号

**敏感配置末四位**：
`value_type=secret` 的敏感系统参数（如错误监控 DSN）以 `CONFIG_ENCRYPTION_KEY` 经 AES-256-GCM 加密存储，接口与页面永不回显明文，仅返回 `configured` 与原文末四位字符 `last4` 用于人工辨认。
_Avoid_: 脱敏密钥、半明文

**内置字典**：
由代码声明（如 `member_status`、`notification_level`）并在租户开通第 3 步与逐库迁移后幂等同步到各租户库的数据字典类型与字典项（`is_builtin=true`）；管理接口对其严格只读（禁止修改、停用、删除或重排），随版本升级按代码声明同步更新。
_Avoid_: 系统枚举表、只读常量表

**文件命名空间 / 存储键 / 统一下载出口**：
按租户隔离的物理目录命名空间（`tenants/<tenant_id>/...`）及平台命名空间（`platform/...`）；每个落盘文件由系统按命名空间、文件类别、上海年月与文件 UUID 生成唯一**存储键**（`storage_key`，绝不拼接用户输入路径或原始文件名）；所有受权下载统一经过 `files.service.deliver` **统一下载出口**按 `FILE_DELIVERY_MODE`（`direct` 直出流或 `x_accel` 输出 `X-Accel-Redirect`）返回，附加 `Content-Disposition` 清洗、RFC 5987 文件名编码与 `X-Content-Type-Options: nosniff`。
_Avoid_: 裸文件路径、静态目录直链

**任务中心记录 / 运行序号**：
存在平台库 `task_dispatches` 的统一后台任务状态视图（区分 `visibility=user/system`，按发起人或 `task:item:read` / `platform:task:read` 过滤）；同一业务操作编号在失败后手动重试时复用同一条任务中心记录并递增**运行序号**（`run_seq`），通过 `progress_current` / `progress_total` / `stage_label` 展示进度，同时保留 `result_ref` 与最近一次失败的中文原因。
_Avoid_: 作业日志表、重跑次数

**SSE 提示事件 / 重新认证事件**：
经 `GET /api/v1/events/stream`（`text/event-stream`）推送、在 OpenAPI 中以 `SseEvent` 联合类型登记的实时事件信封（含 `tenant_id`、`session_version`、`emitted_at`、`type`、`data`）。除 `ready` 外，业务变化（如 `task.updated`、`policy.changed`、`config.changed`）仅为轻量的**提示事件**，不承载敏感明细，前端收到后按需重拉接口；当访问令牌即将到期、会话撤销或切换租户时，服务端推送 `reauth_required` **重新认证事件**并关闭连接。
_Avoid_: 消息主通道、全量推送流

**审计留存类 / 自然 6 个月保底**：
按合规口径划分的三条独立审计留存通道——平台审计（`platform_audit_logs`）、租户操作与授权审计（`tenant_audit_events_ops`）、租户数据访问审计（`tenant_audit_events_access`），均按 `Asia/Shanghai` 自然月分区并由专用数据库属主角色 `zghmvp_audit_owner` 与 `SECURITY DEFINER` 函数维护。清理历史分区在应用侧与数据库函数侧双重强制**自然 6 个月保底**：仅当分区上界同时早于等于 `now - 配置留存天数`、`now - 180 天` 与 `Asia/Shanghai` 日历下的 `now - 6 months` 时才允许 `DROP`。
_Avoid_: 审计归档表、半年删除窗口

## 高级权限治理、高危双人审批与平台排障

**用户组**：
存在租户库 `user_groups` 的成员集合与组角色授权容器；组成员自动继承组上全部未到期的部门域角色授权，用户组本身不嵌套，严禁分配内置角色 `tenant_admin`。
_Avoid_: 角色组、部门分组

**直接授权 / 临时授权**：
不经过角色、直接挂在单个员工上的部门域权限码或敏感字段授权（`employee_direct_grants`），以及带 `expires_at` 到期时间的角色分配、组授权或直接授权。到期判定完全按请求时钟实时生效，不依赖后台定时任务，缓存条目随最早到期时间 `valid_until` 自动失效。
_Avoid_: 特例权限、永久豁免

**权限委托 / 委托封顶 / 不可再委托**：
员工将本人有效授权（不含已收到的他人委托）中的非授权管理类业务权限，按指定部门范围与时间窗口临时委托给本租户其他正常成员（`permission_delegations`）。被委托人实际获得的权限与字段级别实时受限于委托人当前本人授权（委托人被降权、停用成员关系或封禁账号时下一次请求立即失效），且被委托人不能再把收到的权限二次委托；依赖委托层放行的请求写入 `delegation.used` 审计并附带代理人保留键。
_Avoid_: 账号共享、代登、二级转授

**分级管理员越权拦截 / 职责分离（SoD）**：
所有授权写入路径统一经过 `grant_guard` 两道约束：① 操作人只能授出自己本人来源（不含委托层）在对应部门域持有的权限码与不超过自身级别的敏感字段，否则拦截返回 `GRANT_EXCEEDS_OPERATOR` 并写入 `grant.denied` 审计；② 存在职责分离互斥规则（`sod_rules`）时，任何写入途径导致非 `tenant_admin` 员工同时拥有互斥两码均被原子回滚并返回 `SOD_CONFLICT`。
_Avoid_: 前端按钮隐藏、事后审计告警

**高危审批单 / 审批模式 / 跨层级复核 / 第二层复核命令 / 独立性校验**：
针对封闭清单动作（`ban_platform_account`、`delete_tenant`、`grant_tenant_admin`、`tenant_full_export`）统一存于平台库 `high_risk_approvals` 的双人审批单。审批单在创建时即按可用管理员人数锁定**审批模式**（`platform_web_dual`、`platform_cli_single`、`tenant_dual`、`tenant_cross_platform`）且此后不随人数变化；当租户仅剩 1 名可用租户管理员发起 `grant_tenant_admin` 补位时走平台管理员**跨层级复核**（`tenant_cross_platform`），而 `platform_cli_single` 仅允许经服务器**第二层复核命令**（`python -m app.cli platform approve-high-risk`）执行。除 CLI 模式外，Web 复核统一执行**独立性校验**：禁止自审，且发起人在 `[created_at - 24h, expires_at]` 窗口内对审批人执行过启用管理员/成员或重置密码时拒绝返回 `APPROVAL_SELF_REVIEW` 并记录 `approve_denied` 审计。
_Avoid_: 审批流引擎、万能审批

**全量导出申请**：
经 `tenant_full_export` 高危双人审批通过后创建的 `tenant_archive` 归档导出任务（仅限有至少 2 名可用租户管理员时发起，单租户管理员直接返回 `APPROVAL_NO_SECOND_APPROVER`）；经租户发件箱异步落盘至文件模块，仅允许发起人下载且在行锁内原子限制为一次性下载（第二次下载返回 `EXPORT_STALE`，`reason=already_downloaded`）。
_Avoid_: 绕过权限导出、无限制导出

**排障授权 / 排障会话**：
租户管理员向可用平台管理员发放的限时、只读（仅 `:read` 且排除授权管理类模块）、敏感字段最高 `mask` 的跨租户排障授权（`support_access_grants`）。平台管理员凭有效授权调用 `enterSupportSession` 进入**排障会话**（`session_type=tenant` + `support_grant_id`），每次租户请求均实时核验授权未撤销/未到期且授权人及平台管理员仍有效（失效即返回 `TENANT_UNAVAILABLE`，`reason=support_access_ended`），撤销授权时同事务撤销全部关联排障会话，且每次请求均写入 `support_access.request` 租户审计。
_Avoid_: 超级管理员直连、借用租户账号

## 通知、公告与强制确认门禁

**提醒级别**：
通知与公告共用的五档提醒级别（`urgent` 紧急、`important` 重要、`banner` 横幅、`normal` 普通、`silent` 静默）；仅 `normal` 与 `silent` 允许用户在通知偏好中关闭，`urgent` / `important` / `banner` 不可关闭。
_Avoid_: 优先级、紧急度

**通知去重键**：
调用 `notify()` / `notify_platform()` 传入的业务幂等键（`dedup_key`）；在租户库 `(recipient_id, dedup_key)` 或平台库 `(account_id, dedup_key)` 上唯一约束（`NULL` 不参与去重），用于任务重试或重复回调时防重复投递。
_Avoid_: 消息幂等 ID、业务主键

**保留渠道**：
站内通知渠道之外，通过 `NotificationChannel` 协议在 v1 预留的外部渠道扩展槽位（`dingtalk`、`email`、`sms`）；v1 仅校验注册且默认静默空实现，不发真实外网请求。
_Avoid_: 外部通道插件、消息代理

**草稿版本号**：
公告草稿表（`announcements` / `platform_announcements`）上的单调递增乐观锁整数（`draft_version`），保存草稿（含 AI 写工具 `announcement_update_draft` 复用的 `save_draft`）必传 `expected_draft_version`，冲突返回 `OBJECT_VERSION_CONFLICT`。
_Avoid_: 修订号、文档版本

**公告版本**：
公告每次发布或“发布修订版”生成的不可变快照行（`announcement_versions` / `platform_announcement_versions`，`version_no` 从 1 递增）；已发布版本严禁原地改写，正文、附件与模式均定格在该版本快照上。
_Avoid_: 公告历史记录、发布副本

**收件快照**：
公告发布（或定时到期发布、发布修订版）时按发布瞬间目标范围解析并落盘的收件记录集合（`announcement_receipts` / `platform_announcement_receipts`），全部批次写入完成后版本才进入 `active` 生效态；此后的组织、角色或用户组变动不改变该版本的收件人，修订版则于发布时重新生成快照。
_Avoid_: 动态受众、实时收件列表

**强制公告 / 强制模式门禁**：
路由守卫第 4b 步（`app/auth/announcement_gate.py`，位于 `password_change_required` 之后、平台/租户会话判定之前）对当前会话实时核查生效中的未确认强制公告（`status='active'`、`enforced=true`、`acknowledged_at IS NULL` 且未过期）；存在任一条时除 9 个签定放行 `operationId` 外一律返回 403 `ANNOUNCEMENT_ACK_REQUIRED`（含 AI 对话与产物下载）。按作用域区分生效范围：**平台级强制公告**按平台账号生效，服务端 `announcement_gate` 拦截该账号在各租户的非排障 `tenant` 工作会话（不拦截 `pending_tenant`、`platform`、排障会话或服务账号 API 密钥），任一租户确认后全账号解除拦截；**租户级强制公告**仅在该租户的非排障租户工作会话内生效，不影响其他租户或平台管理会话。
_Avoid_: 前端弹窗拦截、公告过滤器

**首次查看时间**：
服务端在收件记录上以数据库时钟首次记录的 `first_viewed_at`（不可被后续调用篡改）；强制公告的 `min_read_seconds` 最短阅读倒计时严格以 `now() - first_viewed_at >= min_read_seconds` 校验，未满返回 409 `ANNOUNCEMENT_MIN_READ_NOT_MET`（附 `remaining_seconds`）。
_Avoid_: 阅读开始时间戳、客户端计时

**修订版 / 被替代**：
对已发布公告执行“发布修订版”时生成的新增版本号快照（`version_no + 1`）；旧版本在同一发布收口事务中置为 `superseded`（被替代），立即停止强制拦截且完整保留旧版查看与确认记录，新版本重新生成收件快照并要求全部收件人重新确认。
_Avoid_: 覆盖发布、热更新公告

**对象级授权 / 协作者**：
存在租户库 `object_grants`（受 `app/auth/object_access.py` 统一判定）的业务对象级共享授权，支持按员工或部门授予 `read` / `edit` 权限；首个落地场景为公告草稿**协作者**（所有者与具备 `edit` 授权的协作者可编辑同一草稿，删除/协作者管理仅限所有者或具全量公告权限管理员）。
_Avoid_: 共享白名单、草稿编辑组

## AI 网关、智能体运行时与确认凭证

**AI 场景**：
后端按用途划分的 5 个固定场景枚举（`assistant_chat` 全局助手对话、`list_filter` 列表自然语言筛选、`record_summary` 受限记录摘要、`form_fill` 表单智能预填、`announcement_draft` 公告草稿写作辅助）；每个场景独立配置主备模型路由、提示词版本、模型超时与可外发字段白名单。
_Avoid_: 模型用途、功能槽位

**核准供应商**：
代码中固定枚举并绑定唯一官方基址的外部大模型供应商目录（`deepseek`、`dashscope_cn`，以及仅限 `APP_ENV=development` 的 `dev_local`）；平台与租户只能选择核准目录，出网传输层（`EgressGuardTransport`）按核准主机名白名单拦截任何非核准地址与重定向，杜绝 SSRF。
_Avoid_: 自定义模型接口、任意 OpenAI 地址

**开发测试用模型**：
仅在 `APP_ENV=development` 下可见并允许启用的核准供应商槽位 `dev_local`，接口地址限制为 `https://` 或回环 `http://`，由 `scripts/dev_env.py seed-ai` 在进程内从 `.env.local` 加密录入（严禁打印明文或末四位）；非开发环境启动即 Fail-Fast 报错且接口拒绝读写，租户自有密钥永久禁止绑定 `dev_local`。
_Avoid_: 本地代理模型、测试万能通道

**密钥来源**：
单次 AI 场景路由实际使用的凭证归属（`platform` 平台密钥或 `tenant` 租户自有密钥）。使用平台密钥时受套餐月度 Token 额度约束并记入平台额度台账；使用租户自有密钥时跳过平台月度 Token 扣减，但仍受单用户 60 秒滑窗限流与统一计量审计约束。
_Avoid_: 计费账号、API 归属

**额度预留 / 结算**：
防止并发请求击穿月度 Token 额度的两阶段原子台账机制：每次使用平台密钥的模型请求开始前，经单条条件 `UPDATE ai_quota_months ... RETURNING` 原子预留预估 Token 并写入 `ai_quota_reservations`（`reserved`）；请求成功后按实际 Token 结算（`settled`）并归还多余预留，失败时释放（`released`）；每 5 分钟由平台周期任务 `ai.release_stale_reservations` 兜底回收超时悬挂预留。
_Avoid_: 事后扣费、内存计数器

**可外发字段清单**：
按 5 个 AI 场景在 `app/ai/egress.py` 中静态声明的 `EGRESS_WHITELIST` 投影规则；任何业务数据或工具返回在离开应用进入外部模型前，先按场景白名单递归剔除非声明字段（如手机号、身份证号、密钥与内网地址），只保留最小必要结构化字段。
_Avoid_: 字段黑名单、前端过滤

**PII 正则脱敏**：
在 `EGRESS_WHITELIST` 字段投影之后的第二道纵深防线，对所有发往模型的文本与工具输出执行固定正则替换：`[手机号]`（含 `1xx****xxxx` 脱敏形态）、`[身份证号]`、经 Luhn 校验的 `[银行卡号]`、`[邮箱]` 与 `[凭据]`，确保明文与半掩码个人敏感信息绝不外泄。
_Avoid_: 简单打码、事后脱敏

**运行 / 一轮**：
租户库 `ai_runs` 中记录的一次完整智能体执行实例（`chat` 普通对话、`resume` 审批续跑、`page` 页面 AI），受 6 项系统参数（请求步数、工具次数、工具超时、只读重试、单轮总时长与分场景模型超时）硬约束；暂停后经确认恢复的续跑与父暂停运行共享同一 `conversation_id`，累计并扣减暂停前已消耗步数与耗时。
_Avoid_: 对话消息、调用链路

**确认凭证**：
遵循 ADR 0008、存于租户库 `ai_confirmations` 的一次性写入授权凭证，绑定租户、账号、会话编号、会话版本号、工具名、规范化参数 SHA-256 摘要、目标对象版本号与有效期（`ai.confirmation_ttl_seconds`）；前端确认卡片仅作交互展示，服务端经单条原子 `UPDATE ... WHERE state='open' AND expires_at > now RETURNING` 消费并实时重算有效权限后才放行写入执行。
_Avoid_: 前端审批标记、可复用确认码

**确认批次**：
同一条模型回复中同时提出的一笔或多笔 `confirm_write` 写入调用（共享同一 `paused_run_id`）；用户需逐卡提交决定（仅记录 `approved` / `rejected`，不消费不执行），全部卡片收齐后经 `FOR UPDATE` 锁定父暂停运行只恢复执行一次，未收齐前续跑直接返回 `409 AI_CONFIRMATION_INVALID(batch_incomplete)` 且零消费。
_Avoid_: 单卡立即执行、批量审批单

**作废原因**：
确认凭证未能消费执行或被置为 `void` / `invalid` 时记录的稳定机器可读原因码（`expired`、`user_rejected`、`session_changed`、`decision_locked`、`consumed`、`args_mismatch`、`permission_changed`、`version_conflict`、`state_invalid`、`permission_denied`、`conversation_deleted` 等），用于前端展示精确中文失效说明与审计追溯。
_Avoid_: 错误文案、失败备注

**提示词版本**：
以不可变 Python 模块（`app/ai/prompts/<scene>/v1.py`）加锁文件（`versions.lock.json`）管理的各场景系统提示词版本；仅支持在场景路由中切换已发布版本号，不支持页面在线编辑或覆盖既有版本，受架构测试强制防篡改校验。
_Avoid_: 动态提示词模板、库表文案

**页面 AI 规格**：
由业务模块在 `tools.py` 中通过 `@ai_list_filter`、`@ai_record_summary`、`@ai_form_fill`、`@ai_writing_assist` 登记的页面内 AI 结构化能力声明（含页面/表单键、所需业务权限码、数据准备器、Pydantic 输出模型与服务端输出再校验器）；统一由 `app/modules/ai/service.py` 编排执行，不自动落库写入。
_Avoid_: 页面自定义接口、前端直连模型

**分析数据集**：管理员授权的内置业务视图或逐行绑定部门域的外部只读表定义。共享定义不转授底层数据权限。

**小样本保护**：按稳定人员键去重后，人数低于租户阈值（最低 5）时隐藏统计值。**二次抑制**指同时隐藏可用于反推小组的其他统计值。
