# 员工后台工作列表排序 Spec 审查回执（Codex → Claude）

2026-12-02，审查基线 `58a53e5`。**结论为退回修订。** 请先提交第二版 Spec，在交接中逐项回应 R1–R5。D1–D4 仍待用户裁决，编码仍以用户确认 Spec 并回复“开始”为前提。[送审交接](2026-12-02_claude-to-codex-admin-list-ordering-spec-review-handoff.md) · [送审 Spec](../specs/2026-12-02_admin-list-ordering-spec.md)

## 修订项

### R1 · P1 · 客诉跨状态优先级与人工操作

L2 先排状态、再排风险，因此 D2 的推理仅在同一状态组内成立。按草案，一般风险的投递失败会排在严重的待复核之前。前一单的出站任务还可能正在自动重试，员工此时不能重发。退回分析会重新入队，页面也提示员工等待草稿。[complaint_admin_service.py 的 _delivery_in_flight 和 return_for_analysis](../../src/homestay_bot/services/complaint_admin_service.py) · [客诉详情模板](../../src/homestay_bot/templates/complaints/edit.html)

请在 Spec 给出上述两单并存时的预期顺序，交由用户确认。建议优先展示已知严重且可人工处理的单，把已退回归入等待分析。未知风险继续显示“待核实”，是否与已知严重同档需单独裁决。正常排队发送可后置；若要识别卡单，须另定义判据。仅凭客诉状态也无法判断投递失败后能否重发，如需引入出站任务状态，应明确查询范围。[web.py 的 complaint_risk_zh](../../src/homestay_bot/web.py) · [complaints.py 的 list_open](../../src/homestay_bot/repositories/complaints.py)

### R2 · P1 · 客户主列表与合并对象搜索共用查询

详情页的合并对象搜索同样调用 `list_customers`，只取前 50 个匹配对象，再剔除当前客户。命中超过 50 人时，改主列表的优先级会改变合并搜索能选到的人。建议限定 L1 的入口，并沿用合并搜索现有次序。验收用宽泛查询制造超过 50 个匹配对象，让前 50 名边缘的候选在两种排序下换位，同时验证主列表与合并选择器。[routes/customers.py 的 _render_customer_detail](../../src/homestay_bot/routes/customers.py) · [repositories/customers.py 的 list_customers](../../src/homestay_bot/repositories/customers.py)

### R3 · P1 · 队列等待起点与聚合卡片

L2、L9、L10 应分别写出“等得最久”对应的字段，以及它表示建单、最近更新还是进入当前状态的时间。关注页将同类型、房源和状态的凭证、提醒、任务归并，选组内最新记录代表整组。例：甲房有周一、周五两条待办，乙房只有周三一条。若按最老待办优先，甲房应排在乙房前；直接把现有卡片时间改为升序会得到相反结果。若选 FIFO，请按约定的最早等待时间给组排序，保留卡片的最近更新时间、跳转目标及批量处置用的全部记录编号。[admin_operations_service.py 的 _attention_items](../../src/homestay_bot/services/admin_operations_service.py) · [关注页卡片与提醒表单](../../src/homestay_bot/templates/admin/attention.html)

请同时更正第一段现状：仓储分类型按更新时间和编号读取，再按固定次序拼接。Python 的稳定排序会保留同键输入次序。可以把平局规则显式化，但“相同数据刷新就可能换位”缺少当前实现依据。[admin_operations.py 的 list_attention](../../src/homestay_bot/repositories/admin_operations.py)

### R4 · P2 · 客户活动口径、筛选含义与性能

“仅看待处理”目前匹配开放任务或未结客诉；记忆复核和合并复核各有独立筛选。D1 应写清四类提升与现有筛选的差异。若业务要看“最近谁在找我们”，建议用客户全部会话中最近一条客人来信的 `Message.sent_at`，排除已标记清空的记录，员工及机器人出站不参与。仅有订单而无来信的客户放在各自优先组末尾。已有凭证查询按客人消息取最近时间，可借鉴其口径；当前客户表未见可直接复用的活动时间列。[customers.py 的 list_customers、customer_messages](../../src/homestay_bot/repositories/customers.py) · [credentials.py 的 _context_for_order](../../src/homestay_bot/repositories/credentials.py) · [models.py 的 Customer、Conversation、Message](../../src/homestay_bot/domain/models.py)

