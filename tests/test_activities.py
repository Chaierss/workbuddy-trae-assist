"""活动检测与一键执行测试。

分三层：
1. **纯解析**：真实响应样例 → 活动项（不碰网络）。
2. **服务**：跳过/执行/失败的判定（用假 `_call` 顶掉 HTTP）。
3. **接口**：`GET /api/activities`、`POST /api/activities/run` 的形状。
"""

from __future__ import annotations

import base64
import json
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from chaierww.config import Settings
from chaierww.domain import activities as mod
from chaierww.domain import wb_extras as extras
from chaierww.domain.accounts.models import CredentialState
from chaierww.domain.accounts.repository import AccountNotFound
from chaierww.domain.activities import (
    RESULT_FAILED,
    RESULT_OK,
    RESULT_SKIPPED,
    STATE_DONE,
    STATE_IN_PROGRESS,
    STATE_NOT_STARTED,
    STATE_TODO,
    STATE_UNAVAILABLE,
    ActivitiesService,
    ActivityBusyError,
    parse_trae_checkin,
    parse_wb_checkin,
    parse_wb_streak,
    parse_wb_tasks,
    summarize,
)
from chaierww.main import create_app


def test_classify_failure_covers_five_kinds():
    """失败分类只看「重跑有没有用」，五类都要有确定的归口。

    顺序是刻意的：凭据类报错里常带「检测失败 / 响应」，必须先认凭据，
    否则会被归成网络问题，于是自动补跑一直重打上游却永远好不了。
    """
    classify = mod.classify_failure
    assert classify("凭据不可读，请重新登录") == mod.FAILURE_CREDENTIAL
    assert classify("检测失败：响应不是 JSON（HTTP 444）") == mod.FAILURE_NETWORK
    assert classify("上游 502") == mod.FAILURE_NETWORK
    assert classify("活动已结束，接口不再开放") == mod.FAILURE_UPSTREAM
    assert classify("没有抽奖次数") == mod.FAILURE_BUSINESS
    assert classify("") == mod.FAILURE_UNKNOWN
    assert classify("莫名其妙的一句话") == mod.FAILURE_UNKNOWN
    assert set(mod.FAILURE_REASONS) == {
        "credential",
        "network",
        "upstream",
        "business",
        "unknown",
    }


def test_coverage_report_separates_uncatalogued_and_manual():
    """覆盖探测要能分清三种情况：目录内命中、目录外新条目、只能手动。

    目录外条目不能被吞掉（否则新活动上线等于消失）；只能手动的要带上游给的
    深链与手动步骤，界面才有「怎么做」可写。
    """
    items = (
        mod.ActivityItem(
            key="workbuddy.daily_checkin",
            platform="workbuddy",
            group="daily",
            title="每日签到",
            automatable=True,
        ),
        mod.ActivityItem(
            key="workbuddy.brand_new",
            platform="workbuddy",
            group="seasonal",
            title="新活动",
            automatable=False,
        ),
        mod.ActivityItem(
            key="workbuddy.growth_tasks",
            platform="workbuddy",
            group="seasonal",
            title="成长任务",
            automatable=False,
            manual_reason="需在客户端操作",
            jump_url="workbuddy://tasks",
            manual_tasks=({"title": "专家对话", "jumpUrl": "workbuddy://expert"},),
        ),
    )
    account = mod.AccountActivities(
        account_id="a1",
        display_name="账号甲",
        platform="workbuddy",
        scope="workbuddy-cn",
        detectable=True,
        items=items,
    )
    blank = mod.AccountActivities(
        account_id="a2",
        display_name="账号乙",
        platform="workbuddy",
        scope="workbuddy-cn",
        detectable=False,
        error="登录已失效",
    )

    report = mod.coverage_report([account, blank])

    assert [row["key"] for row in report["uncatalogued"]] == ["workbuddy.brand_new"]
    assert report["uncatalogued"][0]["accounts"] == 1
    assert {row["key"] for row in report["manual"]} == {
        "workbuddy.brand_new",
        "workbuddy.growth_tasks",
    }
    growth = next(row for row in report["manual"] if row["key"] == "workbuddy.growth_tasks")
    assert growth["jumpUrl"] == "workbuddy://tasks"
    assert growth["tasks"][0]["title"] == "专家对话"
    checkin = next(row for row in report["catalog"] if row["key"] == "workbuddy.daily_checkin")
    assert checkin["detected"] == 1
    # 不可探测的号不参与命中统计，也不该被算成「没有活动」
    assert [row["accountId"] for row in report["accounts"]] == ["a1", "a2"]
    assert report["accounts"][1]["detectable"] is False


# ---------- 样例（字段名照抄真实响应） ----------


def _wb_checkin(done: bool = True, active: bool = True) -> dict[str, Any]:
    return {
        "active": active,
        "today_checked_in": done,
        "streak_days": 13,
        "daily_credit": 100,
        "today_credit": 100 if done else 0,
        "week_checkin_days": 1,
        "is_streak_day": False,
        "streak_bonus_credit": 0,
        "theme_name": "Buddy加油站",
        "season": 10,
        "start_time": "2026-09-30 00:00:00",
        "end_time": "2026-10-31 23:59:59",
    }


def _wb_task(code: str, status: str, reward: int, title: str, current=1, target=1) -> dict:
    return {
        "task_code": code,
        "title": title,
        "accept_status": status,
        "reward_credit": reward,
        "progress": None if current is None else {"current": current, "target": target},
    }


def _wb_streak(days: int = 4, cards: int = 0, tier_status: str = "locked") -> dict[str, Any]:
    return {
        "streak": {
            "days": days,
            "month_total_days": 8,
            "next_tier": "7d",
            "next_tier_remaining": max(7 - days, 0),
        },
        "makeup_cards": {"balance": cards, "max": 4},
        "redemption_status": {
            "tier_7d_status": tier_status,
            "tier_14d_status": "locked",
            "tier_28d_status": "locked",
            "tiers": [
                {"tier": "7d", "days": 7, "credit": 0, "energy": 2, "cards": 1, "chances": 1},
                {"tier": "14d", "days": 14, "credit": 50, "energy": 3, "cards": 1, "chances": 1},
            ],
        },
    }


class _FakeAccount:
    """服务只读这四个字段，不必造完整的 Account 行。"""

    def __init__(
        self,
        account_id: str = "a1",
        scope: str = "workbuddy-cn",
        name: str = "账号甲",
        state: str = "unverified",
    ):
        self.id = account_id
        self.scope = scope
        self.display_name = name
        self.credential_state = CredentialState(state)


class _FakeRepo:
    def __init__(self, credential: dict[str, Any] | None):
        self._credential = credential
        self.states: dict[str, CredentialState] = {}
        self.runs: list[dict[str, Any]] = []
        #: 当天已成功的活动（账号 → key 集合），供执行前降噪使用。
        self.ok_keys: dict[str, set[str]] = {}

    def current_credential(self, account_id: str) -> dict[str, Any]:
        if self._credential is None:
            raise AccountNotFound(account_id)
        return self._credential

    def set_credential_state(self, account_id: str, state: CredentialState) -> None:
        self.states[account_id] = state

    def record_activity_runs(self, rows: list[dict[str, Any]]) -> None:
        self.runs.extend(rows)

    def activity_ok_keys(self, day: str) -> dict[str, set[str]]:
        return {account_id: set(keys) for account_id, keys in self.ok_keys.items()}


