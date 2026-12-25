<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import { Checkbox } from 'ant-design-vue';
import { api, ApiError, IdempotentKeyTracker } from '@/api/client';
import type {
  InputPurpose, LibraryHealth, ProjectInputItem, ProjectSummary, RunSummary, WriteScope,
} from '@/api/types';
import { useAuth } from '@/stores/auth';
import { useToast } from '@/stores/toast';
import {
  formatBytes,
  formatSeconds,
  formatTime,
  runStatusLabel,
  runStatusTone,
  shortHash,
} from '@/utils/format';
import Icon from '@/components/Icon.vue';
import ProjectConfirmationPanel from '@/components/ProjectConfirmationPanel.vue';
import TenderEmbeddedFiles from '@/components/TenderEmbeddedFiles.vue';
import TenderPageComposition from '@/components/TenderPageComposition.vue';

const route = useRoute();
const router = useRouter();
const { user, isSuperadmin } = useAuth();
const toast = useToast();

const projectId = computed(() => String(route.params.projectId || ''));
const project = ref<ProjectSummary | null>(null);
const inputs = ref<ProjectInputItem[]>([]);
const runs = ref<RunSummary[]>([]);
const libraryHealth = ref<LibraryHealth | null>(null);
const loading = ref(true);
const loadError = ref('');

// Upload states
const uploadingPurpose = ref<InputPurpose | null>(null);
const draggingPurpose = ref<InputPurpose | null>(null);
const uploadError = ref('');
const deletingInput = ref(false);
const showDeleteModal = ref(false);
const deletingProject = ref(false);

// Start run selection (flat zero-regex upload bundle; backend LLM classifies tender_main/boq/supplement/unrelated)
const excludedTenderIds = ref<string[]>([]);
const selectedEmbeddedByParent = ref<Record<string, string[]>>({});
const selectedSupplementIds = ref<string[]>([]);
const selectedWriteScope = ref<WriteScope>('business_only');
const allowProtectedPricingDetail = ref(false);
const showAdvancedOptions = ref(false);
const startingRun = ref(false);
const startKeyTracker = new IdempotentKeyTracker();

// Segmented project workspace tabs & optional preparation toggles
type ProjectWorkspaceTab = 'create' | 'runs';
function parseProjectTab(raw: unknown, fallback: ProjectWorkspaceTab = 'create'): ProjectWorkspaceTab {
  if (raw === 'create' || raw === 'runs') return raw;
  return fallback;
}
const activeProjectTab = ref<ProjectWorkspaceTab>(parseProjectTab(route.query.tab, 'create'));
const showSupplements = ref(false);
const showPreRunConfirmation = ref(false);
const preRunSummary = ref<{
  revision: number;
  personnelCount: number;
  performanceCount: number;
  paramCount: number;
  highWarnCount: number;
} | null>(null);

function selectProjectTab(tab: ProjectWorkspaceTab) {
  activeProjectTab.value = tab;
  if (route.query.tab !== tab) {
    void router.replace({ query: { ...route.query, tab } });
  }
}

const isOwner = computed(
  () => project.value !== null && project.value.owner_user_id === user.value?.user_id,
);

const tenderInputs = computed(() => inputs.value.filter((item) => item.purpose === 'tender'));
const supplementInputs = computed(() => inputs.value.filter((item) => item.purpose === 'supplement'));
function isPrimaryTenderFormat(format: string): boolean {
  return ['pdf', 'docx'].includes(format.toLowerCase());
}
const activeTenderSources = computed(() =>
  tenderInputs.value.filter((item) => !excludedTenderIds.value.includes(item.input_id)),
);
const activePrimaryTender = computed(() =>
  activeTenderSources.value.find((item) => isPrimaryTenderFormat(item.format)) ?? null,
);
const includedTenderAttachmentIds = computed(() =>
  activeTenderSources.value
    .filter((item) => item.input_id !== activePrimaryTender.value?.input_id)
    .map((item) => item.input_id),
);
const advancedOverrideCount = computed(
  () => (selectedWriteScope.value === 'business_plus_tech_l1' ? 1 : 0) + (allowProtectedPricingDetail.value ? 1 : 0),
);
const activeTenderPdfs = computed(() =>
  activeTenderSources.value.filter((file) => file.format.toLowerCase() === 'pdf'),
);
const activeTenderHashes = computed(() => activeTenderSources.value.map((item) => item.sha256));
const includedEmbeddedFiles = computed(() => activeTenderPdfs.value.flatMap((parent) =>
  (selectedEmbeddedByParent.value[parent.input_id] || []).map((sha256) => ({
    parent_input_id: parent.input_id,
    sha256,
  })),
));
watch(activeTenderSources, () => {
  const byParent: Record<string, string[]> = {};
  for (const parent of activeTenderPdfs.value) {
    const hashes = (selectedEmbeddedByParent.value[parent.input_id] || [])
      .filter((sha256) => !activeTenderHashes.value.includes(sha256));
    if (hashes.length) byParent[parent.input_id] = hashes;
  }
  selectedEmbeddedByParent.value = byParent;
}, { flush: 'sync' });
const includedSupplementIds = computed(() =>
  supplementInputs.value
    .filter((item) => selectedSupplementIds.value.includes(item.input_id))
    .map((item) => item.input_id)
    .sort(),
);
const inputActionsDisabled = computed(
  () => loading.value || uploadingPurpose.value !== null || deletingInput.value || startingRun.value,
);
const canStartRun = computed(
  () => isOwner.value && !inputActionsDisabled.value && Boolean(activePrimaryTender.value),
);
const sortedRuns = computed(() =>
  [...runs.value].sort((a, b) => b.created_at.localeCompare(a.created_at)),
);
const latestRun = computed(() => sortedRuns.value[0] ?? null);
const latestPublishedRun = computed(() => sortedRuns.value.find((r) => r.status === 'succeeded') ?? null);
const hasActiveRun = computed(() =>
  project.value?.has_active_run || runs.value.some((run) => ['queued', 'running', 'retry_wait'].includes(run.status)),
);
const preRunConfiguredCount = computed(() => {
  const s = preRunSummary.value;
  if (!s) return 0;
  return s.personnelCount + s.performanceCount + s.paramCount;
});
const deleteBlockedReason = computed(() => {
  if (project.value?.has_published_release) return '已有正式出稿版本，需保留归档不可删除';
  if (hasActiveRun.value) return '有任务正在制作中，请先取消制作或等待完成后再删除';
  return '';
});

