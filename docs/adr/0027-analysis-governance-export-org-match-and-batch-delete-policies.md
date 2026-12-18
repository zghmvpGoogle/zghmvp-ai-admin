# 分析批次删除触发调度、导出实时复核、经办匹配组合授权与独立资产治理边界（BL-018 / BL-055 / BL-054B / BL-056）

已签定（2026-12-18）。负责人已正式批准本决策涉及的四项产品与权限策略条款，作为 [ADR 0024](0024-external-data-analysis-refactor.md) 的正式补充与更新条款，纳入 `#429`（`Part of #406`）实施与自动化安全网验收。

## 一、BL-018：持久文件删除批次同事务触发 `source_update` 调度

1. **决策**：持久文件数据集删除批次（`delete_dataset_batch`）递增 `input_version` 后，视为有效数据源变更，必须在**同一租户写事务提交前**调用 `enqueue_source_update_schedules_in_tx`，自动为依赖该数据集的活跃 `on_source_update` 调度（画布定时执行、派生集刷新、自动定期报告）入队。
2. **一致性与幂等约束**：
   - 沿用既有确定性幂等键 `sched:{schedule_id}:source_update:ds:{dataset_id}:v{next_input_version}` 去重，重复调用不会产生重复任务或任务风暴；
   - 入队写入 `analysis_schedule_runs` 与租户任务发件箱严格与批次删除共享同一租户事务，任一环节失败回滚时批次状态、`input_version` 与调度入队原子整体回滚，不留孤立运行记录。

## 二、BL-055：合规导出下载按实际下载者实时权限复核与撤权列表隐藏

1. **决策（更新 ADR 0024 第六节“仅发起人下载”既有口径）**：
   - 已有合规持久导出文件（`analysis_exports`）的下载授权不再因原发起人身份硬性阻断非发起人，也不因原发起人离职、停用或被撤权而连坐阻断合法接任者；
   - 每次下载（`download_analysis_export`）均强制按**实际下载者当前实时权限（`fresh_ctx`）**执行完整二次复核：
     1. 具备有效 `analysis:canvas:read` 与 `analysis:dataset:read`；
     2. 原画布仍存在且下载者具备当前画布 `can_view` 与 `can_export`（项目内画布同时满足非归档/有效成员读与执行口径，跨项目显式内部分享满足对应开关）；
     3. 导出证据快照完整无缺（非空来源清单、有效计划快照、非空行级基线与字段策略基线，且计划内全部数据源均被证据覆盖）；
     4. 对全部依赖来源逐一校验存在性、固定输入/派生快照版本未漂移（文件 `input_version` / 活跃批次摘要与派生 `snapshot_version` 一致）、实时 `run ∩ export` 授权（含派生上游历史快照递归复核）、字段策略未降权、行级范围覆盖导出基线、`code`/`combine` 操作授权覆盖导出基线，以及 Q56 组织匹配可见域覆盖导出基线；
     5. 校验文件对象绑定关系与 SHA-256 完整性，拒绝一切缺失/篡改文件；
   - **防枚举与拒绝审计**：未获准查看原画布的非发起人探测导出编号统一返回 `404 NOT_FOUND`；有权查看原画布但缺少导出/数据授权、或原发起人自身被撤权/收窄、或来源已变更的，统一返回 `403 PERMISSION_DENIED` / `409 EXPORT_STALE` 并落盘 `analysis_export.download` 拒绝审计，绝不交付旧文件或暴露历史越权内容。
2. **撤权后列表敏感元数据隐藏**：
   - `list_analysis_exports` 取消原发起人豁免分支，对**所有调用者（含原发起人本人）**执行完全一致的实时画布查看/导出权与全部来源 `run ∩ export` 基线覆盖校验；
   - 任一用户（含原发起人）失去画布查看权或导出权（`can_export`）、数据集 `export`/`run` 权限、字段级别降权、行范围收窄、`code`/`combine` 撤权、组织匹配范围收窄或证据快照残缺损坏后，列表立即**隐藏该导出记录**，绝不因仍具备运行权限而继续暴露文件名、行数、结果 SHA-256、文件大小或任何证据摘要；合法 `can_run` 用户的源数据重算复核能力仍由 `verify_analysis_export` 独立保留（权限更窄时绝不泄露期望行数与哈希）；
   - 列表条目返回实时 `can_download` 标记（实时权限完整覆盖但来源文件/派生版本已漂移时标为 `false` 提示重新导出），使列表状态与后端下载、源数据重算复核入口保持严格一致。

## 三、BL-054B：`org_match` 要求左侧全部相关外部数据集具备 `combine` 权限

