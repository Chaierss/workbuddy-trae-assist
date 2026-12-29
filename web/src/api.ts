import { localeTag, t } from "./lib/i18n";
import type { OpenApiSpec } from "./lib/openapi";
import { reportRequestResult } from "./lib/healthWatch";

export interface ScopeInfo {
  key: string;
  platform: string;
  region: string;
  label: string;
  implemented: boolean;
}

export interface Account {
  id: string;
  scope: string;
  platform: string;
  externalId: string;
  displayName: string;
  note: string;
  /** 自由文本分组标签；空串 = 未分组。 */
  groupName: string;
  avatarPath: string | null;
  /** 本地缓存头像的地址；平台没给过头像时为 null（卡片显示首字母）。 */
  avatarUrl?: string | null;
  source: string;
  credentialState: "usable" | "unverified" | "relogin_required" | "unknown";
  /** 凭据到期时间（ISO）。客户端信封凭据拿不到过期时间时为 null。 */
  credentialExpiresAt: string | null;
  /** 是否可自动续期：只有扫码来的 oauth_token 且带 refreshToken 才是 true。 */
  credentialRefreshable: boolean;
  /** 凭据绑在另一台设备上：客户端侧续期会失败，只能靠号池续期。 */
  credentialDeviceForeign: boolean;
  /** 上次凭据巡检时间（ISO）；从未巡检过为 null。 */
  credentialCheckedAt: string | null;
  /** 上次成功续期时间（ISO）；失败不更新。 */
  credentialRefreshedAt: string | null;
  /** 上次续期的上游原文（失败时是错误信息），没有为空串。 */
  credentialDetail: string;
  /** 上次失败的上游错误码（如 Trae 的 20101 / 20403），没有为空串。 */
  credentialErrorCode: string;
  /** 自动续期被退避 / 熔断暂停时的下次可重试时间（ISO）；没有为 null。 */
  credentialNextRetryAt: string | null;
  /** 连续认证失败达到 3 次、自动续期已熔断（只能手动恢复）。 */
  credentialAutoPaused: boolean;
  /** 上次巡检前与客户端对账的时间（ISO）；没有为 null。 */
  credentialReconcileAt: string | null;
  /** 对账结论：已更新 / 无需更新 / 客户端未运行 等。 */
  credentialReconcileResult: string;
  /** 登录态：unknown 未探测 / valid 有效 / expiring 24h 内到期 / invalid 失效 / blocked 设备异常。 */
  loginState: "unknown" | "valid" | "expiring" | "invalid" | "blocked";
  /** 上次登录复检时间（ISO）；从未复检为 null。 */
  lastLoginProbeAt: string | null;
  /** 登录复检明细（探测失败原因 / 上游说明），没有为空串。 */
  loginProbeDetail: string;
  lastUsedAt: string | null;
  createdAt: string;
  updatedAt: string;
  deletedAt: string | null;
}

/** 回收站里的一条：软删除的账号 + 后端算好的剩余保留天数。 */
export interface RecycleBinAccount extends Account {
  /** 距 30 天清理还剩几天（后端按 `recycle_days` 算，前端不重复算日期）。 */
  daysLeft: number;
}

/** 一个被彻底删除的账号。`snapshotRemoved` = 本机网页登录态快照是否真的删掉了。 */
export interface PurgedAccountRef {
  id: string;
  displayName: string;
  snapshotRemoved: boolean;
}

/** 批量清空时没删成的一条：`reason` 可直接展示。 */
export interface PurgeFailure {
  id: string;
  displayName: string;
  reason: string;
}

/** 单账号的会话同步状态（账号页徽标 / 设置页行）。 */
export interface SyncAccountStatus {
  accountId: string;
  displayName: string;
  externalId: string;
  enabled: boolean;
  /** idle / capturing / applied / blocked / failed。 */
  state: string;
  /** 已镜像的会话条数（含冲突副本对应条目）。 */
  items: number;
  /** 还没铺进这个账号客户端的条数。 */
  pending: number;
  conflicts: number;
  /** 只有索引、没有正文的会话：正常状态，不当成缺正文。 */
  empty?: number;
  lastCapturedAt: string | null;
  lastAppliedAt: string | null;
  lastError: string;
  /** 是否客户端当前登录的号：只有当前号能立刻落地，别的号要切过去才会落地。 */
  current?: boolean;
}

export interface SyncStatus {
  scope: string;
  supported: { conversations: boolean; webview: boolean };
  totals: {
    accounts: number;
    items: number;
    pending: number;
    conflicts: number;
    empty?: number;
  };
  /** 镜像正文占用的磁盘字节数。 */
  blobBytes: number;
  /** 能不能读到客户端当前登录号；读不到时所有行的 current 都是 false。 */
  currentKnown?: boolean;
  accounts: SyncAccountStatus[];
}

export interface SyncItem {
  stableKey: string;
  title: string;
  workspace: string;
  bytes: number;
  lines: number;
  localCid: string | null;
  capturedAt: string | null;
  appliedAt: string | null;
  conflict: boolean;
  pending: boolean;
}

/** 采集 / 应用 / 冲突解决的结果。`state` 见后端 SyncReport。 */
export interface SyncReport {
  state: string;
  direction: string;
  scope: string;
  accountId: string;
  dryRun: boolean;
  succeeded: boolean;
  backup: string | null;
  error: string | null;
  counts: Record<string, number>;
  plan: Array<{
    action: string;
    stableKey: string;
    title: string;
    workspace: string;
    bytes: number;
  }>;
  errors: Array<Record<string, string>>;
  steps: Array<{ step: string; state: string; detail: string }>;
}

export interface PurgeOneResult {
  ok: boolean;
  accountId: string;
  displayName: string;
  snapshotRemoved: boolean;
  /** 账号已删、但关联数据没清干净时的说明。 */
  warnings: string[];
}

export interface PurgeAllResult {
  purged: number;
  accounts: PurgedAccountRef[];
  failed: PurgeFailure[];
  warnings: string[];
}

/** 单个账号的凭据缺口。只报字段名，界面上据此提示「需要重新扫码」。 */
export interface CredentialGap {
  accountId: string;
  displayName: string;
  scope: string;
  credentialKind: string;
  gaps: string[];
  /** 号池里的凭据状态：usable / unverified / relogin_required / unknown。 */
  credentialState?: string;
  /** 凭据有效期（UTC ISO）。null = 无法解析（信封凭据 / 客户端托管）。 */
  expiresAt?: string | null;
  /** 到期前能否自动续期（有 refreshToken 且为扫码明文）。 */
  refreshable?: boolean;
  expired?: boolean;
  /** 连续认证失败次数；≥3 会熔断自动续期。 */
  probeFailures?: number;
  /** 上次巡检时间（ISO）。 */
  credentialCheckedAt?: string | null;
  /** 上次成功续期时间（ISO）；失败不更新。 */
  credentialRefreshedAt?: string | null;
  /** 上次续期的上游原文（失败时是错误信息）。 */
  probeDetail?: string;
  /** 上次失败的上游错误码（如 Trae 的 20101 / 20403）。 */
  probeErrorCode?: string;
  /** 下次自动重试时间（ISO）；没有退避计划为 null。 */
  nextRetryAt?: string | null;
  /** 凭据健康（无缺口、未过期、不需要重登）。 */
  healthy?: boolean;
  /** 后端给的一句话原因，界面直接展示。 */
  reason?: string;
}

/** 单条凭据巡检历史（只读时间线，不含 token）。 */
export interface CredentialProbeEntry {
  at: string;
  status: string;
  code: string;
  detail: string;
  refreshed: boolean;
  nextRetryAt: string | null;
}

/** 账号时间线里的一条记录：四类来源共用同一份结构。 */
export type TimelineKind = "probe" | "switch" | "activity" | "health";

export interface TimelineEntry {
  id: string;
  kind: TimelineKind;
  at: string;
  /** 后端给的中文标题（与健康事件同口径，界面不再翻译一遍）。 */
  title: string;
  detail: string;
  tone: "ok" | "warn" | "bad" | "info";
  /** 唯一下一步：续期 / 补跑这一项 / 回健康中心；空串表示不需要动作。 */
  action: "" | "renew" | "rerun" | "openHealth";
  payload: {
    key?: string;
    status?: string;
    code?: string;
    severity?: string;
    state?: string;
    direction?: "" | "in" | "out";
    eventId?: string;
    reward?: number | null;
    [key: string]: unknown;
  };
}

export interface AccountTimeline {
  accountId: string;
  items: TimelineEntry[];
  counts: Record<TimelineKind, number>;
  limit: number;
  /** 传回接口即向更早翻页；为空表示到底了。 */
  nextBefore: string | null;
}

/** 一键诊断的单步结论。 */
export interface CredentialDiagnoseStep {
  key: "readable" | "refreshable" | "device" | "expiry" | "backoff" | "verify";
  ok: boolean;
  detail: string;
}

/** 一键诊断结果：六步 + 一句结论 + 一句建议。 */
export interface CredentialDiagnoseResult {
  steps: CredentialDiagnoseStep[];
  conclusion: string;
  suggest: string;
}

/** 一条活动执行流水。 */
export interface ActivityRun {
  accountId: string;
  key: string;
  /** 后端按目录解析出的标题；活动已下架也仍能显示名称。 */
  title: string;
  /** 该活动已结束：流水保留，但不再提供运行。 */
  ended: boolean;
  day: string;
  attempt: number;
  status: string;
  message: string;
  reward: number | null;
  at: string;
}

export interface ActivityRuns {
  since: string;
  runs: ActivityRun[];
}

/**
 * 今日活动成效：把「跳过」按真实原因拆开。
 * done = 已完成/已领取，upstream = 上游暂无，prereq = 缺前置，detect = 读不出状态。
 */
export interface ActivityToday {
  day: string;
  total: number;
  ok: number;
  skipped: number;
  failed: number;
  reward: number;
  reasons: {
    done: number;
    upstream: number;
    prereq: number;
    detect: number;
    other: number;
  };
  accounts: {
    accountId: string;
    displayName: string;
    ok: number;
    skipped: number;
    failed: number;
    done: number;
    reward: number;
  }[];
  byKey: {
    key: string;
    title: string;
    ok: number;
    skipped: number;
    failed: number;
    done: number;
  }[];
  /**
   * 今日可补跑的失败项（后端与 `/activities/rerun` 同一份判定）。
   * `key` 原样回传给补跑接口即可精确重跑这一项。
   */
  failures: ActivityFailure[];
  /** 失败分类计数：前端按类聚合与「补跑这一类」都读它。 */
  failureReasons: Record<ActivityFailureReason, number>;
}

/**
 * 失败分类：只表示「再跑一次有没有用」，不替代原始错误文案。
 * - credential：凭据 / 登录失效，要重登
 * - network：网络、网关、上游边缘节点抖动，值得重试
 * - upstream：活动下线 / 未开放 / 维护，重试无用
 * - business：前置条件、次数不足、风控，重试无用
 * - unknown：没匹配到规则
 */
export type ActivityFailureReason =
  | "credential"
  | "network"
  | "upstream"
  | "business"
  | "unknown";

/** 一条今日失败：账号 + 具体活动 + 失败原因 + 最近一次失败时间。 */
export interface ActivityFailure {
  accountId: string;
  displayName: string;
  /** 流水里的原始 key（连签可能拆成礼包 / 补签等子步骤）。 */
  key: string;
  /** 归并后的父活动 key：按活动分组展示时用它。 */
  groupKey: string;
  title: string;
  message: string;
  reason: ActivityFailureReason;
  at: string;
}

export interface CredentialHealth {
  accounts: CredentialGap[];
  total: number;
  withGaps: number;
}

/** 单个账号的导出物：凭据是解密后的明文，等价于登录态本身。 */
export interface AccountBundleEntry {
  scope: string;
  externalId: string;
  displayName: string;
  note: string;
  /** 用户手工归的分组；v2 导出包才有，老包读到空串。 */
  group?: string;
  /** 最近使用时间；v2 导出包才有，导入时只在本机没有记录时补。 */
  lastUsedAt?: string | null;
  credentialKind: string;
  credential: Record<string, unknown>;
  /** 该账号已知的其它标识（账号融合前后的 uid）：导入端优先用它认亲。 */
  aliases?: string[];
  /** 这份凭据缺 refresh token：导进去照样会在 token 过期后被要求重新登录。 */
  refreshTokenMissing?: boolean;
}

/** `/api/accounts/export` 的产物，可直接下载成 .json 再导回来。 */
export interface AccountBundle {
  format: "chaierww.accounts";
  version: number;
  exportedAt: string;
  accounts: AccountBundleEntry[];
  skipped: number;
}

export interface AccountBundleImportResult {
  total: number;
  imported: number;
  created: number;
  restored: number;
  merged: number;
  failed: number;
  errors: string[];
}

export interface CreditPackage {
  name: string;
  remaining: number;
  total: number | null;
  expiresAt: number | null;
  kind: string;
}

export interface CreditInfo {
  /** false = 该凭据形态查不了（不是 0 积分）。 */
  available: boolean;
  credits: number | null;
  /** 总额度（官方字段）。查不到为 null。 */
  total: number | null;
  /** 最早到期时间（unix 秒）。 */
  expiresAt: number | null;
  expiringSoon: boolean;
  error: string | null;
  updatedAt: string | null;
  /** 订阅 / 套餐档位，如「体验版」「会员 Pro 连续包月」。 */
  subscription: string | null;
  isPaid: boolean | null;
  /** 积分包明细（套餐基础 / 赠送 / 购买 / 会员等）。 */
  packages: CreditPackage[];
}

export type ActivityGroup = "daily" | "seasonal";

/** 官方活动卡片的主题色（前端映射到现有主题 token，不引入新色板）。 */
export type CampaignTheme = "green" | "blue" | "amber" | "violet" | "teal" | "rose";

