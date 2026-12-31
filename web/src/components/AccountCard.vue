<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from "vue";
import {
  BadgeCheck,
  Check,
  ChevronDown,
  CircleAlert,
  Clock,
  Coins,
  Download,
  History,
  Layers,
  Loader2,
  MoreHorizontal,
  MonitorSmartphone,
  Pencil,
  QrCode,
  RefreshCw,
  Repeat2,
  ShieldCheck,
  Sparkles,
  Stethoscope,
  Trash2,
} from "lucide-vue-next";
import StatusPill from "./StatusPill.vue";
import {
  formatAmount,
  formatExpiry,
  formatTime,
  type Account,
  type ActivityBrief,
  type CreditInfo,
  type IsolationItem,
  type MigrationPreview,
  type StabilityAccount,
  type SyncAccountStatus,
} from "../api";
import { t, type MessageKey } from "../lib/i18n";

/** 卡片上的风险筛选口径，与号池页顶部的健康度卡片一致。 */
export type RiskKey = "credential" | "expiring" | "low";
const LOW_CREDITS = 100;

const props = defineProps<{
  account: Account;
  isCurrent?: boolean;
  switchBlockedReason?: string | null;
  busy?: boolean;
  credit?: CreditInfo | null;
  /** 今日活动余量：null 表示还没拿到检测结果，不显示这一块。 */
  activity?: ActivityBrief | null;
  selected?: boolean;
  /** 切换迁移预检结果：null 未拉、loading 拉取中、none 拉取失败。 */
  preview?: MigrationPreview | "loading" | "none" | null;
  /** 会话同步状态：没采过 / 无镜像时不显示徽标。 */
  sync?: SyncAccountStatus | null;
  /** 卡片密度：compact 只留身份 + 主状态，次级信息收进舒适视图。 */
  density?: "compact" | "comfortable";
  /** 稳定度：null = 还没拉到，不占位。 */
  stability?: StabilityAccount | null;
  /** 网关隔离台账：active 时在卡片上标出来。 */
  isolation?: IsolationItem | null;
  /** 号池里同号记录的总条数（含自己）：>1 时显示「同号 ×N」角标。 */
  duplicateCount?: number;
  /** 本机是否有可读取的桌面客户端：服务端部署时没有，隐藏「从客户端导入」。 */
  clientImportable?: boolean;
}>();

const emit = defineEmits<{
  switch: [account: Account];
  remove: [account: Account];
  toggle: [account: Account];
  editNote: [account: Account];
  filter: [risk: RiskKey];
  preview: [account: Account];
  /** 手动触发这个号的凭据续期 / 验活。 */
  refreshCredential: [account: Account];
  /** 连续失败已熔断：清掉计数，恢复自动续期。 */
  resumeCredential: [account: Account];
  /** 需重新登录时：打开扫码登录。 */
  relogin: [account: Account];
  /** 需重新登录时：从本机客户端重新导入。 */
  reimport: [account: Account];
  /** 点击「今日活动」行：去活动页查看并执行这个号的可自动项。 */
  openActivity: [account: Account];
  /** 打开只读诊断：六步指出凭据卡在哪一步。 */
  diagnose: [account: Account];
  /** 打开凭据巡检历史时间线。 */
  history: [account: Account];
  /** 打开稳定度抽屉（成功率 / 登录失效 / 隔离状态）。 */
  stability: [account: Account];
  /** 点「同号 ×N」角标：把这组同号条目就地合并。 */
  mergeDuplicates: [account: Account];
  /** 把这个号移交给另一台机器（本机删凭据、只留只读卡）。 */
  handoff: [account: Account];
}>();

const PALETTE = [
  "var(--color-avatar-1)",
  "var(--color-avatar-2)",
  "var(--color-avatar-3)",
  "var(--color-avatar-4)",
  "var(--color-avatar-5)",
  "var(--color-avatar-6)",
  "var(--color-avatar-7)",
  "var(--color-avatar-8)",
];

const avatarColor = computed(() => {
  let hash = 0;
  for (const char of props.account.id) hash = (hash * 31 + char.charCodeAt(0)) >>> 0;
  return PALETTE[hash % PALETTE.length];
});

const initial = computed(() => {
  const name = props.account.displayName.replace(/\s+/g, "");
  return name.slice(0, 1) || "?";
});

/**
 * 平台头像加载失败（图被删 / 断网 / 换号后地址失效）时退回字首。
 * 地址变化就重置：刷新把头像换了，新地址还有一次机会。
 */
const avatarFailed = ref(false);
watch(
  () => props.account.avatarUrl,
  () => {
    avatarFailed.value = false;
  },
);

const stateMap: Record<string, { textKey: MessageKey; tone: "warn" } | null> = {
  usable: null,
  unverified: null,
  relogin_required: { textKey: "accounts.state.relogin", tone: "warn" },
  unknown: { textKey: "accounts.state.unknown", tone: "warn" },
};

/** 只有异常状态（需重新登录 / 未知）才显示徽标；正常/未切换过不显示。 */
const stateInfo = computed(() =>
  // 托管卡没有凭据，`unknown` 是「本机不持有」而不是「状态不明」，别挂一个黄色「未知」。
  props.account.syncRole === "hosted"
    ? null
    : (stateMap[props.account.credentialState] ?? null),
);

