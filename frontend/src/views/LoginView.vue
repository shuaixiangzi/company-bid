<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import { ApiError } from '@/api/client';
import { useAuth } from '@/stores/auth';
import { useAppVersion } from '@/composables/useAppVersion';
import Icon from '@/components/Icon.vue';
import LoginKineticBackdrop from '@/components/login/LoginKineticBackdrop.vue';
import LoginEngineShowcase from '@/components/login/LoginEngineShowcase.vue';

interface PillarItem {
  code: string;
  title: string;
  desc: string;
}

const pillars: PillarItem[] = [
  {
    code: '01',
    title: '即传即审 · 零库可用',
    desc: '不用走写标流程、不必先维护公司档案库。拖入成品 Word/PDF 与可选招标文件，一键完成 8 项废标红线排雷与真 WPS 刷目录导出。',
  },
  {
    code: '02',
    title: 'OCR 核证明 · 判业绩合适',
    desc: '自动识读标书内嵌的合同、中标通知书、验收单、发票、证照、信誉截图与社保，对照招标门槛核对业绩金额、年份、支撑件与有效期。',
  },
  {
    code: '03',
    title: '脱敏深审 · 衔接编标',
    desc: '投标报价自动本地脱敏后再发起 DeepSeek 语义复核；同时保留公司档案共用与编标初稿工作台，按账号独立隔离。',
  },
];

const route = useRoute();
const router = useRouter();
const { login } = useAuth();
const { versionDisplay, versionTooltip } = useAppVersion();

const username = ref('');
const password = ref('');
const showPassword = ref(false);
const capsLockOn = ref(false);
const submitting = ref(false);
const errorMsg = ref('');

const activePillar = ref(0);
const userPinnedPillar = ref(false);
const portalCardRef = ref<HTMLElement | null>(null);
const spotX = ref(50);
const spotY = ref(18);
const portalHovered = ref(false);

let cycleTimer: number | null = null;
let portalRaf = 0;

function selectPillar(index: number) {
  activePillar.value = index;
  userPinnedPillar.value = true;
}

function resumePillarCycle() {
  userPinnedPillar.value = false;
}

function handlePortalMove(e: PointerEvent) {
  if (portalRaf) return;
  const clientX = e.clientX;
  const clientY = e.clientY;
  portalRaf = window.requestAnimationFrame(() => {
    portalRaf = 0;
    const card = portalCardRef.value;
    if (!card) return;
    const rect = card.getBoundingClientRect();
    spotX.value = Math.round(((clientX - rect.left) / rect.width) * 100);
    spotY.value = Math.round(((clientY - rect.top) / rect.height) * 100);
    portalHovered.value = true;
  });
}

function handlePortalLeave() {
  if (portalRaf) {
    window.cancelAnimationFrame(portalRaf);
    portalRaf = 0;
  }
  portalHovered.value = false;
}

function handlePasswordKey(e: KeyboardEvent) {
  if (typeof e.getModifierState === 'function') {
    capsLockOn.value = e.getModifierState('CapsLock');
  }
}

async function handleSubmit() {
  errorMsg.value = '';
  if (!username.value.trim() || !password.value) {
    errorMsg.value = '请输入用户名和密码。';
    return;
  }
  submitting.value = true;
  try {
    await login(username.value.trim(), password.value);
    const redirect = typeof route.query.redirect === 'string' ? route.query.redirect : '/audit';
    const safeTarget = redirect.startsWith('/') && !redirect.startsWith('//') ? redirect : '/audit';
    await router.replace(safeTarget);
  } catch (err) {
    errorMsg.value = err instanceof ApiError ? err.message : '登录失败，请稍后重试。';
  } finally {
    submitting.value = false;
  }
}

onMounted(() => {
  const reduced = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  if (!reduced) {
    cycleTimer = window.setInterval(() => {
      if (!userPinnedPillar.value && !document.hidden) {
        activePillar.value = (activePillar.value + 1) % pillars.length;
      }
    }, 4600);
  }
});

onBeforeUnmount(() => {
  if (cycleTimer !== null) {
    window.clearInterval(cycleTimer);
    cycleTimer = null;
  }
  if (portalRaf) {
    window.cancelAnimationFrame(portalRaf);
    portalRaf = 0;
  }
});
</script>

