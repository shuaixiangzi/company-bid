import MarkdownIt from 'markdown-it';
import { materialFileReference, type MaterialFileReference } from '@/utils/materialPreview';

const md = new MarkdownIt({
  html: false,
  breaks: true,
  linkify: false,
  typographer: false,
});

type MdToken = ReturnType<typeof md.parse>[number];

const SAFE_LINK = /^https?:\/\//i;

export type MarkdownNode =
  | { kind: 'text'; text: string }
  | { kind: 'br' }
  | { kind: 'hr' }
  | { kind: 'code_inline'; text: string }
  | { kind: 'code_block'; lang: string; text: string }
  | { kind: 'material_link'; reference: MaterialFileReference; children?: MarkdownNode[] }
  | { kind: 'element'; tag: string; attrs?: Record<string, string>; children: MarkdownNode[] };

function normalizeTableBreaks(source: string): string {
  return source
    .replace(/\r\n?/g, '\n')
    .split('\n')
    .map((line) => (line.includes('|') ? line.replace(/<br\s*\/?>/gi, ' \u2028 ') : line))
    .join('\n');
}

// Older replies sometimes printed the file URL as prose instead of a Markdown link.
function materialLinksInText(text: string): MarkdownNode[] {
  const nodes: MarkdownNode[] = [];
  let offset = 0;
  const candidates = /(?:https?:\/\/[\w.:[\]-]+)?\/company\/materials\/[0-9a-f-]+\/file(?:\?version=\d+)?/g;
  for (const match of text.matchAll(candidates)) {
    const start = match.index!;
    const end = start + match[0].length;
    if (start && !/[\s(\[<"'“‘（【《：，、。；\p{Script=Han}]/u.test(text[start - 1])) continue;
    if (!/^(?:$|[\s)\]>"'”’）】》，。、；：！？]|[.,;!](?=\s|$)|\p{Script=Han})/u.test(text.slice(end))) continue;
    const reference = materialFileReference(match[0]);
    if (!reference) continue;
    if (offset < start) nodes.push({ kind: 'text', text: text.slice(offset, start) });
    nodes.push({ kind: 'material_link', reference });
    offset = end;
  }
  if (offset < text.length) nodes.push({ kind: 'text', text: text.slice(offset) });
  return nodes;
}

function parseInlineTokens(tokens: MdToken[]): MarkdownNode[] {
  const stack: Array<{ tag: string; attrs?: Record<string, string>; reference?: MaterialFileReference; children: MarkdownNode[] }> = [
    { tag: 'root', children: [] },
  ];
  let insideLink = false;

  const push = (node: MarkdownNode) => {
    stack[stack.length - 1].children.push(node);
  };

  for (const token of tokens) {
    if (token.type === 'text') {
      token.content.split('\u2028').forEach((part, idx) => {
        if (idx) push({ kind: 'br' });
        if (insideLink) push({ kind: 'text', text: part });
        else materialLinksInText(part).forEach(push);
      });
    } else if (token.type === 'code_inline') {
      const reference = !insideLink && materialFileReference(token.content);
      push(reference ? { kind: 'material_link', reference } : { kind: 'code_inline', text: token.content });
    } else if (token.type === 'softbreak' || token.type === 'hardbreak') {
      push({ kind: 'br' });
    } else if (token.type === 'strong_open') {
      stack.push({ tag: 'strong', children: [] });
    } else if (token.type === 'em_open') {
      stack.push({ tag: 'em', children: [] });
    } else if (token.type === 's_open') {
      stack.push({ tag: 'del', children: [] });
    } else if (token.type === 'link_open') {
      insideLink = true;
      const rawHref = token.attrGet('href');
      const href = typeof rawHref === 'string' ? rawHref : '';
      const reference = materialFileReference(href);
      if (reference) {
        stack.push({ tag: 'a', reference, children: [] });
      } else if (SAFE_LINK.test(href)) {
        stack.push({ tag: 'a', attrs: { href, target: '_blank', rel: 'noopener noreferrer' }, children: [] });
      } else {
        stack.push({ tag: 'span', children: [] });
      }
    } else if (
      token.type === 'strong_close' ||
      token.type === 'em_close' ||
      token.type === 's_close' ||
      token.type === 'link_close'
    ) {
      if (token.type === 'link_close') insideLink = false;
      if (stack.length > 1) {
        const finished = stack.pop()!;
        if (finished.reference) push({ kind: 'material_link', reference: finished.reference, children: finished.children });
        else push({ kind: 'element', tag: finished.tag, attrs: finished.attrs, children: finished.children });
      }
    } else if (token.content) {
      push({ kind: 'text', text: token.content });
    }
  }

  while (stack.length > 1) {
    const unclosed = stack.pop()!;
    push({ kind: 'element', tag: unclosed.tag, attrs: unclosed.attrs, children: unclosed.children });
  }
  return stack[0].children;
}

const ALLOWED_CONTAINER_TAGS = new Set([
  'p',
  'blockquote',
  'ul',
  'ol',
  'li',
  'h1',
  'h2',
  'h3',
  'h4',
  'h5',
  'h6',
  'table',
  'thead',
  'tbody',
  'tr',
  'th',
  'td',
]);

export function parseMarkdownAst(source: string): MarkdownNode[] {
  const tokens = md.parse(normalizeTableBreaks(source), {});
  const stack: Array<{ tag: string; attrs?: Record<string, string>; children: MarkdownNode[] }> = [
    { tag: 'root', children: [] },
  ];

  const push = (node: MarkdownNode) => {
    stack[stack.length - 1].children.push(node);
  };

  for (const token of tokens) {
    if (token.nesting === 1) {
      let tag = token.tag.toLowerCase();
      if (tag === 'h1') tag = 'h2';
      if (!ALLOWED_CONTAINER_TAGS.has(tag)) tag = 'div';
      const attrs: Record<string, string> = {};
      if (tag === 'th') attrs.scope = 'col';
      if (tag === 'ol') {
        const rawStart = token.attrGet('start');
        if (rawStart !== null && /^\d+$/.test(String(rawStart))) {
          attrs.start = String(rawStart);
        }
      }
      const rawAlign = token.attrGet('style');
      const alignStyle = typeof rawAlign === 'string' ? rawAlign : '';
      if ((tag === 'th' || tag === 'td') && alignStyle && /^text-align:(left|center|right)$/i.test(alignStyle)) {
        attrs.style = alignStyle;
      }
      stack.push({ tag, attrs: Object.keys(attrs).length ? attrs : undefined, children: [] });
    } else if (token.nesting === -1) {
      if (stack.length > 1) {
        const finished = stack.pop()!;
        const node: MarkdownNode = {
          kind: 'element',
          tag: finished.tag,
          attrs: finished.attrs,
          children: finished.children,
        };
        if (finished.tag === 'table') {
          push({ kind: 'element', tag: 'div', attrs: { class: 'assistant-table-wrap' }, children: [node] });
        } else {
          push(node);
        }
      }
    } else if (token.type === 'inline') {
      for (const child of parseInlineTokens(token.children || [])) {
        push(child);
      }
    } else if (token.type === 'fence' || token.type === 'code_block') {
      const lang = (token.info || '').trim().split(/\s+/)[0] || '';
      push({ kind: 'code_block', lang, text: token.content.replace(/\n$/, '') });
    } else if (token.type === 'hr') {
      push({ kind: 'hr' });
    } else if (token.content) {
      push({ kind: 'text', text: token.content });
    }
  }

  while (stack.length > 1) {
    const unclosed = stack.pop()!;
    push({ kind: 'element', tag: unclosed.tag, attrs: unclosed.attrs, children: unclosed.children });
  }
  return stack[0].children;
}
