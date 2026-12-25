import { computed, onMounted, reactive } from 'vue';

interface AppVersionState {
  version: string;
  display: string;
  revision: string;
  builtAt: string;
  loaded: boolean;
}

const buildTimeVersion = typeof __APP_VERSION__ === 'string' && __APP_VERSION__.trim()
  ? __APP_VERSION__.trim()
  : '2026.12.25';

function formatDisplay(version: string): string {
  const clean = version.trim();
  if (!clean) return '';
  return clean.startsWith('v') ? clean : `v${clean}`;
}

const state = reactive<AppVersionState>({
  version: buildTimeVersion,
  display: formatDisplay(buildTimeVersion),
  revision: '',
  builtAt: '',
  loaded: false,
});

let inflight: Promise<void> | null = null;

async function fetchVersionOnce(): Promise<void> {
  if (state.loaded) return;
  if (inflight) return inflight;
  inflight = (async () => {
    try {
      const resp = await fetch('/healthz', { cache: 'no-store' });
      if (!resp.ok) return;
      const data = (await resp.json()) as Record<string, unknown>;
      const ver = typeof data.version === 'string' ? data.version.trim() : '';
      const disp = typeof data.display === 'string' ? data.display.trim() : '';
      const rev = typeof data.revision === 'string' ? data.revision.trim() : '';
      const builtAt = typeof data.built_at === 'string' ? data.built_at.trim() : '';
      if (ver) {
        state.version = ver;
        state.display = disp || formatDisplay(ver);
      } else if (disp) {
        state.display = disp;
      }
      if (rev) state.revision = rev;
      if (builtAt) state.builtAt = builtAt;
      state.loaded = true;
    } catch {
      // Keep build-time fallback silently if /healthz is unavailable
    } finally {
      inflight = null;
    }
  })();
  return inflight;
}

export function useAppVersion() {
  onMounted(() => {
    void fetchVersionOnce();
  });

  const versionDisplay = computed(() => state.display);

  const versionFull = computed(() =>
    state.revision ? `${state.display} · ${state.revision}` : state.display,
  );

  const versionTooltip = computed(() => {
    const parts = [`当前版本：${state.display}`];
    if (state.revision) parts.push(`提交 ${state.revision}`);
    if (state.builtAt) parts.push(`构建于 ${state.builtAt}`);
    if (state.loaded && state.version && state.version !== buildTimeVersion) {
      parts.push(`（当前页面缓存为 ${formatDisplay(buildTimeVersion)}，建议按 Ctrl+F5 刷新）`);
    }
    return parts.join(' · ');
  });

  return {
    versionState: state,
    versionDisplay,
    versionFull,
    versionTooltip,
  };
}
