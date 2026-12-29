<script setup lang="ts">
import { computed, ref, watch } from "vue";
import { useRouter } from "vue-router";
import { CircleAlert, History, Loader2 } from "lucide-vue-next";
import { api, formatTime, type TimelineEntry, type TimelineKind } from "../api";
import { t, type MessageKey } from "../lib/i18n";
import { useOverlayDismiss } from "../lib/overlay";
import { pushToast, toastError, toastSuccess } from "../lib/toast";
import { runTask } from "../stores/tasks";

/**
 * 账号时间线：巡检 / 切号 / 活动 / 健康事件合并成一条倒序时间轴。
 *
 * 只读展示；条目上的「下一步」复用既有接口（续期走 /credentials/refresh，
 * 补跑走 /activities/run，健康事件回健康中心处理），不在这里写第二套修复逻辑。
 */
const props = defineProps<{
  open: boolean;
  accountId: string | null;
  accountName?: string;
}>();

const emit = defineEmits<{ close: [] }>();

const panel = ref<HTMLElement | null>(null);
useOverlayDismiss({ isOpen: () => props.open, onClose: close, panel });

const router = useRouter();

const PAGE_SIZE = 40;

const loading = ref(false);
const loadingMore = ref(false);
const error = ref("");
const items = ref<TimelineEntry[]>([]);
const nextBefore = ref<string | null>(null);
const filter = ref<"all" | TimelineKind>("all");
const busyId = ref("");

const KIND_LABEL: Record<TimelineKind, MessageKey> = {
  probe: "dialog.timeline.kindProbe",
  switch: "dialog.timeline.kindSwitch",
  activity: "dialog.timeline.kindActivity",
  health: "dialog.timeline.kindHealth",
};

const TONE_CLASS: Record<TimelineEntry["tone"], string> = {
  ok: "text-brand-dark",
  warn: "text-warn",
  bad: "text-danger",
  info: "text-ink-soft",
};

const counts = computed<Record<"all" | TimelineKind, number>>(() => {
  const base = { all: items.value.length, probe: 0, switch: 0, activity: 0, health: 0 };
  for (const entry of items.value) base[entry.kind] += 1;
  return base;
});

const visible = computed(() =>
  filter.value === "all"
    ? items.value
    : items.value.filter((entry) => entry.kind === filter.value),
);

async function load(): Promise<void> {
  if (!props.accountId) return;
  loading.value = true;
  error.value = "";
  items.value = [];
  nextBefore.value = null;
  try {
    const page = await api.accountTimeline(props.accountId, { limit: PAGE_SIZE });
    items.value = page.items;
    nextBefore.value = page.nextBefore;
  } catch (cause) {
    error.value = cause instanceof Error ? cause.message : String(cause);
  } finally {
    loading.value = false;
  }
}

async function loadMore(): Promise<void> {
  if (!props.accountId || !nextBefore.value || loadingMore.value) return;
  loadingMore.value = true;
  try {
    const page = await api.accountTimeline(props.accountId, {
      limit: PAGE_SIZE,
      before: nextBefore.value,
    });
    // 后端已按游标切过；这里再按 id 去一次重，翻页时不会出现重复行。
    const seen = new Set(items.value.map((entry) => entry.id));
    items.value = [...items.value, ...page.items.filter((entry) => !seen.has(entry.id))];
    nextBefore.value = page.nextBefore;
  } catch (cause) {
    toastError(cause instanceof Error ? cause.message : String(cause));
  } finally {
    loadingMore.value = false;
  }
}

function actionLabel(action: TimelineEntry["action"]): MessageKey {
  if (action === "renew") return "dialog.timeline.actRenew";
  if (action === "rerun") return "dialog.timeline.actRerun";
  return "dialog.timeline.actOpenHealth";
}

async function runAction(entry: TimelineEntry): Promise<void> {
  const accountId = props.accountId;
  if (!accountId || busyId.value) return;
  if (entry.action === "openHealth") {
    emit("close");
    await router.push("/health");
    return;
  }
  busyId.value = entry.id;
  try {
    if (entry.action === "renew") {
      await runTask({
        kind: "credential-due",
        title: t("tasks.credentialRefresh"),
        run: () => api.refreshCredentials("force", [accountId]),
        message: t("tasks.receiptCredential", { count: 1 }),
      });
      toastSuccess(t("dialog.timeline.renewDone"));
    } else if (entry.action === "rerun") {
      const key = entry.payload.key;
      const report = await runTask({
        kind: "activity-run",
        title: t("tasks.runActivities"),
        run: () => api.runActivities([accountId], key ? [key] : undefined),
        message: t("tasks.receiptRun", { count: 1 }),
      });
      if (report.summary.failed) toastError(t("dialog.timeline.rerunFailed"));
      else pushToast(t("dialog.timeline.rerunDone", { key: key ?? "" }));
    }
    await load();
  } catch (cause) {
    toastError(t("dialog.timeline.actionFailed", { message: (cause as Error).message }));
  } finally {
    busyId.value = "";
  }
}

