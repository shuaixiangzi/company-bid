import { createRouter, createWebHistory } from 'vue-router';
import { bindUnauthorizedRedirect, useAuth } from '@/stores/auth';

const LoginView = () => import('@/views/LoginView.vue');
const ProjectsView = () => import('@/views/ProjectsView.vue');
const ProjectDetailView = () => import('@/views/ProjectDetailView.vue');
const RunDetailView = () => import('@/views/RunDetailView.vue');
const CompanyView = () => import('@/views/CompanyView.vue');
const ArchiveAssistantView = () => import('@/views/ArchiveAssistantView.vue');
const DebugConsoleView = () => import('@/views/DebugConsoleView.vue');

const router = createRouter({
  history: createWebHistory('/app/'),
  routes: [
    { path: '/', redirect: '/projects' },
    { path: '/login', name: 'login', component: LoginView, meta: { public: true, title: '登录' } },
    { path: '/projects', name: 'projects', component: ProjectsView, meta: { title: '项目工作台' } },
    {
      path: '/projects/:projectId',
      name: 'project-detail',
      component: ProjectDetailView,
      meta: { title: '项目详情' },
    },
    {
      path: '/projects/:projectId/runs/:runId',
      name: 'run-detail',
      component: RunDetailView,
      meta: { title: '交付与销项' },
    },
    { path: '/company', name: 'company', component: CompanyView, meta: { title: '公司档案中心' } },
    { path: '/company/assistant', name: 'company-assistant', component: ArchiveAssistantView, meta: { title: '档案智能助手' } },
    { path: '/company/assistant/:threadId', name: 'company-assistant-thread', component: ArchiveAssistantView, meta: { title: '档案智能助手' } },
    {
      path: '/debug',
      name: 'debug-home',
      component: DebugConsoleView,
      meta: { requiresAdmin: true, title: '运行日志与调试' },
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
  document.title = `${suffix}标书制作工作台`;
});

bindUnauthorizedRedirect(() => {
  if (router.currentRoute.value.name !== 'login') {
    router.replace({ path: '/login', query: { redirect: router.currentRoute.value.fullPath } });
  }
});

export default router;
