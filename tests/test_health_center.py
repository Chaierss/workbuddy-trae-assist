from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from chaierww.domain.accounts.repository import AccountRepository
from chaierww.domain.activities import RESULT_FAILED, RESULT_OK, RESULT_SKIPPED
from chaierww.domain.health_center import HealthCenterError, HealthCenterService
from chaierww.infra.db import SCHEMA_VERSION, open_database
from chaierww.infra.secrets import InMemoryBox


class FakeCompat:
    def __init__(self, items: list[dict[str, object]] | None = None) -> None:
        self.items = list(items or [])
        self.confirmed: list[str] = []

    def unconfirmed(self) -> list[dict[str, object]]:
        return list(self.items)

    def confirm(self, scope: str) -> dict[str, object]:
        self.confirmed.append(scope)
        self.items = [item for item in self.items if item.get("scope") != scope]
        return {"scope": scope}

    def probe(self, manual: bool = False) -> dict[str, object]:
        return {"changed": []}


class FakePoolHealth:
    def __init__(self, alerts: list[dict[str, object]] | None = None) -> None:
        self.alerts = list(alerts or [])

    def health(self) -> dict[str, object]:
        return {
            "healthyAccounts": 1,
            "creditsDays": 2.0,
            "thresholds": {"minHealthyAccounts": 2, "minCreditsDays": 3},
            "alerts": list(self.alerts),
        }


class FakeLoginProbes:
    def __init__(self, state: str = "valid") -> None:
        self.state = state
        self.calls: list[list[str] | None] = []

    def probe(self, account_ids: list[str] | None = None) -> dict[str, object]:
        self.calls.append(account_ids)
        return {"items": [{"accountId": (account_ids or [""])[0], "state": self.state}]}


class FakeLifecycle:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def sweep(self, accounts: list[object], mode: str = "due") -> list[object]:
        self.calls.append(mode)
        return [SimpleNamespace(status="ok")]

    def describe(self, results: list[object], mode: str) -> str:
        return "续期完成"


class FakeActivities:
    def __init__(
        self, status: str = RESULT_OK, message: str = "签到成功", reason: str = ""
    ) -> None:
        self.pairs: list[tuple[str, str]] = []
        self.calls = 0
        self.status = status
        self.message = message
        self.reason = reason

    def rerun_failed(self, accounts: list[object], pairs: list[tuple[str, str]] | None = None):
        self.calls += 1
        self.pairs = list(pairs or [])
        results = [
            {
                "accountId": account_id,
                "key": key,
                "status": self.status,
                "message": self.message,
                "reason": self.reason,
            }
            for account_id, key in self.pairs
        ]
        return {
            "results": results,
            "summary": {
                "ok": sum(1 for item in results if item["status"] == RESULT_OK),
                "failed": sum(1 for item in results if item["status"] == RESULT_FAILED),
                "skipped": sum(1 for item in results if item["status"] == RESULT_SKIPPED),
            },
        }


class FakeScheduler:
    def __init__(self, tasks: list[object] | None = None) -> None:
        self.tasks = list(tasks or [])
        self.ran: list[str] = []

    def list(self) -> list[object]:
        return list(self.tasks)

    def run_now(self, key: str) -> dict[str, object]:
        self.ran.append(key)
        return {"result": "已重试"}


def _compat_item(scope: str = "workbuddy-cn") -> dict[str, object]:
    return {
        "platform": "workbuddy",
        "scope": scope,
        "clientVersion": "6.0.0",
        "fingerprint": "abcdef0123456789",
        "firstSeenAt": "2026-11-16T00:00:00+00:00",
    }


class FakePreferences:
    """最小偏好替身：自动续期 / 自动补跑默认都开。"""

    def __init__(self, refresh: bool = True, rerun: bool = True) -> None:
        self.value = SimpleNamespace(
            health_auto_refresh=refresh, health_auto_rerun=rerun
        )

    def load(self):
        return self.value


