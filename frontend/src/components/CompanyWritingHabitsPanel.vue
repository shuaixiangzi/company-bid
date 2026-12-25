<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue';
import { Switch } from 'ant-design-vue';
import { api, ApiError } from '@/api/client';
import type {
  WritingHabitItem,
  WritingHabitLayoutBlock,
} from '@/api/types';
import { useAuth } from '@/stores/auth';
import { useToast } from '@/stores/toast';
import Icon from '@/components/Icon.vue';

const { isSuperadmin } = useAuth();
const toast = useToast();

const loading = ref(true);
const loadError = ref('');
const precedenceRule = ref('');
const layoutBlocks = ref<WritingHabitLayoutBlock[]>([]);
const items = ref<WritingHabitItem[]>([]);
const scopeFilter = ref<string>('全部');
const expandedIds = reactive<Record<string, boolean>>({});
const togglingId = ref<string | null>(null);
const resetting = ref(false);

// Modal state for create / edit
const modalOpen = ref(false);
const editingHabitId = ref<string | null>(null);
const saving = ref(false);
const formError = ref('');
const form = reactive({
  title: '',
  chapter_scope: '通用',
  bid_types_text: '通用',
  sort_order: 100,
  enabled: true,
  trigger_hint: '',
  when_to_skip: '',
  guidance: '',
  block_types: [] as string[],
  example_json: '',
});

const SCOPE_OPTIONS = ['人员管理', '身份与授权', '企业业绩', '证照资质', '信誉情况', '财务审计', '评审索引', '报价清单', '技术方案', '通用'];
const BLOCK_OPTIONS = [
  { value: 'evidence_card', label: 'evidence_card（跨页重复表头卡片）' },
  { value: 'image_grid', label: 'image_grid（多列并排贴图/粘贴框）' },
  { value: 'source_table', label: 'source_table（复用招标原表）' },
  { value: 'table', label: 'table（标准可编辑表格）' },
  { value: 'group', label: 'group（整组原件图）' },
];

const availableScopes = computed(() => {
  const set = new Set<string>(['全部']);
  for (const item of items.value) {
    if (item.chapter_scope) set.add(item.chapter_scope);
  }
  return [...set];
});

const enabledCount = computed(() => items.value.filter((it) => it.enabled).length);
const filteredItems = computed(() =>
  scopeFilter.value === '全部'
    ? items.value
    : items.value.filter((it) => it.chapter_scope === scopeFilter.value),
);

async function loadHabits() {
  loading.value = true;
  loadError.value = '';
  try {
    const res = await api.listWritingHabits(false);
    precedenceRule.value = res.precedence_rule;
    layoutBlocks.value = res.layout_blocks;
    items.value = res.items;
  } catch (err) {
    loadError.value = err instanceof ApiError ? err.message : '加载公司写标习惯失败。';
  } finally {
    loading.value = false;
  }
}

async function handleToggle(item: WritingHabitItem, checked: boolean) {
  togglingId.value = item.habit_id;
  try {
    const updated = await api.updateWritingHabit(item.habit_id, { enabled: checked });
    const idx = items.value.findIndex((x) => x.habit_id === item.habit_id);
    if (idx >= 0) items.value[idx] = updated;
    toast.success(checked ? '已启用该写标习惯' : '已停用该写标习惯', updated.title);
  } catch (err) {
    toast.error('状态更新失败', err instanceof ApiError ? err.message : '请稍后重试。');
  } finally {
    togglingId.value = null;
  }
}

function openCreateModal() {
  editingHabitId.value = null;
  formError.value = '';
  form.title = '';
  form.chapter_scope = '通用';
  form.bid_types_text = '通用';
  form.sort_order = (items.value.length + 1) * 10;
  form.enabled = true;
  form.trigger_hint = '';
  form.when_to_skip = '若招标文件格式章已提供专用原表或明确规定了排版方式，必须优先服从招标文件并跳过本习惯。';
  form.guidance = '';
  form.block_types = [];
  form.example_json = '';
  modalOpen.value = true;
}

