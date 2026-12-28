<script setup lang="ts">
import { computed } from "vue";
import { RouterLink, useRouter } from "vue-router";
import { ListChecks, Moon, Sun } from "lucide-vue-next";
import { t } from "../lib/i18n";
// 侧栏对桌面端与浏览器形态都显示品牌头（见模板）。
import { NAV_DESTINATIONS, SETTINGS_DESTINATION } from "../lib/nav";
import {
  accountCount,
  activityActionable,
  activityPulse,
  health,
  healthUnhandled,
  resolvedTheme,
  scopedPath,
  setTheme,
} from "../stores/app";
import { formatClock } from "../api";
import { lastCheckup } from "../lib/poolPulse";
import { updateBadge, updateState } from "../stores/update";
import {
  failedCount as taskFailed,
  runningCount as taskRunning,
  taskDrawerOpen,
} from "../stores/tasks";

const props = defineProps<{ collapsed: boolean }>();
const emit = defineEmits<{ "update:collapsed": [value: boolean] }>();
const router = useRouter();

/**
 * 主侧栏只放高频业务（清单见 lib/nav.ts）。低频项统一收进左下角的
 * 「设置」按钮，侧栏不被这些项目占位。
 *
 * 地址带上当前作用域（`/s/<scope>/…`）：这样刷新、收藏、分享链接都能带回同一个作用域。
 * 不带前缀的旧地址仍然可用（见 router.ts 的 alias）。
 */
const items = computed(() =>
  NAV_DESTINATIONS.map((item) => ({
    to: scopedPath(item.path),
    label: t(item.labelKey),
    icon: item.icon,
    section: item.section,
    // 号池徽标 = 账号数；活动徽标 = 有可执行项的活动个数（两者语义不同）。
    badge:
      item.key === "accounts"
        ? accountCount.value
        : item.key === "activity"
          ? activityActionable.value
          : item.key === "health"
            ? healthUnhandled.value
            : 0,
    badgeTitle:
      item.key === "activity"
        ? t("shell.activityBadge", { count: activityActionable.value })
        : item.key === "health" && healthUnhandled.value
          ? t("overview.health.title", { count: healthUnhandled.value })
          : "",
  })),
);

/** 侧栏按「账号 / 运营 / 运维」分三段；空分组直接不渲染。 */
const sections = computed(() =>
  (
    [
      { key: "workbench", labelKey: "shell.sectionWorkbench" as const },
      { key: "ops", labelKey: "shell.sectionOps" as const },
      { key: "infra", labelKey: "shell.sectionInfra" as const },
    ] as const
  )
    .map((section) => ({
      ...section,
      items: items.value.filter((item) => item.section === section.key),
    }))
    .filter((section) => section.items.length),
);

/**
 * 主题按钮：纯图标，点一下在浅色/深色之间切换（跟随系统仍去外观里选）。
 * 图标本身表达「当前是暗色/亮色」，title 补充当前模式与下一步动作。
 */
const isDark = computed(() => resolvedTheme() === "dark");
const themeTitle = computed(() =>
  isDark.value ? t("shell.themeToLight") : t("shell.themeToDark"),
);


function toggleTheme(): void {
  setTheme(resolvedTheme() === "dark" ? "light" : "dark");
}

function toggleCollapsed(): void {
  emit("update:collapsed", !props.collapsed);
}

/**
 * 缩放补偿层：外层宽度已按 1/倍数 折算，这里把内层按倍数撑宽再缩回，
 * 保证放大页面时侧栏仍是固定物理宽度，导航文字不会被吹大挤出。
 */
const railInnerStyle = {
  width: "calc(var(--nav-rail-current) * var(--ui-zoom))",
  height: "calc(100% * var(--ui-zoom))",
  transform: "scale(calc(1 / var(--ui-zoom)))",
  transformOrigin: "top left",
};

/** 任务中心角标：进行中优先；没有进行中时提醒失败数。 */
const taskBadge = computed(() => taskRunning.value + taskFailed.value);
const taskBadgeTitle = computed(() =>
  taskRunning.value
    ? t("tasks.badgeRunning", { count: taskRunning.value })
    : taskFailed.value
      ? t("tasks.badgeFailed", { count: taskFailed.value })
      : t("tasks.title"),
);

/** 更新小圆点的 title：给一个比「有新版本」更具体的提示。 */
const updateBadgeTitle = computed(() => {
  const s = updateState.value;
  if (!s || !updateBadge.value) return "";
  if (s.status === "downloaded") {
    return t("update.badge.downloaded", { version: s.version ?? "" });
  }
  return t("update.badge.available", { version: s.version ?? "" });
});

