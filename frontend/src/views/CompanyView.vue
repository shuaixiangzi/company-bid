<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue';
import { api, ApiError } from '@/api/client';
import type {
  CompanyProfile,
  MaterialCategory,
  MaterialDetail,
  MaterialStatus,
  MaterialSummary,
} from '@/api/types';
import { useAuth } from '@/stores/auth';
import { useToast } from '@/stores/toast';
import {
  INGEST_STATUS_META,
  MATERIAL_CATEGORIES,
  MATERIAL_STATUS_META,
  PROFILE_FIELD_LIST,
  categoryLabel,
  formatBytes,
  formatTime,
  shortHash,
  validityBadge,
} from '@/utils/format';
import Icon from '@/components/Icon.vue';

const { isSuperadmin } = useAuth();
const toast = useToast();

const activeTab = ref<'materials' | 'profile'>('materials');
const loading = ref(true);
const loadError = ref('');

// Company profile state
const profile = ref<CompanyProfile>({ revision: 0, fields: {}, sources: {} });
const profileDraft = reactive<Record<string, string>>({});
const profileSourceNote = ref('');
const savingProfile = ref(false);

// Materials state
const materials = ref<MaterialSummary[]>([]);
const filterCategory = ref<string>('all');
const filterStatus = ref<string>('all');
const searchText = ref('');

// Upload modal
const showUploadModal = ref(false);
const uploadFile = ref<File | null>(null);
const uploadDragging = ref(false);
const uploading = ref(false);
const uploadError = ref('');
const uploadForm = reactive({
  name: '',
  category: 'business_license' as MaterialCategory,
  status: 'pending_review' as MaterialStatus,
  tagsText: '',
  valid_from: '',
  valid_through: '',
  pagesText: '',
  source_note: '',
});

// Detail / edit modal
const detailLoading = ref(false);
const selectedDetail = ref<MaterialDetail | null>(null);
const editForm = reactive({
  name: '',
  category: 'other' as MaterialCategory,
  status: 'pending_review' as MaterialStatus,
  tagsText: '',
  valid_from: '',
  valid_through: '',
  source_note: '',
});
const savingEdit = ref(false);
const queueingIngest = ref(false);
const newVersionFile = ref<File | null>(null);
const uploadingVersion = ref(false);
const detailError = ref('');

const filteredMaterials = computed(() => {
  const q = searchText.value.trim().toLowerCase();
  return materials.value.filter((item) => {
    if (filterCategory.value !== 'all' && item.category !== filterCategory.value) return false;
    if (filterStatus.value !== 'all' && item.status !== filterStatus.value) return false;
    if (!q) return true;
    return (
      item.name.toLowerCase().includes(q) ||
      item.filename.toLowerCase().includes(q) ||
      item.tags.some((t) => t.toLowerCase().includes(q))
    );
  });
});

const statusStats = computed(() => ({
  total: materials.value.length,
  active: materials.value.filter((m) => m.status === 'active').length,
  pending: materials.value.filter((m) => m.status === 'pending_review').length,
  inactive: materials.value.filter((m) => m.status === 'inactive').length,
}));

function syncProfileDraft(data: CompanyProfile) {
  for (const field of PROFILE_FIELD_LIST) {
    profileDraft[field.key] = data.fields[field.key] || '';
  }
}

async function loadAll() {
  loading.value = true;
  loadError.value = '';
  try {
    const [prof, mats] = await Promise.all([api.getCompanyProfile(), api.listMaterials()]);
    profile.value = prof;
    syncProfileDraft(prof);
    materials.value = mats;
  } catch (err) {
    loadError.value = err instanceof ApiError ? err.message : '加载公司资料库失败。';
  } finally {
    loading.value = false;
  }
}

