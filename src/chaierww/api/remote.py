"""远程同步接口（2.19.0）。

分成两组，**鉴权方式完全不同**，这是本文件最重要的约定：

- 本机界面接口 ``/api/remote/status|pair-code|connect|disconnect|rotate|push|log``：
  走常规本机守卫（Cookie / Bearer / 桌面密钥），与其它界面接口一致；
- 机器间接口 ``/api/remote/pair|ingest|pull``：要能从局域网访问，因此**放行**
  本机守卫（见 ``guard.REMOTE_MACHINE_PATHS``），改用配对码 / 请求签名鉴权。

机器间接口自己承担全部鉴权责任：配对码一次性且 10 分钟过期，其余请求必须带
``X-Chaierww-Sync-Ts`` 与 ``X-Chaierww-Sync-Signature``（HMAC，含时间窗）。
"""

from __future__ import annotations

import json
import logging
import socket
import time
from collections import deque
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from chaierww.domain.remote.crypto import RemoteCryptoError
from chaierww.domain.remote.service import (
    HDR_PEER,
    HDR_SIG,
    HDR_TS,
    RemoteSyncError,
    RemoteSyncService,
)

logger = logging.getLogger("chaierww")

router = APIRouter(tags=["远程同步"])

#: 配对请求限速：无签名的入口只有这一个，必须挡住暴力试配对码。
PAIR_ATTEMPTS_PER_MINUTE = 10
#: 机器接口请求体上限：一份整池名册也就几十 KB 量级。
MAX_INGEST_BYTES = 4 * 1024 * 1024

_pair_attempts: deque[float] = deque()


class PairCodeRequest(BaseModel):
    baseUrl: str = Field(default="", description="本机可被对方访问的地址，如 http://192.168.1.10:57910")


class ConnectRequest(BaseModel):
    pairCode: str = Field(description="另一台机器生成的配对码")
    baseUrl: str = Field(default="", description="本机可被访问的地址，供对方回推")


class MachinePairRequest(BaseModel):
    token: str = Field(description="配对码里的一次性令牌")
    baseUrl: str = Field(default="", description="对端地址，用于回推名册")
    name: str = Field(default="")
    version: int = Field(default=1)


def _service(request: Request) -> RemoteSyncService:
    service = getattr(request.app.state, "remote", None)
    if service is None:  # pragma: no cover - 装配缺失属于致命错误
        raise HTTPException(status_code=500, detail="远程同步未装配")
    return service


def _handle(exc: Exception) -> HTTPException:
    if isinstance(exc, RemoteCryptoError):
        return HTTPException(status_code=400, detail=str(exc))
    if isinstance(exc, RemoteSyncError):
        return HTTPException(status_code=400, detail=str(exc))
    return HTTPException(status_code=500, detail=str(exc))


def local_ip() -> str:
    """猜一个本机局域网地址，给「生成本机地址」当默认值。

    不会真的发包（UDP connect 只做路由查询）；拿不到就返回 ``127.0.0.1``，
    用户仍可在输入框里改成内网地址或域名。
    """
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.settimeout(0.2)
            probe.connect(("223.5.5.5", 80))
            return str(probe.getsockname()[0])
    except OSError:
        return "127.0.0.1"


def _suggest_base(request: Request) -> str:
    """默认填「本机局域网地址 + 当前端口」，比 127.0.0.1 更可能是对的。"""
    ip = local_ip()
    try:
        port = request.url.port or (443 if request.url.scheme == "https" else 80)
    except ValueError:
        port = 57910
    return f"http://{ip}:{port}"


# ---------------------------------------------------------------- 本机界面接口


@router.get("/api/remote/status", summary="远程同步状态（不含任何密钥）")
def remote_status(request: Request) -> dict[str, Any]:
    service = _service(request)
    payload = service.status()
    payload["suggestBaseUrl"] = _suggest_base(request)
    return payload


@router.post("/api/remote/pair-code", summary="生成一次性配对码")
def remote_pair_code(request: Request, body: PairCodeRequest) -> dict[str, Any]:
    service = _service(request)
    base = body.baseUrl.strip() or _suggest_base(request)
    try:
        code = service.issue_pair_code(base_url=base)
    except RemoteSyncError as exc:
        raise _handle(exc) from exc
    return {"code": code, "baseUrl": base, "status": service.status()}


@router.post("/api/remote/connect", summary="粘贴配对码连上对端")
def remote_connect(request: Request, body: ConnectRequest) -> dict[str, Any]:
    service = _service(request)
    base = body.baseUrl.strip() or _suggest_base(request)
    try:
        result = service.connect(body.pairCode, base_url=base)
    except RemoteCryptoError as exc:
        raise _handle(exc) from exc
    except RemoteSyncError as exc:
        raise _handle(exc) from exc
    return {"result": result, "status": service.status()}


