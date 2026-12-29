from __future__ import annotations

import contextlib
import json
import logging
import math
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from chaierww import __version__
from chaierww.adapters.base import AdapterError, NotInstalled, NotLoggedIn, StateUnreadable
from chaierww.domain import webview_state
from chaierww.domain.accounts.models import Account, CredentialState
from chaierww.domain.accounts.repository import AccountNotFound, AccountNotInTrash
from chaierww.domain.accounts.service import AccountBusyError, AccountInUseError, AccountService
from chaierww.domain.activities import (
    ACTIVITY_KEYS,
    FAILURE_REASONS,
    OFFICIAL_CATALOG_UPDATED_AT,
    OFFICIAL_CATALOG_VERSION,
    OFFICIAL_DISCLAIMER,
    SKIP_REASONS,
    ActivityBusyError,
    activity_pulse,
    activity_run_group,
    activity_run_keys,
    activity_run_title,
    available_catalog,
    available_keys,
    classify_failure,
    classify_skip,
    coverage_report,
    drop_ended,
    root_key,
    summarize,
    summarize_briefs,
    summarize_campaigns,
)
from chaierww.domain.backup import (
    CREDENTIAL_PARTS,
    DEFAULT_GLOBAL_PARTS,
    GLOBAL_PART_LABELS,
    GLOBAL_PARTS,
    GLOBAL_SCOPE,
    BackupError,
    Snapshot,
    SnapshotNotFound,
)
from chaierww.domain.client_ports import local_listening_ports
from chaierww.domain.client_settings import ClientSettingsError
from chaierww.domain.credential_lifecycle import (
    AUTH_FAILURE_LIMIT,
    MODE_DUE,
    MODES,
    CredentialLifecycleService,
    expiry_text,
    parse_expiry,
    refreshable,
)
from chaierww.domain.credential_refresh import trae_device_foreign
from chaierww.domain.deadlines import deadlines as activity_deadlines
from chaierww.domain.deadlines import record_snapshots
from chaierww.domain.health_center import HealthCenterError
from chaierww.domain.net_value import MAX_WINDOW_DAYS as MAX_NET_WINDOW
from chaierww.domain.net_value import build_net_value
from chaierww.domain.ops_summary import (
    OpsSummary,
    activity_today_counts,
    credential_expiry_buckets,
    database_bytes,
    log_errors,
)
from chaierww.domain.pool_audit import (
    ACTION_GROUP,
    ACTION_MERGE,
    ACTION_NOTE,
    snapshot,
    undo_entry,
)
from chaierww.domain.pool_insight import STRATEGIES, STRATEGY_BALANCED
from chaierww.domain.preferences import (
    clean_global_parts,
    clean_onboarding_steps,
    clean_version,
)
from chaierww.domain.quota_guard import LOW_THRESHOLD
from chaierww.domain.restore import (
    RestoreError,
    cancel_pending,
    read_pending,
    read_result,
    rehearse_restore,
    stage_restore,
)
from chaierww.domain.rotation import RotationError
from chaierww.domain.scheduler import SchedulerError
from chaierww.domain.scopes import (
    ScopeNotImplemented,
    UnknownScope,
    all_scopes,
    get_scope,
    require_implemented,
)
from chaierww.domain.session_migration import SessionMigrationError
from chaierww.domain.sessions import (
    conversation_owner,
    conversations_for_user,
    read_conversation_messages,
)
from chaierww.domain.switching import (
    SwitchEngine,
    SwitchError,
    encode_payload,
    encode_token_payload,
)
from chaierww.domain.sync.engine import SyncError
from chaierww.domain.timeline import MAX_LIMIT, build_timeline
from chaierww.domain.usage import summarize as summarize_usage
from chaierww.domain.usage_turns import read_turn, read_turns_brief
from chaierww.infra.db import now_iso

logger = logging.getLogger("chaierww")
router = APIRouter(prefix="/api")


# ---------- 通用 ----------


def _service(request: Request) -> AccountService:
    return request.app.state.accounts


def _engine(request: Request) -> SwitchEngine:
    return request.app.state.engine


def _account_payload(
    account: Account,
    *,
    credential_expires_at: str | None = None,
    credential_refreshable: bool = False,
    credential_device_foreign: bool = False,
    probe: dict[str, object] | None = None,
    reconcile: dict[str, str] | None = None,
    login: dict[str, str] | None = None,
) -> dict[str, Any]:
    """对外只暴露界面需要的字段，凭据永远不出现在响应里。

    `credentialExpiresAt` / `credentialRefreshable` / 巡检明细由列表接口批量注入
    （见 `_credential_meta` / `_probe_meta`），单号接口保持默认值也不会误报。
    """
    probe = probe or {}
    reconcile = reconcile or {}
    login = login or {}
    failures = int(probe.get("failures") or 0)
    return {
        "id": account.id,
        "scope": account.scope,
        "platform": _platform_of(account.scope),
        "externalId": account.external_id,
        "displayName": account.display_name,
        "note": account.note,
        "groupName": account.group_name,
        "avatarPath": account.avatar_path,
        # 前端直接当 <img src> 用：有头像才给地址，没有就退回卡片上的首字母。
        # 版本号挂 updatedAt：换了头像（资料刷新会写 updated_at）地址随之变化，
        # 浏览器不会拿着旧图不放。
        "avatarUrl": (
            f"/api/accounts/{account.id}/avatar?v={account.updated_at}"
            if account.avatar_path
            else None
        ),
        "source": account.source,
        "credentialState": account.credential_state.value,
        "credentialExpiresAt": credential_expires_at,
        "credentialRefreshable": credential_refreshable,
        "credentialDeviceForeign": credential_device_foreign,
        "credentialCheckedAt": probe.get("probedAt") or None,
        "credentialRefreshedAt": probe.get("lastRefreshAt"),
        "credentialDetail": probe.get("detail") or "",
        "credentialErrorCode": probe.get("lastCode") or "",
        "credentialNextRetryAt": probe.get("nextRetryAt"),
        "credentialAutoPaused": bool(failures >= AUTH_FAILURE_LIMIT),
        "credentialReconcileAt": reconcile.get("at") or None,
        "credentialReconcileResult": reconcile.get("result") or "",
        "loginState": login.get("state") or "unknown",
        "lastLoginProbeAt": login.get("at") or None,
        "loginProbeDetail": login.get("detail") or "",
        "lastUsedAt": account.last_used_at,
        "createdAt": account.created_at,
        "updatedAt": account.updated_at,
        "deletedAt": account.deleted_at,
    }


def _credential_meta(
    request: Request, accounts: list[Account]
) -> tuple[dict[str, str | None], dict[str, bool], dict[str, bool]]:
    """批量取「有效期 + 可否自动续期 + 设备是否绑在别处」，一次解密、一次查库即可。"""
    repository = request.app.state.repository
    try:
        records = repository.current_credentials([item.id for item in accounts])
    except Exception:  # noqa: BLE001 - 读凭据失败不该让整个列表 500
        logger.warning("批量读取凭据摘要失败", exc_info=True)
        return {}, {}, {}
    expiries: dict[str, str | None] = {}
    refreshable_map: dict[str, bool] = {}
    device_foreign: dict[str, bool] = {}
    for account in accounts:
        item = records.get(account.id)
        if item is None:
            expiries[account.id] = None
            refreshable_map[account.id] = False
            device_foreign[account.id] = False
            continue
        kind, credential, expires_at = item
        expiries[account.id] = expires_at
        refreshable_map[account.id] = refreshable(kind, credential)
        device_foreign[account.id] = (
            _platform_of(account.scope) == "trae"
            and trae_device_foreign(credential)
        )
    return expiries, refreshable_map, device_foreign


def _probe_meta(
    request: Request, accounts: list[Account]
) -> dict[str, dict[str, object]]:
    """批量取巡检明细（上次巡检 / 上次续期 / 失败原文与错误码）。"""
    repository = request.app.state.repository
    try:
        return repository.probe_records([item.id for item in accounts])
    except Exception:  # noqa: BLE001 - 读巡检明细失败不该让整个列表 500
        logger.warning("批量读取凭据巡检明细失败", exc_info=True)
        return {}


def _reconcile_meta(
    request: Request, accounts: list[Account]
) -> dict[str, dict[str, str]]:
    """批量取巡检前「客户端凭据对账」的结论，供卡片解释凭据为什么变了。"""
    repository = request.app.state.repository
    try:
        return repository.reconcile_records([item.id for item in accounts])
    except Exception:  # noqa: BLE001 - 对账审计读不出来不该让整个列表 500
        logger.warning("批量读取凭据对账记录失败", exc_info=True)
        return {}


def _accounts_payload(request: Request, accounts: list[Account]) -> list[dict[str, Any]]:
    expiries, refreshable_map, device_foreign = _credential_meta(request, accounts)
    probes = _probe_meta(request, accounts)
    reconciles = _reconcile_meta(request, accounts)
    logins = _login_meta(request, accounts)
    return [
        _account_payload(
            account,
            credential_expires_at=expiries.get(account.id),
            credential_refreshable=refreshable_map.get(account.id, False),
            credential_device_foreign=device_foreign.get(account.id, False),
            probe=probes.get(account.id),
            reconcile=reconciles.get(account.id),
            login=logins.get(account.id),
        )
        for account in accounts
    ]


def _login_meta(request: Request, accounts: list[Account]) -> dict[str, dict[str, str]]:
    """批量取登录探测结论；读失败只降级为「未探测」，不让号池列表 500。"""
    repository = request.app.state.repository
    try:
        return repository.login_probes([item.id for item in accounts])
    except Exception:  # noqa: BLE001 - 登录态只是展示信息
        logger.warning("批量读取登录探测结论失败", exc_info=True)
        return {}


def _platform_of(scope: str) -> str:
    """scope → 平台名，用于合并号池的平台徽标。未知 scope 退回原文。"""
    try:
        return get_scope(scope).platform
    except UnknownScope:
        return scope


def _snapshot_payload(snapshot: Snapshot) -> dict[str, Any]:
    return {
        "id": snapshot.id,
        "scope": snapshot.scope,
        "createdAt": snapshot.created_at,
        "reason": snapshot.reason,
        "accountId": snapshot.account_id,
        "totalBytes": snapshot.total_bytes,
        "fileCount": snapshot.file_count,
        "verified": snapshot.verified,
        "note": snapshot.note,
    }


def _handle(exc: Exception) -> HTTPException:
    if isinstance(exc, HTTPException):
        return exc
    if isinstance(exc, AccountNotFound):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, (AccountBusyError, AccountInUseError, ActivityBusyError)):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, AccountNotInTrash):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, (NotInstalled, NotLoggedIn, StateUnreadable)):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, SnapshotNotFound):
        return HTTPException(status_code=404, detail="备份点不存在")
    if isinstance(exc, BackupError):
        return HTTPException(status_code=500, detail=str(exc))
    if isinstance(exc, SessionMigrationError):
        return HTTPException(status_code=400, detail=str(exc))
    if isinstance(exc, ScopeNotImplemented):
        return HTTPException(status_code=501, detail=str(exc))
    if isinstance(exc, SyncError):
        return HTTPException(status_code=400, detail=str(exc))
    if isinstance(exc, (UnknownScope, ValueError, AdapterError, SwitchError)):
        return HTTPException(status_code=400, detail=str(exc))
    logger.exception("未预期的接口错误：%s", type(exc).__name__)
    return HTTPException(status_code=500, detail="内部错误")


# ---------- 请求体 ----------


class ImportRequest(BaseModel):
    scope: str | None = None


class JsonImportRequest(BaseModel):
    content: str = Field(min_length=2, max_length=1_000_000)


#: 账号导出包的格式标识与版本。导入时严格比对，避免把别家 JSON 当成本工具导出。
#: v1：scope / externalId / displayName / note / 凭据。
#: v2：额外带 group 与 lastUsedAt，换机恢复时分组和「最近使用」不再丢。
ACCOUNT_BUNDLE_FORMAT = "chaierww.accounts"
ACCOUNT_BUNDLE_VERSION = 2
ACCOUNT_BUNDLE_MIN_VERSION = 1


class AccountExportRequest(BaseModel):
    """导出选中账号。空列表直接 400，绝不默认导出整个号池。"""

    accountIds: list[str] = Field(default_factory=list)


class AccountBundleRequest(BaseModel):
    """导入导出包。上限 10 MB：凭据带整份状态文件时单账号就可能几十 KB。"""

    content: str = Field(min_length=2, max_length=10_000_000)


class AccountMergeRequest(BaseModel):
    """一键合并同一个号的多个条目：保留一条，其余进回收站。

    ``fields`` 是字段级选择：``{"note": "<accountId>", "groupName": "<accountId>"}``
    表示这一项的取值从哪条记录拿。省略 = 走默认规则（保留条为空才继承）。
    """

    scope: str
    accountIds: list[str] = Field(default_factory=list)
    fields: dict[str, str] = Field(default_factory=dict)


class AccountRefreshRequest(BaseModel):
    """号池一键刷新：余额 + 登录态 + 客户端资料（昵称 / 头像）。

    空 ``accountIds`` = 整个号池。``profile`` 关掉时只刷余额与登录态 —— 客户端资料
    只有本机当前登录的那个号对得上，批量刷新时它可能是多余的。
    """

    accountIds: list[str] = Field(default_factory=list)
    profile: bool = True


class SwitchRequest(BaseModel):
    scope: str | None = None
    accountId: str
    relaunch: bool = False
    #: 程序位（多宿主客户端才有）。不传 = 该平台的默认位；只读 / 未适配的位会被拒。
    slot: str | None = None
    #: 关掉「切换后自动重启客户端」时置 true：切换仍会退出客户端，但不再拉起。
    leaveStopped: bool = False


class SnapshotRequest(BaseModel):
    scope: str
    note: str = ""


class GlobalSnapshotRequest(BaseModel):
    """全局备份的分区勾选。省略 parts = 默认分区（不含凭据）。"""

    parts: list[str] = Field(default_factory=list)
    note: str = ""
    #: 勾选含凭据的分区时必须置 true —— 界面上的「二次确认」就映射到这个字段。
    confirmCredentials: bool = False


class NoteRequest(BaseModel):
    note: str = Field(default="", max_length=200)


class PreferencesRequest(BaseModel):
    migrateMemory: bool | None = None
    migrateConnectors: bool | None = None
    migrateSessions: bool | None = None
    migrateProfile: bool | None = None
    migrateWorkspaces: bool | None = None
    migrateWebview: bool | None = None
    #: `autoBackup` 已无界面开关，故意不在这里接收 —— 传了也会被忽略，恒为 True。
    autoGlobalBackup: bool | None = None
    #: 自动备份收录的分区（含凭据分区需在前端勾选确认后传）。省略 = 不修改。
    autoGlobalParts: list[str] | None = None
    #: 首启引导状态。省略 = 不修改；`onboardingCompleted` 只接受白名单步骤 id。
    onboardingVersion: int | None = None
    onboardingCompleted: list[str] | None = None
    #: 传值表示「用户跳过/收起引导」；传 null 不会清空（跳过是一次性动作）。
    onboardingDismissedAt: str | None = None
    #: 重新显示引导：清空跳过时间与已完成进度（设置页的「重新显示」用）。
    resetOnboarding: bool | None = None
    #: 本地体验数据开关。
    localMetricsEnabled: bool | None = None
    #: 切换后是否自动重启客户端。省略 = 不修改。
    relaunchAfterSwitch: bool | None = None
    #: 号池供给告警阈值。省略 = 不修改。
    minHealthyAccounts: int | None = Field(default=None, ge=0, le=100)
    minCreditsDays: float | None = Field(default=None, ge=0, le=365)
    #: 健康中心自动处置：到期自动续期 / 失败活动自动补跑。省略 = 不修改。
    healthAutoRefresh: bool | None = None
    healthAutoRerun: bool | None = None
    #: 1.9.0：网关自动隔离与截止雷达。省略 = 不修改。
    isolationEnabled: bool | None = None
    isolationThreshold: int | None = Field(default=None, ge=1, le=10)
    isolationHours: int | None = Field(default=None, ge=1, le=168)
    activityDeadlineDays: int | None = Field(default=None, ge=1, le=14)


class IsolationReleaseRequest(BaseModel):
    accountId: str = Field(min_length=1)


class GroupRequest(BaseModel):
    """分组名长度由 service 校验（超长 → 400），这里不再限制以免变成 422。"""

    group: str = Field(default="")


class ActivityRunRequest(BaseModel):
    """一键执行的账号与活动范围；省略 = 号池里全部可检测账号 / 全部活动。"""

    accountIds: list[str] | None = None
    #: 活动 key 白名单；省略 = 全部活动。空列表视为非法（不是「什么都不做」）。
    keys: list[str] | None = None


class ActivityRerunItem(BaseModel):
    accountId: str = Field(min_length=1)
    key: str = Field(min_length=1)


class ActivityRerunRequest(BaseModel):
    """失败重跑：省略 items = 今天所有失败项；传了就只认上次确实失败的组合。"""

    items: list[ActivityRerunItem] = Field(default_factory=list)


class ScheduleUpdateRequest(BaseModel):
    """计划任务的部分更新；省略的字段保持原值。"""

    enabled: bool | None = None
    times: list[str] | None = None
    jitterMinutes: int | None = None
    accountIds: list[str] | None = None
    #: 任务只跑哪些活动 key；省略 = 全部活动。空列表 = 恢复全部活动。
    keys: list[str] | None = None


class CredentialRefreshRequest(BaseModel):
    """凭据巡检 / 续期。`accountIds` 空 = 合并号池里全部账号。"""

    mode: str = MODE_DUE
    accountIds: list[str] | None = None


class ClientSettingsUpdateRequest(BaseModel):
    """客户端设置写入：`updates` 只允许登记的键，`confirmFingerprint` 是读取时的指纹。"""

    updates: dict[str, Any] = Field(default_factory=dict)
    confirmFingerprint: str = ""


class ClientSettingsRestoreRequest(BaseModel):
    backupId: str = Field(min_length=1)


class RotationUpdateRequest(BaseModel):
    """自动轮换策略的部分更新；省略的字段保持原值。"""

    enabled: bool | None = None
    minUrgencyHours: float | None = Field(default=None, ge=0)
    cooldownMinutes: int | None = Field(default=None, ge=0)
    activeGuardMinutes: int | None = Field(default=None, ge=0)
    minRemainingCredits: float | None = Field(default=None, ge=0)
    minGapHours: float | None = Field(default=None, ge=0)


