# 2026-12-12 运营审查修复 Spec 与验收计划（基于 f860425）

范围取自本轮审查的 20 项证据、修复建议与用户「开始修复」。仅做源码与离线验证，不触及线上服务、真实消息或迁移。以下路径相对 src/homestay_bot，编号对应审查单。

- [x] A. 4–6、8、19：services/booking_service.py 的 _is_property_available 与 _reconcile_or_mark_review 核对房号、逐夜唯一性、订单有效性、精确金额。integrations/hostex_client.py 的 list_reservations 异常结构不作空表，list_reference_prices 复用同轮房源。integrations/deepseek_client.py 的 _reference_prices 保留未知。用异常信封、冲突日期、撤单、错房、缺房态验证。
- [x] B. 2、3、9：services/lifecycle_reminders.py 的 schedule_for_order/deliver 与 repositories/lifecycle_reminders.py 复查状态及武汉日期，耗时准备后重读，结果条件更新。repositories/jobs.py 在普通失败和超时恢复两条路径统一转人工，不重发未知结果。验证跨日、改期、取消与重试耗尽。
- [x] C. 16–18：routes/knowledge.py 的 _validate_content/list_referrals 统一中文必填、批量读取回复计数，services/knowledge_service.py 及 integrations/deepseek_client.py 的 _load_turn_knowledge 在同轮复用基础数据。验证纯空格、分页、48 小时窗口与多问范围隔离。
- [x] D. 1、7、13–15、19、20：repositories/operations.py 的 create_turnover 只恢复无执行痕迹且订单变化导致的自动失效任务。services/hostex_sync.py 的 reconcile/handle_event 拒绝错误身份和一单多住宿覆盖，先读外部再写，冲突不迁移、不猜测。application.py 区分心跳，services/admin_operations_service.py 的 _merge_consecutive_stays 排除占位名。routes/admin.py 的 admin_dashboard 只在总览读取关注记录，房间投影跳过重复查询。验证改期往返、多住宿、单笔事件、匿名换客与查询次数。
- [x] E. 10–12：repositories/complaints.py 与 application.py 处理分析终态、按轮次通知，services/customer_tag_sync.py 及 repositories/customers.py 按客户最新意图同步。验证分析耗尽、退回重做、标签增删与旧重试交错。
- [x] F. 离线全量 4101 通过，16 跳过（15 真实外部契约、1 本机缺 Compose），1 个 Starlette 弃用提示。临时 PostgreSQL 16 升至 0038 并额外通过 7 个新增场景，Ruff、mypy、差异检查通过。单独复测客诉两轮产生两张复核卡，SQLite 对账期间房源查询台账可写。AOCI 终态 aligned，23 个源码条目已更新、23 个测试文件已复核。
- 发布前需获授权后运行全量真实模型回复门禁，外部收件和生产行为尚未验收。多住宿暂保留原记录并报告冲突，未迁移表结构。

## 2026-12-12 第五批复审返修 Spec（用户「修」）

复审复现五个组合场景，原 A/B/D 的单路径验收不能覆盖下列情况。沿用原范围，不迁移、不变更提醒时点与状态词表，不做线上写入。

- [x] 02/09：repositories/lifecycle_reminders.py 的 ensure_reminder、mark_platform_accepted 和 services/lifecycle_reminders.py 的 _manual、schedule_for_order。撤销不被迟到结果打开，同日恢复保留受理凭据，结果未知、作业中断清空载荷则转人工，仅安全的旧计划可重新排队。验证取消与发送交错、再次同步和中断恢复。
- [x] 06：integrations/hostex_client.py 的 list_reservations 按住宿身份核对分页与已声明总数，重复或前页提示遗漏时阻断审批回退。验证真实客户端模拟响应及审批状态。
- [x] 07/01：services/hostex_sync.py 的 reconcile、handle_event 和 repositories/operations.py 的订单同步路径。冲突保留订单、撤销相关待发提醒，身份明确后再按正常计划调度。整批先复核失效再建周转，验证同房同日换单的两种次序、回调和批次冲突。
- [x] 修复前定向复现 12 失败、3 对照通过。修复后相关 18 个测试文件 354 通过；临时 PostgreSQL 16 迁移到 0038 后复查 12 个业务场景及 2 个真实锁等待的提交/回滚场景，均通过。Ruff、mypy、差异检查通过。原复现流程复测，无重复请求、无空载荷重排。无真实外调，未提交或发布；原四批审查包与全量数字仅对应返修前快照。

# 资料核实·管理员手填答案（2026-12-02，基于 dcd5f97 / 1.79.3）

依据 `docs/specs/2026-12-02_referral-manual-answer-spec.md` v2（Codex 一审定向修订）。用户 2026-12-02「全按推荐，开始」：D1 英文必填、D2 整理中不能手填、D3 版本 1.80.0、D4 手填不要求勾「已核对」。提交、推送、部署另行授权。

- [x] 服务层：`convert_referral_manually`、共用 `_validate_referral_submission`（去空白必填）、`ReferralChangedError`、`MANUAL_ANSWER_STATUSES`
- [x] 路由与页面：`POST /{id}/manual`、失败三分回显（两条路径）、共用表单宏、入库去向
- [x] 判别性测试（SQLite 19 + 页面 7 + PostgreSQL 4，改前全部失败）+ 全量
- [x] 1.80.0 版本号、`CHANGELOG.md`、`docs/releases/1.80.0.md`
- [x] 2026-12-02 用户授权后已提交 `310cf20`、打标 `v1.80.0`、推送并部署（`DEPLOY_OK`，独立核对见发布记录）
- [ ] 用户登录后台在「没找到答案」的资料核实上手填一次

# 员工后台工作列表排序（2026-12-02，基于 58a53e5 / 1.79.2）

依据 `docs/specs/2026-12-02_admin-list-ordering-spec.md` 定稿（Codex 三审通过）。用户 2026-12-02「全按推荐，开始」：D1–D7 全取推荐。提交、推送、部署另行授权。

- [x] 客户主列表（L1，主列表入口透传排序开关，合并搜索保持旧序）与客户详情页签（L12–L15）
- [x] 客诉（L2）与待我关注（L10，投影补风险与等待起点）
- [x] 任务（L3–L5）、审批（L6）、知识条目与候选（L7、L8）、资料核实（L9）、房源（L11）
- [x] 判别性测试（反序样本、双入口同序、跨页、合并搜索兼容）+ 相关测试 + 全量
- [x] PostgreSQL 专项 `tests/integration/test_admin_list_ordering_postgresql.py` 与 L1 执行计划
- [x] 1.79.3 版本号、`CHANGELOG.md`、`docs/releases/1.79.3.md`、AOCI 收尾
- [x] 2026-12-02 用户授权后已提交 `6b90d47`、打标 `v1.79.3`、推送并部署（`DEPLOY_OK`，独立核对见发布记录）
- [ ] 用户登录后台确认各列表不再混乱

# 前端光学视觉重设计（2026-11-28，基于 c12ecc1 / 1.77.1）

依据 `docs/specs/2026-11-28_optical-prism-visual-redesign-spec.md` 终版。用户 2026-11-28 指示「如果没问题开始编码」。提交、发版、部署另行授权。

- [x] Web：双态 `meta`、`app.css` 浅/暗光学令牌、两条公式弹簧、日历 `@supports not` 回退、侧栏与凹槽键帽、弹窗与提示入场、减动效补 `::backdrop`
- [x] 小程序：`darkmode` + `theme.json`、6 枚暗色标签图标、`app.wxss` TDesign 暗色基座、16 处 `t-icon` 去写死色
- [x] 测试与 `DESIGN.md` v3.0；相关测试、全量离线、5 项判别力检查、双态截图人工复核
- [x] AOCI 对齐（含 1.77.1 遗留与未入库评审文档）
- [x] 发版准备：1.78.0 版本号、`CHANGELOG.md`、`docs/releases/1.78.0.md`
- [x] 提交、打标签、推送、部署：`8daf96a`（`v1.78.0`），DEPLOY_OK 与独立核对见发布记录
- [ ] 用户另行：微信开发者工具构建 npm、暗色目视检查并上传小程序

# 前端 UI/UX 全面重设计（2026-11-25，基于 b26faa9 / 1.75.0）

采用用户确认的 **A+E 暖调精工 SaaS（Warm Precision Hospitality）** 视觉方向（暖白亚麻画布 `#f5f2ed` + 纯白轻盈侧栏与卡片 `#ffffff` + 唯一 WCAG AA 深陶红动作色 `#c24322` + 中文系统无衬线与等宽数字），保持零构建原生态架构与严格 `EMPLOYEE_CSP`、1.75.0 四项结构守卫全部不变；只做本地实现、视觉自审与离线验收，不提交、不推送、不部署、不上传小程序或打包桌面端。

- [x] 单一统一主题落地（第一轮）：删除 `src/homestay_bot/static/theme.js`、`ui.theme_selector` 宏及双主题切换，重写 `src/homestay_bot/static/app.css` 与 `templates/layouts/admin.html` / `auth.html`（`auth.html` 保持不加载 `admin.js`）
- [x] 页内温和确认弹窗与操作轻提示：`templates/layouts/admin.html` 挂载共享原生 `<dialog data-confirm-dialog>` 与 `[data-toast-region]`，`static/admin.js` 替代原生 `window.confirm` / `window.prompt`，保留所有占位符、危险确认、手输条数校验及无脚本服务端回退
- [x] 微信小程序 A+E 视觉统一：更新 `app.json`、`app.wxss`、6 个页面 `.wxss`、15 处 `<t-icon color>` 与 6 枚 81×81 标签栏 PNG 图标（`#c24322` / `#58524a`），完整保留原生 `<button open-type="contact">`
- [x] 全站深度 UI/UX 页面架构重构（第二轮）：
  - 外壳与图标：`icons.html` 新增 `arrow-right`/`clock`/`check-circle`；`layouts/admin.html` 升级 `224px` 侧栏左指示条与 `52px` 桌面顶栏功能分组面包屑（不重复 `page_title`）+ 药丸账号按钮
  - 工作台与入住安排：`dashboard.html` / `operations.html` 视图页签迁入复合页头，工作台升级独立浮起 KPI 卡片、柔红风险高亮、`.stay-pane` 双子卡与纯 CSS `.readiness-bar` 占比条；房卡新增 `.room-code-pill`、时钟周转胶囊与 `.room-card-footer`
  - 全站列表与工具栏：`tasks/index.html`、`properties/index.html`、`customers/index.html`、`knowledge/index.html`、`approvals/index.html` 统一复合页头计数胶囊、`.list-toolbar`、`.table-action` 按钮化操作与沉降 `.selection-actions` 坞
  - 全站 6 个详情页双栏吸顶工作台：`tasks/detail.html`、`properties/detail.html`、`approvals/detail.html`、`complaints/edit.html`、`knowledge/detail.html`、`customers/detail.html`（含 `.profile-hero` 单字头像横幅）全部落地桌面 `1.55fr / 0.95fr` 吸顶操作区与移动单列自适应
- [x] 两轮自审与视觉修复：第一轮修复 7 项（弹窗 `role="alert"` 冲突、`.skip-link:hover` 对比度、`.panel__header` 折行、`.first-list` 按钮层级、`.cal-m__day` 360px/44px 平衡、`--shadow-overlay` 收紧、`{n}` 标题替换）；第二轮修复 5 项（顶栏不重复 `{{ page_title }}`、房源表保留 `房号 · 房型` 同行契约、`dashboard.html` 保持 `>去处理</a>` 文本契约、清除 `.workbench-first` 顶条 / `.metric-item--risk` 侧条 / `3px` 非刻度圆角 3 项 Impeccable 告警）
- [x] 更新 `DESIGN.md`、`PRODUCT.md`、`.impeccable/surfaces/src-homestay-bot-templates.md` 与前端浏览器/资产测试
- [x] 最终离线验证：覆盖 458 项 pytest（含全部 `tests/browser/`、`test_admin_assets.py` 四条 1.75.0 结构守卫与 9 组路由集成测试；末次微调 `dashboard.html` 后重跑受影响 87 passed）、Node 小程序 25 passed、Ruff 通过、`git diff --check` 通过、`impeccable detect` 对 `app.css` 0 项问题、9 个本地预览页面 Playwright 实图 `status=200` 且零横向溢出
- [x] Claude 复核（2026-11-25）：修正待办任务说明、已入住配色、详情右栏限高、无 showModal 兜底、弹窗单一结构、先处理分隔线 6 项，详见 `docs/releases/1.76.0.md`；用户回复「修完并发版」
- [x] 发版 1.76.0（`e691efd`，`v1.76.0`）、部署 DEPLOY_OK、独立核对与登录后只读核对，见发布记录
- [ ] 用户另行：微信开发者工具构建 npm 并上传小程序
- [x] Gemini 审查 1.76.0（2026-11-25）：P1 老 Safari 缺 `requestSubmit` 导致确认后提交失败并残留放行标记，Claude 本地复现；用户回复「修完并发版」
- [x] 1.76.1 修复：`admin.js::canUseConfirmDialog` 能力判断、同步原生确认放行、`requestSubmit` 后清标记；P3 注释、逾期行边距、右栏 dvh、状态色守卫，见 `docs/releases/1.76.1.md`
- [x] 发版 1.76.1（`e618936`，`v1.76.1`）、部署 DEPLOY_OK、独立核对与登录后只读核对，见发布记录

# 前端审查修复（2026-11-25，1.75.0 候选）

依据 Gemini 前端审查报告 v1（F-01–F-21）与 v2（N-01–N-06）及 Claude 复核更正。用户 2026-11-25 指示「直接做完…包括部署上线，全程不需要我确认」，按此跳过 Spec 分段确认，提交、发版、部署均已授权。

- [x] 模板与样式：F-01、F-02（含秒级时间）、F-03、F-04+N-02（提示条单一所有权）、F-06、F-07、F-15、F-16、F-17、F-18 模板部分、N-01、N-06、F-20
- [x] 结构守卫：模板禁 `.strftime`、勾选标签须带类、全量 CSS 变量声明、子模板不渲染 notice/page_error/flash 且就地 error 须声明接管
- [x] admin.js / theme.js：F-05、F-09、F-10、F-11、F-12、F-18 脚本部分、N-05（只修 0 ms 提交窗口）
- [x] 小程序：F-08 畸形分类参数、F-19 `me/index.js` 卸载作废在途回调
- [x] 服务端：N-03 配置版本状态中文、待配可信 IP 投影与未知探针兜底；F-13 账号页按角色返回、认证布局补 page_error；F-14 按路径收紧 CSP
- [x] Tauri：N-04 路径 B（错误页注释与写死链接收口）、F-21 诊断页 DOM 写入
- [x] 验证：相关单元/集成/浏览器/小程序测试，本地全量（改了全局中间件），Ruff、mypy、diff 检查
- [x] 发版 1.75.0（`3037db6`，`v1.75.0`）、部署 DEPLOY_OK、独立核对与部署记录（登录后页面已补做生产只读核对，见发布记录）

# 消息链投递修复（2026-11-19，1.74.0 候选）

依据 `docs/specs/2026-11-19_message-chain-delivery-fixes-spec.md`（四段已确认，D1–D5 按建议）。用户 2026-11-19 回复「开始」。只做本地实现与离线验证；提交、发版、部署另行授权。

- [x] I5（M8）：段号三种结果，两个通知分支
- [x] I2（M4）：上传后复核过时，复核出错有界重试
- [x] I4（M9）：核查处理器提到模块级，夹具接真实通知
- [x] I3（M5、M6）：名单解析与保存/回滚校验，空名单延后重试，等待中作业中断不被清空
- [x] I1（M1–M3、M7）：回执归属顺序、补匹配作业、摘要去重键、事件校验、保存点与错误码；PostgreSQL 交错与长编号
- [x] 离线全量 3760 项通过、94 项跳过（PostgreSQL 专项与本机缺 Compose）。独立 PostgreSQL 16 专项 87 项通过、无跳过。Ruff、Mypy、差异检查通过；改动不在 `REPLY_PATHS`，无需真实模型门禁。变异核对：颠倒归属顺序、重复回执改版本、明文去重键（PostgreSQL 列宽超限）、移除名单校验与等待恢复，对应用例均失败。
- [x] AOCI 收尾（以本轮 Verify、Check 和 Guide 回执为准）

提交、发版与部署另行授权。

# 审计修复（2026-11-18）

依据 `docs/specs/2026-11-18_audit-repairs-spec.md`。

- [x] 本机启动、WAL 备份与 Alembic 连接串，已验证 WAL 还原、失败中止、编码密码在线升级
- [x] 图片发送中断补偿与 worker 恢复周期，PostgreSQL 两个竞争恢复事务只登记一次核查
- [x] CRM 排除订单状态，已验证 SQLite 与 PostgreSQL 的筛选及页面投影
- [x] Compose 必填密码与既有卷说明，使用独立 Compose CLI 解析未设置、空值和合成密码三种配置
- [x] 离线全量 3725 项通过、84 项跳过，仅剩测试客户端弃用警告。独立 PostgreSQL 16 专项 78 项通过；Ruff、mypy、差异检查通过。临时 Uvicorn 在只提供基础配置时返回登录表单。

索引收尾以本轮 AOCI 的 Verify、Check 和 Guide 回执为准。

# 本地实现完成：小程序质感提升（2026-11-03）

依据：`docs/specs/2026-11-03_miniprogram-texture-spec.md`（T1–T10，D1–D5）。用户 2026-11-03 回复「开始」。分支 `feat/miniprogram-texture`，只改小程序，不动后端；只做本地实现与离线验证。

- [x] T1：客服未开通时退回拨打门店电话（`utils/service-chat.js`）
- [x] T2/T3/T4：首页满宽 4:3 大图卡片、品牌开头与导航栏店名、紧凑空状态、五档字号变量
- [x] T5：服务页两列分类卡片（`utils/format.js::serviceCards`）
- [x] T6/T7/T8：我的页问候头部与订单入口后置；详情页无照片占位；按压与封面淡入
- [x] T9：分类问答宋体标题；三枚选中态标签图标改为实心
- [x] 验证：Node 39 项通过；新增测试 11 处变异全部抓到；WXML、JS、JSON 语法自查通过；后端未改，不跑后端测试
- [ ] 待用户：开发者工具「构建 npm」后按 Spec 核对清单预览；授权后提交、版本 1.73.1 与发布记录

# 本地实现完成：小程序三标签改版（首页 · 服务 · 我的）第一期（2026-11-03）

依据：`docs/specs/2026-11-03_miniprogram-three-tabs-spec.md`（第一期 F1–F6，D1–D5）。用户 2026-11-03 回复「开始」。分支 `feat/miniprogram-warm-ui`（在暖色改版基础上继续），只做本地实现与离线验证。

- [x] F4 后端：`MiniProgramStoreProfile`、`MiniProgramBanner` 两张表与迁移 `0038_miniprogram_home`；`services/miniprogram_home_admin.py`；后台「小程序首页」页面（`routes/miniprogram_admin.py`、`templates/admin/miniprogram_home.html`、左侧导航）；公开接口 `GET /api/miniprogram/home`、`/banners/{id}`；房间列表加 `summary`
- [x] F1/F2：三标签与首页（横幅、门店标题区、左图右文房间卡片）
- [x] F3：服务宫格与分类问答页
- [x] F5：我的页（登录/退出、联系管家、关于本店、我的订单提示）与关于页
- [x] 坐标 CHECK 约束修正（临时 PostgreSQL 上发现只填纬度能通过），见 Spec 实施记录
- [x] 验证：集成 13 + 摘要 1 + 迁移 1 + 后台页面浏览器 1；Node 35；变异后端 10、小程序 12、后台页面 1 处都被抓到；迁移在临时 PostgreSQL 上升降级通过；Ruff、Mypy 通过；本地全量（含 `tests/browser`，约束修正后重跑）3701 passed、84 skipped（PostgreSQL 专项因未设 `YUMI_TEST_POSTGRES_URL` 跳过）
- [x] 本地提交（用户 2026-11-03「提交但不推送」），含暖色界面改版；未推送、未部署
- [x] 预览发现：后端未升级时 `/home` 404 被当作「已下架」导致首页空白；改为只有明确下架才算 `gone`，Node 36 项通过，已本地提交（未推送）
- [x] 用户 2026-11-03「自动授权」：PR #9 CI 通过后合并（`2137274`），1.73.0 已发版部署（标签 `c7fa18e`）：备份后只替换 API，迁移到 0038；独立核对 189 个文件与标签一致、日志错误 0、`/home` 200；详见 `docs/releases/1.73.0.md`
- [ ] 待用户：开发者工具「构建 npm」后预览核对三个标签；后台填写门店信息和横幅；客服企业 ID 与链接
- [ ] 第二期：我的订单（订单归属核对方案另写 Spec）

# 本地实现完成：小程序住客自助（房间介绍 + 入住指南）（2026-11-03）

依据：`docs/specs/2026-11-03_miniprogram-guest-guide-spec.md`。用户 2026-11-03 回复「开始」。分支 `feat/miniprogram-guest-guide`，只做本地实现与离线验证。

- [x] F1：知识条目新增「在小程序展示」开关，迁移 `0037_miniprogram_showcase`；新增 `GET /api/miniprogram/guide`
- [x] F2：新增 `room_showcases`、`room_showcase_photos` 两张表；`RoomShowcaseAdminService` 负责后台写入；房间详情页新增「小程序展示」页签，支持文字、照片上传、排序和删除
- [x] F3：新增 `GET /api/miniprogram/rooms`、`/rooms/{id}` 和照片读取接口；只有成功的照片响应可缓存
- [x] F4：`services/image_metadata.py` 去掉 JPEG、PNG 元数据和 JPEG EOI 之后的附加数据
- [x] F5：小程序删除模板页，新增房间列表、详情、入住指南三页（TDesign 1.17.0）和「问管家」按钮
- [x] 验证：相关 91 passed，Node 25 项，7 处变异都能被测试抓到；Ruff、Mypy 通过；全量（不含 `tests/browser`）3505 passed、84 skipped
- [x] `tests/browser` 本机缺 Playwright Chromium 未跑，已由 PR #8 CI 覆盖通过
- [ ] 待用户提供：企业 ID、客服链接、导航栏民宿名；微信客服绑定小程序；`npm install` 后在开发者工具「构建 npm」
- [x] 本地提交 2f6a370（用户「提交但不推送」）；用户 2026-11-03「上线测」授权推送与发版：PR #8 CI 3618 passed / 84 skipped、PostgreSQL 回归 27 passed，合并提交 1b0504f
- [x] 1.72.0 已发版部署（标签 4647d60）：main 与标签 CI 通过；备份后只替换 API，迁移到 0037；独立核对 186 个文件与标签一致、日志错误 0、公开接口返回空列表
- [ ] 真机验收：用户「构建 npm」后预览，后台填写房间与勾选知识条目后在手机上核对

# 本地实现完成：微信小程序基础登录（2026-10-29）

