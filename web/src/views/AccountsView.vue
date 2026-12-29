<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, watch } from "vue";
import { useRoute, useRouter } from "vue-router";
import {
  AlertTriangle,
  CheckSquare,
  ClipboardPaste,
  Coins,
  Download,
  FileUp,
  History,
  LayoutGrid,
  Loader2,
  MinusSquare,
  QrCode,
  RefreshCw,
  RotateCcw,
  Rows3,
  Search,
  ShieldCheck,
  Shuffle,
  Sparkles,
  Square,
  Tags,
  Trash2,
  UserPlus,
  Wallet,
  Wrench,
  X,
} from "lucide-vue-next";
import AccountCard from "../components/AccountCard.vue";
import AnimatedNumber from "../components/AnimatedNumber.vue";
import ConfirmDialog from "../components/ConfirmDialog.vue";
import CredentialDiagnoseDialog from "../components/CredentialDiagnoseDialog.vue";
import CredentialHistoryDialog from "../components/CredentialHistoryDialog.vue";
import AccountTimelineDialog from "../components/AccountTimelineDialog.vue";
import StabilityDrawer from "../components/stability/StabilityDrawer.vue";
import PoolInsightPanel from "../components/pool/PoolInsightPanel.vue";
import PoolAuditDrawer from "../components/pool/PoolAuditDrawer.vue";
import PoolPlaybookDrawer from "../components/pool/PoolPlaybookDrawer.vue";
import MergeFieldsDialog from "../components/pool/MergeFieldsDialog.vue";
import EmptyState from "../components/EmptyState.vue";
import NoteDialog from "../components/NoteDialog.vue";
import PageHeader from "../components/PageHeader.vue";
import SectionCard from "../components/SectionCard.vue";
import OAuthLoginDialog from "../components/OAuthLoginDialog.vue";
import OnboardingChecklist from "../components/onboarding/OnboardingChecklist.vue";
import SelectMenu from "../components/SelectMenu.vue";
import {
  api,
  formatAmount,
  type Account,
  type CredentialRefreshReport,
  type MigrationPreview,
  type PoolCheckupDuplicateGroup,
  type PoolCheckupIssue,
  type PoolCheckupReport,
  type PoolHealth,
  type RecycleBinAccount,
  type StabilityAccount,
  type IsolationItem,
  type SyncAccountStatus,
} from "../api";
import {
  accounts,
  activityBriefs,
  activityPulse,
  attentionCount,
  clientDetections,
  clientHost,
  credentialHealth,
  credentialIssueAccounts,
  credits,
  creditsLoading,
  detection,
  loadCredits,
  loadDetection,
  loadPoolInsight,
  loading,
  poolInsight,
  poolInsightById,
  poolInsightDays,
  poolInsightError,
  poolInsightLoading,
  poolInsightStrategy,
  poolRefreshedAt,
  poolRefreshing,
  refreshAll,
  refreshPool,
  refreshPoolLive,
  scopedPath,
  switchBlockedAction,
  switchBlockedReason,
  syncError,
} from "../stores/app";
import { track } from "../lib/metrics";
import { openSwitch, switchFlow } from "../lib/switchFlow";
import { localeTag, t, type MessageKey } from "../lib/i18n";
import { useOverlayDismiss } from "../lib/overlay";
import {
  ABNORMAL_ORDER,
  GROUP_NONE,
  LOW_CREDITS,
  abnormalKinds,
  buildIndex,
  filterAccounts,
  platformLabel,
  type AbnormalKind as AccountAbnormalKind,
  type AccountFilterState,
  type BandFilter,
  type FilterContext,
} from "../lib/accountFilter";
import { pushToast, toastError, toastSuccess } from "../lib/toast";
import { rememberCheckup } from "../lib/poolPulse";
import { BAND_LABEL } from "../lib/poolBands";
import { runTask } from "../stores/tasks";

const keyword = ref("");
const sortBy = ref<"recent" | "name" | "credits" | "expiry" | "activity" | "score">("recent");
const platformFilter = ref<"all" | "workbuddy" | "trae">("all");
/** 分组筛选：空串 = 全部分组，GROUP_NONE = 未分组，其余是分组名本身。 */
const groupFilter = ref("");
const importing = ref(false);
const exporting = ref(false);
/** 凭据巡检进行中的模式：check 验活 / due 续期，null 表示空闲。 */
const credentialBusy = ref(false);

/**
 * 筛选口径：点顶部健康度卡片或卡片上的风险徽标即可筛出同一类账号。
 * - 风险（credential / expiring / low）：只在有值时筛，没值禁用整块点击；
 * - 正面口径（usable / today）：筛可用账号 / 有活动余量的账号；
 * - total 是「号池总数」专用：点它不是筛，而是清空筛选回到全部。
 */
type RiskKey = "" | "credential" | "expiring" | "low" | "usable" | "today" | "renew" | "relogin";
type FilterKey = RiskKey | "total";
const riskFilter = ref<RiskKey>("");

/**
 * 可调度分档筛选：与洞察面板同一个值，点面板上的档位就是设置它。
 * 分档来自后端洞察（与网关选号同源），前端不自己再算「能不能用」。
 */
const bandFilter = ref<BandFilter>("");

/** 只看还能自动做活动的账号：与 KPI 的「今日待做」可叠加，互不替代。 */
const onlyAuto = ref(false);

/**
 * 只看异常：把「登录失效 / 设备异常 / 需重登 / 续期熔断 / 凭据异常 / 积分快到期」
 * 收成一个开关。风险筛选一次只能选一种，这里是「先看有问题的」那一步。
 */
const onlyAbnormal = ref(false);

/**
 * 异常分型：把「只看异常」拆成 5 类，点某一类就只看这一类。
 * 判定字段与「只看异常」、健康中心、凭据体检完全同源，不另算一套口径。
 */
type AbnormalKind = AccountAbnormalKind;
const abnormalKind = ref<AbnormalKind | "">("");

/** 登录态筛选：与凭据风险筛选独立叠加，四态 + 全部。 */
type LoginFilter = "" | "valid" | "expiring" | "invalid" | "blocked";
const loginFilter = ref<LoginFilter>("");

const loginOptions = computed<Array<{ value: LoginFilter; label: string }>>(() => [
  { value: "", label: t("accounts.login.filterAll") },
  { value: "valid", label: t("accounts.login.filterValid") },
  { value: "expiring", label: t("accounts.login.filterExpiring") },
  { value: "invalid", label: t("accounts.login.filterInvalid") },
  { value: "blocked", label: t("accounts.login.filterBlocked") },
]);

/** 低积分阈值：低于它算「快用完了」，只做提醒不做判断依据。 */

/** 列表分页：账号多时不再一次渲染全部卡片。 */
const PAGE_SIZE = 24;
const pageSize = ref(PAGE_SIZE);

/** 今日待做 / 网关等汇总来自概览接口，取不到就整块不显示，不编数字。 */
const VIEW_KEY = "chaierww.pool-view";

interface PoolViewPrefs {
  keyword: string;
  sortBy: "recent" | "name" | "credits" | "expiry" | "activity" | "score";
  platform: "all" | "workbuddy" | "trae";
  risk: RiskKey;
  /** 只看还能自动做活动的账号。 */
  onlyAuto: boolean;
  /** 只看异常账号（登录 / 凭据 / 续期 / 积分快到期）。 */
  onlyAbnormal: boolean;
  /** 异常分型：空串 = 不分型，其余只筛这一类。 */
  abnormalKind: AbnormalKind | "";
  /** 分组筛选：空串 / GROUP_NONE / 分组名。 */
  group: string;
  /** 可调度分档筛选：空串 = 不限。 */
  band: string;
}

/** 读回上次的筛选/排序；坏数据直接忽略，不让它把页面卡住。 */
function readViewPrefs(): void {
  try {
    const raw = localStorage.getItem(VIEW_KEY);
    if (!raw) return;
    const data = JSON.parse(raw) as Partial<PoolViewPrefs>;
    if (typeof data.keyword === "string") keyword.value = data.keyword;
    if (["recent", "name", "credits", "expiry", "activity", "score"].includes(data.sortBy ?? "")) {
      sortBy.value = data.sortBy as PoolViewPrefs["sortBy"];
    }
    if (["primary", "backup", "watch", "cooling"].includes(data.band ?? "")) {
      bandFilter.value = data.band as BandFilter;
    }
    if (typeof data.onlyAuto === "boolean") onlyAuto.value = data.onlyAuto;
    if (typeof data.onlyAbnormal === "boolean") onlyAbnormal.value = data.onlyAbnormal;
    if ((ABNORMAL_ORDER as string[]).includes(data.abnormalKind ?? "")) {
      abnormalKind.value = data.abnormalKind as AbnormalKind;
    }
    if (typeof data.group === "string") groupFilter.value = data.group;
    if (["all", "workbuddy", "trae"].includes(data.platform ?? "")) {
      platformFilter.value = data.platform as PoolViewPrefs["platform"];
    }
    const storedRisk = data.risk as string | undefined;
    if (
      ["", "credential", "expiring", "low", "usable", "today", "renew", "relogin"].includes(
        storedRisk ?? "",
      )
    ) {
      riskFilter.value = (storedRisk ?? "") as RiskKey;
    }
  } catch {
    localStorage.removeItem(VIEW_KEY);
  }
}

readViewPrefs();

// URL 上的 ?risk= 预置筛选优先级高于 localStorage：概览等页面点「凭据异常」跳过来
// 时带上参数，号池页直接落到对应筛选，不用再手点一次。合法值才认，非法忽略。
const route = useRoute();
const router = useRouter();
const RISK_KEYS: RiskKey[] = ["credential", "expiring", "low", "usable", "today", "renew", "relogin"];
if (route.query.risk === "relogin") {
  riskFilter.value = "credential";
} else if (
  typeof route.query.risk === "string" &&
  (RISK_KEYS as string[]).includes(route.query.risk)
) {
  riskFilter.value = route.query.risk as RiskKey;
}

watch(
  [
    keyword,
    sortBy,
    platformFilter,
    riskFilter,
    onlyAuto,
    onlyAbnormal,
    abnormalKind,
    groupFilter,
    bandFilter,
  ],
  () => {
    pageSize.value = PAGE_SIZE;
    localStorage.setItem(
      VIEW_KEY,
      JSON.stringify({
        keyword: keyword.value,
        sortBy: sortBy.value,
        platform: platformFilter.value,
        risk: riskFilter.value,
        onlyAuto: onlyAuto.value,
        onlyAbnormal: onlyAbnormal.value,
        abnormalKind: abnormalKind.value,
        group: groupFilter.value,
        band: bandFilter.value,
      } satisfies PoolViewPrefs),
    );
  },
);

// 分组被清空或改名后，遗留的筛选值会让列表恒为空：发现筛选值已不存在就退回全部。
watch(accounts, (list) => {
  if (!groupFilter.value || groupFilter.value === GROUP_NONE) return;
  if (!list.some((item) => item.groupName === groupFilter.value)) groupFilter.value = "";
});

const jsonDialog = reactive({
  open: false,
  busy: false,
  content: "",
  fileName: "",
  error: "",
});

const oauthOpen = ref(false);
const oauthPlatform = ref<"workbuddy" | "trae">("workbuddy");

/** 多选：批量刷新积分 / 批量删除。 */
const selectedIds = ref<Set<string>>(new Set());
const selectedCount = computed(() => selectedIds.value.size);

function toggleSelect(account: Account): void {
  const next = new Set(selectedIds.value);
  if (next.has(account.id)) next.delete(account.id);
  else next.add(account.id);
  selectedIds.value = next;
}

function clearSelection(): void {
  selectedIds.value = new Set();
}

/** 备注编辑对话框。 */
const noteDialog = reactive({
  open: false,
  busy: false,
  account: null as Account | null,
  value: "",
});

function openNote(account: Account): void {
  noteDialog.account = account;
  noteDialog.value = account.note;
  noteDialog.open = true;
}

/** 只读诊断弹层：记录目标号，具体请求由弹层自己发。 */
const diagnoseDialog = ref<{ open: boolean; account: Account | null }>({
  open: false,
  account: null,
});

/** 巡检历史弹层：同上。 */
const historyDialog = ref<{ open: boolean; account: Account | null }>({
  open: false,
  account: null,
});

/** 账号时间线弹层：诊断 / 巡检历史里都可跳进来，看这个号都发生过什么。 */
const timelineDialog = ref<{ open: boolean; account: Account | null }>({
  open: false,
  account: null,
});

function openTimeline(account: Account): void {
  timelineDialog.value = { open: true, account };
}

/** 从诊断弹层跳时间线：先收起诊断，避免两层弹层叠在一起。 */
function openTimelineFromDiagnose(): void {
  const account = diagnoseDialog.value.account;
  diagnoseDialog.value.open = false;
  if (account) openTimeline(account);
}

function openDiagnose(account: Account): void {
  diagnoseDialog.value = { open: true, account };
}

function openHistory(account: Account): void {
  historyDialog.value = { open: true, account };
}

async function saveNote(note: string): Promise<void> {
  const account = noteDialog.account;
  if (!account) return;
  noteDialog.busy = true;
  try {
    await api.updateNote(account.id, note);
    noteDialog.open = false;
    toastSuccess(t("accounts.noteSaved"));
    await refreshAll();
  } catch (error) {
    toastError((error as Error).message);
  } finally {
    noteDialog.busy = false;
  }
}

function askBatchDelete(): void {
  if (!selectedIds.value.size) return;
  confirm.account = null;
  confirm.mode = "batch-delete";
  confirm.open = true;
}

/** 分组筛选选项：全部分组 / 未分组 / 号池里出现过的分组名（字母序）。 */
const groupOptions = computed<Array<{ value: string; label: string }>>(() => {
  const names = [...new Set(accounts.value.map((item) => item.groupName).filter(Boolean))].sort(
    (a, b) => a.localeCompare(b, localeTag()),
  );
  return [
    { value: "", label: t("accounts.groupAll") },
    { value: GROUP_NONE, label: t("accounts.groupNone") },
    ...names.map((name) => ({ value: name, label: name })),
  ];
});

/** 设分组弹窗：批量给选中账号打同一个标签，空串 = 移出分组。 */
const groupDialog = reactive({
  open: false,
  busy: false,
  value: "",
  ids: [] as string[],
});

function openGroup(ids: string[]): void {
  const targets = [...new Set(ids)];
  if (!targets.length) return;
  groupDialog.ids = targets;
  // 只选一个号时带出它当前的分组；批量时留空，避免把一组号一起塞进别人的标签。
  groupDialog.value =
    targets.length === 1
      ? accounts.value.find((item) => item.id === targets[0])?.groupName ?? ""
      : "";
  groupDialog.open = true;
}

async function saveGroup(value: string): Promise<void> {
  const targets = groupDialog.ids;
  if (!targets.length) return;
  groupDialog.busy = true;
  try {
    // 整批一次写：后端只记一条审计，回滚时一次退回，不用逐个号点。
    const result = await api.poolGroup(targets, value);
    groupDialog.open = false;
    toastSuccess(
      t("accounts.groupSaved", {
        count: result.updated,
        group: value || t("accounts.groupNone"),
      }),
    );
    // refreshAll 已含洞察：卡片分档、顶部统计与侧栏角标同时更新，不留两套口径。
    await refreshAll();
  } catch (error) {
    toastError((error as Error).message);
  } finally {
    groupDialog.busy = false;
  }
}

/** 巡检结论 → 提示文案。单号只报结论，多号报汇总。 */
const CREDENTIAL_RESULT_KEYS: Record<string, MessageKey> = {
  refreshed: "accounts.credential.result.refreshed",
  ok: "accounts.credential.result.ok",
  noop: "accounts.credential.result.noop",
  relogin_required: "accounts.credential.result.relogin",
  unsupported: "accounts.credential.result.unsupported",
  failed: "accounts.credential.result.failed",
};

function credentialReportText(report: CredentialRefreshReport): string {
  if (report.results.length === 1) {
    const result = report.results[0];
    const key = CREDENTIAL_RESULT_KEYS[result.status] ?? "accounts.credential.result.noop";
    return t(key, { name: result.displayName });
  }
  return t("accounts.credential.sweepDone", {
    refreshed: report.summary.refreshed,
    ok: report.summary.ok,
    noop: report.summary.noop,
    relogin: report.summary.reloginRequired,
    unsupported: report.summary.unsupported,
    failed: report.summary.failed,
  });
}

