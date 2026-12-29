<script setup lang="ts">
import { computed, onMounted, ref, watch } from "vue";
import { useRoute, useRouter } from "vue-router";
import {
  AlertTriangle,
  Check,
  CheckCircle2,
  ChevronDown,
  Clock3,
  Coins,
  History,
  Loader2,
  Network,
  RefreshCw,
  ShieldCheck,
  X,
  Zap,
} from "lucide-vue-next";
import PageHeader from "../components/PageHeader.vue";
import Skeleton from "../components/Skeleton.vue";
import StatusPill from "../components/StatusPill.vue";
import AccountTimelineDialog from "../components/AccountTimelineDialog.vue";
import {
  api,
  formatClock,
  formatTime,
  type CompatItem,
  type CompatOverview,
  type HealthAction,
  type HealthActionLog,
  type HealthAutoAction,
  type HealthEvent,
  type HealthEventState,
  type HealthSeverity,
  type HealthSnapshot,
  type OpsSummary,
  type PoolHealth,
} from "../api";
import { healthAutoStats, healthUnhandled, loadActivityActionable, refreshPool } from "../stores/app";
import { t, type MessageKey } from "../lib/i18n";

/**
 * 健康中心：把 1.7 铺开的四类信号（上游结构 / 登录 / 供给 / 活动）与计划任务失败
 * 收成一条事件流。
 *
 * 页面只做两件事：把「哪件事需要处理」按严重度摊开；把「怎么处理」交给服务端
 * 登记的动作白名单 —— 前端不拼接口，也不自己判断该续期还是该重登。
 */
const router = useRouter();
const route = useRoute();

const snapshot = ref<HealthSnapshot | null>(null);
const filter = ref<"active" | "resolved" | "all">("active");
const kindFilter = ref("all");
const accountFilter = ref("");
const groupFilter = ref("");
const autoOnly = ref(false);
const retryOnly = ref(false);
const loading = ref(true);
const error = ref("");
const busy = ref<string | null>(null);
const selected = ref<Set<string>>(new Set());
const auditOpen = ref<string | null>(null);
const audits = ref<Record<string, HealthActionLog[]>>({});
const flash = ref<{ text: string; tone: "ok" | "bad" } | null>(null);

/** 系统基线：号池供给与上游结构。数据只读，读不到就整块不显示。 */
const poolHealth = ref<PoolHealth | null>(null);
const compat = ref<CompatOverview | null>(null);
const compatBusy = ref(false);

/**
 * 运维总览：顶部「系统状态」整条只读这一个接口。
 * 接口整体失败就整条不渲染（不写 0）；单个子块失败由后端标进 unavailable，
 * 那一格写「暂不可查」，其余照常显示。
 */
const ops = ref<OpsSummary | null>(null);

async function loadOps(): Promise<void> {
  try {
    ops.value = await api.opsSummary();
  } catch {
    ops.value = null;
  }
}

const opsUnavailable = computed(() => new Set(ops.value?.unavailable ?? []));

function bytesText(value: number | null | undefined): string {
  if (value === null || value === undefined) return t("health.ops.unknown");
  if (value < 1024) return `${value} B`;
  if (value < 1024 * 1024) return `${Math.round(value / 1024)} KB`;
  return `${(value / 1024 / 1024).toFixed(1)} MB`;
}

function percentText(value: number | null | undefined): string {
  if (value === null || value === undefined) return t("health.ops.unknown");
  return `${Math.round(value * 100)}%`;
}

/** 系统状态的六格：一格一句主结论 + 一句补充，缺数据的那格写「暂不可查」。 */
interface OpsTile {
  key: string;
  labelKey: MessageKey;
  value: string;
  hint: string;
  warn: boolean;
}

const opsTiles = computed<OpsTile[]>(() => {
  const data = ops.value;
  if (!data) return [];
  const unknown = t("health.ops.unknown");
  const tiles: OpsTile[] = [];

  const schedules = data.schedules;
  tiles.push({
    key: "schedules",
    labelKey: "health.ops.schedule",
    value: schedules
      ? t("health.ops.scheduleEnabled", { enabled: schedules.enabled, total: schedules.total })
      : unknown,
    hint: schedules
      ? schedules.next
        ? t("health.ops.scheduleNext", { at: formatTime(schedules.next.nextRunAt) })
        : t("health.ops.scheduleNone")
      : "",
    warn: false,
  });

  const credentials = data.credentials;
  tiles.push({
    key: "credentials",
    labelKey: "health.ops.credentials",
    value: credentials
      ? t("health.ops.credentialBuckets", {
          in24h: credentials.in24h,
          in72h: credentials.in72h,
          in7d: credentials.in7d,
        })
      : unknown,
    hint: credentials ? t("health.ops.credentialExpired", { expired: credentials.expired }) : "",
    warn: (credentials?.expired ?? 0) > 0,
  });

  const pool = data.pool;
  tiles.push({
    key: "pool",
    labelKey: "health.ops.pool",
    value: pool
      ? t("health.ops.poolHealthy", { healthy: pool.healthy ?? 0, accounts: pool.accounts ?? 0 })
      : unknown,
    hint: pool ? t("health.ops.poolIsolated", { isolated: pool.isolated }) : "",
    warn: (pool?.alerts?.length ?? 0) > 0,
  });

  const activities = data.activities;
  tiles.push({
    key: "activities",
    labelKey: "health.ops.activities",
    value: activities
      ? t("health.ops.activitiesDone", { ok: activities.ok, failed: activities.failed })
      : unknown,
    hint: activities ? t("health.ops.activitiesSkipped", { skipped: activities.skipped }) : "",
    warn: (activities?.failed ?? 0) > 0,
  });

  const gateway = data.gateway;
  tiles.push({
    key: "gateway",
    labelKey: "health.ops.gateway",
    value: gateway ? t("health.ops.gatewayRate", { rate: percentText(gateway.successRate) }) : unknown,
    hint: gateway
      ? t("health.ops.gatewayRequests", { requests: gateway.requests, errors: gateway.errors })
      : "",
    warn: (gateway?.errors ?? 0) > 0,
  });

  const storage = data.storage;
  tiles.push({
    key: "storage",
    labelKey: "health.ops.storage",
    value: storage ? bytesText(storage.dbBytes) : unknown,
    hint: storage ? t("health.ops.storageLogs", { errors: storage.logErrors ?? 0 }) : "",
    warn: (storage?.logErrors ?? 0) > 0,
  });

  return tiles;
});

/** 自动处置明细：摘要只给次数，这里回答「具体做了什么、哪条失败」。 */
const autoActions = ref<HealthAutoAction[]>([]);
const autoOpen = ref(false);
const autoBusy = ref(false);

