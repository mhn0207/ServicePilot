<template>
  <div class="app-shell" :class="`view-${activeView}`">
    <aside class="navigation-rail" aria-label="主导航">
      <a class="brand" href="#" @click.prevent="activeView = 'chat'" aria-label="ServicePilot 首页">
        <span class="brand-mark">SP</span>
        <span class="brand-name">ServicePilot</span>
      </a>
      <button class="new-chat-button" @click="activeView = 'chat'; clearConversation()">
        <AppIcon name="plus" />
        <span>新对话</span>
      </button>
      <span class="nav-caption">工作空间</span>
      <nav class="view-nav">
        <button
          v-for="view in views"
          :key="view.id"
          :aria-label="view.label"
          :class="{ active: activeView === view.id }"
          :aria-current="activeView === view.id ? 'page' : undefined"
          @click="activeView = view.id"
        >
          <AppIcon :name="view.icon" />
          <span>{{ view.label }}</span>
          <AppIcon class="nav-chevron" name="chevron" />
        </button>
      </nav>
      <div class="rail-bottom">
        <a class="docs-link" aria-label="API 文档" :href="docsUrl" target="_blank" rel="noreferrer">
          <AppIcon name="document" />
          <span>API 文档</span>
          <AppIcon name="northeast" />
        </a>
        <button class="user-button" aria-label="当前用户与会话配置" @click="openConnection">
          <span class="avatar">{{ userInitial }}</span>
          <span>
            <strong>{{ settings.userId || 'anonymous' }}</strong>
            <small>企业服务工作空间</small>
          </span>
          <AppIcon name="sliders" />
        </button>
      </div>
    </aside>
    <main class="workspace">
      <header class="topbar">
        <div class="page-breadcrumb">
          <span>工作空间</span>
          <AppIcon name="chevron" />
          <strong>{{ currentView.label }}</strong>
        </div>
        <a class="mobile-brand" href="#" @click.prevent="activeView = 'chat'" aria-label="ServicePilot 首页">
          <span class="brand-mark">SP</span>
          <span>ServicePilot</span>
        </a>
        <div class="topbar-tools">
          <span class="connection-status" :title="statusText || healthLabel">
            <i :class="healthOk ? 'online' : 'offline'"></i>
            {{ healthOk ? '已连接' : healthLabel === '未检查' ? '连接中' : '未连接' }}
          </span>
          <button class="icon-button settings-button" aria-label="连接配置" title="连接配置" @click="openConnection">
            <AppIcon name="sliders" />
          </button>
        </div>
      </header>
      <div v-if="toast" class="toast" role="status">
        <AppIcon name="chat" />
        {{ toast }}
      </div>
      <section v-if="activeView === 'chat'" class="page-chat">
        <div class="chat-toolbar">
          <span class="conversation-label">
            {{ messages.length ? '当前对话' : '新对话' }}
            <span v-if="messages.length" class="conversation-count">{{ messages.length }} 条消息</span>
          </span>
          <div class="chat-toolbar-actions">
            <button class="icon-button" @click="clearConversation" aria-label="新对话" title="新对话">
              <AppIcon name="compose" />
            </button>
            <button class="trace-toggle" @click="inspectorDialog.showModal()">
              <AppIcon name="panel" />
              <span>运行详情</span>
            </button>
          </div>
        </div>
        <p v-if="historyError" role="alert">{{ historyError }} <button @click="restoreConversation" :disabled="busy">重试恢复</button>，或选择“新对话”。</p>
        <p v-else-if="busy && pendingAction === 'history'" role="status">正在恢复近期消息…</p>
        <div class="conversation-layout" :class="{ 'has-conversation': messages.length }">
          <section class="conversation" :class="{ 'is-empty': !messages.length }" aria-label="服务协同对话">
            <div class="messages" ref="messageList" role="log" aria-label="对话消息" aria-live="polite" :aria-busy="busy && pendingAction === 'chat'">
              <div v-if="!messages.length" class="welcome">
                <div class="welcome-mark" aria-hidden="true">SP</div>
                <h1>今天，需要解决什么？</h1>
                <p>围绕企业服务请求，让专业 Agent 基于知识与证据协同处理。</p>
              </div>
              <template v-else>
                <article v-for="item in messages" :key="item.id" :class="['message', item.role, { 'message-error': item.error }]">
                  <span v-if="item.role === 'assistant'" class="message-avatar">SP</span>
                  <div class="message-content">
                    <div class="message-meta">
                      <strong>{{ item.role === 'user' ? '你' : 'ServicePilot' }}</strong>
                      <span v-if="item.error" class="error-label">请求失败</span>
                      <small v-else-if="item.role === 'assistant'">Agent</small>
                    </div>
                    <p>{{ item.content }}</p>
                    <small v-if="item.error && item.clientRequestId" class="muted">请求 ID · {{ item.clientRequestId }}</small>
                    <button
                      v-if="item.id === failedChat?.id"
                      class="chat-retry"
                      type="button"
                      :disabled="busy"
                      @click="performAction('chat', sendMessage, failedChat)"
                    >重试此请求</button>
                    <span v-if="item.meta && !item.error" class="agent-tag">
                      <AppIcon name="route" />
                      {{ item.meta }}
                    </span>
                    <details v-if="item.trace?.toolCalls?.length || item.trace?.toolsUsed?.length" class="message-trace">
                      <summary>
                        <AppIcon name="chevron" />
                        <span>工具调用</span>
                        <span class="count-tag">{{ item.trace.toolCalls?.length || 0 }}</span>
                      </summary>
                      <div v-for="(call, index) in item.trace.toolCalls" :key="`${item.id}-${index}`" class="trace-call-item">
                        <div class="trace-call-meta">
                          <strong>{{ call.tool_name || 'unknown_tool' }}</strong>
                          <span :class="call.success ? 'success' : 'danger'">{{ call.success ? '成功' : '失败' }}</span>
                        </div>
                        <pre>{{ formatJson(call.input || {}) }}</pre>
                      </div>
                      <p v-if="!item.trace.toolCalls?.length" class="muted">已调用：{{ item.trace.toolsUsed.join(' · ') }}</p>
                    </details>
                    <button
                      v-if="item.role === 'assistant' && !item.error"
                      class="icon-button copy-button"
                      @click="copyMessage(item.content)"
                      aria-label="复制回复"
                      title="复制回复"
                    >
                      <AppIcon name="copy" />
                    </button>
                  </div>
                </article>
              </template>
            </div>
            <div class="composer-area">
              <div v-if="busy && pendingAction === 'chat'" class="thinking" role="status">
                <span class="thinking-dots" aria-hidden="true"><i></i><i></i><i></i></span>
                <span>{{ chatProgress }}</span>
              </div>
              <form class="composer" @submit.prevent="performAction('chat', sendMessage)">
                <textarea
                  ref="composerInput"
                  v-model="draft"
                  rows="2"
                  aria-label="业务请求"
                  placeholder="输入你的问题…"
                  @keydown.meta.enter.prevent="performAction('chat', sendMessage)"
                  @keydown.ctrl.enter.prevent="performAction('chat', sendMessage)"
                >
                </textarea>
                <div class="composer-bottom">
                  <span class="routing-label">
                    <AppIcon name="route" />
                    自动路由
                  </span>
                  <div class="send-controls">
                    <button v-if="pendingRecovery" class="chat-retry" type="button"
                      @click="performAction('chat', sendMessage, pendingRecovery)">恢复上次请求</button>
                    <span class="keyboard-hint">⌘ / Ctrl + Enter</span>
                    <button
                      class="send-button"
                      type="submit"
                      :disabled="busy || !!historyError || !draft.trim()"
                      :aria-label="busy && pendingAction === 'chat' ? '处理中' : '发送'"
                      :title="busy && pendingAction === 'chat' ? '处理中' : '发送'"
                    >
                      <AppIcon :name="busy && pendingAction === 'chat' ? 'refresh' : 'arrow'" :class="{ spinning: busy && pendingAction === 'chat' }" />
                    </button>
                  </div>
                </div>
              </form>
              <div v-if="!messages.length" class="prompt-grid">
                <button v-for="prompt in prompts" :key="prompt.label" @click="usePrompt(prompt.text)">
                  <AppIcon :name="prompt.label === '支付争议' ? 'route' : prompt.label === '技术排查' ? 'sliders' : 'document'" />
                  <span>
                    <strong>{{ prompt.label }}</strong>
                    <small>{{ prompt.label === '支付争议' ? '核对订单与支付争议' : prompt.label === '技术排查' ? '排查认证与服务异常' : '咨询企业开票与订阅' }}</small>
                  </span>
                  <AppIcon class="prompt-arrow" name="northeast" />
                </button>
              </div>
              <p class="composer-note">AI 生成的内容可能不准确，请结合业务规则核实。</p>
            </div>
          </section>
          <aside v-if="messages.length" class="inspector-desktop" aria-label="请求追踪与运行状态">
            <div class="inspector-heading">
              <AppIcon name="panel" />
              <h2>运行详情</h2>
            </div>
            <RequestInspector :last-response="lastResponse" :last-trace="lastTrace" :busy="busy && pendingAction === 'chat'" :monitor-data="monitorData" @refresh="loadMonitor" />
          </aside>
        </div>
      </section>
      <section v-else-if="activeView === 'knowledge'" class="page page-knowledge">
        <div class="page-heading">
          <div class="heading-copy">
            <span class="kicker">KNOWLEDGE OPERATIONS</span>
            <h1>知识库</h1>
            <p>管理业务知识，为每次回答提供依据。</p>
          </div>
          <div class="count-display">
            <strong>{{ knowledgeCount }}</strong>
            <span>知识片段</span>
          </div>
        </div>
        <KnowledgeDocuments :settings="settings" :revision="knowledgeRevision" @changed="knowledgeChanged" @access="knowledgeManageAccess = $event" />
        <div class="knowledge-layout">
          <section class="workspace-card search-workspace">
            <div class="card-heading">
              <div>
                <span class="kicker">RETRIEVAL</span>
                <h2>检索知识</h2>
              </div>
              <AppIcon name="search" />
            </div>
            <form class="search-line" @submit.prevent="performAction('search', searchKnowledge)">
              <input v-model="searchQuery" aria-label="检索问题" placeholder="例如：退款多久到账" />
              <button :disabled="busy || !searchQuery.trim()">
                <AppIcon name="search" />
                {{ busy && pendingAction === 'search' ? '检索中' : '搜索' }}
              </button>
            </form>
            <div v-if="searchResults.length" class="result-list">
              <article v-for="(item, index) in searchResults" :key="item.id || index" class="result-item">
                <span class="result-number">{{ String(index + 1).padStart(2, '0') }}</span>
                <div>
                  <div class="result-title">
                    <strong>{{ item.title || '未命名文档' }}</strong>
                    <small>相关度 {{ item.score ?? '—' }}</small>
                  </div>
                  <p>{{ item.content }}</p>
                </div>
              </article>
            </div>
            <div v-else class="workspace-empty">
              <AppIcon name="book" />
              <h3>{{ searchError ? '检索失败' : searched ? '暂未找到相关知识' : '搜索你的知识库' }}</h3>
              <p>{{ searchError || (searched ? '尝试换一个问题，或添加更多知识文档。' : '输入业务请求，查看最相关的知识片段。') }}</p>
            </div>
          </section>
          <section v-if="knowledgeManageAccess === 'allowed'" class="workspace-card import-workspace">
            <div class="card-heading">
              <div>
                <span class="kicker">INGESTION</span>
                <h2>添加知识</h2>
              </div>
              <AppIcon name="document" />
            </div>
            <form @submit.prevent="performAction('import', submitKnowledge)">
              <label>
                <span>文档标题</span>
                <input v-model="docTitle" required placeholder="例如：退款补充政策" />
              </label>
              <label>
                <span>知识内容</span>
                <textarea v-model="docContent" required rows="7" placeholder="输入企业服务规范、合同政策或排障流程"></textarea>
              </label>
              <div class="side-actions">
                <button :disabled="busy || !docTitle.trim() || !docContent.trim()">
                  <AppIcon name="arrow" />
                  {{ busy && pendingAction === 'import' ? '添加中' : '添加文档' }}
                </button>
                <label class="upload-button" :class="{ disabled: busy }">
                  <AppIcon name="upload" />
                  上传文件
                  <input :disabled="busy" type="file" accept=".txt,.md,.json" @change="performAction('upload', handleUpload, $event)" />
                </label>
              </div>
              <p class="form-hint">支持 TXT、Markdown、JSON，最大 10 MB。</p>
            </form>
          </section>
        </div>
        <section class="workspace-card skills-workspace">
          <div class="card-heading">
            <div>
              <span class="kicker">LOADED SKILLS</span>
              <h2>已加载能力</h2>
            </div>
            <button class="text-button" :disabled="busy" @click="performAction('skills', reloadSkillSet)">
              <AppIcon name="refresh" />
              重新加载
            </button>
          </div>
          <div class="skill-table">
            <div v-for="skill in skillsData.skills" :key="skill.name" class="skill-item">
              <span class="skill-dot"></span>
              <strong>{{ skill.name }}</strong>
              <span>{{ skill.description || '业务规范能力' }}</span>
              <small>{{ skill.content_chars || 0 }} chars</small>
            </div>
            <p v-if="!skillsData.skills?.length" class="skills-empty">暂无已加载能力，连接服务后刷新查看。</p>
          </div>
        </section>
      </section>
      <ReviewDesk v-else-if="activeView === 'reviews'" :settings="settings" />
      <section v-else class="page page-evaluation">
        <div class="page-heading">
          <div class="heading-copy">
            <span class="kicker">EVALUATION LAB</span>
            <h1>评测中心</h1>
            <p>检查意图识别、回复质量与回归结果。</p>
          </div>
          <button @click="performAction('evaluation', runEvaluation)" :disabled="busy">
            <AppIcon :name="busy && pendingAction === 'evaluation' ? 'refresh' : 'play'" :class="{ spinning: busy && pendingAction === 'evaluation' }" />
            {{ busy && pendingAction === 'evaluation' ? '评测运行中' : unknownEvalJobId ? '查询原任务' : '运行评测' }}
          </button>
        </div>
        <p v-if="evalError" role="alert">{{ evalError }}</p>
        <button v-if="unknownEvalJobId" :disabled="busy"
          @click="performAction('evaluation', runEvaluation, unknownEvalJobId)">另开新评测（可能再次计费）</button>
        <RagEvaluation :settings="settings" />
        <div v-if="evalData" class="evaluation-content">
          <div class="evaluation-summary">
            <div class="score-hero">
              <span>PASS RATE · 通过率</span>
              <strong :class="{ 'no-score': evalData.valid_total === 0 }">{{ evalData.valid_total === 0 ? '无有效评分' : formatPercent(evalData.pass_rate) }}</strong>
              <small>{{ evalData.passed }} / {{ evalData.valid_total ?? evalData.total }} 有效用例通过</small>
            </div>
            <div>
              <span>通过用例</span>
              <strong>{{ evalData.passed }}</strong>
            </div>
            <div>
              <span>总数 / 评分失败</span>
              <strong>
                {{ evalData.total }}
                <small> / {{ evalData.evaluation_errors ?? 0 }}</small>
              </strong>
            </div>
            <div>
              <span>回归问题</span>
              <strong :class="evalData.regressions?.length ? 'danger' : 'success'">{{ evalData.regressions?.length || 0 }}</strong>
            </div>
          </div>
          <div class="evaluation-layout">
            <section class="workspace-card">
              <div class="card-heading">
                <div>
                  <span class="kicker">QUALITY SCORES</span>
                  <h2>平均评分</h2>
                </div>
              </div>
              <p v-if="!Object.keys(evalData.avg_scores || {}).length" class="muted">没有有效评分，请查看失败原因。</p>
              <div class="score-list">
                <div v-for="(value, key) in evalData.avg_scores" :key="key">
                  <span>{{ key }}</span>
                  <i>
                    <b :style="{ width: `${Math.max(0, Math.min(Number(value) * 100, 100))}%` }"></b>
                  </i>
                  <strong>{{ Number(value).toFixed(2) }}</strong>
                </div>
              </div>
            </section>
            <section class="workspace-card">
              <div class="card-heading">
                <div>
                  <span class="kicker">RECOMMENDATIONS</span>
                  <h2>优化建议</h2>
                </div>
              </div>
              <p v-if="evalData.regression_note" class="muted">{{ evalData.regression_note }}</p>
              <div v-if="evalData.recommendations?.length" class="recommendations">
                <p v-for="(item, index) in evalData.recommendations" :key="index">{{ item }}</p>
              </div>
              <p v-else class="muted">本次评测没有返回额外建议。</p>
              <div v-for="(result, index) in evalData.regressions || []" :key="index" class="evaluation-warning">
                <strong class="danger">回归问题</strong>
                <p>{{ typeof result === 'string' ? result : formatJson(result) }}</p>
              </div>
              <div v-for="result in (evalData.results || []).filter(item => item.metadata?.judge_failed)" :key="result.test_id" class="evaluation-warning">
                <strong class="danger">{{ result.test_id }}：评分失败</strong>
                <p>{{ result.metadata.judge_error || '模型未返回有效评分' }}</p>
                <small>{{ result.metadata.judge_attempts ?? '—' }} 次尝试</small>
              </div>
            </section>
          </div>
        </div>
        <div v-else class="evaluation-empty">
          <span class="empty-emblem">
            <AppIcon name="chart" />
          </span>
          <h2>{{ busy && pendingAction === 'evaluation' ? '正在检验每一份答案。' : '了解 Agent 的表现' }}</h2>
          <p>{{ busy && pendingAction === 'evaluation' ? '评测需要一些时间，结果返回后会显示在这里。' : '运行一次评测，了解 Agent 的表现与改进空间。' }}</p>
          <div class="evaluation-dimensions">
            <span>意图识别</span>
            <span>回复质量</span>
            <span>回归检测</span>
          </div>
        </div>
      </section>
    </main>
    <dialog ref="inspectorDialog" class="inspector-dialog" @click="closeOnBackdrop" aria-labelledby="inspector-title">
      <div class="drawer-heading">
        <div>
          <AppIcon name="panel" />
          <h2 id="inspector-title">运行详情</h2>
        </div>
        <button class="icon-button" aria-label="关闭运行详情" @click="inspectorDialog.close()">
          <AppIcon name="close" />
        </button>
      </div>
      <RequestInspector :last-response="lastResponse" :last-trace="lastTrace" :busy="busy && pendingAction === 'chat'" :monitor-data="monitorData" @refresh="loadMonitor" />
    </dialog>
    <dialog ref="connectionDialog" class="connection-dialog" @click="closeOnBackdrop" aria-labelledby="connection-title">
      <div class="dialog-heading">
        <div>
          <span class="kicker">CONNECTION</span>
          <h2 id="connection-title">连接配置</h2>
        </div>
        <button class="icon-button" aria-label="关闭连接配置" @click="connectionDialog.close()">
          <AppIcon name="close" />
        </button>
      </div>
      <p class="dialog-description">配置 Python 服务与当前会话。</p>
      <form @submit.prevent="saveConnection">
        <label>
          <span>服务地址</span>
          <input v-model="connectionDraft.endpoint" required placeholder="/api/servicepilot 或 http://localhost:8000" />
          <small>使用代理路径或完整的 HTTP / HTTPS 地址。</small>
        </label>
        <label>
          <span>用户 ID</span>
          <input v-model="connectionDraft.userId" placeholder="u1001" />
        </label>
        <label>
          <span>会话 ID</span>
          <input v-model="connectionDraft.conversationId" placeholder="留空以自动生成" />
        </label>
        <label>
          <span>API 访问 Token（启用鉴权时填写，仅本页保存）</span>
          <input v-model="connectionDraft.pythonToken" type="password" autocomplete="off" placeholder="不是模型 API Key" />
        </label>
        <div class="dialog-health">
          <i :class="healthOk ? 'online' : 'offline'"></i>
          <span>{{ healthOk ? '服务已连接' : healthLabel }}</span>
          <button type="button" class="text-button" @click="checkHealth">
            检查当前连接
            <AppIcon name="refresh" />
          </button>
        </div>
        <details v-if="statusText" class="connection-detail">
          <summary>查看连接详情</summary>
          <pre>{{ statusText }}</pre>
        </details>
        <div class="dialog-actions">
          <button type="button" class="quiet-button" @click="connectionDialog.close()">取消</button>
          <button type="submit">
            保存配置
            <AppIcon name="check" />
          </button>
        </div>
      </form>
    </dialog>
  </div>
