<script setup lang="ts">
/**
 * 活动页。
 *
 * 渲染顺序是刻意的：**先展示有哪些活动，再去检测**。
 *   1. 目录（`/activities/catalog`，零网络）+ 本地号池清单 → 立刻铺出骨架（「未检测」）；
 *   2. 再拉 `/activities` 逐个账号检测 → 按 key 覆盖成真实状态/进度/收益。
 * 这样冷启动不会先看到一片空白，用户也不会以为「没活动」。
 *
 * 布局按**活动**聚合，不按账号：后端是逐账号出条目的，一个号一张卡的结果是
 * 16 个账号 × 3 项活动 = 48 张几乎一样的卡片，真正的问题（「谁还没签」）被埋掉。
 * 现在每个活动一行，账号退化成状态网格，缺的人一眼可见。
 *
 * 三条纪律写死在界面上：
 *   1. 查不了就写「不可查」+ 原因，绝不显示成「没有活动」；
 *   2. 不可自动化的项必须写明理由，而不是悄悄不出现；
 *   3. 一键执行后如实汇报「成功 / 跳过 / 失败」，跳过也要给出原因。
 */
import { computed, onBeforeUnmount, onMounted, ref, watch, type Component } from "vue";
import { useRoute, useRouter } from "vue-router";
import {
  AlertTriangle,
  CalendarClock,
  CheckCircle2,
  ChevronDown,
  CircleDashed,
  Clock,
  ExternalLink,
  Loader2,
  RefreshCw,
  RotateCcw,
  Wand2,
} from "lucide-vue-next";
import ConfirmDialog from "../components/ConfirmDialog.vue";
import PageHeader from "../components/PageHeader.vue";
import SectionCard from "../components/SectionCard.vue";
import SegmentedControl from "../components/SegmentedControl.vue";
import SelectMenu from "../components/SelectMenu.vue";
import StatusPill from "../components/StatusPill.vue";
import RunReportPanel from "../components/RunReportPanel.vue";
import OfficialActivitiesPanel from "../components/activity/OfficialActivitiesPanel.vue";
import { safeActivityUrl } from "../lib/activity";
import { openInAppWindow } from "../lib/desktop";
import { normalizeActivityReport } from "../lib/runReport";
import { acknowledgeGrowthNotice, growthNoticeAcknowledged } from "../lib/growthNotice";
import { pushToast, toastError, toastSuccess } from "../lib/toast";
import { runTask, taskDrawerOpen, taskDrawerTab } from "../stores/tasks";
import {
  activityCatalog as catalog,
  activityCatalogMeta as catalogMeta,
  activityCatalogVersion as catalogVersion,
  activityPulse,
  activityRuns as runs,
  activityToday,
  applyActivityPulse,
  loadAccounts,
  loadActivityActionable,
  loadActivityCatalog,
  loadActivityCatalogVersion,
  loadActivityRuns,
  loadActivityToday,
  setActivityActionable,
  accounts as poolAccounts,
} from "../stores/app";
import { t, type MessageKey } from "../lib/i18n";
import { refreshOnboardingSignals } from "../lib/onboarding";
import {
  api,
  formatClock,
  formatTime,
  type AccountActivities,
  type ActivityCampaign,
  type ActivityCatalogEntry,
  type ActivityDeadline,
  type ActivityFailure,
  type ActivityFailureReason,
  type ActivityItem,
  type ActivityRunReport,
  type ActivityState,
  type ActivitySummary,
  type ScheduleSpec,
} from "../api";

type Tab = "official" | "accounts";

const route = useRoute();
const router = useRouter();

/** 旧深链归一：`?tab=todo` 落到账号任务，`?tab=runs` 打开任务中心执行历史。 */
function readTab(raw: unknown): Tab {
  return raw === "accounts" || raw === "todo" || raw === "runs" ? "accounts" : "official";
}

const tab = ref<Tab>(route.query.account && !route.query.tab ? "accounts" : readTab(route.query.tab));

// 从号池卡片 / 批量条跳来时带 `?account=`：地址栏补上 tab，刷新后仍落在账号任务。
if (route.query.account && route.query.tab !== "accounts") {
  void router.replace({ query: { ...route.query, tab: "accounts" } });
}

function normalizeLegacyTab(raw: unknown): void {
  if (raw !== "todo" && raw !== "runs") return;
  if (raw === "runs") {
    taskDrawerTab.value = "history";
    taskDrawerOpen.value = true;
  }
  const query: Record<string, string> = { tab: "accounts" };
  if (typeof route.query.campaign === "string") query.campaign = route.query.campaign;
  void router.replace({ query });
}

normalizeLegacyTab(route.query.tab);

watch(
  () => route.query.tab,
  (value) => {
    tab.value = readTab(value);
    normalizeLegacyTab(value);
  },
);

function setTab(next: Tab): void {
  tab.value = next;
  const query: Record<string, string> = { tab: next };
  if (next === "official" && typeof route.query.campaign === "string") {
    query.campaign = route.query.campaign;
  }
  void router.replace({ query });
}

const initialCampaign = computed(() =>
  typeof route.query.campaign === "string" ? route.query.campaign : null,
);

function selectCampaign(key: string | null): void {
  const query: Record<string, string> = { tab: "official" };
  if (key) query.campaign = key;
  void router.replace({ query });
}

const TAB_OPTIONS = computed(() => [
  { value: "official", label: t("activity.tabOfficial") },
  { value: "accounts", label: t("activity.tabAccounts") },
]);

/** 状态比检测状态多一档「未检测」——目录已铺出、检测还没回来。 */
type CardState = ActivityState | "undetected";

const STATE_TEXT: Record<CardState, MessageKey> = {
  done: "activity.stateDone",
  todo: "activity.stateTodo",
  in_progress: "activity.stateInProgress",
  not_started: "activity.stateNotStarted",
  unavailable: "activity.stateUnavailable",
  undetected: "activity.stateUndetected",
};

const STATE_ICON: Record<CardState, Component> = {
  done: CheckCircle2,
  todo: CircleDashed,
  in_progress: Clock,
  not_started: CircleDashed,
  unavailable: AlertTriangle,
  undetected: CircleDashed,
};

/** 账号状态块：颜色即状态，不额外占一行文字。 */
const CHIP_CLASS: Record<CardState, string> = {
  done: "border-brand/25 bg-brand-soft text-brand-dark",
  todo: "border-warn/30 bg-warn-soft text-warn",
  in_progress: "border-info/30 bg-info-soft text-info",
  not_started: "border-line bg-line-soft text-muted",
  unavailable: "border-danger/25 bg-danger-soft text-danger",
  undetected: "border-line bg-line-soft text-muted",
};

const BAR_CLASS: Record<CardState, string> = {
  done: "bg-brand",
  todo: "bg-warn",
  in_progress: "bg-info",
  not_started: "bg-line",
  unavailable: "bg-danger",
  undetected: "bg-line",
};

/** 状态排序：待办的排前面 —— 这一屏是给人「找该做什么」的。 */
const STATE_ORDER: Record<CardState, number> = {
  todo: 0,
  in_progress: 1,
  not_started: 2,
  unavailable: 3,
  undetected: 4,
  done: 5,
};

const GROUP_LABEL: Record<string, MessageKey> = {
  daily: "activity.groupDaily",
  seasonal: "activity.groupSeasonal",
};

const PLATFORM_LABEL: Record<string, string> = {
  workbuddy: "WorkBuddy",
  trae: "Trae",
};

function groupLabel(group: string): string {
  return GROUP_LABEL[group] ? t(GROUP_LABEL[group]) : group;
}

/** 手动族分类 → 「怎么做」文案。未知分类回退 other，界面上不留空白。 */
const MANUAL_GUIDE: Record<string, MessageKey> = {
  chat: "activity.manualGuide.chat",
  expert: "activity.manualGuide.expert",
  skill: "activity.manualGuide.skill",
  miniapp: "activity.manualGuide.miniapp",
  sequential: "activity.manualGuide.sequential",
  activity: "activity.manualGuide.activity",
  other: "activity.manualGuide.other",
};