def _service(
    tmp_path,
    *,
    compat=None,
    pool=None,
    login=None,
    lifecycle=None,
    activities=None,
    scheduler=None,
    preferences=None,
    now=None,
    clock=None,
) -> tuple[HealthCenterService, AccountRepository, sqlite3.Connection]:
    conn = open_database(tmp_path / "health.db")
    repo = AccountRepository(conn, InMemoryBox())
    service = HealthCenterService(
        conn,
        repo,
        compat=compat or FakeCompat(),
        pool_health=pool or FakePoolHealth(),
        login_probes=login or FakeLoginProbes(),
        lifecycle=lifecycle or FakeLifecycle(),
        activities=activities or FakeActivities(),
        scheduler=scheduler or FakeScheduler(),
        preferences=preferences or FakePreferences(),
        now=now or (lambda: datetime(2026, 11, 16, 9, 0, tzinfo=UTC)),
        clock=clock or (lambda: 0.0),
    )
    return service, repo, conn


def _account(repo: AccountRepository, name: str = "甲"):
    result = repo.upsert(
        scope="workbuddy-cn",
        external_id=f"u-{name}",
        display_name=name,
        credential={"access_token": "t"},
    )
    return repo.get(result.account.id)


def test_snapshot_dedupes_and_tracks_ack(tmp_path):
    compat = FakeCompat([_compat_item()])
    service, repo, conn = _service(tmp_path, compat=compat)
    try:
        account = _account(repo)
        repo.set_login_probe(account.id, "invalid", "令牌失效")

        first = service.snapshot()
        assert len(first["items"]) == 2
        assert {item["kind"] for item in first["items"]} == {
            "compat_changed",
            "login_invalid",
        }
        assert first["summary"]["open"] == 2

        # 再刷新一次：同一个异常只更新时间，不新增事件。
        second = service.snapshot()
        assert len(second["items"]) == 2

        login_event = next(item for item in second["items"] if item["kind"] == "login_invalid")
        service.ack(login_event["id"])
        summary = service.summary()
        assert summary["acked"] == 1
        assert summary["unhandled"] == 1
    finally:
        conn.close()


def test_signal_disappears_auto_resolves(tmp_path):
    compat = FakeCompat([_compat_item()])
    login = FakeLoginProbes("valid")
    service, repo, conn = _service(tmp_path, compat=compat, login=login)
    try:
        account = _account(repo)
        repo.set_login_probe(account.id, "invalid", "令牌失效")
        assert len(service.snapshot()["items"]) == 2

        repo.set_login_probe(account.id, "valid", "恢复")
        compat.items = []
        active = service.snapshot()
        assert active["items"] == []
        assert active["summary"]["open"] == 0

        resolved = service.snapshot(state="resolved")
        assert {item["kind"] for item in resolved["items"]} == {
            "compat_changed",
            "login_invalid",
        }
        assert all(item["resolvedAt"] for item in resolved["items"])
    finally:
        conn.close()


def test_snooze_reopens_after_window(tmp_path):
    moment = [datetime(2026, 11, 16, 9, 0, tzinfo=UTC)]
    service, repo, conn = _service(tmp_path, now=lambda: moment[0])
    try:
        account = _account(repo)
        repo.set_login_probe(account.id, "invalid", "令牌失效")
        event = service.snapshot()["items"][0]

        snoozed = service.snooze(event["id"], hours=1)
        assert snoozed["state"] == "snoozed"
        assert service.summary()["snoozed"] == 1

        moment[0] = moment[0] + timedelta(hours=2)
        reopened = service.snapshot()["items"][0]
        assert reopened["state"] == "open"
        assert reopened["snoozedUntil"] is None
    finally:
        conn.close()


def test_actions_are_whitelisted_and_dispatch(tmp_path):
    login = FakeLoginProbes("valid")
    scheduler = FakeScheduler()
    service, repo, conn = _service(tmp_path, login=login, scheduler=scheduler)
    try:
        account = _account(repo)
        repo.set_login_probe(account.id, "invalid", "令牌失效")
        event = service.snapshot()["items"][0]

        result = service.act(event["id"], "recheck_login")
        assert result["ok"] is True
        assert login.calls == [[account.id]]

        with pytest.raises(HealthCenterError):
            service.act(event["id"], "run_anything")

        with pytest.raises(HealthCenterError):
            service.act(event["id"], "open_accounts")
    finally:
        conn.close()


