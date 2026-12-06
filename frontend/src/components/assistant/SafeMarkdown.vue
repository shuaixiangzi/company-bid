<script lang="ts">
import { computed, defineComponent, h, type VNodeChild } from 'vue';
import { CodeHighlighter } from 'ant-design-x-vue';
import Icon from '@/components/Icon.vue';
import type { MaterialFileReference } from '@/utils/materialPreview';
import { parseMarkdownAst, type MarkdownNode } from '@/utils/safeMarkdown';

export default defineComponent({
  name: 'SafeMarkdown',
  props: {
    text: { type: String, required: true },
  },
  emits: { preview: (_reference: MaterialFileReference) => true },
  setup(props, { emit }) {
    const ast = computed(() => parseMarkdownAst(props.text));

    function renderNodes(nodes: MarkdownNode[], prefix: string): VNodeChild[] {
      return nodes.map((node, index) => {
        const key = `${prefix}-${index}`;
        if (node.kind === 'text') return node.text;
        if (node.kind === 'br') return h('br', { key });
        if (node.kind === 'hr') return h('hr', { key, class: 'assistant-md-hr' });
        if (node.kind === 'material_link') {
          const href = new URL(node.reference.sourceUrl, window.location.origin).href;
          return h('a', {
            key, href, class: 'assistant-material-link', target: '_blank', rel: 'noopener noreferrer',
            title: '预览原件',
            onClick(event: MouseEvent) {
              if (event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
              event.preventDefault();
              emit('preview', node.reference);
            },
          }, [
            h(Icon, { name: 'eye', size: 15 }),
            ...(node.children?.length ? renderNodes(node.children, key) : ['预览原件']),
          ]);
        }
        if (node.kind === 'code_inline') return h('code', { key, class: 'assistant-md-inline-code' }, node.text);
        if (node.kind === 'code_block') {
          return h(
            CodeHighlighter,
            {
              key,
              lang: node.lang || 'text',
              class: 'assistant-ax-code',
            },
            { default: () => node.text },
          );
        }
        const attrs: Record<string, unknown> = { key, ...(node.attrs || {}) };
        if (node.tag === 'table') attrs.class = 'table';
        return h(node.tag, attrs, renderNodes(node.children, key));
      });
    }

    return () => h('div', { class: 'assistant-prose' }, renderNodes(ast.value, 'md'));
  },
});
</script>
