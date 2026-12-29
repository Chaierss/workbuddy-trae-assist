from __future__ import annotations

from datetime import UTC, datetime, timedelta

from chaierww.domain.pool_insight import (
    BAND_BACKUP,
    BAND_COOLING,
    BAND_PRIMARY,
    BAND_WATCH,
    STRATEGY_DRAIN_FIRST,
    STRATEGY_KEEP_LARGE,
    AccountFacts,
    PoolInsightService,
    burn_for,
    expiry_calendar,
    score_account,
    sort_key,
    supply_plan,
)

NOW = datetime(2026, 12, 29, 8, 0, tzinfo=UTC)


def _iso(moment: datetime) -> str:
    return moment.isoformat()


# ---------- 可调度分 ----------


def test_score_primary_for_healthy_account():
    scored = score_account(AccountFacts(state="usable"), now=NOW)
    assert scored["score"] == 100
    assert scored["band"] == BAND_PRIMARY
    assert scored["reasons"] == []


def test_score_zero_and_cooling_when_unavailable():
    scored = score_account(AccountFacts(state="unavailable"), now=NOW)
    assert scored["score"] == 0
    assert scored["band"] == BAND_COOLING
    assert [item["code"] for item in scored["reasons"]] == ["unavailable"]


def test_score_drops_for_expiring_and_low_credits():
    facts = AccountFacts(
        state="usable",
        expires_at=_iso(NOW + timedelta(hours=12)),
        credits=10,
    )
    scored = score_account(facts, now=NOW)
    codes = [item["code"] for item in scored["reasons"]]
    assert "expiring24h" in codes
    assert "lowCredits" in codes
    assert scored["score"] < 75
    assert scored["band"] in (BAND_BACKUP, BAND_WATCH)


def test_score_marks_isolated_as_cooling():
    scored = score_account(AccountFacts(state="usable", isolated=True), now=NOW)
    assert scored["band"] == BAND_COOLING
    assert scored["score"] == 0


def test_expired_credential_is_hard_stop():
    scored = score_account(
        AccountFacts(state="usable", expires_at=_iso(NOW - timedelta(minutes=1))),
        now=NOW,
    )
    assert scored["band"] == BAND_COOLING
    assert [item["code"] for item in scored["reasons"]] == ["expired"]


# ---------- 额度耗尽预测 ----------


def test_burn_for_uses_net_drop_and_current_balance():
    snapshots = [
        {"at": _iso(NOW - timedelta(days=7)), "credits": 700},
        {"at": _iso(NOW - timedelta(days=1)), "credits": 100},
    ]
    forecast = burn_for(snapshots, now=NOW, current=100)
    # 6 天掉了 600 → 每天 100，还剩 100 → 1 天。
    assert forecast["burnPerDay"] == 100.0
    assert forecast["daysLeft"] == 1.0
    assert forecast["exhaustDate"] == "2026-12-30"


def test_burn_for_returns_none_without_enough_points():
    single = [{"at": _iso(NOW - timedelta(days=1)), "credits": 100}]
    payload = burn_for(single, now=NOW)
    assert payload["burnPerDay"] is None
    assert payload["daysLeft"] is None
    assert payload["exhaustDate"] is None


def test_burn_for_returns_none_when_balance_grows():
    snapshots = [
        {"at": _iso(NOW - timedelta(days=5)), "credits": 100},
        {"at": _iso(NOW - timedelta(days=1)), "credits": 300},
    ]
    forecast = burn_for(snapshots, now=NOW)
    assert forecast["burnPerDay"] is None
    assert forecast["daysLeft"] is None


# ---------- 补号计划 ----------


def test_supply_plan_projects_first_shortage_day():
    rows = [
        {"accountId": "a", "state": "usable"},
        {"accountId": "b", "state": "usable"},
        {"accountId": "c", "state": "usable", "expiresAt": _iso(NOW + timedelta(days=2))},
        {"accountId": "d", "state": "excluded"},
    ]
    plan = supply_plan(rows, min_healthy=3, now=NOW, horizon_days=7)
    assert plan["healthyNow"] == 3
    assert plan["needed"] == 1
    assert plan["daysUntil"] == 2
    assert plan["neededAt"] == "2026-12-31"
    assert plan["drivers"][0]["reason"] == "expiry"


def test_supply_plan_no_shortage_within_horizon():
    rows = [{"accountId": "a", "state": "usable"}]
    plan = supply_plan(rows, min_healthy=1, now=NOW, horizon_days=7)
    assert plan["needed"] is None
    assert plan["daysUntil"] is None
    assert len(plan["projected"]) == 7


def test_supply_plan_counts_credit_exhaustion_as_loss():
    rows = [
        {"accountId": "a", "state": "usable"},
        {"accountId": "b", "state": "usable", "daysLeft": 1.2},
    ]
    plan = supply_plan(rows, min_healthy=2, now=NOW, horizon_days=5)
    assert plan["needed"] == 1
    assert plan["daysUntil"] == 2
    assert plan["drivers"][0]["reason"] == "credits"


