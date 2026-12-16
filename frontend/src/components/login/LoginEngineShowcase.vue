<script setup lang="ts">
import { computed, onBeforeUnmount, ref } from 'vue';
import Icon from '@/components/Icon.vue';

const props = defineProps<{
  activePillar: number;
}>();

const emit = defineEmits<{
  (event: 'select-pillar', index: number): void;
}>();

const stageRef = ref<HTMLElement | null>(null);
const tiltX = ref(0);
const tiltY = ref(0);
const sheenX = ref(50);
const sheenY = ref(30);

const stageTransform = computed(() => ({
  transform: `perspective(1200px) rotateX(${tiltX.value.toFixed(2)}deg) rotateY(${tiltY.value.toFixed(2)}deg)`,
  '--sheen-x': `${sheenX.value}%`,
  '--sheen-y': `${sheenY.value}%`,
}));

let moveRaf = 0;

function handlePointerMove(e: PointerEvent) {
  if (moveRaf) return;
  const clientX = e.clientX;
  const clientY = e.clientY;
  moveRaf = window.requestAnimationFrame(() => {
    moveRaf = 0;
    const el = stageRef.value;
    if (!el) return;
    const rect = el.getBoundingClientRect();
    const nx = (clientX - rect.left) / rect.width;
    const ny = (clientY - rect.top) / rect.height;
    tiltY.value = (nx - 0.5) * 6.5;
    tiltX.value = (0.5 - ny) * 5.2;
    sheenX.value = Math.round(nx * 100);
    sheenY.value = Math.round(ny * 100);
  });
}

function handlePointerLeave() {
  if (moveRaf) {
    window.cancelAnimationFrame(moveRaf);
    moveRaf = 0;
  }
  tiltX.value = 0;
  tiltY.value = 0;
  sheenX.value = 50;
  sheenY.value = 30;
}

onBeforeUnmount(() => {
  if (moveRaf) {
    window.cancelAnimationFrame(moveRaf);
    moveRaf = 0;
  }
});

const isAuditActive = computed(() => props.activePillar === 0);
const isProofActive = computed(() => props.activePillar === 1);
const isDeepActive = computed(() => props.activePillar === 2);
</script>

