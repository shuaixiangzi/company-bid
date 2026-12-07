<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from 'vue';

interface StarNode {
  x: number;
  y: number;
  vx: number;
  vy: number;
  depth: number;
  radius: number;
  hue: 'copper' | 'gold' | 'ivory';
  phase: number;
}

interface SignalPulse {
  from: number;
  to: number;
  progress: number;
  speed: number;
}

const canvasRef = ref<HTMLCanvasElement | null>(null);

const FRAME_INTERVAL_MS = 42;
let rafId = 0;
let nodes: StarNode[] = [];
let pulses: SignalPulse[] = [];
let width = 0;
let height = 0;
let dpr = 1;
let reducedMotion = false;
let pointer = { x: -9999, y: -9999, active: false };
let smoothPointer = { x: -9999, y: -9999 };
let lastTime = 0;
let lastDraw = 0;
let cleanupFns: Array<() => void> = [];
let haloSprites: Record<StarNode['hue'], HTMLCanvasElement> | null = null;
let pulseSprite: HTMLCanvasElement | null = null;

function createGlowSprite(size: number, stops: Array<[number, string]>): HTMLCanvasElement {
  const sprite = document.createElement('canvas');
  sprite.width = size;
  sprite.height = size;
  const sctx = sprite.getContext('2d');
  if (sctx) {
    const half = size / 2;
    const grad = sctx.createRadialGradient(half, half, 0, half, half, half);
    for (const [offset, color] of stops) grad.addColorStop(offset, color);
    sctx.fillStyle = grad;
    sctx.fillRect(0, 0, size, size);
  }
  return sprite;
}

function ensureSprites() {
  if (haloSprites && pulseSprite) return;
  haloSprites = {
    copper: createGlowSprite(32, [
      [0, 'rgba(232, 114, 62, 0.72)'],
      [1, 'rgba(232, 114, 62, 0)'],
    ]),
    gold: createGlowSprite(32, [
      [0, 'rgba(238, 191, 122, 0.72)'],
      [1, 'rgba(238, 191, 122, 0)'],
    ]),
    ivory: createGlowSprite(32, [
      [0, 'rgba(255, 246, 234, 0.72)'],
      [1, 'rgba(255, 246, 234, 0)'],
    ]),
  };
  pulseSprite = createGlowSprite(24, [
    [0, 'rgba(255, 232, 196, 0.92)'],
    [0.45, 'rgba(232, 118, 62, 0.45)'],
    [1, 'rgba(232, 118, 62, 0)'],
  ]);
}

function seededNodes(w: number, h: number): StarNode[] {
  const count = Math.min(32, Math.max(18, Math.round((w * h) / 56000)));
  const hues: Array<'copper' | 'gold' | 'ivory'> = ['copper', 'gold', 'ivory', 'copper', 'gold'];
  const list: StarNode[] = [];
  for (let i = 0; i < count; i += 1) {
    const depth = 0.45 + ((i * 37) % 100) / 140;
    const angle = ((i * 137.508) % 360) * (Math.PI / 180);
    const speed = (0.09 + ((i * 19) % 10) * 0.014) * depth;
    list.push({
      x: (((i * 73 + 17) % 97) / 97) * w,
      y: (((i * 41 + 29) % 89) / 89) * h,
      vx: Math.cos(angle) * speed,
      vy: Math.sin(angle) * speed,
      depth,
      radius: 1.15 + depth * 1.45,
      hue: hues[i % hues.length],
      phase: (i * 0.85) % (Math.PI * 2),
    });
  }
  return list;
}

function nodeColor(hue: StarNode['hue'], alpha: number): string {
  if (hue === 'copper') return `rgba(232, 114, 62, ${alpha})`;
  if (hue === 'gold') return `rgba(238, 191, 122, ${alpha})`;
  return `rgba(255, 246, 234, ${alpha})`;
}

