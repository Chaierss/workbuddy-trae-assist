"""批量策略（playbook）：把「筛选条件 + 动作」存成一条，可一键执行、也能挂计划任务。

为什么筛选放在服务端：同一个策略既能手动跑，也能被计划任务跑。如果筛选写在前端，
定时执行就没有可用的判定；写两套又会出现「手动跑 12 个、定时跑 9 个」的口径分裂。
因此这里只实现**一份**筛选，界面通过 ``preview`` 拿匹配结果，不自己再算一遍。

边界：

- 只允许白名单动作：登录复检 / 凭据续期 / 号池体检 / 批量改分组 / 只导出行；
  切号、删除一律不进策略 —— 批量自动切号的风险远大于收益；
- 余额条件只匹配「查得到余额」的号：查不到不等于 0（宁可漏掉，不可误伤）；
- 执行结果写审计（``pool_audit``），批量改分组本身可一键回滚。
"""

from __future__ import annotations

import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from chaierww.domain.credential_lifecycle import MODE_DUE
from chaierww.domain.pool_audit import ACTION_GROUP, ACTION_RUN, PoolAuditService, snapshot
from chaierww.infra.fsutil import read_json_or_default, write_json_atomic

FILENAME = "pool-playbooks.json"
KEEP = 50

ACTION_PROBE = "probe"
ACTION_RENEW = "renew"
ACTION_CHECKUP = "checkup"
ACTION_EXPORT = "export"
ACTIONS: tuple[str, ...] = (
    ACTION_PROBE,
    ACTION_RENEW,
    ACTION_CHECKUP,
    ACTION_GROUP,
    ACTION_EXPORT,
)

PLATFORMS = ("all", "workbuddy", "trae")
LOGIN_STATES = ("", "valid", "expiring", "invalid", "blocked")
BANDS = ("", "primary", "backup", "watch", "cooling")
GROUP_NONE = "__none__"
#: 计划任务里一个策略的标识前缀：`activity_keys` 是字符串列表，借用它承载策略 id。
TOKEN_PREFIX = "pb:"

MAX_NAME = 40
MAX_KEYWORD = 60


def _now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def clean_filter(raw: Any) -> dict[str, Any]:
    """清洗筛选条件：非法值退回「不限」，不抛错（否则一条坏存档会让整页打不开）。"""
    data = raw if isinstance(raw, dict) else {}

    def text(key: str, limit: int) -> str:
        value = data.get(key)
        return str(value).strip()[:limit] if isinstance(value, str) else ""

    def number(key: str) -> float | None:
        value = data.get(key)
        if value is None or isinstance(value, bool):
            return None
        try:
            return max(0.0, float(value))
        except (TypeError, ValueError):
            return None

    platform = text("platform", 16)
    login = text("loginState", 16)
    band = text("band", 16)
    group = text("groupName", 24)
    return {
        "platform": platform if platform in PLATFORMS else "all",
        "groupName": group,
        "loginState": login if login in LOGIN_STATES else "",
        "band": band if band in BANDS else "",
        "keyword": text("keyword", MAX_KEYWORD),
        "minCredits": number("minCredits"),
        "maxCredits": number("maxCredits"),
    }


def matches(row: dict[str, Any], spec: dict[str, Any]) -> bool:
    """单号是否命中策略；余额条件只对「查得到余额」的号生效。"""
    platform = spec.get("platform") or "all"
    if platform != "all" and str(row.get("platform") or "") != platform:
        return False
    group = str(spec.get("groupName") or "")
    if group == GROUP_NONE:
        if row.get("groupName"):
            return False
    elif group and str(row.get("groupName") or "") != group:
        return False
    login = str(spec.get("loginState") or "")
    if login and str(row.get("loginState") or "") != login:
        return False
    band = str(spec.get("band") or "")
    if band and str(row.get("band") or "") != band:
        return False
    keyword = str(spec.get("keyword") or "").strip().lower()
    if keyword:
        haystack = " ".join(
            str(row.get(key) or "") for key in ("displayName", "note", "externalId", "groupName")
        ).lower()
        if keyword not in haystack:
            return False
    credits = row.get("credits")
    minimum = spec.get("minCredits")
    maximum = spec.get("maxCredits")
    if minimum is not None and (credits is None or float(credits) < float(minimum)):
        return False
    return not (maximum is not None and (credits is None or float(credits) > float(maximum)))


