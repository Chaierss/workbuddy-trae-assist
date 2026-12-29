"""官方活动展示与按活动执行测试。

覆盖三块：
1. 官方活动目录字段与官方入口白名单（`validate_official_catalog`）。
2. 活动级聚合 `summarize_campaigns` 的状态与统计口径。
3. `run(keys=...)` 只触发指定活动，以及接口层的参数校验。
"""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest
from fastapi.testclient import TestClient

from chaierww.config import Settings
from chaierww.domain import activities as mod
from chaierww.domain import wb_extras as extras
from chaierww.domain.accounts.models import CredentialState
from chaierww.domain.accounts.repository import AccountNotFound
from chaierww.domain.activities import (
    CAMPAIGN_ACTIVE,
    CAMPAIGN_DONE,
    CAMPAIGN_NO_ACCOUNTS,
    CAMPAIGN_NOT_DETECTED,
    CAMPAIGN_PARTIAL,
    STATE_DONE,
    STATE_TODO,
    AccountActivities,
    ActivitiesService,
    ActivityItem,
    summarize_campaigns,
)
from chaierww.main import create_app

# ---------- 目录 ----------


def test_official_catalog_passes_validation():
    """目录字段、主题/图标枚举、官方入口白名单全部合法。"""
    mod.validate_official_catalog()
    assert len(mod.ACTIVITY_CATALOG) == 8
    assert {entry["key"] for entry in mod.ACTIVITY_CATALOG} == mod.ACTIVITY_KEYS


def test_catalog_entries_carry_official_fields():
    for entry in mod.ACTIVITY_CATALOG:
        assert entry["theme"] in mod.CAMPAIGN_THEMES
        assert entry["icon"] in mod.CAMPAIGN_ICONS
        assert entry["tags"] and entry["rules"] and entry["rewards"]
        assert entry["periodNote"] and entry["officialLabel"]
        assert isinstance(entry["featured"], bool)
        assert entry["sortOrder"] > 0
        assert entry["officialUrl"].startswith("https://")


def test_official_url_whitelist_rejects_foreign_host():
    """把手写错的官方地址塞进目录，校验必须拦下来。"""
    broken = dict(mod.ACTIVITY_CATALOG[0])
    broken["officialUrl"] = "https://evil.example.com/phish"
    with pytest.raises(ValueError, match="域名不在白名单"):
        original = mod.ACTIVITY_CATALOG
        mod.ACTIVITY_CATALOG = (broken,)  # type: ignore[assignment]
        try:
            mod.validate_official_catalog()
        finally:
            mod.ACTIVITY_CATALOG = original  # type: ignore[assignment]


# ---------- 活动级聚合 ----------


def _item(
    *,
    key: str = "workbuddy.daily_checkin",
    platform: str = "workbuddy",
    state: str = STATE_TODO,
    automatable: bool = True,
    period_start: str | None = None,
    period_end: str | None = None,
) -> ActivityItem:
    return ActivityItem(
        key=key,
        platform=platform,
        group=mod.GROUP_DAILY,
        title="每日签到",
        state=state,
        automatable=automatable,
        period_start=period_start,
        period_end=period_end,
    )


def _account(
    account_id: str,
    *,
    detectable: bool = True,
    items: tuple[ActivityItem, ...] = (),
    platform: str = "workbuddy",
) -> AccountActivities:
    scope = "workbuddy-cn" if platform == "workbuddy" else "trae-cn"
    return AccountActivities(
        account_id=account_id,
        display_name=f"账号-{account_id}",
        platform=platform,
        scope=scope,
        detectable=detectable,
        items=items,
    )


def _campaign(campaigns: list[dict], key: str = "workbuddy.daily_checkin") -> dict:
    return next(item for item in campaigns if item["key"] == key)