# ---------- 到期日历 ----------


def test_expiry_calendar_splits_window_and_expired():
    rows = [
        {"accountId": "a", "expiresAt": _iso(NOW + timedelta(days=1)), "platform": "trae"},
        {"accountId": "b", "expiresAt": _iso(NOW + timedelta(days=9)), "platform": "workbuddy"},
        {"accountId": "c", "expiresAt": _iso(NOW - timedelta(days=1)), "platform": "trae"},
        {"accountId": "d", "expiresAt": None},
    ]
    calendar = expiry_calendar(rows, now=NOW, days=30)
    assert calendar["week"] == 1
    assert calendar["month"] == 2
    assert [item["accountId"] for item in calendar["expired"]] == ["c"]
    assert len(calendar["buckets"]) == 30
    bucket = next(item for item in calendar["buckets"] if item["date"] == "2026-12-30")
    assert bucket["count"] == 1
    assert bucket["platforms"] == {"trae": 1}


# ---------- 策略排序 ----------


def test_sort_key_strategies_differ():
    soon = {"displayName": "a", "score": 90, "daysLeft": 1.0, "credits": 20.0}
    big = {"displayName": "b", "score": 80, "daysLeft": 30.0, "credits": 900.0}
    assert sorted([big, soon], key=lambda row: sort_key("balanced", row))[0] is soon
    assert sorted([big, soon], key=lambda row: sort_key(STRATEGY_DRAIN_FIRST, row))[0] is soon
    assert sorted([big, soon], key=lambda row: sort_key(STRATEGY_KEEP_LARGE, row))[0] is soon


# ---------- 服务聚合 ----------


class _Account:
    def __init__(self, account_id: str, name: str, group: str = "") -> None:
        self.id = account_id
        self.display_name = name
        self.note = ""
        self.external_id = f"uid-{account_id}"
        self.group_name = group
        self.scope = "workbuddy-cn"
        self.credential_state = type("State", (), {"value": "usable"})()


class _Repo:
    def __init__(self, accounts, logins=None, expiries=None, failures=None) -> None:
        self.accounts = accounts
        self._logins = logins or {}
        self._expiries = expiries or {}
        self._failures = failures or {}

    def list_all(self, scopes):
        return list(self.accounts)

    def login_probes(self, ids):
        return self._logins

    def credential_expiries(self, ids):
        return self._expiries

    def probe_failures(self, ids):
        return self._failures


class _Relay:
    def __init__(self, states) -> None:
        self.states = states

    def state_map(self, accounts):
        return dict(self.states)


class _Gateway:
    def __init__(self, snapshots=None) -> None:
        self._snapshots = snapshots or {}

    def credit_snapshots_many(self, ids):
        return {key: list(self._snapshots.get(key, [])) for key in ids}


class _Credits:
    def __init__(self, values=None) -> None:
        self._values = values or {}

    def cached(self, account_id):
        return self._values.get(account_id)


class _Info:
    def __init__(self, credits, total=None) -> None:
        self.credits = credits
        self.total = total


class _Prefs:
    def __init__(self, healthy=2) -> None:
        self.min_healthy_accounts = healthy

    def load(self):
        return self


def test_insight_merges_relay_states_and_forecast():
    accounts = [_Account("a", "甲"), _Account("b", "乙"), _Account("c", "丙")]
    repo = _Repo(
        accounts,
        logins={"a": {"state": "valid"}, "b": {"state": "valid"}, "c": {"state": "invalid"}},
        expiries={"a": _iso(NOW + timedelta(days=30))},
    )
    relay = _Relay({"a": "usable", "b": "cooling", "c": "unavailable"})
    snapshots = {
        "a": [
            {"at": _iso(NOW - timedelta(days=5)), "credits": 500},
            {"at": _iso(NOW - timedelta(days=1)), "credits": 100},
        ]
    }
    credits = _Credits({"a": _Info(100, 1000)})
    service = PoolInsightService(
        repo,
        _Gateway(snapshots),
        relay=relay,
        preferences=_Prefs(healthy=2),
        credits=credits,
    )
    payload = service.insight("balanced", horizon_days=7)

    by_id = {row["accountId"]: row for row in payload["accounts"]}
    assert by_id["a"]["band"] == BAND_PRIMARY
    assert by_id["a"]["burnPerDay"] == 100.0
    assert by_id["a"]["daysLeft"] == 1.0
    assert by_id["b"]["band"] == BAND_COOLING
    assert by_id["c"]["band"] == BAND_COOLING
    assert payload["bands"][BAND_COOLING] == 2
    assert len(payload["supply"]["projected"]) == 7
    assert payload["calendar"]["days"] == 7
    # 策略排序要保持「a 在前」：甲分最高。
    assert payload["accounts"][0]["accountId"] == "a"