async function handleSaveProfile() {
  if (!isSuperadmin.value) return;
  const fields: Record<string, string> = {};
  const sources: Record<string, string> = {};
  const existingSources = profile.value.sources || {};
  const note = profileSourceNote.value.trim();

  for (const item of PROFILE_FIELD_LIST) {
    const val = (profileDraft[item.key] || '').trim();
    if (!val) continue;
    fields[item.key] = val;
    if (val === profile.value.fields[item.key] && existingSources[item.key]) {
      sources[item.key] = existingSources[item.key];
    } else if (note) {
      sources[item.key] = note;
    } else if (existingSources[item.key]) {
      sources[item.key] = existingSources[item.key];
    }
  }

  const missingSource = Object.keys(fields).some((k) => !sources[k]);
  if (missingSource && !note) {
    toast.warning('请填写来源说明', '所有已填公司事实均需记录明确原件或人工核对来源。');
    return;
  }

  savingProfile.value = true;
  try {
    const updated = await api.updateCompanyProfile({
      expected_revision: profile.value.revision,
      fields,
      sources,
      ...(note ? { source_note: note } : {}),
    });
    profile.value = updated;
    syncProfileDraft(updated);
    profileSourceNote.value = '';
    toast.success('公司基础档案已保存', `当前生效修订号：v${updated.revision}`);
  } catch (err) {
    toast.error('保存档案失败', err instanceof ApiError ? err.message : '请刷新后重试。');
  } finally {
    savingProfile.value = false;
  }
}

function parseTags(raw: string): string[] {
  return Array.from(
    new Set(
      raw
        .split(/[,，、\s]+/)
        .map((s) => s.trim())
        .filter(Boolean),
    ),
  );
}

function parsePages(raw: string): number[] | null {
  const cleaned = raw.trim();
  if (!cleaned) return null;
  const nums = cleaned
    .split(/[,，\s]+/)
    .map((s) => Number(s.trim()))
    .filter((n) => Number.isInteger(n) && n >= 1);
  if (!nums.length) return null;
  return Array.from(new Set(nums)).sort((a, b) => a - b);
}

function openUploadModal() {
  uploadFile.value = null;
  uploadError.value = '';
  uploadForm.name = '';
  uploadForm.category = 'business_license';
  uploadForm.status = 'pending_review';
  uploadForm.tagsText = '';
  uploadForm.valid_from = '';
  uploadForm.valid_through = '';
  uploadForm.pagesText = '';
  uploadForm.source_note = '';
  showUploadModal.value = true;
}

function pickUploadFile(file: File | null) {
  uploadFile.value = file;
  uploadError.value = '';
  if (file && !uploadForm.name.trim()) {
    uploadForm.name = file.name.replace(/\.[^.]+$/, '');
  }
}

function onUploadFileChange(event: Event) {
  const input = event.target as HTMLInputElement;
  pickUploadFile(input.files?.[0] || null);
}

function onUploadDrop(event: DragEvent) {
  uploadDragging.value = false;
  pickUploadFile(event.dataTransfer?.files?.[0] || null);
}

async function handleUploadMaterial() {
  if (!uploadFile.value) {
    uploadError.value = '请先选择要上传的原件文件（PDF、DOCX、XLSX、PNG 或 JPG）。';
    return;
  }
  if (!uploadForm.name.trim()) {
    uploadError.value = '请填写资料名称。';
    return;
  }
  uploadError.value = '';
  uploading.value = true;
  try {
    const pages = parsePages(uploadForm.pagesText);
    const metadata: Record<string, unknown> = {
      name: uploadForm.name.trim(),
      category: uploadForm.category,
      status: uploadForm.status,
      tags: parseTags(uploadForm.tagsText),
    };
    if (uploadForm.valid_from) metadata.valid_from = uploadForm.valid_from;
    if (uploadForm.valid_through) metadata.valid_through = uploadForm.valid_through;
    if (uploadForm.source_note.trim()) metadata.source_note = uploadForm.source_note.trim();
    if (pages) {
      metadata.selection = {
        pages,
        package_parts: [],
        crop_box_normalized: null,
        rotate_clockwise: 0,
      };
    }
    const created = await api.uploadMaterial(uploadFile.value, metadata);
    showUploadModal.value = false;
    toast.success('资料已上传入库', `${created.name}（v${created.version}）`);
    await loadAll();
  } catch (err) {
    uploadError.value = err instanceof ApiError ? err.message : '上传资料失败。';
  } finally {
    uploading.value = false;
  }
}

async function openDetail(materialId: string) {
  detailLoading.value = true;
  detailError.value = '';
  newVersionFile.value = null;
  try {
    const detail = await api.getMaterial(materialId);
    selectedDetail.value = detail;
    editForm.name = detail.name;
    editForm.category = detail.category;
    editForm.status = detail.status;
    editForm.tagsText = detail.tags.join(', ');
    editForm.valid_from = detail.valid_from || '';
    editForm.valid_through = detail.valid_through || '';
    editForm.source_note = '';
  } catch (err) {
    toast.error('获取资料详情失败', err instanceof ApiError ? err.message : '请稍后重试。');
  } finally {
    detailLoading.value = false;
  }
}

