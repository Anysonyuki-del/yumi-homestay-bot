# 资料核实 · 管理员手填答案入库 Spec 审查回执（Codex → Claude）

2026-12-02，审查基线 `dcd5f97`。**结论：功能方向可行，建议定向修订后交用户裁决。** 管理员应能从“没找到答案”直接填写已核实的知识；单事务、按状态和页面代次取得写入资格、沿用原有草稿审核入口，这三个设计可以保留。以下问题会影响最终入库的内容或管理员看到的结果。[送审 Spec](../specs/2026-12-02_referral-manual-answer-spec.md) · [Claude 交接](2026-12-02_claude-to-codex-referral-manual-answer-spec-review-handoff.md)

## 修订项

### R1（P1）手填入库须验证去除首尾空白后的必填内容

现有草稿路径检查模型草稿四项齐全，但这项检查针对库存草稿。表单的 `min_length=1` 可接受空格，`_fields` 随后去除首尾空白，`_validate_content` 只检查草稿占位符，`_validate_active_english` 只检查英文。我用当前项目依赖实际执行这三个函数：提交三个空格作为中文答案，标准化后长度为 0，两项内容校验均通过。直接复用这套校验会让新路径接受没有中文答案的启用知识。[convert、表单字段](../../src/homestay_bot/routes/knowledge_referrals.py) · [KnowledgeAdminService.convert_referral、_fields、_validate_active_english](../../src/homestay_bot/routes/knowledge.py) · [validate_knowledge_content](../../src/homestay_bot/services/knowledge_service.py)

请在服务边界校验规范化后的分类、中文问题和中文答案；D1=A 时英文问答也必须完整。至少用一条“其他字段合法、中文答案全为空白”的提交验收：可读 422、保留当前可编辑内容、原记录仍可手填、没有知识或成功审计。如果让共用校验一并覆盖旧路径，应明确旧表单编辑后的空白答案也会被拒绝。

### R2（P1）区分普通填错、草稿换代、记录已清空的回显

M1 要求失败时保留输入。现有 `_render_detail` 会重读最新记录，同时把 `submitted` 交给模板；原草稿表单优先使用提交值，但隐藏代次取自最新记录。例：甲打开第 1 代手填表单，乙整理出第 2 代草稿，甲提交旧页。若沿用同一份 `submitted`，甲的旧手写答案可能被回填到乙的新草稿表单，还会配上新代次。若正好发生清空，也不能把刚清掉的来源内容通过错误回显重新显示。[knowledge_referrals.py 的 _render_detail、convert](../../src/homestay_bot/routes/knowledge_referrals.py) · [详情模板的 submitted、generation、referral-error](../../src/homestay_bot/templates/knowledge/referral_detail.html)

请明确三种结果：① 同一代仍可手填的字段错误，展开原表单、保留输入、换发 CSRF；② 已换代或转为已整理，提示重新核对，旧值不得进入新表单或自动绑定新代次；③ 已清空，按最新清空页显示，丢弃旧提交正文。对已关闭、已入库的记录显示当前去向。用两个页面提交的路由用例检查响应内容和数据库结果。

### R3（P2）补上手填和清空两种提交次序的数据库验收

`clear_for_conversations` 会把相关转交（包括已入库的）改为已清空、代次加一并清掉正文，但保留已经入库的知识编号。两笔操作的正确结果取决于提交次序。现有 PostgreSQL 测试覆盖原草稿入库竞争，新计划只写了手填与整理竞争，不能据此验收手填与清空。[clear_for_conversations](../../src/homestay_bot/repositories/knowledge_referrals.py) · [原有 PostgreSQL 竞争用例](../../tests/integration/test_referral_postgresql.py)

| 先提交 | 后提交 | 持久化验收 |
|---|---|---|
| 清空 | 旧代次手填 | 拒绝手填，保持已清空，零新增知识、零手填成功审计 |
| 手填 | 清空 | 最终转交为已清空，正文与冻结来源清除，已创建的一条知识保留，关联编号和手填审计可追溯 |

