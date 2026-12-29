<script setup lang="ts">
import { computed, nextTick, ref, watch } from "vue";
import { t } from "../lib/i18n";
import { useOverlayDismiss } from "../lib/overlay";

/**
 * 确认弹层。键盘与读屏的事交给 `useOverlayDismiss` 统一处理
 * （Esc 关闭、Tab 圈禁、焦点返回、背景滚动锁），这里只负责：
 * - `role="dialog"` + `aria-modal` + 标题/说明关联，读屏能正确播报；
 * - 打开时把焦点放到安全的按钮上（危险操作先给「取消」）。
 */
const props = withDefaults(
  defineProps<{
    open: boolean;
    title: string;
    message: string;
    confirmText?: string;
    tone?: "brand" | "danger";
    busy?: boolean;
    /** 层级：默认与 --z-modal 一致；叠在其它模态里时传更大的值（如回收站里 1002）。 */
    zIndex?: number;
  }>(),
  // 默认直接压到模态层：50 会落在侧栏（z-200）和下拉（z-900）下面。
  { tone: "brand", busy: false, zIndex: 1001 },
);

const emit = defineEmits<{ confirm: []; cancel: [] }>();

const panel = ref<HTMLElement | null>(null);

const titleId = computed(() => `confirm-title-${props.title.replace(/\W+/g, "-")}`);
const messageId = computed(() => `confirm-message-${props.title.replace(/\W+/g, "-")}`);

function focusable(): HTMLElement[] {
  if (!panel.value) return [];
  return Array.from(
    panel.value.querySelectorAll<HTMLElement>(
      'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])',
    ),
  );
}

watch(
  () => props.open,
  async (open) => {
    if (!open) return;
    await nextTick();
    const nodes = focusable();
    // 危险操作的默认焦点给「取消」，避免回车误删。
    const target = props.tone === "danger" ? nodes[0] : nodes[nodes.length - 1];
    (target ?? panel.value)?.focus();
  },
);

useOverlayDismiss({
  isOpen: () => props.open,
  onClose: () => {
    if (!props.busy) emit("cancel");
  },
  panel,
});
</script>

<template>
  <Teleport to="body">
    <div
      v-if="open"
      class="fixed inset-0 grid place-items-center p-4"
      :style="{ zIndex }"
      @click.self="emit('cancel')"
    >
      <div
        ref="panel"
        role="dialog"
        aria-modal="true"
        :aria-labelledby="titleId"
        :aria-describedby="messageId"
        tabindex="-1"
        class="max-h-[calc(100vh-2rem)] w-full max-w-[min(430px,calc(100vw-2rem))] overflow-y-auto rounded-card border border-line bg-surface p-5 shadow-float"
      >
        <h3 :id="titleId" class="text-title font-semibold text-ink">{{ title }}</h3>
        <p :id="messageId" class="mt-2 whitespace-pre-line text-body leading-relaxed text-ink-soft">
          {{ message }}
        </p>
        <div class="mt-5 flex justify-end gap-2">
          <button
            type="button"
            class="rounded-control border border-line px-3.5 py-2 text-body text-ink-soft transition-colors hover:border-line-strong hover:text-ink"
            :disabled="busy"
            @click="emit('cancel')"
          >
            {{ t("common.cancel") }}
          </button>
          <button
            type="button"
            class="rounded-control px-3.5 py-2 text-body font-medium text-white transition-colors disabled:opacity-60"
            :class="tone === 'danger' ? 'bg-danger hover:bg-danger-dark' : 'bg-brand hover:bg-brand-dark'"
            :disabled="busy"
            @click="emit('confirm')"
          >
            {{ busy ? t("dialog.processing") : confirmText || t("common.confirm") }}
          </button>
        </div>
      </div>
    </div>
  </Teleport>
</template>
