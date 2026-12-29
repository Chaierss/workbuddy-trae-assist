/**
 * chaierww 桌面端主进程。
 *
 * 职责：
 *  1. 启动/关闭内嵌的 FastAPI 后端（PyInstaller 打包的独立可执行文件）
 *  2. 用自定义协议 `app://chaierww` 加载打进 asar 的前端，只把 `/api/*` 反代给后端
 *  3. 单实例锁、退出时回收后端进程；关窗即退出（没有托盘常驻）
 *  4. 通过 electron-updater 检测更新，并把更新状态同步给渲染进程
 *
 * 平台差异集中在这里处理：
 *  - 后端可执行文件名（Windows 带 .exe）
 *  - macOS Dock 点击唤起
 */
const { app, BrowserWindow, Menu, shell, dialog, globalShortcut, ipcMain, Notification, protocol, screen, session } = require('electron');
const { autoUpdater } = require('electron-updater');
const { spawn, spawnSync } = require('child_process');
const crypto = require('crypto');
const path = require('path');
const fs = require('fs');
const os = require('os');
const net = require('net');

// 注意：Electron 也导出一个 `net`（走 Chromium 网络栈，反代要用它），
// 和 Node 的 `net`（探活端口）同名；这里单独起别名，避免用错。
const electronNet = require('electron').net;

const BACKEND_HOST = '127.0.0.1';
const BACKEND_PORT = 57910;
//: 桌面界面自己的协议。前端产物打进 app.asar，只有本窗口能渲染它 ——
//: 安装目录里没有可被浏览器直接打开的 `webui` 目录，后端也不再托管 SPA。
const APP_SCHEME = 'app';
const APP_HOST = 'chaierww';
const APP_URL = `${APP_SCHEME}://${APP_HOST}/index.html`;
//: 需要转给后端处理的路径前缀；其余一律按静态文件读。
const API_PREFIX = '/api/';
//: 桌面端一次性密钥 Header：后端见到同名环境变量后，只放行带这个头的请求。
const DESKTOP_HEADER = 'X-Chaierww-Desktop';
/** 帮助 → 关于 里「打开个人主站」的目标；换域名只改这里。 */
const PERSONAL_SITE = 'https://www.chaierss.fun/';

const IS_WIN = process.platform === 'win32';
const IS_MAC = process.platform === 'darwin';

// 自定义协议必须在 app ready 之前登记权限。standard + secure 让它拥有正常的
// origin（相对路径、fetch、ES module、localStorage 才按网页的规则工作）；
// stream 让大一点的前端 chunk 不被整体读进内存。
protocol.registerSchemesAsPrivileged([
  {
    scheme: APP_SCHEME,
    privileges: {
      standard: true,
      secure: true,
      supportFetchAPI: true,
      stream: true,
      corsEnabled: true,
    },
  },
]);

// ---------------------------------------------------------------------------
// 自绘标题栏
// ---------------------------------------------------------------------------
// 系统标题栏在 Windows 上是一条独立的白条，会把窗口切成「系统外壳 + 应用」
// 两截。这里改成 hidden：窗口按钮仍由系统绘制（位置、DPI、贴边吸附、最大化的
// Snap Layouts 全部保持原生），但标题栏底色与按钮颜色由我们给，前端在同样
// 32px 高的位置画一条单行功能顶栏（左侧折叠 / 搜索 / 菜单），两者拼成一条完整的顶栏。
//
// 配色必须和应用语义色一致：浅色 = canvas #F3F1EA / 墨字 #20231E，
// 深色 = canvas #141511 / 纸字 #E9EBE3（见 web/src/style.css）。
// 顶栏和侧栏、内容共用画布底色，覆盖层也必须跟着用 canvas，否则右上角窗口按钮
// 会残留一块 surface 色的方块。
// 主题切换时由渲染进程经 titlebar:set-theme 通知主进程重设。
const TITLEBAR_HEIGHT = 32;
const TITLEBAR_COLORS = {
  light: { color: '#F3F1EA', symbolColor: '#20231E' },
  dark: { color: '#141511', symbolColor: '#E9EBE3' },
};

// GPU 兼容性说明：部分老显卡驱动（如 AMD Radeon 停更驱动）会让 Electron 的
// 独立 GPU 进程在极早期访问冲突崩溃（exit_code=-1073741819），最终 "GPU process
// isn't usable" 拖垮整个应用。解法是启动参数 --no-sandbox --in-process-gpu，让
// GPU 逻辑跑在主进程内、不走独立 GPU 进程（见 package.json 的 start 脚本）。
// 这里再追加一次命令行开关作为双保险，并关闭硬件加速。
app.commandLine.appendSwitch('no-sandbox');
app.commandLine.appendSwitch('in-process-gpu');
app.disableHardwareAcceleration();

// Windows 上不设 AppUserModelID 的话，任务栏会把窗口认成另一个程序，
// 通知也挂不到应用上。
if (IS_WIN) app.setAppUserModelId('com.chaierss.chaierww');

// ---------------------------------------------------------------------------
// 崩溃落盘
// ---------------------------------------------------------------------------
// 桌面端的三类崩溃（主进程异常、渲染进程消失、子进程消失）都追加到
// userData/desktop.log；不再只依赖弹窗——弹窗关掉就没有现场了。

function logDesktopCrash(kind, detail) {
  try {
    const dir = app.getPath('userData');
    const file = path.join(dir, 'desktop.log');
    const text = `\n[${new Date().toISOString()}] ${kind}\n${detail}\n`;
    fs.appendFileSync(file, text, 'utf8');
    return file;
  } catch (_) {
    return null;
  }
}

function describeError(error) {
  if (!error) return 'unknown';
  if (error instanceof Error) return `${error.message}\n${error.stack || ''}`;
  try {
    return JSON.stringify(error);
  } catch (_) {
    return String(error);
  }
}

process.on('uncaughtException', (error) => {
  logDesktopCrash('uncaughtException', describeError(error));
  // 主进程异常后继续跑并不可靠；记录后退出，让用户重启（历史崩溃现场已落盘）。
  app.exit(1);
});
process.on('unhandledRejection', (reason) => {
  logDesktopCrash('unhandledRejection', describeError(reason));
});
app.on('render-process-gone', (_event, _contents, details) => {
  logDesktopCrash('render-process-gone', JSON.stringify(details));
});
app.on('child-process-gone', (_event, details) => {
  logDesktopCrash('child-process-gone', JSON.stringify(details));
});

// 后端是否由本进程拉起（用于退出时决定要不要一并回收）。
let backendProcess = null;
/** 每次启动生成的桌面访问密钥：后端只认带它的请求，浏览器打不开这个界面。 */
let desktopToken = '';
/** 自动重启预算：10 分钟内最多 3 次，避免后端持续崩溃时无限拉起。 */
const RESTART_WINDOW_MS = 10 * 60 * 1000;
const RESTART_LIMIT = 3;
let restartAt = [];
let mainWindow = null;
let webLoginWindow = null;
/** 全局切号快捷键的账号顺序：最近使用的 8 个号 id，由渲染层同步。 */
let switchAccounts = [];
/**
 * 已注册成功的全局快捷键：accountId -> accelerator。
 * 只记录真正注册成功的键位 —— 被系统占用或 Wayland 不允许时当作没有，
 * 避免给出一个按了没反应的键位。
 */
const switchShortcuts = new Map();
/** 凭据提醒节流：每号每天最多一次系统通知（id -> YYYY-MM-DD）。 */
const healthNotified = new Map();
/** 最近一次凭据通知：留引用，否则对象被回收后 click 回调失效。 */
let healthNotification = null;
let quitting = false;

// ---------------------------------------------------------------------------
// 单实例锁
// ---------------------------------------------------------------------------
const gotLock = app.requestSingleInstanceLock();
if (!gotLock) {
  app.quit();
} else {
  app.on('second-instance', () => {
    if (mainWindow) {
      if (mainWindow.isMinimized()) mainWindow.restore();
      mainWindow.show();
      mainWindow.focus();
    }
  });
}

// ---------------------------------------------------------------------------
// 后端定位与启动
// ---------------------------------------------------------------------------
function backendExecutable() {
  if (app.isPackaged) {
    // 打包后：extraResources 把 backend 放进 resources/backend
    const name = IS_WIN ? 'chaierww-backend.exe' : 'chaierww-backend';
    const candidate = path.join(process.resourcesPath, 'backend', name);
    return fs.existsSync(candidate) ? candidate : null;
  }
  // 开发模式：直接跑源码入口（用系统 python + 项目 venv）
  return null;
}

