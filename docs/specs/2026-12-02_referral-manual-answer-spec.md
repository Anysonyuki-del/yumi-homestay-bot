# 资料核实：管理员自己填写答案入库 Spec

- 状态：v2 定稿。按 Codex 一审（`docs/reviews/2026-12-02_codex-to-claude-referral-manual-answer-spec-review.md`）定向修订；用户 2026-12-02 回复「全按推荐，开始」：D1=A 英文必填、D2 整理中不能手填、D3=1.80.0、D4 手填不要求勾「已核对」。
- 依据：用户 2026-12-02 看到资料核实 #1（状态「没找到答案」，管家回复只有一句「你好」）后的原话：「这个资料整理是什么玩意，我不能自己填写吗 只能点机器人？这也天不方便了」，随后回复「写 Spec」「先送 Codex 审查」。
- 范围：员工后台「资料核实」详情页与其两条入库服务。不改机器人回复、转交判定、草稿模型和知识检索。

## v2 修订摘要

| 审查项 | 处理 | 落点 |
| --- | --- | --- |
| R1 空白必填内容能入库 | 采纳。共用校验在服务边界检查去空白后的分类、中英问答非空；同时修旧草稿入库路径（现状也接受全空白答案） | M3、M6 |
| R2 失败回显把旧输入绑到新代次 | 采纳。区分字段错误、状态或代次已变、已清空三种结果；旧草稿入库路径有同样问题，一并修 | M2、M6 |
| R3 手填与清空两种次序、中途回滚 | 采纳，补 PostgreSQL 两种次序与临时库中途失败回滚 | 验证计划 |
| R4 已入库但知识已删 | 采纳，缺号时显示「关联知识已删除或不可用」 | M4 |
| 手填白名单不能用 `DRAFTABLE_STATUSES` | 采纳，单独常量，排除「已整理」 | M3 |
| 敏感标记、按钮与提示文案、审计内容 | 采纳 | M1、M3 |
| 不勾「已核对」是对 fix2 §2.6(5) 的例外 | 列为 D4 由用户确认 | 第三段 |

## 第一段 · 现状证据

| 事实 | 证据（文件 · 符号） |
| --- | --- |
| 入库表单只在「已整理」状态显示 | `templates/knowledge/referral_detail.html`：`referral-draft` 段落条件 `referral.status == statuses.DRAFTED or (draft and … CONVERTED)`，表单再限定 `DRAFTED` |
| 服务端入库只认模型草稿 | `routes/knowledge.py` · `KnowledgeAdminService.convert_referral`：要求「状态 = 已整理、代次 = 页面代次、草稿四项问答齐全」；原子更新只匹配 `DRAFTED` |
| 待处理、没找到答案、草稿失败下只有「整理草稿」「不入库，关闭（30 天）」 | 同上模板；`routes/knowledge_referrals.py` 只有 `start_draft`、`convert`、`close` 三个写路由 |
| 管家没在会话里文字回答时草稿只能是「没找到答案」 | `KnowledgeAdminService.start_referral_draft`（无可用消息直接记 `NO_ANSWER`）；fix2 Spec §2.6(4) `found_answer=false` 不构造草稿 |
| 已知缺口，不是故障 | `docs/specs/2026-10-08_reply-generalization-b24-fix2-spec.md` 风险段「管家不在会话里文字回复时缺口不会沉淀」；D-G12 原选「在后台核实页填写答案」，因管家（STAFF）登录不了后台作废——管理员能登录，此理由对管理员不成立 |
| 草稿写回只匹配「整理中 + 代次」 | `repositories/knowledge_referrals.py` · `finish_draft` |
| 可整理状态含「已整理」 | `repositories/knowledge_referrals.py` · `DRAFTABLE_STATUSES` = 待处理、已整理、没找到答案、草稿失败 |
| 启用知识必须有英文 | `routes/knowledge.py` · `_validate_active_english` |
| **全空白答案能入库（R1）** | `routes/knowledge_referrals.py` · `convert` 的 `Form(min_length=1)` 接受空格；`routes/knowledge.py` · `_fields` 去首尾空白；`_validate_content` → `services/knowledge_service.py` · `validate_knowledge_content` 只查占位符；`_validate_active_english` 只查英文。旧路径的「草稿齐全」检查的是库存草稿而非提交值，所以管理员把草稿答案改成空格也能入库 |
| **失败回显绑定新代次（R2）** | `routes/knowledge_referrals.py` · `_render_detail` 重读最新记录并把 `submitted` 交模板；模板 `values = submitted` 优先回填，隐藏字段 `generation` 却取最新 `referral.generation`。甲提交第 1 代时乙已整理出第 2 代，甲的旧内容会出现在第 2 代表单里并带上第 2 代代次 |
| 清空会改动已入库记录 | `repositories/knowledge_referrals.py` · `clear_for_conversations`：相关转交全部改「已清空」、代次加一、清正文，保留 `knowledge_entry_id` |
| 已入库可以没有知识编号 | `domain/models.py` · `KnowledgeReferral.knowledge_entry_id` 可空、`ON DELETE SET NULL`；`tests/integration/test_knowledge_referrals.py` · `test_convert_creates_enabled_knowledge_and_ends_only_this_referral` 允许删知识后仍为已入库 |
| 关闭写抑制，入库不写 | `close_referral` 调 `suppress`；`convert_referral` 不调 |

