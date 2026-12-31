#!/usr/bin/env bash
# chaierww 源码部署一键升级（Linux 服务器 / 宝塔 / Supervisor / systemd 通用）
#
# 用法：
#   ./update-linux.sh               升到 origin/main 最新
#   ./update-linux.sh v2.10.0       升到指定 tag
#   ./update-linux.sh --skip-web    前端产物自己传，跳过 npm 构建
#   ./update-linux.sh --rollback    退回上一次成功升级前的提交
#   ./update-linux.sh --no-restart  只更新文件，不重启
#
# 顺序：备份数据 → 切代码 → 装依赖 → 重建前端 → 重启 → 健康检查。
# 用 root 或该服务的运行用户（通常是 www）执行都行；脚本会按运行用户身份操作文件，
# 避免 .venv / web/dist 里混进 root 属主导致服务写不进去。

set -euo pipefail

APP_DIR="${APP_DIR:-/www/wwwroot/workbuddy-trae-assist}"
TARGET="origin/main"
SKIP_WEB=0
NO_RESTART=0
MODE=update

while [ $# -gt 0 ]; do
  case "$1" in
    --skip-web) SKIP_WEB=1 ;;
    --no-restart) NO_RESTART=1 ;;
    --rollback) MODE=rollback ;;
    -h|--help) sed -n '2,14p' "$0"; exit 0 ;;
    *) TARGET="$1" ;;
  esac
  shift
done

info() { printf '\033[36m[更新]\033[0m %s\n' "$*"; }
ok()   { printf '\033[32m[完成]\033[0m %s\n' "$*"; }
warn() { printf '\033[33m[注意]\033[0m %s\n' "$*"; }
die()  { printf '\033[31m[失败]\033[0m %s\n' "$*" >&2; exit 1; }

[ -d "$APP_DIR/.git" ] || die "找不到仓库：$APP_DIR（用 APP_DIR=/path 指定）"
[ -x "$APP_DIR/.venv/bin/python" ] || die "找不到 .venv，先跑 scripts/install-linux.sh"

# ---- 从正在跑的进程身上读运行用户、端口、数据目录，比猜配置可靠 ----
PID="$(pgrep -f "$APP_DIR/.venv/bin/chaierww" | head -n1 || true)"
APP_USER="${APP_USER:-}"
if [ -z "$APP_USER" ]; then
  if [ -n "$PID" ]; then
    APP_USER="$(ps -o user= -p "$PID" | tr -d ' ')"
  else
    APP_USER="www"
  fi
fi

PORT=57910
DATA_DIR=""
if [ -n "$PID" ] && [ -r "/proc/$PID/environ" ]; then
  PORT="$(tr '\0' '\n' < "/proc/$PID/environ" | sed -n 's/^CHAIERWW_PORT=//p' | head -n1)"
  DATA_DIR="$(tr '\0' '\n' < "/proc/$PID/environ" | sed -n 's/^CHAIERWW_HOME=//p' | head -n1)"
fi
[ -n "$PORT" ] || PORT=57910
if [ -z "$DATA_DIR" ]; then
  HOME_DIR="$(getent passwd "$APP_USER" 2>/dev/null | cut -d: -f6 || true)"
  DATA_DIR="${HOME_DIR:-/home/$APP_USER}/.chaierww"
fi

info "项目 $APP_DIR"
info "运行用户 $APP_USER · 端口 $PORT · 数据 $DATA_DIR"

run_as() {
  if [ "$(id -un)" = "$APP_USER" ]; then
    ( cd "$APP_DIR" && bash -c "$1" )
  else
    sudo -u "$APP_USER" -H /bin/bash -c "cd '$APP_DIR' && $1"
  fi
}

dirty="$(run_as 'git status --porcelain' || true)"
[ -z "$dirty" ] || die "仓库有未提交的改动，先 git stash 或手工处理后重跑：
$dirty"

run_as 'git fetch --tags --prune' >/dev/null

if [ "$MODE" = rollback ]; then
  NEW_HEAD="$(cat "$DATA_DIR/.chaierww-last-good-head" 2>/dev/null || true)"
  [ -n "$NEW_HEAD" ] || die "没有可回滚的记录（$DATA_DIR/.chaierww-last-good-head）"
  info "回滚到 $NEW_HEAD"
else
  NEW_HEAD="$(run_as "git rev-parse --verify '$TARGET^{commit}'")"
fi
OLD_HEAD="$(run_as 'git rev-parse HEAD')"

if [ "$OLD_HEAD" = "$NEW_HEAD" ]; then
  warn "代码已经是 $NEW_HEAD（$TARGET），只做依赖、前端与重启"
fi

if [ "$MODE" = update ]; then
  TS="$(date +%Y%m%d-%H%M%S)"
  BACKUP="$DATA_DIR.bak-$TS"
  if [ -d "$DATA_DIR" ]; then
    info "备份数据到 $BACKUP"
    cp -a "$DATA_DIR" "$BACKUP" 2>/dev/null || sudo cp -a "$DATA_DIR" "$BACKUP"
    # 只留最近三份，别把磁盘堆满
    ls -1dt "$DATA_DIR".bak-* 2>/dev/null | tail -n +4 | xargs -r rm -rf || true
  fi
fi

