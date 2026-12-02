# 员工后台工作列表排序 Spec（第三版）

状态：定稿（第三版），Codex 三审通过（`docs/reviews/2026-12-02_codex-to-claude-admin-list-ordering-spec-third-review.md`），R1–R5、S1–S4 全部关闭，用户 2026-12-02 回复「全按推荐，开始」：D1–D7 全部采用推荐项，进入实施。

起因（用户原话）：「所有的工作内容都应该有合理排序，比如客户管理，投诉处理，任务中心等等，不能点进去都是混乱的」。

本文区分两类内容：**技术事实**（代码现状、实现约束，标注文件与符号）和**业务规则**（谁排前面，标「待用户裁决」的需用户拍板）。

## 第一段：现状证据

盘点范围：员工后台所有列表页，以及客户详情里的列表页签。分页列表的排序都在数据库层（`ORDER BY` 后 `OFFSET/LIMIT`），前端 `static/admin.js` 不做任何排序；不分页的「待我关注」和房间视图（`_room_items`、`_room_risk_sort_key`）在服务层用 Python 排序。

| # | 页面 | 代码位置（文件 · 符号） | 当前排序 | 分页 | 问题 |
|---|---|---|---|---|---|
| 1 | 客户管理 `/employee/customers` | `repositories/customers.py` · `list_customers` | `Customer.updated_at DESC, Customer.id` | 每页 50，取 51 判下一页 | **主要乱源**。`updated_at` 只在改客户主档（备注、电话、合并）时才变；收消息走 `ensure_identity`，只在新身份时建 `Customer(display_name=...)`，不更新已有客户行。顺序和「最近谁在找我们」无关 |
| 1b | 客户详情 · 合并对象搜索 | `routes/customers.py` · `_render_customer_detail` → 同一个 `list_customers`（`offset=0, limit=50`，再剔除当前客户） | 同上 | 只取前 50 | 与主列表共用查询。改主列表排序会改变命中超过 50 人时合并搜索能选到谁（Codex R2） |
| 2 | 投诉处理 `/employee/complaints` | `repositories/complaints.py` · `list_open` | `updated_at DESC, id DESC` | 每页 50 | 不分状态、不分风险，失败类可能排在「已排队发送」后面 |
| 3 | 任务中心（管理员） | `repositories/operations.py` · `list_all_open` | `service_date ASC NULLS FIRST, id` | 每页 50 | 开放任务大体合理，但同一天不看状态；**归档视图**和**按终态筛选**也用「服务日最早在前」，查历史时最近关掉的沉底 |
| 4 | 任务中心（普通员工） | `repositories/operations.py` · `list_assigned_open` | 同上 | 每页 50 | 同上（员工无归档视图，可按终态筛选） |
| 5 | 预订审批 | `services/approval_page_service.py` · `list_pending` | `created_at DESC, id DESC` | 每页 50 | 需复核、冲突与普通待审批混排，入住日期不参与 |
| 6 | 知识库条目 | `routes/knowledge.py` · `KnowledgeAdminService.list_all` | `KnowledgeEntry.id` 升序 | 每页 50 | 纯插入顺序，启用和停用混排 |
| 7 | 知识库待审核候选 | `routes/knowledge.py` · `KnowledgeAdminService.list_candidates` | `last_seen_at DESC, id DESC` | 分页 | `last_seen_at` 可空，PostgreSQL 降序空值在前、SQLite 在后；排序不用出现次数 |
| 8 | 资料核实 | `repositories/knowledge_referrals.py` · `list_recent` | 开放在前 → `created_at DESC, id DESC` | 每页 50 | 开放组内「整理中」和「已整理」不分先后 |
| 9 | 待我关注 | `services/admin_operations_service.py` · `_attention_items`（数据来自 `repositories/admin_operations.py` · `list_attention`） | 仓储逐类按 `updated_at, id` 升序读取后按固定次序拼接；服务层把凭证、提醒、任务按（类型、房源、状态）归组，取组内最新记录代表整组，再整体 `sorted(key=updated_at, reverse=True)` | 不分页 | 五类事项只按更新时间混排。**更正（Codex R3）**：Python 排序是稳定的，同键保留输入次序，而输入次序由仓储的 `updated_at, id` 决定，所以初稿「同一时间刷新可能换位」没有依据，删去 |
| 10 | 房源 | `services/property_admin_service.py` · `list_all` | `PropertyProfile.title, id` | 不分页 | 停用和在用混排 |
| 11 | 客户详情 · 任务 | `repositories/customers.py` · `customer_detail` | `service_date DESC, id DESC`，限 50 | — | 开放和已完成混排；`service_date` 可空，两库空值位置不同 |
| 12 | 客户详情 · 客诉 | 同上 | `updated_at DESC, id DESC`，限 50 | — | 未结和已结混排 |
| 13 | 客户详情 · 记忆 | 同上（`load_memory`） | `status, updated_at DESC, id DESC`，限 100 | — | `status` 存枚举成员名，按字母排成 ACTIVE→CANDIDATE→DISPUTED→…，待复核排在已生效后 |
| 14 | 客户详情 · 合并建议 | 同上（`load_governance`） | `created_at DESC`，无平局键 | — | 同一时刻的建议顺序不确定 |