<template>
  <div class="login-viewport">
    <LoginKineticBackdrop />

    <div class="login-shell">
      <div class="login-stage">
        <!-- Left Showcase Zone -->
        <section class="showcase-col" aria-label="系统概览">
          <header class="brand-bar reveal r1">
            <div class="brand-lockup">
              <div class="brand-emblem" aria-hidden="true">
                <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
                  <path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z" />
                  <polyline points="14 2 14 8 20 8" />
                  <path d="M9 14l2 2 4-4" />
                </svg>
              </div>
              <div>
                <div class="brand-name">标书智能工作台</div>
                <div class="brand-sub">成品标书智审 · 编标辅助系统</div>
              </div>
            </div>

            <div class="env-pill">
              <span class="env-dot" aria-hidden="true" />
              <span>公司内部专用 · 免建库即传即审</span>
            </div>
          </header>

          <div class="hero-copy reveal r2">
            <h1 class="hero-headline">
              交标前直接上传审核，<br />
              零档案库也能<span class="headline-accent">查清红线与业绩</span>
            </h1>
            <p class="hero-lead">
              无需走完写标流程、无需提前维护庞大资料库：拖入 Word 或盖章扫描 PDF，自动排查废标红线、OCR 核验证照/信誉截图/人员社保与业绩合适性，并可按需衔接真 WPS 刷目录导出与编标初稿。
            </p>
          </div>

          <div
            class="showcase-visual reveal r3"
            @mouseenter="userPinnedPillar = true"
            @mouseleave="resumePillarCycle"
          >
            <LoginEngineShowcase
              :active-pillar="activePillar"
              @select-pillar="selectPillar"
            />
          </div>

          <div
            class="pillar-grid reveal r4"
            @mouseleave="resumePillarCycle"
          >
            <article
              v-for="(item, idx) in pillars"
              :key="item.code"
              class="pillar-card"
              :class="{ active: activePillar === idx }"
              @mouseenter="selectPillar(idx)"
              @click="selectPillar(idx)"
            >
              <div class="pillar-top">
                <span class="pillar-code mono">{{ item.code }}</span>
                <span class="pillar-beam" aria-hidden="true" />
              </div>
              <h3 class="pillar-title">{{ item.title }}</h3>
              <p class="pillar-desc">{{ item.desc }}</p>
            </article>
          </div>

          <footer class="showcase-foot reveal r5">
            <Icon name="shield" :size="13" />
            <span>原件与审标历史保存在本单位受控存储区，AI 深度复核前投标报价自动脱敏保护</span>
          </footer>
        </section>

        <!-- Right Sculpted Obsidian Glass Login Portal -->
        <section class="portal-col reveal r2" aria-label="账号登录">
          <div class="portal-aura" aria-hidden="true" />

          <div
            ref="portalCardRef"
            class="portal-card"
            :class="{ hovered: portalHovered }"
            :style="{ '--mx': `${spotX}%`, '--my': `${spotY}%` }"
            @pointermove="handlePortalMove"
            @pointerleave="handlePortalLeave"
          >
            <div class="portal-rim" aria-hidden="true" />
            <div class="portal-spotlight" aria-hidden="true" />
            <div class="portal-top-highlight" aria-hidden="true" />

            <!-- Compact brand header visible on small screens -->
            <div class="mobile-brand">
              <div class="brand-emblem small" aria-hidden="true">
                <Icon name="file" :size="16" />
              </div>
              <div>
                <div class="brand-name">标书智能工作台</div>
                <div class="brand-sub">成品标书智审 · 编标辅助系统</div>
              </div>
            </div>

            <div class="portal-eyebrow">
              <span class="eyebrow-badge">
                <Icon name="shield" :size="12" />
                <span>投标业务专用入口</span>
              </span>
              <span class="eyebrow-code mono" :title="versionTooltip">{{ versionDisplay }}</span>
            </div>

            <div class="portal-head">
              <h2>账号登录</h2>
              <p>支持中文姓名或工作台账号直接登录</p>
            </div>

            <form class="portal-form" @submit.prevent="handleSubmit">
              <div v-if="errorMsg" class="portal-error" role="alert">
                <Icon name="alert" :size="16" />
                <span>{{ errorMsg }}</span>
              </div>

              <div class="portal-field">
                <label class="portal-label" for="login-username">用户名</label>
                <div class="input-shell">
                  <span class="input-prefix" aria-hidden="true">
                    <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
                      <path d="M20 21v-2a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v2" />
                      <circle cx="12" cy="7" r="4" />
                    </svg>
                  </span>
                  <input
                    id="login-username"
                    v-model="username"
                    class="portal-input"
                    type="text"
                    autocomplete="username"
                    placeholder="请输入姓名或账号（如 张三 / admin）"
                    :disabled="submitting"
                    autofocus
                  />
                </div>
              </div>

              <div class="portal-field">
                <div class="label-row">
                  <label class="portal-label" for="login-password">密码</label>
                  <span v-if="capsLockOn" class="caps-hint">大写锁定已开启</span>
                </div>
                <div class="input-shell">
                  <span class="input-prefix" aria-hidden="true">
                    <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
                      <rect x="3" y="11" width="18" height="11" rx="2" ry="2" />
                      <path d="M7 11V7a5 5 0 0 1 10 0v4" />
                    </svg>
                  </span>
                  <input
                    id="login-password"
                    v-model="password"
                    class="portal-input has-toggle"
                    :type="showPassword ? 'text' : 'password'"
                    autocomplete="current-password"
                    placeholder="请输入登录密码（6 位及以上）"
                    :disabled="submitting"
                    @keyup="handlePasswordKey"
                    @keydown="handlePasswordKey"
                  />
                  <button
                    type="button"
                    class="pwd-toggle"
                    :aria-label="showPassword ? '隐藏明文' : '明文查看'"
                    :aria-pressed="showPassword"
                    :disabled="submitting"
                    @click="showPassword = !showPassword"
                  >
                    <svg v-if="!showPassword" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                      <path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z" />
                      <circle cx="12" cy="12" r="3" />
                    </svg>
                    <svg v-else width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                      <path d="M17.94 17.94A10.07 10.07 0 0 1 12 20c-7 0-11-8-11-8a18.45 18.45 0 0 1 5.06-5.94" />
                      <path d="M9.9 4.24A9.12 9.12 0 0 1 12 4c7 0 11 8 11 8a18.5 18.5 0 0 1-2.16 3.19" />
                      <line x1="1" y1="1" x2="23" y2="23" />
                    </svg>
                  </button>
                </div>
              </div>

              <button type="submit" class="portal-submit" :disabled="submitting">
                <span class="submit-sheen" aria-hidden="true" />
                <span v-if="submitting" class="spinner" aria-hidden="true" />
                <span>{{ submitting ? '正在验证…' : '进入工作台' }}</span>
                <svg
                  v-if="!submitting"
                  class="submit-arrow"
                  width="16"
                  height="16"
                  viewBox="0 0 24 24"
                  fill="none"
                  stroke="currentColor"
                  stroke-width="2"
                  stroke-linecap="round"
                  stroke-linejoin="round"
                  aria-hidden="true"
                >
                  <line x1="5" y1="12" x2="19" y2="12" />
                  <polyline points="12 5 19 12 12 19" />
                </svg>
              </button>
            </form>

            <div class="portal-divider" aria-hidden="true" />

            <p class="portal-foot">
              本系统提供交标前红线排雷、扫描证明与业绩核验及编标初稿辅助，最终报价、签章与资格结论需经办人线下核定。
            </p>

            <div class="trust-strip" aria-hidden="true">
              <span>免建库直审</span>
              <i />
              <span>账号隔离</span>
              <i />
              <span>报价脱敏</span>
            </div>
          </div>
        </section>
      </div>
    </div>
  </div>
