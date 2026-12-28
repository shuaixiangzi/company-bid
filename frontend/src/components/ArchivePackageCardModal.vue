<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue';
import { Checkbox, DatePicker, Input, InputNumber, Select, SelectOption, TabPane, Tabs } from 'ant-design-vue';
import { api, ApiError } from '@/api/client';
import type {
  ArchiveEntitySummary,
  AvailablePersonnelChoice,
  ContractPersonnelRoleCategory,
  ContractPersonnelRoleInput,
  ExtractedResumeProjectHint,
  MaterialStatus,
  PersonnelBindingStatus,
  PersonnelEvidenceSource,
  PersonRelatedContractItem,
  StructuredFactValue,
} from '@/api/types';
import Icon from '@/components/Icon.vue';
import ArchivePdfPageTaggerPane from '@/components/ArchivePdfPageTaggerPane.vue';
import ArchiveContractSubItemsPane from '@/components/ArchiveContractSubItemsPane.vue';
import { useAuth } from '@/stores/auth';
import { useToast } from '@/stores/toast';
import {
  PERSONNEL_FACT_SECTIONS,
  STRUCTURED_FACT_LABELS,
  STRUCTURED_FACT_SCHEMAS,
  VERIFICATION_STATUS_META,
  categoryLabel,
  stripAutoReviewRemarks,
} from '@/utils/format';

const props = withDefaults(
  defineProps<{
    entity: ArchiveEntitySummary | null;
    initialTab?: 'info' | 'pages' | 'subitems';
  }>(),
  {
    initialTab: 'info',
  },
);

const emit = defineEmits<{
  close: [];
  saved: [entity: ArchiveEntitySummary | null];
}>();

const { isSuperadmin } = useAuth();
const toast = useToast();
const saving = ref(false);
const errorText = ref('');
const activeTab = ref<'info' | 'pages' | 'subitems'>('info');
const isContract = computed(() => props.entity?.category === 'performance_contract');
const modalMaxWidth = computed(() => (isContract.value && activeTab.value === 'pages' ? '1080px' : '820px'));

// AI smart-fill from uploaded old resume (.docx/.pdf) or certificate scan (.png/.jpg/.webp)
const resumeFileInput = ref<HTMLInputElement | null>(null);
const resumeExtracting = ref(false);
const resumeExtractSummary = ref('');
const resumeExtractSource = ref('');
const resumeFilledLabels = ref<string[]>([]);
const resumeProjectHints = ref<ExtractedResumeProjectHint[]>([]);
const showProjectHints = ref(false);

const personnelSectionGroups = computed(() => {
  const schema = (STRUCTURED_FACT_SCHEMAS.personnel_social_security || []).filter((s) => s.key !== 'page_role');
  return PERSONNEL_FACT_SECTIONS.map((sec) => ({
    ...sec,
    fields: schema.filter((s) => s.section === sec.key),
  })).filter((g) => g.fields.length > 0);
});

function triggerResumeUpload() {
  if (resumeExtracting.value || saving.value) return;
  resumeFileInput.value?.click();
}

async function onResumeFileSelected(ev: Event) {
  const input = ev.target as HTMLInputElement | null;
  const file = input?.files?.[0];
  if (input) input.value = '';
  const ent = props.entity;
  if (!file || !ent || ent.category !== 'personnel_social_security') return;

  resumeExtracting.value = true;
  errorText.value = '';
  resumeExtractSummary.value = '';
  resumeExtractSource.value = '';
  resumeFilledLabels.value = [];
  resumeProjectHints.value = [];
  showProjectHints.value = false;
  try {
    const personHint = String(facts.person_name || ent.person_name || ent.title || '').trim();
    const res = await api.extractPersonnelResume(file, {
      person_name_hint: personHint || undefined,
    });
    const schemaKeys = new Set((STRUCTURED_FACT_SCHEMAS.personnel_social_security || []).map((s) => s.key));
    const updatedLabels: string[] = [];
    for (const [k, v] of Object.entries(res.facts || {})) {
      if (!schemaKeys.has(k) || k === 'page_role') continue;
      if (v === null || v === undefined || v === '') continue;
      if (typeof v === 'boolean') {
        facts[k] = v;
      } else {
        facts[k] = Array.isArray(v) ? v.join(', ') : String(v);
      }
      updatedLabels.push(STRUCTURED_FACT_LABELS[k] || k);
    }
    resumeExtractSource.value = res.source_filename || file.name;
    resumeExtractSummary.value = res.extraction_summary || '已完成解析，请核对下方字段后点击保存。';
    resumeFilledLabels.value = updatedLabels;
    resumeProjectHints.value = res.project_hints || [];
    if (updatedLabels.length > 0) {
      toast.success(
        `已自动回填 ${updatedLabels.length} 项履历字段`,
        '请核对准确后点击底部「保存并标记已核验」',
      );
    } else {
      toast.warning('未提取到可回填的新字段', res.extraction_summary || '请确认上传文件内容与当前人员匹配');
    }
  } catch (err) {
    errorText.value = err instanceof ApiError ? err.message : '简历 / 证书智能解析失败，请稍后重试。';
  } finally {
    resumeExtracting.value = false;
  }
}