function resizeCanvas() {
  const canvas = canvasRef.value;
  if (!canvas) return;
  width = window.innerWidth;
  height = window.innerHeight;
  dpr = 1;
  canvas.width = Math.floor(width * dpr);
  canvas.height = Math.floor(height * dpr);
  canvas.style.width = `${width}px`;
  canvas.style.height = `${height}px`;
  nodes = seededNodes(width, height);
  pulses = [];
}

function drawPerspectiveFloor(ctx: CanvasRenderingContext2D, t: number) {
  const horizonY = height * 0.62;
  const vanishX = width * 0.44 + (pointer.active ? (smoothPointer.x - width * 0.5) * 0.04 : 0);
  const floorHeight = height - horizonY;
  if (floorHeight <= 40) return;

  ctx.save();
  const fadeMask = ctx.createLinearGradient(0, horizonY, 0, height);
  fadeMask.addColorStop(0, 'rgba(232, 152, 92, 0)');
  fadeMask.addColorStop(0.28, 'rgba(232, 152, 92, 0.065)');
  fadeMask.addColorStop(1, 'rgba(232, 152, 92, 0.14)');
  ctx.strokeStyle = fadeMask;
  ctx.lineWidth = 1;

  // Radial drafting meridians
  const rays = 14;
  for (let i = -rays; i <= rays; i += 1) {
    const spread = (i / rays) * width * 1.45;
    ctx.beginPath();
    ctx.moveTo(vanishX + spread * 0.06, horizonY);
    ctx.lineTo(vanishX + spread, height + 24);
    ctx.stroke();
  }

  // Advancing horizontal depth parallels
  const rows = 9;
  const shift = reducedMotion ? 0 : (t * 0.00018) % 1;
  for (let r = 0; r < rows; r += 1) {
    const u = (r + shift) / rows;
    const eased = u * u * u;
    const y = horizonY + eased * floorHeight;
    const alpha = Math.min(0.14, eased * 0.17);
    ctx.strokeStyle = `rgba(236, 178, 118, ${alpha})`;
    ctx.beginPath();
    ctx.moveTo(0, y);
    ctx.lineTo(width, y);
    ctx.stroke();
  }
  ctx.restore();
}