def test_schedule_failure_event_and_retry(tmp_path):
    task = SimpleNamespace(
        key="checkin",
        enabled=True,
        history=(
            {"at": "2026-11-16T09:10:00+08:00", "result": "失败 1", "meta": {"failed": 1}},
        ),
    )
    scheduler = FakeScheduler([task])
    service, _repo, conn = _service(tmp_path, scheduler=scheduler)
    try:
        event = service.snapshot()["items"][0]
        assert event["kind"] == "schedule_failed"
        service.act(event["id"], "run_schedule")
        assert scheduler.ran == ["checkin"]
    finally:
        conn.close()


def test_compat_event_carries_field_level_diff(tmp_path):
    """兼容事件要写清「哪个字段变了」，用户才能判断要不要确认适配。"""
    item = _compat_item()
    item["diff"] = {"added": ["auth.device"], "removed": ["auth.uid"]}
    service, repo, conn = _service(tmp_path, compat=FakeCompat([item]))
    try:
        event = service.snapshot()["items"][0]
        assert event["kind"] == "compat_changed"
        assert "新增 auth.device" in event["detail"]
        assert "移除 auth.uid" in event["detail"]
        assert event["evidence"]["addedPaths"] == ["auth.device"]
        assert event["evidence"]["removedPaths"] == ["auth.uid"]

        # 一键确认：确认后事件随信号消失自动解决，不需要再点第二次。
        service.act(event["id"], "confirm_compat")
        assert service.snapshot()["summary"]["open"] == 0
    finally:
        conn.close()


def test_activity_failure_event_and_rerun(tmp_path):
    activities = FakeActivities()
    service, repo, conn = _service(tmp_path, activities=activities)
    try:
        account = _account(repo)
        repo.record_activity_runs(
            [
                {
                    "accountId": account.id,
                    "key": "workbuddy.sign_in",
                    "day": "2026-11-16",
                    "attempt": 1,
                    "status": RESULT_FAILED,
                    "message": "上游 502",
                    "at": "2026-11-16T09:00:00+00:00",
                }
            ]
        )
        event = service.snapshot()["items"][0]
        assert event["kind"] == "activity_failed"
        assert event["evidence"]["key"] == "workbuddy.sign_in"

        service.act(event["id"], "rerun_activity")
        assert activities.pairs == [(account.id, "workbuddy.sign_in")]
    finally:
        conn.close()


def test_credential_failure_goes_manual_instead_of_auto_rerun(tmp_path):
    """凭据类失败重跑不会好：事件标「需人工」，自动补跑不再打上游。

    回归点：旧实现只按事件种类判断，凭据失效也会被自动补跑，
    每 24 小时再失败一次，事件永远挂着「下次自动重试」。
    """
    activities = FakeActivities()
    service, repo, conn = _service(tmp_path, activities=activities)
    try:
        account = _account(repo)
        repo.record_activity_runs(
            [
                {
                    "accountId": account.id,
                    "key": "workbuddy.sign_in",
                    "day": "2026-11-16",
                    "attempt": 1,
                    "status": RESULT_FAILED,
                    "message": "凭据不可读，请重新登录",
                    "at": "2026-11-16T01:00:00+00:00",
                }
            ]
        )

        event = service.snapshot()["items"][0]
        assert event["evidence"]["reason"] == "credential"
        assert event["evidence"]["nextStep"]
        # 自动补跑还没试过，但已经确定「重跑无效」，所以直接标需人工。
        assert event["autoManual"] is True

        outcome = service.auto_dispose()
        assert outcome["rerunPairs"] == 0
        assert activities.pairs == []
    finally:
        conn.close()