async function handleSaveMaterialEdit() {
  const target = selectedDetail.value;
  if (!target || !isSuperadmin.value) return;
  detailError.value = '';
  const payload: Record<string, unknown> = { expected_version: target.version };
  const nextName = editForm.name.trim();
  const nextTags = parseTags(editForm.tagsText);

  if (nextName && nextName !== target.name) payload.name = nextName;
  if (editForm.category !== target.category) payload.category = editForm.category;
  if (editForm.status !== target.status) payload.status = editForm.status;
  if (JSON.stringify(nextTags) !== JSON.stringify(target.tags)) payload.tags = nextTags;
  if ((editForm.valid_from || null) !== target.valid_from) {
    payload.valid_from = editForm.valid_from || null;
  }
  if ((editForm.valid_through || null) !== target.valid_through) {
    payload.valid_through = editForm.valid_through || null;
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
    await Promise.all([loadAll(), openDetail(target.material_id)]);
  } catch (err) {
    detailError.value = err instanceof ApiError ? err.message : '更新资料失败。';
  } finally {
    savingEdit.value = false;
  }
}

async function handleQuickToggleStatus(item: MaterialSummary) {
  if (!isSuperadmin.value) return;
  const nextStatus: MaterialStatus = item.status === 'active' ? 'inactive' : 'active';
  try {
    await api.patchMaterial(item.material_id, {
      expected_version: item.version,
      status: nextStatus,
    });
    toast.success(
      nextStatus === 'active' ? '已启用该公共资料' : '已停用该公共资料',
      '新创建的标书任务将使用最新快照；历史任务不受影响。',
    );
    await loadAll();
  } catch (err) {
    toast.error('切换状态失败', err instanceof ApiError ? err.message : '请刷新重试。');
  }
}

async function handleQueueIngest(materialId: string, version: number) {
  if (!isSuperadmin.value) return;
  queueingIngest.value = true;
  try {
    await api.queueMaterialIngest(materialId, version);
    toast.success('已加入后台解析/OCR 队列', 'Worker 将异步读取原件并生成待核候选字段。');
    await loadAll();
    if (selectedDetail.value?.material_id === materialId) {
      await openDetail(materialId);
    }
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
  const target = selectedDetail.value;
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
    };
    if (editForm.valid_from) metadata.valid_from = editForm.valid_from;
    if (editForm.valid_through) metadata.valid_through = editForm.valid_through;
    if (editForm.source_note.trim()) metadata.source_note = editForm.source_note.trim();

    const updated = await api.uploadMaterialVersion(target.material_id, newVersionFile.value, metadata);
    newVersionFile.value = null;
    toast.success('已上传新版本', `${updated.name} 已更新至 v${updated.version}`);
    await Promise.all([loadAll(), openDetail(target.material_id)]);
  } catch (err) {
    detailError.value = err instanceof ApiError ? err.message : '上传新版本失败。';
  } finally {
    uploadingVersion.value = false;
  }
}

onMounted(loadAll);
</script>