/** 凭据续期统一入口：批量条与单卡都走 `/credentials/refresh`，不写第二套修复逻辑。 */
async function runCredentialRenew(accountIds?: string[]): Promise<void> {
  const ids = accountIds ?? [...selectedIds.value];
  if (!ids.length || credentialBusy.value) return;
  credentialBusy.value = true;
  try {
    const report = await runTask({
      kind: "credential-due",
      title: t("tasks.credentialRefresh"),
      run: () => api.refreshCredentials("due", ids),
      message: t("tasks.receiptCredential", { count: ids.length }),
    });
    pushToast(credentialReportText(report));
    await refreshAll();
  } catch (error) {
    toastError((error as Error).message);
  } finally {
    credentialBusy.value = false;
  }
}

/* ---------- 异常分型的批量动作（全部走既有只读 / 白名单接口） ---------- */

const probeBusy = ref(false);

/** 批量续期：只作用于当前这一类的号，与卡片单个续期同一条接口。 */
async function renewAbnormal(): Promise<void> {
  const ids = abnormalTargets.value.map((item) => item.id);
  await runCredentialRenew(ids);
}

/** 批量只读复检登录态：不续期、不切号，只刷新卡片上的登录结论。 */
async function probeAbnormal(): Promise<void> {
  const ids = abnormalTargets.value.map((item) => item.id);
  if (!ids.length || probeBusy.value) return;
  probeBusy.value = true;
  try {
    const report = await runTask({
      kind: "login-probe",
      title: t("tasks.loginProbe"),
      run: () => api.probeLogin(ids),
      message: t("tasks.receiptLoginProbe", { count: ids.length }),
    });
    pushToast(
      t("accounts.abnormal.probeDone", {
        total: report.total,
        valid: report.valid,
        invalid: report.invalid,
        blocked: report.blocked,
      }),
    );
    await refreshAll();
  } catch (error) {
    toastError((error as Error).message);
  } finally {
    probeBusy.value = false;
  }
}

/** 打开诊断：单号进只读诊断弹层，多个号打开号池体检逐条看。 */
function diagnoseAbnormal(): void {
  const targets = abnormalTargets.value;
  if (!targets.length) return;
  if (targets.length === 1) {
    openDiagnose(targets[0]);
    return;
  }
  void runPoolCheckup();
}

/**
 * 解除续期熔断：连续认证失败达到上限后自动续期会暂停，
 * 这里清掉失败计数、把状态退回「未验证」，下一轮巡检即可恢复。
 */
async function resumeCredential(account: Account): Promise<void> {
  if (credentialBusy.value) return;
  credentialBusy.value = true;
  try {
    await api.clearCredentialFailures(account.id);
    toastSuccess(t("accounts.credential.resumeDone", { name: account.displayName }));
    await refreshAll();
  } catch (error) {
    toastError((error as Error).message);
  } finally {
    credentialBusy.value = false;
  }
}

const fileInputRef = ref<HTMLInputElement | null>(null);

/* ---------- 号池一键体检 ---------- */

/**
 * 体检 = 登录复检 + 凭据验活 + 供给/隔离汇总，只读诊断。
 * 修复统一去健康中心走白名单（续期到期凭据、补跑当天失败活动），不切号、不删资料。
 */
const checkupBusy = ref(false);
const checkupOpen = ref(false);
const checkup = ref<PoolCheckupReport | null>(null);

const CHECKUP_KIND_LABEL: Record<PoolCheckupIssue["kind"], MessageKey> = {
  login_invalid: "accounts.checkup.kind.loginInvalid",
  login_blocked: "accounts.checkup.kind.loginBlocked",
  relogin_required: "accounts.checkup.kind.reloginRequired",
  credential_failed: "accounts.checkup.kind.credentialFailed",
  isolated: "accounts.checkup.kind.isolated",
  supply_low: "accounts.checkup.kind.supplyLow",
  duplicate_account: "accounts.checkup.kind.duplicateAccount",
};

const CHECKUP_ACTION_LABEL: Record<PoolCheckupIssue["next"], MessageKey> = {
  relogin: "accounts.checkup.relogin",
  refresh: "accounts.checkup.refresh",
  diagnose: "accounts.checkup.diagnose",
  release_isolation: "accounts.checkup.release",
  view_health: "accounts.checkup.viewHealth",
  merge_duplicates: "accounts.checkup.merge",
};

/** 同号重复单独成区展示（每组一个「合并」），不再混在逐条问题里重复一遍。 */
const checkupDuplicates = computed<PoolCheckupDuplicateGroup[]>(
  () => checkup.value?.duplicates?.groups ?? [],
);

const checkupIssues = computed<PoolCheckupIssue[]>(
  () => (checkup.value?.issues ?? []).filter((issue) => issue.kind !== "duplicate_account"),
);

const checkupCounts = computed(() => {
  const report = checkup.value;
  if (!report) return { login: 0, credential: 0, isolation: 0, supply: 0 };
  const supply = report.supply as Partial<PoolHealth>;
  return {
    login: report.login.invalid + report.login.blocked,
    credential:
      (report.credential.summary.reloginRequired ?? 0) +
      (report.credential.summary.failed ?? 0),
    isolation: report.isolation.active,
    supply: Array.isArray(supply.alerts) ? supply.alerts.length : 0,
  };
});

const checkupErrorEntries = computed(() =>
  Object.entries(checkup.value?.errors ?? {}),
);

const checkupErrorText = computed(() =>
  checkupErrorEntries.value.map(([key]) => key).join(" / "),
);

function checkupAccount(issue: PoolCheckupIssue): Account | null {
  if (!issue.accountId) return null;
  return accounts.value.find((item) => item.id === issue.accountId) ?? null;
}

async function runPoolCheckup(): Promise<void> {
  if (checkupBusy.value || !accounts.value.length) return;
  checkupBusy.value = true;
  try {
    const report = await runTask({
      kind: "pool-checkup",
      title: t("tasks.poolCheckup"),
      // 号池只诊断，不在这里续期/补跑：修复入口只有一个，在健康中心。
      run: () => api.poolCheckup({ fix: false }),
      message: t("tasks.receiptPoolCheckup", { count: accounts.value.length }),
    });
    checkup.value = report;
    // 托盘菜单要显示「上次巡检」结论：只留计数与时间，不存明细。
    rememberCheckup({
      at: report.finishedAt,
      accounts: report.accounts.length,
      issues: report.issues.length,
    });
    checkupOpen.value = true;
    await refreshAll();
  } catch (error) {
    toastError((error as Error).message);
  } finally {
    checkupBusy.value = false;
  }
}

/**
 * 侧栏「上次巡检」摘要点进来会带 `?checkup=1`：落到本页后自动跑一轮
 * 只读巡检并打开结论弹层，省掉「进来再点一次」。
 *
 * 消费后立刻清掉 query —— 巡检会真的打上游，刷新页面不能又跑一遍。
 */
let checkupDeepLinkDone = false;
watch(
  () => [route.query.checkup, accounts.value.length] as const,
  ([flag, count]) => {
    if (flag !== "1" || checkupDeepLinkDone || !count) return;
    checkupDeepLinkDone = true;
    const query = { ...route.query };
    delete query.checkup;
    void router.replace({ query });
    void runPoolCheckup();
  },
  { immediate: true },
);

/** 一键修复进行中：只锁这颗按钮，巡检与列表操作照常可用。 */
const repairBusy = ref(false);

/**
 * 一键修复：只走健康中心的白名单（到期凭据续期 + 今日失败活动补跑），
 * 不切号、不删资料、不动隔离台账。
 *
 * 和巡检分开：巡检只读、几十秒就能跑完；修复会真的打上游，失败也要逐条留痕，
 * 所以结果直接进任务中心，并在 toast 里给出「续期几个 / 补跑几项」。
 */
async function runPoolRepair(): Promise<void> {
  if (repairBusy.value) return;
  repairBusy.value = true;
  try {
    const result = await runTask({
      kind: "health-auto",
      title: t("accounts.checkup.repair"),
      run: () => api.healthAutoDispose(true),
      message: t("accounts.checkup.repairReceipt"),
    });
    if (!result.enabled) {
      pushToast(t("accounts.checkup.repairDisabled"));
    } else if (result.busy) {
      // 上一轮还没跑完：后端会把排队结论放在 message 里，原样告诉用户。
      pushToast(result.message || t("accounts.checkup.repairNone"));
    } else if (!result.refreshed && !result.rerunPairs) {
      pushToast(t("accounts.checkup.repairNone"));
    } else {
      toastSuccess(
        t("accounts.checkup.repairDone", {
          refreshed: result.refreshed,
          rerun: result.rerunPairs,
        }),
      );
    }
    await refreshAll();
  } catch (error) {
    toastError((error as Error).message);
  } finally {
    repairBusy.value = false;
  }
}

/** 合并请求进行中的分组 keepId：只锁那一组，别的组仍可点。 */
const mergeBusy = ref<string | null>(null);

/**
 * 逐字段合并对话框：保留哪条由后端定，但备注 / 分组可以挑来源。
 *
 * 同号条目大多是分批导入的，备注与分组各写了一半；默认规则只在保留条为空时
 * 继承，用户没法把「A 的备注 + B 的分组」合到一起，所以这里给一次选择机会。
 */
const mergeDialog = reactive({
  open: false,
  busy: false,
  scope: "",
  keepId: "",
  ids: [] as string[],
  /** 从体检弹层点进来：合并完要重跑一轮体检，否则结论还停在合并前。 */
  fromCheckup: false,
  rows: [] as Array<{
    accountId: string;
    displayName: string;
    externalId: string;
    note: string;
    groupName: string;
    lastUsedAt: string | null;
  }>,
});

function openMergeDialog(group: PoolCheckupDuplicateGroup, fromCheckup: boolean): void {
  if (mergeBusy.value) return;
  mergeDialog.scope = group.scope;
  mergeDialog.keepId = group.keepId;
  mergeDialog.ids = group.accounts.map((item) => item.accountId);
  mergeDialog.fromCheckup = fromCheckup;
  mergeDialog.rows = group.accounts.map((item) => {
    const local = accounts.value.find((row) => row.id === item.accountId);
    return {
      accountId: item.accountId,
      displayName: item.displayName || item.externalId,
      externalId: item.externalId,
      note: local?.note ?? "",
      groupName: local?.groupName ?? "",
      lastUsedAt: item.lastUsedAt,
    };
  });
  mergeDialog.open = true;
}

async function confirmMerge(fields: Record<string, string>): Promise<void> {
  if (!mergeDialog.ids.length || mergeDialog.busy) return;
  mergeDialog.busy = true;
  mergeBusy.value = mergeDialog.keepId;
  try {
    const result = await api.mergeAccounts(mergeDialog.scope, mergeDialog.ids, fields);
    toastSuccess(
      t("accounts.checkup.merged", {
        name: result.account.displayName,
        count: result.merged,
      }),
    );
    mergeDialog.open = false;
    // 合并会动账号表与回收站：卡片、统计、审计与洞察一起重读，不留旧分档。
    await refreshAll();
    void loadDuplicates();
    void loadRecycleBin();
    if (mergeDialog.fromCheckup) await runPoolCheckup();
  } catch (error) {
    toastError((error as Error).message);
  } finally {
    mergeDialog.busy = false;
    mergeBusy.value = null;
  }
}

/** 体检弹层里的「合并」：先让用户挑字段来源。 */
function mergeDuplicateGroup(group: PoolCheckupDuplicateGroup): void {
  openMergeDialog(group, true);
}

/** 号池同号角标：只读探测，账号 id → 组内记录条数；探测失败就当没有角标。 */
const duplicateGroups = ref<PoolCheckupDuplicateGroup[]>([]);

const duplicateCountById = computed<Record<string, number>>(() => {
  const map: Record<string, number> = {};
  for (const group of duplicateGroups.value) {
    for (const item of group.accounts) map[item.accountId] = group.accounts.length;
  }
  return map;
});

async function loadDuplicates(): Promise<void> {
  try {
    duplicateGroups.value = (await api.accountDuplicates()).groups;
  } catch {
    // 角标只是提示：探测失败不该让号池列表不可用，用户还能跑一次完整体检。
    duplicateGroups.value = [];
  }
}

/** 卡片上的「同号 ×N」：就地打开逐字段合并，不跑完整体检（那会打一遍上游）。 */
function mergeFromBadge(account: Account): void {
  const group = duplicateGroups.value.find((item) =>
    item.accounts.some((row) => row.accountId === account.id),
  );
  if (!group) return;
  openMergeDialog(group, false);
}

/** 体检结果里的每一条都给下一步：重登 / 诊断 / 解隔离 / 去健康中心。 */
async function handleCheckupIssue(issue: PoolCheckupIssue): Promise<void> {
  if (issue.next === "view_health") {
    checkupOpen.value = false;
    await router.push("/health");
    return;
  }
  const account = checkupAccount(issue);
  if (!account) return;
  if (issue.next === "relogin") {
    checkupOpen.value = false;
    openRelogin(account);
    return;
  }
  if (issue.next === "diagnose") {
    checkupOpen.value = false;
    openDiagnose(account);
    return;
  }
  if (issue.next === "refresh") {
    await runCredentialRenew([account.id]);
    return;
  }
  if (issue.next === "release_isolation") {
    try {
      await api.releaseIsolation(account.id);
      toastSuccess(t("accounts.stability.released"));
      const report = checkup.value;
      if (report) {
        checkup.value = {
          ...report,
          isolation: {
            active: Math.max(0, report.isolation.active - 1),
            items: report.isolation.items.filter(
              (item) => item.accountId !== account.id,
            ),
          },
          issues: report.issues.filter((item) => item !== issue),
        };
      }
      await refreshAll();
    } catch (error) {
      toastError((error as Error).message);
    }
  }
}

function pickFile(): void {
  fileInputRef.value?.click();
}

async function onFileChosen(event: Event): Promise<void> {
  const input = event.target as HTMLInputElement;
  const file = input.files?.[0];
  if (!file) return;
  // 清掉 value，让用户选同一个文件也能再次触发 change。
  input.value = "";
  await loadFile(file);
}

async function loadFile(file: File): Promise<void> {
  jsonDialog.error = "";
  // 登录态文件可能很大（storage.json 数十 KB、info 文件数百字节），
  // 这里只做一个宽松上限，超出即报错，避免塞爆内存。
  if (file.size > 5 * 1024 * 1024) {
    jsonDialog.error = t("accounts.fileTooLarge");
    return;
  }
  try {
    const text = await file.text();
    if (!text.trim()) {
      jsonDialog.error = t("accounts.fileEmpty");
      return;
    }
    jsonDialog.content = text;
    jsonDialog.fileName = file.name;
  } catch {
    jsonDialog.error = t("accounts.fileReadFailed");
  }
}

function onFileDrop(event: DragEvent): void {
  const file = event.dataTransfer?.files?.[0];
  if (file) void loadFile(file);
}

function onDragOver(event: DragEvent): void {
  event.preventDefault();
}

function openJsonImport(): void {
  jsonDialog.content = "";
  jsonDialog.fileName = "";
  jsonDialog.error = "";
  jsonDialog.open = true;
}

const confirm = reactive({
  open: false,
  busy: false,
  mode: "" as "" | "delete" | "batch-delete" | "export" | "purge" | "purge-all",
  /** `purge` / `purge-all` 模式下装的是回收站里的行（RecycleBinAccount 是 Account 的子类型）。 */
  account: null as Account | null,
});

/* ---------- 回收站 ---------- */

/**
 * 删除是软删除：确认框里写了「保留 30 天，期间可以恢复」，
 * 那这里就必须真有一个能点进去的入口，否则那句承诺等于空话。
 */
const recycle = reactive({
  open: false,
  busy: false,
  loaded: false,
  error: "",
  /** 账号已删、但关联数据（网页快照/网关引用）没清干净时的说明，要常驻显示。 */
  warnings: [] as string[],
  items: [] as RecycleBinAccount[],
});

// 三个内联弹层交给同一套浮层行为：Esc 只关最上层那个，
// 从回收站里再弹确认框时，先关的是确认框。
const jsonPanel = ref<HTMLElement | null>(null);
const checkupPanel = ref<HTMLElement | null>(null);
const recyclePanel = ref<HTMLElement | null>(null);