class _StubLifecycle:
    """401 复检桩：只记录被调用次数/是否允许改状态，并返回预设结论。"""

    def __init__(self, state: str) -> None:
        self.state = state
        self.calls = 0
        self.apply_flags: list[bool] = []

    def verify_after_auth_failure(self, account: Any, *, apply: bool = True) -> dict[str, str]:
        self.calls += 1
        self.apply_flags.append(apply)
        return {"state": self.state, "detail": "stub"}


def _wb_credential(token: str = "tok") -> dict[str, Any]:    return {
        "format": "oauth-token",
        "accessToken": token,
        "uid": "uid-1",
        "domain": "www.workbuddy.cn",
    }


def _envelope_credential() -> dict[str, Any]:
    """客户端导入的凭据：auth 段没有可用 accessToken（空/损坏信封）。"""
    blob = json.dumps({"auth": {"domain": "www.workbuddy.cn"}, "account": {"uid": "u"}})
    return {
        "format": "raw-file",
        "encoding": "base64",
        "data": base64.b64encode(blob.encode()).decode(),
    }


def _fake_calls(monkeypatch, *, status: tuple, claim: tuple | None = None) -> list[str]:
    """把 `_call` 换成走查表版本；返回被访问的 URL 列表用于断言。"""
    urls: list[str] = []

    def fake(client, method, url, headers, body=None):  # noqa: ANN001, ARG001
        urls.append(url)
        if url.endswith(mod.WB_CHECKIN_STATUS_PATH):
            return status
        if url.endswith(mod.WB_CHECKIN_PATH):
            return claim or (200, {"code": 0}, "")
        if url.endswith(mod.WB_TASKS_PATH):
            return 200, {"code": 0, "data": {"tasks": []}}, ""
        if url.endswith(mod.WB_STREAK_PATH):
            return 200, {"code": 0, "data": {}}, ""
        if url.endswith(mod.WB_LOTTERY_PATH):
            return 200, {"code": 0, "data": {"balance": 0}}, ""
        # 额外活动：默认「接口未开放」，用来验证它们只会被记为跳过。
        if url.endswith(extras.HEATMAP_PATH):
            return 200, {"code": 0, "data": {"cells": []}}, ""
        if url.endswith(extras.REPORT_PATH):
            return 200, {"code": 0, "data": {}}, ""
        if url.endswith(extras.CLAIM_GIFT_PATH) or url.endswith(extras.CLAIM_COMPENSATION_PATH):
            return 404, {"code": 404, "msg": "not found"}, ""
        if url.endswith(extras.TRAVEL_PREFIX + "/config") or url.endswith(
            extras.TRAVEL_PREFIX + "/status"
        ):
            return 404, {"code": 404, "msg": "not found"}, ""
        if url.endswith(extras.SCHOOL_TASKS_PATH) or url.endswith(extras.SCHOOL_CONFIG_PATH):
            return 404, {"code": 404, "msg": "not found"}, ""
        if url.endswith(mod.TRAE_CHECKIN_STATUS_PATH):
            return status
        if url.endswith(mod.TRAE_CHECKIN_CLAIM_PATH):
            return claim or (200, {"code": 0, "message": "success"}, "")
        raise AssertionError(f"未预期的请求：{url}")

    monkeypatch.setattr(mod, "_call", fake)
    return urls


# ---------- WorkBuddy 签到解析 ----------


def test_wb_checkin_done_reports_granted_amount():
    item = parse_wb_checkin(_wb_checkin(done=True))
    assert item.state == STATE_DONE
    assert item.automatable is True
    assert item.group == mod.GROUP_DAILY
    # 「已领」不能写成「可得」—— 谎报收益
    assert item.reward_text == "今日 +100"
    assert "今日" in item.reward_text
    assert "连签 13 天" in item.note
    assert item.subtitle == "Buddy加油站 · 第 10 期"
    assert item.period_start == "2026-09-30 00:00:00"


def test_wb_checkin_pending_says_claimable_not_granted():
    item = parse_wb_checkin(_wb_checkin(done=False))
    assert item.state == STATE_TODO
    assert item.actionable is True
    assert item.reward_text == "可得 100"
    # 反例：把 daily_credit 当成已领，就会在这里出现「今日」
    assert "今日" not in item.reward_text


def test_wb_checkin_inactive_is_not_started_not_todo():
    item = parse_wb_checkin(_wb_checkin(done=False, active=False))
    assert item.state == STATE_NOT_STARTED
    assert item.actionable is False
    assert "没有进行中的签到活动" in item.note


# ---------- 成长任务 ----------


def test_wb_tasks_summarizes_unclaimed_and_marks_automatable():
    tasks = [
        _wb_task("chat_5", "claimed", 100, "和 AI 聊天 5 次", 5, 5),
        _wb_task("create_canvas", "claimed", 300, "体验设计创意模式"),
        # 可自动（有动作表覆盖）
        _wb_task("template_5", "not_accepted", 100, "使用 5 个模板", None, None),
        # 不可自动（expert 族，需真实操作）
        _wb_task("expert_chat", "not_accepted", 100, "和专家对话", None, None),
    ]
    item = parse_wb_tasks(tasks)
    assert item.state == STATE_TODO
    assert item.progress_text == "2/4 已领取"
    assert item.reward == 200
    assert "使用 5 个模板" in item.note
    # 有可自动的待办任务 → 允许一键执行
    assert item.automatable is True
    assert item.actionable is True
    assert item.manual_reason == ""


def test_wb_tasks_keeps_full_task_list_including_claimed():
    """明细视图要「全部任务」：已领取的也留在清单里，并标清能不能自动做。"""
    tasks = [
        _wb_task("chat_5", "claimed", 100, "和 AI 聊天 5 次", 5, 5),
        _wb_task("template_5", "not_accepted", 100, "使用 5 个模板", 2, 5),
        _wb_task("expert_chat", "not_accepted", 80, "和专家对话", None, None),
    ]
    item = parse_wb_tasks(tasks)
    rows = {row["code"]: row for row in item.tasks}
    assert list(rows) == ["chat_5", "template_5", "expert_chat"]
    assert rows["chat_5"]["status"] == "claimed"
    assert rows["chat_5"]["automatable"] is True
    assert rows["template_5"]["status"] == "pending"
    assert rows["template_5"]["progressText"] == "2/5"
    # 没有动作表覆盖的任务：不可自动，且带手动族分类供界面标「待接入」
    assert rows["expert_chat"]["automatable"] is False
    assert rows["expert_chat"]["category"] == "expert"
    assert rows["expert_chat"]["reward"] == 80.0
    # 汇总字段不受影响：只领了 1 项，还差 2 项
    assert item.progress_text == "1/3 已领取"


