<script setup lang="ts">
import { reactive, ref, watch } from 'vue';
import { api, ApiError } from '@/api/client';
import type { MaterialCategory, MaterialDetail, MaterialStatus } from '@/api/types';
import { useAuth } from '@/stores/auth';
import { useToast } from '@/stores/toast';
import { MATERIAL_CATEGORIES, STRUCTURED_FACT_SCHEMAS, categoryLabel } from '@/utils/format';
import { collectStructuredFacts, makeAutoGroupKey, materialDisplayFacts, parsePages, parseTags, resetFactsObject } from '@/utils/materialFields';

const props = defineProps<{ material: MaterialDetail }>();
const emit = defineEmits<{ updated: [] }>();
const { isSuperadmin } = useAuth();
const toast = useToast();
const editForm = reactive({
  name: '',
  category: 'other' as MaterialCategory,
  status: 'pending_review' as MaterialStatus,
  group_key: '',
  group_title: '',
  tagsText: '',
  valid_from: '',
  valid_through: '',
  pagesText: '',
  source_note: '',
});
const editFacts = reactive<Record<string, string | boolean>>({});
const savingEdit = ref(false);
const queueingIngest = ref(false);
const newVersionFile = ref<File | null>(null);
const uploadingVersion = ref(false);
const detailError = ref('');

watch(() => props.material, detail => {
    editForm.name = detail.name;
    editForm.category = detail.category;
    editForm.status = detail.status;
    editForm.group_key = detail.group_key || '';
    editForm.group_title = detail.group_title || '';
    editForm.tagsText = detail.tags.join(', ');
    editForm.valid_from = detail.valid_from || '';
    editForm.valid_through = detail.valid_through || '';
    editForm.pagesText = detail.selection?.pages?.join(', ') || '';
    editForm.source_note = '';
    resetFactsObject(editFacts, detail.category, materialDisplayFacts(detail));
    newVersionFile.value = null;
}, { immediate: true });

watch(
  () => editForm.category,
  (nextCat, prevCat) => {
    if (nextCat !== prevCat && props.material) {
      resetFactsObject(editFacts, nextCat, props.material.structured_facts);
    }
  },
);

async function handleSaveMaterialEdit() {
  const target = props.material;
  if (!target || !isSuperadmin.value) return;
  detailError.value = '';
  const payload: Record<string, unknown> = { expected_version: target.version };
  const nextName = editForm.name.trim();
  const nextTags = parseTags(editForm.tagsText);
  let nextGroupKey = editForm.group_key.trim().toLowerCase() || null;
  const nextGroupTitle = editForm.group_title.trim() || null;
  if (nextGroupTitle && !nextGroupKey) {
    nextGroupKey = makeAutoGroupKey(editForm.category, nextGroupTitle);
  }
  if (nextGroupKey && !/^[a-z0-9][a-z0-9_-]{0,79}$/.test(nextGroupKey)) {
    detailError.value = '分组编号仅支持小写字母、数字、短横线或下划线。';
    return;
  }
  const nextFacts = collectStructuredFacts(editFacts, editForm.category);

  if (nextName && nextName !== target.name) payload.name = nextName;
  if (editForm.category !== target.category) payload.category = editForm.category;
  if (editForm.status !== target.status) payload.status = editForm.status;
  if (nextGroupKey !== (target.group_key || null)) payload.group_key = nextGroupKey;
  if (nextGroupTitle !== (target.group_title || null)) payload.group_title = nextGroupTitle;
  if (JSON.stringify(nextTags) !== JSON.stringify(target.tags)) payload.tags = nextTags;
  if (JSON.stringify(nextFacts) !== JSON.stringify(target.structured_facts || {})) {
    payload.structured_facts = nextFacts;
  }
  if ((editForm.valid_from || null) !== target.valid_from) {
    payload.valid_from = editForm.valid_from || null;
  }
  if ((editForm.valid_through || null) !== target.valid_through) {
    payload.valid_through = editForm.valid_through || null;
  }
  const nextPages = parsePages(editForm.pagesText);
  const prevPages = target.selection?.pages || null;
  if (JSON.stringify(nextPages) !== JSON.stringify(prevPages)) {
    payload.selection = nextPages
      ? {
          pages: nextPages,
          package_parts: target.selection?.package_parts || [],
          crop_box_normalized: target.selection?.crop_box_normalized || null,
          rotate_clockwise: target.selection?.rotate_clockwise || 0,
        }
      : null;
  }
  if (editForm.source_note.trim()) {
    payload.source_note = editForm.source_note.trim();
  }

  if (Object.keys(payload).length <= 1) {
    toast.info('未检测到字段变更');
    return;
  }

  savingEdit.value = true;
  try {
    await api.patchMaterial(target.material_id, payload);
    toast.success('资料属性已更新');
    emit('updated');
  } catch (err) {
    detailError.value = err instanceof ApiError ? err.message : '更新资料失败。';
  } finally {
    savingEdit.value = false;
  }
}

