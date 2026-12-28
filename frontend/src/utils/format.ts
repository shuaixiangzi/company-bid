import type { MaterialCategory, MaterialStatus, NodeKey, RunStatus, StructuredFactValue } from '@/api/types';

export interface ProfileFieldSpec {
  key: string;
  label: string;
  placeholder: string;
  section: 'identity' | 'contact' | 'banking';
  core?: boolean;
}

export const PROFILE_FIELD_LIST: ProfileFieldSpec[] = [
  { key: 'company_name', label: '公司名称', placeholder: '营业执照核定全称', section: 'identity', core: true },
  { key: 'unified_social_credit_code', label: '统一社会信用代码', placeholder: '18 位统一社会信用代码', section: 'identity', core: true },
  { key: 'legal_representative', label: '法定代表人', placeholder: '法定代表人姓名', section: 'identity', core: true },
  { key: 'registered_address', label: '注册地址', placeholder: '营业执照注册地址', section: 'identity', core: true },
  { key: 'established_date', label: '成立日期', placeholder: '例如：2012-05-18', section: 'identity' },
  { key: 'registered_capital', label: '注册资本', placeholder: '例如：5000 万元人民币', section: 'identity' },
  { key: 'enterprise_scale', label: '企业规模', placeholder: '例如：小型企业 / 中型企业', section: 'identity' },
  { key: 'taxpayer_status', label: '纳税人资格', placeholder: '例如：增值税一般纳税人', section: 'identity' },
  { key: 'contact_name', label: '联系人', placeholder: '常用投标联系人', section: 'contact', core: true },
  { key: 'contact_phone', label: '联系电话', placeholder: '固定电话或手机号', section: 'contact', core: true },
  { key: 'contact_email', label: '电子邮箱', placeholder: '业务联系邮箱', section: 'contact' },
  { key: 'company_fax', label: '传真号码', placeholder: '选填，例如：0532-xxxxxxxx', section: 'contact' },
  { key: 'company_website', label: '公司网址', placeholder: '选填，例如：https://...', section: 'contact' },
  { key: 'postal_code', label: '邮政编码', placeholder: '6 位邮编', section: 'contact' },
  { key: 'bank_name', label: '开户银行', placeholder: '基本户开户银行全称', section: 'banking', core: true },
  { key: 'bank_account', label: '银行账号', placeholder: '基本存款账户账号', section: 'banking', core: true },
  { key: 'bank_address', label: '开户银行地址', placeholder: '开户行所在地址', section: 'banking' },
  { key: 'bank_routing_number', label: '银行联行行号', placeholder: '12 位银行联行号', section: 'banking' },
];

export interface StructuredFactFieldSpec {
  key: string;
  label: string;
  kind: 'text' | 'number' | 'boolean' | 'select' | 'date';
  placeholder?: string;
  options?: Array<{ value: string; label: string }>;
  maxLength?: number;
  section?: string;
  span2?: boolean;
}

export const PERSONNEL_STATUS_OPTIONS = {
  employment_status: [
    { value: 'active', label: '在职' }, { value: 'retired_rehire', label: '退休返聘' },
    { value: 'resigned', label: '已离职' }, { value: 'unknown', label: '在职状态未维护' },
  ],
  dispatch_status: [
    { value: 'available', label: '可拟派' }, { value: 'assigned', label: '在建已占用' },
    { value: 'restricted', label: '暂不可派' }, { value: 'unknown', label: '可派状态未维护' },
  ],
};

export const PERSONNEL_GENDER_OPTIONS = [
  { value: '', label: '— 未维护 —' },
  { value: '男', label: '男' },
  { value: '女', label: '女' },
];

export const PERSONNEL_EDUCATION_OPTIONS = [
  { value: '', label: '— 未维护 —' },
  { value: '博士', label: '博士' },
  { value: '硕士', label: '硕士' },
  { value: '本科', label: '本科' },
  { value: '大专', label: '大专' },
  { value: '中专及以下', label: '中专及以下' },
];

export const PERSONNEL_FACT_SECTIONS: Array<{ key: string; title: string; subtitle: string }> = [
  { key: 'basic', title: '基础履历与学历', subtitle: '自动填充标书《主要人员简历表》姓名、性别、年龄、学历及毕业院校专业' },
  { key: 'certs', title: '职称与注册执业资格', subtitle: '自动填充职称等级/专业、建造师执业资格与专业、安全考核证及 CP 等级' },
  { key: 'status', title: '在职状态与可派管理', subtitle: '写标前自动排查离职与在建项目占用冲突' },
  { key: 'proofs', title: '社保与劳动合同齐备度', subtitle: '用于社保时效检查与缺件预警' },
];

