"""Trae（国内版）适配器。

Trae 是 VSCode 内核的 IDE，登录态与 WorkBuddy 完全不同：

    <APPDATA>/Trae CN/User/globalStorage/storage.json

是一个 JSON 文件，登录凭据**不在** `state.vscdb`（README 曾据此判断「未开始」），
而在 `storage.json` 里的 `iCubeAuthInfo*` 系列 key：

    iCubeAuthInfo://icube-dc:<uid>   ← 登录凭据信封（DPAPI 加密），<uid> 即账号唯一标识
    iCubeAuthInfo://icube.cloudide   ← 云端 IDE 会话信封
    iCubeAuthInfo://usertag          ← 用户标签信封

这些值都是平台 DPAPI 加密后的信封（形如 `dGMFEAA...` 的 base64），本工具**不解密也不解析**，
与 WorkBuddy 一致：原样保存、原样写回。

与 WorkBuddy 的差异：storage.json 里除了 `iCubeAuthInfo*` 还有大量用户 IDE 设置
（主题、窗口、遥测等）。切换账号时**只替换 `iCubeAuthInfo*` 前缀的 key**，其余设置原样保留，
避免切换账号把用户的界面偏好一并覆盖掉。
"""

from __future__ import annotations

import base64
import contextlib
import json
import os
import shutil
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import psutil

from chaierww.adapters.base import (
    AdapterError,
    ClientProfile,
    Detection,
    ImportedAccount,
    NotInstalled,
    NotLoggedIn,
    PlannedFile,
    PlatformAdapter,
    Slot,
    StateUnreadable,
    SwitchPlan,
    client_file_version,
    sanitize_child_env,
)
from chaierww.domain.compat import ClientProbe, fingerprint_of, structure_paths
from chaierww.domain.trae_crypto import (
    TraeCryptoError,
    device_keypair_from_storage,
    tc_decrypt,
    tc_encrypt,
)

STORAGE_FILENAME = "storage.json"
AUTH_PREFIX = "iCubeAuthInfo"
DC_PREFIX = "iCubeAuthInfo://icube-dc:"
ICUBE_CLOUDIDE_KEY = "iCubeAuthInfo://icube.cloudide"
ICUBE_USERTAG_KEY = "iCubeAuthInfo://usertag"
# 同 WorkBuddy：只按文件名匹配客户端，禁止子串匹配整条路径
# （`~/.trae-cn/...` 这类路径同样含 "trae"，会误杀 IDE 等无关进程）。
# Linux 版客户端二进制没有 .exe 后缀，产品名可能是 `trae-cn` 或 `trae`。
CLIENT_EXE_NAMES = ("trae cn.exe",) if os.name == "nt" else ("trae cn", "trae-cn", "trae")


def _is_client_process(name: str, exe: str) -> bool:
    """判断进程是否为 Trae CN 客户端主程序（含它派生的 Electron 子进程）。"""
    if name in CLIENT_EXE_NAMES:
        return True
    return os.path.basename(exe).lower() in CLIENT_EXE_NAMES


def _appdata() -> Path:
    raw = os.environ.get("APPDATA")
    if not raw:
        raise NotInstalled("未找到 APPDATA 环境变量，无法定位客户端数据目录")
    return Path(raw)


def _config_home() -> Path:
    """Linux 的配置根：XDG_CONFIG_HOME，缺省 ``~/.config``。"""
    raw = os.environ.get("XDG_CONFIG_HOME")
    return Path(raw) if raw else Path.home() / ".config"


#: Linux 上客户端的配置目录名候选：优先国内版，其次国际版命名。
_TRAE_PRODUCT_DIRS = ("Trae CN", "Trae")


@dataclass(frozen=True, slots=True)
class TraePaths:
    state_dir: Path
    storage_file: Path
    app_candidates: tuple[Path, ...]


def default_paths() -> TraePaths:
    if os.name == "nt":
        return _windows_paths()
    return _linux_paths()


def _windows_paths() -> TraePaths:
    state_dir = _appdata() / "Trae CN" / "User" / "globalStorage"
    local_raw = os.environ.get("LOCALAPPDATA")
    local_appdata = Path(local_raw) if local_raw else None
    local_candidate = (
        local_appdata / "Programs" / "Trae CN" / "Trae CN.exe"
        if local_appdata
        else None
    )
    candidates = tuple(
        c
        for c in (
            # 装在非默认位置（比如自选盘符）的用户用这个变量指定，比猜路径可靠。
            Path(os.environ["CHAIERWW_TRAE_APP"])
            if os.environ.get("CHAIERWW_TRAE_APP")
            else None,
            local_candidate,
            Path(os.environ.get("PROGRAMFILES", "C:/Program Files")) / "Trae CN" / "Trae CN.exe",
        )
        if c is not None
    )
    return TraePaths(
        state_dir=state_dir,
        storage_file=state_dir / STORAGE_FILENAME,
        app_candidates=candidates,
    )


