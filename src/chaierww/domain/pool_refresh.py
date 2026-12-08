"""号池实时刷新：余额、登录态、客户端资料一次对齐。

号池列表只读本地库，而库里的东西都来自「上一次发生动作的时刻」：余额停在导入
或上一轮查询、登录态停在上一轮巡检、昵称与头像更是只有导入那一次。所以「进号池
看到的是旧信息」不是偶发，而是默认体验。

这里把三件事串成一次刷新，代价与一次活动检测相当：

1. **余额**：``CreditsService.query_many(force=True)``，绕过缓存直接问上游；
2. **登录态**：``LoginProbeService.probe()``，只读探测，401/403 才判失效；
3. **资料**：读出本机客户端**此刻**登录的那个号，用它的昵称与头像回填号池里
   对应的条目。只更新平台给的资料，备注与分组是用户自己整理的，一律不碰。

能对账资料的只有「本机当前登录的那个号」—— 客户端本机只保存一份登录态，
别的号的昵称 / 头像无从获取，这是数据来源的边界，不是实现取舍。

任何一段失败都不阻断其它段：余额查不到就保留旧值，探测不结论就维持原状态，
资料解不开就留着原名字。刷新是增益，不该让号池变空或变错。
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from chaierww.domain.scopes import all_scopes
from chaierww.infra.db import now_iso

logger = logging.getLogger("chaierww")

#: 头像下载上限：512 KB。平台头像是几十 KB 的小图，超过这个量级多半不是头像。
AVATAR_MAX_BYTES = 512 * 1024
#: Content-Type → 落盘后缀。只收图片类型，别的一律丢弃（不把 HTML 错误页当头像）。
AVATAR_SUFFIX = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
}
AVATAR_TIMEOUT_SECONDS = 8.0


@dataclass(frozen=True, slots=True)
class ProfileChange:
    """某一条账号的资料发生了变化，供接口返回给界面做提示。"""

    account_id: str
    display_name: str
    avatar: bool

    def payload(self) -> dict[str, Any]:
        return {
            "accountId": self.account_id,
            "displayName": self.display_name,
            "avatar": self.avatar,
        }


class PoolRefreshService:
    """把「刷新号池」收敛成一个入口，供进页自动刷新与手动刷新共用。"""

    def __init__(
        self,
        *,
        repository: Any,
        service: Any,
        credits: Any,
        login_probes: Any,
        adapters: dict[str, Any],
        home: Path,
        client_factory: Callable[[], httpx.Client] | None = None,
    ) -> None:
        self._repo = repository
        self._service = service
        self._credits = credits
        self._login_probes = login_probes
        self._adapters = adapters
        self._home = Path(home)
        self._client_factory = client_factory or (
            lambda: httpx.Client(
                timeout=AVATAR_TIMEOUT_SECONDS, follow_redirects=True, trust_env=False
            )
        )

    # ---------- 对外 ----------

    def refresh(
        self, account_ids: list[str] | None = None, *, profile: bool = True
    ) -> dict[str, Any]:
        accounts = self._accounts(account_ids)
        if not accounts:
            return {
                "refreshedAt": now_iso(),
                "accounts": 0,
                "creditsUpdated": 0,
                "login": {"valid": 0, "invalid": 0, "blocked": 0, "unknown": 0},
                "changes": [],
            }

        credits_updated = self._refresh_credits(accounts)
        login = self._refresh_login([account.id for account in accounts])
        changes = self._refresh_profiles(accounts) if profile else []
        return {
            "refreshedAt": now_iso(),
            "accounts": len(accounts),
            "creditsUpdated": credits_updated,
            "login": login,
            "changes": [item.payload() for item in changes],
        }

    # ---------- 三段刷新 ----------

    def _accounts(self, account_ids: list[str] | None) -> list[Any]:
        implemented = [scope.key for scope in all_scopes() if scope.implemented]
        accounts = self._service.list_merged(implemented)
        if not account_ids:
            return accounts
        wanted = {str(item) for item in account_ids if str(item)}
        # 不在合并号池里的 id 直接忽略：刷新是只读增益，不为错误 id 报 400 添堵。
        return [account for account in accounts if account.id in wanted]

    def _refresh_credits(self, accounts: list[Any]) -> int:
        try:
            infos = self._credits.query_many(accounts, force=True)
        except Exception:  # noqa: BLE001 - 余额失败不该影响登录态与资料
            logger.warning("号池刷新：查询余额失败", exc_info=True)
            return 0
        return sum(1 for info in infos.values() if info is not None and info.available)

    def _refresh_login(self, account_ids: list[str]) -> dict[str, int]:
        try:
            result = self._login_probes.probe(account_ids)
        except Exception:  # noqa: BLE001 - 探测失败维持原状态，不清空结论
            logger.warning("号池刷新：登录探测失败", exc_info=True)
            return {"valid": 0, "invalid": 0, "blocked": 0, "unknown": 0}
        return {
            "valid": int(result.get("valid") or 0),
            "invalid": int(result.get("invalid") or 0),
            "blocked": int(result.get("blocked") or 0),
            "unknown": max(0, int(result.get("total") or 0) - sum(
                int(result.get(key) or 0) for key in ("valid", "invalid", "blocked")
            )),
        }

    def _refresh_profiles(self, accounts: list[Any]) -> list[ProfileChange]:
        changes: list[ProfileChange] = []
        for scope, group in _group_by_scope(accounts).items():
            adapter = self._adapters.get(scope)
            reader = getattr(adapter, "profile_current", None)
            if reader is None:
                continue
            try:
                profile = reader()
            except Exception:  # noqa: BLE001 - 单个平台读不到资料不影响其它平台
                logger.warning("号池刷新：读取 %s 客户端资料失败", scope, exc_info=True)
                continue
            if profile is None:
                continue
            target = _match(group, profile.external_id, profile.aliases)
            if target is None:
                continue

            display = (profile.display_name or "").strip()
            changed_name = display if display and display != target.display_name else ""
            avatar_rel = self._store_avatar(target.id, profile.avatar_url)
            if not changed_name and not avatar_rel:
                continue
            try:
                self._repo.update_profile(
                    target.id,
                    display_name=changed_name or None,
                    avatar_path=avatar_rel,
                )
            except Exception:  # noqa: BLE001 - 写库失败只是这次没更新，下次再试
                logger.warning("号池刷新：写入账号资料失败 %s", target.id, exc_info=True)
                continue
            changes.append(
                ProfileChange(
                    account_id=target.id,
                    display_name=changed_name or target.display_name,
                    avatar=bool(avatar_rel),
                )
            )
        return changes

    # ---------- 头像 ----------

    def _store_avatar(self, account_id: str, url: str) -> str | None:
        """下载并落盘头像，返回相对 ``$CHAIERWW_HOME`` 的路径。

        头像与账号数据放在一起（``avatars/``），不进备份包、不进导出包：
        它随时能从平台重新拉，没必要跟着凭据到处走。
        """
        if not url:
            return None
        fetched = self._download(url)
        if fetched is None:
            return None
        suffix, data = fetched
        directory = self._home / "avatars"
        try:
            directory.mkdir(parents=True, exist_ok=True)
            # 换了格式就删掉旧文件，避免同一号留下两张头像。
            for stale in directory.glob(f"{account_id}.*"):
                if stale.suffix != suffix:
                    with contextlib.suppress(OSError):
                        stale.unlink()
            target = directory / f"{account_id}{suffix}"
            target.write_bytes(data)
        except OSError:
            logger.warning("号池刷新：头像落盘失败 %s", account_id, exc_info=True)
            return None
        return f"avatars/{target.name}"

    def _download(self, url: str) -> tuple[str, bytes] | None:
        if not url.lower().startswith(("http://", "https://")):
            return None
        try:
            with self._client_factory() as client:
                response = client.get(url, headers={"User-Agent": "chaierww"})
        except httpx.HTTPError:
            return None
        if response.status_code != 200:
            return None
        content_type = (response.headers.get("content-type") or "").split(";")[0].strip()
        suffix = AVATAR_SUFFIX.get(content_type.lower())
        if suffix is None:
            return None
        data = response.content
        if not data or len(data) > AVATAR_MAX_BYTES:
            return None
        return suffix, data


def _group_by_scope(accounts: list[Any]) -> dict[str, list[Any]]:
    grouped: dict[str, list[Any]] = {}
    for account in accounts:
        grouped.setdefault(account.scope, []).append(account)
    return grouped


def _match(accounts: list[Any], external_id: str, aliases: tuple[str, ...]) -> Any | None:
    """在同一个平台的账号里找出资料属于哪一条。

    先按主标识精确匹配，再按平台别名（账号融合前后的 uid）兜底：客户端里存的是
    融合后的新 uid，号池里的旧条目可能还挂着旧 uid。
    """
    for account in accounts:
        if account.external_id == external_id:
            return account
    if aliases:
        wanted = set(aliases)
        for account in accounts:
            if account.external_id in wanted:
                return account
    return None
