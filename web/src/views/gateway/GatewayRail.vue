<script setup lang="ts">
import { computed } from "vue";
import { useRoute, useRouter } from "vue-router";
import { ArrowLeft } from "lucide-vue-next";
import { t } from "../../lib/i18n";
import { lastMainLocation, returnTarget, returnToMain } from "../../lib/lastLocation";
import { destinationOf } from "../../lib/nav";
import { GATEWAY_ROUTE, GATEWAY_TABS, resolveGatewayKey } from "./tabs";

/**
 * 壳层在 `shell` 态渲染这个左栏（240px），网关页自己只负责右侧内容。
 *
 * 这里**不能**用 `useGateway()`：左栏由 `AppShell` 渲染，挂在 `GatewayView` 的
 * provide 作用域之外，取不到那份 store（会直接抛「未注入」）。因此左栏只做导航，
 * 运行状态胶囊放在容器 header 里展示。
 */
const route = useRoute();
const router = useRouter();

const activeKey = computed(() => resolveGatewayKey(route.query.tab));

/** 返回按钮直接写出目标页名：点之前就知道会回到哪一页，不用先试一次。 */
const backLabel = computed(() => {
  const dest = destinationOf(returnTarget(lastMainLocation()));
  return t("shell.backTo", { page: dest ? t(dest.labelKey) : t("nav.accounts") });
});

function openTab(key: string): void {
  // replace：切 tab 不该把浏览器的后退栈塞满。
  void router.replace({ path: GATEWAY_ROUTE, query: { tab: key } });
}

function backToMain(): void {
  // 回到离开时的页面与位置，而不是固定跳号池首页。
  returnToMain(router);
}

/**
 * 缩放补偿层：外层宽度按 1/倍数 折算，内层反向缩回，
 * 页面放大时网关页左栏同样保持固定宽度。
 */
const railInnerStyle = {
  width: "calc(var(--sider-current) * var(--ui-zoom))",
  height: "calc(100% * var(--ui-zoom))",
  transform: "scale(calc(1 / var(--ui-zoom)))",
  transformOrigin: "top left",
};
</script>

<template>
  <aside
    class="fixed bottom-0 left-0 top-[var(--titlebar-height)] z-[200] flex w-[var(--sider-current)] flex-col"
  >
    <div class="flex min-h-0 shrink-0 flex-col" :style="railInnerStyle">
    <button
      type="button"
      class="block w-full px-4 pb-3 pt-5 text-left transition-colors hover:bg-surface"
      @click="backToMain"
    >
      <h1 class="text-body font-semibold tracking-tight text-ink">{{ t("gateway.shell.title") }}</h1>
      <p class="mt-0.5 flex items-center gap-1 text-caption text-muted">
        <ArrowLeft :size="13" :stroke-width="2" class="shrink-0" />
        {{ backLabel }}
      </p>
    </button>

    <nav class="flex-1 space-y-0.5 overflow-y-auto px-2 pb-3 pt-3">
      <button
        v-for="tab in GATEWAY_TABS"
        :key="tab.key"
        type="button"
        class="flex w-full items-start gap-2.5 rounded-control px-2.5 py-2 text-left transition-colors"
        :class="
          activeKey === tab.key
            ? 'bg-brand-soft text-brand-dark'
            : 'text-ink-soft hover:bg-surface hover:text-ink'
        "
        @click="openTab(tab.key)"
      >
        <component :is="tab.icon" :size="15" :stroke-width="1.9" class="mt-0.5 shrink-0" />
        <span class="min-w-0 flex-1">
          <span class="block truncate text-body-sm" :class="activeKey === tab.key ? 'font-medium' : ''">
            {{ t(tab.labelKey) }}
          </span>
          <span class="mt-0.5 block text-caption leading-snug text-muted">{{ t(tab.hintKey) }}</span>
        </span>
      </button>
    </nav>
    </div>
  </aside>
</template>