function openEditModal(item: WritingHabitItem) {
  editingHabitId.value = item.habit_id;
  formError.value = '';
  form.title = item.title;
  form.chapter_scope = item.chapter_scope || '通用';
  form.bid_types_text = (item.bid_types || ['通用']).join('、');
  form.sort_order = item.sort_order;
  form.enabled = item.enabled;
  form.trigger_hint = item.trigger_hint;
  form.when_to_skip = item.when_to_skip;
  form.guidance = item.guidance;
  form.block_types = [...(item.block_types || [])];
  form.example_json = item.example_json || '';
  modalOpen.value = true;
}

function toggleBlockType(val: string) {
  const set = new Set(form.block_types);
  if (set.has(val)) set.delete(val);
  else set.add(val);
  form.block_types = [...set];
}

async function handleSave() {
  formError.value = '';
  const bidTypes = form.bid_types_text
    .split(/[、,，/\s]+/)
    .map((s) => s.trim())
    .filter(Boolean);
  if (form.title.trim().length < 2) {
    formError.value = '习惯名称至少 2 个字。';
    return;
  }
  if (form.trigger_hint.trim().length < 4) {
    formError.value = '请填写简短的触发/适用场景（至少 4 个字，供 AI 首步能力表快速判断）。';
    return;
  }
  if (form.guidance.trim().length < 6) {
    formError.value = '请填写具体执行做法（至少 6 个字）。';
    return;
  }
  if (form.example_json.trim()) {
    try {
      JSON.parse(form.example_json.trim());
    } catch {
      formError.value = '积木示例 JSON 格式不合法，请检查括号与双引号或留空。';
      return;
    }
  }
  saving.value = true;
  try {
    const payload = {
      title: form.title.trim(),
      chapter_scope: form.chapter_scope.trim() || '通用',
      bid_types: bidTypes.length ? bidTypes : ['通用'],
      sort_order: Number(form.sort_order) || 100,
      enabled: form.enabled,
      trigger_hint: form.trigger_hint.trim(),
      when_to_skip: form.when_to_skip.trim(),
      guidance: form.guidance.trim(),
      block_types: form.block_types,
      example_json: form.example_json.trim(),
    };
    if (editingHabitId.value) {
      await api.updateWritingHabit(editingHabitId.value, payload);
      toast.success('写标习惯已更新', '下次发起 AI 写标时自动生效。');
    } else {
      await api.createWritingHabit(payload);
      toast.success('已新增写标习惯', '下次发起 AI 写标时将自动出现在 AI 能力表中。');
    }
    modalOpen.value = false;
    await loadHabits();
  } catch (err) {
    formError.value = err instanceof ApiError ? err.message : '保存写标习惯失败。';
  } finally {
    saving.value = false;
  }
}

async function handleDelete(item: WritingHabitItem) {
  if (!window.confirm(`确定删除自定义写标习惯「${item.title}」吗？`)) return;
  try {
    await api.deleteWritingHabit(item.habit_id);
    toast.success('已删除写标习惯', item.title);
    await loadHabits();
  } catch (err) {
    toast.error('删除失败', err instanceof ApiError ? err.message : '请稍后重试。');
  }
}

async function handleResetDefaults() {
  if (!window.confirm('将恢复 8 条内置公司写标习惯为初始推荐版本（不会删除您手动新增的自定义习惯），确认继续？')) {
    return;
  }
  resetting.value = true;
  try {
    const res = await api.resetWritingHabits();
    items.value = res.items;
    toast.success('已恢复内置写标习惯默认设置');
  } catch (err) {
    toast.error('恢复失败', err instanceof ApiError ? err.message : '请稍后重试。');
  } finally {
    resetting.value = false;
  }
}

onMounted(loadHabits);
</script>

