from __future__ import annotations

import base64
import json

import pytest

from chaierww.adapters.base import NotLoggedIn, StateUnreadable
from chaierww.adapters.trae import (
    AUTH_PREFIX,
    DC_PREFIX,
    STORAGE_FILENAME,
    TraeAdapter,
    TraePaths,
    parse_identity,
)
from chaierww.domain.trae_crypto import tc_encrypt

UID_A = "1111222233334444"
UID_B = "9999999999999999"

# 设备 ID 固定不变（本机客户端），与账号 userId 解耦。
DEVICE_ID = "8888000011112222"


def _cloudide(
    uid: str,
    *,
    username: str | None = None,
    expired_at: str | None = "2026-11-02T01:08:09.789Z",
    fusion: dict | None = None,
) -> str:
    """造一个真实可解的 cloudide 信封，userId = uid。

    字段名与真机 storage.json 一致（2026-10 实测）：``account.username`` 是客户端
    展示名，``expiredAt`` 是 access token 到期时间（ISO Z）。
    """
    account: dict[str, object] = {"scope": "marscode"}
    if username is None:
        username = f"用户{uid[-8:]}"
    account["username"] = username
    plain = {
        "token": "eyJhbGciOiJSUzI1NiJ9.header.payloadsig",
        "refreshToken": f"rt-{uid}",
        "refreshExpiredAt": "2027-04-17T01:08:09.789Z",
        "tokenReleaseAt": "2026-10-19T01:08:09.582Z",
        "userId": uid,
        "host": "https://api.trae.cn",
        "userRegion": {"region": "CN", "_aiRegion": "CN"},
        "account": account,
    }
    if expired_at is not None:
        plain["expiredAt"] = expired_at
    if fusion is not None:
        plain["uidFusionInfo"] = fusion
    return tc_encrypt(json.dumps(plain, ensure_ascii=False))


def storage(uid: str, *, cloudide: str | None = None) -> bytes:
    """结构与真实 storage.json 一致：iCubeAuthInfo* 是 tc 信封（可解密）。"""
    data = {
        f"{DC_PREFIX}{DEVICE_ID}": tc_encrypt('{"privateKeyPEM":"pk","publicKeyPEM":"pub"}'),
        "iCubeAuthInfo://icube.cloudide": cloudide or _cloudide(uid),
        "iCubeAuthInfo://usertag": tc_encrypt(json.dumps({uid: "cn"}, ensure_ascii=False)),
        # 用户 IDE 设置，切换时不应被触碰
        "theme": "dark",
        "windowsState": {"x": 0, "y": 0},
    }
    return json.dumps(data, ensure_ascii=False).encode("utf-8")


@pytest.fixture
def adapter(tmp_path, monkeypatch):
    state_dir = tmp_path / "globalStorage"
    state_dir.mkdir()
    paths = TraePaths(
        state_dir=state_dir,
        storage_file=state_dir / STORAGE_FILENAME,
        app_candidates=(),
    )
    instance = TraeAdapter(paths=paths)
    monkeypatch.setattr(instance, "is_running", lambda: False)
    return instance


def test_parse_identity_extracts_uid_from_cloudide():
    """账号标识应取自 cloudide 信封的 userId（真正账号），而非 icube-dc 的设备 ID。"""
    external_id, display_name, detail = parse_identity(storage(UID_A))
    assert external_id == UID_A
    # 展示名取信封里的 account.username，跟着 UID_A 走，避免换测试值时再漏改。
    assert display_name == f"用户{UID_A[-8:]}"
    assert detail["uid"] == UID_A


def test_parse_identity_keeps_business_uid_when_accounts_fused():
    """账号合并（uid 融合）后 userId 会变成新 ID，号池标识仍取 businessUid。"""
    fusion = {
        "businessUid": UID_A,
        "oldUid": UID_A,
        "newUid": UID_B,
        "businessStatus": 0,
    }
    cloudide = _cloudide(UID_B, fusion=fusion)
    external_id, _, detail = parse_identity(storage(UID_B, cloudide=cloudide))
    assert external_id == UID_A
    assert detail["uid"] == UID_A