</template>

<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import {
  addKnowledge,
  apiBaseUrl,
  serviceOrigin,
  createInitialSettings,
  newRequestId,
  recoverableChatId,
  reloadSkills,
  requestChat,
  requestHealth,
  requestHistory,
  requestKnowledgeStats,
  requestMonitor,
  requestSearch,
  requestToolTrace,
  requestSkills,
  runEvaluation as requestEvaluation,
  saveSettings,
  uploadKnowledge
} from './lib/api'

import AppIcon from './components/AppIcon.vue'
import RequestInspector from './components/RequestInspector.vue'
import RagEvaluation from './components/RagEvaluation.vue'
import KnowledgeDocuments from './components/KnowledgeDocuments.vue'
import ReviewDesk from './components/ReviewDesk.vue'

import { createRequestState } from './lib/requestState'

const settings = reactive(createInitialSettings())
const requestState = createRequestState(settings)
const activeView = ref('chat')
const messages = ref([])
const historyError = ref('')
const draft = ref('')
const busy = ref(false)
const healthOk = ref(false)
const healthLabel = ref('未检查')
const statusText = ref('')
const knowledgeCount = ref('-')
const knowledgeRevision = ref(0)
const knowledgeManageAccess = ref('unknown')
const searchQuery = ref('退款多久能到账')
const searchResults = ref([])
const docTitle = ref('')
const docContent = ref('')
const messageList = ref(null)
const composerInput = ref(null)
const connectionDialog = ref(null)
const inspectorDialog = ref(null)
const connectionDraft = reactive({ endpoint: '', userId: '', conversationId: '', pythonToken: '' })
const pendingAction = ref('')
const chatProgress = ref('')
const failedChat = ref(null)
const pendingRecovery = ref(null)
const searched = ref(false)
const searchError = ref('')
const views = [
  { id: 'chat', label: '对话', icon: 'chat' },
  { id: 'reviews', label: '人工复核', icon: 'check' },
  { id: 'knowledge', label: '知识库', icon: 'book' },
  { id: 'evaluation', label: '评测', icon: 'chart' }
]
const prompts = [
  { label: '支付争议', text: '登录时报 401，同时订单 ORD-20261024 疑似重复扣款，请分别说明如何处理。' },
  { label: '技术排查', text: '企业服务登录返回 401，应该如何确认影响范围并排查认证问题？' },
  { label: '发票咨询', text: '企业订阅需要补开发票，应该准备哪些信息，哪些情况需要财务审核？' }
]
const currentView = computed(() => views.find(view => view.id === activeView.value))
const monitorData = ref({ agent_stats: {}, tool_stats: {}, active_alerts: [], suggestions: [] })
const skillsData = ref({ count: 0, skills: [], errors: [] })
const lastResponse = ref(null)
const lastTrace = ref(null)
const evalData = ref(null)
const evalError = ref('')
const unknownEvalJobId = ref('')
const toast = ref('')
let toastTimer
let messageSequence = 0
let knowledgeSearchRevision = 0
let chatController

