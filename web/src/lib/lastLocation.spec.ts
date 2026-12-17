import { describe, expect, it } from "vitest";
import {
  isMainPath,
  lastMainLocation,
  rememberMainLocation,
  rememberScroll,
  resolveMainReturn,
  returnTarget,
  scrollTopFor,
} from "./lastLocation";
import { modulePathOf } from "./routePath";

describe("modulePathOf", () => {
  it("剥掉作用域前缀与 query，同一页面只认一个名字", () => {
    expect(modulePathOf("/s/workbuddy-cn/accounts")).toBe("/accounts");
    expect(modulePathOf("/s/trae-cn/usage?range=7")).toBe("/usage");
    expect(modulePathOf("/health#events")).toBe("/health");
  });

  it("只有作用域、没有页面时当根路径", () => {
    expect(modulePathOf("/s/workbuddy-cn")).toBe("/");
  });
});

describe("isMainPath", () => {
  it("把普通页面当作主站", () => {
    expect(isMainPath("/accounts")).toBe(true);
    expect(isMainPath("/s/workbuddy-cn/accounts")).toBe(true);
    expect(isMainPath("/health?group=credential")).toBe(true);
  });

  it("设置与网关属于专注模块，不算主站", () => {
    expect(isMainPath("/settings")).toBe(false);
    expect(isMainPath("/settings?tab=api")).toBe(false);
    expect(isMainPath("/gateway/keys")).toBe(false);
  });

  it("带作用域前缀的专注页同样不算主站", () => {
    expect(isMainPath("/s/workbuddy-cn/gateway")).toBe(false);
    expect(isMainPath("/s/trae-cn/settings?tab=data")).toBe(false);
  });

  it("外部地址不参与应用内返回", () => {
    expect(isMainPath("https://example.com/accounts")).toBe(false);
  });
});

describe("滚动位置记忆", () => {
  it("按地址记住取整后的滚动值", () => {
    rememberScroll("/usage?range=7", 321.4);
    expect(scrollTopFor("/usage?range=7")).toBe(321);
  });

  it("不记录设置页的滚动", () => {
    rememberScroll("/settings?tab=appearance", 500);
    expect(scrollTopFor("/settings?tab=appearance")).toBe(0);
  });

  it("只把主站地址记成最后停留位置", () => {
    rememberMainLocation("/activity");
    expect(lastMainLocation()).toBe("/activity");
    rememberMainLocation("/settings?tab=rules");
    expect(lastMainLocation()).toBe("/activity");
  });
});

describe("returnTarget", () => {
  it("记住的主站地址照用（含作用域与 query）", () => {
    expect(returnTarget("/s/workbuddy-cn/usage?range=7")).toBe("/s/workbuddy-cn/usage?range=7");
  });

  it("旧版本存下的专注页地址失效，退回号池", () => {
    expect(returnTarget("/gateway?tab=keys")).toBe("/accounts");
    expect(returnTarget("/s/workbuddy-cn/gateway")).toBe("/accounts");
    expect(returnTarget("")).toBe("/accounts");
  });
});

describe("resolveMainReturn", () => {
  it("上一页是应用内主站时直接后退", () => {
    expect(resolveMainReturn("/s/workbuddy-cn/usage", "/accounts")).toEqual({ type: "back" });
  });

  it("上一页是设置或外部地址时回到记住的位置", () => {
    expect(resolveMainReturn("/settings?tab=api", "/activity")).toEqual({
      type: "push",
      to: "/activity",
    });
    expect(resolveMainReturn("https://example.com", "/usage")).toEqual({
      type: "push",
      to: "/usage",
    });
  });

  it("上一页是作用域专注页时也不后退，改回记住的主站", () => {
    expect(resolveMainReturn("/s/workbuddy-cn/gateway", "/health")).toEqual({
      type: "push",
      to: "/health",
    });
  });

  it("没有记住任何主站时兜底到号池", () => {
    expect(resolveMainReturn(null, "")).toEqual({ type: "push", to: "/accounts" });
  });
});
