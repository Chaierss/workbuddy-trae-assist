<script setup lang="ts">
import { ref, watch } from "vue";
import { Loader2, X } from "lucide-vue-next";
import { t } from "../../lib/i18n";
import { useOverlayDismiss } from "../../lib/overlay";

/**
 * 逐字段合并同号：保留哪条由后端决定，但「备注取谁、分组取谁」可以自己挑。
 *
 * 为什么需要它：同号的几条记录往往是分批导入的，备注和分组各写了一半；
 * 默认规则只会在保留条为空时继承，用户没法把「A 的备注 + B 的分组」合到一起。
 */
interface MergeFieldRow {
  accountId: string;
  displayName: string;
  externalId: string;
  note: string;
  groupName: string;
  lastUsedAt: string | null;
}

const props = defineProps<{
  open: boolean;
  /** 这组同号的候选记录（保留条也在内）。 */
  rows: MergeFieldRow[];
  /** 后端会保留的那条：默认全取它的值。 */
  keepId: string;
  busy?: boolean;
}>();

const emit = defineEmits<{
  close: [];
  /** `fields` 只带「与保留条不同」的项：`{note: accountId}` / `{groupName: accountId}`。 */
  confirm: [fields: Record<string, string>];
}>();

const noteFrom = ref("");
const groupFrom = ref("");

const panel = ref<HTMLElement | null>(null);
useOverlayDismiss({ isOpen: () => props.open, onClose: () => emit("close"), panel });

watch(
  () => [props.open, props.keepId, props.rows.length] as const,
  () => {
    noteFrom.value = props.keepId;
    groupFrom.value = props.keepId;
  },
  { immediate: true },
);

function submit(): void {
  const fields: Record<string, string> = {};
  if (noteFrom.value && noteFrom.value !== props.keepId) fields.note = noteFrom.value;
  if (groupFrom.value && groupFrom.value !== props.keepId) fields.groupName = groupFrom.value;
  emit("confirm", fields);
}

function valueOf(row: MergeFieldRow, field: "note" | "groupName"): string {
  const value = field === "note" ? row.note : row.groupName;
  return value || (field === "note" ? t("accounts.merge.noNote") : t("accounts.groupNone"));
}
</script>

<template>
  <Teleport to="body">
    <div
      v-if="open"
      class="fixed inset-0 z-[var(--z-modal-nested)] grid place-items-center p-4 sm:p-6"
      @click.self="emit('close')"
    >
      <div
        ref="panel"
        role="dialog"
        aria-modal="true"
        tabindex="-1"
        class="max-h-[calc(100vh-2rem)] w-full max-w-[min(560px,calc(100vw-2rem))] overflow-y-auto rounded-card border border-line bg-surface p-5 shadow-float"
      >
        <div class="flex items-start justify-between gap-3">
          <div>
            <h2 class="text-title font-semibold text-ink">{{ t("accounts.merge.title") }}</h2>
            <p class="mt-1 text-body-sm leading-relaxed text-muted">
              {{ t("accounts.merge.desc", { count: rows.length }) }}
            </p>
          </div>
          <button
            type="button"
            class="shrink-0 rounded-control p-1 text-muted transition-colors hover:bg-line-soft hover:text-ink"
            :aria-label="t('common.close')"
            @click="emit('close')"
          >
            <X :size="15" :stroke-width="2" />
          </button>
        </div>

        <div class="mt-4">
          <div class="text-caption text-muted">{{ t("accounts.merge.note") }}</div>
          <div class="mt-1.5 space-y-1">
            <label
              v-for="row in rows"
              :key="`note-${row.accountId}`"
              class="flex cursor-pointer items-center gap-2 rounded-control border border-line px-2.5 py-1.5 transition-colors hover:border-line-strong"
            >
              <input
                type="radio"
                :checked="noteFrom === row.accountId"
                class="shrink-0 accent-[var(--color-brand)]"
                @change="noteFrom = row.accountId"
              />
              <span class="min-w-0 flex-1 truncate text-body-sm text-ink">
                {{ valueOf(row, "note") }}
              </span>
              <span class="shrink-0 text-micro text-muted">
                {{ row.displayName }}
                <template v-if="row.accountId === keepId">· {{ t("accounts.merge.keep") }}</template>
              </span>
            </label>
          </div>
        </div>

        <div class="mt-4">
          <div class="text-caption text-muted">{{ t("accounts.merge.group") }}</div>
          <div class="mt-1.5 space-y-1">
            <label
              v-for="row in rows"
              :key="`group-${row.accountId}`"
              class="flex cursor-pointer items-center gap-2 rounded-control border border-line px-2.5 py-1.5 transition-colors hover:border-line-strong"
            >
              <input
                type="radio"
                :checked="groupFrom === row.accountId"
                class="shrink-0 accent-[var(--color-brand)]"
                @change="groupFrom = row.accountId"
              />
              <span class="min-w-0 flex-1 truncate text-body-sm text-ink">
                {{ valueOf(row, "groupName") }}
              </span>
              <span class="shrink-0 text-micro text-muted">
                {{ row.displayName }}
                <template v-if="row.accountId === keepId">· {{ t("accounts.merge.keep") }}</template>
              </span>
            </label>
          </div>
        </div>

        <div class="mt-4 flex justify-end gap-2">
          <button
            type="button"
            class="rounded-control border border-line px-3.5 py-2 text-body-sm text-ink-soft transition-colors hover:border-line-strong hover:text-ink"
            @click="emit('close')"
          >
            {{ t("common.cancel") }}
          </button>
          <button
            type="button"
            class="inline-flex items-center gap-1.5 rounded-control bg-brand px-3.5 py-2 text-body-sm font-medium text-white transition-colors hover:bg-brand-dark disabled:opacity-60"
            :disabled="busy"
            @click="submit"
          >
            <Loader2 v-if="busy" :size="12" :stroke-width="2" class="animate-spin" />
            {{ busy ? t("accounts.merge.merging") : t("accounts.merge.confirm") }}
          </button>
        </div>
      </div>
    </div>
  </Teleport>
</template>