def test_wb_tasks_lists_each_manual_item_with_deep_link():
    """手动项要逐条列出来：标题 + 上游深链，客户端协议原样保留。"""
    tasks = [
        {
            "task_code": "expert_5",
            "accept_status": "not_accepted",
            "title": "召唤 5 次专家",
            "task_desc": "召唤 5 位不同的专家并发起对话。",
            "jump_url": "workbuddy://expert",
            "reward_credit": 100,
        },
        {
            "task_code": "wb_wechat_oa_subscribe_task",
            "accept_status": "not_accepted",
            "title": "关注官方公众号",
            "jump_url": "https://www.workbuddy.cn/events/follow-guide/",
        },
    ]
    item = parse_wb_tasks(tasks)
    assert item.automatable is False
    assert [entry["code"] for entry in item.manual_tasks] == [
        "expert_5",
        "wb_wechat_oa_subscribe_task",
    ]
    assert item.manual_tasks[0]["jumpUrl"] == "workbuddy://expert"
    assert item.manual_tasks[0]["desc"].startswith("召唤 5 位")
    assert item.manual_tasks[1]["jumpUrl"].startswith("https://")
    # 汇总链接仍取第一条有深链的手动项
    assert item.jump_url == "workbuddy://expert"
    # 已领取的任务不进手动清单
    assert parse_wb_tasks([{**tasks[0], "accept_status": "claimed"}]).manual_tasks == ()


def test_wb_tasks_all_pending_manual_is_not_automatable():
    # 全部待办都是 expert 族（无动作）→ 不可自动，须给理由
    tasks = [
        _wb_task("expert_chat", "not_accepted", 100, "和专家对话", None, None),
        _wb_task("skill_1", "not_accepted", 50, "使用技能", None, None),
    ]
    item = parse_wb_tasks(tasks)
    assert item.state == STATE_TODO
    assert item.automatable is False
    assert item.manual_reason
    assert item.actionable is False


def test_wb_tasks_all_claimed_is_done():
    item = parse_wb_tasks([_wb_task("chat_5", "claimed", 100, "聊天", 5, 5)])
    assert item.state == STATE_DONE
    assert item.reward is None
    assert item.note == ""


def test_wb_tasks_empty_is_unavailable_not_done():
    item = parse_wb_tasks([])
    # 上游没给任务 ≠ 任务都做完了
    assert item.state == STATE_UNAVAILABLE
    assert item.state != STATE_DONE
    assert "没有返回任何任务" in item.note


# ---------- 连签里程 ----------


def test_wb_streak_reports_progress_and_items():
    item = parse_wb_streak(_wb_streak(days=4, cards=0))
    assert item.state == STATE_IN_PROGRESS
    assert item.progress_text == "4/7 天"
    # 连签链（礼包/补偿/补签/兑换/抽奖）本工具都能代做；只是今天没东西可拿。
    assert item.automatable is True
    assert item.actionable is False
    assert "补签卡 0/4 张" in item.note
    assert "距 7d 档还差 3 天" in item.note


def test_wb_streak_with_makeup_card_only_is_not_todo():
    """补签卡囤着不算待办：昨天没漏签时它不会被消耗，点灯会让号永远待做。

    回归点：以前 `card_balance > 0` 就标 todo，一键执行完「待做 N」不回落，
    因为执行只会得到一串「昨日没有漏签」的跳过。
    """
    item = parse_wb_streak(_wb_streak(days=4, cards=1))
    assert item.state == STATE_IN_PROGRESS
    assert item.automatable is True
    assert item.actionable is False
    assert "补签卡待用" in item.note


def test_wb_streak_with_claimable_tier_is_todo():
    item = parse_wb_streak(_wb_streak(days=7, cards=0, tier_status="claimable"))
    assert item.state == STATE_TODO
    assert item.actionable is True
    assert "可领档位：7d" in item.note


def test_wb_streak_tier_marked_claimable_but_days_short_is_not_todo():
    """状态写着「可领」但天数不够的档位不算待办 —— 执行侧本来就会跳过它。

    回归点：检测只读状态、执行还要求天数够，两者判据不一致时，这类号会永远
    显示「可执行」，每轮执行只得到一句「没有可兑换的档位」（一直有 N 项待做）。
    """
    item = parse_wb_streak(_wb_streak(days=4, tier_status="claimable"))
    assert item.state == STATE_IN_PROGRESS
    assert item.actionable is False
    assert "可领档位" not in item.note


def test_wb_streak_counts_lottery_chances():
    item = parse_wb_streak(_wb_streak(days=4), chances=3)
    assert item.state == STATE_TODO
    assert item.actionable is True
    assert "抽奖 3 次" in item.note


# ---------- Trae ----------


def test_trae_checkin_done_and_pending():
    done = parse_trae_checkin({"code": 0, "checked_in": True, "enable": True, "credits": 100})
    assert done.state == STATE_DONE
    assert done.reward == 100
    assert done.automatable is True

    pending = parse_trae_checkin(
        {"code": 0, "checked_in": False, "enable": True, "credits": 100, "extra_credits": 20}
    )
    assert pending.state == STATE_TODO
    assert pending.actionable is True
    assert "额外奖励 20" in pending.note


def test_trae_checkin_disabled_is_not_started():
    item = parse_trae_checkin({"code": 0, "checked_in": False, "enable": False, "credits": 0})
    assert item.state == STATE_NOT_STARTED
    assert item.actionable is False


def test_trae_checkin_ignores_did_checked_in():
    """`did_checked_in` 是「签过」，不是「今天签过」——不能拿它判今日完成。

    线上实测：账号昨日签过后 `did_checked_in` 一直是 true，若把它算进完成态，
    签到会被永久跳过，每天 100 积分再也拿不到。
    """
    item = parse_trae_checkin(
        {"code": 0, "checked_in": False, "did_checked_in": True, "enable": True, "credits": 100}
    )
    assert item.state == STATE_TODO
    assert item.actionable is True

    # 上游老响应完全没有 checked_in 字段时才退回 did_checked_in 兜底。
    legacy = parse_trae_checkin({"code": 0, "did_checked_in": True, "enable": True, "credits": 100})
    assert legacy.state == STATE_DONE


# ---------- 汇总 ----------


def test_summarize_separates_actionable_from_manual():
    from chaierww.domain.activities import AccountActivities

    account = AccountActivities(
        account_id="a1",
        display_name="甲",
        platform="workbuddy",
        scope="workbuddy-cn",
        detectable=True,
        items=(
            parse_wb_checkin(_wb_checkin(done=False)),
            parse_wb_tasks([_wb_task("x", "claimed", 100, "任务")]),
            parse_wb_streak(_wb_streak(days=3, cards=1)),
        ),
    )
    summary = summarize([account])
    assert summary["accounts"] == 1
    assert summary["detectable"] == 1
    # 只有签到是「现在能做」的；连签手里有补签卡但今天没东西可领 → 进行中
    assert summary["actionable"] == 1
    assert summary["inProgress"] == 1
    assert summary["done"] == 1
    assert summary["manual"] == 0