1. **决策**：经办工号与部门匹配节点（`org_match`）将外部/持久文件/派生业务表与租户内部组织资料进行跨来源关联，必须纳入 `combine` 操作许可约束，不再豁免左表数据集 `combine` 权限。
2. **全链路与间接依赖覆盖**：
   - `combine_contributing_sources` 将 `OrgMatchNode` 左侧全部直接与间接上游来源数据集（含经筛选、公式、标准化、子流程、关联或追加汇入的全部上游外部表、持久文件集与派生集）统一计入必需 `combine` 集合；
   - 图静态校验（`PlanGraph` / `operation_issue`）在 `OrgMatchNode` 上强制校验上游端口同时具备 `combine_allowed` 与 `cross_source_combine`，无 `combine` 许可（含仅持旧对象授权未迁入五级策略的外部表）在画布校验、草稿校验与保存阶段即返回 `combine_forbidden` 阻断；
   - 画布执行（内存与外存通道）、节点差异核查、导出生成与下载复核、派生数据集创建/刷新/上游血缘复核、仪表盘、动态与静态报告、定时调度与外部分享全路径统一强制执行 `combine` 授权复核；
   - 完整保留既有 Q56 内部员工/部门逐域交集读权校验（`user:employee:read` / `org:department:read`）、涉人保护汇总规则及本地临时表格（`excel`）合法经办匹配行为。

## 四、BL-056：全局管理权限码私有独立资产边界与租户管理员治理移交

1. **私有独立资产写边界（消除普通创作者全局管理码越权）**：
   - `analysis:dataset:manage` 与 `analysis:canvas:manage` 会授予普通创作者以维护本人或项目内分析资产，**权限码本身绝不赋予跨人读写、编辑、追加/删批、刷新、重命名、删除、修改数据集策略、维护内部分享或另存覆盖他人未共享私有独立资产的能力**；
   - 覆盖全部私有独立资产（`project_id IS NULL`）：独立持久文件数据集、独立派生数据集、独立仪表盘、独立分析报告与独立分析画布；
   - 非所有者协作必须基于所有者显式授予的数据集五级策略（`read` / `edit` 等）或资产细粒度内部分享（`can_view` / `can_edit` / `can_reshare` 等），且非所有者即便获授 `edit` 亦不可删除原资产、不可擅自修改他人独立文件/派生数据集的五级策略、亦不可通过内部分享自我提权或间接续权；
   - 项目内资产继续严格遵循既有项目成员角色硬上限与项目归档冻结机制；外部数据库连接表（需 `data_source:manage`）与内置组织视图保持既有数据源管理治理口径。
2. **仅限真实租户管理员的独立资产治理清单与受控移交**：
   - 引入统一权威判定 `is_active_tenant_admin`（核验当前本租户活跃人类在职员工 `Employee.employee_type == 'member'`、账号绑定一致、且持有未过期的内置 `tenant_admin` 角色分配），并严格按资产类别绑定对应分析管理权限码（文件集/派生集须具备 `analysis:dataset:manage`，画布/仪表盘/报告须具备 `analysis:canvas:manage`），**绝不强加角色编辑等无关权限码**；排障会话、服务账号、普通管理码持有人及非内置 `tenant_admin` 自定义角色一律拒绝（403）；
   - **只读治理清单**（独立数据集 `GET /api/v1/tenant/analysis/governance/standalone-datasets`；独立画布/仪表盘/报告 `GET /api/v1/tenant/analysis/governance/standalone-assets`）：仅返回治理元数据（资产类型、编号、名称、版本号、所有者姓名与在职状态、显式策略/分享条数、更新时间），**绝不外露任何私有画布定义、SQL/Python 代码、报告正文块、仪表盘布局、字段策略详情或业务数据行**；
   - **受控所有权移交**（独立数据集 `POST /api/v1/tenant/analysis/governance/standalone-datasets/{dataset_id}/transfer-owner`；独立画布/仪表盘/报告 `POST /api/v1/tenant/analysis/governance/standalone-assets/{asset_type}/{asset_id}/transfer-owner`）：强制 P→T 写守卫、目标所有者为本租户有效在职人类成员（核验平台库 `ACTIVE` 成员与账号状态）、资产行锁与 `expected_version` 乐观锁（版本漂移返回 `409 OBJECT_VERSION_CONFLICT`）、必填移交原因，完整保留既有显式内部分享与数据集策略（含原所有者策略，**旧有访问不会自动撤销，界面弹窗须明确提示由新所有者另行复核清理**）且绝不隐式转授底层数据访问权；
   - **独立画布移交版本快照与 CRDT 防丢草稿保护**：移交独立画布前先锁检在线协同文档，存在尚未发布的在线协同改动时立即返回 `409 OBJECT_VERSION_CONFLICT`（`unpublished_crdt_draft`）阻断移交以防草稿丢失；确认无未发布协同改动后，在同事务内推进 `version`、写入不可变历史版本快照（`AnalysisCanvasVersion`）并原子推进 CRDT 基线与广播重检；每次移交写入 `AUTHORIZATION` 租户审计（`analysis_asset.ownership_transfer`）。