def test_summarize_campaigns_counts_status_buckets():
    accounts = [
        _account("a1", items=(_item(state=STATE_DONE),)),
        _account("a2", items=(_item(state=STATE_TODO, automatable=True),)),
        _account("a3", items=(_item(state=STATE_TODO, automatable=False),)),
    ]
    campaign = _campaign(summarize_campaigns(accounts))

    assert campaign["accountsTotal"] == 3
    assert campaign["detectable"] == 3
    assert campaign["done"] == 1
    assert campaign["todo"] == 1
    assert campaign["manual"] == 1
    assert campaign["actionable"] == 1
    assert campaign["allDone"] is False
    assert campaign["status"] == CAMPAIGN_PARTIAL
    # 每个账号只落一个桶。
    assert (
        campaign["done"]
        + campaign["todo"]
        + campaign["inProgress"]
        + campaign["manual"]
        + campaign["unavailable"]
        + campaign["notDetected"]
        == campaign["accountsTotal"]
    )


def test_summarize_campaigns_no_accounts_and_not_detected():
    no_accounts = _campaign(summarize_campaigns([]))
    assert no_accounts["status"] == CAMPAIGN_NO_ACCOUNTS
    assert no_accounts["accountsTotal"] == 0

    hidden = _campaign(summarize_campaigns([_account("a1", detectable=False)]))
    assert hidden["status"] == CAMPAIGN_NOT_DETECTED
    assert hidden["notDetected"] == 1
    assert hidden["detectable"] == 0


def test_summarize_campaigns_done_and_period_range():
    accounts = [
        _account(
            "a1",
            items=(_item(state=STATE_DONE, period_start="2026-09-01 00:00:00"),),
        ),
        _account(
            "a2",
            items=(
                _item(
                    state=STATE_DONE,
                    period_start="2026-09-30 00:00:00",
                    period_end="2026-10-31 23:59:59",
                ),
            ),
        ),
    ]
    campaign = _campaign(summarize_campaigns(accounts))
    assert campaign["status"] == CAMPAIGN_DONE
    assert campaign["allDone"] is True
    assert campaign["periodStart"] == "2026-09-01 00:00:00"
    assert campaign["periodEnd"] == "2026-10-31 23:59:59"


def test_summarize_campaigns_active_and_platform_isolation():
    accounts = [
        _account("w1", items=(_item(state=STATE_TODO),)),
        _account("t1", platform="trae", items=(_item(platform="trae", key="trae.daily_checkin"),)),
    ]
    campaigns = summarize_campaigns(accounts)
    workbuddy = _campaign(campaigns)
    trae = _campaign(campaigns, "trae.daily_checkin")

    assert workbuddy["status"] == CAMPAIGN_ACTIVE
    assert workbuddy["accountsTotal"] == 1
    assert trae["status"] == CAMPAIGN_ACTIVE
    assert trae["accountsTotal"] == 1


def _growth_tasks(*rows: tuple[str, str, bool, bool]) -> tuple[dict, ...]:
    """构造成长任务行：(code, title, 已领取, 可自动)。"""
    return tuple(
        {
            "code": code,
            "title": title,
            "desc": f"{title}说明",
            "status": "claimed" if claimed else "pending",
            "reward": 10.0,
            "automatable": automatable,
            "category": (
                "chat" if automatable else "other" if code.startswith("brand_") else "expert"
            ),
        }
        for code, title, claimed, automatable in rows
    )


def _growth_item(tasks: tuple[dict, ...]) -> ActivityItem:
    return ActivityItem(
        key="workbuddy.growth_tasks",
        platform="workbuddy",
        group=mod.GROUP_SEASONAL,
        title="成长任务",
        state=STATE_TODO,
        automatable=True,
        tasks=tasks,
    )