def _linux_paths() -> TraePaths:
    """Linux：配置在 ``~/.config/<产品名>/User/globalStorage``，客户端多为 AppImage/deb。

    配置目录名两种叫法都试一遍——客户端是 Electron 应用，Linux 下配置目录名取自
    产品名，国内版与社区版未必一致；哪个目录存在就用哪个，都不存在按国内版建。
    """
    override_dir = os.environ.get("CHAIERWW_TRAE_STATE_DIR")
    if override_dir:
        state_dir = Path(override_dir)
    else:
        base = _config_home()
        state_dir = next(
            (
                base / name / "User" / "globalStorage"
                for name in _TRAE_PRODUCT_DIRS
                if (base / name / "User" / "globalStorage").is_dir()
            ),
            base / _TRAE_PRODUCT_DIRS[0] / "User" / "globalStorage",
        )
    candidates = tuple(
        c
        for c in (
            Path(os.environ["CHAIERWW_TRAE_APP"])
            if os.environ.get("CHAIERWW_TRAE_APP")
            else None,
            # deb 包常见的落点：/usr/bin/trae-cn，或解包到 /opt 下。
            Path("/usr/bin/trae-cn"),
            Path("/usr/bin/trae"),
            Path("/opt/trae-cn/trae-cn"),
            Path("/opt/Trae CN/trae-cn"),
            Path("/opt/trae/trae"),
        )
        if c is not None
    )
    return TraePaths(
        state_dir=state_dir,
        storage_file=state_dir / STORAGE_FILENAME,
        app_candidates=candidates,
    )


def _auth_keys(data: dict) -> dict[str, object]:
    """取出 storage.json 里所有 iCubeAuthInfo 前缀的登录凭据 key。"""
    return {k: v for k, v in data.items() if str(k).startswith(AUTH_PREFIX)}


def _auth_key_shape(data: dict) -> dict[str, object]:
    """登录态 key 的名字与类型（值全部清空）。

    结构指纹只关心「有哪几个登录 key」，不需要把信封内容或设置值带出去。
    """
    return {
        str(key): {} if isinstance(value, dict) else ""
        for key, value in data.items()
        if str(key).startswith(AUTH_PREFIX)
    }


def parse_identity(raw: bytes) -> tuple[str, str, dict[str, str]]:
    """从 storage.json 里取出账号标识与可展示名称。

    账号唯一标识 = ``iCubeAuthInfo://icube.cloudide`` 信封里的 ``userId``（真正的账号 ID）。
    ``iCubeAuthInfo://icube-dc:<deviceId>`` 内嵌的是**设备 ID**（本机客户端固定不变），
    不是账号，不能用它当账号标识，否则「当前登录高亮」与「切换校验」都会错。

    显示名优先取信封 ``account.username``（实测它就是客户端里显示的那个名字）；
    解不出才回退「用户 <userId 后 8 位>」。
    """
    try:
        text = raw.decode("utf-8", "replace")
    except (UnicodeDecodeError, AttributeError) as exc:
        raise StateUnreadable("登录态文件不是有效的 UTF-8，可能已损坏") from exc

    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise StateUnreadable("登录态文件不是有效的 JSON，可能已损坏") from exc

    if not isinstance(data, dict):
        raise StateUnreadable("登录态文件结构异常")

    # 真正账号 ID 在 cloudide 信封里；解不出则回退设备 ID（保证「已登录」判定不误判）。
    external_id = _cloudide_user_id(data)

    if not external_id:
        raise NotLoggedIn("客户端当前未登录，请先在客户端登录后再导入")

    return external_id, *_identity_labels(data, external_id)


def _identity_labels(data: dict, external_id: str) -> tuple[str, dict[str, str]]:
    """显示名 + 可落库的凭据元信息（``uid`` / ``expiresAt``）。

    显示名优先取信封 ``account.username`` —— 实测它就是客户端里显示的那个名字；
    解不出才回退「用户 <userId 后 8 位>」（与客户端不是同一串数字，但比空白强）。
    ``expiresAt`` 只在信封里能读出合法时间时才带，读不出就不带 —— 不猜。
    """
    detail = {"uid": external_id}
    expires_at = _cloudide_expiry(data)
    if expires_at:
        detail["expiresAt"] = expires_at
    return _cloudide_username(data) or f"用户 {external_id[-8:]}", detail


def _cloudide_payload(data: dict) -> dict | None:
    """解密 cloudide 信封。信封形态变化/损坏时返回 None，由调用方决定回退。"""
    envelope = data.get(ICUBE_CLOUDIDE_KEY)
    if not isinstance(envelope, str) or not envelope:
        return None
    try:
        info = json.loads(tc_decrypt(envelope))
    except (TraeCryptoError, json.JSONDecodeError, ValueError):
        return None
    return info if isinstance(info, dict) else None


def _cloudide_username(data: dict) -> str | None:
    """cloudide 信封里的 ``account.username``（客户端展示名）。"""
    info = _cloudide_payload(data) or {}
    account = info.get("account")
    name = account.get("username") if isinstance(account, dict) else None
    if isinstance(name, str) and name.strip():
        return name.strip()
    return None