def test_auto_rerun_stops_after_three_attempts(tmp_path):
    """同一个失败项自动补跑满 3 次仍不成功，就转人工，不再自动打上游。"""
    activities = FakeActivities(status=RESULT_FAILED, message="网络请求失败：连接被重置")
    service, repo, conn = _service(tmp_path, activities=activities)
    try:
        account = _account(repo)
        repo.record_activity_runs(
            [
                {
                    "accountId": account.id,
                    "key": "workbuddy.sign_in",
                    "day": "2026-11-16",
                    "attempt": 1,
                    "status": RESULT_FAILED,
                    "message": "网络请求失败：连接被重置",
                    "at": "2026-11-16T01:00:00+00:00",
                }
            ]
        )
        event = service.snapshot()["items"][0]
        assert event["autoAttempts"] == 0
        assert event["autoManual"] is False

        # 模拟已经自动补跑过 3 次（都失败）：到上限后不再自动重打上游。
        for _ in range(3):
            service._audit(event["id"], "auto:activity_rerun", ok=False, message="补跑失败")

        after = service.snapshot()["items"][0]
        assert after["autoAttempts"] == 3
        assert after["autoManual"] is True

        outcome = service.auto_dispose()
        assert outcome["rerunPairs"] == 0
        assert activities.pairs == []
    finally:
        conn.close()


def test_activity_failure_survives_later_skip(tmp_path):
    """同日失败后再跑一轮被跳过，不能把失败覆盖成「已恢复」。

    真实场景：签到因网络失败 → 同一任务下一轮因「今天已经试过」返回 skipped
    → 若按最新一条判定，事件立刻变 resolved，自动补跑永远不会触发。
    """
    service, repo, conn = _service(tmp_path)
    try:
        account = _account(repo)

        def run(attempt: int, status: str, message: str, at: str) -> dict[str, object]:
            return {
                "accountId": account.id,
                "key": "trae.sign_in",
                "day": "2026-11-16",
                "attempt": attempt,
                "status": status,
                "message": message,
                "at": at,
            }

        repo.record_activity_runs(
            [
                run(1, RESULT_FAILED, "网络请求失败：连接被重置", "2026-11-16T01:00:00+00:00"),
                run(2, RESULT_SKIPPED, "今日已尝试", "2026-11-16T08:00:00+00:00"),
            ]
        )

        items = service.snapshot()["items"]
        assert [item["kind"] for item in items] == ["activity_failed"]
        assert items[0]["evidence"]["message"] == "网络请求失败：连接被重置"

        # 只有真的成功才算恢复。
        repo.record_activity_runs(
            [run(3, RESULT_OK, "签到成功", "2026-11-16T09:00:00+00:00")]
        )
        assert service.snapshot()["summary"]["open"] == 0
    finally:
        conn.close()


def test_done_skip_settles_failed_event(tmp_path):
    """失败后上游回了「今天已经做完了」：活动已达成，事件要自己收口。

    真实场景：签到撞上 DNS 抖动记了失败，下一轮状态接口回「今日 +100」
    （reason=done）——活动其实已经完成，再挂一整天告警只会让人白查一遍。
    """
    service, repo, conn = _service(tmp_path)
    try:
        account = _account(repo)

        def run(attempt: int, status: str, message: str, at: str, reason: str = ""):
            return {
                "accountId": account.id,
                "key": "workbuddy.daily_checkin",
                "day": "2026-11-16",
                "attempt": attempt,
                "status": status,
                "message": message,
                "reason": reason,
                "at": at,
            }

        repo.record_activity_runs(
            [
                run(
                    1,
                    RESULT_FAILED,
                    "网络请求失败：域名解析失败，请检查本机网络或 DNS 设置",
                    "2026-11-16T01:00:00+00:00",
                ),
                run(
                    2,
                    RESULT_SKIPPED,
                    "今日 +100",
                    "2026-11-16T08:00:00+00:00",
                    reason="done",
                ),
            ]
        )

        assert service.snapshot()["summary"]["open"] == 0
    finally:
        conn.close()


