"""远程同步的后台线程：推发件箱、发心跳、兜底拉取。

为什么是「一条线程 + 定时轮询」而不是事件驱动：同步的触发点分散在导入、扫码、
客户端对账、分组修改等十几处，逐个接通知迟早漏一个；发件箱本来就是队列，
定时器只需要问一句「有没有该发的」，漏接事件也能在下一轮补上。

两台机器跑的是同一段逻辑（对称）：名册是双向的，谁改了号池谁就该让对方看见。
"""

from __future__ import annotations

import logging
import threading
from datetime import UTC, datetime, timedelta
from typing import Any

from chaierww.domain.remote.service import RemoteSyncService

logger = logging.getLogger("chaierww")

#: 轮询间隔：15 秒足够让「Windows 加了个号 → Linux 号池里出现只读卡」体感即时。
TICK_SECONDS = 15.0
#: 心跳间隔：名册之外的兜底，确认对端还活着。
HEARTBEAT_INTERVAL = timedelta(minutes=10)
#: 兜底拉取间隔：推送失败或对端重启过，靠它把错过的名册补回来。
PULL_INTERVAL = timedelta(minutes=10)
#: 队列与流水的清理间隔：已发出的条目留三天，流水只留最近 200 条。
PRUNE_INTERVAL = timedelta(hours=1)


class RemoteSyncWorker:
    """同步线程。未配对时每轮只读一次通道就返回，开销可以忽略。"""

    def __init__(
        self,
        service: RemoteSyncService,
        *,
        tick: float = TICK_SECONDS,
        heartbeat: timedelta = HEARTBEAT_INTERVAL,
        pull_interval: timedelta = PULL_INTERVAL,
    ) -> None:
        self._service = service
        self._tick = max(1.0, float(tick))
        self._heartbeat = heartbeat
        self._pull_interval = pull_interval
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_heartbeat: datetime | None = None
        self._last_pull: datetime | None = None
        self._last_prune: datetime | None = None

    # ------------------------------------------------------------- 生命周期

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, name="chaierww-remote-sync", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=3.0)
        self._thread = None

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.run_once()
            except Exception:  # noqa: BLE001 - 一轮失败不该让线程退出
                logger.exception("远程同步后台任务失败")
            if self._stop.wait(self._tick):
                return

    # ------------------------------------------------------------- 一轮

    def run_once(self, *, now: datetime | None = None) -> dict[str, Any]:
        """跑一轮：有该推的就推（含心跳），到点的拉一次。"""
        moment = now or datetime.now(UTC)
        self._maybe_prune(moment)
        peer = self._service.peer()
        if peer is None:
            return {"role": "", "detail": "未配对"}
        role = str(peer.get("role") or "")
        if self._due(self._last_heartbeat, self._heartbeat, moment):
            self._service.enqueue_heartbeat(peer)
            self._last_heartbeat = moment
        outcome = self._service.push_pending()
        if self._due(self._last_pull, self._pull_interval, moment):
            self._last_pull = moment
            outcome = {**outcome, "pull": self._service.pull()}
        return {"role": role, **outcome}

    @staticmethod
    def _due(last: datetime | None, interval: timedelta, now: datetime) -> bool:
        return last is None or (now - last) >= interval

    def _maybe_prune(self, moment: datetime) -> None:
        """每小时清一次过期队列与超量流水；清理失败不影响同步。"""
        if not self._due(self._last_prune, PRUNE_INTERVAL, moment):
            return
        self._last_prune = moment
        try:
            self._service.prune()
        except Exception:  # noqa: BLE001 - 清理只是维护动作
            logger.warning("远程同步清理失败", exc_info=True)