def _cloudide_avatar(data: dict) -> str | None:
    """cloudide 信封里的 ``account.avatar_url``；只收 http(s) 地址。

    头像只是展示用的增益：字段缺失、格式不对就返回 None，由号池退回首字母头像。
    """
    info = _cloudide_payload(data) or {}
    account = info.get("account")
    if not isinstance(account, dict):
        return None
    for key in ("avatar_url", "avatarUrl", "avatar"):
        value = account.get(key)
        if isinstance(value, str) and value.strip().lower().startswith(
            ("http://", "https://")
        ):
            return value.strip()
    return None


def _cloudide_expiry(data: dict) -> str | None:
    """cloudide 信封里的 ``expiredAt``（access token 到期，UTC ISO）。

    只认带时区的 ISO 字符串；形态不符就返回 None —— 不把无从验证的字符串写进库里。
    """
    info = _cloudide_payload(data)
    if info is None:
        return None
    raw = info.get("expiredAt")
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        moment = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        return None
    return moment.astimezone(UTC).replace(microsecond=0).isoformat()


def _as_id(value: object) -> str | None:
    """把信封里的 ID 字段规整成字符串；空值 / 非 ID 类型返回 None。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _cloudide_business_uid(info: dict) -> str | None:
    """cloudide 信封里的账号 ID。

    账号合并（``uidFusionInfo``）期间，``userId`` 可能被上游换成融合后的新 ID，
    而 ``businessUid`` 仍是号池一直在用的业务账号 ID。优先取 businessUid，
    避免账号合并后同一个号在号池里变成两个、或者切换校验突然对不上。
    """
    fusion = info.get("uidFusionInfo")
    if isinstance(fusion, dict):
        business = _as_id(fusion.get("businessUid"))
        if business:
            return business
    return _as_id(info.get("userId"))


def _cloudide_uid_aliases(info: dict) -> set[str]:
    """同一个账号在账号合并期间可能出现的全部 ID（userId + 融合信息里的新旧 ID）。"""
    aliases: set[str] = set()
    uid = _as_id(info.get("userId"))
    if uid:
        aliases.add(uid)
    fusion = info.get("uidFusionInfo")
    if isinstance(fusion, dict):
        for key in ("businessUid", "oldUid", "newUid"):
            text = _as_id(fusion.get(key))
            if text:
                aliases.add(text)
    return aliases


def _cloudide_user_id(data: dict) -> str | None:
    """从 storage.json 里解出 cloudide 信封的账号 ID（账号合并时取 businessUid）。

    解密失败（信封形态变化/损坏）时返回 ``None``，由调用方决定是否回退设备 ID。
    """
    info = _cloudide_payload(data)
    if info is None:
        return None
    return _cloudide_business_uid(info)


def _storage_aliases(data: dict) -> tuple[str, ...]:
    """这次导入涉及的全部账号标识（账号融合前后的新旧 uid）。

    交给号池做认亲用：同一个号融合后 ``userId`` 变了，只按一个 ID 去重会多出一条。
    """
    info = _cloudide_payload(data)
    return tuple(sorted(_cloudide_uid_aliases(info))) if info else ()


def _device_id_from(data: dict) -> str | None:
    """从 ``iCubeAuthInfo://icube-dc:<deviceId>`` key 名解析设备 ID。"""
    for key in data:
        if str(key).startswith(DC_PREFIX):
            return str(key)[len(DC_PREFIX):]
    return None


def _jwt_times(token: str) -> tuple[int | None, int | None]:
    """从 JWT payload 里解出 ``(exp, iat)``（epoch 秒）。解析失败返回 ``(None, None)``。"""
    try:
        parts = token.split(".")
        if len(parts) < 2:
            return None, None
        payload = parts[1]
        payload += "=" * (-len(payload) % 4)
        obj = json.loads(base64.urlsafe_b64decode(payload))
        exp = obj.get("exp")
        iat = obj.get("iat")
        return (
            int(exp) if isinstance(exp, (int, float)) else None,
            int(iat) if isinstance(iat, (int, float)) else None,
        )
    except (ValueError, json.JSONDecodeError, base64.binascii.Error):  # type: ignore[attr-defined]
        return None, None


