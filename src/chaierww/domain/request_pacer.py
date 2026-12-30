"""上行请求节流：同一个出口对同一批账号的请求要「慢一点、散一点」。

## 为什么需要

真机取证（2026-12-30）：六个号在同一分钟内被上游边缘节点（openresty）统一返回
401，而一个多小时后同一份令牌打同一批接口又全是 200 —— 说明触发点不是某个号坏了，
而是**短时间内成批请求**触发了上游风控。旧代码里活动检测（2 线程）、凭据巡检
（3 线程）、401 复检各打各的，一次页面刷新就能瞬间发出十几二十个请求。

## 两道闸

1. **全局最小间隔**：所有上行请求之间至少隔 ``GLOBAL_GAP_SECONDS``（跨账号，含抖动）。
2. **单号最小间隔**：同一个账号两次请求之间至少隔 ``ACCOUNT_GAP_SECONDS``。

按账号 key 排队（一般传 uid），失败也只影响排队顺序，不会阻塞进程：
调用方拿不到锁的时间也是短的（只在算时间戳时持锁，真正 sleep 在锁外）。
"""

from __future__ import annotations

import random
import threading
import time

#: 全局限速：所有上行请求之间的最小间隔（秒）+ 抖动上限。
GLOBAL_GAP_SECONDS = 0.45
GLOBAL_JITTER_SECONDS = 0.35
#: 单号限速：同一个账号两次请求之间的最小间隔（秒）+ 抖动上限。
ACCOUNT_GAP_SECONDS = 1.8
ACCOUNT_JITTER_SECONDS = 0.9

#: 测试里关掉节流，避免每个用例都在 sleep 上耗时间。
enabled = True

_lock = threading.Lock()
_next_global = 0.0
_next_per_key: dict[str, float] = {}


def pace(key: str = "") -> None:
    """按约定间隔「排队」一次上行请求；key 一般是账号 uid。"""
    if not enabled:
        return
    global _next_global
    now = time.monotonic()
    with _lock:
        slot = max(now, _next_global)
        _next_global = slot + GLOBAL_GAP_SECONDS + random.uniform(0, GLOBAL_JITTER_SECONDS)
        if key:
            slot = max(slot, _next_per_key.get(key, 0.0))
            _next_per_key[key] = slot + ACCOUNT_GAP_SECONDS + random.uniform(
                0, ACCOUNT_JITTER_SECONDS
            )
    wait = slot - now
    if wait > 0:
        time.sleep(wait)


def reset() -> None:
    """清空排队状态（测试用）。"""
    global _next_global
    with _lock:
        _next_global = 0.0
        _next_per_key.clear()