def test_growth_tasks_split_into_per_task_campaigns():
    """聚合活动拆成逐任务卡片，父卡不再出现，统计口径按任务算。"""
    all_tasks = _growth_tasks(
        ("chat_5", "对话 5 次", True, True),
        ("expert_1", "咨询专家", False, False),
        ("brand_new", "上游新任务", False, False),
    )
    accounts = [
        _account("a1", items=(_growth_item(all_tasks),)),
        # 第二个号：chat_5 还没领；且没返回 brand_new（该项算「未检测到」）。
        _account(
            "a2",
            items=(
                _growth_item(
                    _growth_tasks(
                        ("chat_5", "对话 5 次", False, True),
                        ("expert_1", "咨询专家", False, False),
                    )
                ),
            ),
        ),
    ]
    campaigns = summarize_campaigns(accounts)
    keys = {item["key"] for item in campaigns}
    assert "workbuddy.growth_tasks" not in keys
    assert "workbuddy.growth_tasks.chat_5" in keys

    chat = _campaign(campaigns, "workbuddy.growth_tasks.chat_5")
    assert chat["parentKey"] == "workbuddy.growth_tasks"
    assert chat["parentTitle"] == "成长任务"
    assert chat["taskCode"] == "chat_5"
    assert chat["title"] == "对话 5 次"
    assert chat["done"] == 1 and chat["todo"] == 1
    assert chat["actionable"] == 1
    assert chat["automatable"] is True
    assert chat["featured"] is False

    expert = _campaign(campaigns, "workbuddy.growth_tasks.expert_1")
    assert expert["manual"] == 2
    assert expert["todo"] == 0 and expert["actionable"] == 0
    assert expert["automatable"] is False
    assert expert["taskCategory"] == "expert"

    fresh = _campaign(campaigns, "workbuddy.growth_tasks.brand_new")
    assert fresh["manual"] == 1
    assert fresh["notDetected"] == 1
    assert fresh["taskCategory"] == "other"


def test_growth_tasks_without_task_rows_stay_aggregate():
    """上游没给任务明细时保持原来的聚合卡，不能凭空拆出一堆空卡。"""
    accounts = [_account("a1", items=(_item(key="workbuddy.growth_tasks"),))]
    keys = {item["key"] for item in summarize_campaigns(accounts)}
    assert "workbuddy.growth_tasks" in keys


def test_campaign_payload_has_only_known_fields():
    campaign = _campaign(summarize_campaigns([]))
    expected = {
        "key",
        "platform",
        "group",
        "title",
        "subtitle",
        "description",
        "rewardHint",
        "automatable",
        "theme",
        "icon",
        "tags",
        "rules",
        "rewards",
        "periodNote",
        "officialUrl",
        "officialLabel",
        "featured",
        "sortOrder",
        "accountsTotal",
        "detectable",
        "done",
        "todo",
        "inProgress",
        "manual",
        "unavailable",
        "notDetected",
        "actionable",
        "allDone",
        "status",
        "periodStart",
        "periodEnd",
    }
    assert set(campaign) == expected


# ---------- 按活动执行 ----------


class _FakeAccount:
    def __init__(self, account_id: str = "a1", scope: str = "workbuddy-cn") -> None:
        self.id = account_id
        self.scope = scope
        self.display_name = "账号甲"
        self.credential_state = CredentialState.UNVERIFIED


class _FakeRepo:
    def __init__(self, credential: dict) -> None:
        self._credential = credential
        self.runs: list[dict] = []

    def current_credential(self, account_id: str) -> dict:
        if not self._credential:
            raise AccountNotFound(account_id)
        return self._credential

    def set_credential_state(self, account_id: str, state: CredentialState) -> None:
        return None

    def record_activity_runs(self, rows: list[dict]) -> None:
        self.runs.extend(rows)


def _wb_credential() -> dict:
    return {
        "format": "oauth-token",
        "accessToken": "tok",
        "uid": "uid-1",
        "domain": "www.workbuddy.cn",
    }


def _travel_only_calls(monkeypatch) -> list[tuple[str, str]]:
    """只认旅行端点；任何额外请求（签到、成长任务等）直接判失败。"""
    seen: list[tuple[str, str]] = []

    def fake(client, method, url, headers, body=None):  # noqa: ANN001, ARG001
        _, _, tail = url.partition(extras.TRAVEL_PREFIX)
        path = extras.TRAVEL_PREFIX + tail
        seen.append((method, path))
        if path == extras.TRAVEL_PREFIX + "/config":
            locations = [{"id": "l1", "name": "西湖"}]
            return (200, {"code": 0, "data": {"enabled": True, "locations": locations}}, "")
        if path == extras.TRAVEL_PREFIX + "/status":
            return 200, {"code": 0, "data": {"state": "idle", "record_id": 9}}, ""
        if path == extras.TRAVEL_PREFIX + "/depart":
            return 200, {"code": 0, "data": {}}, ""
        raise AssertionError(f"只执行旅行活动时不该请求：{method} {url}")

    monkeypatch.setattr(mod, "_call", fake)
    return seen