依据：`docs/specs/2026-10-29_wechat-miniprogram-login-spec.md`（D1 按钮登录、按需搭建；D2 密钥走环境变量）；用户 2026-10-29「确认，开始」。只做本地实现与离线验证，不提交、不部署、不调用真实微信。

- [x] 配置 `BootstrapSettings.miniprogram_app_id/_secret`（无约束可选项）、`CustomerIdentityProvider.WECHAT_MINIPROGRAM`、`MiniProgramSession` 模型与 `0036_miniprogram_sessions` 迁移
- [x] `integrations/wechat_miniprogram.py`：按官方 code2Session 契约，5 秒总超时、不跟随重定向、64 KB 上限、零重试，失败不链接带 URL 的原异常
- [x] `repositories/miniprogram_sessions.py`、`services/miniprogram_auth.py`（全局 30 次/分钟、在途 8 个，每身份 5 条会话，过期清理每次 100 条）、`routes/miniprogram_auth.py` 三个接口
- [x] 装配 `application_lifespan`、`main.py` 注册路由、`NO_STORE_PATH_PREFIXES` 加 `/api/miniprogram`、`_SENSITIVE_QUERY_KEYS` 加 `js_code`；`.gitignore` 忽略 `project.private.config.json`
- [x] 小程序 `utils/auth.js`（`ensureLogin`/`restore`/`logout`）、`app.js` 移除空 wx.login、首页登录面板并删除模板头像昵称区块
- [x] 验证：新增集成 29 项、客户端单元 29 项、迁移升降级 1 项、Node 行为 12 项（经 pytest 包装运行）；8 处变异核对均能被测试抓到；Ruff、Mypy 通过；本地全量除 `tests/browser` 外 3522 passed、82 skipped。`tests/browser` 因本机缺 Playwright Chromium 全部无法启动（6 failed、107 errors，与本次改动无关，未改后台页面）
- [x] 已提交到 `feat/wechat-miniprogram-login`：d6ce9e2（实现）、2c73523（交接报告），用户 2026-10-30 授权；已于 2026-10-30 随分支推送
- [x] Codex 审查后修复（2026-10-30，用户「按计划修复」）：R1 小程序本机存储读取/清除失败不误报状态；R2 路由本地故障日志不再带 SQL 参数（OpenID）；R3 `session_key` 按敏感字段模式脱敏（含前缀与大小写变体，裸函数名不受影响）；R4 PostgreSQL 专项 `test_miniprogram_auth_postgresql.py`（并发首登、全局清理 LIMIT 与回滚）；显示名称固定「小程序客户」；`.env.example` 补占位；Spec 与交接报告按审查更正（交接报告追加第 9 节）
- [x] 已提交：b631851（修复）、693b764（Codex 审查入库）、7c7468f（修复交接报告），用户 2026-10-30 授权；已于 2026-10-30 随分支推送
- [x] 修复验证：相关 pytest 106 passed（含集成 30、PostgreSQL 专项 2 + 保留期 PostgreSQL 18，在本机临时 PostgreSQL 实例上运行）、Node 17 项；新增用例在修复前代码上均失败，PostgreSQL 两项各用一处变异核对能抓到；Ruff、Mypy 通过；未改 `application.py`，未跑全量
- [x] Codex 复审（`docs/reviews/2026-10-30_codex-to-claude-wechat-miniprogram-login-fix-review.md`）：R1–R3 闭合，R4 本地补证覆盖；有条件可进入推送与 CI
- [x] 复审后修复（2026-10-30，用户「按计划修复」）：F1 `ci.yml` 隔离 PostgreSQL 回归步骤列入新文件；并发用例改为从独立连接查 `pg_stat_activity` 直接观测 B 的身份插入在等 A 的事务（取代 0.5 秒定时判断）；F2 与措辞更正（Spec、本清单、两份交接报告各追加复审后更正）
- [x] 已提交并推送：7edf5c7（复审后修复）、278219c（Codex 复审入库），用户 2026-10-30 授权；CI run 40949362579 全部成功，「隔离 PostgreSQL 回归」27 passed 无跳过（含小程序 2 项）；未开 PR
- [x] 已提交并推送：b46d49a（复审回应报告与本清单更正），用户 2026-10-30 授权
- [x] Codex 第二次复审（`docs/reviews/2026-10-30_codex-to-claude-wechat-miniprogram-login-fix-review-2.md`）：同意进入「开 PR → 部署前准备」，R4 记为 CI run 40949362579 的 PostgreSQL 专项通过；两项 P3 已在回应报告 §8 追加更正（快照边界；referral 漏列与「从未执行」说过头；`_wait_for_identity_insert_lock` 只在当前隔离串行、只有 A/B 写入的前提下成立）
- [ ] 未覆盖：开发者工具编译与真机界面；真实微信 code2Session 交换（需真实 AppSecret 与授权）
- [ ] 另立任务（不在本分支）：approval、complaint delivery、knowledge delete、referral 四个既有 PostgreSQL 测试文件不在 CI「隔离 PostgreSQL 回归」列表中，当前默认 CI 未覆盖
- [x] `ensureLogin` 服务端核验与退出残留清理（复审 §3 限制 1、2；Spec `docs/specs/2026-11-02_miniprogram-ensurelogin-verify-spec.md`，用户「开始」）：本地 Node 20 passed，判别力已验证；未提交、未上传小程序
- [ ] 上传小程序后在开发者工具或真机上验证：重新打开后自动恢复登录、登录与退出
- [x] PR #7 已开并合并（合并提交 6aa3015），用户 2026-10-31「都做完就合并」
- [x] 1.71.0 已发版部署（标签 c46e0c5）：CI 通过；备份后只替换 API，迁移到 0036；独立核对 182 个文件与标签一致、日志错误 0、未配置时接口 503；登录后诊断页未核对（浏览器未登录、Chrome 扩展未连接）
- [x] 用户已写入 AppSecret（2026-10-31）：脚本 `MINIPROGRAM_CONFIG_OK`；独立核对公网 `/me` 401、`/login` 空体 400、容器正常、日志错误 0、会话表 0 行
- [x] 公众平台已加 request 合法域名；开发者工具真实登录成功（login 200，会话表 1 行，2026-10-31）
- [x] 真机预览登录调试完成（用户报告，2026-11-02）；服务器近 72 小时 login 200 共 3 次、logout 204 共 2 次、错误 0
- [ ] 未专门验证：带令牌 `/me` 自动恢复登录（日志未见成功请求）

---
# 1.70.9 拆分阶段 A：重试中过时的查询失败分项（2026-10-21）

依据：`_respond_with_plan` 拆分 Spec（未入库，去留另定）§3.1、§4.3–§4.5；用户 2026-10-21 授权完整发版流程。

- [x] 复现与控制测试 4 项（2 红 → 绿，2 控制始终绿）；按 D3-1′ 修复；相关 373 passed，Ruff、Mypy 通过
- [x] 候选 `rc-1.70.9-1`（6531466）all 门禁通过：首轮 145/160，必过 144 全过，无退步
- [x] 正式标签 v1.70.9（b4c6929）已推送，main 与标签 CI success；备份 pre-v1.70.9-20261020T183546Z 后仅替换 API；独立核对 178 个文件一致、日志错误 0；登录后诊断页 1.70.9、无未送达客人消息
- [x] 阶段 B（行为不变重构）B1–B6：每步离线对照 4212/4212 零差异、相关 373 passed；6 个提交 681b838..9169db0（用户 2026-10-21 授权）
- [x] 1.70.10 候选 `rc-1.70.10-1`（38c3872）all 门禁**不通过**：SR-遗失（失败、通过、失败）；补齐真实规划对照后 v1.70.9 与候选 6487 次运行零差异，SR-遗失历史上也多次首轮失败
- [x] 用户 2026-10-21 接受 SR-遗失为 1.70.10 发布例外（真实规划对照零差异、历史不稳定）；K-距离-D 晋升不采纳
- [x] 正式标签 v1.70.10（aced310）已推送，main 与标签 CI success；备份 pre-v1.70.10-20261020T195617Z 后仅替换 API；独立核对 178 个文件一致、日志错误 0；登录后诊断页 1.70.10、无未送达客人消息
- [ ] 另立：SR-遗失不稳定（漏写30天、偶发空正文）

---
# 已结项：JEV 离线对照评测工具（2026-10-20，结项 2026-11-19）

结项记录与 Spec 同步见 `docs/specs/2026-10-20_jev-offline-evaluation-spec.md` §5；工具、测试与样本随结项入库。

依据：`docs/specs/2026-10-20_jev-offline-evaluation-spec.md` 草案 v1 与审查回复 §11；用户 2026-10-20「直接开始做个初版吧」。默认取舍：删去危险题（D-J1）；规划器只用既有复测记录作校准对照（D-J6 A）。未调用真实 JEV 或 DeepSeek。

- [x] `src/homestay_bot/tools/jev_offline_eval.py`：validate、run --live、compare；I 轨只给只命中情绪词的文本计分；E 轨按错误类型统计修正，设 supported 召回门槛，支持批量模式；结论按中文子集判定，耗时只认生产同类网络
- [x] `tests/fixtures/jev_offline_calibration.json`：校准集两轨各 24 条，I 轨 11 条复用规划复测样本
- [x] `tests/unit/test_jev_offline_eval.py` 45 项（全用假传输层），连同 test_release_scripts 共 51 passed；Ruff、Mypy 通过；中文子集门槛做过一次变异核对
- [x] 前提探测命令（用户 2026-10-20「先补前提探测命令」）：`probe --live`，每条只发一次、上限 10 次；探测样本 `tests/fixtures/jev_offline_probe.json` 8 条中文，编号、家族、句子都与校准集和留出集隔离，validate 和 run 默认检查；探测结果目录不能取阈值，也不参与比较。测试共 58 项，连同 test_release_scripts 共 64 passed
- [x] 留出集：按 holdout-v4-brief 格式写编写说明，由独立编写方编写（JR-11）——见下方编写说明与冻结记录
- [x] 待用户裁决：D-J1、D-J5（网络环境）、D-J6、D-J7（前提探测，最多 10 次真实调用）——均已按下方记录裁决，汇总见 Spec §5.1
- [x] 真实前提探测第 1 次（用户 2026-10-20 授权：网络 other，最多 8 次请求）：结论 `url_rejected`，实际发出 0 次。本机 DNS 把 api.typesafe.ai 解析为 198.18.63.211，系统 HTTPS 代理开在 127.0.0.1:6152（代理软件 fake-ip 模式）；外联策略按设计拒绝非公网地址，也不读系统代理。只说明这台 Mac 在项目外联规则下连不上，不能说明 TypeSafe 本身或生产服务器能否连通
- [x] 修正统计口径：被外联策略拒绝的请求不计入已发出，探测结论单列 `url_rejected`；测试 65 passed
- [x] 待用户裁决 D-J5：在能真实解析公网地址的网络重测（如代理对该域名改为真实 DNS 直连），或在生产同类网络上测（需另行授权）；不改客户端、不走代理
- [x] 本机 Surge（用户 2026-10-20「你接管本机的surge配置」）：当前配置 YToo 是托管配置，原文件未动；新增本地模块 `TypeSafe Direct`（Surge 配置目录下的 TypeSafe-Direct.sgmodule），只把 api.typesafe.ai 追加进 always-real-ip 并设为 DIRECT。已启用，规则命中该模块，系统解析返回公网地址 104.18.24.46 / 104.18.25.46，项目外联策略放行。没有向 TypeSafe 发请求，实际连通性未验证。撤销：`surge-cli module disable "TypeSafe Direct"` 或删除该模块文件
- [x] 真实前提探测第 2 次（用户 2026-10-20「授权」，Surge 模块启用后、本机直连、网络 other，用的仍是对话中给出的旧密钥）：结论 passed。8 个请求全部正常返回，返回模型为 jev-1.13.0，7/8 与标注一致；耗时中位 603ms、最长 721ms，只作参考；每请求约 610–650 输入 token。唯一不一致的 p-i2（标注 both）被答成 service_only，但置信度只有 0.26，阈值不低于 0.5 时不会被接纳。只作前提记录，不是质量证据
- [x] 真实校准运行（用户 2026-10-20 授权：网络 other，144 次请求，带规划复测对照）：运行完整，返回模型 jev-1.13.0，约 8.9 万输入 token，估算 0.0037 美元；1 次 `protocol:probability_sum`（i-07 轮转顺序；概率和与 1 的偏差超过 1e-6，因为不存原始响应，具体偏差未知）
  - E 轨：选定阈值 0.9；中文接纳 12/18 全对；比 is_supported_by 多答对 3 个家族（主体、属性、否定各 1）；三种顺序下都没有接纳安全关键错误。但 e-05（丢掉条件的延迟退房）三种顺序都答成 supported，置信度 0.84–0.89，只比阈值低一点，余量很小；e-14 押金数额冲突置信度低，符合数字弱项
  - I 轨：没有合格阈值（0.7、0.9 下只接纳 10 条，不足 12；0.5 下准确率 92%，且 i-07「说了三次热水还是没有」被接纳成 service_only，属于安全关键错误）。弱项集中在「both」：5 条里首轮只对 2 条，置信度普遍低；规划器在同一批复测样本上 11/11。i-07 换序后投影反复
  - 以上是校准集（样本由 Claude 编写），不是留出证据
- [x] 结果移到仓库外持久目录 `/Volumes/02/code/homestay-bot-jev-evidence/`（2026-10-20_calibration-1、_probe-1、_probe-2）：移动前后 12 个文件 SHA-256 一致；在新位置按当前绑定能加载阈值（E 轨 0.9，I 轨无）
- [x] E 轨留出集编写说明 `docs/specs/2026-10-20_jev-holdout-evidence-brief.md`（用户 2026-10-20「先只做 E 轨」）：36 条，四种关系各 9 条，九个类别按表分布，至少 8 条英文、6 个成对反例家族；禁读清单含工具源码、基线 fact_policy、校准与探测夹具、审查 §11、本小节和结果目录
- [x] 工具支持按轨道运行（`run --tracks`），轨道写进冻结绑定，夹具只校验出现的轨道；测试 71 passed
- [x] E 轨重新校准（用户 2026-10-20「都做完」授权，72 次请求，约 0.002 美元，结果在 `2026-10-20_calibration-2-evidence`）：**没有选出阈值**。远端提示摘要与第一次相同，请求完全一样，但答案不确定：e-05（主张丢掉延迟退房的前提条件，标注 insufficient）两次都答 supported，原序置信度从 0.89 变成 0.96，越过 0.9；其余样本置信度也波动 ±0.03–0.08。e-05 是置信度高、三种顺序都不变的安全关键错误，任何阈值都会被它挡住
- [x] 决定不跑留出集：校准没有阈值时，按 Spec 该轨不能成为 candidate，也不能拿留出集找阈值；阈值为空时工具什么都不接纳，跑了只会白白用掉独立样本。留出集保留到调整提示（例如更明确地要求「丢掉前提条件即 insufficient」）并重新校准之后再用
- [x] 留出集已冻结：`tests/fixtures/jev_offline_holdout.json`，sha256 `36d9e2c8994ae62d04fdb72cbe737800925f07d69b3554bb3c2d452e76e1da19`。由不带本会话上下文的子代理按编写说明完成，自述没有读禁读清单；独立性限于「同一模型、隔离上下文」。主会话核对：预检通过，只含 E 轨 36 条，四种关系各 9 条，类别与说明一致，英文 12 条；与校准集、探测集的编号、家族和句子都没有交叉；没有改动其他文件。编写方标注的拿不准之处已写进对应条目的 reason（条件省略按 insufficient 处理等）。尚未使用，仍可作独立留出
- [x] E 轨提示针对省略前提条件调整（用户 2026-10-20 决定）：指令加「只有保留资料附带的全部条件才算 supported」；supported 的 not_for 和 insufficient 的 what 都写明「把有条件的事说成无条件」这条边界。只用抽象措辞，不放示例句。主会话已从编写方的交稿报告中得知留出集条件类样本的大致主题，这次调整的依据只有校准样本 e-05 和 TypeSafe 已知短板文档，没有参考留出内容。提示摘要 d0e5cdea5d40 → bfd5ccabf975，旧校准作废；测试 71 passed
- [x] 新提示下 E 轨校准两次（用户 2026-10-20 授权，共 144 次请求，约 0.004 美元，结果在 `2026-10-20_calibration-3a-evidence`、`-3b-evidence`）：两次都选出阈值 0.5，阈值表逐档一致，按用户标准算稳定。e-05 已修好（两次三序都判 insufficient，置信度 0.95–0.99）；e-06 仍是 supported，置信度 1.00。中文接纳 16/18 全对；相对字面基线修正 6 个家族，覆盖条件、冲突、属性、主体、否定，没有新增错误。第 b 次又出现 1 次 `protocol:probability_sum`（累计 2 次）
  - 隐患 1：选阈值只看原序，但 e-14（押金金额冲突）两次运行都在倒序下以 0.57、0.60 被判 supported。这是安全关键错误，0.5 会接纳它；0.7 在两次三序下都没有安全关键错误
  - 隐患 2：e-04 正确答 supported，但置信度掉到 0.41–0.55（疑为新提示副作用：主张少了「全店」范围词），supported 召回 0.8 低于字面基线 1.0；按 JR-9 门槛，留出若同样表现会判 not_candidate
- [x] 门槛规则修正（用户 2026-10-20 决定）：选阈值时，任一顺序接纳了安全关键错误的档位不合格；supported 召回按「JEV 弃权时回落字面基线」的组合口径计算。远端提示不变（bfd5ccabf975）；测试 73 passed
- [x] 规则修正后 E 轨校准两次（`2026-10-20_calibration-4a/-4b-evidence`）：两次都选出 0.7，阈值表逐档一致。0.5 档因 e-14 倒序下的安全关键错误被排除
- [x] E 轨留出正式运行（`2026-10-20_holdout-1-evidence`，108 次请求，约 0.003 美元；留出集 sha256 36d9e2c8… 与冻结值一致，此后转为回归集）：结论 **inconclusive**，唯一原因是 `latency_not_production_network`。质量门槛全部达标：
  - 中文接纳 23/24 全对（覆盖 95.8%，区间 0.80–0.99；准确率区间下限 0.86）；英文 11/12 全对
  - 三种顺序下都没有接纳安全关键错误；换序一致率 100%
  - 相对字面基线修正 6 个家族，覆盖条件、冲突、否定、主体，没有新增错误
  - 组合召回 1.0，字面基线 0.83
  - 唯一判错的 h-e-30（数字冲突）三种顺序都判 supported，但置信度 0.39–0.57，低于 0.7 被弃权；如果阈值是 0.5，它会成为安全关键错误，印证了这次规则修正
  - `protocol:probability_sum` 又出现 1 次（累计 3 次），usage 因此记为不完整
  - 耗时 P95 703ms，本机直连测得，只作参考
- [x] 生产网络探测（用户 2026-10-20 授权；本项目部署私钥 `~/.ssh/yumi_codex`，主机取自以往发布门禁记录；先只读确认 api-1 容器版本 1.70.7）：在生产 API 容器临时目录里探测，**8 个请求全部返回 HTTP 451（Unavailable For Legal Reasons）**，响应 0.5–1.2 秒，没有返回任何判断。按脚本设计没有跑留出；宿主机和容器的临时目录已确认删除，输出里没有密钥。结果在 `2026-10-20_probe-3-prodnet`。工具把 451 归为 `incomplete` 不够准确，但改工具会让校准绑定失效，这条线也已有结论，所以不改
- **2026-10-20 更正**：前文写的「本机直连」不成立。评测工具的外联客户端（`build_public_https_client`）会直接连已校验过的 IP，Surge 看不到域名，`TypeSafe Direct` 模块里的 `DOMAIN,api.typesafe.ai,DIRECT` 因此没有生效，连接命中了订阅里的 Cloudflare IP 规则集，走的是新加坡代理。复核：工具同款客户端不带密钥请求返回 403（缺密钥，已通过地区检查），Surge 记录的策略是新加坡节点；curl 按域名直连则返回 451。所以探测第 2 次、全部校准和留出第 1 次都经新加坡代理完成：质量结论不受影响，耗时（P95 约 0.6–0.7 秒）是代理路径下的数字。TypeSafe 按来源地区屏蔽中国：Cloudflare 判定本机直连和生产服务器的来源都是 CN，返回 451「Typesafe is not available in your region.」。本机直连与生产服务器的情况相同
- **JEV 结论**：E 轨在本机直连网络下质量门槛全部达标，但 TypeSafe 对生产服务器的网络以法律原因（451）拒绝服务，生产不可用。不建议通过代理绕开地区限制。I 轨没有合格阈值。建议就此结束 JEV 线；留出集已用过两次（本机运行一次、生产探测前止步），现在是回归集
- [x] 局限（已写入 Spec §5.3）：留出只有 36 条；编写方与主会话是同一模型（上下文隔离）；概率和容差 1e-6 偏严，建议以后在结果里记下实际偏差值再定
- [x] I 轨已无合格阈值，不再投入（Spec §5.2）
- [x] 已过时：工具已支持只含 E 轨的留出集（`run --tracks`，Codex 2026-10-21 复核 OI2-H2）。原记录：工具要支持「只含 E 轨的留出集」（现在要求两轨各 36 条）。改工具会改变工具摘要，现有校准结果绑定不上，需要重跑一次校准（约 144 次请求，按上次约 0.004 美元，需当次授权）；I 轨既然不做，校准也可改为只跑 E 轨（72 次）
- [ ] 作废对话中出现过的密钥并换新；新密钥用钥匙串或终端环境变量提供
- [ ] 探测用过的密钥已出现在对话记录中，建议在 TypeSafe 控制台作废并更换
- [x] 按用户要求安装 TypeSafe 技能插件 `typesafe@typesafe-ai` 0.5.7（用户级，提交 65a39f3）：只含 SKILL.md，没有钩子、MCP 或脚本；安装记录、缓存、清单版本一致
- [x] 按技能与文档（2026-10-20 查阅 api、models、primitives/choice、primitives/advanced）调整远端提示：用反引号写 state 键名，易混选项用 what / not_for，不放示例句；请求与响应结构、固定版本返回值、错误码与文档一致；测试 65 passed
- [x] 选项顺序敏感性（用户 2026-10-20 决定）：第 1 次原序，作为主要质量样本；第 2 次倒序，第 3 次左移半圈；三种顺序排第一的选项互不相同。任一顺序接纳安全关键错误都取消 candidate。摘要报告各顺序与首轮的一致性、投影反复，以及首项份额对照。顺序与轮次绑定，所以和首轮的差异里混有同一请求本身的波动，二者分不开（官方一致性 cookbook 也没有证明结果确定）。测试 69 passed
- [x] Spec 已同步（§5.1）：「3 次只报告稳定性」已改为「第 2、3 次换序测顺序敏感性」
- [x] 提醒（已写入 Spec §5.2）：数字、时间比较是 jev-1.13 已知弱项。E 轨冲突类依赖这类比对，而生产里收费、钟点冲突已由 knowledge_evidence_policy 在代码中判定，JEV 在冲突类上不宜承担部署角色
- [x] Spec 未出 v2，初版实现以审查 §11 为准；差异已在 Spec §5.1 同步