class LoginProbeRequest(BaseModel):
    """登录复检：空 = 号池全部账号；只读，不触发续期。"""

    accountIds: list[str] = Field(default_factory=list)


class PoolCheckupRequest(BaseModel):
    """号池体检：空 = 全部账号；fix 只触发健康中心安全白名单。"""

    accountIds: list[str] | None = None
    fix: bool = False


class PoolGroupRequest(BaseModel):
    """批量改分组：整批一条审计，回滚时按当时的 before/after 写回。"""

    accountIds: list[str] = Field(default_factory=list)
    group: str = Field(default="")


class PlaybookRequest(BaseModel):
    """保存一条批量策略；带 id = 覆盖同名条目。"""

    id: str = Field(default="", max_length=24)
    name: str = Field(default="", max_length=40)
    filter: dict[str, Any] = Field(default_factory=dict)
    action: str = Field(default="probe", max_length=16)
    group: str = Field(default="", max_length=24)


class PlaybookScheduleRequest(BaseModel):
    """把策略挂到计划任务：enabled=false 只摘掉这一条策略。"""

    enabled: bool = True
    times: list[str] = Field(default_factory=list)


# ---------- 基础 ----------


@router.get("/health", summary="服务健康检查", tags=["基础"])
def health(request: Request) -> dict[str, Any]:
    return {
        "status": "ok",
        "version": __version__,
        "secrets": request.app.state.box.describe(),
        "dataDir": str(request.app.state.settings.home),
    }


@router.get("/scopes", summary="列出所有作用域及其实现状态", tags=["基础"])
def list_scopes() -> dict[str, Any]:
    return {
        "scopes": [
            {
                "key": scope.key,
                "platform": scope.platform,
                "region": scope.region,
                "label": scope.label,
                "implemented": scope.implemented,
            }
            for scope in all_scopes()
        ]
    }


@router.get("/detect", summary="检测客户端安装、运行与登录状态", tags=["基础"])
def detect(request: Request, scope: str) -> dict[str, Any]:
    try:
        # 先认作用域名：未知 = 400；已知但未实现 = 501。两者不能混成一个错误。
        get_scope(scope)
        adapter = request.app.state.adapters.get(scope)
        if adapter is None:
            raise ScopeNotImplemented(f"作用域 {scope} 尚未实现")
        result = adapter.detect()
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc
    return {
        "scope": scope,
        "installed": result.installed,
        "running": result.running,
        "loggedIn": result.logged_in,
        "stateDir": str(result.state_dir) if result.state_dir else None,
        "appPath": str(result.app_path) if result.app_path else None,
        "message": result.message,
        "currentAccountId": result.current_external_id,
        "slots": _slot_items(adapter),
    }


def _slot_items(adapter: Any) -> list[dict[str, Any]]:
    """程序位清单：只读 / 未适配的位置也在这里如实报出（含原因），由界面灰掉。"""
    try:
        return [item.payload() for item in adapter.slots()]
    except Exception as exc:  # noqa: BLE001 - 单平台位探测失败不该拖垮整页
        logger.warning("程序位探测失败：%s", exc)
        return []


@router.post("/clients/launch", summary="启动未运行的客户端", tags=["基础"])
def launch_client(request: Request, scope: str) -> dict[str, Any]:
    """一键启动客户端；先检测，已运行 / 未安装都不重复拉起。"""
    try:
        get_scope(scope)
        adapter = request.app.state.adapters.get(scope)
        if adapter is None:
            raise ScopeNotImplemented(f"作用域 {scope} 尚未实现")
        result = adapter.detect()
        if not result.installed:
            return {
                "scope": scope,
                "launched": False,
                "alreadyRunning": False,
                "message": "未检测到客户端安装",
            }
        if result.running:
            return {"scope": scope, "launched": False, "alreadyRunning": True, "message": ""}
        launched = adapter.launch()
        return {
            "scope": scope,
            "launched": bool(launched),
            "alreadyRunning": False,
            "message": "" if launched else "启动失败，请手动打开客户端",
        }
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc


def _client_host() -> dict[str, Any]:
    """本机能不能跑上游桌面客户端。

    下载链接只给 Windows / macOS：Linux 服务器上装的是本工具的服务端，
    把 Windows 安装包推给它是错的方向。``desktop=False`` 时界面改成
    「服务端部署」说法，并隐藏下载 / 切号入口。
    """
    desktop = sys.platform in ("win32", "darwin")
    return {"platform": sys.platform, "desktop": desktop}


@router.get("/detection", summary="合并检测所有已实现客户端，含引导下载链接", tags=["基础"])
def detect_all(request: Request) -> dict[str, Any]:
    """一次返回所有已实现平台的安装/运行/登录状态 + 引导下载链接。

    号池页顶部的安装检测状态条依赖这里：不区分平台，逐项列出，
    未安装的附下载链接（含邀请码），已安装未登录的提示登录。
    ``host`` 说明本机是否是桌面宿主：服务器部署没有客户端，界面据此换成
    「扫码 / 凭据导入」的说明，而不是引导下载安装包。
    """
    return {"clients": _detection_items(request), "host": _client_host()}


def _detection_items(request: Request) -> list[dict[str, Any]]:
    """合并检测的实现体；``GET /detection`` 与概览待处理清单共用，避免两处逻辑漂移。"""
    from chaierww.config import DOWNLOAD_LINKS

    adapters = request.app.state.adapters
    items: list[dict[str, Any]] = []
    for key, adapter in adapters.items():
        scope = get_scope(key)
        try:
            result = adapter.detect()
            installed = result.installed
            running = result.running
            logged_in = result.logged_in
            message = result.message
            app_path = str(result.app_path) if result.app_path else None
            state_dir = str(result.state_dir) if result.state_dir else None
            current = result.current_external_id
        except Exception as exc:  # noqa: BLE001 - 单个平台失败不拖垮整页
            installed = False
            running = False
            logged_in = False
            message = str(exc)
            app_path = None
            state_dir = None
            current = None

        conflict: dict[str, object] | None = None
        checker = getattr(adapter, "legacy_state_conflict", None)
        if checker is not None:
            try:
                conflict = checker()
            except Exception:  # noqa: BLE001 - 分叉检测只是提示，失败不该影响检测结果
                conflict = None

        items.append(
            {
                "scope": key,
                "platform": scope.platform,
                "label": scope.label,
                "installed": installed,
                "running": running,
                "loggedIn": logged_in,
                "stateDir": state_dir,
                "appPath": app_path,
                "message": message,
                "currentAccountId": current,
                # 新旧目录都留着不同的登录态：界面据此提示「可能还在读旧文件」。
                "legacyStateConflict": conflict,
                # 非桌面宿主（Linux 服务器）不推安装包：那会把 Windows 客户端装到服务器上。
                "downloadUrl": (
                    DOWNLOAD_LINKS.get(scope.platform) if _client_host()["desktop"] else None
                ),
                "slots": _slot_items(adapter),
                "localPorts": (
                    local_listening_ports(adapter.matches_process)
                    if running
                    else {"available": True, "ports": [], "reason": "客户端未运行"}
                ),
            }
        )

    return items


# ---------- 上游兼容雷达 ----------


@router.get(
    "/compat",
    summary="上游兼容：客户端版本与登录态结构指纹",
    tags=["基础"],
)
def compat_overview(request: Request) -> dict[str, Any]:
    """只读展示，不触发探测：页面刷新不该顺手去读客户端登录态文件。

    探测由计划任务 ``upstream_watch`` 或手动「立即探测」触发。
    """
    return request.app.state.compat.overview()


@router.post(
    "/compat/probe",
    summary="立即探测上游结构（5 分钟内去重）",
    tags=["基础"],
)
def compat_probe(request: Request) -> dict[str, Any]:
    return request.app.state.compat.probe(manual=True)


@router.get(
    "/pool/health",
    summary="号池供给：健康数 / 24h 到期 / 冷却 / 库存天数 / 成功率",
    tags=["号池"],
)
def pool_health(request: Request) -> dict[str, Any]:
    """只读聚合，不发任何上游请求；数据不足的指标返回 null，不返回 0。"""
    return request.app.state.pool_health.health()


@router.get(
    "/pool/insight",
    summary="号池洞察：可调度分 / 额度耗尽预测 / 补号计划 / 到期日历",
    tags=["号池"],
)
def pool_insight(
    request: Request, strategy: str = STRATEGY_BALANCED, days: int = 30
) -> dict[str, Any]:
    """只读聚合。可调度分与网关选号共用 `GatewayRelay.state_map` 的四态判定。"""
    if strategy not in STRATEGIES:
        raise HTTPException(
            status_code=400,
            detail=f"strategy 只支持 {'、'.join(STRATEGIES)}",
        )
    if days not in (7, 30, 90):
        raise HTTPException(status_code=400, detail="days 只支持 7 / 30 / 90")
    return request.app.state.pool_insight.insight(strategy, horizon_days=days)


@router.get(
    "/pool/stability",
    summary="账号稳定度：切换成功率 / 登录失效 / 续期失败 / 网关失败",
    tags=["号池"],
)
def pool_stability(request: Request, days: int = 7) -> dict[str, Any]:
    """只读本地已落盘记录；样本不足的指标返回 null，不编 0。"""
    if days not in (7, 30):
        raise HTTPException(status_code=400, detail="days 只支持 7 或 30")
    return request.app.state.stability.report(days)


@router.get("/pool/isolation", summary="网关隔离台账（只影响网关候选）", tags=["号池"])
def pool_isolation(request: Request) -> dict[str, Any]:
    items = request.app.state.isolation.items()
    return {"items": items, "active": sum(1 for item in items if item["active"])}


@router.post(
    "/pool/checkup",
    summary="一键号池体检：登录复检 + 凭据验活 + 供给/隔离 + 可选安全修复",
    tags=["号池"],
)
def pool_checkup(request: Request, body: PoolCheckupRequest) -> dict[str, Any]:
    implemented = [scope.key for scope in all_scopes() if scope.implemented]
    try:
        accounts = _service(request).list_merged(implemented)
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc

    if body.accountIds:
        wanted = list(dict.fromkeys(str(item) for item in body.accountIds if str(item)))
        known = {account.id for account in accounts}
        missing = [item for item in wanted if item not in known]
        if missing:
            raise HTTPException(
                status_code=400,
                detail=f"号池里没有这些账号：{'、'.join(missing)}",
            )
        chosen = set(wanted)
        accounts = [account for account in accounts if account.id in chosen]

    return request.app.state.pool_checkup.run(accounts, fix=body.fix)


@router.post(
    "/pool/isolation/release",
    summary="人工解除网关隔离（账号重新参与选号）",
    tags=["号池"],
)
def release_isolation(
    request: Request, body: IsolationReleaseRequest
) -> dict[str, Any]:
    try:
        return request.app.state.isolation.release(body.accountId)
    except LookupError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post(
    "/pool/group",
    summary="批量改分组（整批一条审计，支持一键回滚）",
    tags=["号池"],
)
def pool_group(request: Request, body: PoolGroupRequest) -> dict[str, Any]:
    """一次写一批，只记一条审计。

    前端原来逐个调 ``PATCH /accounts/{id}/group``，200 个号就是 200 次请求、
    200 条审计，回滚时还得一条条点。整批写既快，回滚语义也清楚。
    """
    service = _service(request)
    ids = list(dict.fromkeys(str(item) for item in body.accountIds if str(item)))
    if not ids:
        raise HTTPException(status_code=400, detail="没有选择要改分组的账号")
    try:
        existing = {item.id: item for item in service.list_merged(
            [scope.key for scope in all_scopes() if scope.implemented]
        )}
        targets = [existing[item] for item in ids if item in existing]
        if not targets:
            raise HTTPException(status_code=400, detail="这些账号都不在号池里")
        before = [snapshot(item) for item in targets]
        updated: list[Account] = []
        after: list[dict[str, Any]] = []
        for account in targets:
            changed = service.set_group(account.id, body.group)
            updated.append(changed)
            after.append(snapshot(changed))
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc
    audit = request.app.state.pool_audit.record(
        ACTION_GROUP,
        account_ids=[item.id for item in targets],
        before=before,
        after=after,
        note=f"批量改分组 → {body.group.strip() or '未分组'}",
    )
    return {
        "updated": len(updated),
        "group": body.group.strip(),
        "auditId": audit["id"],
        "accounts": _accounts_payload(request, updated),
    }


@router.get(
    "/pool/audit",
    summary="号池操作审计（最近 N 条，可回滚项带 reversible）",
    tags=["号池"],
)
def pool_audit_entries(request: Request, limit: int = 50) -> dict[str, Any]:
    return {"items": request.app.state.pool_audit.entries(limit)}


@router.post(
    "/pool/audit/{audit_id}/undo",
    summary="按审计条目回滚（改分组 / 改备注 / 合并找回）",
    tags=["号池"],
)
def pool_audit_undo(request: Request, audit_id: str) -> dict[str, Any]:
    audit = request.app.state.pool_audit
    entry = audit.get(audit_id)
    if entry is None:
        raise HTTPException(status_code=404, detail="没有这条审计记录")
    if not entry.get("reversible"):
        raise HTTPException(status_code=400, detail="这条操作不支持回滚")
    if entry.get("undoneAt"):
        raise HTTPException(status_code=400, detail="这条操作已经回滚过了")
    try:
        result = undo_entry(request.app.state.repository, entry)
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc
    audit.mark_undone(audit_id)
    return {"action": entry.get("action"), **result, "undoneAt": now_iso()}


# ---------- 批量策略 ----------


@router.get("/pool/playbooks", summary="批量策略列表", tags=["号池"])
def list_playbooks(request: Request) -> dict[str, Any]:
    return {"items": request.app.state.playbooks.list()}


@router.post("/pool/playbooks", summary="新建 / 覆盖一条批量策略", tags=["号池"])
def save_playbook(request: Request, body: PlaybookRequest) -> dict[str, Any]:
    return request.app.state.playbooks.save(
        name=body.name,
        filter=body.filter,
        action=body.action,
        group=body.group,
        playbook_id=body.id,
    )


@router.delete("/pool/playbooks/{playbook_id}", summary="删除一条批量策略", tags=["号池"])
def delete_playbook(request: Request, playbook_id: str) -> dict[str, Any]:
    if not request.app.state.playbooks.delete(playbook_id):
        raise HTTPException(status_code=404, detail="策略不存在")
    return {"deleted": playbook_id}


