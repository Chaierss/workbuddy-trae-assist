<script setup lang="ts">
import { computed, onBeforeUnmount, reactive, ref, watch } from "vue";
import { ExternalLink, QrCode, Loader2 } from "lucide-vue-next";
import { api } from "../api";
import { desktop } from "../lib/desktop";
import { t } from "../lib/i18n";

type Platform = "workbuddy" | "trae";

const props = defineProps<{ open: boolean; platform: Platform }>();
const emit = defineEmits<{ close: []; imported: [] }>();

/**
 * 扫码登录：发起 → 打开授权页 → 轮询结果 → 入库。
 * 后端进程内存保存 loginId→会话，前端负责打开授权页与轮询。
 * 两个平台共用同一套交互：WorkBuddy 走 /api/oauth，Trae 走 /api/trae/oauth。
 */
const state = reactive({
  busy: false,
  loginId: null as string | null,
  uri: "",
  error: "",
  done: false,
  accountName: "",
});

const platformLabel = computed(() => (active.value === "trae" ? "Trae" : "WorkBuddy"));

/** 平台在对话框内切换：入口只保留一个「扫码登录」，不再放两个几乎一样的按钮。 */
const active = ref<Platform>(props.platform);
const platforms: Array<{ id: Platform; label: string }> = [
  { id: "workbuddy", label: "WorkBuddy" },
  { id: "trae", label: "Trae" },
];

let timer: number | null = null;

function reset(): void {
  state.busy = false;
  state.loginId = null;
  state.uri = "";
  state.error = "";
  state.done = false;
  state.accountName = "";
}

function clearTimer(): void {
  if (timer !== null) {
    window.clearTimeout(timer);
    timer = null;
  }
}

async function start(): Promise<void> {
  state.busy = true;
  state.error = "";
  try {
    const res =
      active.value === "trae" ? await api.traeOauthStart() : await api.oauthStart();
    state.loginId = res.loginId;
    state.uri = res.verificationUri;
    // 桌面端把授权页放进自己的窗口；浏览器端才新开标签页。
    await openAuthPage(res.verificationUri);
    poll();
  } catch (error) {
    state.error = (error as Error).message;
  } finally {
    state.busy = false;
  }
}

/** WorkBuddy 在桌面端用内嵌窗口，避免用户跳出应用后回不来。 */
async function openAuthPage(uri: string): Promise<void> {
  if (active.value === "workbuddy" && desktop?.webLogin) {
    const res = await desktop.webLogin.open(uri);
    if (res.ok) return;
  }
  window.open(uri, "_blank", "noopener,noreferrer");
}

async function reopen(): Promise<void> {
  if (!state.uri) return;
  await openAuthPage(state.uri);
}

function closeEmbedded(): void {
  if (active.value === "workbuddy" && desktop?.webLogin) {
    void desktop.webLogin.close().catch(() => {});
  }
}

async function poll(): Promise<void> {
  if (!state.loginId) return;
  try {
    const res =
      active.value === "trae"
        ? await api.traeOauthStatus(state.loginId)
        : await api.oauthStatus(state.loginId);
    if (res.done) {
      if (res.result) {
        state.done = true;
        state.accountName = res.result.account.displayName;
        closeEmbedded();
      } else if (res.error) {
        state.error = res.error;
      }
      return;
    }
    timer = window.setTimeout(poll, 1500);
  } catch (error) {
    state.error = (error as Error).message;
  }
}

function close(): void {
  clearTimer();
  closeEmbedded();
  const imported = state.done;
  const loginId = state.loginId;
  // 取消未完成的 Trae 登录，释放 17388 回调端口。
  if (active.value === "trae" && loginId && !imported) {
    void api.traeOauthCancel(loginId).catch(() => {});
  }
  reset();
  emit("close");
  if (imported) emit("imported");
}

watch(
  () => props.open,
  (open) => {
    if (open) {
      active.value = props.platform;
      reset();
    } else {
      clearTimer();
      closeEmbedded();
    }
  },
);

