"""远程同步的落盘：配对结果、发件箱、同步流水。

设计取舍：

- **只支持一条通道**（一个远端）。同一个号被两台机器同时写令牌，正是这轮要消灭的
  事故；真要接第三台设备，应当先做「多权威」的设计，而不是在这里开个数组。
- 发件箱的 ``seq`` 用 SQLite 自增主键，天然单调递增；接收方只接受更大的 ``seq``，
  所以重复投递 / 乱序回灌都不会产生副作用（幂等）。
- 队列里存的是 ``SecretBox`` 封过的密文（与凭据同一套），明文令牌不落盘。
- 同一个待发条目（``kind + dedupe_key`` 相同）再次入队时**原地更新**：只保留最新
  一份，队列不会随修改次数膨胀。已发出的条目不动 —— 那个 ``seq`` 接收方已经应用过。
"""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from chaierww.domain.remote.crypto import fingerprint_of, new_pair_key
from chaierww.infra.db import now_iso, transaction
from chaierww.infra.secrets import SecretBox

ROLE_AUTHORITY = "authority"
ROLE_FOLLOWER = "follower"
#: 通道状态：``active`` 正常；``rotated`` 已轮换密钥（旧密钥立刻失效）。
PEER_ACTIVE = "active"
PEER_ROTATED = "rotated"

#: 配对码有效期：10 分钟。够用户复制粘贴，又不至于长期挂着。
PAIR_CODE_TTL = timedelta(minutes=10)
#: 流水保留条数：同步频率低，保留最近这些足够定位「哪次没推成功」。
KEEP_LOG = 200
#: 已发出的队列条目保留时长：留几天便于排查，之后清掉。
KEEP_SENT = timedelta(days=3)


def _iso(moment: datetime) -> str:
    return moment.replace(microsecond=0).isoformat()


