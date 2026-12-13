// 服务：两列知识分类卡片，点进分类看问答；卡片下方是联系管家（三标签 Spec F3，质感 Spec T5）。
const { fetchGuide, loadPageData, discardPendingLoads } = require('../../utils/content')
const { serviceCards, motionClass } = require('../../utils/format')
const { openServiceChat, cancelServiceChat } = require('../../utils/service-chat')

Page({
  data: {
    motion: motionClass(),
    status: 'loading',
    message: '',
    categories: [],
  },
  onLoad() {
    this.load()
  },
  onHide: cancelServiceChat,
  // 页面销毁后不再处理咨询和加载结果。
  onUnload() {
    cancelServiceChat.call(this)
    discardPendingLoads(this)
  },
  async onPullDownRefresh() {
    await this.load()
    wx.stopPullDownRefresh()
  },
  load() {
    return loadPageData(this, fetchGuide, (sections) => {
      const categories = serviceCards(sections)
      return { status: categories.length ? 'ready' : 'empty', categories }
    })
  },
  retry() {
    this.load()
  },
  // 问管家：直接打开微信客服 YuMi小管家，打不开时退回门店电话（直连客服 Spec K2）。
  askHost() {
    return openServiceChat(this)
  },
  // 状态块按钮只剩出错时的重试；没有分类时的「问管家」走 askHost，不经这里（直连客服 Spec K2）。
  onStateAction() {
    return this.retry()
  },
  // 分类名是后台自由文字，作为参数传递前必须编码。
  openCategory(event) {
    const name = event.currentTarget.dataset.name
    const generation = this.loadGenerations.status
    wx.navigateTo({
      url: `/pages/services/category?name=${encodeURIComponent(name)}`,
      events: {
        // 仅接受本次打开的分类核验结果，不能改动已刷新或卸载的列表。
        categoryGone: (removed) => {
          if (removed !== name || this.loadGenerations.status !== generation) return
          const categories = this.data.categories.filter((item) => item.name !== name)
          this.setData({ categories, status: categories.length ? 'ready' : 'empty' })
        },
      },
    })
  },
})
