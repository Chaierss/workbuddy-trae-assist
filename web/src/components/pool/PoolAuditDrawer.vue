<script setup lang="ts">
import { computed, ref, watch } from "vue";
import { Loader2, RotateCcw, X } from "lucide-vue-next";
import { api, type PoolAuditEntry } from "../../api";
import { formatTime } from "../../api";
import { t, type MessageKey } from "../../lib/i18n";
import { useOverlayDismiss } from "../../lib/overlay";
import { pushToast, toastError, toastSuccess } from "../../lib/toast";

/**
 * 号池操作审计抽屉：回答「刚才那批改动能不能退回去」。
 *
 * 只列本工具发起的写操作；回滚是尽力而为 —— 用户后来手动改过的号不覆盖，
 * 只报冲突。合并的回滚是「把条目从回收站找回」，不是精确逆运算，按钮文案照此写。
 */
const props = defineProps<{ open: boolean }>();

const emit = defineEmits<{
  close: [];
  /** 回滚成功后通知页面整表重读：卡片、统计与洞察必须同时更新。 */
  changed: [];
}>();

const panel = ref<HTMLElement | null>(null);
useOverlayDismiss({ isOpen: () => props.open, onClose: () => emit("close"), panel });

const ACTION_LABEL: Record<string, MessageKey> = {
  group: "accounts.audit.action.group",
  note: "accounts.audit.action.note",
  merge: "accounts.audit.action.merge",
  run: "accounts.audit.action.run",
  export: "accounts.audit.action.export",
};

const items = ref<PoolAuditEntry[]>([]);
const loading = ref(false);
const error = ref("");
const busyId = ref("");

const rows = computed(() => items.value);

function actionLabel(action: string): string {
  const key = ACTION_LABEL[action];
  return key ? t(key) : action;
}

async function load(): Promise<void> {
  loading.value = true;
  error.value = "";
  try {
    items.value = (await api.poolAudit(80)).items;
  } catch (cause) {
    error.value = (cause as Error).message;
  } finally {
    loading.value = false;
  }
}

watch(
  () => props.open,
  (open) => {
    if (open) void load();
  },
  { immediate: true },
);

async function undo(entry: PoolAuditEntry): Promise<void> {
  if (busyId.value) return;
  busyId.value = entry.id;
  try {
    const result = await api.undoPoolAudit(entry.id);
    toastSuccess(t("accounts.audit.undoDone", { restored: result.restored, skipped: result.skipped }));
    if (result.conflicts.length) {
      pushToast(t("accounts.audit.undoConflict", { count: result.conflicts.length }));
    }
    emit("changed");
    await load();
  } catch (cause) {
    toastError(t("accounts.audit.undoFailed", { reason: (cause as Error).message }));
  } finally {
    busyId.value = "";
  }
}
</script>

<template>
  <Teleport to="body">
    <div v-if="open" class="fixed inset-0 z-[var(--z-drawer)]" @click.self="emit('close')">
      <aside
        ref="panel"
        role="dialog"
        aria-modal="true"
        tabindex="-1"
        class="absolute inset-y-0 right-0 flex w-full max-w-[520px] flex-col border-l border-line bg-surface shadow-2xl"
      >
        <header class="flex items-start gap-2 border-b border-line-soft px-4 py-3">
          <div class="min-w-0 flex-1">
            <div class="text-body font-semibold text-ink">{{ t("accounts.audit.title") }}</div>
            <div class="mt-0.5 text-caption leading-relaxed text-muted">
              {{ t("accounts.audit.desc") }}
            </div>
          </div>
          <button
            type="button"
            class="grid size-7 shrink-0 place-items-center rounded-control text-muted transition-colors hover:bg-line-soft hover:text-ink"
            :aria-label="t('common.close')"
            @click="emit('close')"
          >
            <X :size="15" :stroke-width="1.9" />
          </button>
        </header>

        <div class="flex-1 overflow-y-auto px-4 py-3">
          <p v-if="loading && !rows.length" class="py-8 text-center text-body-sm text-muted">
            {{ t("accounts.audit.loading") }}
          </p>
          <p v-else-if="error" class="py-8 text-center text-body-sm text-warn">
            {{ t("accounts.audit.failed", { reason: error }) }}
          </p>
          <p v-else-if="!rows.length" class="py-8 text-center text-body-sm text-muted">
            {{ t("accounts.audit.empty") }}
          </p>

          <ul v-else class="space-y-1.5">
            <li
              v-for="entry in rows"
              :key="entry.id"
              class="rounded-control border border-line px-3 py-2"
            >
              <div class="flex flex-wrap items-center gap-x-2 gap-y-1">
                <span class="shrink-0 rounded-badge bg-line-soft px-1.5 py-px text-micro text-ink-soft">
                  {{ actionLabel(entry.action) }}
                </span>
                <span class="min-w-0 flex-1 truncate text-body-sm text-ink" :title="entry.note">
                  {{ entry.note || t("accounts.audit.accounts", { count: entry.accountIds.length }) }}
                </span>
                <span class="shrink-0 text-micro text-muted">{{ formatTime(entry.at) }}</span>
              </div>
              <div class="mt-1 flex items-center gap-2">
                <span class="min-w-0 flex-1 truncate text-caption text-muted">
                  {{ t("accounts.audit.accounts", { count: entry.accountIds.length }) }}
                  <template v-if="entry.after.length">
                    · {{ entry.after.map((item) => item.displayName).slice(0, 3).join(" / ") }}
                  </template>
                </span>
                <span v-if="entry.undoneAt" class="shrink-0 text-micro text-muted">
                  {{ t("accounts.audit.undone") }}
                </span>
                <button
                  v-else-if="entry.reversible"
                  type="button"
                  class="inline-flex shrink-0 items-center gap-1 rounded-control border border-line px-2 py-0.5 text-caption text-ink-soft transition-colors hover:border-line-strong hover:text-ink disabled:opacity-60"
                  :disabled="Boolean(busyId)"
                  @click="undo(entry)"
                >
                  <Loader2
                    v-if="busyId === entry.id"
                    :size="11"
                    :stroke-width="2"
                    class="animate-spin"
                  />
                  <RotateCcw v-else :size="11" :stroke-width="2" />
                  {{ busyId === entry.id ? t("accounts.audit.undoing") : t("accounts.audit.undo") }}
                </button>
                <span v-else class="shrink-0 text-micro text-muted">
                  {{ t("accounts.audit.irreversible") }}
                </span>
              </div>
            </li>
          </ul>
        </div>
      </aside>
    </div>
  </Teleport>
</template>
