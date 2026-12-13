// 房间详情：照片轮播、基本信息、简介与设施；不显示价格房态，预订咨询转管家（Spec F5）。
const { fetchRoom, loadPageData, discardPendingLoads } = require('../../utils/content')
const { specLine, motionClass } = require('../../utils/format')
const { openServiceChat, cancelServiceChat } = require('../../utils/service-chat')

// 轮播项带读屏文字（到店体验 Spec R3）：TDesign 轮播只从对象项读取 ariaLabel，纯地址字符串读不出内容。
// 放大预览仍用 room.photos 这份地址列表。
function photoItems(room) {
  const total = room.photos.length
  return room.photos.map((url, i) => ({
    value: url,
    ariaLabel: `${room.name}，第 ${i + 1} 张，共 ${total} 张，点按放大`,
  }))
}

Page({
  data: {
    motion: motionClass(),
    photoReady: false,
    // gone：房间已下架或不存在，不提供重试。
    status: 'loading',
    message: '',
    room: null,
    skeletonRows: [{ width: '56%', height: '48rpx' }, { width: '40%' }, 1, 1, { width: '70%' }],
    // 多张照片时右下角显示「1/5」，让客人知道还能往后翻。
    swiperNavigation: { type: 'fraction' },
  },
  // 轮播共用图片样式，只在首次成功加载时淡入一次，滑动不重播。
  onPhotoLoad() {
    if (!this.data.photoReady) this.setData({ photoReady: true })
  },
  // 首次进入页面即加载公开信息。
  onLoad(options) {
    this.roomId = options.id
    this.load()
  },
  onHide: cancelServiceChat,
  // 页面销毁后不再处理咨询和加载结果。
  onUnload() {
    cancelServiceChat.call(this)
    discardPendingLoads(this)
  },
  // 新的房间数据重新等待轮播首次加载。
  load() {
    return loadPageData(this, () => fetchRoom(this.roomId), (room) => {
      wx.setNavigationBarTitle({ title: room.name })
      return { status: 'ready', photoReady: false, room: { ...room, specLine: specLine(room), photoItems: photoItems(room) } }
    })
  },
  retry() {
    this.load()
  },
  // 点轮播图看大图，可左右滑动浏览全部照片。
  previewPhoto(event) {
    const photos = this.data.room ? this.data.room.photos : []
    const current = photos[event.detail.index]
    if (current) wx.previewImage({ current, urls: photos })
  },
  // 问管家：直接打开微信客服 YuMi小管家，打不开时退回门店电话（直连客服 Spec K2）。
  askHost() {
    return openServiceChat(this)
  },
  // 状态块按钮：下架时回列表，出错时重试。
  onStateAction() {
    if (this.data.status === 'gone') this.backToList()
    else this.retry()
  },
  backToList() {
    wx.navigateBack({ fail: () => wx.switchTab({ url: '/pages/home/index' }) })
  },
})