---
# Spec 已确认：1.70.8 本店事实与店外信息统一合同（2026-10-20）

依据：`docs/specs/2026-10-18_planner-complaint-misroute-spec.md` §12；用户 2026-10-20「确认」（D12-1 至 D12-4、D12-6 按推荐；D12-5 默认不做测试号收发）。

- [x] Spec §12 分段确认
- [x] 编码（用户「开始」）：F12-1 推荐指令、F12-2 联网小句、F12-3 首响、F12-5 发布记录更正（Spec §12.4）
- [x] 离线验收：新增或改写 36 项，v1.70.7 上 19 项失败；非浏览器测试 3388 passed；Ruff、Mypy 通过
- [ ] all 门禁（需授权）；K-距离-D、K-公区-D 若三次全过则接受晋升，早餐冲突不晋升
- [x] 发版授权（用户 2026-10-20「先走完 1.70.8 的 all 门禁和发版流程，再开始拆分」）；版本 1.70.8、CHANGELOG、`docs/releases/1.70.8.md` 初稿；发布前重跑非浏览器全量 3455 passed / 82 skipped，Ruff、Mypy 通过
- [x] 候选 `rc-1.70.8-1`（4bd3d80）all 门禁通过：首轮 146/160，必过 144 全过，无退步；K-距离-D（通过、失败）、K-公区-D（失败）未达三次全过，不晋升
- [x] 正式标签 v1.70.8（cdaf959）已推送，main 与标签 CI success；备份 pre-v1.70.8-20261020T143320Z 后仅替换 API；独立核对 178 个文件一致、日志错误 0；登录后诊断页 1.70.8、无未送达客人消息。详见 `docs/releases/1.70.8.md`
- [ ] 另立：否定式投诉；1.70.5 D-2、D-1 与资料优先级；运维事项（见 `docs/reviews/2026-10-20_claude-to-codex-open-issues-handoff.md`）

---
# 已发布并完成验收：1.70.7 RV176-1 与门禁三项补修（2026-10-19）

依据：`docs/specs/2026-10-18_planner-complaint-misroute-spec.md` §10；本地修复完成后，用户回复「全部做完」，授权 all 门禁、提交推送、备份部署与只读现场核对。不做测试号收发（Spec §10.4）。

- [x] 核对核验、软客诉和会话链，保留现有危险优先。
- [x] 三类原始风险变体及机器人/人工回归；旧代码 9 failed / 6 passed；修后相关五文件 154 passed，全仓 Ruff、Mypy（155 份源码）通过。
- [x] 版本 1.70.7、CHANGELOG 与发布记录草稿；Ponytail 最终差异审查。
- [x] 候选 all 已执行：160 场景、首轮 141 通过；T-吸烟、W-天气玩法、W-推荐 各 1/3，门禁失败，无晋升；早餐冲突维持诊断。
- [x] 同时段新旧版 18 次有界对照完成，逐次证据与建议已补入发布记录；不能覆盖首次 all 失败。
- [x] 用户选择补充 Spec、修复三项后再发布；§11 补充真实证据、方案和验证边界。
- [x] 异体吸烟确定性取证、普通推荐先答后问与独立事实分句；614 项相关回归、Ruff/Mypy、最终差异 Ponytail 主代理自审。
- [x] 新候选 rc3 all 通过：144必过无退步；厨房首次失败后按规则2/3。rc1、rc2 失败保留，未改判据或晋升早餐诊断。
- [x] 5d692e2 / v1.70.7 已推送，main与标签CI成功：离线3474通过／82跳过，PG专项25通过。
- [x] 备份可读性、仅API部署、178文件源码／安装包一致；迁移0035、数据库未重启、当前API日志错误0，公网503与基线相同。
- [x] 用户重新登录后只读验收诊断页：1.70.7、运行revision 3、仅既有回调降级；8项正常、失败任务2、排期61、无未送达客人消息。详细边界见发布记录末节。
- [x] 发布证据已补入发布记录；AOCI与文档收尾状态以本轮工具回执和Git记录为准。

---
# 已发布：1.70.6 设施报修被规划复核误判为客诉（2026-10-19）

Spec：`docs/specs/2026-10-18_planner-complaint-misroute-spec.md`。依据：Codex 1.70.4 至 1.70.5 总交接复审 §2.4 第 1 条。

- [x] F1 门禁记录保存规划摘要（含 F176-R1、R2 修订，本地，未提交）
- [x] F2 诊断：35 次规划，主句 5/20 被标 complaint，规划全部成功
- [x] Codex 四轮复审（最后一轮无 P1/P2）；用户确认 D-4、D-5、D-6 并授权全部做完
- [x] F3 提示词、核验归一、危险优先顺序；离线 17 项；真实复测 100/100；本地全量（除浏览器）3324 passed
- [x] all 门禁第 1 次通过；60de4da / v1.70.6 推送，CI 通过；部署，三处 178 个文件一致；诊断页通过；测试号「卫生间下水堵了！！！」走设施流程
- [x] 用户确认测试号客户端收件（2026-10-19「确认」）
- [x] Codex 审查：危险顺序、组合发送与 F1 通过；RV176-1（核验归一过宽，P2）本地补修已完成，见首节与 Spec §10.6；1.70.7 发布执行见首节
- [ ] 另立事项：否定式「投诉」（「我不是要投诉」）被硬规则当作客诉；需区分本轮否定、引用历史、否定后又实际投诉，统一改确定性分类边界，不加单句白名单

---
# 已发布：1.70.5 工具结果按需求绑定日期与范围（2026-10-18）

依据：Codex 1.70.4 发布复审 RV174-1、RV174-2（P2）。Spec：`docs/specs/2026-10-18_tool-target-binding-spec.md` v1。

- [x] 用户确认 D-1 至 D-5（全按推荐）并回复「开始」
- [x] `_tool_targets` 改为需求列表；`_tool_rooms_for` 按（工具名, 本次参数）匹配；周末按原始调用参数（I175-1）；回执条件（I175-2）
- [x] §2.5 回归 13 项（正常与回退出口）；D-3 早餐冲突诊断场景进 known_failures
- [x] 全量 3294 passed、Ruff、Mypy；版本号、CHANGELOG、发布记录、交接
- [x] Codex 复审 R175-1 至 R175-3 → Spec v2（§5），用户「开始」；共享目标实施，全量 3319 passed
- [x] Codex 复审 v2 → V2-R1、V2-R2 修复（Spec §7）；全量 3333 passed
- [x] Codex 复审 v2 修复 → F175-1 修复（Spec §8）；全量 3353 passed
- [x] Codex 复审 F175-1 修复 → F175-2 修复（Spec §9）；全量 3369 passed
- [x] Codex 复审 F175-2 修复 → F175-3 修复（Spec §10）；全量 3381 passed
- [x] Codex 复审 F175-3 修复 → F175-4 修复（Spec §11）；全量 3419 passed
- [x] Codex 复审 F175-4：闭合，无新增 P1/P2；P3 注释已同步
- [x] 门禁 all（第 2 次通过；早餐冲突未晋升）；9e5598d / v1.70.5 推送并部署；三处 178 个文件一致；诊断页通过；测试号收发用户确认收到
- [x] CI：0abc635 起因证据脚本格式失败，5178fa8 修复后 success（3419 passed）
- [ ] 观察项另行追踪：模型选中房源卡片时整张展示；SR-遗失 的「30天」是否为必答事实；房间专属与全店资料钟点不一致的优先级

---
# 已发布：1.70.4 句内房号省略追问承接（2026-10-17）

依据：Spec `docs/specs/2026-10-17_room-follow-up-topic-spec.md` v4.1，以及 Codex 三轮复审。用户的决定：「开始」「a」「全部做完」。

- [x] 实施与三轮复审修复；本地全量 3281 passed
- [x] 门禁：rc-1.70.4-2 K-房号追问 3/3 晋升；rc-1.70.4-4 all 通过，143 个不退步无退步
- [x] 正式提交 d5ffc2d / v1.70.4 并推送；CI success；部署 DEPLOY_OK，三处 178 个文件一致
- [x] 诊断页只读核对；测试号两条真实收发，用户确认收件

---
# 已发布：1.70.3 房号片段工具覆盖（2026-10-17）

依据：Codex 复审 R172-1、F1、F2、G1、G2，以及 Spec §11 至 §13。用户的决定：「发布」。

- [x] 修复与本地验证：全量 3163 passed；Codex 最终复审通过
- [x] 版本号 1.70.3、CHANGELOG、发布记录
- [x] all 真实模型门禁：rc-1.70.3-1 通过，142 个不退步无退步
- [x] 正式提交 421ec77 / v1.70.3 并推送；CI 3163 passed；部署 DEPLOY_OK，三处 178 个文件一致；诊断页只读核对通过
- [x] 测试号服务端核对：「明天2303还有房吗，101呢」两间都给出房态，不转交，发送作业一次完成
- [x] 测试号客户端实际收件：原消息未单独确认；同一问法 2026-10-18 在 1.70.4 上重发，用户确认收到（H173-1，见 1.70.4 发布记录）

---
# 已发布：1.70.2 房号身份解析（2026-10-16）

依据：Spec v2（`docs/specs/2026-10-15_room-identity-resolution-spec.md`）。用户的决定：「都走推荐，直接做完写报告」。真实模型门禁、提交和部署需另行授权。

- [x] 房号写法与身份解析（`item_coverage`）；仓储改为列出房源资料（`application`、`knowledge_service`）
- [x] 助手侧身份快照（`_item_room`、`_room_identities`）；`_fact_layout`、覆盖判定、工具行与「没有找到」说明、剩余语义统一改读快照
- [x] 门禁替身对齐（`property_profiles`）；新场景 K-带栋房号、K-同号异栋
- [x] 测试：新增 59 项；本地全量 3049 passed
- [x] 实施报告、Spec §5 实施期修订、版本号 1.70.2、CHANGELOG、发布记录草稿
- [x] 实施审查 IRI-R1 至 R4、F5、F6、F7、C1 至 C3 修复（Codex 复审通过）
- [x] 真实模型门禁：rc-1.70.2-1 三个目标场景 3/3 晋升；rc-1.70.2-2 all 中 AV-102 退步，定位为订房意图残留后修复；rc-1.70.2-3 all 通过，142 个不退步无退步
- [x] 正式提交 3c58d94 / v1.70.2 并推送；CI 3121 passed；部署 DEPLOY_OK，三处 178 个文件一致；诊断页只读核对通过
- [x] 测试号真实收发：「2303停车怎么收费」答出 2栋2303 的专属停车资料，不转交；用户确认收件
- [x] AOCI 收尾

---
# 已发布：1.70.1 静态问题「周末」日期绑定（2026-10-14）

依据：Spec v4（`docs/specs/2026-10-13_weekend-static-date-spec.md`）。用户的决定：D-W3 做到部署前；2026-10-14 回复「开始编码」。不含提交、推送、部署和测试号收发。

- [x] `relative_calendar_weekend` 与 `static_clause_dates`、`_item_dates` 的周末绑定
- [x] `build_evidence_plan` 汇总分段原因、给缺失段带日期、合并后再查预算，单日写法按 D-W6；`_apply_evidence_plan` 先剥离日期前缀再判断
- [x] 单元、集成与离线预检测试；红测可判别；相关 303 个通过；本地全量 2973 个通过
- [x] 新场景与基线（新场景先进 known_failures，继承 E-地铁、SR-遗失）、版本号、CHANGELOG、1.70.1 发布记录草稿、1.70.0 影响更正
- [x] Codex 实施复审 I71-R1：未支持的周末限定（如「下周的周末」）一律拒绝；去掉修复后 13 个新测试失败；相关测试 320 个通过；已交复审
- [x] 真实模型门禁：rc-1.70.1-1 中 K-周末早餐 3/3 通过并晋升，K-周末分日 1/2 通过，用户决定留作已知未通过；rc-1.70.1-2 全量 136/156，139 个不退步场景无退步
- [x] 正式提交 c6b4e17/v1.70.1 并推送；CI 2990 passed；部署 DEPLOY_OK，三处 178 个文件一致，迁移 0035 不变。登录后已在应用内置浏览器只读核对诊断页（版本 1.70.1，降级仅因百居易回调）和资料核实页（0 条）
- [x] 测试号真实收发（2026-10-15）：「这周末几点可以入住？」答出审核原文，「下周的周末几点退房？」回未确认且无转交；用户确认客户端实际收件
- [x] AOCI 收尾

---
# 已发布：1.70.0 周内单日补修与综合修复（2026-10-13）

用户本轮明确授权「提交推送部署」，包含必要的候选全量真实模型门禁及生产备份、迁移和运行核对；不发送真实客人或员工测试消息。

- [x] 核对完整候选、最终 Ponytail 审查及有效本地验证范围；Ruff和155份源码Mypy通过，284项相关证据摘要一致。
- [x] 新 `REPLY_GATE_SCOPE=all` 门禁通过：rc7首轮138/154，不退步集合136无退步；rc5/rc6失败记录保留，预期与基线未改。
- [x] 同步发布记录和AOCI，正式2ff0079/v1.70.0已推送；主分支与标签CI均success。
- [x] 完整备份复验39张表/380对象；仅替换API，0035迁移成功，PG身份与启动时间不变。
- [x] 独立核对178应用文件三态摘要一致、迁移current=head、API重启0；健康保留既有降级，登录诊断和资料核实空状态通过。现场证据已补录。

当前：1.70.0已发布，正式源码/标签2ff0079，rc7全量及CI通过；详细独立现场证据见发布记录末节。后续验收补录提交仅文档/AOCI，不移动标签或重复部署。真实客人/员工收件不在授权内，日志滚动与纯字母is凭据上限未改。AOCI最终收尾以当前回执为准。

---
# 本地修复完成：fix3 终审日期补修（2026-10-13）

用户明确「修复」，按终审报告 F3-FINAL-R1 与 fix3 Spec §5 开始实施；授权本地代码与验证，不含真实模型或发布。

- [x] 核对共享日期/取证/转交调用链，更新 Spec 的保守日期绑定方案。
- [x] `item_coverage.static_clause_dates` 解析确定日历单日；未解析相对日期不继承父区间。
- [x] `_fact_layout` 传入本轮冻结的本地今日，正常/回退/跨项复用/缺口选项共享绑定。
- [x] 真实知识检索与最终发件箱回归，范围外零记录零卡片；修复前2项错日失败，修复后相关283项通过，另加跨午夜1项通过，覆盖284个不同用例。
- [x] 更正门禁差额和引号密码表述；Ruff、两份源码Mypy、diff-check及主代理自审通过；审查报告§6追加实施交接。
- AOCI收尾以最终工具回执为准；未重复未受影响的全仓、PG并发或浏览器检查。
- 未做：新 all 真实模型门禁、生产核验、提交、推送、部署或真实收件；rc4 对新业务源码失效。

---
# 本地实施完成：fix3 v2 综合修复（Codex，2026-10-09）

当前用户授权「你来根据 spec 编写代码」。依据 `docs/specs/2026-10-08_reply-generalization-b24-fix3-spec.md` v2 与综合复审 §7 的 F3-V2-R1；授权实施及本地验证，不提交、推送、部署或调用真实外部服务。

- [x] 核对当前 Spec、调用链与已有工作区，补齐 F3-V2-R1 共享编号契约。
- [x] R1/R2：共享凭据和日志值边界；真实净化载荷及 handler 回归。
- [x] R3/R4/R5/F3-V2-R1：静态日期绑定、剩余取证、ISO 日期房号排除、模型选项到最终转交编号同步。
- [x] R6/R7/R8：后台 CAS、空来源终态、数据库计数与有界分页、启用拒绝回跳。
- [x] 本地全量 2926 passed / 15 skipped（隔离 PostgreSQL 与 Chromium）；R1 收尾 104 项及最终 3 项定向通过，最终出站补证 19 项及最后 6 项通过，Ruff/Mypy、9 项变异检查通过；独立审查发现已修，代理额度耗尽后由主代理完成最终自审。
- [x] Spec、fix2 实施决定、CHANGELOG、发布草稿及综合交接报告 §8 同步。
- [x] Claude 独立终审（2026-10-12）：增量对照 Spec v2 未发现新阻断问题；相关测试 220 passed。
- [x] 真实模型全量门禁 rc-1.70.0-4：通过（首轮 135/154，无退步，新纳入 E-地铁，安全类 0）。
- 未做：提交、推送、CI、部署；测试号真实收发（需当次授权）；日志滚动配置（待决定）。AOCI 收尾以工具回执为准。

---
# 进行中：回复泛用化第二轮修复 + 知识缺口转管家（1.70.0，2026-10-08）

依据 `docs/specs/2026-10-08_reply-generalization-b24-fix2-spec.md` v10（三段已确认）。用户 2026-10-08：「泛用化一起做完，给所有权限，一直做到部署前为止，做完后和这次修订一起写报告准备提交审核」。不部署；提交推送留到 Codex 审核后。

阶段一：覆盖契约
- [x] §2.1(1) 逐项候选：`retrieve`/`retrieve_detailed` 的 `trigger_text`/`exclude_text`，`_merge_item_knowledge` 只用本项检索
- [x] §2.1(2) 事实回退只用本项候选；小句覆盖（锚点、剩余、房号与日期角色、逐夜价格）；`availability_fallback`；D-G9 目录；D-G10 房态日期澄清
- [x] §2.1(3) 联网小句身份覆盖
- [x] §2.2 `classify_all` 与门禁 `pre_route`
- [x] §2.3 同一对象归一化、共享冲突与 D6、D-G8
- [x] 阶段一相关测试与红测证明（`test_item_coverage.py` 27、`test_reply_fix2_items.py` 26；旧代码行为测试 12/13 失败，1 项为已修对照）

阶段二：转交闭环与恢复
- [x] §2.6(0) 共用净化（含英文凭据）：`sensitive_text.py`，客诉复核改为调用
- [x] 迁移 0035：转交记录、转交抑制、来源完成收据（SQLite 与隔离 PostgreSQL 升级、降级、再升级）
- [x] §2.6(2) 来源完成收据（`application._run_deferred_source`）、等待后来源复核与原生接管复核、锁顺序、发送处清空检查
- [x] §2.6(1)(2) 缺口单元、`gap_referrals`、转交创建、客人文案、卡片（worker 发送与按钮两阶段）、取名 SQL 重抛
- [x] §2.6(3)(4) 整理草稿作业、人工来源草稿入口、失败落点（失败回调与 `recover_stale`）
- [x] §2.6(5) 资料核实视图与入库；§2.6(6) 清空
- [x] §2.4 PostgreSQL 中断窗口与恢复验收（真实 Worker、`recover_stale`、`claim_next`），12 项变异检查全部被测试拦下

收尾
- [x] 本地全量 2838 passed / 15 skipped（含隔离 PostgreSQL 与浏览器）；Ruff、Mypy
- [x] 基线预期变更 SC-国庆早餐（D-G8）
- [x] 全量真实模型门禁 rc-1.70.0-1：不通过（退步 6）；只读重跑定位，修 220V 房号误识别与越界相关编号，洗衣机矛盾按用户决定加模型标注否决，SC-国庆早餐预期补齐；本地全量 2850 passed
- [x] 全量真实模型门禁 rc-1.70.0-2：不通过（K-安静-C、MT-停车EN）；修服务收费追问在逐项模式失效，按用户决定复用同轮已核验的全店通用无条件条目；本地全量 2855 passed
- [x] 全量真实模型门禁 rc-1.70.0-3：通过（首轮 138/154，无退步，新纳入 E-地铁、SR-遗失）
- [x] 版本 1.70.0、CHANGELOG、发布记录草稿
- [x] AOCI 收尾（38 条认知更新，Verify/Check 通过、Guide complete）；交接报告 `docs/reviews/2026-10-08_claude-to-codex-reply-generalization-b24-fix2-implementation-handoff.md`
- 未做：提交、推送、CI、部署（待 Codex 审查与授权）；测试号真实收发（需当次授权）；日志滚动配置（待用户决定）

---
# 已完成：1.69.1 Codex 审查 B24-R1–R6 修复（2026-10-07）

依据 `docs/specs/2026-10-07_reply-generalization-b24-fix-spec.md`（用户确认三段与 D-F1–D-F4，回复「开始」）。

- [x] 红测：修复前 16 个失败；R1–R6 修复；PostgreSQL 专项 3 个（含变异检查）
- [x] 本地全量 2638 passed / 65 skipped；Ruff、Mypy；隔离 PostgreSQL 25 passed
- [x] 候选门禁：rc-1.69.1-1 退步 2 个（收窄偏差 F1 已修）；rc-1.69.1-2 首跑遇 DeepSeek 余额不足（402），用户充值后重跑通过（首轮 137/154，无退步，新纳入 SR-毛巾）
- [x] 版本 1.69.1、CHANGELOG、发布记录、AOCI；提交 `9a08a39`、标签 v1.69.1（GitHub 故障，部署后推送成功）；CI success（2638 / 65，PostgreSQL 25）
- [x] 完整备份；复用 rc-1.69.1-2 门禁部署；独立核对与容器内行为核对；新基线必过 136 / 已知未通过 18
- [x] 复审报告 `docs/reviews/2026-10-07_claude-to-codex-reply-generalization-b24-fix-handoff.md`
- 未做：测试号真实收发（需当次授权）

---
# 已完成：1.69.0 回复泛用化第二至四批（2026-10-07）

依据 `docs/specs/2026-10-06_reply-generalization-spec.md` v7.1（三段已确认）。用户明确「开始，直接做完，全量模型也通过，发版部署上线也做」，并要求第二至四批「一起改完一起测试」，作为一个版本发布。

- [x] 轮次计划契约、规划入口与本地核验；工具并集、子问题检索与房间名额、证据选择核验、无日期问价逐项化
- [x] 统一任务写入口（撤回、历史、否定、D11/D13/D14）与设施两条分支；`AssistantUnavailableError.plan_outcome`
- [x] 统一接管理由；软判定在持久作业释放锁后规划复核；计划经载荷传递；后台会话注入提交边界；危险只升不降
- [x] 判别测试与改前失败证明；本地全量 2607 passed / 62 skipped；Ruff、Mypy；隔离 PostgreSQL 22 passed
- [x] 候选门禁 rc-1.69.0-1～4（本机标签，不推送），按实测修正 X13–X16；rc-1.69.0-4 通过（首轮 134/154，无退步，新纳入 18）
- [x] 版本 1.69.0、CHANGELOG、发布记录、AOCI 收尾；提交 `fcfb838`、标签 v1.69.0、原子推送；main/标签 CI success（2607 passed / 62 skipped，PostgreSQL 22 passed）
- [x] 完整备份复验；部署门禁对 v1.69.0 全量通过（首轮 136/154，无退步，新纳入 20）；仅替换 API 部署；独立核对与容器内行为核对
- [x] 补录现场证据、提交新基线（必过 135 / 已知未通过 19）；实施报告见 `docs/reviews/2026-10-07_claude-to-codex-reply-generalization-batches2-4-implementation-handoff.md`
- 未做：测试号真实收发（需当次授权）；下一步候选：SR-毛巾/SR-遗失 的服务申请被本店事实未确认覆盖、D3a/D3b、D1 独立改写集、D10 V-b 对比

