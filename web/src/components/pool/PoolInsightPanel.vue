<script setup lang="ts">
import { computed } from "vue";
import { CalendarClock, Loader2, RefreshCw, ScrollText, ListChecks } from "lucide-vue-next";
import SectionCard from "../SectionCard.vue";
import type { PoolInsight } from "../../api";
import { formatTime } from "../../api";
import { t } from "../../lib/i18n";
import { BAND_LABEL, BAND_ORDER, BAND_TONE, type Band } from "../../lib/poolBands";
import type { BandFilter } from "../../lib/accountFilter";

/**
 * 号池洞察面板：可调度分布 / 补号计划 / 到期日历。
 *
 * 三块都只读：判定在后端，前端不重算分数也不外推「还能撑几天」。
 * 分档点一下就按同一口径筛卡片 —— 面板说「观察档 3 个」，点开就必须是这 3 个。
 */
const props = defineProps<{
  insight: PoolInsight | null;
  strategy: PoolInsight["strategy"];
  days: 7 | 30 | 90;
  loading?: boolean;
  error?: string;
  /** 当前分档筛选（与工具栏同一个值）：高亮对应格子。 */
  band?: BandFilter;
}>();

const emit = defineEmits<{
  strategy: [strategy: PoolInsight["strategy"]];
  days: [days: 7 | 30 | 90];
  band: [band: BandFilter];
  refresh: [];
  audit: [];
  playbook: [];
}>();

const STRATEGIES: PoolInsight["strategy"][] = ["balanced", "drainFirst", "keepLarge"];
const STRATEGY_LABEL = {
  balanced: "accounts.insight.strategy.balanced",
  drainFirst: "accounts.insight.strategy.drainFirst",
  keepLarge: "accounts.insight.strategy.keepLarge",
} as const;

const supply = computed(() => props.insight?.supply ?? null);
const calendar = computed(() => props.insight?.calendar ?? null);

const supplyText = computed(() => {
  const plan = supply.value;
  if (!plan) return "";
  if (plan.needed === null || !plan.neededAt) {
    return t("accounts.insight.supply.ok", {
      days: plan.horizonDays,
      min: plan.minHealthy,
      now: plan.healthyNow,
    });
  }
  return t("accounts.insight.supply.need", {
    date: plan.neededAt,
    min: plan.minHealthy,
    needed: plan.needed,
    now: plan.healthyNow,
  });
});

/** 最早失去的几个号：只列前 5 个，避免把面板撑成一张表。 */
const drivers = computed(() => (supply.value?.drivers ?? []).slice(0, 5));

/** 日历格子：窗口内每天一格，超过 30 天时按 10 列折行仍然可读。 */
const buckets = computed(() => calendar.value?.buckets ?? []);
const maxBucket = computed(() =>
  buckets.value.reduce((max, item) => Math.max(max, item.count), 0),
);

/** 格子的深浅：0 个用灰底，其余按占最大值的比例分三档。 */
function bucketTone(count: number): string {
  if (!count) return "bg-line-soft/50 text-muted";
  const ratio = maxBucket.value ? count / maxBucket.value : 1;
  if (ratio >= 0.67) return "bg-danger-soft text-danger border border-danger/30";
  if (ratio >= 0.34) return "bg-warn-soft text-warn border border-warn/30";
  return "bg-brand-soft text-brand-dark border border-brand/20";
}

function bucketTitle(date: string, count: number): string {
  return t("accounts.insight.calendar.day", { date, count });
}

function toggleBand(band: Band): void {
  emit("band", props.band === band ? "" : band);
}

const expiredCount = computed(() => calendar.value?.expired.length ?? 0);
</script>

