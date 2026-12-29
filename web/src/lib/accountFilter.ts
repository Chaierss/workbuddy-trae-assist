import type { Account } from "../api";

/**
 * 号池筛选 / 排序的纯函数版本。
 *
 * 抽出来的原因：原来是十几个 `computed` 里连着的 `.filter()`，每次输入关键字都
 * 把整个号池重扫一遍，还要重新拼检索串、重算异常分型。500 个号时一次筛选几十
 * 毫秒，加上卡片渲染就卡手。
 *
 * 这里的做法：
 * 1. 建一次索引（`buildIndex`）：检索串预先拼好小写、异常分型算一次、按平台 /
 *    分组 / 登录态分桶；
 * 2. 筛选先挑桶，再跑谓词 —— 单条件筛选时只碰一个桶；
 * 3. 排序的比较器也只读索引里的预计算字段。
 *
 * 索引随 `accounts` / `credits` 变化重建；关键字、筛选开关、排序方式变化时只重跑
 * `filterAccounts`，不重建索引。
 */

export type AbnormalKind = "loginInvalid" | "loginBlocked" | "relogin" | "paused" | "lowCredits";

export const ABNORMAL_ORDER: AbnormalKind[] = [
  "loginInvalid",
  "loginBlocked",
  "relogin",
  "paused",
  "lowCredits",
];

export type RiskKey =
  | ""
  | "credential"
  | "expiring"
  | "low"
  | "usable"
  | "today"
  | "renew"
  | "relogin";

export type LoginFilter = "" | "valid" | "expiring" | "invalid" | "blocked";
export type SortKey = "recent" | "name" | "credits" | "expiry" | "activity" | "score";
/** 可调度分档筛选：空串 = 不限；其余只留这一档。 */
export type BandFilter = "" | "primary" | "backup" | "watch" | "cooling";

/** 分组筛选里代表「未分组」的哨兵值（与界面下拉一致）。 */
export const GROUP_NONE = "__none__";

/** 续期窗口：6 小时内到期算「该续期了」。 */
const RENEW_WINDOW_MS = 6 * 3600 * 1000;
/** 积分低于这个值算「快用完」（与号池卡片同一阈值）。 */
export const LOW_CREDITS = 100;

export interface CreditsLite {
  available?: boolean;
  credits: number | null;
  expiresAt?: number | null;
  expiringSoon?: boolean;
  error?: string | null;
}

export interface BriefLite {
  automated: number;
  manual: number;
}

export interface FilterContext {
  credits: Record<string, CreditsLite | undefined>;
  briefs: Record<string, BriefLite | undefined>;
  credentialIssueIds: Set<string>;
  /** 可调度分（来自号池洞察）；没拉到时不排序也不筛，不拿 0 冒充。 */
  scores?: Record<string, number | undefined>;
  /** 可调度分档；同上，没拉到就当「不筛」。 */
  bands?: Record<string, string | undefined>;
  /** 判定「6 小时内到期」用的当前时间；由调用方传入，纯函数不自己读时钟。 */
  now: number;
  locale: string;
}

export interface AccountFilterState {
  keyword: string;
  platform: "all" | "workbuddy" | "trae";
  group: string;
  onlyAuto: boolean;
  onlyAbnormal: boolean;
  abnormalKind: AbnormalKind | "";
  login: LoginFilter;
  risk: RiskKey;
  sortBy: SortKey;
  /** 分档筛选：只留可调度分落在这一档的号。 */
  band?: BandFilter;
}

export interface IndexedAccount {
  account: Account;
  /** 预拼好的小写检索串：显示名 / 备注 / 分组 / 外部 id / 平台中英文。 */
  search: string;
  kinds: AbnormalKind[];
  /** 可调度分与分档；洞察没拉到时时 -1 与空串。 */
  score: number;
  band: string;
}

export interface AccountIndex {
  all: IndexedAccount[];
  byPlatform: Map<string, IndexedAccount[]>;
  byGroup: Map<string, IndexedAccount[]>;
  noGroup: IndexedAccount[];
  byLogin: Map<string, IndexedAccount[]>;
}

export function platformLabel(platform: string): string {
  if (platform === "trae") return "Trae";
  if (platform === "workbuddy") return "WorkBuddy";
  return platform;
}

/** 一个号可能同时落进多类（例如设备异常且续期熔断），计数按类分别累加。 */
export function abnormalKinds(account: Account, expiringSoon: boolean): AbnormalKind[] {
  const kinds: AbnormalKind[] = [];
  if (account.loginState === "invalid") kinds.push("loginInvalid");
  if (account.loginState === "blocked") kinds.push("loginBlocked");
  if (account.credentialState === "relogin_required") kinds.push("relogin");
  if (account.credentialAutoPaused) kinds.push("paused");
  if (expiringSoon) kinds.push("lowCredits");
  return kinds;
}

function searchText(account: Account): string {
  return [
    account.displayName,
    account.note,
    account.groupName,
    account.externalId,
    account.platform,
    platformLabel(account.platform),
  ]
    .join(" ")
    .toLowerCase();
}

export function buildIndex(accounts: Account[], ctx: FilterContext): AccountIndex {
  const index: AccountIndex = {
    all: [],
    byPlatform: new Map(),
    byGroup: new Map(),
    noGroup: [],
    byLogin: new Map(),
  };
  for (const account of accounts) {
    const credit = ctx.credits[account.id];
    const entry: IndexedAccount = {
      account,
      search: searchText(account),
      kinds: abnormalKinds(account, credit?.expiringSoon === true),
      score: ctx.scores?.[account.id] ?? -1,
      band: ctx.bands?.[account.id] ?? "",
    };
    index.all.push(entry);

    const platform = account.platform || "";
    const platformBucket = index.byPlatform.get(platform);
    if (platformBucket) platformBucket.push(entry);
    else index.byPlatform.set(platform, [entry]);

    if (account.groupName) {
      const groupBucket = index.byGroup.get(account.groupName);
      if (groupBucket) groupBucket.push(entry);
      else index.byGroup.set(account.groupName, [entry]);
    } else {
      index.noGroup.push(entry);
    }

    const login = account.loginState || "";
    const loginBucket = index.byLogin.get(login);
    if (loginBucket) loginBucket.push(entry);
    else index.byLogin.set(login, [entry]);
  }
  return index;
}