interface EditablePersonnelRoleRow {
  localKey: string;
  person_entity_id: string;
  person_name: string;
  role_category: ContractPersonnelRoleCategory;
  role_name: string;
  binding_status: PersonnelBindingStatus;
  evidence_source: PersonnelEvidenceSource;
  source_pages: number[];
  source_quote: string | null;
  candidate_people: AvailablePersonnelChoice[];
}

const ROLE_CATEGORY_OPTIONS: Array<{ value: ContractPersonnelRoleCategory; label: string; defaultName: string }> = [
  { value: 'project_manager', label: '项目负责人', defaultName: '项目经理' },
  { value: 'technical_lead', label: '技术负责人', defaultName: '技术负责人' },
  { value: 'specialist', label: '专项岗位', defaultName: '阴保工程师' },
  { value: 'participant', label: '项目参与人', defaultName: '项目组成员' },
];

const ROLE_CATEGORY_LABELS: Record<string, string> = {
  project_manager: '项目负责人',
  technical_lead: '技术负责人',
  specialist: '专项岗位',
  participant: '项目参与人',
};

const rolesLoading = ref(false);
const rolesDirty = ref(false);
const roleRows = ref<EditablePersonnelRoleRow[]>([]);
const availablePeople = ref<AvailablePersonnelChoice[]>([]);
const relatedContracts = ref<PersonRelatedContractItem[]>([]);
let roleRowSeq = 0;

function formatPersonOption(p: AvailablePersonnelChoice): string {
  const details = [
    p.highest_title,
    p.cp_level,
    p.major,
    p.employment_status === 'resigned' ? '已离职' : p.employment_status === 'retired_rehire' ? '退休返聘' : '在职',
  ].filter(Boolean);
  return details.length ? `${p.person_name}（${details.join(' · ')}）` : p.person_name;
}

function bindingBadge(status: PersonnelBindingStatus): { label: string; cls: string } {
  if (status === 'confirmed') return { label: '✓ 已绑定', cls: 'badge-success' };
  if (status === 'ambiguous') return { label: '⚠ 重名待选', cls: 'badge-warning' };
  if (status === 'unlinked') return { label: '⚠ 未建档待选', cls: 'badge-warning' };
  return { label: '非本司忽略', cls: 'badge-muted' };
}

async function loadPersonnelRoles(ent: ArchiveEntitySummary) {
  roleRows.value = [];
  availablePeople.value = [];
  relatedContracts.value = [];
  rolesDirty.value = false;
  if (ent.category !== 'performance_contract' && ent.category !== 'personnel_social_security') return;
  rolesLoading.value = true;
  try {
    const resp = await api.getArchiveEntityPersonnelRoles(ent.entity_id);
    if (props.entity?.entity_id !== ent.entity_id) return;
    availablePeople.value = resp.available_people || [];
    relatedContracts.value = resp.related_contracts || [];
    roleRows.value = (resp.roles || []).map((r) => ({
      localKey: `r-${++roleRowSeq}`,
      person_entity_id: r.person_entity_id || '',
      person_name: r.person_name || '',
      role_category: r.role_category || 'project_manager',
      role_name: r.role_name || ROLE_CATEGORY_LABELS[r.role_category] || '项目经理',
      binding_status: r.binding_status || 'unlinked',
      evidence_source: r.evidence_source || 'document_attested',
      source_pages: r.source_pages || [],
      source_quote: r.source_quote || null,
      candidate_people: r.candidate_people || [],
    }));
  } catch {
    // Graceful degradation if older backend or transient error
  } finally {
    rolesLoading.value = false;
  }
}

function addManualPersonnelRole() {
  rolesDirty.value = true;
  roleRows.value.push({
    localKey: `r-${++roleRowSeq}`,
    person_entity_id: '',
    person_name: '',
    role_category: 'project_manager',
    role_name: '项目经理',
    binding_status: 'unlinked',
    evidence_source: 'manual_claimed',
    source_pages: [],
    source_quote: null,
    candidate_people: [],
  });
}

function removePersonnelRole(index: number) {
  rolesDirty.value = true;
  roleRows.value.splice(index, 1);
}

function onRoleCategoryChange(row: EditablePersonnelRoleRow) {
  rolesDirty.value = true;
  const spec = ROLE_CATEGORY_OPTIONS.find((o) => o.value === row.role_category);
  const allDefaults = new Set(ROLE_CATEGORY_OPTIONS.map((o) => o.defaultName));
  if (spec && (!row.role_name.trim() || allDefaults.has(row.role_name.trim()))) {
    row.role_name = spec.defaultName;
  }
}

