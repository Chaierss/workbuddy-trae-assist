"""2.8.0 号池同号：分组探测 + 一键合并 + 导出包别名认亲。

同号来自平台换 uid（Trae 的 ``uidFusionInfo``）：去重键拦不住，号池里会长出
「同一个号、两个名字」。这一批能力做三件事——体检时只读地找出来、用户点一下
合并、导出包里顺手带上别名让另一台机器也能认亲。

2.9.0 补的是合并的收尾：网关排除 / 指定偏好、隔离台账、健康事件都按账号 id 存，
不跟着搬就会留下指向回收站条目的悬空记录；导出包同时升到 v2，把分组与最近
使用时间一起带走。
"""

from __future__ import annotations

import base64
import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from chaierww.config import Settings
from chaierww.domain.account_purge import AccountPurger
from chaierww.domain.accounts.dedupe import AccountDuplicates
from chaierww.domain.accounts.repository import AccountRepository
from chaierww.domain.accounts.service import AccountService
from chaierww.domain.gateway import GatewayStore
from chaierww.domain.health_center import HealthCenterService, Signal
from chaierww.domain.isolation import IsolationService
from chaierww.domain.pool_checkup import PoolCheckupService
from chaierww.domain.rotation import RotationStore
from chaierww.domain.sync.repository import SyncRepository
from chaierww.infra.db import open_database
from chaierww.infra.secrets import InMemoryBox
from chaierww.main import create_app

TRAE = "trae-cn"
OLD_UID = "4333616726547035"
NEW_UID = "2997728746931690"


class _AliasAdapter:
    """替身：别名写在凭据的 data 字段里，省得造真实信封。"""

    def aliases_from_credential(self, credential: dict) -> tuple[str, ...]:
        raw = credential.get("data")
        if not isinstance(raw, str):
            return ()
        return tuple(json.loads(base64.b64decode(raw))["aliases"])


class _NoAliasAdapter:
    """替身：解不出任何别名（模拟「另一台机器上没有本地凭据」的情形）。"""

    def aliases_from_credential(self, credential: dict) -> tuple[str, ...]:
        return ()


def _cred(*aliases: str) -> dict[str, str]:
    return {
        "format": "raw-file",
        "encoding": "base64",
        "data": base64.b64encode(json.dumps({"aliases": list(aliases)}).encode()).decode("ascii"),
    }


@pytest.fixture
def env(tmp_path):
    conn = open_database(tmp_path / "test.db")
    repository = AccountRepository(conn, InMemoryBox())
    sync = SyncRepository(conn, repository.lock)
    yield SimpleNamespace(
        repo=repository,
        sync=sync,
        service=AccountService(repository, sync=sync),
    )
    conn.close()


def _seed(repo: AccountRepository, external_id: str, name: str, *aliases: str):
    return repo.upsert(
        scope=TRAE,
        external_id=external_id,
        display_name=name,
        credential=_cred(*(aliases or (external_id,))),
    ).account


# ---------- 分组探测（只读） ----------


def test_groups_by_alias_intersection(env):
    old = _seed(env.repo, OLD_UID, "😈👿", OLD_UID, NEW_UID)
    fresh = _seed(env.repo, NEW_UID, "wow", NEW_UID)
    _seed(env.repo, "777777", "别的号", "777777")

    groups = AccountDuplicates(env.repo, {TRAE: _AliasAdapter()}).groups(
        env.service.list_active(TRAE)
    )

    assert len(groups) == 1
    group = groups[0]
    assert group["scope"] == TRAE
    assert {item["accountId"] for item in group["accounts"]} == {old.id, fresh.id}
    assert group["keepId"] in {old.id, fresh.id}


def test_keeper_prefers_most_recently_used(env):
    old = _seed(env.repo, OLD_UID, "😈👿", OLD_UID, NEW_UID)
    fresh = _seed(env.repo, NEW_UID, "wow", NEW_UID)
    env.repo.touch_last_used(old.id, "2026-11-01T02:00:00+00:00")
    env.repo.touch_last_used(fresh.id, "2026-12-08T02:00:00+00:00")

    groups = AccountDuplicates(env.repo, {TRAE: _AliasAdapter()}).groups(
        env.service.list_active(TRAE)
    )

    assert groups[0]["keepId"] == fresh.id


def test_unreadable_alias_does_not_pair_accounts(env):
    _seed(env.repo, OLD_UID, "甲", OLD_UID)
    _seed(env.repo, NEW_UID, "乙", NEW_UID)

    groups = AccountDuplicates(env.repo, {TRAE: _NoAliasAdapter()}).groups(
        env.service.list_active(TRAE)
    )

    assert groups == []