/**
 * 登录态徽标：只提示「不正常」的三种，正常（valid）不占位。
 * `unknown` 也藏起来 —— 没探测过不是异常，否则每张卡都多一个灰点。
 */
const loginMap: Record<
  string,
  { textKey: MessageKey; tone: "warn" | "danger" } | null
> = {
  unknown: null,
  valid: null,
  expiring: { textKey: "accounts.login.expiring", tone: "warn" },
  invalid: { textKey: "accounts.login.invalid", tone: "danger" },
  blocked: { textKey: "accounts.login.blocked", tone: "warn" },
};

const loginInfo = computed(() => loginMap[props.account.loginState] ?? null);

/** 今日活动行始终可点：点进活动页，由那边统一执行。 */
const activityHint = computed(() =>
  props.activity ? t("accounts.activity.runHint") : "",
);

/** 积分四态：加载中 / 不可查 / 查询失败 / 正常。 */
const creditState = computed(() => {
  const info = props.credit;
  if (!info) return "loading";
  if (!info.available) return "unavailable";
  if (info.error) return "error";
  return "ok";
});

const creditText = computed(() => {
  const info = props.credit;
  // 凭据已判失效时，积分拉不到就是它的果，别再重复报「查询失败」误导成接口坏了。
  if (
    props.account.loginState === "invalid"
    || props.account.credentialState === "relogin_required"
  ) {
    return t("accounts.login.invalid");
  }
  if (!info) return t("accounts.credit.loading");
  if (!info.available) return t("accounts.credit.unavailable");
  if (info.error) return t("accounts.credit.error");
  return formatCredits(info.credits);
});

/** 总积分展示：查得到 total 且 > 0 时显示「剩余 / 总」。 */
const totalText = computed(() => {
  const info = props.credit;
  if (!info?.available || info.error) return "";
  if (info.total === null || info.total === undefined || info.total <= 0) return "";
  return formatCredits(info.total);
});

const creditTooltip = computed(() => {
  const info = props.credit;
  if (!info) return t("accounts.credit.checking");
  if (!info.available) return info.error ?? t("accounts.credit.noCredential");
  if (info.error) return info.error;
  const parts = [
    info.total
      ? t("accounts.credit.remainingOfTotal", { total: formatCredits(info.total) })
      : t("accounts.credit.remaining"),
  ];
  if (info.expiresAt) parts.push(formatExpiry(info.expiresAt));
  if (info.updatedAt) parts.push(t("accounts.credit.updatedAt", { time: formatTime(info.updatedAt) }));
  return parts.join(t("accounts.credit.join"));
});

const platformLabel = computed(() => {
  if (props.account.platform === "trae") return "Trae";
  if (props.account.platform === "workbuddy") return "WorkBuddy";
  return props.account.platform;
});

/** 订阅 / 套餐档位徽标。 */
const subscriptionLabel = computed(() => {
  const info = props.credit;
  if (!info?.available || info.error) return "";
  return info.subscription ?? (info.isPaid ? t("accounts.subscription.paid") : "");
});

/** 积分包明细（有名字、剩余、总额、到期）。 */
const packageRows = computed(() => {
  const info = props.credit;
  if (!info?.available || info.error) return [];
  const packages = info.packages ?? [];
  return packages
    .filter((p) => p.name)
    .slice(0, 8)
    .map((p) => {
      const remaining = p.remaining ?? 0;
      const total = p.total ?? null;
      const ratio = total && total > 0 ? Math.min(remaining / total, 1) : null;
      return {
        name: p.name,
        remaining: formatCredits(remaining),
        total: total !== null ? formatCredits(total) : null,
        expires: p.expiresAt ? formatExpiry(p.expiresAt) : "",
        kind: p.kind,
        ratio,
      };
    });
});

/** 只有查到可用积分、且有到期日时才显示到期徽标。 */
const expiryLabel = computed(() => {
  const info = props.credit;
  if (!info?.available || !info.expiresAt) return "";
  return t("accounts.expiry", { date: formatExpiry(info.expiresAt) });
});

const expiryClasses = computed(() =>
  props.credit?.expiringSoon ? "text-danger" : "text-muted",
);

/** 积分包明细默认折叠，有内容时可展开。 */
const packagesOpen = ref(false);
const hasPackages = computed(() => packageRows.value.length > 0);

/** 余量比例 = 剩余 / 总额；查不到总额时返回 null（不画条，避免拿 0 冒充）。 */
const creditRatio = computed(() => {
  const info = props.credit;
  if (!info?.available || info.error) return null;
  if (!info.total || info.total <= 0 || info.credits === null) return null;
  return Math.max(0, Math.min(info.credits / info.total, 1));
});

/** 余量条的配色档位：<15% 泛红、<40% 琥珀、其余品牌绿。 */
const creditTone = computed<"low" | "mid" | "normal">(() => {
  const ratio = creditRatio.value;
  if (ratio === null) return "normal";
  if (ratio <= 0.15) return "low";
  if (ratio <= 0.4) return "mid";
  return "normal";
});

