# 多人同画布无锁多光标 CRDT 实时同步编辑方案（BL-032C）

已签定（2026-12-18）。负责人已正式批准 **BL-032C 方案 A**，并已先在隔离环境完成 `yjs` / `y-protocols` / `pycrdt` / `websockets` / PostgreSQL 18 `BYTEA` 增量压实与 `LISTEN/NOTIFY`、多端并发冲突收敛及一次性票据撤权断链可行性验证后进入实施。

## 一、背景与前提约束

1. 既有分析画布已实现基于 PG18 的在线协作者状态（`analysis_canvas_presence`）、节点级互斥软锁与三方结构冲突合并（`CanvasConflictMergeModal`），但缺少真正的无锁多人同画布实时同步编辑与多光标协同能力。
2. 严守 [ADR 0018](0018-v3-analytics-scope-privacy-and-suppression.md)、[ADR 0021](0021-analysis-canvas-dataflow.md) 与 [ADR 0024](0024-external-data-analysis-refactor.md)：
   - CRDT 仅承载**画布草稿编辑层**（节点结构、配置、连线、位置、分组、参数声明与多光标/选中状态），**严禁绕过正式保存与执行门禁**；
   - 正式保存新版本或运行画布仍由后端执行完整 `validate_plan`、逐数据源 `read ∩ run` 校验、字段策略校验与 Python 代码 SHA-256 人工签章重置并写正式审计；
   - **严禁**任何业务数据行、查询结果预览或临时 Excel 样本行进入 CRDT 同步帧或广播给协作者；
   - 只读订阅绝不扩大既有 `GET /api/v1/tenant/analysis/canvases/{canvas_id}` 可见的画布与依赖数据集权限边界。

## 二、签定技术方案（方案 A）

| 层级 | 签定选型与批准依赖 | 核心职责 |
|---|---|---|
| **前端 CRDT 与感知层** | `yjs==13.6.33` + `y-protocols==1.0.7` | 严格按 `CanvasPage` 异步懒加载（严守首屏 `900 kB / 270 kB gzip` 预算，零放宽 CSP）；以 `Y.Doc` 承载草稿态合并与离线编辑队列，以 `Awareness` 承载多光标坐标与选中节点状态，卸载/切画布/切租户必须调用 `awareness.destroy()` 与 `ydoc.destroy()`。 |
| **后端 CRDT 引擎与传输** | `pycrdt==0.14.13` + `websockets==17.4` + FastAPI WebSocket | 维护租户画布权威 `pycrdt.Doc`（统一单写者 `client_id=0xFFFFFFFF` 经 PG 行锁串行化）；以二进制帧同步 Yjs 状态向量与增量更新，以受控 JSON 帧承载握手元数据、服务端绑定身份的 Awareness 与基线控制消息。 |
| **持久化与跨实例扇出** | 租户 PG18（`analysis_canvas_crdt_docs` / `analysis_canvas_crdt_updates` / `analysis_canvas_ws_tickets`）+ 平台公共 `PlatformNotifyListener`（`canvas_crdt_event` 频道） | 零新增外部消息中间件；每次验证通过的增量帧落租户库事务后再发送轻量 `NOTIFY` 跨实例扇出（由对端实例回读租户库已验增量帧，避免 8 KB 负载限制）；增量累积达阈值自动压实快照。 |
| **生产反代网关** | `deploy/nginx/templates/default.conf.template` | 为 `/api/v1/tenant/analysis/canvases/{canvas_id}/collab/ws` 显式配置 `proxy_http_version 1.1`、`Upgrade` / `Connection`、维护态 503 拦截、连接限流与 `3600s` 读写超时。 |

## 三、核心安全、防绕过与一致性红线

1. **服务端洁净室重编码与常量/资产引用校验（绝不原样持久化或转发客户端不透明二进制）**：
   - 客户端发来的原始 Yjs 二进制更新仅在临时沙箱 `pycrdt.Doc` 中应用，服务端只读取白名单根对象（`nodes` / `positions` / `edges` / `groups` / `parameters` / `meta`），逐项执行 `DraftPlan` 严格校验、已注册节点类型校验、业务数据行/临时 Excel 样本禁入校验、`collect_verified_asset_ref_ids` 与 `check_constants`（拒绝手机号/邮箱等 PII 常量夹带与伪造资产 UUID）及写者数据集与规则集依赖授权校验；
   - 仅将通过校验的字段差异写入权威 `pycrdt.Doc` 并导出**服务端洁净增量帧**持久化与广播——任何客户端夹带的隐藏根、已删历史夹带敏感词、未满足依赖帧或伪造 `base_version` 均被彻底过滤，零字节落库、零字节外发；删源/降依赖时同步清除历史增量帧并强制重连回退至 GC 后的洁净快照。