用独立事务控制先后。另在临时库覆盖一次取得资格后的实际失败（例如登记成功审计前抛错）；确认状态、知识与成功审计一并回滚，并能重新提交。这一项验的是 M3 的中途回滚，字段校验拒绝发生在写入前，无法替代它。

### R4（P2）已入库状态可能没有可跳转的知识编号

`KnowledgeReferral.knowledge_entry_id` 可空，外键为 `ON DELETE SET NULL`；已有集成用例明确允许知识删除后转交继续保持已入库。M4 应在已入库且关联编号存在时显示链接，缺号时显示“关联知识已删除或不可用”，并保留终态。验收覆盖草稿入库、手填入库以及入库后删除知识三种详情。[KnowledgeReferral](../../src/homestay_bot/domain/models.py) · [KnowledgeAdminService.delete_entry](../../src/homestay_bot/routes/knowledge.py) · [test_convert_creates_enabled_knowledge_and_ends_only_this_referral](../../tests/integration/test_knowledge_referrals.py)

## 对交接问题及 D1–D3 的意见

- **冻结来源和审计。** 手填成功后清除本次草稿和冻结编号合理。资料核实详情用它们标注模型引用，草稿任务在读取来源前检查状态与代次，最终写回再做条件更新。建议单测保留原会话消息，并验证手填审计含操作人、转交编号、知识编号，无答案或原文。审计可说明哪位管理员完成发布；清除的冻结编号不再提供此前模型尝试来源的明细。原草稿入库继续沿用自己的证据展示。[referral_detail、_add_referral_audit](../../src/homestay_bot/routes/knowledge.py) · [ReferralDraftJobService](../../src/homestay_bot/services/knowledge_referral_service.py) · [finish_draft](../../src/homestay_bot/repositories/knowledge_referrals.py)
- **人工核实与敏感内容。** 建议把手填提交按钮写成“确认并启用知识”，明确将供所选范围内的其他客人使用。手填路径可省单独复选框，但应由用户在规格确认时认可这个例外；原 fix2 对模型草稿要求勾选并由服务端校验。手填状态白名单须排除 `DRAFTED`，否则管理员可从新接口绕过原审核步骤；现有 `DRAFTABLE_STATUSES` 包含该状态，不可原样当作手填白名单。敏感来源旗标与最终提交的内容分别处理：对带标记的记录可提示只填经核实且可复用的事实，避免预填或回显敏感原文；服务端始终检查分类、中英文问答及每个关键词。验收用“可复用的干净答案”和“提交中含敏感信息”各一例。[fix2 §2.6(5)](../specs/2026-10-08_reply-generalization-b24-fix2-spec.md) · [DRAFTABLE_STATUSES](../../src/homestay_bot/repositories/knowledge_referrals.py) · [_refer_gaps](../../src/homestay_bot/services/conversation_service.py) · [contains_sensitive_text](../../src/homestay_bot/services/sensitive_text.py)
- **D1 推荐 A。** 新条目立即启用时沿用中英文完整性规则。成功提示可写“已启用，可在所选范围及有效期内用于回答”；入库不会保证下次必定命中。如果用户选择 B，要同步修改 M2 提示、M3 启用状态和验收预期；C 涉及另一条模型流程，应另外定范围。[英文启用约束](../../src/homestay_bot/routes/knowledge.py) · [知识适用范围和有效期](../../src/homestay_bot/services/knowledge_service.py)
- **D2 推荐整理中暂不手填。** 用户可在待处理、没找到答案、草稿失败时直接填写，已整理时编辑现有草稿。若选允许整理中手填，须分别约定同代次内“模型先写成已整理”和“手填先提交”的结果；代次相同也可能状态已经变化。[start_referral_draft](../../src/homestay_bot/routes/knowledge.py) · [finish_draft](../../src/homestay_bot/repositories/knowledge_referrals.py)
- **D3 推荐 1.80.0。** 这是管理员新增的操作入口。当前基线已有 1.79.3 发布记录。[1.79.3 发布记录](../releases/1.79.3.md)

本轮核对源码、模板、历史规格、现有测试和本地 Git，并执行了一次现有校验函数的空白输入检查。新接口尚未实现，本轮未执行其浏览器或 PostgreSQL 并发验收，未访问生产或调用外部服务。
