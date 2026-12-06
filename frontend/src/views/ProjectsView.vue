<script setup lang="ts">
import { computed, onMounted, ref } from 'vue';
import { useRouter } from 'vue-router';
import { api, ApiError } from '@/api/client';
import type { CompanyArchiveSummary, LibraryHealth, ProjectSummary } from '@/api/types';
import { useAuth } from '@/stores/auth';
import { useToast } from '@/stores/toast';
import { formatTime, RUN_STATUS_META, shortHash } from '@/utils/format';
import Icon from '@/components/Icon.vue';

const router = useRouter();
const { user, isSuperadmin } = useAuth();
const toast = useToast();

const projects = ref<ProjectSummary[]>([]);
const archiveSummary = ref<CompanyArchiveSummary | null>(null);
const libraryHealth = ref<LibraryHealth | null>(null);
const loading = ref(true);
const loadError = ref('');
const searchText = ref('');
const ownerFilter = ref<'all' | 'mine'>('all');
type ProjectStage = 'published' | 'in_progress' | 'draft' | 'attention';
const statusFilter = ref<'all' | ProjectStage>('all');

// New project modal
const showCreateModal = ref(false);
const newProjectName = ref('');
const creating = ref(false);

// Rename modal
const renamingProject = ref<ProjectSummary | null>(null);
const renameValue = ref('');
const savingRename = ref(false);

// Soft-delete modal
const deletingProject = ref<ProjectSummary | null>(null);
const submittingDelete = ref(false);

function isMine(project: ProjectSummary): boolean {
  return project.owner_user_id === user.value?.user_id;
}

function hasActiveRun(project: ProjectSummary): boolean {
  return project.has_active_run ?? ['queued', 'running', 'retry_wait'].includes(project.latest_run_status || '');
}

function deleteBlockedReason(project: ProjectSummary): string {
  if (project.has_published_release) return '已有正式出稿版本，需保留归档不可删除';
  if (hasActiveRun(project)) return '有任务正在制作中，请先取消制作或等待完成后再删除';
  return '';
}

const scopedProjects = computed(() =>
  projects.value.filter((item) => ownerFilter.value === 'all' || isMine(item)),
);

function projectStage(project: ProjectSummary): ProjectStage {
  if (project.has_published_release) return 'published';
  if (!project.latest_run_id) return 'draft';
  if (['queued', 'running', 'retry_wait'].includes(project.latest_run_status || '')) return 'in_progress';
  return 'attention';
}

function projectBadge(project: ProjectSummary) {
  if (project.has_published_release) return { label: '已有出稿版本', tone: 'success' };
  if (!project.latest_run_id) {
    if (!project.has_tender_input) return { label: '待上传招标原件', tone: 'muted' };
    if (project.has_main_tender_input === false || project.main_tender_format === 'xlsx') {
      return { label: '待上传 PDF/DOCX 主件', tone: 'warning' };
    }
    if (!project.main_tender_format) return { label: '已上传 · 待选择主件', tone: 'info' };
    return { label: '已上传 · 待开始制作', tone: 'info' };
  }
  return (project.latest_run_status && RUN_STATUS_META[project.latest_run_status]) || { label: '状态待核', tone: 'muted' };
}

const stageCounts = computed(() => {
  const counts = { published: 0, in_progress: 0, draft: 0, attention: 0 };
  for (const project of scopedProjects.value) counts[projectStage(project)] += 1;
  return counts;
});
const expiringCount = computed(() => {
  const c = libraryHealth.value?.counts;
  return c ? c.expired_active + c.expiring_30d_active : 0;
});

const filteredProjects = computed(() => {
  const q = searchText.value.trim().toLowerCase();
  return scopedProjects.value.filter((item) => {
    if (statusFilter.value !== 'all' && projectStage(item) !== statusFilter.value) return false;
    if (!q) return true;
    return item.name.toLowerCase().includes(q) || item.project_id.toLowerCase().includes(q);
  });
});