def _iso_ms(epoch_seconds: int) -> str:
    """epoch 秒 → ISO 8601 毫秒时间（UTC，含毫秒，与真机信封格式一致）。"""
    return (
        datetime.fromtimestamp(epoch_seconds, tz=UTC)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _build_account_obj(account: dict, display_name: str) -> dict:
    """从凭据构造 cloudide 信封里的 ``account`` 段（profile 快照）。

    扫码/老项目凭据里没有完整 profile（JWT 里只有 id/source/tenant），
    这里填最小可用值：username 用 displayName 兜底，其余留空，
    客户端启动后自会拉取/刷新真实 profile。
    """
    username = str(account.get("username") or account.get("name") or display_name).strip()
    return {
        "username": username,
        "iss": "",
        "iat": 0,
        "organization": "",
        "work_country": "",
        "email": str(account.get("email") or "").strip(),
        "avatar_url": str(account.get("avatarUrl") or account.get("avatar_url") or "").strip(),
        "description": "",
        "scope": "marscode",
        "loginScope": "trae",
        "nonPlainTextMobile": "",
        "storeCountryCode": "",
        "storeCountrySrc": "",
        "storeRegion": "CN",
        "userTag": "cn",
        "migrateToSG": False,
    }


class TraeAdapter:
    scope = "trae-cn"

    def __init__(self, paths: TraePaths | None = None) -> None:
        self._paths = paths or default_paths()

    # ---------- 多程序位 ----------

    def slots(self) -> tuple[Slot, ...]:
        """Trae 国内版只有一个程序位（IDE），它就是我们换根的位置。"""
        return (
            Slot(
                key="ide",
                label="Trae IDE",
                writable=True,
                installed=self.app_path() is not None or self._paths.storage_file.exists(),
                state_file=self._paths.storage_file,
                app_path=self.app_path(),
            ),
        )

    def slot_adapter(self, slot: str) -> PlatformAdapter:
        matched = next((item for item in self.slots() if item.key == slot), None)
        if matched is None:
            raise AdapterError(f"未知程序位：{slot}")
        if not matched.writable:
            raise AdapterError(f"程序位「{matched.label}」{matched.reason or '暂不支持写入'}")
        return self

    # ---------- 探测 ----------

    def state_dir(self) -> Path:
        return self._paths.state_dir

    def confirm_client_account(self, external_id: str, timeout: float = 15.0) -> tuple[bool, str]:
        """启动客户端后回读它认到的账号，确认切换真的被客户端接受。

        与 WorkBuddy 同一套口径：读不到目标账号就说「未确认」，
        不因为回读自己的写入成功就宣称切换完成。
        """
        deadline = time.monotonic() + timeout
        while True:
            with contextlib.suppress(Exception):
                result = self.detect()
                if result.running and result.current_external_id == external_id:
                    return True, "客户端已启动并认到了目标账号"
            if time.monotonic() >= deadline:
                break
            time.sleep(0.5)
        return False, (
            f"客户端已启动，但 {int(timeout)} 秒内没有认到目标账号。"
            "如果客户端里显示的还是原账号，说明它读的不是本工具写入的登录态："
            "到「设置 → 环境」核对目录后反馈"
        )

    # ---------- 上游兼容雷达（只读，不含任何凭据值） ----------

    def probe_client(self) -> ClientProbe:
        """读客户端版本与**登录态**的结构指纹。

        storage.json 里绝大多数是 IDE 设置（窗口、工作区、活动弹窗计数），它们随
        日常使用不断变化，却与登录态无关；算进指纹只会把「结构未变」刷成假报警
        （实测 2.3.60198：多开一个窗口、多看一次活动弹窗就多出几条路径）。
        因此只取两层：``iCubeAuthInfo*`` 这几个 key 的名字（含设备身份 key）与
        解密后的信封结构 —— 上游改登录字段、增删登录 key 仍然会变，用户多开窗口
        则不会。值仍然一律不参与。
        """
        storage = self._paths.storage_file
        missing: list[str] = []
        detail = ""
        document: object = None
        if not storage.parent.is_dir():
            missing.append(str(storage.parent))
        if not storage.is_file():
            missing.append(str(storage))
        else:
            try:
                document = json.loads(storage.read_bytes().decode("utf-8", "replace"))
            except OSError as exc:
                detail = f"登录态文件暂时不可读（{exc.strerror or exc}）"
            except json.JSONDecodeError:
                detail = "登录态文件不是有效 JSON，客户端可能正在写入"
        fingerprint = ""
        paths: tuple[str, ...] = ()
        if isinstance(document, dict):
            auth = _cloudide_payload(document)
            if auth is None:
                # 外层能读但登录信封解不开：客户端可能正在写入，也可能上游改了信封格式。
                # 本次不计入指纹（避免写入瞬间被当成“新结构”），只把情况挂到 detail 上。
                detail = detail or "登录信封暂时读不出，本次不计入结构指纹"
            else:
                # 只算登录态这一层：登录 key 的名字 + 解密后的信封结构。
                # （信封内部例如账号合并的 uidFusionInfo 变化仍然能被发现。）
                composite = {"stateKeys": _auth_key_shape(document), "auth": auth}
                fingerprint = fingerprint_of(composite)
                paths = tuple(structure_paths(composite))
        return ClientProbe(
            platform="trae",
            scope=self.scope,
            client_version=client_file_version(self.app_path()),
            fingerprint=fingerprint,
            state_paths_ok=not missing,
            missing_paths=tuple(missing),
            detail=detail,
            paths=paths,
        )

    def app_path(self) -> Path | None:
        for candidate in self._paths.app_candidates:
            if candidate.is_file():
                return candidate
        return None

    def is_running(self) -> bool:
        for proc in psutil.process_iter(["name", "exe"]):
            try:
                name = (proc.info.get("name") or "").lower()
                exe = (proc.info.get("exe") or "").lower()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
            if _is_client_process(name, exe):
                return True
        return False

    def matches_process(self, name: str, exe: str) -> bool:
        return _is_client_process(name.lower(), exe.lower())

    def detect(self) -> Detection:
        app = self.app_path()
        storage = self._paths.storage_file
        running = self.is_running()

        if app is None and not storage.exists():
            return Detection(
                installed=False,
                running=False,
                logged_in=False,
                state_dir=None,
                app_path=None,
                message="未找到 Trae 客户端，请先安装或手动指定安装路径",
            )

        logged_in = False
        current_external_id: str | None = None
        message = ""
        if storage.exists():
            try:
                current_external_id, _, _ = parse_identity(storage.read_bytes())
                logged_in = True
            except NotLoggedIn:
                message = "客户端当前未登录"
            except StateUnreadable as exc:
                message = str(exc)
            except OSError as exc:
                # 客户端运行中可能锁住 storage.json；检测是只读探针，不该整体失败。
                message = (
                    f"登录态文件暂时不可读（{exc.strerror or exc}）；"
                    "客户端正在运行时属正常，退出客户端后可导入"
                )
        else:
            message = "登录态文件不存在"

        return Detection(
            installed=True,
            running=running,
            logged_in=logged_in,
            state_dir=self._paths.state_dir,
            app_path=app,
            message=message,
            current_external_id=current_external_id,
        )

    # ---------- 导入 ----------

    def import_current(self) -> ImportedAccount:
        storage = self._paths.storage_file
        if not storage.is_file():
            if self.app_path() is None:
                raise NotInstalled("未找到客户端，请先安装并登录")
            raise NotLoggedIn("未找到登录态文件，请先在客户端登录")

        try:
            raw = storage.read_bytes()
        except OSError as exc:
            raise StateUnreadable(f"无法读取登录态文件：{exc.strerror or exc}") from exc

        external_id, display_name, detail = parse_identity(raw)

        # 只保存 iCubeAuthInfo* 凭据 key，不把用户 IDE 设置混进凭据。
        try:
            data = json.loads(raw.decode("utf-8", "replace"))
        except json.JSONDecodeError as exc:
            raise StateUnreadable("登录态文件不是有效的 JSON") from exc
        auth_blob = json.dumps(_auth_keys(data), ensure_ascii=False).encode("utf-8")

        return ImportedAccount(
            external_id=external_id,
            display_name=display_name,
            payload=auth_blob,
            detail=detail,
            aliases=_storage_aliases(data),
        )

    def profile_current(self) -> ClientProfile | None:
        """本机 storage.json 里的资料快照（昵称 / 头像），不碰凭据。

        号池刷新用：客户端里改了昵称或换了头像，这里能跟上，不必重新导入。
        未登录、文件被占用、信封解不开时一律返回 ``None`` —— 资料对账失败不该
        影响余额和登录态的刷新，更不该把已经记下的名字清空。
        """
        storage = self._paths.storage_file
        if not storage.is_file():
            return None
        try:
            raw = storage.read_bytes()
        except OSError:
            return None
        try:
            external_id, _, _ = parse_identity(raw)
        except AdapterError:
            return None
        try:
            parsed = json.loads(raw.decode("utf-8", "replace").lstrip("\ufeff"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            parsed = {}
        data = parsed if isinstance(parsed, dict) else {}
        return ClientProfile(
            external_id=external_id,
            display_name=_cloudide_username(data) or "",
            avatar_url=_cloudide_avatar(data) or "",
            aliases=_storage_aliases(data),
        )

    def import_json(self, raw: bytes) -> ImportedAccount:
        """JSON 粘贴导入。两种内容都收：

        1. 只含 `iCubeAuthInfo*` 凭据 key 的 JSON（本工具导出的格式）；
        2. 整份 storage.json（iCubeAuthInfo 与 IDE 设置混在一起）。

        无论哪种，凭据只取 `iCubeAuthInfo*` key，其余一律不保存。
        """
        try:
            data = json.loads(raw.decode("utf-8", "replace"))
        except json.JSONDecodeError as exc:
            raise StateUnreadable("内容不是有效的 JSON") from exc
        if not isinstance(data, dict):
            raise StateUnreadable("内容结构异常")

        external_id = _cloudide_user_id(data)
        if not external_id:
            # 回退：老版本导出的凭据只有 icube-dc（设备 ID）没有 cloudide，仍要能识别。
            external_id = _device_id_from(data)
        if not external_id:
            raise NotLoggedIn("内容里没有 Trae 登录凭据（缺少 iCubeAuthInfo 键）")

        auth_blob = json.dumps(_auth_keys(data), ensure_ascii=False).encode("utf-8")
        display_name, detail = _identity_labels(data, external_id)
        return ImportedAccount(
            external_id=external_id,
            display_name=display_name,
            payload=auth_blob,
            detail=detail,
            aliases=_storage_aliases(data),
        )

    # ---------- 切号前回写最新凭据 ----------

    def aliases_from_credential(self, credential: dict) -> tuple[str, ...]:
        """从已落库的凭据里解出这个号可能用过的全部标识（导入导出包时认亲用）。

        凭据是 ``raw-file``（iCubeAuthInfo* 原文的 base64），只有解出 cloudide 信封
        才能知道账号融合前后的新旧 uid；信封解不开就当作没有别名，不猜。
        """
        if credential.get("format") != "raw-file":
            return ()
        raw = credential.get("data")
        if not isinstance(raw, str):
            return ()
        try:
            data = json.loads(base64.b64decode(raw).decode("utf-8", "replace"))
        except (ValueError, json.JSONDecodeError):
            return ()
        return _storage_aliases(data) if isinstance(data, dict) else ()

    def sync_oauth_credential(
        self, expected_external_id: str, current: dict
    ) -> dict | None:
        """把客户端里的最新会话合并进 ``oauth-token`` 凭据。

        客户端会自行续期并轮换 refreshToken，号池里那份过期后就与上游脱节；
        只读 ``storage.json``（不写客户端），把 cloudide 会话与**设备密钥对**
        一并收进凭据 —— 设备私钥是 Trae 续期通过 ``DeviceProof`` 校验的前提，
        缺了它号池只能重新扫码。

        返回合并后的新凭据；账号不匹配 / 读不到 / 无变化时返回 ``None``。
        """
        try:
            data = self._read_storage()
        except (OSError, AdapterError):
            return None
        info = _cloudide_payload(data)
        if not info:
            return None
        # 账号合并期间同一个号会有多个 uid；只要其中一个对上号池里的标识就认。
        if expected_external_id not in _cloudide_uid_aliases(info):
            return None
        token = str(info.get("token") or "").strip()
        if not token:
            return None

        merged = dict(current)
        merged["format"] = "oauth-token"
        merged["accessToken"] = token
        merged.pop("access_token", None)
        refresh_token = str(info.get("refreshToken") or "").strip()
        if refresh_token:
            merged["refreshToken"] = refresh_token
            merged.pop("refresh_token", None)
        expires = _cloudide_expiry(data)
        if expires:
            merged["expiresAt"] = expires
        host = str(info.get("host") or "").strip()
        if host:
            merged["host"] = host
        # 沿用号池里的标识写回（切号校验也按它比对）。
        # 不能直接抄信封里的 userId：账号合并时它可能已经换成融合后的新 ID，
        # 抄过来会让 verify_switch 认不出目标账号。
        merged["uid"] = expected_external_id

        device_id = _device_id_from(data)
        if device_id:
            merged["deviceId"] = device_id
        try:
            keys = device_keypair_from_storage(data)
        except TraeCryptoError:
            keys = None
        if keys is not None and (not device_id or keys.device_id == device_id):
            merged["devicePrivateKey"] = keys.private_key_pem
            merged["devicePublicKey"] = keys.public_key_pem
            if keys.machine_id:
                merged["deviceMachineId"] = keys.machine_id

        changed = (
            "accessToken",
            "refreshToken",
            "expiresAt",
            "host",
            "uid",
            "deviceId",
            "devicePrivateKey",
            "devicePublicKey",
            "deviceMachineId",
        )
        if all(merged.get(key) == current.get(key) for key in changed):
            return None
        return merged

    # ---------- 扫码登录辅助 ----------

    def read_storage_json(self) -> dict:
        """读取 storage.json 并解析成对象（供 OAuth 扫码登录取设备身份）。

        文件不存在或损坏时抛出 AdapterError 系异常，由上层转成可读错误。
        """
        storage = self._paths.storage_file
        if not storage.is_file():
            if self.app_path() is None:
                raise NotInstalled("未找到客户端，请先安装并启动一次 Trae")
            raise NotLoggedIn("未找到登录态文件，请先启动一次 Trae 客户端")
        try:
            raw = storage.read_bytes()
            data = json.loads(raw.decode("utf-8", "replace"))
        except (OSError, json.JSONDecodeError) as exc:
            raise StateUnreadable(f"无法读取登录态文件：{exc}") from exc
        if not isinstance(data, dict):
            raise StateUnreadable("登录态文件结构异常")
        return data

    # ---------- 切换 ----------

    def _read_storage(self) -> dict:
        if not self._paths.storage_file.exists():
            return {}
        raw = self._paths.storage_file.read_bytes()
        try:
            return json.loads(raw.decode("utf-8", "replace"))
        except json.JSONDecodeError as exc:
            raise StateUnreadable("登录态文件不是有效的 JSON，可能已损坏") from exc

    def _write_storage(self, data: dict) -> None:
        target = self._paths.storage_file
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".chaierww.tmp")
        blob = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
        try:
            with open(tmp, "wb") as handle:
                handle.write(blob)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, target)
        except PermissionError as exc:
            raise StateUnreadable(
                "客户端正在运行，登录态文件被占用，无法切换。请先退出客户端再重试"
            ) from exc
        finally:
            with contextlib.suppress(OSError):
                if tmp.exists():
                    tmp.unlink()

    def plan_switch(self, payload: bytes) -> SwitchPlan:
        storage = self._paths.storage_file
        warnings: list[str] = []

        files = (
            PlannedFile(
                path=storage,
                action="override" if storage.exists() else "create",
                size=storage.stat().st_size if storage.exists() else 0,
                note="仅替换其中的 iCubeAuthInfo 登录凭据，其余设置保留",
            ),
        )
        if not storage.parent.exists():
            warnings.append(f"目录不存在，将创建：{storage.parent}")

        return SwitchPlan(
            files=files,
            requires_app_exit=self.is_running(),
            warnings=tuple(warnings),
        )

    def apply_switch(self, payload: bytes) -> None:
        try:
            incoming = json.loads(payload.decode("utf-8", "replace"))
        except json.JSONDecodeError as exc:
            raise StateUnreadable("目标账号的登录凭据损坏，请重新导入") from exc

        data = self._read_storage()
        # 清除旧的 iCubeAuthInfo key，写入目标账号的凭据 key。
        for key in list(data):
            if str(key).startswith(AUTH_PREFIX):
                del data[key]
        data.update(incoming)
        self._write_storage(data)

    def verify_incoming(self, payload: bytes, expected_external_id: str) -> bool:
        """写入前校验目标凭据的账号标识是否与账号记录的 externalId 一致。

        历史遗留的坏账号可能把「设备 ID」（icube-dc）误当成账号 ID 存进 externalId，
        而凭据里真正的账号 ID 在 cloudide 信封里。若不一致，切换后校验必然失败，
        与其写入后再回滚，不如在写入前就拦下，给出明确提示。
        """
        try:
            incoming = json.loads(payload.decode("utf-8", "replace"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            return True  # 交给 apply_switch 报「凭据损坏」
        if not isinstance(incoming, dict):
            return True
        # 从目标凭据里解出真正的账号 ID（cloudide 优先，回退 icube-dc 设备 ID）。
        info = _cloudide_payload(incoming)
        if info is not None:
            aliases = _cloudide_uid_aliases(info)
            if aliases:
                # 账号合并期间新旧 uid 并存，命中任意一个都算同一个号。
                return expected_external_id in aliases
        actual = _device_id_from(incoming)
        if not actual:
            return True
        return actual == expected_external_id

    def verify_switch(self, expected_external_id: str) -> bool:
        try:
            data = self._read_storage()
        except (OSError, AdapterError):
            return False
        info = _cloudide_payload(data)
        if info is None:
            return False
        return expected_external_id in _cloudide_uid_aliases(info)

    # ---------- token 凭据切换（扫码/老项目导入的明文账号） ----------

    def plan_token_switch(self, account: dict) -> SwitchPlan:
        """Trae 明文 token 账号切换预演。

        明文 JWT 可以反向构造成客户端能认的 ``iCubeAuthInfo://icube.cloudide`` tc 信封
        （pepper 是公开常量表，``tc_encrypt`` 与 ``tc_decrypt`` 对称），所以**支持**切换。
        与文件切换一样只替换 ``iCubeAuthInfo*`` key，其余 IDE 设置保留。
        """
        storage = self._paths.storage_file
        warnings: list[str] = []
        files = (
            PlannedFile(
                path=storage,
                action="override" if storage.exists() else "create",
                size=storage.stat().st_size if storage.exists() else 0,
                note="用明文 token 重构 iCubeAuthInfo 登录凭据，其余设置保留",
            ),
        )
        if not storage.parent.exists():
            warnings.append(f"目录不存在，将创建：{storage.parent}")
        return SwitchPlan(
            files=files,
            requires_app_exit=self.is_running(),
            warnings=tuple(warnings),
        )

    def apply_token_switch(self, account: dict) -> None:
        """把明文 token 账号写回客户端登录态（真正的 Trae token 切换）。

        关键：``iCubeAuthInfo://icube-dc:<deviceId>`` 是**设备身份**（本机固定），
        切换账号不改设备，所以该 key 原样保留；只把 ``iCubeAuthInfo://icube.cloudide``
        换成目标账号的 token/refreshToken/userId/account，并更新 usertag。
        """
        token = str(account.get("accessToken") or "").strip()
        if not token:
            raise AdapterError("该账号缺少 accessToken，无法切换")
        # 凭据里的 accessToken 可能带「Cloud-IDE-JWT 」前缀，信封里要裸 JWT。
        if token.startswith("Cloud-IDE-JWT "):
            token = token[len("Cloud-IDE-JWT "):]
        refresh_token = str(account.get("refreshToken") or "").strip()
        uid = str(account.get("uid") or "").strip()
        host = str(account.get("host") or "https://api.trae.cn").strip().rstrip("/")
        display_name = str(account.get("displayName") or "").strip() or f"账号{uid[-6:]}"

        if not uid:
            raise AdapterError("该账号缺少 UserID，无法切换")

        exp, iat = _jwt_times(token)
        cloudide = {
            "token": token,
            "refreshToken": refresh_token,
            "expiredAt": _iso_ms(exp) if exp else "",
            "refreshExpiredAt": _iso_ms(iat + 180 * 86400) if iat else "",
            "tokenReleaseAt": _iso_ms(iat) if iat else "",
            "userId": uid,
            "host": host,
            "userRegion": {"region": "CN", "_aiRegion": "CN"},
            "account": _build_account_obj(account, display_name),
        }

        data = self._read_storage()
        # 保留 icube-dc 设备身份 key，只替换 cloudide 与 usertag。
        for key in list(data):
            if str(key).startswith(DC_PREFIX):
                continue
            if str(key) == ICUBE_CLOUDIDE_KEY or str(key) == ICUBE_USERTAG_KEY:
                del data[key]

        data[ICUBE_CLOUDIDE_KEY] = tc_encrypt(json.dumps(cloudide, ensure_ascii=False))

        # usertag：历史登录过的 userId → region 映射，加入/更新目标账号。
        usertag: dict[str, str] = {}
        raw_tag = self._read_usertag()
        if isinstance(raw_tag, dict):
            usertag = {str(k): str(v) for k, v in raw_tag.items()}
        usertag[uid] = "cn"
        data[ICUBE_USERTAG_KEY] = tc_encrypt(json.dumps(usertag, ensure_ascii=False))

        self._write_storage(data)

    def _read_usertag(self) -> dict | None:
        """读当前 storage.json 里的 usertag 明文（解密），失败返回 None。"""
        data = self._read_storage()
        envelope = data.get(ICUBE_USERTAG_KEY)
        if not isinstance(envelope, str) or not envelope:
            return None
        try:
            obj = json.loads(tc_decrypt(envelope))
        except (TraeCryptoError, json.JSONDecodeError, ValueError):
            return None
        return obj if isinstance(obj, dict) else None

    def launch(self) -> bool:
        app = self.app_path()
        if app is None:
            return False
        try:
            # 关键：用 ShellExecute（`os.startfile`）而非 `subprocess.Popen` 启动目标客户端。
            #
            # 真机排障结论：从 WorkBuddy 派生的进程用 `Popen`（哪怕清了环境变量、甚至
            # 最小干净环境）启动 Trae，渲染进程必崩（renderer gone, code -2147483645 =
            # 0x80000003 STATUS_BREAKPOINT），主进程随后退出，表现为「切号后拉不起来」。
            # 而用户双击（ShellExecute）同一 exe 却完全正常。差异不在环境变量，而在
            # `Popen` 的进程创建方式本身（句柄继承 / 创建标志让 Chromium 渲染进程初始化
            # 失败）。`os.startfile` 走 Windows ShellExecute，与双击等价，能稳定拉起。
            if os.name == "nt":
                os.startfile(str(app))  # type: ignore[attr-defined]
            else:
                import subprocess

                env = sanitize_child_env(os.environ)
                subprocess.Popen(
                    [str(app)],
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
        except OSError:
            return False
        return True

    def terminate(self) -> bool:
        """退出正在运行的 Trae 进程。切换账号后必须重启才能让客户端重新加载登录态。"""
        killed = False
        for proc in psutil.process_iter(["name", "exe"]):
            try:
                name = (proc.info.get("name") or "").lower()
                exe = (proc.info.get("exe") or "").lower()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
            if _is_client_process(name, exe):
                try:
                    proc.terminate()
                    killed = True
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    continue
        return killed

    def wait_exit(self, timeout: float = 5.0) -> bool:
        """等待 Trae 进程退出（terminate 后进程不会立刻消失）。"""
        import time

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not self.is_running():
                return True
            time.sleep(0.2)
        return not self.is_running()

    def snapshot_root(self) -> Path:
        """备份范围 = 整个 globalStorage 目录（含 state.vscdb 与 storage.json）。"""
        return self._paths.state_dir

    def restore_from(self, source_dir: Path) -> None:
        """用备份目录精确还原 globalStorage 目录。"""
        target = self._paths.state_dir
        target.mkdir(parents=True, exist_ok=True)
        staging = target / ".chaierww-restore-old"
        if staging.exists():
            shutil.rmtree(staging)
        staging.mkdir()

        for item in list(target.iterdir()):
            if item.name == staging.name:
                continue
            if item.is_file():
                shutil.move(str(item), str(staging / item.name))

        for item in source_dir.iterdir():
            # 备份清单是备份自己的元数据，不属于客户端目录。
            if item.is_file() and item.name != "manifest.json":
                shutil.copy2(item, target / item.name)
