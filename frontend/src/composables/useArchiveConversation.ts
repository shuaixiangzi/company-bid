import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import { api, ApiError } from '@/api/client';
import type {
  AssistantAction,
  AssistantDetail,
  AssistantMessage,
  AssistantQuestionReply,
  AssistantStreamUpdate,
  AssistantThread,
} from '@/api/assistantTypes';
import { companySourceUrl } from '@/utils/materialPreview';

const eventNames = [
  'turn_start',
  'tool_start',
  'tool_end',
  'assistant_segment',
  'question',
  'question_cancelled',
  'card_upsert',
  'state_sync',
  'turn_end',
  'error',
];
const baseRoute = { name: 'company-assistant' };
const threadRoute = (threadId: string) => ({ name: 'company-assistant-thread', params: { threadId } });
const messageOf = (error: unknown, fallback: string) => (error instanceof ApiError ? error.message : fallback);

export type ScrollIntentKind = 'load' | 'send' | 'stream' | 'none';

const SILENT_CARD_ACTIONS = new Set<AssistantAction['action']>([
  'toggle_selection',
  'select_all_search',
  'clear_selection',
  'reorder_selection',
  'rerun_search',
  'patch_template_mapping',
  'patch_draft',
  'reject_ocr',
]);

function shallowEqualJson(a: unknown, b: unknown): boolean {
  if (a === b) return true;
  if (Array.isArray(a) && Array.isArray(b)) {
    if (a.length === 0 && b.length === 0) return true;
    if (a.length !== b.length) return false;
  }
  return JSON.stringify(a) === JSON.stringify(b);
}

function mergeMessagesInPlace(target: AssistantMessage[], incoming: AssistantMessage[]) {
  const existingById = new Map(target.map((msg) => [msg.message_id, msg]));
  const nextIds = new Set(incoming.map((msg) => msg.message_id));

  // Remove stale messages no longer present (rare, e.g., recovery).
  for (let i = target.length - 1; i >= 0; i--) {
    if (!nextIds.has(target[i].message_id)) {
      target.splice(i, 1);
    }
  }

  for (let i = 0; i < incoming.length; i++) {
    const src = incoming[i];
    const current = existingById.get(src.message_id);
    if (current) {
      if (current.content !== src.content) current.content = src.content;
      if (current.turn_status !== src.turn_status) current.turn_status = src.turn_status;
      if (!shallowEqualJson(current.tool_steps, src.tool_steps)) {
        current.tool_steps = src.tool_steps;
      }
      if (!shallowEqualJson(current.cards, src.cards)) {
        current.cards = src.cards;
      }
      if (!shallowEqualJson(current.attachments, src.attachments)) {
        current.attachments = src.attachments;
      }
      const actualIdx = target.indexOf(current);
      if (actualIdx !== i && actualIdx >= 0) {
        target.splice(actualIdx, 1);
        target.splice(i, 0, current);
      }
    } else {
      target.splice(i, 0, src);
    }
  }
}