function drawFrame(now: number) {
  if (!reducedMotion && lastDraw && now - lastDraw < FRAME_INTERVAL_MS) {
    rafId = window.requestAnimationFrame(drawFrame);
    return;
  }
  lastDraw = now;

  const canvas = canvasRef.value;
  if (!canvas) return;
  const ctx = canvas.getContext('2d');
  if (!ctx) return;

  ensureSprites();
  const dt = lastTime ? Math.min(50, now - lastTime) : FRAME_INTERVAL_MS;
  lastTime = now;

  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, width, height);

  // Smoothly lerp pointer position
  if (pointer.active) {
    if (smoothPointer.x < -1000) {
      smoothPointer.x = pointer.x;
      smoothPointer.y = pointer.y;
    } else {
      smoothPointer.x += (pointer.x - smoothPointer.x) * 0.11;
      smoothPointer.y += (pointer.y - smoothPointer.y) * 0.11;
    }
  }

  // Subtle architectural drafting floor
  drawPerspectiveFloor(ctx, now);

  // Volumetric cursor aura
  if (pointer.active && smoothPointer.x > -500) {
    const aura = ctx.createRadialGradient(
      smoothPointer.x,
      smoothPointer.y,
      0,
      smoothPointer.x,
      smoothPointer.y,
      260,
    );
    aura.addColorStop(0, 'rgba(226, 118, 62, 0.14)');
    aura.addColorStop(0.45, 'rgba(232, 176, 108, 0.055)');
    aura.addColorStop(1, 'rgba(226, 118, 62, 0)');
    ctx.fillStyle = aura;
    ctx.fillRect(smoothPointer.x - 260, smoothPointer.y - 260, 520, 520);
  }

  // Update node positions
  if (!reducedMotion) {
    const step = dt / 16;
    for (const node of nodes) {
      node.x += node.vx * step;
      node.y += node.vy * step;
      if (node.x < -28) node.x = width + 28;
      if (node.x > width + 28) node.x = -28;
      if (node.y < -28) node.y = height + 28;
      if (node.y > height + 28) node.y = -28;
    }
  }

  // Constellation edges
  const linkDist = Math.min(185, Math.max(130, width * 0.115));
  const linkDistSq = linkDist * linkDist;
  const activePairs: Array<[number, number]> = [];

  ctx.lineWidth = 0.85;
  for (let i = 0; i < nodes.length; i += 1) {
    const a = nodes[i];
    for (let j = i + 1; j < nodes.length; j += 1) {
      const b = nodes[j];
      const dx = a.x - b.x;
      const dy = a.y - b.y;
      const distSq = dx * dx + dy * dy;
      if (distSq < linkDistSq) {
        const dist = Math.sqrt(distSq);
        const strength = 1 - dist / linkDist;
        let boost = 0;
        if (pointer.active) {
          const midX = (a.x + b.x) * 0.5;
          const midY = (a.y + b.y) * 0.5;
          const pd = Math.hypot(midX - smoothPointer.x, midY - smoothPointer.y);
          if (pd < 240) boost = (1 - pd / 240) * 0.22;
        }
        const alpha = strength * 0.21 + boost;
        ctx.strokeStyle = `rgba(238, 174, 114, ${alpha})`;
        ctx.beginPath();
        ctx.moveTo(a.x, a.y);
        ctx.lineTo(b.x, b.y);
        ctx.stroke();

        if (strength > 0.35 && activePairs.length < 36) {
          activePairs.push([i, j]);
        }
      }
    }

    // Gossamer cursor threads to closest nodes
    if (pointer.active && smoothPointer.x > -500) {
      const pdx = a.x - smoothPointer.x;
      const pdy = a.y - smoothPointer.y;
      const pDist = Math.hypot(pdx, pdy);
      if (pDist < 180) {
        const s = 1 - pDist / 180;
        ctx.strokeStyle = `rgba(238, 134, 76, ${s * 0.28})`;
        ctx.beginPath();
        ctx.moveTo(a.x, a.y);
        ctx.lineTo(smoothPointer.x, smoothPointer.y);
        ctx.stroke();
      }
    }
  }

  // Spawn & animate traveling signal pulses
  if (!reducedMotion && activePairs.length > 0 && pulses.length < 7 && Math.random() < 0.055) {
    const [from, to] = activePairs[Math.floor(Math.random() * activePairs.length)];
    pulses.push({
      from,
      to,
      progress: 0,
      speed: 0.008 + Math.random() * 0.01,
    });
  }

  for (let i = pulses.length - 1; i >= 0; i -= 1) {
    const p = pulses[i];
    const a = nodes[p.from];
    const b = nodes[p.to];
    if (!a || !b) {
      pulses.splice(i, 1);
      continue;
    }
    const dx = b.x - a.x;
    const dy = b.y - a.y;
    if (dx * dx + dy * dy > linkDistSq * 1.4 || p.progress >= 1) {
      pulses.splice(i, 1);
      continue;
    }
    const px = a.x + dx * p.progress;
    const py = a.y + dy * p.progress;
    if (pulseSprite) {
      ctx.drawImage(pulseSprite, px - 9, py - 9, 18, 18);
    }

    p.progress += p.speed * (dt / 16);
  }

  // Render luminous nodes using cached offscreen sprites
  for (const node of nodes) {
    const twinkle = reducedMotion ? 0.78 : 0.62 + 0.38 * Math.sin(now * 0.0014 + node.phase);
    let proxBoost = 0;
    if (pointer.active) {
      const pd = Math.hypot(node.x - smoothPointer.x, node.y - smoothPointer.y);
      if (pd < 210) proxBoost = (1 - pd / 210) * 0.45;
    }

    const r = node.radius + proxBoost * 1.6;
    const sprite = haloSprites?.[node.hue];
    if (sprite) {
      const haloR = r * 4.2;
      ctx.save();
      ctx.globalAlpha = Math.min(1, (0.65 + proxBoost * 0.4) * twinkle);
      ctx.drawImage(sprite, node.x - haloR, node.y - haloR, haloR * 2, haloR * 2);
      ctx.restore();
    }

    ctx.fillStyle = nodeColor(node.hue, Math.min(0.95, (0.68 + proxBoost * 0.35) * twinkle));
    ctx.beginPath();
    ctx.arc(node.x, node.y, r, 0, Math.PI * 2);
    ctx.fill();
  }

  if (!reducedMotion) {
    rafId = window.requestAnimationFrame(drawFrame);
  }
}