class PoolPlaybookService:
    """策略的存取 + 执行；执行动作全部复用既有服务，不另写一套修复逻辑。"""

    def __init__(
        self,
        home: Path,
        *,
        insight: Any,
        repository: Any,
        login_probes: Any,
        lifecycle: Any,
        checkup: Any,
        audit: PoolAuditService | None = None,
        scopes: tuple[str, ...] = ("workbuddy-cn", "trae-cn"),
    ) -> None:
        self._file = home / FILENAME
        self._insight = insight
        self._repo = repository
        self._login_probes = login_probes
        self._lifecycle = lifecycle
        self._checkup = checkup
        self._audit = audit
        self._scopes = scopes
        self._lock = threading.RLock()

    # ---------- 存取 ----------

    def list(self) -> list[dict[str, Any]]:
        with self._lock:
            return self._read()

    def get(self, playbook_id: str) -> dict[str, Any] | None:
        return next(
            (item for item in self.list() if item.get("id") == playbook_id),
            None,
        )

    def save(
        self,
        *,
        name: str,
        filter: Any,
        action: str,
        group: str = "",
        playbook_id: str = "",
    ) -> dict[str, Any]:
        cleaned_action = action if action in ACTIONS else ACTION_PROBE
        cleaned_name = (name or "").strip()[:MAX_NAME] or "未命名策略"
        entry = {
            "id": playbook_id or uuid4().hex[:10],
            "name": cleaned_name,
            "filter": clean_filter(filter),
            "action": cleaned_action,
            "group": (group or "").strip()[:24] if cleaned_action == ACTION_GROUP else "",
            "createdAt": _now_iso(),
            "lastRunAt": None,
            "lastResult": "",
        }
        with self._lock:
            items = self._read()
            existing = next((item for item in items if item.get("id") == entry["id"]), None)
            if existing is not None:
                entry["createdAt"] = existing.get("createdAt") or entry["createdAt"]
                entry["lastRunAt"] = existing.get("lastRunAt")
                entry["lastResult"] = existing.get("lastResult") or ""
            kept = [item for item in items if item.get("id") != entry["id"]]
            self._write([entry, *kept][:KEEP])
        return entry

    def delete(self, playbook_id: str) -> bool:
        with self._lock:
            items = self._read()
            kept = [item for item in items if item.get("id") != playbook_id]
            if len(kept) == len(items):
                return False
            self._write(kept)
        return True

    # ---------- 匹配与执行 ----------

    def matched(self, playbook: dict[str, Any]) -> list[dict[str, Any]]:
        rows = self._insight.insight()["accounts"]
        spec = clean_filter(playbook.get("filter"))
        return [row for row in rows if matches(row, spec)]

    def preview(self, playbook_id: str) -> dict[str, Any]:
        playbook = self.get(playbook_id)
        if playbook is None:
            raise LookupError("策略不存在")
        rows = self.matched(playbook)
        return {
            "id": playbook_id,
            "matched": len(rows),
            "accountIds": [row["accountId"] for row in rows],
            "sample": [
                {
                    "accountId": row["accountId"],
                    "displayName": row["displayName"],
                    "band": row.get("band"),
                    "score": row.get("score"),
                }
                for row in rows[:20]
            ],
        }

    def run(self, playbook_id: str) -> dict[str, Any]:
        playbook = self.get(playbook_id)
        if playbook is None:
            raise LookupError("策略不存在")
        rows = self.matched(playbook)
        ids = [str(row["accountId"]) for row in rows]
        action = str(playbook.get("action") or ACTION_PROBE)
        result: dict[str, Any] = {"matched": len(ids), "action": action}

        if not ids:
            result["detail"] = "没有匹配的账号，本轮跳过"
        elif action == ACTION_PROBE:
            report = self._login_probes.probe(ids)
            result["detail"] = (
                f"登录复检 {len(ids)} 个：有效 {report.get('valid', 0)}，"
                f"失效 {report.get('invalid', 0)}，受限 {report.get('blocked', 0)}"
            )
        elif action == ACTION_RENEW:
            targets = self._accounts(ids)
            reports = self._lifecycle.sweep(targets, mode=MODE_DUE)
            summary = self._lifecycle.summary(reports)
            result["detail"] = (
                f"凭据续期 {len(targets)} 个：续上 {summary.get('refreshed', 0)}，"
                f"需重登 {summary.get('reloginRequired', 0)}"
            )
        elif action == ACTION_CHECKUP:
            report = self._checkup.run(self._accounts(ids), fix=False)
            result["detail"] = f"体检 {len(ids)} 个，发现 {len(report.get('issues') or [])} 条问题"
        elif action == ACTION_GROUP:
            result["detail"] = self._apply_group(ids, str(playbook.get("group") or ""))
        elif action == ACTION_EXPORT:
            result["accountIds"] = ids
            result["detail"] = f"导出范围 {len(ids)} 个账号"
        else:  # pragma: no cover - clean 时已挡掉未知动作
            result["detail"] = "未知动作，本轮跳过"

        self._note_run(playbook, result)
        return result

    def run_token(self, token: str) -> dict[str, Any] | None:
        """计划任务按 ``pb:<id>`` 触发；策略已被删掉时返回 ``None``。"""
        if not token.startswith(TOKEN_PREFIX):
            return None
        playbook_id = token[len(TOKEN_PREFIX) :]
        if self.get(playbook_id) is None:
            return None
        return self.run(playbook_id)

    # ---------- 内部 ----------

    def _accounts(self, ids: list[str]) -> list[Any]:
        wanted = set(ids)
        return [item for item in self._repo.list_all(self._scopes) if item.id in wanted]

    def _apply_group(self, ids: list[str], group: str) -> str:
        accounts = self._accounts(ids)
        before = [snapshot(item) for item in accounts]
        after: list[dict[str, Any]] = []
        for account in accounts:
            updated = self._repo.update_group(account.id, group)
            after.append(snapshot(updated))
        if self._audit is not None:
            self._audit.record(
                ACTION_GROUP,
                account_ids=ids,
                before=before,
                after=after,
                note=f"策略批量改分组 → {group or '未分组'}",
            )
        return f"改分组 {len(accounts)} 个 → {group or '未分组'}"

    def _note_run(self, playbook: dict[str, Any], result: dict[str, Any]) -> None:
        playbook["lastRunAt"] = _now_iso()
        playbook["lastResult"] = str(result.get("detail") or "")
        with self._lock:
            items = [item for item in self._read() if item.get("id") != playbook.get("id")]
            self._write([playbook, *items][:KEEP])
        if self._audit is not None:
            name = playbook.get("name")
            self._audit.record(
                ACTION_RUN,
                account_ids=[item for item in result.get("accountIds") or []],
                note=f"策略「{name}」执行 {playbook.get('action')}：{result.get('detail')}",
                extra={"playbookId": playbook.get("id"), "matched": result.get("matched")},
            )

    def _read(self) -> list[dict[str, Any]]:
        raw = read_json_or_default(self._file, [], logger=None)
        if not isinstance(raw, list):
            return []
        return [item for item in raw if isinstance(item, dict)]

    def _write(self, items: list[dict[str, Any]]) -> None:
        write_json_atomic(self._file, items)
