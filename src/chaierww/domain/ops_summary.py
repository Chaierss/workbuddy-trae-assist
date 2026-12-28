"""运维总览：健康中心顶部「系统状态」的唯一数据来源。

三条硬约定（与设置页四件套的思路一致）：

1. **子项互不拖累**：任一子系统取数失败只把该项标成「暂不可查」，其余照常返回；
2. **读不到不等于 0**：拿不到的数一律返回 ``None``，界面写「暂不可查」，
   把「没读到」显示成 0 会让人误判成「一切正常」；
3. **全程只读本机数据**：不打上游、不写库，打开页面就能立刻拿到结论。

口径与各业务接口保持一致（号池供给来自 ``pool_health``、活动进度来自活动流水、
网关成败来自网关计数器），这里只做汇总，不重新定义「健康」。
"""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

#: 凭据到期的观察窗口。顺序即界面展示顺序。
EXPIRY_WINDOWS: tuple[tuple[str, timedelta], ...] = (
    ("in24h", timedelta(hours=24)),
    ("in72h", timedelta(hours=72)),
    ("in7d", timedelta(days=7)),
)

#: 日志里算「错误」的级别。
LOG_ERROR_LEVELS = ("ERROR", "CRITICAL")

#: 单次最多读这么多日志字节，避免历史大文件把内存吃满。
MAX_LOG_BYTES = 4 * 1024 * 1024

_LOG_LINE = re.compile(
    r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\s+(?P<level>DEBUG|INFO|WARNING|ERROR|CRITICAL)\s"
)


def _parse_at(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        moment = datetime.fromisoformat(str(raw))
    except (TypeError, ValueError):
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def credential_expiry_buckets(
    expiries: list[str | None], now: datetime | None = None
) -> dict[str, int]:
    """按 24h / 72h / 7d 给凭据到期分桶。

    已过期单独一桶；拿不到到期时间的计 ``unknown`` ——
    与「已过期」分开，避免把「没读到」当成「马上过期」。
    """
    moment = now or datetime.now(UTC)
    buckets = {
        "total": len(expiries),
        "expired": 0,
        "in24h": 0,
        "in72h": 0,
        "in7d": 0,
        "later": 0,
        "unknown": 0,
    }
    for raw in expiries:
        parsed = _parse_at(raw)
        if parsed is None:
            buckets["unknown"] += 1
            continue
        left = parsed - moment
        if left.total_seconds() <= 0:
            buckets["expired"] += 1
        elif left <= EXPIRY_WINDOWS[0][1]:
            buckets["in24h"] += 1
        elif left <= EXPIRY_WINDOWS[1][1]:
            buckets["in72h"] += 1
        elif left <= EXPIRY_WINDOWS[2][1]:
            buckets["in7d"] += 1
        else:
            buckets["later"] += 1
    return buckets


def database_bytes(path: Path | None) -> int | None:
    """数据库文件大小；文件不在就当「暂不可查」，不报 0。"""
    if path is None:
        return None
    try:
        return path.stat().st_size
    except OSError:
        return None


def log_errors(logs_dir: Path | None) -> dict[str, Any] | None:
    """统计当天日志里的 ERROR / CRITICAL 行数。

    只读当前日志文件的尾部（``MAX_LOG_BYTES`` 上限），不扫历史归档：
    这个数字是「现在有没有在报错」的即时信号，不是审计账本。
    """
    if logs_dir is None or not logs_dir.is_dir():
        return None
    files = sorted(
        (path for path in logs_dir.glob("*.log*") if path.is_file()),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    if not files:
        return {"errors": 0, "warnings": 0, "bytes": 0, "file": ""}
    latest = files[0]
    try:
        size = latest.stat().st_size
        with open(latest, "rb") as handle:
            if size > MAX_LOG_BYTES:
                handle.seek(size - MAX_LOG_BYTES)
                handle.readline()  # 丢掉被截断的半行
            data = handle.read()
    except OSError:
        return None
    errors = 0
    warnings = 0
    for line in data.decode("utf-8", errors="replace").splitlines():
        matched = _LOG_LINE.match(line)
        if matched is None:
            continue
        if matched.group("level") in LOG_ERROR_LEVELS:
            errors += 1
        elif matched.group("level") == "WARNING":
            warnings += 1
    return {"errors": errors, "warnings": warnings, "bytes": size, "file": latest.name}


def activity_today_counts(rows: list[dict[str, Any]]) -> dict[str, int]:
    """把当天活动流水折成「今天做完 / 失败 / 跳过」。

    同一 (账号, 活动) 一天会跑多轮（计划任务 + 手动重跑），这里按最新一条算一次，
    与活动页「今日成效」口径一致：只要成功过一次，后续检测失败不再翻回失败。
    """
    latest: dict[tuple[str, str], str] = {}
    for row in rows:
        key = (str(row.get("account_id") or ""), str(row.get("activity_key") or ""))
        if key in latest:
            continue  # 流水按时间倒序返回，先到的是最新结论
        latest[key] = str(row.get("status") or "")
    counts = {"ok": 0, "failed": 0, "skipped": 0, "unknown": 0, "items": len(latest)}
    for status in latest.values():
        if status == "ok":
            counts["ok"] += 1
        elif status == "failed":
            counts["failed"] += 1
        elif status == "skipped":
            counts["skipped"] += 1
        else:
            counts["unknown"] += 1
    return counts


class OpsSummary:
    """把各子系统的取数包成「任一失败只标记自己」的只读汇总。

    每个入参都是零参可调用对象，返回已经收窄好的字典 —— 汇总层不关心
    scheduler / gateway 的内部结构，也就不会在它们改动时被动崩掉。
    """

    def __init__(
        self,
        *,
        schedules: Callable[[], dict[str, Any]],
        credentials: Callable[[], dict[str, Any]],
        pool: Callable[[], dict[str, Any]],
        activities: Callable[[], dict[str, Any]],
        gateway: Callable[[], dict[str, Any]],
        storage: Callable[[], dict[str, Any]],
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._schedules = schedules
        self._credentials = credentials
        self._pool = pool
        self._activities = activities
        self._gateway = gateway
        self._storage = storage
        self._now = now or (lambda: datetime.now(UTC))

    def build(self) -> dict[str, Any]:
        unavailable: list[str] = []

        def take(key: str, source: Callable[[], dict[str, Any]]) -> dict[str, Any] | None:
            try:
                return source()
            except Exception:  # noqa: BLE001 - 子项失败只标记自己，不拖垮整屏
                unavailable.append(key)
                return None

        payload: dict[str, Any] = {
            "generatedAt": self._now().isoformat(timespec="seconds"),
            "schedules": take("schedules", self._schedules),
            "credentials": take("credentials", self._credentials),
            "pool": take("pool", self._pool),
            "activities": take("activities", self._activities),
            "gateway": take("gateway", self._gateway),
            "storage": take("storage", self._storage),
        }
        payload["unavailable"] = unavailable
        return payload