/** 活动级状态：描述「这个活动对整个号池」的局面，不等同于单账号 state。 */
export type CampaignStatus =
  | "active"
  | "partial"
  | "done"
  | "unavailable"
  | "not_detected"
  | "no_accounts"
  /** 检测到了目录里没有的活动（兜底卡片）。 */
  | "uncatalogued";

/** 与 `lucide-vue-next` 图标名一一对应，由前端映射成组件。 */
export type CampaignIcon =
  | "calendar-check"
  | "sprout"
  | "flame"
  | "plane"
  | "moon"
  | "graduation-cap"
  | "sun";

/** 活动状态。与「能不能自动做」（automatable）是两个维度。 */
export type ActivityState = "done" | "todo" | "in_progress" | "not_started" | "unavailable";

/** 聚合型活动（成长任务）里的一条具体任务，含已领取项。 */
export interface ActivityTaskRow {
  code: string;
  title: string;
  desc: string;
  /** claimed = 已领取；pending = 还没做 / 没领。 */
  status: "claimed" | "pending";
  reward: number | null;
  progressCurrent: number | null;
  progressTarget: number | null;
  progressText: string;
  /** 本工具有对应动作、可以纯接口代做。 */
  automatable: boolean;
  /** 手动族分类；`other` 且不可自动 = 本工具尚未接入该任务。 */
  category?: string;
  jumpUrl?: string;
}

export interface ActivityItem {
  key: string;
  platform: string;
  group: ActivityGroup;
  title: string;
  subtitle: string;
  state: ActivityState;
  automatable: boolean;
  /** 不可自动化时的原因，必须展示给用户。 */
  manualReason: string;
  progressCurrent: number | null;
  progressTarget: number | null;
  progressText: string;
  reward: number | null;
  /** 已格式化好的收益文案；空串表示上游没给数字（不编）。 */
  rewardText: string;
  periodStart: string | null;
  periodEnd: string | null;
  note: string;
  /** 手动项的客户端深链：工具做不了，但可以一键把用户送到页面。 */
  jumpUrl?: string;
  /** 仍需手动完成的条目（标题 / 说明 / 深链 / 手动族分类），逐条列出。 */
  manualTasks?: Array<{
    code: string;
    title: string;
    desc: string;
    jumpUrl: string;
    /** chat / expert / skill / miniapp / sequential / activity / other */
    category?: string;
  }>;
  /** 聚合型活动的完整条目清单（含已领取），明细视图直接渲染。 */
  tasks?: ActivityTaskRow[];
}

export interface ActivityCatalogEntry {
  key: string;
  platform: string;
  group: ActivityGroup;
  title: string;
  subtitle: string;
  description: string;
  rewardHint: string;
  automatable: boolean;
  /** 官方活动展示字段（后端目录版本化维护）。 */
  theme: CampaignTheme;
  icon: CampaignIcon;
  tags: string[];
  rules: string[];
  rewards: string[];
  periodNote: string;
  officialUrl: string;
  officialLabel: string;
  featured: boolean;
  sortOrder: number;
}

/** 活动级聚合：一张官方活动卡片需要的全部数据。 */
export interface ActivityCampaign extends ActivityCatalogEntry {
  accountsTotal: number;
  detectable: number;
  done: number;
  todo: number;
  inProgress: number;
  manual: number;
  unavailable: number;
  notDetected: number;
  /** 可自动且待办/进行中的账号数 —— 「执行本活动」实际能推进的量。 */
  actionable: number;
  allDone: boolean;
  status: CampaignStatus;
  /** 该活动所有账号里最早开始 / 最晚结束的时间。 */
  periodStart: string | null;
  periodEnd: string | null;
  /** 聚合活动（成长任务）拆出的任务卡：指回父活动，卡片上显示小字来源。 */
  parentKey?: string;
  parentTitle?: string;
  /** 任务卡对应的任务码；父活动卡没有这个字段。 */
  taskCode?: string;
  /** 手动族分类；`other` 且不可自动 = 本工具尚未接入该任务。 */
  taskCategory?: string;
}

export interface ActivityCatalog {
  entries: ActivityCatalogEntry[];
  version: string;
  updatedAt: string;
  disclaimer: string;
}

/** 活动趋势里的一天：只统计已落库的执行结论。 */
export interface ActivityHistoryDay {
  day: string;
  ok: number;
  skipped: number;
  failed: number;
  reward: number;
}

export interface ActivityHistorySeries {
  key: string;
  days: ActivityHistoryDay[];
  ok: number;
  skipped: number;
  failed: number;
  reward: number;
}

export interface ActivityHistory {
  days: number;
  since: string;
  until: string;
  series: ActivityHistorySeries[];
}

export interface ActivityRewardDay {
  day: string;
  reward: number;
}

/** 收益总览里的一条 Top 项：账号或活动。 */
export interface ActivityRewardAccount {
  accountId: string;
  displayName: string;
  reward: number;
}

export interface ActivityRewardKey {
  key: string;
  title: string;
  reward: number;
}

/**
 * 活动收益总览。口径只含 `activity_runs.reward`（本工具代做记录），
 * 手动领取与上游直接发放不计入，界面上必须写明。
 */
export interface ActivityRewards {
  since: string;
  until: string;
  days: number;
  total: number;
  today: number;
  /** 连续 days 天，最后一项是今天。 */
  daysSeries: ActivityRewardDay[];
  /** Top 5 账号（收益降序）。 */
  byAccount: ActivityRewardAccount[];
  /** Top 5 活动（收益降序）。 */
  byKey: ActivityRewardKey[];
}

/** 净收益里的一个账号：收益 − 消耗；算不出来的字段是 null，不是 0。 */
export interface NetValueRow {
  accountId: string;
  displayName: string;
  platform: string;
  scope: string;
  /** 窗口内活动奖励（只含本工具代做并记录的）。 */
  earned: number;
  /** 窗口内上游计费积分；Trae 与查不到的号是 null。 */
  spent: number | null;
  net: number | null;
  spentToday: number | null;
  /** 前 7 天（不含今天）有记录日子的日均消耗。 */
  baseline: number | null;
  baselineDays: number;
  /** true = 当日消耗超过日均 3 倍；null = 样本不足，不下结论。 */
  spike: boolean | null;
  /** 算不出来时的原因（样本不足 / 只有累计消耗 / 凭据失效…）。 */
  note: string;
}

export interface NetValueReport {
  since: string;
  until: string;
  days: number;
  ratio: number;
  minBaselineDays: number;
  rows: NetValueRow[];
  totals: {
    earned: number;
    spent: number;
    net: number;
    counted: number;
    skipped: number;
  };
  spikes: NetValueRow[];
}

export interface AccountActivities {
  accountId: string;
  displayName: string;
  platform: string;
  scope: string;
  /** false = 这个账号的凭据形态查不了（不是「没有活动」）。 */
  detectable: boolean;
  error: string | null;
  updatedAt: string | null;
  activities: ActivityItem[];
}

/** 号池卡片上的活动余量摘要：与活动页「一键执行」同一口径。 */
export interface ActivityBrief {
  total: number;
  done: number;
  /** 能自动做且还没做的项数。 */
  automated: number;
  /** 仍需手动做的项数（不含查不到的）。 */
  manual: number;
  /** 每项活动的状态，按顺序画成小段：done / auto / manual / unknown。 */
  states: Array<"done" | "auto" | "manual" | "unknown">;
}

export interface ActivitySummary {
  accounts: number;
  detectable: number;
  /** 能自动做且还没做的项数 —— 与「一键执行」直接对应。 */
  actionable: number;
  todo: number;
  inProgress: number;
  done: number;
  manual: number;
  unavailable: number;
}

export interface ActivityRunResult {
  accountId: string;
  displayName: string;
  platform: string;
  key: string;
  title: string;
  /** unknown = 上游返回了目录里没有的活动项；单独计数，不算失败。 */
  status: "ok" | "skipped" | "failed" | "unknown";
  message: string;
  reward: number | null;
  /** 值得再试一次（网络失败 / 上游 5xx / Trae 9074）；4xx 与业务拒绝为 false。 */
  retryable: boolean;
  /** 第几次尝试：1 = 首轮，2 = 自动重试。 */
  attempt: number;
}

export interface ActivityRunReport {
  results: ActivityRunResult[];
  summary: { total: number; ok: number; skipped: number; failed: number; unknown?: number };
  /** 失败重跑的入口会带上：本次实际重跑的组合数与被忽略的组合数。 */
  rerun?: number;
  ignored?: number;
}

export interface RequestRow {
  requestId: string;
  credit: number;
  model: string;
  client: string;
  requestTime: string;
  date: string;
  /** 本机能关联到的会话 id；null = 关联不到（点开只能提示「本机无对话记录」）。 */
  conversationId: string | null;
}

export interface ModelUsage {
  model: string;
  requests: number;
  credit: number;
}

export interface DailyPoint {
  date: string;
  requests: number;
  credit: number;
}

/** 一次会话（客户端 cid）在统计窗口里花掉的积分与请求数。 */
export interface ConversationUsage {
  conversationId: string;
  title: string;
  cwd: string;
  requests: number;
  credit: number;
  lastTime: string;
}

export interface AccountUsage {
  accountId: string;
  displayName: string;
  platform: string;
  scope: string;
  /** false = 查不了（不是没用过）。 */
  detectable: boolean;
  requests: number;
  creditConsumed: number;
  todayRequests: number;
  todayCredit: number;
  weekRequests: number;
  weekCredit: number;
  monthRequests: number;
  monthCredit: number;
  models: ModelUsage[];
  daily: DailyPoint[];
  detail: RequestRow[];
  detailTruncated: boolean;
  /** 按会话聚合的消耗（关联不到本机会话时为空）。 */
  conversations: ConversationUsage[];
  /** 明细里能关联到本机会话的行数（关联率说明用）。 */
  linkedRequests: number;
  creditsConsumed: number | null;
  creditsTotal: number | null;
  error: string | null;
  updatedAt: string | null;
}

export interface UsageSummary {
  accounts: number;
  detectable: number;
  totalRequests: number;
  totalCreditConsumed: number;
  workbuddyCreditConsumed: number;
  traeCreditsConsumed: number | null;
}

/** 一条对话正文（user / assistant 气泡）。 */
export interface ConversationMessage {
  role: "user" | "assistant";
  text: string;
  /** 毫秒时间戳。 */
  at: number | null;
  model: string | null;
}

/** 一次计费请求还原出的对话（明细行点开抽屉用）。 */
export interface UsageRequestTurn {
  accountId: string;
  requestId: string;
  found: boolean;
  conversationId: string | null;
  title: string;
  cwd: string;
  messages: ConversationMessage[];
  truncated: boolean;
  error: string | null;
}

/** 一条计费请求的对话摘要（明细表直接用，不再逐行点开）。 */
export interface UsageTurnBrief {
  requestId: string;
  conversationId: string | null;
  available: boolean;
  messageCount: number;
  /** 首条提问（截断）。 */
  userText: string;
  /** 末条回答（截断）。 */
  assistantText: string;
  model: string | null;
  title: string;
  error: string | null;
}

/** 一个「程序位」：某个客户端宿主（桌面端 / IDE / CLI / 编辑器插件）。 */
export interface ClientSlot {
  key: string;
  label: string;
  /** false = 只读 / 未适配：界面上灰掉并展示 `reason`，绝不写。 */
  writable: boolean;
  installed: boolean;
  stateFile: string | null;
  appPath: string | null;
  /** 不可写的原因；空串表示该位可写。 */
  reason: string;
}

export interface Detection {
  scope: string;  installed: boolean;
  running: boolean;
  loggedIn: boolean;
  stateDir: string | null;
  appPath: string | null;
  message: string;
  currentAccountId: string | null;
  slots: ClientSlot[];
}

export interface LocalPorts {
  available: boolean;
  ports: { port: number; address: string }[];
  reason: string;
}

/** 本机宿主：`desktop=false` 表示服务端部署，没有（也不该装）上游客户端。 */
export interface ClientHost {
  platform: string;
  desktop: boolean;
}

export interface ClientDetection {
  scope: string;
  platform: string;
  label: string;
  installed: boolean;
  running: boolean;
  loggedIn: boolean;
  stateDir: string | null;
  appPath: string | null;
  message: string;
  currentAccountId: string | null;
  downloadUrl: string | null;
  /** 新旧登录态目录各有一份不同的 info 时的对比信息；正常为 null。 */
  legacyStateConflict?: LegacyStateConflict | null;
  slots: ClientSlot[];
  localPorts: LocalPorts;
}

/** 旧目录里残留的另一份登录态：只提示，不删除（可能是旧版本工具写的）。 */
export interface LegacyStateConflict {
  path: string;
  activePath: string;
  /** 旧文件比新文件还新，说明还有程序在往旧目录写。 */
  staleIsNewer: boolean;
  staleUpdatedAt: string;
}

/** 一键启动客户端的结果：已运行 / 未安装都不算失败，`message` 给人看。 */
export interface ClientLaunchResult {
  scope: string;
  launched: boolean;
  alreadyRunning: boolean;
  message: string;
}

export interface Snapshot {
  id: string;
  scope: string;
  createdAt: string;
  reason: string;
  accountId: string | null;
  totalBytes: number;
  fileCount: number;
  verified: boolean;
  note: string;
}

/** 全局备份的一个分区。`credential` = 含凭据，勾选它必须二次确认。 */
export interface GlobalBackupPart {
  key: string;
  label: string;
  credential: boolean;
  /** 该分区收录的文件名，界面上作为副文本展示。 */
  files: string[];
}

/** 全局备份概览：分区清单（由后端给出）+ 已有备份点。 */
export interface GlobalBackupOverview {
  scope: string;
  parts: GlobalBackupPart[];
  /** 默认勾选的分区，按设计不含凭据。 */
  defaultParts: string[];
  /** 自动备份当前收录的分区（用户勾选含凭据分区确认后随之更新）。 */
  autoParts: string[];
  /** 常驻备份保留份数（CHAIERWW_SNAPSHOT_KEEP 可调）。 */
  snapshotKeep?: number;
  snapshots: Snapshot[];
}

