<script setup lang="ts">
import { ref } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import { ApiError } from '@/api/client';
import { useAuth } from '@/stores/auth';
import Icon from '@/components/Icon.vue';

const route = useRoute();
const router = useRouter();
const { login } = useAuth();

const username = ref('');
const password = ref('');
const submitting = ref(false);
const errorMsg = ref('');

async function handleSubmit() {
  errorMsg.value = '';
  if (!username.value.trim() || !password.value) {
    errorMsg.value = '请输入用户名和密码。';
    return;
  }
  submitting.value = true;
  try {
    await login(username.value.trim(), password.value);
    const redirect = typeof route.query.redirect === 'string' ? route.query.redirect : '/projects';
    const safeTarget = redirect.startsWith('/') && !redirect.startsWith('//') ? redirect : '/projects';
    await router.replace(safeTarget);
  } catch (err) {
    errorMsg.value = err instanceof ApiError ? err.message : '登录失败，请稍后重试。';
  } finally {
    submitting.value = false;
  }
}
</script>

<template>
  <div class="login-page">
    <aside class="login-aside">
      <div class="login-grid-bg" aria-hidden="true" />
      <div class="login-aside-content">
        <div class="login-brand-row">
          <div class="brand-badge" aria-hidden="true">
            <Icon name="file" :size="19" />
          </div>
          <div>
            <div class="brand-name">标书制作工作台</div>
            <div class="brand-sub">商务半成品内部生产系统</div>
          </div>
        </div>

        <h1 class="login-headline">
          上传招标原件，<br />直接输出可线下定稿的<br />商务两件套
        </h1>
        <p class="lead">
          严格依据公司真实套包档案与招标文件原表格式自动组装商务标半成品，所有缺项、待填槽位与废标风险显式列出，不编造事实、不替代线下最终核签。
        </p>

        <div class="pillar-list">
          <div class="pillar-item">
            <div class="pillar-title">固定两件套交付</div>
            <div class="pillar-desc">每次制作同步输出《投标文件.docx》（含自动实页目录与规范宋体排版）与《待办与风险清单.docx》（P0–P3 分级销项）。</div>
          </div>
          <div class="pillar-item">
            <div class="pillar-title">项目隔离 · 档案共用</div>
            <div class="pillar-desc">公司业绩套包、人员证照与财务审计统一维护；个人项目与私有补充材料按账号独立隔离，超管可统筹查阅。</div>
          </div>
          <div class="pillar-item">
            <div class="pillar-title">原件可溯源 · 零越界护栏</div>
            <div class="pillar-desc">后台独立 Worker 异步执行并原子归档；绝不擅填最终报价、签章日期或伪造未入库证明。</div>
          </div>
        </div>
      </div>

      <div class="login-aside-foot">
        内网部署 · 所有招标原文与公司档案均保存在本单位受控存储区
      </div>
    </aside>

    <div class="login-form-side">
      <div class="login-box">
        <div class="form-head">
          <h2>账号登录</h2>
          <p class="subtle">请使用编标部内网账号登录工作台</p>
        </div>

        <form class="stack-md" @submit.prevent="handleSubmit">
          <div v-if="errorMsg" class="banner banner-danger" role="alert">
            <Icon name="alert" :size="16" />
            <span>{{ errorMsg }}</span>
          </div>

          <div class="field">
            <label class="field-label" for="login-username">用户名</label>
            <input
              id="login-username"
              v-model="username"
              class="input login-input"
              type="text"
              autocomplete="username"
              placeholder="请输入内网工号或用户名"
              :disabled="submitting"
              autofocus
            />
          </div>

          <div class="field">
            <label class="field-label" for="login-password">密码</label>
            <input
              id="login-password"
              v-model="password"
              class="input login-input"
              type="password"
              autocomplete="current-password"
              placeholder="请输入登录密码"
              :disabled="submitting"
            />
          </div>

          <button type="submit" class="btn btn-primary btn-lg" style="width: 100%; margin-top: 4px" :disabled="submitting">
            <span v-if="submitting" class="spinner" />
            <span>{{ submitting ? '正在验证…' : '登录工作台' }}</span>
          </button>
        </form>

        <p class="login-foot subtle">
          本系统输出商务半成品与经办待办清单，最终报价、签章及资格核验均需经办人线下复核定稿。
        </p>
      </div>
    </div>
  </div>
