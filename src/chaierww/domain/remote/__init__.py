"""远程同步（2.19.0）：两台机器之间只交换号池名册，不交换凭据。

上游的 refreshToken 是一次性轮转的 —— 两端各刷一次就互相作废，池子整体变红。
所以这一层解决的**不是**「怎么把令牌同步过去」，而是「哪个号归哪台机器」：

- 一个号只归一台机器，凭据只在归属的那一端存在；
- 另一端只有一张只读占位卡（无凭据），名册变了就跟进；
- 每条载荷带单调递增 ``seq``，重复投递无副作用（幂等），乱序回灌会被挡住。

模块分工：

- :mod:`crypto`：一对配对密钥派生出的加密钥与签名钥，载荷加密 + 请求签名；
- :mod:`protocol`：载荷形状与取值约束（名册 / 心跳两种 kind），收发两侧共用同一份校验；
- :mod:`store`：配对结果、发件箱、同步流水的落盘；
- :mod:`service`：配对握手、名册交换、状态与流水的业务编排；
- :mod:`worker`：后台线程（发件箱推送 + 心跳 + 兜底拉取，两台对称）。
"""

from chaierww.domain.remote.crypto import (
    RemoteCryptoError,
    fingerprint_of,
    new_pair_key,
    sign_request,
    verify_request,
)
from chaierww.domain.remote.protocol import (
    KIND_HEARTBEAT,
    KIND_STRUCTURE,
    RemoteProtocolError,
)
from chaierww.domain.remote.service import RemoteSyncError, RemoteSyncService
from chaierww.domain.remote.store import RemoteStore
from chaierww.domain.remote.worker import RemoteSyncWorker

__all__ = [
    "KIND_HEARTBEAT",
    "KIND_STRUCTURE",
    "RemoteCryptoError",
    "RemoteProtocolError",
    "RemoteStore",
    "RemoteSyncError",
    "RemoteSyncService",
    "RemoteSyncWorker",
    "fingerprint_of",
    "new_pair_key",
    "sign_request",
    "verify_request",
]