const archiveNotice = computed(() => {
  const counts = libraryHealth.value?.counts;
  if (!counts) return null;
  if (counts.active === 0) {
    return {
      tone: 'warning' as const,
      title: counts.pending_review > 0
        ? `当前公司档案库有 ${counts.pending_review} 份待审核资料尚未启用（已启用 0 份）`
        : '当前公司档案库暂无已启用档案',
      detail: 'AI 写标仅检索已启用的证照、业绩与人员档案；建议先前往公司档案中心审核启用，再生成标书以自动匹配和附原件。',
    };
  }
  if (counts.pending_review > 0 || counts.expired_active > 0) {
    const parts: string[] = [`已启用 ${counts.active} 份`];
    if (counts.pending_review > 0) parts.push(`另有 ${counts.pending_review} 份待审核未启用`);
    if (counts.expired_active > 0) parts.push(`${counts.expired_active} 份已过有效期将自动跳过`);
    return {
      tone: 'info' as const,
      title: `公司档案库状态：${parts.join(' · ')}`,
      detail: '写标仅使用有效期内的已启用档案；若刚从成品审标沉淀了新资料，可先前往启用。',
    };
  }
  return null;
});

async function loadWorkspace() {
  loading.value = true;
  loadError.value = '';
  try {
    const proj = await api.getProject(projectId.value);
    project.value = proj;
    const owner = proj.owner_user_id === user.value?.user_id;
    const [runList, inputList, health] = await Promise.all([
      api.listRuns(projectId.value),
      owner ? api.listProjectInputs(projectId.value) : Promise.resolve([]),
      owner ? api.getLibraryHealth().catch(() => null) : Promise.resolve(null),
    ]);
    runs.value = runList;
    inputs.value = inputList;
    libraryHealth.value = health;
    if (!owner && activeProjectTab.value === 'create') {
      activeProjectTab.value = 'runs';
    }
    if (inputList.some((item) => item.purpose === 'supplement')) {
      showSupplements.value = true;
    }
    selectedSupplementIds.value = includedSupplementIds.value;
    const validTenderIds = new Set(tenderInputs.value.map((item) => item.input_id));
    excludedTenderIds.value = excludedTenderIds.value.filter((id) => validTenderIds.has(id));
  } catch (err) {
    loadError.value = err instanceof ApiError ? err.message : '加载项目工作区失败。';
  } finally {
    loading.value = false;
  }
}

function toggleTenderIncluded(inputId: string, included: boolean) {
  const next = new Set(excludedTenderIds.value);
  if (included) next.delete(inputId);
  else next.add(inputId);
  excludedTenderIds.value = [...next];
}

function toggleSupplement(inputId: string, checked: boolean) {
  const next = new Set(selectedSupplementIds.value);
  if (checked) next.add(inputId);
  else next.delete(inputId);
  selectedSupplementIds.value = [...next];
}

function alreadySelectedHashes(parentId: string) {
  return [
    ...activeTenderHashes.value,
    ...includedEmbeddedFiles.value
      .filter((selection) => selection.parent_input_id !== parentId)
      .map((selection) => selection.sha256),
  ];
}

async function uploadFiles(files: FileList | null, purpose: InputPurpose) {
  if (!files?.length || !isOwner.value || inputActionsDisabled.value) return;
  uploadError.value = '';
  uploadingPurpose.value = purpose;
  try {
    for (const file of Array.from(files)) {
      const saved = await api.uploadProjectInput(projectId.value, file, purpose);
      toast.success(
        purpose === 'tender' ? '招标原件上传成功' : '项目补充资料上传成功',
        `${saved.filename}（${formatBytes(saved.size_bytes)}）`,
      );
    }
  } catch (err) {
    const msg = err instanceof ApiError ? err.message : '上传失败，请检查文件格式。';
    uploadError.value = msg;
    toast.error('文件未通过上传安全检查', msg);
  } finally {
    await loadWorkspace();
    uploadingPurpose.value = null;
    draggingPurpose.value = null;
  }
}

function onFileChange(event: Event, purpose: InputPurpose) {
  const input = event.target as HTMLInputElement;
  void uploadFiles(input.files, purpose);
  input.value = '';
}

function onDrop(event: DragEvent, purpose: InputPurpose) {
  draggingPurpose.value = null;
  void uploadFiles(event.dataTransfer?.files || null, purpose);
}

async function handleDeleteInput(item: ProjectInputItem) {
  if (!isOwner.value || inputActionsDisabled.value) return;
  deletingInput.value = true;
  try {
    await api.deleteProjectInput(projectId.value, item.input_id);
    excludedTenderIds.value = excludedTenderIds.value.filter((id) => id !== item.input_id);
    selectedSupplementIds.value = selectedSupplementIds.value.filter((id) => id !== item.input_id);
    toast.success('文件已移除', item.filename);
    await loadWorkspace();
  } catch (err) {
    toast.error('无法删除该文件', err instanceof ApiError ? err.message : '该文件已被历史版本使用，需保留记录。');
  } finally {
    deletingInput.value = false;
  }
}