export const PERSONNEL_FACT_KEYS = ['employment_status', 'dispatch_status', 'current_project', 'available_after'] as const;

export const STRUCTURED_FACT_SCHEMAS: Record<MaterialCategory, StructuredFactFieldSpec[]> = {
  performance_contract: [
    { key: 'contract_code', label: '合同编号', kind: 'text', placeholder: '例如：HT-24-01 / HT-2303C0103' },
    { key: 'client_name', label: '业主 / 采购单位', kind: 'text', placeholder: '例如：国家管网集团酒泉分公司' },
    { key: 'client_contact_name', label: '发包人联系人', kind: 'text', placeholder: '选填，例如：张工 / 李主任（简历表发包人栏自动带出）' },
    { key: 'client_contact_phone', label: '发包人联系电话', kind: 'text', placeholder: '选填，例如：0991-xxxxxxx 或手机号' },
    { key: 'contract_amount_wan', label: '合同金额（万元）', kind: 'number', placeholder: '例如：320.5' },
    { key: 'signed_year', label: '签订年份', kind: 'text', placeholder: '例如：2025' },
    { key: 'project_manager_name', label: '项目经理姓名', kind: 'text', placeholder: '合同/验收载明的项目负责人' },
    { key: 'service_scope', label: '服务范围 / 专业', kind: 'text', placeholder: '例如：阴保运维、恒电位仪改造' },
    { key: 'service_start_date', label: '实际服务起始', kind: 'date' },
    { key: 'service_end_date', label: '实际服务结束', kind: 'date' },
    { key: 'project_overview', label: '工程概况说明', kind: 'text', maxLength: 200, span2: true, placeholder: '简明一句话概括工程规模与内容（自动填入简历表“工程概况说明”栏）' },
    { key: 'page_role', label: '本件角色', kind: 'text', placeholder: '合同首页 / 金额页 / 签章页 / 发票 / 验收报告' },
    { key: 'has_contract_stamp', label: '包含合同签章页', kind: 'boolean' },
    { key: 'has_invoice', label: '包含发票', kind: 'boolean' },
    { key: 'has_award_notice', label: '包含中标通知书', kind: 'boolean' },
    { key: 'has_acceptance', label: '包含竣工/交工验收', kind: 'boolean' },
  ],
  personnel_social_security: [
    // 基础履历与学历
    { key: 'person_name', label: '人员姓名', kind: 'text', section: 'basic', placeholder: '拟派/在职人员姓名' },
    { key: 'gender', label: '性别', kind: 'select', section: 'basic', options: PERSONNEL_GENDER_OPTIONS },
    { key: 'birth_month', label: '出生年月', kind: 'text', section: 'basic', placeholder: '例如：1978-05（写标自动换算年龄）' },
    { key: 'phone', label: '联系电话', kind: 'text', section: 'basic', placeholder: '选填，拟派人员常用手机号' },
    { key: 'work_start_year', label: '参加工作年份', kind: 'text', section: 'basic', maxLength: 8, placeholder: '例如：2001（写标自动计算工作年限）' },
    { key: 'education', label: '最高学历', kind: 'select', section: 'basic', options: PERSONNEL_EDUCATION_OPTIONS },
    { key: 'graduation_year', label: '毕业年份', kind: 'text', section: 'basic', maxLength: 8, placeholder: '例如：2001（填入“____年毕业于”）' },
    { key: 'graduation_school', label: '毕业院校', kind: 'text', section: 'basic', placeholder: '例如：中国石油大学（华东）' },
    { key: 'graduation_major', label: '毕业专业', kind: 'text', section: 'basic', span2: true, placeholder: '例如：机电一体化技术 / 油气储运工程' },
    // 职称与注册执业资格
    { key: 'role_title', label: '常任岗位 / 角色', kind: 'text', section: 'certs', placeholder: '例如：项目经理 / 技术负责人 / 安全员' },
    { key: 'title_level', label: '职称等级', kind: 'text', section: 'certs', placeholder: '例如：高级工程师 / 工程师（中级）' },
    { key: 'title_major', label: '职称专业', kind: 'text', section: 'certs', placeholder: '例如：机电工程 / 石油化工 / 电气自动化' },
    { key: 'title_cert_no', label: '职称证书编号', kind: 'text', section: 'certs', placeholder: '选填，职称证原件编号' },
    { key: 'registered_cert_name', label: '注册执业资格', kind: 'text', section: 'certs', placeholder: '例如：二级注册建造师 / 一级注册建造师 / 注册安全工程师' },
    { key: 'registered_major', label: '注册执业专业', kind: 'text', section: 'certs', placeholder: '例如：机电工程 / 建筑工程 / 市政公用工程' },
    { key: 'registered_cert_no', label: '注册执业证号', kind: 'text', section: 'certs', placeholder: '例如：鲁23720192023xxxxx' },
    { key: 'safety_cert_no', label: '安全生产考核合格证号', kind: 'text', section: 'certs', placeholder: '例如：鲁建安B(2023)8019853 / 建安C证' },
    { key: 'cp_level', label: '阴保专项资质等级', kind: 'text', section: 'certs', placeholder: '例如：CP4 / CP3 / CP2 / NACE CP3' },
    { key: 'initial_issue_date', label: '首次发证日期', kind: 'date', section: 'certs' },
    { key: 'certificate_name', label: '其他证书名称（补充）', kind: 'text', section: 'certs', placeholder: '除上述外其他证书，如：高压电工证 / 无损检测证' },
    { key: 'certificate_level', label: '其他证书等级', kind: 'text', section: 'certs', placeholder: '例如：二级 / 壹级' },
    { key: 'certificate_no', label: '其他证书编号', kind: 'text', section: 'certs', placeholder: '选填，原件核对编号' },
    // 在职状态与可派管理
    { key: 'employment_status', label: '在职状态', kind: 'select', section: 'status', options: PERSONNEL_STATUS_OPTIONS.employment_status },
    { key: 'dispatch_status', label: '当前可派状态', kind: 'select', section: 'status', options: PERSONNEL_STATUS_OPTIONS.dispatch_status },
    { key: 'current_project', label: '在建 / 占用项目', kind: 'text', section: 'status', maxLength: 200 },
    { key: 'available_after', label: '预计释放日期', kind: 'date', section: 'status' },
    // 社保与劳动合同齐备度
    { key: 'social_security_period', label: '社保覆盖时段', kind: 'text', section: 'proofs', span2: true, placeholder: '例如：2026-01 至 2026-06' },
    { key: 'page_role', label: '本件角色', kind: 'text', section: 'proofs', placeholder: '身份证 / 学历证 / 职称证 / 执业证 / 劳动合同 / 社保' },
    { key: 'has_social_security', label: '包含社保证明', kind: 'boolean', section: 'proofs' },
    { key: 'has_labor_contract', label: '包含劳动合同', kind: 'boolean', section: 'proofs' },
  ],
  qualification_certificate: [
    { key: 'certificate_name', label: '资质 / 体系名称', kind: 'text', placeholder: '例如：防水防腐保温工程专业承包' },
    { key: 'certificate_level', label: '资质等级', kind: 'text', placeholder: '例如：壹级 / ISO9001' },
    { key: 'certificate_no', label: '证书编号', kind: 'text', placeholder: '证书唯一编号' },
    { key: 'issuing_authority', label: '发证机关', kind: 'text', placeholder: '例如：住房和城乡建设厅' },
    { key: 'scope_summary', label: '适用 / 认证范围', kind: 'text', placeholder: '简述资质覆盖业务范围' },
    { key: 'page_role', label: '本件角色', kind: 'text', placeholder: '正本 / 副本 / 变更页' },
  ],
  business_license: [
    { key: 'certificate_no', label: '统一社会信用代码', kind: 'text', placeholder: '18 位信用代码' },
    { key: 'issuing_authority', label: '登记机关', kind: 'text', placeholder: '市场监督管理局' },
    { key: 'page_role', label: '本件角色', kind: 'text', placeholder: '副本原件 / 正本原件' },
  ],
  financial_audit: [
    { key: 'audit_year', label: '审计年度', kind: 'text', placeholder: '例如：2025' },
    { key: 'audit_firm', label: '会计师事务所', kind: 'text', placeholder: '出具审计报告的事务所名称' },
    { key: 'page_role', label: '本件角色', kind: 'text', placeholder: '审计意见 / 资产负债表 / 利润表 / 完整报告' },
  ],
  technical_reference: [
    { key: 'equipment_or_topic', label: '设备 / 工艺主题', kind: 'text', placeholder: '例如：智能恒电位仪 / 智能测试桩施工工艺' },
    { key: 'project_type', label: '适用工程类型', kind: 'text', placeholder: '例如：长输管道阴保 / 站场防腐蚀' },
    { key: 'page_role', label: '素材类型', kind: 'text', placeholder: '外观图 / 原理图 / 工艺流程图 / 检测报告 / 专利' },
  ],
  other: [
    { key: 'page_role', label: '资料子类型', kind: 'text', placeholder: '例如：开户许可 / 纳税证明 / 荣誉证书' },
    { key: 'source_bid_label', label: '原标书来源', kind: 'text', placeholder: '例如：2026 酒泉阴保终版标书' },
    { key: 'remarks', label: '补充说明', kind: 'text', placeholder: '备注适用范围或限制条件' },
  ],
};