def test_client_probe_fingerprint_sees_inside_auth_envelope(adapter):
    """兼容雷达不能只看 storage.json 外层：信封内部加字段也要能被发现。"""
    adapter._paths.storage_file.write_bytes(
        storage(UID_A, cloudide=_cloudide(UID_A))
    )
    before = adapter.probe_client().fingerprint
    assert before

    fusion = {
        "businessUid": UID_A,
        "oldUid": UID_A,
        "newUid": UID_B,
        "businessStatus": 0,
    }
    adapter._paths.storage_file.write_bytes(
        storage(UID_A, cloudide=_cloudide(UID_A, fusion=fusion))
    )
    after = adapter.probe_client().fingerprint
    assert after and after != before


def test_client_probe_fingerprint_ignores_ide_settings(adapter):
    """storage.json 里的窗口 / 活动弹窗 / 工作区设置不属于登录态结构。

    实测 2.3.60198：多开一个窗口、多看一次活动弹窗就多出几条键路径，
    若算进指纹，「结构未变」会天天被刷成「待确认兼容」。
    """
    adapter._paths.storage_file.write_bytes(storage(UID_A))
    before = adapter.probe_client()
    assert before.fingerprint
    assert not any("windowsState" in path or "theme" in path for path in before.paths)

    data = json.loads(adapter._paths.storage_file.read_text(encoding="utf-8"))
    data["theme"] = "light"
    data["windowsState"] = {"x": 1, "y": 2}
    data["profileAssociations"] = {"emptyWindows": {"1798506880735": "x"}}
    data["backupWorkspaces"] = {"emptyWindows": [{"backupFolder": "d"}]}
    data["icube_gtm"] = {
        "commercialFrequency": {
            "commercial:gtm.dialog:campaign.annualReport2026.ideGtmDialog"
            ":user:3629937819650969": {"count": 1}
        }
    }
    adapter._paths.storage_file.write_text(
        json.dumps(data, ensure_ascii=False), encoding="utf-8"
    )

    after = adapter.probe_client()
    assert after.fingerprint == before.fingerprint
    assert after.state_paths_ok


def test_client_probe_fingerprint_ignores_device_id(adapter):
    """设备身份 key 的编号属于值：换机 / 重装不该要求再确认一次结构。"""
    adapter._paths.storage_file.write_bytes(storage(UID_A))
    before = adapter.probe_client().fingerprint

    data = json.loads(adapter._paths.storage_file.read_text(encoding="utf-8"))
    data[f"{DC_PREFIX}7777000055554444"] = data.pop(f"{DC_PREFIX}{DEVICE_ID}")
    adapter._paths.storage_file.write_text(
        json.dumps(data, ensure_ascii=False), encoding="utf-8"
    )

    assert adapter.probe_client().fingerprint == before


def test_sync_oauth_credential_accepts_fused_uid(adapter):
    """客户端信封换成新 uid 后，老号池记录仍能收回最新会话。"""
    fusion = {
        "businessUid": UID_A,
        "oldUid": UID_A,
        "newUid": UID_B,
        "businessStatus": 0,
    }
    adapter._paths.storage_file.write_bytes(
        storage(UID_B, cloudide=_cloudide(UID_B, fusion=fusion))
    )
    merged = adapter.sync_oauth_credential(
        UID_A,
        {"format": "oauth-token", "accessToken": "old", "uid": UID_A},
    )
    assert merged is not None
    # 号池标识保持不变：切号写回后 verify_switch 还能按它认出目标账号。
    assert merged["uid"] == UID_A


def test_verify_switch_accepts_fused_uid(adapter):
    """切换后校验：信封里只留新 uid 时，老 externalId 也要认。"""
    fusion = {
        "businessUid": UID_A,
        "oldUid": UID_A,
        "newUid": UID_B,
        "businessStatus": 0,
    }
    adapter._paths.storage_file.write_bytes(
        storage(UID_B, cloudide=_cloudide(UID_B, fusion=fusion))
    )
    assert adapter.verify_switch(UID_A) is True
    assert adapter.verify_switch("0000000000000000") is False


