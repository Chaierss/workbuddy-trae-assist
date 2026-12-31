from __future__ import annotations

import asyncio
import logging
import os
import socket
import threading
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from chaierww import __version__
from chaierww.api.diagnostics import router as diagnostics_router
from chaierww.api.docs import build_docs_router
from chaierww.api.gateway import api_router as gateway_api_router
from chaierww.api.gateway import build_gateway_app, refresh_catalog
from chaierww.api.gateway import v1_router as gateway_v1_router
from chaierww.api.guard import (
    build_auth_router,
    install_api_guard,
    install_security_headers,
)
from chaierww.api.logs import build_logs_router
from chaierww.api.remote import router as remote_router
from chaierww.api.routes import router
from chaierww.api.swagger import mount_swagger
from chaierww.config import Settings, default_home, load_settings
from chaierww.domain.account_purge import AccountPurger
from chaierww.domain.accounts.dedupe import AccountDuplicates
from chaierww.domain.accounts.models import CredentialState
from chaierww.domain.accounts.repository import AccountRepository
from chaierww.domain.accounts.service import AccountService
from chaierww.domain.activities import ActivitiesService, validate_official_catalog
from chaierww.domain.auto_backup import AutoBackupRunner
from chaierww.domain.backup import BackupService
from chaierww.domain.client_settings import ClientSettingsService, default_settings_file
from chaierww.domain.compat import CompatService
from chaierww.domain.credential_lifecycle import (
    MODE_DUE,
    CredentialLifecycleService,
    expiry_text,
)
from chaierww.domain.credits import CreditsService
from chaierww.domain.gateway import CatalogRefresher, GatewayRuntime, GatewayStore
from chaierww.domain.gateway_relay import GatewayRelay
from chaierww.domain.health_center import HealthCenterService
from chaierww.domain.isolation import IsolationService
from chaierww.domain.login_health import LoginProbeService
from chaierww.domain.metrics import MetricsStore
from chaierww.domain.oauth import build_oauth
from chaierww.domain.pool_checkup import PoolCheckupService
from chaierww.domain.pool_health import PoolHealthService
from chaierww.domain.pool_refresh import PoolRefreshService
from chaierww.domain.preferences import PreferencesStore
from chaierww.domain.quota_guard import (
    DEFAULT_SCOPE,
    EMPTY_MINUTES,
    QuotaAccount,
    QuotaRunner,
    QuotaService,
    QuotaSnapshot,
    QuotaStore,
)
from chaierww.domain.remote import RemoteStore, RemoteSyncService, RemoteSyncWorker
from chaierww.domain.restore import apply_pending_restore
from chaierww.domain.rotation import Candidate as RotationCandidate
from chaierww.domain.rotation import (
    RotationRunner,
    RotationService,
    RotationSnapshot,
    RotationStore,
)
from chaierww.domain.scheduler import Scheduler
from chaierww.domain.scopes import all_scopes
from chaierww.domain.stability import StabilityService
from chaierww.domain.switching import SwitchEngine, build_adapters, encode_payload
from chaierww.domain.sync import SyncEngine
from chaierww.domain.sync.engine import conversation_supported
from chaierww.domain.sync.repository import SyncRepository
from chaierww.domain.trae_oauth import build_trae_oauth
from chaierww.domain.usage import UsageService
from chaierww.domain.wb_tasks import GrowthTaskRunner
from chaierww.infra.crash import (
    install_excepthooks,
    install_exception_handler,
    install_request_id,
)
from chaierww.infra.db import checkpoint, open_database
from chaierww.infra.parent_watch import watch_parent
from chaierww.infra.secrets import default_box
from chaierww.infra.startup import clear_startup_error, write_startup_error
from chaierww.logging_setup import setup_logging


