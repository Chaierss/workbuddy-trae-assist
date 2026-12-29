"""计划任务调度器（P0 / G1）：让「保活 / 自动签到」偏好真正跑起来。

## 它解决什么

`preferences.json` 里的 `keepalive` / `autoCheckin` 在过去只是布尔字段，
全仓库没有任何循环消费它们 —— 开关点了没有效果。本模块提供**最小调度器**：

- 单后台线程 + 30 s tick，按**本地时区**的时点执行任务；
- 支持一天多时点、分钟粒度、随机抖动；
- 状态落盘 `schedules.json`（与 `preferences.json` 同目录、同风格）。

## 硬边界

1. **不引入第三方调度依赖**（apscheduler 之类）：需求只有「分钟粒度 + 多时点 + 抖动」，
   依赖越少越可控。
2. **抖动按 `(日期, key, 时点)` 派生** → 同一天同一时点的抖动**稳定**，
   不会每次 tick 重摇（否则「抖动」会退化成「随机漂移」，同一天可能来回跑或漏跑）。
3. **单次失败绝不退出线程**：异常写日志后继续下一 tick。
4. **错过只补一次**：应用关闭期间错过的时点，启动后只补跑「最近一个未执行的时点」，
   不堆积补全部 —— 与 `docs/FEATURES.md` F9 一致。

## 任务与执行体分离

调度器只负责「什么时候跑」，**不知道**任务具体做什么。执行体由调用方通过
`executor(key, account_ids, activity_keys) -> str` 注入（`main.py` 里接上活动/积分服务），
这样调度器本身可以脱离网络做单测。
"""

from __future__ import annotations

import logging
import re
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import Any

from chaierww.infra.fsutil import read_json_or_default, write_json_atomic

logger = logging.getLogger("chaierww")

FILENAME = "schedules.json"

#: 共享文件锁：`schedules.json` 现在有两处写入者 —— 计划任务（本模块）与自动轮换
#: （`domain/rotation.py`）。两边都必须「读整份 → 只改自己那一段 → 写整份」，
#: 共用同一把进程内锁（RLock，可重入）才不会互相把对方的段落抹掉。
FILE_LOCK = threading.RLock()


def read_schedules(path: Path) -> dict[str, Any]:
    """读整份 `schedules.json`；文件缺失或损坏时返回空 dict（损坏文件会被隔离）。"""
    if not path.is_file():
        return {}
    raw = read_json_or_default(path, {}, logger=logger)
    return raw if isinstance(raw, dict) else {}


def write_schedules(path: Path, payload: dict[str, Any]) -> None:
    """整份写回。调用方若要在「读 → 改 → 写」之间保持原子，请自行持有 `FILE_LOCK`。"""
    with FILE_LOCK:
        write_json_atomic(path, payload)


#: 任务键。语义见 `main.py` 的执行体：keepalive = 保活探测；checkin = 只签到；
#: activity_run = 全部可自动活动（含成长任务）；
#: travel_depart / travel_claim = 派猫猫旅行「只派出」/「只回领」两个独立动作；
#: credential_refresh = 凭据巡检续期（只动到期前 30 分钟的号）；
#: session_sync = 会话镜像的只读采集（不写客户端）；
#: upstream_watch = 上游客户端版本与登录态结构指纹探测（只读，每日一次）；
#: pool_supply = 号池供给指标聚合（只读，定期检查健康数与库存天数）；
#: health_auto = 健康中心的自动处置（续期 / 补跑；两个动作在常规设置里默认开，可单独关）。
#: 拆成两个旅行任务是因为派出后猫要在路上待一段时间，同一次执行里做不完两件事。
TASK_KEYS: tuple[str, ...] = (
    "keepalive",
    "checkin",
    "activity_run",
    "travel_depart",
    "travel_claim",
    "credential_refresh",
    "session_sync",
    "upstream_watch",
    "pool_supply",
    "health_auto",
    # 批量策略：`activity_keys` 里用 `pb:<id>` 承载策略 id，见 `domain/pool_playbook.py`。
    "pool_playbook",
)

