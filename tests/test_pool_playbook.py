from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from chaierww.domain.pool_audit import (
    ACTION_GROUP,
    PoolAuditService,
    snapshot,
    undo_entry,
)
from chaierww.domain.pool_playbook import (
    ACTION_GROUP as PLAYBOOK_GROUP,
)
from chaierww.domain.pool_playbook import (
    GROUP_NONE,
    PoolPlaybookService,
    clean_filter,
    matches,
)


class _Account:
    def __init__(self, account_id: str, group: str = "") -> None:
        self.id = account_id
        self.display_name = f"号{account_id}"
        self.note = ""
        self.group_name = group
        self.scope = "workbuddy-cn"


class _Repo:
    def __init__(self, accounts: list[_Account]) -> None:
        self._items = {item.id: item for item in accounts}

    def list_all(self, scopes):
        return list(self._items.values())

    def get(self, account_id: str):
        return self._items[account_id]

    def update_group(self, account_id: str, group: str):
        self._items[account_id].group_name = group
        return self._items[account_id]

    def update_note(self, account_id: str, note: str):
        self._items[account_id].note = note
        return self._items[account_id]


def test_audit_undo_restores_group_when_unchanged(tmp_path: Path):
    repo = _Repo([_Account("a"), _Account("b")])
    audit = PoolAuditService(tmp_path)
    before = [snapshot(repo.get("a")), snapshot(repo.get("b"))]
    for item in ("a", "b"):
        repo.update_group(item, "新分组")
    entry = audit.record(
        ACTION_GROUP,
        account_ids=["a", "b"],
        before=before,
        after=[snapshot(repo.get("a")), snapshot(repo.get("b"))],
    )
    result = undo_entry(repo, entry)
    assert result["restored"] == 2
    assert repo.get("a").group_name == ""
    assert len(audit.entries()) == 1


def test_audit_undo_skips_user_changes(tmp_path: Path):
    repo = _Repo([_Account("a")])
    audit = PoolAuditService(tmp_path)
    before = [snapshot(repo.get("a"))]
    repo.update_group("a", "批量")
    entry = audit.record(
        ACTION_GROUP,
        account_ids=["a"],
        before=before,
        after=[snapshot(repo.get("a"))],
    )
    # 用户随后又手动改成分组「手改」：回滚不能覆盖它。
    repo.update_group("a", "手改")
    result = undo_entry(repo, entry)
    assert result["restored"] == 0
    assert result["conflicts"] == ["a"]
    assert repo.get("a").group_name == "手改"


def test_clean_filter_rejects_unknown_values():
    spec = clean_filter(
        {"platform": "nope", "loginState": "weird", "band": "?", "minCredits": "12"}
    )
    assert spec["platform"] == "all"
    assert spec["loginState"] == ""
    assert spec["band"] == ""
    assert spec["minCredits"] == 12.0


def test_matches_respects_group_and_credits():
    row = {
        "accountId": "a",
        "platform": "trae",
        "groupName": "",
        "loginState": "valid",
        "band": "backup",
        "credits": 80.0,
        "displayName": "甲",
    }
    assert matches(row, clean_filter({}))
    assert matches(row, clean_filter({"groupName": GROUP_NONE}))
    assert not matches(row, clean_filter({"groupName": "无此组"}))
    assert matches(row, clean_filter({"minCredits": 50, "maxCredits": 100}))
    assert not matches(row, clean_filter({"minCredits": 500}))
    assert matches(row, clean_filter({"band": "backup", "loginState": "valid"}))
    # 余额查不到的号不匹配余额条件：宁可漏掉，不可误伤。
    assert not matches({**row, "credits": None}, clean_filter({"maxCredits": 10}))


class _Insight:
    def __init__(self, rows) -> None:
        self.rows = rows

    def insight(self, *args, **kwargs):
        return {"accounts": self.rows}


class _Probes:
    def probe(self, ids):
        return {"total": len(ids), "valid": len(ids), "invalid": 0, "blocked": 0}


class _Noop:
    def sweep(self, accounts, mode=None):
        return []

    def summary(self, reports):
        return {}

    def run(self, accounts, fix=False):
        return {"issues": []}


def test_playbook_group_action_matches_and_audits(tmp_path: Path):
    repo = _Repo([_Account("a", "旧组"), _Account("b"), _Account("c")])
    rows = [
        {"accountId": "a", "displayName": "甲", "platform": "trae", "groupName": "旧组",
         "loginState": "valid", "band": "primary", "credits": 100.0, "note": ""},
        {"accountId": "b", "displayName": "乙", "platform": "workbuddy", "groupName": "",
         "loginState": "valid", "band": "primary", "credits": 100.0, "note": ""},
    ]
    audit = PoolAuditService(tmp_path)
    service = PoolPlaybookService(
        tmp_path,
        insight=_Insight(rows),
        repository=repo,
        login_probes=_Probes(),
        lifecycle=_Noop(),
        checkup=_Noop(),
        audit=audit,
        scopes=("workbuddy-cn", "trae-cn"),
    )
    saved = service.save(
        name="Trae 主力号",
        filter={"platform": "trae", "band": "primary"},
        action=PLAYBOOK_GROUP,
        group="主力",
    )
    preview = service.preview(saved["id"])
    assert preview["matched"] == 1
    assert preview["accountIds"] == ["a"]

    outcome = service.run(saved["id"])
    assert outcome["matched"] == 1
    assert repo.get("a").group_name == "主力"
    assert repo.get("b").group_name == ""

    entries = audit.entries()
    assert [item["action"] for item in entries] == ["run", "group"]
    undo_entry(repo, entries[1])
    assert repo.get("a").group_name == "旧组"


def test_playbook_save_updates_in_place(tmp_path: Path):
    service = PoolPlaybookService(
        tmp_path,
        insight=_Insight([]),
        repository=_Repo([]),
        login_probes=_Probes(),
        lifecycle=_Noop(),
        checkup=_Noop(),
    )
    first = service.save(name="A", filter={}, action="probe")
    second = service.save(
        name="A2",
        filter={"platform": "trae"},
        action="renew",
        playbook_id=first["id"],
    )
    items = service.list()
    assert len(items) == 1
    assert items[0]["name"] == "A2"
    assert second["id"] == first["id"]
    assert service.delete(first["id"]) is True
    assert service.list() == []


def test_playbook_unknown_id_raises(tmp_path: Path):
    service = PoolPlaybookService(
        tmp_path,
        insight=_Insight([]),
        repository=_Repo([]),
        login_probes=_Probes(),
        lifecycle=_Noop(),
        checkup=_Noop(),
    )
    try:
        service.run("missing")
    except LookupError:
        pass
    else:  # pragma: no cover
        raise AssertionError("应当抛 LookupError")
    assert service.run_token("pb:missing") is None
    assert service.run_token("not-a-token") is None
    assert SimpleNamespace() is not None
