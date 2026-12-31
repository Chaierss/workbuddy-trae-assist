from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from enum import StrEnum


class CredentialState(StrEnum):
    USABLE = "usable"
    UNVERIFIED = "unverified"
    RELOGIN_REQUIRED = "relogin_required"
    UNKNOWN = "unknown"


class SyncRole(StrEnum):
    """账号归属（2.19.0）：一个号只有一台机器持有凭据。

    ``local``：这个号归本机，凭据在本机、由本机续期。
    ``hosted``：这个号归另一台机器，本机只有一张**占位卡**（没有任何凭据），
    用来在号池里显示「这个号在对方机器上」，不可转发 / 签到 / 续期 / 删除。

    为什么不共享令牌：上游 refreshToken 是一次性轮转的，两端各刷一次就互相作废
    （``invalid_grant``），整池号会在半天内集体掉线。所以边界不划在「谁刷新」，
    而是划在「谁的号」—— 归属互斥，就没有顶号这回事。
    """

    LOCAL = "local"
    HOSTED = "hosted"


@dataclass(frozen=True, slots=True)
class Account:
    id: str
    scope: str
    external_id: str
    display_name: str
    note: str
    group_name: str
    avatar_path: str | None
    source: str
    credential_state: CredentialState
    last_used_at: str | None
    created_at: str
    updated_at: str
    deleted_at: str | None
    sync_role: str = SyncRole.LOCAL.value
    sync_origin: str = ""
    sync_seen_at: str | None = None

    @property
    def is_deleted(self) -> bool:
        return self.deleted_at is not None

    @property
    def is_hosted(self) -> bool:
        """这个号归另一台机器（本机只读）。"""
        return self.sync_role == SyncRole.HOSTED.value

    @property
    def serves_locally(self) -> bool:
        """本机能不能真正用这个号。

        唯一的判据：归属在本机。网关选号、活动执行、签到、用量统计全部只看这一条 ——
        托管号没有凭据，任何「顺手也给它跑一次」都会变成一条无解的错误。
        """
        return self.sync_role != SyncRole.HOSTED.value

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Account:
        keys = row.keys()
        return cls(
            id=row["id"],
            scope=row["scope"],
            external_id=row["external_id"],
            display_name=row["display_name"],
            note=row["note"],
            group_name=row["group_name"],
            avatar_path=row["avatar_path"],
            source=row["source"],
            credential_state=CredentialState(row["credential_state"]),
            last_used_at=row["last_used_at"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            deleted_at=row["deleted_at"],
            # 老库/裁剪过的行可能没有这几列（测试里手工建表），缺列按本机权威处理。
            sync_role=row["sync_role"] if "sync_role" in keys else SyncRole.LOCAL.value,
            sync_origin=row["sync_origin"] if "sync_origin" in keys else "",
            sync_seen_at=row["sync_seen_at"] if "sync_seen_at" in keys else None,
        )


@dataclass(frozen=True, slots=True)
class UpsertResult:
    created: bool
    restored: bool
    account: Account