async function handleStartRun() {
  if (!canStartRun.value || !activePrimaryTender.value) return;
  const tenderAttachments = includedTenderAttachmentIds.value;
  const embeddedFiles = includedEmbeddedFiles.value;
  const sourceUnpackId = typeof route.query.fromUnpack === 'string' && route.query.fromUnpack.trim()
    ? route.query.fromUnpack.trim()
    : '';
  const payload: Parameters<typeof api.startRun>[1] = {
    tender_input_id: activePrimaryTender.value.input_id,
    ...(tenderAttachments.length ? { tender_attachment_input_ids: tenderAttachments } : {}),
    ...(embeddedFiles.length ? { tender_embedded_files: embeddedFiles } : {}),
    supplement_input_ids: includedSupplementIds.value,
    pipeline: 'semi_finished_agent',
    backend: 'deepseek',
    write_scope: selectedWriteScope.value,
    ...(allowProtectedPricingDetail.value ? { allow_protected_pricing_detail: true } : {}),
    ...(sourceUnpackId ? { source_unpack_id: sourceUnpackId } : {}),
  };
  const key = startKeyTracker.forPayload('start', { projectId: projectId.value, ...payload });
  startingRun.value = true;
  try {
    const created = await api.startRun(projectId.value, payload, key);
    startKeyTracker.reset();
    toast.success(
      '已加入标书制作队列',
      '完成后可下载《投标文件》初稿与《待办与风险清单》。',
    );
    await router.push(`/projects/${projectId.value}/runs/${created.run_id}`);
  } catch (err) {
    toast.error('发起制作失败', err instanceof ApiError ? err.message : '请稍后重试。');
  } finally {
    startingRun.value = false;
  }
}

async function confirmDeleteProject() {
  if (!project.value || !isOwner.value || deleteBlockedReason.value) return;
  deletingProject.value = true;
  try {
    const name = project.value.name;
    await api.deleteProject(project.value.project_id, project.value.revision);
    showDeleteModal.value = false;
    toast.success('项目已删除', `「${name}」已从项目列表移除。`);
    await router.push('/projects');
  } catch (err) {
    if (err instanceof ApiError && err.status === 409) showDeleteModal.value = false;
    toast.error('删除项目失败', err instanceof ApiError ? err.message : '请稍后重试。');
    await loadWorkspace();
  } finally {
    deletingProject.value = false;
  }
}

watch(projectId, () => {
  activeProjectTab.value = parseProjectTab(route.query.tab, 'create');
  excludedTenderIds.value = [];
  showSupplements.value = false;
  showPreRunConfirmation.value = false;
  showAdvancedOptions.value = false;
  preRunSummary.value = null;
  void loadWorkspace();
});

onMounted(loadWorkspace);
</script>