@router.post("/api/remote/disconnect", summary="解除配对（旧密钥立即失效）")
def remote_disconnect(request: Request) -> dict[str, Any]:
    service = _service(request)
    service.disconnect()
    return {"status": service.status()}


@router.post("/api/remote/rotate", summary="轮换密钥：作废旧通道并生成新配对码")
def remote_rotate(request: Request, body: PairCodeRequest) -> dict[str, Any]:
    service = _service(request)
    base = body.baseUrl.strip() or _suggest_base(request)
    try:
        code = service.rotate(base_url=base)
    except RemoteSyncError as exc:
        raise _handle(exc) from exc
    return {"code": code, "baseUrl": base, "status": service.status()}


@router.post("/api/remote/push", summary="立即同步一次（不等后台线程）")
def remote_push(request: Request) -> dict[str, Any]:
    service = _service(request)
    worker = getattr(request.app.state, "remote_worker", None)
    try:
        outcome = worker.run_once() if worker is not None else service.push_pending()
    except RemoteSyncError as exc:
        raise _handle(exc) from exc
    return {"outcome": outcome, "status": service.status()}


@router.get("/api/remote/log", summary="同步流水（只含账号标识与结论）")
def remote_log(request: Request, limit: int = 50) -> dict[str, Any]:
    store = request.app.state.remote_store
    return {"items": store.recent_log(limit=max(1, min(int(limit), 200)))}


# ---------------------------------------------------------------- 机器间接口


def _throttled() -> bool:
    now = time.monotonic()
    while _pair_attempts and now - _pair_attempts[0] > 60:
        _pair_attempts.popleft()
    if len(_pair_attempts) >= PAIR_ATTEMPTS_PER_MINUTE:
        return True
    _pair_attempts.append(now)
    return False


@router.post("/api/remote/pair", summary="配对握手：核销配对码并下发通道密钥")
def machine_pair(request: Request, body: MachinePairRequest) -> dict[str, Any]:
    if _throttled():
        raise HTTPException(status_code=429, detail="配对请求过于频繁，请稍后再试")
    service = _service(request)
    if not service.is_authority():
        raise HTTPException(status_code=409, detail="本机还没有生成过配对码，无法接收配对请求")
    try:
        return service.handle_pair(body.model_dump())
    except RemoteSyncError as exc:
        logger.warning("配对失败：%s", exc)
        raise _handle(exc) from exc


@router.post("/api/remote/ingest", summary="接收对端推送的一批名册载荷")
async def machine_ingest(request: Request) -> dict[str, Any]:
    body = await _read_body(request)
    headers = {
        HDR_PEER: request.headers.get(HDR_PEER, ""),
        HDR_TS: request.headers.get(HDR_TS, ""),
        HDR_SIG: request.headers.get(HDR_SIG, ""),
    }
    try:
        return _service(request).handle_ingest(body, headers)
    except RemoteSyncError as exc:
        logger.warning("接收推送失败：%s", exc)
        raise _handle(exc) from exc


@router.get("/api/remote/pull", summary="把还没送达的载荷交给对端")
async def machine_pull(request: Request, since: int = 0) -> dict[str, Any]:
    path = f"/api/remote/pull?since={max(0, int(since))}"
    body = path.encode("utf-8")
    headers = {
        HDR_PEER: request.headers.get(HDR_PEER, ""),
        HDR_TS: request.headers.get(HDR_TS, ""),
        HDR_SIG: request.headers.get(HDR_SIG, ""),
    }
    service = _service(request)
    try:
        service.verify_incoming(body, headers)
        return service.fetch_pending_for_peer(since=max(0, int(since)))
    except RemoteSyncError as exc:
        logger.warning("拉取失败：%s", exc)
        raise _handle(exc) from exc


async def _read_body(request: Request) -> bytes:
    """读请求体并限长；超限直接 413，不把整段读进内存再判断。"""
    length = request.headers.get("content-length", "")
    if length.isdigit() and int(length) > MAX_INGEST_BYTES:
        raise HTTPException(status_code=413, detail="同步载荷过大")
    body = await request.body()
    if len(body) > MAX_INGEST_BYTES:
        raise HTTPException(status_code=413, detail="同步载荷过大")
    if not body:
        raise HTTPException(status_code=400, detail="同步载荷为空")
    try:
        json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise HTTPException(status_code=400, detail="同步载荷不是有效 JSON") from exc
    return body
