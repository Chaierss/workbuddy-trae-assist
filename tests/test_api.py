from __future__ import annotations

import json
import sys
from dataclasses import replace
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from chaierww.config import Settings
from chaierww.main import create_app

SCOPE = "workbuddy-cn"


@pytest.fixture
def client(tmp_path):
    app = create_app(Settings(home=tmp_path))
    with TestClient(app) as test_client:
        # 启动即停：后台 tick 的第一轮 run_due 与用例建号之间存在竞态（线程何时被调度
        # 不由测试控制）。CI 上它会在建号之后才跑，真去访问上游，把过期号从「可使用」
        # 改成「需重新登录」，只读的概览用例因此随机多出一条 credential。
        # 本模块测的是接口行为，不需要调度器真跑。
        test_client.app.state.scheduler.stop()
        yield test_client


def _seed(client: TestClient, external_id="u-1", name="账号甲", token="tok-secret"):
    return client.app.state.repository.upsert(
        scope=SCOPE,
        external_id=external_id,
        display_name=name,
        credential={"access_token": token},
    )


def _seed_switching(client: TestClient, external_id="u-1", name="账号甲"):
    """用 raw-file 格式的凭据，供切换/预演相关测试走完 decode_payload。"""
    from chaierww.domain.switching import encode_payload

    return client.app.state.repository.upsert(
        scope=SCOPE,
        external_id=external_id,
        display_name=name,
        credential=encode_payload(b'{"login": "fake"}'),
    )


def test_health_reports_secret_backend(client):
    body = client.get("/api/health").json()
    assert body["status"] == "ok"
    assert body["secrets"]
    # 侧栏要显示版本号，这个字段不能凭空消失。
    assert body["version"]


def test_scopes_contains_only_two_cn_scopes(client):
    scopes = client.get("/api/scopes").json()["scopes"]
    assert len(scopes) == 2
    assert {s["key"] for s in scopes} == {"workbuddy-cn", "trae-cn"}
    assert all(s["implemented"] for s in scopes)


def test_list_returns_empty_for_new_scope(client):
    response = client.get("/api/accounts", params={"scope": SCOPE})
    assert response.status_code == 200
    assert response.json() == {"accounts": []}


def test_unknown_scope_is_400(client):
    response = client.get("/api/accounts", params={"scope": "nope"})
    assert response.status_code == 400


def test_missing_scope_is_rejected(client):
    # 参数缺失交给框架做请求校验（422）；语义错误的取值由领域层判（400）。
    response = client.get("/api/accounts")
    assert response.status_code == 422


def test_created_account_is_visible(client):
    _seed(client)
    accounts = client.get("/api/accounts", params={"scope": SCOPE}).json()["accounts"]
    assert len(accounts) == 1
    assert accounts[0]["displayName"] == "账号甲"
    assert accounts[0]["credentialState"] == "unverified"


def test_response_never_contains_credential_material(client):
    _seed(client, token="tok-super-secret")
    raw = client.get("/api/accounts", params={"scope": SCOPE}).text
    assert "tok-super-secret" not in raw
    assert "access_token" not in raw


def test_stats_reflects_accounts(client):
    _seed(client, external_id="u-1")
    _seed(client, external_id="u-2", name="账号乙")
    body = client.get("/api/accounts/stats", params={"scope": SCOPE}).json()
    assert body["total"] == 2


def test_delete_then_recycle_bin_then_restore(client):
    account_id = _seed(client).account.id

    assert client.delete(f"/api/accounts/{account_id}").status_code == 200
    assert client.get("/api/accounts", params={"scope": SCOPE}).json()["accounts"] == []

    recycle = client.get("/api/accounts/recycle-bin", params={"scope": SCOPE}).json()["accounts"]
    assert [a["id"] for a in recycle] == [account_id]

    assert client.post(f"/api/accounts/{account_id}/restore").status_code == 200
    assert len(client.get("/api/accounts", params={"scope": SCOPE}).json()["accounts"]) == 1


def test_recycle_bin_without_scope_covers_merged_pool(client):
    """号池页是合并号池，前端拿不到单一平台，所以不能传 scope。

    这个参数以前是必填的 —— 结果是「保留 30 天可恢复」这句承诺在界面上根本无法兑现。
    """
    account_id = _seed(client).account.id
    client.delete(f"/api/accounts/{account_id}")

    body = client.get("/api/accounts/recycle-bin").json()
    assert [item["id"] for item in body["accounts"]] == [account_id]
    entry = body["accounts"][0]
    assert entry["daysLeft"] == 30  # 刚删的号满额保留，前端不用自己算日期
    assert entry["platform"]  # 回收站列表要能显示平台徽标
    assert entry["deletedAt"]


def test_restore_brings_back_the_credential(client):
    """软删除只打标记，凭据还在 —— 恢复后直接切号，不用重新扫码。"""
    account_id = _seed(client).account.id
    client.delete(f"/api/accounts/{account_id}")
    assert client.post(f"/api/accounts/{account_id}/restore").status_code == 200

    credential = client.app.state.repository.current_credential(account_id)
    assert credential["access_token"] == "tok-secret"


def test_delete_missing_account_is_404(client):
    assert client.delete("/api/accounts/does-not-exist").status_code == 404


def test_note_can_be_updated(client):
    account_id = _seed(client).account.id
    response = client.patch(f"/api/accounts/{account_id}/note", json={"note": "备用号"})
    assert response.status_code == 200
    assert response.json()["note"] == "备用号"


def test_group_can_be_updated_and_cleared(client):
    account_id = _seed(client).account.id
    response = client.patch(f"/api/accounts/{account_id}/group", json={"group": "主力"})
    assert response.status_code == 200
    assert response.json()["groupName"] == "主力"

    cleared = client.patch(f"/api/accounts/{account_id}/group", json={"group": ""})
    assert cleared.json()["groupName"] == ""


def test_group_too_long_is_400(client):
    account_id = _seed(client).account.id
    response = client.patch(
        f"/api/accounts/{account_id}/group", json={"group": "x" * 25}
    )
    assert response.status_code == 400


def test_merged_lists_accounts_with_platform(client):
    _seed(client, external_id="wb-1", name="WorkBuddy 号")
    _seed(client, external_id="wb-2", name="第二个 WorkBuddy 号")

    body = client.get("/api/accounts/merged").json()
    accounts = body["accounts"]
    assert len(accounts) == 2
    assert {a["platform"] for a in accounts} == {"workbuddy"}
    assert all(a["scope"] == SCOPE for a in accounts)


def test_switch_scope_can_be_omitted(client):
    """合并号池下前端不传 scope，接口从 accountId 反查平台。"""
    account = _seed_switching(client).account
    response = client.post(
        "/api/switch/dry-run", json={"accountId": account.id}
    )
    # 预演会走到「客户端是否运行」的判断，但 scope 反查必须成功，不应 400/404。
    assert response.status_code in (200, 409)
    assert response.json()["scope"] == SCOPE


def test_switch_unknown_account_is_404_without_scope(client):
    response = client.post("/api/switch/dry-run", json={"accountId": "no-such-id"})
    assert response.status_code == 404


def test_switch_corrupt_credential_is_400_not_500(client):
    """凭据损坏应返回 400（可纠正），而不是吞成 500。"""
    account = _seed(client).account
    response = client.post("/api/switch/dry-run", json={"accountId": account.id})
    assert response.status_code == 400
    assert "凭据" in response.json()["detail"]


def test_switch_history_merges_scopes_and_uses_camel_case(client):
    """合并号池拿不到单一平台：不传 scope 时应把两个平台的记录一起返回。"""
    now = "2026-12-07T08:00:00+00:00"
    rows = [
        ("job-wb", "workbuddy-cn", "acc-wb"),
        ("job-trae", "trae-cn", "acc-trae"),
    ]
    for job_id, scope, account_id in rows:
        client.app.state.conn.execute(
            """
            INSERT INTO switch_jobs (
                id, scope, source_account_id, target_account_id, snapshot_id,
                state, dry_run, failed_step, error, started_at, finished_at
            ) VALUES (?, ?, NULL, ?, NULL, 'succeeded', 0, NULL, NULL, ?, ?)
            """,
            (job_id, scope, account_id, now, now),
        )
    client.app.state.conn.commit()

    body = client.get("/api/switch/history").json()
    assert {job["scope"] for job in body["jobs"]} == {"workbuddy-cn", "trae-cn"}
    job = body["jobs"][0]
    # 界面直接消费驼峰字段；蛇形键只在数据库里出现。
    assert "targetAccountId" in job
    assert "target_account_id" not in job

    scoped = client.get("/api/switch/history", params={"scope": "trae-cn"}).json()
    assert [item["id"] for item in scoped["jobs"]] == ["job-trae"]


# ---------- 会话同步 ----------


def test_sync_status_lists_accounts(client):
    _seed(client)
    body = client.get("/api/sync/status", params={"scope": SCOPE}).json()
    assert body["scope"] == SCOPE
    assert body["supported"]["conversations"] is True
    assert body["supported"]["webview"] is True
    row = body["accounts"][0]
    assert row["state"] == "idle"
    assert row["items"] == 0
    assert row["pending"] == 0
    assert row["conflicts"] == 0


def test_sync_status_rejects_unknown_scope(client):
    response = client.get("/api/sync/status", params={"scope": "qoder-cn"})
    assert response.status_code == 400


def test_sync_capture_then_dry_run_apply(client, monkeypatch):
    # 会话库读取换成空列表：测试不该碰开发机上真实的 workbuddy.db。
    import chaierww.domain.sync.engine as engine_mod

    monkeypatch.setattr(engine_mod, "session_rows_for_user", lambda uid: [])
    account = _seed(client).account

    captured = client.post(
        "/api/sync/capture", json={"accountId": account.id, "scope": SCOPE}
    )
    assert captured.status_code == 200
    assert captured.json()["state"] == "ok"

    planned = client.post(
        "/api/sync/apply", json={"accountId": account.id, "scope": SCOPE}
    )
    assert planned.status_code == 200
    body = planned.json()
    assert body["dryRun"] is True  # 预演是默认值，不会顺手写客户端
    assert body["state"] == "planned"


def test_sync_capture_without_session_db_is_failed(client, monkeypatch):
    import chaierww.domain.sync.engine as engine_mod

    monkeypatch.setattr(engine_mod, "session_rows_for_user", lambda uid: None)
    account = _seed(client).account

    body = client.post(
        "/api/sync/capture", json={"accountId": account.id, "scope": SCOPE}
    ).json()
    assert body["state"] == "failed"
    assert body["error"]


def test_sync_capture_trae_is_unavailable(client):
    account = client.app.state.repository.upsert(
        scope="trae-cn",
        external_id="trae-1",
        display_name="Trae 账号",
        credential={"blob": "x"},
    ).account

    body = client.post(
        "/api/sync/capture", json={"accountId": account.id, "scope": "trae-cn"}
    ).json()
    assert body["state"] == "unavailable"


def test_sync_resolve_unknown_key_is_400(client):
    account = _seed(client).account
    response = client.post(
        "/api/sync/conflicts/resolve",
        json={
            "accountId": account.id,
            "stableKey": "sk-does-not-exist",
            "action": "keepSource",
            "scope": SCOPE,
        },
    )
    assert response.status_code == 400


def test_sync_items_returns_list(client):
    account = _seed(client).account
    body = client.get(
        "/api/sync/items", params={"accountId": account.id, "scope": SCOPE}
    ).json()
    assert body["accountId"] == account.id
    assert body["items"] == []


def test_import_without_scope_auto_detects_logged_in_client(client, monkeypatch):
    """统一号池：点「导入」不传平台，后端探测已登录客户端。"""
    from chaierww.adapters.base import Detection, ImportedAccount

    adapter = client.app.state.adapters["workbuddy-cn"]

    monkeypatch.setattr(
        adapter,
        "detect",
        lambda: Detection(
            installed=True, running=False, logged_in=True,
            state_dir=None, app_path=None, current_external_id="u-logged-in",
        ),
    )
    monkeypatch.setattr(
        adapter,
        "import_current",
        lambda: ImportedAccount(
            external_id="u-logged-in", display_name="已登录的号", payload=b'{"login": 1}',
        ),
    )

    response = client.post("/api/accounts/import", json={})
    assert response.status_code == 200
    assert response.json()["account"]["externalId"] == "u-logged-in"
    assert response.json()["account"]["platform"] == "workbuddy"