本次不改（已有明确业务排序或本就是时间日志）：

- 入住安排 / 今日工作台房间：`services/admin_operations_service.py` · `_room_risk_sort_key`。
- 小程序首页横幅：`services/miniprogram_home_admin.py` · `MiniProgramHomeAdminService.view`（人工排序号 + 编号）；房源展示照片：`services/room_showcase_admin.py` · `RoomShowcaseAdminService.view`（`sort_order, id`）。（Codex 补列）
- 客户详情住宿页签、对话时间线；安全审计、运行配置版本、诊断投递链。

技术约束（来自代码）：

- **枚举 CASE 写法**（Codex R5，本机复现）：ORM 枚举列存成员名。`case({S.ASSIGNED: 1}, value=列, else_=2)` 对 `ASSIGNED` 行返回 **2**（映射式比较落空，全部掉进默认档）；`case((列 == S.ASSIGNED, 1), else_=2)` 返回 **1**。复现脚本用项目 `.venv` 的 SQLAlchemy 与内存 SQLite。现有正确写法见 `repositories/knowledge_referrals.py` · `list_recent`（`case((status.in_(...), 0), else_=1)`）。
- 生产 PostgreSQL，测试多用 SQLite（本机 3.54.1，支持 `NULLS FIRST/LAST`）。现有代码只有任务列表显式写了 `nullsfirst()`。
- `Customer` 没有最近活动列。`Conversation.updated_at`（`TimestampMixin.onupdate`）只在会话行本身被改写时变（模式、负责人、入住确认、检测语言变化，见 `services/conversation_service.py`、`repositories/conversations.py`），普通收发消息不更新它。真实的客人来信时间只能取 `Message.sent_at` 且 `Message.origin == MessageOrigin.GUEST`；现有同口径写法见 `repositories/credentials.py` · `_context_for_order`。
- 「已清空」消息：`repositories/customers.py` 测试数据重置把正文置空并写 `message_metadata={"cleared_by": "test_data_reset"}`（行保留作去重），`customer_messages` 用 `message_metadata["cleared_by"]` 判定。
- `messages` 索引：`conversation_id` 单列、`ix_messages_conversation_type_id (conversation_id, message_type, id)`，没有覆盖 `origin` 或 `sent_at` 的索引。
- 「仅看待处理」筛选（`list_customers` 的 `attention`）= 有开放任务**或**未结客诉；记忆复核（`memory_review`）、合并复核（`merge_review`）是两个独立筛选。
- 客诉：`services/complaint_admin_service.py` · `_delivery_in_flight` 按出站任务（`JobStatus.PENDING/RUNNING`）判断是否在途。投递失败后 worker 可能把原任务放回 PENDING 自动重试，此时 `_actions` 禁止重发、关闭、退回。仅凭客诉状态看不出投递失败的单能否人工处理。`return_for_analysis` 把状态改为 `RETURNED` 并重新登记生成任务，即退回后在等系统重新分析。
- 客诉风险 `ComplaintReview.risk_level` 是字符串，取值 `critical/high/normal`；`web.py` · `complaint_risk_zh` 把其他取值显示为「待核实」。
- 预订审批：`services/booking_service.py` · `CREATING_STALE_AFTER = 5 分钟`，`application.py` worker 循环把超时的「创建中」转入人工核验（`repositories/approvals.py` · `recover_stale_creating`），届时进入需复核组。
- 各工作表的时间列：客诉、资料核实、凭证、提醒、任务、合并建议都继承 `TimestampMixin`（`created_at`、`updated_at`，后者 `onupdate`）。**更正（Codex S2）**：资料核实 `KnowledgeReferral` 同样有 `updated_at`，第二版说「只有 `created_at`」是错的。任务另有 `closed_at`、`archived_at`。
- 进入当前状态的时间（Codex S3）：入住提醒有 `LifecycleReminder.manual_followup_at`（可空）。`repositories/lifecycle_reminders.py` · `ensure_reminder` 建行时状态是 `SCHEDULED`，`mark_manual_followup` 转人工时才写这一列，所以提醒的建单时间不等于它进入人工待办的时间。其他队列没有这类列：关注页纳入的待确认任务建单即为待确认（`repositories/operations.py` · `create_pending_confirmation` 等、`repositories/credentials.py` 创建时直接写 `PENDING_CONFIRMATION`；周转保洁 `create_turnover` 建单为待分派，手工任务 `create_manual_task` 可建单即分派，但它们不进关注页），合并建议建单即为待处理，这两类的建单时间就是进入待办的时间；凭证投递建单后才转入需复核或人工跟进（`repositories/credentials.py`），没有转入时间列，只能用建单时间近似。
- 「待我关注」的客诉投影（`list_attention`）目前只带出编号、状态、更新时间，没有风险等级和建单时间。