@router.post(
    "/pool/playbooks/{playbook_id}/preview",
    summary="策略匹配预览（不执行）",
    tags=["号池"],
)
def preview_playbook(request: Request, playbook_id: str) -> dict[str, Any]:
    try:
        return request.app.state.playbooks.preview(playbook_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post(
    "/pool/playbooks/{playbook_id}/run",
    summary="执行批量策略（白名单动作）",
    tags=["号池"],
)
def run_playbook(request: Request, playbook_id: str) -> dict[str, Any]:
    try:
        return request.app.state.playbooks.run(playbook_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc


@router.post(
    "/pool/playbooks/{playbook_id}/schedule",
    summary="把策略挂到计划任务（摘掉时只动这一条）",
    tags=["号池"],
)
def schedule_playbook(
    request: Request, playbook_id: str, body: PlaybookScheduleRequest
) -> dict[str, Any]:
    if request.app.state.playbooks.get(playbook_id) is None:
        raise HTTPException(status_code=404, detail="策略不存在")
    scheduler = request.app.state.scheduler
    token = f"pb:{playbook_id}"
    try:
        spec = scheduler.get("pool_playbook")
        tokens = [item for item in spec.activity_keys if item != token]
        if body.enabled:
            tokens.append(token)
        scheduler.update(
            "pool_playbook",
            enabled=body.enabled,
            times=body.times or list(spec.times),
            activity_keys=tokens,
        )
        spec = scheduler.get("pool_playbook")
    except SchedulerError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"playbookId": playbook_id, "scheduled": body.enabled, **spec.payload()}


@router.get(
    "/ops/summary",
    summary="运维总览：计划任务 / 凭据到期 / 供给 / 活动 / 网关 / 存储",
    tags=["运维"],
)
def ops_summary(request: Request) -> dict[str, Any]:
    """一次取齐健康中心顶部的「系统状态」。

    全部只读本机数据，不触发上游请求；任一子项失败只把自己的值置为 null，
    并在 ``unavailable`` 里列出键名 —— 界面据此写「暂不可查」，不冒充 0。
    """
    state = request.app.state

    def schedules() -> dict[str, Any]:
        tasks = state.scheduler.payloads()
        enabled = [item for item in tasks if item.get("enabled")]
        upcoming = sorted(
            (item for item in enabled if item.get("nextRunAt")),
            key=lambda item: str(item["nextRunAt"]),
        )
        finished = sorted(
            (item for item in tasks if item.get("lastRunAt")),
            key=lambda item: str(item["lastRunAt"]),
            reverse=True,
        )
        return {
            "total": len(tasks),
            "enabled": len(enabled),
            "next": _schedule_brief(upcoming[0]) if upcoming else None,
            "last": _schedule_brief(finished[0]) if finished else None,
        }

    def credentials() -> dict[str, Any]:
        accounts = _service(request).list_merged(
            [scope.key for scope in all_scopes() if scope.implemented]
        )
        expiries = state.repository.credential_expiries([item.id for item in accounts])
        return credential_expiry_buckets(list(expiries.values()))

    def pool() -> dict[str, Any]:
        health = state.pool_health.health()
        isolated = sum(1 for item in state.isolation.items() if item.get("active"))
        return {
            "accounts": health.get("accounts"),
            "healthy": health.get("healthyAccounts"),
            "cooling": health.get("cooling"),
            "excluded": health.get("excluded"),
            "expiring24h": health.get("expiring24h"),
            "creditsDays": health.get("creditsDays"),
            "successRate24h": health.get("successRate24h"),
            "isolated": isolated,
            "alerts": list(health.get("alerts") or []),
        }

    def activities() -> dict[str, Any]:
        day = datetime.now(UTC).astimezone().date().isoformat()
        rows = state.repository.activity_runs(day, limit=2000)
        return {"day": day, **activity_today_counts(rows)}

    def gateway() -> dict[str, Any]:
        stats = state.gateway.stats()
        requests = int(stats.get("requests") or 0)
        errors = int(stats.get("errors") or 0)
        return {
            "requests": requests,
            "errors": errors,
            # 一次请求都没有时成功率是「未知」，不是 0% 也不是 100%。
            "successRate": (requests - errors) / requests if requests else None,
            "tokens": stats.get("totalTokens"),
            "activeKeys": state.gateway.active_key_count(),
        }

    def storage() -> dict[str, Any]:
        settings = state.settings
        logs = log_errors(getattr(settings, "logs_dir", None))
        return {
            "dbBytes": database_bytes(getattr(settings, "db_path", None)),
            "logErrors": logs["errors"] if logs is not None else None,
            "logWarnings": logs["warnings"] if logs is not None else None,
            "logFile": logs["file"] if logs is not None else "",
        }

    return OpsSummary(
        schedules=schedules,
        credentials=credentials,
        pool=pool,
        activities=activities,
        gateway=gateway,
        storage=storage,
    ).build()


def _schedule_brief(item: dict[str, Any]) -> dict[str, Any]:
    """计划任务摘要：只留界面要显示的四件事，不搬整份 history。"""
    return {
        "key": item.get("key"),
        "at": item.get("lastRunAt") or item.get("nextRunAt"),
        "nextRunAt": item.get("nextRunAt"),
        "lastRunAt": item.get("lastRunAt"),
        "lastResult": item.get("lastResult") or "",
    }


@router.get(
    "/activities/deadlines",
    summary="活动截止雷达：N 天内截止且仍有账号未完成",
    tags=["活动"],
)
def list_activity_deadlines(request: Request, days: int | None = None) -> dict[str, Any]:
    """只读本地快照；没有 periodEnd 或快照过期的项不会产生告警。"""
    span = days
    if span is None:
        try:
            span = int(request.app.state.preferences.load().activity_deadline_days)
        except Exception:  # noqa: BLE001 - 读偏好失败就用默认 3 天
            span = 3
    return activity_deadlines(request.app.state.conn, days=span)


# ---------- 健康中心：异常事件流与处置 ----------


class HealthActRequest(BaseModel):
    """处置动作 id 必须出现在该事件的 ``actions`` 白名单里。"""

    action: str = Field(min_length=1, max_length=64)


class HealthBulkRequest(BaseModel):
    """批量确认 / 稍后提醒；逐条处理，坏 id 只计数不整批失败。"""

    ids: list[str] = Field(default_factory=list)
    op: str = Field(default="ack", pattern="^(ack|snooze)$")
    hours: int = Field(default=24, ge=1, le=168)


@router.get(
    "/health/events",
    summary="健康事件流：上游结构 / 登录 / 凭据 / 供给 / 活动 / 计划任务",
    tags=["基础"],
)
def health_events(request: Request, state: str = "active", limit: int = 200) -> dict[str, Any]:
    """刷新一次本地信号并返回事件流。

    ``state=active``（默认）只返回待处理 / 已确认 / 稍后提醒；``resolved`` 回看已解决；
    ``all`` 两者都给。整个过程只读本地数据，不发任何上游请求。
    """
    if state not in ("active", "resolved", "all"):
        raise HTTPException(status_code=400, detail=f"未知状态：{state}")
    return request.app.state.health.snapshot(state=state, limit=limit)


@router.post(
    "/health/events/{event_id}/ack",
    summary="确认健康事件（不再计入未处理）",
    tags=["基础"],
)
def health_ack(request: Request, event_id: str) -> dict[str, Any]:
    try:
        return request.app.state.health.ack(event_id)
    except HealthCenterError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post(
    "/health/events/{event_id}/snooze",
    summary="稍后提醒健康事件（默认 24 小时）",
    tags=["基础"],
)
def health_snooze(request: Request, event_id: str, hours: int = 24) -> dict[str, Any]:
    try:
        return request.app.state.health.snooze(event_id, hours)
    except HealthCenterError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post(
    "/health/events/{event_id}/act",
    summary="执行事件登记的处置动作（服务端白名单校验）",
    tags=["基础"],
)
def health_act(
    request: Request, event_id: str, body: HealthActRequest
) -> dict[str, Any]:
    try:
        return request.app.state.health.act(event_id, body.action)
    except HealthCenterError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get(
    "/health/events/{event_id}/actions",
    summary="某个事件的处置审计（只读，新的在前）",
    tags=["基础"],
)
def health_event_actions(request: Request, event_id: str, limit: int = 20) -> dict[str, Any]:
    return {
        "items": request.app.state.health.actions(event_id, limit=limit),
    }


@router.get(
    "/health/auto-actions",
    summary="最近的自动处置记录（只读，新的在前）",
    tags=["基础"],
)
def health_auto_actions(request: Request, limit: int = 20) -> dict[str, Any]:
    return request.app.state.health.auto_actions(limit=limit)


@router.post(
    "/health/auto-dispose",
    summary="立即执行一轮自动处置（遵循设置开关与安全上限）",
    tags=["基础"],
)
def health_auto_dispose(request: Request, force: bool = False) -> dict[str, Any]:
    # force=true 只用于用户显式点「立即处置」：即使自动开关关着也执行这一轮，
    # 仍只走白名单动作，仍受 3/20 安全上限约束。
    return request.app.state.health.auto_dispose(force=force)


@router.post(
    "/health/events/bulk",
    summary="批量确认或稍后提醒",
    tags=["基础"],
)
def health_bulk(request: Request, body: HealthBulkRequest) -> dict[str, Any]:
    try:
        return request.app.state.health.bulk(body.ids, op=body.op, hours=body.hours)
    except HealthCenterError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# ---------- 扫码登录（OAuth 采集） ----------


@router.post("/oauth/start", summary="发起 WorkBuddy 扫码登录", tags=["号池"])
def oauth_start(request: Request) -> dict[str, Any]:
    """申请 state + 授权页地址，前端打开后用户扫码，再轮询 /oauth/status 拿结果。"""
    try:
        return request.app.state.oauth.start()
    except Exception as exc:  # noqa: BLE001
        logger.exception("扫码登录发起失败")
        raise HTTPException(status_code=502, detail=f"发起扫码登录失败：{exc}") from exc


@router.get("/oauth/status", summary="轮询扫码登录结果并入库", tags=["号池"])
def oauth_status(request: Request, loginId: str) -> dict[str, Any]:
    """轮询一次。成功时把 token 账号入库（scope=workbuddy-cn，凭据为 oauth-token 形态）。"""
    try:
        result = request.app.state.oauth.poll(loginId)
    except Exception as exc:  # noqa: BLE001
        logger.exception("轮询扫码登录结果失败")
        raise HTTPException(status_code=502, detail=f"轮询扫码登录失败：{exc}") from exc

    if result.get("done") and result.get("result"):
        account_data = result["result"]
        uid = str(account_data.get("uid") or "")
        if not uid:
            return {"done": True, "error": "扫码结果缺少账号标识"}
        display_name = str(
            account_data.get("nickname")
            or account_data.get("email")
            or f"用户 {uid[-8:]}"
        )
        credential = encode_token_payload(account_data)
        upserted = request.app.state.repository.upsert(
            scope="workbuddy-cn",
            external_id=uid,
            display_name=display_name,
            credential=credential,
            credential_kind="oauth_token",
            source="oauth_login",
            # 落库有效期：没有它，自动续期永远不知道该不该动手。
            expires_at=expiry_text("oauth_token", credential),
        )
        return {
            "done": True,
            "result": {
                "created": upserted.created,
                "restored": upserted.restored,
                "account": _account_payload(upserted.account),
            },
        }
    return result


# ---------- Trae 扫码登录（OAuth 采集） ----------


@router.post("/trae/oauth/start", summary="发起 Trae 扫码登录", tags=["号池"])
def trae_oauth_start(request: Request) -> dict[str, Any]:
    """读取 Trae storage.json 的设备身份，占端口起监听，返回授权页地址。"""
    try:
        adapter = request.app.state.adapters.get("trae-cn")
        if adapter is None:
            raise ScopeNotImplemented("作用域 trae-cn 尚未实现")
        storage = adapter.read_storage_json()
        return request.app.state.trae_oauth.start(storage)
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc


@router.get("/trae/oauth/status", summary="轮询 Trae 扫码登录结果并入库", tags=["号池"])
def trae_oauth_status(request: Request, loginId: str) -> dict[str, Any]:
    """轮询一次。成功时把 JWT 账号入库（scope=trae-cn，凭据为 oauth-token 形态）。"""
    try:
        result = request.app.state.trae_oauth.poll(loginId)
    except Exception as exc:  # noqa: BLE001
        logger.exception("轮询 Trae 扫码登录结果失败")
        raise HTTPException(status_code=502, detail=f"轮询 Trae 扫码登录失败：{exc}") from exc

    if result.get("done") and result.get("result"):
        account_data = result["result"]
        uid = str(account_data.get("uid") or "")
        if not uid:
            return {"done": True, "error": "扫码结果缺少账号标识"}
        display_name = str(account_data.get("displayName") or f"账号{uid[-6:]}")
        credential = encode_token_payload(account_data)
        upserted = request.app.state.repository.upsert(
            scope="trae-cn",
            external_id=uid,
            display_name=display_name,
            credential=credential,
            credential_kind="oauth_token",
            source="oauth_login",
            # Trae 的过期时间从 JWT 的 `exp` 读；读不到留空（不猜）。
            expires_at=expiry_text("oauth_token", credential),
        )
        return {
            "done": True,
            "result": {
                "created": upserted.created,
                "restored": upserted.restored,
                "account": _account_payload(upserted.account),
            },
        }
    return result


@router.post("/trae/oauth/cancel", summary="取消 Trae 扫码登录", tags=["号池"])
def trae_oauth_cancel(request: Request, loginId: str) -> dict[str, Any]:
    try:
        cancelled = request.app.state.trae_oauth.cancel(loginId)
    except Exception as exc:  # noqa: BLE001
        logger.exception("取消 Trae 扫码登录失败")
        raise HTTPException(status_code=502, detail=f"取消 Trae 扫码登录失败：{exc}") from exc
    return {"ok": cancelled}


# ---------- 账号 ----------


@router.get("/accounts", summary="列出账号（不含回收站）", tags=["账号"])
def list_accounts(request: Request, scope: str, q: str | None = None) -> dict[str, Any]:
    try:
        accounts = _service(request).list_active(scope, query=q)
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc
    return {"accounts": _accounts_payload(request, accounts)}


@router.get("/accounts/merged", summary="合并号池：多个作用域的账号合成一张表", tags=["账号"])
def list_merged(request: Request, q: str | None = None) -> dict[str, Any]:
    try:
        implemented = [scope.key for scope in all_scopes() if scope.implemented]
        accounts = _service(request).list_merged(implemented, query=q)
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc
    return {"accounts": _accounts_payload(request, accounts)}


@router.post("/accounts/import", summary="导入客户端当前登录的账号", tags=["账号"])
def import_account(request: Request, body: ImportRequest) -> dict[str, Any]:
    try:
        scope = _import_scope(request, body.scope)
        get_scope(scope)
        adapter = request.app.state.adapters.get(scope)
        if adapter is None:
            raise ScopeNotImplemented(f"作用域 {scope} 尚未实现")

        imported = adapter.import_current()
        result = request.app.state.repository.upsert(
            scope=scope,
            external_id=imported.external_id,
            display_name=imported.display_name,
            credential=encode_payload(imported.payload),
            source="local_import",
            expires_at=_detail_expiry(imported.detail),
        )
        # 平台换了 uid 时同一个号会被当成新号，这里按别名把旧条目并掉。
        merged = _service(request).merge_alias_duplicates(
            scope, result.account.external_id, imported.aliases
        )
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc

    return {
        "created": result.created,
        "restored": result.restored,
        "merged": len(merged),
        "account": _account_payload(result.account),
    }


def _detail_expiry(detail: dict[str, str]) -> str | None:
    """适配器从登录态里读出的凭据过期时间（UTC ISO）。

    只有适配器**确实解出来了**才带值：WorkBuddy 的 `$wbEncrypted` 信封要借本机客户端
    protector key 才解得开，Trae 要解 tc 信封；两种都解不出时库里 `expires_at` 保持为空
    —— 界面据此不显示到期行，而不是编一个。
    """
    value = detail.get("expiresAt") if detail else None
    return value.strip() if isinstance(value, str) and value.strip() else None


def _import_scope(request: Request, scope: str | None) -> str:
    """导入账号的作用域：显式传入优先，否则自动探测「哪个已实现客户端已登录」。

    统一号池下前端不关心平台，点「导入」就是导入当前登录的那个号。
    有多个客户端都登录时，取已实现的第一个；都不登录则报错，不静默猜。
    """
    if scope:
        return scope
    for key, adapter in request.app.state.adapters.items():
        if adapter.detect().logged_in:
            return key
    if not _client_host()["desktop"]:
        # 服务端部署本来就没有客户端可登录：别让用户去装一个装不上的东西，
        # 直接指向本工具自己的两个入口。
        raise NotLoggedIn("没有检测到已登录的客户端；服务端部署请用扫码登录或粘贴登录态导入")
    raise NotLoggedIn("没有检测到已登录的客户端，请先在客户端登录后再导入")


@router.post("/accounts/import-json", summary="粘贴 JSON 导入账号（自动识别平台）", tags=["账号"])
def import_json(request: Request, body: JsonImportRequest) -> dict[str, Any]:
    """把登录态 JSON 文本粘贴进号池。

    内容依次交给各平台适配器试解析，第一个认领成功的决定作用域 ——
    前端不需要选平台。解析失败（谁都不认领）返回 400。
    """
    raw = body.content.strip().encode("utf-8")
    try:
        for key, adapter in request.app.state.adapters.items():
            import_json_fn = getattr(adapter, "import_json", None)
            if import_json_fn is None:
                continue
            try:
                imported = import_json_fn(raw)
            except AdapterError:
                continue
            result = request.app.state.repository.upsert(
                scope=key,
                external_id=imported.external_id,
                display_name=imported.display_name,
                credential=encode_payload(imported.payload),
                source="json_import",
                expires_at=_detail_expiry(imported.detail),
            )
            # 平台换了 uid 时同一个号会被当成新号，这里按别名把旧条目并掉。
            merged = _service(request).merge_alias_duplicates(
                key, result.account.external_id, imported.aliases
            )
            break
        else:
            raise ValueError(
                "无法识别内容：不是任何已支持客户端的登录态 JSON"
            )
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc

    return {
        "created": result.created,
        "restored": result.restored,
        "merged": len(merged),
        "account": _account_payload(result.account),
    }


def _has_refresh_token(credential: dict[str, Any]) -> bool:
    value = credential.get("refreshToken") or credential.get("refresh_token")
    return isinstance(value, str) and bool(value.strip())


def _credential_gaps(credential: dict[str, Any]) -> list[str]:
    """凭据缺了哪些字段。只报字段名，不回传内容。

    按凭据形态区分：
    - ``raw-file``（客户端登录态原文，base64 信封）：工具不解密 DPAPI 信封，
      refresh token 就藏在信封里，「不可查」≠「缺」。这类不报字段缺口。
    - ``oauth-token``（扫码明文）：顶层就是明文 token，缺 refresh token 才如实报。
    - 无 ``format`` 字段（历史简化数据）：回退到只看顶层字段。
    """
    if credential.get("format") == "raw-file":
        return []
    gaps: list[str] = []
    access = credential.get("accessToken") or credential.get("access_token")
    if not isinstance(access, str) or not access.strip():
        gaps.append("accessToken")
    if not _has_refresh_token(credential):
        gaps.append("refreshToken")
    return gaps


@router.get(
    "/accounts/credential-health",
    summary="凭据完整性体检：缺 refreshToken 的号过期后会被要求重新登录",
    tags=["账号"],
)
def credential_health(request: Request) -> dict[str, Any]:
    """列出号池里凭据有缺口的账号（合并号池口径）。

    设计上只回答「这个号的凭据够不够长期用」，不返回任何 token 内容：
    refresh token 是上游签发的，本工具补不出来，能做的只有如实告知并引导重新扫码。
    """
    implemented = [scope.key for scope in all_scopes() if scope.implemented]
    repository = request.app.state.repository
    items: list[dict[str, Any]] = []
    try:
        accounts = _service(request).list_merged(implemented)
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc

    failures = repository.probe_failures([account.id for account in accounts])
    probes = repository.probe_records([account.id for account in accounts])
    for account in accounts:
        probe = probes.get(account.id, {})
        try:
            kind, credential = repository.credential_record(account.id)
        except (AccountNotFound, ValueError):
            # 连凭据都取不出来，这本身就是最严重的缺口。
            items.append(
                {
                    "accountId": account.id,
                    "displayName": account.display_name,
                    "scope": account.scope,
                    "credentialState": account.credential_state.value,
                    "credentialKind": "",
                    "gaps": ["credential"],
                    "expiresAt": None,
                    "refreshable": False,
                    "expired": False,
                    "probeFailures": 0,
                    "credentialCheckedAt": probe.get("probedAt") or None,
                    "credentialRefreshedAt": probe.get("lastRefreshAt"),
                    "probeDetail": probe.get("detail") or "",
                    "probeErrorCode": probe.get("lastCode") or "",
                    "nextRetryAt": probe.get("nextRetryAt"),
                    "healthy": False,
                    "reason": "凭据不可读取，需重新导入或登录",
                }
            )
            continue
        gaps = _credential_gaps(credential)
        expires_at = repository.credential_expiries([account.id]).get(account.id)
        moment = parse_expiry(expires_at)
        expired = bool(moment is not None and moment <= datetime.now(UTC))
        relogin = account.credential_state is CredentialState.RELOGIN_REQUIRED
        probe_failures = failures.get(account.id, 0)
        error_code = str(probe.get("lastCode") or "")
        healthy = not gaps and not expired and not relogin
        items.append(
            {
                "accountId": account.id,
                "displayName": account.display_name,
                "scope": account.scope,
                "credentialState": account.credential_state.value,
                "credentialKind": kind,
                "gaps": gaps,
                "expiresAt": expires_at,
                "refreshable": refreshable(kind, credential),
                "expired": expired,
                "probeFailures": probe_failures,
                "credentialCheckedAt": probe.get("probedAt") or None,
                "credentialRefreshedAt": probe.get("lastRefreshAt"),
                "probeDetail": probe.get("detail") or "",
                "probeErrorCode": error_code,
                "nextRetryAt": probe.get("nextRetryAt"),
                "healthy": healthy,
                "reason": (
                    ""
                    if healthy
                    else _health_reason(gaps, expired, relogin, probe_failures, error_code)
                ),
            }
        )

    return {
        "accounts": items,
        "total": len(accounts),
        "withGaps": sum(1 for item in items if not item["healthy"]),
    }


@router.post(
    "/accounts/login-probe",
    summary="登录复检：只读探测登录态是否仍有效（不续期）",
    tags=["账号"],
)
def login_probe(request: Request, body: LoginProbeRequest) -> dict[str, Any]:
    """一键复检只跑探测：401/403 判失效，设备绑定在别处判 blocked，网络错误不下结论。"""
    try:
        return request.app.state.login_probes.probe(body.accountIds or None)
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc


@router.get(
    "/accounts/{account_id}/credential-probes",
    summary="某个号最近的凭据巡检历史",
    tags=["账号"],
)
def credential_probe_history(
    request: Request, account_id: str, limit: int = 20
) -> dict[str, Any]:
    """只读时间线，用于回答「这个号昨天是不是失败过」。不含任何 token。"""
    repository = request.app.state.repository
    try:
        repository.get(account_id)
    except AccountNotFound as exc:
        raise HTTPException(status_code=404, detail="账号不存在") from exc
    items = repository.probe_history(account_id, limit=limit)
    return {"items": items, "total": len(items)}


@router.get(
    "/accounts/{account_id}/timeline",
    summary="账号时间线：巡检 / 切号 / 活动 / 健康事件",
    tags=["账号"],
)
def account_timeline(
    request: Request, account_id: str, limit: int = 40, before: str | None = None
) -> dict[str, Any]:
    """四类记录按时间合并的一页，只读。

    ``before`` 传上一页返回的 ``nextBefore`` 即向更早翻页；响应里不含凭据原文，
    明细统一压成一行并抹掉像 token 的片段。
    """
    repository = request.app.state.repository
    try:
        repository.get(account_id)
    except AccountNotFound as exc:
        raise HTTPException(status_code=404, detail="账号不存在") from exc
    size = max(1, min(int(limit), MAX_LIMIT))
    payload = build_timeline(
        probes=repository.probe_log(account_id, limit=size, before=before),
        switches=repository.switch_jobs_for(account_id, limit=size, before=before),
        activities=repository.activity_runs_for(account_id, limit=size, before=before),
        health=request.app.state.health.account_items(
            account_id, limit=size, before=before
        ),
        account_id=account_id,
        limit=size,
        before=before,
    )
    payload["accountId"] = account_id
    return payload


@router.delete(
    "/accounts/{account_id}/credential-failures",
    summary="清除熔断计数，恢复自动续期",
    tags=["账号"],
)
def clear_credential_failures(request: Request, account_id: str) -> dict[str, Any]:
    """手动解除退避 / 熔断：只清汇总计数，历史时间线保留。"""
    repository = request.app.state.repository
    try:
        repository.get(account_id)
    except AccountNotFound as exc:
        raise HTTPException(status_code=404, detail="账号不存在") from exc
    request.app.state.credential_lifecycle.clear_failures(account_id)
    return {"ok": True}


@router.post(
    "/accounts/{account_id}/credential-diagnose",
    summary="一键诊断：六步找出凭据为什么不能用",
    tags=["账号"],
)
def diagnose_credential(request: Request, account_id: str) -> dict[str, Any]:
    """只读诊断，不续期（续期会轮换 refreshToken）。"""
    repository = request.app.state.repository
    try:
        account = repository.get(account_id)
    except AccountNotFound as exc:
        raise HTTPException(status_code=404, detail="账号不存在") from exc
    return request.app.state.credential_lifecycle.diagnose(account)


#: Trae 续期错误码 → 用户能看懂的一句话。没命中映射的错误码统一提示重新登录。
_TRAE_CODE_REASONS: dict[str, str] = {
    "20101": "refreshToken 已被上游吊销，需重新登录",
    "20324": "refreshToken 已失效，需重新登录",
    "20315": "refreshToken 已失效，需重新登录",
    "20125": "refreshToken 已失效，需重新登录",
    "20126": "refreshToken 已失效，需重新登录",
    "20401": "refreshToken 已失效，需重新登录",
    "20403": "令牌绑定在另一台设备（通常是别处导入的号），需在本机重新登录",
}


def _health_reason(
    gaps: list[str],
    expired: bool,
    relogin: bool,
    probe_failures: int,
    error_code: str = "",
) -> str:
    """给前端的「为什么这个号需要人工处理」一句话。"""
    if error_code in _TRAE_CODE_REASONS:
        return _TRAE_CODE_REASONS[error_code]
    if error_code:
        return f"续期被上游拒绝（code={error_code}），需重新登录"
    if relogin or probe_failures >= 3:
        return "登录已失效，需要重新扫码登录"
    if expired:
        return "凭据已过期，且无法自动续期" if gaps else "凭据已过期，等待自动续期"
    if "refreshToken" in gaps:
        return "缺少 refreshToken，到期后需重新登录"
    return "凭据不完整"


@router.post(
    "/credentials/refresh",
    summary="凭据续期 / 验活：mode=due 只续快到期的，force 全部尝试，check 只验活",
    tags=["账号"],
)
def credentials_refresh(
    request: Request, body: CredentialRefreshRequest
) -> dict[str, Any]:
    """三种模式的唯一入口（号池批量按钮与计划任务共用）。

    返回逐号结论，不含任何 token。部分账号失败不影响其余账号：服务内部逐号
    串行处理，单号异常已被翻译成结果行。
    """
    mode = (body.mode or MODE_DUE).strip()
    if mode not in MODES:
        raise HTTPException(
            status_code=400, detail=f"未知模式：{mode}（只支持 {'/'.join(MODES)}）"
        )
    implemented = [scope.key for scope in all_scopes() if scope.implemented]
    try:
        accounts = _service(request).list_merged(implemented)
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc

    if body.accountIds:
        wanted = list(dict.fromkeys(str(item) for item in body.accountIds if str(item)))
        known = {account.id for account in accounts}
        missing = [item for item in wanted if item not in known]
        if missing:
            raise HTTPException(
                status_code=400,
                detail=f"号池里没有这些账号：{'、'.join(missing)}",
            )
        chosen = set(wanted)
        accounts = [account for account in accounts if account.id in chosen]

    lifecycle: CredentialLifecycleService = request.app.state.credential_lifecycle
    results = lifecycle.sweep(accounts, mode=mode)
    logger.info("凭据巡检（%s）：%s", mode, lifecycle.describe(results, mode))
    return {
        "mode": mode,
        "results": [item.payload() for item in results],
        "summary": lifecycle.summary(results),
    }


@router.get(
    "/diagnostics/login-state",
    summary="登录态诊断：凭据缺口 + 网页版分区归属（只读）",
    tags=["诊断"],
)
def diagnostics_login_state(request: Request) -> dict[str, Any]:
    """把「切号后网页版用不了」这类问题的现场摊开，不做任何写入。

    回答两件事：哪些账号的凭据不完整；客户端为本机哪些账号建过网页版分区
    （分区名里的 uid 就是账号 id）。有分区的号网页版能直接用，没分区的号需要
    在网页版登录一次 —— 后者以前完全没有地方能看出来。
    """
    partitions = webview_state.discover()
    per_uid: dict[str, dict[str, Any]] = {}
    for item in partitions:
        entry = per_uid.setdefault(item.uid, {"uid": item.uid, "purposes": [], "bytes": 0})
        entry["purposes"].append(item.purpose)
        entry["bytes"] += webview_state.partition_bytes(item.path)

    snapshots = []
    if webview_state.snapshot_root().is_dir():
        with contextlib.suppress(OSError):
            snapshots = [
                {
                    "uid": path.name,
                    "bytes": webview_state.snapshot_bytes(path.name),
                    "hasData": webview_state.has_snapshot(path.name),
                }
                for path in webview_state.snapshot_root().iterdir()
                if path.is_dir()
            ]

    try:
        accounts = _service(request).list_merged(
            [scope.key for scope in all_scopes() if scope.implemented]
        )
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc

    # 网页版登录态「没同步」最常见的一个真 bug：分区名里的 uid 与号池 external_id
    # 不是同一个标识（例如登录态 account.uid 为空、号池回落到 uin 手机号）。这里把
    # 磁盘上「对不上任何号池账号」的孤儿分区列出来，方便一眼看出是不是 uid 不一致。
    pool_external_ids = {account.external_id for account in accounts}
    on_disk_uids = set(per_uid)
    snapshot_uids = {s["uid"] for s in snapshots}
    uid_mismatches: list[dict[str, Any]] = [
        {
            "uid": uid,
            "hasSnapshot": uid in snapshot_uids,
            "note": "磁盘上的网页分区 uid 不在任何号池账号的 externalId 里",
        }
        for uid in sorted(on_disk_uids - pool_external_ids)
    ]

    return {
        "sessionDir": str(webview_state.session_dir()),
        "partitionsDir": str(webview_state.partitions_dir()),
        "snapshotRoot": str(webview_state.snapshot_root()),
        "webview": {
            "partitionCount": len(partitions),
            "uids": sorted(per_uid.values(), key=lambda item: item["uid"]),
        },
        "snapshots": sorted(snapshots, key=lambda item: item["uid"]),
        "uidMismatches": uid_mismatches,
        "accounts": [
            {
                "accountId": account.id,
                "displayName": account.display_name,
                "scope": account.scope,
                "externalId": account.external_id,
                "hasWebviewPartition": account.external_id in per_uid,
            }
            for account in accounts
        ],
    }



@router.post(
    "/accounts/export",
    summary="导出选中账号（含登录凭据，可再用 JSON 导入恢复）",
    tags=["账号"],
)
def export_accounts(request: Request, body: AccountExportRequest) -> dict[str, Any]:
    """把选中账号连同**解密后的**登录凭据打包成 JSON 导出包。

    导出物等价于这些账号的登录态，拿到就能直接顶替登录；界面上必须提示妥善保管。
    只导出显式选中的账号，空选择直接 400 —— 不做「默认全量」这种危险兜底。
    """
    account_ids = list(dict.fromkeys(body.accountIds))
    if not account_ids:
        raise HTTPException(status_code=400, detail="请先选择要导出的账号")

    repository = request.app.state.repository
    adapters = request.app.state.adapters
    exported: list[dict[str, Any]] = []
    skipped: list[str] = []
    for account_id in account_ids:
        try:
            account = repository.get(account_id)
            if account.is_deleted:
                skipped.append(account_id)
                continue
            kind, credential = repository.credential_record(account_id)
        except (AccountNotFound, ValueError):
            # 没有凭据的账号无法导入后直接使用，跳过并如实告知数量。
            skipped.append(account_id)
            continue
        # 同一个号可能因平台换 uid 在号池里有多个标识：把别名一起写进包，
        # 换台机器导入时也能认亲并掉旧条目，而不是再长出一条。
        resolve_aliases = getattr(adapters.get(account.scope), "aliases_from_credential", None)
        try:
            aliases = sorted(resolve_aliases(credential)) if resolve_aliases else []
        except Exception:  # noqa: BLE001 - 别名只是增益，解不开就只导出主标识
            aliases = []
        exported.append(
            {
                "scope": account.scope,
                "externalId": account.external_id,
                "displayName": account.display_name,
                "note": account.note,
                # 分组与最近使用时间属于用户自己整理出来的信息，换机恢复时一并带走。
                "group": account.group_name,
                "lastUsedAt": account.last_used_at,
                "credentialKind": kind,
                "credential": credential,
                "aliases": aliases,
                # 导出包里有凭据 ≠ 导回去能长期用：缺 refresh token 的号照样会被要求重新登录。
                # 前端据此在确认弹窗里提前说清楚，别让用户导完才发现。
                "refreshTokenMissing": not _has_refresh_token(credential),
            }
        )

    if not exported:
        raise HTTPException(status_code=400, detail="选中的账号都没有可导出的登录凭据")

    return {
        "format": ACCOUNT_BUNDLE_FORMAT,
        "version": ACCOUNT_BUNDLE_VERSION,
        "exportedAt": now_iso(),
        "accounts": exported,
        "skipped": len(skipped),
    }


@router.post(
    "/accounts/import-bundle",
    summary="导入账号导出包（含登录凭据，恢复为未验证状态）",
    tags=["账号"],
)
def import_account_bundle(request: Request, body: AccountBundleRequest) -> dict[str, Any]:
    """把 `/accounts/export` 的产物导回号池。

    逐条独立处理：某条缺字段或作用域不认识只跳过那一条并记下原因，
    不让一个坏条目把整包都废掉。导入后凭据状态一律回到「未验证」，
    由用户自己切换一次确认真实可用。
    """
    try:
        data = json.loads(body.content)
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=400, detail=f"不是有效的 JSON：{exc.msg}") from exc
    if not isinstance(data, dict) or data.get("format") != ACCOUNT_BUNDLE_FORMAT:
        raise HTTPException(status_code=400, detail="不是本工具导出的账号文件")
    version = data.get("version")
    # 老包照旧能导：v1 没有 group / lastUsedAt，按「本机没有就留空」处理即可。
    if (
        not isinstance(version, int)
        or version < ACCOUNT_BUNDLE_MIN_VERSION
        or version > ACCOUNT_BUNDLE_VERSION
    ):
        raise HTTPException(status_code=400, detail="账号文件版本不受支持，请用当前版本重新导出")
    items = data.get("accounts")
    if not isinstance(items, list) or not items:
        raise HTTPException(status_code=400, detail="账号文件里没有可导入的账号")

    repository = request.app.state.repository
    service = _service(request)
    adapters = request.app.state.adapters
    imported = created = restored = merged = 0
    errors: list[str] = []
    for index, item in enumerate(items, start=1):
        try:
            if not isinstance(item, dict):
                raise ValueError("条目不是对象")
            scope = require_implemented(str(item.get("scope") or "")).key
            external_id = str(item.get("externalId") or "").strip()
            display_name = str(item.get("displayName") or "").strip()
            credential = item.get("credential")
            if not external_id or not display_name:
                raise ValueError("缺少账号标识或显示名")
            if not isinstance(credential, dict) or not credential:
                raise ValueError("缺少登录凭据")
            result = repository.upsert(
                scope=scope,
                external_id=external_id,
                display_name=display_name,
                credential=credential,
                credential_kind=str(item.get("credentialKind") or "session"),
                source="json_bundle",
            )
            note = str(item.get("note") or "").strip()
            account = result.account
            if note and note != account.note:
                account = repository.update_note(account.id, note)
            # 分组是用户手工归类：本机已有归类时不覆盖，只补空。
            group = str(item.get("group") or "").strip()
            if group and not account.group_name:
                account = repository.update_group(account.id, group)
            # 最近使用时间只在本地完全没有记录时补：本机有更新的时间就别改旧。
            last_used = str(item.get("lastUsedAt") or "").strip()
            if last_used and not account.last_used_at:
                repository.touch_last_used(account.id, last_used)
            # 导出包里可能是账号融合前的旧 uid，凭据里解得出别名就顺手并掉。
            # 包内自带的 aliases 是导出端已知的标识，两个来源取并集更不容易漏。
            resolve_aliases = getattr(adapters.get(scope), "aliases_from_credential", None)
            aliases: tuple[str, ...] = ()
            if resolve_aliases is not None:
                aliases = tuple(resolve_aliases(credential) or ())
            packed = item.get("aliases")
            if isinstance(packed, list):
                aliases = tuple(dict.fromkeys((*aliases, *(str(a) for a in packed if a))))
            merged += len(
                service.merge_alias_duplicates(
                    scope, result.account.external_id, aliases
                )
            )
            imported += 1
            created += int(result.created)
            restored += int(result.restored)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"第 {index} 条：{exc}")

    if not imported:
        raise HTTPException(status_code=400, detail=errors[0] if errors else "没有账号被导入")
    return {
        "total": len(items),
        "imported": imported,
        "created": created,
        "restored": restored,
        "merged": merged,
        "failed": len(errors),
        "errors": errors,
    }


