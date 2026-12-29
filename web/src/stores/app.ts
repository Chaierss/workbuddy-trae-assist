import { computed, ref } from "vue";
import { t } from "../lib/i18n";
import {
  api,
  type Account,
  type ActivityBrief,
  type ActivityCampaign,
  type ActivityCatalog,
  type ActivityCatalogEntry,
  type ActivityCatalogVersion,
  type ActivityPulse,
  type ActivityRun,
  type ActivityToday,
  type ClientDetection,
  type ClientHost,
  type CredentialHealth,
  type CreditInfo,
  type Detection,
  type HealthInfo,
  type OverviewPulse,
  type PoolInsight,
  type PoolInsightAccount,
  type Preferences,
  type PreferencesPatch,
  type ScopeInfo,
} from "../api";

/**
 * 轻量全局状态：单例 ref + 显式刷新函数。
 * 账号号池是**合并**的（一张表，平台在 account.platform 里），
 * 但「客户端检测」与「备份」仍是平台相关的（各自有进程与登录态目录）。
 * 因此保留一个「当前客户端」概念，只驱动检测/备份，不再切账号列表。
 */
export const scope = ref("workbuddy-cn");
export const scopes = ref<ScopeInfo[]>([]);
export const detection = ref<Detection | null>(null);
export const clientDetections = ref<ClientDetection[]>([]);
/** 本机宿主：`desktop=false` 即服务端部署，切号 / 客户端同步按不可用处理。 */
export const clientHost = ref<ClientHost | null>(null);
export const accounts = ref<Account[]>([]);
export const credits = ref<Record<string, CreditInfo>>({});
export const creditsLoading = ref(false);
export const health = ref<HealthInfo | null>(null);
export const loading = ref(false);

// ---------- 主题 ----------

/** 浅色 / 深色 / 跟随系统。只改样式变量，不参与任何业务逻辑。 */
export type ThemeMode = "light" | "dark" | "system";

const THEME_STORAGE_KEY = "chaierww.theme";

function readStoredTheme(): ThemeMode {
  const raw = localStorage.getItem(THEME_STORAGE_KEY);
  return raw === "light" || raw === "dark" ? raw : "system";
}

export const theme = ref<ThemeMode>(readStoredTheme());

const prefersDark = window.matchMedia("(prefers-color-scheme: dark)");

/** system 时听系统的，其余模式直接给出定值。 */
export function resolvedTheme(mode: ThemeMode = theme.value): "light" | "dark" {
  if (mode !== "system") return mode;
  return prefersDark.matches ? "dark" : "light";
}

export function applyTheme(): void {
  document.documentElement.dataset.theme = resolvedTheme();
}

export function setTheme(next: ThemeMode): void {
  theme.value = next;
  localStorage.setItem(THEME_STORAGE_KEY, next);
  applyTheme();
}

// 系统主题变化只在「跟随系统」时生效；本文件在 main.ts 之前被导入，
// 所以这里落一次就能保证首屏颜色与 localStorage 一致。
prefersDark.addEventListener("change", () => {
  if (theme.value === "system") applyTheme();
});
applyTheme();

// ---------- 作用域写进 URL ----------

/** 与 router.ts 里 alias 一一对应：只有这些目的地带 `/s/<scope>` 前缀。 */
export const SCOPED_DESTINATIONS = [
  "/accounts",
  "/activity",
  "/usage",
  "/gateway",
];

/** 目的地的规范地址；不在名单里的路径原样返回（概览 / 设置不分作用域）。 */
export function scopedPath(path: string, key: string = scope.value): string {
  return SCOPED_DESTINATIONS.includes(path) ? `/s/${key}${path}` : path;
}

export function isImplementedScope(key: string): boolean {
  return scopes.value.some((item) => item.key === key && item.implemented);
}

export const accountCount = computed(() => accounts.value.length);

/** 侧栏活动角标：有可执行项的活动个数（不是账号数，避免和号池徽标重复）。 */
export const activityActionable = ref(0);

/** 侧栏健康角标：未确认（open）的事件数。打开健康中心或确认后应立即回落。 */
export const healthUnhandled = ref(0);

