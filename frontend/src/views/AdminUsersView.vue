<script setup lang="ts">
import { computed, onMounted, ref } from 'vue';
import { api, ApiError } from '@/api/client';
import type { AdminUserItem, AdminUsersResponse, UserRole } from '@/api/types';
import Icon from '@/components/Icon.vue';
import { useAuth } from '@/stores/auth';
import { useToast } from '@/stores/toast';
import { formatTime } from '@/utils/format';

const { user: currentUser } = useAuth();
const toast = useToast();

const loading = ref(true);
const loadError = ref('');
const users = ref<AdminUserItem[]>([]);
const summary = ref<AdminUsersResponse['summary']>({
  total: 0,
  active_count: 0,
  disabled_count: 0,
  superadmin_count: 0,
  member_count: 0,
});

const roleFilter = ref<'all' | UserRole>('all');
const statusFilter = ref<'all' | 'active' | 'disabled'>('all');
const searchText = ref('');

// Last issued password reminder banner (in-memory only, dismissible)
const issuedCredential = ref<{ username: string; password: string; kind: 'create' | 'reset' } | null>(null);

// Create modal
const showCreateModal = ref(false);
const createForm = ref({
  username: '',
  display_name: '',
  role: 'member' as UserRole,
  password: '',
  confirmPassword: '',
});
const creating = ref(false);

// Edit modal
const editingUser = ref<AdminUserItem | null>(null);
const editForm = ref({
  display_name: '',
  role: 'member' as UserRole,
  active: true,
});
const savingEdit = ref(false);

// Reset password modal
const resettingUser = ref<AdminUserItem | null>(null);
const resetForm = ref({
  password: '',
  confirmPassword: '',
});
const resetting = ref(false);

const activeSuperadminCount = computed(
  () => users.value.filter((u) => u.role === 'superadmin' && u.active).length,
);

const filteredUsers = computed(() => {
  const q = searchText.value.trim().toLowerCase();
  return users.value.filter((u) => {
    if (roleFilter.value !== 'all' && u.role !== roleFilter.value) return false;
    if (statusFilter.value === 'active' && !u.active) return false;
    if (statusFilter.value === 'disabled' && u.active) return false;
    if (!q) return true;
    return (
      u.username.toLowerCase().includes(q) ||
      (u.display_name || '').toLowerCase().includes(q) ||
      (u.last_login_ip || '').toLowerCase().includes(q)
    );
  });
});

function isSelf(item: AdminUserItem): boolean {
  return item.user_id === currentUser.value?.user_id;
}

function isLastActiveAdmin(item: AdminUserItem): boolean {
  return item.role === 'superadmin' && item.active && activeSuperadminCount.value <= 1;
}

function generateStrongPassword(length = 16): string {
  const upper = 'ABCDEFGHJKLMNPQRSTUVWXYZ';
  const lower = 'abcdefghijkmnopqrstuvwxyz';
  const digits = '23456789';
  const symbols = '!@#%_-+=';
  const all = upper + lower + digits + symbols;
  const bytes = new Uint8Array(length);
  crypto.getRandomValues(bytes);
  const chars = [
    upper[bytes[0] % upper.length],
    lower[bytes[1] % lower.length],
    digits[bytes[2] % digits.length],
    symbols[bytes[3] % symbols.length],
  ];
  for (let i = 4; i < length; i += 1) {
    chars.push(all[bytes[i] % all.length]);
  }
  return chars.join('');
}

async function copyText(text: string, label = '已复制到剪贴板') {
  try {
    await navigator.clipboard.writeText(text);
    toast.success(label);
  } catch {
    toast.warning('浏览器阻止了自动复制，请手动选中复制');
  }
}

async function loadUsers() {
  loading.value = true;
  loadError.value = '';
  try {
    const res = await api.listAdminUsers();
    users.value = res.items || [];
    summary.value = res.summary;
  } catch (err) {
    loadError.value = err instanceof ApiError ? err.message : '加载用户列表失败。';
  } finally {
    loading.value = false;
  }
}

function openCreate() {
  createForm.value = {
    username: '',
    display_name: '',
    role: 'member',
    password: '',
    confirmPassword: '',
  };
  showCreateModal.value = true;
}