/** 卡片上的风险徽标：点击即按同一口径筛选号池。 */
const risks = computed<Array<{ key: RiskKey; label: string; tone: string }>>(() => {
  const out: Array<{ key: RiskKey; label: string; tone: string }> = [];
  // 托管卡在本机没有凭据：`credentialState` 是 `unknown` 而非「凭据异常」，
  // 余额 / 到期这些本地读数对它也没有意义 —— 一个风险徽标都不该有。
  if (props.account.syncRole === "hosted") return out;
  if (props.account.credentialState !== "usable") {
    out.push({
      key: "credential",
      label: t("accounts.health.credential"),
      tone: "border-warn/30 bg-warn-soft text-warn",
    });
  }
  const info = props.credit;
  const usable = info?.available && !info.error;
  if (usable && info.expiringSoon) {
    out.push({
      key: "expiring",
      label: t("accounts.health.expiring"),
      tone: "border-danger/25 bg-danger-soft text-danger",
    });
  }
  if (usable && info.credits !== null && info.credits !== undefined && info.credits < LOW_CREDITS) {
    out.push({
      key: "low",
      label: t("accounts.health.low"),
      tone: "border-warn/30 bg-warn-soft text-warn",
    });
  }
  return out;
});

/** 稳定度徽标：隔离优先，其次成功率；没有样本时明确写「样本不足」。 */
const stabilityInfo = computed<{ label: string; tone: string; title: string } | null>(() => {
  if (props.isolation?.active) {
    return {
      label: t("accounts.stability.isolated"),
      tone: "border-warn/30 bg-warn-soft text-warn",
      title: t("accounts.stability.isolatedHint", {
        until: props.isolation.isolatedUntil ? formatTime(props.isolation.isolatedUntil) : "",
      }),
    };
  }
  const info = props.stability;
  if (!info) return null;
  if (info.switchRate !== null) {
    return {
      label: t("accounts.stability.rate", { rate: Math.round(info.switchRate * 100) }),
      tone:
        info.switchRate >= 0.9
          ? "border-brand/25 bg-brand-soft text-brand-dark"
          : info.switchRate >= 0.7
            ? "border-warn/30 bg-warn-soft text-warn"
            : "border-danger/25 bg-danger-soft text-danger",
      title: info.lastReason || t("accounts.stability.rateHint", { count: info.switchTotal }),
    };
  }
  if (info.loginInvalid === null && info.refreshFailed === null && info.gatewayFailed === null) {
    return {
      label: t("accounts.stability.noSamples"),
      tone: "border-line bg-line-soft text-muted",
      title: t("accounts.stability.noSamplesHint"),
    };
  }
  return null;
});

/** 预检摘要：把「切换会迁移多少」直接摊在卡片上，少点一次对话框。 */
const previewText = computed(() => {
  const preview = props.preview;
  if (!preview) return "";
  if (preview === "loading") return t("accounts.preview.loading");
  if (preview === "none") return t("accounts.preview.failed");
  if (!preview.valid) return preview.reason ?? t("accounts.preview.invalid");
  const parts: string[] = [];
  if (preview.sessions) {
    if (preview.sessions.error) parts.push(t("accounts.preview.sessionError"));
    else parts.push(t("accounts.preview.sessions", { count: preview.sessions.copyCount }));
  }
  if (preview.memory) parts.push(t("accounts.preview.memory", { count: preview.memory.wouldAppend }));
  if (preview.connectors) {
    parts.push(t("accounts.preview.connectors", { count: preview.connectors.addedKeys }));
  }
  return parts.length ? parts.join(" · ") : t("accounts.preview.none");
});

/** 会话同步徽标：没有镜像、没有待应用、没有冲突时整行不占位。 */
const syncLabel = computed(() => {
  const state = props.sync;
  if (!state) return "";
  if (!state.items && !state.pending && !state.conflicts) return "";
  const parts = [t("accounts.sync.mirrored", { count: state.items })];
  if (state.pending) parts.push(t("accounts.sync.pending", { count: state.pending }));
  if (state.conflicts) parts.push(t("accounts.sync.conflicts", { count: state.conflicts }));
  return parts.join(" · ");
});

const syncTooltip = computed(() => {
  const state = props.sync;
  if (!state) return "";
  return state.lastError || t("accounts.sync.tooltip");
});

/** 凭据到期时间：客户端信封凭据没有这个值，整行不显示。 */
const credentialExpiryLabel = computed(() => {
  const iso = props.account.credentialExpiresAt;
  if (!iso) return "";
  const at = new Date(iso);
  if (Number.isNaN(at.getTime())) return "";
  // 已过期就不再说「几号到期」，直接说下一步该怎么办。
  if (at.getTime() <= Date.now()) return t("accounts.credential.expired");
  // 这是**未来**时间：不能复用 formatTime（它按「多久以前」算，未来会显示成「刚刚」）。
  return t("accounts.credential.expiry", { time: at.toLocaleDateString() });
});

const credentialExpired = computed(() => {
  const iso = props.account.credentialExpiresAt;
  if (!iso) return false;
  const at = new Date(iso);
  return !Number.isNaN(at.getTime()) && at.getTime() <= Date.now();
});

/** compact 下收起次级行；凭据已过期、同步冲突这类异常仍然保留。 */
const showSecondary = computed(() => props.density !== "compact");

/** 这个号已被上游判定失效：卡片上直接给修复入口，不用再翻菜单。 */
const needsRelogin = computed(() => props.account.credentialState === "relogin_required");

