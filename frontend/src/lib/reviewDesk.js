import { decideReview, requestReview, requestReviewQueue } from './api.js'
import { createRequestState } from './requestState.js'

export const statusLabels = {
  pending_manual_review: '待复核',
  approved: '核验通过',
  rejected: '核验未通过'
}
export const pageSize = 10

export function initialDesk() {
  return { admin: false, status: 'pending_manual_review', offset: 0, rows: [], total: 0,
    reviewId: '', detail: null, reason: '', decision: '', loading: false, saving: false,
    queueError: '', error: '', notice: '', needsRefresh: false }
}

function errorText(error) {
  return ({ 401: '请在连接配置中填写有效的访问 Token。', 403: '当前账号没有管理员权限。',
    404: '未找到可访问的核验单，请核对单号及沙盒配置。', 503: '复核服务暂不可用，请稍后刷新。' })[error.status]
    || '读取失败，请检查连接后重试。'
}

export function createReviewDesk(settings, state, api = { queue: requestReviewQueue, get: requestReview, decide: decideReview }) {
  const requests = createRequestState(settings)

  function reset(admin = false) {
    requests.invalidate()
    Object.assign(state, initialDesk(), { admin })
  }

  async function queue(status = state.status, offset = 0) {
    const request = requests.begin('queue')
    state.status = status
    state.offset = offset
    state.loading = true
    state.queueError = ''
    state.rows = []
    state.total = 0
    try {
      const data = await api.queue(request.settings, status, offset, pageSize)
      if (!request.isCurrent()) return
      if (offset > 0 && data.total <= offset) {
        await queue(status, Math.max(0, Math.floor((data.total - 1) / pageSize) * pageSize))
        return
      }
      state.total = data.total
      state.rows = data.items
    } catch (error) {
      if (request.isCurrent()) state.queueError = errorText(error)
    } finally {
      if (request.isCurrent()) state.loading = false
    }
  }

  async function open(id) {
    if (state.saving) return
    const request = requests.begin('detail')
    const reviewId = id.trim().toUpperCase()
    Object.assign(state, { detail: null, error: '', notice: '', decision: '', reason: '', reviewId, needsRefresh: false })
    if (!reviewId) return
    try {
      const detail = await api.get(request.settings, reviewId, state.admin)
      if (request.isCurrent()) state.detail = detail
    } catch (error) {
      if (request.isCurrent()) state.error = error.status === 422
        ? '请核对核验单号，复制以 RFD- 开头的完整编号。' : errorText(error)
    }
  }

  async function submit() {
    const detail = state.detail
    const reason = state.reason.trim()
    if (!state.admin || !detail || detail.status !== 'pending_manual_review' || state.needsRefresh ||
        state.saving || !['approved', 'rejected'].includes(state.decision) || !reason || reason.length > 500) return
    const request = requests.begin('decision')
    state.saving = true
    state.error = ''
    try {
      const result = await api.decide(request.settings, detail.review_id, state.decision, reason)
      if (!request.isCurrent()) return
      state.detail = result
      state.notice = '核验决定已记录。'
      await queue(state.status, state.offset)
    } catch (error) {
      if (!request.isCurrent()) return
      if (error.status === 409 || !error.status || error.status >= 500) {
        state.needsRefresh = true
        state.error = error.status === 409 ? '这张核验单已有处理结果，请刷新详情。' : '提交结果尚未确认，请刷新详情核对。'
      } else {
        state.error = error.status === 422 ? '请核对审核决定和原因。' : errorText(error)
      }
    } finally {
      if (request.isCurrent()) state.saving = false
    }
  }

  return { reset, queue, open, submit, dispose: () => requests.invalidate() }
}