function matchesAbnormal(entry: IndexedAccount, ctx: FilterContext): boolean {
  return (
    entry.kinds.length > 0 ||
    ctx.credentialIssueIds.has(entry.account.id) ||
    ctx.credits[entry.account.id]?.expiringSoon === true
  );
}

function matchesRisk(entry: IndexedAccount, risk: RiskKey, ctx: FilterContext): boolean {
  const account = entry.account;
  const credit = ctx.credits[account.id];
  const brief = ctx.briefs[account.id];
  if (risk === "credential") return ctx.credentialIssueIds.has(account.id);
  if (risk === "usable") return account.credentialState === "usable";
  if (risk === "relogin") return account.credentialState === "relogin_required";
  if (risk === "expiring") return credit?.expiringSoon === true;
  if (risk === "low") {
    if (!credit?.available || credit.error || credit.credits === null || credit.credits === undefined) {
      return false;
    }
    return credit.credits < LOW_CREDITS;
  }
  if (risk === "renew") {
    if (!account.credentialRefreshable || !account.credentialExpiresAt) return false;
    const at = Date.parse(account.credentialExpiresAt);
    if (Number.isNaN(at)) return false;
    const left = at - ctx.now;
    return left > 0 && left <= RENEW_WINDOW_MS;
  }
  if (risk === "today") {
    // 检测结果没拉到时这条筛选等于空集，不误导成「都做完了」。
    if (!brief) return false;
    return brief.automated > 0 || brief.manual > 0;
  }
  return true;
}

function matchesLogin(entry: IndexedAccount, login: LoginFilter): boolean {
  if (!login) return true;
  const state = entry.account.loginState;
  if (login === "blocked") return state === "blocked";
  if (login === "expiring") return state === "expiring";
  if (login === "invalid") return state === "invalid";
  // 「登录正常」包含 24h 内到期：它们仍然可用，只是需要留意。
  return state === "valid" || state === "expiring";
}

function candidates(index: AccountIndex, state: AccountFilterState): IndexedAccount[] {
  // 先挑最能缩量的桶：平台 → 分组 → 登录态；其余条件继续用谓词收。
  if (state.platform !== "all") return index.byPlatform.get(state.platform) ?? [];
  if (state.group === GROUP_NONE) return index.noGroup;
  if (state.group) return index.byGroup.get(state.group) ?? [];
  if (state.login && state.login !== "valid" && state.login !== "expiring") {
    return index.byLogin.get(state.login) ?? [];
  }
  return index.all;
}

function comparator(state: AccountFilterState, ctx: FilterContext) {
  const byName = (a: Account, b: Account) =>
    a.displayName.localeCompare(b.displayName, ctx.locale);
  const todoOf = (account: Account) => {
    const brief = ctx.briefs[account.id];
    return brief ? brief.automated + brief.manual : -1;
  };
  const creditOf = (account: Account) => {
    const credit = ctx.credits[account.id];
    return credit?.available && credit.credits !== null && credit.credits !== undefined
      ? credit.credits
      : -1;
  };
  const expiryOf = (account: Account) => {
    const credit = ctx.credits[account.id];
    return credit?.available && credit.expiresAt ? credit.expiresAt : Number.MAX_SAFE_INTEGER;
  };

  return (a: IndexedAccount, b: IndexedAccount): number => {
    const left = a.account;
    const right = b.account;
    if (state.sortBy === "name") return byName(left, right);
    if (state.sortBy === "score") {
      // 分数降序；没拉到洞察的号（-1）排最后，不混进前列冒充主力。
      const diff = b.score - a.score;
      return diff !== 0 ? diff : byName(left, right);
    }
    if (state.sortBy === "activity") {
      const diff = todoOf(right) - todoOf(left);
      return diff !== 0 ? diff : byName(left, right);
    }
    if (state.sortBy === "credits") return creditOf(right) - creditOf(left);
    if (state.sortBy === "expiry") return expiryOf(left) - expiryOf(right);
    const leftAt = left.lastUsedAt ? Date.parse(left.lastUsedAt) : 0;
    const rightAt = right.lastUsedAt ? Date.parse(right.lastUsedAt) : 0;
    return rightAt - leftAt;
  };
}

/** 一条龙：挑桶 → 谓词 → 排序。返回新的数组，不改索引。 */
export function filterAccounts(
  index: AccountIndex,
  state: AccountFilterState,
  ctx: FilterContext,
): Account[] {
  const keyword = state.keyword.trim().toLowerCase();
  const pool = candidates(index, state);
  const matched = pool.filter((entry) => {
    if (state.band && entry.band !== state.band) return false;
    if (state.onlyAuto && !((ctx.briefs[entry.account.id]?.automated ?? 0) > 0)) return false;
    if (state.onlyAbnormal && !matchesAbnormal(entry, ctx)) return false;
    if (state.abnormalKind && !entry.kinds.includes(state.abnormalKind)) return false;
    if (!matchesLogin(entry, state.login)) return false;
    if (state.risk && !matchesRisk(entry, state.risk, ctx)) return false;
    if (keyword && !entry.search.includes(keyword)) return false;
    return true;
  });
  return matched.sort(comparator(state, ctx)).map((entry) => entry.account);
}