# ---------- 一键合并 ----------


def test_merge_accounts_keeps_newest_and_trashes_rest(env):
    old = _seed(env.repo, OLD_UID, "😈👿", OLD_UID, NEW_UID)
    fresh = _seed(env.repo, NEW_UID, "wow", NEW_UID)
    env.repo.touch_last_used(old.id, "2026-11-01T02:00:00+00:00")
    env.repo.touch_last_used(fresh.id, "2026-12-08T02:00:00+00:00")
    env.repo.update_note(old.id, "大号")
    env.repo.update_group(old.id, "主力")

    keeper, merged = env.service.merge_accounts(TRAE, [old.id, fresh.id])

    assert keeper.id == fresh.id
    assert [item.id for item in merged] == [old.id]
    alive = env.service.list_active(TRAE)
    assert [item.id for item in alive] == [fresh.id]
    # 备注 / 分组是用户手写的，合并不能弄丢。
    assert alive[0].note == "大号"
    assert alive[0].group_name == "主力"
    # 旧条目进回收站，仍可找回。
    assert [item.id for item in env.service.list_recycle_bin(TRAE)] == [old.id]


def test_merge_accounts_moves_runtime_records(env):
    old = _seed(env.repo, OLD_UID, "😈👿", OLD_UID, NEW_UID)
    fresh = _seed(env.repo, NEW_UID, "wow", NEW_UID)
    # 让「保留哪条」确定下来：否则两条都没用过时只能按 id 兜底。
    env.repo.touch_last_used(fresh.id, "2026-12-08T02:00:00+00:00")
    env.repo.record_activity_runs(
        [{"accountId": old.id, "key": "checkin", "day": "2026-12-07", "status": "ok"}]
    )
    env.repo.record_probe(old.id, "ok")
    env.sync.ensure_state(old.id, TRAE, OLD_UID)

    env.service.merge_accounts(TRAE, [old.id, fresh.id])

    assert [row["accountId"] for row in env.repo.activity_runs("2026-12-01")] == [fresh.id]
    assert set(env.repo.probe_records([fresh.id])) == {fresh.id}
    assert env.sync.get_state(fresh.id) is not None
    assert env.sync.get_state(old.id) is None


def test_merge_accounts_keeps_existing_records_of_keeper(env):
    """保留账号已有探测 / 同步结论时不覆盖：旧条目的熔断计数不能盖回来。"""
    old = _seed(env.repo, OLD_UID, "😈👿", OLD_UID, NEW_UID)
    fresh = _seed(env.repo, NEW_UID, "wow", NEW_UID)
    env.repo.touch_last_used(fresh.id, "2026-12-08T02:00:00+00:00")
    env.repo.record_probe(old.id, "failed", failed=True)
    env.repo.record_probe(fresh.id, "ok")
    env.sync.ensure_state(old.id, TRAE, OLD_UID)
    env.sync.ensure_state(fresh.id, TRAE, NEW_UID)

    env.service.merge_accounts(TRAE, [old.id, fresh.id])

    assert env.repo.probe_failures([fresh.id]) == {fresh.id: 0}
    state = env.sync.get_state(fresh.id)
    assert state is not None and state["external_id"] == NEW_UID


def test_merge_accounts_rejects_single_row(env):
    only = _seed(env.repo, NEW_UID, "wow", NEW_UID)

    with pytest.raises(ValueError):
        env.service.merge_accounts(TRAE, [only.id])
    assert [item.id for item in env.service.list_active(TRAE)] == [only.id]


def test_merge_accounts_rejects_trashed_row(env):
    old = _seed(env.repo, OLD_UID, "😈👿", OLD_UID)
    fresh = _seed(env.repo, NEW_UID, "wow", NEW_UID)
    env.repo.soft_delete(old.id)

    with pytest.raises(ValueError):
        env.service.merge_accounts(TRAE, [old.id, fresh.id])
    assert [item.id for item in env.service.list_active(TRAE)] == [fresh.id]


def test_merge_accounts_rejects_cross_scope(env):
    fresh = _seed(env.repo, NEW_UID, "wow", NEW_UID)
    other = env.repo.upsert(
        scope="workbuddy-cn",
        external_id="wb-1",
        display_name="工作号",
        credential={"access_token": "tok"},
    ).account

    with pytest.raises(ValueError):
        env.service.merge_accounts(TRAE, [fresh.id, other.id])
    assert len(env.service.list_active("workbuddy-cn")) == 1