/** 恢复演练的逐项结论：只在临时目录里还原，不改现网任何文件。 */
export interface RestoreRehearsalItem {
  name: string;
  ok: boolean;
  /** 出问题的阶段：清单 / 校验 / 还原。 */
  stage: string;
  detail: string;
  expected?: string;
  actual?: string;
}

export interface RestoreRehearsal {
  ok: boolean;
  snapshotId: string;
  at: string;
  directory: string;
  totalBytes: number;
  items: RestoreRehearsalItem[];
}

/** 已登记、等待下次启动执行的恢复。 */
export interface RestorePending {
  snapshotId: string;
  directory: string;
  at: string;
  files: string[];
}

/** 启动时执行恢复的结果；失败会带可读原因。 */
export interface RestoreResult {
  ok: boolean;
  snapshotId: string;
  at: string;
  files?: string[];
  safetyDir?: string;
  error?: string;
}

export interface StepOutcome {
  step: string;
  ok: boolean;
  detail: string;
}

export interface PlannedFile {
  path: string;
  action: string;
  size: number;
  note: string;
}

export interface SwitchReport {
  state: string;
  dryRun: boolean;
  succeeded: boolean;
  scope: string;
  accountId: string;
  snapshotId: string | null;
  error: string | null;
  rollbackFailed: boolean;
  steps: StepOutcome[];
  /** 切成功了但这套凭据有先天缺陷（例如缺 refresh token），必须展示给用户。 */
  warnings?: string[];
  plan: {
    requiresAppExit: boolean;
    warnings: string[];
    files: PlannedFile[];
  } | null;
  /** 切换成功后的数据迁移报告（记忆/连接器/会话），仅 WorkBuddy 有。 */
  migration: MigrationReport | null;
}

/** 一条切换任务记录；失败原因只在这里能回看，弹层关掉就没了。 */
export interface SwitchJob {
  id: string;
  scope: string;
  sourceAccountId: string | null;
  targetAccountId: string;
  snapshotId: string | null;
  state: string;
  dryRun: boolean;
  failedStep: string | null;
  error: string | null;
  startedAt: string;
  finishedAt: string | null;
}

export interface MigrationReport {
  sourceUid: string;
  targetUid: string;
  changed: boolean;
  memory: {
    targetLines?: number;
    sourceLines?: number;
    appended?: number;
    skippedDuplicate?: number;
    changed?: boolean;
    backup?: string | null;
    error?: string;
  } | null;
  connectors: {
    skipped?: boolean;
    addedKeys?: number;
    droppedDuplicateElements?: number;
    changed?: boolean;
    backup?: string | null;
    error?: string;
  } | null;
  sessions: {
    copiedCount?: number;
    skippedCount?: number;
    errorCount?: number;
    backup?: string | null;
    backupError?: string | null;
    error?: string;
  } | null;
  /** 个人档案与偏好（user-{uid}-personal/ 等）合并报告。 */
  profile?: MergeBlockReport | null;
  /** 工作区与项目元数据合并报告。 */
  workspaces?: MergeBlockReport | null;
}

export interface MergeBlockReport {
  mergedFiles?: string[];
  mergedCount?: number;
  skipped?: string[];
  errors?: { where: string; error: string }[];
  changed?: boolean;
  backup?: string | null;
  error?: string;
}

/** 迁移前预检结果（只读推演，与实际执行同一套判定）。 */
export interface MigrationPreview {
  sourceUid: string;
  targetUid: string;
  valid: boolean;
  reason?: string;
  memory: {
    targetLines: number;
    sourceLines: number;
    wouldAppend: number;
    wouldSkip: number;
    changed: boolean;
  } | null;
  connectors: {
    skipped: boolean;
    files: { name: string; addedKeys?: number; error?: string }[];
    addedKeys: number;
    droppedDupe: number;
  } | null;
  sessions: {
    wouldCopy: { id: string; title: string; rootId?: string }[];
    wouldSkip: { id: string; reason: string; rootId?: string }[];
    copyCount: number;
    skipCount: number;
    error?: string;
  } | null;
  profile: {
    willMerge: string[];
    willSkip: string[];
    skipped: string[];
    mergeCount: number;
    error?: string;
  } | null;
  workspaces: {
    willMerge: string[];
    willSkip: string[];
    skipped: string[];
    mergeCount: number;
    error?: string;
  } | null;
  /** 目标账号里已存在的同血统重复会话（建议清理）。 */
  duplicates: {
    rootUid: string;
    rootId: string;
    kept: { id: string; title: string };
    dups: { id: string; title: string }[];
  }[];
}

export interface HealthInfo {
  status: string;
  /** 后端版本号，后端从 `chaierww.__version__` 取，避免手抄漂移。 */
  version: string;
  secrets: string;
  dataDir: string;
}

export interface Preferences {
  /** 切换时把源账号的记忆合并到目标账号。 */
  migrateMemory: boolean;
  /** 切换时把源账号的连接器配置合并到目标账号。 */
  migrateConnectors: boolean;
  /** 切换时把源账号的会话复制到目标账号。 */
  migrateSessions: boolean;
  /** 切换时把源账号的个人档案与偏好合并到目标账号。 */
  migrateProfile: boolean;
  /** 切换时把源账号的工作区与项目元数据并集到目标账号。 */
  migrateWorkspaces: boolean;
  /** 切换时把源账号的网页版登录态（Chromium 分区）换到目标账号，切完不用重登。 */
  migrateWebview: boolean;
  /** 会话同步总开关：关掉后计划任务与「客户端退出」边沿都不再自动采集。 */
  sessionSyncEnabled: boolean;
  /**
   * 每日自动备份，每个客户端只留最近 7 份快照。
   *
   * **后端恒为 `true`，界面不暴露开关，不要再加回来** —— 恢复入口已于 2026-10-21 下线，
   * 这里给开关等于让用户关掉一个看不见也恢复不了的安全网。后端仍会在响应里带这个字段
   * （老配置文件里存过 `false` 的会被忽略），所以这里保留只读声明。
   */
  autoBackup: boolean;
  /** 每日自动做一份全局备份（默认分区，不含凭据），默认开启。开关在设置 → 备份页。 */
  autoGlobalBackup: boolean;
  /** 自动备份收录的分区；勾选含凭据分区并确认后会随之更新。 */
  autoGlobalParts: string[];
  /** 首启引导版本：0 = 还没判定过，1 = 已初始化（老用户会自动置为完成）。 */
  onboardingVersion: number;
  /** 已完成的引导步骤 id（后端白名单：install / signin / first_switch / retention / auto_run / daily_run）。 */
  onboardingCompleted: string[];
  /** 用户跳过/收起引导的时间；非空 = 不再自动展示。 */
  onboardingDismissedAt: string | null;
  /** 第一次成功切换的时间（只写一次，由切换引擎写入）。 */
  firstSwitchAt: string | null;
  /** 本地体验数据开关：只写本机 NDJSON，不上传。 */
  localMetricsEnabled: boolean;
  /** 切换后自动重启客户端（默认 true）；关掉后切完保持退出，需要时手动打开。 */
  relaunchAfterSwitch: boolean;
  /** 号池供给告警：健康账号少于这个数就提示补给（默认 2，0 = 不因数量告警）。 */
  minHealthyAccounts: number;
  /** 号池供给告警：按近 7 天消耗推算的库存天数低于这个值就提示补给（默认 3）。 */
  minCreditsDays: number;
  /** 健康中心：快到期 / 已过期的号自动续期一次（1.12.0 起默认开，显式关掉即保持关闭）。 */
  healthAutoRefresh: boolean;
  /** 健康中心：当天失败的活动自动补跑一次（1.12.0 起默认开）。 */
  healthAutoRerun: boolean;
  /** 网关自动隔离：连续认证失败达到阈值后暂时移出网关候选（只影响网关）。 */
  isolationEnabled: boolean;
  /** 连续认证失败多少次触发隔离（1-10，默认 3）。 */
  isolationThreshold: number;
  /** 隔离多久自动回归（1-168 小时，默认 24）。 */
  isolationHours: number;
  /** 活动截止雷达：周期结束前多少天开始提示（1-14，默认 3）。 */
  activityDeadlineDays: number;
}

/** 改偏好的入参：响应字段都可选；`resetOnboarding` 只进不出（清空引导进度）。 */
export interface PreferencesPatch extends Partial<Preferences> {
  resetOnboarding?: boolean;
}

/** 本地漏斗摘要（近 N 天）。 */
export interface MetricsFunnel {
  enabled: boolean;
  windowDays: number;
  since: string;
  counts: Record<string, number>;
  perDay: { day: string; opens: number; switches: number; imports: number }[];
  onboarding: { step: string; status: string; count: number }[];
  firstOpenAt: string | null;
  firstSwitchAt: string | null;
  firstSwitchSeconds: number | null;
  ttfvMedianSeconds: number | null;
  activated: boolean | null;
}

/**
 * 登录态诊断：凭据缺口 + 网页版分区归属，**只读**。
 *
 * 「切号后网页版还得重登」这类问题以前没有任何地方能看出来：分区名里带账号 uid，
 * 有分区的号网页版能直接用，没分区的号必须在网页版登录一次。
 */
export interface LoginStateDiagnostics {
  sessionDir: string;
  partitionsDir: string;
  snapshotRoot: string;
  webview: {
    partitionCount: number;
    uids: Array<{ uid: string; purposes: string[]; bytes: number }>;
  };
  snapshots: Array<{ uid: string; bytes: number; hasData: boolean }>;
  accounts: Array<{
    accountId: string;
    displayName: string;
    scope: string;
    externalId: string;
    hasWebviewPartition: boolean;
  }>;
}

/** 上游兼容雷达：一个平台当前的结构状态。指纹只含键路径，不含任何值。 */
export interface CompatSnapshot {
  platform: string;
  scope: string;
  clientVersion: string;
  fingerprint: string;
  statePathsOk: boolean;
  missingPaths: string[];
  firstSeenAt?: string;
  lastSeenAt?: string;
}

export interface CompatItem {
  platform: string;
  scope: string;
  /** compatible 结构未变 / changed 新结构待确认 / missing 路径缺失 / unknown 读不到 / not_probed 还没探测过。 */
  state: "compatible" | "changed" | "missing" | "unknown" | "not_probed";
  detail: string;
  current: CompatSnapshot | null;
  latest: CompatSnapshot | null;
  history: CompatSnapshot[];
}

export interface CompatOverview {
  items: CompatItem[];
  probed: boolean;
  /** 5 分钟内重复点「立即探测」被去重。 */
  deduped: boolean;
  checkedAt: string;
  changed: string[];
}

/** 号池供给：未知（数据不足）的指标一律为 null，不返回 0。 */
export interface PoolHealth {
  healthyAccounts: number;
  accounts: number;
  expiring24h: number;
  cooling: number;
  /** 网关排除 / 隔离中的号：仍能切号，但当前不参与转发，不计入健康数。 */
  excluded: number;
  creditsDays: number | null;
  successRate24h: number | null;
  thresholds: { minHealthyAccounts: number; minCreditsDays: number };
  alerts: Array<{ code: string; severity: "warn" | "high"; message: string }>;
  checkedAt: string;
}

// ---------- 号池洞察 / 审计 / 批量策略 ----------

/** 可调度分四档：主力 / 备用 / 观察 / 冷却，判定与网关选号同一套四态。 */
export type PoolBand = "primary" | "backup" | "watch" | "cooling";

/** 一条扣分原因；界面按 `code` 出文案，权重不展示。 */
export interface PoolInsightReason {
  code: string;
  weight: number;
}

/** 单号洞察：分档 + 为什么扣分 + 额度预测。 */
export interface PoolInsightAccount {
  accountId: string;
  displayName: string;
  note: string;
  externalId: string;
  scope: string;
  platform: string;
  groupName: string;
  /** 与网关同一套四态：usable / cooling / exhausted / excluded / unavailable。 */
  state: string;
  loginState: string;
  credentialExpiresAt: string | null;
  score: number;
  band: PoolBand;
  reasons: PoolInsightReason[];
  credits: number | null;
  total: number | null;
  burnPerDay: number | null;
  daysLeft: number | null;
  exhaustDate: string | null;
  snapshotPoints: number;
}

/** 补号计划：按「到期 + 额度耗尽」外推，第一次跌破阈值的日子。 */
export interface PoolInsightSupply {
  minHealthy: number;
  healthyNow: number;
  /** 需要补几个号；现状不会跌破阈值时为 null（不是 0）。 */
  needed: number | null;
  neededAt: string | null;
  daysUntil: number | null;
  horizonDays: number;
  projected: Array<{ date: string; healthy: number }>;
  drivers: Array<{
    accountId: string;
    displayName: string;
    platform: string;
    date: string;
    reason: "expiry" | "credits";
  }>;
}

/** 凭据到期日历：窗口内逐日分布 + 已过期单独列出。 */
export interface PoolInsightCalendar {
  days: number;
  start: string;
  buckets: Array<{
    date: string;
    count: number;
    platforms: Record<string, number>;
    groups: Record<string, number>;
  }>;
  week: number;
  month: number;
  expired: Array<{
    accountId: string;
    displayName: string;
    platform: string;
    groupName: string;
    expiresAt: string;
  }>;
}

export interface PoolInsight {
  generatedAt: string;
  strategy: "balanced" | "drainFirst" | "keepLarge";
  windowDays: number;
  accounts: PoolInsightAccount[];
  bands: Record<PoolBand, number>;
  supply: PoolInsightSupply;
  calendar: PoolInsightCalendar;
}

/** 批量改分组的结果：一条审计，可整体回滚。 */
export interface PoolGroupResult {
  updated: number;
  group: string;
  auditId: string;
  accounts: Account[];
}

