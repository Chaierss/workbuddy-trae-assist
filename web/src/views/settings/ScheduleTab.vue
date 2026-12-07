<script setup lang="ts">
import { computed, onActivated, ref, type Component } from "vue";
import {
  CalendarClock,
  CalendarCheck,
  Gauge,
  HeartPulse,
  MessagesSquare,
  Play,
  Radar,
  RotateCcw,
  Send,
  Sparkles,
  PackageCheck,
  ShieldCheck,
  Timer,
  Users,
} from "lucide-vue-next";
import SectionCard from "../../components/SectionCard.vue";
import SelectMenu from "../../components/SelectMenu.vue";
import ToggleSwitch from "../../components/ToggleSwitch.vue";
import AccountScopePicker, { type ScopeAccount } from "./AccountScopePicker.vue";
import { localeTag, t, type MessageKey } from "../../lib/i18n";
import {
  accounts as poolAccounts,
  activityCatalog as catalog,
  loadAccounts as loadPoolAccounts,
  loadActivityCatalog,
} from "../../stores/app";
import { runTask } from "../../stores/tasks";
import { refreshOnboardingSignals } from "../../lib/onboarding";
import { api, type ActivityCatalogEntry, type RotationPolicy, type RotationState, type ScheduleSpec } from "../../api";

/**
 * 设置 → 计划任务：把「保活 / 自动签到」从布尔开关变成**真的会跑**的调度。
 *
 * 每个任务可配：启用、一天多个时点（HH:MM）、抖动半径（0/5/15/30 分钟）、
 * 账号范围（每个任务单独限定；不选任何账号 = 号池全部账号）。抖动在同一天内
 * 是稳定的，所以不会出现「同一档时点来回跑」。错过的时点启动后只补跑最近一个。
 */
/** 任务文案存 key；模块级常量里不能直接 `t()`，否则切语言不会更新。 */
interface TaskMeta {
  titleKey: MessageKey;
  descKey: MessageKey;
  icon: Component;
}

const META: Record<string, TaskMeta> = {
  keepalive: {
    titleKey: "schedule.keepaliveTitle",
    descKey: "schedule.keepaliveDesc",
    icon: HeartPulse,
  },
  checkin: {
    titleKey: "schedule.checkinTitle",
    descKey: "schedule.checkinDesc",
    icon: CalendarCheck,
  },
  activity_run: {
    titleKey: "schedule.activityRunTitle",
    descKey: "schedule.activityRunDesc",
    icon: Sparkles,
  },
  travel_depart: {
    titleKey: "schedule.travelDepartTitle",
    descKey: "schedule.travelDepartDesc",
    icon: Send,
  },
  travel_claim: {
    titleKey: "schedule.travelClaimTitle",
    descKey: "schedule.travelClaimDesc",
    icon: PackageCheck,
  },
  credential_refresh: {
    titleKey: "schedule.credentialTitle",
    descKey: "schedule.credentialDesc",
    icon: ShieldCheck,
  },
  session_sync: {
    titleKey: "schedule.sessionTitle",
    descKey: "schedule.sessionDesc",
    icon: MessagesSquare,
  },
  upstream_watch: {
    titleKey: "schedule.upstreamTitle",
    descKey: "schedule.upstreamDesc",
    icon: Radar,
  },
  pool_supply: {
    titleKey: "schedule.poolTitle",
    descKey: "schedule.poolDesc",
    icon: Gauge,
  },
  health_auto: {
    titleKey: "schedule.healthAutoTitle",
    descKey: "schedule.healthAutoDesc",
    icon: RotateCcw,
  },
};

const JITTER_OPTIONS = [0, 5, 15, 30];
const jitterOptions = computed(() =>
  JITTER_OPTIONS.map((value) => ({
    value,
    label: t("schedule.jitterValue", { value }),
  })),
);

/**
 * 自动轮换（防积分过期）：背景每 15 分钟按策略判一次「切 / 不切」，理由写进台账。
 * **生效边界**：只改后续会话使用的默认账号，不热切当前会话 —— 客户端运行中一律不执行。
 */
type ThresholdField = Extract<
  keyof RotationPolicy,
  | "minUrgencyHours"
  | "cooldownMinutes"
  | "activeGuardMinutes"
  | "minRemainingCredits"
  | "minGapHours"