@router.get(
    "/accounts/duplicates",
    summary="号池同号探测（只读，给列表打角标）",
    tags=["账号"],
)
def account_duplicates(request: Request) -> dict[str, Any]:
    """列出「同一个号在号池里有多条记录」的分组。

    只读，不写任何数据，也不访问上游：解不出别名时不会误报。号池列表用它打
    「同号 ×N」角标并就地合并；这个接口失败时前端应当静默降级，列表本身
    不该因为探测失败而不可用。
    """
    try:
        implemented = [scope.key for scope in all_scopes() if scope.implemented]
        groups = request.app.state.duplicates.groups(
            _service(request).list_merged(implemented)
        )
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc
    return {"groups": groups, "count": len(groups)}


@router.post(
    "/accounts/merge",
    summary="合并同一个号的多个条目（保留一条，其余进回收站）",
    tags=["账号"],
)
def merge_accounts(request: Request, body: AccountMergeRequest) -> dict[str, Any]:
    """把体检发现的同号条目合成一条。

    保留哪一条由后端按「最近使用 → 最近更新」统一决定，和体检里显示的一致；
    其余条目软删除（可找回），其活动流水 / 续期探测 / 会话同步缓存改挂到保留条。
    ``fields`` 非空时按用户逐字段选的来源覆盖保留条（目前只开放备注 / 分组）。
    """
    repository = request.app.state.repository
    try:
        originals = [snapshot(repository.get(item)) for item in body.accountIds]
        keeper, merged = _service(request).merge_accounts(body.scope, body.accountIds)
        fused: dict[str, str] = {}
        members = set(body.accountIds)
        for field, source_id in body.fields.items():
            if source_id not in members or field not in ("note", "groupName"):
                continue
            source = repository.get(source_id)
            if field == "note":
                keeper = repository.update_note(keeper.id, source.note)
            else:
                keeper = repository.update_group(keeper.id, source.group_name)
            fused[field] = source_id
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc
    request.app.state.pool_audit.record(
        ACTION_MERGE,
        account_ids=[keeper.id, *(item.id for item in merged)],
        before=originals,
        after=[snapshot(keeper)],
        note=f"合并同号 {len(merged) + 1} 条 → {keeper.display_name}",
        extra={"trashed": [item.id for item in merged], "fused": fused},
    )
    return {
        "scope": keeper.scope,
        "keepId": keeper.id,
        "merged": len(merged),
        "trashed": [item.id for item in merged],
        "fused": fused,
        "account": _account_payload(keeper),
    }