function manualGuide(category: string): string {
  return t(MANUAL_GUIDE[category] ?? "activity.manualGuide.other");
}

/** 一个账号在某项活动上的状态。 */
interface AccountEntry {
  accountId: string;
  name: string;
  state: CardState;
  actionable: boolean;
  percent: number;
  progressText: string;
  note: string;
  manualReason: string;
  manualTasks: Array<{
    code: string;
    title: string;
    desc: string;
    jumpUrl: string;
    category: string;
  }>;
  jumpUrl: string;
  rewardText: string;
  rewardHint: string;
  period: string;
  detail: string;
}

/** 一项活动 + 它在各账号上的状态。 */
interface ActivityGroupView {
  key: string;
  title: string;
  subtitle: string;
  description: string;
  group: string;
  platform: string;
  automatable: boolean;
  entries: AccountEntry[];
  done: number;
  todo: number;
  manual: number;
  unavailable: number;
  undetected: number;
}

interface AccountBase {
  id: string;
  displayName: string;
  platform: string;
  scope: string;
}


const pool = ref<AccountActivities[]>([]);
const summary = ref<ActivitySummary | null>(null);
const campaigns = ref<ActivityCampaign[]>([]);
const detectedAt = ref<string | null>(null);
const busy = ref(false);
const running = ref(false);
/** 正在执行的活动 key（null = 全量或按账号执行）。 */
const runningKeys = ref<string[] | null>(null);
const error = ref<string | null>(null);
const platformFilter = ref<"all" | "workbuddy" | "trae">("all");
const hideDone = ref(false);
const runReport = ref<ActivityRunReport | null>(null);
const runningTargets = ref<Set<string>>(new Set());
const expanded = ref<Set<string>>(new Set());
/** 截止雷达：只读本地快照，没有 periodEnd 的活动不会出现在这里。 */
const deadlines = ref<ActivityDeadline[]>([]);

/** 官方面板当前执行的活动 key；按账号执行 / 全量执行时为 null。 */
const activeRunningKey = computed(() =>
  runningKeys.value?.length === 1 ? runningKeys.value[0] : null,
);

function percentOf(state: CardState, current: number | null, target: number | null): number {
  if (state === "done") return 100;
  if (state !== "todo" && state !== "in_progress") return 0;
  if (current !== null && target !== null && target > 0) {
    return Math.max(0, Math.min(100, Math.round((current / target) * 100)));
  }
  return state === "in_progress" ? 50 : 0;
}

function periodOf(start: string | null, end: string | null): string {
  const from = start?.slice(0, 10);
  const to = end?.slice(0, 10);
  if (!from && !to) return "";
  return `${from ?? "?"} ~ ${to ?? "?"}`;
}

/** 目录项（未检测）与检测结果合成同一个 entry 形态。 */
function entryOf(
  account: AccountBase,
  key: string,
  item: ActivityItem | undefined,
  entry: ActivityCatalogEntry | undefined,
): AccountEntry {
  if (!item) {
    return {
      accountId: account.id,
      name: account.displayName,
      state: "undetected",
      actionable: false,
      percent: 0,
      progressText: "",
      note: "",
      manualReason: "",
      manualTasks: [],
      jumpUrl: "",
      rewardText: "",
      rewardHint: entry?.rewardHint ?? "",
      period: "",
      detail: entry?.description ?? "",
    };
  }
  return {
    accountId: account.id,
    name: account.displayName,
    state: item.state,
    actionable: item.automatable && item.state === "todo",
    percent: percentOf(item.state, item.progressCurrent, item.progressTarget),
    progressText: item.progressText,
    note: item.note,
    manualReason: item.manualReason,
    manualTasks: (item.manualTasks ?? []).map((task) => ({
      ...task,
      jumpUrl: safeActivityUrl(task.jumpUrl) ?? "",
      category: task.category ?? "other",
    })),
    jumpUrl: safeActivityUrl(item.jumpUrl) ?? "",
    rewardText: item.rewardText,
    rewardHint: entry?.rewardHint ?? "",
    period: periodOf(item.periodStart, item.periodEnd),
    detail: entry?.description ?? "",
  };
}

/** 号池清单的兜底：账号接口失败但检测成功时，用检测结果里的账号补上，避免整页空白。 */
const accountBases = computed<AccountBase[]>(() =>
  poolAccounts.value.length
    ? poolAccounts.value.map((account) => ({
        id: account.id,
        displayName: account.displayName,
        platform: account.platform,
        scope: account.scope,
      }))
    : pool.value.map((item) => ({
        id: item.accountId,
        displayName: item.displayName,
        platform: item.platform,
        scope: item.scope,
      })),
);

/** 账号 × 活动 → 活动 × 账号：按活动 key 聚合，缺项用目录骨架补齐。 */
const activityGroups = computed<ActivityGroupView[]>(() => {
  const detected = new Map(pool.value.map((item) => [item.accountId, item]));
  const byKey = new Map<string, ActivityGroupView>();

  const ensure = (key: string, platform: string, item?: ActivityItem, entry?: ActivityCatalogEntry) => {
    const found = byKey.get(key);
    if (found) return found;
    const created: ActivityGroupView = {
      key,
      title: entry?.title ?? item?.title ?? key,
      subtitle: entry?.subtitle ?? item?.subtitle ?? "",
      description: entry?.description ?? "",
      group: entry?.group ?? item?.group ?? "daily",
      platform: entry?.platform ?? platform,
      automatable: entry?.automatable ?? item?.automatable ?? false,
      entries: [],
      done: 0,
      todo: 0,
      manual: 0,
      unavailable: 0,
      undetected: 0,
    };
    byKey.set(key, created);
    return created;
  };

  for (const base of accountBases.value) {
    const account = detected.get(base.id);
    const items = account?.activities ?? [];
    const seen = new Set<string>();

    for (const item of items) {
      const entry = catalog.value.find((row) => row.key === item.key);
      ensure(item.key, base.platform, item, entry);
      seen.add(item.key);
    }
    // 该平台目录里、这个账号还没有结果的项，补成「未检测」而不是消失。
    for (const row of catalog.value) {
      if (row.platform !== base.platform || seen.has(row.key)) continue;
      ensure(row.key, base.platform, undefined, row);
    }
    // 统一挂 entry：先把该账号所有相关 key 收集齐，再一次性写进分组。
    for (const [key, group] of byKey) {
      const item = items.find((row) => row.key === key);
      const entry = catalog.value.find((row) => row.key === key);
      if (!item && entry?.platform !== base.platform) continue;
      group.entries.push(entryOf(base, key, item, entry));
    }
  }

  const list = [...byKey.values()];
  for (const group of list) {
    group.entries.sort(
      (a, b) => STATE_ORDER[a.state] - STATE_ORDER[b.state] || a.name.localeCompare(b.name),
    );
    const visible = hideDone.value
      ? group.entries.filter((entry) => entry.state !== "done")
      : group.entries;
    group.entries = visible;
    group.done = visible.filter((entry) => entry.state === "done").length;
    group.todo = visible.filter((entry) => entry.actionable).length;
    group.manual = visible.filter(
      (entry) => !entry.actionable && entry.state !== "done" && entry.state !== "unavailable",
    ).length;
    group.unavailable = visible.filter((entry) => entry.state === "unavailable").length;
    group.undetected = visible.filter((entry) => entry.state === "undetected").length;
  }

  return list
    .filter((group) => group.entries.length > 0)
    .filter((group) => platformFilter.value === "all" || group.platform === platformFilter.value)
    .sort((a, b) => {
      // 有可执行项的排前面；其次按待办多寡；最后按标题稳定排序。
      if ((b.todo > 0 ? 1 : 0) !== (a.todo > 0 ? 1 : 0)) return b.todo > 0 ? 1 : -1;
      if (b.todo !== a.todo) return b.todo - a.todo;
      return a.title.localeCompare(b.title);
    });
});