useOverlayDismiss({
  isOpen: () => jsonDialog.open,
  onClose: () => (jsonDialog.open = false),
  panel: jsonPanel,
});
useOverlayDismiss({
  isOpen: () => checkupOpen.value,
  onClose: () => (checkupOpen.value = false),
  panel: checkupPanel,
});
useOverlayDismiss({
  isOpen: () => recycle.open,
  onClose: () => (recycle.open = false),
  panel: recyclePanel,
});

async function loadRecycleBin(): Promise<void> {
  recycle.busy = true;
  recycle.error = "";
  try {
    const body = await api.recycleBin();
    recycle.items = body.accounts;
    recycle.loaded = true;
  } catch (error) {
    recycle.error = (error as Error).message;
  } finally {
    recycle.busy = false;
  }
}

function openRecycle(): void {
  recycle.open = true;
  recycle.warnings = [];
  void loadRecycleBin();
}

/** 恢复一个账号：凭据没被删过，所以恢复后可以直接切号，不必重新扫码。 */
async function restoreFromRecycle(item: RecycleBinAccount): Promise<void> {
  recycle.busy = true;
  try {
    await api.restoreAccount(item.id);
    toastSuccess(t("accounts.recycle.restored", { name: item.displayName }));
    await Promise.all([loadRecycleBin(), refreshAll()]);
  } catch (error) {
    toastError((error as Error).message);
  } finally {
    recycle.busy = false;
  }
}

/** 弹确认框：永久删除一条。 */
function askPurge(item: RecycleBinAccount): void {
  confirm.mode = "purge";
  confirm.account = item;
  confirm.open = true;
}

/** 弹确认框：清空回收站。空的就别弹了，直接说一声。 */
function askPurgeAll(): void {
  if (!recycle.items.length) {
    pushToast(t("accounts.recycle.purgeNone"));
    return;
  }
  confirm.mode = "purge-all";
  confirm.account = null;
  confirm.open = true;
}

/* ---------- 凭据体检 ---------- */

/**
 * 只报「缺字段」的账号（目前是缺 refresh token）。
 * 这类账号能切号、能导出，但 token 一过期就要重新扫码 —— 早说比晚说好。
 *
 * 接口返回的是**全部账号**（健康号也在内），这里必须自己筛 `gaps`：
 * 直接把 `accounts` 当缺口列表，会把每个正常号都算成凭据异常，
 * 和健康中心的空事件流对不上。
 */
const gapAccounts = computed(() =>
  (credentialHealth.value?.accounts ?? []).filter((item) => item.gaps.length > 0),
);

/** 选中项里凭据残缺的个数：导出确认里点明它，免得用户以为导出的是完整登录态。 */
const selectedGapCount = computed(() => {
  if (!selectedIds.value.size) return 0;
  return gapAccounts.value.filter((item) => selectedIds.value.has(item.accountId)).length;
});

/**
 * 凭据问题号的 id 集合：筛选循环里用它做 O(1) 判断。
 * 直接用 `credentialIssueAccounts.includes(item)` 是 O(账号数²) ——
 * 号池上千条时，每次筛选都会把整个列表扫一遍又一遍。
 */
const credentialIssueIds = computed(
  () => new Set(credentialIssueAccounts.value.map((item) => item.id)),
);

/* ---------- 异常分型（五类计数 + 按类筛选 + 按类批量动作） ---------- */

/** 一个号可能同时落进多类（例如设备异常且续期熔断），计数按类分别累加。 */
function abnormalKindsOf(item: Account): AbnormalKind[] {
  return abnormalKinds(item, credits.value[item.id]?.expiringSoon === true);
}

/** 五类计数：基数取号池全部账号，不受搜索 / 平台 / 分组影响，与顶部健康卡同一习惯。 */
const abnormalCounts = computed(() => {
  const counts: Record<AbnormalKind, number> = {
    loginInvalid: 0,
    loginBlocked: 0,
    relogin: 0,
    paused: 0,
    lowCredits: 0,
  };
  for (const item of accounts.value) {
    for (const kind of abnormalKindsOf(item)) counts[kind] += 1;
  }
  return counts;
});

/** 有异常的号数（按号去重）：为 0 时整条分型条不占位置。 */
const abnormalTotal = computed(
  () =>
    accounts.value.filter(
      (item) => abnormalKindsOf(item).length > 0 || credentialIssueIds.value.has(item.id),
    ).length,
);

/**
 * 批量动作的作用域：选中某一类就只作用于这一类；只开了「只看异常」时
 * 作用于五类全集与凭据问题号的并集 —— 和用户眼前看到的列表保持同一口径。
 */
const abnormalTargets = computed(() =>
  accounts.value.filter((item) =>
    abnormalKind.value
      ? abnormalKindsOf(item).includes(abnormalKind.value)
      : abnormalKindsOf(item).length > 0 || credentialIssueIds.value.has(item.id),
  ),
);

const ABNORMAL_LABEL: Record<AbnormalKind, MessageKey> = {
  loginInvalid: "accounts.abnormal.loginInvalid",
  loginBlocked: "accounts.abnormal.loginBlocked",
  relogin: "accounts.abnormal.relogin",
  paused: "accounts.abnormal.paused",
  lowCredits: "accounts.abnormal.lowCredits",
};

function abnormalLabel(kind: AbnormalKind): string {
  return t(ABNORMAL_LABEL[kind]);
}

/** 点某一类：再点一次取消。分型与「只看异常」互相独立，可叠加。 */
function toggleAbnormal(kind: AbnormalKind): void {
  abnormalKind.value = abnormalKind.value === kind ? "" : kind;
}

/* ---------- 号池洞察：分档 / 分数（卡片徽标、按分排序、分档筛选共用） ---------- */

/** 洞察结论按账号索引（store 里已有一份，这里只取分数与分档两个字段）。 */
const poolScoreById = computed<Record<string, number>>(() => {
  const map: Record<string, number> = {};
  for (const row of poolInsight.value?.accounts ?? []) map[row.accountId] = row.score;
  return map;
});

const poolBandById = computed<Record<string, string>>(() => {
  const map: Record<string, string> = {};
  for (const row of poolInsight.value?.accounts ?? []) map[row.accountId] = row.band;
  return map;
});

/** 操作审计 / 批量策略两个抽屉：都只展示服务端存好的事实。 */
const auditOpen = ref(false);
const playbookOpen = ref(false);

/** 改策略或窗口只重算排序，不写任何账号状态。 */
function setInsightStrategy(strategy: typeof poolInsightStrategy.value): void {
  if (poolInsightStrategy.value === strategy) return;
  poolInsightStrategy.value = strategy;
  void loadPoolInsight();
}

function setInsightDays(days: 7 | 30 | 90): void {
  if (poolInsightDays.value === days) return;
  poolInsightDays.value = days;
  void loadPoolInsight();
}

function setBandFilter(band: BandFilter): void {
  bandFilter.value = band;
}

/** 号池里出现过的分组名：策略抽屉的分组下拉直接复用，免得手打错字永不命中。 */
const groupNames = computed(() =>
  [...new Set(accounts.value.map((item) => item.groupName).filter(Boolean))].sort((a, b) =>
    a.localeCompare(b, localeTag()),
  ),
);

/**
 * 筛选 / 排序走纯函数索引（`lib/accountFilter.ts`）：检索串、异常分型与平台 /
 * 分组 / 登录态分桶只随账号与积分重建一次；关键字与筛选开关变化时只重跑谓词。
 */
function filterContext(): FilterContext {
  return {
    credits: credits.value,
    briefs: activityBriefs.value,
    credentialIssueIds: credentialIssueIds.value,
    scores: poolScoreById.value,
    bands: poolBandById.value,
    now: Date.now(),
    locale: localeTag(),
  };
}

const accountIndex = computed(() => buildIndex(accounts.value, filterContext()));

const filterState = computed<AccountFilterState>(() => ({
  keyword: keyword.value,
  platform: platformFilter.value,
  group: groupFilter.value,
  onlyAuto: onlyAuto.value,
  onlyAbnormal: onlyAbnormal.value,
  abnormalKind: abnormalKind.value,
  login: loginFilter.value,
  risk: riskFilter.value,
  sortBy: sortBy.value,
  band: bandFilter.value,
}));

const visible = computed(() =>
  filterAccounts(accountIndex.value, filterState.value, filterContext()),
);
/** 分页后的卡片：筛选/排序变化时回到第一页。 */
const shown = computed(() => visible.value.slice(0, pageSize.value));
const hasMore = computed(() => visible.value.length > pageSize.value);
function loadMore(): void {
  pageSize.value += PAGE_SIZE;
}

/**
 * 列表底部哨兵：滚到附近就自动加载下一页。
 * 号池上千条时，用户会一直往下滚，「点一下加载更多」等于每页都打断一次；
 * 按钮保留作兜底（键盘操作或观察者不可用时仍能加载）。
 */
const sentinelRef = ref<HTMLElement | null>(null);
let sentinelObserver: IntersectionObserver | null = null;

function observeSentinel(): void {
  sentinelObserver?.disconnect();
  if (!sentinelRef.value || typeof IntersectionObserver === "undefined") return;
  sentinelObserver = new IntersectionObserver(
    (entries) => {
      if (entries.some((entry) => entry.isIntersecting) && hasMore.value) loadMore();
    },
    // 提前一屏加载，滚动时不会先看到空白再补上卡片。
    { rootMargin: "600px 0px" },
  );
  sentinelObserver.observe(sentinelRef.value);
}

/* ---------- 深链定位（?account=<id>） ---------- */

/**
 * 概览的待处理项、用量页的「去号池处理」都会带 ?account=<id> 跳过来。
 * 落到页面后要能看见那个号：滚到卡片、高亮 3 秒；号被分页挤到后面时先展开。
 */
const focusedId = computed(() =>
  typeof route.query.account === "string" ? route.query.account : null,
);
const highlightId = ref<string | null>(null);
let highlightTimer: number | null = null;
/** 已经定位过的账号：避免筛选/加载引起重复滚动，路由变化时清空。 */
let focusedApplied: string | null = null;

/** 把某张卡片滚到视野中并高亮 3 秒（深链定位 / 导入完成后共用）。 */
function flashAccount(id: string): void {
  const index = visible.value.findIndex((item) => item.id === id);
  if (index < 0) return; // 不在当前筛选里：用户至少还能从提示知道导入成功
  if (index >= pageSize.value) pageSize.value = index + 1;
  void nextTick(() => {
    const target = document.getElementById(`account-${id}`);
    if (!target) return; // 还没渲染出来，等下一次触发
    target.scrollIntoView({ behavior: "smooth", block: "center" });
    highlightId.value = id;
    if (highlightTimer !== null) window.clearTimeout(highlightTimer);
    highlightTimer = window.setTimeout(() => {
      highlightId.value = null;
      highlightTimer = null;
    }, 3000);
  });
}

function scrollToFocused(): void {
  const id = focusedId.value;
  if (!id || id === focusedApplied) return;
  if (!visible.value.some((item) => item.id === id)) return; // 账号还没加载完或被筛掉，等下一次触发
  focusedApplied = id;
  flashAccount(id);
}

// 同页二次深链（路由变化）重新应用筛选与定位。
watch(
  () => [route.query.risk, route.query.account],
  ([risk]) => {
    if (risk === "relogin") riskFilter.value = "credential";
    else if (typeof risk === "string" && (RISK_KEYS as string[]).includes(risk)) {
      riskFilter.value = risk as RiskKey;
    }
    focusedApplied = null;
    scrollToFocused();
  },
  { immediate: true },
);

// 账号清单是异步加载的：数据到了再定位一次。
watch(shown, () => scrollToFocused());

/**
 * 全选 = 选中「当前筛选结果」的全部账号，而不是只选已渲染的那一页。
 * 这样按平台/风险筛完之后，批量操作才不会漏掉没滚到的卡片。
 */
const allSelected = computed(
  () => visible.value.length > 0 && visible.value.every((item) => selectedIds.value.has(item.id)),
);

/** 半选：筛选结果里选了一部分。全选按钮据此显示「－」，否则只有勾/不勾两态看不出中间态。 */
const someSelected = computed(
  () => !allSelected.value && visible.value.some((item) => selectedIds.value.has(item.id)),
);

/**
 * 选中项里落在「当前筛选结果之外」的个数。
 *
 * 筛选/搜索变化时不清空选择（静默丢弃用户勾的号比留着更糟），但批量删除会连它们一起删，
 * 所以这个数字必须显式报出来，让用户自己决定要不要收敛。
 */
const hiddenSelectedCount = computed(() => {
  if (!selectedIds.value.size) return 0;
  const inView = new Set(visible.value.map((item) => item.id));
  let hidden = 0;
  for (const id of selectedIds.value) {
    if (!inView.has(id)) hidden += 1;
  }
  return hidden;
});

/** 全选只增减当前筛选结果，不动被筛掉的选择。 */
function toggleSelectAll(): void {
  const next = new Set(selectedIds.value);
  if (allSelected.value) {
    for (const item of visible.value) next.delete(item.id);
  } else {
    for (const item of visible.value) next.add(item.id);
  }
  selectedIds.value = next;
}

/** 反选：只翻当前筛选结果里的项，被筛掉的不动。 */
function invertSelection(): void {
  const next = new Set(selectedIds.value);
  for (const item of visible.value) {
    if (next.has(item.id)) next.delete(item.id);
    else next.add(item.id);
  }
  selectedIds.value = next;
}

/** 把选择收敛到当前筛选结果：要批量删除前用它排掉看不见的账号，避免误删。 */
function keepVisibleOnly(): void {
  const next = new Set<string>();
  for (const item of visible.value) {
    if (selectedIds.value.has(item.id)) next.add(item.id);
  }
  selectedIds.value = next;
}

/**
 * Esc 退出选择。弹层开着时不动选择：关闭那一层由 `useOverlayDismiss` 负责，
 * 这里只判断「有没有浮层」，避免一次 Esc 既关弹窗又清空选择。
 */
function onKeydown(event: KeyboardEvent): void {
  if (event.key !== "Escape") return;
  if (!selectedIds.value.size) return;
  if (
    confirm.open ||
    recycle.open ||
    jsonDialog.open ||
    checkupOpen.value ||
    switchFlow.open ||
    noteDialog.open ||
    groupDialog.open ||
    oauthOpen.value
  ) {
    return;
  }
  clearSelection();
}

/**
 * 顶部「号池健康度」：只留 4 个资产维度。
 * 待续期 / 需重登 / 积分到期 / 低积分这些凭据明细归健康中心，
 * 号池只保留一个总数与一个跳转入口，避免和健康中心各算一套。
 */
interface HealthStat {
  key: string;
  label: string;
  value: number;
  hint: string;
  tone: "neutral" | "brand" | "warn" | "danger";
  /** 点在号池内筛选。 */
  risk?: FilterKey;
  /** 点去别的页面处理；与 risk 二选一。 */
  go?: string;
}

/** 数值配色：只按语义走，异常才着色，正常一律墨色。 */
const TONE_TEXT: Record<HealthStat["tone"], string> = {
  neutral: "text-ink",
  brand: "text-brand",
  warn: "text-warn",
  danger: "text-danger",
};

const health = computed<HealthStat[]>(() => {
  const usable = accounts.value.filter((item) => item.credentialState === "usable").length;
  return [
    {
      key: "total",
      label: t("accounts.health.total"),
      value: accounts.value.length,
      hint: t("accounts.health.totalHint"),
      tone: "neutral",
      // 「号池总数」永远可点：筛选中时点它 = 清空筛选回到全部。
      risk: "total",
    },
    {
      key: "usable",
      label: t("accounts.health.usable"),
      value: usable,
      hint: t("accounts.health.usableHint"),
      tone: "brand",
      risk: "usable",
    },
    {
      key: "credential",
      label: t("accounts.health.credential"),
      value: attentionCount.value,
      hint: t("accounts.health.credentialGo"),
      tone: attentionCount.value ? "warn" : "neutral",
      go: "/health?group=credential",
    },
    {
      key: "today",
      label: t("accounts.health.today"),
      value: activityPulse.value?.activityActionable ?? 0,
      hint: t("accounts.health.todayGo"),
      tone: (activityPulse.value?.activityActionable ?? 0) ? "brand" : "neutral",
      go: "/activity",
    },
  ];
});

