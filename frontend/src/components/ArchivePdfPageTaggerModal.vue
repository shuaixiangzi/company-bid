<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue';
import { Checkbox, Select, SelectOption } from 'ant-design-vue';
import { api, ApiError } from '@/api/client';
import type { ArchiveEntityPageItem, ArchiveEntitySummary } from '@/api/types';
import Icon from '@/components/Icon.vue';
import { useToast } from '@/stores/toast';

const props = defineProps<{
  entityId: string | null;
  entityTitle: string;
}>();

const emit = defineEmits<{
  close: [];
  saved: [entity: ArchiveEntitySummary | null];
}>();

const toast = useToast();
const loading = ref(false);
const saving = ref(false);
const errorText = ref('');
const allPages = ref<ArchiveEntityPageItem[]>([]);
const selectedDocId = ref('');
const activePageNo = ref(1);
const draftRoles = reactive<Record<string, string>>({});
const dirtyKeys = reactive<Record<string, boolean>>({});
const customRole = ref('');

const CORE_ROLES = [
  '合同封面',
  '合同首页',
  '合同范围',
  '合同金额',
  '分项报价清单',
  '合同签章页',
  '关键人员页',
  '发票',
  '验收报告',
  '中标通知书',
  '结算书',
];
const AUX_ROLES = [
  '目录页',
  '技术规范/附件',
  '通用/专用条款',
  '空白/无字页',
];
const AUX_ROLE_SET = new Set(AUX_ROLES);
const showCoreOnly = ref(false);

function isAuxRole(role: string | undefined): boolean {
  return Boolean(role && AUX_ROLE_SET.has(role.trim()));
}

function isCoreRole(role: string | undefined): boolean {
  return Boolean(role && role.trim() && !AUX_ROLE_SET.has(role.trim()));
}

interface DocOption {
  document_id: string;
  filename: string;
  file_format: string;
  page_count: number;
  tagged_count: number;
}

const docOptions = computed<DocOption[]>(() => {
  const map = new Map<string, DocOption>();
  for (const p of allPages.value) {
    let entry = map.get(p.document_id);
    if (!entry) {
      entry = {
        document_id: p.document_id,
        filename: p.original_filename,
        file_format: p.file_format,
        page_count: p.document_page_count || 1,
        tagged_count: 0,
      };
      map.set(p.document_id, entry);
    }
    const currentRole = draftRoles[`${p.document_id}:${p.page_no}`] ?? p.page_role;
    if (isCoreRole(currentRole)) entry.tagged_count += 1;
  }
  return Array.from(map.values()).sort((a, b) => b.page_count - a.page_count || a.filename.localeCompare(b.filename, 'zh-CN'));
});

const activeDocPages = computed(() =>
  allPages.value
    .filter((p) => p.document_id === selectedDocId.value)
    .sort((a, b) => a.page_no - b.page_no),
);

const visibleNavPages = computed(() => {
  if (!showCoreOnly.value) return activeDocPages.value;
  return activeDocPages.value.filter((p) => isCoreRole(draftRoles[`${p.document_id}:${p.page_no}`]));
});

const coreDocPages = computed(() =>
  activeDocPages.value.filter((p) => isCoreRole(draftRoles[`${p.document_id}:${p.page_no}`])),
);

const activePageItem = computed(() =>
  activeDocPages.value.find((p) => p.page_no === activePageNo.value) || activeDocPages.value[0] || null,
);

const currentRoleKey = computed(() => (selectedDocId.value ? `${selectedDocId.value}:${activePageNo.value}` : ''));
const currentRoleText = computed(() => (currentRoleKey.value ? draftRoles[currentRoleKey.value] || '' : ''));

const dirtyCountForDoc = computed(() =>
  activeDocPages.value.filter((p) => dirtyKeys[`${p.document_id}:${p.page_no}`]).length,
);

const previewUrl = computed(() => {
  if (!props.entityId || !selectedDocId.value) return '';
  return api.entityDocumentPagePreviewUrl(props.entityId, selectedDocId.value, activePageNo.value, 1400);
});

