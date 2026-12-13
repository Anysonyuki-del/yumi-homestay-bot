# 微信小程序六页体验优化发布变更记录

当前状态（2026-12-13）：已完成六页优化代码审查复核、npm 依赖安装与微信开发者工具 CLI `build-npm` 构建、54/54 单元测试（含 `miniprogram_npm` 暗色令牌守卫）、开发者工具模拟器编译运行验证及 `ponytail-review` 终审；**尚未在微信端上传、提审或上线**（卡点：Chrome 中微信公众平台 `mp.weixin.qq.com` 未登录，且微信开发者工具 CLI 无法查询平台当前线上版本与提审状态，无法按平台实际已有版本定号或确认是否存在进行中审核）。

- **版本与目标**：
  - 微信 AppID：`wx946f83d5f3269cbc`（`clients/wechat-miniprogram/project.config.json`）。
  - 微信小程序平台版本号：**待定**（须登录微信公众平台核对实际线上版本及当前提审状态后按微信平台既有序列递增，不照搬后端 `1.81.3` 版本号）。
  - 代码基线与分支：基于 `7065bcbe17843184f4d4e97124f081e33bde317a`（23 个业务/测试文件原始 `git diff --binary HEAD` SHA-256 为 `edf0dd9b11325a1facf1701b110ea752206c066cebdec75c6089f74df9718ab5`），发布准备提交在独立分支 `Anysonyuki-del/yumi-wechat-ux-review`，未改动主仓 `main`、后端版本号或后端部署。
  - 部署目标：仅微信小程序客户端；不涉及数据库迁移、后端 Python 代码、`REPLY_PATHS` 或服务器容器重启。
- **依据**：
  - 用户已于 2026-12-13 授权小程序部署（在客服部署指令后追加「小程序也部署」）。
  - 前置评审与核验：Grok 全审及首页封面闪烁增量复核通过；Astra 本地 54 项、wcc、wcsc、合成布局通过；本轮发版前补齐 `npm ci` + 微信开发者工具 CLI `build-npm`、54/54 全量小程序单测（0 跳过）、模拟器编译与 `ponytail-review` 复核。

## 改动清单

公共前缀 `clients/wechat-miniprogram/` 省略（测试文件除外）。

| 模块 | 文件与符号 | 改前行为 | 改后行为 |
| --- | --- | --- | --- |
| 全局样式与状态块 | `app.wxss`、`templates/state.wxml` | 按压带缩放过渡、无低端机/减动效降级；出错状态块仅单个重试按钮 | 统一按钮高度 `44px`，改为轻量透明度按压并补 `.reduced` 与 `prefers-reduced-motion` 降级、新增 `photo-in` 淡入动画；状态块新增 `help` 次级「问管家」入口 |
| 门店加载与动效工具 | `utils/content.js::readStore`、`loadPageData`；`utils/format.js::motionClass` | 首页与关于页冷启动重复拉取 `/home`；初始 `loading` 仍触发一次 `setData`；无设备性能降级 | `readStore(fresh)` 合并冷启动在途门店请求、刷新/重试独立重取；初始 `loading` 跳过冗余 `setData`；`motionClass()` 为 `benchmarkLevel <= 10` 输出 `reduced` |
| 咨询直连与生命周期 | `utils/service-chat.js::openServiceChat`、`cancelServiceChat` | 仅在兜底阶段用布尔锁防重，切页后迟到回调仍可能弹框拨号，调起挂起无提示与超时释放 | 改为按页面绑定的独占任务锁；300ms 延迟轻提示、12s 调起/取号超时释放（确认弹框不倒计时）；`onHide`/`onUnload` 取消在途任务并作废迟到回调；兼容缺失接口与同步抛错，纯非数字号码不弹拨号框 |
| 首页 | `pages/home/index.{js,wxml,wxss}` | 快捷导航在横幅下且加载前显示「到店导航」；横幅自动轮播且缺读屏标签；首张房间封面懒加载且依赖 `bindload` 才显图 | 快捷导航置顶首屏可见、未就绪文案改为「到店方式」；横幅停用自动播放并补读屏 `ariaLabel` 与首次淡入；首张封面取消懒加载、封面改用延后淡入防缓存漏发 `load` 与闪烁；接入 `readStore`、`cancelServiceChat` 与出错态问管家 |
| 房间详情 | `pages/rooms/detail.{js,wxml,wxss}` | 固定底栏留白写死 `220rpx`；长房名/设施胶囊缺强换行；轮播无首次淡入控制 | `.detail--ready` 按底栏按钮高度与安全区计算留白；长房名与设施胶囊补 `overflow-wrap: anywhere`；轮播仅首次加载淡入；接入 `cancelServiceChat` 与出错态问管家 |
| 服务首页 | `pages/services/index.{js,wxml}` | 点进已下架分类返回后列表仍保留失效卡片 | 通过 `navigateTo` 事件通道接收 `categoryGone`，同代次下即时移除失效分类（空时切 `empty`）；统一按压态、接入 `cancelServiceChat` 与出错态问管家 |
| 服务分类页 | `pages/services/category.{js,wxml,wxss}` | 首次 `setData` 一次性下发整份分类问答正文；分类消失不通知来源页 | 首屏仅传 `{ id, question }`，受控展开前按需写入单条答案并在折叠后延迟清空，刷新/卸载经 `resetAnswers()` 清理回调与计时器；分类缺失时回发 `categoryGone`；长答案补 `overflow-wrap: anywhere` |
| 我的与关于本店 | `pages/me/index.{js,wxml,wxss}`、`pages/me/about.{js,wxml,wxss}` | 「我的」页未登录按钮置顶压过咨询入口；关于页简介排在地址电话前且重复请求门店接口 | 「我的」页增加「咨询无需登录，查订单由管家人工核实」并将登录按钮下移至菜单后；关于页事实卡置顶、冷启动复用 `readStore`、补全位置与电话读屏标签；均接入 `motionClass` 与 `cancelServiceChat` |
| 小程序回归测试 | `tests/miniprogram/content.test.js` | 49 项（本机缺 `miniprogram_npm` 时跳过暗色令牌守卫） | 更新 3 项既有断言并新增 5 项并发/生命周期/长指南按需渲染回归，共 54 项 |

