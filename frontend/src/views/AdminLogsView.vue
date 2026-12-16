<script setup lang="ts">
import { computed, onMounted, ref } from 'vue';
import { RouterLink } from 'vue-router';
import { api, ApiError } from '@/api/client';
import type {
  AdminAuditCategory,
  AdminAuditEventItem,
  AdminAuditLogsResponse,
  AdminRequestLogItem,
  AdminRequestLogsResponse,
} from '@/api/types';
import Icon from '@/components/Icon.vue';
import { useToast } from '@/stores/toast';
import { formatTime } from '@/utils/format';

const toast = useToast();

const activeTab = ref<'audit' | 'requests'>('audit');

// Audit logs state
const loadingAudit = ref(true);
const auditError = ref('');
const auditItems = ref<AdminAuditEventItem[]>([]);
const auditTotal = ref(0);
const auditLimit = ref(50);
const auditOffset = ref(0);
const auditStats = ref<AdminAuditLogsResponse['stats']>({
  total_all: 0,
  today_total: 0,
  today_logins: 0,
  today_login_failures: 0,
  last_24h_total: 0,
});
const actors = ref<AdminAuditLogsResponse['actors']>([]);
const expandedEventId = ref<number | null>(null);

const category = ref<AdminAuditCategory>('all');
const actorFilter = ref('');
const keyword = ref('');
const dateFrom = ref('');
const dateTo = ref('');

// Request logs state
const loadingReq = ref(false);
const reqError = ref('');
const reqItems = ref<AdminRequestLogItem[]>([]);
const reqSummary = ref<AdminRequestLogsResponse['summary']>({
  count: 0,
  errors_5xx: 0,
  errors_4xx: 0,
  avg_elapsed_ms: 0,
});
const reqHealth = ref<AdminRequestLogsResponse['observability']>({
  events: 'disabled',
  spans: 'disabled',
});
const statusGroup = ref<'all' | '2xx' | '4xx' | '5xx'>('all');
const routeFilter = ref('');

const CATEGORY_OPTIONS: Array<{ key: AdminAuditCategory; label: string }> = [
  { key: 'all', label: '全部事件' },
  { key: 'auth', label: '登录与认证' },
  { key: 'admin', label: '用户与管理' },
  { key: 'project', label: '项目管理' },
  { key: 'run', label: '标书生成' },
  { key: 'audit_check', label: '终稿体检' },
  { key: 'library', label: '公司档案' },
  { key: 'assistant', label: '档案助手' },
];

const currentPage = computed(() => Math.floor(auditOffset.value / auditLimit.value) + 1);
const totalPages = computed(() => Math.max(1, Math.ceil(auditTotal.value / auditLimit.value)));

function toneBadgeClass(tone: string): string {
  if (tone === 'success') return 'badge-success';
  if (tone === 'danger') return 'badge-danger';
  if (tone === 'warning') return 'badge-warning';
  if (tone === 'info') return 'badge-info';
  return 'badge-muted';
}

function httpStatusClass(code: number): string {
  if (code >= 500) return 'badge-danger';
  if (code >= 400) return 'badge-warning';
  if (code >= 200 && code < 300) return 'badge-success';
  return 'badge-muted';
}

async function loadAuditLogs(resetOffset = false) {
  if (resetOffset) auditOffset.value = 0;
  loadingAudit.value = true;
  auditError.value = '';
  try {
    const res = await api.listAdminAuditLogs({
      category: category.value,
      actor_id: actorFilter.value || undefined,
      keyword: keyword.value.trim() || undefined,
      date_from: dateFrom.value || undefined,
      date_to: dateTo.value || undefined,
      limit: auditLimit.value,
      offset: auditOffset.value,
    });
    auditItems.value = res.items || [];
    auditTotal.value = res.total || 0;
    auditStats.value = res.stats;
    actors.value = res.actors || [];
  } catch (err) {
    auditError.value = err instanceof ApiError ? err.message : '加载审计日志失败。';
    toast.error('加载审计日志失败', auditError.value);
  } finally {
    loadingAudit.value = false;
  }
}