def test_activity_pulse_matches_summary_actionable():
    """速览与页面汇总必须对得上：同一份检测结果，两个数字不能各算一遍。"""
    from chaierww.domain.activities import AccountActivities, activity_pulse

    account = AccountActivities(
        account_id="a1",
        display_name="甲",
        platform="workbuddy",
        scope="workbuddy-cn",
        detectable=True,
        items=(
            parse_wb_checkin(_wb_checkin(done=False)),
            parse_wb_tasks([_wb_task("x", "claimed", 100, "任务")]),
        ),
    )
    blank = AccountActivities(
        account_id="a2",
        display_name="乙",
        platform="workbuddy",
        scope="workbuddy-cn",
        detectable=False,
        error="凭据不可读",
    )
    summary = summarize([account, blank])
    pulse = activity_pulse([account, blank])
    assert pulse["activityActionable"] == summary["actionable"] == 1
    assert pulse["activityActionableAccounts"] == 1
    assert pulse["activityDone"] == summary["done"] == 1
    # 不可查的号不进分母，和活动页展示一致
    assert pulse["activityTotal"] == 2


def test_summarize_briefs_matches_pool_card_counts():
    """号池卡片的活动余量与汇总口径一致，不再由前端另算一遍。"""
    from chaierww.domain.activities import AccountActivities, summarize_briefs

    account = AccountActivities(
        account_id="a1",
        display_name="甲",
        platform="workbuddy",
        scope="workbuddy-cn",
        detectable=True,
        items=(
            parse_wb_checkin(_wb_checkin(done=False)),
            parse_wb_tasks([_wb_task("x", "claimed", 100, "任务")]),
            parse_wb_streak(_wb_streak(days=3, cards=1)),
        ),
    )
    briefs = summarize_briefs([account])
    assert briefs["a1"] == {
        "total": 3,
        "done": 1,
        "automated": 2,
        "manual": 0,
        "states": ["auto", "done", "auto"],
    }


# ---------- 服务：检测 ----------


def test_detect_marks_envelope_account_undetectable(monkeypatch):
    _fake_calls(monkeypatch, status=(200, {"code": 0, "data": _wb_checkin()}, ""))
    service = ActivitiesService(_FakeRepo(_envelope_credential()))
    result = service.detect([_FakeAccount()])
    # 凭据解不开就不该发请求，也不该说「没有活动」
    assert result[0].detectable is False
    assert result[0].items == ()
    assert "accessToken" in (result[0].error or "")
    service.close()


def test_detect_without_credential_is_not_an_exception():
    service = ActivitiesService(_FakeRepo(None))
    result = service.detect([_FakeAccount()])
    assert result[0].detectable is False
    assert result[0].error == "没有可用凭据"
    service.close()


def test_detect_failure_shows_up_as_item_not_disappearing(monkeypatch):
    _fake_calls(monkeypatch, status=(200, {"code": 10001, "msg": "今天已签到"}, ""))
    service = ActivitiesService(_FakeRepo(_wb_credential()))
    result = service.detect([_FakeAccount()])
    assert result[0].detectable is True  # 任务/连签查到了
    checkin = next(item for item in result[0].items if item.key == "workbuddy.daily_checkin")
    # 签到接口失败 → 该项不可用，但仍在列表里（消失比报错更困惑）
    assert checkin.state == STATE_UNAVAILABLE
    assert checkin.note
    service.close()


def test_detect_caches_until_forced(monkeypatch):
    urls = _fake_calls(monkeypatch, status=(200, {"code": 0, "data": _wb_checkin()}, ""))
    service = ActivitiesService(_FakeRepo(_wb_credential()), ttl=600)
    service.detect([_FakeAccount()])
    first = len(urls)
    service.detect([_FakeAccount()])
    assert len(urls) == first  # 命中缓存，没有再打上游
    service.detect([_FakeAccount()], force=True)
    assert len(urls) == first * 2
    service.close()


# ---------- 服务：一键执行 ----------


def test_run_skips_already_checked_in_without_writing(monkeypatch):
    urls = _fake_calls(monkeypatch, status=(200, {"code": 0, "data": _wb_checkin(done=True)}, ""))
    repo = _FakeRepo(_wb_credential())
    service = ActivitiesService(repo)
    report = service.run([_FakeAccount()])
    item = report["results"][0]
    assert item["status"] == RESULT_SKIPPED
    assert item["message"] == "今日 +100"
    # 已签到 ⇒ 绝不能发写请求
    assert not any(url.endswith(mod.WB_CHECKIN_PATH) for url in urls)
    # 「今天已经做完了」要作为原因落库：健康中心据此把当天的失败结论收口。
    assert repo.runs[0]["reason"] == mod.REASON_DONE
    service.close()


def test_run_claims_when_pending(monkeypatch):
    _fake_calls(
        monkeypatch,
        status=(200, {"code": 0, "data": _wb_checkin(done=False)}, ""),
        claim=(200, {"code": 0, "data": {"today_credit": 100}}, ""),
    )
    service = ActivitiesService(_FakeRepo(_wb_credential()))
    report = service.run([_FakeAccount()])
    item = report["results"][0]
    assert item["status"] == RESULT_OK
    assert item["reward"] == 100
    # 额外活动（礼包/补偿/补签/兑换/抽奖/旅行/夜猫子/开学季）都是「跳过」，
    # 只让签到这一项计为成功。
    summary = report["summary"]
    assert summary["total"] == len(report["results"])
    assert summary["ok"] == 1
    assert summary["failed"] == 0
    service.close()


def test_run_skips_activities_already_ok_today_without_calls(monkeypatch):
    """同日同号已经成功过的项不再调用上游，流水里只留一条「已完成」。"""
    urls = _fake_calls(
        monkeypatch,
        status=(200, {"code": 0, "data": _wb_checkin(done=False)}, ""),
        claim=(200, {"code": 0, "data": {"today_credit": 100}}, ""),
    )
    repo = _FakeRepo(_wb_credential())
    account = _FakeAccount()
    repo.ok_keys[account.id] = {"workbuddy.daily_checkin", "workbuddy.streak"}
    service = ActivitiesService(repo)
    report = service.run([account])

    # 签到已被降噪：既没有状态查询，也没有签到写请求。
    assert not any(mod.WB_CHECKIN_STATUS_PATH in url for url in urls)
    assert not any(url.endswith(mod.WB_CHECKIN_PATH) for url in urls)
    checkin = next(
        item for item in report["results"] if item["key"] == "workbuddy.daily_checkin"
    )
    assert checkin["status"] == RESULT_SKIPPED
    assert checkin["reason"] == "done"
    assert checkin["message"] == mod.DONE_TODAY_MESSAGE
    service.close()


def test_run_does_not_dedupe_multi_claim_activities(monkeypatch):
    """派猫猫一天能领多次：即使今天成功过也要照常执行。"""
    urls = _fake_calls(
        monkeypatch,
        status=(200, {"code": 0, "data": _wb_checkin(done=True)}, ""),
    )
    repo = _FakeRepo(_wb_credential())
    account = _FakeAccount()
    repo.ok_keys[account.id] = {"workbuddy.travel"}
    service = ActivitiesService(repo)
    service.run([account], keys={"workbuddy.travel"})
    assert urls  # 豁免项仍然打了上游
    service.close()


def test_run_treats_already_checked_in_code_as_skipped(monkeypatch):
    _fake_calls(
        monkeypatch,
        status=(200, {"code": 0, "data": _wb_checkin(done=False)}, ""),
        claim=(400, {"code": 10001, "msg": "今天已签到，请明天再来"}, ""),
    )
    service = ActivitiesService(_FakeRepo(_wb_credential()))
    item = service.run([_FakeAccount()])["results"][0]
    # 上游说「已签到」不是失败，也不是成功——是跳过
    assert item["status"] == RESULT_SKIPPED
    assert "已签到" in item["message"]
    service.close()