/** 审计里的一条账号快照（只含界面看得到的字段，不含凭据）。 */
export interface PoolAuditAccount {
  id: string;
  displayName: string;
  groupName: string;
  note: string;
}

export interface PoolAuditEntry {
  id: string;
  at: string;
  /** group / note / merge / run / export。 */
  action: string;
  accountIds: string[];
  before: PoolAuditAccount[];
  after: PoolAuditAccount[];
  note: string;
  reversible: boolean;
  undoneAt: string | null;
  extra: Record<string, unknown>;
}

export interface PoolAuditUndoResult {
  action: string;
  restored: number;
  skipped: number;
  /** 当前值已被用户改过、不回滚的账号 id。 */
  conflicts: string[];
  undoneAt: string;
}

/** 批量策略的筛选条件；余额条件只匹配「查得到余额」的号。 */
export interface PoolPlaybookFilter {
  platform: "all" | "workbuddy" | "trae";
  groupName: string;
  loginState: string;
  band: "" | PoolBand;
  keyword: string;
  minCredits: number | null;
  maxCredits: number | null;
}

export type PoolPlaybookAction = "probe" | "renew" | "checkup" | "group" | "export";

export interface PoolPlaybook {
  id: string;
  name: string;
  filter: PoolPlaybookFilter;
  action: PoolPlaybookAction;
  /** 仅 `group` 动作使用：改成哪个分组。 */
  group: string;
  createdAt: string;
  lastRunAt: string | null;
  lastResult: string;
}

export interface PoolPlaybookPreview {
  id: string;
  matched: number;
  accountIds: string[];
  sample: Array<{ accountId: string; displayName: string; band: PoolBand; score: number }>;
}

export interface PoolPlaybookRun {
  matched: number;
  action: string;
  detail: string;
  accountIds?: string[];
}

/** 挂到计划任务的结果：`scheduled=false` 表示只把这一条策略摘下来。 */
export type PoolPlaybookSchedule = {
  playbookId: string;
  scheduled: boolean;
} & ScheduleSpec;

/** 计划任务摘要：只留界面要显示的几件事，不搬整份 history。 */
export interface OpsScheduleBrief {
  key: string;
  at: string | null;
  nextRunAt: string | null;
  lastRunAt: string | null;
  lastResult: string;
}

/**
 * 运维总览：健康中心顶部「系统状态」的唯一数据来源。
 *
 * 任一子块取数失败时该块为 `null`，并出现在 `unavailable` 里；
 * 界面写「暂不可查」，不把「没读到」显示成 0。
 */
export interface OpsSummary {
  generatedAt: string;
  schedules: {
    total: number;
    enabled: number;
    next: OpsScheduleBrief | null;
    last: OpsScheduleBrief | null;
  } | null;
  credentials: {
    total: number;
    expired: number;
    in24h: number;
    in72h: number;
    in7d: number;
    later: number;
    unknown: number;
  } | null;
  pool: {
    accounts: number | null;
    healthy: number | null;
    cooling: number | null;
    excluded: number | null;
    expiring24h: number | null;
    creditsDays: number | null;
    successRate24h: number | null;
    isolated: number;
    alerts: Array<{ code: string; severity: "warn" | "high"; message: string }>;
  } | null;
  activities: {
    day: string;
    ok: number;
    failed: number;
    skipped: number;
    unknown: number;
    items: number;
  } | null;
  gateway: {
    requests: number;
    errors: number;
    successRate: number | null;
    tokens: number | null;
    activeKeys: number;
  } | null;
  storage: {
    dbBytes: number | null;
    logErrors: number | null;
    logWarnings: number | null;
    logFile: string;
  } | null;
  unavailable: string[];
}

/** 活动截止雷达的一项：只统计有截止日且仍有账号未完成的周期活动。 */
export interface ActivityDeadline {
  key: string;
  title: string;
  periodEnd: string;
  daysLeft: number;
  totalAccounts: number;
  pending: number;
  pendingAccounts: Array<{ accountId: string; displayName: string; scope: string }>;
  detectedAt: string | null;
  /** 快照超过 24 小时：页面只显示「待检测」，健康中心不据此告警。 */
  stale: boolean;
}

export interface ActivityDeadlines {
  items: ActivityDeadline[];
  days: number;
  checkedAt: string;
}

/** 单账号稳定度：数据不足的指标为 null（未知 ≠ 0）。 */
export interface StabilityAccount {
  accountId: string;
  displayName: string;
  scope: string;
  platform: string;
  switchTotal: number;
  switchOk: number;
  switchRate: number | null;
  loginInvalid: number | null;
  refreshFailed: number | null;
  gatewayFailed: number | null;
  lastReason: string;
  lastAt: string | null;
}

export interface StabilityReport {
  days: number;
  items: StabilityAccount[];
  checkedAt: string;
}

/** 网关隔离台账：active 才真正影响候选；只影响网关，不影响切号与数据。 */
export interface IsolationItem {
  accountId: string;
  reason: string;
  failureCount: number;
  firstFailureAt: string | null;
  lastFailureAt: string | null;
  isolatedUntil: string | null;
  releasedAt: string | null;
  active: boolean;
}

export interface IsolationOverview {
  items: IsolationItem[];
  active: number;
}

export interface LoginProbeItem {
  accountId: string;
  displayName: string;
  scope: string;
  state: "unknown" | "valid" | "expiring" | "invalid" | "blocked";
  detail: string;
  checkedAt: string;
}

export interface LoginProbeResult {
  items: LoginProbeItem[];
  total: number;
  valid: number;
  invalid: number;
  blocked: number;
}

/**
 * 健康中心事件：每一条都能直接处置。
 *
 * `kind` 是稳定枚举，用于筛选与配色；`title` / `detail` 由后端生成（与待处理清单
 * 同一口径），前端只负责展示。`actions` 是服务端登记的白名单，点按钮时原样回传 id。
 */
export type HealthEventState = "open" | "acked" | "snoozed" | "resolved";
export type HealthSeverity = "high" | "warn" | "info";

export interface HealthAction {
  id: string;
  kind: string;
  label: string;
  /** 跳转类动作：前端直接 router.push，不调服务端。 */
  to?: string;
  /** 计划任务类动作：明确要重试哪个任务。 */
  taskKey?: string;
}

export interface HealthEvent {
  id: string;
  kind: string;
  severity: HealthSeverity;
  state: HealthEventState;
  scope: string;
  accountId: string | null;
  title: string;
  detail: string;
  evidence: Record<string, unknown>;
  actions: HealthAction[];
  firstSeenAt: string;
  lastSeenAt: string;
  stateChangedAt: string | null;
  snoozedUntil: string | null;
  resolvedAt: string | null;
  /** 这条事件已经自动补跑过几次。 */
  autoAttempts: number;
  /** 下次允许自动补跑的时间；空串表示现在就可以（或还没补跑过）。 */
  autoRetryAt: string;
  /** true = 自动补跑已经不会再动了（原因重跑无效，或已试满上限），需要人处理。 */
  autoManual: boolean;
}

export interface HealthSummary {
  open: number;
  acked: number;
  snoozed: number;
  resolved: number;
  high: number;
  warn: number;
  info: number;
  /** 未确认的 open 事件数；侧栏角标与概览提示都用它。 */
  unhandled: number;
  /** 最近 24 小时自动处置概览；概览页零额外请求展示。 */
  auto: {
    ok24h: number;
    failed24h: number;
    lastAt: string | null;
  };
}

export interface HealthSnapshot {
  items: HealthEvent[];
  summary: HealthSummary;
  checkedAt: string;
}

export interface HealthActionLog {
  action: string;
  ok: boolean;
  message: string;
  at: string;
}

/** 一条自动处置记录；用于回答「系统昨晚到底自动做了什么」。 */
export interface HealthAutoAction {
  eventId: string;
  eventTitle: string | null;
  eventKind: string | null;
  accountId: string | null;
  action: string;
  ok: boolean;
  message: string;
  at: string;
}

export interface HealthAutoDisposeResult {
  enabled: boolean;
  busy: boolean;
  refreshed: number;
  rerunPairs: number;
  rerunSummary: Record<string, number> | null;
  message?: string;
}

export type PoolCheckupIssueKind =
  | "login_invalid"
  | "login_blocked"
  | "relogin_required"
  | "credential_failed"
  | "isolated"
  | "supply_low"
  | "duplicate_account";

export interface PoolCheckupIssue {
  kind: PoolCheckupIssueKind;
  accountId: string | null;
  displayName: string | null;
  detail: string;
  next:
    | "relogin"
    | "refresh"
    | "diagnose"
    | "release_isolation"
    | "view_health"
    | "merge_duplicates";
  /** 同号条目才有：作用域与可合并的全部账号 id。 */
  scope?: string;
  accountIds?: string[];
}

/** 同一账号在号池里的多条记录（平台换 uid 后会出现）。 */
export interface PoolCheckupDuplicateGroup {
  scope: string;
  keepId: string;
  accounts: Array<{
    accountId: string;
    displayName: string;
    externalId: string;
    lastUsedAt: string | null;
    createdAt: string;
  }>;
}

export interface PoolCheckupReport {
  startedAt: string;
  finishedAt: string;
  durationMs: number;
  accounts: Array<{
    accountId: string;
    displayName: string;
    scope: string;
    credentialState: string;
  }>;
  login: LoginProbeResult & { error?: string };
  credential: {
    mode: string;
    summary: Record<string, number>;
    results: Array<Record<string, unknown>>;
    error?: string;
  };
  supply: PoolHealth | Record<string, never>;
  isolation: { active: number; items: Array<Record<string, unknown>> };
  duplicates: { groups: PoolCheckupDuplicateGroup[]; count: number };
  fix: HealthAutoDisposeResult | null;
  issues: PoolCheckupIssue[];
  errors: Record<string, string>;
}

export interface MergeAccountsResult {
  scope: string;
  keepId: string;
  merged: number;
  trashed: string[];
  account: Account;
  /** 用户逐字段选的来源：`{note: accountId, groupName: accountId}`；没选为空。 */
  fused?: Record<string, string>;
}

/** 活动目录版本对比：changed 只表示「上次执行用的目录与现在不同」。 */
export interface ActivityCatalogVersion {
  current: string;
  lastSeen: string | null;
  history: string[];
  changed: boolean;
}

/** 一个计划任务：保活 / 签到 / 全部活动。 */
export interface ScheduleSpec {
  key: string;
  enabled: boolean;
  /** 一天里的执行时点，`"HH:MM"` 可多个。 */
  times: string[];
  /** 随机抖动半径（分钟）：0 / 5 / 15 / 30，实际偏移在同一天内稳定。 */
  jitterMinutes: number;
  /** 限定参与的账号；空数组 = 号池里全部账号。 */
  accountIds: string[];
  /** 任务只跑哪些活动 key；空数组 = 全部活动。 */
  keys: string[];
  lastRunAt: string | null;
  lastResult: string;
  /** 最近若干次执行记录（时间 + 结果摘要），旧的在前，只保留最近 7 条。 */
  history: { at: string; result: string; meta?: Record<string, number>; auto?: boolean }[];
  nextRunAt: string | null;
  /** 第一次「按计划自动」跑起来的时刻；只有手动跑过时为 null。 */
  autoStartedAt?: string | null;
  /** 失败后计划中的当日补跑时刻；`null` = 没有待补跑。 */
  retryAt?: string | null;
}

/** 自动轮换策略（防积分过期）。默认关闭，须在设置里手动开。 */
export interface RotationPolicy {
  enabled: boolean;
  /** 参与轮换的作用域；界面只读展示，默认 WorkBuddy 国内版。 */
  scope: string;
  /** 最紧迫账号的剩余有效期超过这个小时数就不切。 */
  minUrgencyHours: number;
  /** 距上次轮换不足这个分钟数就不切。 */
  cooldownMinutes: number;
  /** 当前账号在这个分钟数内被用过就不切（别把默认账号从手边抽走）。 */
  activeGuardMinutes: number;
  /** 目标账号剩余积分低于这个值就不值得切。 */
  minRemainingCredits: number;
  /** 目标只比当前账号早这么多小时以内到期就不切（防抖动）。 */
  minGapHours: number;
}

/** 台账的一行：某轮「切 / 不切」的结论，以及到底切了没有。 */
export interface RotationLedgerEntry {
  at: string;
  action: "switch" | "none";
  /** 判定结论来自哪一条规则：valid_accounts / urgency / … / ok。 */
  rule: string;
  reason: string;
  targetAccountId: string | null;
  targetName: string;
  executed: boolean;
  /** 执行侧的说明：成功、被跳过（客户端运行中）、只推演等。 */
  detail: string;
}

export interface RotationState {
  policy: RotationPolicy;
  lastEvaluatedAt: string | null;
  lastSwitchAt: string | null;
  history: RotationLedgerEntry[];
}

/** 额度闭环的一条台账：这一轮看到谁耗尽/偏低、做了什么、为什么。 */
export interface QuotaLedgerEntry {
  at: string;
  actions: string[];
  switched: boolean;
  reason: string;
  exhausted: string[];
  warnings: { accountId: string; credits: number | null }[];
  targetAccountId: string | null;
  targetName: string;
}

export interface QuotaState {
  lastEvaluatedAt: string | null;
  lastSwitchAt: string | null;
  lowThreshold: number;
  last: {
    at: string;
    exhausted: { accountId: string; displayName: string; credits: number | null }[];
    warnings: { accountId: string; displayName: string; credits: number | null }[];
    currentAccountId: string | null;
    targetAccountId: string | null;
    reason: string;
    switched: boolean;
  } | null;
  history: QuotaLedgerEntry[];
}

export interface QuotaEvaluateResult {
  plan: {
    exhausted: string[];
    warnings: { accountId: string; credits: number | null }[];
    currentAccountId: string | null;
    targetAccountId: string | null;
    reason: string;
  };
  actions: string[];
  executed: boolean;
  detail: string;
  clientRunning: boolean;
  state: QuotaState;
}