async function handleQueueIngest(materialId: string, version: number) {
  if (!isSuperadmin.value) return;
  queueingIngest.value = true;
  try {
    await api.queueMaterialIngest(materialId, version);
    toast.success('已开始文字识别', '系统会在后台读取原件并整理关键信息。');
    emit('updated');
  } catch (err) {
    toast.error('触发解析入队失败', err instanceof ApiError ? err.message : '请稍后重试。');
  } finally {
    queueingIngest.value = false;
  }
}

function onNewVersionFileChange(event: Event) {
  const input = event.target as HTMLInputElement;
  newVersionFile.value = input.files?.[0] || null;
}

async function handleUploadNewVersion() {
  const target = props.material;
  if (!target || !newVersionFile.value || !isSuperadmin.value) return;
  detailError.value = '';
  uploadingVersion.value = true;
  try {
    const metadata: Record<string, unknown> = {
      expected_version: target.version,
      name: editForm.name.trim() || target.name,
      category: editForm.category,
      status: editForm.status,
      tags: parseTags(editForm.tagsText),
      structured_facts: collectStructuredFacts(editFacts, editForm.category),
    };
    if (editForm.group_key.trim()) metadata.group_key = editForm.group_key.trim().toLowerCase();
    if (editForm.group_title.trim()) metadata.group_title = editForm.group_title.trim();
    if (editForm.valid_from) metadata.valid_from = editForm.valid_from;
    if (editForm.valid_through) metadata.valid_through = editForm.valid_through;
    if (editForm.source_note.trim()) metadata.source_note = editForm.source_note.trim();

    const updated = await api.uploadMaterialVersion(target.material_id, newVersionFile.value, metadata);
    newVersionFile.value = null;
    toast.success('已上传新版本', `${updated.name} 已更新至 v${updated.version}`);
    emit('updated');
  } catch (err) {
    detailError.value = err instanceof ApiError ? err.message : '上传新版本失败。';
  } finally {
    uploadingVersion.value = false;
  }
}

</script>

