<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import { Alert, Button, Card, Checkbox, Select, SelectOption, Space, Tag } from 'ant-design-vue';
import type { AssistantAction, AssistantCardOf, AssistantDraftGroup } from '@/api/assistantTypes';
import type { ArchiveIntakeGroupInput, MaterialCategory } from '@/api/types';
import { MATERIAL_CATEGORIES, categoryLabel } from '@/utils/format';
import type { MaterialPreview } from '@/utils/materialPreview';
import IntakeDraftPage from './IntakeDraftPage.vue';

const GROUP_BATCH = 12;
type Editable = AssistantDraftGroup & { deactivate_material_ids: string[] };
const props = defineProps<{ card: AssistantCardOf<'intake_draft'>; disabled: boolean }>();
const emit = defineEmits<{ action: [request: AssistantAction]; preview: [target: MaterialPreview] }>();

const payload = computed(() => props.card.payload);

function toggleDeactivate(group: Editable, materialId: string, checked: boolean) {
  const next = new Set(group.deactivate_material_ids);
  if (checked) next.add(materialId);
  else next.delete(materialId);
  group.deactivate_material_ids = [...next];
}
const groups = ref<Editable[]>([]);
const verified = ref(false);
const error = ref('');
const detailsExpanded = ref(!props.card.resolved);
const visibleGroupCount = ref(GROUP_BATCH);
const totalPagesCount = computed(() => groups.value.reduce((sum, g) => sum + g.items.length, 0));
const existingGroupOptions = computed(() =>
  payload.value.existing_groups.map((entry) => ({
    value: targetKey(entry.category, entry.group_key),
    label: `${entry.group_title} · ${categoryLabel(entry.category)}`,
  })),
);
const visibleGroups = computed(() => groups.value.slice(0, visibleGroupCount.value));
const remainingGroups = computed(() => Math.max(0, groups.value.length - visibleGroupCount.value));

watch(
  () => props.card.resolved,
  (resolved) => {
    if (resolved) detailsExpanded.value = false;
  },
);
const included = computed(() => groups.value.filter((group) => group.items.some((item) => item.include)).length);
const unclassifiedCount = computed(
  () => groups.value.filter((group) => group.items.some((item) => item.include) && group.category === 'other').length,
);
const mergeableCreateCount = computed(
  () => groups.value.filter((group) => group.items.some((item) => item.include) && group.action === 'create_new').length,
);
const canEdit = computed(() => !props.disabled && !props.card.resolved);

function unifyIntoFirstPack() {
  if (!canEdit.value) return;
  const targets = groups.value.filter((group) => group.items.some((item) => item.include) && group.action === 'create_new');
  if (targets.length < 2) return;
  const first = targets[0];
  for (const group of targets.slice(1)) {
    group.category = first.category;
    group.group_title = first.group_title;
  }
}

watch(
  [() => payload.value.session_id, () => payload.value.draft_revision],
  ([session], previous) => {
    groups.value = JSON.parse(JSON.stringify(payload.value.groups)).map((group: AssistantDraftGroup) => ({
      ...group,
      deactivate_material_ids: group.deactivate_material_ids || [],
    }));
    error.value = '';
    if (!previous || previous[0] !== session) {
      verified.value = false;
      visibleGroupCount.value = GROUP_BATCH;
      detailsExpanded.value = !props.card.resolved;
    }
  },
  { immediate: true },
);

function targetKey(category: MaterialCategory, key: string | null): string {
  return key ? `${category}:${key}` : '';
}

function selectTarget(group: Editable, key: string) {
  const target = payload.value.existing_groups.find((item) => targetKey(item.category, item.group_key) === key);
  group.target_group_key = target?.group_key ?? null;
  group.deactivate_material_ids = [];
  if (target) {
    group.category = target.category;
    group.group_title = target.group_title;
  }
}

function suggestions(group: Editable) {
  const original = payload.value.groups.find((item) => item.draft_group_id === group.draft_group_id);
  return group.action === 'append_existing' &&
    group.target_group_key &&
    group.target_group_key === original?.target_group_key &&
    group.category === original.category
    ? group.suggested_deactivate_material_ids
    : [];
}