## 第二段 · 功能点

**M1 详情页加「自己填写答案」**（`templates/knowledge/referral_detail.html`）
- 只在「待处理」「没找到答案」「草稿失败」显示（「整理中」见 D2；「已整理」编辑现有草稿表单，不另给手填入口）。
- 可展开区块：「没找到答案」「草稿失败」默认展开，「待处理」默认收起。
- 字段：适用范围（仅此房间 / 全店，必选，无默认）、房间、分类、中文问题、中文答案、英文问题、英文答案、关键词、生效日期、有效至。预填：中文问题取标准问题（为空则留空，不取原问），分类取转交分类，房间取转交房源；答案留空。转交带敏感标记（`sensitive`）时，区块顶部提示「原问含敏感信息，只填经核实、可给其他客人复用的事实」。
- 区块说明与按钮：说明「提交后知识立即启用，所选范围内的客人提问时机器人会用它回答」；按钮「确认并启用知识」。按 D4 是否保留「已核对」勾选。
- 两张表单共用一个模板宏，避免字段漂移；现有草稿入库表单的字段与预填不变。

**M2 新写路由与失败回显**（`routes/knowledge_referrals.py`）
- `POST /employee/knowledge-referrals/{id}/manual`：仅管理员，消费 CSRF，带页面代次 `generation`，字段同 `convert`（按 D4 决定是否有 `reviewed`）。成功提示「已启用，可在所选范围及有效期内用于回答。」，303 回详情页；不存在 404。
- 失败分三种（R2，新旧两条入库路径统一）：
  1. **字段错误**（记录仍是同一状态、同一代次）：422，原地展开原表单、保留提交内容、换发 CSRF、聚焦错误提示。
  2. **状态或代次已变**（被重新整理、已整理出新草稿、已关闭、已入库）：409，按最新记录渲染，提示「这条资料核实已被更新，请核对最新内容后再提交」；**丢弃提交内容**，不回填进任何表单，已关闭 / 已入库显示当前去向。
  3. **已清空**：409，按最新清空页渲染，丢弃提交内容，不回显任何正文。
- 实现：服务层对 2、3 抛 `KnowledgeFormError` 的子类 `ReferralChangedError`（携带 409），路由捕获后调用 `_render_detail` 时不传 `submitted`；字段错误仍走现有 422 + `submitted`。

**M3 新服务方法**（`routes/knowledge.py` · `KnowledgeAdminService.convert_referral_manually`；端口 `KnowledgeAdminServicePort`；`application.py` 会话门面同名透传）
- 手填白名单为新常量 `MANUAL_ANSWER_STATUSES` = 待处理、没找到答案、草稿失败（**不复用 `DRAFTABLE_STATUSES`**，那里含「已整理」，复用会绕过草稿审核）。
- 一个事务：锁记录 → 状态 ∈ 白名单且代次 = 页面代次，否则 `ReferralChangedError` → 共用字段校验（M6）→ `UPDATE … WHERE 状态 ∈ 白名单 AND 代次 = 页面代次` 原子取资格（SQLite 无行锁也成立），状态改「已入库」并清空 `draft` 与 `source_message_ids`；影响行数不为 1 时 `ReferralChangedError` → 建启用知识 → 回写知识编号 → 审计 `knowledge_referral.convert_manual`（操作人、转交编号、知识编号；不含答案和原文）→ 提交。中途任何失败整体回滚。
- 清空草稿与冻结来源的影响：会话原消息不动；审计仍能说明哪位管理员发布了哪条知识；此前模型尝试引用了哪些消息的明细不再保留（手填入库不以它们为依据）。

**M4 已入库页显示去向**（`referral_detail.html`）
- 「已入库」且 `knowledge_entry_id` 存在：显示「已入库为知识 #N」并链接知识详情。编号为空（知识已删）：显示「关联知识已删除或不可用」，保持已入库终态。草稿入库与手填入库都适用。

**M5 不变的部分**
- 「整理草稿」「关闭（30 天）」不变；入库不写抑制。列表、排序、计数、转交生成、卡片通知、草稿模型、知识检索都不改。无迁移，无新依赖，无真实外部调用，不触及 `REPLY_PATHS`。

