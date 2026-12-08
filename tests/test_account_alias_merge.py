"""导入时按账号别名合并重复条目。

背景：平台账号融合（Trae 的 ``uidFusionInfo``）后同一个号会换 uid，
去重键 ``(scope, external_id)`` 拦不住，号池里就多出一条「同一个号、两个名字」。
"""

from __future__ import annotations

import base64
import json

import pytest
from fastapi.testclient import TestClient

from chaierww.config import Settings
from chaierww.domain.accounts.repository import AccountRepository
from chaierww.domain.accounts.service import AccountService
from chaierww.infra.db import open_database
from chaierww.infra.secrets import InMemoryBox
from chaierww.main import create_app

SCOPE = "workbuddy-cn"
TRAE = "trae-cn"
OLD_UID = "4333616726547035"
NEW_UID = "2997728746931690"


@pytest.fixture
def repo(tmp_path):
    conn = open_database(tmp_path / "test.db")
    yield AccountRepository(conn, InMemoryBox())
    conn.close()


@pytest.fixture
def service(repo):
    return AccountService(repo)


def _upsert(repo: AccountRepository, external_id: str, name: str):
    return repo.upsert(
        scope=SCOPE,
        external_id=external_id,
        display_name=name,
        credential={"access_token": "tok-secret"},
    ).account


def test_alias_hit_merges_old_entry_into_imported(repo, service):
    old = _upsert(repo, OLD_UID, "😈👿")
    repo.update_note(old.id, "大号")
    repo.update_group(old.id, "主力")
    fresh = _upsert(repo, NEW_UID, "wow")

    merged = service.merge_alias_duplicates(SCOPE, fresh.external_id, (NEW_UID, OLD_UID))

    assert [item.external_id for item in merged] == [OLD_UID]
    assert len(merged) == 1

    alive = service.list_active(SCOPE)
    assert [item.external_id for item in alive] == [NEW_UID]
    survivor = alive[0]
    # 显示名以本次导入为准，备注 / 分组是用户写的，不能因合并丢掉。
    assert survivor.display_name == "wow"
    assert survivor.note == "大号"
    assert survivor.group_name == "主力"

    # 旧条目进回收站，仍可找回。
    assert [item.external_id for item in service.list_recycle_bin(SCOPE)] == [OLD_UID]


def test_no_aliases_keeps_every_row(repo, service):
    _upsert(repo, OLD_UID, "😈👿")
    fresh = _upsert(repo, NEW_UID, "wow")

    assert service.merge_alias_duplicates(SCOPE, fresh.external_id, ()) == []
    assert len(service.list_active(SCOPE)) == 2


def test_aliases_without_hit_change_nothing(repo, service):
    fresh = _upsert(repo, NEW_UID, "wow")

    assert service.merge_alias_duplicates(SCOPE, fresh.external_id, (NEW_UID, "999999")) == []
    assert len(service.list_active(SCOPE)) == 1


def test_only_alias_equal_to_self_is_ignored(repo, service):
    fresh = _upsert(repo, NEW_UID, "wow")

    assert service.merge_alias_duplicates(SCOPE, fresh.external_id, (NEW_UID,)) == []
    assert len(service.list_active(SCOPE)) == 1


def test_row_already_in_trash_is_not_merged_twice(repo, service):
    old = _upsert(repo, OLD_UID, "😈👿")
    repo.soft_delete(old.id)
    fresh = _upsert(repo, NEW_UID, "wow")

    assert service.merge_alias_duplicates(SCOPE, fresh.external_id, (OLD_UID,)) == []
    assert [item.external_id for item in service.list_recycle_bin(SCOPE)] == [OLD_UID]