const visibleAccounts = computed(() =>
  accountBases.value.filter(
    (account) => platformFilter.value === "all" || account.platform === platformFilter.value,
  ),
);

/** 完成率只算「今天有意义的项」：已完成 / (已完成 + 可自动 + 需手动)。 */
const completion = computed(() => {
  const done = summary.value?.done ?? 0;
  const todo = actionable.value + (summary.value?.manual ?? 0);
  return { done, total: done + todo };
});

function openDeadline(item: ActivityDeadline): void {
  expanded.value = new Set([...expanded.value, item.key]);
  setTab("accounts");
}

const actionable = computed(() => summary.value?.actionable ?? 0);
const canRun = computed(() => actionable.value > 0 && !running.value && !busy.value);
const detecting = computed(() => busy.value && !pool.value.length);
const totalEntries = computed(() =>
  activityGroups.value.reduce((sum, group) => sum + group.entries.length, 0),
);

/** 按账号勾选执行：只作用于「按账号」页签，不改变分组展示。 */
const selectedAccountIds = ref<Set<string>>(new Set());

/** 每账号还能自动完成的项数（跨所有活动聚合）。 */
const accountActionables = computed(() => {
  const map = new Map<string, number>();
  for (const group of activityGroups.value) {
    for (const entry of group.entries) {
      if (!entry.actionable) continue;
      map.set(entry.accountId, (map.get(entry.accountId) ?? 0) + 1);
    }
  }
  return map;
});

const automatableAccounts = computed(() =>
  accountBases.value.filter((item) => (accountActionables.value.get(item.id) ?? 0) > 0),
);

const selectedTotals = computed(() => {
  let items = 0;
  for (const id of selectedAccountIds.value) items += accountActionables.value.get(id) ?? 0;
  return { accounts: selectedAccountIds.value.size, items };
});

function toggleAccount(id: string): void {
  const next = new Set(selectedAccountIds.value);
  if (next.has(id)) next.delete(id);
  else next.add(id);
  selectedAccountIds.value = next;
}

function selectAllAutomatable(): void {
  selectedAccountIds.value = new Set(automatableAccounts.value.map((item) => item.id));
}

/**
 * 号池带过来的 `?account=`：首次拿到检测结果时预选这一个号。
 * 只生效一次，后续轮询不会反复覆盖用户手动勾选。
 */
let linkedAccountApplied = false;
function applyLinkedAccount(): void {
  if (linkedAccountApplied) return;
  const id = typeof route.query.account === "string" ? route.query.account : "";
  if (!id) return;
  linkedAccountApplied = true;
  if ((accountActionables.value.get(id) ?? 0) > 0) {
    selectedAccountIds.value = new Set([id]);
  }
}

function runSelectedAccounts(): void {
  // 只跑仍然「可自动」的账号：筛选/检测变化后留下的过期选中项直接丢弃。
  const targets = [...selectedAccountIds.value].filter((id) => accountActionables.value.has(id));
  if (!targets.length) {
    pushToast(t("activity.toastNothingToRun"));
    return;
  }
  void execute(targets);
}

interface RunPreview {
  accounts: number;
  items: number;
  titles: string[];
}

/** 按当前检测结果推演「这次会动几个号、几项、哪几项活动」。只算可自动项。 */
function buildPreview(accountIds: string[] | null, keys: string[] | null): RunPreview {
  const ids = accountIds?.length ? new Set(accountIds) : null;
  // 任务级卡片的 key 是「父活动.code」，预演要并回父活动才能匹配到账号明细。
  const keySet = keys?.length
    ? new Set(
        keys.map((key) =>
          key.startsWith("workbuddy.growth_tasks.") ? "workbuddy.growth_tasks" : key,
        ),
      )
    : null;
  const accounts = new Set<string>();
  const titles: string[] = [];
  let items = 0;
  for (const group of activityGroups.value) {
    if (keySet && !keySet.has(group.key)) continue;
    let groupItems = 0;
    for (const entry of group.entries) {
      if (!entry.actionable) continue;
      if (ids && !ids.has(entry.accountId)) continue;
      groupItems += 1;
      accounts.add(entry.accountId);
    }
    if (groupItems) {
      items += groupItems;
      titles.push(group.title);
    }
  }
  return { accounts: accounts.size, items, titles };
}

/** 页头「一键执行」的悬停提示：非首次执行时也能看到这次会动多大。 */
const runAllHint = computed(() => {
  const preview = buildPreview(null, null);
  return preview.items
    ? t("activity.preflightBody", {
        accounts: preview.accounts,
        items: preview.items,
        titles: preview.titles.join(" / "),
      })
    : t("activity.runAllHint");
});

async function load(refresh = false): Promise<void> {
  busy.value = true;
  error.value = null;
  try {
    // 账号清单与号池共用同一份 store：不再单独打一次账号接口，
    // 号池里刚导入 / 删除的号，活动页进来就能看到。
    // 目录与号池清单都读共享状态：切页回来不重复拉目录。
    await Promise.all([loadActivityCatalog(), loadAccounts()]);

    const data = await api.activities(refresh);
    pool.value = data.accounts;
    summary.value = data.summary;
    campaigns.value = data.campaigns ?? [];
    // 侧栏角标跟着这一份检测结果走：执行完活动、重新检测后角标立即回落，
    // 不必等下一次整页刷新，避免「已经处理过还一直挂个 1」。
    setActivityActionable(campaigns.value);
    // 同理回写侧栏「今日活动 / 待做」：这是「执行了还有待做」的直接原因。
    applyActivityPulse(data.pulse);
    // 直接从活动页开的应用：概览还没跑过，补一次，侧栏摘要才有数。
    if (!activityPulse.value) void loadActivityActionable();
    detectedAt.value = data.detectedAt;
    applyLinkedAccount();
    // 手动刷新 / 执行完成后强制回读流水；普通进入则复用 30 秒内的共享结果。
    void loadRuns(refresh);
    void loadToday(refresh);
    void loadCatalogVersion();
    void loadDeadlines();
  } catch (cause) {
    error.value = (cause as Error).message;
  } finally {
    busy.value = false;
  }
}

async function loadRuns(force = false): Promise<void> {
  try {
    await loadActivityRuns(force);
  } catch {
    // 流水只是辅助信息：读不到保留上一次结果，不影响活动页主流程。
  }
}

/** 今日成效：失败项数是「补跑」按钮上唯一该出现的数字。 */
async function loadToday(force = false): Promise<void> {
  try {
    await loadActivityToday(force);
  } catch {
    // 读不到就退回通用文案，不编数字。
  }
}

/**
 * 今日失败项数。null = 还没拿到今日成效：这时按钮保持通用文案，
 * 不显示 0（0 会被读成「今天一定没失败」）。
 */
const failedToday = computed(() => activityToday.value?.failed ?? null);

/**
 * 今日失败清单：把「失败 N 项」摊开成一条条可勾选的明细。
 * 明细来自后端 `activityToday.failures`，与补跑接口是同一份判定，
 * 所以这里回传的就是后端认的组合，不会出现「勾了却被告知不可重跑」。
 */
const failures = computed(() => activityToday.value?.failures ?? []);
const failOpen = ref(false);
const failedSelected = ref<Set<string>>(new Set());

/** 失败分类 → 标签；顺序固定（先凭据、再网络，最后未知），计数为 0 的类不占位。 */
const FAILURE_REASON_ORDER: ActivityFailureReason[] = [
  "credential",
  "network",
  "upstream",
  "business",
  "unknown",
];
const FAILURE_REASON_LABEL: Record<ActivityFailureReason, MessageKey> = {
  credential: "activity.failureReason.credential",
  network: "activity.failureReason.network",
  upstream: "activity.failureReason.upstream",
  business: "activity.failureReason.business",
  unknown: "activity.failureReason.unknown",
};

/** 分类旁的下一步提示：先告诉用户「这一类重跑有没有用」，再让他点按钮。 */
const FAILURE_REASON_HINT: Record<ActivityFailureReason | "all", MessageKey> = {
  all: "activity.failureHint.all",
  credential: "activity.failureHint.credential",
  network: "activity.failureHint.network",
  upstream: "activity.failureHint.upstream",
  business: "activity.failureHint.business",
  unknown: "activity.failureHint.unknown",
};