@router.post(
    "/accounts/refresh",
    summary="一键刷新号池：余额 + 登录态 + 客户端资料（昵称 / 头像）",
    tags=["账号"],
)
def refresh_accounts(request: Request, body: AccountRefreshRequest) -> dict[str, Any]:
    """把「号池里显示的是不是现在还成立」这件事一次问清楚。

    三个数据源各有各的时效：余额要问上游、登录态要探测、昵称头像只有本机客户端
    知道。前端进号池时调这个接口，就不必分别打四个接口再自己拼时间戳。

    返回里带 ``accounts``：刷新后的完整列表，前端直接整表替换，省掉一次
    ``/accounts/merged`` 往返（也避免两次响应交错覆盖出新旧混搭的列表）。
    """
    try:
        report = request.app.state.pool_refresh.refresh(
            list(dict.fromkeys(body.accountIds)) or None, profile=body.profile
        )
        implemented = [scope.key for scope in all_scopes() if scope.implemented]
        accounts = _service(request).list_merged(implemented)
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc
    return {"report": report, "accounts": _accounts_payload(request, accounts)}


@router.get(
    "/accounts/{account_id}/avatar",
    summary="账号头像（本地缓存，平台没给头像时 404）",
    tags=["账号"],
)
def account_avatar(request: Request, account_id: str) -> FileResponse:
    """从本机头像缓存里读一张图。

    头像由刷新流程从平台拉下来存在 ``$CHAIERWW_HOME/avatars``，这里只做读取：
    界面用 ``avatarUrl`` 直接当 ``<img src>``，没头像时拿 404 并显示首字母。
    """
    repository = request.app.state.repository
    try:
        account = repository.get(account_id)
    except AccountNotFound as exc:
        raise HTTPException(status_code=404, detail="账号不存在") from exc
    path = _avatar_file(request, account)
    if path is None:
        raise HTTPException(status_code=404, detail="这个账号还没有头像")
    return FileResponse(
        path,
        headers={"Cache-Control": "private, max-age=86400"},
    )


def _avatar_file(request: Request, account: Account) -> Path | None:
    """把库里记的相对/绝对路径还原成实际文件，并确认文件还在。"""
    raw = (account.avatar_path or "").strip()
    if not raw:
        return None
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = Path(request.app.state.home) / candidate
    return candidate if candidate.is_file() else None


@router.get("/accounts/credits", summary="查询各账号积分余额与到期时间", tags=["账号"])
def account_credits(
    request: Request, refresh: bool = False, accountIds: str | None = None
) -> dict[str, Any]:
    """一次返回合并号池里所有账号的积分摘要（可用 accountIds 限定范围）。

    ``available=False`` 表示该账号凭据形态查不了（不是 0 积分）——
    前端必须按「未知」渲染，不能显示 0。
    """
    try:
        implemented = [scope.key for scope in all_scopes() if scope.implemented]
        accounts = _service(request).list_merged(implemented)
        if accountIds:
            wanted = {item.strip() for item in accountIds.split(",") if item.strip()}
            accounts = [a for a in accounts if a.id in wanted]
        infos = request.app.state.credits.query_many(accounts, force=refresh)
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc
    return {"credits": {account_id: info.payload() for account_id, info in infos.items()}}


@router.get("/activities/catalog", summary="活动目录（静态清单，零网络）", tags=["活动"])
def list_activity_catalog() -> dict[str, Any]:
    """返回本工具**认识**的全部活动项，不访问上游、不读账号。

    已结束的活动（``endsAt`` 已过）不会出现在这里：页面骨架按同一份清单渲染，
    不该再铺出「开学季」这种已经结束的卡片。历史运行记录仍按库里的 key 展示标题。
    """
    entries = available_catalog()
    return {
        "entries": [dict(entry) for entry in entries],
        "version": OFFICIAL_CATALOG_VERSION,
        "updatedAt": OFFICIAL_CATALOG_UPDATED_AT,
        "disclaimer": OFFICIAL_DISCLAIMER,
    }


@router.get(
    "/activities/coverage",
    summary="活动覆盖探测（本机单账号，只读）",
    tags=["活动"],
)
def activity_coverage(request: Request, account: str | None = None) -> dict[str, Any]:
    """用本机一个账号跑一次只读探测，输出「目录外条目清单」。

    只做检测，不代做任何活动、不改凭据状态；报告落地由调用方（设置页脚本）
    写进 docs，接口本身不碰文件系统。
    """
    accounts = _activities_accounts(request, account)
    if not accounts:
        raise HTTPException(status_code=400, detail="号池里没有可探测的账号")
    detected = request.app.state.activities.detect(accounts[:1], force=True)
    return coverage_report(detected)


@router.get("/activities", summary="检测各账号的活动状态", tags=["活动"])
def list_activities(
    request: Request, refresh: bool = False, accountIds: str | None = None
) -> dict[str, Any]:
    """一次返回号池里所有账号的活动状态（可用 accountIds 限定范围）。

    ``detectable=False`` 表示这个账号的凭据形态查不了活动（不是「没有活动」）——
    前端要按「不可查」渲染并给出原因，不能显示成「全部完成」。

    ``campaigns`` 是活动级聚合：前端卡片直接渲染，不再自己做二次统计。
    """
    try:
        accounts = _activities_accounts(request, accountIds)
        detected = drop_ended(request.app.state.activities.detect(accounts, force=refresh))
        try:
            # 顺带留一份截止快照：只存状态与周期，失败不影响本次检测结果。
            record_snapshots(request.app.state.conn, detected)
        except Exception:  # noqa: BLE001
            logger.exception("活动截止快照写入失败")
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc
    return {
        "accounts": [item.payload() for item in detected],
        "summary": summarize(detected),
        "campaigns": summarize_campaigns(detected),
        # 与概览侧栏同一口径的速览：执行完 / 重新检测后前端直接回写，
        # 不必再打一次 overview，也就不会出现「执行过了侧栏还挂着待做 N」。
        "pulse": activity_pulse(detected),
        "detectedAt": datetime.now(UTC).isoformat(timespec="seconds"),
    }


def _activity_key_filter(payload: ActivityRunRequest | None) -> set[str] | None:
    """把请求里的 ``keys`` 收敛成白名单集合；空列表/未知 key 直接 400。

    已结束的活动同样拒绝执行：``endsAt`` 过了以后上游不再发奖励，继续代做
    只会得到一串业务失败，还会让它继续出现在页面上。

    ``workbuddy.growth_tasks.<code>`` 这类任务级子 key 是合法的：先并回父活动
    做目录/有效期校验，再原样保留，让执行侧能精确到那一项任务。
    """
    if payload is None or payload.keys is None:
        return None
    if not payload.keys:
        raise HTTPException(status_code=400, detail="keys 不能为空列表；省略表示全部活动")
    unknown = sorted(key for key in set(payload.keys) if root_key(key) not in ACTIVITY_KEYS)
    if unknown:
        raise HTTPException(status_code=400, detail=f"未知活动 key：{'、'.join(unknown)}")
    ended = sorted(
        key for key in set(payload.keys) if root_key(key) not in available_keys()
    )
    if ended:
        raise HTTPException(
            status_code=400, detail=f"活动已结束，不再提供运行：{'、'.join(ended)}"
        )
    return set(payload.keys)


@router.post("/activities/run", summary="一键执行可自动完成的活动", tags=["活动"])
def run_activities(
    request: Request, payload: ActivityRunRequest | None = None
) -> dict[str, Any]:
    """执行每个账号上「可自动 + 未完成」的活动；已完成的自动跳过并说明原因。

    每日签到、以及**有动作表覆盖**的成长任务会被代做（纯 API 上报 + 领奖）；
    expert/skill/小程序族等需要真实客户端操作的任务仍标「需手动」，不在范围。

    ``keys`` 只执行指定活动（活动详情里的「执行本活动」）；省略则全量执行。
    """
    keys = _activity_key_filter(payload)
    # 全量执行 = 当前可用的全部活动。已结束的条目即使上游还返回数据，也不再代做。
    run_keys = keys if keys is not None else set(available_keys())
    try:
        accounts = _activities_accounts(request, None)
        if payload and payload.accountIds:
            wanted = set(payload.accountIds)
            accounts = [item for item in accounts if item.id in wanted]
        report = request.app.state.activities.run(accounts, keys=run_keys)
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc
    summary = report.get("summary", {})
    logger.info(
        "一键执行活动：账号 %s 个，成功 %s，跳过 %s，失败 %s",
        len(accounts),
        summary.get("ok", 0),
        summary.get("skipped", 0),
        summary.get("failed", 0),
    )
    return report


@router.get(
    "/activities/catalog-version",
    summary="活动目录版本对比（当前版本 vs 上次执行时的版本）",
    tags=["活动"],
)
def activity_catalog_version(request: Request) -> dict[str, Any]:
    """``changed=True`` 只表示「上次执行用的目录和现在不同」，用于页面顶部提示。"""
    return request.app.state.activities.catalog_version_state()


@router.post(
    "/activities/rerun",
    summary="重跑最近一次失败的 (账号, 活动) 组合",
    tags=["活动"],
)
def rerun_activities(
    request: Request, payload: ActivityRerunRequest | None = None
) -> dict[str, Any]:
    """只重跑今天最近一次确实失败的项；不在失败集合里的组合会被忽略并计数。"""
    pairs = None
    if payload is not None and payload.items:
        pairs = [(item.accountId, item.key) for item in payload.items]
    try:
        accounts = _activities_accounts(request, None)
        report = request.app.state.activities.rerun_failed(accounts, pairs)
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc
    return report


@router.get(
    "/activities/runs",
    summary="最近的活动执行流水（按天，新的在前）",
    tags=["活动"],
)
def list_activity_runs(request: Request, days: int = 7, limit: int = 500) -> dict[str, Any]:
    """回看「今天到底做了什么 / 为什么失败」。

    流水只记每轮最终结论（重试轮的结论顶替首轮），不存 token、不存响应原文。
    """
    repository = request.app.state.repository
    span = max(1, min(int(days), 90))
    since = (datetime.now(UTC) - timedelta(days=span - 1)).date().isoformat()
    try:
        rows = repository.activity_runs(since, limit=max(1, min(int(limit), 2000)))
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc
    # 流水里的 key 可能比目录更细（连签拆成礼包 / 补签 / 兑换 / 抽奖）或已下架：
    # 标题统一由 activities 解析；「已结束」按归属活动判断，避免子步骤误标。
    ended = ACTIVITY_KEYS - available_keys()
    for row in rows:
        key = str(row.get("key") or "")
        row["title"] = activity_run_title(key)
        row["ended"] = activity_run_group(key) in ended
    return {"since": since, "runs": rows}


@router.get(
    "/activities/today",
    summary="今日活动成效（把跳过拆成做完 / 上游暂无 / 缺前置 / 检测失败）",
    tags=["活动"],
)
def activity_today(request: Request) -> dict[str, Any]:
    """回答「今天到底做成了什么」，而不是只回一个「跳过 22」。

    只读本地流水，不发任何上游请求。跳过的原因用与执行时同一套
    ``classify_skip`` 归并，保证概览与活动页口径一致。
    """
    today = datetime.now(UTC).astimezone().date()
    day = today.isoformat()
    try:
        rows = request.app.state.repository.activity_runs(day, limit=2000)
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc

    names = {
        account.id: account.display_name for account in _activities_accounts(request, None)
    }
    # 同一天同一活动会被计划任务跑多轮（签到 / 补跑 / 手动重跑），流水是追加的。
    # 统计必须以「最终结论」为准：先按 (账号, 活动) 取最新一条；
    # 只要当天成功过一次，之后的检测失败就不再把这项翻回失败。
    latest: dict[tuple[str, str], dict[str, Any]] = {}
    succeeded: set[tuple[str, str]] = set()
    reward = 0.0
    reward_by_account: dict[str, float] = {}
    for row in rows:  # repository 已按 at DESC 返回，先到即最新
        account_id = str(row.get("accountId") or "")
        run_key = str(row.get("key") or "")
        pair = (account_id, run_key)
        item_reward = max(0.0, float(row.get("reward") or 0))
        reward += item_reward
        reward_by_account[account_id] = reward_by_account.get(account_id, 0.0) + item_reward
        if str(row.get("status") or "") == "ok":
            succeeded.add(pair)
        latest.setdefault(pair, row)

    reasons = {reason: 0 for reason in SKIP_REASONS}
    by_account: dict[str, dict[str, Any]] = {}
    by_key: dict[str, dict[str, Any]] = {}
    total = {"ok": 0, "skipped": 0, "failed": 0}
    for row in latest.values():
        account_id = str(row.get("accountId") or "")
        # 子步骤（连签礼包 / 补签 / 兑换 / 抽奖）并回父活动，
        # 今日成效按活动卡片口径统计，不额外制造五条「伪活动」。
        activity_key = activity_run_group(str(row.get("key") or ""))
        status = str(row.get("status") or "")
        if (account_id, str(row.get("key") or "")) in succeeded:
            # 当天成功过就以成功为准：后续补跑多半是「今日已签到」或网关抖动。
            status = "ok"
        if status in total:
            total[status] += 1
        account = by_account.setdefault(
            account_id,
            {
                "accountId": account_id,
                "displayName": names.get(account_id, account_id),
                "ok": 0,
                "skipped": 0,
                "failed": 0,
                "done": 0,
                "reward": 0.0,
            },
        )
        keyed = by_key.setdefault(
            activity_key,
            {
                "key": activity_key,
                "title": activity_run_title(activity_key),
                "ok": 0,
                "skipped": 0,
                "failed": 0,
                "done": 0,
            },
        )
        if status in ("ok", "skipped", "failed"):
            account[status] += 1
            keyed[status] += 1
        if status == "skipped":
            reason = classify_skip(str(row.get("message") or ""))
            reasons[reason] += 1
            if reason == "done":
                account["done"] += 1
                keyed["done"] += 1
    for account_id, acc in by_account.items():
        acc["reward"] = round(reward_by_account.get(account_id, 0.0), 2)

    # 失败明细：与「补跑」用的是同一份判定（`activity_failures`），
    # 前端拿 `key` 原样回传就能精确重跑这一项，不必自己再归并流水。
    try:
        failure_rows = request.app.state.repository.activity_failures(day)
    except Exception:  # noqa: BLE001 - 明细读不到只影响清单，汇总照常返回
        failure_rows = []
    failures = [
        {
            "accountId": str(item.get("accountId") or ""),
            "displayName": names.get(
                str(item.get("accountId") or ""), str(item.get("accountId") or "")
            ),
            "key": str(item.get("key") or ""),
            "groupKey": activity_run_group(str(item.get("key") or "")),
            "title": activity_run_title(str(item.get("key") or "")),
            "message": str(item.get("message") or ""),
            "reason": classify_failure(str(item.get("message") or "")),
            "at": str(item.get("at") or ""),
        }
        for item in failure_rows
        if item.get("accountId") and item.get("key")
    ]
    failures.sort(key=lambda item: str(item["at"]), reverse=True)
    # 分类计数：前端按类聚合与「补跑这一类」都读它，不在前端再判一次。
    failure_reasons = {reason: 0 for reason in FAILURE_REASONS}
    for item in failures:
        failure_reasons[item["reason"]] += 1

    return {
        "day": day,
        "total": len(latest),
        **total,
        "reward": round(reward, 2),
        "reasons": reasons,
        "failures": failures,
        "failureReasons": failure_reasons,
        "accounts": sorted(
            by_account.values(),
            key=lambda item: (-int(item["ok"]), str(item["displayName"])),
        ),
        "byKey": sorted(
            by_key.values(),
            key=lambda item: (-int(item["ok"]), str(item["title"])),
        ),
    }


@router.get(
    "/activities/history",
    summary="按天聚合的活动执行趋势（默认最近 30 天）",
    tags=["活动"],
)
def activity_history(
    request: Request, days: int = 30, key: str | None = None
) -> dict[str, Any]:
    """给活动详情抽屉画 14/30 天趋势用。

    只返回有记录的组合，缺失的天由前端补零；``key`` 省略时返回目录内全部活动。
    """
    span = max(1, min(int(days), 90))
    if key and key not in ACTIVITY_KEYS:
        raise HTTPException(status_code=400, detail=f"未知活动 key：{key}")
    today = datetime.now(UTC).date()
    since = (today - timedelta(days=span - 1)).isoformat()
    repository = request.app.state.repository
    try:
        # 父活动（如连签）在流水里拆成子步骤：查询时一并带上，详情趋势才不会显示 0。
        rows = repository.activity_history(since, activity_run_keys(key) if key else None)
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc

    wanted = [key] if key else [entry["key"] for entry in available_catalog()]
    buckets: dict[str, dict[str, dict[str, float]]] = {
        item: {} for item in wanted
    }
    for row in rows:
        # 连签的子步骤（礼包 / 补签 / 兑换 / 抽奖）并回「连签里程」，
        # 否则详情抽屉的趋势图只统计父 key，看起来像「执行了但图上是 0」。
        activity_key = activity_run_group(str(row["key"]))
        if activity_key not in buckets:
            buckets[activity_key] = {}
        day = str(row["day"])
        slot = buckets[activity_key].setdefault(
            day, {"ok": 0.0, "skipped": 0.0, "failed": 0.0, "reward": 0.0}
        )
        status = str(row["status"])
        field = status if status in ("ok", "skipped", "failed") else None
        if field:
            slot[field] += float(row["count"])
        slot["reward"] += float(row["reward"] or 0)

    series = []
    for activity_key in wanted:
        days_payload = [
            {
                "day": day,
                "ok": int(values["ok"]),
                "skipped": int(values["skipped"]),
                "failed": int(values["failed"]),
                "reward": values["reward"],
            }
            for day, values in sorted(buckets.get(activity_key, {}).items())
        ]
        series.append(
            {
                "key": activity_key,
                "days": days_payload,
                "ok": sum(item["ok"] for item in days_payload),
                "skipped": sum(item["skipped"] for item in days_payload),
                "failed": sum(item["failed"] for item in days_payload),
                "reward": sum(item["reward"] for item in days_payload),
            }
        )
    return {"days": span, "since": since, "until": today.isoformat(), "series": series}