/** 指标块点击：跳转类去对应页面，筛选类留在号池内筛。 */
function onStatClick(stat: HealthStat): void {
  if (stat.go) {
    void router.push(scopedPath(stat.go));
    return;
  }
  applyRisk(stat.risk);
}

function applyRisk(risk?: FilterKey): void {
  if (!risk) return;
  // 「号池总数」是清空筛选，不是筛「全部」：直接回空，不做 toggle。
  if (risk === "total") {
    riskFilter.value = "";
    return;
  }
  riskFilter.value = riskFilter.value === risk ? "" : risk;
}

const riskLabel = computed(() => {
  if (riskFilter.value === "credential") return t("accounts.health.credential");
  if (riskFilter.value === "renew") return t("accounts.health.renew");
  if (riskFilter.value === "relogin") return t("accounts.health.relogin");
  if (riskFilter.value === "expiring") return t("accounts.health.expiring");
  if (riskFilter.value === "low") return t("accounts.health.low");
  if (riskFilter.value === "usable") return t("accounts.health.usable");
  if (riskFilter.value === "today") return t("accounts.health.today");
  return "";
});

/** 单账号的切换迁移预检：只在用户悬停/聚焦卡片时按需拉一次，缓存到本次会话。 */
const previews = ref<Record<string, MigrationPreview | "loading" | "none">>({});

async function loadPreview(account: Account): Promise<void> {
  if (account.platform !== "workbuddy") return;
  // 当前登录的账号就是源账号，预检只会回「源账号与目标账号相同」，没必要请求。
  if (isCurrent(account)) return;
  if (previews.value[account.id]) return;
  previews.value = { ...previews.value, [account.id]: "loading" };
  try {
    const preview = await api.migrationPreview(account.id, account.scope);
    previews.value = { ...previews.value, [account.id]: preview };
  } catch {
    // 预检失败只是少一条参考信息，不打扰用户，也不冒充「无需迁移」。
    previews.value = { ...previews.value, [account.id]: "none" };
  }
}

/* ---------- 活动执行入口 ---------- */

/**
 * 活动执行的唯一入口在活动页：号池只展示进度与「去处理」，
 * 不再维护第二套执行逻辑，避免两个页面各跑一遍、状态各记一份。
 * 带上 `?account=` 时，活动页会预选这个号。
 */
function goActivity(ids: string[] = []): void {
  const query: Record<string, string> = { tab: "accounts" };
  const first = ids.find((id) => activityBriefs.value[id]);
  if (first) query.account = first;
  void router.push({ path: scopedPath("/activity"), query });
}

/** 平台筛选的可见性：只显示号池里真实存在的平台。 */
const platformOptions = computed(() => {
  const present = new Set(accounts.value.map((item) => item.platform));
  const options: Array<{ value: "all" | "workbuddy" | "trae"; label: string }> = [
    { value: "all", label: t("accounts.platformAll") },
  ];
  if (present.has("workbuddy")) options.push({ value: "workbuddy", label: "WorkBuddy" });
  if (present.has("trae")) options.push({ value: "trae", label: "Trae" });
  return options;
});

const subtitle = computed(() => {
  const parts = [t("shell.accountCount", { count: accounts.value.length })];
  if (attentionCount.value) parts.push(t("accounts.attentionCount", { count: attentionCount.value }));
  if (detection.value?.running) parts.push(t("accounts.clientRunning"));
  const total = totalCredits.value;
  if (total !== null) parts.push(t("accounts.totalCredits", { total }));
  return parts.join(" · ");
});

/** 号池积分合计。只累加「能查到」的账号；一个都查不到返回 null（不显示 0）。 */
const totalCredits = computed(() => {
  const values = Object.values(credits.value)
    .filter((item) => item.available && !item.error && item.credits !== null)
    .map((item) => item.credits as number);
  if (!values.length) return null;
  const sum = values.reduce((acc, value) => acc + value, 0);
  return formatAmount(sum);
});

/** 未安装客户端时的下载入口：优先用检测接口给出的官方地址，没有就不显示。 */
const installUrl = computed(
  () =>
    clientDetections.value.find((item) => !item.installed && item.downloadUrl)?.downloadUrl ??
    "",
);

/** 客户端本地端口：只在客户端运行时显示；只读枚举，不代表能用。 */
const localPortsNote = computed(() => {
  const lines = clientDetections.value
    .filter((item) => item.running)
    .map((item) => {
      const info = item.localPorts;
      if (!info || info.available === false) {
        return `${item.label}：${info?.reason || t("accounts.localPorts.unavailable")}`;
      }
      if (!info.ports.length) {
        return `${item.label}：${t("accounts.localPorts.none")}`;
      }
      return `${item.label}：${t("accounts.localPorts.found", {
        ports: info.ports.map((entry) => entry.port).join(", "),
      })}`;
    });
  return lines.join("；");
});

/** 空态里的「清除筛选」：把搜索与健康筛选一起还原，而不是只清其中一个。 */
function resetFilters(): void {
  keyword.value = "";
  riskFilter.value = "";
  // 「只看异常 / 只看能自动做」也会把列表筛空，同样要一起还原。
  onlyAbnormal.value = false;
  onlyAuto.value = false;
  abnormalKind.value = "";
  bandFilter.value = "";
}

/** 客户端检测：已登录但不在号池的账号（按平台分别判定，避免同 uid 跨平台误判）。 */
const pendingClients = computed(() =>
  clientDetections.value.filter(
    (client) =>
      client.loggedIn &&
      client.currentAccountId &&
      !accounts.value.some(
        (item) =>
          item.externalId === client.currentAccountId &&
          item.platform === client.platform,
      ),
  ),
);
/**
 * 服务端部署（Linux 服务器等）：本机没有上游桌面客户端，也不该引导去装。
 * 相关入口（下载 / 从客户端导入）统一按这一处判断收敛，避免各处口径漂移。
 */
const serverlessHost = computed(
  () => clientHost.value !== null && !clientHost.value.desktop,
);

/**
 * 旧目录里残留的另一份登录态：客户端 5.13 之后只认新目录，
 * 旧文件被谁写着都说明「两份登录态分叉」，切号看着成功、客户端不跟随多源于此。
 */
const legacyConflicts = computed(() =>
  clientDetections.value
    .filter((client) => client.legacyStateConflict)
    .map((client) => ({
      label: client.label || platformLabel(client.platform),
      ...client.legacyStateConflict!,
    })),
);

/** 一个平台的客户端状态：只展示可行动的一步（下载 / 启动 / 扫码 / 入池）。 */
interface ClientRow {
  scope: string;
  platform: string;
  label: string;
  status: string;
  tone: "ok" | "normal" | "warn";
  action: "" | "download" | "launch" | "scan" | "import";
  href?: string;
}

const clientRows = computed<ClientRow[]>(() => {
  const rows: ClientRow[] = [];
  for (const client of clientDetections.value) {
    const base = {
      scope: client.scope,
      platform: client.platform,
      label: client.label || platformLabel(client.platform),
    };
    if (!client.installed) {
      // 服务端部署没有桌面宿主：不提示下载，说明账号从哪来即可。
      rows.push({
        ...base,
        tone: "normal",
        status: serverlessHost.value
          ? t("accounts.clients.serverless")
          : t("accounts.clients.notInstalled"),
        action: serverlessHost.value ? "" : client.downloadUrl ? "download" : "",
        href: serverlessHost.value ? undefined : client.downloadUrl ?? undefined,
      });
      continue;
    }
    if (!client.loggedIn) {
      rows.push({
        ...base,
        tone: "normal",
        status: client.running
          ? t("accounts.clients.notLoggedIn")
          : t("accounts.clients.notRunning"),
        action: client.running ? "scan" : "launch",
      });
      continue;
    }
    if (!client.currentAccountId) {
      // 客户端运行时会锁住登录态文件，读不到具体账号；退出后即可入池。
      rows.push({
        ...base,
        tone: "warn",
        status: t("accounts.clients.locked"),
        action: "",
      });
      continue;
    }
    const pooled = accounts.value.some(
      (item) =>
        item.externalId === client.currentAccountId &&
        item.platform === client.platform,
    );
    if (pooled) {
      rows.push({
        ...base,
        tone: "ok",
        status: client.running
          ? t("accounts.clients.current")
          : t("accounts.clients.inPool"),
        action: "",
      });
      continue;
    }
    rows.push({
      ...base,
      tone: "warn",
      status: t("accounts.clients.pending"),
      action: "import",
    });
  }
  return rows;
});

const clientBusy = ref<string | null>(null);

/** 启动未运行的客户端；结束后重新检测，状态条即时更新。 */
async function launchClient(scope: string): Promise<void> {
  clientBusy.value = scope;
  try {
    const res = await api.launchClient(scope);
    if (res.message) pushToast(res.message);
    else if (!res.alreadyRunning) toastSuccess(t("accounts.clients.launched"));
    await refreshAll();
  } catch (error) {
    toastError((error as Error).message);
  } finally {
    clientBusy.value = null;
  }
}

/**
 * 自动刷新频率：号池页内配置，存本地偏好（localStorage）。
 * 刷新内容 = 号池数据 + 客户端检测（积分/用量等 M2 数据源就绪后自动并入 refreshAll）。
 */
const REFRESH_KEY = "chaierww.pool-refresh-seconds";
const refreshOptions = computed(() => [
  { value: 0, label: t("accounts.refreshOff") },
  { value: 30, label: t("accounts.refresh30") },
  { value: 60, label: t("accounts.refresh60") },
  { value: 300, label: t("accounts.refresh300") },
]);
const refreshSeconds = ref(Number(localStorage.getItem(REFRESH_KEY) ?? 0));

/**
 * 卡片密度：默认紧凑，只留身份 + 积分 + 今日活动；凭据、同步、预检这些
 * 次级信息留给宽松视图。存 sessionStorage，本次会话内记住，下次启动回到紧凑。
 */
const DENSITY_KEY = "chaierww.pool-density";
const density = ref<"compact" | "comfortable">(
  sessionStorage.getItem(DENSITY_KEY) === "comfortable" ? "comfortable" : "compact",
);
function toggleDensity(): void {
  density.value = density.value === "compact" ? "comfortable" : "compact";
  sessionStorage.setItem(DENSITY_KEY, density.value);
}

const sortOptions = computed<
  Array<{
    value: "recent" | "credits" | "expiry" | "name" | "activity" | "score";
    label: string;
  }>
>(() => [
  { value: "recent", label: t("accounts.sort.recent") },
  { value: "credits", label: t("accounts.sort.credits") },
  { value: "expiry", label: t("accounts.sort.expiry") },
  { value: "name", label: t("accounts.sort.name") },
  { value: "activity", label: t("accounts.sort.activity") },
  { value: "score", label: t("accounts.sort.score") },
]);
let refreshTimer: number | null = null;

function stopRefreshTimer(): void {
  if (refreshTimer !== null) {
    window.clearInterval(refreshTimer);
    refreshTimer = null;
  }
}

function runAutoRefresh(): void {
  if (document.hidden || importing.value || jsonDialog.busy) return;
  void refreshAll();
  // 活动余量随 refreshAll 里的 overview 请求一起刷新，不再单独打一次 /api/activities。
  void loadSyncStatus();
  // 本地库读完后，再向平台问一次余额与登录态：号池显示的必须是「现在」的状态。
  void refreshPoolLive();
}

function applyRefreshTimer(): void {
  stopRefreshTimer();
  if (refreshSeconds.value > 0 && !document.hidden) {
    refreshTimer = window.setInterval(runAutoRefresh, refreshSeconds.value * 1000);
  }
}

/** 页面隐藏时停表省请求；回到前台先补一次最新数据，再恢复定时刷新。 */
function onVisibilityChange(): void {
  if (document.hidden) {
    stopRefreshTimer();
    return;
  }
  // 回到前台时直接问一次上游：人离开的这段时间里余额、登录态都可能变了。
  void refreshPoolLive(true);
  if (refreshSeconds.value > 0) {
    runAutoRefresh();
    applyRefreshTimer();
  }
}

watch(refreshSeconds, (value) => {
  localStorage.setItem(REFRESH_KEY, String(value));
  applyRefreshTimer();
});

/**
 * 会话同步状态：每个平台各拉一次，按 accountId 合并。
 * 徽标是辅助信息，任何一个平台取不到就跳过，不影响号池本身。
 */
const syncRows = ref<Record<string, SyncAccountStatus>>({});

async function loadSyncStatus(): Promise<void> {
  const next: Record<string, SyncAccountStatus> = {};
  await Promise.all(
    ["workbuddy-cn", "trae-cn"].map(async (key) => {
      try {
        const data = await api.syncStatus(key);
        for (const row of data.accounts) next[row.accountId] = row;
      } catch {
        // 取不到就不显示徽标。
      }
    }),
  );
  syncRows.value = next;
}

/**
 * 稳定度：切换成功率 / 登录失效 / 续期失败 / 网关失败。
 * 只读本地数据，拉不到就保持空表，不影响号池主流程。
 */
const stabilityRows = ref<Record<string, StabilityAccount>>({});
const isolationRows = ref<Record<string, IsolationItem>>({});
const stabilityDays = ref<7 | 30>(7);
const stabilityOpen = ref(false);
const stabilityLoading = ref(false);

async function loadStability(): Promise<void> {
  stabilityLoading.value = true;
  try {
    const [report, isolation] = await Promise.all([
      api.poolStability(stabilityDays.value),
      api.poolIsolation(),
    ]);
    stabilityRows.value = Object.fromEntries(
      report.items.map((item) => [item.accountId, item]),
    );
    isolationRows.value = Object.fromEntries(
      isolation.items.map((item) => [item.accountId, item]),
    );
  } catch {
    // 稳定度只是辅助判断；读不到时卡片不显示徽标，不假装「0 次失败」。
  } finally {
    stabilityLoading.value = false;
  }
}

/**
 * 号池新鲜度：显式写「更新于几点」，而不是让用户猜列表是不是实时的。
 * 刷新中给一句进行时的说明 —— 余额与登录态都要等上游，不是瞬间完成。
 */
const refreshedLabel = computed(() => {
  if (poolRefreshing.value) return t("accounts.fresh.refreshing");
  if (!poolRefreshedAt.value) return "";
  const time = new Date(poolRefreshedAt.value).toLocaleTimeString(localeTag(), {
    hour: "2-digit",
    minute: "2-digit",
  });
  return t("accounts.fresh.updatedAt", { time });
});

/** 手动重查积分：整次请求失败时给出可重试提示，不再点了没反应。 */
async function reloadCredits(): Promise<void> {
  if (!(await loadCredits(true))) toastError(t("accounts.creditsReloadFailed"));
}

/** 手动重检客户端：失败时说明原因，按钮不会静默停在「检测中」。 */
async function redetectClient(): Promise<void> {
  if (!(await loadDetection())) toastError(t("accounts.detectFailed"));
}

function setStabilityDays(days: 7 | 30): void {
  stabilityDays.value = days;
  void loadStability();
}

onMounted(() => {
  applyRefreshTimer();
  window.addEventListener("keydown", onKeydown);
  document.addEventListener("visibilitychange", onVisibilityChange);
  void nextTick(observeSentinel);
});
onMounted(() => {
  // 从健康中心 / 其他页面切回来时，共享 store 可能还是旧的：重拉账号、体检结论与活动余量。
  void refreshPool();
  // 本地库读的是「上次动作的结果」，进号池再向平台确认一次余额 / 登录态 / 资料。
  void refreshPoolLive(true);
  void loadSyncStatus();
  // 回收站只在打开弹层时才需要明细，但按钮上的角标要有数，所以启动时拉一次。
  void loadRecycleBin();
  void loadStability();
  void loadDuplicates();
  scrollToFocused();
  // 侧栏「上次巡检」带着 ?checkup=1 进来：自动跑一轮只读巡检（不续期、不补跑），
  // 跑完把参数清掉，刷新页面不会重复触发。
  if (route.query.checkup === "1") {
    const rest = { ...route.query };
    delete rest.checkup;
    void router.replace({ path: route.path, query: rest });
    void runPoolCheckup();
  }
});
onBeforeUnmount(() => {
  stopRefreshTimer();
  sentinelObserver?.disconnect();
  sentinelObserver = null;
  if (highlightTimer !== null) window.clearTimeout(highlightTimer);
  window.removeEventListener("keydown", onKeydown);
  document.removeEventListener("visibilitychange", onVisibilityChange);
});

