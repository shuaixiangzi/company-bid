<script setup lang="ts">
import { ref } from 'vue';
import type { ArchiveEntitySummary } from '@/api/types';
import Icon from '@/components/Icon.vue';
import ArchivePdfPageTaggerPane from '@/components/ArchivePdfPageTaggerPane.vue';

defineProps<{
  entityId: string | null;
  entityTitle: string;
}>();

const emit = defineEmits<{
  close: [];
  saved: [entity: ArchiveEntitySummary | null];
}>();

const paneRef = ref<InstanceType<typeof ArchivePdfPageTaggerPane> | null>(null);
</script>

<template>
  <Teleport to="body">
    <div
      v-if="entityId"
      class="modal-backdrop"
      style="z-index: 1120"
      @click.self="!paneRef?.saving && emit('close')"
      @keydown.esc.stop="!paneRef?.saving && emit('close')"
    >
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
          <button type="button" class="btn btn-ghost btn-sm" :disabled="paneRef?.saving" @click="emit('close')">
            <Icon name="x" :size="16" />
          </button>
        </header>

        <ArchivePdfPageTaggerPane
          ref="paneRef"
          :entity-id="entityId"
          :entity-title="entityTitle"
          show-close
          @close="emit('close')"
          @saved="emit('saved', $event)"
        />
      </section>
    </div>
  </Teleport>
</template>