>;

const THRESHOLDS: {
  field: ThresholdField;
  labelKey: MessageKey;
  unitKey: MessageKey;
  hintKey: MessageKey;
}[] = [
  {
    field: "minUrgencyHours",
    labelKey: "schedule.urgencyLabel",
    unitKey: "schedule.unitHours",
    hintKey: "schedule.urgencyHint",
  },
  {
    field: "cooldownMinutes",
    labelKey: "schedule.cooldownLabel",
    unitKey: "schedule.unitMinutes",
    hintKey: "schedule.cooldownHint",
  },
  {
    field: "activeGuardMinutes",
    labelKey: "schedule.activeGuardLabel",
    unitKey: "schedule.unitMinutes",
    hintKey: "schedule.activeGuardHint",
  },
  {
    field: "minRemainingCredits",
    labelKey: "schedule.minCreditsLabel",
    unitKey: "schedule.unitPoints",
    hintKey: "schedule.minCreditsHint",
  },
  {
    field: "minGapHours",
    labelKey: "schedule.gapLabel",
    unitKey: "schedule.unitHours",
    hintKey: "schedule.gapHint",
  },
];

/** 判定结论来自哪一条规则；与 `domain/rotation.py` 的 `rule` 取值一一对应。 */
const RULE_LABEL: Record<string, MessageKey> = {
  ok: "schedule.ruleOk",
  valid_accounts: "schedule.ruleNoValidAccounts",
  urgency: "schedule.ruleNotUrgent",
  already_target: "schedule.ruleAlreadyTarget",
  cooldown: "schedule.ruleCooldown",
  active_guard: "schedule.activeGuardLabel",
  value: "schedule.ruleLowValue",
  gap: "schedule.ruleGap",
};

/** 取判定结论文案：未知 rule 回落成原始值。 */
function ruleLabel(rule: string): string {
  return RULE_LABEL[rule] ? t(RULE_LABEL[rule]) : rule;
}

const tasks = ref<ScheduleSpec[]>([]);
// 账号范围直接读全局号池，不再单独请求一次 /api/accounts/merged。
const accounts = computed<ScopeAccount[]>(() => poolAccounts.value);
const loading = ref(true);
const error = ref("");
const busy = ref<string | null>(null);
const flash = ref<{ key: string; text: string; tone: "ok" | "bad" } | null>(null);

const rotation = ref<RotationState | null>(null);
const rotationError = ref("");
const rotationBusy = ref(false);
const rotationFlash = ref<{ text: string; tone: "ok" | "bad" } | null>(null);

function metaOf(key: string): { title: string; desc: string; icon: Component } {
  const meta = META[key];
  return meta
    ? { title: t(meta.titleKey), desc: t(meta.descKey), icon: meta.icon }
    : { title: key, desc: "", icon: CalendarClock };
}

function formatMoment(value: string | null): string {
  if (!value) return "—";
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return "—";
  return parsed.toLocaleString(localeTag(), {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  });
}

/** 执行日志着色：结果里出现「失败 N（N>0）」或异常时标红，其余保持中性。 */
function logTone(result: string): string {
  if (/失败\s*[1-9]/.test(result) || result.includes("异常")) return "text-danger";
  return "text-ink-soft";
}

/** 与后端 `scheduler.HISTORY_KEEP` 对齐：那里只留最近这么多条，界面直接照实写。 */
const LOG_LIMIT = 7;

/** 展开过哪些「结构化结论」（key 为 `任务key#日志序号`）。 */
const expandedLogs = ref(new Set<string>());

function logId(taskKey: string, index: number): string {
  return `${taskKey}#${index}`;
}

function toggleLog(taskKey: string, index: number): void {
  const next = new Set(expandedLogs.value);
  const id = logId(taskKey, index);
  if (next.has(id)) next.delete(id);
  else next.add(id);
  expandedLogs.value = next;
}

/**
 * 一条日志的状态徽标：按「失败 > 需重登 > 已续期 > 无变化」取最要紧的那个。
 * 没有 `meta` 的旧记录返回 null，界面回落到纯文本。
 */