export const STRUCTURED_FACT_LABELS: Record<string, string> = {
  contract_code: '合同编号',
  client_name: '业主',
  client_contact_name: '发包人联系人',
  client_contact_phone: '发包人电话',
  contract_amount_wan: '合同额',
  signed_year: '年份',
  service_start_date: '服务起',
  service_end_date: '服务止',
  project_manager_name: '项目经理',
  service_scope: '专业范围',
  project_overview: '工程概况',
  has_contract_stamp: '含签章',
  has_invoice: '含发票',
  has_award_notice: '含中标通知书',
  has_acceptance: '含验收报告',
  person_name: '姓名',
  gender: '性别',
  birth_month: '出生年月',
  phone: '联系电话',
  work_start_year: '参加工作年份',
  education: '学历',
  graduation_year: '毕业年份',
  graduation_school: '毕业院校',
  graduation_major: '毕业专业',
  role_title: '岗位',
  title_level: '职称',
  title_major: '职称专业',
  title_cert_no: '职称证号',
  registered_cert_name: '注册资格',
  registered_major: '注册专业',
  registered_cert_no: '注册证号',
  safety_cert_no: '安全考核证',
  cp_level: '阴保等级',
  certificate_name: '证书',
  certificate_level: '等级',
  certificate_no: '证号',
  initial_issue_date: '首证日期',
  issuing_authority: '发证机关',
  scope_summary: '范围',
  social_security_period: '社保时段',
  has_labor_contract: '含劳动合同',
  has_social_security: '含社保',
  employment_status: '在职状态',
  dispatch_status: '当前可派状态',
  current_project: '在建项目',
  available_after: '预计释放日期',
  audit_year: '审计年度',
  audit_firm: '事务所',
  equipment_or_topic: '主题',
  project_type: '工程类型',
  page_role: '角色',
  source_bid_label: '来源标书',
  remarks: '备注',
};