def test_import_without_scope_and_nobody_logged_in_is_409(client, monkeypatch):
    from chaierww.adapters.base import Detection

    for adapter in client.app.state.adapters.values():
        monkeypatch.setattr(
            adapter,
            "detect",
            lambda: Detection(
                installed=True, running=False, logged_in=False,
                state_dir=None, app_path=None, current_external_id=None,
            ),
        )

    response = client.post("/api/accounts/import", json={})
    assert response.status_code == 409
    assert "登录" in response.json()["detail"]


def test_import_on_server_host_points_to_qr_or_json(client, monkeypatch):
    """服务端部署没有客户端可登录：报错要指向本工具自己的导入入口，而不是让用户去装客户端。"""
    from chaierww.adapters.base import Detection
    from chaierww.api import routes

    for adapter in client.app.state.adapters.values():
        monkeypatch.setattr(
            adapter,
            "detect",
            lambda: Detection(
                installed=False, running=False, logged_in=False,
                state_dir=None, app_path=None, current_external_id=None,
            ),
        )
    monkeypatch.setattr(routes, "_client_host", lambda: {"platform": "linux", "desktop": False})

    response = client.post("/api/accounts/import", json={})

    assert response.status_code == 409
    detail = response.json()["detail"]
    assert "扫码" in detail
    assert "粘贴" in detail


def test_detection_lists_implemented_clients_with_download_urls(client, monkeypatch):
    from chaierww.adapters.base import Detection

    for adapter in client.app.state.adapters.values():
        monkeypatch.setattr(
            adapter,
            "detect",
            lambda: Detection(
                installed=False, running=False, logged_in=False,
                state_dir=None, app_path=None, current_external_id=None,
            ),
        )

    body = client.get("/api/detection").json()
    clients = body["clients"]
    # 只有已实现的作用域才会出现在合并检测里
    scopes = {c["scope"] for c in clients}
    assert scopes == {"workbuddy-cn", "trae-cn"}
    # 只有桌面宿主才给安装包链接：Linux 服务器上推 Windows 安装包是错的方向。
    desktop = body["host"]["desktop"]
    assert desktop is (sys.platform in ("win32", "darwin"))
    for item in clients:
        assert bool(item["downloadUrl"]) is desktop
        assert item["installed"] is False


def _stub_launch_adapter(client, monkeypatch, *, installed: bool, running: bool):
    from chaierww.adapters.base import Detection

    adapter = client.app.state.adapters[SCOPE]
    calls: list[str] = []
    monkeypatch.setattr(
        adapter,
        "detect",
        lambda: Detection(
            installed=installed,
            running=running,
            logged_in=True,
            state_dir=None,
            app_path=None,
            current_external_id=None,
        ),
    )
    monkeypatch.setattr(adapter, "launch", lambda: calls.append("launch") or True)
    return calls


def test_launch_client_not_installed_returns_reason(client, monkeypatch):
    calls = _stub_launch_adapter(client, monkeypatch, installed=False, running=False)
    body = client.post("/api/clients/launch", params={"scope": SCOPE}).json()
    assert body == {
        "scope": SCOPE,
        "launched": False,
        "alreadyRunning": False,
        "message": "未检测到客户端安装",
    }
    assert calls == []


def test_launch_client_running_does_not_launch_again(client, monkeypatch):
    calls = _stub_launch_adapter(client, monkeypatch, installed=True, running=True)
    body = client.post("/api/clients/launch", params={"scope": SCOPE}).json()
    assert body == {
        "scope": SCOPE,
        "launched": False,
        "alreadyRunning": True,
        "message": "",
    }
    assert calls == []


def test_launch_client_starts_when_installed_and_stopped(client, monkeypatch):
    calls = _stub_launch_adapter(client, monkeypatch, installed=True, running=False)
    body = client.post("/api/clients/launch", params={"scope": SCOPE}).json()
    assert body == {
        "scope": SCOPE,
        "launched": True,
        "alreadyRunning": False,
        "message": "",
    }
    assert calls == ["launch"]


def test_launch_client_rejects_unknown_scope(client):
    response = client.post("/api/clients/launch", params={"scope": "qoder-cn"})
    assert response.status_code == 400


def test_import_json_auto_detects_workbuddy(client):
    content = json.dumps(
        {"account": {"uid": "u-json-1", "uin": "330000"}, "auth": {}},
        ensure_ascii=False,
    )
    response = client.post("/api/accounts/import-json", json={"content": content})
    assert response.status_code == 200
    body = response.json()
    assert body["created"] is True
    assert body["account"]["scope"] == "workbuddy-cn"
    assert body["account"]["externalId"] == "u-json-1"


def test_import_json_auto_detects_trae(client):
    content = json.dumps(
        {"iCubeAuthInfo://icube-dc:1111222233334444": "dGMFEAAA" + "x" * 100},
        ensure_ascii=False,
    )
    response = client.post("/api/accounts/import-json", json={"content": content})
    assert response.status_code == 200
    body = response.json()
    assert body["account"]["scope"] == "trae-cn"
    assert body["account"]["externalId"] == "1111222233334444"


def test_import_json_trae_persists_name_and_credential_expiry(client):
    """Trae 信封里的昵称与到期时间要落到账号上：界面靠 credentialExpiresAt 显示到期行。"""
    from chaierww.domain.trae_crypto import tc_encrypt

    cloudide = tc_encrypt(
        json.dumps(
            {
                "userId": "2662359380277657",
                "host": "https://api.trae.cn",
                "expiredAt": "2026-11-01T08:34:58.000Z",
                "account": {"username": "用户1473661267"},
            },
            ensure_ascii=False,
        )
    )
    content = json.dumps(
        {
            "iCubeAuthInfo://icube.cloudide": cloudide,
            "iCubeAuthInfo://icube-dc:1111222233334444": "dGMFEAAA" + "x" * 100,
        },
        ensure_ascii=False,
    )
    response = client.post("/api/accounts/import-json", json={"content": content})
    assert response.status_code == 200
    account = response.json()["account"]
    assert account["displayName"] == "用户1473661267"

    # 有效期在列表接口里注入（导入响应只回账号本体，不批量读库）。
    listed = client.get("/api/accounts/merged").json()["accounts"]
    matched = next(item for item in listed if item["id"] == account["id"])
    assert matched["credentialExpiresAt"] == "2026-11-01T08:34:58+00:00"


def test_import_json_unrecognized_is_400(client):
    response = client.post("/api/accounts/import-json", json={"content": "{\"foo\": 1}"})
    assert response.status_code == 400
    assert "识别" in response.json()["detail"]


def test_import_json_reimport_updates_not_creates(client):
    content = json.dumps({"account": {"uid": "u-json-1", "uin": "330000"}, "auth": {}})
    first = client.post("/api/accounts/import-json", json={"content": content})
    assert first.json()["created"] is True
    second = client.post("/api/accounts/import-json", json={"content": content})
    assert second.json()["created"] is False


def test_pool_stability_isolation_and_deadlines(client):
    """1.9.0 三个只读接口与解除隔离的边界；空库也要能稳定返回。"""
    stability = client.get("/api/pool/stability").json()
    assert stability["days"] == 7
    assert stability["items"] == []
    assert client.get("/api/pool/stability?days=5").status_code == 400

    isolation = client.get("/api/pool/isolation").json()
    assert isolation == {"items": [], "active": 0}
    # 没有隔离记录的账号不能假装解除成功
    assert (
        client.post("/api/pool/isolation/release", json={"accountId": "missing"}).status_code
        == 400
    )

    deadlines = client.get("/api/activities/deadlines").json()
    assert deadlines["items"] == []
    assert deadlines["days"] == 3


def test_preferences_defaults_and_roundtrip(client):
    body = client.get("/api/preferences").json()
    # 保活 / 自动签到已收敛到计划任务，常规设置里只剩「切换迁移」与两个自动备份开关。
    assert body == {
        "migrateMemory": True,
        "migrateConnectors": True,
        "migrateSessions": True,
        "migrateProfile": True,
        "migrateWorkspaces": True,
        # 网页版登录态（按账号隔离的 Chromium 分区）随切号迁移，默认开。
        "migrateWebview": True,
        # 会话镜像的后台只读采集，默认开（设置 → 会话同步）。
        "sessionSyncEnabled": True,
        "autoBackup": True,
        # 全局备份的每日自动备份：默认开，开关在设置 → 备份页。
        "autoGlobalBackup": True,
        # 自动备份收录的分区：默认只有不含凭据的 config。
        "autoGlobalParts": ["config"],
        # 首启引导与本地体验数据（0.8.0）。
        "onboardingVersion": 0,
        "onboardingCompleted": [],
        "onboardingDismissedAt": None,
        "firstSwitchAt": None,
        # 切换后自动重启客户端：默认开。
        "relaunchAfterSwitch": True,
        "localMetricsEnabled": True,
        # 号池供给告警阈值：默认健康 2 个、库存 3 天。
        "minHealthyAccounts": 2,
        "minCreditsDays": 3.0,
        # 健康中心自动处置：1.12.0 起默认开，只续期 / 补跑。
        "healthAutoRefresh": True,
        "healthAutoRerun": True,
        # 1.9.0：网关自动隔离默认开、阈值 3 次 / 24 小时；截止雷达提前 3 天。
        "isolationEnabled": True,
        "isolationThreshold": 3,
        "isolationHours": 24,
        "activityDeadlineDays": 3,
    }

    # 局部更新：不传的字段保持原值
    again = client.put(
        "/api/preferences",
        json={"migrateSessions": False, "migrateProfile": False},
    )
    assert again.json() == {
        "migrateMemory": True,
        "migrateConnectors": True,
        "migrateSessions": False,
        "migrateProfile": False,
        "migrateWorkspaces": True,
        "migrateWebview": True,
        "sessionSyncEnabled": True,
        "autoBackup": True,
        "autoGlobalBackup": True,
        "autoGlobalParts": ["config"],
        "onboardingVersion": 0,
        "onboardingCompleted": [],
        "onboardingDismissedAt": None,
        "firstSwitchAt": None,
        "relaunchAfterSwitch": True,
        "localMetricsEnabled": True,
        "minHealthyAccounts": 2,
        "minCreditsDays": 3.0,
        "healthAutoRefresh": True,
        "healthAutoRerun": True,
        # 1.9.0：网关自动隔离默认开、阈值 3 次 / 24 小时；截止雷达提前 3 天。
        "isolationEnabled": True,
        "isolationThreshold": 3,
        "isolationHours": 24,
        "activityDeadlineDays": 3,
    }

    # 自动备份开关能单独关掉，且不影响切换迁移那组
    off = client.put("/api/preferences", json={"autoGlobalBackup": False})
    assert off.json()["autoGlobalBackup"] is False
    assert off.json()["migrateSessions"] is False
    assert off.json()["autoBackup"] is True

    # 持久化：重新读取一致
    assert client.get("/api/preferences").json() == off.json()


def test_preferences_onboarding_state(client):
    """引导状态与本地体验数据开关：字段白名单校验 + 跳过时间不可被 null 清空。"""
    saved = client.put(
        "/api/preferences",
        json={
            "onboardingVersion": 1,
            "onboardingCompleted": ["install", "bogus", "install", "signin"],
            "onboardingDismissedAt": "2026-10-26T09:00:00+08:00",
            "localMetricsEnabled": False,
        },
    ).json()
    assert saved["onboardingVersion"] == 1
    assert saved["onboardingCompleted"] == ["install", "signin"]
    assert saved["onboardingDismissedAt"] == "2026-10-26T09:00:00+08:00"
    assert saved["localMetricsEnabled"] is False

    # 跳过是一次性动作：接口传 null 不会把它清空。
    kept = client.put("/api/preferences", json={"onboardingDismissedAt": None}).json()
    assert kept["onboardingDismissedAt"] == "2026-10-26T09:00:00+08:00"

    # firstSwitchAt 只由切换流程写入，接口传了也不生效。
    manual = client.put(
        "/api/preferences", json={"firstSwitchAt": "2020-01-01T00:00:00+08:00"}
    ).json()
    assert manual["firstSwitchAt"] is None