function logBadge(meta?: Record<string, number>): { text: string; tone: string } | null {
  if (!meta) return null;
  if (meta.failed) {
    return { text: t("schedule.logBadgeFailed", { count: meta.failed }), tone: "text-danger" };
  }
  if (meta.reloginRequired) {
    return { text: t("schedule.logBadgeRelogin", { count: meta.reloginRequired }), tone: "text-warn" };
  }
  if (meta.refreshed) {
    return {
      text: t("schedule.logBadgeRefreshed", { count: meta.refreshed }),
      tone: "text-brand-dark",
    };
  }
  if (meta.total) return { text: t("schedule.logBadgeNoop"), tone: "text-ink-soft" };
  return null;
}

/** 计数项的展示顺序 + 文案 key；只渲染后端真的给出了的字段。 */
const LOG_COUNT_KEYS: Array<[string, MessageKey]> = [
  ["total", "schedule.logCountTotal"],
  ["refreshed", "schedule.logCountRefreshed"],
  ["ok", "schedule.logCountOk"],
  ["noop", "schedule.logCountNoop"],
  ["reloginRequired", "schedule.logCountRelogin"],
  ["unsupported", "schedule.logCountUnsupported"],
  ["failed", "schedule.logCountFailed"],
];

function logCounts(meta: Record<string, number>): string[] {
  return LOG_COUNT_KEYS.filter(([key]) => typeof meta[key] === "number").map(([key, labelKey]) =>
    t(labelKey, { count: meta[key] }),
  );
}

async function load(): Promise<void> {
  loading.value = true;
  error.value = "";
  try {
    tasks.value = (await api.schedules()).tasks;
  } catch (cause) {
    error.value = cause instanceof Error ? cause.message : String(cause);
  } finally {
    loading.value = false;
  }
}

function replaceTask(updated: ScheduleSpec): void {
  tasks.value = tasks.value.map((item) => (item.key === updated.key ? updated : item));
}

async function update(
  task: ScheduleSpec,
  patch: Partial<
    Pick<ScheduleSpec, "enabled" | "times" | "jitterMinutes" | "accountIds" | "keys">
  >,
): Promise<void> {
  busy.value = task.key;
  flash.value = null;
  try {
    const result = await api.updateSchedule(task.key, patch);
    replaceTask(result.task);
    refreshOnboardingSignals();
  } catch (cause) {
    flash.value = {
      key: task.key,
      text: cause instanceof Error ? cause.message : String(cause),
      tone: "bad",
    };
    await load();
  } finally {
    busy.value = null;
  }
}

function toggle(task: ScheduleSpec): void {
  void update(task, { enabled: !task.enabled });
}

function addTime(task: ScheduleSpec): void {
  const candidate = "09:00";
  const times = [...task.times, candidate];
  void update(task, { times });
}

function editTime(task: ScheduleSpec, index: number, value: string): void {
  if (!value) return;
  const times = task.times.map((item, position) => (position === index ? value : item));
  void update(task, { times });
}

function removeTime(task: ScheduleSpec, index: number): void {
  if (task.times.length <= 1) {
    flash.value = { key: task.key, text: t("schedule.keepOneTime"), tone: "bad" };
    return;
  }
  const times = task.times.filter((_item, position) => position !== index);
  void update(task, { times });
}

function setJitter(task: ScheduleSpec, value: number): void {
  void update(task, { jitterMinutes: value });
}

/** 账号范围即时保存；空数组 = 全部账号（后端同语义）。 */
function setScope(task: ScheduleSpec, accountIds: string[]): void {
  void update(task, { accountIds });
}

/**
 * 哪些任务支持「只跑某些活动」。
 *
 * 保活与凭据续期不经过活动执行体，给它们配活动范围只会让用户误以为生效。
 */
const KEY_TASK_KINDS: Record<string, (entry: ActivityCatalogEntry) => boolean> = {
  checkin: (entry) => entry.key.endsWith(".daily_checkin"),
  activity_run: () => true,
  travel_depart: (entry) => entry.key === "workbuddy.travel",
  travel_claim: (entry) => entry.key === "workbuddy.travel",
};

function keysFor(task: ScheduleSpec): ActivityCatalogEntry[] {
  const predicate = KEY_TASK_KINDS[task.key];
  return predicate ? catalog.value.filter(predicate) : [];
}