/**
 * 前端产物目录。
 *
 * 打包后是 asar 里的 `webui/`：安装目录里没有独立的前端目录，也没有任何
 * HTTP 服务把界面交给浏览器 —— 只有本窗口的 `app://` 协议能读到它。
 * 开发模式指向仓库的 `web/dist`。
 */
function frontendDir() {
  if (app.isPackaged) {
    const packaged = path.join(__dirname, 'webui');
    // 从 node_modules 里的 electron 二进制直接跑源码时 isPackaged 也可能为
    // true，但那时候 asar 里没有 webui；回落到仓库产物，避免只剩一个空窗口。
    if (fs.existsSync(path.join(packaged, 'index.html'))) return packaged;
  }
  return path.join(__dirname, '..', 'web', 'dist');
}

/**
 * 文档目录（应用内「设置 → Wiki」读它）。
 *
 * 后端 `api/docs.py` 默认按 `__file__` 往上找仓库根，但 PyInstaller onefile 把源码解到
 * 临时目录，安装版那个路径下什么都没有 —— Wiki 会永远是空的。所以打包后显式指到
 * extraResources 打进来的 `resources/docs`；开发模式返回 null，让它继续走仓库目录。
 */
function docsDir() {
  if (!app.isPackaged) return null;
  const candidate = path.join(process.resourcesPath, 'docs');
  return fs.existsSync(candidate) ? candidate : null;
}

function isPortOpen(port) {
  return new Promise((resolve) => {
    const socket = net.connect(port, BACKEND_HOST);
    socket.once('connect', () => { socket.destroy(); resolve(true); });
    socket.once('error', () => resolve(false));
  });
}

/**
 * 开发模式用哪个 python。
 *
 * 直接跑源码时，系统 PATH 里的 python 往往没装本项目依赖（`python -m chaierww.main`
 * 会 ModuleNotFoundError 直接退出，表现为「应用起不来/一闪就没」）。所以优先用仓库
 * 自己的 venv；环境变量 CHAIERWW_PYTHON 显式指定时以它为准。
 */
function devPython() {
  const fromEnv = process.env.CHAIERWW_PYTHON;
  if (fromEnv) return fromEnv;
  const candidates = IS_WIN
    ? [path.join(__dirname, '..', '.venv', 'Scripts', 'python.exe')]
    : [
        path.join(__dirname, '..', '.venv', 'bin', 'python3'),
        path.join(__dirname, '..', '.venv', 'bin', 'python'),
      ];
  for (const candidate of candidates) {
    if (fs.existsSync(candidate)) return candidate;
  }
  return 'python';
}

/**
 * 桌面端独占密钥。
 *
 * 后端只接受带 `X-Chaierww-Desktop` 的请求，本机浏览器直接打开 57910
 * 一律 403。开发模式同样开启：看网页版请单独 `python -m chaierww.main`
 * 起一个没有桌面密钥的后端，或用 `npm run dev` 的 Vite（57911）。
 */
function desktopAccessToken() {
  if (!desktopToken) desktopToken = crypto.randomBytes(32).toString('hex');
  return desktopToken;
}

const MIME_TYPES = {
  '.html': 'text/html; charset=utf-8',
  '.js': 'text/javascript; charset=utf-8',
  '.mjs': 'text/javascript; charset=utf-8',
  '.css': 'text/css; charset=utf-8',
  '.json': 'application/json; charset=utf-8',
  '.webmanifest': 'application/manifest+json; charset=utf-8',
  '.svg': 'image/svg+xml',
  '.png': 'image/png',
  '.jpg': 'image/jpeg',
  '.jpeg': 'image/jpeg',
  '.gif': 'image/gif',
  '.ico': 'image/x-icon',
  '.woff': 'font/woff',
  '.woff2': 'font/woff2',
  '.ttf': 'font/ttf',
  '.map': 'application/json; charset=utf-8',
  '.txt': 'text/plain; charset=utf-8',
};

function readFrontendFile(file) {
  const body = fs.readFileSync(file);
  const ext = path.extname(file).toLowerCase();
  return new Response(body, {
    headers: {
      'Content-Type': MIME_TYPES[ext] || 'application/octet-stream',
      // 前端是随包发的：升级后文件名带内容哈希，入口页不能留着旧缓存。
      'Cache-Control': 'no-cache',
    },
  });
}

/** `app://chaierww/xxx` → 前端产物；找不到就回落到入口页（交给前端路由）。 */
function serveFrontend(root, pathname) {
  let rel = '';
  try {
    rel = decodeURIComponent(pathname).replace(/^\/+/, '');
  } catch {
    // 非法百分号编码：直接当入口页处理，不把它拼进路径。
  }
  if (rel) {
    const target = path.resolve(root, rel);
    // 只允许读产物目录内的文件：`..%2F..%2F` 之类的越界一律回落到入口页。
    if (
      target.startsWith(root + path.sep) &&
      fs.existsSync(target) &&
      fs.statSync(target).isFile()
    ) {
      return readFrontendFile(target);
    }
  }
  return readFrontendFile(path.join(root, 'index.html'));
}

/**
 * 把 `/api/*` 转给后端。
 *
 * 渲染进程既不知道后端地址，也不持有桌面密钥：Header 在这里补上，浏览器
 * 带来的 Origin 直接丢掉 —— 后端看到的就是一次「本机、已认证」的调用，
 * 不需要为 `app://` 这个 origin 单独开口子。
 */
async function proxyToBackend(request, url) {
  const target = `http://${BACKEND_HOST}:${BACKEND_PORT}${url.pathname}${url.search}`;
  const headers = new Headers(request.headers);
  headers.delete('origin');
  headers.delete('host');
  if (desktopToken) headers.set(DESKTOP_HEADER, desktopToken);
  const init = { method: request.method, headers };
  if (request.method !== 'GET' && request.method !== 'HEAD') {
    init.body = await request.arrayBuffer();
  }
  const upstream = await electronNet.fetch(target, init);
  // 压缩与长度由 Chromium 在本地解开，转发时不能原样带上，否则前端会拿到
  // 「声明 gzip、内容却是明文」的响应。
  const outHeaders = new Headers(upstream.headers);
  outHeaders.delete('content-encoding');
  outHeaders.delete('content-length');
  outHeaders.delete('transfer-encoding');
  // 204 / 304 禁止带 body（Response 构造器会直接抛错），而前端有不少
  // 「成功即返回 204」的写接口。
  const status = upstream.status;
  const emptyBody = status === 204 || status === 205 || status === 304;
  return new Response(emptyBody ? null : await upstream.arrayBuffer(), {
    status,
    statusText: upstream.statusText,
    headers: outHeaders,
  });
}

/**
 * 接管 `app://chaierww/*`：静态资源读 asar 里的前端产物，`/api/*` 反代给后端。
 *
 * 这样界面和接口同源（相对路径 `/api/...` 照旧可用），浏览器却无法通过
 * 127.0.0.1:57910 拿到同一份界面 —— 那条路上只有 API，且要桌面密钥。
 */
function installFrontendProtocol() {
  const root = path.resolve(frontendDir());
  protocol.handle(APP_SCHEME, (request) => {
    const url = new URL(request.url);
    if (url.pathname.startsWith(API_PREFIX)) return proxyToBackend(request, url);
    return serveFrontend(root, url.pathname);
  });
}

function startBackend() {
  const env = {
    ...process.env,
    // 后端会盯着这个 PID：主进程一旦没了（被安装程序强杀、崩溃），
    // 后端自己退出，否则它会一直占着 57910 和安装目录里的 exe，
    // 导致重装时提示「chaierww 无法关闭」。
    CHAIERWW_PARENT_PID: String(process.pid),
    // 桌面端不再让后端托管 SPA：界面只经 `app://` 由本进程提供。
    CHAIERWW_WEBUI: '',
    CHAIERWW_DESKTOP_TOKEN: desktopAccessToken(),
    // 桌面端的安全边界不跟随外部环境的调试开关。
    CHAIERWW_API_GUARD: '1',
  };

  const exe = backendExecutable();
  const docs = docsDir();
  if (docs) env.CHAIERWW_DOCS = docs;

  if (exe) {
    // windowsHide：控制台子系统程序默认会弹一个黑框，这里必须藏掉。
    backendProcess = spawn(exe, [], { env, stdio: 'ignore', windowsHide: true });
  } else {
    // 开发模式：python -m chaierww.main
    // detached：起独立进程组，退出时能整组干掉（后端可能还有子进程）。
    const python = devPython();
    backendProcess = spawn(python, ['-m', 'chaierww.main'], {
      env,
      cwd: path.join(__dirname, '..'),
      stdio: 'ignore',
      windowsHide: true,
      detached: !IS_WIN,
    });
  }

  backendProcess.on('exit', (code) => {
    backendProcess = null;
    if (quitting || code === 0) return;
    void handleBackendCrash(code);
  });
}