<template>
  <div class="stack-md">
    <div class="page-header">
      <div>
        <div class="breadcrumb">
          <RouterLink to="/projects">项目工作台</RouterLink>
          <span>/</span>
          <span>{{ project?.name || '加载中…' }}</span>
        </div>
        <h1 class="page-title">{{ project?.name || '项目详情' }}</h1>
        <p v-if="project" class="page-subtitle">
          <span>创建于 {{ formatTime(project.created_at) }}</span>
          <span v-if="isSuperadmin" class="mono"> · 修订 v{{ project.revision }} · ID {{ shortHash(project.project_id, 12) }}</span>
        </p>
      </div>
      <div class="header-actions">
        <RouterLink
          v-if="latestPublishedRun"
          :to="`/projects/${projectId}/runs/${latestPublishedRun.run_id}`"
          class="btn btn-soft"
        >
          <Icon name="file" :size="15" />
          <span>查看最新交付</span>
        </RouterLink>
        <button type="button" class="btn btn-secondary" @click="loadWorkspace" :disabled="inputActionsDisabled">
          <Icon name="refresh" :size="15" />
          <span>刷新</span>
        </button>
        <RouterLink
          v-if="isSuperadmin && sortedRuns.length >= 2"
          :to="`/debug/${projectId}/${sortedRuns[0].run_id}?compare=${sortedRuns[1].run_id}`"
          class="btn btn-secondary"
        >
          <Icon name="diff" :size="15" />
          <span>对比最近两版</span>
        </RouterLink>
        <button
          v-if="isOwner && project"
          type="button"
          class="btn btn-danger-outline"
          :disabled="inputActionsDisabled || deletingProject || Boolean(deleteBlockedReason)"
          :title="deleteBlockedReason || '删除项目'"
          :aria-label="deleteBlockedReason || '删除项目'"
          @click="showDeleteModal = true"
        >
          <Icon name="trash" :size="15" />
          <span>删除项目</span>
        </button>
      </div>
    </div>

    <div v-if="loadError" class="banner banner-danger">
      <Icon name="alert" :size="16" />
      <span>{{ loadError }}</span>
    </div>

    <template v-else-if="project">
      <div v-if="!isOwner && isSuperadmin" class="banner banner-info">
        <Icon name="shield" :size="16" />
        <span>
          当前正在以超级管理员身份只读查看成员项目（所有者 ID：<span class="mono">{{ shortHash(project.owner_user_id, 12) }}</span>）。可查看全部运行历史与诊断数据，不越权修改成员文件。
        </span>
      </div>

      <!-- Segmented Project Workspace Tabs -->
      <nav class="workspace-nav" aria-label="项目工作区切换" data-testid="project-workspace-tabs">
        <div class="workspace-tabs" role="tablist">
          <button
            v-if="isOwner"
            type="button"
            role="tab"
            class="workspace-tab"
            :class="{ active: activeProjectTab === 'create' }"
            :aria-selected="activeProjectTab === 'create'"
            data-testid="project-tab-create"
            @click="selectProjectTab('create')"
          >
            <Icon name="play" :size="14" />
            <span>标书制作</span>
            <span class="workspace-tab-pill" :class="activePrimaryTender ? 'tone-success' : tenderInputs.length > 0 ? 'tone-info' : 'tone-muted'">
              {{ activePrimaryTender ? `已纳入 ${activeTenderSources.length} 份文件` : tenderInputs.length > 0 ? '需至少 1 份 PDF/DOCX' : '待上传招标文件' }}
            </span>
          </button>

          <button
            type="button"
            role="tab"
            class="workspace-tab"
            :class="{ active: activeProjectTab === 'runs' }"
            :aria-selected="activeProjectTab === 'runs'"
            data-testid="project-tab-runs"
            @click="selectProjectTab('runs')"
          >
            <Icon name="clock" :size="14" />
            <span>历史版本</span>
            <span class="workspace-tab-pill" :class="hasActiveRun ? 'tone-info' : sortedRuns.length > 0 ? 'tone-success' : 'tone-muted'">
              {{ hasActiveRun ? `制作中 · 共 ${sortedRuns.length} 版` : `共 ${sortedRuns.length} 版` }}
            </span>
          </button>
        </div>
      </nav>

      <!-- Tab 1: Owner Upload & Start Area (kept mounted with v-show for clean state & file inputs) -->
      <div v-if="isOwner" v-show="activeProjectTab === 'create'" class="stack-md" role="tabpanel">
        <div v-if="uploadError" class="banner banner-danger" role="alert">
          <Icon name="alert" :size="16" />
          <div>
            <div style="font-weight: 600">上传未通过格式安全检查</div>
            <div>{{ uploadError }}</div>
          </div>
        </div>

        <!-- Step 1: Tender File Bundle Upload (flat zero-friction list; backend classifies roles by content) -->
        <div class="card">
          <div class="card-header">
            <h2 class="card-title">1. 上传招标文件及附件</h2>
            <span class="badge badge-brand">PDF / DOCX / XLSX · 内容自动归类</span>
          </div>
          <div class="card-body stack-md">
            <div
              class="dropzone"
              :class="{ dragging: draggingPurpose === 'tender', 'dropzone-compact': tenderInputs.length > 0 }"
              @dragover.prevent="draggingPurpose = 'tender'"
              @dragleave.prevent="draggingPurpose = null"
              @drop.prevent="onDrop($event, 'tender')"
              @click="($refs.tenderInput as HTMLInputElement)?.click()"
            >
              <input
                ref="tenderInput"
                type="file"
                name="tender-files"
                accept=".pdf,.docx,.xlsx"
                multiple
                :disabled="inputActionsDisabled"
                style="display: none"
                @change="onFileChange($event, 'tender')"
              />
              <Icon name="upload" :size="tenderInputs.length > 0 ? 18 : 22" />
              <div style="font-weight: 600; margin-top: 4px">
                {{ uploadingPurpose === 'tender' ? '正在上传并检查文件…' : tenderInputs.length > 0 ? '继续上传更多招标附件或澄清补遗' : '点击或拖拽上传本次全部招标文件及附件' }}
              </div>
              <div class="subtle" style="font-size: 12px; margin-top: 2px">
                支持 PDF / DOCX / XLSX 原件，直接全部拖入即可，无需手动区分主件与附件。
              </div>
            </div>

            <div v-if="tenderInputs.length" class="stack-sm">
              <div class="subtle" style="font-size: 12px">
                <template v-if="!activePrimaryTender">
                  请至少纳入 1 份 PDF 或 DOCX 招标文件；已上传的 XLSX 表格将随整包自动读取。
                </template>
                <template v-else>
                  以下文件与 PDF 内嵌附件已全部默认纳入，启动后系统按正文内容自动识别主文件、清单与附件，并拦截误传的无关文件。
                </template>
              </div>
              <div
                v-for="item in tenderInputs"
                :key="item.input_id"
                class="file-row tender-file-row"
                :class="{
                  selected: !excludedTenderIds.includes(item.input_id),
                  excluded: excludedTenderIds.includes(item.input_id),
                }"
              >
                <div class="file-row-info">
                  <div class="tender-head-line">
                    <span class="file-row-name">{{ item.filename }}</span>
                    <span v-if="!excludedTenderIds.includes(item.input_id)" class="badge badge-success" style="font-size: 11px">已纳入</span>
                    <span v-else class="badge badge-muted" style="font-size: 11px">暂不参与</span>
                  </div>
                  <div class="tender-sub-line">
                    <span class="file-row-meta mono">
                      {{ item.format.toUpperCase() }} · {{ formatBytes(item.size_bytes) }}<template v-if="isSuperadmin"> · SHA {{ shortHash(item.sha256, 8) }}</template>
                    </span>
                    <div class="tender-inline-actions">
                      <button
                        type="button"
                        class="inline-link-btn"
                        :disabled="inputActionsDisabled"
                        @click.stop="toggleTenderIncluded(item.input_id, excludedTenderIds.includes(item.input_id))"
                      >
                        {{ excludedTenderIds.includes(item.input_id) ? '重新纳入' : '暂不参与' }}
                      </button>
                    </div>
                  </div>
                  <TenderPageComposition
                    v-if="activeTenderPdfs.includes(item)"
                    :project-id="projectId"
                    :input-id="item.input_id"
                    :uses-tender-ocr="true"
                  />
                  <TenderEmbeddedFiles
                    v-if="activeTenderPdfs.includes(item)"
                    :project-id="projectId"
                    :parent-input-id="item.input_id"
                    :selected="selectedEmbeddedByParent[item.input_id] || []"
                    :already-selected="alreadySelectedHashes(item.input_id)"
                    :disabled="inputActionsDisabled"
                    @change="selectedEmbeddedByParent[item.input_id] = $event"
                  />
                </div>
                <button
                  type="button"
                  class="btn btn-ghost btn-sm"
                  title="移除未使用的原件"
                  :disabled="inputActionsDisabled"
                  @click.prevent="handleDeleteInput(item)"
                >
                  <Icon name="trash" :size="14" />
                </button>
              </div>
            </div>
            <div v-else class="subtle" style="font-size: 12.5px">尚未上传招标文件。全部拖入后即可直接点击下方「开始制作标书」。</div>
          </div>
        </div>

        <!-- Optional Preparations Strip (Supplements + Pre-Run Confirmation, collapsed by default for calm UX) -->
        <div class="card prep-card">
          <div class="prep-strip">
            <div class="prep-strip-left">
              <strong style="font-size: 13.5px; color: var(--ink-primary)">可选准备项</strong>
              <span class="subtle" style="font-size: 12.5px">不配也能直接开跑，系统会自动从公司档案库检索匹配</span>
            </div>
            <div class="prep-strip-actions">
              <button
                type="button"
                class="prep-toggle-btn"
                :class="{ active: showSupplements }"
                @click="showSupplements = !showSupplements"
              >
                <Icon name="upload" :size="13" />
                <span>私有补充资料</span>
                <span class="badge" :class="supplementInputs.length > 0 ? 'badge-info' : 'badge-muted'" style="font-size: 11px">
                  {{ supplementInputs.length > 0 ? `${includedSupplementIds.length}/${supplementInputs.length} 份` : '可选' }}
                </span>
                <span class="prep-caret">{{ showSupplements ? '▴' : '▾' }}</span>
              </button>

              <button
                type="button"
                class="prep-toggle-btn"
                :class="{ active: showPreRunConfirmation }"
                @click="showPreRunConfirmation = !showPreRunConfirmation"
              >
                <Icon name="check" :size="13" />
                <span>预选人选与业绩</span>
                <span
                  class="badge"
                  :class="preRunSummary?.highWarnCount ? 'badge-danger' : preRunConfiguredCount > 0 ? 'badge-info' : 'badge-muted'"
                  style="font-size: 11px"
                >
                  {{
                    preRunSummary?.highWarnCount
                      ? `${preRunSummary.highWarnCount} 高危`
                      : preRunConfiguredCount > 0
                        ? `${preRunSummary?.personnelCount ?? 0}人 · ${preRunSummary?.performanceCount ?? 0}业绩`
                        : '可选'
                  }}
                </span>
                <span class="prep-caret">{{ showPreRunConfirmation ? '▴' : '▾' }}</span>
              </button>
            </div>
          </div>

          <!-- Collapsible Private Supplements (kept in DOM via v-show for browser automation) -->
          <div v-show="showSupplements" class="prep-drawer-section">
            <div class="prep-drawer-head">
              <span style="font-weight: 600; font-size: 13px">本项目私有补充资料</span>
              <span class="badge badge-muted">仅本项目隔离 · 不进入公司公共库</span>
            </div>
            <div
              class="dropzone dropzone-compact"
              :class="{ dragging: draggingPurpose === 'supplement' }"
              @dragover.prevent="draggingPurpose = 'supplement'"
              @dragleave.prevent="draggingPurpose = null"
              @drop.prevent="onDrop($event, 'supplement')"
              @click="($refs.suppInput as HTMLInputElement)?.click()"
            >
              <input
                ref="suppInput"
                type="file"
                name="supplement-files"
                accept=".pdf,.docx,.xlsx,.png,.jpg,.jpeg"
                multiple
                :disabled="inputActionsDisabled"
                style="display: none"
                @change="onFileChange($event, 'supplement')"
              />
              <Icon name="upload" :size="17" />
              <div style="font-weight: 600; margin-top: 3px; font-size: 13px">
                {{ uploadingPurpose === 'supplement' ? '正在校验上传…' : '上传项目人选凭证或补充材料（请勿上传已填单价的我方报价表）' }}
              </div>
              <div class="subtle" style="font-size: 11.5px; margin-top: 2px">
                严格随本项目隔离，不进入公司公共库；本次投标分项单价请保持线下填报
              </div>
            </div>

            <div v-if="supplementInputs.length" class="stack-sm">
              <div
                v-for="item in supplementInputs"
                :key="item.input_id"
                class="file-row"
                :class="{ selected: selectedSupplementIds.includes(item.input_id) }"
              >
                <Checkbox
                  name="selected-supplements"
                  :checked="selectedSupplementIds.includes(item.input_id)"
                  :disabled="inputActionsDisabled"
                  @update:checked="(v) => toggleSupplement(item.input_id, Boolean(v))"
                />
                <div class="file-row-info" style="cursor: pointer" @click="!inputActionsDisabled && toggleSupplement(item.input_id, !selectedSupplementIds.includes(item.input_id))">
                  <div class="file-row-name">{{ item.filename }}</div>
                  <div class="file-row-meta mono">
                    {{ item.format.toUpperCase() }} · {{ formatBytes(item.size_bytes) }}<template v-if="isSuperadmin"> · SHA {{ shortHash(item.sha256, 8) }}</template>
                  </div>
                </div>
                <button
                  type="button"
                  class="btn btn-ghost btn-sm"
                  title="移除未使用的补充资料"
                  :disabled="inputActionsDisabled"
                  @click.prevent="handleDeleteInput(item)"
                >
                  <Icon name="trash" :size="14" />
                </button>
              </div>
            </div>
            <div v-else class="subtle" style="font-size: 12px">暂无项目私有补充资料（可直接跳过，后续缺项将进入待补清单）。</div>
          </div>

          <!-- Collapsible Pre-Run Confirmation Checklist -->
          <div v-show="showPreRunConfirmation" class="prep-drawer-section prep-drawer-flush">
            <ProjectConfirmationPanel
              :project-id="projectId"
              :project-name="project.name"
              mode="pre_run"
              :can-edit="isOwner"
              :default-expanded="true"
              :embedded="true"
              @summary-change="(s) => { preRunSummary = s; }"
            />
          </div>
        </div>

        <!-- Company Archive Readiness Banner (prevents silent 0-active / pending-review trap) -->
        <div
          v-if="archiveNotice"
          class="archive-readiness-strip"
          :class="archiveNotice.tone === 'warning' ? 'is-warning' : 'is-info'"
          data-testid="archive-readiness-banner"
        >
          <div class="archive-readiness-body">
            <Icon name="alert" :size="15" />
            <div>
              <div class="archive-readiness-title">{{ archiveNotice.title }}</div>
              <div class="archive-readiness-detail">{{ archiveNotice.detail }}</div>
            </div>
          </div>
          <RouterLink to="/company" class="btn btn-secondary btn-sm">
            前往公司档案中心 →
          </RouterLink>
        </div>

        <!-- Step 2: Start Generation Action Bar (one-click zero-friction default) -->
        <div class="card launch-card">
          <div class="card-body stack-sm">
            <div class="launch-row">
              <div class="stack-xs" style="flex: 1; min-width: 260px">
                <div style="font-weight: 600; font-size: 15px">2. 开始制作标书</div>
                <div class="subtle" style="font-size: 13px" data-testid="launch-summary-subtitle">
                  <template v-if="selectedWriteScope === 'business_plus_tech_l1'">
                    自动匹配公司资料，输出商务响应、技术标 L1 骨架与偏离表及《待办与风险清单》（后台自动运行，关闭页面不受影响）。
                  </template>
                  <template v-else>
                    自动匹配公司资料，输出商务半成品与《待办与风险清单》；技术标部分仅留框架占位，需人工补充。
                  </template>
                </div>
                <div
                  v-if="typeof route.query.fromUnpack === 'string' && route.query.fromUnpack.trim()"
                  class="launch-inline-tag"
                  data-testid="linked-unpack-banner"
                >
                  <Icon name="file" :size="13" />
                  <span>已自动关联前置「招标速拆」蓝图（具体金额与条款仍回查招标原件核实）</span>
                </div>
                <div class="launch-meta-row">
                  <span v-if="supplementInputs.length" class="subtle" style="font-size: 12px" aria-live="polite">
                    含 {{ includedSupplementIds.length }} 份私有补充资料 ·
                  </span>
                  <button
                    type="button"
                    class="inline-link-btn"
                    data-testid="toggle-advanced-options"
                    @click="showAdvancedOptions = !showAdvancedOptions"
                  >
                    高级选项<template v-if="advancedOverrideCount">（已开启 {{ advancedOverrideCount }} 项）</template>
                    {{ showAdvancedOptions ? ' ▴' : ' ▾' }}
                  </button>
                </div>
              </div>
              <button
                type="button"
                class="btn btn-primary btn-lg"
                data-testid="start-run-btn"
                :disabled="!canStartRun"
                @click="handleStartRun"
              >
                <span v-if="startingRun" class="spinner" />
                <Icon v-else name="play" :size="16" />
                <span>{{ startingRun ? '正在启动…' : '开始制作标书' }}</span>
              </button>
            </div>

            <div v-show="showAdvancedOptions" class="advanced-options-drawer" data-testid="run-write-scope">
              <Checkbox
                :checked="selectedWriteScope === 'business_plus_tech_l1'"
                :disabled="inputActionsDisabled"
                data-testid="run-write-scope-business-plus-tech-l1"
                @update:checked="(v) => { selectedWriteScope = v ? 'business_plus_tech_l1' : 'business_only'; }"
              >
                <span style="font-size: 12.5px">
                  同步生成技术标 L1 骨架与点对点偏离表（默认仅生成商务半成品，技术部分留占位）
                </span>
              </Checkbox>
              <Checkbox
                v-model:checked="allowProtectedPricingDetail"
                :disabled="inputActionsDisabled"
                data-testid="run-allow-protected-pricing"
              >
                <span style="font-size: 12.5px">
                  允许本次写标解密查看合同分项单价明细（默认关闭；未开启时仍支持内网零外发门槛核验，开启后按次审计留痕）
                </span>
              </Checkbox>
            </div>
          </div>
        </div>

        <!-- Subtle Shortcut to Existing Versions / Final Audit when project already has runs -->
        <div v-if="latestRun" class="workspace-handoff-nudge">
          <div>
            <strong>该项目已有 {{ sortedRuns.length }} 版制作记录</strong>
            <span style="margin-left: 8px">
              最新：第 {{ sortedRuns.length }} 版 · {{ runStatusLabel(latestRun.status) }}（{{ formatTime(latestRun.created_at) }}）
            </span>
          </div>
          <div style="display: flex; align-items: center; gap: 8px; flex-wrap: wrap">
            <RouterLink :to="`/projects/${projectId}/runs/${latestRun.run_id}`" class="btn btn-secondary btn-sm">
              进入最新版本 →
            </RouterLink>
            <button type="button" class="btn btn-ghost btn-sm" @click="selectProjectTab('runs')">
              查看全部历史版本
            </button>
            <RouterLink
              :to="latestRun.status === 'succeeded'
                ? { path: '/audit', query: { fromProject: projectId, fromRun: latestRun.run_id } }
                : '/audit'"
              class="btn btn-ghost btn-sm"
              :title="latestRun.status === 'succeeded' ? '一键带入本版标书与招标文件' : undefined"
            >
              前往成品审标 →
            </RouterLink>
          </div>
        </div>
      </div>

      <!-- Tab 2: Immutable Version History -->
      <div v-show="activeProjectTab === 'runs'" class="card" role="tabpanel">
        <div class="card-header">
          <h2 class="card-title">历史版本（共 {{ sortedRuns.length }} 版 · 永久保留）</h2>
          <span class="subtle" style="font-size: 12px">每次重新制作都会单独保存，不会覆盖旧版 Word 文件</span>
        </div>

        <div v-if="!sortedRuns.length" class="empty-state">
          <div style="margin-bottom: 12px">该项目尚未制作过标书。上传招标文件后即可创建第 1 版。</div>
          <button v-if="isOwner" type="button" class="btn btn-primary btn-sm" @click="selectProjectTab('create')">
            前往「标书制作」上传招标文件
          </button>
        </div>

        <div v-else class="table-wrap">
          <table class="table">
            <thead>
              <tr>
                <th>版本</th>
                <th>来源</th>
                <th>状态</th>
                <th>当前阶段</th>
                <th>用时</th>
                <th>创建时间</th>
                <th style="text-align: right">操作</th>
              </tr>
            </thead>
            <tbody>
              <tr
                v-for="(r, idx) in sortedRuns"
                :key="r.run_id"
                class="clickable"
                @click="router.push(`/projects/${projectId}/runs/${r.run_id}`)"
              >
                <td>
                  <div style="font-weight: 600">
                    第 {{ sortedRuns.length - idx }} 版
                    <span v-if="isSuperadmin" class="mono subtle" style="font-weight: 400; font-size: 12px">
                      · {{ shortHash(r.run_id, 10) }}
                    </span>
                  </div>
                  <div v-if="r.pipeline === 'semi_finished_agent'" class="subtle">
                    <span
                      v-if="r.write_scope === 'business_plus_tech_l1'"
                      class="badge badge-info"
                      style="font-size: 11px; padding: 0 6px"
                    >商务 + 技术标 L1</span>
                    <template v-else>投标文件初稿</template>
                  </div>
                </td>
                <td>
                  <span v-if="r.parent_run_id" class="badge badge-info">
                    基于历史版本续作{{ isSuperadmin ? `（${shortHash(r.parent_run_id, 8)} · ${r.fork_from_node}）` : '' }}
                  </span>
                  <span v-else class="subtle">新建制作</span>
                </td>
                <td>
                  <span class="badge" :class="`badge-${runStatusTone(r.status)}`">
                    {{ runStatusLabel(r.status) }}
                  </span>
                  <div v-if="r.error_code" class="mono" style="font-size: 11px; color: var(--danger); margin-top: 2px">
                    {{ r.error_code }}
                  </div>
                </td>
                <td class="mono">{{ r.pipeline === 'semi_finished_agent' ? (r.status === 'succeeded' ? '已完成' : runStatusLabel(r.status)) : (r.current_node || '已完成') }}</td>
                <td class="mono">{{ formatSeconds(r.execution_seconds) }}</td>
                <td class="mono">{{ formatTime(r.created_at) }}</td>
                <td style="text-align: right; white-space: nowrap" @click.stop>
                  <div style="display: inline-flex; gap: 6px">
                    <RouterLink
                      :to="`/projects/${projectId}/runs/${r.run_id}`"
                      class="btn btn-secondary btn-sm"
                    >
                      进度与结果
                    </RouterLink>
                    <RouterLink
                      v-if="isSuperadmin"
                      :to="`/debug/${projectId}/${r.run_id}`"
                      class="btn btn-ghost btn-sm"
                    >
                      <Icon name="terminal" :size="14" />
                      <span>调试</span>
                    </RouterLink>
                  </div>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </template>

    <div v-if="showDeleteModal && project" class="modal-backdrop" @click.self="!deletingProject && (showDeleteModal = false)">
      <div class="modal-panel">
        <div class="modal-header">
          <h3 class="card-title">删除项目</h3>
          <button
            type="button"
            class="btn btn-ghost btn-sm"
            :disabled="deletingProject"
            @click="showDeleteModal = false"
          >
            <Icon name="x" :size="16" />
          </button>
        </div>
        <div class="modal-body stack-sm">
          <div style="font-weight: 600; color: var(--ink-primary)">
            确定要删除项目「{{ project.name }}」吗？
          </div>
          <div class="muted" style="font-size: 13px; line-height: 1.6">
            删除后该项目将从工作台隐藏不再展示；历史上传文件、制作记录与费用台账会在后台安全归档保留，不会影响公司公共档案库。
          </div>
        </div>
        <div class="modal-footer">
          <button
            type="button"
            class="btn btn-secondary"
            :disabled="deletingProject"
            @click="showDeleteModal = false"
          >
            取消
          </button>
          <button
            type="button"
            class="btn btn-danger"
            :disabled="deletingProject"
            @click="confirmDeleteProject"
          >
            <span v-if="deletingProject" class="spinner" />
            <span>{{ deletingProject ? '删除中…' : '确认删除' }}</span>
          </button>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.tender-roles {
  display: flex;
  flex-wrap: wrap;
  gap: 12px;
  margin-top: 6px;
}