const stageLabels = {
  lease_acquired: '已取得会话锁，正在读取上下文',
  agent_routing: '正在分派 Agent',
  composing: '正在合并 Agent 回复',
  committing: '正在保存会话结果',
  replayed: '正在取回已保存的回复'
}
const agentLabels = { billing: '账单', technical: '技术', general: '通用', escalation: '人工交接' }
const toolLabels = {
  query_sandbox_order_ledger: '正在核对沙盒账单流水',
  submit_sandbox_refund_review: '正在提交人工核验单',
  get_sandbox_refund_review: '正在查询人工核验单',
  search_knowledge_base: '正在查找相关知识'
}

const currentApiUrl = computed(() => apiBaseUrl(settings))
const docsUrl = computed(() => `${currentApiUrl.value}/docs`)
const userInitial = computed(() => (settings.userId || 'U').slice(0, 1).toUpperCase())

watch(() => settings.conversationId, persist)
watch(() => [settings.endpoint, settings.pythonToken, settings.userId, settings.conversationId,
  draft.value.trim(), busy.value, failedChat.value], async (_, __, onCleanup) => {
  let current = true
  onCleanup(() => { current = false })
  pendingRecovery.value = null
  const content = draft.value.trim()
  if (!content || busy.value || failedChat.value?.content === content) return
  const clientRequestId = await recoverableChatId({ ...settings }, content)
  if (current && clientRequestId) pendingRecovery.value = { content, clientRequestId, fromStorage: true }
})
onMounted(() => { restoreConversation(); refreshConsole() })
onBeforeUnmount(() => {
  requestState.invalidate()
  chatController?.abort()
  clearTimeout(toastTimer)
})

