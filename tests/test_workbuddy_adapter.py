from __future__ import annotations

import json
import os
import time

import pytest

import chaierww.adapters.workbuddy as workbuddy_module
from chaierww.adapters.base import NotLoggedIn, StateUnreadable
from chaierww.adapters.workbuddy import (
    STATE_FILENAME,
    WorkBuddyAdapter,
    WorkBuddyPaths,
    _launcher_for,
    _versioned_apps,
    parse_identity,
)

UID_A = "c1f0cc8d-3824-42dd-bf6a-3fbcb2dd91a6"


def test_versioned_apps_prefer_real_electron_binary(tmp_path):
    """外层 WorkBuddy.exe 只是启动器；取密钥要优先版本目录里的 WorkBuddy-app.exe。"""
    launcher = tmp_path / "WorkBuddy.exe"
    launcher.write_bytes(b"")
    for version in ("5.12.2", "5.12.3"):
        folder = tmp_path / "versions" / version
        folder.mkdir(parents=True)
        (folder / "WorkBuddy-app.exe").write_bytes(b"")
    apps = _versioned_apps(launcher)
    assert [item.parent.name for item in apps] == ["5.12.3", "5.12.2"]
    assert _versioned_apps(tmp_path / "missing" / "WorkBuddy.exe") == ()
    # 启动仍走外层启动器，保留单实例 / 更新检查。
    assert _launcher_for(apps[0]) == launcher
    assert _launcher_for(launcher) == launcher


def payload(uid: str, uin: str = "330128657221") -> bytes:
    """结构与真实登录态文件一致：加密字段用占位信封，工具不解密。"""
    return json.dumps(
        {
            "account": {
                "uid": uid,
                "uin": uin,
                "type": "personal",
                "nickname": {"$wbEncrypted": 1, "envelope": "x" * 180},
            },
            "accounts": [{"uid": uid, "uin": uin}],
            "allAccounts": [{"uid": uid, "uin": uin}],
            "auth": {
                "accessToken": {"$wbEncrypted": 1, "envelope": "y" * 2580},
                "refreshToken": {"$wbEncrypted": 1, "envelope": "z" * 1408},
                "expiresAt": 1794801730673,
            },
        },
        ensure_ascii=False,
    ).encode("utf-8")


@pytest.fixture
def adapter(tmp_path, monkeypatch):
    state_dir = tmp_path / "auth"
    state_dir.mkdir()
    paths = WorkBuddyPaths(
        state_dir=state_dir,
        state_file=state_dir / STATE_FILENAME,
        app_candidates=(),
    )
    instance = WorkBuddyAdapter(paths=paths)
    # 测试机上的 WorkBuddy 可能正在运行，写入保护会正确拒绝。
    # 这里只验证文件读写逻辑本身，因此固定为"未运行"。
    monkeypatch.setattr(instance, "is_running", lambda: False)
    return instance


def test_parse_identity_uses_uid(adapter):
    external_id, display_name, detail = parse_identity(payload(UID_A))
    assert external_id == UID_A
    assert display_name == "用户 330128657221"
    assert detail["uin"] == "330128657221"


def test_parse_identity_rejects_empty_account():
    raw = json.dumps({"account": {}, "auth": {}}).encode("utf-8")
    with pytest.raises(NotLoggedIn):
        parse_identity(raw)


def test_parse_identity_rejects_broken_json():
    with pytest.raises(StateUnreadable):
        parse_identity(b"{not json")


def test_parse_identity_handles_bom():
    raw = b"\xef\xbb\xbf" + payload(UID_A)
    external_id, _, _ = parse_identity(raw)
    assert external_id == UID_A


def test_detect_reports_not_installed_when_nothing_exists(adapter):
    result = adapter.detect()
    assert result.installed is False
    assert result.logged_in is False


def test_import_returns_file_bytes_untouched(adapter):
    raw = payload(UID_A)
    adapter._paths.state_file.write_bytes(raw)

    imported = adapter.import_current()

    assert imported.payload == raw
    assert imported.external_id == UID_A


def test_import_reports_not_logged_in(adapter):
    adapter._paths.state_file.write_bytes(json.dumps({"account": {}}).encode("utf-8"))
    with pytest.raises(NotLoggedIn):
        adapter.import_current()


