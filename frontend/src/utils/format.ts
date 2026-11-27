import type { MaterialCategory, MaterialStatus, NodeKey, RunStatus } from '@/api/types';

export const PROFILE_FIELD_LIST: Array<{ key: string; label: string; placeholder: string }> = [
  { key: 'company_name', label: '公司名称', placeholder: '营业执照核定全称' },
  { key: 'unified_social_credit_code', label: '统一社会信用代码', placeholder: '18 位统一社会信用代码' },
  { key: 'legal_representative', label: '法定代表人', placeholder: '法定代表人姓名' },
  { key: 'registered_address', label: '注册地址', placeholder: '营业执照注册地址' },
  { key: 'contact_name', label: '联系人', placeholder: '常用投标联系人' },
  { key: 'contact_phone', label: '联系电话', placeholder: '固定电话或手机号' },
  { key: 'contact_email', label: '电子邮箱', placeholder: '业务联系邮箱' },
  { key: 'bank_name', label: '开户银行', placeholder: '基本户开户银行全称' },
  { key: 'bank_account', label: '银行账号', placeholder: '基本存款账户账号' },
  { key: 'bank_address', label: '开户银行地址', placeholder: '开户行所在地址' },
  { key: 'bank_routing_number', label: '银行联行行号', placeholder: '12 位银行联行号' },
  { key: 'postal_code', label: '邮政编码', placeholder: '6 位邮编' },
];

export const MATERIAL_CATEGORIES: Array<{ value: MaterialCategory; label: string }> = [
  { value: 'business_license', label: '营业执照' },
  { value: 'qualification_certificate', label: '资质证书' },
  { value: 'personnel_social_security', label: '人员与社保' },
  { value: 'performance_contract', label: '业绩合同与验收' },
  { value: 'financial_audit', label: '财务审计报告' },
  { value: 'technical_reference', label: '可授权参考技术方案' },
  { value: 'other', label: '其他资料' },
];

export const MATERIAL_STATUS_META: Record<MaterialStatus, { label: string; tone: string }> = {
  active: { label: '已启用', tone: 'success' },
  pending_review: { label: '待核对', tone: 'warning' },
  inactive: { label: '已停用', tone: 'muted' },
};

export const INGEST_STATUS_META: Record<string, { label: string; tone: string }> = {
  queued: { label: '排队解析', tone: 'info' },
  running: { label: '解析/OCR中', tone: 'info' },
  succeeded: { label: '解析完成（待核）', tone: 'success' },
  failed: { label: '解析失败', tone: 'danger' },
};

export const NODE_META: Record<NodeKey, { label: string; short: string }> = {
  N0: { label: 'N0 冻结入账', short: '冻结入账' },
  N1: { label: 'N1 原件读取', short: '原件读取' },
  N2: { label: 'N2 要求提取', short: '要求提取' },
  N3: { label: 'N3 规划与高危审计', short: '规划审计' },
  N4: { label: 'N4 技术正文编写', short: '正文编写' },
  N5: { label: 'N5 标书装配校验', short: '装配校验' },
  N6: { label: 'N6 Word 渲染发布', short: 'Word发布' },
};

export const RUN_STATUS_META: Record<RunStatus, { label: string; tone: string }> = {
  queued: { label: '排队中', tone: 'info' },
  running: { label: '制作中', tone: 'info' },
  retry_wait: { label: '等待重试', tone: 'warning' },
  paused_debug: { label: '已暂停', tone: 'warning' },
  succeeded: { label: '已完成', tone: 'success' },
  failed: { label: '执行失败', tone: 'danger' },
  cancelled: { label: '已取消', tone: 'muted' },
};

export const WAIT_REASON_LABELS: Record<string, string> = {
  queued_active_run_slot: '正在排队等待全局运行并发槽位（最多同时 3 个活跃任务）',
  waiting_model_slot: '正在排队等待模型调用并发槽位（全局限流保护中）',
  waiting_ocr_slot: '正在排队等待 OCR 识别并发槽位',
  waiting_render_slot: '正在排队等待 Word 渲染槽位',
};

export const RISK_TYPE_LABELS: Record<string, string> = {
  disqualification_gate: '废标/否决红线',
  qualification_requirement: '资格门槛',
  scoring_criterion: '评分项',
  quotation_or_price_cap: '报价与限价',
  personnel_or_social_security: '人员与社保',
  signing_or_authorization: '签章与授权',
  mandatory_certificate_or_screenshot: '必备证照/截图',
};

export const ARTIFACT_ROLE_META: Record<string, { title: string; subtitle: string; badge: string }> = {
  bid_docx: {
    title: '投标文件.docx',
    subtitle: '可编辑投标正文、原格式表格、已验证公司事实与自动目录（线下审改后定稿）',
    badge: '核心交付',
  },
  issues_docx: {
    title: '待补清单.docx',
    subtitle: '首页 L1 经办人必办总表（1～4 页）+ L2 标书章节待补明细（与正文 M 编号双向对应）',
    badge: '经办必看',
  },
  review_appendix_docx: {
    title: '办理与诊断附录.docx',
    subtitle: 'L3 合同履约提示、程序办理事项与完整招标原文定位溯源索引',
    badge: '追溯附录',
  },
};

export function categoryLabel(category: string): string {
  return MATERIAL_CATEGORIES.find((c) => c.value === category)?.label || category;
}

export function runStatusLabel(status: string, pauseReason?: string | null): string {
  if (status === 'paused_debug' && pauseReason === 'pre_writing_review') {
    return '写标前待核对';
  }
  return RUN_STATUS_META[status as RunStatus]?.label || status;
}

export function runStatusTone(status: string): string {
  return RUN_STATUS_META[status as RunStatus]?.tone || 'muted';
}

export function formatBytes(bytes: number | null | undefined): string {
  if (bytes == null || Number.isNaN(bytes)) return '-';
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

export function formatDurationMs(ms: number | null | undefined): string {
  if (ms == null || Number.isNaN(ms)) return '-';
  if (ms < 1000) return `${Math.round(ms)} ms`;
  const seconds = ms / 1000;
  if (seconds < 60) return `${seconds.toFixed(1)} 秒`;
  const mins = Math.floor(seconds / 60);
  const rem = Math.round(seconds % 60);
  return `${mins} 分 ${rem} 秒`;
}

export function formatSeconds(seconds: number | null | undefined): string {
  if (seconds == null || Number.isNaN(seconds)) return '-';
  return formatDurationMs(seconds * 1000);
}

export function formatTime(iso: string | null | undefined): string {
  if (!iso) return '-';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

export function shortHash(value: string | null | undefined, len = 10): string {
  if (!value) return '-';
  return value.length <= len ? value : value.slice(0, len);
}

export function formatUsd(value: number | string | null | undefined): string {
  if (value == null || value === '') return '-';
  const num = typeof value === 'number' ? value : Number(value);
  if (Number.isNaN(num)) return String(value);
  return `$${num.toFixed(6)}`;
}

export function validityBadge(validThrough: string | null): { label: string; tone: string } | null {
  if (!validThrough) return null;
  const target = new Date(`${validThrough}T23:59:59`);
  if (Number.isNaN(target.getTime())) return null;
  const diffDays = Math.ceil((target.getTime() - Date.now()) / (1000 * 60 * 60 * 24));
  if (diffDays < 0) return { label: '已过期', tone: 'danger' };
  if (diffDays <= 30) return { label: `剩余 ${diffDays} 天到期`, tone: 'warning' };
  return null;
}

export function isActiveRunStatus(status: string): boolean {
  return status === 'queued' || status === 'running' || status === 'retry_wait';
}
