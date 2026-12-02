# 员工后台工作列表排序 Spec｜Claude → Codex 审查交接

2026-12-02 · 基线 `main` = `origin/main` = `58a53e5` · 本文与 Spec 均未入库

## 结论

- **用户原话**：「所有的工作内容都应该有合理排序，比如客户管理，投诉处理，任务中心等等，不能点进去都是混乱的」。
- **产出**：`docs/specs/2026-12-02_admin-list-ordering-spec.md`，三段（现状证据、功能点、风险与决策）一次写完。用户要求跳过分段确认，直接交 Codex 审查。
- **没动**：业务代码、测试、迁移、版本号都没改；没提交、没推送、没部署；没查生产数据。
- **还在等**：D1–D4 由用户裁决；之后收到「开始」才编码。

请 Codex 复核：
1. 第一段的现状判断有没有错（每条都给了文件和符号）；
2. 第二段的排序规则是否符合业务，有没有漏掉的列表；
3. 第三段的风险是否说全，D1–D4 的推荐是否站得住。

## 一、现状要点（Spec 第一段摘要）

盘点 14 个列表。排序都在数据库层 `ORDER BY` 后分页（每页 50，取 51 判下一页），前端 `static/admin.js` 不排序；「待我关注」不分页，在服务层排。

主要乱源：

| 列表 | 位置 | 问题 |
|---|---|---|
| 客户管理 | `repositories/customers.py` · `list_customers` | 按 `Customer.updated_at`。这一列只在改客户主档时变；收消息走 `ensure_identity`，只在新身份时建 `Customer(display_name=...)`，不更新已有客户行。所以顺序和「最近谁在找我们」无关 |
| 投诉处理 | `repositories/complaints.py` · `list_open` | 只按更新时间，「投递失败」「分析失败」可能排在「已排队发送」后面，风险等级不参与 |
| 预订审批 | `services/approval_page_service.py` · `list_pending` | 需复核、冲突和普通待审批按创建时间混排，入住日期不参与 |
| 知识库条目 | `routes/knowledge.py` · `KnowledgeAdminService.list_all` | 纯插入顺序（`id` 升序） |
| 待我关注 | `services/admin_operations_service.py` · `_attention_items` | 五类事项只按 `updated_at`，没有平局键 |
| 任务归档/终态筛选 | `repositories/operations.py` · `list_all_open` | 用的是开放任务的「服务日最早在前」，查历史时最近关掉的沉底 |
| 客户详情·记忆 | `repositories/customers.py` · `customer_detail` | `status` 存枚举成员名，按字母排成 ACTIVE→CANDIDATE→DISPUTED…，待复核的排在已生效后面 |

其余：知识候选 `last_seen_at` 可空，两库空值位置不同；客户详情任务 `service_date` 可空同理；合并建议无平局键；房源停用和在用混排。

不改的列表：入住安排/工作台（`_room_risk_sort_key` 已稳定）、住宿页签、对话时间线、审计/配置版本/诊断日志。

## 二、规则要点（Spec 第二段摘要）

通用：主键做平局键；分页前在数据库排好；可空列显式 `NULLS FIRST/LAST`；只改顺序，不改筛选、条数、布局。状态优先级用 `case()` 绑定枚举成员（ORM 枚举列存大写成员名）。

| # | 列表 | 新排序 |
|---|---|---|
| L1 | 客户 | 需处理（开放任务/未结客诉/记忆待复核/合并待复核）在前 → 最近消息 `sent_at` 倒序（无消息最后）→ 编号倒序 |
| L2 | 客诉 | ①投递失败、分析失败 ②待复核、编辑中、已退回 ③待分析 ④已排队发送 → 严重与未知风险 > 高 > 一般 → 时间（D2）→ 编号 |
| L3 | 开放任务 | 服务日升序、无日期最前（保持）→ 同日按状态：待确认→待分派→待检查→进行中→已分派 → 编号 |
| L4/L5 | 归档/终态 | 归档时间倒序；终态按关闭时间倒序（空值最后）→ 更新倒序 → 编号倒序 |
| L6 | 审批 | ①需复核、冲突 ②待审批 ③创建中 → 入住日期升序 → 创建时间 → 编号 |
| L7 | 知识条目 | 启用在前 → 分类 → 最近更新 → 编号（D3） |
| L8 | 知识候选 | 累计次数倒序 → 最近出现倒序（空值最后）→ 编号倒序 |
| L9 | 资料核实 | 开放在前（保持）→ 等人处理（已整理/没找到/整理失败）→ 待处理 → 整理中 → 时间（D2）→ 编号 |
| L10 | 待我关注 | 客诉 → 凭证 → 入住提醒 → 待确认任务 → 客户合并；客诉内失败类在前 → 时间（D2）→ 记录编号 |
| L11 | 房源 | 在用在前 → 房名 → 编号 |
| L12–L15 | 客户详情 | 任务/客诉开放在前；记忆待复核→已生效→其余；合并建议加平局键 |