function persist() { saveSettings(settings) }

function performAction(name, action, ...args) {
  if (busy.value) return
  pendingAction.value = name
  return action(...args)
}

function openConnection() {
  connectionDraft.pythonToken = settings.pythonToken
  connectionDraft.endpoint = currentApiUrl.value
  connectionDraft.userId = settings.userId
  connectionDraft.conversationId = settings.conversationId
  connectionDialog.value.showModal()
}

function closeOnBackdrop(event) {
  const dialog = event.currentTarget
  if (event.target !== dialog) return
  const rect = dialog.getBoundingClientRect()
  if (event.clientX < rect.left || event.clientX > rect.right || event.clientY < rect.top || event.clientY > rect.bottom) dialog.close()
}

function saveConnection() {
  const endpoint = connectionDraft.endpoint.trim().replace(/\/+$/, '')
  const origin = serviceOrigin(endpoint)
  if (!origin || !(endpoint.startsWith('/') || /^https?:\/\//i.test(endpoint))) {
    showToast('请输入代理路径或 HTTP / HTTPS 服务地址')
    return
  }
  const draftToken = connectionDraft.pythonToken.trim()
  const originChanged = origin !== serviceOrigin(currentApiUrl.value)
  const token = originChanged && draftToken === settings.pythonToken ? '' : draftToken
  const accountOrServiceChanged = connectionDraft.userId.trim() !== settings.userId || endpoint !== currentApiUrl.value
  const credentialsChanged = token !== settings.pythonToken
  const changed = credentialsChanged || accountOrServiceChanged || connectionDraft.conversationId.trim() !== settings.conversationId
  if (accountOrServiceChanged || credentialsChanged) {
    draft.value = ''
    searchQuery.value = ''
    docTitle.value = ''
    docContent.value = ''
    knowledgeManageAccess.value = 'unknown'
  }
  if (changed) {
    requestState.invalidate()
    chatController?.abort()
    failedChat.value = null
    busy.value = false
    messages.value = []
    lastResponse.value = null
    lastTrace.value = null
    searchResults.value = []
    searched.value = false
    searchError.value = ''
    evalData.value = null
    evalError.value = ''
    unknownEvalJobId.value = ''
    monitorData.value = { agent_stats: {}, tool_stats: {}, active_alerts: [], suggestions: [] }
    skillsData.value = { count: 0, skills: [], errors: [] }
    knowledgeCount.value = '—'
    healthOk.value = false
    healthLabel.value = '未检查'
    statusText.value = ''
  }
  const identityChanged = accountOrServiceChanged || (credentialsChanged && !!settings.pythonToken)
  settings.endpoint = endpoint
  settings.pythonToken = token
  settings.userId = connectionDraft.userId.trim()
  settings.conversationId = identityChanged && connectionDraft.conversationId.trim() === settings.conversationId ? '' : connectionDraft.conversationId.trim()
  persist()
  connectionDialog.value.close()
  if (changed) restoreConversation()
  refreshConsole()
  showToast('连接配置已保存')
}

async function copyMessage(content) {
  try {
    await navigator.clipboard.writeText(content)
    showToast('回复已复制')
  } catch {
    showToast('复制失败，请手动选择回复文字')
  }
}

async function refreshConsole() {
  await Promise.allSettled([checkHealth(), loadStats(), loadMonitor(), loadSkills()])
}

async function checkHealth() {
  const request = requestState.begin('health')

  try {
    const data = await requestHealth(request.settings)
    if (!request.isCurrent()) return
    healthOk.value = data.status === 'ok'
    healthLabel.value = data.status || 'ok'
    statusText.value = JSON.stringify(data, null, 2)
  } catch (error) {
    if (!request.isCurrent()) return
    // 健康检查只更新状态，保留当前连接配置。
    healthOk.value = false
    healthLabel.value = '不可用'
    statusText.value = error.message
  }
}

async function loadStats() {
  const request = requestState.begin('stats')
  try {
    const data = await requestKnowledgeStats(request.settings)
    if (!request.isCurrent()) return
    knowledgeCount.value = data.total_chunks ?? data.totalChunks ?? '-'
  } catch {
    if (request.isCurrent()) knowledgeCount.value = '-'
  }
}

async function loadMonitor() {
  const request = requestState.begin('monitor')
  try {
    const data = await requestMonitor(request.settings)
    if (request.isCurrent()) monitorData.value = { ...data, loaded: true }
  } catch {
    if (request.isCurrent()) monitorData.value = { agent_stats: {}, tool_stats: {}, active_alerts: [], suggestions: [] }
  }
}

async function loadSkills() {
  const request = requestState.begin('skills')
  try {
    const data = await requestSkills(request.settings)
    if (request.isCurrent()) skillsData.value = data
  } catch {
    if (request.isCurrent()) skillsData.value = { count: 0, skills: [], errors: [] }
  }
}

async function reloadSkillSet() {
  const request = requestState.begin('action')
  busy.value = true
  try {
    const data = await reloadSkills(request.settings)
    if (!request.isCurrent()) return
    skillsData.value = data
    showToast('Skills 已重新加载')
  } catch (error) {
    if (!request.isCurrent()) return
    statusText.value = error.message
    showToast('Skills 加载失败')
  } finally { if (request.isCurrent()) busy.value = false }
}

function mergeRecoveredReceipt(items, receipt) {
  const { clientRequestId, question, answer } = receipt
  const index = items.findIndex((item, i) => item.role === 'assistant' && !item.error && (
    item.clientRequestId ? item.clientRequestId === clientRequestId
      : item.content === answer && items[i - 1]?.role === 'user'
        && !items[i - 1].clientRequestId && items[i - 1].content === question
  ))
  if (index >= 0) {
    items[index] = { ...items[index], clientRequestId, recoveredReceipt: receipt }
    return
  }
  const meta = '已恢复的请求回执'
  items.push({ id: createMessageId(), role: 'user', content: question, meta, clientRequestId },
    { id: createMessageId(), role: 'assistant', content: answer, meta, clientRequestId, recoveredReceipt: receipt })
}

async function restoreConversation() {
  const request = requestState.begin('action')
  historyError.value = ''
  if (!request.settings.conversationId) return
  busy.value = true
  pendingAction.value = 'history'
  try {
    const data = await requestHistory(request.settings)
    if (!request.isCurrent()) return
    const restored = data.messages.map(item => ({ id: createMessageId(), role: item.role,
      content: item.content, clientRequestId: item.client_request_id, meta: '已恢复的近期消息' }))
    for (const item of messages.value) {
      if (item.recoveredReceipt) mergeRecoveredReceipt(restored, item.recoveredReceipt)
    }
    messages.value = restored
    await nextTick()
    if (request.isCurrent()) messageList.value?.scrollTo({ top: messageList.value.scrollHeight })
  } catch {
    if (request.isCurrent()) historyError.value = '近期消息恢复失败，请检查连接及访问令牌后重试。'
  } finally {
    if (request.isCurrent()) busy.value = false
  }
}

function updateChatProgress(stage) {
  if (stage.step === 'intent_recognized') {
    chatProgress.value = '已识别意图，正在选择 Agent'
  } else if (stage.step === 'agent_routing' && stage.agents?.length) {
    chatProgress.value = `正在交由 ${stage.agents.map(agent => agentLabels[agent] || agent).join('、')} Agent 处理`
  } else if (stage.step === 'tool_call') {
    chatProgress.value = toolLabels[stage.tool] || `正在调用工具 ${stage.tool}`
  } else if (stageLabels[stage.step]) {
    chatProgress.value = stageLabels[stage.step]
  }
}

async function sendMessage(retry) {
  const content = retry?.content ?? draft.value.trim()
  if (!content || busy.value || historyError.value) return
  if (retry?.id) {
    messages.value = messages.value.filter(item => item.id !== retry.id)
  } else if (!retry?.fromStorage) {
    messages.value.push({ id: createMessageId(), role: 'user', content })
  }
  failedChat.value = null
  if (!retry || draft.value.trim() === content) draft.value = ''
  if (!retry && !settings.conversationId) {
    settings.conversationId = newRequestId()
    persist()
  }
  lastResponse.value = null
  lastTrace.value = null
  nextTick(() => messageList.value?.scrollTo({ top: messageList.value.scrollHeight, behavior: 'smooth' }))
  const request = requestState.begin('action')
  const controller = new AbortController()
  chatController = controller
  busy.value = true
  chatProgress.value = '正在连接并等待会话锁'
  try {
    const response = await requestChat(request.settings, content, {
      signal: controller.signal,
      retryId: retry?.clientRequestId,
      onStage(stage) { if (request.isCurrent()) updateChatProgress(stage) }
    })
    if (!request.isCurrent()) return
    if (response.conversationId && !settings.conversationId) {
      settings.conversationId = response.conversationId
      persist()
    }
    lastResponse.value = response
    if (retry?.fromStorage) {
      mergeRecoveredReceipt(messages.value, {
        clientRequestId: retry.clientRequestId, question: content, answer: response.response
      })
      await restoreConversation()
      void loadMonitor()
      return
    }
    const meta = [response.intent, response.agentTypes?.join(' + ') || response.primaryAgent || response.agentType, response.knowledgeUsed ? 'RAG' : '', response.escalated ? '建议人工介入' : ''].filter(Boolean).join(' · ')
    const id = createMessageId()
    messages.value.push({ id, role: 'assistant', content: response.response, meta, trace: null,
      clientRequestId: response.clientRequestId })
    void loadToolTrace(response.requestId, request).then(trace => {
      if (!trace || !request.isCurrent()) return
      lastTrace.value = trace
      const message = messages.value.find(item => item.id === id)
      if (message) message.trace = trace.trace
    })
    void loadMonitor()
  } catch (error) {
    if (!request.isCurrent()) return
    const id = createMessageId()
    messages.value.push({ id, role: 'assistant', content: error.message, meta: '请求失败', error: true, clientRequestId: error.clientRequestId })
    if (error.retryable !== false && (!error.status || error.status >= 500)) {
      failedChat.value = { id, content, clientRequestId: error.clientRequestId, fromStorage: retry?.fromStorage }
    }
  } finally {
    if (chatController === controller) chatController = null
    if (!request.isCurrent()) return
    busy.value = false
    await nextTick()
    messageList.value?.scrollTo({ top: messageList.value.scrollHeight, behavior: 'smooth' })
  }
}

function usePrompt(prompt) { draft.value = prompt; nextTick(() => composerInput.value?.focus()) }

function clearConversation() {
  requestState.invalidate()
  chatController?.abort()
  failedChat.value = null
  busy.value = false
  messages.value = []
  lastResponse.value = null
  lastTrace.value = null
  settings.conversationId = newRequestId()
  historyError.value = ''
  persist()
}

async function searchKnowledge() {
  if (!searchQuery.value.trim() || busy.value) return
  const request = requestState.begin('action')
  const revision = knowledgeSearchRevision
  searchError.value = ''
  searchResults.value = []
  searched.value = false
  busy.value = true
  try {
    const data = await requestSearch(request.settings, searchQuery.value, 5)
    if (!request.isCurrent() || revision !== knowledgeSearchRevision) return
    searchResults.value = data.results || []
    searched.value = true
    showToast(`检索完成，返回 ${searchResults.value.length} 条结果`)
  } catch (error) {
    if (!request.isCurrent() || revision !== knowledgeSearchRevision) return
    searchError.value = error.message
    statusText.value = error.message
    showToast('检索失败，请检查连接')
  } finally { if (request.isCurrent()) busy.value = false }
}

async function submitKnowledge() {
  if (!docTitle.value.trim() || !docContent.value.trim() || busy.value) return
  const request = requestState.begin('action')
  busy.value = true
  try {
    const data = await addKnowledge(request.settings, [{ title: docTitle.value.trim(), content: docContent.value.trim() }])
    if (!request.isCurrent()) return
    statusText.value = JSON.stringify(data, null, 2)
    await knowledgeChanged()
    if (!request.isCurrent()) return
    showToast('文档已添加')
    knowledgeRevision.value += 1
  } catch (error) {
    if (!request.isCurrent()) return
    statusText.value = error.message
    showToast('文档导入失败')
  } finally { if (request.isCurrent()) busy.value = false }
}

async function knowledgeChanged() {
  knowledgeSearchRevision += 1
  searchResults.value = []
  searched.value = false
  searchError.value = ''
  await loadStats()
}

async function handleUpload(event) {
  const file = event.target.files?.[0]
  event.target.value = ''
  if (!file || busy.value) return
  if (file.size > 10 * 1024 * 1024) { showToast('文件不能超过 10 MB'); return }
  const request = requestState.begin('action')
  busy.value = true
  try {
    const data = await uploadKnowledge(request.settings, file)
    if (!request.isCurrent()) return
    statusText.value = JSON.stringify(data, null, 2)
    await knowledgeChanged()
    if (!request.isCurrent()) return
    showToast(`${file.name} 导入成功`)
    knowledgeRevision.value += 1
  } catch (error) {
    if (!request.isCurrent()) return
    statusText.value = error.message
    showToast('文件导入失败')
  } finally { if (request.isCurrent()) busy.value = false }
}

async function runEvaluation(replaceUnknownJobId) {
  const request = requestState.begin('action')
  busy.value = true
  evalError.value = ''
  unknownEvalJobId.value = ''
  try {
    const data = await requestEvaluation(request.settings, null, {
      replaceUnknownJobId,
      isCurrent: request.isCurrent,
      onProgress: job => {
        if (request.isCurrent()) statusText.value = `评测任务 ${job.job_id}：${job.status === 'queued' ? '排队中' : '运行中'}，已完成 ${job.completed}/${job.total} 组`
      }
    })
    if (!request.isCurrent()) return
    evalData.value = data
    showToast(data.status === 'failed' ? '评测执行失败，请查看结果' : data.status === 'partial' ? '评测部分完成，请查看失败原因' : '评测完成')
  } catch (error) {
    if (!request.isCurrent()) return
    statusText.value = error.message
    evalError.value = error.message
    if (error.code === 'eval_outcome_unknown') unknownEvalJobId.value = error.jobId
    showToast('评测运行失败')
  } finally { if (request.isCurrent()) busy.value = false }
}

async function loadToolTrace(requestId, request = requestState.begin('trace')) {
  try {
    return await requestToolTrace(request.settings, requestId)
  } catch {
    return null
  }
}

function formatPercent(value) {
  const number = Number(value || 0)
  return `${(number <= 1 ? number * 100 : number).toFixed(1)}%`
}

function formatJson(value) {
  try {
    return JSON.stringify(value ?? {}, null, 2)
  } catch {
    return String(value ?? '')
  }
}

function createMessageId() {
  messageSequence += 1
  return `message-${Date.now()}-${messageSequence}`
}

function showToast(message) {
  toast.value = message
  clearTimeout(toastTimer)
  toastTimer = setTimeout(() => { toast.value = '' }, 2600)
}
</script>