@router.get(
    "/activities/rewards",
    summary="活动收益总览（只统计本工具执行记录里的奖励）",
    tags=["活动"],
)
def activity_rewards(request: Request, days: int = 7) -> dict[str, Any]:
    """今日 / 近期活动收益与 Top 账号、Top 活动。

    口径：只统计 ``activity_runs.reward``，即本工具代做并记录下来的奖励；
    手动领取与上游直接发放不计入。界面必须把这条写明，避免被当成账号总收益。
    """
    span = max(1, min(int(days), 30))
    today = datetime.now(UTC).date()
    since_day = (today - timedelta(days=span - 1)).isoformat()
    try:
        rows = request.app.state.repository.activity_rewards(since_day)
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc

    names = {account.id: account.display_name for account in _activities_accounts(request, None)}
    bucket: dict[str, float] = {}
    by_account: dict[str, float] = {}
    by_key: dict[str, float] = {}
    total = 0.0
    for row in rows:
        reward = float(row["reward"] or 0)
        if reward <= 0:
            continue
        day = str(row["day"])
        account_id = str(row["accountId"])
        # 子步骤奖励并回父活动，收益榜与活动卡片保持同一口径。
        key = activity_run_group(str(row["key"]))
        total += reward
        bucket[day] = bucket.get(day, 0.0) + reward
        by_account[account_id] = by_account.get(account_id, 0.0) + reward
        by_key[key] = by_key.get(key, 0.0) + reward

    days_series = []
    for offset in range(span):
        day = (today - timedelta(days=span - 1 - offset)).isoformat()
        days_series.append({"day": day, "reward": round(bucket.get(day, 0.0), 2)})

    top_accounts = sorted(by_account.items(), key=lambda item: item[1], reverse=True)[:5]
    top_keys = sorted(by_key.items(), key=lambda item: item[1], reverse=True)[:5]
    return {
        "since": since_day,
        "until": today.isoformat(),
        "days": span,
        "total": round(total, 2),
        "today": round(bucket.get(today.isoformat(), 0.0), 2),
        "daysSeries": days_series,
        "byAccount": [
            {
                "accountId": account_id,
                "displayName": names.get(account_id, account_id),
                "reward": round(reward, 2),
            }
            for account_id, reward in top_accounts
        ],
        "byKey": [
            {"key": key, "title": activity_run_title(key), "reward": round(reward, 2)}
            for key, reward in top_keys
        ],
    }


def _activities_accounts(request: Request, accountIds: str | None) -> list[Account]:
    implemented = [scope.key for scope in all_scopes() if scope.implemented]
    accounts = _service(request).list_merged(implemented)
    if accountIds:
        wanted = {item.strip() for item in accountIds.split(",") if item.strip()}
        accounts = [item for item in accounts if item.id in wanted]
    return accounts


@router.get("/usage", summary="各账号请求与积分消耗的合并视图", tags=["用量"])
def list_usage(
    request: Request, refresh: bool = False, accountIds: str | None = None
) -> dict[str, Any]:
    """一次返回号池里所有账号的用量（可用 accountIds 限定范围）。

    ``detectable=False`` 表示这个账号查不了用量（不是「没用过」）。
    请求侧只有 WorkBuddy 有逐请求明细；Trae 只有积分消耗摘要。
    前端必须如实标注这两点。
    """
    try:
        accounts = _activities_accounts(request, accountIds)
        detected = request.app.state.usage.query_many(accounts, force=refresh)
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc
    return {
        "accounts": [item.payload() for item in detected],
        "summary": summarize_usage(detected),
    }


@router.get(
    "/usage/net-value",
    summary="净收益：活动收益 − 积分消耗（同平台账本）",
    tags=["用量"],
)
def usage_net_value(request: Request, days: int = 7) -> dict[str, Any]:
    """按账号给出「收益 − 消耗」与当日消耗异常判定。

    口径与 ``domain/net_value.py`` 顶部注释、``docs/USAGE-NET-VALUE.md`` 同源：
    收益只算本工具代做并记录的奖励；消耗取上游计费积分。Trae 只有累计消耗，
    算不出窗口内消耗，行里 ``net`` 为 null 并写明原因；读不到的号同样留空，不填 0。
    """
    span = max(1, min(int(days), MAX_NET_WINDOW))
    today = datetime.now(UTC).date()
    since_day = (today - timedelta(days=span - 1)).isoformat()
    try:
        accounts = _activities_accounts(request, None)
        detected = request.app.state.usage.query_many(accounts)
        reward_rows = request.app.state.repository.activity_rewards(since_day)
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc

    rewards: dict[str, float] = {}
    for row in reward_rows:
        reward = float(row["reward"] or 0)
        if reward <= 0:
            continue
        account_id = str(row["accountId"])
        rewards[account_id] = rewards.get(account_id, 0.0) + reward
    return build_net_value(detected, rewards, today=today, days=span)


@router.get(
    "/usage/requests/{request_id}",
    summary="某次计费请求在本机的对话正文",
    tags=["用量"],
)
def usage_request_turn(request: Request, request_id: str, accountId: str) -> dict[str, Any]:
    """把一条云端计费明细还原成「当时聊了什么」。

    依据：云端 ``requestId`` == 本机 jsonl 的
    ``providerData.conversationRequestId``。归属校验与会话正文一致 —— 只允许读
    该账号自己名下的会话；找不到对应对话时 ``available=False`` + 原因，不编造。
    """
    try:
        account = _service(request).by_id(accountId)
        _require_session_platform(account)
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc

    meta = conversations_for_user(account.external_id or "")
    turn = read_turn(request_id, allowed=set(meta))
    if turn.conversation_id is None or turn.conversation_id not in meta:
        return {
            "accountId": accountId,
            "requestId": request_id,
            "found": False,
            "conversationId": None,
            "title": "",
            "cwd": "",
            "messages": [],
            "truncated": False,
            "error": turn.error or "这条请求不属于该账号，或本机没有对应会话",
        }
    title, cwd = meta[turn.conversation_id]
    return {
        "accountId": accountId,
        "requestId": request_id,
        "found": turn.available,
        "conversationId": turn.conversation_id,
        "title": title,
        "cwd": cwd,
        "messages": list(turn.messages),
        "truncated": turn.truncated,
        "error": turn.error,
    }


@router.get("/usage/turns", summary="批量取多条计费请求在本机的对话摘要", tags=["用量"])
def usage_turns_brief(request: Request, accountId: str, ids: str = "") -> dict[str, Any]:
    """明细表一次拉一页的对话摘要（首条提问 + 末条回答）。

    单独做一个批量口而不是逐行点开，是为了让明细表直接看到「聊了什么」；
    正文仍走 ``/usage/requests/{id}``，这里只给截断后的摘要。
    """
    try:
        account = _service(request).by_id(accountId)
        _require_session_platform(account)
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc

    wanted = [item.strip() for item in ids.split(",") if item.strip()]
    meta = conversations_for_user(account.external_id or "")
    allowed = set(meta)
    briefs = read_turns_brief(wanted, allowed=allowed)
    return {
        "accountId": accountId,
        "turns": {
            key: {**value, "title": meta.get(value["conversationId"] or "", ("", ""))[0]}
            for key, value in briefs.items()
            if value["conversationId"] in allowed
        },
    }


@router.get(
    "/sessions/{account_id}/{conversation_id}/messages",
    summary="读一条会话的完整对话正文",
    tags=["会话"],
)
def conversation_messages(
    request: Request, account_id: str, conversation_id: str
) -> dict[str, Any]:
    """读某账号下某条会话的对话正文（user / assistant 气泡）。

    归属校验：会话必须属于该账号（`sessions.user_id` == 账号 `externalId`），
    否则 404 —— 避免凭会话 id 越权读到别的账号的聊天记录。正文文件缺失时返回空
    列表（「没有聊天记录」），**不是**错误。
    """
    try:
        account = _service(request).by_id(account_id)
        _require_session_platform(account)
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc
    owner = conversation_owner(conversation_id)
    if owner is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    if owner != (account.external_id or ""):
        raise HTTPException(status_code=404, detail="该会话不属于此账号")
    return {
        "accountId": account_id,
        "conversationId": conversation_id,
        "messages": read_conversation_messages(conversation_id),
    }


def _require_session_platform(account: Account) -> None:
    """会话数据是 WorkBuddy 专有；Trae 账号明确拒绝，而不是给出空的会话结果。"""
    platform = _platform_of(account.scope)
    if platform != "workbuddy":
        raise SessionMigrationError(
            f"{account.display_name} 是 {platform} 账号，该平台不提供会话数据"
        )


@router.get("/accounts/stats", summary="按凭据状态统计账号数量", tags=["账号"])
def account_stats(request: Request, scope: str) -> dict[str, Any]:
    """按凭据状态统计账号。

    保留的公开 HTTP 接口：脚本与外部集成按 scope 取一个数，不必拉整张号池。
    前端号池页已改用合并列表自带的统计，但这里不随页面下线 —— 删掉会破坏外部调用方。
    """
    try:
        summary = _service(request).summary(scope)
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc
    return {
        "scope": summary.scope,
        "total": summary.total,
        "usable": summary.usable,
        "reloginRequired": summary.relogin_required,
        "unknown": summary.unknown,
    }


@router.get(
    "/accounts/recycle-bin",
    summary="列出回收站中的账号（scope 不传=合并号池口径）",
    tags=["账号"],
)
def recycle_bin(request: Request, scope: str | None = None) -> dict[str, Any]:
    """回收站列表。

    `scope` 改为可选：号池页是合并号池，拿不到单一平台，以前必须传 scope 导致这个
    接口在界面上根本无法调用。剩余天数由后端算，前端不再重复做日期运算。
    """
    recycle_days = int(getattr(request.app.state.settings, "recycle_days", 30))
    try:
        accounts = _service(request).list_recycle_bin(scope)
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc
    return {
        "accounts": [
            {
                **_account_payload(account),
                "daysLeft": _recycle_days_left(account.deleted_at, recycle_days),
            }
            for account in accounts
        ]
    }


def _recycle_days_left(deleted_at: str | None, limit: int) -> int:
    """距自动清理还剩几天。算不出来就按「满额」处理 —— 宁可多给几天，不要虚报已过期。"""
    if not deleted_at:
        return limit
    try:
        removed = datetime.fromisoformat(deleted_at.replace("Z", "+00:00"))
    except ValueError:
        return limit
    if removed.tzinfo is None:
        removed = removed.replace(tzinfo=UTC)
    elapsed = (datetime.now(UTC) - removed).days
    return max(0, limit - elapsed)


@router.patch("/accounts/{account_id}/note", summary="修改账号备注", tags=["账号"])
def update_note(request: Request, account_id: str, body: NoteRequest) -> dict[str, Any]:
    try:
        before = snapshot(request.app.state.repository.get(account_id))
        account = _service(request).set_note(account_id, body.note)
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc
    request.app.state.pool_audit.record(
        ACTION_NOTE,
        account_ids=[account_id],
        before=[before],
        after=[snapshot(account)],
        note="修改备注",
    )
    return _account_payload(account)


@router.patch("/accounts/{account_id}/group", summary="修改账号分组", tags=["账号"])
def update_group(request: Request, account_id: str, body: GroupRequest) -> dict[str, Any]:
    try:
        before = snapshot(request.app.state.repository.get(account_id))
        account = _service(request).set_group(account_id, body.group)
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc
    request.app.state.pool_audit.record(
        ACTION_GROUP,
        account_ids=[account_id],
        before=[before],
        after=[snapshot(account)],
        note=f"改分组 → {body.group.strip() or '未分组'}",
    )
    return _account_payload(account)


@router.delete("/accounts/{account_id}", summary="把账号移入回收站（软删除）", tags=["账号"])
def delete_account(request: Request, account_id: str) -> dict[str, Any]:
    try:
        _service(request).delete(account_id)
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc
    return {"ok": True}


@router.post("/accounts/{account_id}/restore", summary="从回收站恢复账号", tags=["账号"])
def restore_account(request: Request, account_id: str) -> dict[str, Any]:
    try:
        trashed = request.app.state.repository.get(account_id)
        keeper = _merged_into(request, trashed) if trashed.is_deleted else None
        if keeper is not None:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"这个账号已经合并到「{keeper.display_name}」"
                    "（同一账号换了标识），直接在号池里切换它即可"
                ),
            )
        account = _service(request).restore(account_id)
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc
    return _account_payload(account)


def _merged_into(request: Request, account: Account) -> Account | None:
    """回收站里这条是不是已被同一个号的新标识取代。

    账号融合后号池只保留新 uid 的条目，旧条目并进回收站；若从这里单独恢复，
    同一个号立刻又变回两条。用存活条目凭据里的别名反查，命中就指向保留的那条。
    """
    adapter = request.app.state.adapters.get(account.scope)
    resolve = getattr(adapter, "aliases_from_credential", None)
    if resolve is None:
        return None
    repository = request.app.state.repository
    for row in repository.list_accounts(account.scope):
        if row.external_id == account.external_id:
            continue
        try:
            aliases = resolve(repository.current_credential(row.id))
        except Exception:  # noqa: BLE001 - 单条凭据解不开只跳过它，不阻断恢复
            continue
        if account.external_id in aliases:
            return row
    return None


@router.delete(
    "/accounts/{account_id}/permanent",
    summary="永久删除回收站中的账号（含凭据与关联数据）",
    tags=["账号"],
)
def purge_account(request: Request, account_id: str) -> dict[str, Any]:
    """彻底删除一个回收站账号：账号行 + 登录凭据 + 本机网页快照 + 网关/轮换引用。

    不可恢复。账号不在回收站、或正在切换/使用中 → 409。
    """
    try:
        outcome = request.app.state.purger.purge(account_id)
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc
    row = outcome.purged[0]
    return {
        "ok": True,
        "accountId": row.account_id,
        "displayName": row.display_name,
        "snapshotRemoved": row.snapshot_removed,
        "warnings": list(outcome.warnings),
    }


@router.post(
    "/accounts/recycle-bin/purge",
    summary="清空回收站：彻底删除并清理关联数据",
    tags=["账号"],
)
def purge_recycle_bin(request: Request, scope: str | None = None) -> dict[str, Any]:
    """清空回收站（`scope` 不传 = 合并号池口径）。

    批量操作**用 `failed` 数组表达成败**，不用 HTTP 状态码：这样一次就能讲清
    「删了哪些、哪些没删、为什么」。空回收站返回全 0，不报错。
    """
    try:
        outcome = request.app.state.purger.purge_all(scope)
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc
    return {
        "purged": len(outcome.purged),
        "accounts": [
            {
                "id": row.account_id,
                "displayName": row.display_name,
                "snapshotRemoved": row.snapshot_removed,
            }
            for row in outcome.purged
        ],
        "failed": [
            {
                "id": row.account_id,
                "displayName": row.display_name,
                "reason": row.reason,
            }
            for row in outcome.failed
        ],
        "warnings": list(outcome.warnings),
    }


def _resolve_scope(request: Request, body: SwitchRequest) -> str:
    """切换/预演的作用域：显式传入优先，否则从账号 ID 反查。

    合并号池下前端不传平台，靠这里自动识别该账号属于哪个平台。
    """
    if body.scope:
        return body.scope
    return _engine(request).scope_of(body.accountId)


# ---------- 切换 ----------


@router.post("/switch/dry-run", summary="预演切换：只返回计划，不写入任何文件", tags=["切换"])
def switch_dry_run(request: Request, body: SwitchRequest) -> dict[str, Any]:
    """预演一次切换，只返回计划，不写任何文件。

    保留的公开 HTTP 接口：`integrations/dsh` 等外部调用方用它先看计划再决定是否切换。
    前端切换弹层走 `migrationPreview`，但这里不能删 —— 外部调用方依赖它做干跑。
    """
    try:
        scope = _resolve_scope(request, body)
        report = _engine(request).dry_run(scope, body.accountId, slot=body.slot)
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc
    return _report_payload(report)


@router.post("/switch", summary="执行切换：确认退出、备份、原子写入、校验", tags=["切换"])
def switch(request: Request, body: SwitchRequest) -> dict[str, Any]:
    try:
        scope = _resolve_scope(request, body)
        # 迁移范围来自「设置 → 常规」的开关，切换时由后端读偏好决定复制哪几块数据。
        prefs = request.app.state.preferences.load()
        report = _engine(request).execute(
            scope,
            body.accountId,
            relaunch=body.relaunch,
            slot=body.slot,
            migrate_memory=prefs.migrate_memory,
            migrate_connectors=prefs.migrate_connectors,
            migrate_sessions=prefs.migrate_sessions,
            migrate_profile=prefs.migrate_profile,
            migrate_workspaces=prefs.migrate_workspaces,
            migrate_webview=prefs.migrate_webview,
            leave_stopped=body.leaveStopped,
        )
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc
    return _report_payload(report)


def _switch_job_payload(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "scope": row["scope"],
        "sourceAccountId": row["source_account_id"],
        "targetAccountId": row["target_account_id"],
        "snapshotId": row["snapshot_id"],
        "state": row["state"],
        "dryRun": bool(row["dry_run"]),
        "failedStep": row["failed_step"],
        "error": row["error"],
        "startedAt": row["started_at"],
        "finishedAt": row["finished_at"],
    }


@router.get(
    "/switch/history",
    summary="切换任务历史（不传 scope = 合并号池口径）",
    tags=["切换"],
)
def switch_history(request: Request, scope: str | None = None, limit: int = 20) -> dict[str, Any]:
    """切换记录是「上次为什么失败」的唯一落点。

    号池页是合并口径，前端拿不到单一平台，所以 ``scope`` 改为可选：
    不传就把所有已实现作用域的记录合并后按开始时间倒序返回。
    """
    wanted = (
        [scope]
        if scope
        else [item.key for item in all_scopes() if item.implemented]
    )
    size = max(1, min(int(limit), 100))
    try:
        rows: list[dict[str, Any]] = []
        for key in wanted:
            rows.extend(_engine(request).history(key, limit=size))
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc
    rows.sort(key=lambda item: item.get("started_at") or "", reverse=True)
    return {"jobs": [_switch_job_payload(row) for row in rows[:size]]}


