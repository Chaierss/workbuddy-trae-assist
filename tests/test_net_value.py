from __future__ import annotations

from datetime import date, timedelta

from chaierww.domain.net_value import (
    MIN_BASELINE_DAYS,
    SPIKE_RATIO,
    build_net_value,
)
from chaierww.domain.usage import AccountUsage, DailyPoint

TODAY = date(2026, 12, 28)


def _wb(
    account_id: str = "a-1",
    *,
    daily: dict[str, float] | None = None,
    error: str | None = None,
) -> AccountUsage:
    points = tuple(
        DailyPoint(date=day, requests=1, credit=credit, models=())
        for day, credit in sorted((daily or {}).items())
    )
    return AccountUsage(
        account_id=account_id,
        display_name=f"号{account_id}",
        platform="workbuddy",
        scope="workbuddy-cn",
        detectable=True,
        daily=points,
        credit_consumed=sum(daily.values()) if daily else 0.0,
        error=error,
    )


def _trae(account_id: str = "t-1") -> AccountUsage:
    return AccountUsage(
        account_id=account_id,
        display_name=f"号{account_id}",
        platform="trae",
        scope="trae-cn",
        detectable=True,
        credits_consumed=88.0,
        credits_total=1000.0,
    )


def _day(offset: int) -> str:
    return (TODAY - timedelta(days=offset)).isoformat()


def test_net_is_reward_minus_spend_within_window() -> None:
    account = _wb(daily={_day(0): 30.0, _day(3): 20.0, _day(20): 500.0})
    report = build_net_value(
        [account], {account.account_id: 100.0}, today=TODAY, days=7
    )
    row = report["rows"][0]
    # 20 天前那一笔在 7 天窗口外，不该算进消耗。
    assert row["spent"] == 50.0
    assert row["net"] == 50.0
    assert report["totals"]["net"] == 50.0


def test_daily_spike_uses_previous_seven_days_baseline() -> None:
    daily = {_day(1): 10.0, _day(2): 10.0, _day(3): 10.0, _day(0): 40.0}
    rows = build_net_value([_wb(daily=daily)], {}, today=TODAY)["rows"]
    row = rows[0]
    assert row["baseline"] == 10.0
    assert row["baselineDays"] == 3
    assert row["spike"] is True
    # 40 > 10 * 3 才叫异常；39 就不该报。
    daily[_day(0)] = 30.0
    calm = build_net_value([_wb(daily=daily)], {}, today=TODAY)["rows"][0]
    assert calm["spike"] is False
    assert SPIKE_RATIO == 3.0


def test_insufficient_samples_do_not_claim_anything() -> None:
    daily = {_day(1): 10.0, _day(2): 10.0, _day(0): 90.0}
    row = build_net_value([_wb(daily=daily)], {}, today=TODAY)["rows"][0]
    assert len(daily) - 1 < MIN_BASELINE_DAYS
    # 样本不足时 baseline / spike 都是 null：既不是「0」，也不是「没异常」。
    assert row["baseline"] is None
    assert row["spike"] is None
    assert row["note"] == "样本不足"


def test_trae_has_no_window_spend_so_net_stays_null() -> None:
    report = build_net_value([_trae()], {"t-1": 12.0}, today=TODAY)
    row = report["rows"][0]
    assert row["earned"] == 12.0
    assert row["spent"] is None
    assert row["net"] is None
    assert "无法按窗口对齐" in row["note"]
    # 算不出来的号不进合计，也不冒充 0。
    assert report["totals"]["net"] == 0.0
    assert report["totals"]["counted"] == 0
    assert report["totals"]["skipped"] == 1


def test_unreadable_account_keeps_reason_instead_of_zero() -> None:
    row = build_net_value(
        [_wb(error="令牌已失效，请重新扫码登录")], {}, today=TODAY
    )["rows"][0]
    assert row["spent"] is None
    assert row["net"] is None
    assert row["note"] == "令牌已失效，请重新扫码登录"


def test_rows_sorted_by_net_and_spikes_listed() -> None:
    good = _wb("a-good", daily={_day(0): 10.0})
    bad = _wb("a-bad", daily={_day(1): 1.0, _day(2): 1.0, _day(3): 1.0, _day(0): 50.0})
    report = build_net_value(
        [good, bad, _trae()],
        {"a-good": 100.0, "a-bad": 10.0, "t-1": 5.0},
        today=TODAY,
    )
    assert [row["accountId"] for row in report["rows"]] == ["a-good", "a-bad", "t-1"]
    assert [row["accountId"] for row in report["spikes"]] == ["a-bad"]
