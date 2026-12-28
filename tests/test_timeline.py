from __future__ import annotations

from chaierww.domain.timeline import (
    ACTION_OPEN_HEALTH,
    ACTION_RENEW,
    ACTION_RERUN,
    build_timeline,
    scrub,
)

ACCOUNT = "a-1"


def _probe(at: str, status: str = "refreshed", detail: str = "") -> dict[str, object]:
    return {"at": at, "status": status, "code": "", "detail": detail, "refreshed": True}


def _activity(at: str, status: str = "ok", key: str = "wb_checkin") -> dict[str, object]:
    return {
        "id": f"run-{at}",
        "key": key,
        "day": at[:10],
        "attempt": 1,
        "status": status,
        "message": "",
        "reward": 10,
        "at": at,
    }


def _health(at: str, state: str = "open") -> dict[str, object]:
    return {
        "id": f"ev-{at}",
        "title": "凭据将过期",
        "detail": "还有 2 小时到期",
        "severity": "warn",
        "state": state,
        "lastSeenAt": at,
    }


def _switch(at: str, *, source: str = "", target: str = ACCOUNT) -> dict[str, object]:
    return {
        "id": f"job-{at}",
        "scope": "workbuddy-cn",
        "sourceAccountId": source,
        "targetAccountId": target,
        "state": "succeeded",
        "failedStep": "",
        "error": "",
        "startedAt": at,
    }


def test_merges_four_kinds_newest_first() -> None:
    report = build_timeline(
        probes=[_probe("2026-12-01T08:00:00+00:00")],
        switches=[_switch("2026-12-03T08:00:00+00:00")],
        activities=[_activity("2026-12-04T08:00:00+00:00", status="failed")],
        health=[_health("2026-12-02T08:00:00+00:00")],
        account_id=ACCOUNT,
    )

    assert [item["kind"] for item in report["items"]] == [
        "activity",
        "switch",
        "health",
        "probe",
    ]
    assert report["counts"] == {"probe": 1, "switch": 1, "activity": 1, "health": 1}
    assert report["nextBefore"] is None


def test_before_cursor_returns_only_older_items() -> None:
    entries = [_activity(f"2026-12-0{day}T08:00:00+00:00") for day in range(2, 8)]
    first = build_timeline(
        probes=[], switches=[], activities=entries, health=[], limit=3
    )
    assert first["nextBefore"] == first["items"][-1]["at"]

    second = build_timeline(
        probes=[],
        switches=[],
        activities=entries,
        health=[],
        limit=3,
        before=first["nextBefore"],
    )
    first_ids = {item["id"] for item in first["items"]}
    assert second["items"], "第二页不该是空的"
    assert not first_ids & {item["id"] for item in second["items"]}
    assert all(item["at"] < first["nextBefore"] for item in second["items"])


def test_rows_without_timestamp_are_dropped() -> None:
    report = build_timeline(
        probes=[_probe("")],
        switches=[],
        activities=[_activity("2026-12-04T08:00:00+00:00")],
        health=[],
    )
    assert len(report["items"]) == 1


def test_failed_activity_offers_rerun_only() -> None:
    report = build_timeline(
        probes=[],
        switches=[],
        activities=[
            _activity("2026-12-04T08:00:00+00:00", status="failed"),
            _activity("2026-12-03T08:00:00+00:00", status="ok"),
        ],
        health=[],
    )
    failed, ok = report["items"]
    assert failed["action"] == ACTION_RERUN
    assert failed["payload"]["key"] == "wb_checkin"
    assert ok["action"] == ""


def test_probe_failure_offers_renew_and_health_offers_open() -> None:
    report = build_timeline(
        probes=[_probe("2026-12-02T08:00:00+00:00", status="relogin_required")],
        switches=[],
        activities=[],
        health=[
            _health("2026-12-01T08:00:00+00:00"),
            _health("2026-11-30T08:00:00+00:00", state="resolved"),
        ],
    )
    probe, open_event, resolved = report["items"]
    assert probe["action"] == ACTION_RENEW
    assert probe["tone"] == "bad"
    assert open_event["action"] == ACTION_OPEN_HEALTH
    assert resolved["action"] == ""


def test_switch_direction_depends_on_which_side_the_account_is() -> None:
    report = build_timeline(
        probes=[],
        switches=[
            _switch("2026-12-02T08:00:00+00:00", target=ACCOUNT),
            _switch("2026-12-01T08:00:00+00:00", source=ACCOUNT, target="a-2"),
        ],
        activities=[],
        health=[],
        account_id=ACCOUNT,
    )
    inbound, outbound = report["items"]
    assert inbound["payload"]["direction"] == "in"
    assert "切入" in inbound["title"]
    assert outbound["payload"]["direction"] == "out"
    assert "切出" in outbound["title"]


def test_scrub_masks_token_like_fragments_and_truncates() -> None:
    masked = scrub("GET /x?access_token=abc123&page=1 失败")
    assert "abc123" not in masked
    assert "access_token=***" in masked
    assert masked.endswith("失败")

    long_text = "上游报错" * 100
    assert len(scrub(long_text)) <= 160
    assert scrub(long_text).endswith("…")


def test_page_never_exceeds_limit() -> None:
    entries = [_activity(f"2026-12-01T08:00:{second:02d}+00:00") for second in range(10)]
    report = build_timeline(
        probes=[], switches=[], activities=entries, health=[], limit=999
    )
    assert report["counts"]["activity"] == 10
    assert report["limit"] == 200