## 第二段：功能点（排序规则）

### 通用规则（技术）

- **R0 稳定**：每个列表最后用主键做平局键。翻页不重不漏**仅在两次翻页之间数据和排序键都没变时成立**；期间有人改了状态或来了新消息，记录可能跨页移动，这是偏移分页的固有性质，本次不改分页方式。
- **R0 分页前排好**：排序全部在数据库 `ORDER BY`；「待我关注」不分页，继续在服务层对完整集合排序。
- **R0 空值位置写死**：可空排序列显式 `NULLS FIRST/LAST`。
- **R0 枚举 CASE**：状态优先级一律用条件式 `case((列 == 成员, n), (列.in_([...]), m), else_=k)`，禁止 `case({...}, value=列)` 映射式写法。
- **R0 只改顺序**：不改筛选条件、每页条数、可见范围和页面布局。

### 队列等待起点（技术事实 + 业务规则）

D2 的两个选项在各队列分别对应下表字段（都用现有列，不加迁移）：

| 队列 | D2 = 等得最久在前（推荐） | D2 = 最近更新在前（备选） |
|---|---|---|
| 客诉（L2，及「待我关注」里的客诉） | `ComplaintReview.created_at ASC`（建单时间；员工改草稿、退回都不改变顺位） | `updated_at DESC` |
| 资料核实（L9，仅开放组） | `KnowledgeReferral.created_at ASC` | `KnowledgeReferral.updated_at DESC` |
| 资料核实（L9，结束组） | 两种选项都保持 `created_at DESC, id DESC` | 同左 |
| 入住提醒（L10） | `COALESCE(manual_followup_at, created_at) ASC`：转人工的时间，历史记录缺失时回退建单时间（S3） | `updated_at DESC` |
| 凭证人工跟进（L10） | `created_at ASC`（没有转入时间列，以建单时间近似） | `updated_at DESC` |
| 待确认任务、客户合并（L10） | `created_at ASC`（建单即进入待办） | `updated_at DESC` |

「待我关注」的归并卡片（凭证、提醒、任务）：推荐选项取组内**最早**等待起点升序，备选取组内**最新** `updated_at` 倒序。

可判定样例：
- 资料核实（S2）：同一状态的甲、乙、丙分别于周一、周二、周三创建，周四、周六、周五更新 → 推荐得甲乙丙，备选得乙丙甲；误用 `created_at DESC` 会得丙乙甲。
- 入住提醒（S3）：两间房各一条可见提醒，甲周一建、周五转人工，乙周二建、周三转人工 → 推荐（按转人工）乙在前；若改按建单时间则甲在前。