function fillCreatePassword() {
  const pwd = generateStrongPassword();
  createForm.value.password = pwd;
  createForm.value.confirmPassword = pwd;
}

async function submitCreate() {
  const username = createForm.value.username.trim().toLowerCase();
  const pwd = createForm.value.password;
  if (!/^[\u4e00-\u9fff\u3400-\u4dbfa-z0-9][\u4e00-\u9fff\u3400-\u4dbfa-z0-9_.\-·]{1,63}$/.test(username)) {
    toast.warning('用户名格式不正确', '须为 2～64 位，支持中文、字母、数字及下划线/点/连字符（不能含空格）。');
    return;
  }
  if (pwd.length < 6 || pwd.length > 128) {
    toast.warning('密码长度须为 6～128 位字符');
    return;
  }
  if (pwd !== createForm.value.confirmPassword) {
    toast.warning('两次输入的密码不一致');
    return;
  }
  creating.value = true;
  try {
    const created = await api.createAdminUser({
      username,
      password: pwd,
      role: createForm.value.role,
      display_name: createForm.value.display_name.trim(),
    });
    showCreateModal.value = false;
    issuedCredential.value = { username: created.username, password: pwd, kind: 'create' };
    toast.success(`已创建账号「${created.username}」`);
    await loadUsers();
  } catch (err) {
    toast.error('创建账号失败', err instanceof ApiError ? err.message : '请稍后重试。');
  } finally {
    creating.value = false;
  }
}

function openEdit(item: AdminUserItem) {
  editingUser.value = item;
  editForm.value = {
    display_name: item.display_name || '',
    role: item.role,
    active: item.active,
  };
}

async function submitEdit() {
  const target = editingUser.value;
  if (!target) return;
  savingEdit.value = true;
  try {
    await api.updateAdminUser(target.user_id, {
      display_name: editForm.value.display_name.trim(),
      role: editForm.value.role,
      active: editForm.value.active,
    });
    editingUser.value = null;
    toast.success(`已更新账号「${target.username}」`);
    await loadUsers();
  } catch (err) {
    toast.error('更新账号失败', err instanceof ApiError ? err.message : '请稍后重试。');
  } finally {
    savingEdit.value = false;
  }
}

async function toggleActiveQuick(item: AdminUserItem) {
  const nextActive = !item.active;
  try {
    await api.updateAdminUser(item.user_id, { active: nextActive });
    toast.success(
      nextActive ? `已重新启用账号「${item.username}」` : `已停用账号「${item.username}」`,
      nextActive ? undefined : '该账号的已有登录会话将立即失效。',
    );
    await loadUsers();
  } catch (err) {
    toast.error('切换账号状态失败', err instanceof ApiError ? err.message : '请稍后重试。');
  }
}

function openReset(item: AdminUserItem) {
  resettingUser.value = item;
  resetForm.value = { password: '', confirmPassword: '' };
}

function fillResetPassword() {
  const pwd = generateStrongPassword();
  resetForm.value.password = pwd;
  resetForm.value.confirmPassword = pwd;
}

async function submitReset() {
  const target = resettingUser.value;
  if (!target) return;
  const pwd = resetForm.value.password;
  if (pwd.length < 6 || pwd.length > 128) {
    toast.warning('新密码长度须为 6～128 位字符');
    return;
  }
  if (pwd !== resetForm.value.confirmPassword) {
    toast.warning('两次输入的新密码不一致');
    return;
  }
  resetting.value = true;
  try {
    await api.resetAdminUserPassword(target.user_id, pwd);
    resettingUser.value = null;
    issuedCredential.value = { username: target.username, password: pwd, kind: 'reset' };
    toast.success(`已重置账号「${target.username}」的登录密码`);
    await loadUsers();
  } catch (err) {
    toast.error('重置密码失败', err instanceof ApiError ? err.message : '请稍后重试。');
  } finally {
    resetting.value = false;
  }
}

onMounted(() => {
  void loadUsers();
});
</script>