<template>
  <div
    ref="stageRef"
    class="engine-stage"
    :style="stageTransform"
    @pointermove="handlePointerMove"
    @pointerleave="handlePointerLeave"
  >
    <div class="stage-specular" aria-hidden="true" />

    <!-- Top Architectural Telemetry Ribbon -->
    <div class="stage-bar">
      <div class="bar-left">
        <span class="pulse-beacon" aria-hidden="true" />
        <span class="bar-label">成品审标 · 编标双引擎视图</span>
      </div>
      <div class="bar-tags">
        <span class="bar-chip mono">DOCX / 扫描 PDF</span>
        <span class="bar-sep" aria-hidden="true">→</span>
        <span class="bar-chip mono">审标报告 · 交标件</span>
      </div>
    </div>

    <!-- 5-Column Self-Aligning Blueprint Flow -->
    <div class="blueprint-grid">
      <!-- Column 1: Frozen Sources -->
      <div class="flow-col">
        <div
          class="node-card node-tender"
          :class="{ active: isAuditActive }"
          @mouseenter="emit('select-pillar', 0)"
        >
          <div class="node-head">
            <span class="node-icon copper">
              <Icon name="file" :size="13" />
            </span>
            <div class="node-meta">
              <div class="node-title">成品标书 / 招标原件</div>
              <div class="node-sub">Word · 盖章扫描 PDF</div>
            </div>
          </div>

          <div class="scan-preview" aria-hidden="true">
            <div class="scan-beam" />
            <div class="doc-lines">
              <span class="dline w82 accent" />
              <span class="dline w64" />
              <div class="mini-table">
                <span /><span /><span />
                <span /><span /><span />
              </div>
              <span class="dline w74" />
            </div>
          </div>
        </div>

        <div
          class="node-card node-archive"
          :class="{ active: isProofActive }"
          @mouseenter="emit('select-pillar', 1)"
        >
          <div class="node-head">
            <span class="node-icon gold">
              <Icon name="library" :size="13" />
            </span>
            <div class="node-meta">
              <div class="node-title">OCR 证明 · 可选档案</div>
              <div class="node-sub">免建库直读 · 资料可共用</div>
            </div>
          </div>

          <div class="vault-chips">
            <span class="vchip">业绩</span>
            <span class="vchip">证照</span>
            <span class="vchip">社保</span>
            <span class="vchip">信誉</span>
          </div>
        </div>
      </div>

      <!-- Column 2: Precision Fiber Filaments (Inputs -> Core) -->
      <div class="connector-col" aria-hidden="true">
        <svg class="filament-svg" viewBox="0 0 48 200" preserveAspectRatio="none">
          <path class="wire-base" d="M 0 50 C 24 50, 24 100, 48 100" />
          <path class="wire-base" d="M 0 150 C 24 150, 24 100, 48 100" />
          <path
            class="wire-flow flow-a"
            :class="{ lit: isAuditActive || isDeepActive }"
            d="M 0 50 C 24 50, 24 100, 48 100"
          />
          <path
            class="wire-flow flow-b"
            :class="{ lit: isProofActive || isDeepActive }"
            d="M 0 150 C 24 150, 24 100, 48 100"
          />
        </svg>
      </div>

      <!-- Column 3: Sculpted Central Core -->
      <div class="core-col">
        <div
          class="core-wrap"
          :class="{ active: isDeepActive }"
          @mouseenter="emit('select-pillar', 2)"
        >
          <div class="core-emblem">
            <svg class="core-rings" viewBox="0 0 120 120" aria-hidden="true">
              <circle class="ring-outer" cx="60" cy="60" r="52" />
              <circle class="ring-mid" cx="60" cy="60" r="41" />
              <circle class="ring-inner" cx="60" cy="60" r="30" />
            </svg>
            <div class="core-badge">
              <Icon name="shield" :size="19" />
            </div>
          </div>
          <div class="core-caption">
            <span class="core-name">红线护栏</span>
            <span class="core-note">脱敏复核</span>
          </div>
        </div>
      </div>

      <!-- Column 4: Precision Fiber Filaments (Core -> Outputs) -->
      <div class="connector-col" aria-hidden="true">
        <svg class="filament-svg" viewBox="0 0 48 200" preserveAspectRatio="none">
          <path class="wire-base" d="M 0 100 C 24 100, 24 50, 48 50" />
          <path class="wire-base" d="M 0 100 C 24 100, 24 150, 48 150" />
          <path
            class="wire-flow flow-c"
            :class="{ lit: isAuditActive || isProofActive }"
            d="M 0 100 C 24 100, 24 50, 48 50"
          />
          <path
            class="wire-flow flow-d"
            :class="{ lit: isAuditActive || isDeepActive }"
            d="M 0 100 C 24 100, 24 150, 48 150"
          />
        </svg>
      </div>

      <!-- Column 5: Dual Verified Deliverables -->
      <div class="flow-col">
        <div
          class="node-card node-output primary"
          :class="{ active: isAuditActive || isProofActive }"
          @mouseenter="emit('select-pillar', 1)"
        >
          <div class="node-head">
            <span class="doc-pill mono">AUDIT</span>
            <div class="node-meta">
              <div class="node-title">红线与业绩审标报告</div>
              <div class="node-sub">11 项排雷 · 5 维 AI 深审</div>
            </div>
          </div>

          <div class="output-checks">
            <span class="ocheck"><i class="dot ok" />业绩初筛</span>
            <span class="ocheck"><i class="dot ok" />过期预警</span>
          </div>
        </div>

        <div
          class="node-card node-output risk"
          :class="{ active: isAuditActive || isDeepActive }"
          @mouseenter="emit('select-pillar', 2)"
        >
          <div class="node-head">
            <span class="doc-pill amber mono">WPS</span>
            <div class="node-meta">
              <div class="node-title">刷目录交标件 / 编标初稿</div>
              <div class="node-sub">真 WPS 刷域 · 版本留痕</div>
            </div>
          </div>

          <div class="output-checks">
            <span class="ocheck"><i class="dot warn" />域错实查</span>
            <span class="ocheck"><i class="dot warn" />线下核签</span>
          </div>
        </div>
      </div>
    </div>

    <!-- Bottom Guardrail Strip -->
    <div class="stage-foot">
      <span class="foot-item">
        <Icon name="check" :size="12" />
        零档案库即可审标
      </span>
      <span class="foot-dot" aria-hidden="true" />
      <span class="foot-item">
        <Icon name="check" :size="12" />
        报价与敏感信息自动脱敏
      </span>
      <span class="foot-dot" aria-hidden="true" />
      <span class="foot-item">
        <Icon name="check" :size="12" />
        审标修订版本完整留存
      </span>
    </div>
  </div>
