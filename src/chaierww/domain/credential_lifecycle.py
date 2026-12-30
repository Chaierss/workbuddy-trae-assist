"""凭据生命周期（0.2.0 阶段 1）：过期判断、续期窗口、验活、状态机。

## 为什么单独一层

路由（手动「验活 / 续期」）、计划任务（每天 08:00 / 20:00）都要回答同一个问题：
「这个号的凭据现在还能用吗，快过期了要不要续」。如果两边各写一套过期判断与状态
回写，迟早出现「手动点了说好、定时跑却说坏」。所以判定、限速、缓存、状态机都收在
:class:`CredentialLifecycleService`，调用方只挑模式。

## 三种模式

- ``due``：只续「有效期已知且进入提前窗口」的号。窗口 = min(6 小时, 寿命 × 10%)，
  下限 2 小时；寿命未知的老凭据退回 2 小时。这是把「默认开启自动续期」的日常
  上游压力压到接近零的关键。连续失败还会退避（1h / 6h / 熔断）。
- ``force``：逐号强制续期（用户手动点的「续期凭据」）。没有 refreshToken 的号如实
  报「不支持」，不算失败。
- ``check``：不刷新，只打一次只读的状态接口验活（Trae `checkin_credits/status`、
  WorkBuddy `checkin-activity-status`），零新增协议。

## 状态机（写死）

| 事件 | 新状态 |
|:--|:--|
| 刷新成功 / 验活 200 | ``usable`` |
| 刷新 400/401/403（非 WAF） | ``relogin_required`` |
| 验活 401/403 | ``relogin_required`` |
| 网络 / 超时 / 429 / 5xx / WB 403 code=10085 | **保持原状态** |
| 信封凭据（``raw-file``）且验活失败 | ``relogin_required``（附「需重新在客户端登录」）|
| 凭据已过期且不可续期（无 refreshToken / 端点不支持） | ``relogin_required`` |

「保持原状态」不是偷懒：断网不等于号坏了，把可用号标成需重登，会让用户在机场
Wi-Fi 下把整个号池都点一遍「重新登录」。
"""

from __future__ import annotations

import base64
import contextlib
import json
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from chaierww.domain.accounts.models import Account, CredentialState
from chaierww.domain.accounts.repository import AccountNotFound, AccountRepository
from chaierww.domain.activities import (
    TRAE_CHECKIN_STATUS_PATH,
    WB_CHECKIN_STATUS_PATH,
)
from chaierww.domain.credential_refresh import (
    STATUS_REFRESHED,
    STATUS_RELOGIN_REQUIRED,
    STATUS_TRANSIENT,
    STATUS_UNSUPPORTED,
    refresher_for,
    trae_device_foreign,
)
from chaierww.domain.platform_api import (
    ICUBE_CLOUDIDE_KEY,
    TIMEOUT_SECONDS,
    TRAE_ACCOUNT_BASE,
    CredentialError,
    decode_raw_file,
    trae_credentials,
    trae_headers,
    workbuddy_credentials,
    workbuddy_headers,
    workbuddy_origin,
)
from chaierww.domain.scopes import UnknownScope, get_scope
from chaierww.domain.trae_crypto import TraeCryptoError, tc_decrypt

logger = logging.getLogger("chaierww")

#: 续期窗口下限：最短也要提前 2 小时，避免短寿命令牌刚拿到就过期。
#: 原先只提前 30 分钟 —— 应用没运行、或者一次巡检恰好在窗口外，就会错过续期；
#: 提前到 2 小时后，一天四次巡检基本不可能全都落在窗口外。
REFRESH_WINDOW = timedelta(hours=2)
#: 续期窗口上限：再长的令牌也不提前超过 6 小时续期，控制日常上游压力。
MAX_REFRESH_WINDOW = timedelta(hours=6)
#: 过期时间未知的号：不再永久跳过，而是按这个间隔做一次「盲续期」探针。
#: 12 小时 ≈ 一天两次巡检各命中一次，不会变成持续打上游。
BLIND_REFRESH_INTERVAL = timedelta(hours=12)
#: 失败退避：连续失败第 1 次等 1 小时、第 2 次等 6 小时；第 3 次直接熔断。
#: 退避只作用于自动巡检，手动 force 与 check 不受影响。
FAILURE_BACKOFF: dict[int, timedelta] = {
    1: timedelta(hours=1),
    2: timedelta(hours=6),
}
#: 连续认证失败（401/403）达到这个次数就停止自动续期：再试也只是再失败一次，
#: 而且会给上游网关累积「坏请求」画像。手动「强制续期」不受此限。
AUTH_FAILURE_LIMIT = 3
#: 账号之间的间隔，与活动执行的风控口径一致。
ACCOUNT_GAP_SECONDS = 0.8
#: 验活结果的缓存时间：号池页反复读取不重复打上游。
CACHE_TTL_SECONDS = 300.0

MODE_DUE = "due"
MODE_FORCE = "force"
MODE_CHECK = "check"
MODES = (MODE_DUE, MODE_FORCE, MODE_CHECK)

#: 单账号结果状态（与 `credential_refresh` 的四态 + 两种「无需处理」）。
RESULT_REFRESHED = STATUS_REFRESHED
RESULT_RELOGIN_REQUIRED = STATUS_RELOGIN_REQUIRED
RESULT_UNSUPPORTED = STATUS_UNSUPPORTED
RESULT_FAILED = STATUS_TRANSIENT
RESULT_NOOP = "noop"
RESULT_OK = "ok"


@dataclass(frozen=True, slots=True)
class SweepResult:
    """单个账号的一轮结论。不含任何 token。"""

    account_id: str
    display_name: str
    scope: str
    status: str
    detail: str = ""
    expires_at: str | None = None
    #: 上游错误码原文（如 Trae ``20101``）。没有就为空串。
    error_code: str = ""
    #: 自动续期被退避 / 熔断暂停时的下次可重试时间（UTC ISO）。
    #: ``None`` 表示没有等待计划：要么刚成功，要么只能手动恢复。
    next_retry_at: str | None = None

    def payload(self) -> dict[str, Any]:
        return {
            "accountId": self.account_id,
            "displayName": self.display_name,
            "scope": self.scope,
            "status": self.status,
            "detail": self.detail,
            "expiresAt": self.expires_at,
            "errorCode": self.error_code,
            "nextRetryAt": self.next_retry_at,
        }


