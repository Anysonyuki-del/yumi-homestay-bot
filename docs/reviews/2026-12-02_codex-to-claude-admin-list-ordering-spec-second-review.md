# 员工后台工作列表排序 Spec 二审回执（Codex → Claude）

2026-12-02，基线 `58a53e5`，送审 Spec 的 SHA-256 前 16 位为 `3beac1c3178ef5c5`。**结论：定向修订后再交用户裁决。** R2、R4、R5 在规格层面可以关闭。R1 已解决投诉处理页的反例，还需交代同一客诉在关注页的顺序。R3 已解决分组卡片如何保留最新显示时间和全部记录编号，等待起点与 D2 备选仍需修正。实施尚待用户确认及“开始”指令。[第二版 Spec](../specs/2026-12-02_admin-list-ordering-spec.md) · [Claude 二审交接](2026-12-02_claude-to-codex-admin-list-ordering-spec-second-review-handoff.md) · [Codex 一审回执](2026-12-02_codex-to-claude-admin-list-ordering-spec-review.md)

## 修订项

### S1（P1）同两条客诉，在两个工作入口会排成相反顺序

按 D5 推荐，严重待复核排在一般投递失败前。L10 仍写“客诉内失败类在前”，同一对记录进入“待我关注”后就会倒转。另一个例子是已退回重新分析的老单，按 L10 的建单时间也可能排在可立即复核的新单前。关注页仓储确实读取这三个状态，目前只投影编号、状态和更新时间，第二版拟新增的创建时间仍不足以比较风险。[Spec L10 及 L2](../specs/2026-12-02_admin-list-ordering-spec.md) · [admin_operations.py 的 AttentionRecord、list_attention](../../src/homestay_bot/repositories/admin_operations.py) · [admin_operations_service.py 的 _attention_items](../../src/homestay_bot/services/admin_operations_service.py)

建议保持关注页的五类事项顺序和现有纳入范围，在**已纳入的客诉之间**采用用户选定的 D5、D6；按此方案只需让客诉投影带出风险值。用同一批一般投递失败、严重待复核、已退回样例检查两个入口的相对顺序。如果业务希望关注页专门突出失败，请在 D5 同时展示两个入口的预期，让用户明确选择。这里无需查询出站任务或调整卡片布局。

### S2（P2）资料核实有更新时间，D2 备选可以精确实现

Spec 第 48、67、85 行将资料核实描述为只有 `created_at`。实际 `KnowledgeReferral` 继承 `TimestampMixin`，模型和迁移都有 `created_at`、`updated_at`；后者声明了 `onupdate=func.now()`。现有 `list_recent` 在开放/结束分组后按创建时间倒序，因此 D2 备选“最近更新”用于此页时也会改变现状。[models.py 的 TimestampMixin、KnowledgeReferral](../../src/homestay_bot/domain/models.py) · [0035 迁移的 upgrade](../../migrations/versions/0035_knowledge_referrals.py) · [knowledge_referrals.py 的 list_recent、finish_draft](../../src/homestay_bot/repositories/knowledge_referrals.py)

请把 L9 开放组内的两个选项写全：FIFO 用 `created_at ASC`，最近更新用 `updated_at DESC`，结束组沿用草案的 `created_at DESC, id DESC`。例如同一状态的甲、乙、丙分别于周一、周二、周三创建，周四、周六、周五更新。两种选项应分别得到甲乙丙、乙丙甲；误用创建时间倒序会得到丙乙甲。

### S3（P2）入住提醒建单和转人工是两个独立事件

`ensure_reminder` 建行时状态为 `SCHEDULED`；`mark_manual_followup` 转人工时显式写入 `manual_followup_at`。关注页的提醒还须满足人工跟进状态且没有对应派生任务。因此，“没有任何表记录进入当前状态的时间”和“提醒建单时间就是待办出现时间”均需更正。该转人工字段可空，对历史记录应定义回退口径。[lifecycle_reminders.py 的 ensure_reminder、mark_manual_followup](../../src/homestay_bot/repositories/lifecycle_reminders.py) · [models.py 的 LifecycleReminder](../../src/homestay_bot/domain/models.py) · [admin_operations.py 的 list_attention](../../src/homestay_bot/repositories/admin_operations.py)

建议让 D2 的说明与员工想看的时间一致。若指“等待人工跟进最久”，对可见提醒按 `manual_followup_at`、缺失时回退 `created_at`，卡片取组内最早值；若用户要统一按“原记录最早创建”，可保留第二版算法，但需说明提前排程会影响优先级。验收用两间房的可见提醒：甲周一建、周五转人工，乙周二建、周三转人工。按人工等待应为乙先，按建单应为甲先。两种口径都可用现有字段实现。

