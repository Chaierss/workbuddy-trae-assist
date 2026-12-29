import { describe, expect, it } from "vitest";
import type { Account } from "../api";
import {
  GROUP_NONE,
  buildIndex,
  filterAccounts,
  type AccountFilterState,
  type FilterContext,
} from "./accountFilter";

function account(index: number, overrides: Partial<Account> = {}): Account {
  const platform = index % 3 === 0 ? "trae" : "workbuddy";
  return {
    id: `a-${index}`,
    scope: platform === "trae" ? "trae-cn" : "workbuddy-cn",
    platform,
    externalId: `ext-${index}`,
    displayName: `账号 ${index}`,
    note: index % 7 === 0 ? "备用" : "",
    groupName: index % 4 === 0 ? "工作" : "",
    avatarPath: null,
    source: "local_import",
    credentialState: index % 10 === 0 ? "relogin_required" : "usable",
    credentialExpiresAt: null,
    credentialRefreshable: true,
    credentialDeviceForeign: false,
    credentialCheckedAt: null,
    credentialRefreshedAt: null,
    credentialDetail: "",
    credentialErrorCode: "",
    credentialNextRetryAt: null,
    credentialAutoPaused: index % 11 === 0,
    credentialReconcileAt: null,
    credentialReconcileResult: "",
    loginState: index % 9 === 0 ? "invalid" : index % 13 === 0 ? "expiring" : "valid",
    lastLoginProbeAt: null,
    loginProbeDetail: "",
    lastUsedAt: new Date(Date.UTC(2026, 11, 1, 0, 0, index % 60)).toISOString(),
    createdAt: "2026-01-01T00:00:00Z",
    updatedAt: "2026-01-01T00:00:00Z",
    deletedAt: null,
    ...overrides,
  };
}

function baseState(overrides: Partial<AccountFilterState> = {}): AccountFilterState {
  return {
    keyword: "",
    platform: "all",
    group: "",
    onlyAuto: false,
    onlyAbnormal: false,
    abnormalKind: "",
    login: "",
    risk: "",
    sortBy: "recent",
    ...overrides,
  };
}

function context(accounts: Account[]): FilterContext {
  const credits: FilterContext["credits"] = {};
  const briefs: FilterContext["briefs"] = {};
  for (const item of accounts) {
    const index = Number(item.id.split("-")[1]);
    credits[item.id] = {
      available: true,
      credits: index % 5 === 0 ? 20 : 900,
      expiresAt: index % 6 === 0 ? 1_800_000_000_000 : null,
      expiringSoon: index % 8 === 0,
      error: null,
    };
    briefs[item.id] = { automated: index % 2, manual: index % 3 === 0 ? 1 : 0 };
  }
  return {
    credits,
    briefs,
    credentialIssueIds: new Set(accounts.filter((_, i) => i % 17 === 0).map((a) => a.id)),
    now: Date.UTC(2026, 11, 28),
    locale: "zh-CN",
  };
}