</template>

<style scoped>
.login-page {
  min-height: 100vh;
  display: grid;
  grid-template-columns: 1.06fr 0.94fr;
  background: var(--bg-canvas);
}

.login-aside {
  background: linear-gradient(155deg, #271e17 0%, #382a20 62%, #483527 100%);
  color: #efe8de;
  padding: 52px 58px;
  display: flex;
  flex-direction: column;
  justify-content: space-between;
  position: relative;
  overflow: hidden;
}

.login-grid-bg {
  position: absolute;
  inset: 0;
  background-image:
    linear-gradient(rgba(255, 240, 220, 0.045) 1px, transparent 1px),
    linear-gradient(90deg, rgba(255, 240, 220, 0.045) 1px, transparent 1px);
  background-size: 42px 42px;
  pointer-events: none;
}

.login-aside-content {
  position: relative;
  z-index: 2;
  max-width: 490px;
}

.login-brand-row {
  display: flex;
  align-items: center;
  gap: 12px;
}

.brand-badge {
  width: 40px;
  height: 40px;
  border-radius: 10px;
  background: linear-gradient(135deg, #c85a32 0%, #9e3d1c 100%);
  display: grid;
  place-items: center;
  color: #fffbf5;
  box-shadow: 0 3px 12px rgba(158, 61, 28, 0.35);
}

.brand-name {
  font-size: 16px;
  font-weight: 700;
  color: #fffbf5;
}

.brand-sub {
  font-size: 12px;
  color: #c2b2a0;
  margin-top: 2px;
}

.login-headline {
  font-family: var(--font-serif);
  font-size: 32px;
  font-weight: 700;
  line-height: 1.35;
  letter-spacing: 0.01em;
  color: #fffbf5;
  margin: 28px 0 14px;
}

.lead {
  margin: 0 0 28px;
  font-size: 14px;
  color: #cfc0ae;
  line-height: 1.75;
}

.pillar-list {
  display: flex;
  flex-direction: column;
  gap: 11px;
}

.pillar-item {
  padding: 13px 16px;
  border: 1px solid rgba(255, 240, 220, 0.12);
  border-radius: 10px;
  background: rgba(255, 245, 232, 0.04);
}

.pillar-title {
  font-size: 13.5px;
  font-weight: 600;
  color: #fffbf5;
}

.pillar-desc {
  font-size: 12.5px;
  color: #c2b2a0;
  margin-top: 3px;
  line-height: 1.55;
}

.login-aside-foot {
  position: relative;
  z-index: 2;
  font-size: 12px;
  color: #9c8c7b;
  margin-top: 28px;
}

.login-form-side {
  display: grid;
  place-items: center;
  padding: 36px;
  background: var(--bg-canvas);
}

.login-box {
  width: 100%;
  max-width: 408px;
  background: var(--bg-surface);
  border: 1px solid var(--border-hairline);
  border-radius: var(--radius-lg);
  padding: 36px 34px;
  box-shadow: var(--shadow-md);
}

.form-head {
  margin-bottom: 24px;
}

.form-head h2 {
  margin: 0 0 6px;
  font-size: 21px;
  color: var(--ink-primary);
}

.form-head p {
  margin: 0;
  font-size: 13px;
}

.login-input {
  height: 41px;
}

.login-foot {
  margin: 22px 0 0;
  font-size: 12px;
  line-height: 1.6;
}

@media (max-width: 880px) {
  .login-page {
    grid-template-columns: 1fr;
  }
  .login-aside {
    display: none;
  }
  .login-form-side {
    padding: 24px 16px;
  }
  .login-box {
    padding: 28px 24px;
  }
}
</style>