function isCurrent(account: Account): boolean {
  // 按平台匹配各自的当前登录账号：WorkBuddy / Trae 是独立客户端，
  // 各自有独立的 currentAccountId，不能用一个全局 detection 判断。
  const client = clientDetections.value.find((item) => item.platform === account.platform);
  return client?.currentAccountId === account.externalId;
}

/**
 * 导出前先确认一次。
 *
 * 导出物里是**解密后的明文登录凭据**，拿到文件等于拿到这些账号，
 * 落到桌面/网盘/聊天附件都可能泄出去 —— 这一步不能只在 tooltip 里提一句。
 */
function askExport(): void {
  if (!selectedIds.value.size) return;
  confirm.account = null;
  confirm.mode = "export";
  confirm.open = true;
}

/** 导出选中的账号（含登录凭据）为 JSON 文件。 */
async function exportSelected(): Promise<void> {
  const ids = [...selectedIds.value];
  if (!ids.length) return;
  exporting.value = true;
  try {
    const bundle = await api.exportAccounts(ids);
    const stamp = new Date();
    const pad = (value: number) => String(value).padStart(2, "0");
    const name =
      `chaierww-accounts-${stamp.getFullYear()}${pad(stamp.getMonth() + 1)}` +
      `${pad(stamp.getDate())}-${pad(stamp.getHours())}${pad(stamp.getMinutes())}.json`;
    const blob = new Blob([JSON.stringify(bundle, null, 2)], {
      type: "application/json;charset=utf-8",
    });
    const url = URL.createObjectURL(blob);
    const anchor = document.createElement("a");
    anchor.href = url;
    anchor.download = name;
    anchor.click();
    URL.revokeObjectURL(url);
    toastSuccess(
      bundle.skipped
        ? t("accounts.exportPartial", { count: bundle.accounts.length, skipped: bundle.skipped })
        : t("accounts.exportDone", { count: bundle.accounts.length }),
    );
  } catch (error) {
    toastError((error as Error).message);
  } finally {
    exporting.value = false;
  }
}

/** 判断粘贴/拖入的内容是不是本工具的账号导出包（而不是单个登录态 JSON）。 */
function looksLikeAccountBundle(content: string): boolean {
  try {
    const parsed = JSON.parse(content) as { format?: unknown };
    return parsed?.format === "chaierww.accounts";
  } catch {
    return false;
  }
}

/**
 * 认出导出包后预告会恢复什么。
 *
 * 「导入后账号显示未验证」很容易被读成「凭据没导进来」，所以在导入之前就把
 * 「这是号池导出包 / 含 N 个账号的登录凭据」说清楚，别等用户猜。
 *
 * `gapCount` 是包里**自带**的缺口标记（导出时就写进每条 `refreshTokenMissing`）。
 * 有了它，「导入后还是要重新登录」这件事在导入前就能被看见，不用等用户自己撞上。
 */
const detectedBundle = computed(() => {
  const content = jsonDialog.content.trim();
  if (!content || !looksLikeAccountBundle(content)) return null;
  try {
    const parsed = JSON.parse(content) as { accounts?: unknown };
    if (!Array.isArray(parsed.accounts)) return null;
    const entries = parsed.accounts as Array<{ refreshTokenMissing?: unknown }>;
    if (!entries.length) return null;
    const gapCount = entries.filter((item) => item?.refreshTokenMissing === true).length;
    return { count: entries.length, gapCount };
  } catch {
    return null;
  }
});

/** 通用「扫码登录」：每次从 WorkBuddy 起手，平台在弹窗里再切；避免继承上一条重登记录的平台。 */
function openScanDialog(): void {
  openScanFor("workbuddy");
}

/** 按指定平台打开扫码弹窗（状态条 / 卡片重登共用）。 */
function openScanFor(platform: "workbuddy" | "trae"): void {
  oauthPlatform.value = platform;
  oauthOpen.value = true;
}

/** 卡片「重新扫码登录」：按这个号的平台打开对应二维码弹窗。 */
function openRelogin(item: Account): void {
  openScanFor(item.platform === "trae" ? "trae" : "workbuddy");
}

/** 导入后的只读验活：失败时留一条可重试的提示，卡片不会无声停在「未验证」。 */
const verifyState = reactive({ busy: false, ids: [] as string[], reason: "" });

async function runBackgroundVerify(ids: string[]): Promise<void> {
  if (!ids.length) return;
  verifyState.busy = true;
  try {
    await api.refreshCredentials("check", ids);
    verifyState.ids = [];
    verifyState.reason = "";
    await refreshPool();
  } catch (error) {
    verifyState.ids = ids;
    verifyState.reason = (error as Error).message;
  } finally {
    verifyState.busy = false;
  }
}

/** 卡片「从客户端导入」：复用统一导入入口（导入当前客户端登录的号）。 */
function reimportFromClient(item: Account): void {
  void onImport(item.scope);
}

async function onImport(scope?: string): Promise<void> {
  importing.value = true;
  try {
    // 指定平台就只导这个平台（卡片「从客户端导入」）；否则把检测到但不在号池的
    // 客户端逐个平台导入，避免两个客户端都登录时只导第一个。
    const scopes = scope
      ? [scope]
      : [...new Set(pendingClients.value.map((client) => client.scope))];
    const settled = await Promise.allSettled(
      (scopes.length ? scopes : [undefined]).map((key) => api.importAccount(key)),
    );
    const results = settled
      .filter(
        (item): item is PromiseFulfilledResult<{
          created: boolean;
          restored: boolean;
          merged: number;
          account: Account;
        }> => item.status === "fulfilled",
      )
      .map((item) => item.value);
    const failure = settled.find((item) => item.status === "rejected");
    if (!results.length) {
      throw (failure as PromiseRejectedResult).reason;
    }
    const created = results.some((item) => item.created);
    const restored = results.some((item) => item.restored);
    const merged = results.reduce((sum, item) => sum + (item.merged ?? 0), 0);
    if (failure) {
      // 多平台一起入池时，个别平台可能没登录/文件被锁；不能只报成功，把原因带上。
      const reason = (failure.reason as Error)?.message || String(failure.reason);
      pushToast(t("accounts.importPartial", { imported: results.length, reason }));
    } else if (merged > 0) {
      // 平台换了 uid 时同一个号会被当成新号导入，后端按别名把旧条目并进回收站。
      toastSuccess(t("accounts.importedMerged", { count: merged }));
    } else {
      toastSuccess(
        created
          ? t("accounts.importedNew")
          : restored
            ? t("accounts.importedRestored")
            : t("accounts.importedUpdated"),
      );
    }
    track("account_imported", { method: "client", count: results.length });
    await refreshAll();
    // 新号如果落在当前筛选里，直接滚到它并高亮，省得用户再找。
    const newest = results.find((item) => item.created) ?? results[0];
    if (newest) flashAccount(newest.account.id);
    // 入池后补一次只读验活，让卡片立刻从「未验证」变成可用 / 需重登，
    // 不再出现导入了却显示检测不到的空窗期。
    void runBackgroundVerify(results.map((item) => item.account.id));
  } catch (error) {
    toastError((error as Error).message);
  } finally {
    importing.value = false;
  }
}

/** 扫码登录成功后：刷新号池并定位到刚导入的账号。 */
async function onScannedImported(accountId: string): Promise<void> {
  await refreshAll();
  if (accountId) flashAccount(accountId);
}

async function onJsonImport(): Promise<void> {
  const content = jsonDialog.content.trim();
  if (!content) return;
  jsonDialog.busy = true;
  try {
    if (looksLikeAccountBundle(content)) {
      // 导出包整包恢复：账号标识相同的会被覆盖凭据，新增的落进号池。
      const result = await api.importAccountBundle(content);
      jsonDialog.open = false;
      if (result.failed) {
        pushToast(
          t("accounts.importBundlePartial", {
            imported: result.imported,
            failed: result.failed,
          }),
        );
      } else {
        toastSuccess(t("accounts.importBundleDone", { imported: result.imported }));
      }
      if (result.merged > 0) {
        // 导出包里带的是融合前的旧 uid 时，后端会把旧条目并进回收站。
        pushToast(t("accounts.importedMerged", { count: result.merged }));
      }
      await refreshAll();
      track("account_imported", { method: "bundle" });
      return;
    }
    const result = await api.importJsonAccount(content);
    toastSuccess(
      result.merged > 0
        ? t("accounts.importedMerged", { count: result.merged })
        : result.created
          ? t("accounts.importedNew")
          : result.restored
            ? t("accounts.importedRestored")
            : t("accounts.importedUpdated"),
    );
    jsonDialog.open = false;
    track("account_imported", { method: "json" });
    await refreshAll();
  } catch (error) {
    toastError((error as Error).message);
  } finally {
    jsonDialog.busy = false;
  }
}

function askDelete(account: Account): void {
  confirm.mode = "delete";
  confirm.account = account;
  confirm.open = true;
}

async function onConfirm(): Promise<void> {
  const account = confirm.account;
  if (confirm.mode === "export") {
    confirm.open = false;
    await exportSelected();
    return;
  }
  // 清空回收站不需要具体账号，必须在下面那行「没有 account 就 return」之前处理。
  if (confirm.mode === "purge-all") {
    confirm.busy = true;
    try {
      const result = await api.purgeRecycleBin();
      const failed = result.failed.length;
      if (failed) {
        pushToast(
          t("accounts.recycle.purgePartial", {
            success: result.purged,
            failed,
            reason: result.failed[0]?.reason ?? "",
          }),
        );
      } else {
        toastSuccess(t("accounts.recycle.purgedAll", { count: result.purged }));
      }
      // 关联数据没清干净要留在界面上，不能只靠 3 秒 toast。
      recycle.warnings = result.warnings;
      confirm.open = false;
      await Promise.all([loadRecycleBin(), refreshAll()]);
    } catch (error) {
      toastError(t("accounts.recycle.purgeFailed", { reason: (error as Error).message }));
    } finally {
      confirm.busy = false;
    }
    return;
  }
  if (confirm.mode === "purge") {
    if (!account) return;
    confirm.busy = true;
    try {
      const result = await api.purgeAccount(account.id);
      toastSuccess(t("accounts.recycle.purged", { name: result.displayName }));
      recycle.warnings = result.warnings;
      confirm.open = false;
      await Promise.all([loadRecycleBin(), refreshAll()]);
    } catch (error) {
      toastError(t("accounts.recycle.purgeFailed", { reason: (error as Error).message }));
    } finally {
      confirm.busy = false;
    }
    return;
  }
  if (!account && confirm.mode !== "batch-delete") return;
  confirm.busy = true;
  try {
    if (confirm.mode === "batch-delete") {
      const ids = [...selectedIds.value];
      let failed = 0;
      for (const id of ids) {
        try {
          await api.deleteAccount(id);
        } catch {
          failed += 1;
        }
      }
      clearSelection();
      if (failed) {
        pushToast(t("accounts.deletePartial", { success: ids.length - failed, failed }));
      } else {
        toastSuccess(t("accounts.deletedCount", { count: ids.length }));
      }
      await refreshAll();
      // 刚删的号就在回收站里，角标要立刻反映出来，否则「去哪恢复」无从点起。
      void loadRecycleBin();
      confirm.open = false;
      return;
    }
    if (!account) return;
    await api.deleteAccount(account.id);
    toastSuccess(t("accounts.deleted"));
    await refreshAll();
    void loadRecycleBin();
    confirm.open = false;
  } catch (error) {
    toastError((error as Error).message);
  } finally {
    confirm.busy = false;
  }
}

const confirmText = computed(() => {
  const name = confirm.account?.displayName ?? "";
  if (confirm.mode === "purge-all") {
    return {
      title: t("accounts.recycle.purgeAllTitle"),
      message: t("accounts.recycle.purgeAllMessage", { count: recycle.items.length }),
      confirmText: t("accounts.recycle.purgeAllConfirm", { count: recycle.items.length }),
      tone: "danger" as const,
    };
  }
  if (confirm.mode === "purge") {
    return {
      title: t("accounts.recycle.purgeTitle"),
      message: t("accounts.recycle.purgeMessage", { name }),
      confirmText: t("accounts.recycle.purgeConfirm"),
      tone: "danger" as const,
    };
  }
  if (confirm.mode === "export") {
    // 选中里混着缺 refresh token 的账号时，把「导出也解决不了重新登录」当场讲明。
    const base = t("accounts.export.message", { count: selectedCount.value });
    // 文案自带换行前缀，这里只拼内容。
    const gaps = selectedGapCount.value
      ? t("accounts.exportGap", { count: selectedGapCount.value })
      : "";
    return {
      title: t("accounts.export.title"),
      message: base + gaps,
      confirmText: t("accounts.export.confirm", { count: selectedCount.value }),
      tone: "danger" as const,
    };
  }
  if (confirm.mode === "batch-delete") {
    return {
      title: t("accounts.batchDelete.title"),
      // 选择里混着被筛掉的账号时挑明数量：删掉看不见的号是最容易挨骂的误操作。
      message: hiddenSelectedCount.value
        ? t("accounts.batchDelete.messageHidden", {
            count: selectedCount.value,
            hidden: hiddenSelectedCount.value,
          })
        : t("accounts.batchDelete.message", { count: selectedCount.value }),
      confirmText: t("accounts.batchDelete.confirm", { count: selectedCount.value }),
      tone: "danger" as const,
    };
  }
  return {
    title: t("accounts.delete.title"),
    message: t("accounts.delete.message", { name }),
    confirmText: t("accounts.delete.confirm"),
    tone: "danger" as const,
  };
});
</script>