2. **光标与协同身份由服务端强绑定**：
   - 客户端 Awareness 仅允许上报受限 UI 坐标与选中节点 ID（校验有限数值边界与标识符格式）；协作者 `account_id` / `employee_id` / `display_name` / 配色 / `can_edit` 一律由服务端从已验 `TenantContext` 注入后再广播，杜绝身份伪造与脚本注入。
3. **一次性握手票据与秒级撤权断链**：
   - 经既有鉴权接口 `POST /api/v1/tenant/analysis/canvases/{canvas_id}/collab/ws-ticket` 签发 30 秒单次票据（库内仅存 SHA-256 摘要，绑定 `tenant_id` / `canvas_id` / `account_id` / `employee_id` / `session_id` / `session_version` / `base_version`）；
   - WebSocket 握手通过 `Sec-WebSocket-Protocol` 子协议头传递票据（JWT 与票据均不进入 URL Query），服务端原子消费防重放，重放/过期/跨租户/跨画布一律拒绝（HTTP 403 / WS `4401` / `4403`）；
   - 订阅平台 `auth_policy_changed`、`session_changed` 与 `canvas_crdt_event` 撤销频道并配周期校准看门狗：一旦角色撤权、项目成员移出/降权、项目归档、内部分享撤回、画布删除、账号停用或新增未授权数据源依赖，秒级断开连接（`4403` / `4401`）或降级为只读（`capability_changed`）并拒绝写入。
4. **同代次 State Vector 差分重连、正式保存基线推进、离线合并与个人草稿隐私隔离**：
   - 协商 `zghmvp-crdt.diff.v1` 子协议的重连客户端在收到 `welcome` 后上报 `0x04` 受限单写者 State Vector 与本地 `seq`（上限 64 KiB）：当同 `epoch`、同 `base_version`、处于保留压实窗口内且历史连续未被删源清除时，服务端直接基于**当前已鉴权且经 GC 的洁净文档**生成 `0x05` 最小差分帧下发（绝不回放无权旧增量行）；跨基线、跨代次、超窗、删源断层、向量非法或超时均安全回退下发 `0x01` 全量洁净快照；
   - 正式保存（`update_canvas`）、版本回滚（`rollback_canvas_version`）或冲突合并（`merge_canvas_conflict`）同事务推进 `analysis_canvas_crdt_docs.base_version` 与 `epoch` 并广播 `baseline_changed`；
   - 断线重连时客户端携带 `base_version`，若落后于服务端最新正式版本，服务端拒绝旧基线写帧覆盖新版本（返回 `baseline_conflict` 并补发最新基线快照），前端保留离线草稿并执行三方结构合并（同基线重连与跨基线重连均保留远端独立新增/编辑的未冲突节点；跨基线存在同节点冲突则引导人工在 `CanvasConflictMergeModal` 决议）；
   - 打开画布命中既有个人草稿或主动点击恢复个人草稿时进入私有隔离态（暂停 CRDT 同步），严禁静默将个人草稿广播给协作者或覆盖共享草稿，须经用户明确选择「共享此草稿并加入协同」或「丢弃个人草稿并加入协同」后方恢复协同；无个人草稿的干净打开保持自动接入协同；
   - 切换画布、切租户或退出登录时立即销毁旧 `Y.Doc` 与 `Awareness` 实例，确保绝不跨画布串态。
5. **前向迁移与架构守卫**：
   - 租户前向迁移 `ade912340029` 新建三张协同表，降级前检测未发布增量帧及已压实但与正式画布存在差异的协同草稿并拒绝有损降级（仅空库或无待保存草稿改动时允许回退）；
   - `tests/architecture/test_routes.py` 显式登记已签定单条 WebSocket 路由白名单与票据路由 `WRITE_GUARD`，不放宽未登记路由拦截。
