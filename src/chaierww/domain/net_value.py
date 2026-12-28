"""净收益：活动收益 − 积分消耗，两部分都取自本机已有口径，不新增落库表。

## 口径（界面与 docs 必须同源，改这里就同步改 docs/USAGE-NET-VALUE.md）

- **收益**：`activity_runs.reward` 的合计，只算本工具代做并记录下来的奖励。
  手动领取、上游直接发放不计入 —— 这一点和 `/api/activities/rewards` 完全一致。
- **消耗**：上游计费积分。WorkBuddy 有按天的 `daily` 点，可以按窗口求和；
  Trae 只有 `credits_consumed`（累计），**没有按天数据**，所以 Trae 的净收益
  一律算不出来，标「无法对齐」而不是拿累计值冒充窗口值。
- **净收益 = 收益 − 消耗**：两端都是同一账号的同一套积分账本，不跨平台相加。
- **异常消耗**：当日消耗 > 前 7 天（不含今天）**有记录日子**的均值 × 3。
  有记录日子不足 3 天时样本不足，不判异常 —— 两天的数据得不出「异常」。
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from chaierww.domain.usage import AccountUsage

WINDOW_DAYS = 7
MAX_WINDOW_DAYS = 30
#: 当日消耗超过前 7 日均值的这个倍数就标异常。
SPIKE_RATIO = 3.0
#: 基准样本下限：少于这么多个「有记录的日子」就不下结论。
MIN_BASELINE_DAYS = 3
#: 基准窗口长度（不含今天）。
BASELINE_DAYS = 7


def _round(value: float) -> float:
    return round(value, 2)


def _workbuddy_row(
    account: AccountUsage, earned: float, today: date, since: str
) -> dict[str, Any]:
    daily = {point.date: point.credit for point in account.daily}
    spent = _round(sum(value for day, value in daily.items() if day >= since))
    spent_today = _round(daily.get(today.isoformat(), 0.0))

    baseline_start = (today - timedelta(days=BASELINE_DAYS)).isoformat()
    today_iso = today.isoformat()
    history = [
        value for day, value in daily.items() if baseline_start <= day < today_iso
    ]
    baseline: float | None = None
    spike: bool | None = None
    note = ""
    if len(history) >= MIN_BASELINE_DAYS:
        baseline = _round(sum(history) / len(history))
        spike = spent_today > SPIKE_RATIO * baseline if baseline > 0 else spent_today > 0
    else:
        # 样本不足时 baseline / spike 都留空：界面据此显示「样本不足」，
        # 不是「没异常」，也不是 0。
        note = "样本不足"

    return {
        "accountId": account.account_id,
        "displayName": account.display_name,
        "platform": account.platform,
        "scope": account.scope,
        "earned": earned,
        "spent": spent,
        "net": _round(earned - spent),
        "spentToday": spent_today,
        "baseline": baseline,
        "baselineDays": len(history),
        "spike": spike,
        "note": note,
    }


def _unavailable_row(account: AccountUsage, earned: float, note: str) -> dict[str, Any]:
    """算不出净收益的行：字段留 null，绝不填 0。"""
    return {
        "accountId": account.account_id,
        "displayName": account.display_name,
        "platform": account.platform,
        "scope": account.scope,
        "earned": earned,
        "spent": None,
        "net": None,
        "spentToday": None,
        "baseline": None,
        "baselineDays": 0,
        "spike": None,
        "note": note,
    }


def build_net_value(
    accounts: list[AccountUsage],
    rewards: dict[str, float],
    *,
    today: date,
    days: int = WINDOW_DAYS,
) -> dict[str, Any]:
    """按账号算「收益 − 消耗」，并给出当日消耗异常的判定与依据。

    ``rewards`` 是同一窗口内按账号聚合的活动奖励（来自 ``activity_rewards``）。
    """
    span = max(1, min(int(days), MAX_WINDOW_DAYS))
    since = (today - timedelta(days=span - 1)).isoformat()

    rows: list[dict[str, Any]] = []
    for account in accounts:
        earned = _round(float(rewards.get(account.account_id, 0.0) or 0.0))
        if not account.detectable:
            rows.append(_unavailable_row(account, earned, account.error or "查不到用量"))
        elif account.platform != "workbuddy":
            # Trae 只有累计消耗：拿累计值减窗口收益是两套口径，宁可不算。
            rows.append(_unavailable_row(account, earned, "只有累计消耗，无法按窗口对齐"))
        elif account.error:
            rows.append(_unavailable_row(account, earned, account.error))
        else:
            rows.append(_workbuddy_row(account, earned, today, since))

    # 算得出来的按净收益降序；算不出来的沉到最后，但仍展示收益与原因。
    rows.sort(
        key=lambda row: (
            row["net"] is None,
            -(row["net"] if row["net"] is not None else 0.0),
            -row["earned"],
            str(row["displayName"]),
        )
    )

    computable = [row for row in rows if row["net"] is not None]
    return {
        "since": since,
        "until": today.isoformat(),
        "days": span,
        "ratio": SPIKE_RATIO,
        "minBaselineDays": MIN_BASELINE_DAYS,
        "rows": rows,
        "totals": {
            "earned": _round(sum(row["earned"] for row in rows)),
            "spent": _round(sum(row["spent"] or 0.0 for row in computable)),
            "net": _round(sum(row["net"] or 0.0 for row in computable)),
            "counted": len(computable),
            "skipped": len(rows) - len(computable),
        },
        "spikes": [row for row in computable if row["spike"]],
    }