已知局限：客诉退回、投递失败后起点不重置；凭证用建单时间近似转入时间。要精确按「进入当前状态」排队需加状态变更时间列（迁移），本次不做。

### 逐个列表（「→」表示先按左边，相同再按右边）

| # | 列表 | 新排序 |
|---|---|---|
| L1 | 客户管理主列表 | 提升组（D1）在前 → 最近一条**客人来信**时间倒序（没有来信的排在各自组末尾）→ 编号倒序。口径见下文 |
| L1b | 合并对象搜索 | **保持现状** `Customer.updated_at DESC, id`（Codex R2），只限定 L1 用于主列表入口 |
| L2 | 投诉处理 | 见下文「L2 客诉」（D5、D6） |
| L3 | 任务中心 · 开放任务 | 服务日期升序、无日期在最前（保持）→ 同一天按状态（管理员和员工次序不同，D7）→ 编号 |
| L4 | 任务 · 归档视图（管理员，`archived=True`，含同时选了终态） | `archived_at DESC NULLS LAST` → 编号倒序 |
| L5 | 任务 · 按终态筛选（未选归档；管理员或员工，`status` 为已完成/已取消/已失效） | `closed_at DESC NULLS LAST` → `updated_at DESC` → 编号倒序 |
| L6 | 预订审批 | ① 需复核、冲突 → ② 待审批 → ③ 创建中（超时会被 worker 转入①）→ 入住日期升序 → 创建时间**升序**（先提交的先审）→ 编号升序 |
| L7 | 知识库条目 | 启用在前 → 分类 → `updated_at DESC` → 编号（D3） |
| L8 | 知识库候选 | `total_occurrences DESC` → `last_seen_at DESC NULLS LAST` → 编号倒序 |
| L9 | 资料核实 | 开放在前（保持）→ 开放组内：已整理、没找到答案、整理失败（等人）→ 待处理 → 整理中（等模型）→ 时间（D2：`created_at ASC` 或 `updated_at DESC`）→ 编号；结束组 `created_at DESC, id DESC` |
| L10 | 待我关注 | 类别：客诉 → 凭证人工跟进 → 入住提醒 → 待确认任务 → 客户合并（保持现有纳入范围）→ 客诉之间用与 L2 相同的规则（D5、D6）→ 其他类别按等待时间（D2）→ 记录编号。见下文 |
| L11 | 房源 | 在用在前 → 房名 → 编号 |
| L12 | 客户详情 · 任务 | 开放在前 → `service_date DESC NULLS LAST` → 编号倒序 |
| L13 | 客户详情 · 客诉 | 未结（非已发送、非已关闭）在前 → `updated_at DESC` → 编号倒序 |
| L14 | 客户详情 · 记忆 | 候选、争议 → 已生效 → 其余 → `updated_at DESC` → 编号倒序 |
| L15 | 客户详情 · 合并建议 | `created_at DESC` → 编号倒序 |

### L1 客户：活动口径与提升组（Codex R4）

- **最近活动** = 该客户所有会话里，最近一条 `origin == GUEST` 且未标记 `cleared_by` 的消息的 `sent_at`。员工、机器人发出的消息不算（否则群发、自动回复会把客户顶上来）；已清空的是测试数据重置留下的空行，不算。只有订单、从没来信的客户放在各自提升组的末尾。
- **提升组**由 D1 决定。推荐与现有「仅看待处理」筛选同口径（有开放任务或未结客诉），这样「排在前面的」和「点筛选看到的」是同一批人；记忆复核、合并复核已有独立筛选，不参与提升。

### L2 客诉（Codex R1）

技术事实：退回（`RETURNED`）在等系统重新分析；已排队发送（`SEND_QUEUED`）在等 worker；投递失败（`DELIVERY_FAILED`）可能正在自动重试，仅凭客诉状态判断不了。

推荐规则（D5 待用户裁决）：

