import { ref } from 'vue';

export type ToastTone = 'info' | 'success' | 'warning' | 'danger';

export interface ToastItem {
  id: number;
  tone: ToastTone;
  title: string;
  detail?: string;
}

const toasts = ref<ToastItem[]>([]);
let nextId = 1;
const timers = new Map<number, number>();

export function useToast() {
  function clearTimer(id: number): void {
    const handle = timers.get(id);
    if (handle !== undefined) {
      window.clearTimeout(handle);
      timers.delete(id);
    }
  }

  function push(tone: ToastTone, title: string, detail?: string, durationMs = 4500): void {
    const duplicateIndex = toasts.value.findIndex(
      (item) => item.tone === tone && item.title === title && item.detail === detail,
    );
    if (duplicateIndex >= 0) {
      const duplicate = toasts.value[duplicateIndex];
      clearTimer(duplicate.id);
      toasts.value = toasts.value.filter((item) => item.id !== duplicate.id);
    }
    const id = nextId++;
    toasts.value = [...toasts.value, { id, tone, title, detail }];
    if (durationMs > 0) {
      const handle = window.setTimeout(() => {
        timers.delete(id);
        dismiss(id);
      }, durationMs);
      timers.set(id, handle);
    }
  }

  function dismiss(id: number): void {
    clearTimer(id);
    toasts.value = toasts.value.filter((item) => item.id !== id);
  }

  return {
    toasts,
    push,
    dismiss,
    success: (title: string, detail?: string) => push('success', title, detail),
    info: (title: string, detail?: string) => push('info', title, detail),
    warning: (title: string, detail?: string) => push('warning', title, detail, 6000),
    error: (title: string, detail?: string) => push('danger', title, detail, 7000),
  };
}
