// 服务分类：一个知识分类下的问答折叠列表，导航栏标题就是分类名（三标签 Spec F3）。
const { ContentError, fetchGuide, loadPageData, discardPendingLoads } = require('../../utils/content')
const { openServiceChat, cancelServiceChat } = require('../../utils/service-chat')

const CATEGORY_GONE = '这个分类暂时没有内容'

// 分类名来自页面参数，外部链接可能带残缺的百分号编码；解码失败按空分类处理，页面显示「已下架」而不是卡在加载。
function safeDecodeCategory(raw) {
  try {
    return decodeURIComponent(raw || '')
  } catch (error) {
    return ''
  }
}

Page({
  data: {
    status: 'loading',
    message: '',
    items: [],
    expanded: [],
    skeletonRows: [1, 1, 1, 1],
  },
  onLoad(options) {
    this.category = safeDecodeCategory(options && options.name)
    if (this.category) wx.setNavigationBarTitle({ title: this.category })
    this.load()
  },
  onHide: cancelServiceChat,
  // 页面销毁后不再处理咨询和加载结果。
  onUnload() {
    cancelServiceChat.call(this)
    discardPendingLoads(this)
    this.resetAnswers()
  },
  async onPullDownRefresh() {
    await this.load()
    wx.stopPullDownRefresh()
  },
  // 刷新及卸载同时作废答案、待展开的渲染回调和折叠清理。
  resetAnswers() {
    this.answers = []
    this.pendingPanel = null
    if (this.cleanup) this.cleanup.forEach((timer) => clearTimeout(timer))
    this.cleanup = new Map()
  },
  // 直达和刷新都重新核验；只有当前代次的成功响应能通知来源页移除分类。
  load() {
    this.resetAnswers()
    if (this.data.items.length) this.setData({ items: [], expanded: [] })
    return loadPageData(this, fetchGuide, (sections) => {
      const section = sections.find((item) => item.category === this.category)
      if (!section || !section.items.length) {
        const channel = this.getOpenerEventChannel && this.getOpenerEventChannel()
        if (channel && channel.emit) channel.emit('categoryGone', this.category)
        throw new ContentError(CATEGORY_GONE, 404, true)
      }
      this.answers = section.items.map((item) => item.answer)
      return { status: 'ready', items: section.items.map(({ question }, id) => ({ id, question })) }
    })
  },
  // TDesign 1.17 在受控 value 改变时立即测高。先让答案渲染完成，再展开最新一次选择。
  changePanel(event) {
    const value = event.detail.value
    const index = value[0]
    if (value.length && !Number.isInteger(index)) return
    if (index !== undefined && !this.data.items[index]) return
    const pending = { index }
    this.pendingPanel = pending
    const answers = this.answers
    // 被快速切换打断的渲染只清理自己的答案，不改变最新面板。
    const apply = () => {
      if (answers !== this.answers) return
      if (this.pendingPanel !== pending) return this.clearLater(index)
      const previous = this.data.expanded[0]
      this.setData({ expanded: value }, () => {
        if (answers === this.answers) this.clearLater(previous)
      })
    }
    if (!value.length) return apply()
    clearTimeout(this.cleanup.get(index))
    this.cleanup.delete(index)
    this.setData({ [`items[${index}].answer`]: answers[index] }, apply)
  },
  // 组件折叠耗时 300ms；动画结束后才清空，保留已重开或正在等待测高的答案。
  clearLater(index) {
    if (index === undefined || this.pendingPanel.index === index || this.data.expanded[0] === index) return
    clearTimeout(this.cleanup.get(index))
    this.cleanup.set(index, setTimeout(() => {
      this.cleanup.delete(index)
      if (this.data.expanded[0] !== index && this.pendingPanel.index !== index) {
        this.setData({ [`items[${index}].answer`]: '' })
      }
    }, 400))
  },
  retry() {
    this.load()
  },
  // 问管家：直接打开微信客服 YuMi小管家，打不开时退回门店电话（直连客服 Spec K2）。
  askHost() {
    return openServiceChat(this)
  },
  // 状态块按钮：出错时重试，分类不存在时回到服务页。
  onStateAction() {
    if (this.data.status === 'error') this.retry()
    else wx.navigateBack({ fail: () => wx.switchTab({ url: '/pages/services/index' }) })
  },
})