async function loadRequestLogs() {
  loadingReq.value = true;
  reqError.value = '';
  try {
    const res = await api.listAdminRequestLogs({
      status_group: statusGroup.value,
      route: routeFilter.value.trim() || undefined,
      limit: 120,
    });
    reqItems.value = res.items || [];
    reqSummary.value = res.summary;
    reqHealth.value = res.observability;
  } catch (err) {
    reqError.value = err instanceof ApiError ? err.message : '加载接口请求日志失败。';
  } finally {
    loadingReq.value = false;
  }
}

function selectCategory(cat: AdminAuditCategory) {
  category.value = cat;
  void loadAuditLogs(true);
}

function resetAuditFilters() {
  category.value = 'all';
  actorFilter.value = '';
  keyword.value = '';
  dateFrom.value = '';
  dateTo.value = '';
  void loadAuditLogs(true);
}

function prevPage() {
  if (auditOffset.value <= 0) return;
  auditOffset.value = Math.max(0, auditOffset.value - auditLimit.value);
  void loadAuditLogs(false);
}

function nextPage() {
  if (auditOffset.value + auditLimit.value >= auditTotal.value) return;
  auditOffset.value += auditLimit.value;
  void loadAuditLogs(false);
}

function switchTab(tab: 'audit' | 'requests') {
  activeTab.value = tab;
  if (tab === 'requests' && reqItems.value.length === 0 && !loadingReq.value) {
    void loadRequestLogs();
  }
}

function refreshCurrent() {
  if (activeTab.value === 'audit') {
    void loadAuditLogs(false);
  } else {
    void loadRequestLogs();
  }
}

function toggleExpand(eventId: number) {
  expandedEventId.value = expandedEventId.value === eventId ? null : eventId;
}

onMounted(() => {
  void loadAuditLogs(true);
});
</script>