#: 抖动的可选半径（分钟）。实际偏移在 `[-n, +n]` 内确定性派生。
JITTER_CHOICES: tuple[int, ...] = (0, 5, 15, 30)

DEFAULT_TICK_SECONDS = 30.0

#: 失败后的当日补跑：等 30 分钟再跑一次（上游 5xx / 限流往往几分钟内自愈，
#: 立刻重跑只会再失败一次）。一天最多补跑 2 次，且只补到当天结束 ——
#: 跨天的补跑没有意义，第二天的正常时点会覆盖它。
RETRY_DELAY_SECONDS = 1800
RETRY_MAX_PER_DAY = 2

#: 每个计划任务保留的执行日志条数（最近 N 次）。每跑一次追加一条（时间 + 结果摘要），
#: 超出只留最近的，避免 `schedules.json` 随运行天数无限增长。
HISTORY_KEEP = 7

_TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")

#: 默认时点错开一点，避免同一时刻几个任务挤在一起打上游。
_DEFAULT_TIMES: dict[str, tuple[str, ...]] = {
    "keepalive": ("09:00",),
    "checkin": ("09:10",),
    # 活动一天两档：白天跑签到/成长任务/旅行，深夜补一档覆盖「夜猫子」
    # （23:00–08:00 才开放），否则那一项永远撞不上窗口、只能靠人半夜点。
    "activity_run": ("09:20", "23:30"),
    # 派出放在签到/活动之后；回领留到下午，给猫留出在路上的时间。
    "travel_depart": ("09:30",),
    "travel_claim": ("15:30",),
    # 凭据续期一天四次：早、中、晚、夜各看一次「有没有进入续期窗口的号」。
    # 加上启动时的一次巡检，应用即使白天没开，晚上打开也能补上。
    "credential_refresh": ("08:00", "12:00", "16:00", "20:00"),
    # 会话镜像：白天每隔两小时采一次（只读）。客户端运行中也安全，
    # 因此不需要和「客户端是否退出」对齐；关掉后只剩切号那一刻才镜像。
    "session_sync": ("10:00", "12:00", "14:00", "16:00", "18:00", "20:00", "22:00"),
    # 上游雷达每天一次即可：结构不会一天变两次，探测太勤只会打扰客户端文件。
    "upstream_watch": ("07:30",),
    # 自动处置一天两轮：早班补昨天遗留，晚班再兜一次；做不做由偏好开关决定。
    "health_auto": ("09:40", "20:40"),
    # 批量策略默认 09:45：排在签到 / 活动之后，此时账号状态最接近「今天真实状态」。
    "pool_playbook": ("09:45",),
    # 供给聚合每 30 分钟一次；纯本地计算，不打上游。
    "pool_supply": (
        "00:30", "01:00", "01:30", "02:00", "02:30", "03:00", "03:30", "04:00",
        "04:30", "05:00", "05:30", "06:00", "06:30", "07:00", "07:30", "08:00",
        "08:30", "09:00", "09:30", "10:00", "10:30", "11:00", "11:30", "12:00",
        "12:30", "13:00", "13:30", "14:00", "14:30", "15:00", "15:30", "16:00",
        "16:30", "17:00", "17:30", "18:00", "18:30", "19:00", "19:30", "20:00",
        "20:30", "21:00", "21:30", "22:00", "22:30", "23:00", "23:30",
    ),
}


class SchedulerError(RuntimeError):
    """调度器相关错误。消息面向用户，可直接展示。"""


