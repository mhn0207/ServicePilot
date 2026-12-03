<template>
  <section class="page page-reviews">
    <div class="page-heading"><div class="heading-copy">
      <h1>人工复核</h1>
      <p>跟踪沙盒账单核验申请。审核决定仅记录核验结论，不会执行退款。</p>
    </div></div>
    <div class="review-tabs" aria-label="复核视图">
      <button type="button" :aria-pressed="!state.admin" :disabled="state.saving" @click="mode(false)">查询我的核验单</button>
      <button type="button" :aria-pressed="state.admin" :disabled="state.saving" @click="mode(true)">管理员队列</button>
    </div>
    <div class="review-grid" :class="{ 'has-queue': state.admin }">
      <section v-if="state.admin" class="workspace-card">
        <div class="review-heading"><h2>审核队列</h2>
          <button class="text-button" :disabled="state.saving || state.loading" @click="desk.queue(state.status, state.offset)">刷新队列</button>
        </div>
        <label class="review-filter">状态
          <select :value="state.status" :disabled="state.saving" @change="desk.queue($event.target.value)">
            <option v-for="(label, value) in statusLabels" :key="value" :value="value">{{ label }}</option>
            <option value="all">全部</option>
          </select>
        </label>
        <p v-if="state.queueError" role="alert">{{ state.queueError }}</p>
        <p v-else-if="state.loading" role="status">正在读取队列…</p>
        <p v-else-if="!state.rows.length" class="muted">当前状态下没有核验单。</p>
        <ul v-else class="review-rows">
          <li v-for="item in state.rows" :key="item.review_id"><button class="review-row" :disabled="state.saving"
            :aria-pressed="state.detail?.review_id === item.review_id" @click="desk.open(item.review_id)">
            <span><strong>{{ item.order_id }}</strong> · {{ statusLabels[item.status] || item.status }}</span>
            <small>{{ item.review_id }}</small>
          </button></li>
        </ul>
        <div v-if="state.total > pageSize" class="review-pager">
          <button class="text-button" :disabled="state.saving || !state.offset" @click="desk.queue(state.status, state.offset-pageSize)">上一页</button>
          <span>{{ state.offset+1 }}–{{ Math.min(state.offset+pageSize, state.total) }} / {{ state.total }}</span>
          <button class="text-button" :disabled="state.saving || state.offset+pageSize >= state.total" @click="desk.queue(state.status, state.offset+pageSize)">下一页</button>
        </div>
      </section>
      <section class="workspace-card">
        <form v-if="!state.admin" @submit.prevent="desk.open(state.reviewId)">
          <label><span>核验单号</span><input v-model="state.reviewId" placeholder="RFD-…" required /></label>
          <button>查询进度</button>
        </form>
        <h2 v-else>核验详情</h2>
        <p v-if="state.error" role="alert">{{ state.error }}</p>
        <p v-if="state.notice" role="status">{{ state.notice }}</p>
        <p v-if="!state.detail && state.admin" class="muted">选择核验单，查看流水证据与处理记录。</p>
        <article v-if="state.detail" class="review-detail">
          <div class="review-heading"><strong>{{ state.detail.order_id }}</strong><b>{{ statusLabels[state.detail.status] || state.detail.status }}</b></div>
          <small>{{ state.detail.review_id }}</small>
          <p v-if="state.detail.reason">审核原因 · {{ state.detail.reason }}</p>
          <p v-if="state.detail.decided_at">处理时间 · {{ state.detail.decided_at }}</p>
          <p v-if="state.detail.reviewer_id">审核人 · {{ state.detail.reviewer_id }}</p>
          <template v-if="state.detail.ledger">
            <h3>账单流水证据</h3>
            <p>{{ state.detail.ledger.product }} · {{ state.detail.ledger.currency }}</p>
            <ul class="review-rows"><li v-for="entry in state.detail.ledger.entries" :key="entry.entry_id" class="ledger-line">
              <span>{{ entry.entry_id }}</span><strong>{{ (entry.amount_cents / 100).toFixed(2) }} ·
                {{ {settled:'已入账', authorization_hold:'预授权冻结（未入账）'}[entry.status] || entry.status }}</strong>
            </li></ul>
          </template>
          <button v-if="state.needsRefresh" class="quiet-button" @click="desk.open(state.detail.review_id)">刷新详情</button>
          <form v-else-if="state.admin && state.detail.status === 'pending_manual_review'" @submit.prevent="desk.submit()">
            <label><span>复核决定</span><select v-model="state.decision" required :disabled="state.saving">
              <option disabled value="">请选择决定</option><option value="approved">核验通过</option><option value="rejected">核验未通过</option>
            </select></label>
            <label><span>审核原因（客户可见）</span><textarea v-model="state.reason" required maxlength="500" rows="2" :disabled="state.saving"></textarea></label>
            <button :disabled="state.saving || !state.decision || !state.reason.trim()">提交复核决定</button>
          </form>
        </article>
      </section>
    </div>
  </section>
</template>
<script setup>
import { onBeforeUnmount, reactive, watch } from 'vue'
import { createReviewDesk, initialDesk, pageSize, statusLabels } from '../lib/reviewDesk.js'
const props = defineProps({settings: {type: Object, required: true}})
const state = reactive(initialDesk())
const desk = createReviewDesk(props.settings, state)
function mode(admin) {
  if (admin === state.admin) return
  desk.reset(admin)
  if (admin) desk.queue()
}
watch(() => [props.settings.endpoint, props.settings.userId, props.settings.pythonToken], () => desk.reset())
onBeforeUnmount(desk.dispose)
</script>
<style scoped>
.review-tabs, .review-heading, .review-pager, .ledger-line { display:flex; align-items:center; gap:12px; }
.review-tabs { margin-bottom:20px; }
.review-tabs button[aria-pressed=false] { color:var(--ink); background:var(--soft); }
.review-grid { display:grid; gap:20px; max-width:720px; }
.review-grid.has-queue { max-width:none; grid-template-columns:minmax(230px,.8fr) minmax(300px,1.3fr); align-items:start; }
.review-heading, .review-pager, .ledger-line { justify-content:space-between; flex-wrap:wrap; }
.review-filter, .review-detail form, .review-detail h3 { margin-top:18px; }
select { color:var(--ink); border:1px solid var(--line-strong); background:white; border-radius:6px; padding:8px; }
.review-filter select { margin-left:8px; }
.review-rows { list-style:none; padding:0; margin:8px 0; }
.review-row { display:grid; text-align:left; justify-content:start; gap:4px; width:100%; color:var(--ink); background:var(--soft); padding:12px; margin-bottom:5px; }
.review-row small, .review-detail small { font-size:11px; color:var(--muted); overflow-wrap:anywhere; }
.review-row:hover:not(:disabled), .review-row[aria-pressed=true] { background:#e9eeeb; color:var(--ink); }
.review-detail { margin-top:18px; overflow-wrap:anywhere; }
.review-detail p, .review-detail small, .review-detail h3, .review-heading + p { display:block; margin-top:8px; }
.review-detail p, .ledger-line, .review-pager { font-size:13px; }
.ledger-line { padding:10px 0; border-bottom:1px solid var(--line); }
.review-detail b, [role=status] { color:var(--success); }
[role=alert] { color:var(--danger); margin:12px 0; }
@media (max-width:900px) { .review-grid.has-queue { grid-template-columns:minmax(0,1fr); } }
</style>