/**
 * 近 24 小时自动处置次数：和健康角标同一次请求返回，健康页摘要直接复用，
 * 不额外打一次接口。读不到就是 null，摘要不渲染，不编 0。
 */
export const healthAutoStats = ref<{
  ok24h: number;
  failed24h: number;
  lastAt: string | null;
} | null>(null);

export function loadHealthBadge(): Promise<void> {
  return once("healthBadge", async () => {
    try {
      const data = await api.healthEvents("active", 1);
      healthUnhandled.value = data.summary.unhandled;
      healthAutoStats.value = data.summary.auto ?? null;
    } catch {
      // 角标取不到就不亮，不影响主界面。
      healthUnhandled.value = 0;
      healthAutoStats.value = null;
    }
  });
}

/**
 * 活动角标的唯一口径：有可执行项的活动个数。
 * 活动页执行完会直接用它回写，不必再打一次 overview 接口。
 */
export function setActivityActionable(campaigns: ActivityCampaign[]): void {
  activityActionable.value = campaigns.filter((item) => item.actionable > 0).length;
}

/**
 * 用活动页刚拿到的检测结果回写速览。
 *
 * 之所以要回写：侧栏「今日活动 19/43 · 待做 6」读的是 `activityPulse`，
 * 以前活动页执行完只更新了页面内的数字，侧栏会一直停在执行前的值，看起来
 * 像「执行了还有待做」。这里只覆盖活动相关的六个字段，积分 / 网关等保持不变。
 */
export function applyActivityPulse(pulse: ActivityPulse | null | undefined): void {
  if (!pulse || !activityPulse.value) return;
  activityPulse.value = { ...activityPulse.value, ...pulse };
}

/**
 * 今日速览：和活动角标同一次请求返回，号池「今日待做」直接复用，
 * 不再单独打一次 overview 接口，也避免两处数字各算一遍。
 */
export const activityPulse = ref<OverviewPulse | null>(null);

/**
 * 每个账号的活动余量：和角标、今日速览来自同一次 overview 请求。
 * 号池卡片直接读这里，不再单独请求 `/api/activities`，同一份检测只拉一次。
 */
export const activityBriefs = ref<Record<string, ActivityBrief>>({});

export function loadActivityActionable(): Promise<void> {
  return once("activityActionable", async () => {
    try {
      const data = await api.overviewActionables();
      setActivityActionable(data.campaigns ?? []);
      activityPulse.value = data.pulse ?? null;
      activityBriefs.value = data.activityBriefs ?? {};
    } catch {
      // 角标是辅助信息，取不到就不亮，不影响主界面。
      activityActionable.value = 0;
      activityPulse.value = null;
      activityBriefs.value = {};
    }
  });
}

// ---------- 活动执行流水 ----------
//
// 活动页与任务中心抽屉看的是同一份流水：30 秒内重复打开不再各打一次接口，
// 执行 / 重跑后传 force=true 立即回读最新结果。

export const activityRuns = ref<ActivityRun[]>([]);
export const activityToday = ref<ActivityToday | null>(null);
let activityRunsAt = 0;
let activityTodayAt = 0;

function fresh(at: number): boolean {
  return at > 0 && Date.now() - at < 30_000;
}

export function loadActivityRuns(force = false): Promise<ActivityRun[]> {
  if (!force && fresh(activityRunsAt)) return Promise.resolve(activityRuns.value);
  return once("activityRuns", async () => {
    const data = await api.activityRuns(7, 200);
    activityRuns.value = data.runs;
    activityRunsAt = Date.now();
    return activityRuns.value;
  });
}

export function loadActivityToday(force = false): Promise<ActivityToday> {
  if (!force && activityToday.value && fresh(activityTodayAt)) {
    return Promise.resolve(activityToday.value);
  }
  return once("activityToday", async () => {
    const data = await api.activityToday();
    activityToday.value = data;
    activityTodayAt = Date.now();
    return data;
  });
}

// ---------- 活动目录 ----------
//
// 活动页与计划任务的「可执行活动」选择器读同一份目录；目录很少变，
// 但没必要在每次切页时重拉一次，这里只保留一份。