<template>
  <SectionCard :title="t('accounts.insight.title')" :subtitle="t('accounts.insight.desc')">
    <template #actions>
      <button
        type="button"
        class="inline-flex items-center gap-1 rounded-control border border-line bg-surface px-2 py-1 text-caption text-ink-soft transition-colors hover:border-line-strong hover:text-ink"
        :title="t('accounts.insight.playbookHint')"
        @click="emit('playbook')"
      >
        <ListChecks :size="12" :stroke-width="2" />
        {{ t("accounts.insight.playbook") }}
      </button>
      <button
        type="button"
        class="inline-flex items-center gap-1 rounded-control border border-line bg-surface px-2 py-1 text-caption text-ink-soft transition-colors hover:border-line-strong hover:text-ink"
        :title="t('accounts.insight.auditHint')"
        @click="emit('audit')"
      >
        <ScrollText :size="12" :stroke-width="2" />
        {{ t("accounts.insight.audit") }}
      </button>
      <button
        type="button"
        class="inline-flex items-center gap-1 rounded-control px-2 py-1 text-caption text-muted transition-colors hover:bg-line-soft hover:text-ink disabled:opacity-60"
        :disabled="loading"
        :title="t('accounts.insight.refresh')"
        @click="emit('refresh')"
      >
        <Loader2 v-if="loading" :size="12" :stroke-width="2" class="animate-spin" />
        <RefreshCw v-else :size="12" :stroke-width="2" />
        {{ loading ? t("accounts.insight.loading") : t("accounts.insight.refresh") }}
      </button>
    </template>

    <p v-if="error" class="mb-3 rounded-control bg-warn-soft px-3 py-2 text-body-sm text-warn">
      {{ t("accounts.insight.failed", { reason: error }) }}
    </p>

    <div class="flex flex-wrap items-center gap-2">
      <!-- 策略只改排序口径：不改任何账号状态，别让用户以为点了会动号 -->
      <div
        class="flex items-center gap-1 rounded-control border border-line bg-surface p-1"
        :title="t('accounts.insight.strategyHint')"
      >
        <button
          v-for="option in STRATEGIES"
          :key="option"
          type="button"
          class="rounded-control px-2.5 py-[3px] text-caption transition-colors"
          :class="
            strategy === option ? 'bg-line-soft text-ink' : 'text-muted hover:text-ink-soft'
          "
          @click="emit('strategy', option)"
        >
          {{ t(STRATEGY_LABEL[option]) }}
        </button>
      </div>
      <div class="flex items-center gap-1 rounded-control border border-line bg-surface p-1">
        <button
          v-for="option in [7, 30, 90] as const"
          :key="option"
          type="button"
          class="rounded-control px-2.5 py-[3px] text-caption transition-colors"
          :class="days === option ? 'bg-line-soft text-ink' : 'text-muted hover:text-ink-soft'"
          @click="emit('days', option)"
        >
          {{ t("accounts.insight.windowDays", { days: option }) }}
        </button>
      </div>
      <span v-if="insight" class="text-caption text-muted">
        {{ t("accounts.insight.generatedAt", { time: formatTime(insight.generatedAt) }) }}
      </span>
    </div>

    <p v-if="!insight" class="mt-4 text-body-sm text-muted">
      {{ loading ? t("accounts.insight.loading") : t("accounts.insight.empty") }}
    </p>

    <div v-else class="mt-3 grid gap-3 lg:grid-cols-3">
      <!-- 一、可调度分布：点一档就筛卡片，再点取消 -->
      <div class="rounded-control border border-line px-3 py-2.5">
        <div class="flex items-center justify-between gap-2">
          <span class="text-caption text-muted">{{ t("accounts.insight.bands.title") }}</span>
          <span class="text-micro text-muted">{{ t("accounts.insight.bands.hint") }}</span>
        </div>
        <div class="mt-2 grid grid-cols-2 gap-1.5">
          <button
            v-for="band in BAND_ORDER"
            :key="band"
            type="button"
            class="flex items-center justify-between gap-2 rounded-control border px-2 py-1.5 text-left transition-opacity hover:opacity-85"
            :class="[
              BAND_TONE[band],
              props.band === band ? 'ring-1 ring-brand/50' : '',
            ]"
            :aria-pressed="props.band === band"
            @click="toggleBand(band)"
          >
            <span class="truncate text-caption">{{ t(BAND_LABEL[band]) }}</span>
            <span class="shrink-0 font-ledger text-body-sm font-semibold tabular-nums">
              {{ insight.bands[band] ?? 0 }}
            </span>
          </button>
        </div>
      </div>

      <!-- 二、补号计划：只做确定性外推，不猜「未来会坏几个」 -->
      <div class="rounded-control border border-line px-3 py-2.5">
        <div class="text-caption text-muted">{{ t("accounts.insight.supply.title") }}</div>
        <p class="mt-1.5 text-body-sm leading-relaxed text-ink">{{ supplyText }}</p>
        <div v-if="drivers.length" class="mt-2 space-y-0.5">
          <div class="text-micro text-muted">{{ t("accounts.insight.supply.drivers") }}</div>
          <div
            v-for="row in drivers"
            :key="`${row.accountId}-${row.date}`"
            class="truncate text-caption text-ink-soft"
            :title="`${row.displayName} · ${row.date}`"
          >
            {{ row.displayName }} · {{ row.date }} ·
            {{
              row.reason === "expiry"
                ? t("accounts.insight.supply.expiry")
                : t("accounts.insight.supply.credits")
            }}
          </div>
        </div>
      </div>

      <!-- 三、到期日历：逐日格子，已过期的单独计数 -->
      <div class="rounded-control border border-line px-3 py-2.5">
        <div class="flex items-center justify-between gap-2">
          <span class="flex items-center gap-1 text-caption text-muted">
            <CalendarClock :size="12" :stroke-width="2" />
            {{ t("accounts.insight.calendar.title") }}
          </span>
          <span class="text-micro text-muted">
            {{ t("accounts.insight.calendar.summary", { week: calendar?.week ?? 0, days: calendar?.days ?? 0, month: calendar?.month ?? 0 }) }}
          </span>
        </div>
        <div class="mt-2 grid grid-cols-10 gap-1">
          <div
            v-for="bucket in buckets"
            :key="bucket.date"
            class="flex h-6 items-center justify-center rounded-badge text-micro tabular-nums"
            :class="bucketTone(bucket.count)"
            :title="bucketTitle(bucket.date, bucket.count)"
          >
            {{ Number(bucket.date.slice(8)) }}
          </div>
        </div>
        <p v-if="expiredCount" class="mt-1.5 text-caption text-danger">
          {{ t("accounts.insight.calendar.expired", { count: expiredCount }) }}
          <span class="text-muted">
            · {{ calendar?.expired.slice(0, 3).map((item) => item.displayName).join(" / ") }}
          </span>
        </p>
      </div>
    </div>

    <p
      v-if="insight"
      class="mt-2 text-micro leading-relaxed text-muted"
    >
      {{ t("accounts.insight.footnote", { window: insight.windowDays }) }}
    </p>
  </SectionCard>
</template>