</template>

<style scoped>
.engine-stage {
  position: relative;
  border-radius: 18px;
  padding: 14px 17px 12px;
  background: linear-gradient(155deg, rgba(33, 24, 18, 0.92) 0%, rgba(19, 14, 10, 0.96) 100%);
  border: 1px solid rgba(244, 206, 166, 0.14);
  box-shadow:
    0 24px 56px rgba(0, 0, 0, 0.45),
    inset 0 1px 0 rgba(255, 240, 220, 0.12);
  transition: transform 0.22s cubic-bezier(0.22, 1, 0.36, 1), border-color 0.25s ease;
  overflow: hidden;
  transform-style: preserve-3d;
}

.engine-stage:hover {
  border-color: rgba(235, 156, 98, 0.28);
}

.stage-specular {
  position: absolute;
  inset: 0;
  pointer-events: none;
  background: radial-gradient(
    420px circle at var(--sheen-x, 50%) var(--sheen-y, 30%),
    rgba(242, 178, 120, 0.11),
    transparent 62%
  );
  transition: opacity 0.25s ease;
}

.stage-bar {
  position: relative;
  z-index: 2;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding-bottom: 10px;
  margin-bottom: 12px;
  border-bottom: 1px solid rgba(244, 212, 178, 0.09);
}

.bar-left {
  display: inline-flex;
  align-items: center;
  gap: 8px;
}

.pulse-beacon {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: #eb7e48;
  box-shadow: 0 0 0 0 rgba(235, 126, 72, 0.65);
  animation: beaconPulse 2.6s ease-out infinite;
}

.bar-label {
  font-size: 12px;
  font-weight: 600;
  letter-spacing: 0.04em;
  color: #e8dacb;
}

.bar-tags {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}

.bar-chip {
  font-size: 10.5px;
  padding: 2px 7px;
  border-radius: 5px;
  background: rgba(255, 240, 220, 0.06);
  border: 1px solid rgba(244, 206, 166, 0.14);
  color: #d9c3ac;
  letter-spacing: 0.03em;
}

.bar-sep {
  color: #c86f42;
  font-size: 11px;
}

/* 5-Column Self-Aligning Architecture */
.blueprint-grid {
  position: relative;
  z-index: 2;
  display: grid;
  grid-template-columns: minmax(0, 1fr) 36px 96px 36px minmax(0, 1fr);
  align-items: stretch;
  min-height: 164px;
}

.flow-col {
  display: grid;
  grid-template-rows: 1fr 1fr;
  gap: 10px;
}

.node-card {
  position: relative;
  border-radius: 12px;
  padding: 10px 12px;
  background: rgba(18, 13, 10, 0.72);
  border: 1px solid rgba(244, 212, 178, 0.11);
  display: flex;
  flex-direction: column;
  justify-content: space-between;
  gap: 8px;
  transition:
    border-color 0.25s ease,
    background 0.25s ease,
    box-shadow 0.25s ease,
    transform 0.25s ease;
  overflow: hidden;
}

.node-card::before {
  content: '';
  position: absolute;
  inset: 0 0 auto 0;
  height: 1px;
  background: linear-gradient(90deg, transparent, rgba(245, 204, 156, 0.32), transparent);
  opacity: 0;
  transition: opacity 0.25s ease;
}

.node-card:hover,
.node-card.active {
  border-color: rgba(235, 136, 78, 0.52);
  background: rgba(34, 23, 16, 0.9);
  box-shadow:
    0 10px 26px rgba(0, 0, 0, 0.34),
    0 0 22px rgba(214, 91, 44, 0.16);
  transform: translateY(-1px);
}

.node-card:hover::before,
.node-card.active::before {
  opacity: 1;
}

.node-head {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}

.node-icon {
  width: 26px;
  height: 26px;
  border-radius: 7px;
  display: grid;
  place-items: center;
  flex-shrink: 0;
}

