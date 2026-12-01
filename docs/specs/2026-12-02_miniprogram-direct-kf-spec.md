# 小程序「问管家」直接打开微信客服 Spec

状态：待用户审阅。用户回复「开始」前不写代码。

范围来源（用户 2026-11-26 至 12-02）：
- 「能直接让小程序客服和微信客服统一吗，不想点卡片」。
- 点「问管家」后，客人先进入小程序自带客服会话，看到「如需咨询客服，点击以下客服名片发起咨询」，要点名片才进入微信客服。
- 用户已完成企业微信企业认证，要求「再次尝试」绑定。

## 一、现状证据

- **当前实现**（客服按钮 Spec，提交 `87aede2`）
  - 9 个「问管家」入口都是原生客服按钮 `open-type="contact"`，带 `session-from`。
  - 走企业微信「免开发快速授权」：先进入小程序自带客服会话，再由客人点客服名片进入微信客服。
  - 小程序后台「客服 → 小程序客服」页写明「当前小程序客服权限已授权给第三方」。
- **名片这一步绕不过去**
  - 2026-11-26 真机测试：在小程序自带会话里不点名片、直接打字，生产库没有新的客人消息，也没有同步作业。
  - 也就是说，客人不点名片就打字，消息不会到机器人，也没人看到。
- **直接打开的前提已经满足**（2026-12-02 浏览器核对）
  - 企业微信「企业信息」：已认证，全称「武汉秉善品牌管理有限公司」，主体类型「企业」，有效期到 2027-11-30。
  - 小程序后台「客服 → 微信客服」：企业 ID `ww6412ad55e27f12dd` 已接入，企业名称显示「武汉秉善品牌管理有限公司」。11-03 的「企业ID与实体名称不一致」是因为当时企业微信未认证。
  - 企业微信「在微信内其他场景接入」页：YuMi小管家 的客服链接是 `https://work.weixin.qq.com/kfid/kfc6727f14ed9ac0252`，与 11-03 前代码里的常量一致。
- **可复用的旧实现**
  - `87aede2` 删掉的 `utils/service-chat.js::openServiceChat`：调用 `wx.openCustomerServiceChat`，传企业 ID 和客服链接。
  - 打开失败时，`callStoreInstead` 读取门店电话：有电话就弹框确认后拨打，没有就提示「暂时无法打开客服，请稍后再试」。连点只处理第一次。
- **后端**：`session-from` 在服务端没有任何使用（全仓只出现在 WXML）。机器人后端不用改。

### 全部入口（当前写法）

| # | 位置 | 当前写法 |
|---|---|---|
| E1 | 首页快捷导航「联系管家」，以及门店没坐标没地址时的「问怎么到店」（`pages/home/index.wxml`，`contact` 格子） | `button.contact-reset` + `open-type="contact"` |
| E2 | 首页页尾「还有问题？直接问管家」 | 同上 |
| E3 | 首页房间为空时的状态块按钮 | `templates/state.wxml`，`actionContact` |
| E4 | 服务页「联系管家」条（`pages/services/index.wxml`） | `button.contact-reset` |
| E5 | 服务页没有分类时的状态块按钮 | `actionContact` |
| E6 | 分类页右下角「问管家」（`pages/services/category.wxml`） | `t-button open-type="contact"` |
| E7 | 房间详情底栏「预订或咨询，问管家」（`pages/rooms/detail.wxml`） | `t-button open-type="contact"` |
| E8 | 我的 →「联系管家」「向管家查订单」（`pages/me/index.wxml`） | `button.contact-reset` |
| E9 | 关于本店的「问管家怎么到店」行和无门店信息时的状态块按钮（`pages/me/about.wxml`） | `button.contact-reset`、`actionContact` |

## 二、功能点

### K1 恢复 `utils/service-chat.js`

- 按 `87aede2^` 的版本恢复 `openServiceChat` 和 `callStoreInstead`，企业 ID 与客服链接常量不变。
- 注释改为现在的依据：企业微信已认证、小程序已接入该企业 ID（2026-12-02）。

### K2 所有入口改为点击后调用 `openServiceChat`

- **元素与样式不动**：原来的 `button.contact-reset`、`t-button` 保留，只把 `open-type="contact" session-from="…"` 换成 `bindtap="askHost"`（`t-button` 用 `bind:tap`）。外观、按压反馈和无障碍标签都不变。
- **状态块**：`templates/state.wxml` 里 `actionContact` 为真的按钮改为 `bind:tap="askHost"`；`sessionFrom` 参数删掉。
- **各页**：首页、服务页、分类页、房间详情、我的、关于本店 6 个页面各加 `askHost()`，只调用 `openServiceChat()`。
- 首页快捷导航的 `contact` 格子仍按 `wx:if` 渲染成按钮，只换事件。
- 相关注释里「原生客服按钮」「只能由客人点按钮打开」的说法同步改掉。