/**
 * 托管号（2.19.0）：这个号归另一台机器，本机只有一张只读卡（没有任何凭据）。
 *
 * 要分成两种：已经在对端名册里（`syncPending=false`，就是「在那儿用着」），
 * 和「刚从本机移交出去、对端还没登录」（`syncPending=true`）。后者是待办 ——
 * 只用「托管」一个词，用户会以为已经搬完了，其实那个号现在两边都不能用。
 */
const hosted = computed(() => props.account.syncRole === "hosted");
const hostedBadge = computed(() =>
  props.account.syncPending ? t("accounts.sync.awaitingLogin") : t("accounts.sync.hosted"),
);
const hostedHint = computed(() => {
  if (props.account.syncPending) return t("accounts.sync.pendingHint");
  const seen = props.account.syncSeenAt;
  return seen
    ? t("accounts.sync.hint", { time: formatTime(seen) })
    : t("accounts.sync.readonly");
});

/**
 * 凭据巡检明细：只在异常状态下展示，正常号不占高度。
 * 失败原文可能很长（上游英文），整行截断、完整内容放 tooltip。
 */
const credentialAudit = computed(() => {
  if (!needsRelogin.value && !credentialExpired.value) return null;
  const checked = props.account.credentialCheckedAt;
  const refreshed = props.account.credentialRefreshedAt;
  const detail = props.account.credentialDetail;
  const code = props.account.credentialErrorCode;
  if (!checked && !refreshed && !detail && !code) return null;
  return {
    text: [
      checked ? t("accounts.credential.checkedAt", { time: formatTime(checked) }) : "",
      refreshed ? t("accounts.credential.refreshedAt", { time: formatTime(refreshed) }) : "",
      detail,
    ]
      .filter(Boolean)
      .join(" · "),
    tooltip: [detail, code ? `code=${code}` : ""].filter(Boolean).join(" · "),
  };
});

/** 悬浮卡片时才拉预检，避免进页面就把所有账号的库都打开。 */
function requestPreview(): void {
  if (props.isCurrent) return;
  if (!showSecondary.value) return;
  if (!props.preview) emit("preview", props.account);
}

/**
 * 低频操作菜单：诊断 / 历史 / 删除收进「更多」，底部只留切换、续期和这一颗入口。
 * 面板用 fixed 挂到 body —— 卡片自己 overflow-hidden，就地弹会被裁掉。
 */
const menuOpen = ref(false);
const menuAnchor = ref<HTMLElement | null>(null);
const menuPanel = ref<HTMLElement | null>(null);
const menuStyle = ref<Record<string, string>>({});

function detachMenuListeners(): void {
  window.removeEventListener("pointerdown", onOutsidePointer, true);
  window.removeEventListener("keydown", onMenuKeydown, true);
  window.removeEventListener("scroll", closeMenu, true);
  window.removeEventListener("resize", closeMenu);
}

function closeMenu(): void {
  if (!menuOpen.value) return;
  menuOpen.value = false;
  detachMenuListeners();
}

function onOutsidePointer(event: PointerEvent): void {
  const target = event.target as Node | null;
  if (menuAnchor.value?.contains(target) || menuPanel.value?.contains(target)) return;
  closeMenu();
}

function onMenuKeydown(event: KeyboardEvent): void {
  if (event.key === "Escape") closeMenu();
}

function toggleMenu(): void {
  if (menuOpen.value) {
    closeMenu();
    return;
  }
  const rect = menuAnchor.value?.getBoundingClientRect();
  if (!rect) return;
  // 面板宽 144px：与按钮右对齐；空间够就向上弹，否则落到按钮下方。
  const left = Math.max(8, Math.round(rect.right - 144));
  menuStyle.value =
    rect.top > 170
      ? { top: `${Math.round(rect.top - 8)}px`, left: `${left}px`, transform: "translateY(-100%)" }
      : { top: `${Math.round(rect.bottom + 6)}px`, left: `${left}px` };
  menuOpen.value = true;
  window.addEventListener("pointerdown", onOutsidePointer, true);
  window.addEventListener("keydown", onMenuKeydown, true);
  window.addEventListener("scroll", closeMenu, true);
  window.addEventListener("resize", closeMenu);
}

function pickMenu(action: "diagnose" | "history" | "resume" | "remove" | "handoff"): void {
  closeMenu();
  if (action === "diagnose") emit("diagnose", props.account);
  else if (action === "history") emit("history", props.account);
  else if (action === "resume") emit("resumeCredential", props.account);
  else if (action === "handoff") emit("handoff", props.account);
  else emit("remove", props.account);
}

onBeforeUnmount(detachMenuListeners);

function formatCredits(value: number | null): string {
  if (value === null) return "—";
  return formatAmount(value);
}
</script>