/**
 * 立即执行一轮自动处置：只走后端白名单（续期 / 补跑），不切号、不删资料。
 * `force=true` 让用户在自动开关关着时也能手动触发一次，仍受 3/20 安全上限约束。
 */
async function runAutoDispose(): Promise<void> {
  if (autoBusy.value) return;
  autoBusy.value = true;
  flash.value = null;
  try {
    const result = await api.healthAutoDispose(true);
    flash.value = {
      text: result.message || t("health.auto.runDone"),
      tone: result.enabled && !result.busy ? "ok" : "bad",
    };
    await Promise.all([refresh(), refreshPool()]);
  } catch (exc) {
    flash.value = { text: t("health.actionError", { error: (exc as Error).message }), tone: "bad" };
  } finally {
    autoBusy.value = false;
  }
}

async function loadAutoActions(): Promise<void> {
  try {
    autoActions.value = (await api.healthAutoActions(8)).items;
  } catch {
    // 明细是辅助信息：读不到就只保留摘要，不阻断事件流。
    autoActions.value = [];
  }
}

const COMPAT_LABEL: Record<CompatItem["state"], MessageKey> = {
  compatible: "overview.compat.compatible",
  changed: "overview.compat.changed",
  missing: "overview.compat.missing",
  unknown: "overview.compat.unknown",
  not_probed: "overview.compat.notProbed",
};

const COMPAT_TONE: Record<CompatItem["state"], "brand" | "warn" | "danger" | "neutral"> = {
  compatible: "brand",
  changed: "warn",
  missing: "danger",
  unknown: "neutral",
  not_probed: "neutral",
};

function supplyDaysText(value: number | null): string {
  return value === null ? t("overview.supply.noData") : t("overview.supply.days", { days: value });
}

function supplyRateText(value: number | null): string {
  return value === null
    ? t("overview.supply.noData")
    : t("overview.supply.rate", { percent: Math.round(value * 100) });
}

async function loadBaseline(): Promise<void> {
  const [supply, compatResult] = await Promise.allSettled([
    api.poolHealth(),
    api.compat(),
  ]);
  if (supply.status === "fulfilled") poolHealth.value = supply.value;
  if (compatResult.status === "fulfilled") compat.value = compatResult.value;
}

/**
 * 事件列表、基线、活动角标一起刷新：
 * 处置完一个号（续期 / 重新登录）后，上面的「供给」数字要跟着变，
 * 侧栏的活动角标也可能因「重跑失败活动」而变化，不能各刷各的。
 */
async function refresh(): Promise<void> {
  await Promise.allSettled([
    load(),
    loadBaseline(),
    loadOps(),
    loadActivityActionable(),
    // 明细只在展开时拉：收起状态下用摘要里的次数就够了，不额外请求。
    autoOpen.value ? loadAutoActions() : Promise.resolve(),
  ]);
}

function toggleAuto(): void {
  autoOpen.value = !autoOpen.value;
  if (autoOpen.value) void loadAutoActions();
}

async function probeUpstream(): Promise<void> {
  if (compatBusy.value) return;
  compatBusy.value = true;
  try {
    compat.value = await api.probeCompat();
  } catch {
    // 探测失败保留旧结果：基线不是关键路径。
  } finally {
    compatBusy.value = false;
  }
}

const KIND_LABEL: Record<string, MessageKey> = {
  compat_changed: "health.kind.compat_changed",
  login_invalid: "health.kind.login_invalid",
  login_blocked: "health.kind.login_blocked",
  login_expiring: "health.kind.login_expiring",
  credential_expired: "health.kind.credential_expired",
  credential_expiring: "health.kind.credential_expiring",
  credential_stalled: "health.kind.credential_stalled",
  credential_relogin: "health.kind.credential_relogin",
  pool_supply: "health.kind.pool_supply",
  activity_failed: "health.kind.activity_failed",
  schedule_failed: "health.kind.schedule_failed",
};

const KIND_OPTIONS = Object.keys(KIND_LABEL);

/**
 * 深链分组：概览 / 号池只负责「指路」，不再就地提供第二套处置按钮。
 * 地址形如 `/health?group=credential` 或 `/health?account=<id>`。
 */
const GROUP_KINDS: Record<string, string[]> = {
  credential: [
    "login_invalid",
    "login_blocked",
    "login_expiring",
    "credential_expired",
    "credential_expiring",
    "credential_stalled",
    "credential_relogin",
  ],
  activity: ["activity_failed"],
  supply: ["pool_supply"],
  compat: ["compat_changed"],
  schedule: ["schedule_failed"],
};

const GROUP_LABEL: Record<string, MessageKey> = {
  credential: "health.filter.group.credential",
  activity: "health.filter.group.activity",
  supply: "health.filter.group.supply",
  compat: "health.filter.group.compat",
  schedule: "health.filter.group.schedule",
};

function applyRouteFilters(): void {
  const group = typeof route.query.group === "string" ? route.query.group : "";
  groupFilter.value = GROUP_KINDS[group] ? group : "";
  const kind = typeof route.query.kind === "string" ? route.query.kind : "";
  kindFilter.value = KIND_OPTIONS.includes(kind) ? kind : "all";
  accountFilter.value = typeof route.query.account === "string" ? route.query.account : "";
}

applyRouteFilters();
watch(() => [route.query.group, route.query.kind, route.query.account], applyRouteFilters);

/** 用户改筛选时同步回地址栏：刷新、收藏、分享都能带回同一个视图。 */
watch([kindFilter, accountFilter, groupFilter], () => {
  const query = { ...route.query };
  if (groupFilter.value) query.group = groupFilter.value;
  else delete query.group;
  if (kindFilter.value !== "all") query.kind = kindFilter.value;
  else delete query.kind;
  if (accountFilter.value) query.account = accountFilter.value;
  else delete query.account;
  if (
    query.group === route.query.group &&
    query.kind === route.query.kind &&
    query.account === route.query.account
  ) {
    return;
  }
  void router.replace({ path: route.path, query });
});

const SEVERITY_TONE: Record<HealthSeverity, "danger" | "warn" | "info"> = {
  high: "danger",
  warn: "warn",
  info: "info",
};

const STATE_TONE: Record<HealthEventState, "brand" | "warn" | "neutral"> = {
  open: "brand",
  acked: "neutral",
  snoozed: "warn",
  resolved: "neutral",
};

const FILTERS: Array<{ key: "active" | "resolved" | "all"; labelKey: MessageKey }> = [
  { key: "active", labelKey: "health.filter.active" },
  { key: "resolved", labelKey: "health.filter.resolved" },
  { key: "all", labelKey: "health.filter.all" },
];

