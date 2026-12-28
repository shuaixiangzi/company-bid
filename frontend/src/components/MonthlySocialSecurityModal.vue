<script setup lang="ts">
import { ref, watch } from 'vue';
import { Checkbox, Input } from 'ant-design-vue';
import { api, ApiError } from '@/api/client';
import Icon from '@/components/Icon.vue';
import { useToast } from '@/stores/toast';

const props = defineProps<{
  target: { group_key: string; person_name: string; group_title: string } | null;
}>();

const emit = defineEmits<{
  close: [];
  updated: [];
}>();

function formatYm(dateObj: Date): string {
  const y = dateObj.getFullYear();
  const m = String(dateObj.getMonth() + 1).padStart(2, '0');
  return `${y}-${m}`;
}

function shiftMonths(year: number, monthIndex0: number, delta: number): Date {
  return new Date(year, monthIndex0 + delta, 1);
}

function buildDynamicPresets(now = new Date()): { defaultPeriod: string; presets: Array<{ label: string; value: string }> } {
  const y = now.getFullYear();
  const m = now.getMonth();
  const cur = formatYm(shiftMonths(y, m, 0));
  const prev1 = formatYm(shiftMonths(y, m, -1));
  const m3Start = formatYm(shiftMonths(y, m, -2));
  const m6Start = formatYm(shiftMonths(y, m, -5));
  const prev6Start = formatYm(shiftMonths(y, m, -6));
  const defaultPeriod = `${m6Start}至${cur}`;
  return {
    defaultPeriod,
    presets: [
      { label: `近6个月（${m6Start}至${cur}）`, value: `${m6Start}至${cur}` },
      { label: `截至上月6个月（${prev6Start}至${prev1}）`, value: `${prev6Start}至${prev1}` },
      { label: `近3个月（${m3Start}至${cur}）`, value: `${m3Start}至${cur}` },
      { label: `仅本月（${cur}）`, value: cur },
      { label: `仅上月（${prev1}）`, value: prev1 },
    ],
  };
}

const toast = useToast();
const selectedFile = ref<File | null>(null);
const fileInputRef = ref<HTMLInputElement | null>(null);
const draggingFile = ref(false);
const dynamicPresets = ref(buildDynamicPresets());
const period = ref(dynamicPresets.value.defaultPeriod);
const deactivatePrevious = ref(true);
const sourceNote = ref('');
const saving = ref(false);
const errorText = ref('');

watch(() => props.target, () => {
  dynamicPresets.value = buildDynamicPresets();
  period.value = dynamicPresets.value.defaultPeriod;
  selectedFile.value = null;
  errorText.value = '';
  sourceNote.value = '';
  deactivatePrevious.value = true;
});

function onFileChange(event: Event) {
  const input = event.target as HTMLInputElement;
  selectedFile.value = input.files?.[0] || null;
  errorText.value = '';
  input.value = '';
}

function onFileDrop(event: DragEvent) {
  draggingFile.value = false;
  const f = event.dataTransfer?.files?.[0] || null;
  if (f) {
    selectedFile.value = f;
    errorText.value = '';
  }
}

async function handleSubmit() {
  if (!props.target || saving.value) return;
  if (!selectedFile.value) {
    errorText.value = '请先选择最新社保证明原件（PDF / PNG / JPG）。';
    return;
  }
  const p = period.value.trim();
  if (!p) {
    errorText.value = '请填写社保覆盖时段，例如 2026-07至2026-12。';
    return;
  }
  saving.value = true;
  errorText.value = '';
  try {
    const res = await api.uploadPersonnelSocialSecurity(props.target.group_key, selectedFile.value, {
      social_security_period: p,
      deactivate_previous: deactivatePrevious.value,
      ...(sourceNote.value.trim() ? { source_note: sourceNote.value.trim() } : {}),
    });
    toast.success(
      `已更新「${props.target.person_name}」社保证明`,
      res.deactivated_count > 0
        ? `覆盖 ${res.normalized_period}，并自动归档停用 ${res.deactivated_count} 件旧社保页`
        : `覆盖 ${res.normalized_period}，历史社保页继续保留`,
    );
    emit('updated');
    emit('close');
  } catch (err) {
    errorText.value = err instanceof ApiError ? err.message : '更新月度社保失败，请检查时段格式（如 2026-07至2026-12）。';
  } finally {
    saving.value = false;
  }
}
</script>

