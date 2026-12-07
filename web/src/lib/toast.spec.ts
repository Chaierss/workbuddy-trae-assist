// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { dismissToast, pushToast, toastError, toastSuccess, toasts } from "./toast";

/**
 * 全局轻提示的队列规则：成功 4 秒自动消失、错误留在原地等用户关、
 * 最多同时 3 条。号池与活动页现在都走这一份实现。
 */

beforeEach(() => {
  toasts.value = [];
  vi.useFakeTimers();
});

afterEach(() => {
  vi.runOnlyPendingTimers();
  vi.useRealTimers();
  toasts.value = [];
});

describe("全局轻提示", () => {
  it("成功提示 4 秒后自动消失", () => {
    toastSuccess("已保存");
    expect(toasts.value).toHaveLength(1);
    vi.advanceTimersByTime(3_999);
    expect(toasts.value).toHaveLength(1);
    vi.advanceTimersByTime(1);
    expect(toasts.value).toHaveLength(0);
  });

  it("错误提示不自动消失，等用户关闭", () => {
    const id = toastError("保存失败");
    vi.advanceTimersByTime(60_000);
    expect(toasts.value).toHaveLength(1);
    expect(toasts.value[0]).toMatchObject({ id, tone: "error", timeout: 0 });

    dismissToast(id);
    expect(toasts.value).toHaveLength(0);
  });

  it("最多同时保留 3 条", () => {
    for (let i = 0; i < 4; i += 1) pushToast(`第 ${i} 条`, { timeout: 0 });
    expect(toasts.value.map((item) => item.message)).toEqual(["第 1 条", "第 2 条", "第 3 条"]);
  });

  it("关闭一条不会影响其它条", () => {
    const first = toastSuccess("第一条");
    pushToast("第二条", { timeout: 0 });
    dismissToast(first);
    expect(toasts.value.map((item) => item.message)).toEqual(["第二条"]);
  });
});