@dataclass(frozen=True, slots=True)
class TaskSpec:
    """一个计划任务。``account_ids`` 为空 = 号池里全部账号。

    ``activity_keys`` 为空 = 执行全部活动；非空时只跑列出的活动 key，
    供「这个任务只负责某些活动」使用（如只跑每日签到、只跑派猫猫旅行）。
    """

    key: str
    enabled: bool = False
    times: tuple[str, ...] = ()
    jitter_minutes: int = 0
    account_ids: tuple[str, ...] = ()
    activity_keys: tuple[str, ...] = ()
    #: 最近一次执行的**实际时刻**。它同时充当「这一档时点今天跑过没有」的判据：
    #: 只要某个时点的计划时刻 ≤ 这个时刻，就认为该档今天已经跑过。
    last_run_at: str | None = None
    last_result: str = ""
    #: 最近 `HISTORY_KEEP` 次执行记录（`{"at": ..., "result": ..., "meta": {...}}`），
    #: 旧的在前。``meta`` 是可选的机器可读结论，供界面画状态徽标。
    history: tuple[dict[str, Any], ...] = ()
    #: 待执行的当日补跑：``{"at": due ISO, "attempt": 1|2, "day": YYYY-MM-DD,
    #: "accountIds": [...], "keys": [...]}``。``None`` = 没有待补跑。
    retry: dict[str, Any] | None = None

    def payload(self, next_run_at: str | None = None) -> dict[str, Any]:
        return {
            "key": self.key,
            "enabled": self.enabled,
            "times": list(self.times),
            "jitterMinutes": self.jitter_minutes,
            "accountIds": list(self.account_ids),
            "keys": list(self.activity_keys),
            "lastRunAt": self.last_run_at,
            "lastResult": self.last_result,
            "history": [dict(item) for item in self.history],
            "nextRunAt": next_run_at,
            "retryAt": (self.retry or {}).get("at"),
            "retry": dict(self.retry) if self.retry else None,
            "autoStartedAt": self.auto_started_at,
        }

    @property
    def auto_started_at(self) -> str | None:
        """第一次「按计划自动」跑起来的时刻；只有手动跑过时为 None。

        界面据此给一次「这个任务已经开始自动跑了」的提示 —— 手动执行不算，
        因为那是用户自己点的，不需要再告诉他一遍。
        """
        for entry in self.history:
            if entry.get("auto") is True:
                at = entry.get("at")
                if isinstance(at, str) and at:
                    return at
        return None


def _parse_hhmm(text: str) -> tuple[int, int]:
    matched = _TIME_RE.match(text.strip())
    if not matched:
        raise SchedulerError(f"时点格式应为 HH:MM，收到「{text}」")
    return int(matched.group(1)), int(matched.group(2))


def _parse_iso(text: str | None) -> datetime | None:
    if not text:
        return None
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _jitter_offset(day: datetime, key: str, time_text: str, jitter: int) -> int:
    """同一天、同一任务、同一时点 → 恒定偏移，落于 ``[-jitter, +jitter]``。"""
    if jitter <= 0:
        return 0
    digest = sha256(f"{day.date().isoformat()}|{key}|{time_text}".encode()).digest()
    return int.from_bytes(digest[:4], "big") % (2 * jitter + 1) - jitter


#: 默认开启的任务。保活 / 签到 / 全部活动都是「默认就该在跑」的日常动作，
#: 所以这里默认开（活动属于重动作，但失败项只在可重试时补跑一次，不会反复打上游）。
#: 凭据续期默认开：它只在到期前 30 分钟才发请求，日常轮次基本是空跑。
#: 上游雷达与供给聚合都是只读本地动作，默认开；前者每天一次，后者每 30 分钟一次。
#: 健康中心自动处置的任务与「续期 / 补跑」两个动作默认都开，执行体仍先读偏好，
#: 用户在常规设置里关掉任一动作就只跑另一个。
_DEFAULT_ENABLED: tuple[str, ...] = (
    "keepalive",
    "checkin",
    "activity_run",
    "credential_refresh",
    "session_sync",
    "upstream_watch",
    "pool_supply",
    "health_auto",
)