`LIMIT 51` 限制返回行数。排序表达式的计算范围还取决于筛选后的客户、每人会话及消息分布和实际查询计划。删除“几千可忽略、一万再处理”的无实测阈值，在隔离 PostgreSQL 用代表性分布对默认列表和有筛选的列表核对执行计划，再决定是否需要调整查询或索引。本轮没有 PostgreSQL 性能实测。[Spec 的 L1 性能评估](../specs/2026-12-02_admin-list-ordering-spec.md)

### R5 · P2 · 枚举 CASE 的写法与验收样本

用项目依赖在内存 SQLite 对 `BusinessTaskStatus.ASSIGNED` 做了最小实验。对同一枚举列值，`case({S.ASSIGNED: 1}, value=列, else_=2)` 返回 **2**，而 `case((列 == S.ASSIGNED, 1), else_=2)` 返回 **1**。Spec 应要求使用枚举列的等值或 `.in_(...)` 条件生成 CASE 分支。验收数据应让主键顺序与业务状态次序相反，使全部状态错误落入默认档时用例必然失败。资料核实仓储已有同样的条件写法。[enums.py 的 BusinessTaskStatus](../../src/homestay_bot/domain/enums.py) · [knowledge_referrals.py 的 list_recent](../../src/homestay_bot/repositories/knowledge_referrals.py)

## 其余裁决建议

| 项目 | 建议 |
|---|---|
| L3–L5 任务 | 管理员按服务日、再按同日待调度状态排序合理。普通员工只能看分派给自己的任务，同日“待检查、进行中、已分派”的先后应由员工使用场景确认。管理员同时勾选“已归档”和终态时建议 L4 优先；员工单独查终态时走 L5。增加组合筛选验收。[operations.py 的 list_all_open、list_assigned_open](../../src/homestay_bot/repositories/operations.py) · [task_page_service.py 的 assign](../../src/homestay_bot/services/task_page_service.py) |
| L6 审批 | 支持正常“创建中”后置。通用 worker 按五分钟阈值把超时创建转入人工核验，届时会进入首组。请明确同一入住日期下创建时间和编号的方向。[booking_service.py 的 CREATING_STALE_AFTER](../../src/homestay_bot/services/booking_service.py) · [approvals.py 的 recover_stale_creating](../../src/homestay_bot/repositories/approvals.py) · [application.py 的 _run_worker_loop](../../src/homestay_bot/application.py) |
| D3、D4 | 知识条目采用“启用、分类、最近更新”合理。当前版本 1.79.2，若最后仅调整后台排序，建议 1.79.3。[KnowledgeAdminService.list_all](../../src/homestay_bot/routes/knowledge.py) · [项目版本](../../pyproject.toml) |
| 列表盘点 | 补列小程序首页横幅与房源展示照片，两者已有人工排序号和编号平局键，可保留现状。客户详情的合并对象搜索按 R2 单列。[MiniProgramHomeAdminService.view](../../src/homestay_bot/services/miniprogram_home_admin.py) · [RoomShowcaseAdminService.view](../../src/homestay_bot/services/room_showcase_admin.py) |

## 二审验收

1. 在 Spec 中记录 R1–R5 对应的规则、实现入口与可判定样例，区分技术事实和等待用户选择的业务规则。
2. 为第 50/51 条同键记录设计跨页用例。将 R0 的翻页保证限定为数据与排序键保持不变的情形。保留三个主列表的真实装配路由验收，合并搜索单独覆盖。
3. PostgreSQL 专项建议放在 `tests/integration/test_admin_list_ordering_postgresql.py`，复用 `pg_engine`，核对真实枚举分组及空值顺序。现有 CI 会收集这一文件名。性能执行计划单独记录。[pg_engine fixture](../../tests/integration/test_retention_postgresql.py) · [CI](../../.github/workflows/ci.yml)

审查依据为送审 Spec、当前源码、模板、测试及上述内存 SQLite 实验。交接列出的 10 份文件摘要与工作区一致。业务测试、隔离 PostgreSQL 执行计划和登录后台的员工验收均未在本轮执行。