def test_run_with_keys_only_touches_requested_campaign(monkeypatch):
    seen = _travel_only_calls(monkeypatch)
    service = ActivitiesService(_FakeRepo(_wb_credential()))
    body = service.run([_FakeAccount()], keys={"workbuddy.travel"})

    assert [item["key"] for item in body["results"]] == ["workbuddy.travel"]
    # 签到状态、成长任务、连签、抽奖一次都不该打。
    checkin_paths = (
        mod.WB_CHECKIN_STATUS_PATH,
        mod.WB_TASKS_PATH,
        mod.WB_STREAK_PATH,
        mod.WB_LOTTERY_PATH,
    )
    assert not any(path in checkin_paths for _, path in seen)
    service.close()


def test_run_keys_none_keeps_full_semantics(monkeypatch):
    """不传 keys 时行为与旧版一致：签到 + 额外活动都会跑。"""
    seen: list[str] = []

    def fake(client, method, url, headers, body=None):  # noqa: ANN001, ARG001
        seen.append(url)
        if url.endswith(mod.WB_CHECKIN_STATUS_PATH):
            return 200, {"code": 0, "data": {"active": True, "today_checked_in": True}}, ""
        if url.endswith(mod.WB_TASKS_PATH):
            return 200, {"code": 0, "data": {"tasks": []}}, ""
        if url.endswith(mod.WB_STREAK_PATH):
            return 200, {"code": 0, "data": {}}, ""
        if url.endswith(mod.WB_LOTTERY_PATH):
            return 200, {"code": 0, "data": {"balance": 0}}, ""
        # 其余额外活动统一按「接口未开放」处理。
        return 404, {"code": 404, "msg": "not found"}, ""

    monkeypatch.setattr(mod, "_call", fake)
    service = ActivitiesService(_FakeRepo(_wb_credential()))
    service.run([_FakeAccount()])

    assert any(url.endswith(mod.WB_CHECKIN_STATUS_PATH) for url in seen)
    assert any(url.endswith(mod.WB_STREAK_PATH) for url in seen)
    service.close()


class _FakeGrowthRunner:
    """顶掉 GrowthTaskRunner：记录 codes，按「选中哪项就成功哪项」返回。"""

    def __init__(self) -> None:
        self.calls: list[set[str] | None] = []

    def run_all(self, credential: dict, *, codes: set[str] | None = None) -> dict:
        self.calls.append(codes)
        picked = sorted(codes or {"chat_5"})
        return {
            "outcomes": [
                {
                    "code": code,
                    "title": code,
                    "status": "ok",
                    "message": "已上报",
                    "credit": 1.0,
                }
                for code in picked
            ],
            "error": None,
        }

    def close(self) -> None:
        return None


def test_run_single_growth_task_only_runs_that_code():
    """任务卡执行：key 是「父活动.code」，执行侧只跑这一项，流水也按子 key 记。"""
    runner = _FakeGrowthRunner()
    service = ActivitiesService(_FakeRepo(_wb_credential()), growth_runner=runner)
    body = service.run([_FakeAccount()], keys={"workbuddy.growth_tasks.chat_5"})

    assert runner.calls == [{"chat_5"}]
    assert [item["key"] for item in body["results"]] == ["workbuddy.growth_tasks.chat_5"]
    service.close()


def test_run_parent_growth_key_still_runs_every_task():
    runner = _FakeGrowthRunner()
    service = ActivitiesService(_FakeRepo(_wb_credential()), growth_runner=runner)
    service.run([_FakeAccount()], keys={"workbuddy.growth_tasks"})

    assert runner.calls == [None]
    service.close()


def test_run_unknown_account_platform_is_skipped_without_calls(monkeypatch):
    """keys 全是 trae.* 时，WorkBuddy 账号不该发任何请求。"""

    def boom(*args, **kwargs):  # noqa: ANN002, ANN003
        raise AssertionError("平台不匹配时不该访问上游")

    monkeypatch.setattr(mod, "_call", boom)
    service = ActivitiesService(_FakeRepo(_wb_credential()))
    body = service.run([_FakeAccount()], keys={"trae.daily_checkin"})
    assert body["results"] == []
    service.close()


