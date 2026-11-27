<script setup lang="ts">
import { computed, onMounted, ref } from 'vue';
import { useRouter } from 'vue-router';
import { api, ApiError } from '@/api/client';
import type { ProjectSummary } from '@/api/types';
import { useAuth } from '@/stores/auth';
import { useToast } from '@/stores/toast';
import { formatTime, shortHash } from '@/utils/format';
import Icon from '@/components/Icon.vue';

const router = useRouter();
const { user, isSuperadmin } = useAuth();
const toast = useToast();

const projects = ref<ProjectSummary[]>([]);
const loading = ref(true);
const loadError = ref('');
const searchText = ref('');
const ownerFilter = ref<'all' | 'mine'>('all');

// New project modal
const showCreateModal = ref(false);
const newProjectName = ref('');
const creating = ref(false);

// Rename modal
const renamingProject = ref<ProjectSummary | null>(null);
const renameValue = ref('');
const savingRename = ref(false);

const filteredProjects = computed(() => {
  const q = searchText.value.trim().toLowerCase();
  return projects.value.filter((item) => {
    if (ownerFilter.value === 'mine' && item.owner_user_id !== user.value?.user_id) return false;
    if (!q) return true;
    return item.name.toLowerCase().includes(q) || item.project_id.toLowerCase().includes(q);
  });
});

function isMine(project: ProjectSummary): boolean {
  return project.owner_user_id === user.value?.user_id;
}

async function loadProjects() {
  loading.value = true;
  loadError.value = '';
  try {
    projects.value = await api.listProjects();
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
        <div class="breadcrumb">工作台 / {{ isSuperadmin ? '全部项目与标书' : '我的项目与标书' }}</div>
        <h1 class="page-title">{{ isSuperadmin ? '全部项目与标书' : '我的项目与标书' }}</h1>
        <p class="page-subtitle">
          {{
            isSuperadmin
              ? '超级管理员可查看所有成员项目及运行历史；项目文件上传与写操作仍严格按所有者权限执行。'
              : '每个项目独立隔离本项目的招标原件、私有补充资料与不可变历史版本。'
          }}
        </p>
      </div>
      <div class="header-actions">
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

    <div v-if="loadError" class="banner banner-danger">
      <Icon name="alert" :size="16" />
      <span>{{ loadError }}</span>
    </div>

    <div class="card">
      <div class="card-header">
        <div class="chip-row" v-if="isSuperadmin">
          <button
            type="button"
            class="chip"
            :class="{ active: ownerFilter === 'all' }"
            @click="ownerFilter = 'all'"
          >
            全部项目（{{ projects.length }}）
          </button>
          <button
            type="button"
            class="chip"
            :class="{ active: ownerFilter === 'mine' }"
            @click="ownerFilter = 'mine'"
          >
            仅本人项目（{{ projects.filter(isMine).length }}）
          </button>
        </div>
        <div v-else class="card-title">项目列表（共 {{ projects.length }} 个）</div>

        <input
          v-model="searchText"
          type="search"
          class="input"
          style="width: 240px"
          placeholder="按项目名称或 ID 搜索…"
        />
      </div>

      <div v-if="loading" class="empty-state">
        <span class="spinner" /> 正在加载项目…
      </div>

      <div v-else-if="!filteredProjects.length" class="empty-state">
        <div style="font-weight: 600; color: var(--ink-primary); margin-bottom: 6px">暂无标书项目</div>
        <div style="margin-bottom: 14px">点击“新建标书项目”，上传招标文件即可一键启动制作。</div>
        <button type="button" class="btn btn-primary" @click="showCreateModal = true">
          <Icon name="plus" :size="15" />
          <span>立即新建项目</span>
        </button>
      </div>

      <div v-else class="table-wrap">
        <table class="table">
          <thead>
            <tr>
              <th>项目名称</th>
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
                <div style="font-weight: 600; color: var(--ink-primary)">{{ item.name }}</div>
                <div class="mono subtle" style="font-size: 11.5px">ID: {{ shortHash(item.project_id, 12) }}</div>
              </td>
              <td v-if="isSuperadmin">
                <span class="badge" :class="isMine(item) ? 'badge-brand' : 'badge-muted'">
                  {{ isMine(item) ? '本人项目' : `成员项目（只读 · ${shortHash(item.owner_user_id, 8)}）` }}
                </span>
              </td>
              <td>
                <span class="badge" :class="item.status === 'active' ? 'badge-success' : 'badge-info'">
                  {{ item.status === 'active' ? '已有生成版本' : item.status === 'draft' ? '待上传制作' : item.status }}
                </span>
              </td>
              <td class="mono">r{{ item.revision }}</td>
              <td class="mono">{{ formatTime(item.updated_at) }}</td>
              <td style="text-align: right; white-space: nowrap" @click.stop>
                <div style="display: inline-flex; gap: 6px">
                  <RouterLink :to="`/projects/${item.project_id}`" class="btn btn-secondary btn-sm">
                    进入工作区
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
                    v-if="isMine(item) && item.status !== 'active'"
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
                placeholder="例如：2026年南山街道市集运营服务采购项目"
                autofocus
              />
              <span class="field-hint">创建后即可上传招标原件（PDF/DOCX）及本项目私有补充资料。</span>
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