function inputs(): ArchiveIntakeGroupInput[] {
  return groups.value.map((group) => ({
    draft_group_id: group.draft_group_id,
    action: group.action,
    group_title: group.group_title.trim(),
    category: group.category,
    target_group_key: group.action === 'append_existing' ? group.target_group_key : null,
    deactivate_material_ids: group.items.some((item) => item.include) ? group.deactivate_material_ids : [],
    items: group.items.map((item) => ({
      page_id: item.page_id,
      name: item.name.trim(),
      include: item.include,
      page_role: item.page_role,
      structured_facts: item.structured_facts,
      valid_from: item.valid_from || null,
      valid_through: item.valid_through || null,
    })),
  }));
}

function save(commit = false) {
  if (!canEdit.value) return;
  const reviewed = inputs();
  if (
    reviewed.some(
      (group) =>
        !group.group_title ||
        (group.action === 'append_existing' && !group.target_group_key) ||
        group.items.some(
          (item) => !item.name || (item.valid_from && item.valid_through && item.valid_from > item.valid_through),
        ),
    )
  ) {
    error.value = '请核对成套资料名称、归入目标、资料名称和有效期。';
    return;
  }
  error.value = '';
  const data = { session_id: payload.value.session_id, draft_revision: payload.value.draft_revision, groups: reviewed };
  if (commit) {
    emit('action', {
      action: 'commit_draft',
      card_id: props.card.card_id,
      payload: { ...data, mark_human_verified: verified.value },
    });
  } else {
    emit('action', { action: 'patch_draft', card_id: props.card.card_id, payload: data });
  }
}
</script>