.file-row {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 10px 12px;
  border: 1px solid var(--border-hairline);
  border-radius: var(--radius-sm);
  background: var(--bg-surface);
  cursor: pointer;
  transition: border-color 0.14s ease, background 0.14s ease;
}

.file-row:hover {
  border-color: var(--border-strong);
}

.tender-file-row {
  align-items: flex-start;
  cursor: default;
}

.file-row.selected {
  border-color: var(--brand);
  background: var(--brand-soft);
}

.file-row.excluded {
  opacity: 0.68;
  background: var(--bg-subtle);
}

.tender-head-line {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.tender-sub-line {
  display: flex;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
  margin-top: 2px;
}

.tender-inline-actions {
  display: inline-flex;
  align-items: center;
  gap: 10px;
}

.inline-link-btn {
  border: none;
  background: transparent;
  padding: 0;
  color: var(--ink-secondary);
  font-size: 12px;
  cursor: pointer;
}

.inline-link-btn:hover:not(:disabled) {
  color: var(--brand-ink);
  text-decoration: underline;
}

.inline-link-btn:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}

.launch-inline-tag {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 4px 10px;
  border-radius: 6px;
  background: var(--bg-subtle);
  border: 1px solid var(--border-hairline);
  font-size: 12px;
  color: var(--ink-secondary);
}

