// 「问管家」：直接打开企业微信的微信客服会话，AI 与人工都在那边回复（直连客服 Spec K1）。
// 企业 ID 与客服链接都是公开值。前提：企业微信已认证且与小程序同一主体，小程序后台「客服 → 微信客服」
// 已接入该企业 ID（2026-12-02 核对通过）。11-03 曾因企业微信未认证报 not bind，改过原生客服按钮。
const { fetchHome } = require('./content')
const { dialNumber } = require('./format')

// 企业微信企业 ID 与机器人所用微信客服账号 YuMi小管家 的客服链接（2026-12-02 在企业微信后台核对）。
const CORP_ID = 'ww6412ad55e27f12dd'
const SERVICE_URL = 'https://work.weixin.qq.com/kfid/kfc6727f14ed9ac0252'

const UNAVAILABLE = '暂时无法打开客服，请稍后再试'

// 微信回调可能在切页后才到。每次操作独占入口，旧操作不能释放新锁。
let active

// 只取消所属页面的咨询，避免上一页卸载时影响新页面。
function cancelServiceChat() {
  if (active && active.page === this) active.finish()
}

// 微信缺少接口或同步抛错时与异步失败同路，Promise 只采纳第一次回调。
function invoke(method, options) {
  return new Promise((resolve, reject) => {
    wx[method]({ ...options, success: resolve, fail: reject })
  })
}

// 必须在点击栈中直接调起客服；失败后独立取新号，等待客人确认期间仍防重。
async function openServiceChat(page) {
  if (active) return
  let release
  const cancelled = new Promise((resolve) => { release = resolve })
  const task = {
    page,
    // 取消等待并使迟到的客服、网络及弹窗回调全部失效。
    finish() {
      if (active !== task) return
      active = null
      clearTimeout(hint)
      clearTimeout(timeout)
      release()
    },
  }
  active = task
  const hint = setTimeout(() => {
    if (active === task) wx.showToast({ title: '正在联系管家…', icon: 'none', mask: false, duration: 1000 })
  }, 300)
  // 微信调起无回调或网络悬挂时允许重试，不给客人的确认操作设倒计时。
  const timeout = setTimeout(() => {
    if (active !== task) return
    task.finish()
    wx.showToast({ title: UNAVAILABLE, icon: 'none' })
  }, 12000)
  try {
    try {
      await Promise.race([invoke('openCustomerServiceChat', {
        extInfo: { url: SERVICE_URL }, corpId: CORP_ID,
      }), cancelled])
      return
    } catch (error) {
      if (active !== task) return
    }
    const home = await Promise.race([fetchHome(), cancelled])
    if (active !== task) return
    const phone = home.store && home.store.phone
    const number = dialNumber(phone || '')
    if (!/\d/.test(number)) throw new Error(UNAVAILABLE)
    clearTimeout(hint)
    clearTimeout(timeout)
    const result = await Promise.race([invoke('showModal', {
      title: '暂时打不开在线客服',
      content: `拨打门店电话 ${phone}？`,
      confirmText: '拨打',
    }), cancelled])
    if (active === task && result && result.confirm === true) {
      // 系统拨号界面取消也会触发 fail，不重复提示。
      await Promise.race([invoke('makePhoneCall', { phoneNumber: number }).catch(() => {}), cancelled])
    }
  } catch (error) {
    if (active === task) wx.showToast({ title: UNAVAILABLE, icon: 'none' })
  } finally {
    task.finish()
  }
}

module.exports = { openServiceChat, cancelServiceChat }