function keyTitle(key: string): string {
  return catalog.value.find((entry) => entry.key === key)?.title ?? key;
}

function toggleKey(task: ScheduleSpec, key: string): void {
  const next = task.keys.includes(key)
    ? task.keys.filter((item) => item !== key)
    : [...task.keys, key];
  void update(task, { keys: next });
}

async function loadCatalog(): Promise<void> {
  // 目录与活动页共用一份；已经加载过就不重复拉。
  if (catalog.value.length) return;
  try {
    await loadActivityCatalog();
  } catch {
    // 目录读不到不影响任务读写；活动范围区会隐藏。
  }
}

async function loadAccounts(): Promise<void> {
  // 号池已由壳层加载过就直接复用；读不到时选择器留空，任务读写不受影响。
  if (poolAccounts.value.length) return;
  await loadPoolAccounts();
}

async function runNow(task: ScheduleSpec): Promise<void> {
  busy.value = task.key;
  flash.value = null;
  try {
    const result = await runTask({
      kind: `schedule-${task.key}`,
      title: t("tasks.scheduleRun"),
      run: () => api.runScheduleNow(task.key),
      message: t("tasks.receiptSchedule"),
    });
    if (result.task) replaceTask(result.task);
    flash.value = { key: task.key, text: result.result, tone: "ok" };
  } catch (cause) {
    flash.value = {
      key: task.key,
      text: cause instanceof Error ? cause.message : String(cause),
      tone: "bad",
    };
  } finally {
    busy.value = null;
  }
}

async function loadRotation(): Promise<void> {
  rotationError.value = "";
  try {
    rotation.value = await api.rotation();
  } catch (cause) {
    rotationError.value = cause instanceof Error ? cause.message : String(cause);
  }
}

async function updateRotation(patch: Partial<RotationPolicy>): Promise<void> {
  rotationBusy.value = true;
  rotationFlash.value = null;
  try {
    rotation.value = await api.updateRotation(patch);
    rotationFlash.value = { text: t("schedule.saved"), tone: "ok" };
  } catch (cause) {
    rotationFlash.value = {
      text: cause instanceof Error ? cause.message : String(cause),
      tone: "bad",
    };
    await loadRotation();
  } finally {
    rotationBusy.value = false;
  }
}

function toggleRotation(): void {
  if (!rotation.value) return;
  void updateRotation({ enabled: !rotation.value.policy.enabled });
}

function setThreshold(field: ThresholdField, value: string): void {
  const parsed = Number(value);
  if (!Number.isFinite(parsed) || parsed < 0) {
    rotationFlash.value = { text: t("schedule.thresholdInvalid"), tone: "bad" };
    return;
  }
  void updateRotation({ [field]: parsed });
}

async function evaluateRotation(dryRun: boolean): Promise<void> {
  rotationBusy.value = true;
  rotationFlash.value = null;
  try {
    const result = await api.runRotation(dryRun);
    rotation.value = result.state;
    if (result.skipped) {
      rotationFlash.value = { text: result.skipped, tone: "bad" };
    } else if (result.decision) {
      const verdict =
        result.decision.action === "switch"
          ? t("schedule.verdictSwitch")
          : t("schedule.verdictHold");
      rotationFlash.value = {
        text: result.detail
          ? t("schedule.verdictWithDetail", {
              verdict,
              reason: result.decision.reason,
              detail: result.detail,
            })
          : t("schedule.verdict", { verdict, reason: result.decision.reason }),
        tone: "ok",
      };
    }
  } catch (cause) {
    rotationFlash.value = {
      text: cause instanceof Error ? cause.message : String(cause),
      tone: "bad",
    };
    await loadRotation();
  } finally {
    rotationBusy.value = false;
  }
}

// KeepAlive 子页：每次切回都刷新任务、账号范围与轮换台账，避免看到旧的下次执行时间。
onActivated(() => {
  void load();
  void loadAccounts();
  void loadCatalog();
  void loadRotation();
});
</script>