export function useArchiveConversation(options?: { syncRoute?: boolean; active?: () => boolean }) {
  const syncRoute = options?.syncRoute !== false;
  const isActive = computed(() => (options?.active ? options.active() : true));
  const pageVisible = ref(typeof document === 'undefined' ? true : !document.hidden);
  const route = useRoute();
  const router = useRouter();
  const localThreadId = ref('');
  const threadId = computed(() =>
    syncRoute ? (typeof route.params.threadId === 'string' ? route.params.threadId : '') : localThreadId.value,
  );
  const threads = ref<AssistantThread[]>([]);
  const detail = ref<AssistantDetail | null>(null);
  const busy = ref(false);
  const actionBusy = ref(false);
  const loading = ref(false);
  const error = ref('');
  const disconnected = ref(false);
  const content = ref('');
  const files = ref<File[]>([]);
  const scrollSignal = ref<{ seq: number; kind: ScrollIntentKind }>({ seq: 0, kind: 'none' });
  const running = computed(() => detail.value?.thread.status === 'running');
  const waiting = computed(() => detail.value?.thread.status === 'waiting_question');
  const shouldStream = computed(
    () => !!threadId.value && isActive.value && pageVisible.value && (running.value || waiting.value),
  );
  const selected = computed(() => detail.value?.state.selected_group_keys ?? []);

  let stream: EventSource | null = null;
  let streamThreadId = '';
  let timer: ReturnType<typeof setTimeout> | undefined;
  let disposed = false;
  let generation = 0;
  let selectionQueue: Promise<void> = Promise.resolve();

  function emitScroll(kind: ScrollIntentKind) {
    if (kind === 'none') return;
    scrollSignal.value = { seq: scrollSignal.value.seq + 1, kind };
  }

  function placeThread(row: AssistantThread) {
    threads.value = [...threads.value.filter((other) => other.thread_id !== row.thread_id), row].sort((left, right) =>
      right.updated_at.localeCompare(left.updated_at),
    );
  }

  async function refreshThreads() {
    try {
      threads.value = (await api.assistantList()).threads;
    } catch (err) {
      if (!disposed) error.value = messageOf(err, '无法读取历史对话。');
    }
  }

  function accept(value: AssistantDetail, scrollKind: ScrollIntentKind = 'none') {
    if (disposed || value.thread.thread_id !== threadId.value) return;
    if (detail.value && value.event_cursor < detail.value.event_cursor) return;

    if (detail.value && detail.value.thread.thread_id === value.thread.thread_id) {
      Object.assign(detail.value.thread, value.thread);
      detail.value.state = value.state;
      detail.value.event_cursor = value.event_cursor;
      mergeMessagesInPlace(detail.value.messages, value.messages);
    } else {
      detail.value = value;
    }
    placeThread(value.thread);
    emitScroll(scrollKind);
  }

  function closeStream() {
    stream?.close();
    stream = null;
    streamThreadId = '';
    disconnected.value = false;
    clearTimeout(timer);
    timer = undefined;
  }

  async function refresh(id: string, currentGeneration = generation, scrollKind: ScrollIntentKind = 'none') {
    try {
      const value = await api.assistantDetail(id);
      if (currentGeneration === generation) accept(value, scrollKind);
      return value;
    } catch (err) {
      if (!disposed && currentGeneration === generation && threadId.value === id) {
        error.value = messageOf(err, '无法读取当前对话。');
        if (err instanceof ApiError && (err.status === 404 || err.status === 401)) closeStream();
      }
      return null;
    }
  }

  function queueRefresh(id: string, scrollKind: ScrollIntentKind = 'none') {
    if (timer !== undefined) return;
    const currentGeneration = generation;
    timer = setTimeout(() => {
      timer = undefined;
      void refresh(id, currentGeneration, scrollKind);
    }, 150);
  }

  function applyUpdate(event: Event, id: string) {
    if (!(event instanceof MessageEvent)) {
      disconnected.value = true;
      queueRefresh(id, 'none');
      return;
    }
    let data: AssistantStreamUpdate;
    try {
      data = JSON.parse(event.data);
    } catch {
      queueRefresh(id, 'none');
      return;
    }
    if (data.thread_id !== id || threadId.value !== id || !detail.value) return;
    const cursor = Number(event.lastEventId);
    if (!Number.isSafeInteger(cursor) || cursor <= detail.value.event_cursor) return;
    const message = detail.value.messages.find((item) => item.message_id === data.message_id);
    if (data.message_id && !message) {
      queueRefresh(id, 'stream');
      return;
    }
    let visualGrowth = false;
    if (message) {
      if (typeof data.content === 'string' && message.content !== data.content) {
        message.content = data.content;
        visualGrowth = true;
      }
      if (data.tool_step) {
        const step = data.tool_step;
        const position = message.tool_steps.findIndex(
          (item) => (item.tool_call_id || item.tool) === (step.tool_call_id || step.tool),
        );
        if (position >= 0) message.tool_steps.splice(position, 1, step);
        else message.tool_steps.push(step);
        visualGrowth = true;
      }
      if (data.card) {
        const card = data.card;
        const position = message.cards.findIndex((item) => item.card_id === card.card_id);
        if (position >= 0) message.cards.splice(position, 1, card);
        else {
          message.cards.push(card);
          visualGrowth = true;
        }
      }
      if (data.turn_status) message.turn_status = data.turn_status;
      if (event.type === 'question') {
        message.turn_status = 'waiting_question';
        visualGrowth = true;
      }
    }
    if (data.state) detail.value.state = data.state;
    if (data.status) detail.value.thread.status = data.status;
    if (event.type === 'question') detail.value.thread.status = 'waiting_question';
    if (event.type === 'error') error.value = data.message || '本轮对话中断。';
    detail.value.event_cursor = cursor;
    if (visualGrowth) emitScroll('stream');
    if (event.type === 'turn_end' || event.type === 'turn_start' || event.type === 'question_cancelled') {
      queueRefresh(id, 'none');
    }
  }

  function subscribe(id: string, cursor: number) {
    if (stream && streamThreadId === id) return;
    closeStream();
    const next = new EventSource(api.assistantEvents(id, cursor));
    stream = next;
    streamThreadId = id;
    next.onopen = () => {
      if (stream === next) disconnected.value = false;
    };
    next.onerror = () => {
      if (stream !== next) return;
      if (!shouldStream.value || disposed) {
        closeStream();
        return;
      }
      disconnected.value = true;
      queueRefresh(id, 'none');
    };
    for (const kind of eventNames) {
      next.addEventListener(kind, (event) => {
        if (stream === next) applyUpdate(event, id);
      });
    }
  }

  function syncStream() {
    if (disposed || !shouldStream.value) {
      if (stream) closeStream();
      return;
    }
    const id = threadId.value;
    if (!id || !detail.value || detail.value.thread.thread_id !== id) return;
    subscribe(id, detail.value.event_cursor);
  }

  function onVisibilityChange() {
    pageVisible.value = !document.hidden;
  }

  watch(shouldStream, (activeNow, wasActive) => {
    if (!activeNow) {
      closeStream();
      return;
    }
    syncStream();
    if (!wasActive && threadId.value) {
      queueRefresh(threadId.value, 'none');
    }
  });

  watch([isActive, pageVisible], ([activeNow, visibleNow], [wasActive, wasVisible]) => {
    if ((!activeNow || !visibleNow) && stream) {
      closeStream();
      return;
    }
    if (activeNow && visibleNow && (!wasActive || !wasVisible) && threadId.value && !disposed) {
      void refresh(threadId.value, generation, 'none').then(() => syncStream());
    }
  });

  watch(
    threadId,
    async (id) => {
      const nextGeneration = ++generation;
      closeStream();
      detail.value = null;
      error.value = '';
      content.value = '';
      files.value = [];
      disconnected.value = false;
      loading.value = !!id;
      if (!id) return;
      const value = await refresh(id, nextGeneration, 'load');
      if (generation !== nextGeneration || disposed) return;
      loading.value = false;
      if (value) syncStream();
    },
    { immediate: true },
  );

  onMounted(() => {
    void refreshThreads();
    if (typeof document !== 'undefined') {
      document.addEventListener('visibilitychange', onVisibilityChange);
    }
  });
  onBeforeUnmount(() => {
    disposed = true;
    generation++;
    closeStream();
    if (typeof document !== 'undefined') {
      document.removeEventListener('visibilitychange', onVisibilityChange);
    }
  });

  async function makeThread() {
    const { thread } = await api.assistantCreate();
    placeThread(thread);
    if (syncRoute) await router.push(threadRoute(thread.thread_id));
    else localThreadId.value = thread.thread_id;
    return thread.thread_id;
  }

  async function create() {
    if (busy.value) return;
    busy.value = true;
    error.value = '';
    try {
      await makeThread();
    } catch (err) {
      error.value = messageOf(err, '无法创建对话。');
    } finally {
      busy.value = false;
    }
  }

  async function select(id: string) {
    if (id === threadId.value) return;
    if (syncRoute) await router.push(threadRoute(id));
    else localThreadId.value = id;
  }

  async function rename(id: string, title: string) {
    const value = title.trim();
    if (!value || threads.value.find((row) => row.thread_id === id)?.title === value) return;
    try {
      const { thread } = await api.assistantRename(id, value);
      if (detail.value?.thread.thread_id === id) {
        detail.value.thread.title = thread.title;
      }
      placeThread(thread);
    } catch (err) {
      error.value = messageOf(err, '无法重命名对话。');
    }
  }

  async function setPricingAccess(allowed: boolean) {
    const id = threadId.value;
    if (!id) return;
    try {
      const res = await api.assistantSetPricingAccess(id, allowed);
      if (detail.value?.thread.thread_id === id) {
        detail.value.state = { ...detail.value.state, ...res.state };
        detail.value.thread.allow_protected_pricing_detail = Boolean(res.state.allow_protected_pricing_detail);
      }
      const existing = threads.value.find((row) => row.thread_id === id);
      if (existing) {
        existing.allow_protected_pricing_detail = Boolean(res.state.allow_protected_pricing_detail);
      }
    } catch (err) {
      error.value = messageOf(err, '无法更新分项报价解密授权状态。');
    }
  }

  async function remove(id: string) {
    if (busy.value) return;
    busy.value = true;
    try {
      await api.assistantDelete(id);
      threads.value = threads.value.filter((thread) => thread.thread_id !== id);
      if (threadId.value === id) {
        if (syncRoute) await router.replace(baseRoute);
        else localThreadId.value = '';
      }
    } catch (err) {
      error.value = messageOf(err, '无法删除对话。');
    } finally {
      busy.value = false;
    }
  }

  function addFiles(next: File[]) {
    const accepted = next.filter((file) => /\.(pdf|png|jpe?g|zip|docx)$/i.test(file.name));
    if (accepted.length < next.length) error.value = '请选择 PDF、PNG、JPG、ZIP 或参考 .docx 文件。';
    files.value = [...files.value, ...accepted];
  }

  async function send() {
    const text = content.value.trim();
    const attachments = [...files.value];
    if (
      busy.value ||
      loading.value ||
      running.value ||
      waiting.value ||
      (!text && !attachments.length) ||
      (threadId.value && !detail.value)
    ) {
      return;
    }
    busy.value = true;
    error.value = '';
    let id = threadId.value;
    try {
      if (!id) id = await makeThread();
      const response = await api.assistantSend(id, text, attachments);
      if (threadId.value !== id || disposed) return;
      content.value = '';
      files.value = [];
      if (detail.value) {
        const existing = new Set(detail.value.messages.map((message) => message.message_id));
        const added = [response.user_message, response.assistant_message].filter(
          (message): message is AssistantMessage => !!message && !existing.has(message.message_id),
        );
        detail.value.messages.push(...added);
        if (added.length) detail.value.thread.status = 'running';
      }
      emitScroll('send');
      await refresh(id, generation, 'none');
      syncStream();
    } catch (err) {
      if (!id || threadId.value === id) {
        error.value = messageOf(err, '无法发送消息。');
        if (!content.value) content.value = text;
        if (!files.value.length) files.value = attachments;
      }
    } finally {
      busy.value = false;
    }
  }

  async function perform(
    operation: (id: string) => Promise<AssistantDetail>,
    options?: { scrollKind?: ScrollIntentKind; cardAction?: boolean; onSuccess?: (value: AssistantDetail) => void },
  ) {
    const id = threadId.value;
    if (!id || busy.value || actionBusy.value || disposed) return;
    if (options?.cardAction) actionBusy.value = true;
    else busy.value = true;
    error.value = '';
    try {
      const value = await operation(id);
      if (threadId.value !== id || disposed) return;
      accept(value, options?.scrollKind ?? 'none');
      options?.onSuccess?.(value);
    } catch (err) {
      if (threadId.value !== id || disposed) return;
      error.value = messageOf(err, '操作失败，请重试。');
      await refresh(id, generation, 'none');
    } finally {
      if (options?.cardAction) actionBusy.value = false;
      else busy.value = false;
    }
  }

  function action(request: AssistantAction) {
    if (running.value || waiting.value) return;
    if (request.action === 'toggle_selection') {
      const id = threadId.value;
      const groupKey = typeof request.payload?.group_key === 'string' ? request.payload.group_key : '';
      if (!id || !groupKey || busy.value || disposed) return;
      // Optimistically toggle selection locally so rapid multi-clicks never drop or freeze checkboxes.
      if (detail.value?.state) {
        const current = detail.value.state.selected_group_keys ?? [];
        detail.value.state.selected_group_keys = current.includes(groupKey)
          ? current.filter((k) => k !== groupKey)
          : [...current, groupKey];
      }
      selectionQueue = selectionQueue.then(async () => {
        if (threadId.value !== id || disposed) return;
        try {
          const value = await api.assistantAction(id, request);
          if (threadId.value !== id || disposed) return;
          accept(value, 'none');
        } catch (err) {
          if (threadId.value !== id || disposed) return;
          error.value = messageOf(err, '更新工作篮失败，请重试。');
          await refresh(id, generation, 'none');
        }
      });
      return selectionQueue;
    }
    const prior = new Set(detail.value?.messages.flatMap((message) => message.cards.map((card) => card.card_id)));
    const scrollKind: ScrollIntentKind = SILENT_CARD_ACTIONS.has(request.action) ? 'none' : 'stream';
    return perform(async (id) => {
      await selectionQueue;
      return api.assistantAction(id, request);
    }, {
      cardAction: true,
      scrollKind,
      onSuccess: (value) => {
        if (request.action !== 'export_word') return;
        const created = value.messages
          .flatMap((message) => message.cards)
          .find((card) => card.kind === 'word_download' && !prior.has(card.card_id));
        if (created?.kind !== 'word_download') return;
        const url = companySourceUrl(created.payload.download_url);
        if (!url) return;
        const link = document.createElement('a');
        link.href = url;
        link.download = created.payload.filename;
        document.body.append(link);
        link.click();
        link.remove();
      },
    });
  }

  const answer = (questionId: string, reply: AssistantQuestionReply) =>
    perform((id) => api.assistantAnswer(id, questionId, reply), { scrollKind: 'stream' });
  const stop = () => perform((id) => api.assistantCancel(id), { scrollKind: 'none' });

  return {
    threadId,
    threads,
    detail,
    busy,
    actionBusy,
    loading,
    running,
    waiting,
    selected,
    error,
    disconnected,
    content,
    files,
    scrollSignal,
    create,
    select,
    rename,
    setPricingAccess,
    remove,
    addFiles,
    send,
    action,
    answer,
    stop,
  };
}