.launch-meta-row {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
  margin-top: 2px;
}

.advanced-options-drawer {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding-top: 10px;
  margin-top: 4px;
  border-top: 1px dashed var(--border-hairline);
}

.file-row-info {
  flex: 1;
  min-width: 0;
}

.file-row-name {
  font-weight: 600;
  font-size: 13px;
  word-break: break-all;
}

.file-row-meta {
  font-size: 11.5px;
  color: var(--ink-muted);
  margin-top: 2px;
}

.launch-card {
  border-color: var(--brand-border);
  background: linear-gradient(180deg, var(--bg-surface) 0%, var(--bg-subtle) 100%);
  box-shadow: var(--shadow-sm);
}

.launch-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 20px;
  flex-wrap: wrap;
}

.launch-summary {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px 16px;
  flex-wrap: wrap;
  font-size: 13px;
}

.launch-modes {
  min-width: 0;
  margin: 0;
  padding: 0;
  border: 0;
}

.launch-modes legend {
  margin-bottom: 6px;
}

.launch-mode-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(240px, 1fr));
  gap: 8px;
}

.launch-mode {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  padding: 10px 12px;
  border: 1px solid var(--border-hairline);
  border-radius: var(--radius-sm);
  background: var(--bg-surface);
  cursor: pointer;
}

