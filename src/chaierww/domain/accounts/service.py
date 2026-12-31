from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Protocol

from chaierww.domain.accounts.dedupe import pick_keeper
from chaierww.domain.accounts.models import Account, CredentialState
from chaierww.domain.accounts.repository import (
    AccountNotFound,
    AccountNotInTrash,
    AccountRepository,
)
from chaierww.domain.scopes import all_scopes

logger = logging.getLogger("chaierww")


class AccountInUseError(RuntimeError):
    """账号正在被客户端使用，不允许删除。"""


class AccountBusyError(RuntimeError):
    """账号正在参与切换任务，不允许删除。"""


class RuntimeProbe(Protocol):
    """运行时状态探针。

    删除规则需要知道"这个号是不是正在用"，但这个信息来自客户端登录态，
    不属于账号库自身的数据，因此用接口隔离，避免数据层依赖运行时。
    """

    def is_in_use(self, scope: str, external_id: str) -> bool: ...

    def is_switching(self, scope: str) -> bool: ...


class NullProbe:
    """M1a 未接入客户端登录态前使用；接入后替换为真实探针。"""

    def is_in_use(self, scope: str, external_id: str) -> bool:
        return False

    def is_switching(self, scope: str) -> bool:
        return False


@dataclass(frozen=True, slots=True)
class ScopeSummary:
    scope: str
    total: int
    usable: int
    relogin_required: int
    unknown: int