const SNOOZE_OPTIONS: Array<{ hours: number; labelKey: MessageKey }> = [
  { hours: 1, labelKey: "health.snooze.1h" },
  { hours: 24, labelKey: "health.snooze.24h" },
  { hours: 72, labelKey: "health.snooze.72h" },
];

const summary = computed(() => snapshot.value?.summary ?? null);
const items = computed(() => snapshot.value?.items ?? []);
/** 事件登记了续期 / 补跑动作，就属于「系统可自动处理」。 */
function autoActionable(event: HealthEvent): boolean {
  return event.actions.some(
    (action) => action.kind === "credential_refresh" || action.kind === "activity_rerun",
  );
}
const autoCount = computed(() => items.value.filter(autoActionable).length);
/** 自动补跑过但还没解决的事件：这些才是「系统自己没搞定、需要人接手」的。 */
const retryCount = computed(() => items.value.filter((item) => item.autoAttempts > 0).length);

/** 账号筛选只列当前事件流里出现过的号；名字优先取证据里的 accountName。 */
const accountOptions = computed(() => {
  const names = new Map<string, string>();
  for (const item of items.value) {
    if (!item.accountId) continue;
    const raw = item.evidence.accountName;
    names.set(item.accountId, typeof raw === "string" && raw ? raw : item.title);
  }
  return [...names.entries()]
    .map(([id, label]) => ({ id, label }))
    .sort((a, b) => a.label.localeCompare(b.label));
});

const filtering = computed(
  () =>
    kindFilter.value !== "all" ||
    Boolean(accountFilter.value) ||
    Boolean(groupFilter.value) ||
    autoOnly.value ||
    retryOnly.value,
);

function clearFilters(): void {
  kindFilter.value = "all";
  accountFilter.value = "";
  groupFilter.value = "";
  autoOnly.value = false;
  retryOnly.value = false;
}

/** 账号时间线弹层：从事件直接看这个号的巡检 / 切号 / 活动 / 历史事件。 */
const timelineTarget = ref<{ open: boolean; accountId: string; name: string }>({
  open: false,
  accountId: "",
  name: "",
});

function openTimeline(event: HealthEvent): void {
  if (!event.accountId) return;
  const raw = event.evidence.accountName;
  timelineTarget.value = {
    open: true,
    accountId: event.accountId,
    name: typeof raw === "string" && raw ? raw : event.title,
  };
}

const visible = computed(() =>
  items.value.filter(
    (item) =>
      (kindFilter.value === "all" || item.kind === kindFilter.value) &&
      (!groupFilter.value || GROUP_KINDS[groupFilter.value]?.includes(item.kind)) &&
      (!accountFilter.value || item.accountId === accountFilter.value) &&
      (!autoOnly.value || autoActionable(item)) &&
      (!retryOnly.value || item.autoAttempts > 0),
  ),
);
const selectable = computed(() => visible.value.filter((item) => item.state !== "resolved"));
const allSelected = computed(
  () =>
    selectable.value.length > 0 &&
    selectable.value.every((item) => selected.value.has(item.id)),
);
const anySelected = computed(() => selected.value.size > 0);

function kindLabel(kind: string): string {
  const key = KIND_LABEL[kind];
  return key ? t(key) : kind;
}

function stateLabel(state: HealthEventState): string {
  return t(`health.state.${state}` as MessageKey);
}

function severityLabel(severity: HealthSeverity): string {
  return t(`health.severity.${severity}` as MessageKey);
}

async function load(): Promise<void> {
  loading.value = true;
  error.value = "";
  try {
    const data = await api.healthEvents(filter.value);
    snapshot.value = data;
    healthUnhandled.value = data.summary.unhandled;
    // 同一份响应里的自动处置统计一起回写：健康页直接展示，侧栏与其它页面不用再请求一次。
    healthAutoStats.value = data.summary.auto ?? null;
    selected.value = new Set();
  } catch (exc) {
    error.value = (exc as Error).message;
  } finally {
    loading.value = false;
  }
}

function toggleSelect(event: HealthEvent): void {
  const next = new Set(selected.value);
  if (next.has(event.id)) next.delete(event.id);
  else next.add(event.id);
  selected.value = next;
}

function toggleSelectAll(): void {
  if (allSelected.value) {
    selected.value = new Set();
    return;
  }
  selected.value = new Set(selectable.value.map((item) => item.id));
}

async function runAction(event: HealthEvent, action: HealthAction): Promise<void> {
  if (action.kind === "navigate") {
    if (action.to) void router.push(action.to);
    return;
  }
  busy.value = event.id;
  flash.value = null;
  try {
    const result = await api.actHealthEvent(event.id, action.id);
    flash.value = { text: t("health.done", { message: result.message }), tone: "ok" };
    // 处置会改账号凭据 / 活动完成度：号池与侧栏角标一起重拉，
    // 避免健康中心已修好、切回号池还挂着旧结论。
    await Promise.all([refresh(), refreshPool()]);
    if (auditOpen.value === event.id) await loadAudit(event.id);
  } catch (exc) {
    flash.value = { text: t("health.actionError", { error: (exc as Error).message }), tone: "bad" };
  } finally {
    busy.value = null;
  }
}

async function ack(event: HealthEvent): Promise<void> {
  busy.value = event.id;
  try {
    await api.ackHealthEvent(event.id);
    await refresh();
  } catch (exc) {
    flash.value = { text: t("health.actionError", { error: (exc as Error).message }), tone: "bad" };
  } finally {
    busy.value = null;
  }
}

async function snooze(event: HealthEvent, hours: number): Promise<void> {
  busy.value = event.id;
  try {
    await api.snoozeHealthEvent(event.id, hours);
    await refresh();
  } catch (exc) {
    flash.value = { text: t("health.actionError", { error: (exc as Error).message }), tone: "bad" };
  } finally {
    busy.value = null;
  }
}

async function bulk(op: "ack" | "snooze", hours = 24): Promise<void> {
  const ids = [...selected.value];
  if (!ids.length) return;
  busy.value = "bulk";
  try {
    const result = await api.bulkHealthEvents(ids, op, hours);
    flash.value = {
      text: t("health.bulkDone", { done: result.done, skipped: result.skipped }),
      tone: "ok",
    };
    await refresh();
  } catch (exc) {
    flash.value = { text: t("health.actionError", { error: (exc as Error).message }), tone: "bad" };
  } finally {
    busy.value = null;
  }
}