def test_run_reports_claim_failure(monkeypatch):
    _fake_calls(
        monkeypatch,
        status=(200, {"code": 0, "data": _wb_checkin(done=False)}, ""),
        claim=(500, {"code": 500, "msg": "服务繁忙"}, ""),
    )
    service = ActivitiesService(_FakeRepo(_wb_credential()))
    item = service.run([_FakeAccount()])["results"][0]
    assert item["status"] == RESULT_FAILED
    assert "服务繁忙" in item["message"]
    service.close()


def test_run_skips_inactive_activity(monkeypatch):
    urls = _fake_calls(
        monkeypatch, status=(200, {"code": 0, "data": _wb_checkin(done=False, active=False)}, "")
    )
    service = ActivitiesService(_FakeRepo(_wb_credential()))
    item = service.run([_FakeAccount()])["results"][0]
    assert item["status"] == RESULT_SKIPPED
    assert "没有进行中的签到活动" in item["message"]
    assert not any(url.endswith(mod.WB_CHECKIN_PATH) for url in urls)
    service.close()


def test_run_on_trae_claims_after_status(monkeypatch):
    _fake_calls(
        monkeypatch,
        status=(200, {"code": 0, "checked_in": False, "enable": True, "credits": 100}, ""),
    )
    service = ActivitiesService(
        _FakeRepo({"format": "oauth-token", "accessToken": "jwt", "deviceId": "d", "host": ""})
    )
    item = service.run([_FakeAccount(scope="trae-cn")])["results"][0]
    assert item["status"] == RESULT_OK
    assert item["platform"] == "trae"
    assert item["reward"] == 100
    service.close()


def test_trae_claim_retries_on_busy(monkeypatch):
    """9074 是上游冷却式限流：立刻再打没用，退避重试一次就能过。"""
    trail = [
        (200, {"code": 9074, "message": "当前参与用户太多"}, ""),
        (200, {"code": 0, "message": "success"}, ""),
    ]
    urls: list[str] = []

    def fake(client, method, url, headers, body=None):  # noqa: ANN001, ARG001
        urls.append(url)
        if url.endswith(mod.TRAE_CHECKIN_STATUS_PATH):
            return 200, {"code": 0, "checked_in": False, "enable": True, "credits": 100}, ""
        if url.endswith(mod.TRAE_CHECKIN_CLAIM_PATH):
            return trail.pop(0)
        raise AssertionError(f"未预期的请求：{url}")

    monkeypatch.setattr(mod, "_call", fake)
    monkeypatch.setattr(mod.time, "sleep", lambda _seconds: None)

    service = ActivitiesService(
        _FakeRepo({"format": "oauth-token", "accessToken": "jwt", "deviceId": "d", "host": ""})
    )
    item = service.run([_FakeAccount(scope="trae-cn")])["results"][0]
    assert item["status"] == RESULT_OK
    assert sum(1 for url in urls if url.endswith(mod.TRAE_CHECKIN_CLAIM_PATH)) == 2
    service.close()


def test_trae_claim_device_taken_is_reported_as_failure(monkeypatch):
    """9095 是「这台设备今天的名额被别的账号占了」：本账号确实没签成，不能粉饰成功。"""
    _fake_calls(
        monkeypatch,
        status=(200, {"code": 0, "checked_in": False, "enable": True, "credits": 100}, ""),
        claim=(200, {"code": 9095, "message": "当前设备今日已经签到，请明日再来哦～"}, ""),
    )
    service = ActivitiesService(
        _FakeRepo({"format": "oauth-token", "accessToken": "jwt", "deviceId": "d", "host": ""})
    )
    item = service.run([_FakeAccount(scope="trae-cn")])["results"][0]
    assert item["status"] == RESULT_FAILED
    assert "设备" in item["message"]
    service.close()


def test_trae_checkin_uses_per_account_device_id(monkeypatch):
    """签到必须按账号派生设备号。

    多个号从同一个客户端导入时凭据里带着同一个 deviceId，上游「每设备每天一签」
    会把它们挤成只有一个能签（9095）。所以签到请求不能用凭据里的那个号。
    """
    seen: list[str] = []

    def fake(client, method, url, headers, body=None):  # noqa: ANN001, ARG001
        seen.append(headers["x-device-id"])
        if url.endswith(mod.TRAE_CHECKIN_STATUS_PATH):
            return 200, {"code": 0, "checked_in": False, "enable": True, "credits": 100}, ""
        if url.endswith(mod.TRAE_CHECKIN_CLAIM_PATH):
            return 200, {"code": 0, "message": "success"}, ""
        raise AssertionError(f"未预期的请求：{url}")

    monkeypatch.setattr(mod, "_call", fake)
    credential = {
        "format": "oauth-token",
        "accessToken": "jwt",
        "deviceId": "shared-device",
        "host": "",
    }
    service = ActivitiesService(_FakeRepo(credential))
    item = service.run([_FakeAccount(scope="trae-cn")])["results"][0]
    assert item["status"] == RESULT_OK
    assert seen and all(device != "shared-device" for device in seen)
    assert len(set(seen)) == 1
    service.close()


def test_run_invalidates_cache(monkeypatch):
    _fake_calls(monkeypatch, status=(200, {"code": 0, "data": _wb_checkin(done=True)}, ""))
    service = ActivitiesService(_FakeRepo(_wb_credential()), ttl=600)
    service.detect([_FakeAccount()])
    service.run([_FakeAccount()])
    # 执行过就必须让缓存失效，否则前端刷新看到的还是旧状态
    assert service._cache == {}
    service.close()


def test_run_refuses_concurrent_execution(monkeypatch):
    _fake_calls(monkeypatch, status=(200, {"code": 0, "data": _wb_checkin(done=True)}, ""))
    service = ActivitiesService(_FakeRepo(_wb_credential()))
    assert service._run_lock.acquire(blocking=False)
    try:
        with pytest.raises(ActivityBusyError):
            service.run([_FakeAccount()])
    finally:
        service._run_lock.release()
    service.close()


# ---------- 接口 ----------


@pytest.fixture
def client(tmp_path):
    app = create_app(Settings(home=tmp_path))
    with TestClient(app) as test_client:
        yield test_client


def _seed_account(client: TestClient) -> str:
    from chaierww.domain.switching import encode_payload

    created = client.app.state.repository.upsert(
        scope="workbuddy-cn",
        external_id="act-1",
        display_name="活动账号",
        credential=encode_payload(b'{"login": "fake"}'),
    )
    return created.account.id


