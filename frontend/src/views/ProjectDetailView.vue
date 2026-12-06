<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import { api, ApiError, IdempotentKeyTracker } from '@/api/client';
import type {
  InputPurpose, NodeKey, ProjectInputItem, ProjectSummary, RunPipeline, RunSummary, SemiFinishedBackend,
} from '@/api/types';
import { useAuth } from '@/stores/auth';
import { useToast } from '@/stores/toast';
import {
  formatBytes,
  formatSeconds,
  formatTime,
  NODE_META,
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
const loading = ref(true);
const loadError = ref('');

// Upload states
const uploadingPurpose = ref<InputPurpose | null>(null);
const draggingPurpose = ref<InputPurpose | null>(null);
const uploadError = ref('');
const deletingInput = ref(false);
const showDeleteModal = ref(false);
const deletingProject = ref(false);

// Start run selection
const selectedTenderId = ref<string>('');
const selectedTenderAttachmentIds = ref<string[]>([]);
const selectedEmbeddedByParent = ref<Record<string, string[]>>({});
const selectedSupplementIds = ref<string[]>([]);
const selectedPipeline = ref<RunPipeline>('semi_finished_agent');
const selectedBackend = ref<SemiFinishedBackend>('deepseek');
const showModeOptions = ref(false);
const selectedModelResponseOrigin = ref('');
const pauseBeforeWriting = ref(false);
const stopAfterNode = ref<NodeKey | ''>('');
const pauseNodes: NodeKey[] = ['N0', 'N1', 'N2', 'N3', 'N4', 'N5'];
const startingRun = ref(false);
const startKeyTracker = new IdempotentKeyTracker();

const isOwner = computed(
  () => project.value !== null && project.value.owner_user_id === user.value?.user_id,
);

const tenderInputs = computed(() => inputs.value.filter((item) => item.purpose === 'tender'));
const supplementInputs = computed(() => inputs.value.filter((item) => item.purpose === 'supplement'));
function isPrimaryTenderFormat(format: string): boolean {
  return ['pdf', 'docx'].includes(format.toLowerCase());
}
const primaryTenderInputs = computed(() => tenderInputs.value.filter((item) => isPrimaryTenderFormat(item.format)));
const selectedTender = computed(() => primaryTenderInputs.value.find((item) => item.input_id === selectedTenderId.value));
const isSemiFinished = computed(() => selectedPipeline.value === 'semi_finished_agent');
const semiFinishedBackend = computed(() => isSuperadmin.value ? selectedBackend.value : 'deepseek');
const includedTenderAttachmentIds = computed(() =>
  tenderInputs.value
    .filter((item) => item.input_id !== selectedTenderId.value && selectedTenderAttachmentIds.value.includes(item.input_id))
    .map((item) => item.input_id),
);
const activeTenderSources = computed(() => tenderInputs.value.filter((item) =>
  item.input_id === selectedTenderId.value || includedTenderAttachmentIds.value.includes(item.input_id),
));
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
  () => isOwner.value && !inputActionsDisabled.value && Boolean(selectedTender.value),
);
const sortedRuns = computed(() =>
  [...runs.value].sort((a, b) => b.created_at.localeCompare(a.created_at)),
);
const hasActiveRun = computed(() =>
  project.value?.has_active_run || runs.value.some((run) => ['queued', 'running', 'retry_wait'].includes(run.status)),
);
const deleteBlockedReason = computed(() => {
  if (project.value?.has_published_release) return '已有正式出稿版本，需保留归档不可删除';
  if (hasActiveRun.value) return '有任务正在制作中，请先取消制作或等待完成后再删除';
  return '';
});
const modelResponseOrigins = computed(() => sortedRuns.value.filter(
  (run) => run.pipeline !== 'semi_finished_agent' && run.platform_budget !== null &&
    run.cursor >= 2 && ['succeeded', 'failed', 'paused_debug'].includes(run.status),
));

async function loadWorkspace() {
  loading.value = true;
  loadError.value = '';
  try {
    const proj = await api.getProject(projectId.value);
    project.value = proj;
    const owner = proj.owner_user_id === user.value?.user_id;
    const [runList, inputList] = await Promise.all([
      api.listRuns(projectId.value),
      owner ? api.listProjectInputs(projectId.value) : Promise.resolve([]),
    ]);
    runs.value = runList;
    inputs.value = inputList;
    selectedSupplementIds.value = includedSupplementIds.value;
    if (!selectedTender.value) {
      selectPrimaryTender(primaryTenderInputs.value.length === 1 ? primaryTenderInputs.value[0].input_id : '');
    }
    selectedTenderAttachmentIds.value = includedTenderAttachmentIds.value;
    if (!modelResponseOrigins.value.some((run) => run.run_id === selectedModelResponseOrigin.value)) {
      selectedModelResponseOrigin.value = '';
    }
  } catch (err) {
    loadError.value = err instanceof ApiError ? err.message : '加载项目工作区失败。';
  } finally {
    loading.value = false;
  }
}