---
# 已完成：1.68.2 回复泛用化第一批（2026-10-07）

依据 `docs/specs/2026-10-07_emergency-exemption-scope-spec.md` v4 与 `docs/specs/2026-10-06_reply-generalization-spec.md` v7.1（三段均已确认）。用户明确「开始，直接做完，全量模型也通过，发版部署上线也做，全部做完之后写报告」。本次只做第一批：紧急豁免范围修复 + 门禁判定修正；第二至第四批另行实施。

- [x] 紧急豁免红测（18 失败）→ 实现 → 83 passed；会话链路 3 用例改前失败、改后通过
- [x] 门禁 `judge`、`_Runner._respond` 修正与 4 个判别测试（改前失败、改后通过）；D2、D7 场景预期与基线 `expectation_changes`
- [x] 本地全量 2544 passed / 61 skipped；Ruff、Mypy 通过
- [x] 版本 1.68.2、CHANGELOG、发布记录
- [x] 提交 `2cfff79`、标签 v1.68.2、原子推送；main/标签 CI success（2544 passed / 61 skipped，PostgreSQL 21 passed）
- [x] 完整备份复验；全量真实模型门禁通过（154 场景，首轮 114，无退步，新纳入 8 个）；仅替换 API 部署；独立核对与生产容器内分类函数行为核对
- [x] 补录现场证据、提交新基线（必过 115 / 已知失败 39）；实施报告见 `docs/reviews/2026-10-07_claude-to-codex-reply-generalization-batch1-implementation-handoff.md`
- 下一步：第二批（轮次计划 + 知识与只读查询）开工前列出文件与符号清单，单独确认

---
# 已完成：1.68.1 提交发版（2026-10-06）

用户明确「提交发版」，范围为分支上已完成的 Hallmark H01–H05、经典指标重叠修复及 AOCI 认知资产；仅替换 API，不进行真实外部消息或经营数据操作。

- [x] 版本 1.68.1、CHANGELOG、发布记录；相关回归 154 passed，Ruff 与 diff 检查通过
- [x] 发布提交 485aecc、快进 main、打 v1.68.1 并原子推送；main/标签 CI success（2512 passed / 61 skipped，PostgreSQL 21 passed）
- [x] 完整备份复验、预检与仅替换 API 部署（回复门禁按路径自动跳过）
- [x] 独立核对源码/容器/安装包/公网资源/数据库不变，补录现场证据
- [x] 登录后页面验收：内置浏览器已登录标签页只读测量工作台与入住安排，指标无重叠、标题排列与房名去重符合预期；范围外发现准备记录面板链接 320px 折三行

---
# 已完成：Hallmark 复核补修（2026-10-06）

依据 `docs/specs/2026-10-04_hallmark-frontend-polish-spec.md` §6 R3；用户明确选择「开始修复 H01，并纳入经典主题指标重叠」。不暂存、提交、推送、部署或调用真实外部服务。

- [x] 核实 H01 的 480/520px 偏差及经典主题指标共用格位根因，补录授权与修正方案
- [x] 扩展真实同源浏览器回归，证明原缺陷可捕获（两主题 H01 及经典指标失败，暖色指标通过）
- [x] 补齐 ≤520px 标题排列，复用公共指标说明/入口独立格位
- [x] 完成相关验证、简化自审与页面复核，记录验收边界

完成：新增几何断言在修复前得到 3 failed / 1 passed；修复后相关浏览器回归 9 passed，Ruff 与 diff 检查通过。经典 320px、暖色 480px 的本地页面截图已复核。详情见 Spec §6.3；仅本地合成数据验收，未跑全仓、真实模型门禁、生产或真机验收。未暂存、提交、推送或部署。最终稳定状态按项目规则进行 AOCI 收尾，结果以工具回执为准。

---

# 已完成：Hallmark 前端审查修复 H01–H05（2026-10-05）

依据 `docs/specs/2026-10-04_hallmark-frontend-polish-spec.md` R2；用户在 Claude 审查后指示「你直接修好然后写交接报告」。不暂存、提交、推送或部署。

- [x] 回归测试先行：H01 标题入口单行、H02 事件时长单行、H03 触屏 44px、H04 房名不重复，确认在当前代码上失败
- [x] H01/H02：标题区整组换行，事件内容内在换行
- [x] H03/H05：触屏导航 44px，姓名链接默认下划线
- [x] H04：工作台房间链接去重
- [x] 相关浏览器回归、Ruff、diff 检查，写交接报告

完成：新增 4 条回归（6 个参数化用例）在修复前全部失败、修复后连续三次通过；主题、批量工作台、公共交互与工作台路由回归 141 passed；Ruff 与 diff 检查通过。交接见 `docs/reviews/2026-10-05_claude-to-codex-hallmark-polish-implementation-handoff.md`。未暂存、提交、推送或部署。

---

# 已完成：1.68.0 提交部署（2026-10-04）

用户明确「提交部署」，范围为已经完成的 F01–F05、P3 与 D4；仅替换 API。随后用户回复「全都授权」，授权一次 Hostex 只读统计与 DeepSeek all 门禁；不得绕过门禁部署。

- [x] 核对本地 / 远端与生产源码、容器、迁移、健康基线
- [x] 维护 1.68.0 版本、CHANGELOG 与正式发布记录
- [x] 最终差异 Ponytail 审查、明确暂存范围、提交并推送标签
- [x] 一次 Hostex 聚合统计：7 间房、19 条渠道均显式 CNY，无重试或翻页
- [x] 真实模型 all 门禁：154 场景 / 107 首轮通过 / 无退步 / 47 既有未通过，安全类无未通过
- [x] 候选 main / 标签 CI 通过、完整备份复验与预检
- [x] API-only 部署
- [x] 独立核对源码 / 容器 / 数据库 / 公网与登录页面，补录现场证据

发布候选 `a47bca4` / `v1.68.0` 已提交推送；main 和标签 CI 均 success，main 无外联全量 2502 passed / 61 skipped / 13 warnings，隔离 PostgreSQL 21 passed，镜像构建通过。完整备份已校验。第一次启动门禁在真实模型调用前被 macOS Bash 3.2 的中文标点变量解析阻断；本次以本地 `LC_ALL=C` 正常启动完整门禁，未跳过验证、未改变候选源码或转发服务器语言环境。脚本兼容修正将在发布补录中保留。

部署完成：生产源码 / 标签、安装包与公网版本均 1.68.0，13 份标签文件的容器源目录 / 安装包哈希匹配，三份静态资源公网哈希匹配。API 重启 0、启动以来异常日志扫描 0；PostgreSQL 容器 / 启动时间保持，迁移仍 0034 head。正式脚本另备份 39 表，dump 542039 字节 / 380 对象，以宿主机真实备份字节独立复验，权限通过。登录后暖色工作台、客户 / 房源手机卡片在 415px 视口无根元素溢出；用户标签页已恢复暖色工作台。原有 degraded 原因保持为百居易回调从未收到，不声称全健康；未提交经营表单或发真实消息。发布证据及工具修正作为维护提交推送，生产保持候选 `a47bca4`，不重建 API 或移动标签。详见 `docs/releases/1.68.0.md` 末节。

---

# 已完成：前端修复复审的本地实施（2026-10-04）

依据 `docs/reviews/2026-10-04_claude-to-codex-frontend-audit-fixes-review-handoff.md` 与 Spec v4。用户「做完吧」授权 D4 的既定币种方案本地实施；不暂存、提交、推送、部署或调用真实外部服务。D3 一次只读统计仍待独立明确授权。

- [x] 核实并作废旧 REPLY_PATHS 结论；发布前固定以 REPLY_GATE_SCOPE=all 规划
- [x] 在 Spec 中写入一次只读 Hostex 统计的范围与独立授权边界
- [x] 在 Spec 中写入直订缺币种的共享口径、验证目标和待确认决策
- [x] P3：公开 wants_html 并迁移三个现有调用点；保留重复读取房源
- [x] 本轮相关验证与复审结果记录
- [x] D4：定义单一币种规则，迁移审批与客人报价两个调用方
- [x] D4：审批金额标注直订默认来源；验证两主题手机可读性
- [x] D4：相关行为验证、简化自审与交接补录

待用户决策：D3 是否授权一次只读 Hostex GET /properties。D4 已采纳；不把本地修复结果当作真实 Hostex 契约或发布门禁通过。

v3 结果：27 个相关用例通过（含临时 SQLite 的摘要冲突页面行为），两份源码 Ruff / Mypy 通过，差异检查通过；一个既有 Starlette 弃用警告。结果详见 Spec §8.3。当时未改币种代码；未运行真实模型全量门禁，该门禁固定按 all 规划，待独立授权。

v4 结果：D4 本地完成，65 个相关用例通过（含 10 项两调用方币种矩阵、两主题 320px 审批页），Ruff / 三份源码 Mypy 和差异检查通过，截图已人工检查。交接文件已补录复审处理与独立验证范围；未改变外部调用、提交或部署边界。详见 Spec §8.4 与实施交接 §6。

---

# 已完成：前端审查 F01–F05 本地修复（2026-10-04）

用户委托「按你的判断来做完，做完后写交接文件」。依据 `docs/specs/2026-10-04_frontend-audit-fixes-spec.md` v2；D1=A。不暂存、提交、推送、部署或调用真实外部服务。

- [x] 核实旧内容来源，恢复 HEAD 并保留发布历史；冻结 Spec 与授权边界
- [x] F01：房价归属、按房间选渠道与客人侧身份兼容
- [x] F02：客户 POST 拒绝与摘要冲突草稿恢复
- [x] F03：控件边界与 DESIGN.md
- [x] F04/F05：手机信息与分派前置校验
- [x] 相关验证、自审与实施交接；真实模型门禁留待独立授权

完成：216 个不同相关用例有有效通过证据；Ruff、5 个源码文件 Mypy、JS 语法和差异检查通过。交接见 `docs/reviews/2026-10-04_codex-to-claude-frontend-audit-fixes-implementation-handoff.md`。未暂存、提交、推送、部署；真实模型、Hostex 和生产验收边界保留。

---

# 已完成：可切换暖色主题发布 1.67.0（2026-10-03）

用户最初要求新增温馨民宿原木风，已确认保留经典、新增可切换主题；随后要求按 DESIGN.md 设计 UI 和配色，并指出「黑色太突兀」。用户已回复「就这样吧」确认奶油/珊瑚 v6 视觉、纯色纸感与暖色名称；2026-10-03 用户在 Claude 审查核实后明确「开始」，按 Spec 与核实后取舍实施并本地验证，不提交、推送或部署。

后续用户明确「不部署我怎么审查」，本轮按该指示将已完成主题提交、推送并部署，供真实页面审查；不扩大业务范围。

- [x] 核对本地/远端源码、生产容器/数据库与登录页面基线
- [x] 维护 1.67.0 版本、CHANGELOG、发布记录并完成最终 Ponytail 审查
- [x] 提交/推送同号标签，确认候选提交 CI 通过
- [x] 完整备份复验、预检与仅替换 API 部署
- [x] 独立核对源码/容器/公网资源与登录后主题，补录现场证据

发布：`74c904d` / `v1.67.0` 已提交推送部署；main/标签 CI 均 success，main 离线全量 2465 passed / 61 skipped / 10 warnings，隔离 PostgreSQL 21 passed。完整备份 dump 380 对象、12 文件哈希及敏感权限通过，正式脚本再备份 39 表并成功仅替换 API。独立核对服务器/tag、容器安装包及公网资源一致，API 重启 0、启动以来异常日志计数 0，PostgreSQL 未重启，迁移仍 0034 head。已登录诊断 1.67.0 / revision 3，原有 degraded 原因保持。

真实页面：经典/暖色工作台各在 320/390/1280px 无根元素溢出；刷新恢复暖色。认证页继承暖色，切回经典后底色/theme-color 同步，再恢复暖色。当前用户标签页保持暖色工作台，临时认证页已关闭，临时视口已恢复。生产未提交经营表单；安卓/Windows 真机等边界仍保留，详细证据见 `docs/releases/1.67.0.md`。

- [x] 核实公共布局、CSS 角色、状态语义、脚本与浏览器装配的现状
- [x] 展示三组草图；按用户反馈生成燕麦米色版和内容层次强化版，保留示例数据标识与图片来源
- [x] 整理 `docs/specs/2026-10-03_admin-warm-wood-theme-spec.md` 草案及参考图，完成文档自审
- [x] 按用户要求在项目根执行 `npx getdesign@latest add claude`，完整读取 `DESIGN.md`，将原木主题适配与可访问性约束补入 Spec
- [x] 根据 DESIGN.md 优化 v4 草图：暖纸色、深可可重点标题、陶土主操作、克制投影，按真实工作台分区校准；计算候选色对比度并同步 Spec
- [x] 按用户进一步明确的 DESIGN.md 主依据重新生成 v5：直接采用奶油/珊瑚/暖黑体系及编辑式标题，校正按钮和辅助文字对比度，替换当前视觉目标并保留历史草图
- [x] 按「黑色太突兀」反馈生成 v6：暖奶油重点标题、浅奶油列表及珊瑚主操作，重新核对浅底文字/链接对比度并同步 Spec
- [x] 用户「就这样吧」确认 v6 视觉及 D1/D6，已记录至 Spec
- [x] 用户「开始」授权按 F1/F2/F4 实施主题切换、偏好记忆和覆盖范围
- [x] 将审查核实后的 T1–T9 处理和 D2–D8 决策写入 Spec，冻结实施范围
- [x] 更新 YuMi 双主题 DESIGN.md，完整保存 getdesign 原文参考
- [x] 公共布局接入 theme.js、原生选择及存储失败反馈
- [x] 完成暖色角色、工作台层次与语义/交互/日历兼容覆盖
- [x] 真实同源浏览器验证恢复、切换、草稿/选择、回退、对比度与窄屏
- [x] 自审最终差异、记录验证与实际验收缺口

验证：15 项新增主题用例通过；最终主题与相关交互/日历回归 31 passed，另复用前一轮未受后续修改影响的批量/资源用例 26 项通过证据。最后补充的忙态保持、原生控件边界/焦点和色觉截图检查 3 passed（与前述主题用例重叠，不累加数量）。真实路由、临时 SQLite、正常同源 HTTP 页面覆盖两主题、5 类页面、4 个视口宽度共 40 组无根元素溢出；字体/资源不出网，未发生业务写请求。Ruff、theme.js 语法与差异检查通过。浏览器截图使用合成数据，测试版本标签不是发布版本。

自审修正：仅暖色指标的说明/入口分占网格，避免真实双字段重叠；六组日历兼容回退按主题令牌公式校准；getdesign 原文完整存档，根 DESIGN.md 与双主题实现对应。已人工检查桌面/手机、灰度和绿色弱模拟截图。收尾 Hook 的四条 side-tab 提示实为共享 CSS 中经典/暖色的 cal__date--today 当天定位线重复归因，认证页无日历；已通过 CLI 仅对 layouts/admin.html、layouts/auth.html 的该规则写入文件范围忽略，保留定位功能及其他设计规则。

验收边界：未修改 application.py、业务装配、依赖或客人回复路径，按影响范围不跑全量/真实模型；保留已有 Starlette 测试依赖弃用警告。安卓/Windows 真机字体、原生 select 及生产登录页面尚未验收；未提交、推送或部署。

---

# 已完成：1.66.1 溢出修复提交与部署（2026-10-03）

用户明确「提交部署」，范围为已完成的窄屏溢出修复、无效决策区样式清理及对应回归；只替换 API。

- [x] 核对本地/GitHub 与生产源码、容器、迁移、诊断基线；同步版本、CHANGELOG 和发布记录
- [x] 缺陷先红后绿；相关浏览器回归 6 passed，决策区四组宽度/状态计算样式与表单保持，Ruff 与 diff 检查通过
- [x] 最终 Ponytail 审查与明确暂存范围；dc6dae5 / v1.66.1 原子推送，main/tag CI 均 success（2450 passed / 61 skipped，各 21 项 PostgreSQL 回归）
- [x] 完整备份解析 380 对象、哈希与权限验证通过；预检与正式部署通过，只替换 API
- [x] 独立源码/包/公网 CSS 一致，0034 head、API 重启 0、日志异常 0、PostgreSQL 未重启；健康保留原有 degraded，重建后联网状态 unknown 明确为未验证
- [x] 侧边栏四页 320/360/390/1280px 无根元素溢出，任务固定栏与占位一致；临时选择清空，原客户 URL 和 339×548 视口已恢复
- [x] 补录最终证据并完成文档收尾审查；随本次提交推送，不为文档再次部署

详细证据见 `docs/releases/1.66.1.md`。

---

# 已完成：1.66.0 提交、推送与部署（2026-10-03）

用户明确「提交推送部署」，范围为已完成的 F1–F12 与 C1–C3；只替换 API，不进行真实外部消息或经营数据操作。

- [x] 核对本地、远端 main、生产源码/容器/迁移与健康基线；同步正式 CHANGELOG 和发布记录
- [x] 最终 Ponytail 简化审查、明确暂存范围；发布提交 8956d72、快进 main、打 v1.66.0 标签并原子推送
- [x] main/tag CI 均 success，离线 2446 passed / 61 skipped / 7 warnings，隔离 PostgreSQL 21 passed；完整备份 custom dump 380 对象复验与权限检查通过
- [x] 部署脚本 --check 通过，仅重建 API；生产源码/标签、安装包和公网版本 1.66.0，27 文件与实际静态资源哈希一致，0034 head，API 重启 0、日志异常 0，PostgreSQL 未重启
- [x] 完成登录后核心页面只读验收，补录发布证据；首次现场记录已在文档收尾提交与推送，历史 Chrome 扩展超时的边界保留
- [x] 复用用户明确指定的侧边栏登录会话：客户服务空状态、任务中心 360/390px 无横向溢出、单项选择与固定栏占位、完整 11 项组件状态已补验；临时选择清空、视口回到 339×548、原客户页面已恢复。健康仍 degraded（百居易回调从未收到）；320px 既有溢出、有任务客户的生产批量交互与此前 Chrome 最后视口恢复仍未覆盖，见 docs/releases/1.66.0.md

---

# 已完成：Claude 实施复审补修 C1–C3（2026-10-03）

依据当前 Spec §11；用户回复「kaishi」，授权完整删除孤儿图片计数、按页面/角色展示动作提示、保护提交忙态。不提交、推送或部署。

- [x] 核实三个 P3、确定最小修复边界并补入现有 Spec
- [x] 用隔离真实页面复现资格文字与提交后 resize 缺陷；两页提示/忙态及员工提示共 5 项反例在修改前失败
- [x] 完整删除 image_counts 孤儿路径，保留详情配图与数量上限
- [x] 修复页面/角色动作提示及提交忙态；5 项缺陷反例通过，最终相关回归由下项离线全量覆盖
- [x] 最终自审与静态检查完成；离线全量 2442 passed、4 failed、61 skipped，四处直接相关的旧验证适配后 4 passed；最终 2446 个不同用例有有效通过证据，不重复全量。已更新候选记录，11 条依赖/SQLite 清理警告仍保留

---

# 当前任务：任务批量操作、工作台行动与后台可靠性（2026-10-02）

依据 `docs/specs/2026-10-02_admin-batch-and-workbench-spec.md`；用户明确授权「开始改代码吧」，包含 F1–F12 和 Codex 三项审查修订。不提交、推送、部署，不调用真实外部服务。

- [x] Spec 正文、附录、测试范围与实施步骤统一
- [x] 数据资格、真实投影、可读拒绝与安全摘要（F1/F3/F6/F12）；真实 ORM 四动作资格矩阵和相关仓储验证通过。
- [x] 批量拦截、确认、回跳、成功提示与手机操作区（F2/F4/F5）
- [x] 工作台过期行动、草稿保护与日历日期（F7/F10/F11）
- [x] 名称、危险操作表达与 HTML 503 边界（F8/F9）
- [x] 相关后端、真实页面浏览器、静态检查与最终自审；430 个不同相关用例通过，最后受影响项 30+1 复验通过。Ruff、11 源文件 Mypy、JS 语法、diff 检查通过。
- [x] 同步候选 1.66.0 版本、CHANGELOG 与本地发布记录


完成情况与有效证据见当前 Spec §10 及 `docs/releases/1.66.0.md`。纯候选版本元数据未重新安装或打包；没有提交、推送或部署。

---

# 当前任务：SQLite 保存点与迟到建单结果（2026-10-02）

依据 docs/specs/2026-10-02_sqlite-savepoint-and-late-result-spec.md；用户在复审后回复「开始」，包含 SP5 中性错误文案与 SP6 新提醒区隐私边界。

- [x] 核实当前基线与调用链，同步 Spec 的两项复审意见及文件、符号级实施计划。
- [x] F1：db.py::create_engine 的保存点父事务保护；六组引擎回归与真实 Job 仓储的撞键、提交和回滚。修复前 3 项回滚残留失败，修复后目标文件 10 passed。
- [x] F2 / D4：BookingService 两个迟到出口的阶段证据、日志保底及同事务审计；SQLAlchemyApprovalRepository.record_late_result；全部错误信封使用中性说明。新增目标行为修复前 9 项失败；相关审批回归 54 passed。
- [x] F3：ApprovalPageService.get_detail 与审批模板展示最近 10 条提醒；管理员权限、各状态与隐私边界。真实门面、临时 SQLite、路由响应经 Chromium 390px 检查；页面相关回归与 F1 合计 38 passed。
- [x] 自审与最终验证：审批交错、审计失败、临时 PostgreSQL、真实页面浏览器检查；公共引擎配置变更执行一次全量，Ruff、mypy、diff 检查。

最终证据：带临时 PostgreSQL 16 的本地全量 2440 passed、15 skipped（全部真实外部契约）、10 warnings；Ruff 通过，mypy 134 源文件通过，diff --check 通过。临时集群已停止。详细行为、命令、测试工厂覆盖及警告边界见本次 Spec §7。未运行真实模型门禁，最终 diff 未触及 REPLY_PATHS。

实施阶段未提交、推送或部署。2026-10-02 用户确认 Claude 审核通过，并授权「开始发布和部署」；随后明确本次按重要修复与新功能发布为 1.65.0。