export interface RotationDecision {
  action: "switch" | "none";
  rule: string;
  reason: string;
  evaluatedAt: string;
  currentAccountId: string | null;
  targetAccountId: string | null;
  targetName: string;
  hoursToExpiry: number | null;
  remaining: number | null;
}

/** 客户端设置里一个**已登记**的键。未登记的键后端既不读也不返回。 */
export interface ClientSettingSpec {
  key: string;
  label: string;
  kind: "string" | "bool";
  /** 键不存在时界面显示的回退值。 */
  default: string | boolean;
  hint: string;
  /** false = 客户端文件里还没有这个键（保存时会按最小插入补上）。 */
  present: boolean;
  /** 当前值；`null` 只在读取失败时出现。 */
  value: string | boolean | null;
}

export interface ClientSettingsBackup {
  id: string;
  size: number;
  createdAt: string;
}

/** 客户端设置快照：登记键 + 格式指纹 + 备份点。 */
export interface ClientSettingsSnapshot {
  /** false = 读不到客户端设置文件（未安装 / 文件不存在）。 */
  available: boolean;
  path: string;
  /** 写入时要用它做比对；`null` = 文件读不到。 */
  fingerprint: string | null;
  message: string;
  specs: ClientSettingSpec[];
  backups: ClientSettingsBackup[];
}

export interface ClientSettingsWriteResult {
  changed: { key: string; label: string; before: unknown; after: unknown }[];
  fingerprint: string | null;
  /** 写入前自动落的备份点；无变更时为 null。 */
  backupId: string | null;
  settings: ClientSettingsSnapshot;
}

/** 「待处理」清单里的一项。`action` 描述按钮该做什么，前端不写死跳转。 */
export interface ActionableItem {
  /**
   * 服务端取值：credential | credential_expired | credential_expiring |
   * checkin | credits_expiring | client_offline | schedule:<taskKey>；页面本地也补几项引导态。
   */
  kind: string;
  severity: "high" | "warn" | "info";
  title: string;
  detail: string;
  accountId: string | null;
  /** 计划任务类条目额外带任务键（`kind` 已是 `schedule:<taskKey>`，这里方便按键查任务）。 */
  taskKey?: string;
  action:
    | { type: "navigate"; to: string }
    | { type: "run"; endpoint: string; accountIds: string[]; mode?: string; scope?: string };
  /** 诊断候选：凭据类条目额外给出「先诊断再看要不要重登」的入口（只读）。 */
  diagnose?: { type: "diagnose"; accountId: string };
}

/** 凭据巡检的单号结论：`status` 是后端定值，前端只负责翻译。 */
export interface CredentialRefreshResult {
  accountId: string;
  displayName: string;
  scope: string;
  status:
    | "refreshed"
    | "relogin_required"
    | "unsupported"
    | "failed"
    | "noop"
    | "ok";
  detail: string;
  expiresAt: string | null;
  /** 上游错误码原文（如 Trae 20403）；成功时为空串。 */
  errorCode?: string;
}

export interface CredentialRefreshSummary {
  total: number;
  refreshed: number;
  ok: number;
  noop: number;
  reloginRequired: number;
  unsupported: number;
  failed: number;
}

export interface CredentialRefreshReport {
  mode: "due" | "force" | "check";
  results: CredentialRefreshResult[];
  summary: CredentialRefreshSummary;
}

/** 号池一键刷新（余额 + 登录态 + 资料）的执行结论。 */
export interface PoolRefreshReport {
  /** 这次刷新的发生时刻（ISO）。 */
  refreshedAt: string;
  accounts: number;
  /** 成功拿到余额的账号数（查不了的号不计入，不等于 0 积分）。 */
  creditsUpdated: number;
  login: { valid: number; invalid: number; blocked: number; unknown: number };
  /** 昵称 / 头像发生变化的账号。 */
  changes: { accountId: string; displayName: string; avatar: boolean }[];
}

/**
 * 「今日活动」速览：活动页与概览侧栏共用同一份计算（后端 `activity_pulse`），
 * 活动页执行完直接把它回写到共享状态，侧栏的「待做 N」才会立刻回落。
 */
export interface ActivityPulse {
  accounts: number;
  detectable: number;
  activityActionable: number;
  /** 还有可自动项的账号数（与「今日待做」清单同一口径）。 */
  activityActionableAccounts: number;
  activityDone: number;
  activityTotal: number;
}

/** 概览「今日速览」：全部取自已缓存的检测结果 + 网关本地计数，不额外打上游。 */
export interface OverviewPulse extends ActivityPulse {
  credits: number;
  creditsExpiring: number;
  /** 过期时间已知的凭据里，已经过期 / 7 天内到期的账号数。 */
  credentialExpired: number;
  credentialExpiring: number;
  clientsRunning: number;
  gateway: {
    requests: number;
    errors: number;
    tokens: number;
    activeKeys: number;
  };
}

/** 网关对外暴露的模型（`id` 就是上游原名，转发时原样透传）。 */
export interface GatewayCatalogModel {
  id: string;
  name: string;
  ownedBy: string;
  contextWindow: number;
  supportsImages: boolean;
  free: boolean;
  badges: string[];
  /** 单次回复的最大输出 token（模型能力标注）。 */
  maxOutputTokens: number;
  /** 上游计费串，如 `x0.00` / `x0.5`（空串 = 无标注）。 */
  credits: string;
}

/** 一把网关 Key。明文只在签发那一刻返回，之后只有掩码。 */
export interface GatewayKey {
  id: string;
  label: string;
  mask: string;
  createdAt: string;
  lastUsedAt: string | null;
  revokedAt: string | null;
  requests: number;
  tokens: number;
  active: boolean;
  /** 静态白名单（`scope="list"` 时生效）。 */
  models: string[];
  /** 模型范围：`all`（全部，目录新增自动可用）/ `capability`（按能力）/ `list`（指定）。 */
  scope: string;
  /** `scope="capability"` 时选中的能力键：`free` / `image` / `long_context`。 */
  capabilities: string[];
  /** 额度上限：0 = 不限。日额度按本地时区自然日滚动，RPM 按 60 秒窗口。 */
  dailyTokenLimit: number;
  dailyRequestLimit: number;
  rpmLimit: number;
  /** 当日计数器所属的本地自然日（`YYYY-MM-DD`）。 */
  usageDay: string;
  dayTokens: number;
  dayRequests: number;
  /** true = 今日日额度已用满（新请求会被拒 429）。 */
  limitedToday: boolean;
}

export interface GatewayKeyModelUsage {
  model: string;
  requests: number;
  tokens: number;
  errors: number;
}

/** 单把 Key 的用量：`sample` 只覆盖当前保留的日志，不能当全量看。 */
export interface GatewayKeyUsage {
  key: GatewayKey;
  sample: {
    scope: number;
    requests: number;
    ok: number;
    failed: number;
    tokens: number;
    avgDurationMs: number | null;
  };
  byModel: GatewayKeyModelUsage[];
  series: {
    bucket: string;
    requests: number;
    tokens: number;
    errors: number;
  }[];
  recent: GatewayLogEntry[];
}

/** 一次换号尝试：日志展开后按顺序列出每跳账号、结果与耗时。 */
export interface GatewayLogAttempt {
  accountId: string;
  accountName: string;
  /** ok / status / transport / credential / busy。 */
  outcome: string;
  status: number;
  durationMs: number;
  error: string;
}

export interface GatewayLogEntry {
  id: string;
  at: string;
  /** false = 这次请求最终失败（换号全试完或上游 4xx）。 */
  ok: boolean;
  stream: boolean;
  status: number;
  model: string;
  requestedModel: string;
  /** 网关 Key 的 id。**`kind: "probe"` 的探测条目不写这个键**。 */
  keyId?: string;
  keyLabel: string;
  accountId: string | null;
  accountName: string | null;
  durationMs: number;
  promptTokens: number;
  completionTokens: number;
  totalTokens: number;
  /** 换过几次号（跳过的不算成功）。 */
  hops: number;
  skipped: string[];
  error: string;
  /** 客户端传入的会话标识；取不到时是空串（界面显示为 —）。探测条目没有这个键。 */
  sessionId?: string;
  /** 请求内容摘要：最后一条用户消息的文本（截断）；取不到时是空串。探测条目没有这个键。 */
  promptPreview?: string;
  /** 逐跳轨迹；旧日志条目没有这个字段，前端按空数组处理。 */
  attempts?: GatewayLogAttempt[];
}

export interface GatewayStats {
  requests: number;
  errors: number;
  promptTokens: number;
  completionTokens: number;
  totalTokens: number;
  lastRequestAt: string | null;
  breakdown: GatewayBreakdown;
}

/** 网关用量看板：从最近保留的日志（最多 200 条）派生，非全量累计。 */
export interface GatewayBreakdown {
  /** 采样口径 —— 与日志保留上限一致。 */
  scope: number;
  sampledAt: string;
  total: number;
  byModel: { model: string; requests: number; tokens: number; errors: number }[];
  byAccount: {
    accountId: string;
    accountName: string;
    requests: number;
    tokens: number;
    ok: number;
    failed: number;
    hops: number;
    /** 采样窗口内该号的成功率；没有请求时为 null。 */
    successRate: number | null;
    /** 采样窗口内该号的平均耗时（毫秒）；没有可算的样本时为 null。 */
    avgDurationMs: number | null;
  }[];
  /** 每把下发的 Key 在这批采样里用了多少（与 Key 记录上的累计值不是同一口径）。 */
  byKey: { keyId: string; keyLabel: string; requests: number; tokens: number; ok: number; failed: number }[];
  series: { bucket: string; requests: number; tokens: number; errors: number }[];
  successRate: number | null;
  avgDurationMs: number | null;
  totalHops: number;
}

export interface GatewayStatus {
  enabled: boolean;
  host: string;
  port: number;
  allowNonLoopback: boolean;
  maxHops: number;
  /** 模型目录自动刷新间隔（分钟）；0 = 关闭。 */
  catalogRefreshMinutes: number;
  /** 请求日志保留条数（50..5000）。 */
  logKeep: number;
  /** 选号策略：balanced / quality / quota / smart。 */
  routingMode: string;
  /** 低于这个积分余额的账号不参与转发；0 = 不设门槛。 */
  minCredits: number;
  /** 每个账号允许同时进行的请求数；0 = 不限。 */
  maxInflightPerAccount: number;
  baseUrl: string;
  chatUrl: string;
  modelsUrl: string;
  /** true = 只绑回环地址，外部网络打不进来。 */
  loopbackOnly: boolean;
  /** false = 端口没在监听（开关没开，或端口被占用）。 */
  running: boolean;
  error: string | null;
  activeKeys: number;
  /** 号池里可供转发的账号数。 */
  accounts: number;
  stats: GatewayStats;
  /** `fresh` = 缓存仍在 10 分钟 TTL 内；`fetchedAt` = 上次抓取的墙上时间（没抓过为 null）。 */
  catalog: { models: GatewayCatalogModel[]; fresh: boolean; fetchedAt: string | null };
}

export interface GatewayConfigPatch {
  enabled?: boolean;
  host?: string;
  port?: number;
  allowNonLoopback?: boolean;
  maxHops?: number;
  catalogRefreshMinutes?: number;
  logKeep?: number;
  routingMode?: string;
  minCredits?: number;
  maxInflightPerAccount?: number;
}

export interface GatewayPoolAccount {
  id: string;
  name: string;
  credentialState: "usable" | "unverified" | "relogin_required" | "unknown";
  /** usable = 可用；cooling = 冷却中；exhausted = 积分耗尽；excluded = 已排除。 */
  state: "usable" | "cooling" | "exhausted" | "excluded" | "unavailable";
  /** 冷却剩余秒数（0 = 可用）。 */
  cooldownSeconds: number;
  excluded: boolean;
  /** 排除原因：manual（人工）/ credential（凭据不可解密）/ upstream（连续限流或异常）。 */
  excludeReason: string;
  /** 一次性排除的截止时间（UTC ISO）；null = 人工永久排除。 */
  excludeUntil: string | null;
  /** true = 网关当前指定的偏好账号（它可用时优先被挑中）。 */
  preferred: boolean;
  /** null = 还没查到余额（或这种凭据查不了），不是「0 积分」。 */
  credits: CreditInfo | null;
}

export interface GatewayPool {
  scope: string;
  preferred: string | null;
  accounts: GatewayPoolAccount[];
}

export interface GatewayProbeResult {
  ok: boolean;
  /** 上游状态码；0 = 请求没发出去（凭据构造失败 / 不可达）。 */
  status: number;
  model: string;
  accountId: string;
  accountName: string;
  error: string;
}

/** 日账本里的一天（缺失日由后端补 0，图表不必自己补空）。 */
export interface GatewayDailyPoint {
  date: string;
  requests: number;
  ok: number;
  failed: number;
  promptTokens: number;
  completionTokens: number;
  tokens: number;
}

/** 单号预测：余额 + 消耗速度 + 预计耗尽日；数据不足时字段为 null。 */
export interface GatewayForecastAccount {
  accountId: string;
  name: string;
  state: string;
  credits: number | null;
  total: number | null;
  tokensWindow: number;
  tokensPerDay: number | null;
  trend: "up" | "down" | "stable";
  creditsBurnPerDay: number | null;
  daysLeft: number | null;
  exhaustDate: string | null;
}

/** 单把 Key 的当日预算进度（只提示，不改限额）。 */
export interface GatewayForecastKey {
  keyId: string;
  label: string;
  mask: string;
  active: boolean;
  todayTokens: number;
  todayRequests: number;
  tokenLimit: number;
  requestLimit: number;
  todayPercent: number | null;
  requestPercent: number | null;
  avgTokensPerDay: number | null;
  pace: "ok" | "watch" | "over";
}

