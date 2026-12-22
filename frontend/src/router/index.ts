import { createRouter, createWebHistory } from 'vue-router';
import { bindUnauthorizedRedirect, useAuth } from '@/stores/auth';

const LoginView = () => import('@/views/LoginView.vue');
const TenderUnpackView = () => import('@/views/TenderUnpackView.vue');
const StandaloneAuditCenterView = () => import('@/views/StandaloneAuditCenterView.vue');
const DeliveryToolsView = () => import('@/views/DeliveryToolsView.vue');
const ProjectsView = () => import('@/views/ProjectsView.vue');
const ProjectDetailView = () => import('@/views/ProjectDetailView.vue');
const RunDetailView = () => import('@/views/RunDetailView.vue');
const CompanyView = () => import('@/views/CompanyView.vue');
const ArchiveAssistantView = () => import('@/views/ArchiveAssistantView.vue');
const DebugConsoleView = () => import('@/views/DebugConsoleView.vue');
const AdminUsersView = () => import('@/views/AdminUsersView.vue');
const AdminLogsView = () => import('@/views/AdminLogsView.vue');

const router = createRouter({
  history: createWebHistory('/app/'),
  routes: [
    { path: '/', redirect: '/audit' },
    { path: '/login', name: 'login', component: LoginView, meta: { public: true, title: '登录' } },
    { path: '/tender-unpack', name: 'tender-unpack', component: TenderUnpackView, meta: { title: '招标文件速拆' } },
    { path: '/tender-unpack/:unpackId', name: 'tender-unpack-detail', component: TenderUnpackView, meta: { title: '招标文件速拆' } },
    { path: '/audit', name: 'audit-center', component: StandaloneAuditCenterView, meta: { title: '成品标书审核中心' } },
    { path: '/audit/tasks/:progressId', name: 'audit-task', component: StandaloneAuditCenterView, meta: { title: '成品标书审核进度' } },
    { path: '/audit/:caseId', name: 'audit-case', component: StandaloneAuditCenterView, meta: { title: '成品标书审核中心' } },
    { path: '/tools', name: 'delivery-tools', component: DeliveryToolsView, meta: { title: 'WPS 更新目录导 PDF & 体积瘦身' } },
    { path: '/tools/running/:taskKey', name: 'delivery-tool-running', component: DeliveryToolsView, meta: { title: '交标工具处理进度' } },
    { path: '/tools/:recordId', name: 'delivery-tool-detail', component: DeliveryToolsView, meta: { title: '交标工具处理详情' } },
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
      path: '/admin/users',
      name: 'admin-users',
      component: AdminUsersView,
      meta: { requiresAdmin: true, title: '登录用户管理' },
    },
    {
      path: '/admin/logs',
      name: 'admin-logs',
      component: AdminLogsView,
      meta: { requiresAdmin: true, title: '系统与登录日志' },
    },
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
    { path: '/:pathMatch(.*)*', redirect: '/audit' },
  ],
});

router.beforeEach(async (to) => {
  const { bootstrap, isAuthenticated, isSuperadmin } = useAuth();
  await bootstrap();

  if (to.meta.public) {
    if (isAuthenticated.value && to.name === 'login') {
      return { path: '/audit' };
    }
    return true;
  }

  if (!isAuthenticated.value) {
    return { path: '/login', query: { redirect: to.fullPath } };
  }

  if (to.meta.requiresAdmin && !isSuperadmin.value) {
    return { path: '/audit' };
  }

  return true;
});

router.afterEach((to) => {
  const suffix = typeof to.meta.title === 'string' ? `${to.meta.title} · ` : '';
  document.title = `${suffix}标书智能工作台`;
});

bindUnauthorizedRedirect(() => {
  if (router.currentRoute.value.name !== 'login') {
    router.replace({ path: '/login', query: { redirect: router.currentRoute.value.fullPath } });
  }
});

export default router;