#: 默认值版本。老存档里 `enabled` 是逐任务落盘的，改 `_DEFAULT_ENABLED` 对
#: 已安装用户不生效；这里用一次性的版本号把「后来才决定默认开」的任务补开。
#: rev 2：活动从「默认关」改为「默认开」（用户仍可手动关）。
#: rev 3：活动补一个 23:30 的夜间档，覆盖夜猫子窗口。
DEFAULTS_REV = 3
_REV2_ENABLED: tuple[str, ...] = ("activity_run",)

#: rev3 要补的时点，以及「上一版默认时点」——只有还停在老默认的配置才补，
#: 用户自己改过时点的（包括只留 09:20 的）一律不动。
_REV3_TIMES: dict[str, tuple[str, ...]] = {"activity_run": ("09:20", "23:30")}
_REV3_PREV_TIMES: dict[str, tuple[str, ...]] = {"activity_run": ("09:20",)}


def _default_tasks() -> dict[str, TaskSpec]:
    return {
        key: TaskSpec(
            key=key,
            enabled=key in _DEFAULT_ENABLED,
            times=_DEFAULT_TIMES[key],
            jitter_minutes=15,
        )
        for key in TASK_KEYS
    }


class Scheduler:
    """单后台线程 + 固定 tick 的最小调度器。"""

    def __init__(
        self,
        home: Path,
        *,
        executor: Callable[
            [str, tuple[str, ...], tuple[str, ...]],
            str | tuple[str, dict[str, Any]],
        ],
        tick_seconds: float = DEFAULT_TICK_SECONDS,
        now: Callable[[], datetime] | None = None,
        tick_hook: Callable[[], None] | None = None,
    ) -> None:
        self._file = home / FILENAME
        self._executor = executor
        self._tick = max(1.0, float(tick_seconds))
        self._now = now or (lambda: datetime.now().astimezone())
        #: 每个 tick 调用一次（不参与任务判定）。用于「客户端刚退出」这类
        #: 没有定时点的边沿事件：调度器只提供心跳，具体动作由调用方决定。
        self._tick_hook = tick_hook
        self._lock = threading.RLock()
        self._tasks = self._read()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()

    # ---------- 持久化 ----------

    def _read(self) -> dict[str, TaskSpec]:
        tasks = _default_tasks()
        raw = read_schedules(self._file)
        stored = raw.get("tasks")
        if not isinstance(stored, dict):
            return tasks
        for key, item in stored.items():
            if key not in tasks or not isinstance(item, dict):
                continue
            base = tasks[key]
            tasks[key] = replace(
                base,
                enabled=bool(item.get("enabled", base.enabled)),
                times=tuple(_string_list(item.get("times"))) or base.times,
                jitter_minutes=_sanitize_jitter(item.get("jitterMinutes"), base.jitter_minutes),
                account_ids=tuple(_string_list(item.get("accountIds"))),
                activity_keys=tuple(_string_list(item.get("keys"))),
                last_run_at=(
                    item.get("lastRunAt") if isinstance(item.get("lastRunAt"), str) else None
                ),
                last_result=(
                    item.get("lastResult") if isinstance(item.get("lastResult"), str) else ""
                ),
                history=_read_history(item.get("history")),
                retry=_read_retry(item.get("retry")),
            )
            # 老版本的存档只留了「上次结果」一条。补齐成日志的第一条，
            # 免得升级后界面上明明跑过、日志区却是空的。
            migrated = tasks[key]
            if not migrated.history and migrated.last_result:
                tasks[key] = replace(
                    migrated,
                    history=(
                        {
                            "at": migrated.last_run_at or "",
                            "result": migrated.last_result,
                        },
                    ),
                )
            # 时点里若有非法项，读盘时直接丢弃，避免一条坏数据让整个调度器停摆。
            safe_times = _safe_times(tasks[key].times)
            tasks[key] = replace(tasks[key], times=safe_times or _DEFAULT_TIMES[key])
        # 默认值版本：老存档按版本号逐级补齐，已补齐的不再回改。
        try:
            rev = int(raw.get("defaultsRev") or 1)
        except (TypeError, ValueError):
            rev = 1
        # rev2：把「后来才决定默认开」的任务补开；用户自己关掉的任务不动。
        if rev < 2:
            for key in _REV2_ENABLED:
                if key in tasks:
                    tasks[key] = replace(tasks[key], enabled=True)
        # rev3：给活动补夜间档。只动仍停在上一版默认时点的配置，
        # 用户自己改过时点（哪怕只是删掉一档）的一律保留原样。
        if rev < 3:
            for key, times in _REV3_TIMES.items():
                spec = tasks.get(key)
                if spec is not None and spec.times == _REV3_PREV_TIMES.get(key):
                    tasks[key] = replace(spec, times=times)
        return tasks

    def _write(self) -> None:
        # 读整份再写回：`rotation` 段由 `domain/rotation.py` 维护，不能被这里抹掉。
        with FILE_LOCK:
            payload = read_schedules(self._file)
            payload["tasks"] = {
                key: spec.payload() for key, spec in self._tasks.items()
            }
            payload["defaultsRev"] = DEFAULTS_REV
            write_schedules(self._file, payload)

    # ---------- 查询 ----------

    def list(self) -> list[TaskSpec]:
        with self._lock:
            return [self._tasks[key] for key in TASK_KEYS if key in self._tasks]

    def payloads(self) -> list[dict[str, Any]]:
        now = self._now()
        with self._lock:
            specs = [self._tasks[key] for key in TASK_KEYS if key in self._tasks]
        return [spec.payload(self._next_run_at(spec, now)) for spec in specs]

    def get(self, key: str) -> TaskSpec:
        with self._lock:
            spec = self._tasks.get(key)
        if spec is None:
            raise SchedulerError(f"未知的计划任务：{key}")
        return spec

    # ---------- 更新 ----------

    def update(
        self,
        key: str,
        *,
        enabled: bool | None = None,
        times: Iterable[str] | None = None,
        jitter_minutes: int | None = None,
        account_ids: Iterable[str] | None = None,
        activity_keys: Iterable[str] | None = None,
    ) -> TaskSpec:
        with self._lock:
            current = self._tasks.get(key)
            if current is None:
                raise SchedulerError(f"未知的计划任务：{key}")
            new_times = current.times
            if times is not None:
                new_times = _validate_times(times)
            new_jitter = current.jitter_minutes
            if jitter_minutes is not None:
                new_jitter = _validate_jitter(jitter_minutes)
            new_accounts = current.account_ids
            if account_ids is not None:
                new_accounts = tuple(_string_list(account_ids))
            new_keys = current.activity_keys
            if activity_keys is not None:
                new_keys = tuple(dict.fromkeys(_string_list(activity_keys)))
            updated = replace(
                current,
                enabled=current.enabled if enabled is None else bool(enabled),
                times=new_times,
                jitter_minutes=new_jitter,
                account_ids=new_accounts,
                activity_keys=new_keys,
            )
            self._tasks[key] = updated
            self._write()
        return updated

    def set_enabled(self, key: str, enabled: bool) -> None:
        """启动/偏好同步时的静默启用：未知 key 直接忽略，不抛错。"""
        with self._lock:
            current = self._tasks.get(key)
            if current is None or current.enabled == bool(enabled):
                return
            self._tasks[key] = replace(current, enabled=bool(enabled))
            self._write()

    def is_enabled(self, key: str) -> bool:
        with self._lock:
            spec = self._tasks.get(key)
        return bool(spec and spec.enabled)

    # ---------- 到期判定 ----------

    def _scheduled_for(self, day: datetime, time_text: str, jitter: int, key: str) -> datetime:
        hour, minute = _parse_hhmm(time_text)
        base = day.replace(hour=hour, minute=minute, second=0, microsecond=0)
        return base + timedelta(minutes=_jitter_offset(day, key, time_text, jitter))

    def due_occurrence(self, spec: TaskSpec, now: datetime | None = None) -> datetime | None:
        """返回该任务「今天尚未执行过的、最近的、已到时点」；没有则 None。

        - 同一时点只跑一次（靠 ``last_run_at`` 记住已跑过的时点）；
        - 多个时点都错过时，只取**最近一个** —— 启动补跑一次，不堆积补全部。
        """
        moment = now or self._now()
        if not spec.enabled or not spec.times:
            return None
        last = _parse_iso(spec.last_run_at)
        best: datetime | None = None
        for text in spec.times:
            scheduled = self._scheduled_for(moment, text, spec.jitter_minutes, spec.key)
            if scheduled > moment:
                continue
            if last is not None and scheduled <= last:
                continue
            if best is None or scheduled > best:
                best = scheduled
        return best

    def due_tasks(self, now: datetime | None = None) -> list[tuple[TaskSpec, datetime]]:
        moment = now or self._now()
        with self._lock:
            specs = [self._tasks[key] for key in TASK_KEYS if key in self._tasks]
        found: list[tuple[TaskSpec, datetime]] = []
        for spec in specs:
            occurrence = self.due_occurrence(spec, moment)
            if occurrence is not None:
                found.append((spec, occurrence))
        found.sort(key=lambda pair: pair[1])
        return found

    def due_retries(self, now: datetime | None = None) -> list[TaskSpec]:
        """到点的当日补跑。跨天或已停用的补跑计划直接作废。"""
        moment = now or self._now()
        today = moment.date().isoformat()
        due: list[TaskSpec] = []
        stale: list[str] = []
        with self._lock:
            specs = [self._tasks[key] for key in TASK_KEYS if key in self._tasks]
        for spec in specs:
            plan = spec.retry
            if not plan:
                continue
            if not spec.enabled or str(plan.get("day") or "") != today:
                stale.append(spec.key)
                continue
            at = _parse_iso(str(plan.get("at") or ""))
            if at is not None and at <= moment:
                due.append(spec)
        if stale:
            with self._lock:
                for key in stale:
                    current = self._tasks.get(key)
                    if current is not None and current.retry:
                        self._tasks[key] = replace(current, retry=None)
                self._write()
        due.sort(key=lambda item: str((item.retry or {}).get("at") or ""))
        return due

    def _next_run_at(self, spec: TaskSpec, now: datetime) -> str | None:
        if not spec.enabled or not spec.times:
            return None
        best: datetime | None = None
        for text in spec.times:
            for day in (now, now + timedelta(days=1)):
                scheduled = self._scheduled_for(day, text, spec.jitter_minutes, spec.key)
                if scheduled > now and (best is None or scheduled < best):
                    best = scheduled
        return best.isoformat(timespec="seconds") if best else None

    # ---------- 执行 ----------

    def run_due(self, now: datetime | None = None) -> list[dict[str, Any]]:
        """跑掉所有到期任务，返回各自的执行结果。

        记录的是**实际执行时刻**而不是计划时刻 —— 补跑时两者可能差好几小时，
        界面上写「上次结果（时间）」就该是真正发生的那一刻。
        计划时刻只用于判断「这一档今天跑过没有」。
        """
        moment = now or self._now()
        outcomes: list[dict[str, Any]] = []
        retried: set[str] = set()
        # 补跑先跑：它代表「今天早些时候的失败」，比正常时点更急。
        for spec in self.due_retries(moment):
            outcomes.append(self._execute(spec, at=moment, retry=spec.retry))
            retried.add(spec.key)
        for spec, _occurrence in self.due_tasks(moment):
            if spec.key in retried:
                continue
            outcomes.append(self._execute(spec, at=moment))
        return outcomes

    def run_now(self, key: str) -> dict[str, Any]:
        spec = self.get(key)
        # 手动「立即执行」不挂补跑计划：用户在场，失败他自己看得见，
        # 半小时后又自动跑一次只会让人以为任务失控。
        return self._execute(spec, at=self._now(), allow_retry=False, auto=False)

    def _execute(
        self,
        spec: TaskSpec,
        *,
        at: datetime,
        retry: dict[str, Any] | None = None,
        allow_retry: bool = True,
        auto: bool = True,
    ) -> dict[str, Any]:
        plan = dict(retry) if retry else None
        attempt = int((plan or {}).get("attempt") or 0)
        account_ids = (
            tuple(_string_list(plan.get("accountIds"))) if plan else spec.account_ids
        ) or spec.account_ids
        activity_keys = (
            tuple(_string_list(plan.get("keys"))) if plan else spec.activity_keys
        ) or spec.activity_keys
        try:
            raw = self._executor(spec.key, account_ids, activity_keys)
            result, meta = _split_outcome(raw)
        except Exception as exc:  # noqa: BLE001 - 单次失败只记结果，绝不退出线程
            logger.exception("计划任务执行异常：%s", spec.key)
            result = f"执行异常：{type(exc).__name__}：{exc}"
            meta = {}
        if attempt:
            result = f"补跑第 {attempt} 次：{result}"
        next_retry = (
            self._next_retry(spec, at=at, meta=meta, attempt=attempt)
            if allow_retry
            else None
        )
        stamped = self._mark(
            spec.key, at=at, result=result, meta=meta, retry=next_retry, auto=auto
        )
        logger.info("计划任务 %s 执行完成：%s", spec.key, result)
        if next_retry:
            logger.info(
                "计划任务 %s 将在 %s 补跑（第 %s 次）",
                spec.key,
                next_retry["at"],
                next_retry["attempt"],
            )
        return {
            "key": spec.key,
            "result": result,
            "meta": meta,
            "lastRunAt": stamped,
            "retryAt": next_retry["at"] if next_retry else None,
        }

    def _next_retry(
        self,
        spec: TaskSpec,
        *,
        at: datetime,
        meta: dict[str, Any],
        attempt: int,
    ) -> dict[str, Any] | None:
        """这一轮失败值不值得当天补跑。

        只认 ``retryable``（网络 / 5xx / 限流）：业务拒绝补了也还是拒绝，
        401 补了还是 401。补跑不跨天 —— 第二天的正常时点会覆盖它。
        """
        if not spec.enabled or not isinstance(meta, dict):
            return None
        if int(meta.get("failed") or 0) <= 0:
            return None
        if int(meta.get("retryable") or 0) <= 0:
            return None
        if attempt >= RETRY_MAX_PER_DAY:
            return None
        due = at + timedelta(seconds=RETRY_DELAY_SECONDS)
        if due.date() != at.date():
            return None
        return {
            "at": due.isoformat(timespec="seconds"),
            "attempt": attempt + 1,
            "day": at.date().isoformat(),
            "accountIds": list(spec.account_ids),
            "keys": list(spec.activity_keys),
        }

    def _mark(
        self,
        key: str,
        *,
        at: datetime,
        result: str,
        meta: dict[str, Any] | None = None,
        retry: dict[str, Any] | None = None,
        auto: bool = True,
    ) -> str | None:
        stamp = at.isoformat(timespec="seconds")
        entry: dict[str, Any] = {"at": stamp, "result": result}
        if meta:
            entry["meta"] = dict(meta)
        # 只有按计划到点跑（含当日补跑）才算「自动」；手动「立即执行」由用户触发，
        # 不该触发「它已经开始自动跑了」的提示。
        if auto:
            entry["auto"] = True
        with self._lock:
            current = self._tasks.get(key)
            if current is None:
                return None
            history = (*current.history, entry)[-HISTORY_KEEP:]
            self._tasks[key] = replace(
                current,
                last_run_at=stamp,
                last_result=result,
                history=history,
                retry=retry,
            )
            self._write()
        return stamp

    # ---------- 生命周期 ----------

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, name="chaierww-scheduler", daemon=True
        )
        self._thread.start()
        logger.info("计划任务调度器已启动（tick %ss）", self._tick)

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)
        self._thread = None

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.run_due()
            except Exception:  # noqa: BLE001 - tick 级异常也不能让线程死掉
                logger.exception("计划任务调度 tick 异常")
            if self._tick_hook is not None:
                try:
                    self._tick_hook()
                except Exception:  # noqa: BLE001 - 心跳钩子失败同样不能拖垮线程
                    logger.exception("计划任务心跳钩子异常")
            self._stop.wait(self._tick)