export interface GatewayForecast {
  generatedAt: string;
  days: number;
  /** 趋势窗口（天），当前固定 7。 */
  window: number;
  series: GatewayDailyPoint[];
  accounts: GatewayForecastAccount[];
  keys: GatewayForecastKey[];
  totals: {
    tokensWindow: number;
    tokensPerDay: number | null;
    requestsWindow: number;
    activeDays: number;
    activeKeys: number;
    topModel: string | null;
    confidence: "insufficient" | "medium" | "high";
  };
}

export interface DocEntry {
  path: string;
  title: string;
  group: string;
  size: number;
  updatedAt: string;
}

export interface DocContent {
  path: string;
  title: string;
  content: string;
}

export interface LogFile {
  name: string;
  size: number;
  updatedAt: string;
}

export interface LogEntry {
  file: string;
  at: string | null;
  level: string;
  logger: string;
  message: string;
}

export interface LogPage {
  page: number;
  pageSize: number;
  hasMore: boolean;
  level: string | null;
  keyword: string;
  file: string;
  entries: LogEntry[];
}

export interface LogQuery {
  page?: number;
  pageSize?: number;
  level?: string;
  keyword?: string;
  file?: string;
}

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  const requestId = newRequestId();
  let response: Response;
  try {
    response = await fetch(path, {
      credentials: "same-origin",
      ...init,
      headers: {
        "Content-Type": "application/json",
        "X-Chaierww-Client": "web",
        "X-Request-Id": requestId,
        ...(init.headers as Record<string, string> | undefined),
      },
    });
  } catch {
    // fetch 抛错 = 连不上后端（HTTP 4xx/5xx 仍会正常返回）。
    reportRequestResult(false);
    throw new Error(t("api.networkError"));
  }
  // 能拿到响应就说明后端活着，哪怕业务上返回 4xx/5xx。
  reportRequestResult(true);
  const text = await response.text();
  let payload: unknown = null;
  try {
    payload = text ? JSON.parse(text) : null;
  } catch {
    payload = { detail: text };
  }
  if (!response.ok) {
    const detail = (payload as { detail?: string } | null)?.detail;
    throw new Error(
      `${detail || t("api.requestFailed", { status: response.status })}${t("api.requestId", { id: requestId })}`,
    );
  }
  return payload as T;
}