def test_reset_onboarding_clears_state(client):
    client.put(
        "/api/preferences",
        json={
            "onboardingVersion": 3,
            "onboardingCompleted": ["install", "signin"],
            "onboardingDismissedAt": "2026-10-26T09:00:00+08:00",
        },
    )

    reset = client.put("/api/preferences", json={"resetOnboarding": True}).json()
    assert reset["onboardingDismissedAt"] is None
    assert reset["onboardingCompleted"] == []
    # 同时传旧值也不会把进度带回来：重置优先。
    again = client.put(
        "/api/preferences",
        json={"resetOnboarding": True, "onboardingCompleted": ["install"]},
    ).json()
    assert again["onboardingCompleted"] == []


def test_preferences_onboarding_version_rejects_invalid(client):
    body = client.put("/api/preferences", json={"onboardingVersion": -5}).json()
    assert body["onboardingVersion"] == 0


def test_metrics_events_respect_toggle(client):
    client.put("/api/preferences", json={"localMetricsEnabled": False})
    assert (
        client.post(
            "/api/metrics/events", json={"name": "app_open", "props": {"first": True}}
        ).status_code
        == 204
    )
    assert client.get("/api/metrics/funnel").json()["counts"]["app_open"] == 0

    client.put("/api/preferences", json={"localMetricsEnabled": True})
    client.post("/api/metrics/events", json={"name": "app_open", "props": {"first": True}})
    funnel = client.get("/api/metrics/funnel?days=7").json()
    assert funnel["enabled"] is True
    assert funnel["counts"]["app_open"] == 1
    assert funnel["windowDays"] == 7

    exported = client.get("/api/metrics/export").json()
    assert exported["format"] == "chaierww.metrics"
    assert exported["events"][0]["name"] == "app_open"

    assert client.delete("/api/metrics").json()["removed"] >= 1
    assert client.get("/api/metrics/funnel").json()["counts"]["app_open"] == 0


def test_metrics_unknown_event_is_ignored(client):
    assert client.post("/api/metrics/events", json={"name": "email_sent"}).status_code == 204
    assert client.get("/api/metrics/export").json()["events"] == []


def test_preferences_auto_global_parts_cleaned(client):
    """自动备份分区：只认白名单内的 key，未知的被丢弃，空列表回落 config。"""
    # 勾选含凭据分区（gateway / accounts）后持久化
    saved = client.put(
        "/api/preferences",
        json={"autoGlobalParts": ["config", "gateway", "accounts"]},
    )
    assert saved.json()["autoGlobalParts"] == ["config", "gateway", "accounts"]

    # 掺入未知 key + 重复：去重、丢未知
    cleaned = client.put(
        "/api/preferences",
        json={"autoGlobalParts": ["accounts", "evil", "accounts", "gateway"]},
    )
    assert cleaned.json()["autoGlobalParts"] == ["accounts", "gateway"]

    # 空列表回落默认（不含凭据的 config）
    empty = client.put("/api/preferences", json={"autoGlobalParts": []})
    assert empty.json()["autoGlobalParts"] == ["config"]


def test_client_settings_write_then_restore_from_backup(client, tmp_path):
    """写入自动落的备份必须能从界面恢复：否则「改坏了自己改回来」无从谈起。"""
    from chaierww.domain.client_settings import ClientSettingsService

    settings_file = tmp_path / "client" / "settings.json"
    settings_file.parent.mkdir(parents=True)
    settings_file.write_text('{\n  "autoLaunchDesired": false\n}\n', encoding="utf-8")
    client.app.state.client_settings = ClientSettingsService(
        settings_file, tmp_path / "client-backups"
    )

    snapshot = client.get("/api/client/settings").json()
    written = client.put(
        "/api/client/settings",
        json={
            "updates": {"autoLaunchDesired": True},
            "confirmFingerprint": snapshot["fingerprint"],
        },
    ).json()
    assert written["backupId"]
    assert '"autoLaunchDesired": true' in settings_file.read_text(encoding="utf-8")

    restored = client.post(
        "/api/client/settings/restore", json={"backupId": written["backupId"]}
    )
    assert restored.status_code == 200
    assert '"autoLaunchDesired": false' in settings_file.read_text(encoding="utf-8")
    # 恢复前会把当前内容再备份一次，所以备份点不会因为恢复而减少。
    assert restored.json()["backups"]

    missing = client.post(
        "/api/client/settings/restore", json={"backupId": "settings-not-there"}
    )
    assert missing.status_code == 400