def test_api_activities_returns_items_and_summary(client, monkeypatch):
    from chaierww.domain.activities import AccountActivities

    account_id = _seed_account(client)
    monkeypatch.setattr(
        client.app.state.activities,
        "detect",
        lambda accounts, force=False: [
            AccountActivities(
                account_id=account_id,
                display_name="活动账号",
                platform="workbuddy",
                scope="workbuddy-cn",
                detectable=True,
                items=(parse_wb_checkin(_wb_checkin(done=False)),),
            )
        ],
    )
    body = client.get("/api/activities").json()
    assert body["summary"]["actionable"] == 1
    activity = body["accounts"][0]["activities"][0]
    assert activity["state"] == STATE_TODO
    assert activity["automatable"] is True
    assert activity["key"] == "workbuddy.daily_checkin"
    # 侧栏「今日活动 / 待做」与活动页同一口径：执行完由前端直接回写，
    # 不会再出现「执行过了侧栏还挂着待做」。
    assert body["pulse"]["activityActionable"] == 1
    assert body["pulse"]["activityActionableAccounts"] == 1
    assert body["pulse"]["activityDone"] == 0
    assert body["pulse"]["activityTotal"] == 1


# ---------- 活动目录 ----------


def test_catalog_keys_match_parser_outputs():
    """目录 key 必须与解析器/额外活动输出的 key 一一对应，防止目录与检测漂移。"""
    parsed = {
        parse_wb_checkin(_wb_checkin(done=True)).key,
        parse_wb_tasks([{"task_code": "chat_5", "accept_status": "not_accepted"}]).key,
        parse_wb_streak({}).key,
        parse_trae_checkin({"checked_in": True}).key,
        # 由 wb_extras 检测、经 _extra_item 输出的四项
        "workbuddy.active_map",
        "workbuddy.travel",
        "workbuddy.black_cat",
        "workbuddy.school",
    }
    catalog = {entry["key"] for entry in mod.ACTIVITY_CATALOG}
    assert catalog == parsed
    assert len(catalog) == len(mod.ACTIVITY_CATALOG)  # 目录内不重复


def test_catalog_entries_have_required_fields():
    for entry in mod.ACTIVITY_CATALOG:
        assert entry["key"] and entry["platform"] and entry["title"]
        assert entry["group"] in (mod.GROUP_DAILY, mod.GROUP_SEASONAL)
        assert entry["description"] and entry["rewardHint"]
        assert isinstance(entry["automatable"], bool)


def test_api_activities_catalog_is_static_no_network(client, monkeypatch):
    """目录接口零网络：把上游调用打桩成「一打就炸」，它也必须正常返回。"""

    def boom(*args, **kwargs):  # noqa: ANN002, ANN003
        raise AssertionError("目录接口不该访问上游")

    monkeypatch.setattr(mod, "_call", boom)
    body = client.get("/api/activities/catalog").json()
    keys = [entry["key"] for entry in body["entries"]]
    assert keys == [entry["key"] for entry in mod.available_catalog()]
    assert "workbuddy.daily_checkin" in keys


def test_api_activities_run_returns_report(client, monkeypatch):
    _seed_account(client)
    monkeypatch.setattr(
        client.app.state.activities,
        "run",
        lambda accounts, keys=None: {
            "results": [
                {
                    "accountId": accounts[0].id,
                    "displayName": accounts[0].display_name,
                    "platform": "workbuddy",
                    "key": "workbuddy.daily_checkin",
                    "title": "每日签到",
                    "status": RESULT_OK,
                    "message": "签到成功 +100",
                    "reward": 100.0,
                }
            ],
            "summary": {"total": 1, "ok": 1, "skipped": 0, "failed": 0},
        },
    )
    response = client.post("/api/activities/run", json={})
    assert response.status_code == 200
    body = response.json()
    assert body["summary"]["ok"] == 1
    assert body["results"][0]["status"] == RESULT_OK


def test_api_activities_run_scope_filter(client, monkeypatch):
    _seed_account(client)
    seen: list[list[str]] = []

    def fake_run(accounts, keys=None):  # noqa: ANN001
        seen.append([account.id for account in accounts])
        return {"results": [], "summary": {"total": 0, "ok": 0, "skipped": 0, "failed": 0}}

    monkeypatch.setattr(client.app.state.activities, "run", fake_run)
    client.post("/api/activities/run", json={"accountIds": ["不存在的 id"]})
    assert seen[-1] == []


# ---------- 服务：派猫猫旅行按阶段执行 ----------


def _travel_only_calls(monkeypatch, *, state: str) -> list[tuple[str, str]]:
    """只认旅行四个端点的传输层；返回 (method, path) 记录用于断言。"""
    seen: list[tuple[str, str]] = []

    def fake(client, method, url, headers, body=None):  # noqa: ANN001, ARG001
        # origin 由凭据的 domain 推出来（也可能被换成 codebuddy.cn），只认路径。
        _, _, tail = url.partition(extras.TRAVEL_PREFIX)
        path = extras.TRAVEL_PREFIX + tail
        seen.append((method, path))
        if path == extras.TRAVEL_PREFIX + "/config":
            return (
                200,
                {"code": 0, "data": {"enabled": True, "locations": [{"id": "l1", "name": "西湖"}]}},
                "",
            )
        if path == extras.TRAVEL_PREFIX + "/status":
            return 200, {"code": 0, "data": {"state": state, "record_id": 9}}, ""
        if path == extras.TRAVEL_PREFIX + "/depart":
            return 200, {"code": 0, "data": {}}, ""
        if path == extras.TRAVEL_PREFIX + "/claim":
            return 200, {"code": 0, "data": {"reward_credit": 30}}, ""
        raise AssertionError(f"未预期的请求：{method} {url}")

    monkeypatch.setattr(mod, "_call", fake)
    return seen


def _posted_paths(seen: list[tuple[str, str]]) -> list[str]:
    return [path for method, path in seen if method == "POST"]


def test_run_travel_stage_depart_does_not_touch_claim(monkeypatch):
    """计划任务里「派出」只该发一次写请求，不能顺手把领奖也做了。"""
    seen = _travel_only_calls(monkeypatch, state="idle")
    service = ActivitiesService(_FakeRepo(_wb_credential()))
    body = service.run_travel_stage([_FakeAccount()], stage="depart")

    result = body["results"][0]
    assert result["status"] == RESULT_OK
    assert result["key"] == "workbuddy.travel"
    assert _posted_paths(seen) == [extras.TRAVEL_PREFIX + "/depart"]
    assert body["summary"]["ok"] == 1
    service.close()


def test_run_travel_stage_claim_does_not_touch_depart(monkeypatch):
    seen = _travel_only_calls(monkeypatch, state="arrived")
    service = ActivitiesService(_FakeRepo(_wb_credential()))
    body = service.run_travel_stage([_FakeAccount()], stage="claim")

    result = body["results"][0]
    assert result["status"] == RESULT_OK
    assert result["reward"] == 30
    assert _posted_paths(seen) == [extras.TRAVEL_PREFIX + "/claim"]
    service.close()


def test_run_travel_stage_claim_mid_flight_is_skipped_with_reason(monkeypatch):
    _travel_only_calls(monkeypatch, state="traveling")
    service = ActivitiesService(_FakeRepo(_wb_credential()))
    body = service.run_travel_stage([_FakeAccount()], stage="claim")

    result = body["results"][0]
    assert result["status"] == RESULT_SKIPPED
    assert "路上" in result["message"]
    service.close()