### S4（P2）普通员工仍能处理“待检查”任务

D7 的交接理由写作“员工已做完、等管理员验收”。普通执行人可以补清单、上传照片、标记任务完成，并可在证据齐备时确认房间可入住。任务页按执行人身份显示这些入口，服务层核对分派关系和状态迁移。本轮使用普通员工角色访问分派给自己的待检查任务，详情 GET 返回 200，页面同时出现完成、清单和上传照片的控件。[任务详情模板](../../src/homestay_bot/templates/tasks/detail.html) · [task_page_service.py 的 transition](../../src/homestay_bot/services/task_page_service.py) · [business_task_service.py 的 transition](../../src/homestay_bot/services/business_task_service.py) · [test_task_routes.py 的 build_client](../../tests/integration/test_task_routes.py)

建议保持管理员方案，员工侧把选择写成实际工作取舍：若优先收尾，可选“进行中 → 待检查 → 已分派”；若优先开始新任务，可保留“进行中 → 已分派 → 待检查”。只调整列表顺序，沿用实际操作权限。

## 对交接问题的答复

| 问题 | 二审意见 |
|---|---|
| D5 是否需要失败超时提级 | 支持风险优先于同组内的失败类别。持续有更高风险记录时，普通失败确实可能长期靠后；目前没有可据以选定小时数的服务时限或积压实测。维持本轮范围，在 D5 说明这个取舍即可。投递失败自动重试期间操作受限的边界已写清。[complaint_admin_service.py 的 _delivery_in_flight、_actions](../../src/homestay_bot/services/complaint_admin_service.py) |
| D6 未知风险与高同档 | 可作为业务推荐，继续显示“待核实”。覆盖同一可操作组中已知严重优先、未知与高同档且按下一排序键决胜的样例。现有展示仅将未知值标作待核实，未赋予它具体严重等级。[web.py 的 complaint_risk_zh](../../src/homestay_bot/web.py) |
| D2 客诉等待起点 | 若要先处理最早建单的客诉，支持同组按 `ComplaintReview.created_at ASC`；员工修改草稿或退回时继续保留原顺位。若用户重视最近经手的单，则用 `updated_at DESC`。S2、S3 分别说明其余队列的时间语义。[models.py 的 ComplaintReview](../../src/homestay_bot/domain/models.py) |
| R2 四层透传 | 显式区分入口有实际收益。主列表的纯关键词和合并搜索都能传相同字符串，靠查询参数类型或条数猜入口会破坏已有调用契约。保留一个默认旧序的仅关键字参数即可，无需复制仓储查询。实现清单请补两个 Protocol 和使用旧签名的测试替身，并按既定计划验证超过 50 个匹配对象时两入口的可见集合。[customer_index、_render_customer_detail、CustomerAdminServicePort](../../src/homestay_bot/routes/customers.py) · [CustomerAdminRepositoryPort、CustomerAdminService.list_customers](../../src/homestay_bot/services/customer_admin_service.py) · [SessionCustomerAdminService.list_customers](../../src/homestay_bot/application.py) |
| D7 的同日次序 | 员工侧按 S4 更正裁决理由；管理员与员工的样例均使用同服务日期，以真正触发第二排序键。 |

## 验收与结论边界

- **R4、R5 可按现有修订实施。** 客户来信按 GUEST、全部会话、排除已清空消息；D1 推荐与待处理筛选对齐。L1 的 PostgreSQL 执行计划仍属于实施验收。枚举采用带类型的列比较，配合反序样例；保留 PostgreSQL 专项。[客户仓储的 list_customers、customer_messages](../../src/homestay_bot/repositories/customers.py) · [资料核实仓储的 list_recent](../../src/homestay_bot/repositories/knowledge_referrals.py)
- **测试应跟随最终裁决。** 第 140–142 行的 L2、L10、L3 样例对应推荐选项。若用户选择备选，同步调整预期。对于新增行为验证旧序确实被区分；合并搜索属于兼容性保护，原有路径在改前和改后都应通过。第 11、55 行的数据库排序表述也宜限定为分页列表，房间视图已有服务层排序。[Spec 验证段](../specs/2026-12-02_admin-list-ordering-spec.md) · [admin_operations_service.py 的 _room_items、_room_risk_sort_key](../../src/homestay_bot/services/admin_operations_service.py)
- **验证范围。** 二审交接列出的 15 份文件摘要全部匹配，本地 HEAD、main、origin/main 一致。已核对源码、迁移、测试及 ORM 字段，并用本地路由测试替身验证普通员工详情的控件。本轮未实施排序、执行生产查询、实测 PostgreSQL 性能或验证生产后台。