# ---------- 体检里带出重复组 ----------


class _FakeLogin:
    def probe(self, account_ids=None):
        return {"items": [], "total": 0, "valid": 0, "invalid": 0, "blocked": 0}


class _FakeLifecycle:
    def sweep(self, accounts, mode="due"):
        return []

    def summary(self, results):
        return {"total": 0}


class _FakeSupply:
    def health(self):
        return {"alerts": []}


class _FakeIsolation:
    def items(self):
        return []


class _FakeHealth:
    def auto_dispose(self, *, force=False):
        return {"enabled": True}


def test_checkup_reports_duplicate_group(env):
    old = _seed(env.repo, OLD_UID, "😈👿", OLD_UID, NEW_UID)
    fresh = _seed(env.repo, NEW_UID, "wow", NEW_UID)
    checkup = PoolCheckupService(
        login_probes=_FakeLogin(),
        lifecycle=_FakeLifecycle(),
        pool_health=_FakeSupply(),
        isolation=_FakeIsolation(),
        health=_FakeHealth(),
        dedupe=AccountDuplicates(env.repo, {TRAE: _AliasAdapter()}),
    )

    report = checkup.run(env.service.list_active(TRAE))

    assert report["duplicates"]["count"] == 1
    issue = next(item for item in report["issues"] if item["kind"] == "duplicate_account")
    assert issue["scope"] == TRAE
    assert set(issue["accountIds"]) == {old.id, fresh.id}
    assert issue["next"] == "merge_duplicates"
    assert report["errors"] == {}


# ---------- 接口：合并 + 导出包别名 ----------


@pytest.fixture
def client(tmp_path):
    app = create_app(Settings(home=tmp_path))
    with TestClient(app) as test_client:
        test_client.app.state.scheduler.stop()
        test_client.app.state.adapters[TRAE] = _AliasAdapter()
        yield test_client


def _seed_api(client: TestClient, external_id: str, name: str, *aliases: str):
    return client.app.state.repository.upsert(
        scope=TRAE,
        external_id=external_id,
        display_name=name,
        credential=_cred(*(aliases or (external_id,))),
    ).account