async function loadProjects() {
  loading.value = true;
  loadError.value = '';
  try {
    const [list, archive, health] = await Promise.all([
      api.listProjects(),
      api.getCompanyArchiveSummary().catch(() => null),
      api.getLibraryHealth().catch(() => null),
    ]);
    projects.value = list;
    archiveSummary.value = archive;
    libraryHealth.value = health;
  } catch (err) {
    loadError.value = err instanceof ApiError ? err.message : '加载项目列表失败。';
  } finally {
    loading.value = false;
  }
}

async function handleCreate() {
  const name = newProjectName.value.trim();
  if (!name) {
    toast.warning('请输入项目名称');
    return;
  }
  creating.value = true;
  try {
    const created = await api.createProject(name);
    showCreateModal.value = false;
    newProjectName.value = '';
    toast.success('项目已创建', '请上传招标原件开始制作标书。');
    await router.push(`/projects/${created.project_id}`);
  } catch (err) {
    toast.error('创建项目失败', err instanceof ApiError ? err.message : '请稍后重试。');
  } finally {
    creating.value = false;
  }
}

function openRename(project: ProjectSummary) {
  renamingProject.value = project;
  renameValue.value = project.name;
}

async function handleRename() {
  const target = renamingProject.value;
  if (!target) return;
  const name = renameValue.value.trim();
  if (!name) {
    toast.warning('项目名称不能为空');
    return;
  }
  savingRename.value = true;
  try {
    await api.updateProject(target.project_id, name, target.revision);
    renamingProject.value = null;
    toast.success('项目名称已更新');
    await loadProjects();
  } catch (err) {
    toast.error('更新项目失败', err instanceof ApiError ? err.message : '请刷新重试。');
  } finally {
    savingRename.value = false;
  }
}

function openDelete(project: ProjectSummary) {
  if (!isMine(project) || deleteBlockedReason(project)) return;
  deletingProject.value = project;
}

async function confirmDelete() {
  const target = deletingProject.value;
  if (!target) return;
  submittingDelete.value = true;
  try {
    await api.deleteProject(target.project_id, target.revision);
    deletingProject.value = null;
    toast.success('项目已删除', `「${target.name}」已从项目列表移除。`);
    await loadProjects();
  } catch (err) {
    if (err instanceof ApiError && err.status === 409) deletingProject.value = null;
    toast.error('删除项目失败', err instanceof ApiError ? err.message : '请稍后重试。');
    await loadProjects();
  } finally {
    submittingDelete.value = false;
  }
}

onMounted(loadProjects);
</script>