def test_apply_switch_writes_atomically(adapter):
    target = payload("uid-B")
    adapter.apply_switch(target)

    assert adapter._paths.state_file.read_bytes() == target
    leftovers = [p for p in adapter._paths.state_dir.iterdir() if p.name.endswith(".tmp")]
    assert leftovers == []


def test_verify_switch_matches_identity(adapter):
    adapter.apply_switch(payload("uid-B"))
    assert adapter.verify_switch("uid-B") is True
    assert adapter.verify_switch("uid-A") is False


def test_verify_switch_returns_false_when_file_missing(adapter):
    assert adapter.verify_switch("uid-B") is False


def test_plan_switch_marks_history_files_as_keep(adapter):
    adapter._paths.state_file.write_bytes(payload(UID_A))
    (adapter._paths.state_dir / "workbuddy-desktop.2026-09-16T11-20-29-790Z.info").write_bytes(
        payload("uid-old")
    )

    plan = adapter.plan_switch(payload("uid-B"))

    actions = {item.path.name: item.action for item in plan.files}
    assert actions[STATE_FILENAME] == "override"
    assert actions["workbuddy-desktop.2026-09-16T11-20-29-790Z.info"] == "keep"


def test_plan_switch_warns_when_file_new(adapter):
    plan = adapter.plan_switch(payload("uid-B"))
    actions = {item.path.name: item.action for item in plan.files}
    assert actions[STATE_FILENAME] == "create"


def test_restore_from_brings_back_previous_files(adapter, tmp_path):
    adapter._paths.state_file.write_bytes(payload("uid-A"))
    backup = tmp_path / "snapshot"
    backup.mkdir()
    (backup / STATE_FILENAME).write_bytes(payload("uid-A"))

    adapter.apply_switch(payload("uid-B"))
    assert adapter.verify_switch("uid-B")

    adapter.restore_from(backup)
    assert adapter.verify_switch("uid-A")


def test_restore_removes_files_not_in_snapshot(adapter, tmp_path):
    adapter._paths.state_file.write_bytes(payload("uid-A"))
    backup = tmp_path / "snap"
    backup.mkdir()
    (backup / STATE_FILENAME).write_bytes(payload("uid-A"))

    adapter.apply_switch(payload("uid-B"))
    stray = adapter._paths.state_dir / "stray.info"
    stray.write_bytes(b"{}")

    adapter.restore_from(backup)

    assert adapter.verify_switch("uid-A")
    assert not stray.exists()


def test_apply_token_switch_writes_plain_token_to_auth(adapter):
    account = {
        "uid": "token-uid-1",
        "nickname": "扫码用户",
        "accessToken": "plain-access-token",
        "refreshToken": "plain-refresh-token",
        "tokenType": "Bearer",
        "domain": "www.workbuddy.cn",
        "expiresAt": None,
        "auth_raw": {},
        "profile_raw": {"email": "a@example.com"},
    }
    adapter.apply_token_switch(account)

    raw = adapter._paths.state_file.read_bytes()
    data = json.loads(raw.decode("utf-8"))
    assert data["auth"]["accessToken"] == "plain-access-token"
    assert data["auth"]["refreshToken"] == "plain-refresh-token"
    assert data["account"]["uid"] == "token-uid-1"
    assert data["account"]["nickname"] == "扫码用户"
    # allAccounts 里包含目标账号
    assert any(a.get("uid") == "token-uid-1" for a in data["allAccounts"])
    # 没有 expiresAt 时**不能**写 expiresIn=0：那等于告诉客户端「这个 token 已过期」，
    # 客户端读到会立刻要求重新登录（导入号池后「还要登录」就是踩的这个）。
    assert "expiresIn" not in data["auth"]
    assert "refreshExpiresIn" not in data["auth"]


def test_apply_token_switch_parses_expiry_from_milliseconds(adapter):
    """上游给毫秒时间戳时，要算出真实剩余有效期而不是写 0。"""
    future = int(time.time() * 1000) + 3600 * 1000
    adapter.apply_token_switch(
        {
            "uid": "uid-ms",
            "nickname": "毫秒号",
            "accessToken": "tok",
            "refreshToken": "rt",
            "expiresAt": future,
            "refreshExpiresAt": future + 86400 * 1000,
        }
    )

    auth = json.loads(adapter._paths.state_file.read_bytes().decode("utf-8"))["auth"]
    assert auth["expiresAt"] == future
    assert 3500 <= auth["expiresIn"] <= 3600
    assert auth["refreshExpiresAt"] == future + 86400 * 1000
    assert auth["refreshExpiresIn"] > 86000