<template>
  <div class="space-y-4">
    <SectionCard
      :title="t('schedule.title')"
      :subtitle="t('schedule.subtitle')"
    >
      <p v-if="loading" class="py-6 text-center text-body text-muted">
        {{ t("schedule.loading") }}
      </p>
      <p v-else-if="error" class="py-6 text-center text-body text-rose-500">{{ error }}</p>
      <div v-else class="divide-y divide-line-soft">
        <div v-for="task in tasks" :key="task.key" class="space-y-3 py-4">
          <div class="flex items-start gap-3">
            <span
              class="grid size-9 shrink-0 place-items-center rounded-control bg-brand-soft text-brand-dark"
            >
              <component :is="metaOf(task.key).icon" :size="17" :stroke-width="1.9" />
            </span>
            <div class="min-w-0 flex-1">
              <div class="text-body font-medium text-ink">{{ metaOf(task.key).title }}</div>
              <div class="mt-0.5 text-body-sm text-muted">{{ metaOf(task.key).desc }}</div>
            </div>
            <ToggleSwitch
              class="ml-2"
              :model-value="task.enabled"
              :disabled="busy === task.key"
              @update:model-value="() => toggle(task)"
            />
          </div>

          <div class="ml-12 space-y-2 rounded-control border border-line-soft bg-line-soft/40 p-2.5">
            <div class="flex flex-wrap items-center gap-2">
              <span class="inline-flex items-center gap-1 text-body-sm text-muted">
                <Timer :size="13" :stroke-width="1.9" />{{ t("schedule.times") }}
              </span>
              <span
                v-for="(time, index) in task.times"
                :key="`${task.key}-${index}`"
                class="inline-flex items-center gap-1 rounded-md border border-line-soft bg-surface px-1.5 py-0.5"
              >
                <input
                  type="time"
                  :value="time"
                  class="w-[74px] bg-transparent text-body-sm tabular-nums text-ink outline-none"
                  :disabled="busy === task.key"
                  @change="editTime(task, index, ($event.target as HTMLInputElement).value)"
                />
                <button
                  type="button"
                  class="text-body leading-none text-muted hover:text-rose-500"
                  :disabled="busy === task.key"
                  :title="t('schedule.removeTime')"
                  @click="removeTime(task, index)"
                >
                  ×
                </button>
              </span>
              <button
                type="button"
                class="rounded-md border border-dashed border-line px-1.5 py-0.5 text-body-sm text-muted hover:border-brand hover:text-brand-dark"
                :disabled="busy === task.key"
                @click="addTime(task)"
              >
                {{ t("schedule.addTime") }}
              </button>
              <span class="ml-2 inline-flex items-center gap-1 text-body-sm text-muted">
                {{ t("schedule.jitter") }}
                <SelectMenu
                  :model-value="task.jitterMinutes"
                  :options="jitterOptions"
                  size="xs"
                  :disabled="busy === task.key"
                  class="w-[76px]"
                  @update:model-value="setJitter(task, $event)"
                />
              </span>
              <span class="ml-2 inline-flex items-center gap-2 text-body-sm text-muted">
                <button
                  type="button"
                  class="inline-flex items-center gap-1 rounded-md border border-line px-2 py-0.5 text-body-sm text-ink hover:border-brand hover:text-brand-dark"
                  :disabled="busy === task.key"
                  @click="runNow(task)"
                >
                  <Play :size="12" :stroke-width="2" />{{ t("schedule.runNow") }}
                </button>
              </span>
            </div>

            <!-- 账号范围：不选任何账号 = 号池全部账号（与后端语义一致） -->
            <div class="flex flex-wrap items-center gap-2 border-t border-line-soft pt-2">
              <span class="inline-flex items-center gap-1 text-body-sm text-muted">
                <Users :size="13" :stroke-width="1.9" />{{ t("schedule.scopeLabel") }}
              </span>
              <AccountScopePicker
                :model-value="task.accountIds"
                :accounts="accounts"
                :disabled="busy === task.key"
                class="w-[176px]"
                @update:model-value="setScope(task, $event)"
              />
            </div>

            <!-- 活动范围：不选 = 全部活动；只对真正跑活动的任务显示 -->
            <div
              v-if="keysFor(task).length"
              class="flex flex-wrap items-center gap-2 border-t border-line-soft pt-2"
            >
              <span class="inline-flex items-center gap-1 text-body-sm text-muted">
                {{ t("schedule.activityScopeLabel") }}
              </span>
              <button
                type="button"
                class="rounded-full border px-2 py-0.5 text-body-sm"
                :class="
                  task.keys.length === 0
                    ? 'border-brand bg-brand-soft text-brand-dark'
                    : 'border-line text-muted hover:border-brand hover:text-brand-dark'
                "
                :disabled="busy === task.key"
                @click="update(task, { keys: [] })"
              >
                {{ t("schedule.activityScopeAll") }}
              </button>
              <button
                v-for="entry in keysFor(task)"
                :key="`${task.key}-keys-${entry.key}`"
                type="button"
                class="rounded-full border px-2 py-0.5 text-body-sm"
                :class="
                  task.keys.includes(entry.key)
                    ? 'border-brand bg-brand-soft text-brand-dark'
                    : 'border-line text-muted hover:border-brand hover:text-brand-dark'
                "
                :disabled="busy === task.key"
                @click="toggleKey(task, entry.key)"
              >
                {{ entry.title }}
              </button>
              <span v-if="task.keys.length" class="text-caption text-muted">
                {{
                  t("schedule.activityScopeSummary", {
                    list: task.keys.map(keyTitle).join("、"),
                  })
                }}
              </span>
            </div>

            <div class="space-y-1 border-t border-line-soft pt-2 text-body-sm text-muted">
              <div>
                {{
                  t("schedule.nextRun", {
                    value: task.enabled ? formatMoment(task.nextRunAt) : t("schedule.disabled"),
                  })
                }}
              </div>
              <div v-if="task.enabled && task.retryAt" class="text-warn">
                {{ t("schedule.retryAt", { value: formatMoment(task.retryAt) }) }}
              </div>
              <div
                v-if="flash && flash.key === task.key"
                :class="flash.tone === 'ok' ? 'text-brand-dark' : 'text-rose-500'"
              >
                {{ flash.text }}
              </div>

              <!-- 执行日志：后端只保留最近 7 次（scheduler.HISTORY_KEEP） -->
              <div class="pt-1">
                <div class="mb-1 text-caption font-medium text-ink-soft">
                  {{ t("schedule.logTitle", { count: LOG_LIMIT }) }}
                </div>
                <div v-if="!task.history.length" class="text-muted">
                  {{ t("schedule.logEmpty") }}
                </div>
                <ul v-else class="space-y-0.5">
                  <li
                    v-for="(entry, index) in [...task.history].reverse()"
                    :key="`${task.key}-log-${index}`"
                  >
                    <div class="flex items-start gap-2">
                      <span class="shrink-0 tabular-nums text-muted">{{ formatMoment(entry.at) }}</span>
                      <button
                        v-if="logBadge(entry.meta)"
                        type="button"
                        class="shrink-0 cursor-pointer text-caption font-medium hover:underline"
                        :class="logBadge(entry.meta)?.tone"
                        :title="t('schedule.logTitle', { count: LOG_LIMIT })"
                        @click="toggleLog(task.key, index)"
                      >
                        {{ logBadge(entry.meta)?.text }}
                      </button>
                      <span
                        class="min-w-0 flex-1 truncate"
                        :class="logTone(entry.result)"
                        :title="entry.result"
                      >
                        {{ entry.result }}
                      </span>
                    </div>
                    <div
                      v-if="entry.meta && expandedLogs.has(logId(task.key, index))"
                      class="mt-0.5 flex flex-wrap gap-x-3 gap-y-0.5 pl-[7.5rem] text-caption text-muted"
                    >
                      <span v-for="line in logCounts(entry.meta)" :key="line">{{ line }}</span>
                    </div>
                  </li>
                </ul>
              </div>
            </div>
          </div>
        </div>
      </div>
    </SectionCard>

    <SectionCard
      :title="t('schedule.rotationTitle')"
      :subtitle="t('schedule.rotationSubtitle')"
    >
      <p v-if="rotationError" class="py-6 text-center text-body text-rose-500">
        {{ rotationError }}
      </p>
      <div v-else-if="!rotation" class="py-6 text-center text-body text-muted">
        {{ t("schedule.rotationLoading") }}
      </div>
      <div v-else class="space-y-4">
        <div class="flex items-start gap-3">
          <span
            class="grid size-9 shrink-0 place-items-center rounded-control bg-brand-soft text-brand-dark"
          >
            <RotateCcw :size="17" :stroke-width="1.9" />
          </span>
          <div class="min-w-0 flex-1">
            <div class="text-body font-medium text-ink">
              {{ t("schedule.rotationScopeTitle", { scope: rotation.policy.scope }) }}
            </div>
            <div class="mt-0.5 text-body-sm text-muted">
              {{ t("schedule.rotationDesc") }}
            </div>
          </div>
          <ToggleSwitch
            class="ml-2"
            :model-value="rotation.policy.enabled"
            :disabled="rotationBusy"
            @update:model-value="toggleRotation"
          />
        </div>

        <div class="grid grid-cols-1 gap-2 sm:grid-cols-2">
          <label
            v-for="item in THRESHOLDS"
            :key="item.field"
            class="flex items-center justify-between gap-2 rounded-md border border-line-soft px-2 py-1.5"
            :title="t(item.hintKey)"
          >
            <span class="text-body-sm text-muted">{{ t(item.labelKey) }}</span>
            <span class="inline-flex items-center gap-1">
              <input
                type="number"
                min="0"
                step="1"
                :value="rotation.policy[item.field]"
                class="w-[70px] rounded-md border border-line-soft bg-surface px-1.5 py-0.5 text-right text-body-sm tabular-nums text-ink outline-none"
                :disabled="rotationBusy"
                @change="setThreshold(item.field, ($event.target as HTMLInputElement).value)"
              />
              <span class="text-body-sm text-muted">{{ t(item.unitKey) }}</span>
            </span>
          </label>
        </div>

        <div class="flex flex-wrap items-center gap-2">
          <button
            type="button"
            class="inline-flex items-center gap-1 rounded-md border border-line px-2 py-0.5 text-body-sm text-ink hover:border-brand hover:text-brand-dark"
            :disabled="rotationBusy"
            @click="evaluateRotation(false)"
          >
            <Play :size="12" :stroke-width="2" />{{ t("schedule.evaluateNow") }}
          </button>
          <button
            type="button"
            class="rounded-md border border-dashed border-line px-2 py-0.5 text-body-sm text-muted hover:border-brand hover:text-brand-dark"
            :disabled="rotationBusy"
            @click="evaluateRotation(true)"
          >
            {{ t("schedule.dryRun") }}
          </button>
          <span v-if="rotationFlash" :class="rotationFlash.tone === 'ok' ? 'text-brand-dark' : 'text-rose-500'" class="text-body-sm">
            {{ rotationFlash.text }}
          </span>
        </div>

        <div class="space-y-1 text-body-sm text-muted">
          <div>
            {{
              t("schedule.rotationLast", {
                evaluated: formatMoment(rotation.lastEvaluatedAt),
                switched: formatMoment(rotation.lastSwitchAt),
              })
            }}
          </div>
          <div v-if="!rotation.history.length">{{ t("schedule.historyEmpty") }}</div>
          <div v-else class="space-y-1">
            <div
              v-for="(entry, index) in rotation.history.slice(-5).reverse()"
              :key="`${entry.at}-${index}`"
              class="rounded-md border border-line-soft px-2 py-1"
            >
              <span class="tabular-nums">{{ formatMoment(entry.at) }}</span>
              ·
              <span :class="entry.action === 'switch' ? 'text-brand-dark' : ''">
                {{ entry.action === "switch" ? t("schedule.verdictSwitch") : t("schedule.verdictNo") }}
                （{{ ruleLabel(entry.rule) }}）{{ entry.targetName ? `→ ${entry.targetName}` : "" }}
              </span>
              <div class="text-muted">
                {{ entry.reason }}
                <span v-if="entry.executed" class="text-brand-dark">· {{ t("schedule.executed") }}</span>
                <span v-else-if="entry.action === 'switch'">· {{ entry.detail }}</span>
              </div>
            </div>
          </div>
        </div>
      </div>
    </SectionCard>

    <p class="text-body-sm leading-relaxed text-muted">
      {{ t("schedule.footnoteA")
      }}<strong class="font-medium text-ink">{{ t("schedule.footnoteStrong")
      }}</strong>{{ t("schedule.footnoteB") }}
    </p>
  </div>
</template>
