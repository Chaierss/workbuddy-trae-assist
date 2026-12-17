import { nextTick, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { useRoute } from "vue-router";
import {
  flushNavMemory,
  isMainPath,
  rememberMainLocation,
  rememberScroll,
  scrollTopFor,
} from "./lastLocation";

/**
 * 主站滚动位置的记忆与还原。
 *
 * 主站各页共用 `AppShell` 的 `<main>`，浏览器自带的 `history.scrollRestoration`
 * 只管 window，管不到这个容器，所以位置由这里自己记、自己还原。
 *
 * 四件容易翻车的事都在这里收口：
 *   1. 新页面挂载会把 scrollTop 归零，那个 scroll 事件必须提前静音，否则刚存的位置被覆盖成 0；
 *   2. 页面数据是异步来的，高度不够时不能硬写 scrollTop，等内容长起来再定位；
 *   3. 用户一动滚轮 / 触摸 / 键盘 / 指针，立刻停止还原，不跟手感抢滚动条；
 *   4. 首屏（刷新后）此时还没有 DOM，位置要等挂载完再落地。
 */
export function useMainScrollMemory() {
  const route = useRoute();
  const mainRef = ref<HTMLElement | null>(null);
  /** 内容外框：数据回来时长高的是它，用它判断「位置现在能不能落地」。 */
  const contentRef = ref<HTMLElement | null>(null);

  /** 还原期间页面自己把 scrollTop 归零，这时的 scroll 事件不能记进「用户位置」。 */
  let suppress = false;
  /** 每轮还原一个序号：路由一变就把上一轮作废，避免旧循环把新页面滚到一半。 */
  let seq = 0;
  let mounted = false;
  let pending: { fullPath: string; token: number } | null = null;
  let observer: ResizeObserver | null = null;
  let timer: number | null = null;

  function stopRestore(): void {
    seq += 1;
    suppress = false;
    pending = null;
    observer?.disconnect();
    observer = null;
    if (timer !== null) {
      window.clearTimeout(timer);
      timer = null;
    }
  }

  function finish(token: number): void {
    if (token !== seq) return;
    observer?.disconnect();
    observer = null;
    if (timer !== null) {
      window.clearTimeout(timer);
      timer = null;
    }
    suppress = false;
  }

  function restore(fullPath: string, token: number): void {
    const target = scrollTopFor(fullPath);
    const apply = (force = false): void => {
      if (token !== seq) return;
      const node = mainRef.value;
      if (!node) return;
      const limit = Math.max(0, node.scrollHeight - node.clientHeight);
      // 内容还没撑到目标位置：先不动，等 ResizeObserver 把数据等回来。
      if (!force && target > 0 && limit < target) return;
      node.scrollTop = Math.min(target, limit);
    };
    apply();
    if (target <= 0 || typeof ResizeObserver === "undefined") {
      finish(token);
      return;
    }
    const observed = contentRef.value;
    if (observed) {
      observer?.disconnect();
      observer = new ResizeObserver(() => apply());
      observer.observe(observed);
    }
    // 兜底：内容迟迟没来，也把位置贴到当前能到的最大处，别让用户对着顶部发呆。
    timer = window.setTimeout(() => {
      timer = null;
      apply(true);
      finish(token);
    }, 3000);
  }

  function onScroll(): void {
    const el = mainRef.value;
    if (suppress || !el || !isMainPath(route.fullPath)) return;
    rememberScroll(route.fullPath, el.scrollTop);
  }

  /** 切到后台 / 页面要卸载时立刻落盘，别把最后一段滚动画丢在 200ms 的去抖窗口里。 */
  function flush(): void {
    flushNavMemory();
  }

  function onHidden(): void {
    if (document.visibilityState === "hidden") flush();
  }

  onMounted(() => {
    mounted = true;
    window.addEventListener("pagehide", flush);
    document.addEventListener("visibilitychange", onHidden);
    if (pending) {
      const { fullPath, token } = pending;
      pending = null;
      if (token === seq) restore(fullPath, token);
    }
  });

  onBeforeUnmount(() => {
    window.removeEventListener("pagehide", flush);
    document.removeEventListener("visibilitychange", onHidden);
    stopRestore();
  });

  watch(
    () => route.fullPath,
    async (to, from) => {
      // 离开主站前先记下当前位置；此时 DOM 还没切换，读到的是旧页面的滚动值。
      const previous = mainRef.value;
      if (from && previous && isMainPath(from)) rememberScroll(from, previous.scrollTop);
      stopRestore();
      if (!isMainPath(to)) return;
      rememberMainLocation(to);
      const token = seq;
      // 必须在 nextTick 之前静音：新页面挂载时会把 scrollTop 归零，
      // 那个事件的路径已经是新地址，晚一步就会把记住的位置覆盖成 0。
      suppress = true;
      await nextTick();
      if (token !== seq) return;
      if (!mounted) {
        // 首屏（含刷新）：这时拿不到 DOM，等挂载完再定位。
        pending = { fullPath: to, token };
        return;
      }
      restore(to, token);
    },
    { immediate: true },
  );

  return { mainRef, contentRef, onScroll, cancelRestore: stopRestore };
}