<template>
  <div class="page">
    <div class="page-header">
      <div>
        <div class="page-eyebrow">系统管理 · 仅超级管理员可见</div>
        <h1 class="page-title">登录用户管理</h1>
        <p class="page-subtitle">
          管理工作台登录账号、角色权限、启停状态与密码重置；停用账号后其浏览器会话将立即失效，所有操作均记入系统审计日志。
        </p>
      </div>
      <div class="row-actions">
        <button type="button" class="btn btn-secondary" :disabled="loading" @click="loadUsers">
          <Icon name="refresh" :size="15" />
          <span>刷新</span>
        </button>
        <button type="button" class="btn btn-primary" data-testid="create-user-btn" @click="openCreate">
          <Icon name="plus" :size="15" />
          <span>新建登录账号</span>
        </button>
      </div>
    </div>

    <!-- One-time credential handoff banner -->
    <div v-if="issuedCredential" class="admin-cred-banner">
      <div class="admin-cred-body">
        <Icon name="key" :size="16" style="color: var(--brand)" />
        <div>
          <strong>
            {{ issuedCredential.kind === 'create' ? '新账号已创建' : '密码已重置' }}（仅展示本次，请安全转交本人）
          </strong>
          <div class="mono" style="margin-top: 4px; font-size: 13px">
            用户名：<strong>{{ issuedCredential.username }}</strong> · 密码：<strong>{{ issuedCredential.password }}</strong>
          </div>
        </div>
      </div>
      <div class="row-actions">
        <button
          type="button"
          class="btn btn-secondary btn-sm"
          @click="copyText(`用户名：${issuedCredential.username}\n密码：${issuedCredential.password}`, '已复制账号与密码')"
        >
          复制账号密码
        </button>
        <button type="button" class="btn btn-ghost btn-sm" @click="issuedCredential = null">
          <Icon name="x" :size="14" />
        </button>
      </div>
    </div>

    <!-- KPI strip -->
    <div class="admin-kpi-grid">
      <div class="admin-kpi-card">
        <div class="admin-kpi-label">账号总数</div>
        <div class="admin-kpi-value num">{{ summary.total }}</div>
        <div class="admin-kpi-sub">超级管理员 {{ summary.superadmin_count }} · 经办人 {{ summary.member_count }}</div>
      </div>
      <div class="admin-kpi-card">
        <div class="admin-kpi-label">启用中账号</div>
        <div class="admin-kpi-value num" style="color: var(--success)">{{ summary.active_count }}</div>
        <div class="admin-kpi-sub">可正常登录与制作标书</div>
      </div>
      <div class="admin-kpi-card">
        <div class="admin-kpi-label">已停用账号</div>
        <div class="admin-kpi-value num" :style="{ color: summary.disabled_count > 0 ? 'var(--warning)' : 'var(--ink-muted)' }">
          {{ summary.disabled_count }}
        </div>
        <div class="admin-kpi-sub">历史项目与审计记录仍保留</div>
      </div>
      <div class="admin-kpi-card">
        <div class="admin-kpi-label">密码安全策略</div>
        <div class="admin-kpi-value" style="font-size: 15px">Argon2id · 6+ 位</div>
        <div class="admin-kpi-sub">会话有效期 8 小时 · 登录限频保护</div>
      </div>
    </div>

    <!-- Users Card -->
    <div class="card">
      <div class="card-header admin-toolbar">
        <div class="admin-filter-group">
          <div class="chip-group">
            <button type="button" class="chip" :class="{ active: roleFilter === 'all' }" @click="roleFilter = 'all'">
              全部角色（{{ users.length }}）
            </button>
            <button type="button" class="chip" :class="{ active: roleFilter === 'superadmin' }" @click="roleFilter = 'superadmin'">
              超级管理员（{{ summary.superadmin_count }}）
            </button>
            <button type="button" class="chip" :class="{ active: roleFilter === 'member' }" @click="roleFilter = 'member'">
              经办人（{{ summary.member_count }}）
            </button>
          </div>
          <div class="view-toggle" role="group" aria-label="账号状态筛选">
            <button type="button" :class="{ active: statusFilter === 'all' }" @click="statusFilter = 'all'">全部</button>
            <button type="button" :class="{ active: statusFilter === 'active' }" @click="statusFilter = 'active'">启用中</button>
            <button type="button" :class="{ active: statusFilter === 'disabled' }" @click="statusFilter = 'disabled'">已停用</button>
          </div>
        </div>
        <input
          v-model="searchText"
          type="search"
          class="input"
          style="width: 240px"
          placeholder="搜索用户名、姓名或 IP…"
        />
      </div>

      <div v-if="loadError" class="empty-state" style="color: var(--danger)">
        {{ loadError }}
      </div>
      <div v-else-if="loading" class="empty-state">
        <span class="spinner" /> 正在加载用户列表…
      </div>
      <div v-else-if="!filteredUsers.length" class="empty-state">
        暂无匹配的登录账号。
      </div>
      <div v-else class="table-wrap">
        <table class="table">
          <thead>
            <tr>
              <th>账号与姓名</th>
              <th>角色权限</th>
              <th>状态</th>
              <th>项目 / 运行</th>
              <th>最近登录</th>
              <th>创建时间</th>
              <th style="text-align: right">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="item in filteredUsers" :key="item.user_id" :class="{ 'row-disabled': !item.active }">
              <td>
                <div class="admin-user-cell">
                  <div class="admin-avatar" :class="{ 'is-admin': item.role === 'superadmin' }">
                    {{ (item.display_name || item.username).slice(0, 1).toUpperCase() }}
                  </div>
                  <div>
                    <div class="admin-user-main">
                      <strong class="mono">{{ item.username }}</strong>
                      <span v-if="item.display_name" class="muted">· {{ item.display_name }}</span>
                      <span v-if="isSelf(item)" class="badge badge-info">当前登录</span>
                    </div>
                    <div class="subtle mono" style="font-size: 11px">ID {{ item.user_id.slice(0, 10) }}</div>
                  </div>
                </div>
              </td>
              <td>
                <span class="badge" :class="item.role === 'superadmin' ? 'badge-brand' : 'badge-muted'">
                  {{ item.role === 'superadmin' ? '超级管理员' : '经办人' }}
                </span>
              </td>
              <td>
                <span class="badge" :class="item.active ? 'badge-success' : 'badge-danger'">
                  {{ item.active ? '启用中' : '已停用' }}
                </span>
              </td>
              <td class="mono" style="font-size: 12.5px">
                {{ item.project_count }} 项目 · {{ item.run_count }} 次运行
              </td>
              <td>
                <template v-if="item.last_login_at">
                  <div class="mono" style="font-size: 12.5px">{{ formatTime(item.last_login_at) }}</div>
                  <div v-if="item.last_login_ip" class="subtle mono" style="font-size: 11px">IP {{ item.last_login_ip }}</div>
                </template>
                <span v-else class="subtle">从未登录</span>
              </td>
              <td class="mono subtle" style="font-size: 12.5px">
                {{ item.created_at ? formatTime(item.created_at) : '—' }}
              </td>
              <td style="text-align: right; white-space: nowrap">
                <button type="button" class="btn btn-ghost btn-sm" @click="openEdit(item)">
                  <Icon name="edit" :size="13" />
                  <span>编辑</span>
                </button>
                <button type="button" class="btn btn-ghost btn-sm" @click="openReset(item)">
                  <Icon name="key" :size="13" />
                  <span>重置密码</span>
                </button>
                <button
                  type="button"
                  class="btn btn-ghost btn-sm"
                  :style="{ color: item.active ? 'var(--danger)' : 'var(--success)' }"
                  :disabled="item.active && (isSelf(item) || isLastActiveAdmin(item))"
                  :title="
                    item.active && isSelf(item)
                      ? '不能停用当前登录的管理员账号'
                      : item.active && isLastActiveAdmin(item)
                        ? '至少保留 1 位启用中的超级管理员'
                        : ''
                  "
                  @click="toggleActiveQuick(item)"
                >
                  {{ item.active ? '停用' : '启用' }}
                </button>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- Create User Modal -->
    <div v-if="showCreateModal" class="modal-backdrop" @click.self="showCreateModal = false">
      <div class="modal-panel">
        <div class="modal-header">
          <h3 class="card-title">新建登录账号</h3>
          <button type="button" class="btn btn-ghost btn-sm" @click="showCreateModal = false">
            <Icon name="x" :size="16" />
          </button>
        </div>
        <form @submit.prevent="submitCreate">
          <div class="modal-body stack-md">
            <div class="field">
              <label class="field-label" for="create-username">登录用户名 *</label>
              <input
                id="create-username"
                v-model="createForm.username"
                class="input mono"
                maxlength="64"
                placeholder="例如：张三 或 zhangsan"
                autocomplete="off"
                autofocus
              />
              <span class="field-hint">2～64 位，支持中文姓名、字母、数字及下划线/点/连字符（不含空格）。</span>
            </div>
            <div class="field">
              <label class="field-label" for="create-display">姓名 / 备注称呼</label>
              <input
                id="create-display"
                v-model="createForm.display_name"
                class="input"
                maxlength="80"
                placeholder="例如：张三（商务编标）"
              />
            </div>
            <div class="field">
              <label class="field-label" for="create-role">角色权限 *</label>
              <select id="create-role" v-model="createForm.role" class="input">
                <option value="member">经办人（仅管理本人项目 · 共用公司公共档案）</option>
                <option value="superadmin">超级管理员（可查看全员项目、用户管理、系统日志与调试台）</option>
              </select>
            </div>
            <div class="field">
              <div class="admin-label-row">
                <label class="field-label" for="create-password">初始密码（6～128 位）*</label>
                <button type="button" class="btn btn-ghost btn-sm" @click="fillCreatePassword">
                  生成随机密码
                </button>
              </div>
              <input
                id="create-password"
                v-model="createForm.password"
                type="password"
                class="input mono"
                minlength="6"
                maxlength="128"
                autocomplete="new-password"
                placeholder="至少 6 位字符"
              />
            </div>
            <div class="field">
              <label class="field-label" for="create-password-confirm">确认初始密码 *</label>
              <input
                id="create-password-confirm"
                v-model="createForm.confirmPassword"
                type="password"
                class="input mono"
                minlength="6"
                maxlength="128"
                autocomplete="new-password"
                placeholder="再次输入密码"
              />
            </div>
          </div>
          <div class="modal-footer">
            <button type="button" class="btn btn-secondary" @click="showCreateModal = false">取消</button>
            <button type="submit" class="btn btn-primary" :disabled="creating">
              <span v-if="creating" class="spinner" />
              <span>{{ creating ? '创建中…' : '确认创建账号' }}</span>
            </button>
          </div>
        </form>
      </div>
    </div>

    <!-- Edit User Modal -->
    <div v-if="editingUser" class="modal-backdrop" @click.self="editingUser = null">
      <div class="modal-panel">
        <div class="modal-header">
          <h3 class="card-title">编辑账号：{{ editingUser.username }}</h3>
          <button type="button" class="btn btn-ghost btn-sm" @click="editingUser = null">
            <Icon name="x" :size="16" />
          </button>
        </div>
        <form @submit.prevent="submitEdit">
          <div class="modal-body stack-md">
            <div class="field">
              <label class="field-label" for="edit-display">姓名 / 备注称呼</label>
              <input id="edit-display" v-model="editForm.display_name" class="input" maxlength="80" />
            </div>
            <div class="field">
              <label class="field-label" for="edit-role">角色权限</label>
              <select
                id="edit-role"
                v-model="editForm.role"
                class="input"
                :disabled="isLastActiveAdmin(editingUser)"
              >
                <option value="member">经办人（仅本人项目）</option>
                <option value="superadmin">超级管理员（全员只读 + 系统管理）</option>
              </select>
              <span v-if="isLastActiveAdmin(editingUser)" class="field-hint">
                当前账号是系统唯一启用中的超级管理员，不可降级为普通经办人。
              </span>
            </div>
            <div class="field">
              <label class="admin-check-label">
                <input
                  v-model="editForm.active"
                  type="checkbox"
                  :disabled="isSelf(editingUser) || isLastActiveAdmin(editingUser)"
                />
                <span>允许该账号登录系统（取消勾选即停用，已有会话立即失效）</span>
              </label>
            </div>
          </div>
          <div class="modal-footer">
            <button type="button" class="btn btn-secondary" @click="editingUser = null">取消</button>
            <button type="submit" class="btn btn-primary" :disabled="savingEdit">
              <span v-if="savingEdit" class="spinner" />
              <span>{{ savingEdit ? '保存中…' : '保存变更' }}</span>
            </button>
          </div>
        </form>
      </div>
    </div>

    <!-- Reset Password Modal -->
    <div v-if="resettingUser" class="modal-backdrop" @click.self="resettingUser = null">
      <div class="modal-panel">
        <div class="modal-header">
          <h3 class="card-title">重置密码：{{ resettingUser.username }}</h3>
          <button type="button" class="btn btn-ghost btn-sm" @click="resettingUser = null">
            <Icon name="x" :size="16" />
          </button>
        </div>
        <form @submit.prevent="submitReset">
          <div class="modal-body stack-md">
            <div class="field">
              <div class="admin-label-row">
                <label class="field-label" for="reset-password">新密码（6～128 位）*</label>
                <button type="button" class="btn btn-ghost btn-sm" @click="fillResetPassword">
                  生成随机密码
                </button>
              </div>
              <input
                id="reset-password"
                v-model="resetForm.password"
                type="password"
                class="input mono"
                minlength="6"
                maxlength="128"
                autocomplete="new-password"
                autofocus
              />
            </div>
            <div class="field">
              <label class="field-label" for="reset-password-confirm">确认新密码 *</label>
              <input
                id="reset-password-confirm"
                v-model="resetForm.confirmPassword"
                type="password"
                class="input mono"
                minlength="6"
                maxlength="128"
                autocomplete="new-password"
              />
            </div>
          </div>
          <div class="modal-footer">
            <button type="button" class="btn btn-secondary" @click="resettingUser = null">取消</button>
            <button type="submit" class="btn btn-primary" :disabled="resetting">
              <span v-if="resetting" class="spinner" />
              <span>{{ resetting ? '重置中…' : '确认重置密码' }}</span>
            </button>
          </div>
        </form>
      </div>
    </div>
  </div>