/**
 * 读取后端启动失败时写下的 startup-error.json。
 * 读完即删：它是「这一次启动」的现场，不该在下一次启动时继续误导用户。
 */
function consumeStartupError() {
  const home = process.env.CHAIERWW_HOME || path.join(os.homedir(), '.chaierww');
  const file = path.join(home, 'startup-error.json');
  try {
    const data = JSON.parse(fs.readFileSync(file, 'utf8'));
    fs.unlinkSync(file);
    if (data && typeof data === 'object') {
      return `${data.message || ''}${data.hint ? `\n\n${data.hint}` : ''}`;
    }
  } catch (_) {
    /* 不存在或不可读：保持原来的通用提示 */
  }
  return '';
}

/**
 * 后端意外退出：预算内**先自动重启**，恢复后再告诉用户发生了什么；
 * 10 分钟内超过 3 次（或重启后连不上）才回到「问用户要不要再试」的老路径。
 *
 * 重启不会丢数据，但正在跑的动作没有结果 —— 前端把进行中项标成「已中断」，
 * 回执里能一键重跑，所以这里只需要说明「哪一类动作被打断了」。
 */
async function handleBackendCrash(code) {
  const detail = consumeStartupError();
  const now = Date.now();
  restartAt = restartAt.filter((at) => now - at <= RESTART_WINDOW_MS);
  const canRestart = restartAt.length < RESTART_LIMIT;

  if (canRestart) {
    restartAt.push(Date.now());
    startBackend();
    if (await waitForBackend()) {
      if (mainWindow && !mainWindow.isDestroyed()) mainWindow.loadURL(APP_URL);
      const options = {
        type: 'info',
        title: 'chaierww',
        message: `后端服务已自动重启（退出码 ${code}）`,
        detail:
          detail ||
          '重启前正在进行的操作已标记为「已中断」，可在任务中心一键重跑。数据未受影响。',
        buttons: ['知道了'],
        noLink: true,
      };
      if (mainWindow && !mainWindow.isDestroyed()) {
        await dialog.showMessageBox(mainWindow, options);
      }
      return;
    }
  }

  const options = {
    type: 'error',
    title: 'chaierww',
    message: `后端服务意外退出（退出码 ${code}）`,
    detail:
      detail ||
      (canRestart
        ? '可以立即重启后端。若再次失败会继续累计，10 分钟内最多 3 次。'
        : '10 分钟内已自动重启 3 次仍不可用，或后端启动失败。请查看日志后重启应用。'),
    buttons: canRestart ? ['立即重启', '退出'] : ['退出'],
    defaultId: 0,
    cancelId: canRestart ? 1 : 0,
    noLink: true,
  };
  const { response } = mainWindow && !mainWindow.isDestroyed()
    ? await dialog.showMessageBox(mainWindow, options)
    : await dialog.showMessageBox(options);

  if (canRestart && response === 0) {
    restartAt.push(Date.now());
    startBackend();
    if ((await waitForBackend()) && mainWindow && !mainWindow.isDestroyed()) {
      mainWindow.loadURL(APP_URL);
    }
    return;
  }
  quitting = true;
  app.quit();
}

async function waitForBackend(timeoutMs = 15000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (await isPortOpen(BACKEND_PORT)) return true;
    await new Promise((r) => setTimeout(r, 300));
  }
  return false;
}

/**
 * Linux 上按 /proc/<pid>/exe 找出自己的后端进程（PyInstaller 引导器 + 工作进程同名）。
 * macOS 没有 /proc，返回空数组，由调用方回退到单 PID。
 */
function findBackendPids() {
  let entries;
  try {
    entries = fs.readdirSync('/proc');
  } catch (_) {
    return [];
  }
  const pids = [];
  for (const entry of entries) {
    if (!/^\d+$/.test(entry)) continue;
    const pid = Number(entry);
    if (pid === process.pid) continue;
    try {
      const exe = fs.readlinkSync(`/proc/${entry}/exe`);
      if (exe.includes('chaierww-backend')) pids.push(pid);
    } catch (_) {
      /* 进程已退出、是僵尸或没有权限 */
    }
  }
  return pids;
}

function stopBackend() {
  if (!backendProcess) return;
  const child = backendProcess;
  backendProcess = null;
  const pid = child.pid;
  if (!pid) return;
  try {
    if (IS_WIN) {
      // 只 kill 父进程没用：PyInstaller 的 --onefile 是「引导器 + 真正干活的子进程」，
      // 干掉引导器会把子进程剩成孤儿，端口和安装目录里的 exe 依旧被占。
      //
      // 但也不能用 /T（整棵进程树）：WorkBuddy / Trae 是后端用 ShellExecute 拉起来的，
      // 它们的父进程就是后端，/T 会把用户正在用的客户端一起强杀 —— 装更新、重启本应用
      // 时客户端跟着消失，就是这么来的。
      // 只按镜像名收自己的后端：引导器与工作进程同名，两者都收，客户端不在其中。
      const killed = spawnSync('taskkill', ['/F', '/IM', 'chaierww-backend.exe'], {
        windowsHide: true,
      });
      // 开发模式的后端是 python.exe，镜像名对不上：只收这个 PID，同样不带 /T。
      // 只在子进程确实还活着时回退 —— 进程早退出了，按 PID 收会误伤被复用的 PID。
      if (killed.status !== 0 && child.exitCode === null && !child.killed) {
        spawnSync('taskkill', ['/PID', String(pid), '/F'], { windowsHide: true });
      }
    } else {
      // 不能按进程组杀（负 PID）：WorkBuddy / Trae 由后端拉起，同组，安装更新或
      // 重启本应用时会把用户正在用的客户端一起带走。只认 exe 里带
      // chaierww-backend 的进程；找不到（如 macOS 没有 /proc）就回退单 PID。
      const targets = findBackendPids();
      if (!targets.length && child.exitCode === null && !child.killed) targets.push(pid);
      for (const target of targets) {
        try { process.kill(target, 'SIGTERM'); } catch (_) { /* 已退出 */ }
      }
      // PyInstaller 引导器有时不响应 SIGTERM：2 秒后仍在的再强杀。
      setTimeout(() => {
        for (const target of targets) {
          try {
            process.kill(target, 0);
            process.kill(target, 'SIGKILL');
          } catch (_) {
            /* 已经退出 */
          }
        }
      }, 2000).unref();
    }
  } catch (_) {
    /* 进程可能已经没了，忽略 */
  }
}

// ---------------------------------------------------------------------------
// 窗口
// ---------------------------------------------------------------------------
// 默认尺寸跟着屏幕工作区走：1366×768 上 720 高会顶满任务栏，这里按 85% 收一截；
// 大屏仍封顶 1080×720，维持原来的信息密度。用户拖过之后记住大小与位置。
const WINDOW_MIN = { width: 900, height: 600 };
const WINDOW_MAX = { width: 1080, height: 720 };

function windowStateFile() {
  return path.join(app.getPath('userData'), 'window-state.json');
}

function defaultWindowSize() {
  const area = screen.getPrimaryDisplay().workAreaSize;
  return {
    width: Math.min(WINDOW_MAX.width, Math.max(WINDOW_MIN.width, Math.round(area.width * 0.82))),
    height: Math.min(WINDOW_MAX.height, Math.max(WINDOW_MIN.height, Math.round(area.height * 0.85))),
  };
}