1. **可人工处理组**：投递失败、分析失败、待复核、编辑中 → 组内按风险：严重 → 高 → 一般（「待核实」见 D6）→ 同风险内失败类（投递失败、分析失败）在前 → 等待时间（D2）→ 编号。
2. **等系统组**：待分析、已退回 → 风险 → 时间 → 编号。
3. **已排队发送**最后 → 风险 → 时间 → 编号。

可判定样例：一般风险的「投递失败」（编号 1）和严重风险的「待复核」（编号 2）同时存在 → **严重待复核在前**。理由：风险优先于失败类，严重客诉先看；投递失败的单还可能在自动重试，员工打开也可能不能重发。

不引入出站任务状态：投递失败一律归可人工处理组。上限：自动重试期间员工点进去，重发、编辑、关闭按钮会被 `_actions` 禁用，只能等重试结束。如果以后要识别「卡在队列里」的单，需要另定判据（比如已排队超过 N 分钟），本次不做。

### L3 同日状态次序（D7）

- 管理员（`list_all_open`）推荐：待确认 → 待分派 → 待检查 → 进行中 → 已分派（先排轮到管理员处理的）。
- 普通员工（`list_assigned_open`，只能看到分派给自己的任务）。**更正（Codex S4）**：待检查的任务员工仍能处理，执行人可以补清单、上传照片、标记完成，证据齐备时确认房间可入住（`templates/tasks/detail.html`；`services/task_page_service.py` · `transition`、`services/business_task_service.py` · `transition` 核对分派关系与状态迁移）。所以这是工作取舍，不是「等管理员」：
  - 推荐**优先收尾**：进行中 → 待检查 → 已分派（先把做了一半的收掉，房间才能尽快可入住）；
  - 备选**优先开工**：进行中 → 已分派 → 待检查。
- 只调整列表顺序，操作权限沿用现状。

### L10 待我关注（Codex R3、S1、S3）

- **客诉与投诉处理页同序**（S1）：关注页纳入的客诉是待复核、编辑中、投递失败、分析失败、已退回。它们之间按 L2 规则排：可人工处理的四种 → 风险（D5、D6）→ 失败类 → 等待时间；已退回在等系统重新分析，排在这四种之后。这样同一批客诉在两个入口的相对顺序一致。五类事项的纳入范围保持现状，展示次序按 L10（现行页面是全局按更新时间倒序，固定类别次序是本次新增）。不查出站任务，不改卡片布局。
- `repositories/admin_operations.py` · `AttentionRecord` 增加排序用的投影：客诉带 `risk_level`；各类带等待起点（客诉、凭证、任务、合并取 `created_at`，提醒取 `COALESCE(manual_followup_at, created_at)`）。
- 归并组（凭证、提醒、任务）的**排序键**按「队列等待起点」表取组内最早（推荐）或最新 `updated_at`（备选）。
- 卡片**展示**不变：仍显示组内最新记录的更新时间与跳转目标，`record_ids` 保留全组编号供批量处置。
- 可判定样例：
  - 甲房凭证人工跟进有周一、周五建的两条，乙房只有周三一条 → 推荐下**甲房卡片在前**（周一 < 周三），卡片显示时间仍是甲房最新的周五。
  - 同一批客诉「一般投递失败（编号 1）、严重待复核（编号 2）、已退回（编号 3，最早建单）」→ 投诉处理页和关注页都应排成：严重待复核 → 一般投递失败 → 已退回。

### 实现位置（只改排序表达式和必要的透传参数）

