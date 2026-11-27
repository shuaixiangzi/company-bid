import { createRouter, createWebHistory } from 'vue-router';
import { bindUnauthorizedRedirect, useAuth } from '@/stores/auth';
import LoginView from '@/views/LoginView.vue';
import ProjectsView from '@/views/ProjectsView.vue';
import ProjectDetailView from '@/views/ProjectDetailView.vue';
import RunDetailView from '@/views/RunDetailView.vue';
import CompanyView from '@/views/CompanyView.vue';
import DebugConsoleView from '@/views/DebugConsoleView.vue';

const router = createRouter({
  history: createWebHistory('/app/'),
  routes: [
    { path: '/', redirect: '/projects' },
    { path: '/login', name: 'login', component: LoginView, meta: { public: true, title: '登录' } },
    { path: '/projects', name: 'projects', component: ProjectsView, meta: { title: '项目与标书' } },
    {
      path: '/projects/:projectId',
      name: 'project-detail',
      component: ProjectDetailView,
      meta: { title: '项目工作区' },
    },
    {
      path: '/projects/:projectId/runs/:runId',
      name: 'run-detail',
      component: RunDetailView,
      meta: { title: '制作进度与结果' },
    },
    { path: '/company', name: 'company', component: CompanyView, meta: { title: '公司资料管理' } },
    {
      path: '/debug',
      name: 'debug-home',
      component: DebugConsoleView,
      meta: { requiresAdmin: true, title: '超管调试工作台' },
    },
    {
      path: '/debug/:projectId/:runId',
      name: 'debug-run',
      component: DebugConsoleView,
      meta: { requiresAdmin: true, title: '运行调试与对比' },
    },
    { path: '/:pathMatch(.*)*', redirect: '/projects' },
  ],
});

router.beforeEach(async (to) => {
  const { bootstrap, isAuthenticated, isSuperadmin } = useAuth();
  await bootstrap();

  if (to.meta.public) {
    if (isAuthenticated.value && to.name === 'login') {
      return { path: '/projects' };
    }
    return true;
  }

  if (!isAuthenticated.value) {
    return { path: '/login', query: { redirect: to.fullPath } };
  }

  if (to.meta.requiresAdmin && !isSuperadmin.value) {
    return { path: '/projects' };
  }

  return true;
});

router.afterEach((to) => {
  const suffix = typeof to.meta.title === 'string' ? `${to.meta.title} · ` : '';
  document.title = `${suffix}公司标书制作工作台`;
});

bindUnauthorizedRedirect(() => {
  if (router.currentRoute.value.name !== 'login') {
    router.replace({ path: '/login', query: { redirect: router.currentRoute.value.fullPath } });
  }
});

export default router;