</template>

<style scoped>
.login-viewport {
  position: relative;
  min-height: 100vh;
  width: 100%;
  overflow-x: hidden;
  color: #f6ede2;
  background: #0e0a08;
}

.login-shell {
  position: relative;
  z-index: 2;
  min-height: 100vh;
  max-width: 1460px;
  margin: 0 auto;
  padding: clamp(16px, 2.5vh, 38px) clamp(24px, 4vw, 56px);
  display: flex;
  align-items: center;
}

.login-stage {
  width: 100%;
  display: grid;
  grid-template-columns: minmax(0, 1.32fr) minmax(376px, 434px);
  gap: clamp(28px, 4.4vw, 68px);
  align-items: center;
}

/* ============================================================================
   LEFT SHOWCASE COLUMN
   ============================================================================ */
.showcase-col {
  display: flex;
  flex-direction: column;
  gap: clamp(12px, 1.85vh, 22px);
  min-width: 0;
}

.brand-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 14px;
  flex-wrap: wrap;
}

.brand-lockup {
  display: flex;
  align-items: center;
  gap: 12px;
}

.brand-emblem {
  width: 42px;
  height: 42px;
  border-radius: 12px;
  background: linear-gradient(140deg, #df6938 0%, #b5421b 60%, #862c0f 100%);
  display: grid;
  place-items: center;
  color: #fffaf3;
  box-shadow:
    0 8px 24px rgba(196, 76, 34, 0.42),
    inset 0 1px 1px rgba(255, 232, 206, 0.5);
  border: 1px solid rgba(255, 198, 152, 0.28);
  flex-shrink: 0;
}

.brand-emblem.small {
  width: 36px;
  height: 36px;
  border-radius: 10px;
}

.brand-name {
  font-size: 16.5px;
  font-weight: 700;
  color: #fffaf3;
  letter-spacing: 0.02em;
  line-height: 1.2;
}

.brand-sub {
  font-size: 12px;
  color: #b7a492;
  margin-top: 2px;
}

.env-pill {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  padding: 6px 12px;
  border-radius: 999px;
  background: rgba(34, 24, 18, 0.82);
  border: 1px solid rgba(242, 202, 160, 0.18);
  font-size: 11.5px;
  color: #dec9b2;
}

.env-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: #5ad18f;
  box-shadow: 0 0 10px rgba(90, 209, 143, 0.85);
}