<template>
  <div class="page">
    <div class="page-header">
      <div>
        <div class="page-eyebrow">系统管理 · 仅超级管理员可见</div>
        <h1 class="page-title">系统与登录日志</h1>
        <p class="page-subtitle">
          集中审计账号登录/退出与失败记录、用户权限变更、标书制作/终稿体检与档案操作，以及脱敏后的 HTTP 接口请求日志。
        </p>
      </div>
      <div class="row-actions">
        <RouterLink to="/admin/users" class="btn btn-secondary">
          <Icon name="users" :size="15" />
          <span>用户管理</span>
        </RouterLink>
        <button type="button" class="btn btn-primary" :disabled="loadingAudit || loadingReq" @click="refreshCurrent">
          <Icon name="refresh" :size="15" />
          <span>刷新日志</span>
        </button>
      </div>
    </div>

    <!-- KPI strip -->
    <div class="log-kpi-grid">
      <div class="log-kpi-card">
        <div class="log-kpi-label">累计审计事件</div>
        <div class="log-kpi-value num">{{ auditStats.total_all.toLocaleString() }}</div>
        <div class="log-kpi-sub">今日新增 {{ auditStats.today_total }} 条</div>
      </div>
      <div class="log-kpi-card">
        <div class="log-kpi-label">今日登录成功</div>
        <div class="log-kpi-value num" style="color: var(--success)">{{ auditStats.today_logins }}</div>
        <div class="log-kpi-sub">记录账号、角色与来源 IP</div>
      </div>
      <div class="log-kpi-card">
        <div class="log-kpi-label">今日登录失败 / 频控</div>
        <div
          class="log-kpi-value num"
          :style="{ color: auditStats.today_login_failures > 0 ? 'var(--danger)' : 'var(--ink-muted)' }"
        >
          {{ auditStats.today_login_failures }}
        </div>
        <div class="log-kpi-sub">{{ auditStats.today_login_failures > 0 ? '建议点击「登录与认证」排查来源' : '未见异常登录尝试' }}</div>
      </div>
      <div class="log-kpi-card">
        <div class="log-kpi-label">近 24 小时活跃事件</div>
        <div class="log-kpi-value num">{{ auditStats.last_24h_total }}</div>
        <div class="log-kpi-sub">零密码 / 零密钥落盘</div>
      </div>
    </div>

    <!-- Main Card with 2 Tabs -->
    <div class="card">
      <div class="card-header log-tabs-header">
        <div class="view-toggle" role="tablist" aria-label="日志类型">
          <button
            type="button"
            role="tab"
            :aria-selected="activeTab === 'audit'"
            :class="{ active: activeTab === 'audit' }"
            @click="switchTab('audit')"
          >
            登录与操作审计（{{ auditTotal }}）
          </button>
          <button
            type="button"
            role="tab"
            :aria-selected="activeTab === 'requests'"
            :class="{ active: activeTab === 'requests' }"
            @click="switchTab('requests')"
          >
            接口请求日志
          </button>
        </div>
        <div v-if="activeTab === 'requests'" class="log-health-strip">
          <span class="badge" :class="reqHealth.events === 'captured' ? 'badge-success' : 'badge-muted'">
            事件流：{{ reqHealth.events }}
          </span>
          <span class="badge" :class="reqHealth.spans === 'captured' ? 'badge-success' : 'badge-muted'">
            Trace：{{ reqHealth.spans }}
          </span>
          <span class="subtle mono" style="font-size: 12px">
            平均耗时 {{ reqSummary.avg_elapsed_ms }}ms · 4xx {{ reqSummary.errors_4xx }} · 5xx {{ reqSummary.errors_5xx }}
          </span>
        </div>
      </div>

      <!-- Tab 1: Audit Events -->
      <template v-if="activeTab === 'audit'">
        <div class="log-filter-bar">
          <div class="chip-group">
            <button
              v-for="opt in CATEGORY_OPTIONS"
              :key="opt.key"
              type="button"
              class="chip"
              :class="{ active: category === opt.key }"
              @click="selectCategory(opt.key)"
            >
              {{ opt.label }}
            </button>
          </div>
          <form class="log-search-row" @submit.prevent="loadAuditLogs(true)">
            <select v-model="actorFilter" class="input log-select" @change="loadAuditLogs(true)">
              <option value="">全部操作人</option>
              <option value="__system__">系统 / 后台进程</option>
              <option v-for="u in actors" :key="u.user_id" :value="u.user_id">
                {{ u.username }}{{ u.display_name ? `（${u.display_name}）` : '' }}{{ !u.active ? ' [已停用]' : '' }}
              </option>
            </select>
            <input v-model="dateFrom" type="date" class="input log-date" aria-label="开始日期" />
            <span class="subtle">至</span>
            <input v-model="dateTo" type="date" class="input log-date" aria-label="结束日期" />
            <input
              v-model="keyword"
              type="search"
              class="input"
              style="flex: 1; min-width: 180px"
              placeholder="搜索用户名、项目名、IP 或动作码…"
            />
            <button type="submit" class="btn btn-secondary btn-sm">筛选</button>
            <button type="button" class="btn btn-ghost btn-sm" @click="resetAuditFilters">重置</button>
          </form>
        </div>

        <div v-if="auditError" class="empty-state" style="color: var(--danger)">{{ auditError }}</div>
        <div v-else-if="loadingAudit" class="empty-state">
          <span class="spinner" /> 正在查询审计日志…
        </div>
        <div v-else-if="!auditItems.length" class="empty-state">
          当前筛选条件下暂无审计日志记录。
        </div>
        <div v-else class="table-wrap">
          <table class="table">
            <thead>
              <tr>
                <th style="width: 160px">发生时间</th>
                <th style="width: 108px">类别</th>
                <th style="width: 220px">操作事项</th>
                <th style="width: 145px">操作人</th>
                <th>对象与详情</th>
                <th style="width: 72px; text-align: right">溯源</th>
              </tr>
            </thead>
            <tbody>
              <template v-for="ev in auditItems" :key="ev.event_id">
                <tr>
                  <td class="mono subtle" style="font-size: 12px; white-space: nowrap">
                    {{ ev.created_at ? formatTime(ev.created_at) : '—' }}
                  </td>
                  <td>
                    <span class="badge badge-muted">{{ ev.category_label }}</span>
                  </td>
                  <td>
                    <div class="log-action-cell">
                      <span class="badge" :class="toneBadgeClass(ev.tone)">{{ ev.action_label }}</span>
                      <span class="mono subtle" style="font-size: 11px">{{ ev.action }}</span>
                    </div>
                  </td>
                  <td>
                    <div class="mono" style="font-size: 12.5px; font-weight: 600">
                      {{ ev.actor_username || '系统/后台' }}
                    </div>
                    <div v-if="ev.actor_display_name" class="subtle" style="font-size: 11.5px">
                      {{ ev.actor_display_name }}
                    </div>
                  </td>
                  <td style="font-size: 12.5px">
                    <div v-if="ev.detail_summary">{{ ev.detail_summary }}</div>
                    <div v-if="ev.project_id" class="log-links">
                      <RouterLink :to="`/projects/${ev.project_id}`" class="log-link">
                        查看项目
                      </RouterLink>
                      <RouterLink
                        v-if="ev.run_id"
                        :to="`/debug/${ev.project_id}/${ev.run_id}`"
                        class="log-link"
                      >
                        打开调试台 ({{ ev.run_id.slice(0, 8) }})
                      </RouterLink>
                    </div>
                    <span v-if="!ev.detail_summary && !ev.project_id" class="subtle">—</span>
                  </td>
                  <td style="text-align: right">
                    <button
                      v-if="ev.provenance"
                      type="button"
                      class="btn btn-ghost btn-sm"
                      @click="toggleExpand(ev.event_id)"
                    >
                      {{ expandedEventId === ev.event_id ? '收起' : 'JSON' }}
                    </button>
                    <span v-else class="subtle mono" style="font-size: 11px">#{{ ev.event_id }}</span>
                  </td>
                </tr>
                <tr v-if="expandedEventId === ev.event_id && ev.provenance" class="log-expand-row">
                  <td colspan="6">
                    <pre class="log-json-pre mono">{{ JSON.stringify(ev.provenance, null, 2) }}</pre>
                  </td>
                </tr>
              </template>
            </tbody>
          </table>
        </div>

        <div v-if="auditTotal > 0" class="log-pagination">
          <span class="subtle" style="font-size: 12.5px">
            共 {{ auditTotal.toLocaleString() }} 条 · 第 {{ currentPage }} / {{ totalPages }} 页
          </span>
          <div class="row-actions">
            <button type="button" class="btn btn-secondary btn-sm" :disabled="auditOffset <= 0" @click="prevPage">
              上一页
            </button>
            <button
              type="button"
              class="btn btn-secondary btn-sm"
              :disabled="auditOffset + auditLimit >= auditTotal"
              @click="nextPage"
            >
              下一页
            </button>
          </div>
        </div>
      </template>

      <!-- Tab 2: HTTP Request Logs -->
      <template v-else>
        <div class="log-filter-bar">
          <div class="chip-group">
            <button
              v-for="sg in (['all', '2xx', '4xx', '5xx'] as const)"
              :key="sg"
              type="button"
              class="chip"
              :class="{ active: statusGroup === sg }"
              @click="statusGroup = sg; loadRequestLogs()"
            >
              {{ sg === 'all' ? '全部状态' : sg === '2xx' ? '2xx 正常' : sg === '4xx' ? '4xx 客户端异常' : '5xx 服务端异常' }}
            </button>
          </div>
          <form class="log-search-row" @submit.prevent="loadRequestLogs">
            <input
              v-model="routeFilter"
              type="search"
              class="input"
              style="max-width: 300px"
              placeholder="按路由名筛选（如 login、create_final_audit）…"
            />
            <button type="submit" class="btn btn-secondary btn-sm">筛选</button>
          </form>
        </div>

        <div v-if="reqError" class="empty-state" style="color: var(--danger)">{{ reqError }}</div>
        <div v-else-if="loadingReq" class="empty-state">
          <span class="spinner" /> 正在读取接口请求日志…
        </div>
        <div v-else-if="!reqItems.length" class="empty-state">
          暂无匹配的 HTTP 接口请求记录（仅保留脱敏后的路由、状态码、耗时与 Trace ID）。
        </div>
        <div v-else class="table-wrap">
          <table class="table">
            <thead>
              <tr>
                <th style="width: 165px">时间</th>
                <th style="width: 82px">状态</th>
                <th>路由处理器</th>
                <th style="width: 96px">耗时</th>
                <th>Request / Trace ID</th>
                <th style="width: 150px">关联对象</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(row, idx) in reqItems" :key="`${row.request_id || idx}-${idx}`">
                <td class="mono subtle" style="font-size: 12px; white-space: nowrap">
                  {{ row.time ? formatTime(row.time) : '—' }}
                </td>
                <td>
                  <span class="badge mono" :class="httpStatusClass(row.http_status)">
                    {{ row.http_status }}
                  </span>
                </td>
                <td class="mono" style="font-size: 12.5px; font-weight: 600">{{ row.route || 'unmatched' }}</td>
                <td class="mono" style="font-size: 12.5px">{{ row.elapsed_ms }} ms</td>
                <td class="mono subtle" style="font-size: 11.5px">
                  <div v-if="row.request_id">req: {{ row.request_id.slice(0, 14) }}…</div>
                  <div v-if="row.trace_id">trace: {{ row.trace_id.slice(0, 14) }}…</div>
                </td>
                <td style="font-size: 12px">
                  <RouterLink
                    v-if="row.project_id && row.run_id"
                    :to="`/debug/${row.project_id}/${row.run_id}`"
                    class="log-link"
                  >
                    运行调试 ({{ row.run_id.slice(0, 8) }})
                  </RouterLink>
                  <RouterLink v-else-if="row.project_id" :to="`/projects/${row.project_id}`" class="log-link">
                    项目 ({{ row.project_id.slice(0, 8) }})
                  </RouterLink>
                  <span v-else class="subtle">—</span>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </template>
    </div>
  </div>