- [x] 核对已审核源码、测试与最终验证快照一致，复用有效本地结果。
- [x] 同步 1.65.0 版本、CHANGELOG、发布记录，完成最终 diff 的 Ponytail 审查后提交与推送。发布提交 64bcc1b，标签 v1.65.0；main 与标签 CI 均 success。
- [x] 完成可恢复备份并复验，只替换 API，核对数据库迁移与生产运行状态。版本 1.65.0、API 重启 0、PostgreSQL 未重启、0034 head；五个实现文件的生产源码与容器哈希一致。
- [x] 追加 docs/releases/1.65.0.md 发布现场证据，记录 CI、备份、运行状态与真实外部验收缺口；生产只读查询审批单及迟到审计均为 0。
- [ ] 完成登录后只读页面验收：当前 Chrome 停在管理员登录页，已请求用户登录。整体健康仍 degraded，完整诊断原因待登录核对；新提醒的真实迟到事件不在生产数据覆盖范围内。

发布部署不包含真实 DeepSeek、Hostex 或企业微信调用、真实建单或外部消息验收。

---

# 当前任务：前端操作流程补齐（2026-10-01）

依据 `docs/specs/2026-10-01_frontend-improvement-spec.md`，三段确认见 §7.1；用户「开始全部做完」。W5（F09）不做。

- [x] W1 客诉：条件更新、在途判定、回写归属、同表单发送（D1-A）、终态只读（D2）、错误恢复
- [x] W1 知识表单错误恢复（F03）：详情编辑、列表新建、候选转换
- [x] W2 知识：状态展示（F04）、分区（F11）、单条删除与候选重开（F08/D3/D4-A）、回跳（F10）
- [x] W3 未送达定位（F05/D5）
- [x] W4 合并页档案链接与电话（F06/D5）、客户回跳（F10）、房源停用（F13）、重新整理反馈与作业状态（F14/D7 加强）
- [x] F12 批量选择计数与手机全选
- [x] W6 空闲日期对比度（F07）、状态语义与文案（F15）
- [x] 验证：受影响测试、本地全量（改 application.py）、PostgreSQL 交错场景、浏览器

本轮证据：Ruff、mypy、diff --check 通过；带临时 PostgreSQL 的本地全量 2343 passed、15 skipped（均为真实外部契约）；客诉并发与知识删除 PostgreSQL 专项通过。偏差记录见 Spec §11。未提交、推送或部署。

2026-10-01 更正：Codex 实施审查发现 M1–M4（确认步骤绕过版本、迟到分析重开已关闭客诉、空正文 JSON 422、SQLite 编号复用漏登记清理）。已修复，见 Spec §11.3；最终本地全量（带临时 PostgreSQL）2354 passed、15 skipped。上面的 2343 结论已失效。

---

# 当前任务：交接整合与 P9–P13：本地与真实模型门禁完成（2026-09-28）

用户已要求「做完」，P12 已统一新版；执行上述 Spec 追加条款及交接说明。

- [x] 整合 main 7ca055e 已发布行为，逐项解决静默不兼容及冲突。
- [x] 知识迁移顺延、默认范围和只读复核工具；回归夹具范围字段。
- [x] P9 人工交还及巡检并发、权限、审计。
- [x] P10 危险分级与审查反例；P11 双语和语言切换。
- [x] P12 核对信息明文任务、模型脱敏、后台权限。
- [x] P13 通知六字段及字节限制。
- [x] 离线、浏览器、隔离 PostgreSQL、差异审查。
- [x] 真实模型门禁：最终 153 场景首轮 100 通过，88 个必过无退步，12 项新增稳定通过；53 项历史未通过原样列出。
- [x] 两版问价对比：同一价格夹具、各 8 场景三轮；新版自动 6/8 稳定通过，main 4/8。另两项为日期澄清、讲价人工路由与旧判定不一致；人工核对后保留新版来源绑定实现。


本轮证据：
- 真实模型实测修复后的最新全量离线：2207 passed、27 skipped、11 warnings；Ruff、mypy 130 文件（最后客户端修改另做单文件检查）、git diff --check 通过。27 跳过项包括外部契约和本轮未重启的隔离 PostgreSQL；本轮未修改持久化逻辑。
- 最终真实门禁和价格回归记录：`.stage/guest-live-20260928-005640/report.md`；源码哈希与实测快照一致，无最终调用错误。53 项历史失败及其中4项安全类别失败已区分真实缺口和判定误报，未改正式基线。
- 固定 main `7ca055e` 已做文件级三方整合；保留分项事实契约、P14、紧急后续、问价与计时。未创建 merge/rebase 提交，Git HEAD 仍为原基线；未提交、推送或部署。
- 知识迁移为 `0029_knowledge_scope`，入住确认为 `0030_stay_confirmation`，核对资料为 `0031_guest_verification`，顺接已发布 `0028_guest_plaintext`。
- 全量本地回归（包含隔离 PostgreSQL）：2168 passed、15 skipped、21 warnings。跳过全部为未授权真实接口；警告为依赖弃用及 SQLite 测试连接/线程回收，未声称已修复。最后房间显示修正后，相关 169 项通过；Ruff、mypy（130 文件）通过，差异无空白错误。
- PostgreSQL 16.15：空库升级至 0031；带合成资料 0028 → 0031 → 0028 → 0031；默认范围、正文保留及约束通过。请求/outbox事务、重复来源键并发、自动交还与员工消息竞争 3 项通过。只操作本次临时本地集群。
- Chromium 390px：真实模板和隔离路由验证知识范围/日期编辑保存与回显、客户“交还机器人”提交及模式刷新；不是生产页面验收。
- 审查中修复：核对资料提交不降级既有退款接管；自然语序和首条申请自带资料进入隔离标记；摘要、上下文和下一条消息合并不携带核对原文；通知使用实际房号/名称而非数据库主键。
- 用户本轮「实测」授权下已完成真实模型合成资料门禁及两版问价对比；不表示全场景通过或生产验收完成。未调用真实 Hostex、企业微信，未写生产业务数据、提交、推送或部署。

---

# 当前任务：住宿咨询助手回复核心重构 · 本地实现和离线验证完成

2026-09-25 用户已逐项确认产品边界并回复「开始实施」。本轮执行已确认 Spec，使用合成数据、隔离测试应用和外部接口替身。

依据：[`docs/specs/2026-09-25_guest-assistant-boundaries-spec.md`](../docs/specs/2026-09-25_guest-assistant-boundaries-spec.md)。源码基线 `1300b13`。

- [x] 整理七项已确认产品边界，保留本店知识、有限外查、请求转交和按记录查询进度的范围。
- [x] 复核回复、知识、任务、上下文、outbox 和调试入口；核对现有迁移及项目手册相关章节。
- [x] 完成文件/符号级范围、知识迁移方案、旧行为取舍、失败路径和验收矩阵。
- [x] 纳入用户新增的入住确认目标；核实渠道身份、订单关联与凭证发放的不同边界。
- [x] 用户选择客人确认；补齐确认记录、写入入口、迁移及失效测试范围。
- [x] 用户回复「开始实施」，确认完整 Spec，尤其知识适用范围字段、预订入口调整及任务登记顺序。
- [x] 将关键审查反例固化为最终正文与动作联合验收，先记录红测。
- [x] 实施已确认的本次住宿上下文和变更失效保护。
- [x] 实施知识范围、有效期及管理入口；验证合成存量数据迁移。
- [x] 实施分项证据与回复契约，迁移静态/实时/混合回答。
- [x] 实施请求登记、通知及进度查询，覆盖同步、后台、失败与重复消息。
- [x] 迁移调试、评估及安全改写，删除本次替代的旧判断路径。
- [x] 自审冻结后执行一次全量离线门禁，并分别记录 PostgreSQL、浏览器及未执行的外部验收。

当前本地实现与最终离线门禁已完成。未提交、推送或部署，未写生产数据或调用真实消息/模型/房态接口。

2026-09-26 并行版本兼容：已将用户指出的 1.39.16（`a4b0b13`）安全与承诺回复过时豁免及相关修复整合到当前工作树。此后 main 已继续推进至 `7ca055e`（1.41.0），本轮没有追逐合并后续版本。main 新增 `0028_guest_plaintext`，当前迁移仍基于本分支 `0027`，后续合并必须重新安排迁移链并验证，不能直接上线。

最终验证：`RUN_LIVE_CONTRACT_TESTS=0 .venv/bin/python -m pytest -q --tb=short`：2060 passed、26 skipped、12 warnings（依赖弃用、SQLite 测试连接/线程回收警告，未将其视为已修复）；Ruff 与 mypy（126 source files）通过，`git diff --check` 通过。知识评估 16 项通过；最后专项回归 182 项通过；本地 Chromium 390px 页面完成知识范围/有效期编辑、提交、重新打开并核对回显。数据库路由与迁移使用合成数据；隔离 PostgreSQL 环境未配置，相关用例已接入 CI，当前未执行。下方历史记录不是本次授权。

---

# 原有挂起事项与历史记录

2026-09-08 当天完成并上线的工作单已全部归档，见文末「已完成工作单」。
本文件现在记录**已确认存在、但当前不处理**的事项，供后续会话直接接手。

## 挂起 · 百居易 Webhook 从未接通

**用户 2026-09-08 决定：先留存，不修。**

### 已确认的事实

| 观察 | 值 | 取证方式 |
| --- | --- | --- |
| 健康项 `hostex_webhook` | `never_received` | 生产 `/employee/health`（v1.15.0 起才有这一项） |
| 回调密钥 | **已配置** | 报 `never_received` 而非 `not_configured`，判据见 `RuntimeClientStatus.hostex_webhook_configured` |
| `hostex_webhook_events` 表 | **0 行** | 生产库只读查询 |
| `stay_orders` | 153 笔，全部来自对账轮询 | 同上；`updated_at` 随每轮对账刷新 |
| 端点挂载状态 | 已挂载，只收 POST | `GET https://akros.icu/webhooks/hostex` → 405 |
| 生产整体 `status` | **`degraded`** | v1.15.0 部署后如实反映上述事实 |

结论：**回调配了密钥，但一次都没打通过。** 订单一直靠对账轮询进来，
`services/hostex_sync.py::HostexSyncService.reconcile` 因此是唯一的数据通道，
它的完整性比原审查报告估计的重要得多（见已归档的 F-05）。

### 为什么现在才暴露

v1.15.0 之前健康项叫 `hostex_webhook_sync`，实际读的是
`app.state.hostex_sync_last_success`——一个由**对账轮询**刷新、且在进程启动时
被直接赋成当前时间的心跳。回调从没通过，它照样报 `ok`。正名并接上真实心跳后，
事实浮现。`degraded` 是准确的，不是新故障。

### 三个可能成因，都需要百居易后台或其投递日志才能分辨

1. 百居易侧根本没配置回调地址
2. 配了但打不到 `https://akros.icu/webhooks/hostex`（网络、证书、路径）
3. 打到了但密钥不匹配，被 `HostexWebhookService.verify_secret` 拒绝

### 诊断页现在怎么显示它（v1.15.1 起）

页面会显示「百居易回调接收 · 从未收到」，标注「由这一项引起」降级，并给出
核对回调地址与密钥的处理说明。v1.15.0 时这一项因标签表未同步改名而完全不渲染，
页面只显示降级却看不到原因；该回归已修复。

### 处理时的边界

- **不要向该端点发 POST 做探测**。任何 POST 都是写入尝试，可能造出垃圾事件行；
  `GET` 得到 405 已足以证明路径已挂载。
- 若确定不使用回调，把密钥清空即可：健康项变回 `not_configured` 且不参与降级，
  与 `wecom_contact_sync` 的既有约定一致。那是诚实的表达，不是掩盖。
- 修复后应能看到 `hostex_webhook_events` 出现行，且健康项转为 `ok`。

## 其他挂起事项

### 验证缺口（用户已明确接受）

- **隔离 PostgreSQL 验证未做**。代码审查报告要求「修改了迁移、锁或事务时，另用
  隔离 PostgreSQL 验证事务竞争和迁移，SQLite 结果不能替代」。本轮改了迁移
  （`0025`）、事务（F-01、F-09）和行锁（`with_for_update`），只在 SQLite 上验过。
  本机无 `psql`、无 docker。生产迁移已成功执行，但那证明 DDL 能跑通，不是并发行为正确。

### 受阻于生产数据状态的验收

（2026-09-08 复核：三项条件均未变化，仍然受阻。）

- 永久删除的确认文案：生产 `business_tasks` 无 ARCHIVED 记录（CANCELLED 120、
  EXPIRED 9、PENDING_ASSIGNMENT 2、PENDING_CONFIRMATION 3），删除按钮不渲染。
- 同步过期时的「无记录」标记：需要 `source_stale` 为真才能观察。
- 稳定房间展开内容、维修/可入住色调：`room_operational_states` 仅 2 条且均为
  NOT_STARTED，无稳定、维修或可入住状态的房间。

### 数据与运营

- ~~403 条历史人工跟进提醒未标记已处理~~ **已完成（用户操作，2026-09-08 核实）**。
  生产 `lifecycle_reminders`：RESOLVED 400、CANCELLED 82、SCHEDULED 43、MANUAL_FOLLOWUP 19。
  「待我关注」现为 3 项，全部是真实的业务任务待确认，无提醒项。剩余 19 条
  MANUAL_FOLLOWUP 因派生任务仍在而被正确排除，不是遗留污染。
- ~~历史数据只读盘点~~ **已完成（2026-09-09，只读）**。报告见
  `docs/reviews/2026-09-09_historical-data-audit.md`。五类异常零命中，引用完整性
  干净；唯一信号是 5 条企业微信出站投递失败（wecom_async_13），系统已重试+重写、
  会话已恢复，未静默丢弃。轻微遗留：3 条 `delivery_retry_pending=true` 陈旧未清，
  不影响送达，不需紧急处理。
- ~~多次部署均未做生产备份~~ **已完成（v1.16.0）**。`.stage/remote.sh` 新增部署前
  备份，失败即中止；已在生产实跑并恢复进独立临时库逐表比对验证。

### 本次核实中新发现

- **「待处理任务 49」会被读成积压，实际不是**。生产 49 条 PENDING 全是
  `lifecycle_send`，`available_at` 最早 2026-09-09 01:00、最晚 2026-09-22，
  **0 条已到期、0 条被锁、attempts 全为 0**——是正常的预约队列。
  但诊断页用告警色徽标显示这个数字，和「联网信息查询待确认」是同一类认知问题：
  数字准确，却没有说明它意味着什么。可考虑区分「已到期未处理」与「排期待发」。
- **`external_requests` 已有 69 行**，确认 v1.15.0 的外部调用记录在生产真实写入，
  那张「永远为空的表」已经不再为空。
- `purged_task_marks` 为 0 行：迁移 0025 建表后生产未发生过清除，符合预期。

### 仓库与本机

- ~~`docs/reviews/` 未纳入版本库~~ **已完成（v1.16.0）**。三份报告与证据脚本已入库，
  附 `README.md` 说明它们是某一时刻的观察而非当前事实。
- ~~本机 8010 旧实例~~ **已停止（2026-09-08）**。它由 launchd 托管
  （`com.rin.homestay-bot`，`KeepAlive`+`RunAtLoad`），直接 kill 会被拉起，
  因此已 `launchctl bootout` 并把 plist 改名为 `.plist.disabled`。
  恢复：`mv ~/Library/LaunchAgents/com.rin.homestay-bot.plist{.disabled,}`
  后 `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.rin.homestay-bot.plist`。
  该目录下的数据与 `.env` 未做任何改动。

### 部署工具链：门禁已修，但只活在本机

2026-09-08 修复的两处（改动在 `.stage/remote.sh`，**该文件被 .gitignore 排除，
不在版本库里**，故此处留档）：

1. **就绪探测曾长期形同虚设**。判据写的是 `[ "$r" = '{"status":"ok"}' ]`，
   而 v1.15.0 之后生产健康是 `degraded`（回调从未接通，如实反映），这个条件
   再也满足不了：循环跑满 30 轮、白等 90 秒，然后一声不响地继续往下走。
   现改为判「应用在应答」——HTTP 码 200 或 503 且响应体含 `"status"` 字段；
   连接被拒、超时、反代 502、抛栈 500 都不算应答。等不到就 `exit 1`。
   修复后实测第 3 次探测即通过（9 秒，此前 90 秒）。
2. **重建之后没有任何门禁**。整条链路的 `exit 1` 原本全在容器重建之前，
   之后的健康、状态码、错误计数全是 `echo`，一个都不拦——容器起来就崩，
   脚本照样打印 DEPLOY_OK。新增「部署后门禁」：容器 running、RestartCount 为 0、
   容器包版本等于本次 tag、公网 /health 有应答、公网登录页 200，任一不过即
   `exit 1`。整体降级**不拦**（那是当前合法稳态，拦了就永远发不出版本），
   但会打印一行说明，免得降级被误当成本次部署引入的问题。

两处都用假服务器和桩做过判别性验证：就绪判据对「200 健康 / 503 降级 / 502 /
500 抛栈 / 200 但不是本应用 / 连接被拒」六种情形全部判对；门禁在「容器已重启 /
不在 running / 版本是旧的 / 公网无应答 / 登录页 502」五种情形下都返回 1。

**耐久性问题（待用户决定）**：`.gitignore:29-30` 排除了 `run-deploy.command`
和 `.stage/`。敏感值只在 `run-deploy.command:12-13`（生产主机 IP、root、
SSH 私钥路径）；`.stage/remote.sh` 经核查**不含**主机、账号、密钥或任何凭据，
只有服务器端路径、容器名和公开域名 akros.icu。因此可以只把 `remote.sh` 纳入
版本库而继续排除 `run-deploy.command`，一行 `!.stage/remote.sh` 即可。
不改是安全优先，改则备份与门禁逻辑不再只存在于一台机器上。

### ~~第三份审查报告~~ 已全部实施（v1.16.0 + v1.17.0）

`docs/reviews/2026-09-08_deployed-usability-audit-report.md` 的 UX-01～11 全部完成：
UX-07 在 v1.16.0，其余十条在 v1.17.0。四项范围决策由用户一次性确认，实施细节与
证据见 CHANGELOG 的 1.17.0 条目。

## 生产验收结果（2026-09-09，v1.17.0 已部署）

用户授权「开始生产验收」，范围限定为**可逆且无外部副作用**的项。

### 生产数据现状（只读取证，限制验收范围）

- 员工只有 1 个 ADMIN，无 STAFF；任务无 assigned/in_progress/pending_inspection，
  无已归档任务；审批表为空；房间仅 2 间且均 NOT_STARTED。
- **无手动建任务的 UI 路由**——任务只从百居易/生命周期派生，因此没有可丢弃的
  合成对象；写路径要么动真实记录，要么裸写 DB（后者不做）。

### 已完成（只读，真实站点字段核对）

| 项 | 生产实证 |
| --- | --- |
| UX-02 | 任务 #554 详情 2 个表单均带 return_to，值含 status_filter 与 page |
| UX-05 | 客户详情默认无记忆/摘要区，五标签在 |
| UX-06 | 账号页有「返回工作台」→ /employee/admin |
| UX-10 | 知识页表单 return_to 跟随当前视图（page、enabled）|
| UX-11 | 凭证密码 maxlength=128，无 256 |
| UX-07/08/徽标 | 清空开关、外部调用表、「排期待发」均已生效 |

### 已完成（写路径，真实提交且已还原）

- **UX-05**：客户 #1 add→remove 标签「测试专用号」。提交后落到
  `/employee/customers/1?tab=overview`（对应标签页，非裸 URL），标签保存生效；
  取消后 DB 直查确认客户 #1 仍为零标签，全链净变化为零。企业微信客户同步未配置，
  无对外副作用。

## v1.18.0 手动建任务 + 连带生产验收（2026-09-09，已部署）

新增管理员手动建任务后，UX-01 与归档/永久删除流不再阻塞——用它自造可丢弃对象验完即销毁。

- **手动建单**：生产建成任务 #561（maintenance，指派给管理员→已分派），跳转新任务
  详情、描述可见。端到端通过。（注：`data-confirm` 的 `window.confirm` 在自动化
  浏览器默认取消会拦下提交，需覆盖后再提交——真实用户点确认即可。）
- **UX-01 第一部分（具体错误文案）**：待检查态直接 POST /561/ready（无证据）→ PRG
  后页面显示「保洁检查清单尚未全部完成」，通用文案「任务操作未完成」不出现。
- **UX-01 第二部分（隐藏必然被拒的按钮）**：待检查且缺证据时，ready 表单不渲染，
  改显「补齐后才能确认可入住」+「去补齐」锚点。
- **归档/恢复/永久删除详情流**：取消→归档（出现「从归档恢复」+ 永久删除表单）→
  永久删除。DB 直查：task 561 已消失、MANUAL 来源任务 0、验收描述任务 0，净残留
  为零；建单审计 1 条按设计保留（purge 保留审计）。

以上三项此前列为「阻塞于生产数据状态」，现已解除。

### 阻塞于生产数据状态（非拒绝，是条件不具备）

- UX-01（缺证据被拒）：无 pending_inspection 任务，且只有 ADMIN 无 STAFF。
- UX-03（零任务房间）：无到店/离店房间。
- UX-09（审批降级）：审批表为空，且需注入 Hostex 失败——不在生产做。
- 归档/永久删除详情流：无已归档任务。
- UX-02/04/10 的**提交回环**：会改真实任务/房态/知识记录且难干净还原，用户选择
  不动真实数据；以集成测试（POST 回环 303→Location 精确匹配）+ 上述只读字段
  实证为验收依据。

### 明确不做（需单独授权，本轮不在范围）

- UX-09 真实确认下单：创建真实百居易订单与金钱承诺。
- UX-06 真实改密：生产仅此一个 ADMIN，改错会锁死账户。
- 真实客人/员工消息发送。

**未覆盖的验收**：报告中标为「生产 U」的项（真实下单、真实凭证替换、真实照片
存储）仍未在生产验证，本轮一律用合成数据与本地复现，未代做生产写操作。

## v1.19.0 房态与本地流程分清（2026-09-09，已部署 + 生产核对）

实施 `docs/reviews/2026-09-09_room-status-clarity-review.md` 的展示层，并纳入用户
补充的营业节奏与规则。生产真实数据核对：标题「入住安排」、7 间房一屏无折叠、
今日到店/离店房显示客人名+计划条、住宿期内无计划条、无订单房无名、辅助统一
「本系统准备情况：未确认」。

- 报告 §1 七个问题全部处理（主状态做订单事实、辅助记录降为未确认、近期空置改口径、
  首页当前房态改名、房态下拉改「调整本系统记录」、零任务不再说未生成）。
- 用户规则：到店即算上一位退房、今日仅退房过15点默认已退房进入下一轮、同一客人
  连续订单为续住、checkout_observed_on 才算已核验退房、同步过期一律待核实。
- 客人名显示在主状态与日期旁（投影扩客户号/名/实际退房日期）。真名只在生产后台，
  提交/截图一律合成名。
- 计划节奏条 12/15 点高亮当前时段，焦点重获且跨边界时只重新 GET 只读页。
- 展示层，无新增数据库字段/枚举。