**M6 两条入库路径共用校验**（`routes/knowledge.py` 私有函数，`convert_referral` 与 `convert_referral_manually` 都调用）
- 去首尾空白后分类、中文问题、中文答案必须非空（R1）；英文由 `_validate_active_english` 负责（D1=A 时启用即必填）。
- 凭据与隐私检测覆盖分类、中英问答与每个关键词；占位符拦截；范围校验。规则只写这一处。
- **旧路径受影响**：草稿入库时管理员把答案改成全空白，现在会被拒（422，保留输入）；旧路径的状态 / 代次失败改为 M2 第 2、3 种回显。这两点是修现有缺陷，不改变正常入库。

**验证计划**
- 集成测试（`tests/integration/test_knowledge_referrals.py`，真实服务 + 临时 SQLite）：
  - 待处理、没找到答案、草稿失败各一条成功：生成启用知识、字段一致、转交「已入库」带知识编号、草稿与冻结来源清空、会话原消息保留、审计含操作人 / 转交编号 / 知识编号且无正文；
  - 「已整理」调手填接口被拒（`ReferralChangedError`），无知识；
  - 拒绝：代次过期、已关闭、已清空、已入库重复提交、（按 D2）整理中；均无新增知识、无成功审计；
  - 空白：其他字段合法、中文答案全空白 → 422，记录仍可手填，无知识、无成功审计；旧草稿入库路径同一用例也被拒；
  - 敏感：「可复用的干净答案」在带敏感标记的转交上成功；提交内容含验证码 / 链接（含关键词）被拒；
  - 手填入库后 `finish_draft` 迟到写回返回 False；
  - 中途失败：临时库在取得资格后、写成功审计前注入异常 → 状态、知识、审计一并回滚，之后可重新提交成功；
  - 现有 `convert_referral` 用例不改、照常通过。
- 路由与页面（`tests/browser/test_knowledge_referrals_page.py`，真实服务）：
  - 「没找到答案」页有展开的手填表单，提交成功跳回并显示「已入库为知识 #N」；知识删除后显示「关联知识已删除或不可用」；草稿入库同样显示去向；
  - 字段错误：422，保留输入、换发 CSRF；
  - 两个页面提交（R2）：甲开第 1 代手填页，乙点整理草稿（第 2 代）→ 甲提交：409，响应里没有甲的旧答案，第 2 代表单不带甲的内容，数据库无知识；甲提交时记录已被清空：409，响应无旧正文；
  - 非管理员访问手填路由被拒。
- PostgreSQL（`tests/integration/test_referral_postgresql.py`，独立事务控制先后）：
  - 手填与「整理草稿」并发，只有一方成功、无孤立知识；
  - 先清空、后旧代次手填：手填被拒，保持已清空，零新增知识、零手填成功审计；
  - 先手填、后清空：最终已清空、正文与冻结来源清除，已建的一条知识保留，关联编号与手填审计可追溯。
- 判别性：成功与 R1、R2 用例在改动前代码上应失败。
- `application.py` 有改动 → 提交前本地全量一次；PostgreSQL 专项在隔离实例上跑。不跑真实模型门禁，不做测试号收发验收（不涉及客人消息与回复内容）。

## 第三段 · 风险与决策

**风险与已知上限**
- 手写内容没有管家原话作依据，正确性完全由管理员负责；页面已写明提交即启用。
- 入库后机器人能否命中仍取决于检索与适用范围、有效期，不保证下次必答。
- 入库前已转出的同题转交需各自关闭，本次不处理。
- 知识「新建 / 编辑」页同样只靠表单 `min_length` 防空，全空白内容也能保存（同一根因，不在本次范围），作为后续单独修。
- D1=A 下英文仍是门槛。

**待你决定**

- **D1 英文怎么办**
  - 推荐 A：英文必填，与现有入库和「启用知识必须有英文」一致，入库即启用。无迁移、不调模型。
  - 备选 B：可只填中文，知识存停用草稿、转交记为已入库。补英文前机器人不用这条，别的会话再问还会产生新的资料核实，容易重复入库；选 B 要同步改成功提示、启用状态和验收。
  - 备选 C：只写中文，让模型整理成中英草稿再核对入库。要调真实模型、改草稿入口，另起 Spec。
- **D2「整理中」能否手填**
  - 推荐：不能，页面照旧提示稍后刷新；整理结束后任一结果都能手填或改草稿。
  - 备选：能。需另行约定同代次内「模型先写成已整理」与「手填先提交」两种结果。
- **D3 版本号**
  - 推荐：1.80.0（新增管理员操作入口）。
  - 备选：1.79.4。
- **D4 手填是否要勾「已核对」**（fix2 §2.6(5) 对模型草稿要求勾选并由服务端校验）
  - 推荐：手填不要求勾选，作为该规则对「管理员亲手填写」的例外；用「确认并启用知识」按钮和提交即启用的说明代替。草稿入库仍须勾选。
  - 备选：手填也要勾选，与草稿入库一致，多一步操作。
