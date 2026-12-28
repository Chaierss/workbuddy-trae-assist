"""账号时间线：把四类历史记录合成一条倒序时间轴。

来源都是既有表（凭据巡检流水 / 切号任务 / 活动执行流水 / 健康事件），这里只做
归一、合并与裁剪，**不新增落库表**。四条来源各自限过条数后再合并，避免一次
请求放大成四次全表扫描。
"""

from __future__ import annotations

import re
from typing import Any

KIND_PROBE = "probe"
KIND_SWITCH = "switch"
KIND_ACTIVITY = "activity"
KIND_HEALTH = "health"

KINDS: tuple[str, ...] = (KIND_PROBE, KIND_SWITCH, KIND_ACTIVITY, KIND_HEALTH)

TONE_OK = "ok"
TONE_WARN = "warn"
TONE_BAD = "bad"
TONE_INFO = "info"

#: 条目上唯一的「下一步」按钮；前端按 key 找对应动作，不在后端执行任何写操作。
ACTION_RENEW = "renew"
ACTION_RERUN = "rerun"
ACTION_OPEN_HEALTH = "openHealth"

DEFAULT_LIMIT = 40
MAX_LIMIT = 200
#: 单条明细的展示上限：时间线是扫一眼的列表，长篇原文会把时间与标题挤掉。
MAX_DETAIL = 160

_PROBE_LABELS = {
    "refreshed": "已续期",
    "ok": "验活通过",
    "relogin_required": "需重新登录",
    "unsupported": "不支持自动续期",
    "transient": "暂时失败",
}
_PROBE_TONES = {
    "refreshed": TONE_OK,
    "ok": TONE_OK,
    "relogin_required": TONE_BAD,
    "transient": TONE_WARN,
}
_PROBE_ACTIONS = {
    "relogin_required": ACTION_RENEW,
    "transient": ACTION_RENEW,
}

_ACTIVITY_LABELS = {
    "ok": "成功",
    "failed": "失败",
    "skipped": "跳过",
    "running": "进行中",
}

_SWITCH_LABELS = {
    "succeeded": "切换成功",
    "running": "切换中",
    "unsupported": "当前不可切换",
    "failed_backup": "备份失败已中止",
    "failed": "切换失败",
    "rollback_failed": "失败且回滚未成功",
}
_SWITCH_TONES = {
    "succeeded": TONE_OK,
    "running": TONE_INFO,
}

#: 巡检失败原文、上游报错里偶尔带上 query 形式的 token，统一打成 ***。
_SECRET_RE = re.compile(
    r"(?i)\b((?:access|refresh)?_?token|authorization|cookie|secret|password)\b"
    r"\s*[=:]\s*[^\s,&;\"']+"
)


def scrub(text: object, limit: int = MAX_DETAIL) -> str:
    """把明细压成一行并抹掉像凭据的片段。"""
    raw = " ".join(str(text or "").split())
    if not raw:
        return ""
    raw = _SECRET_RE.sub(lambda match: f"{match.group(1)}=***", raw)
    if len(raw) > limit:
        raw = raw[: limit - 1].rstrip() + "…"
    return raw


def _entry(
    *,
    entry_id: str,
    kind: str,
    at: str,
    title: str,
    detail: str = "",
    tone: str = TONE_INFO,
    action: str = "",
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "id": entry_id,
        "kind": kind,
        "at": at,
        "title": title,
        "detail": detail,
        "tone": tone,
        "action": action,
        "payload": payload or {},
    }


def _probe_entry(index: int, row: dict[str, Any]) -> dict[str, Any]:
    status = str(row.get("status") or "")
    at = str(row.get("at") or "")
    label = _PROBE_LABELS.get(status, status or "巡检")
    detail = scrub(row.get("detail"))
    if not detail and row.get("code"):
        detail = f"错误码 {scrub(row.get('code'), 32)}"
    return _entry(
        entry_id=f"probe:{index}:{at}",
        kind=KIND_PROBE,
        at=at,
        title=f"凭据巡检 · {label}",
        detail=detail,
        tone=_PROBE_TONES.get(status, TONE_INFO),
        action=_PROBE_ACTIONS.get(status, ""),
        payload={"status": status, "code": str(row.get("code") or "")},
    )


