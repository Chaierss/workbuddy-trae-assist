"""号池操作审计：批量写前快照 + 一键回滚。

设计边界：

- 只记**本工具自己发起**的号池写操作（改分组 / 改备注 / 合并同号），不记上游行为；
- 快照只存「界面看得到的字段」（id / 显示名 / 分组 / 备注），不存凭据；
- 回滚是**尽力而为**：写回前先比对「当前值是不是还等于当时写完后那次的值」，
  用户后来手动改过就不覆盖，只报冲突 —— 静默覆盖比不回滚更糟；
- 合并的回滚不是精确逆运算：把回收站里的条目恢复回来，保留条上被吸收的备注 /
  分组不会退回（那一步已经是合并本身的一部分）。界面按「找回条目」描述。
"""

from __future__ import annotations

import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from chaierww.infra.fsutil import read_json_or_default, write_json_atomic

FILENAME = "pool-audit.json"
#: 只留最近这么多条：审计是「刚做过什么」的台账，不是永久账本。
KEEP = 300

ACTION_GROUP = "group"
ACTION_NOTE = "note"
ACTION_MERGE = "merge"
ACTION_RUN = "run"
ACTION_EXPORT = "export"

REVERSIBLE_ACTIONS = (ACTION_GROUP, ACTION_NOTE, ACTION_MERGE)


def _now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def snapshot(account: Any) -> dict[str, Any]:
    """一条账号快照；只留用户可见字段。"""
    return {
        "id": str(getattr(account, "id", "") or ""),
        "displayName": str(getattr(account, "display_name", "") or ""),
        "groupName": str(getattr(account, "group_name", "") or ""),
        "note": str(getattr(account, "note", "") or ""),
    }


class PoolAuditService:
    """append-only 台账，落 ``pool-audit.json``（与偏好 / 计划任务同目录）。"""

    def __init__(self, home: Path, *, lock: threading.RLock | None = None) -> None:
        self._file = home / FILENAME
        self._lock = lock or threading.RLock()

    def record(
        self,
        action: str,
        *,
        account_ids: list[str] | tuple[str, ...] = (),
        before: list[dict[str, Any]] | None = None,
        after: list[dict[str, Any]] | None = None,
        note: str = "",
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        entry = {
            "id": uuid4().hex[:12],
            "at": _now_iso(),
            "action": action,
            "accountIds": [str(item) for item in account_ids],
            "before": before or [],
            "after": after or [],
            "note": note,
            "reversible": action in REVERSIBLE_ACTIONS,
            "undoneAt": None,
            "extra": extra or {},
        }
        with self._lock:
            payload = self._read()
            items = [entry, *payload]
            self._write(items[:KEEP])
        return entry

    def entries(self, limit: int = 50) -> list[dict[str, Any]]:
        size = max(1, min(int(limit or 50), KEEP))
        with self._lock:
            return self._read()[:size]

    def get(self, audit_id: str) -> dict[str, Any] | None:
        with self._lock:
            return next((item for item in self._read() if item.get("id") == audit_id), None)

    def mark_undone(self, audit_id: str) -> None:
        with self._lock:
            items = self._read()
            changed = False
            for item in items:
                if item.get("id") == audit_id:
                    item["undoneAt"] = _now_iso()
                    changed = True
                    break
            if changed:
                self._write(items)

    # ---------- 存储 ----------

    def _read(self) -> list[dict[str, Any]]:
        raw = read_json_or_default(self._file, [], logger=None)
        if not isinstance(raw, list):
            return []
        return [item for item in raw if isinstance(item, dict)]

    def _write(self, items: list[dict[str, Any]]) -> None:
        write_json_atomic(self._file, items)


def undo_entry(repository: Any, entry: dict[str, Any]) -> dict[str, Any]:
    """按审计条目回滚；返回 ``restored / skipped / conflicts``。"""
    action = str(entry.get("action") or "")
    restored = 0
    skipped = 0
    conflicts: list[str] = []

    if action in (ACTION_GROUP, ACTION_NOTE):
        after = {str(item.get("id")): item for item in entry.get("after") or []}
        for before in entry.get("before") or []:
            account_id = str(before.get("id") or "")
            if not account_id:
                continue
            try:
                current = repository.get(account_id)
            except Exception:  # noqa: BLE001 - 已永久删除的号无法回滚
                skipped += 1
                continue
            written = after.get(account_id, {})
            if action == ACTION_GROUP:
                if current.group_name != written.get("groupName", current.group_name):
                    conflicts.append(account_id)
                    continue
                repository.update_group(account_id, str(before.get("groupName") or ""))
            else:
                if current.note != written.get("note", current.note):
                    conflicts.append(account_id)
                    continue
                repository.update_note(account_id, str(before.get("note") or ""))
            restored += 1

    elif action == ACTION_MERGE:
        for account_id in entry.get("extra", {}).get("trashed") or []:
            try:
                repository.restore(str(account_id))
                restored += 1
            except Exception:  # noqa: BLE001 - 已被永久清理的条目找不回
                skipped += 1

    return {"restored": restored, "skipped": skipped, "conflicts": conflicts}