# ---------------------------------------------------------------- 过期解析


def _as_datetime(value: Any) -> datetime | None:
    """epoch 秒 / 毫秒 / ISO 字符串 → 带时区的 datetime；解析不了返回 None。"""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        stamp = float(value)
        if stamp > 10_000_000_000:
            stamp /= 1000.0
        try:
            return datetime.fromtimestamp(stamp, tz=UTC)
        except (OSError, ValueError, OverflowError):
            return None
    if isinstance(value, str) and value.strip():
        text = value.strip()
        try:
            moment = datetime.fromisoformat(text)
        except ValueError:
            return None
        return moment if moment.tzinfo is not None else moment.astimezone()
    return None


def parse_expiry(value: Any) -> datetime | None:
    """把落库的过期值转成带时区的 datetime；解析不了返回 None。

    接口用它算「是否已过期」，不重复写一套 epoch / ISO 兼容逻辑。
    """
    return _as_datetime(value)


def _jwt_expiry(token: str) -> datetime | None:
    """解 JWT payload 的 `exp`。**不验签**，只读过期时间。"""
    parts = token.split(".")
    if len(parts) < 2:
        return None
    segment = parts[1]
    padding = "=" * (-len(segment) % 4)
    try:
        payload = json.loads(base64.urlsafe_b64decode(segment + padding))
    except (ValueError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None
    return _as_datetime(payload.get("exp"))


def _nested_value(payload: Any, keys: tuple[str, ...], *, depth: int = 3) -> Any:
    """在嵌套对象里找一个键（旧导入会把令牌包在 auth / token 子对象里）。"""
    if depth < 0:
        return None
    if isinstance(payload, dict):
        for key in keys:
            value = payload.get(key)
            if value not in (None, ""):
                return value
        for value in payload.values():
            found = _nested_value(value, keys, depth=depth - 1)
            if found is not None:
                return found
        return None
    if isinstance(payload, list):
        for item in payload[:5]:
            found = _nested_value(item, keys, depth=depth - 1)
            if found is not None:
                return found
    return None


def _cloudide_session(credential: dict[str, Any]) -> dict[str, Any] | None:
    """从 `raw-file` 信封里解出 Trae cloudide 会话；不是 Trae 或解不开返回 None。"""
    try:
        data = decode_raw_file(credential)
    except CredentialError:
        return None
    envelope = data.get(ICUBE_CLOUDIDE_KEY)
    if not isinstance(envelope, str) or not envelope:
        return None
    try:
        info = json.loads(tc_decrypt(envelope))
    except (TraeCryptoError, json.JSONDecodeError):
        return None
    return info if isinstance(info, dict) else None


def _workbuddy_auth(credential: dict[str, Any]) -> dict[str, Any] | None:
    """从 WorkBuddy ``raw-file`` 信封解出 auth 段（含明文 token）；非 WB 或解不开返回 None。"""
    try:
        data = decode_raw_file(credential)
    except CredentialError:
        return None
    auth = data.get("auth")
    if not isinstance(auth, dict):
        return None
    from chaierww.domain.wb_crypto import WbCryptoError, decrypt_workbuddy_auth

    raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
    try:
        decrypted = decrypt_workbuddy_auth(raw)
    except WbCryptoError:
        return None
    return decrypted


def _raw_file_issued(credential: dict[str, Any]) -> datetime | None:
    """信封里的签发时间。WorkBuddy 解 auth.accessToken，Trae 解 cloudide 会话。"""
    wb_auth = _workbuddy_auth(credential)
    if wb_auth is not None:
        token = wb_auth.get("accessToken")
        return _jwt_issued(token.strip()) if isinstance(token, str) and token.strip() else None
    info = _cloudide_session(credential)
    if info is None:
        return None
    issued = _as_datetime(info.get("issuedAt") or info.get("iat"))
    if issued is not None:
        return issued
    token = info.get("token")
    return _jwt_issued(token.strip()) if isinstance(token, str) and token.strip() else None


def _raw_file_expiry(credential: dict[str, Any]) -> datetime | None:
    """信封里的过期时间。Trae 读 cloudide ``expiredAt``；WorkBuddy 解密 auth 读 ``expiresAt``。"""
    wb_auth = _workbuddy_auth(credential)
    if wb_auth is not None:
        return _as_datetime(wb_auth.get("expiresAt"))
    info = _cloudide_session(credential)
    if info is None:
        return None
    return _as_datetime(info.get("expiredAt"))


def token_expiry(kind: str, credential: dict[str, Any]) -> datetime | None:
    """凭据的过期时间；**不知道就返回 None**，绝不猜。

    解析顺序（越靠前越可信）：

    1. 顶层绝对时间 `expiresAt` / `expires_at` / `refreshExpiresAt` 等；
    2. 嵌套对象里的同名字段（旧版导入把令牌包在 `auth` / `token` 里）；
    3. `issuedAt` + `expiresIn`（只有两个字段都在才算，避免把秒数当绝对时间）；
    4. 令牌本身是 JWT 时读 `exp`（`accessToken` / `access_token` / `jwt` / `token`）。

    - `raw-file` 信封：能解出 Trae cloudide 会话时读 `expiredAt`，否则 None；
    - `session`：客户端托管，过期时间不在本工具手里 → None。
    """
    if credential.get("format") == "raw-file":
        return _raw_file_expiry(credential)
    if kind == "session":
        return None
    absolute_keys = (
        "expiresAt",
        "expires_at",
        "refreshExpiresAt",
        "refresh_expires_at",
        "expireAt",
        "expire_at",
        "expireTime",
        "expire_time",
    )
    for key in absolute_keys:
        moment = _as_datetime(credential.get(key))
        if moment is not None:
            return moment
    nested = _nested_value(credential, absolute_keys)
    moment = _as_datetime(nested)
    if moment is not None:
        return moment

    issued = _as_datetime(credential.get("issuedAt") or credential.get("issued_at"))
    seconds = credential.get("expiresIn")
    if seconds is None:
        seconds = credential.get("expires_in")
    if (
        issued is not None
        and isinstance(seconds, (int, float))
        and not isinstance(seconds, bool)
        and seconds > 0
    ):
        return issued + timedelta(seconds=float(seconds))

    for key in ("accessToken", "access_token", "jwt", "JWT", "token", "Token"):
        value = credential.get(key)
        if isinstance(value, str) and value.strip():
            moment = _jwt_expiry(value.strip())
            if moment is not None:
                return moment
    return None


def _refresh_window(lifetime: timedelta | None) -> timedelta:
    """提前续期窗口 = min(6h, 寿命 × 10%)，下限 2 小时。

    寿命未知（老导入凭据）时退回 2 小时：宁可晚一点续，也不凭空放大上游压力。
    """
    if lifetime is None or lifetime <= timedelta(0):
        return REFRESH_WINDOW
    window = lifetime * 0.1
    return max(REFRESH_WINDOW, min(MAX_REFRESH_WINDOW, window))


def _jwt_issued(token: str) -> datetime | None:
    """解 JWT payload 的 ``iat``（**不验签**），用于估算令牌寿命。"""
    parts = token.split(".")
    if len(parts) < 2:
        return None
    segment = parts[1]
    padding = "=" * (-len(segment) % 4)
    try:
        payload = json.loads(base64.urlsafe_b64decode(segment + padding))
    except (ValueError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None
    return _as_datetime(payload.get("iat"))


def token_lifetime(kind: str, credential: dict[str, Any]) -> timedelta | None:
    """估算令牌寿命（过期 - 签发）。拿不到签发时间就返回 None，绝不猜。"""
    expiry = token_expiry(kind, credential)
    if expiry is None:
        return None

    issued = _as_datetime(
        credential.get("issuedAt") or credential.get("issued_at")
    )
    if issued is None:
        for key in ("accessToken", "access_token", "jwt", "JWT", "token", "Token"):
            value = credential.get(key)
            if isinstance(value, str) and value.strip():
                issued = _jwt_issued(value.strip())
                if issued is not None:
                    break
    if issued is None and credential.get("format") == "raw-file":
        issued = _raw_file_issued(credential)
    if issued is None:
        return None
    lifetime = expiry - issued
    return lifetime if lifetime > timedelta(0) else None


def refreshable(kind: str, credential: dict[str, Any]) -> bool:
    """这个号能不能自动续期。

    - `oauth-token`（扫码明文）：凭据里有 refreshToken 即可 —— 新版扫码登录会把
      设备私钥一并存进来，Trae 的设备校验才能通过；
    - `raw-file`（客户端信封）：能解出 Trae cloudide 会话且带 refreshToken 即可，
      设备私钥本来就在信封里。

    注意这里**不判断端点是否实测可用** —— 端点不存在时续期会返回 `unsupported`，
    界面据此显示「不支持自动续期」，不会让账号状态变坏。
    """
    format_ = credential.get("format")
    if format_ == "raw-file":
        wb_auth = _workbuddy_auth(credential)
        if wb_auth is not None:
            value = wb_auth.get("refreshToken")
            return isinstance(value, str) and bool(value.strip())
        info = _cloudide_session(credential)
        if info is None:
            return False
        value = info.get("refreshToken")
        return isinstance(value, str) and bool(value.strip())
    if kind == "session":
        return False
    if format_ != "oauth-token":
        return False
    value = credential.get("refreshToken") or credential.get("refresh_token")
    return isinstance(value, str) and bool(value.strip())


def expiry_text(kind: str, credential: dict[str, Any]) -> str | None:
    """落库用的过期时间文本（UTC ISO）；不知道就返回 None。"""
    return _iso(token_expiry(kind, credential))


def _iso(moment: datetime | None) -> str | None:
    return moment.astimezone(UTC).replace(microsecond=0).isoformat() if moment else None


def _platform_of(scope: str) -> str:
    try:
        return get_scope(scope).platform
    except UnknownScope:
        return scope


# ---------------------------------------------------------------- 服务


class CredentialLifecycleService:
    """凭据巡检 / 续期的唯一入口。

    ``client_factory`` 与 ``sleep`` 只为单测注入；生产走默认值（每次新建连接、
    真实 sleep），避免把测试用的假 client 泄漏到运行期。
    """

    def __init__(
        self,
        repository: AccountRepository,
        *,
        gap_seconds: float = ACCOUNT_GAP_SECONDS,
        cache_ttl: float = CACHE_TTL_SECONDS,
        now: Any = None,
        reconcile: Callable[[list[Account]], None] | None = None,
    ) -> None:
        self._repo = repository
        self._gap = max(0.0, float(gap_seconds))
        self._cache_ttl = max(0.0, float(cache_ttl))
        self._now = now or (lambda: datetime.now(UTC))
        #: 巡检前回调：把「当前客户端登录的号」的最新会话收回号池。
        #: 只对 due / force 生效；check 是只读验活，不该顺手改凭据。
        self._reconcile = reconcile
        self._locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()
        self._cache: dict[str, tuple[float, SweepResult]] = {}
        self._cache_lock = threading.Lock()

    # ----- 公共入口 -----

    def sweep(
        self, accounts: list[Account], *, mode: str = MODE_DUE
    ) -> list[SweepResult]:
        """按模式巡检一批账号。账号之间串行 + 固定间隔，单号失败不影响其余。"""
        if mode not in MODES:
            raise ValueError(f"未知的巡检模式：{mode}")
        if mode != MODE_CHECK and self._reconcile is not None:
            try:
                self._reconcile(accounts)
            except Exception:  # noqa: BLE001 - 对账只是增益，失败不能阻断巡检
                logger.exception("巡检前客户端凭据对账失败")
        results: list[SweepResult] = []
        for index, account in enumerate(accounts):
            if index and mode != MODE_CHECK:
                time.sleep(self._gap)
            results.append(self._one(account, mode=mode))
        return results

    def summary(self, results: list[SweepResult]) -> dict[str, int]:
        return {
            "total": len(results),
            "refreshed": sum(1 for item in results if item.status == RESULT_REFRESHED),
            "ok": sum(1 for item in results if item.status == RESULT_OK),
            "noop": sum(1 for item in results if item.status == RESULT_NOOP),
            "reloginRequired": sum(
                1 for item in results if item.status == RESULT_RELOGIN_REQUIRED
            ),
            "unsupported": sum(1 for item in results if item.status == RESULT_UNSUPPORTED),
            "failed": sum(1 for item in results if item.status == RESULT_FAILED),
        }

    def describe(self, results: list[SweepResult], mode: str) -> str:
        """计划任务执行记录用的一行摘要。"""
        counts = self.summary(results)
        if mode == MODE_CHECK:
            return (
                f"验活 {counts['total']} 个：正常 {counts['ok']}，"
                f"需重登 {counts['reloginRequired']}，未判定 {counts['failed']}，"
                f"不支持 {counts['unsupported']}"
            )
        return (
            f"续期 {counts['total']} 个：已续 {counts['refreshed']}，"
            f"无需处理 {counts['noop']}，需重登 {counts['reloginRequired']}，"
            f"不支持 {counts['unsupported']}，失败 {counts['failed']}"
        )

    def invalidate(self, account_id: str | None = None) -> None:
        """丢掉验活缓存。手动续期 / 切换后调用，避免页面还显示旧结论。"""
        with self._cache_lock:
            if account_id is None:
                self._cache.clear()
            else:
                self._cache.pop(account_id, None)

    def clear_failures(self, account_id: str) -> None:
        """手动解除熔断：删掉汇总探测行（保留历史时间线），状态回「未验证」。

        熔断只是「别自动再试了」，不是对凭据的判决：用户重新登录后点一下
        「继续自动续期」，应该立刻回到正常巡检，而不是等下一次人工干预。
        """
        self._repo.clear_probe(account_id)
        try:
            account = self._repo.get(account_id)
        except AccountNotFound:
            self.invalidate(account_id)
            return
        if account.credential_state is CredentialState.RELOGIN_REQUIRED:
            self._set_state(account_id, CredentialState.UNVERIFIED)
        self.invalidate(account_id)

    def diagnose(self, account: Account) -> dict[str, Any]:
        """只读诊断：六步逐步给出结论，**不续期、不写 probe**。

        续期会轮换 refreshToken，诊断必须无副作用；第 6 步的验活虽然会写账号
        状态与缓存，但那是「当前真相」，不改变任何凭据。
        """
        steps: list[dict[str, Any]] = []
        kind = ""
        credential: dict[str, Any] = {}
        try:
            kind, credential = self._repo.credential_record(account.id)
            readable = True
        except (AccountNotFound, ValueError):
            readable = False
            steps.append(
                {
                    "key": "readable",
                    "ok": False,
                    "detail": "凭据不可读取，请重新导入或登录",
                }
            )

        if readable:
            format_ = str(credential.get("format") or "oauth-token")
            steps.append(
                {
                    "key": "readable",
                    "ok": True,
                    "detail": f"凭据可读（{kind} / {format_}）",
                }
            )
            can_refresh = refreshable(kind, credential)
            steps.append(
                {
                    "key": "refreshable",
                    "ok": can_refresh,
                    "detail": (
                        "凭据里有 refreshToken，可自动续期"
                        if can_refresh
                        else "没有可用的 refreshToken，无法自动续期"
                    ),
                }
            )

            platform = _platform_of(account.scope)
            foreign = platform == "trae" and trae_device_foreign(credential)
            steps.append(
                {
                    "key": "device",
                    "ok": not foreign,
                    "detail": (
                        "设备绑定在另一台设备，需在本机重新登录"
                        if foreign
                        else (
                            "设备绑定在本机" if platform == "trae" else "该平台无设备绑定校验"
                        )
                    ),
                }
            )

            now = self._now()
            expiry = token_expiry(kind, credential) or parse_expiry(
                self._repo.credential_expiries([account.id]).get(account.id)
            )
            if expiry is None:
                steps.append(
                    {
                        "key": "expiry",
                        "ok": True,
                        "detail": "过期时间未知，按 12 小时盲续期节流",
                    }
                )
            elif expiry <= now:
                steps.append(
                    {
                        "key": "expiry",
                        "ok": False,
                        "detail": f"凭据已过期（{_iso(expiry)}）",
                    }
                )
            else:
                steps.append(
                    {
                        "key": "expiry",
                        "ok": True,
                        "detail": f"距到期还有 {_human_delta(expiry - now)}",
                    }
                )

            probe = self._repo.probe_records([account.id]).get(account.id, {})
            failures = int(probe.get("failures") or 0)
            paused = failures >= AUTH_FAILURE_LIMIT
            next_retry = probe.get("nextRetryAt")
            if paused:
                backoff_detail = f"连续 {failures} 次认证失败，自动续期已熔断"
            elif next_retry:
                backoff_detail = f"连续失败 {failures} 次，下次自动重试：{next_retry}"
            elif failures:
                backoff_detail = f"连续失败 {failures} 次，下一次巡检会退避"
            else:
                backoff_detail = "没有退避或熔断"
            steps.append(
                {"key": "backoff", "ok": not paused, "detail": backoff_detail}
            )

            status, verify_detail = self._verify(account, credential)
            steps.append(
                {
                    "key": "verify",
                    "ok": status == RESULT_OK,
                    "detail": verify_detail,
                }
            )
        else:
            status = RESULT_UNSUPPORTED

        conclusion, suggest = _diagnosis_conclusion(steps, status)
        return {"steps": steps, "conclusion": conclusion, "suggest": suggest}

    # ----- 单号处理 -----

    def _lock_for(self, account_id: str) -> threading.Lock:
        with self._locks_guard:
            return self._locks.setdefault(account_id, threading.Lock())

    def _one(self, account: Account, *, mode: str) -> SweepResult:
        # 手动点击与定时任务可能同时命中同一个号：串行化，避免并发刷新把
        # refreshToken 旋转两次（第二次必然用已失效的旧 token）。
        with self._lock_for(account.id):
            try:
                kind, credential = self._repo.credential_record(account.id)
            except (AccountNotFound, ValueError):
                return self._result(
                    account, RESULT_UNSUPPORTED, "凭据不可读取，请重新导入或登录"
                )
            # 过期时间优先取凭据内嵌值，其次用入库时算好的副本：
            # 扫码拿到的 WB 有 expiresAt，Trae 只有 JWT exp，两者都已落库。
            stored = self._repo.credential_expiries([account.id]).get(account.id)
            if mode == MODE_CHECK:
                return self._check(account, kind, credential, stored)
            return self._refresh(
                account, kind, credential, force=mode == MODE_FORCE, stored=stored
            )

    def _refresh(
        self,
        account: Account,
        kind: str,
        credential: dict[str, Any],
        *,
        force: bool,
        stored: str | None = None,
    ) -> SweepResult:
        platform = _platform_of(account.scope)
        expiry = token_expiry(kind, credential) or parse_expiry(stored)
        now = self._now()
        if not force and platform == "workbuddy" and self._reconcile is not None:
            # 客户端优先：WorkBuddy 的 refreshToken 是一次性轮转的 —— 客户端换新一次，
            # 我们手里那份立刻作废，我们再去换就是 invalid_grant（真机：上午刚登录，
            # 下午巡检就整条链断掉）。所以只要现在这份还能用，就绝不主动打续期端点，
            # 换新交给客户端，我们每轮把它的最新会话对账收回来即可。
            try:
                # 对账已在 sweep 入口对整批做过（含两个 scope），这里只读它的结果。
                self.invalidate(account.id)
                current_kind, current = self._repo.credential_record(account.id)
            except Exception:  # noqa: BLE001 - 读不到就按老路走，不阻断巡检
                current_kind, current = kind, credential
            from chaierww.domain.login_health import LOGIN_EXPIRING, LOGIN_VALID

            if _probe_login_state(platform, current) in (LOGIN_VALID, LOGIN_EXPIRING):
                if account.credential_state is not CredentialState.USABLE:
                    self._set_state(account.id, CredentialState.USABLE)
                    self._repo.clear_probe(account.id)
                return self._result(
                    account,
                    RESULT_NOOP,
                    "客户端优先：当前令牌仍可用，不主动续期（避免与客户端互相顶掉）",
                    _iso(expiry),
                )
            kind, credential = current_kind, current
        if not force and account.credential_state is CredentialState.RELOGIN_REQUIRED:
            # 被判「需重新登录」的号也要定期只读复检：上游风控解除或改版修好后，
            # 旧令牌往往还能用。不这样做，这类号会永远停在红卡上等人工扫码。
            self._lift_if_token_still_valid(account, credential)
        if not refreshable(kind, credential):
            detail = (
                "凭据里没有 refreshToken，无法自动续期"
                if credential.get("format") != "raw-file"
                else "凭据信封无法解出 Trae 会话，无法自动续期；请从本机客户端重新导入"
            )
            if expiry is not None and expiry <= now:
                # 已过期又没有续期手段：这个号真的用不了了，如实降级，
                # 不要再在号池里显示「可用」，否则签到/活动会一个个撞 401。
                self._set_state(account.id, CredentialState.RELOGIN_REQUIRED)
                self.invalidate(account.id)
                return self._result(
                    account,
                    RESULT_RELOGIN_REQUIRED,
                    f"凭据已过期且无法自动续期：{detail}",
                    _iso(expiry),
                )
            return self._result(account, RESULT_UNSUPPORTED, detail, _iso(expiry))

        failures = self._probe_failures(account.id)
        if not force and failures >= AUTH_FAILURE_LIMIT:
            # 熔断：已经确认过 N 次认证失败，自动续期不可能自愈。
            # 解封由只读巡检（_check）负责，那里不需要打续期端点。
            self._set_state(account.id, CredentialState.RELOGIN_REQUIRED)
            return self._result(
                account,
                RESULT_RELOGIN_REQUIRED,
                f"连续 {failures} 次认证失败，已暂停自动续期；请重新登录后再试",
                _iso(expiry),
            )
        if not force and failures:
            # 失败退避：第 1 次等 1 小时、第 2 次等 6 小时，避免对死号反复打上游。
            wait = FAILURE_BACKOFF.get(failures)
            last = parse_expiry(self._repo.probe_times([account.id]).get(account.id))
            if wait is not None and last is not None and now - last < wait:
                return self._result(
                    account,
                    RESULT_NOOP,
                    f"上次失败后 {_human_delta(now - last)}，"
                    f"{_human_delta(wait - (now - last))}后再试",
                    _iso(expiry),
                    next_retry_at=_iso(last + wait),
                )
        if not force:
            if expiry is None:
                # 过期时间未知：不猜时间点，但也不能永远跳过。
                # 按 12 小时节流做一次「盲续期」，续期请求本身就是最可靠的探针。
                last = parse_expiry(self._repo.probe_times([account.id]).get(account.id))
                if last is not None and now - last < BLIND_REFRESH_INTERVAL:
                    return self._result(
                        account,
                        RESULT_NOOP,
                        f"过期时间未知，{_human_delta(now - last)}前探测过，"
                        f"{_human_delta(BLIND_REFRESH_INTERVAL - (now - last))}后再试",
                        None,
                    )
            else:
                remaining = expiry - now
                window = _refresh_window(token_lifetime(kind, credential))
                # 已被上游判定失效的号不再看「还有多少天到期」：令牌可能早被服务端吊销，
                # JWT 里的 exp 照样写着几十天后（真机：三个号 exp 还有 25 天，请求全 401）。
                # 这种号要在每轮巡检里都尝试一次续期自救，救不回来才保持需重登。
                stale_session = account.credential_state is CredentialState.RELOGIN_REQUIRED
                if remaining > window and not stale_session:
                    return self._result(
                        account,
                        RESULT_NOOP,
                        f"距到期还有 {_human_delta(remaining)}，"
                        f"{_human_delta(remaining - window)}后再续期",
                        _iso(expiry),
                    )

        refresher = refresher_for(platform)
        if refresher is None:
            return self._result(account, RESULT_UNSUPPORTED, "该平台不支持自动续期", _iso(expiry))

        # 老扫码凭据只有 deviceId、没有设备私钥：续期前先用本机密钥补齐并落库，
        # 否则每次续期都只能靠内存兜底，换进程/换版本后照样 20403。
        repair = getattr(refresher, "repair_device_keys", None)
        if repair is not None:
            try:
                repaired = repair(credential)
            except Exception:  # noqa: BLE001 - 补齐是尽力而为，不能拖垮巡检
                repaired = None
                logger.warning("补齐账号 %s 的设备密钥失败", account.id, exc_info=True)
            if repaired:
                try:
                    self._repo.replace_credential(
                        account.id,
                        credential=repaired,
                        kind=kind,
                        expires_at=expiry_text(kind, repaired),
                    )
                except AccountNotFound:
                    return self._result(account, RESULT_FAILED, "账号已被删除", _iso(expiry))
                self.invalidate(account.id)
                credential = repaired
                logger.info("已用本机设备密钥补齐账号 %s 的续期材料", account.id)

        outcome = refresher.refresh(credential)
        if outcome.status == STATUS_RELOGIN_REQUIRED:
            # 上游改版时，续期端点往往先被 401 挡掉，而旧令牌其实还能读数据。
            # 这里先用同一份旧凭据做只读复检：还能用就说明是「续期通道变了」，
            # 不是号坏了 —— 判死会让整池账号一起变红，还得人工重登。
            from chaierww.domain.login_health import LOGIN_EXPIRING, LOGIN_VALID

            if self._confirm_login(account, credential) in (LOGIN_VALID, LOGIN_EXPIRING):
                logger.warning(
                    "续期被上游拒绝但旧令牌仍有效：%s（%s）", account.id, outcome.detail
                )
                self._note_probe(
                    account.id,
                    STATUS_UNSUPPORTED,
                    detail=f"续期通道被上游拒绝，旧令牌仍可用：{outcome.detail}",
                    error_code=outcome.error_code,
                    next_retry_at=_iso(now + BLIND_REFRESH_INTERVAL),
                )
                return self._result(
                    account,
                    RESULT_UNSUPPORTED,
                    "上游拒绝了续期请求，但旧登录态仍然可用；已按「续期通道变化」保留账号，稍后自动重试",
                    _iso(expiry),
                    error_code=outcome.error_code,
                )
        # transient 也要给出「何时再试」：上游给了 Retry-After 就照它，
        # 否则退回 1 小时，避免下一次巡检立刻再撞同一个错误。
        next_retry_at = None
        if outcome.status == STATUS_TRANSIENT:
            wait = outcome.retry_after if outcome.retry_after else 3600.0
            next_retry_at = _iso(now + timedelta(seconds=float(wait)))
        # 不管结论是什么都记一笔：未知过期的号靠它节流，避免巡检一轮就盲打一次。
        self._note_probe(
            account.id,
            outcome.status,
            failed=outcome.status == STATUS_RELOGIN_REQUIRED,
            detail=outcome.detail,
            error_code=outcome.error_code,
            refreshed=outcome.status == STATUS_REFRESHED,
            next_retry_at=next_retry_at,
        )
        if outcome.status == STATUS_REFRESHED and outcome.credential is not None:
            expires_at = outcome.expires_at or _iso(token_expiry(kind, outcome.credential))
            try:
                self._repo.replace_credential(
                    account.id,
                    credential=outcome.credential,
                    kind=kind,
                    expires_at=expires_at,
                )
            except AccountNotFound:
                return self._result(account, RESULT_FAILED, "账号已被删除", expires_at)
            self._set_state(account.id, CredentialState.USABLE)
            self.invalidate(account.id)
            logger.info("凭据已续期：%s（%s）", account.id, account.display_name)
            # 续期后验活：上游可能返回形状正确但实际已失效的令牌，
            # 只看响应码会把它当成成功，直到下次签到才发现号「又掉了」。
            verify_status, verify_detail = self._verify(account, outcome.credential)
            if verify_status == RESULT_RELOGIN_REQUIRED:
                return self._result(
                    account,
                    RESULT_RELOGIN_REQUIRED,
                    f"续期成功但新令牌验活失败：{verify_detail}",
                    expires_at,
                )
            return self._result(account, RESULT_REFRESHED, "已自动续期", expires_at)

        if outcome.status == STATUS_RELOGIN_REQUIRED:
            self._set_state(account.id, CredentialState.RELOGIN_REQUIRED)
            self.invalidate(account.id)
            logger.info("凭据需重新登录：%s（%s）", account.id, account.display_name)
            return self._result(
                account,
                RESULT_RELOGIN_REQUIRED,
                outcome.detail,
                _iso(expiry),
                error_code=outcome.error_code,
            )

        if outcome.status == STATUS_UNSUPPORTED:
            # 端点不存在 / 响应形状不认识：账号本身没坏，状态不动 ——
            # 但如果凭据已经过期，「没坏」只是理论上还能用，实际已经用不了了。
            if expiry is not None and expiry <= now:
                self._set_state(account.id, CredentialState.RELOGIN_REQUIRED)
                self.invalidate(account.id)
                return self._result(
                    account,
                    RESULT_RELOGIN_REQUIRED,
                    f"凭据已过期且续期未成功：{outcome.detail}",
                    _iso(expiry),
                )
            return self._result(
                account,
                RESULT_UNSUPPORTED,
                outcome.detail,
                _iso(expiry),
                error_code=outcome.error_code,
            )

        # transient：保持原状态，如实报失败。
        return self._result(
            account,
            RESULT_FAILED,
            outcome.detail,
            _iso(expiry),
            error_code=outcome.error_code,
            next_retry_at=next_retry_at,
        )

    def _check(
        self,
        account: Account,
        kind: str,
        credential: dict[str, Any],
        stored: str | None = None,
    ) -> SweepResult:
        cached = self._cached(account.id)
        if cached is not None:
            return cached
        # 熔断后每次只读巡检都顺手试一次自愈：旧令牌还能用就解封，
        # 不用一直挂着等人工点「解除熔断」。
        if self._probe_failures(account.id) >= AUTH_FAILURE_LIMIT:
            self._lift_if_token_still_valid(account, credential)
        status, detail = self._verify(account, credential)
        expiry = _iso(token_expiry(kind, credential) or parse_expiry(stored))
        result = self._result(account, status, detail, expiry)
        with self._cache_lock:
            self._cache[account.id] = (time.monotonic(), result)
        return result

    def _cached(self, account_id: str) -> SweepResult | None:
        if self._cache_ttl <= 0:
            return None
        with self._cache_lock:
            item = self._cache.get(account_id)
            if item is None:
                return None
            stamped, result = item
            if time.monotonic() - stamped > self._cache_ttl:
                self._cache.pop(account_id, None)
                return None
            return result

    def _confirm_login(self, account: Account, credential: dict[str, Any]) -> str:
        """用同一份旧凭据做一次只读复检，只为区分「续期通道变了」和「号真失效」。

        走 `login_health` 的只读探测：网络/5xx/结构变化都返回 ``unknown``，
        只有 401/403 才 ``invalid``。这里不落库、不改状态。
        """
        return _probe_login_state(_platform_of(account.scope), credential)

    def _lift_if_token_still_valid(
        self, account: Account, credential: dict[str, Any]
    ) -> bool:
        """只读复检：旧令牌还能用就清掉失败计数并恢复可用。

        两个入口用它：熔断后的只读巡检（``_check``），以及被判定「需重新登录」
        的号在定时续期轮次里的复检。上游恢复后号能自己站起来，不必等人工操作。
        """
        from chaierww.domain.login_health import LOGIN_EXPIRING, LOGIN_VALID

        state = _probe_login_state(_platform_of(account.scope), credential)
        if state not in (LOGIN_VALID, LOGIN_EXPIRING):
            return False
        self._repo.clear_probe(account.id)
        self._set_state(account.id, CredentialState.USABLE)
        logger.info("只读复检通过，恢复可用：%s", account.id)
        return True

    def verify_after_auth_failure(
        self, account: Account, *, apply: bool = True
    ) -> dict[str, Any]:
        """上游刚返回 401/403 时的复检：先收回客户端新凭据，再用最新凭据只读验活。

        单次 401 不等于号废了 —— 客户端轮换了令牌、边缘节点抖动、WAF 误判都会返回
        401；直接把号标成「需重新登录」，用户看到的是一晚上都红着的掉线卡，而下一轮
        只读巡检又自己恢复。这里先复检再定性：
        ``valid`` / ``expiring`` 保持原状，只有复检也失效才落「需重新登录」。

        ``apply=False`` 时只做只读复检、**不改任何账号状态、不续期**：真机取证过整池
        同时 401（上游对同一出口成批请求的风控），一小时后令牌照样 200 —— 高频的页面
        检测不该有判死权，定性交给低频的凭据巡检。

        返回 ``{"state": ..., "detail": ...}``，state 取登录四态或 ``unreadable``。
        """
        from chaierww.domain.login_health import (
            LOGIN_BLOCKED,
            LOGIN_EXPIRING,
            LOGIN_INVALID,
            LOGIN_VALID,
        )

        if self._reconcile is not None:
            # 客户端会自行轮换 refreshToken：先把它手里那份最新会话收回来，
            # 否则复检用的还是已经作废的旧令牌，怎么查都是 401。
            try:
                self._reconcile([account])
                self.invalidate(account.id)
            except Exception:  # noqa: BLE001 - 对账只是增益，失败不影响复检
                logger.debug("401 后收回客户端凭据失败：%s", account.id, exc_info=True)
        try:
            kind, credential = self._repo.credential_record(account.id)
        except (AccountNotFound, ValueError):
            return {"state": "unreadable", "detail": "凭据不可读取，只能重新登录"}

        state = _probe_login_state(_platform_of(account.scope), credential)
        if state in (LOGIN_VALID, LOGIN_EXPIRING):
            if not apply:
                return {"state": state, "detail": "复检有效，保持可用"}
            self._repo.clear_probe(account.id)
            self._set_state(account.id, CredentialState.USABLE)
            self._repo.set_login_probe(
                account.id, state, "活动请求返回 401，但只读复检有效（按瞬时失败处理）"
            )
            self.invalidate(account.id)
            logger.info("活动 401 后复检有效，保持可用：%s", account.display_name)
            return {"state": state, "detail": "复检有效，保持可用"}
        if not apply:
            if state in (LOGIN_INVALID, LOGIN_BLOCKED):
                logger.info(
                    "活动请求 401 且只读复检失效，但本轮不改凭据状态（交给凭据巡检定性）：%s",
                    account.display_name,
                )
            return {"state": state, "detail": "只读复检未通过，本轮不判死"}
        if state == LOGIN_INVALID and refreshable(kind, credential):
            # 最后一道自救：refreshToken 还活着时，一次强制续期就能把号救回来，
            # 用户不会看到「掉线」。续期失败由 `_refresh` 自己落需重登并记一次失败。
            try:
                stored = self._repo.credential_expiries([account.id]).get(account.id)
                outcome = self._refresh(account, kind, credential, force=True, stored=stored)
            except Exception:  # noqa: BLE001 - 续期异常按未判定处理，交给下一轮巡检
                logger.exception("401 后强制续期异常：%s", account.id)
                outcome = None
            if outcome is not None and outcome.status in (RESULT_REFRESHED, RESULT_OK):
                self._set_state(account.id, CredentialState.USABLE)
                self._repo.set_login_probe(
                    account.id, "valid", "活动请求返回 401 后强制续期成功，已恢复可用"
                )
                self.invalidate(account.id)
                logger.info("活动 401 后强制续期成功，已恢复可用：%s", account.display_name)
                return {"state": "refreshed", "detail": "强制续期成功"}
        if state in (LOGIN_INVALID, LOGIN_BLOCKED):
            self._set_state(account.id, CredentialState.RELOGIN_REQUIRED)
            self._repo.set_login_probe(account.id, state, "活动请求返回 401，只读复检同样失效")
            self.invalidate(account.id)
            return {"state": state, "detail": "复检确认失效"}
        return {"state": state, "detail": "复检未能判定，保持原状态"}

    def _verify(
        self, account: Account, credential: dict[str, Any]
    ) -> tuple[str, str]:
        """打一次只读状态接口。返回 `(结果状态, 说明)`。"""
        platform = _platform_of(account.scope)
        try:
            if platform == "workbuddy":
                token, uid, domain = workbuddy_credentials(credential)
                url = f"{workbuddy_origin(domain)}{WB_CHECKIN_STATUS_PATH}"
                headers = workbuddy_headers(token, uid, domain)
            elif platform == "trae":
                jwt, device_id, host = trae_credentials(credential)
                url = f"{(host or TRAE_ACCOUNT_BASE).rstrip('/')}{TRAE_CHECKIN_STATUS_PATH}"
                headers = trae_headers(jwt, device_id)
            else:
                return RESULT_UNSUPPORTED, "该平台不支持验活"
        except CredentialError as exc:
            # 信封不可解密（WorkBuddy 的 DPAPI 信封）：不是「登录失效」，只是本工具
            # 没法在线验活。如实报「不支持」，**不改状态** —— 这类号在客户端里可能是
            # 完全正常的，擅自标成需重登会让用户白跑一趟。
            return RESULT_UNSUPPORTED, f"该账号无法在线验活：{exc}"

        try:
            with httpx.Client(timeout=TIMEOUT_SECONDS, trust_env=False) as client:
                resp = client.post(url, headers=headers, json={})
        except httpx.HTTPError as exc:
            return RESULT_FAILED, f"验活请求失败：{type(exc).__name__}"

        code = None
        try:
            payload = resp.json()
        except ValueError:
            payload = None
        if isinstance(payload, dict):
            code = payload.get("code")

        if resp.status_code in (401, 403):
            if code == 10085:
                # WAF 指纹拦截：不是令牌失效。
                return RESULT_FAILED, "上游 WAF 拦截（code=10085），本次未判定"
            # 单次 401 不足以判死：活动/签到接口有自己的风控与频控，曾在完全可用的号上
            # 返回 401（同一时刻用同一个号走网关转发是 200）。一次误判就会把好号从号池
            # 摘掉，用户看到的是「明明能用却显示需重新登录」。所以再用**另一个**只读端点
            # （登录态探活：计费摘要 / 权益包）复核一次，两边都说失效才落需重登。
            from chaierww.domain.login_health import (
                LOGIN_BLOCKED,
                LOGIN_EXPIRING,
                LOGIN_INVALID,
                LOGIN_VALID,
            )

            confirm = self._confirm_login(account, credential)
            if confirm in (LOGIN_VALID, LOGIN_EXPIRING):
                self._set_state(account.id, CredentialState.USABLE)
                self.invalidate(account.id)
                return RESULT_OK, "验活接口返回 401，但登录态探测有效（按瞬时失败处理）"
            if confirm in (LOGIN_INVALID, LOGIN_BLOCKED):
                self._set_state(account.id, CredentialState.RELOGIN_REQUIRED)
                self.invalidate(account.id)
                return RESULT_RELOGIN_REQUIRED, "验活接口与登录态探测都返回失效，请重新登录"
            return RESULT_FAILED, "验活接口返回 401，登录态探测未判定，稍后再试"

        if resp.status_code == 200 and (code in (None, 0, 200)):
            self._set_state(account.id, CredentialState.USABLE)
            self.invalidate(account.id)
            return RESULT_OK, "登录态有效"

        return RESULT_FAILED, f"验活未通过（HTTP {resp.status_code}）"

    # ----- 小工具 -----

    def _result(
        self,
        account: Account,
        status: str,
        detail: str,
        expires_at: str | None = None,
        *,
        error_code: str = "",
        next_retry_at: str | None = None,
    ) -> SweepResult:
        return SweepResult(
            account_id=account.id,
            display_name=account.display_name,
            scope=account.scope,
            status=status,
            detail=detail,
            expires_at=expires_at,
            error_code=error_code,
            next_retry_at=next_retry_at,
        )

    def _set_state(self, account_id: str, state: CredentialState) -> None:
        with contextlib.suppress(AccountNotFound):
            self._repo.set_credential_state(account_id, state)

    def _note_probe(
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
        """记录一次续期探测；写失败只降级为日志，不让巡检因此中断。"""
        try:
            self._repo.record_probe(
                account_id,
                status,
                failed=failed,
                detail=detail,
                error_code=error_code,
                refreshed=refreshed,
                next_retry_at=next_retry_at,
            )
        except Exception:  # noqa: BLE001 - 探测时间只是节流信息，写不进去不影响结论
            logger.exception("记录凭据探测时间失败：%s", account_id)

    def _probe_failures(self, account_id: str) -> int:
        try:
            return int(self._repo.probe_failures([account_id]).get(account_id, 0))
        except Exception:  # noqa: BLE001 - 熔断计数读不出来就当作没失败
            logger.exception("读取连续失败次数失败：%s", account_id)
            return 0


def _probe_login_state(platform: str, credential: dict[str, Any]) -> str:
    """只读复检一次登录态；复检本身失败一律 ``unknown``（不下结论）。

    抽成模块级函数是为了可替换：测试不必真的打上游。
    """
    try:
        from chaierww.domain.login_health import probe_login_state
    except Exception:  # noqa: BLE001 - 复检不可用时不下结论
        return "unknown"
    return probe_login_state(platform, credential)


def _human_delta(delta: timedelta) -> str:
    total = int(delta.total_seconds())
    if total >= 86400:
        return f"{total // 86400} 天"
    if total >= 3600:
        return f"{total // 3600} 小时"
    return f"{max(1, total // 60)} 分钟"


def _diagnosis_conclusion(
    steps: list[dict[str, Any]], status: str
) -> tuple[str, str]:
    """把六步结论压成一句「怎么坏的」+ 一句「该怎么办」。"""
    by_key = {str(step.get("key")): step for step in steps}
    if not by_key.get("readable", {}).get("ok", True):
        return "凭据不可读取", "从客户端导入"
    if not by_key.get("device", {}).get("ok", True):
        return "设备绑定在别的机器", "重新登录"
    if status == RESULT_RELOGIN_REQUIRED:
        return "登录态已经失效", "重新登录"
    if status == RESULT_FAILED:
        return "验活暂时未通过（网络或上游波动）", "等待自动续期"
    if status == RESULT_UNSUPPORTED:
        return "该账号无法在线验活", "从客户端导入"
    refresh_ok = by_key.get("refreshable", {}).get("ok", False)
    expired = not by_key.get("expiry", {}).get("ok", True)
    paused = not by_key.get("backoff", {}).get("ok", True)
    if expired and not refresh_ok:
        return "凭据已过期且无法自动续期", "重新登录"
    if expired:
        return "凭据已过期，等待自动续期", "等待自动续期"
    if paused:
        return "自动续期已熔断", "重新登录"
    if not refresh_ok:
        return "凭据可用，但无法自动续期", "从客户端导入"
    return "凭据健康，无需处理", "无需处理"
