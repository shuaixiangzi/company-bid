import type { MaterialCategory, MaterialSummary, StructuredFactValue } from '@/api/types';
import { PERSONNEL_FACT_KEYS, STRUCTURED_FACT_SCHEMAS } from '@/utils/format';

export function resetFactsObject(target: Record<string, string | boolean>, category: MaterialCategory, source?: Record<string, StructuredFactValue>) {
  for (const key of Object.keys(target)) {
    delete target[key];
  }
  for (const spec of STRUCTURED_FACT_SCHEMAS[category] || []) {
    const val = source?.[spec.key];
    if (spec.kind === 'boolean') {
      target[spec.key] = val === true;
    } else if (spec.kind === 'select') {
      target[spec.key] = spec.options?.find((option) => option.value === val)?.value ?? 'unknown';
    } else {
      target[spec.key] = val != null ? String(val) : '';
    }
  }
}

export function collectStructuredFacts(
  draft: Record<string, string | boolean>,
  category: MaterialCategory,
): Record<string, StructuredFactValue> {
  const out: Record<string, StructuredFactValue> = {};
  for (const spec of STRUCTURED_FACT_SCHEMAS[category] || []) {
    const raw = draft[spec.key];
    if (spec.kind === 'boolean') {
      if (raw === true) out[spec.key] = true;
    } else if (spec.kind === 'number') {
      const text = String(raw ?? '').trim();
      if (!text) continue;
      const num = Number(text);
      if (Number.isFinite(num)) out[spec.key] = num;
    } else {
      const text = String(raw ?? '').trim();
      if (text) out[spec.key] = text;
    }
  }
  return out;
}

export function materialDisplayFacts(material: Pick<MaterialSummary, 'category' | 'structured_facts' | 'personnel_status'>) {
  const facts = { ...material.structured_facts };
  if (material.category !== 'personnel_social_security') return facts;
  if (material.personnel_status) {
    for (const key of PERSONNEL_FACT_KEYS) delete facts[key];
    Object.assign(facts, material.personnel_status);
  }
  facts.employment_status ??= 'unknown';
  facts.dispatch_status ??= 'unknown';
  return facts;
}

export function makeAutoGroupKey(category: MaterialCategory, title: string): string {
  const prefixMap: Record<MaterialCategory, string> = {
    business_license: 'lic',
    qualification_certificate: 'qual',
    personnel_social_security: 'staff',
    performance_contract: 'perf',
    financial_audit: 'audit',
    technical_reference: 'tech',
    other: 'grp',
  };
  const ascii = title
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-+|-+$/g, '')
    .slice(0, 28);
  const stamp = Date.now().toString(36).slice(-5);
  return `${prefixMap[category]}-${ascii || stamp}`;
}

export function parseTags(raw: string): string[] {
  return Array.from(
    new Set(
      raw
        .split(/[,，、\s]+/)
        .map((s) => s.trim())
        .filter(Boolean),
    ),
  );
}

export function parsePages(raw: string): number[] | null {
  const cleaned = raw.trim();
  if (!cleaned) return null;
  const nums = cleaned
    .split(/[,，\s]+/)
    .map((s) => Number(s.trim()))
    .filter((n) => Number.isInteger(n) && n >= 1);
  if (!nums.length) return null;
  return Array.from(new Set(nums)).sort((a, b) => a - b);
}