export function formatStructuredFactPills(
  facts: Record<string, StructuredFactValue> | undefined | null,
): Array<{ key: string; text: string }> {
  if (!facts) return [];
  const pills: Array<{ key: string; text: string }> = [];
  for (const [key, value] of Object.entries(facts)) {
    if (value === null || value === undefined || value === '' || value === false) continue;
    const label = STRUCTURED_FACT_LABELS[key] || key;
    if (key === 'employment_status' || key === 'dispatch_status') {
      const options = PERSONNEL_STATUS_OPTIONS[key];
      const option = options.find((entry) => entry.value === value) || options.find((entry) => entry.value === 'unknown');
      if (option) pills.push({ key, text: option.label });
    } else if (value === true) {
      pills.push({ key, text: label });
    } else if (key === 'contract_amount_wan') {
      pills.push({ key, text: `${label} ${value} 万元` });
    } else if (key === 'audit_year' || key === 'signed_year') {
      pills.push({ key, text: `${value} 年` });
    } else if (Array.isArray(value)) {
      if (value.length) pills.push({ key, text: `${label}：${value.join('、')}` });
    } else {
      pills.push({ key, text: `${label}：${value}` });
    }
  }
  return pills;
}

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

export const VERIFICATION_STATUS_META: Record<string, { label: string; tone: string }> = {
  human_verified: { label: '已核定', tone: 'success' },
  ai_extracted: { label: 'AI 已识别', tone: 'info' },
  auto_indexed: { label: '未识别', tone: 'muted' },
  scanned_raw: { label: '未识别', tone: 'muted' },
  pending_review: { label: '需核对', tone: 'warning' },
};

const AUTO_REVIEW_REMARK_PREFIXES = [
  '金额取自发票目录名候选',
  '【原件与台账存在差异待核】',
  '【内网OCR低可信/风险页待核',
  '【需核对】',
];