**用户决定（2026-09-09，收尾）：延迟退房由管理员操作判断，暂不建「实际事实」层。**
不新增延迟退房到具体时刻、真实到店/退房事实的写回入口与 Hostex 事件跟踪。
诚实边界：因系统不跟踪延迟事实，某房实际获批延迟到晚于 15:00 时，页面在 15:00 后
仍按默认显示「按计划已退房」——这是已接受的取舍；管理员用「调整本系统记录」控件或
自行判断处理。若将来要让页面反映真实延迟/到店，再单独定事实来源后重启该层。

## v1.20.0/1.20.1 住宿条时间轴与订单绑定倒计时（2026-09-09，已部署+生产核对）

实施 `docs/specs/2026-09-09_room-stay-timeline-countdown-spec.md`。只读展示，无迁移/
依赖/外部调用/状态机改动。生产真实数据核对：入住安排标题、11 条倒计时实时计算、
11 条住宿条、22 个客户链接、周转间隔 3 小时、旧孤立姓名已移除、375px 无整页溢出。

### A01–A20 覆盖

- 自动化覆盖：A01/A02/A03/A04/A07/A09/A10/A12/A13（unit `test_room_events`/
  `test_admin_operations_service`）；A04/A05/A06/A07 倒计时格式（browser
  `test_admin_interactions` countdown 组）；A17 无溢出（本地 390 + 生产 375）；
  A20 全量 1523 passed。
- 结构性保证（未各写独立断言）：A11 客户链接三态（stay_guest 宏）、A15 不解析
  LATE_CHECK_OUT（根本不读任务正文）、A18 无 JS 保留绝对时间/链接/区间、
  A19 Jinja 自动转义。
- A14 同步过期事件注记：v1.20.0 遗漏，v1.20.1 补上并加集成断言。
- 未自动化（逻辑已实现，靠代码审查）：A08 跨午夜/长开/恢复单次刷新不叠定时器、
  A16 未保存表单跨节点只提示不刷新——均由单个页面级 setInterval + visibilitychange +
  dirtyForms/showStaleHint 实现，未写端到端计时测试。

### 明确未做（Spec 划定，非漏项）

延迟退房到具体时刻、客人 ETA、真实到店/退房事实写回入口——无可信数据来源，本次
不显示推断值、不新增审批/录入。真实姓名未进入任何提交文件或截图。

## v1.21.0 房间日期网格视觉优化（2026-09-09，已部署 + 生产核对）

实施 `docs/specs/2026-09-09_room-calendar-visual-optimization-spec.md`。日期标题下堆
圆胶囊 → 连续可对齐房间日历。只读展示，无迁移/依赖/API/拖拽/审批。

- 几何（§6）：住宿条按计划 15:00/12:00 半天边界映射为相对内容宽度百分比，日期头与
  轨道共用同一坐标系精确对齐；非重叠订单复用轨道（稳定扫描分配），不再逐单换行成
  楼梯；真实重叠才分轨 + 「时间重叠，需核对」；异常区间不伪造几何。
- 视觉（§5）：白底细边框、双行日期头（跨月首日显月）、今日整列底、日期竖线、6px 圆角
  矩形条、按计划态语义配色（对比度实测 8.0/8.5/6.9/9.9/4.55/6.05:1 均≥4.5）、整条 44px
  原生客户链接、单一横向滚动容器、「查看本房间行程列表」折叠。
- V01–V16：几何/轨道/异常有单测（`test_timeline_geometry.py`），模板状态/空态/键盘有
  集成与浏览器测试，对比度实测记录；全量 1531 passed。
- 生产真实数据核对：7 个日历模块、语义齐全、无旧标记残留、整页无横溢。
- 过程教训：改 CSS 曾用过宽删除区间误删无关规则，已还原并改为逐块精准删除。

## 已完成工作单（2026-09-08）

| 版本 | 内容 |
| --- | --- |
| 1.10.1 | 批量操作按用户看见的范围执行；分派表单回填；手机端表格不再整块消失 |
| 1.11.0 | 任务队列与附加筛选分层；房态时间轴宽度与可信度；稳定房间展开；徽标语义统一 |
| 1.11.1 | 后台视觉打磨：中性色阶归一、语义色 token、消除白卡套白卡 |
| 1.12.0 | 「待我关注」每一项都可处置；任务每个状态都有可落下去的动作；计数收敛单一来源 |
| 1.13.0 | 代码审查九项发现 F-01～F-09 全部修复（含迁移 `0025_purged_task_marks`） |
| 1.14.0 | 前端运营精简三阶段：确认文案跟随动作、保留工作上下文、工作台整合、下一步带去向 |
| 1.14.1 | 工作台与房间视图对来源可信度给出一致结论 |
| 1.15.0 | 外部调用留下可查记录；健康检查不再用对账心跳替 Webhook 作证 |
| 1.15.1 | 修复降级项在诊断页被静默丢弃；每项异常给出含义、处理方法与去处 |

两份审查报告的实施决策与证据记录在各自版本的 CHANGELOG 条目中，不在此重复。

## 房间卡片重设计（2026-09-10，用户已回复开始）

- [x] 核对模板、日期几何及倒计时；补入取消横向滚动要求。
- [x] 实施紧凑卡片、独立分轨、纵向日期分段及原生展开。
- [x] 验证日期几何、安全回归及桌面／手机布局；不提交、不部署。
  4 个相关测试文件合计 76 passed；Ruff、JS 语法与 diff 检查通过。合成数据本地页面核对桌面与 390px 手机，日期模块无横向溢出。未做生产验收。

## v1.23.0 接手部署（2026-09-10）

Codex 只跑了 4 个相关测试文件，全量套件里 `test_admin_assets.py` 两条守护是红的：
两条守的都是 v1.22.0 的旧机制（日期列 `minmax(104px)` + 横向滚动、`--cal-axis`
变量），机制已被纵向分段取代，不是真回归。守护改绑新机制而非删除：

- [x] `test_narrow_room_cards_switch_to_the_short_date_segment`：守住
      `container-type` → 容器查询 → 宽/窄段长这条链路。掉任一环，7 列会静默挤进
      窄卡片——正是「格子完全不可读」的原始根因。
- [x] 网格线对比度守护不再锁定变量名，改为「凡是 `--cal-*` 线条变量都要 ≥1.2:1」。
- [x] 三条回归（去掉 container-type / 段长扩到 18 / 线条调成 #F1F5F9）逐一验证能被抓住。
- [x] 全量 1534 passed、15 skipped；Ruff、mypy 干净。
- [x] 合成数据实测 1440 与 390 两档：`scrollWidth == innerWidth`，日期列最窄
      190px / 107px，无横向溢出。

## v1.23.1 三项收尾（2026-09-10，用户授权解开设计令牌）

- [x] ① 令牌：房间卡片段内 27 处字面色归位。#596579→--muted、#e1e5ed→--line、
      #f5f6fa→--surface-sunk 等属邻近漂移，直接替换；#3448a5 是另起的第二套强调
      色，统一收回 --primary。日历四档条色改用 color-mix 挂主色，仅保留 4 个
      回退值作为唯一声明缝。日期头与轨道之间恢复 --line-strong 一档轴线。
- [x] ② 跨段延续：段边界切开的同一笔订单，两段标注「同一笔，接上段／续下段」；
      title 与 aria-label 共用同一句，超窗（更早开始／延续更晚）措辞与跨段分开。
- [x] ③ 去掉 .cal__scroll 的 tabindex 与随之失效的 :focus-visible；role 与
      aria-label 保留。集成测试里那条「时间轴会横向滚动」的断言同步改绑新事实。
- [x] 六条回归逐一先红后绿；全量 1538 passed，ruff、mypy 干净。
- [x] 桌面 1440 与手机 390 重新实测：无横向溢出，日期列最窄 190px / 107px。

## v1.23.2 日期段等高（2026-09-10）

- [x] 实测定位：日期栏本身三段都是 45px，不一致的是轨道高（176/176/88），
      根因是 --rows 取该段可见条数。
- [x] --rows 下限改为 3；--preview-rows 从模板 style 移回 .cal__segment（它是
      设计常量而非每段数据），值固定为 3；折叠阈值 4 → 3。
- [x] 新增等高守护，先用真实旧行为确认能抓住（264/88/88，各段笔数 3/1/1）。
- [x] 全量 1539 passed；ruff、mypy 干净；手机三段轨道高实测 264/264/264。

## v1.24.0 陈旧「重试在途」标记收敛（2026-09-10）

- [x] 更正：诊断页「待处理任务」徽标拆分在 v1.17.0 就做完了（`pending_due_count`
      拆成「已到期待处理」告警与「排期待发」中性），此前列成待办是照抄了 9/8 的
      旧笔记未核代码。本轮只做 delivery_retry_pending 一项。
- [x] 生产只读取证（不取正文）：三条为消息 52、55、105。55/105 的改写已被受理；
      52 的改写失败，但那次失败已在改写消息 53 上通知过员工（notified=true）。
      三条都是簿记问题，不存在漏通知。`guest_delivery_failure_compensate` 从未入队。
- [x] 根因：闩锁只在 force=True 的终态补偿里清，两条正常出口都没清。
- [x] 修复 `_settle_retry_origin`，接在「重试被受理」与「失败已通知」两处。
- [x] 迁移 0026 收敛存量；离线 SQL 模式跳过（数据迁移需读现有行，生产走在线
      `alembic upgrade head`，见 deploy/start.sh）。
- [x] 五条新测试全部先红后绿；全量 1544 passed，ruff、mypy 干净。

## v1.25.0 未送达看板（2026-09-10）

- [x] 定位边界：诊断页看状态、待关注要人做事。看板放诊断页，唯一要人接手的
      「无人知晓」一档在那里直接告警并给处理方法，不另开页面。
- [x] 按投递链计数而非消息行——生产 5 条失败消息实为 4 次未送达。
- [x] 仓储 `delivery_failure_rollup`：JSON 取值用 SQLAlchemy 下标语法，
      PostgreSQL 走 `->>`、SQLite 走 `json_extract`，一份代码两个方言；
      limit 护栏防表增长后全表扫描，取满置 truncated 并在页面如实说明。
- [x] 投影只含编号/阶段/次数/错误码/时间，正文与客户身份不进视图模型，
      并用一条断言锁住 DeliveryChain 的字段集合，新增字段必须重审边界。
- [x] 四条守护逐一先红后绿。其中「已了结也用告警色」第一次没红——原断言只
      守住了 alert 没守住徽标，补成按投递段落判 badge--danger 后才红。

## v1.26.0 投递失败可诊断性（2026-09-10，真实微信号验收驱动）

- [x] 验收发现：天气问答被 wecom_async_13 拦截 → 改写用兜底 → 重发受理 → 通知管家。
      客人只收到一条（手机截图确认），无重复。看板从 4 条链变 5 条，实时记录到。
- [x] 改写兜底原因落库（此前 25 种拒绝理由被 except 整个吞掉）。
- [x] 被拦正文结构快照，绕开 7 天保留期的证据销毁；只记形态不记正文。
- [x] DeepSeek 传输层记账，含异常路径；台账不取查询串。
- [x] 实现中踩到并修复：提前把 metadata 赋回 message_metadata 会让二者变成同一
      对象，JSON 列不跟踪原地修改，本函数后续元数据全部静默不落库。已由既有两条
      测试抓住，并补了一条端到端落库断言。
- [ ] 未决：wecom_async_13 的根因（格式 vs 联网）仍需一次区分性测试。本次三项
      正是为了让下一次失败能被直接查清，而不必依赖现场复现。

## v1.27.0 联网来源名（2026-09-10）

- [x] 官方文档确认 fail_type 对照：4=会话超48小时、5=会话已关闭、10=用户拒收、
      11=无成员登录、12=消息类型被禁、13=安全限制。代码里 13 触发安全改写的假设
      成立，此前全仓无任何依据记录。
- [x] 根因：_source_display_name 顺序反了，机构名表只在标题为空时才查。
- [x] 域名优先 + 标题需通过「能否当机构名念」判据；长度上限按语种分开。
- [x] 实现中一次自我纠正：12 字上限是中文标定，误杀了英文机构名，被既有测试抓住。
- [ ] 未决：第 1 项（wecom_async_13）根因仍未证实。证据是两次被拦的回复都带来源
      句、两次通过的都没有，但「行数」与「来源句」在天气路径上仍然绑定。下一步用
      一次真实天气提问验证：若通过则闭环，若仍被拦则来源句被排除。

## v1.28.0 去掉来源列举（2026-09-10，用户选 A）

- [x] 六条样本完美分离：110/117/120 带来源句全被拦，113/115/121 不带全送达。
      120 与 121 是同一条消息的严格前缀关系，接近受控对照。
- [x] 页脚只保留查询日期与时效提醒；仍要求确有搜索来源。
- [x] 删除机构名映射与标题判据（v1.27.0 引入，随本次改动成为死代码）。
- [x] 自查抓到：页脚句读变化导致 split_tourism_reply 拆不出收尾，改写器会把收尾
      当正文。模式改为来源子句连同前置逗号可选，兼容存量正文。
- [x] 补陈旧来源过滤的行为级测试——它原先唯一的覆盖是页脚点名，本改动会让它归零。
- [x] 已验证闭环（消息 123，2026-09-10 22:00）：372 字、无来源句、accepted，
      无改写无兜底无管家通知。七条样本判据完美分离——带来源句 3/3 全拦，
      不带 4/4 全过。wecom_async_13 根因确认为该固定句式触发企业微信安全限制。
- [x] 判据精确化：123 正文含「据武汉市气象台预报」仍通过，说明被拦的是
      「主要参考了X等公开信息」这个固定句式，而非「提及来源」本身。

## 待办：机器人编造民宿设施（2026-09-10 真实问答发现）

消息 123 出现「民宿这边：大堂备有薄外套和雨伞，需要随时说；房间已换秋被，觉得凉
可再加一床。」——知识库里没有这些事实，是模型自行编造的**具体设施断言**，客人可能
据此下楼索要。消息 115 也有类似苗头（「我看看当天能不能先寄存」「我好安排钥匙或
门锁信息」），但那还只是含糊承诺，这条是事实性断言。

**已修复（v1.29.0）**。机制一直在链路上（deepseek_client.py 的联网正文清洗），漏的是
判据形态：只认自称词。新增「场所 + 供应/状态动词」判据。真实数据对照：四条生产回复
中三条一字未删，问题那条只删去编造的一句。

## 待决：模型无视已注入的订单上下文（2026-09-10 真实问答发现）

消息 126「我明天下午三点左右到」→ 127「您好，明天下午三点左右到没有问题的。想问
一下您预订的是哪套房源、入住日期和大概几位呢？我这边先帮您确认一下安排。」

**先更正一个曾经的误判**：最初怀疑是订单上下文没注入。实测复现
`load_model_context` 的订单查询后确认：订单 64（《春和景明》8/14–16、status
`crm_test`）确实在上下文里——`crm_test` 不在排除列表。**上下文没丢，是模型没用。**

三个问题：

1. **模型无视已注入的订单**，仍追问「哪套房源、入住日期」，而这些正在它手里。
2. **拿着事实不做核对**：订单是 8/14–16，客人说「明天」（9/11），相差近一个月，
   模型没发现矛盾，反而先答「没有问题的」。
3. **空头承诺**：「我这边先帮您确认一下安排」——任务 0、审批 0、提醒 0、无管家
   通知，没有任何人知道要确认什么。

补充事实：该客户 `customer_context_summaries` 的短／长摘要各仅 5 字符（近乎为空），
`customer_memory_items` 0 条。可用上下文只有那 1 条订单，但它足以发现日期矛盾。

1、2 是模型行为问题，过滤器补不了。可选方向：提示词要求先核对已知订单（无确定性
保证，难验收）；或由系统解析客人提到的日期与订单比对后给出硬提示（可靠，但需要
日期解析，是个真功能）。3 可确定性处理：承诺了动作而系统零任务，要么改文案要么
真建任务。

**结论（2026-09-10 复现验证后）**：

- 问题 1「模型无视订单上下文」**不成立，撤销**。唯一那条订单是 8/14–16、已经过去，
  客人说「明天到」与之矛盾；模型不能假设客人指的就是那条旧单，追问「您这次是几号
  入住」恰恰是正确处理，消息 129 还明说了「我先跟您核对一下」。此前四次判断
  （上下文丢了／模型不知道日期／该加提示词／无视上下文）全部被证伪，根子相同：
  看到现象就推断原因，没有走完链路。要验证「会不会无视**有效**订单」需要一条日期
  覆盖明天的订单，属生产写入；为验证一个尚未观察到的问题去造生产数据不划算，暂不做。
- 问题 2「空头承诺」**已修（v1.31.0）**，127 与 129 两条复现消息均正确处理。
- 问题 3 B 组升级分支仍待验收。

## B 组升级分支验收完成（2026-09-10）

| 场景 | 路径 | 值班人通知 | 调模型 | 任务/客诉 |
| --- | --- | --- | --- | --- |
| 转人工 | 高风险固定文案 | 文本 | 0 | 0 |
| 图片 | 同上，非文本未被忽略 | 文本 | 0 | 0 |
| 客诉 | 安抚 + 分析 | **卡片** | 1 | 客诉记录 3 |
| 紧急 | 安全指令 | 文本 | 0 | 0 |

三个正面结论：高危场景完全不调模型（4–7 秒响应，且不会因模型异常答错安全消息）；
值班人通知按场景分级（客诉是可操作卡片）；客诉草稿必须人工点发送（审计
`complaint.send`），AI 不会自动回复投诉客人。

发现并修复的安全缺陷见 v1.32.0。遗留痕迹：客诉记录 3 只能 cancel 不能删；
会话 1 仍为 HUMAN_ACTIVE（单向闩锁，无回退路径）。

## 2026-09-11 Codex 审查修复（用户已回复“开始修复”）

实施依据：本轮审查发现请求级 CustomerAdminService 实例无法保存跨请求冷却；用户确认修复并执行列出的局部精简。

- [x] 冷却回归：tests/integration/test_customer_repository.py 经 SessionCustomerAdminService 的独立事务复现重复入队；覆盖按客户隔离、十分钟边界及回滚。
- [x] 冷却实现：repositories/customers.py 锁定未合并客户并读取最近 customer_context_refresh 作业创建时间；services/customer_admin_service.py 移除实例字典，在同一事务校验后沿既有队列入队。复用现有表，不增加迁移；生产 PostgreSQL 客户行锁串行化同客户请求。
- [x] 等价收敛：repositories/context.py::_save_memory_candidates 合并重复冲突状态写入；customer_memory_policy.py 去除恒真条件；templates/customers/detail.html 去除恒真包装、纠正审核说明；integrations/tourism.py 删除未使用 logger；emergency_service.py 与上述函数缩短历史叙述注释，保留职责及安全约束。
- [x] 最终验证：相关单元/集成测试、Ruff、mypy、差异自审；不调用真实模型/业务接口，不提交、不部署。SQLite 验证持久化与事务，不作为 PostgreSQL 并发行锁验收。

验证结果：跨请求红测确认旧实现不会拒绝重复请求，修复后通过；记忆冲突四种组合在提交前实现及当前实现均通过。最终相关测试 357 passed（1 条既有 Starlette 弃用警告），修改文件 Ruff 通过，mypy 133 个源码文件通过，git diff --check 通过。业务源码净减少 47 行。未跑全量及 PostgreSQL 并发/生产验收：本次按受影响路径验证，SQLite 只证明跨事务持久化和入队失败后的重试行为。

## v1.35.1 发布（2026-09-11，用户授权提交、推送、部署）

- [x] 更新 pyproject.toml 与 CHANGELOG.md，范围为本轮修复。
- [x] 发布验证：1600 passed、15 skipped、17 warnings；真实外部契约未启用；Ruff 与 mypy（133 个源码文件）通过。
- [x] 在隔离 PostgreSQL 数据库中验证客户行锁串行化、重复拒绝及事务回滚后可重试；临时数据库已删除，未运行业务 worker。
- [x] 核验生产基线：源码 dd2297a，版本 1.35.0，迁移 0026_settle_retry_latch；诊断 revision 2，百居易回调从未收到导致既有 degraded。
- [x] 完整受限权限备份：源码、.env、私有上传及 PostgreSQL custom dump；356 个转储条目，备份文件权限 600。

发布顺序：最终 Ponytail 审查 → 提交并推送 main / v1.35.1 → 仅替换 API → 核对版本、迁移、PostgreSQL 连续运行、健康与登录页面。提交后操作及验收结果记录在本轮会话与受忽略的 .stage 发布日志，避免为记录发布结果再产生一个未部署提交。

## YuMi Windows / Android 客户端（2026-09-12，用户已回复“开始”）

实施依据：`docs/specs/2026-09-12_windows-android-client-spec.md`（R2）。源码基线 `ec74610`。
用户决策：授权在本机安装全套构建工具链；Windows 侧标为未验证，先推进 Android 与共享代码。

### 阶段 A：工具链和双端技术验证

- [x] 复核工作区、AGENTS.md 与 Spec 作用域；核对构建机器条件。
      结论：主机 macOS arm64，Rust、JDK、Android SDK/NDK 全部缺失，无 Windows 构建环境。
- [x] `clients/yumi/tests/webview_fixture.py`：标准库 HTTP fixture，覆盖登录重定向、一次性 CSRF、
      带计数的 POST 与 PRG、inline 私有图片、失效会话返回 200 登录 HTML、403、外域重定向、
      中断传输、中文文件名上传、取消选择、格式拒绝、自动外跳、target=_blank、慢响应、业务 500。
      验证：22 项场景全部通过（scratchpad/verify_fixture.py）。
- [x] `clients/yumi/src-tauri/src/lib.rs`：导航策略 `classify_navigation`、`classify_url`、
      `is_exact_local_error_page` 及 14 个单元测试。**尚未编译，等工具链就绪后运行。**
- [x] Rust 侧工具链：rustup 1.29.1（Homebrew）+ Rust stable **1.98.1**，tauri-cli **2.11.4**。
      `rust-toolchain.toml` 已锁定 1.98.1 与 aarch64-linux-android target。
- [x] JDK 17 与 Android SDK/NDK 全部就位并锁定版本：
      JDK **Temurin 17.0.20.1**、cmdline-tools 12.0、platform-tools 37.0.1、
      platforms;android-36、build-tools **35.0.0**（AGP 8.11 实际要求）与 36.0.0、
      NDK **27.3.13750724**(r27d)、Gradle **8.14.3**、AGP **8.11.0**、Kotlin 1.9.25。
      每个产物都比对官方校验和后才使用（JDK 对 Adoptium API SHA256；
      SDK/NDK 对 Google repository2-3.xml SHA1；Gradle 对官方 .sha256）。
- [x] 最小 Tauri 共享工程建立并编译通过。实测 **tauri 2.11.5**（与 Spec 7.1 假设一致）、
      tauri-build 2.6.3、wry 0.55.1、tao 0.35.3、url 2.5.8。
      `cargo fmt --check`、`cargo clippy --all-targets -- -D warnings`、`cargo test` 三项通过，22 个单元测试。