watch(
  () => [props.open, props.accountId] as const,
  ([open]) => {
    if (!open) return;
    filter.value = "all";
    void load();
  },
);

function close(): void {
  emit("close");
}
</script>

<template>
  <Teleport to="body">
    <div
      v-if="open"
      class="fixed inset-0 z-[var(--z-modal)] grid place-items-center p-4 sm:p-6"
      @click.self="close"
    >
      <div
        ref="panel"
        role="dialog"
        aria-modal="true"
        tabindex="-1"
        class="max-h-[calc(100vh-2rem)] w-full max-w-[min(620px,calc(100vw-2rem))] overflow-y-auto rounded-card border border-line bg-surface p-5 shadow-float"
      >
        <h2 class="flex items-center gap-2 text-title font-semibold text-ink">
          <History :size="17" :stroke-width="1.9" class="text-brand" />
          {{ t("dialog.timeline.title", { name: accountName || accountId || "" }) }}
        </h2>
        <p class="mt-1.5 text-body-sm leading-relaxed text-muted">
          {{ t("dialog.timeline.desc") }}
        </p>

        <div v-if="!loading && !error" class="mt-3 flex flex-wrap gap-1.5">
          <button
            v-for="item in ['all', 'probe', 'switch', 'activity', 'health'] as const"
            :key="item"
            type="button"
            class="rounded-pill border px-2.5 py-1 text-caption transition-colors"
            :class="
              filter === item
                ? 'border-brand bg-brand-soft text-brand-dark'
                : 'border-line text-ink-soft hover:border-line-strong hover:text-ink'
            "
            @click="filter = item"
          >
            {{ item === "all" ? t("dialog.timeline.all") : t(KIND_LABEL[item]) }}
            <span class="ml-1 tabular-nums text-muted">{{ counts[item] }}</span>
          </button>
        </div>

        <div v-if="loading" class="mt-4 flex items-center gap-2 text-body-sm text-muted">
          <Loader2 :size="14" class="animate-spin text-brand" />
          {{ t("dialog.timeline.loading") }}
        </div>
        <div v-else-if="error" class="mt-4 text-body-sm text-danger">
          {{ t("dialog.timeline.error", { message: error }) }}
        </div>
        <div v-else-if="!items.length" class="mt-4 text-body-sm text-muted">
          {{ t("dialog.timeline.empty") }}
        </div>
        <div v-else-if="!visible.length" class="mt-4 text-body-sm text-muted">
          {{ t("dialog.timeline.noMatch") }}
        </div>
        <ul v-else class="mt-4 space-y-2">
          <li
            v-for="entry in visible"
            :key="entry.id"
            class="flex items-start gap-2 border-b border-line-soft pb-2 last:border-0 last:pb-0"
          >
            <CircleAlert :size="13" class="mt-0.5 shrink-0" :class="TONE_CLASS[entry.tone]" />
            <div class="min-w-0 flex-1">
              <div class="flex flex-wrap items-baseline gap-x-2">
                <span class="text-body-sm font-medium" :class="TONE_CLASS[entry.tone]">
                  {{ entry.title }}
                </span>
                <span class="text-caption tabular-nums text-muted">{{ formatTime(entry.at) }}</span>
                <span class="text-caption text-muted">· {{ t(KIND_LABEL[entry.kind]) }}</span>
              </div>
              <div v-if="entry.detail" class="mt-0.5 break-words text-caption text-ink-soft">
                {{ entry.detail }}
              </div>
              <div v-if="entry.action" class="mt-1">
                <button
                  type="button"
                  class="inline-flex items-center gap-1 rounded-control border border-line bg-surface px-2 py-0.5 text-caption text-ink-soft transition-colors hover:border-line-strong hover:text-ink disabled:opacity-60"
                  :disabled="busyId === entry.id"
                  @click="runAction(entry)"
                >
                  <Loader2
                    v-if="busyId === entry.id"
                    :size="11"
                    class="animate-spin text-brand"
                  />
                  {{ t(actionLabel(entry.action)) }}
                </button>
              </div>
            </div>
          </li>
        </ul>

        <div class="mt-5 flex items-center justify-between gap-2">
          <button
            v-if="nextBefore"
            type="button"
            class="inline-flex items-center gap-1 rounded-control border border-line px-3 py-1.5 text-body-sm text-ink-soft transition-colors hover:border-line-strong hover:text-ink disabled:opacity-60"
            :disabled="loadingMore"
            @click="loadMore"
          >
            <Loader2 v-if="loadingMore" :size="12" class="animate-spin text-brand" />
            {{ t("dialog.timeline.loadMore") }}
          </button>
          <span v-else class="text-caption text-muted">
            {{ t("dialog.timeline.end") }}
          </span>
          <button
            type="button"
            class="rounded-control border border-line px-3 py-1.5 text-body-sm text-ink-soft transition-colors hover:border-line-strong hover:text-ink"
            @click="close"
          >
            {{ t("dialog.timeline.close") }}
          </button>
        </div>
      </div>
    </div>
  </Teleport>
</template>