def test_detect_travel_mid_flight_is_automatable():
    """猫在路上仍是「本工具能代做」：以前漏标 automatable，卡片会写成「需手动」。"""

    def call(method, url, headers, body=None):  # noqa: ANN001, ANN202
        if url.endswith("/travel/config"):
            return 200, {"code": 0, "data": {"enabled": True, "locations": []}}
        if url.endswith("/travel/status"):
            return 200, {
                "code": 0,
                "data": {"state": "traveling", "location": {"name": "京都"}},
            }
        raise AssertionError(url)

    extra = extras.detect_travel(call, "https://api.example", {})
    assert extra.state == STATE_IN_PROGRESS
    assert extra.automatable is True
    assert "京都" in extra.note


def test_detect_black_cat_absent_reports_not_open_instead_of_silent():
    """任务列表里没有夜猫子时也要给结论：静默不占位会让卡片显示成「未检测」。"""
    extra = extras.detect_black_cat(
        [{"task_code": "chat_5", "accept_status": "not_accepted"}]
    )
    assert extra.state == STATE_NOT_STARTED
    assert extra.automatable is False
    assert "未开放" in extra.note


def test_run_travel_stage_ignores_non_workbuddy_accounts(monkeypatch):
    """派猫猫是 WorkBuddy 专属活动，Trae 账号不该被记成「失败」。"""

    def boom(*args, **kwargs):  # noqa: ANN002, ANN003
        raise AssertionError("非 WorkBuddy 账号不该发请求")

    monkeypatch.setattr(mod, "_call", boom)
    service = ActivitiesService(
        _FakeRepo({"format": "oauth-token", "accessToken": "jwt", "deviceId": "d", "host": ""})
    )
    body = service.run_travel_stage([_FakeAccount(scope="trae-cn")], stage="depart")

    assert body["results"] == []
    assert body["summary"]["total"] == 0
    service.close()


def test_run_travel_stage_invalidates_cache(monkeypatch):
    _travel_only_calls(monkeypatch, state="idle")
    service = ActivitiesService(_FakeRepo(_wb_credential()), ttl=600)
    service._cache = {"stale": object()}
    service.run_travel_stage([_FakeAccount()], stage="depart")
    assert service._cache == {}
    service.close()


# ---------- 失败重试（只重试值得重试的号） ----------


def _sequence_calls(monkeypatch, statuses: list[tuple]) -> list[str]:
    """按顺序吐出 status 响应；claim 一律成功。返回被访问的 URL 列表。"""
    urls: list[str] = []
    queue = list(statuses)

    def fake(client, method, url, headers, body=None):  # noqa: ANN001, ARG001
        urls.append(url)
        if url.endswith(mod.WB_CHECKIN_STATUS_PATH):
            return queue.pop(0)
        if url.endswith(mod.WB_CHECKIN_PATH):
            return 200, {"code": 0, "data": {"today_credit": 5}}, ""
        raise AssertionError(f"未预期的请求：{url}")

    monkeypatch.setattr(mod, "_call", fake)
    monkeypatch.setattr(mod.time, "sleep", lambda _seconds: None)
    return urls


def test_run_retries_only_retryable_failures_and_merges_rows(monkeypatch):
    """首轮 5xx → 退避后只重试这个号；重试轮的结论顶替首轮，仍是一行。"""
    urls = _sequence_calls(
        monkeypatch,
        [
            (503, None, "HTTP 503"),
            (200, {"code": 0, "data": _wb_checkin(done=False, active=True)}, ""),
        ],
    )
    service = ActivitiesService(_FakeRepo(_wb_credential()))
    body = service.run([_FakeAccount()], include_growth=False, retry_failed=True)

    assert body["summary"]["retried"] == 1
    assert body["summary"]["retryOk"] == 1
    assert body["summary"]["failed"] == 0
    assert len(body["results"]) == 1
    result = body["results"][0]
    assert result["status"] == RESULT_OK
    assert result["attempt"] == 2
    assert sum(1 for url in urls if url.endswith(mod.WB_CHECKIN_STATUS_PATH)) == 2
    service.close()


def test_run_does_not_retry_auth_failures(monkeypatch):
    """401 是「登录失效」，重试只会再失败一次 —— 首轮就该停。"""
    urls = _sequence_calls(monkeypatch, [(401, {"code": 401, "msg": "unauthorized"}, "")])
    service = ActivitiesService(_FakeRepo(_wb_credential()))
    body = service.run([_FakeAccount()], include_growth=False, retry_failed=True)

    assert body["summary"]["retried"] == 0
    assert body["summary"]["retryOk"] == 0
    assert body["summary"]["failed"] == 1
    assert body["results"][0]["retryable"] is False
    assert body["results"][0]["attempt"] == 1
    assert len(urls) == 1
    service.close()


def test_run_retry_flag_off_keeps_single_attempt(monkeypatch):
    """默认不重试：同一份 5xx 响应只发一次请求。"""
    urls = _sequence_calls(monkeypatch, [(503, None, "HTTP 503")])
    service = ActivitiesService(_FakeRepo(_wb_credential()))
    body = service.run([_FakeAccount()], include_growth=False)

    assert body["summary"]["retried"] == 0
    assert body["results"][0]["retryable"] is True
    assert len(urls) == 1
    service.close()


def test_401_records_failed_run_without_condemning_account(monkeypatch):
    """活动遇 401：本轮算失败并落执行流水，但单次 401 不直接改凭据状态。"""
    _sequence_calls(monkeypatch, [(401, {"code": 401, "msg": "unauthorized"}, "")])
    repo = _FakeRepo(_wb_credential())
    service = ActivitiesService(repo)
    body = service.run([_FakeAccount()], include_growth=False)

    assert body["results"][0]["status"] == RESULT_FAILED
    assert repo.states == {}
    assert len(repo.runs) == 1
    assert repo.runs[0]["status"] == RESULT_FAILED
    service.close()


def test_401_with_valid_probe_keeps_credential(monkeypatch):
    """401 先复检：复检有效就保持原状，不再一次 401 就把号标成需重登。"""
    _sequence_calls(monkeypatch, [(401, {"code": 401, "msg": "unauthorized"}, "")])
    repo = _FakeRepo(_wb_credential())
    lifecycle = _StubLifecycle("valid")
    service = ActivitiesService(repo, lifecycle=lifecycle)
    body = service.run([_FakeAccount()], include_growth=False)

    assert body["results"][0]["status"] == RESULT_FAILED
    assert lifecycle.calls == 1
    # 检测/活动没有判死权：复检必须是只读的（apply=False），状态由凭据巡检改。
    assert lifecycle.apply_flags == [False]
    assert repo.states == {}
    service.close()


def test_401_with_invalid_probe_does_not_condemn_from_activity_path(monkeypatch):
    """整池同时 401 是上游风控（一小时后照样 200）：活动路径不许据此把号打红。"""
    _sequence_calls(monkeypatch, [(401, {"code": 401, "msg": "unauthorized"}, "")])
    repo = _FakeRepo(_wb_credential())
    lifecycle = _StubLifecycle("invalid")
    service = ActivitiesService(repo, lifecycle=lifecycle)
    body = service.run([_FakeAccount()], include_growth=False)

    assert body["results"][0]["status"] == RESULT_FAILED
    assert lifecycle.apply_flags == [False]
    assert repo.states == {}
    service.close()


