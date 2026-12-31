"""远程同步的密码学：一把配对密钥，派生出「加密钥」和「签名钥」两把子钥。

## 为什么是一把密钥派生出两把

配对时只交换一次密钥，两端各自 :func:`hkdf` 派生：

- ``enc``：AES-256-GCM，加密载荷本体；
- ``sig``：HMAC-SHA256，签「时间戳 + 请求体」，挡住中间人伪造与跨请求重放。

用 HKDF 而不是直接复用同一把 key：加密与签名共用密钥在密码学上是已知的坏做法
（不同原语的密钥应互相独立）。派生输入的盐是固定串，它不是秘密，只用来把本协议
的派生与其它程序的派生区分开。

## 重放怎么挡

两道，任意一道单独都够：

1. 签名里带时间戳，超出 :data:`MAX_CLOCK_SKEW` 直接拒；
2. 载荷自己带单调递增的 ``seq``，接收方只接受比已应用 ``seq`` 更大的那条 ——
   把抓到的旧报文原样重发，签名能过（时间窗内），``seq`` 会把它挡在门外，
   且**不会产生任何副作用**（幂等）。

所以不需要额外的 nonce 缓存表：``seq`` 本身就是去重键。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from hashlib import sha256
from hmac import compare_digest
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

#: 协议版本。改载荷结构 / 派生方式必须升它，否则老对端会解出新结构。
PROTOCOL_VERSION = 1
#: 配对码前缀：让「复制的是什么」在文本框里一眼可辨，也挡住误粘贴。
PAIR_CODE_PREFIX = "crp1."
#: 密钥长度：32 字节（AES-256 与 HMAC-SHA256 都够）。
KEY_BYTES = 32
#: GCM 推荐 nonce 长度。
NONCE_BYTES = 12
#: 允许的对端时钟偏差（秒）。两端都在自己机器上，一分钟偏差已很宽松。
MAX_CLOCK_SKEW = 300

_KDF_SALT = b"chaierww/remote/v1"
_ENC_INFO = b"enc"
_SIG_INFO = b"sig"


class RemoteCryptoError(RuntimeError):
    """加解密 / 签名校验失败。消息面向用户，可直接展示。"""


def new_pair_key() -> str:
    """生成一把配对密钥（43 字符的 urlsafe base64，约 256 bit 熵）。"""
    return secrets.token_urlsafe(KEY_BYTES)


def fingerprint_of(key: str) -> str:
    """密钥指纹：用来在两端互相指认，**不可反推密钥**，可以放进日志与界面。"""
    return sha256(key.encode("utf-8")).hexdigest()[:16]


def _derive(key: str, info: bytes) -> bytes:
    if not key or len(key) < 32:
        raise RemoteCryptoError("配对密钥无效，请重新配对")
    return HKDF(
        algorithm=hashes.SHA256(), length=32, salt=_KDF_SALT, info=info
    ).derive(key.encode("utf-8"))


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _unb64(text: str) -> bytes:
    try:
        return base64.b64decode(text, validate=True)
    except (ValueError, TypeError) as exc:
        raise RemoteCryptoError("同步载荷编码损坏") from exc


def _aad(version: int, seq: int, kind: str) -> bytes:
    """附加认证数据：把「这是第几条、什么类型」钉进密文，改一个字节就解不开。"""
    return f"v{version}\n{seq}\n{kind}".encode()


def seal_payload(key: str, *, seq: int, kind: str, payload: dict[str, Any]) -> dict[str, Any]:
    """把一条载荷封成可传输的信封 ``{v, seq, kind, nonce, ct}``。"""
    if seq < 1:
        raise RemoteCryptoError("同步序号必须从 1 开始")
    plaintext = json.dumps(
        {"v": PROTOCOL_VERSION, "seq": seq, "kind": kind, "payload": payload},
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    nonce = secrets.token_bytes(NONCE_BYTES)
    aad = _aad(PROTOCOL_VERSION, seq, kind)
    try:
        sealed = AESGCM(_derive(key, _ENC_INFO)).encrypt(nonce, plaintext, aad)
    except Exception as exc:  # noqa: BLE001 - 底层异常不外泄
        raise RemoteCryptoError("同步载荷加密失败") from exc
    return {
        "v": PROTOCOL_VERSION,
        "seq": seq,
        "kind": kind,
        "nonce": _b64(nonce),
        "ct": _b64(sealed),
    }


def open_payload(key: str, envelope: dict[str, Any]) -> dict[str, Any]:
    """解一条信封，返回 ``{seq, kind, payload}``；任何不一致都抛错，不猜。"""
    if not isinstance(envelope, dict):
        raise RemoteCryptoError("同步载荷结构异常")
    version = int(envelope.get("v") or 0)
    if version != PROTOCOL_VERSION:
        raise RemoteCryptoError(f"两端协议版本不一致（收到 v{version}，本机 v{PROTOCOL_VERSION}）")
    seq = int(envelope.get("seq") or 0)
    kind = str(envelope.get("kind") or "")
    if seq < 1 or not kind:
        raise RemoteCryptoError("同步载荷缺少序号或类型")
    nonce = _unb64(str(envelope.get("nonce") or ""))
    body = _unb64(str(envelope.get("ct") or ""))
    if len(nonce) != NONCE_BYTES:
        raise RemoteCryptoError("同步载荷 nonce 长度异常")
    try:
        plaintext = AESGCM(_derive(key, _ENC_INFO)).decrypt(nonce, body, _aad(version, seq, kind))
    except InvalidTag as exc:
        raise RemoteCryptoError("同步载荷校验失败：配对密钥不一致，或载荷被篡改") from exc
    try:
        data = json.loads(plaintext.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise RemoteCryptoError("同步载荷不是有效 JSON") from exc
    if not isinstance(data, dict):
        raise RemoteCryptoError("同步载荷结构异常")
    if int(data.get("seq") or 0) != seq or str(data.get("kind") or "") != kind:
        # 信封与密文里的序号/类型必须是同一份，否则就是拼接攻击。
        raise RemoteCryptoError("同步载荷的序号与类型不一致")
    payload = data.get("payload")
    if not isinstance(payload, dict):
        raise RemoteCryptoError("同步载荷内容为空")
    return {"seq": seq, "kind": kind, "payload": payload}


def sign_request(key: str, *, timestamp: int, body: bytes) -> str:
    """请求签名：``HMAC(sig_key, f"{timestamp}."+body)`` 的十六进制。"""
    mac = hmac.new(_derive(key, _SIG_INFO), digestmod=sha256)
    mac.update(f"{int(timestamp)}.".encode())
    mac.update(body)
    return mac.hexdigest()


def verify_request(key: str, *, timestamp: int, body: bytes, signature: str) -> None:
    """校验请求签名与时间窗；不通过就抛 :class:`RemoteCryptoError`。"""
    if not signature:
        raise RemoteCryptoError("缺少同步签名")
    if abs(time.time() - int(timestamp)) > MAX_CLOCK_SKEW:
        raise RemoteCryptoError("同步请求时间偏差过大，请检查两端系统时间")
    expected = sign_request(key, timestamp=timestamp, body=body)
    if not compare_digest(expected, signature.strip().lower()):
        raise RemoteCryptoError("同步签名校验失败")


def encode_pair_code(*, url: str, token: str, fingerprint: str, name: str = "") -> str:
    """配对码：一段可整段复制粘贴的文本，内含对方地址、一次性令牌与指纹。"""
    body = {
        "v": PROTOCOL_VERSION,
        "url": url.strip().rstrip("/"),
        "token": token,
        "fingerprint": fingerprint,
        "name": name.strip(),
    }
    raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return PAIR_CODE_PREFIX + base64.urlsafe_b64encode(raw).decode("ascii")


def decode_pair_code(text: str) -> dict[str, Any]:
    """解配对码；格式不对给出「粘贴了什么」级别的可读原因。"""
    raw = (text or "").strip()
    if not raw:
        raise RemoteCryptoError("请先粘贴配对码")
    if not raw.startswith(PAIR_CODE_PREFIX):
        raise RemoteCryptoError("配对码格式不对：应以 crp1. 开头")
    try:
        body = json.loads(base64.urlsafe_b64decode(raw[len(PAIR_CODE_PREFIX) :].encode("ascii")))
    except (ValueError, TypeError) as exc:
        raise RemoteCryptoError("配对码已损坏，请让另一端重新生成") from exc
    if not isinstance(body, dict):
        raise RemoteCryptoError("配对码内容异常")
    url = str(body.get("url") or "").strip().rstrip("/")
    token = str(body.get("token") or "")
    if not url.startswith(("http://", "https://")):
        raise RemoteCryptoError("配对码里的地址无效")
    if len(token) < 16:
        raise RemoteCryptoError("配对码里的令牌无效")
    return {
        "url": url,
        "token": token,
        "fingerprint": str(body.get("fingerprint") or ""),
        "name": str(body.get("name") or ""),
    }


def hash_pair_token(token: str) -> str:
    """配对令牌只存哈希：库文件被拷走也换不出可用的配对码。"""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()