<template>
  <article
    class="card-halo group relative flex flex-col overflow-hidden rounded-card border bg-surface p-2 transition-all duration-200"
    :class="
      isCurrent
        ? 'card-current border-brand/50'
        : selected
          ? 'card-halo--selected border-brand/35'
          : 'border-line hover:-translate-y-0.5 hover:border-line-strong'
    "
    @mouseenter="requestPreview"
    @focusin="requestPreview"
  >
    <!-- 当前登录：左侧 3px 品牌竖条做定位锚点，配合 .card-current 的 1px 品牌内沿。 -->
    <div
      v-if="isCurrent"
      class="absolute -left-px top-0 h-full w-[3px] bg-brand"
      aria-hidden="true"
    />

    <!-- 头部：勾选 + 头像 + 名称（+ 当前登录标记）+ 平台 / 套餐 -->
    <div class="flex items-start gap-1.5">
      <button
        type="button"
        class="mt-0.5 grid size-[14px] shrink-0 place-items-center rounded-badge border transition-colors"
        :class="
          selected
            ? 'border-brand bg-brand text-white'
            : 'border-line-strong bg-surface text-transparent hover:border-brand'
        "
        :aria-label="selected ? t('accounts.clearSelection') : t('accounts.selectAccount')"
        @click="emit('toggle', account)"
      >
        <Check :size="10" :stroke-width="3" />
      </button>

      <div
        class="relative grid size-6 shrink-0 place-items-center overflow-hidden rounded-full text-micro font-semibold text-white"
        :style="{ backgroundColor: avatarColor }"
      >
        <img
          v-if="account.avatarUrl && !avatarFailed"
          :src="account.avatarUrl"
          :alt="account.displayName"
          class="absolute inset-0 size-full object-cover"
          referrerpolicy="no-referrer"
          loading="lazy"
          @error="avatarFailed = true"
        />
        <template v-else>{{ initial }}</template>
      </div>

      <div class="min-w-0 flex-1">
        <div class="flex items-center gap-1">
          <span class="truncate text-body-sm font-semibold leading-tight text-ink">
            {{ account.displayName }}
          </span>
          <template v-if="isCurrent">
            <BadgeCheck
              :size="12"
              :stroke-width="2"
              class="shrink-0 text-brand"
              :aria-label="t('accounts.currentLogin')"
            />
            <span class="shrink-0 text-micro font-medium leading-none text-brand-dark">
              {{ t("accounts.currentLogin") }}
            </span>
          </template>
        </div>
        <div class="mt-[1px] flex items-center gap-1">
          <span
            class="shrink-0 rounded-full bg-line-soft px-1.5 py-[1px] text-micro font-medium leading-none text-ink-soft"
          >
            {{ platformLabel }}
          </span>
          <span
            v-if="subscriptionLabel"
            class="shrink-0 truncate rounded-full bg-brand-soft px-1.5 py-[1px] text-micro font-medium leading-none text-brand-dark"
            :title="subscriptionLabel"
          >
            {{ subscriptionLabel }}
          </span>
          <!-- 分组徽标：只在舒适视图显示，紧凑视图留给身份与主状态 -->
          <span
            v-if="account.groupName && showSecondary"
            class="shrink-0 truncate rounded-full bg-line-soft px-1.5 py-[1px] text-micro font-medium leading-none text-ink-soft"
            :title="account.groupName"
          >
            {{ account.groupName }}
          </span>
          <!-- 托管徽标：这个号归另一台机器，本机只有只读卡（2.19.0） -->
          <span
            v-if="hosted"
            class="shrink-0 rounded-full px-1.5 py-[1px] text-micro font-medium leading-none"
            :class="
              account.syncPending
                ? 'bg-warn-soft text-warn'
                : 'bg-brand-soft text-brand-dark'
            "
            :title="hostedHint"
          >
            {{ hostedBadge }}
          </span>
          <!-- 同号角标：平台换 uid 后同一个号会有多条记录，点一下就地合并 -->
          <button
            v-if="(duplicateCount ?? 0) > 1"
            type="button"
            class="shrink-0 rounded-full bg-warn-soft px-1.5 py-[1px] text-micro font-medium leading-none text-warn transition-colors hover:bg-warn/15"
            :title="t('accounts.duplicates.hint', { count: duplicateCount ?? 0 })"
            @click.stop="emit('mergeDuplicates', account)"
          >
            {{ t("accounts.duplicates.badge", { count: duplicateCount ?? 0 }) }}
          </button>
        </div>
      </div>
    </div>

    <!-- 备注 + 上次使用压成一行：两块信息都很轻，各占一行太浪费高度 -->
    <button
      type="button"
      class="group/note mt-1 flex min-w-0 items-center gap-1 self-start text-left text-micro leading-none text-muted transition-colors hover:text-ink"
      :title="t('accounts.editNote')"
      @click="emit('editNote', account)"
    >
      <Pencil
        :size="9.5"
        :stroke-width="2"
        class="shrink-0 opacity-0 transition-opacity group-hover/note:opacity-100"
      />
      <span
        class="truncate"
        :class="
          account.note
            ? ''
            : 'opacity-0 transition-opacity group-hover/note:opacity-100 group-focus-visible/note:opacity-100'
        "
        >{{ account.note || t("accounts.addNote") }}</span
      >
      <span
        v-if="account.lastUsedAt"
        class="flex shrink-0 items-center gap-0.5 text-muted/80"
        :title="t('accounts.lastUsed', { time: formatTime(account.lastUsedAt) })"
      >
        <Clock :size="9" :stroke-width="2" />{{ formatTime(account.lastUsedAt) }}
      </span>
    </button>

    <!-- 凭据：到期时间 + 可否自动续期；信封凭据没有过期时间，整行不显示 -->
    <div
      v-if="(credentialExpiryLabel || account.credentialRefreshable) && (showSecondary || credentialExpired)"
      class="mt-1 flex items-center gap-1 text-micro leading-none text-muted"
    >
      <Clock :size="9" :stroke-width="2" class="shrink-0" />
      <span :class="credentialExpired ? 'text-danger' : ''">
        {{ credentialExpiryLabel || t("accounts.credential.noExpiry") }}
      </span>
      <span v-if="account.credentialRefreshable" class="shrink-0 text-brand-dark">
        · {{ t("accounts.credential.auto") }}
      </span>
    </div>

    <!-- 巡检明细：仅异常时显示，交代「上次什么时候试过、上游说了什么」 -->
    <div
      v-if="credentialAudit && (showSecondary || needsRelogin)"
      class="mt-1 flex min-w-0 items-center gap-1 text-micro leading-none text-warn"
      :title="credentialAudit.tooltip"
    >
      <CircleAlert :size="9" :stroke-width="2" class="shrink-0" />
      <span class="truncate">{{ credentialAudit.text }}</span>
    </div>

    <!-- 跨机器导入的号：客户端侧续期必然失败，提前说清楚，别让用户白等 -->
    <div
      v-if="account.credentialDeviceForeign && showSecondary"
      class="mt-0.5 flex min-w-0 items-center gap-1 text-micro leading-none text-muted"
      :title="t('accounts.credential.deviceForeignHint')"
    >
      <Layers :size="9" :stroke-width="2" class="shrink-0" />
      <span class="truncate">{{ t("accounts.credential.deviceForeign") }}</span>
    </div>

    <!-- 积分：一行数字 + 一行细条。原先把「剩余积分」标签、余量/已用百分比各占一行，
         四行说的其实是同一件事，压掉两行不影响读数。 -->
    <div class="mt-1.5 rounded-control bg-line-soft/45 px-2 py-1" :title="creditTooltip">
      <div class="flex items-baseline gap-1">
        <Coins :size="10.5" :stroke-width="1.9" class="shrink-0 self-center text-muted" />
        <span
          class="text-title font-semibold leading-none tabular-nums transition-colors"
          :class="
            creditState === 'ok'
              ? 'text-ink'
              : creditState === 'error'
                ? 'text-warn'
                : 'text-muted'
          "
        >
          {{ creditText }}
        </span>
        <span v-if="creditState === 'ok'" class="text-micro leading-none text-muted">
          {{ t("accounts.credits") }}
        </span>
        <span v-if="creditState === 'ok' && totalText" class="text-micro leading-none text-muted">
          {{ t("accounts.totalShort", { total: totalText }) }}
        </span>
        <span v-if="expiryLabel" class="ml-auto shrink-0 text-micro leading-none" :class="expiryClasses">
          {{ expiryLabel }}
        </span>
        <CircleAlert
          v-else-if="creditState === 'unavailable' || creditState === 'error'"
          :size="13"
          :stroke-width="1.9"
          class="ml-auto shrink-0 self-center text-muted"
        />
      </div>

      <!-- 余量条：宽度随余量缓动，条上一道循环扫光；低于阈值自动泛红 -->
      <div v-if="creditRatio !== null" class="mt-1 flex items-center gap-1.5">
        <div
          class="credit-track h-1 flex-1 rounded-full bg-line"
          :class="{ 'credit-track--low': creditTone === 'low' }"
        >
          <div
            class="credit-fill h-full rounded-full"
            :class="`credit-fill--${creditTone}`"
            :style="{ width: `${Math.round(creditRatio * 100)}%` }"
          />
        </div>
        <span class="shrink-0 text-micro leading-none tabular-nums text-muted">
          {{ Math.round(creditRatio * 100) }}%
        </span>
      </div>
    </div>

    <!-- 今日活动：一行「活动 + 分段条 + 完成数」；点进活动页统一执行 -->
    <div v-if="activity" class="mt-1">
      <button
        type="button"
        class="-mx-1 flex w-[calc(100%+0.5rem)] items-center gap-1.5 rounded-control px-1 py-0.5 text-left text-micro leading-none transition-colors hover:bg-line-soft/70"
        :title="activityHint"
        :aria-label="activityHint"
        @click="emit('openActivity', props.account)"
      >
        <span class="flex shrink-0 items-center gap-1 text-muted">
          <Sparkles :size="10.5" :stroke-width="2" class="shrink-0" />
          {{ t("accounts.activity.title") }}
        </span>
        <!-- 每项活动一个小段：绿=已完成、浅绿=可自动、灰=需手动 -->
        <span class="relative flex h-1 flex-1 items-stretch gap-[2px]">
          <span
            v-for="(state, index) in activity.states"
            :key="index"
            class="min-w-[3px] flex-1 rounded-full transition-colors duration-500"
            :class="[
              state === 'done' ? 'bg-brand' : '',
              state === 'auto' ? 'bg-brand/30' : '',
              state === 'manual' || state === 'unknown' ? 'bg-line-strong' : '',
            ]"
          />
        </span>
        <span class="shrink-0 tabular-nums text-ink-soft">
          {{ activity.done }}/{{ activity.total }}
        </span>
      </button>
      <!-- 未完成 / 有手动项才占第二行：全绿时 1/1 已经说明问题，不再重复「今日已完成」 -->
      <div
        v-if="activity.automated || activity.manual"
        class="mt-0.5 flex items-center gap-2 text-micro leading-none text-muted"
      >
        <span v-if="activity.automated">
          {{ t("accounts.activity.todo", { count: activity.automated }) }}
        </span>
        <span v-if="activity.manual">{{ t("accounts.activity.manual", { count: activity.manual }) }}</span>
      </div>
    </div>

    <!-- 积分包 / 套餐明细（可展开） -->
    <div v-if="hasPackages && showSecondary" class="mt-0.5">
      <button
        type="button"
        class="flex w-full items-center justify-between rounded-control px-0.5 py-0 text-micro leading-relaxed text-muted transition-colors hover:text-ink-soft"
        @click="packagesOpen = !packagesOpen"
      >
        <span>{{ t("accounts.packages", { count: packageRows.length }) }}</span>
        <ChevronDown
          :size="12"
          :stroke-width="2"
          class="shrink-0 transition-transform"
          :class="packagesOpen ? 'rotate-180' : ''"
        />
      </button>

      <div v-if="packagesOpen" class="mt-1 space-y-1.5 px-1">
        <div
          v-for="row in packageRows"
          :key="row.name"
          class="text-caption"
        >
          <div class="flex items-center justify-between gap-2">
            <span class="min-w-0 truncate text-ink-soft" :title="row.name">
              {{ row.name }}
            </span>
            <span class="flex shrink-0 items-center gap-1.5 tabular-nums">
              <span class="font-medium text-ink-soft">{{ row.remaining }}</span>
              <span v-if="row.total" class="text-muted">/ {{ row.total }}</span>
            </span>
          </div>
          <div class="mt-1 flex items-center gap-2">
            <div class="h-1 flex-1 overflow-hidden rounded-full bg-line-soft">
              <div
                class="h-full rounded-full bg-brand/70"
                :style="{ width: `${Math.round((row.ratio ?? 0) * 100)}%` }"
              />
            </div>
            <span v-if="row.expires" class="shrink-0 text-micro text-muted">
              {{ row.expires }}
            </span>
          </div>
        </div>
      </div>
    </div>

    <!-- 风险徽标：点一下按同类筛号池；无风险时不占位 -->
    <div
      v-if="risks.length || stateInfo || loginInfo || stabilityInfo"
      class="mt-1 flex flex-wrap items-center gap-1"
    >
      <button
        v-for="risk in risks"
        :key="risk.key"
        type="button"
        class="rounded-full border px-1.5 py-[1px] text-micro font-medium leading-none transition-opacity hover:opacity-80"
        :class="risk.tone"
        @click="emit('filter', risk.key)"
      >
        {{ risk.label }}
      </button>
      <StatusPill v-if="stateInfo" :tone="stateInfo.tone">
        {{ t(stateInfo.textKey) }}
      </StatusPill>
      <StatusPill
        v-if="loginInfo"
        :tone="loginInfo.tone"
        :title="account.loginProbeDetail || undefined"
      >
        {{ t(loginInfo.textKey) }}
      </StatusPill>
      <button
        v-if="stabilityInfo"
        type="button"
        class="rounded-full border px-1.5 py-[1px] text-micro font-medium leading-none transition-opacity hover:opacity-80"
        :class="stabilityInfo.tone"
        :title="stabilityInfo.title"
        @click="emit('stability', account)"
      >
        {{ stabilityInfo.label }}
      </button>
    </div>

    <!-- 会话同步：只在有镜像 / 有待应用 / 有冲突时占一行，平时不干扰 -->
    <div
      v-if="syncLabel && (showSecondary || Boolean(sync?.conflicts))"
      class="mt-1 flex items-center gap-1 truncate text-micro leading-none text-muted"
      :title="syncTooltip"
    >
      <Layers :size="9.5" :stroke-width="2" class="shrink-0" />
      <span class="truncate" :class="sync?.conflicts ? 'text-warn' : ''">{{ syncLabel }}</span>
    </div>

    <!-- 切换预检：悬停卡片时按需拉取，直接显示会迁移多少 -->
    <div
      v-if="previewText && showSecondary"
      class="mt-1 flex items-center gap-1 truncate text-micro leading-none text-muted"
      :title="previewText"
    >
      <Loader2 v-if="preview === 'loading'" :size="10" class="shrink-0 animate-spin" />
      <span class="truncate">{{ previewText }}</span>
    </div>

    <!-- 需重登：就地修复，不要求用户先去找号池顶部的横幅 -->
    <div v-if="needsRelogin" class="mt-1 flex items-center gap-1">
      <button
        type="button"
        class="inline-flex flex-1 items-center justify-center gap-1 rounded-control border border-danger/40 bg-surface px-2 py-[3px] text-caption text-danger-dark transition-colors hover:border-danger disabled:opacity-50"
        :disabled="busy"
        :title="t('accounts.credential.reloginNow')"
        @click="emit('relogin', account)"
      >
        <QrCode :size="11" :stroke-width="2" />
        {{ t("accounts.credential.reloginNow") }}
      </button>
      <button
        v-if="clientImportable !== false"
        type="button"
        class="inline-flex flex-1 items-center justify-center gap-1 rounded-control border border-line bg-surface px-2 py-[3px] text-caption text-ink-soft transition-colors hover:border-line-strong hover:text-ink disabled:opacity-50"
        :disabled="busy"
        :title="t('accounts.credential.reimportHint')"
        @click="emit('reimport', account)"
      >
        <Download :size="11" :stroke-width="2" />
        {{ t("accounts.credential.reimport") }}
      </button>
    </div>

    <!-- 底部操作 -->
    <div class="mt-auto flex items-center gap-1 border-t border-line-soft pt-1">
      <button
        type="button"
        class="inline-flex flex-1 items-center justify-center gap-1 rounded-control px-2 py-[3px] text-caption transition-colors disabled:opacity-50"
        :class="
          switchBlockedReason || hosted
            ? 'cursor-not-allowed border border-line text-muted'
            : 'border border-brand/30 bg-brand-soft/50 text-brand-dark hover:bg-brand-soft hover:text-brand'
        "
        :disabled="busy || Boolean(switchBlockedReason) || hosted"
        :title="hosted ? t('accounts.sync.readonly') : (switchBlockedReason ?? t('accounts.switchTo'))"
        @click="emit('switch', account)"
      >
        <Repeat2 :size="11" :stroke-width="2" /> {{ t("accounts.switch") }}
      </button>
      <button
        v-if="account.credentialRefreshable"
        type="button"
        class="grid size-[22px] shrink-0 place-items-center rounded-badge text-muted transition-colors hover:bg-brand-soft hover:text-brand-dark disabled:opacity-50"
        :disabled="busy || hosted"
        :title="hosted ? t('accounts.sync.refreshBlocked') : t('accounts.credential.refreshNow')"
        @click="emit('refreshCredential', account)"
      >
        <RefreshCw :size="12" :stroke-width="1.9" />
      </button>
      <button
        ref="menuAnchor"
        type="button"
        class="grid size-[22px] shrink-0 place-items-center rounded-badge transition-colors disabled:opacity-50"
        :class="menuOpen ? 'bg-line-soft text-ink' : 'text-muted hover:bg-line-soft hover:text-ink'"
        :disabled="busy"
        :aria-expanded="menuOpen"
        aria-haspopup="menu"
        :title="t('accounts.moreActions')"
        @click="toggleMenu"
      >
        <MoreHorizontal :size="13" :stroke-width="1.9" />
      </button>
    </div>

    <Teleport to="body">
      <div
        v-if="menuOpen"
        ref="menuPanel"
        class="fixed z-[900] w-36 rounded-control border border-line bg-surface p-1 shadow-float"
        :style="menuStyle"
        role="menu"
      >
        <button
          type="button"
          class="flex w-full items-center gap-2 rounded-control px-2 py-1.5 text-body-sm text-ink-soft transition-colors hover:bg-line-soft hover:text-ink"
          role="menuitem"
          @click="pickMenu('diagnose')"
        >
          <Stethoscope :size="12" :stroke-width="1.9" />
          {{ t("accounts.credential.diagnose") }}
        </button>
        <button
          type="button"
          class="flex w-full items-center gap-2 rounded-control px-2 py-1.5 text-body-sm text-ink-soft transition-colors hover:bg-line-soft hover:text-ink"
          role="menuitem"
          @click="pickMenu('history')"
        >
          <History :size="12" :stroke-width="1.9" />
          {{ t("accounts.credential.history") }}
        </button>
        <button
          v-if="account.credentialAutoPaused"
          type="button"
          class="flex w-full items-center gap-2 rounded-control px-2 py-1.5 text-body-sm text-ink-soft transition-colors hover:bg-line-soft hover:text-ink"
          role="menuitem"
          @click="pickMenu('resume')"
        >
          <ShieldCheck :size="12" :stroke-width="1.9" />
          {{ t("accounts.credential.resume") }}
        </button>
        <!-- 移交给另一台机器：只在归本机的号上出现，放在删除之前（不可逆的在最后）。 -->
        <button
          v-if="!hosted"
          type="button"
          class="flex w-full items-center gap-2 rounded-control px-2 py-1.5 text-body-sm text-ink-soft transition-colors hover:bg-line-soft hover:text-ink"
          role="menuitem"
          @click="pickMenu('handoff')"
        >
          <MonitorSmartphone :size="12" :stroke-width="1.9" />
          {{ t("accounts.sync.handoff") }}
        </button>
        <div class="my-1 h-px bg-line-soft" aria-hidden="true" />
        <button
          type="button"
          class="flex w-full items-center gap-2 rounded-control px-2 py-1.5 text-body-sm transition-colors disabled:cursor-not-allowed disabled:opacity-50"
          :class="
            hosted
              ? 'text-muted'
              : 'text-danger hover:bg-danger-soft'
          "
          role="menuitem"
          :disabled="hosted"
          :title="hosted ? t('accounts.sync.deleteBlocked') : undefined"
          @click="pickMenu('remove')"
        >
          <Trash2 :size="12" :stroke-width="1.9" />
          {{ t("common.delete") }}
        </button>
      </div>
    </Teleport>
  </article>
</template>