function selectPersonForRole(row: EditablePersonnelRoleRow, personEntityId: string) {
  rolesDirty.value = true;
  row.person_entity_id = personEntityId;
  const chosen = availablePeople.value.find((p) => p.entity_id === personEntityId);
  if (chosen) {
    row.person_name = chosen.person_name;
    row.binding_status = 'confirmed';
    row.candidate_people = [];
  } else if (row.binding_status === 'confirmed') {
    row.binding_status = 'unlinked';
  }
}

function markRoleExternalIgnored(row: EditablePersonnelRoleRow) {
  rolesDirty.value = true;
  row.person_entity_id = '';
  row.binding_status = 'external_ignored';
  row.candidate_people = [];
}

const form = reactive({
  title: '',
  status: 'active' as MaterialStatus,
  verification_status: 'auto_indexed' as 'scanned_raw' | 'auto_indexed' | 'ai_extracted' | 'human_verified' | 'pending_review',
  review_note: '',
  valid_from: '',
  valid_through: '',
});

const facts = reactive<Record<string, string | boolean>>({});

function initFromEntity(ent: ArchiveEntitySummary | null) {
  errorText.value = '';
  resumeExtractSummary.value = '';
  resumeExtractSource.value = '';
  resumeFilledLabels.value = [];
  resumeProjectHints.value = [];
  showProjectHints.value = false;
  if (!ent) return;
  form.title = ent.title || '';
  form.status = ent.status;
  form.verification_status = (ent.verification_status as typeof form.verification_status) || 'auto_indexed';
  form.review_note = '';
  form.valid_from = ent.valid_from || '';
  form.valid_through = ent.valid_through || '';

  for (const k of Object.keys(facts)) delete facts[k];
  const schema = STRUCTURED_FACT_SCHEMAS[ent.category] || [];
  const src = ent.structured_facts || {};
  for (const spec of schema) {
    if (spec.key === 'page_role') continue;
    const raw = src[spec.key];
    if (spec.kind === 'boolean') {
      facts[spec.key] = raw === true;
    } else if (raw !== undefined && raw !== null) {
      facts[spec.key] = Array.isArray(raw) ? raw.join(', ') : String(raw);
    } else if (spec.key === 'contract_code' && ent.contract_code) {
      facts[spec.key] = ent.contract_code;
    } else if (spec.key === 'client_name' && ent.client_name) {
      facts[spec.key] = ent.client_name;
    } else if (spec.key === 'contract_amount_wan' && ent.amount_wan != null) {
      facts[spec.key] = String(ent.amount_wan);
    } else if (spec.key === 'signed_year' && ent.sign_year != null) {
      facts[spec.key] = String(ent.sign_year);
    } else if (spec.key === 'person_name' && ent.person_name) {
      facts[spec.key] = ent.person_name;
    } else if (spec.key === 'employment_status') {
      facts[spec.key] = ent.employment_status || 'unknown';
    } else if (spec.key === 'dispatch_status') {
      facts[spec.key] = ent.dispatch_status || 'unknown';
    } else {
      facts[spec.key] = '';
    }
  }
  void loadPersonnelRoles(ent);
}

watch(
  [() => props.entity, () => props.initialTab],
  ([ent, tab]) => {
    initFromEntity(ent);
    activeTab.value = ent?.category === 'performance_contract' ? (tab || 'info') : 'info';
  },
  { immediate: true },
);

function handleSubPaneSaved(updated: ArchiveEntitySummary | null) {
  emit('saved', updated);
}