<template>
  <div class="card" data-testid="company-writing-habits-panel">
    <div class="card-header">
      <div>
        <h2 class="card-title">公司写标习惯手册（Playbook）</h2>
        <div class="subtle" style="font-size: 12.5px; margin-top: 2px">
          AI 写标启动时自动看到已启用习惯的简短能力表，并结合招标格式按需自主拉取；修改后下次写标立即生效。
        </div>
      </div>
      <div style="display: flex; align-items: center; gap: 8px; flex-wrap: wrap">
        <span class="badge badge-brand">已启用 {{ enabledCount }}/{{ items.length }} 条</span>
        <template v-if="isSuperadmin">
          <button type="button" class="btn btn-secondary btn-sm" :disabled="resetting" @click="handleResetDefaults">
            恢复内置默认
          </button>
          <button type="button" class="btn btn-primary btn-sm" @click="openCreateModal">
            + 新增写标习惯
          </button>
        </template>
      </div>
    </div>

    <div class="card-body stack-md">
      <!-- First-priority governance callout -->
      <div class="habit-precedence-box">
        <Icon name="shield" :size="16" />
        <div>
          <div style="font-weight: 600; font-size: 13px">优先级铁律：本次招标文件指定格式 ＞ 公司写标习惯卡 ＞ 系统默认版式</div>
          <div style="font-size: 12.5px; margin-top: 3px; opacity: 0.92">
            {{ precedenceRule || '凡招标文件已提供原生表格、粘贴框或明确摆放要求时，AI 无条件以招标文件为第一导向，自动跳过冲突的公司习惯。' }}
          </div>
        </div>
      </div>

      <!-- Available generic layout blocks -->
      <div v-if="layoutBlocks.length" class="habit-blocks-strip">
        <span class="subtle" style="font-size: 12px; font-weight: 600">AI 可调用的通用排版积木：</span>
        <div v-for="blk in layoutBlocks" :key="blk.type" class="habit-block-chip" :title="blk.summary">
          <code class="mono">{{ blk.type }}</code>
          <span>{{ blk.title }}</span>
        </div>
      </div>

      <div v-if="loadError" class="banner banner-danger" role="alert">
        <Icon name="alert" :size="16" />
        <span>{{ loadError }}</span>
      </div>

      <div v-else-if="loading" class="subtle" style="padding: 20px 0">正在加载写标习惯手册…</div>

      <template v-else>
        <div class="chip-row">
          <button
            v-for="sc in availableScopes"
            :key="sc"
            type="button"
            class="chip"
            :class="{ active: scopeFilter === sc }"
            @click="scopeFilter = sc"
          >
            {{ sc }}
          </button>
        </div>

        <div class="habit-list">
          <div
            v-for="item in filteredItems"
            :key="item.habit_id"
            class="habit-card"
            :class="{ disabled: !item.enabled }"
          >
            <div class="habit-card-head">
              <div class="habit-card-title-row">
                <strong style="font-size: 14px">{{ item.title }}</strong>
                <span class="badge badge-info">{{ item.chapter_scope }}</span>
                <span v-for="bt in item.bid_types" :key="bt" class="badge badge-muted">{{ bt }}</span>
                <span v-if="item.is_builtin" class="badge badge-muted" style="font-size: 11px">内置</span>
                <span v-else class="badge badge-brand" style="font-size: 11px">自定义</span>
                <code v-for="blk in item.block_types" :key="blk" class="habit-code-tag mono">{{ blk }}</code>
              </div>

              <div class="habit-card-actions">
                <Switch
                  v-if="isSuperadmin"
                  :checked="item.enabled"
                  :loading="togglingId === item.habit_id"
                  size="small"
                  @change="(v) => handleToggle(item, Boolean(v))"
                />
                <span v-else class="badge" :class="item.enabled ? 'badge-success' : 'badge-muted'">
                  {{ item.enabled ? '已启用' : '已停用' }}
                </span>
                <button
                  type="button"
                  class="btn btn-ghost btn-sm"
                  @click="expandedIds[item.habit_id] = !expandedIds[item.habit_id]"
                >
                  {{ expandedIds[item.habit_id] ? '收起细则 ▴' : '展开细则 ▾' }}
                </button>
                <template v-if="isSuperadmin">
                  <button type="button" class="btn btn-ghost btn-sm" @click="openEditModal(item)">编辑</button>
                  <button
                    v-if="!item.is_builtin"
                    type="button"
                    class="btn btn-ghost btn-sm"
                    style="color: var(--danger)"
                    @click="handleDelete(item)"
                  >
                    删除
                  </button>
                </template>
              </div>
            </div>

            <div class="habit-trigger-line">
              <span class="habit-label">能力简述：</span>{{ item.trigger_hint }}
            </div>

            <div v-if="item.when_to_skip" class="habit-skip-line">
              <span class="habit-skip-tag">招标优先 · 退让条件</span>
              <span>{{ item.when_to_skip }}</span>
            </div>

            <div v-if="expandedIds[item.habit_id]" class="habit-detail-drawer">
              <div class="habit-guidance">{{ item.guidance }}</div>
              <pre v-if="item.example_json" class="habit-example mono">{{ item.example_json }}</pre>
            </div>
          </div>
        </div>
      </template>
    </div>

    <!-- Create / Edit Modal -->
    <div v-if="modalOpen" class="modal-backdrop" @click.self="modalOpen = false">
      <div class="modal-panel wide" role="dialog" aria-modal="true" :aria-label="editingHabitId ? '编辑写标习惯' : '新增写标习惯'">
        <div class="modal-header">
          <h3 class="card-title">{{ editingHabitId ? '编辑写标习惯' : '新增写标习惯' }}</h3>
          <button type="button" class="btn btn-ghost btn-sm" @click="modalOpen = false">
            <Icon name="x" :size="16" />
          </button>
        </div>
        <div class="modal-body stack-md">
          <div v-if="formError" class="banner banner-danger" role="alert">{{ formError }}</div>

          <div class="grid-2">
            <div class="field">
              <label class="field-label">习惯名称 *</label>
              <input v-model="form.title" class="input" type="text" placeholder="如：人员证照跨页表头卡" />
            </div>
            <div class="field">
              <label class="field-label">适用章节 *</label>
              <select v-model="form.chapter_scope" class="input">
                <option v-for="sc in SCOPE_OPTIONS" :key="sc" :value="sc">{{ sc }}</option>
              </select>
            </div>
          </div>

          <div class="grid-2">
            <div class="field">
              <label class="field-label">适用标类（顿号或逗号分隔）</label>
              <input v-model="form.bid_types_text" class="input" type="text" placeholder="通用 / 施工工程、技术服务" />
            </div>
            <div class="field">
              <label class="field-label">展示排序（越小越靠前）</label>
              <input v-model.number="form.sort_order" class="input" type="number" min="0" max="9999" />
            </div>
          </div>

          <div class="field">
            <label class="field-label">能力简述（1 句话，展示在 AI 首步能力表供自主判断）*</label>
            <input v-model="form.trigger_hint" class="input" type="text" placeholder="简明说明什么场景下选用本习惯" />
          </div>

          <div class="field">
            <label class="field-label">退让条件（与招标文件要求冲突时的处理原则）</label>
            <textarea
              v-model="form.when_to_skip"
              class="input"
              rows="2"
              placeholder="明确写明什么情况下必须服从招标文件并跳过本习惯"
            />
          </div>

          <div class="field">
            <label class="field-label">详细执行做法（AI 主动拉取本习惯后遵循的细则）*</label>
            <textarea
              v-model="form.guidance"
              class="input"
              rows="5"
              placeholder="按 1. 2. 3. 写清编排结构、排序、表头字段和待办处理方式"
            />
          </div>

          <div class="field">
            <label class="field-label">关联的排版积木（可选）</label>
            <div class="habit-block-checks">
              <label v-for="opt in BLOCK_OPTIONS" :key="opt.value" class="habit-check-pill">
                <input
                  type="checkbox"
                  :checked="form.block_types.includes(opt.value)"
                  @change="toggleBlockType(opt.value)"
                />
                <span>{{ opt.label }}</span>
              </label>
            </div>
          </div>

          <div class="field">
            <label class="field-label">draft_write 积木 JSON 示例（可选，留空不附）</label>
            <textarea
              v-model="form.example_json"
              class="input mono"
              rows="3"
              placeholder='例如：{"type":"evidence_card","header_rows":[["姓名","职务"],["王力志","项目经理"]],"repeat_header":true,"group_id":"<组ID>"}'
            />
          </div>

          <div style="display: flex; justify-content: flex-end; gap: 10px">
            <button type="button" class="btn btn-secondary" @click="modalOpen = false">取消</button>
            <button type="button" class="btn btn-primary" :disabled="saving" @click="handleSave">
              <span v-if="saving" class="spinner" />
              <span>{{ saving ? '保存中…' : '保存习惯' }}</span>
            </button>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.habit-precedence-box {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  padding: 12px 14px;
  border-radius: 10px;
  border: 1px solid #f3c48f;
  background: #fff8ee;
  color: #7c4200;
}