<template>
  <div class="stack-md">
    <div class="page-header">
      <div>
        <div class="breadcrumb">工作台 / 公司资料管理</div>
        <h1 class="page-title">公司资料管理</h1>
        <p class="page-subtitle">
          固定单公司档案与公共证照/业绩/参考方案库；发起标书制作时自动冻结当前已启用版本快照。
        </p>
      </div>
      <div class="header-actions">
        <button type="button" class="btn btn-secondary" @click="loadAll" :disabled="loading">
          <Icon name="refresh" :size="15" />
          <span>刷新</span>
        </button>
        <button
          v-if="isSuperadmin"
          type="button"
          class="btn btn-primary"
          @click="openUploadModal"
        >
          <Icon name="upload" :size="15" />
          <span>上传公共资料</span>
        </button>
      </div>
    </div>

    <div v-if="loadError" class="banner banner-danger">
      <Icon name="alert" :size="16" />
      <span>{{ loadError }}</span>
    </div>

    <div class="grid-4">
      <div class="kpi-tile">
        <div class="kpi-label">公司档案修订</div>
        <div class="kpi-value mono">v{{ profile.revision }}</div>
        <div class="kpi-sub">{{ profile.fields.company_name || '尚未填写公司名称' }}</div>
      </div>
      <div class="kpi-tile">
        <div class="kpi-label">公共资料总数</div>
        <div class="kpi-value mono">{{ statusStats.total }}</div>
        <div class="kpi-sub">跨项目共享 · 快照不可变</div>
      </div>
      <div class="kpi-tile">
        <div class="kpi-label">当前已启用</div>
        <div class="kpi-value mono" style="color: var(--success)">{{ statusStats.active }}</div>
        <div class="kpi-sub">新建任务自动装配</div>
      </div>
      <div class="kpi-tile">
        <div class="kpi-label">待核对 / 已停用</div>
        <div class="kpi-value mono">
          <span style="color: var(--warning)">{{ statusStats.pending }}</span>
          <span class="subtle" style="font-size: 16px"> / {{ statusStats.inactive }}</span>
        </div>
        <div class="kpi-sub">待核对资料不自动参与匹配</div>
      </div>
    </div>

    <div class="tabs">
      <button
        type="button"
        class="tab-btn"
        :class="{ active: activeTab === 'materials' }"
        @click="activeTab = 'materials'"
      >
        公共资料库（{{ materials.length }}）
      </button>
      <button
        type="button"
        class="tab-btn"
        :class="{ active: activeTab === 'profile' }"
        @click="activeTab = 'profile'"
      >
        固定公司基础档案（v{{ profile.revision }}）
      </button>
    </div>

    <!-- Tab 1: Materials -->
    <div v-if="activeTab === 'materials'" class="card">
      <div class="card-header">
        <div class="chip-row">
          <button
            type="button"
            class="chip"
            :class="{ active: filterCategory === 'all' }"
            @click="filterCategory = 'all'"
          >
            全部分类
          </button>
          <button
            v-for="cat in MATERIAL_CATEGORIES"
            :key="cat.value"
            type="button"
            class="chip"
            :class="{ active: filterCategory === cat.value }"
            @click="filterCategory = cat.value"
          >
            {{ cat.label }}
          </button>
        </div>

        <div class="filter-right">
          <select v-model="filterStatus" class="select" style="width: 126px" aria-label="状态筛选">
            <option value="all">全部状态</option>
            <option value="active">已启用</option>
            <option value="pending_review">待核对</option>
            <option value="inactive">已停用</option>
          </select>
          <input
            v-model="searchText"
            type="search"
            class="input"
            style="width: 210px"
            placeholder="搜索名称、文件名或标签…"
          />
        </div>
      </div>

      <div v-if="loading" class="empty-state">
        <span class="spinner" /> 正在加载公共资料…
      </div>
      <div v-else-if="!filteredMaterials.length" class="empty-state">
        暂无匹配的公共资料。{{ isSuperadmin ? '点击右上角“上传公共资料”添加营业执照、资质、人员或业绩原件。' : '' }}
      </div>
      <div v-else class="table-wrap">
        <table class="table">
          <thead>
            <tr>
              <th>资料名称与原件</th>
              <th>分类</th>
              <th>启用状态</th>
              <th>有效期</th>
              <th>版本</th>
              <th>解析 / OCR 状态</th>
              <th style="text-align: right">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="item in filteredMaterials" :key="item.material_id">
              <td>
                <div style="font-weight: 600">{{ item.name }}</div>
                <div class="subtle" style="font-size: 12px">
                  {{ item.filename }} · {{ formatBytes(item.size_bytes) }} ·
                  <span class="mono">{{ shortHash(item.sha256, 8) }}</span>
                </div>
                <div v-if="item.tags.length" class="chip-row" style="margin-top: 4px">
                  <span v-for="tag in item.tags" :key="tag" class="badge badge-muted">{{ tag }}</span>
                </div>
              </td>
              <td>
                <span class="badge badge-brand">{{ categoryLabel(item.category) }}</span>
              </td>
              <td>
                <span class="badge" :class="`badge-${MATERIAL_STATUS_META[item.status].tone}`">
                  {{ MATERIAL_STATUS_META[item.status].label }}
                </span>
              </td>
              <td>
                <div v-if="item.valid_from || item.valid_through" class="mono" style="font-size: 12px">
                  {{ item.valid_from || '起不限' }} ~ {{ item.valid_through || '长期' }}
                </div>
                <span v-else class="subtle">未标注</span>
                <div v-if="validityBadge(item.valid_through)" style="margin-top: 4px">
                  <span class="badge" :class="`badge-${validityBadge(item.valid_through)!.tone}`">
                    {{ validityBadge(item.valid_through)!.label }}
                  </span>
                </div>
              </td>
              <td class="mono">v{{ item.version }}</td>
              <td>
                <span
                  v-if="item.ingest_status"
                  class="badge"
                  :class="`badge-${INGEST_STATUS_META[item.ingest_status]?.tone || 'muted'}`"
                >
                  {{ INGEST_STATUS_META[item.ingest_status]?.label || item.ingest_status }}
                </span>
                <span v-else class="subtle">尚未入库解析</span>
                <div v-if="item.ingest_error_code" class="mono" style="font-size: 11px; color: var(--danger)">
                  {{ item.ingest_error_code }}
                </div>
              </td>
              <td style="text-align: right; white-space: nowrap">
                <div style="display: inline-flex; gap: 6px">
                  <button type="button" class="btn btn-secondary btn-sm" @click="openDetail(item.material_id)">
                    <Icon name="eye" :size="14" />
                    <span>详情</span>
                  </button>
                  <button
                    v-if="isSuperadmin"
                    type="button"
                    class="btn btn-secondary btn-sm"
                    @click="handleQueueIngest(item.material_id, item.version)"
                    :disabled="queueingIngest"
                  >
                    解析入库
                  </button>
                  <button
                    v-if="isSuperadmin"
                    type="button"
                    class="btn btn-ghost btn-sm"
                    @click="handleQuickToggleStatus(item)"
                  >
                    {{ item.status === 'active' ? '停用' : '启用' }}
                  </button>
                </div>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- Tab 2: Fixed Company Profile -->
    <div v-else class="card">
      <div class="card-header">
        <div>
          <h2 class="card-title">固定公司基础档案</h2>
          <div class="subtle" style="font-size: 12.5px; margin-top: 2px">
            所有已填写字段均带有来源留痕，生成标书时按冻结修订号填充明确槽位，未填字段自动保留待补。
          </div>
        </div>
        <span class="badge badge-brand mono">修订 v{{ profile.revision }}</span>
      </div>

      <div class="card-body stack-md">
        <div v-if="!isSuperadmin" class="banner banner-info">
          <Icon name="shield" :size="16" />
          <span>当前为成员只读视图，仅展示基础识别摘要。如需修改公司档案，请联系超级管理员。</span>
        </div>

        <form v-if="isSuperadmin" class="stack-md" @submit.prevent="handleSaveProfile">
          <div class="grid-2">
            <div v-for="field in PROFILE_FIELD_LIST" :key="field.key" class="field">
              <label class="field-label" :for="`prof-${field.key}`">{{ field.label }}</label>
              <input
                :id="`prof-${field.key}`"
                v-model="profileDraft[field.key]"
                class="input"
                type="text"
                :placeholder="field.placeholder"
              />
              <span v-if="profile.sources?.[field.key]" class="field-hint">
                当前来源：{{ profile.sources[field.key] }}
              </span>
            </div>
          </div>

          <div class="field">
            <label class="field-label" for="prof-source-note">本次修订来源说明（新增或修改字段时必填）</label>
            <input
              id="prof-source-note"
              v-model="profileSourceNote"
              class="input"
              type="text"
              placeholder="例如：核对 2026 年营业执照副本及基本户开户许可证原件"
            />
          </div>

          <div style="display: flex; justify-content: flex-end; gap: 10px">
            <button type="button" class="btn btn-secondary" @click="syncProfileDraft(profile)">
              还原未保存修改
            </button>
            <button type="submit" class="btn btn-primary" :disabled="savingProfile">
              <span v-if="savingProfile" class="spinner" />
              <span>保存为修订 v{{ profile.revision + 1 }}</span>
            </button>
          </div>
        </form>

        <div v-else class="grid-2">
          <div class="kpi-tile">
            <div class="kpi-label">公司名称</div>
            <div style="font-size: 16px; font-weight: 600; margin-top: 6px">
              {{ profile.fields.company_name || '尚未维护' }}
            </div>
          </div>
          <div class="kpi-tile">
            <div class="kpi-label">统一社会信用代码</div>
            <div class="mono" style="font-size: 16px; font-weight: 600; margin-top: 6px">
              {{ profile.fields.unified_social_credit_code || '尚未维护' }}
            </div>
          </div>
        </div>
      </div>
    </div>

    <!-- Upload Material Modal -->
    <div v-if="showUploadModal" class="modal-backdrop" @click.self="showUploadModal = false">
      <div class="modal-panel">
        <div class="modal-header">
          <h3 class="card-title">上传公司公共资料</h3>
          <button type="button" class="btn btn-ghost btn-sm" @click="showUploadModal = false">
            <Icon name="x" :size="16" />
          </button>
        </div>
        <div class="modal-body stack-md">
          <div v-if="uploadError" class="banner banner-danger" role="alert">
            <Icon name="alert" :size="16" />
            <span>{{ uploadError }}</span>
          </div>

          <div
            class="dropzone"
            :class="{ dragging: uploadDragging }"
            @dragover.prevent="uploadDragging = true"
            @dragleave.prevent="uploadDragging = false"
            @drop.prevent="onUploadDrop"
            @click="($refs.matFileInput as HTMLInputElement)?.click()"
          >
            <input
              ref="matFileInput"
              type="file"
              accept=".pdf,.docx,.xlsx,.png,.jpg,.jpeg"
              style="display: none"
              @change="onUploadFileChange"
            />
            <Icon name="upload" :size="24" />
            <div style="font-weight: 600; margin-top: 6px">
              {{ uploadFile ? uploadFile.name : '点击或拖拽上传原件文件' }}
            </div>
            <div class="subtle" style="font-size: 12px; margin-top: 4px">
              {{ uploadFile ? formatBytes(uploadFile.size) : '支持未加密 PDF、DOCX、XLSX、PNG、JPG（拒绝宏与压缩包）' }}
            </div>
          </div>

          <div class="grid-2">
            <div class="field">
              <label class="field-label">资料名称 *</label>
              <input v-model="uploadForm.name" class="input" placeholder="例如：营业执照副本（2026）" />
            </div>
            <div class="field">
              <label class="field-label">资料分类 *</label>
              <select v-model="uploadForm.category" class="select">
                <option v-for="c in MATERIAL_CATEGORIES" :key="c.value" :value="c.value">
                  {{ c.label }}
                </option>
              </select>
            </div>
          </div>

          <div class="grid-3">
            <div class="field">
              <label class="field-label">初始状态</label>
              <select v-model="uploadForm.status" class="select">
                <option value="pending_review">待核对（推荐）</option>
                <option value="active">立即启用</option>
                <option value="inactive">暂不启用</option>
              </select>
            </div>
            <div class="field">
              <label class="field-label">有效期起</label>
              <input v-model="uploadForm.valid_from" class="input" type="date" />
            </div>
            <div class="field">
              <label class="field-label">有效期至</label>
              <input v-model="uploadForm.valid_through" class="input" type="date" />
            </div>
          </div>

          <div class="grid-2">
            <div class="field">
              <label class="field-label">检索标签（逗号分隔）</label>
              <input v-model="uploadForm.tagsText" class="input" placeholder="例如：营业执照, 三证合一" />
            </div>
            <div class="field">
              <label class="field-label">PDF 选定物理页（可选）</label>
              <input v-model="uploadForm.pagesText" class="input" placeholder="例如：1 或 1,2" />
            </div>
          </div>

          <div class="field">
            <label class="field-label">来源备注（可选）</label>
            <input v-model="uploadForm.source_note" class="input" placeholder="说明文件来源或适用范围" />
          </div>
        </div>
        <div class="modal-footer">
          <button type="button" class="btn btn-secondary" @click="showUploadModal = false">取消</button>
          <button type="button" class="btn btn-primary" :disabled="uploading" @click="handleUploadMaterial">
            <span v-if="uploading" class="spinner" />
            <span>{{ uploading ? '正在上传校验…' : '确认上传' }}</span>
          </button>
        </div>
      </div>
    </div>

    <!-- Detail & Version Drawer/Modal -->
    <div v-if="selectedDetail || detailLoading" class="modal-backdrop" @click.self="selectedDetail = null">
      <div class="modal-panel wide">
        <div class="modal-header">
          <h3 class="card-title">
            {{ selectedDetail ? `${selectedDetail.name}（v${selectedDetail.version}）` : '加载中…' }}
          </h3>
          <button type="button" class="btn btn-ghost btn-sm" @click="selectedDetail = null">
            <Icon name="x" :size="16" />
          </button>
        </div>
        <div class="modal-body stack-md" v-if="selectedDetail">
          <div v-if="detailError" class="banner banner-danger">
            <Icon name="alert" :size="16" />
            <span>{{ detailError }}</span>
          </div>

          <div class="banner banner-warning">
            <Icon name="shield" :size="16" />
            <span>
              核验边界：资料入库与 OCR 识别结果仅作为待核候选，不代表已通过本项目资格审查；实际采用以冻结原件与经办复核为准。
            </span>
          </div>

          <div v-if="isSuperadmin" class="card">
            <div class="card-header">
              <span class="card-title">编辑资料元数据与状态</span>
              <button
                type="button"
                class="btn btn-secondary btn-sm"
                :disabled="queueingIngest"
                @click="handleQueueIngest(selectedDetail.material_id, selectedDetail.version)"
              >
                触发当前版本解析 / OCR
              </button>
            </div>
            <div class="card-body stack-sm">
              <div class="grid-3">
                <div class="field">
                  <label class="field-label">资料名称</label>
                  <input v-model="editForm.name" class="input" />
                </div>
                <div class="field">
                  <label class="field-label">分类</label>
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
                  <label class="field-label">标签（逗号分隔）</label>
                  <input v-model="editForm.tagsText" class="input" />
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
                  <span>保存变更</span>
                </button>
              </div>
            </div>
          </div>

          <div v-if="isSuperadmin" class="card">
            <div class="card-header">
              <span class="card-title">上传新版本（保留历史版本不可变）</span>
            </div>
            <div class="card-body" style="display: flex; align-items: center; gap: 12px; flex-wrap: wrap">
              <input type="file" accept=".pdf,.docx,.xlsx,.png,.jpg,.jpeg" @change="onNewVersionFileChange" />
              <button
                type="button"
                class="btn btn-secondary btn-sm"
                :disabled="!newVersionFile || uploadingVersion"
                @click="handleUploadNewVersion"
              >
                <span v-if="uploadingVersion" class="spinner" />
                <span>上传为 v{{ selectedDetail.version + 1 }}</span>
              </button>
            </div>
          </div>

          <div v-if="isSuperadmin && selectedDetail.candidate_fields?.length" class="card">
            <div class="card-header">
              <span class="card-title">解析 / OCR 候选字段（待人工核对）</span>
            </div>
            <div class="card-body">
              <pre class="code-block">{{ JSON.stringify(selectedDetail.candidate_fields, null, 2) }}</pre>
            </div>
          </div>

          <div class="card">
            <div class="card-header">
              <span class="card-title">版本历史（共 {{ selectedDetail.versions.length }} 版）</span>
            </div>
            <div class="table-wrap">
              <table class="table">
                <thead>
                  <tr>
                    <th>版本</th>
                    <th>原文件名</th>
                    <th>状态</th>
                    <th>SHA-256</th>
                    <th>入库状态</th>
                    <th>上传时间</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="ver in selectedDetail.versions" :key="ver.version">
                    <td class="mono">v{{ ver.version }}</td>
                    <td>{{ ver.filename }}（{{ formatBytes(ver.size_bytes) }}）</td>
                    <td>
                      <span class="badge" :class="`badge-${MATERIAL_STATUS_META[ver.status].tone}`">
                        {{ MATERIAL_STATUS_META[ver.status].label }}
                      </span>
                    </td>
                    <td class="mono">{{ shortHash(ver.sha256, 12) }}</td>
                    <td>{{ ver.ingest_status ? INGEST_STATUS_META[ver.ingest_status]?.label || ver.ingest_status : '未入库' }}</td>
                    <td class="mono">{{ formatTime(ver.created_at) }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
          </div>
        </div>
        <div v-else class="modal-body empty-state">
          <span class="spinner" /> 正在加载资料详情…
        </div>
        <div class="modal-footer">
          <button type="button" class="btn btn-secondary" @click="selectedDetail = null">关闭</button>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.filter-right {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
</style>