async function loadPages() {
  if (!props.entityId) return;
  loading.value = true;
  errorText.value = '';
  allPages.value = [];
  for (const k of Object.keys(draftRoles)) delete draftRoles[k];
  for (const k of Object.keys(dirtyKeys)) delete dirtyKeys[k];
  try {
    const resp = await api.getArchiveEntityPages(props.entityId, { page: 1, page_size: 200 });
    allPages.value = resp.items;
    for (const p of resp.items) {
      draftRoles[`${p.document_id}:${p.page_no}`] = p.page_role || '';
    }
    const docs = docOptions.value;
    selectedDocId.value = docs[0]?.document_id || '';
    activePageNo.value = 1;
  } catch (err) {
    errorText.value = err instanceof ApiError ? err.message : '加载文档页列表失败。';
  } finally {
    loading.value = false;
  }
}

watch(() => props.entityId, (id) => {
  if (id) void loadPages();
}, { immediate: true });

watch(selectedDocId, () => {
  activePageNo.value = activeDocPages.value[0]?.page_no || 1;
});

function setRoleForCurrentPage(role: string) {
  if (!currentRoleKey.value) return;
  draftRoles[currentRoleKey.value] = role;
  dirtyKeys[currentRoleKey.value] = true;
}

function applyCustomRole() {
  const txt = customRole.value.trim();
  if (!txt) return;
  setRoleForCurrentPage(txt);
  customRole.value = '';
}

function stepPage(delta: number) {
  const list = activeDocPages.value;
  if (!list.length) return;
  const idx = list.findIndex((p) => p.page_no === activePageNo.value);
  const next = list[Math.max(0, Math.min(list.length - 1, idx + delta))];
  if (next) activePageNo.value = next.page_no;
}

async function handleSave() {
  if (!props.entityId || !selectedDocId.value || saving.value) return;
  const changed = activeDocPages.value
    .filter((p) => dirtyKeys[`${p.document_id}:${p.page_no}`])
    .map((p) => ({
      page_no: p.page_no,
      page_role: (draftRoles[`${p.document_id}:${p.page_no}`] || '').trim(),
    }));
  if (!changed.length) {
    toast.info('当前文档没有待保存的页角色修改');
    return;
  }
  saving.value = true;
  errorText.value = '';
  try {
    const res = await api.updateArchiveEntityPageRoles(props.entityId, {
      document_id: selectedDocId.value,
      pages: changed,
    });
    for (const item of changed) {
      delete dirtyKeys[`${selectedDocId.value}:${item.page_no}`];
    }
    toast.success(`已保存 ${res.updated_pages} 页关键标注`, `当前关键页：第 ${res.key_pages.join('、') || '无'} 页`);
    emit('saved', res.entity);
  } catch (err) {
    errorText.value = err instanceof ApiError ? err.message : '保存页角色标注失败。';
  } finally {
    saving.value = false;
  }
}
</script>

