<script setup lang="ts">
import { computed, onBeforeUnmount, reactive, ref, watch } from "vue";
import { ExternalLink, QrCode, Loader2 } from "lucide-vue-next";
import { api } from "../api";
import { desktop } from "../lib/desktop";
import { t } from "../lib/i18n";
import { useOverlayDismiss } from "../lib/overlay";

type Platform = "workbuddy" | "trae";

const props = defineProps<{ open: boolean; platform: Platform }>();
const emit = defineEmits<{ close: []; imported: [accountId: string] }>();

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
  accountId: "",
  /** 距离授权页过期的剩余秒数；0 表示没有进行中的登录。 */
  remaining: 0,
  /** 浏览器拦截了新标签页（window.open 返回 null），提示用户手动打开。 */
  blocked: false,
});

const platformLabel = computed(() => (active.value === "trae" ? "Trae" : "WorkBuddy"));

const remainingText = computed(() => {
  const total = Math.max(0, state.remaining);
  const minutes = Math.floor(total / 60);
  const seconds = total % 60;
  return `${minutes}:${String(seconds).padStart(2, "0")}`;
});

/** 平台在对话框内切换：入口只保留一个「扫码登录」，不再放两个几乎一样的按钮。 */
const active = ref<Platform>(props.platform);
const platforms: Array<{ id: Platform; label: string }> = [
  { id: "workbuddy", label: "WorkBuddy" },
  { id: "trae", label: "Trae" },
];

let timer: number | null = null;
let countdown: number | null = null;
/** 本轮是否由本弹窗打开了应用内小窗；只关自己开的那个，别误伤其它窗口。 */
let embeddedOpen = false;

function reset(): void {
  state.busy = false;
  state.loginId = null;
  state.uri = "";
  state.error = "";
  state.done = false;
  state.accountName = "";
  state.accountId = "";
  state.remaining = 0;
  state.blocked = false;
  clearCountdown();
}

function clearTimer(): void {
  if (timer !== null) {
    window.clearTimeout(timer);
    timer = null;
  }
}

function clearCountdown(): void {
  if (countdown !== null) {
    window.clearInterval(countdown);
    countdown = null;
  }
}

/** 授权页有效期倒计时；到点直接结束本轮，避免干等 600 秒的后端超时。 */
function startCountdown(seconds: number): void {
  clearCountdown();
  state.remaining = Math.max(0, Math.floor(seconds));
  if (state.remaining <= 0) return;
  countdown = window.setInterval(() => {
    state.remaining = Math.max(0, state.remaining - 1);
    if (state.remaining > 0) return;
    clearCountdown();
    clearTimer();
    closeEmbedded();
    state.error = t("dialog.oauth.expired");
  }, 1000);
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
    startCountdown(res.expiresIn);
    poll();
  } catch (error) {
    state.error = (error as Error).message;
  } finally {
    state.busy = false;
  }
}

/** 两个平台统一：桌面端一律用应用内小窗，避免用户跳出应用后回不来。 */
async function openAuthPage(uri: string): Promise<void> {
  state.blocked = false;
  if (desktop?.webLogin) {
    const res = await desktop.webLogin.open(uri, {
      title: `登录 ${platformLabel.value}`,
      size: "login",
    });
    if (res.ok) {
      embeddedOpen = true;
      return;
    }
  }
  // 不用 noopener 才能拿到返回值：null 代表被浏览器拦截，给用户一条手动入口。
  const win = window.open(uri, "_blank");
  if (win) {
    win.opener = null;
  } else {
    state.blocked = true;
  }
}

async function reopen(): Promise<void> {
  if (!state.uri) return;
  await openAuthPage(state.uri);
}

/** 内嵌窗口异常时的兜底：同一授权页在系统浏览器里再开一个。 */
function openExternal(): void {
  if (!state.uri) return;
  const win = window.open(state.uri, "_blank");
  if (win) {
    win.opener = null;
  } else {
    state.blocked = true;
  }
}

function closeEmbedded(): void {
  if (!embeddedOpen) return;
  embeddedOpen = false;
  if (desktop?.webLogin) {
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
      clearCountdown();
      state.remaining = 0;
      if (res.result) {
        state.done = true;
        state.error = "";
        state.accountName = res.result.account.displayName;
        state.accountId = res.result.account.id;
        closeEmbedded();
      } else if (res.error) {
        state.error = res.error;
      }
      return;
    }
    timer = window.setTimeout(poll, 1500);
  } catch (error) {
    clearCountdown();
    state.remaining = 0;
    state.error = (error as Error).message;
  }
}