<template>
  <div v-if="detailError" class="banner banner-danger" role="alert">{{ detailError }}</div>
  <!-- Metadata Edit Form (Superadmin) -->
  <div class="card" style="box-shadow: none">
    <div class="card-header">
      <span style="font-weight: 600">编辑资料信息与所属成套资料（将保存为 v{{ material.version + 1 }}）</span>
      <button
        type="button"
        class="btn btn-secondary btn-sm"
        @click="handleQueueIngest(material.material_id, material.version)"
        :disabled="queueingIngest"
      >
        识别文字
      </button>
    </div>
    <div class="card-body stack-md">
      <div class="grid-3">
        <div class="field">
          <label class="field-label">资料名称</label>
          <input v-model="editForm.name" class="input" />
        </div>
        <div class="field">
          <label class="field-label">资料分类</label>
          <select v-model="editForm.category" class="select">
            <option v-for="c in MATERIAL_CATEGORIES" :key="c.value" :value="c.value">
              {{ c.label }}
            </option>
          </select>
        </div>
        <div class="field">
          <label class="field-label">启用状态</label>
          <select v-model="editForm.status" class="select">
            <option value="active">已启用</option>
            <option value="pending_review">待核对</option>
            <option value="inactive">已停用</option>
          </select>
        </div>
      </div>

      <div class="field">
        <label class="field-label">所属成套资料（可选）</label>
        <input v-model="editForm.group_title" class="input" placeholder="留空表示独立单件；新建名称时自动生成分组编号" />
        <details class="fold-inline" style="margin-top: 6px">
          <summary>高级：手动指定分组编号（{{ editForm.group_key || '自动' }}）</summary>
          <input v-model="editForm.group_key" class="input mono" style="margin-top: 6px" placeholder="小写字母、数字、短横线或下划线" />
        </details>
      </div>

      <div class="profile-section-card stack-sm">
        <div class="profile-section-title" style="margin-bottom: 4px">
          {{ categoryLabel(editForm.category) }} · 关键筛选信息
        </div>
        <div
          v-if="editForm.category === 'personnel_social_security' && editForm.group_key"
          class="subtle"
          style="font-size: 12px; margin-bottom: 6px"
        >
          提示：在职状态、可派状态与在建项目属于该人员整套资料属性，保存后将自动同步到同套全部原件。
        </div>
        <div class="grid-2">
          <div
            v-for="spec in STRUCTURED_FACT_SCHEMAS[editForm.category]"
            :key="spec.key"
            class="field"
          >
            <label v-if="spec.kind === 'boolean'" class="checkbox-line" style="margin-top: 22px">
              <input v-model="editFacts[spec.key]" type="checkbox" />
              <span>{{ spec.label }}</span>
            </label>
            <template v-else>
              <label class="field-label" :for="`edit-fact-${spec.key}`">{{ spec.label }}</label>
              <select v-if="spec.kind === 'select'" :id="`edit-fact-${spec.key}`" v-model="editFacts[spec.key]" class="select">
                <option v-for="option in spec.options" :key="option.value" :value="option.value">{{ option.label }}</option>
              </select>
              <input
                v-else
                :id="`edit-fact-${spec.key}`"
                v-model="editFacts[spec.key]"
                class="input"
                :type="spec.kind"
                :step="spec.kind === 'number' ? 'any' : undefined"
                :maxlength="spec.maxLength"
                :placeholder="spec.placeholder"
              />
            </template>
          </div>
        </div>
      </div>

      <div class="grid-3">
        <div class="field">
          <label class="field-label">有效期起</label>
          <input v-model="editForm.valid_from" class="input" type="date" />
        </div>
        <div class="field">
          <label class="field-label">有效期至</label>
          <input v-model="editForm.valid_through" class="input" type="date" />
        </div>
        <div class="field">
          <label class="field-label">PDF 选定页（可选）</label>
          <input v-model="editForm.pagesText" class="input" placeholder="如：1,2" />
        </div>
      </div>

      <div class="grid-2">
        <div class="field">
          <label class="field-label">标签（逗号分隔）</label>
          <input v-model="editForm.tagsText" class="input" />
        </div>
        <div class="field">
          <label class="field-label">本次变更备注</label>
          <input v-model="editForm.source_note" class="input" placeholder="选填" />
        </div>
      </div>

      <div style="display: flex; justify-content: flex-end">
        <button
          type="button"
          class="btn btn-primary btn-sm"
          :disabled="savingEdit"
          @click="handleSaveMaterialEdit"
        >
          <span v-if="savingEdit" class="spinner" />
          <span>保存属性更新</span>
        </button>
      </div>
    </div>
  </div>

  <!-- Upload New Version (Superadmin) -->
  <div class="card" style="box-shadow: none">
    <div class="card-header">
      <span style="font-weight: 600">上传替换原件（生成新版本，旧版本仍保留供历史标书溯源）</span>
    </div>
    <div class="card-body" style="display: flex; align-items: center; gap: 12px; flex-wrap: wrap">
      <input
        type="file"
        accept=".pdf,.docx,.xlsx,.png,.jpg,.jpeg"
        @change="onNewVersionFileChange"
      />
      <button
        type="button"
        class="btn btn-secondary btn-sm"
        :disabled="!newVersionFile || uploadingVersion"
        @click="handleUploadNewVersion"
      >
        <span v-if="uploadingVersion" class="spinner" />
        <span>上传为 v{{ material.version + 1 }}</span>
      </button>
    </div>
  </div>

</template>