<template>
  <Teleport to="body">
    <div v-if="target" class="modal-backdrop" @click.self="!saving && emit('close')" @keydown.esc.stop="!saving && emit('close')">
      <section class="modal-panel" style="max-width: 540px" role="dialog" aria-modal="true" aria-label="更新月度社保证明" data-testid="monthly-ss-modal">
        <header class="modal-header">
          <div>
            <h3 class="card-title">更新月度社保 · {{ target.person_name }}</h3>
            <div class="subtle" style="font-size: 12px; margin-top: 2px">
              一步完成“上传最新社保原件 + 登记连续时段 + 可选归档停用旧社保页”
            </div>
          </div>
          <button type="button" class="btn btn-ghost btn-sm" :disabled="saving" @click="emit('close')">
            <Icon name="x" :size="16" />
          </button>
        </header>

        <div class="modal-body stack-md">
          <div v-if="errorText" class="banner banner-danger" role="alert">{{ errorText }}</div>

          <div class="field">
            <label class="field-label">上传最新社保证明原件（PDF / PNG / JPG）*</label>
            <input
              ref="fileInputRef"
              type="file"
              accept=".pdf,.png,.jpg,.jpeg"
              style="display: none"
              @change="onFileChange"
            />
            <div
              class="file-picker-trigger"
              :class="{ dragging: draggingFile }"
              role="button"
              tabindex="0"
              @click="fileInputRef?.click()"
              @keydown.enter.prevent="fileInputRef?.click()"
              @dragover.prevent="draggingFile = true"
              @dragleave.prevent="draggingFile = false"
              @drop.prevent="onFileDrop"
            >
              <div style="display: flex; align-items: center; gap: 8px; min-width: 0">
                <Icon name="upload" :size="15" />
                <span v-if="selectedFile" class="file-picker-name">{{ selectedFile.name }}</span>
                <span v-else>点击或拖拽上传最新社保证明（PDF / PNG / JPG）</span>
              </div>
              <span class="subtle" style="font-size: 12px; flex-shrink: 0">{{ selectedFile ? '更换文件' : '选择文件' }}</span>
            </div>
          </div>

          <div class="field">
            <label class="field-label" for="ss-period-input">社保覆盖时段 *</label>
            <Input
              id="ss-period-input"
              v-model:value="period"
              class="mono"
              placeholder="例如：2026-07至2026-12 或 2026-11"
            />
            <div style="display: flex; gap: 6px; flex-wrap: wrap; margin-top: 6px">
              <button
                v-for="preset in dynamicPresets.presets"
                :key="preset.value"
                type="button"
                class="btn btn-ghost btn-sm"
                @click="period = preset.value"
              >
                {{ preset.label }}
              </button>
            </div>
          </div>

          <Checkbox v-model:checked="deactivatePrevious">
            同时停用该人员旧的社保证明页（推荐，历史不可变版本仍可追溯；若需保留多段拼接连续社保可取消勾选）
          </Checkbox>

          <div class="field">
            <label class="field-label" for="ss-note-input">备注（选填）</label>
            <Input id="ss-note-input" v-model:value="sourceNote" placeholder="例如：人社官网下载最新参保证明" />
          </div>
        </div>

        <footer class="modal-footer">
          <button type="button" class="btn btn-secondary" :disabled="saving" @click="emit('close')">取消</button>
          <button type="button" class="btn btn-primary" :disabled="saving" @click="handleSubmit">
            <span v-if="saving" class="spinner" />
            <span>{{ saving ? '正在上传…' : '上传并更新社保' }}</span>
          </button>
        </footer>
      </section>
    </div>
  </Teleport>
</template>