FUSION_AB = {
    "businessUid": UID_B,
    "oldUid": UID_A,
    "newUid": UID_B,
    "businessStatus": 0,
}


def test_import_exposes_aliases_for_fused_account(adapter):
    """导入时把融合前后的新旧 uid 都交给号池，同一个号才不会在号池里变成两条。"""
    adapter._paths.storage_file.write_bytes(
        storage(UID_A, cloudide=_cloudide(UID_A, fusion=FUSION_AB))
    )

    imported = adapter.import_current()

    assert imported.external_id == UID_B
    assert imported.aliases == (UID_A, UID_B)


def test_aliases_from_stored_credential(adapter):
    """导出包里带的是旧 uid 时，从已落库凭据里也要解得出别名。"""
    imported = adapter.import_json(
        storage(UID_A, cloudide=_cloudide(UID_A, fusion=FUSION_AB))
    )
    credential = {
        "format": "raw-file",
        "encoding": "base64",
        "data": base64.b64encode(imported.payload).decode("ascii"),
    }

    assert adapter.aliases_from_credential(credential) == (UID_A, UID_B)
    # 扫码凭据没有信封，解不出别名就老实返回空。
    assert adapter.aliases_from_credential({"format": "oauth-token", "uid": UID_A}) == ()


def test_parse_identity_prefers_client_username():
    """真机信封里的 userId 与客户端昵称是两串不同的数字，展示名必须取客户端那个。"""
    cloudide = _cloudide(UID_A, username="用户1473661267")
    _, display_name, _ = parse_identity(storage(UID_A, cloudide=cloudide))
    assert display_name == "用户1473661267"


def test_parse_identity_falls_back_without_username():
    """信封没给 username 时仍要有名字可显示，不能空白或报错。"""
    _, display_name, _ = parse_identity(
        storage(UID_A, cloudide=_cloudide(UID_A, username="  "))
    )
    assert display_name == f"用户 {UID_A[-8:]}"


def test_parse_identity_reports_credential_expiry():
    """cloudide 的 expiredAt 要落到 detail，供导入时写进 expires_at。"""
    _, _, detail = parse_identity(storage(UID_A))
    assert detail["expiresAt"] == "2026-11-02T01:08:09+00:00"


def test_parse_identity_omits_unparsable_expiry():
    """时间形态不对就不带 expiresAt —— 宁可显示「无到期时间」，也不写一个假时间。"""
    for bad in ("not-a-date", "2026-11-02T01:08:09", ""):
        _, _, detail = parse_identity(
            storage(UID_A, cloudide=_cloudide(UID_A, expired_at=bad))
        )
        assert "expiresAt" not in detail


def test_parse_identity_rejects_not_logged_in():
    raw = json.dumps({"theme": "dark"}).encode("utf-8")
    with pytest.raises(NotLoggedIn):
        parse_identity(raw)


def test_parse_identity_rejects_broken_json():
    with pytest.raises(StateUnreadable):
        parse_identity(b"{not json")


def test_detect_reports_not_installed_when_nothing_exists(adapter):
    result = adapter.detect()
    assert result.installed is False
    assert result.logged_in is False


def test_import_keeps_only_auth_keys(adapter):
    adapter._paths.storage_file.write_bytes(storage(UID_A))

    imported = adapter.import_current()

    assert imported.external_id == UID_A
    # 凭据只含 iCubeAuthInfo key，不含 theme/windowsState 等 IDE 设置
    data = json.loads(imported.payload.decode("utf-8"))
    assert set(data) == {
        f"{DC_PREFIX}{DEVICE_ID}",
        "iCubeAuthInfo://icube.cloudide",
        "iCubeAuthInfo://usertag",
    }


def test_import_reports_not_logged_in(adapter):
    adapter._paths.storage_file.write_bytes(json.dumps({"theme": "dark"}).encode("utf-8"))
    with pytest.raises(NotLoggedIn):
        adapter.import_current()


def test_import_json_carries_username_and_expiry(adapter):
    """粘贴导入与文件导入走同一套身份/过期解析，不能一边有一边没有。"""
    imported = adapter.import_json(storage(UID_A))
    assert imported.display_name == f"用户{UID_A[-8:]}"
    assert imported.detail["expiresAt"] == "2026-11-02T01:08:09+00:00"