.launch-mode.selected {
  border-color: var(--brand);
  background: var(--brand-soft);
}

.launch-mode input {
  accent-color: var(--brand);
  margin-top: 3px;
}

.launch-mode small {
  display: block;
  margin-top: 4px;
  color: var(--ink-muted);
}

.launch-backend {
  display: grid;
  grid-template-columns: max-content minmax(0, 1fr);
  align-items: center;
  gap: 10px;
  font-size: 13px;
}

.checkbox-line {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  font-size: 13px;
  color: var(--ink-primary);
  cursor: pointer;
  margin-top: 4px;
}

.checkbox-line input {
  margin-top: 3px;
}

.tender-roles {
  display: flex;
  align-items: center;
  gap: 14px;
  flex-wrap: wrap;
  margin-top: 6px;
}

.role-muted {
  color: var(--ink-muted);
  cursor: not-allowed;
}

.dropzone-compact {
  padding: 14px 16px;
}

.prep-card {
  overflow: hidden;
}

.prep-strip {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 12px 18px;
  flex-wrap: wrap;
}

.prep-strip-left {
  display: flex;
  align-items: baseline;
  gap: 10px;
  flex-wrap: wrap;
}

.prep-strip-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.prep-toggle-btn {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  padding: 6px 11px;
  border-radius: 8px;
  border: 1px solid var(--border-hairline);
  background: var(--bg-subtle);
  color: var(--ink-secondary);
  font-size: 12.5px;
  font-weight: 500;
  cursor: pointer;
  transition: border-color 0.14s ease, background 0.14s ease, color 0.14s ease;
}