class AccountService:
    def __init__(
        self,
        repository: AccountRepository,
        probe: RuntimeProbe | None = None,
        sync: object | None = None,
    ) -> None:
        self._repo = repository
        self._probe = probe or NullProbe()
        # 会话同步缓存挂在账号上：合并重复条目时要跟着走，否则新条目会重新拉一遍。
        self._sync = sync
        # 合并时要跟着搬的关联数据（网关排除/指定、隔离台账、健康事件）。
        # 这些服务在 main 里建得比账号服务晚，所以只能先注册进来、用到时再取。
        self._associates: list[Any] = []

    def add_associate(self, target: Any) -> None:
        """注册一个会在合并时被通知的关联服务（需提供 ``on_merge``）。"""
        if getattr(target, "on_merge", None) is not None:
            self._associates.append(target)

    def list_active(
        self, scope: str, query: str | None = None, *, include_hosted: bool = False
    ) -> list[Account]:
        return self._repo.list_accounts(
            scope, include_deleted=False, query=query, include_hosted=include_hosted
        )

    def list_merged(
        self,
        scopes: list[str] | tuple[str, ...],
        query: str | None = None,
        *,
        include_hosted: bool = False,
    ) -> list[Account]:
        """合并号池：把多个已实现作用域的账号合成一张表。

        平台不在这里合并改写，只按多 scope 取；行各自的 scope 就是平台标签。
        默认只返回**本机可服务**的号；只有画号池的接口会显式要 ``include_hosted``。
        """
        return self._repo.list_all(
            scopes, include_deleted=False, query=query, include_hosted=include_hosted
        )

    def list_recycle_bin(self, scope: str | None = None) -> list[Account]:
        """回收站：只取已软删除的账号。

        `scope` 不传 = 合并号池口径（所有已实现作用域），因为号池页本身不区分平台。
        过滤在 SQL 里做，不再把整张表捞出来在调用方筛。
        """
        if scope:
            return self._repo.list_accounts(scope, only_deleted=True)
        implemented = [item.key for item in all_scopes() if item.implemented]
        return self._repo.list_all(implemented, only_deleted=True)

    def by_id(self, account_id: str) -> Account:
        return self._repo.get(account_id)

    def merge_alias_duplicates(
        self, scope: str, external_id: str, aliases: tuple[str, ...]
    ) -> list[Account]:
        """导入时把同一个号的旧条目收进回收站（自动认亲，可找回）。

        账号融合后平台会换一个 uid（Trae 的 ``uidFusionInfo``），去重键
        ``(scope, external_id)`` 拦不住，号池里就会多出一条「同一个号、两个名字」。
        这里用适配器给出的别名集合找出旧条目软删除：显示名与凭据以本次导入为准，
        旧条目上非空的备注 / 分组让给保留的那条，活动流水也改挂过去，
        避免合并把用户标注和收益记录一起弄丢。
        """
        others = tuple(
            alias for alias in dict.fromkeys(aliases) if alias and alias != external_id
        )
        if not others:
            return []
        duplicates = self._repo.find_by_external_ids(scope, others)
        if not duplicates:
            return []

        survivor = self._repo.get_by_external(scope, external_id)
        if survivor is None:
            for account in duplicates:
                self._repo.soft_delete(account.id)
            return duplicates
        return self._absorb(survivor, duplicates)

    def merge_accounts(
        self, scope: str, account_ids: list[str] | tuple[str, ...]
    ) -> tuple[Account, list[Account]]:
        """手动合并同一个号的多个条目：保留一条，其余进回收站（可找回）。

        与导入时的自动认亲共用同一套搬运规则（``_absorb``），差别只在
        「保留哪一条」由 ``pick_keeper`` 按使用 / 更新时间决定，且这里会先校验
        这批条目确实属于同一个作用域、都还在号池里。
        """
        wanted = list(dict.fromkeys(account_ids))
        if len(wanted) < 2:
            raise ValueError("至少选择两条账号才能合并")
        rows: list[Account] = []
        for account_id in wanted:
            account = self._repo.get(account_id)
            if account.is_deleted:
                raise ValueError(f"{account.display_name}（{account_id}）已在回收站")
            if account.scope != scope:
                raise ValueError(f"{account.display_name} 不属于 {scope}")
            rows.append(account)
        keeper = pick_keeper(rows)
        duplicates = [row for row in rows if row.id != keeper.id]
        return keeper, self._absorb(keeper, duplicates)

    def _absorb(self, survivor: Account, duplicates: list[Account]) -> list[Account]:
        """把重复条目的东西搬给保留账号，然后把它们软删除。

        搬运顺序有讲究：先删（让它退出号池），再搬记录，最后补备注 / 分组，
        这样中途失败也不会留下两条同时可选的同号。
        """
        latest_used = survivor.last_used_at
        for account in duplicates:
            self._repo.soft_delete(account.id)
            # 活动流水跟着号走：否则收益 / 成效历史会留在回收站条目上一起消失。
            self._repo.move_activity_runs(account.id, survivor.id)
            # 续期探测 / 会话同步缓存同理：不搬的话新条目会被当成「没失败过」再熔断一次。
            self._repo.move_probes(account.id, survivor.id)
            if self._sync is not None:
                self._sync.move_account(account.id, survivor.id)
            # 网关排除/指定、隔离台账、健康事件都按账号 id 存，不通知就会留下
            # 指向回收站条目的悬空记录（排除的号还在排除、事件挂在已归档的号上）。
            for associate in self._associates:
                try:
                    associate.on_merge(survivor.id, account.id)
                except Exception:  # noqa: BLE001 - 关联数据搬不动不该让合并整体失败
                    logger.warning(
                        "合并账号 %s → %s 时搬关联数据失败",
                        account.id,
                        survivor.id,
                        exc_info=True,
                    )
            if account.last_used_at and (
                latest_used is None or account.last_used_at > latest_used
            ):
                latest_used = account.last_used_at
            if not survivor.note and account.note:
                survivor = self._repo.update_note(survivor.id, account.note)
            if not survivor.group_name and account.group_name:
                survivor = self._repo.update_group(survivor.id, account.group_name)
        # 同一个号的使用记录也跟着并过来：否则刚用过的号会被轮转当成「没用过」再切一次。
        if latest_used and latest_used != survivor.last_used_at:
            self._repo.touch_last_used(survivor.id, latest_used)
        return duplicates

    def summary(self, scope: str) -> ScopeSummary:
        counts = self._repo.count_by_state(scope)
        return ScopeSummary(
            scope=scope,
            total=sum(counts.values()),
            usable=counts[CredentialState.USABLE],
            relogin_required=counts[CredentialState.RELOGIN_REQUIRED],
            unknown=counts[CredentialState.UNKNOWN],
        )

    def _guard(self, account: Account) -> None:
        """删除类操作的统一守卫：正在切换 / 正在客户端使用 → 拒绝。"""
        if self._probe.is_switching(account.scope):
            raise AccountBusyError("该作用域正在执行切换任务，请等待完成后再删除")

        if self._probe.is_in_use(account.scope, account.external_id):
            raise AccountInUseError("该账号正在客户端中使用，请先切换到其他账号再删除")

    def delete(self, account_id: str) -> None:
        """软删除。当前使用中或正在切换的账号拒绝删除，并说明原因。"""
        account = self._repo.get(account_id)
        if account.is_deleted:
            raise AccountNotFound(f"{account_id}（已在回收站）")

        self._guard(account)
        self._repo.soft_delete(account_id)

    def purge(self, account_id: str) -> Account:
        """永久删除回收站里的账号（含凭据），返回删前的行供关联清理。

        永久删除同样走使用中/切换中守卫：删掉的是不可恢复的凭据，若删的正是
        客户端当前登录的号，等 token 刷新失败就会掉线且没有补救路径；切换进行中
        时 switch_jobs 也正引用这个 id。等几秒远好过不可逆丢失。
        """
        account = self._repo.get(account_id)
        if not account.is_deleted:
            raise AccountNotInTrash(f"{account_id}（不在回收站，不能永久删除）")
        self._guard(account)
        return self._repo.purge(account_id)

    def restore(self, account_id: str) -> Account:
        return self._repo.restore(account_id)

    def purge_expired(self, days: int) -> int:
        return self._repo.purge_expired(days)

    def set_note(self, account_id: str, note: str) -> Account:
        return self._repo.update_note(account_id, note)

    def set_group(self, account_id: str, group: str) -> Account:
        """设分组。空串 = 未分组；超长直接拒绝，避免自由文本把界面撑坏。"""
        cleaned = group.strip()
        if len(cleaned) > 24:
            raise ValueError("分组名最多 24 个字符")
        return self._repo.update_group(account_id, cleaned)
