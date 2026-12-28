from __future__ import annotations

from datetime import UTC, datetime, timedelta

from chaierww.domain.ops_summary import (
    OpsSummary,
    activity_today_counts,
    credential_expiry_buckets,
    database_bytes,
    log_errors,
)

NOW = datetime(2026, 12, 28, 9, 0, tzinfo=UTC)


def test_credential_expiry_buckets_splits_by_window():
    expiries = [
        (NOW - timedelta(hours=1)).isoformat(),
        (NOW + timedelta(hours=3)).isoformat(),
        (NOW + timedelta(hours=36)).isoformat(),
        (NOW + timedelta(days=4)).isoformat(),
        (NOW + timedelta(days=30)).isoformat(),
        None,
        "not-a-date",
    ]
    buckets = credential_expiry_buckets(expiries, now=NOW)
    assert buckets == {
        "total": 7,
        "expired": 1,
        "in24h": 1,
        "in72h": 1,
        "in7d": 1,
        "later": 1,
        "unknown": 2,
    }


def test_credential_expiry_buckets_treats_naive_time_as_utc():
    buckets = credential_expiry_buckets(["2026-12-28T10:00:00"], now=NOW)
    assert buckets["in24h"] == 1


def test_activity_today_counts_keeps_latest_row_per_item():
    rows = [
        {"account_id": "a1", "activity_key": "k1", "status": "ok"},
        {"account_id": "a1", "activity_key": "k1", "status": "failed"},
        {"account_id": "a1", "activity_key": "k2", "status": "failed"},
        {"account_id": "a2", "activity_key": "k1", "status": "skipped"},
        {"account_id": "a2", "activity_key": "k2", "status": "mystery"},
    ]
    counts = activity_today_counts(rows)
    assert counts == {"ok": 1, "failed": 1, "skipped": 1, "unknown": 1, "items": 4}


def test_database_bytes_returns_none_when_missing(tmp_path):
    assert database_bytes(tmp_path / "nope.db") is None
    target = tmp_path / "chaierww.db"
    target.write_bytes(b"x" * 12)
    assert database_bytes(target) == 12


def test_log_errors_counts_only_error_levels(tmp_path):
    log = tmp_path / "chaierww.log"
    log.write_text(
        "2026-12-28 09:00:01 INFO    chaierww 启动\n"
        "2026-12-28 09:00:02 WARNING chaierww 慢\n"
        "2026-12-28 09:00:03 ERROR   chaierww 失败\n"
        "2026-12-28 09:00:04 CRITICAL chaierww 挂了\n",
        encoding="utf-8",
    )
    result = log_errors(tmp_path)
    assert result is not None
    assert result["errors"] == 2
    assert result["warnings"] == 1
    assert result["file"] == "chaierww.log"


def test_log_errors_returns_none_without_log_dir(tmp_path):
    assert log_errors(tmp_path / "missing") is None


def test_ops_summary_marks_only_the_failed_block():
    def boom() -> dict[str, object]:
        raise RuntimeError("上游没应答")

    summary = OpsSummary(
        schedules=lambda: {"total": 2},
        credentials=boom,
        pool=lambda: {"healthy": 3},
        activities=lambda: {"ok": 1},
        gateway=lambda: {"requests": 0, "successRate": None},
        storage=lambda: {"dbBytes": 10},
        now=lambda: NOW,
    ).build()
    assert summary["credentials"] is None
    assert summary["unavailable"] == ["credentials"]
    # 其它块照常返回，不被失败块连坐
    assert summary["pool"] == {"healthy": 3}
    assert summary["gateway"] == {"requests": 0, "successRate": None}
    assert summary["generatedAt"].startswith("2026-12-28T09:00:00")


def test_ops_summary_endpoint_returns_every_block(tmp_path):
    """接口层：空号池也能取齐六块，且不把「没有数据」写成 0。"""
    from fastapi.testclient import TestClient

    from chaierww.config import Settings
    from chaierww.main import create_app

    app = create_app(Settings(home=tmp_path))
    with TestClient(app) as client:
        client.app.state.scheduler.stop()
        response = client.get("/api/ops/summary")

    assert response.status_code == 200
    payload = response.json()
    assert payload["unavailable"] == []
    for key in ("schedules", "credentials", "pool", "activities", "gateway", "storage"):
        assert key in payload
    assert payload["pool"]["accounts"] == 0
    assert payload["credentials"]["total"] == 0
    assert payload["activities"]["items"] == 0
    # 一次请求都没有时网关成功率是「未知」，不是 0
    assert payload["gateway"]["successRate"] is None