.hero-copy {
  max-width: 680px;
}

.hero-headline {
  margin: 0;
  font-family: var(--font-serif);
  font-size: clamp(29px, 2.75vw, 44px);
  font-weight: 700;
  line-height: 1.28;
  letter-spacing: 0.01em;
  color: #fffbf5;
  text-shadow: 0 10px 34px rgba(0, 0, 0, 0.45);
}

.headline-accent {
  display: inline-block;
  margin-left: 2px;
  background: linear-gradient(108deg, #ffd8a8 0%, #f1945a 48%, #d96436 100%);
  -webkit-background-clip: text;
  background-clip: text;
  color: transparent;
  filter: drop-shadow(0 0 24px rgba(226, 114, 58, 0.25));
}

.hero-lead {
  margin: 10px 0 0;
  font-size: 13.5px;
  line-height: 1.66;
  color: #c5b3a1;
  max-width: 640px;
}

/* 3-Column Interactive Pillar Strip */
.pillar-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 11px;
}

.pillar-card {
  position: relative;
  border-radius: 13px;
  padding: 11px 13px 12px;
  background: rgba(24, 17, 13, 0.82);
  border: 1px solid rgba(244, 208, 170, 0.12);
  cursor: pointer;
  transition:
    border-color 0.24s ease,
    background 0.24s ease,
    transform 0.24s ease,
    box-shadow 0.24s ease;
  overflow: hidden;
}

.pillar-card:hover,
.pillar-card.active {
  border-color: rgba(235, 136, 78, 0.46);
  background: rgba(36, 25, 18, 0.84);
  transform: translateY(-2px);
  box-shadow:
    0 14px 30px rgba(0, 0, 0, 0.34),
    inset 0 1px 0 rgba(255, 226, 190, 0.16);
}

.pillar-top {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 7px;
}

.pillar-code {
  font-size: 10.5px;
  font-weight: 700;
  color: #e48e58;
  letter-spacing: 0.08em;
}

.pillar-beam {
  flex: 1;
  height: 1.5px;
  border-radius: 999px;
  background: rgba(244, 212, 178, 0.12);
  position: relative;
  overflow: hidden;
}

