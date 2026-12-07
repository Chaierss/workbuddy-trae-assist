// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

/**
 * 活动流水的共享缓存：活动页与任务中心抽屉看同一份数据，
 * 30 秒内重复读取只打一次接口，force 才强制回读。
 */
function jsonResponse(body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
}

beforeEach(() => {
  // stores/app.ts 在导入时读取系统主题，jsdom 没有 matchMedia，先补一个空实现。
  vi.stubGlobal(
    "matchMedia",
    vi.fn().mockReturnValue({
      matches: false,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    }),
  );
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.resetModules();
});

describe("活动流水共享缓存", () => {
  it("并发读取只请求一次，force 才重新拉取", async () => {
    // 每次调用都要新建 Response：复用同一个对象时 body 只能读一次。
    const fetchMock = vi
      .fn()
      .mockImplementation(() => Promise.resolve(jsonResponse({ since: "2026-12-01", runs: [] })));
    vi.stubGlobal("fetch", fetchMock);
    const store = await import("./app");

    await Promise.all([store.loadActivityRuns(), store.loadActivityRuns()]);
    expect(fetchMock).toHaveBeenCalledTimes(1);

    // 30 秒内继续读取命中缓存。
    await store.loadActivityRuns();
    expect(fetchMock).toHaveBeenCalledTimes(1);

    // 执行 / 重跑后强制回读。
    await store.loadActivityRuns(true);
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("活动目录在 5 分钟内复用缓存", async () => {
    const fetchMock = vi
      .fn()
      .mockImplementation(() =>
        Promise.resolve(jsonResponse({ entries: [{ key: "checkin" }] })),
      );
    vi.stubGlobal("fetch", fetchMock);
    const store = await import("./app");

    await store.loadActivityCatalog();
    await store.loadActivityCatalog();
    expect(fetchMock).toHaveBeenCalledTimes(1);

    // 目录更新（或用户手动刷新）时 force 才重新拉取。
    await store.loadActivityCatalog(true);
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("今日成效同样复用缓存", async () => {
    const fetchMock = vi
      .fn()
      .mockImplementation(() => Promise.resolve(jsonResponse({ day: "2026-12-07", total: 0 })));
    vi.stubGlobal("fetch", fetchMock);
    const store = await import("./app");

    await store.loadActivityToday();
    await store.loadActivityToday();
    expect(fetchMock).toHaveBeenCalledTimes(1);

    await store.loadActivityToday(true);
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(store.activityToday.value?.day).toBe("2026-12-07");
  });
});