function readWindowState() {
  try {
    const raw = JSON.parse(fs.readFileSync(windowStateFile(), 'utf8'));
    const area = screen.getPrimaryDisplay().workAreaSize;
    const width = Math.round(Number(raw.width));
    const height = Math.round(Number(raw.height));
    if (!Number.isFinite(width) || !Number.isFinite(height)) return null;
    const state = {
      width: Math.min(area.width, Math.max(WINDOW_MIN.width, width)),
      height: Math.min(area.height, Math.max(WINDOW_MIN.height, height)),
      maximized: Boolean(raw.maximized),
    };
    // 位置只在仍落在某块屏幕里时才恢复：拔掉扩展屏后不能把窗口丢到屏幕外。
    const x = Math.round(Number(raw.x));
    const y = Math.round(Number(raw.y));
    if (Number.isFinite(x) && Number.isFinite(y)) {
      const visible = screen.getAllDisplays().some(({ workArea }) =>
        x + state.width > workArea.x + 80 &&
        x < workArea.x + workArea.width - 80 &&
        y + state.height > workArea.y + 40 &&
        y < workArea.y + workArea.height - 40
      );
      if (visible) Object.assign(state, { x, y });
    }
    return state;
  } catch {
    return null;
  }
}

let saveWindowTimer = null;

function saveWindowState() {
  if (!mainWindow || mainWindow.isDestroyed()) return;
  try {
    const maximized = mainWindow.isMaximized();
    // 最大化时 getBounds 是整屏；存 normalBounds，下次还原成普通窗口也不会占满。
    const bounds = maximized ? mainWindow.getNormalBounds() : mainWindow.getBounds();
    fs.writeFileSync(windowStateFile(), JSON.stringify({ ...bounds, maximized }), 'utf8');
  } catch (error) {
    console.warn('保存窗口状态失败：', error.message);
  }
}

function scheduleWindowStateSave() {
  clearTimeout(saveWindowTimer);
  saveWindowTimer = setTimeout(saveWindowState, 400);
}

function createWindow() {
  const saved = readWindowState() ?? defaultWindowSize();
  mainWindow = new BrowserWindow({
    width: saved.width,
    height: saved.height,
    ...(saved.x === undefined ? {} : { x: saved.x, y: saved.y }),
    minWidth: 900,
    minHeight: 600,
    title: 'chaierww',
    autoHideMenuBar: true,
    backgroundColor: '#0B0B0E',
    // 自绘标题栏：Windows 隐藏系统标题栏但保留原生窗口按钮（颜色由
    // titlebar:set-theme 同步）；macOS 用 hiddenInset，红绿灯内缩到品牌条中线；
    // Linux 不支持 titleBarStyle，保留系统窗口框（前端用 customTitlebar 白名单同步）。
    ...(IS_MAC
      ? {
          titleBarStyle: 'hiddenInset',
          trafficLightPosition: { x: 14, y: 12 },
        }
      : IS_WIN
        ? {
            titleBarStyle: 'hidden',
            titleBarOverlay: {
              ...TITLEBAR_COLORS.light,
              height: TITLEBAR_HEIGHT,
            },
          }
        : {}),
    // 打包后不指定 icon：`build/` 是 buildResources，不进 asar，这个路径在安装版
    // 根本不存在；Windows 会自动用 exe 内嵌图标（由 afterPack 写入）。
    icon: app.isPackaged || !IS_WIN ? undefined : path.join(__dirname, 'build', 'icon.ico'),
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: false,
      // 版本号经启动参数传给 preload。
      // 不能用 require('electron').app.getVersion() —— `app` 只有主进程有，
      // preload 跑在渲染进程里拿到的是 undefined，一调用就抛，整个 contextBridge
      // 注入随之失败，前端会以为自己在浏览器里（表现为：设置里冒出接口文档/Wiki、
      // 「更新」入口消失、检查更新点了没反应）。
      additionalArguments: [`--chaierww-version=${app.getVersion()}`],
    },
  });

  if (saved.maximized) mainWindow.maximize();
  // 拖动和缩放很密集，400ms 防抖后再落盘，避免频繁写文件。
  mainWindow.on('resize', scheduleWindowStateSave);
  mainWindow.on('move', scheduleWindowStateSave);
  mainWindow.on('close', saveWindowState);

  mainWindow.loadURL(APP_URL);
  // Ctrl + 滚轮缩放不会走 app:menu-action，这里补一次，保证顶栏高度跟着重算。
  mainWindow.webContents.on('zoom-changed', () => pushZoom(mainWindow));
  mainWindow.webContents.setWindowOpenHandler(({ url }) => {
    shell.openExternal(url);
    return { action: 'deny' };
  });

  // 关闭窗口 = 退出应用（连带回收后端）。没有托盘常驻，也就没有「关掉了
  // 其实还在跑」这种状态：任务栏里看到的窗口就是全部。
  mainWindow.on('close', () => {
    quitting = true;
  });

  // 下载完成时窗口可能最小化了，这时只记了 pendingPrompt（见 notifyDownloaded）。
  // 用户自己还原窗口也要能立刻看到弹窗，否则「已下载」只能靠系统通知猜。
  mainWindow.on('show', flushPendingPrompt);

  mainWindow.on('closed', () => {
    mainWindow = null;
  });
}

function showWindow() {
  if (!mainWindow) {
    createWindow();
    return;
  }
  if (mainWindow.isMinimized()) mainWindow.restore();
  mainWindow.show();
  mainWindow.focus();
}

// ---------------------------------------------------------------------------
// 全局切号快捷键
// ---------------------------------------------------------------------------
/**
 * 注册 / 刷新 Ctrl+Alt+1..8（macOS 为 ⌘⌥1..8）。
 *
 * 窗口最小化时也能直接切号：按下后唤回窗口，把号 id 交给渲染层，由它走
 * 和页面完全相同的预检流程 —— 快捷键不是另一条切换路径。
 * 注册失败（被其他程序占用、Wayland 不允许）就跳过这个键位，不影响其他号。
 */
function refreshSwitchShortcuts() {
  for (const accelerator of switchShortcuts.values()) {
    globalShortcut.unregister(accelerator);
  }
  switchShortcuts.clear();
  if (!app.isReady()) return;
  switchAccounts.forEach((accountId, index) => {
    const accelerator = `CommandOrControl+Alt+${index + 1}`;
    try {
      const registered = globalShortcut.register(accelerator, () => {
        showWindow();
        if (mainWindow && !mainWindow.isDestroyed()) {
          mainWindow.webContents.send('accounts:switch', accountId);
        }
      });
      if (registered) switchShortcuts.set(accountId, accelerator);
    } catch {
      // Wayland 等环境可能直接抛错：当作没有这个快捷键。
    }
  });
}

// ---------------------------------------------------------------------------
// 升级后清一次 HTTP 缓存
// ---------------------------------------------------------------------------
/**
 * 首页曾经不带任何缓存头，Chromium 就把 `index.html` 和它引用的
 * `assets/index-*.js` 一起留在磁盘缓存里：装完新版，左上角版本号变了，
 * 界面却还是上一版（真踩过，0.4.2 的客户端画的是 0.4.0 的号池页）。
 *
 * `app://` 协议已经给入口页带了 `no-cache`，这里再兜一层：版本号变化时清掉
 * 整份 HTTP 缓存，让**已经存在**的旧缓存也一起失效。只清缓存，不动 localStorage、
 * 登录态与账号数据。
 */
async function clearCacheOnUpgrade() {
  const marker = path.join(app.getPath('userData'), 'last-run-version.txt');
  const current = app.getVersion();
  let previous = '';
  try {
    previous = fs.readFileSync(marker, 'utf8').trim();
  } catch {
    previous = '';
  }
  if (previous === current) return;

  try {
    await session.defaultSession.clearCache();
  } catch {
    // 清不掉也不该挡住启动：下次版本变化会再清一次
  }
  try {
    fs.writeFileSync(marker, current);
  } catch {
    /* 同上，写不进去不影响运行 */
  }
}

// ---------------------------------------------------------------------------
// 更新偏好
// ---------------------------------------------------------------------------
/**
 * 两个开关，不值得上 electron-store，直接写一个小 JSON 到 userData。
 *
 * `skippedVersion` 是「跳过这个版本」记住的版本号：只存字符串，发新版自然失效；
 * 卸载/重装不影响它（在 userData 里，不在安装目录）。null 表示没跳过任何版本。
 *
 * 路径用函数延迟求值：`app.getPath()` 必须先等 app ready，模块加载时就调用会抛。
 * 读失败一律回落到默认值——配置文件坏了不该让应用起不来。
 */