export const activityCatalog = ref<ActivityCatalogEntry[]>([]);
export const activityCatalogMeta = ref<ActivityCatalog | null>(null);
export const activityCatalogVersion = ref<ActivityCatalogVersion | null>(null);
let activityCatalogAt = 0;
let activityCatalogVersionAt = 0;

export function loadActivityCatalog(force = false): Promise<ActivityCatalog> {
  if (
    !force &&
    activityCatalog.value.length &&
    activityCatalogMeta.value &&
    Date.now() - activityCatalogAt < 5 * 60_000
  ) {
    return Promise.resolve(activityCatalogMeta.value);
  }
  return once("activityCatalog", async () => {
    const data = await api.activityCatalog();
    activityCatalog.value = data.entries;
    activityCatalogMeta.value = data;
    activityCatalogAt = Date.now();
    return data;
  });
}

export function loadActivityCatalogVersion(force = false): Promise<ActivityCatalogVersion> {
  if (!force && activityCatalogVersion.value && Date.now() - activityCatalogVersionAt < 60_000) {
    return Promise.resolve(activityCatalogVersion.value);
  }
  return once("activityCatalogVersion", async () => {
    const data = await api.activityCatalogVersion();
    activityCatalogVersion.value = data;
    activityCatalogVersionAt = Date.now();
    return data;
  });
}

// ---------- 偏好设置 ----------
//
// 偏好被设置页的多个分栏同时读取（外观 / 账号与切换 / 自动化 / 数据与备份 /
// 客户端与环境 / 首启引导）。以前每处各打一次 GET /api/preferences，改一处
// 其它页面也不会同步；现在只从这里读写，一次请求、处处一致。

export const preferences = ref<Preferences | null>(null);

/** 拉取共享偏好；失败照常抛错，旧值保留，由调用方决定是否提示。 */
export function loadPreferences(): Promise<Preferences> {
  return once("preferences", async () => {
    const data = await api.preferences();
    preferences.value = data;
    return data;
  });
}

/** 保存偏好并回写共享状态；失败照常抛错，由调用方提示。 */
export async function savePreferences(patch: PreferencesPatch): Promise<Preferences> {
  const next = await api.savePreferences(patch);
  preferences.value = next;
  return next;
}

const CREDENTIAL_WARN_MS = 7 * 24 * 60 * 60 * 1000;

function credentialExpiryMs(account: Account): number | null {
  if (!account.credentialExpiresAt) return null;
  const ms = new Date(account.credentialExpiresAt).getTime();
  return Number.isFinite(ms) ? ms : null;
}

/**
 * 凭据问题号的唯一口径：状态不可用，或 7 天内到期 / 已过期。
 * 号池健康卡的「凭据问题」与号池筛选都从这里取。
 */
export const credentialIssueAccounts = computed(() => {
  const now = Date.now();
  return accounts.value.filter((item) => {
    if (item.credentialState !== "usable") return true;
    const expiresAt = credentialExpiryMs(item);
    return expiresAt !== null && expiresAt <= now + CREDENTIAL_WARN_MS;
  });
});

export const attentionCount = computed(() => credentialIssueAccounts.value.length);

export const clientRunning = computed(() => detection.value?.running === true);

export const switchBlockedReason = computed(() => {
  if (!detection.value) return t("state.detecting");
  if (!detection.value.installed) {
    // 服务端部署：没有也不该有本机客户端。别把用户引到「去设置装客户端」，
    // 直接说明切号不可用、账号请用扫码或凭据导入。
    if (clientHost.value && !clientHost.value.desktop) return t("state.serverNoClient");
    return t("state.clientMissing");
  }
  return null;
});

/**
 * 切号被挡时的下一步：只说原因用户也不知道怎么办。
 * - 检测中：给「重新检测」，重新拉一次客户端状态；
 * - 未安装：给「去设置 → 环境」，装客户端或改路径。
 */
export const switchBlockedAction = computed<"redetect" | "settings" | null>(() => {
  if (!detection.value) return "redetect";
  // 服务器上没有客户端可装，跳到「设置 → 环境」也解决不了，不给假动作。
  if (clientHost.value && !clientHost.value.desktop) return null;
  if (!detection.value.installed) return "settings";
  return null;
});

