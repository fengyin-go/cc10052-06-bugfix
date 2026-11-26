<template>
  <section class="page" :data-module="meta.key">
    <header class="page-head">
      <div>
        <h2>{{ meta.name }}</h2>
        <p class="page-desc">{{ meta.desc }}</p>
      </div>
      <div class="page-actions">
        <button
          v-if="meta.key === 'report_dist'"
          class="btn"
          data-testid="claim-next"
          type="button"
          @click="claimNext"
        >
          领取下一条分发
        </button>
        <button class="btn primary" data-testid="open-create" type="button" @click="openCreate">
          登记{{ meta.entity }}
        </button>
        <button class="btn" data-testid="export" type="button" @click="exportRows">
          导出{{ meta.name }}清单
        </button>
      </div>
    </header>

    <div class="stat-row">
      <article v-for="item in stats" :key="item.label" class="stat-card">
        <span class="stat-label">{{ item.label }}</span>
        <strong class="stat-value">{{ item.value }}</strong>
      </article>
    </div>

    <p class="status-legend">
      <span v-for="item in statusSummary" :key="item.status" class="legend-item">
        {{ item.status }}：{{ item.count }}
      </span>
    </p>

    <div v-if="meta.key === 'report_dist'" class="bucket-row" data-testid="bucket-row">
      <article class="bucket-card bucket-delivered" data-testid="bucket-delivered">
        <span class="stat-label">已经送达</span>
        <strong class="stat-value" data-testid="bucket-delivered-count">{{ bucketCounts.delivered }}</strong>
        <span class="bucket-hint">真实回执保留原时间、对象与结论版本</span>
      </article>
      <article class="bucket-card bucket-continuable" data-testid="bucket-continuable">
        <span class="stat-label">尚可继续</span>
        <strong class="stat-value" data-testid="bucket-continuable-count">{{ bucketCounts.continuable }}</strong>
        <span class="bucket-hint">排队/在途/失败可继续办理，提交时核对评审结论</span>
      </article>
      <article class="bucket-card bucket-paused" data-testid="bucket-paused">
        <span class="stat-label">已暂停</span>
        <strong class="stat-value" data-testid="bucket-paused-count">{{ bucketCounts.paused }}</strong>
        <span class="bucket-hint">命中已驳回报告版次，凭停止回执与原因查询</span>
      </article>
    </div>

    <p
      v-if="actionMessage"
      data-testid="action-message"
      class="action-message"
      :class="{ error: !actionOk }"
    >
      {{ actionMessage }}
    </p>

    <form class="filter-bar" @submit.prevent="reload">
      <label v-for="field in filterFields" :key="field" class="filter-item">
        <span>{{ field }}</span>
        <input v-model="filters[field]" :data-testid="`filter-${field}`" :placeholder="`按${field}检索`" />
      </label>
      <button class="btn" data-testid="query" type="submit">查询</button>
      <button class="btn ghost" data-testid="reset" type="button" @click="resetFilters">重置条件</button>
    </form>

    <table class="data-table">
      <thead>
        <tr>
          <th v-for="column in meta.fields" :key="column">{{ column }}</th>
          <th>当前状态</th>
          <th>可执行动作</th>
        </tr>
      </thead>
      <tbody>
        <template v-for="row in rows" :key="String(row.id)">
          <tr
            :data-testid="`row-${row.id}`"
            :data-status="String(row.status)"
            :class="{ 'row-focused': focusId === Number(row.id) }"
          >
            <td v-for="column in meta.fields" :key="column">{{ formatCell(row[column]) }}</td>
            <td class="status-cell">
              <span data-testid="row-status" :data-status="String(row.status)">{{ row.status }}</span>
              <span
                v-if="meta.key === 'report_dist'"
                class="bucket-tag"
                :class="`tag-${bucketOf(row).key}`"
                :data-bucket="bucketOf(row).key"
                :data-testid="`bucket-tag-${row.id}`"
              >
                {{ bucketOf(row).label }}
              </span>
              <div
                v-if="meta.key === 'report_dist' && row['投递有效性']"
                class="validity-line"
                :data-testid="`validity-${row.id}`"
              >
                在途投递裁决：{{ row['投递有效性'] }}
              </div>
              <div v-if="row['驳回原因']" class="row-reason" :data-testid="`row-reason-${row.id}`">
                驳回原因：{{ row['驳回原因'] }}
              </div>
              <div
                v-if="row['停止回执编号']"
                class="row-receipt-no"
                :data-testid="`row-receipt-no-${row.id}`"
              >
                停止回执：{{ row['停止回执编号'] }}
              </div>
            </td>
            <td class="row-actions">
              <button
                v-for="action in meta.actions"
                :key="action"
                class="link"
                type="button"
                :data-testid="`action-${row.id}-${action}`"
                @click="onAction(action, row)"
              >
                <template v-if="action === '领取'">
                  <span :data-testid="`claim-${row.id}`">
                    <span :data-testid="`claim-btn-${row.id}`">{{ action }}</span>
                  </span>
                </template>
                <template v-else>{{ action }}</template>
              </button>
              <button
                v-if="meta.key === 'report_dist'"
                class="link trace-toggle"
                type="button"
                :data-testid="`trace-toggle-${row.id}`"
                @click="toggleTrace(row)"
              >
                轨迹/回执
              </button>
              <button
                v-if="meta.key === 'conclusion_review' && row['停止回执编号']"
                class="link receipt-reopen"
                type="button"
                :data-testid="`receipt-toggle-${row.id}`"
                @click="reopenReceipt(row)"
              >
                查看停止回执
              </button>
            </td>
          </tr>
          <tr
            v-if="meta.key === 'report_dist' && traceOpen[Number(row.id)]"
            :data-testid="`trace-row-${row.id}`"
            class="trace-row"
          >
            <td :colspan="meta.fields.length + 2">
              <div class="trace-panel" :data-testid="`trace-panel-${row.id}`">
                <template v-if="traceData[Number(row.id)]">
                  <p>
                    <b>范围：</b>
                    实验 {{ traceData[Number(row.id)]['实验编码'] || '—' }}
                    / 报告版次 {{ traceData[Number(row.id)]['报告版次'] || '—' }}
                    <span :data-testid="`trace-validity-${row.id}`">
                      ；最终有效性：{{ traceData[Number(row.id)]['投递有效性'] }}
                    </span>
                  </p>
                  <p v-if="traceData[Number(row.id)]['判定依据']" :data-testid="`trace-basis-${row.id}`">
                    <b>判定依据：</b>{{ traceData[Number(row.id)]['判定依据'] }}
                  </p>
                  <p v-if="traceData[Number(row.id)]['驳回原因']">
                    <b>驳回原因：</b>{{ traceData[Number(row.id)]['驳回原因'] }}
                  </p>
                  <p v-if="traceData[Number(row.id)]['停止回执']">
                    <b>停止回执：</b>{{ traceData[Number(row.id)]['停止回执']['回执编号'] }}
                  </p>
                  <div v-if="(traceData[Number(row.id)]['timeline'] || []).length" class="timeline">
                    <b>生命周期：</b>
                    <ol>
                      <li
                        v-for="(item, index) in traceData[Number(row.id)]['timeline']"
                        :key="index"
                        :data-testid="`trace-event-${row.id}-${index}`"
                      >
                        <span class="timeline-time">{{ item['时间'] }}</span>
                        <b>{{ item['事件'] }}</b>：{{ item['说明'] }}
                        <span v-if="item['依据']" class="timeline-basis">（{{ item['依据'] }}）</span>
                      </li>
                    </ol>
                  </div>
                </template>
                <span v-else>轨迹加载中…</span>
              </div>
            </td>
          </tr>
        </template>
        <tr v-if="!rows.length">
          <td :colspan="meta.fields.length + 2" class="empty-state">
            暂无{{ meta.name }}数据，可先登记{{ meta.entity }}
          </td>
        </tr>
      </tbody>
    </table>

    <div v-if="showCreate" class="modal-backdrop" data-testid="create-modal">
      <form class="modal" @submit.prevent="submitCreate">
        <h3>登记{{ meta.entity }}</h3>
        <label v-for="field in meta.fields" :key="field" class="create-field">
          <span>{{ field }}</span>
          <input
            v-model="createValues[field]"
            :data-testid="`create-${field}`"
            :required="!meta.optionalFields?.includes(field)"
          />
        </label>
        <div class="page-actions">
          <button class="btn" type="button" @click="showCreate = false">取消</button>
          <button class="btn primary" data-testid="submit-create" type="submit" :disabled="creating">
            {{ creating ? '提交中…' : '确认登记' }}
          </button>
        </div>
      </form>
    </div>

    <div
      v-if="rejectTarget"
      class="modal-backdrop"
      data-testid="reject-modal"
      @click.self="closeReject"
    >
      <form
        class="modal reject-modal"
        role="dialog"
        aria-modal="true"
        aria-label="驳回评审并确认报告版次"
        data-testid="reject-dialog"
        @submit.prevent="confirmReject"
      >
        <h3>驳回评审记录 · 确认停止分发目标</h3>
        <div class="confirm-target" data-testid="reject-target-summary">
          <p>记录编号：<b data-testid="reject-record-no">{{ rejectTarget['记录编号'] }}</b></p>
          <p>实验编码：<b data-testid="reject-exp">{{ rejectTarget['实验编码'] }}</b></p>
          <p class="version-row">
            <label for="reject-version-input">报告版次：</label>
            <input
              id="reject-version-input"
              v-model="rejectVersion"
              class="version-input"
              data-testid="reject-version"
              placeholder="如 R2"
            />
            <span class="version-confirm" data-testid="confirm-report-version">{{ rejectVersion }}</span>
          </p>
          <p>目标报告：<b data-testid="reject-target-code">{{ targetCode }}</b></p>
          <p class="confirm-tip">
            服务端将按「实验编码 + 报告版次」精确匹配，E1 的驳回不会波及 E10，也不会影响同一实验的其他版次。
          </p>
        </div>
        <label class="create-field reject-reason-field">
          <span>驳回原因（必填，将写入停止分发回执）</span>
          <textarea
            v-model="rejectReason"
            data-testid="reject-reason"
            rows="3"
            placeholder="请填写驳回原因，例如：R2 指标口径错误，停止该版次报告分发"
          ></textarea>
        </label>
        <p v-if="rejectError" class="error-text" data-testid="reject-error">{{ rejectError }}</p>
        <div class="page-actions">
          <button class="btn" type="button" data-testid="cancel-reject" @click="closeReject">取消</button>
          <button
            class="btn primary danger-btn"
            data-testid="submit-reject"
            type="submit"
            :disabled="rejectSubmitting"
          >
            <span data-testid="confirm-reject">
              <span data-testid="reject-confirm">{{ rejectSubmitting ? '提交中…' : '确认驳回并停止分发' }}</span>
            </span>
          </button>
        </div>
      </form>
    </div>

    <div v-if="receipt" class="modal-backdrop" data-testid="receipt-modal" @click.self="closeReceipt">
      <div
        class="modal receipt-modal"
        role="dialog"
        aria-modal="true"
        aria-label="停止分发回执"
        data-testid="receipt-panel"
      >
        <div data-testid="receipt">
        <div data-testid="stop-receipt">
          <h3>
            停止分发回执
            <span class="receipt-no" data-testid="receipt-no">{{ receipt['回执编号'] }}</span>
          </h3>
          <div class="receipt-meta" data-testid="receipt-meta">
            <p>评审记录：{{ receipt['评审记录'] || receipt['记录编号'] }}</p>
            <p>
              范围：<b>{{ receipt['实验编码'] }}</b>
              / 报告版次 <b data-testid="receipt-version">{{ receipt['报告版次'] }}</b>
              <template v-if="receipt['报告编码']">（{{ receipt['报告编码'] }}）</template>
            </p>
            <p>驳回原因：<b data-testid="receipt-reason">{{ receipt['驳回原因'] }}</b></p>
            <p>出具时间：{{ receipt['生成时间'] }}</p>
            <p v-if="receipt['事件编号']">事件编号：{{ receipt['事件编号'] }}</p>
          </div>

          <div class="receipt-affected" data-testid="receipt-affected">
            <h4>实际波及的投递（{{ affectedItems.length }}）</h4>
            <p v-if="!affectedItems.length" class="empty-state">
              没有被暂停或在途冲突的投递；匹配范围内已送达的真实回执保持不变。
            </p>
            <div
              v-for="item in affectedItems"
              :key="String(item.id)"
              class="receipt-item"
              :data-testid="`receipt-item-${item.id}`"
            >
              <a
                class="link receipt-batch-btn"
                :href="`/report_dist?focus=${encodeURIComponent(String(item.id))}`"
                :data-testid="`receipt-batch-${item.id}`"
                @click.prevent="goBatch(Number(item.id))"
              >
                <span :data-testid="`goto-batch-${item.id}`">
                  <span :data-testid="`receipt-batch-code-${item['分发批次']}`">{{ item['分发批次'] || item.id }}</span>
                </span>
                <span class="receipt-item-meta">
                  ｜{{ item['报告编码'] }}｜{{ item['接收方'] }}｜{{ item['处置'] }}
                </span>
              </a>
            </div>
          </div>

          <p v-if="receipt['保留送达数量']" class="preserved-line" data-testid="receipt-preserved">
            另有 {{ receipt['保留送达数量'] }} 条已送达回执保留原时间、对象与结论版本，未被驳回改写。
          </p>

          <div class="page-actions">
            <button class="btn" type="button" data-testid="close-receipt" @click="closeReceipt">关闭</button>
            <a
              class="btn primary"
              href="/report_dist"
              data-testid="goto-report-dist"
              @click.prevent="goReportDist"
            >
              <span data-testid="view-distribution">进入报告分发核对</span>
            </a>
          </div>
        </div>
        </div>
      </div>
    </div>

    <footer class="page-foot">
      <span>共 {{ total }} 条{{ meta.name }}记录</span>
      <span v-if="errorMessage" class="error-text" data-testid="footer-error">{{ errorMessage }}</span>
    </footer>
  </section>