def test_network_failure_settles_when_upstream_has_nothing_to_do(tmp_path):
    """网络抖动后上游回「没有可自动执行的任务」：失败要自己收口，不挂一整天。

    真实场景：成长任务撞上本机 DNS 故障记了失败，网络恢复后重跑回
    「没有可自动执行的成长任务」（reason=upstream）——本来就没有可做项，
    继续报失败只会让人以为漏做了活动。
    """
    service, repo, conn = _service(tmp_path)
    try:
        account = _account(repo)
        key = "workbuddy.growth_tasks"
        repo.record_activity_runs(
            [
                {
                    "accountId": account.id,
                    "key": key,
                    "day": "2026-11-16",
                    "attempt": 1,
                    "status": RESULT_FAILED,
                    "message": "成长任务：网络请求失败：[Errno 11004] getaddrinfo failed",
                    "at": "2026-11-16T01:00:00+00:00",
                },
                {
                    "accountId": account.id,
                    "key": key,
                    "day": "2026-11-16",
                    "attempt": 2,
                    "status": RESULT_SKIPPED,
                    "message": "没有可自动执行的成长任务",
                    "reason": "upstream",
                    "at": "2026-11-16T08:00:00+00:00",
                },
            ]
        )

        assert service.snapshot()["summary"]["open"] == 0
    finally:
        conn.close()


def test_business_failure_survives_upstream_skip(tmp_path):
    """业务类失败不享受「上游暂无」这条收口规则：跳过不能冒充修复。"""
    service, repo, conn = _service(tmp_path)
    try:
        account = _account(repo)
        repo.record_activity_runs(
            [
                {
                    "accountId": account.id,
                    "key": "workbuddy.streak.gift",
                    "day": "2026-11-16",
                    "attempt": 1,
                    "status": RESULT_FAILED,
                    "message": "前置条件未满足：还没有 Buddy",
                    "at": "2026-11-16T01:00:00+00:00",
                },
                {
                    "accountId": account.id,
                    "key": "workbuddy.streak.gift",
                    "day": "2026-11-16",
                    "attempt": 2,
                    "status": RESULT_SKIPPED,
                    "message": "没有可兑换的档位",
                    "reason": "upstream",
                    "at": "2026-11-16T08:00:00+00:00",
                },
            ]
        )

        assert service.snapshot()["summary"]["open"] == 1
    finally:
        conn.close()


def test_auto_rerun_upstream_skip_resolves_network_event(tmp_path):
    """自动处置：网络类失败补跑回「上游暂无」也算收口，不再记成「补跑未成功」。"""
    activities = FakeActivities(
        status=RESULT_SKIPPED,
        message="没有可自动执行的成长任务",
        reason="upstream",
    )
    service, repo, conn = _service(tmp_path, activities=activities)
    try:
        account = _account(repo)
        repo.record_activity_runs(
            [
                {
                    "accountId": account.id,
                    "key": "workbuddy.growth_tasks",
                    "day": "2026-11-16",
                    "attempt": 1,
                    "status": RESULT_FAILED,
                    "message": "成长任务：网络请求失败：[Errno 11004] getaddrinfo failed",
                    "at": "2026-11-16T01:00:00+00:00",
                }
            ]
        )
        service.snapshot()
        outcome = service.auto_dispose()
        assert outcome["rerunPairs"] == 1
        assert outcome["rerunSummary"]["resolved"] == 1

        row = conn.execute("SELECT id, state FROM health_events").fetchone()
        assert row["state"] == "resolved"
        messages = [item["message"] for item in service.actions(row["id"])]
        assert any("事件已解决" in text for text in messages)
        assert all("补跑未成功" not in text for text in messages)
    finally:
        conn.close()


def test_auto_rerun_unrelated_skip_keeps_event(tmp_path):
    """跳过原因是 other（例如「今天已尝试」）时不算收口：事件与 24 小时冷却都保留。"""
    activities = FakeActivities(
        status=RESULT_SKIPPED,
        message="今日已尝试",
        reason="other",
    )
    service, repo, conn = _service(tmp_path, activities=activities)
    try:
        account = _account(repo)
        repo.record_activity_runs(
            [
                {
                    "accountId": account.id,
                    "key": "workbuddy.growth_tasks",
                    "day": "2026-11-16",
                    "attempt": 1,
                    "status": RESULT_FAILED,
                    "message": "成长任务：网络请求失败：[Errno 11004] getaddrinfo failed",
                    "at": "2026-11-16T01:00:00+00:00",
                }
            ]
        )
        service.snapshot()
        outcome = service.auto_dispose()
        assert outcome["rerunSummary"]["resolved"] == 0
        assert service.snapshot()["summary"]["open"] == 1
    finally:
        conn.close()