/**
 * 侧栏「运行摘要」：今日活动进度 + 上次巡检结论。
 *
 * 桌面端没有托盘（2.10.1 起关窗即退出），这两行是「不切页面也能看一眼」的地方。
 * 数据都是只读摘要：活动进度来自概览速览，巡检结论只留计数与时间。
 */
const activityLine = computed(() => {
  const pulse = activityPulse.value;
  if (!pulse) return "";
  return t("shell.pulse.activity", {
    done: pulse.activityDone,
    total: pulse.activityTotal,
    todo: pulse.activityActionable,
  });
});

const checkupLine = computed(() => {
  const summary = lastCheckup.value;
  if (!summary) return "";
  return t("shell.pulse.checkup", {
    issues: summary.issues,
    time: formatClock(summary.at),
  });
});

/**
 * 摘要两行都可点：活动行去活动页，巡检行带 `?checkup=1` 去号池
 * 并自动跑一轮只读巡检。摘要只做「告诉我、带我过去」，不在侧栏里放按钮。
 */
function openActivityPulse(): void {
  void router.push(scopedPath("/activity"));
}

function openCheckup(): void {
  void router.push({ path: scopedPath("/accounts"), query: { checkup: "1" } });
}
</script>

<template>
  <aside
    class="fixed bottom-0 left-0 top-[var(--titlebar-height)] z-[200] flex w-[var(--nav-rail-current)] flex-col transition-[width] duration-200 ease-out"
  >
    <div class="flex min-h-0 shrink-0 flex-col" :style="railInnerStyle">
    <!-- 品牌头：桌面端与浏览器形态都保留，版本号唯一来源是 /api/health。 -->
    <div class="flex h-14 shrink-0 items-center gap-2.5" :class="collapsed ? 'px-1.5' : 'px-3'">
      <!-- 品牌块本身就是折叠按钮：logo 图标即展开/收起入口，不再单独摆一个折叠箭头 -->
      <button
        type="button"
        class="grid size-9 shrink-0 place-items-center transition-opacity hover:opacity-90"
        :class="collapsed ? 'mx-auto' : ''"
        :title="collapsed ? t('shell.expandRail') : t('shell.collapseRail')"
        @click="toggleCollapsed"
      >
        <img src="/android-chrome-192x192.png" alt="" class="size-full dark:hidden" />
        <img
          src="/android-chrome-192x192-dark.png"
          alt=""
          class="hidden size-full dark:block"
        />
      </button>

      <template v-if="!collapsed">
        <div class="min-w-0 flex-1">
          <div class="truncate text-title font-semibold tracking-tight">chaierww</div>
          <!-- 版本号只有一个来源：后端 /api/health 报的 __version__。
               以前这里和 web/src/lib/version.ts 各写一份字面量，两处都停在 0.1.0。 -->
          <div v-if="health?.version" class="truncate text-micro text-muted">
            v{{ health.version }}
          </div>
        </div>
      </template>
    </div>

    <nav class="flex-1 overflow-y-auto px-2 py-3">
      <template v-for="(section, sectionIndex) in sections" :key="section.key">
        <div
          v-if="!collapsed"
          class="px-2.5 pb-1.5 text-micro font-medium uppercase tracking-[0.09em] text-muted"
          :class="sectionIndex === 0 ? '' : 'pt-4'"
        >
          {{ t(section.labelKey) }}
        </div>
        <!-- 折叠态没有文字分组，用一道发丝线保留段落感 -->
        <div v-else-if="sectionIndex > 0" class="mx-2 my-2 h-px bg-line-soft" aria-hidden="true" />
        <div class="space-y-0.5">
          <RouterLink
            v-for="item in section.items"
            :key="item.to"
            v-slot="{ navigate, isActive }"
            :to="item.to"
            custom
          >
            <button
              type="button"
              class="relative flex w-full items-center gap-2.5 rounded-control py-2 text-body transition-[background-color,color] duration-150"
              :class="[
                collapsed ? 'justify-center px-1' : 'px-2.5',
                isActive
                  ? 'bg-brand-soft font-medium text-brand-dark'
                  : 'text-ink-soft hover:bg-surface hover:text-ink',
              ]"
              :title="collapsed ? item.label : undefined"
              @click="navigate"
            >
              <span
                v-if="isActive"
                class="absolute left-0 top-1/2 h-4 w-[3px] -translate-y-1/2 rounded-full bg-brand"
              />
              <component :is="item.icon" :size="17" :stroke-width="1.9" class="shrink-0" />
              <template v-if="!collapsed">
                <span class="flex-1 truncate text-left">{{ item.label }}</span>
                <span
                  v-if="item.badge"
                  class="rounded-full px-1.5 py-0.5 text-caption leading-none tabular-nums"
                  :class="isActive ? 'bg-white/80 text-brand-dark dark:bg-white/15' : 'bg-line-soft text-muted'"
                  :title="item.badgeTitle || undefined"
                  :aria-label="item.badgeTitle || undefined"
                >
                  {{ item.badge }}
                </span>
              </template>
            </button>
          </RouterLink>
        </div>
      </template>
    </nav>

    <!-- 运行摘要：今日活动进度 + 上次巡检结论；折叠时让位给图标。两行都可点，直接带到对应页面。 -->
    <div
      v-if="!collapsed && (activityLine || checkupLine)"
      class="mx-2 mb-1 shrink-0 space-y-0.5 rounded-control border border-line-soft bg-surface px-2.5 py-1.5 text-micro leading-snug text-muted"
    >
      <button
        v-if="activityLine"
        type="button"
        class="block w-full truncate rounded text-left transition-colors hover:text-ink"
        :title="activityLine"
        @click="openActivityPulse"
      >
        {{ activityLine }}
      </button>
      <button
        v-if="checkupLine"
        type="button"
        class="block w-full truncate rounded text-left transition-colors hover:text-ink"
        :title="checkupLine"
        @click="openCheckup"
      >
        {{ checkupLine }}
      </button>
    </div>

    <!-- 左下角：设置（与主导航同构）+ 任务 / 搜索 / 主题，一行并排。折叠时都退成图标。 -->
    <div
      class="flex shrink-0 items-center gap-1 p-2"
      :class="collapsed ? 'flex-col' : ''"
    >
      <RouterLink
        :to="SETTINGS_DESTINATION.path"
        custom
        v-slot="{ navigate, isActive }"
        class="min-w-0"
        :class="collapsed ? 'w-full' : 'flex-1'"
      >
        <button
          type="button"
          class="relative flex w-full items-center gap-2 rounded-control py-2 text-body transition-colors"
          :class="[
            collapsed ? 'justify-center px-1' : 'px-2',
            isActive
              ? 'bg-brand-soft font-medium text-brand-dark'
              : 'text-ink-soft hover:bg-surface hover:text-ink',
          ]"
          :title="collapsed ? t(SETTINGS_DESTINATION.labelKey) : undefined"
          @click="navigate"
        >
          <component :is="SETTINGS_DESTINATION.icon" :size="17" :stroke-width="1.9" class="shrink-0" />
          <span v-if="!collapsed" class="flex-1 truncate text-left">
            {{ t(SETTINGS_DESTINATION.labelKey) }}
          </span>
          <!-- 更新小圆点：只作提示，点击行为不变（仍跳设置）。有新版/已下载待重启时亮。 -->
          <span
            v-if="updateBadge"
            class="absolute right-1.5 top-1.5 size-2 rounded-full bg-brand ring-2 ring-canvas"
            :title="updateBadgeTitle"
          />
        </button>
      </RouterLink>

      <button
        type="button"
        class="relative grid size-8 shrink-0 place-items-center rounded-control text-ink-soft transition-colors hover:bg-surface hover:text-ink"
        :title="taskBadgeTitle"
        :aria-label="taskBadgeTitle"
        @click="taskDrawerOpen = true"
      >
        <ListChecks :size="16" :stroke-width="1.9" />
        <span
          v-if="taskBadge"
          class="absolute -right-0.5 -top-0.5 grid min-w-[15px] place-items-center rounded-full px-1 py-[1px] text-[9px] font-semibold leading-none text-white"
          :class="taskFailed && !taskRunning ? 'bg-danger' : 'bg-brand'"
        >
          {{ taskBadge }}
        </span>
      </button>

      <button
        type="button"
        class="grid size-8 shrink-0 place-items-center rounded-control text-ink-soft transition-colors hover:bg-surface hover:text-ink"
        :title="themeTitle"
        :aria-label="themeTitle"
        @click="toggleTheme"
      >
        <Moon v-if="isDark" :size="16" :stroke-width="1.9" />
        <Sun v-else :size="16" :stroke-width="1.9" />
      </button>
    </div>
    </div>
  </aside>
</template>