.pillar-card.active .pillar-beam::after {
  content: '';
  position: absolute;
  inset: 0;
  background: linear-gradient(90deg, #de6b3a 0%, #f5cb92 100%);
  box-shadow: 0 0 10px rgba(235, 132, 74, 0.7);
}

.pillar-title {
  margin: 0;
  font-size: 13px;
  font-weight: 600;
  color: #fff6eb;
  line-height: 1.3;
}

.pillar-desc {
  margin: 5px 0 0;
  font-size: 11.75px;
  line-height: 1.55;
  color: #b19e8c;
}

.showcase-foot {
  display: flex;
  align-items: center;
  gap: 7px;
  font-size: 11.5px;
  color: #8f7e6e;
  padding-top: 2px;
}

.showcase-foot svg {
  color: #c86d3f;
  flex-shrink: 0;
}

/* ============================================================================
   RIGHT OBSIDIAN GLASS LOGIN PORTAL
   ============================================================================ */
.portal-col {
  position: relative;
  display: flex;
  align-items: center;
  justify-content: center;
}

.portal-aura {
  position: absolute;
  inset: -44px -40px;
  border-radius: 44px;
  background: radial-gradient(
    ellipse 72% 64% at 50% 44%,
    rgba(218, 96, 46, 0.2) 0%,
    rgba(232, 174, 102, 0.08) 44%,
    transparent 74%
  );
  pointer-events: none;
  z-index: 0;
}

.portal-card {
  position: relative;
  z-index: 1;
  width: 100%;
  border-radius: 22px;
  padding: 34px 34px 28px;
  background: linear-gradient(160deg, rgba(30, 21, 16, 0.94) 0%, rgba(17, 12, 9, 0.97) 100%);
  border: 1px solid rgba(246, 208, 168, 0.16);
  box-shadow:
    0 32px 72px rgba(0, 0, 0, 0.58),
    0 8px 24px rgba(0, 0, 0, 0.35),
    inset 0 1px 0 rgba(255, 240, 220, 0.14);
  overflow: hidden;
  transition: border-color 0.28s ease, box-shadow 0.28s ease;
}

.portal-card.hovered {
  border-color: rgba(240, 152, 92, 0.34);
  box-shadow:
    0 34px 76px rgba(0, 0, 0, 0.62),
    0 0 38px rgba(214, 91, 44, 0.12),
    inset 0 1px 0 rgba(255, 240, 220, 0.18);
}

.portal-rim {
  position: absolute;
  inset: 0;
  border-radius: inherit;
  padding: 1px;
  background: radial-gradient(
    300px circle at var(--mx, 50%) var(--my, 18%),
    rgba(255, 212, 162, 0.68),
    rgba(222, 102, 50, 0.26) 40%,
    transparent 72%
  );
  -webkit-mask:
    linear-gradient(#fff 0 0) content-box,
    linear-gradient(#fff 0 0);
  mask:
    linear-gradient(#fff 0 0) content-box,
    linear-gradient(#fff 0 0);
  -webkit-mask-composite: xor;
  mask-composite: exclude;
  pointer-events: none;
  opacity: 0.55;
  transition: opacity 0.28s ease;
}

.portal-card.hovered .portal-rim {
  opacity: 1;
}

.portal-spotlight {
  position: absolute;
  inset: 0;
  pointer-events: none;
  background: radial-gradient(
    340px circle at var(--mx, 50%) var(--my, 18%),
    rgba(242, 170, 108, 0.09),
    transparent 65%
  );
  opacity: 0;
  transition: opacity 0.28s ease;
}

.portal-card.hovered .portal-spotlight {
  opacity: 1;
}

.portal-top-highlight {
  position: absolute;
  top: 0;
  left: 16%;
  right: 16%;
  height: 1.5px;
  background: linear-gradient(90deg, transparent, rgba(248, 198, 142, 0.72), transparent);
  pointer-events: none;
}

.mobile-brand {
  display: none;
  align-items: center;
  gap: 11px;
  margin-bottom: 20px;
  padding-bottom: 16px;
  border-bottom: 1px solid rgba(244, 212, 178, 0.11);
}

.portal-eyebrow {
  position: relative;
  z-index: 2;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  margin-bottom: 18px;
}

.eyebrow-badge {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 4px 10px;
  border-radius: 999px;
  background: rgba(218, 96, 46, 0.16);
  border: 1px solid rgba(235, 128, 74, 0.34);
  font-size: 11.5px;
  font-weight: 600;
  color: #f6ba92;
}

.eyebrow-code {
  font-size: 11px;
  letter-spacing: 0.05em;
  color: #b5a18d;
}

.portal-head {
  position: relative;
  z-index: 2;
  margin-bottom: 24px;
}

.portal-head h2 {
  margin: 0 0 6px;
  font-family: var(--font-serif);
  font-size: 26px;
  font-weight: 700;
  letter-spacing: 0.02em;
  color: #fffbf5;
}

.portal-head p {
  margin: 0;
  font-size: 13px;
  color: #b4a290;
}

.portal-form {
  position: relative;
  z-index: 2;
  display: flex;
  flex-direction: column;
  gap: 18px;
}

.portal-error {
  display: flex;
  align-items: flex-start;
  gap: 9px;
  padding: 11px 14px;
  border-radius: 11px;
  background: rgba(180, 35, 24, 0.2);
  border: 1px solid rgba(242, 108, 96, 0.42);
  color: #ffd5d0;
  font-size: 13px;
  line-height: 1.45;
  animation: errorShake 0.34s ease;
}

.portal-error svg {
  color: #ff8e83;
  flex-shrink: 0;
  margin-top: 2px;
}

.portal-field {
  display: flex;
  flex-direction: column;
  gap: 7px;
}

.label-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.portal-label {
  font-size: 12.5px;
  font-weight: 600;
  color: #dfd0c0;
  letter-spacing: 0.02em;
}

.caps-hint {
  font-size: 11px;
  color: #f3bd68;
  background: rgba(235, 174, 72, 0.14);
  border: 1px solid rgba(235, 174, 72, 0.32);
  padding: 1px 7px;
  border-radius: 999px;
}

.input-shell {
  position: relative;
  display: flex;
  align-items: center;
}

.input-prefix {
  position: absolute;
  left: 14px;
  display: inline-flex;
  align-items: center;
  color: #8f7e6e;
  pointer-events: none;
  transition: color 0.18s ease;
}

.input-shell:focus-within .input-prefix {
  color: #ef9159;
}

.portal-input {
  width: 100%;
  height: 46px;
  padding: 0 14px 0 42px;
  border-radius: 12px;
  border: 1px solid rgba(244, 212, 178, 0.15);
  background: rgba(12, 9, 7, 0.66);
  color: #fff8ee;
  font-size: 14px;
  outline: none;
  box-shadow: inset 0 2px 5px rgba(0, 0, 0, 0.36);
  transition: border-color 0.2s ease, box-shadow 0.2s ease, background 0.2s ease;
}

.portal-input.has-toggle {
  padding-right: 44px;
}

.portal-input::placeholder {
  color: #77685a;
}

.portal-input:hover:not(:disabled) {
  border-color: rgba(244, 212, 178, 0.28);
}

.portal-input:focus {
  border-color: #e27842;
  background: rgba(16, 12, 9, 0.88);
  box-shadow:
    inset 0 2px 4px rgba(0, 0, 0, 0.28),
    0 0 0 3px rgba(226, 120, 66, 0.22),
    0 0 20px rgba(226, 120, 66, 0.14);
}

.portal-input:disabled {
  opacity: 0.6;
  cursor: not-allowed;
}

/* Override browser autofill pale-blue fill to blend seamlessly into obsidian glass */
.portal-input:-webkit-autofill,
.portal-input:-webkit-autofill:hover,
.portal-input:-webkit-autofill:focus,
.portal-input:-webkit-autofill:active {
  -webkit-box-shadow: 0 0 0 1000px #19120d inset !important;
  box-shadow: 0 0 0 1000px #19120d inset !important;
  -webkit-text-fill-color: #fff8ee !important;
  caret-color: #ef9159;
  transition: background-color 99999s ease-in-out 0s;
}

.pwd-toggle {
  position: absolute;
  right: 8px;
  width: 32px;
  height: 32px;
  border: none;
  border-radius: 8px;
  background: transparent;
  color: #8f7e6e;
  display: grid;
  place-items: center;
  cursor: pointer;
  transition: color 0.16s ease, background 0.16s ease;
}

.pwd-toggle:hover:not(:disabled) {
  color: #f3d7ba;
  background: rgba(255, 240, 220, 0.08);
}

.pwd-toggle:focus-visible {
  outline: 2px solid #e27842;
  outline-offset: 1px;
}

/* Magnetic Copper Submit Button */
.portal-submit {
  position: relative;
  margin-top: 6px;
  width: 100%;
  height: 48px;
  border-radius: 12px;
  border: 1px solid rgba(255, 206, 166, 0.3);
  background: linear-gradient(135deg, #de6837 0%, #c14a22 52%, #9d3614 100%);
  color: #fffbf5;
  font-size: 14.5px;
  font-weight: 700;
  letter-spacing: 0.04em;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  cursor: pointer;
  overflow: hidden;
  box-shadow:
    0 12px 28px rgba(186, 68, 28, 0.42),
    inset 0 1px 0 rgba(255, 232, 206, 0.42);
  transition:
    transform 0.18s cubic-bezier(0.22, 1, 0.36, 1),
    box-shadow 0.22s ease,
    filter 0.2s ease;
}

.submit-sheen {
  position: absolute;
  top: 0;
  left: -120%;
  width: 70%;
  height: 100%;
  background: linear-gradient(
    110deg,
    transparent 0%,
    rgba(255, 244, 228, 0.28) 48%,
    transparent 100%
  );
  transform: skewX(-18deg);
  transition: left 0.65s cubic-bezier(0.22, 1, 0.36, 1);
  pointer-events: none;
}

.portal-submit:hover:not(:disabled) {
  transform: translateY(-1.5px);
  filter: brightness(1.06);
  box-shadow:
    0 16px 34px rgba(204, 78, 34, 0.54),
    0 0 22px rgba(235, 122, 66, 0.28),
    inset 0 1px 0 rgba(255, 238, 218, 0.55);
}

.portal-submit:hover:not(:disabled) .submit-sheen {
  left: 145%;
}

.portal-submit:active:not(:disabled) {
  transform: translateY(0);
}

.portal-submit:focus-visible {
  outline: 2px solid #f5be84;
  outline-offset: 2px;
}

.portal-submit:disabled {
  opacity: 0.6;
  cursor: not-allowed;
}

.submit-arrow {
  transition: transform 0.2s ease;
}

.portal-submit:hover:not(:disabled) .submit-arrow {
  transform: translateX(3px);
}

.portal-divider {
  position: relative;
  z-index: 2;
  height: 1px;
  margin: 22px 0 16px;
  background: linear-gradient(90deg, transparent, rgba(244, 212, 178, 0.16), transparent);
}

.portal-foot {
  position: relative;
  z-index: 2;
  margin: 0;
  font-size: 12px;
  line-height: 1.62;
  color: #9e8d7d;
}

.trust-strip {
  position: relative;
  z-index: 2;
  margin-top: 14px;
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 10px;
  font-size: 11px;
  color: #7d6d5e;
  letter-spacing: 0.03em;
}

.trust-strip i {
  width: 3px;
  height: 3px;
  border-radius: 50%;
  background: rgba(236, 152, 92, 0.45);
}

/* ============================================================================
   ENTRANCE CHOREOGRAPHY
   ============================================================================ */
.reveal {
  animation: revealUp 0.68s cubic-bezier(0.16, 1, 0.3, 1) both;
}

.r1 { animation-delay: 0.04s; }
.r2 { animation-delay: 0.12s; }
.r3 { animation-delay: 0.2s; }
.r4 { animation-delay: 0.28s; }
.r5 { animation-delay: 0.36s; }

@keyframes revealUp {
  from {
    opacity: 0;
    transform: translateY(16px);
  }
  to {
    opacity: 1;
    transform: translateY(0);
  }
}

@keyframes errorShake {
  0%, 100% { transform: translateX(0); }
  22% { transform: translateX(-5px); }
  48% { transform: translateX(4px); }
  74% { transform: translateX(-2px); }
}

@media (prefers-reduced-motion: reduce) {
  .reveal {
    animation: none;
  }
  .portal-submit,
  .submit-sheen,
  .pillar-card {
    transition: none;
  }
}

/* ============================================================================
   RESPONSIVE LAYOUT
   ============================================================================ */
@media (max-width: 1120px) {
  .login-stage {
    grid-template-columns: minmax(0, 1.15fr) minmax(356px, 404px);
    gap: 28px;
  }
  .pillar-grid {
    grid-template-columns: 1fr;
    gap: 9px;
  }
  .pillar-card {
    padding: 11px 14px;
  }
}

@media (max-width: 880px) {
  .login-shell {
    align-items: flex-start;
    padding: 24px 16px 36px;
  }
  .login-stage {
    grid-template-columns: 1fr;
    gap: 24px;
    max-width: 460px;
    margin: 0 auto;
  }
  .portal-col {
    order: 1;
  }
  .showcase-col {
    order: 2;
  }
  .brand-bar {
    display: none;
  }
  .mobile-brand {
    display: flex;
  }
  .portal-card {
    padding: 26px 22px 24px;
  }
  .hero-headline {
    font-size: 26px;
  }
}
</style>
