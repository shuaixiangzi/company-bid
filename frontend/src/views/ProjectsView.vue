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

function isMine(project: ProjectSummary): boolean {
  return project.owner_user_id === user.value?.user_id;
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
  if (!project.latest_run_id) return { label: '待上传制作', tone: 'muted' };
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

async function handleDelete(project: ProjectSummary) {
  if (!window.confirm(`确定删除空项目「${project.name}」吗？（已有上传文件或历史版本的项目不可删除）`)) {
    return;
  }
  try {
    await api.deleteProject(project.project_id, project.revision);
    toast.success('空项目已删除');
    await loadProjects();
  } catch (err) {
    toast.error('无法删除该项目', err instanceof ApiError ? err.message : '已有输入或运行历史的项目须保留追溯。');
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
              ? '部门主管可统筹查阅全员投标项目与出稿状态；项目文件上传与写操作仍严格按负责人隔离。'
              : '管理本人负责的投标项目、招标原件与不可变历史版本，快速交付商务两件套。'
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
        <div class="kpi-sub">待上传制作 {{ stageCounts.draft }} 个 · 制作中 {{ stageCounts.in_progress }} 个</div>
      </div>

      <div class="kpi-tile clickable" @click="statusFilter = 'published'">
        <div class="kpi-label">
          <span>已有出稿版本</span>
          <span class="badge badge-success">不可变留档</span>
        </div>
        <div class="kpi-value num" style="color: var(--success)">{{ stageCounts.published }}</div>
        <div class="kpi-sub">通过「最新交付」查看和下载已发布文件</div>
      </div>

      <div class="kpi-tile clickable" @click="router.push('/company')">
        <div class="kpi-label">
          <span>公司档案套包</span>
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
              待上传制作（{{ stageCounts.draft }}）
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
        <div style="margin-bottom: 16px">点击“新建标书项目”，上传招标原件即可启动商务半成品制作。</div>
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
              <th>最近更新</th>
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
              <td class="mono subtle" style="font-size: 12.5px">{{ formatTime(item.updated_at) }}</td>
              <td style="text-align: right; white-space: nowrap" @click.stop>
                <div style="display: inline-flex; gap: 6px; align-items: center">
                  <RouterLink :to="`/projects/${item.project_id}`" class="btn btn-soft btn-sm">
                    进入工作区
                  </RouterLink>
                  <RouterLink
                    v-if="item.latest_run_id"
                    :to="`/projects/${item.project_id}/runs/${item.latest_published_run_id || item.latest_run_id}`"
                    :title="item.has_published_release ? '查看最近一次发布' : '查看最新任务进度'"
                    class="btn btn-secondary btn-sm"
                  >
                    最新交付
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
                    v-if="isMine(item) && !item.latest_run_id"
                    type="button"
                    class="btn btn-ghost btn-sm"
                    title="删除空项目"
                    @click="handleDelete(item)"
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
              <span class="field-hint">创建后即可上传招标原件（PDF）及本项目私有补充资料。</span>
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
  </div>
</template>