export async function loadScopes(): Promise<void> {
  const data = await api.scopes();
  scopes.value = data.scopes;
  const usable = data.scopes.filter((item) => item.implemented);
  if (usable.length && !usable.some((item) => item.key === scope.value)) {
    scope.value = usable[0].key;
  }
}

export async function loadHealth(): Promise<void> {
  health.value = await api.health();
}

export async function loadDetection(): Promise<boolean> {
  try {
    detection.value = await api.detect(scope.value);
    return true;
  } catch {
    detection.value = null;
    return false;
  }
}

/**
 * 请求去重：并发调用共享同一份在途请求，避免启动、进页、后台轮询叠加时
 * 重复打同一接口，也避免先发后到的旧响应覆盖新数据。
 */
const inflight = new Map<string, Promise<unknown>>();

function once<T>(key: string, run: () => Promise<T>): Promise<T> {
  const existing = inflight.get(key) as Promise<T> | undefined;
  if (existing) return existing;
  const task = run().finally(() => {
    if (inflight.get(key) === task) inflight.delete(key);
  });
  inflight.set(key, task);
  return task;
}

/** 号池最近一次同步是否有请求失败：页面据此给出可感知的重试入口。 */
export const syncError = ref(false);

/**
 * 并行刷新一组共享数据：单块失败不影响其它块，失败时保留旧数据并置 syncError。
 */
async function settleLoaders(loaders: Array<() => Promise<unknown>>): Promise<void> {
  const results = await Promise.allSettled(loaders.map((run) => run()));
  syncError.value = results.some((item) => item.status === "rejected");
}

/** 合并检测所有客户端，用于号池页顶部的安装检测状态条。 */
export function loadDetections(): Promise<void> {
  return once("detections", async () => {
    try {
      const data = await api.detectAll();
      clientDetections.value = data.clients;
      clientHost.value = data.host ?? null;
    } catch {
      clientDetections.value = [];
      clientHost.value = null;
    }
  });
}

export function loadAccounts(): Promise<void> {
  // 合并号池：不分平台，一张表拿全。平台归属在 account.platform。
  return once("accounts", async () => {
    const data = await api.mergedAccounts();
    accounts.value = data.accounts;
  });
}

/**
 * 凭据完整性体检：返回全部账号，`gaps` 为空表示这个号凭据完整。
 * 和账号列表放在同一次 refreshAll 里刷新，避免「号池说缺凭据、健康中心没事件」。
 */
export const credentialHealth = ref<CredentialHealth | null>(null);

export function loadCredentialHealth(): Promise<void> {
  return once("credentialHealth", async () => {
    try {
      credentialHealth.value = await api.credentialHealth();
    } catch {
      // 体检失败不影响号池，顶多不显示凭据提示。
      credentialHealth.value = null;
    }
  });
}

// ---------- 号池洞察 ----------
//
// 可调度分 / 额度衰竭预测 / 补号计划 / 到期日历都由后端一次算好：判定与网关选号
// 共用同一套四态，前端不重新算「能不能用」。写操作（改分组 / 合并 / 体检 / 续期 /
// 回滚 / 策略执行）之后统一走 `refreshAll()`，卡片、统计与侧栏角标因此同源刷新，
// 不允许出现「卡片说主力、面板说冷却」这种两套口径。

export const poolInsight = ref<PoolInsight | null>(null);
export const poolInsightStrategy = ref<PoolInsight["strategy"]>("balanced");
export const poolInsightDays = ref<7 | 30 | 90>(30);
export const poolInsightLoading = ref(false);
/** 取不到时的说明；空串表示正常。界面写「暂不可查」，不把失败显示成 0。 */
export const poolInsightError = ref("");

/** 洞察结论按账号索引：卡片分档徽标、按分排序、分档筛选都读这一份。 */
export const poolInsightById = computed<Record<string, PoolInsightAccount>>(() => {
  const map: Record<string, PoolInsightAccount> = {};
  for (const row of poolInsight.value?.accounts ?? []) map[row.accountId] = row;
  return map;
});