function selectPrimaryTender(inputId: string) {
  if (inputId !== selectedTenderId.value) selectedModelResponseOrigin.value = '';
  selectedTenderId.value = inputId;
  selectedTenderAttachmentIds.value = selectedTenderAttachmentIds.value.filter((id) => id !== inputId);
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
      if (purpose === 'tender' && isPrimaryTenderFormat(saved.format) &&
          !selectedTenderId.value && primaryTenderInputs.value.length === 0) {
        selectPrimaryTender(saved.input_id);
      }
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
    if (selectedTenderId.value === item.input_id) selectedTenderId.value = '';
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
  if (!canStartRun.value) return;
  const tenderAttachments = includedTenderAttachmentIds.value;
  const embeddedFiles = includedEmbeddedFiles.value;
  const payload: Parameters<typeof api.startRun>[1] = {
    tender_input_id: selectedTenderId.value,
    ...(tenderAttachments.length ? { tender_attachment_input_ids: tenderAttachments } : {}),
    ...(embeddedFiles.length ? { tender_embedded_files: embeddedFiles } : {}),
    supplement_input_ids: includedSupplementIds.value,
    ...(isSemiFinished.value
      ? { pipeline: selectedPipeline.value, backend: semiFinishedBackend.value }
      : {
          ...(isSuperadmin.value && selectedModelResponseOrigin.value
            ? { reuse_model_responses_from_run_id: selectedModelResponseOrigin.value }
            : {}),
          pause_before_writing: pauseBeforeWriting.value,
          ...(isSuperadmin.value && stopAfterNode.value ? { stop_after_node: stopAfterNode.value } : {}),
        }),
  };
  const key = startKeyTracker.forPayload('start', { projectId: projectId.value, ...payload });
  startingRun.value = true;
  try {
    const created = await api.startRun(projectId.value, payload, key);
    startKeyTracker.reset();
    toast.success(
      '已加入标书制作队列',
      payload.pipeline === 'semi_finished_agent'
        ? '完成后可下载《投标文件》初稿与《待办与风险清单》。'
        : payload.pause_before_writing
          ? '将在规划完成后暂停并提示填写项目核对信息。'
          : payload.stop_after_node
            ? `将在 ${payload.stop_after_node} 完成后暂停，可在进度页继续运行。`
            : '后台将自动完成全部步骤并生成 Word 文件。',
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

      <!-- Owner Upload & Start Area -->
      <template v-if="isOwner">
        <div v-if="uploadError" class="banner banner-danger" role="alert">
          <Icon name="alert" :size="16" />
          <div>
            <div style="font-weight: 600">上传未通过格式安全检查</div>
            <div>{{ uploadError }}</div>
          </div>
        </div>

        <div class="grid-2">
          <!-- Tender Files -->
          <div class="card">
            <div class="card-header">
              <h2 class="card-title">1. 招标文件原件</h2>
              <span class="badge badge-brand">主件必选 · PDF / DOCX</span>
            </div>
            <div class="card-body stack-md">
              <div
                class="dropzone"
                :class="{ dragging: draggingPurpose === 'tender' }"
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
                <Icon name="upload" :size="22" />
                <div style="font-weight: 600; margin-top: 6px">
                  {{ uploadingPurpose === 'tender' ? '正在上传并检查文件…' : '点击或拖拽上传招标文件' }}
                </div>
                <div class="subtle" style="font-size: 12px; margin-top: 3px">
                  PDF / DOCX 可设为主件或招标附件。XLSX 仅作官方招标附件。请上传未加密的原件。
                </div>
              </div>

              <div v-if="tenderInputs.length" class="stack-sm">
                <div class="subtle" style="font-size: 12.5px">
                  <template v-if="!primaryTenderInputs.length">
                    请先上传 PDF 或 DOCX 主件。已上传的 XLSX 可勾选为招标附件。
                  </template>
                  <template v-else-if="tenderInputs.length === 1">
                    已自动设为本次招标主件；若招标人另发了独立的技术规范或澄清文件，可继续上传到此处勾选为附件。
                  </template>
                  <template v-else>
                    请指定 1 份作为招标主件，其余上传文件可按需勾选为额外招标附件（按列表顺序读取）。
                  </template>
                </div>
                <div
                  v-for="item in tenderInputs"
                  :key="item.input_id"
                  class="file-row tender-file-row"
                  :class="{ selected: selectedTenderId === item.input_id || selectedTenderAttachmentIds.includes(item.input_id) }"
                >
                  <div class="file-row-info">
                    <div class="file-row-name">{{ item.filename }}</div>
                    <div class="file-row-meta mono">
                      {{ item.format.toUpperCase() }} · {{ formatBytes(item.size_bytes) }}<template v-if="isSuperadmin"> · SHA {{ shortHash(item.sha256, 8) }}</template>
                    </div>
                    <div v-if="tenderInputs.length === 1 && selectedTender" class="tender-roles">
                      <span class="badge badge-brand">当前招标主件</span>
                    </div>
                    <div v-else class="tender-roles">
                      <label class="checkbox-line" :class="{ 'role-muted': !isPrimaryTenderFormat(item.format) }">
                        <input
                          type="radio"
                          name="selected-tender"
                          :aria-label="`将 ${item.filename} 设为招标主件`"
                          :value="item.input_id"
                          :checked="selectedTenderId === item.input_id"
                          :disabled="inputActionsDisabled || !isPrimaryTenderFormat(item.format)"
                          @change="selectPrimaryTender(item.input_id)"
                        />
                        <span>{{ selectedTenderId === item.input_id ? '当前主件' : isPrimaryTenderFormat(item.format) ? '设为主件' : '仅作招标附件' }}</span>
                      </label>
                      <label
                        class="checkbox-line"
                        :class="{ 'role-muted': selectedTenderId === item.input_id }"
                        :title="selectedTenderId === item.input_id ? '当前文件已设为主件，无需再勾为附件' : '勾选后作为额外招标附件与主件一并读取'"
                      >
                        <input
                          v-model="selectedTenderAttachmentIds"
                          type="checkbox"
                          name="selected-tender-attachments"
                          :aria-label="`将 ${item.filename} 加入招标附件`"
                          :value="item.input_id"
                          :disabled="inputActionsDisabled || selectedTenderId === item.input_id"
                        />
                        <span>{{ selectedTenderId === item.input_id ? '附件（主件无需再选）' : '作为额外附件读取' }}</span>
                      </label>
                    </div>
                    <TenderPageComposition
                      v-if="activeTenderPdfs.includes(item)"
                      :project-id="projectId"
                      :input-id="item.input_id"
                      :uses-tender-ocr="isSemiFinished && semiFinishedBackend === 'deepseek'"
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
              <div v-else class="subtle" style="font-size: 12.5px">尚未上传招标原件。</div>
            </div>
          </div>

          <!-- Project Supplements -->
          <div class="card">
            <div class="card-header">
              <h2 class="card-title">2. 本项目私有补充资料（可选）</h2>
              <span class="badge badge-muted">仅本项目隔离</span>
            </div>
            <div class="card-body stack-md">
              <div
                class="dropzone"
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
                <Icon name="upload" :size="22" />
                <div style="font-weight: 600; margin-top: 6px">
                  {{ uploadingPurpose === 'supplement' ? '正在校验上传…' : '上传报价 XLSX、项目人选凭证或补充材料' }}
                </div>
                <div class="subtle" style="font-size: 12px; margin-top: 3px">
                  严格随本项目隔离，绝不污染公司公共资料库或对其他成员可见
                </div>
              </div>

              <div v-if="supplementInputs.length" class="stack-sm">
                <label
                  v-for="item in supplementInputs"
                  :key="item.input_id"
                  class="file-row"
                  :class="{ selected: selectedSupplementIds.includes(item.input_id) }"
                >
                  <input
                    v-model="selectedSupplementIds"
                    type="checkbox"
                    name="selected-supplements"
                    :value="item.input_id"
                    :disabled="inputActionsDisabled"
                  />
                  <div class="file-row-info">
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
                </label>
              </div>
              <div v-else class="subtle" style="font-size: 12.5px">暂无项目私有补充资料（可直接跳过，后续缺项将进入待补清单）。</div>
            </div>
          </div>
        </div>

        <!-- Optional Pre-Run Confirmation Checklist (Dual-Entry: Picker + Assistant Drawer) -->
        <ProjectConfirmationPanel
          v-if="isSemiFinished"
          :project-id="projectId"
          :project-name="project.name"
          mode="pre_run"
          :can-edit="isOwner"
        />

        <!-- Start Generation Action Bar -->
        <div class="card launch-card">
          <div class="card-body launch-row">
            <div class="stack-sm" style="flex: 1; min-width: 260px">
              <div style="font-weight: 600; font-size: 15px">开始制作新版标书</div>
              <div class="muted" style="font-size: 13px">
                开始制作时会锁定当前文件与公司资料，后续修改档案不影响已生成的标书；后台自动制作，关闭页面不受影响。
              </div>
              <div class="launch-summary">
                <div>
                  <strong>{{ isSemiFinished ? '投标文件初稿（推荐）' : '旧版全流程模式（N0～N6）' }}</strong>
                  <div class="subtle">
                    <template v-if="isSemiFinished">
                      {{ semiFinishedBackend === 'offline' ? '本地离线校验（不调用外部模型）' : 'AI 正式生成' }} · 同步输出《投标文件》初稿和《待办与风险清单》（技术方案留待人工编写）
                    </template>
                    <template v-else>
                      早期老版本调试兼容模式（按 N0～N6 执行）
                    </template>
                  </div>
                </div>
                <button
                  type="button"
                  class="btn btn-ghost btn-sm"
                  data-testid="toggle-advanced-options"
                  :aria-expanded="showModeOptions"
                  :disabled="inputActionsDisabled"
                  @click="showModeOptions = !showModeOptions"
                >{{ isSuperadmin ? (showModeOptions ? '收起高级选项' : '运维与高级选项') : (showModeOptions ? '收起选项' : '切换制作模式') }}</button>
              </div>
              <fieldset v-if="showModeOptions" class="launch-modes" :disabled="inputActionsDisabled">
                <legend class="field-label">高级模式选择（日常制标保持默认「投标文件初稿」即可）</legend>
                <div class="grid-2">
                  <label class="launch-mode" :class="{ selected: isSemiFinished }">
                    <input v-model="selectedPipeline" type="radio" name="pipeline" value="semi_finished_agent" />
                    <span>
                      <strong>投标文件初稿（推荐）</strong>
                      <small>自动生成《投标文件》初稿与《待办与风险清单》，技术方案留待人工编写。</small>
                    </span>
                  </label>
                  <label class="launch-mode" :class="{ selected: !isSemiFinished }">
                    <input v-model="selectedPipeline" type="radio" name="pipeline" value="automatic" />
                    <span>
                      <strong>旧版 N0～N6 流水线（仅调试兼容）</strong>
                      <small>早期老版本架构，仅用于历史任务核对与节点调试，日常制标无需选用。</small>
                    </span>
                  </label>
                </div>
              </fieldset>
              <label v-if="showModeOptions && isSemiFinished && isSuperadmin" class="launch-backend">
                <span>执行方式</span>
                <select v-model="selectedBackend" class="select" :disabled="inputActionsDisabled">
                  <option value="offline">本地离线校验（不调用外部模型）</option>
                  <option value="deepseek">AI 正式生成（DeepSeek）</option>
                </select>
              </label>
              <div v-if="supplementInputs.length" class="muted" style="font-size: 13px" aria-live="polite">
                本次使用 {{ includedSupplementIds.length }} 份项目补充资料，可在上方勾选。
              </div>
              <label v-if="!isSemiFinished && isSuperadmin && modelResponseOrigins.length" class="checkbox-line">
                <span>复用同一招标主件的模型响应</span>
                <select
                  v-model="selectedModelResponseOrigin"
                  class="select"
                  data-testid="model-response-origin"
                  :disabled="inputActionsDisabled || !selectedTenderId"
                >
                  <option value="">不指定历史版本</option>
                  <option v-for="run in modelResponseOrigins" :key="run.run_id" :value="run.run_id">
                    {{ formatTime(run.created_at) }} · {{ runStatusLabel(run.status) }} · {{ shortHash(run.run_id, 8) }}
                  </option>
                </select>
              </label>
              <label v-if="!isSemiFinished" class="checkbox-line">
                <input v-model="pauseBeforeWriting" type="checkbox" :disabled="inputActionsDisabled || !!stopAfterNode" />
                <span>
                  <strong>写标前核对项目信息</strong>（可选：在 N3 规划完成后暂停，补充拟派负责人/签署身份/社保凭证后再生成正文）
                </span>
              </label>
              <label v-if="!isSemiFinished && isSuperadmin" class="checkbox-line">
                <span>指定节点完成后暂停</span>
                <select
                  v-model="stopAfterNode"
                  class="select"
                  data-testid="stop-after-node"
                  :disabled="inputActionsDisabled || pauseBeforeWriting"
                >
                  <option value="">默认执行全链</option>
                  <option v-for="node in pauseNodes" :key="node" :value="node">{{ NODE_META[node].label }}</option>
                </select>
              </label>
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
        </div>
      </template>

      <!-- Immutable Version History -->
      <div class="card">
        <div class="card-header">
          <h2 class="card-title">历史版本（共 {{ sortedRuns.length }} 版 · 永久保留）</h2>
          <span class="subtle" style="font-size: 12px">每次重新制作都会单独保存，不会覆盖旧版 Word 文件</span>
        </div>

        <div v-if="!sortedRuns.length" class="empty-state">
          该项目尚未制作过标书。上传招标文件后点击上方“开始制作标书”即可创建第 1 版。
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
                  <div v-if="r.pipeline === 'semi_finished_agent'" class="subtle">投标文件初稿</div>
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
}

.file-row.selected {
  border-color: var(--brand);
  background: var(--brand-soft);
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
</style>
