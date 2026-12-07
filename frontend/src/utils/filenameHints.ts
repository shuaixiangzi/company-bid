/**
 * Zero-cost client-side filename hint extractor for manual uploads.
 * Values are strictly UNVERIFIED candidates (`filename_hint`) that operators should
 * check against the scanned original; they prevent blank multi-file uploads from
 * becoming invisible to structured archive search.
 */

export interface FilenameHints {
  person_name?: string;
  certificate_name?: string;
  certificate_level?: string;
  page_role?: string;
  social_security_period?: string;
  has_social_security?: boolean;
  has_labor_contract?: boolean;
  valid_through?: string;
}

const NON_PERSON = new Set([
  '人员', '社保', '历史', '毕业证', '毕业证书', '学位证', '学位证书', '职称证', '职称证书',
  '中级职称', '高级职称', '初级职称', '职业证书', '资格证书', '培训证书', '劳动合同',
  '社会保险', '参保证明', '参保明细', '缴费证明', '资料员', '施工员', '预算员', '质量员',
  '安全员', '技术员', '项目经理', '营业执照', '开户许可', '资质证书', '合同', '业绩',
  '附件', '扫描', '原件', '副本', '正面', '反面', '人员资质', '阴极保护',
]);

function pad2(n: string): string {
  return n.padStart(2, '0');
}

function validIsoDate(y: string, m: string, d: string): string | undefined {
  const yi = Number(y);
  const mi = Number(m);
  const di = Number(d);
  if (yi < 1900 || yi > 2100 || mi < 1 || mi > 12 || di < 1 || di > 31) return undefined;
  const dt = new Date(Date.UTC(yi, mi - 1, di));
  if (dt.getUTCFullYear() !== yi || dt.getUTCMonth() !== mi - 1 || dt.getUTCDate() !== di) return undefined;
  return `${y}-${pad2(m)}-${pad2(d)}`;
}

export function inferFilenameHints(filename: string, category: string): FilenameHints {
  const stem = filename.replace(/\.[^.]+$/, '').normalize('NFKC').trim();
  if (!stem) return {};
  const hints: FilenameHints = {};
  let parts = stem.split(/[_\-\s·]+/).map((p) => p.trim()).filter(Boolean);
  if (parts.length > 1 && /^[A-Za-z]?\d{1,3}$/.test(parts[0])) {
    parts = parts.slice(1);
  }

  const expiry = stem.match(
    /(?:有效期至?|到期|已过期)[_:\-：]?\s*((?:19|20)\d{2})[-./年](1[0-2]|0?[1-9])[-./月](3[01]|[12]\d|0?[1-9])(?!\d)/,
  );
  if (expiry) {
    const iso = validIsoDate(expiry[1], expiry[2], expiry[3]);
    if (iso) hints.valid_through = iso;
  }

  const ssRange = stem.match(
    /(?<!\d)((?:19|20)\d{2})[-./年](1[0-2]|0?[1-9])月?\s*(?:至|到|~|～)\s*((?:19|20)\d{2})[-./年](1[0-2]|0?[1-9])(?!\d)月?/,
  );
  if (ssRange) {
    hints.social_security_period = `${ssRange[1]}-${pad2(ssRange[2])}至${ssRange[3]}-${pad2(ssRange[4])}`;
  }

  if (category === 'personnel_social_security') {
    let rest = parts;
    if (parts.length && /^[\u4e00-\u9fff]{2,4}$/.test(parts[0]) && !NON_PERSON.has(parts[0]) && !/[证表图单页函章书]/.test(parts[0])) {
      hints.person_name = parts[0];
      rest = parts.slice(1);
    }
    const upper = rest.join(' ').toUpperCase();
    if (/社保|社会保险|参保证明|参保明细|缴费证明/.test(stem)) {
      hints.page_role = '社保证明';
      hints.has_social_security = true;
    } else if (stem.includes('劳动合同')) {
      hints.page_role = '劳动合同';
      hints.has_labor_contract = true;
    } else if (/毕业证|学位证|学历/.test(stem)) {
      hints.page_role = '学历学位';
      const hit = rest.find((p) => /毕业证|学位证/.test(p)) || rest[0];
      if (hit) hints.certificate_name = hit;
    } else if (stem.includes('职称')) {
      hints.page_role = '职称证书';
      const hit = rest.find((p) => p.includes('职称')) || rest[0];
      if (hit) hints.certificate_name = hit;
    } else if (/(?:CPL?[1-4]|AMPP|NACE)/.test(upper)) {
      hints.page_role = '专业认证';
      const hit = rest.find((p) => !/^(?:有效期|已过期|\d{4})/.test(p));
      if (hit) hints.certificate_name = hit;
    } else if (/建造师|安全员|安全生产考核|资料员|预算员|施工员|质量员|资格证|上岗证/.test(stem)) {
      hints.page_role = '职业证书';
      const hit = rest.find((p) => /[证师员]/.test(p));
      if (hit) hints.certificate_name = hit;
    }

    const cp = stem.match(/(?<![A-Za-z0-9])(CPL?[1-4])(?![A-Za-z0-9])/i);
    if (cp) {
      hints.certificate_level = cp[1].toUpperCase();
    } else {
      for (const lvl of ['正高', '副高', '高级', '中级', '初级', '助理'] as const) {
        if (stem.includes(`${lvl}职称`) || stem.includes(`${lvl}工程师`)) {
          hints.certificate_level = lvl === '副高' ? '高级' : lvl === '助理' ? '初级' : lvl;
          break;
        }
      }
    }
  } else if (category === 'qualification_certificate') {
    const first = parts.find((p) => !/^(?:已过期|有效期|发证|\d{4}[-./]\d{1,2})/.test(p));
    if (first) hints.certificate_name = first;
    hints.page_role = '资质证书';
  }
  return hints;
}

export function mergePerFileHints(
  baseFacts: Record<string, unknown>,
  file: File,
  category: string,
): { facts: Record<string, unknown>; validThrough?: string; appliedKeys: string[] } {
  const hints = inferFilenameHints(file.name, category);
  const merged: Record<string, unknown> = { ...baseFacts };
  const appliedKeys: string[] = [];
  for (const key of [
    'person_name',
    'certificate_name',
    'certificate_level',
    'page_role',
    'social_security_period',
    'has_social_security',
    'has_labor_contract',
  ] as const) {
    const val = hints[key];
    if (val !== undefined && (merged[key] === undefined || merged[key] === '' || merged[key] === null)) {
      merged[key] = val;
      appliedKeys.push(key);
    }
  }
  return {
    facts: merged,
    validThrough: hints.valid_through,
    appliedKeys,
  };
}