def test_apply_token_switch_parses_expiry_from_iso_string(adapter):
    """有的来源给秒、有的给 ISO 字符串；统一成毫秒，别因为类型不同就丢掉过期时间。"""
    adapter.apply_token_switch(
        {
            "uid": "uid-iso",
            "accessToken": "tok",
            "expiresAt": "2099-01-01T00:00:00+00:00",
        }
    )

    auth = json.loads(adapter._paths.state_file.read_bytes().decode("utf-8"))["auth"]
    assert auth["expiresAt"] == 4070908800000
    assert auth["expiresIn"] > 0


def test_apply_token_switch_rejects_missing_uid(adapter):
    from chaierww.adapters.base import StateUnreadable

    with pytest.raises(StateUnreadable):
        adapter.apply_token_switch({"accessToken": "tok"})


def test_apply_token_switch_preserves_existing_accounts(adapter):
    # 预置一个既有登录态（含另一个账号）
    existing = {
        "account": {"uid": "existing-uid", "nickname": "旧账号"},
        "auth": {"accessToken": "old-token"},
        "accounts": [{"uid": "existing-uid", "nickname": "旧账号"}],
        "allAccounts": [{"uid": "existing-uid", "nickname": "旧账号"}],
    }
    adapter._paths.state_file.write_bytes(json.dumps(existing).encode("utf-8"))

    account = {
        "uid": "new-uid",
        "nickname": "新账号",
        "accessToken": "new-token",
        "refreshToken": "new-refresh",
        "auth_raw": {},
        "profile_raw": {},
    }
    adapter.apply_token_switch(account)

    data = json.loads(adapter._paths.state_file.read_bytes().decode("utf-8"))
    uids = [a.get("uid") for a in data["allAccounts"]]
    assert "existing-uid" in uids
    assert "new-uid" in uids
    # 新账号成为当前 account
    assert data["account"]["uid"] == "new-uid"


def test_detect_treats_locked_file_as_logged_in(adapter, monkeypatch):
    """文件存在但读不到（客户端运行中独占锁）→ 应判「已登录」，不是「未登录」。"""
    adapter._paths.state_file.write_bytes(payload(UID_A))

    def _raise_oserror(_raw: bytes):
        raise OSError("Permission denied")

    # 模拟文件被客户端独占锁：read_bytes 抛 OSError。
    monkeypatch.setattr("chaierww.adapters.workbuddy.parse_identity", _raise_oserror)
    # is_running 已被 fixture 固定为 False，这里覆盖成 True（模拟客户端运行中）。
    monkeypatch.setattr(adapter, "is_running", lambda: True)

    result = adapter.detect()
    assert result.installed is True
    assert result.logged_in is True


# ---------- 5.9.2：登出标记 + 观测账本 ----------


def marker_path(adapter):
    return adapter._paths.state_dir / f"{STATE_FILENAME}.logged-out"


def ledger_path(adapter):
    return adapter._paths.state_dir / f"{STATE_FILENAME}.5d63bdd69323e571.observation.json"


def write_ledger(path, uid: str) -> None:
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "identity": {"userId": uid, "accountType": "personal"},
                "sessionId": "s-1",
                "active": True,
                "facts": [],
            }
        ),
        encoding="utf-8",
    )


def test_apply_switch_removes_logout_marker(adapter):
    """标记还在，客户端就完全不读 info —— 写完必须删掉，否则这次切号是假的。"""
    adapter._paths.state_file.write_bytes(payload(UID_A))
    marker_path(adapter).write_bytes(b"")

    adapter.apply_switch(payload(UID_A))

    assert not marker_path(adapter).exists()
    assert adapter.verify_switch(UID_A) is True


def test_verify_switch_fails_while_marker_present(adapter):
    adapter._paths.state_file.write_bytes(payload(UID_A))
    marker_path(adapter).write_bytes(b"")

    assert adapter.verify_switch(UID_A) is False


def test_detect_reports_logged_out_when_marker_present(adapter):
    """info 还在但标记也还在：客户端实际显示的是登录页，不能报「已登录」。"""
    adapter._paths.state_file.write_bytes(payload(UID_A))
    marker_path(adapter).write_bytes(b"")

    result = adapter.detect()

    assert result.logged_in is False
    assert result.current_external_id is None
    assert "logged-out" in result.message