def test_merge_carries_over_more_recent_usage(repo, service):
    """旧条目刚被用过时，合并后不能看起来「从没用过」，否则轮转会立刻再切它一次。"""
    old = _upsert(repo, OLD_UID, "😈👿")
    repo.touch_last_used(old.id, "2026-12-08T02:00:00+00:00")
    fresh = _upsert(repo, NEW_UID, "wow")
    repo.touch_last_used(fresh.id, "2026-11-01T02:00:00+00:00")

    service.merge_alias_duplicates(SCOPE, fresh.external_id, (OLD_UID,))

    assert service.list_active(SCOPE)[0].last_used_at == "2026-12-08T02:00:00+00:00"


def test_merge_does_not_roll_back_newer_usage(repo, service):
    old = _upsert(repo, OLD_UID, "😈👿")
    repo.touch_last_used(old.id, "2026-11-01T02:00:00+00:00")
    fresh = _upsert(repo, NEW_UID, "wow")
    repo.touch_last_used(fresh.id, "2026-12-08T02:00:00+00:00")

    service.merge_alias_duplicates(SCOPE, fresh.external_id, (OLD_UID,))

    assert service.list_active(SCOPE)[0].last_used_at == "2026-12-08T02:00:00+00:00"


def test_merge_moves_activity_runs_to_survivor(repo, service):
    """活动流水要跟着号走，不能让收益 / 成效历史留在回收站里消失。"""
    old = _upsert(repo, OLD_UID, "😈👿")
    repo.record_activity_runs(
        [
            {
                "accountId": old.id,
                "key": "checkin",
                "day": "2026-12-07",
                "status": "ok",
                "reward": 1.5,
            }
        ]
    )
    fresh = _upsert(repo, NEW_UID, "wow")

    service.merge_alias_duplicates(SCOPE, fresh.external_id, (OLD_UID,))

    rows = repo.activity_runs("2026-12-01")
    assert [row["accountId"] for row in rows] == [fresh.id]


# ---------- 回收站里的旧条目不能单独恢复（否则又变两条） ----------


class _AliasAdapter:
    """替身：别名直接写在凭据里，省得在接口用例里造真实信封。"""

    def aliases_from_credential(self, credential: dict) -> tuple[str, ...]:
        raw = credential.get("data")
        if not isinstance(raw, str):
            return ()
        return tuple(json.loads(base64.b64decode(raw))["aliases"])


def _cred(*aliases: str) -> dict[str, str]:
    return {
        "format": "raw-file",
        "encoding": "base64",
        "data": base64.b64encode(json.dumps({"aliases": list(aliases)}).encode()).decode("ascii"),
    }


@pytest.fixture
def client(tmp_path):
    app = create_app(Settings(home=tmp_path))
    with TestClient(app) as test_client:
        # 本文件只测账号合并相关接口，不需要调度器真跑。
        test_client.app.state.scheduler.stop()
        test_client.app.state.adapters[TRAE] = _AliasAdapter()
        yield test_client


def _seed_trae(client: TestClient, external_id: str, name: str, *aliases: str):
    return client.app.state.repository.upsert(
        scope=TRAE,
        external_id=external_id,
        display_name=name,
        credential=_cred(*aliases),
    ).account


def test_restore_is_refused_when_account_was_merged(client):
    repo = client.app.state.repository
    old = _seed_trae(client, OLD_UID, "wow", OLD_UID)
    _seed_trae(client, NEW_UID, "😈👿", NEW_UID, OLD_UID)
    repo.soft_delete(old.id)

    response = client.post(f"/api/accounts/{old.id}/restore")

    assert response.status_code == 409
    assert "😈👿" in response.json()["detail"]
    # 不能悄悄恢复出第二条：旧条目仍在回收站。
    assert repo.get(old.id).is_deleted


def test_restore_still_works_without_alias_collision(client):
    repo = client.app.state.repository
    gone = _seed_trae(client, "777777", "旧号", "777777")
    _seed_trae(client, NEW_UID, "😈👿", NEW_UID)
    repo.soft_delete(gone.id)

    response = client.post(f"/api/accounts/{gone.id}/restore")

    assert response.status_code == 200
    assert repo.get(gone.id).is_deleted is False
