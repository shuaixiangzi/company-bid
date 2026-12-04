export interface MarkdownToken { kind: 'text' | 'strong' | 'code'; text: string }
export type MarkdownBlock =
  | { kind: 'paragraph'; content: MarkdownToken[] }
  | { kind: 'heading'; level: number; content: MarkdownToken[] }
  | { kind: 'list'; ordered: boolean; items: MarkdownToken[][] }
  | { kind: 'table'; headers: MarkdownToken[][]; rows: MarkdownToken[][][] };

function inline(text: string): MarkdownToken[] {
  const tokens: MarkdownToken[] = [];
  let offset = 0;
  for (const match of text.matchAll(/`([^`\n]+)`|\*\*([^*\n]+)\*\*/g)) {
    const index = match.index ?? 0;
    if (index > offset) tokens.push({ kind: 'text', text: text.slice(offset, index) });
    tokens.push(match[1] !== undefined ? { kind: 'code', text: match[1] } : { kind: 'strong', text: match[2] });
    offset = index + match[0].length;
  }
  if (offset < text.length) tokens.push({ kind: 'text', text: text.slice(offset) });
  return tokens;
}

const listItem = /^\s*(?:([-+*])|(\d+)[.)])\s+(.+)$/;
const header = /^(#{1,6})\s+(.+)$/;
function cells(line: string): string[] {
  return line.trim().replace(/^\||(?<!\\)\|$/g, '').split(/(?<!\\)\|/).map(value => value.replace(/\\\|/g, '|').trim());
}
function tableStart(lines: string[], i: number): boolean {
  if (!lines[i]?.includes('|') || !lines[i + 1]?.includes('|')) return false;
  const dividers = cells(lines[i + 1]);
  return dividers.length > 1 && dividers.length === cells(lines[i]).length && dividers.every(value => /^:?-{3,}:?$/.test(value));
}

export function parseSafeMarkdown(text: string): MarkdownBlock[] {
  const lines = text.replace(/\r\n?/g, '\n').split('\n');
  const blocks: MarkdownBlock[] = [];
  let i = 0;
  while (i < lines.length) {
    if (!lines[i].trim()) { i++; continue; }
    const heading = lines[i].match(header);
    if (heading) { blocks.push({ kind: 'heading', level: heading[1].length, content: inline(heading[2]) }); i++; continue; }
    if (tableStart(lines, i)) {
      const headers = cells(lines[i]).map(inline);
      const rows: MarkdownToken[][][] = [];
      i += 2;
      while (lines[i]?.includes('|') && lines[i].trim() && !tableStart(lines, i)) {
        const row = cells(lines[i++]);
        rows.push(headers.map((_, index) => inline(row[index] || '')));
      }
      blocks.push({ kind: 'table', headers, rows });
      continue;
    }
    const item = lines[i].match(listItem);
    if (item) {
      const ordered = !!item[2];
      const items: MarkdownToken[][] = [];
      for (let next: RegExpMatchArray | null = item; next && !!next[2] === ordered; next = lines[i]?.match(listItem) ?? null) {
        items.push(inline(next[3]));
        i++;
      }
      blocks.push({ kind: 'list', ordered, items });
      continue;
    }
    const paragraph = [lines[i++]];
    while (lines[i]?.trim() && !header.test(lines[i]) && !listItem.test(lines[i]) && !tableStart(lines, i)) paragraph.push(lines[i++]);
    blocks.push({ kind: 'paragraph', content: inline(paragraph.join('\n')) });
  }
  return blocks;
}