function updatePrefsPath() {
  return path.join(app.getPath('userData'), 'update-prefs.json');
}

const updatePrefs = { autoCheck: true, skippedVersion: null };

function loadUpdatePrefs() {
  try {
    const parsed = JSON.parse(fs.readFileSync(updatePrefsPath(), 'utf8'));
    if (typeof parsed.autoCheck === 'boolean') updatePrefs.autoCheck = parsed.autoCheck;
    if (typeof parsed.skippedVersion === 'string' && parsed.skippedVersion.trim()) {
      updatePrefs.skippedVersion = parsed.skippedVersion.trim();
    }
  } catch {
    /* 首次启动没有这个文件，或内容坏了 —— 保持默认值 */
  }
  return updatePrefs;
}

function saveUpdatePrefs(patch) {
  if (patch && typeof patch.autoCheck === 'boolean') {
    updatePrefs.autoCheck = patch.autoCheck;
  }
  // 显式传 null / 空串 = 取消跳过，所以不能用 truthy 判断。
  if (patch && 'skippedVersion' in patch) {
    const next = patch.skippedVersion;
    updatePrefs.skippedVersion =
      typeof next === 'string' && next.trim() ? next.trim() : null;
  }
  try {
    fs.writeFileSync(updatePrefsPath(), JSON.stringify(updatePrefs, null, 2), 'utf8');
  } catch {
    /* 写不进去也不影响本次会话，下次启动回到旧值 */
  }
  return updatePrefs;
}

/** 这个版本是不是用户主动跳过的。 */
function isSkipped(version) {
  return Boolean(version) && updatePrefs.skippedVersion === version;
}

// ---------------------------------------------------------------------------
// 自动更新：状态机 + 手动确认 + 进度同步
// ---------------------------------------------------------------------------
/**
 * status 取值：
 *   idle          还没查过
 *   disabled      开发模式 / 没有更新源，检查不可用
 *   checking      正在查
 *   up-to-date    已是最新
 *   available     有新版本，等用户确认下载
 *   downloading   下载中（percent 有值）
 *   downloaded    下载完，等用户重启安装
 *   error         检查或下载失败（message 有值）
 */
const updateState = {
  status: 'idle',
  currentVersion: app.getVersion(),
  version: null,
  releaseNotes: '',
  percent: 0,
  /** 已下载字节 / 总字节 / 瞬时速率：给弹窗显示「12.3 MB / 129 MB · 2.1 MB/s」。 */
  transferred: 0,
  total: 0,
  bytesPerSecond: 0,
  /** 归类后的错误原因，渲染层据此挑文案；原始英文 message 只放在「详情」里。 */
  errorKind: '',
  message: '',
  checkedAt: null,
};

/**
 * 这一轮检查是不是用户主动点的。
 *
 * 放在模块级而不是塞进 updateState：这个字段要从主进程推到渲染进程，但渲染端
 * 不需要它，塞进去只会让两边的类型定义对不上。
 */
let manualCheck = false;

/**
 * 启动后静默检查的延迟。
 *
 * 30 秒只为错开窗口初始化（渲染、登录态、客户端检测），**不对用户展示**：
 * 用户只需要知道「打开开关会自动检查并下载」，具体等几秒是实现细节。
 */
const AUTO_CHECK_DELAY_MS = 30_000;

/** 启动静默检查的定时器。留着句柄才能在退出 / 关开关时清掉，避免 timer 撑着事件循环。 */
let autoCheckTimer = null;

/** 下载是否在进行中，防止弹窗和设置页同时点出两次 downloadUpdate。 */
let downloadInFlight = false;

/**
 * 网络类下载失败的重试（只重试一次）。
 *
 * 启动时网还没起来是最常见的失败：这时直接报错，用户一天都看不到更新。
 * 重试一次能接住这种抖动，连续两次失败才算真失败，摆到用户面前。
 */
const DOWNLOAD_RETRY_DELAY_MS = 60_000;
let downloadRetryTimer = null;
let networkRetryUsed = false;

function clearDownloadRetry() {
  if (downloadRetryTimer) {
    clearTimeout(downloadRetryTimer);
    downloadRetryTimer = null;
  }
}

/** 安排一次 60 秒后的自动重试，期间状态回到 available（保留版本号，startDownload 才接得住）。 */
function scheduleDownloadRetry() {
  clearDownloadRetry();
  setUpdateState({
    status: 'available',
    errorKind: 'network',
    message: '网络中断，60 秒后自动重试下载',
  });
  downloadRetryTimer = setTimeout(() => {
    downloadRetryTimer = null;
    void startDownload();
  }, DOWNLOAD_RETRY_DELAY_MS);
}

function setUpdateState(patch) {
  Object.assign(updateState, patch);
  if (mainWindow && !mainWindow.isDestroyed()) {
    mainWindow.webContents.send('update:state', updateState);
  }
}

/**
 * 把原始错误归类成人能看懂的一类。
 *
 * 以前的做法是把 `ERR_UPDATER_*` 加完整 URL 直接塞进弹框，用户看到一屏英文
 * 只能得出「坏了」。归类的价值在于能给出下一步：网络问题就换网络，没发布就等，
 * 校验失败就重下。
 */
function classifyError(err) {
  const text = String((err && (err.message || err.code)) || err || '');
  if (/net::|ENOTFOUND|ETIMEDOUT|ECONNREFUSED|ECONNRESET|EAI_AGAIN|getaddrinfo|socket hang up|ERR_INTERNET_DISCONNECTED/i.test(text)) {
    return 'network';
  }
  if (/sha512|integrity|checksum/i.test(text)) return 'checksum';
  if (/ENOSPC|EACCES|EPERM|disk full|no space/i.test(text)) return 'disk';
  if (/404|latest\.ya?ml|Cannot find latest|not found/i.test(text)) return 'noRelease';
  if (/download/i.test(text)) return 'download';
  return 'unknown';
}

/**
 * 把 `releaseNotes` 归一成**一个字符串**，交给渲染层去判断格式。
 *
 * 两种来源形态不同，这里不做清洗（也不该做）：
 *   - GitHub provider：`releases.atom` 的 `<content>`，是渲染后的 HTML；
 *   - 通用 provider：`latest.yml` 里的 `releaseNotes`，多半是 markdown 原文。
 * 渲染层（`web/src/lib/releaseNotes.ts`）按内容猜格式再白名单清洗，所以这里只保证
 * 「永远是 string」这一条契约。
 */
function releaseNotesText(info) {
  const raw = info && info.releaseNotes;
  if (!raw) return '';
  if (typeof raw === 'string') return raw;
  if (Array.isArray(raw)) {
    // 跨版本累计时是 [{version, note}]，输出 markdown 列表：纯文本来源能正常排版，
    // HTML 来源则整个被当成 HTML 处理（列表符号退化成一行文字，不影响可读性）。
    return raw
      .map((item) => {
        const note = String((item && item.note) || '').trim();
        const head = item && item.version ? `**${item.version}**` : '';
        return `- ${head}${head && note ? '：' : ''}${note}`;
      })
      .join('\n');
  }
  return '';
}

/**
 * 有没有「等着用户处理」的更新。
 *
 * 被跳过的版本不算：用户已经明确表示不想看到它，提示不该再冒出来。
 */
function hasPendingUpdate() {
  if (updateState.status === 'downloaded') return true;
  if (updateState.status === 'available') return !isSkipped(updateState.version);
  return false;
}

/** 通知渲染层「该弹更新弹窗了」。只发事件，不 show / 不 focus。 */
function sendPrompt(kind) {
  if (!mainWindow || mainWindow.isDestroyed()) return;
  mainWindow.webContents.send('update:prompt', { kind });
}

/**
 * 「有新版本了」要不要打扰用户。
 *
 * 规则：窗口在屏幕上（且没最小化）才发弹窗事件；最小化了就等用户自己还原。
 * 自动检查可能撞上开会、演示、全屏视频，任何时候抢焦点都是负收益。
 *
 * 注意：**下载完成**不走这里，见 notifyDownloaded —— 那是必须提示的时刻。
 */
function maybeNotify(kind) {
  if (!mainWindow || mainWindow.isDestroyed()) return;
  if (!mainWindow.isVisible() || mainWindow.isMinimized()) return;
  sendPrompt(kind);
}

