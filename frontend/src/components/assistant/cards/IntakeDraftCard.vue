<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import type { AssistantAction, AssistantCardOf, AssistantDraftGroup } from '@/api/assistantTypes';
import type { ArchiveIntakeGroupInput, MaterialCategory } from '@/api/types';
import { MATERIAL_CATEGORIES, categoryLabel } from '@/utils/format';
import type { MaterialPreview } from '@/utils/materialPreview';
import IntakeDraftPage from './IntakeDraftPage.vue';

type Editable = AssistantDraftGroup & { deactivate_material_ids: string[] };
const props = defineProps<{ card: AssistantCardOf<'intake_draft'>; disabled: boolean }>();
const emit = defineEmits<{ action: [request: AssistantAction]; preview: [target: MaterialPreview] }>();
const payload = computed(() => props.card.payload);
const groups = ref<Editable[]>([]);
const verified = ref(false);
const error = ref('');
const included = computed(() => groups.value.filter(group => group.items.some(item => item.include)).length);
const canEdit = computed(() => !props.disabled && !props.card.resolved);

watch([() => payload.value.session_id, () => payload.value.draft_revision], ([session], previous) => {
  groups.value = JSON.parse(JSON.stringify(payload.value.groups)).map((group: AssistantDraftGroup) => ({ ...group, deactivate_material_ids: group.deactivate_material_ids || [] }));
  error.value = '';
  if (!previous || previous[0] !== session) verified.value = false;
}, { immediate: true });

function targetKey(category: MaterialCategory, key: string | null): string {
  return key ? `${category}:${key}` : '';
}

function selectTarget(group: Editable, key: string) {
  const target = payload.value.existing_groups.find(item => targetKey(item.category, item.group_key) === key);
  group.target_group_key = target?.group_key ?? null;
  group.deactivate_material_ids = [];
  if (target) { group.category = target.category; group.group_title = target.group_title; }
}

function suggestions(group: Editable) {
  const original = payload.value.groups.find(item => item.draft_group_id === group.draft_group_id);
  return group.action === 'append_existing' && group.target_group_key && group.target_group_key === original?.target_group_key && group.category === original.category
    ? group.suggested_deactivate_material_ids : [];
}

function inputs(): ArchiveIntakeGroupInput[] {
  return groups.value.map(group => ({
    draft_group_id: group.draft_group_id, action: group.action, group_title: group.group_title.trim(), category: group.category,
    target_group_key: group.action === 'append_existing' ? group.target_group_key : null,
    deactivate_material_ids: group.items.some(item => item.include) ? group.deactivate_material_ids : [],
    items: group.items.map(item => ({ page_id: item.page_id, name: item.name.trim(), include: item.include, page_role: item.page_role,
      structured_facts: item.structured_facts, valid_from: item.valid_from || null, valid_through: item.valid_through || null })),
  }));
}

function save(commit = false) {
  if (!canEdit.value) return;
  const reviewed = inputs();
  if (reviewed.some(group => !group.group_title || (group.action === 'append_existing' && !group.target_group_key) || group.items.some(item => !item.name || (item.valid_from && item.valid_through && item.valid_from > item.valid_through)))) {
    error.value = '请核对套包名称、归入目标、资料名称和有效期。';
    return;
  }
  error.value = '';
  const data = { session_id: payload.value.session_id, draft_revision: payload.value.draft_revision, groups: reviewed };
  if (commit) emit('action', { action: 'commit_draft', card_id: props.card.card_id, payload: { ...data, mark_human_verified: verified.value } });
  else emit('action', { action: 'patch_draft', card_id: props.card.card_id, payload: data });
}
</script>

<template>
  <section class="assistant-card" data-testid="assistant-intake-draft-card">
    <header class="assistant-card-head"><div class="assistant-row"><h3>核对入库草案</h3><span class="badge badge-muted">{{ groups.length }} 组套包</span></div>
      <span class="badge" :class="card.resolved ? 'badge-success' : 'badge-warning'">{{ card.resolved ? '草案已处理' : '待人工核对' }}</span></header>
    <form @submit.prevent="save(true)">
      <div class="assistant-card-body">
        <article v-for="(group, index) in groups" :key="group.draft_group_id" class="assistant-draft-group" data-testid="archive-intake-group">
          <header class="assistant-draft-head"><span class="assistant-draft-index mono">{{ index + 1 }}</span><strong>{{ group.group_title }}</strong><span class="badge badge-brand">{{ categoryLabel(group.category) }}</span></header>
          <div class="assistant-draft-body">
            <div class="assistant-draft-config" :class="{ append: group.action === 'append_existing' }">
              <label class="field"><span class="field-label">入库方式</span><select v-model="group.action" class="select" :disabled="!canEdit" @change="selectTarget(group, '')"><option value="create_new">新建套包</option><option value="append_existing">归入已有套包</option></select></label>
              <label v-if="group.action === 'append_existing'" class="field"><span class="field-label">已有套包</span>
                <select class="select filled" :disabled="!canEdit" :value="targetKey(group.category, group.target_group_key)" @change="selectTarget(group, ($event.target as HTMLSelectElement).value)">
                  <option value="">请选择</option><option v-for="entry in payload.existing_groups" :key="targetKey(entry.category, entry.group_key)" :value="targetKey(entry.category, entry.group_key)">{{ entry.group_title }} · {{ categoryLabel(entry.category) }}</option>
                </select>
              </label>
              <template v-else>
                <label class="field"><span class="field-label">套包分类</span><select v-model="group.category" class="select filled" :disabled="!canEdit"><option v-for="entry in MATERIAL_CATEGORIES" :key="entry.value" :value="entry.value">{{ entry.label }}</option></select></label>
                <label class="field"><span class="field-label">套包名称</span><input v-model="group.group_title" class="input" :class="{ filled: group.group_title }" :disabled="!canEdit" maxlength="200" /></label>
              </template>
            </div>
            <div v-if="group.warnings.length || suggestions(group).length" class="assistant-draft-warning">
              <ul v-if="group.warnings.length"><li v-for="warning in group.warnings" :key="warning">{{ warning }}</li></ul>
              <div v-if="suggestions(group).length" class="stack-sm"><strong>已有旧社保证明</strong>
                <label v-for="old in suggestions(group)" :key="old.material_id" class="assistant-row"><input v-model="group.deactivate_material_ids" type="checkbox" :value="old.material_id" :disabled="!canEdit || !group.items.some(item => item.include)" /> 停用 {{ old.name }}</label>
              </div>
            </div>
            <IntakeDraftPage v-for="item in group.items" :key="item.page_id" :item="item" :category="group.category" :roles="payload.page_roles" :labels="payload.fact_labels" :disabled="!canEdit" @preview="emit('preview', $event)" />
          </div>
        </article>
        <div v-if="error" class="banner banner-danger" role="alert">{{ error }}</div>
      </div>
      <footer v-if="!card.resolved" class="assistant-card-foot">
        <label class="assistant-row"><input v-model="verified" type="checkbox" :disabled="!canEdit" /> 我已对照原件核验所填事实</label>
        <div class="assistant-row">
          <button type="button" class="btn btn-secondary btn-sm" :disabled="!canEdit" @click="save()">保存草稿改动</button>
          <button type="submit" class="btn btn-primary btn-sm" :disabled="!canEdit || !included">确认写入档案库</button>
        </div>
      </footer>
    </form>
  </section>
</template>