- `repositories/customers.py` · `list_customers`：增加一个默认保持旧序的仅关键字参数，只有主列表入口传新排序，合并搜索不改调用。不靠查询参数类型或条数猜入口：主列表的纯关键词搜索和合并搜索都会传同样的字符串。主列表入口逐层透传：`routes/customers.py` · `customer_index` → `application.py` · `SessionCustomerAdminService.list_customers` → `services/customer_admin_service.py` · `CustomerAdminService.list_customers` → 仓储。同步修改两个 Protocol：`routes/customers.py` · `CustomerAdminServicePort`、`services/customer_admin_service.py` · `CustomerAdminRepositoryPort`，以及使用旧签名的测试替身（`tests/unit/test_customer_admin_service.py`、`tests/integration/test_customer_routes.py`）。`customer_detail` 改详情页签排序。
- `repositories/complaints.py` · `list_open`
- `repositories/operations.py` · `list_all_open`、`list_assigned_open`（按 `archived`、`status` 分派 L3/L4/L5）
- `services/approval_page_service.py` · `list_pending`
- `routes/knowledge.py` · `KnowledgeAdminService.list_all`、`list_candidates`
- `repositories/knowledge_referrals.py` · `list_recent`
- `repositories/admin_operations.py` · `AttentionRecord`、`list_attention`；`services/admin_operations_service.py` · `_attention_items`
- `services/property_admin_service.py` · `list_all`
- 状态优先级写在所属仓储里，不抽公共排序模块。例外是客诉：L2 与 L10 共用同一业务规则，分别由数据库（`list_open`）和 Python（`_attention_items`）执行，用双入口同序样例防止两处偏离。

### 验证

- **每个改了顺序的列表一条判别性集成测试**（`tests/integration`，真实仓储 + 临时 SQLite，改前跑必须失败）。下面的预期对应推荐选项；用户选了备选，预期随之调整。样本要求：
  - 主键顺序与期望业务次序**相反**，这样枚举 CASE 写错、所有行都掉进默认档时，测试必然失败（R5）。
  - L2 与 L10 用同一批客诉「一般投递失败、严重待复核、已退回」，断言两个入口相对顺序一致（S1）；另加一例「待核实」与「高」同档、由等待时间决胜（D6）。
  - L9 用「甲乙丙」样例（S2）；L10 用「甲房周一+周五、乙房周三」凭证归并样例（断言卡片显示时间和 `record_ids`）和「甲周一建周五转人工、乙周二建周三转人工」提醒样例（S3）。
  - L3 管理员与员工两套同日次序，样本**同一服务日期**，确保真正走到状态这一排序键（S4）；任务列表覆盖组合筛选：管理员「归档 + 终态」走 L4，员工「终态」走 L5，「开放状态值」仍走 L3。
- **跨页**：L1、L2 各构造第 50、51 条同排序键的记录，断言两页合起来不重不漏（数据不变的前提下）。
- **真实装配路由测试**：客户、客诉、任务三个主列表各一条，断言页面行顺序。
- **合并对象搜索单独覆盖**（R2）：宽泛查询命中超过 50 个客户，让第 50 名附近的候选在新旧排序下换位；断言主列表按新序、合并选择器可见集合仍按旧序。合并搜索这一条是兼容性保护，改前改后都应通过。
- **PostgreSQL 专项**：新建 `tests/integration/test_admin_list_ordering_postgresql.py`，复用 `pg_engine` fixture（`tests/integration/test_retention_postgresql.py`），核对枚举分组和空值顺序；CI 的 PostgreSQL 步骤按 `test_*_postgresql.py` 收集。
- **L1 性能**（R4）：在隔离 PostgreSQL 造代表性分布（客户数、每人会话和消息数参考生产量级，生产只读查询需另行授权），对默认列表和「仅看待处理」「入住状态」等筛选列表跑 `EXPLAIN (ANALYZE, BUFFERS)`，结果记入发布记录。按实测决定是否调整查询写法或加索引；需要索引就要迁移，届时回到 Spec 修订。
- 改了 `application.py`，提交前本地跑一次全量。
- 不涉及回复路径，不跑真实模型门禁；不涉及客人收发，不做测试号验收。
- 完成标准最后一项：用户在登录后台确认不再混乱。

## 第三段：风险与决策

### 待用户决策

