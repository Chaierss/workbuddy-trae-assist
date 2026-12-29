"""号池同号探测：把「同一个账号的多个条目」按凭据别名归组。

边界：

- 只读：不改任何数据，合并由 ``AccountService.merge_accounts`` 执行；
- 只在同一个作用域内比：不同平台的 uid 空间互不相干，跨平台不合并；
- 解不出别名时退化为「只有自己一个标识」，不会误报成同号。
"""

from __future__ import annotations

import contextlib
from typing import Any

from chaierww.domain.accounts.models import Account


def pick_keeper(accounts: list[Account]) -> Account:
    """组内保留哪一条：最近用过的优先，其次最近更新的，最后按 id 兜底。

    规则写死在这里，探测结果与真正执行合并用的是同一套，界面上显示的「保留」
    不会和点下去的结果不一致。
    """
    return max(accounts, key=lambda item: (item.last_used_at or "", item.updated_at, item.id))


class AccountDuplicates:
    """按凭据别名找同号，产出可合并的分组（只读）。"""

    def __init__(self, repository: Any, adapters: dict[str, Any]) -> None:
        self._repo = repository
        self._adapters = adapters

    def groups(self, accounts: list[Account]) -> list[dict[str, Any]]:
        by_scope: dict[str, list[Account]] = {}
        for account in accounts:
            by_scope.setdefault(account.scope, []).append(account)

        found: list[dict[str, Any]] = []
        for scope, rows in by_scope.items():
            if len(rows) < 2:
                continue
            found.extend(self._cluster(scope, rows, self._aliases(scope, rows)))
        return found

    def _aliases(self, scope: str, rows: list[Account]) -> dict[str, tuple[str, ...]]:
        """每条账号这次涉及的标识：external_id + 凭据里能解出的别名。"""
        credentials = self._repo.current_credentials([row.id for row in rows])
        resolve = getattr(self._adapters.get(scope), "aliases_from_credential", None)
        found: dict[str, tuple[str, ...]] = {}
        for row in rows:
            aliases = {row.external_id}
            record = credentials.get(row.id)
            if resolve is not None and record is not None:
                with contextlib.suppress(Exception):
                    aliases.update(resolve(record[1]))
            found[row.id] = tuple(sorted(aliases))
        return found

    def _cluster(
        self,
        scope: str,
        rows: list[Account],
        aliases: dict[str, tuple[str, ...]],
    ) -> list[dict[str, Any]]:
        """按别名交集并组：同一组 = 同一个账号在号池里的多条记录。"""
        parent = {row.id: row.id for row in rows}

        def find(item: str) -> str:
            while parent[item] != item:
                parent[item] = parent[parent[item]]
                item = parent[item]
            return item

        def union(left: str, right: str) -> None:
            root_left, root_right = find(left), find(right)
            if root_left != root_right:
                parent[root_right] = root_left

        owner: dict[str, str] = {}
        for row in rows:
            for alias in aliases[row.id]:
                seen = owner.get(alias)
                if seen is None:
                    owner[alias] = row.id
                else:
                    union(seen, row.id)

        buckets: dict[str, list[Account]] = {}
        for row in rows:
            buckets.setdefault(find(row.id), []).append(row)

        groups: list[dict[str, Any]] = []
        for members in buckets.values():
            if len(members) < 2:
                continue
            keeper = pick_keeper(members)
            groups.append(
                {
                    "scope": scope,
                    "keepId": keeper.id,
                    "accounts": [
                        {
                            "accountId": item.id,
                            "displayName": item.display_name,
                            "externalId": item.external_id,
                            "note": item.note,
                            "groupName": item.group_name,
                            "lastUsedAt": item.last_used_at,
                            "createdAt": item.created_at,
                        }
                        for item in sorted(members, key=lambda row: row.created_at)
                    ],
                }
            )
        groups.sort(key=lambda group: group["accounts"][0]["createdAt"])
        return groups