def test_apply_switch_replaces_only_auth_keys(adapter):
    adapter._paths.storage_file.write_bytes(storage(UID_A))

    incoming = json.loads(storage(UID_B).decode("utf-8"))
    incoming = {k: v for k, v in incoming.items() if k.startswith(AUTH_PREFIX)}
    adapter.apply_switch(json.dumps(incoming).encode("utf-8"))

    result = json.loads(adapter._paths.storage_file.read_bytes().decode("utf-8"))
    # 账号换成了 B（cloudide 里的 userId）
    from chaierww.domain.trae_crypto import tc_decrypt

    assert json.loads(tc_decrypt(result["iCubeAuthInfo://icube.cloudide"]))["userId"] == UID_B
    # 用户 IDE 设置保留
    assert result["theme"] == "dark"
    assert result["windowsState"] == {"x": 0, "y": 0}
    # 不留临时文件
    leftovers = [p for p in adapter._paths.state_dir.iterdir() if p.name.endswith(".tmp")]
    assert leftovers == []


def test_verify_switch_matches_identity(adapter):
    incoming = {k: v for k, v in json.loads(storage(UID_B).decode("utf-8")).items()
                if k.startswith(AUTH_PREFIX)}
    adapter.apply_switch(json.dumps(incoming).encode("utf-8"))
    assert adapter.verify_switch(UID_B) is True
    assert adapter.verify_switch(UID_A) is False


def test_verify_switch_returns_false_when_file_missing(adapter):
    assert adapter.verify_switch(UID_B) is False


def test_plan_switch_reports_storage_file(adapter):
    adapter._paths.storage_file.write_bytes(storage(UID_A))
    plan = adapter.plan_switch(storage(UID_B))
    actions = {item.path.name: item.action for item in plan.files}
    assert actions[STORAGE_FILENAME] == "override"


def test_restore_from_brings_back_previous_auth(adapter, tmp_path):
    adapter._paths.storage_file.write_bytes(storage(UID_A))
    backup = tmp_path / "snapshot"
    backup.mkdir()
    (backup / STORAGE_FILENAME).write_bytes(storage(UID_A))

    incoming = {k: v for k, v in json.loads(storage(UID_B).decode("utf-8")).items()
                if k.startswith(AUTH_PREFIX)}
    adapter.apply_switch(json.dumps(incoming).encode("utf-8"))
    assert adapter.verify_switch(UID_B)

    adapter.restore_from(backup)
    assert adapter.verify_switch(UID_A)


def test_plan_token_switch_is_supported(adapter):
    """Trae 明文 token 账号现可切换（tc_encrypt 反向构造信封）。"""
    adapter._paths.storage_file.write_bytes(storage(UID_A))
    plan = adapter.plan_token_switch({"uid": UID_B, "accessToken": "jwt-plain"})
    assert plan.files[0].action == "override"


def test_apply_token_switch_writes_cloudide_and_preserves_device(adapter):
    """token 切换应更新 cloudide 的 userId、保留 icube-dc 设备身份。"""
    from chaierww.domain.trae_crypto import tc_decrypt

    adapter._paths.storage_file.write_bytes(storage(UID_A))

    token = "eyJhbGciOiJSUzI1NiJ9." + "e30." + "sig"  # 无 exp/iat 的裸 JWT
    adapter.apply_token_switch(
        {"uid": UID_B, "accessToken": f"Cloud-IDE-JWT {token}", "refreshToken": "rt-B"}
    )

    result = json.loads(adapter._paths.storage_file.read_bytes().decode("utf-8"))
    # 设备身份 key 保留（deviceId 不变）
    assert f"{DC_PREFIX}{DEVICE_ID}" in result
    # cloudide 换成了目标账号
    cloudide = json.loads(tc_decrypt(result["iCubeAuthInfo://icube.cloudide"]))
    assert cloudide["userId"] == UID_B
    assert cloudide["token"] == token  # 前缀被去掉
    assert cloudide["refreshToken"] == "rt-B"
    # 用户 IDE 设置保留
    assert result["theme"] == "dark"
