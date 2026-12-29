/**
 * 桌面壳（Electron）桥接层。
 *
 * 同一个前端产物既跑在浏览器里（`python -m chaierww.main` 直接打开），
 * 也跑在桌面端（Electron 内嵌）。两者能力不同：
 *
 * - 桌面端能检查更新（需要主进程）
 * - 浏览器端能开接口文档 / Wiki（桌面壳里那两个页面是 iframe 套文档，
 *   体验比浏览器差，所以在桌面端隐藏）
 *
 * 判断依据只有一条：preload 有没有注入 `window.chaierwwDesktop`。
 * 不靠 UA、不靠 URL 参数——那两种都能被误判。
 */

export type DesktopUpdateStatus =
  | "idle"
  | "disabled"
  | "checking"
  | "up-to-date"
  | "available"
  | "downloading"
  | "downloaded"
  | "error";

/** 主进程把原始错误归类后的原因，渲染层据此挑文案；原始 message 只放「详情」。 */
export type DesktopUpdateErrorKind =
  | ""
  | "network"
  | "noRelease"
  | "download"
  | "checksum"
  | "disk"
  | "unknown";

export interface DesktopUpdateState {
  status: DesktopUpdateStatus;
  currentVersion: string;
  /** 有新版本时才有值。 */
  version: string | null;
  releaseNotes: string;
  /** 0–100，仅在 downloading / downloaded 有意义。 */
  percent: number;
  /** 已下载字节数，downloading 期间有值。 */
  transferred: number;
  /** 总字节数，downloading 期间有值（0 = 未知）。 */
  total: number;
  /** 瞬时速率（字节/秒），downloading 期间有值。 */
  bytesPerSecond: number;
  /** 归类后的错误原因。 */
  errorKind: DesktopUpdateErrorKind;
  /** status 为 error 时的原始原因（英文，可能含 URL）。 */
  message: string;
  checkedAt: string | null;
}

/** 更新偏好，存在主进程的 userData/update-prefs.json。 */
export interface DesktopUpdatePrefs {
  /** 启动后是否自动检查并静默下载；关掉后只有手动点「检查更新」才查。 */
  autoCheck: boolean;
  /** 用户主动跳过的版本号；null = 没跳过。 */
  skippedVersion: string | null;
}

export interface DesktopBridge {
  isDesktop: true;
  version: string;
  platform: string;
  /** 备份恢复后由主进程重启应用；浏览器端没有此能力。 */
  relaunch?: () => Promise<boolean>;
  /** 自绘标题栏：把原生窗口按钮配色同步成浅色 / 深色。 */
  chrome?: {
    setTheme: (dark: boolean) => void;
    /** 页面缩放倍数（1 = 100%）；浏览器端没有。 */
    getZoom?: () => Promise<number>;
    /** 订阅缩放变化，返回取消订阅函数；浏览器端没有。 */
    onZoom?: (handler: (factor: number) => void) => () => void;
  };
  /** 顶栏菜单的窗口级动作：缩放、全屏、开发者工具、日志目录、关于、退出。 */
  appMenu?: {
    run: (action: string) => Promise<boolean>;
  };
  update: {
    get: () => Promise<DesktopUpdateState>;
    check: () => Promise<DesktopUpdateState>;
    download: () => Promise<DesktopUpdateState>;
    install: () => Promise<boolean>;
    /** 跳过某个版本；传 null 可取消跳过。 */
    skip: (version: string | null) => Promise<DesktopUpdatePrefs>;
    unskip: () => Promise<DesktopUpdatePrefs>;
    getPrefs: () => Promise<DesktopUpdatePrefs>;
    setPrefs: (patch: Partial<DesktopUpdatePrefs>) => Promise<DesktopUpdatePrefs>;
    /** 返回取消订阅函数，组件卸载时必须调用。 */
    onState: (handler: (state: DesktopUpdateState) => void) => () => void;
    /** 订阅「该弹更新弹窗」事件，返回取消订阅函数。 */
    onPrompt: (handler: (payload: { kind: string }) => void) => () => void;
  };
  /** 应用内小窗：把官方页（扫码登录 / 活动 / 官网）放进自己的窗口，浏览器端为 null。 */
  webLogin: {
    open: (
      url: string,
      options?: { title?: string; size?: "login" | "page" },
    ) => Promise<{ ok: boolean; error?: string }>;
    close: () => Promise<boolean>;
    /** 打开内置 WorkBuddy 网页版，登录态独立保存，可手动做活动。 */
    openApp: () => Promise<{ ok: boolean; error?: string }>;
  };
  /**
   * 全局切号快捷键：同步最近使用的 8 个号 id，并接收 Ctrl+Alt+1..8 的切换请求。
   * 只传账号 id，凭据、路径不出渲染进程。
   */
  accounts?: {
    sync: (ids: string[]) => void;
    /** 返回取消订阅函数，组件卸载时必须调用。 */
    onSwitch: (handler: (id: string) => void) => () => void;
  };
  /**
   * 凭据问题系统通知：主进程按「每号每天一次」节流。
   * onFocus 是「用户点了那条通知」，返回取消订阅函数。
   */
  health?: {
    notify: (payload: { items: { id: string; name: string }[] }) => void;
    onFocus?: (handler: () => void) => () => void;
  };
}

declare global {
  interface Window {
    chaierwwDesktop?: DesktopBridge;
  }
}

/** 桌面壳桥接对象；浏览器里为 null。 */
export const desktop: DesktopBridge | null =
  typeof window === "undefined" ? null : (window.chaierwwDesktop ?? null);

/** 当前是否运行在桌面端。整个前端只有这一个判断入口。 */
export const isDesktop: boolean = desktop !== null;

/**
 * 是否由前端接管窗口顶栏。Electron 只允许 Windows / macOS 隐藏系统标题栏；
 * Linux 保留原生窗口框，前端再画一条会重影，所以这里必须是白名单。
 */
export const customTitlebar: boolean =
  desktop !== null && (desktop.platform === "win32" || desktop.platform === "darwin");

export type InAppWindowSize = "login" | "page";

/**
 * 在应用内小窗打开一个外部页面（扫码登录 / 活动页 / 官网）。
 *
 * 桌面端优先用自己的窗口，用户不跳出应用；地址不在主进程白名单里，或者
 * 直接跑在浏览器里时，回退到新标签页。返回 false 说明被浏览器拦截，调用方
 * 可以提示用户手动打开。
 */
export async function openInAppWindow(
  url: string,
  titleOrOptions: string | { title?: string; size?: InAppWindowSize } = {},
): Promise<boolean> {
  if (!url) return false;
  const options = typeof titleOrOptions === "string" ? { title: titleOrOptions } : titleOrOptions;
  // `workbuddy://` 这类深链只能交给系统拉起客户端，塞进小窗只会是一张白页。
  if (desktop?.webLogin && /^https?:\/\//i.test(url)) {
    try {
      const res = await desktop.webLogin.open(url, options);
      if (res.ok) return true;
    } catch {
      // 主进程拒绝或窗口没开起来：落到下面的浏览器兜底。
    }
  }
  // 不用 noopener 才能拿到返回值：null 代表被浏览器拦截。
  const win = window.open(url, "_blank");
  if (!win) return false;
  win.opener = null;
  return true;
}