- [x] 导航策略按 Spec 5 重构为「允许来源 = 编译期入口 URL 的来源」，不再硬编码主机名：
      `classify_url_against` 为可测核心，先拒用户信息、再判同源、最后按外部链接处理。
      测试地址只经 `test-backend` 特性 + 编译期 `YUMI_TEST_ENTRY` 注入；
      已实测缺该变量时编译失败，正式构建因此不可能含测试地址（A14 的实现手段）。
- [x] **运行验证（macOS/WKWebView，开发态）**：测试构建加载隔离 fixture，
      入口指向 `/autoredirect`，fixture 日志确认收到 `GET /autoredirect -> 302`，
      客户端日志确认 `http://127.0.0.1 -> AllowInApp`、`https://example.com -> ConfirmExternal`。
      证明 `on_navigation` 对首次加载与重定向都会触发，且无用户手势的自动外跳被拦住。
      **此项不构成 Windows(WebView2) 或 Android(Android WebView) 验收**，macOS 不是交付平台。
- [x] capabilities 隔离：`src-tauri/capabilities/` 目录不存在，配置 `"capabilities": []`，
      未注册任何 invoke 命令，`withGlobalTauri: false`。Android 生成工程建立后需复查是否被模板重新引入。
- [x] **Android release APK 构建成功**，产物校验通过：
      applicationId `icu.akros.yumi`、versionName `0.1.0`、versionCode 1000、
      `minSdkVersion=29`、`targetSdk=36`、`native-code` 仅 `arm64-v8a`、
      `usesCleartextTraffic=false`、**无 debuggable**、
      权限仅 INTERNET（无存储/相册权限，符合 F-04 第 4 条）、
      包内检索不到测试地址而正式入口在 so 内（A14 双重保证成立）。
- [x] 按 Spec 修正生成工程中两处不符（都落在可维护、非生成的文件）：
      `app/build.gradle.kts` minSdk 24 → **29**（Spec 第 1 节 Android 10+）；
      `AndroidManifest.xml` 补 `allowBackup="false"` 并新增
      `res/xml/data_extraction_rules.xml`、`res/xml/backup_rules.xml`
      排除云备份与换机直传（Spec 第 5 节禁止备份迁移认证数据）。已重建 APK 复验生效。
- [ ] 测试构建验证登录、首次改密与普通 GET 导航（需真机或模拟器；当前两者都没有）。
- [ ] 实测带会话的私有图片保存、上传取消、确认对话框与 Android 返回事件。
- [ ] 核对 Spec 第 7.1 节各能力在锁定版本的公开接入点，记录实际符号与平台代码路径。

退出条件：Android 侧关键平台能力有运行证据；Windows 能力标为未验证，不进入“两端技术验证通过”状态。

### Spec 7.1 平台接入点核对结果（Tauri 2.11.5 实测，读代码所得，尚未运行验证）

生成的 Kotlin 位于 `gen/android/app/src/main/java/icu/akros/yumi/generated/`，
该目录被 `app/.gitignore` 的 `/src/main/**/generated` 忽略，每次构建重新生成，
因此不能修改其中任何文件；可维护的适配点只有 `MainActivity.kt`、
`app/build.gradle.kts`、`AndroidManifest.xml` 与 `res/`。

| 能力 | 实测结论 |
| --- | --- |
| 导航策略 | **两端共享**。`RustWebViewClient.shouldOverrideUrlLoading` 与 `RustWebView.loadUrl` 都调用 `Rust.shouldOverride(id, url)`，即 Rust 侧 `on_navigation`。已写好的 `classify_url` 在 Android 上同样生效，无需另写一套。Spec 7.1 把 Android 导航当作独立未知项，实际比预期好。 |
| 新窗口 | `RustWebView` 只设了 `javaScriptCanOpenWindowsAutomatically = true`，**未启用 `setSupportMultipleWindows`**，wry 也**未实现 `onCreateWindow`**。在该配置下 Android WebView 会把 `target=_blank` 当作同一视图内的普通导航处理，因而落入上面的共享策略。Spec 7.1 担心的「`on_new_window` 不支持 Android」不构成缺口，但**此结论来自读代码，必须真机/模拟器复验**。 |
| 返回键 | `WryActivity.handleBackNavigation` 是 `open val`、`onWebViewCreate(webView)` 是 `open fun`，`MainActivity` 可直接覆盖，**不需要 fork 框架**。但默认实现是 `canGoBack() → goBack()` 无条件回退历史，与 Spec F-03「不得走会重放 POST 的回退路径」冲突，**必须覆盖为 false 并自行实现**。 |
| 文件选择 | `RustWebChromeClient.onShowFileChooser` 已完整实现（含权限请求与 ActivityResult 生命周期），F-04 上传侧可直接复用。 |
| 网络错误 | `RustWebViewClient.onReceivedError` 存在且区分 `isForMainFrame`，可用于 F-05 的整页错误判断，不会被子资源错误误触发。 |
| 下载 / 长按保存 | wry **未设置 `DownloadListener`、未占用长按与命中测试**，这三个接入点在 `onWebViewCreate` 中完全空闲，F-04 的「保存图片」可在此实现且不与框架冲突。平台 `CookieManager` 可用（wry 自身也在用），满足 F-04 第 2 条「只从平台 Cookie 管理器读取」。 |

**一个必须记住的约束**：`RustWebChromeClient` 与 `RustWebViewClient` 都是 Kotlin 默认的 `final` 类，
**无法继承**。若将来确需改写其行为，唯一受支持的路径是在 `onWebViewCreate` 里用委托包装，
不能靠继承，也不能改生成文件。

### 阶段 A 已发现的事实（影响实现，需并入后续 Spec 修订）

- 私有附件不带 `Content-Disposition`：`routes/private_files.py::download_private_file` 与
  `routes/properties.py::download_property_qr` 均以 `filename=None` 构造 FileResponse，
  只设置 `media_type`、`Cache-Control: no-store`、`X-Content-Type-Options: nosniff`。
  因此原生“保存图片”拿不到服务器给定文件名，必须自行从 URL 末段与 Content-Type 推导，
  并按 Spec F-04 第 5 条清理路径成分与危险字符。Spec 第 2 节未记录这一点。
- HTTP 头只能是 latin-1，中文文件名无法直接放进 `Content-Disposition`；
  真实后台回避该问题的方式正是不发该头，客户端不应假定能从响应头取到中文名。
- 构建环境事实（需写进 INSTALL/交接说明）：本机默认源极慢（adoptium 约 60 KB/s、
  dl.google.com 约 34–546 KB/s、ghcr.io 直接 `HTTP/2 PROTOCOL_ERROR`），
  国内镜像快 45–120 倍。Gradle 的 JVM **不读 `HTTP_PROXY` 环境变量**，
  必须用 `GRADLE_OPTS` 传 `-Dhttp(s).proxyHost/Port`，否则在依赖解析处静默挂死。
  本次用会话级 `GRADLE_USER_HOME` + init 脚本换镜像，
  未修改用户全局 Gradle 配置，也未把镜像地址写进生成工程，可复现性不受影响。
- 安装 Android SDK 必须接受 Google SDK 许可协议，已在用户授权「安装 Android SDK + NDK」
  的范围内代为接受，许可文件位于 `$ANDROID_HOME/licenses`。

### 阶段 B / C

按 Spec 第 8 节执行，阶段 A 退出条件满足后展开。

## Android 实测问题修复（2026-09-13，用户已回复「开始实施修复方案」）

实施依据：`docs/specs/2026-09-13_android-field-test-fixes-spec.md`。

### 先核对 Spec 对交接文档的三处纠正——全部成立

- [x] **返回键：我的交接结论是错的。** `generated/TauriActivity.kt:35` 有
      `override val handleBackNavigation: Boolean = false`，Wry 默认的无条件 `goBack()`
      并未生效。此前只读了 `WryActivity` 就下结论，漏了中间这层。相关推断作废。
- [x] `.topbar` 确为 `rgb(255 255 255 / 82%)` + `backdrop-filter: blur(12px)`，
      顶部内容透出由半透明背景解释，不是 z-index 错误。
- [x] `_calendar_segments` 确实把 `--rows` 取成 `max(条目数, 3)`；宏只有 2 个调用方
      （`room_timeline` 内的 wide/compact 两处）。

### R-01 系统栏 / 刘海 / 键盘（已改，待真机验证）

- [x] `MainActivity.onWebViewCreate`：安全边界改为 systemBars 与 displayCutout
      **逐边取最大值**，IME 与底部栏同样取大值而非相加（避免双重补偿）；
      每次由 inset 重新赋值不累加；补 `ViewCompat.requestApplyInsets` 解决首次派发时序。
- [x] **真机验证：padding 方案被证伪，已改为 margin 并验证通过。**
      设备 vivo V2502DA / Android 16 (API 36) / WebView 151 / density 3.5 / 手势导航。
      - 证伪证据：`setPadding(上 140)` 后诊断页 `innerHeight` 仍是 800 CSS px
        （= 2800 物理 px ÷ 3.5，整屏高度），`visualViewport.offsetTop` 为 0，
        顶栏仍被状态栏压住。padding 没有缩小网页视口。
      - 改 margin 后：`WebView 屏幕坐标 0,140`、`宽高 1260×2660`、
        `innerHeight 760`、`避让方式 margin`、`父容器 ContentFrameLayout`，顶栏完整可见。
      - 键盘避让：弹出时 `WebView 高 1614`、`边距 上 140 / 下 1046`，
        验算 2800−140−1046=1614 吻合，且为单次补偿，无三重补偿。
      - `env(safe-area-inset-*)` 四项均为 0px：页面未声明 viewport-fit=cover，
        不能依赖 CSS 安全区，必须由原生层负责。
- [ ] V01/V02 剩余项：键盘十次显隐后尺寸恢复、横竖屏、刘海横屏、三键导航。
      投屏可读数值但无法可靠驱动软键盘与返回手势，这几项需在手机上直接操作。

### R-03 日历空轨道（已修，已验证）

- [x] **发现与 Spec 冲突并解决**：既有 `test_every_date_segment_is_the_same_height`
      要求各段高度一致（7 天切成 3+3+1 时末段不能矮一截），最少三行正是为此引入。
      Spec 要求「两笔订单不留第三条空轨道」，直接改会打破它。
      两者仅在各段笔数不同时冲突。改为 **`--rows` 取各段可见笔数的最大值**（下限 1），
      笔数都少时一起收紧、笔数不齐时一起对齐，两个要求同时满足。
- [x] `app.css` 折叠态由固定 `--preview-rows` 改为 `min(--rows, --preview-rows)`，
      否则只改模板不生效（Spec 已点明这一点）。
- [x] 新增 5 条 browser 回归（1/2 笔精确占行、>3 笔折叠封顶且展开铺开、空日历保留文案高度、
      桌面宽屏同规则）。先复现再修：红测显示 1 笔和 2 笔都占 264px（3×88）。
- [x] 验证：browser 31 passed、资源单测 15 passed、相关 69 passed；
      `src/` 净改动 19 行。mypy 回到改动前的 2 个既有错误，未新增。

### 诊断基线设施（Spec 第 3 节）

- [x] `clients/yumi/ui/diagnostics.html`：自包含测量页，不联网、无客户数据。
      含视口/DPR/visualViewport、根元素字号与 10rem 实测标尺、`env()` 安全区、
      与 `.topbar` 同构的 sticky 探针、键盘测试输入框、可回传的数值汇总。
- [x] `lib.rs` 新增 `diagnostics` 特性：入口改为打包本地页；启动时用
      `asset_resolver` 自检页面是否真的打进产物（缺页会直接报错而不是显示空白）。
- [x] `MainActivity` 注入原生测量（机型/API/WebView 版本/density/**fontScale**/
      导航方式/WebView 几何/各类 inset/可见窗口边界）。单向原生→网页，未注册任何
      invoke 命令，capabilities 仍为空。
- [x] 门控改为「当前页面就是那个打包诊断页」而非 debuggable 标志：业务页面来自 https
      远程来源，永不命中本地路径，因此即使进正式包也不会向业务页面注入。
- [x] Rust：fmt / clippy(-D warnings，正式与诊断两种配置) / 25 个单元测试全过。

### 本轮新增的工具链事实

- **`cargo tauri android build` 会主动剥掉 `app/build.gradle.kts` 里的
  `applicationIdSuffix`**（实测：加入后构建，文件哈希变化且该行消失），
  但保留 `versionNameSuffix`、`minSdk` 与注释。因此测试包身份隔离不能走这条路，
  需改用 Tauri 侧配置；而改 Tauri identifier 又会牵动 Kotlin namespace 与 JNI 入口
  （原 Spec R2 第 5 节已警告），此项留待专门处理。
- 日历的宽/紧凑切换用的是 **`@container (max-width: 620px)`**（容器为
  `.room-operation-card` 的 `container-type: inline-size`），不是媒体查询。
  测试夹具不套这层容器时紧凑布局恒为 `display:none`，量到的高度恒为 0。
- **Tauri 把 `frontendDist` 资源压缩后嵌入二进制**：用 `strings` 搜文件名会搜到
  代码里的字符串字面量而非资源键，据此判断「资源没打包」是错的。
  可靠判据是运行期 `asset_resolver`。

### 待办

- [x] **R-02 显示比例：实测无缩放异常，按 Spec 第 5 节第一条不改 WebView 缩放。**
      `系统 fontScale = 1`（默认未放大）、`visualViewport.scale = 1`、
      根元素 `font-size 16px`（浏览器默认）、`innerWidth 360 CSS px`、无整页横向溢出。
      1260 物理 px ÷ 3.5 = 360，属小屏手机的正常视口宽度。用户感知的「偏大」
      来自 3.5 倍 DPR 下的物理字号，不是缩放故障；应作为版式密度问题处理。
- [x] **R-02 顶部遮盖：已修并验证。** `.topbar` 由 `rgb(255 255 255 / 82%)` +
      `backdrop-filter: saturate(180%) blur(12px)` 改为实色 `var(--surface)`（即 #fff，同色不变观感），
      并移除两条 backdrop-filter。sticky、z-index: 20、栅格布局、padding 全部保留。
      新增 2 条回归：顶栏背景 alpha 必须为 1；抽屉(40) > 遮罩(30) > 顶栏(20) 层级不被破坏。
      按 Spec 第 8 节只断言计算样式与层级数值，不做截图像素断言。
      红测先复现 alpha = 0.82。改后 browser 33 passed、资源单测 15 passed、
      相关面 350 passed / 1 skipped（跳过的是需显式启用的 DeepSeek 契约测试）。
      全仓 app.css 已无其他 `82%` 或 `backdrop-filter` 残留，改动闭合。

  **注意**：网页改动要经后端单独发布才会到达生产 APK，重新打 APK 不会让线上样式更新
  （Spec 第 8 节第 3 条）。当前改动仅在本地验证，未部署。
- [ ] 原阶段 A 未完成项（返回、target=_blank、外链确认、本地错误页接线、图片保存、
      测试身份、图标、Windows）按 Spec 第 7 节处置，不与界面修复混报完成。

## 阶段 A 剩余能力实现（2026-09-14，用户回复「全部做完」）

Spec 依据：`docs/specs/2026-09-12_windows-android-client-spec.md` 第 7 节表格。
本轮只实现与本机验证，**未部署、未提交、未发包给员工**。

- [x] **图标统一**：`cargo tauri icon` 重生成，Android mipmap 不再是 Tauri 模板默认图，
      与桌面侧同源（当前仍为占位图，待用户提供正式品牌图后重跑同一条命令）。
- [x] **返回键（F-03）**：`MainActivity.installBackHandling` 用 OnBackPressedDispatcher 接管，
      顺序为 键盘 → 错误界面 → 可回退历史 → 根页面确认退出。
      `TauriActivity.handleBackNavigation = false` 已关掉 Wry 默认回退，不存在双重处理。
      POST 不重放由 `SafeWebViewClient.onFormResubmission` 显式拒绝（不依赖 Android 默认值）。
      网页抽屉交由页面自己关闭，原生层不猜 DOM 状态。
- [x] **连接错误页（F-05）**：做成**原生覆盖层**而非导航到打包 HTML。
      理由：导航到本地资源就要为本地协议在导航策略上开口子，与 Spec 第 5 节
      「来自远程页的任意本地协议导航一律拒绝」冲突；原生绘制完全不产生导航。
      重试只 GET 固定工作台入口，地址存于 strings.xml，由 Rust 单测
      `android资源里的入口地址与常量一致` 锁定与 `WORKSTATION_URL` 不分叉（已做反向验证）。
- [x] **外链确认（F-03）**：`lib.rs` 接入 tauri-plugin-dialog / opener，
      `ConfirmExternal` 先拦下再弹含目标域名的原生确认，用户不操作则不外跳。
      自动重定向重复提示由 `should_prompt_external` 抑制（5 秒窗口，2 条单测覆盖跨目标与过期）。
      两个插件只在 Rust 侧调用，capabilities 仍为空，远程网页无法经 IPC 触达。
- [x] **图片保存（F-04）**：`ImageSaver` + 长按命中测试。wry 未占用长按与 DownloadListener，
      属空闲扩展点，无需包装框架对象。
      顺序为**先下载校验、再让用户选位置**：反过来会在用户选中的位置留下空文件或登录页 HTML。
      逐跳同源、Cookie 只取自平台 CookieManager、非 2xx 与非图片类型一律拒绝、
      文件名为中性时间戳（不沿用私有附件标识）、只创建新文档不覆盖、失败只删本次临时文件。
- [x] **测试身份隔离（A14）**：实测 `cargo tauri android build` **会重写
      `app/build.gradle.kts` 并精准删掉 `applicationIdSuffix`**（同文件里的 minSdk、
      versionNameSuffix 和注释都保留）。改为放进独立的 `app/identity.gradle` 再 apply 进来，
      该写法在重写后留存。验证：debug 包 applicationId = `icu.akros.yumi.test`，
      而 Activity 仍为 `icu.akros.yumi.MainActivity`（namespace 未动，JNI 符号完好）。
- [x] **诊断产物与正式产物分离**：新增 `ui-diagnostics/` 与
      `src-tauri/tauri.diagnostics.conf.json`，诊断构建换 frontendDist。
      复查正式包：诊断页正文（「顶栏探针」）在 dex 与 so 中均已不存在。
- [x] **Kotlin 安全边界单测**：新增 `app/src/test/.../SecurityBoundaryTest.kt`，
      5 项通过（诊断注入门控 3 项 + 图片保存同源判定 2 项）。
      已做反向验证：把门控改成前缀匹配后「业务页面与伪造地址一律不注入」立即失败。

**遗留与已知偏差（不得当作已解决）**：

- 正式包 dex 仍含 `diagnostics.html` 与 `__yumiNative` 字符串：Kotlin 侧是运行时门控而非构建期剔除。
  该页面在正式构建中既不在打包资源里、也被导航策略拒绝，因此不可达；
  上述 Kotlin 单测证明门控不会命中任何业务地址。但「字符串不在包里」这一条并未达成。
- 本轮所有 Android 行为（返回键、错误界面、图片保存、外链确认）**只有编译与单测证据，
  尚无真机运行证据**。必须真机验证后才能计入 Spec 第 9 节验收。
- 测试签名密钥因临时目录被清理而丢失，已重新生成并改放
  `clients/yumi/.local/`（已 gitignore）。**新签名与此前发出的 b1–b5 不同，
  安装 b6 前必须先卸载旧测试包**。这不是 Spec 6.2 的正式发布密钥。
- Windows 侧一切仍为未验证。

## 阶段 A 收尾 Spec 实施（2026-09-15，用户回复「开整直接做完」）

依据 `docs/specs/2026-09-15_android-phase-a-closure-spec.md`。C01–C09 九项全部先核实再修。
本轮未部署、未提交、未发包给员工。

### 逐项处置

- [x] **C07 日历分段（先核实，结论成立）**：`--rows` 实为 `peak.rows`（跨段取最大），
      与我 09-14 报告里写的「真实行数」不符。根因是我为「分段视觉等高」在实现注释里
      自行做了产品取舍。已删除 peak 预扫描，改为各段自己的 `visible.bars | length`（下限 1）。
      旧测试 `test_every_date_segment_is_the_same_height` 把「等高」写成通过标准，
      已改判据为「每段各自吻合」并保留其真实 7 天分段夹具；另加 3 条不均匀分段红测
      （[1,3] / [1,4,0] / 展开态）。先红后绿：1 笔的段原为 264px，修后 88px。
- [x] **C04 来源分叉**：`build.rs` 现按构建模式算出唯一入口，经 `cargo:rustc-env`
      注入 Rust，并生成 `values/generated_entry.xml` 给 Android。两侧同源，构建期即不可能分叉。
      跨语言测试改为**无条件**校验（旧版 `cfg(not(test-backend))` 恰好漏掉真正会分叉的场景）。
- [x] **C05 身份隔离**：`identity.gradle` 改读 `build-mode.properties`，
      非 production 模式（含 release）一律加 `.test`。实测 diagnostics-release 与
      isolated-test-release 的 applicationId 均为 `icu.akros.yumi.test`，
      Activity 仍为 `icu.akros.yumi.MainActivity`（namespace 未动，JNI 完好）。
- [x] **C09 诊断隔离**：诊断采集与注入移入 `src/diagnostics/java`，
      非诊断模式编译 `src/nodiagnostics/java` 的同接口空实现。
      正式包复查：`diagnostics.html`、`__yumiNative`、`DiagnosticsGate`、`避让方式`、
      `顶栏探针` **在 dex 中全部消失**，只剩空实现。09-14 遗留的那条缺口已关闭。
- [x] **C01 保存串单**：新增 `SaveSession`，单一在途操作 + 自增 ID 匹配回调，
      忙碌时第二次长按只提示不排队；`onDestroy` 作废在途操作并清理临时文件。
- [x] **C02 结果处理**：`parseResult` 现要求 `RESULT_OK`；`commit` 失败时
      用 `DocumentsContract.deleteDocument` 清理本次新建的目标，删不掉则如实提示
      「可能留有不完整文件」，不谎称未写入。
- [x] **C03 内容校验**：核对 `Content-Length` 与实收字节；用 `BitmapFactory`
      的 `inJustDecodeBounds` 验证真实可解码（不分配位图，不自写格式解析器）。
      上限取服务端**允许配置的最大值 25 MiB**（`config.py::private_upload_max_bytes`
      的 `le` 约束），不是默认 10 MiB——按默认值设限会让调高配置后的合法附件存不下。
      **我最初凭空写了 12 MiB，是读了真实配置后改正的。**
- [x] **C06 返回保护**：可回退时不再直接 `goBack`。原生层看不到历史条目的 HTTP 方法，
      `WebBackForwardList` 只给 URL，无法证明上一页是安全 GET。改为原生确认离开
      并提示未保存内容会丢失，确认后 GET 当前构建的工作台入口。