async function submit(forceVerified: boolean) {
  const ent = props.entity;
  if (!ent || saving.value) return;
  const title = form.title.trim();
  if (!title) {
    errorText.value = '套包名称不能为空。';
    return;
  }

  const schema = STRUCTURED_FACT_SCHEMAS[ent.category] || [];
  const factPayload: Record<string, StructuredFactValue | null> = {};
  for (const spec of schema) {
    if (spec.key === 'page_role') continue;
    const val = facts[spec.key];
    if (spec.kind === 'boolean') {
      factPayload[spec.key] = Boolean(val);
    } else if (spec.kind === 'number') {
      const s = String(val ?? '').trim();
      if (!s) {
        factPayload[spec.key] = null;
      } else {
        const num = Number(s);
        if (!Number.isFinite(num) || num < 0) {
          errorText.value = `${spec.label} 必须为非负数字。`;
          return;
        }
        factPayload[spec.key] = num;
      }
    } else {
      const s = String(val ?? '').trim();
      factPayload[spec.key] = s ? s : null;
    }
  }

  const nextVerStatus = forceVerified ? 'human_verified' : form.verification_status;
  if (nextVerStatus === 'human_verified' && typeof factPayload.remarks === 'string') {
    const cleanedRem = stripAutoReviewRemarks(factPayload.remarks);
    factPayload.remarks = cleanedRem ? cleanedRem : null;
  }
  saving.value = true;
  errorText.value = '';
  try {
    // Sync primary project manager fact from multi-role editor if user modified personnel bindings
    if (ent.category === 'performance_contract' && rolesDirty.value) {
      const primaryPm = roleRows.value.find(
        (r) => r.role_category === 'project_manager' && r.binding_status !== 'external_ignored' && r.person_name.trim(),
      );
      if (primaryPm) {
        factPayload.project_manager_name = primaryPm.person_name.trim();
      } else if (!roleRows.value.some((r) => r.role_category === 'project_manager' && r.binding_status !== 'external_ignored')) {
        factPayload.project_manager_name = null;
      }
    }

    const res = await api.updateArchiveEntityCard(ent.entity_id, {
      title,
      status: form.status,
      verification_status: nextVerStatus,
      ...(form.review_note.trim() ? { review_note: form.review_note.trim() } : {}),
      valid_from: form.valid_from || null,
      valid_through: form.valid_through || null,
      structured_facts: factPayload,
    });
    if (ent.category === 'performance_contract' && rolesDirty.value) {
      const payloadRoles: ContractPersonnelRoleInput[] = roleRows.value
        .filter((r) => r.person_name.trim() || r.person_entity_id)
        .map((r) => ({
          person_entity_id: r.person_entity_id || null,
          person_name: r.person_name.trim(),
          role_category: r.role_category,
          role_name: r.role_name.trim() || ROLE_CATEGORY_LABELS[r.role_category] || '项目经理',
          binding_status: r.binding_status,
          evidence_source: r.evidence_source,
          source_pages: r.source_pages,
          source_quote: r.source_quote,
        }));
      await api.replaceArchiveEntityPersonnelRoles(ent.entity_id, payloadRoles);
      rolesDirty.value = false;
    }
    toast.success(
      forceVerified ? '已保存并标记为人工已核验' : '套包档案卡片已更新',
      `同步更新 ${res.updated_materials} 件原件并刷新索引`,
    );
    emit('saved', res.entity);
    emit('close');
  } catch (err) {
    errorText.value = err instanceof ApiError ? err.message : '保存套包卡片失败。';
  } finally {
    saving.value = false;
  }
}
</script>