/** 出错后原地重试：清掉上一轮登录态，保留当前平台。 */
async function retry(): Promise<void> {
  clearTimer();
  const loginId = state.loginId;
  if (active.value === "trae" && loginId) {
    void api.traeOauthCancel(loginId).catch(() => {});
  }
  closeEmbedded();
  reset();
  await start();
}

function close(): void {
  clearTimer();
  clearCountdown();
  closeEmbedded();
  const imported = state.done;
  const accountId = state.accountId;
  const loginId = state.loginId;
  // 取消未完成的 Trae 登录，释放 17388 回调端口。
  if (active.value === "trae" && loginId && !imported) {
    void api.traeOauthCancel(loginId).catch(() => {});
  }
  reset();
  emit("close");
  if (imported) emit("imported", accountId);
}

watch(
  () => props.open,
  (open) => {
    if (open) {
      active.value = props.platform;
      reset();
    } else {
      clearTimer();
      clearCountdown();
      closeEmbedded();
    }
  },
);

/**
 * 平台切换：等待扫码期间不允许切（端口/轮询状态会对不上）；
 * 出错后允许直接换平台，同时取消上一轮未完成的 Trae 登录，释放回调端口。
 */
function switchPlatform(next: Platform): void {
  if (next === active.value || state.done) return;
  if (state.loginId && !state.error) return;
  if (state.loginId && active.value === "trae") {
    void api.traeOauthCancel(state.loginId).catch(() => {});
  }
  active.value = next;
  reset();
}

onBeforeUnmount(() => {
  clearTimer();
  clearCountdown();
  closeEmbedded();
});

// Esc 关闭等同于「取消」：会一并撤掉未完成的登录并关掉内嵌小窗。
const panel = ref<HTMLElement | null>(null);
useOverlayDismiss({ isOpen: () => props.open, onClose: close, panel });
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
        class="max-h-[calc(100vh-2rem)] w-full max-w-[min(440px,calc(100vw-2rem))] overflow-y-auto rounded-card border border-line bg-surface p-5 shadow-float"
      >
        <h2 class="flex items-center gap-2 text-title font-semibold text-ink">
          <QrCode :size="17" :stroke-width="1.9" class="text-brand" />
          {{ t("dialog.oauth.title", { platform: platformLabel }) }}
        </h2>
        <p class="mt-1.5 text-body-sm leading-relaxed text-muted">
          {{ t("dialog.oauth.desc", { platform: platformLabel }) }}
        </p>

        <!-- 平台选择：等待期间隐藏；出错后保留，方便直接换平台重试 -->
        <div
          v-if="!state.done && (!state.loginId || state.error)"
          class="mt-4 inline-flex rounded-control border border-line p-0.5"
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

        <!-- 未发起 -->
        <div v-if="!state.loginId && !state.done" class="mt-3">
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
        <div v-else-if="state.loginId && !state.done && !state.error" class="mt-4 space-y-3">
          <div class="rounded-control border border-line bg-line-soft/40 p-3">
            <div class="flex flex-wrap items-center gap-x-2 gap-y-1 text-body-sm text-muted">
              <Loader2 :size="13" class="animate-spin text-brand" />
              <span>{{ t("dialog.oauth.waiting") }}</span>
              <span v-if="state.remaining > 0" class="ml-auto text-caption text-ink-soft">
                {{ t("dialog.oauth.expiresIn", { time: remainingText }) }}
              </span>
            </div>
            <p v-if="state.blocked" class="mt-2 text-body-sm text-warn">
              {{ t("dialog.oauth.blocked") }}
            </p>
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
            <button
              type="button"
              class="mt-1 flex items-center gap-1.5 text-body-sm text-brand underline-offset-2 hover:underline"
              @click="openExternal"
            >
              <ExternalLink :size="13" :stroke-width="1.9" />
              {{ t("dialog.oauth.openExternal") }}
            </button>
          </div>
        </div>

        <!-- 完成 -->
        <div v-else-if="state.done" class="mt-4 rounded-control border border-brand-soft bg-brand-soft p-3 text-body text-brand-dark">
          {{ t("dialog.oauth.imported", { name: state.accountName }) }}
        </div>

        <p v-if="state.error" class="mt-3 text-body-sm text-danger">{{ state.error }}</p>

        <div class="mt-4 flex justify-end gap-2">
          <button
            v-if="state.error && !state.done"
            type="button"
            class="rounded-control bg-brand px-3.5 py-2 text-body-sm font-medium text-white transition-colors hover:bg-brand-dark disabled:opacity-60"
            :disabled="state.busy"
            @click="retry"
          >
            {{ t("common.retry") }}
          </button>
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
