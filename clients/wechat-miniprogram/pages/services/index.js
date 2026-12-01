// 服务：两列知识分类卡片，点进分类看问答；卡片下方是联系管家（三标签 Spec F3，质感 Spec T5）。
const { fetchGuide, loadPageData, discardPendingLoads } = require('../../utils/content')
const { serviceCards } = require('../../utils/format')
const { openServiceChat } = require('../../utils/service-chat')

Page({
  data: {
    status: 'loading',
    message: '',
    categories: [],
  },
  onLoad() {
    this.load()
  },
  onUnload() {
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
    return openServiceChat()
  },
  // 状态块按钮只剩出错时的重试；没有分类时的「问管家」走 askHost，不经这里（直连客服 Spec K2）。
  onStateAction() {
    return this.retry()
  },
  // 分类名是后台自由文字，作为参数传递前必须编码。
  openCategory(event) {
    const name = event.currentTarget.dataset.name
    wx.navigateTo({ url: `/pages/services/category?name=${encodeURIComponent(name)}` })
  },
})