onMounted(() => {
  const media = window.matchMedia('(prefers-reduced-motion: reduce)');
  reducedMotion = media.matches;

  resizeCanvas();

  const onResize = () => {
    resizeCanvas();
    if (reducedMotion) drawFrame(performance.now());
  };
  const onPointerMove = (e: PointerEvent) => {
    pointer.x = e.clientX;
    pointer.y = e.clientY;
    pointer.active = true;
  };
  const onPointerLeave = () => {
    pointer.active = false;
  };
  const onVisibility = () => {
    if (document.hidden) {
      if (rafId) {
        window.cancelAnimationFrame(rafId);
        rafId = 0;
      }
    } else if (!reducedMotion && !rafId) {
      lastTime = 0;
      rafId = window.requestAnimationFrame(drawFrame);
    }
  };
  const onMotionChange = (e: MediaQueryListEvent) => {
    reducedMotion = e.matches;
    if (reducedMotion && rafId) {
      window.cancelAnimationFrame(rafId);
      rafId = 0;
      drawFrame(performance.now());
    } else if (!reducedMotion && !rafId) {
      lastTime = 0;
      rafId = window.requestAnimationFrame(drawFrame);
    }
  };

  window.addEventListener('resize', onResize, { passive: true });
  window.addEventListener('pointermove', onPointerMove, { passive: true });
  window.addEventListener('pointerleave', onPointerLeave, { passive: true });
  document.addEventListener('visibilitychange', onVisibility);
  if (typeof media.addEventListener === 'function') {
    media.addEventListener('change', onMotionChange);
  }

  cleanupFns = [
    () => window.removeEventListener('resize', onResize),
    () => window.removeEventListener('pointermove', onPointerMove),
    () => window.removeEventListener('pointerleave', onPointerLeave),
    () => document.removeEventListener('visibilitychange', onVisibility),
    () => {
      if (typeof media.removeEventListener === 'function') {
        media.removeEventListener('change', onMotionChange);
      }
    },
  ];

  drawFrame(performance.now());
});

onBeforeUnmount(() => {
  if (rafId) {
    window.cancelAnimationFrame(rafId);
    rafId = 0;
  }
  for (const fn of cleanupFns) fn();
  cleanupFns = [];
});
</script>

<template>
  <div class="kinetic-backdrop" aria-hidden="true">
    <!-- Deep volumetric lighting orbs -->
    <div class="aurora-orb orb-copper" />
    <div class="aurora-orb orb-champagne" />
    <div class="aurora-orb orb-ember" />

    <!-- Fine architectural blueprint grid -->
    <div class="drafting-grid" />

    <!-- Interactive kinetic canvas -->
    <canvas ref="canvasRef" class="kinetic-canvas" />

    <!-- Diagonal sculptural light beam -->
    <div class="meridian-beam" />

    <div class="stage-frame-corners">
      <span class="corner tl" />
      <span class="corner tr" />
      <span class="corner bl" />
      <span class="corner br" />
    </div>
  </div>
</template>