/** 只在还没发起登录时允许切换平台，避免半个流程切走后端口/轮询状态对不上。 */
function switchPlatform(next: Platform): void {
  if (next === active.value || state.loginId || state.done) return;
  active.value = next;
  reset();
}

onBeforeUnmount(() => {
  clearTimer();
  closeEmbedded();
});
</script>

<template>
  <Teleport to="body">
    <div
      v-if="open"
      class="fixed inset-0 z-[var(--z-modal)] flex items-center justify-center bg-black/30 p-4 sm:p-6"
      @click.self="close"
    >
      <div
        class="max-h-[calc(100vh-2rem)] w-full max-w-[min(440px,calc(100vw-2rem))] overflow-y-auto rounded-card border border-line bg-surface p-5 shadow-float"
      >
        <h2 class="flex items-center gap-2 text-title font-semibold text-ink">
          <QrCode :size="17" :stroke-width="1.9" class="text-brand" />
          {{ t("dialog.oauth.title", { platform: platformLabel }) }}
        </h2>
        <p class="mt-1.5 text-body-sm leading-relaxed text-muted">
          {{ t("dialog.oauth.desc", { platform: platformLabel }) }}
        </p>

        <!-- 未发起 -->
        <div v-if="!state.loginId && !state.done" class="mt-4">
          <div
            class="mb-3 inline-flex rounded-control border border-line p-0.5"
            role="tablist"
            :aria-label="t('accounts.scanLogin')"
          >
            <button
              v-for="p in platforms"
              :key="p.id"
              type="button"
              role="tab"
              :aria-selected="active === p.id"
              class="rounded-[calc(var(--radius-control)-2px)] px-3 py-1 text-body-sm transition-colors"
              :class="
                active === p.id
                  ? 'bg-line-soft font-medium text-ink'
                  : 'text-muted hover:text-ink'
              "
              @click="switchPlatform(p.id)"
            >
              {{ p.label }}
            </button>
          </div>
          <button
            type="button"
            class="flex w-full items-center justify-center gap-2 rounded-control bg-brand px-3.5 py-2.5 text-body font-medium text-white transition-colors hover:bg-brand-dark disabled:opacity-60"
            :disabled="state.busy"
            @click="start"
          >
            <Loader2 v-if="state.busy" :size="14" class="animate-spin" />
            {{ state.busy ? t("dialog.oauth.starting") : t("dialog.oauth.start") }}
          </button>
        </div>

        <!-- 已发起，等待扫码 -->
        <div v-else-if="state.loginId && !state.done" class="mt-4 space-y-3">
          <div class="rounded-control border border-line bg-line-soft/40 p-3">
            <div class="flex items-center gap-2 text-body-sm text-muted">
              <Loader2 :size="13" class="animate-spin text-brand" />
              {{ t("dialog.oauth.waiting") }}
            </div>
            <a
              :href="state.uri"
              target="_blank"
              rel="noopener noreferrer"
              class="mt-2 flex items-center gap-1.5 break-all text-body-sm text-brand underline-offset-2 hover:underline"
              @click.prevent="reopen"
            >
              <ExternalLink :size="13" :stroke-width="1.9" />
              {{ t("dialog.oauth.reopen") }}
            </a>
          </div>
        </div>

        <!-- 完成 -->
        <div v-else-if="state.done" class="mt-4 rounded-control border border-brand-soft bg-brand-soft p-3 text-body text-brand-dark">
          {{ t("dialog.oauth.imported", { name: state.accountName }) }}
        </div>

        <p v-if="state.error" class="mt-3 text-body-sm text-danger">{{ state.error }}</p>

        <div class="mt-4 flex justify-end">
          <button
            type="button"
            class="rounded-control border border-line px-3.5 py-2 text-body-sm text-ink-soft transition-colors hover:border-line-strong hover:text-ink"
            @click="close"
          >
            {{ state.done ? t("dialog.oauth.done") : t("common.cancel") }}
          </button>
        </div>
      </div>
    </div>
  </Teleport>
</template>
