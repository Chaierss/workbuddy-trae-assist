from __future__ import annotations

import functools
import json
import logging
import sqlite3
import threading
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any, TypeVar

from chaierww.domain.accounts.models import (
    Account,
    CredentialState,
    SyncRole,
    UpsertResult,
)
from chaierww.domain.scopes import require_implemented
from chaierww.infra.db import now_iso, transaction
from chaierww.infra.secrets import SecretBox

logger = logging.getLogger("chaierww")

_F = TypeVar("_F", bound=Callable[..., Any])

#: 「网络类失败」的 SQL 判定（``activity_failures`` 用）。这类失败只是本机 / 网关
#: 临时不通，同一天拿到过 ``done`` / ``upstream`` 的确定结论后就不该再挂着告警。
_NETWORK_FAILURE_SQL = (
    "message LIKE '%网络请求失败%' OR message LIKE '%连接超时%' "
    "OR message LIKE '%连接被拒绝%' OR message LIKE '%连接被中断%' "
    "OR message LIKE '%域名解析%' OR message LIKE '%getaddrinfo%' "
    "OR message LIKE '%timed out%' OR message LIKE '%上游网关%' "
    "OR message LIKE '%上游限流%' OR message LIKE '%上游服务异常%'"
)


class AccountNotFound(LookupError):
    pass


class AccountNotInTrash(RuntimeError):
    """账号存在，但不在回收站里，因此不允许永久删除。

    不复用 ``AccountNotFound``：那个语义是「这个 id 不存在」，映射 404；
    「存在但不该删」是状态冲突，应该映射 409。
    """


class HostedAccountError(RuntimeError):
    """该账号归另一台机器，本机只有一张只读占位卡。

    占位卡没有凭据，任何「顺手也给它跑一次」的动作都只会得到一句
    「无可用凭据」。所以要在入口挡住，并说清该去哪台机器操作。
    """


def _serialized(method: _F) -> _F:
    """同一时刻只允许一个操作持有连接。

    SQLite 单连接可在多线程使用（底层 serialized 模式），但事务是连接级的：
    两个线程的 BEGIN/COMMIT 交错会互相污染。这里用可重入锁把整个操作串起来，
    方法内部的自我调用不会死锁。
    """

    @functools.wraps(method)
    def wrapper(self: AccountRepository, *args: Any, **kwargs: Any) -> Any:
        with self._lock:
            return method(self, *args, **kwargs)

    return wrapper  # type: ignore[return-value]