| 编号 | 问题 | 推荐 | 备选 |
|---|---|---|---|
| D1 | 客户主列表哪些人提前 | 与「仅看待处理」同口径：有开放任务或未结客诉 | ① 四类都提前（再加记忆复核、合并复核）；② 不提前，只按最近来信 |
| D2 | 客诉、资料核实、待我关注同组内的先后 | 等得最久在前：客诉、资料核实按建单时间，入住提醒按转人工时间（见「队列等待起点」表） | 最近更新在前（各队列 `updated_at DESC`）。注意资料核实现在是按建单时间倒序，选哪一项都会改变现状 |
| D3 | 知识库条目 | 启用 → 分类 → 最近更新 | 分类 → 问题文字 |
| D4 | 版本号 | 1.79.3（只改排序，无迁移） | 1.80.0 |
| D5 | 客诉跨状态先后（L2，关注页的客诉同样适用） | 可人工处理组内**风险优先于失败类**：严重待复核排在一般投递失败前。取舍：持续有更高风险客诉时，一般风险的失败单可能长期靠后；目前没有可据以定「失败超过几小时提级」的服务时限或积压数据，本次不加提级 | 失败类整体最前（初稿做法）。两个入口都按这一规则，不会出现一页失败在前、另一页严重在前 |
| D6 | 风险「待核实」（未知取值）放哪档 | 与「高」同档：分类结果异常要人看，但不压过已确认的严重 | 与「严重」同档 |
| D7 | 任务同日状态次序 | 管理员：待确认 → 待分派 → 待检查 → 进行中 → 已分派；员工优先收尾：进行中 → 待检查 → 已分派 | 员工优先开工：进行中 → 已分派 → 待检查；或两种角色都用管理员那套 |

### 风险

- **客户列表性能**：关联子查询按客户聚合客人来信，计算量取决于筛选后的客户数、每人的会话和消息分布、实际执行计划，`LIMIT 51` 只限制返回行数。初稿「几千可忽略、一万再处理」没有实测，已删去，改为上文的 PostgreSQL 执行计划核对。`cleared_by` 判断要读 JSON 字段，也列入执行计划观察。
- **投递失败归可人工处理组**：自动重试窗口内会出现「排在前面却点不动」的单，见 L2 上限说明。
- **等待起点不重置**：选 FIFO 后，退回或重试过的老单仍按建单时间排在前面，这正是「先到先处理」的意图，但员工可能觉得它「一直挂着」。
- **员工习惯变化**：客诉、审批、待我关注顺序变化明显；回滚就是还原排序表达式。
- **两库差异**：PostgreSQL 专项测试兜底。
- **旧测试**：断言旧顺序的测试随新规则更新，发布记录逐条写原因。

### 不做

- 不新增列、索引或迁移（性能实测证明必须加时回到 Spec）；不改页面布局、每页条数和筛选项；不加点表头切换排序；不改分页方式。
- 不改入住安排、工作台、小程序横幅、房源展示照片、审计、配置版本、诊断页的排序。
- 不按出站任务状态细分投递失败的客诉。

## 修订记录

- 2026-12-02 第一版：三段一次写完，交 Codex 审查。
- 2026-12-02 定稿：按 Codex 三审校正两处表述——关注页「五类次序不变」改为「纳入范围不变、展示次序按 L10」；「任务建单即为待确认」限定为关注页纳入的待确认任务；注明 L2 与 L10 由数据库和 Python 分别执行同一规则。
- 2026-12-02 第三版：按 Codex 二审 S1–S4 修订——关注页的客诉之间采用与投诉处理页相同的 L2 规则，投影补风险等级（S1）；更正资料核实也有 `updated_at`，写全 D2 两个选项在各队列的字段和「甲乙丙」样例（S2）；入住提醒改按转人工时间 `manual_followup_at`、缺失回退建单时间，并更正「没有任何表记录进入当前状态的时间」（S3）；更正员工仍能处理待检查任务，D7 员工侧改为「优先收尾 / 优先开工」二选一（S4）；补两个 Protocol 和测试替身到实现清单；测试预期随最终裁决调整，同日样例用同一服务日期；数据库排序表述限定为分页列表。
- 2026-12-02 第二版：按 Codex 回执 R1–R5 修订——客诉改为「可人工处理组内风险优先」并给出样例（D5、D6）；合并对象搜索保持旧序（L1b）；写明各队列等待起点字段和归并卡片排序（L10）；更正「待我关注会换位」的现状描述；客户活动改为客人来信口径，提升组对齐现有筛选，删除未实测的性能阈值；增加枚举 CASE 写法约束和反序样本；任务同日次序按角色区分（D7），写明归档与终态组合筛选的走向；审批同日次序方向写明；补列小程序横幅和房源展示照片为不改项。