/**
 * 批量处置：对每条选中事件执行它登记的第一个「服务端动作」。
 *
 * 动作白名单仍由服务端把关（前端不拼接口）：跳转类动作跳过 —— 批量点开会把
 * 用户甩到某个页面；没有服务端动作的事件计为「跳过」。逐条失败只记录、不中断
 * 其余条目，并且保留每条的结果 —— 只给「失败 2 条」等于让用户自己再找一遍。
 */
interface BulkOutcome {
  id: string;
  title: string;
  account: string;
  ok: boolean;
  message: string;
}

const bulkOutcomes = ref<BulkOutcome[]>([]);
const bulkOpen = ref(false);

/** 并发上限：3 条同时处置，既不把上游打成一串，也不至于一条条排到最后。 */
const BULK_CONCURRENCY = 3;

/** 限并发的顺序执行器：返回顺序与 tasks 一致，单条抛错由任务自己吞掉。 */
async function runWithLimit(tasks: Array<() => Promise<void>>, limit: number): Promise<void> {
  let cursor = 0;
  const workers = Array.from({ length: Math.min(limit, tasks.length) }, async () => {
    while (cursor < tasks.length) {
      const index = cursor;
      cursor += 1;
      await tasks[index]();
    }
  });
  await Promise.all(workers);
}

function eventAccountName(event: HealthEvent): string {
  const raw = event.evidence.accountName;
  return typeof raw === "string" && raw ? raw : "";
}

/**
 * @param scope `selected` = 只处置勾选的；`all` = 处置当前所有可自动项
 *              （不看勾选，给「一键处理完」用）。
 */
async function bulkAct(scope: "selected" | "all" = "selected"): Promise<void> {
  const ids =
    scope === "selected" ? [...selected.value] : selectable.value.map((item) => item.id);
  if (!ids.length) return;
  const wanted = new Set(ids);
  const events = (snapshot.value?.items ?? []).filter((item) => wanted.has(item.id));
  const targets: Array<{ event: HealthEvent; action: HealthAction }> = [];
  for (const event of events) {
    const action = event.actions.find((item) => item.kind !== "navigate");
    if (action) targets.push({ event, action });
  }
  const skipped = events.length - targets.length;
  if (!targets.length) {
    flash.value = { text: t("health.bulkActNone"), tone: "bad" };
    return;
  }
  busy.value = "bulk";
  bulkOpen.value = false;
  bulkOutcomes.value = [];
  const outcomes: BulkOutcome[] = [];
  try {
    await runWithLimit(
      targets.map(({ event, action }) => async () => {
        const base = {
          id: event.id,
          title: event.title,
          account: eventAccountName(event),
        };
        try {
          const result = await api.actHealthEvent(event.id, action.id);
          outcomes.push({ ...base, ok: true, message: result.message });
        } catch (exc) {
          outcomes.push({ ...base, ok: false, message: (exc as Error).message });
        }
      }),
      BULK_CONCURRENCY,
    );
    const done = outcomes.filter((item) => item.ok).length;
    const failed = outcomes.length - done;
    // 按失败优先排序：展开时先看到需要人接手的那几条。
    bulkOutcomes.value = [...outcomes].sort((a, b) => Number(a.ok) - Number(b.ok));
    flash.value = {
      text: t("health.bulkActDone", { done, failed, skipped }),
      tone: failed ? "bad" : "ok",
    };
    if (!failed) bulkOpen.value = false;
    await Promise.all([refresh(), refreshPool()]);
  } finally {
    busy.value = null;
  }
}

async function toggleAudit(event: HealthEvent): Promise<void> {  if (auditOpen.value === event.id) {
    auditOpen.value = null;
    return;
  }
  auditOpen.value = event.id;
  if (!audits.value[event.id]) await loadAudit(event.id);
}

async function loadAudit(eventId: string): Promise<void> {
  try {
    const data = await api.healthEventActions(eventId);
    audits.value = { ...audits.value, [eventId]: data.items };
  } catch {
    audits.value = { ...audits.value, [eventId]: [] };
  }
}

/** 只展示认识的依据字段；未知字段不硬编，避免后端加字段时前端出现空白行。 */
const EVIDENCE_FIELDS: Array<{ key: string; labelKey: MessageKey }> = [
  { key: "accountName", labelKey: "health.evidence.account" },
  { key: "expiresAt", labelKey: "health.evidence.expiresAt" },
  { key: "failures", labelKey: "health.evidence.failures" },
  { key: "fingerprint", labelKey: "health.evidence.fingerprint" },
  { key: "clientVersion", labelKey: "health.evidence.version" },
  { key: "taskKey", labelKey: "health.evidence.task" },
  { key: "title", labelKey: "health.evidence.activity" },
  { key: "at", labelKey: "health.evidence.at" },
  { key: "healthyAccounts", labelKey: "health.evidence.healthy" },
  { key: "creditsDays", labelKey: "health.evidence.creditsDays" },
  { key: "reason", labelKey: "health.evidence.failureReason" },
  { key: "nextStep", labelKey: "health.evidence.nextStep" },
];

/** 失败分类码 → 人话：证据里存的是码，展示时不能直接把 credential 甩给用户。 */
const FAILURE_REASON_TEXT: Record<string, MessageKey> = {
  credential: "activity.failureReason.credential",
  network: "activity.failureReason.network",
  upstream: "activity.failureReason.upstream",
  business: "activity.failureReason.business",
  unknown: "activity.failureReason.unknown",
};

function evidenceRows(event: HealthEvent): Array<{ label: string; value: string }> {
  const rows: Array<{ label: string; value: string }> = [];
  for (const field of EVIDENCE_FIELDS) {
    const raw = event.evidence[field.key];
    if (raw === null || raw === undefined || raw === "") continue;
    let value = String(raw);
    if (field.key === "expiresAt") value = formatTime(value);
    if (field.key === "at") value = formatTime(value);
    if (field.key === "reason") {
      const key = FAILURE_REASON_TEXT[value];
      value = key ? t(key) : value;
    }
    rows.push({ label: t(field.labelKey), value });
  }
  return rows;
}

function isAuto(log: HealthActionLog): boolean {
  return log.action.startsWith("auto:");
}

onMounted(() => {
  void refresh();
});
</script>