</template>

<script setup lang="ts">
import { computed, nextTick, onMounted, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'

import {
  createEntry,
  downloadEntries,
  getJson,
  listEntries,
  moduleMeta,
  postJson,
  runAction as applyAction,
} from '@/api/backend-service'
import type { ActionResult, EntryRow } from '@/data/types'
import { bucketOf, targetReportCode, versionOf } from '@/domain/reviewDist'

const props = defineProps<{ moduleKey: string }>()
const route = useRoute()
const router = useRouter()

// 同一路由组件在 /a → /b 复用时，meta 与数据都要随 moduleKey 切换。
const meta = computed(() => moduleMeta(props.moduleKey))

const rows = ref<EntryRow[]>([])
const total = ref(0)
const errorMessage = ref('')
const actionMessage = ref('')
const actionOk = ref(true)
const filters = ref<Record<string, string>>({})
const filterFields = computed(() => meta.value.fields.slice(0, 3))
const showCreate = ref(false)
const creating = ref(false)
const createValues = ref<Record<string, string>>({})

const bucketCounts = computed(() => {
  const counts = { delivered: 0, continuable: 0, paused: 0 }
  for (const row of rows.value) counts[bucketOf(row).key] += 1
  return counts
})

const stats = computed(() => {
  if (meta.value.key === 'report_dist') {
    return [
      { label: meta.value.metrics[0], value: total.value },
      { label: meta.value.metrics[1], value: bucketCounts.value.delivered },
      { label: meta.value.metrics[2], value: bucketCounts.value.paused },
    ]
  }
  return [
    { label: meta.value.metrics[0], value: total.value },
    { label: meta.value.metrics[1], value: rows.value.filter((row) => row.status === meta.value.statuses[1]).length },
    {
      label: meta.value.metrics[2],
      value: rows.value.filter((row) => row.status === meta.value.statuses[meta.value.statuses.length - 1]).length,
    },
  ]
})

const statusSummary = computed(() =>
  meta.value.statuses.map((status) => ({
    status,
    count: rows.value.filter((row) => String(row.status) === status).length,
  })),
)

// ---- 驳回确认弹窗 ----
const rejectTarget = ref<EntryRow | null>(null)
const rejectVersion = ref('')
const rejectReason = ref('')
const rejectEventId = ref('')
const rejectSubmitting = ref(false)
const rejectError = ref('')
const targetCode = computed(() => (rejectTarget.value ? targetReportCode(rejectTarget.value) : ''))

// ---- 停止回执弹窗 ----
const receipt = ref<Record<string, any> | null>(null)
const affectedItems = computed<any[]>(
  () => receipt.value?.['波及分发'] ?? receipt.value?.['items'] ?? [],
)

// ---- 轨迹展开 / 定位 ----
const traceOpen = reactive<Record<number, boolean>>({})
const traceData = reactive<Record<number, any>>({})
const focusId = ref<number | null>(null)

function formatCell(value: unknown): string {
  if (value === null || value === undefined) return '—'
  if (typeof value === 'object') return JSON.stringify(value)
  return String(value)
}

function resetFilters() {
  filters.value = {}
  void reload()
}

async function exportRows() {
  errorMessage.value = ''
  try {
    await downloadEntries(meta.value.key, filters.value)
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '导出失败'
  }
}

function openCreate() {
  createValues.value = Object.fromEntries(meta.value.fields.map((field) => [field, '']))
  errorMessage.value = ''
  showCreate.value = true
}

async function submitCreate() {
  creating.value = true
  errorMessage.value = ''
  try {
    const result = await createEntry(meta.value.key, createValues.value)
    if (!result.ok) throw new Error(result.message)
    showCreate.value = false
    await reload()
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '登记失败'
  } finally {
    creating.value = false
  }
}

async function reload() {
  errorMessage.value = ''
  try {
    const payload = await listEntries(meta.value.key, { ...filters.value, size: '200' })
    rows.value = payload.items
    total.value = payload.total
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '业务列表读取失败'
  }
}

async function executeAction(
  action: string,
  row: EntryRow,
  extras: Record<string, unknown> = {},
): Promise<ActionResult> {
  errorMessage.value = ''
  try {
    const result = await applyAction(meta.value.key, Number(row.id), action, extras)
    actionOk.value = !!result.ok
    actionMessage.value = result.message || (result.ok ? '操作成功' : '操作被拒绝')
    if (!result.ok) errorMessage.value = actionMessage.value
    await reload()
    return result
  } catch (error) {
    actionOk.value = false
    actionMessage.value = error instanceof Error ? error.message : '操作失败'
    errorMessage.value = actionMessage.value
    return { ok: false, message: actionMessage.value }
  }
}

async function onAction(action: string, row: EntryRow) {
  if (meta.value.key === 'conclusion_review' && action.includes('驳回')) {
    openReject(row)
    return
  }
  await executeAction(action, row)
}

function openReject(row: EntryRow) {
  rejectTarget.value = row
  rejectVersion.value = versionOf(row)
  rejectReason.value = ''
  rejectError.value = ''
  rejectEventId.value = `evt-ui-reject-${Number(row.id)}-${Date.now()}`
}

function closeReject() {
  if (rejectSubmitting.value) return
  rejectTarget.value = null
}

async function confirmReject() {
  if (!rejectTarget.value) return
  if (!rejectReason.value.trim()) {
    rejectError.value = '驳回必须填写原因'
    return
  }
  rejectSubmitting.value = true
  rejectError.value = ''
  try {
    const result = await applyAction(
      'conclusion_review',
      Number(rejectTarget.value.id),
      '驳回记录',
      {
        reason: rejectReason.value,
        remark: rejectReason.value,
        驳回原因: rejectReason.value,
        确认报告版次: rejectVersion.value,
        event_id: rejectEventId.value,
      },
    )
    if (!result.ok) {
      rejectError.value = result.message || '驳回失败'
      return
    }
    rejectTarget.value = null
    actionOk.value = true
    actionMessage.value = result.message
    if (result.receipt) receipt.value = result.receipt
    await reload()
  } catch (error) {
    rejectError.value = error instanceof Error ? error.message : '驳回请求失败'
  } finally {
    rejectSubmitting.value = false
  }
}

function closeReceipt() {
  receipt.value = null
}

async function reopenReceipt(row: EntryRow) {
  if (row['停止分发回执'] && typeof row['停止分发回执'] === 'object') {
    receipt.value = row['停止分发回执']
    return
  }
  try {
    const data = await getJson<{ ok: boolean; receipt: Record<string, any> | null }>(
      `/api/conclusion_review/${Number(row.id)}/receipt`,
    )
    if (data.ok && data.receipt) receipt.value = data.receipt
    else actionMessage.value = '未找到该评审记录的停止分发回执'
  } catch (error) {
    actionMessage.value = error instanceof Error ? error.message : '回执读取失败'
  }
}

async function applyReceiptQuery() {
  const receiptNo = route.query.receipt
  if (!receiptNo || meta.value.key !== 'report_dist') return
  try {
    const data = await getJson<{ ok: boolean; receipt: Record<string, any> | null }>(
      `/api/stop_receipt/lookup?receipt_no=${encodeURIComponent(String(receiptNo))}`,
    )
    if (data.ok && data.receipt) receipt.value = data.receipt
  } catch {
    // 回执查询失败不阻塞分发页办理。
  }
}

async function loadTrace(id: number) {
  try {
    traceData[id] = await getJson(`/api/report_dist/${id}/trace`)
  } catch (error) {
    traceData[id] = { ok: false, message: error instanceof Error ? error.message : '轨迹读取失败' }
  }
}

async function toggleTrace(row: EntryRow) {
  const id = Number(row.id)
  traceOpen[id] = !traceOpen[id]
  if (traceOpen[id]) await loadTrace(id)
}

async function claimNext() {
  errorMessage.value = ''
  try {
    const result = await postJson<ActionResult>('/api/report_dist/claim', {})
    actionOk.value = !!result.ok
    actionMessage.value = result.message
    if (!result.ok) errorMessage.value = result.message
    if (result.entry?.id) {
      focusId.value = Number(result.entry.id)
      traceOpen[focusId.value] = true
      await loadTrace(focusId.value)
    }
    await reload()
  } catch (error) {
    actionOk.value = false
    actionMessage.value = error instanceof Error ? error.message : '领取失败'
    errorMessage.value = actionMessage.value
  }
}

async function applyRouteFocus() {
  const raw = route.query.focus
  if (!raw) return
  const id = Number(Array.isArray(raw) ? raw[0] : raw)
  if (!Number.isFinite(id) || !id) return
  focusId.value = id
  if (meta.value.key !== 'report_dist') return
  traceOpen[id] = true
  await loadTrace(id)
  await nextTick()
  document.querySelector(`[data-testid="row-${id}"]`)?.scrollIntoView({ block: 'center' })
}

function goBatch(id: number) {
  receipt.value = null
  if (meta.value.key === 'report_dist') {
    void router.replace({ query: { focus: String(id) } })
    void applyRouteFocus()
  } else {
    // 跨模块时只带 focus，落地后可直接操作该行，不弹遮罩拦截点击。
    void router.push({ path: '/report_dist', query: { focus: String(id) } })
  }
}

function goReportDist() {
  const firstId = affectedItems.value[0]?.id
  receipt.value = null
  void router.push({
    path: '/report_dist',
    query: firstId !== undefined && firstId !== null ? { focus: String(firstId) } : {},
  })
}

watch(
  () => props.moduleKey,
  async () => {
    rejectTarget.value = null
    receipt.value = null
    actionMessage.value = ''
    focusId.value = null
    await reload()
    await applyRouteFocus()
  },
)

watch(
  () => route.query.focus,
  () => {
    void applyRouteFocus()
  },
)

onMounted(async () => {
  await reload()
  await applyRouteFocus()
  const receiptNo = route.query.receipt
  if (receiptNo && meta.value.key === 'report_dist') {
    try {
      const data = await getJson<{ ok: boolean; receipt: Record<string, any> | null }>(
        `/api/stop_receipt/lookup?receipt_no=${encodeURIComponent(String(receiptNo))}`,
      )
      if (data.ok && data.receipt) receipt.value = data.receipt
    } catch {
      // 回执查询失败不阻塞分发页办理。
    }
  }
})
</script>