.node-icon.copper {
  background: rgba(214, 91, 44, 0.2);
  border: 1px solid rgba(232, 122, 72, 0.42);
  color: #f49b6c;
}

.node-icon.gold {
  background: rgba(226, 174, 102, 0.16);
  border: 1px solid rgba(236, 190, 124, 0.36);
  color: #f0cb8d;
}

.doc-pill {
  font-size: 9.5px;
  font-weight: 700;
  letter-spacing: 0.05em;
  padding: 4px 6px;
  border-radius: 6px;
  background: linear-gradient(135deg, rgba(216, 98, 48, 0.3), rgba(164, 62, 26, 0.32));
  border: 1px solid rgba(238, 136, 84, 0.48);
  color: #ffd8be;
  flex-shrink: 0;
}

.doc-pill.amber {
  background: linear-gradient(135deg, rgba(224, 168, 86, 0.26), rgba(176, 114, 34, 0.26));
  border-color: rgba(238, 194, 120, 0.45);
  color: #fce2b6;
}

.node-meta {
  min-width: 0;
}

.node-title {
  font-size: 12px;
  font-weight: 600;
  color: #fff6ea;
  line-height: 1.25;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.node-sub {
  font-size: 10.5px;
  color: #aa9886;
  margin-top: 1px;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

/* Mini Tender Scan Preview */
.scan-preview {
  position: relative;
  border-radius: 7px;
  padding: 6px 8px;
  background: rgba(255, 245, 232, 0.035);
  border: 1px solid rgba(255, 240, 220, 0.06);
  overflow: hidden;
}

.scan-beam {
  position: absolute;
  left: 0;
  right: 0;
  height: 14px;
  top: -14px;
  background: linear-gradient(
    180deg,
    transparent 0%,
    rgba(235, 126, 72, 0.34) 75%,
    rgba(255, 216, 174, 0.8) 100%
  );
  animation: laserScan 3.4s cubic-bezier(0.4, 0, 0.2, 1) infinite;
}

.doc-lines {
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.dline {
  display: block;
  height: 3px;
  border-radius: 2px;
  background: rgba(244, 220, 194, 0.18);
}

.dline.accent {
  background: rgba(236, 142, 86, 0.58);
}

.dline.w82 { width: 82%; }
.dline.w74 { width: 74%; }
.dline.w64 { width: 64%; }

.mini-table {
  display: grid;
  grid-template-columns: repeat(3, 1fr);
  gap: 2px;
  margin: 1px 0;
}

.mini-table span {
  height: 4px;
  border-radius: 1px;
  background: rgba(244, 214, 180, 0.14);
}

/* Vault Chips */
.vault-chips {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 4px;
}

.vchip {
  text-align: center;
  font-size: 10.5px;
  padding: 3px 2px;
  border-radius: 5px;
  background: rgba(244, 210, 170, 0.065);
  border: 1px solid rgba(244, 210, 170, 0.13);
  color: #e4cfb8;
}

/* Output Check Tags */
.output-checks {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.ocheck {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  font-size: 10.5px;
  color: #d6c3b0;
}

.dot {
  width: 5px;
  height: 5px;
  border-radius: 50%;
  display: inline-block;
}

.dot.ok {
  background: #5ec98f;
  box-shadow: 0 0 8px rgba(94, 201, 143, 0.65);
}

.dot.warn {
  background: #efb354;
  box-shadow: 0 0 8px rgba(239, 179, 84, 0.65);
}

/* SVG Fiber Connectors */
.connector-col {
  display: flex;
  align-items: stretch;
}

.filament-svg {
  width: 100%;
  height: 100%;
  overflow: visible;
}

.wire-base {
  fill: none;
  stroke: rgba(240, 198, 152, 0.18);
  stroke-width: 1.5;
  vector-effect: non-scaling-stroke;
}

.wire-flow {
  fill: none;
  stroke: #ea884d;
  stroke-width: 2;
  stroke-linecap: round;
  stroke-dasharray: 16 84;
  vector-effect: non-scaling-stroke;
  filter: drop-shadow(0 0 5px rgba(234, 136, 77, 0.8));
  opacity: 0.72;
  transition: stroke 0.25s ease, opacity 0.25s ease;
}

.wire-flow.lit {
  stroke: #ffd09b;
  opacity: 1;
}

.flow-a { animation: wireStream 2.8s linear infinite; }
.flow-b { animation: wireStream 3.2s linear infinite -1.1s; }
.flow-c { animation: wireStream 2.6s linear infinite -0.6s; }
.flow-d { animation: wireStream 3.0s linear infinite -1.8s; }

/* Sculpted Central Core */
.core-col {
  display: grid;
  place-items: center;
}

.core-wrap {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 9px;
  transition: transform 0.3s ease;
}

.core-wrap.active,
.core-wrap:hover {
  transform: scale(1.04);
}

.core-emblem {
  position: relative;
  width: 82px;
  height: 82px;
  display: grid;
  place-items: center;
  border-radius: 50%;
}

.core-rings {
  position: absolute;
  inset: -4px;
  width: calc(100% + 8px);
  height: calc(100% + 8px);
}

.ring-outer {
  fill: none;
  stroke: rgba(236, 154, 94, 0.32);
  stroke-width: 1;
  stroke-dasharray: 4 6;
  transform-origin: 60px 60px;
  animation: spinSlow 24s linear infinite;
}

.ring-mid {
  fill: none;
  stroke: rgba(244, 200, 146, 0.42);
  stroke-width: 1.2;
  stroke-dasharray: 28 16 8 16;
  transform-origin: 60px 60px;
  animation: spinReverse 16s linear infinite;
}

.ring-inner {
  fill: rgba(214, 92, 44, 0.14);
  stroke: rgba(238, 138, 82, 0.58);
  stroke-width: 1.25;
}

.core-badge {
  position: relative;
  z-index: 2;
  width: 40px;
  height: 40px;
  border-radius: 50%;
  background: linear-gradient(145deg, #de6b3a 0%, #9b3716 100%);
  color: #fff9f0;
  display: grid;
  place-items: center;
  box-shadow:
    0 0 26px rgba(218, 96, 46, 0.52),
    inset 0 1px 2px rgba(255, 232, 204, 0.55);
}

.core-caption {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 1px;
  white-space: nowrap;
}

.core-name {
  font-size: 11px;
  font-weight: 600;
  color: #f4dec6;
  line-height: 1.15;
}

.core-note {
  font-size: 9.5px;
  color: #a6927f;
}

/* Bottom Guardrail Strip */
.stage-foot {
  position: relative;
  z-index: 2;
  display: flex;
  align-items: center;
  justify-content: center;
  flex-wrap: wrap;
  gap: 10px;
  margin-top: 13px;
  padding-top: 10px;
  border-top: 1px solid rgba(244, 212, 178, 0.08);
}

.foot-item {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-size: 11px;
  color: #c2b09e;
}

.foot-item svg {
  color: #e68c54;
}

.foot-dot {
  width: 3px;
  height: 3px;
  border-radius: 50%;
  background: rgba(240, 198, 152, 0.28);
}

@keyframes beaconPulse {
  0% { box-shadow: 0 0 0 0 rgba(235, 126, 72, 0.65); }
  70% { box-shadow: 0 0 0 7px rgba(235, 126, 72, 0); }
  100% { box-shadow: 0 0 0 0 rgba(235, 126, 72, 0); }
}

@keyframes laserScan {
  0% { transform: translateY(0); opacity: 0; }
  12% { opacity: 1; }
  85% { opacity: 1; }
  100% { transform: translateY(48px); opacity: 0; }
}

@keyframes wireStream {
  0% { stroke-dashoffset: 100; }
  100% { stroke-dashoffset: 0; }
}

@keyframes spinSlow {
  from { transform: rotate(0deg); }
  to { transform: rotate(360deg); }
}

@keyframes spinReverse {
  from { transform: rotate(360deg); }
  to { transform: rotate(0deg); }
}

@media (prefers-reduced-motion: reduce) {
  .pulse-beacon,
  .scan-beam,
  .wire-flow,
  .ring-outer,
  .ring-mid {
    animation: none;
  }
}

@media (max-width: 640px) {
  .blueprint-grid {
    grid-template-columns: 1fr;
    gap: 12px;
  }
  .connector-col,
  .core-col {
    display: none;
  }
  .stage-foot {
    margin-top: 12px;
  }
}
</style>
