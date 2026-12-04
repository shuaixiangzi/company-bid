import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import { api, ApiError } from '@/api/client';
import type { AssistantAction, AssistantDetail, AssistantMessage, AssistantQuestionReply, AssistantStreamUpdate, AssistantThread } from '@/api/assistantTypes';
import { companySourceUrl } from '@/utils/materialPreview';

const eventNames = ['turn_start', 'tool_start', 'tool_end', 'assistant_segment', 'question', 'question_cancelled', 'card_upsert', 'state_sync', 'turn_end', 'error'];
const baseRoute = { name: 'company-assistant' };
const threadRoute = (threadId: string) => ({ name: 'company-assistant-thread', params: { threadId } });
const messageOf = (error: unknown, fallback: string) => error instanceof ApiError ? error.message : fallback;

export function useArchiveConversation() {
  const route = useRoute();
  const router = useRouter();
  const threadId = computed(() => typeof route.params.threadId === 'string' ? route.params.threadId : '');
  const threads = ref<AssistantThread[]>([]);
  const detail = ref<AssistantDetail | null>(null);
  const busy = ref(false);
  const loading = ref(false);
  const error = ref('');
  const disconnected = ref(false);
  const content = ref('');
  const files = ref<File[]>([]);
  const running = computed(() => detail.value?.thread.status === 'running');
  const waiting = computed(() => detail.value?.thread.status === 'waiting_question');
  const selected = computed(() => detail.value?.state.selected_group_keys ?? []);
  let stream: EventSource | null = null;
  let timer: ReturnType<typeof setTimeout> | undefined;
  let disposed = false;
  let generation = 0;

  function placeThread(row: AssistantThread) {
    threads.value = [...threads.value.filter(other => other.thread_id !== row.thread_id), row]
      .sort((left, right) => right.updated_at.localeCompare(left.updated_at));
  }

  async function refreshThreads() {
    try { threads.value = (await api.assistantList()).threads; }
    catch (err) { if (!disposed) error.value = messageOf(err, '无法读取历史对话。'); }
  }

  function accept(value: AssistantDetail) {
    if (disposed || value.thread.thread_id !== threadId.value) return;
    if (detail.value && value.event_cursor < detail.value.event_cursor) return;
    detail.value = value;
    placeThread(value.thread);
  }

  function closeStream() {
    stream?.close();
    stream = null;
    clearTimeout(timer);
    timer = undefined;
  }

  async function refresh(id: string, currentGeneration = generation) {
    try {
      const value = await api.assistantDetail(id);
      if (currentGeneration === generation) accept(value);
      return value;
    } catch (err) {
      if (!disposed && currentGeneration === generation && threadId.value === id) {
        error.value = messageOf(err, '无法读取当前对话。');
        if (err instanceof ApiError && (err.status === 404 || err.status === 401)) closeStream();
      }
      return null;
    }
  }

  function queueRefresh(id: string) {
    if (timer !== undefined) return;
    const currentGeneration = generation;
    timer = setTimeout(() => { timer = undefined; void refresh(id, currentGeneration); }, 120);
  }

  function applyUpdate(event: Event, id: string) {
    if (!(event instanceof MessageEvent)) { disconnected.value = true; queueRefresh(id); return; }
    let data: AssistantStreamUpdate;
    try { data = JSON.parse(event.data); } catch { queueRefresh(id); return; }
    if (data.thread_id !== id || threadId.value !== id || !detail.value) return;
    const cursor = Number(event.lastEventId);
    if (!Number.isSafeInteger(cursor) || cursor <= detail.value.event_cursor) return;
    const message = detail.value.messages.find(item => item.message_id === data.message_id);
    if (data.message_id && !message) { queueRefresh(id); return; }
    if (message) {
      if (typeof data.content === 'string') message.content = data.content;
      if (data.tool_step) {
        const step = data.tool_step;
        const position = message.tool_steps.findIndex(item => (item.tool_call_id || item.tool) === (step.tool_call_id || step.tool));
        if (position >= 0) message.tool_steps.splice(position, 1, step); else message.tool_steps.push(step);
      }
      if (data.card) {
        const card = data.card;
        const position = message.cards.findIndex(item => item.card_id === card.card_id);
        if (position >= 0) message.cards.splice(position, 1, card); else message.cards.push(card);
      }
      if (data.turn_status) message.turn_status = data.turn_status;
      if (event.type === 'question') message.turn_status = 'waiting_question';
    }
    if (data.state) detail.value.state = data.state;
    if (data.status) detail.value.thread.status = data.status;
    if (event.type === 'question') detail.value.thread.status = 'waiting_question';
    if (event.type === 'error') error.value = data.message || '本轮对话中断。';
    detail.value.event_cursor = cursor;
    if (event.type === 'turn_end' || event.type === 'turn_start' || event.type === 'question_cancelled') queueRefresh(id);
  }

  function subscribe(id: string, cursor: number) {
    closeStream();
    const next = new EventSource(api.assistantEvents(id, cursor));
    stream = next;
    next.onopen = () => { if (stream === next) disconnected.value = false; };
    for (const kind of eventNames) next.addEventListener(kind, event => { if (stream === next) applyUpdate(event, id); });
  }

  watch(threadId, async id => {
    const nextGeneration = ++generation;
    closeStream();
    detail.value = null;
    error.value = '';
    content.value = '';
    files.value = [];
    disconnected.value = false;
    loading.value = !!id;
    if (!id) return;
    const value = await refresh(id, nextGeneration);
    if (generation !== nextGeneration || disposed) return;
    loading.value = false;
    if (value) subscribe(id, value.event_cursor);
  }, { immediate: true });
  onMounted(refreshThreads);
  onBeforeUnmount(() => { disposed = true; generation++; closeStream(); });

  async function makeThread() {
    const { thread } = await api.assistantCreate();
    placeThread(thread);
    await router.push(threadRoute(thread.thread_id));
    return thread.thread_id;
  }
  async function create() {
    if (busy.value) return;
    busy.value = true;
    error.value = '';
    try { await makeThread(); }
    catch (err) { error.value = messageOf(err, '无法创建对话。'); }
    finally { busy.value = false; }
  }
  async function select(id: string) {
    if (id !== threadId.value) await router.push(threadRoute(id));
  }
  async function rename(id: string, title: string) {
    const value = title.trim();
    if (!value || threads.value.find(row => row.thread_id === id)?.title === value) return;
    try {
      const { thread } = await api.assistantRename(id, value);
      if (detail.value?.thread.thread_id === id) detail.value.thread = { ...detail.value.thread, title: thread.title };
      placeThread(thread);
    } catch (err) { error.value = messageOf(err, '无法重命名对话。'); }
  }
  async function remove(id: string) {
    if (busy.value) return;
    busy.value = true;
    try {
      await api.assistantDelete(id);
      threads.value = threads.value.filter(thread => thread.thread_id !== id);
      if (threadId.value === id) await router.replace(baseRoute);
    } catch (err) { error.value = messageOf(err, '无法删除对话。'); }
    finally { busy.value = false; }
  }

  function addFiles(next: File[]) {
    const accepted = next.filter(file => /\.(pdf|png|jpe?g|zip|docx)$/i.test(file.name));
    if (accepted.length < next.length) error.value = '请选择 PDF、PNG、JPG、ZIP 或参考 .docx 文件。';
    files.value = [...files.value, ...accepted];
  }

  async function send() {
    const text = content.value.trim();
    const attachments = [...files.value];
    if (busy.value || loading.value || running.value || waiting.value || (!text && !attachments.length) || (threadId.value && !detail.value)) return;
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
        const existing = new Set(detail.value.messages.map(message => message.message_id));
        const added = [response.user_message, response.assistant_message].filter((message): message is AssistantMessage => !!message && !existing.has(message.message_id));
        detail.value.messages.push(...added);
        if (added.length) detail.value.thread.status = 'running';
      }
      await refresh(id);
    } catch (err) {
      if (!id || threadId.value === id) {
        error.value = messageOf(err, '无法发送消息。');
        if (!content.value) content.value = text;
        if (!files.value.length) files.value = attachments;
      }
    } finally { busy.value = false; }
  }

  async function perform(operation: (id: string) => Promise<AssistantDetail>, onSuccess?: (value: AssistantDetail) => void) {
    const id = threadId.value;
    if (!id || busy.value || disposed) return;
    busy.value = true;
    error.value = '';
    try {
      const value = await operation(id);
      if (threadId.value !== id || disposed) return;
      accept(value);
      onSuccess?.(value);
    } catch (err) {
      if (threadId.value !== id || disposed) return;
      error.value = messageOf(err, '操作失败，请重试。');
      await refresh(id);
    } finally { busy.value = false; }
  }
  function action(request: AssistantAction) {
    if (running.value || waiting.value) return;
    const prior = new Set(detail.value?.messages.flatMap(message => message.cards.map(card => card.card_id)));
    return perform(id => api.assistantAction(id, request), value => {
      if (request.action !== 'export_word') return;
      const created = value.messages.flatMap(message => message.cards).find(card => card.kind === 'word_download' && !prior.has(card.card_id));
      if (created?.kind !== 'word_download') return;
      const url = companySourceUrl(created.payload.download_url);
      if (!url) return;
      const link = document.createElement('a');
      link.href = url;
      link.download = created.payload.filename;
      document.body.append(link);
      link.click();
      link.remove();
    });
  }
  const answer = (questionId: string, reply: AssistantQuestionReply) => perform(id => api.assistantAnswer(id, questionId, reply));
  const stop = () => perform(id => api.assistantCancel(id));

  return { threadId, threads, detail, busy, loading, running, waiting, selected, error, disconnected, content, files,
    create, select, rename, remove, addFiles, send, action, answer, stop };
}
