import type { ArchiveExportField } from '@/api/types';

export const archiveFieldLabels: Record<ArchiveExportField, string> = {
  seq: '序号', title: '档案标题', owner: '业主', amount: '合同金额（万元）', sign_year: '签订年份', sign_date: '签订日期',
  service_scope: '服务范围', person_name: '人员姓名', certificate: '证书名称', certificate_level: '证书等级',
  certificate_no: '证书编号', issuing_authority: '发证机关', social_security: '社保时段', audit_year: '审计年度',
  audit_firm: '会计师事务所', valid_through: '有效期至', missing_gaps: '缺件提醒', blank_pending: '留待补',
};

export const archiveProofLabels: Record<string, string> = {
  has_cover: '合同首页', has_scope: '范围页', has_contract_stamp: '合同签章', has_invoice: '发票', has_acceptance: '验收',
  has_award_notice: '中标通知', has_social_security: '社保证明', has_labor_contract: '劳动合同', has_user_proof: '用户证明',
};
export function archiveFactLabel(key: string): string {
  return archiveFieldLabels[key as ArchiveExportField] || key;
}