info "切换代码到 $NEW_HEAD"
BRANCH="$(run_as 'git rev-parse --abbrev-ref HEAD')"
if [ "$MODE" = rollback ] || [ "$BRANCH" = HEAD ]; then
  run_as "git checkout -q --detach '$NEW_HEAD'"
else
  run_as "git merge --ff-only '$NEW_HEAD'" || die "无法快进合并（本地与远端分叉），手工处理后再跑"
fi

info "安装后端依赖"
run_as '.venv/bin/pip install -e . --disable-pip-version-check -q'

if [ "$SKIP_WEB" = 1 ]; then
  warn "跳过前端构建（--skip-web），确认 web/dist 已经是新版本"
else
  NODE="$(run_as 'command -v node >/dev/null 2>&1 && node -p process.versions.node || echo none')"
  NEED="20.19.0"
  if [ "$NODE" = none ]; then
    warn "服务器没有 Node，跳过前端构建：请在本地 npm run build，然后把 web/dist 上传覆盖"
  elif [ "$(printf '%s\n%s\n' "$NEED" "$NODE" | sort -V | head -n1)" != "$NEED" ]; then
    warn "Node $NODE 低于 vite 7 要求的 $NEED+，跳过构建：请本地构建后上传 web/dist"
  else
    info "构建前端（Node $NODE）"
    run_as 'cd web && npm ci --no-audit --no-fund && npm run build'
  fi
fi

if [ "$NO_RESTART" = 1 ]; then
  warn "跳过重启（--no-restart），记得手工重启服务"
else
  if command -v supervisorctl >/dev/null 2>&1 && supervisorctl status 2>/dev/null | awk '{print $1}' | grep -qx chaierww; then
    info "通过 Supervisor 重启"
    supervisorctl restart chaierww
  elif systemctl cat chaierww.service >/dev/null 2>&1; then
    info "通过 systemd 重启"
    systemctl restart chaierww
  elif sudo -u "$APP_USER" -H XDG_RUNTIME_DIR="/run/user/$(id -u "$APP_USER")" systemctl --user cat chaierww.service >/dev/null 2>&1; then
    info "通过 systemd --user 重启"
    sudo -u "$APP_USER" -H XDG_RUNTIME_DIR="/run/user/$(id -u "$APP_USER")" systemctl --user restart chaierww
  else
    info "按裸进程重启（kill + nohup）"
    # 重新取一次 PID：脚本跑到这里时进程可能已经被别的东西重启过
    PID="$(pgrep -f "$APP_DIR/.venv/bin/chaierww" | head -n1 || true)"
    if [ -n "$PID" ]; then
      kill "$PID" 2>/dev/null || true
      for _ in $(seq 1 20); do
        kill -0 "$PID" 2>/dev/null || break
        sleep 0.5
      done
    fi
    run_as "mkdir -p '$DATA_DIR/logs' && nohup .venv/bin/chaierww >> '$DATA_DIR/logs/console.log' 2>&1 &"
  fi

  info "等待 http://127.0.0.1:$PORT/ 起来"
  UP=0
  for _ in $(seq 1 30); do
    if command -v curl >/dev/null 2>&1; then
      CODE="$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:$PORT/" 2>/dev/null || true)"
      # 只提供 API 的部署根路径会是 404，同样算服务起来了
      case "$CODE" in
        2*|3*|404) UP=1; break ;;
      esac
    else
      # 没 curl 就退回看进程：能拉到进程算起来了
      if pgrep -f "$APP_DIR/.venv/bin/chaierww" >/dev/null 2>&1; then UP=1; break; fi
    fi
    sleep 1
  done
  [ "$UP" = 1 ] || die "服务没起来，先看日志：journalctl -u chaierww -n 50 或 $DATA_DIR/logs/console.log；回滚用 $0 --rollback"
  ok "服务已响应"

  # 只确认「有东西在响应」不够：旧进程没被杀掉时，新进程会因端口占用直接退出，
  # 健康检查打到的还是旧进程 —— 脚本一片绿，界面却还是旧版本。这里直接比对版本。
  WANT="$(run_as 'git describe --tags --always' | sed 's/^v//')"
  GOT="$(curl -s "http://127.0.0.1:$PORT/api/health" 2>/dev/null | sed -n 's/.*"version":"\([^"]*\)".*/\1/p')"
  if [ -n "$WANT" ] && [ -n "$GOT" ] && [ "$WANT" != "$GOT" ]; then
    OWNER="$(ss -lntp 2>/dev/null | awk -v p=":$PORT" 'index($4, p) {print; exit}')"
    die "跑起来的仍是旧进程：接口报 $GOT，代码是 $WANT。
多半是旧进程没被杀掉（启动命令与 pgrep 匹配不上），新进程绑端口失败后退出。
先看清谁占着端口：ss -lntp | grep $PORT → kill 那个 PID 后再启动；
容器部署要重建镜像（宿主机 git 更新不影响容器内进程）。
端口占用：$OWNER"
  fi
  ok "接口版本 $GOT 与代码 $WANT 一致"
fi

if [ "$MODE" = update ]; then
  run_as "mkdir -p '$DATA_DIR' && printf '%s\n' '$OLD_HEAD' > '$DATA_DIR/.chaierww-last-good-head'" || true
fi

ok "当前版本 $(run_as 'git describe --tags --always' || true)"
ok "浏览器 Ctrl+Shift+R 强刷；设置 → 关于 应显示新版本"