/** 有「下载完成」提示在等着时记在这里；窗口 show 时补发给渲染层。 */
let pendingPrompt = null;

/** 窗口刚显示出来时补发一次攒着的提示（由 mainWindow 的 show 事件触发）。 */
function flushPendingPrompt() {
  if (!pendingPrompt) return;
  const kind = pendingPrompt;
  pendingPrompt = null;
  sendPrompt(kind);
}

/**
 * 下载完成 —— 静默更新里唯一一次主动打扰用户。
 *
 * 所以这里不沿用 maybeNotify 的「不可见就沉默」：
 *  - 窗口可见：直接推弹窗（重启并安装 / 稍后）；
 *  - 最小化：记 pendingPrompt，并发一条系统通知；点通知唤回窗口，
 *    窗口 show 事件会把 pendingPrompt 补发出去（通知被系统吞掉时也有兜底）。
 * 系统通知不可用（专注助手、Linux 没装通知守护）时 try/catch 静默失败，
 * 状态仍在侧栏圆点上，不会丢。
 */
function notifyDownloaded() {
  if (!mainWindow || mainWindow.isDestroyed()) {
    pendingPrompt = 'downloaded';
    return;
  }
  if (mainWindow.isVisible() && !mainWindow.isMinimized()) {
    pendingPrompt = null;
    sendPrompt('downloaded');
    return;
  }

  pendingPrompt = 'downloaded';
  try {
    if (!Notification.isSupported()) return;
    const version = updateState.version || '';
    const notification = new Notification({
      title: 'chaierww 更新已就绪',
      body: version ? `${version} 已下载，点击重启安装` : '新版本已下载，点击重启安装',
    });
    notification.on('click', () => {
      showWindow();
      // 从最小化恢复不一定触发 show 事件，这里补一次；flushPendingPrompt 自身幂等。
      flushPendingPrompt();
    });
    notification.show();
  } catch {
    /* 通知被系统拦掉：靠侧栏圆点兜底，不因为一条通知失败就报错 */
  }
}

/** 开始下载。设置页与自动检查两个入口共用，靠 downloadInFlight 防重入。 */
function startDownload() {
  if (downloadInFlight) return updateState;
  if (updateState.status !== 'available') return updateState;
  downloadInFlight = true;
  setUpdateState({
    status: 'downloading',
    percent: 0,
    transferred: 0,
    total: 0,
    bytesPerSecond: 0,
    errorKind: '',
    message: '',
  });
  autoUpdater
    .downloadUpdate()
    .catch((err) => {
      // electron-updater 先 emit 'error' 再 reject：事件里已经处理过（重试或报错）就别重复。
      if (updateState.status === 'downloading') handleDownloadFailure(err, true);
    })
    .finally(() => {
      downloadInFlight = false;
    });
  return updateState;
}

/**
 * 下载失败。'error' 事件与 downloadUpdate 的 reject 都会走到这里，但只处理一次。
 *
 * 返回 true = 已安排 60 秒后自动重试（这次失败先不打扰用户）。
 */
function handleDownloadFailure(err, downloading) {
  const kind = classifyError(err);
  const message = String(err && err.message ? err.message : err);
  // 断网是自动更新最常见的失败：启动时网还没起来就再也等不到更新。
  // 自动路径下先自己再试一次，连续两次失败才算真失败。
  if (downloading && kind === 'network' && !networkRetryUsed) {
    networkRetryUsed = true;
    scheduleDownloadRetry();
    return true;
  }
  setUpdateState({
    status: 'error',
    errorKind: kind,
    message,
    checkedAt: new Date().toISOString(),
  });
  return false;
}

function installUpdate() {
  quitting = true;
  // isSilent=false 走安装向导（静默装的话用户看不到进度条，也更难判断卡在哪），
  // isForceRunAfter=true 装完自动拉起后端与窗口。
  autoUpdater.quitAndInstall(false, true);
}

async function checkForUpdates({ manual = false } = {}) {
  manualCheck = Boolean(manual);

  if (!app.isPackaged) {
    setUpdateState({
      status: 'disabled',
      message: '开发模式下不检查更新（未打包的版本没有更新源）。',
    });
    // 手动点的时候要有反馈，否则设置页看起来「点了没反应」。
    if (manual) sendPrompt('unavailable');
    return updateState;
  }

  // Linux 的应用内更新只对 AppImage 生效：electron-updater 靠 `APPIMAGE` 环境变量
  // 定位并替换镜像。deb 安装 / 解包运行都没有它，硬查会抛一串英文 "Not an AppImage"。
  // 这里先给出明确结论，别让用户对着看不懂的报错排查。
  if (process.platform === 'linux' && !process.env.APPIMAGE) {
    setUpdateState({
      status: 'disabled',
      message: 'Linux 只有在以 AppImage 方式运行时才能应用内更新；deb 安装请到 Releases 手动下载新版。',
    });
    if (manual) sendPrompt('unavailable');
    return updateState;
  }

  // downloaded 之后没必要再查：包已经在本地，重查只会把状态打回 checking。
  if (
    updateState.status === 'checking' ||
    updateState.status === 'downloading' ||
    updateState.status === 'downloaded'
  ) {
    return updateState;
  }

  setUpdateState({ status: 'checking', message: '', errorKind: '', percent: 0 });
  // 新一轮检查：上一次失败用掉的重试额度作废，新版本重新有一次机会。
  clearDownloadRetry();
  networkRetryUsed = false;
  try {
    await autoUpdater.checkForUpdates();
  } catch (err) {
    setUpdateState({
      status: 'error',
      errorKind: classifyError(err),
      message: String(err && err.message ? err.message : err),
      checkedAt: new Date().toISOString(),
    });
    if (manual) sendPrompt('error');
  }
  return updateState;
}

function setupAutoUpdater() {
  // autoDownload 关闭：下载由我们的状态机控制（skip / 防重入 / 网络重试都在这里），
  // 交给 electron-updater 自己下就插不进这些判断。
  autoUpdater.autoDownload = false;
  // 用户选择「稍后」时，退出应用时自动装上，不用再回来点一次。
  autoUpdater.autoInstallOnAppQuit = true;

  autoUpdater.on('checking-for-update', () => {
    setUpdateState({ status: 'checking' });
  });

  autoUpdater.on('update-available', (info) => {
    const skipped = isSkipped(info.version);
    setUpdateState({
      status: 'available',
      version: info.version,
      releaseNotes: releaseNotesText(info),
      checkedAt: new Date().toISOString(),
      errorKind: '',
      message: '',
    });
    // 跳过的版本：自动检查就当没看见（不下载、不弹、不亮徽标）。
    // 手动检查照样弹窗 —— 用户主动问「有没有新版」，静默反而像坏了；
    // 但也不下载，跳过是用户自己做的决定。
    if (skipped) {
      if (manualCheck) sendPrompt('available');
      return;
    }
    // 只有这一种下载时机：直接下。手动点「检查更新」也不再先问「要不要下载」。
    void startDownload();
  });

  autoUpdater.on('update-not-available', () => {
    setUpdateState({
      status: 'up-to-date',
      version: null,
      percent: 0,
      errorKind: '',
      checkedAt: new Date().toISOString(),
      message: '',
    });
    // 「已是最新」在设置卡片里已经写着，不再弹框；手动点的人看得见状态变化。
  });

  autoUpdater.on('download-progress', (progress) => {
    setUpdateState({
      status: 'downloading',
      percent: Math.round(progress.percent || 0),
      transferred: progress.transferred || 0,
      total: progress.total || 0,
      bytesPerSecond: progress.bytesPerSecond || 0,
      message: '',
    });
  });

  autoUpdater.on('update-downloaded', (info) => {
    clearDownloadRetry();
    networkRetryUsed = false;
    setUpdateState({
      status: 'downloaded',
      version: info.version,
      percent: 100,
      errorKind: '',
      message: '',
    });
    // 下载完成必须提示：窗口可见就弹窗，最小化了就发系统通知。
    notifyDownloaded();
  });

  autoUpdater.on('error', (err) => {
    const downloading = updateState.status === 'downloading';
    // 已经安排了网络重试的这次失败先静默；重试仍失败时会走到报错分支再提示。
    if (handleDownloadFailure(err, downloading)) return;
    // 自动检查时静默：首次启动没发版、断网都很常见，不该弹一堆框。
    // 但「下载到一半失败」必须说 —— 用户以为在下，其实早停了。
    if (manualCheck || downloading) maybeNotify('error');
  });

  // 启动后静默查一次并自动下载；完成才提示。
  // 用户可以在「设置 → 常规」里关掉自动检查，关掉后只有手动点才查。
  if (updatePrefs.autoCheck) {
    autoCheckTimer = setTimeout(() => { void checkForUpdates({ manual: false }); }, AUTO_CHECK_DELAY_MS);
  }
}

