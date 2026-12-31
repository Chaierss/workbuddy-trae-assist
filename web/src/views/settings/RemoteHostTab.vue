<script setup lang="ts">
import { computed, onActivated, ref } from "vue";
import {
  ArrowLeftRight,
  KeyRound,
  Loader2,
  MonitorSmartphone,
  RefreshCw,
  Unplug,
} from "lucide-vue-next";
import SectionCard from "../../components/SectionCard.vue";
import StatusPill from "../../components/StatusPill.vue";
import { api, type RemoteLogItem, type RemoteStatus } from "../../api";
import { t } from "../../lib/i18n";
import { toastError, toastSuccess } from "../../lib/toast";

/**
 * 设置 → 远程主机（2.19.0）。
 *
 * 这一页只做一件事：把「一个号只归一台机器」讲清楚。两台机器互发号池名册
 * （谁拥有哪些号），**不交换凭据** —— refreshToken 一次性轮转，两端各刷一次
 * 就互相作废，那是过去整池掉线的根因。
 *
 * 页面不提供任何「同步登录态」的入口：能同步的只有名册，凭据永远不出本机。
 */

const status = ref<RemoteStatus | null>(null);
const loading = ref(false);
const busy = ref("");
const error = ref("");
const baseUrl = ref("");
const pairCodeInput = ref("");
const issuedCode = ref("");

/** 三态：未配对 / 权威端 / 跟随端。徽标与文案都由它决定。 */
const role = computed(() => status.value?.role ?? "");
const paired = computed(() => role.value !== "");

/** 角色文案显式映射：动态拼 key 会让 MessageKey 的类型检查失效。 */
const roleLabel = computed(() => {
  if (role.value === "authority") return t("settings.remote.role.authority");
  if (role.value === "follower") return t("settings.remote.role.follower");
  return t("settings.remote.role.none");
});

function applyStatus(next: RemoteStatus): void {
  status.value = next;
  if (!baseUrl.value) baseUrl.value = next.suggestBaseUrl;
}

async function load(): Promise<void> {
  loading.value = true;
  error.value = "";
  try {
    applyStatus(await api.remoteStatus());
  } catch (exc) {
    error.value = (exc as Error).message;
  } finally {
    loading.value = false;
  }
}

async function run(name: string, task: () => Promise<void>): Promise<void> {
  busy.value = name;
  try {
    await task();
  } catch (exc) {
    toastError((exc as Error).message);
  } finally {
    busy.value = "";
  }
}

function makeCode(): void {
  void run("code", async () => {
    const result = await api.remotePairCode(baseUrl.value);
    applyStatus(result.status);
    issuedCode.value = result.code ?? "";
    toastSuccess(t("settings.remote.codeReady"));
  });
}

function connect(): void {
  void run("connect", async () => {
    const result = await api.remoteConnect(pairCodeInput.value, baseUrl.value);
    applyStatus(result.status);
    pairCodeInput.value = "";
    toastSuccess(t("settings.remote.connected"));
  });
}

function syncNow(): void {
  void run("push", async () => {
    const result = await api.remotePush();
    applyStatus(result.status);
    toastSuccess(t("settings.remote.pushed"));
  });
}

function rotate(): void {
  void run("rotate", async () => {
    const result = await api.remoteRotate(baseUrl.value);
    applyStatus(result.status);
    issuedCode.value = result.code ?? "";
    toastSuccess(t("settings.remote.rotated"));
  });
}

function unpair(): void {
  void run("unpair", async () => {
    const result = await api.remoteDisconnect();
    applyStatus(result.status);
    issuedCode.value = "";
    toastSuccess(t("settings.remote.unpaired"));
  });
}

function copyCode(): void {
  if (!issuedCode.value) return;
  void navigator.clipboard
    ?.writeText(issuedCode.value)
    .then(() => toastSuccess(t("settings.remote.copied")))
    .catch(() => toastError(t("settings.remote.copyFailed")));
}

function when(value: string | null | undefined): string {
  if (!value) return t("settings.remote.never");
  const moment = new Date(value);
  if (Number.isNaN(moment.getTime())) return value;
  return moment.toLocaleString();
}

const logItems = computed<RemoteLogItem[]>(() => status.value?.log ?? []);

onActivated(() => {
  void load();
});
</script>