### K3 测试（只写有判别力的）

- 在 `tests/miniprogram/content.test.js` 恢复 `openServiceChat` 的失败路径测试：
  - 打开失败、门店有电话：弹出拨号确认，确认后拨号。
  - 打开失败、没有电话：只提示，不弹框。
  - 打开成功：不读电话、不弹框。
- 测试替身加回 `openCustomerServiceChat`。
- 不为模板里的事件绑定写测试；能不能直接进入会话只能真机验收。
- 自查：源码里不再出现 `open-type="contact"` 和 `session-from`；6 个页面 JS 语法、7 个 WXML 标签配对通过；跑 `node --test tests/miniprogram/*.test.js`。

## 三、风险与决策

- **D1 打开失败时的兜底**（建议：恢复旧的「有电话就拨打，没有就提示」）
  - 现在 `openCustomerServiceChat` 有失败回调，兜底能触发了。
  - 「关于本店」页已有门店电话行（`pages/me/about.js::callStore`），兜底读同一个字段。
- **D2 版本与发布**（建议：同 11-03，只提交，不升版本号、不部署服务器）
  - 只改小程序，服务器不用部署。
  - 提交后由你在开发者工具里构建 npm、上传、提交审核；发布后真机验收。
- **D3 小程序后台「已授权给第三方」**（建议：保持不动）
  - 改完后小程序里已不再有原生客服按钮，这个授权不影响新入口。撤销与否不影响本次结果，先不动，避免多改一处后台设置。
- **风险**
  - 开发者工具模拟器调 `openCustomerServiceChat` 通常不能真正打开会话，不能用来验收。
  - 来源标记 `session-from` 会丢失。它在服务端没有使用，在微信客服后台也看不到，影响可忽略。
  - 审核通过前，线上版本仍是名片流程。
- **真机验收**
  - 点任一「问管家」直接进入 YuMi小管家 会话，没有名片；发一句话，机器人回复且实际收到，才算通过。
  - 我只读查生产库，确认消息入库、回复已发出。
- **不做**
  - 按房间或页面带参数进入会话（需要额外调用企业微信接口生成带场景值的链接）。
  - 修改机器人后端、小程序后台授权。

## 四、实施顺序

1. 恢复 `utils/service-chat.js`。
2. 改 `templates/state.wxml` 和 E1–E9 的模板，6 个页面加 `askHost`，同步注释。
3. 恢复测试，跑小程序 Node 测试并自查。
4. 在本 Spec 追加实施记录，提交并推送；你上传小程序、提交审核，发布后真机验收。

## 五、实施记录（2026-12-02，用户「开始」）

K1–K3 已在本地 main 实现。按 D1–D3 的建议执行：恢复拨号兜底，只提交、不升版本号、不部署服务器，小程序后台授权不动。没有调用真实微信接口。

- **改动**
  - **`utils/service-chat.js`**：按 `87aede2^` 恢复，只改了头部注释和常量来源说明，常量值不变。
  - **E1–E9**：`open-type="contact" session-from="…"` 换成 `bindtap="askHost"`（`t-button` 用 `bind:tap`），元素和 class 不变。
  - **`templates/state.wxml`**：`actionContact` 为真时绑定 `askHost`，删掉 `sessionFrom` 参数；三处调用同步删掉该参数。
  - **6 个页面**：首页、服务页、分类页、房间详情、我的、关于本店各加 `askHost()`，返回 `openServiceChat()`。
  - **注释**：页面、模板、`app.wxss::.contact-reset`、`utils/store-map.js` 里「原生客服按钮」的说法都已改掉。
- **测试与验证**
  - 新增 3 条：打开成功不读电话；打开失败有电话弹框拨号、没电话或读取失败只提示；模板用到问管家的页面都定义了 `askHost`。
  - 小程序 Node 测试 49 项通过。
  - 变异检查：去掉关于页的 `askHost`、去掉失败兜底，各有一条测试失败。
  - 自查：7 个 JS 语法检查通过，7 个 WXML 标签配对通过；页面和模板里不再有 `open-type="contact"`、`session-from`。
  - 没有跑全量：只改了小程序客户端，服务端代码、装配和依赖都没动。
- **待你操作**
  1. 微信开发者工具里构建 npm、上传、提交审核。
  2. 发布后真机点任一「问管家」：应直接进入 YuMi小管家 会话，没有名片；发一句话收到机器人回复才算通过。我只读查库核对入库和回复。
  - 开发者工具模拟器不能验收这一步。