def test_import_current_rejects_logged_out(adapter):
    adapter._paths.state_file.write_bytes(payload(UID_A))
    marker_path(adapter).write_bytes(b"")

    with pytest.raises(NotLoggedIn):
        adapter.import_current()


def test_apply_switch_drops_ledger_of_previous_account(adapter):
    """账本 uid 与 info 不一致会被客户端判成异常身份变更，切号时必须对齐。"""
    ledger = ledger_path(adapter)
    write_ledger(ledger, UID_A)
    adapter._paths.state_file.write_bytes(payload(UID_A))

    adapter.apply_switch(payload("uid-B"))

    assert not ledger.exists()
    assert adapter.verify_switch("uid-B") is True


def test_apply_switch_keeps_ledger_of_same_account(adapter):
    ledger = ledger_path(adapter)
    write_ledger(ledger, UID_A)

    adapter.apply_switch(payload(UID_A))

    assert ledger.exists()


def test_plan_switch_lists_marker_and_ledger_changes(adapter):
    adapter._paths.state_file.write_bytes(payload(UID_A))
    marker_path(adapter).write_bytes(b"")
    write_ledger(ledger_path(adapter), UID_A)

    plan = adapter.plan_switch(payload("uid-B"))

    actions = {item.path.name: item.action for item in plan.files}
    assert actions[f"{STATE_FILENAME}.logged-out"] == "delete"
    assert actions[f"{STATE_FILENAME}.5d63bdd69323e571.observation.json"] == "realign"
    assert any("已登出" in warning for warning in plan.warnings)


# ---------- 5.9.2：密钥换代（stale 预检） ----------


def keyed_payload(uid: str, key_id: str) -> bytes:
    """把 accessToken 的信封装成真实形态：base64(JSON{suit,keyId,...})。"""
    import base64

    envelope = base64.b64encode(
        json.dumps({"suite": 1, "keyId": key_id, "nonce": "n", "authTag": "t"}).encode("utf-8")
    ).decode("ascii")
    body = json.loads(payload(uid))
    body["auth"]["accessToken"] = {"$wbEncrypted": 1, "envelope": envelope}
    return json.dumps(body, ensure_ascii=False).encode("utf-8")


def test_stale_reason_flags_foreign_key():
    from chaierww.adapters.workbuddy import stale_reason

    raw = keyed_payload(UID_A, "old-key")
    assert stale_reason(raw, {"current-key"}) is not None


def test_stale_reason_accepts_known_key():
    from chaierww.adapters.workbuddy import stale_reason

    assert stale_reason(keyed_payload(UID_A, "current-key"), {"current-key"}) is None


def test_stale_reason_ignores_plaintext_credential():
    """没有信封的旧凭据不做判断，避免把能用的号误标成需重登。"""
    from chaierww.adapters.workbuddy import stale_reason

    assert stale_reason(payload(UID_A), {"current-key"}) is None