.habit-blocks-strip {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  padding: 10px 12px;
  border-radius: 10px;
  background: var(--bg-subtle);
  border: 1px solid var(--border-hairline);
}

.habit-block-chip {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 3px 9px;
  border-radius: 999px;
  background: var(--bg-surface);
  border: 1px solid var(--border-hairline);
  font-size: 12px;
}

.habit-list {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.habit-card {
  padding: 14px 16px;
  border-radius: 12px;
  border: 1px solid var(--border-hairline);
  background: var(--bg-surface);
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.habit-card.disabled {
  opacity: 0.62;
  background: var(--bg-subtle);
}

.habit-card-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}

.habit-card-title-row {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}

.habit-card-actions {
  display: flex;
  align-items: center;
  gap: 6px;
}

.habit-code-tag {
  font-size: 11px;
  padding: 2px 6px;
  border-radius: 6px;
  background: var(--bg-subtle);
  border: 1px solid var(--border-hairline);
  color: var(--ink-secondary);
}

.habit-trigger-line {
  font-size: 13px;
  color: var(--ink-primary);
  line-height: 1.5;
}

.habit-label {
  color: var(--ink-secondary);
  font-weight: 500;
}

.habit-skip-line {
  display: flex;
  align-items: baseline;
  gap: 8px;
  font-size: 12px;
  color: #7c4200;
  background: #fffaf2;
  border: 1px solid #f5dfc0;
  border-radius: 8px;
  padding: 6px 10px;
  line-height: 1.45;
}

.habit-skip-tag {
  flex-shrink: 0;
  font-weight: 600;
  font-size: 11px;
  padding: 1px 6px;
  border-radius: 4px;
  background: #fde8c8;
  color: #7c4200;
}

.habit-detail-drawer {
  border-top: 1px dashed var(--border-hairline);
  padding-top: 10px;
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.habit-guidance {
  white-space: pre-wrap;
  font-size: 12.5px;
  line-height: 1.65;
  color: var(--ink-secondary);
}

.habit-example {
  margin: 0;
  padding: 10px 12px;
  border-radius: 8px;
  background: var(--bg-subtle);
  border: 1px solid var(--border-hairline);
  font-size: 11.5px;
  overflow-x: auto;
  white-space: pre-wrap;
  word-break: break-all;
}

.habit-block-checks {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.habit-check-pill {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 5px 10px;
  border-radius: 8px;
  border: 1px solid var(--border-hairline);
  background: var(--bg-subtle);
  font-size: 12px;
  cursor: pointer;
}
</style>