# ---------- 输入清洗 ----------


def _string_list(value: Any) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return []
    return [str(item).strip() for item in value if str(item).strip()]


def _split_outcome(raw: Any) -> tuple[str, dict[str, Any]]:
    """拆执行体返回值：可以只回一行文本，也可以回 ``(文本, 结构化结论)``。

    结构化结论只认字典；回别的东西就当作没有，免得脏数据写进 `schedules.json`。
    """
    if isinstance(raw, tuple) and len(raw) == 2:
        text, meta = raw
        line = text if isinstance(text, str) else str(text)
        return line, dict(meta) if isinstance(meta, dict) else {}
    return (raw if isinstance(raw, str) else str(raw)), {}


def _read_history(value: Any) -> tuple[dict[str, Any], ...]:
    """读盘时清洗执行日志：坏项直接丢，只认 `at` 非空且 `result` 是字符串的条目。"""
    if not isinstance(value, list):
        return ()
    entries: list[dict[str, Any]] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        at = item.get("at")
        if not isinstance(at, str) or not at:
            continue
        result = item.get("result")
        entry: dict[str, Any] = {
            "at": at,
            "result": result if isinstance(result, str) else "",
        }
        meta = item.get("meta")
        if isinstance(meta, dict) and meta:
            entry["meta"] = dict(meta)
        if item.get("auto") is True:
            entry["auto"] = True
        entries.append(entry)
    return tuple(entries[-HISTORY_KEEP:])