/** 当前按哪一类看：all = 全部。点某一类就只看该类，并只补跑该类。 */
const failureReasonFilter = ref<ActivityFailureReason | "all">("all");

/** 分类计数直接用后端给的，前端不再判一次，避免两处口径不一致。 */
const failureReasonChips = computed(() =>
  FAILURE_REASON_ORDER.map((reason) => ({
    reason,
    count: activityToday.value?.failureReasons?.[reason] ?? 0,
  })).filter((item) => item.count > 0),
);

/** 当前分类下的条目：列表、勾选全选与「补跑这一类」都基于它。 */
const shownFailures = computed(() =>
  failureReasonFilter.value === "all"
    ? failures.value
    : failures.value.filter((item) => item.reason === failureReasonFilter.value),
);

function failureId(item: ActivityFailure): string {
  return `${item.accountId}|${item.key}`;
}

function toggleFailure(item: ActivityFailure): void {
  const next = new Set(failedSelected.value);
  const id = failureId(item);
  if (next.has(id)) next.delete(id);
  else next.add(id);
  failedSelected.value = next;
}

function toggleAllFailures(): void {
  const shown = new Set(shownFailures.value.map(failureId));
  const allPicked = shownFailures.value.every((item) => failedSelected.value.has(failureId(item)));
  failedSelected.value = allPicked ? new Set() : shown;
}

/** 失败清单变了（补跑后刷新、切日）就把已经不存在的勾选剪掉。 */
watch(failures, (list) => {
  if (!failedSelected.value.size) return;
  const alive = new Set(list.map(failureId));
  failedSelected.value = new Set(
    [...failedSelected.value].filter((id) => alive.has(id)),
  );
});

/** 当前分类下已经没有条目时退回「全部」，避免停在一个永远筛空的分类上。 */
watch(failureReasonChips, (chips) => {
  if (failureReasonFilter.value === "all") return;
  if (!chips.some((item) => item.reason === failureReasonFilter.value)) {
    failureReasonFilter.value = "all";
  }
});

/** 截止雷达：只读本地快照；读不到就整块不显示，不编造到期信息。 */
async function loadDeadlines(): Promise<void> {
  try {
    deadlines.value = (await api.activityDeadlines()).items;
  } catch {
    deadlines.value = [];
  }
}

// ---------- 自动执行 ----------
//
// 「一键执行」只在人点的时候跑一次；「自动执行」是把它交给计划任务里的
// `activity_run`，每天定点由后台代做。这里读写的是**同一份** schedules.json，
// 不在活动页另存一套设置，避免两处开关各说各话。

const autoSchedule = ref<ScheduleSpec | null>(null);
const autoBusy = ref(false);

const autoTimes = computed(() => (autoSchedule.value?.times ?? []).join("、"));

async function loadAutoSchedule(): Promise<void> {
  try {
    const data = await api.schedules();
    autoSchedule.value = data.tasks.find((item) => item.key === "activity_run") ?? null;
  } catch {
    // 读不到计划任务就不显示这一条：宁可不给开关，也不编一个「已开启」。
    autoSchedule.value = null;
  }
}

async function toggleAutoRun(input: HTMLInputElement): Promise<void> {
  const spec = autoSchedule.value;
  if (!spec || autoBusy.value) {
    input.checked = Boolean(spec?.enabled);
    return;
  }
  autoBusy.value = true;
  try {
    const data = await api.updateSchedule("activity_run", {
      enabled: !spec.enabled,
      times: spec.times,
      jitterMinutes: spec.jitterMinutes,
      accountIds: spec.accountIds,
      keys: spec.keys,
    });
    autoSchedule.value = data.task;
    if (data.task.enabled) toastSuccess(t("activity.autoEnabledToast"));
    else pushToast(t("activity.autoDisabledToast"));
  } catch (cause) {
    toastError((cause as Error).message);
  } finally {
    autoBusy.value = false;
    // 失败时把勾选状态拉回真实值（Vue 不会因为绑定值没变而重绘 DOM）。
    input.checked = Boolean(autoSchedule.value?.enabled);
  }
}

function openSchedules(): void {
  void router.push("/settings?tab=schedule");
}

/** 目录版本：只提示「上次执行用的目录与现在不同」，不改任何东西。 */
async function loadCatalogVersion(): Promise<void> {
  try {
    await loadActivityCatalogVersion();
  } catch {
    // 目录版本只是提示信息，读不到保留上一次结果。
  }
}

/** 失败重跑：省略 items = 今天全部失败项；给 items 时只跑勾选的组合。 */
const rerunBusy = ref(false);

async function rerunPicked(items?: Array<{ accountId: string; key: string }>): Promise<void> {
  if (rerunBusy.value || busy.value || running.value) return;
  rerunBusy.value = true;
  try {
    const report = await api.rerunActivities(items);
    runReport.value = report;
    if (report.rerun) {
      toastSuccess(t("activity.rerunDone", { count: report.rerun }));
      failedSelected.value = new Set();
    } else if (report.ignored) {
      pushToast(t("activity.rerunIgnored", { count: report.ignored }));
    } else {
      pushToast(t("activity.rerunNone"));
    }
    await load(true);
    await loadToday(true);
  } catch (cause) {
    toastError((cause as Error).message);
  } finally {
    rerunBusy.value = false;
  }
}

function rerunFailed(): void {
  void rerunPicked();
}

/** 勾选了就跑勾选的；没勾就补当前分类（分类为「全部」时即全部）。 */
function rerunSelected(): void {
  const chosen = shownFailures.value.filter((item) =>
    failedSelected.value.has(failureId(item)),
  );
  const targets = chosen.length ? chosen : shownFailures.value;
  void rerunPicked(
    targets.length
      ? targets.map((item) => ({ accountId: item.accountId, key: item.key }))
      : undefined,
  );
}

function rerunOne(item: ActivityFailure): void {
  void rerunPicked([{ accountId: item.accountId, key: item.key }]);
}

/** 手动项做完后回查：重新检测全部账号，成功才提示「已重新检测」。 */
async function recheck(): Promise<void> {
  if (busy.value) return;
  await load(true);
  if (!error.value) toastSuccess(t("activity.rechecked"));
}

/**
 * 首次点「一键执行」前的风险确认。
 *
 * 成长任务里有 10 项是**用接口把任务标记为完成**，不是你客户端里真实做了那个动作，
 * 所以第一次跑之前必须让用户知道这条（文案见 `activity.noticeBody`）。
 * ack 标记与概览页共用，见 `lib/growthNotice`。
 */
interface PendingRun {
  accountIds: string[];
  keys: string[] | null;
  preview: RunPreview;
}

const pendingRun = ref<PendingRun | null>(null);

/** 确认框文案：成长任务告知 + 本次执行的预演（几个号、几项、哪些活动）。 */
const noticeMessage = computed(() => {
  const preview = pendingRun.value?.preview;
  const preflight = preview
    ? t("activity.preflightBody", {
        accounts: preview.accounts,
        items: preview.items,
        titles: preview.titles.join(" / "),
      })
    : "";
  return preflight ? `${t("activity.noticeBody")}\n\n${preflight}` : t("activity.noticeBody");
});

/**
 * @param accountIds 限定账号；省略 = 按当前视图推导。
 * @param keys 限定活动范围；省略 = 全部活动。
 */
async function execute(accountIds?: string[], keys?: string[]): Promise<void> {
  if (running.value) return;
  const targets = accountIds?.length
    ? accountIds
    : keys?.length
      ? []
      : activityGroups.value.flatMap((group) =>
          group.entries.filter((entry) => entry.actionable).map((entry) => entry.accountId),
        );
  if (!targets.length && !keys?.length) {
    pushToast(t("activity.toastNothingToRun"));
    return;
  }
  const unique = Array.from(new Set(targets));
  if (!growthNoticeAcknowledged()) {
    pendingRun.value = {
      accountIds: unique,
      keys: keys ?? null,
      // 只给 keys 时「账号范围」是全部，不能用空列表推演。
      preview: buildPreview(unique.length ? unique : null, keys ?? null),
    };
    return;
  }
  await runTargets(unique, keys);
}