.prep-toggle-btn:hover {
  border-color: var(--border-strong);
  color: var(--ink-primary);
}

.prep-toggle-btn.active {
  border-color: var(--brand-border);
  background: var(--brand-soft);
  color: var(--brand-ink);
  font-weight: 600;
}

.prep-caret {
  font-size: 11px;
  opacity: 0.7;
}

.prep-drawer-section {
  border-top: 1px solid var(--border-hairline);
  padding: 14px 18px 16px;
  background: var(--bg-subtle);
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.prep-drawer-flush {
  padding: 0;
  background: var(--bg-surface);
}

.prep-drawer-flush :deep(.pcp-card) {
  border: none;
  border-radius: 0;
  box-shadow: none;
}

.prep-drawer-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
}

.archive-readiness-strip {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
  padding: 12px 16px;
  border-radius: 12px;
  border: 1px solid var(--border-hairline);
  background: var(--bg-surface);
}

.archive-readiness-strip.is-warning {
  border-color: #f3c48f;
  background: #fff8ee;
  color: #7c4200;
}

.archive-readiness-strip.is-info {
  border-color: var(--border-hairline);
  background: var(--bg-subtle);
  color: var(--ink-secondary);
}

.archive-readiness-body {
  display: flex;
  align-items: flex-start;
  gap: 9px;
  flex: 1;
  min-width: 240px;
}

.archive-readiness-title {
  font-size: 13px;
  font-weight: 600;
  color: inherit;
}

.archive-readiness-detail {
  font-size: 12px;
  margin-top: 2px;
  opacity: 0.9;
}
</style>
