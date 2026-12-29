<script setup lang="ts">
import { computed, reactive, ref, watch } from "vue";
import { CalendarClock, Loader2, Play, Plus, Trash2, X, Eye } from "lucide-vue-next";
import {
  api,
  formatTime,
  type PoolPlaybook,
  type PoolPlaybookAction,
  type PoolPlaybookFilter,
  type PoolPlaybookPreview,
} from "../../api";
import { t, type MessageKey } from "../../lib/i18n";
import { BAND_LABEL, BAND_ORDER } from "../../lib/poolBands";
import { GROUP_NONE } from "../../lib/accountFilter";
import { useOverlayDismiss } from "../../lib/overlay";
import { pushToast, toastError, toastSuccess } from "../../lib/toast";

/**
 * 批量策略抽屉：把「筛选 + 动作」存成一条，手动跑或挂计划任务。
 *
 * 筛选条件只在服务端实现一份（`pool_playbook.matches`）：界面用 `preview`
 * 拿匹配结果，不自己再算一遍 —— 否则定时跑 9 个、手动跑 12 个，口径就分裂了。
 * 动作只走后端白名单（复检 / 续期 / 体检 / 改分组 / 导出），切号与删除不进策略。
 */
const props = defineProps<{
  open: boolean;
  /** 号池里出现过的分组名：下拉直接可选，避免手打错字导致策略永不命中。 */
  groups: string[];
}>();

const emit = defineEmits<{
  close: [];
  /** 执行完通知页面整表重读（卡片 / 统计 / 洞察同源刷新）。 */
  changed: [];
}>();

const panel = ref<HTMLElement | null>(null);
useOverlayDismiss({ isOpen: () => props.open, onClose: () => emit("close"), panel });

const ACTION_LABEL: Record<PoolPlaybookAction, MessageKey> = {
  probe: "accounts.playbook.action.probe",
  renew: "accounts.playbook.action.renew",
  checkup: "accounts.playbook.action.checkup",
  group: "accounts.playbook.action.group",
  export: "accounts.playbook.action.export",
};

const LOGIN_OPTIONS = [
  { value: "", label: "accounts.playbook.any" },
  { value: "valid", label: "accounts.login.filterValid" },
  { value: "expiring", label: "accounts.login.filterExpiring" },
  { value: "invalid", label: "accounts.login.filterInvalid" },
  { value: "blocked", label: "accounts.login.filterBlocked" },
] as const;

const items = ref<PoolPlaybook[]>([]);
const loading = ref(false);
const error = ref("");
/** 已在计划任务里的策略 id（读计划任务的 keys 得到，不另存一份）。 */
const scheduled = ref<Record<string, string[]>>({});
const previews = ref<Record<string, PoolPlaybookPreview>>({});
const busy = ref("");
const confirming = ref("");

interface Draft {
  id: string;
  name: string;
  action: PoolPlaybookAction;
  group: string;
  filter: PoolPlaybookFilter;
}

function blankDraft(): Draft {
  return {
    id: "",
    name: "",
    action: "probe",
    group: "",
    filter: {
      platform: "all",
      groupName: "",
      loginState: "",
      band: "",
      keyword: "",
      minCredits: null,
      maxCredits: null,
    },
  };
}

const draft = reactive<Draft>(blankDraft());
const editing = ref(false);

function startCreate(): void {
  Object.assign(draft, blankDraft());
  editing.value = true;
}

function startEdit(item: PoolPlaybook): void {
  Object.assign(draft, {
    id: item.id,
    name: item.name,
    action: item.action,
    group: item.group,
    filter: { ...blankDraft().filter, ...item.filter },
  });
  editing.value = true;
}

function cancelEdit(): void {
  editing.value = false;
}