function cancelNotice(): void {
  pendingRun.value = null;
}

async function confirmNotice(): Promise<void> {
  const next = pendingRun.value;
  pendingRun.value = null;
  if (!next) return;
  acknowledgeGrowthNotice();
  await runTargets(next.accountIds, next.keys ?? undefined);
}

async function runTargets(targets: string[], keys?: string[]): Promise<void> {
  running.value = true;
  runningKeys.value = keys ?? null;
  runningTargets.value = new Set(targets);
  try {
    const report = await runTask({
      kind: "activity-run",
      title: t("tasks.runActivities"),
      run: () =>
        api.runActivities(
          targets.length ? targets : undefined,
          keys?.length ? keys : undefined,
        ),
      message: t("tasks.receiptRun", { count: targets.length || 0 }),
    });
    const { skipped, failed, unknown = 0 } = report.summary;
    // 全部成功的执行不再弹回执与 toast：卡片进度、侧栏角标会立刻更新，
    // 再叠一个「执行完成」只是重复告知。只有跳过 / 失败 / 未知才需要说明。
    if (!report.summary.total) {
      runReport.value = null;
      pushToast(t("activity.toastNothingToRun"));
    } else if (skipped || failed || unknown) {
      runReport.value = report;
      pushToast(t("activity.toastRunDone", { ok: report.summary.ok, skipped, failed }));
    } else {
      runReport.value = null;
    }
    // 勾选已经兑现，清掉避免下次误跑同一批。
    selectedAccountIds.value = new Set();
    refreshOnboardingSignals();
    await load(true);
  } catch (cause) {
    toastError((cause as Error).message);
  } finally {
    running.value = false;
    runningKeys.value = null;
    runningTargets.value = new Set();
  }
}

function toggleDetail(key: string): void {
  const next = new Set(expanded.value);
  if (next.has(key)) next.delete(key);
  else next.add(key);
  expanded.value = next;
}

/**
 * 「可自动执行 N」点进去看是哪几项。
 *
 * 这个数字是「项」不是「账号」，用户看到 6 却说不出是哪 6 项 —— 以前只能自己
 * 去「账号任务」逐个展开猜。这里直接切过去、只看未完成、并把有可执行项的
 * 活动分组全部展开，每项卡上都带着为什么还没完成的说明。
 */
function showActionableItems(): void {
  if (!actionable.value) return;
  const keys = activityGroups.value.filter((group) => group.todo > 0).map((group) => group.key);
  expanded.value = new Set([...expanded.value, ...keys]);
  hideDone.value = true;
  platformFilter.value = "all";
  setTab("accounts");
}

function completionText(group: ActivityGroupView): string {
  const total = group.entries.length;
  const done = group.entries.filter((entry) => entry.state === "done").length;
  return t("activity.doneRatio", { done, total });
}

/** 已完成占比：通栏色带容易被读成「分隔线」，改成一枚小条贴在数字下面。 */
function donePercent(group: ActivityGroupView): number {
  const total = group.entries.length;
  if (!total) return 0;
  return Math.round((group.entries.filter((entry) => entry.state === "done").length / total) * 100);
}

// ---------- 自动刷新 ----------

const REFRESH_KEY = "chaierww.activity-refresh-seconds";
const refreshSeconds = ref(Number(localStorage.getItem(REFRESH_KEY) ?? 60));
const refreshOptions = computed(() => [
  { value: 0, label: t("accounts.refreshOff") },
  { value: 30, label: t("accounts.refresh30") },
  { value: 60, label: t("accounts.refresh60") },
  { value: 300, label: t("accounts.refresh300") },
]);

let refreshTimer: number | null = null;

function applyRefreshTimer(): void {
  if (refreshTimer !== null) {
    window.clearInterval(refreshTimer);
    refreshTimer = null;
  }
  if (refreshSeconds.value > 0) {
    refreshTimer = window.setInterval(() => {
      if (running.value || busy.value) return;
      if (document.visibilityState !== "visible") return;
      void load(true);
    }, refreshSeconds.value * 1000);
  }
}

watch(refreshSeconds, (value) => {
  localStorage.setItem(REFRESH_KEY, String(value));
  applyRefreshTimer();
});

onMounted(() => {
  void load();
  void loadAutoSchedule();
  applyRefreshTimer();
});

onBeforeUnmount(() => {
  if (refreshTimer !== null) window.clearInterval(refreshTimer);
});

/** 回执视图与概览共用；活动页只负责执行与重试。 */
const runReportView = computed(() =>
  runReport.value ? normalizeActivityReport(runReport.value) : null,
);
</script>