def _switch_entry(row: dict[str, Any], account_id: str | None) -> dict[str, Any]:
    state = str(row.get("state") or "")
    at = str(row.get("started_at") or row.get("startedAt") or "")
    target = str(row.get("target_account_id") or row.get("targetAccountId") or "")
    source = str(row.get("source_account_id") or row.get("sourceAccountId") or "")
    # 认方向：本号是目标就是「切入」，是来源就是「切出」，两边都不是（理论上不会）留空。
    if account_id and target == account_id:
        direction = "in"
        title = f"切号 · 切入该号（{_SWITCH_LABELS.get(state, state or '未知')}）"
    elif account_id and source == account_id:
        direction = "out"
        title = f"切号 · 从该号切出（{_SWITCH_LABELS.get(state, state or '未知')}）"
    else:
        direction = ""
        title = f"切号 · {_SWITCH_LABELS.get(state, state or '未知')}"
    detail = scrub(row.get("error"))
    failed_step = str(row.get("failed_step") or row.get("failedStep") or "")
    if not detail and failed_step and state != "succeeded":
        detail = f"卡在「{failed_step}」这一步"
    return _entry(
        entry_id=f"switch:{row.get('id') or at}",
        kind=KIND_SWITCH,
        at=at,
        title=title,
        detail=detail,
        tone=_SWITCH_TONES.get(state, TONE_BAD if state else TONE_INFO),
        payload={"state": state, "direction": direction},
    )


def _activity_entry(row: dict[str, Any]) -> dict[str, Any]:
    status = str(row.get("status") or "")
    at = str(row.get("at") or "")
    key = str(row.get("key") or "")
    label = _ACTIVITY_LABELS.get(status, status or "已记录")
    detail = scrub(row.get("message"))
    reward = row.get("reward")
    if reward is not None and not detail:
        detail = f"收益 {reward}"
    return _entry(
        entry_id=f"activity:{row.get('id') or (key + at)}",
        kind=KIND_ACTIVITY,
        at=at,
        title=f"活动执行 · {label}",
        detail=detail,
        tone=TONE_OK if status == "ok" else TONE_BAD if status == "failed" else TONE_INFO,
        # 失败项给「补跑这一项」；跳过与成功都不需要再动。
        action=ACTION_RERUN if status == "failed" else "",
        payload={
            "key": key,
            "status": status,
            "reward": reward,
            "attempt": row.get("attempt"),
        },
    )


def _health_entry(row: dict[str, Any]) -> dict[str, Any]:
    state = str(row.get("state") or "")
    severity = str(row.get("severity") or "")
    at = str(row.get("lastSeenAt") or row.get("last_seen_at") or row.get("firstSeenAt") or "")
    resolved = state == "resolved"
    tone = TONE_OK if resolved else (
        TONE_BAD if severity == "high" else TONE_WARN if severity == "warn" else TONE_INFO
    )
    return _entry(
        entry_id=f"health:{row.get('id') or at}",
        kind=KIND_HEALTH,
        at=at,
        title=str(row.get("title") or "健康事件"),
        detail=scrub(row.get("detail")),
        tone=tone,
        # 已解决的事件不用再处置；其余都回健康中心统一处理，时间线不复制处置入口。
        action="" if resolved else ACTION_OPEN_HEALTH,
        payload={
            "eventId": str(row.get("id") or ""),
            "severity": severity,
            "state": state,
        },
    )


def build_timeline(
    *,
    probes: list[dict[str, Any]],
    switches: list[dict[str, Any]],
    activities: list[dict[str, Any]],
    health: list[dict[str, Any]],
    account_id: str | None = None,
    limit: int = DEFAULT_LIMIT,
    before: str | None = None,
) -> dict[str, Any]:
    """合并四类记录并分页。

    入参都是已经取好的行（各自限过条数），这里只做纯计算：排序稳定性、游标
    过滤与条数裁剪都可以脱离数据库单测。
    """
    size = max(1, min(int(limit or DEFAULT_LIMIT), MAX_LIMIT))
    entries: list[dict[str, Any]] = []
    entries.extend(_probe_entry(index, row) for index, row in enumerate(probes))
    entries.extend(_switch_entry(row, account_id) for row in switches)
    entries.extend(_activity_entry(row) for row in activities)
    entries.extend(_health_entry(row) for row in health)

    entries = [item for item in entries if item["at"]]
    if before:
        entries = [item for item in entries if item["at"] < before]
    # 同一秒内的多条按类别固定次序，翻页时不会因为排序抖动出现重复或漏项。
    entries.sort(key=lambda item: (item["at"], item["kind"], item["id"]), reverse=True)

    page = entries[:size]
    counts = dict.fromkeys(KINDS, 0)
    for item in page:
        counts[str(item["kind"])] += 1
    return {
        "items": page,
        "counts": counts,
        "limit": size,
        "nextBefore": page[-1]["at"] if len(entries) > size else None,
    }