</template>

<style scoped>
.admin-kpi-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 12px;
  margin-bottom: 16px;
}
.admin-kpi-card {
  background: var(--bg-surface);
  border: 1px solid var(--border-hairline);
  border-radius: var(--radius-md);
  padding: 13px 15px;
  box-shadow: var(--shadow-xs);
}
.admin-kpi-label {
  font-size: 12px;
  color: var(--ink-muted);
}
.admin-kpi-value {
  font-size: 22px;
  font-weight: 700;
  color: var(--ink-primary);
  margin-top: 3px;
  line-height: 1.25;
}
.admin-kpi-sub {
  font-size: 12px;
  color: var(--ink-secondary);
  margin-top: 4px;
}
.admin-cred-banner {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 12px 15px;
  margin-bottom: 14px;
  border-radius: var(--radius-md);
  border: 1px solid var(--brand-border);
  background: var(--brand-soft);
  color: var(--ink-primary);
}
.admin-cred-body {
  display: flex;
  align-items: flex-start;
  gap: 10px;
}
.admin-toolbar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}
.admin-filter-group {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 10px;
}
.admin-user-cell {
  display: flex;
  align-items: center;
  gap: 10px;
}
.admin-avatar {
  width: 32px;
  height: 32px;
  border-radius: 50%;
  background: var(--muted-bg);
  color: var(--ink-secondary);
  display: grid;
  place-items: center;
  font-weight: 700;
  font-size: 13px;
  flex-shrink: 0;
}
.admin-avatar.is-admin {
  background: var(--brand-soft);
  color: var(--brand-ink);
  border: 1px solid var(--brand-border);
}
.admin-user-main {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
}
.row-disabled {
  opacity: 0.72;
}
.badge-brand {
  background: var(--brand-soft);
  color: var(--brand-ink);
  border: 1px solid var(--brand-border);
}
.admin-label-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.admin-check-label {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  font-size: 13px;
  color: var(--ink-primary);
  cursor: pointer;
}
@media (max-width: 960px) {
  .admin-kpi-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}
</style>