def create_app(settings: Settings | None = None) -> FastAPI:
    resolved = settings or load_settings()
    resolved.ensure_dirs()
    logger = setup_logging(resolved.logs_dir)

    # 目录校验只告警、不阻断启动：单个活动文案写错不该让用户打不开应用。
    # CI 与 scripts/check_activity_catalog.py 用的是同一份校验，会在合并前拦住。
    try:
        validate_official_catalog()
    except ValueError as exc:
        logger.warning("官方活动目录校验未通过：%s", exc)

    # 原地恢复必须在打开数据库之前执行：覆盖 .db 时不能有活动连接。
    restore_result = apply_pending_restore(resolved.home)
    if restore_result is not None:
        if restore_result.get("ok"):
            logger.warning("已完成全局备份恢复：%s", restore_result.get("snapshotId"))
        else:
            logger.error("全局备份恢复失败：%s", restore_result.get("error"))

    conn = open_database(
        resolved.db_path, backup_dir=resolved.pre_migrate_dir
    )
    box = default_box()
    repository = AccountRepository(conn, box)
    # 远程同步：两台机器只交换号池名册（谁拥有哪些号），不交换任何凭据。
    # 仓储只在号池结构变化时喊一声，具体推什么由同步服务决定 —— 仓储不认识同步协议。
    remote_store = RemoteStore(conn, box, repository.lock)
    remote = RemoteSyncService(repository, remote_store, host_name=socket.gethostname())
    remote_worker = RemoteSyncWorker(remote)
    repository.set_change_listener(remote.on_local_change)
    sync_repository = SyncRepository(conn, repository.lock)
    # 合并重复条目时同步缓存要跟着走，所以同步仓储必须先于账号服务构造。
    accounts = AccountService(repository, sync=sync_repository)
    backups = BackupService(conn, resolved.backups_dir, lock=repository.lock)
    adapters = build_adapters()
    # 上游兼容雷达：只读客户端版本与登录态结构指纹，不依赖号池里有没有账号。
    compat = CompatService(conn, adapters, lock=repository.lock)
    # 登录健康：只读探测，和续期分开跑；结果落在 accounts.login_state。
    login_probes = LoginProbeService(repository, adapters)
    sync_engine = SyncEngine(repository, sync_repository, resolved.home, adapters)
    preferences = PreferencesStore(resolved.home)
    metrics = MetricsStore(resolved.home)
    engine = SwitchEngine(
        repository,
        backups,
        adapters,
        conn,
        keep_snapshots=resolved.snapshot_keep,
        sync=sync_engine,
        # 记「第一次成功换号」的时间：本地漏斗只用它算激活与 TTFV。
        on_success=lambda _scope, _account_id: preferences.mark_first_switch(),
    )
    # 额度网关：配置/Key/日志落盘，真正的转发由 gateway_relay + api/gateway 完成。
    # 选号器同时接两个只读数据源：排除集（持久化）与积分缓存（判断「积分耗尽」）。
    gateway = GatewayStore(resolved.home)
    # 网关自动隔离：连续 401/403 才触发，只影响网关候选，不影响切号与数据。
    isolation = IsolationService(conn, preferences, lock=repository.lock)
    # 合并同号条目时，网关的排除 / 指定偏好与隔离台账要跟着号走。
    # 这两个服务建得比账号服务晚，所以用注册的方式反着接回来。
    accounts.add_associate(gateway)
    accounts.add_associate(isolation)
    # 每次查到新余额就记一笔快照：用量预测靠它算「每天掉多少积分」。
    credits = CreditsService(repository, on_snapshot=gateway.record_credit_snapshot)

    def _pool_on_failure(account_id: str, reason: str, seconds: int | None) -> None:
        """把转发器的连续失败升级成落盘的持久排除。

        秒数为 ``None`` = 永久（凭据不可解密）；否则到点自动复活。
        """
        minutes = None if seconds is None else max(1, int(seconds // 60))
        gateway.exclude(account_id, reason=reason, minutes=minutes)

    def _pool_on_success(account_id: str) -> None:
        """成功一次即清除自动排除；人工排除必须由用户自己恢复。"""
        entry = gateway.exclusion(account_id)
        if entry is not None and entry.get("reason") != "manual":
            gateway.include(account_id)
        # 成功一次也说明账号没坏：隔离计数清零。
        isolation.record_success(account_id)

    #: 网关 401 触发的凭据自救：同一号 10 分钟内只跑一次，避免抖动时连环打上游。
    auth_recheck_at: dict[str, float] = {}

    def _pool_on_auth_failure(account_id: str, status: int) -> None:
        """网关 401：照常隔离，同时在后台做一次「收凭据 → 只读复检 → 强制续期」。

        以前网关只隔离不续期，令牌被上游吊销后会一直 401，直到凭据自然到期（JWT 里
        可能还写着几十天后）或人工重登 —— 用户看到的就是「号老掉、天天掉」。
        续期成功会把隔离清掉，号自己回到池子里；救不回来才停在需重登。
        """
        isolation.record_failure(account_id, status)
        now = time.monotonic()
        last = auth_recheck_at.get(account_id)
        if last is not None and now - last < 600:
            return
        auth_recheck_at[account_id] = now

        def _recheck() -> None:
            try:
                account = repository.get(account_id)
            except Exception:  # noqa: BLE001 - 号码可能刚被删掉
                logger.debug("401 自救时读账号失败：%s", account_id, exc_info=True)
                return
            if account is None:
                return
            try:
                # 只读复检，不在这里判死/续期：网关 401 也可能来自上游对同出口的
                # 成批风控（真机上整池同时 401、一小时后照样 200），定性交给凭据巡检。
                outcome = lifecycle.verify_after_auth_failure(account, apply=False)
            except Exception:  # noqa: BLE001 - 自救失败不影响本次转发
                logger.exception("401 后凭据自救异常：%s", account_id)
                return
            if str(outcome.get("state") or "") in ("valid", "expiring", "refreshed"):
                isolation.record_success(account_id)

        threading.Thread(target=_recheck, name="gateway-auth-recheck", daemon=True).start()

    gateway_relay = GatewayRelay(
        repository,
        excluded=lambda: gateway.excluded_accounts() | isolation.active_ids(),
        credits=credits.cached,
        on_failure=_pool_on_failure,
        on_success=_pool_on_success,
        on_auth_failure=_pool_on_auth_failure,
    )
    gateway_runtime = GatewayRuntime(gateway)
    # 号池供给：纯本地聚合（登录态 / 到期 / 熔断 / 冷却 / 积分账本 / 网关日志）。
    pool_health = PoolHealthService(
        repository,
        gateway,
        relay=gateway_relay,
        preferences=preferences,
        isolation=isolation,
    )
    # 账号稳定度：只看本地已落盘的切换 / 登录 / 续期 / 网关记录。
    stability = StabilityService(
        repository,
        gateway,
        conn,
        scopes=tuple(item.key for item in all_scopes() if item.implemented),
        lock=repository.lock,
    )

    activities = ActivitiesService(repository, growth_runner=GrowthTaskRunner())

    def reconcile_client_credential(targets: list[Any]) -> None:
        """巡检前把「当前客户端登录的账号」的最新会话收回号池。

        客户端会自行刷新并轮换 refreshToken，两次切号之间号池那份就会变成死账。
        这里以客户端为准做一次单向同步，逐个平台处理 ``targets`` 里的号；
        读不到 / 解析失败 / 账号不匹配一律静默跳过，绝不阻断巡检。
        """
        wanted = {item.id for item in targets}
        for scope_key, adapter in adapters.items():
            try:
                uid = engine.current_uid(scope_key)
                if not uid:
                    continue
                account = repository.get_by_external(scope_key, uid)
                if account is None or account.is_deleted:
                    continue
                if account.id not in wanted:
                    repository.record_reconcile(account.id, "不在本次巡检范围")
                    continue
                kind, current = repository.credential_record(account.id)
                if current.get("format") == "oauth-token":
                    syncer = getattr(adapter, "sync_oauth_credential", None)
                    fresh = syncer(uid, current) if syncer else None
                else:
                    imported = adapter.import_current()
                    if imported.external_id != uid:
                        repository.record_reconcile(account.id, "客户端账号不匹配")
                        continue
                    fresh = encode_payload(imported.payload)
                if fresh is None or fresh == current:
                    repository.record_reconcile(account.id, "无需更新")
                    continue
                repository.replace_credential(
                    account.id,
                    credential=fresh,
                    kind=kind,
                    expires_at=expiry_text(kind, fresh),
                )
                lifecycle.invalidate(account.id)
                repository.record_reconcile(account.id, "已更新")
                logger.info(
                    "巡检前已对账客户端凭据：%s（%s / %s）",
                    account.id,
                    account.display_name,
                    scope_key,
                )
            except Exception:  # noqa: BLE001 - 对账是增益，任何失败都不该影响巡检
                logger.debug("巡检前客户端凭据对账跳过：%s", scope_key, exc_info=True)

    # 凭据生命周期：过期判断 / 续期 / 验活。路由与计划任务共用同一实例，
    # 这样手动点的「验活」结果与定时巡检的结论不会各说各话（缓存也才生效）。
    lifecycle = CredentialLifecycleService(
        repository, reconcile=reconcile_client_credential
    )
    # 活动遇 401 时先复检再定性：复用巡检同一份复检逻辑，避免号池被瞬时 401 打红。
    activities.attach_lifecycle(lifecycle)

    def scheduled_accounts(account_ids: tuple[str, ...]) -> list[Any]:
        implemented = [scope.key for scope in all_scopes() if scope.implemented]
        found = accounts.list_merged(implemented)
        if account_ids:
            wanted = set(account_ids)
            found = [item for item in found if item.id in wanted]
        return found

    def _report_meta(report: dict[str, Any]) -> dict[str, int]:
        """把活动执行报告压成概览能判定的数字（只报数字等于没报）。"""
        summary = report.get("summary", {}) or {}
        return {
            "ok": int(summary.get("ok", 0)),
            "skipped": int(summary.get("skipped", 0)),
            "failed": int(summary.get("failed", 0)),
            "retried": int(summary.get("retried", 0)),
            # 只有「可重试的失败」才值得当日补跑；业务拒绝补跑还是拒绝。
            "retryable": int(summary.get("retryable", 0)),
            # 今天真正做完的项数（跳过里的 done），概览用它判断有没有成效。
            "done": int(summary.get("skip.done", 0)),
        }

    # 调度器的执行体在这里定义，但健康中心要等调度器创建后才能注入（它自己也要用
    # 调度器重试任务）。用一个持有器延后绑定，避免闭包引用未赋值的局部变量。
    runtime: dict[str, Any] = {}

    def run_scheduled(
        key: str, account_ids: tuple[str, ...], activity_keys: tuple[str, ...]
    ) -> str | tuple[str, dict[str, Any]]:
        """计划任务的执行体：调度器只问「什么时候跑」，这里回答「跑什么」。

        ``activity_keys`` 是任务里配置的活动白名单；空 = 全部活动。
        返回值可以是纯文本，也可以是 ``(文本, 结构化结论)`` —— 后者进入
        ``history[].meta``，供概览判断「这次到底失败了几个号」。
        """
        targets = scheduled_accounts(account_ids)
        if key == "upstream_watch":
            # 只读探测客户端版本与登录态结构；号池为空也该照跑，所以放在空池判断之前。
            payload = compat.probe()
            changed = payload.get("changed") or []
            if changed:
                return (
                    f"上游结构待确认兼容：{', '.join(changed)}",
                    {"ok": 0, "skipped": 0, "failed": 0, "changed": len(changed)},
                )
            return "上游结构未变化", {"ok": 1, "skipped": 0, "failed": 0, "changed": 0}
        if key == "health_auto":
            service = runtime.get("health")
            if service is None:
                return "健康中心尚未就绪，本轮跳过", {
                    "ok": 0,
                    "skipped": 0,
                    "failed": 0,
                }
            # 开关在常规设置里；任务本身默认在跑，两个开关都没开时只留一行说明。
            outcome = service.auto_dispose()
            if not outcome.get("enabled"):
                return "自动处置未开启，本轮不执行", {
                    "ok": 1,
                    "skipped": 0,
                    "failed": 0,
                }
            return (
                f"自动续期 {outcome.get('refreshed', 0)} 个号，"
                f"补跑 {outcome.get('rerunPairs', 0)} 项活动",
                {"ok": 1, "skipped": 0, "failed": 0},
            )
        if key == "pool_supply":
            # 纯本地聚合，不打上游；告警是否展示由前端按现状实时计算。
            health = pool_health.health()
            alerts = health.get("alerts") or []
            if alerts:
                # 供给不足不是「任务失败」：任务本身跑成功了，告警由概览实时展示。
                return (
                    "；".join(str(item.get("message") or "") for item in alerts),
                    {"ok": 1, "skipped": 0, "failed": 0},
                )
            days = health.get("creditsDays")
            stock = "未知" if days is None else f"{days:g} 天"
            return (
                f"号池供给正常：健康 {health.get('healthyAccounts', 0)} 个，库存 {stock}",
                {"ok": 1, "skipped": 0, "failed": 0},
            )
        if not targets:
            return "号池里没有可用账号，本轮跳过", {"ok": 0, "skipped": 0, "failed": 0}
        keys = set(activity_keys) or None
        if key == "session_sync":
            # 只读采集：客户端运行中也安全，因此无需等待退出。只采「当前登录的那个号」，
            # 其余账号没有客户端数据可读，采了也是空跑。
            if not preferences.load().session_sync_enabled:
                return "会话同步已在设置中关闭，本轮跳过", {
                    "ok": 0,
                    "skipped": 0,
                    "failed": 0,
                }
            lines: list[str] = []
            failed = 0
            for scope_key in ("workbuddy-cn", "trae-cn"):
                adapter = adapters.get(scope_key)
                if adapter is None:
                    continue
                # 能力边界先于登录态判断：没有本地会话库的平台，登录谁都不会同步，
                # 说成「未登录或未导入」会让用户白跑一趟去扫码。
                if not conversation_supported(scope_key):
                    lines.append(f"{scope_key}：该平台没有本地会话库，不支持会话同步")
                    continue
                # 服务器部署没有本机客户端：说清楚是「没有」而不是「没登录」，
                # 否则用户会以为要去服务器上扫码登录。
                try:
                    installed = adapter.detect().installed
                except Exception:  # noqa: BLE001 - 探测失败按「有客户端」处理，交给下一步判定
                    installed = True
                if not installed:
                    lines.append(f"{scope_key}：本机未安装客户端，跳过")
                    continue
                uid = engine.current_uid(scope_key)
                account = repository.get_by_external(scope_key, uid) if uid else None
                if account is None:
                    if uid:
                        # 客户端登着一个没入池的号：这不是没登录，得说清是哪一种，
                        # 否则用户会反复扫码却始终对不上。
                        lines.append(
                            f"{scope_key}：客户端登录的账号不在号池（{uid}），跳过"
                        )
                    else:
                        lines.append(f"{scope_key}：客户端当前未登录，跳过")
                    continue
                if account.is_deleted:
                    # 客户端还登着一个已经进回收站的号：跳过即可，不该让整轮同步报异常。
                    lines.append(f"{scope_key}：客户端登录的是回收站里的号，跳过")
                    continue
                report = sync_engine.capture(scope_key, account.id)
                if report.state == "failed":
                    failed += 1
                lines.append(
                    f"{scope_key}：{report.state}，镜像 {report.counts.get('captured', 0)} 条"
                )
            return "；".join(lines) or "没有可同步的账号", {
                # 采集真的失败（会话库读不到）不能报成「正常」，否则计划任务日志
                # 与号池状态会各说各话，也不会触发当日补跑。
                "ok": 1 if not failed else 0,
                "skipped": 0,
                "failed": failed,
                "retryable": failed,
            }
        if key == "credential_refresh":
            # 巡检前先对账客户端当前登录的号，再按提前窗口续期；大部分轮次是空跑。
            results = lifecycle.sweep(targets, mode=MODE_DUE)
            return lifecycle.describe(results, MODE_DUE), lifecycle.summary(results)
        if key == "keepalive":
            # 保活 = 逐账号发一次已鉴权探测（顺带刷新活动缓存），确认登录态仍有效。
            detected = activities.detect(targets, force=True)
            healthy = sum(1 for item in detected if item.detectable)
            return (
                f"保活探测 {len(targets)} 个账号，{healthy} 个正常",
                {"ok": healthy, "skipped": 0, "failed": len(targets) - healthy},
            )
        if key == "checkin":
            # 签到是纯读 + 一次幂等写；失败只重试「网络异常 / 5xx / 网关 444、429 / 9074」的号，
            # 401/403 与业务拒绝不会重试。「全部活动」有更多写动作，保持不重试。
            report = activities.run(
                targets, include_growth=False, retry_failed=True, keys=keys
            )
        elif key in ("travel_depart", "travel_claim"):
            # 派猫猫旅行拆成两个独立动作：早上派、下午领。两者互不挤占，
            # 同一天能各成功一次 —— 以前挤在一个函数里，一次执行只能做其中一件。
            wanted = "workbuddy.travel"
            if keys is not None and wanted not in keys:
                return "本任务未勾选「派猫猫旅行」，本轮跳过", {
                    "ok": 0,
                    "skipped": 0,
                    "failed": 0,
                }
            report = activities.run_travel_stage(
                targets, stage="depart" if key == "travel_depart" else "claim"
            )
        else:
            report = activities.run(targets, keys=keys)
        summary = report.get("summary", {})
        line = (
            f"账号 {len(targets)} 个：成功 {summary.get('ok', 0)}，"
            f"跳过 {summary.get('skipped', 0)}，失败 {summary.get('failed', 0)}"
        )
        retried = summary.get("retried", 0)
        if retried:
            line += f"，重试 {retried} 个账号（其中 {summary.get('retryOk', 0)} 项转为成功）"
        done = int(summary.get("skip.done", 0))
        if done:
            line += f"，已完成 {done} 项"
        # 只报数字等于没报 —— 把失败原因按出现次数归并进来，日志才能自己解释自己。
        reasons: dict[str, int] = {}
        for item in report.get("results", []):
            if item.get("status") == "failed":
                message = str(item.get("message") or "未知原因")
                reasons[message] = reasons.get(message, 0) + 1
        if reasons:
            brief = "；".join(
                f"{message}×{count}" if count > 1 else message
                for message, count in list(reasons.items())[:2]
            )
            line += f"（{brief}）"
        return line, _report_meta(report)

    # 客户端「刚退出」这个边沿没有定时点：调度器每 30 秒心跳一次，这里对比
    # 上轮/本轮运行状态，捕捉「运行中 → 未运行」的瞬间补一次只读采集。
    last_running: dict[str, bool] = {}

    def sync_tick() -> None:
        if not preferences.load().session_sync_enabled:
            return
        for scope_key, adapter in adapters.items():
            try:
                running = bool(adapter.is_running())
            except Exception:  # noqa: BLE001 - 探测失败当作没发生，下轮再试
                continue
            previous = last_running.get(scope_key)
            last_running[scope_key] = running
            if previous is not True or running:
                continue
            uid = engine.current_uid(scope_key)
            account = repository.get_by_external(scope_key, uid) if uid else None
            # 客户端可能还登着已进回收站的号：与计划任务路径同口径跳过，
            # 否则每次客户端退出都会打一条「采集会话失败」的假异常。
            if account is None or account.is_deleted:
                continue
            try:
                sync_engine.capture(scope_key, account.id, record_job=False)
            except Exception:  # noqa: BLE001 - 后台心跳绝不影响主流程
                logger.exception("客户端退出后采集会话失败：%s", scope_key)

    scheduler = Scheduler(resolved.home, executor=run_scheduled, tick_hook=sync_tick)
    # 健康中心：把兼容 / 登录 / 供给 / 活动 / 计划任务的异常收成一条可处置事件流。
    # 动作仍复用上面的服务实例，避免出现第二套续期或第二套重跑逻辑。
    runtime["health"] = HealthCenterService(
        conn,
        repository,
        compat=compat,
        pool_health=pool_health,
        login_probes=login_probes,
        lifecycle=lifecycle,
        activities=activities,
        scheduler=scheduler,
        isolation=isolation,
        preferences=preferences,
        scopes=tuple(item.key for item in all_scopes() if item.implemented),
        lock=repository.lock,
    )
    # 号池同号探测：只读，按凭据别名归组，给体检与一键合并共用。
    duplicates = AccountDuplicates(repository, adapters)
    # 健康事件按账号 id + dedupe_key 存：合并后要把未解决事件改挂到保留账号。
    accounts.add_associate(runtime["health"])
    # 号池一键体检：只做一次快照 + 可选安全修复，不产出推荐。
    pool_checkup = PoolCheckupService(
        login_probes=login_probes,
        lifecycle=lifecycle,
        pool_health=pool_health,
        isolation=isolation,
        health=runtime["health"],
        dedupe=duplicates,
    )
    # 积分到期自动轮换（默认关闭，设置里手动开）：判定走 `domain/rotation.py`，
    # 这里只提供两个回调 —— 取快照（账号库 + 积分 + 客户端状态）与执行切换。
    def rotation_snapshot(scope: str) -> RotationSnapshot:
        implemented = [item.key for item in all_scopes() if item.implemented]
        if scope not in implemented:
            return RotationSnapshot()
        pool = accounts.list_merged([scope])
        credits_info = credits.query_many(pool) if pool else {}
        candidates: list[RotationCandidate] = []
        current_account_id: str | None = None
        for account in pool:
            info = credits_info.get(account.id)
            reachable = bool(info is not None and info.available)
            candidates.append(
                RotationCandidate(
                    account_id=account.id,
                    display_name=account.display_name,
                    scope=account.scope,
                    # 查不到余额一律给 None（≠ 0），判定第 1 条据此排除该账号。
                    remaining=info.credits if reachable else None,
                    expires_at=info.expires_at if reachable else None,
                    available=reachable,
                    switchable=(
                        account.credential_state is not CredentialState.RELOGIN_REQUIRED
                    ),
                    last_used_at=account.last_used_at,
                )
            )
        adapter = adapters.get(scope)
        running = True  # 探测失败按「运行中」处理：宁可这一轮不切，也不误切。
        if adapter is not None:
            try:
                running = bool(adapter.is_running())
            except Exception:  # noqa: BLE001 - 探测失败不拖垮评估
                logger.warning("自动轮换：客户端运行状态探测失败，按「运行中」处理")
        current_uid = engine.current_uid(scope)
        if current_uid:
            found = next(
                (item for item in pool if item.external_id == current_uid), None
            )
            current_account_id = found.id if found is not None else None
        return RotationSnapshot(
            candidates=tuple(candidates),
            current_account_id=current_account_id,
            client_running=running,
        )

    def rotation_switch(scope: str, account_id: str) -> tuple[bool, str]:
        """执行一次轮换切换。数据迁移**沿用常规设置里的开关**（与手动切换完全一致），
        以免自动切换与手动切换在「迁不迁数据」上给出两套行为。"""
        prefs = preferences.load()
        report = engine.execute(
            scope,
            account_id,
            migrate_memory=prefs.migrate_memory,
            migrate_connectors=prefs.migrate_connectors,
            migrate_sessions=prefs.migrate_sessions,
            migrate_profile=prefs.migrate_profile,
            migrate_workspaces=prefs.migrate_workspaces,
        )
        if report.succeeded:
            return True, f"已切换（备份点 {report.snapshot_id or '无'}）"
        return False, f"切换未成功：{report.error or report.state}"

    # 轮换台账的存储实例要给两处用：轮换服务本身，以及永久删除账号时的关联清理。
    rotation_store = RotationStore(resolved.home)
    rotation = RotationService(
        rotation_store,
        snapshot=rotation_snapshot,
        switch=rotation_switch,
    )
    rotation_runner = RotationRunner(rotation)

    # 号池额度闭环：余额见底就出池，默认号耗尽时自动换到还有额度的号。
    # 与轮换共用「取快照 → 切换」两套回调，避免同一件事有两套判定。
    quota_store = QuotaStore(resolved.home)

    def quota_snapshot() -> QuotaSnapshot:
        implemented = [item.key for item in all_scopes() if item.implemented]
        pool = accounts.list_merged(implemented)
        try:
            infos = credits.query_many(pool) if pool else {}
        except Exception:  # noqa: BLE001 - 查不到余额按未知处理，不猜
            logger.exception("额度评估：查询余额失败，本轮按未知处理")
            infos = {}
        excluded = gateway.excluded_accounts()
        current_uid = engine.current_uid(DEFAULT_SCOPE)
        current_account_id = (
            next((item.id for item in pool if item.external_id == current_uid), None)
            if current_uid
            else None
        )
        rows: list[QuotaAccount] = []
        for account in pool:
            info = infos.get(account.id)
            rows.append(
                QuotaAccount(
                    account_id=account.id,
                    display_name=account.display_name,
                    scope=account.scope,
                    credits=info.credits if info is not None and info.available else None,
                    available=bool(info is not None and info.available),
                    switchable=(
                        account.scope == DEFAULT_SCOPE
                        and account.credential_state is not CredentialState.RELOGIN_REQUIRED
                    ),
                    excluded=account.id in excluded,
                    current=account.id == current_account_id,
                )
            )
        adapter = adapters.get(DEFAULT_SCOPE)
        running = True  # 探测失败按「运行中」处理：宁可这一轮不切，也不误切。
        if adapter is not None:
            try:
                running = bool(adapter.is_running())
            except Exception:  # noqa: BLE001 - 探测失败不拖垮评估
                logger.warning("额度评估：客户端运行状态探测失败，按「运行中」处理")
        return QuotaSnapshot(accounts=tuple(rows), client_running=running)

    quota = QuotaService(
        quota_store,
        snapshot=quota_snapshot,
        exclude=lambda account_id: gateway.exclude(
            account_id, reason="quota", minutes=EMPTY_MINUTES
        ),
        switch=rotation_switch,
    )
    quota_runner = QuotaRunner(quota)

    # 回收站「彻底删除」：删账号行之后，顺手清掉散在别处的引用
    # （网页版快照 / 网关账号池 / 轮换台账）。
    purger = AccountPurger(
        accounts,
        gateway=gateway,
        rotation=rotation_store,
        sync=sync_engine,
        isolation=isolation,
        health=runtime["health"],
    )

    # 模型目录自动刷新：间隔从配置现读（设置里一改就生效，0 = 不刷）。
    # 抓取复用 api/gateway 的 refresh_catalog（内部 asyncio.run，跑在自己的线程里）。
    catalog_refresher = CatalogRefresher(
        lambda: gateway.config().catalog_refresh_minutes,
        lambda: asyncio.run(refresh_catalog(gateway_relay)),
    )

    # 每日自动备份：开关从偏好现读；目标 = 每个已实现作用域的客户端数据目录。
    def auto_backup_targets() -> list[tuple[str, Path]]:
        items: list[tuple[str, Path]] = []
        for item in all_scopes():
            adapter = adapters.get(item.key)
            if item.implemented and adapter is not None:
                items.append((item.key, adapter.state_dir()))
        return items

    auto_backup = AutoBackupRunner(
        lambda: preferences.load().auto_backup,
        auto_backup_targets,
        backups,
        # 全局备份：分区随偏好现读（默认 config 不含凭据；用户勾选含凭据分区确认后
        # 自动备份也跟着纳入），开关在设置 → 备份页。
        global_enabled=lambda: preferences.load().auto_global_backup,
        global_home=lambda: resolved.home,
        global_parts=lambda: preferences.load().auto_global_parts,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        purged = accounts.purge_expired(resolved.recycle_days)
        if purged:
            logger.info("回收站清理：删除 %s 个过期账号", purged)
        if gateway.config().enabled:
            def factory() -> FastAPI:
                return build_gateway_app(gateway, gateway_relay, gateway_runtime)

            gateway_runtime.apply(factory)
            if gateway_runtime.running:
                logger.info("网关已监听 %s", gateway.config().base_url)
            else:
                logger.warning("网关未启动：%s", gateway_runtime.error)
        # 保活 / 签到不再从常规设置读偏好：它们就是本调度器里的两个任务，
        # 权威状态在 schedules.json 里（`_default_tasks` 默认开着保活与签到）。
        scheduler.start()
        # 轮换线程始终运行：未启用时每轮只读一次策略就返回，这样设置里一开就生效。
        rotation_runner.start()
        # 额度评估线程同样始终运行：每 10 分钟查一轮余额（缓存 TTL 内复用），
        # 只做判定与出池，不写平台数据。
        quota_runner.start()

        def startup_credential_sweep() -> None:
            """启动即巡检一次凭据，补上「应用没运行时错过续期窗口」的缺口。

            走 ``run_now`` 而不是另写一套：结果会进 ``credential_refresh`` 的
            执行日志，用户在计划任务页能看到「启动时跑过」。
            """
            # 先让网关/调度器站稳，别和服务启动抢上游；应用若在 3 秒内退出，
            # 这里直接放弃 —— 绝不能在数据库关闭之后还去访问它。
            if startup_stop.wait(3.0):
                return
            # 调度器已停（例如测试里显式停掉、或应用正在退出）就不再巡检：
            # 否则巡检会绕过「后台任务不可用」的前提，在关库途中访问上游与数据库。
            if not scheduler.running:
                return
            try:
                outcome = scheduler.run_now("credential_refresh")
                logger.info("启动凭据巡检：%s", outcome.get("result"))
            except Exception:  # noqa: BLE001 - 启动巡检失败只记日志
                logger.exception("启动凭据巡检失败")

        startup_stop = threading.Event()
        startup_thread = threading.Thread(
            target=startup_credential_sweep,
            name="chaierww-startup-credential",
            daemon=True,
        )
        startup_thread.start()
        # 目录自动刷新线程同样始终运行：间隔为 0 时它只空转，不抓任何东西。
        catalog_refresher.start()
        # 自动备份线程始终运行：开关关着时每轮只读一次偏好就返回。
        auto_backup.start()
        # 远程同步线程始终运行：未配对时每轮只读一次通道就返回。
        remote_worker.start()
        logger.info("chaierww 已启动，数据目录 %s", resolved.home)
        try:
            yield
        finally:
            startup_stop.set()
            startup_thread.join(timeout=2.0)
            remote_worker.stop()
            auto_backup.stop()
            catalog_refresher.stop()
            quota_runner.stop()
            rotation_runner.stop()
            scheduler.stop()
            gateway_runtime.stop()
            try:
                checkpoint(conn)
            except Exception:  # noqa: BLE001 - 关闭前 checkpoint 失败只记日志
                logger.warning("WAL checkpoint 失败，保留 -wal 文件待下次启动回收")
            conn.close()
            logger.info("chaierww 已停止")

    # 关掉 FastAPI 自带的 /docs 与 /redoc：前端 /docs 是应用内的文档页，
    # 两者路径冲突会让浏览器直接落到 Swagger UI 上。规格本身仍挂在 /api/openapi.json。
    app = FastAPI(
        title="chaierww",
        version=__version__,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url="/api/openapi.json",
    )
    app.state.settings = resolved
    app.state.home = resolved.home
    app.state.conn = conn
    app.state.started_at = time.monotonic()
    app.state.box = box
    app.state.accounts = accounts
    app.state.repository = repository
    app.state.remote = remote
    app.state.remote_store = remote_store
    app.state.remote_worker = remote_worker
    app.state.backups = backups
    app.state.adapters = adapters
    app.state.compat = compat
    app.state.login_probes = login_probes
    app.state.pool_health = pool_health
    app.state.stability = stability
    app.state.isolation = isolation
    app.state.health = runtime["health"]
    app.state.pool_checkup = pool_checkup
    app.state.duplicates = duplicates
    app.state.engine = engine
    app.state.gateway = gateway
    app.state.gateway_relay = gateway_relay
    app.state.gateway_runtime = gateway_runtime
    app.state.preferences = preferences
    app.state.metrics = metrics
    app.state.oauth = build_oauth()
    app.state.trae_oauth = build_trae_oauth()
    app.state.credits = credits
    # 号池一键刷新：余额 + 登录态 + 客户端资料，一处收口（进号池自动刷新用它）。
    app.state.pool_refresh = PoolRefreshService(
        repository=repository,
        service=accounts,
        credits=credits,
        login_probes=login_probes,
        adapters=adapters,
        home=resolved.home,
    )
    app.state.activities = activities
    app.state.credential_lifecycle = lifecycle
    app.state.scheduler = scheduler
    app.state.sync = sync_engine
    app.state.sync_repository = sync_repository
    app.state.rotation = rotation
    app.state.quota = quota
    app.state.purger = purger
    # 用量页走 UsageService（读云端明细），对话正文从本机 workbuddy.db / projects/*.jsonl 关联。
    usage = UsageService(repository)
    app.state.usage = usage
    # 客户端设置托管：只读写登记的那一个 settings.json，备份落在我们自己的目录。
    app.state.client_settings = ClientSettingsService(
        default_settings_file(), resolved.home / "client-settings" / "backups"
    )
    # 中间件顺序：守卫 → 安全头 → request-id（最后添加的最外层）。
    # 这样 401/403 也带安全头，所有响应（含守卫拒绝）都带 X-Request-Id。
    token = install_api_guard(app, resolved)
    install_security_headers(app)
    install_request_id(app)
    install_exception_handler(app)
    # 自建的 /docs（同源 iframe 内嵌 Swagger UI）必须排在 SPA 兜底之前，
    # 否则会被 `/{full_path:path}` 抢走。
    app.include_router(build_auth_router(resolved, token))
    app.include_router(diagnostics_router)
    app.include_router(router)
    # 远程同步：本机界面接口走常规守卫，机器间接口（pair/ingest/pull）由路由自行鉴权。
    app.include_router(remote_router)
    # 网关接口：/api/gateway/*（界面）与 /v1/*（OpenAI 兼容客户端）。
    # /v1/* 挂在主服务上是为了「未启用时给客户端一个可读的 503」，而不是 SPA 兜底页；
    # 启用后另有独立端口的网关应用（build_gateway_app）承接同样的路由。
    app.include_router(gateway_api_router)
    app.include_router(gateway_v1_router)
    app.include_router(build_docs_router())
    app.include_router(build_logs_router())
    mount_swagger(app)
    _mount_webui(app)
    return app


def webui_disabled() -> bool:
    """`CHAIERWW_WEBUI` 显式设成空串 = 不托管网页。

    桌面端的界面走 Electron 的 `app://` 协议（产物打进 asar），后端只提供 API：
    安装目录里没有可被浏览器打开的 `webui` 目录，127.0.0.1 上也只剩接口。
    """
    return "CHAIERWW_WEBUI" in os.environ and not os.environ["CHAIERWW_WEBUI"].strip()


def resolve_webui() -> Path | None:
    """定位前端构建产物。

    优先用环境变量覆盖（打包/桌面端会用到），否则按仓库布局找 web/dist。
    显式设成空串表示「不托管网页」，见 :func:`webui_disabled`。
    找不到就只提供 API —— 这是桌面端与后端独立运行时的正常状态。
    """
    override = os.environ.get("CHAIERWW_WEBUI")
    if override is not None:
        if not override.strip():
            return None
        candidate = Path(override).expanduser()
        return candidate if (candidate / "index.html").is_file() else None

    repo_web = Path(__file__).resolve().parents[2] / "web" / "dist"
    return repo_web if (repo_web / "index.html").is_file() else None


def _mount_webui(app: FastAPI) -> None:
    webui = resolve_webui()
    if webui is None:
        if not webui_disabled():
            logging.getLogger("chaierww").warning(
                "未找到前端产物（web/dist），当前只提供 API。请先执行 npm run build。"
            )
        return

    assets = webui / "assets"
    if assets.is_dir():
        app.mount("/assets", StaticFiles(directory=assets), name="assets")
    # 兜底路由只允许读 dist 内的文件。`%2F` 编码的 `..` 会被解码成真实路径
    # （`GET /..%2F..%2FCHANGELOG.md`），不校验就能把安装目录外的文件读出来。
    webui_root = webui.resolve()

    # 首页必须每次回源。桌面端升级后 resources/webui 里的文件换了，但 Chromium
    # 会把没有缓存头的 `index.html` 留在磁盘缓存里，于是它继续引用**上一版**的
    # 资源 —— 表现是「版本号已经是 0.4.2，界面还是 0.4.0」。带内容哈希的
    # `/assets/*` 可以放心缓存，唯独入口页不能。
    no_store = {"Cache-Control": "no-store, must-revalidate", "Pragma": "no-cache"}
    # SPA 入口用严格 CSP：脚本只允许同源文件（主题脚本已外置）。
    # `/docs` 是自建 iframe + Swagger UI，不套这份 CSP，避免把文档页打坏。
    csp = (
        "default-src 'self'; "
        "script-src 'self'; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; "
        "font-src 'self' data:; "
        "connect-src 'self' http://127.0.0.1:* http://localhost:* "
        "ws://127.0.0.1:* ws://localhost:*; "
        "frame-src 'self'; object-src 'none'; base-uri 'self'; form-action 'self'"
    )
    index_headers = {**no_store, "Content-Security-Policy": csp}

    def index_response() -> FileResponse:
        return FileResponse(webui / "index.html", headers=index_headers)

    @app.get("/", include_in_schema=False)
    def index() -> FileResponse:
        return index_response()

    @app.get("/{full_path:path}", include_in_schema=False)
    def spa_fallback(full_path: str) -> FileResponse:
        # 单页应用路由交给前端，但 API 的未知路径必须保持 404，
        # 否则前端会拿到一份 HTML 却按 JSON 解析。
        if full_path.startswith("api/"):
            raise HTTPException(status_code=404, detail="接口不存在")
        if full_path:
            target = (webui / full_path).resolve()
            if target.is_file() and target.is_relative_to(webui_root):
                # 入口页同样不许缓存；图标等小文件按默认策略即可。
                if target.name == "index.html":
                    return index_response()
                return FileResponse(target)
        return index_response()


def run() -> None:
    import uvicorn

    # 桌面端会传父进程 PID 过来（见 desktop/main.js）。父进程被强杀/崩溃时，
    # 这里能自己退出，避免变成孤儿进程占着端口和安装目录里的 exe。
    watch_parent()

    try:
        settings = load_settings()
    except ValueError as exc:
        # 端口配置写错也必须留下可读原因：此时 home 还没解析出来，按默认规则取一次。
        try:
            home = default_home()
            home.mkdir(parents=True, exist_ok=True)
            write_startup_error(home, exc)
        except OSError:
            logging.getLogger("chaierww").exception("写入启动错误文件失败")
        raise
    install_excepthooks(settings.home)
    try:
        app = create_app(settings)
    except BaseException as exc:
        # 启动失败必须留下可读原因：桌面端会读取这个文件并展示。
        try:
            write_startup_error(settings.home, exc)
        except OSError:
            logging.getLogger("chaierww").exception("写入启动错误文件失败")
        raise
    clear_startup_error(settings.home)
    logging.getLogger("chaierww").info("监听 http://%s:%s", settings.host, settings.port)
    uvicorn.run(app, host=settings.host, port=settings.port, log_level="info")


if __name__ == "__main__":
    run()