def test_local_network_failures_merge_into_one_event(tmp_path):
    """本机网络 / DNS 故障不逐号刷屏：合并成一条，一次重跑带上全部组合。"""
    activities = FakeActivities()
    service, repo, conn = _service(tmp_path, activities=activities)
    try:
        first = _account(repo, "甲")
        second = _account(repo, "乙")
        message = "网络请求失败：域名解析失败，请检查本机网络或 DNS 设置"

        def run(account, key: str, at: str):
            return {
                "accountId": account.id,
                "key": key,
                "day": "2026-11-16",
                "attempt": 1,
                "status": RESULT_FAILED,
                "message": message,
                "at": at,
            }

        repo.record_activity_runs(
            [
                run(first, "workbuddy.daily_checkin", "2026-11-16T01:00:00+00:00"),
                run(first, "workbuddy.growth_tasks", "2026-11-16T01:00:00+00:00"),
                run(second, "workbuddy.daily_checkin", "2026-11-16T01:00:00+00:00"),
            ]
        )

        items = service.snapshot()["items"]
        assert len(items) == 1
        assert items[0]["severity"] == "warn"
        assert items[0]["evidence"]["reason"] == "network"
        assert "2 个账号" in items[0]["detail"]
        # 账号列写清是哪两个号：只写「2 个账号」等于没说。
        assert "甲" in items[0]["evidence"]["accountName"]
        assert "乙" in items[0]["evidence"]["accountName"]
        assert len(items[0]["evidence"]["pairs"]) == 3

        service.act(items[0]["id"], "rerun_activity")
        assert sorted(activities.pairs) == sorted(
            [
                (first.id, "workbuddy.daily_checkin"),
                (first.id, "workbuddy.growth_tasks"),
                (second.id, "workbuddy.daily_checkin"),
            ]
        )
    finally:
        conn.close()


def test_single_account_network_failure_stays_its_own_event(tmp_path):
    """只有一项网络失败时不合并：单号单活动的事件仍要能精确「重跑这一项」。"""
    service, repo, conn = _service(tmp_path)
    try:
        account = _account(repo)
        repo.record_activity_runs(
            [
                {
                    "accountId": account.id,
                    "key": "workbuddy.daily_checkin",
                    "day": "2026-11-16",
                    "attempt": 1,
                    "status": RESULT_FAILED,
                    "message": "网络请求失败：连接超时，请检查本机网络",
                    "at": "2026-11-16T01:00:00+00:00",
                }
            ]
        )
        items = service.snapshot()["items"]
        assert len(items) == 1
        assert items[0]["evidence"]["key"] == "workbuddy.daily_checkin"
        assert "本机网络" in items[0]["evidence"]["nextStep"]
    finally:
        conn.close()


def test_auto_rerun_success_writes_back_and_resolves(tmp_path):
    """补跑成功就把事件直接置为已解决，并留下「第几次补跑」的审计。"""
    activities = FakeActivities()
    service, repo, conn = _service(tmp_path, activities=activities)
    try:
        account = _account(repo)
        repo.record_activity_runs(
            [
                {
                    "accountId": account.id,
                    "key": "workbuddy.sign_in",
                    "day": "2026-11-16",
                    "attempt": 1,
                    "status": RESULT_FAILED,
                    "message": "上游 502",
                    "at": "2026-11-16T01:00:00+00:00",
                }
            ]
        )
        service.snapshot()
        outcome = service.auto_dispose()
        assert outcome["rerunPairs"] == 1
        assert outcome["rerunSummary"]["resolved"] == 1

        # 不等下一轮采集：补跑成功当下就置为 resolved。
        row = conn.execute("SELECT id, state FROM health_events").fetchone()
        assert row["state"] == "resolved"
        messages = [item["message"] for item in service.actions(row["id"])]
        assert any("第 1 次补跑成功" in text for text in messages)
        assert all("上游 502" not in text for text in messages)
    finally:
        conn.close()