</template>

<style scoped>
.log-kpi-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 12px;
  margin-bottom: 16px;
}
.log-kpi-card {
  background: var(--bg-surface);
  border: 1px solid var(--border-hairline);
  border-radius: var(--radius-md);
  padding: 13px 15px;
  box-shadow: var(--shadow-xs);
}
.log-kpi-label {
  font-size: 12px;
  color: var(--ink-muted);
}
.log-kpi-value {
  font-size: 22px;
  font-weight: 700;
  color: var(--ink-primary);
  margin-top: 3px;
  line-height: 1.25;
}
.log-kpi-sub {
  font-size: 12px;
  color: var(--ink-secondary);
  margin-top: 4px;
}
.log-tabs-header {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}
.log-health-strip {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}
.log-filter-bar {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 12px 16px;
  border-bottom: 1px solid var(--border-hairline);
  background: var(--bg-subtle);
}
.log-search-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}
.log-select {
  width: 210px;
}
.log-date {
  width: 145px;
}
.log-action-cell {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 3px;
}
.log-links {
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
  margin-top: 3px;
  font-size: 12px;
}
.log-link {
  color: var(--brand);
  font-weight: 500;
}
.log-expand-row td {
  background: var(--bg-subtle);
  padding: 10px 16px;
}
.log-json-pre {
  margin: 0;
  font-size: 11.5px;
  line-height: 1.5;
  color: var(--ink-secondary);
  white-space: pre-wrap;
  word-break: break-all;
}
.log-pagination {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 12px 16px;
  border-top: 1px solid var(--border-hairline);
}
@media (max-width: 960px) {
  .log-kpi-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}
</style>
