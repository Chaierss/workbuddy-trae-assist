/**
 * 预加载脚本：暴露最小化、安全的桥接能力给渲染进程。
 *
 * 前端只靠 `window.chaierwwDesktop` 判断「我在桌面壳里」，据此决定
 * 要不要显示「更新」设置页、要不要隐藏接口文档与 Wiki 这类浏览器页面。
 * 这里只放必要的几样能力，不开 Node 集成。
 */
const { contextBridge, ipcRenderer } = require('electron');

/**
 * 版本号从启动参数读，主进程在 `additionalArguments` 里塞进来的。
 *
 * 不能用 `require('electron').app.getVersion()`：`app` 只存在于主进程，
 * preload 跑在渲染进程里拿到的 `app` 是 `undefined`，调用即抛错。
 * 而 preload 一旦抛错，`exposeInMainWorld` 就不会执行，前端会把自己当成
 * 浏览器（`isDesktop === false`），桌面能力全部失效。
 */
function readVersion() {
  const prefix = '--chaierww-version=';
  const hit = process.argv.find((arg) => arg.startsWith(prefix));
  return hit ? hit.slice(prefix.length) : 'unknown';
}

contextBridge.exposeInMainWorld('chaierwwDesktop', {
  /** 显式标记：渲染进程据此区分「桌面端」与「浏览器里打开」。 */
  isDesktop: true,
  version: readVersion(),
  platform: process.platform,

  /** 备份恢复后重启应用（只由主进程执行 relaunch，渲染层不直接碰 app）。 */
  relaunch: () => ipcRenderer.invoke('app:relaunch'),

  /** 自绘标题栏：把窗口按钮配色同步成当前主题（macOS 无此能力，调了也不报错）。 */
  chrome: {
    setTheme: (dark) => ipcRenderer.send('titlebar:set-theme', { dark: dark === true }),
    /**
     * 页面缩放倍数：顶栏按 1/倍数 反向缩放，放大页面时不让菜单条跟着变高。
     * 返回取消订阅函数，组件卸载时必须调用。
     */
    getZoom: () => ipcRenderer.invoke('app:get-zoom'),
    onZoom: (handler) => {
      const listener = (_event, factor) => handler(factor);
      ipcRenderer.on('app:zoom', listener);
      return () => ipcRenderer.removeListener('app:zoom', listener);
    },
  },

  /**
   * 顶栏菜单里的窗口级动作：缩放 / 全屏 / 开发者工具 / 日志目录 / 关于 / 退出。
   * 这些能力只在主进程有，渲染层通过这里转一次，不直接碰 BrowserWindow。
   */
  appMenu: {
    run: (action) => ipcRenderer.invoke('app:menu-action', action),
  },

  /** 更新相关：check 会连更新源，get 只读当前状态。 */
  update: {
    get: () => ipcRenderer.invoke('update:get'),
    check: () => ipcRenderer.invoke('update:check'),
    download: () => ipcRenderer.invoke('update:download'),
    install: () => ipcRenderer.invoke('update:install'),
    /** 跳过当前这个版本：自动检查不再提示它。传 null 可取消跳过。 */
    skip: (version) => ipcRenderer.invoke('update:skip', version),
    unskip: () => ipcRenderer.invoke('update:unskip'),
    /** 更新偏好（autoCheck：启动时是否自动检查；skippedVersion：跳过的版本）。 */
    getPrefs: () => ipcRenderer.invoke('update:get-prefs'),
    setPrefs: (patch) => ipcRenderer.invoke('update:set-prefs', patch),
    /**
     * 订阅主进程推来的状态。返回取消订阅函数——组件卸载时必须调用，
     * 否则窗口里来回切几次 tab 就会挂上一堆监听。
     */
    onState: (handler) => {
      const listener = (_event, state) => handler(state);
      ipcRenderer.on('update:state', listener);
      return () => ipcRenderer.removeListener('update:state', listener);
    },
    /**
     * 订阅「该弹更新弹窗」事件。与 onState 同构，返回取消订阅函数。
     * 主进程只在窗口可见时才推这个事件；窗口在托盘里只更新 tooltip。
     */
    onPrompt: (handler) => {
      const listener = (_event, payload) => handler(payload);
      ipcRenderer.on('update:prompt', listener);
      return () => ipcRenderer.removeListener('update:prompt', listener);
    },
  },

  /**
   * 全局切号快捷键：同步最近使用的 8 个号 id，并接收 Ctrl+Alt+1..8 的切换请求。
   * 只有 id 出去，凭据与路径一律不出渲染进程。
   */
  accounts: {
    sync: (ids) => ipcRenderer.send('accounts:sync', { ids }),
    onSwitch: (handler) => {
      const listener = (_event, id) => handler(id);
      ipcRenderer.on('accounts:switch', listener);
      return () => ipcRenderer.removeListener('accounts:switch', listener);
    },
  },

  /**
   * 凭据问题提醒：主进程按「每号每天最多一次」节流后弹系统通知。
   * onFocus 是「用户点了那条通知」，用来把页面带到号池。
   */
  health: {
    notify: (payload) => ipcRenderer.send('health:notify', payload),
    onFocus: (handler) => {
      const listener = () => handler();
      ipcRenderer.on('health:focus', listener);
      return () => ipcRenderer.removeListener('health:focus', listener);
    },
  },

  /**
   * 应用内小窗：把外部页面放进我们自己的窗口，用户不离开应用就能登录/看活动。
   * options: { title, size: 'login' | 'page' }；只接受白名单域名与本机回调，
   * 主进程会再校验一次，不在名单内直接拒绝。
   */
  webLogin: {
    open: (url, options) => ipcRenderer.invoke('web-login:open', url, options || {}),
    close: () => ipcRenderer.invoke('web-login:close'),
    /** 打开内置 WorkBuddy 网页版，登录态独立保存，可手动做活动。 */
    openApp: () => ipcRenderer.invoke('web-login:open-app'),
  },
});