<template>
  <div class="space-y-4">
    <SectionCard :title="t('settings.remote.title')" :subtitle="t('settings.remote.cardHint')">
      <template #actions>
        <button
          type="button"
          class="flex items-center gap-1.5 rounded-control border border-line px-2.5 py-1 text-caption text-ink-soft transition-colors hover:bg-surface disabled:opacity-50"
          :disabled="loading"
          @click="load"
        >
          <Loader2 v-if="loading" :size="12" class="animate-spin" />
          <RefreshCw v-else :size="12" />
          {{ t("settings.remote.reload") }}
        </button>
      </template>

      <p v-if="error" class="text-caption text-danger">{{ error }}</p>

      <div class="flex flex-wrap items-center gap-2 text-caption text-ink-soft">
        <StatusPill :tone="paired ? 'brand' : 'neutral'">
          {{ roleLabel }}
        </StatusPill>
        <span v-if="status?.peer" class="text-muted">
          {{ t("settings.remote.peerAt", { url: status.peer.baseUrl || t("settings.remote.unknown") }) }}
        </span>
      </div>

      <p class="mt-2 text-caption leading-relaxed text-muted">
        {{ t("settings.remote.boundary") }}
      </p>
    </SectionCard>

    <!-- 未配对：两条路各自一张卡，谁填什么一眼可辨 -->
    <div v-if="!paired" class="grid gap-4 md:grid-cols-2">
      <SectionCard
        :title="t('settings.remote.authority.title')"
        :subtitle="t('settings.remote.authority.hint')"
      >
        <label class="block text-caption text-muted">{{ t("settings.remote.baseUrl") }}</label>
        <input
          v-model="baseUrl"
          type="text"
          class="mt-1 w-full rounded-control border border-line bg-surface px-2.5 py-1.5 text-body-sm text-ink outline-none focus:border-brand"
          :placeholder="status?.suggestBaseUrl ?? ''"
        />
        <button
          type="button"
          class="mt-3 flex items-center gap-1.5 rounded-control bg-brand px-3 py-1.5 text-caption font-medium text-white transition-opacity hover:opacity-90 disabled:opacity-50"
          :disabled="busy === 'code'"
          @click="makeCode"
        >
          <KeyRound :size="12" />
          {{ t("settings.remote.authority.generate") }}
        </button>
        <p class="mt-2 text-caption leading-relaxed text-muted">
          {{ t("settings.remote.authority.step") }}
        </p>
      </SectionCard>

      <SectionCard
        :title="t('settings.remote.follower.title')"
        :subtitle="t('settings.remote.follower.hint')"
      >
        <label class="block text-caption text-muted">{{ t("settings.remote.baseUrl") }}</label>
        <input
          v-model="baseUrl"
          type="text"
          class="mt-1 w-full rounded-control border border-line bg-surface px-2.5 py-1.5 text-body-sm text-ink outline-none focus:border-brand"
          :placeholder="status?.suggestBaseUrl ?? ''"
        />
        <label class="mt-3 block text-caption text-muted">{{
          t("settings.remote.follower.code")
        }}</label>
        <textarea
          v-model="pairCodeInput"
          rows="3"
          class="mt-1 w-full rounded-control border border-line bg-surface px-2.5 py-1.5 font-mono text-caption text-ink outline-none focus:border-brand"
          :placeholder="t('settings.remote.follower.codePlaceholder')"
        />
        <button
          type="button"
          class="mt-3 flex items-center gap-1.5 rounded-control bg-brand px-3 py-1.5 text-caption font-medium text-white transition-opacity hover:opacity-90 disabled:opacity-50"
          :disabled="busy === 'connect' || !pairCodeInput.trim()"
          @click="connect"
        >
          <ArrowLeftRight :size="12" />
          {{ t("settings.remote.follower.connect") }}
        </button>
      </SectionCard>
    </div>

    <!-- 已配对：通道状态 -->
    <SectionCard v-else :title="t('settings.remote.channel.title')">
      <template #actions>
        <button
          type="button"
          class="flex items-center gap-1.5 rounded-control border border-line px-2.5 py-1 text-caption text-ink-soft transition-colors hover:bg-surface disabled:opacity-50"
          :disabled="busy === 'push'"
          @click="syncNow"
        >
          <ArrowLeftRight :size="12" />
          {{ t("settings.remote.syncNow") }}
        </button>
        <button
          type="button"
          class="flex items-center gap-1.5 rounded-control border border-line px-2.5 py-1 text-caption text-ink-soft transition-colors hover:bg-surface disabled:opacity-50"
          :disabled="busy === 'rotate'"
          @click="rotate"
        >
          <KeyRound :size="12" />
          {{ t("settings.remote.rotate") }}
        </button>
        <button
          type="button"
          class="flex items-center gap-1.5 rounded-control border border-line px-2.5 py-1 text-caption text-danger transition-colors hover:bg-surface disabled:opacity-50"
          :disabled="busy === 'unpair'"
          @click="unpair"
        >
          <Unplug :size="12" />
          {{ t("settings.remote.unpair") }}
        </button>
      </template>

      <dl class="grid gap-2 text-caption text-ink-soft sm:grid-cols-2">
        <div class="flex items-center justify-between gap-3 rounded-control bg-surface px-3 py-2">
          <dt class="text-muted">{{ t("settings.remote.peerUrl") }}</dt>
          <dd class="truncate font-mono">{{ status?.peer?.baseUrl || t("settings.remote.unknown") }}</dd>
        </div>
        <div class="flex items-center justify-between gap-3 rounded-control bg-surface px-3 py-2">
          <dt class="text-muted">{{ t("settings.remote.fingerprint") }}</dt>
          <dd class="truncate font-mono">{{ status?.peer?.fingerprint || "—" }}</dd>
        </div>
        <div class="flex items-center justify-between gap-3 rounded-control bg-surface px-3 py-2">
          <dt class="text-muted">{{ t("settings.remote.lastSeen") }}</dt>
          <dd>{{ when(status?.peer?.lastSeenAt) }}</dd>
        </div>
        <div class="flex items-center justify-between gap-3 rounded-control bg-surface px-3 py-2">
          <dt class="text-muted">{{ t("settings.remote.pending") }}</dt>
          <dd>{{ status?.peer?.pending ?? 0 }}</dd>
        </div>
        <div class="flex items-center justify-between gap-3 rounded-control bg-surface px-3 py-2">
          <dt class="text-muted">{{ t("settings.remote.hosted") }}</dt>
          <dd>{{ status?.accounts.hosted ?? 0 }}</dd>
        </div>
        <div class="flex items-center justify-between gap-3 rounded-control bg-surface px-3 py-2">
          <dt class="text-muted">{{ t("settings.remote.awaitingLogin") }}</dt>
          <dd>{{ status?.accounts.pending ?? 0 }}</dd>
        </div>
        <div class="flex items-center justify-between gap-3 rounded-control bg-surface px-3 py-2">
          <dt class="text-muted">{{ t("settings.remote.conflicts") }}</dt>
          <dd>{{ status?.accounts.conflicts ?? 0 }}</dd>
        </div>
      </dl>

      <!-- 待登录 = 移交了但 acceptor 还没登录：那个号现在两边都用不了，是个待办。 -->
      <p
        v-if="(status?.accounts.pending ?? 0) > 0"
        class="mt-3 rounded-control border border-warn/30 bg-warn-soft/40 px-3 py-2 text-caption leading-relaxed text-ink-soft"
      >
        {{ t("settings.remote.awaitingLoginHint", { count: status?.accounts.pending ?? 0 }) }}
      </p>

      <!-- 冲突 = 同一个号两端都还留着凭据。这不是警告而是待办：
           不处理就等着某一端被顶成 invalid_grant。 -->
      <p
        v-if="(status?.accounts.conflicts ?? 0) > 0"
        class="mt-3 rounded-control border border-warn/30 bg-warn-soft/40 px-3 py-2 text-caption leading-relaxed text-ink-soft"
      >
        {{ t("settings.remote.conflictHint", { count: status?.accounts.conflicts ?? 0 }) }}
      </p>

      <div v-if="issuedCode" class="mt-3 rounded-control border border-brand/30 bg-brand-soft/40 p-3">
        <p class="text-caption font-medium text-brand-dark">{{ t("settings.remote.codeTitle") }}</p>
        <textarea
          readonly
          rows="3"
          class="mt-1 w-full rounded-control border border-line bg-surface px-2.5 py-1.5 font-mono text-caption text-ink"
          :value="issuedCode"
        />
        <button
          type="button"
          class="mt-2 rounded-control border border-line px-2.5 py-1 text-caption text-ink-soft transition-colors hover:bg-surface"
          @click="copyCode"
        >
          {{ t("settings.remote.copy") }}
        </button>
      </div>
    </SectionCard>

    <!-- 流水：只出现账号标识与结论，永远不含令牌 -->
    <SectionCard :title="t('settings.remote.log.title')" :subtitle="t('settings.remote.log.hint')" flush>
      <div v-if="!logItems.length" class="px-5 py-4 text-caption text-muted">
        {{ t("settings.remote.log.empty") }}
      </div>
      <ul v-else class="divide-y divide-line-soft">
        <li v-for="item in logItems" :key="`${item.at}-${item.kind}-${item.detail}`" class="px-5 py-2">
          <div class="flex items-center gap-2 text-caption">
            <StatusPill :tone="item.result === 'ok' ? 'brand' : 'warn'">
              {{ item.result }}
            </StatusPill>
            <span class="font-mono text-muted">{{ item.kind }}</span>
            <span class="text-muted">{{ when(item.at) }}</span>
            <MonitorSmartphone :size="11" class="ml-auto text-muted" />
            <span class="text-muted">{{ item.direction === "out" ? "→" : "←" }}</span>
          </div>
          <p v-if="item.detail" class="mt-1 text-caption leading-snug text-ink-soft">
            {{ item.detail }}
          </p>
        </li>
      </ul>
    </SectionCard>
  </div>
</template>