async function load(): Promise<void> {
  loading.value = true;
  error.value = "";
  try {
    const [list, schedules] = await Promise.all([api.poolPlaybooks(), api.schedules()]);
    items.value = list.items;
    const spec = schedules.tasks.find((task) => task.key === "pool_playbook");
    const map: Record<string, string[]> = {};
    for (const token of spec?.keys ?? []) {
      if (!token.startsWith("pb:")) continue;
      map[token.slice(3)] = spec?.times ?? [];
    }
    scheduled.value = map;
  } catch (cause) {
    error.value = (cause as Error).message;
  } finally {
    loading.value = false;
  }
}

watch(
  () => props.open,
  (open) => {
    if (!open) {
      editing.value = false;
      previews.value = {};
      confirming.value = "";
      return;
    }
    void load();
  },
  { immediate: true },
);

const groupOptions = computed(() => [
  { value: "", label: t("accounts.playbook.anyGroup") },
  { value: GROUP_NONE, label: t("accounts.groupNone") },
  ...props.groups.map((name) => ({ value: name, label: name })),
]);

const canSave = computed(() => draft.name.trim().length > 0 && busy.value !== "save");

async function save(): Promise<void> {
  if (!canSave.value) return;
  busy.value = "save";
  try {
    await api.savePoolPlaybook({
      id: draft.id || undefined,
      name: draft.name.trim(),
      filter: draft.filter,
      action: draft.action,
      group: draft.action === "group" ? draft.group : "",
    });
    toastSuccess(t("accounts.playbook.saved"));
    editing.value = false;
    await load();
  } catch (cause) {
    toastError((cause as Error).message);
  } finally {
    busy.value = "";
  }
}

async function preview(item: PoolPlaybook): Promise<void> {
  busy.value = `preview:${item.id}`;
  try {
    previews.value = { ...previews.value, [item.id]: await api.previewPoolPlaybook(item.id) };
  } catch (cause) {
    toastError((cause as Error).message);
  } finally {
    busy.value = "";
  }
}

async function run(item: PoolPlaybook): Promise<void> {
  busy.value = `run:${item.id}`;
  try {
    const result = await api.runPoolPlaybook(item.id);
    pushToast(t("accounts.playbook.runDone", { detail: result.detail }));
    emit("changed");
    await load();
  } catch (cause) {
    toastError((cause as Error).message);
  } finally {
    busy.value = "";
  }
}

async function toggleSchedule(item: PoolPlaybook): Promise<void> {
  const on = !(item.id in scheduled.value);
  busy.value = `schedule:${item.id}`;
  try {
    await api.schedulePoolPlaybook(item.id, on);
    pushToast(
      on
        ? t("accounts.playbook.scheduleOn")
        : t("accounts.playbook.scheduleOff"),
    );
    emit("changed");
    await load();
  } catch (cause) {
    toastError((cause as Error).message);
  } finally {
    busy.value = "";
  }
}

async function remove(item: PoolPlaybook): Promise<void> {
  if (confirming.value !== item.id) {
    confirming.value = item.id;
    return;
  }
  busy.value = `delete:${item.id}`;
  try {
    await api.deletePoolPlaybook(item.id);
    confirming.value = "";
    await load();
  } catch (cause) {
    toastError((cause as Error).message);
  } finally {
    busy.value = "";
  }
}

