"""远程同步（2.19.0）：号池归属独占 —— 只交换名册，不交换凭据。

这套用例守的是四条**不能破**的约束：

1. 凭据永远不出网：对端只拿到一张没有凭据的只读卡（``test_pairing_only_shares_roster``）；
2. 归属不会被名册偷走：本机有凭据的号，对端声明拥有它也只是记一个冲突标记
   （``test_roster_does_not_steal_ownership``）；
3. 搬家只能重新登录：移交删掉本机凭据，本机只留只读卡
   （``test_handoff_drops_credentials``）；本机登录即收回归属（``test_login_takes_back``）；
4. 重复投递无副作用、密钥不对就什么都读不到。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from chaierww.domain.accounts.models import CredentialState, SyncRole
from chaierww.domain.accounts.repository import AccountRepository, HostedAccountError
from chaierww.domain.remote import protocol
from chaierww.domain.remote.crypto import (
    RemoteCryptoError,
    decode_pair_code,
    encode_pair_code,
    new_pair_key,
    open_payload,
    seal_payload,
    sign_request,
    verify_request,
)
from chaierww.domain.remote.service import (
    HDR_PEER,
    HDR_SIG,
    HDR_TS,
    RemoteSyncError,
    RemoteSyncService,
)
from chaierww.domain.remote.store import ROLE_AUTHORITY, ROLE_FOLLOWER, RemoteStore
from chaierww.infra.db import open_database
from chaierww.infra.secrets import InMemoryBox

SCOPE = "workbuddy-cn"


# --------------------------------------------------------------- 测试替身


class _FakeResponse:
    def __init__(self, status_code: int, payload: dict) -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload)

    def json(self) -> dict:
        return self._payload


class _FakeClient:
    """把 httpx 请求直接派发给对端服务对象，测试不需要起网络。"""

    def __init__(self, handler) -> None:
        self._handler = handler

    def post(self, url, *, json=None, content=None, headers=None):
        return self._handler("POST", url, json, content, headers or {})

    def get(self, url, *, headers=None):
        return self._handler("GET", url, None, None, headers or {})

    def __enter__(self) -> _FakeClient:
        return self

    def __exit__(self, *args) -> None:
        return None


def _make_peer(tmp_path, name: str, role: str, *, key: str, base_url: str = ""):
    conn = open_database(tmp_path / f"{name}.db")
    box = InMemoryBox()
    store = RemoteStore(conn, box)
    store.create_peer(role=role, base_url=base_url, key=key)
    repo = AccountRepository(conn, box)
    return conn, repo, store


def _wire(one: RemoteSyncService, two: RemoteSyncService) -> None:
    """两端互相对接：同一段代码两头顶上，正好验证「两台对称」。"""

    def side(target: RemoteSyncService) -> _FakeClient:
        def handler(method, url, body, content, headers):
            if url.endswith("/api/remote/pair"):
                return _FakeResponse(200, target.handle_pair(body))
            if url.endswith("/api/remote/ingest"):
                return _FakeResponse(200, target.handle_ingest(content, headers))
            if "/api/remote/pull" in url:
                since = int(url.split("since=")[1])
                # 拉取请求的签名体是「路径 + 查询串」，与推送不同，单独校验。
                target.verify_incoming(url.encode("utf-8"), headers)
                return _FakeResponse(200, target.fetch_pending_for_peer(since=since))
            raise AssertionError(f"对端收到了意外请求：{url}")

        return _FakeClient(handler)

    one._client_factory = lambda: side(two)  # noqa: SLF001
    two._client_factory = lambda: side(one)  # noqa: SLF001


def _credential(access: str, refresh: str) -> dict:
    return {
        "format": "oauth-token",
        "uid": "u-1",
        "accessToken": access,
        "refreshToken": refresh,
        "expiresAt": int((datetime.now(UTC) + timedelta(days=7)).timestamp() * 1000),
    }


def _add(repo: AccountRepository, external_id: str, name: str) -> str:
    return repo.upsert(
        scope=SCOPE,
        external_id=external_id,
        display_name=name,
        credential=_credential(f"access-{external_id}", f"refresh-{external_id}"),
        credential_kind="oauth-token",
    ).account.id


def _pair(tmp_path):
    key = new_pair_key()
    auth_conn, auth_repo, auth_store = _make_peer(
        tmp_path, "win", ROLE_AUTHORITY, key=key, base_url="http://linux:57910"
    )
    foll_conn, foll_repo, foll_store = _make_peer(
        tmp_path, "linux", ROLE_FOLLOWER, key=key, base_url="http://win:57910"
    )
    authority = RemoteSyncService(auth_repo, auth_store, host_name="WIN")
    follower = RemoteSyncService(foll_repo, foll_store, host_name="LINUX")
    _wire(authority, follower)
    return authority, follower, auth_repo, foll_repo


def _pair_code(authority: RemoteSyncService) -> str:
    """走真实的配对码生成入口（一次性、10 分钟过期）。"""
    return authority.issue_pair_code(base_url="http://win:57910")


# --------------------------------------------------------------- 协议与加密


def test_payload_roundtrip_and_tamper_detection():
    key = new_pair_key()
    envelope = seal_payload(key, seq=3, kind=protocol.KIND_HEARTBEAT, payload={"at": "now"})
    opened = open_payload(key, envelope)
    assert opened["seq"] == 3
    assert opened["kind"] == protocol.KIND_HEARTBEAT
    assert opened["payload"] == {"at": "now"}

    # 换一把密钥就解不开：这正是「配对错了就不会串号」的保证。
    with pytest.raises(RemoteCryptoError):
        open_payload(new_pair_key(), envelope)

    # 改 kind 会破 AAD：类型被篡改的载荷解不开。
    tampered = dict(envelope)
    tampered["kind"] = protocol.KIND_STRUCTURE
    with pytest.raises(RemoteCryptoError):
        open_payload(key, tampered)


def test_signature_window_and_mismatch():
    key = new_pair_key()
    body = b'{"items":[]}'
    now = int(datetime.now(UTC).timestamp())
    signature = sign_request(key, timestamp=now, body=body)
    verify_request(key, timestamp=now, body=body, signature=signature)

    with pytest.raises(RemoteCryptoError):
        verify_request(new_pair_key(), timestamp=now, body=body, signature=signature)
    with pytest.raises(RemoteCryptoError):
        verify_request(key, timestamp=now - 4000, body=body, signature=signature)
    with pytest.raises(RemoteCryptoError):
        verify_request(key, timestamp=now, body=b'{"items":["x"]}', signature=signature)


def test_pair_code_roundtrip_and_rejects_garbage():
    code = encode_pair_code(
        url="http://192.168.1.10:57910/", token="t" * 40, fingerprint="abc", name="WIN"
    )
    decoded = decode_pair_code(code)
    assert decoded["url"] == "http://192.168.1.10:57910"
    assert decoded["token"] == "t" * 40

    with pytest.raises(RemoteCryptoError):
        decode_pair_code("这不是配对码")
    with pytest.raises(RemoteCryptoError):
        decode_pair_code("crp1.###")


def test_protocol_has_no_credential_kind():
    """协议里不存在「凭据」这种载荷 —— 想传令牌得先改契约，改不动就传不出去。"""
    with pytest.raises(protocol.RemoteProtocolError):
        protocol.validate("credential", {"account": {}, "credential": {}})
    with pytest.raises(protocol.RemoteProtocolError):
        protocol.validate("nope", {})
    ok = protocol.validate(
        protocol.KIND_STRUCTURE,
        {
            "accounts": [{"scope": SCOPE, "externalId": "u-1", "groupName": "主力"}],
            "tombstones": [],
        },
    )
    assert ok["accounts"][0]["groupName"] == "主力"


# --------------------------------------------------------------- 配对与名册


def test_pairing_only_shares_roster(tmp_path):
    authority, follower, auth_repo, foll_repo = _pair(tmp_path)
    _add(auth_repo, "u-1", "账号甲")

    result = follower.connect(_pair_code(authority), base_url="http://linux:57910")
    assert result["applied"] >= 1

    card = foll_repo.get_by_external(SCOPE, "u-1")
    assert card is not None
    # 只读占位卡：归对端、没有凭据。
    assert card.sync_role == SyncRole.HOSTED.value
    assert card.serves_locally is False
    assert card.sync_seen_at is not None
    assert foll_repo.has_credential(card.id) is False

    # 默认列举（网关选号 / 活动执行 / 统计都走它）看不到托管号。
    assert foll_repo.list_all([SCOPE]) == []
    listed = foll_repo.list_all([SCOPE], include_hosted=True)
    assert [item.id for item in listed] == [card.id]

    # 权威端记下了对端地址，后续才能主动推送。
    peer = authority.peer()
    assert peer is not None and peer["base_url"] == "http://linux:57910"


def test_roster_follows_adds_and_deletes(tmp_path):
    authority, follower, auth_repo, foll_repo = _pair(tmp_path)
    kept = _add(auth_repo, "u-1", "账号甲")
    dropped = _add(auth_repo, "u-2", "账号乙")
    authority.enqueue_full()
    authority.push_pending()
    assert foll_repo.get_by_external(SCOPE, "u-1") is not None
    assert foll_repo.get_by_external(SCOPE, "u-2") is not None

    # Windows 删掉一个号 → 走墓碑，Linux 的占位卡跟着消失。
    auth_repo.soft_delete(dropped)
    authority.enqueue_roster()
    authority.push_pending()
    assert foll_repo.get_by_external(SCOPE, "u-1") is not None
    assert foll_repo.get_by_external(SCOPE, "u-2") is None
    assert auth_repo.get(kept).deleted_at is None


def test_both_sides_push_their_own_roster(tmp_path):
    """Linux 托管的号也要在 Windows 上显示成只读卡：名册是双向的。"""
    authority, follower, auth_repo, foll_repo = _pair(tmp_path)
    follower.connect(_pair_code(authority), base_url="http://linux:57910")
    _add(foll_repo, "linux-1", "托管打卡号")

    follower.enqueue_roster()
    follower.push_pending()

    card = auth_repo.get_by_external(SCOPE, "linux-1")
    assert card is not None
    assert card.is_hosted is True
    assert auth_repo.has_credential(card.id) is False


def test_roster_does_not_steal_ownership(tmp_path):
    """本机有凭据的号：名册只留冲突标记，不改归属、不删号。"""
    conn = open_database(tmp_path / "win.db")
    repo = AccountRepository(conn, InMemoryBox())
    account = _add(repo, "u-1", "本机号")

    result = repo.apply_hosted_roster(
        [{"scope": SCOPE, "externalId": "u-1", "groupName": "对方分组"}],
        [{"scope": SCOPE, "externalId": "u-1"}],
        origin="fp",
    )
    assert result["conflicts"] == 1
    assert result["added"] == 0

    kept = repo.get(account)
    assert kept.serves_locally is True
    assert kept.deleted_at is None
    assert kept.sync_origin == "fp"

    summary = repo.roster_summary()
    assert summary["conflicts"] == 1
    assert summary["hosted"] == 0
    conn.close()


def test_login_takes_back_ownership(tmp_path):
    """在托管号上登录 = 收回归属：本机开始真正使用它。"""
    authority, follower, auth_repo, foll_repo = _pair(tmp_path)
    _add(auth_repo, "u-1", "账号甲")
    follower.connect(_pair_code(authority), base_url="http://linux:57910")
    card = foll_repo.get_by_external(SCOPE, "u-1")
    assert card is not None and card.is_hosted

    result = foll_repo.upsert(
        scope=SCOPE,
        external_id="u-1",
        display_name="账号甲（Linux 重新登录）",
        credential=_credential("linux-access", "linux-refresh"),
        credential_kind="oauth-token",
    )
    assert result.created is False
    taken = foll_repo.get(result.account.id)
    assert taken.serves_locally is True
    assert taken.sync_role == SyncRole.LOCAL.value
    assert foll_repo.credential_record(taken.id)[1]["accessToken"] == "linux-access"
    # 收回后它出现在本机名册里（会推给对方，让对方把这张卡标成「在你这儿」）。
    assert [item.external_id for item in foll_repo.list_all([SCOPE])] == ["u-1"]


def test_handoff_drops_credentials(tmp_path):
    """移交 = 删掉本机凭据 + 只留只读卡；本机再也用不了它。"""
    conn, repo, store = _make_peer(
        tmp_path, "win", ROLE_AUTHORITY, key=new_pair_key(), base_url="http://linux:57910"
    )
    account = _add(repo, "u-1", "要搬走的号")

    handed = repo.handoff(account, origin="fp")
    assert handed.is_hosted is True
    assert handed.credential_state is CredentialState.UNKNOWN
    assert repo.has_credential(account) is False
    assert repo.list_all([SCOPE]) == []
    # 名册里也不再有它 —— 对端会把这张卡当成「那是我的、但你不再拥有」。
    service = RemoteSyncService(repo, store)
    service.enqueue_roster()
    pending = store.pending(store.peer()["id"])
    assert pending and pending[-1]["payload"]["accounts"] == []

    # 对端名册里暂时没有它（还没在那台机器上登录）：移交卡不能被顺手删掉，
    # 它是「已移交、等对方登录」的唯一提示。
    repo.apply_hosted_roster([], [], origin="fp")
    assert repo.get(account).is_hosted is True

    with pytest.raises(HostedAccountError):
        repo.handoff(account, origin="fp")
    conn.close()


def test_handoff_card_waits_for_peer_signin(tmp_path):
    """移交后是「待对方登录」这个待办，对端登录并出现在名册里才转成「托管」。"""
    conn, repo, store = _make_peer(
        tmp_path, "win", ROLE_AUTHORITY, key=new_pair_key(), base_url="http://linux:57910"
    )
    account = _add(repo, "u-1", "要搬走的号")
    repo.handoff(account, origin="fp")
    assert repo.roster_summary()["pending"] == 1
    assert repo.roster_summary()["hosted"] == 1

    # 对端登录后把号放进自己的名册 → 不再是待办。
    repo.apply_hosted_roster(
        [{"scope": SCOPE, "externalId": "u-1", "displayName": "账号甲"}], [], origin="fp"
    )
    summary = repo.roster_summary()
    assert summary["pending"] == 0
    assert summary["hosted"] == 1
    conn.close()


def test_replay_and_wrong_key(tmp_path):
    authority, follower, auth_repo, foll_repo = _pair(tmp_path)
    _add(auth_repo, "u-1", "账号甲")
    authority.enqueue_full()
    authority.push_pending()
    assert foll_repo.get_by_external(SCOPE, "u-1") is not None

    # 同一批再投一次：seq 不增，落库结果不变，也不会长出第二张卡。
    items = authority.fetch_pending_for_peer(since=0)["items"]
    body = json.dumps({"items": items}, ensure_ascii=False).encode("utf-8")
    ts = int(datetime.now(UTC).timestamp())
    authority_peer = authority.peer()
    headers = {
        HDR_PEER: str(authority_peer["fingerprint"]),
        HDR_TS: str(ts),
        HDR_SIG: sign_request(follower.key(), timestamp=ts, body=body),
    }
    follower.handle_ingest(body, headers)
    hosted = foll_repo.list_all([SCOPE], include_hosted=True)
    assert len(hosted) == 1

    # 密钥不对：直接拒绝，什么都读不到。
    bad = {
        HDR_PEER: "whatever",
        HDR_TS: str(ts),
        HDR_SIG: sign_request(new_pair_key(), timestamp=ts, body=body),
    }
    with pytest.raises(RemoteSyncError):
        follower.handle_ingest(body, bad)


# --------------------------------------------------------------- 接口与守卫


def test_local_status_endpoint(tmp_path):
    from fastapi.testclient import TestClient

    from chaierww.config import Settings
    from chaierww.main import create_app

    app = create_app(Settings(home=tmp_path))
    with TestClient(app) as client:
        body = client.get("/api/remote/status").json()
    assert body["role"] == ""
    assert body["peer"] is None
    assert body["accounts"]["hosted"] == 0
    assert body["accounts"]["conflicts"] == 0
    assert body["suggestBaseUrl"].startswith("http://")


def test_machine_paths_bypass_local_guard_but_require_auth(tmp_path):
    """机器接口要能从局域网访问（不被「仅本机」403），但没有配对就一律 4xx。"""
    from fastapi.testclient import TestClient

    from chaierww.config import Settings
    from chaierww.main import create_app

    app = create_app(Settings(home=tmp_path, api_guard=True))
    with TestClient(app, base_url="http://127.0.0.1:57910") as client:
        # 本机界面接口仍然要求会话。
        assert client.get("/api/remote/status").status_code == 401
        # 机器接口放行守卫，但未配对 → 400 而不是 403。
        response = client.post(
            "/api/remote/ingest",
            headers={"host": "192.168.1.10:57910"},
            content=b'{"items": []}',
        )
        assert response.status_code == 400
        assert "配对" in response.json()["detail"]


def test_pair_rejected_when_not_authority(tmp_path):
    from fastapi.testclient import TestClient

    from chaierww.config import Settings
    from chaierww.main import create_app

    app = create_app(Settings(home=tmp_path))
    with TestClient(app) as client:
        response = client.post(
            "/api/remote/pair",
            json={"token": "x" * 40, "baseUrl": "http://linux:57910", "name": "LINUX"},
        )
    assert response.status_code == 409