def test_migration_preview_is_read_only(client, tmp_path, monkeypatch):
    """GET /api/migration/preview 只读推演，不写任何文件 / 库 / 台账。"""
    import chaierww.domain.migration as migration_mod
    import chaierww.domain.profile_migration as profile_mod
    import chaierww.domain.session_migration as session_migration_mod
    import chaierww.domain.sessions as sessions_mod

    data = tmp_path / "wb"
    data.mkdir()
    for module in (migration_mod, profile_mod, session_migration_mod, sessions_mod):
        monkeypatch.setattr(module, "workbuddy_data_dir", lambda: data)

    account = _seed_switching(client).account
    response = client.get(
        "/api/migration/preview",
        params={"accountId": account.id, "sourceUid": "u-src"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["valid"] is True
    assert body["targetUid"] == "u-1"
    expected = {"memory", "connectors", "sessions", "profile", "workspaces", "duplicates"}
    assert expected <= set(body)
    # 预检不得落任何文件（无备份目录、无台账）
    assert not (data / "backups").exists()
    assert not (data / "buddy-switch-copy-ledger.json").exists()




def test_oauth_start_returns_verification_uri(client, monkeypatch):
    monkeypatch.setattr(
        client.app.state.oauth,
        "start",
        lambda: {
            "loginId": "wb_test",
            "verificationUri": "https://www.workbuddy.cn/login?state=xyz",
            "expiresIn": 600,
        },
    )
    body = client.post("/api/oauth/start").json()
    assert body["loginId"] == "wb_test"
    assert "login?state=" in body["verificationUri"]


def test_oauth_status_saves_token_account(client, monkeypatch):
    monkeypatch.setattr(
        client.app.state.oauth,
        "poll",
        lambda login_id: {
            "done": True,
            "result": {
                "uid": "oauth-uid-1",
                "nickname": "扫码用户",
                "accessToken": "plain-token",
                "refreshToken": "refresh-token",
                "domain": "www.workbuddy.cn",
                "auth_raw": {},
                "profile_raw": {},
            },
        },
    )
    body = client.get("/api/oauth/status", params={"loginId": "wb_x"}).json()
    assert body["done"] is True
    assert body["result"]["account"]["externalId"] == "oauth-uid-1"
    assert body["result"]["account"]["scope"] == "workbuddy-cn"
    # 凭据是 oauth-token 形态
    from chaierww.domain.switching import decode_payload

    account = client.app.state.repository.get(body["result"]["account"]["id"])
    cred = client.app.state.repository.current_credential(account.id)
    decoded = decode_payload(cred)
    assert decoded.format == "oauth-token"
    assert decoded.account["accessToken"] == "plain-token"


def test_oauth_status_not_done_passthrough(client, monkeypatch):
    monkeypatch.setattr(client.app.state.oauth, "poll", lambda login_id: {"done": False})
    body = client.get("/api/oauth/status", params={"loginId": "wb_y"}).json()
    assert body["done"] is False
    assert "result" not in body


def test_trae_oauth_start_reads_storage(client, monkeypatch):
    adapter = client.app.state.adapters["trae-cn"]
    monkeypatch.setattr(adapter, "read_storage_json", lambda: {"iCubeAuthInfo://icube-dc:x": "b64"})
    monkeypatch.setattr(
        client.app.state.trae_oauth,
        "start",
        lambda storage: {
            "loginId": "trae_test",
            "verificationUri": "https://www.trae.cn/authorization?x=1",
            "expiresIn": 300,
            "port": 17388,
        },
    )
    body = client.post("/api/trae/oauth/start").json()
    assert body["loginId"] == "trae_test"
    assert body["verificationUri"].startswith("https://www.trae.cn/authorization")
    assert body["port"] == 17388


def test_spa_fallback_rejects_path_traversal(tmp_path, monkeypatch):
    """`%2F` 编码的 `..` 会被解码成真实路径，兜底路由不能把 dist 外的文件送出去。"""
    webui = tmp_path / "webui"
    webui.mkdir()
    (webui / "index.html").write_text("INDEX", encoding="utf-8")
    (tmp_path / "secret.txt").write_text("SECRET", encoding="utf-8")
    monkeypatch.setenv("CHAIERWW_WEBUI", str(webui))

    with TestClient(create_app(Settings(home=tmp_path / "home"))) as web:
        assert "SECRET" not in web.get("/..%2Fsecret.txt").text
        assert "SECRET" not in web.get("/%2e%2e/secret.txt").text
        assert "INDEX" in web.get("/accounts").text


def test_entry_page_is_not_cacheable(tmp_path, monkeypatch):
    """入口页必须回源。

    缓存住的 `index.html` 会让升级后的客户端继续引用上一版的 `assets`，
    表现是「版本号已经是新的，界面还是旧的」——0.4.2 的桌面端就踩过。
    """
    webui = tmp_path / "webui"
    webui.mkdir()
    (webui / "index.html").write_text("INDEX", encoding="utf-8")
    monkeypatch.setenv("CHAIERWW_WEBUI", str(webui))

    with TestClient(create_app(Settings(home=tmp_path / "home"))) as web:
        for path in ("/", "/accounts"):
            resp = web.get(path)
            assert "INDEX" in resp.text
            assert "no-store" in resp.headers.get("cache-control", "")


def test_trae_oauth_start_missing_storage(client, monkeypatch):
    adapter = client.app.state.adapters["trae-cn"]
    from chaierww.adapters.base import NotLoggedIn

    def _raise():
        raise NotLoggedIn("未找到登录态文件")

    monkeypatch.setattr(adapter, "read_storage_json", _raise)
    resp = client.post("/api/trae/oauth/start")
    assert resp.status_code == 409


def test_trae_oauth_status_saves_token_account(client, monkeypatch):
    monkeypatch.setattr(
        client.app.state.trae_oauth,
        "poll",
        lambda login_id: {
            "done": True,
            "result": {
                "uid": "1111222233334444",
                "displayName": "Trae 用户",
                "accessToken": "jwt.token.sig",
                "refreshToken": "refresh-token",
                "host": "https://api.trae.cn",
                "deviceId": "1111222233334444",
            },
        },
    )
    body = client.get("/api/trae/oauth/status", params={"loginId": "trae_x"}).json()
    assert body["done"] is True
    assert body["result"]["account"]["externalId"] == "1111222233334444"
    assert body["result"]["account"]["scope"] == "trae-cn"

    from chaierww.domain.switching import decode_payload

    account = client.app.state.repository.get(body["result"]["account"]["id"])
    cred = client.app.state.repository.current_credential(account.id)
    decoded = decode_payload(cred)
    assert decoded.format == "oauth-token"
    assert decoded.account["accessToken"] == "jwt.token.sig"


def test_trae_oauth_cancel(client, monkeypatch):
    monkeypatch.setattr(client.app.state.trae_oauth, "cancel", lambda login_id: True)
    body = client.post("/api/trae/oauth/cancel", params={"loginId": "trae_z"}).json()
    assert body["ok"] is True


def test_account_credits_returns_per_account_map(client, monkeypatch):
    from chaierww.domain.credits import CreditInfo

    seeded = _seed_switching(client, external_id="cred-1", name="积分账号")
    monkeypatch.setattr(
        client.app.state.credits,
        "query_many",
        lambda accounts, force=False: {
            seeded.account.id: CreditInfo(
                available=True, credits=88.5, expires_at=1_800_000_000, expiring_soon=True
            )
        },
    )
    body = client.get("/api/accounts/credits").json()
    item = body["credits"][seeded.account.id]
    assert item["available"] is True
    assert item["credits"] == 88.5
    assert item["expiresAt"] == 1_800_000_000
    assert item["expiringSoon"] is True


def test_account_credits_marks_unavailable_honestly(client, monkeypatch):
    from chaierww.domain.credits import CreditInfo

    seeded = _seed_switching(client, external_id="cred-2", name="信封账号")
    monkeypatch.setattr(
        client.app.state.credits,
        "query_many",
        lambda accounts, force=False: {
            seeded.account.id: CreditInfo(available=False, error="凭据是加密信封")
        },
    )
    body = client.get("/api/accounts/credits").json()
    item = body["credits"][seeded.account.id]
    # 不可查 ≠ 0 积分
    assert item["available"] is False
    assert item["credits"] is None




def test_api_usage_returns_items_and_summary(client, monkeypatch):
    from chaierww.domain.usage import AccountUsage

    seeded = _seed(client, external_id="usage-1", name="用量账号")
    monkeypatch.setattr(
        client.app.state.usage,
        "query_many",
        lambda accounts, force=False: [
            AccountUsage(
                account_id=seeded.account.id,
                display_name="用量账号",
                platform="workbuddy",
                scope="workbuddy-cn",
                detectable=True,
                requests=5,
                credit_consumed=12.5,
            )
        ],
    )
    body = client.get("/api/usage").json()
    assert body["summary"]["totalRequests"] == 5
    account = body["accounts"][0]
    assert account["detectable"] is True
    assert account["requests"] == 5


def test_api_usage_request_turn_returns_dialogue(client, monkeypatch):
    from chaierww.domain.usage_turns import UsageTurn

    seeded = _seed(client, external_id="usage-1", name="用量账号")
    monkeypatch.setattr(
        "chaierww.api.routes.conversations_for_user",
        lambda uid: {"cid-1": ("聊过的会话", "D:/proj")},
    )
    monkeypatch.setattr(
        "chaierww.api.routes.read_turn",
        lambda request_id, allowed=None: UsageTurn(
            request_id=request_id,
            conversation_id="cid-1",
            messages=(
                {"role": "user", "text": "这个页面改一下", "at": 1, "model": None},
                {"role": "assistant", "text": "改好了", "at": 2, "model": "hy4"},
            ),
            available=True,
        ),
    )
    body = client.get(
        "/api/usage/requests/r-1", params={"accountId": seeded.account.id}
    ).json()
    assert body["found"] is True
    assert body["conversationId"] == "cid-1"
    assert body["title"] == "聊过的会话"
    assert [m["role"] for m in body["messages"]] == ["user", "assistant"]


def test_api_usage_request_turn_rejects_other_account(client, monkeypatch):
    from chaierww.domain.usage_turns import UsageTurn

    seeded = _seed(client, external_id="usage-1", name="用量账号")
    monkeypatch.setattr(
        "chaierww.api.routes.conversations_for_user", lambda uid: {"cid-1": ("标题", "/w")}
    )
    monkeypatch.setattr(
        "chaierww.api.routes.read_turn",
        lambda request_id, allowed=None: UsageTurn(
            request_id=request_id,
            conversation_id="cid-other",
            messages=(),
            available=True,
        ),
    )
    body = client.get(
        "/api/usage/requests/r-1", params={"accountId": seeded.account.id}
    ).json()
    assert body["found"] is False
    assert body["messages"] == []
    assert "不属于" in body["error"]


def test_api_conversation_messages_checks_ownership(client, monkeypatch):
    """会话不属于该账号时必须 404，避免凭会话 id 越权读别人的聊天记录。"""
    seeded = _seed(client, external_id="sess-1", name="会话账号")

    monkeypatch.setattr(
        "chaierww.api.routes.conversation_owner", lambda cid: "someone-else"
    )
    response = client.get(f"/api/sessions/{seeded.account.id}/cid-1/messages")
    assert response.status_code == 404
    assert "不属于" in response.json()["detail"]


def test_api_conversation_messages_returns_transcript(client, monkeypatch):
    seeded = _seed(client, external_id="sess-1", name="会话账号")

    monkeypatch.setattr(
        "chaierww.api.routes.conversation_owner", lambda cid: "sess-1"
    )
    monkeypatch.setattr(
        "chaierww.api.routes.read_conversation_messages",
        lambda cid: [
            {"role": "user", "text": "你好", "at": 1000, "model": None},
            {"role": "assistant", "text": "你好呀", "at": 2000, "model": "glm-5"},
        ],
    )
    body = client.get(f"/api/sessions/{seeded.account.id}/cid-1/messages").json()
    assert [item["role"] for item in body["messages"]] == ["user", "assistant"]
    assert body["messages"][1]["text"] == "你好呀"
    assert body["conversationId"] == "cid-1"


def test_schedules_lists_all_tasks(client):
    """十一个任务：保活 / 签到 / 全部活动 / 派猫猫派出 / 派猫猫回领 / 凭据续期 /
    会话镜像 / 上游雷达 / 供给聚合 / 健康自动处置 / 批量策略。"""
    tasks = client.get("/api/schedules").json()["tasks"]
    assert [item["key"] for item in tasks] == [
        "keepalive",
        "checkin",
        "activity_run",
        "travel_depart",
        "travel_claim",
        "credential_refresh",
        "session_sync",
        "upstream_watch",
        "pool_supply",
        "health_auto",
        "pool_playbook",
    ]
    assert {"enabled", "times", "jitterMinutes", "accountIds", "lastRunAt", "nextRunAt"} <= set(
        tasks[0]
    )
    # 派猫猫两个阶段默认关，且默认时点是「上午派、下午领」
    by_key = {item["key"]: item for item in tasks}
    assert by_key["travel_depart"]["enabled"] is False
    assert by_key["travel_depart"]["times"] == ["09:30"]
    assert by_key["travel_claim"]["times"] == ["15:30"]


def test_health_events_snapshot_and_ack(client):
    """健康事件流：只看本地信号，未知事件与未知动作都必须被拒绝。"""
    body = client.get("/api/health/events").json()
    assert set(body) == {"items", "summary", "checkedAt"}
    assert {"open", "acked", "snoozed", "resolved", "unhandled"} <= set(body["summary"])
    # 空号池也会有一条「供给不足」，但具体条数取决于本机环境，只验结构。
    for item in body["items"]:
        assert {"id", "kind", "severity", "state", "actions", "evidence"} <= set(item)

    assert client.post("/api/health/events/bulk", json={"ids": [], "op": "ack"}).json()["done"] == 0
    assert client.post("/api/health/events/missing/ack").status_code == 400
    assert (
        client.post("/api/health/events/missing/act", json={"action": "x"}).status_code
        == 400
    )
    assert client.get("/api/health/events?state=bogus").status_code == 400


def test_health_auto_actions_and_dispose(client, monkeypatch):
    """自动处置对外只暴露「记录 + 立即执行」两个入口；默认开启，结果结构稳定。"""
    body = client.get("/api/health/auto-actions?limit=5").json()
    assert set(body) == {"items", "total", "checkedAt"}

    result = client.post("/api/health/auto-dispose").json()
    assert {"enabled", "busy", "refreshed", "rerunPairs"} <= set(result)
    assert result["enabled"] is True
    assert result["busy"] is False

    # 用户显式点「立即处置」时带 force=true：开关关着也要执行这一轮。
    calls: dict[str, bool] = {}

    def _fake_dispose(*, force: bool = False) -> dict:
        calls["force"] = force
        return {"enabled": True, "busy": False, "message": "ok"}

    monkeypatch.setattr(client.app.state.health, "auto_dispose", _fake_dispose)
    assert client.post("/api/health/auto-dispose?force=true").json()["message"] == "ok"
    assert calls["force"] is True

    # limit 越界由服务端收敛，不返回 400 —— 它只是展示上限，不是用户输入错误。
    assert client.get("/api/health/auto-actions?limit=0").status_code == 200


def test_pool_checkup_contract(client, monkeypatch):
    """一键体检：分段采集失败互不阻断；fix=true 必须用 force 走显式修复。"""
    account = _seed(client).account
    probes = client.app.state.login_probes
    lifecycle = client.app.state.credential_lifecycle
    pool_health = client.app.state.pool_health
    isolation = client.app.state.isolation
    health = client.app.state.health

    monkeypatch.setattr(
        probes,
        "probe",
        lambda ids: {
            "items": [
                {
                    "accountId": ids[0],
                    "displayName": "账号甲",
                    "scope": "workbuddy-cn",
                    "state": "invalid",
                    "detail": "登录态已失效",
                    "checkedAt": "",
                }
            ],
            "total": 1,
            "valid": 0,
            "invalid": 1,
            "blocked": 0,
        },
    )

    class _FakeResult:
        def payload(self):
            return {
                "accountId": account.id,
                "displayName": "账号甲",
                "scope": "workbuddy-cn",
                "status": "transient",
                "detail": "验活失败",
            }

    monkeypatch.setattr(lifecycle, "sweep", lambda accounts, mode=None: [_FakeResult()])
    monkeypatch.setattr(
        lifecycle,
        "summary",
        lambda results: {
            "total": 1,
            "refreshed": 0,
            "ok": 0,
            "noop": 0,
            "reloginRequired": 0,
            "unsupported": 0,
            "failed": 1,
        },
    )
    monkeypatch.setattr(
        pool_health,
        "health",
        lambda: {
            "accounts": 1,
            "healthyAccounts": 0,
            "expiring24h": 0,
            "cooling": 0,
            "creditsDays": None,
            "successRate24h": None,
            "thresholds": {"minHealthyAccounts": 2, "minCreditsDays": 3},
            "alerts": [],
            "checkedAt": "",
        },
    )
    monkeypatch.setattr(isolation, "items", lambda: [])

    called: dict[str, object] = {}

    def _fake_dispose(**kwargs):
        called["force"] = kwargs.get("force")
        return {
            "enabled": True,
            "busy": False,
            "refreshed": 0,
            "rerunPairs": 0,
            "rerunSummary": None,
        }

    monkeypatch.setattr(health, "auto_dispose", _fake_dispose)

    report = client.post("/api/pool/checkup", json={"fix": True}).json()
    assert {
        "startedAt",
        "finishedAt",
        "durationMs",
        "accounts",
        "login",
        "credential",
        "supply",
        "isolation",
        "fix",
        "issues",
        "errors",
    } <= set(report)
    assert [item["accountId"] for item in report["accounts"]] == [account.id]
    assert {item["kind"] for item in report["issues"]} == {"login_invalid"}
    # 上游抖动只进「未判定」计数，不生成事项。
    assert report["credential"]["undetermined"] == 1
    # 显式点「体检并修复」才允许绕过偏好里的关闭态。
    assert called["force"] is True

    bad = client.post("/api/pool/checkup", json={"accountIds": ["ghost"]})
    assert bad.status_code == 400
    assert "ghost" in bad.json()["detail"]


def test_schedules_update_times_and_jitter(client):
    account_id = _seed(client).account.id
    body = client.put(
        "/api/schedules/keepalive",
        json={"times": ["07:30", "19:00"], "jitterMinutes": 5, "accountIds": [account_id]},
    ).json()["task"]
    assert body["times"] == ["07:30", "19:00"]
    assert body["jitterMinutes"] == 5
    assert body["accountIds"] == [account_id]

    # 前一次改动已落盘，再读一次一致。
    again = client.get("/api/schedules").json()["tasks"][0]
    assert again["times"] == ["07:30", "19:00"]


def test_schedules_reject_unknown_account_ids(client):
    """范围里写不存在的 id 会被静默跑空 —— 这里明确拒绝并列出坏 id。"""
    _seed(client)
    response = client.put("/api/schedules/keepalive", json={"accountIds": ["ghost-id"]})
    assert response.status_code == 400
    assert "ghost-id" in response.json()["detail"]

    # 拒绝之后状态不能被写坏：范围仍是「全部账号」。
    task = {item["key"]: item for item in client.get("/api/schedules").json()["tasks"]}
    assert task["keepalive"]["accountIds"] == []


def test_schedules_update_rejects_bad_times(client):
    response = client.put("/api/schedules/keepalive", json={"times": ["25:00"]})
    assert response.status_code == 400


def test_schedules_are_the_only_owner_of_keepalive_and_checkin(client):
    """保活 / 签到只归计划任务管；常规设置里不再有第二套镜像开关。

    默认值：保活与签到默认开启（原先由常规设置的偏好给出同样的默认值），
    全部活动也是默认开启（用户仍可在设置里单独关掉）。
    """

    def tasks() -> dict[str, dict]:
        return {item["key"]: item for item in client.get("/api/schedules").json()["tasks"]}

    initial = tasks()
    assert initial["keepalive"]["enabled"] is True
    assert initial["checkin"]["enabled"] is True
    assert initial["activity_run"]["enabled"] is True

    client.put("/api/schedules/checkin", json={"enabled": False})
    assert tasks()["checkin"]["enabled"] is False
    # 常规设置里不该再冒出 autoCheckin 这个键。
    assert "autoCheckin" not in client.get("/api/preferences").json()

    # 反过来也不成立：改常规设置不会影响计划任务（多给的老字段直接被忽略）。
    client.put(
        "/api/preferences",
        json={"migrateSessions": False, "keepalive": True, "autoCheckin": True},
    )
    assert tasks()["checkin"]["enabled"] is False
    assert tasks()["keepalive"]["enabled"] is True


def test_schedule_run_now_reports_result(client):
    body = client.post("/api/schedules/keepalive/run-now").json()
    assert body["key"] == "keepalive"
    assert body["lastRunAt"]
    assert body["result"]
    # 空号池不应触发任何上游请求，只如实回报「跳过」。
    assert "没有可用账号" in body["result"]
    assert body["task"]["lastResult"] == body["result"]


# ---------- 概览待处理清单 ----------


def _seed_id(client: TestClient, state=None) -> str:
    """建一个账号并（可选）把它设成给定凭据状态，返回 account id。"""
    from chaierww.domain.accounts.models import CredentialState

    _seed(client)
    account_id = client.get("/api/accounts", params={"scope": SCOPE}).json()["accounts"][0]["id"]
    if state is not None:
        assert isinstance(state, CredentialState)
        client.app.state.repository.set_credential_state(account_id, state)
    return account_id


def _stub_overview(client, monkeypatch, *, detected, credits, clients) -> None:
    """三类数据源全部打桩：这一屏绝不能真去访问上游。

    同时停掉后台调度并清空历史：概览会把「计划任务失败」也列为待处理，
    后台 tick 在本机 / CI 的触发时机不同，会给出随机条目。
    """
    scheduler = client.app.state.scheduler
    scheduler.stop()
    with scheduler._lock:
        for key, task in list(scheduler._tasks.items()):
            scheduler._tasks[key] = replace(task, history=())
    monkeypatch.setattr(
        client.app.state.activities, "detect", lambda accounts, force=False: list(detected)
    )
    monkeypatch.setattr(
        client.app.state.credits, "query_many", lambda accounts, force=False: dict(credits)
    )
    monkeypatch.setattr("chaierww.api.routes._detection_items", lambda request: list(clients))


def _pending_activity(account_id: str, *, done: bool = False):
    from chaierww.domain.activities import STATE_DONE, STATE_TODO, AccountActivities, ActivityItem

    return AccountActivities(
        account_id=account_id,
        display_name="账号甲",
        platform="workbuddy",
        scope=SCOPE,
        detectable=True,
        items=(
            ActivityItem(
                key="workbuddy.daily_checkin",
                platform="workbuddy",
                group="daily",
                title="每日签到",
                state=STATE_DONE if done else STATE_TODO,
                automatable=True,
            ),
        ),
    )


def _client_row(*, installed: bool = True, running: bool = True) -> dict:
    return {
        "scope": SCOPE,
        "platform": "workbuddy",
        "label": "WorkBuddy 国内版",
        "installed": installed,
        "running": running,
        "loggedIn": True,
        "stateDir": None,
        "appPath": None,
        "message": "",
        "currentAccountId": None,
        "downloadUrl": None,
    }


def test_overview_actionables_splits_four_sources(client, monkeypatch):
    from chaierww.domain.accounts.models import CredentialState
    from chaierww.domain.credits import CreditInfo

    account_id = _seed_id(client, CredentialState.RELOGIN_REQUIRED)
    _stub_overview(
        client,
        monkeypatch,
        detected=[_pending_activity(account_id)],
        credits={account_id: CreditInfo(available=True, credits=88.0, expiring_soon=True)},
        clients=[_client_row(installed=True, running=False)],
    )

    body = client.get("/api/overview/actionables").json()
    assert set(body) == {"items", "pulse", "campaigns", "activityBriefs"}
    # 号池卡片复用同一份检测结果，不再单独请求 /api/activities。
    assert body["activityBriefs"][account_id] == {
        "total": 1,
        "done": 0,
        "automated": 1,
        "manual": 0,
        "states": ["auto"],
    }
    by_kind = {item["kind"]: item for item in body["items"]}
    assert set(by_kind) == {
        "credential",
        "checkin",
        "credits_expiring",
        "quota_low",
        "client_offline",
        # 这个用例只种了 1 个号，健康数低于默认阈值 2，供给告警应当出现。
        "pool_supply",
    }

    assert by_kind["credential"]["severity"] == "high"
    assert by_kind["credential"]["accountId"] == account_id
    # 需重新登录：发起不了续期，直接落到这个号的卡片上。
    assert by_kind["credential"]["action"] == {
        "type": "navigate",
        "to": f"/accounts?risk=credential&account={account_id}",
    }

    assert by_kind["checkin"]["accountId"] == account_id
    assert by_kind["checkin"]["action"] == {
        "type": "run",
        "endpoint": "/activities/run",
        "accountIds": [account_id],
    }

    assert by_kind["credits_expiring"]["detail"].startswith("账号甲")
    assert by_kind["credits_expiring"]["action"] == {
        "type": "navigate",
        "to": f"/usage?tab=compare&account={account_id}",
    }

    # 客户端按平台报一次，不带 accountId；动作是一键启动该客户端。
    assert by_kind["client_offline"]["accountId"] is None
    assert by_kind["client_offline"]["action"] == {
        "type": "run",
        "endpoint": "/clients/launch",
        "scope": SCOPE,
        "accountIds": [],
    }

    # 高优先级排最前。
    assert body["items"][0]["kind"] == "credential"


def test_overview_actionables_reports_schedule_failure(client, monkeypatch):
    from datetime import UTC, datetime, timedelta

    account_id = _seed_id(client)
    _stub_overview(client, monkeypatch, detected=[], credits={}, clients=[])

    scheduler = client.app.state.scheduler
    scheduler.stop()  # 停掉后台 tick，避免真实执行在断言前追加一条成功记录
    base = datetime.now(UTC) - timedelta(minutes=10)
    scheduler._mark("checkin", at=base, result="失败 2", meta={"failed": 2})
    scheduler._mark(
        "checkin", at=base + timedelta(minutes=5), result="失败 1", meta={"failed": 1}
    )

    body = client.get("/api/overview/actionables").json()
    by_kind = {item["kind"]: item for item in body["items"]}
    assert "schedule:checkin" in by_kind
    item = by_kind["schedule:checkin"]
    # 连续两次 failed > 0：不是偶发，按高优先级报。
    assert item["severity"] == "high"
    assert item["taskKey"] == "checkin"
    assert item["accountId"] is None
    assert item["action"] == {"type": "navigate", "to": "/settings?tab=schedule"}
    assert account_id  # 账号存在也不影响任务级待办

    # 停用后的任务不再进清单：用户已主动关掉，就不该反复提醒。
    scheduler.set_enabled("checkin", False)
    body = client.get("/api/overview/actionables").json()
    assert not any(entry["kind"] == "schedule:checkin" for entry in body["items"])


def test_overview_actionables_unverified_checks_login(client, monkeypatch):
    from chaierww.domain.accounts.models import CredentialState

    account_id = _seed_id(client, CredentialState.UNVERIFIED)
    _stub_overview(
        client,
        monkeypatch,
        detected=[],
        credits={},
        clients=[_client_row()],
    )

    body = client.get("/api/overview/actionables").json()
    item = next(entry for entry in body["items"] if entry["kind"] == "credential")
    # 没校验过的号：先验活一次，不直接要求重登。
    assert item["action"] == {
        "type": "run",
        "endpoint": "/credentials/refresh",
        "mode": "check",
        "accountIds": [account_id],
    }


def test_overview_actionables_reports_credential_expiry(client, monkeypatch):
    from datetime import UTC, datetime, timedelta

    from chaierww.domain.accounts.models import CredentialState
    from chaierww.domain.switching import encode_token_payload

    now = datetime.now(UTC)
    expired = client.app.state.repository.upsert(
        scope=SCOPE,
        external_id="u-expired",
        display_name="过期号",
        credential=encode_token_payload(
            {"uid": "u-expired", "accessToken": "a", "refreshToken": "b"}
        ),
        credential_kind="oauth_token",
        expires_at=(now - timedelta(hours=2)).replace(microsecond=0).isoformat(),
    ).account
    expiring = client.app.state.repository.upsert(
        scope=SCOPE,
        external_id="u-expiring",
        display_name="临期号",
        credential=encode_token_payload({"uid": "u-expiring", "accessToken": "c"}),
        credential_kind="oauth_token",
        expires_at=(now + timedelta(days=2)).replace(microsecond=0).isoformat(),
    ).account
    # 新导入的号默认是 unverified，那条规则由上面第 1 类负责，这里要先置为可用。
    for account in (expired, expiring):
        client.app.state.repository.set_credential_state(account.id, CredentialState.USABLE)

    _stub_overview(client, monkeypatch, detected=[], credits={}, clients=[_client_row()])

    body = client.get("/api/overview/actionables").json()
    by_kind = {item["kind"]: item for item in body["items"]}
    assert set(by_kind) == {"credential_expired", "credential_expiring", "pool_supply"}

    expired_item = by_kind["credential_expired"]
    assert expired_item["severity"] == "high"
    assert expired_item["accountId"] == expired.id
    # 有 refreshToken 的号：直接一键续期；必须 force，due 在过期后不会真正换令牌。
    assert "「续期」" in expired_item["detail"]
    assert expired_item["action"] == {
        "type": "run",
        "endpoint": "/credentials/refresh",
        "mode": "force",
        "accountIds": [expired.id],
    }

    expiring_item = by_kind["credential_expiring"]
    assert expiring_item["severity"] == "warn"
    assert expiring_item["accountId"] == expiring.id
    assert "还剩 2 天到期" in expiring_item["detail"]
    # 没有 refreshToken 的号：如实说明只能重新扫码，不承诺自动续期。
    assert "重新扫码登录" in expiring_item["detail"]
    assert expiring_item["action"] == {
        "type": "navigate",
        "to": f"/accounts?risk=credential&account={expiring.id}",
    }

    assert body["pulse"]["credentialExpired"] == 1
    assert body["pulse"]["credentialExpiring"] == 1


def test_overview_actionables_empty_when_all_clear(client, monkeypatch):
    from chaierww.domain.accounts.models import CredentialState
    from chaierww.domain.credits import CreditInfo

    account_id = _seed_id(client, CredentialState.USABLE)
    # 本用例只有一个号：把供给下限调到 0，避免「健康账号不足」这条与本次断言无关的告警。
    client.put("/api/preferences", json={"minHealthyAccounts": 0})
    _stub_overview(
        client,
        monkeypatch,
        detected=[_pending_activity(account_id, done=True)],
        credits={account_id: CreditInfo(available=True, credits=500.0, expiring_soon=False)},
        clients=[_client_row(installed=True, running=True)],
    )

    body = client.get("/api/overview/actionables").json()
    assert body["items"] == []
    # 速览是只读汇总：活动全部完成、积分正常、客户端在线、网关无流量。
    assert body["pulse"]["activityActionable"] == 0
    assert body["pulse"]["activityDone"] == 1
    assert body["pulse"]["creditsExpiring"] == 0
    assert body["pulse"]["credentialExpired"] == 0
    assert body["pulse"]["credentialExpiring"] == 0
    assert body["pulse"]["clientsRunning"] == 1
    assert body["pulse"]["gateway"]["requests"] == 0


def test_overview_actionables_is_read_only(client, monkeypatch):
    from chaierww.domain.accounts.models import CredentialState
    from chaierww.domain.credits import CreditInfo

    account_id = _seed_id(client, CredentialState.RELOGIN_REQUIRED)
    _stub_overview(
        client,
        monkeypatch,
        detected=[_pending_activity(account_id)],
        credits={account_id: CreditInfo(available=True, credits=88.0, expiring_soon=True)},
        clients=[_client_row(installed=True, running=False)],
    )

    history_before = client.get("/api/switch/history").json()
    # 不传 scope 也必须是正常响应：合并号池的界面拿不到单一平台。
    assert "jobs" in history_before
    backups_before = client.get("/api/backups").json()
    accounts_before = client.get("/api/accounts/merged").json()["accounts"]

    assert client.get("/api/overview/actionables").json()["items"]

    # 清单是只读聚合：不切号、不备份、不改账号。
    assert client.get("/api/switch/history").json() == history_before
    assert client.get("/api/backups").json() == backups_before
    assert client.get("/api/accounts/merged").json()["accounts"] == accounts_before


def test_restore_snapshot_overwrites_state_and_keeps_safety_backup(
    client, tmp_path, monkeypatch
):
    """恢复：先校验、再给当前状态落一份「恢复前」快照，最后才覆盖客户端目录。"""
    import shutil

    adapter = client.app.state.adapters[SCOPE]
    state = tmp_path / "client-state"
    state.mkdir()
    (state / "login.json").write_text('{"uid": "u-1"}', encoding="utf-8")

    monkeypatch.setattr(adapter, "state_dir", lambda: state)
    monkeypatch.setattr(adapter, "is_running", lambda: False)

    created = client.post("/api/backups", json={"scope": SCOPE, "note": "手动备份"}).json()
    assert created["fileCount"] == 1

    # 备份之后把当前状态改脏：恢复应把它还原成快照里的内容。
    (state / "login.json").write_text('{"uid": "u-2"}', encoding="utf-8")

    def _restore_from(source_dir):
        for item in source_dir.iterdir():
            if item.is_file():
                shutil.copy2(item, state / item.name)

    monkeypatch.setattr(adapter, "restore_from", _restore_from)

    response = client.post(f"/api/backups/{created['id']}/restore")
    assert response.status_code == 200
    assert (state / "login.json").read_text(encoding="utf-8") == '{"uid": "u-1"}'

    safety_id = response.json()["safetySnapshotId"]
    assert safety_id
    # 恢复成功后，pre-restore 安全快照立即删除，不堆积常驻快照；
    # 列表里只剩最初那份手动备份。
    listed = client.get("/api/backups", params={"scope": SCOPE}).json()["snapshots"]
    ids = {item["id"] for item in listed}
    assert safety_id not in ids
    assert created["id"] in ids


def test_restore_rejects_corrupted_snapshot(client, tmp_path, monkeypatch):
    """校验不过的快照不允许覆盖：损坏的备份比没有备份更危险。"""
    adapter = client.app.state.adapters[SCOPE]
    state = tmp_path / "client-state"
    state.mkdir()
    (state / "login.json").write_text('{"uid": "u-1"}', encoding="utf-8")

    monkeypatch.setattr(adapter, "state_dir", lambda: state)
    monkeypatch.setattr(adapter, "is_running", lambda: False)
    monkeypatch.setattr(adapter, "restore_from", lambda _source: None)

    created = client.post("/api/backups", json={"scope": SCOPE}).json()
    snapshot = client.app.state.backups.get(created["id"])
    (snapshot.directory / "login.json").write_text('{"uid": "tampered"}', encoding="utf-8")

    response = client.post(f"/api/backups/{created['id']}/restore")
    assert response.status_code == 500
    assert "校验" in response.json()["detail"]
    # 校验失败时一个字节都不该动。
    assert (state / "login.json").read_text(encoding="utf-8") == '{"uid": "u-1"}'


def test_export_account_bundle_contains_credentials(client):
    """导出物必须带解密后的凭据：没有凭据的包导回去也切不了号。"""
    import json

    seeded = _seed(client, external_id="u-1", name="账号甲", token="tok-a")
    client.app.state.repository.update_note(seeded.account.id, "主号")

    response = client.post("/api/accounts/export", json={"accountIds": [seeded.account.id]})
    assert response.status_code == 200
    bundle = response.json()
    assert bundle["format"] == "chaierww.accounts"
    # v2 在 v1 的基础上多带 group / lastUsedAt，导入端仍然兼容 v1。
    assert bundle["version"] == 2
    assert bundle["skipped"] == 0
    entry = bundle["accounts"][0]
    assert entry["externalId"] == "u-1"
    assert entry["displayName"] == "账号甲"
    assert entry["note"] == "主号"
    assert entry["credentialKind"] == "session"
    assert entry["credential"] == {"access_token": "tok-a"}
    # 凭据是明文，能重新封成合法 JSON 文本（导入侧直接读它）。
    assert json.loads(json.dumps(entry["credential"]))["access_token"] == "tok-a"


def test_export_requires_explicit_selection(client):
    _seed(client)
    response = client.post("/api/accounts/export", json={"accountIds": []})
    assert response.status_code == 400
    assert "选择" in response.json()["detail"]


def test_import_bundle_restores_account_and_note(client):
    """导出 → 删除 → 导回：账号回到号池、备注保留、凭据状态回到未验证。"""
    import json

    seeded = _seed(client, external_id="u-1", name="账号甲", token="tok-a")
    client.app.state.repository.update_note(seeded.account.id, "主号")
    bundle = client.post(
        "/api/accounts/export", json={"accountIds": [seeded.account.id]}
    ).json()

    client.delete(f"/api/accounts/{seeded.account.id}")

    response = client.post(
        "/api/accounts/import-bundle", json={"content": json.dumps(bundle)}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["imported"] == 1
    assert body["restored"] == 1
    assert body["failed"] == 0

    account = client.app.state.repository.get(seeded.account.id)
    assert account.is_deleted is False
    assert account.note == "主号"
    assert account.credential_state.value == "unverified"
    assert account.source == "json_bundle"
    kind, credential = client.app.state.repository.credential_record(account.id)
    assert kind == "session"
    assert credential == {"access_token": "tok-a"}


def test_import_bundle_skips_bad_entries_but_keeps_good_ones(client):
    """一个坏条目只废掉它自己，不让整包都导不进去。"""
    import json

    good = _seed(client, external_id="u-1", name="账号甲", token="tok-a")
    bundle = client.post("/api/accounts/export", json={"accountIds": [good.account.id]}).json()
    bundle["accounts"].append(
        {
            "scope": SCOPE,
            "externalId": "u-9",
            "displayName": "",
            "credentialKind": "session",
            "credential": {"access_token": "tok-x"},
        }
    )

    response = client.post(
        "/api/accounts/import-bundle", json={"content": json.dumps(bundle)}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["imported"] == 1
    assert body["failed"] == 1
    assert "第 2 条" in body["errors"][0]


def test_import_bundle_rejects_foreign_json(client):
    response = client.post(
        "/api/accounts/import-bundle",
        json={"content": '{"foo": "bar"}'},
    )
    assert response.status_code == 400
    assert "本工具导出" in response.json()["detail"]


def test_export_flags_missing_refresh_token(client):
    """导出包里有凭据 ≠ 导回去能长期用：缺 refresh token 的号必须被标出来。"""
    seeded = _seed(client, external_id="u-1", name="账号甲", token="tok-a")

    bundle = client.post("/api/accounts/export", json={"accountIds": [seeded.account.id]}).json()

    assert bundle["accounts"][0]["refreshTokenMissing"] is True


def test_export_does_not_flag_complete_credential(client):
    from chaierww.domain.switching import encode_token_payload

    seeded = client.app.state.repository.upsert(
        scope=SCOPE,
        external_id="u-2",
        display_name="完整号",
        credential=encode_token_payload(
            {"uid": "u-2", "accessToken": "a", "refreshToken": "b"}
        ),
        credential_kind="oauth_token",
    )

    bundle = client.post("/api/accounts/export", json={"accountIds": [seeded.account.id]}).json()

    assert bundle["accounts"][0]["refreshTokenMissing"] is False


def test_credential_health_lists_only_accounts_with_gaps(client):
    from chaierww.domain.switching import encode_token_payload

    _seed(client, external_id="u-1", name="缺 refresh")
    client.app.state.repository.upsert(
        scope=SCOPE,
        external_id="u-2",
        display_name="完整号",
        credential=encode_token_payload(
            {"uid": "u-2", "accessToken": "a", "refreshToken": "b"}
        ),
        credential_kind="oauth_token",
    )

    body = client.get("/api/accounts/credential-health").json()

    assert body["withGaps"] == 1
    # 健康度接口返回全部号：正常的号也要能看到，只是不打「有缺口」标记。
    rows = {item["displayName"]: item for item in body["accounts"]}
    assert set(rows) == {"缺 refresh", "完整号"}
    assert rows["缺 refresh"]["healthy"] is False
    assert rows["缺 refresh"]["gaps"] == ["refreshToken"]
    assert rows["完整号"]["healthy"] is True
    # 体检接口只回答「缺什么」，不能顺手把凭据内容带出来。
    assert "credential" not in rows["缺 refresh"]


def test_credential_health_does_not_flag_raw_file_envelope(client):
    """raw-file（客户端登录态原文信封）不该被判「缺 refresh token」。

    refresh token 藏在 DPAPI 加密信封里，工具不解密，「不可查」≠「缺」。
    只有 oauth-token（扫码明文）且确实没有 refreshToken 的号才该报缺口。
    """
    from chaierww.domain.switching import encode_payload

    # raw-file 信封账号：顶层只有 format/encoding/data，没有明文 accessToken/refreshToken。
    client.app.state.repository.upsert(
        scope=SCOPE,
        external_id="u-env",
        display_name="信封号",
        credential=encode_payload(b'{"account": {"uid": "u-env"}}'),
        credential_kind="session",
    )

    body = client.get("/api/accounts/credential-health").json()

    # 信封账号不该出现在「有缺口」的列表里，但应作为健康号返回。
    assert body["withGaps"] == 0
    assert [item["healthy"] for item in body["accounts"]] == [True]


# ---------- 回收站：永久删除 / 清空 ----------


@pytest.fixture
def isolated_snapshots(tmp_path, monkeypatch):
    """把网页版快照根目录指到 tmp_path。

    `webview_state.snapshot_root()` 读的是 `Path.home()/.chaierww/webview`，
    不受 `Settings.home` 影响；不隔离的话永久删除会去动用户真实数据。
    """
    from chaierww.domain import webview_state

    root = tmp_path / "webview"
    root.mkdir()
    monkeypatch.setattr(webview_state, "snapshot_root", lambda: root)
    return root


def _seed_trash(client, *, external_id: str, name: str, snapshot_root=None) -> str:
    """建一个已进回收站的账号（可选：先给它造一份本机网页快照）。"""
    seeded = _seed(client, external_id=external_id, name=name)
    if snapshot_root is not None:
        target = snapshot_root / external_id / "lexiang-auth" / "Network"
        target.mkdir(parents=True, exist_ok=True)
        (target / "Cookies").write_text("cookie", encoding="utf-8")
    client.delete(f"/api/accounts/{seeded.account.id}")
    return seeded.account.id


def test_permanent_delete_purges_credentials_and_snapshot(client, isolated_snapshots):
    account_id = _seed_trash(
        client, external_id="u-p1", name="待永删", snapshot_root=isolated_snapshots
    )
    assert (isolated_snapshots / "u-p1").is_dir()

    response = client.delete(f"/api/accounts/{account_id}/permanent")

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["displayName"] == "待永删"
    assert body["snapshotRemoved"] is True
    assert body["warnings"] == []
    # 快照删掉了
    assert (isolated_snapshots / "u-p1").exists() is False
    # 账号与凭据都没了（凭据靠外键级联）
    conn = client.app.state.repository._conn
    assert conn.execute("SELECT COUNT(*) AS n FROM accounts").fetchone()["n"] == 0
    assert conn.execute("SELECT COUNT(*) AS n FROM credentials").fetchone()["n"] == 0


def test_permanent_delete_rejects_account_still_in_pool(client, isolated_snapshots):
    seeded = _seed(client, external_id="u-active", name="在用号")

    response = client.delete(f"/api/accounts/{seeded.account.id}/permanent")

    assert response.status_code == 409
    assert "不在回收站" in response.json()["detail"]
    # 没删成，号还在
    assert len(client.get("/api/accounts", params={"scope": SCOPE}).json()["accounts"]) == 1


def test_permanent_delete_missing_account_is_404(client, isolated_snapshots):
    assert client.delete("/api/accounts/no-such-id/permanent").status_code == 404


def test_clear_recycle_bin_returns_zero_when_empty(client, isolated_snapshots):
    body = client.post("/api/accounts/recycle-bin/purge").json()

    assert body == {"purged": 0, "accounts": [], "failed": [], "warnings": []}


def test_clear_recycle_bin_purges_all(client, isolated_snapshots):
    _seed_trash(client, external_id="u-a", name="甲", snapshot_root=isolated_snapshots)
    _seed_trash(client, external_id="u-b", name="乙", snapshot_root=isolated_snapshots)

    body = client.post("/api/accounts/recycle-bin/purge").json()

    assert body["purged"] == 2
    assert sorted(item["displayName"] for item in body["accounts"]) == ["乙", "甲"]
    assert body["failed"] == []
    conn = client.app.state.repository._conn
    assert conn.execute("SELECT COUNT(*) AS n FROM credentials").fetchone()["n"] == 0
    assert client.get("/api/accounts/recycle-bin").json()["accounts"] == []


def test_clear_recycle_bin_reports_partial_failure(client, isolated_snapshots, monkeypatch):
    """一个号删不掉，不该让整批 500：其余照删，失败原因如实返回。"""
    from chaierww.domain.accounts.service import AccountInUseError

    _seed_trash(client, external_id="u-ok", name="能删的", snapshot_root=isolated_snapshots)
    stuck = _seed_trash(
        client, external_id="u-stuck", name="删不掉的", snapshot_root=isolated_snapshots
    )

    real_purge = client.app.state.accounts.purge

    def fake_purge(account_id):
        if account_id == stuck:
            raise AccountInUseError("该账号正在客户端中使用，请先切换到其他账号再删除")
        return real_purge(account_id)

    monkeypatch.setattr(client.app.state.accounts, "purge", fake_purge)

    body = client.post("/api/accounts/recycle-bin/purge").json()

    assert body["purged"] == 1
    assert [item["displayName"] for item in body["accounts"]] == ["能删的"]
    assert len(body["failed"]) == 1
    assert body["failed"][0]["displayName"] == "删不掉的"
    assert "正在客户端中使用" in body["failed"][0]["reason"]
    # 删不掉的那个仍在回收站
    remaining = client.get("/api/accounts/recycle-bin").json()["accounts"]
    assert [item["displayName"] for item in remaining] == ["删不掉的"]


def test_purge_reports_cleanup_failure_without_failing(client, isolated_snapshots, monkeypatch):
    """关联数据没清干净要进 warnings，但账号已经删掉了（主操作必须成功）。"""
    from chaierww.domain import webview_state

    account_id = _seed_trash(
        client, external_id="u-warn", name="清理会失败的", snapshot_root=isolated_snapshots
    )

    def boom(uid):
        raise PermissionError("文件被占用")

    monkeypatch.setattr(webview_state, "drop_snapshot", boom)

    response = client.delete(f"/api/accounts/{account_id}/permanent")

    assert response.status_code == 200
    body = response.json()
    assert body["snapshotRemoved"] is False
    assert len(body["warnings"]) == 1
    assert "文件被占用" in body["warnings"][0]
    # 账号照样删掉了
    conn = client.app.state.repository._conn
    assert conn.execute("SELECT COUNT(*) AS n FROM accounts").fetchone()["n"] == 0


def test_purge_cleans_gateway_pool_references(client, isolated_snapshots):
    account_id = _seed_trash(client, external_id="u-gw", name="网关里的号")

    gateway = client.app.state.gateway
    gateway.exclude(account_id)
    gateway.set_preferred(account_id)

    client.delete(f"/api/accounts/{account_id}/permanent")

    payload = gateway.pool_payload()
    assert account_id not in payload["excluded"]
    assert payload["preferred"] is None


# ---------- 凭据有效期与续期 ----------


def _seed_oauth(client: TestClient, external_id="u-oauth", name="扫码号", expires_at=None):
    return client.app.state.repository.upsert(
        scope=SCOPE,
        external_id=external_id,
        display_name=name,
        credential={
            "format": "oauth-token",
            "uid": external_id,
            "accessToken": "tok-oauth-secret",
            "refreshToken": "refresh-oauth-secret",
            "domain": "www.workbuddy.cn",
        },
        credential_kind="oauth_token",
        expires_at=expires_at,
    )


def test_account_payload_exposes_expiry_and_refreshability(client):
    expires = "2030-01-01T00:00:00+00:00"
    _seed_oauth(client, expires_at=expires)
    _seed(client, external_id="u-raw", name="信封号")

    accounts = client.get("/api/accounts", params={"scope": SCOPE}).json()["accounts"]
    by_name = {item["displayName"]: item for item in accounts}
    assert by_name["扫码号"]["credentialExpiresAt"] == expires
    assert by_name["扫码号"]["credentialRefreshable"] is True
    # 客户端导入的信封（session）无法在线续期，也不该显示可续期。
    assert by_name["信封号"]["credentialExpiresAt"] is None
    assert by_name["信封号"]["credentialRefreshable"] is False
    # 有效期是元数据，凭据本体依旧不能出现在响应里。
    raw = client.get("/api/accounts", params={"scope": SCOPE}).text
    assert "tok-oauth-secret" not in raw
    assert "refresh-oauth-secret" not in raw


def test_account_payload_exposes_audit_and_health_reason(client):
    from chaierww.domain.accounts.models import CredentialState

    seeded = _seed_oauth(client, external_id="u-bad", name="失效号")
    repo = client.app.state.repository
    repo.record_probe(
        seeded.account.id,
        "relogin_required",
        failed=True,
        detail="20101 refresh token is invalid",
        error_code="20101",
    )
    repo.set_credential_state(seeded.account.id, CredentialState.RELOGIN_REQUIRED)

    accounts = client.get("/api/accounts", params={"scope": SCOPE}).json()["accounts"]
    item = next(row for row in accounts if row["id"] == seeded.account.id)
    assert item["credentialCheckedAt"] is not None
    assert item["credentialRefreshedAt"] is None
    assert item["credentialDetail"] == "20101 refresh token is invalid"
    assert item["credentialErrorCode"] == "20101"

    health = client.get("/api/accounts/credential-health").json()
    assert health["accounts"][0]["probeErrorCode"] == "20101"
    assert health["accounts"][0]["reason"] == "refreshToken 已被上游吊销，需重新登录"


def test_account_timeline_merges_four_kinds_and_masks_secrets(client):
    """时间线要把四类记录合并成一页，且绝不把 token 原文带出去。"""
    from chaierww.infra.db import now_iso

    account = _seed(client).account
    repo = client.app.state.repository
    repo.record_probe(
        account.id,
        "relogin_required",
        failed=True,
        detail="refresh_token=super-secret-value 已被上游吊销",
        error_code="20101",
    )
    day = datetime.now(UTC).astimezone().date().isoformat()
    repo.record_activity_runs(
        [
            {
                "accountId": account.id,
                "key": "workbuddy.daily_checkin",
                "day": day,
                "attempt": 1,
                "status": "failed",
                "message": "网关超时",
                "reward": None,
            }
        ]
    )
    now = now_iso()
    client.app.state.conn.execute(
        """
        INSERT INTO health_events (
            id, dedupe_key, kind, severity, scope, account_id, title, detail,
            evidence, actions, state, first_seen_at, last_seen_at
        ) VALUES ('ev-1', 'k-1', 'credential', 'warn', ?, ?, '凭据将过期',
                  '还有 2 小时到期', '{}', '[]', 'open', ?, ?)
        """,
        (SCOPE, account.id, now, now),
    )
    client.app.state.conn.commit()

    body = client.get(f"/api/accounts/{account.id}/timeline").json()
    assert body["accountId"] == account.id
    kinds = {item["kind"] for item in body["items"]}
    assert kinds == {"probe", "activity", "health"}
    assert body["counts"]["health"] == 1

    probe = next(item for item in body["items"] if item["kind"] == "probe")
    assert probe["action"] == "renew"
    assert "super-secret-value" not in probe["detail"]
    assert "refresh_token=***" in probe["detail"]

    activity = next(item for item in body["items"] if item["kind"] == "activity")
    assert activity["action"] == "rerun"
    assert activity["payload"]["key"] == "workbuddy.daily_checkin"

    event = next(item for item in body["items"] if item["kind"] == "health")
    assert event["action"] == "openHealth"

    assert client.get("/api/accounts/nope/timeline").status_code == 404


def test_usage_net_value_uses_recorded_rewards_minus_upstream_credit(client, monkeypatch):
    """净收益 = 本工具记录的活动奖励 − 上游计费积分；用量查询换成假数据，不打上游。"""
    from chaierww.domain.usage import AccountUsage, DailyPoint

    account = _seed(client).account
    day = datetime.now(UTC).date().isoformat()
    client.app.state.repository.record_activity_runs(
        [
            {
                "accountId": account.id,
                "key": "workbuddy.daily_checkin",
                "day": day,
                "attempt": 1,
                "status": "ok",
                "message": "签到成功",
                "reward": 30.0,
            }
        ]
    )
    usage = AccountUsage(
        account_id=account.id,
        display_name=account.display_name,
        platform="workbuddy",
        scope=SCOPE,
        detectable=True,
        daily=(DailyPoint(date=day, requests=1, credit=5.0, models=()),),
    )
    monkeypatch.setattr(
        client.app.state.usage, "query_many", lambda accounts, force=False: [usage]
    )

    body = client.get("/api/usage/net-value").json()
    row = body["rows"][0]
    assert row["earned"] == 30.0
    assert row["spent"] == 5.0
    assert row["net"] == 25.0
    assert body["totals"]["net"] == 25.0


def test_merged_pool_carries_same_credential_meta(client):
    expires = "2031-02-03T04:05:06+00:00"
    _seed_oauth(client, expires_at=expires)

    merged = client.get("/api/accounts/merged").json()["accounts"]
    assert merged[0]["credentialExpiresAt"] == expires
    assert merged[0]["credentialRefreshable"] is True


def test_credentials_refresh_due_skips_far_expiry(client):
    """due 只处理窗口内的号：远期到期的号结果应是 noop，而不是白打一次上游。"""
    _seed_oauth(
        client,
        expires_at="2030-01-01T00:00:00+00:00",
    )

    body = client.post("/api/credentials/refresh", json={"mode": "due"}).json()
    assert body["mode"] == "due"
    assert body["summary"]["total"] == 1
    assert body["summary"]["noop"] == 1
    assert body["results"][0]["status"] == "noop"


def test_credentials_refresh_unknown_account_ids_is_400(client):
    _seed_oauth(client)

    response = client.post(
        "/api/credentials/refresh",
        json={"mode": "force", "accountIds": ["no-such-id"]},
    )
    assert response.status_code == 400
    assert "no-such-id" in response.json()["detail"]


def test_credentials_refresh_rejects_unknown_mode(client):
    response = client.post("/api/credentials/refresh", json={"mode": "later"})
    assert response.status_code == 400
    assert "later" in response.json()["detail"]


def test_credentials_refresh_empty_pool_is_harmless(client):
    body = client.post("/api/credentials/refresh", json={"mode": "force"}).json()
    assert body["results"] == []
    assert body["summary"]["total"] == 0


def test_credentials_refresh_check_marks_client_envelope_unsupported(client):
    """信封凭据无法在线验活：如实报不支持，且不能把账号误标成需要重新登录。"""
    _seed(client, external_id="u-raw", name="信封号")

    body = client.post("/api/credentials/refresh", json={"mode": "check"}).json()
    assert body["results"][0]["status"] == "unsupported"
    state = client.app.state.repository.get(
        body["results"][0]["accountId"]
    ).credential_state.value
    assert state == "unverified"


def test_reconcile_walks_both_scopes_and_only_writes_changes(client, monkeypatch):
    """巡检前对账按平台逐个处理；客户端那份没变就不动号池里的凭据。"""
    from chaierww.domain.credential_lifecycle import MODE_DUE

    repo = client.app.state.repository
    wb = repo.upsert(
        scope=SCOPE,
        external_id="u-wb",
        display_name="国内版号",
        credential={
            "format": "oauth-token",
            "uid": "u-wb",
            "accessToken": "old-wb",
        },
        credential_kind="oauth_token",
    )
    trae = repo.upsert(
        scope="trae-cn",
        external_id="u-trae",
        display_name="Trae 号",
        credential={
            "format": "oauth-token",
            "uid": "u-trae",
            "accessToken": "old-trae",
        },
        credential_kind="oauth_token",
    )

    engine = client.app.state.engine
    adapters = client.app.state.adapters
    monkeypatch.setattr(
        engine,
        "current_uid",
        lambda scope: {"workbuddy-cn": "u-wb", "trae-cn": "u-trae"}.get(scope),
    )
    monkeypatch.setattr(
        adapters["trae-cn"],
        "sync_oauth_credential",
        lambda uid, current: {**current, "accessToken": "fresh-trae"},
    )

    client.app.state.credential_lifecycle.sweep(
        [wb.account, trae.account], mode=MODE_DUE
    )

    records = repo.reconcile_records([wb.account.id, trae.account.id])
    # 国内版没有可合并的新会话 → 只记「无需更新」，凭据保持原样。
    assert records[wb.account.id]["result"] == "无需更新"
    assert repo.credential_record(wb.account.id)[1]["accessToken"] == "old-wb"
    # Trae 客户端那份变了 → 收回号池并记「已更新」。
    assert records[trae.account.id]["result"] == "已更新"
    assert repo.credential_record(trae.account.id)[1]["accessToken"] == "fresh-trae"


def test_activity_today_splits_skipped_reasons(client):
    from datetime import UTC, datetime

    account = _seed(client).account
    day = datetime.now(UTC).astimezone().date().isoformat()
    client.app.state.repository.record_activity_runs(
        [
            {
                "accountId": account.id,
                "key": "workbuddy.daily_checkin",
                "day": day,
                "attempt": 1,
                "status": "ok",
                "message": "签到成功",
                "reward": 20.0,
            },
            {
                "accountId": account.id,
                "key": "workbuddy.black_cat",
                "day": day,
                "attempt": 1,
                "status": "skipped",
                "message": "今天已领取",
                "reward": None,
            },
            {
                "accountId": account.id,
                "key": "workbuddy.growth_tasks",
                "day": day,
                "attempt": 1,
                "status": "skipped",
                "message": "没有可自动执行的成长任务",
                "reward": None,
            },
            {
                "accountId": account.id,
                "key": "workbuddy.active_map",
                "day": day,
                "attempt": 1,
                "status": "skipped",
                "message": "热力图读不到，本轮不做判断",
                "reward": None,
            },
        ]
    )

    body = client.get("/api/activities/today").json()

    assert body["ok"] == 1
    assert body["skipped"] == 3
    assert body["reasons"]["done"] == 1
    assert body["reasons"]["upstream"] == 1
    assert body["reasons"]["detect"] == 1
    assert body["accounts"][0]["done"] == 1
    assert body["reward"] == 20.0


def test_streak_substeps_use_readable_titles_and_aggregate_to_parent(client):
    """连签的子步骤在流水里有中文名，在今日成效/收益里并回「连签里程」。

    回归点：子步骤 key 不在活动目录里，旧实现会把裸 key 直接显示给用户，
    并且趋势 / 收益把它们当成五个互不相关的活动。
    """
    account = _seed(client).account
    day = datetime.now(UTC).astimezone().date().isoformat()
    client.app.state.repository.record_activity_runs(
        [
            {
                "accountId": account.id,
                "key": "workbuddy.streak.gift",
                "day": day,
                "attempt": 1,
                "status": "ok",
                "message": "领取成功",
                "reward": 5.0,
            },
            {
                "accountId": account.id,
                "key": "workbuddy.streak.lottery",
                "day": day,
                "attempt": 1,
                "status": "skipped",
                "message": "没有抽奖次数",
                "reward": None,
            },
            {
                "accountId": account.id,
                "key": "workbuddy.streak.redeem",
                "day": day,
                "attempt": 1,
                "status": "skipped",
                "message": "没有可兑换的档位",
                "reward": None,
            },
        ]
    )

    runs = client.get("/api/activities/runs").json()["runs"]
    titles = {row["key"]: row["title"] for row in runs}
    assert titles["workbuddy.streak.gift"] == "每日礼包"
    assert titles["workbuddy.streak.lottery"] == "连签抽奖"
    assert all(row["ended"] is False for row in runs)

    today = client.get("/api/activities/today").json()
    by_key = {item["key"]: item for item in today["byKey"]}
    assert list(by_key) == ["workbuddy.streak"]
    assert by_key["workbuddy.streak"]["title"] == "连签里程"
    assert by_key["workbuddy.streak"]["ok"] == 1
    assert by_key["workbuddy.streak"]["skipped"] == 2

    rewards = client.get("/api/activities/rewards?days=7").json()
    assert rewards["byKey"] == [
        {"key": "workbuddy.streak", "title": "连签里程", "reward": 5.0}
    ]

    # 详情抽屉按父 key 查趋势时也要包含子步骤，否则「连签里程」会显示 0 次。
    history = client.get(
        "/api/activities/history?days=7&key=workbuddy.streak"
    ).json()
    today_row = next(
        item for item in history["series"][0]["days"] if item["day"] == day
    )
    assert today_row == {
        "day": day,
        "ok": 1,
        "skipped": 2,
        "failed": 0,
        "reward": 5.0,
    }


def test_activity_today_uses_latest_conclusion_not_every_attempt(client):
    """同一天同一活动多次执行时，今日成效看最终结论。

    回归背景：00:06 已签到成功，09:06 计划任务再检测时被上游 444 掐断，
    09:22 补跑又显示「今日已签到」。流水是追加的，旧实现会把三条都算进去，
    页面于是挂着「失败 3」，看起来像所有活动都没做成。
    """
    repository = client.app.state.repository
    first = repository.upsert(
        scope=SCOPE,
        external_id="ext-ok-then-fail",
        display_name="账号甲",
        credential={"t": 1},
    ).account.id
    second = repository.upsert(
        scope=SCOPE,
        external_id="ext-fail-then-done",
        display_name="账号乙",
        credential={"t": 2},
    ).account.id
    day = datetime.now(UTC).astimezone().date().isoformat()
    repository.record_activity_runs(
        [
            # 先成功后失败：成功过就不该再翻回失败。
            {
                "accountId": first,
                "key": "trae.daily_checkin",
                "day": day,
                "status": "ok",
                "message": "签到成功",
                "reward": 5.0,
            },
            {
                "accountId": first,
                "key": "trae.daily_checkin",
                "day": day,
                "status": "failed",
                "message": "检测失败：响应不是 JSON（HTTP 444）",
            },
            # 先失败后补跑确认「今日已签到」：以最后一次为准。
            {
                "accountId": second,
                "key": "trae.daily_checkin",
                "day": day,
                "status": "failed",
                "message": "检测失败：响应不是 JSON（HTTP 444）",
            },
            {
                "accountId": second,
                "key": "trae.daily_checkin",
                "day": day,
                "status": "skipped",
                "message": "今日已签到",
            },
        ]
    )

    body = client.get("/api/activities/today").json()
    assert body["total"] == 2
    assert body["failed"] == 0
    assert body["ok"] == 1
    assert body["skipped"] == 1
    assert body["reasons"]["done"] == 1
    assert body["reward"] == 5.0
    account = next(item for item in body["accounts"] if item["accountId"] == first)
    assert account["ok"] == 1
    assert account["failed"] == 0
    row = next(item for item in body["byKey"] if item["key"] == "trae.daily_checkin")
    assert row["failed"] == 0
    # 已成功过的项也不该再出现在「失败待补跑」列表里。
    assert all(
        item["accountId"] != first for item in repository.activity_failures(day)
    )


def test_activity_today_exposes_failure_list_for_targeted_rerun(client):
    """今日成效带上失败明细：账号 / 活动 / 原因 / 时间，前端据此逐条补跑。

    回归点：只回一个「失败 1 项」时，用户得自己翻流水猜是哪一项。清单必须与
    补跑接口用同一份判定（`activity_failures`），勾哪条就能精确跑哪条。
    """
    repository = client.app.state.repository
    failed = repository.upsert(
        scope=SCOPE,
        external_id="ext-today-fail",
        display_name="账号丙",
        credential={"t": 3},
    ).account.id
    done = repository.upsert(
        scope=SCOPE,
        external_id="ext-today-ok",
        display_name="账号丁",
        credential={"t": 4},
    ).account.id
    day = datetime.now(UTC).astimezone().date().isoformat()
    repository.record_activity_runs(
        [
            {
                "accountId": failed,
                "key": "trae.daily_checkin",
                "day": day,
                "status": "failed",
                "message": "检测失败：响应不是 JSON（HTTP 444）",
            },
            {
                "accountId": done,
                "key": "trae.daily_checkin",
                "day": day,
                "status": "ok",
                "message": "签到成功",
                "reward": 5.0,
            },
        ]
    )

    body = client.get("/api/activities/today").json()

    assert body["failed"] == 1
    assert len(body["failures"]) == 1
    item = body["failures"][0]
    assert item["accountId"] == failed
    assert item["displayName"] == "账号丙"
    assert item["key"] == "trae.daily_checkin"
    assert item["groupKey"] == "trae.daily_checkin"
    assert item["title"]
    assert item["reason"] == "network"
    assert "444" in item["message"]
    assert item["at"]
    # 分类计数与清单同源：前端按类聚合、补跑某一类都读它。
    assert body["failureReasons"]["network"] == 1
    assert body["failureReasons"]["credential"] == 0


def test_quota_state_is_readable_and_evaluable(client):
    # 后台评估线程的第一轮何时跑不由用例控制（CI 上慢到几秒很常见），
    # 先手动跑一轮，台账才是确定的；否则读接口可能拿到 last=None。
    executed = client.post("/api/quota/evaluate")
    assert executed.status_code == 200
    assert executed.json()["plan"]["exhausted"] == []

    state = client.get("/api/quota")
    assert state.status_code == 200
    body = state.json()
    assert body["last"]["exhausted"] == []
    assert body["last"]["warnings"] == []
    assert body["lowThreshold"] > 0

    result = client.post("/api/quota/evaluate?dryRun=true")
    assert result.status_code == 200
    evaluated = result.json()
    assert evaluated["plan"]["exhausted"] == []
    assert evaluated["executed"] is False