function filterSummary(filter: PoolPlaybookFilter): string {
  const parts: string[] = [];
  if (filter.platform !== "all") parts.push(filter.platform === "trae" ? "Trae" : "WorkBuddy");
  if (filter.groupName) {
    parts.push(
      filter.groupName === GROUP_NONE ? t("accounts.groupNone") : filter.groupName,
    );
  }
  if (filter.loginState) parts.push(filter.loginState);
  if (filter.band) parts.push(t(BAND_LABEL[filter.band]));
  if (filter.keyword) parts.push(`“${filter.keyword}”`);
  if (filter.minCredits !== null) parts.push(`≥${filter.minCredits}`);
  if (filter.maxCredits !== null) parts.push(`≤${filter.maxCredits}`);
  return parts.length ? parts.join(" · ") : t("accounts.playbook.allAccounts");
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
        class="absolute inset-y-0 right-0 flex w-full max-w-[620px] flex-col border-l border-line bg-surface shadow-2xl"
      >
        <header class="flex items-start gap-2 border-b border-line-soft px-4 py-3">
          <div class="min-w-0 flex-1">
            <div class="text-body font-semibold text-ink">{{ t("accounts.playbook.title") }}</div>
            <div class="mt-0.5 text-caption leading-relaxed text-muted">
              {{ t("accounts.playbook.desc") }}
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
          <div class="flex items-center gap-2">
            <button
              type="button"
              class="inline-flex items-center gap-1 rounded-control border border-line bg-surface px-2.5 py-1.5 text-body-sm text-ink-soft transition-colors hover:border-line-strong hover:text-ink"
              @click="startCreate"
            >
              <Plus :size="12" :stroke-width="2" />
              {{ t("accounts.playbook.new") }}
            </button>
            <button
              type="button"
              class="inline-flex items-center gap-1 rounded-control px-2 py-1.5 text-caption text-muted transition-colors hover:bg-line-soft hover:text-ink disabled:opacity-60"
              :disabled="loading"
              @click="load"
            >
              <Loader2 v-if="loading" :size="12" :stroke-width="2" class="animate-spin" />
              {{ t("accounts.insight.refresh") }}
            </button>
          </div>

          <!-- 编辑表单：动作只给白名单五项，切号 / 删除不在其中 -->
          <div v-if="editing" class="mt-3 rounded-control border border-line px-3 py-2.5">
            <div class="grid gap-2 sm:grid-cols-2">
              <label class="sm:col-span-2">
                <span class="text-caption text-muted">{{ t("accounts.playbook.name") }}</span>
                <input
                  v-model="draft.name"
                  type="text"
                  maxlength="40"
                  :placeholder="t('accounts.playbook.namePlaceholder')"
                  class="mt-1 w-full rounded-control border border-line bg-surface px-2.5 py-1.5 text-body-sm text-ink outline-none transition-colors placeholder:text-muted focus:border-brand"
                />
              </label>
              <label>
                <span class="text-caption text-muted">{{ t("accounts.playbook.platform") }}</span>
                <select
                  v-model="draft.filter.platform"
                  class="mt-1 w-full rounded-control border border-line bg-surface px-2.5 py-1.5 text-body-sm text-ink outline-none focus:border-brand"
                >
                  <option value="all">{{ t("accounts.platformAll") }}</option>
                  <option value="workbuddy">WorkBuddy</option>
                  <option value="trae">Trae</option>
                </select>
              </label>
              <label>
                <span class="text-caption text-muted">{{ t("accounts.playbook.group") }}</span>
                <select
                  v-model="draft.filter.groupName"
                  class="mt-1 w-full rounded-control border border-line bg-surface px-2.5 py-1.5 text-body-sm text-ink outline-none focus:border-brand"
                >
                  <option v-for="option in groupOptions" :key="option.value" :value="option.value">
                    {{ option.label }}
                  </option>
                </select>
              </label>
              <label>
                <span class="text-caption text-muted">{{ t("accounts.playbook.login") }}</span>
                <select
                  v-model="draft.filter.loginState"
                  class="mt-1 w-full rounded-control border border-line bg-surface px-2.5 py-1.5 text-body-sm text-ink outline-none focus:border-brand"
                >
                  <option v-for="option in LOGIN_OPTIONS" :key="option.value" :value="option.value">
                    {{ t(option.label) }}
                  </option>
                </select>
              </label>
              <label>
                <span class="text-caption text-muted">{{ t("accounts.playbook.band") }}</span>
                <select
                  v-model="draft.filter.band"
                  class="mt-1 w-full rounded-control border border-line bg-surface px-2.5 py-1.5 text-body-sm text-ink outline-none focus:border-brand"
                >
                  <option value="">{{ t("accounts.playbook.any") }}</option>
                  <option v-for="band in BAND_ORDER" :key="band" :value="band">
                    {{ t(BAND_LABEL[band]) }}
                  </option>
                </select>
              </label>
              <label class="sm:col-span-2">
                <span class="text-caption text-muted">{{ t("accounts.playbook.keyword") }}</span>
                <input
                  v-model="draft.filter.keyword"
                  type="text"
                  maxlength="60"
                  class="mt-1 w-full rounded-control border border-line bg-surface px-2.5 py-1.5 text-body-sm text-ink outline-none placeholder:text-muted focus:border-brand"
                />
              </label>
              <label>
                <span class="text-caption text-muted">{{ t("accounts.playbook.minCredits") }}</span>
                <input
                  v-model.number="draft.filter.minCredits"
                  type="number"
                  min="0"
                  class="mt-1 w-full rounded-control border border-line bg-surface px-2.5 py-1.5 text-body-sm text-ink outline-none focus:border-brand"
                />
              </label>
              <label>
                <span class="text-caption text-muted">{{ t("accounts.playbook.maxCredits") }}</span>
                <input
                  v-model.number="draft.filter.maxCredits"
                  type="number"
                  min="0"
                  class="mt-1 w-full rounded-control border border-line bg-surface px-2.5 py-1.5 text-body-sm text-ink outline-none focus:border-brand"
                />
              </label>
              <label>
                <span class="text-caption text-muted">{{ t("accounts.playbook.action") }}</span>
                <select
                  v-model="draft.action"
                  class="mt-1 w-full rounded-control border border-line bg-surface px-2.5 py-1.5 text-body-sm text-ink outline-none focus:border-brand"
                >
                  <option v-for="(label, key) in ACTION_LABEL" :key="key" :value="key">
                    {{ t(label) }}
                  </option>
                </select>
              </label>
              <label v-if="draft.action === 'group'">
                <span class="text-caption text-muted">{{ t("accounts.playbook.targetGroup") }}</span>
                <input
                  v-model="draft.group"
                  type="text"
                  maxlength="24"
                  class="mt-1 w-full rounded-control border border-line bg-surface px-2.5 py-1.5 text-body-sm text-ink outline-none focus:border-brand"
                />
              </label>
            </div>
            <div class="mt-2.5 flex justify-end gap-2">
              <button
                type="button"
                class="rounded-control border border-line px-3 py-1.5 text-body-sm text-ink-soft transition-colors hover:border-line-strong hover:text-ink"
                @click="cancelEdit"
              >
                {{ t("common.cancel") }}
              </button>
              <button
                type="button"
                class="rounded-control bg-brand px-3 py-1.5 text-body-sm font-medium text-white transition-colors hover:bg-brand-dark disabled:opacity-60"
                :disabled="!canSave"
                @click="save"
              >
                {{ busy === "save" ? t("accounts.playbook.saving") : t("accounts.playbook.save") }}
              </button>
            </div>
          </div>

          <p v-if="error" class="mt-3 rounded-control bg-warn-soft px-3 py-2 text-body-sm text-warn">
            {{ t("accounts.insight.failed", { reason: error }) }}
          </p>
          <p v-else-if="!items.length && !loading" class="mt-3 text-body-sm text-muted">
            {{ t("accounts.playbook.empty") }}
          </p>

          <ul class="mt-3 space-y-1.5">
            <li
              v-for="item in items"
              :key="item.id"
              class="rounded-control border border-line px-3 py-2"
            >
              <div class="flex flex-wrap items-center gap-x-2 gap-y-1">
                <span class="min-w-0 flex-1 truncate text-body-sm font-medium text-ink">
                  {{ item.name }}
                </span>
                <span class="shrink-0 rounded-badge bg-line-soft px-1.5 py-px text-micro text-ink-soft">
                  {{ t(ACTION_LABEL[item.action]) }}
                </span>
                <button
                  type="button"
                  class="shrink-0 text-caption text-muted underline-offset-2 hover:text-ink hover:underline"
                  @click="startEdit(item)"
                >
                  {{ t("accounts.playbook.edit") }}
                </button>
              </div>
              <div class="mt-1 truncate text-caption text-muted" :title="filterSummary(item.filter)">
                {{ filterSummary(item.filter) }}
              </div>
              <div class="mt-1 flex flex-wrap items-center gap-2 text-caption text-muted">
                <span class="min-w-0 flex-1 truncate">
                  {{
                    item.lastRunAt
                      ? t("accounts.playbook.lastRun", {
                          time: formatTime(item.lastRunAt),
                          result: item.lastResult,
                        })
                      : t("accounts.playbook.neverRun")
                  }}
                </span>
                <span v-if="item.id in scheduled" class="shrink-0 text-brand-dark">
                  {{ t("accounts.playbook.scheduled", { times: (scheduled[item.id] ?? []).join(" / ") }) }}
                </span>
              </div>
              <div class="mt-1.5 flex flex-wrap items-center gap-1.5">
                <button
                  type="button"
                  class="inline-flex items-center gap-1 rounded-control border border-line px-2 py-0.5 text-caption text-ink-soft transition-colors hover:border-line-strong hover:text-ink disabled:opacity-60"
                  :disabled="Boolean(busy)"
                  @click="preview(item)"
                >
                  <Loader2
                    v-if="busy === `preview:${item.id}`"
                    :size="11"
                    :stroke-width="2"
                    class="animate-spin"
                  />
                  <Eye v-else :size="11" :stroke-width="2" />
                  {{ t("accounts.playbook.preview") }}
                </button>
                <button
                  type="button"
                  class="inline-flex items-center gap-1 rounded-control border border-brand/40 bg-surface px-2 py-0.5 text-caption text-brand-dark transition-colors hover:bg-brand-soft disabled:opacity-60"
                  :disabled="Boolean(busy)"
                  @click="run(item)"
                >
                  <Loader2
                    v-if="busy === `run:${item.id}`"
                    :size="11"
                    :stroke-width="2"
                    class="animate-spin"
                  />
                  <Play v-else :size="11" :stroke-width="2" />
                  {{ busy === `run:${item.id}` ? t("accounts.playbook.running") : t("accounts.playbook.run") }}
                </button>
                <button
                  type="button"
                  class="inline-flex items-center gap-1 rounded-control border border-line px-2 py-0.5 text-caption text-ink-soft transition-colors hover:border-line-strong hover:text-ink disabled:opacity-60"
                  :disabled="Boolean(busy)"
                  @click="toggleSchedule(item)"
                >
                  <CalendarClock :size="11" :stroke-width="2" />
                  {{
                    item.id in scheduled
                      ? t("accounts.playbook.unschedule")
                      : t("accounts.playbook.schedule")
                  }}
                </button>
                <button
                  type="button"
                  class="inline-flex items-center gap-1 rounded-control border px-2 py-0.5 text-caption transition-colors disabled:opacity-60"
                  :class="
                    confirming === item.id
                      ? 'border-danger/40 bg-danger-soft text-danger'
                      : 'border-line text-muted hover:text-ink'
                  "
                  :disabled="Boolean(busy)"
                  @click="remove(item)"
                >
                  <Trash2 :size="11" :stroke-width="2" />
                  {{
                    confirming === item.id
                      ? t("accounts.playbook.deleteConfirm")
                      : t("accounts.playbook.delete")
                  }}
                </button>
              </div>
              <p
                v-if="previews[item.id]"
                class="mt-1.5 truncate text-caption text-brand-dark"
                :title="previews[item.id]?.sample.map((row) => row.displayName).join(' / ')"
              >
                {{ t("accounts.playbook.matched", { count: previews[item.id]?.matched ?? 0 }) }}
                <span class="text-muted">
                  · {{ previews[item.id]?.sample.map((row) => row.displayName).slice(0, 5).join(" / ") }}
                </span>
              </p>
            </li>
          </ul>
        </div>
      </aside>
    </div>
  </Teleport>
</template>