def test_auto_rerun_failure_keeps_event_and_waits_a_day(tmp_path):
    """补跑失败：事件保留、尝试次数可见，24 小时内不再自动重打。"""
    activities = FakeActivities(status=RESULT_FAILED, message="网络请求失败：连接被重置")
    service, repo, conn = _service(tmp_path, activities=activities)
    try:
        account = _account(repo)
        repo.record_activity_runs(
            [
                {
                    "accountId": account.id,
                    "key": "workbuddy.sign_in",
                    "day": "2026-11-16",
                    "attempt": 1,
                    "status": RESULT_FAILED,
                    "message": "上游 502",
                    "at": "2026-11-16T01:00:00+00:00",
                }
            ]
        )
        service.snapshot()
        first = service.auto_dispose()
        assert first["rerunPairs"] == 1
        assert first["rerunSummary"]["resolved"] == 0
        assert service.snapshot()["summary"]["open"] == 1

        event = service.snapshot()["items"][0]
        messages = [item["message"] for item in service.actions(event["id"])]
        assert any("第 1 次补跑未成功" in text for text in messages)
        assert any("连接被重置" in text for text in messages)

        # 同一小时内再跑一轮：失败也算「试过了」，不会把同一项再打一次上游。
        again = service.auto_dispose()
        assert again["rerunPairs"] == 0
        assert activities.calls == 1
    finally:
        conn.close()


def test_activity_failure_survives_more_than_500_rows(tmp_path):
    """一天流水超过 500 条时，最早的失败项也不能被截断掉。

    以前健康中心读当天前 500 条流水自己归并，号多时失败项会直接从事件流里
    「消失」；现在判定交给仓储的聚合查询，条数再多也只看每组的最新结论。
    """
    service, repo, conn = _service(tmp_path)
    try:
        account = _account(repo)
        rows: list[dict[str, object]] = [
            {
                "accountId": account.id,
                "key": "workbuddy.sign_in",
                "day": "2026-11-16",
                "attempt": 1,
                "status": RESULT_FAILED,
                "message": "上游 502",
                "at": "2026-11-16T00:00:00+00:00",
            }
        ]
        for index in range(600):
            rows.append(
                {
                    "accountId": account.id,
                    "key": f"trae.other_{index}",
                    "day": "2026-11-16",
                    "attempt": 1,
                    "status": RESULT_OK,
                    "message": "完成",
                    "at": f"2026-11-16T01:{index // 60:02d}:{index % 60:02d}+00:00",
                }
            )
        repo.record_activity_runs(rows)

        items = service.snapshot()["items"]
        assert [item["kind"] for item in items] == ["activity_failed"]
        assert items[0]["evidence"]["message"] == "上游 502"
    finally:
        conn.close()


def test_event_payload_reports_auto_retry_window(tmp_path):
    """事件要告诉用户「自动补跑过几次、下次什么时候再试」，而不是只留一句失败。"""
    activities = FakeActivities(status=RESULT_FAILED, message="上游 502")
    service, repo, conn = _service(tmp_path, activities=activities)
    try:
        account = _account(repo)
        repo.record_activity_runs(
            [
                {
                    "accountId": account.id,
                    "key": "workbuddy.sign_in",
                    "day": "2026-11-16",
                    "attempt": 1,
                    "status": RESULT_FAILED,
                    "message": "上游 502",
                    "at": "2026-11-16T01:00:00+00:00",
                }
            ]
        )
        event = service.snapshot()["items"][0]
        assert event["autoAttempts"] == 0
        assert event["autoRetryAt"] == ""

        service.auto_dispose()
        after = service.snapshot()["items"][0]
        assert after["autoAttempts"] == 1
        # 冷却窗口从「上次补跑时间」起算：2026-11-16T09:00 + 24h。
        assert after["autoRetryAt"] == "2026-11-17T09:00:00+00:00"
    finally:
        conn.close()


