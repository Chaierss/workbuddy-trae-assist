"""同步载荷的形状与约束：两种 ``kind``，收发两侧共用同一份校验。

载荷是**唯一**的数据契约 —— 推送方按这里构造，接收方按这里验收。
把它单独放一层的原因是：加字段只能改这一处，否则推送端加了、接收端没认，
表现是「远端明明推了，这边什么都没变」，几乎无法从日志里看出来。

这一版只有两种载荷，**都不含凭据**：

- ``structure``：号池名册 —— 「本机拥有哪些号」+「本机删掉了哪些号」。
  对端据此建只读占位卡，不据此获得任何令牌。
- ``heartbeat``：轻量心跳（只有账号标识与到期时间）。没有它也能跑，
  但「对端还活着 / 名册是什么时候的」需要它。

为什么没有 ``credential``：上游 refreshToken 一次性轮转，两端各刷一次就互相作废。
共享令牌这条路在真机上是整池掉线，不是理论风险。归属互斥才是解。
"""

from __future__ import annotations

from typing import Any

KIND_STRUCTURE = "structure"
KIND_HEARTBEAT = "heartbeat"
KINDS: tuple[str, ...] = (KIND_STRUCTURE, KIND_HEARTBEAT)

#: 一次载荷最多带多少个账号：挡住「配置写错把整个库推过去」这类事故。
MAX_ACCOUNTS = 500
#: 名册里单个字段的长度上限。
MAX_FIELD = 200


class RemoteProtocolError(ValueError):
    """载荷不符合契约。消息面向用户，可直接回给对方。"""


def _text(value: Any, *, limit: int = MAX_FIELD) -> str:
    text = str(value or "").strip()
    return text[:limit]


def _identity(entry: Any) -> dict[str, str]:
    if not isinstance(entry, dict):
        raise RemoteProtocolError("账号条目结构异常")
    scope = _text(entry.get("scope"), limit=64)
    external_id = _text(entry.get("externalId"), limit=256)
    if not scope or not external_id:
        raise RemoteProtocolError("账号条目缺少 scope 或 externalId")
    return {"scope": scope, "externalId": external_id}


# ----------------------------------------------------------------- 构造


def structure_payload(
    accounts: list[dict[str, str]], tombstones: list[dict[str, str]]
) -> dict[str, Any]:
    """名册载荷：本机拥有的号（展示字段）+ 本机已删除的号。"""
    return {"accounts": accounts[:MAX_ACCOUNTS], "tombstones": tombstones[:MAX_ACCOUNTS]}


def heartbeat_payload(entries: list[dict[str, Any]], *, at: str, host: str = "") -> dict[str, Any]:
    """轻量心跳。只有标识与到期时间 —— 心跳泄露不了任何令牌。"""
    return {"at": at, "host": host, "accounts": entries[:MAX_ACCOUNTS]}


# ----------------------------------------------------------------- 校验


def validate(kind: str, payload: Any) -> dict[str, Any]:
    """按 kind 校验并规整载荷；不合格直接抛 :class:`RemoteProtocolError`。"""
    if kind not in KINDS:
        raise RemoteProtocolError(f"未知的同步类型：{kind}")
    if not isinstance(payload, dict):
        raise RemoteProtocolError("同步载荷必须是对象")
    if kind == KIND_STRUCTURE:
        return _validate_structure(payload)
    return _validate_heartbeat(payload)


def _validate_structure(payload: dict[str, Any]) -> dict[str, Any]:
    accounts_raw = payload.get("accounts")
    tombstones_raw = payload.get("tombstones")
    if accounts_raw is None:
        accounts_raw = []
    if tombstones_raw is None:
        tombstones_raw = []
    if not isinstance(accounts_raw, list) or not isinstance(tombstones_raw, list):
        raise RemoteProtocolError("名册载荷格式异常（accounts / tombstones 必须是数组）")
    if len(accounts_raw) > MAX_ACCOUNTS or len(tombstones_raw) > MAX_ACCOUNTS:
        raise RemoteProtocolError("名册载荷条目过多，已拒绝接收")
    accounts = []
    for entry in accounts_raw:
        identity = _identity(entry)
        accounts.append(
            {
                **identity,
                "displayName": _text(entry.get("displayName")),
                "note": _text(entry.get("note")),
                "groupName": _text(entry.get("groupName")),
            }
        )
    tombstones = [_identity(entry) for entry in tombstones_raw]
    return {"accounts": accounts, "tombstones": tombstones}


def _validate_heartbeat(payload: dict[str, Any]) -> dict[str, Any]:
    entries_raw = payload.get("accounts") or []
    if not isinstance(entries_raw, list):
        raise RemoteProtocolError("心跳载荷格式异常（accounts 必须是数组）")
    entries = []
    for entry in entries_raw[:MAX_ACCOUNTS]:
        identity = _identity(entry)
        expires = entry.get("expiresAt") if isinstance(entry, dict) else None
        entries.append({**identity, "expiresAt": str(expires) if expires else None})
    return {
        "at": _text(payload.get("at"), limit=64),
        "host": _text(payload.get("host"), limit=64),
        "accounts": entries,
    }
