import { api } from '@/api/client';
import type { MaterialSummary } from '@/api/types';
import { formatBytes, shortHash } from '@/utils/format';

export interface MaterialPreview {
  name: string;
  format: string;
  sourceUrl: string;
  description?: string;
  materialId?: string;
  downloadUrl?: string;
}

export function companySourceUrl(value: string): string | undefined {
  if (!value.startsWith('/company/') || /[\\\s]/.test(value)) return undefined;
  const url = new URL(value, window.location.origin);
  return url.origin === window.location.origin && url.pathname.startsWith('/company/') ? url.pathname + url.search : undefined;
}

export function materialPreview(item: Pick<MaterialSummary, 'name' | 'format' | 'material_id' | 'version' | 'filename' | 'size_bytes' | 'sha256'>): MaterialPreview {
  return {
    name: item.name,
    format: item.format,
    materialId: item.material_id,
    sourceUrl: api.materialFileUrl(item.material_id, { version: item.version }),
    downloadUrl: api.materialFileUrl(item.material_id, { version: item.version, download: true }),
    description: `${item.filename} · ${formatBytes(item.size_bytes)} · v${item.version} · ${shortHash(item.sha256, 12)}`,
  };
}

export function imageFormat(format: string): boolean {
  return ['png', 'jpg', 'jpeg'].includes(format);
}