def test_auto_dispose_respects_switches(tmp_path):
    class Prefs:
        def __init__(self, refresh: bool, rerun: bool) -> None:
            self.value = SimpleNamespace(
                health_auto_refresh=refresh, health_auto_rerun=rerun
            )

        def load(self):
            return self.value

    lifecycle = FakeLifecycle()
    activities = FakeActivities()
    conn = open_database(tmp_path / "auto.db")
    repo = AccountRepository(conn, InMemoryBox())
    try:
        account = repo.upsert(
            scope="workbuddy-cn",
            external_id="u-auto",
            display_name="甲",
            credential={"format": "oauth-token", "access_token": "t", "refreshToken": "r"},
            credential_kind="oauth_token",
        ).account
        repo.set_login_probe(account.id, "expiring", "24 小时内到期")
        repo.record_activity_runs(
            [
                {
                    "accountId": account.id,
                    "key": "workbuddy.sign_in",
                    "day": "2026-11-16",
                    "attempt": 1,
                    "status": RESULT_FAILED,
                    "message": "上游 502",
                    "at": "2026-11-16T09:00:00+00:00",
                }
            ]
        )
        service = HealthCenterService(
            conn,
            repo,
            login_probes=FakeLoginProbes("valid"),
            lifecycle=lifecycle,
            activities=activities,
            preferences=Prefs(True, True),
            now=lambda: datetime(2026, 11, 16, 9, 0, tzinfo=UTC),
            clock=lambda: 0.0,
        )

        outcome = service.auto_dispose()
        assert outcome["enabled"] is True
        assert lifecycle.calls == ["force"]
        assert activities.pairs == [(account.id, "workbuddy.sign_in")]

        # 自动处置回执：审计可按 auto: 前缀筛出，并带上事件标题。
        records = service.auto_actions()
        assert records["items"]
        assert records["items"][0]["action"].startswith("auto:")
        assert records["items"][0]["eventTitle"]
        assert service.auto_stats()["ok24h"] >= 1
        assert service.snapshot()["summary"]["auto"]["ok24h"] >= 1

        # 同一轮事件在窗口内不再重复处置：不会一天续期两次 / 补跑两次。
        again = service.auto_dispose()
        assert again["refreshed"] == 0
        assert lifecycle.calls == ["force"]
        assert activities.pairs == [(account.id, "workbuddy.sign_in")]
    finally:
        conn.close()

    conn = open_database(tmp_path / "auto-off.db")
    repo = AccountRepository(conn, InMemoryBox())
    try:
        account = repo.upsert(
            scope="workbuddy-cn",
            external_id="u-off",
            display_name="乙",
            credential={"format": "oauth-token", "access_token": "t", "refreshToken": "r"},
            credential_kind="oauth_token",
        ).account
        repo.set_login_probe(account.id, "expiring", "24 小时内到期")
        service = HealthCenterService(
            conn,
            repo,
            lifecycle=FakeLifecycle(),
            preferences=Prefs(False, False),
            now=lambda: datetime(2026, 11, 16, 9, 0, tzinfo=UTC),
        )
        outcome = service.auto_dispose()
        assert outcome == {
            "enabled": False,
            "busy": False,
            "message": "自动处置未开启",
        }

        # 用户显式点「立即处置 / 体检并修复」时 force=True 仍执行一次，
        # 但不改变偏好；下一次计划任务仍然按关闭处理。
        forced = service.auto_dispose(force=True)
        assert forced["enabled"] is True
        assert forced["busy"] is False
        assert forced["refreshed"] == 1
        assert service._preferences.load().health_auto_refresh is False
    finally:
        conn.close()


def test_v9_health_tables_are_idempotent(tmp_path):
    path = tmp_path / "v9.db"
    conn = open_database(path)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        tables = {
            row["name"]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        assert {
            "health_events",
            "health_actions",
            "activity_snapshots",
            "account_isolation",
        } <= tables
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(compat_snapshots)")}
        assert "confirmed_at" in columns
    finally:
        conn.close()

    reopened = open_database(path)
    try:
        assert reopened.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    finally:
        reopened.close()


def test_v12_records_activity_reason_column(tmp_path):
    """v12 给活动流水加 reason：区分「今天已完成」与「这轮没做成」。"""
    conn = open_database(tmp_path / "v12.db")
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(activity_runs)")}
        assert "reason" in columns
    finally:
        conn.close()
