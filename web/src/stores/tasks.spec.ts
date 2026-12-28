// @vitest-environment jsdom
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  clearFinished,
  failedCount,
  retryTask,
  runTask,
  taskItems,
} from "./tasks";

describe("任务中心", () => {
  beforeEach(() => {
    clearFinished();
  });

  it("成功与失败都留下回执，失败可重试", async () => {
    await runTask({
      kind: "backup",
      title: "创建备份",
      run: async () => "ok",
    });
    let attempts = 0;
    const failing = runTask({
      kind: "credential-refresh",
      title: "续期凭据",
      run: async () => {
        attempts += 1;
        if (attempts === 1) throw new Error("上游 502");
        return "ok";
      },
    });
    await expect(failing).rejects.toThrow("上游 502");
    expect(failedCount.value).toBe(1);

    const failed = taskItems.value.find((item) => item.status === "failed");
    expect(failed?.message).toBe("上游 502");
    if (failed) await retryTask(failed.id);
    expect(failedCount.value).toBe(0);
  });

  it("同一动作连续成功只保留最近一条回执", async () => {
    for (const round of [1, 2, 3]) {
      await runTask({
        kind: "activity-run",
        title: "执行活动",
        run: async () => round,
        message: `第 ${round} 次`,
      });
    }
    const receipts = taskItems.value.filter(
      (item) => item.status === "ok" && item.kind === "activity-run",
    );
    expect(receipts).toHaveLength(1);
    expect(receipts[0].message).toBe("第 3 次");
  });

  it("同一动作进行中不允许重复发起", async () => {
    const gate: { release: () => void } = { release: () => undefined };
    const first = runTask({
      kind: "activity-run",
      title: "执行活动",
      run: () =>
        new Promise<void>((resolve) => {
          gate.release = resolve;
        }),
    });
    await expect(
      runTask({
        kind: "activity-run",
        title: "执行活动",
        run: async () => undefined,
      }),
    ).rejects.toThrow("正在进行中");
    gate.release();
    await first;
  });

  it("运行中会落「进行中」快照，结束后清掉", async () => {
    const gate: { release: () => void } = { release: () => undefined };
    const pending = runTask({
      kind: "pool-checkup",
      title: "号池诊断",
      run: () =>
        new Promise<void>((resolve) => {
          gate.release = resolve;
        }),
    });
    expect(localStorage.getItem("chaierww.tasks.inflight")).toContain("pool-checkup");
    gate.release();
    await pending;
    expect(localStorage.getItem("chaierww.tasks.inflight")).toBeNull();
  });

  it("上次退出时没跑完的动作，下次启动是「已中断」而不是一直转圈", async () => {
    localStorage.setItem(
      "chaierww.tasks.inflight",
      JSON.stringify([
        { id: "inflight-1", kind: "activity-run", title: "执行活动", startedAt: Date.now() },
      ]),
    );
    vi.resetModules();
    const fresh = await import("./tasks");
    const item = fresh.taskItems.value.find((row) => row.id === "inflight-1");
    expect(item?.status).toBe("interrupted");
    expect(item?.message).toContain("中断");
    fresh.clearFinished();
    expect(localStorage.getItem("chaierww.tasks.inflight")).toBeNull();
  });

  it("跑太久没有结果也会被标成「已中断」", async () => {
    vi.useFakeTimers();
    try {
      const pending = runTask({
        kind: "backup",
        title: "创建备份",
        run: () => new Promise<never>(() => undefined),
      });
      pending.catch(() => undefined);
      await vi.advanceTimersByTimeAsync(8 * 60 * 1000 + 50);
      const item = taskItems.value.find((row) => row.kind === "backup");
      expect(item?.status).toBe("interrupted");
    } finally {
      vi.useRealTimers();
    }
  });
});