def test_401_without_lifecycle_does_not_condemn_account(monkeypatch):
    """没装配复检服务时也不许一次 401 判死：宁可留给下一次验活定性。"""
    _sequence_calls(monkeypatch, [(401, {"code": 401, "msg": "unauthorized"}, "")])
    repo = _FakeRepo(_wb_credential())
    service = ActivitiesService(repo)
    service.run([_FakeAccount()], include_growth=False)

    assert repo.states == {}
    service.close()


def test_waf_10085_does_not_change_credential_state(monkeypatch):
    """WAF 指纹拦截不是令牌失效：一次网关抖动不能把好号标成需重登。"""
    _sequence_calls(monkeypatch, [(403, {"code": 10085, "msg": "blocked"}, "")])
    repo = _FakeRepo(_wb_credential())
    service = ActivitiesService(repo)
    service.run([_FakeAccount()], include_growth=False)

    assert repo.states == {}
    service.close()


def test_relogin_account_is_skipped_before_hitting_upstream(monkeypatch):
    """预检：已确认失效的号不发任何请求，直接列为待人工处理。"""
    urls = _sequence_calls(monkeypatch, [])
    service = ActivitiesService(_FakeRepo(_wb_credential()))
    account = _FakeAccount(state="relogin_required")
    body = service.run([account], include_growth=False)

    assert body["results"][0]["status"] == RESULT_SKIPPED
    assert "重新扫码登录" in body["results"][0]["message"]
    assert urls == []
    service.close()


# ---------- 结果分级：把「跳过」拆成四种真实含义 ----------


def test_classify_skip_distinguishes_done_from_unknown():
    assert mod.classify_skip("今天已签到") == mod.REASON_DONE
    assert mod.classify_skip("今日已领取") == mod.REASON_DONE
    assert mod.classify_skip("没有可自动执行的成长任务") == mod.REASON_UPSTREAM
    assert mod.classify_skip("不在 23:00–08:00 窗口") == mod.REASON_UPSTREAM
    assert mod.classify_skip("登录已失效，请重新登录") == mod.REASON_PREREQ
    assert mod.classify_skip("没有补签卡") == mod.REASON_PREREQ
    assert mod.classify_skip("热力图读取失败，本轮不做判断") == mod.REASON_DETECT
    # 没匹配上就诚实落 other，绝不把未知说成做完。
    assert mod.classify_skip("某种从未见过的跳过文案") == mod.REASON_OTHER
    assert mod.classify_skip("") == mod.REASON_OTHER


def test_summary_splits_skip_reasons_and_counts_retryable():
    def _row(status: str, message: str, *, retryable: bool = False):
        return mod.RunResult(
            account_id="a",
            display_name="账号甲",
            platform="workbuddy",
            key="workbuddy.daily_checkin",
            title="每日签到",
            status=status,
            message=message,
            retryable=retryable,
            reason=mod.classify_skip(message) if status == RESULT_SKIPPED else "",
        )

    summary = mod._summarize_results(
        [
            _row(RESULT_OK, "签到成功"),
            _row(RESULT_SKIPPED, "今天已签到"),
            _row(RESULT_SKIPPED, "没有可自动执行的成长任务"),
            _row(RESULT_SKIPPED, "登录已失效"),
            _row(RESULT_SKIPPED, "接口读不到状态"),
            _row(RESULT_FAILED, "上游 502", retryable=True),
        ]
    )

    assert summary["total"] == 6
    assert summary["ok"] == 1
    assert summary["failed"] == 1
    assert summary["retryable"] == 1
    assert summary["skipped"] == 4
    assert summary["skip.done"] == 1
    assert summary["skip.upstream"] == 1
    assert summary["skip.prereq"] == 1
    assert summary["skip.detect"] == 1
    assert summary["skip.other"] == 0


class _FakeResponse:
    def __init__(self, status_code: int, payload: Any = None) -> None:
        self.status_code = status_code
        self._payload = payload

    def json(self) -> Any:
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class _SequencedClient:
    def __init__(self, responses: list[_FakeResponse]) -> None:
        self._responses = list(responses)
        self.calls = 0

    def request(self, *_args: Any, **_kwargs: Any) -> _FakeResponse:
        self.calls += 1
        return self._responses.pop(0)


def test_gateway_444_is_retryable_and_explained(monkeypatch):
    """网关直接断开/限流是瞬时的：原地重试一次，仍失败时给出能看懂的原因。"""
    monkeypatch.setattr(mod.time, "sleep", lambda _seconds: None)

    assert mod._retryable_status(444) is True
    assert mod._retryable_status(429) is True
    assert mod._retryable_status(503) is True
    assert mod._retryable_status(401) is False
    assert mod._retryable_status(400) is False

    recovered = _SequencedClient([_FakeResponse(444), _FakeResponse(200, {"ok": 1})])
    status, payload, error = mod._call(recovered, "GET", "https://example.test/x", {})
    assert recovered.calls == 2
    assert (status, payload, error) == (200, {"ok": 1}, "")

    still_blocked = _SequencedClient([_FakeResponse(444), _FakeResponse(444)])
    status, payload, error = mod._call(still_blocked, "GET", "https://example.test/x", {})
    assert status == 444
    assert payload is None
    assert "HTTP 444" in error and "限流" in error


class _FlakyClient:
    """先抛网络异常、之后正常返回：验证连接层瞬断会原地重试一次。"""

    def __init__(self, errors: list[Exception], response: _FakeResponse) -> None:
        self._errors = list(errors)
        self._response = response
        self.calls = 0

    def request(self, *_args: Any, **_kwargs: Any) -> _FakeResponse:
        self.calls += 1
        if self._errors:
            raise self._errors.pop(0)
        return self._response


def test_dns_blip_is_retried_once_and_explained(monkeypatch):
    """DNS 抖动会自愈：原图重试一次；仍失败时给中文原因，不甩 errno 原文。"""
    monkeypatch.setattr(mod.time, "sleep", lambda _seconds: None)

    recovered = _FlakyClient(
        [httpx.ConnectError("[Errno 11004] getaddrinfo failed")],
        _FakeResponse(200, {"ok": 1}),
    )
    status, payload, error = mod._call(recovered, "GET", "https://example.test/x", {})
    assert recovered.calls == 2
    assert (status, payload, error) == (200, {"ok": 1}, "")

    broken = _FlakyClient(
        [
            httpx.ConnectError("[Errno 11004] getaddrinfo failed"),
            httpx.ConnectError("[Errno 11004] getaddrinfo failed"),
        ],
        _FakeResponse(200, {"ok": 1}),
    )
    status, payload, error = mod._call(broken, "GET", "https://example.test/x", {})
    assert status == 0
    assert payload is None
    assert "域名解析失败" in error
    assert "11004" not in error


def test_read_timeout_is_not_retried(monkeypatch):
    """读超时不重试：上游慢的时候再等一次只会把失败时间翻倍。"""
    monkeypatch.setattr(mod.time, "sleep", lambda _seconds: None)
    client = _FlakyClient(
        [httpx.ReadTimeout("The read operation timed out")],
        _FakeResponse(200, {"ok": 1}),
    )
    status, _payload, error = mod._call(client, "GET", "https://example.test/x", {})
    assert client.calls == 1
    assert status == 0
    assert "连接超时" in error