class AccountRepository:
    """账号库的数据访问层。

    只负责数据读写与唯一性约束；"能不能删""该不该切"属于业务规则，
    放在 service 层，避免这里混入运行时状态判断。
    """

    def __init__(self, conn: sqlite3.Connection, box: SecretBox) -> None:
        self._conn = conn
        self._box = box
        self._lock = threading.RLock()
        #: 账号数据变化的旁听者（远程同步推送器）。仓储不认识同步协议，
        #: 只负责说「我改了哪类数据」；谁关心谁自己注册，避免反向依赖。
        self._listener: Callable[[str, str], None] | None = None
        self._muted = threading.local()

    def set_change_listener(self, listener: Callable[[str, str], None] | None) -> None:
        """注册数据变化旁听者：``listener(kind, account_id)``。

        kind 只有 ``structure``：号池名册（增删改）变了，配了远端就推一份新名册过去。
        **没有**凭据类通知 —— 这一版不交换令牌，通知了也无从推送。
        """
        self._listener = listener

    @contextmanager
    def muted(self) -> Iterator[None]:
        """临时期内关闭旁听：应用远端推来的数据时，不该再原样推回去。"""
        previous = getattr(self._muted, "on", False)
        self._muted.on = True
        try:
            yield
        finally:
            self._muted.on = previous

    def _notify(self, kind: str, account_id: str) -> None:
        """通知变化；旁听者出错绝不能影响写入本身。"""
        if self._listener is None or getattr(self._muted, "on", False):
            return
        try:
            self._listener(kind, account_id)
        except Exception:  # noqa: BLE001 - 排队失败不该让一次导入失败
            logger.warning("远程同步排队失败（account=%s, kind=%s）", account_id, kind)

    @property
    def lock(self) -> threading.RLock:
        """与其它仓储共享的连接锁。

        SQLite 的事务是**连接级**的：``SyncRepository`` 若自带一把锁，仍可能与
        本仓储的事务交错。把同一把 RLock 传过去，跨仓储的读改写才真正串行。
        """
        return self._lock

    # ---------- 写入 ----------

    @_serialized
    def upsert(
        self,
        *,
        scope: str,
        external_id: str,
        display_name: str,
        credential: dict[str, object],
        credential_kind: str = "session",
        avatar_path: str | None = None,
        source: str = "local_import",
        expires_at: str | None = None,
    ) -> UpsertResult:
        require_implemented(scope)
        if not external_id or not external_id.strip():
            raise ValueError("账号唯一标识不能为空")
        if not display_name or not display_name.strip():
            raise ValueError("账号显示名不能为空")

        now = now_iso()
        sealed = self._box.seal(json.dumps(credential, ensure_ascii=False).encode("utf-8"))

        with transaction(self._conn):
            row = self._conn.execute(
                "SELECT * FROM accounts WHERE scope = ? AND external_id = ?",
                (scope, external_id),
            ).fetchone()

            if row is not None and row["sync_role"] == SyncRole.HOSTED.value:
                # 在托管号上重新登录 = 收回归属：本机从现在起持有凭据，对端那张卡
                # 会在下一轮名册交换时变成「在你这儿」。这里不做任何阻止 ——
                # 阻止只会让用户以为「号被锁了」，而真正的冲突要靠归属互斥来表达。
                logger.info("收回托管归属：%s", row["display_name"])

            if row is None:
                account_id = uuid.uuid4().hex
                created = True
                restored = False
                self._conn.execute(
                    """
                    INSERT INTO accounts (
                        id, scope, external_id, display_name, note, avatar_path,
                        source, credential_state, last_used_at, created_at, updated_at, deleted_at
                    ) VALUES (?, ?, ?, ?, '', ?, ?, ?, NULL, ?, ?, NULL)
                    """,
                    (
                        account_id,
                        scope,
                        external_id,
                        display_name.strip(),
                        avatar_path,
                        source,
                        CredentialState.UNVERIFIED.value,
                        now,
                        now,
                    ),
                )
            else:
                account_id = row["id"]
                created = False
                restored = row["deleted_at"] is not None
                self._conn.execute(
                    """
                    UPDATE accounts
                       SET display_name = ?,
                           avatar_path = COALESCE(?, avatar_path),
                           source = ?,
                           credential_state = ?,
                           credential_generation = credential_generation + 1,
                           sync_role = 'local',
                           sync_origin = CASE
                               WHEN sync_role = 'hosted' THEN '' ELSE sync_origin
                           END,
                           updated_at = ?,
                           deleted_at = NULL
                     WHERE id = ?
                    """,
                    (
                        display_name.strip(),
                        avatar_path,
                        source,
                        CredentialState.UNVERIFIED.value,
                        now,
                        account_id,
                    ),
                )

            self._conn.execute(
                "UPDATE credentials SET is_current = 0 WHERE account_id = ?", (account_id,)
            )
            self._conn.execute(
                """
                INSERT INTO credentials (
                    id, account_id, kind, sealed, created_at, expires_at, is_current
                ) VALUES (?, ?, ?, ?, ?, ?, 1)
                """,
                (uuid.uuid4().hex, account_id, credential_kind, sealed, now, expires_at),
            )
            # 新凭据 = 新起点：清掉旧的续期探测记录，否则熔断计数会让
            # 刚重新登录的号继续被当成「连续认证失败」跳过。
            self._conn.execute(
                "DELETE FROM credential_probes WHERE account_id = ?", (account_id,)
            )

        fresh = self.get(account_id)
        self._notify("structure", account_id)
        return UpsertResult(created=created, restored=restored, account=fresh)

    @_serialized
    def update_note(self, account_id: str, note: str) -> Account:
        with transaction(self._conn):
            cursor = self._conn.execute(
                "UPDATE accounts SET note = ?, updated_at = ? WHERE id = ?",
                (note, now_iso(), account_id),
            )
            if cursor.rowcount == 0:
                raise AccountNotFound(account_id)
        self._notify("structure", account_id)
        return self.get(account_id)

    @_serialized
    def update_group(self, account_id: str, group: str) -> Account:
        """改分组。空串 = 未分组；不校验重名，分组只是自由文本标签。"""
        with transaction(self._conn):
            cursor = self._conn.execute(
                "UPDATE accounts SET group_name = ?, updated_at = ? WHERE id = ?",
                (group, now_iso(), account_id),
            )
            if cursor.rowcount == 0:
                raise AccountNotFound(account_id)
        self._notify("structure", account_id)
        return self.get(account_id)

    @_serialized
    def update_profile(
        self,
        account_id: str,
        *,
        display_name: str | None = None,
        avatar_path: str | None = None,
    ) -> Account:
        """更新平台侧给的展示资料（昵称 / 头像）。

        与 :meth:`upsert` 严格分开：这里不动凭据、不动凭据状态，也不碰备注和分组 ——
        刷新资料不该把「已验证」的号打回「未验证」，更不该覆盖用户自己整理的信息。
        """
        fields: list[str] = []
        values: list[object] = []
        if display_name and display_name.strip():
            fields.append("display_name = ?")
            values.append(display_name.strip())
        if avatar_path:
            fields.append("avatar_path = ?")
            values.append(avatar_path)
        if not fields:
            return self.get(account_id)
        fields.append("updated_at = ?")
        values.append(now_iso())
        values.append(account_id)
        with transaction(self._conn):
            cursor = self._conn.execute(
                f"UPDATE accounts SET {', '.join(fields)} WHERE id = ?", tuple(values)
            )
            if cursor.rowcount == 0:
                raise AccountNotFound(account_id)
        return self.get(account_id)

    @_serialized
    def replace_credential(
        self,
        account_id: str,
        *,
        credential: dict[str, object],
        kind: str,
        expires_at: str | None,
    ) -> None:
        """用一份续期后的凭据替换当前凭据（旧行保留，`is_current=0`）。

        只动 `credentials` 与 `accounts.updated_at`：显示名、备注、删除状态、
        凭据状态一律不在这里改 —— 状态由生命周期服务按结论单独写。
        """
        sealed = self._box.seal(json.dumps(credential, ensure_ascii=False).encode("utf-8"))
        now = now_iso()
        with transaction(self._conn):
            row = self._conn.execute(
                "SELECT 1 FROM accounts WHERE id = ?", (account_id,)
            ).fetchone()
            if row is None:
                raise AccountNotFound(account_id)
            self._conn.execute(
                "UPDATE credentials SET is_current = 0 WHERE account_id = ?", (account_id,)
            )
            self._conn.execute(
                """
                INSERT INTO credentials (
                    id, account_id, kind, sealed, created_at, expires_at, is_current
                ) VALUES (?, ?, ?, ?, ?, ?, 1)
                """,
                (uuid.uuid4().hex, account_id, kind, sealed, now, expires_at),
            )
            self._conn.execute(
                "UPDATE accounts SET updated_at = ?, "
                "credential_generation = credential_generation + 1 WHERE id = ?",
                (now, account_id),
            )
        self._notify("credential", account_id)

    @_serialized
    def probe_times(self, account_ids: list[str] | tuple[str, ...]) -> dict[str, str]:
        """批量读「上次凭据探测时间」，供盲续期节流判定。"""
        wanted = [str(item) for item in account_ids if str(item)]
        if not wanted:
            return {}
        placeholders = ",".join("?" for _ in wanted)
        rows = self._conn.execute(
            f"SELECT account_id, probed_at FROM credential_probes "
            f"WHERE account_id IN ({placeholders})",
            wanted,
        ).fetchall()
        return {str(row["account_id"]): str(row["probed_at"]) for row in rows}

    @_serialized
    def probe_failures(
        self, account_ids: list[str] | tuple[str, ...]
    ) -> dict[str, int]:
        """批量读「连续认证失败次数」，用于续期熔断。"""
        wanted = [str(item) for item in account_ids if str(item)]
        if not wanted:
            return {}
        placeholders = ",".join("?" for _ in wanted)
        rows = self._conn.execute(
            f"SELECT account_id, failures FROM credential_probes "
            f"WHERE account_id IN ({placeholders})",
            wanted,
        ).fetchall()
        return {str(row["account_id"]): int(row["failures"]) for row in rows}

    @_serialized
    def probe_records(
        self, account_ids: list[str] | tuple[str, ...]
    ) -> dict[str, dict[str, object]]:
        """批量读凭据巡检明细，供号池卡片展示「上次巡检 / 上次续期 / 失败原因」。"""
        wanted = [str(item) for item in account_ids if str(item)]
        if not wanted:
            return {}
        placeholders = ",".join("?" for _ in wanted)
        rows = self._conn.execute(
            f"SELECT account_id, probed_at, status, failures, detail, last_code, "
            f"last_refresh_at, next_retry_at FROM credential_probes "
            f"WHERE account_id IN ({placeholders})",
            wanted,
        ).fetchall()
        return {
            str(row["account_id"]): {
                "probedAt": str(row["probed_at"] or ""),
                "status": str(row["status"] or ""),
                "failures": int(row["failures"] or 0),
                "detail": str(row["detail"] or ""),
                "lastCode": str(row["last_code"] or ""),
                "lastRefreshAt": (
                    str(row["last_refresh_at"]) if row["last_refresh_at"] else None
                ),
                "nextRetryAt": (
                    str(row["next_retry_at"]) if row["next_retry_at"] else None
                ),
            }
            for row in rows
        }

    @_serialized
    def record_probe(
        self,
        account_id: str,
        status: str,
        *,
        failed: bool = False,
        detail: str = "",
        error_code: str = "",
        refreshed: bool = False,
        next_retry_at: str | None = None,
    ) -> None:
        """记一次续期探测（无论成败）。过期时间未知的号靠它做 12 小时节流。

        ``failed=True`` 时把连续认证失败次数 +1，成功则清零 —— 连续 3 次后
        调度停止自动续期（见 ``credential_lifecycle.AUTH_FAILURE_LIMIT``）。
        ``refreshed=True`` 才更新 ``last_refresh_at``：失败不该伪装成「刚续期过」。
        同一事务里追加一条历史，每号只保留最近 20 条。
        """
        increment = 1 if failed else 0
        now = now_iso()
        with transaction(self._conn):
            self._conn.execute(
                """
                INSERT INTO credential_probes (
                    account_id, probed_at, status, failures, detail, last_code,
                    last_refresh_at, next_retry_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (account_id) DO UPDATE SET
                    probed_at = excluded.probed_at,
                    status = excluded.status,
                    failures = CASE
                        WHEN ? = 1 THEN credential_probes.failures + 1
                        ELSE 0
                    END,
                    detail = excluded.detail,
                    last_code = excluded.last_code,
                    last_refresh_at = COALESCE(
                        excluded.last_refresh_at, credential_probes.last_refresh_at
                    ),
                    next_retry_at = excluded.next_retry_at
                """,
                (
                    account_id,
                    now,
                    status,
                    increment,
                    detail,
                    error_code,
                    now if refreshed else None,
                    next_retry_at,
                    increment,
                ),
            )
            self._conn.execute(
                """
                INSERT INTO credential_probe_log (
                    account_id, at, status, code, detail, refreshed, next_retry_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    account_id,
                    now,
                    status,
                    error_code,
                    detail,
                    1 if refreshed else 0,
                    next_retry_at,
                ),
            )
            self._conn.execute(
                """
                DELETE FROM credential_probe_log
                WHERE account_id = ?
                  AND seq NOT IN (
                      SELECT seq FROM credential_probe_log
                      WHERE account_id = ?
                      ORDER BY seq DESC
                      LIMIT 20
                  )
                """,
                (account_id, account_id),
            )

    @_serialized
    def probe_history(
        self, account_id: str, limit: int = 20
    ) -> list[dict[str, object]]:
        """某号最近的巡检记录（新的在前）。"""
        rows = self._conn.execute(
            "SELECT at, status, code, detail, refreshed, next_retry_at "
            "FROM credential_probe_log WHERE account_id = ? "
            "AND status NOT IN ('login_invalid', 'login_valid') "
            "ORDER BY seq DESC LIMIT ?",
            (account_id, max(1, min(20, int(limit)))),
        ).fetchall()
        return [
            {
                "at": str(row["at"] or ""),
                "status": str(row["status"] or ""),
                "code": str(row["code"] or ""),
                "detail": str(row["detail"] or ""),
                "refreshed": bool(row["refreshed"]),
                "nextRetryAt": (
                    str(row["next_retry_at"]) if row["next_retry_at"] else None
                ),
            }
            for row in rows
        ]

    @_serialized
    def probe_log(
        self, account_id: str, *, limit: int = 40, before: str | None = None
    ) -> list[dict[str, object]]:
        """某号的巡检流水（含登录探测），供账号时间线合并展示。

        与 ``probe_history`` 的区别：这里不筛状态、上限放宽到时间线一页的量，
        因为时间线回答的是「这个号都发生过什么」，不是「为什么续不上」。
        """
        size = max(1, min(200, int(limit)))
        sql = (
            "SELECT at, status, code, detail, refreshed, next_retry_at "
            "FROM credential_probe_log WHERE account_id = ?"
        )
        params: list[object] = [account_id]
        if before:
            sql += " AND at < ?"
            params.append(before)
        sql += " ORDER BY seq DESC LIMIT ?"
        params.append(size)
        rows = self._conn.execute(sql, tuple(params)).fetchall()
        return [
            {
                "at": str(row["at"] or ""),
                "status": str(row["status"] or ""),
                "code": str(row["code"] or ""),
                "detail": str(row["detail"] or ""),
                "refreshed": bool(row["refreshed"]),
                "nextRetryAt": (
                    str(row["next_retry_at"]) if row["next_retry_at"] else None
                ),
            }
            for row in rows
        ]

    @_serialized
    def switch_jobs_for(
        self, account_id: str, *, limit: int = 40, before: str | None = None
    ) -> list[dict[str, object]]:
        """某号参与的切号任务（作为来源或目标都算），新的在前。"""
        size = max(1, min(200, int(limit)))
        sql = (
            "SELECT id, scope, source_account_id, target_account_id, state, failed_step, "
            "error, started_at, finished_at FROM switch_jobs "
            "WHERE (source_account_id = ? OR target_account_id = ?)"
        )
        params: list[object] = [account_id, account_id]
        if before:
            sql += " AND started_at < ?"
            params.append(before)
        sql += " ORDER BY started_at DESC LIMIT ?"
        params.append(size)
        rows = self._conn.execute(sql, tuple(params)).fetchall()
        return [
            {
                "id": str(row["id"]),
                "scope": str(row["scope"] or ""),
                "sourceAccountId": row["source_account_id"],
                "targetAccountId": row["target_account_id"],
                "state": str(row["state"] or ""),
                "failedStep": str(row["failed_step"] or ""),
                "error": str(row["error"] or ""),
                "startedAt": str(row["started_at"] or ""),
                "finishedAt": row["finished_at"],
            }
            for row in rows
        ]

    @_serialized
    def activity_runs_for(
        self, account_id: str, *, limit: int = 40, before: str | None = None
    ) -> list[dict[str, object]]:
        """某号的活动执行流水（新的在前），供账号时间线合并展示。"""
        size = max(1, min(200, int(limit)))
        sql = (
            "SELECT id, activity_key, day, attempt, status, message, reward, at "
            "FROM activity_runs WHERE account_id = ?"
        )
        params: list[object] = [account_id]
        if before:
            sql += " AND at < ?"
            params.append(before)
        sql += " ORDER BY at DESC, rowid DESC LIMIT ?"
        params.append(size)
        rows = self._conn.execute(sql, tuple(params)).fetchall()
        return [
            {
                "id": str(row["id"]),
                "key": str(row["activity_key"]),
                "day": str(row["day"] or ""),
                "attempt": int(row["attempt"] or 1),
                "status": str(row["status"] or ""),
                "message": str(row["message"] or ""),
                "reward": row["reward"],
                "at": str(row["at"] or ""),
            }
            for row in rows
        ]

    @_serialized
    def clear_probe(self, account_id: str) -> None:
        """清除汇总探测行（保留历史），用于手动解除熔断。"""
        with transaction(self._conn):
            self._conn.execute(
                "DELETE FROM credential_probes WHERE account_id = ?", (account_id,)
            )

    @_serialized
    def record_reconcile(self, account_id: str, result: str) -> None:
        """记一次巡检前对账结论（已更新 / 无需更新 / 客户端未运行 等）。"""
        with transaction(self._conn):
            self._conn.execute(
                """
                INSERT INTO credential_reconcile (account_id, at, result)
                VALUES (?, ?, ?)
                ON CONFLICT (account_id) DO UPDATE SET
                    at = excluded.at,
                    result = excluded.result
                """,
                (account_id, now_iso(), result),
            )

    @_serialized
    def reconcile_records(
        self, account_ids: list[str] | tuple[str, ...]
    ) -> dict[str, dict[str, str]]:
        """批量读对账审计。"""
        wanted = [str(item) for item in account_ids if str(item)]
        if not wanted:
            return {}
        placeholders = ",".join("?" for _ in wanted)
        rows = self._conn.execute(
            f"SELECT account_id, at, result FROM credential_reconcile "
            f"WHERE account_id IN ({placeholders})",
            wanted,
        ).fetchall()
        return {
            str(row["account_id"]): {
                "at": str(row["at"] or ""),
                "result": str(row["result"] or ""),
            }
            for row in rows
        }

    @_serialized
    def set_login_probe(self, account_id: str, state: str, detail: str = "") -> None:
        """记录一次登录探测结论。探测失败（网络错误）时由调用方保持原状态不变。

        同时往巡检历史追加一行 ``login_valid`` / ``login_invalid``：
        稳定度视图要按窗口统计「登录失效次数」，但又不该另开一张表。
        凭据历史读取处会过滤这两个状态，避免混进续期时间线。
        """
        stamp = now_iso()
        log_status = "login_invalid" if state in ("invalid", "blocked") else "login_valid"
        with transaction(self._conn):
            cursor = self._conn.execute(
                """
                UPDATE accounts
                   SET login_state = ?, last_login_probe_at = ?, login_probe_detail = ?
                 WHERE id = ?
                """,
                (state, stamp, detail or "", account_id),
            )
            if cursor.rowcount == 0:
                raise AccountNotFound(account_id)
            self._conn.execute(
                """
                INSERT INTO credential_probe_log (
                    account_id, at, status, code, detail, refreshed, next_retry_at
                ) VALUES (?, ?, ?, '', ?, 0, NULL)
                """,
                (account_id, stamp, log_status, detail or ""),
            )
            self._conn.execute(
                """
                DELETE FROM credential_probe_log
                WHERE account_id = ?
                  AND seq NOT IN (
                      SELECT seq FROM credential_probe_log
                      WHERE account_id = ?
                      ORDER BY seq DESC
                      LIMIT 20
                  )
                """,
                (account_id, account_id),
            )

    @_serialized
    def login_probes(
        self, account_ids: list[str] | tuple[str, ...]
    ) -> dict[str, dict[str, str]]:
        """批量读登录探测结论（未探测过的号不会出现在结果里）。"""
        wanted = [str(item) for item in account_ids if str(item)]
        if not wanted:
            return {}
        placeholders = ",".join("?" for _ in wanted)
        rows = self._conn.execute(
            f"SELECT id, login_state, last_login_probe_at, login_probe_detail "
            f"FROM accounts WHERE id IN ({placeholders})",
            wanted,
        ).fetchall()
        return {
            str(row["id"]): {
                "state": str(row["login_state"] or "unknown"),
                "at": str(row["last_login_probe_at"] or ""),
                "detail": str(row["login_probe_detail"] or ""),
            }
            for row in rows
        }

    @_serialized
    def record_activity_runs(self, rows: list[dict[str, object]]) -> None:
        """追加活动执行流水；调用方负责只传已存在的 account_id。"""
        if not rows:
            return
        now = now_iso()
        with transaction(self._conn):
            self._conn.executemany(
                """
                INSERT INTO activity_runs (
                    id, account_id, activity_key, day, attempt, status, message,
                    reward, at, catalog_version, reason
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        uuid.uuid4().hex,
                        str(row.get("accountId") or ""),
                        str(row.get("key") or ""),
                        str(row.get("day") or ""),
                        int(row.get("attempt") or 1),
                        str(row.get("status") or ""),
                        str(row.get("message") or ""),
                        row.get("reward"),
                        now,
                        str(row.get("catalogVersion") or ""),
                        str(row.get("reason") or ""),
                    )
                    for row in rows
                ],
            )

    @_serialized
    def move_activity_runs(self, from_account_id: str, to_account_id: str) -> int:
        """把活动流水改挂到另一个账号上（合并重复条目时保住收益 / 成效历史）。

        只改 ``account_id``：流水本身是历史事实，不重算、不去重、不改结论。
        """
        with transaction(self._conn):
            cursor = self._conn.execute(
                "UPDATE activity_runs SET account_id = ? WHERE account_id = ?",
                (to_account_id, from_account_id),
            )
        return cursor.rowcount

    @_serialized
    def move_probes(self, from_account_id: str, to_account_id: str) -> None:
        """把续期探测记录改挂到保留账号（保留账号已有记录时不覆盖）。

        探测记录是「这个号连续失败几次、什么时候再试」的运行时状态：
        保留的那条已有自己的结论就以它为准，不被旧条目的熔断计数盖回去。
        """
        with transaction(self._conn):
            exists = self._conn.execute(
                "SELECT 1 FROM credential_probes WHERE account_id = ?", (to_account_id,)
            ).fetchone()
            if exists is None:
                self._conn.execute(
                    "UPDATE credential_probes SET account_id = ? WHERE account_id = ?",
                    (to_account_id, from_account_id),
                )

    @_serialized
    def activity_runs(self, since_day: str, limit: int = 500) -> list[dict[str, object]]:
        """按天读取活动执行流水（新的在前），供「最近执行」回看。"""
        rows = self._conn.execute(
            """
            SELECT account_id, activity_key, day, attempt, status, message, reward, at,
                   catalog_version
              FROM activity_runs
             WHERE day >= ?
             ORDER BY at DESC, rowid DESC
             LIMIT ?
            """,
            (since_day, max(1, int(limit))),
        ).fetchall()
        return [
            {
                "accountId": str(row["account_id"]),
                "key": str(row["activity_key"]),
                "day": str(row["day"]),
                "attempt": int(row["attempt"]),
                "status": str(row["status"]),
                "message": str(row["message"]),
                "reward": row["reward"],
                "at": str(row["at"]),
                "catalogVersion": str(row["catalog_version"] or ""),
            }
            for row in rows
        ]

    @_serialized
    def activity_catalog_versions(self, limit: int = 5) -> list[str]:
        """最近几版被记录的目录版本（新的在前，去重）。空版本号不算。"""
        rows = self._conn.execute(
            """
            SELECT catalog_version FROM activity_runs
             WHERE catalog_version != ''
             ORDER BY at DESC LIMIT ?
            """,
            (max(1, int(limit)),),
        ).fetchall()
        seen: list[str] = []
        for row in rows:
            version = str(row["catalog_version"] or "")
            if version and version not in seen:
                seen.append(version)
        return seen

    @_serialized
    def activity_failures(self, day: str) -> list[dict[str, str]]:
        """某天最终结论为 ``failed`` 的 (accountId, key) 组合，带失败原因。

        同一组合有多次尝试时取最近一次**失败**的原因；当天只要成功过一次就不再进
        重跑列表（后续检测被网关掐断，不代表活动没做成）。

        ``skipped`` 一般不推翻失败：失败后再跑一轮，往往因为「今天已经试过」被跳过，
        把它当成「已恢复」会让自动补跑彻底失效。例外有两种：

        - ``reason='done'`` 的跳过 —— 上游明确回了「今天已经做完了」（例如签到已领
          +100），活动本身已经达成；
        - 当天只有网络类失败，且拿到过 ``done`` / ``upstream`` 的确定结论 —— 网络抖动
          只让「重复校验」失败，活动本就没有可做项（例如成长任务回「没有可自动执行的
          成长任务」），再挂一整天告警只会让人白查一遍。

        业务 / 凭据类失败不享受第二条：它们重跑后仍然失败，跳过不能当恢复。

        判定在 SQL 里一次算完（窗口函数），不再把当天流水全读进 Python：
        号多时一天能有上千条，读回来再取「每组最新」既慢，也容易被调用方
        顺手加个 ``LIMIT`` 截断，把真正的失败项漏掉。
        """
        rows = self._conn.execute(
            f"""
            WITH flagged AS (
                SELECT account_id, activity_key, status, message, reason, at, rowid,
                       CASE
                           WHEN status = 'failed' AND ({_NETWORK_FAILURE_SQL}) THEN 1
                           ELSE 0
                       END AS network_fail,
                       CASE
                           WHEN status = 'failed' AND NOT ({_NETWORK_FAILURE_SQL}) THEN 1
                           ELSE 0
                       END AS other_fail,
                       CASE
                           WHEN status = 'skipped' AND reason IN ('done', 'upstream') THEN 1
                           ELSE 0
                       END AS benign_skip
                  FROM activity_runs
                 WHERE day = ?
            ),
            ranked AS (
                SELECT account_id, activity_key, status, message, at,
                       ROW_NUMBER() OVER (
                           PARTITION BY account_id, activity_key
                           ORDER BY CASE WHEN status = 'failed' THEN 0 ELSE 1 END,
                                    at DESC, rowid DESC
                       ) AS rn,
                       SUM(
                           CASE
                               WHEN status = 'ok'
                                 OR (status = 'skipped' AND reason = 'done') THEN 1
                               ELSE 0
                           END
                       ) OVER (
                           PARTITION BY account_id, activity_key
                       ) AS ok_seen,
                       SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) OVER (
                           PARTITION BY account_id, activity_key
                       ) AS failed_seen,
                       MAX(network_fail) OVER (
                           PARTITION BY account_id, activity_key
                       ) AS network_seen,
                       MAX(other_fail) OVER (
                           PARTITION BY account_id, activity_key
                       ) AS other_seen,
                       MAX(benign_skip) OVER (
                           PARTITION BY account_id, activity_key
                       ) AS benign_seen
                  FROM flagged
            )
            SELECT account_id, activity_key, message, at
              FROM ranked
             WHERE rn = 1 AND ok_seen = 0 AND failed_seen > 0
               AND NOT (network_seen = 1 AND other_seen = 0 AND benign_seen = 1)
             ORDER BY activity_key, account_id
            """,
            (day,),
        ).fetchall()
        return [
            {
                "accountId": str(row["account_id"]),
                "key": str(row["activity_key"]),
                "message": str(row["message"] or ""),
                "at": str(row["at"] or ""),
            }
            for row in rows
        ]

    @_serialized
    def activity_ok_keys(self, day: str) -> dict[str, set[str]]:
        """某天真正成功过的「账号 → 活动 key 集合」，供执行前降噪。

        只认 ``ok``：``skipped`` 里既有「今天已做完」也有「状态读不出来」，
        拿它当已完成会把没做完的项一起跳过。
        """
        rows = self._conn.execute(
            """
            SELECT DISTINCT account_id, activity_key FROM activity_runs
             WHERE day = ? AND status = 'ok'
            """,
            (day,),
        ).fetchall()
        done: dict[str, set[str]] = {}
        for row in rows:
            done.setdefault(str(row["account_id"]), set()).add(str(row["activity_key"]))
        return done

    @_serialized
    def activity_history(
        self, since_day: str, key: str | list[str] | None = None
    ) -> list[dict[str, object]]:
        """按天聚合活动执行结果（供活动详情里的趋势图）。

        同一 (天, 账号, 活动) 会被计划任务跑多轮：这里只取最终结论，
        当天成功过一次就记 ``ok``（后续检测失败不再翻红），并保留当天已得奖励。
        这样趋势图与「今日成效」是同一口径，不会把重复执行算成多次成功/失败。
        """
        where = "WHERE day >= ?"
        params: list[object] = [since_day]
        if key:
            keys = [key] if isinstance(key, str) else [item for item in key if item]
            if keys:
                placeholders = ",".join("?" for _ in keys)
                where += f" AND activity_key IN ({placeholders})"
                params.extend(keys)
        sql = f"""
            WITH ranked AS (
                SELECT day, account_id, activity_key, status,
                       ROW_NUMBER() OVER (
                           PARTITION BY day, account_id, activity_key
                           ORDER BY at DESC, rowid DESC
                       ) AS rn,
                       MAX(CASE WHEN status = 'ok' THEN 1 ELSE 0 END) OVER (
                           PARTITION BY day, account_id, activity_key
                       ) AS any_ok,
                       SUM(CASE WHEN reward > 0 THEN reward ELSE 0 END) OVER (
                           PARTITION BY day, account_id, activity_key
                       ) AS earned
                  FROM activity_runs
                  {where}
            )
            SELECT day, activity_key, status,
                   COUNT(*) AS count,
                   COALESCE(SUM(earned), 0) AS reward
              FROM (
                SELECT day, activity_key,
                       CASE WHEN any_ok = 1 THEN 'ok' ELSE status END AS status,
                       earned
                  FROM ranked
                 WHERE rn = 1
              )
             GROUP BY day, activity_key, status
             ORDER BY day ASC
        """
        rows = self._conn.execute(sql, params).fetchall()
        return [
            {
                "day": str(row["day"]),
                "key": str(row["activity_key"]),
                "status": str(row["status"]),
                "count": int(row["count"]),
                "reward": float(row["reward"] or 0),
            }
            for row in rows
        ]

    @_serialized
    def activity_rewards(self, since_day: str) -> list[dict[str, object]]:
        """按 (账号, 活动, 天) 聚合已记奖励。只读本地流水，不产生任何上游请求。"""
        rows = self._conn.execute(
            """
            SELECT account_id, activity_key, day, SUM(reward) AS reward
              FROM activity_runs
             WHERE day >= ? AND reward IS NOT NULL AND reward > 0
             GROUP BY account_id, activity_key, day
             ORDER BY day
            """,
            (since_day,),
        ).fetchall()
        return [
            {
                "accountId": str(row["account_id"]),
                "key": str(row["activity_key"]),
                "day": str(row["day"]),
                "reward": float(row["reward"] or 0),
            }
            for row in rows
        ]

    @_serialized
    def credential_expiries(
        self, account_ids: list[str] | tuple[str, ...]
    ) -> dict[str, str | None]:
        """批量读当前凭据的有效期，供列表一次取全（避免逐号查库）。"""
        wanted = [str(item) for item in account_ids if str(item)]
        if not wanted:
            return {}
        placeholders = ",".join("?" for _ in wanted)
        rows = self._conn.execute(
            f"""
            SELECT account_id, expires_at
              FROM credentials
             WHERE account_id IN ({placeholders}) AND is_current = 1
            """,
            wanted,
        ).fetchall()
        return {str(row["account_id"]): row["expires_at"] for row in rows}

    @_serialized
    def current_credentials(
        self, account_ids: list[str] | tuple[str, ...]
    ) -> dict[str, tuple[str, dict[str, object], str | None]]:
        """批量取当前凭据：`id -> (kind, 明文载荷, expires_at)`。

        **只给内部判定用**（可续期性 / 过期时间），返回值绝不能进接口响应或日志。
        """
        wanted = [str(item) for item in account_ids if str(item)]
        if not wanted:
            return {}
        placeholders = ",".join("?" for _ in wanted)
        rows = self._conn.execute(
            f"""
            SELECT account_id, kind, sealed, expires_at
              FROM credentials
             WHERE account_id IN ({placeholders}) AND is_current = 1
            """,
            wanted,
        ).fetchall()
        found: dict[str, tuple[str, dict[str, object], str | None]] = {}
        for row in rows:
            try:
                data = json.loads(self._box.open(row["sealed"]).decode("utf-8"))
            except (ValueError, OSError):
                continue
            if isinstance(data, dict):
                found[str(row["account_id"])] = (str(row["kind"]), data, row["expires_at"])
        return found

    @_serialized
    def credential_generation(self, account_id: str) -> int:
        """该账号当前登录态代际；账号不存在抛 ``AccountNotFound``。"""
        row = self._conn.execute(
            "SELECT credential_generation FROM accounts WHERE id = ?", (account_id,)
        ).fetchone()
        if row is None:
            raise AccountNotFound(account_id)
        return int(row[0])

    @_serialized
    def bump_credential_generation(self, account_id: str) -> int:
        """登录态发生实际变化时把代际 +1，返回新值。

        只在「确实写入了新凭据」时调用（回写内容相同会提前 return，不虚增代际）。
        """
        with transaction(self._conn):
            cursor = self._conn.execute(
                "UPDATE accounts SET credential_generation = credential_generation + 1, "
                "updated_at = ? WHERE id = ?",
                (now_iso(), account_id),
            )
            if cursor.rowcount == 0:
                raise AccountNotFound(account_id)
            row = self._conn.execute(
                "SELECT credential_generation FROM accounts WHERE id = ?", (account_id,)
            ).fetchone()
        return int(row[0])

    @_serialized
    def set_credential_state(self, account_id: str, state: CredentialState) -> None:
        with transaction(self._conn):
            cursor = self._conn.execute(
                "UPDATE accounts SET credential_state = ?, updated_at = ? WHERE id = ?",
                (state.value, now_iso(), account_id),
            )
            if cursor.rowcount == 0:
                raise AccountNotFound(account_id)

    @_serialized
    def touch_last_used(self, account_id: str, when: str | None = None) -> None:
        with transaction(self._conn):
            self._conn.execute(
                "UPDATE accounts SET last_used_at = ?, updated_at = ? WHERE id = ?",
                (when or now_iso(), now_iso(), account_id),
            )

    @_serialized
    def soft_delete(self, account_id: str) -> None:
        with transaction(self._conn):
            cursor = self._conn.execute(
                "UPDATE accounts SET deleted_at = ?, updated_at = ? "
                "WHERE id = ? AND deleted_at IS NULL",
                (now_iso(), now_iso(), account_id),
            )
            if cursor.rowcount == 0:
                raise AccountNotFound(f"{account_id}（不存在或已在回收站）")
        self._notify("structure", account_id)

    @_serialized
    def restore(self, account_id: str) -> Account:
        with transaction(self._conn):
            cursor = self._conn.execute(
                "UPDATE accounts SET deleted_at = NULL, updated_at = ? "
                "WHERE id = ? AND deleted_at IS NOT NULL",
                (now_iso(), account_id),
            )
            if cursor.rowcount == 0:
                raise AccountNotFound(f"{account_id}（不存在或不在回收站）")
        return self.get(account_id)

    @_serialized
    def purge_expired(self, days: int) -> int:
        cutoff = (datetime.now(UTC) - timedelta(days=days)).replace(microsecond=0).isoformat()
        with transaction(self._conn):
            cursor = self._conn.execute(
                "DELETE FROM accounts WHERE deleted_at IS NOT NULL AND deleted_at < ?",
                (cutoff,),
            )
        return cursor.rowcount

    @_serialized
    def purge(self, account_id: str) -> Account:
        """永久删除回收站里的一个账号，返回删前的行（供调用方做关联清理）。

        - 凭据由 ``credentials.account_id ... ON DELETE CASCADE`` 自动清掉，不显式删。
        - DELETE 的条件里再带一次 ``deleted_at IS NOT NULL``：防「读到在回收站、
          删除前恰好被恢复」的竞态，宁可 0 行也不误删。
        - 不做 bulk 版：批量场景需要逐条的失败原因，由调用方循环调用本方法。
        """
        with transaction(self._conn):
            row = self._conn.execute(
                "SELECT * FROM accounts WHERE id = ?", (account_id,)
            ).fetchone()
            if row is None:
                raise AccountNotFound(account_id)
            if row["deleted_at"] is None:
                raise AccountNotInTrash(f"{account_id}（不在回收站，不能永久删除）")
            cursor = self._conn.execute(
                "DELETE FROM accounts WHERE id = ? AND deleted_at IS NOT NULL",
                (account_id,),
            )
            if cursor.rowcount == 0:
                raise AccountNotInTrash(f"{account_id}（已被恢复，不能永久删除）")
        return Account.from_row(row)

    # ---------- 号池归属（2.19.0） ----------

    @_serialized
    def apply_hosted_roster(
        self,
        entries: list[dict[str, str]],
        tombstones: list[dict[str, str]],
        *,
        origin: str,
    ) -> dict[str, int]:
        """应用对端名册：对端声明「这些号归它」。

        只做三件事，全部围绕同一条约束 —— 本机不能用的号要看得见，但绝不能被本机动：

        1. 本机没有的号 → 建一张**占位卡**（无凭据、只读），界面显示「在另一台机器上」；
        2. 已是占位卡的号 → 跟进对端的昵称 / 备注 / 分组；
        3. 本机有凭据的号 → **不改归属**，只记一个冲突标记（``sync_origin``），
           让界面提示「这个号两端都有凭据，请在其中一边移交」。

        名册里消失的旧占位卡直接删行（它们本来就没有任何凭据，删掉不丢数据）；
        对端删掉的号走墓碑，同样只删占位卡。本机「移交」出去的卡不算占位卡 ——
        它们在等对端重新登录，不能被一次名册交换顺手抹掉。
        """
        added = 0
        updated = 0
        conflicts = 0
        removed = 0
        now = now_iso()
        seen: set[tuple[str, str]] = set()
        with transaction(self._conn):
            for entry in entries:
                scope = str(entry.get("scope") or "").strip()
                external_id = str(entry.get("externalId") or "").strip()
                if not scope or not external_id:
                    continue
                seen.add((scope, external_id))
                title = str(entry.get("displayName") or "").strip() or external_id
                note = str(entry.get("note") or "")
                group = str(entry.get("groupName") or "")
                row = self._conn.execute(
                    "SELECT id, sync_role FROM accounts WHERE scope = ? AND external_id = ?",
                    (scope, external_id),
                ).fetchone()
                if row is None:
                    self._conn.execute(
                        """
                        INSERT INTO accounts (
                            id, scope, external_id, display_name, note, group_name,
                            avatar_path, source, credential_state, last_used_at,
                            created_at, updated_at, deleted_at, sync_role, sync_origin,
                            sync_seen_at
                        ) VALUES (?, ?, ?, ?, ?, ?, NULL, 'remote_roster', ?, NULL,
                                  ?, ?, NULL, ?, ?, ?)
                        """,
                        (
                            uuid.uuid4().hex,
                            scope,
                            external_id,
                            title,
                            note,
                            group,
                            CredentialState.UNKNOWN.value,
                            now,
                            now,
                            SyncRole.HOSTED.value,
                            origin,
                            now,
                        ),
                    )
                    added += 1
                elif row["sync_role"] == SyncRole.HOSTED.value:
                    self._conn.execute(
                        """
                        UPDATE accounts
                           SET display_name = ?,
                               note = ?,
                               group_name = ?,
                               source = 'remote_roster',
                               sync_origin = ?,
                               sync_seen_at = ?,
                               deleted_at = NULL,
                               updated_at = ?
                         WHERE id = ?
                        """,
                        (title, note, group, origin, now, now, row["id"]),
                    )
                    updated += 1
                else:
                    # 本机也有这个号：只留冲突标记，不动归属、不动它的展示字段。
                    self._conn.execute(
                        "UPDATE accounts SET sync_origin = ?, sync_seen_at = ?, updated_at = ? "
                        "WHERE id = ?",
                        (origin, now, now, row["id"]),
                    )
                    conflicts += 1
            removed += self._drop_hosted_not_in(seen)
            for item in tombstones:
                scope = str(item.get("scope") or "").strip()
                external_id = str(item.get("externalId") or "").strip()
                if not scope or not external_id:
                    continue
                cursor = self._conn.execute(
                    "DELETE FROM accounts WHERE scope = ? AND external_id = ? AND sync_role = ?",
                    (scope, external_id, SyncRole.HOSTED.value),
                )
                removed += max(0, cursor.rowcount)
        return {"added": added, "updated": updated, "conflicts": conflicts, "removed": removed}

    def _drop_hosted_not_in(self, seen: set[tuple[str, str]]) -> int:
        """删掉名册里已经消失的占位卡（调用方已持有事务）。

        只删 ``source='remote_roster'`` 的卡：本机「移交」出去、对端还没登录的号
        也是 ``hosted``，但那是用户显式的动作，不能因为对端名册里暂时没有它就消失
        —— 那张卡正是「移交给了一台还没登录的机器」的唯一提示。
        """
        rows = self._conn.execute(
            "SELECT id, scope, external_id FROM accounts "
            "WHERE sync_role = ? AND source = 'remote_roster'",
            (SyncRole.HOSTED.value,),
        ).fetchall()
        dropped = 0
        for row in rows:
            if (row["scope"], row["external_id"]) in seen:
                continue
            self._conn.execute("DELETE FROM accounts WHERE id = ?", (row["id"],))
            dropped += 1
        return dropped

    @_serialized
    def handoff(self, account_id: str, *, origin: str) -> Account:
        """把账号移交给另一台机器：本机删掉凭据，只留一张只读占位卡。

        为什么是「删凭据」而不是「导出凭据」：上游 refreshToken 一次性轮转，
        复制一份出去等于给同一个号造出两条血统，谁先刷新谁把对方顶死。
        搬家只能靠「对端重新登录」，本机就地停用 —— 这也是唯一不会掉线的搬法。
        """
        row = self._conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
        if row is None:
            raise AccountNotFound(account_id)
        if row["sync_role"] == SyncRole.HOSTED.value:
            raise HostedAccountError(f"「{row['display_name']}」已经归另一台机器")
        now = now_iso()
        with transaction(self._conn):
            self._conn.execute("DELETE FROM credentials WHERE account_id = ?", (account_id,))
            self._conn.execute("DELETE FROM credential_probes WHERE account_id = ?", (account_id,))
            self._conn.execute(
                """
                UPDATE accounts
                   SET sync_role = ?,
                       sync_origin = ?,
                       sync_seen_at = ?,
                       source = 'handoff',
                       credential_state = ?,
                       credential_generation = credential_generation + 1,
                       updated_at = ?
                 WHERE id = ?
                """,
                (
                    SyncRole.HOSTED.value,
                    origin,
                    now,
                    CredentialState.UNKNOWN.value,
                    now,
                    account_id,
                ),
            )
        self._notify("structure", account_id)
        return self.get(account_id)

    @_serialized
    def roster_summary(self) -> dict[str, object]:
        """名册概况：托管卡数量、待登录数、冲突数、最近一次对端名册到达时间。

        ``pending`` = 已经从本机移交出去、但对端名册里**还没出现**的号。它和普通托管卡
        必须分开数：那是「你现在得去那台机器登录」的待办，不是一个已经生效的状态。
        ``conflicts`` = 本机有凭据、而对端名册也声明拥有它的号。这是唯一需要人工
        介入的状态：两端各有一份凭据，谁先刷新谁把对方顶掉。界面据此提示「移交给一边」。
        """
        row = self._conn.execute(
            """
            SELECT COALESCE(SUM(CASE WHEN sync_role = ? THEN 1 ELSE 0 END), 0) AS hosted,
                   COALESCE(SUM(CASE WHEN sync_role = ? AND source = 'handoff'
                                     THEN 1 ELSE 0 END), 0) AS pending,
                   COALESCE(SUM(CASE WHEN sync_role != ? AND sync_origin != ''
                                     THEN 1 ELSE 0 END), 0) AS conflicts,
                   MAX(sync_seen_at) AS seen
              FROM accounts
             WHERE deleted_at IS NULL
            """,
            (SyncRole.HOSTED.value, SyncRole.HOSTED.value, SyncRole.HOSTED.value),
        ).fetchone()
        return {
            "hosted": int(row["hosted"] or 0),
            "pending": int(row["pending"] or 0),
            "conflicts": int(row["conflicts"] or 0),
            "lastSeenAt": row["seen"],
        }

    # ---------- 读取 ----------

    @_serialized
    def get(self, account_id: str) -> Account:
        row = self._conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
        if row is None:
            raise AccountNotFound(account_id)
        return Account.from_row(row)

    @_serialized
    def get_by_external(self, scope: str, external_id: str) -> Account | None:
        row = self._conn.execute(
            "SELECT * FROM accounts WHERE scope = ? AND external_id = ?",
            (scope, external_id),
        ).fetchone()
        return Account.from_row(row) if row else None

    @_serialized
    def find_by_external_ids(
        self, scope: str, external_ids: tuple[str, ...] | list[str]
    ) -> list[Account]:
        """按一批账号标识找存活的条目（导入时认亲 / 合并重复用）。

        只取 ``deleted_at IS NULL``：回收站里的旧条目已经在「已删除」状态，
        再合并一次既没必要，也会让调用方误以为刚删掉了一条。
        """
        if not external_ids:
            return []
        require_implemented(scope)
        placeholders = ",".join("?" for _ in external_ids)
        rows = self._conn.execute(
            f"SELECT * FROM accounts WHERE scope = ? "
            f"AND external_id IN ({placeholders}) AND deleted_at IS NULL",
            (scope, *external_ids),
        ).fetchall()
        return [Account.from_row(row) for row in rows]

    @_serialized
    def list_accounts(
        self,
        scope: str,
        *,
        include_deleted: bool = False,
        only_deleted: bool = False,
        query: str | None = None,
        include_hosted: bool = False,
    ) -> list[Account]:
        """按作用域读取。

        ``include_hosted=False``（默认）只返回**本机可服务**的号：托管号没有凭据，
        任何选号 / 执行 / 统计路径拿到它都只会得到一条无解的错误。
        只有「把号池画出来」的那一处会显式传 ``True``（多一张只读卡）。
        """
        require_implemented(scope)
        return self._list(
            "scope = ?", [scope], include_deleted, only_deleted, query, include_hosted
        )

    @_serialized
    def list_all(
        self,
        scopes: list[str] | tuple[str, ...],
        *,
        include_deleted: bool = False,
        only_deleted: bool = False,
        query: str | None = None,
        include_hosted: bool = False,
    ) -> list[Account]:
        """跨作用域读取：合并号池用。

        与 list_accounts 的区别只在「按多个 scope 取」；排序与过滤规则完全一致，
        平台归属由返回行各自的 scope 字段表达，这里不做任何合并改写。
        """
        if not scopes:
            return []
        for scope in scopes:
            require_implemented(scope)
        placeholders = ",".join("?" for _ in scopes)
        return self._list(
            f"scope IN ({placeholders})",
            list(scopes),
            include_deleted,
            only_deleted,
            query,
            include_hosted,
        )

    def _list(
        self,
        where: str,
        params: list[object],
        include_deleted: bool,
        only_deleted: bool,
        query: str | None,
        include_hosted: bool,
    ) -> list[Account]:
        sql = f"SELECT * FROM accounts WHERE {where}"
        if only_deleted:
            sql += " AND deleted_at IS NOT NULL"
        elif not include_deleted:
            sql += " AND deleted_at IS NULL"
        if not include_hosted:
            sql += " AND sync_role != 'hosted'"
        if query:
            sql += " AND (display_name LIKE ? OR note LIKE ? OR group_name LIKE ?)"
            like = f"%{query}%"
            params = [*params, like, like, like]
        sql += " ORDER BY (last_used_at IS NULL), last_used_at DESC, created_at DESC"
        rows = self._conn.execute(sql, params).fetchall()
        return [Account.from_row(row) for row in rows]

    @_serialized
    def count_by_state(self, scope: str) -> dict[CredentialState, int]:
        """按凭据状态计数。只数本机可服务的号：托管占位卡没有凭据，算进来只是噪声。"""
        rows = self._conn.execute(
            """
            SELECT credential_state, COUNT(*) AS n
              FROM accounts
             WHERE scope = ? AND deleted_at IS NULL AND sync_role != ?
             GROUP BY credential_state
            """,
            (scope, SyncRole.HOSTED.value),
        ).fetchall()
        counts = {state: 0 for state in CredentialState}
        for row in rows:
            counts[CredentialState(row["credential_state"])] = row["n"]
        return counts

    @_serialized
    def current_credential(self, account_id: str) -> dict[str, object]:
        """解密并返回当前凭据。

        仅供切换引擎调用；调用方不得把结果写入日志或落盘明文。
        """
        return self.credential_record(account_id)[1]

    @_serialized
    def credential_record(self, account_id: str) -> tuple[str, dict[str, object]]:
        """当前凭据的（类型, 明文载荷）。

        类型要跟着导出走：`oauth_token` 与 `session` 的导入路径不同，
        只导出载荷会让恢复出来的账号切不过去。
        """
        row = self._conn.execute(
            "SELECT kind, sealed FROM credentials WHERE account_id = ? AND is_current = 1 "
            "ORDER BY created_at DESC LIMIT 1",
            (account_id,),
        ).fetchone()
        if row is None:
            raise AccountNotFound(f"{account_id}（无可用凭据）")
        plaintext = self._box.open(row["sealed"])
        data = json.loads(plaintext.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("凭据结构异常")
        return str(row["kind"]), data

    @_serialized
    def has_credential(self, account_id: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM credentials WHERE account_id = ? AND is_current = 1 LIMIT 1",
            (account_id,),
        ).fetchone()
        return row is not None