<template>
  <section class="assistant-card-shell" data-testid="assistant-intake-draft-card">
    <form @submit.prevent="save(true)">
      <Card size="small" class="assistant-ax-card">
        <template #title>
          <Space :size="8" align="center" wrap>
            <span class="assistant-card-heading">核对入库草案</span>
            <Tag :bordered="false">{{ groups.length }} 套资料</Tag>
          </Space>
        </template>
        <template #extra>
          <Tag :color="card.resolved ? 'success' : 'warning'">
            {{ card.resolved ? '草案已处理' : '待人工核对' }}
          </Tag>
        </template>

        <div v-if="card.resolved && !detailsExpanded" class="assistant-card-body-inner">
          <Space align="center" wrap>
            <span class="field-hint">本次草案共 {{ groups.length }} 套资料、{{ totalPagesCount }} 页。</span>
            <Button size="small" @click="detailsExpanded = true">展开查看明细</Button>
          </Space>
        </div>

        <div v-else class="assistant-card-body-inner">
          <div v-if="card.resolved" style="display: flex; justify-content: flex-end">
            <Button size="small" type="text" @click="detailsExpanded = false">收起草案明细</Button>
          </div>
          <article
            v-for="(group, index) in visibleGroups"
            :key="group.draft_group_id"
            class="assistant-draft-group"
            data-testid="archive-intake-group"
          >
            <header class="assistant-draft-head">
              <span class="assistant-draft-index mono">{{ index + 1 }}</span>
              <strong>{{ group.group_title }}</strong>
              <Tag color="volcano" :bordered="false">{{ categoryLabel(group.category) }}</Tag>
            </header>
            <div class="assistant-draft-body">
              <div class="assistant-draft-config" :class="{ append: group.action === 'append_existing' }">
                <div class="field">
                  <span class="field-label">入库方式</span>
                  <Select
                    v-model:value="group.action"
                    size="small"
                    style="width: 100%"
                    :disabled="!canEdit"
                    @change="selectTarget(group, '')"
                  >
                    <SelectOption value="create_new">新建成套资料</SelectOption>
                    <SelectOption value="append_existing">并入已有成套资料</SelectOption>
                  </Select>
                </div>

                <div v-if="group.action === 'append_existing'" class="field">
                  <span class="field-label">已有成套资料</span>
                  <Select
                    size="small"
                    show-search
                    option-filter-prop="label"
                    placeholder="请选择或输入名称搜索"
                    :disabled="!canEdit"
                    :value="targetKey(group.category, group.target_group_key) || undefined"
                    :options="existingGroupOptions"
                    style="width: 100%"
                    @change="(val) => selectTarget(group, typeof val === 'string' ? val : '')"
                  />
                </div>

                <template v-else>
                  <div class="field">
                    <span class="field-label">资料分类</span>
                    <Select v-model:value="group.category" size="small" style="width: 100%" :disabled="!canEdit">
                      <SelectOption v-for="entry in MATERIAL_CATEGORIES" :key="entry.value" :value="entry.value">
                        {{ entry.label }}
                      </SelectOption>
                    </Select>
                  </div>
                  <label class="field">
                    <span class="field-label">成套资料名称</span>
                    <input
                      v-model="group.group_title"
                      class="ax-input"
                      :class="{ filled: group.group_title }"
                      :disabled="!canEdit"
                      maxlength="200"
                    />
                  </label>
                </template>
              </div>

              <Alert
                v-if="group.warnings.length || suggestions(group).length"
                type="warning"
                show-icon
                class="assistant-draft-alert"
              >
                <template #message>
                  <ul v-if="group.warnings.length" class="assistant-draft-warn-list">
                    <li v-for="warning in group.warnings" :key="warning">{{ warning }}</li>
                  </ul>
                  <div v-if="suggestions(group).length" class="stack-sm">
                    <strong>已有旧社保证明</strong>
                    <Checkbox
                      v-for="old in suggestions(group)"
                      :key="old.material_id"
                      :checked="group.deactivate_material_ids.includes(old.material_id)"
                      :disabled="!canEdit || !group.items.some((item) => item.include)"
                      @update:checked="(v) => toggleDeactivate(group, old.material_id, Boolean(v))"
                    >
                      停用 {{ old.name }}
                    </Checkbox>
                  </div>
                </template>
              </Alert>

              <IntakeDraftPage
                v-for="item in group.items"
                :key="item.page_id"
                :item="item"
                :category="group.category"
                :roles="payload.page_roles"
                :labels="payload.fact_labels"
                :disabled="!canEdit"
                @preview="emit('preview', $event)"
              />
            </div>
          </article>

          <div v-if="remainingGroups > 0" style="display: flex; gap: 8px; justify-content: center">
            <Button size="small" @click="visibleGroupCount += GROUP_BATCH">
              再展开 {{ Math.min(GROUP_BATCH, remainingGroups) }} 套资料（剩余 {{ remainingGroups }} 套）
            </Button>
            <Button size="small" type="text" @click="visibleGroupCount = groups.length">
              展开全部 {{ groups.length }} 套
            </Button>
          </div>

          <Alert
            v-if="canEdit && unclassifiedCount > 0"
            type="warning"
            show-icon
            :message="`注意：仍有 ${unclassifiedCount} 套资料分类为「其他资料」，直接写入会归入档案中心的「其他」标签页；如需出现在人员/业绩/资质分类，请先在上方修改「资料分类」。`"
          />

          <Alert v-if="error" type="error" show-icon role="alert" :message="error" />
        </div>

        <footer v-if="!card.resolved" class="assistant-card-foot">
          <Checkbox v-model:checked="verified" :disabled="!canEdit">
            我已对照原件核验所填事实
          </Checkbox>
          <Space :size="8" wrap>
            <Button
              v-if="mergeableCreateCount >= 2"
              size="small"
              :disabled="!canEdit"
              title="将所有新建卡片的分类与套包名称统一为第 1 套，写入时自动合并为同一套包"
              @click="unifyIntoFirstPack"
            >
              合并为第 1 套
            </Button>
            <Button size="small" :disabled="!canEdit" @click="save()">保存草稿改动</Button>
            <Button type="primary" size="small" html-type="submit" :disabled="!canEdit || !included">
              确认写入档案库
            </Button>
          </Space>
        </footer>
      </Card>
    </form>
  </section>
</template>
