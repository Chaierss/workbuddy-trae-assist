"""远程同步的业务编排：配对握手、名册交换、状态与流水。

这一层不写 SQL（交给 :class:`RemoteStore`），也不做加解密细节（交给 ``crypto``），
只回答「什么时候该推什么、收到之后该写哪里」。

## 一台机器一个号池，号不共享

上游 refreshToken 是一次性轮转的：同一个号被两台机器各刷一次，先刷的那台会把
另一台顶成 ``invalid_grant``。所以两台的边界不划在「谁刷新」，而划在「谁的号」：

- 每台机器只把自己**拥有**的号放进名册推给对方。两台都可以推、都可以收（对称）；
- 收到名册的一方只建**只读占位卡**（没有凭据，不可转发 / 签到 / 续期 / 删除），
  界面上显示「在另一台机器上」；
- 搬家不走复制：源端「移交」（删本地凭据）→ 目标端重新登录拿一条独立血统。

## 一条硬规则

凭据永远不通过网络传输。这不是「懒得做加密」，而是唯一能保证两端不互相顶号的
形态：没有第二份 refreshToken，就没有 ``invalid_grant``。
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from chaierww.domain.accounts.repository import AccountRepository
from chaierww.domain.remote import protocol
from chaierww.domain.remote.crypto import (
    RemoteCryptoError,
    decode_pair_code,
    encode_pair_code,
    fingerprint_of,
    new_pair_key,
    open_payload,
    seal_payload,
    sign_request,
    verify_request,
)
from chaierww.domain.remote.store import PEER_ACTIVE, ROLE_AUTHORITY, ROLE_FOLLOWER, RemoteStore
from chaierww.domain.scopes import all_scopes
from chaierww.infra.db import now_iso

logger = logging.getLogger("chaierww")

#: 机器间接口路径（与本机界面接口分开：这几条要放行到局域网，鉴权改用签名）。
PAIR_PATH = "/api/remote/pair"
INGEST_PATH = "/api/remote/ingest"
PULL_PATH = "/api/remote/pull"
#: 请求头：对端指纹、时间戳、签名。时间戳参与签名，挡住重放。
HDR_PEER = "X-Chaierww-Sync-Peer"
HDR_TS = "X-Chaierww-Sync-Ts"
HDR_SIG = "X-Chaierww-Sync-Signature"
#: 对端超时：同步是后台动作，宁可慢一点也不要卡住界面。
HTTP_TIMEOUT = 12.0
#: 单批推送条数：一次别塞太多，失败重试的代价才小。
PUSH_BATCH = 20
#: 指数退避上限：最长 24 小时再试（对端可能关机过夜）。
MAX_BACKOFF_SECONDS = 24 * 3600


class RemoteSyncError(RuntimeError):
    """同步动作失败。消息面向用户，可直接展示在设置页。"""


def _backoff_seconds(attempts: int) -> int:
    """第 1 次失败等 1 分钟，之后翻倍，最多 24 小时。"""
    return int(min(60 * (2 ** max(0, attempts - 1)), MAX_BACKOFF_SECONDS))


def _iso_after(seconds: float) -> str:
    return (datetime.now(UTC) + timedelta(seconds=seconds)).replace(microsecond=0).isoformat()


class RemoteSyncService:
    """两端共用的一份实现：同一套代码按 ``peer.role`` 走不同分支。"""

    def __init__(
        self,
        repository: AccountRepository,
        store: RemoteStore,
        *,
        host_name: str = "",
        client_factory: Callable[[], httpx.Client] | None = None,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._repo = repository
        self._store = store
        self._host = host_name
        self._client_factory = client_factory or (
            lambda: httpx.Client(timeout=HTTP_TIMEOUT, trust_env=False)
        )
        self._now = now or (lambda: datetime.now(UTC))
        #: 正在应用远端数据：此时本机变化不该再入队（否则两端互相回声）。
        self._applying = False

    # ------------------------------------------------------------- 通道状态

    def peer(self) -> dict[str, Any] | None:
        return self._store.peer()

    def role(self) -> str:
        peer = self._store.peer()
        return str(peer.get("role") or "") if peer else ""

    def is_authority(self) -> bool:
        return self.role() == ROLE_AUTHORITY

    def is_follower(self) -> bool:
        return self.role() == ROLE_FOLLOWER

    def key(self) -> str | None:
        peer = self._store.peer()
        return self._store.peer_key(peer) if peer else None

    # ------------------------------------------------------------- 配对（收码方）

    def issue_pair_code(self, *, base_url: str) -> str:
        """生成配对码（把这段文本复制到另一台机器粘贴）。

        配对码里带的是**本机地址 + 一次性令牌**；真正的通道密钥要等对端来握手时
        才生成并下发，这样「生成了但没用」不会污染已有通道。
        """
        base = (base_url or "").strip().rstrip("/")
        if not base.startswith(("http://", "https://")):
            raise RemoteSyncError("请先填写本机可被访问的地址（含 http:// 或 https://）")
        issued = self._store.issue_pair_code()
        return encode_pair_code(
            url=base,
            token=issued["token"],
            fingerprint=fingerprint_of(issued["token"]),
            name=self._host,
        )

    def pair_pending(self) -> dict[str, Any] | None:
        return self._store.pending_pair_code()

    def handle_pair(self, body: dict[str, Any]) -> dict[str, Any]:
        """对端来握手：核销配对码 → 建通道 → 下发密钥 + 首批名册。

        首批数据直接放在响应里（而不是等后台线程推），这样「配对成功后 60 秒内
        对端可用」不依赖任何定时器。
        """
        token = str(body.get("token") or "")
        base_url = str(body.get("baseUrl") or "").strip().rstrip("/")
        name = str(body.get("name") or "")
        if not token:
            raise RemoteSyncError("配对请求缺少配对码")
        if base_url and not base_url.startswith(("http://", "https://")):
            raise RemoteSyncError("对端地址格式不对（需要 http:// 或 https://）")
        if not self._store.consume_pair_code(token):
            raise RemoteSyncError("配对码无效或已过期，请在 Windows 上重新生成")
        secret = new_pair_key()
        peer = self._store.create_peer(
            role=ROLE_AUTHORITY, base_url=base_url, key=secret, last_seen_at=now_iso()
        )
        self._store.log("out", "pair", "ok", f"对端 {name or base_url or '未知'} 已配对")
        self.enqueue_full(peer)
        items = self._envelopes(peer, self._store.pending(peer["id"], limit=PUSH_BATCH))
        return {
            "key": secret,
            "fingerprint": peer.get("fingerprint") or fingerprint_of(secret),
            "host": self._host,
            "items": items,
            "seq": int(peer.get("seq_out") or 0),
        }

    def disconnect(self) -> None:
        """解除配对（旧密钥立即失效）。已入队的数据保留，重新配对后会重建。"""
        self._store.unpair()
        self._store.log("out", "pair", "ok", "已解除配对")

    def rotate(self, *, base_url: str) -> str:
        """轮换密钥 = 作废旧通道 + 发新配对码（旧对端下次请求直接签名失败）。"""
        self._store.unpair()
        self._store.log("out", "pair", "ok", "已轮换密钥，旧通道作废")
        return self.issue_pair_code(base_url=base_url)

    # ------------------------------------------------------------- 配对（粘贴方）

    def connect(self, pair_code: str, *, base_url: str = "") -> dict[str, Any]:
        """粘贴配对码连上对端，并把响应里的首批名册立刻应用。"""
        decoded = decode_pair_code(pair_code)
        payload = {
            "token": decoded["token"],
            "baseUrl": base_url.strip().rstrip("/"),
            "name": self._host,
            "version": 1,
        }
        try:
            with self._client_factory() as client:
                response = client.post(
                    f"{decoded['url']}{PAIR_PATH}", json=payload
                )
        except httpx.HTTPError as exc:
            raise RemoteSyncError(
                f"连不上对端（{type(exc).__name__}），请检查地址与网络"
            ) from exc
        if response.status_code == 404:
            raise RemoteSyncError("对方版本太旧，没有远程同步接口，请先升级那一端")
        if response.status_code >= 400:
            raise RemoteSyncError(_readable_error(response, "配对失败"))
        try:
            body = response.json()
        except ValueError as exc:
            raise RemoteSyncError("对方返回的不是有效响应") from exc
        secret = str(body.get("key") or "")
        if len(secret) < 32:
            raise RemoteSyncError("对方没有下发有效的通道密钥")
        peer = self._store.create_peer(
            role=ROLE_FOLLOWER,
            base_url=decoded["url"],
            key=secret,
            last_seen_at=now_iso(),
        )
        host = body.get("host") or decoded["url"]
        self._store.log(
            "in", "pair", "ok", f"已连接 {host}（{peer['fingerprint']}）"
        )
        applied = self._apply_items(body.get("items") or [], peer)
        # 反向名册立刻入队：对方也要能立刻看到本机拥有的号，不必等下一个 tick。
        self.enqueue_roster(peer)
        return {
            "applied": applied,
            "fingerprint": peer["fingerprint"],
            "host": str(body.get("host") or ""),
        }

    # ------------------------------------------------------------- 名册：入队

    def on_local_change(self, kind: str, account_id: str) -> None:
        """仓储变化旁听者。未配对时什么都不做；正在应用对端名册时不回声。"""
        if self._applying or kind != "structure":
            return
        peer = self._store.peer()
        if peer is None:
            return
        try:
            self.enqueue_roster(peer)
        except Exception:  # noqa: BLE001 - 排队失败不能影响主流程
            logger.warning("远程同步入队失败（%s/%s）", kind, account_id, exc_info=True)

    def enqueue_roster(self, peer: dict[str, Any] | None = None) -> int | None:
        """把本机号池名册入队：只含「本机拥有的号」+ 「本机删掉的号」。

        托管占位卡**不在名册里**：它本来就不归本机，写进去等于替对端声明它自己的号，
        两边对同一张卡来回改，越同步越乱。
        """
        peer = peer or self._store.peer()
        if peer is None:
            return None
        scopes = [scope.key for scope in all_scopes() if scope.implemented]
        accounts = self._repo.list_all(scopes)
        entries = [
            {
                "scope": item.scope,
                "externalId": item.external_id,
                "displayName": item.display_name,
                "note": item.note,
                "groupName": item.group_name,
            }
            for item in accounts
        ]
        tombstones = [
            {"scope": item.scope, "externalId": item.external_id}
            for item in self._repo.list_all(scopes, only_deleted=True)
        ]
        return self._store.enqueue(
            peer["id"],
            kind=protocol.KIND_STRUCTURE,
            dedupe_key="roster",
            payload=protocol.structure_payload(entries, tombstones),
        )

    def enqueue_full(self, peer: dict[str, Any] | None = None) -> list[int]:
        """配对成功后的首次整包：名册 + 心跳（不依赖任何定时器就能看到对方号池）。"""
        peer = peer or self._store.peer()
        if peer is None:
            return []
        seqs = [self.enqueue_roster(peer), self.enqueue_heartbeat(peer)]
        return [seq for seq in seqs if seq]

    def enqueue_heartbeat(self, peer: dict[str, Any] | None = None) -> int | None:
        """轻量心跳：只带账号标识与到期时间，用来确认「对端还活着」。"""
        peer = peer or self._store.peer()
        if peer is None:
            return None
        scopes = [scope.key for scope in all_scopes() if scope.implemented]
        accounts = self._repo.list_all(scopes)
        expiries = self._repo.credential_expiries([item.id for item in accounts])
        entries = [
            {
                "scope": item.scope,
                "externalId": item.external_id,
                "expiresAt": expiries.get(item.id),
            }
            for item in accounts
        ]
        return self._store.enqueue(
            peer["id"],
            kind=protocol.KIND_HEARTBEAT,
            dedupe_key="heartbeat",
            payload=protocol.heartbeat_payload(entries, at=now_iso(), host=self._host),
        )

    # ------------------------------------------------------------- 推送（两台对称）

    def push_pending(self, *, batch: int = PUSH_BATCH) -> dict[str, Any]:
        """把发件箱里的待发条目推给对端；返回本轮结果（供日志与界面展示）。

        两台机器用的是同一段代码：谁有对端地址谁就能推。角色只影响界面文案，
        不影响通道 —— 名册本来就是双向的，任何一边改了号池都该让对方看见。
        """
        peer = self._store.peer()
        if peer is None:
            return {"sent": 0, "pending": 0, "detail": "未配对"}
        base_url = str(peer.get("base_url") or "").rstrip("/")
        if not base_url:
            pending = self._store.pending_count(peer["id"])
            return {"sent": 0, "pending": pending, "detail": "对端地址未知"}
        secret = self._store.peer_key(peer)
        rows = self._store.pending(peer["id"], limit=batch)
        if not rows:
            return {"sent": 0, "pending": 0, "detail": "没有待推送的数据"}
        envelopes = self._envelopes(peer, rows, key=secret)
        body = json.dumps({"items": envelopes}, ensure_ascii=False).encode("utf-8")
        ts = int(time.time())
        headers = {
            "Content-Type": "application/json",
            HDR_PEER: str(peer.get("fingerprint") or ""),
            HDR_TS: str(ts),
            HDR_SIG: sign_request(secret, timestamp=ts, body=body),
        }
        try:
            with self._client_factory() as client:
                response = client.post(f"{base_url}{INGEST_PATH}", content=body, headers=headers)
        except httpx.HTTPError as exc:
            return self._fail_batch(rows, peer, f"连不上对端：{type(exc).__name__}")
        if response.status_code >= 400:
            return self._fail_batch(rows, peer, _readable_error(response, "对端拒绝了推送"))
        applied = 0
        try:
            applied = int((response.json() or {}).get("applied") or 0)
        except (ValueError, TypeError, AttributeError):
            applied = 0
        for row in rows:
            if applied and row["seq"] > applied:
                break
            self._store.mark_sent(row["seq"])
        remaining = self._store.pending_count(peer["id"])
        self._store.update_peer(peer["id"], last_push_at=now_iso(), last_seen_at=now_iso())
        if applied:
            self._store.log("out", "push", "ok", f"已推送至序号 {applied}（剩余 {remaining}）")
        return {"sent": len(rows), "pending": remaining, "applied": applied}

    def fetch_pending_for_peer(self, *, since: int, limit: int = PUSH_BATCH) -> dict[str, Any]:
        """拉取接口：把对端还没拿到的条目原样（已加密）交给它。"""
        peer = self._store.peer()
        if peer is None:
            raise RemoteSyncError("尚未配对，无法提供数据")
        rows = [
            row
            for row in self._store.pending(peer["id"], limit=max(limit, PUSH_BATCH))
            if row["seq"] > since
        ]
        return {
            "items": self._envelopes(peer, rows),
            "seq": int(peer.get("seq_out") or 0),
            "host": self._host,
        }

    def _fail_batch(
        self, rows: list[dict[str, Any]], peer: dict[str, Any], detail: str
    ) -> dict[str, Any]:
        """一批失败时统一退避（按第一条的失败次数算，避免整批各退各的）。"""
        attempts = 0
        for row in rows:
            attempts = self._store.mark_failed(
                row["seq"],
                error=detail,
                next_attempt_at=_iso_after(_backoff_seconds(row["attempts"] + 1)),
            )
        self._store.log("out", "push", "failed", f"{detail}（第 {attempts} 次，稍后重试）")
        return {
            "sent": 0,
            "pending": self._store.pending_count(peer["id"]),
            "detail": detail,
            "attempts": attempts,
        }

    def _envelopes(
        self,
        peer: dict[str, Any],
        rows: list[dict[str, Any]],
        *,
        key: str | None = None,
    ) -> list[dict[str, Any]]:
        secret = key or self._store.peer_key(peer)
        return [
            seal_payload(secret, seq=int(row["seq"]), kind=str(row["kind"]), payload=row["payload"])
            for row in rows
        ]

    # ------------------------------------------------------------- 接收

    def verify_incoming(self, body: bytes, headers: dict[str, str]) -> dict[str, Any]:
        """校验机器请求签名，返回当前通道（用它的密钥解载荷）。"""
        peer = self._store.peer()
        if peer is None:
            raise RemoteSyncError("尚未配对：请先在设置 → 远程主机粘贴配对码")
        presented = str(headers.get(HDR_PEER) or "").strip()
        if presented and presented != str(peer.get("fingerprint") or ""):
            raise RemoteSyncError("对端指纹不匹配：请重新配对")
        ts_raw = str(headers.get(HDR_TS) or "").strip()
        try:
            ts = int(ts_raw)
        except (TypeError, ValueError) as exc:
            raise RemoteSyncError("缺少同步时间戳") from exc
        try:
            verify_request(
                self._store.peer_key(peer),
                timestamp=ts,
                body=body,
                signature=str(headers.get(HDR_SIG) or ""),
            )
        except RemoteCryptoError as exc:
            raise RemoteSyncError(str(exc)) from exc
        return peer

    def handle_ingest(self, body: bytes, headers: dict[str, str]) -> dict[str, Any]:
        """收到一批推送：逐条解封、验序号、落库。返回已应用到哪个 ``seq``。"""
        peer = self.verify_incoming(body, headers)
        try:
            payload = json.loads(body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise RemoteSyncError("推送内容不是有效 JSON") from exc
        items = (payload or {}).get("items")
        if not isinstance(items, list):
            raise RemoteSyncError("推送内容缺少 items")
        applied = self._apply_items(items, peer)
        summary = self._repo.roster_summary()
        self._store.update_peer(peer["id"], last_seen_at=now_iso())
        return {
            "applied": applied,
            "count": len(items),
            "hosted": int(summary.get("hosted") or 0),
        }

    def _apply_items(self, items: list[Any], peer: dict[str, Any]) -> int:
        """按 ``seq`` 单调应用一批载荷；重复或过期的条目直接跳过（幂等）。"""
        secret = self._store.peer_key(peer)
        last = int(peer.get("seq_in") or 0)
        applied = 0
        self._applying = True
        try:
            for item in items:
                if not isinstance(item, dict):
                    continue
                try:
                    opened = open_payload(secret, item)
                except RemoteCryptoError as exc:
                    self._store.log("in", "push", "failed", str(exc))
                    raise RemoteSyncError(str(exc)) from exc
                seq = int(opened["seq"])
                kind = str(opened["kind"])
                if seq <= last:
                    # 已经应用过：重复投递不产生副作用。
                    continue
                try:
                    data = protocol.validate(kind, opened["payload"])
                except protocol.RemoteProtocolError as exc:
                    self._store.log("in", kind, "rejected", str(exc))
                    raise RemoteSyncError(str(exc)) from exc
                try:
                    detail = self._apply_one(kind, data)
                except Exception as exc:  # noqa: BLE001 - 单条失败不吞掉整批
                    self._store.log("in", kind, "failed", f"应用失败：{type(exc).__name__} {exc}")
                    raise RemoteSyncError(f"应用第 {seq} 条数据失败：{exc}") from exc
                last = seq
                applied += 1
                self._store.update_peer(peer["id"], seq_in=seq)
                if detail:
                    self._store.log("in", kind, "ok", detail)
        finally:
            self._applying = False
        return last

    def _apply_one(self, kind: str, payload: dict[str, Any]) -> str:
        """按类型落库；返回一行流水明细（不含任何令牌）。"""
        peer = self._store.peer() or {}
        origin = str(peer.get("fingerprint") or "")
        if kind == protocol.KIND_STRUCTURE:
            # 静音应用：名册落库不该再触发一次「本机变了」的推送，否则两台回声不断。
            with self._repo.muted():
                result = self._repo.apply_hosted_roster(
                    payload["accounts"], payload["tombstones"], origin=origin
                )
            return (
                f"名册同步：新增托管 {result['added']}，更新 {result['updated']}，"
                f"冲突 {result['conflicts']}，移除 {result['removed']}"
            )
        if kind == protocol.KIND_HEARTBEAT:
            return f"心跳 {payload.get('at') or ''}".strip()
        return ""

    def pull(self, *, limit: int = PUSH_BATCH) -> dict[str, Any]:
        """主动拉取（推送失败 / 重启后的兜底）。两台对称，谁都能拉。"""
        peer = self._store.peer()
        if peer is None:
            return {"applied": 0, "detail": "未配对"}
        base_url = str(peer.get("base_url") or "").rstrip("/")
        if not base_url:
            return {"applied": 0, "detail": "对端地址未知"}
        secret = self._store.peer_key(peer)
        since = int(peer.get("seq_in") or 0)
        path = f"{PULL_PATH}?since={since}"
        ts = int(time.time())
        headers = {
            HDR_PEER: str(peer.get("fingerprint") or ""),
            HDR_TS: str(ts),
            HDR_SIG: sign_request(secret, timestamp=ts, body=path.encode("utf-8")),
        }
        try:
            with self._client_factory() as client:
                response = client.get(f"{base_url}{path}", headers=headers)
        except httpx.HTTPError as exc:
            return {"applied": 0, "detail": f"连不上对端：{type(exc).__name__}"}
        if response.status_code >= 400:
            return {"applied": 0, "detail": _readable_error(response, "拉取被拒绝")}
        try:
            body = response.json() or {}
        except ValueError:
            return {"applied": 0, "detail": "对方返回的不是有效响应"}
        applied = self._apply_items(body.get("items") or [], peer)
        self._store.update_peer(peer["id"], last_pull_at=now_iso(), last_seen_at=now_iso())
        return {"applied": applied, "detail": ""}

    # ------------------------------------------------------------- 跟随态

    def prune(self) -> None:
        """维护性清理：已发出的老队列条目、过期配对码、超量流水。"""
        self._store.prune()

    # ------------------------------------------------------------- 状态

    def status(self) -> dict[str, Any]:
        """设置页要的全部只读状态（不含任何密钥与令牌）。"""
        peer = self._store.peer()
        summary = self._repo.roster_summary()
        payload: dict[str, Any] = {
            "role": str(peer.get("role") or "") if peer else "",
            "host": self._host,
            "peer": None,
            "pairCode": self.pair_pending(),
            "accounts": summary,
            "log": self._store.recent_log(limit=20),
        }
        if peer is not None:
            payload["peer"] = {
                "baseUrl": peer.get("base_url") or "",
                "fingerprint": peer.get("fingerprint") or "",
                "state": peer.get("state") or PEER_ACTIVE,
                "createdAt": peer.get("created_at"),
                "lastSeenAt": peer.get("last_seen_at"),
                "lastPushAt": peer.get("last_push_at"),
                "lastPullAt": peer.get("last_pull_at"),
                "seqOut": int(peer.get("seq_out") or 0),
                "seqIn": int(peer.get("seq_in") or 0),
                "pending": self._store.pending_count(peer["id"]),
            }
        return payload


def _readable_error(response: httpx.Response, fallback: str) -> str:
    """把对端的 ``{"detail": ...}`` 取成一句人话；没有就带上状态码。"""
    try:
        body = response.json()
    except ValueError:
        body = None
    if isinstance(body, dict):
        detail = body.get("detail")
        if isinstance(detail, str) and detail.strip():
            return detail.strip()
    return f"{fallback}（HTTP {response.status_code}）"