export function stripAutoReviewRemarks(raw: unknown): string {
  const txt = String(raw ?? '').trim();
  if (!txt) return '';
  return txt
    .split('|')
    .map((s) => s.trim())
    .filter((seg) => seg && !AUTO_REVIEW_REMARK_PREFIXES.some((prefix) => seg.startsWith(prefix)))
    .join(' | ');
}

export function extractArchiveReviewReason(
  facts: Record<string, StructuredFactValue> | undefined | null,
  verificationStatus: string | undefined | null,
  category?: string | null,
  extra?: { client_name?: string | null; amount_wan?: number | null; sign_year?: number | null },
): string {
  if (verificationStatus === 'human_verified') return '';
  const reasons: string[] = [];
  const rawRemarks = String(facts?.remarks ?? '').trim();
  if (rawRemarks) {
    for (const part of rawRemarks.split('|')) {
      const seg = part.trim();
      if (!seg) continue;
      if (seg.startsWith('【需核对】')) {
        reasons.push(seg.replace(/^【需核对】\s*/, ''));
      } else if (seg.startsWith('【内网OCR低可信/风险页待核')) {
        reasons.push(seg.replace(/^【内网OCR低可信\/风险页待核[^】]*】\s*/, ''));
      } else if (seg.startsWith('【原件与台账存在差异待核】')) {
        reasons.push('台账差异：' + seg.replace(/^【原件与台账存在差异待核】\s*/, ''));
      } else if (seg.startsWith('金额取自发票目录名候选') && verificationStatus !== 'ai_extracted') {
        reasons.push('金额取自目录名候选，请核对原件');
      }
    }
  }
  if (category === 'performance_contract' && verificationStatus === 'ai_extracted') {
    const missing: string[] = [];
    const client = String(facts?.client_name ?? extra?.client_name ?? '').trim();
    const amt = facts?.contract_amount_wan ?? extra?.amount_wan;
    const yr = String(facts?.signed_year ?? extra?.sign_year ?? '').trim();
    if (!client) missing.push('缺业主名称');
    if (amt === null || amt === undefined || amt === '' || typeof amt === 'boolean') missing.push('缺合同金额');
    if (!yr) missing.push('缺签订年份');
    for (const m of missing) {
      if (!reasons.some((r) => r.includes(m))) reasons.push(m);
    }
  }
  if (reasons.length === 0 && verificationStatus === 'pending_review') {
    return '待核对原件关键信息';
  }
  return reasons.join('；');
}

export function resolveArchiveFourStatus(
  verificationStatus: string | undefined | null,
  reviewReason: string,
): { key: 'human_verified' | 'needs_review' | 'ai_extracted' | 'unrecognized'; label: string; tone: string } {
  if (verificationStatus === 'human_verified') {
    return { key: 'human_verified', label: '已核定', tone: 'success' };
  }
  if (reviewReason) {
    return { key: 'needs_review', label: '需核对', tone: 'warning' };
  }
  if (verificationStatus === 'ai_extracted') {
    return { key: 'ai_extracted', label: 'AI 已识别', tone: 'info' };
  }
  return { key: 'unrecognized', label: '未识别', tone: 'muted' };
}

export const INGEST_STATUS_META: Record<string, { label: string; tone: string }> = {
  queued: { label: '排队识别', tone: 'info' },
  running: { label: '正在识别文字', tone: 'info' },
  succeeded: { label: '已识别（待核对）', tone: 'success' },
  failed: { label: '识别失败', tone: 'danger' },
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
  queued_active_run_slot: '当前同时制作的任务较多，正在排队等候（最多同时处理 3 个）',
  waiting_model_slot: '正在排队等待 AI 处理，请稍候',
  waiting_ocr_slot: '正在排队等待扫描页文字识别，请稍候',
  waiting_render_slot: '正在排队生成 Word 文件，请稍候',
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

export function formatCny(value: number | string | null | undefined): string {
  if (value == null || value === '') return '-';
  const num = typeof value === 'number' ? value : Number(value);
  if (!Number.isFinite(num) || num < 0) return String(value);
  if (num === 0) return '¥0.00';
  if (num < 0.01) {
    const raw = num.toFixed(6).replace(/0+$/, '');
    const parts = raw.split('.');
    return `¥${parts[0]}.${(parts[1] || '').padEnd(4, '0')}`;
  }
  const raw = num.toFixed(4).replace(/0+$/, '');
  const parts = raw.split('.');
  return `¥${parts[0]}.${(parts[1] || '').padEnd(2, '0')}`;
}

export function formatUsd(value: number | string | null | undefined): string {
  return formatCny(value);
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