# ---------- 接口 ----------


@pytest.fixture
def client(tmp_path):
    app = create_app(Settings(home=tmp_path))
    with TestClient(app) as test_client:
        yield test_client


def test_api_activities_catalog_includes_version_and_disclaimer(client):
    body = client.get("/api/activities/catalog").json()
    assert body["version"] == mod.OFFICIAL_CATALOG_VERSION
    assert body["updatedAt"] == mod.OFFICIAL_CATALOG_UPDATED_AT
    assert body["disclaimer"] == mod.OFFICIAL_DISCLAIMER
    assert len(body["entries"]) == len(mod.available_catalog())


def test_api_activities_includes_campaigns(client, monkeypatch):
    monkeypatch.setattr(
        client.app.state.activities,
        "detect",
        lambda accounts, force=False: [
            _account(
                "a1",
                items=(_item(state=STATE_TODO, automatable=True),),
            )
        ],
    )
    body = client.get("/api/activities").json()
    assert body["campaigns"]
    assert {item["key"] for item in body["campaigns"]} == set(mod.available_keys())
    assert "detectedAt" in body
    assert body["summary"]["actionable"] == 1
    assert _campaign(body["campaigns"], "workbuddy.daily_checkin")["actionable"] == 1


def test_api_activities_run_rejects_bad_keys(client):
    empty = client.post("/api/activities/run", json={"keys": []})
    assert empty.status_code == 400

    unknown = client.post("/api/activities/run", json={"keys": ["workbuddy.unknown"]})
    assert unknown.status_code == 400
    assert "workbuddy.unknown" in unknown.json()["detail"]


def test_api_activities_run_passes_keys_to_service(client, monkeypatch):
    seen: list[set[str] | None] = []

    def fake_run(accounts, keys=None):  # noqa: ANN001
        seen.append(keys)
        return {"results": [], "summary": {"total": 0, "ok": 0, "skipped": 0, "failed": 0}}

    monkeypatch.setattr(client.app.state.activities, "run", fake_run)
    response = client.post(
        "/api/activities/run", json={"keys": ["workbuddy.daily_checkin"]}
    )
    assert response.status_code == 200
    assert seen == [{"workbuddy.daily_checkin"}]


def test_api_activities_run_accepts_task_level_key(client, monkeypatch):
    """任务卡提交 ``父活动.code``：接口按父活动校验，但原样把子 key 交给执行侧。"""
    seen: list[set[str] | None] = []

    def fake_run(accounts, keys=None):  # noqa: ANN001
        seen.append(keys)
        return {"results": [], "summary": {"total": 0, "ok": 0, "skipped": 0, "failed": 0}}

    monkeypatch.setattr(client.app.state.activities, "run", fake_run)
    response = client.post(
        "/api/activities/run", json={"keys": ["workbuddy.growth_tasks.chat_5"]}
    )
    assert response.status_code == 200
    assert seen == [{"workbuddy.growth_tasks.chat_5"}]

    bad = client.post("/api/activities/run", json={"keys": ["workbuddy.nope.chat_5"]})
    assert bad.status_code == 400


# ---------- 活动生命周期（0.8.0） ----------


def test_is_available_uses_ends_at():
    """结束日当天仍可用，次日下架；没有 endsAt = 长期开放。"""
    assert mod.is_available({"endsAt": "2026-09-30"}, date(2026, 9, 30))
    assert not mod.is_available({"endsAt": "2026-09-30"}, date(2026, 10, 1))
    assert mod.is_available({}, date(2030, 1, 1))
    assert mod.is_available({"startsAt": "2026-09-01"}, date(2030, 1, 1))


def test_ended_campaign_is_not_in_catalog_or_campaigns():
    keys = {entry["key"] for entry in mod.available_catalog()}
    assert "workbuddy.school" not in keys
    # 条目本身仍留在目录里，历史流水才能显示标题。
    assert "workbuddy.school" in mod.ACTIVITY_KEYS

    campaigns = {item["key"] for item in summarize_campaigns([])}
    assert "workbuddy.school" not in campaigns