class RemoteStore:
    """远程同步的持久化层。所有方法都串行化，与账号仓储共用同一把连接锁。"""

    def __init__(
        self, conn: sqlite3.Connection, box: SecretBox, lock: threading.RLock | None = None
    ) -> None:
        self._conn = conn
        self._box = box
        self._lock = lock or threading.RLock()

    # ------------------------------------------------------------- 通道

    def peer(self) -> dict[str, Any] | None:
        """当前通道（没有就是未配对）。只返回状态为 active 的那一条。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM remote_peers WHERE state = ? ORDER BY created_at DESC LIMIT 1",
                (PEER_ACTIVE,),
            ).fetchone()
        return dict(row) if row is not None else None

    def peer_key(self, peer: dict[str, Any]) -> str:
        """解出通道密钥（内存里用，调用方不得落盘或打日志）。"""
        return self._box.open(peer["key_sealed"]).decode("utf-8")

    def create_peer(
        self,
        *,
        role: str,
        base_url: str = "",
        key: str | None = None,
        last_seen_at: str | None = None,
    ) -> dict[str, Any]:
        """建立通道。密钥缺省时现场生成（权威端下发密钥给跟随端）。"""
        secret = key or new_pair_key()
        peer_id = uuid.uuid4().hex
        now = now_iso()
        sealed = self._box.seal(secret.encode("utf-8"))
        with self._lock, transaction(self._conn):
            # 单通道：换配对 = 换掉旧的，旧密钥随即作废。
            self._conn.execute(
                "UPDATE remote_peers SET state = ? WHERE state = ?",
                (PEER_ROTATED, PEER_ACTIVE),
            )
            self._conn.execute(
                """
                INSERT INTO remote_peers (
                    id, role, base_url, fingerprint, key_sealed, state, created_at,
                    last_seen_at, last_push_at, last_pull_at, seq_out, seq_in
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, 0, 0)
                """,
                (
                    peer_id,
                    role,
                    base_url.strip().rstrip("/"),
                    fingerprint_of(secret),
                    sealed,
                    PEER_ACTIVE,
                    now,
                    last_seen_at,
                ),
            )
        return self.peer() or {}

    def update_peer(self, peer_id: str, **fields: Any) -> None:
        """白名单字段更新；未知字段直接忽略（调用方写错别名不该 500）。"""
        allowed = {
            "base_url",
            "last_seen_at",
            "last_push_at",
            "last_pull_at",
            "seq_out",
            "seq_in",
            "state",
            "fingerprint",
        }
        pairs = [(key, value) for key, value in fields.items() if key in allowed]
        if not pairs:
            return
        sql = ", ".join(f"{key} = ?" for key, _ in pairs)
        with self._lock, transaction(self._conn):
            self._conn.execute(
                f"UPDATE remote_peers SET {sql} WHERE id = ?",
                (*(value for _, value in pairs), peer_id),
            )

    def rotate_peer(self, peer: dict[str, Any], *, base_url: str | None = None) -> dict[str, Any]:
        """轮换密钥：作废旧通道并另起一条（旧对端下次请求就会签名失败）。"""
        role = str(peer.get("role") or ROLE_AUTHORITY)
        url = base_url if base_url is not None else str(peer.get("base_url") or "")
        return self.create_peer(role=role, base_url=url)

    def unpair(self) -> None:
        """解除配对：通道作废，队列与流水保留（便于回看最后一次同步）。"""
        with self._lock, transaction(self._conn):
            self._conn.execute(
                "UPDATE remote_peers SET state = ? WHERE state = ?", (PEER_ROTATED, PEER_ACTIVE)
            )

    # ------------------------------------------------------------- 配对码

    def issue_pair_code(self, *, ttl: timedelta = PAIR_CODE_TTL) -> dict[str, Any]:
        """生成一次性配对码（只存哈希）。同一时刻只有最后一个有效。"""
        from chaierww.domain.remote.crypto import hash_pair_token

        token = new_pair_key()
        now = datetime.now(UTC).replace(microsecond=0)
        expires = _iso(now + ttl)
        with self._lock, transaction(self._conn):
            self._conn.execute("DELETE FROM remote_pair_codes WHERE used_at IS NULL")
            self._conn.execute(
                "INSERT INTO remote_pair_codes (token_hash, created_at, expires_at, used_at) "
                "VALUES (?, ?, ?, NULL)",
                (hash_pair_token(token), _iso(now), expires),
            )
        return {"token": token, "expiresAt": expires}

    def consume_pair_code(self, token: str) -> bool:
        """核销配对码：一次性，过期或已用过都返回 ``False``。"""
        from chaierww.domain.remote.crypto import hash_pair_token

        digest = hash_pair_token(token)
        now = datetime.now(UTC).replace(microsecond=0).isoformat()
        with self._lock, transaction(self._conn):
            row = self._conn.execute(
                "SELECT expires_at, used_at FROM remote_pair_codes WHERE token_hash = ?",
                (digest,),
            ).fetchone()
            if row is None or row["used_at"] is not None or str(row["expires_at"]) < now:
                return False
            self._conn.execute(
                "UPDATE remote_pair_codes SET used_at = ? WHERE token_hash = ?", (now, digest)
            )
        return True

    def pending_pair_code(self) -> dict[str, Any] | None:
        """仍在有效期内、尚未使用的配对码（界面据此显示「已生成，还有 X 分钟」）。"""
        now = datetime.now(UTC).replace(microsecond=0).isoformat()
        with self._lock:
            row = self._conn.execute(
                "SELECT expires_at FROM remote_pair_codes "
                "WHERE used_at IS NULL AND expires_at > ? ORDER BY created_at DESC LIMIT 1",
                (now,),
            ).fetchone()
        return {"expiresAt": row["expires_at"]} if row is not None else None

    # ------------------------------------------------------------- 发件箱

    def enqueue(
        self, peer_id: str, *, kind: str, dedupe_key: str, payload: dict[str, Any]
    ) -> int:
        """入队一条待推载荷，返回它的 ``seq``。

        **只更新尚未发出的同键条目**：已发出的那条 ``seq`` 接收方已经应用过，
        改它的内容也不会被再次接受（``seq`` 不增）。宁可多一条新记录，
        也不要让「改了但推不出去」这种状态出现。
        """
        sealed = self._box.seal(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
        now = now_iso()
        with self._lock, transaction(self._conn):
            row = self._conn.execute(
                "SELECT seq FROM remote_outbox WHERE peer_id = ? AND kind = ? "
                "AND dedupe_key = ? AND sent_at IS NULL ORDER BY seq DESC LIMIT 1",
                (peer_id, kind, dedupe_key),
            ).fetchone()
            if row is not None:
                seq = int(row["seq"])
                self._conn.execute(
                    "UPDATE remote_outbox SET sealed = ?, created_at = ?, attempts = 0, "
                    "next_attempt_at = NULL, last_error = '' WHERE seq = ?",
                    (sealed, now, seq),
                )
            else:
                cursor = self._conn.execute(
                    "INSERT INTO remote_outbox (peer_id, kind, dedupe_key, sealed, created_at, "
                    "sent_at, attempts, next_attempt_at, last_error) "
                    "VALUES (?, ?, ?, ?, ?, NULL, 0, NULL, '')",
                    (peer_id, kind, dedupe_key, sealed, now),
                )
                seq = int(cursor.lastrowid or 0)
            self._conn.execute(
                "UPDATE remote_peers SET seq_out = MAX(seq_out, ?) WHERE id = ?", (seq, peer_id)
            )
        return seq

    def pending(self, peer_id: str, *, limit: int = 20) -> list[dict[str, Any]]:
        """取下一批发件（按 seq 升序，跳过还在退避期的条目）。"""
        now = now_iso()
        with self._lock:
            rows = self._conn.execute(
                "SELECT seq, kind, dedupe_key, sealed, attempts FROM remote_outbox "
                "WHERE peer_id = ? AND sent_at IS NULL "
                "AND (next_attempt_at IS NULL OR next_attempt_at <= ?) "
                "ORDER BY seq ASC LIMIT ?",
                (peer_id, now, max(1, int(limit))),
            ).fetchall()
        return [
            {
                "seq": int(row["seq"]),
                "kind": row["kind"],
                "dedupeKey": row["dedupe_key"],
                "attempts": int(row["attempts"]),
                "payload": json.loads(self._box.open(row["sealed"]).decode("utf-8")),
            }
            for row in rows
        ]

    def mark_sent(self, seq: int, *, at: str | None = None) -> None:
        with self._lock, transaction(self._conn):
            self._conn.execute(
                "UPDATE remote_outbox SET sent_at = ?, next_attempt_at = NULL, last_error = '' "
                "WHERE seq = ?",
                (at or now_iso(), int(seq)),
            )

    def mark_failed(self, seq: int, *, error: str, next_attempt_at: str | None) -> int:
        """记一次失败并排下次重试；返回累计失败次数（调用方据此算退避）。"""
        with self._lock, transaction(self._conn):
            self._conn.execute(
                "UPDATE remote_outbox SET attempts = attempts + 1, last_error = ?, "
                "next_attempt_at = ? WHERE seq = ?",
                (error[:500], next_attempt_at, int(seq)),
            )
            row = self._conn.execute(
                "SELECT attempts FROM remote_outbox WHERE seq = ?", (int(seq),)
            ).fetchone()
        return int(row["attempts"]) if row is not None else 1

    def pending_count(self, peer_id: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM remote_outbox WHERE peer_id = ? AND sent_at IS NULL",
                (peer_id,),
            ).fetchone()
        return int(row["n"] or 0) if row is not None else 0

    def outbox(self, peer_id: str, *, limit: int = 20) -> list[dict[str, Any]]:
        """拉取接口用：把待推条目原样交给对方（不含明文，仍在密文里）。"""
        return self.pending(peer_id, limit=limit)

    def prune(self) -> None:
        """清理过期数据：已发出的老条目、过期的配对码、超量的流水。"""
        cutoff = _iso(datetime.now(UTC) - KEEP_SENT)
        now = datetime.now(UTC).replace(microsecond=0).isoformat()
        with self._lock, transaction(self._conn):
            self._conn.execute(
                "DELETE FROM remote_outbox WHERE sent_at IS NOT NULL AND sent_at < ?", (cutoff,)
            )
            self._conn.execute(
                "DELETE FROM remote_pair_codes WHERE expires_at < ? AND used_at IS NULL", (now,)
            )
            self._conn.execute(
                "DELETE FROM remote_log WHERE seq <= "
                "(SELECT MAX(seq) - ? FROM remote_log)",
                (KEEP_LOG,),
            )

    # ------------------------------------------------------------- 流水

    def log(self, direction: str, kind: str, result: str, detail: str = "") -> None:
        """记一条同步流水。**只写账号标识与结论**，不写任何令牌。"""
        with self._lock, transaction(self._conn):
            self._conn.execute(
                "INSERT INTO remote_log (at, direction, kind, result, detail) "
                "VALUES (?, ?, ?, ?, ?)",
                (now_iso(), direction, kind, result, detail[:500]),
            )

    def recent_log(self, *, limit: int = 30) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT at, direction, kind, result, detail FROM remote_log "
                "ORDER BY seq DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
        return [dict(row) for row in rows]