<template>
  <Teleport to="body">
    <div v-if="entityId" class="modal-backdrop" style="z-index: 1120" @click.self="!saving && emit('close')" @keydown.esc.stop="!saving && emit('close')">
      <section
        class="modal-panel wide"
        style="max-width: 1060px; width: 96vw"
        role="dialog"
        aria-modal="true"
        aria-label="原件翻页与关键页标注"
        data-testid="pdf-page-tagger-modal"
      >
        <header class="modal-header">
          <div>
            <h3 class="card-title">原件懒加载翻页 · 标关键页</h3>
            <div class="subtle" style="font-size: 12px; margin-top: 2px">
              {{ entityTitle }} · 只在点开时按页渲染预览，标出「合同首页 / 范围 / 金额 / 签章页」后自动消除缺件提醒
            </div>
          </div>
          <button type="button" class="btn btn-ghost btn-sm" :disabled="saving" @click="emit('close')">
            <Icon name="x" :size="16" />
          </button>
        </header>

        <div class="modal-body stack-sm" style="max-height: 76vh; overflow-y: auto">
          <div v-if="errorText" class="banner banner-danger" role="alert">{{ errorText }}</div>
          <div v-if="loading" class="empty-state"><span class="spinner" /> 正在读取文档页目录…</div>
          <div v-else-if="!docOptions.length" class="empty-state">该套包暂无可翻页原件。</div>
          <template v-else>
            <div style="display: flex; align-items: center; gap: 10px; flex-wrap: wrap">
              <label class="field-label" style="margin: 0">选择文档：</label>
              <Select v-model:value="selectedDocId" style="min-width: 260px; max-width: 460px; flex: 1">
                <SelectOption v-for="d in docOptions" :key="d.document_id" :value="d.document_id">
                  {{ d.filename }}（{{ d.page_count }} 页 · 已标 {{ d.tagged_count }} 页）
                </SelectOption>
              </Select>
              <div style="margin-left: auto; display: flex; align-items: center; gap: 6px">
                <button type="button" class="btn btn-secondary btn-sm" :disabled="activePageNo <= 1" @click="stepPage(-1)">
                  上一页
                </button>
                <span class="mono" style="font-size: 12.5px">
                  第 {{ activePageNo }} / {{ activeDocPages.length }} 页
                </span>
                <button
                  type="button"
                  class="btn btn-secondary btn-sm"
                  :disabled="activePageNo >= activeDocPages.length"
                  @click="stepPage(1)"
                >
                  下一页
                </button>
              </div>
            </div>

            <div class="tagger-layout">
              <!-- Left: Lazy page preview -->
              <div class="tagger-preview-pane">
                <img
                  v-if="previewUrl"
                  :key="previewUrl"
                  :src="previewUrl"
                  :alt="`第 ${activePageNo} 页预览`"
                  class="tagger-preview-img"
                />
              </div>

              <!-- Right: Page strip & quick role buttons -->
              <div class="tagger-side-pane stack-md">
                <div class="stack-sm">
                  <div style="font-weight: 600; font-size: 13px">
                    当前第 {{ activePageNo }} 页角色：
                    <span v-if="isCoreRole(currentRoleText)" class="badge badge-brand">{{ currentRoleText }}（投标核心页）</span>
                    <span v-else-if="isAuxRole(currentRoleText)" class="badge badge-muted">{{ currentRoleText }}（归档辅助页）</span>
                    <span v-else class="subtle">未标注</span>
                  </div>
                  <div class="subtle" style="font-size: 11.5px">核心引用页（默认自动纳入投标选页）：</div>
                  <div class="tagger-chip-grid">
                    <button
                      v-for="role in CORE_ROLES"
                      :key="role"
                      type="button"
                      class="btn btn-sm"
                      :class="currentRoleText === role ? 'btn-primary' : 'btn-secondary'"
                      @click="setRoleForCurrentPage(role)"
                    >
                      {{ role }}
                    </button>
                  </div>
                  <div class="subtle" style="font-size: 11.5px; margin-top: 4px">归档辅助页（仅检索与翻看，默认不附标书）：</div>
                  <div class="tagger-chip-grid">
                    <button
                      v-for="role in AUX_ROLES"
                      :key="role"
                      type="button"
                      class="btn btn-sm"
                      :class="currentRoleText === role ? 'btn-primary' : 'btn-ghost'"
                      style="border: 1px solid var(--border-hairline)"
                      @click="setRoleForCurrentPage(role)"
                    >
                      {{ role }}
                    </button>
                    <button
                      type="button"
                      class="btn btn-ghost btn-sm"
                      style="color: var(--danger)"
                      :disabled="!currentRoleText"
                      @click="setRoleForCurrentPage('')"
                    >
                      清除标注
                    </button>
                  </div>
                  <div style="display: flex; gap: 6px; margin-top: 4px">
                    <input
                      v-model="customRole"
                      class="input"
                      placeholder="自定义页角色（回车应用）"
                      @keydown.enter.prevent="applyCustomRole"
                    />
                    <button type="button" class="btn btn-secondary btn-sm" @click="applyCustomRole">应用</button>
                  </div>
                </div>

                <div class="stack-sm">
                  <div style="display: flex; align-items: center; justify-content: space-between; gap: 6px; flex-wrap: wrap">
                    <span style="font-weight: 600; font-size: 12.5px">
                      页码导航（蓝=核心页 · 灰=辅助页）
                    </span>
                    <Checkbox v-model:checked="showCoreOnly">
                      仅看核心页（{{ coreDocPages.length }}）
                    </Checkbox>
                  </div>
                  <div class="tagger-page-grid">
                    <button
                      v-for="p in visibleNavPages"
                      :key="p.page_id"
                      type="button"
                      class="tagger-page-btn mono"
                      :class="{
                        current: p.page_no === activePageNo,
                        tagged: isCoreRole(draftRoles[`${p.document_id}:${p.page_no}`]),
                        aux: isAuxRole(draftRoles[`${p.document_id}:${p.page_no}`]),
                      }"
                      :title="draftRoles[`${p.document_id}:${p.page_no}`] || `第 ${p.page_no} 页`"
                      @click="activePageNo = p.page_no"
                    >
                      <span>p{{ p.page_no }}</span>
                      <span v-if="isCoreRole(draftRoles[`${p.document_id}:${p.page_no}`])" class="tagger-dot" />
                    </button>
                  </div>
                </div>

                <div v-if="activePageItem" class="subtle" style="font-size: 11.5px">
                  投标核心引用页（{{ coreDocPages.length }} 页）：
                  <span v-if="coreDocPages.length">
                    {{
                      coreDocPages
                        .map((p) => `p${p.page_no}(${draftRoles[`${p.document_id}:${p.page_no}`]})`)
                        .join(' · ')
                    }}
                  </span>
                  <span v-else>尚未标注</span>
                </div>
              </div>
            </div>
          </template>
        </div>

        <footer class="modal-footer">
          <span v-if="dirtyCountForDoc > 0" class="badge badge-warning" style="margin-right: auto">
            有 {{ dirtyCountForDoc }} 页标注待保存
          </span>
          <button type="button" class="btn btn-secondary" :disabled="saving" @click="emit('close')">关闭</button>
          <button
            type="button"
            class="btn btn-primary"
            :disabled="saving || dirtyCountForDoc === 0"
            data-testid="save-pdf-page-roles-btn"
            @click="handleSave"
          >
            <span v-if="saving" class="spinner" />
            <span>{{ saving ? '正在保存…' : '保存关键页标注' }}</span>
          </button>
        </footer>
      </section>
    </div>
  </Teleport>