验证计划：每个列表一条判别性集成测试（真实仓储 + 临时 SQLite，改前应失败）；客户、客诉、任务三个主列表各一条路由级测试；PostgreSQL 专项一条兜底 `case()` 与 `NULLS LAST`；不涉及回复路径，不跑真实模型门禁，不做测试号验收；最后由用户在登录后台确认。

## 三、待决策与风险（Spec 第三段摘要）

| 决策 | 推荐 | 备选 |
|---|---|---|
| D1 客户列表 | 需处理在前 → 最近消息 | 只按最近消息（筛选里已有「需关注」） |
| D2 无截止队列组内次序（客诉、资料核实、待我关注） | 等得最久在前 | 最近更新在前（现有习惯） |
| D3 知识条目 | 启用 → 分类 → 最近更新 | 分类 → 问题文字 |
| D4 版本 | 1.79.3（只改排序，无迁移） | 1.80.0 |

风险：
- **客户列表性能**：L1 用关联子查询算最近消息和需处理标记，不加列、不加迁移。`messages` 只有 `conversation_id` 单列索引和 `(conversation_id, message_type, id)` 复合索引，没有覆盖 `sent_at`。客户过万或明显变慢时，再加 `customers.last_activity_at` 或 `messages(conversation_id, sent_at)` 索引，代码里用 `ponytail:` 注释写明。
- **员工习惯**：客诉、审批、待我关注顺序变化明显；回滚只需还原排序表达式。
- **两库差异**：用 PostgreSQL 专项测试兜底。
- **旧测试**：断言旧顺序的会随新规则改，发布记录逐条写原因。

## 四、请 Codex 重点看

1. **L1 的「最近活动」口径**：用 `messages.sent_at`（经 `conversations.customer_id`）是否最合适？是否应该把员工发出的消息也算活动，还是只算客人发来的？没有会话的客户（只从订单导入）放最后是否合理？
2. **L2 状态分组**：「已退回」放在第②组（和待复核同组）对不对？「已排队发送」放最后是否会掩盖卡在队列里的单子？未知风险按「严重」对待是否过度？
3. **L3 同日状态次序**：待确认→待分派→待检查→进行中→已分派，这个次序是否符合员工实际处理顺序？
4. **L6 审批**：「创建中」放最后合理吗？它可能是卡住的，需要人看。
5. **D2 先到先处理**：对客诉这种高风险队列，等得最久在前是否会让新来的严重客诉被压在老的一般客诉下面？（目前规则里风险排在时间之前，应该不会，请确认这个推理。）
6. **L1 性能评估**：关联子查询在 PostgreSQL 上每页 51 行的代价，现有索引够不够；是否有现成的「最近消息时间」可以复用而我没找到。
7. **漏项**：员工后台还有没有其他列表页没进盘点。
8. **测试计划判别性**：每条测试都要求改前失败，是否足够；PostgreSQL 专项放在哪个现有文件最合适。

## 五、工作区状态

```
 M .impeccable/config.json        ← 其他会话，未动
?? .impeccable/surfaces/          ← 其他会话，未动
?? PRODUCT.md                     ← 其他会话，未动
?? docs/specs/2026-12-02_admin-list-ordering-spec.md                         ← 本次
?? docs/reviews/2026-12-02_claude-to-codex-admin-list-ordering-spec-review-handoff.md  ← 本次
```

## 六、证据绑定（SHA-256 前 16 位）

| 文件 | 摘要 |
|---|---|
| `docs/specs/2026-12-02_admin-list-ordering-spec.md` | `77827d7e6d254916` |
| `src/homestay_bot/repositories/customers.py` | `f36fdd8338928258` |
| `src/homestay_bot/repositories/complaints.py` | `69b7c5d4d2b1c447` |
| `src/homestay_bot/repositories/operations.py` | `fb358c59cb96b301` |
| `src/homestay_bot/services/approval_page_service.py` | `7d4c52bc18ec68e9` |
| `src/homestay_bot/routes/knowledge.py` | `7417b6824519d586` |
| `src/homestay_bot/repositories/knowledge_referrals.py` | `50447e61af478be4` |
| `src/homestay_bot/services/admin_operations_service.py` | `a3025f3d0ca0cf06` |
| `src/homestay_bot/repositories/admin_operations.py` | `b7cebe0595a84a90` |
| `src/homestay_bot/services/property_admin_service.py` | `9ce3f4c5e40d39d4` |

源码摘要对应基线 `58a53e5`；审查时摘要不一致，说明源码已被其他会话改动，需先重核第一段。