<template>
  <div>
    <PageHeader :title="t('activity.title')" :subtitle="t('activity.subtitle')">
      <template #actions>
        <button
          type="button"
          class="inline-flex items-center gap-1.5 rounded-control border border-line bg-surface px-3 py-2 text-body-sm text-ink-soft transition-colors hover:border-line-strong hover:text-ink disabled:opacity-60"
          :disabled="busy || running"
          @click="load(true)"
        >
          <RefreshCw :size="14" :stroke-width="1.9" :class="busy ? 'animate-spin' : ''" />
          {{ t("activity.redetect") }}
        </button>
        <button
          type="button"
          class="inline-flex items-center gap-1.5 rounded-control bg-brand px-3.5 py-2 text-body-sm font-medium text-white transition-colors hover:bg-brand-dark disabled:opacity-40"
          :disabled="!canRun"
          :title="actionable ? runAllHint : t('activity.runNoneHint')"
          @click="execute()"
        >
          <Loader2 v-if="running" :size="14" class="animate-spin" />
          <Wand2 v-else :size="14" :stroke-width="1.9" />
          {{
            running
              ? t("activity.running")
              : actionable
                ? t("activity.runCount", { count: actionable })
                : t("activity.runAll")
          }}
        </button>
      </template>
    </PageHeader>

    <!-- 截止雷达：只显示 N 天内截止且有账号没做完的活动；快照过期只说「待检测」 -->
    <div v-if="deadlines.length" class="mt-4 flex flex-wrap gap-2">
      <button
        v-for="item in deadlines"
        :key="`${item.key}:${item.periodEnd}`"
        type="button"
        class="inline-flex items-center gap-2 rounded-card border px-3 py-2 text-left text-body-sm transition-colors"
        :class="
          item.stale
            ? 'border-line bg-line-soft/50 text-muted hover:border-line-strong'
            : item.daysLeft <= 1
              ? 'border-danger/30 bg-danger-soft text-danger hover:border-danger'
              : 'border-warn/30 bg-warn-soft text-warn hover:border-warn'
        "
        @click="openDeadline(item)"
      >
        <CalendarClock :size="14" :stroke-width="1.9" class="shrink-0" />
        <span class="font-medium">{{ item.title }}</span>
        <span v-if="item.stale">{{ t("activity.deadlineStale") }}</span>
        <span v-else>
          {{
            t("activity.deadlineDays", {
              days: item.daysLeft,
              count: item.pending,
            })
          }}
        </span>
      </button>
    </div>

    <div
      class="mt-4 flex flex-wrap items-center gap-x-8 gap-y-2 rounded-card border border-line bg-surface px-5 py-3 shadow-card"
    >
      <div class="flex items-baseline gap-1.5">
        <span class="font-ledger text-metric font-semibold leading-none tabular-nums text-ink">
          {{ summary?.detectable ?? 0 }}/{{ summary?.accounts ?? 0 }}
        </span>
        <span class="text-caption text-muted">{{ t("activity.statAccounts") }}</span>
      </div>
      <button
        type="button"
        class="group flex items-baseline gap-1.5 rounded text-left transition-opacity disabled:cursor-default disabled:opacity-100"
        :class="actionable ? 'hover:opacity-80' : ''"
        :disabled="!actionable"
        :title="actionable ? t('activity.statActionableHint', { count: actionable }) : undefined"
        @click="showActionableItems"
      >
        <span
          class="font-ledger text-metric font-semibold leading-none tabular-nums"
          :class="actionable ? 'text-warn' : 'text-ink'"
        >
          {{ actionable }}
        </span>
        <span class="text-caption text-muted" :class="actionable ? 'group-hover:text-warn' : ''">
          {{ t("activity.statActionable") }}
        </span>
        <ChevronDown v-if="actionable" :size="11" class="shrink-0 -rotate-90 text-muted" />
      </button>
      <div class="flex items-baseline gap-1.5">
        <span class="font-ledger text-metric font-semibold leading-none tabular-nums text-ink">
          {{ summary?.done ?? 0 }}
        </span>
        <span class="text-caption text-muted">{{ t("activity.stateDone") }}</span>
      </div>
      <div class="flex items-baseline gap-1.5">
        <span class="font-ledger text-metric font-semibold leading-none tabular-nums text-ink">
          {{ completion.done }}/{{ completion.total }}
        </span>
        <span class="text-caption text-muted">{{ t("activity.statCompletion") }}</span>
      </div>
      <div class="flex items-baseline gap-1.5">
        <span class="font-ledger text-metric font-semibold leading-none tabular-nums text-ink">
          {{ summary?.manual ?? 0 }}
        </span>
        <span class="text-caption text-muted">{{ t("activity.statManual") }}</span>
      </div>
      <span class="ml-auto text-caption text-muted">
        {{ t("activity.scopeSummary", { accounts: visibleAccounts.length, items: totalEntries }) }}
        <template v-if="detecting">{{ t("activity.detectingSuffix") }}</template>
      </span>
    </div>

    <!--
      自动执行：把「一键执行」交给计划任务，每天定点跑一次。
      读写的是设置页同一份 schedules.json，不在这里另开一套开关。
    -->
    <div
      v-if="autoSchedule"
      class="mt-3 flex flex-wrap items-center gap-x-3 gap-y-1.5 rounded-card border border-line bg-surface px-4 py-2 shadow-card"
    >
      <label class="inline-flex cursor-pointer items-center gap-2 text-body-sm">
        <input
          type="checkbox"
          class="size-3.5 accent-brand"
          :checked="autoSchedule.enabled"
          :disabled="autoBusy"
          @change="(event) => toggleAutoRun(event.target as HTMLInputElement)"
        />
        <span class="font-medium text-ink">{{ t("activity.autoTitle") }}</span>
      </label>
      <span class="text-caption text-muted">
        <template v-if="autoSchedule.enabled">
          {{
            t("activity.autoOnHint", {
              times: autoTimes,
              next: autoSchedule.nextRunAt ? formatClock(autoSchedule.nextRunAt) : t("common.unknown"),
            })
          }}
          <template v-if="autoSchedule.lastRunAt">
            ·
            {{
              t("activity.autoLastRun", {
                time: formatTime(autoSchedule.lastRunAt),
                jitter: autoSchedule.jitterMinutes,
              })
            }}
          </template>
        </template>
        <template v-else>
          {{ t("activity.autoOffHint", { times: autoTimes }) }}
        </template>
      </span>
      <button
        type="button"
        class="ml-auto text-caption text-muted transition-colors hover:text-brand"
        @click="openSchedules"
      >
        {{ t("activity.autoSettings") }}
      </button>
    </div>

    <div class="mt-4 flex flex-wrap items-center gap-3">
      <SegmentedControl
        :model-value="tab"
        :options="TAB_OPTIONS"
        :label="t('activity.tabsLabel')"
        @update:model-value="(value) => setTab(value as Tab)"
      />
      <span v-if="tab === 'official'" class="text-caption text-muted">
        {{ t("activity.officialTabHint") }}
      </span>
    </div>

    <div
      v-if="error"
      class="mt-3 rounded-card border border-danger/30 bg-danger-soft px-5 py-3 text-body-sm text-danger"
    >
      {{ t("activity.detectFailed", { message: error }) }}
    </div>

    <!-- 目录版本提示：只提醒「上次执行用的目录和现在不同」，不进失败率 -->
    <div
      v-if="catalogVersion?.changed && !error"
      class="mt-3 flex flex-wrap items-center gap-x-2 gap-y-1 rounded-card border border-warn/30 bg-warn-soft px-5 py-2.5 text-body-sm text-warn"
    >
      <AlertTriangle :size="14" :stroke-width="1.9" />
      <span>
        {{
          t("activity.catalogChanged", {
            current: catalogVersion.current,
            lastSeen: catalogVersion.lastSeen ?? t("common.unknown"),
          })
        }}
      </span>
    </div>

    <template v-if="tab === 'official'">
      <OfficialActivitiesPanel
        class="mt-3"
        :campaigns="campaigns"
        :accounts="pool"
        :catalog="catalogMeta"
        :detected-at="detectedAt"
        :runs="runs"
        :busy="busy"
        :running="running"
        :running-key="activeRunningKey"
        :initial-campaign="initialCampaign"
        @refresh="load(true)"
        @select="selectCampaign"
        @run="(accountIds, keys) => execute(accountIds, keys)"
      />
    </template>

    <template v-else>
      <div class="mt-3 flex flex-wrap items-center gap-3">
      <div class="flex items-center gap-1 rounded-control border border-line bg-surface p-1">
        <button
          v-for="option in [
            { key: 'all', label: t('activity.filterAll') },
            { key: 'workbuddy', label: 'WorkBuddy' },
            { key: 'trae', label: 'Trae' },
          ]"
          :key="option.key"
          type="button"
          class="rounded-control px-2.5 py-1 text-body-sm transition-colors"
          :class="
            platformFilter === option.key
              ? 'bg-line-soft text-ink'
              : 'text-muted hover:text-ink-soft'
          "
          @click="platformFilter = option.key as 'all' | 'workbuddy' | 'trae'"
        >
          {{ option.label }}
        </button>
      </div>
      <label class="inline-flex cursor-pointer items-center gap-1.5 text-body-sm text-muted">
        <input v-model="hideDone" type="checkbox" class="size-3.5 accent-brand" />
        {{ t("activity.filterHideDone") }}
      </label>
      <SelectMenu
        v-model="refreshSeconds"
        :options="refreshOptions"
        :title="t('activity.refreshInterval')"
        size="sm"
        class="w-[128px]"
      />
      <span class="text-caption text-muted">{{ t("activity.cachedSuffix") }}</span>
      <button
        type="button"
        class="ml-auto inline-flex items-center gap-1.5 rounded-control border px-3 py-1.5 text-body-sm transition-colors disabled:opacity-60"
        :class="
          failedToday
            ? 'border-warn/40 bg-warn-soft text-warn hover:border-warn/60'
            : 'border-line bg-surface text-ink-soft hover:border-line-strong hover:text-ink'
        "
        :disabled="rerunBusy || busy || running"
        :title="t('activity.rerunHint')"
        @click="rerunFailed"
      >
        <Loader2 v-if="rerunBusy" :size="13" :stroke-width="1.9" class="animate-spin" />
        <RotateCcw v-else :size="13" :stroke-width="1.9" />
        {{
          rerunBusy
            ? t("activity.rerunBusy")
            : failedToday
              ? t("activity.rerunCount", { count: failedToday })
              : t("activity.rerun")
        }}
      </button>
    </div>

    <!--
      今日失败清单：只把「失败 N 项」摊开成可勾选的明细。
      明细与补跑接口同一份判定，勾哪条就只跑哪条；不打上游的项不会出现在这里。
    -->
    <div
      v-if="failures.length"
      class="mt-3 overflow-hidden rounded-card border border-warn/30 bg-surface shadow-card"
    >
      <div class="flex flex-wrap items-center gap-2 px-4 py-2.5">
        <button
          type="button"
          class="inline-flex items-center gap-1.5 text-body-sm font-medium text-ink"
          :aria-expanded="failOpen"
          @click="failOpen = !failOpen"
        >
          <ChevronDown
            :size="14"
            :stroke-width="2"
            class="text-muted transition-transform"
            :class="failOpen ? '' : '-rotate-90'"
          />
          {{ t("activity.failures.title", { count: failures.length }) }}
        </button>
        <span class="hidden text-caption text-muted sm:inline">
          {{ t("activity.failures.hint") }}
        </span>
        <div class="ml-auto flex items-center gap-2.5">
          <button
            v-if="failOpen"
            type="button"
            class="text-caption text-muted transition-colors hover:text-ink"
            @click="toggleAllFailures"
          >
            {{
              shownFailures.every((item) => failedSelected.has(failureId(item)))
                ? t("activity.failures.clear")
                : t("activity.failures.selectAll")
            }}
          </button>
          <button
            type="button"
            class="inline-flex items-center gap-1.5 rounded-control border border-warn/40 bg-warn-soft px-3 py-1.5 text-caption font-medium text-warn transition-colors hover:border-warn/60 disabled:opacity-60"
            :disabled="rerunBusy || busy || running"
            @click="rerunSelected"
          >
            <Loader2 v-if="rerunBusy" :size="12" class="animate-spin" />
            <RotateCcw v-else :size="12" :stroke-width="1.9" />
            {{
              failedSelected.size
                ? t("activity.failures.rerunSelected", { count: failedSelected.size })
                : failureReasonFilter === "all"
                  ? t("activity.failures.rerunAll")
                  : t("activity.failures.rerunGroup", { count: shownFailures.length })
            }}
          </button>
        </div>
      </div>

      <!-- 按失败类型聚合：凭据类重跑不会好，先重登；网络类才值得再试一次 -->
      <div
        v-if="failOpen && failureReasonChips.length > 1"
        class="flex flex-wrap items-center gap-1.5 border-t border-line-soft px-4 py-2"
      >
        <button
          type="button"
          class="rounded-full border px-2.5 py-0.5 text-caption transition-colors"
          :class="
            failureReasonFilter === 'all'
              ? 'border-warn/40 bg-warn-soft text-warn'
              : 'border-line bg-surface text-muted hover:text-ink'
          "
          @click="failureReasonFilter = 'all'"
        >
          {{ t("activity.failures.allReasons", { count: failures.length }) }}
        </button>
        <button
          v-for="chip in failureReasonChips"
          :key="chip.reason"
          type="button"
          class="rounded-full border px-2.5 py-0.5 text-caption transition-colors"
          :class="
            failureReasonFilter === chip.reason
              ? 'border-warn/40 bg-warn-soft text-warn'
              : 'border-line bg-surface text-muted hover:text-ink'
          "
          @click="failureReasonFilter = chip.reason"
        >
          {{ t(FAILURE_REASON_LABEL[chip.reason]) }} {{ chip.count }}
        </button>
        <span class="ml-auto text-caption text-muted">
          {{ t(FAILURE_REASON_HINT[failureReasonFilter]) }}
        </span>
      </div>

      <ul
        v-if="failOpen"
        class="max-h-[300px] divide-y divide-line-soft overflow-y-auto border-t border-line-soft"
      >
        <li
          v-for="item in shownFailures"
          :key="failureId(item)"
          class="flex items-start gap-2 px-4 py-2 text-body-sm"
        >
          <input
            type="checkbox"
            class="mt-1 size-3.5 shrink-0 accent-brand"
            :checked="failedSelected.has(failureId(item))"
            :aria-label="t('activity.failures.pick', { title: item.title, name: item.displayName })"
            @change="toggleFailure(item)"
          />
          <div class="min-w-0 flex-1">
            <div class="flex flex-wrap items-baseline gap-x-2 gap-y-0.5">
              <span class="font-medium text-ink">{{ item.title }}</span>
              <span class="text-caption text-muted">{{ item.displayName }}</span>
              <span
                class="rounded-full border border-line px-1.5 py-px text-micro text-muted"
              >
                {{ t(FAILURE_REASON_LABEL[item.reason]) }}
              </span>
              <span v-if="item.at" class="text-caption text-muted">{{ formatTime(item.at) }}</span>
            </div>
            <p class="mt-0.5 break-words text-caption text-danger">
              {{ item.message || t("activity.failures.unknownReason") }}
            </p>
          </div>
          <button
            type="button"
            class="shrink-0 rounded-control px-1.5 py-0.5 text-caption text-muted transition-colors hover:bg-warn-soft hover:text-warn disabled:opacity-50"
            :disabled="rerunBusy || busy || running"
            @click="rerunOne(item)"
          >
            {{ t("activity.failures.rerunOne") }}
          </button>
        </li>
      </ul>
    </div>

    <!-- 只有一张卡不等于加载失败：Trae 侧目前确实只有签到可自动化 -->
    <p v-if="platformFilter === 'trae'" class="mt-2 text-caption text-muted">
      {{ t("activity.traeScopeNote") }}
    </p>

    <!-- 按账号执行：勾选几个号只跑这些号，不动其余账号 -->
    <div
      v-if="automatableAccounts.length"
      class="mt-3 flex flex-wrap items-center gap-2 rounded-card border border-line bg-surface px-4 py-3 shadow-card"
    >
      <span class="text-caption text-muted">{{ t("activity.selectAccounts") }}</span>
      <button
        v-for="item in automatableAccounts"
        :key="item.id"
        type="button"
        class="inline-flex items-center gap-1 rounded-control border px-2 py-[3px] text-caption transition-colors"
        :class="
          selectedAccountIds.has(item.id)
            ? 'border-brand/40 bg-brand-soft text-brand-dark'
            : 'border-line bg-surface text-ink-soft hover:border-line-strong'
        "
        @click="toggleAccount(item.id)"
      >
        <span class="max-w-[140px] truncate">{{ item.displayName }}</span>
        <span class="tabular-nums opacity-70">{{ accountActionables.get(item.id) }}</span>
      </button>
      <button
        type="button"
        class="text-caption text-muted transition-colors hover:text-ink"
        @click="selectAllAutomatable"
      >
        {{ t("activity.selectAllAutomatable") }}
      </button>
      <button
        type="button"
        class="text-caption text-muted transition-colors hover:text-ink"
        @click="selectedAccountIds = new Set()"
      >
        {{ t("accounts.clearSelection") }}
      </button>
      <span class="ml-auto text-caption text-muted">
        {{ t("activity.selectedAccounts", selectedTotals) }}
      </span>
      <button
        type="button"
        class="inline-flex items-center gap-1 rounded-control bg-brand px-3 py-1.5 text-caption font-medium text-white transition-colors hover:bg-brand-dark disabled:opacity-40"
        :disabled="!selectedTotals.items || running"
        @click="runSelectedAccounts"
      >
        <Loader2 v-if="running" :size="12" class="animate-spin" />
        <Wand2 v-else :size="12" :stroke-width="1.9" />
        {{ t("activity.runSelected") }}
      </button>
    </div>

    <RunReportPanel
      v-if="runReportView"
      :report="runReportView"
      :busy="running || busy"
      class="mt-3"
      @close="runReport = null"
      @retry="runTargets([$event])"
    />

    <div v-if="!visibleAccounts.length" class="mt-4">
      <SectionCard>
        <div class="py-8 text-center text-body text-muted">
          {{ t("activity.noAccounts") }}
        </div>
      </SectionCard>
    </div>

    <div v-else-if="!activityGroups.length" class="mt-4">
      <SectionCard>
        <div class="flex items-center justify-center gap-2 py-8 text-body text-ink-soft">
          <CheckCircle2 :size="16" class="text-brand" />
          {{ t("activity.toastNothingToRun") }}
        </div>
      </SectionCard>
    </div>

    <SectionCard v-else class="mt-4" flush>
      <article
        v-for="group in activityGroups"
        :key="group.key"
        class="border-b border-line-soft last:border-b-0"
      >
        <div class="flex items-start gap-3 px-5 pt-3 pb-2">
          <div class="min-w-0 flex-1">
            <div class="flex flex-wrap items-center gap-x-2 gap-y-1">
              <span class="text-body font-medium text-ink">{{ group.title }}</span>
              <span
                class="rounded-full border border-line px-1.5 py-[1px] text-micro leading-tight text-muted"
              >
                {{ groupLabel(group.group) }}
              </span>
              <span class="text-caption text-muted">
                {{ PLATFORM_LABEL[group.platform] ?? group.platform }}
              </span>
              <StatusPill v-if="!group.automatable" tone="neutral">
                {{ t("activity.statManual") }}
              </StatusPill>
            </div>
            <p class="mt-0.5 truncate text-caption text-muted" :title="group.subtitle">
              {{ group.subtitle }}
            </p>
          </div>

          <div class="flex shrink-0 items-center gap-2">
            <div class="flex flex-col items-end gap-1">
              <div class="text-body-sm font-medium tabular-nums text-ink-soft">
                {{ completionText(group) }}
              </div>
              <div class="h-[3px] w-[88px] overflow-hidden rounded-full bg-line-soft">
                <div
                  class="h-full rounded-full transition-[width] duration-500"
                  :class="group.todo ? BAR_CLASS.todo : BAR_CLASS.done"
                  :style="{ width: `${donePercent(group)}%` }"
                />
              </div>
              <div v-if="group.todo" class="text-caption font-medium text-warn">
                {{ t("activity.todoCount", { count: group.todo }) }}
              </div>
              <div v-else-if="group.unavailable" class="text-caption text-danger">
                {{ t("activity.notQueryable") }} {{ group.unavailable }}
              </div>
            </div>
            <button
              v-if="group.todo"
              type="button"
              class="inline-flex items-center gap-1 rounded-control border border-line px-2.5 py-1.5 text-caption text-ink-soft transition-colors hover:border-line-strong hover:text-ink disabled:opacity-50"
              :disabled="running"
              :title="t('activity.runThisAccountHint')"
              @click="
                execute(
                  group.entries.filter((entry) => entry.actionable).map((entry) => entry.accountId),
                )
              "
            >
              <Wand2 :size="12" :stroke-width="1.9" />
              {{ t("activity.run", { count: group.todo }) }}
            </button>
            <button
              type="button"
              class="inline-flex items-center gap-0.5 rounded-control px-1.5 py-1.5 text-caption text-muted transition-colors hover:text-ink"
              :title="expanded.has(group.key) ? t('activity.hide') : t('activity.expandDetail')"
              @click="toggleDetail(group.key)"
            >
              {{ expanded.has(group.key) ? t("activity.hide") : t("activity.expandDetail") }}
              <ChevronDown
                :size="12"
                class="transition-transform"
                :class="expanded.has(group.key) ? 'rotate-180' : ''"
              />
            </button>
          </div>
        </div>

        <div class="flex flex-wrap gap-1.5 px-5 pt-1 pb-3">
          <span
            v-for="entry in group.entries"
            :key="`${group.key}-${entry.accountId}`"
            class="inline-flex max-w-[180px] items-center gap-1 rounded-control border px-2 py-[3px] text-caption leading-tight"
            :class="CHIP_CLASS[entry.state]"
            :title="`${entry.name} · ${t(STATE_TEXT[entry.state])}${
              entry.progressText ? ` · ${entry.progressText}` : ''
            }${entry.manualReason ? ` · ${entry.manualReason}` : ''}`"
          >
            <component :is="STATE_ICON[entry.state]" :size="10" :stroke-width="2.2" class="shrink-0" />
            <span class="truncate">{{ entry.name }}</span>
            <Loader2
              v-if="running && runningTargets.has(entry.accountId) && entry.actionable"
              :size="9"
              class="shrink-0 animate-spin"
            />
            <span v-else-if="entry.state === 'done'" class="shrink-0 opacity-70">100%</span>
            <span v-else-if="entry.percent > 0" class="shrink-0 opacity-70 tabular-nums">
              {{ entry.percent }}%
            </span>
          </span>
        </div>

        <div v-if="expanded.has(group.key)" class="border-t border-line-soft px-5 py-3">
          <p class="text-caption leading-relaxed text-muted">{{ group.description }}</p>
          <div class="mt-2 grid gap-1.5 sm:grid-cols-2">
            <div
              v-for="entry in group.entries.filter((row) => row.state !== 'done' && row.state !== 'undetected')"
              :key="`detail-${group.key}-${entry.accountId}`"
              class="rounded-control border border-line-soft bg-canvas/60 px-2.5 py-2 text-caption"
            >
              <div class="flex items-center gap-1.5">
                <component :is="STATE_ICON[entry.state]" :size="11" class="shrink-0" />
                <span class="truncate font-medium text-ink-soft">{{ entry.name }}</span>
                <span class="ml-auto shrink-0 text-muted">{{ t(STATE_TEXT[entry.state]) }}</span>
              </div>
              <div v-if="entry.progressText" class="mt-0.5 text-muted">{{ entry.progressText }}</div>
              <div v-if="entry.note" class="mt-0.5 leading-relaxed text-muted">{{ entry.note }}</div>
              <div v-if="entry.state === 'unavailable'" class="mt-0.5 text-danger">
                {{ t("activity.notFoundWarning") }}
              </div>
              <div v-if="entry.rewardText" class="mt-0.5 text-ink-soft">{{ entry.rewardText }}</div>
              <div v-else-if="entry.rewardHint" class="mt-0.5 text-muted">{{ entry.rewardHint }}</div>
              <div v-if="entry.period" class="mt-0.5 text-muted">{{ entry.period }}</div>
              <div
                v-if="!group.automatable && entry.manualTasks.length"
                class="mt-1 space-y-0.5 border-t border-line-soft pt-1"
              >
                <div class="text-muted">{{ t("activity.manualGuideTitle") }}</div>
                <div
                  v-for="task in entry.manualTasks"
                  :key="task.code"
                  class="flex items-start gap-1 text-muted"
                >
                  <span class="mt-[4px] size-1 shrink-0 rounded-full bg-warn" />
                  <div class="min-w-0 flex-1">
                    <button
                      v-if="task.jumpUrl"
                      type="button"
                      class="text-left text-ink-soft hover:text-brand hover:underline"
                      :title="task.desc || task.title"
                      @click="openInAppWindow(task.jumpUrl, task.title)"
                    >
                      {{ task.title }}
                      <ExternalLink :size="8" :stroke-width="2" class="inline align-baseline" />
                    </button>
                    <span v-else :title="task.desc">{{ task.title }}</span>
                    <div class="mt-0.5 leading-relaxed text-muted">{{ manualGuide(task.category) }}</div>
                  </div>
                </div>
                <button
                  type="button"
                  class="mt-1 inline-flex items-center gap-0.5 text-brand hover:underline disabled:opacity-60"
                  :disabled="busy"
                  @click="recheck"
                >
                  <RefreshCw :size="9" :stroke-width="2" :class="busy ? 'animate-spin' : ''" />
                  {{ t("activity.recheck") }}
                </button>
              </div>
              <div v-else-if="!group.automatable" class="mt-0.5 text-muted">
                {{ entry.manualReason || t("activity.manualFallback") }}
              </div>
              <button
                v-if="entry.jumpUrl && !entry.manualTasks.length"
                type="button"
                class="mt-1 inline-flex items-center gap-0.5 text-brand hover:underline"
                @click="openInAppWindow(entry.jumpUrl, group.title)"
              >
                {{ t("activity.openInClient") }}
                <ExternalLink :size="9" :stroke-width="2" />
              </button>
            </div>
          </div>
        </div>
      </article>
    </SectionCard>
    </template>

    <ConfirmDialog
      :open="pendingRun !== null"
      :title="t('activity.noticeTitle')"
      :message="noticeMessage"
      :confirm-text="t('activity.noticeConfirm')"
      @confirm="confirmNotice"
      @cancel="cancelNotice"
    />
  </div>
</template>
