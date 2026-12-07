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

export interface MaterialFileReference {
  materialId: string;
  version?: number;
  sourceUrl: string;
}

export type MaterialPreviewTarget = MaterialPreview | MaterialFileReference;

export function materialFileReference(href: string): MaterialFileReference | undefined {
  const origin = window.location.origin;
  const path = href.startsWith(origin + '/') ? href.slice(origin.length) : href;
  const match = /^\/company\/materials\/([0-9a-f]{32}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\/file(?:\?version=([1-9]\d{0,9}))?$/.exec(path);
  if (!match) return undefined;
  const version = match[2] ? Number(match[2]) : undefined;
  if (version !== undefined && version > 2147483647) return undefined;
  return { materialId: match[1], version, sourceUrl: path };
}

export function companySourceUrl(value: string): string | undefined {
  if (!value.startsWith('/company/') || /[\\\s]/.test(value)) return undefined;
  const url = new URL(value, window.location.origin);
  return url.origin === window.location.origin && url.pathname.startsWith('/company/') ? url.pathname + url.search : undefined;
}

export function companyThumbUrl(value: string): string | undefined {
  const safe = companySourceUrl(value);
  if (!safe) return undefined;
  const url = new URL(safe, window.location.origin);
  url.searchParams.set('thumb', '1');
  return url.pathname + url.search;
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
  return ['png', 'jpg', 'jpeg'].includes((format || '').toLowerCase());
}