/** 每个请求带一个 id：后端日志与前端错误上报能对上同一次失败。 */
function newRequestId(): string {
  try {
    return crypto.randomUUID();
  } catch {
    return `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
  }
}

export const api = {
  health: () => request<HealthInfo>("/api/health"),

  /** 领取本机 API 会话 Cookie；守卫关闭时返回 guard=false。 */
  authSession: () => request<{ guard: boolean }>("/api/auth/session"),

  /** 运行健康度（版本、数据库、配置、备份、磁盘）。只含计数与状态，不含凭据。 */
  diagnosticsHealth: () => request<Record<string, unknown>>("/api/diagnostics/health"),

  /** 下载诊断包（zip）。 */
  diagnosticsBundle: async (): Promise<Blob> => {
    const requestId = newRequestId();
    const response = await fetch("/api/diagnostics/bundle", {
      credentials: "same-origin",
      headers: { "X-Chaierww-Client": "web", "X-Request-Id": requestId },
    });
    if (!response.ok) {
      const text = await response.text();
      let detail = "";
      try {
        detail = (JSON.parse(text) as { detail?: string }).detail ?? "";
      } catch {
        detail = text;
      }
      throw new Error(
        `${detail || t("api.requestFailed", { status: response.status })}${t("api.requestId", { id: requestId })}`,
      );
    }
    return response.blob();
  },

  /** 前端未捕获错误上报（后端限流 20 次/分钟）。 */
  reportClientError: (payload: {
    message: string;
    stack?: string;
    source?: string;
    url?: string;
  }) =>
    request<{ ok: boolean }>("/api/diagnostics/client-error", {
      method: "POST",
      body: JSON.stringify(payload),
    }),

  scopes: () => request<{ scopes: ScopeInfo[] }>("/api/scopes"),

  detect: (scope: string) =>
    request<Detection>(`/api/detect?scope=${encodeURIComponent(scope)}`),

  /** 合并检测：一次返回所有已实现客户端的安装/运行/登录状态 + 引导下载链接。 */
  detectAll: () =>
    request<{ clients: ClientDetection[]; host: ClientHost }>("/api/detection"),

  /** 启动未运行的客户端；已运行 / 未安装会原样返回原因，不重复拉起。 */
  launchClient: (scope: string) =>
    request<ClientLaunchResult>(`/api/clients/launch?scope=${encodeURIComponent(scope)}`, {
      method: "POST",
    }),

  preferences: () => request<Preferences>("/api/preferences"),

  savePreferences: (patch: PreferencesPatch) =>
    request<Preferences>("/api/preferences", {
      method: "PUT",
      body: JSON.stringify(patch),
    }),

  /**
   * 记录一条本地体验事件。后端永远 204，失败也不抛错（度量不能打断交互）。
   * 事件名与属性都受后端白名单约束，调用方不传任何自由文本。
   */
  recordMetric: (name: string, props?: Record<string, unknown>) =>
    request<void>("/api/metrics/events", {
      method: "POST",
      body: JSON.stringify({ name, props: props ?? {} }),
    }),

  /** 本地漏斗摘要。 */
  metricsFunnel: (days = 14) =>
    request<MetricsFunnel>(`/api/metrics/funnel?days=${days}`),

  /** 导出本地体验数据（用户主动保存的 JSON）。 */
  metricsExport: () =>
    request<{
      format: string;
      version: number;
      generatedAt: string;
      note: string;
      events: Array<{ ts: string; name: string; props: Record<string, unknown> }>;
    }>("/api/metrics/export"),

  /** 清空本地体验数据，返回删除的文件数。 */
  clearMetrics: () => request<{ removed: number }>("/api/metrics", { method: "DELETE" }),

  /** 计划任务列表（保活 / 签到 / 全部活动），含下次执行时间与上次结果。 */
  schedules: () => request<{ tasks: ScheduleSpec[] }>("/api/schedules"),

  /** 改计划任务：时点 / 抖动 / 启用 / 账号范围，省略的字段保持原值。 */
  updateSchedule: (
    key: string,
    patch: Partial<
      Pick<ScheduleSpec, "enabled" | "times" | "jitterMinutes" | "accountIds" | "keys">
    >,
  ) =>
    request<{ task: ScheduleSpec }>(`/api/schedules/${encodeURIComponent(key)}`, {
      method: "PUT",
      body: JSON.stringify(patch),
    }),

  /** 立即执行一次计划任务（不等时点）。 */
  runScheduleNow: (key: string) =>
    request<{ key: string; result: string; lastRunAt: string | null; task: ScheduleSpec | null }>(
      `/api/schedules/${encodeURIComponent(key)}/run-now`,
      { method: "POST" },
    ),

  /** 客户端设置：登记键当前值 + 格式指纹 + 备份点。 */
  clientSettings: () => request<ClientSettingsSnapshot>("/api/client/settings"),

  /** 写入客户端设置：只允许登记的键；指纹不匹配即被拒绝。 */
  writeClientSettings: (
    updates: Record<string, string | boolean>,
    confirmFingerprint: string,
  ) =>
    request<ClientSettingsWriteResult>("/api/client/settings", {
      method: "PUT",
      body: JSON.stringify({ updates, confirmFingerprint }),
    }),

  /** 用备份点还原客户端设置文件；后端会先把当前内容再备份一次。 */
  restoreClientSettings: (backupId: string) =>
    request<ClientSettingsSnapshot>("/api/client/settings/restore", {
      method: "POST",
      body: JSON.stringify({ backupId }),
    }),

  /** 概览「待处理」清单（只读聚合，四类来源合成一张表）+ 官方活动速览。 */
  overviewActionables: () =>
    request<{
      items: ActionableItem[];
      pulse: OverviewPulse;
      campaigns: ActivityCampaign[];
      /** 每个账号的活动余量：与 campaigns 同一次检测，号池直接用，不再单独请求 /api/activities。 */
      activityBriefs: Record<string, ActivityBrief>;
    }>("/api/overview/actionables"),

  /** 自动轮换策略与台账（`schedules.json` 的 rotation 段）。 */
  rotation: () => request<RotationState>("/api/rotation"),

  /** 改自动轮换阈值：省略的字段保持原值。 */
  updateRotation: (patch: Partial<RotationPolicy>) =>
    request<RotationState>("/api/rotation", { method: "PUT", body: JSON.stringify(patch) }),

  /** 立即按策略评估一轮；`dryRun=true` 只推演，绝不写客户端。 */
  runRotation: (dryRun = false) =>
    request<{
      skipped: string | null;
      decision: RotationDecision | null;
      executed: boolean;
      detail: string;
      clientRunning: boolean;
      state: RotationState;
    }>(`/api/rotation/run-now${dryRun ? "?dryRun=true" : ""}`, { method: "POST" }),

  /** 号池额度闭环：最近一轮评估的预警 / 出池 / 换号台账。 */
  quota: () => request<QuotaState>("/api/quota"),

  /** 立即评估一轮额度；`dryRun=true` 只推演，不出池也不换号。 */
  evaluateQuota: (dryRun = false) =>
    request<QuotaEvaluateResult>(`/api/quota/evaluate${dryRun ? "?dryRun=true" : ""}`, {
      method: "POST",
    }),

  /** 合并号池：所有已实现作用域的账号合成一张表，平台在 account.platform 里。 */
  mergedAccounts: () => request<{ accounts: Account[] }>("/api/accounts/merged"),

  /**
   * 号池一键刷新：余额问上游、登录态探测一次、昵称头像按客户端现状对账。
   * 返回刷新后的整份列表，前端直接替换，省掉再拉一次 mergedAccounts。
   */
  refreshAccounts: (accountIds: string[] = [], profile = true) =>
    request<{ report: PoolRefreshReport; accounts: Account[] }>("/api/accounts/refresh", {
      method: "POST",
      body: JSON.stringify({ accountIds, profile }),
    }),

  /** 凭据体检：返回全部账号，`gaps` 为空即凭据完整；不含任何凭据内容。 */
  credentialHealth: () =>
    request<CredentialHealth>("/api/accounts/credential-health"),

  /** 登录态诊断：网页版分区归属 + 凭据缺口，纯读。 */
  loginStateDiagnostics: () => request<LoginStateDiagnostics>("/api/diagnostics/login-state"),

  /** 回收站：已软删除、还没到 30 天清理期的账号。 */
  recycleBin: () =>
    request<{ accounts: RecycleBinAccount[] }>("/api/accounts/recycle-bin"),

  restoreAccount: (accountId: string) =>
    request<Account>(`/api/accounts/${accountId}/restore`, { method: "POST" }),

  /** 永久删除：账号行 + 凭据 + 本机网页快照 + 网关/轮换引用，不可恢复。 */
  purgeAccount: (accountId: string) =>
    request<PurgeOneResult>(`/api/accounts/${accountId}/permanent`, { method: "DELETE" }),

  /** 清空回收站：逐条彻底删除，返回部分失败明细。 */
  purgeRecycleBin: () =>
    request<PurgeAllResult>("/api/accounts/recycle-bin/purge", { method: "POST" }),

  /** 各账号积分余额与到期时间（按 accountId 索引）。refresh=true 绕过缓存。 */
  credits: (refresh = false, accountIds?: string[]) => {
    const params = new URLSearchParams();
    if (refresh) params.set("refresh", "true");
    if (accountIds?.length) params.set("accountIds", accountIds.join(","));
    const query = params.toString();
    return request<{ credits: Record<string, CreditInfo> }>(
      `/api/accounts/credits${query ? `?${query}` : ""}`,
    );
  },

  /** 活动检测：每个账号当前能做什么。refresh=true 绕过缓存。 */
  activities: (refresh = false, accountIds?: string[]) => {
    const params = new URLSearchParams();
    if (refresh) params.set("refresh", "true");
    if (accountIds?.length) params.set("accountIds", accountIds.join(","));
    const query = params.toString();
    return request<{
      accounts: AccountActivities[];
      summary: ActivitySummary;
      campaigns: ActivityCampaign[];
      /** 与概览侧栏同一口径的「今日活动」速览，执行完直接回写。 */
      pulse: ActivityPulse;
      detectedAt: string | null;
    }>(`/api/activities${query ? `?${query}` : ""}`);
  },

  /** 活动目录：静态清单，零网络。页面先用它渲染骨架卡片，再被检测结果覆盖。 */
  activityCatalog: () => request<ActivityCatalog>("/api/activities/catalog"),

  /**
   * 执行可自动完成的活动；已完成的后端会自动跳过。
   * `keys` 只执行指定活动（活动详情里的「执行本活动」），省略 = 全量。
   */
  runActivities: (accountIds?: string[], keys?: string[]) =>
    request<ActivityRunReport>("/api/activities/run", {
      method: "POST",
      body: JSON.stringify({ accountIds: accountIds ?? null, keys: keys ?? null }),
    }),

  /** 最近几天的活动执行流水（新的在前）。 */
  activityRuns: (days = 7, limit = 500) =>
    request<ActivityRuns>(`/api/activities/runs?days=${days}&limit=${limit}`),

  /** 今日成效：跳过按「已完成 / 上游暂无 / 缺前置 / 检测失败」拆开。 */
  activityToday: () => request<ActivityToday>("/api/activities/today"),

  /** 按天聚合的活动趋势；`key` 省略 = 目录内全部活动。 */
  activityHistory: (days = 14, key?: string) => {
    const params = new URLSearchParams({ days: String(days) });
    if (key) params.set("key", key);
    return request<ActivityHistory>(`/api/activities/history?${params.toString()}`);
  },

  /** 活动收益总览：今日 / 近 N 天合计 + 按账号与按活动的 Top 5。 */
  activityRewards: (days = 7) =>
    request<ActivityRewards>(`/api/activities/rewards?days=${days}`),

  /** 活动目录版本对比：changed 时页面顶部提示「上游目录可能变了」。 */
  activityCatalogVersion: () =>
    request<ActivityCatalogVersion>("/api/activities/catalog-version"),

  /** 失败重跑：省略 items = 今天所有失败项。 */
  rerunActivities: (items?: Array<{ accountId: string; key: string }>) =>
    request<ActivityRunReport>("/api/activities/rerun", {
      method: "POST",
      body: JSON.stringify({ items: items ?? [] }),
    }),

  /** 登录复检：只读探测登录态，不续期。省略 = 号池全部账号。 */
  probeLogin: (accountIds?: string[]) =>
    request<LoginProbeResult>("/api/accounts/login-probe", {
      method: "POST",
      body: JSON.stringify({ accountIds: accountIds ?? [] }),
    }),

  /** 号池供给指标：只读本地聚合，数据不足的指标为 null。 */
  poolHealth: () => request<PoolHealth>("/api/pool/health"),

  /** 号池洞察：可调度分 / 额度耗尽预测 / 补号计划 / 到期日历（只读）。 */
  poolInsight: (strategy: PoolInsight["strategy"] = "balanced", days: 7 | 30 | 90 = 30) =>
    request<PoolInsight>(`/api/pool/insight?strategy=${strategy}&days=${days}`),

  /** 批量改分组：整批一条审计，返回改完的账号，界面直接替换。 */
  poolGroup: (accountIds: string[], group: string) =>
    request<PoolGroupResult>("/api/pool/group", {
      method: "POST",
      body: JSON.stringify({ accountIds, group }),
    }),

  /** 号池操作审计（新的在前）。 */
  poolAudit: (limit = 50) =>
    request<{ items: PoolAuditEntry[] }>(`/api/pool/audit?limit=${limit}`),

  /** 按审计条目回滚；用户后来改过的号只报冲突，不覆盖。 */
  undoPoolAudit: (auditId: string) =>
    request<PoolAuditUndoResult>(`/api/pool/audit/${auditId}/undo`, { method: "POST" }),

  /** 批量策略列表。 */
  poolPlaybooks: () => request<{ items: PoolPlaybook[] }>("/api/pool/playbooks"),

  /** 新建 / 覆盖一条策略；带 id 即覆盖。 */
  savePoolPlaybook: (body: {
    id?: string;
    name: string;
    filter: Partial<PoolPlaybookFilter>;
    action: PoolPlaybookAction;
    group?: string;
  }) =>
    request<PoolPlaybook>("/api/pool/playbooks", {
      method: "POST",
      body: JSON.stringify(body),
    }),

  deletePoolPlaybook: (id: string) =>
    request<{ deleted: string }>(`/api/pool/playbooks/${id}`, { method: "DELETE" }),

  /** 预览匹配结果（不执行）：界面不自己算第二套筛选。 */
  previewPoolPlaybook: (id: string) =>
    request<PoolPlaybookPreview>(`/api/pool/playbooks/${id}/preview`, { method: "POST" }),

  /** 执行策略：只走后端白名单动作。 */
  runPoolPlaybook: (id: string) =>
    request<PoolPlaybookRun>(`/api/pool/playbooks/${id}/run`, { method: "POST" }),

  /** 把策略挂到计划任务 / 从计划任务摘掉（只动这一条）。 */
  schedulePoolPlaybook: (id: string, enabled: boolean, times: string[] = []) =>
    request<PoolPlaybookSchedule>(`/api/pool/playbooks/${id}/schedule`, {
      method: "POST",
      body: JSON.stringify({ enabled, times }),
    }),

  /** 运维总览：健康中心系统状态一次取齐，全部只读本机数据。 */
  opsSummary: () => request<OpsSummary>("/api/ops/summary"),

  /** 账号稳定度：切换成功率 / 登录失效 / 续期失败 / 网关失败（7 或 30 天）。 */
  poolStability: (days: 7 | 30 = 7) =>
    request<StabilityReport>(`/api/pool/stability?days=${days}`),

  /** 网关隔离台账：只影响网关候选，不影响切号与数据。 */
  poolIsolation: () => request<IsolationOverview>("/api/pool/isolation"),

  /** 人工解除隔离：账号立即回到网关候选。 */
  releaseIsolation: (accountId: string) =>
    request<{ accountId: string; releasedAt: string }>("/api/pool/isolation/release", {
      method: "POST",
      body: JSON.stringify({ accountId }),
    }),

  /** 活动截止雷达：只读本地快照，不触发检测。 */
  activityDeadlines: (days?: number) =>
    request<ActivityDeadlines>(
      `/api/activities/deadlines${days ? `?days=${days}` : ""}`,
    ),

  /** 上游兼容雷达：只读展示，不会触发探测。 */
  compat: () => request<CompatOverview>("/api/compat"),

  /** 立即探测上游结构（5 分钟内去重）。 */
  probeCompat: () =>
    request<CompatOverview>("/api/compat/probe", { method: "POST" }),

  /** 健康事件流：刷新一次本地信号后返回；`state=active` 默认只看未解决。 */
  healthEvents: (state: "active" | "resolved" | "all" = "active", limit = 200) =>
    request<HealthSnapshot>(`/api/health/events?state=${state}&limit=${limit}`),

  /** 确认事件：不再计入「未处理」，信号消失后自动转已解决。 */
  ackHealthEvent: (eventId: string) =>
    request<HealthEvent>(`/api/health/events/${eventId}/ack`, { method: "POST" }),

  /** 稍后提醒：到点后下一次刷新自动回到待处理。 */
  snoozeHealthEvent: (eventId: string, hours = 24) =>
    request<HealthEvent>(`/api/health/events/${eventId}/snooze?hours=${hours}`, {
      method: "POST",
    }),

  /** 执行事件登记的处置动作；动作 id 必须出现在该事件的 actions 里。 */
  actHealthEvent: (eventId: string, action: string) =>
    request<{ ok: boolean; message: string; event: HealthEvent }>(
      `/api/health/events/${eventId}/act`,
      { method: "POST", body: JSON.stringify({ action }) },
    ),

  /** 一键号池体检：登录复检 + 凭据验活 + 供给/隔离；fix 只触发安全白名单。 */
  poolCheckup: (body: { accountIds?: string[]; fix?: boolean } = {}) =>
    request<PoolCheckupReport>("/api/pool/checkup", {
      method: "POST",
      body: JSON.stringify({ fix: false, ...body }),
    }),

  /** 立即执行一轮自动处置；`force=true` 供用户显式点击，仍受白名单与安全上限约束。 */
  healthAutoDispose: (force = true) =>
    request<HealthAutoDisposeResult>(
      `/api/health/auto-dispose${force ? "?force=true" : ""}`,
      { method: "POST" },
    ),

  /** 最近的自动处置记录（只读，新的在前）。 */
  healthAutoActions: (limit = 8) =>
    request<{ items: HealthAutoAction[]; total: number; checkedAt: string }>(
      `/api/health/auto-actions?limit=${limit}`,
    ),

  /** 某个事件的处置审计（新的在前）。 */
  healthEventActions: (eventId: string, limit = 20) =>
    request<{ items: HealthActionLog[] }>(
      `/api/health/events/${eventId}/actions?limit=${limit}`,
    ),

  /** 批量确认 / 稍后提醒。 */
  bulkHealthEvents: (ids: string[], op: "ack" | "snooze", hours = 24) =>
    request<{ ok: boolean; done: number; skipped: number }>("/api/health/events/bulk", {
      method: "POST",
      body: JSON.stringify({ ids, op, hours }),
    }),

  /** 凭据巡检：due 只续快到期的，force 全部尝试续期，check 只验活。 */
  refreshCredentials: (mode: "due" | "force" | "check", accountIds?: string[]) =>
    request<CredentialRefreshReport>("/api/credentials/refresh", {
      method: "POST",
      body: JSON.stringify({ mode, accountIds: accountIds ?? null }),
    }),

  /** 某个号最近 20 次巡检的时间线（只读、不含 token）。 */
  credentialProbes: (accountId: string, limit = 20) =>
    request<{ items: CredentialProbeEntry[]; total: number }>(
      `/api/accounts/${accountId}/credential-probes?limit=${limit}`,
    ),

  /** 账号时间线：巡检 / 切号 / 活动 / 健康事件合并成一页（只读，不含 token）。 */
  accountTimeline: (
    accountId: string,
    options: { limit?: number; before?: string | null } = {},
  ) => {
    const params = new URLSearchParams({ limit: String(options.limit ?? 40) });
    if (options.before) params.set("before", options.before);
    return request<AccountTimeline>(
      `/api/accounts/${accountId}/timeline?${params.toString()}`,
    );
  },

  /** 手动解除熔断：清掉连续失败计数，恢复自动续期。 */
  clearCredentialFailures: (accountId: string) =>
    request<{ ok: boolean }>(`/api/accounts/${accountId}/credential-failures`, {
      method: "DELETE",
    }),

  /** 一键诊断：六步找出凭据为什么不能用（不续期）。 */
  diagnoseCredential: (accountId: string) =>
    request<CredentialDiagnoseResult>(
      `/api/accounts/${accountId}/credential-diagnose`,
      { method: "POST" },
    ),

  /** 净收益：活动收益 − 积分消耗，附当日消耗异常判定（同平台账本）。 */
  usageNetValue: (days = 7) =>
    request<NetValueReport>(`/api/usage/net-value?days=${days}`),

  /** 各账号请求与积分消耗的合并视图。refresh=true 绕过缓存。 */
  usage: (refresh = false, accountIds?: string[]) => {
    const params = new URLSearchParams();
    if (refresh) params.set("refresh", "true");
    if (accountIds?.length) params.set("accountIds", accountIds.join(","));
    const query = params.toString();
    return request<{ accounts: AccountUsage[]; summary: UsageSummary }>(
      `/api/usage${query ? `?${query}` : ""}`,
    );
  },

  /** 一次计费请求在本机还原出的对话（requestId 即本机 conversationRequestId）。 */
  usageRequestTurn: (accountId: string, requestId: string) =>
    request<UsageRequestTurn>(
      `/api/usage/requests/${encodeURIComponent(requestId)}?accountId=${encodeURIComponent(accountId)}`,
    ),

  /** 批量取一页明细的对话摘要（首条提问 + 末条回答）。 */
  usageTurns: (accountId: string, requestIds: string[]) => {
    const params = new URLSearchParams({ accountId });
    if (requestIds.length) params.set("ids", requestIds.join(","));
    return request<{ accountId: string; turns: Record<string, UsageTurnBrief> }>(
      `/api/usage/turns?${params.toString()}`,
    );
  },

  /** 读某账号下某条会话的完整对话正文（含归属校验）。 */
  conversationMessages: (accountId: string, conversationId: string) =>
    request<{
      accountId: string;
      conversationId: string;
      messages: ConversationMessage[];
    }>(
      `/api/sessions/${encodeURIComponent(accountId)}/${encodeURIComponent(
        conversationId,
      )}/messages`,
    ),

  importAccount: (scope?: string) =>
    request<{ created: boolean; restored: boolean; merged: number; account: Account }>(
      "/api/accounts/import",
      {
        method: "POST",
        body: JSON.stringify(scope ? { scope } : {}),
      },
    ),

  /** JSON 粘贴导入：内容自动识别平台，不需要选。 */
  importJsonAccount: (content: string) =>
    request<{ created: boolean; restored: boolean; merged: number; account: Account }>(
      "/api/accounts/import-json",
      {
        method: "POST",
        body: JSON.stringify({ content }),
      },
    ),

  /** 导出选中账号（含登录凭据）。空选择后端会返回 400。 */
  exportAccounts: (accountIds: string[]) =>
    request<AccountBundle>("/api/accounts/export", {
      method: "POST",
      body: JSON.stringify({ accountIds }),
    }),

  /** 导入本工具导出的账号包；逐条处理，坏条目只记进 errors。 */
  importAccountBundle: (content: string) =>
    request<AccountBundleImportResult>("/api/accounts/import-bundle", {
      method: "POST",
      body: JSON.stringify({ content }),
    }),

  /** 合并同一个号的多个条目：后端保留最近使用的一条，其余进回收站（可找回）。 */
  mergeAccounts: (scope: string, accountIds: string[], fields: Record<string, string> = {}) =>
    request<MergeAccountsResult>("/api/accounts/merge", {
      method: "POST",
      body: JSON.stringify({ scope, accountIds, fields }),
    }),

  /** 号池同号探测（只读）：给列表打「同号 ×N」角标，失败时前端静默降级。 */
  accountDuplicates: () =>
    request<{ groups: PoolCheckupDuplicateGroup[]; count: number }>(
      "/api/accounts/duplicates",
    ),

  oauthStart: () =>
    request<{ loginId: string; verificationUri: string; expiresIn: number }>("/api/oauth/start", {
      method: "POST",
    }),

  oauthStatus: (loginId: string) =>
    request<{ done: boolean; result?: { created: boolean; restored: boolean; account: Account }; error?: string }>(
      `/api/oauth/status?loginId=${encodeURIComponent(loginId)}`,
    ),

  /** Trae 扫码登录：发起（后端读 storage.json 设备身份 + 占 17388 端口）。 */
  traeOauthStart: () =>
    request<{ loginId: string; verificationUri: string; expiresIn: number; port: number }>(
      "/api/trae/oauth/start",
      { method: "POST" },
    ),

  /** Trae 扫码登录：轮询结果。 */
  traeOauthStatus: (loginId: string) =>
    request<{ done: boolean; result?: { created: boolean; restored: boolean; account: Account }; error?: string }>(
      `/api/trae/oauth/status?loginId=${encodeURIComponent(loginId)}`,
    ),

  /** Trae 扫码登录：取消（释放 17388 端口）。 */
  traeOauthCancel: (loginId: string) =>
    request<{ ok: boolean }>(`/api/trae/oauth/cancel?loginId=${encodeURIComponent(loginId)}`, {
      method: "POST",
    }),

  updateNote: (accountId: string, note: string) =>
    request<Account>(`/api/accounts/${accountId}/note`, {
      method: "PATCH",
      body: JSON.stringify({ note }),
    }),

  /** 设账号分组。空串 = 未分组。 */
  updateGroup: (accountId: string, group: string) =>
    request<Account>(`/api/accounts/${accountId}/group`, {
      method: "PATCH",
      body: JSON.stringify({ group }),
    }),

  deleteAccount: (accountId: string) =>
    request<{ ok: boolean }>(`/api/accounts/${accountId}`, { method: "DELETE" }),

  /** `slot` 不传 = 该平台默认位；只读 / 未适配的位会被后端拒绝。 */
  switchAccount: (
    accountId: string,
    scope?: string,
    relaunch = true,
    slot?: string,
    leaveStopped = false,
  ) =>
    request<SwitchReport>("/api/switch", {
      method: "POST",
      body: JSON.stringify({ scope, accountId, relaunch, slot, leaveStopped }),
    }),

  /** 切换任务历史；不传 scope = 合并号池口径（所有已实现作用域）。 */
  switchHistory: (scope?: string, limit = 20) => {
    const params = new URLSearchParams({ limit: String(limit) });
    if (scope) params.set("scope", scope);
    return request<{ jobs: SwitchJob[] }>(`/api/switch/history?${params.toString()}`);
  },

  /** 切换前迁移预检（只读推演，不写任何文件）。 */
  migrationPreview: (accountId: string, scope: string) => {
    const params = new URLSearchParams();
    params.set("scope", scope);
    params.set("accountId", accountId);
    return request<MigrationPreview>(`/api/migration/preview?${params.toString()}`);
  },

  createBackup: (scope: string, note = "") =>
    request<Snapshot>("/api/backups", {
      method: "POST",
      body: JSON.stringify({ scope, note }),
    }),

  verifyBackup: (snapshotId: string) =>
    request<{ id: string; verified: boolean }>(`/api/backups/${snapshotId}/verify`, {
      method: "POST",
    }),

  /** 全局备份：分区清单（含「是否含凭据」）+ 已有备份点。 */
  globalBackups: (limit = 50) =>
    request<GlobalBackupOverview>(`/api/backups/global?limit=${limit}`),

  /** 恢复演练：在临时目录还原一份并逐项校验，绝不覆盖现网数据。 */
  rehearseBackup: (snapshotId: string) =>
    request<RestoreRehearsal>(`/api/backups/global/${snapshotId}/rehearse`, {
      method: "POST",
    }),

  /** 按分区备份本工具自己的数据；勾了含凭据的分区必须传 confirmCredentials=true。 */
  createGlobalBackup: (parts: string[], note = "", confirmCredentials = false) =>
    request<Snapshot>("/api/backups/global", {
      method: "POST",
      body: JSON.stringify({ parts, note, confirmCredentials }),
    }),

  /** 登记「下次启动时从全局备份恢复」；不会立即覆盖数据。 */
  stageGlobalRestore: (snapshotId: string) =>
    request<{ pending: RestorePending; restartRequired: boolean }>(
      `/api/backups/global/${snapshotId}/restore`,
      { method: "POST" },
    ),

  /** 待执行恢复 + 上次恢复结果（启动后读）。 */
  restoreStatus: () =>
    request<{ pending: RestorePending | null; result: RestoreResult | null }>(
      "/api/restore/status",
    ),

  cancelRestore: () =>
    request<{ ok: boolean }>("/api/restore/pending", { method: "DELETE" }),

  /** 网关状态：配置 + 是否在监听 + 计数 + 模型目录。 */
  gatewayStatus: () => request<GatewayStatus>("/api/gateway/status"),

  /** 用量预测：趋势、每号耗尽日、每把 Key 的今日预算（只读，不触发积分查询）。 */
  gatewayForecast: (days = 14) =>
    request<GatewayForecast>(`/api/gateway/forecast?days=${days}`),

  /** 改网关配置（局部更新，改完立即生效：按下开关就会起停网关端口）。 */
  gatewayConfig: (patch: GatewayConfigPatch) =>
    request<GatewayStatus>("/api/gateway/config", {
      method: "PUT",
      body: JSON.stringify(patch),
    }),

  gatewayKeys: () => request<{ keys: GatewayKey[] }>("/api/gateway/keys"),

  /** 签发 Key：明文只在这次响应里出现，弹窗关掉就再也看不到。 */
  createGatewayKey: (options: {
    label: string;
    scope?: string;
    capabilities?: string[];
    models?: string[];
    dailyTokenLimit?: number;
    dailyRequestLimit?: number;
    rpmLimit?: number;
  }) =>
    request<{ key: string; record: GatewayKey }>("/api/gateway/keys", {
      method: "POST",
      body: JSON.stringify(options),
    }),

  /** 改 Key 的备注 / 模型范围 / 额度：Key 与明文不变，所以不必重签、客户端不用改配置。 */
  updateGatewayKey: (
    keyId: string,
    patch: {
      label?: string;
      scope?: string;
      capabilities?: string[];
      models?: string[];
      dailyTokenLimit?: number;
      dailyRequestLimit?: number;
      rpmLimit?: number;
    },
  ) =>
    request<{ record: GatewayKey }>(`/api/gateway/keys/${keyId}`, {
      method: "PUT",
      body: JSON.stringify(patch),
    }),

  /** 吊销：停用这把 Key，但保留记录与用量。 */
  revokeGatewayKey: (keyId: string) =>
    request<{ record: GatewayKey }>(`/api/gateway/keys/${keyId}/revoke`, { method: "POST" }),

  /** 恢复：把已吊销的 Key 重新变成有效（记录与用量都在）。 */
  restoreGatewayKey: (keyId: string) =>
    request<{ record: GatewayKey }>(`/api/gateway/keys/${keyId}/restore`, { method: "POST" }),

  /** 删除：把记录从列表里彻底清掉（只能删已吊销的 Key）。 */
  deleteGatewayKey: (keyId: string) =>
    request<{ record: GatewayKey }>(`/api/gateway/keys/${keyId}`, { method: "DELETE" }),

  /** 单把 Key 的用量分解（最近请求 + 按模型 + 按小时）。 */
  gatewayKeyUsage: (keyId: string, limit = 20) =>
    request<GatewayKeyUsage>(
      `/api/gateway/keys/${encodeURIComponent(keyId)}/usage?limit=${limit}`,
    ),

  /** 最近的请求日志；`filters` 可只看某把 Key / 某个客户端传入的会话标识。 */
  gatewayLogs: (limit = 50, filters: { keyId?: string; sessionId?: string } = {}) => {
    const params = new URLSearchParams({ limit: String(limit) });
    if (filters.keyId) params.set("keyId", filters.keyId);
    if (filters.sessionId) params.set("sessionId", filters.sessionId);
    return request<{ logs: GatewayLogEntry[] }>(`/api/gateway/logs?${params.toString()}`);
  },

  /** 导出当前保留的日志为 CSV；浏览器直接打开这个地址就会下载。 */
  gatewayLogsExportUrl: (filters: { keyId?: string; sessionId?: string } = {}) => {
    const params = new URLSearchParams();
    if (filters.keyId) params.set("keyId", filters.keyId);
    if (filters.sessionId) params.set("sessionId", filters.sessionId);
    const query = params.toString();
    return `/api/gateway/logs/export${query ? `?${query}` : ""}`;
  },

  clearGatewayLogs: () =>
    request<{ removed: number }>("/api/gateway/logs", { method: "DELETE" }),

  /** 强制刷新上游模型目录（绕过 10 分钟缓存）。 */
  refreshGatewayModels: () =>
    request<{ models: GatewayCatalogModel[]; fresh: boolean }>("/api/gateway/models/refresh", {
      method: "POST",
    }),

  /** 账号池状态：每账号可用性、冷却剩余、积分（只读缓存）与人工处置。 */
  gatewayPool: () => request<GatewayPool>("/api/gateway/pool"),

  /** 排除 / 恢复某账号；或设为 / 取消「指定账号偏好」（两个字段都可选，只传要动的那项）。 */
  updateGatewayPoolAccount: (
    accountId: string,
    patch: { excluded?: boolean; preferred?: boolean },
  ) =>
    request<GatewayPool>(`/api/gateway/pool/accounts/${accountId}`, {
      method: "PUT",
      body: JSON.stringify(patch),
    }),

  /** 探测某账号：成功即解除它的冷却，结果同时进请求日志。 */
  probeGatewayAccount: (accountId: string, model: string) =>
    request<GatewayProbeResult>("/api/gateway/pool/probe", {
      method: "POST",
      body: JSON.stringify({ accountId, model }),
    }),

  // 文档与接口清单都是后端运行期读出来的，新增 md 或新增路由后刷新即可见。
  // no-store：Wiki 的判据是「改完文件刷新即生效」，浏览器缓存在这里会直接破坏它。
  docs: () => request<{ root: string | null; files: DocEntry[] }>("/api/docs", { cache: "no-store" }),

  docContent: (path: string) =>
    request<DocContent>(`/api/docs/content?path=${encodeURIComponent(path)}`, {
      cache: "no-store",
    }),

  /** 运行期接口规格：接口文档页直接渲染它，不再依赖 Swagger UI 静态资源。 */
  openapi: () => request<OpenApiSpec>("/api/openapi.json"),

  logFiles: () => request<{ dir: string; files: LogFile[] }>("/api/logs/files"),

  logs: (query: LogQuery) => {
    const params = new URLSearchParams();
    params.set("page", String(query.page ?? 1));
    params.set("page_size", String(query.pageSize ?? 50));
    if (query.level) params.set("level", query.level);
    if (query.keyword) params.set("keyword", query.keyword);
    if (query.file) params.set("file", query.file);
    return request<LogPage>(`/api/logs?${params.toString()}`);
  },

  /** 会话同步概况：每号已镜像 / 待应用 / 冲突 + 网页版快照能力。 */
  syncStatus: (scope: string) =>
    request<SyncStatus>(`/api/sync/status?scope=${encodeURIComponent(scope)}`),

  /** 某账号的会话镜像清单（含冲突标记）。 */
  syncItems: (accountId: string, scope?: string) => {
    const params = new URLSearchParams({ accountId });
    if (scope) params.set("scope", scope);
    return request<{ scope: string; accountId: string; items: SyncItem[] }>(
      `/api/sync/items?${params.toString()}`,
    );
  },

  /** 立即采集一次会话镜像（只读，客户端运行中也安全）。 */
  syncCapture: (accountId: string, scope?: string) =>
    request<SyncReport>("/api/sync/capture", {
      method: "POST",
      body: JSON.stringify({ accountId, scope: scope ?? "" }),
    }),

  /** 把镜像补进客户端；`dryRun` 默认 true，只推演不落盘。 */
  syncApply: (accountId: string, dryRun = true, scope?: string) =>
    request<SyncReport>("/api/sync/apply", {
      method: "POST",
      body: JSON.stringify({ accountId, scope: scope ?? "", dryRun }),
    }),

  /** 解决一条冲突：保留本地 / 用镜像覆盖 / 两者都留。 */
  syncResolve: (
    accountId: string,
    stableKey: string,
    action: "keepSource" | "keepMirror" | "keepBoth",
    scope?: string,
  ) =>
    request<SyncReport>("/api/sync/conflicts/resolve", {
      method: "POST",
      body: JSON.stringify({ accountId, stableKey, action, scope: scope ?? "" }),
    }),
};

/**
 * 绝对时间（本地时区，月-日 时:分）。用于「下次什么时候再试」这类**未来**时间点：
 * 相对说法（刚才 / N 分钟前）对未来的时间点没有意义。
 */
export function formatClock(iso: string | null): string {
  if (!iso) return t("api.never");
  return new Date(iso).toLocaleString(localeTag(), {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  });
}

export function formatTime(iso: string | null): string {
  if (!iso) return t("api.never");
  const date = new Date(iso);
  const diff = Date.now() - date.getTime();
  const minute = 60_000;
  const hour = 60 * minute;
  const day = 24 * hour;
  // 未来时间点（下次补跑、稍后提醒到期）统一走绝对时间，不再显示成「刚刚」。
  if (diff < 0) return formatClock(iso);
  if (diff < minute) return t("api.justNow");
  if (diff < hour) return t("api.minutesAgo", { count: Math.floor(diff / minute) });
  if (diff < day) return t("api.hoursAgo", { count: Math.floor(diff / hour) });
  if (diff < 30 * day) return t("api.daysAgo", { count: Math.floor(diff / day) });
  return date.toLocaleDateString(localeTag());
}

/**
 * 到期时间展示：unix 秒 → 「剩 3 天」/「今天到期」/「已过期」/ 具体日期。
 * 积分到期是用户决策的关键信息，必须一眼看出紧迫度。
 */
export function formatExpiry(epochSeconds: number | null): string {
  if (!epochSeconds) return t("api.noExpiry");
  const diffMs = epochSeconds * 1000 - Date.now();
  const day = 24 * 3600 * 1000;
  if (diffMs <= 0) return t("api.expired");
  if (diffMs < day) return t("api.expiresToday");
  const days = Math.floor(diffMs / day);
  if (days <= 30) return t("api.daysLeft", { days });
  return new Date(epochSeconds * 1000).toLocaleDateString(localeTag());
}

export function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}

/**
 * 积分 / 余额这类金额数字的展示：统一精度，去掉浮点累加误差与多余尾随零。
 *
 * - 先四舍五入到 2 位小数，抹平 `7154.650000000001` 这种累加误差；
 * - 整数（`432.0` → `432`）不显示小数；
 * - 非整数最多保留 2 位，并去掉尾随零（`1448.60` → `1448.6`，`1448.62` → `1448.62`）。
 */
export function formatAmount(value: number): string {
  const rounded = Math.round(value * 100) / 100;
  if (Number.isInteger(rounded)) return String(rounded);
  return String(parseFloat(rounded.toFixed(2)));
}