<template>
  <div class="stack-md">
    <div class="page-header">
      <div>
        <div class="breadcrumb">标书制作工作台 / {{ isSuperadmin ? '全部项目工作台' : '项目工作台' }}</div>
        <h1 class="page-title">{{ isSuperadmin ? '全部项目工作台' : '项目工作台' }}</h1>
        <p class="page-subtitle">
          {{
            isSuperadmin
              ? '管理员可统一查看全员投标项目与出稿状态；项目文件上传与修改仍按各自负责人隔离。'
              : '管理本人负责的投标项目、招标文件与历史版本，快速生成投标文件初稿与待办清单。'
          }}
        </p>
      </div>
      <div class="header-actions">
        <RouterLink to="/company" class="btn btn-secondary">
          <Icon name="library" :size="15" />
          <span>查阅公司档案库</span>
        </RouterLink>
        <button type="button" class="btn btn-secondary" @click="loadProjects" :disabled="loading">
          <Icon name="refresh" :size="15" />
          <span>刷新</span>
        </button>
        <button type="button" class="btn btn-primary" @click="showCreateModal = true">
          <Icon name="plus" :size="15" />
          <span>新建标书项目</span>
        </button>
      </div>
    </div>

    <!-- Production Pulse Strip -->
    <div class="grid-4">
      <div class="kpi-tile clickable" @click="statusFilter = 'all'">
        <div class="kpi-label">
          <span>{{ isSuperadmin && ownerFilter === 'all' ? '全员项目总数' : '本人负责项目' }}</span>
          <span class="badge badge-muted">账号隔离</span>
        </div>
        <div class="kpi-value num">{{ scopedProjects.length }}</div>
        <div class="kpi-sub">尚未制作 {{ stageCounts.draft }} 个 · 制作中 {{ stageCounts.in_progress }} 个</div>
      </div>

      <div class="kpi-tile clickable" @click="statusFilter = 'published'">
        <div class="kpi-label">
          <span>已有出稿版本</span>
          <span class="badge badge-success">永久留档</span>
        </div>
        <div class="kpi-value num" style="color: var(--success)">{{ stageCounts.published }}</div>
        <div class="kpi-sub">通过「最新交付」查看和下载已发布文件</div>
      </div>

      <div class="kpi-tile clickable" @click="router.push('/company')">
        <div class="kpi-label">
          <span>公司成套资料</span>
          <span class="badge badge-info">全员共用</span>
        </div>
        <div class="kpi-value num">{{ archiveSummary ? archiveSummary.total_groups : '—' }}</div>
        <div class="kpi-sub">
          <template v-if="archiveSummary">
            业绩 {{ archiveSummary.performances.total }} 套 · 人员 {{ archiveSummary.personnel.total }} 人
          </template>
          <template v-else>进入公司档案中心维护证照与业绩</template>
        </div>
      </div>

      <div class="kpi-tile clickable" @click="router.push('/company')">
        <div class="kpi-label">
          <span>证照到期预警</span>
          <span class="badge" :class="expiringCount > 0 ? 'badge-danger' : 'badge-success'">
            {{ expiringCount > 0 ? '需提前续期' : '状态正常' }}
          </span>
        </div>
        <div
          class="kpi-value num"
          :style="{ color: expiringCount > 0 ? 'var(--danger)' : 'var(--success)' }"
        >
          {{ libraryHealth ? expiringCount : '—' }}
        </div>
        <div class="kpi-sub">
          <template v-if="archiveSummary">
            含社保材料（日期待核） {{ archiveSummary.personnel.with_recent_social_security }}/{{ archiveSummary.personnel.total }}
          </template>
          <template v-else>30 天内到期及已过期证照提醒</template>
        </div>
      </div>
    </div>

    <div v-if="loadError" class="banner banner-danger">
      <Icon name="alert" :size="16" />
      <span>{{ loadError }}</span>
    </div>

    <div class="card">
      <div class="card-header">
        <div style="display: flex; align-items: center; gap: 10px; flex-wrap: wrap">
          <div class="chip-row">
            <button
              type="button"
              class="chip"
              :class="{ active: statusFilter === 'all' }"
              @click="statusFilter = 'all'"
            >
              全部项目（{{ scopedProjects.length }}）
            </button>
            <button
              type="button"
              class="chip"
              :class="{ active: statusFilter === 'published' }"
              @click="statusFilter = 'published'"
            >
              已有出稿版本（{{ stageCounts.published }}）
            </button>
            <button
              type="button"
              class="chip"
              :class="{ active: statusFilter === 'in_progress' }"
              @click="statusFilter = 'in_progress'"
            >
              制作中（{{ stageCounts.in_progress }}）
            </button>
            <button
              type="button"
              class="chip"
              :class="{ active: statusFilter === 'draft' }"
              @click="statusFilter = 'draft'"
            >
              尚未制作（{{ stageCounts.draft }}）
            </button>
            <button
              v-if="stageCounts.attention || statusFilter === 'attention'"
              type="button"
              class="chip"
              :class="{ active: statusFilter === 'attention' }"
              @click="statusFilter = 'attention'"
            >
              待处理（{{ stageCounts.attention }}）
            </button>
          </div>

          <div v-if="isSuperadmin" class="view-toggle" role="group" aria-label="归属筛选">
            <button
              type="button"
              :class="{ active: ownerFilter === 'all' }"
              @click="ownerFilter = 'all'"
            >
              全员（{{ projects.length }}）
            </button>
            <button
              type="button"
              :class="{ active: ownerFilter === 'mine' }"
              @click="ownerFilter = 'mine'"
            >
              仅本人（{{ projects.filter(isMine).length }}）
            </button>
          </div>
        </div>

        <input
          v-model="searchText"
          type="search"
          class="input"
          style="width: 260px"
          placeholder="搜索项目名称…"
        />
      </div>

      <div v-if="loading" class="empty-state">
        <span class="spinner" /> 正在加载项目…
      </div>

      <div v-else-if="!filteredProjects.length" class="empty-state">
        <div style="font-weight: 700; color: var(--ink-primary); margin-bottom: 6px; font-size: 15px">
          暂无匹配的投标项目
        </div>
        <div style="margin-bottom: 16px">点击“新建标书项目”，上传招标文件即可开始制作投标文件初稿。</div>
        <button type="button" class="btn btn-primary" @click="showCreateModal = true">
          <Icon name="plus" :size="15" />
          <span>立即新建项目</span>
        </button>
      </div>

      <div v-else class="table-wrap">
        <table class="table">
          <thead>
            <tr>
              <th style="width: 44%">项目名称</th>
              <th v-if="isSuperadmin">归属权限</th>
              <th>项目状态</th>
              <th>修订</th>
              <th>最近活动</th>
              <th style="text-align: right">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr
              v-for="item in filteredProjects"
              :key="item.project_id"
              class="clickable"
              @click="router.push(`/projects/${item.project_id}`)"
            >
              <td>
                <div style="font-weight: 600; color: var(--ink-primary); font-size: 14px">{{ item.name }}</div>
                <div v-if="isSuperadmin" class="mono subtle" style="font-size: 11.5px; margin-top: 2px">
                  {{ shortHash(item.project_id, 12) }}
                </div>
              </td>
              <td v-if="isSuperadmin">
                <span class="badge" :class="isMine(item) ? 'badge-brand' : 'badge-muted'">
                  {{ isMine(item) ? '本人项目' : `成员项目 · ${shortHash(item.owner_user_id, 8)}` }}
                </span>
              </td>
              <td>
                <span class="badge" :class="`badge-${projectBadge(item).tone}`">
                  {{ projectBadge(item).label }}
                </span>
                <div
                  v-if="item.has_published_release && item.latest_run_status && item.latest_run_status !== 'succeeded'"
                  class="subtle"
                >最近制作 · {{ RUN_STATUS_META[item.latest_run_status]?.label || '状态待核' }}</div>
              </td>
              <td class="mono">v{{ item.revision }}</td>
              <td class="mono subtle" style="font-size: 12.5px">{{ formatTime(item.last_active_at) }}</td>
              <td style="text-align: right; white-space: nowrap" @click.stop>
                <div style="display: inline-flex; gap: 6px; align-items: center">
                  <RouterLink :to="`/projects/${item.project_id}`" class="btn btn-soft btn-sm">
                    进入工作区
                  </RouterLink>
                  <RouterLink
                    v-if="item.latest_published_run_id"
                    :to="`/projects/${item.project_id}/runs/${item.latest_published_run_id}`"
                    class="btn btn-secondary btn-sm"
                  >
                    最新交付
                  </RouterLink>
                  <RouterLink
                    v-if="item.latest_run_id && item.latest_run_id !== item.latest_published_run_id"
                    :to="`/projects/${item.project_id}/runs/${item.latest_run_id}`"
                    class="btn btn-secondary btn-sm"
                  >
                    {{ item.latest_run_status === 'failed' ? '查看失败详情' :
                      ['queued', 'running', 'retry_wait'].includes(item.latest_run_status || '') ? '查看制作进度' : '查看任务详情' }}
                  </RouterLink>
                  <button
                    v-if="isMine(item)"
                    type="button"
                    class="btn btn-ghost btn-sm"
                    title="重命名项目"
                    @click="openRename(item)"
                  >
                    <Icon name="edit" :size="14" />
                  </button>
                  <button
                    v-if="isMine(item)"
                    type="button"
                    class="btn btn-ghost btn-sm"
                    :disabled="Boolean(deleteBlockedReason(item))"
                    :title="deleteBlockedReason(item) || '删除项目'"
                    :aria-label="deleteBlockedReason(item) || '删除项目'"
                    @click="openDelete(item)"
                  >
                    <Icon name="trash" :size="14" />
                  </button>
                </div>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- Create Modal -->
    <div v-if="showCreateModal" class="modal-backdrop" @click.self="showCreateModal = false">
      <div class="modal-panel">
        <div class="modal-header">
          <h3 class="card-title">新建标书项目</h3>
          <button type="button" class="btn btn-ghost btn-sm" @click="showCreateModal = false">
            <Icon name="x" :size="16" />
          </button>
        </div>
        <form @submit.prevent="handleCreate">
          <div class="modal-body stack-md">
            <div class="field">
              <label class="field-label" for="new-project-name">项目名称 *</label>
              <input
                id="new-project-name"
                v-model="newProjectName"
                class="input"
                maxlength="160"
                placeholder="例如：2026年东部管网管道外腐蚀成因分析技术服务"
                autofocus
              />
              <span class="field-hint">创建后即可上传招标文件（PDF、DOCX 或官方 XLSX 附件）及本项目专用补充资料。</span>
            </div>
          </div>
          <div class="modal-footer">
            <button type="button" class="btn btn-secondary" @click="showCreateModal = false">取消</button>
            <button type="submit" class="btn btn-primary" :disabled="creating">
              <span v-if="creating" class="spinner" />
              <span>{{ creating ? '创建中…' : '创建并进入工作区' }}</span>
            </button>
          </div>
        </form>
      </div>
    </div>

    <!-- Rename Modal -->
    <div v-if="renamingProject" class="modal-backdrop" @click.self="renamingProject = null">
      <div class="modal-panel">
        <div class="modal-header">
          <h3 class="card-title">重命名项目</h3>
          <button type="button" class="btn btn-ghost btn-sm" @click="renamingProject = null">
            <Icon name="x" :size="16" />
          </button>
        </div>
        <form @submit.prevent="handleRename">
          <div class="modal-body">
            <div class="field">
              <label class="field-label">新项目名称</label>
              <input v-model="renameValue" class="input" maxlength="160" autofocus />
            </div>
          </div>
          <div class="modal-footer">
            <button type="button" class="btn btn-secondary" @click="renamingProject = null">取消</button>
            <button type="submit" class="btn btn-primary" :disabled="savingRename">
              <span v-if="savingRename" class="spinner" />
              <span>保存</span>
            </button>
          </div>
        </form>
      </div>
    </div>

    <!-- Delete Confirmation Modal -->
    <div v-if="deletingProject" class="modal-backdrop" @click.self="!submittingDelete && (deletingProject = null)">
      <div class="modal-panel">
        <div class="modal-header">
          <h3 class="card-title">删除项目</h3>
          <button
            type="button"
            class="btn btn-ghost btn-sm"
            :disabled="submittingDelete"
            @click="deletingProject = null"
          >
            <Icon name="x" :size="16" />
          </button>
        </div>
        <div class="modal-body stack-sm">
          <div style="font-weight: 600; color: var(--ink-primary)">
            确定要删除项目「{{ deletingProject.name }}」吗？
          </div>
          <div class="muted" style="font-size: 13px; line-height: 1.6">
            删除后该项目将从工作台隐藏不再展示；历史上传文件、制作记录与费用台账会在后台安全归档保留，不会影响公司公共档案库。
          </div>
        </div>
        <div class="modal-footer">
          <button
            type="button"
            class="btn btn-secondary"
            :disabled="submittingDelete"
            @click="deletingProject = null"
          >
            取消
          </button>
          <button
            type="button"
            class="btn btn-danger"
            :disabled="submittingDelete"
            @click="confirmDelete"
          >
            <span v-if="submittingDelete" class="spinner" />
            <span>{{ submittingDelete ? '删除中…' : '确认删除' }}</span>
          </button>
        </div>
      </div>
    </div>
  </div>
</template>
