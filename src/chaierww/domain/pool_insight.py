"""号池洞察：每号可调度分、额度耗尽预测、补号计划与到期日历。

四条硬规则：

1. **判定同源**：可调度分只吃 ``GatewayRelay.state_map`` 的四态（可用 / 冷却 /
   耗尽 / 排除）加上登录态、凭据到期、续期熔断与余额速度，不另造一套「能不能用」
   的标准 —— 卡片上说「主力」的号，网关里也一定是可用的号。
2. **数据不足就是 None**：余额、消耗速度、剩余天数拿不到真实数据时返回 ``None``，
   不拿 0 冒充（0 会让界面显示「今天耗尽」，那是谎报）。
3. **预测只用真实快照**：按近 7 天积分快照的净下降推算日消耗；余额上升（签到 /
   充值）不算消耗。样本不足 2 个点时不给预测。
4. **只读**：本模块不发任何上游请求、不写库；补号计划是「按现状外推」，不是命令。
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from math import ceil
from typing import Any

from chaierww.domain.credential_lifecycle import AUTH_FAILURE_LIMIT
from chaierww.domain.login_health import LOGIN_BLOCKED, LOGIN_INVALID

#: 透支预测使用的快照窗口（天），与 `pool_health.CREDITS_WINDOW_DAYS` 保持一致。
CREDITS_WINDOW_DAYS = 7
#: 补号计划 / 到期日历的默认前瞻天数。
DEFAULT_HORIZON_DAYS = 30

BAND_PRIMARY = "primary"
BAND_BACKUP = "backup"
BAND_WATCH = "watch"
BAND_COOLING = "cooling"
BANDS: tuple[str, ...] = (BAND_PRIMARY, BAND_BACKUP, BAND_WATCH, BAND_COOLING)

#: 可调度分分档阈值（闭区间下界）。
BAND_MIN_SCORE: dict[str, int] = {
    BAND_PRIMARY: 75,
    BAND_BACKUP: 50,
    BAND_WATCH: 25,
    BAND_COOLING: 0,
}

#: 三种使用策略：均衡 / 先耗快耗尽 / 保大不保小。
STRATEGY_BALANCED = "balanced"
STRATEGY_DRAIN_FIRST = "drainFirst"
STRATEGY_KEEP_LARGE = "keepLarge"
STRATEGIES: tuple[str, ...] = (STRATEGY_BALANCED, STRATEGY_DRAIN_FIRST, STRATEGY_KEEP_LARGE)

#: 余额低于这个值算「快用完」，只降分不建议停用。
LOW_CREDITS = 50.0

#: 每条原因的分值权重（正数 = 扣分）。界面按 code 出文案，不展示权重。
REASON_WEIGHTS: dict[str, int] = {
    "unavailable": 100,
    "excluded": 100,
    "isolated": 80,
    "exhausted": 100,
    "cooling": 80,
    "authPaused": 45,
    "expiring24h": 35,
    "expired": 100,
    "expiring7d": 18,
    "lowCredits": 15,
    "creditsLowDays": 12,
    "lowSuccessRate": 15,
}


@dataclass(frozen=True, slots=True)
class AccountFacts:
    """打分所需的单号事实；全部可选，缺什么就当「未知」，不当成坏。"""

    state: str = "usable"
    login_state: str = "unknown"
    isolated: bool = False
    expires_at: str | None = None
    failures: int = 0
    credits: float | None = None
    burn_per_day: float | None = None
    days_left: float | None = None
    success_rate: float | None = None


@dataclass(frozen=True, slots=True)
class SnapshotPoint:
    at: datetime
    credits: float


def _parse_at(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _band_of(score: int) -> str:
    for band in BANDS:
        if score >= BAND_MIN_SCORE[band]:
            return band
    return BAND_COOLING


def score_account(facts: AccountFacts, *, now: datetime | None = None) -> dict[str, Any]:
    """把单号事实压成 ``score / band / reasons``。

    硬性不可用（需重登、被排除、隔离、耗尽）直接 0 分进冷却档；其余按到期、
    熔断、余额与成功率逐项扣分。原因列表保留「因为什么扣分」，界面据此解释。
    """
    moment = now or datetime.now(UTC)
    reasons: list[dict[str, Any]] = []
    score = 100

    def deduct(code: str, *, force: bool = False) -> None:
        nonlocal score
        weight = REASON_WEIGHTS[code]
        reasons.append({"code": code, "weight": weight})
        score = 0 if force else score - weight

    if facts.state == "unavailable" or facts.login_state in (LOGIN_INVALID, LOGIN_BLOCKED):
        deduct("unavailable", force=True)
    if facts.state == "excluded":
        deduct("excluded", force=True)
    if facts.isolated:
        deduct("isolated", force=True)
    if facts.state == "exhausted":
        deduct("exhausted", force=True)
    if facts.expires_at:
        moment_expiry = _parse_at(facts.expires_at)
        if moment_expiry is not None:
            if moment_expiry <= moment:
                deduct("expired", force=True)
            elif moment_expiry - moment <= timedelta(hours=24):
                deduct("expiring24h")
            elif moment_expiry - moment <= timedelta(days=7):
                deduct("expiring7d")
    if facts.failures >= AUTH_FAILURE_LIMIT:
        deduct("authPaused")
    if facts.state == "cooling":
        deduct("cooling")
    if facts.credits is not None and facts.credits <= LOW_CREDITS:
        deduct("lowCredits")
    if facts.days_left is not None and facts.days_left <= 1:
        deduct("creditsLowDays")
    if facts.success_rate is not None and facts.success_rate < 0.8:
        deduct("lowSuccessRate")

    score = max(0, min(100, score))
    return {
        "score": score,
        "band": _band_of(score),
        "reasons": reasons,
    }


def burn_for(
    snapshots: list[dict[str, Any]],
    *,
    now: datetime | None = None,
    window_days: int = CREDITS_WINDOW_DAYS,
    current: float | None = None,
) -> dict[str, Any]:
    """单号积分速度与耗尽预测；样本不足或余额只涨不跌时返回 ``None``。

    ``current`` 是缓存里的最新余额（比「快照最后一点」新）；没有就用快照末点。
    剩余天数 = 当前余额 / 日消耗；日期按**本地自然日**给，和界面日历一致。
    """
    moment = now or datetime.now(UTC)
    cutoff = moment - timedelta(days=window_days)
    points: list[SnapshotPoint] = []
    for item in snapshots or []:
        if not isinstance(item, dict):
            continue
        at = _parse_at(item.get("at"))
        credits = _number(item.get("credits"))
        if at is None or credits is None:
            continue
        points.append(SnapshotPoint(at=at, credits=credits))
    points.sort(key=lambda point: point.at)

    balance = current if current is not None else (points[-1].credits if points else None)
    window = [point for point in points if point.at >= cutoff]
    if len(window) < 2 or balance is None:
        return {
            "credits": balance,
            "burnPerDay": None,
            "daysLeft": None,
            "exhaustDate": None,
            "points": len(points),
        }
    drop = window[0].credits - window[-1].credits
    span_days = (window[-1].at - window[0].at).total_seconds() / 86400.0
    if drop <= 0 or span_days <= 0:
        return {
            "credits": balance,
            "burnPerDay": None,
            "daysLeft": None,
            "exhaustDate": None,
            "points": len(points),
        }
    burn = drop / span_days
    days_left = round(balance / burn, 1) if burn > 0 and balance >= 0 else None
    exhaust = (
        (moment.astimezone().date() + timedelta(days=ceil(days_left))).isoformat()
        if days_left is not None
        else None
    )
    return {
        "credits": balance,
        "burnPerDay": round(burn, 1),
        "daysLeft": days_left,
        "exhaustDate": exhaust,
        "points": len(points),
    }


def sort_key(strategy: str, row: dict[str, Any]) -> tuple[Any, ...]:
    """按策略排序：均衡看分，先耗快耗尽看剩余天数，保大不保小先耗小余额。"""
    score = int(row.get("score") or 0)
    days = row.get("daysLeft")
    credits = row.get("credits")
    days_key = (days is None, days if days is not None else 0.0)
    credits_key = (credits is None, credits if credits is not None else 0.0)
    if strategy == STRATEGY_DRAIN_FIRST:
        return (*days_key, -score, str(row.get("displayName") or ""))
    if strategy == STRATEGY_KEEP_LARGE:
        # 余额小的先上场，大余额留到最后 —— 这就是「保大不保小」。
        return (*credits_key, *days_key, -score)
    return (-score, *days_key, str(row.get("displayName") or ""))


def expiry_calendar(
    rows: list[dict[str, Any]],
    *,
    now: datetime | None = None,
    days: int = DEFAULT_HORIZON_DAYS,
) -> dict[str, Any]:
    """凭据到期日历：未来 ``days`` 天逐日分布，附带平台 / 分组小计。

    ``rows`` 每项至少要有 ``accountId / expiresAt / platform / groupName``。
    已过期的单独进 ``expired``，不混进日历 —— 那是「现在就得处理」的另一件事。
    """
    moment = now or datetime.now(UTC)
    today = moment.astimezone().date()
    horizon = max(1, min(int(days or DEFAULT_HORIZON_DAYS), 90))
    buckets: dict[str, dict[str, Any]] = {}
    for offset in range(horizon):
        key = (today + timedelta(days=offset)).isoformat()
        buckets[key] = {"date": key, "count": 0, "platforms": {}, "groups": {}}

    expired: list[dict[str, Any]] = []
    week = 0
    month = 0
    for row in rows:
        at = _parse_at(row.get("expiresAt"))
        if at is None:
            continue
        day = at.astimezone().date()
        if day < today:
            expired.append(
                {
                    "accountId": row.get("accountId"),
                    "displayName": row.get("displayName"),
                    "platform": row.get("platform"),
                    "groupName": row.get("groupName") or "",
                    "expiresAt": row.get("expiresAt"),
                }
            )
            continue
        key = day.isoformat()
        bucket = buckets.get(key)
        if bucket is None:
            # 超出前瞻窗口的只计数，不展开：日历只画窗口内的格子。
            continue
        bucket["count"] += 1
        platform = str(row.get("platform") or "")
        bucket["platforms"][platform] = bucket["platforms"].get(platform, 0) + 1
        group = str(row.get("groupName") or "")
        bucket["groups"][group] = bucket["groups"].get(group, 0) + 1
        offset = (day - today).days
        if offset <= 7:
            week += 1
        month += 1

    return {
        "days": horizon,
        "start": today.isoformat(),
        "buckets": list(buckets.values()),
        "week": week,
        "month": month,
        "expired": expired,
    }


def supply_plan(
    rows: list[dict[str, Any]],
    *,
    min_healthy: int,
    now: datetime | None = None,
    horizon_days: int = DEFAULT_HORIZON_DAYS,
) -> dict[str, Any]:
    """补号计划：按「到期 + 额度耗尽」逐日外推健康号，找出第一次跌破阈值的日子。

    ``rows`` 每项要有 ``state / expiresAt / daysLeft``；只做确定性外推，
    不估「未来会坏几个号」—— 那需要历史故障率，没有就不编。
    """
    moment = now or datetime.now(UTC)
    today = moment.astimezone().date()
    horizon = max(1, min(int(horizon_days or DEFAULT_HORIZON_DAYS), 90))

    losses: list[dict[str, Any]] = []
    for row in rows:
        state = str(row.get("state") or "")
        if state != "usable":
            # 当前就不可调度的号不计入「健康」，也不算「未来损失」。
            continue
        expiry = _parse_at(row.get("expiresAt"))
        expiry_day = expiry.astimezone().date() if expiry is not None else None
        days_left = _number(row.get("daysLeft"))
        exhaust_day = (
            today + timedelta(days=ceil(days_left)) if days_left is not None else None
        )
        when: date | None = None
        reason = ""
        if expiry_day is not None and expiry_day <= today:
            continue  # 今天已过期的号不算健康，由 health 计数负责
        if expiry_day is not None and exhaust_day is not None:
            if expiry_day <= exhaust_day:
                when, reason = expiry_day, "expiry"
            else:
                when, reason = exhaust_day, "credits"
        elif expiry_day is not None:
            when, reason = expiry_day, "expiry"
        elif exhaust_day is not None:
            when, reason = exhaust_day, "credits"
        if when is None:
            continue
        losses.append(
            {
                "accountId": row.get("accountId"),
                "displayName": row.get("displayName"),
                "platform": row.get("platform"),
                "date": when.isoformat(),
                "reason": reason,
            }
        )

    healthy_now = sum(1 for row in rows if str(row.get("state")) == "usable")
    projected: list[dict[str, Any]] = []
    needed: int | None = None
    needed_at: str | None = None
    days_until: int | None = None
    for offset in range(horizon):
        day = today + timedelta(days=offset)
        key = day.isoformat()
        healthy = healthy_now - sum(1 for item in losses if item["date"] <= key)
        projected.append({"date": key, "healthy": healthy})
        if needed is None and healthy < min_healthy:
            needed = min_healthy - healthy
            needed_at = key
            days_until = offset

    return {
        "minHealthy": min_healthy,
        "healthyNow": healthy_now,
        "needed": needed,
        "neededAt": needed_at,
        "daysUntil": days_until,
        "horizonDays": horizon,
        "projected": projected,
        "drivers": sorted(losses, key=lambda item: (item["date"], str(item.get("accountId")))),
    }


class PoolInsightService:
    """把「每号还能不能用、还能撑多久、什么时候要补号」压成一屏。"""

    def __init__(
        self,
        repository: Any,
        gateway: Any,
        *,
        relay: Any | None = None,
        preferences: Any | None = None,
        isolation: Any | None = None,
        credits: Any | None = None,
        scopes: tuple[str, ...] = ("workbuddy-cn", "trae-cn"),
    ) -> None:
        self._repo = repository
        self._gateway = gateway
        self._relay = relay
        self._preferences = preferences
        self._isolation = isolation
        self._credits = credits
        self._scopes = scopes

    def insight(
        self,
        strategy: str = STRATEGY_BALANCED,
        *,
        horizon_days: int = DEFAULT_HORIZON_DAYS,
    ) -> dict[str, Any]:
        moment = datetime.now(UTC)
        strategy = strategy if strategy in STRATEGIES else STRATEGY_BALANCED
        accounts = self._repo.list_all(self._scopes) if self._scopes else []
        ids = [account.id for account in accounts]
        logins = self._login_states(ids)
        expiries = self._expiries(ids)
        failures = self._failures(ids)
        states = self._states(accounts)
        isolated = self._isolated_ids()
        snapshots = self._snapshots(ids)

        rows: list[dict[str, Any]] = []
        for account in accounts:
            account_id = account.id
            state = states.get(account_id, "unavailable")
            info = self._credit_info(account_id)
            balance = getattr(info, "credits", None) if info is not None else None
            forecast = burn_for(
                snapshots.get(account_id, []),
                now=moment,
                current=_number(balance),
            )
            facts = AccountFacts(
                state=state,
                login_state=logins.get(account_id, "unknown"),
                isolated=account_id in isolated,
                expires_at=expiries.get(account_id),
                failures=failures.get(account_id, 0),
                credits=forecast["credits"],
                burn_per_day=forecast["burnPerDay"],
                days_left=forecast["daysLeft"],
            )
            scored = score_account(facts, now=moment)
            rows.append(
                {
                    "accountId": account_id,
                    "displayName": account.display_name,
                    "note": account.note,
                    "externalId": account.external_id,
                    "scope": account.scope,
                    "platform": _platform_of(account.scope),
                    "groupName": account.group_name,
                    "state": state,
                    "loginState": logins.get(account_id, "unknown"),
                    "credentialExpiresAt": expiries.get(account_id),
                    "score": scored["score"],
                    "band": scored["band"],
                    "reasons": scored["reasons"],
                    "credits": forecast["credits"],
                    "total": getattr(info, "total", None) if info is not None else None,
                    "burnPerDay": forecast["burnPerDay"],
                    "daysLeft": forecast["daysLeft"],
                    "exhaustDate": forecast["exhaustDate"],
                    "snapshotPoints": forecast["points"],
                }
            )
        rows.sort(key=lambda row: sort_key(strategy, row))

        bands = dict.fromkeys(BANDS, 0)
        for row in rows:
            bands[str(row["band"])] += 1

        min_healthy = self._min_healthy()
        return {
            "generatedAt": moment.replace(microsecond=0).isoformat(),
            "strategy": strategy,
            "windowDays": CREDITS_WINDOW_DAYS,
            "accounts": rows,
            "bands": bands,
            "supply": supply_plan(
                rows,
                min_healthy=min_healthy,
                now=moment,
                horizon_days=horizon_days,
            ),
            "calendar": expiry_calendar(
                rows,
                now=moment,
                days=horizon_days,
            ),
        }

    # ---------- 数据源 ----------

    def _login_states(self, ids: list[str]) -> dict[str, str]:
        try:
            records = self._repo.login_probes(ids)
        except Exception:  # noqa: BLE001 - 读不到就当未探测
            return {}
        return {key: value.get("state", "unknown") for key, value in records.items()}

    def _expiries(self, ids: list[str]) -> dict[str, str | None]:
        try:
            return self._repo.credential_expiries(ids)
        except Exception:  # noqa: BLE001
            return {}

    def _failures(self, ids: list[str]) -> dict[str, int]:
        try:
            return self._repo.probe_failures(ids)
        except Exception:  # noqa: BLE001
            return {}

    def _states(self, accounts: list[Any]) -> dict[str, str]:
        """与网关选号同一套四态判定；选号器不可用时退回「凭据状态」。"""
        if self._relay is not None:
            reader = getattr(self._relay, "state_map", None)
            if reader is not None:
                with contextlib.suppress(Exception):
                    return dict(reader(accounts))
        result: dict[str, str] = {}
        for account in accounts:
            state = getattr(account.credential_state, "value", str(account.credential_state))
            result[account.id] = "usable" if state == "usable" else "unavailable"
        return result

    def _isolated_ids(self) -> set[str]:
        if self._isolation is None:
            return set()
        with contextlib.suppress(Exception):
            return set(self._isolation.active_ids())
        return set()

    def _credit_info(self, account_id: str) -> Any | None:
        if self._credits is None:
            return None
        reader = getattr(self._credits, "cached", None)
        if reader is None:
            return None
        with contextlib.suppress(Exception):
            return reader(account_id)
        return None

    def _snapshots(self, account_ids: list[str]) -> dict[str, list[dict[str, Any]]]:
        """批量取积分快照；网关没有批量接口时逐个退回，读失败就当这个号没数据。"""
        reader = getattr(self._gateway, "credit_snapshots_many", None)
        if reader is not None:
            try:
                return dict(reader(account_ids))
            except Exception:  # noqa: BLE001 - 读不到预测就整列留空，不编数字
                return {}
        single = getattr(self._gateway, "credit_snapshots", None)
        if single is None:
            return {}
        result: dict[str, list[dict[str, Any]]] = {}
        for account_id in account_ids:
            try:
                result[account_id] = list(single(account_id))
            except Exception:  # noqa: BLE001
                continue
        return result

    def _min_healthy(self) -> int:
        if self._preferences is None:
            return 2
        try:
            return int(getattr(self._preferences.load(), "min_healthy_accounts", 2))
        except Exception:  # noqa: BLE001
            return 2


def _platform_of(scope: str) -> str:
    from chaierww.domain.scopes import UnknownScope, get_scope

    try:
        return get_scope(scope).platform
    except UnknownScope:
        return scope