def _read_retry(value: Any) -> dict[str, Any] | None:
    """读盘时清洗补跑计划：时间/日期/次数缺一不可，坏数据直接丢掉。"""
    if not isinstance(value, dict):
        return None
    at = value.get("at")
    day = value.get("day")
    attempt = value.get("attempt")
    if not isinstance(at, str) or _parse_iso(at) is None:
        return None
    if not isinstance(day, str) or not day:
        return None
    if isinstance(attempt, bool) or not isinstance(attempt, int):
        return None
    if not 1 <= attempt <= RETRY_MAX_PER_DAY:
        return None
    return {
        "at": at,
        "attempt": attempt,
        "day": day,
        "accountIds": _string_list(value.get("accountIds")),
        "keys": _string_list(value.get("keys")),
    }


def _validate_times(times: Iterable[str]) -> tuple[str, ...]:
    cleaned = [str(item).strip() for item in times if str(item).strip()]
    if not cleaned:
        raise SchedulerError("至少要保留一个执行时点")
    for text in cleaned:
        _parse_hhmm(text)
    # 去重 + 排序，避免同一时点写两遍。
    return tuple(sorted(dict.fromkeys(cleaned)))


def _safe_times(times: Iterable[str]) -> tuple[str, ...]:
    kept: list[str] = []
    for text in times:
        try:
            _parse_hhmm(text)
        except SchedulerError:
            continue
        kept.append(text)
    return tuple(sorted(dict.fromkeys(kept)))


def _sanitize_jitter(value: Any, fallback: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return fallback
    return value if value in JITTER_CHOICES else fallback


def _validate_jitter(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value not in JITTER_CHOICES:
        raise SchedulerError(f"抖动只能是 {'/'.join(str(item) for item in JITTER_CHOICES)} 分钟")
    return value