def test_merge_endpoint_trashes_duplicates(client):
    repo = client.app.state.repository
    old = _seed_api(client, OLD_UID, "😈👿", OLD_UID, NEW_UID)
    fresh = _seed_api(client, NEW_UID, "wow", NEW_UID)
    repo.touch_last_used(fresh.id, "2026-12-08T02:00:00+00:00")

    response = client.post(
        "/api/accounts/merge",
        json={"scope": TRAE, "accountIds": [old.id, fresh.id]},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["keepId"] == fresh.id
    assert body["merged"] == 1
    assert body["trashed"] == [old.id]
    assert body["account"]["id"] == fresh.id
    assert repo.get(old.id).is_deleted


def test_merge_endpoint_rejects_single_row(client):
    only = _seed_api(client, NEW_UID, "wow", NEW_UID)

    response = client.post("/api/accounts/merge", json={"scope": TRAE, "accountIds": [only.id]})

    assert response.status_code == 400


def test_export_writes_aliases_and_import_uses_them(client):
    repo = client.app.state.repository
    old = _seed_api(client, OLD_UID, "😈👿", OLD_UID)
    fresh = _seed_api(client, NEW_UID, "wow", NEW_UID, OLD_UID)
    repo.touch_last_used(fresh.id, "2026-12-08T02:00:00+00:00")

    exported = client.post("/api/accounts/export", json={"accountIds": [fresh.id]}).json()
    item = exported["accounts"][0]
    assert item["externalId"] == NEW_UID
    assert set(item["aliases"]) >= {NEW_UID, OLD_UID}

    # 模拟换一台机器：本机只留旧条目，且导入端解不出凭据别名。
    repo.soft_delete(fresh.id)
    repo.purge(fresh.id)
    client.app.state.adapters[TRAE] = _NoAliasAdapter()

    response = client.post(
        "/api/accounts/import-bundle",
        json={"content": json.dumps(exported)},
    )

    assert response.status_code == 200
    assert response.json()["merged"] == 1
    alive = repo.list_accounts(TRAE, include_deleted=False)
    assert [row.external_id for row in alive] == [NEW_UID]
    assert repo.get(old.id).is_deleted


# ---------- 合并要跟着走的关联数据（2.9.0） ----------


class _Prefs:
    """隔离服务只读这三个偏好字段。"""

    def load(self):
        return SimpleNamespace(
            isolation_enabled=True, isolation_threshold=1, isolation_hours=24
        )


def _merge_stack(tmp_path):
    """搭一个「账号服务 + 网关 + 隔离 + 健康」的最小组合，三个都注册成关联。"""
    conn = open_database(tmp_path / "merge.db")
    repo = AccountRepository(conn, InMemoryBox())
    service = AccountService(repo, sync=SyncRepository(conn, repo.lock))
    gateway = GatewayStore(tmp_path)
    isolation = IsolationService(conn, _Prefs(), lock=repo.lock)
    health = HealthCenterService(conn, repo)
    for target in (gateway, isolation, health):
        service.add_associate(target)
    return SimpleNamespace(
        conn=conn,
        repo=repo,
        service=service,
        gateway=gateway,
        isolation=isolation,
        health=health,
    )


def _open_events(health: HealthCenterService, spec: list[tuple[str, str]]) -> None:
    """一次写入多条事件：``_persist`` 会把这一批之外的未解决事件判为已解决。"""
    health._persist(
        [
            Signal(
                kind="login_invalid",
                severity="high",
                scope=TRAE,
                account_id=account_id,
                title="登录失效",
                detail="",
                evidence={},
                actions=(),
                dedupe_key=key,
            )
            for account_id, key in spec
        ],
        set(),
    )


def test_merge_moves_gateway_exclusion_and_preference(tmp_path):
    env = _merge_stack(tmp_path)
    old = _seed(env.repo, OLD_UID, "😈👿", OLD_UID, NEW_UID)
    fresh = _seed(env.repo, NEW_UID, "wow", NEW_UID)
    env.repo.touch_last_used(fresh.id, "2026-12-08T02:00:00+00:00")
    env.gateway.exclude(old.id, reason="manual")
    env.gateway.set_preferred(old.id)

    env.service.merge_accounts(TRAE, [old.id, fresh.id])

    # 被排除的是「这个号」，不是某条记录：合并后排除与指定都落到保留账号上。
    assert env.gateway.excluded_accounts() == {fresh.id}
    assert env.gateway.preferred_account() == fresh.id
    entry = env.gateway.exclusion(fresh.id)
    assert entry is not None and entry["reason"] == "manual"


def test_merge_keeps_keeper_own_exclusion(tmp_path):
    env = _merge_stack(tmp_path)
    old = _seed(env.repo, OLD_UID, "😈👿", OLD_UID, NEW_UID)
    fresh = _seed(env.repo, NEW_UID, "wow", NEW_UID)
    env.repo.touch_last_used(fresh.id, "2026-12-08T02:00:00+00:00")
    env.gateway.exclude(old.id, reason="manual")
    env.gateway.exclude(fresh.id, reason="quota", minutes=30)

    env.service.merge_accounts(TRAE, [old.id, fresh.id])

    # 两边都有排除时以保留账号自己的为准，同一个号不能出现两条矛盾条目。
    assert env.gateway.excluded_accounts() == {fresh.id}
    entry = env.gateway.exclusion(fresh.id)
    assert entry is not None and entry["reason"] == "quota"


def test_merge_drops_isolation_of_duplicate(tmp_path):
    env = _merge_stack(tmp_path)
    old = _seed(env.repo, OLD_UID, "😈👿", OLD_UID, NEW_UID)
    fresh = _seed(env.repo, NEW_UID, "wow", NEW_UID)
    env.repo.touch_last_used(fresh.id, "2026-12-08T02:00:00+00:00")
    env.isolation.record_failure(old.id, 401)
    assert old.id in env.isolation.active_ids()

    env.service.merge_accounts(TRAE, [old.id, fresh.id])

    # 隔离结论绑的是旧凭据，搬过去等于把好号一起关掉，所以只删不搬。
    assert env.isolation.active_ids() == set()
    assert env.isolation.items() == []


def test_merge_moves_health_events_without_duplicating(tmp_path):
    env = _merge_stack(tmp_path)
    old = _seed(env.repo, OLD_UID, "😈👿", OLD_UID, NEW_UID)
    fresh = _seed(env.repo, NEW_UID, "wow", NEW_UID)
    env.repo.touch_last_used(fresh.id, "2026-12-08T02:00:00+00:00")
    _open_events(
        env.health,
        [
            (old.id, f"login:{old.id}"),
            (old.id, f"credential:{old.id}"),
            (fresh.id, f"credential:{fresh.id}"),
        ],
    )

    env.service.merge_accounts(TRAE, [old.id, fresh.id])

    rows = env.conn.execute(
        "SELECT account_id, dedupe_key FROM health_events WHERE state != 'resolved'"
    ).fetchall()
    # 事件只挂在保留账号上，且 key 里的旧 id 也换掉了：否则下一轮采集会当成新事件再插一条。
    assert {str(row["account_id"]) for row in rows} == {fresh.id}
    keys = {str(row["dedupe_key"]) for row in rows}
    assert keys == {f"login:{fresh.id}", f"credential:{fresh.id}"}


def test_purge_clears_isolation_and_health(tmp_path):
    env = _merge_stack(tmp_path)
    account = _seed(env.repo, NEW_UID, "wow", NEW_UID)
    env.repo.soft_delete(account.id)
    env.isolation.record_failure(account.id, 401)
    _open_events(env.health, [(account.id, f"login:{account.id}")])
    purger = AccountPurger(
        env.service,
        gateway=env.gateway,
        rotation=RotationStore(tmp_path),
        sync=None,
        isolation=env.isolation,
        health=env.health,
    )

    outcome = purger.purge(account.id)

    assert outcome.warnings == ()
    assert env.isolation.items() == []
    assert env.health.items() == []


# ---------- 导出包 v2：分组与最近使用 ----------


def _drop(client: TestClient, account_id: str) -> None:
    """模拟换一台机器：本机把这条彻底删掉。"""
    client.app.state.repository.soft_delete(account_id)
    client.app.state.repository.purge(account_id)


def test_export_writes_group_and_last_used_and_import_restores(client):
    repo = client.app.state.repository
    account = _seed_api(client, NEW_UID, "wow", NEW_UID)
    repo.update_group(account.id, "主力")
    repo.touch_last_used(account.id, "2026-12-01T02:00:00+00:00")

    exported = client.post("/api/accounts/export", json={"accountIds": [account.id]}).json()

    assert exported["version"] == 2
    item = exported["accounts"][0]
    assert item["group"] == "主力"
    assert item["lastUsedAt"] == "2026-12-01T02:00:00+00:00"

    _drop(client, account.id)
    response = client.post("/api/accounts/import-bundle", json={"content": json.dumps(exported)})

    assert response.status_code == 200
    restored = repo.list_accounts(TRAE, include_deleted=False)[0]
    assert restored.group_name == "主力"
    assert restored.last_used_at == "2026-12-01T02:00:00+00:00"


def test_import_keeps_local_group_when_present(client):
    repo = client.app.state.repository
    account = _seed_api(client, NEW_UID, "wow", NEW_UID)
    exported = client.post("/api/accounts/export", json={"accountIds": [account.id]}).json()
    exported["accounts"][0]["group"] = "导出的分组"
    # 本机自己已经归过类：包里的分组不能覆盖用户现在的整理。
    repo.update_group(account.id, "本机分组")

    client.post("/api/accounts/import-bundle", json={"content": json.dumps(exported)})

    assert repo.get(account.id).group_name == "本机分组"


def test_import_accepts_v1_bundle(client):
    account = _seed_api(client, NEW_UID, "wow", NEW_UID)
    bundle = client.post("/api/accounts/export", json={"accountIds": [account.id]}).json()
    bundle["version"] = 1
    for item in bundle["accounts"]:
        item.pop("group", None)
        item.pop("lastUsedAt", None)

    _drop(client, account.id)
    response = client.post("/api/accounts/import-bundle", json={"content": json.dumps(bundle)})

    assert response.status_code == 200
    assert response.json()["imported"] == 1


# ---------- 号池列表的同号角标 ----------


def test_duplicates_endpoint_lists_groups(client):
    old = _seed_api(client, OLD_UID, "😈👿", OLD_UID, NEW_UID)
    fresh = _seed_api(client, NEW_UID, "wow", NEW_UID)

    body = client.get("/api/accounts/duplicates").json()

    assert body["count"] == 1
    assert body["groups"][0]["scope"] == TRAE
    assert {item["accountId"] for item in body["groups"][0]["accounts"]} == {
        old.id,
        fresh.id,
    }


def test_duplicates_endpoint_empty_when_unique(client):
    _seed_api(client, NEW_UID, "wow", NEW_UID)

    body = client.get("/api/accounts/duplicates").json()

    assert body == {"groups": [], "count": 0}
