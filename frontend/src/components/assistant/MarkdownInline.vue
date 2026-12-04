<script setup lang="ts">
import type { MarkdownToken } from '@/utils/safeMarkdown';
defineProps<{ tokens: MarkdownToken[] }>();
</script>
<template>
  <template v-for="token in tokens"><strong v-if="token.kind === 'strong'">{{ token.text }}</strong><code v-else-if="token.kind === 'code'">{{ token.text }}</code><template v-else>{{ token.text }}</template></template>
</template>
