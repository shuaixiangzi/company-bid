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

export function useToast() {
  function push(tone: ToastTone, title: string, detail?: string, durationMs = 4500): void {
    const id = nextId++;
    toasts.value = [...toasts.value, { id, tone, title, detail }];
    if (durationMs > 0) {
      window.setTimeout(() => dismiss(id), durationMs);
    }
  }

  function dismiss(id: number): void {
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
