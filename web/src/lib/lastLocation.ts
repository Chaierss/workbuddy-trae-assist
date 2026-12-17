import type { Router } from "vue-router";
import { modulePathOf } from "./routePath";

/**
 * 「返回主站」与滚动位置的记忆。
 *
 * 主站页面共用 `AppShell` 里的 `<main>` 滚动容器，浏览器自带的
 * `history.scrollRestoration` 只管 window，管不到它；而 `返回主站` 以前写死
 * `push('/overview')`，会被重定向到号池顶部 —— 用户离开前的页面和位置全丢了。
 *
 * 这里按 `fullPath` 记两件事：
 *   1. 每个主站页面滚到哪；
 *   2. 最后一次停留的主站地址。
 * 从设置 / 网关返回时优先后退（不往历史里堆新记录），退不回去就回到记住的地址。
 *
 * 「记」在文件前半段，「还原」在 `useMainScrollMemory` 里。
 */
const STORAGE_KEY = "chaierww.nav.memory.v1";
const MAX_ENTRIES = 40;

/** 专注模式模块：它们不是「主站」，不该被记住或恢复（含 `/s/<scope>` 别名）。 */
const FOCUS_PREFIXES = ["/settings", "/gateway"];

interface NavMemory {
  lastMain: string;
  positions: Record<string, number>;
}

function storage(): Storage | null {
  try {
    return typeof sessionStorage === "undefined" ? null : sessionStorage;
  } catch {
    // 隐私模式下访问 sessionStorage 可能直接抛错。
    return null;
  }
}

function emptyMemory(): NavMemory {
  return { lastMain: "", positions: {} };
}

/** `/settings`、`/gateway` 及其子路径都不算主站。 */
export function isMainPath(location: string): boolean {
  if (!location.startsWith("/")) return false;
  const path = modulePathOf(location);
  return !FOCUS_PREFIXES.some((prefix) => path === prefix || path.startsWith(`${prefix}/`));
}

/**
 * 可以落地的返回目标：记住的地址不合法时退回号池。
 * 旧版本曾把作用域专注页写进 `lastMain`，直接用它会把用户送回设置 / 网关。
 */
export function returnTarget(lastMain: string): string {
  return lastMain && isMainPath(lastMain) ? lastMain : "/accounts";
}

function load(): NavMemory {
  const raw = storage()?.getItem(STORAGE_KEY);
  if (!raw) return emptyMemory();
  try {
    const parsed = JSON.parse(raw) as Partial<NavMemory>;
    const lastMain = typeof parsed.lastMain === "string" ? parsed.lastMain : "";
    return {
      lastMain: isMainPath(lastMain) ? lastMain : "",
      positions:
        parsed.positions && typeof parsed.positions === "object" ? parsed.positions : {},
    };
  } catch {
    return emptyMemory();
  }
}

const memory = load();
let persistTimer: number | null = null;

function write(): void {
  if (typeof window === "undefined") return;
  try {
    storage()?.setItem(STORAGE_KEY, JSON.stringify(memory));
  } catch {
    // 存不下就只保留在内存里：滚动位置丢了不影响功能。
  }
}

/**
 * 写入去抖 200ms：滚动事件很密，不能每帧都序列化一遍。
 * 代价是「滚完立刻刷新 / 关窗」时最后一段可能没落盘，所以卸载前要 `flushNavMemory()`。
 */
function persist(): void {
  if (persistTimer !== null || typeof window === "undefined") return;
  persistTimer = window.setTimeout(() => {
    persistTimer = null;
    write();
  }, 200);
}

/** 页面即将卸载（刷新 / 关标签 / 切后台）时立刻落盘。 */
export function flushNavMemory(): void {
  if (persistTimer === null) return;
  window.clearTimeout(persistTimer);
  persistTimer = null;
  write();
}

export function rememberMainLocation(fullPath: string): void {
  if (!isMainPath(fullPath) || memory.lastMain === fullPath) return;
  memory.lastMain = fullPath;
  persist();
}

export function rememberScroll(fullPath: string, top: number): void {
  if (!isMainPath(fullPath)) return;
  const rounded = Math.max(0, Math.round(top));
  if (memory.positions[fullPath] === rounded) return;
  memory.positions[fullPath] = rounded;
  const keys = Object.keys(memory.positions);
  if (keys.length > MAX_ENTRIES) {
    for (const key of keys.slice(0, keys.length - MAX_ENTRIES)) delete memory.positions[key];
  }
  persist();
}

export function scrollTopFor(fullPath: string): number {
  return memory.positions[fullPath] ?? 0;
}

export function lastMainLocation(): string {
  return memory.lastMain;
}

/** 返回目标的纯计算：能退就退，退不回去就回到记住的主站地址。 */
export function resolveMainReturn(
  back: unknown,
  lastMain: string,
): { type: "back" } | { type: "push"; to: string } {
  if (typeof back === "string" && isMainPath(back)) return { type: "back" };
  return { type: "push", to: returnTarget(lastMain) };
}

/**
 * 回主站：上一页就是应用内主站时直接后退，历史栈不会越来越长；
 * 从书签 / 外部链接直接进设置时没有可退的主站，就回到记住的位置。
 */
export function returnToMain(router: Router): void {
  const state = typeof window === "undefined" ? null : (window.history.state as { back?: unknown });
  const target = resolveMainReturn(state?.back, memory.lastMain);
  if (target.type === "back") {
    router.back();
    return;
  }
  void router.push(target.to);
}