def test_plan_switch_warns_when_key_mismatch(adapter, tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    (home / "keyblob").write_text(
        json.dumps({"version": 1, "keyId": "current-key", "slots": []}), encoding="utf-8"
    )
    monkeypatch.setattr("chaierww.adapters.workbuddy._workbuddy_home", lambda: home)

    plan = adapter.plan_switch(keyed_payload("uid-B", "old-key"))

    assert any("解不开" in warning for warning in plan.warnings)


def _isolated_auth_layout(tmp_path, monkeypatch):
    """把客户端配置根与旧目录都指到临时目录，避免受测试机真实安装影响。"""
    config = tmp_path / "config"
    legacy = tmp_path / "legacy" / "auth"
    legacy.mkdir(parents=True)
    (legacy / STATE_FILENAME).write_bytes(payload(UID_A))
    monkeypatch.setenv("WORKBUDDY_CONFIG_DIR", str(config))
    monkeypatch.delenv("CODEBUDDY_CONFIG_DIR", raising=False)
    monkeypatch.delenv("CHAIERWW_WORKBUDDY_STATE_DIR", raising=False)
    monkeypatch.setattr(workbuddy_module, "_legacy_auth_dir", lambda: legacy)
    return config / "auth", legacy


def test_resolve_auth_dir_follows_client_migration(tmp_path, monkeypatch):
    """客户端升级后只认新目录：迁移标记一出现，就必须跟着写新目录。"""
    modern, legacy = _isolated_auth_layout(tmp_path, monkeypatch)

    # 还没迁移：老客户端仍读旧目录，写旧目录才有效。
    assert workbuddy_module.resolve_auth_dir() == legacy

    modern.mkdir(parents=True)
    (modern / f"{STATE_FILENAME}.migrated").write_text("{}", encoding="utf-8")
    assert workbuddy_module.resolve_auth_dir() == modern

    # 登出标记同样代表客户端已经认领新目录（info 可能已被清掉）。
    (modern / f"{STATE_FILENAME}.migrated").unlink()
    (modern / f"{STATE_FILENAME}.logged-out").write_bytes(b"")
    assert workbuddy_module.resolve_auth_dir() == modern


def test_resolve_auth_dir_defaults_to_modern_when_nothing_exists(tmp_path, monkeypatch):
    """从没登录过时新建就要建在对的位置，否则首次切号又会写到旧目录。"""
    modern, legacy = _isolated_auth_layout(tmp_path, monkeypatch)
    (legacy / STATE_FILENAME).unlink()

    assert workbuddy_module.resolve_auth_dir() == modern


def test_legacy_state_conflict_reports_diverged_copy(tmp_path, monkeypatch):
    """新旧目录各有一份不同的登录态时提示分叉；只是副本或只有一份都不提示。"""
    modern, legacy = _isolated_auth_layout(tmp_path, monkeypatch)
    modern.mkdir(parents=True)
    active = modern / STATE_FILENAME
    active.write_bytes(payload(UID_A))
    stale = legacy / STATE_FILENAME
    adapter = WorkBuddyAdapter(
        paths=WorkBuddyPaths(state_dir=modern, state_file=active, app_candidates=())
    )

    # 内容一模一样：只是副本，不算分叉。
    stale.write_bytes(payload(UID_A))
    assert adapter.legacy_state_conflict() is None

    # 旧文件还比新文件新：说明可能仍有程序在往旧目录写。
    os.utime(active, (1_700_000_000, 1_700_000_000))
    stale.write_bytes(payload(UID_A, uin="330128657222"))
    conflict = adapter.legacy_state_conflict()

    assert conflict is not None
    assert conflict["path"] == str(stale)
    assert conflict["activePath"] == str(active)
    assert conflict["staleIsNewer"] is True


def test_legacy_state_conflict_ignores_single_copy(tmp_path, monkeypatch):
    """新目录还没有 info（客户端刚装好、没登录）时不该报分叉。"""
    modern, _legacy = _isolated_auth_layout(tmp_path, monkeypatch)
    modern.mkdir(parents=True)
    adapter = WorkBuddyAdapter(
        paths=WorkBuddyPaths(
            state_dir=modern, state_file=modern / STATE_FILENAME, app_candidates=()
        )
    )

    assert adapter.legacy_state_conflict() is None


def test_legacy_state_conflict_ignores_retired_legacy_copy(tmp_path, monkeypatch):
    """客户端 5.13 起只读新目录：旧目录里升级前那个号的残留不该再预警。

    实测 5.13.2：旧文件停在半个月前、另一个账号；此时切号与续期都只碰新目录，
    继续弹「切了可能没反应」只会把真问题淹掉。
    """
    modern, legacy = _isolated_auth_layout(tmp_path, monkeypatch)
    modern.mkdir(parents=True)
    active = modern / STATE_FILENAME
    active.write_bytes(payload(UID_A))
    stale = legacy / STATE_FILENAME
    stale.write_bytes(payload("b0291c17-8d8f-43fe-964f-3efbae0c0248"))
    os.utime(active, (1_800_000_000, 1_800_000_000))
    adapter = WorkBuddyAdapter(
        paths=WorkBuddyPaths(state_dir=modern, state_file=active, app_candidates=())
    )
    monkeypatch.setattr(workbuddy_module, "_client_reads_modern_dir", lambda app: True)

    assert adapter.legacy_state_conflict() is None


def test_legacy_state_conflict_ignores_rotated_tokens_of_same_account(tmp_path, monkeypatch):
    """同一个号续期会轮换令牌，两份内容不同但账号相同，不算分叉。"""
    modern, legacy = _isolated_auth_layout(tmp_path, monkeypatch)
    modern.mkdir(parents=True)
    active = modern / STATE_FILENAME
    active.write_bytes(payload(UID_A, uin="330128657222"))
    stale = legacy / STATE_FILENAME
    stale.write_bytes(payload(UID_A))
    os.utime(active, (1_800_000_000, 1_800_000_000))
    adapter = WorkBuddyAdapter(
        paths=WorkBuddyPaths(state_dir=modern, state_file=active, app_candidates=())
    )

    assert adapter.legacy_state_conflict() is None


def test_legacy_state_conflict_keeps_warning_when_client_unknown(tmp_path, monkeypatch):
    """版本读不出来、两边账号又不同：保守起见仍然提示分叉。"""
    modern, legacy = _isolated_auth_layout(tmp_path, monkeypatch)
    modern.mkdir(parents=True)
    active = modern / STATE_FILENAME
    active.write_bytes(payload(UID_A))
    stale = legacy / STATE_FILENAME
    stale.write_bytes(payload("b0291c17-8d8f-43fe-964f-3efbae0c0248"))
    os.utime(active, (1_800_000_000, 1_800_000_000))
    adapter = WorkBuddyAdapter(
        paths=WorkBuddyPaths(state_dir=modern, state_file=active, app_candidates=())
    )

    conflict = adapter.legacy_state_conflict()
    assert conflict is not None
    assert conflict["staleIsNewer"] is False


def test_legacy_state_conflict_skipped_when_legacy_is_active(tmp_path, monkeypatch):
    """本工具写的就是旧目录时，新目录那份残留与「切号切错」无关。"""
    modern, legacy = _isolated_auth_layout(tmp_path, monkeypatch)
    modern.mkdir(parents=True)
    (modern / STATE_FILENAME).write_bytes(payload("b0291c17-8d8f-43fe-964f-3efbae0c0248"))
    active = legacy / STATE_FILENAME
    adapter = WorkBuddyAdapter(
        paths=WorkBuddyPaths(state_dir=legacy, state_file=active, app_candidates=())
    )

    assert adapter.legacy_state_conflict() is None


def test_confirm_client_account_matches_running_uid(adapter, monkeypatch):
    """客户端认到的账号与目标一致才算确认；不一致要明确说「没认到」。"""
    from chaierww.adapters.base import Detection

    def detection(uid: str | None):
        return Detection(
            installed=True,
            running=True,
            logged_in=True,
            state_dir=None,
            app_path=None,
            current_external_id=uid,
        )

    monkeypatch.setattr(adapter, "detect", lambda: detection(UID_A))
    assert adapter.confirm_client_account(UID_A, timeout=0) == (
        True,
        "客户端已启动并认到了目标账号",
    )

    monkeypatch.setattr(adapter, "detect", lambda: detection("other-uid"))
    ok, detail = adapter.confirm_client_account(UID_A, timeout=0)
    assert ok is False
    assert "没有认到目标账号" in detail



def test_adapter_relocates_after_client_migration(tmp_path, monkeypatch):
    """长期驻留的适配器要自己跟上迁移，不能等重启。"""
    modern, legacy = _isolated_auth_layout(tmp_path, monkeypatch)
    instance = WorkBuddyAdapter()
    monkeypatch.setattr(instance, "is_running", lambda: False)

    assert instance.state_dir() == legacy
    assert instance.import_current().external_id == UID_A

    modern.mkdir(parents=True)
    (modern / STATE_FILENAME).write_bytes(payload("uid-B"))
    (modern / f"{STATE_FILENAME}.migrated").write_text("{}", encoding="utf-8")

    assert instance.state_dir() == modern
    assert instance.import_current().external_id == "uid-B"


def test_history_files_ignore_client_markers(adapter):
    """``.migrated`` / ``.device-report`` 不是历史登录态，不能混进预演的 keep 列表。"""
    state_file = adapter.state_dir() / STATE_FILENAME
    state_file.write_bytes(payload(UID_A))
    history = adapter.state_dir() / f"{STATE_FILENAME}.bak.20261201"
    history.write_bytes(payload("uid-old"))
    for suffix in (".logged-out", ".migrated", ".device-report"):
        (adapter.state_dir() / f"{STATE_FILENAME}{suffix}").write_bytes(b"")
    (adapter.state_dir() / f"{STATE_FILENAME}.abc.observation.json").write_text(
        "{}", encoding="utf-8"
    )

    assert adapter._history_files() == [history]


