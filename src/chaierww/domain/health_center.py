"""健康中心：把分散在兼容雷达 / 登录健康 / 号池供给 / 活动流水 / 计划任务里的
异常收成一条**可处置**的事件流。

设计边界：

- 信号全部来自**本地已落盘的数据**，刷新页面不触发任何上游请求；
- 事件按 ``dedupe_key`` 去重，同一个异常只更新「最后见到」时间，不刷屏；
- 信号消失时自动置为「已解决」，不需要用户手动关闭；
- 处置动作只认事件里登记的白名单，接口不会变成任意命令通道；
- 自动处置默认开启，顺序固定为「先续期、再补跑」，每轮续期有数量上限；
  只做续期与补跑，不切号、不删除资料。
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from chaierww.domain.accounts.models import CredentialState
from chaierww.domain.activities import (
    ACTIVITY_CATALOG,
    FAILURE_BUSINESS,
    FAILURE_CREDENTIAL,
    FAILURE_NETWORK,
    FAILURE_UPSTREAM,
    REASON_DONE,
    REASON_UPSTREAM,
    RESULT_FAILED,
    RESULT_OK,
    RESULT_SKIPPED,
    classify_failure,
)
from chaierww.domain.credential_lifecycle import (
    AUTH_FAILURE_LIMIT,
    MODE_FORCE,
    refreshable,
)
from chaierww.domain.deadlines import deadlines as deadline_report
from chaierww.domain.login_health import (
    EXPIRING_WINDOW,
    LOGIN_BLOCKED,
    LOGIN_EXPIRING,
    LOGIN_INVALID,
)
from chaierww.domain.scopes import UnknownScope, get_scope
from chaierww.infra.db import transaction

logger = logging.getLogger("chaierww")

STATE_OPEN = "open"
STATE_ACKED = "acked"
STATE_SNOOZED = "snoozed"
STATE_RESOLVED = "resolved"

ACTIVE_STATES: tuple[str, ...] = (STATE_OPEN, STATE_ACKED, STATE_SNOOZED)

SEVERITY_ORDER = {"high": 0, "warn": 1, "info": 2}

#: 同一个事件连续点两次处置的最小间隔，避免重复点击连打上游。
ACTION_COOLDOWN_SECONDS = 5.0
#: 同一失败项两次自动补跑之间的最小间隔（小时）：补跑失败也算「已经试过」。
AUTO_RERUN_COOLDOWN_HOURS = 24
#: 稍后提醒的可选时长上限（小时）。
MAX_SNOOZE_HOURS = 168
#: 已解决事件保留天数：够回看，又不会让表无限增长。
RESOLVED_KEEP_DAYS = 30
#: 一轮自动续期最多处理多少个号：失败时不能把整池都打一遍。
AUTO_REFRESH_LIMIT = 3
#: 一轮自动补跑最多处理多少个失败组合。
AUTO_RERUN_LIMIT = 20
#: 同一失败项自动补跑的最大次数：到这个次数仍不成功就转人工，不再自动打上游。
AUTO_RERUN_MAX_ATTEMPTS = 3
#: 这些原因再跑一次也不会好，直接留给人处理（凭据要重登、前置条件要补齐）。
AUTO_RERUN_SKIP_REASONS = frozenset({FAILURE_CREDENTIAL, FAILURE_BUSINESS})

#: 失败分类 → 下一步该做什么。文案只描述动作，不假装上游已经修好。
_FAILURE_NEXT_STEPS: dict[str, str] = {
    FAILURE_CREDENTIAL: "下一步：在号池重新登录该账号后再跑",
    FAILURE_BUSINESS: "下一步：先补齐活动前置条件，再手动重跑这一项",
}

#: 上游 / 网络类失败的默认下一步：还会自动再来一次，用户只要等或手动重跑。
_DEFAULT_NEXT_STEP = "下一步：等待自动补跑（每 24 小时最多一次，3 次仍失败转人工）"

#: 「本机网络 / DNS 不可用」的特征词。这类失败与账号无关 —— 同一轮里几个号会一起
#: 失败，逐个报事件只会让人以为号全坏了，所以合并成一条，并说清不是账号问题。
_LOCAL_NETWORK_HINTS: tuple[str, ...] = (
    "getaddrinfo",
    "域名解析",
    "dns",
    "连接超时",
    "连接被拒绝",
    "连接被中断",
    "timed out",
    "connect error",
    "network is unreachable",
)

_LOCAL_NETWORK_NEXT_STEP = (
    "下一步：本机网络恢复后会自动补跑（每 24 小时最多一次），也可以现在重跑"
)

#: 事件类别 → 采集失败时不能据此判定「已解决」的 kind 集合。
_FAMILY_KINDS: dict[str, tuple[str, ...]] = {
    "compat": ("compat_changed",),
    "login": ("login_invalid", "login_blocked", "login_expiring"),
    "credential": (
        "credential_expired",
        "credential_expiring",
        "credential_stalled",
        "credential_relogin",
    ),
    "supply": ("pool_supply",),
    "activity": ("activity_failed", "activity_deadline"),
    "schedule": ("schedule_failed",),
    "isolation": ("account_isolated",),
}

_ACTIVITY_TITLES = {entry["key"]: entry["title"] for entry in ACTIVITY_CATALOG}

#: 计划任务失败换成事件标题。``activity_run`` 与 ``credential_refresh`` 不列：
#: 它们的问题已经由活动 / 凭据事件逐号覆盖，再报一条只会重复。
_SCHEDULE_TITLES = {
    "keepalive": "保活探测失败",
    "checkin": "自动签到失败",
    "travel_depart": "派猫猫旅行失败",
    "travel_claim": "领取猫猫旅行奖励失败",
    "session_sync": "会话镜像采集失败",
    "upstream_watch": "上游结构探测失败",
    "pool_supply": "号池供给聚合失败",
    "health_auto": "健康中心自动处置失败",
}


class HealthCenterError(RuntimeError):
    """健康中心可展示给用户的错误。"""


@dataclass(frozen=True, slots=True)
class Signal:
    kind: str
    severity: str
    scope: str
    account_id: str | None
    title: str
    detail: str
    evidence: dict[str, Any]
    actions: tuple[dict[str, Any], ...]
    dedupe_key: str


def _action(action_id: str, kind: str, label: str, **extra: Any) -> dict[str, Any]:
    return {"id": action_id, "kind": kind, "label": label, **extra}


def _parse_iso(text: Any) -> datetime | None:
    if not isinstance(text, str) or not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _scope_label(key: str) -> str:
    try:
        return get_scope(key).label
    except UnknownScope:
        return key


def _describe_diff(added: list[str], removed: list[str]) -> str:
    """把结构差集拼成一句人话；没有差异返回空串（事件文案会省掉括号）。"""
    if not added and not removed:
        return ""
    parts: list[str] = []
    if added:
        parts.append("新增 " + "、".join(added))
    if removed:
        parts.append("移除 " + "、".join(removed))
    return "字段变化：" + "；".join(parts)


def _same_activity(left: str, right: str) -> bool:
    """两个活动 key 是否指同一项。

    成长任务在流水里按 ``workbuddy.growth_tasks.<子码>`` 一行一项，重跑时却按父
    key 执行、返回的仍是子项 —— 所以父与子都算同一项，只比字符串会永远匹配不上。
    """
    if not left or not right:
        return False
    return left == right or left.startswith(f"{right}.") or right.startswith(f"{left}.")


def _local_network_issue(message: str) -> bool:
    """这条失败是不是「本机网络 / DNS 不可用」造成的（与具体账号无关）。"""
    text = (message or "").lower()
    return bool(text) and any(word in text for word in _LOCAL_NETWORK_HINTS)


def _json_loads(text: Any, fallback: Any) -> Any:
    if not isinstance(text, str) or not text:
        return fallback
    try:
        value = json.loads(text)
    except ValueError:
        return fallback
    return value if isinstance(value, type(fallback)) else fallback


class HealthCenterService:
    """健康事件的采集、状态机与处置执行。"""

    def __init__(
        self,
        conn: sqlite3.Connection,
        repository: Any,
        *,
        compat: Any | None = None,
        pool_health: Any | None = None,
        login_probes: Any | None = None,
        lifecycle: Any | None = None,
        activities: Any | None = None,
        scheduler: Any | None = None,
        isolation: Any | None = None,
        preferences: Any | None = None,
        scopes: tuple[str, ...] = ("workbuddy-cn", "trae-cn"),
        lock: threading.RLock | None = None,
        clock: Any = time.monotonic,
        now: Any = None,
    ) -> None:
        self._conn = conn
        self._repo = repository
        self._compat = compat
        self._pool_health = pool_health
        self._login_probes = login_probes
        self._lifecycle = lifecycle
        self._activities = activities
        self._scheduler = scheduler
        self._isolation = isolation
        self._preferences = preferences
        self._scopes = scopes
        self._lock = lock or threading.RLock()
        self._clock = clock
        self._now = now or (lambda: datetime.now(UTC))
        self._last_action: dict[str, float] = {}
        #: 自动处置（计划任务与手动「立即处置」）不能并发写；抢不到就直接返回 busy。
        self._auto_lock = threading.Lock()

    # ---------- 采集 ----------

    def _accounts(self) -> list[Any]:
        if not self._scopes:
            return []
        return self._repo.list_all(self._scopes)

    def _collect(self) -> tuple[list[Signal], set[str]]:
        signals: list[Signal] = []
        degraded: set[str] = set()
        collectors = (
            ("compat", self._compat_signals),
            ("login", self._login_signals),
            ("credential", self._credential_signals),
            ("supply", self._supply_signals),
            ("activity", self._activity_signals),
            ("schedule", self._schedule_signals),
            ("deadline", self._deadline_signals),
            ("isolation", self._isolation_signals),
        )
        for family, collector in collectors:
            try:
                signals.extend(collector())
            except Exception:  # noqa: BLE001 - 单类采集失败不能把其它事件一起判「已解决」
                logger.exception("健康中心采集失败：%s", family)
                degraded.update(_FAMILY_KINDS[family])
        return signals, degraded

    def _compat_signals(self) -> list[Signal]:
        if self._compat is None:
            return []
        signals: list[Signal] = []
        for item in self._compat.unconfirmed():
            scope = str(item["scope"])
            version = item.get("clientVersion") or "未知版本"
            diff = item.get("diff") if isinstance(item.get("diff"), dict) else {}
            added = [str(entry) for entry in (diff.get("added") or [])]
            removed = [str(entry) for entry in (diff.get("removed") or [])]
            change = _describe_diff(added, removed)
            signals.append(
                Signal(
                    kind="compat_changed",
                    severity="warn",
                    scope=scope,
                    account_id=None,
                    title="上游结构待确认",
                    detail=(
                        f"{_scope_label(scope)} 客户端 {version} 的登录态结构与历史不同"
                        + (f"（{change}）" if change else "")
                        + "，自动续期与切换仍会照常执行；"
                        "确认可用后点「确认已适配」就不再提示"
                    ),
                    evidence={
                        "fingerprint": item.get("fingerprint") or "",
                        "clientVersion": version,
                        "firstSeenAt": item.get("firstSeenAt") or "",
                        "platform": item.get("platform") or "",
                        "addedPaths": added,
                        "removedPaths": removed,
                    },
                    actions=(
                        _action("confirm_compat", "compat_confirm", "确认已适配"),
                        _action("probe_compat", "compat_probe", "重新探测"),
                        _action("open_compat", "navigate", "查看兼容详情", to="/overview"),
                    ),
                    dedupe_key=f"compat:{item.get('platform') or scope}:{scope}",
                )
            )
        return signals

    def _login_signals(self) -> list[Signal]:
        accounts = self._accounts()
        ids = [account.id for account in accounts]
        logins = self._repo.login_probes(ids) if ids else {}
        expiries = self._repo.credential_expiries(ids) if ids else {}
        now = self._now()
        signals: list[Signal] = []
        for account in accounts:
            record = logins.get(account.id) or {}
            state = str(record.get("state") or "unknown")
            detail = str(record.get("detail") or "")
            if state == LOGIN_INVALID:
                signals.append(
                    self._login_signal(
                        account,
                        kind="login_invalid",
                        severity="high",
                        title="登录态已失效",
                        detail=detail or "登录态已失效，重新登录后才能继续使用",
                    )
                )
            elif state == LOGIN_BLOCKED:
                signals.append(
                    self._login_signal(
                        account,
                        kind="login_blocked",
                        severity="high",
                        title="登录态绑定在另一台设备",
                        detail=detail or "令牌绑定在别的设备，需要在本机重新登录",
                    )
                )
            elif state == LOGIN_EXPIRING or self._soon(
                expiries.get(account.id), now, EXPIRING_WINDOW
            ):
                actions = [
                    _action("recheck_login", "login_probe", "立即复检"),
                    _action("open_accounts", "navigate", "前往号池", to="/accounts"),
                ]
                if self._can_refresh(account.id):
                    actions.insert(
                        0,
                        _action("refresh_credential", "credential_refresh", "立即续期"),
                    )
                signals.append(
                    Signal(
                        kind="login_expiring",
                        severity="warn",
                        scope=account.scope,
                        account_id=account.id,
                        title="登录态 24 小时内到期",
                        detail=f"{self._name(account)}：到期前巡检会自动续期，也可以现在手动续期",
                        evidence={"accountName": self._name(account), "detail": detail},
                        actions=tuple(actions),
                        dedupe_key=f"login:{account.id}",
                    )
                )
        return signals

    def _login_signal(
        self, account: Any, *, kind: str, severity: str, title: str, detail: str
    ) -> Signal:
        return Signal(
            kind=kind,
            severity=severity,
            scope=account.scope,
            account_id=account.id,
            title=title,
            detail=f"{self._name(account)}（{_scope_label(account.scope)}）：{detail}",
            evidence={"accountName": self._name(account), "detail": detail},
            actions=(
                _action("recheck_login", "login_probe", "重新复检"),
                _action("open_accounts", "navigate", "前往号池", to="/accounts"),
            ),
            dedupe_key=f"login:{account.id}",
        )

    def _credential_signals(self) -> list[Signal]:
        accounts = self._accounts()
        ids = [account.id for account in accounts]
        logins = self._repo.login_probes(ids) if ids else {}
        expiries = self._repo.credential_expiries(ids) if ids else {}
        probes = self._repo.probe_records(ids) if ids else {}
        now = self._now()
        expire_warn = now + timedelta(days=7)
        signals: list[Signal] = []
        for account in accounts:
            login_state = str((logins.get(account.id) or {}).get("state") or "unknown")
            if login_state in (LOGIN_INVALID, LOGIN_BLOCKED):
                continue  # 登录事件已经覆盖同一个号
            moment = _parse_iso(expiries.get(account.id))
            record = probes.get(account.id) or {}
            failures = int(record.get("failures") or 0)
            if account.credential_state is CredentialState.RELOGIN_REQUIRED:
                signal = Signal(
                    kind="credential_relogin",
                    severity="high",
                    scope=account.scope,
                    account_id=account.id,
                    title="需要重新登录",
                    detail=(
                        f"{self._name(account)}（{_scope_label(account.scope)}）："
                        "凭据状态已失效，重新导入或扫码登录后才能继续使用"
                    ),
                    evidence={"accountName": self._name(account)},
                    actions=self._credential_actions(False),
                    dedupe_key=f"credential:{account.id}",
                )
            elif moment is not None and moment <= now:
                can_refresh = self._can_refresh(account.id)
                signal = Signal(
                    kind="credential_expired",
                    severity="high",
                    scope=account.scope,
                    account_id=account.id,
                    title="凭据已过期",
                    detail=(
                        f"{self._name(account)}（{_scope_label(account.scope)}）："
                        f"已于 {moment.astimezone().strftime('%Y-%m-%d %H:%M')} 过期"
                        + ("，可立即续期" if can_refresh else "，需要重新登录")
                    ),
                    evidence={
                        "accountName": self._name(account),
                        "expiresAt": expiries.get(account.id),
                    },
                    actions=self._credential_actions(can_refresh),
                    dedupe_key=f"credential:{account.id}",
                )
            elif failures >= 2:
                # 一次失败不报：上游抖动时单次 401/超时很常见，1 次只留明细，
                # 连续 2 次才值得占用户一条待办。
                can_refresh = self._can_refresh(account.id)
                signal = Signal(
                    kind="credential_stalled",
                    severity="high" if failures >= AUTH_FAILURE_LIMIT else "warn",
                    scope=account.scope,
                    account_id=account.id,
                    title="凭据续期连续失败",
                    detail=(
                        f"{self._name(account)}（{_scope_label(account.scope)}）："
                        f"已连续 {failures} 次续期失败"
                        + (f"（{record.get('detail')}）" if record.get("detail") else "")
                    ),
                    evidence={
                        "accountName": self._name(account),
                        "failures": failures,
                        "nextRetryAt": record.get("nextRetryAt"),
                    },
                    actions=self._credential_actions(can_refresh),
                    dedupe_key=f"credential:{account.id}",
                )
            elif moment is not None and moment <= expire_warn:
                within = moment - now <= EXPIRING_WINDOW
                if within and login_state == LOGIN_EXPIRING:
                    continue  # 与登录事件同义，只报一条
                can_refresh = self._can_refresh(account.id)
                signal = Signal(
                    kind="credential_expiring",
                    severity="warn",
                    scope=account.scope,
                    account_id=account.id,
                    title="凭据即将过期",
                    detail=(
                        f"{self._name(account)}（{_scope_label(account.scope)}）："
                        f"{'24 小时内' if within else '7 天内'}到期"
                        + ("，到期前巡检会自动续期" if can_refresh else "，需要重新登录")
                    ),
                    evidence={
                        "accountName": self._name(account),
                        "expiresAt": expiries.get(account.id),
                    },
                    actions=self._credential_actions(can_refresh),
                    dedupe_key=f"credential:{account.id}",
                )
            else:
                continue
            signals.append(signal)
        return signals

    def _credential_actions(self, can_refresh: bool) -> tuple[dict[str, Any], ...]:
        actions: list[dict[str, Any]] = []
        if can_refresh:
            actions.append(_action("refresh_credential", "credential_refresh", "立即续期"))
        actions.append(_action("open_accounts", "navigate", "前往号池", to="/accounts"))
        return tuple(actions)

    def _supply_signals(self) -> list[Signal]:
        if self._pool_health is None:
            return []
        health = self._pool_health.health()
        signals: list[Signal] = []
        for alert in health.get("alerts") or []:
            code = str(alert.get("code") or "unknown")
            signals.append(
                Signal(
                    kind="pool_supply",
                    severity=str(alert.get("severity") or "warn"),
                    scope="",
                    account_id=None,
                    title="号池供给不足",
                    detail=str(alert.get("message") or ""),
                    evidence={
                        "code": code,
                        "healthyAccounts": health.get("healthyAccounts"),
                        "creditsDays": health.get("creditsDays"),
                        "thresholds": health.get("thresholds"),
                    },
                    actions=(
                        _action("open_accounts", "navigate", "前往号池补号", to="/accounts"),
                        _action("recheck_pool", "navigate", "查看号池健康", to="/accounts"),
                    ),
                    dedupe_key=f"pool_supply:{code}",
                )
            )
        return signals

    def _activity_signals(self) -> list[Signal]:
        today = self._now().date().isoformat()
        accounts = self._accounts()
        names = {account.id: self._name(account) for account in accounts}
        scopes = {account.id: str(getattr(account, "scope", "")) for account in accounts}
        # 判定「今天是否真的失败」交给仓储一次算完：以前读当天前 500 条流水自己
        # 归并，号一多就会截断，失败项直接从健康中心「消失」。
        offline: list[dict[str, str]] = []
        others: list[dict[str, str]] = []
        for item in self._repo.activity_failures(today):
            if not item.get("accountId") or not item.get("key"):
                continue
            bucket = offline if _local_network_issue(str(item.get("message") or "")) else others
            bucket.append(item)
        # 本机网络出问题时，几个号的几项活动会在同一时刻一起失败：合并成一条，
        # 否则健康中心会被同一句「连不上」刷满屏，还让人以为号全坏了。
        signals: list[Signal] = []
        if len(offline) > 1:
            signals.append(self._offline_signal(offline, names, today))
        else:
            signals.extend(
                self._activity_signal(item, names, scopes, today) for item in offline
            )
        signals.extend(self._activity_signal(item, names, scopes, today) for item in others)
        return signals

    def _activity_signal(
        self,
        item: dict[str, str],
        names: dict[str, str],
        scopes: dict[str, str],
        today: str,
    ) -> Signal:
        account_id = str(item.get("accountId") or "")
        key = str(item.get("key") or "")
        title = _ACTIVITY_TITLES.get(key, key)
        name = names.get(account_id) or f"账号 {account_id[-8:]}"
        message = str(item.get("message") or "")
        # 失败分类决定「还值不值得再自动跑一次」：凭据与前置条件类重跑不会好，
        # 只会在上游反复失败；网络 / 上游类才交给自动补跑。
        reason = classify_failure(message)
        next_step = (
            _LOCAL_NETWORK_NEXT_STEP
            if _local_network_issue(message)
            else _FAILURE_NEXT_STEPS.get(reason, _DEFAULT_NEXT_STEP)
        )
        return Signal(
            kind="activity_failed",
            severity="warn",
            scope=scopes.get(account_id, ""),
            account_id=account_id or None,
            title="活动执行失败",
            detail=f"{name}：{title} 执行失败（{message or '未知原因'}）",
            evidence={
                "accountName": name,
                "key": key,
                "title": title,
                "day": today,
                "message": message,
                "reason": reason,
                "nextStep": next_step,
                "at": str(item.get("at") or ""),
            },
            actions=(
                _action("rerun_activity", "activity_rerun", "重跑这一项"),
                _action("open_activity", "navigate", "查看活动记录", to="/activity"),
            ),
            dedupe_key=f"activity:{account_id}:{key}:{today}",
        )

    def _offline_signal(
        self, items: list[dict[str, str]], names: dict[str, str], today: str
    ) -> Signal:
        """把「一批号同时因为本机网络失败」收成一条事件，一次重跑就全补上。"""
        account_ids: list[str] = []
        for item in items:
            account_id = str(item.get("accountId") or "")
            if account_id and account_id not in account_ids:
                account_ids.append(account_id)
        titles: list[str] = []
        for item in items:
            key = str(item.get("key") or "")
            title = _ACTIVITY_TITLES.get(key, key)
            if title and title not in titles:
                titles.append(title)
        label = "、".join(titles[:3]) + ("等" if len(titles) > 3 else "")
        pairs = [
            [str(item.get("accountId") or ""), str(item.get("key") or "")]
            for item in items
            if item.get("accountId") and item.get("key")
        ]
        # 事件卡上的「账号」写清是哪几个号：只写「6 个账号」等于没说，
        # 用户还得自己去号池比对。超过 3 个再省略成「等 N 个」。
        shown = [
            names.get(account_id) or f"账号 {account_id[-8:]}"
            for account_id in account_ids[:3]
        ]
        account_label = "、".join(shown)
        if len(account_ids) > 3:
            account_label += f" 等 {len(account_ids)} 个"
        message = next(
            (str(item.get("message") or "") for item in items if item.get("message")),
            "",
        )
        return Signal(
            kind="activity_failed",
            severity="warn",
            scope="",
            account_id=None,
            title="活动执行失败（本机网络异常）",
            detail=(
                f"本机网络 / DNS 暂时不可用，{len(account_ids)} 个账号的 "
                f"{len(items)} 项活动（{label}）没有跑成；与账号本身无关"
            ),
            evidence={
                "accountName": account_label,
                "title": "、".join(titles),
                "day": today,
                "message": message,
                "reason": FAILURE_NETWORK,
                "nextStep": _LOCAL_NETWORK_NEXT_STEP,
                "pairs": pairs,
            },
            actions=(
                _action("rerun_activity", "activity_rerun", "重跑这些项"),
                _action("open_activity", "navigate", "查看活动记录", to="/activity"),
            ),
            dedupe_key=f"activity:network:{today}",
        )

    def _schedule_signals(self) -> list[Signal]:
        if self._scheduler is None:
            return []
        signals: list[Signal] = []
        for task in self._scheduler.list():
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
            signals.append(
                Signal(
                    kind="schedule_failed",
                    severity="high" if streak >= 2 else "warn",
                    scope="",
                    account_id=None,
                    title=title,
                    detail=f"最近一次 {last.get('at', '-')}：{last.get('result', '')}",
                    evidence={
                        "taskKey": task.key,
                        "streak": streak,
                        "lastRunAt": last.get("at"),
                    },
                    actions=(
                        _action("run_schedule", "schedule_run", "立即重试", taskKey=task.key),
                        _action(
                            "open_schedule",
                            "navigate",
                            "查看计划任务",
                            to="/settings?tab=schedule",
                        ),
                    ),
                    dedupe_key=f"schedule:{task.key}",
                )
            )
        return signals

    # ---------- 状态机 ----------

    def _deadline_days(self) -> int:
        if self._preferences is None:
            return 3
        try:
            return max(1, int(getattr(self._preferences.load(), "activity_deadline_days", 3)))
        except Exception:  # noqa: BLE001 - 读偏好失败就用默认 3 天
            return 3

    def _deadline_signals(self) -> list[Signal]:
        """活动周期快结束但仍有账号没做完；快照过期只提示重新检测，不告警。"""
        report = deadline_report(self._conn, days=self._deadline_days(), now=self._now())
        signals: list[Signal] = []
        for item in report.get("items") or []:
            if item.get("stale"):
                continue
            pending = item.get("pendingAccounts") or []
            names = "、".join(str(row.get("displayName") or "") for row in pending[:3])
            if len(pending) > 3:
                names += f" 等 {len(pending)} 个账号"
            days = int(item.get("daysLeft") or 0)
            signals.append(
                Signal(
                    kind="activity_deadline",
                    severity="warn",
                    scope="",
                    account_id=None,
                    title="活动即将截止",
                    detail=(
                        f"{item.get('title') or item.get('key')} 还有 {days} 天截止，"
                        f"{item.get('pending') or len(pending)} 个账号未完成"
                        + (f"（{names}）" if names else "")
                    ),
                    evidence={
                        "key": item.get("key"),
                        "periodEnd": item.get("periodEnd"),
                        "daysLeft": days,
                        "pending": item.get("pending"),
                    },
                    actions=(
                        _action(
                            "open_deadline",
                            "navigate",
                            "去待办处理",
                            to=f"/activity?tab=todo&key={item.get('key')}",
                        ),
                    ),
                    dedupe_key=f"deadline:{item.get('key')}:{item.get('periodEnd')}",
                )
            )
        return signals

    def _isolation_signals(self) -> list[Signal]:
        if self._isolation is None:
            return []
        names = {account.id: self._name(account) for account in self._accounts()}
        signals: list[Signal] = []
        for item in self._isolation.items():
            if not item.get("active"):
                continue
            account_id = str(item.get("accountId") or "")
            name = names.get(account_id) or f"账号 {account_id[-8:]}"
            until = str(item.get("isolatedUntil") or "")
            signals.append(
                Signal(
                    kind="account_isolated",
                    severity="warn",
                    scope="",
                    account_id=account_id or None,
                    title="账号已被网关隔离",
                    detail=(
                        f"{name}：网关连续 {item.get('failureCount')} 次认证失败，"
                        "已暂时不参与转发（只影响网关，不影响切号与数据）"
                        + (f"，预计 {until} 自动恢复" if until else "")
                    ),
                    evidence={
                        "accountName": name,
                        "failureCount": item.get("failureCount"),
                        "isolatedUntil": until,
                    },
                    actions=(
                        _action("release_isolation", "isolation_release", "解除隔离"),
                        _action("open_accounts", "navigate", "前往号池", to="/accounts"),
                    ),
                    dedupe_key=f"isolation:{account_id}:{until}",
                )
            )
        return signals

    # ---------- 状态机 ----------

    def snapshot(self, *, state: str = "active", limit: int = 200) -> dict[str, Any]:
        signals, degraded = self._collect()
        self._persist(signals, degraded)
        items = self.items(state=state, limit=limit)
        summary = self.summary()
        summary["auto"] = self.auto_stats()
        return {
            "items": items,
            "summary": summary,
            "checkedAt": self._stamp(),
        }

    def _stamp(self) -> str:
        """统一用注入的时钟生成时间文本；单测里才能稳定推进「稍后提醒」。"""
        return self._now().replace(microsecond=0).isoformat()

    def _persist(self, signals: list[Signal], degraded: set[str]) -> None:
        stamp = self._stamp()
        with self._lock, transaction(self._conn):
            for signal in signals:
                row = self._conn.execute(
                    "SELECT id, state FROM health_events WHERE dedupe_key = ?",
                    (signal.dedupe_key,),
                ).fetchone()
                payload = (
                    signal.kind,
                    signal.severity,
                    signal.scope,
                    signal.account_id,
                    signal.title,
                    signal.detail,
                    json.dumps(signal.evidence, ensure_ascii=False),
                    json.dumps(list(signal.actions), ensure_ascii=False),
                )
                if row is None:
                    self._conn.execute(
                        """
                        INSERT INTO health_events (
                            id, dedupe_key, kind, severity, scope, account_id,
                            title, detail, evidence, actions, state,
                            first_seen_at, last_seen_at, state_changed_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            uuid.uuid4().hex,
                            signal.dedupe_key,
                            *payload,
                            STATE_OPEN,
                            stamp,
                            stamp,
                            stamp,
                        ),
                    )
                    continue
                reopened = row["state"] == STATE_RESOLVED
                snooze_expired = (
                    row["state"] == STATE_SNOOZED
                    and (self._snooze_until(row["id"]) or stamp) <= stamp
                )
                next_state = row["state"]
                if reopened or snooze_expired:
                    next_state = STATE_OPEN
                self._conn.execute(
                    """
                    UPDATE health_events
                       SET kind = ?, severity = ?, scope = ?, account_id = ?,
                           title = ?, detail = ?, evidence = ?, actions = ?,
                           last_seen_at = ?,
                           state = ?,
                           state_changed_at = CASE WHEN ? != state THEN ? ELSE state_changed_at END,
                           first_seen_at = CASE WHEN ? THEN ? ELSE first_seen_at END,
                           resolved_at = CASE WHEN ? THEN NULL ELSE resolved_at END,
                           snoozed_until = CASE WHEN ? THEN NULL ELSE snoozed_until END
                     WHERE id = ?
                    """,
                    (
                        *payload,
                        stamp,
                        next_state,
                        next_state,
                        stamp,
                        int(reopened),
                        stamp,
                        int(reopened),
                        int(reopened or snooze_expired),
                        row["id"],
                    ),
                )

            active = self._conn.execute(
                "SELECT id, dedupe_key, kind FROM health_events WHERE state != ?",
                (STATE_RESOLVED,),
            ).fetchall()
            seen = {signal.dedupe_key for signal in signals}
            for row in active:
                if row["dedupe_key"] in seen or row["kind"] in degraded:
                    continue
                self._conn.execute(
                    """
                    UPDATE health_events
                       SET state = ?, resolved_at = ?, state_changed_at = ?
                     WHERE id = ?
                    """,
                    (STATE_RESOLVED, stamp, stamp, row["id"]),
                )

            cutoff = (self._now() - timedelta(days=RESOLVED_KEEP_DAYS)).isoformat()
            self._conn.execute(
                "DELETE FROM health_events WHERE state = ? AND COALESCE(resolved_at, '') < ?",
                (STATE_RESOLVED, cutoff),
            )

    def on_merge(self, survivor_id: str, duplicate_id: str) -> int:
        """合并同号条目：把未解决事件改挂到保留账号，已解决的留作历史。

        事件的 ``dedupe_key`` 里带着账号 id（``login:{id}`` / ``credential:{id}`` /
        ``activity:{id}:{key}:{day}``），所以不能只改 ``account_id``，还要把 key 里的
        旧 id 换掉；否则下一轮采集会当成新事件再插一条，同一问题在界面上出现两次。
        保留账号自己已有同一事件时删掉重复条目那条：保留账号是权威来源。
        """
        if not survivor_id or not duplicate_id or survivor_id == duplicate_id:
            return 0
        with self._lock, transaction(self._conn):
            rows = self._conn.execute(
                "SELECT id, dedupe_key FROM health_events"
                " WHERE account_id = ? AND state != ?",
                (duplicate_id, STATE_RESOLVED),
            ).fetchall()
            moved = 0
            for row in rows:
                new_key = str(row["dedupe_key"]).replace(duplicate_id, survivor_id)
                taken = self._conn.execute(
                    "SELECT 1 FROM health_events WHERE dedupe_key = ? AND id != ?",
                    (new_key, row["id"]),
                ).fetchone()
                if taken is not None:
                    self._conn.execute(
                        "DELETE FROM health_events WHERE id = ?", (row["id"],)
                    )
                    continue
                self._conn.execute(
                    "UPDATE health_events SET account_id = ?, dedupe_key = ? WHERE id = ?",
                    (survivor_id, new_key, row["id"]),
                )
                moved += 1
            return moved

    def forget_account(self, account_id: str) -> int:
        """永久删除账号后清掉它的事件（含已解决的），别在健康中心留幽灵条目。"""
        if not account_id:
            return 0
        with self._lock, transaction(self._conn):
            cursor = self._conn.execute(
                "DELETE FROM health_events WHERE account_id = ?", (account_id,)
            )
        return int(cursor.rowcount or 0)

    def _snooze_until(self, event_id: str) -> str | None:
        row = self._conn.execute(
            "SELECT snoozed_until FROM health_events WHERE id = ?", (event_id,)
        ).fetchone()
        return str(row["snoozed_until"]) if row and row["snoozed_until"] else None

    # ---------- 查询 ----------

    def items(self, *, state: str = "active", limit: int = 200) -> list[dict[str, Any]]:
        where = ""
        params: list[Any] = []
        if state == "active":
            where = "WHERE state IN (?, ?, ?)"
            params.extend(ACTIVE_STATES)
        elif state == "resolved":
            where = "WHERE state = ?"
            params.append(STATE_RESOLVED)
        rows = self._conn.execute(
            f"""
            SELECT * FROM health_events {where}
             ORDER BY last_seen_at DESC
             LIMIT ?
            """,
            (*params, max(1, min(int(limit), 1000))),
        ).fetchall()
        retries = self._retry_map([str(row["id"]) for row in rows])
        items = [self._row_payload(row, retry=retries.get(str(row["id"]), {})) for row in rows]
        # 先按时间倒序，再按严重度稳定排序：同级内新的在前，高级别永远压在上面。
        items.sort(key=lambda item: str(item["lastSeenAt"]), reverse=True)
        items.sort(key=lambda item: SEVERITY_ORDER.get(str(item["severity"]), 3))
        return items

    def account_items(
        self, account_id: str, *, limit: int = 40, before: str | None = None
    ) -> list[dict[str, Any]]:
        """某号名下的健康事件（含已解决），供账号时间线合并展示。

        只读本地表、不触发采集：时间线是「回看」，顺手采一轮信号会把它变成
        写操作，也容易在打开弹层时打出不必要的时间开销。
        """
        size = max(1, min(int(limit), 200))
        sql = "SELECT * FROM health_events WHERE account_id = ?"
        params: list[Any] = [account_id]
        if before:
            sql += " AND last_seen_at < ?"
            params.append(before)
        sql += " ORDER BY last_seen_at DESC LIMIT ?"
        params.append(size)
        rows = self._conn.execute(sql, tuple(params)).fetchall()
        retries = self._retry_map([str(row["id"]) for row in rows])
        return [
            self._row_payload(row, retry=retries.get(str(row["id"]), {})) for row in rows
        ]

    def summary(self) -> dict[str, Any]:
        rows = self._conn.execute(
            "SELECT state, severity, COUNT(*) AS count FROM health_events GROUP BY state, severity"
        ).fetchall()
        payload = {
            "open": 0,
            "acked": 0,
            "snoozed": 0,
            "resolved": 0,
            "high": 0,
            "warn": 0,
            "info": 0,
            "unhandled": 0,
        }
        for row in rows:
            state = str(row["state"])
            severity = str(row["severity"])
            count = int(row["count"])
            if state in payload:
                payload[state] += count
            if state in ACTIVE_STATES:
                if severity in payload:
                    payload[severity] += count
                if state == STATE_OPEN:
                    payload["unhandled"] += count
        return payload

    # ---------- 自动处置回执 ----------

    def auto_stats(self) -> dict[str, Any]:
        """最近 24 小时自动处置概览，供概览页零额外请求展示。"""
        cutoff = (self._now() - timedelta(hours=24)).replace(microsecond=0).isoformat()
        row = self._conn.execute(
            """
            SELECT COALESCE(SUM(CASE WHEN ok = 1 THEN 1 ELSE 0 END), 0) AS ok_count,
                   COALESCE(SUM(CASE WHEN ok = 0 THEN 1 ELSE 0 END), 0) AS failed_count,
                   MAX(at) AS last_at
              FROM health_actions
             WHERE action LIKE 'auto:%' AND at >= ?
            """,
            (cutoff,),
        ).fetchone()
        return {
            "ok24h": int(row["ok_count"] or 0),
            "failed24h": int(row["failed_count"] or 0),
            "lastAt": row["last_at"],
        }

    def auto_actions(self, limit: int = 20) -> dict[str, Any]:
        """最近的自动处置记录；只读，不重新执行任何动作。"""
        size = max(1, min(int(limit), 50))
        rows = self._conn.execute(
            """
            SELECT a.seq, a.event_id, a.action, a.ok, a.message, a.at,
                   e.title AS event_title, e.kind AS event_kind, e.account_id
              FROM health_actions a
              LEFT JOIN health_events e ON e.id = a.event_id
             WHERE a.action LIKE 'auto:%'
             ORDER BY a.seq DESC
             LIMIT ?
            """,
            (size,),
        ).fetchall()
        total_row = self._conn.execute(
            "SELECT COUNT(*) AS count FROM health_actions WHERE action LIKE 'auto:%'"
        ).fetchone()
        return {
            "items": [
                {
                    "eventId": row["event_id"],
                    "eventTitle": row["event_title"],
                    "eventKind": row["event_kind"],
                    "accountId": row["account_id"],
                    "action": row["action"],
                    "ok": bool(row["ok"]),
                    "message": row["message"],
                    "at": row["at"],
                }
                for row in rows
            ],
            "total": int(total_row["count"] or 0),
            "checkedAt": self._stamp(),
        }

    def _event_row(self, event_id: str) -> sqlite3.Row:
        row = self._conn.execute(
            "SELECT * FROM health_events WHERE id = ?", (event_id,)
        ).fetchone()
        if row is None:
            raise HealthCenterError("事件不存在或已被清理")
        return row

    def _retry_map(self, event_ids: list[str]) -> dict[str, dict[str, Any]]:
        """一条 SQL 取回每条事件的自动补跑次数与最后一次时间。

        逐个事件查 ``health_actions`` 会变 N+1；列表一次 200 条时差距很明显。
        """
        if not event_ids:
            return {}
        placeholders = ",".join("?" for _ in event_ids)
        rows = self._conn.execute(
            f"""
            SELECT event_id,
                   COUNT(*) AS attempts,
                   MAX(at) AS last_at,
                   SUM(CASE WHEN ok = 1 THEN 1 ELSE 0 END) AS ok_attempts
              FROM health_actions
             WHERE action = 'auto:activity_rerun'
               AND event_id IN ({placeholders})
             GROUP BY event_id
            """,
            tuple(event_ids),
        ).fetchall()
        return {str(row["event_id"]): dict(row) for row in rows}

    def _row_payload(
        self, row: sqlite3.Row, retry: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        if retry is None:
            retry = self._retry_map([str(row["id"])]).get(str(row["id"]), {})
        attempts = int(retry.get("attempts") or 0)
        # 「下次可自动补跑」= 上次补跑时间 + 冷却窗口；已经过了就留空（下一轮就会试）。
        next_retry_at = ""
        if attempts:
            last = _parse_iso(retry.get("last_at"))
            if last is not None:
                upcoming = (last + timedelta(hours=AUTO_RERUN_COOLDOWN_HOURS)).replace(
                    microsecond=0
                )
                if upcoming > self._now():
                    next_retry_at = upcoming.isoformat()
        evidence = _json_loads(row["evidence"], {})
        # 「已转人工」= 自动补跑已经不会再动了：原因本身重跑无效，或已经试满上限。
        # 前端据此把「下次自动重试」换成「需要你处理」，不让人一直等一个不会发生的重试。
        auto_manual = False
        if row["kind"] == "activity_failed":
            reason = str(
                evidence.get("reason") or classify_failure(str(evidence.get("message") or ""))
            )
            auto_manual = (
                reason in AUTO_RERUN_SKIP_REASONS or attempts >= AUTO_RERUN_MAX_ATTEMPTS
            )
        return {
            "id": row["id"],
            "kind": row["kind"],
            "severity": row["severity"],
            "state": row["state"],
            "scope": row["scope"],
            "accountId": row["account_id"],
            "title": row["title"],
            "detail": row["detail"],
            "evidence": evidence,
            "actions": _json_loads(row["actions"], []),
            "firstSeenAt": row["first_seen_at"],
            "lastSeenAt": row["last_seen_at"],
            "stateChangedAt": row["state_changed_at"],
            "snoozedUntil": row["snoozed_until"],
            "resolvedAt": row["resolved_at"],
            # 自动补跑的战况：前端据此告诉用户「试过几次、下次什么时候再试」，
            # 手动点「重跑这一项」不受这个冷却限制。
            "autoAttempts": attempts,
            "autoRetryAt": next_retry_at,
            "autoManual": auto_manual,
        }

    # ---------- 处置 ----------

    def ack(self, event_id: str) -> dict[str, Any]:
        row = self._event_row(event_id)
        if row["state"] == STATE_RESOLVED:
            raise HealthCenterError("事件已经解决，无需确认")
        self._set_state(event_id, STATE_ACKED)
        return self._row_payload(self._event_row(event_id))

    def snooze(self, event_id: str, hours: int = 24) -> dict[str, Any]:
        row = self._event_row(event_id)
        if row["state"] == STATE_RESOLVED:
            raise HealthCenterError("事件已经解决，无需稍后提醒")
        span = max(1, min(int(hours), MAX_SNOOZE_HOURS))
        until = (self._now() + timedelta(hours=span)).replace(microsecond=0).isoformat()
        with self._lock, transaction(self._conn):
            self._conn.execute(
                """
                UPDATE health_events
                   SET state = ?, snoozed_until = ?, state_changed_at = ?
                 WHERE id = ?
                """,
                (STATE_SNOOZED, until, self._stamp(), event_id),
            )
        return self._row_payload(self._event_row(event_id))

    def bulk(self, event_ids: list[str], *, op: str, hours: int = 24) -> dict[str, Any]:
        done = 0
        skipped = 0
        for event_id in dict.fromkeys(event_ids):
            try:
                if op == "ack":
                    self.ack(event_id)
                elif op == "snooze":
                    self.snooze(event_id, hours)
                else:
                    raise HealthCenterError(f"未知操作：{op}")
                done += 1
            except HealthCenterError:
                skipped += 1
        return {"ok": True, "done": done, "skipped": skipped}

    def _set_state(self, event_id: str, state: str) -> None:
        with self._lock, transaction(self._conn):
            self._conn.execute(
                "UPDATE health_events SET state = ?, state_changed_at = ? WHERE id = ?",
                (state, self._stamp(), event_id),
            )

    def act(self, event_id: str, action_id: str) -> dict[str, Any]:
        row = self._event_row(event_id)
        if row["state"] == STATE_RESOLVED:
            raise HealthCenterError("事件已经解决，不能再执行处置")
        actions = _json_loads(row["actions"], [])
        chosen = next(
            (item for item in actions if isinstance(item, dict) and item.get("id") == action_id),
            None,
        )
        if chosen is None:
            raise HealthCenterError("这个事件不允许该操作")
        key = f"{event_id}:{action_id}"
        last = self._last_action.get(key)
        if last is not None and self._clock() - last < ACTION_COOLDOWN_SECONDS:
            raise HealthCenterError("刚刚执行过，请稍候再试")
        kind = str(chosen.get("kind") or "")
        try:
            message = self._dispatch(kind, row, chosen)
        except HealthCenterError:
            raise
        except Exception as exc:  # noqa: BLE001 - 失败要留审计，同时给用户可读消息
            logger.exception("健康事件处置失败：%s / %s", event_id, action_id)
            self._audit(event_id, kind, ok=False, message=f"{type(exc).__name__}：{exc}")
            raise HealthCenterError(f"处置失败：{exc}") from exc
        self._last_action[key] = self._clock()
        self._audit(event_id, kind, ok=True, message=message)
        return {
            "ok": True,
            "message": message,
            "event": self._row_payload(self._event_row(event_id)),
        }

    def _dispatch(self, kind: str, row: sqlite3.Row, action: dict[str, Any]) -> str:
        evidence = _json_loads(row["evidence"], {})
        if kind == "navigate":
            # 跳页由前端处理，服务端不接受把它当动作执行。
            raise HealthCenterError("跳转类动作不需要服务端执行")
        if kind == "login_probe":
            if self._login_probes is None or not row["account_id"]:
                raise HealthCenterError("登录复检服务不可用")
            result = self._login_probes.probe([row["account_id"]])
            item = (result.get("items") or [{}])[0]
            state = str(item.get("state") or "unknown")
            return f"复检完成：{state}"
        if kind == "credential_refresh":
            if self._lifecycle is None or not row["account_id"]:
                raise HealthCenterError("续期服务不可用")
            account = self._repo.get(row["account_id"])
            results = self._lifecycle.sweep([account], mode=MODE_FORCE)
            return self._lifecycle.describe(results, MODE_FORCE)
        if kind == "activity_rerun":
            if self._activities is None:
                raise HealthCenterError("活动服务不可用")
            pairs = self._evidence_pairs(evidence, row)
            if not pairs:
                raise HealthCenterError("这个事件没有可重跑的活动")
            report = self._activities.rerun_failed(self._accounts(), pairs)
            summary = report.get("summary") or {}
            parts = [
                f"成功 {summary.get('ok', 0)}",
                f"失败 {summary.get('failed', 0)}",
            ]
            if summary.get("skipped"):
                parts.append(f"跳过 {summary['skipped']}")
            return "重跑完成：" + "，".join(parts)
        if kind == "schedule_run":
            if self._scheduler is None:
                raise HealthCenterError("调度器不可用")
            task_key = str(action.get("taskKey") or evidence.get("taskKey") or "")
            outcome = self._scheduler.run_now(task_key)
            return str(outcome.get("result") or "已执行")
        if kind == "compat_confirm":
            if self._compat is None:
                raise HealthCenterError("兼容雷达不可用")
            self._compat.confirm(str(row["scope"]))
            return "已确认当前结构兼容"
        if kind == "compat_probe":
            if self._compat is None:
                raise HealthCenterError("兼容雷达不可用")
            payload = self._compat.probe(manual=True)
            changed = payload.get("changed") or []
            if not changed:
                return "探测完成，结构未变化"
            return f"探测完成，{len(changed)} 个作用域结构仍有变化"
        if kind == "isolation_release":
            if self._isolation is None or not row["account_id"]:
                raise HealthCenterError("隔离服务不可用")
            try:
                self._isolation.release(str(row["account_id"]))
            except LookupError as exc:
                raise HealthCenterError(str(exc)) from exc
            return "已解除隔离，账号重新参与网关选号"
        raise HealthCenterError(f"未知的处置动作：{kind}")

    @staticmethod
    def _evidence_pairs(evidence: dict[str, Any], row: sqlite3.Row) -> list[tuple[str, str]]:
        """事件登记的「账号 + 活动」组合。

        单号事件只有一条；本机网络类失败被合并成一条事件，``pairs`` 里有多条，
        重跑时一次性全补上，用户不用逐个事件点。
        """
        pairs: list[tuple[str, str]] = []
        raw = evidence.get("pairs")
        if isinstance(raw, list):
            for item in raw:
                if isinstance(item, dict):
                    account_id = str(item.get("accountId") or "")
                    key = str(item.get("key") or "")
                elif isinstance(item, (list, tuple)) and len(item) == 2:
                    account_id, key = str(item[0] or ""), str(item[1] or "")
                else:
                    continue
                if account_id and key:
                    pairs.append((account_id, key))
        if pairs:
            return pairs
        account_id = str(evidence.get("accountId") or row["account_id"] or "")
        key = str(evidence.get("key") or "")
        return [(account_id, key)] if account_id and key else []

    def _audit(self, event_id: str, action: str, *, ok: bool, message: str) -> None:
        with self._lock, transaction(self._conn):
            self._conn.execute(
                """
                INSERT INTO health_actions (event_id, action, ok, message, at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (event_id, action, int(ok), message, self._stamp()),
            )

    def _auto_attempts(self, event_id: str, action: str) -> int:
        """同一事件已经自动处置过几次（含失败）——审计里写「第几次」用。"""
        row = self._conn.execute(
            "SELECT COUNT(*) FROM health_actions WHERE event_id = ? AND action = ?",
            (event_id, action),
        ).fetchone()
        return int(row[0]) if row else 0

    def _resolve_event(self, event_id: str) -> None:
        """把事件直接置为已解决。

        补跑成功就是「信号已经消失」：不等下一轮采集，避免用户在刷新前一直看到
        一条已经修好的告警。
        """
        stamp = self._stamp()
        with self._lock, transaction(self._conn):
            self._conn.execute(
                """
                UPDATE health_events
                   SET state = ?, resolved_at = ?, state_changed_at = ?
                 WHERE id = ? AND state != ?
                """,
                (STATE_RESOLVED, stamp, stamp, event_id, STATE_RESOLVED),
            )

    @staticmethod
    def _rerun_outcome(
        results: list[dict[str, Any]], account_id: str, key: str
    ) -> tuple[str, str, str]:
        """从补跑结果里取这一项（账号 + 活动）的结论。

        返回 ``(status, note, reason)``：``reason`` 是跳过的分类（done / upstream /
        prereq / detect / other），自动处置据此判断「网络类失败是否已经收口」。
        """
        matched = [
            item
            for item in results
            if str(item.get("accountId") or "") == account_id
            and _same_activity(str(item.get("key") or ""), key)
        ]
        if not matched:
            return "", "补跑结果里没有这一项，按未解决处理", ""
        if any(str(item.get("status") or "") == RESULT_OK for item in matched):
            message = next(
                (
                    str(item.get("message") or "")
                    for item in matched
                    if str(item.get("status") or "") == RESULT_OK and item.get("message")
                ),
                "",
            )
            return RESULT_OK, message or "已成功", ""
        first = matched[0]
        message = str(first.get("message") or "").strip()
        status = str(first.get("status") or "") or RESULT_FAILED
        reason = str(first.get("reason") or "")
        return status, message or f"状态 {status}", reason

    @staticmethod
    def _rerun_recovered(outcome: tuple[str, str, str], failure_reason: str) -> bool:
        """补跑结果算不算「这次失败已经收口」。

        网络 / 上游类失败只是临时不通：补跑拿到 ``ok``，或拿到确定结论
        （``done`` 今天已完成 / ``upstream`` 上游暂无）都算收口 —— 否则一句
        「没有可自动执行的成长任务」会让事件在「未解决」里挂一整天。
        凭据 / 业务类失败仍必须真成功，跳过不算。
        """
        status, _note, reason = outcome
        if status == RESULT_OK:
            return True
        return (
            failure_reason in (FAILURE_NETWORK, FAILURE_UPSTREAM)
            and status == RESULT_SKIPPED
            and reason in (REASON_DONE, REASON_UPSTREAM)
        )

    def actions(self, event_id: str, limit: int = 20) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            """
            SELECT action, ok, message, at FROM health_actions
             WHERE event_id = ? ORDER BY seq DESC LIMIT ?
            """,
            (event_id, max(1, min(int(limit), 200))),
        ).fetchall()
        return [
            {
                "action": row["action"],
                "ok": bool(row["ok"]),
                "message": row["message"],
                "at": row["at"],
            }
            for row in rows
        ]

    # ---------- 自动处置 ----------

    def auto_dispose(self, *, force: bool = False) -> dict[str, Any]:
        """执行一轮安全自动处置。

        ``force=True`` 只用于用户显式点击「立即处置 / 体检并修复」：即使设置里
        关掉了自动开关，也执行这一次；仍然只走白名单，仍然受 3/20 上限约束。
        """
        if self._preferences is None:
            return {"enabled": False, "busy": False, "message": "自动处置未开启"}
        prefs = self._preferences.load()
        do_refresh = force or prefs.health_auto_refresh
        do_rerun = force or prefs.health_auto_rerun
        if not (do_refresh or do_rerun):
            return {"enabled": False, "busy": False, "message": "自动处置未开启"}
        if not self._auto_lock.acquire(blocking=False):
            return {
                "enabled": True,
                "busy": True,
                "refreshed": 0,
                "rerunPairs": 0,
                "rerunSummary": None,
                "message": "自动处置正在运行，请稍后再试",
            }
        try:
            return self._auto_dispose(do_refresh=do_refresh, do_rerun=do_rerun)
        finally:
            self._auto_lock.release()

    def _auto_dispose(self, *, do_refresh: bool, do_rerun: bool) -> dict[str, Any]:
        self.snapshot(state="active")
        rows = self._conn.execute(
            "SELECT * FROM health_events WHERE state IN (?, ?, ?) ORDER BY last_seen_at DESC",
            ACTIVE_STATES,
        ).fetchall()
        refreshed = 0
        rerun_pairs: list[tuple[str, str]] = []
        rerun_plan: list[tuple[str, list[tuple[str, str]], str]] = []
        for row in rows:
            actions = _json_loads(row["actions"], [])
            kinds = {str(item.get("kind")) for item in actions if isinstance(item, dict)}
            if do_refresh and "credential_refresh" in kinds:
                if (
                    refreshed >= AUTO_REFRESH_LIMIT
                    or not row["account_id"]
                    or self._lifecycle is None
                    or not self._auto_refresh_due(row)
                    or self._recent_auto_action(row["id"], "auto:credential_refresh")
                ):
                    continue
                try:
                    account = self._repo.get(row["account_id"])
                    results = self._lifecycle.sweep([account], mode=MODE_FORCE)
                    message = self._lifecycle.describe(results, MODE_FORCE)
                    self._audit(row["id"], "auto:credential_refresh", ok=True, message=message)
                    refreshed += 1
                except Exception as exc:  # noqa: BLE001 - 单号失败不影响其它处置
                    self._audit(
                        row["id"],
                        "auto:credential_refresh",
                        ok=False,
                        message=f"{type(exc).__name__}：{exc}",
                    )
            if do_rerun and row["kind"] == "activity_failed":
                evidence = _json_loads(row["evidence"], {})
                reason = str(
                    evidence.get("reason")
                    or classify_failure(str(evidence.get("message") or ""))
                )
                attempts = self._auto_attempts(row["id"], "auto:activity_rerun")
                # 凭据 / 前置条件类失败重跑不会好；同一个失败项试满 3 次也不再来回打上游，
                # 这两种情况一律留给人处理（事件上会标「需人工」）。
                if reason in AUTO_RERUN_SKIP_REASONS or attempts >= AUTO_RERUN_MAX_ATTEMPTS:
                    continue
                # 补跑失败也算「试过了」：24 小时内不再自动重打，避免失败项每轮
                # 都被拉出来再失败一次，把上游风控和流水一起放大。
                if self._recent_auto_action(
                    row["id"],
                    "auto:activity_rerun",
                    hours=AUTO_RERUN_COOLDOWN_HOURS,
                    only_ok=False,
                ):
                    continue
                pairs = self._evidence_pairs(evidence, row)
                # 整条事件的所有组合要么一起补跑、要么等下一轮：只跑一半会让
                # 「这一项是否还失败」的判定失真。
                if pairs and len(rerun_pairs) + len(pairs) <= AUTO_RERUN_LIMIT:
                    rerun_pairs.extend(pairs)
                    rerun_plan.append((str(row["id"]), pairs, reason))

        rerun_result: dict[str, Any] | None = None
        if rerun_pairs and self._activities is not None:
            try:
                report = self._activities.rerun_failed(self._accounts(), rerun_pairs)
                summary = dict(report.get("summary") or {})
                results = [
                    item for item in (report.get("results") or []) if isinstance(item, dict)
                ]
                resolved = 0
                for event_id, pairs, failure_reason in rerun_plan:
                    # 聚合事件带着多条组合：全部收口才算这一条事件解决，
                    # 只要还有一项没成，就保留事件并写清是哪一项。
                    outcomes = [self._rerun_outcome(results, *pair) for pair in pairs]
                    attempts = self._auto_attempts(event_id, "auto:activity_rerun") + 1
                    if all(
                        self._rerun_recovered(item, failure_reason) for item in outcomes
                    ):
                        resolved += 1
                        note = next((text for _, text, _ in outcomes if text), "已成功")
                        self._audit(
                            event_id,
                            "auto:activity_rerun",
                            ok=True,
                            message=f"第 {attempts} 次补跑成功，事件已解决：{note}",
                        )
                        self._resolve_event(event_id)
                    else:
                        note = next(
                            (
                                item[1]
                                for item in outcomes
                                if not self._rerun_recovered(item, failure_reason) and item[1]
                            ),
                            "补跑结果里没有这一项，按未解决处理",
                        )
                        # 失败 / 跳过 / 没返回都保留事件：24 小时内不再自动重试，
                        # 尝试次数写进审计，避免「补跑了但没人知道结果」。
                        self._audit(
                            event_id,
                            "auto:activity_rerun",
                            ok=False,
                            message=(
                                f"第 {attempts} 次补跑未成功"
                                f"（{AUTO_RERUN_COOLDOWN_HOURS} 小时内不再自动重试）：{note}"
                            ),
                        )
                summary["resolved"] = resolved
                rerun_result = summary
            except Exception as exc:  # noqa: BLE001
                for event_id, _, _failure_reason in rerun_plan:
                    self._audit(
                        event_id,
                        "auto:activity_rerun",
                        ok=False,
                        message=f"{type(exc).__name__}：{exc}",
                    )

        return {
            "enabled": True,
            "busy": False,
            "refreshed": refreshed,
            "rerunPairs": len(rerun_pairs),
            "rerunSummary": rerun_result,
        }

    # ---------- 小工具 ----------

    def _recent_auto_action(
        self, event_id: str, action: str, *, hours: int = 12, only_ok: bool = True
    ) -> bool:
        """同一事件在窗口内已经自动处置过就不再重复，避免一天续期两次 / 补跑两次。

        ``only_ok=False`` 时把失败的尝试也算进去：补跑失败同样要等到下一个 24h
        窗口，否则每一轮都会把同一个失败项再打一次上游。
        """
        cutoff = (self._now() - timedelta(hours=hours)).replace(microsecond=0).isoformat()
        sql = "SELECT 1 FROM health_actions WHERE event_id = ? AND action = ? AND at >= ?"
        if only_ok:
            sql += " AND ok = 1"
        row = self._conn.execute(f"{sql} LIMIT 1", (event_id, action, cutoff)).fetchone()
        return row is not None

    def _auto_refresh_due(self, row: sqlite3.Row) -> bool:
        """自动续期只处理「已过期」或「24 小时内到期」，不碰续期连败与 7 天窗口。

        连续失败的号再自动打一次，大概率还是失败，还会放大风控；7 天窗口留给
        日常 ``due`` 巡检，不必在健康中心里提前动手。
        """
        if row["kind"] in ("credential_expired", "login_expiring"):
            return True
        if row["kind"] != "credential_expiring":
            return False
        expires_at = _json_loads(row["evidence"], {}).get("expiresAt")
        moment = _parse_iso(expires_at)
        return moment is not None and moment <= self._now() + EXPIRING_WINDOW

    def _name(self, account: Any) -> str:
        return str(getattr(account, "display_name", "") or f"账号 {account.id[-8:]}")

    def _soon(self, text: Any, now: datetime, window: timedelta) -> bool:
        """到期时间是否落在「现在之后、窗口之内」；已过期交给凭据事件。"""
        moment = _parse_iso(text)
        return moment is not None and now < moment <= now + window

    def _can_refresh(self, account_id: str) -> bool:
        try:
            kind, credential = self._repo.credential_record(account_id)
            return refreshable(kind, credential)
        except Exception:  # noqa: BLE001 - 读不到凭据就不提供续期按钮
            return False
