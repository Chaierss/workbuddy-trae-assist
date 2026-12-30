"""上行节流的规则：全局间隔 + 单号间隔，且不阻塞（只按时间片排队）。"""

from __future__ import annotations

from chaierww.domain import request_pacer as mod


def _collect_sleeps(monkeypatch) -> list[float]:
    sleeps: list[float] = []
    monkeypatch.setattr(mod.time, "sleep", lambda seconds: sleeps.append(seconds))
    monkeypatch.setattr(mod, "enabled", True)
    mod.reset()
    return sleeps


def test_first_request_does_not_wait(monkeypatch):
    sleeps = _collect_sleeps(monkeypatch)
    mod.pace("uid-a")
    assert sleeps == []


def test_different_accounts_still_queue_globally(monkeypatch):
    """跨号也要排：成批请求正是上游风控的触发点。"""
    sleeps = _collect_sleeps(monkeypatch)
    mod.pace("uid-a")
    mod.pace("uid-b")
    assert len(sleeps) == 1
    assert sleeps[0] > 0


def test_same_account_waits_longer_than_global_gap(monkeypatch):
    sleeps = _collect_sleeps(monkeypatch)
    mod.pace("uid-a")
    mod.pace("uid-b")
    mod.pace("uid-a")
    assert sleeps[-1] >= mod.ACCOUNT_GAP_SECONDS


def test_disabled_pacer_never_sleeps(monkeypatch):
    sleeps = _collect_sleeps(monkeypatch)
    monkeypatch.setattr(mod, "enabled", False)
    for _ in range(5):
        mod.pace("uid-a")
    assert sleeps == []