<template>
  <div class="space-y-5">
    <PageHeader :title="t('health.title')" :subtitle="t('health.subtitle')">
      <template #actions>
        <button
          type="button"
          class="inline-flex items-center gap-2 rounded-control border border-line bg-surface px-3.5 py-2 text-body-sm font-medium text-ink-soft transition-colors hover:border-line-strong hover:text-ink"
          :disabled="loading"
          @click="refresh"
        >
          <RefreshCw :size="15" :stroke-width="1.9" :class="loading ? 'animate-spin' : ''" />
          {{ t("health.refresh") }}
        </button>
      </template>
    </PageHeader>

    <p
      v-if="flash"
      class="flex items-center gap-2 rounded-control border px-3.5 py-2.5 text-body-sm"
      :class="
        flash.tone === 'ok'
          ? 'border-brand/20 bg-brand-soft text-brand-dark'
          : 'border-danger/20 bg-danger-soft text-danger'
      "
    >
      <CheckCircle2 v-if="flash.tone === 'ok'" :size="15" :stroke-width="2" />
      <AlertTriangle v-else :size="15" :stroke-width="2" />
      <span class="min-w-0 flex-1">{{ flash.text }}</span>
      <button
        v-if="bulkOutcomes.length"
        type="button"
        class="shrink-0 rounded-control px-1.5 py-0.5 text-caption underline-offset-2 hover:underline"
        :aria-expanded="bulkOpen"
        @click="bulkOpen = !bulkOpen"
      >
        {{ bulkOpen ? t("health.bulkActHide") : t("health.bulkActShow", { count: bulkOutcomes.length }) }}
      </button>
    </p>

    <!-- 批量处置逐条结果：失败的那几条先列出来，并写清服务端返回的原因。 -->
    <ul
      v-if="bulkOutcomes.length && bulkOpen"
      class="divide-y divide-line-soft overflow-hidden rounded-control border border-line bg-surface text-body-sm"
    >
      <li v-for="item in bulkOutcomes" :key="item.id" class="flex items-start gap-2 px-3.5 py-2">
        <CheckCircle2 v-if="item.ok" :size="14" :stroke-width="2" class="mt-0.5 shrink-0 text-brand" />
        <X v-else :size="14" :stroke-width="2.2" class="mt-0.5 shrink-0 text-danger" />
        <div class="min-w-0 flex-1">
          <div class="flex flex-wrap items-baseline gap-x-2">
            <span class="font-medium text-ink">{{ item.title }}</span>
            <span v-if="item.account" class="text-caption text-muted">{{ item.account }}</span>
          </div>
          <p class="mt-0.5 break-words text-caption" :class="item.ok ? 'text-muted' : 'text-danger'">
            {{ item.message || t("health.bulkActNoMessage") }}
          </p>
        </div>
      </li>
    </ul>

    <!-- 四格摘要：数字只来自后端同一份聚合，不在前端再算一遍。 -->
    <div v-if="summary" class="grid grid-cols-2 gap-3 lg:grid-cols-4">
      <div class="rounded-card border border-line bg-surface px-4 py-3 shadow-card">
        <div class="flex items-center gap-1.5 text-caption text-muted">
          <Clock3 :size="13" :stroke-width="1.9" />
          {{ t("health.summary.unhandled") }}
        </div>
        <div class="mt-1.5 text-title font-semibold tabular-nums text-ink">
          {{ summary.unhandled }}
        </div>
      </div>
      <div class="rounded-card border border-line bg-surface px-4 py-3 shadow-card">
        <div class="flex items-center gap-1.5 text-caption text-muted">
          <AlertTriangle :size="13" :stroke-width="1.9" class="text-danger" />
          {{ t("health.summary.high") }}
        </div>
        <div class="mt-1.5 text-title font-semibold tabular-nums text-danger">
          {{ summary.high }}
        </div>
      </div>
      <div class="rounded-card border border-line bg-surface px-4 py-3 shadow-card">
        <div class="flex items-center gap-1.5 text-caption text-muted">
          <ShieldCheck :size="13" :stroke-width="1.9" class="text-warn" />
          {{ t("health.summary.warn") }}
        </div>
        <div class="mt-1.5 text-title font-semibold tabular-nums text-warn">
          {{ summary.warn }}
        </div>
      </div>
      <div class="rounded-card border border-line bg-surface px-4 py-3 shadow-card">
        <div class="flex items-center gap-1.5 text-caption text-muted">
          <CheckCircle2 :size="13" :stroke-width="1.9" class="text-brand" />
          {{ t("health.summary.resolved") }}
        </div>
        <div class="mt-1.5 text-title font-semibold tabular-nums text-ink">
          {{ summary.resolved }}
        </div>
      </div>
    </div>

    <!-- 自动处置：摘要来自事件流同一份响应；明细按需再打一次只读接口。 -->
    <div v-if="healthAutoStats" class="-mt-2 space-y-1.5">
      <div class="flex flex-wrap items-center gap-x-2 gap-y-1">
        <p class="text-caption text-muted">
          {{
            t("health.summary.auto", {
              ok: healthAutoStats.ok24h,
              failed: healthAutoStats.failed24h,
              time: healthAutoStats.lastAt ? formatTime(healthAutoStats.lastAt) : "—",
            })
          }}
        </p>
        <button
          type="button"
          class="inline-flex items-center gap-1 rounded-badge border border-line px-1.5 py-0.5 text-micro text-ink-soft transition-colors hover:border-line-strong hover:text-ink"
          @click="toggleAuto"
        >
          <ChevronDown
            :size="11"
            :stroke-width="2"
            :class="autoOpen ? 'rotate-180 transition-transform' : 'transition-transform'"
          />
          {{ autoOpen ? t("health.auto.hide") : t("health.auto.detail") }}
        </button>
        <button
          type="button"
          class="inline-flex items-center gap-1 rounded-badge border border-line px-1.5 py-0.5 text-micro text-ink-soft transition-colors hover:border-line-strong hover:text-ink disabled:opacity-60"
          :disabled="autoBusy"
          @click="runAutoDispose"
        >
          <Loader2 v-if="autoBusy" :size="11" :stroke-width="2" class="animate-spin" />
          <Zap v-else :size="11" :stroke-width="2" />
          {{ autoBusy ? t("health.auto.running") : t("health.auto.runNow") }}
        </button>
      </div>

      <ul
        v-if="autoOpen"
        class="divide-y divide-line-soft overflow-hidden rounded-card border border-line bg-surface"
      >
        <li
          v-if="!autoActions.length"
          class="px-3 py-2 text-caption text-muted"
        >
          {{ t("health.auto.empty") }}
        </li>
        <li
          v-for="(item, index) in autoActions"
          :key="`${item.at}-${index}`"
          class="flex flex-wrap items-center gap-x-2 gap-y-0.5 px-3 py-1.5 text-caption"
        >
          <span class="shrink-0 tabular-nums text-muted">{{ formatTime(item.at) }}</span>
          <StatusPill :tone="item.ok ? 'brand' : 'danger'">
            {{ item.ok ? t("health.auto.ok") : t("health.auto.failed") }}
          </StatusPill>
          <span class="min-w-0 max-w-[40%] truncate text-ink-soft">
            {{ item.eventTitle || item.eventKind || item.action }}
          </span>
          <span class="min-w-0 flex-1 truncate text-muted" :title="item.message">
            {{ item.message }}
          </span>
        </li>
      </ul>
    </div>

    <!-- 系统状态：六格全部来自 /api/ops/summary；取不到的那格写「暂不可查」，不写 0 -->
    <div v-if="ops" class="rounded-card border border-line bg-surface shadow-card">
      <div class="flex flex-wrap items-center gap-2 border-b border-line-soft px-4 py-2.5">
        <Clock3 :size="15" :stroke-width="1.9" class="text-brand" />
        <span class="text-body-sm font-medium text-ink">{{ t("health.ops.title") }}</span>
        <span class="ml-auto text-caption text-muted">
          {{ t("health.ops.generatedAt", { at: formatTime(ops.generatedAt) }) }}
        </span>
      </div>
      <div class="grid grid-cols-2 divide-line-soft sm:grid-cols-3 lg:grid-cols-6 lg:divide-x">
        <div v-for="tile in opsTiles" :key="tile.key" class="px-4 py-3">
          <div class="text-caption text-muted">{{ t(tile.labelKey) }}</div>
          <p class="mt-1 text-body-sm" :class="tile.warn ? 'text-warn' : 'text-ink'">
            {{ tile.value }}
          </p>
          <p v-if="tile.hint" class="text-caption text-muted">{{ tile.hint }}</p>
        </div>
      </div>
      <p
        v-if="ops.unavailable.length"
        class="border-t border-line-soft px-4 py-2 text-caption text-muted"
      >
        {{ t("health.ops.unavailable", { items: ops.unavailable.join(" / ") }) }}
      </p>
    </div>

    <!-- 系统基线：号池供给与上游结构各占一半；两块都没数据时整条不渲染 -->
    <div
      v-if="poolHealth || compat"
      class="rounded-card border border-line bg-surface shadow-card"
    >
      <div class="flex flex-wrap items-center gap-2 border-b border-line-soft px-4 py-2.5">
        <ShieldCheck :size="15" :stroke-width="1.9" class="text-brand" />
        <span class="text-body-sm font-medium text-ink">{{ t("health.baseline.title") }}</span>
      </div>
      <div class="grid divide-y divide-line-soft lg:grid-cols-2 lg:divide-x lg:divide-y-0">
        <div v-if="poolHealth" class="px-4 py-3">
          <div class="flex items-center gap-2">
            <Coins :size="13" :stroke-width="1.9" class="text-muted" />
            <span class="text-body-sm font-medium text-ink">{{ t("health.baseline.supply") }}</span>
            <StatusPill v-if="poolHealth.alerts.length" tone="warn" dot>
              {{ t("overview.supply.alert") }}
            </StatusPill>
          </div>
          <div class="mt-1.5 flex flex-wrap gap-x-4 gap-y-1 text-body-sm text-ink-soft">
            <span>{{ t("overview.supply.healthy", { count: poolHealth.healthyAccounts, total: poolHealth.accounts }) }}</span>
            <span>{{ t("overview.supply.expiring", { count: poolHealth.expiring24h }) }}</span>
            <span>{{ t("overview.supply.cooling", { count: poolHealth.cooling }) }}</span>
            <span v-if="poolHealth.excluded">{{ t("overview.supply.excluded", { count: poolHealth.excluded }) }}</span>
            <span>{{ t("overview.supply.credits", { days: supplyDaysText(poolHealth.creditsDays) }) }}</span>
            <span>{{ t("overview.supply.success", { rate: supplyRateText(poolHealth.successRate24h) }) }}</span>
          </div>
          <p v-if="poolHealth.alerts.length" class="mt-1 text-caption leading-relaxed text-warn">
            {{ poolHealth.alerts[0].message }}
          </p>
        </div>

        <div v-if="compat" class="px-4 py-3">
          <div class="flex items-center gap-2">
            <Network :size="13" :stroke-width="1.9" class="text-muted" />
            <span class="text-body-sm font-medium text-ink">{{ t("health.baseline.compat") }}</span>
            <button
              type="button"
              class="ml-auto inline-flex items-center gap-1 rounded-control border border-line px-2 py-1 text-caption text-ink-soft transition-colors hover:border-line-strong hover:text-ink disabled:opacity-60"
              :disabled="compatBusy"
              @click="probeUpstream"
            >
              <Loader2 v-if="compatBusy" :size="11" class="animate-spin" />
              {{ compatBusy ? t("overview.compat.probing") : t("overview.compat.probe") }}
            </button>
          </div>
          <ul class="mt-1.5 flex flex-wrap gap-x-4 gap-y-1.5">
            <li
              v-for="item in compat.items"
              :key="item.scope"
              class="flex items-center gap-1.5 text-body-sm"
            >
              <span class="font-medium text-ink">
                {{ item.platform === "trae" ? "Trae" : "WorkBuddy" }}
              </span>
              <StatusPill :tone="COMPAT_TONE[item.state]">
                {{ t(COMPAT_LABEL[item.state]) }}
              </StatusPill>
              <span class="text-caption text-muted">
                {{
                  item.current?.clientVersion ||
                  item.latest?.clientVersion ||
                  t("overview.compat.noVersion")
                }}
              </span>
            </li>
          </ul>
          <p v-if="compat.changed.length" class="mt-1 text-caption text-warn">
            {{ t("overview.compat.changedHint", { scopes: compat.changed.join(" / ") }) }}
          </p>
        </div>
      </div>
    </div>

    <!-- 筛选条 -->
    <div class="flex flex-wrap items-center gap-2">
      <div class="inline-flex rounded-control border border-line bg-surface p-0.5">
        <button
          v-for="item in FILTERS"
          :key="item.key"
          type="button"
          class="rounded-[calc(var(--radius-control)-2px)] px-3 py-1.5 text-body-sm transition-colors"
          :class="
            filter === item.key
              ? 'bg-brand-soft font-medium text-brand-dark'
              : 'text-muted hover:text-ink'
          "
          @click="filter = item.key; load()"
        >
          {{ t(item.labelKey) }}
        </button>
      </div>

      <button
        v-if="autoCount"
        type="button"
        class="rounded-control border px-3 py-2 text-body-sm transition-colors"
        :class="
          autoOnly
            ? 'border-brand/30 bg-brand-soft font-medium text-brand-dark'
            : 'border-line bg-surface text-ink-soft hover:border-line-strong hover:text-ink'
        "
        @click="autoOnly = !autoOnly"
      >
        {{ t("health.filter.auto", { count: autoCount }) }}
      </button>

      <button
        v-if="retryCount"
        type="button"
        class="rounded-control border px-3 py-2 text-body-sm transition-colors"
        :class="
          retryOnly
            ? 'border-warn/30 bg-warn-soft font-medium text-warn'
            : 'border-line bg-surface text-ink-soft hover:border-line-strong hover:text-ink'
        "
        @click="retryOnly = !retryOnly"
      >
        {{ t("health.filter.retryFailed", { count: retryCount }) }}
      </button>

      <div class="relative">
        <select
          v-model="kindFilter"
          class="appearance-none rounded-control border border-line bg-surface py-2 pl-3 pr-8 text-body-sm text-ink-soft outline-none transition-colors hover:border-line-strong focus:border-brand"
          :aria-label="t('health.filter.kind')"
          @change="groupFilter = ''"
        >
          <option value="all">{{ t("health.filter.allKinds") }}</option>
          <option v-for="kind in KIND_OPTIONS" :key="kind" :value="kind">
            {{ kindLabel(kind) }}
          </option>
        </select>
        <ChevronDown
          :size="14"
          :stroke-width="1.9"
          class="pointer-events-none absolute right-2.5 top-1/2 -translate-y-1/2 text-muted"
        />
      </div>

      <div v-if="accountOptions.length" class="relative">
        <select
          v-model="accountFilter"
          class="appearance-none rounded-control border border-line bg-surface py-2 pl-3 pr-8 text-body-sm text-ink-soft outline-none transition-colors hover:border-line-strong focus:border-brand"
          :aria-label="t('health.filter.account')"
        >
          <option value="">{{ t("health.filter.allAccounts") }}</option>
          <option v-for="option in accountOptions" :key="option.id" :value="option.id">
            {{ option.label }}
          </option>
        </select>
        <ChevronDown
          :size="14"
          :stroke-width="1.9"
          class="pointer-events-none absolute right-2.5 top-1/2 -translate-y-1/2 text-muted"
        />
      </div>

      <span
        v-if="groupFilter"
        class="inline-flex items-center gap-1 rounded-control border border-brand/30 bg-brand-soft px-2.5 py-2 text-body-sm text-brand-dark"
      >
        {{ t(GROUP_LABEL[groupFilter] ?? "health.filter.kind") }}
        <button
          type="button"
          class="rounded p-0.5 hover:bg-surface/70"
          :aria-label="t('health.filter.clear')"
          @click="groupFilter = ''"
        >
          <X :size="11" :stroke-width="2.4" />
        </button>
      </span>

      <button
        v-if="filtering"
        type="button"
        class="text-caption text-muted transition-colors hover:text-ink"
        @click="clearFilters"
      >
        {{ t("health.filter.clear") }}
      </button>

      <button
        v-if="selectable.length"
        type="button"
        class="rounded-control border border-line bg-surface px-3 py-2 text-body-sm text-ink-soft transition-colors hover:border-line-strong hover:text-ink"
        @click="toggleSelectAll"
      >
        {{ allSelected ? t("health.action.clear") : t("health.action.selectAll") }}
      </button>

      <!-- 一键处置全部可自动项：不依赖勾选，省掉「先全选再点批量」那一步 -->
      <button
        v-if="autoCount"
        type="button"
        class="inline-flex items-center gap-1.5 rounded-control border border-brand/30 bg-brand-soft px-3 py-2 text-body-sm font-medium text-brand-dark disabled:opacity-60"
        :disabled="busy === 'bulk'"
        :title="t('health.action.bulkActAllHint')"
        @click="() => bulkAct('all')"
      >
        <Zap :size="14" :stroke-width="1.9" />
        {{ t("health.action.bulkActAll", { count: autoCount }) }}
      </button>

      <div v-if="anySelected" class="ml-auto flex flex-wrap items-center gap-2">
        <span class="text-body-sm text-muted">
          {{ t("health.action.selected", { count: selected.size }) }}
        </span>
        <button
          type="button"
          class="inline-flex items-center gap-1.5 rounded-control border border-brand/30 bg-brand-soft px-3 py-2 text-body-sm font-medium text-brand-dark disabled:opacity-60"
          :disabled="busy === 'bulk'"
          :title="t('health.action.bulkActHint')"
          @click="() => bulkAct()"
        >
          <Zap :size="14" :stroke-width="1.9" />
          {{ t("health.action.bulkAct") }}
        </button>
        <button
          type="button"
          class="inline-flex items-center gap-1.5 rounded-control border border-brand/30 bg-brand-soft px-3 py-2 text-body-sm font-medium text-brand-dark disabled:opacity-60"
          :disabled="busy === 'bulk'"
          @click="bulk('ack')"
        >
          <Check :size="14" :stroke-width="2" />
          {{ t("health.action.bulkAck") }}
        </button>
        <button
          type="button"
          class="inline-flex items-center gap-1.5 rounded-control border border-line bg-surface px-3 py-2 text-body-sm text-ink-soft disabled:opacity-60"
          :disabled="busy === 'bulk'"
          @click="bulk('snooze', 24)"
        >
          <Clock3 :size="14" :stroke-width="1.9" />
          {{ t("health.action.bulkSnooze") }}
        </button>
      </div>
    </div>

    <p v-if="error" class="rounded-control border border-danger/30 bg-danger-soft px-3.5 py-2.5 text-body-sm text-danger">
      {{ t("health.loadError", { error }) }}
    </p>

    <div v-if="loading" class="space-y-3">
      <Skeleton v-for="n in 3" :key="n" class="h-28 rounded-card" />
    </div>

    <div v-else-if="!visible.length" class="rounded-card border border-dashed border-line bg-surface px-6 py-14 text-center">
      <CheckCircle2 :size="28" :stroke-width="1.5" class="mx-auto text-brand" />
      <p class="mt-3 text-body font-medium text-ink">
        {{ filter === "resolved" ? t("health.empty.resolved.title") : t("health.empty.active.title") }}
      </p>
      <p class="mx-auto mt-1 max-w-[46ch] text-body-sm leading-relaxed text-muted">
        {{ filter === "resolved" ? t("health.empty.resolved.desc") : t("health.empty.active.desc") }}
      </p>
    </div>

    <div v-else class="space-y-3">
      <article
        v-for="event in visible"
        :key="event.id"
        class="rounded-card border border-line bg-surface shadow-card transition-colors hover:border-line-strong"
      >
        <div class="flex">
          <span
            class="w-1 shrink-0 rounded-l-card"
            :class="
              event.severity === 'high'
                ? 'bg-danger'
                : event.severity === 'warn'
                  ? 'bg-warn'
                  : 'bg-info'
            "
          />
          <div class="min-w-0 flex-1 p-4">
            <div class="flex flex-wrap items-start gap-2">
              <label
                v-if="event.state !== 'resolved'"
                class="mt-0.5 inline-flex cursor-pointer items-center"
                :title="t('health.action.bulkAck')"
              >
                <input
                  type="checkbox"
                  class="size-3.5 accent-brand"
                  :checked="selected.has(event.id)"
                  @change="toggleSelect(event)"
                />
              </label>
              <div class="min-w-0 flex-1">
                <div class="flex flex-wrap items-center gap-2">
                  <StatusPill :tone="SEVERITY_TONE[event.severity]" dot>
                    {{ severityLabel(event.severity) }}
                  </StatusPill>
                  <span class="text-caption text-muted">{{ kindLabel(event.kind) }}</span>
                  <StatusPill :tone="STATE_TONE[event.state]">
                    {{ stateLabel(event.state) }}
                  </StatusPill>
                  <span class="text-caption text-muted">
                    {{
                      formatTime(
                        event.state === "resolved"
                          ? (event.resolvedAt ?? event.lastSeenAt)
                          : event.firstSeenAt,
                      )
                    }}
                  </span>
                </div>
                <h3 class="mt-1.5 text-body font-semibold text-ink">{{ event.title }}</h3>
                <p class="mt-1 text-body-sm leading-relaxed text-ink-soft">{{ event.detail }}</p>
                <p
                  v-if="event.autoManual || event.autoAttempts"
                  class="mt-1 text-caption leading-relaxed"
                  :class="event.autoManual ? 'text-warn' : 'text-muted'"
                >
                  {{
                    event.autoManual
                      ? t("health.retry.manual", { count: event.autoAttempts })
                      : event.autoRetryAt
                        ? t("health.retry.waiting", {
                            count: event.autoAttempts,
                            time: formatClock(event.autoRetryAt),
                          })
                        : t("health.retry.due", { count: event.autoAttempts })
                  }}
                </p>
              </div>
            </div>

            <dl
              v-if="evidenceRows(event).length"
              class="mt-3 grid grid-cols-2 gap-x-4 gap-y-1.5 rounded-control bg-line-soft/50 px-3 py-2 sm:grid-cols-3"
            >
              <div v-for="row in evidenceRows(event)" :key="row.label" class="min-w-0">
                <dt class="text-micro text-muted">{{ row.label }}</dt>
                <dd class="truncate text-body-sm text-ink-soft" :title="row.value">{{ row.value }}</dd>
              </div>
            </dl>

            <div class="mt-3 flex flex-wrap items-center gap-2">
              <button
                v-for="action in event.actions"
                :key="action.id"
                type="button"
                class="inline-flex items-center gap-1.5 rounded-control border px-3 py-1.5 text-body-sm transition-colors disabled:opacity-60"
                :class="
                  action.kind === 'navigate'
                    ? 'border-line bg-surface text-ink-soft hover:border-line-strong hover:text-ink'
                    : 'border-brand/30 bg-brand-soft font-medium text-brand-dark hover:border-brand/50'
                "
                :disabled="busy === event.id"
                @click="runAction(event, action)"
              >
                <Loader2
                  v-if="busy === event.id && action.kind !== 'navigate'"
                  :size="13"
                  :stroke-width="2"
                  class="animate-spin"
                />
                {{ action.label }}
              </button>

              <button
                v-if="event.accountId"
                type="button"
                class="inline-flex items-center gap-1.5 rounded-control border border-line px-3 py-1.5 text-body-sm text-ink-soft transition-colors hover:border-line-strong hover:text-ink"
                :title="t('health.timeline.hint')"
                @click="openTimeline(event)"
              >
                <History :size="13" :stroke-width="1.8" />
                {{ t("health.timeline.open") }}
              </button>

              <button
                v-if="event.state === 'open'"
                type="button"
                class="inline-flex items-center gap-1.5 rounded-control border border-line px-3 py-1.5 text-body-sm text-muted transition-colors hover:text-ink"
                :disabled="busy === event.id"
                @click="ack(event)"
              >
                <Check :size="13" :stroke-width="2" />
                {{ t("health.action.ack") }}
              </button>

              <details v-if="event.state === 'open' || event.state === 'acked'" class="relative">
                <summary
                  class="inline-flex cursor-pointer list-none items-center gap-1.5 rounded-control border border-line px-3 py-1.5 text-body-sm text-muted transition-colors hover:text-ink"
                >
                  <Clock3 :size="13" :stroke-width="1.9" />
                  {{ t("health.action.snooze") }}
                  <ChevronDown :size="12" :stroke-width="2" />
                </summary>
                <div class="absolute left-0 z-30 mt-1 min-w-[9rem] rounded-control border border-line bg-surface p-1 shadow-card-hover">
                  <button
                    v-for="option in SNOOZE_OPTIONS"
                    :key="option.hours"
                    type="button"
                    class="block w-full rounded px-2.5 py-1.5 text-left text-body-sm text-ink-soft hover:bg-line-soft hover:text-ink"
                    @click="snooze(event, option.hours)"
                  >
                    {{ t(option.labelKey) }}
                  </button>
                </div>
              </details>

              <button
                type="button"
                class="ml-auto inline-flex items-center gap-1.5 rounded-control px-2 py-1.5 text-body-sm text-muted transition-colors hover:text-ink"
                @click="toggleAudit(event)"
              >
                <History :size="13" :stroke-width="1.9" />
                {{ t("health.action.detail") }}
              </button>
            </div>

            <div v-if="auditOpen === event.id" class="mt-3 border-t border-line-soft pt-3">
              <p v-if="!audits[event.id]?.length" class="text-body-sm text-muted">
                {{ t("health.audit.empty") }}
              </p>
              <ul v-else class="space-y-1.5">
                <li
                  v-for="(log, index) in audits[event.id]"
                  :key="`${log.at}-${index}`"
                  class="flex flex-wrap items-center gap-2 text-body-sm"
                >
                  <StatusPill :tone="log.ok ? 'brand' : 'danger'">
                    {{ log.ok ? "OK" : "ERR" }}
                  </StatusPill>
                  <span v-if="isAuto(log)" class="text-caption text-muted">
                    {{ t("health.audit.auto") }}
                  </span>
                  <span class="text-ink-soft">{{ log.message }}</span>
                  <span class="ml-auto text-caption text-muted">{{ formatTime(log.at) }}</span>
                </li>
              </ul>
            </div>
          </div>
        </div>
      </article>
    </div>

    <AccountTimelineDialog
      :open="timelineTarget.open"
      :account-id="timelineTarget.accountId || null"
      :account-name="timelineTarget.name"
      @close="timelineTarget.open = false"
    />
  </div>
</template>