<template>
  <Teleport to="body">
    <div v-if="entity" class="modal-backdrop" @click.self="!saving && emit('close')" @keydown.esc.stop="!saving && emit('close')">
      <section
        class="modal-panel wide"
        :style="{ maxWidth: modalMaxWidth, width: activeTab === 'pages' && isContract ? '96vw' : '100%' }"
        role="dialog"
        aria-modal="true"
        aria-label="档案信息与人工核定"
        data-testid="package-card-modal"
      >
        <header class="modal-header">
          <div>
            <div style="display: flex; align-items: center; gap: 8px; flex-wrap: wrap">
              <h3 class="card-title">{{ isContract ? '合同档案详情' : '档案信息与人工核定' }}</h3>
              <span class="badge badge-muted">{{ categoryLabel(entity.category) }}</span>
              <span
                class="badge"
                :class="`badge-${VERIFICATION_STATUS_META[entity.verification_status]?.tone || 'muted'}`"
              >
                {{ VERIFICATION_STATUS_META[entity.verification_status]?.label || entity.verification_status }}
              </span>
            </div>
            <div class="subtle" style="font-size: 12px; margin-top: 2px">
              {{
                activeTab === 'pages' && isContract
                  ? `${entity.title} · 懒加载翻看原件并标注投标核心页`
                  : activeTab === 'subitems' && isContract
                    ? `${entity.title} · 维护综合合同专业分项与多粒度检索向量`
                    : '核对或修改这份档案的基本信息；点击「保存并标记已核验」后，后续同步或 AI 批量识别不会覆盖已确认数据'
              }}
            </div>
          </div>
          <button type="button" class="btn btn-ghost btn-sm" :disabled="saving" @click="emit('close')">
            <Icon name="x" :size="16" />
          </button>
        </header>

        <div v-if="isContract" style="padding: 0 22px; border-bottom: 1px solid var(--border-hairline); background: var(--bg-surface)">
          <Tabs v-model:activeKey="activeTab" size="small" :tab-bar-style="{ marginBottom: 0 }">
            <TabPane key="info" tab="档案信息" />
            <TabPane key="pages" tab="关键页标注" />
            <TabPane key="subitems" tab="专业分项" />
          </Tabs>
        </div>

        <ArchivePdfPageTaggerPane
          v-if="isContract && activeTab === 'pages'"
          :entity-id="entity.entity_id"
          :entity-title="entity.title"
          :editable="isSuperadmin"
          show-close
          @close="emit('close')"
          @saved="handleSubPaneSaved"
        />

        <ArchiveContractSubItemsPane
          v-else-if="isContract && activeTab === 'subitems'"
          :entity-id="entity.entity_id"
          :title="entity.title"
          :editable="isSuperadmin"
          show-close
          @close="emit('close')"
          @saved="() => handleSubPaneSaved(null)"
        />

        <template v-else>
        <div class="modal-body stack-md" style="max-height: 68vh; overflow-y: auto">
          <div v-if="errorText" class="banner banner-danger" role="alert">
            <Icon name="alert" :size="15" />
            <span>{{ errorText }}</span>
          </div>

          <div class="field">
            <label class="field-label" for="pkg-card-title">套包 / 项目名称 *</label>
            <Input id="pkg-card-title" v-model:value="form.title" :maxlength="200" :disabled="!isSuperadmin" />
          </div>

          <div class="grid-3">
            <div class="field">
              <label class="field-label" for="pkg-card-status">启用状态</label>
              <Select id="pkg-card-status" v-model:value="form.status" style="width: 100%">
                <SelectOption value="active">已启用</SelectOption>
                <SelectOption value="pending_review">待核对</SelectOption>
                <SelectOption value="inactive">已停用</SelectOption>
              </Select>
            </div>
            <div class="field">
              <label class="field-label" for="pkg-card-ver">识别 / 核定状态</label>
              <Select id="pkg-card-ver" v-model:value="form.verification_status" style="width: 100%">
                <SelectOption value="human_verified">人工已核定（锁定防覆盖）</SelectOption>
                <SelectOption value="ai_extracted">AI 已识别（待人工核定）</SelectOption>
                <SelectOption value="auto_indexed">仅台账·未识别</SelectOption>
                <SelectOption value="pending_review">待核对</SelectOption>
                <SelectOption value="scanned_raw">未识别</SelectOption>
              </Select>
            </div>
            <div class="field">
              <label class="field-label" for="pkg-card-vthrough">有效期至（证照选填）</label>
              <DatePicker
                id="pkg-card-vthrough"
                :value="form.valid_through || undefined"
                value-format="YYYY-MM-DD"
                placeholder="选择日期"
                style="width: 100%"
                @update:value="(v) => (form.valid_through = typeof v === 'string' ? v : '')"
              />
            </div>
          </div>

          <!-- One-click AI Resume / Certificate Smart-Fill for Personnel -->
          <div
            v-if="entity.category === 'personnel_social_security'"
            class="profile-section-card stack-sm"
            style="background: linear-gradient(135deg, rgba(180, 83, 9, 0.05), rgba(217, 119, 6, 0.03)); border-color: rgba(180, 83, 9, 0.22)"
            data-testid="personnel-resume-smart-fill"
          >
            <div style="display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap">
              <div style="min-width: 0; flex: 1">
                <div class="profile-section-title" style="display: flex; align-items: center; gap: 6px; margin-bottom: 2px">
                  <Icon name="sparkles" :size="14" />
                  <span>从旧简历 / 证书扫描件一键识别回填</span>
                </div>
                <div class="subtle" style="font-size: 11.5px">
                  上传历史标书简历片段（<code>.docx</code>）、毕业证/建造师证/职称证/安全B证（<code>.pdf</code> / <code>.png</code> / <code>.jpg</code>），AI 仅回填原件明确字段并保留已填项，绝不编造。
                </div>
              </div>
              <input
                ref="resumeFileInput"
                type="file"
                accept=".docx,.pdf,.png,.jpg,.jpeg,.webp"
                style="display: none"
                @change="onResumeFileSelected"
              />
              <button
                type="button"
                class="btn btn-secondary btn-sm"
                :disabled="resumeExtracting || saving"
                data-testid="personnel-resume-upload-btn"
                @click="triggerResumeUpload"
              >
                <span v-if="resumeExtracting" class="spinner" />
                <Icon v-else name="upload" :size="14" />
                <span>{{ resumeExtracting ? '正在智能解析…' : '上传旧简历 / 证书自动填表' }}</span>
              </button>
            </div>

            <div
              v-if="resumeExtractSummary"
              style="padding: 8px 10px; border-radius: 6px; background: rgba(21, 128, 61, 0.08); border: 1px solid rgba(21, 128, 61, 0.25); font-size: 12px"
            >
              <div style="font-weight: 600; color: #166534; margin-bottom: 2px">
                ✓ 已解析《{{ resumeExtractSource }}》{{ resumeFilledLabels.length ? `· 回填 ${resumeFilledLabels.length} 项` : '' }}
              </div>
              <div style="color: #14532d">{{ resumeExtractSummary }}</div>
              <div v-if="resumeFilledLabels.length" style="margin-top: 4px; display: flex; flex-wrap: wrap; gap: 4px">
                <span v-for="lbl in resumeFilledLabels" :key="lbl" class="badge badge-success" style="font-size: 10.5px">
                  {{ lbl }}
                </span>
              </div>
              <div v-if="resumeProjectHints.length" style="margin-top: 6px; padding-top: 6px; border-top: 1px dashed rgba(21, 128, 61, 0.25)">
                <button
                  type="button"
                  class="btn btn-ghost btn-sm"
                  style="font-size: 11.5px; padding: 0; height: auto; color: #166534"
                  @click="showProjectHints = !showProjectHints"
                >
                  {{ showProjectHints ? '收起' : '展开' }}简历中附带的 {{ resumeProjectHints.length }} 条历史业绩线索（含发包人/概况，供核对合同库）
                </button>
                <div v-if="showProjectHints" class="stack-xs" style="margin-top: 6px">
                  <div
                    v-for="(ph, pIdx) in resumeProjectHints"
                    :key="pIdx"
                    style="padding: 5px 8px; background: #fff; border: 1px solid rgba(21, 128, 61, 0.18); border-radius: 4px; font-size: 11.5px"
                  >
                    <div style="font-weight: 600">{{ ph.project_name }} <span v-if="ph.period" class="subtle">（{{ ph.period }}）</span></div>
                    <div v-if="ph.project_overview" class="subtle">概况：{{ ph.project_overview }}</div>
                    <div v-if="ph.client_contact" style="color: #166534">发包人及电话：{{ ph.client_contact }}</div>
                  </div>
                </div>
              </div>
            </div>
          </div>

          <!-- Personnel grouped 4-section editor -->
          <template v-if="entity.category === 'personnel_social_security'">
            <div v-for="sec in personnelSectionGroups" :key="sec.key" class="profile-section-card stack-sm">
              <div>
                <div class="profile-section-title" style="margin-bottom: 1px">{{ sec.title }}</div>
                <div class="subtle" style="font-size: 11px">{{ sec.subtitle }}</div>
              </div>
              <div class="grid-2">
                <div
                  v-for="spec in sec.fields"
                  :key="spec.key"
                  class="field"
                  :style="spec.span2 ? { gridColumn: '1 / -1' } : undefined"
                >
                  <div v-if="spec.kind === 'boolean'" style="margin-top: 6px">
                    <Checkbox
                      :checked="Boolean(facts[spec.key])"
                      @update:checked="(v) => (facts[spec.key] = Boolean(v))"
                    >
                      {{ spec.label }}
                    </Checkbox>
                  </div>
                  <template v-else>
                    <label class="field-label" :for="`pkg-fact-${spec.key}`">{{ spec.label }}</label>
                    <Select
                      v-if="spec.kind === 'select'"
                      :id="`pkg-fact-${spec.key}`"
                      :value="facts[spec.key] == null ? '' : String(facts[spec.key])"
                      style="width: 100%"
                      @update:value="(v) => (facts[spec.key] = String(v ?? ''))"
                    >
                      <SelectOption v-for="opt in spec.options" :key="opt.value" :value="opt.value">{{ opt.label }}</SelectOption>
                    </Select>
                    <DatePicker
                      v-else-if="spec.kind === 'date'"
                      :id="`pkg-fact-${spec.key}`"
                      :value="facts[spec.key] ? String(facts[spec.key]) : undefined"
                      value-format="YYYY-MM-DD"
                      placeholder="选择日期"
                      style="width: 100%"
                      @update:value="(v) => (facts[spec.key] = typeof v === 'string' ? v : '')"
                    />
                    <InputNumber
                      v-else-if="spec.kind === 'number'"
                      :id="`pkg-fact-${spec.key}`"
                      :value="facts[spec.key] === '' || facts[spec.key] === undefined || facts[spec.key] === false ? undefined : Number(facts[spec.key])"
                      :min="0"
                      style="width: 100%"
                      :placeholder="spec.placeholder"
                      @update:value="(v) => (facts[spec.key] = v === null || v === undefined ? '' : String(v))"
                    />
                    <Input
                      v-else
                      :id="`pkg-fact-${spec.key}`"
                      :value="typeof facts[spec.key] === 'boolean' ? '' : String(facts[spec.key] ?? '')"
                      :maxlength="spec.maxLength"
                      :placeholder="spec.placeholder"
                      @update:value="(v) => (facts[spec.key] = String(v ?? ''))"
                    />
                  </template>
                </div>
              </div>
            </div>
          </template>

          <!-- Standard single-section editor for non-personnel categories -->
          <div v-else class="profile-section-card stack-sm">
            <div class="profile-section-title">{{ categoryLabel(entity.category) }} · 核心事实与齐备度</div>
            <div class="grid-2">
              <div
                v-for="spec in (STRUCTURED_FACT_SCHEMAS[entity.category] || []).filter((s) => s.key !== 'page_role')"
                :key="spec.key"
                class="field"
                :style="spec.span2 ? { gridColumn: '1 / -1' } : undefined"
              >
                <div v-if="spec.kind === 'boolean'" style="margin-top: 22px">
                  <Checkbox
                    :checked="Boolean(facts[spec.key])"
                    @update:checked="(v) => (facts[spec.key] = Boolean(v))"
                  >
                    {{ spec.label }}
                  </Checkbox>
                </div>
                <template v-else>
                  <label class="field-label" :for="`pkg-fact-${spec.key}`">{{ spec.label }}</label>
                  <Select
                    v-if="spec.kind === 'select'"
                    :id="`pkg-fact-${spec.key}`"
                    :value="facts[spec.key] == null ? '' : String(facts[spec.key])"
                    style="width: 100%"
                    @update:value="(v) => (facts[spec.key] = String(v ?? ''))"
                  >
                    <SelectOption v-for="opt in spec.options" :key="opt.value" :value="opt.value">{{ opt.label }}</SelectOption>
                  </Select>
                  <DatePicker
                    v-else-if="spec.kind === 'date'"
                    :id="`pkg-fact-${spec.key}`"
                    :value="facts[spec.key] ? String(facts[spec.key]) : undefined"
                    value-format="YYYY-MM-DD"
                    placeholder="选择日期"
                    style="width: 100%"
                    @update:value="(v) => (facts[spec.key] = typeof v === 'string' ? v : '')"
                  />
                  <InputNumber
                    v-else-if="spec.kind === 'number'"
                    :id="`pkg-fact-${spec.key}`"
                    :value="facts[spec.key] === '' || facts[spec.key] === undefined || facts[spec.key] === false ? undefined : Number(facts[spec.key])"
                    :min="0"
                    style="width: 100%"
                    :placeholder="spec.placeholder"
                    @update:value="(v) => (facts[spec.key] = v === null || v === undefined ? '' : String(v))"
                  />
                  <Input
                    v-else
                    :id="`pkg-fact-${spec.key}`"
                    :value="typeof facts[spec.key] === 'boolean' ? '' : String(facts[spec.key] ?? '')"
                    :maxlength="spec.maxLength"
                    :placeholder="spec.placeholder"
                    @update:value="(v) => (facts[spec.key] = String(v ?? ''))"
                  />
                </template>
              </div>
            </div>
          </div>

          <div
            v-if="entity.category === 'performance_contract'"
            class="profile-section-card stack-sm"
            data-testid="contract-personnel-roles-section"
          >
            <div style="display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap">
              <div>
                <div class="profile-section-title" style="margin-bottom: 2px">关联项目人员与角色绑定</div>
                <div class="subtle" style="font-size: 11.5px">
                  原件载明人员可直接作个人业绩；人工认领在考个人业绩时将提示补业主证明；纯物资采购合同可留空。
                </div>
              </div>
              <button type="button" class="btn btn-secondary btn-sm" @click="addManualPersonnelRole">
                + 添加关联人员
              </button>
            </div>
            <div v-if="rolesLoading" class="subtle" style="font-size: 12px">正在加载人员绑定信息…</div>
            <div v-else-if="!roleRows.length" class="subtle" style="font-size: 12px">
              暂未绑定实施人员（企业业绩不受影响；如确系某员工主持/参与，可点击右上角「添加关联人员」人工认领）。
            </div>
            <div v-else class="stack-sm">
              <div
                v-for="(row, rIdx) in roleRows"
                :key="row.localKey"
                style="padding: 8px 10px; border: 1px solid var(--border-hairline); border-radius: 6px; background: var(--bg-surface)"
              >
                <div style="display: flex; align-items: center; gap: 6px; flex-wrap: wrap; margin-bottom: 6px">
                  <span class="badge" :class="bindingBadge(row.binding_status).cls">
                    {{ bindingBadge(row.binding_status).label }}
                  </span>
                  <span class="badge" :class="row.evidence_source === 'document_attested' ? 'badge-info' : 'badge-muted'">
                    {{ row.evidence_source === 'document_attested' ? '原件载明' : '人工认领' }}
                    <template v-if="row.source_pages.length"> · p{{ row.source_pages.join(',') }}</template>
                  </span>
                  <div style="margin-left: auto; display: flex; gap: 4px">
                    <button
                      v-if="row.binding_status === 'ambiguous' || row.binding_status === 'unlinked'"
                      type="button"
                      class="btn btn-ghost btn-sm"
                      style="font-size: 11.5px; padding: 2px 6px"
                      @click="markRoleExternalIgnored(row)"
                    >
                      非本司忽略
                    </button>
                    <button
                      type="button"
                      class="btn btn-ghost btn-sm"
                      style="font-size: 11.5px; padding: 2px 6px; color: var(--danger, #c62828)"
                      @click="removePersonnelRole(rIdx)"
                    >
                      删除
                    </button>
                  </div>
                </div>
                <div style="display: grid; grid-template-columns: 1.5fr 1fr 1fr; gap: 6px; align-items: center">
                  <Select
                    :value="row.person_entity_id"
                    size="small"
                    style="width: 100%"
                    aria-label="选择系统人员"
                    @update:value="(v) => selectPersonForRole(row, String(v ?? ''))"
                  >
                    <SelectOption value="">
                      {{ row.person_name ? `未绑定档案（原文：${row.person_name}）` : '— 选择系统内员工 —' }}
                    </SelectOption>
                    <SelectOption v-for="p in availablePeople" :key="p.entity_id" :value="p.entity_id">
                      {{ formatPersonOption(p) }}
                    </SelectOption>
                  </Select>
                  <Select
                    v-model:value="row.role_category"
                    size="small"
                    style="width: 100%"
                    aria-label="标准岗位分类"
                    @change="onRoleCategoryChange(row)"
                  >
                    <SelectOption v-for="opt in ROLE_CATEGORY_OPTIONS" :key="opt.value" :value="opt.value">
                      {{ opt.label }}
                    </SelectOption>
                  </Select>
                  <Input
                    v-model:value="row.role_name"
                    size="small"
                    :maxlength="60"
                    placeholder="具体岗位名"
                    @change="rolesDirty = true"
                  />
                </div>
                <div
                  v-if="row.binding_status === 'ambiguous' && row.candidate_people.length"
                  style="margin-top: 6px; display: flex; align-items: center; gap: 6px; flex-wrap: wrap; font-size: 11.5px"
                >
                  <span style="color: var(--warning); font-weight: 500">系统内存在重名，请点选确认：</span>
                  <button
                    v-for="cand in row.candidate_people"
                    :key="cand.entity_id"
                    type="button"
                    class="btn btn-secondary btn-sm"
                    style="font-size: 11.5px; padding: 2px 8px"
                    @click="selectPersonForRole(row, cand.entity_id)"
                  >
                    绑定：{{ formatPersonOption(cand) }}
                  </button>
                </div>
                <div
                  v-else-if="row.binding_status === 'unlinked' && row.person_name"
                  style="margin-top: 4px; font-size: 11.5px; color: var(--warning)"
                >
                  系统人员库暂未查到「{{ row.person_name }}」，可从上方下拉手动指定对应员工，或点「非本司忽略」；若该员工尚未建档，日后建档时系统会自动关联。
                </div>
              </div>
            </div>
          </div>

          <div
            v-if="entity.category === 'personnel_social_security'"
            class="profile-section-card stack-sm"
            data-testid="person-related-contracts-section"
          >
            <div class="profile-section-title">
              名下关联业绩合同（{{ relatedContracts.length }} 份）
            </div>
            <div v-if="rolesLoading" class="subtle" style="font-size: 12px">正在查询关联业绩…</div>
            <div v-else-if="!relatedContracts.length" class="subtle" style="font-size: 12px">
              暂未关联到业绩合同（可在对应业绩合同的「档案信息」里绑定该员工及岗位）。
            </div>
            <div v-else class="stack-xs">
              <div
                v-for="rc in relatedContracts"
                :key="rc.role_id"
                style="display: flex; align-items: center; justify-content: space-between; gap: 8px; padding: 6px 8px; border: 1px solid var(--border-hairline); border-radius: 6px; font-size: 12px"
              >
                <div style="min-width: 0">
                  <div style="font-weight: 600; white-space: nowrap; overflow: hidden; text-overflow: ellipsis">
                    <span v-if="rc.contract_code" class="mono subtle" style="margin-right: 4px">{{ rc.contract_code }}</span>
                    {{ rc.contract_title }}
                  </div>
                  <div class="subtle" style="font-size: 11.5px">
                    {{ rc.client_name || '业主待补' }} · {{ rc.sign_year ? `${rc.sign_year}年` : '年份待补' }} · {{ rc.amount_wan != null ? `${rc.amount_wan}万元` : '金额待补' }}
                  </div>
                  <div style="font-size: 11px; margin-top: 2px; display: flex; gap: 6px; flex-wrap: wrap; align-items: center">
                    <span v-if="rc.client_contact_name || rc.client_contact_phone" style="color: #166534">
                      发包人联系：{{ [rc.client_contact_name, rc.client_contact_phone].filter(Boolean).join(' ') }}
                    </span>
                    <span v-else class="subtle" style="color: #92400e">
                      未维护发包人联系人/电话（去该业绩合同卡片补录后自动带入简历表）
                    </span>
                  </div>
                </div>
                <div style="display: flex; gap: 4px; flex-shrink: 0; align-items: center">
                  <span class="badge badge-info">{{ rc.role_name }}</span>
                  <span class="badge" :class="rc.evidence_source === 'document_attested' ? 'badge-success' : 'badge-warning'">
                    {{ rc.evidence_source === 'document_attested' ? '原件载明' : '人工认领' }}
                  </span>
                </div>
              </div>
            </div>
          </div>

          <div class="field">
            <label class="field-label" for="pkg-card-note">核验 / 变更备注（选填）</label>
            <Input
              id="pkg-card-note"
              v-model:value="form.review_note"
              :maxlength="400"
              :disabled="!isSuperadmin"
              placeholder="例如：已核对合同原件金额 104.34 万元、双方签章页及竣工验收单"
            />
          </div>
        </div>

        <footer class="modal-footer">
          <button type="button" class="btn btn-secondary" :disabled="saving" @click="emit('close')">{{ isSuperadmin ? '取消' : '关闭' }}</button>
          <button v-if="isSuperadmin" type="button" class="btn btn-secondary" :disabled="saving" @click="submit(false)">
            <span v-if="saving" class="spinner" />
            <span>仅保存修改</span>
          </button>
          <button
            v-if="isSuperadmin"
            type="button"
            class="btn btn-primary"
            :disabled="saving"
            data-testid="save-and-verify-card-btn"
            @click="submit(true)"
          >
            <Icon name="check" :size="14" />
            <span>保存并标记「已核验」</span>
          </button>
        </footer>
        </template>
      </section>
    </div>
  </Teleport>
</template>