@router.get("/migration/preview", summary="切换前预检：只读推演将迁移的数据", tags=["切换"])
def migration_preview(
    request: Request,
    scope: str = "",
    accountId: str = "",
    sourceUid: str = "",
) -> dict[str, Any]:
    """切换前的迁移预检（只读，不写任何文件 / 库 / 台账）。

    源账号 = 当前客户端登录账号（也可用 ``sourceUid`` 显式指定），目标 = ``accountId``；
    预检哪几块由「设置 → 常规」的迁移开关决定，与真实切换保持一致。
    """
    try:
        engine = _engine(request)
        resolved_scope = scope or engine.scope_of(accountId)
        prefs = request.app.state.preferences.load()
        from chaierww.domain.migration import MigrationSelection

        selection = MigrationSelection(
            memory=prefs.migrate_memory,
            connectors=prefs.migrate_connectors,
            sessions=prefs.migrate_sessions,
            profile=prefs.migrate_profile,
            workspaces=prefs.migrate_workspaces,
        )
        return engine.preview_migration(
            resolved_scope, accountId, selection=selection, source_uid=sourceUid
        )
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc


def _sync(request: Request) -> Any:
    return request.app.state.sync


def _sync_scope(request: Request, scope: str, account_id: str) -> str:
    """没传 scope 时按账号反查；两者都缺则报错，绝不默认猜一个平台。"""
    if scope:
        return scope
    if account_id:
        return _engine(request).scope_of(account_id)
    raise HTTPException(status_code=400, detail="缺少 scope 或 accountId")


def _mark_current_account(
    request: Request, scope: str, payload: dict[str, Any]
) -> dict[str, Any]:
    """给每行标出「是不是客户端当前登录号」。

    「待应用」只有落在当前登录号上才可能现在就落地；别的号的会话要切过去之后
    才会跟着切号流程写进客户端。这是客户端一次只登一个号的设计约束，不是同步
    失败 —— 前端据 ``current`` 把文案分成「可落地」与「等切到该号后落地」。
    """
    try:
        uid = _engine(request).current_uid(scope)
    except Exception:  # noqa: BLE001 - 读不到按未知处理，不让概况页 500
        uid = None
    known = bool(uid)
    for row in payload.get("accounts") or []:
        row["current"] = known and str(row.get("externalId") or "") == str(uid)
    payload["currentKnown"] = known
    return payload


class SyncCaptureRequest(BaseModel):
    accountId: str = ""
    scope: str = ""


class SyncApplyRequest(BaseModel):
    accountId: str
    scope: str = ""
    dryRun: bool = True


class SyncResolveRequest(BaseModel):
    accountId: str
    stableKey: str = Field(min_length=1)
    action: str = Field(pattern="^(keepSource|keepMirror|keepBoth)$")
    scope: str = ""


@router.get("/sync/status", summary="会话同步概况：每号镜像条数、待应用、冲突", tags=["同步"])
def sync_status(request: Request, scope: str = "workbuddy-cn") -> dict[str, Any]:
    try:
        return _mark_current_account(request, scope, _sync(request).overview(scope))
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc


@router.get("/sync/items", summary="某账号的会话镜像清单", tags=["同步"])
def sync_items(request: Request, accountId: str, scope: str = "") -> dict[str, Any]:
    try:
        resolved = _sync_scope(request, scope, accountId)
        return {
            "scope": resolved,
            "accountId": accountId,
            "items": _sync(request).items(resolved, accountId),
        }
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc


@router.post("/sync/capture", summary="立即采集会话镜像（只读）", tags=["同步"])
def sync_capture(request: Request, body: SyncCaptureRequest) -> dict[str, Any]:
    try:
        resolved = _sync_scope(request, body.scope, body.accountId)
        if not body.accountId:
            raise HTTPException(status_code=400, detail="缺少 accountId")
        return _sync(request).capture(resolved, body.accountId).to_dict()
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc


@router.post("/sync/apply", summary="把镜像补进客户端（默认只预演）", tags=["同步"])
def sync_apply(request: Request, body: SyncApplyRequest) -> dict[str, Any]:
    try:
        resolved = _sync_scope(request, body.scope, body.accountId)
        return _sync(request).apply(
            resolved, body.accountId, dry_run=body.dryRun
        ).to_dict()
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc


@router.post("/sync/conflicts/resolve", summary="解决会话冲突", tags=["同步"])
def sync_resolve(request: Request, body: SyncResolveRequest) -> dict[str, Any]:
    try:
        resolved = _sync_scope(request, body.scope, body.accountId)
        return _sync(request).resolve_conflict(
            resolved, body.accountId, body.stableKey, body.action
        ).to_dict()
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc


def _report_payload(report: Any) -> dict[str, Any]:
    return {
        "state": report.state,
        "dryRun": report.dry_run,
        "succeeded": report.succeeded,
        "scope": report.scope,
        "accountId": report.account_id,
        "snapshotId": report.snapshot_id,
        "error": report.error,
        "rollbackFailed": report.rollback_failed,
        "migration": report.migration,
        "warnings": list(getattr(report, "warnings", ())),
        "steps": [{"step": s.step, "ok": s.ok, "detail": s.detail} for s in report.steps],
        "plan": (
            {
                "requiresAppExit": report.plan.requires_app_exit,
                "warnings": list(report.plan.warnings),
                "files": [
                    {
                        "path": str(item.path),
                        "action": item.action,
                        "size": item.size,
                        "note": item.note,
                    }
                    for item in report.plan.files
                ],
            }
            if report.plan
            else None
        ),
    }


# ---------- 备份 ----------


@router.get("/backups", summary="列出备份点", tags=["备份"])
def list_backups(request: Request, scope: str, limit: int = 50) -> dict[str, Any]:
    try:
        items = request.app.state.backups.list(scope, limit=limit)
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc
    return {"snapshots": [_snapshot_payload(s) for s in items]}


@router.post("/backups", summary="创建手动备份", tags=["备份"])
def create_backup(request: Request, body: SnapshotRequest) -> dict[str, Any]:
    try:
        adapter = request.app.state.adapters.get(body.scope)
        if adapter is None:
            raise ScopeNotImplemented(f"作用域 {body.scope} 尚未实现")
        snapshot = request.app.state.backups.create(
            scope=body.scope,
            source_dir=adapter.state_dir(),
            reason="manual",
            note=body.note,
        )
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc
    return _snapshot_payload(snapshot)


@router.post("/backups/{snapshot_id}/verify", summary="用 sha256 清单校验备份完整性", tags=["备份"])
def verify_backup(request: Request, snapshot_id: str) -> dict[str, Any]:
    try:
        ok = request.app.state.backups.verify(snapshot_id)
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc
    return {"id": snapshot_id, "verified": ok}


@router.post(
    "/backups/{snapshot_id}/restore",
    summary="用快照恢复客户端登录态（恢复前自动再备份一次）",
    tags=["备份"],
)
def restore_backup(request: Request, snapshot_id: str) -> dict[str, Any]:
    """把某个客户端数据快照覆盖回客户端目录。

    顺序刻意如此：先校验 → 退出客户端 → 给当前状态再做一份备份 → 才真正覆盖。
    任何一步不成立都中止，绝不在「备份不可信」或「还原点缺失」的情况下动用户目录。
    """
    try:
        snapshot = request.app.state.backups.get(snapshot_id)
        if snapshot.scope == GLOBAL_SCOPE:
            raise ValueError("全局备份用于换机/导出，不支持原地恢复")
        adapter = request.app.state.adapters.get(snapshot.scope)
        restore_from = getattr(adapter, "restore_from", None)
        if adapter is None or restore_from is None:
            raise ScopeNotImplemented(f"作用域 {snapshot.scope} 尚未实现恢复")
        # 校验不过的快照不允许覆盖：损坏的备份比没有备份更危险。
        if not request.app.state.backups.verify(snapshot_id):
            raise BackupError("快照校验不通过，已中止恢复")
        if adapter.is_running():
            adapter.terminate()
            adapter.wait_exit()
            if adapter.is_running():
                raise BackupError("客户端仍在运行，请先退出客户端再恢复")
        # 恢复本身也要可逆：覆盖前把当前状态落一份「恢复前」快照。
        safety: Snapshot | None = None
        if adapter.state_dir().is_dir():
            safety = request.app.state.backups.create(
                scope=snapshot.scope,
                source_dir=adapter.state_dir(),
                reason="pre-restore",
                note="恢复前自动备份",
            )
        restore_from(snapshot.directory)
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc
    # 恢复成功：pre-restore 安全备份已完成「可撤销恢复」的使命，立即删除，不堆积常驻备份。
    # 删除失败只记日志，不影响已成功的恢复结果。
    if safety is not None:
        try:
            request.app.state.backups.delete(safety.id)
        except Exception as exc:  # noqa: BLE001
            logging.getLogger(__name__).warning(
                "恢复前临时备份清理失败（%s）：%s", safety.id, exc
            )
    return {
        "snapshotId": snapshot_id,
        "safetySnapshotId": safety.id if safety is not None else None,
    }


@router.post(
    "/backups/global/{snapshot_id}/restore",
    summary="准备从全局备份恢复（重启后生效）",
    tags=["备份"],
)
def stage_global_restore(request: Request, snapshot_id: str) -> dict[str, Any]:
    """只登记恢复意图；真正的覆盖发生在下次启动、数据库打开之前。

    这样避免在进程运行中替换正在使用的 SQLite 文件，也让「失败可回滚」
    落在启动流程里统一处理。
    """
    try:
        pending = stage_restore(request.app.state.settings.home, snapshot_id)
    except (RestoreError, OSError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"pending": pending, "restartRequired": True}


@router.post(
    "/backups/global/{snapshot_id}/rehearse",
    summary="恢复演练：临时目录还原 + sha256 校验，不碰现网",
    tags=["备份"],
)
def rehearse_global_restore(request: Request, snapshot_id: str) -> dict[str, Any]:
    """逐项报告这份备份「还原一遍会不会成」，绝不覆盖任何现有文件。"""
    try:
        return rehearse_restore(request.app.state.settings.home, snapshot_id)
    except (RestoreError, OSError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/restore/pending", summary="取消待执行的恢复", tags=["备份"])
def cancel_restore(request: Request) -> dict[str, bool]:
    cancel_pending(request.app.state.settings.home)
    return {"ok": True}


@router.get("/restore/status", summary="待执行恢复与上次恢复结果", tags=["备份"])
def restore_status(request: Request) -> dict[str, Any]:
    home = request.app.state.settings.home
    return {"pending": read_pending(home), "result": read_result(home)}


@router.get(
    "/backups/global",
    summary="全局备份：可勾选的分区与已有备份点",
    tags=["备份"],
)
def list_global_backups(request: Request, limit: int = 50) -> dict[str, Any]:
    """分区清单由后端给出（含「是否含凭据」标注），前端不写死分区表。"""
    parts = [
        {
            "key": key,
            "label": GLOBAL_PART_LABELS[key],
            "credential": key in CREDENTIAL_PARTS,
            "files": list(files),
        }
        for key, files in GLOBAL_PARTS.items()
    ]
    try:
        items = request.app.state.backups.list(GLOBAL_SCOPE, limit=limit)
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc
    return {
        "scope": GLOBAL_SCOPE,
        "parts": parts,
        "defaultParts": list(DEFAULT_GLOBAL_PARTS),
        "autoParts": list(request.app.state.preferences.load().auto_global_parts),
        # 常驻备份保留份数（CHAIERWW_SNAPSHOT_KEEP 可调）：界面照实展示，别写死。
        "snapshotKeep": request.app.state.settings.snapshot_keep,
        "snapshots": [_snapshot_payload(s) for s in items],
    }


@router.post(
    "/backups/global",
    summary="按分区创建全局备份（含凭据的分区需二次确认）",
    tags=["备份"],
)
def create_global_backup(request: Request, body: GlobalSnapshotRequest) -> dict[str, Any]:
    try:
        snapshot = request.app.state.backups.create_global(
            request.app.state.settings.home,
            body.parts or list(DEFAULT_GLOBAL_PARTS),
            note=body.note,
            confirm_credentials=body.confirmCredentials,
        )
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc
    return _snapshot_payload(snapshot)


# ---------- 偏好（设置 → 常规） ----------


@router.get("/preferences", summary="读取常规设置（切换迁移开关）", tags=["设置"])
def get_preferences(request: Request) -> dict[str, Any]:
    return request.app.state.preferences.load().payload()


@router.put("/preferences", summary="修改常规设置", tags=["设置"])
def put_preferences(request: Request, body: PreferencesRequest) -> dict[str, Any]:
    current = request.app.state.preferences.load()
    reset = bool(body.resetOnboarding)

    def pick(value: bool | None, fallback: bool) -> bool:
        return fallback if value is None else value

    updated = type(current)(
        migrate_memory=pick(body.migrateMemory, current.migrate_memory),
        migrate_connectors=pick(body.migrateConnectors, current.migrate_connectors),
        migrate_sessions=pick(body.migrateSessions, current.migrate_sessions),
        migrate_profile=pick(body.migrateProfile, current.migrate_profile),
        migrate_workspaces=pick(body.migrateWorkspaces, current.migrate_workspaces),
        migrate_webview=pick(body.migrateWebview, current.migrate_webview),
        # auto_backup 不参与「局部更新」：它已无入口，恒 True。
        auto_backup=True,
        auto_global_backup=pick(body.autoGlobalBackup, current.auto_global_backup),
        auto_global_parts=(
            current.auto_global_parts
            if body.autoGlobalParts is None
            else clean_global_parts(body.autoGlobalParts)
        ),
        onboarding_version=(
            current.onboarding_version
            if body.onboardingVersion is None
            else clean_version(body.onboardingVersion)
        ),
        onboarding_completed=(
            []
            if reset
            else (
                current.onboarding_completed
                if body.onboardingCompleted is None
                else clean_onboarding_steps(body.onboardingCompleted)
            )
        ),
        onboarding_dismissed_at=(
            None
            if reset
            else (current.onboarding_dismissed_at or body.onboardingDismissedAt)
        ),
        first_switch_at=current.first_switch_at,
        relaunch_after_switch=pick(
            body.relaunchAfterSwitch, current.relaunch_after_switch
        ),
        local_metrics_enabled=pick(
            body.localMetricsEnabled, current.local_metrics_enabled
        ),
        min_healthy_accounts=(
            current.min_healthy_accounts
            if body.minHealthyAccounts is None
            else body.minHealthyAccounts
        ),
        min_credits_days=(
            current.min_credits_days
            if body.minCreditsDays is None
            else body.minCreditsDays
        ),
        health_auto_refresh=pick(body.healthAutoRefresh, current.health_auto_refresh),
        health_auto_rerun=pick(body.healthAutoRerun, current.health_auto_rerun),
        isolation_enabled=pick(body.isolationEnabled, current.isolation_enabled),
        isolation_threshold=(
            current.isolation_threshold
            if body.isolationThreshold is None
            else body.isolationThreshold
        ),
        isolation_hours=(
            current.isolation_hours if body.isolationHours is None else body.isolationHours
        ),
        activity_deadline_days=(
            current.activity_deadline_days
            if body.activityDeadlineDays is None
            else body.activityDeadlineDays
        ),
    )
    try:
        saved = request.app.state.preferences.save(updated)
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"偏好写入失败：{exc}") from exc
    return saved.payload()


# ---------- 本地体验数据（只在本机，不上传） ----------


class MetricsEventRequest(BaseModel):
    """一条本地事件。事件名与属性都在 domain/metrics 的双白名单里校验。"""

    name: str = Field(min_length=1, max_length=64)
    props: dict[str, Any] = Field(default_factory=dict)


@router.post(
    "/metrics/events",
    status_code=204,
    summary="记录一条本地体验事件（关闭时静默丢弃）",
    tags=["设置"],
)
def record_metric_event(request: Request, body: MetricsEventRequest) -> Response:
    """写入本机 NDJSON。开关关闭、事件名非法、属性含未知键时一律 204 静默丢弃。

    永远返回 204：前端把上报当「尽力而为」，不该因为它弹任何错误。
    """
    if not request.app.state.preferences.load().local_metrics_enabled:
        return Response(status_code=204)
    request.app.state.metrics.record(body.name, body.props)
    return Response(status_code=204)


@router.get("/metrics/funnel", summary="本地漏斗摘要（近 N 天）", tags=["设置"])
def metrics_funnel(request: Request, days: int = 14) -> dict[str, Any]:
    payload = request.app.state.metrics.funnel(days)
    payload["enabled"] = request.app.state.preferences.load().local_metrics_enabled
    return payload


@router.get("/metrics/export", summary="导出本地体验数据 JSON", tags=["设置"])
def metrics_export(request: Request) -> dict[str, Any]:
    return request.app.state.metrics.export_payload()


@router.delete("/metrics", summary="清空本地体验数据", tags=["设置"])
def metrics_clear(request: Request) -> dict[str, Any]:
    removed = request.app.state.metrics.clear()
    logger.info("已清空本地体验数据：删除 %s 个文件", removed)
    return {"removed": removed}


# ---------- 计划任务（设置 → 计划任务） ----------


def _schedule_payload(request: Request, key: str) -> dict[str, Any] | None:
    return next(
        (item for item in request.app.state.scheduler.payloads() if item["key"] == key), None
    )


@router.get("/schedules", summary="列出计划任务（保活 / 签到 / 全部活动）", tags=["设置"])
def list_schedules(request: Request) -> dict[str, Any]:
    return {"tasks": request.app.state.scheduler.payloads()}


@router.put("/schedules/{key}", summary="修改计划任务：时点 / 抖动 / 启用 / 范围", tags=["设置"])
def update_schedule(request: Request, key: str, body: ScheduleUpdateRequest) -> dict[str, Any]:
    scheduler = request.app.state.scheduler
    if body.accountIds is not None:
        # 范围里的 id 必须真的在号池里：写进一个不存在的 id，任务会静默跑空，
        # 用户却以为「范围设好了」—— 这里直接拒绝并列出坏 id。
        known = {item.id for item in _activities_accounts(request, None)}
        unknown = [item for item in body.accountIds if item not in known]
        if unknown:
            raise HTTPException(status_code=400, detail=f"账号不存在：{'、'.join(unknown)}")
    if body.keys:
        unknown_keys = sorted(set(body.keys) - ACTIVITY_KEYS)
        if unknown_keys:
            raise HTTPException(
                status_code=400, detail=f"未知活动 key：{'、'.join(unknown_keys)}"
            )
    try:
        scheduler.update(
            key,
            enabled=body.enabled,
            times=body.times,
            jitter_minutes=body.jitterMinutes,
            account_ids=body.accountIds,
            activity_keys=body.keys,
        )
    except SchedulerError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"task": _schedule_payload(request, key)}