def test_drop_ended_removes_items_from_detection():
    account = _account(
        "a1",
        items=(
            _item(),
            _item(key="workbuddy.school", state=STATE_TODO, automatable=True),
        ),
    )
    kept = mod.drop_ended([account], today=date(2026, 10, 1))
    assert [item.key for item in kept[0].items] == ["workbuddy.daily_checkin"]


def test_api_activities_run_rejects_ended_campaign(client):
    response = client.post("/api/activities/run", json={"keys": ["workbuddy.school"]})
    assert response.status_code == 400
    assert "已结束" in response.json()["detail"]


def test_api_activity_runs_keep_ended_title(client):
    from chaierww.domain.switching import encode_payload

    account = client.app.state.repository.upsert(
        scope="workbuddy-cn",
        external_id="ended-1",
        display_name="历史账号",
        credential=encode_payload(b'{"login": "fake"}'),
    ).account
    today = datetime.now(UTC).astimezone().date().isoformat()
    client.app.state.repository.record_activity_runs(
        [
            {
                "accountId": account.id,
                "key": "workbuddy.school",
                "day": today,
                "status": "ok",
            }
        ]
    )
    runs = client.get("/api/activities/runs").json()["runs"]
    # 流水表在整个测试会话里是共享的：别的用例可能给同一个号跑过别的活动
    # （比如一轮「全部签到」），同一个号因此会有多天的多条记录，而同一秒内
    # 写入的行靠 rowid 定先后并不可靠。这里按活动 key 取自己那条，不赌排序。
    mine = [
        run
        for run in runs
        if run["accountId"] == account.id and run["key"] == "workbuddy.school"
    ]
    assert mine and mine[0]["title"] == "开学季活动"
    assert mine[0]["ended"] is True


# ---------- 活跃地图（0.12.0） ----------


def _today_str() -> str:
    return datetime.now(extras.CST).strftime("%Y-%m-%d")


def _heatmap_stub(score: int | None, *, fail: bool = False):
    def call(method: str, url: str, headers: dict[str, str], body=None):
        if fail:
            return 500, None
        assert method == "GET" and url.endswith(extras.HEATMAP_PATH)
        cells = [] if score is None else [{"date": _today_str(), "score": score}]
        return 200, {"code": 0, "data": {"cells": cells}}

    return call


def test_detect_active_map_reads_today_score():
    todo = extras.detect_active_map(_heatmap_stub(0), "https://www.workbuddy.cn", {})
    assert todo.state == "todo" and todo.automatable is True
    done = extras.detect_active_map(_heatmap_stub(4), "https://www.workbuddy.cn", {})
    assert done.state == "done"
    missing = extras.detect_active_map(
        _heatmap_stub(None, fail=True), "https://www.workbuddy.cn", {}
    )
    assert missing.state == "unavailable"


def test_run_active_map_reports_event_and_confirms():
    state = {"score": 0}
    posts: list = []

    def call(method: str, url: str, headers: dict[str, str], body=None):
        if method == "GET":
            return 200, {
                "code": 0,
                "data": {"cells": [{"date": _today_str(), "score": state["score"]}]},
            }
        posts.append(body)
        state["score"] = 1
        return 200, {"code": 0, "data": {}}

    step = extras.run_active_map(call, "https://www.workbuddy.cn", {}, "u1")
    assert step.status == "ok"
    assert posts and posts[0][0]["userId"] == "u1"
    assert posts[0][0]["eventCode"] == "chat_request_send"


def test_run_active_map_skips_when_already_lit():
    posts: list = []

    def call(method: str, url: str, headers: dict[str, str], body=None):
        if method == "GET":
            return 200, {
                "code": 0,
                "data": {"cells": [{"date": _today_str(), "score": 2}]},
            }
        posts.append(body)
        return 200, {"code": 0, "data": {}}

    step = extras.run_active_map(call, "https://www.workbuddy.cn", {}, "u1")
    assert step.status == "skipped"
    assert posts == []