// ---------------------------------------------------------------------------
// 渲染进程 IPC
// ---------------------------------------------------------------------------
/**
 * 全局快捷键要切的账号顺序：只认主窗口发来的消息，最多 8 条，且只有 id。
 */
ipcMain.on('accounts:sync', (event, payload) => {
  if (!mainWindow || event.sender !== mainWindow.webContents) return;
  const ids = Array.isArray(payload?.ids) ? payload.ids : [];
  switchAccounts = ids.filter((id) => typeof id === 'string' && id).slice(0, 8);
  refreshSwitchShortcuts();
});
/**
 * 凭据问题系统通知：每号每天最多一次。
 *
 * 渲染进程会在「号进入需处理状态」时推送，页面刷新也会重发，所以节流放在
 * 主进程：同一个号当天已提醒过就直接丢掉，避免反复弹窗。点通知把窗口拉到
 * 前台，并让渲染层跳到号池页。
 */
ipcMain.on('health:notify', (event, payload) => {
  if (!mainWindow || event.sender !== mainWindow.webContents) return;
  if (!Notification.isSupported()) return;
  const today = new Date().toISOString().slice(0, 10);
  // 顺手清掉旧日期的记录，否则 Map 会随着账号增删一直变长。
  for (const [id, day] of healthNotified) {
    if (day !== today) healthNotified.delete(id);
  }
  const names = [];
  const rawItems = Array.isArray(payload?.items) ? payload.items : [];
  for (const item of rawItems.slice(0, 5)) {
    if (!item || typeof item.id !== 'string' || typeof item.name !== 'string') continue;
    if (healthNotified.get(item.id) === today) continue;
    healthNotified.set(item.id, today);
    names.push(item.name.slice(0, 40));
  }
  if (!names.length) return;
  const body =
    names.length === 1
      ? `${names[0]} 的凭据需要处理（可能需重新登录）`
      : `${names.slice(0, 3).join('、')}${names.length > 3 ? ` 等 ${names.length} 个号` : ''} 的凭据需要处理`;
  healthNotification = new Notification({ title: 'chaierww 凭据提醒', body });
  healthNotification.on('click', () => {
    showWindow();
    if (mainWindow && !mainWindow.isDestroyed()) {
      mainWindow.webContents.send('health:focus');
    }
  });
  healthNotification.show();
});
ipcMain.handle('update:get', () => updateState);
/**
 * 自绘标题栏跟随应用主题。
 *
 * 渲染进程在主题变化时调用；主进程只认自己窗口发来的消息。Windows / Linux 用
 * 系统按钮覆盖层重设颜色，macOS 的红绿灯由系统决定，不处理。旧版 Electron /
 * 不支持的平台调用会抛错，静默忽略即可——标题栏仍是可用的，只是配色不跟随。
 */
ipcMain.on('titlebar:set-theme', (event, payload) => {
  if (!mainWindow || mainWindow.isDestroyed() || event.sender !== mainWindow.webContents) return;
  if (typeof mainWindow.setTitleBarOverlay !== 'function') return;
  const theme = payload && payload.dark === true ? TITLEBAR_COLORS.dark : TITLEBAR_COLORS.light;
  try {
    mainWindow.setTitleBarOverlay({ ...theme, height: TITLEBAR_HEIGHT });
  } catch {
    /* macOS / 旧系统不支持覆盖层：保持系统默认外观 */
  }
});
// 备份恢复只在下次启动时生效：界面确认后调它重启应用（不重开新实例）。
ipcMain.handle('app:relaunch', () => {
  quitting = true;
  stopBackend();
  app.relaunch();
  app.exit(0);
  return true;
});
/**
 * 把当前缩放倍数推给渲染进程。
 *
 * 自绘顶栏要按 1/倍数 反向缩放，才能在 Ctrl+= 放大页面后仍然保持 32px 的物理高度
 * ——页面缩放会连标题栏一起放大，不补偿的话菜单条会越缩越高。
 */
function pushZoom(win) {
  if (!win || win.isDestroyed()) return;
  try {
    win.webContents.send('app:zoom', win.webContents.getZoomFactor());
  } catch {
    /* 渲染进程还没就绪：首次读取走 app:get-zoom */
  }
}
ipcMain.handle('app:get-zoom', () => {
  if (!mainWindow || mainWindow.isDestroyed()) return 1;
  return mainWindow.webContents.getZoomFactor();
});
/**
 * 顶栏菜单里的窗口级动作。菜单是自绘的，这些能力只能回主进程做：
 * 缩放读的是 webContents 的缩放级别，全屏 / 开发者工具 / 关于弹窗同理。
 */
ipcMain.handle('app:menu-action', async (_event, action) => {
  const win = mainWindow;
  if (action === 'quit') {
    app.quit();
    return true;
  }
  if (action === 'about') {
    // 原生 About 面板在 Windows 上不可定制、放不进链接；这里改成自绘弹窗，
    // 版本号一眼可见，个人主站用一个按钮直达。
    const options = {
      type: 'info',
      title: '关于 chaierww',
      message: `chaierww ${app.getVersion()}`,
      detail: 'WorkBuddy / Trae 多账号本地切换工作台。\n所有数据只在本机。',
      buttons: ['打开个人主站', '关闭'],
      defaultId: 0,
      cancelId: 1,
      noLink: true,
    };
    const { response } = win && !win.isDestroyed()
      ? await dialog.showMessageBox(win, options)
      : await dialog.showMessageBox(options);
    if (response === 0) {
      // 个人主站也放应用内小窗，不把用户甩到浏览器。
      if (!openInAppWindow(PERSONAL_SITE, { title: '个人主站', size: 'page' })) {
        await shell.openExternal(PERSONAL_SITE);
      }
    }
    return true;
  }
  if (!win || win.isDestroyed()) return false;
  if (action === 'zoom-in') {
    win.webContents.setZoomLevel(Math.min(win.webContents.getZoomLevel() + 0.5, 4));
    pushZoom(win);
    return true;
  }
  if (action === 'zoom-out') {
    win.webContents.setZoomLevel(Math.max(win.webContents.getZoomLevel() - 0.5, -3));
    pushZoom(win);
    return true;
  }
  if (action === 'zoom-reset') {
    win.webContents.setZoomLevel(0);
    pushZoom(win);
    return true;
  }
  if (action === 'fullscreen') {
    win.setFullScreen(!win.isFullScreen());
    return true;
  }
  if (action === 'devtools') {
    win.webContents.toggleDevTools();
    return true;
  }
  if (action === 'open-logs') {
    void shell.openPath(app.getPath('logs'));
    return true;
  }
  return false;
});
ipcMain.handle('update:check', () => checkForUpdates({ manual: true }));
ipcMain.handle('update:download', async () => {
  // 用户手动点了下载 = 再给一次网络重试的机会，并取消已挂着的自动重试。
  clearDownloadRetry();
  networkRetryUsed = false;
  return startDownload();
});
ipcMain.handle('update:install', () => {
  if (updateState.status === 'downloaded') installUpdate();
  return true;
});
ipcMain.handle('update:get-prefs', () => updatePrefs);
ipcMain.handle('update:set-prefs', (_event, patch) => {
  const wasAuto = updatePrefs.autoCheck;
  const next = saveUpdatePrefs(patch || {});
  if (wasAuto !== next.autoCheck) {
    if (autoCheckTimer) {
      clearTimeout(autoCheckTimer);
      autoCheckTimer = null;
    }
    if (next.autoCheck) {
      // 刚打开开关就静默查一次并下载，让开关立刻有反馈；
      // 等 2 秒是为了不在点击瞬间抢带宽。
      autoCheckTimer = setTimeout(() => { void checkForUpdates({ manual: false }); }, 2000);
    } else {
      // 关掉开关就别留着「60 秒后自动重试下载」的定时器了。
      clearDownloadRetry();
    }
  }
  return next;
});
/**
 * 跳过 / 取消跳过某个版本。
 *
 * 单独开两个通道而不是复用 `update:set-prefs`，是因为「跳过」在语义上是
 * 「对当前这个版本做的决定」，让渲染层自己拼 `{skippedVersion: version}`
 * 容易传成 undefined 而静默失败。
 */