</template>

<style scoped>
.tagger-layout {
  display: grid;
  grid-template-columns: minmax(0, 1.35fr) minmax(260px, 0.9fr);
  gap: 16px;
  align-items: start;
}
.tagger-preview-pane {
  border: 1px solid var(--border);
  border-radius: 8px;
  background: var(--bg-subtle, #f6f8fa);
  min-height: 460px;
  max-height: 60vh;
  overflow: auto;
  display: flex;
  align-items: flex-start;
  justify-content: center;
  padding: 10px;
}
.tagger-preview-img {
  max-width: 100%;
  height: auto;
  display: block;
  box-shadow: 0 1px 6px rgba(0, 0, 0, 0.08);
  background: #fff;
}
.tagger-side-pane {
  border: 1px solid var(--border-hairline);
  border-radius: 8px;
  padding: 12px;
  background: var(--surface, #fff);
}
.tagger-chip-grid {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}
.tagger-page-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(56px, 1fr));
  gap: 6px;
  max-height: 220px;
  overflow-y: auto;
}
.tagger-page-btn {
  position: relative;
  padding: 5px 4px;
  border: 1px solid var(--border);
  border-radius: 6px;
  background: var(--surface, #fff);
  font-size: 12px;
  cursor: pointer;
}
.tagger-page-btn.tagged {
  border-color: var(--brand, #2563eb);
  background: rgba(37, 99, 235, 0.08);
  font-weight: 600;
}
.tagger-page-btn.aux {
  border-color: var(--border, #d1d5db);
  background: var(--bg-subtle, #f3f4f6);
  color: var(--text-muted, #6b7280);
}
.tagger-page-btn.current {
  outline: 2px solid var(--brand, #2563eb);
  outline-offset: 1px;
}
.tagger-dot {
  position: absolute;
  top: 3px;
  right: 3px;
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--brand, #2563eb);
}
@media (max-width: 820px) {
  .tagger-layout {
    grid-template-columns: 1fr;
  }
}
</style>