/** 拉一次洞察；策略或窗口变化时换 key，避免旧响应盖住新口径。 */
export function loadPoolInsight(): Promise<void> {
  const strategy = poolInsightStrategy.value;
  const days = poolInsightDays.value;
  return once(`poolInsight:${strategy}:${days}`, async () => {
    poolInsightLoading.value = true;
    try {
      const data = await api.poolInsight(strategy, days);
      // 请求期间用户又换了策略：这份结果已经不是当前口径，丢掉。
      if (data.strategy !== poolInsightStrategy.value || days !== poolInsightDays.value) return;
      poolInsight.value = data;
      poolInsightError.value = "";
    } catch (error) {
      // 洞察是辅助视图：失败保留上一份，只标记失败，不清空成「0 个可用」。
      poolInsightError.value = (error as Error).message;
    } finally {
      poolInsightLoading.value = false;
    }
  });
}

/** 积分与到期时间。单独加载：它要发网络请求，失败不应拖垮号池列表。 */export async function loadCredits(refresh = false): Promise<boolean> {
  if (!accounts.value.length) {
    credits.value = {};
    return true;
  }
  creditsLoading.value = true;
  try {
    const data = await api.credits(refresh);
    credits.value = data.credits;
    return true;
  } catch {
    // 查询失败时保留旧值（可能只是网络抖动），不清空以免界面闪成「未知」。
    return false;
  } finally {
    creditsLoading.value = false;
  }
}

/**
 * 号池页每次进入时的轻量同步：只刷号池页直接依赖的共享数据。
 * 健康中心处置完（续期 / 重登）回到号池时，账号凭据状态与体检结论必须重拉，
 * 否则页面还挂着旧结论，看起来「修好了但号池还说有问题」。
 */
export function refreshPool(): Promise<void> {
  return settleLoaders([
    loadAccounts,
    loadCredentialHealth,
    loadHealthBadge,
    loadActivityActionable,
    loadPoolInsight,
  ]);
}

/**
 * 号池数据的「新鲜度」：最近一次成功刷新的时刻（毫秒）与是否正在刷新。
 * 界面用它显示「更新于 HH:MM」，也用它把短时间内重复触发的刷新挡掉。
 */
export const poolRefreshedAt = ref(0);
export const poolRefreshing = ref(false);

/** 自动刷新节流：进页、切回前台、定时轮询三者不要叠成连打上游。 */
const POOL_REFRESH_MIN_GAP = 30 * 1000;

/**
 * 真正去上游问一次「现在是什么状态」：余额、登录态、昵称与头像。
 *
 * 与 `refreshPool` 的区别：那个只重读本地库（切页回来用它最快，零上游请求）；
 * 这个会让后端把余额问一遍、把登录态探一遍、按客户端现状对账资料，所以必须节流。
 */
export async function refreshPoolLive(force = false): Promise<void> {
  if (poolRefreshing.value) return;
  if (!force && Date.now() - poolRefreshedAt.value < POOL_REFRESH_MIN_GAP) return;
  poolRefreshing.value = true;
  try {
    const data = await api.refreshAccounts();
    accounts.value = data.accounts;
    poolRefreshedAt.value = Date.now();
    syncError.value = false;
    await loadCredits();
    await settleLoaders([
      loadCredentialHealth,
      loadHealthBadge,
      loadActivityActionable,
      loadPoolInsight,
    ]);
  } catch {
    // 失败时保留现有列表与旧时间戳：界面显示「上次更新于 …」，不谎报刚更新过。
    syncError.value = true;
  } finally {
    poolRefreshing.value = false;
  }
}

/** 全量刷新。顺序很重要：切换按钮的可用性依赖 detection，必须先拿到。 */
let refreshDepth = 0;

export async function refreshAll(): Promise<void> {
  refreshDepth += 1;
  loading.value = true;
  try {
    await loadDetection();
    await settleLoaders([
      loadDetections,
      loadAccounts,
      loadCredentialHealth,
      loadActivityActionable,
      loadHealthBadge,
      loadPoolInsight,
    ]);
    // 账号列表就绪后再查积分（需要账号 ID 集合）。
    await loadCredits();
  } finally {
    refreshDepth -= 1;
    if (refreshDepth === 0) loading.value = false;
  }
}

export async function changeScope(next: string): Promise<void> {
  scope.value = next;
  detection.value = null;
  // 账号列表是合并的，不随客户端切换清空；只刷新检测与备份。
  await refreshAll();
}