<template>
  <div>
    <PageHeader :title="t('accounts.title')" :subtitle="subtitle">
      <template #actions>
        <!-- 巡检只读、修复会打上游：两颗按钮放在页面顶部，进页第一眼就能看到 -->
        <button
          type="button"
          class="inline-flex items-center gap-1.5 rounded-control border border-line bg-surface px-3 py-2 text-body-sm text-ink-soft transition-colors hover:border-line-strong hover:text-ink disabled:opacity-60"
          :disabled="checkupBusy || credentialBusy || !accounts.length"
          :title="t('accounts.checkup.hint')"
          @click="runPoolCheckup"
        >
          <Loader2 v-if="checkupBusy" :size="14" :stroke-width="1.9" class="animate-spin" />
          <ShieldCheck v-else :size="14" :stroke-width="1.9" />
          {{ checkupBusy ? t("accounts.checkup.running") : t("accounts.checkup.action") }}
        </button>
        <button
          type="button"
          class="inline-flex items-center gap-1.5 rounded-control border border-brand/40 bg-surface px-3 py-2 text-body-sm font-medium text-brand-dark transition-colors hover:bg-brand-soft disabled:opacity-60"
          :disabled="repairBusy || checkupBusy || credentialBusy || !accounts.length"
          :title="t('accounts.checkup.repairHint')"
          @click="runPoolRepair"
        >
          <Loader2 v-if="repairBusy" :size="14" :stroke-width="1.9" class="animate-spin" />
          <Wrench v-else :size="14" :stroke-width="1.9" />
          {{ repairBusy ? t("accounts.checkup.repairing") : t("accounts.checkup.repair") }}
        </button>
        <button
          type="button"
          class="inline-flex items-center gap-1.5 rounded-control bg-brand px-3.5 py-2 text-body-sm font-medium text-white transition-colors hover:bg-brand-dark"
          @click="openScanDialog"
        >
          <QrCode :size="14" :stroke-width="1.9" />
          {{ t("accounts.scanLogin") }}
        </button>
        <button
          type="button"
          class="inline-flex items-center gap-1.5 rounded-control border border-line bg-surface px-3 py-2 text-body-sm text-ink-soft transition-colors hover:border-line-strong hover:text-ink disabled:opacity-60"
          :disabled="jsonDialog.busy"
          @click="openJsonImport"
        >
          <ClipboardPaste :size="14" :stroke-width="1.9" />
          {{ t("accounts.jsonImport") }}
        </button>
        <!-- 删除确认框承诺「保留 30 天可恢复」，这里就是那个恢复入口 -->
        <button
          type="button"
          class="inline-flex items-center gap-1.5 rounded-control px-2.5 py-2 text-body-sm transition-colors hover:text-ink"
          :class="recycle.items.length ? 'text-ink-soft' : 'text-muted'"
          :title="
            recycle.items.length
              ? t('accounts.recycle.countHint', { count: recycle.items.length })
              : t('accounts.recycle.openHint')
          "
          @click="openRecycle"
        >
          <History :size="14" :stroke-width="1.9" />
          {{ t("accounts.recycle.open") }}
          <span
            v-if="recycle.items.length"
            class="rounded-full bg-line-soft px-1.5 py-px text-caption text-ink-soft"
          >
            {{ recycle.items.length }}
          </span>
        </button>
        <!-- 手动刷新：进页、定时轮询、这里共用同一次去重请求，不会重复打接口 -->
        <span v-if="refreshedLabel" class="hidden shrink-0 text-caption text-muted sm:inline">
          {{ refreshedLabel }}
        </span>
        <button
          type="button"
          class="inline-flex items-center justify-center rounded-control p-2 text-muted transition-colors hover:bg-line-soft hover:text-ink disabled:opacity-60"
          :disabled="poolRefreshing"
          :title="poolRefreshing ? t('accounts.fresh.refreshing') : t('accounts.sync.refreshHint')"
          :aria-label="poolRefreshing ? t('accounts.fresh.refreshing') : t('accounts.sync.refresh')"
          @click="refreshPoolLive(true)"
        >
          <Loader2 v-if="poolRefreshing" :size="14" :stroke-width="1.9" class="animate-spin" />
          <RefreshCw v-else :size="14" :stroke-width="1.9" />
        </button>
      </template>
    </PageHeader>

    <div
      v-if="syncError"
      class="mt-3 flex flex-wrap items-center gap-2 rounded-control border border-warn/30 bg-warn-soft px-3 py-2 text-body-sm text-warn"
    >
      <AlertTriangle :size="14" :stroke-width="1.9" class="shrink-0" />
      <span class="flex-1">{{ t("accounts.sync.failed") }}</span>
      <button
        type="button"
        class="shrink-0 font-medium underline decoration-dotted"
        :disabled="poolRefreshing"
        @click="refreshPoolLive(true)"
      >
        {{ t("accounts.sync.retry") }}
      </button>
    </div>

    <div
      v-if="verifyState.reason"
      class="mt-3 flex flex-wrap items-center gap-2 rounded-control border border-warn/30 bg-warn-soft px-3 py-2 text-body-sm text-warn"
    >
      <AlertTriangle :size="14" :stroke-width="1.9" class="shrink-0" />
      <span class="flex-1">
        {{ t("accounts.verifyFailed", { reason: verifyState.reason }) }}
      </span>
      <button
        type="button"
        class="shrink-0 font-medium underline decoration-dotted disabled:opacity-60"
        :disabled="verifyState.busy"
        @click="runBackgroundVerify(verifyState.ids)"
      >
        {{ verifyState.busy ? t("accounts.verifying") : t("accounts.verifyRetry") }}
      </button>
    </div>

    <!-- 首启清单跟着首页走：工作台下线后，号池是新用户第一屏。 -->
    <OnboardingChecklist class="mt-4" />

    <p v-if="localPortsNote" class="mt-2 text-caption text-muted">
      {{ localPortsNote }}
    </p>

    <!-- 登录态分叉：新旧目录各有一份不同的 info，先提示再让用户重切一次 -->
    <div
      v-if="legacyConflicts.length"
      class="mt-3 space-y-1 rounded-card border border-warn/30 bg-warn-soft px-4 py-2.5 text-caption leading-relaxed text-warn"
    >
      <p v-for="item in legacyConflicts" :key="item.path">
        {{ t("accounts.clients.legacyConflict", { label: item.label, path: item.path }) }}
        <span v-if="item.staleIsNewer">{{ t("accounts.clients.legacyStaleWriter") }}</span>
      </p>
    </div>

    <!-- 客户端状态条：每个平台给出当前状态与下一步动作（下载 / 启动 / 扫码 / 入池） -->
    <div
      v-if="clientRows.length"
      class="mt-3 flex flex-wrap items-center gap-x-4 gap-y-2 rounded-card border border-line bg-surface px-4 py-2.5 text-body-sm"
    >
      <span class="text-caption text-muted">{{ t("accounts.clients.title") }}</span>
      <div
        v-for="row in clientRows"
        :key="row.scope"
        class="flex min-w-0 items-center gap-1.5"
      >
        <span class="font-medium text-ink">{{ row.label }}</span>
        <span
          class="truncate"
          :class="
            row.tone === 'warn'
              ? 'text-warn'
              : row.tone === 'ok'
                ? 'text-ink-soft'
                : 'text-muted'
          "
        >
          {{ row.status }}
        </span>
        <a
          v-if="row.action === 'download'"
          :href="row.href"
          target="_blank"
          rel="noreferrer"
          class="shrink-0 text-brand underline-offset-2 hover:underline"
        >
          {{ t("detect.download") }}
        </a>
        <button
          v-else-if="row.action === 'launch'"
          type="button"
          class="shrink-0 text-brand underline-offset-2 hover:underline disabled:opacity-60"
          :disabled="clientBusy === row.scope"
          @click="launchClient(row.scope)"
        >
          {{
            clientBusy === row.scope
              ? t("accounts.clients.launching")
              : t("accounts.clients.launch")
          }}
        </button>
        <button
          v-else-if="row.action === 'scan'"
          type="button"
          class="shrink-0 text-brand underline-offset-2 hover:underline"
          @click="openScanFor(row.platform === 'trae' ? 'trae' : 'workbuddy')"
        >
          {{ t("accounts.scanLogin") }}
        </button>
        <button
          v-else-if="row.action === 'import'"
          type="button"
          class="shrink-0 font-medium text-brand underline-offset-2 hover:underline disabled:opacity-60"
          :disabled="importing"
          @click="onImport(row.scope)"
        >
          {{ importing ? t("accounts.importing") : t("accounts.poolIn") }}
        </button>
      </div>
    </div>

    <!-- 号池健康度：只留 4 个资产维度；凭据明细与今日活动的处置各去对应页面，
         号池不再长出第二套事件列表。 -->
    <SectionCard class="mt-4" :title="t('accounts.health.title')" flush>
      <div class="grid grid-cols-2 gap-px bg-line-soft sm:grid-cols-4">
        <component
          :is="stat.risk || stat.go ? 'button' : 'div'"
          v-for="(stat, index) in health"
          :key="stat.key"
          :type="stat.risk || stat.go ? 'button' : undefined"
          class="stat-tile min-w-0 px-4 py-3 text-left transition-colors duration-200 focus-visible:outline focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-brand/60"
          :class="[
            stat.risk && riskFilter === stat.risk
              ? 'bg-brand-soft'
              : stat.risk || stat.go
                ? 'bg-surface hover:bg-line-soft/60'
                : 'cursor-default bg-surface',
          ]"
          :style="{ animationDelay: `${index * 45}ms` }"
          :title="
            stat.risk === 'total'
              ? t('accounts.health.clearHint')
              : stat.risk
                ? t('accounts.health.filterHint')
                : stat.hint
          "
          @click="onStatClick(stat)"
        >
          <div class="flex items-center gap-1.5 text-caption text-muted">
            <span class="truncate">{{ stat.label }}</span>
            <span
              v-if="stat.tone === 'danger'"
              class="stat-dot stat-dot--danger shrink-0"
              aria-hidden="true"
            />
            <span v-else-if="stat.tone === 'warn'" class="stat-dot shrink-0" aria-hidden="true" />
          </div>
          <div class="mt-1 flex items-baseline gap-1">
            <AnimatedNumber
              :value="stat.value"
              :delay="index * 20"
              class="font-ledger text-metric font-semibold leading-none"
              :class="TONE_TEXT[stat.tone]"
            />
            <span v-if="riskFilter === stat.risk" class="text-micro text-brand-dark">
              {{ t("accounts.health.filtered") }}
            </span>
          </div>
          <div class="mt-1 truncate text-micro text-muted">{{ stat.hint }}</div>
        </component>
      </div>
    </SectionCard>

    <!-- 号池洞察：可调度分布 / 补号计划 / 到期日历。判定与网关选号同源，
         点某一档即按这一档筛卡片，面板数字与列表条数必须对得上。 -->
    <PoolInsightPanel
      class="mt-4"
      :insight="poolInsight"
      :strategy="poolInsightStrategy"
      :days="poolInsightDays"
      :loading="poolInsightLoading"
      :error="poolInsightError"
      :band="bandFilter"
      @strategy="setInsightStrategy"
      @days="setInsightDays"
      @band="setBandFilter"
      @refresh="loadPoolInsight"
      @audit="auditOpen = true"
      @playbook="playbookOpen = true"
    />

    <!-- 批量操作条：选中后出现在工具栏上方，跟着内容走，不浮在视口底部挡卡片 -->
    <div
      v-if="selectedCount"
      class="mt-5 flex flex-wrap items-center gap-2 rounded-control border border-brand/30 bg-brand-soft px-3 py-2"
    >
      <span class="text-body-sm font-medium text-ink">
        {{ t("accounts.selectedOf", { count: selectedCount, total: visible.length }) }}
      </span>
      <span v-if="hiddenSelectedCount" class="text-caption text-warn">
        {{ t("accounts.hiddenSelected", { count: hiddenSelectedCount }) }}
      </span>
      <!-- 全选只在工具栏放一个；这里重复会让「选中共几个」和「再点一次全选」挤在一起 -->
      <button
        type="button"
        class="inline-flex items-center gap-1 rounded-control px-2 py-1 text-caption text-brand-dark transition-colors hover:bg-surface/60"
        :title="t('accounts.invertHint')"
        @click="invertSelection"
      >
        <Shuffle :size="12" :stroke-width="2" />
        {{ t("accounts.invert") }}
      </button>
      <button
        v-if="hiddenSelectedCount"
        type="button"
        class="inline-flex items-center gap-1 rounded-control px-2 py-1 text-caption text-brand-dark underline decoration-dotted transition-colors hover:bg-surface/60"
        :title="t('accounts.keepVisibleHint')"
        @click="keepVisibleOnly"
      >
        {{ t("accounts.keepVisible") }}
      </button>
      <button
        type="button"
        class="inline-flex items-center gap-1.5 rounded-control border border-line bg-surface px-2.5 py-1.5 text-body-sm text-ink-soft transition-colors hover:border-line-strong hover:text-ink disabled:opacity-60"
        :disabled="exporting"
        :title="t('accounts.exportHint')"
        @click="askExport"
      >
        <Loader2 v-if="exporting" :size="12" :stroke-width="2" class="animate-spin" />
        <Download v-else :size="12" :stroke-width="2" />
        {{ exporting ? t("accounts.exporting") : t("accounts.export") }}
      </button>
      <button
        type="button"
        class="inline-flex items-center gap-1.5 rounded-control border border-line bg-surface px-2.5 py-1.5 text-body-sm text-ink-soft transition-colors hover:border-line-strong hover:text-ink disabled:opacity-60"
        :disabled="credentialBusy || checkupBusy"
        :title="t('accounts.credential.refreshHint')"
        @click="runCredentialRenew()"
      >
        <Loader2 v-if="credentialBusy" :size="12" :stroke-width="2" class="animate-spin" />
        <RefreshCw v-else :size="12" :stroke-width="2" />
        {{
          credentialBusy
            ? t("accounts.credential.refreshing")
            : t("accounts.credential.refresh")
        }}
      </button>
      <button
        type="button"
        class="inline-flex items-center gap-1.5 rounded-control border border-brand/40 bg-surface px-2.5 py-1.5 text-body-sm text-brand-dark transition-colors hover:bg-brand-soft disabled:opacity-60"
        :disabled="credentialBusy || checkupBusy"
        :title="t('accounts.batchRun.hint')"
        @click="goActivity([...selectedIds])"
      >
        <Sparkles :size="12" :stroke-width="2" />
        {{ t("accounts.batchRun.label") }}
      </button>
      <button
        type="button"
        class="inline-flex items-center gap-1.5 rounded-control border border-line bg-surface px-2.5 py-1.5 text-body-sm text-ink-soft transition-colors hover:border-line-strong hover:text-ink disabled:opacity-60"
        :title="t('accounts.batchGroup.hint', { count: selectedCount })"
        @click="openGroup([...selectedIds])"
      >
        <Tags :size="12" :stroke-width="2" />
        {{ t("accounts.batchGroup.label") }}
      </button>

      <button
        type="button"
        class="inline-flex items-center gap-1.5 rounded-control border border-danger/30 bg-surface px-2.5 py-1.5 text-body-sm text-danger transition-colors hover:bg-danger-soft"
        @click="askBatchDelete"
      >
        <Trash2 :size="12" :stroke-width="2" />
        {{ t("common.delete") }}
      </button>
      <button
        type="button"
        class="ml-auto inline-flex items-center gap-1 rounded-control px-2 py-1.5 text-body-sm text-muted transition-colors hover:text-ink"
        :title="t('accounts.clearHint')"
        @click="clearSelection"
      >
        <X :size="12" :stroke-width="2" />
        {{ t("accounts.clearSelection") }}
      </button>
    </div>

    <div
      class="flex flex-wrap items-center gap-2"
      :class="selectedCount ? 'mt-2' : 'mt-5'"
    >
      <div class="relative w-[240px] shrink-0">
        <Search :size="14" class="absolute left-3 top-1/2 -translate-y-1/2 text-muted" />
        <input
          v-model="keyword"
          type="text"
          :placeholder="t('accounts.searchPlaceholder')"
          class="w-full rounded-control border border-line bg-surface py-2 pl-9 pr-3 text-body text-ink outline-none transition-colors placeholder:text-muted focus:border-brand"
        />
      </div>

      <!-- 平台筛选做成切换组：只有 2-3 个选项，下拉要多点一次 -->
      <div
        v-if="platformOptions.length > 2"
        class="flex shrink-0 items-center gap-1 rounded-control border border-line bg-surface p-1"
      >
        <button
          v-for="option in platformOptions"
          :key="option.value"
          type="button"
          class="rounded-control px-2.5 py-[5px] text-body-sm transition-colors"
          :class="
            platformFilter === option.value
              ? 'bg-line-soft text-ink'
              : 'text-muted hover:text-ink-soft'
          "
          @click="platformFilter = option.value"
        >
          {{ option.label }}
        </button>
      </div>

      <!-- 登录态筛选：只在确实探测过时出现，避免给没复检过的号池加一排空筛选 -->
      <div
        v-if="accounts.some((item) => item.loginState !== 'unknown')"
        class="flex shrink-0 items-center gap-1 rounded-control border border-line bg-surface p-1"
        :title="t('accounts.login.filterHint')"
      >
        <button
          v-for="option in loginOptions"
          :key="option.value"
          type="button"
          class="rounded-control px-2.5 py-[5px] text-body-sm transition-colors"
          :class="
            loginFilter === option.value
              ? 'bg-line-soft text-ink'
              : 'text-muted hover:text-ink-soft'
          "
          @click="loginFilter = option.value"
        >
          {{ option.label }}
        </button>
      </div>

      <SelectMenu
        v-model="refreshSeconds"
        :options="refreshOptions"
        :title="t('accounts.refreshInterval')"
        class="w-[132px]"
      />

      <!-- 分组筛选：号池里还没有任何分组时不占位，避免多一个永远只有「全部/未分组」的下拉 -->
      <SelectMenu
        v-if="groupOptions.length > 2"
        v-model="groupFilter"
        :options="groupOptions"
        :title="t('accounts.groupFilter')"
        class="w-[132px]"
      />

      <SelectMenu
        v-model="sortBy"
        :options="sortOptions"
        :title="t('accounts.sortBy')"
        class="w-[132px]"
      />

      <!-- 只看还能自动做：配合「全选」把待做的号挑出来一键代做 -->
      <button
        type="button"
        class="inline-flex shrink-0 items-center gap-1.5 rounded-control border px-2.5 py-2 text-body text-ink-soft transition-colors hover:border-line-strong hover:text-ink"
        :class="onlyAuto ? 'border-brand/40 bg-brand-soft/60 text-brand-dark' : 'border-line bg-surface'"
        :aria-pressed="onlyAuto"
        :title="t('accounts.filterAutoHint')"
        @click="onlyAuto = !onlyAuto"
      >
        <Sparkles :size="14" :stroke-width="1.9" />
        {{ t("accounts.filterAuto") }}
      </button>

      <!-- 只看异常：风险筛选一次只能选一种，这里先把「有问题的」整体筛出来 -->
      <button
        type="button"
        class="inline-flex shrink-0 items-center gap-1.5 rounded-control border px-2.5 py-2 text-body text-ink-soft transition-colors hover:border-line-strong hover:text-ink"
        :class="
          onlyAbnormal
            ? 'border-warn/50 bg-warn-soft text-warn'
            : 'border-line bg-surface'
        "
        :aria-pressed="onlyAbnormal"
        :title="t('accounts.filterAbnormalHint')"
        @click="onlyAbnormal = !onlyAbnormal"
      >
        <AlertTriangle :size="14" :stroke-width="1.9" />
        {{ t("accounts.filterAbnormal") }}
      </button>

      <!-- 密度切换：紧凑只留身份/积分/今日活动，宽松补回凭据、同步与预检 -->
      <button
        type="button"
        class="inline-flex items-center gap-1.5 rounded-control border border-line bg-surface px-2.5 py-2 text-body text-ink-soft transition-colors hover:border-line-strong hover:text-ink"
        :title="density === 'compact' ? t('accounts.density.toComfortable') : t('accounts.density.toCompact')"
        :aria-pressed="density === 'comfortable'"
        :aria-label="t('accounts.density.label')"
        @click="toggleDensity"
      >
        <LayoutGrid v-if="density === 'compact'" :size="14" :stroke-width="1.9" />
        <Rows3 v-else :size="14" :stroke-width="1.9" />
      </button>

      <!-- 全选常驻：选中后不搬走，否则按钮会在眼前消失又从别处冒出来 -->
      <button
        type="button"
        class="inline-flex items-center gap-1.5 rounded-control border px-3 py-2 text-body transition-colors disabled:opacity-60"
        :class="
          selectedCount
            ? 'border-brand/40 bg-brand-soft/60 text-brand-dark'
            : 'border-line bg-surface text-ink-soft hover:border-line-strong hover:text-ink'
        "
        :disabled="!visible.length"
        :title="t('accounts.selectAllHint')"
        @click="toggleSelectAll"
      >
        <component
          :is="allSelected ? CheckSquare : someSelected ? MinusSquare : Square"
          :size="14"
          :stroke-width="1.9"
        />
        {{ allSelected ? t("accounts.unselectAll") : t("accounts.selectAll", { count: visible.length }) }}
      </button>

      <!-- 刷新积分：数据拉取动作，弱化成一个右侧的次要按钮，不占筛选的位置 -->
      <button
        type="button"
        class="ml-auto inline-flex items-center gap-1.5 rounded-control px-2.5 py-2 text-body text-muted transition-colors hover:bg-line-soft hover:text-ink disabled:opacity-60"
        :disabled="creditsLoading || loading"
        :title="t('accounts.reloadCredits')"
        @click="reloadCredits"
      >
        <Coins :size="14" :stroke-width="1.9" :class="creditsLoading ? 'animate-pulse' : ''" />
        {{ t("accounts.credits") }}
      </button>

    </div>

    <!-- 异常分型：五类计数各点即筛；右侧批量动作只作用于当前这一类，全部走既有接口 -->
    <div v-if="abnormalTotal" class="mt-3 flex flex-wrap items-center gap-2 text-body-sm">
      <span class="text-ink-soft">{{ t("accounts.abnormal.label") }}</span>
      <button
        v-for="kind in ABNORMAL_ORDER"
        v-show="abnormalCounts[kind] > 0 || abnormalKind === kind"
        :key="kind"
        type="button"
        class="inline-flex items-center gap-1 rounded-full border px-2.5 py-0.5 transition-colors"
        :class="
          abnormalKind === kind
            ? 'border-warn/60 bg-warn-soft text-warn'
            : 'border-line bg-surface text-ink-soft hover:border-warn/40 hover:text-warn'
        "
        :aria-pressed="abnormalKind === kind"
        :title="t('accounts.abnormal.hint')"
        @click="toggleAbnormal(kind)"
      >
        {{ abnormalLabel(kind) }}
        <span class="tabular-nums">{{ abnormalCounts[kind] }}</span>
      </button>

      <div
        v-if="abnormalKind || onlyAbnormal"
        class="ml-auto flex flex-wrap items-center gap-2"
      >
        <span class="text-caption text-muted">
          {{ t("accounts.abnormal.scope", { count: abnormalTargets.length }) }}
        </span>
        <button
          type="button"
          class="inline-flex items-center gap-1 rounded-control border border-line bg-surface px-2.5 py-1 text-caption text-ink-soft transition-colors hover:border-line-strong hover:text-ink disabled:opacity-60"
          :disabled="credentialBusy || !abnormalTargets.length"
          :title="t('accounts.abnormal.renew')"
          @click="renewAbnormal"
        >
          <RefreshCw :size="12" :stroke-width="2" :class="credentialBusy ? 'animate-spin' : ''" />
          {{ t("accounts.abnormal.renew") }}
        </button>
        <button
          type="button"
          class="inline-flex items-center gap-1 rounded-control border border-line bg-surface px-2.5 py-1 text-caption text-ink-soft transition-colors hover:border-line-strong hover:text-ink disabled:opacity-60"
          :disabled="probeBusy || !abnormalTargets.length"
          :title="t('accounts.abnormal.probe')"
          @click="probeAbnormal"
        >
          <ShieldCheck :size="12" :stroke-width="2" :class="probeBusy ? 'animate-pulse' : ''" />
          {{ t("accounts.abnormal.probe") }}
        </button>
        <button
          type="button"
          class="inline-flex items-center gap-1 rounded-control border border-line bg-surface px-2.5 py-1 text-caption text-ink-soft transition-colors hover:border-line-strong hover:text-ink disabled:opacity-60"
          :disabled="!abnormalTargets.length"
          :title="t('accounts.abnormal.diagnose')"
          @click="diagnoseAbnormal"
        >
          <Wrench :size="12" :stroke-width="2" />
          {{ t("accounts.abnormal.diagnose") }}
        </button>
      </div>
    </div>

    <div v-if="riskFilter" class="mt-3 flex items-center gap-2 text-body-sm text-ink-soft">
      <span>{{ t("accounts.health.filterActive") }}</span>
      <button
        type="button"
        class="inline-flex items-center gap-1 rounded-full border border-brand/30 bg-brand-soft px-2.5 py-0.5 text-caption text-brand-dark"
        @click="riskFilter = ''"
      >
        {{ riskLabel }}
        <X :size="11" :stroke-width="2.4" />
      </button>
    </div>

    <!-- 分档筛选：与洞察面板同一口径，这里只负责告诉用户「现在筛的是哪一档」 -->
    <div v-if="bandFilter" class="mt-2 flex items-center gap-2 text-body-sm text-ink-soft">
      <span>{{ t("accounts.health.filterActive") }}</span>
      <button
        type="button"
        class="inline-flex items-center gap-1 rounded-full border border-brand/30 bg-brand-soft px-2.5 py-0.5 text-caption text-brand-dark"
        @click="bandFilter = ''"
      >
        {{ t(BAND_LABEL[bandFilter]) }}
        <X :size="11" :stroke-width="2.4" />
      </button>
    </div>

    <EmptyState
      v-if="!visible.length"
      class="mt-6 rounded-card border border-dashed border-line bg-surface"
      :icon="accounts.length ? Search : UserPlus"
      :title="accounts.length ? t('accounts.noMatch') : t('accounts.empty')"
      :hint="accounts.length ? t('accounts.noMatchHint') : t('accounts.emptyHint')"
    >
      <template #action>
        <template v-if="accounts.length">
          <button
            type="button"
            class="inline-flex items-center gap-1.5 rounded-control border border-line px-3 py-1.5 text-body-sm text-ink-soft transition-colors hover:border-line-strong hover:text-ink"
            @click="resetFilters"
          >
            <X :size="13" :stroke-width="2" />
            {{ t("accounts.emptyClearFilters") }}
          </button>
        </template>
        <template v-else>
          <button
            type="button"
            class="inline-flex items-center gap-1.5 rounded-control bg-brand px-3 py-1.5 text-body-sm font-medium text-white transition-colors hover:bg-brand-dark"
            @click="openScanDialog"
          >
            <QrCode :size="13" :stroke-width="1.9" />
            {{ t("accounts.scanLogin") }}
          </button>
          <button
            type="button"
            class="inline-flex items-center gap-1.5 rounded-control border border-line px-3 py-1.5 text-body-sm text-ink-soft transition-colors hover:border-line-strong hover:text-ink disabled:opacity-60"
            :disabled="jsonDialog.busy"
            @click="openJsonImport"
          >
            <ClipboardPaste :size="13" :stroke-width="1.9" />
            {{ t("accounts.jsonImport") }}
          </button>
          <a
            v-if="installUrl"
            :href="installUrl"
            target="_blank"
            rel="noreferrer"
            class="inline-flex items-center gap-1.5 rounded-control px-2.5 py-1.5 text-body-sm text-brand transition-colors hover:bg-brand-soft"
          >
            <Download :size="13" :stroke-width="1.9" />
            {{ t("detect.download") }}
          </a>
        </template>
      </template>
    </EmptyState>

    <div v-else class="mt-4 grid gap-3 sm:grid-cols-2 lg:grid-cols-3 2xl:grid-cols-4">
      <div
        v-for="account in shown"
        :id="`account-${account.id}`"
        :key="account.id"
        class="pool-card min-w-0 rounded-card transition-[outline] duration-300"
        :class="
          highlightId === account.id
            ? 'outline outline-2 outline-brand outline-offset-2'
            : 'outline outline-2 outline-transparent outline-offset-2'
        "
      >
        <AccountCard
          :account="account"
          :is-current="isCurrent(account)"
          :switch-blocked-reason="switchBlockedReason"
          :busy="importing"
          :credit="credits[account.id] ?? null"
          :activity="activityBriefs[account.id] ?? null"
          :selected="selectedIds.has(account.id)"
          :preview="previews[account.id] ?? null"
          :sync="syncRows[account.id] ?? null"
          :stability="stabilityRows[account.id] ?? null"
          :isolation="isolationRows[account.id] ?? null"
          :band="poolInsightById[account.id]?.band ?? null"
          :score="poolInsightById[account.id]?.score ?? null"
          :band-reasons="(poolInsightById[account.id]?.reasons ?? []).map((item) => item.code)"
          :duplicate-count="duplicateCountById[account.id] ?? 0"
          :client-importable="!serverlessHost"
          :density="density"
          class="h-full"
          @switch="(account) => openSwitch(account, 'manual')"
          @remove="askDelete"
          @toggle="toggleSelect"
          @edit-note="openNote"
          @filter="applyRisk"
          @preview="loadPreview"
          @refresh-credential="(item) => runCredentialRenew([item.id])"
          @resume-credential="resumeCredential"
          @relogin="openRelogin"
          @reimport="reimportFromClient"
          @open-activity="(item) => goActivity([item.id])"
          @diagnose="openDiagnose"
          @history="openHistory"
          @stability="stabilityOpen = true"
          @merge-duplicates="mergeFromBadge"
        />
      </div>
    </div>

    <!-- 自动加载哨兵：滚到这里就补下一页，按钮保留作兜底 -->
    <div ref="sentinelRef" class="h-px w-full" aria-hidden="true"></div>

    <div v-if="hasMore" class="mt-4 flex justify-center">
      <button
        type="button"
        class="inline-flex items-center gap-1.5 rounded-control border border-line bg-surface px-4 py-2 text-body-sm text-ink-soft transition-colors hover:border-line-strong hover:text-ink"
        @click="loadMore"
      >
        {{ t("accounts.loadMore", { rest: visible.length - shown.length }) }}
      </button>
    </div>

    <NoteDialog
      :open="noteDialog.open"
      :account-name="noteDialog.account?.displayName ?? ''"
      :note="noteDialog.account?.note ?? ''"
      :busy="noteDialog.busy"
      @save="saveNote"
      @close="noteDialog.open = false"
    />

    <NoteDialog
      :open="groupDialog.open"
      :account-name="t('accounts.batchGroup.title')"
      :note="groupDialog.value"
      :busy="groupDialog.busy"
      :title="t('accounts.batchGroup.title')"
      :desc="t('accounts.batchGroup.hint', { count: groupDialog.ids.length })"
      :placeholder="t('accounts.batchGroup.placeholder')"
      :max-length="24"
      @save="saveGroup"
      @close="groupDialog.open = false"
    />

    <!-- 只报原因不够：同时给出能直接点的下一步，免得用户卡在「然后呢」 -->
    <p
      v-if="switchBlockedReason"
      class="mt-4 flex flex-wrap items-center gap-2 text-body-sm text-muted"
    >
      {{ t("accounts.hint", { reason: switchBlockedReason }) }}
      <button
        v-if="switchBlockedAction === 'redetect'"
        type="button"
        class="inline-flex items-center rounded-control border border-line bg-surface px-2 py-1 text-caption text-ink-soft transition-colors hover:border-line-strong hover:text-ink"
        @click="redetectClient"
      >
        {{ t("accounts.hint.redetect") }}
      </button>
      <button
        v-else-if="switchBlockedAction === 'settings'"
        type="button"
        class="inline-flex items-center rounded-control border border-line bg-surface px-2 py-1 text-caption text-ink-soft transition-colors hover:border-line-strong hover:text-ink"
        @click="router.push('/settings?tab=env')"
      >
        {{ t("accounts.hint.settings") }}
      </button>
    </p>

    <CredentialDiagnoseDialog
      :open="diagnoseDialog.open"
      :account-id="diagnoseDialog.account?.id ?? null"
      :account-name="diagnoseDialog.account?.displayName"
      @close="diagnoseDialog.open = false"
      @timeline="openTimelineFromDiagnose"
    />

    <AccountTimelineDialog
      :open="timelineDialog.open"
      :account-id="timelineDialog.account?.id ?? null"
      :account-name="timelineDialog.account?.displayName"
      @close="timelineDialog.open = false"
    />

    <CredentialHistoryDialog
      :open="historyDialog.open"
      :account-id="historyDialog.account?.id ?? null"
      :account-name="historyDialog.account?.displayName"
      @close="historyDialog.open = false"
    />

    <StabilityDrawer
      :open="stabilityOpen"
      :items="Object.values(stabilityRows)"
      :isolation="Object.values(isolationRows)"
      :days="stabilityDays"
      :loading="stabilityLoading"
      @close="stabilityOpen = false"
      @days="setStabilityDays"
      @refresh="loadStability"
    />

    <!-- 操作审计：批量改分组 / 改备注 / 合并都能从这里一键退回 -->
    <PoolAuditDrawer
      :open="auditOpen"
      @close="auditOpen = false"
      @changed="refreshAll"
    />

    <!-- 批量策略：筛选 + 动作存一条，手动跑或挂计划任务 -->
    <PoolPlaybookDrawer
      :open="playbookOpen"
      :groups="groupNames"
      @close="playbookOpen = false"
      @changed="refreshAll"
    />

    <!-- 逐字段合并同号：备注取 A、分组取 B 都行 -->
    <MergeFieldsDialog
      :open="mergeDialog.open"
      :rows="mergeDialog.rows"
      :keep-id="mergeDialog.keepId"
      :busy="mergeDialog.busy"
      @close="mergeDialog.open = false"
      @confirm="confirmMerge"
    />

    <ConfirmDialog
      :open="confirm.open"
      :title="confirmText.title"
      :message="confirmText.message"
      :confirm-text="confirmText.confirmText"
      :tone="confirmText.tone"
      :busy="confirm.busy"
      :z-index="recycle.open ? 1002 : 1001"
      @confirm="onConfirm"
      @cancel="confirm.open = false"
    />


    <!-- 扫码登录：OAuth 采集 -->
    <OAuthLoginDialog
      :open="oauthOpen"
      :platform="oauthPlatform"
      @close="oauthOpen = false"
      @imported="onScannedImported"
    />

    <!-- JSON 导入：上传/选择文件 或 粘贴登录态 JSON，平台由后端自动识别 -->
    <Teleport to="body">
      <div
        v-if="jsonDialog.open"
        class="fixed inset-0 z-[var(--z-modal)] grid place-items-center p-4 sm:p-6"
        @click.self="jsonDialog.open = false"
      >
        <div
          ref="jsonPanel"
          role="dialog"
          aria-modal="true"
          tabindex="-1"
          class="max-h-[calc(100vh-2rem)] w-full max-w-[min(560px,calc(100vw-2rem))] overflow-y-auto rounded-card border border-line bg-surface p-5 shadow-float"
        >
          <div class="flex items-center justify-between">
            <h2 class="text-title font-semibold text-ink">{{ t("accounts.jsonImport") }}</h2>
            <button
              type="button"
              class="inline-flex items-center gap-1.5 rounded-control border border-line bg-surface px-2.5 py-1.5 text-body-sm text-ink-soft transition-colors hover:border-line-strong hover:text-ink"
              @click="pickFile"
            >
              <FileUp :size="13" :stroke-width="1.9" />
              {{ t("accounts.chooseFile") }}
            </button>
          </div>
          <p class="mt-1.5 text-body-sm leading-relaxed text-muted">
            {{ t("accounts.jsonDesc") }}
          </p>

          <input
            ref="fileInputRef"
            type="file"
            accept=".json,.txt,.info,application/json,text/plain"
            class="hidden"
            @change="onFileChosen"
          />

          <div
            class="mt-3 rounded-control border border-dashed border-line bg-line-soft/40 px-4 py-3 transition-colors"
            :class="jsonDialog.fileName ? 'border-brand' : ''"
            @dragover="onDragOver"
            @drop.prevent="onFileDrop"
          >
            <div v-if="jsonDialog.fileName" class="flex items-center gap-2 text-body-sm text-ink">
              <FileUp :size="14" :stroke-width="1.9" class="text-brand" />
              <span class="min-w-0 flex-1 truncate">{{ jsonDialog.fileName }}</span>
              <span class="shrink-0 text-muted">{{ t("accounts.fileLoaded") }}</span>
            </div>
            <div v-else class="text-center text-body-sm text-muted">
              {{ t("accounts.dropHere") }}
            </div>
          </div>

          <textarea
            v-model="jsonDialog.content"
            rows="9"
            spellcheck="false"
            :placeholder="t('accounts.jsonPlaceholder')"
            class="mt-3 w-full resize-y rounded-control border border-line bg-surface p-3 font-mono text-body-sm leading-relaxed text-ink outline-none transition-colors placeholder:text-muted focus:border-brand"
          ></textarea>

          <!-- 认出是本工具的导出包：明确告知含登录凭据，别让用户猜导入后有没有凭据 -->
          <div
            v-if="detectedBundle"
            class="mt-2 flex items-start gap-2 rounded-control bg-brand-soft px-3 py-2 text-body-sm leading-relaxed text-brand-dark"
          >
            <Download :size="13" :stroke-width="1.9" class="mt-0.5 shrink-0" />
            <span>{{ t("accounts.bundleDetected", { count: detectedBundle.count }) }}</span>
          </div>

          <!-- 导出包里自带的缺口标记：导入前就说清「这几个过期要重登」 -->
          <div
            v-if="detectedBundle && detectedBundle.gapCount"
            class="mt-2 flex items-start gap-2 rounded-control bg-warn-soft/70 px-3 py-2 text-body-sm leading-relaxed text-warn"
          >
            <AlertTriangle :size="13" :stroke-width="1.9" class="mt-0.5 shrink-0" />
            <span>{{ t("accounts.importBundleGap", { count: detectedBundle.gapCount }) }}</span>
          </div>

          <p v-if="jsonDialog.error" class="mt-2 text-body-sm text-danger">{{ jsonDialog.error }}</p>

          <div class="mt-4 flex justify-end gap-2">
            <button
              type="button"
              class="rounded-control border border-line px-3.5 py-2 text-body-sm text-ink-soft transition-colors hover:border-line-strong hover:text-ink"
              @click="jsonDialog.open = false"
            >
              {{ t("common.cancel") }}
            </button>
            <button
              type="button"
              class="rounded-control bg-brand px-3.5 py-2 text-body-sm font-medium text-white transition-colors hover:bg-brand-dark disabled:opacity-60"
              :disabled="jsonDialog.busy || !jsonDialog.content.trim()"
              @click="onJsonImport"
            >
              {{ jsonDialog.busy ? t("accounts.importing") : t("accounts.import") }}
            </button>
          </div>
        </div>
      </div>
    </Teleport>

    <!-- 号池体检结果：四项数字 + 安全修复回执 + 每条问题的下一步 -->
    <Teleport to="body">
      <div
        v-if="checkupOpen && checkup"
        class="fixed inset-0 z-[var(--z-modal)] grid place-items-center p-4 sm:p-6"
        @click.self="checkupOpen = false"
      >
        <div
          ref="checkupPanel"
          role="dialog"
          aria-modal="true"
          tabindex="-1"
          class="max-h-[calc(100vh-2rem)] w-full max-w-[min(640px,calc(100vw-2rem))] overflow-y-auto rounded-card border border-line bg-surface p-5 shadow-float"
        >
          <div class="flex items-start justify-between gap-3">
            <div>
              <h2 class="text-title font-semibold text-ink">{{ t("accounts.checkup.title") }}</h2>
              <p class="mt-1 text-body-sm leading-relaxed text-muted">
                {{ t("accounts.checkup.subtitle", {
                  accounts: checkup.accounts.length,
                  ms: checkup.durationMs,
                }) }}
              </p>
            </div>
            <button
              type="button"
              class="shrink-0 rounded-control p-1 text-muted transition-colors hover:bg-line-soft hover:text-ink"
              @click="checkupOpen = false"
            >
              <X :size="15" :stroke-width="2" />
            </button>
          </div>

          <div class="mt-4 grid grid-cols-2 gap-2 sm:grid-cols-4">
            <div class="rounded-control border border-line px-3 py-2">
              <div class="text-caption text-muted">{{ t("accounts.checkup.login") }}</div>
              <div
                class="mt-0.5 font-ledger text-metric font-semibold leading-none"
                :class="checkupCounts.login ? 'text-warn' : 'text-ink'"
              >
                {{ checkupCounts.login }}
              </div>
            </div>
            <div class="rounded-control border border-line px-3 py-2">
              <div class="text-caption text-muted">{{ t("accounts.checkup.credential") }}</div>
              <div
                class="mt-0.5 font-ledger text-metric font-semibold leading-none"
                :class="checkupCounts.credential ? 'text-warn' : 'text-ink'"
              >
                {{ checkupCounts.credential }}
              </div>
            </div>
            <div class="rounded-control border border-line px-3 py-2">
              <div class="text-caption text-muted">{{ t("accounts.checkup.isolation") }}</div>
              <div
                class="mt-0.5 font-ledger text-metric font-semibold leading-none"
                :class="checkupCounts.isolation ? 'text-warn' : 'text-ink'"
              >
                {{ checkupCounts.isolation }}
              </div>
            </div>
            <div class="rounded-control border border-line px-3 py-2">
              <div class="text-caption text-muted">{{ t("accounts.checkup.supply") }}</div>
              <div
                class="mt-0.5 font-ledger text-metric font-semibold leading-none"
                :class="checkupCounts.supply ? 'text-warn' : 'text-ink'"
              >
                {{ checkupCounts.supply }}
              </div>
            </div>
          </div>

          <p
            v-if="checkup.fix"
            class="mt-3 rounded-control px-3 py-2 text-body-sm"
            :class="
              checkup.fix.enabled
                ? 'bg-brand-soft text-brand-dark'
                : 'bg-line-soft text-muted'
            "
          >
            <template v-if="checkup.fix.enabled">
              {{ t("accounts.checkup.fixed", {
                refreshed: checkup.fix.refreshed,
                rerun: checkup.fix.rerunPairs,
              }) }}
            </template>
            <template v-else>{{ t("accounts.checkup.disabled") }}</template>
          </p>

          <p v-if="checkupErrorEntries.length" class="mt-2 text-caption text-warn">
            {{ t("accounts.checkup.errors", { items: checkupErrorText }) }}
          </p>

          <div
            v-if="checkupDuplicates.length"
            class="mt-4 rounded-control border border-line px-3 py-2"
          >
            <div class="text-caption text-muted">
              {{ t("accounts.checkup.duplicates", { count: checkupDuplicates.length }) }}
            </div>
            <ul class="mt-1.5 space-y-1.5">
              <li
                v-for="group in checkupDuplicates"
                :key="group.keepId"
                class="flex flex-wrap items-center gap-x-2 gap-y-1 rounded-control bg-line-soft/40 px-2 py-1.5"
              >
                <span class="min-w-0 flex-1 truncate text-body-sm text-ink">
                  {{ group.accounts.map((item) => item.displayName || item.externalId).join(" / ") }}
                </span>
                <button
                  type="button"
                  class="shrink-0 rounded-control border border-line px-2 py-1 text-caption text-ink-soft transition-colors hover:border-line-strong hover:text-ink disabled:opacity-50"
                  :disabled="mergeBusy !== null"
                  @click="mergeDuplicateGroup(group)"
                >
                  {{ mergeBusy === group.keepId ? t("accounts.checkup.merging") : t("accounts.checkup.merge") }}
                </button>
              </li>
            </ul>
          </div>

          <div
            v-if="!checkupIssues.length && !checkupDuplicates.length"
            class="mt-4 rounded-control border border-dashed border-line bg-line-soft/40 px-4 py-8 text-center text-body-sm text-muted"
          >
            {{ t("accounts.checkup.noIssues") }}
          </div>
          <ul v-else-if="checkupIssues.length" class="mt-4 space-y-1.5">
            <li
              v-for="(issue, index) in checkupIssues"
              :key="`${issue.kind}-${issue.accountId ?? index}`"
              class="flex flex-wrap items-center gap-x-2 gap-y-1 rounded-control border border-line px-3 py-2"
            >
              <span class="shrink-0 rounded-badge bg-line-soft px-1.5 py-px text-micro text-ink-soft">
                {{ t(CHECKUP_KIND_LABEL[issue.kind]) }}
              </span>
              <span class="min-w-0 flex-1 truncate text-body-sm text-ink">
                {{ issue.displayName || issue.accountId || issue.detail }}
              </span>
              <span
                v-if="issue.displayName"
                class="min-w-0 text-caption text-muted"
                :title="issue.detail"
              >
                {{ issue.detail }}
              </span>
              <button
                type="button"
                class="shrink-0 rounded-control border border-line px-2 py-1 text-caption text-ink-soft transition-colors hover:border-line-strong hover:text-ink"
                @click="handleCheckupIssue(issue)"
              >
                {{ t(CHECKUP_ACTION_LABEL[issue.next]) }}
              </button>
            </li>
          </ul>

          <div class="mt-4 flex justify-end">
            <button
              type="button"
              class="rounded-control border border-line px-3.5 py-2 text-body-sm text-ink-soft transition-colors hover:border-line-strong hover:text-ink"
              @click="checkupOpen = false"
            >
              {{ t("accounts.checkup.close") }}
            </button>
          </div>
        </div>
      </div>
    </Teleport>

    <!-- 回收站：软删除的账号在这里放 30 天，期间可恢复到号池 -->
    <Teleport to="body">
      <div
        v-if="recycle.open"
        class="fixed inset-0 z-[var(--z-modal)] grid place-items-center p-4 sm:p-6"
        @click.self="recycle.open = false"
      >
        <div
          ref="recyclePanel"
          role="dialog"
          aria-modal="true"
          tabindex="-1"
          class="max-h-[calc(100vh-2rem)] w-full max-w-[min(560px,calc(100vw-2rem))] overflow-y-auto rounded-card border border-line bg-surface p-5 shadow-float"
        >
          <div class="flex items-start justify-between gap-3">
            <div>
              <h2 class="text-title font-semibold text-ink">{{ t("accounts.recycle.title") }}</h2>
              <p class="mt-1 text-body-sm leading-relaxed text-muted">
                {{ t("accounts.recycle.desc") }}
              </p>
            </div>
            <div class="flex shrink-0 items-center gap-1.5">
              <button
                v-if="recycle.items.length"
                type="button"
                class="inline-flex items-center gap-1 rounded-control border border-danger/30 px-2.5 py-1.5 text-body-sm font-medium text-danger transition-colors hover:bg-danger-soft disabled:opacity-60"
                :disabled="recycle.busy"
                :title="t('accounts.recycle.purgeAllHint', { count: recycle.items.length })"
                @click="askPurgeAll()"
              >
                <Trash2 :size="12" :stroke-width="2" />
                {{ t("accounts.recycle.purgeAll") }}
              </button>
              <button
                type="button"
                class="rounded-control p-1 text-muted transition-colors hover:bg-line-soft hover:text-ink"
                @click="recycle.open = false"
              >
                <X :size="15" :stroke-width="2" />
              </button>
            </div>
          </div>

          <p v-if="recycle.error" class="mt-3 text-body-sm text-danger">
            {{ t("accounts.recycle.loadFailed", { reason: recycle.error }) }}
          </p>

          <!-- 账号已删、但关联数据没清干净：留在界面上，别让用户错过 -->
          <ul
            v-if="recycle.warnings.length"
            class="mt-3 space-y-1 rounded-control border border-warn/30 bg-warn-soft/50 px-3 py-2"
          >
            <li v-for="(warning, index) in recycle.warnings" :key="index" class="text-caption leading-relaxed text-warn">
              {{ t("accounts.recycle.purgeCleanupWarning", { reason: warning }) }}
            </li>
          </ul>

          <div
            v-else-if="recycle.busy && !recycle.items.length"
            class="mt-4 flex items-center justify-center gap-2 py-8 text-body-sm text-muted"
          >
            <Loader2 :size="14" :stroke-width="2" class="animate-spin" />
            {{ t("accounts.recycle.busy") }}
          </div>

          <div
            v-else-if="!recycle.items.length"
            class="mt-4 rounded-control border border-dashed border-line bg-line-soft/40 px-4 py-10 text-center"
          >
            <p class="text-body-sm text-ink-soft">{{ t("accounts.recycle.empty") }}</p>
            <p class="mt-1 text-caption text-muted">{{ t("accounts.recycle.emptyHint") }}</p>
          </div>

          <ul v-else class="mt-3 max-h-[336px] space-y-1.5 overflow-y-auto pr-1">
            <li
              v-for="item in recycle.items"
              :key="item.id"
              class="flex items-center gap-2.5 rounded-control border border-line px-3 py-2"
            >
              <div class="min-w-0 flex-1">
                <div class="flex items-center gap-1.5">
                  <span class="truncate text-body-sm text-ink">{{ item.displayName }}</span>
                  <span
                    class="shrink-0 rounded-badge bg-line-soft px-1.5 py-px text-micro text-muted"
                  >
                    {{ platformLabel(item.platform) }}
                  </span>
                </div>
                <p class="mt-0.5 text-caption text-muted">
                  {{
                    item.daysLeft > 0
                      ? t("accounts.recycle.daysLeft", { days: item.daysLeft })
                      : t("accounts.recycle.dueToday")
                  }}
                </p>
              </div>
              <button
                type="button"
                class="inline-flex shrink-0 items-center gap-1 rounded-control border border-brand/30 bg-brand-soft px-2.5 py-1.5 text-body-sm font-medium text-brand-dark transition-colors hover:bg-brand-soft/70 disabled:opacity-60"
                :disabled="recycle.busy"
                @click="restoreFromRecycle(item)"
              >
                <RotateCcw :size="12" :stroke-width="2" />
                {{ t("accounts.recycle.restore") }}
              </button>
              <!-- 不可逆操作，用文字而非纯图标：图标语义不够明确 -->
              <button
                type="button"
                class="inline-flex shrink-0 items-center gap-1 rounded-control border border-danger/30 px-2.5 py-1.5 text-body-sm font-medium text-danger transition-colors hover:bg-danger-soft disabled:opacity-60"
                :disabled="recycle.busy"
                :title="t('accounts.recycle.purgeHint')"
                @click="askPurge(item)"
              >
                {{ t("accounts.recycle.purge") }}
              </button>
            </li>
          </ul>
        </div>
      </div>
    </Teleport>
  </div>
</template>

<style scoped>
/*
 * 卡片渲染预算：屏幕外的卡片跳过布局与绘制，只保留占位高度。
 * 号池上千条时这是最省的一刀 —— 元素仍在 DOM 里（选择、定位、深链都照旧），
 * 只是浏览器不必为看不见的卡片重排。`contain-intrinsic-size` 给的是经验高度，
 * 渲染后会自动纠正，所以滚动条不会跳。
 */
.pool-card {
  content-visibility: auto;
  contain-intrinsic-size: auto 260px;
}
</style>
