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
    <div class="login-frame">
      <div class="login-brand-panel">
        <div class="brand-badge">标</div>
        <h1>公司标书制作工作台</h1>
        <p class="lead">
          面向内部投标团队的半自动标书生产底座：上传招标原件，后台自动解析要求、核对公司冻结资料库并生成可编辑 Word 与首页 L1 经办必办清单。
        </p>
        <ul class="feature-list">
          <li>
            <Icon name="shield" :size="16" />
            <span>固定单公司公共资料库，成员项目与私有补充材料严格按账号隔离</span>
          </li>
          <li>
            <Icon name="clock" :size="16" />
            <span>后台独立 Worker 断点续跑，关闭浏览器不丢进度，产物不可变溯源</span>
          </li>
          <li>
            <Icon name="file" :size="16" />
            <span>同步交付《投标文件》《待补清单》《办理与诊断附录》三份 Word</span>
          </li>
        </ul>
      </div>

      <div class="login-form-panel">
        <div class="form-head">
          <h2>账号登录</h2>
          <p class="muted">使用管理员分配的内部账号登录工作台</p>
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
              class="input"
              type="text"
              autocomplete="username"
              placeholder="例如 operator-a"
              :disabled="submitting"
              autofocus
            />
          </div>

          <div class="field">
            <label class="field-label" for="login-password">密码</label>
            <input
              id="login-password"
              v-model="password"
              class="input"
              type="password"
              autocomplete="current-password"
              placeholder="请输入登录密码"
              :disabled="submitting"
            />
          </div>

          <button type="submit" class="btn btn-primary btn-lg" :disabled="submitting">
            <span v-if="submitting" class="spinner" />
            <span>{{ submitting ? '正在验证…' : '登录工作台' }}</span>
          </button>
        </form>

        <p class="login-foot subtle">
          系统仅输出待核初稿与清单，所有签章、报价与资格核验均需经办人线下复核定稿。
        </p>
      </div>
    </div>
  </div>
</template>

<style scoped>
.login-page {
  min-height: 100vh;
  display: grid;
  place-items: center;
  padding: 24px;
  background: radial-gradient(circle at 18% 12%, #e8eef3 0%, #f5f4ef 58%);
}

.login-frame {
  width: 100%;
  max-width: 900px;
  display: grid;
  grid-template-columns: 1.05fr 0.95fr;
  background: var(--bg-surface);
  border: 1px solid var(--border-hairline);
  border-radius: var(--radius-lg);
  overflow: hidden;
  box-shadow: var(--shadow-md);
}

.login-brand-panel {
  background: var(--bg-rail);
  color: var(--ink-on-rail);
  padding: 40px 36px;
  display: flex;
  flex-direction: column;
  justify-content: center;
}

.brand-badge {
  width: 44px;
  height: 44px;
  border-radius: 10px;
  background: linear-gradient(135deg, #2b6cb0, #1b4965);
  border: 1px solid rgba(255, 255, 255, 0.25);
  display: grid;
  place-items: center;
  color: #ffffff;
  font-size: 20px;
  font-weight: 700;
  margin-bottom: 18px;
}

.login-brand-panel h1 {
  margin: 0 0 12px;
  font-size: 24px;
  color: #ffffff;
  line-height: 1.3;
}

.lead {
  margin: 0 0 24px;
  font-size: 13.5px;
  color: #b7c9da;
  line-height: 1.65;
}

.feature-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 13px;
}

.feature-list li {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  font-size: 13px;
  color: #dce7f1;
}

.feature-list li :deep(svg) {
  flex-shrink: 0;
  margin-top: 3px;
  color: #7cc0f2;
}

.login-form-panel {
  padding: 42px 38px;
  display: flex;
  flex-direction: column;
  justify-content: center;
}

.form-head {
  margin-bottom: 24px;
}

.form-head h2 {
  margin: 0 0 6px;
  font-size: 21px;
}

.form-head p {
  margin: 0;
  font-size: 13px;
}

.login-foot {
  margin: 26px 0 0;
  font-size: 12px;
  line-height: 1.5;
}

@media (max-width: 760px) {
  .login-frame {
    grid-template-columns: 1fr;
  }
  .login-brand-panel {
    padding: 28px 24px;
  }
  .login-form-panel {
    padding: 28px 24px;
  }
}
</style>