## 验证证据

- **依赖与正式包构建**：
  - 在 `clients/wechat-miniprogram` 执行 `npm ci`，按锁文件完整校验安装 `tdesign-miniprogram@1.17.0`。
  - 使用微信开发者工具 CLI 执行 `build-npm`（目标 AppID `wx946f83d5f3269cbc`）：耗时 `2440ms`，`warnings: []`（0 警告）；生成 `miniprogram_npm`（5.1M，已 `.gitignore` 忽略不入库）。
  - 配置与完整性脚本核查：6 个页面 `.js/.json/.wxml/.wxss`、页面引用的全部 TDesign 组件及 12 枚浅暗标签栏图标均齐全；源码中无 `http://`、`localhost`、密钥、本机私有配置或客人隐私文件；线上公开内容接口（`/api/miniprogram/home`、`/rooms`、`/guide`）均返回 HTTP 200。
- **单元测试**：
  - `node --test tests/miniprogram/*.test.js`：**54 passed / 0 failed / 0 skipped**（含 `miniprogram_npm` 暗色令牌守卫与新增 5 项并发/长指南回归）。
- **开发者工具编译与模拟器运行**：
  - 微信开发者工具 `2.02.2609250 Stable`（基础库 `3.18.2`，`LazyCodeLoading: true`）打开本工作区工程编译通过，首页拉取真实门店与 3 间在展房间渲染正常，控制台 0 报错、问题面板 0 项。
- **终审（`ponytail-review`）**：
  - 逐文件复核全部 23 个代码与测试改动及本发版文档，未发现 Must fix / Should fix 级别缺陷（边界空值、代次竞态、计时器回收、`category.js::clearLater` 清理时序与 `service-chat.js` 任务锁均核对无误）。
- **AOCI 状态**：
  - **未使用**（当前 Antigravity 会话未挂载 AOCI MCP 工具；按项目规则不手工修改 `aoci.code.txt` 或 `.aoci/baseline.json`）。只读运行 `aoci check --json` 显示结构有效、`governance_aligned: false`，本批改动涉及的小程序源码文件与历史已存在漂移（`.github/workflows/ci.yml`、`AGENTS.md`、`CHANGELOG.md`、`src/homestay_bot/templates/knowledge/referral_detail.html` 等）留待具备 AOCI MCP 的会话在合入 `main` 时统一收尾。
- **微信平台上传 / 审核 / 线上验收**：
  - **未执行**。已核实微信开发者工具 CLI 登录态为 `{"login":true}`，但 CLI 无平台版本/审核状态查询能力；Chrome 打开的微信公众平台处于未登录态（需用户点击「微信快捷登录」或扫码登录）。按「以微信平台实际已有版本为准、不照搬后端版本号、不覆盖其他发布或撤销已有审核」要求，暂未执行上传与提审。

## 风险与未覆盖

- **微信真机未验**：iOS/Android 真机上的弱网封面淡入、深色模式 TDesign 组件实际渲染、长指南折叠测高动画、`wx.openCustomerServiceChat` 调起及失败回落拨号、读屏朗读（VoiceOver / TalkBack）及低端安卓 `benchmarkLevel <= 10` 降级样式，均未在真实微信客户端验证。
- **隐私指引与平台配置未在公众平台页内复核**：因公众平台未登录，本次未重新查看小程序隐私保护指引（剪贴板/位置相关声明）及当前服务器域名配置；按历史发布记录已配置，提审前建议在公众平台顺手确认。
- **AOCI 与共享文件合入**：本分支含 `CHANGELOG.md` 更新，待主仓客服发版完成后串行合并到 `main` 并由具备 AOCI MCP 的会话补齐 AOCI 索引。

## 回滚

- 当前尚未在微信平台上传、提审或发布，线上小程序保持原状，无需微信端回滚。
- 后续完成发布后若真机发现回归：可在微信公众平台「管理 → 版本管理 → 线上版本」直接执行版本回退至上一线上版本；代码侧在合并前直接放弃或回退分支 `Anysonyuki-del/yumi-wechat-ux-review` 即可，不影响后端服务与数据库。