<style scoped>
.kinetic-backdrop {
  position: fixed;
  inset: 0;
  z-index: 0;
  overflow: hidden;
  pointer-events: none;
  background:
    radial-gradient(ellipse 80% 70% at 18% 22%, #2b1d14 0%, #16100c 52%, #0c0907 100%);
}

.aurora-orb {
  position: absolute;
  border-radius: 999px;
}

.orb-copper {
  width: 760px;
  height: 660px;
  top: -190px;
  left: -130px;
  background: radial-gradient(circle, rgba(214, 91, 44, 0.26) 0%, rgba(168, 62, 26, 0.1) 42%, transparent 72%);
  animation: orbFloatA 18s ease-in-out infinite alternate;
}

.orb-champagne {
  width: 740px;
  height: 740px;
  top: 4%;
  right: -2%;
  background: radial-gradient(circle, rgba(238, 182, 110, 0.2) 0%, rgba(206, 112, 54, 0.08) 44%, transparent 74%);
  animation: orbFloatB 22s ease-in-out infinite alternate;
}

.orb-ember {
  width: 800px;
  height: 500px;
  bottom: -200px;
  left: 24%;
  background: radial-gradient(circle, rgba(198, 78, 36, 0.19) 0%, rgba(124, 46, 20, 0.06) 46%, transparent 75%);
  animation: orbFloatC 20s ease-in-out infinite alternate;
}

.drafting-grid {
  position: absolute;
  inset: 0;
  background-image:
    linear-gradient(rgba(248, 224, 194, 0.032) 1px, transparent 1px),
    linear-gradient(90deg, rgba(248, 224, 194, 0.032) 1px, transparent 1px);
  background-size: 56px 56px;
  mask-image: radial-gradient(ellipse 92% 86% at 50% 44%, rgba(0, 0, 0, 0.95) 0%, rgba(0, 0, 0, 0.25) 75%, transparent 100%);
  -webkit-mask-image: radial-gradient(ellipse 92% 86% at 50% 44%, rgba(0, 0, 0, 0.95) 0%, rgba(0, 0, 0, 0.25) 75%, transparent 100%);
}

.kinetic-canvas {
  position: absolute;
  inset: 0;
  display: block;
}

.meridian-beam {
  position: absolute;
  inset: -25%;
  background: linear-gradient(
    118deg,
    transparent 38%,
    rgba(235, 148, 86, 0.032) 48%,
    rgba(246, 206, 148, 0.055) 50%,
    rgba(235, 148, 86, 0.025) 52%,
    transparent 62%
  );
  transform: translateX(-8%);
  animation: beamSweep 16s ease-in-out infinite alternate;
}

.grain-layer {
  position: absolute;
  inset: 0;
  mix-blend-mode: overlay;
}

.stage-frame-corners {
  position: absolute;
  inset: 18px;
}

.corner {
  position: absolute;
  width: 18px;
  height: 18px;
  border-color: rgba(240, 196, 144, 0.22);
  border-style: solid;
  border-width: 0;
}

.corner.tl {
  top: 0;
  left: 0;
  border-top-width: 1px;
  border-left-width: 1px;
}

.corner.tr {
  top: 0;
  right: 0;
  border-top-width: 1px;
  border-right-width: 1px;
}

.corner.bl {
  bottom: 0;
  left: 0;
  border-bottom-width: 1px;
  border-left-width: 1px;
}

.corner.br {
  bottom: 0;
  right: 0;
  border-bottom-width: 1px;
  border-right-width: 1px;
}

@keyframes orbFloatA {
  0% {
    transform: translate3d(0, 0, 0) scale(1);
    opacity: 0.85;
  }
  100% {
    transform: translate3d(58px, 42px, 0) scale(1.1);
    opacity: 1;
  }
}

@keyframes orbFloatB {
  0% {
    transform: translate3d(0, 0, 0) scale(1);
    opacity: 0.78;
  }
  100% {
    transform: translate3d(-44px, 52px, 0) scale(1.08);
    opacity: 1;
  }
}

@keyframes orbFloatC {
  0% {
    transform: translate3d(-24px, 0, 0) scale(0.96);
    opacity: 0.75;
  }
  100% {
    transform: translate3d(42px, -30px, 0) scale(1.08);
    opacity: 1;
  }
}

@keyframes beamSweep {
  0% {
    transform: translateX(-10%) rotate(-1deg);
  }
  100% {
    transform: translateX(8%) rotate(1deg);
  }
}

@media (prefers-reduced-motion: reduce) {
  .aurora-orb,
  .meridian-beam {
    animation: none;
  }
}

@media (max-width: 760px) {
  .stage-frame-corners {
    inset: 10px;
  }
}
</style>
