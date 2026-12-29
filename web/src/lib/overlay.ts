/**
 * 浮层（弹窗 / 抽屉）的统一行为。
 *
 * 一份实现替代十几个组件里的复制粘贴，四件事都在这里收口：
 *  - **Esc 关闭**：只关最上层那个。从抽屉里再弹确认框时，按 Esc 关的是确认框，
 *    底下抽屉不动 —— 靠一个打开顺序栈判断，不靠各组件自己加判断。
 *  - **背景滚动锁**：多个浮层叠开时按计数恢复，不会出现「先关的那个把锁解开、
 *    底下还有一层在开着却能滚」。
 *  - **焦点返回**：关闭后回到打开前的元素，键盘用户不会被甩回页面顶部。
 *  - **Tab 圈禁**：焦点在浮层内循环（传 `panel` 才启用）。
 *
 * 组件只需在 setup 里调一次，写一行 `role="dialog"` / `aria-modal` 的事仍留给模板。
 */
import { onBeforeUnmount, watch, type Ref } from "vue";

interface OverlayEntry {
  id: number;
  isOpen: () => boolean;
  close: () => void;
  panel?: Ref<HTMLElement | null>;
  trapFocus: boolean;
}

const openStack: OverlayEntry[] = [];
let seq = 0;
let scrollLocks = 0;
let savedOverflow = "";
let listening = false;

const FOCUSABLE =
  'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

/** 打开顺序里的最上层；关掉的那层可能还没来得及出栈，所以按 isOpen 过滤。 */
function topEntry(): OverlayEntry | undefined {
  for (let i = openStack.length - 1; i >= 0; i -= 1) {
    if (openStack[i].isOpen()) return openStack[i];
  }
  return undefined;
}

function onKeydown(event: KeyboardEvent): void {
  const top = topEntry();
  if (!top) return;

  if (event.key === "Escape") {
    event.stopPropagation();
    top.close();
    return;
  }
  if (event.key !== "Tab" || !top.trapFocus || !top.panel?.value) return;

  const nodes = Array.from(top.panel.value.querySelectorAll<HTMLElement>(FOCUSABLE));
  if (!nodes.length) {
    event.preventDefault();
    top.panel.value.focus();
    return;
  }
  const first = nodes[0];
  const last = nodes[nodes.length - 1];
  const active = document.activeElement as HTMLElement | null;
  const inside = top.panel.value.contains(active);
  if (event.shiftKey && (active === first || active === top.panel.value || !inside)) {
    event.preventDefault();
    last.focus();
  } else if (!event.shiftKey && (active === last || !inside)) {
    event.preventDefault();
    first.focus();
  }
}

function ensureListener(): void {
  if (listening) return;
  listening = true;
  window.addEventListener("keydown", onKeydown);
}

function lockScroll(): void {
  if (scrollLocks === 0) {
    savedOverflow = document.body.style.overflow;
    document.body.style.overflow = "hidden";
  }
  scrollLocks += 1;
}

function unlockScroll(): void {
  scrollLocks = Math.max(0, scrollLocks - 1);
  if (scrollLocks === 0) document.body.style.overflow = savedOverflow;
}

export interface OverlayDismissOptions {
  /** 当前是否打开；传 getter 而不是布尔值，组件不用自己 watch。 */
  isOpen: () => boolean;
  /** Esc / 点遮罩时要执行的动作（通常是 emit('close') 或写 store）。 */
  onClose: () => void;
  /** 面板元素；传了才做 Tab 圈禁。 */
  panel?: Ref<HTMLElement | null>;
  /** 默认开；浮层里有自己的 Esc 语义时可关掉。 */
  trapFocus?: boolean;
}

export function useOverlayDismiss(options: OverlayDismissOptions): void {
  const entry: OverlayEntry = {
    id: (seq += 1),
    isOpen: options.isOpen,
    close: options.onClose,
    panel: options.panel,
    trapFocus: options.trapFocus ?? true,
  };
  let restoreFocus: HTMLElement | null = null;
  let registered = false;

  function register(): void {
    if (registered) return;
    registered = true;
    restoreFocus = document.activeElement as HTMLElement | null;
    openStack.push(entry);
    ensureListener();
    lockScroll();
  }

  function unregister(): void {
    if (!registered) return;
    registered = false;
    const index = openStack.indexOf(entry);
    if (index >= 0) openStack.splice(index, 1);
    unlockScroll();
    // 关掉的那块可能已经被 v-if 摘下，只有还挂在文档里才把焦点送回去。
    if (restoreFocus?.isConnected) restoreFocus.focus();
    restoreFocus = null;
  }

  watch(options.isOpen, (open) => (open ? register() : unregister()), { immediate: true });
  onBeforeUnmount(unregister);
}