@router.post("/schedules/{key}/run-now", summary="立即执行一次计划任务", tags=["设置"])
def run_schedule_now(request: Request, key: str) -> dict[str, Any]:
    scheduler = request.app.state.scheduler
    try:
        outcome = scheduler.run_now(key)
    except SchedulerError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    logger.info("计划任务手动执行：%s → %s", key, outcome.get("result"))
    return {**outcome, "task": _schedule_payload(request, key)}


# ---------- 自动轮换（积分到期，防过期） ----------


@router.get("/rotation", summary="读取自动轮换策略与台账", tags=["设置"])
def read_rotation(request: Request) -> dict[str, Any]:
    return request.app.state.rotation.state()


@router.put("/rotation", summary="修改自动轮换阈值（省略的字段保持原值）", tags=["设置"])
def update_rotation(request: Request, body: RotationUpdateRequest) -> dict[str, Any]:
    patch = body.model_dump(exclude_none=True)
    try:
        request.app.state.rotation.update(patch)
    except RotationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return request.app.state.rotation.state()


@router.post(
    "/rotation/run-now",
    summary="立即按策略评估一轮（可选只推演，不写客户端）",
    tags=["设置"],
)
def run_rotation_now(request: Request, dryRun: bool = False) -> dict[str, Any]:
    """未启用也能跑：这是用户显式要求的一次评估。

    `dryRun=true` 只给出「切 / 不切」与原因，绝不写客户端；默认按策略真的执行，
    但仍受「客户端运行中不切」这道闸门约束。
    """
    try:
        return request.app.state.rotation.evaluate(dry_run=dryRun, manual=True)
    except RotationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/quota", summary="号池额度闭环状态（低额度/耗尽/最近一次动作）", tags=["号池"])
def read_quota(request: Request) -> dict[str, Any]:
    """只读台账：最近一轮评估看到了什么、做了什么、为什么这么做。"""
    return request.app.state.quota.state()


@router.post(
    "/quota/evaluate",
    summary="立即评估一轮额度（可选只推演，不出池、不换号）",
    tags=["号池"],
)
def evaluate_quota(request: Request, dryRun: bool = False) -> dict[str, Any]:
    try:
        return request.app.state.quota.evaluate(dry_run=dryRun)
    except Exception as exc:  # noqa: BLE001
        raise _handle(exc) from exc


# ---------- 客户端设置托管（设置 → 客户端设置） ----------


@router.get(
    "/client/settings",
    summary="读取客户端设置文件（只读登记键 + 格式指纹 + 备份点）",
    tags=["设置"],
)
def get_client_settings(request: Request) -> dict[str, Any]:
    """返回登记键的当前值与格式指纹；未登记的键既不读也不返回。

    前端拿指纹去写，写入时再比对一次 —— 中间被别的东西改过就拒绝写。
    """
    return request.app.state.client_settings.snapshot()


@router.put(
    "/client/settings",
    summary="按白名单写入客户端设置（格式指纹 + 字节级最小补丁 + 自动备份）",
    tags=["设置"],
)
def put_client_settings(
    request: Request, body: ClientSettingsUpdateRequest
) -> dict[str, Any]:
    try:
        return request.app.state.client_settings.write(
            body.updates, body.confirmFingerprint
        )
    except ClientSettingsError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post(
    "/client/settings/restore",
    summary="用备份点还原客户端设置文件（恢复前会先备份当前内容）",
    tags=["设置"],
)
def restore_client_settings(
    request: Request, body: ClientSettingsRestoreRequest
) -> dict[str, Any]:
    try:
        return request.app.state.client_settings.restore(body.backupId)
    except ClientSettingsError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# ---------- 概览：待处理清单 ----------

#: 需要用户回客户端处理一手的凭据状态 → (severity, 标题, 说明)。
#: `unverified` 单列一档并降级为 info：它是「还没验过」，不等于「已失效」。
_ATTENTION_STATES: dict[str, tuple[str, str, str]] = {
    CredentialState.RELOGIN_REQUIRED.value: (
        "high",
        "需要重新登录",
        "登录态已失效，重新导入或扫码登录后才能继续使用",
    ),
    CredentialState.UNVERIFIED.value: (
        "info",
        "需要验证登录态",
        "还没校验过凭据，建议先验证一次，免得用到一半才发现失效",
    ),
}

_SEVERITY_ORDER = {"high": 0, "warn": 1, "info": 2}

#: 凭据到期提醒的提前量：7 天内到期就进待处理清单，别等到最后一天才发现。
_EXPIRY_WARN_DAYS = 7


def _scope_label(scope_key: str) -> str:
    try:
        return get_scope(scope_key).label
    except UnknownScope:
        return scope_key


#: 计划任务失败时在概览里用的标题。``credential_refresh`` 不列入：凭据问题已由
#: credential / credential_expiring 覆盖，避免一题两报；``session_sync`` 不列入：
#: 它的结论是「不支持 / 跳过」，没有逐号失败计数。
_SCHEDULE_TITLES = {
    "keepalive": "保活探测失败",
    "checkin": "自动签到失败",
    "activity_run": "活动执行失败",
    "travel_depart": "派猫猫旅行失败",
    "travel_claim": "领取猫猫旅行奖励失败",
}


def _schedule_items(request: Request) -> list[dict[str, Any]]:
    """把「最近一次执行失败」的计划任务变成待处理项。只看已启用 + 最近一次。"""
    scheduler = request.app.state.scheduler
    items: list[dict[str, Any]] = []
    for task in scheduler.list():
        title = _SCHEDULE_TITLES.get(task.key)
        if title is None or not task.enabled or not task.history:
            continue
        last = task.history[-1]
        failed = int((last.get("meta") or {}).get("failed") or 0)
        if failed <= 0:
            continue
        streak = 0
        for entry in reversed(task.history):
            if int((entry.get("meta") or {}).get("failed") or 0) <= 0:
                break
            streak += 1
        items.append(
            {
                # 一任务一组：多个任务失败时不会被合并成一条只剩首个标题。
                "kind": f"schedule:{task.key}",
                "severity": "high" if streak >= 2 else "warn",
                "title": title,
                "detail": f"最近一次 {last.get('at', '-')}：{last.get('result', '')}",
                "accountId": None,
                "taskKey": task.key,
                "action": {"type": "navigate", "to": "/settings?tab=schedule"},
            }
        )
    return items


@router.get("/overview/actionables", summary="概览待处理清单（只读聚合）", tags=["基础"])
def overview_actionables(request: Request) -> dict[str, Any]:
    """把「今天该处理的号」聚合成一张只读清单，五类数据源并发取后合成。

    - 凭据状态 → 需重新登录 / 需验证登录态；
    - 凭据有效期 → 已过期 / 7 天内到期；
    - 活动缓存 → 今日未签到（`state=todo` 且 `automatable`）；
    - 积分缓存 → 积分将过期；
    - 客户端检测 → 客户端未运行。

    活动与积分都走**既有缓存**（`force=False`），这一屏不会新增上游压力。
    本接口**只读**：不写库、不改客户端、不发执行类请求；要执行什么由返回的
    `action` 描述（`navigate` 跳页 / `run` 调接口），前端据此渲染按钮。
    """
    accounts = _activities_accounts(request, None)
    activities = request.app.state.activities
    credits = request.app.state.credits
    with ThreadPoolExecutor(max_workers=3) as pool:
        clients_future = pool.submit(_detection_items, request)
        activities_future = pool.submit(activities.detect, accounts, force=False)
        credits_future = pool.submit(credits.query_many, accounts)
        clients = clients_future.result()
        # 与活动页同一形态：已下架活动不再计入「今日活动」的分子分母，
        # 否则侧栏总数会比活动页的完成进度多出一截，看起来像两个系统。
        detected = drop_ended(activities_future.result())
        credit_map = credits_future.result()

    items: list[dict[str, Any]] = []

    # 1) 需要重新登录 / 需要验证登录态
    for account in accounts:
        hit = _ATTENTION_STATES.get(account.credential_state.value)
        if hit is None:
            continue
        severity, title, reason = hit
        if account.credential_state.value == CredentialState.RELOGIN_REQUIRED.value:
            # 重登发起不了任何请求，直接落到这个号的卡片上。
            action: dict[str, Any] = {
                "type": "navigate",
                "to": f"/accounts?risk=credential&account={account.id}",
            }
        else:
            # 未验证：先验活一次；失败再引导重登。
            action = {
                "type": "run",
                "endpoint": "/credentials/refresh",
                "mode": "check",
                "accountIds": [account.id],
            }
        items.append(
            {
                "kind": "credential",
                "severity": severity,
                "title": title,
                "detail": f"{account.display_name}（{_scope_label(account.scope)}）：{reason}",
                "accountId": account.id,
                "action": action,
                # 诊断候选：重登前先看清卡在哪一步（只读，不续期、不写库）。
                "diagnose": {"type": "diagnose", "accountId": account.id},
            }
        )

    # 2) 凭据已过期 / 即将过期（只看时间轴）
    # 状态类问题（需重新登录 / 需验证）上面已经报过，这里跳过，避免同一个号刷两条；
    # 过期时间未知的号也不猜 —— 没有时间就不编时间。
    expiries, refreshable_map, _device_foreign = _credential_meta(request, accounts)
    now = datetime.now(UTC)
    warn_before = now + timedelta(days=_EXPIRY_WARN_DAYS)
    expired_count = 0
    expiring_count = 0
    for account in accounts:
        if account.credential_state.value in _ATTENTION_STATES:
            continue
        moment = parse_expiry(expiries.get(account.id))
        if moment is None:
            continue
        can_refresh = refreshable_map.get(account.id, False)
        when = moment.astimezone().strftime("%Y-%m-%d %H:%M")
        if moment <= now:
            expired_count += 1
            hint = (
                "可在号池点「续期」自动换新令牌，续期失败再重新扫码登录"
                if can_refresh
                else "凭据里没有可续期的令牌，请重新扫码登录"
            )
            items.append(
                {
                    "kind": "credential_expired",
                    "severity": "high",
                    "title": "凭据已过期",
                    "detail": (
                        f"{account.display_name}（{_scope_label(account.scope)}）："
                        f"登录态已于 {when} 过期，{hint}"
                    ),
                    "accountId": account.id,
                    "action": (
                        {
                            "type": "run",
                            "endpoint": "/credentials/refresh",
                            "mode": "force",
                            "accountIds": [account.id],
                        }
                        if can_refresh
                        else {
                            "type": "navigate",
                            "to": f"/accounts?risk=credential&account={account.id}",
                        }
                    ),
                }
            )
        elif moment <= warn_before:
            expiring_count += 1
            days = max(1, math.ceil((moment - now).total_seconds() / 86_400))
            hint = (
                "到期前巡检会自动续期，也可以现在去号池手动续期"
                if can_refresh
                else "凭据里没有可续期的令牌，到期后需要重新扫码登录"
            )
            items.append(
                {
                    "kind": "credential_expiring",
                    "severity": "warn",
                    "title": "凭据即将过期",
                    "detail": (
                        f"{account.display_name}（{_scope_label(account.scope)}）："
                        f"还剩 {days} 天到期（{when}），{hint}"
                    ),
                    "accountId": account.id,
                    "action": (
                        {
                            "type": "run",
                            "endpoint": "/credentials/refresh",
                            "mode": "force",
                            "accountIds": [account.id],
                        }
                        if can_refresh
                        else {
                            "type": "navigate",
                            "to": f"/accounts?risk=credential&account={account.id}",
                        }
                    ),
                }
            )

    # 2.5) 凭据续期连续失败：还没到过期时间，但一直续不上。
    # 状态类问题上面已报过，这里只补充「状态看着正常、巡检却在连败」的号。
    probes = request.app.state.repository.probe_records([item.id for item in accounts])
    for account in accounts:
        if account.credential_state.value in _ATTENTION_STATES:
            continue
        record = probes.get(account.id) or {}
        failures = int(record.get("failures") or 0)
        if failures <= 0:
            continue
        retry_at = record.get("nextRetryAt")
        retry_hint = f"下次自动重试 {retry_at}" if retry_at else "下次巡检会继续重试"
        detail = (
            f"{account.display_name}（{_scope_label(account.scope)}）："
            f"已连续 {failures} 次续期失败"
        )
        if record.get("detail"):
            detail += f"（{record['detail']}）"
        detail += f"，{retry_hint}"
        can_refresh = refreshable_map.get(account.id, False)
        items.append(
            {
                "kind": "credential_stalled",
                # 连续 3 次才升级成 high：偶发网络抖动不该把概览刷成红色。
                "severity": "high" if failures >= 3 else "warn",
                "title": "凭据续期连续失败",
                "detail": detail,
                "accountId": account.id,
                "action": (
                    {
                        "type": "run",
                        "endpoint": "/credentials/refresh",
                        "mode": "force",
                        "accountIds": [account.id],
                    }
                    if can_refresh
                    else {
                        "type": "navigate",
                        "to": f"/accounts?risk=credential&account={account.id}",
                    }
                ),
            }
        )

    # 3) 今日未签到（同类里也可能有其它可自动完成的活动）
    for account in detected:
        if not account.detectable:
            continue
        pending = [entry for entry in account.items if entry.actionable]
        if not pending:
            continue
        names = "、".join(entry.title for entry in pending)
        items.append(
            {
                "kind": "checkin",
                "severity": "warn",
                "title": "今日未签到",
                "detail": f"{account.display_name}：{names} 尚未完成，可一键代做",
                "accountId": account.account_id,
                "action": {
                    "type": "run",
                    "endpoint": "/activities/run",
                    "accountIds": [account.account_id],
                },
            }
        )

    # 4) 积分将过期
    for account in accounts:
        info = credit_map.get(account.id)
        if info is None or not info.expiring_soon:
            continue
        amount = "" if info.credits is None else f"{info.credits:g} 积分"
        items.append(
            {
                "kind": "credits_expiring",
                "severity": "warn",
                "title": "积分将过期",
                "detail": f"{account.display_name}：{amount}即将到期，建议优先使用",
                "accountId": account.id,
                "action": {
                    "type": "navigate",
                    "to": f"/usage?tab=compare&account={account.id}",
                },
            }
        )

    # 4.5) 额度闭环：耗尽要立刻看见，低额度提前预警。
    # 这里只读 `credit_map`（概览本来就查了），不发额外请求。
    for account in accounts:
        info = credit_map.get(account.id)
        if info is None or not info.available or info.credits is None:
            continue
        if info.credits <= 0:
            items.append(
                {
                    "kind": "quota_empty",
                    "severity": "high",
                    "title": "额度已耗尽",
                    "detail": (
                        f"{account.display_name}：剩余 0 积分，已移出网关候选；"
                        "签到/充值恢复额度后会自动回到号池"
                    ),
                    "accountId": account.id,
                    "action": {
                        "type": "navigate",
                        "to": f"/accounts?risk=low&account={account.id}",
                    },
                }
            )
        elif info.credits < LOW_THRESHOLD:
            items.append(
                {
                    "kind": "quota_low",
                    "severity": "warn",
                    "title": "额度偏低",
                    "detail": (
                        f"{account.display_name}：剩余 {info.credits:g} 积分，"
                        f"低于预警线 {LOW_THRESHOLD:g}，建议优先用它或补充额度"
                    ),
                    "accountId": account.id,
                    "action": {
                        "type": "navigate",
                        "to": f"/accounts?risk=low&account={account.id}",
                    },
                }
            )

    # 5) 客户端未运行（按客户端而非账号报，避免一台没开就刷出几十条）
    for client in clients:
        if not client["installed"] or client["running"]:
            continue
        items.append(
            {
                "kind": "client_offline",
                "severity": "info",
                "title": "客户端未运行",
                "detail": (
                    f"{client['label']} 未运行，该平台的签到与切换需要客户端处于运行状态"
                ),
                "accountId": None,
                "action": {
                    "type": "run",
                    "endpoint": "/clients/launch",
                    "scope": client["scope"],
                    "accountIds": [],
                },
            }
        )

    # 6) 计划任务最近一次执行有失败（按任务而非账号报）
    items.extend(_schedule_items(request))

    # 7) 号池供给低于阈值（按号池报一条，不按账号刷屏）
    try:
        supply = request.app.state.pool_health.health()
    except Exception:  # noqa: BLE001 - 供给聚合失败不该拖垮整屏
        supply = {}
    for alert in supply.get("alerts") or []:
        items.append(
            {
                "kind": "pool_supply",
                "severity": alert.get("severity") or "warn",
                "title": "号池供给不足",
                "detail": str(alert.get("message") or ""),
                "accountId": None,
                "action": {"type": "navigate", "to": "/accounts"},
            }
        )

    items.sort(key=lambda entry: _SEVERITY_ORDER.get(entry["severity"], 3))

    # 概览顶部的「今日速览」。全部来自上面已经取到的缓存，不额外打上游。
    gateway_store = request.app.state.gateway
    gateway_stats = gateway_store.stats()
    pulse = {
        # 活动部分与活动页 /api/activities 的 pulse 同一口径。
        **activity_pulse(detected),
        "credits": sum(
            info.credits or 0
            for info in credit_map.values()
            if info.available and not info.error and info.credits
        ),
        "creditsExpiring": sum(1 for info in credit_map.values() if info.expiring_soon),
        "credentialExpired": expired_count,
        "credentialExpiring": expiring_count,
        "clientsRunning": sum(1 for client in clients if client["running"]),
        "gateway": {
            "requests": gateway_stats["requests"],
            "errors": gateway_stats["errors"],
            "tokens": gateway_stats["totalTokens"],
            "activeKeys": gateway_store.active_key_count(),
        },
    }
    return {
        "items": items,
        "pulse": pulse,
        # 概览「官方活动速览」直接用这里的聚合，复用了上面同一次检测，不多打上游。
        "campaigns": summarize_campaigns(detected),
        # 号池卡片的活动余量也来自同一份检测：前端不必再单独请求 /api/activities。
        "activityBriefs": summarize_briefs(detected),
    }