ipcMain.handle('update:skip', (_event, version) => {
  return saveUpdatePrefs({ skippedVersion: typeof version === 'string' ? version : null });
});
ipcMain.handle('update:unskip', () => {
  return saveUpdatePrefs({ skippedVersion: null });
});

// ---------------------------------------------------------------------------
// 应用内小窗（扫码登录 / 官网 / 活动页）
// ---------------------------------------------------------------------------
// 外部网页一律放进我们自己的窗口，用户不跳出应用：WorkBuddy 与 Trae 的扫码
// 登录、官方活动页、个人主站都走这里。这个窗口不挂 preload、不开
// nodeIntegration；登录结果仍由后端 OAuth 轮询领取，渲染层拿不到任何凭据。
//
// 白名单是唯一的准入点：加一个平台就是加一个域名，页面里不写分支。
// `127.0.0.1:17388` 是 Trae 的 OAuth 回调，必须是明文 http（本机回环）。
const IN_APP_HOSTS = [
  'codebuddy.cn',
  'workbuddy.cn',
  'trae.cn',
  'trae.com',
  'trae.com.cn',
  'trae.ai',
  'chaierss.fun',
];
const IN_APP_LOCAL_CALLBACK = /^http:\/\/127\.0\.0\.1:17388(\/|$)/i;
const WEB_APP_URL = 'https://www.workbuddy.cn/app';

// 三种尺寸：登录页窄、官网/活动页宽、网页版最宽。
const IN_APP_SIZES = {
  login: { width: 460, height: 720, minWidth: 380, minHeight: 560 },
  page: { width: 980, height: 780, minWidth: 720, minHeight: 560 },
  app: { width: 1180, height: 820, minWidth: 900, minHeight: 640 },
};

function isInAppUrl(raw) {
  const text = String(raw);
  if (IN_APP_LOCAL_CALLBACK.test(text)) return true;
  try {
    const url = new URL(text);
    if (url.protocol !== 'https:') return false;
    const host = url.hostname.toLowerCase();
    return IN_APP_HOSTS.some((base) => host === base || host.endsWith(`.${base}`));
  } catch {
    return false;
  }
}

function closeWebLoginWindow() {
  if (!webLoginWindow) return;
  const win = webLoginWindow;
  webLoginWindow = null;
  if (!win.isDestroyed()) win.close();
}

/**
 * 用共享的单例窗口打开一个白名单内的地址；不在白名单返回 null。
 * `partition` 不传则每次新建内存分区，避免上一次登录的 Cookie 影响换号；
 * 需要保留登录态的场景（如网页版）显式传 `persist:*`。
 */
function openInAppWindow(rawUrl, options = {}) {
  if (!isInAppUrl(rawUrl)) return null;

  closeWebLoginWindow();

  const size = IN_APP_SIZES[options.size] ?? IN_APP_SIZES.login;
  const win = new BrowserWindow({
    ...size,
    title: options.title || 'chaierww',
    autoHideMenuBar: true,
    backgroundColor: '#ffffff',
    webPreferences: {
      partition: options.partition || `chaierww-web-login-${Date.now()}`,
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      spellcheck: false,
    },
  });
  webLoginWindow = win;
  win.setMenuBarVisibility(false);
  // 授权页会检查 UA，去掉 Electron 标识避免被当成不支持的浏览器。
  win.webContents.setUserAgent(win.webContents.getUserAgent().replace(/\sElectron\/[\d.]+/i, ''));
  win.webContents.setWindowOpenHandler(({ url }) => {
    let target = null;
    try {
      target = new URL(String(url));
    } catch {
      return { action: 'deny' };
    }
    if (target.protocol !== 'https:' && target.protocol !== 'http:') return { action: 'deny' };
    // 白名单内的跳转留在小窗里（登录流程常常中途换域），其余交给系统浏览器。
    if (isInAppUrl(url)) {
      void win.loadURL(url);
    } else {
      void shell.openExternal(url);
    }
    return { action: 'deny' };
  });
  win.on('closed', () => {
    if (webLoginWindow === win) webLoginWindow = null;
  });
  // 小窗没有菜单栏，补回浏览器的关闭习惯：Ctrl/Cmd + W 关窗。
  // 不接管 Esc —— 登录页自己的弹层用它，抢过来会误关整扇窗。
  win.webContents.on('before-input-event', (event, input) => {
    if (input.type !== 'keyDown') return;
    if (!(input.control || input.meta) || input.key.toLowerCase() !== 'w') return;
    event.preventDefault();
    win.close();
  });
  win.loadURL(String(rawUrl)).catch(() => {
    if (!win.isDestroyed()) win.close();
  });
  return win;
}

ipcMain.handle('web-login:open', (event, rawUrl, options) => {
  if (!mainWindow || event.sender !== mainWindow.webContents) {
    return { ok: false, error: 'unexpected-sender' };
  }
  if (!isInAppUrl(rawUrl)) {
    return { ok: false, error: 'untrusted-url' };
  }
  const win = openInAppWindow(rawUrl, {
    title: typeof options?.title === 'string' ? options.title : '登录',
    size: options?.size === 'page' ? 'page' : 'login',
  });
  return win ? { ok: true } : { ok: false, error: 'untrusted-url' };
});

ipcMain.handle('web-login:close', (event) => {
  if (!mainWindow || event.sender !== mainWindow.webContents) return false;
  closeWebLoginWindow();
  return true;
});

/**
 * 打开内置的 WorkBuddy 网页版。登录态由独立分区保有，下次打开还在；
 * 用户在网页里手动做活动，和我们活动页的接口执行互不影响。
 */
ipcMain.handle('web-login:open-app', (event) => {
  if (!mainWindow || event.sender !== mainWindow.webContents) {
    return { ok: false, error: 'unexpected-sender' };
  }

  const win = openInAppWindow(WEB_APP_URL, {
    title: 'WorkBuddy 网页版',
    size: 'app',
    // 网页版要保留登录态，所以用固定分区。
    partition: 'persist:chaierww-web-app',
  });
  return win ? { ok: true } : { ok: false, error: 'untrusted-url' };
});

// ---------------------------------------------------------------------------
// 应用生命周期
// ---------------------------------------------------------------------------
app.whenReady().then(async () => {
  Menu.setApplicationMenu(null); // 隐藏菜单栏（autoHideMenuBar 之外的兜底）

  startBackend();
  const ok = await waitForBackend();
  if (!ok) {
    dialog.showErrorBox(
      'chaierww',
      '后端服务启动超时，请确认环境正常后重试。'
    );
  }

  // 先清掉上一次版本的 HTTP 缓存再建窗口：否则加载到的仍是旧 index.html
  // 与旧 assets，界面会和安装包里的产物对不上。
  await clearCacheOnUpgrade();

  installFrontendProtocol();
  createWindow();
  loadUpdatePrefs(); // 必须在 setupAutoUpdater 之前：那里要读 autoCheck 决定是否定时检查
  setupAutoUpdater();
  app.on('activate', () => {
    if (BrowserWindow.getAllWindows().length === 0) createWindow();
    else showWindow();
  });
});

app.on('before-quit', () => {
  quitting = true;
  // 关窗即退出，close 与 before-quit 都会走到；这里补存一次，
  // 让「关窗口」和「菜单退出」两种退出都把窗口状态落盘。
  saveWindowState();
  closeWebLoginWindow();
});

app.on('will-quit', () => {
  // 全局快捷键必须在退出时显式注销，否则换一个安装位置重开时可能残留。
  globalShortcut.unregisterAll();
  // 定时器不清掉的话，退出前那段延迟里计时还在跑，可能在拆后端的同时去查更新。
  if (autoCheckTimer) {
    clearTimeout(autoCheckTimer);
    autoCheckTimer = null;
  }
  clearDownloadRetry();
  stopBackend();
});

// 关掉最后一个窗口就是退出（连带回收后端）：没有托盘常驻，也就不存在
// 「窗口关了进程还在」这种状态。
app.on('window-all-closed', () => {
  quitting = true;
  app.quit();
});