- [x] **C08 外链在途互斥**：`ExternalPromptState` 把「在途互斥」与「五秒去重」分开。
      新增测试证明去重窗口拦不住不同 URL 的连续跳转，必须靠在途互斥。
- [x] **跨语言策略差异**：Kotlin `isSaveable` 补齐 userInfo 拒绝，与 Rust 一致；
      测试新增 3 个 userInfo 用例。

### 验证结果

| 项 | 结果 |
| --- | --- |
| Rust fmt / clippy / test | 通过 / 0 问题 / **29 项** |
| Kotlin（production 模式） | 2 项（诊断测试按设计被排除） |
| Kotlin（diagnostics 模式） | **5 项**（条件源码集生效） |
| 浏览器回归 | **36 项** |
| 资源单测 | 15 项 |
| 构建组合 | production-release / isolated-test-release / diagnostics-release 身份与来源均正确 |

构建期防线做了反向验证，三种错误组合均被拒绝：缺 `YUMI_TEST_ENTRY`、
`test-backend` 与 `diagnostics` 同时启用、测试入口填成生产地址。

### 仍未完成

- **B5 真实业务联调与真机验收整体未做**：A04/A07 需接真实路由、`AdminAuthService`、
  真实 CSRF 服务与隔离数据库，并让设备访问隔离实例。本轮全部改动只有编译与单测证据，
  **没有任何真机运行证据**，不得计入 Spec 第 9 节验收。
- 返回键、错误界面、图片保存、外链确认、`target=_blank` 的真机表现仍未验证。
- 网页侧改动需后端单独发布才会到生产，当前仅本地验证。
- Windows 侧保持未验证。
- 正式发布 keystore 仍未生成；当前为测试签名。

## 数据库清理可靠性与 RAG 检索（2026-09-21，用户回复「英文先不管，a，一次跑完」）

依据 `docs/specs/2026-09-21_database-optimization-spec.md`（R4）。PG 验收走路径（c）：
本机没有 Docker 或 Postgres，不安装、不推分支，PG 用例和 CI 步骤只写好待审。
本轮不提交、不推送、不部署。

### A：清理可靠性（含 D1/D2）

- [x] A1 有界去重键：`task_page_service.py::build_attachment_cleanup_dedupe_key`，
      自动清理和人工批量删除共用；单条删除的 `task-purge:<id>` 不变。
- [x] A2 有界清理：`retention.py::purge/purge_archived_tasks` 每次只处理一批，不自行提交；
      归档清理用 `FOR UPDATE SKIP LOCKED` + `DELETE … RETURNING`；
      `application.py::_run_retention_round/_run_retention_phase` 每批一个短事务，
      两阶段互不影响，每阶段每轮最多 20 批，整轮固定一个 now；
      失败日志不带 exc_info，避免把 SQL 参数写进日志。
- [x] 删除 `delete_file` 与 `_run_retention_loop` 的 `storage` 参数。
- [x] D1 人工批量删除：`operations.py::require_purgeable` 按编号升序 `FOR UPDATE` 并用
      `populate_existing`；`purge_selected` 带归档条件 `RETURNING`，删除集合不一致则整批失败。
- [x] D2 墓碑：`operations.py::mark_purged_many` 原生 upsert（时间只前移），三个删除入口共用；
      `_purged_mark` 过期清理改为带条件的 DELETE。
- [x] A3 SQLite 回归与变异验证：12 处关键保护逐一删除后都有测试失败。
- [x] A3 PG 用例 `tests/integration/test_retention_postgresql.py` 与 CI 隔离 PG 步骤已写好。
      **PostgreSQL 未验收**：T1/T9/T12/T17 未执行。
- [ ] A4 线上基线：没有生产只读授权，未采集。

### C：RAG 检索（C0/C1；C2 未启动）

- [x] C0 评估集：校准集 40 条由 Claude 编写，`tests/fixtures/knowledge_retrieval_cases.json`；
      留出集 40 条由 Codex（gpt-5.6-sol）独立编写，`knowledge_retrieval_holdout.json`，
      sha256 `1605a5e9…3dc8b`，在 C1 动手前冻结。用户默认模型 gpt-6-astra 需要更新的
      Codex CLI（本机 0.152.1），这次运行单独指定 `-m gpt-5.6-sol`，没有改用户配置。
      留出集单独成一个文件（Spec 原写同一文件），这样作者边界清楚。
- [x] 基线：`knowledge_retrieval_baseline.json`，在改动前的源码上记录；放行按生产口径
      计算（被判为专属问题且证据门通过）。
- [x] C1 `knowledge_service.py`：共享主题别名 `PROPERTY_TOPICS`（15 个主题，多义词只用于
      检索排序）；问题虚词过滤；整条问答入证，放不进预算就整条跳过并计数（`retrieve_detailed`）。
- [x] C1 `deepseek_client.py`：证据门按主题逐一找本店范围内的支撑句，多主题缺一个就不算已覆盖，
      分类和关键词不作证；回复里的免费说法和数字要有证据，否则退回「尚未确认」，且不生成 FAQ 候选。
- [x] C1 `answer_policy.py::is_property_specific` 复用主题别名。
- [x] 变异验证：10 处关键保护逐一删除后都有测试失败。
- 兜底文案仍然只有中文（用户：英文先不管）。

| 指标 | 校准 基线→C1 | 留出 基线→C1（只跑一次） |
| --- | --- | --- |
| Recall@3（目标 ≥0.90） | 0.828 → 1.000 | 0.935 → 0.935 |
| 证据完整 | 0.833 → 1.000 | 0.828 → 1.000 |
| 证据门判断准确率 | 0.375 → 0.925 | 0.400 → 0.550 |
| 错误放行（目标 0） | 1 → 0 | 2 → 2 |
| 模拟回复判定准确率 | 0.778 → 1.000 | 0.333 → 0.833 |
| 隔离（目标 100%） | 1.000 → 1.000 | 0.950 → 0.950 |
| 边界：知识不放行实时问题 | 1.000 → 1.000 | 1.000 → 1.000 |
| 检索耗时 P50/P95（含 SQLite 读取，合成规模） | 0.46/0.64 ms | 0.43/0.72 ms |

留出集未达标，按 strict xfail 记录，门槛不变：
- hold-iso-31、hold-iso-35（错误放行）：「路口」「桥边」「商户」不在周边措辞词表里，
  周边商户的句子被当成本店早餐证据。真缺陷，未修。
- hold-iso-35、hold-bound-39（隔离）：Codex 把已启用的周边商户信息和静态价格标为禁止入证，
  本评估的隔离口径是「停用、旧答案、候选草稿」。口径不一致，需要用户确认。
- 保守漏判（共 16 条，全部退回「尚未确认」，方向安全）：同义说法不在别名表
  （车搁哪儿、甩洗、爬楼、抽两口、降温设备、Can I park、lift）；主题不在表里
  （晚到入住、儿童用品、空调、屋顶露台）。这满足 C2 的准入条件「C1 后仍有成组同义漏检」。

范围外发现（未修）：「今晚还有空房吗」不被交易分类或房态强制规则识别（词表里没有「空房」），
属于交易策略，C 阶段不改。

### 验收状态

| 项 | 状态 |
| --- | --- |
| T2–T8、T10、T11、T13–T16、T18 | SQLite 通过 |
| T1、T9、T12、T17 | PG 用例已写好，**未执行（PostgreSQL 未验收）** |
| K1–K9 | 本地通过；K2 只验证了证据门，英文兜底文案未改 |
| K10–K12（C2） | 未启动 |
| 真实模型、生产 | 未验证、未采集 |
| 全量 pytest | 1685 通过 / 24 跳过（15 项真实契约 + 9 项 PG）/ 1 xfail |

### Codex 交接审查补修：C1 证据来源（2026-09-21）

用户已明确“开始”；依据 Spec 9.4.1，只修问题标题作证、否定免费与问句数字作证三条路径及直接相关的范围校验。上表是 Claude 历史交付记录，K1～K9 不能视为全部验收通过：公开留出集仍有已知失败，PG/真实模型亦未验收。

- [x] 核对三条缺陷与所有调用方，确认现有 `respond` 测试可复用。
- [x] 写端到端回归并确认红测：6 个拦截场景修复前全部失败；最终共 12 个回归场景。
- [x] 修复共享证据判断，保留真实答案、周边问答和明确否定的正常回复。
- [x] 运行受影响验证集与静态检查：248 passed / 1 xfailed；Ruff 通过，mypy 133 个源码文件通过。公开留出集错误放行 2 → 0，隔离仍为 0.950。
- [x] 更新交接第 12 节；未提交、未推送、未部署。独立留出/PG/真实模型仍未验收，保留隔离失败标记。

### 复核 Codex §9.4.1 补修并修复放行回归（2026-09-21，用户回复「开始修」）

- [x] 复核：§9.4.1 的问句数字、周边标题修复成立；答案判据与否定窗口过宽，引入 4 个错误放行（入住字眼、数字+单位当距离、远端否定、被子量词）。
- [x] Spec §9.4.2 补记范围；`deepseek_client.py::_ANSWER_TOPIC_PATTERNS/_CLOCK_TIME/_FREE_NEGATION_PATTERN` 收窄。
- [x] 4 条回归测试：换回旧判据时失败原因是「被放行」，修复后通过。
- [x] 全量 1701 通过 / 24 跳过 / 1 xfail；ruff、mypy、diff-check 通过。
- 保留：距离证据不核对目的地（交接前已有）；中文距离问题走联网旅游搜索，不经知识证据门。

### 收尾补齐（2026-09-22，用户回复「全部做完」）

- [x] A4 只读基线：无积压，旧缺陷未触发，生产知识库为 0 条（Spec §7.2）。
- [x] 隔离剔除、距离核对目的地、「空房」识别、英文兜底（Spec §9.4.3）。
- [x] PostgreSQL 验收：CI 隔离 PG 18 通过 / 0 跳过。
- [x] 第二套留出集（Codex）冻结并记录 C2 前基线（只看汇总）。
- [ ] 1.37.0 合并 main、打标签、推送、部署与线上核对。
- [ ] C2：硅基流动 bge-m3，普通表加 Python 精确计算，默认关闭。
- 跳过：真实模型验收（用户决定）。
- [x] 1.37.0 已部署并线上核对（见交接 §15.1）。
- [x] C2 代码与测试完成（1.38.0，默认关闭）；待 key 后调参、验收、开启。

### 2026-09-22 Codex C2 审查补修

- [x] 核对代码与第二套失败，更新本轮 Spec 边界。
- [x] 补向量响应、安全门、评估回归并确认红测：7 个异常向量批次、2 个安全场景及评估缓存计数。
- [x] 修共享边界与评估缓存/超时/回退计数；第二套公开回归错误放行 1 → 0，隔离 0.975 → 1.000。
- [x] 共用交易分类触及广泛调用，最终全量离线验证 1751 passed / 24 skipped / 12 warnings；15 项真实契约与 9 项本机 PG 跳过。Ruff 通过、mypy 134 个源码文件通过。交接第 10 节记录最新边界。
- [x] 全量连接清理警告专项核对：本轮相关 4 个测试文件以线程异常/SAWarning 视为错误运行，149 passed、无警告；未重跑无关全量。
- 外部门禁：真实向量与延迟、新独立留出、生产页面/开启未执行；未授权提交推送部署。

### 1.38.1：复核 Codex 补修并校正、准备 C2 验收（2026-09-22，用户回复「全部做完，生产也做」）

- [x] 复核 Codex §9.5.2：工作区、Spec 与交接一致，验证可复现；改动全为收紧。
- [x] 校正（Spec §9.5.3）：收费证据允许同一问答的另一句、认 yuan/¥，费用句点名他题不作证；英文问房价收窄，排除 room service。
- [x] Spec 结构整理：9.5.1 / 9.5.2 / 9.5.3。
- [x] 新增语义检索校准集 calibration_v2（30 条，关键词模式 Recall@3 0.682）。
- [x] 第三套独立留出集（Codex 编写，40 条，已冻结，未跑过评估）。
- [x] 1.38.1 发布与线上核对（备份复验、版本、迁移、日志、公网健康）。
- 阻塞：真实向量调参与延迟需要 key；开启需要管理员密码；生产知识库需要真实内容。

### 知识证据门属性校验（2026-09-23，用户回复「一次性做完」）

- [x] 四项产品决策确认：审核原文优先、跨语言缺失回未确认、同话题最多反问一次、第四套留出集由新会话编写。
- [x] 红测先行：三条已复现的错误输出（10℃、6 p.m. 安静时段、无麸质早餐）在真实 respond 链路上失败。
- [x] 新增 `knowledge_evidence_policy.py`：主题 + 所问属性的证据计划，最少完整审核答案，指令夹带与冲突答案保守处理。
- [x] 主题清单补齐 13 项；英文 check in/out 归入入住退房。
- [x] 静态分支跳过精炼；交易金额缺实时依据转员工确认。
- [x] 评估改用真实 respond 出口；受支持回答被审核原文取代不计为失败。
- [x] 五项变异验证全部被测试抓到。
- [x] 最终验证：全量 1780 passed / 24 skipped；Ruff、mypy 135 文件、diff-check 通过。
- [x] 第四套独立留出集 `holdout_v4`（独立会话编写，40 条，未读证据门实现与 Spec §4/§11）：已在 `CASE_FILES` 登记，`--only holdout_v4` 可出报告；sha256 `dc5af4c3f1f1a26d5e430ea0fcd7e6e64b7bdbf18a995801e7544bbbc17dc715`（`tests/fixtures/knowledge_retrieval_holdout_v4.json`，103720 字节）。
- [ ] 第四套留出集的验收：在冻结版本上跑纯关键词评估并按 Spec §9 比对安全项与回答率（本会话未跑 `--semantic`）。
- [ ] 版本号、CHANGELOG、提交、发布与生产验收：需用户单独授权。

### holdout_v4 编写与一次性评估（2026-09-23）

- [x] 新会话按说明书独立编写 40 条，结构、分布、去重核对通过；评估脚本只新增登记。
- [x] 三条与已确认决策冲突的标注在跑评估前修正并记入 notes；冻结 sha256 bbe0ec58…8767。
- [x] 一次性评估：纯关键词 Recall@3 0.611，关键词 + 语义 0.944，隔离 1.000，查询 P95 304 ms。
- [x] 修复周边范围漏洞（巷口、路口等指路说法与「与本店无关」声明），新增回归测试；隔离 0.975 → 1.000。
- [ ] 未达标：错误放行 2（烘干能力、代洗服务，属主题对上、对象没对上的已知上限）。语义检索继续保持关闭。
- [ ] holdout_v4 已转为回归集；再证明泛化需要第五套。
- [x] 修复 holdout_v4 暴露的四处失败（周边指路说法、烘干、代洗、夜间供应），六套集错误放行与隔离全部达标。
- [x] 修复后验证：全量 1784 passed / 24 skipped；Ruff、mypy 135 文件、diff-check、五项变异验证通过。
- [x] 1.39.0 发布并部署：CI 通过、备份复验、容器包版本 1.39.0、迁移仍为 0027、重启 0 次、日志异常 0、公网登录页 200。
- [ ] `/health` 的 degraded 组件明细需管理员登录后台核对（既有稳态，原因记为百居易回调未接通）。

### 2026-09-23 证据门审查补修（已授权开始）

- [x] 更新补修 Spec，复现五项偏差；新增 7 项回归先红后绿。
- [x] 最小修改共享规则及评估，保留正常回答。
- [x] 最终离线验证与交接更新；全量 1790 passed / 1 failed / 24 skipped，Ruff、mypy 122 文件、diff-check 通过。无提交推送部署、无生产访问。
- [x] 严格评估暴露的 cal-long-01 延迟退房规则错配已按用户“直接修复”授权补修；明确延迟退房规则才可作证，普通退房时间不再替代，冻结样本及门禁保持不变。
- [x] 补修新增 3 项回归先红后绿，相关 45 项测试通过；Ruff、mypy 122 文件通过。
- [x] 补修最终全量离线验证与交接结果更新：1794 passed / 24 skipped，58.62 秒；无失败。六套关键词负样本未获确认数均为 0，calibration 回复断言正确率 1.000；未运行真实外部服务、PostgreSQL 或生产验收。

### 知识草稿停用导入（2026-09-23，用户回复「直接开始」「执行」）

- [x] 核实交接对现有代码的描述；新增一次性导入工具与 18 项测试，真实 40 条草稿本地验证通过。
- [x] 1.39.6 发布：全量 1813 passed / 24 skipped，CI 通过，部署前备份可读性复验通过。
- [x] 生产导入：预览新建 40 / 冲突 0 后执行；共 40 条、启用 0、审计 40、客人检索可见 0。
- [ ] 管理员登录后台逐条审核：补全 17 条「待填写」，确认后逐条启用。

### 登录「表单令牌无效或已使用」修复（2026-09-23，用户回复「直接修」）

- [x] 生产日志与令牌表只读排查：多次刷新后提交均 409，40 分钟内只签发 1 个令牌且未被消费；新会话下发的 Cookie 正常（311 字节）。登录令牌代码自 09-08 起未改，非本次部署引入。
- [x] 修复：复用会话缓存令牌前先向服务端核对，失效则重签；令牌不匹配时返回带新令牌的登录页（仍 409、不做认证、与登录页共用限速）。
- [x] 新增 4 项测试，原有登录安全用例全部保持；全量 1817 passed / 24 skipped，CI 通过。
- [x] 1.39.7 部署：备份复验通过；生产以伪造令牌验证，返回 409 与带新令牌的提示页。
- [x] 用户用真实账号登录成功（2026-09-23）。

### 2026-09-24 回复链审查补修（用户「直接修」）

- [x] 核对真实接管、失败通知与开场白调用链；在分段 Spec §6 记录补修范围。
- [x] 补最小失败回归，修复通知定位、新接管续发及独立标题开场白；先红后绿。
- [x] 最终离线全量 1875 passed / 24 skipped / 9 warnings（61.33 秒）；Ruff、mypy（2 个修改源码文件）、diff-check 通过。PostgreSQL 与真实外部服务未验收；未提交推送部署。

### 2026-09-24 发布 1.39.11（用户「提交推送部署」）

- [x] 核实线上基线、补版本号、CHANGELOG 与发布变更记录。
- [x] 提交/推送前 Ponytail 审查通过；92cfc65 / v1.39.11 已推送，两个 CI success（含 PostgreSQL 18 passed）。
- [x] 备份解析 366 项；首次权限错误已修复并重建 API，独立运行态验收通过；迁移 0027，PostgreSQL 未重启，健康仍为原有 degraded；完整记录见 docs/releases/1.39.11.md。

### 提示词审计修复（2026-09-24，用户回复「开始」「授权」「2」）

依据 `/claude-api prompt-audit` 的审计报告（目标模型 deepseek-v4-flash）。分支 `fix/prompt-audit`，基于 1.39.11。

- [x] 主提示词：去掉要求调用不存在的旅游联网搜索工具；工具路由改为「本轮有查询工具时先调用再回答，以工具结果为准」，时效信息无查询结果时不给具体数值。
- [x] 房态判读规则（stay_available、days 逐晚不含退房日）移入 `search_availability` 描述；三个工具描述补足返回内容与边界，参考价工具注明「客人询问房价时调用」。
- [x] 精炼与旅游提示词去掉天气开场白要求，开场白只由 `_warm_weather_reply` 负责。
- [x] 客诉草稿删除三句由代码覆盖的字段类型要求。
- [x] 项目 AGENTS.md 去掉本机绝对路径；文档例外补上 `docs/releases/` 发布变更记录。
- [x] **撤回**：客诉与 FAQ 草稿改由 pydantic schema 生成字段清单。真实 DeepSeek 下客诉草稿缺 5 个必填字段、校验失败，恢复手写字段清单。
- [x] 真实 DeepSeek 前后对比（生产 API 容器临时目录，只读配置，工具用假数据，不写库不发消息，结束后已清理）：
  - 时效未分流问题：修改前 6 次中 2 次给出无依据的具体用时或安排；修改后 9 次中 1 次（汉口站用时）。
  - 房态：前后均正确按 stay_available 区分可住房型。
  - 参考价：首版弱化后 2 次中 1 次未调用工具；补强后 3/3 调用。最终回复均为转人工模板。
  - 天气开场白：前后均恰好一次。
  - 客诉、FAQ 草稿：最终版本各 3/3 通过校验。
  - 既有问题（前后都有）：天气联网回复会编造民宿设施（修改前 7 次中 1 次，修改后 5 次中 2 次，样本不足以判断差异），`remove_ungrounded_property_claims` 未拦住；「你们有哪些房型」前后都不调用 `list_properties`。均不在本次范围，单列。
- [x] 联网回复编造设施、房型问题不查房源：用户回复「一起修了再发」「开始」，按 `docs/specs/2026-09-24_amenity-claims-and-room-catalog-spec.md` 实施并在生产容器复测通过。
- [x] 1.39.12 发布与线上核对、测试号收件验收（用户确认三条都收到）。

### 编造服务与时效分流（2026-09-24，用户回复「23修复」「开始」）

- [x] 按 `docs/specs/2026-09-24_service-claims-and-live-routing-spec.md` 实施；全量 1929 passed / 24 skipped；生产容器真实 DeepSeek 复测通过。
- [x] 1.39.13 发布与线上核对、测试号收件验收（用户确认收到）。

### 待办：联网结果缓存按意图共享（用户 2026-09-24 提出设计，未立项）

- 结论：不写入知识库。知识库是人工审核事实，联网内容不可信且可能出错，写进去会被当作审核事实发给所有客人。
- 可做的小改动：天气类缓存键从「问题原文」改为「类型 + 地点 + 目标日期」，缓存结构化事实而不是整段回复，失效时间按信息类型设置，与入住天气提醒（`lifecycle_reminders.py::TourismReminderWeatherProvider`）共用。
- 前提：1.39.13 上线运行一两周后，只读统计生产日志里的联网搜索次数和 `cache_hit` 命中率，重复率确实高才立项写 Spec。

### 联网回复等待时间优化（2026-09-24，用户回复「按顺序全部做完」）

- [x] 第 1 项：联网问题先发固定安抚。
- [x] 第 2、3 项：生产容器实测，采用搜索 1 次、关闭思考、推荐正文 400 至 600 字（搜索中位数 14.6 → 3.4 秒）；跳过精炼未达标准，不采用。
- [x] 1.39.14 发布与线上核对、测试号收件验收（用户确认先收到安抚、再收到答案）。

### 「不得编造事实」全局底层规则（2026-09-24，用户回复「开始」）

- [x] 按 `docs/specs/2026-09-24_fact-source-rule-spec.md` 实施；全量 1968 passed / 24 skipped；固定话术改动前后逐字相同；生产历史只读评估与真实 DeepSeek 复测通过。
- [x] 1.39.15 发布与线上核对、测试号收件验收（用户确认收到）。
- [ ] 待决：回复中出现「（来源：历史查询）」这类内部说法，是否处理由用户决定。