describe("accountFilter", () => {
  const accounts = Array.from({ length: 60 }, (_, index) => account(index));
  const ctx = context(accounts);
  const index = buildIndex(accounts, ctx);

  it("按平台与分组筛出同一批号", () => {
    const trae = filterAccounts(index, baseState({ platform: "trae" }), ctx);
    expect(trae.length).toBe(20);
    expect(trae.every((item) => item.platform === "trae")).toBe(true);

    const grouped = filterAccounts(index, baseState({ group: "工作" }), ctx);
    expect(grouped.length).toBe(15);
    expect(grouped.every((item) => item.groupName === "工作")).toBe(true);

    const ungrouped = filterAccounts(index, baseState({ group: GROUP_NONE }), ctx);
    expect(ungrouped.length).toBe(45);
  });

  it("关键字搜显示名、备注、分组与平台英文名", () => {
    expect(filterAccounts(index, baseState({ keyword: "备用" }), ctx).length).toBe(9);
    expect(filterAccounts(index, baseState({ keyword: "WorkBuddy" }), ctx).length).toBe(40);
    expect(filterAccounts(index, baseState({ keyword: "账号 7" }), ctx).length).toBeGreaterThan(0);
  });

  it("只看异常与分型筛选按预计算的分型命中", () => {
    const abnormal = filterAccounts(index, baseState({ onlyAbnormal: true }), ctx);
    expect(abnormal.length).toBeGreaterThan(0);
    expect(abnormal.some((item) => item.loginState === "invalid")).toBe(true);

    const paused = filterAccounts(index, baseState({ abnormalKind: "paused" }), ctx);
    expect(paused.every((item) => item.credentialAutoPaused)).toBe(true);

    const low = filterAccounts(index, baseState({ abnormalKind: "lowCredits" }), ctx);
    expect(low.every((item) => item.id.split("-")[1] !== undefined)).toBe(true);
    expect(low.length).toBe(8);
  });

  it("风险筛选：凭据问题 / 低积分 / 该续期 / 今日待做", () => {
    expect(filterAccounts(index, baseState({ risk: "credential" }), ctx).length).toBe(4);
    expect(
      filterAccounts(index, baseState({ risk: "low" }), ctx).every((item) => {
        const info = ctx.credits[item.id];
        return Boolean(info?.available) && (info?.credits ?? 0) < 100;
      }),
    ).toBe(true);
    expect(filterAccounts(index, baseState({ risk: "renew" }), ctx).length).toBe(0);
    // 有可自动（奇数号 30 个）或有需手动（3 的倍数 20 个）的并集 = 40。
    expect(filterAccounts(index, baseState({ risk: "today" }), ctx).length).toBe(40);
  });

  it("排序：最近使用降序、名字升序、积分降序", () => {
    const recent = filterAccounts(index, baseState(), ctx);
    const times = recent.map((item) => Date.parse(item.lastUsedAt ?? ""));
    expect([...times].sort((a, b) => b - a)).toEqual(times);

    const byName = filterAccounts(index, baseState({ sortBy: "name" }), ctx);
    expect(byName.map((item) => item.displayName)).toEqual(
      [...byName.map((item) => item.displayName)].sort((a, b) =>
        a.localeCompare(b, "zh-CN"),
      ),
    );

    const byCredits = filterAccounts(index, baseState({ sortBy: "credits" }), ctx);
    const values = byCredits.map((item) => ctx.credits[item.id]?.credits ?? -1);
    expect([...values].sort((a, b) => b - a)).toEqual(values);
  });

  it("不修改索引本身（同样的入参跑两次结果一致）", () => {
    const first = filterAccounts(index, baseState({ platform: "workbuddy" }), ctx);
    const second = filterAccounts(index, baseState({ platform: "workbuddy" }), ctx);
    expect(second.map((item) => item.id)).toEqual(first.map((item) => item.id));
    expect(index.all.length).toBe(60);
  });

  it("分档筛选与按分排序读洞察结论，不自己重算", () => {
    // 分数与分档由后端洞察给出，这里只验证筛选 / 排序忠实使用它们。
    const scores: Record<string, number> = {};
    const bands: Record<string, string> = {};
    for (const item of accounts) {
      const value = (Number(item.id.split("-")[1]) * 13) % 100;
      scores[item.id] = value;
      bands[item.id] = value >= 75 ? "primary" : value >= 50 ? "backup" : value >= 25 ? "watch" : "cooling";
    }
    const insightCtx: FilterContext = { ...ctx, scores, bands };
    const insightIndex = buildIndex(accounts, insightCtx);

    const primary = filterAccounts(insightIndex, baseState({ band: "primary" }), insightCtx);
    expect(primary.length).toBeGreaterThan(0);
    expect(primary.every((item) => bands[item.id] === "primary")).toBe(true);

    const byScore = filterAccounts(insightIndex, baseState({ sortBy: "score" }), insightCtx);
    const values = byScore.map((item) => scores[item.id]);
    expect([...values].sort((a, b) => b - a)).toEqual(values);
  });
});

describe("accountFilter 基准（500 号）", () => {
  it("P95 单次筛选 < 50ms", () => {
    const accounts = Array.from({ length: 500 }, (_, index) => account(index));
    const ctx = context(accounts);
    const index = buildIndex(accounts, ctx);
    const scenarios: AccountFilterState[] = [
      baseState(),
      baseState({ platform: "trae" }),
      baseState({ group: "工作", sortBy: "credits" }),
      baseState({ onlyAbnormal: true, sortBy: "activity" }),
      baseState({ keyword: "备用", sortBy: "name" }),
      baseState({ risk: "low", login: "valid" }),
    ];

    // 预热：第一轮把 JIT 与桶结构跑热，避免把冷启动算进 P95。
    for (const state of scenarios) filterAccounts(index, state, ctx);

    const samples: number[] = [];
    for (let round = 0; round < 20; round += 1) {
      for (const state of scenarios) {
        const started = performance.now();
        filterAccounts(index, state, ctx);
        samples.push(performance.now() - started);
      }
    }
    samples.sort((a, b) => a - b);
    const p95 = samples[Math.floor(samples.length * 0.95)];
    expect(p95).toBeLessThan(50);
  });

  it("500 号建索引 < 50ms", () => {
    const accounts = Array.from({ length: 500 }, (_, index) => account(index));
    const ctx = context(accounts);
    const started = performance.now();
    buildIndex(accounts, ctx);
    expect(performance.now() - started).toBeLessThan(50);
  });
});
